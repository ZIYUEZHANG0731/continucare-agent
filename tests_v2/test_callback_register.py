from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414 — shared browser fixture
from test_browser import voice_browser_server
from test_followup_cadence import cadence as cadence  # noqa: PLC0414 — shared scenario clock
from test_handoff_review import stub_api
from test_patient_discharge import hospital_bundle
from test_patient_entry import team_case

from continucare_v2.discharge import hospital_namespace, read_visit
from continucare_v2.handoff import HospitalReader
from continucare_v2.pilot_cadence import FollowupCadence
from continucare_v2.pilot_callback_register import read_callback_register
from continucare_v2.pilot_store import PilotStore
from continucare_v2.store import WorkflowError


def open_followup(cadence):
    fields, move, scheduler = cadence
    store = scheduler.store
    day = move(0, 8).date()
    visit, _, invite, nurse, nurse_key, _ = team_case(store, day, scheduler, fields)
    _, desk_key = store.issue_staff("合成登记终端", "terminal")
    move(0, 17)
    task = scheduler.status(nurse, visit)["tasks"][0]
    scheduler.act(nurse, visit, task["id"], "no_answer", uuid4().hex, "", task["basis"])
    return scheduler, visit, day.isoformat(), nurse, nurse_key, desk_key, invite, task["id"]


def booked(scheduler, visit, nurse, day, when):
    task = scheduler.status(nurse, visit)["tasks"][0]
    booking = uuid4().hex
    scheduler.plan_callback(nurse, visit, task["id"], f"{day}T{when}", booking, task["basis"])
    return booking


def test_completion_receipt_belongs_to_one_original_booking(cadence):
    scheduler, visit, day, nurse, _, desk_key, _, task_id = open_followup(cadence)
    desk = scheduler.store.login(desk_key)
    first = booked(scheduler, visit, nurse, day, "18:00")
    second = booked(scheduler, visit, nurse, day, "18:00")
    current = scheduler.status(nurse, visit)["tasks"][0]
    request = uuid4().hex
    with pytest.raises(WorkflowError) as mismatch:
        scheduler.act(nurse, visit, task_id, "contacted", request, "", current["basis"], completed_booking=first)
    assert mismatch.value.status == 409
    assert current["active_booking"] == second
    workers = [FollowupCadence(PilotStore(scheduler.store.path)) for _ in range(2)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda worker: worker.act(nurse, visit, task_id, "contacted", request, "", current["basis"],
                                                completed_booking=second), workers))
    with pytest.raises(WorkflowError) as replay:
        scheduler.act(nurse, visit, task_id, "contacted", request, "", current["basis"])
    assert replay.value.status == 409
    results = read_callback_register(scheduler.store, desk, "", visit, day)["entries"]
    assert [row["id"] for row in results] == [second, first]
    assert results[0]["completed_by"] == "合成护士" and results[0]["completed_at"]
    assert results[1]["completed_at"] is None
    with scheduler.store.tx() as db:
        assert db.execute("SELECT count(*) FROM followup_callback_booking_completions").fetchone()[0] == 1


def test_no_answer_evidence_and_legacy_closure_are_separate(cadence):
    scheduler, visit, day, nurse, _, desk_key, _, task_id = open_followup(cadence)
    desk = scheduler.store.login(desk_key)
    booking = booked(scheduler, visit, nurse, day, "17:30")
    def latest():
        return scheduler.status(nurse, visit)["tasks"][0]
    scheduler.act(nurse, visit, task_id, "no_answer", uuid4().hex, "", latest()["basis"], "keep")
    receipt = read_callback_register(scheduler.store, desk, "", visit, day)["entries"][0]
    assert (receipt["id"], receipt["disposition"], receipt["completed_at"]) == (booking, "keep", None)
    cadence[1](0, 18)
    scheduler.act(nurse, visit, task_id, "no_answer", uuid4().hex, "", latest()["basis"], "due")
    scheduler.act(nurse, visit, task_id, "contacted", uuid4().hex, "", latest()["basis"], staff_note="合成私有交班备注")
    receipt = read_callback_register(scheduler.store, desk, "", visit, day)["entries"][0]
    assert (receipt["disposition"], receipt["attempted_by"], receipt["completed_by"]) == ("due", "合成护士", None)
    assert "合成私有交班备注" not in str(receipt)


def test_lookup_day_pagination_and_old_database(cadence):
    scheduler, visit, day, nurse, _, desk_key, _, _ = open_followup(cadence)
    store = scheduler.store
    desk = store.login(desk_key)
    ids = [booked(scheduler, visit, nurse, day, f"19:{n:02}") for n in range(12)]
    with store.tx(write=True) as db:
        db.execute("DROP TABLE followup_callback_booking_plans")
        db.execute("DROP TABLE followup_callback_booking_completions")
    store = PilotStore(store.path)
    newest = read_callback_register(store, desk, "", visit, day)
    assert [row["id"] for row in newest["entries"]] == ids[:1:-1]
    older = read_callback_register(store, desk, "", visit, day, newest["next_before"])
    assert [row["id"] for row in older["entries"]] == ids[1::-1]
    assert older["next_before"] is None
    assert read_callback_register(store, desk, "", visit, "2020-01-01")["entries"] == []
    for bad in ("", "2026-02-31", "20260107", "9999-12-31"):
        with pytest.raises(WorkflowError) as result:
            read_callback_register(store, desk, "", visit, bad)
        assert result.value.status == 400


