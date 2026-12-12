import hashlib
import hmac
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from .clinical_records import FHIR_ID
from .discharge import VisitAuthority, hospital_namespace
from .handoff import HospitalDataError, HospitalReader
from .pilot_store import PilotStore, local_day
from .previsit_profiles import LEGACY_SPECIALTY
from .store import WorkflowError, utc_now

HISTORY_LIMIT = 5


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _latest_round(db, visit: str):
    return db.execute(
        """SELECT r.id,r.specialty,e.version FROM previsit_rounds r JOIN orthopedic_round_events e ON e.round_id=r.id
           WHERE r.visit_id=? ORDER BY r.sequence DESC,e.version DESC LIMIT 1""", (visit,),
    ).fetchone()


def require_round(current, expected: str | None) -> str:
    code = current["specialty"] if current else LEGACY_SPECIALTY
    actual = current["id"] if current else ""
    if (expected is None and code != LEGACY_SPECIALTY) or (expected is not None and expected != actual):
        raise WorkflowError(409, "接诊轮次已变更，请重新读取后核对科室。")
    return code


def _code_hash(code: str, record: dict) -> str:
    return _digest(code if record["legacy"] else [record["specialty"], record["id"], code])


def signed_history(db, visit: str, *, specialty: str, through: int | None = None) -> list[dict]:
    rows = db.execute(
        """SELECT r.id,r.sequence,r.specialty,r.legacy,e.version,e.payload FROM previsit_rounds r
           JOIN orthopedic_round_events e ON e.round_id=r.id AND e.operation='sign'
           WHERE r.visit_id=? AND r.specialty=? AND (? IS NULL OR r.sequence<=?) ORDER BY r.sequence DESC LIMIT ?""",
        (visit, specialty, through, through, HISTORY_LIMIT),
    )
    return [{**json.loads(row["payload"]), **dict(row)} for row in rows]


ReplacementLookup = Callable[[VisitAuthority, VisitAuthority], str]


class _NeedsReplacement(Exception):
    def __init__(self, old: VisitAuthority, new: VisitAuthority):
        super().__init__("Replacement lookup required")
        self.old = old
        self.new = new


