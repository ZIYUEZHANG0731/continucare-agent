"""Test paper value and patient-state boundaries on an isolated, ordinary deployment."""

import argparse
import importlib.util
import json
import os
import subprocess
import sys
from collections import Counter
from contextlib import contextmanager
from datetime import timedelta
from hashlib import sha256
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
SEALS = {
    "scenarios.json": "4918053288ba6abd3aad88076be3856ceb888925b63a2926208d47590d0c7b29",
    "rubric.json": "6fb8b73b2c038daf2176d4d283791d6a56e0c57b993ddfae276b008efb364d29",
}
DATE_ERROR = "请填写纸面资料上的有效检查日期。"
FUTURE_ERROR = "检查日期不能晚于北京时间今天。请核对纸面原件后修改。"
SUBMIT = "提交给医生"
SAVE = "保存草稿"


def hash_file(path):
    return sha256(path.read_bytes()).hexdigest()


def load(path):
    return json.loads(path.read_text())


def dump(path, item):
    path.write_text(
        json.dumps(item, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    )


class Exam:
    def __init__(self, api, run, browser, device, app, future_error):
        self.api, self.run, self.browser, self.device, self.app = (
            api,
            run,
            browser,
            device,
            app,
        )

        self.future_error = future_error

    @contextmanager
    def mobile(self, ward, case):
        route, _, invite = case
        with self.browser.new_context(
            **self.device, locale="zh-CN", timezone_id="Asia/Shanghai"
        ) as context:
            page = context.new_page()
            tracked = []
            page.on(
                "request",
                lambda req: (
                    tracked.append(req.method)
                    if req.method == "POST" and route + "/" in req.url
                    else None
                ),
            )
            page.set_default_timeout(8000)
            page.goto(ward.origin + "/preparation#invite=" + invite)
            section = page.locator("#orthopedic-previsit")
            section.locator(":scope > summary").click()
            expect(section.locator("[name='reason']")).to_be_visible()
            yield page, section, tracked

    def fill(self, section, inputs):
        for field, value in inputs.items():
            locator = section.locator(f"[name='{field}']")
            expect(locator).to_be_visible()
            locator.fill(value)

    def button(self, section, name):
        return section.get_by_role("button", name=name, exact=True)

    def act(self, page, section, route, action, caption):
        with page.expect_response(
            lambda response: (
                response.url.endswith(route + "/" + action)
                and response.request.method == "POST"
            )
        ) as sent:
            self.button(section, caption).click()
        reply = sent.value
        self.run.row["http"]["POST"] += 1
        self.run.row["http"]["body_bytes"] += len(reply.body())
        return reply

    @staticmethod
    def feedback(section):
        return section.locator(":scope > p[role='status']")

    def bucket(self, ward):
        return self.api.buckets(self.run.profile(ward)["profile"])

    def cmd(self, name, *args):
        proc = subprocess.run(
            [sys.executable, "-m", name, *map(str, args)],
            cwd=self.app,
            env={
                **os.environ,
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONPATH": str(self.app),
            },
            capture_output=True,
            timeout=80,
            check=False,
        )
        if proc.returncode:
            raise RuntimeError(
                f"{self.run.key} isolated module returned {proc.returncode}"
            )
        return json.loads(proc.stdout.decode())


def mobile_value(ex):
    run, inputs = ex.run, ex.api.fields
    with run.scenario("C971"), run.ward("future-mobile") as ward:
        case = run.prepare(ward)
        route, patient, _ = case
        with ex.mobile(ward, case) as (page, section, _):
            ex.fill(section, inputs("111", paper_date="2026-12-03"))
            before = run.state(route, patient)
            hints = section.get_by_text(
                "请核对填写和纸面资料，再提交给医生。", exact=True
            )
            expect(hints).to_be_visible()
            can_save = ex.act(page, section, route, "save", SAVE)
            expect(ex.feedback(section)).to_have_text(ex.future_error)
            save_copy = ex.feedback(section).text_content()
            focused = ex.feedback(section).evaluate(
                "(element) => element === document.activeElement"
            )
            can_send = ex.act(page, section, route, "submit", SUBMIT)
            expect(ex.feedback(section)).to_have_text(ex.future_error)
            current = run.state(route, patient)
            date = section.locator("[name='paper_date']")
            run.check(
                "未来日期手机保存和提交均拒绝，确证的草稿与计数不变",
                (can_save.status, can_send.status) == (400, 400)
                and before["version"] == current["version"]
                and ex.bucket(ward) == {}
                and date.input_value() == "2026-12-03"
                and focused,
                {
                    "HTTP": [can_save.status, can_send.status],
                    "error": save_copy,
                    "focus_status": focused,
                    "pre_submit_copy": hints.text_content(),
                    "native_max": date.get_attribute("max"),
                },
            )
            date.fill("2026-12-02")
            saved = ex.act(page, section, route, "save", SAVE)
            expect(ex.feedback(section)).to_have_text("草稿已保存。")
            posted = ex.act(page, section, route, "submit", SUBMIT)
            finished = run.state(route, patient)
            run.check(
                "就在原表单更正后可保存和提交",
                saved.status == posted.status == 200
                and finished["stage"] == "submitted"
                and finished["intake"]["paper_date"] == "2026-12-02"
                and ex.bucket(ward) == {"111": [1, 0]},
            )
            run.check(
                "手机解释有效日期的具体限制",
                "不能晚于北京时间今天" in save_copy,
                save_copy,
            )
    with run.scenario("C974"), run.ward("space-mobile") as ward:
        case = run.prepare(ward)
        route, patient, _ = case
        with ex.mobile(ward, case) as (page, section, tracked):
            ex.fill(section, inputs("110", paper_text="  \u3000  "))
            saved = ex.act(page, section, route, "save", SAVE)
            expect(ex.feedback(section)).to_have_text("草稿已保存。")
            current = run.state(route, patient)
            initial_writes = len(tracked)
            ex.button(section, SUBMIT).click()
            expect(ex.feedback(section)).to_contain_text("已核对")
            run.check(
                "空白摘录在已存规范草稿中缺失，客户端说明补齐或清空且不会提交",
                saved.status == 200
                and current["intake"]["paper_text"] == ""
                and ex.api.shape_of(current["intake"]) == "110"
                and len(tracked) == initial_writes
                and ex.bucket(ward) == {"110": [1, 0]},
                {
                    "hint": ex.feedback(section).text_content(),
                    "writes_after_click": len(tracked) - initial_writes,
                },
            )
            for name in ex.api.PAPER:
                section.locator(f"[name='{name}']").fill("")
            accepted = ex.act(page, section, route, "save", SAVE)
            expect(ex.feedback(section)).to_have_text("草稿已保存。")
            submit = ex.act(page, section, route, "submit", SUBMIT)
            run.check(
                "清空整组的草稿和明确提交成功，计数没有伪111",
                accepted.status == 200
                and submit.status == 200
                and ex.bucket(ward) == {"000": [1, 0], "110": [1, 0]}
                and run.state(route, patient)["stage"] == "submitted",
            )


def calendar(ex):
    run, inputs = ex.run, ex.api.fields
    with run.scenario("C972"), run.ward("bad-values") as ward:
        route, patient, _ = run.prepare(ward)
        start = run.state(route, patient)
        outcomes = []
        for day in ("2026-02-30", "2026-12-2"):
            response = run.command(
                patient, route, "save", start, inputs("111", paper_date=day)
            )
            submitted = run.command(
                patient, route, "submit", start, inputs("111", paper_date=day)
            )
            outcomes.append(
                {
                    "save": response.status_code,
                    "submit": submitted.status_code,
                    "message": response.json().get("error"),
                }
            )
        untouched = run.state(route, patient)
        run.check(
            "不存在和非规范日期都被真实接口拒绝，计数和状态不变",
            outcomes == [{"save": 400, "submit": 400, "message": DATE_ERROR}] * 2
            and untouched["version"] == start["version"]
            and ex.bucket(ward) == {},
            outcomes,
        )
        case, accepted = run.save(ward, "111", case=(route, patient, None))
        run.check(
            "真实合法日期可独立接受",
            accepted["version"] == start["version"] + 1
            and ex.bucket(ward) == {"111": [1, 0]}
            and case[0] == route,
        )
        run.note(
            "用户按原生日期输入选不存在的日期",
            "abstained",
            "这里走正常患者 API 构造非法值，移动原生日期控件测试仅给可表达的日历日期",
        )
    with run.scenario("C973"), run.ward("shanghai-midnight") as ward:
        route, patient, _ = run.prepare(ward)
        clock = run.synthetic.Clock
        clock.current = clock.current.replace(hour=23, minute=59, second=59)
        from continucare_v2.pilot_store import local_day

        old_day = local_day().isoformat()
        initial = run.state(route, patient)
        next_day_form = inputs("111", paper_date="2026-12-03")
        before = run.command(patient, route, "save", initial, next_day_form)
        empty = ex.bucket(ward)
        clock.current += timedelta(seconds=2)
        new_day = local_day().isoformat()
        state = run.state(route, patient)
        still_empty = ex.bucket(ward)
        after = run.command(patient, route, "save", state, next_day_form)
        saved = run.state(route, patient)
        submitted = run.actual_submit(route, patient, next_day_form)
        finish = run.state(route, patient)
        run.check(
            "上海日界前后用同一值真实判定，失败、时间推进、GET与提交均未多记",
            (old_day, new_day) == ("2026-12-02", "2026-12-03")
            and before.status_code == 400
            and before.json().get("error") == ex.future_error
            and after.status_code == 200
            and empty == still_empty == {}
            and initial["version"] == state["version"]
            and saved["version"] == state["version"] + 1
            and ex.bucket(ward) == {"111": [1, 0]}
            and submitted["result"] == "submitted"
            and finish["intake"]["paper_date"] == "2026-12-03",
            {
                "dates": [old_day, new_day],
                "save": [before.status_code, after.status_code],
                "before_error": before.json().get("error"),
                "submitted": submitted["status"],
            },
        )


def contexts(ex):
    run, inputs = ex.run, ex.api.fields
    with run.scenario("C975"), run.ward("explicit-handoff") as ward:
        case, saved = run.save(ward, "111")
        route, patient, _ = case
        clinician = ward.people["doc"][1]
        before = run.hit(clinician, route, status=200).json()
        with ex.mobile(ward, case) as (page, section, _):
            expect(ex.button(section, SUBMIT)).to_be_visible()
            expect(
                section.get_by_text("请补充本次复诊的情况。", exact=True)
            ).to_be_visible()
            run.check(
                "111 只是患者有效草稿，医生看不到正文，页面仍需确认",
                saved["stage"] == before["stage"] == "draft"
                and before["intake"] == {}
                and ex.bucket(ward) == {"111": [1, 0]},
                {"patient_stage": saved["stage"], "doctor_stage": before["stage"]},
            )
            response = ex.act(page, section, route, "submit", SUBMIT)
            expect(
                section.get_by_text(
                    "本次资料已交给医生，接诊后可在这里查看记录。", exact=True
                )
            ).to_be_visible()
            final = run.state(route, patient)
            doctor = run.hit(clinician, route, status=200).json()
            run.check(
                "明确提交后患者看到已交，医生有原值但未签署，计数不变",
                response.status == 200
                and final["stage"] == doctor["stage"] == "submitted"
                and doctor["intake"] == final["intake"]
                and not doctor["signed"]
                and ex.bucket(ward) == {"111": [1, 0]},
            )
    with run.scenario("C976"), run.ward("new-date") as ward:
        case, first = run.save(ward, "111")
        route, patient, _ = case
        old = run.state(route, patient)
        with ex.mobile(ward, case) as (page, section, _):
            new_appointment = (
                run.synthetic.Clock.current.date() + timedelta(days=12)
            ).isoformat()
            ward.appointment = new_appointment
            ward.revise(route.split("/")[3], 2)
            rejected = run.command(patient, route, "submit", old, inputs("111"))
            run.check(
                "真实改签后旧业务依据拒绝，读回显示新日期和保留原稿",
                rejected.status_code == 409
                and ex.bucket(ward) == {"111": [1, 0]}
                and first["intake"] == run.state(route, patient)["intake"],
                {
                    "status": rejected.status_code,
                    "message": rejected.json().get("error"),
                },
            )
            page.reload()
            section.locator(":scope > summary").click()
            expect(
                section.get_by_text("复诊预约 " + new_appointment, exact=True)
            ).to_be_visible()
            notice = section.get_by_text(
                "预约编号或纸面日期已变更。接诊医生将核对本次资料是否适用。", exact=True
            )
            expect(notice).to_be_visible()
            expect(section.locator("[name='paper_title']")).to_have_value(
                inputs("111")["paper_title"]
            )
            posted = ex.act(page, section, route, "submit", SUBMIT)
            finish = run.state(route, patient)
            run.check(
                "手机显示新日期及适用性提示，明确提交使用新修订",
                posted.status == 200
                and finish["revision"] == finish["intake_revision"] == 2
                and finish["appointment"] == new_appointment
                and finish["stage"] == "submitted"
                and ex.bucket(ward) == {"111": [1, 0]},
                {
                    "visible_change": notice.text_content(),
                    "submission_revision": finish["intake_revision"],
                },
            )
    with run.scenario("C977"), run.ward("urgent-mobile") as ward:
        case = run.prepare(ward)
        route, patient, _ = case
        with ex.mobile(ward, case) as (page, section, _):
            ex.fill(section, inputs("111", changes="现在呼吸困难。"))
            saved = ex.act(page, section, route, "save", SAVE)
            expect(ex.feedback(section)).to_have_text("草稿已保存。")
            alert = section.locator("#ortho-previsit-urgent")
            expect(alert).to_be_visible()
            seen = run.state(route, patient)
            draft_count = ex.bucket(ward)
            run.check(
                "手机先显示独立紧急提示，尽管三项齐全也不纳入观测",
                saved.status == 200
                and alert.get_attribute("role") == "alert"
                and seen["stage"] == "draft"
                and seen["agent"]["next_action"] == "urgent_help"
                and bool(seen["agent"]["notice"])
                and draft_count == {},
                {
                    "next_action": seen["agent"]["next_action"],
                    "alert_role": alert.get_attribute("role"),
                },
            )
            button = ex.button(section, SUBMIT)
            button_available = button.is_visible() and button.is_enabled()
            observed_post = None
            if button_available:
                observed_post = ex.act(page, section, route, "submit", SUBMIT).status
                expect(ex.feedback(section)).to_have_text("已提交给医生。")
            urgent_after = run.state(route, patient)
            run.check(
                "紧急提示与表单行为区分，点击前只有草稿",
                button_available
                and observed_post == 200
                and urgent_after["stage"] == "submitted"
                and ex.bucket(ward) == {},
                {
                    "submit_available": button_available,
                    "submit_status": observed_post,
                    "stage": urgent_after["stage"],
                    "urgent_still_visible": alert.is_visible(),
                },
            )
            section.locator("[name='changes']").fill(inputs("111")["changes"])
            recovered = ex.act(page, section, route, "save", "改为草稿")
            expect(ex.feedback(section)).to_have_text("草稿已保存。")
            expect(alert).not_to_be_visible()
            next_state = run.state(route, patient)
            run.check(
                "更正成合成普通近况后才重新进入正常确认及计数",
                recovered.status == 200
                and next_state["agent"]["next_action"] == "confirm_submission"
                and ex.bucket(ward) == {"111": [1, 0]},
            )
            run.note(
                "紧急时完成表单与紧急提示的关系",
                "abstained",
                "UI 允许明确继续提交，紧急提示仍显示。此次核对呈现与归档行为，未判定需禁止患者写入或验证临床结果",
            )
    with run.scenario("C978"), run.ward("content-versus-signature") as ward:
        form = inputs("111", paper_title="字", paper_text="SYNTHETIC ONE LINE")
        (route, patient, _), saved = run.save(ward, "111", inputs=form)
        delivered = run.actual_submit(route, patient, form)
        doctor = run.hit(ward.people["doc"][1], route, status=200).json()
        run.check(
            "格式合格的一行可提交，来源是患者资料，仍没有医生签署",
            delivered["status"] == 200
            and doctor["stage"] == "submitted"
            and doctor["intake"]["paper_title"] == "字"
            and doctor["intake"]["paper_text"] == form["paper_text"]
            and doctor["signed"] is None
            and not doctor["can_sign"]
            and saved["stage"] == "draft",
            {
                "doctor_stage": doctor["stage"],
                "doctor_signed": doctor["signed"] is not None,
                "special_hospital_source": doctor["hospital"],
            },
        )
        run.note(
            "纸面文字与原件的真实性", "abstained", "未造原件、测试不能得出临床真实性"
        )
    with run.scenario("C980"), run.ward("withdrawn-mobile") as ward:
        case, old = run.save(ward, "111")
        route, patient, _ = case
        with ex.mobile(ward, case) as (page, section, _):
            run.hit(
                ward.people["doc"][1],
                route.removesuffix("/previsit") + "/cancel",
                {"revision": str(old["revision"])},
                status=200,
            )
            refused = run.command(patient, route, "submit", old, inputs("111"))
            page.reload()
            expect(page.get_by_text("当前计划已停止使用", exact=True)).to_be_visible()
            all_text = page.locator("main").inner_text()
            found = sorted(
                {
                    line
                    for line in all_text.splitlines()
                    if "联系" in line
                    and ("科室" in line or "医院" in line or "门诊" in line)
                }
            )
            after = run.state(route, patient)
            run.check(
                "撤下后原会话提交被拒，手机提供停止及联系路径",
                refused.status_code == 409
                and not after["can_edit"]
                and not ex.button(section, SUBMIT).is_visible()
                and bool(found)
                and ex.bucket(ward) == {"111": [1, 0]},
                {"HTTP": refused.status_code, "visible_next_step": found},
            )
        normal_case, _ = run.save(ward, "111")
        ordinary = run.actual_submit(*normal_case[:2], inputs("111"))
        run.check(
            "未撤下同形状患者仍可完成",
            ordinary["status"] == 200 and ex.bucket(ward) == {"111": [2, 0]},
        )


def audit_scope(ex):
    run, inputs = ex.run, ex.api.fields
    with run.scenario("C979"), run.ward("aggregate-and-cli") as ward:
        rejected_case = run.prepare(ward)
        route, patient, _ = rejected_case
        old = run.state(route, patient)
        wrong = run.command(
            patient, route, "save", old, inputs("111", paper_date="2026-12-03")
        )
        run.save(ward, "111")
        run.save(ward, "010")
        expected = run.profile(ward)["profile"]
        with ex.browser.new_context(locale="zh-CN") as context:
            page = context.new_page()
            page.goto(ward.origin + "/preparation")
            page.get_by_label("访问码", exact=True).fill(ward.terminal_code)
            page.get_by_role("button", name="进入工作区", exact=True).click()
            card = page.locator("#terminal-previsit-skill")
            card.locator(":scope > summary").click()
            card.get_by_text("本院草稿复测样本", exact=True).click()
            counter_copy = card.get_by_text(
                "本版本累计 2 次符合条件的草稿组合变化。", exact=True
            )
            expect(counter_copy).to_be_visible()
            help_copy = card.get_by_text("必答项已填全", exact=False)
            expect(help_copy).to_be_visible()
            with page.expect_download() as download:
                card.get_by_role("button", name="导出复测字段组合", exact=True).click()
            profile = load(Path(download.value.path()))
            run.check(
                "真实终端显示复测样本而非提交成功，导出与正常接口一致",
                wrong.status_code == 400
                and profile == expected
                and ex.api.buckets(profile) == {"010": [1, 0], "111": [1, 0]}
                and "合成复测样本" in help_copy.text_content(),
                {
                    "counter_copy": counter_copy.text_content(),
                    "help_copy": help_copy.text_content(),
                },
            )
        dataset, fitted, audited = [
            run.root / f"application-{part}.json"
            for part in ("profile", "fitted", "audited")
        ]
        dump(dataset, profile)
        ex.cmd(
            "continucare_v2.previsit_adaptive",
            "--profile",
            dataset,
            "--probe-budget",
            5,
            "--verify",
            "--output",
            fitted,
        )
        ex.cmd(
            "continucare_v2.previsit_audit.field_combinations",
            "--profile",
            dataset,
            "--report",
            fitted,
            "--output",
            audited,
        )
        report = load(audited)
        run.check(
            "审查全形状只表示合成三位组合且只可人工复核，真实同形状未来日期仍失败",
            wrong.status_code == 400
            and report["field_audit"]["observed_shapes"] == 8
            and report["field_audit"]["status"] == "passed"
            and report["eligible_for_manual_review"]
            and report["promotion_allowed"] is False
            and run.state(route, patient)["version"] == old["version"],
            {
                "reason": report["field_audit"]["reason"],
                "eligible": report["eligible_for_manual_review"],
                "promotion": report["promotion_allowed"],
                "real_invalid_save": wrong.status_code,
                "synthetic_shapes": report["field_audit"]["observed_shapes"],
            },
        )
        run.note(
            "离线结果是否说明测试对象",
            "abstained",
            "结构中是字段组合和固定合成验证，没有声明任意值均可提交；单看 all_shapes_match 仍需知道采样范围，终端说明明确只影响提示",
        )


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--app", type=Path, required=True)
    cli.add_argument("--ward-base", type=Path, required=True)
    cli.add_argument("--profile-suite", type=Path, required=True)
    cli.add_argument("--output", type=Path, required=True)
    cli.add_argument("--engine", choices=("chromium", "webkit"), default="chromium")
    cli.add_argument("--future-copy", choices=("baseline", "fixed"), default="baseline")
    cli.add_argument(
        "--group",
        choices=("all", "mobile-value", "calendar", "contexts", "audit-scope"),
        default="all",
    )
    args = cli.parse_args()
    app, ward_base, profile_suite = [
        path.resolve() for path in (args.app, args.ward_base, args.profile_suite)
    ]
    for file, wanted in SEALS.items():
        assert hash_file(HERE / file) == wanted
    assert (
        hash_file(ward_base / "synthetic.py")
        == "17e0924224ef0fe78a5fbedb888e952eb0cc9c5fae06960090373f90ad3c27ed"
    )
    dependency = importlib.util.spec_from_file_location(
        "profile_evaluation", profile_suite / "verify.py"
    )
    assert dependency and dependency.loader
    api = importlib.util.module_from_spec(dependency)
    dependency.loader.exec_module(api)
    sys.path[:0] = [str(app), str(ward_base)]

    from continucare_v2 import pilot
    from continucare_v2.pilot_store import PilotStore

    assert Path(pilot.__file__).resolve().parents[1] == app
    synthetic = import_module("synthetic")
    assert synthetic.__file__ and Path(synthetic.__file__).resolve().parent == ward_base
    cases = {
        "mobile-value": mobile_value,
        "calendar": calendar,
        "contexts": contexts,
        "audit-scope": audit_scope,
    }
    with (
        sync_playwright() as playwright,
        TemporaryDirectory(prefix="previsit-value-bounds-") as folder,
    ):
        spec = "Pixel 7" if args.engine == "chromium" else "iPhone 13"
        with getattr(playwright, args.engine).launch() as browser:
            run = api.Run(Path(folder), app, synthetic, PilotStore)
            exam = Exam(
                api,
                run,
                browser,
                playwright.devices[spec],
                app,
                FUTURE_ERROR if args.future_copy == "fixed" else DATE_ERROR,
            )
            for group, check in cases.items():
                if args.group in ("all", group):
                    print(group, flush=True)
                    check(exam)
            tally = Counter()
            for row in run.cases.values():
                counts = Counter(check["outcome"] for check in row["checks"].values())
                tally.update(counts)
                row["outcome"] = (
                    "wrong"
                    if counts["wrong"]
                    else "partial"
                    if counts["missing"]
                    else "completed_with_abstention"
                    if counts["abstained"]
                    else "completed"
                )
            body = {
                "sealed": SEALS,
                "application": {
                    path: hash_file(app / "continucare_v2" / path)
                    for path in (
                        "pilot.py",
                        "previsit.py" if (app / "continucare_v2/previsit.py").exists() else "ortho_previsit.py",
                        "web/pilot.js",
                        "previsit_audit/field_combinations.py",
                    )
                },
                "engine": args.engine,
                "future_copy": args.future_copy,
                "device": spec,
                "summary": {
                    "facts": dict(tally),
                    "scenarios": dict(
                        Counter(case["outcome"] for case in run.cases.values())
                    ),
                },
                "cases": run.cases,
            }
            if args.group == "all":
                assert set(body["cases"]) == {
                    case["id"] for case in load(HERE / "scenarios.json")["scenarios"]
                }
            dump(args.output, body)
            print(json.dumps(body["summary"], ensure_ascii=False))


if __name__ == "__main__":
    main()
