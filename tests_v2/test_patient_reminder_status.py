import json
from datetime import datetime

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414 — supported browser engines
from test_browser import voice_browser_server
from test_device_reminders import FakePush, subscription
from test_followup_cadence import cadence as cadence  # noqa: PLC0414 — shared scenario clock
from test_patient_entry import team_case

from continucare_v2.pilot_push import DeviceReminders
from continucare_v2.store import WorkflowError


@pytest.mark.parametrize("scenario", ["permission-revoked", "provider-gone", "check-interrupted", "subscription-rotated"])
def test_patient_can_verify_current_reminder_settings_without_sending_a_notification(browser, cadence, monkeypatch, scenario):
    fields, move, scheduler = cadence
    store = scheduler.store
    now = move(0, 8)
    visit, _, invite, _, _, _ = team_case(store, now.date(), scheduler, fields)
    sender = FakePush()
    unavailable = False
    get_settings = DeviceReminders.settings

    def settings(self, token, identifier, device_id=""):
        if identifier == visit and unavailable:
            raise WorkflowError(503, "合成设备状态读取中断")
        return get_settings(self, token, identifier, device_id)

    monkeypatch.setattr(DeviceReminders, "settings", settings)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    monkeypatch.setattr("continucare_v2.pilot_push.datetime", Clock)
    with (
        voice_browser_server(store.path, None, push_transport=sender) as address,
        browser.new_context(viewport={"width": 320, "height": 760}, has_touch=True) as context,
    ):
        context.add_init_script("""(() => {
          const raw = SUBSCRIPTION;
          let receipt;
          function useEndpoint(endpoint) {
            return receipt = {toJSON: () => ({endpoint, keys: {p256dh: raw.p256dh, auth: raw.auth}})};
          }
          window.rotateForTest = () => useEndpoint(raw.endpoint + "-new");
          window.permissionForTest = "granted";
          window.subscribeCount = 0;
          const manager = {
            getSubscription: async () => receipt,
            subscribe: async () => {
              window.subscribeCount += 1;
              return useEndpoint(raw.endpoint);
            },
          };
          Object.defineProperty(window, "Notification", {
            configurable: true, value: {get permission() { return window.permissionForTest; }},
          });
          Object.defineProperty(ServiceWorkerRegistration.prototype, "pushManager", {get: () => manager});
        })();""".replace("SUBSCRIPTION", json.dumps(subscription())))
        page = context.new_page()
        page.goto(address + "/preparation#invite=" + invite)
        card = page.get_by_role("region", name="设备提醒")
        card.get_by_role("button", name="开启这台设备的提醒", exact=True).click()
        condition = card.get_by_role("status")
        expect(condition).to_have_text("这台设备已开启")

        if scenario == "permission-revoked":
            page.evaluate("window.permissionForTest = 'denied'")
            expected = "本机通知已关闭"
        elif scenario == "provider-gone":
            sender.response = 410
            now = move(0, 9)
            DeviceReminders(store, sender, address).dispatch(now)
            assert len(sender.sends) == 1
            expected = "未开启"
        elif scenario == "subscription-rotated":
            page.evaluate("window.rotateForTest()")
            expected = "需重新开启这台设备"
        else:
            unavailable = True
            expected = "提醒状态暂时无法核对"
        previous_sends = len(sender.sends)
        verify = card.get_by_role("button", name="核对提醒设置", exact=True)
        expect(verify).to_be_enabled()
        verify.click()
        expect(condition).to_have_text(expected)
        expect(verify).to_be_focused()
        assert page.evaluate("window.subscribeCount") == 1
        assert len(sender.sends) == previous_sends
        with store.tx() as db:
            assert db.execute("SELECT count(*) FROM followup_push_devices WHERE visit_id=?", (visit,)).fetchone()[0] == (
                0 if scenario == "provider-gone" else 1
            )
        if scenario == "check-interrupted":
            unavailable = False
            verify.click()
            expect(condition).to_have_text("这台设备已开启")
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