def test_phone_saves_and_finds_specific_callback_after_it_leaves_the_queue(cadence, browser):
    scheduler, visit, day, nurse, nurse_key, desk_key, _, _ = open_followup(cadence)
    original = booked(scheduler, visit, nurse, day, "18:15")
    with voice_browser_server(scheduler.store.path, None) as origin, browser.new_context(
        viewport={"width": 390, "height": 844}, has_touch=True, timezone_id="Asia/Shanghai",
    ) as phone, browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True) as terminal:
        page = phone.new_page()
        page.goto(origin + "/preparation")
        page.get_by_label("访问码", exact=True).fill(nurse_key)
        page.get_by_role("button", name="进入工作区", exact=True).click()
        case = page.get_by_role("button", name="验收用随访", exact=False)
        case.first.click()
        with page.expect_response(lambda response: response.url.endswith("/cadence/action")) as saved:
            page.get_by_role("button", name="登记这笔预约回拨已完成", exact=True).click()
        assert saved.value.ok
        desk = terminal.new_page()
        desk.goto(origin + "/preparation")
        desk.get_by_label("访问码", exact=True).fill(desk_key)
        desk.get_by_role("button", name="进入工作区", exact=True).click()
        desk.get_by_text("计划签发登记", exact=True).click()
        desk.get_by_label("随访编号（12 位或完整编号）").fill(visit)
        desk.get_by_role("button", name="查询签发记录").click()
        desk.get_by_text("查看本例的回拨登记", exact=True).click()
        desk.get_by_label("原预约日期（北京时间）").fill(day)
        desk.get_by_role("button", name="核对原预约回拨").click()
        row = desk.locator("li").filter(has_text=original)
        expect(row).to_contain_text("合成护士 已登记这笔预约回拨完成")
        expect(row).to_contain_text("18:15")


