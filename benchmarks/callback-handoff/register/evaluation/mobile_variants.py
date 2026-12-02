"""Verify visible V2 staff witnesses and date navigation in two phone profiles."""

import argparse
import json
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from evaluate import digest, load
from exercise import select_staff_page, visit_register
from playwright.sync_api import expect, sync_playwright
from variants import booking_on


def assigned_alias(ward, members):
    reserved = {}
    for alias in members:
        ward.staff("同名护士", "nurse")
        reserved[alias] = ward.people["同名护士"], ward.credentials["同名护士"]
    assert len({person[0][0] for person in reserved.values()}) == 3
    for alias, (member, code) in reserved.items():
        ward.people[alias] = member
        ward.credentials[alias] = code


def choose_date(panel, page, day):
    panel.get_by_label("原预约日期（北京时间）", exact=True).fill(day)
    with page.expect_response("**/api/team/callback-register?*") as tracked:
        panel.get_by_role("button", name="核对原预约回拨", exact=True).click()
    assert tracked.value.status == 200
    result = tracked.value.json()
    assert result["day"] == day
    return result


def verify_account_visibility(row, values):
    expander = row.get_by_text("核对登记人员编号", exact=True)
    proofs = [row.get_by_text(needle, exact=False) for needle in values]
    for proof in proofs:
        expect(proof).not_to_be_visible()
    expander.click()
    for proof in proofs:
        expect(proof).to_be_visible()


def mobile(browser, profile, ward, screenshots):
    assigned_alias(ward, ("day", "evening", "night"))
    case, original, _ = booking_on(ward, key="B211")
    ward.set_time("19:00")
    ward.handoff(case, "evening")
    tomorrow = (date.fromisoformat(ward.day) + timedelta(days=1)).isoformat()
    replacement = ward.booking(case, "00:20", scheduled_day=tomorrow)
    ward.handoff(case, "night")
    ward.set_time("00:25", observed_day=tomorrow)
    errors = []
    with (
        browser.new_context(**profile) as nurse_context,
        browser.new_context(**profile) as terminal_context,
    ):
        nurse = select_staff_page(
            nurse_context, ward, ward.credentials["night"], errors
        )
        row = nurse.get_by_role("button", name="合成随访", exact=False)
        expect(row).to_have_count(1)
        row.click()
        region = nurse.get_by_role("region", name="请电话核对近况", exact=True)
        expect(region).to_be_visible()
        with nurse.expect_response("**/cadence/action") as signed:
            region.get_by_role(
                "button", name="登记这笔预约回拨已完成", exact=True
            ).click()
        assert signed.value.status == 200 and signed.value.json() == {"saved": True}
        posted = signed.value.request.post_data_json
        assert posted["completed_booking"] == replacement.id
        patient_task = ward.task(case, open_only=False)
        assert [record["outcome"] for record in patient_task["attempts"]].count(
            "contacted"
        ) == 1
        terminal = select_staff_page(terminal_context, ward, ward.terminal_code, errors)
        panel, earlier = visit_register(terminal, case)
        assert earlier["visit"] == case.visit
        [row] = earlier["entries"]
        assert row["id"] == original.id and row["scheduled_for"] == original.at
        assert (
            row["replaced_by"] == replacement.id
            and row["replacement_scheduled_for"] == replacement.at
        )
        assert row["booked_by_id"] == ward.people["day"][0]
        assert row["completed_at"] is None
        previous = panel.get_by_role("listitem")
        expect(previous).to_have_count(1)
        expect(previous).to_contain_text("本预约已改到")
        expect(previous.locator(f'time[datetime="{replacement.at}"]')).to_be_visible()
        verify_account_visibility(previous, [ward.people["day"][0]])
        if screenshots:
            terminal.screenshot(path=str(screenshots / "original-date.png"))
        following = choose_date(panel, terminal, tomorrow)
        assert following["visit"] == case.visit
        [latest] = following["entries"]
        assert (
            latest["id"] == replacement.id and latest["scheduled_for"] == replacement.at
        )
        assert (
            latest["replaces"] == original.id
            and latest["previous_scheduled_for"] == original.at
        )
        assert latest["completed_at"] == ward.stamped()
        assert latest["booked_by"] == latest["completed_by"] == "合成同名护士"
        assert (
            latest["booked_by_id"] == ward.people["evening"][0]
            and latest["completed_by_id"] == ward.people["night"][0]
        )
        assert latest["linked_attempt_count"] == 1 and latest["plan_revision"] == 1
        updated = panel.get_by_role("listitem")
        expect(updated).to_have_count(1)
        expect(updated).to_contain_text("本预约承接")
        expect(updated).to_contain_text("登记时的签发计划 · 第 1 版")
        expect(updated).to_contain_text("直接对应这笔预约的联系登记共 1 笔。")
        expect(updated).to_contain_text("已登记这笔预约回拨完成")
        verify_account_visibility(
            updated, [ward.people["evening"][0], ward.people["night"][0]]
        )
        room = terminal.locator("html").evaluate(
            "(node) => ({viewport: window.innerWidth, width: node.scrollWidth})"
        )
        if screenshots:
            terminal.screenshot(path=str(screenshots / "next-date.png"))
        assert not errors
        return {
            "three_distinct_staff_with_same_visible_name": True,
            "old_date_shows_forward_link_to_next_day": True,
            "new_date_shows_inverse_and_exact_completion": True,
            "actual_expanders_separately_reveal_exact_staff": True,
            "nurse_only_registered_current_booking": True,
            "count_and_original_revision_render": True,
            "errors": len(errors),
            "terminal_horizontal_overflow": room["width"] > room["viewport"] + 1,
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", type=Path, required=True)
    parser.add_argument("--source-manifest", type=Path, required=True)
    parser.add_argument("--ward-base", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--private-screenshots", type=Path)
    args = parser.parse_args()
    Ward, _, _ = load(
        args.app.resolve(), args.source_manifest, args.ward_base.resolve()
    )
    outcomes = {}
    with sync_playwright() as p:
        for engine, device in (("chromium", "Pixel 7"), ("webkit", "iPhone 13")):
            print(engine, flush=True)
            where = (
                args.private_screenshots / engine if args.private_screenshots else None
            )
            if where:
                where.mkdir(parents=True)
            with (
                TemporaryDirectory(
                    dir=args.output.resolve().parent, prefix="callback-rich-mobile-"
                ) as temp,
                Ward(Path(temp), day="2026-10-27", population=0).online(
                    seed=False
                ) as ward,
                getattr(p, engine).launch() as browser,
            ):
                profile = p.devices[device].copy()
                profile.pop("default_browser_type")
                profile["service_workers"] = "block"
                outcomes[engine] = {
                    "device": device,
                    "browser_version": browser.version,
                    **mobile(browser, profile, ward, where),
                }
    args.output.write_text(
        json.dumps(
            {
                "source_manifest_sha256": digest(args.source_manifest),
                "mobile": outcomes,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    )


if __name__ == "__main__":
    main()
