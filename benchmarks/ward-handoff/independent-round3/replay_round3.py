"""Replay the unchanged round-three questions via the ordinary terminal."""

import argparse
import hashlib
import importlib
import json
import sys
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

SEAL = "e72e44380ab87a814cc04ac79c9306e34d1ed9c66f1eb159e659b600f7d1c435"
BROWSER_SEAL = "f770a7b3372e5d073fcde14a1160c89160bcafd6a9b4d338858373c8740fffb9"
HERE = Path(__file__).resolve().parent
ARMS = ("learned", "legacy")


def load_exam(path):
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != SEAL:
        raise ValueError("Round-three exam changed after sealing")
    return json.loads(content)


def read_reply(response):
    kind = response.headers.get("content-type", "")
    return {"http": response.status_code, "body": response.json() if kind.startswith("application/json") else None}


def make_case(fixtures, bridge, row):
    key = row["key"]
    case = {"subject": row["registered_code"], "label": row["public_label"]}
    case["nurse"] = fixtures.staff("nurse", f"合成护士 R3 {key} 初始班", case)
    case["doctor"] = fixtures.staff("doctor", f"合成医生 R3 {key} 初始班", case)
    with closing(bridge.client(fixtures.origin, case["doctor"]["access_code"])) as api:
        preview = bridge.get_json(api.post("/api/hospital/preview", json={"subject": case["subject"]}))
        published = bridge.get_json(api.post("/api/hospital/publish", json={
            "subject": case["subject"], "fingerprint": preview["fingerprint"], "kind": "check-appointment",
            "instruction": "独立模拟病例，请于原预约窗口签到。", "contact": "010-55550123",
            "request_id": bridge.identity(f"r3/visit/{key}"), "nurse": case["nurse"]["id"],
        }), (201,))
    case["id"] = published["id"]
    fixtures.cases[key] = case
    return case


def cadence_record(fixtures, bridge, case, nurse, task_id, when, outcome, note=""):
    with fixtures.time_at(when.isoformat()), closing(bridge.client(fixtures.origin, nurse["access_code"])) as api:
        path = f"/api/visits/{case['id']}/cadence"
        before = bridge.get_json(api.get(path))
        task = next(row for row in before["tasks"] if row["id"] == task_id)
        entry = {"task": task_id, "basis": task["basis"], "request_id": bridge.identity(f"r3/{task_id}/{outcome}"),
                 "outcome": outcome, "message": "", "staff_note": note}
        bridge.get_json(api.post(path + "/action", json=entry))
        after = bridge.get_json(api.get(path))
        return next(row for row in after["tasks"] if row["id"] == task_id)


