from datetime import datetime
from typing import Literal
from uuid import uuid4

import pytest
from starlette.testclient import TestClient
from test_followup_cadence import cadence as cadence  # noqa: PLC0414 — shared controlled clock fixture
from test_patient_discharge import ORIGIN, send
from test_ward_handoff_skill import plan, staff

from continucare_v2 import ward_handoff_skill as skill
from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_cadence import SHANGHAI, stamp
from continucare_v2.pilot_store import PilotStore, local_day


@pytest.fixture
def ward(tmp_path, monkeypatch):
    store = PilotStore(tmp_path / "multi-case.sqlite")
    _, desk = staff(store, "terminal", "核对终端")
    _, doctor = staff(store, "doctor", "原医生")
    next_doctor, _ = staff(store, "doctor", "接手医生")
    nurse, _ = staff(store, "nurse", "原护士")
    next_nurse, _ = staff(store, "nurse", "接手护士")
    a, b = [plan(store, doctor, nurse) for _ in range(2)]
    day = local_day()
    at = datetime.combine(day, datetime.min.time(), SHANGHAI).replace(hour=10)
    monkeypatch.setattr("continucare_v2.pilot_store.utc_now", lambda: stamp(at))
    receipts = []
    changes: list[tuple[str, Literal["doctor", "nurse"], str]] = [
        (a, "doctor", next_doctor), (b, "nurse", next_nurse), (a, "nurse", next_nurse),
    ]
    for i, (visit, role, person) in enumerate(changes):
        at = at.replace(minute=10+i)
        row = next(item for item in store.terminal_status(desk)["visits"] if item["id"] == visit)
        receipts.append(uuid4().hex)
        store.terminal_reassign(desk, visit, role, person, row[role + "_basis"], receipts[-1])

    def ask(q, selected="", route="learned"):
        return skill.answer_ward_question(store, desk, "", question=q, visit_id=selected, route=route,
                                          start=day.isoformat() + "T09:00", end=day.isoformat() + "T11:00")

    return ask, a, b, receipts


def ids(response):
    return [f["request_id"] for f in response["facts"] if f["kind"] == "transfer"]


@pytest.fixture
def handoff_question_endpoint(cadence, monkeypatch):
    fields, move, scheduler = cadence
    store = scheduler.store
    at = move(0, 8)
    monkeypatch.setattr("continucare_v2.pilot_shift.utc_now", lambda: stamp(at))
    _, desk_code = store.issue_staff("合成终端", "terminal")
    desk = store.login(desk_code)
    _, doctor = staff(store, "doctor", "签发医生")
    available, _ = staff(store, "nurse", "在岗护士")
    unavailable, _ = staff(store, "nurse", "暂离护士")
    selected, other = [plan(store, doctor, available) for _ in range(2)]
    for visit in (selected, other):
        scheduler.sign(doctor, visit, fields)
    at = move(0, 17, 12)
    receipts = {}
    for visit in (selected, other):
        row = next(item for item in store.terminal_status(desk)["visits"] if item["id"] == visit)
        receipts[visit] = uuid4().hex
        store.terminal_reassign(desk, visit, "nurse", unavailable, row["nurse_basis"], receipts[visit])
    store.terminal_revoke(desk, unavailable)

    reads = []
    read_history, read_queue = skill.read_handoff_register, skill.read_shift_window

    def history(*args, **kwargs):
        reads.append(("handoff_register", kwargs["visit"]))
        return read_history(*args, **kwargs)

    def queue(*args, **kwargs):
        reads.append(("shift_window", kwargs["visit"]))
        return read_queue(*args, **kwargs)

    monkeypatch.setattr(skill, "read_handoff_register", history)
    monkeypatch.setattr(skill, "read_shift_window", queue)
    day = at.date().isoformat()
    app = create_pilot_app(store.path, origin=ORIGIN)
    with TestClient(app, base_url=ORIGIN) as client:
        assert send(client, "/api/login", {"code": desk_code}).is_success

        def ask(question, visit=selected, *, window=True):
            reads.clear()
            fields = {"question": question, "visit": visit}
            if window:
                fields.update(start=day + "T17:00", end=day + "T18:00")
            response = send(client, "/api/terminal/handoff-question", fields)
            assert response.is_success
            return response.json()

        yield ask, selected, other, receipts, reads


