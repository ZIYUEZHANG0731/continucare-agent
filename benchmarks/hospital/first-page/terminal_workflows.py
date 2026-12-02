"""Compare complete terminal browser workflows with counterbalanced checkout order."""

import argparse
import json
import shutil
import sqlite3
import sys
from math import ceil
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from desk_search import HOSPITAL, seed, server
from playwright.sync_api import expect, sync_playwright

from continucare_v2.discharge import hospital_namespace
from continucare_v2.pilot_store import PilotStore

SCENES = ("first_page_handoff", "off_page_number_open", "nurse_filter_handoff")
CASES = 3500


def setup(source, repeats):
    staff, off_page = seed(source)
    store = PilotStore(source)
    staff["shift"] = store.issue_staff("合成特定班次护士", "nurse")
    terminal = store.login(staff["terminal"][1])
    hospital = hospital_namespace(HOSPITAL)
    initial = store.terminal_status(terminal, hospital)["visits"]
    assert len(initial) == CASES
    relief = staff["relief"][0]
    first_page = initial[:20]
    front = [row["id"] for row in first_page if relief in row["eligible_owner_ids"]][:repeats]
    assert len(front) == repeats and off_page not in {row["id"] for row in first_page}
    shift_id = staff["shift"][0]
    shift_rows = [row for row in reversed(initial[20:]) if row["id"] != off_page and
                  {relief, shift_id}.issubset(row["eligible_owner_ids"])][:repeats]
    assert len(shift_rows) == repeats
    for row in shift_rows:
        store.terminal_reassign(terminal, row["id"], "nurse", shift_id, row["nurse_basis"], uuid4().hex)
    return staff, front, off_page, [row["id"] for row in shift_rows]


def verify_transfer(database, command, actor, previous_owner):
    request_id = UUID(command["request_id"]).hex
    with sqlite3.connect(database) as db:
        saved = db.execute(
            """SELECT visit_id,role,actor_id,previous_owner,new_owner,basis
               FROM followup_staff_transfers WHERE request_id=?""", (request_id,),
        ).fetchall()
        current = db.execute("SELECT nurse_id FROM visit_staffing WHERE visit_id=?", (command["visit"],)).fetchone()
    assert saved == [(command["visit"], "nurse", actor, previous_owner, command["nurse"], command["basis"])]
    assert current == (command["nurse"],)


def workflow(browser, database, origin, staff, scene, target):
    with browser.new_context(viewport={"width": 1200, "height": 825}) as context:
        page = context.new_page()
        page.set_default_timeout(12000)
        errors, requests, responses = [], [], []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(origin + "/preparation")
        page.get_by_label("访问码", exact=True).fill(staff["terminal"][1])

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
        queue = page.get_by_role("region", name="随访运营")
        case_id = "#staffing-" + target
        case = queue.locator(".care-message").filter(has=page.locator(case_id))
        handoff = case.locator("details").filter(has_text="交接给另一位护士")
        recipient = staff["relief"][0]
        number = target[:12].upper()
        command = None

        started = perf_counter()
        page.get_by_role("button", name="进入工作区", exact=True).click()
        queue.get_by_role("heading", name="随访交接", exact=True).wait_for()
        landing_ms = (perf_counter() - started) * 1000
        if scene == "off_page_number_open":
            assert queue.locator(case_id).count() == 0
            page.get_by_role("searchbox").fill(number)
            with page.expect_response(lambda item: item.url.endswith("/api/team/desk-search")) as found:
                page.get_by_role("button", name="查找", exact=True).click()
            queue.get_by_role("heading", name="查找结果 · 1 例", exact=True).wait_for()
            assert found.value.ok and [row["id"] for row in found.value.json()["visits"]] == [target]
        elif scene == "nurse_filter_handoff":
            assert queue.locator(case_id).count() == 0
            page.get_by_label("按负责护士查看").select_option(staff["shift"][0])
            queue.get_by_role("heading", name="合成特定班次护士的交班清单", exact=True).wait_for()

        handoff.get_by_text("交接给另一位护士", exact=True).click()
        choice = handoff.get_by_label("接手护士", exact=True)
        choice.wait_for()
        expect(case.get_by_text("随访编号 " + number, exact=False)).to_be_visible()
        if scene == "off_page_number_open":
            expect(choice.locator(f'option[value="{recipient}"]')).to_have_count(1)
            assert handoff.get_attribute("open") is not None
            outcome = "opened_exact_case"
        else:
            choice.select_option(recipient)
            with page.expect_response(lambda item: item.url.endswith("/api/terminal/reassign")) as receipt:
                handoff.get_by_role("button", name="确认交接", exact=True).click()
            command = receipt.value.request.post_data_json
            assert receipt.value.status == 200 and receipt.value.json() == {"saved": True}
            assert command["visit"] == target and command["nurse"] == recipient
            if scene == "nurse_filter_handoff":
                confirmation = queue.locator("#terminal-shift-receipt")
                expect(confirmation).to_contain_text(number)
                expect(confirmation).to_contain_text("合成relief")
                expect(confirmation).to_be_focused()
            else:
                expect(queue.locator(case_id)).to_contain_text("合成relief")
                expect(queue.locator(case_id)).to_be_focused()
            outcome = "saved_and_visible"

        elapsed_ms = (perf_counter() - started) * 1000
        assert not errors, errors
        assert requests and len(requests) == len(responses)
        assert all(item["status"] in (200, 204, 304) for item in responses)
        if command is not None:
            previous = staff["shift" if scene == "nurse_filter_handoff" else "nurse"][0]
            verify_transfer(database, command, staff["terminal"][0], previous)
        return {"scene": scene, "outcome": outcome, "elapsed_ms": round(elapsed_ms, 2),
                "landing_ms": round(landing_ms, 2), "requests": requests, "responses": responses}


