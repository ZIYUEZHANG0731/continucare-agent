"""Bounded ReAct review over the authorized run and local procedure knowledge."""

import hashlib
import json
import re
import time
from threading import BoundedSemaphore, Lock
from typing import Literal, Protocol

from .alignment import ModelUnavailable
from .clinical_rag import (
    MEDICAL_DECISION,
    PUBLIC_REFERENCE,
    Citation,
    ClinicalEvidence,
    clinical_query,
    clinical_term,
)
from .handoff import today
from .handoff_knowledge import Passage, WorkflowKnowledgeAgent
from .handoff_store import CaseView, Ledger, ReviewTurn, RunView
from .learning import alias_manifest, base_topic, public_alias
from .store import WorkflowError, utc_now

PROMPT = (
    "Choose the next read-only action for a follow-up handoff. Use only available_actions. "
    "Inspect the observations before choosing. Honor the available_actions order unless another listed tool "
    "is needed to gather the remaining evidence. Never infer a treatment. "
    'Return only a JSON object with one string key, {"action":"..."}; do not return other keys or text.'
)
REPEAT_QUERY = re.compile(r"^(?:那|请|帮我)?(?:再查一次|再查一遍|重查一次|再核对一次|重查刚才的问题)[。？！!?？]*$")

LABELS = {
    "queue": "交班待办", "schedule": "复诊安排", "date": "复诊日期", "time": "报到时间", "place": "到诊地点",
    "evidence": "安排依据", "freshness": "来源是否最新", "status": "核对状态", "clarify": "确认查询范围",
    "export_policy": "导出前如何复核", "clinical": "病历与医学依据", "medical_boundary": "请医护核对",
}
ACTION_NAMES = {
    "retrieve_case": "病例证据 Agent",
    "retrieve_queue": "病例证据 Agent",
    "check_his": "医院接口",
    "inspect_hospital_source": "院内依据 Agent",
    "inspect_local_source": "补录依据 Agent",
    "search_protocol": "本地知识 Agent",
    "verify": "复核 Agent",
    "read_record": "病历证据 Agent",
    "read_followup": "随访记录 Agent",
    "search_clinical": "本地医学知识 Agent",
}
SOURCE_ACTIONS = ("inspect_hospital_source", "inspect_local_source")
SCHEDULE = {"schedule", "date", "time", "place", "freshness"}
HIS_REQUIRED = SCHEDULE | {"status"}
MODEL_ACTIONS = 5
TOOL_BUDGET = 4
MODEL_SECONDS = 8.0


class Planner(Protocol):
    def complete_json(self, prompt: str, observations: object, *, timeout: float) -> dict[str, object]: ...


def classify(question: str) -> str:
    # Only known operational intent leaves the workstation. The query stays in memory for this call only.
    if re.search(r"诊断|用药|药量|剂量|开药|停药|病情|治疗|预约取消|取消预约|提交审批|替我|帮我确认", question):
        return "clarify"
    if re.search(r"导出", question) and re.search(r"更新|变化|变了|改了|还有效|有什么依据", question):
        return "export_policy"
    if re.search(r"还有几|多少|哪些.*(?:待|没|确认)|待办|待核对(?:项|清单)|交班进度", question):
        return "queue"
    if re.search(r"最新|变了|变化|重读|实时|有没有改|还是原来|一样吗", question):
        return "freshness"
    if re.search(r"为什么|原因|缺什么|怎么核对|什么依据|出处|来源|冲突|怎么处理|下一步", question):
        return "evidence"
    if re.search(r"日期.*时间|日期.*地点|时间.*地点|几点.*在哪|哪天.*几点|什么时候.*在哪", question):
        return "schedule"
    if re.search(r"地点|在哪|去哪里|哪里报到|哪个院区", question):
        return "place"
    if re.search(r"几点|什么时间|报到时间|具体时间", question):
        return "time"
    if re.search(r"哪天|哪一天|几号|日期", question):
        return "date"
    if re.search(r"什么时候|复诊安排|预约安排|预约是什么", question):
        return "schedule"
    if re.search(r"确认|状态|准备好|能交班|能导出|能带走", question):
        return "status"
    return "clarify"


class CaseEvidenceAgent:
    def __init__(self, ledger: Ledger, view: RunView, case: CaseView | None):
        self.ledger, self.view, self.case = ledger, view, case

    def retrieve(self) -> str:
        if self.case is None:
            raise ValueError("case evidence requires a scoped case")
        return self.case["result"]["reason"] or ("approved" if self.case["approved"] else "awaiting_approval")

    def check_his(self) -> str:
        if self.case is None:
            raise ValueError("hospital lookup requires a scoped case")
        return self.ledger.check_hospital_snapshot(self.view["id"], self.view["revision"], self.case["id"])


