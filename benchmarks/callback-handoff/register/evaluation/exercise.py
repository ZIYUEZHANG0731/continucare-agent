"""Verify ordinary mobile entry, exact retry, and hospital/assignment visibility."""

import argparse
import json
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
from evaluate import REGISTER, digest, load
from fixtures import record_day
from playwright.sync_api import expect, sync_playwright

TEAM_PAGE = "/preparation"


def matches(client, case):
    return client.get(REGISTER, params={"visit": case.visit, "day": case.day})


def start_booking(ward, *, hospital=False):
    case = ward.start_case(hospital=hospital)
    ward.set_time("17:05", tick=True)
    ward.attempt(case, "no_answer")
    ward.set_time("17:10")
    first = ward.booking(case, "18:00")
    return case, first


def select_staff_page(context, ward, code, errors):
    page = context.new_page()
    page.on("pageerror", lambda err: errors.append(type(err).__name__))
    page.goto(ward.origin + TEAM_PAGE, wait_until="domcontentloaded")
    expect(page.get_by_label("访问码", exact=True)).to_be_visible()
    page.get_by_label("访问码", exact=True).fill(code)
    page.get_by_role("button", name="进入工作区", exact=True).click()
    return page


def visit_register(page, case):
    expect(page.get_by_role("heading", name="医院随访终端")).to_be_visible()
    page.get_by_text("计划签发登记", exact=True).click()
    field = page.get_by_label("随访编号（12 位或完整编号）", exact=True)
    field.fill(case.visit)
    with page.expect_response("**/api/team/plan-register?*") as signed:
        page.get_by_role("button", name="查询签发记录", exact=True).click()
    assert signed.value.status == 200 and signed.value.json()["visit"] == case.visit
    panel = page.locator('details:has(> summary:text-is("查看本例的回拨登记"))')
    expect(panel).to_have_count(1)
    panel.get_by_text("查看本例的回拨登记", exact=True).click()
    panel.get_by_label("原预约日期（北京时间）", exact=True).fill(case.day)
    with page.expect_response("**/api/team/callback-register?*") as original:
        panel.get_by_role("button", name="核对原预约回拨", exact=True).click()
    assert original.value.status == 200
    return panel, original.value.json()


