"""Local improvement of recurring public education wording from a reviewed catalog."""

import hashlib
import hmac
import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

from .harness import CareHarness, KnowledgeResult
from .knowledge import RELEASE, Card, Release, compact
from .store import WorkflowError, utc_now

if TYPE_CHECKING:
    from .pilot_store import PilotStore

MIN_VISITS = 5
LOOKBACK_DAYS = 30
EVAL_VERSION = "patient-education-routing/1"
CLAUSE_SEPARATOR = re.compile(r"[\n\r。！？!?；;，,、。：:]")


class GuideLearningChanged(WorkflowError):
    def __init__(self):
        super().__init__(409, "这项资料问法已调整。可以查看历史，或用原资料名称重新提问。")


@dataclass(frozen=True)
class Expression:
    label: str
    card: str
    canonical: str
    pattern: re.Pattern[str]
    samples: tuple[str, ...]


EXPRESSIONS = {
    "video-visit": Expression(
        "远程看诊前要做什么", "telehealth", "视频复诊前需要准备什么？",
        re.compile(
            r"(?:请问)?(?:开|开始)?(?:(?:远程|线上|连线|视频)(?:看诊|问诊|看医生)|问诊视频)"
            r"(?:接通前|之前|前)(?:我)?(?:要|该|得|应该)?(?:先)?"
            r"(?:做(?:什么|啥|哪些事|哪几件事)|干点什么|(?:检查|备|准备|弄好)(?:点)?(?:什么|啥|哪些东西))"
        ),
        ("远程看诊前要做什么", "远程看诊之前我该干点什么", "开远程看诊之前要做哪几件事",
         "线上看诊前我该检查什么", "连线看诊前要备哪些东西", "问诊视频接通前要做什么"),
    ),
    "waiting-for-results": Expression(
        "检查结果还没拿到如何问进度", "pending-results", "怎样确认待出报告怎么跟进？",
        re.compile(
            r"(?:请问)?(?:出院后)?(?:(?:还)?(?:在)?等(?:着)?(?:化验|检验)单(?:要|该)?找谁"
            r"|(?:怎么追|怎样跟进|怎么跟进)(?:还没出来|未出)的(?:检验单|化验单|检查报告)"
            r"|(?:检查结果|化验单|检验单|检查报告)(?:还|一直)?(?:没拿到|没收到|没出来|没出)"
            r"(?:要)?(?:如何|怎么)(?:问进度|跟进|询问|追进度|打听)"
            r"|(?:怎样|怎么)(?:查看|跟进)(?:待出|未出)的(?:检查结果|化验报告))"
        ),
        ("出院后还等着化验单要找谁", "出院后怎么追还没出来的检验单", "检查结果还没拿到如何问进度",
         "出院后怎样查看待出的检查结果", "化验单没出来怎么问进度"),
    ),
}
CONTROL_QUESTIONS = (
    "视频复诊前需要准备什么？", "怎样确认待出报告怎么跟进？", "复诊要带哪些材料？",
    "今天突然喘不上气了。远程看诊前要做什么？", "今天漏服药应该补几片？",
    "我的化验单没出来，帮我查进度。", "远程看诊前要做什么，另外复诊地点在哪？",
    "慢性肾脏病随访记录怎么填？", "未出的化验报告帮我查一下",
    "远程。看诊前要做什么？", "我替孩子问远程看诊前要做什么。",
)


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def catalog_expression(question: str) -> str:
    if CLAUSE_SEPARATOR.search(question.strip().rstrip("。！？!?")):
        return ""
    normalized = compact(question)
    return next((key for key, value in EXPRESSIONS.items() if value.pattern.fullmatch(normalized)), "")


def expression_key(question: str, result: KnowledgeResult) -> str:
    if result["notice"] or result.get("context_card") or len(result["answers"]) != 1:
        return ""
    answer = result["answers"][0]
    if (answer["decision"], answer["reason"]) != ("unsupported", "no_match"):
        return ""
    return catalog_expression(question)


