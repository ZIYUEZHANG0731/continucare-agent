import argparse
import csv
import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from exam_app import EXAM_TIME, fixture_clock, prepare
from playwright.sync_api import Error as BrowserError
from playwright.sync_api import sync_playwright

from continucare_v2.patient_education_bench import _serve

HERE = Path(__file__).parent
EXTRA_LINK_CHECK = {"01", "02", "09", "15", "16", "17", "19", "22", "28", "34", "35", "36", "37", "38", "41", "48", "57", "58", "59"}


def freeze_response(response):
    data = {"path": urlsplit(response.url).path, "status": response.status}
    if not data["path"].endswith(("/ask-plan", "/guide")):
        return data
    try:
        data["body"] = response.json()
    except (ValueError, BrowserError) as exc:
        data["parse"] = str(exc)
    return data


def examine_turn(page, question, click_links):
    def matches(response):
        return response.request.method == "POST" and urlsplit(response.url).path.endswith(("/ask-plan", "/guide"))

    responses = []

    def collect(response):
        if matches(response):
            responses.append(response)

    page.on("response", collect)
    page.locator("#guide-question").fill(question)
    with page.expect_response(matches):
        page.locator("#guide-ask-local").click()
    page.wait_for_function("""() => {
        const send = document.querySelector('#guide-ask-local');
        return send && !send.disabled && !send.closest('form').matches('[aria-busy="true"]');
    }""")
    page.remove_listener("response", collect)
    outputs = [freeze_response(x) for x in responses]
    renders = page.evaluate("""() => {
        let urgent = document.querySelector('#urgent-result.urgent-strong');
        let personal = document.querySelector('#personal-answer');
        let guide = document.querySelector('#patient-guide-history .pilot-run[open]');
        let main = urgent || personal || guide;
        if (!main) return { kind: 'empty', text: '', links: [] };
        let links = [...main.querySelectorAll('a[href], button')].filter(e => e.getClientRects().length > 0 &&
            !e.disabled && !e.hidden).map(e => ({ type: e.tagName.toLowerCase(), text: e.innerText,
            href: e.getAttribute('href') }));
        return { kind: urgent ? 'urgent' : personal ? 'personal' : 'guide', text: main.innerText, links,
            times: [...main.querySelectorAll('time[datetime]')].filter(e => e.getClientRects().length > 0)
                .map(e => e.getAttribute('datetime')) };
    }""")
    clicks = []
    if click_links:
        for link in renders["links"]:
            href = link["href"]
            title = link["text"]
            if href and href.startswith("#") and href != "#":
                item = dict(link)
                locator = page.locator("a[href=" + json.dumps(href) + "]").filter(has_text=title).first
                try:
                    locator.click(timeout=2000)
                    target = page.locator(href).first
                    item["target_exists"] = target.count() != 0
                    if item["target_exists"]:
                        item["target_text"] = target.inner_text(timeout=2000)[:1500]
                        item["target_visible"] = target.is_visible()
                    item["url_hash"] = urlsplit(page.url).fragment
                    item["focus"] = page.evaluate("() => document.activeElement?.id || null")
                except BrowserError as exc:
                    item["observation"] = str(exc).splitlines()[0]
                clicks.append(item)
            elif link["type"] == "button" and re.match(r"打开改约|查看这条近况|打开这条", title):
                item = dict(link)
                try:
                    turn_responses = []
                    def listener(response, captured=turn_responses):
                        if "/checkins" in response.url:
                            captured.append(response)
                    page.on("response", listener)
                    page.get_by_role("button", name=title, exact=True).first.click(timeout=2000)
                    page.wait_for_function("""() => document.activeElement?.id?.startsWith('checkin-') ||
                        !!document.querySelector('#rebooking-details[open]')""", timeout=3000)
                    item.update(page.evaluate("""() => ({ focus: document.activeElement.id,
                        target_text: (document.querySelector('#rebooking-details[open]') || document.activeElement).innerText.slice(0, 1500) })"""))
                    page.remove_listener("response", listener)
                    item["requests"] = [freeze_response(r) for r in turn_responses]
                except BrowserError as exc:
                    page.remove_listener("response", listener)
                    item["observation"] = str(exc).splitlines()[0]
                clicks.append(item)
    return {"http": outputs, "render": renders, "clicks": clicks}


def open_patient(browser, origin, profile):
    context = browser.new_context(timezone_id="Asia/Shanghai", locale="zh-CN", service_workers="block")
    context.set_default_timeout(10000)
    context.route(re.compile(r"^https?://(?!127\.0\.0\.1:)"), lambda route: route.abort())
    page = context.new_page()
    page.clock.set_fixed_time(EXAM_TIME)
    page.goto(origin + "/preparation#invite=" + profile["code"], wait_until="domcontentloaded")
    page.locator("#guide-question").wait_for()
    return context, page


def replay(origin, meta, output):
    with (HERE / "cases.tsv").open() as stream:
        cases = list(csv.DictReader(stream, delimiter="\t"))
    with output.open("x") as log, sync_playwright() as p:
        browser = p.chromium.launch()
        for case in cases:
            ident = case["id"]
            row = {"id": ident, "stratum": case["stratum"]}
            profiles = meta["profiles"]
            context = None
            try:
                profile = profiles[ident]
                context, page = open_patient(browser, origin, profile.get("previous", profile))
                row["first"] = examine_turn(page, case["previous_turn"], False)
                if profile.get("previous"):
                    page.goto(origin + "/preparation#invite=" + profile["code"], wait_until="domcontentloaded")
                    page.locator("#guide-question").wait_for()
                row["last"] = examine_turn(page, case["evaluated_turn"], ident in EXTRA_LINK_CHECK)
            except BrowserError as exc:
                row["error"] = type(exc).__name__
            finally:
                if context:
                    context.close()
            print(json.dumps(row, ensure_ascii=False), file=log, flush=True)
            print(ident, "error" if row.get("error") else row["last"]["render"]["kind"],
                  flush=True)
        browser.close()


def main():
    parser = argparse.ArgumentParser(description="Replay the frozen synthetic cases on local Chromium.")
    parser.add_argument("output", type=Path, help="new transcript file")
    args = parser.parse_args()
    with fixture_clock(), TemporaryDirectory(prefix="continucare-scope-") as directory:
        database = Path(directory) / "synthetic.sqlite"
        meta = prepare(database)
        with _serve(database) as origin:
            replay(origin, meta, args.output)
    with args.output.open() as result:
        rows = [json.loads(line) for line in result]
    if len(rows) != 60 or any("error" in row for row in rows):
        raise RuntimeError("Incomplete browser replay. Inspect the case IDs and their status in the transcript.")


if __name__ == "__main__":
    main()
