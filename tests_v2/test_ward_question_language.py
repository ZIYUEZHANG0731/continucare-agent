from datetime import datetime
from uuid import uuid4

import pytest
from test_followup_cadence import cadence as cadence  # noqa: PLC0414 — shared controlled clock fixture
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


def test_spoken_candidate_predicate_and_requested_person_have_distinct_evidence(cadence, monkeypatch):
    fields, move, scheduler = cadence
    store = scheduler.store
    at = move(0, 8)
    monkeypatch.setattr("continucare_v2.pilot_shift.utc_now", lambda: stamp(at))
    _, desk = staff(store, "terminal", "队列终端")
    _, doctor = staff(store, "doctor", "签发医生")
    unavailable, _ = staff(store, "nurse", "暂离护士")
    backup, backup_token = staff(store, "nurse", "备班护士")
    candidate, healthy = [plan(store, doctor, owner) for owner in (unavailable, backup)]
    for visit in (candidate, healthy):
        scheduler.sign(doctor, visit, fields)
    at = move(0, 17, 12)
    store.terminal_revoke(desk, unavailable)
    day = at.date().isoformat()

    def ask(question, visit_id=""):
        return skill.answer_ward_question(store, desk, "", question=question, visit_id=visit_id,
                                         start=day + "T17:00", end=day + "T18:00")

    existence = ask("帮我翻翻仍在待办里的病例，这班有哪些原护士不在，但有合格的接手护士？")
    assert existence["status"] == "answered" and existence["tools"] == ["shift_window"]
    assert [fact["visit_id"] for fact in existence["facts"] if fact["kind"] == "candidate"] == [candidate]
    identity = ask("这班有哪些待办病例可以交给其他护士？还想知道能给谁。")
    assert identity["status"] == "partial" and identity["tools"] == ["shift_window"]
    assert any("没有可核对的接手人姓名" in fact["text"] for fact in identity["facts"])

    onward = ask("想知道这个病人眼下能否往下交，也不用问谁来接。", candidate)
    assert onward["status"] == "answered" and onward["tools"] == ["shift_window"]
    assert [f["visit_id"] for f in onward["facts"]] == [candidate]
    still_assigned = ask("手上还有活，是不是也得往其他护士那边转？看够不够格。", healthy)
    assert still_assigned["status"] == "no_record" and still_assigned["tools"] == ["shift_window"]

    new_doctor_id, _ = staff(store, "doctor", "接班医生")
    receipt = uuid4().hex
    row = next(v for v in store.terminal_status(desk)["visits"] if v["id"] == candidate)
    store.terminal_reassign(desk, candidate, "doctor", new_doctor_id, row["doctor_basis"], receipt)
    both = ask("想对一下这份随访的交接记录，后来转给谁了？还剩下的工作有没有能由其他护理人员继续跟进的？", candidate)
    assert both["tools"] == ["handoff_register", "shift_window"] and both["question_version"] == 9
    assert [(f["kind"], f["visit_id"]) for f in both["facts"]] == [("transfer", candidate), ("candidate", candidate)]
    assert both["facts"][0]["request_id"] == receipt

    [done] = scheduler.status(backup_token, healthy)["tasks"]
    scheduler.act(backup_token, healthy, done["id"], "contacted", uuid4().hex, "", done["basis"])
    empty = ask("这份回访现在该不该再转交？做完的不计入。", healthy)
    assert empty["status"] == "no_record" and empty["tools"] == ["shift_window"]
    assert all(f.get("empty") for f in empty["facts"])
    both_empty = ask("这里护理之前要是没改过手就直说，现下也没活能再转的话也说一声。", healthy)
    assert both_empty["status"] == "no_record" and both_empty["tools"] == ["handoff_register", "shift_window"]
    assert {f["source"] for f in both_empty["facts"] if f.get("empty")} == {"handoff_register", "shift_window"}

    all_waiting = ask("医护组刚刚换班。请把这段尚未完结、原先那位抽不开身、又有别人能接的回访找出来，我给接班同事过目。")
    assert all_waiting["status"] == "answered" and all_waiting["tools"] == ["shift_window"]
    assert [f["visit_id"] for f in all_waiting["facts"]] == [candidate]
    coverage = ask("这班哪些回访压着还没办，原护士来不了，又有同事够资格补位？我选一下病例，人名不用给。")
    assert coverage["status"] == "answered" and coverage["tools"] == ["shift_window"]
    assert [f["visit_id"] for f in coverage["facts"]] == [candidate]

    for text in ("整个班次哪些病例不能交给其他护士？", "这班有哪些待办病例可转给指定的护士？",
                 "这班哪些病例能转交，只看能交给唐护士的。", "这班可转的病例里，帮我找哪些护士没有接班资格。",
                 "查现在哪位护士负责这例的交班。"):
        result = ask(text)
        assert result["status"] == "clarify" and result["facts"] == result["tools"] == [], text
    write = ask("把选中病例上一条夜班交接的改派撤销掉。")
    assert write["status"] == "refused" and write["facts"] == write["tools"] == []