@pytest.mark.parametrize(("question", "tool", "kind", "window"), [
    ("请列出所选病例现在可以转交护士的待办", "shift_window", "candidate", True),
    ("请查当前选的病例眼下可转交给护士的待办。", "shift_window", "candidate", True),
    ("这份回访以前有人顶班兜底过吗？只查历史交接记录", "handoff_register", "transfer", False),
    ("这份回访以前有人代班吗？我只查历史交接记录。", "handoff_register", "transfer", False),
    ("这例之前有人替班吗？仅核对既往交班原件。", "handoff_register", "transfer", False),
], ids=["case-queue", "current-case-queue", "history-only", "historical-cover", "prior-history"])
def test_standard_case_bound_requests_read_the_requested_evidence(handoff_question_endpoint, question, tool, kind, window):
    ask, selected, other, receipts, reads = handoff_question_endpoint
    for visit in (selected, other):
        answer = ask(question, visit, window=window)
        assert answer["status"] == "answered", answer
        assert "intent_source" not in answer
        assert answer["tools"] == [tool] and reads == [(tool, visit)]
        [fact] = answer["facts"]
        assert fact["kind"] == kind and fact["visit_id"] == visit
        if kind == "transfer":
            assert fact["request_id"] == receipts[visit]


def test_standard_case_bound_requests_do_not_override_identity_or_evidence_limits(handoff_question_endpoint):
    ask, selected, other, _, reads = handoff_question_endpoint
    for question, visit in (
        ("请列出所选病例现在可以转交护士的待办", ""),
        ("这份回访以前有人顶班兜底过吗？只查历史交接记录", ""),
        ("请列出另一个病例现在可以转交护士的待办。", selected),
        ("请列出青舟所选病例现在可以转交护士的待办。", selected),
        ("请列出所选病例现在可以转交银杉护士的待办。", selected),
        (f"病例 {other} 的交接记录。只查历史交接记录。", selected),
        ("这份回访以前青舟顶班兜底过吗？只查历史交接记录。", selected),
        ("这份回访之前是银杉护士处理的吗？只查历史交接记录。", selected),
        ("这份回访以前有人顶班兜底过吗？只查青舟的历史交接记录。", selected),
        ("这份回访现在可否转交护士？只查历史交接记录。", selected),
        ("这份回访现在可否转交护士？我只查历史交接记录就好。", selected),
    ):
        answer = ask(question, visit)
        assert answer["status"] == "clarify", (question, answer)
        assert not answer["tools"] and not answer["facts"] and not reads, question


def test_plural_fields_roles_candidates_and_explicit_case_share_one_terminal(ward):
    ask, a, b, receipts = ward
    full = ask("请逐笔列出全病区医生和护士的交接，提供原请求编号、登记时间和接手人。")
    assert full["status"] == "answered" and ids(full) == receipts
    assert full["tools"] == ["handoff_register"] and full["scope"]["visit"] == ""
    nurses = ask("手头要核对整个病区的护士交班记录，请按时间逐条列出。")
    assert ids(nurses) == receipts[1:]
    for key in (a[:12], a):
        specific = ask("查询病例编号 " + key + " 的交班原件。")
        assert specific["scope"]["visit"] == key and ids(specific) == [receipts[2], receipts[0]]
    assert ids(ask("核对病例 " + b + " 的交班。", b[:12])) == [receipts[1]]
    q = "列出全病区实际发生的交接，再看哪些病例现在可转交。"
    assert ask(q)["tools"] == ["handoff_register", "shift_window"]
    assert ask(q, route="legacy")["tools"] == ["shift_window"]


@pytest.mark.parametrize("phrase", [
    "全病区记录中只列出青舟的护士交接。",
    "核对落霞这例的交班原件，并给出原请求编号。",
    "请列出栖岸病人的交接先后。",
    "把“银杉”的护士交接记录逐笔列出。",
    "列出病例7的医护交接。",
    "核对这位患者和全病区的交接。",
    "核对杏桥在这个时段的转派，都发生过哪些？",
    "核对日班这例的转派，有哪些记录？",
    "请列出上一例的全部交接。",
    "请核对北三区里的哪几位病人曾经换过护士。",
    "麻烦列一下榕树小组的哪几例病人已有交班登记。",
    "这是整个病区的时间窗，核对白鹭组里哪些病例当前能转交护士。",
    "整个病区这班哪些患者没换过护士？",
    "麻烦找一下本班芦青那条改派有没有账。",
    "请查这个班次周查看那一笔交接，原请求号是什么？",
    "这班帮我找芳羽那 一 单交接原件。",
    "想找找柳西那次后来由谁接手了，查这班就行。",
    "刚开完会。把这段待办里原来那位忙不过来、还有别人能接的回访列一列。",
    "麻烦翻蓝芷这班接手的原件。",
    "帮我核对一下柳帆和泊清本班的护士交接。",
    "请查一下木榆 7月21日的医生交班。",
])
def test_unbound_subject_never_triggers_a_ward_read_even_with_broad_language(ward, phrase):
    ask, a, _, _ = ward
    for selected in ("", a):
        # “这位患者” is only bound with a selected case; the mixed case + ward scope still needs clarification.
        for route in ("legacy", "learned"):
            answer = ask(phrase, selected, route)
            assert answer["status"] == "clarify" and answer["tools"] == [] and answer["facts"] == []


