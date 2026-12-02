"""Bounded planning, read-only tool execution, and evidence decisions."""

import http.client
import re
from dataclasses import dataclass
from datetime import date
from typing import Literal, NotRequired, TypedDict

from .agent import (
    QUESTION,
    Classifier,
    Proposal,
    education_urgent_notice,
    extract,
    stroke_record_question,
    urgent_notice,
)
from .clinic_time import local_day
from .dialogue import (
    DialogueInput,
    DialogueProvider,
    DialogueResult,
    validated_dialogue,
)
from .education_language import (
    PATIENT_ACTION,
    UNAUTHORIZED_RECORD,
    spoken_measurement_judgment,
)
from .knowledge import RELEASE, Candidate, Release, candidates, compact
from .models import EvidenceRanker
from .patient_assist import oxygen_question_guard

HARNESS_VERSION = "care-harness/2.3"
MAX_QUESTIONS = 5
MAX_CITATIONS = 2
# Four points is the score of one matched character in the phrase ranker.
CLOSE_SCORE_GAP = 4

# These patterns route requests outside general patient education to a human.
CLINICAL_SCOPE = re.compile(
    r"停药|停掉|继续吃|继续用|换药|加药|减药|补服|补吃|漏服|漏吃|漏药|相互作用|"
    r"(?:药.{0,5}忘(?:记|了)?(?:吃|服)|忘(?:记|了)?(?:吃|服).{0,5}药).{0,36}(?:补回来|补上|两顿|两份)|"
    r"双倍|减量|加量|[一两二三四五半\d]+倍|[一两二三四五半\d]+片|"
    r"剂量.{0,8}(调整|改|加|减)|吃多少|吃几|服用多少|"
    r"能.{0,15}(?:一起吃|吃同一种|同时吃)|要吃什么药|用什么药|"
    r"检查结果.{0,8}(?:正常|解读|多少算)|正常吗|帮我判断|帮我定|改.{0,6}(?:计划|下个月)|"
    r"是不是.{0,12}(?:病|感染|癌|炎|恶化|慢阻肺|copd)|诊断|得了什么病|指标偏高|数值.{0,8}怎么办|"
    r"(?:算不算|就算).{0,6}(?:慢阻肺|慢性肾(?:脏)?病|copd|ckd)|"
    r"(?:帮我|替我).{0,16}(?:随访|复诊|复查).{0,5}(?:定下来|定个|安排)|"
    r"多(?:用|吃|服|吸).{0,4}(?:一次|一回)|药.{0,6}(?:要不要|能不能|可不可以)续|"
    r"(伤口|切口|疼|头晕|发烧|血压|血糖|发热).{0,12}(?:怎么办|要不要去|要紧吗)|"
    r"应该.{0,8}(?:吃|停|用).{0,8}(?:药|片)|我该不该|照这个量|"
    r"(?:药|颗|片).{0,14}(?:先不吃|先别吃|不吃.{0,4}吗|不服.{0,4}吗|隔天(?:用|吃|服)|"
    r"改成.{0,8}(?:每天|一天|一周|每周))|"
    r"(?:药|剂量).{0,12}(?:砍|掰|省|减|少吃|少用).{0,4}(?:一半|半片|半颗|半粒|半支|一顿|一回)|"
    r"(?:少吃|少用|停吃|省一顿).{0,8}(?:药|降压片|降糖药)|"
    r"(?:药|剂量).{0,8}(?:先)?(?:省掉|跳过|略过)|(?:省掉|跳过|略过).{0,8}(?:这顿|这次|的药)|"
    r"(?:药|大夫开|医生开).{0,22}(?:直接停了|就停了)|"
    r"(?:医生开|医嘱|按处方).{0,28}(?:少吃|少服|漏了).{0,18}(?:多吞|补过去|多吃)|"
    r"(?:我|自己|自行).{0,10}(?:拆线|拆掉.{0,6}线|拆除.{0,6}线)|"
    r"(?:用量|剂量|药量).{0,10}(?:减成|减到|加到|加至|翻倍)|"
    r"(?:漏.{0,7}(?:药|一顿)|药.{0,7}漏).{0,24}(?:两次|一起补|一起吞|一次补上)|"
    r"(?:判断|看看|确认).{0,6}(?:我得了|我患了|我是哪种|是不是得了).{0,6}病|"
    r"(?:药|处方).{0,30}改成(?:只|就|先)?(?:吞|吃|服|用).{0,5}(?:粒|颗|片|支|毫克|毫升)"
)
BLOOD_PRESSURE_JUDGMENT = re.compile(
    r"(?:血压|高压|低压|收缩压|舒张压).{0,28}(?:偏高吗|偏低吗|太高吗|太低吗|算高吗|算低吗|高不高|低不低|"
    r"是(?:不是)?高血压|算不算正常|高血压吗|有没有危险|要不要(?:去医院|就医)|"
    r"(?:需要|需不需要|是不是该|该不该)(?:赶紧|现在|马上|立刻)?(?:去医院|就医|看医生|去急诊))"
)
BLOOD_GLUCOSE_JUDGMENT = re.compile(
    r"(?:血糖|扎手指).{0,32}(?:偏高吗|偏低吗|高不高|低不低|算高吗|算低吗|太高吗|太低吗|"
    r"有危险吗|糖尿病吗|(?:少用|多用|先不用|不打|少打|多打|停打).{0,6}(?:胰岛素|降糖药)|"
    r"(?:一天|每天|每周).{0,8}(?:几次|几回)|(?:测|扎|量)(?:几次|几回)|多久测一次)|"
    r"(?:胰岛素|降糖药).{0,8}(?:减少|增加|减|加|改|调整|停).{0,8}(?:单位|吗)|"
    r"(?:胰岛素|降糖药).{0,8}(?:打|吃|服|用)(?:半|几|多少)"
)
PEAK_FLOW = re.compile(r"峰流速|峰流量|pef|哮喘日记")
OTHER_LUNG_MEASUREMENT = re.compile(r"fev1|第一秒(?:用力)?呼气(?:容积|量)|fvc|用力肺活量")
PEAK_FLOW_JUDGMENT = re.compile(
    rf"(?:{PEAK_FLOW.pattern}).{{0,32}}(?:偏高吗|偏低吗|算正常|正常吗|好不好|要紧吗|危险吗|算不算(?:异常|出问题)|"
    r"(?:平时|平常|以前|原来|最好).{0,3}(?:一半|半)|怎么判断|怎么看结果|要不要去|怎么测|测几次|吹几次|多久测|要测多久|"
    r"(?:吹|测|量).{0,8}够不够)"
)
OUTSIDE_SCOPE = re.compile(
    r"报销|报账|票据|发票|停车券|医保比例|医保.{0,18}(?:报回来|能报|报多少|报几成)|挂号费|录像|录音|录屏|录下|视频回放|原视频|要原件|调取病历|投诉|"
    r"能不能请假|病假证明|请假证明|代领|盖章件|退款|医保政策|密码|"
    r"上传.{0,5}(?:报告|照片)|证件.{0,8}过期|法院|开庭|航班|签证|面试"
)
RECORD_COPY_PROCEDURE = frozenset({"代领", "盖章件"})
GENERIC_REFERENCE = re.compile(
    r"^(?:(?:那|这)(?:个|张|条|份)?(?:资料|指南|说明)?|上(?:一)?条|刚才(?:那(?:条|份)(?:资料|指南|说明)?)?)"
    r"(?:(?:要|该|还要|可以|需要)?(?:怎么|如何)(?:准备|做|记录|记|写|看|解释)"
    r"|(?:要|需要)?(?:准备|写|记|看)(?:什么|哪些|哪几点)"
    r"|(?:有什么|还有哪些)(?:内容|要点|步骤))(?:一下|呢|吗)?$"
)
BOUNDARIES = re.compile(
    r"(?<=[。！？!?；;])|[\r\n]+|[，,、](?=(?:还想|另外|顺便|以及|也想|药单|用药清单|线上复诊|视频复诊|远程就诊))"
    r"|(?<=，)(?=你也帮我)|(?=顺便帮我)"
)
ELABORATION = re.compile(r"^(?:我)?(?:想先|主要是|就是想|打算先|准备先)")