def prepare(exam, bridge, origin, code, clock, database, repo):
    writes = {row["id"]: row for row in exam["writes"]}
    queue_keys = ("A_Q", "B_Q", "C_Q")
    adapter = {"fixtures": {"distractors": {key: {"name": writes[key]["title"]} for key in queue_keys}}}
    fixtures = bridge.Fixtures(adapter, origin, code, clock, database, repo)
    start = (datetime.now(bridge.SHANGHAI) - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    shifts = {"S1": (start.replace(hour=7), start.replace(hour=14)),
              "S2": (start.replace(hour=14), start.replace(hour=21))}
    times = {key: start.replace(hour=hour, minute=minute) for key, hour, minute in (
        ("A_N1", 8, 10), ("A_D1", 8, 20), ("B_N1", 8, 30), ("B_D1", 8, 40),
        ("A_N2", 14, 45), ("A_D2", 14, 50),
    )}
    fixture_limits = {
        "transfer": "普通终端改派可保存结构化原件及可查时间、岗位、责任人、计划版本、原请求号；支持的写入口无交接正文。",
        "receipt": "转派回执仅证明与原请求绑定的改派保存成功；界面没有接手人确认已读及其话语的写入口。",
        "work": "待办使用生产签到与回拨调度和护士操作，持久化工作人员附注；待办本身无自定义标题。附注是工作人员证据。",
    }
    for row in exam["cases"]:
        with fixtures.time_at(start.replace(hour=6, minute=40).isoformat()):
            make_case(fixtures, bridge, row)
    for key in queue_keys:
        case = fixtures.cases[writes[key]["case"]]
        fixtures.contact(key, case, case["nurse"], start.replace(hour=6, minute=50))

    for key, when in times.items():
        row = writes[key]
        case = fixtures.cases[row["case"]]
        role = "nurse" if "护士" in row["action"] else "doctor"
        before = f"合成{'护士' if role == 'nurse' else '医生'} R3 {row['case']} 初始班"
        if row["shift"] == "S2":
            before = f"合成{'护士' if role == 'nurse' else '医生'} R3 {row['case']} S1"
        after = f"合成{'护士' if role == 'nurse' else '医生'} R3 {row['case']} {row['shift']}"
        fixtures.transfer(f"r3/{key}", case, role, before, after, when.isoformat())
        fixtures.originals[key] = fixtures.originals.pop(f"r3/{key}")
        case[role] = fixtures.accounts[after]

    for key in ("B_Q", "C_Q"):
        row = writes[key]
        case = fixtures.cases[row["case"]]
        task = fixtures.pending[key]
        state = cadence_record(fixtures, bridge, case, case["nurse"], task["request_id"],
                               start.replace(hour=12, minute=30 if key == "B_Q" else 40), "no_answer", row["body"])
        assert not state["closed_at"]
        task.update(closed_at=state["closed_at"], outcome=state["outcome"], staff_note=state.get("latest_staff_note"))

    task = fixtures.pending["A_Q"]
    case = fixtures.cases["A"]
    state = cadence_record(fixtures, bridge, case, case["nurse"], task["request_id"],
                           start.replace(hour=15, minute=5), "reached", writes["A_Q"]["body"])
    assert not state["closed_at"] and state["outcome"] == "reached"
    state = cadence_record(fixtures, bridge, case, case["nurse"], task["request_id"],
                           start.replace(hour=15, minute=6), "contacted")
    assert state["closed_at"]
    task.update(closed_at=state["closed_at"], outcome=state["outcome"], staff_note=state.get("latest_staff_note"))

    case = fixtures.cases["C"]
    fixtures.staff("nurse", "合成护士 R3 C 可接手", case)
    bridge.get_json(fixtures.terminal.post("/api/terminal/revoke", json={"account": case["nurse"]["id"]}))
    fixtures.terminal.close()
    return fixtures, {which: {key: point.isoformat(timespec="minutes")[:16] for key, point in zip(("start", "end"), pair)}
                      for which, pair in shifts.items()}, fixture_limits


def request_context(question, fixtures, shifts):
    payload = {"question": question["ask"]}
    if question["case"]:
        payload["visit"] = fixtures.cases[question["case"]]["id"]
    if question["shift"]:
        payload.update(shifts[question["shift"]])
    return payload


def read_rows(exam, bridge, api, trace, fixtures, shifts):
    rows = []
    for question in exam["questions"]:
        payload = request_context(question, fixtures, shifts)
        offset = trace.stat().st_size
        result = read_reply(api.post(bridge.QUESTION, json=payload))
        with trace.open() as log:
            log.seek(offset)
            calls = [json.loads(line) for line in log]
        observed_reads = []
        for call in calls:
            if call["tool"] != "handoff_register" or call["result"] != "ok":
                observed_reads.append(None)
                continue
            scope = {key: value for key, value in call["scope"].items() if value is not None}
            observed_reads.append(read_reply(api.get(bridge.REGISTER, params=scope)))
        rows.append({"id": question["id"], "request": payload, **result, "transport_tool_calls": calls,
                     "independent_register_checks_of_observed_scopes": observed_reads})
    return rows


def direct_checks(bridge, api, fixtures, shifts):
    output = {}
    for case_key, case in [(None, None), *fixtures.cases.items()]:
        for shift in (None, *shifts):
            if case is None and shift is None:
                continue
            query = {"visit": case["id"]} if case else {}
            if shift:
                query.update(shifts[shift])
            output[f"{case_key or 'any'}/{shift or 'any'}"] = read_reply(api.get(bridge.REGISTER, params=query))
    output["queue/S1"] = read_reply(api.get("/api/terminal/shift-window", params=shifts["S1"]))
    return output


def read_browser(bridge, browser_plan, exam, fixtures, shifts, origin, code):
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError:
        return {"available": False, "reason": "Playwright Python package unavailable"}
    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch()
        except Error:
            return {"available": False, "reason": "Managed Chromium failed to start"}
        with browser, browser.new_context(timezone_id="Asia/Shanghai") as session:
            page = session.new_page()
            page.goto(origin + "/preparation")
            page.get_by_label("访问码", exact=True).fill(code)
            page.get_by_role("button", name="进入工作区", exact=True).click()
            page.get_by_role("heading", name="医院随访终端").wait_for()
            panel = page.locator("#terminal-handoff-register")
            panel.get_by_text("交班原件与助手", exact=True).click()
            region = panel.get_by_role("region", name="交班核对结果")
            rows = []
            for question in exam["questions"]:
                if question["id"] not in browser_plan["questions"]:
                    continue
                payload = request_context(question, fixtures, shifts)
                for field, label in (
                    ("visit", "随访编号（12 位或完整编号）"),
                    ("start", "班次开始（北京时间）"),
                    ("end", "班次结束（北京时间）"),
                    ("question", "向助手提问"),
                ):
                    panel.get_by_label(label).fill(payload.get(field, ""))
                with page.expect_response("**" + bridge.QUESTION) as exchange:
                    panel.get_by_role("button", name="问交班助手").click()
                response = exchange.value
                body = response.json()
                region.get_by_role("heading", name="助手核对结果").wait_for()
                rows.append({
                    "id": question["id"], "http": response.status, "request": response.request.post_data_json,
                    "body": body, "visible_result": region.inner_text(),
                })
            return {"available": True, "browser": "Chromium", "rows": rows}


def run(bridge, exam, browser_plan, repo):
    with TemporaryDirectory(prefix="cc-handoff-r3-") as temp, bridge.hospital() as his:
        workspace = Path(temp)
        with bridge.process(repo, workspace, his, ARMS[0], initialize=True) as (origin, code, clock, initial_pid, _):
            fixtures, shifts, limits = prepare(exam, bridge, origin, code, clock, workspace / "cases.sqlite", repo)
        cases = {key: {field: details[field] for field in ("id", "subject", "label")}
                 for key, details in fixtures.cases.items()}
        result = {"seal_sha256": SEAL, "source_sha256": bridge.runtime_hashes(repo), "fixtures": {
            "cases": cases, "shifts": shifts, "register_originals": fixtures.originals,
            "queue": fixtures.pending, "fixture_limits": limits,
        }, "arms": {}}
        for arm in ARMS:
            with (bridge.process(repo, workspace, his, arm, purpose="read") as (origin, code, _, pid, trace),
                  closing(bridge.client(origin, code)) as api):
                result["arms"][arm] = {"process_restarted": pid != initial_pid,
                                       "direct": direct_checks(bridge, api, fixtures, shifts),
                                       "rows": read_rows(exam, bridge, api, trace, fixtures, shifts)}
                if browser_plan and arm == browser_plan["arm"]:
                    result["browser"] = read_browser(bridge, browser_plan, exam, fixtures, shifts, origin, code)
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--exam", type=Path, default=HERE / "frozen-exam.json")
    parser.add_argument("--browser-plan", type=Path, default=HERE / "browser-plan.json")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--support", type=Path, default=HERE.parent / "independent")
    args = parser.parse_args()
    sys.path.insert(0, str(args.support.resolve()))
    bridge = importlib.import_module("replay")
    browser_plan = None
    if not args.no_browser:
        content = args.browser_plan.read_bytes()
        if hashlib.sha256(content).hexdigest() != BROWSER_SEAL:
            raise ValueError("Browser plan changed after sealing")
        browser_plan = json.loads(content)
    result = run(bridge, load_exam(args.exam), browser_plan, args.repo.resolve())
    args.report.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
