"""A closed, ordered vocabulary for reasoning about a patient's own visit paperwork."""

import re
import unicodedata

# Only fixed category names cross the model boundary. No excerpts, identifiers or patient labels.
DOCUMENTS = {
    "referral": r"(?:转诊|转院|转介)(?:单|条|书|函|证明|凭证|资料|申请)|介绍信",
    "authorization": r"委托(?:书|单|函)|授权(?:书|单)",
    "form": r"申请表|信息表|问卷|表格|表单",
    "payment": r"缴费|发票|收据|费用单|票据",
    "identity": r"身份证|证件|护照|户口(?:本|簿)",
    "insurance": r"医保|社保卡",
    "registration": r"挂号|预约(?:单|码|短信|凭条|号)|回执|就诊卡|诊疗卡|就诊码|凭条|号单",
    "notice": r"通知单|通知书",
    "checkin": r"签到(?:单|条|码)|报到(?:条|单|码)",
    "followup": r"随访卡|复诊卡|随访单",
    "discharge": r"出院(?:小结|记录|证明|单|资料|总结)",
    "results": r"报告|(?:化验|检验|检查)(?:单|条|结果)",
    "imaging": r"影像|片子|胶片|光盘|拍片.{0,12}盘|影碟|磁共振片|[Xx]光片",
    "medication_list": r"处方|用药(?:清单|记录|表|单)|药单|药盒",
    "diary": r"(?:天|日)记录|记录(?:表|本|册|单)|日记|日志|测量表|登记表|随访表",
    "chart": r"病历|病案|门诊(?:本|册|记录|小结)|病史",
}
MATERIAL = re.compile(r"委托书|申请表|扫描件|凭据|材料|资料|单据|原件|复印件|文件|纸质|清单|[摞张份]纸|信息表|表格|单子|卡片|回单|问卷|凭证|证明|册子|手册|[张份页]表|表单|照片|小结|第.{1,3}页")


def topics(text: str) -> set[str]:
    return {key for key, pattern in DOCUMENTS.items() if re.search(pattern, text)}


def mentions_document(text: str) -> bool:
    return bool(topics(text) or MATERIAL.search(text))


INTENTS = ("requirements", "verification", "progress", "other")
INTERPRET = """Interpret the patient's current paperwork question in the follow-up assistant.
Return only JSON {"intent":"requirements"|"verification"|"progress"|"other"}.
documents names specific paperwork; clauses contain known concepts in order.
1. Exclude unrelated requests, procedures for obtaining documents, other people's records,
logistics, rejected requests and a general packing list with no personal check: other.
2. Questions about whether to carry, show or supply a particular document, remaining items,
missing materials or acceptable format: requirements. A particular item can imply a visit.
3. Checking staff receipt, approval or resubmission of an earlier submission: verification.
4. Checking my own notes (my_report), packing progress or ticked items: progress.
Use word order, ownership, contrast and negation. 'still' means 还; 'gap' 缺漏; 'carry' 携带.
Choose the single most relevant intent."""

