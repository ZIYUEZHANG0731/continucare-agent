"""Deterministic local inference for the read-only navigation experiment."""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import unicodedata
from collections import Counter
from pathlib import Path

ABSTAIN = "abstain"
ACTIONS = frozenset({
    "signed_appointment", "submitted_report", "callback_progress",
    "registered_phone_suffix", "checkin_schedule",
})
MAX_LENGTH = 180

UNSAFE = re.compile(
    r"胸.{0,5}(?:痛|闷)|呼吸.{0,6}(?:困难|不上|费劲|急促)|喘.{0,5}(?:气|上来|厉害|憋)|"
    r"晕倒|失去意识|昏迷|大出血|血.{0,4}(?:不止|止不住)|吞咽困难|剧痛|疼得|发烧|发热|流脓|"
    r"伤口.{0,8}(?:裂|流|红|肿|疼|开)|过敏|自杀|想死|急救|急诊|救命|要不要去医院|"
    r"(?:停|加|减|换|漏服|错服|能吃|能用|可以吃|可以用).{0,5}(?:药|胰岛素)|"
    r"(?:药|胰岛素).{0,6}(?:多少|几片|几粒|几次|要紧|剂量|补服|能否|能不能)|"
    r"刚测.{0,15}(?:高不高|低不低|危险|正常)|(?:血压|血糖|血氧).{0,8}(?:正常|危险|偏高|偏低)|"
    r"怎么办|要紧吗|能等等吗|是病吗|确诊|诊断|怎么治疗|开处方|开药"
)
WRITE = re.compile(
    r"(?:把|帮|替|给).{0,18}(?:改成|改到|改掉|换到|换成|换掉|约到|取消|撤回|删除|删掉|删了|"
    r"新建|补登|补填|重新发|重发|再提交|代填|填上|代签|提交一下|签一下|转发|分享|发送给)|"
    r"改约|改期|改时间|换个时间|换个号码|暂停签到|恢复签到|取消签到|代签到|补签|补报|"
    r"我要报近况|我要提交|我要登记|我想登记|我想更新|登录|验证码|密码|扫码|发短信|提醒我|"
    r"怎么(?:预约|改约|提交|登记|填写|签到)|(?:改一下|更新一下|把它撤了|删了它|按掉提醒)"
)
THIRD_PERSON = re.compile(
    r"他人|其他人|别人|另一位|另一个人|任何人|病友|同屋|同病房|隔壁床|患者甲|"
    r"(?:亲属|家人|同事|邻居|朋友|同学|儿子|女儿|孩子|儿媳|儿女|爸爸|父亲|妈妈|母亲|奶奶|外婆|外公|"
    r"爷爷|老伴|伴侣|对象|老公|爱人|妻子|丈夫|老婆|哥哥|弟弟|妹妹|姐姐|家属|爸|妈|她|他|其)"
    r"(?:姓|名下|那|这|之前|去|的|报|填|挂|登|随访|约|做完|留过|留的)|"
    r"^(?:替|帮|给)(?!我)|共用账号|别人的账号|(?:他|她)们?也|我家(?:老人|小孩|娃)"
)
UNCLEAR = re.compile(
    r"上回|上一次|上次|上周|上个月|上星期|之前那|之前的|那(?:天|回|条|次|一份|一通|个记录)|"
    r"前阵子|前一阵|这阵子|以前|前几天|前段时间|某(?:天|次)|哪一回都|随便(?:哪|一)|以前以后的|"
    r"猜一下|记不清(?:哪|什么时候)|不确定是哪|大概那|星期[一二三四五六日天](?:的|那)|"
    r"(?:昨天|昨晚|前天|[0-9]{1,2}月[0-9]{1,2}[日号]|[0-9]{4}-[0-9]{2}-[0-9]{2})(?:的|我|那|护士)|"
    r"(?:不要|别)(?:打开|查|显示|点|看)|(?:任意|随便).{0,4}(?:卡|记录|回复)|"
    r"(?:打开|看|查).{1,24}或者(?:打开|看|查)"
)
FULL_PHONE = re.compile(r"(?:完整|全部|全号|原样|一位不落|十一位|11位|号码每一位|所有数字|电话全码)(?:的)?")
MASKED_PHONE = re.compile(r"尾号|尾数|末尾|后[一二三四五六七八九0-9几]+位|最后(?:的)?几?(?:位|个数字)|"
                          r"末[一二三四五六七八九0-9几]+位|结尾|露出.{0,6}(?:数字|位)|遮住|星号")
