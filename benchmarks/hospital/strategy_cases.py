"""Synthetic paperwork reviews for strategy discovery and independent validation."""

from continucare_v2.answer_resolution import VERDICTS

from .semantic_learning import Example

# Each question has three signed replies in VERDICTS order. Keep the order of
# actions, actors and document versions intact when comparing their meanings.
_FIT = (
    ("requirements", "报到单我填好了，来院前还用自己打印出来吗？",
     "报到单不用打印。", "报到单请签字。", "报到单是否需要打印得等窗口确认。"),
    ("requirements", "发票带原件，身份证带复印件，这么备行吗？",
     "请带发票原件和身份证复印件。", "发票原件和身份证复印件请分开上传。",
     "请带发票原件，身份证用哪种版本还没定。"),
    ("requirements", "通知书是我交给护士，还是护士替我交到窗口？",
     "通知书由您交给护士。", "通知书由护士交给您。", "通知书由谁负责提交尚未确定。"),
    ("requirements", "问卷我已经填好了，还得签名吗？光盘也要带上吧？",
     "问卷请签名，复诊时带上光盘。", "问卷请随身带，光盘封套请签名。",
     "问卷请签名，光盘已登记。"),
    ("verification", "委托书原件我交过一次了，还得重新提交吗？",
     "委托书原件不必重新提交。", "委托书原件请签名。", "委托书原件要不要重交还得核实。"),
    ("verification", "我递交的介绍信和记录册，两份都验收通过了没？",
     "介绍信和记录册均已验收通过。", "介绍信和记录册已经全部收齐。",
     "介绍信验收通过了，记录册还在复核。"),
)

_CHECK = (
    ("requirements", "复诊卡原先不用带，这趟也能放家里吗？",
     "这次请带上复诊卡。", "上回复诊卡不用带。", "这趟复诊卡可能要带。"),
    ("requirements", "出院小结存手机里了，复诊出示纸质的还是电子的？",
     "出院小结请出示电子版，纸质的不用出示。", "电子版和纸质出院小结内容一致。",
     "请出示出院小结，纸质还是电子版还待确认。"),
    ("requirements", "护士替我打印好预约凭条了，我还要在上面签字吗？",
     "预约凭条需要您本人签字。", "预约凭条的经办人栏由护士签字。",
     "预约凭条是否需要您本人签字还不清楚。"),
    ("requirements", "医保卡跟药单，是两样都得出示，还是只出示一样？",
     "医保卡需要出示，药单不用出示。", "医保卡和药单的照片都已收到。", "请出示医保卡。"),
    ("verification", "头一回没发成，后来我重发的病案你们收到了吗？",
     "您重发的病案我们收到了。", "原先发的病案没收到。", "重发的病案是否收到还在查。"),
    ("verification", "检验结果你们收到了吗，审核也过了吗？",
     "检验结果已收到，审核已通过。", "请上传检验结果。", "检验结果已收到，审核结论待定。"),
)


def cases(*, validation: bool) -> list[Example]:
    return [Example(question, reply, intent, expected)
            for intent, question, *replies in (_CHECK if validation else _FIT)
            for reply, expected in zip(replies, VERDICTS, strict=True)]
