import pytest
from test_ward_question_scope import ids
from test_ward_question_scope import ward as ward  # noqa: PLC0414 — shared staffed ward fixture

from continucare_v2 import ward_handoff_skill as skill
from continucare_v2.store import WorkflowError
from continucare_v2.ward_question_scope import resolve_case
from continucare_v2.ward_question_window import align_window


def test_distinct_subject_for_each_evidence_source(ward, monkeypatch):
    ask, visit, _, receipts = ward
    visits = []
    register = skill.read_handoff_register
    queue = skill.read_shift_window

    def observed_register(*args, **kwargs):
        visits.append(("handoff_register", kwargs["visit"]))
        page = register(*args, **kwargs)
        assert kwargs["role"] == "nurse" and all(r["role"] == "nurse" for r in page["entries"])
        return page

    def observed_queue(*args, **kwargs):
        visits.append(("shift_window", kwargs["visit"]))
        return queue(*args, **kwargs)

    monkeypatch.setattr(skill, "read_handoff_register", observed_register)
    monkeypatch.setattr(skill, "read_shift_window", observed_queue)
    result = ask("查这例的护士交班原件；全班哪些病例现在可转交？", visit)
    assert visits == [("handoff_register", visit), ("shift_window", "")]
    assert ids(result) == [receipts[2]]
    scopes = result["evidence_scopes"]
    assert scopes["handoff_register"]["visit"] == visit and scopes["shift_window"]["visit"] == ""
    assert scopes["handoff_register"]["start"] == scopes["shift_window"]["start"]
    assert "当前可转交病例核对整个班次" in result["summary"]

    visits.clear()
    reverse = ask("全班护士的交班原件逐笔列出；这个病例现在能转交吗？", visit)
    assert visits == [("handoff_register", ""), ("shift_window", visit)]
    assert set(ids(reverse)) == {receipts[1], receipts[2]}

    for question in ("查这例的护士交班原件；全班哪些病例现在可转交？",
                     "全班护士的交班原件逐笔列出；这个病例现在能转交吗？"):
        visits.clear()
        with pytest.raises(WorkflowError) as denied:
            ask(question, "f" * 32)
        assert denied.value.status == 404 and not visits


@pytest.mark.parametrize("text", [
    "这例换过护士吗？另外不用看全班，哪些病例可以转交？",
    "全班的护士交班和可转交病例都列一下。",
    "这个病例护士的交班原件；全班里名叫林苹的病人能转交吗？",
    "这个病例护士的交班原件；除了曜石患者，全班哪些病例能转交？",
])
def test_conflicting_or_unverifiable_subjects_stop_before_lookup(ward, text):
    ask, visit, _, _ = ward
    result = ask(text, visit)
    assert result["status"] == "clarify" and result["facts"] == result["tools"] == []


@pytest.mark.parametrize("text", [
    "上个班有哪些病例能转交？", "这个班之前的原件有几份？",
    "上星期二的交班原件有哪些？", "九点和十一点分别有谁交班？",
    "九点查到的交班，还有十一点登记的那笔，分别是谁？",
])
def test_unselected_or_disjoint_times_cannot_become_the_selected_interval(text):
    scope = {"start": "2027-08-11T08:00", "end": "2027-08-11T13:00"}
    original = scope.copy()
    assert align_window(text, scope, "2027-08-11T02:00:00+00:00")
    assert scope == original


@pytest.mark.parametrize("text", ["九点和十一点之间哪些病例可转交？", "9:00–11:00 哪些病例等着接？"])
def test_two_clocks_joined_as_a_range_can_narrow_the_shift(text):
    scope = {"start": "2027-08-11T08:00", "end": "2027-08-11T13:00"}
    assert align_window(text, scope, "2027-08-11T02:00:00+00:00") == ""
    assert scope == {"start": "2027-08-11T09:00", "end": "2027-08-11T11:00"}


@pytest.mark.parametrize("question", [
    "昨天这例的护士交班有哪些？另外今天全班哪些病例能转交？",
    "昨天八点到九点查这例的交班；明天全班哪些病例能转交？",
    "4月2日与4月4日分开查全班交班。",
])
def test_separate_dates_are_never_stretched_to_one_shift(question):
    scope = {"start": "", "end": ""}
    assert align_window(question, scope, "2027-04-08T02:00:00+00:00")
    assert scope == {"start": "", "end": ""}


@pytest.mark.parametrize(("question", "start", "end"), [
    ("4月2日至4月4日列出全班交班。", "2027-04-02T00:00", "2027-04-05T00:00"),
    ("4月2日晚九点到4月3日早上八点交班。", "2027-04-02T21:00", "2027-04-03T08:00"),
])
def test_an_explicit_cross_date_interval_remains_available(question, start, end):
    scope = {"start": "", "end": ""}
    assert align_window(question, scope, "2027-04-08T02:00:00+00:00") == ""
    assert scope == {"start": start, "end": end}


def test_missing_binding_and_shift_choice_get_specific_questions_before_reads(ward):
    ask, visit, _, _ = ward
    for selection in ("", visit):
        bed = ask("挨着门口那张床的患者把班交给谁了？", selection)
        assert bed["clarification"] == "case_scope" and "随访编号" in bed["answer"]
        assert not bed["tools"] and not bed["facts"]
        shift = ask("是晚班还是下一班换的人？等我确认再查。", selection)
        assert shift["clarification"] == "shift_scope" and "起止" in shift["answer"]
        assert not shift["tools"] and not shift["facts"]


def test_delegated_transfer_and_requested_name_get_read_only_explanation(ward):
    ask, visit, _, _ = ward
    action = ask("麻烦把所选病例直接转了吧，把接班同事的姓名发我。", visit)
    assert action["status"] == "refused" and "改派" in action["answer"] and "无法提供接手人姓名" in action["answer"]
    assert not action["tools"] and not action["facts"]


def test_previous_named_shift_cannot_use_a_current_interval_or_expand_to_whole_day():
    text = "查这个班的待办，还要昨早班的护士交班原件。"
    for day_start, day_end in [("2027-09-10T08:00", "2027-09-10T16:00"), ("", "")]:
        scope = {"start": day_start, "end": day_end}
        assert align_window(text, scope, "2027-09-10T06:00:00+00:00")
        assert scope == {"start": day_start, "end": day_end}


def test_unspecified_bed_and_shift_and_delegated_staff_selection(ward):
    ask, _, _, _ = ward
    unclear = ask("已经换手的回执帮我查查。我忘了是哪张床，也记不清是哪一班。")
    assert not unclear["tools"] and all(word in unclear["answer"] for word in ("编号", "起止"))
    order = ask("这次换班直接挑一位能接班的护士换上去。")
    assert order["status"] == "refused" and not order["tools"] and not order["facts"]


def test_a_lookup_verb_before_a_date_does_not_hide_a_named_subject():
    query = "请捞一下 7 月 18 日十二点到十二点半这段的交班原件。"
    selected = "a" * 32
    assert resolve_case(query, selected) == (selected, "")
    assert resolve_case(query.replace("一下 ", "一下栾棠 "), selected)[1]
