"""Read the evidence for a doctor's current report or trend review."""

import base64
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Literal, TypedDict

from anyio import move_on_after, to_thread

from .clinical_rag import (
    GLUCOSE_LABELS,
    GLUCOSE_TOPIC,
    MEDICAL_DECISION,
    Citation,
    ExplicitIndicator,
    active_clinical_card,
    clinical_query,
    clinical_term,
    explicit_glucose_selector,
    glucose_lookup_needs_clarification,
    glucose_pair_followup,
    glucose_selector_for,
    knowledge_citation,
    match_clinical,
    needs_separate_indicators,
    record_citation,
    scoped_indicators,
    sources_for_topic,
)
from .clinical_records import ClinicalRead, RecordKind, read_hospital_excerpts
from .discharge import VisitAuthority, hospital_namespace
from .handoff import HospitalDataError, HospitalReader
from .handoff_store import ClinicalQuery, ClinicalSource, GlucoseLookup, GlucoseSelector
from .learning import base_topic
from .pilot_cadence import FollowupCadence
from .pilot_evidence_planning import (
    PLAN_SECONDS,
    EvidencePlanning,
    EvidenceReadPlan,
    execute_evidence_plan,
)
from .pilot_store import PilotStore
from .store import WorkflowError, utc_now

CONTEXT_SECONDS = 15 * 60
FINAL_CHECK_SECONDS = 0.5
TREND_LABELS = {"better": "好些了", "same": "差不多", "worse": "变重了", "unsure": "说不清"}


class EvidenceContinuationChanged(WorkflowError):
    def __init__(self):
        super().__init__(409, "请写明要核对的指标再查。")


class EvidenceReadBusy(WorkflowError):
    def __init__(self):
        super().__init__(503, "暂时无法核对近况和资料是否仍为当前版本，请重试。")


def _evidence_time_left(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise EvidenceReadBusy()
    return remaining


@dataclass(frozen=True)
class EvidenceTarget:
    visit: str
    revision: int
    kind: Literal["report", "trend"]
    item: str
    basis: str


class SourceGroup(TypedDict):
    kind: str
    state: str
    citations: list[Citation]


@dataclass(frozen=True)
class EvidenceScope:
    proof: str
    binding: VisitAuthority | None
    withdrawn: bool
    reports: list[Citation]


def _patient_groups(scope: EvidenceScope) -> list[SourceGroup]:
    return [{"kind": "patient", "state": "available" if scope.reports else "empty", "citations": scope.reports}]


def _encounter_note(groups: list[SourceGroup]) -> str:
    encounters = [
        {entry.get("encounter", "") for entry in group["citations"]}
        for group in groups if group["kind"] in {"record", "followup"} and group["citations"]
    ]
    if len(encounters) != 2:
        return ""
    if len(encounters[0]) != 1 or "" in encounters[0] or encounters[0] != encounters[1]:
        return "院内病历和问卷不能确认属于同次就诊。请分别核对日期和就诊。"
    return ""


def _context_signature(key: bytes, session: str, proof: str, payload: str) -> str:
    material = f"pilot-evidence-v1:{session}:{proof}:{payload}".encode()
    return hmac.new(key, material, hashlib.sha256).hexdigest()


def _continuation(key: bytes, session: str, proof: str, query: ClinicalQuery | None) -> str:
    if not query:
        return ""
    payload = json.dumps({"until": int(time.time()) + CONTEXT_SECONDS, "query": query}, separators=(",", ":"))
    value = base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")
    return value + "." + _context_signature(key, session, proof, value)


def _previous_query(key: bytes, session: str, proof: str, continuation: str) -> ClinicalQuery | None:
    if not continuation:
        return None
    value, _, signature = continuation.partition(".")
    if not (re.fullmatch(r"[A-Za-z0-9_-]+", value) and re.fullmatch(r"[0-9a-f]{64}", signature)
            and hmac.compare_digest(signature, _context_signature(key, session, proof, value))):
        raise EvidenceContinuationChanged()
    previous = json.loads(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)))
    if previous["until"] < int(time.time()):
        raise EvidenceContinuationChanged()
    return previous["query"]