class ChartContinuity:
    def __init__(self, store: PilotStore, hospital: HospitalReader | None):
        self.store = store
        self.hospital = hospital
        self.namespace = hospital_namespace(hospital.base) if hospital else ""

    @staticmethod
    def _incoming(db, target: str):
        return db.execute(
            """SELECT l.*,r.specialty FROM orthopedic_chart_links l
               JOIN previsit_rounds r ON r.id=l.source_round AND r.visit_id=l.source_visit
               WHERE l.target_visit=?
               AND NOT EXISTS (SELECT 1 FROM orthopedic_chart_unlinks u WHERE u.link_id=l.id)""",
            (target,),
        ).fetchone()

    def linked_specialty(self, db, visit: str) -> str:
        incoming = self._incoming(db, visit)
        return incoming["specialty"] if incoming else ""

    def _case(self, db, prior: str):
        return db.execute(
            """SELECT v.*,p.appointment,t.nurse_id FROM visits v
               JOIN plans p ON p.visit_id=v.id AND p.revision=v.revision
               JOIN visit_staffing t ON t.visit_id=v.id WHERE v.id=?""",
            (prior,),
        ).fetchone()

    def _ancestors(self, db, visit: str) -> list[str]:
        parent = self._incoming(db, visit)
        return [parent["id"], *json.loads(parent["ancestors"])][:HISTORY_LIMIT - 1] if parent else []

    @staticmethod
    def _hospital_grant(db, doctor: str, bound: VisitAuthority) -> bool:
        return db.execute(
            "SELECT 1 FROM hospital_followup_grants WHERE account_id=? AND namespace=? AND subject=?",
            (doctor, bound["namespace"], bound["subject"]),
        ).fetchone() is not None

    def _identity(self, db, doctor: str, target, bound: VisitAuthority | None, source, specialty: str) -> str:
        if (not source or source["id"] == target["id"] or source["appointment"] >= target["appointment"]
                or not (source_round := _latest_round(db, source["id"])) or source_round["specialty"] != specialty
                or (not source["withdrawn"] and source["appointment"] >= local_day().isoformat())):
            return ""
        if source["withdrawn"] and db.execute(
            "SELECT 1 FROM followup_backup_current WHERE visit_id=? AND revision=?",
            (source["id"], source["revision"]),
        ).fetchone():
            return ""
        old = self.store._bound_source(db, source["id"], source["revision"])
        if not old:
            return "paper" if source["coordinator_id"] == doctor == target["coordinator_id"] else ""
        if not old or not bound or old["reference"] == bound["reference"]:
            return ""
        if old["namespace"] != bound["namespace"] or doctor != target["coordinator_id"]:
            return ""
        if not self._hospital_grant(db, doctor, old):
            return ""
        return "hospital" if old["subject"] == bound["subject"] else "replacement"

    def _replacement(self, old: VisitAuthority, new: VisitAuthority) -> str:
        if self.hospital is None or old["namespace"] != self.namespace or new["namespace"] != self.namespace:
            raise WorkflowError(409, "需要从原医院系统核对患者档案替换关系。")
        try:
            source = self.hospital.patient_identity(old["subject"])
            target = self.hospital.patient_identity(new["subject"])
        except HospitalDataError:
            raise WorkflowError(409, "暂时无法从医院核对患者档案替换关系。请恢复连接后重试。") from None

        def identity(resource, subject, active):
            meta = resource.get("meta")
            version = meta.get("versionId") if isinstance(meta, dict) else None
            links = resource.get("link")
            if (resource.get("id") != subject or resource.get("active") is not active
                    or not isinstance(version, str) or not FHIR_ID.fullmatch(version)
                    or not isinstance(links, list) or resource.get("modifierExtension") or resource.get("implicitRules")):
                raise WorkflowError(409, "院内患者资料未能证明档案替换关系。")
            pairs = []
            for link in links:
                if not isinstance(link, dict) or link.get("modifierExtension") or not isinstance(link.get("other"), dict):
                    raise WorkflowError(409, "院内患者档案替换关系格式有误。")
                kind, other = link.get("type"), link["other"].get("reference")
                if kind not in ("replaced-by", "replaces", "refer", "seealso") or not isinstance(other, str):
                    raise WorkflowError(409, "院内患者档案替换关系格式有误。")
                if other.startswith("Patient/") and link["other"].get("type", "Patient") != "Patient":
                    raise WorkflowError(409, "院内患者档案链接的资源类型不一致。")
                pairs.append((kind, other))
            return version, pairs

        before, outgoing = identity(source, old["subject"], False)
        after, incoming = identity(target, new["subject"], True)
        if ([reference for kind, reference in outgoing if kind == "replaced-by"] != ["Patient/" + new["subject"]]
                or incoming.count(("replaces", "Patient/" + old["subject"])) != 1
                or any(kind == "replaced-by" for kind, _ in incoming)):
            raise WorkflowError(409, "院内尚无可确认的双向档案替换记录。")
        return _digest([self.namespace, old["subject"], new["subject"], before, after])

    def read_with_replacement(self, project: Callable[[ReplacementLookup], dict]) -> dict:
        """Repeat the local projection after an external read, using only that pair's proof."""
        def request(old: VisitAuthority, new: VisitAuthority) -> str:
            raise _NeedsReplacement(old, new)

        try:
            return project(request)
        except _NeedsReplacement as pending:
            old, new = pending.old, pending.new

        failure = None
        proof = ""
        try:
            proof = self._replacement(old, new)
        except WorkflowError as exc:
            failure = exc

        def checked(current_old: VisitAuthority, current_new: VisitAuthority) -> str:
            if (old, new) != (current_old, current_new):
                raise WorkflowError(409, "要核对的患者档案已更新。请重新读取。")
            if failure:
                raise failure
            return proof

        return project(checked)

    def history(self, db, plan, bound: VisitAuthority | None, lookup: ReplacementLookup, *, specialty: str) -> list[dict]:
        history = []
        verified_replacement = False
        current_doctor = plan["coordinator_id"]
        expected: list[str] | None = None
        # Every edge is verified before reading its chart. A short remembered chain bounds the amount read.
        for _ in range(HISTORY_LIMIT):
            edge = self._incoming(db, plan["id"])
            if edge is None or edge["specialty"] != specialty:
                break
            if expected is not None and (not expected or expected.pop(0) != edge["id"]):
                break
            if expected is None:
                expected = json.loads(edge["ancestors"])
            source = self._case(db, edge["source_visit"])
            if (not source or source["revision"] != edge["source_revision"]
                    or self._identity(db, plan["coordinator_id"], plan, bound, source, specialty) != edge["mode"]):
                break
            old_bound = self.store._bound_source(db, source["id"], source["revision"])
            if old_bound and not self._hospital_grant(db, current_doctor, old_bound):
                break
            if not old_bound and source["coordinator_id"] != current_doctor:
                break
            if edge["mode"] == "replacement":
                if verified_replacement or old_bound is None or bound is None:
                    break
                try:
                    lookup(old_bound, bound)
                except WorkflowError:
                    break
                verified_replacement = True
            anchor = db.execute(
                """SELECT r.sequence FROM orthopedic_rounds r JOIN orthopedic_round_events e ON e.round_id=r.id
                   WHERE r.id=? AND r.visit_id=? AND e.version=? AND e.operation='sign'""",
                (edge["source_round"], source["id"], edge["source_version"]),
            ).fetchone()
            if anchor is None:
                break
            history.extend(signed_history(db, source["id"], specialty=specialty, through=anchor["sequence"]))
            if len(history) >= HISTORY_LIMIT:
                break
            plan = source
            bound = old_bound
        return history[:HISTORY_LIMIT]

    def _target(self, db, token: str, visit: str, role: str):
        actor = self.store._actor(db, token, role)
        current = self.store._visit(db, actor, visit)
        self.store._require_recovered_plan(db, current)
        bound = self.store._bound_source(db, visit, current["revision"])
        if not current["nurse_id"] or (bound and not self.store._bound_granted(db, current, bound)):
            raise WorkflowError(403, "请由医院核对患者和当前随访团队。")
        return actor, current, bound

    @staticmethod
    def _observation(state: str, summary: str, action: str, **details) -> dict:
        return {"state": state, "status": "warning" if state == "review" else "success",
                "summary": summary, "next_actions": [action], **details}

    @staticmethod
    def _basis(source, record, ancestors, proof="") -> str:
        return _digest([source["id"], source["revision"], record["id"], record["version"], ancestors, proof])

    def candidates(self, token: str, visit: str, prior: str, expected: str | None) -> dict:
        return self.read_with_replacement(lambda lookup: self._candidates(token, visit, prior, expected, lookup))

    def _candidates(self, token: str, visit: str, prior: str, expected: str | None, lookup: ReplacementLookup) -> dict:
        with self.store.tx() as db:
            actor, plan, bound = self._target(db, token, visit, "doctor")
            specialty = require_round(_latest_round(db, visit), expected)
            incoming = self._incoming(db, visit)
            if incoming:
                visible = bool(self.history(db, plan, bound, lookup, specialty=specialty))
                return self._observation("linked" if visible else "review", "已接续原病历。" if visible else "原病历已变更，请重新核对。",
                                         "review_history" if visible else "review_link",
                                         link=incoming["id"], revision=plan["revision"], candidates=[], hospital=bool(bound))
            candidates = []
            if bound and not plan["withdrawn"]:
                options = [{"id": prior}] if prior else db.execute(
                    """SELECT v.id FROM hospital_plan_sources h JOIN visits v ON v.id=h.visit_id AND v.revision=h.revision
                       JOIN plans p ON p.visit_id=v.id AND p.revision=v.revision
                       WHERE h.namespace=? AND h.subject=? AND p.appointment<? AND v.id!=?
                       ORDER BY p.appointment DESC,v.id LIMIT 25""",
                    (bound["namespace"], bound["subject"], plan["appointment"], visit),
                )
                for option in options:
                    source = self._case(db, option["id"])
                    mode = self._identity(db, actor["id"], plan, bound, source, specialty)
                    if not mode or (mode != "hospital" and not prior):
                        continue
                    records = signed_history(db, source["id"], specialty=specialty)
                    if records:
                        record = records[0]
                        proof = ""
                        if mode == "replacement":
                            old = self.store._bound_source(db, source["id"], source["revision"])
                            if old is None:
                                continue
                            proof = lookup(old, bound)
                        ancestors = self._ancestors(db, source["id"])
                        candidates.append({"visit": source["id"], "appointment": record["signed"]["appointment"],
                                           "author": record["signed"]["author"], "basis": self._basis(source, record, ancestors, proof)})
            summary = ("请选择需接续的原随访。" if candidates else "暂时没有已核对的院内候选。") if bound else "可使用原纸面随访的接续码。"
            return self._observation("available", summary,
                                     "select_prior" if candidates else "continue_current",
                                     revision=plan["revision"], candidates=candidates, hospital=bool(bound))

    def handoff_code(self, token: str, visit: str, key: str, fields: dict) -> dict:
        code = hmac.digest(token.encode(), key.encode(), "sha256").hex()[:32]
        now = datetime.now(UTC)
        with self.store.tx(write=True) as db:
            actor, plan, bound = self._target(db, token, visit, "patient")
            current = _latest_round(db, visit)
            specialty = require_round(current, fields.get("round"))
            if fields and (not current or fields["version"] != str(current["version"]) or fields["revision"] != str(plan["revision"])):
                raise WorkflowError(409, "接诊记录已更新，请核对签署内容后再生成接续码。")
            records = signed_history(db, visit, specialty=specialty)
            if bound or not records:
                raise WorkflowError(409, "请从已有医生签署的纸面随访生成接续码。")
            hashed = _code_hash(code, records[0])
            saved = db.execute("SELECT * FROM orthopedic_handoff_codes WHERE id=?", (key,)).fetchone()
            if saved:
                if ((saved["visit_id"], saved["actor_id"], saved["code_hash"]) != (visit, actor["id"], hashed)
                        or saved["revision"] != plan["revision"] or json.loads(saved["ancestors"]) != self._ancestors(db, visit)
                        or saved["expires"] <= now.isoformat()):
                    raise WorkflowError(409, "原接续码已失效，请重新生成。")
                expires = saved["expires"]
            else:
                expires = (now + timedelta(minutes=15)).isoformat()
                db.execute("INSERT INTO orthopedic_handoff_codes VALUES (?,?,?,?,?,?,?)",
                           (key, visit, plan["revision"], actor["id"], hashed, json.dumps(self._ancestors(db, visit)), expires))
                self.store._audit(db, actor["id"], visit, "ortho_handoff_code_issued")
            return self._observation("issued", "接续码 15 分钟内有效。", "give_code_to_doctor",
                                     code=code, expires=expires, visit=visit)

    def _write_scope(self, db, actor, plan, bound, fields):
        if (str(plan["revision"]) != fields["revision"] or fields["confirmed"] != "1"
                or fields["assignment"] != self.store._reply_draft_scope(db, actor, plan["id"], bound)):
            raise WorkflowError(409, "随访版本或接手人已变更，请重新读取后核对。")
        return require_round(_latest_round(db, plan["id"]), fields.get("round"))

    def link(self, token: str, visit: str, key: str, fields: dict) -> dict:
        request_hash = _digest([visit, fields])
        prior = fields["prior"]
        proposed = None
        with self.store.tx() as db:
            actor, plan, bound = self._target(db, token, visit, "doctor")
            if saved := db.execute("SELECT * FROM orthopedic_chart_links WHERE id=?", (key,)).fetchone():
                return self._replay_link(saved, visit, actor["id"], request_hash)
            specialty = self._write_scope(db, actor, plan, bound, fields)
            source = self._case(db, prior)
            if self._identity(db, actor["id"], plan, bound, source, specialty) == "replacement":
                old = self.store._bound_source(db, prior, source["revision"])
                if old is None or bound is None:
                    raise WorkflowError(409, "患者档案已更新，请重新核对院内替换关系。")
                proposed = (old, bound)
        proof_hash = self._replacement(*proposed) if proposed else ""
        with self.store.tx(write=True) as db:
            actor, plan, bound = self._target(db, token, visit, "doctor")
            saved = db.execute("SELECT * FROM orthopedic_chart_links WHERE id=?", (key,)).fetchone()
            if saved:
                return self._replay_link(saved, visit, actor["id"], request_hash)
            specialty = self._write_scope(db, actor, plan, bound, fields)
            if plan["withdrawn"] or self._incoming(db, visit):
                raise WorkflowError(409, "当前随访已接续或停止，请重新读取记录。")
            source = self._case(db, prior)
            mode = self._identity(db, actor["id"], plan, bound, source, specialty)
            if not mode:
                raise WorkflowError(409, "原随访的患者身份或接续范围无法确认，请核对院内记录。")
            records = signed_history(db, prior, specialty=specialty)
            if not records:
                raise WorkflowError(409, "原随访缺少医生签署，请核对原记录。")
            record = records[0]
            code_id = None
            ancestors = self._ancestors(db, prior)
            if mode == "paper":
                proof = fields.get("proof", "")
                code = db.execute("SELECT * FROM orthopedic_handoff_codes WHERE code_hash=?",
                                  (_code_hash(proof, record),)).fetchone()
                if not code or code["expires"] <= datetime.now(UTC).isoformat() or code["visit_id"] != prior:
                    raise WorkflowError(409, "请核对原随访编号和患者提供的有效接续码。")
                code_id = code["id"]
                if code_id and (code["revision"] != source["revision"] or code["actor_id"] != source["patient_id"]
                                or json.loads(code["ancestors"]) != ancestors
                                or db.execute("SELECT 1 FROM orthopedic_chart_links WHERE code_id=?", (code_id,)).fetchone()):
                    raise WorkflowError(409, "原随访已更新或接续码已使用，请从原入口重新生成。")
            if mode == "replacement" and (not proposed or proposed != (
                self.store._bound_source(db, prior, source["revision"]), bound,
            )):
                raise WorkflowError(409, "患者档案已更新，请重新核对院内替换关系。")
            used = db.execute(
                """SELECT 1 FROM orthopedic_chart_links l WHERE l.source_visit=?
                   AND NOT EXISTS (SELECT 1 FROM orthopedic_chart_unlinks u WHERE u.link_id=l.id)""",
                (prior,),
            ).fetchone()
            if used:
                raise WorkflowError(409, "这份原随访已接续，请核对原记录。")
            if mode != "paper" and fields.get("basis") != self._basis(source, record, ancestors, proof_hash):
                raise WorkflowError(409, "原病历已更新，请重新读取可接续的记录。")
            db.execute("INSERT INTO orthopedic_chart_links VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (key, prior, source["revision"], visit, record["id"], record["version"], mode, proof_hash, json.dumps(ancestors), code_id,
                        actor["id"], request_hash, utc_now()))
            self.store._audit(db, actor["id"], visit, "ortho_chart_linked")
            return self._link_receipt(key)

    def _replay_link(self, saved, visit: str, actor: str, request_hash: str) -> dict:
        if (saved["target_visit"], saved["actor_id"], saved["request_hash"]) != (visit, actor, request_hash):
            raise WorkflowError(409, "已使用这次接续请求编号，请核对原回执。")
        return self._link_receipt(saved["id"])

    def _link_receipt(self, key: str) -> dict:
        return self._observation("linked", "已保存接续关系。", "review_history", link=key)

    def unlink(self, token: str, visit: str, key: str, fields: dict) -> dict:
        request_hash = _digest([visit, fields])
        with self.store.tx(write=True) as db:
            actor, plan, bound = self._target(db, token, visit, "doctor")
            link = self._incoming(db, visit)
            saved = db.execute("SELECT * FROM orthopedic_chart_unlinks WHERE id=?", (key,)).fetchone()
            if saved:
                if saved["actor_id"] != actor["id"] or saved["request_hash"] != request_hash:
                    raise WorkflowError(409, "已使用这次撤销请求编号，请核对原回执。")
            else:
                self._write_scope(db, actor, plan, bound, fields)
                if not link or link["id"] != fields["link"]:
                    raise WorkflowError(409, "接续关系已更新，请先重新读取。")
                db.execute("INSERT INTO orthopedic_chart_unlinks VALUES (?,?,?,?,?)",
                           (key, link["id"], actor["id"], request_hash, utc_now()))
                self.store._audit(db, actor["id"], visit, "ortho_chart_unlinked")
            return self._observation("unlinked", "已停止接续原病历。", "continue_current", link=fields["link"])
