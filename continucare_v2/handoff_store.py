"""Revisioned run checkpoints, review transitions and portable handoff output."""

import csv
import hashlib
import http.client
import io
import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, NotRequired, TypedDict, cast
from uuid import uuid4

from .alignment import FocusProvider
from .clinical_records import (
    RESOURCES,
    ClinicalRead,
    RecordExcerpt,
    RecordKind,
    extract_bundle,
    read_hospital_excerpts,
    record_timestamp,
)
from .handoff import (
    BLOCKERS,
    DEFAULT_FOLLOWUP_FORM,
    PATIENT_REF,
    Attachment,
    CaseResult,
    HospitalDataError,
    HospitalReader,
    compact_bundle,
    today,
    work_case,
)
from .learning import (
    CLINICAL_RELEASE,
    MIN_REPORTS,
    PUBLIC_ALIASES,
    Choice,
    alias_manifest,
    content_token,
    evaluate_alias,
)
from .store import WorkflowError, utc_now

MAX_CASES = 20
MAX_RUNS = 240


class InputCase(TypedDict):
    label: str
    subject: str
    bundle: dict | None
    unavailable: bool
    attachment: Attachment | None
    accept_his: bool
    approved: bool
    authority: NotRequired[str]


class Checkpoint(TypedDict):
    goal: str
    cases: dict[str, InputCase]
    results: dict[str, CaseResult]
    events: list[dict[str, str]]


class CaseView(TypedDict):
    id: str
    label: str
    attachment: Attachment | None
    approved: bool
    from_hospital: bool
    live_authority: bool
    result: CaseResult


class Readiness(TypedDict):
    approved: int
    awaiting_approval: int
    source_issue: int


class RunView(TypedDict):
    id: str
    revision: int
    goal: str
    cases: list[CaseView]
    next: str | None
    approved: int
    readiness: Readiness
    events: list[dict[str, str]]


def readiness(cases: list[CaseView]) -> Readiness:
    approved = sum(case["approved"] for case in cases)
    needs_source = sum(case["result"]["state"] != "ready" for case in cases)
    return {"approved": approved, "awaiting_approval": len(cases) - approved - needs_source, "source_issue": needs_source}


class ObservationReceipt(TypedDict):
    tool: str
    status: str
    code: str


ClinicalSource = Literal["record", "followup", "knowledge"]


GlucoseSelector = Literal["fasting", "post-meal", "two-hours-after-meal"]


class GlucoseLookup(TypedDict):
    selector: GlucoseSelector
    sources: list[ClinicalSource]


class IndicatorLookup(TypedDict):
    sources: list[ClinicalSource]
    topic: NotRequired[str]
    alias: NotRequired[str]
    glucose: NotRequired[GlucoseSelector]
    handle: NotRequired[str]


class ClinicalQuery(TypedDict):
    kind: Literal["record", "followup", "knowledge", "combined"]
    topic: str
    carry: Literal["", "record", "followup", "combined"]
    needs_indicator: NotRequired[bool]
    topics: NotRequired[list[str]]
    sources: NotRequired[list[ClinicalSource]]
    topic_sources: NotRequired[dict[str, list[ClinicalSource]]]
    choose_topic: NotRequired[bool]
    fasting_glucose: NotRequired[bool]
    glucose_selector: NotRequired[GlucoseSelector]
    glucose_pair: NotRequired[list[GlucoseLookup]]
    indicator_positions: NotRequired[list[IndicatorLookup]]


class ReviewTurn(TypedDict):
    request_id: str
    revision: int
    day: str
    intent: str
    case: str | None
    mode: Literal["model", "fallback", "local"]
    observations: list[ObservationReceipt]
    live: str
    created_at: str
    clinical: NotRequired[ClinicalQuery]
    evidence_options: NotRequired[list[Choice]]
    alias_binding: NotRequired[str]
    alias_stamp: NotRequired[str]


EXPORT_COLUMNS = ("病例代号", "状态", "日期", "时间", "地点", "依据引用", "待核对")


