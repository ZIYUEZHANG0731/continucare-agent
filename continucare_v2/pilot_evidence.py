"""Read the evidence for a doctor's current report or trend review."""

import base64
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from threading import Lock
from typing import Literal, TypedDict

from anyio import move_on_after, to_thread

from .clinical_rag import (
    EXCLUDED_LOOKUP,
    FOLLOWUP_MATERIAL,
    GLUCOSE_LABELS,
    GLUCOSE_TOPIC,
    MEDICAL_DECISION,
    PUBLIC_REFERENCE,
    RESULT_REQUEST,
    Citation,
    ExplicitIndicator,
    active_clinical_card,
    clinical_query,
    clinical_term,
    clinical_topic_card,
    explicit_glucose_selector,
    glucose_lookup_needs_clarification,
    glucose_pair_followup,
    glucose_selector_for,
    knowledge_citation,
    match_clinical,
    needs_separate_indicators,
    recalled_indicator,
    record_citation,
    remember_indicator,
    requested_result_topics,
    scoped_indicator_followup,
    scoped_indicators,
    sources_for_topic,
)
from .clinical_records import ClinicalRead, RecordKind, read_hospital_excerpts
from .discharge import VisitAuthority, hospital_namespace
from .doctor_source_learning import (
    METRIC,
    SourceRules,
    reviewed_source_names,
    reviewed_source_rules,
    source_lookup,
)
from .handoff import HospitalDataError, HospitalReader
from .handoff_store import (
    ClinicalQuery,
    ClinicalSource,
    GlucoseLookup,
    GlucoseSelector,
    IndicatorLookup,
)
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
LITERAL_CONTEXT_SECONDS = 5 * 60
LITERAL_CONTEXT_LIMIT = 64
FINAL_CHECK_SECONDS = 0.5
TREND_LABELS = {"better": "好些了", "same": "差不多", "worse": "变重了", "unsure": "说不清"}
CURRENT_PATIENT_SOURCE = re.compile(
    r"(?:这次|本次|当前|这条)(?:患者|病人)的?(?:最新|新)?(?:自述|自报|上报|报告|近况|更正)|"
    r"(?:患者|病人)的?(?:这次|本次|当前|最新|刚刚?|刚才)(?:在(?:这里|(?:随访)?平台上?))?的?新?"
    r"(?:自述|自报|更正|(?:提交|填写|补填|上报)的?(?:近况|报告|记录)|近况|报告)|"
    r"(?:这次|本次|这条|最新)的?更正"
)
PATIENT_SOURCE_EXCLUSION = re.compile(
    r"^(?:请)?(?:先)?(?:(?:不用|不要|无需|不必|暂不|不想|别|不)(?:再)?(?:看|查|读|核对|引用|展示)|忽略|排除)\s*"
    rf"(?:{CURRENT_PATIENT_SOURCE.pattern})"
)
ALTERNATE_SOURCE_REQUEST = re.compile(r"^(?:而是|而|改为)?(?:请)?(?:只|仅)?(?:查|看|回查|重查|核对|读取|调阅)")
ALTERNATE_SOURCE_MULTIPLE = re.compile(r"(?:以及|或者|还有|及|与|和|、)(?!(?:原文|出处|读数|数值|来源|日期|版本))")
HOSPITAL_ATTRIBUTION = re.compile(r"(?:随访问卷|病历|院内记录)(?:里|中|上|内)?(?:的|记载的|记录的|填写的|所填的)?\s*$")
HOSPITAL_RECORD_SOURCE = re.compile(r"病历|出院(?:小结|摘要|记录)|院内记录|医嘱原文|医院报告")
HOSPITAL_QUESTIONNAIRE_SOURCE = re.compile(r"随访(?:问卷|记录|表)")
SOURCE_COMPARISON = re.compile(r"对比|对照|比较|分别核对|(?:有何|有什么)不同")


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


@dataclass(frozen=True)
class LiteralReadback:
    until: float
    title: str
    term: str
    kind: RecordKind
    origin: tuple[str, str]


