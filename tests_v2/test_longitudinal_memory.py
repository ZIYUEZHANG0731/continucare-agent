from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import capture, voice_browser_server
from test_followup_cadence import cadence as cadence  # noqa: PLC0414
from test_handoff_review import stub_api
from test_patient_discharge import hospital_bundle

from continucare_v2.discharge import hospital_namespace, read_visit
from continucare_v2.handoff import HospitalReader
from continucare_v2.longitudinal_memory import LongitudinalMemory
from continucare_v2.previsit import Previsit
from continucare_v2.store import WorkflowError

NAMESPACE = "synthetic-hospital"


@pytest.fixture
def visits(cadence, monkeypatch):
    _, move, scheduler = cadence
    store = scheduler.store
    previsit = Previsit(store, None)

    def appointment(day, specialty, *, subject="TEST-A", namespace=NAMESPACE, text="", remember=True, paper=False,
                    hospital=None):
        at = move(day, 9)
        date = at.date().isoformat()
        monkeypatch.setattr("continucare_v2.previsit.utc_now", at.isoformat)
        doctor_id, doctor_key = store.issue_staff(f"合成医生 {day}", "doctor")
        nurse_id, nurse_key = store.issue_staff(f"合成护士 {day}", "nurse")
        doctor, nurse = store.login(doctor_key), store.login(nurse_key)
        fields = {"kind": "check-appointment", "label": "同名合成患者", "instruction": "合成安排",
                  "appointment": date, "provenance": "合成", "contact": "合成科室"}
        reference = uuid4().hex
        authority = None if paper else {"namespace": namespace, "subject": subject, "reference": reference,
                                       "fingerprint": reference, "slot": {"day": date, "time": "09:00", "place": "合成"}}
        if hospital:
            authority = read_visit(hospital, subject)
            namespace = authority["namespace"]
        if authority:
            for account in (doctor_id, nurse_id):
                store.set_hospital_scope(account, namespace, subject, fields["label"])
        visit = store.publish(doctor, fields, uuid4().hex, authority, nurse=nurse_id)["id"]
        invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
        patient = store.login(invite, role="patient")
        assignment = store.detail(doctor, visit)["reply_draft_scope"]
        started = previsit.command(doctor, visit, "start", uuid4().hex, 1, 0,
                                   {"confirmed": "1", "specialty": specialty, "assignment": assignment})
        round_id = started["round"]
        if text:
            previsit.command(patient, visit, "submit", uuid4().hex, 1, 1,
                             {"round": round_id, "reason": "合成患者原话", "changes": "合成变化", "daily": "合成日常",
                              "remember": "1" if remember else ""})
            previsit.command(doctor, visit, "sign", uuid4().hex, 1, 2,
                             {"round": round_id, "confirmed": "1", "source": "none", "note": "合成完整签署意见",
                              "carry": text if remember else "", "assignment": assignment})
        return {"visit": visit, "round": round_id, "patient": patient, "doctor": doctor, "nurse": nurse,
                "doctor_id": doctor_id, "nurse_id": nurse_id, "fields": fields, "authority": authority,
                "doctor_key": doctor_key, "invite": invite}

    return store, appointment, move


def read(memory, visit, role="patient", *, revision=1, namespace=NAMESPACE, include_candidates=True):
    return memory.read(visit[role], visit["visit"], revision, namespace=namespace, include_candidates=include_candidates)


def change(memory, visit, item, operation, *, request=None, role="patient", **overrides):
    return memory.change(visit[role], visit["visit"], **{
        "revision": 1, "round_id": visit["round"], "source_round": item["source_round"],
        "source_version": item["source_version"], "operation": operation, "basis": item["basis"],
        "request": request or uuid4().hex, "namespace": NAMESPACE, **overrides,
    })


