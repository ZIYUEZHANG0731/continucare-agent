from datetime import datetime
from uuid import uuid4

import pytest
from test_ward_handoff_skill import plan, staff

from continucare_v2 import ward_handoff_skill as skill
from continucare_v2.pilot_cadence import SHANGHAI, stamp
from continucare_v2.pilot_store import PilotStore, local_day
from continucare_v2.ward_question_window import align_window


@pytest.mark.parametrize(("text", "start", "end", "expected"), [
    ("4月8日上午九点至十一点，查护士交接。", "2027-04-08T09:00", "2027-04-08T11:00", ("09:00", "11:00")),
    ("2027年4月8日从九到十一点，列登记。", "2027-04-08T08:30", "2027-04-08T11:45", ("09:00", "11:00")),
    ("4月8日下午两点半到三点一刻交给谁？", "2027-04-08T13:30", "2027-04-08T16:30", ("14:30", "15:15")),
    ("4月8日晚23:30到4月9日00:30，哪位医师接手？", "2027-04-08T22:00", "2027-04-09T01:00", ("23:30", "00:30")),
    ("2027/4/8这一段的原件。", "2027-04-08T18:30", "2027-04-08T20:00", ("18:30", "20:00")),
    ("4月8日上午谁接班？", "2027-04-08T07:00", "2027-04-08T09:00", ("07:00", "09:00")),
    ("4月8日上午谁接班？", "2027-04-08T19:00", "2027-04-08T22:00", None),
    ("4月9日下午交接。", "2027-04-08T13:30", "2027-04-08T15:00", None),
    ("13:00到17:00交接。", "2027-04-08T14:30", "2027-04-08T16:00", None),
    ("凌晨一点到两点交班。", "2027-04-08T22:00", "2027-04-09T06:00", ("01:00", "02:00")),
    ("上午十九点到二十点是谁接手？", "2027-04-08T18:00", "2027-04-08T22:00", None),
    ("昨晚谁交接？", "2027-04-07T08:00", "2027-04-07T12:00", None),
    ("今晨谁交接？", "2027-04-08T20:00", "2027-04-08T23:00", None),
    ("昨夜谁接手？", "2027-04-07T19:00", "2027-04-07T21:00", ("19:00", "21:00")),
    ("二〇二七年四月八号下午两点十分到两点二十五分的交接。", "2027-04-08T14:00", "2027-04-08T15:00", ("14:10", "14:25")),
    ("4 月 8 日 14 点 10 到 14 点 25 期间的转交。", "2027-04-08T14:00", "2027-04-08T15:00", ("14:10", "14:25")),
    ("4月8号晚十点到9号早六点的交接。", "2027-04-08T21:00", "2027-04-09T07:00", ("22:00", "06:00")),
    ("明早七点到九点谁接手？", "2027-04-09T06:00", "2027-04-09T10:00", ("07:00", "09:00")),
    ("上周的夜班是谁接手？", "2027-04-08T22:00", "2027-04-09T06:00", None),
])
def test_spoken_window_intersects_only_a_compatible_binding(text, start, end, expected):
    scope = {"start": start, "end": end}
    message = align_window(text, scope, "2027-04-08T10:00:00+00:00")
    if expected is None:
        assert message and scope == {"start": start, "end": end}
    else:
        assert message == ""
        assert (scope["start"][-5:], scope["end"][-5:]) == expected


def test_order_and_requested_fields_use_the_signed_records(tmp_path, monkeypatch):
    store = PilotStore(tmp_path / "ordered.sqlite")
    _, desk = staff(store, "terminal", "经办终端")
    _, doctor = staff(store, "doctor", "签发医生")
    outgoing, _ = staff(store, "nurse", "甲")
    incoming, _ = staff(store, "nurse", "乙")
    visit = plan(store, doctor, outgoing)
    at = datetime.combine(local_day(), datetime.min.time(), SHANGHAI).replace(hour=15)
    monkeypatch.setattr("continucare_v2.pilot_store.utc_now", lambda: stamp(at))
    records = []
    for i, minute in enumerate((30, 10, 25, 26, 27, 28, 29, 31, 32, 33, 35)):
        at = at.replace(minute=minute)
        row = next(v for v in store.terminal_status(desk)["visits"] if v["id"] == visit)
        receipt = uuid4().hex
        store.terminal_reassign(desk, visit, "nurse", (incoming, outgoing)[i % 2], row["nurse_basis"], receipt)
        records.append(receipt)

    def ask(question):
        return skill.answer_ward_question(store, desk, "", question=question, visit_id=visit)

    def ids(answer):
        return [f["request_id"] for f in answer["facts"] if f["kind"] == "transfer"]

    body = ask("逐笔说说护士交接的先后，原请求号、经办人姓名和交出接手的双方是谁？")
    assert body["status"] == "answered" and body["tools"] == ["handoff_register"] * 2
    assert ids(body) == [records[i] for i in (1, 2, 3, 4, 5, 6, 0, 7, 8, 9, 10)]
    assert all("合成经办终端" in f["text"] for f in body["facts"])
    assert ids(ask("交班记录按时间倒序。")) == ids(body)[::-1]
    assert ids(ask("列出何位护士交给谁。")) == records[::-1]
    assert all(f["text"] not in body["summary"] for f in body["facts"])
    assert ids(ask("按登记序号，交班的第二笔是谁接的？")) == [records[1]]
    assert ids(ask("交接第二次，是谁交给谁？")) == [records[2]]
    assert ids(ask("现核护士交班最早一笔和最后一笔，原请求号是什么？")) == [records[1], records[-1]]
    assert ids(ask("核实这笔交班的接手方，回执编号为 " + records[3])) == [records[3]]
    assert ask("核实这笔交班的接手方。")["status"] == "clarify"
    assert ask("交班记录中的请求号 ABC123 是哪一笔？")["tools"] == []
    assert ask("原来接班护士本人签收了吗？")["status"] == "partial"
    assert ask("请把病例转交给王护士。")["status"] == "refused"
    assert ask("核对王护士交出的交班。")["status"] == "clarify"
    monkeypatch.setattr(skill, "MAX_PAGES", 1)
    partial = ask("交接的第一笔是哪位接的？")
    assert partial["status"] == "partial" and ids(partial) == []
    assert any(f.get("next_before") for f in partial["facts"])