def _patient_groups(scope: EvidenceScope) -> list[SourceGroup]:
    return [{"kind": "patient", "state": "available" if scope.reports else "empty", "citations": scope.reports}]


def _indicator_clarification(scope: EvidenceScope) -> dict:
    return {"sources": _patient_groups(scope), "topic_groups": [], "next_step": "请写明要核对的指标和来源。"}


def _citation_origin(citation: Citation) -> tuple[str, str]:
    locator = citation["reference"].split(":", 1)[1].rsplit("@", 1)[0]
    # The field position can change in a later revision of the same source document.
    resource = re.split(r"\.content\[|\.item\[|\.description$", locator, maxsplit=1)[0]
    return resource, citation.get("encounter", "")


MUTATING_REQUEST = re.compile(
    r"转发|发到|发(?:送)?给(?!我(?:看|核对)?(?:[，,。？！?!]|$))|转给|代发|"
    r"删|修改|改写|改成|改为(?!查|看|核对)|更改|替换|调换|对调|调个|互换|补填|重填|填[反错]|(?:帮我|帮忙|请|直接)更正"
)
UNCERTAIN_SOURCE = re.compile(r"记不清|分不清|说不准|猜|忘了哪|(?:问卷|病历|小结|记录|表|摘要).{0,5}还是")
NEGATED_SOURCE = re.compile(
    r"忽略|排除|不是|(?:(?<!分)别|不|不用|不要|不必|无需)(?:再)?(?:查|看|翻|读|用|调|核对|找|打开|引用)"
)
EXPLICIT_READ = re.compile(r"核对|查阅|调阅|调出|(?:记|填|写)(?:了|的)?(?:什么|啥|多少)|怎么(?:写|记|填)")
DOCUMENT_MARKERS = (re.compile(r"病历|出院|离院|小结|摘要"), re.compile(r"电话|回访|随访|问卷|登记表"))


def _read_only_question(question: str) -> str | None:
    if not NEGATED_SOURCE.search(question):
        return question
    clauses = [part.strip() for part in re.split(r"[，,；;。？！?!]", question) if part.strip()]
    negative = [part for part in clauses if NEGATED_SOURCE.search(part)]
    if len(negative) != 1:
        return None
    # Keep the action, document and metric together, even when spoken with pauses.
    # Never inherit a metric or an old continuation from a negated clause.
    excluded = negative[0]
    kept = "，".join(part for part in clauses if part != excluded)
    if not (ALTERNATE_SOURCE_REQUEST.match(kept) or EXPLICIT_READ.search(kept)):
        return None
    # Only discard an explicit, distinct document. A bare “别查” cancels the request.
    omitted = [source for source in DOCUMENT_MARKERS if source.search(excluded)]
    if len(omitted) != 1 or omitted[0].search(kept) or ALTERNATE_SOURCE_MULTIPLE.search(METRIC.sub("", kept)):
        return None
    return kept if METRIC.search(kept) or clinical_term(kept) else None


def _question_excluding_patient_source(question: str) -> str | None:
    clauses = [clause.strip() for clause in re.split(r"[，,；;。？！?!]", question) if clause.strip()]
    positive = [clause for clause in clauses if not PATIENT_SOURCE_EXCLUSION.match(clause)]
    if len(positive) == len(clauses):
        return None
    if (len(positive) == 1 and len(clauses) == 2 and ALTERNATE_SOURCE_REQUEST.match(positive[0])
            and not ALTERNATE_SOURCE_MULTIPLE.search(positive[0])):
        return positive[0]
    return ""


def _patient_source_questions(question: str) -> tuple[str, str | None]:
    routed = remainder = question
    current = False
    for match in reversed(list(CURRENT_PATIENT_SOURCE.finditer(question))):
        start, end = match.span()
        remainder = remainder[:start] + remainder[end:]
        if HOSPITAL_ATTRIBUTION.search(question[:start]):
            routed = routed[:start] + routed[end:]
        else:
            current = True
    return routed, remainder if current else None