def test_only_explicit_cross_specialty_shares_show_signed_carry_and_provenance(visits):
    store, appointment, _ = visits
    hip = appointment(0, "orthopedics", text="合成骨科携带事项")
    heart = appointment(1, "cardiology", text="合成心内携带事项")
    appointment(2, "respiratory", text="合成未选择记忆内容", remember=False)
    appointment(3, "respiratory")
    appointment(4, "endocrinology", text="合成同科事项")
    appointment(5, "orthopedics", subject="TEST-B", text="合成其他患者事项")
    appointment(6, "nephrology", namespace="other-hospital", text="合成其他医院事项")
    appointment(7, "orthopedics", text="合成纸面事项", paper=True)
    current = appointment(8, "endocrinology")
    memory = LongitudinalMemory(store)

    preview = read(memory, current)
    assert preview["round"] == current["round"] and preview["specialty"] == "endocrinology"
    assert preview["entries"] == []
    assert [(row["source_round"], row["specialty"], row["source_version"], row["source"])
            for row in preview["candidates"]] == [(heart["round"], "cardiology", 3, "合成医生 1"),
                                                   (hip["round"], "orthopedics", 3, "合成医生 0")]
    assert read(memory, current, "doctor")["candidates"] == read(memory, current, "doctor")["entries"] == []
    assert read(memory, current, include_candidates=False)["candidates"] == []

    for candidate in preview["candidates"]:
        change(memory, current, candidate, "share")
    shared = read(memory, current, "doctor")
    assert shared["candidates"] == []
    assert [(row["source_visit"], row["text"], row["appointment"]) for row in shared["entries"]] == [
        (heart["visit"], "合成心内携带事项", heart["fields"]["appointment"]),
        (hip["visit"], "合成骨科携带事项", hip["fields"]["appointment"]),
    ]
    assert all(row["at"].startswith(row["appointment"]) and row["basis"] for row in shared["entries"])
    assert read(memory, current, include_candidates=False)["entries"] == shared["entries"]
    for forbidden in ("合成患者原话", "合成完整签署意见", "其他患者", "其他医院", "纸面", "TEST-A"):
        assert forbidden not in str(shared)
    with pytest.raises(WorkflowError) as nurse_denied:
        read(memory, current, "nurse")
    assert nurse_denied.value.status == 403
    with pytest.raises(WorkflowError) as other_visit:
        memory.read(heart["doctor"], current["visit"], 1, namespace=NAMESPACE)
    assert other_visit.value.status == 404
    assert read(memory, current, namespace="other-hospital")["entries"] == []


def test_consent_writes_retry_safely_and_revoke_one_signature(visits):
    store, appointment, _ = visits
    appointment(0, "orthopedics", text="合成骨科事项")
    appointment(1, "cardiology", text="合成心内事项")
    target = appointment(2, "endocrinology")
    memory = LongitudinalMemory(store)
    newest, oldest = read(memory, target)["candidates"]
    with pytest.raises(WorkflowError) as denied:
        change(memory, target, newest, "share", role="doctor")
    assert denied.value.status == 403
    invalid_inputs: tuple[dict, ...] = ({"source_round": uuid4().hex}, {"source_version": 2}, {"round_id": uuid4().hex},
                                        {"basis": "a" * 64}, {"revision": 2})
    for invalid in invalid_inputs:
        with pytest.raises(WorkflowError) as stale:
            change(memory, target, newest, "share", **invalid)
        assert stale.value.status == 409

    request = uuid4().hex
    first = change(memory, target, newest, "share", request=request)
    assert change(memory, target, newest, "share", request=request) == first
    with pytest.raises(WorkflowError) as reused:
        change(memory, target, oldest, "share", request=request)
    assert reused.value.status == 409
    change(memory, target, oldest, "share")
    newest_shared = read(memory, target)["entries"][0]
    change(memory, target, newest_shared, "revoke")
    assert [row["source_round"] for row in read(memory, target, "doctor")["entries"]] == [oldest["source_round"]]
    with pytest.raises(WorkflowError) as replayed:
        change(memory, target, newest, "share")
    assert replayed.value.status == 409
    assert [row["source_round"] for row in read(memory, target)["candidates"]] == [newest["source_round"]]