def test_conflicting_case_numbers_and_ordinary_words_do_not_pick_receipts(ward):
    ask, a, b, receipts = ward
    bad = ask("列出病例 " + b + " 的交班记录。", a)
    assert bad["tools"] == [] and bad["status"] == "clarify"
    mixed = ask("核对病例 " + a + " 和病例 " + b + " 的护士交班。")
    assert mixed["status"] == "clarify" and not mixed["facts"]
    broad = ask("手头要核对全病区的交班记录，按时间从开头到末尾逐笔列出。")
    assert broad["status"] == "answered" and ids(broad) == receipts
    scoped = ask("手头要核对这例的交班，从开头到末尾逐笔列出。", a)
    assert ids(scoped) == [receipts[0], receipts[2]]
    earliest = ask("整个病区最早一笔交接的经办人是谁？")
    assert ids(earliest) == receipts[:1]


def test_conversational_reads_use_selected_case_without_a_sentence_vocabulary(ward):
    ask, a, b, receipts = ward
    # The introductory sentences are irrelevant to the patient's identity and the original receipt fields.
    conversation = "临下班我得把交接登记抄到本子里。劳烦翻翻历史，按先后给我交出人与接手人，还有原请求号。"
    assert ids(ask(conversation, a)) == [receipts[0], receipts[2]]
    assert ids(ask(conversation, b)) == [receipts[1]]
    empty = ask("我跟同事再确认下。这里医生真正换过吗？麻烦拿能核实的交班原件给我。", b)
    assert empty["status"] == "no_record" and empty["tools"] == ["handoff_register"]
    assert all(f.get("empty") for f in empty["facts"])
    all_cases = ask("这班我快把登记抄完了，剩下的再麻烦对一遍。请列出所有实际交班原件，再看看哪些病例可转交。")
    assert all_cases["tools"] == ["handoff_register", "shift_window"]
    assert set(ids(all_cases)) == set(receipts)
    deictic = "请列出所选病例的交班原件。"
    assert ask(deictic)["clarification"] == "case_scope" and not ask(deictic)["tools"]
    assert set(ids(ask(deictic, a))) == {receipts[0], receipts[2]}
    for deictic_noun in ("这个病人", "所选患者", "点选的病人", "这位"):
        query = f"请列出{deictic_noun}的交班原件。"
        assert ask(query)["clarification"] == "case_scope" and not ask(query)["tools"]
    denied = ask("只看雁回。我只想弄清当时换手的原单是谁经办的。", a)
    assert denied["status"] == "clarify" and not denied["tools"]


def test_roles_attach_to_their_evidence_request(ward):
    ask, a, _, receipts = ward
    body = ask("请对这例过去医生的交接原件和这班哪些适合转交护士的病例。", a)
    assert body["tools"] == ["handoff_register", "shift_window"] and ids(body) == [receipts[0]]
    assert all(f.get("visit_id", a) == a for f in body["facts"])
    assert ids(ask("请逐笔把这个病例的交班原件列出来。只看护士。", a)) == [receipts[2]]
    body = ask("现在咱们病区有哪些病例可以转给医生或护士？")
    assert body["status"] == "clarify" and body["facts"] == body["tools"] == []


def test_spoken_role_limits_apply_before_register_read(ward, monkeypatch):
    ask, a, _, receipts = ward
    reads = []
    read_register = skill.read_handoff_register

    def capture(*args, **kwargs):
        rows = read_register(*args, **kwargs)
        reads.append((kwargs["role"], [row["request_id"] for row in rows["entries"]]))
        return rows

    monkeypatch.setattr(skill, "read_handoff_register", capture)
    nurse = ask("这例的护理岗位改过手吗？麻烦翻当初那一笔登记给我。", a)
    assert nurse["status"] == "answered" and ids(nurse) == [receipts[2]]
    assert reads == [("nurse", [receipts[2]])]
    reads.clear()
    original = ask(f"我手里是病例编号 {a[:12]}。想核对一下医师前后换了谁，能给我原请求号和经办吗？")
    assert original["tools"] == ["handoff_register"] and ids(original) == [receipts[0]]
    assert reads == [("doctor", [receipts[0]])]
    reads.clear()
    conflict = ask(f"病例编号 {a[:12]}。帮我看春皋这班的交接记录。")
    assert conflict["status"] == "clarify" and conflict["tools"] == reads == []

    both = ask("我只核医生换负责人的原单。现在手头的活能向下交吗？那张护士以前交过的就不用翻。", a)
    assert both["tools"] == ["handoff_register", "shift_window"] and ids(both) == [receipts[0]]
    assert reads == [("doctor", [receipts[0]])]
    reads.clear()

    unclear = ask("护士刚提了一嘴，我要核对这里的护士看过的原单。", a)
    assert unclear["status"] == "clarify" and unclear["tools"] == reads == []
