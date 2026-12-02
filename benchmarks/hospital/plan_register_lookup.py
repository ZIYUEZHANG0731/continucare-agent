"""Measure old vs exact registration on the served pilot in a mobile browser."""

import argparse
import json
from collections import Counter
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright
from test_browser import voice_browser_server

from continucare_v2.pilot_store import PilotStore, local_day

REGISTER = "/api/team/plan-register"
TARGET = 1
REVISIONS = 43


def prepare(db):
    store = PilotStore(db)
    accounts = {
        role: store.issue_staff("合成" + role, role)
        for role in ("doctor", "nurse", "terminal")
    }
    original = (local_day() + timedelta(days=4)).isoformat()
    later = (local_day() + timedelta(days=11)).isoformat()
    fields = {
        "kind": "check-appointment",
        "label": "合成随访",
        "instruction": "合成签发",
        "provenance": "合成来源",
        "contact": "合成科室",
        "appointment": original,
    }
    doctor = store.login(accounts["doctor"][1])
    visit = store.publish(doctor, fields, uuid4().hex, nurse=accounts["nurse"][0])["id"]
    for revision in range(1, REVISIONS):
        store.replace(doctor, visit, revision, False, {**fields, "appointment": later})
    return store, accounts, visit, original


def plan_counts(statements):
    return dict(
        Counter(
            "signed_rows"
            if "FROM plans p LEFT JOIN hospital_plan_sources h" in sql
            else "case_lookup"
            for sql in statements
        )
    )


def save_image(panel, evidence, name):
    if evidence:
        evidence.mkdir(parents=True, exist_ok=True)
        panel.screenshot(path=evidence / (name + ".png"))


def measure_role(browser, origin, role, code, visit, original, traces, args):
    wide, tall = (320, 790) if role == "nurse" else (390, 844)
    with browser.new_context(
        viewport={"width": wide, "height": tall}, is_mobile=True, has_touch=True
    ) as context:
        page = context.new_page()
        runtime_errors = []
        page.on(
            "pageerror", lambda problem: runtime_errors.append(type(problem).__name__)
        )
        initial_checks = []
        logged_in = False

        def console(message):
            if message.type != "error":
                return
            path = urlsplit(message.location.get("url", "")).path
            if not logged_in and path == "/api/visits" and "401" in message.text:
                initial_checks.append("anonymous /api/visits probe returned 401")
            else:
                runtime_errors.append((path, message.text))

        page.on("console", console)
        page.goto(origin + "/preparation")
        assert urlsplit(page.url).path == "/preparation" and page.title()
        page.get_by_label("访问码", exact=True).fill(code)
        page.get_by_role("button", name="进入工作区", exact=True).tap()
        panel = page.locator("details").filter(
            has=page.locator("summary", has_text="计划签发登记")
        )
        panel.locator("summary").tap()
        logged_in = True
        panel.get_by_label("随访编号（12 位或完整编号）").fill(visit[:12].upper())
        revision_input = panel.get_by_label("签发版次（选填）")
        assert revision_input.count() == int(args.phase == "exact")
        if args.phase == "exact":
            revision_input.fill(str(TARGET))
        start = len(traces)
        network_reads = observed_bytes = 0

        def press(locator):
            nonlocal network_reads, observed_bytes
            with page.expect_response(
                lambda response: urlsplit(response.url).path == REGISTER
            ) as pending:
                locator.tap()
            result = pending.value
            assert result.ok
            network_reads += 1
            observed_bytes += len(result.body())
            return result.json()

        submit = panel.get_by_role("button", name="查询签发记录")
        response = press(submit)
        while TARGET not in {row["revision"] for row in response["entries"]}:
            assert args.phase == "baseline"
            response = press(panel.get_by_role("button", name="查看更早的签发记录"))
        statements = traces[start:]
        counts = plan_counts(statements)
        row = panel.get_by_text(f"第 {TARGET} 版 · 本地录入", exact=True)
        expect(row).to_be_visible()
        expect(
            panel.get_by_text("该版复诊日期 " + original, exact=True)
        ).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        save_image(panel, args.evidence, f"{args.phase}-{args.browser}-{role}")
        registry_sql = next(
            sql
            for sql in statements
            if "FROM plans p LEFT JOIN hospital_plan_sources h" in sql
        )
        result = {
            "lookup_taps": network_reads,
            "total_taps_from_closed_panel": network_reads + 1,
            "network_reads": network_reads,
            "response_bytes": observed_bytes,
            "database_reads": counts,
            "viewport": [wide, tall],
            "browser_title": page.title(),
            "expected_startup_messages": initial_checks,
        }
        if args.phase == "exact":
            expect(panel.locator(".checkin-list li")).to_have_count(1)
            assert response["next_before"] is None
            revision_input.fill(str(REVISIONS + 1))
            missing_baseline = network_reads, observed_bytes, len(traces)
            missing = press(submit)
            expect(
                panel.get_by_text(
                    f"没有可核对的第 {REVISIONS + 1} 版签发记录。", exact=True
                )
            ).to_be_visible()
            assert missing["entries"] == [] and missing["next_before"] is None
            expect(panel.locator(".checkin-list li")).to_have_count(0)
            result["missing"] = {
                "network_reads": network_reads - missing_baseline[0],
                "response_bytes": observed_bytes - missing_baseline[1],
                "database_reads": plan_counts(traces[missing_baseline[2] :]),
            }
            save_image(panel, args.evidence, f"missing-{args.browser}-{role}")
        assert not runtime_errors, runtime_errors
        return result, registry_sql


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("baseline", "exact"))
    parser.add_argument("--browser", choices=("chromium", "webkit"), default="chromium")
    parser.add_argument("--evidence", type=Path)
    args = parser.parse_args()
    traces = []
    connect = PilotStore.connect

    def instrumented(database, **options):
        db = connect(database, **options)

        def observe(sql):
            if (
                "FROM plans p LEFT JOIN hospital_plan_sources h" in sql
                or "SELECT v.id,v.revision,v.withdrawn" in sql
            ):
                traces.append(sql)

        db.set_trace_callback(observe)
        return db

    with TemporaryDirectory(prefix="continucare-register-measure-") as workspace:
        fixture, accounts, visit, original = prepare(
            Path(workspace) / "register.sqlite"
        )
        with (
            patch.object(PilotStore, "connect", instrumented),
            voice_browser_server(fixture.path, None) as origin,
            sync_playwright() as playwright,
            getattr(playwright, args.browser).launch() as browser,
        ):
            outcomes = {}
            for role, (_account, code) in accounts.items():
                outcomes[role], query = measure_role(
                    browser, origin, role, code, visit, original, traces, args
                )
        with closing(fixture.connect()) as db:
            plan = [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + query)]
            assert plan and "sqlite_autoindex_plans_1" in plan[0]
        print(
            json.dumps(
                {
                    "revision_count": REVISIONS,
                    "target_revision": TARGET,
                    "browser": args.browser,
                    "phase": args.phase,
                    "roles": outcomes,
                    "plan": plan,
                },
                ensure_ascii=False,
                indent=2,
            )
        )


if __name__ == "__main__":
    main()