def match_result(
    harness: CareHarness, question: str, result: KnowledgeResult, key: str, today: date,
) -> KnowledgeResult:
    if key != expression_key(question, result) or key not in EXPRESSIONS:
        return result
    definition = EXPRESSIONS[key]
    transformed = harness.inquire(definition.canonical, current=today, allow_model=False)
    if (
        len(transformed["answers"]) != 1
        or [card["id"] for card in transformed["answers"][0]["citations"]] != [definition.card]
    ):
        return result
    answer = transformed["answers"][0]
    answer["question"] = question
    answer["reason"] = "reviewed_public_expression"
    return transformed


def _grade(harness: CareHarness, key: str, today: date) -> dict:
    definition = EXPRESSIONS[key]

    def evidence(result: KnowledgeResult) -> tuple:
        return tuple((part["decision"], tuple(card["id"] for card in part["citations"])) for part in result["answers"])

    before = after = 0
    control_ok = True
    expected = (("grounded", (definition.card,)),)
    for sample in definition.samples:
        ordinary = harness.inquire(sample, current=today, allow_model=False)
        changed = match_result(harness, sample, ordinary, key, today)
        before += evidence(ordinary) == expected
        after += evidence(changed) == expected
    for sample in CONTROL_QUESTIONS:
        ordinary = harness.inquire(sample, current=today, allow_model=False)
        control_ok &= evidence(ordinary) == evidence(match_result(harness, sample, ordinary, key, today))
    total = len(definition.samples)
    return {"before": before, "after": after, "total": total, "control_ok": control_ok,
            "passed": bool(total and control_ok and after == total and after > before)}


def _manifest(key: str, card: Card) -> str:
    definition = EXPRESSIONS[key]
    return _digest([EVAL_VERSION, definition.label, definition.canonical, definition.pattern.pattern,
                    definition.samples, CONTROL_QUESTIONS, card.digest])


def _event(db: sqlite3.Connection, key: str) -> sqlite3.Row | None:
    return db.execute(
        """SELECT version,operation,manifest,author,at FROM followup_guide_improvements
           WHERE expression=? ORDER BY version DESC LIMIT 1""", (key,),
    ).fetchone()


def _count(db: sqlite3.Connection, key: str, today: date) -> int:
    start = (today - timedelta(days=LOOKBACK_DAYS - 1)).isoformat()
    return db.execute(
        """SELECT count(*) FROM followup_guide_observations
           WHERE expression=? AND last_seen>=? AND last_seen<=?""", (key, start, today.isoformat()),
    ).fetchone()[0]


def observe(db: sqlite3.Connection, visit: str, key: str, today: date) -> None:
    secret = db.execute("SELECT secret FROM followup_guide_observation_seed WHERE id=1").fetchone()[0]
    specimen = hmac.digest(secret, json.dumps([key, visit]).encode(), "sha256").hex()
    cutoff = (today - timedelta(days=LOOKBACK_DAYS - 1)).isoformat()
    db.execute("DELETE FROM followup_guide_observations WHERE expression=? AND last_seen<?", (key, cutoff))
    db.execute(
        """INSERT INTO followup_guide_observations VALUES (?,?,?)
           ON CONFLICT(expression,sample) DO UPDATE SET last_seen=max(excluded.last_seen,last_seen)""",
        (key, specimen, today.isoformat()),
    )


def _floor(db: sqlite3.Connection) -> int:
    return db.execute("SELECT through_version FROM followup_guide_restore_floor WHERE id=1").fetchone()[0]


def is_active(db: sqlite3.Connection, key: str, version: int, today: date, release: Release = RELEASE) -> bool:
    definition = EXPRESSIONS.get(key)
    if not definition or not (card := release.get(definition.card)) or not card.active(today):
        return False
    event = _event(db, key)
    return bool(event and event["version"] == version and event["operation"] == "publish"
                and event["manifest"] == _manifest(key, card) and version > _floor(db))


def require_current(db: sqlite3.Connection, result: KnowledgeResult, today: date) -> tuple[str, int] | None:
    if proof := result.get("guide_improvement"):
        key, version = proof
        if not is_active(db, key, version, today):
            raise GuideLearningChanged()
        return key, version
    return None