class Ledger:
    def __init__(
        self, path: Path, hospital: HospitalReader | None = None, focus: FocusProvider | None = None,
        *, clinical_cache_hours: int = 0,
    ):
        if not 0 <= clinical_cache_hours <= 24:
            raise ValueError("Clinical cache hours must be between 0 and 24.")
        self.path, self.hospital, self.focus = path, hospital, focus
        self.clinical_cache_hours = clinical_cache_hours
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDONLY, 0o600)
        os.close(fd)
        with self._tx(write=True) as db:
            db.execute("CREATE TABLE IF NOT EXISTS handoff_runs (id TEXT PRIMARY KEY, revision INTEGER, data TEXT)")
            db.execute("""CREATE TABLE IF NOT EXISTS handoff_history (
                id TEXT NOT NULL, revision INTEGER NOT NULL, data TEXT NOT NULL, PRIMARY KEY(id, revision)
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS handoff_requests (
                request_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, run_id TEXT NOT NULL
            )""")

            db.execute("""CREATE TABLE IF NOT EXISTS handoff_review (
                run_id TEXT NOT NULL, request_id TEXT NOT NULL, fingerprint TEXT NOT NULL, metadata TEXT NOT NULL,
                PRIMARY KEY(run_id, request_id)
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS review_by_run ON handoff_review(run_id)")

            db.execute("""CREATE TABLE IF NOT EXISTS handoff_clinical (
                run_id TEXT NOT NULL, case_id TEXT NOT NULL, namespace TEXT NOT NULL, kind TEXT NOT NULL,
                read_at TEXT NOT NULL, state TEXT NOT NULL, excerpts TEXT NOT NULL,
                PRIMARY KEY(run_id, case_id, namespace, kind)
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS handoff_case_feedback (
                run_id TEXT NOT NULL, request_id TEXT NOT NULL, fingerprint TEXT NOT NULL, case_id TEXT NOT NULL,
                topic TEXT NOT NULL, kind TEXT NOT NULL, token TEXT NOT NULL, created TEXT NOT NULL,
                PRIMARY KEY(run_id, request_id)
            )""")
            db.execute("""CREATE INDEX IF NOT EXISTS feedback_lookup
                ON handoff_case_feedback(run_id, case_id, topic, kind)""")
            db.execute("""CREATE TABLE IF NOT EXISTS handoff_alias_observations (
                alias_id TEXT PRIMARY KEY, hits INTEGER NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS handoff_alias_releases (
                version INTEGER PRIMARY KEY, request_id TEXT UNIQUE NOT NULL, alias_id TEXT NOT NULL,
                operation TEXT NOT NULL, manifest TEXT NOT NULL, created TEXT NOT NULL
            )""")
            threshold = datetime.now(UTC) - timedelta(hours=24)
            db.execute("DELETE FROM handoff_clinical WHERE namespace != 'import' AND read_at < ?",
                       (threshold.isoformat(timespec="microseconds"),))

    def _clinical_case(self, db: sqlite3.Connection, run: str, version: int, case: str) -> InputCase:
        current, checkpoint = self._load(db, run)
        if current != version:
            raise WorkflowError(409, "交班记录已更新，请打开最新记录。")
        item = checkpoint["cases"].get(case)
        if item is None:
            raise WorkflowError(404, "找不到此任务的患者。")
        return item

    def clinical_read(self, run: str, version: int, case: str, kind: RecordKind) -> ClinicalRead:
        with self._tx() as db:
            item = self._clinical_case(db, run, version, case)
            if item.get("authority") != "live":
                return {**self._clinical_saved(db, run, case, "import", kind), "source_scope": "import"}
        if self.hospital is None:
            return {"state": "offline", "read_at": "", "excerpts": []}
        # A changed endpoint or credential must never inherit an earlier authorization's copy.
        credentials = [self.hospital.base.rstrip("/"), self.hospital.token, self.hospital.followup_form]
        namespace = hashlib.sha256(json.dumps(credentials).encode()).hexdigest()
        read_at = datetime.now(UTC).isoformat(timespec="microseconds")
        try:
            excerpts = read_hospital_excerpts(self.hospital, item["subject"], kind)
            state = "live"
        except HospitalDataError as error:
            excerpts, state = [], error.state
            if state != "offline":
                # Invalidate all successes that began before we observed a revoked or malformed source.
                read_at = datetime.now(UTC).isoformat(timespec="microseconds")
        with self._tx(write=True) as db:
            self._clinical_case(db, run, version, case)
            expired = datetime.now(UTC) - timedelta(hours=24)
            db.execute("DELETE FROM handoff_clinical WHERE namespace = ? AND read_at < ?",
                       (namespace, expired.isoformat(timespec="microseconds")))
            if self.clinical_cache_hours and state == "offline":
                last = self._clinical_saved(db, run, case, namespace, kind)
                max_age = timedelta(hours=self.clinical_cache_hours)
                if last["state"] == "live" and datetime.now(UTC) - record_timestamp(last["read_at"]) <= max_age:
                    return {**last, "state": "cached", "source_scope": namespace}
            if state in {"denied", "invalid"} or self.clinical_cache_hours and state == "live":
                newer = self._put_clinical(db, run, case, namespace, kind, read_at, state, excerpts)
                if not newer:
                    return {"state": "invalid", "read_at": "", "excerpts": []}
            elif state == "live":
                last = self._clinical_saved(db, run, case, namespace, kind)
                if last["state"] in {"denied", "invalid"} and last["read_at"] > read_at:
                    return {"state": "invalid", "read_at": "", "excerpts": []}
        return {"state": state, "read_at": read_at if state == "live" else "", "excerpts": excerpts,
                "source_scope": namespace}

    @staticmethod
    def _clinical_saved(
        db: sqlite3.Connection, run: str, case: str, namespace: str, kind: RecordKind,
    ) -> ClinicalRead:
        row = db.execute(
            "SELECT state, read_at, excerpts FROM handoff_clinical "
            "WHERE run_id = ? AND case_id = ? AND namespace = ? AND kind = ?",
            (run, case, namespace, kind),
        ).fetchone()
        if row is None:
            return {"state": "missing", "read_at": "", "excerpts": []}
        return {"state": row[0], "read_at": row[1], "excerpts": json.loads(row[2])}

    @staticmethod
    def _put_clinical(
        db: sqlite3.Connection, run: str, case: str, namespace: str, kind: RecordKind, read_at: str,
        state: str, excerpts: list[RecordExcerpt],
    ) -> bool:
        return bool(db.execute("""
            INSERT INTO handoff_clinical VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(run_id, case_id, namespace, kind) DO UPDATE
            SET read_at = excluded.read_at, state = excluded.state, excerpts = excluded.excerpts
            WHERE excluded.read_at >= handoff_clinical.read_at
        """, (run, case, namespace, kind, read_at, state, json.dumps(excerpts, ensure_ascii=False))).rowcount)

    def import_clinical(self, run: str, version: int, case: str, kind: RecordKind, payload: dict) -> None:
        with self._tx(write=True) as db:
            item = self._clinical_case(db, run, version, case)
            if item.get("authority") == "live":
                raise WorkflowError(409, "此病例使用院内接口。请在单独的离线任务导入病历资料。")
            if version >= 120:
                raise WorkflowError(409, "当前任务已达到核对记录上限。")
            try:
                form = self.hospital.followup_form if self.hospital else DEFAULT_FOLLOWUP_FORM
                excerpts = extract_bundle(payload, item["subject"], kind, followup_form=form)
            except HospitalDataError:
                raise WorkflowError(400, "病历资料与当前病例不匹配，或导出内容不完整。") from None
            stamp = datetime.now(UTC).isoformat(timespec="microseconds")
            self._put_clinical(db, run, case, "import", kind, stamp, "imported", excerpts)
            _, checkpoint = self._load(db, run)
            self._event(checkpoint, "导入院内病历" if kind == "record" else "导入随访记录", "资料已绑定本任务病例。")
            self._write_checkpoint(db, run, version, checkpoint)

    def case_preferences(self, run: str, version: int, case: str, topic: str) -> dict[str, str]:
        with self._tx() as db:
            self._clinical_case(db, run, version, case)
            rows = db.execute(
                "SELECT kind, token FROM handoff_case_feedback WHERE run_id=? AND case_id=? AND topic=? "
                "ORDER BY rowid", (run, case, topic),
            )
            return {kind: token for kind, token in rows if kind in RESOURCES}

    def correct_case(
        self, run: str, version: int, case: str, turn_id: str, kind: RecordKind, token: str, request_id: str,
    ) -> None:
        fingerprint = hashlib.sha256(json.dumps([version, case, turn_id, kind, token]).encode()).hexdigest()
        with self._tx() as db:
            if self._feedback_replay(db, run, request_id, fingerprint):
                return
            self._clinical_case(db, run, version, case)
            row = db.execute("SELECT metadata FROM handoff_review WHERE run_id=? AND request_id=?",
                             (run, turn_id)).fetchone()
            turn = cast(ReviewTurn, json.loads(row[0])) if row else None
            if (not turn or turn["case"] != case or turn["revision"] != version or turn["day"] != today().isoformat()):
                raise WorkflowError(409, "该轮引用已过期，请重新核对。")
            topic = turn.get("clinical", {}).get("topic")
            if not isinstance(topic, str) or not topic:
                raise WorkflowError(400, "请先查询一个明确的医学主题。")
            if token and {"kind": kind, "token": token} not in turn.get("evidence_options", []):
                raise WorkflowError(400, "请选择该轮经过核对的引用。")
        record = None
        if token:
            record = self.clinical_read(run, version, case, kind)
            if record["state"] not in {"live", "imported"} or not any(
                token == content_token(record, excerpt) for excerpt in record["excerpts"]
            ):
                raise WorkflowError(409, "原文已变化或暂不可读，请重新查询再确认。")
        with self._tx(write=True) as db:
            if self._feedback_replay(db, run, request_id, fingerprint):
                return
            self._clinical_case(db, run, version, case)
            if alias := turn.get("alias_binding"):
                alias_version, active = self._alias_state(db)
                if alias not in active or turn.get("alias_stamp") != f"{alias_version}:{alias_manifest(alias)}":
                    raise WorkflowError(409, "该轮使用的检索规则已变，请重新查询。")
            if record is not None and (scope := record.get("source_scope")):
                latest = self._clinical_saved(db, run, case, scope, kind)
                if latest["read_at"] > record["read_at"] and (
                    latest["state"] != "live" or not any(
                        token == content_token({**latest, "source_scope": scope}, excerpt)
                        for excerpt in latest["excerpts"]
                    )
                ):
                    raise WorkflowError(409, "原文已变化或暂不可读，请重新查询再确认。")
            if version >= 120:
                raise WorkflowError(409, "当前任务已达到核对记录上限。")
            count = db.execute("SELECT count(*) FROM handoff_case_feedback WHERE run_id=?", (run,)).fetchone()[0]
            if count >= 120:
                raise WorkflowError(409, "当前任务的引用更正已达到上限。")
            db.execute("INSERT INTO handoff_case_feedback VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       (run, request_id, fingerprint, case, topic, kind, token, utc_now()))
            _, checkpoint = self._load(db, run)
            self._event(checkpoint, "确认引用更正" if token else "撤销引用更正", "仅应用于本任务的病例和医学主题。")
            self._write_checkpoint(db, run, version, checkpoint)

    @staticmethod
    def _feedback_replay(db: sqlite3.Connection, run: str, request_id: str, fingerprint: str) -> bool:
        row = db.execute("SELECT fingerprint FROM handoff_case_feedback WHERE run_id=? AND request_id=?",
                         (run, request_id)).fetchone()
        if row and row[0] != fingerprint:
            raise WorkflowError(409, "该请求标识已用于另一项更正。")
        return row is not None

    @staticmethod
    def _alias_state(db: sqlite3.Connection) -> tuple[int, frozenset[str]]:
        active = set()
        version = 0
        for version, key, operation, manifest in db.execute(
            "SELECT version, alias_id, operation, manifest FROM handoff_alias_releases ORDER BY version"
        ):
            if operation == "release" and key in PUBLIC_ALIASES and manifest == alias_manifest(key):
                active.add(key)
            else:
                active.discard(key)
        return version, frozenset(active)

    def alias_state(self) -> tuple[int, frozenset[str]]:
        with self._tx() as db:
            return self._alias_state(db)

    def learning_status(self) -> dict:
        with self._tx() as db:
            version, active = self._alias_state(db)
            hits = dict(db.execute("SELECT alias_id, hits FROM handoff_alias_observations"))
            proposals = []
            for key, (phrase, topic) in PUBLIC_ALIASES.items():
                count = hits.get(key, 0)
                if count >= MIN_REPORTS or key in active:
                    proposals.append({
                        "id": key, "phrase": phrase, "topic": topic, "hits": count, "active": key in active,
                        "topic_label": card.title if (card := CLINICAL_RELEASE.get(topic)) else topic,
                        "source": ({"url": card.url, "publisher": card.publisher, "section": card.section} if card else None),
                        "evaluation": evaluate_alias(key, active),
                    })
            patterns = [{"topic": row[0], "kind": row[1], "cases": row[2],
                         "topic_label": card.title if (card := CLINICAL_RELEASE.get(row[0])) else row[0]} for row in db.execute(
                """SELECT topic, kind, count(DISTINCT case_id) FROM (
                    SELECT case_id, topic, kind, token,
                           row_number() OVER (PARTITION BY run_id, case_id, topic, kind ORDER BY rowid DESC) AS newest
                    FROM handoff_case_feedback)
                    WHERE newest=1 AND token != '' GROUP BY topic, kind HAVING count(DISTINCT case_id)>=2"""
            )]
            events = [{"version": row[0], "alias": row[1], "operation": row[2], "at": row[3]}
                      for row in db.execute("SELECT version, alias_id, operation, created FROM handoff_alias_releases "
                                            "ORDER BY version DESC LIMIT 8")]
            return {"version": version, "proposals": proposals, "patterns": patterns, "events": events}

    def change_alias(self, key: str, operation: str, version: int, manifest: str, request_id: str) -> None:
        if key not in PUBLIC_ALIASES or operation not in {"release", "rollback"}:
            raise WorkflowError(400, "未知的检索提议或操作。")
        with self._tx(write=True) as db:
            replay = db.execute(
                "SELECT version, alias_id, operation, manifest FROM handoff_alias_releases WHERE request_id=?",
                (request_id,),
            ).fetchone()
            if replay:
                if tuple(replay) != (version + 1, key, operation, manifest):
                    raise WorkflowError(409, "该请求标识已用于另一次发布。")
                return
            current, active = self._alias_state(db)
            if current != version or manifest != alias_manifest(key):
                raise WorkflowError(409, "检索版本或评测资料已更新，请重新检查。")
            if operation == "release":
                hits = db.execute("SELECT hits FROM handoff_alias_observations WHERE alias_id=?", (key,)).fetchone()
                if key in active or not hits or hits[0] < MIN_REPORTS or not evaluate_alias(key, active)["passed"]:
                    raise WorkflowError(409, "该条目尚未通过发布条件。")
            elif key not in active:
                raise WorkflowError(409, "该条目当前未发布。")
            db.execute("INSERT INTO handoff_alias_releases VALUES (?, ?, ?, ?, ?, ?)",
                       (current + 1, request_id, key, operation, manifest, utc_now()))

    def review_snapshot(
        self, run: str, version: int | None = None, request_id: str = "", fingerprint: str = "",
    ) -> tuple[RunView, list[ReviewTurn], ReviewTurn | None]:
        with self._tx() as db:
            current, checkpoint = self._load(db, run)
            if version is not None and version != current:
                raise WorkflowError(409, "交班记录已更新，请打开最新记录。")
            history = db.execute(
                "SELECT metadata FROM handoff_review WHERE run_id = ? ORDER BY rowid DESC LIMIT 24", (run,),
            ).fetchall()
            return (
                self._view(run, current, checkpoint),
                [cast(ReviewTurn, json.loads(item[0])) for item in history],
                self._reviewed(db, run, request_id, fingerprint) if request_id else None,
            )

    @staticmethod
    def _reviewed(db: sqlite3.Connection, run: str, request_id: str, fingerprint: str) -> ReviewTurn | None:
        replay = db.execute(
            "SELECT fingerprint, metadata FROM handoff_review WHERE run_id = ? AND request_id = ?", (run, request_id),
        ).fetchone()
        if replay is None:
            return None
        if replay[0] != fingerprint:
            raise WorkflowError(409, "此请求标识已用于另一条问题，请重新发送。")
        return cast(ReviewTurn, json.loads(replay[1]))

    def save_review(
        self, run: str, fingerprint: str, turn: ReviewTurn, *, alias_version: int | None = None, alias_miss: str = "",
    ) -> ReviewTurn:
        with self._tx(write=True) as db:
            current, _ = self._load(db, run)
            if current != turn["revision"] or turn["day"] != today().isoformat():
                raise WorkflowError(409, "交班记录或日期已变化，请在当前版本重新查询。")
            if replay := self._reviewed(db, run, turn["request_id"], fingerprint):
                return replay
            if alias_version is not None and self._alias_state(db)[0] != alias_version:
                raise WorkflowError(409, "检索规则版本已更新，请重新查询。")
            if db.execute("SELECT count(*) FROM handoff_review WHERE run_id = ?", (run,)).fetchone()[0] >= 240:
                raise WorkflowError(409, "此任务的问答记录已满，请在工作台直接核对或开启新的交班任务。")
            db.execute("INSERT INTO handoff_review VALUES (?, ?, ?, ?)",
                       (run, turn["request_id"], fingerprint, json.dumps(turn, ensure_ascii=False)))
            if alias_miss in PUBLIC_ALIASES:
                db.execute("INSERT INTO handoff_alias_observations VALUES (?, 1) "
                           "ON CONFLICT(alias_id) DO UPDATE SET hits=hits+1", (alias_miss,))
            return turn

    @contextmanager
    def _tx(self, *, write: bool = False):
        with closing(sqlite3.connect(self.path, timeout=4)) as db, db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    @staticmethod
    def _event(checkpoint: Checkpoint, name: str, detail: str) -> None:
        checkpoint["events"].append({"at": utc_now(), "tool": name, "detail": detail})

    @staticmethod
    def _load(db: sqlite3.Connection, run: str) -> tuple[int, Checkpoint]:
        result = db.execute("SELECT revision, data FROM handoff_runs WHERE id = ?", (run,)).fetchone()
        if result is None:
            raise WorkflowError(404, "找不到交班任务。")
        return result[0], cast(Checkpoint, json.loads(result[1]))

    @staticmethod
    def _payload(data: Checkpoint) -> str:
        return json.dumps(data, ensure_ascii=False, separators=(",", ":"))

    def overview(self) -> list[dict]:
        with self._tx() as db:
            rows = db.execute("SELECT id, revision, data FROM handoff_runs ORDER BY rowid DESC LIMIT 20").fetchall()
            return [{"id": row[0], "revision": row[1], "goal": json.loads(row[2])["goal"]} for row in rows]

    @staticmethod
    def _started(db: sqlite3.Connection, request_id: str, fingerprint: str) -> str | None:
        replay = db.execute(
            "SELECT fingerprint, run_id FROM handoff_requests WHERE request_id = ?", (request_id,),
        ).fetchone()
        if replay is not None and replay[0] != fingerprint:
            raise WorkflowError(409, "这次请求已创建了不同的交班任务。")
        return replay[1] if replay is not None else None

    def start(
        self, goal: str, roster: list[tuple[str, str]], *, connect: bool, request_id: str | None = None,
    ) -> str:
        if not 1 <= len(roster) <= MAX_CASES:
            raise WorkflowError(400, "请明确选定 1–20 位患者。")
        if len({subject for subject, _ in roster}) != len(roster) or any(
            not PATIENT_REF.fullmatch(subject) or not label.strip() or len(label) > 60 for subject, label in roster
        ):
            raise WorkflowError(400, "患者标识须唯一，且使用从医院选择的病例标识。")
        if connect and self.hospital is None:
            raise WorkflowError(409, "当前未配置医院接口。可以导入获授权的医院导出。")
        digest = hashlib.sha256(json.dumps([goal, roster, connect], ensure_ascii=False).encode()).hexdigest()
        if request_id:
            with self._tx() as db:
                if replay := self._started(db, request_id, digest):
                    return replay
        checkpoint: Checkpoint = {"goal": goal, "cases": {}, "results": {}, "events": []}
        self._event(checkpoint, "接收交班目标", f"已选定 {len(roster)} 个病例")
        for subject, label in roster:
            checkpoint["cases"][uuid4().hex] = {
                "label": label, "subject": subject, "bundle": None, "unavailable": False, "attachment": None,
                "accept_his": False, "approved": False, "authority": "live" if connect else "file",
            }
        if connect:
            with ThreadPoolExecutor(max_workers=4) as pool:
                for item, result in zip(checkpoint["cases"].values(), pool.map(self._hospital, roster), strict=True):
                    item["bundle"], item["unavailable"] = result
            self._event(checkpoint, "读取医院系统", "按已选患者读取预约状态。")
        for case in checkpoint["cases"]:
            self._evaluate(checkpoint, case)
        run = uuid4().hex
        with self._tx(write=True) as db:
            if request_id and (replay := self._started(db, request_id, digest)):
                return replay
            if db.execute("SELECT count(*) FROM handoff_runs").fetchone()[0] >= MAX_RUNS:
                raise WorkflowError(409, "工作区任务数已达上限。请按机构要求归档数据。")
            payload = self._payload(checkpoint)
            db.execute("INSERT INTO handoff_runs VALUES (?, 1, ?)", (run, payload))
            db.execute("INSERT INTO handoff_history VALUES (?, 1, ?)", (run, payload))
            if request_id:
                db.execute("INSERT INTO handoff_requests VALUES (?, ?, ?)", (request_id, digest, run))
        return run

    def _hospital(self, item: tuple[str, str]) -> tuple[dict | None, bool]:
        try:
            if self.hospital is None:
                return None, True
            snapshot = compact_bundle(self.hospital.read(item[0]), item[0])
            snapshot["source_namespace"] = hashlib.sha256(self.hospital.base.rstrip("/").encode()).hexdigest()
            return snapshot, False
        except (ValueError, OSError, http.client.HTTPException):
            return None, True

    def _evaluate(self, checkpoint: Checkpoint, case: str) -> None:
        item = checkpoint["cases"][case]
        bundle = {} if item["unavailable"] else item["bundle"]
        checkpoint["results"][case] = work_case(
            item["label"], bundle, item["subject"], item["attachment"], self.focus,
            allow_his_after_check=item["accept_his"],
        )

    def view(self, run: str) -> RunView:
        with self._tx() as db:
            version, checkpoint = self._load(db, run)
        return self._view(run, version, checkpoint)

    def _view(self, run: str, version: int, checkpoint: Checkpoint) -> RunView:
        priority = ("identity", "limited", "inactive", "expired", "conflict", "paper", "multiple", "missing")
        cases: list[CaseView] = []
        for key, value in checkpoint["cases"].items():
            result = self._current_result(checkpoint, key)
            cases.append({
                "id": key, "label": value["label"], "attachment": value["attachment"],
                "approved": value["approved"] and result["state"] == "ready",
                "from_hospital": value["bundle"] is not None, "result": result,
                "live_authority": value.get("authority") == "live",
            })
        candidates = [c for c in cases if c["result"]["reason"]]
        next_case = min(candidates, key=lambda c: priority.index(c["result"]["reason"]))["id"] if candidates else None
        counts = readiness(cases)
        return {
            "id": run, "revision": version, "goal": checkpoint["goal"], "cases": cases,
            "next": next_case, "approved": counts["approved"], "readiness": counts, "events": checkpoint["events"],
        }

    @staticmethod
    def _current_result(checkpoint: Checkpoint, case: str) -> CaseResult:
        result = checkpoint["results"][case]
        picked = result["candidate"]
        if picked and picked["day"] < today().isoformat():
            return {**result, "state": "review", "reason": "expired", "candidate": None, "question": BLOCKERS["expired"]}
        return result

    def change(self, run: str, version: int, case: str, operation: str, value: dict | None = None) -> None:
        with self._tx() as db:
            current, checkpoint = self._load(db, run)
        if current != version:
            raise WorkflowError(409, "交班记录已更新，请打开最新记录。")
        if current >= 120:
            raise WorkflowError(409, "当前任务已达到核对记录上限。可以导出并开启新的交班任务。")
        item = checkpoint["cases"].get(case)
        if item is None:
            raise WorkflowError(404, "找不到此任务的患者。")
        if operation == "import":
            if item.get("authority") == "live":
                raise WorkflowError(409, "院内任务须由当前医院来源核实。离线导出可在单独的导入任务中读取。")
            if value is None:
                raise WorkflowError(400, "请选择一份医院导出。")
            item["bundle"], item["unavailable"] = compact_bundle(value, item["subject"]), False
            item["authority"] = "file"
        elif operation == "retry":
            item["bundle"], item["unavailable"] = self._hospital((item["subject"], item["label"]))
            item["authority"] = "live"
        elif operation == "attach":
            item["attachment"] = cast(Attachment, value)
        elif operation == "use_his":
            if checkpoint["results"][case]["reason"] != "conflict":
                raise WorkflowError(409, "当前没有可以通过核对医院安排处理的差异。")
            item["accept_his"] = True
        elif operation == "approve":
            if self._current_result(checkpoint, case)["state"] != "ready":
                raise WorkflowError(409, "该事项仍有缺口，请先核对来源。")
            if item.get("authority") == "live":
                bundle, unavailable = self._hospital((item["subject"], item["label"]))
                if (bundle, unavailable) != (item["bundle"], item["unavailable"]):
                    item["bundle"], item["unavailable"] = bundle, unavailable
                    item["accept_his"] = item["approved"] = False
                    self._evaluate(checkpoint, case)
                    self._event(checkpoint, "确认前重读医院系统", "源记录发生变化或暂不可用，需要重新核对。")
                    self._save(run, version, checkpoint)
                    raise WorkflowError(409, "医院记录已变更或暂不可用，请核对后重新确认。")
            item["approved"] = True
        else:
            raise WorkflowError(400, "该工具不可用。")
        if operation in {"import", "retry", "attach"}:
            item["accept_his"] = item["approved"] = False
        if operation != "approve":
            self._evaluate(checkpoint, case)
        labels = {
            "import": "载入医院导出", "retry": "重读医院系统", "attach": "核对补充材料",
            "use_his": "人工确认医院安排", "approve": "确认列入交班",
        }
        self._event(checkpoint, labels[operation], "引用与待处理状态已保存。")
        self._save(run, version, checkpoint)

    def _save(self, run: str, version: int, checkpoint: Checkpoint) -> None:
        with self._tx(write=True) as db:
            self._write_checkpoint(db, run, version, checkpoint)

    def _write_checkpoint(self, db: sqlite3.Connection, run: str, version: int, checkpoint: Checkpoint) -> None:
        payload = self._payload(checkpoint)
        if not db.execute(
            "UPDATE handoff_runs SET revision = revision + 1, data = ? WHERE id = ? AND revision = ?",
            (payload, run, version),
        ).rowcount:
            raise WorkflowError(409, "交班记录已更新，请打开最新记录。")
        db.execute("INSERT INTO handoff_history VALUES (?, ?, ?)", (run, version + 1, payload))

    def export(self, run: str, version: int) -> str:
        with self._tx() as db:
            current, checkpoint = self._load(db, run)
        if version != current:
            raise WorkflowError(409, "请先查看当前版本再导出。")
        live = [
            (key, value) for key, value in checkpoint["cases"].items()
            if value["approved"] and value.get("authority") == "live"
            and self._current_result(checkpoint, key)["state"] == "ready"
        ]
        if live:
            with ThreadPoolExecutor(max_workers=4) as pool:
                fetched = list(pool.map(self._hospital, [(item["subject"], item["label"]) for _, item in live]))
            changed = False
            for (key, item), (bundle, unavailable) in zip(live, fetched, strict=True):
                if (bundle, unavailable) != (item["bundle"], item["unavailable"]):
                    item["bundle"], item["unavailable"] = bundle, unavailable
                    item["approved"] = item["accept_his"] = False
                    self._evaluate(checkpoint, key)
                    changed = True
            if changed:
                self._event(checkpoint, "导出前重读医院系统", "至少一条院内安排有变化，等待重新确认。")
                self._save(run, version, checkpoint)
                raise WorkflowError(409, "至少一条医院安排有变化，请重新核对后导出。")
        with self._tx() as db:
            if self._load(db, run)[0] != version:
                raise WorkflowError(409, "交班进度已更新，请打开新版本再导出。")
        lines = io.StringIO()
        writer = csv.writer(lines)
        writer.writerow(EXPORT_COLUMNS)
        writer.writerows(self._export_rows(checkpoint))
        return "\ufeff" + lines.getvalue()

    def preview(self, run: str, version: int) -> dict:
        with self._tx() as db:
            current, checkpoint = self._load(db, run)
            if version != current:
                raise WorkflowError(409, "请先查看当前版本再预览。")
            return {"revision": current, "columns": EXPORT_COLUMNS, "rows": self._export_rows(checkpoint)}

    def _export_rows(self, checkpoint: Checkpoint) -> list[list[str]]:
        rows = []
        for key, case in checkpoint["cases"].items():
            outcome = self._current_result(checkpoint, key)
            picked = outcome["candidate"] if case["approved"] else None
            if picked:
                fields = [case["label"], "已确认", picked["day"], picked["time"], picked["place"], picked["id"], ""]
            else:
                fields = [case["label"], "待核对", "", "", "", "", outcome["question"] or "等待人工确认列入交班。"]
            rows.append([
                "'" + item if (item.lstrip()[:1] in {"=", "+", "-", "@"} or item[:1] in {"\t", "\r", "\n"})
                else item for item in fields
            ])
        return rows

    def check_hospital_snapshot(self, run: str, version: int, case: str) -> str:
        with self._tx() as db:
            current, checkpoint = self._load(db, run)
        if version != current:
            raise WorkflowError(409, "交班记录已更新，请打开最新记录。")
        item = checkpoint["cases"].get(case)
        if item is None or item.get("authority") != "live":
            raise WorkflowError(404, "找不到该任务的院内来源。")
        bundle, unavailable = self._hospital((item["subject"], item["label"]))
        if unavailable:
            return "unavailable"
        return "unchanged" if bundle == item["bundle"] else "changed"