class ConflictSourceAgent:
    @staticmethod
    def retrieve(case: CaseView, action: str) -> list[Citation]:
        if case["result"]["reason"] != "conflict":
            return []
        local = action == "inspect_local_source"
        return [
            {"reference": entry["id"], "label": entry["origin"], "text": "请在当前病例查看并对照原文。"}
            for entry in case["result"]["citations"]
            if (entry["id"] == "local-source" if local else entry["id"].startswith("Appointment/"))
        ]


class ReviewVerifier:
    @staticmethod
    def verify(view: RunView, case: CaseView | None, turn: ReviewTurn) -> bool:
        tools = {item["tool"]: item["code"] for item in turn["observations"] if item["status"] == "ok"}
        if turn["revision"] != view["revision"] or turn["day"] != today().isoformat():
            return False
        if turn["intent"] == "queue":
            return "retrieve_queue" in tools
        if turn["intent"] == "export_policy":
            return tools.get("search_protocol") == "handoff:v1:freshness"
        if case is None or case["id"] != turn["case"] or not any(item["id"] == case["id"] for item in view["cases"]):
            return False
        code = case["result"]["reason"] or ("approved" if case["approved"] else "awaiting_approval")
        if tools.get("retrieve_case") != code or "search_protocol" not in tools:
            return False
        if code == "conflict" and turn["intent"] == "evidence" and not any(
            tools.get(tool) == "source_found" and ConflictSourceAgent.retrieve(case, tool) for tool in SOURCE_ACTIONS
        ):
            return False
        return not (case["live_authority"] and turn["intent"] in HIS_REQUIRED and turn["live"] == "unchecked")

    def answer(self, view: RunView, turn: ReviewTurn, case: CaseView | None, *, current: bool) -> dict:
        citations: list[Citation] = []
        content = self._content(view, turn, case, citations) if current else "此条属于旧版本，重新提问可核对当前记录。"
        return {
            "request_id": turn["request_id"], "revision": turn["revision"], "created_at": turn["created_at"],
            "intent": LABELS[turn["intent"]], "case": case["id"] if case else None,
            "case_label": case["label"] if case else None, "answer": content, "citations": citations,
            "current": current, "mode": turn["mode"], "live_checked": turn["live"] != "unchecked",
            "trace": [{**item, "agent": ACTION_NAMES[item["tool"]]} for item in turn["observations"]],
        }

    @staticmethod
    def _content(view: RunView, turn: ReviewTurn, case: CaseView | None, citations: list[Citation]) -> str:
        intent = turn["intent"]
        tools = {item["tool"]: item["code"] for item in turn["observations"] if item["status"] == "ok"}
        if intent == "clarify":
            return "我可以查复诊安排、病历摘要、随访记录和公开医学参考。请告诉我要核对哪一项。"
        if intent == "medical_boundary":
            return "我可以帮你找到病历和公开医学资料的出处。请由负责的医护人员核对个体诊断、治疗和用药问题。"
        if intent in {"queue", "export_policy"} and "verify" in tools:
            if intent == "export_policy":
                passage = WorkflowKnowledgeAgent().retrieve(
                    reason="", intent=intent, freshness="unchecked", has_live_source=False,
                )
                citations.append({"reference": passage.id, "label": passage.title, "text": passage.text})
                return "已确认的院内来源如果发生变化，系统会中止下载并撤回该条确认。核对新安排后可以重新确认并导出。"
            counts = view["readiness"]
            if "search_protocol" in tools:
                passage = WorkflowKnowledgeAgent().retrieve(
                    reason="", intent=intent, freshness="unchecked", has_live_source=False,
                )
                if tools["search_protocol"] == passage.id:
                    citations.append({"reference": passage.id, "label": passage.title, "text": passage.text})
            waiting = [item["label"] for item in view["cases"] if not item["approved"]]
            names = "、".join(waiting[:4]) + ("等" if len(waiting) > 4 else "")
            return (f"{counts['approved']} 条已确认，{counts['awaiting_approval']} 条待人工确认，"
                    f"{counts['source_issue']} 条需核对来源。" + (f"当前待办病例：{names}。" if names else ""))
        if case is None:
            return "请先在病例列表选一位患者，或从刚才查询过的病例继续。"
        if "retrieve_case" not in tools or "verify" not in tools:
            return "未能完成证据复核，请回到病例工作台查看。"
        result, live = case["result"], turn["live"]
        passage = WorkflowKnowledgeAgent().retrieve(
            reason=result["reason"], intent=intent, freshness=live, has_live_source=case["live_authority"],
        )
        if tools.get("search_protocol") != passage.id:
            return "依据和复核结果无法对应，请回到病例工作台查看。"
        citations.append({"reference": passage.id, "label": passage.title, "text": passage.text})
        if live in {"changed", "unavailable"}:
            status = "院内来源已变化" if live == "changed" else "暂时无法读取院内来源"
            return status + "。请在病例工作台点「重读医院系统」，核对后再使用预约信息。"
        if result["reason"]:
            if result["reason"] == "conflict" and intent == "evidence":
                for tool in SOURCE_ACTIONS:
                    if tools.get(tool) == "source_found":
                        citations.extend(
                            {**entry, "reference": f"v{view['revision']}:{entry['reference']}"}
                            for entry in ConflictSourceAgent.retrieve(case, tool)
                        )
            return result["question"]
        picked = result["candidate"]
        if picked is None:
            return "当前缺少已核对的预约依据。"
        source_id = "local-source" if picked["id"] == "reviewed-material" else picked["id"]
        source = next((entry for entry in result["citations"] if entry["id"] == source_id), None)
        if source is None:
            return "当前缺少能对应到安排的来源记录。"
        # Cite only the normalized appointment fields, never the full paper or unrelated notes.
        confirmed = "已人工确认列入交班。" if case["approved"] else "待人工确认是否列入交班。"
        if case["live_authority"] and intent in HIS_REQUIRED and live != "unchanged":
            return "当前无法验证院内安排，请先重读医院系统。"
        if intent in SCHEDULE | {"evidence"}:
            citations.insert(0, {"reference": f"v{view['revision']}:{source_id}", "label": source["origin"],
                                 "text": "已核对的原文可在当前病例的出处中查看。"})
        if intent == "freshness":
            return ("本次重读的院内记录与当前任务一致。" if live == "unchanged"
                    else "此病例使用已保存的离线来源，可核对原件或最新医院记录。") + confirmed
        if intent == "evidence":
            return ("已找到当前任务中与候选安排对应的依据。" + confirmed)
        if intent == "status":
            return confirmed
        fields = {"date": picked["day"], "time": picked["time"], "place": picked["place"]}
        value = " ".join(v for v in fields.values() if v) if intent == "schedule" else fields.get(intent, "")
        return (f"{LABELS[intent]}为 {value}。" if value else "来源中未记录此字段。") + confirmed