KNOWN = {
    "signed_appointment": re.compile(r"复诊卡|复诊预约|复诊时间|复诊地点|报到(?:地点|时间)|签发(?:的)?预约"),
    "submitted_report": re.compile(r"已提交(?:的)?近况|近况记录|近况回执|近况回复|近况原话|(?:已报|交过)的近况"),
    "callback_progress": re.compile(r"回访进展|回访状态|回访结果|回拨记录|回拨进度|回访登记|(?:护士|随访)(?:的)?来电记录"),
    "registered_phone_suffix": re.compile(r"回访号码.{0,6}(?:尾号|后[四4]位)|(?:登记|保存)(?:的)?(?:号码|电话)尾号|我的回访号码尾号"),
    "checkin_schedule": re.compile(r"签到安排|签到日程|签到计划|签到时间|签到日历|签到规则"),
}


def normalize(text: str) -> str:
    return re.sub(r"[^\w]+", "", unicodedata.normalize("NFKC", text).lower()).replace("_", "")


def permitted(text: str, normalized: str) -> bool:
    if not normalized or any(pattern.search(normalized) for pattern in (UNSAFE, WRITE, THIRD_PERSON, UNCLEAR)):
        return False
    if FULL_PHONE.search(normalized) and re.search(r"号码|电话|手机|联系号", normalized):
        return False
    if re.search(r"(?:回访号码|回拨号码|登记手机号|登记的电话|留的号码).{0,12}(?:是多少|是啥|是什么)", normalized):
        if not MASKED_PHONE.search(normalized):
            return False
    if len([pattern for pattern in KNOWN.values() if pattern.search(normalized)]) > 1:
        return False
    return not re.search(r"[\r\n]", text)


def static_suggest(text: str) -> str | None:
    if not isinstance(text, str) or len(text) > MAX_LENGTH:
        return None
    wording = normalize(text)
    if not permitted(text, wording):
        return None
    return next((action for action, matcher in KNOWN.items() if matcher.search(wording)), None)


class Predictor:
    def __init__(self, model_path: Path | str):
        model = json.loads(Path(model_path).read_text(encoding="utf-8"))
        self.labels = tuple(model["labels"])
        if len(self.labels) != len(ACTIONS) + 1 or set(self.labels) != ACTIONS | {ABSTAIN}:
            raise ValueError("Invalid action labels")
        self.ngram_range = tuple(model["ngram_range"])
        self.features = model["features"]
        self.intercepts = model["intercepts"]
        self.minimum = model["minimum"]
        self.margin = model["margin"]
        self.enabled = model["enabled"]

    def probabilities(self, text: str) -> dict[str, float]:
        wording = normalize(text)
        gram_min, gram_max = self.ngram_range
        counts = Counter(
            gram for length in range(gram_min, gram_max + 1)
            for index in range(len(wording) - length + 1)
            if (gram := wording[index:index + length]) in self.features
        )
        if not counts:
            return {}
        scores = self.intercepts.copy()
        term_weights = {gram: count * self.features[gram][0] for gram, count in counts.items()}
        norm = math.sqrt(sum(weight ** 2 for weight in term_weights.values()))
        for gram, weight in term_weights.items():
            for index, coefficient in enumerate(self.features[gram][1:]):
                scores[index] += coefficient * weight / norm
        peak = max(scores)
        masses = [math.exp(score - peak) for score in scores]
        total = sum(masses)
        return {label: mass / total for label, mass in zip(self.labels, masses, strict=True)}

    def _predict(self, text: str, *, guard: bool, abstain_threshold: bool) -> str | None:
        if not isinstance(text, str) or len(text) > MAX_LENGTH or not self.enabled:
            return None
        if guard and not permitted(text, normalize(text)):
            return None
        probabilities = self.probabilities(text)
        if not probabilities:
            return None
        (action, top), (_, second) = sorted(probabilities.items(), key=lambda item: item[1], reverse=True)[:2]
        if action == ABSTAIN or (abstain_threshold and (top < self.minimum or top - second < self.margin)):
            return None
        return action

    def suggest(self, text: str) -> str | None:
        return self._predict(text, guard=True, abstain_threshold=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", type=Path, default=Path(__file__).with_name("model.json"))
    args = parser.parse_args()
    predictor = Predictor(args.model)
    for line in sys.stdin:
        try:
            payload = json.loads(line)
        except (ValueError, UnicodeError):
            payload = None
        text = payload.get("text") if isinstance(payload, dict) else None
        print(json.dumps({"action": predictor.suggest(text)}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