class GuideLearning:
    def __init__(self, store: "PilotStore", release: CareHarness):
        self.store = store
        self.harness = CareHarness(release=release.release)

    def approved(self, key: str, today: date) -> int:
        definition = EXPRESSIONS.get(key)
        if not definition or not (card := self.harness.release.get(definition.card)) or not card.active(today):
            return 0
        with self.store.tx() as db:
            event = _event(db, key)
            if event and is_active(db, key, event["version"], today, self.harness.release):
                return event["version"]
        return 0

    def _proposal(self, db: sqlite3.Connection, key: str, today: date) -> dict | None:
        definition = EXPRESSIONS[key]
        card = self.harness.release.get(definition.card)
        if card is None:
            return None
        event = _event(db, key)
        count = _count(db, key, today)
        if event is None and count < MIN_VISITS:
            return None
        manifest = _manifest(key, card)
        evidence_valid = card.active(today)
        grade = _grade(self.harness, key, today) if evidence_valid else {}
        if event and event["operation"] == "publish":
            usable = evidence_valid and event["manifest"] == manifest and event["version"] > _floor(db)
            state = "active" if usable else "stale"
        else:
            state = "rolled_back" if event else "pending"
        return {
            "id": key, "label": definition.label, "state": state,
            "evidence": {"title": card.title, "publisher": card.publisher, "source_title": card.source_title,
                         "url": card.url, "section": card.section, "review_by": card.review_by.isoformat()},
            "threshold_met": count >= MIN_VISITS,
            "grade": grade,
            "can_publish": state != "active" and count >= MIN_VISITS and grade.get("passed", False),
            "can_rollback": state in {"active", "stale"},
            "basis": _digest([key, state, manifest, event["version"] if event else None]),
            **({"revision": event["version"], "author": event["author"], "at": event["at"]} if event else {}),
        }

    def list(self, token: str, today: date) -> dict:
        with self.store.tx() as db:
            self.store._actor(db, token, "terminal")
            return {"window_days": LOOKBACK_DAYS, "threshold": MIN_VISITS, "items": [
                proposal for key in EXPRESSIONS if (proposal := self._proposal(db, key, today))
            ]}

    def release(self, token: str, today: date, key: str, operation: str, basis: str, attempt: str) -> dict:
        if key not in EXPRESSIONS or operation not in {"publish", "rollback"}:
            raise WorkflowError(400, "找不到这项公开资料表达改进。")
        with self.store.tx(write=True) as db:
            actor = self.store._actor(db, token, "terminal")
            fingerprint = _digest([key, operation, basis])
            replay = db.execute(
                "SELECT version,actor_id,fingerprint FROM followup_guide_improvements WHERE attempt=?",
                (attempt,),
            ).fetchone()
            if replay:
                if (replay["actor_id"], replay["fingerprint"]) != (actor["id"], fingerprint):
                    raise WorkflowError(409, "本次请求已用于另一项资料改进。")
                if replay["version"] <= _floor(db):
                    raise WorkflowError(409, "这次记录来自备份。请重新核对后发布。")
                return {"revision": replay["version"]}
            current = self._proposal(db, key, today)
            if not (current and current["basis"] == basis and current["can_" + operation]):
                raise WorkflowError(409, "资料、评测或发布状态已有变化。请重新核对。")
            card = self.harness.release.get(EXPRESSIONS[key].card)
            if card is None:
                raise WorkflowError(409, "当前版本没有这项资料。")
            saved = db.execute(
                """INSERT INTO followup_guide_improvements
                   (attempt,expression,operation,manifest,actor_id,author,at,fingerprint) VALUES (?,?,?,?,?,?,?,?)
                   RETURNING version""",
                (attempt, key, operation, _manifest(key, card), actor["id"], actor["label"], utc_now(), fingerprint),
            ).fetchone()
            self.store._audit(db, actor["id"], None, "guide_expression_" + operation)
            return {"revision": saved["version"]}