def test_concurrent_shares_using_one_preview_record_a_single_consent(visits):
    store, appointment, _ = visits
    appointment(0, "orthopedics", text="合成骨科事项")
    target = appointment(1, "cardiology")
    memory = LongitudinalMemory(store)
    candidate, = read(memory, target)["candidates"]
    simultaneous = Barrier(2)

    def share():
        simultaneous.wait(timeout=5)
        try:
            return change(memory, target, candidate, "share")["saved"]
        except WorkflowError as stale:
            return stale.status

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.submit(share), pool.submit(share)
        assert {first.result(), second.result()} == {True, 409}
    assert len(read(memory, target, "doctor")["entries"]) == 1
    with store.tx() as db:
        assert db.execute("SELECT count(*) FROM longitudinal_memory_events").fetchone()[0] == 1


@pytest.mark.parametrize("updated", ["source_withdrawal", "target_revision", "target_invitation", "target_grant"])
def test_change_to_live_scope_invalidates_a_previous_share(visits, updated):
    store, appointment, move = visits
    prior = appointment(0, "orthopedics", text="合成骨科事项")
    target = appointment(1, "cardiology")
    memory = LongitudinalMemory(store)
    candidate, = read(memory, target)["candidates"]
    change(memory, target, candidate, "share")
    assert len(read(memory, target, "doctor")["entries"]) == 1
    if updated == "source_withdrawal":
        store.withdraw(prior["doctor"], prior["visit"], 1)
    elif updated == "target_revision":
        next_day = move(2, 8).date().isoformat()
        store.replace(target["doctor"], target["visit"], 1, False,
                      {**target["fields"], "appointment": next_day},
                      {**target["authority"], "slot": {**target["authority"]["slot"], "day": next_day}})
        assert read(memory, target, "doctor", revision=2)["entries"] == []
    elif updated == "target_invitation":
        store.release_invitation(target["nurse"], target["visit"], 1, uuid4().hex)
    else:
        store.set_hospital_scope(target["doctor_id"], NAMESPACE, "TEST-A", "")
        with pytest.raises(WorkflowError) as revoked:
            read(memory, target, "doctor")
        assert revoked.value.status == 404
        store.set_hospital_scope(target["doctor_id"], NAMESPACE, "TEST-A", target["fields"]["label"])
    assert read(memory, target, "doctor")["entries"] == []