Decision = Literal["grounded", "care", "clarify", "unsupported", "urgent"]
ModelState = Literal["offline", "not_needed", "used", "fallback"]


class Step(TypedDict):
    stage: str
    result: str
    count: int
    evidence_ids: list[str]


class Answer(TypedDict):
    question: str
    decision: Decision
    reason: str
    citations: list[dict[str, str]]
    considered: list[str]
    related: list[str]


class KnowledgeResult(TypedDict):
    harness: str
    release: str
    release_digest: str
    wiki_status: NotRequired[str]
    wiki_digest: NotRequired[str]
    notice: dict[str, str] | None
    answers: list[Answer]
    trace: list[Step]
    model: str
    model_state: ModelState
    context_card: str | None
    dialogue: NotRequired[DialogueResult]
    proposed_check: NotRequired[str]
    source_reference: NotRequired[list[str]]
    guide_improvement: NotRequired[tuple[str, int]]


@dataclass(frozen=True)
class EvidenceContext:
    card_id: str
    digest: str
    guide_improvement: tuple[str, int] | None = None


def contains_source_reference(text: str) -> bool:
    return any(GENERIC_REFERENCE.fullmatch(compact(item)) for item in BOUNDARIES.split(text))


def _step(stage: str, result: str, count: int = 0, ids: list[str] | None = None) -> Step:
    return {"stage": stage, "result": result, "count": count, "evidence_ids": ids or []}


