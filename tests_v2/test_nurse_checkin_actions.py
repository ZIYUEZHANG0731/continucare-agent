from datetime import timedelta
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server
from test_followup_cadence import cadence as cadence  # noqa: PLC0414
from test_patient_entry import team_case

from continucare_v2.pilot_store import PilotStore, local_day
from continucare_v2.store import WorkflowError


@pytest.fixture
def case(tmp_path):
    store = PilotStore(tmp_path / "synthetic-nurse-checkin-actions.sqlite")
    _, doctor_code = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_code = store.issue_staff("合成护士", "nurse")
    successor, successor_code = store.issue_staff("合成接班护士", "nurse")
    _, terminal_code = store.issue_staff("合成医院终端", "terminal")
    doctor, nurse, terminal = map(store.login, (doctor_code, nurse_code, terminal_code))
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成护士处理病例", "instruction": "合成出院安排。",
        "provenance": "合成签发", "contact": "科室电话见出院小结",
        "appointment": (local_day() + timedelta(days=3)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient = store.login(invite, role="patient")
    report = store.record_checkin(patient, visit, 1, "same", "合成近况原话。", uuid4().hex)
    return store, visit, report, patient, terminal, nurse_id, nurse_code, successor, successor_code


def open_case(page, address, nurse_code):
    page.goto(address)
    page.get_by_label("访问码", exact=True).fill(nurse_code)
    page.get_by_role("button", name="进入工作区", exact=True).click()
    page.get_by_role("button", name="合成护士处理病例", exact=False).click()


@pytest.mark.parametrize(("kind", "outage"), [
    ("review", "none"), ("review", "write"), ("review", "next-read"), ("review", "next-changed"),
    ("refer", "manual"), ("refer", "none"), ("refer", "write"), ("refer", "next-read"),
])
def test_review_and_continue_preserves_the_current_record_on_interruptions(case, browser, kind, outage):
    store, visit, report, _, _, nurse_id, nurse_code, *_ = case
    _, doctor_code = store.issue_staff("合成下一位的医生", "doctor")
    nurse = store.login(nurse_code)
    next_visit = store.publish(store.login(doctor_code), {
        "kind": "check-appointment", "label": "下一份合成随访", "instruction": "合成出院安排。",
        "provenance": "合成签发", "contact": "科室电话见出院小结",
        "appointment": (local_day() + timedelta(days=4)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    invite = store.release_invitation(nurse, next_visit, 1, uuid4().hex)
    patient = store.login(invite, role="patient")
    next_report = store.record_checkin(patient, next_visit, 1, "worse", "下一条合成近况。", uuid4().hex)
    with voice_browser_server(store.path, None) as origin, browser.new_context(
        viewport={"width": 390, "height": 780},
    ) as phone:
        page = phone.new_page()
        open_case(page, origin, nurse_code)
        source = page.locator("#checkin-" + report)
        target = page.locator("#checkin-" + next_report)
        button_name = ("核对并打开下一条" if kind == "review" else
                       "转交这条近况" if outage == "manual" else "转交并打开下一条")
        action = source.get_by_role("button", name=button_name, exact=True)
        writes = []
        page.on("request", lambda req: writes.append(req.url) if req.method == "POST" and "/checkins/" in req.url else None)
        if outage not in {"none", "manual"}:
            path = "/api/visits/" + (visit + "/checkins/" + kind if outage == "write" else next_visit + "/checkins")
            page.evaluate("""({ path, outage, kind }) => {
              const fetchNow = window.fetch;
              window.syntheticNextReviewAttempts = 0;
              window.fetch = (url, options) => {
                if (url !== path) return fetchNow(url, options);
                window.syntheticNextReviewAttempts += 1;
                if (outage === "next-changed") return new Promise(resolve => {
                  document.documentElement.dataset.nextReviewHeld = "true";
                  window.releaseNextReview = () => resolve(fetchNow(url, options));
                });
                if (outage === "write" && kind === "refer") return fetchNow(url, options).then(result => {
                  if (!result.ok) return result;
                  throw new TypeError("合成转交回包丢失");
                });
                return Promise.resolve(new Response('{"error":"合成读取或保存中断"}', {
                  status: 503, headers: {"Content-Type":"application/json"},
                }));
              };
              window.restoreNextReview = () => { window.fetch = fetchNow; };
            }""", {"path": path, "outage": outage, "kind": kind})
        action.click()
        if outage == "write":
            expect(source.get_by_role("status")).to_contain_text("这次提交的结果待核对")
            expect(target).to_have_count(0)
            if kind == "refer":
                source.get_by_role("button", name="重新读取近况", exact=True).click()
                expect(source.locator("[data-checkin-stage]")).to_have_text("已转给负责医生")
                expect(target).to_have_count(0)
        elif outage == "next-read":
            expected = "已核对" if kind == "review" else "已转交给医生"
            expect(source.get_by_role("status")).to_contain_text(expected + "。暂时无法打开")
            expect(target).to_have_count(0)
            page.evaluate("window.restoreNextReview()")
            source.get_by_role("button", name="重新打开下一条", exact=True).click()
            expect(target).to_be_focused()
        elif outage == "next-changed":
            expect(page.locator("html")).to_have_attribute("data-next-review-held", "true")
            store.review_checkin(nurse, next_visit, next_report, assignment=store.detail(nurse, next_visit)["reply_draft_scope"])
            page.evaluate("window.releaseNextReview()")
            expect(source.get_by_role("status")).to_contain_text("下一条待办有更新")
            expect(target).to_have_count(0)
        elif outage == "manual":
            expect(source.locator("[data-checkin-stage]")).to_have_text("已转给负责医生")
            expect(source).to_be_focused()
            page.get_by_role("button", name="返回计划列表", exact=True).click()
            page.get_by_role("button", name="下一份合成随访", exact=False).click()
            expect(target).to_be_focused()
        else:
            expect(target).to_be_focused()
        if outage not in {"none", "manual"}:
            assert page.evaluate("window.syntheticNextReviewAttempts") == 1
        saved = outage != "write" or kind == "refer"
        assert writes == ([origin + "/api/visits/" + visit + "/checkins/" + kind] if saved else [])
        result = store.checkins(nurse, visit)["entries"][0]
        assert bool(result["reviewed_at"]) == saved
        assert bool(result["doctor_pending"]) == (kind == "refer" and saved)
        assert bool(store.checkins(nurse, next_visit)["entries"][0]["reviewed_at"]) == (outage == "next-changed")


def test_review_and_continue_stays_on_the_original_after_an_assignment_round_trip(case, browser):
    store, visit, report, patient, terminal, nurse_id, nurse_code, successor, _ = case
    next_report = store.record_checkin(patient, visit, 1, "worse", "同一患者的另一条合成近况。", uuid4().hex, separate=True)
    with voice_browser_server(store.path, None) as origin, browser.new_context() as device:
        page = device.new_page()
        open_case(page, origin, nurse_code)
        source = page.locator("#checkin-" + report)
        target = page.locator("#checkin-" + next_report)
        action = source.get_by_role("button", name="核对并打开下一条", exact=True)
        expect(action).to_be_visible()
        page.evaluate("""path => {
          const original = window.fetch;
          let reads = 0;
          window.fetch = (url, options) => {
            if (url !== path || ++reads !== 2) return original(url, options);
            return new Promise(resolve => {
              document.documentElement.dataset.continuationRead = "held";
              window.releaseContinuation = () => resolve(original(url, options));
            });
          };
        }""", "/api/visits/" + visit + "/checkins")
        action.click()
        expect(page.locator("html")).to_have_attribute("data-continuation-read", "held")
        for recipient in (successor, nurse_id):
            row = next(item for item in store.terminal_status(terminal)["visits"] if item["id"] == visit)
            store.terminal_reassign(terminal, visit, "nurse", recipient, row["nurse_basis"], uuid4().hex)
        page.evaluate("window.releaseContinuation()")
        expect(source.get_by_role("status")).to_contain_text("当前随访的接手人已更新")
        expect(target).not_to_be_focused()
        nurse = store.login(nurse_code)
        records = {item["id"]: item for item in store.checkins(nurse, visit)["entries"]}
        assert records[report]["reviewed_at"] and not records[next_report]["reviewed_at"]


def test_nurse_opens_the_exact_amended_report_that_closed_the_callback(browser, cadence):
    fields, move, scheduler = cadence
    store = scheduler.store
    day = move(0, 8).date()
    visit, _, invite, nurse, nurse_key, _ = team_case(store, day, scheduler, fields)
    patient = store.login(invite, role="patient")
    store.detail(patient, visit)
    move(0, 17)
    task = next(item for item in scheduler.status(nurse, visit)["tasks"] if not item["closed_at"])
    move(0, 17, 10)
    reported = store.record_checkin(patient, visit, 1, "same", "这条合成补填结束了回访。", uuid4().hex)
    move(0, 17, 12)
    corrected = "这条结束回访的合成补填已经更正。"
    store.amend_checkin(patient, visit, reported, "", "same", corrected, uuid4().hex)
    move(0, 17, 15)
    unrelated = store.record_checkin(patient, visit, 1, "same", "稍后提交的另一条独立近况。", uuid4().hex, separate=True)
    assert store.checkins(nurse, visit)["entries"][0]["id"] == unrelated
    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True) as phone,
    ):
        page = phone.new_page()
        methods = []
        page.on("request", lambda request: methods.append(request.method) if "/checkins" in request.url else None)
        page.goto(address + "/preparation?visit=" + visit)
        page.get_by_label("访问码", exact=True).fill(nurse_key)
        page.get_by_role("button", name="进入工作区", exact=True).click()
        card = page.get_by_role("region", name="患者已补填近况", exact=True)
        card.get_by_role("button", name="查看患者补填", exact=True).click()
        exact = page.locator("#checkin-" + reported)
        expect(exact).to_be_focused(timeout=3000)
        expect(exact.get_by_text(corrected, exact=True)).to_be_visible()
        expect(page.locator("#checkin-" + unrelated)).not_to_be_focused()
        assert "POST" not in methods
    with pytest.raises(WorkflowError, match="当前回访的关联"):
        store.checkins(nurse, visit, include=unrelated, contact=task["id"])
    with store.tx() as db:
        assert db.execute("SELECT outcome FROM followup_cadence_tasks WHERE id=?", (task["id"],)).fetchone()[0] == "reported"
        assert db.execute("SELECT count(*) FROM followup_cadence_actions WHERE task_id=?", (task["id"],)).fetchone()[0] == 0


def test_nurse_can_open_a_worsening_report_without_leaving_the_open_callback(browser, cadence):
    fields, move, scheduler = cadence
    store = scheduler.store
    day = move(0, 8).date()
    visit, _, invite, nurse, nurse_key, _ = team_case(store, day, scheduler, fields)
    patient = store.login(invite, role="patient")
    store.detail(patient, visit)
    move(0, 17)
    callback = next(task for task in scheduler.status(nurse, visit)["tasks"] if not task["closed_at"])
    move(0, 17, 8)
    wording = "合成患者独立提交的加重原话。"
    report = store.record_checkin(patient, visit, 1, "worse", wording, uuid4().hex, separate=True)
    move(0, 17, 9)
    other = store.record_checkin(patient, visit, 1, "same", "更新的另一条合成近况。", uuid4().hex, separate=True)
    with voice_browser_server(store.path, None) as address, browser.new_context(
        viewport={"width": 320, "height": 750}, has_touch=True,
    ) as phone:
        page = phone.new_page()
        writes = []
        page.on("request", lambda req: writes.append(req.url) if req.method == "POST" and "/api/visits/" in req.url else None)
        page.goto(address)
        page.get_by_label("访问码", exact=True).fill(nurse_key)
        page.get_by_role("button", name="进入工作区", exact=True).click()
        row = page.get_by_role("button", name="验收用随访", exact=False)
        expect(row).to_contain_text("1 条自报加重")
        row.click()
        expect(page.locator("#cadence-work-" + callback["id"])).to_be_focused()
        page.get_by_role("button", name="返回计划列表", exact=True).click()
        button = page.get_by_role("button", name="查看待核对近况", exact=True)
        button.click(timeout=4000)
        exact = page.locator("#checkin-" + report)
        expect(exact).to_be_focused()
        expect(exact.get_by_text(wording, exact=True)).to_be_in_viewport()
        expect(page.locator("#checkin-" + other)).not_to_be_focused()
        assert not writes
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert not any(item["reviewed_at"] for item in store.checkins(nurse, visit)["entries"])
    actual = next(task for task in scheduler.status(nurse, visit)["tasks"] if task["id"] == callback["id"])
    assert not actual["closed_at"] and not actual["callback_planned"]


@pytest.mark.parametrize("amended", [False, True], ids=["original", "amendment"])
@pytest.mark.parametrize("action", ["review", "refer"])
def test_nurse_knows_the_action_was_saved_when_the_report_list_cannot_be_read(case, browser, amended, action):
    store, visit, report, patient, _, _, nurse_code, _, _ = case
    if amended:
        store.amend_checkin(patient, visit, report, "", "same", "合成更正原话。", uuid4().hex)
    if action == "review":
        label = "核对这次更正" if amended else "标记已核对"
        confirmed = "已核对"
    else:
        label = "转交这次更正" if amended else "转交这条近况"
        confirmed = "已转交"
    path = "/checkins/" + ("amend/action" if amended else action)
    event = ("amendment_" + action if amended else
             "staff_reviewed_checkin" if action == "review" else "checkin_referred_to_doctor")
    with voice_browser_server(store.path, None) as address, browser.new_context(viewport={"width": 390, "height": 780}) as ctx:
        page = ctx.new_page()
        open_case(page, address, nurse_code)
        record = page.locator("#checkin-" + report)
        button = record.get_by_role("button", name=label, exact=True)
        expect(button).to_be_visible()
        writes = []
        page.evaluate("""() => {
          const realFetch = window.fetch;
          window.syntheticCheckinReads = [];
          window.syntheticBlockCheckins = true;
          window.fetch = (url, options) => {
            if (!url.endsWith('/checkins') || options?.method === 'POST') return realFetch(url, options);
            window.syntheticCheckinReads.push(options?.method || 'GET');
            if (!window.syntheticBlockCheckins) return realFetch(url, options);
            return Promise.resolve(new Response('{"error":"合成列表读取中断。"}',
              { status: 503, headers: { 'Content-Type': 'application/json' } }));
          };
        }""")
        page.on("request", lambda req: writes.append(req.method) if req.url.endswith(path) else None)
        with page.expect_response("**" + path) as receipt:
            button.click()
        assert receipt.value.ok
        display = record.locator("[data-nurse-checkin-receipt]")
        expect(display).to_contain_text(confirmed, timeout=3500)
        expect(display).to_contain_text("暂时无法读取")
        expect(button).to_have_count(0)
        assert page.evaluate("window.syntheticCheckinReads") == ["GET"]
        page.evaluate("() => { window.syntheticBlockCheckins = false; }")
        display.get_by_role("button", name="重新读取近况", exact=True).click()
        expect(record).to_be_focused()
        expect(display).to_have_count(0)
        assert page.evaluate("window.syntheticCheckinReads") == ["GET", "GET"]
        assert writes == ["POST"]
        with store.tx() as db:
            assert db.execute("SELECT count(*) FROM access_events WHERE visit_id=? AND action=?",
                              (visit, event)).fetchone()[0] == 1


@pytest.mark.parametrize("amended", [False, True], ids=["original", "amendment"])
def test_nurse_rechecks_the_same_report_when_a_prior_handoff_request_reaches_a_returned_assignment(case, browser, amended):
    store, visit, report, patient, terminal, nurse_id, nurse_code, successor, _ = case
    if amended:
        store.amend_checkin(patient, visit, report, "", "same", "合成更正原话。", uuid4().hex)
    path = "/checkins/" + ("amend/action" if amended else "refer")
    label = "转交这次更正" if amended else "转交这条近况"

    def transfer(account):
        basis = next(item["nurse_basis"] for item in store.terminal_status(terminal)["visits"] if item["id"] == visit)
        store.terminal_reassign(terminal, visit, "nurse", account, basis, uuid4().hex)

    with voice_browser_server(store.path, None) as address, browser.new_context(viewport={"width": 390, "height": 780}) as ctx:
        page = ctx.new_page()
        open_case(page, address, nurse_code)
        record = page.locator("#checkin-" + report)
        page.evaluate("""route => {
          const original = window.fetch;
          window.fetch = (url, options) => {
            if (!url.endsWith(route) || options?.method !== 'POST') return original(url, options);
            window.fetch = original;
            document.documentElement.dataset.actionHeld = 'true';
            return new Promise(resolve => {
              window.releaseOldNurseAction = () => resolve(original(url, options));
            });
          };
        }""", path)
        button = record.get_by_role("button", name=label, exact=True)
        button.click()
        expect(page.locator("html")).to_have_attribute("data-action-held", "true")
        transfer(successor)
        transfer(nurse_id)
        with page.expect_response("**" + path) as stale:
            page.evaluate("() => window.releaseOldNurseAction()")
        assert stale.value.status == 409
        ops = store.login(nurse_code)
        assert not store.checkins(ops, visit)["entries"][0]["doctor_pending"]
        expect(record.get_by_role("status")).to_contain_text("接手授权有变化")
        with page.expect_response("**" + path) as now:
            button.click()
        assert now.value.ok
        assert store.checkins(ops, visit)["entries"][0]["doctor_pending"]


@pytest.mark.parametrize("action", ["review", "refer"])
def test_same_nurse_can_reconcile_an_exact_prior_action_but_new_nurse_cannot_claim_it(case, action):
    store, visit, report, _, terminal, nurse_id, nurse_code, successor, successor_code = case
    first, incoming = map(store.login, (nurse_code, successor_code))
    operate = store.review_checkin if action == "review" else store.refer_checkin
    original_assignment = store.detail(first, visit)["reply_draft_scope"]
    operate(first, visit, report, assignment=original_assignment)

    def transfer(account):
        basis = next(item["nurse_basis"] for item in store.terminal_status(terminal)["visits"] if item["id"] == visit)
        store.terminal_reassign(terminal, visit, "nurse", account, basis, uuid4().hex)

    transfer(successor)
    new_assignment = store.detail(incoming, visit)["reply_draft_scope"]
    with pytest.raises(WorkflowError, match="已由另一位护士") as conflict:
        operate(incoming, visit, report, assignment=new_assignment)
    assert conflict.value.status == 409
    transfer(nurse_id)
    operate(first, visit, report, assignment=original_assignment)
    table = "followup_checkin_reviews" if action == "review" else "followup_checkin_referrals"
    with store.tx() as db:
        rows = db.execute("SELECT nurse_id FROM " + table + " WHERE checkin_id=?", (report,)).fetchall()
        assert [row["nurse_id"] for row in rows] == [nurse_id]