def phone(browser, configuration, ward, screenshots):
    case, first = start_booking(ward)
    ward.set_time("17:35")
    last = ward.booking(case, "19:20")
    ward.set_time("19:25")
    calls = []
    submitted = []
    errors = []
    receipt_loss = False

    def hold_background_case_read(route):
        if receipt_loss and route.request.method == "GET":
            route.abort("internetdisconnected")
        else:
            route.fallback()

    def intercept_first_receipt(route):
        nonlocal receipt_loss
        receipt_loss = not calls
        request = route.request.post_data_json
        reply = route.fetch()
        calls.append((request, reply.status))
        if len(calls) == 1:
            route.fulfill(status=503, json={"error": "合成上游回执暂不可用"})
        else:
            route.fulfill(response=reply)

    with (
        browser.new_context(**configuration) as nurse,
        browser.new_context(**configuration) as terminal,
    ):
        nurse_page = select_staff_page(nurse, ward, ward.credentials["day"], errors)
        row = nurse_page.get_by_role("button", name="合成随访", exact=False)
        expect(row).to_have_count(1)
        row.click()
        area = nurse_page.get_by_role("region", name="请电话核对近况", exact=True)
        expect(area).to_be_visible()
        action = area.get_by_role("button", name="登记这笔预约回拨已完成", exact=True)
        expect(action).to_be_visible()
        # Keep the lost-response interval observable before re-enabling normal polls.
        nurse_page.route(f"**/api/visits/{case.visit}**", hold_background_case_read)
        nurse_page.route("**/cadence/action", intercept_first_receipt)
        nurse_page.on(
            "request",
            lambda request: (
                submitted.append(request.post_data_json)
                if request.method == "POST"
                and urlsplit(request.url).path.endswith("/cadence/action")
                else None
            ),
        )
        action.click()
        receipt = nurse_page.get_by_role("region", name="回访提交回执", exact=True)
        pending = receipt.get_by_text("联系结果保存待确认", exact=True)
        settled = nurse_page.get_by_role("region", name="回访已结束", exact=True)
        expect(pending.or_(settled).first).to_be_visible()
        assert submitted
        payload = submitted[0]
        if calls:
            assert calls[0] == (payload, 200)
        if pending.is_visible():
            receipt.get_by_role("button", name="重试原登记", exact=True).click()
            recorded = receipt.get_by_text("本次联系结果已记录", exact=True)
            expect(recorded.or_(settled).first).to_be_visible()
            assert len(calls) == 2 and calls[0] == calls[1]
            retry_path = "visible_original_submission_retry"
        else:
            receipt_loss = False
            expect(settled).to_be_visible()
            response = ward.people["day"][1].post(
                f"/api/visits/{case.visit}/cadence/action",
                json=payload,
            )
            assert response.status_code == 200 and response.json() == {"saved": True}
            retry_path = "normal_http_retry_after_browser_settled"
        assert (
            payload["completed_booking"] == last.id
            and payload["outcome"] == "contacted"
        )
        assert payload["task"] == ward.task(case, open_only=False)["id"]
        one = ward.task(case, open_only=False)
        assert [item["outcome"] for item in one["attempts"]].count("contacted") == 1
        confirmation = ward.people["day"][1].post(
            f"/api/visits/{case.visit}/cadence/contact-receipt",
            json={
                "operation": "attempt",
                "task": payload["task"],
                "request_id": payload["request_id"],
            },
        )
        assert confirmation.status_code == 200 and confirmation.json() == {
            "saved": True,
            "at": ward.stamped(),
        }
        ward.witness("browser_retry", "day", "/cadence/action", payload, 200)
        terminal_page = select_staff_page(terminal, ward, ward.terminal_code, errors)
        panel, data = visit_register(terminal_page, case)
        assert data["visit"] == case.visit and data["day"] == case.day
        assert [row["id"] for row in data["entries"]] == [last.id, first.id]
        newest, old = data["entries"]
        assert (
            newest["completed_at"] == ward.stamped()
            and newest["completed_by"] == "合成day"
        )
        assert (
            newest["booked_at"] == last.logged_at and newest["booked_by"] == "合成day"
        )
        assert old["completed_at"] is None and old["completed_by"] is None
        latest = panel.get_by_role("listitem").filter(
            has=terminal_page.locator(f'p:first-child > time[datetime="{last.at}"]'),
        )
        previous = panel.get_by_role("listitem").filter(
            has=terminal_page.locator(f'p:first-child > time[datetime="{first.at}"]'),
        )
        expect(latest).to_be_visible()
        expect(previous).to_be_visible()
        expect(latest).to_contain_text("已登记这笔预约回拨完成")
        expect(previous).to_contain_text("未查到直接对应这笔预约的完成登记。")
        expect(latest.locator(f'time[datetime="{ward.stamped()}"]')).to_be_visible()
        terminal_url, nurse_url = urlsplit(terminal_page.url), urlsplit(nurse_page.url)
        page_identity = terminal_url.path == nurse_url.path == TEAM_PAGE and parse_qs(
            nurse_url.query
        ).get("visit") == [case.visit]
        assert page_identity
        terminal_width = terminal_page.locator("html").evaluate(
            "(node) => ({viewport: window.innerWidth, width: node.scrollWidth})",
        )
        nurse_width = nurse_page.locator("html").evaluate(
            "(node) => ({viewport: window.innerWidth, width: node.scrollWidth})",
        )
        if screenshots:
            terminal_page.screenshot(path=str(screenshots / "terminal.png"))
            nurse_page.screenshot(path=str(screenshots / "nurse.png"))
        assert not errors, "unexpected_browser_pageerror"
        return {
            "both_pages_and_roles_loaded": page_identity,
            "nurse_completed_exact_new_booking": True,
            "same_request_retried_without_extra_attempt": True,
            "retry_path": retry_path,
            "ordinary_contact_receipt_verified": True,
            "terminal_displays_completed_and_separate_old_unknown": True,
            "page_errors": len(errors),
            "terminal_horizontal_overflow": terminal_width["width"]
            > terminal_width["viewport"] + 1,
            "nurse_horizontal_overflow": nurse_width["width"]
            > nurse_width["viewport"] + 1,
        }