class ReviewAgent:
    def __init__(self, ledger: Ledger, planner: Planner | None = None):
        self.ledger, self.planner = ledger, planner
        self.slots = BoundedSemaphore(4)
        self.request_locks = [Lock() for _ in range(64)]

    def history(self, run: str) -> list[dict]:
        view, history, _ = self.ledger.review_snapshot(run)
        return [self._render(view, turn, archived=True) for turn in reversed(history)]

    @staticmethod
    def _render(
        view: RunView, turn: ReviewTurn, *, archived: bool = False, evidence: ClinicalEvidence | None = None,
    ) -> dict:
        case = next((entry for entry in view["cases"] if entry["id"] == turn["case"]), None)
        # A previous live read can't certify present-day source state, even while the run revision is unchanged.
        fresh = turn["revision"] == view["revision"] and turn["day"] == today().isoformat()
        current = fresh and not (archived and (turn["live"] != "unchecked" or "clinical" in turn))
        result = ReviewVerifier().answer(view, turn, case, current=current)
        if "clinical" in turn:
            if not current or evidence is None:
                result["answer"] = "这一轮的病例资料按当时来源核对。重新提问可获取当前资料。"
            else:
                if items := evidence.topic_answers(turn):
                    result["items"] = items
                    result["answer"] = "\n".join(
                        f"{item['title']}：{item['answer'] or '已列出可核对的出处。'}" for item in items
                    )
                    result["citations"] = list({
                        citation["reference"]: citation for item in items for citation in item["citations"]
                    }.values())
                else:
                    result["answer"], result["citations"] = evidence.answer(turn)
                if choices := evidence.topic_choices():
                    result["topic_choices"] = choices
                result["live_checked"] = bool(evidence.reads)
            return result
        if fresh and not current:
            result["answer"] = "这是之前的院内核对。重新提问可获取最新状态。"
        return result

    def ask(self, run: str, revision: int, request_id: str, question: str, scope: str) -> dict:
        if not 1 <= len(question.strip()) <= 240:
            raise WorkflowError(400, "请用 1–240 字说明要核对的事项。")
        # A retried browser request should not pay for the same retrieval loop twice.
        with self.request_locks[hash((run, request_id)) % len(self.request_locks)]:
            return self._ask(run, revision, request_id, question, scope)

    def _ask(self, run: str, revision: int, request_id: str, question: str, scope: str) -> dict:
        opening_day = today().isoformat()
        fingerprint = hashlib.sha256(json.dumps([revision, question, scope]).encode()).hexdigest()
        view, history, replay = self.ledger.review_snapshot(run, revision, request_id, fingerprint)
        if replay:
            return self._render(view, replay, archived=True)
        case_id = scope if scope not in {"remember", "queue"} else None
        if scope == "remember":
            case_id = next((item["case"] for item in history if item["case"] is not None), None)
        case = next((entry for entry in view["cases"] if entry["id"] == case_id), None)
        if case_id is not None and case is None:
            raise WorkflowError(404, "该病例不属于本次交班。")
        prior = next((item for item in history if item["case"] == case_id), None)
        alias_version, active_aliases = self.ledger.alias_state()
        prior_clinical = prior.get("clinical") if prior else None
        inherited_alias = prior.get("alias_binding") if prior else None
        if prior and inherited_alias and (
            inherited_alias not in active_aliases or prior.get("alias_stamp") != f"{alias_version}:{alias_manifest(inherited_alias)}"
        ):
            prior_clinical = None
        term = clinical_term(question)
        clinical = clinical_query(question, prior_clinical, active_aliases, term=term)
        medical_boundary = MEDICAL_DECISION.search(question) is not None
        intent = "medical_boundary" if medical_boundary else ("clinical" if clinical else classify(question))
        if REPEAT_QUERY.fullmatch(question.strip()) and prior is not None and intent == "clarify" and prior["intent"] != "clinical":
            intent = prior["intent"]
        if not prior and not clinical and re.match(r"^(?:那|请)?(?:再查|重查|继续查|这两份)", question):
            intent = "clarify"
        if scope == "queue" and intent not in {"queue", "export_policy", "medical_boundary", "clinical"}:
            intent = "clarify"
        turn: ReviewTurn = {
            "request_id": request_id, "revision": revision, "day": opening_day, "intent": intent,
            "case": case_id if intent not in {"queue", "clarify", "export_policy", "medical_boundary"} else None,
            "mode": "local", "observations": [], "live": "unchecked", "created_at": utc_now(),
        }
        evidence = ClinicalEvidence(
            clinical, view, case, self.ledger, term=term if not clinical["topic"] else "",
            include_public=bool(term and PUBLIC_REFERENCE.search(question)),
        ) if clinical else None
        if clinical:
            turn["clinical"] = clinical
            alias_binding = public_alias(question) or inherited_alias
            if clinical["topic"] and alias_binding in active_aliases and not base_topic(question):
                turn["alias_binding"] = alias_binding
                turn["alias_stamp"] = f"{alias_version}:{alias_manifest(alias_binding)}"
        needs_tools = clinical or intent in {"queue", "export_policy"} or (
            case is not None and intent not in {"clarify", "medical_boundary"}
        )
        if needs_tools and not (clinical and clinical.get("choose_topic")):
            if not self.slots.acquire(blocking=False):
                raise WorkflowError(429, "当前查询较多，请稍后重试。")
            try:
                self._run(view, case, turn, evidence)
            finally:
                self.slots.release()
        feedback = evidence.prepare(turn) if evidence else []
        alias_miss = public_alias(question) if clinical and clinical["kind"] == "knowledge" and not clinical["topic"] else ""
        saved = self.ledger.save_review(
            run, fingerprint, turn, alias_version=alias_version if clinical else None, alias_miss=alias_miss,
        )
        response = self._render(view, saved, archived=saved is not turn, evidence=evidence)
        if saved is turn and response["current"]:
            if feedback:
                response["feedback"] = feedback
            if clinical:
                response["rules_version"] = alias_version
            if turn.get("alias_binding"):
                response["alias_version"] = alias_version
        return response

    def _run(
        self, view: RunView, case: CaseView | None, turn: ReviewTurn, clinical: ClinicalEvidence | None,
    ) -> None:
        case_agent = CaseEvidenceAgent(self.ledger, view, case)
        knowledge = WorkflowKnowledgeAgent()
        intent = turn["intent"]
        observations = turn["observations"]
        if intent in {"queue", "export_policy"}:
            case = None
        seen: set[str] = set()
        planner = self.planner
        deadline = time.monotonic() + MODEL_SECONDS
        calls = 0
        retry = True
        wants_his = bool(case and case["live_authority"] and intent in HIS_REQUIRED)
        while len(observations) <= TOOL_BUDGET:
            conflict = intent == "evidence" and any(
                item["tool"] == "retrieve_case" and item["code"] == "conflict" for item in observations
            )
            allowed = clinical.available() if clinical else self._available(intent, seen, wants_his, conflict)
            action = allowed[0]
            if planner is not None:
                try:
                    for _ in range(2):
                        remaining = deadline - time.monotonic()
                        if calls >= MODEL_ACTIONS or remaining < 0.1:
                            raise TimeoutError
                        calls += 1
                        try:
                            reply = planner.complete_json(
                                PROMPT, {"intent": intent, "available_actions": allowed, "observations": observations},
                                timeout=min(2.5, remaining),
                            )
                            break
                        except ModelUnavailable:
                            if not retry:
                                raise
                            retry = False
                    else:
                        raise ModelUnavailable("model temporarily unavailable")
                    proposal = reply.get("action")
                    if set(reply) != {"action"} or not isinstance(proposal, str) or proposal not in allowed:
                        raise ValueError("unsupported agent action")
                    action, turn["mode"] = proposal, "model"
                except (ValueError, OSError):
                    planner, turn["mode"] = None, "fallback"
            if action == "finish":
                if clinical:
                    clinical.remember_topic()
                valid = clinical.verify() if clinical else ReviewVerifier.verify(view, case, turn)
                observations.append({"tool": "verify", "status": "ok" if valid else "needs_review",
                                     "code": "revision_bound" if valid else "unverified"})
                return
            seen.add(action)
            code, status = clinical.act(action) if clinical else self._act(action, case_agent, knowledge, case, turn)
            observations.append({"tool": action, "status": status, "code": code})
            if action == "check_his" and turn["live"] != "unchanged":
                seen.discard("search_protocol")
        raise WorkflowError(502, "核对步骤已达到上限，请返回病例工作台。")

    @staticmethod
    def _available(intent: str, seen: set[str], wants_his: bool, conflict: bool) -> list[str]:
        if intent == "export_policy":
            return ["finish"] if "search_protocol" in seen else ["search_protocol"]
        source = "retrieve_queue" if intent == "queue" else "retrieve_case"
        if source not in seen:
            return [source]
        if wants_his and "check_his" not in seen:
            # Procedure lookup can be done first. A changed source then requires another procedure lookup.
            return ["check_his", "search_protocol"] if "search_protocol" not in seen else ["check_his"]
        if "search_protocol" not in seen:
            if conflict:
                remaining = [tool for tool in SOURCE_ACTIONS if tool not in seen]
                if len(remaining) == len(SOURCE_ACTIONS):
                    return remaining
                # Local default checks both. A model can stop at the relevant source and retrieve procedure.
                return remaining + ["search_protocol"]
            actions = ["search_protocol"]
            if intent == "queue":
                actions.append("finish")
            return actions
        return ["finish"]

    @staticmethod
    def _act(
        action: str, evidence: CaseEvidenceAgent, knowledge: WorkflowKnowledgeAgent, case: CaseView | None,
        turn: ReviewTurn,
    ) -> tuple[str, Literal["ok", "needs_review"]]:
        if action == "retrieve_queue":
            return ("items_pending" if evidence.view["approved"] < len(evidence.view["cases"]) else "all_confirmed"), "ok"
        if action == "retrieve_case":
            return evidence.retrieve(), "ok"
        if action == "check_his":
            turn["live"] = evidence.check_his()
            # If the model retrieved general policy first, treat it as provisional and require the relevant policy again.
            turn["observations"][:] = [
                {**item, "status": "superseded"} if item["tool"] == "search_protocol" and turn["live"] != "unchanged"
                else item for item in turn["observations"]
            ]
            return turn["live"], ("ok" if turn["live"] == "unchanged" else "needs_review")
        if action in SOURCE_ACTIONS and case is not None:
            found = bool(ConflictSourceAgent.retrieve(case, action))
            return ("source_found", "ok") if found else ("source_missing", "needs_review")
        passage: Passage = knowledge.retrieve(
            reason=case["result"]["reason"] if case else "", intent=turn["intent"], freshness=turn["live"],
            has_live_source=bool(case and case["live_authority"]),
        )
        return passage.id, "ok"