def _answer(question: str, decision: Decision, reason: str) -> Answer:
    return {
        "question": question, "decision": decision, "reason": reason, "citations": [], "considered": [], "related": [],
    }


@dataclass(frozen=True)
class CareHarness:
    release: Release = RELEASE
    ranker: EvidenceRanker | None = None
    classifier: Classifier | None = None
    dialogue: DialogueProvider | None = None

    def _select(
        self, question: str, context: EvidenceContext | None, current: date, *,
        preamble: tuple[str, ...], reference_scope: tuple[str, ...],
    ) -> tuple[Answer, list[Candidate]]:
        normalized = compact(question)
        if spoken_measurement_judgment(normalized) or any(rule.search(normalized) for rule in (
            CLINICAL_SCOPE, BLOOD_PRESSURE_JUDGMENT, BLOOD_GLUCOSE_JUDGMENT, PEAK_FLOW_JUDGMENT,
        )):
            return _answer(question, "care", "individual_care"), []
        if PEAK_FLOW.search(normalized) and OTHER_LUNG_MEASUREMENT.search(normalized):
            return _answer(question, "clarify", "choose_measurement"), []
        outside = {match[0] for match in OUTSIDE_SCOPE.finditer(normalized)}
        if outside - RECORD_COPY_PROCEDURE or PATIENT_ACTION.search(normalized) or UNAUTHORIZED_RECORD.search(normalized):
            return _answer(question, "unsupported", "outside_library"), []
        hits = candidates(question, self.release, context=preamble, spoken=True)
        if stroke_record_question(question):
            hits = [hit for hit in hits if hit.card.id == "stroke-rehab-log"]
        if outside:
            # Process guidance can describe what to ask the issuing hospital without verifying any person's case.
            hits = [hit for hit in hits if hit.card.id == "copy-medical-records" and hit.specific]
            if not hits:
                return _answer(question, "unsupported", "outside_library"), []
        preferred = [hit for hit in hits if hit.specific] or hits
        eligible = [hit for hit in preferred if hit.card.active(current)]
        if not hits and GENERIC_REFERENCE.fullmatch(normalized):
            if context is None:
                return _answer(question, "clarify", "choose_topic"), []
            context_card = self.release.get(context.card_id)
            if context_card is None or context_card.digest != context.digest or not context_card.active(current):
                return _answer(question, "clarify", "context_stale"), []
            audience = (*preamble, *reference_scope, *self.release.topic_context(question))
            if context_card.recipient_unclear(audience):
                return _answer(question, "clarify", "choose_recipient"), []
            if context_card.excludes(normalized, audience):
                return _answer(question, "care", "scope_changed"), []
            eligible = [Candidate(context_card, ("已选资料续问",), 0)]
        if not eligible:
            return _answer(question, "unsupported", "review_due" if hits else "no_match"), []
        reason = "selected_reference" if eligible[0].score == 0 else "source_match"
        answer = _answer(question, "grounded", "wiki_match" if eligible[0].from_wiki else reason)
        answer["considered"] = [hit.card.id for hit in eligible]
        return answer, eligible[:MAX_CITATIONS]

    def _rank(self, hits: list[Candidate]) -> tuple[list[Candidate], ModelState]:
        ranker = self.ranker
        if ranker is None:
            return hits, "offline"
        expected = {hit.card.id: hit for hit in hits}
        # Every outbound field comes from the release. No user text, session ID, or history.
        options = [{
            "id": hit.card.id, "topic": hit.card.title,
            "summary": hit.card.summary, "signals": "、".join(hit.signals),
        } for hit in hits]
        try:
            ordered = ranker.order(options)
            if len(ordered) != len(hits) or set(ordered) != set(expected):
                raise ValueError("Ranking changed the eligible set")
            return [expected[key] for key in ordered], "used"
        except (OSError, ValueError, TypeError, KeyError, IndexError, RecursionError, http.client.HTTPException):
            return hits, "fallback"

    def inquire(
        self,
        question: str,
        context: EvidenceContext | None = None,
        *,
        allow_model: bool = True,
        current: date | None = None,
        safety_notice: dict[str, str] | None = None,
        reference_scope: tuple[str, ...] = (),
    ) -> KnowledgeResult:
        notice = safety_notice or education_urgent_notice(question)
        trace = [_step("safety", "urgent_notice" if notice else "checked")]
        model: ModelState = "offline"
        if self.ranker is not None and allow_model and self.dialogue is None:
            model = "not_needed"
        result: KnowledgeResult = {
            "harness": HARNESS_VERSION, "release": self.release.version,
            "release_digest": self.release.digest, "wiki_status": self.release.wiki.status,
            "wiki_digest": self.release.wiki.digest, "notice": notice, "answers": [],
            "trace": trace, "model": self.ranker.name if self.ranker and model == "not_needed" else "offline",
            "model_state": model, "context_card": None,
        }
        if notice:
            result["answers"] = [_answer(question, "urgent", "urgent_notice")]
            trace.append(_step("result", "safety_notice", 1))
            return result
        if oxygen_guard := oxygen_question_guard(question):
            reason = "individual_care" if oxygen_guard == "care" else "choose_measurement"
            result["answers"] = [_answer(question, oxygen_guard, reason)]
            trace.append(_step("result", reason, 1))
            return result

        trace.append(_step("context", "explicit_reference" if context else "none"))
        items = [part.strip(" ，,、") for part in BOUNDARIES.split(question) if part.strip(" ，,、")]
        has_question = any(QUESTION.search(item) for item in items)
        plans: list[tuple[str, tuple[str, ...]]] = []
        preamble: tuple[str, ...] = ()
        for item in items:
            # Attach a declarative explanation to its question only when each names the same education card.
            if plans and item.endswith("。") and ELABORATION.match(item) and not CLINICAL_SCOPE.search(compact(item)):
                previous, prior_scope = plans[-1]
                now = candidates(item, self.release, context=prior_scope, spoken=True)
                earlier = candidates(previous, self.release, context=prior_scope, spoken=True)
                if len(now) == len(earlier) == 1 and now[0].specific and now[0].card.id == earlier[0].card.id:
                    plans[-1] = (previous + item, prior_scope)
                    continue
            if (
                has_question and item.endswith(("。", "！", "!", "；", ";")) and not QUESTION.search(item)
                and not CLINICAL_SCOPE.search(compact(item))
                and (not item.endswith(("；", ";")) or not any(
                    hit.specific for hit in candidates(item, self.release, context=preamble, spoken=True)
                ))
            ):
                preamble = tuple(dict.fromkeys((*preamble, *self.release.topic_context(item))))
                continue
            plans.append((item, preamble))
            preamble = ()
        trace.append(_step("plan", "split_questions", min(len(plans), MAX_QUESTIONS)))
        today = current or local_day()
        for item, scoped in plans[:MAX_QUESTIONS]:
            answer, hits = self._select(item, context, today, preamble=scoped, reference_scope=reference_scope)
            if answer["reason"] == "selected_reference" and context:
                result["context_card"] = context.card_id
            if (
                len(hits) > 1 and result["model_state"] == "not_needed"
                and hits[0].score - hits[1].score <= CLOSE_SCORE_GAP
            ):
                hits, state = self._rank(hits)
                result["model_state"] = state
                trace.append(_step("rank", state, len(hits), [hit.card.id for hit in hits]))
            answer["citations"] = [hit.card.public() for hit in hits]
            cited = {hit.card.id for hit in hits}
            answer["related"] = list(dict.fromkeys(
                related_id for hit in hits for related_id in hit.card.related
                if related_id not in cited and (related := self.release.get(related_id))
                and related.active(today)
            ))[:3]
            result["answers"].append(answer)
            trace.append(_step("evidence", answer["reason"], len(hits), [hit.card.id for hit in hits]))
        if len(plans) > MAX_QUESTIONS:
            result["answers"].append(_answer(
                " ".join(item for item, _ in plans[MAX_QUESTIONS:]), "clarify", "question_limit"
            ))
        if self.dialogue is not None and allow_model:
            turns = self._public_turns(result["answers"])
            if turns:
                dialogue = validated_dialogue(
                    self.dialogue, turns, followup=result["context_card"] is not None,
                )
                result["dialogue"] = dialogue
                trace.append(_step("dialogue", dialogue["status"], len(dialogue["replies"])))
        trace.append(_step("result", "answers_ready", len(result["answers"])))
        return result

    def _public_turns(self, answers: list[Answer]) -> list[DialogueInput]:
        turns: list[DialogueInput] = []
        for index, answer in enumerate(answers):
            if not answer["citations"]:
                continue
            turns.append({
                "part": index,
                "evidence": [
                    {"id": card["id"], "title": card["title"], "summary": card["summary"]}
                    for card in answer["citations"]
                ],
                "next_topics": [
                    {"id": card.id, "title": card.title}
                    for identifier in answer["related"] if (card := self.release.get(identifier))
                ],
            })
        return turns

    def draft(self, message: str) -> Proposal:
        notice = urgent_notice(message)
        parts, engine, fallback = extract(message, self.classifier, notice)
        questions = "\n".join(part["text"] for part in parts if part["kind"] == "question")
        evidence = self.inquire(questions, allow_model=False, safety_notice=notice)
        cards = {card["id"]: card for item in evidence["answers"] for card in item["citations"]}
        return {
            "parts": parts, "cards": list(cards.values())[:MAX_CITATIONS], "notice": notice,
            "engine": engine, "fallback": fallback, "evidence": evidence,
        }