def hospital_scope(ward, synthetic):
    case, original = start_booking(ward, hospital=True)
    statuses = {
        name: matches(ward.people[name][1], case).status_code
        for name in ("terminal", "doc", "day", "evening")
    }
    assert statuses == {"terminal": 200, "doc": 200, "day": 200, "evening": 404}
    patient = matches(ward.patients[case.visit], case)
    assert patient.status_code in {401, 403} and original.id not in patient.text
    current = next(
        x
        for x in ward.api("terminal", "/api/terminal")["visits"]
        if x["id"] == case.visit
    )
    terminal = ward.people["terminal"][1]
    denied = terminal.post(
        "/api/terminal/reassign",
        json={
            "visit": case.visit,
            "nurse": ward.people["evening"][0],
            "basis": current["nurse_basis"],
            "request_id": uuid4().hex,
        },
    )
    assert denied.status_code in {400, 403, 404, 409}
    scope = {"account": ward.people["evening"][0], "subject": "TEST-A"}
    ward.api("terminal", "/api/terminal/scope", {**scope, "label": "合成授权"})
    ward.handoff(case, "evening")
    after = {
        name: matches(ward.people[name][1], case).status_code
        for name in ("day", "evening")
    }
    assert after == {"day": 404, "evening": 200}
    checked = matches(ward.people["evening"][1], case).json()
    assert checked["entries"][0]["id"] == original.id
    ward.api("terminal", "/api/terminal/scope", {**scope, "label": ""})
    revoked = matches(ward.people["evening"][1], case)
    assert revoked.status_code == 404 and original.id not in revoked.text

    with ExitStack() as resources:
        foreign = resources.enter_context(synthetic.local_hospital(ward.appointment))
        other_origin = resources.enter_context(synthetic.serve(ward.database, foreign))
        client = resources.enter_context(
            httpx.Client(
                base_url=other_origin, headers={"Origin": other_origin}, trust_env=False
            )
        )
        login = client.post("/api/login", json={"code": ward.terminal_code})
        assert login.status_code == 200
        client.headers["X-Continu-Actor"] = login.json()["account"]
        other = matches(client, case)
        assert other.status_code == 404 and original.id not in other.text
    return {
        "initial_scope": statuses,
        "patient_cannot_read_original": patient.status_code,
        "out_of_scope_nurse_assignment_rejected": denied.status_code,
        "after_transfer": after,
        "granted_current_nurse_had_original": True,
        "revoked_scope_blocks_even_current_nurse": revoked.status_code,
        "second_hospital_namespace_blocks_terminal": other.status_code,
    }


def fresh_binding(ward):
    case, original = start_booking(ward)
    ward.set_time("17:15")
    actual = ward.booking(case, "19:30")
    ward.set_time("19:35")
    target = ward.people["day"][1]
    route = f"/api/visits/{case.visit}/cadence/action"
    task = ward.task(case)
    payload = {
        "task": task["id"],
        "outcome": "contacted",
        "message": "",
        "basis": task["basis"],
        "request_id": uuid4().hex,
    }
    reject = target.post(route, json={**payload, "completed_booking": original.id})
    assert reject.status_code == 409
    attached = ward.attempt(case, "contacted", booking=actual, duplicate=True)
    changed = target.post(route, json={**attached, "completed_booking": original.id})
    assert changed.status_code == 409
    ward.handoff(case, "evening")
    old = target.post(route, json=attached)
    assert old.status_code == 404
    current = matches(ward.people["evening"][1], case)
    assert current.status_code == 200
    results = {row["id"]: row for row in current.json()["entries"]}
    assert results[actual.id]["completed_at"] == ward.stamped()
    assert results[original.id]["completed_at"] is None
    return {
        "replaced_booking_rejected_with_current_basis": reject.status_code,
        "same_request_exact_replay": ward.task(case, open_only=False)["outcome"]
        == "contacted",
        "changed_link_on_same_request_rejected": changed.status_code,
        "previous_nurse_cannot_resubmit_after_handoff": old.status_code,
        "fresh_replacement_exactly_one_completion": True,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", required=True, type=Path)
    parser.add_argument("--source-manifest", required=True, type=Path)
    parser.add_argument("--ward-base", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--private-screenshots", type=Path)
    parser.add_argument("--skip-mobile", action="store_true")
    args = parser.parse_args()
    Ward, synthetic, _ = load(
        args.app.resolve(), args.source_manifest, args.ward_base.resolve()
    )
    root = args.output.resolve().parent
    result = {}
    for title, check in (
        ("hospital_scope", lambda ward: hospital_scope(ward, synthetic)),
        ("fresh_binding", fresh_binding),
    ):
        print(title, flush=True)
        with (
            TemporaryDirectory(dir=root, prefix="callback-additional-") as temp,
            Ward(Path(temp), day=record_day("Q03"), population=0).online(
                seed=False
            ) as ward,
        ):
            result[title] = check(ward)
    if not args.skip_mobile:
        result["mobile"] = {}
        with sync_playwright() as client:
            for engine, device in (("chromium", "Pixel 7"), ("webkit", "iPhone 13")):
                print(engine, flush=True)
                screenshots = (
                    (args.private_screenshots / engine)
                    if args.private_screenshots
                    else None
                )
                if screenshots:
                    screenshots.mkdir(parents=True)
                with (
                    TemporaryDirectory(dir=root, prefix="callback-mobile-") as temp,
                    Ward(Path(temp), day=record_day("Q05"), population=0).online(
                        seed=False
                    ) as ward,
                    getattr(client, engine).launch() as browser,
                ):
                    config = client.devices[device].copy()
                    config.pop("default_browser_type")
                    config["service_workers"] = "block"
                    result["mobile"][engine] = {
                        "browser_version": browser.version,
                        "device": device,
                        **phone(browser, config, ward, screenshots),
                    }
    result["source_manifest_sha256"] = digest(args.source_manifest)
    args.output.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