@pytest.mark.parametrize("interruption", ["blur", "offline", "case_switch"])
def test_phone_doctor_refreshes_two_patient_shares_and_ignores_stale_response(visits, browser, interruption):
    store, appointment, move = visits
    signed_day = move(2, 9).date().isoformat()

    def hospital(*_):
        return 200, hospital_bundle(signed_day, "09:00", "合成复诊门诊")

    with stub_api(hospital) as upstream:
        namespace = hospital_namespace(upstream)
        appointment(0, "orthopedics", namespace=namespace, text="合成骨科确认原文")
        appointment(1, "cardiology", namespace=namespace, text="合成心内确认原文")
        reader = HospitalReader(upstream)
        target = appointment(2, "endocrinology", hospital=reader)
        other_patient = "合成另一位患者"
        if interruption == "case_switch":
            store.publish(target["doctor"], {**target["fields"], "label": other_patient}, uuid4().hex,
                          nurse=target["nurse_id"])
        with (voice_browser_server(store.path, None, hospital=reader) as address,
              browser.new_context(viewport={"width": 390, "height": 780}, has_touch=True) as clinician,
              browser.new_context(viewport={"width": 360, "height": 740}, has_touch=True) as patient):
            doctor = clinician.new_page()
            doctor.goto(address + "/preparation")
            doctor.get_by_label("访问码", exact=True).fill(target["doctor_key"])
            doctor.get_by_role("button", name="进入工作区", exact=True).tap()
            doctor.get_by_role("button", name=target["fields"]["label"]).tap()
            shared = doctor.locator("#doctor-shared-history")
            shared.locator("summary").tap()
            expect(shared.get_by_role("status")).to_have_text("本次接诊没有可查看的跨科分享记录。")

            phone = patient.new_page()
            phone.goto(address + "/preparation#invite=" + target["invite"])
            timeline = phone.locator("#patient-timeline")
            timeline.locator("summary").first.tap()
            timeline.get_by_role("button", name="跨科就诊记录").tap()
            for text in ("合成骨科确认原文", "合成心内确认原文"):
                timeline.locator("li").filter(has_text=text).get_by_role("button", name="带入本次就诊").tap()
                expect(timeline.get_by_text("已带入本次就诊，接诊医生可查看所选原文。", exact=True)).to_be_visible()

            doctor.bring_to_front()
            shared.get_by_role("button", name="刷新分享记录").tap()
            expect(shared.get_by_role("listitem")).to_have_count(2)
            expect(shared.get_by_role("listitem").first).to_contain_text("心内科")
            expect(shared.get_by_role("listitem").first).to_contain_text("合成医生 1")
            expect(shared.get_by_role("listitem").first).to_contain_text("合成心内确认原文")
            expect(shared.get_by_role("listitem").last).to_contain_text("合成骨科确认原文")
            assert doctor.evaluate("document.documentElement.scrollWidth <= innerWidth")
            shared.locator("summary").evaluate("node => node.scrollIntoView({ block: 'start' })")
            capture(doctor, "doctor-mobile-cross-specialty-shares", full_page=False)

            doctor.evaluate("""() => {
              const fetchNow = window.fetch;
              window.fetch = async (url, options) => {
                if (!url.includes('/timeline/memory?')) return fetchNow(url, options);
                window.fetch = fetchNow;
                const oldResponse = await fetchNow(url, options);
                await new Promise(resolve => {
                  window.releaseShareResponse = resolve;
                  document.documentElement.dataset.shareResponseHeld = 'true';
                });
                return oldResponse;
              };
            }""")
            shared.get_by_role("button", name="刷新分享记录").tap()
            expect(doctor.locator("html")).to_have_attribute("data-share-response-held", "true")
            if interruption == "offline":
                clinician.set_offline(True)
                expect(shared.get_by_role("status")).to_have_text("暂时无法读取分享记录，可以刷新重试。")
            elif interruption == "case_switch":
                shared.evaluate("node => { window.priorSharePanel = node; }")
                doctor.get_by_role("button", name="返回计划列表").tap()
                doctor.get_by_role("button", name=other_patient).tap()
                expect(doctor.get_by_role("heading", name=other_patient)).to_be_visible()
                expect(shared).to_have_count(0)
            else:
                doctor.evaluate("window.dispatchEvent(new Event('blur'))")
            expect(shared.locator("blockquote")).to_have_count(0)
            phone.bring_to_front()
            timeline.locator("li").filter(has_text="合成骨科确认原文").get_by_role("button", name="撤回带入").tap()
            expect(timeline.get_by_text("已撤回，本次就诊不再显示这条原文。", exact=True)).to_be_visible()
            doctor.bring_to_front()
            if interruption == "offline":
                clinician.set_offline(False)
                if not doctor.evaluate("document.hasFocus()"):
                    shared.get_by_role("button", name="刷新分享记录").tap()
            elif interruption == "case_switch":
                doctor.get_by_role("button", name="返回计划列表").tap()
                doctor.get_by_role("button", name=target["fields"]["label"]).tap()
                shared.locator("summary").tap()
            else:
                doctor.evaluate("window.dispatchEvent(new Event('focus'))")
            expect(shared.get_by_role("listitem")).to_have_count(1)
            expect(shared).to_contain_text("合成心内确认原文")
            doctor.evaluate("""async () => {
              window.releaseShareResponse();
              await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
            }""")
            expect(shared).not_to_contain_text("合成骨科确认原文")
            if interruption == "case_switch":
                assert doctor.evaluate("!window.priorSharePanel.isConnected && !window.priorSharePanel.querySelector('blockquote')")
            capture(doctor, "doctor-mobile-after-patient-revocation-" + interruption, full_page=False)