def _self_report(
    checkin: str, amendment: str | None, body: str, trend: str | None, at: str, day: str = "", *, historical: bool = False,
) -> Citation:
    version = amendment or "original"
    label = f"患者{'更正' if amendment else '自报'} · {TREND_LABELS[trend]}" if trend else "患者补充"
    return {"reference": f"checkin:{checkin}:{version}", "source_type": "patient_history" if historical else "patient",
            "label": "签发时对应的" + label if historical else label,
            "text": body or ("患者仅选择了变化。" if trend else "暂无原补充文字。"),
            "dated": day or at, "version": version}


def _requested(question: str, previous: ClinicalQuery | None, reports: list[Citation]) -> tuple[ClinicalQuery | None, str]:
    if question:
        term = clinical_term(question)
        return clinical_query(question, previous, term=term), term
    topics = {base_topic(report["text"]) for report in reports if report.get("source_type") == "patient"} - {""}
    if len(topics) == 1:
        return {"kind": "combined", "topic": topics.pop(), "carry": "combined"}, ""
    return None, ""


def _indicator_plan(requests: list[list[ClinicalSource]]) -> EvidenceReadPlan:
    kinds: tuple[RecordKind, ...] = ("record", "followup")
    counts: dict[RecordKind, int] = {kind: sum(kind in wanted for wanted in requests) for kind in kinds}
    required: tuple[RecordKind, ...] = tuple(kind for kind in kinds if counts[kind])
    return EvidenceReadPlan(required, {kind: counts[kind] for kind in required})


def _indicator_title(query: ClinicalQuery | None, topic: str, default: str) -> str:
    selector = glucose_selector_for(query, topic)
    return GLUCOSE_LABELS[selector] if selector else default


