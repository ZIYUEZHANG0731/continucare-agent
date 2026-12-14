from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414 — shared browser fixture
from test_browser import voice_browser_server
from test_callback_case_entry import staff
from test_previsit_transfer_policy import SOURCES, TARGET, record, teach

from continucare_v2.pilot_store import PilotStore
from continucare_v2.previsit_transfer import TransferReview


def test_terminal_reviews_each_specialty_and_recovers_the_same_decision(tmp_path, browser):
    store = PilotStore(tmp_path / "synthetic.sqlite")
    _, key = store.issue_staff("合成诊前审批终端", "terminal")
    review = TransferReview(store)
    with voice_browser_server(store.path, None) as origin, browser.new_context() as context:
        desk = context.new_page()
        requests = []

        def record_request(request):
            if request.url.endswith("/previsit-transfer"):
                requests.append(request)

        desk.on("request", record_request)
        staff(desk, origin, key)
        panel = desk.locator("#terminal-previsit-transfer")
        expect(panel).to_be_visible(timeout=2000)
        assert not requests
        panel.locator("summary").first.click()
        specialty = panel.get_by_label("审核专科")
        specialty.select_option(TARGET)
        expect(panel.get_by_text("证据不足", exact=True)).to_be_visible()
        expect(panel).to_contain_text("签署诊前记录")
        enable = panel.get_by_role("button", name="启用肾内科补问提示")
        expect(enable).to_have_count(0)

        for source in SOURCES:
            teach(review, source)
        refresh = panel.get_by_role("button", name="重新读取审核状态")
        refresh.click()
        expect(panel.get_by_text("待审核", exact=True)).to_be_visible()
        expect(panel).to_contain_text("称重时的情况")
        expect(panel).to_contain_text("一次体重记录和原有单位")
        expect(panel).to_contain_text("骨科 · 建议补问 1 次 · 已填齐 1 次 · 对照无需补问 1 次")
        expect(panel).to_contain_text("呼吸科 · 建议补问 1 次 · 已填齐 1 次 · 对照无需补问 1 次")
        expect(panel).not_to_contain_text("合成内容")

        record(review, SOURCES[0], ["context"], "value")
        with desk.expect_response(lambda response: response.url.endswith("/previsit-transfer")
                                  and response.request.method == "POST") as stale:
            enable.click()
        assert stale.value.status == 409
        expect(panel.get_by_role("status")).to_contain_text("重新核对")
        expect(panel).to_contain_text("呼吸科 · 建议补问 2 次")

        desk.evaluate("""() => {
          const original = window.fetch;
          window.fetch = async (path, options) => {
            const response = await original(path, options);
            if (path === '/api/terminal/previsit-transfer' && options?.method === 'POST' && response.ok) {
              window.fetch = original;
              window.lostTransferRevision = (await response.json()).revision;
              throw new TypeError('Synthetic lost response');
            }
            return response;
          };
        }""")
        enable.click()
        expect(panel.get_by_role("status")).to_contain_text("尚未收到回执")
        assert desk.evaluate("window.lostTransferRevision") == 1
        panel.get_by_role("button", name="核对上次操作").click()
        expect(panel.get_by_text("已启用", exact=True)).to_be_visible()
        writes = [request.post_data_json for request in requests if request.method == "POST"]
        assert writes[1] == writes[2]
        assert writes[0]["attempt"] != writes[1]["attempt"]

        specialty.select_option("cardiology")
        expect(panel.get_by_text("待审核", exact=True)).to_be_visible()
        expect(panel.get_by_role("button", name="暂停肾内科补问提示")).to_have_count(0)
        specialty.select_option(TARGET)
        panel.get_by_role("button", name="暂停肾内科补问提示").click()
        expect(panel.get_by_text("已暂停", exact=True)).to_be_visible()
        history = panel.get_by_text("最近审核记录", exact=True)
        history.click()
        expect(panel.get_by_text("合成诊前审批终端", exact=False)).to_have_count(2)
        first = panel.get_by_text("第 1 次 · 启用", exact=False)
        expect(panel.get_by_text("第 2 次 · 暂停", exact=False)).to_be_visible()

        record(review, TARGET, ["context", "when"])
        refresh.click()
        expect(panel.get_by_text("需重新审核", exact=True)).to_be_visible()
        expect(panel).to_contain_text("现有依据与上次审核不同")
        expect(enable).to_have_count(0)
        history.click()
        first.click()
        expect(panel.get_by_text("呼吸科 · 建议补问 2 次", exact=False).filter(visible=True)).to_be_visible()


def test_terminal_can_see_why_a_revised_prompt_skips_a_completed_combination(tmp_path, browser):
    store = PilotStore(tmp_path / "clinic.sqlite")
    _, key = store.issue_staff("合成审批终端", "terminal")
    review = TransferReview(store)
    for source in SOURCES:
        teach(review, source)
        record(review, source, ["context", "when"])
    with voice_browser_server(store.path, None) as origin, browser.new_context() as context:
        desk = context.new_page()
        staff(desk, origin, key)
        panel = desk.locator("#terminal-previsit-transfer")
        panel.locator("summary").first.click()
        panel.get_by_label("审核专科").select_option(TARGET)
        expect(panel.get_by_text("待审核", exact=True)).to_be_visible()
        expect(panel).to_contain_text("已填写「这次称重的时间」时不再补问")
        expect(panel.get_by_text("无需再问 1 次", exact=False)).to_have_count(2)
        panel.get_by_role("button", name="启用肾内科补问提示").click()
        expect(panel.get_by_text("已启用", exact=True)).to_be_visible()
        panel.get_by_text("最近审核记录", exact=True).click()
        panel.get_by_text("第 1 次 · 启用", exact=False).click()
        expect(panel.get_by_text("无需再问 1 次", exact=False).filter(visible=True)).to_have_count(4)


def test_terminal_reviews_two_required_signals_and_their_contrasts(tmp_path, browser):
    store = PilotStore(tmp_path / "pair.sqlite")
    _, key = store.issue_staff("合成审核终端", "terminal")
    review = TransferReview(store)
    for source in SOURCES:
        record(review, source, ["value", "when"], "context")
        record(review, source, ["value", "when", "context"])
        record(review, source, ["value"])
        record(review, source, ["when"])
    with voice_browser_server(store.path, None) as origin, browser.new_context() as context:
        desk = context.new_page()
        staff(desk, origin, key)
        panel = desk.locator("#terminal-previsit-transfer")
        panel.locator("summary").first.click()
        panel.get_by_label("审核专科").select_option(TARGET)
        expect(panel).to_contain_text("同时填写")
        expect(panel).to_contain_text("只填「一次体重记录和原有单位」无需补问 1 次")
        expect(panel).to_contain_text("只填「这次称重的时间」无需补问 1 次")
        expect(panel).not_to_contain_text("合成内容")
        panel.get_by_role("button", name="启用肾内科补问提示").click()
        expect(panel.get_by_text("已启用", exact=True)).to_be_visible()
        panel.get_by_text("最近审核记录", exact=True).click()
        panel.get_by_text("第 1 次 · 启用", exact=False).click()
        expect(panel.get_by_text("同时填写", exact=False).filter(visible=True)).to_have_count(2)