def test_foreground_doctor_rechecks_shared_records_after_patient_revokes(visits, browser):
    store, appointment, move = visits
    signed_day = move(2, 9).date().isoformat()

    def hospital(*_):
        return 200, hospital_bundle(signed_day, "09:00", "合成复诊门诊")

    with stub_api(hospital) as upstream:
        namespace = hospital_namespace(upstream)
        revoked_text = "合成骨科确认原文"
        remaining_text = "合成心内确认原文"
        appointment(0, "orthopedics", namespace=namespace, text=revoked_text)
        appointment(1, "cardiology", namespace=namespace, text=remaining_text)
        reader = HospitalReader(upstream)
        target = appointment(2, "endocrinology", hospital=reader)
        memory = LongitudinalMemory(store)
        for candidate in read(memory, target, namespace=namespace)["candidates"]:
            change(memory, target, candidate, "share", namespace=namespace)

        with (voice_browser_server(store.path, None, hospital=reader) as address,
              browser.new_context(viewport={"width": 390, "height": 780}) as clinician,
              browser.new_context(viewport={"width": 360, "height": 740}) as patient):
            phone = patient.new_page()
            phone.goto(address + "/preparation#invite=" + target["invite"])
            timeline = phone.locator("#patient-timeline")
            timeline.locator("summary").first.click()
            timeline.get_by_role("button", name="跨科就诊记录").click()
            revoke = timeline.locator("li").filter(has_text=revoked_text).get_by_role("button", name="撤回带入")
            expect(revoke).to_be_enabled()

            doctor = clinician.new_page()
            doctor.clock.install()
            doctor.goto(address + "/preparation")
            doctor.get_by_label("访问码", exact=True).fill(target["doctor_key"])
            doctor.get_by_role("button", name="进入工作区", exact=True).click()
            doctor.get_by_role("button", name=target["fields"]["label"]).click()
            shared = doctor.locator("#doctor-shared-history")
            memory_reads = []
            doctor.on("request", lambda request: memory_reads.append(request) if "/timeline/memory?" in request.url else None)
            shared.locator("summary").click()
            expect(shared.locator("blockquote")).to_have_text([remaining_text, revoked_text])
            shared.locator("summary").click()
            expect(shared.locator("blockquote")).to_have_count(0)
            read_count = len(memory_reads)
            doctor.clock.fast_forward(12_000)
            assert len(memory_reads) == read_count

            shared.locator("summary").click()
            expect(shared.locator("blockquote")).to_have_text([remaining_text, revoked_text])
            refresh = shared.get_by_role("button", name="刷新分享记录")
            refresh.focus()
            shared.locator("blockquote").first.evaluate("node => { window.firstSharedQuote = node; }")
            with doctor.expect_response("**/timeline/memory?revision=1") as recheck:
                doctor.clock.fast_forward(12_000)
            assert recheck.value.ok
            shared.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
            assert shared.locator("blockquote").first.evaluate("node => node === window.firstSharedQuote")
            expect(refresh).to_be_focused()
            shared.locator("summary").evaluate("node => node.scrollIntoView({ block: 'start' })")
            capture(doctor, "doctor-foreground-before-patient-revocation", full_page=False)

            doctor.evaluate("""() => {
              window.shareContextChanged = false;
              const changed = () => { window.shareContextChanged = true; };
              window.addEventListener('blur', changed);
              window.addEventListener('focus', changed);
              document.addEventListener('visibilitychange', changed);
            }""")

            # The patient is on another device. Activate their control without switching the doctor's window.
            revoke.evaluate("button => button.click()")
            expect(timeline.get_by_text("已撤回，本次就诊不再显示这条原文。", exact=True)).to_be_visible()
            doctor.clock.fast_forward(12_000)
            expect(shared.locator("blockquote")).to_have_text([remaining_text], timeout=1500)
            assert doctor.evaluate("!window.shareContextChanged && !document.hidden")
            capture(doctor, "doctor-foreground-after-patient-revocation", full_page=False)

            # Model a denied read while the case itself remains open.
            doctor.evaluate("""() => {
              const fetchNow = window.fetch;
              window.deniedShareReads = 0;
              window.fetch = async (url, options) => {
                if (!url.includes('/timeline/memory?')) return fetchNow(url, options);
                window.deniedShareReads++;
                return new Response(null, { status: 403 });
              };
            }""")
            doctor.clock.fast_forward(12_000)
            expect(shared.locator("blockquote")).to_have_count(0)
            expect(shared.get_by_role("status")).to_have_text("本次接诊或分享授权已有变化，请重新核对。")
            doctor.clock.fast_forward(30_000)
            assert doctor.evaluate("window.deniedShareReads") == 1