def describe(values):
    ordered = sorted(values)
    return {
        "p50": round(median(ordered), 2),
        "p95_nearest_rank": round(ordered[ceil(len(ordered) * 0.95) - 1], 2),
        "min": ordered[0],
        "max": ordered[-1],
    }


def aggregate(rows):
    return {
        "n": len(rows),
        "outcomes": sorted({row["outcome"] for row in rows}),
        "elapsed_ms": describe([row["elapsed_ms"] for row in rows]),
        "landing_ms": describe([row["landing_ms"] for row in rows]),
        "http_calls": describe([len(row["requests"]) for row in rows]),
        "response_body_bytes": describe([sum(event["bytes"] for event in row["responses"]) for row in rows]),
        "request_body_bytes": describe([sum(event["bytes"] for event in row["requests"]) for row in rows]),
    }


def compare(args):
    variants = [("baseline", args.baseline.resolve()), ("candidate", args.candidate.resolve())]
    order = (variants, variants[::-1])
    full = []
    with TemporaryDirectory(prefix="continucare-terminal-workflows-") as directory:
        root = Path(directory)
        source = root / "synthetic-source.sqlite"
        staff, front, off_page, shifted = setup(source, args.repeats)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(args=["--disable-background-timer-throttling"])
            for block, block_order in enumerate(order, 1):
                for label, repo in block_order:
                    database = root / f"synthetic-{block}-{label}.sqlite"
                    shutil.copy2(source, database)
                    with server(repo, database) as origin:
                        for trial in range(args.repeats):
                            targets = dict(zip(SCENES, (front[trial], off_page, shifted[trial]), strict=True))
                            sequence = (trial + block - 1) % len(SCENES)
                            for scene in SCENES[sequence:] + SCENES[:sequence]:
                                result = workflow(browser, database, origin, staff, scene, targets[scene])
                                full.append({"block": block, "variant": label, "trial": trial + 1, **result})
                    print(f"Block {block} {label}: {args.repeats * len(SCENES)} trials completed.",
                          file=sys.stderr, flush=True)
            version = browser.version
            browser.close()
    summary = {
        label: {scene: aggregate([row for row in full if row["variant"] == label and row["scene"] == scene])
                for scene in SCENES}
        for label, _ in variants
    }
    by_block = {
        str(block): {label: {scene: aggregate([row for row in full if row["block"] == block
                                               and row["variant"] == label and row["scene"] == scene])
                             for scene in SCENES}
                     for label, _ in variants}
        for block in (1, 2)
    }
    timings = {(row["variant"], row["scene"], row["block"], row["trial"]): row["elapsed_ms"] for row in full}
    paired_delta = {
        scene: describe([timings["candidate", scene, block, trial] - timings["baseline", scene, block, trial]
                         for block in (1, 2) for trial in range(1, args.repeats + 1)])
        for scene in SCENES
    }
    return {"case_count": CASES, "browser": version, "block_orders": [["baseline", "candidate"], ["candidate", "baseline"]],
            "summary": summary, "by_block": by_block, "candidate_minus_baseline_ms": paired_delta, "trials": full}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", required=True, type=Path)
    parser.add_argument("--candidate", required=True, type=Path)
    parser.add_argument("--repeats", type=int, default=6, help="Trials per scenario, checkout and order block")
    args = parser.parse_args()
    if not 1 <= args.repeats <= 8:
        parser.error("Expected 1–8 repeats per order block")
    print(json.dumps(compare(args), indent=2))


if __name__ == "__main__":
    main()
