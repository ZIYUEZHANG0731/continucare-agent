from uuid import uuid4

from playwright.sync_api import expect
from starlette.testclient import TestClient
from test_browser import browser as browser  # noqa: PLC0414 — shared browser fixture
from test_browser import capture, voice_browser_server
from test_pilot import ORIGIN, plan_data, sign_in

from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore

FIRST = "010-55550123"
SECOND = "010-55550789"
PRIVATE = "合成记录：只给患者看的原随访备注"
PHONE_A = FIRST.replace("-", "")
PHONE_B = SECOND.replace("-", "")


def _case(store):
    _, physician_key = store.issue_staff("合成负责医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成负责护士", "nurse")
    _, terminal_key = store.issue_staff("合成终端", "terminal")
    physician, nurse = map(store.login, (physician_key, nurse_key))
    fields = {**plan_data(), "label": "合成号码核对患者", "contact": FIRST + "，工作日上午。 " + PRIVATE}
    visit = store.publish(physician, fields, uuid4().hex, nurse=nurse_id)["id"]
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    return physician_key, nurse_key, terminal_key, visit, invite, fields


def test_phone_snapshot_is_patient_case_and_revision_scoped(tmp_path):
    database = tmp_path / "phone-authority.sqlite"
    store = PilotStore(database)
    doctor, nurse, terminal, visit, invite, fields = _case(store)
    second = _case(store)
    app = create_pilot_app(database, origin=ORIGIN)
    path = "/api/visits/" + visit + "/contact-phone"
    with (TestClient(app, base_url=ORIGIN) as patient, TestClient(app, base_url=ORIGIN) as other,
          TestClient(app, base_url=ORIGIN) as staff):
        sign_in(patient, invite)
        sign_in(other, second[4])
        valid = patient.get(path, params={"revision": "1"})
        assert valid.status_code == 200 and valid.json() == {"revision": 1, "telephone": PHONE_A}
        assert valid.headers["cache-control"] == "no-store"
        assert PRIVATE not in valid.text and visit not in valid.text
        assert other.get(path, params={"revision": "1"}).status_code == 404
        for key in (doctor, nurse, terminal):
            sign_in(staff, key)
            assert staff.get(path, params={"revision": "1"}).status_code == 403
        actor = store.login(doctor)
        store.replace(actor, visit, 1, False, {**fields, "contact": "从出院小结联系医院总机"})
        assert patient.get(path, params={"revision": "1"}).status_code == 409
        assert patient.get(path, params={"revision": "2"}).json() == {"revision": 2, "telephone": ""}
        store.replace(actor, visit, 2, False, {**fields, "contact": SECOND})
        assert patient.get(path, params={"revision": "3"}).json() == {"revision": 3, "telephone": PHONE_B}
        store.withdraw(actor, visit, 3)
        assert patient.get(path, params={"revision": "3"}).status_code == 409


def test_family_phone_preview_copies_only_current_number_and_keeps_input(tmp_path, browser):
    database = tmp_path / "family-handoff.sqlite"
    store = PilotStore(database)
    doctor_key, nurse_key, _, visit, invite, fields = _case(store)
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    patient = store.login(invite)
    with (
        voice_browser_server(database, None) as address,
        browser.new_context(viewport={"width": 320, "height": 780}, has_touch=True, locale="zh-CN") as phone,
    ):
        page = phone.new_page()
        page.add_init_script("""(() => {
          window.syntheticClipboard = [];
          window.denySyntheticClipboard = false;
          Object.defineProperty(navigator, "clipboard", { configurable: true, value: {
            write: async items => {
              if (window.denySyntheticClipboard) throw new DOMException("synthetic denial", "NotAllowedError");
              const text = await items[0].getType("text/plain");
              window.syntheticClipboard.push(await text.text());
            },
          } });
        })();""")
        page.goto(address + "/preparation#invite=" + invite)
        contact = page.locator("#followup-contact")
        panel = contact.locator("#family-contact-panel")
        trigger = contact.get_by_role("button", name="给家人看联系方式", exact=True)
        look = panel.locator("#family-contact-display")
        manual = panel.get_by_role("textbox", name="可转给家人的随访电话号码")
        copy = panel.get_by_role("button", name="复制电话号码", exact=True)
        report = page.get_by_label("想告诉护士的变化", exact=True)
        draft = "合成近况草稿，留在患者页面。"
        report.fill(draft)
        page.evaluate("""() => {
          const fetchNow = window.fetch;
          window.fetch = (url, options) => {
            if (!String(url).includes("/contact-phone?")) return fetchNow(url, options);
            window.fetch = fetchNow;
            return Promise.resolve(new Response("{}", {status: 503}));
          };
        }""")
        trigger.click()
        expect(panel.get_by_role("status")).to_contain_text("暂时无法读取电话号码")
        expect(copy).to_have_count(0)
        panel.get_by_role("button", name="重新核对电话号码", exact=True).click()
        expect(look).to_have_text(PHONE_A)
        expect(panel.get_by_role("heading", name="给家人看的随访电话")).to_be_focused()
        expect(panel).not_to_contain_text(PRIVATE)
        expect(panel).not_to_contain_text("工作日")
        panel.get_by_role("button", name="收起电话号码", exact=True).click()
        expect(trigger).to_be_focused()
        expect(look).to_have_count(0)
        assert page.evaluate("window.syntheticClipboard") == []
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")

        trigger.click()
        expect(look).to_have_text(PHONE_A)
        copy.click()
        expect(panel.get_by_role("status")).to_have_text("已复制电话号码。")
        assert page.evaluate("window.syntheticClipboard") == [PHONE_A]
        expect(report).to_have_value(draft)
        capture(page, "patient-shows-only-verified-contact", full_page=False)
        dimensions = page.evaluate("""() => {
          document.documentElement.style.fontSize = "200%";
          const phone = document.getElementById("family-contact-display");
          return [document.documentElement.scrollWidth === innerWidth, phone.scrollWidth <= phone.clientWidth];
        }""")
        assert dimensions == [True, True]
        page.evaluate("document.documentElement.style.fontSize = ''")

        store.replace(doctor, visit, 1, False, {**fields, "contact": SECOND + "，" + PRIVATE})
        copy.click()
        expect(look).to_have_count(0)
        expect(contact.get_by_role("button", name="查看最新随访电话")).to_be_focused()
        assert page.evaluate("window.syntheticClipboard") == [PHONE_A]
        contact.get_by_role("button", name="查看最新随访电话").click()
        expect(trigger).to_be_visible()
        trigger.click()
        expect(look).to_have_text(PHONE_B)
        page.evaluate("window.denySyntheticClipboard = true")
        copy.click()
        expect(manual).to_be_focused()
        expect(panel.get_by_role("status")).to_contain_text("手动复制")
        assert manual.evaluate("field => field.selectionStart === 0 && field.selectionEnd === field.value.length")
        assert page.evaluate("window.syntheticClipboard") == [PHONE_A]
        expect(report).to_have_value(draft)
        store.replace(doctor, visit, 2, False, {**fields, "contact": "从出院小结联系医院总机"})
        page.get_by_role("button", name="更新计划", exact=True).click()
        expect(trigger).to_have_count(0)
        expect(contact).to_contain_text("医院官方总机")
        assert store.checkins(patient, visit)["entries"] == []
        assert store.detail(nurse, visit)["task"]["events"] == []