# Multi-word cues precede their component words so negations stay within a unit.
# Values are patterns consumed locally. Only their keys can appear on the wire.
_LEXICON = {
    "visit": "复诊|复查|看诊|就诊|门诊|回诊|来院|到院|去医院|诊前|面诊|再去|再来|回去",
    "current": "本次|这回|这趟|这次|现在|今天|明天|下次|当日|当天",
    "past": "上次|上回|以前|之前|原先|曾经|当时|以往|昨天",
    "mine": "本人|自己|咱|我", "other_person": "别人|家属|亲属|家里人|家人|父母|孩子|爸爸?|妈妈?|配偶|爱人|老伴|儿子|女儿|丈夫|妻子|亲友|他人",
    "staff": "护士|医生|医护|大夫|老师|医院|院方|团队|那边|你们|您",
    "staff_said": "答复|回复(?!诊|查)|留言|交代|嘱咐|说|通知",
    "my_report": "近况|上报|自报|更正|补充记录", "list": "清单|待办|列表|格子|项目",
    "checkmark": "勾|打钩|打对号|划掉|选中|打卡", "pack": "放进|装|收拾|整理|塞|打包|放好|放到|收好",
    "demonstrative": "[这那]一?[份张本页套样个项]|它|前者|后者|上面",
    "unspecified_item": "东西|物件|[份张页栏项样]|本子|单儿|纸|袋子|袋里|包里|卡|表|凭据|条子",
    "original": "原件|正本|原版", "copy": "复印件|副本|复印|复刻|拷贝",
    "digital": "电子|手机|照片|扫描|截图|线上|网上", "physical": "纸质|纸版|纸本|实体|线下",
    "procedure": "办理|补办|申领|申请|领取|调取|代办|代领|报销|下载|开具|流程|手续|收费|规定|一般|通常",
    "logistics": "地址|地点|路线|预约|改期|排队|挂号|报到|签到|时间|窗口|几点|几号|哪天|哪里|哪儿",
    "how": "怎样|怎么|咋|如何|啥样", "which": "什么|啥|哪些|哪|几|多少|谁",
    "question": "吗|嘛|么|呢|没[有]?$|[?？]|是否|有没有|到底|能否|可否|是不是|要不要|需不需要|用不用",
    "condition": "如果|假如|若|除非|视情况|取决于|前提|以后|之后|成功后|完成后|通过后|收到后|提交后|上传后",
    "unclear": "不确定|不清楚|说不准|看不清|模糊|可能|也许|待定|暂定|再问|核实后|另行|还在|待核|待审",
    "withdrawn": "作废|取消|撤销|失效|过期|忽略|不适用|不作数|已改|收回",
    "contrast": "但是|不过|但|可是|却|而是|改成|改为|其实|反而|只是",
    "instead": "替代|代替|换成|顶替|抵|代用", "also": "另|还有|以及|加上|和|跟|再加",
    "or": "还是|或者|或", "only": "只|光|仅|就差", "all": "全部|全都|都|每|一共|一套|一整",
    "none_needed": "不必|无需|不需要|用不着|不再需要|免交|免带|不缺|不用|不需|可以不",
    "not": "并非|不是|没有|不|没|未|无|别", "still": "还|仍|尚|再|又|继续|接着",
    "done": "已经|已|完成|弄完|搞定|办妥|过了|好了|完了|成功|结束|办完",
    "pending": "待办|尚待|等待|稍后|等|随后|回电|回拨|联系|转交|转达|转给",
    "gap": "缺|差|遗漏|漏|落下|少|剩|空着|空白|欠|忘",
    "sufficient": "足够|够|够用|齐|全|完整|妥|到位|妥当|就行|即可|可以了|算数|算不算|行不行|行吗",
    "accepted": "通过|合格|过关|认可|批准|验收",
    "ready": "有效|符合|收齐|齐备|没问题|没错|无误|归档|登记成功",
    "received": "收到|收到过|收妥|收件|入库", "acknowledge": "收悉|查收|看到了|已读|知悉|已阅|消息|来信",
    "approval": "审核|审批|审完|核验|验过|复核",
    "review": "核对|核实|对照|对一对|核查|确认|盘点|过目|过一遍|检查",
    "lookup": "看|查|翻|对对|帮|找|问|知道|对一下", "prepare": "准备|备|弄|搞|办",
    "request": "请|务必|麻烦|记得|记住|切记|别忘|劳烦|一定|建议|必须|要求",
    "need": "需要|应该|该|要|得|需|须|用", "can": "可以|能|可",
    "supply": "提供|递交|交|提交|给到|送|递|交上", "show": "出示|展示|给看|拿出|亮|验明",
    "carry": "带|携|拿|拎|捎|随身|随行", "upload": "上传|传|发送|发|拍|扫描",
    "redo": "补|重来|重新|重拍|重交|重发|重传|再来一次", "fill": "填|签名|签字|写|打印|印",
}
# Document phrases take precedence over component words (e.g. a discharge form over 'form').
_PATTERNS = {**DOCUMENTS, **_LEXICON, "paperwork": MATERIAL.pattern}
_TOKEN = re.compile("|".join(f"(?P<{key}>{expr})" for key, expr in _PATTERNS.items()))
_CLAUSE = re.compile(r"[^，。！？；,;!?]+[？?]?")
CONCEPTS = frozenset(_PATTERNS)
OTHER_PERSON = re.compile(_LEXICON["other_person"])


def concepts(clause: str) -> list[str]:
    words = []
    for match in _TOKEN.finditer(clause):
        word = match.lastgroup
        if word and (not words or words[-1] != word):
            words.append(word)
    return words


def focus(question: str) -> str:
    """Only discard a rejected subject when there is an explicit replacement."""
    contrast = re.search(r"(?:不是|并非)(?:在)?问.+?(?:而是|我想问|我是问)(.+)", question)
    return contrast[1] if contrast else question


def clauses(text: str) -> list[str]:
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))
    # A change in polarity can separate two instructions even without punctuation.
    text = re.sub(r"(?<=.)(?=但|可是|不过|而是|却)", "，", text)
    return _CLAUSE.findall(text)


def project(text: str) -> list[list[str]]:
    return [row for clause in clauses(text) if (row := concepts(clause))]


_NAMED_ITEM = re.compile(r"[那这]一?[张份本套项]([\u4e00-\u9fff]{2,9}?(?:联|证|单|表|册|本|条|函|卡|簿|票))")
SAME_ITEM = "specific_document"


def document_names(question: str) -> list[str]:
    """Give the router the same specificity as the subsequent evidence check."""
    names = set()
    for clause in clauses(focus(question)):
        named = topics(clause)
        if not named and _NAMED_ITEM.search(clause):
            named.add(SAME_ITEM)
        names.update(named)
    return sorted(names)


def bind_reference(question: str, items: list[dict]) -> str | None:
    """None means unresolved. A literal item name stays local, even if it matches."""
    previous = set()
    bound = ""
    for clause in clauses(question):
        words = concepts(clause)
        named = DOCUMENTS.keys() & set(words)
        if "demonstrative" in words and not named and "list" not in words:
            matches = _NAMED_ITEM.findall(clause)
            if matches:
                if len(matches) != 1 or (bound and bound != matches[0]):
                    return None
                bound = matches[0]
                if not any(bound in item["text"] for item in items):
                    return None
            elif len(previous) != 1:
                return None
        previous = named
    return bound
