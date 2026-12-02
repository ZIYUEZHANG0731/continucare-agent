"""Replay shift-window opens, confirmed/interrupted transfers, and missing cases."""

import argparse
import json
import shutil
import sqlite3
import sys
from datetime import timedelta
from math import ceil
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from urllib.parse import urlsplit
from uuid import UUID

from desk_search import HOSPITAL, seed, server
from playwright.sync_api import expect, sync_playwright

from continucare_v2.discharge import hospital_namespace
from continucare_v2.pilot_cadence import FollowupCadence
from continucare_v2.pilot_store import PilotStore, local_day

SCENES = ("confirmed", "interrupted", "empty")
CASES = 3500


def describe(values):
    ordered = sorted(values)
    return {"p50": round(median(ordered), 2),
            "p95_nearest_rank": round(ordered[ceil(len(ordered) * 0.95) - 1], 2)}


def verify_transfer(database, command, actor, previous_owner):
    with sqlite3.connect(database) as db:
        saved = db.execute(
            """SELECT visit_id,role,actor_id,previous_owner,new_owner,basis
               FROM followup_staff_transfers WHERE request_id=?""",
            (UUID(command["request_id"]).hex,),
        ).fetchall()
        current = db.execute("SELECT nurse_id FROM visit_staffing WHERE visit_id=?", (command["visit"],)).fetchone()
    assert saved == [(command["visit"], "nurse", actor, previous_owner, command["nurse"], command["basis"])]
    assert current == (command["nurse"],)


def clock(index, offset):
    hour, minute = divmod(16 * 60 + 4 * index + offset, 60)
    return f"{hour:02}:{minute:02}"


