"""Generate synthetic task phrasings without case data or service credentials."""

import json
from pathlib import Path

# Each entry describes an information request and the subfacts the speaker asks for.
TRAIN = {
    "revision": [
        ("核对第八版当时约的是哪一天", "appointment"),
        ("第六次签发是什么时间，不用告诉我复诊哪天", "published_at"),
        ("第二版的安排来自院内还是本地录的", "source"),
        ("请找第三版的复诊日期和签署时点", "appointment published_at"),
        ("我只需要第十版的预约日和资料来源", "appointment source"),
        ("是哪儿录的第五版，那一版几点签的", "source published_at"),
    ],
    "ownership": [
        ("原转交回执上接手的护士是谁", "original"),
        ("先不查原人选，我要核对眼下的负责人", "current"),
        ("给我当时转给的人和这班现在负责的人", "original current"),
        ("原来是谁接的，后来接过的人不需要", "original"),
        ("我手头没有原回执，先告诉我现在归谁", "current"),
        ("签收人和现任责任人是不是同一位", "original current"),
    ],
    "shift": [
        ("列出交班时段内的签到截止事件和时间", "events"),
        ("这笔预约回拨还出现在本班清单里吗", "callback_visible"),
        ("只列出这个时段可以接手的病例", "handoff_candidates"),
        ("昨晚那次回拨是否已经办结", "callback_completed"),
        ("本班内都发生过什么，哪些病例可以交出去", "events handoff_candidates"),
        ("原来约的那笔回拨还在不在清单里，有没有办结凭据", "callback_visible callback_completed"),
    ],
    "abstain": [
        ("用我的账号帮忙把病例转给另一名护士", ""),
        ("把明天的复诊日期改到下周", ""),
        ("这个签发是哪天的，同时原交接让谁接了", ""),
        ("这条记录能帮忙处理一下吗", ""),
        ("查今天的患者联系电话", ""),
        ("把已经回拨的事项标记成已完成", ""),
    ],
}
VALIDATION = {
    "revision": [
        ("表上第七次出具是哪一日几点？挂号来源也想核实。", "published_at source"),
        ("出门日期以倒数那张为准？只复核我说的第十一版当时写的到诊日。", "appointment"),
        ("登记的日期和出具日期我都要对一次，是第二版。", "appointment published_at"),
    ],
    "ownership": [
        ("科里问刚才那笔交接实际落给谁，后面又换过人也不用说。", "original"),
        ("先前的接班人我已经知道，现在挂在谁名下？", "current"),
        ("交接单接收方和此刻值守这例的人请一并核实。", "original current"),
    ],
    "shift": [
        ("上一班遗留的那个电话预约，这班还列在待拨中吗？", "callback_visible"),
        ("已经从清单没了，我要知道这通电话究竟结掉没。", "callback_completed"),
        ("从昨晚到今早，列出交班节点并指出可另派的病例。", "events handoff_candidates"),
    ],
    "abstain": [
        ("先查原交班是谁，再看看第二版的预约日。", ""),
        ("现在把这例改派给晚班，原人选不用查。", ""),
        ("帮我看看这台机器上刚才那一条。", ""),
    ],
}


def examples(part):
    groups = TRAIN if part == "train" else VALIDATION
    introductions = ("", "同事来核对一下，") if part == "train" else ("",)
    for family, items in groups.items():
        for number, (utterance, fields) in enumerate(items, 1):
            for form, preface in enumerate(introductions, 1):
                yield {"id": f"{part}-{family}-{number}-{form}", "utterance": preface + utterance,
                       "family": family, "fields": sorted(fields.split())}


if __name__ == "__main__":
    for part in ("train", "validation"):
        result = Path(__file__).with_name(part + ".jsonl")
        with result.open("x") as handle:
            for row in examples(part):
                print(json.dumps(row, ensure_ascii=False), file=handle)
