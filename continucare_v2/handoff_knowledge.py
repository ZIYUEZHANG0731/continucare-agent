"""Versioned local knowledge for the follow-up handoff procedure."""

from dataclasses import dataclass

from .handoff import BLOCKERS


@dataclass(frozen=True)
class Passage:
    id: str
    title: str
    text: str


PROCEDURE = {
    "approval": Passage("handoff:v1:approval", "人工确认",
                        "可确认的病例仍需由交班人在工作台确认。未确认的预约字段不会进入交班表。"),
    "freshness": Passage("handoff:v1:freshness", "院内来源核对",
                         "院内记录变更或暂时不可读时，请重读医院系统并核对。导出前会再次检查已确认的实时记录。"),
    "offline": Passage("handoff:v1:offline", "离线来源核对",
                       "导入文件或纸质材料只代表已保存的依据。请核对原件和时间，必要时用最新医院记录复核。"),
    "identity": Passage("handoff:v1:identity", "患者与就诊归属",
                        "先核对患者标识和就诊归属。来源归属不能确认时暂停交班。"),
    "conflict": Passage("handoff:v1:conflict", "来源冲突",
                        "请分别核对医院安排和补充材料的日期、时间及地点，再由经手人确认有效来源。"),
    "paper": Passage("handoff:v1:paper", "纸质材料",
                     "识别文字只可辅助转写。请对照原件核对难辨字迹、日期和时间，再标记已核对。"),
    "queue": Passage("handoff:v1:queue", "交班待办",
                     "先处理缺少来源或有冲突的病例，再确认证据齐备的病例。预览可查看两类待办。"),
}
for reason, text in BLOCKERS.items():
    if reason not in PROCEDURE:
        PROCEDURE[reason] = Passage("handoff:v1:" + reason, "来源核对", text)


class WorkflowKnowledgeAgent:
    def retrieve(self, *, reason: str, intent: str, freshness: str, has_live_source: bool) -> Passage:
        if intent == "queue":
            key = "queue"
        elif intent == "export_policy" or freshness in {"changed", "unavailable"}:
            key = "freshness"
        elif reason in BLOCKERS:
            key = reason
        elif intent == "freshness":
            key = "freshness" if has_live_source else "offline"
        else:
            key = "approval"
        return PROCEDURE[key]