class PilotEvidence:
    def __init__(self, store: PilotStore, cadence: FollowupCadence, hospital: HospitalReader | None, *, enabled: bool,
                 planning: EvidencePlanning | None = None):
        self.store = store
        self.planning = planning
        self.execution = planning or EvidencePlanning()
        self._context_key = secrets.token_bytes(32)
        self.cadence = cadence
        self.hospital = hospital
        self.enabled = enabled
        self.namespace = hospital_namespace(hospital.base) if hospital else ""

    def _snapshot(self, db: sqlite3.Connection, session: str, target: EvidenceTarget) -> EvidenceScope:
        actor = self.store._actor(db, session, "doctor")
        row = self.store._visit(db, actor, target.visit)
        if target.kind == "report":
            report = self.store._pending_report(db, row, target.revision, target.item, target.basis)
            version = report["amendment_id"]
            reports = [_self_report(report["id"], version, report["body"], report["trend"],
                                    report["amended_at"] if version else report["at"])]
            related = self.store._signed_reply_contexts(db, row["id"], row["patient_id"], [report["id"]]).get(report["id"])
            if related:
                reports[0]["label"] = "患者更正的补充" if version else "患者对医生回复的补充"
                historical = related["signed_source"]
                reports.append(_self_report(related["checkin"], related["amendment"], historical["body"],
                                            historical["trend"], historical["at"], historical=True))
                reports.append({
                    "reference": f"checkin-reply:{related['checkin']}:{related['amendment'] or 'original'}",
                    "label": f"对应医生原回复 · {related['author']}", "text": related["body"], "dated": related["at"],
                    "version": related["amendment"] or "original",
                })
            proof = self.store._report_draft_basis(db, actor, row, report)
        else:
            evidence, versions = self.cadence._pending_review(db, row, target.revision, target.item, target.basis)
            reports = []
            for item in evidence[-3:]:
                current = item.get("correction") or item
                reports.append(_self_report(item["id"], versions[item["day"]], current["body"], current["trend"],
                                            current.get("captured_at") or current["at"], item["day"]))
            proof = self.cadence._review_draft_basis(db, actor, row, target.item, evidence, versions)
        withdrawn = bool(row["withdrawn"])
        proof = hashlib.sha256(f"{proof}:{withdrawn}".encode()).hexdigest()
        return EvidenceScope(proof, self.store._bound_source(db, target.visit, target.revision), withdrawn, reports)

    def current(self, session: str, target: EvidenceTarget, proof: str = "", *, audit: bool = False,
                receipts: tuple[str, ...] = (), deadline: float | None = None) -> EvidenceScope:
        try:
            timeout = min(5, _evidence_time_left(deadline)) if deadline is not None else 5
            with self.store.tx(write=audit, timeout=timeout) as db:
                scope = self._snapshot(db, session, target)
                if proof and scope.proof != proof:
                    raise WorkflowError(409, "病例归属或依据已更新，请重新核对。")
                if deadline is not None:
                    _evidence_time_left(deadline)
                if audit:
                    actor = self.store._actor(db, session, "doctor")
                    event = f"doctor_read_followup_evidence_{target.kind}:{target.item}:{scope.proof}"
                    self.store._audit(db, actor["id"], target.visit, event)
                    for step in receipts:
                        self.store._audit(db, actor["id"], target.visit, f"doctor_evidence_plan:{step}")
                return scope
        except sqlite3.OperationalError as problem:
            if (getattr(problem, "sqlite_errorcode", 0) & 0xFF) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            raise EvidenceReadBusy() from problem

    async def _current_before(self, deadline: float, *args, **kwargs) -> EvidenceScope:
        work = partial(self.current, *args, **kwargs, deadline=deadline)
        with move_on_after(_evidence_time_left(deadline)) as limit:
            scope = await to_thread.run_sync(work, abandon_on_cancel=True)
            if not limit.cancel_called:
                return scope
        raise EvidenceReadBusy()

    def _read(self, scope: EvidenceScope, kind: RecordKind) -> ClinicalRead:
        binding = scope.binding
        if scope.withdrawn or binding is None or not self.enabled:
            state = "stopped" if scope.withdrawn else "unbound" if binding is None else "disabled"
            return {"state": state, "excerpts": [], "read_at": ""}
        if not self.hospital or self.namespace != binding["namespace"]:
            return {"state": "offline", "excerpts": [], "read_at": ""}
        try:
            excerpts = read_hospital_excerpts(self.hospital, binding["subject"], kind)
        except HospitalDataError as problem:
            return {"state": problem.state, "excerpts": [], "read_at": ""}
        return {"state": "live", "excerpts": excerpts, "read_at": utc_now()}

    @staticmethod
    def _hospital_group(kind: RecordKind, read: ClinicalRead, target: EvidenceTarget,
                        topic: str, term: str, *, glucose: GlucoseSelector | None = None) -> SourceGroup:
        if read["state"] != "live":
            return {"kind": kind, "state": read["state"], "citations": []}
        matching = match_clinical(read["excerpts"], active_clinical_card(topic), term, glucose=glucose)
        citations = []
        for row in matching[:2]:
            citation = record_citation(target.revision, kind, read, row)
            citation["encounter"] = row["encounter"]
            citations.append(citation)
        return {"kind": kind, "state": "available" if citations else "empty", "citations": citations}

    async def _read_plan(self, scope: EvidenceScope, plan: EvidenceReadPlan, verify: Callable[[], None],
                         receipts: list[str], deadline: float) -> dict[RecordKind, ClinicalRead]:
        read = partial(self._read, scope)
        reads = await execute_evidence_plan(plan, lambda kind: self.execution.read_source(read, kind, verify, deadline))
        if (self.planning and len(plan.required) > 1
                and self.hospital and scope.binding and self.namespace == scope.binding["namespace"]):
            receipts.extend(await self.planning.repair(plan, reads, read, verify, deadline))
        return reads

    async def _grouped_answer(self, scope: EvidenceScope, target: EvidenceTarget, query: ClinicalQuery,
                              verify: Callable[[], None], receipts: list[str], deadline: float) -> dict:
        by_topic = {topic: sources_for_topic(query, topic) for topic in query.get("topics", [])}
        if query.get("choose_topic"):
            options = [
                {"topic": topic, "title": _indicator_title(query, topic, card.title)}
                for topic in by_topic if (card := active_clinical_card(topic))
            ]
            return {"sources": _patient_groups(scope), "topic_groups": [], "topic_choices": options if len(options) > 1 else [],
                    "next_step": "请写明要先核对的指标和来源。"}

        cards = {topic: card for topic in by_topic if (card := active_clinical_card(topic))}
        plan = _indicator_plan([by_topic[topic] for topic in cards])
        reads = await self._read_plan(scope, plan, verify, receipts, deadline)
        groups = []
        for topic, wanted in by_topic.items():
            card = cards.get(topic)
            if card is None:
                groups.append({"topic": topic, "title": "待核对的指标", "sources": [],
                               "note": "这个指标的本地资料待复核。可以写明名称，单独核对院内原文。"})
                continue
            glucose = glucose_selector_for(query, topic)
            lanes = [self._hospital_group(kind, reads[kind], target, topic, "", glucose=glucose)
                     for kind in plan.required if kind in wanted]
            if "knowledge" in wanted:
                lanes.append({"kind": "knowledge", "state": "available", "citations": [knowledge_citation(card)]})
            groups.append({"topic": topic, "title": _indicator_title(query, topic, card.title),
                           "sources": lanes, "note": _encounter_note(lanes)})
        return {"sources": _patient_groups(scope) if plan.required else [], "topic_groups": groups, "next_step": ""}

    async def _explicit_answer(self, scope: EvidenceScope, target: EvidenceTarget, items: list[ExplicitIndicator],
                               verify: Callable[[], None], receipts: list[str], deadline: float) -> dict:
        plan = _indicator_plan([item.sources for item in items])
        reads = await self._read_plan(scope, plan, verify, receipts, deadline)
        groups = []
        for index, item in enumerate(items, 1):
            lanes = [
                self._hospital_group(kind, reads[kind], target, "", item.term,
                                     glucose=item.glucose or explicit_glucose_selector(item.title))
                for kind in plan.required if kind in item.sources
            ]
            if "knowledge" in item.sources:
                card = active_clinical_card(item.topic)
                lanes.append({"kind": "knowledge", "state": "available" if card else "empty",
                              "citations": [knowledge_citation(card)] if card else []})
            groups.append({"topic": item.glucose or item.topic or f"indicator-{index}", "title": item.title,
                           "sources": lanes, "note": _encounter_note(lanes)})
        return {"sources": _patient_groups(scope) if plan.required else [], "topic_groups": groups, "next_step": ""}

    async def _single_answer(self, scope: EvidenceScope, target: EvidenceTarget, query: ClinicalQuery | None,
                             term: str, question: str, verify: Callable[[], None], receipts: list[str],
                             deadline: float) -> dict:
        topic = query["topic"] if query else ""
        groups = _patient_groups(scope) if not query or query["kind"] != "knowledge" else []
        card = active_clinical_card(topic)
        glucose = glucose_selector_for(query, topic)
        have_indicator = bool(term or card)
        reads: tuple[RecordKind, ...] = ()
        if query and have_indicator:
            if query["kind"] == "combined":
                reads = ("record", "followup")
            elif query["kind"] == "record":
                reads = ("record",)
            elif query["kind"] == "followup":
                reads = ("followup",)
        if reads:
            plan = EvidenceReadPlan(reads, dict.fromkeys(reads, 1))
            results = await self._read_plan(scope, plan, verify, receipts, deadline)
            groups.extend(self._hospital_group(kind, result, target, topic, term, glucose=glucose)
                          for kind, result in results.items())
        if query and have_indicator:
            groups.append({"kind": "knowledge", "state": "available" if card else "empty",
                           "citations": [knowledge_citation(card)] if card else []})
        if question and MEDICAL_DECISION.search(question):
            next_step = "可以核对原始记录和医学出处。诊断、治疗和用药由负责医护核对。"
        elif not have_indicator:
            next_step = "如需核对院内资料，请写明指标名称。"
        elif any(group["kind"] in reads and group["state"] in {"offline", "busy", "denied", "invalid"} for group in groups):
            next_step = "院内部分资料暂未核实。可继续看患者近况和已找到的医学出处。"
        elif any(group["kind"] in reads and group["citations"] for group in groups):
            next_step = "院内资料按各自就诊列出。请核对日期及其与本次随访的关联。"
        elif reads and scope.binding is None:
            next_step = "这份计划未绑定院内资料。可核对已确认的纸面材料和这次患者近况。"
        elif not any(group["citations"] for group in groups):
            next_step = "未找到对应资料，可换一个指标或核对原件。"
        else:
            next_step = ""
        title = _indicator_title(query, topic, card.title if card else "")
        return {"sources": groups, "next_step": next_step, "topic": title}

    async def ask(self, session: str, target: EvidenceTarget, question: str, continuation: str) -> dict:
        deadline = time.monotonic() + PLAN_SECONDS
        reads_until = deadline - min(FINAL_CHECK_SECONDS, PLAN_SECONDS / 4)
        scope = await self._current_before(deadline, session, target)
        prior = _previous_query(self._context_key, session, scope.proof, continuation)
        query, term = _requested(question, prior, scope.reports)
        medical_decision = MEDICAL_DECISION.search(question)
        indicators = scoped_indicators(question) if not medical_decision else []
        named_pair: list[GlucoseLookup] = [
            {"selector": selector, "sources": item.sources}
            for item in indicators if (selector := explicit_glucose_selector(item.title, exact=True))
        ]
        is_new_pair = len(named_pair) == 2
        old_pair = prior.get("glucose_pair", []) if prior and not medical_decision else []
        requested_pair = named_pair if is_new_pair else glucose_pair_followup(question, old_pair) if old_pair else None
        remembered: ClinicalQuery | None = query or prior
        receipts: list[str] = []

        def verify() -> None:
            self.current(session, target, scope.proof, deadline=deadline)

        if requested_pair is not None:
            if requested_pair:
                items = [
                    ExplicitIndicator(GLUCOSE_LABELS[item["selector"]], "", GLUCOSE_TOPIC,
                                      item["sources"], item["selector"])
                    for item in requested_pair
                ]
                result = await self._explicit_answer(scope, target, items, verify, receipts, reads_until)
            else:
                result = {"sources": _patient_groups(scope), "topic_groups": [],
                          "next_step": "请写明查前者还是后者。"}
            remembered = {"kind": "knowledge", "topic": "", "carry": "",
                          "glucose_pair": named_pair if is_new_pair else old_pair}
        elif not medical_decision and glucose_lookup_needs_clarification(question):
            result = {"sources": _patient_groups(scope), "topic_groups": [],
                      "next_step": "请分别写明测量时点。可核对空腹血糖、餐后血糖或餐后2小时血糖。"}
            remembered = None
        elif indicators:
            result = await self._explicit_answer(scope, target, indicators, verify, receipts, reads_until)
            # Ask for the names again on an ambiguous follow-up without persisting a private lookup term.
            remembered = {"kind": "knowledge", "topic": "", "carry": "", "needs_indicator": True}
        elif question and not medical_decision and needs_separate_indicators(question):
            result = {"sources": _patient_groups(scope), "topic_groups": [],
                      "next_step": "请分别写明每次要核对的指标和来源，再查证。"}
            remembered = None
        elif query and query.get("topics"):
            result = await self._grouped_answer(scope, target, query, verify, receipts, reads_until)
            if query.get("choose_topic") and prior and query.get("topics") == prior.get("topics"):
                remembered = prior
        else:
            result = await self._single_answer(scope, target, query, term, question, verify, receipts, reads_until)
        # Verify the same assignment and evidence after I/O and audit only the scope.
        await self._current_before(deadline, session, target, scope.proof, audit=True, receipts=tuple(receipts))
        return {**result, "scope": scope.proof,
                "continuation": _continuation(self._context_key, session, scope.proof, remembered)}