def _hospital_next_step(reads: dict[RecordKind, ClinicalRead]) -> str:
    labels: dict[RecordKind, str] = {"record": "院内出院病历", "followup": "院内随访问卷"}
    failed = [labels[kind] for kind in labels if kind in reads
              and reads[kind]["state"] in {"offline", "busy", "invalid", "denied"}]
    if not failed:
        return ""
    source = "、".join(failed)
    return f"{source}暂未核实。如需引用，请由负责医护核对该患者对应的原件或请出具科室确认。"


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
                 planning: EvidencePlanning | None = None, source_names: dict[str, RecordKind] | None = None,
                 source_rules: SourceRules | None = None):
        self.store = store
        self.planning = planning
        self.execution = planning or EvidencePlanning()
        self.source_names = reviewed_source_names() if source_names is None else dict(source_names)
        if source_names is None and source_rules is None:
            source_rules = reviewed_source_rules()
        self.source_rules: SourceRules = dict(source_rules or {})
        self._context_key = secrets.token_bytes(32)
        self._literal_context_lock = Lock()
        self._literal_context: OrderedDict[str, LiteralReadback] = OrderedDict()
        self.cadence = cadence
        self.hospital = hospital
        self.enabled = enabled
        self.namespace = hospital_namespace(hospital.base) if hospital else ""

    def _expire_literal_context(self, now: float) -> None:
        while self._literal_context and next(iter(self._literal_context.values())).until <= now:
            self._literal_context.popitem(last=False)

    def _remember_literals(self, session: str, proof: str, positions: list[IndicatorLookup],
                           items: list[ExplicitIndicator], groups: list[dict]) -> None:
        with self._literal_context_lock:
            now = time.monotonic()
            self._expire_literal_context(now)
            for position, item, group in zip(positions, items, groups, strict=True):
                if position.get("topic") or not item.term or len(item.sources) != 1 or explicit_glucose_selector(item.title):
                    continue
                [kind] = item.sources
                if kind not in ("record", "followup"):
                    continue
                [lane] = group["sources"]
                if len(lane["citations"]) != 1 or not lane["citations"][0].get("encounter"):
                    continue
                handle = secrets.token_hex(12)
                key = _context_signature(self._context_key, session, proof, f"literal:{handle}")
                position["handle"] = handle
                self._literal_context[key] = LiteralReadback(now + LITERAL_CONTEXT_SECONDS, item.title, item.term,
                                                             kind, _citation_origin(lane["citations"][0]))
                if len(self._literal_context) > LITERAL_CONTEXT_LIMIT:
                    self._literal_context.popitem(last=False)

    def _recalled_literal(self, session: str, proof: str, handle: str) -> LiteralReadback | None:
        key = _context_signature(self._context_key, session, proof, f"literal:{handle}")
        with self._literal_context_lock:
            self._expire_literal_context(time.monotonic())
            return self._literal_context.get(key)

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
        binding = self.store._bound_source(db, target.visit, target.revision)
        authority = self.store._reply_draft_scope(db, actor, target.visit, binding)
        proof = hashlib.sha256(f"{proof}:{withdrawn}:{authority}".encode()).hexdigest()
        return EvidenceScope(proof, binding, withdrawn, reports)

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
                        topic: str, term: str, *, glucose: GlucoseSelector | None = None,
                        measurement: bool = False) -> SourceGroup:
        if read["state"] != "live":
            return {"kind": kind, "state": read["state"], "citations": []}
        card = clinical_topic_card(topic)
        if not (card or term or glucose):
            return {"kind": kind, "state": "empty", "citations": []}
        matching = match_clinical(read["excerpts"], card, term, glucose=glucose, measurement=measurement)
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
                              verify: Callable[[], None], receipts: list[str], deadline: float, *,
                              question: str) -> dict:
        by_topic = {topic: sources_for_topic(query, topic) for topic in query.get("topics", [])}
        cards = {topic: card for topic in by_topic if (card := clinical_topic_card(topic))}
        if query.get("choose_topic"):
            options = [
                {"topic": topic, "title": _indicator_title(query, topic, card.title)}
                for topic, card in cards.items()
            ]
            return {"sources": _patient_groups(scope), "topic_groups": [], "topic_choices": options if len(options) > 1 else [],
                    "next_step": "请写明要先核对的指标和来源。"}

        results_requested = requested_result_topics(question, list(by_topic))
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
            lanes = [self._hospital_group(kind, reads[kind], target, topic, "", glucose=glucose,
                                          measurement=topic in results_requested)
                     for kind in plan.required if kind in wanted]
            if "knowledge" in wanted:
                public = active_clinical_card(topic)
                lanes.append({"kind": "knowledge", "state": "available" if public else "empty",
                              "citations": [knowledge_citation(public)] if public else []})
            groups.append({"topic": topic, "title": _indicator_title(query, topic, card.title),
                           "sources": lanes, "note": _encounter_note(lanes)})
        return {"sources": _patient_groups(scope) if plan.required else [], "topic_groups": groups,
                "next_step": _hospital_next_step(reads)}

    async def _explicit_answer(self, scope: EvidenceScope, target: EvidenceTarget, items: list[ExplicitIndicator],
                               verify: Callable[[], None], receipts: list[str], deadline: float, *,
                               measurement: bool = False) -> dict:
        plan = _indicator_plan([item.sources for item in items])
        reads = await self._read_plan(scope, plan, verify, receipts, deadline)
        groups = []
        for index, item in enumerate(items, 1):
            lanes = [
                self._hospital_group(kind, reads[kind], target, "", item.term,
                                     glucose=item.glucose or explicit_glucose_selector(item.title),
                                     measurement=measurement or item.requires_result)
                for kind in plan.required if kind in item.sources
            ]
            if "knowledge" in item.sources:
                card = active_clinical_card(item.topic)
                lanes.append({"kind": "knowledge", "state": "available" if card else "empty",
                              "citations": [knowledge_citation(card)] if card else []})
            groups.append({"topic": item.glucose or item.topic or f"indicator-{index}", "title": item.title,
                           "sources": lanes, "note": _encounter_note(lanes)})
        return {"sources": _patient_groups(scope) if plan.required else [], "topic_groups": groups,
                "next_step": _hospital_next_step(reads)}

    async def _literal_answer(self, scope: EvidenceScope, target: EvidenceTarget, literal: LiteralReadback,
                              verify: Callable[[], None], receipts: list[str], deadline: float, *, measurement: bool) -> dict:
        kind = literal.kind
        reads = await self._read_plan(scope, _indicator_plan([[kind]]), verify, receipts, deadline)
        lane = self._hospital_group(kind, reads[kind], target, "", literal.term, measurement=measurement)
        citations = lane["citations"]
        if (reads[kind]["state"] == "live" and (citations or not measurement)
                and (len(citations) != 1 or _citation_origin(citations[0]) != literal.origin)):
            return _indicator_clarification(scope)
        return {"sources": _patient_groups(scope), "topic_groups": [
            {"topic": "indicator-1", "title": literal.title, "sources": [lane], "note": ""},
        ], "next_step": _hospital_next_step(reads)}

    async def _single_answer(self, scope: EvidenceScope, target: EvidenceTarget, query: ClinicalQuery | None,
                             term: str, question: str, verify: Callable[[], None], receipts: list[str],
                             deadline: float, *, require_result: bool = False) -> dict:
        topic = query["topic"] if query else ""
        groups = _patient_groups(scope) if not query or query["kind"] != "knowledge" else []
        card = clinical_topic_card(topic)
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
        results: dict[RecordKind, ClinicalRead] = {}
        if reads:
            plan = EvidenceReadPlan(reads, dict.fromkeys(reads, 1))
            results = await self._read_plan(scope, plan, verify, receipts, deadline)
            measurement = require_result or bool(RESULT_REQUEST.search(question))
            groups.extend(self._hospital_group(kind, result, target, topic, term, glucose=glucose, measurement=measurement)
                          for kind, result in results.items())
        if query and have_indicator:
            public = active_clinical_card(topic)
            groups.append({"kind": "knowledge", "state": "available" if public else "empty",
                           "citations": [knowledge_citation(public)] if public else []})
        if question and MEDICAL_DECISION.search(question):
            next_step = "可以核对原始记录和医学出处。诊断、治疗和用药由负责医护核对。"
        elif not have_indicator:
            next_step = "如需核对院内资料，请写明指标名称。"
        elif missing := _hospital_next_step(results):
            next_step = missing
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

    async def _patient_source_answer(self, scope: EvidenceScope, target: EvidenceTarget, question: str,
                                     remainder: str, verify: Callable[[], None], receipts: list[str],
                                     deadline: float, *, include_patient: bool = True) -> dict:
        sources: list[SourceGroup] = []
        if include_patient:
            current = [citation for citation in scope.reports if citation.get("source_type") == "patient"]
            sources.append({"kind": "patient", "state": "available" if current else "empty", "citations": current})
        record = bool(HOSPITAL_RECORD_SOURCE.search(remainder))
        questionnaire = bool(HOSPITAL_QUESTIONNAIRE_SOURCE.search(remainder))
        public = bool(PUBLIC_REFERENCE.search(remainder))
        explicit_sources = record or questionnaire or public
        if not include_patient and sum((record, questionnaire, public)) != 1:
            return {"sources": [], "next_step": "请写明要核对的一项指标和来源。"}
        if not (explicit_sources or FOLLOWUP_MATERIAL.search(remainder)):
            return {"sources": sources, "next_step": ""}
        term = clinical_term(remainder)
        query = clinical_query(remainder.strip(), None, term=term)
        topic = query["topic"] if query else ""
        card = clinical_topic_card(topic) if record or questionnaire else active_clinical_card(topic)
        source_question = question if include_patient else remainder
        if (not explicit_sources or (include_patient and not SOURCE_COMPARISON.search(question))
                or EXCLUDED_LOOKUP.search(source_question) or not query or query.get("topics")
                or needs_separate_indicators(remainder) or not card):
            next_step = ("请分别写明要核对的指标和来源，例如本次患者近况、院内出院病历或随访问卷。"
                         if include_patient else "请写明要核对的一项指标和来源。")
            return {"sources": sources, "next_step": next_step}
        if record and questionnaire:
            query["kind"] = "combined"
        elif record:
            query["kind"] = "record"
        elif questionnaire:
            query["kind"] = "followup"
        else:
            query["kind"] = "knowledge"
        compared = await self._single_answer(scope, target, query, term, remainder, verify, receipts, deadline)
        sources.extend(group for group in compared["sources"]
                       if group["kind"] in {"record", "followup"} or (public and group["kind"] == "knowledge"))
        return {**compared, "sources": sources}

    async def ask(self, session: str, target: EvidenceTarget, question: str, continuation: str) -> dict:
        deadline = time.monotonic() + PLAN_SECONDS
        reads_until = deadline - min(FINAL_CHECK_SECONDS, PLAN_SECONDS / 4)
        scope = await self._current_before(deadline, session, target)
        prior = _previous_query(self._context_key, session, scope.proof, continuation)
        question = question.replace("院内问卷", "院内随访问卷")
        medical_decision = MEDICAL_DECISION.search(question)
        without_patient = _question_excluding_patient_source(question)
        patient_remainder = readback = None
        if not medical_decision:
            allowed = _read_only_question(question) if without_patient is None else without_patient
            if allowed is None or MUTATING_REQUEST.search(question) or UNCERTAIN_SOURCE.search(question):
                await self._current_before(deadline, session, target, scope.proof, audit=True)
                if prior and prior.get("glucose_pair"):
                    return {"sources": [], "topic_groups": [], "next_step": "请写明查前者还是后者。",
                            "scope": scope.proof, "continuation": ""}
                return {"sources": [], "next_step": "请单独写明要核对的指标和来源。",
                        "scope": scope.proof, "continuation": ""}
            if without_patient is None:
                if allowed != question:
                    prior = None
                question, patient_remainder = _patient_source_questions(allowed)
                if patient_remainder is None:
                    readback = source_lookup(question, self.source_names, self.source_rules)
        query, term = _requested(question, prior, scope.reports) if readback is None else (None, "")
        indicators = scoped_indicators(question) if not medical_decision and readback is None else []
        named_pair: list[GlucoseLookup] = [
            {"selector": selector, "sources": item.sources}
            for item in indicators if (selector := explicit_glucose_selector(item.title, exact=True))
        ]
        is_new_pair = len(named_pair) == 2
        old_pair = prior.get("glucose_pair", []) if prior and not medical_decision else []
        requested_pair = named_pair if is_new_pair else glucose_pair_followup(question, old_pair) if old_pair else None
        positions = prior.get("indicator_positions", []) if prior and not medical_decision and not indicators else []
        contextual = scoped_indicator_followup(question, positions) if positions else None
        remembered: ClinicalQuery | None = query or prior
        initial_positions: list[IndicatorLookup] = []
        receipts: list[str] = []

        def verify() -> None:
            self.current(session, target, scope.proof, deadline=deadline)

        if readback is not None:
            if readback.kind is None:
                result = {"sources": [], "next_step": "请写明要核对的是出院病历还是院内随访问卷。"}
                remembered = None
            else:
                topic = base_topic(readback.metric)
                remembered = {"kind": readback.kind, "carry": readback.kind, "topic": topic}
                if not topic:
                    remembered["needs_indicator"] = True
                if selector := explicit_glucose_selector(readback.metric):
                    remembered["glucose_selector"] = selector
                result = await self._single_answer(scope, target, remembered, readback.metric, question, verify,
                                                   receipts, reads_until, require_result=readback.measurement)
        elif without_patient is not None:
            if medical_decision:
                result = {"sources": [], "next_step": "诊断、治疗和用药由负责医护核对。"}
            else:
                result = await self._patient_source_answer(scope, target, question, without_patient, verify, receipts,
                                                           reads_until, include_patient=False)
            remembered = None
        elif patient_remainder is not None:
            result = await self._patient_source_answer(scope, target, question, patient_remainder, verify, receipts, reads_until)
            remembered = None
        elif requested_pair is not None:
            if requested_pair:
                items = [
                    ExplicitIndicator(GLUCOSE_LABELS[item["selector"]], "", GLUCOSE_TOPIC,
                                      item["sources"], item["selector"])
                    for item in requested_pair
                ]
                result = await self._explicit_answer(scope, target, items, verify, receipts, reads_until,
                                                     measurement=bool(RESULT_REQUEST.search(question)))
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
            initial_positions = [remember_indicator(item) for item in indicators]
            remembered = {"kind": "knowledge", "topic": "", "carry": "", "needs_indicator": True,
                          "indicator_positions": initial_positions}
        elif contextual is not None:
            position = contextual[0] if contextual else None
            handle = position.get("handle", "") if position else ""
            if position and (indicator := recalled_indicator(position)):
                result = await self._explicit_answer(scope, target, [indicator], verify, receipts, reads_until,
                                                     measurement=bool(RESULT_REQUEST.search(question)))
            elif handle and (literal := self._recalled_literal(session, scope.proof, handle)):
                measurement = bool(RESULT_REQUEST.search(question))
                result = await self._literal_answer(scope, target, literal, verify, receipts, reads_until,
                                                    measurement=measurement)
            else:
                result = _indicator_clarification(scope)
            remembered = prior
        elif question and not medical_decision and needs_separate_indicators(question):
            result = {"sources": _patient_groups(scope), "topic_groups": [],
                      "next_step": "请分别写明每次要核对的指标和来源，再查证。"}
            remembered = None
        elif query and query.get("topics"):
            result = await self._grouped_answer(scope, target, query, verify, receipts, reads_until, question=question)
            if query.get("choose_topic") and prior and query.get("topics") == prior.get("topics"):
                remembered = prior
        else:
            result = await self._single_answer(scope, target, query, term, question, verify, receipts, reads_until)
        # Verify the same assignment and evidence after I/O and audit only the scope.
        await self._current_before(deadline, session, target, scope.proof, audit=True, receipts=tuple(receipts))
        if initial_positions:
            self._remember_literals(session, scope.proof, initial_positions, indicators, result["topic_groups"])
        return {**result, "scope": scope.proof,
                "continuation": _continuation(self._context_key, session, scope.proof, remembered)}