def test_hospital_booking_receipt_checks_current_and_original_source(cadence):
    fields, move, scheduler = cadence
    store = scheduler.store
    starts = move(0, 8).date()
    day = starts.isoformat()
    plan = {"kind": "check-appointment", "label": "合成回拨病例", "appointment": (starts + timedelta(days=7)).isoformat(),
            "instruction": "合成安排", "provenance": "合成依据", "contact": "010-55550129"}
    with stub_api(lambda *_: (200, hospital_bundle(plan["appointment"]))) as origin:
        namespace = hospital_namespace(origin)
        authority = read_visit(HospitalReader(origin), "TEST-A")
    doctor_id, doctor_key = store.issue_staff("归属检验医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("归属检验护士", "nurse")
    _, desk_key = store.issue_staff("归属检验终端", "terminal")
    for account in (doctor_id, nurse_id):
        store.set_hospital_scope(account, namespace, "TEST-A", "合成回拨病例")
    doctor, nurse, desk = map(store.login, (doctor_key, nurse_key, desk_key))
    visit = store.publish(doctor, plan, uuid4().hex, authority, nurse=nurse_id)["id"]
    scheduler.sign(doctor, visit, fields)
    move(0, 17)
    task = scheduler.status(nurse, visit)["tasks"][0]
    scheduler.act(nurse, visit, task["id"], "no_answer", uuid4().hex, "", task["basis"])
    booking = booked(scheduler, visit, nurse, day, "18:05")
    assert read_callback_register(store, nurse, namespace, visit, day)["entries"][0]["id"] == booking
    assert read_callback_register(store, desk, namespace, visit, day)["entries"][0]["id"] == booking
    with pytest.raises(WorkflowError) as other_namespace:
        read_callback_register(store, desk, "another-hospital", visit, day)
    assert other_namespace.value.status == 404
    # Restore a pre-feature hospital database. A historical callback without a signing revision cannot be attributed.
    with store.tx(write=True) as db:
        db.execute("DROP TABLE followup_callback_booking_plans")
    restored = PilotStore(store.path)
    assert read_callback_register(restored, desk, namespace, visit, day)["entries"] == []
    legacy = FollowupCadence(restored)
    old_task = legacy.status(nurse, visit)["tasks"][0]
    assert "active_booking" not in old_task
    with pytest.raises(WorkflowError) as unproven:
        legacy.act(nurse, visit, task["id"], "contacted", uuid4().hex, "", old_task["basis"], completed_booking=booking)
    assert unproven.value.status == 409


def test_same_name_nurses_and_cross_day_replacement_keep_exact_sources(cadence):
    scheduler, visit, day, nurse, _, desk_key, _, task_id = open_followup(cadence)
    store = scheduler.store
    desk = store.login(desk_key)
    old_id = store.session_account(nurse)
    first = booked(scheduler, visit, nurse, day, "23:59")
    owner, key = store.issue_staff("合成护士", "nurse")
    later_nurse = store.login(key)
    basis = store.terminal_status(desk)["visits"][0]["nurse_basis"]
    store.terminal_reassign(desk, visit, "nurse", owner, basis, uuid4().hex)
    tomorrow = (cadence[1](0, 17).date() + timedelta(days=1)).isoformat()
    second = booked(scheduler, visit, later_nurse, tomorrow, "00:01")
    active = scheduler.status(later_nurse, visit)["tasks"][0]
    request = uuid4().hex
    for _ in range(2):
        scheduler.act(later_nurse, visit, task_id, "no_answer", request, "", active["basis"], "keep")
    active = scheduler.status(later_nurse, visit)["tasks"][0]
    scheduler.act(later_nurse, visit, task_id, "contacted", uuid4().hex, "", active["basis"], completed_booking=second)
    with pytest.raises(WorkflowError) as denied:
        read_callback_register(store, nurse, "", visit, day)
    assert denied.value.status == 404
    first_row, = read_callback_register(store, desk, "", visit, day)["entries"]
    second_row, = read_callback_register(store, later_nurse, "", visit, tomorrow)["entries"]
    assert first_row["plan_revision"] == second_row["plan_revision"] == 1
    assert first_row["booked_by"] == second_row["completed_by"] == "合成护士"
    assert first_row["booked_by_id"] == old_id != owner
    assert second_row["completed_by_id"] == second_row["attempted_by_id"] == second_row["booked_by_id"] == owner
    assert first_row["replaced_by"] == second and first_row["replacement_scheduled_for"] == second_row["scheduled_for"]
    assert second_row["replaces"] == first and second_row["previous_scheduled_for"] == first_row["scheduled_for"]
    assert first_row["linked_attempt_count"] == 0 and second_row["linked_attempt_count"] == 2


def test_concurrent_rebooking_records_one_successor_and_discharged_slot_stays_distinct(cadence):
    scheduler, visit, day, nurse, _, desk_key, _, task_id = open_followup(cadence)
    first = booked(scheduler, visit, nurse, day, "17:10")
    basis = scheduler.status(nurse, visit)["tasks"][0]["basis"]

    def move_booking(_):
        worker = FollowupCadence(PilotStore(scheduler.store.path))
        request = uuid4().hex
        try:
            worker.plan_callback(nurse, visit, task_id, day + "T17:15", request, basis)
            worker.plan_callback(nurse, visit, task_id, day + "T17:15", request, basis)
        except WorkflowError as refused:
            assert refused.status == 409
            return None
        return request

    with ThreadPoolExecutor(max_workers=2) as pool:
        second, = (result for result in pool.map(move_booking, range(2)) if result)
    cadence[1](0, 18)
    active = scheduler.status(nurse, visit)["tasks"][0]
    scheduler.act(nurse, visit, task_id, "no_answer", uuid4().hex, "", active["basis"], "due")
    third = booked(scheduler, visit, nurse, day, "18:30")
    desk = scheduler.store.login(desk_key)
    entries = read_callback_register(scheduler.store, desk, "", visit, day)["entries"]
    assert [row["id"] for row in entries] == [third, second, first]
    assert [row["replaces"] for row in entries] == [None, first, None]
    assert [row["replaced_by"] for row in entries] == [None, None, second]
    assert [row["linked_attempt_count"] for row in entries] == [0, 1, 0]


def test_restored_register_shows_only_evidence_present_in_that_snapshot(cadence, tmp_path):
    scheduler, visit, day, nurse, _, desk_key, _, task_id = open_followup(cadence)
    original = booked(scheduler, visit, nurse, day, "19:00")
    store = scheduler.store
    desk = store.login(desk_key)
    before, after = (tmp_path / name for name in ("before-completion.sqlite", "after-completion.sqlite"))
    store.backup(before)
    status = scheduler.status(nurse, visit)["tasks"][0]
    scheduler.act(nurse, visit, task_id, "contacted", uuid4().hex, "", status["basis"], completed_booking=original)
    store.backup(after)
    for backup, expected_count in ((before, 0), (after, 1)):
        restored = PilotStore(backup)
        with pytest.raises(WorkflowError) as expired:
            read_callback_register(restored, desk, "", visit, day)
        assert expired.value.status == 401
        _, restored_key = restored.issue_staff("合成恢复终端", "terminal")
        result = read_callback_register(restored, restored.login(restored_key), "", visit, day)
        assert result["withdrawn"] and result["backup_stopped"]
        row, = result["entries"]
        assert row["id"] == original and row["linked_attempt_count"] == expected_count
        assert bool(row["completed_at"]) == bool(expected_count)
