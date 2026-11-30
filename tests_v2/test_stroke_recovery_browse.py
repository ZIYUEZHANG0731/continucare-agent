from datetime import timedelta
from uuid import uuid4

from playwright.sync_api import expect
from starlette.testclient import TestClient
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server
from test_first_invitation import bedside_case as bedside_case  # noqa: PLC0414
from test_patient_discharge import ORIGIN, send

from continucare_v2.knowledge import RELEASE
from continucare_v2.pilot import create_pilot_app


def test_recovery_read_uses_the_published_card_without_a_patient_guide_write(bedside_case, monkeypatch):
    case = bedside_case
    store, visit = case["store"], case["visit"]
    nurse = store.login(case["nurse"])
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    app = create_pilot_app(store.path, origin=ORIGIN, hospital=case["reader"])
    case["hospital"]["status"] = 503
    base = "/api/visits/" + visit
    path = base + "/education/stroke-rehab-log"
    released = RELEASE.get("stroke-rehab-log")
    monkeypatch.setattr("continucare_v2.pilot.local_day", lambda: released.checked_on)
    with TestClient(app, base_url=ORIGIN) as patient, TestClient(app, base_url=ORIGIN) as staff:
        assert send(patient, "/api/invite", {"code": invite}).is_success
        assert send(staff, "/api/login", {"code": case["nurse"]}).is_success
        before = patient.get(base + "/guide?revision=1").json()["entries"]
        assert staff.get(path + "?revision=1").status_code == 403
        assert patient.get(path + "?revision=2").status_code == 409
        result = patient.get(path + "?revision=1")
        assert result.is_success
        card = result.json()
        assert (card["reference"], card["summary"], card["url"]) == (released.id, released.summary, released.url)
        assert card["section"] == released.section and card["review_by"] == released.review_by.isoformat()
        assert patient.get(base + "/guide?revision=1").json()["entries"] == before
        monkeypatch.setattr("continucare_v2.pilot.local_day", lambda: released.review_by + timedelta(days=1))
        assert patient.get(path + "?revision=1").status_code == 409


def test_mobile_can_open_recovery_records_separately_from_the_urgent_symptom_workflow(browser, bedside_case, monkeypatch):
    case = bedside_case
    store, visit = case["store"], case["visit"]
    nurse = store.login(case["nurse"])
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    released = RELEASE.get("stroke-rehab-log")
    monkeypatch.setattr("continucare_v2.pilot.local_day", lambda: released.checked_on)
    case["hospital"]["status"] = 503
    with (
        voice_browser_server(store.path, None, hospital=case["reader"]) as origin,
        browser.new_context(viewport={"width": 320, "height": 800}, has_touch=True) as device,
    ):
        page = device.new_page()
        page.goto(origin + "/preparation#invite=" + invite)
        trial = []
        page.on("request", lambda event: trial.append(event.url) if event.method == "POST" else None)
        editor = page.get_by_label("我想问", exact=True)
        draft = "合成问题，还在输入。"
        editor.fill(draft)
        label = "查看中风（脑卒中）出院后康复记录"
        page.get_by_text(label, exact=True).click(timeout=2_500)
        card = page.locator("#stroke-rehabilitation-source")
        expect(card).to_contain_text("已确诊脑卒中")
        expect(card).to_contain_text("遇到的困难")
        expect(card.locator("a")).to_have_attribute("href", released.url)
        expect(editor).to_have_value(draft)
        assert not any(url.endswith(("/guide", "/ask-plan", "/checkins")) for url in trial)
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")

        editor.fill("去年中风出院后在康复，今天一侧手抬不起来，说话含糊。")
        page.get_by_role("button", name="提问", exact=True).click()
        warning = page.locator("#urgent-result")
        expect(warning).to_be_focused()
        expect(warning.get_by_role("link", name="拨打 120", exact=True)).to_be_visible()
        expect(card.locator("a")).to_have_count(0)
        page.get_by_text(label, exact=True).click()
        expect(card.locator("a")).to_have_attribute("href", released.url)
        expect(warning).to_be_visible()
        assert not store.checkins(nurse, visit)["entries"]