def setup(database, repeats):
    staff, _ = seed(database)
    store = PilotStore(database)
    status = store.terminal_status(store.login(staff["terminal"][1]), hospital_namespace(HOSPITAL))
    assert len(status["visits"]) == CASES
    doctor = store.login(staff["doctor"][1])
    rows = [row for row in status["visits"][20:] if staff["relief"][0] in row["eligible_owner_ids"]
            and not row["invitation_at"] and row["nurse_id"] == staff["nurse"][0]]
    scheduler = FollowupCadence(store)
    tomorrow = (local_day() + timedelta(days=1)).isoformat()
    fixtures = {}
    for block_trial in range(repeats * len(SCENES)):
        pair = [row["id"] for row in rows[block_trial * 2:block_trial * 2 + 2]]
        assert len(pair) == 2
        for index, visit in enumerate(pair, 1):
            scheduler.sign(doctor, visit, {
                "revision": "1", "schedule": "0", "enabled": "1", "starts": tomorrow, "ends": tomorrow,
                "prompt": "09:00", "reminder": "12:00", "cutoff": clock(block_trial, index), "threshold": "2", "repeat": "daily",
            })
        fixtures[(SCENES[block_trial % len(SCENES)], block_trial // len(SCENES))] = (
            tomorrow + "T" + clock(block_trial, 0), tomorrow + "T" + clock(block_trial, 3), pair,
        )
    return staff, fixtures


def workflow(browser, database, origin, staff, scene, fixture):
    start, end, (first, second) = fixture
    requests, responses, errors = [], [], []
    with browser.new_context(viewport={"width": 1200, "height": 825}) as context:
        page = context.new_page()
        page.set_default_timeout(12000)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(origin + "/preparation")
        page.get_by_label("访问码", exact=True).fill(staff["terminal"][1])
        page.get_by_role("button", name="进入工作区", exact=True).click()
        queue = page.get_by_role("region", name="随访运营")
        queue.get_by_role("heading", name="随访交接", exact=True).wait_for()

        def record_request(request):
            path = urlsplit(request.url).path
            if path.startswith("/api/"):
                requests.append({"method": request.method, "path": path,
                                 "bytes": len(request.post_data_buffer or b"")})

        def record_response(response):
            path = urlsplit(response.url).path
            if path.startswith("/api/"):
                responses.append({"method": response.request.method, "path": path, "status": response.status,
                                  "bytes": int(response.headers.get("content-length", "0"))})

        page.on("request", record_request)
        page.on("response", record_response)
        results = page.get_by_role("region", name="交班时段事项")
        first_window = results.locator("#terminal-window-case-" + first)
        next_window = results.locator("#terminal-window-case-" + second)
        first_owner = queue.locator("#staffing-" + first)
        second_owner = queue.locator("#staffing-" + second)
        command = None
        began = perf_counter()
        page.get_by_text("按时间看签到与回拨", exact=True).click()
        page.get_by_label("开始时间", exact=True).fill(start)
        page.get_by_label("结束时间", exact=True).fill(end)
        with page.expect_response("**/api/terminal/shift-window?*") as listed:
            page.get_by_role("button", name="查看交班事项", exact=True).click()
        assert [case["id"] for case in listed.value.json()["cases"]] == [first, second]
        first_window.wait_for()
        if scene == "empty":
            store = PilotStore(database)
            store.withdraw(store.login(staff["doctor"][1]), first, 1)
            assert first not in {row["id"] for row in store.terminal_status(
                store.login(staff["terminal"][1]), hospital_namespace(HOSPITAL))["visits"]}
        stage = perf_counter()
        first_window.click()
        if scene == "empty":
            expect(queue.get_by_role("heading", name="查找结果 · 0 例", exact=True)).to_be_visible()
            expect(first_owner).to_have_count(0)
            expect(queue.get_by_text("当前没有匹配的随访编号。", exact=True)).to_be_visible()
        else:
            expect(first_owner).to_be_focused()
        opened_ms = (perf_counter() - stage) * 1000
        if scene != "empty":
            row = queue.get_by_role("listitem").filter(has=page.locator("#staffing-" + first))
            row.get_by_text("交接给另一位护士", exact=True).click()
            row.get_by_label("接手护士", exact=True).select_option(staff["relief"][0])
            if scene == "interrupted":
                page.evaluate("""() => {
                  const online = window.fetch;
                  window.fetch = async (url, options) => {
                    if (url !== "/api/terminal/reassign") return online(url, options);
                    window.fetch = online;
                    const received = await online(url, options);
                    await received.text();
                    throw new TypeError("交接保存响应在到达界面前中断");
                  };
                }""")
            with page.expect_response("**/api/terminal/reassign") as saved:
                row.get_by_role("button", name="确认交接", exact=True).click()
            assert saved.value.ok and saved.value.json() == {"saved": True}
            command = saved.value.request.post_data_json
            assert command["visit"] == first and command["nurse"] == staff["relief"][0]
            if scene == "interrupted":
                expect(row.locator("#review-nurse-" + first)).to_be_focused()
                with page.expect_response("**/api/terminal/reassign-receipt?*") as receipt:
                    row.get_by_role("button", name="核对本次交接", exact=True).click()
                assert receipt.value.ok and receipt.value.json()["saved"]
                verification = queue.locator("#verified-terminal-handoff")
                expect(verification).to_be_focused()
                expect(verification).to_contain_text("当前负责护士是 合成relief")
            else:
                expect(first_owner).to_be_focused()
                expect(first_owner).to_contain_text("合成relief")
        stage = perf_counter()
        with page.expect_response("**/api/terminal/shift-window?*") as returned:
            page.get_by_role("button", name="返回交班事项", exact=True).click()
        assert returned.value.url == listed.value.url
        expect(next_window).to_be_focused()
        expect(page.get_by_label("开始时间", exact=True)).to_have_value(start)
        expect(page.get_by_label("结束时间", exact=True)).to_have_value(end)
        if scene != "empty":
            expect(first_window.locator("..")).to_contain_text("当前负责护士 合成relief")
        expect(queue.get_by_role("navigation", name="随访分页")).to_contain_text("第 1/")
        returned_ms = (perf_counter() - stage) * 1000
        next_window.click()
        expect(second_owner).to_be_focused()
        parent = queue.get_by_role("listitem").filter(has=page.locator("#staffing-" + second))
        parent.get_by_text("交接给另一位护士", exact=True).click()
        expect(parent.get_by_label("接手护士", exact=True)).to_be_visible()
        elapsed_ms = (perf_counter() - began) * 1000
        assert not errors, errors
        assert len(requests) == len(responses)
        assert all(response["status"] in (200, 204, 304) for response in responses)
        if command is not None:
            verify_transfer(database, command, staff["terminal"][0], staff["nurse"][0])
        return {"scene": scene, "outcome": "verified_next_case", "elapsed_ms": round(elapsed_ms, 2),
                "first_open_ms": round(opened_ms, 2), "return_ms": round(returned_ms, 2),
                "requests": requests, "responses": responses}


def compare(args):
    variants = [("baseline", args.baseline.resolve()), ("candidate", args.candidate.resolve())]
    trials = []
    with TemporaryDirectory(prefix="continucare-shift-workflows-") as directory:
        root = Path(directory)
        source = root / "source.sqlite"
        staff, fixtures = setup(source, args.repeats)
        print("Synthetic database seeded", file=sys.stderr, flush=True)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(args=["--disable-background-timer-throttling"])
            for block, order in enumerate((variants, variants[::-1]), 1):
                for label, repo in order:
                    database = root / f"{block}-{label}.sqlite"
                    shutil.copy2(source, database)
                    with server(repo, database) as origin:
                        for trial in range(args.repeats):
                            rotate = (trial + block - 1) % len(SCENES)
                            for scene in SCENES[rotate:] + SCENES[:rotate]:
                                row = workflow(browser, database, origin, staff, scene, fixtures[(scene, trial)])
                                trials.append({"variant": label, "block": block, "trial": trial + 1, **row})
                            print(f"Block {block} {label} trial {trial + 1} complete", file=sys.stderr, flush=True)
            version = browser.version
            browser.close()

    def summarize(rows):
        checkpoints = ("elapsed_ms", "first_open_ms", "return_ms")
        return {
            "n": len(rows),
            **{key: describe([row[key] for row in rows]) for key in checkpoints},
            "http_calls": describe([len(row["requests"]) for row in rows]),
            "response_body_bytes": describe([sum(event["bytes"] for event in row["responses"]) for row in rows]),
        }

    def tables(block=None):
        return {label: {scene: summarize([row for row in trials if row["variant"] == label and row["scene"] == scene
                                         and (block is None or row["block"] == block)]) for scene in SCENES}
                for label, _ in variants}

    times = {(row["variant"], row["block"], row["scene"], row["trial"]): row["elapsed_ms"] for row in trials}
    deltas = {scene: describe([times["candidate", block, scene, trial] - times["baseline", block, scene, trial]
                               for block in (1, 2) for trial in range(1, args.repeats + 1)]) for scene in SCENES}
    return {"case_count": CASES, "browser": version,
            "block_orders": [["baseline", "candidate"], ["candidate", "baseline"]], "summary": tables(),
            "by_block": {str(block): tables(block) for block in (1, 2)}, "candidate_minus_baseline_ms": deltas,
            "trials": trials}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=6)
    args = parser.parse_args()
    if not 1 <= args.repeats <= 8:
        parser.error("Expected 1–8 repeats per scenario and checkout in each order.")
    print(json.dumps(compare(args), indent=2))


if __name__ == "__main__":
    main()
