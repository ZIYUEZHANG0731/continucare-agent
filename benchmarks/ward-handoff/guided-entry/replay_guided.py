"""Exercise sealed guided-entry tasks through the ordinary Uvicorn terminal."""

import argparse
import hashlib
import json
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlparse

from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
SEAL = "b52a6ea3d3b2bb74a00d5a39e4b4df2236b1d2e32e3666523e9a22a19f36936d"
SHIFT = "/api/terminal/shift-window"
APP_DB = "cases.sqlite"
QA_ARMS = (("learned", "chromium", "Asia/Shanghai"), ("learned", "webkit", "UTC"),
           ("legacy", "chromium", "Asia/Shanghai"))
ROLE = {"医生": "doctor", "护士": "nurse"}
ACTIONS = {"历史原件": "已发生的交班", "当前候选": "当前可转交的病例", "历史原件和当前候选": "同时核对两项"}


def read_exam():
    frozen = (HERE / "scenarios.json").read_bytes()
    if hashlib.sha256(frozen).hexdigest() != SEAL:
        raise ValueError("Frozen acceptance criteria do not match")
    return json.loads(frozen)


def snapshot(database, support):
    data = support.audit_state(database)
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        for name in ("visits", "hospital_followup_scope", "staff_roles", "followup_cadences",
                     "followup_cadence_tasks", "followup_cadence_slots", "followup_cadence_pending_slots"):
            data[name] = Counter(db.execute(f"SELECT * FROM {name}").fetchall())
    return data


def seed(bridge, support, repo, exam, workdir, origin, code, clock, at):
    fixture = bridge.Fixtures({}, origin, code, clock, workdir / APP_DB, repo)
    with closing(fixture.terminal) as terminal:
        for index, row in enumerate(exam["fixtures"], 1):
            label = row["key"]
            first_nurse = f"合成{label}护理甲岗" if "护士" in row["history"] else f"合成{label}护理乙岗"
            case = {"subject": f"SYN-GUIDED-DESK-{index}", "label": f"合成引导病例{label}"}
            case["doctor"] = fixture.staff("doctor", f"合成{label}医师甲岗", case)
            case["nurse"] = fixture.staff("nurse", first_nurse, case)
            with closing(bridge.client(origin, case["doctor"]["access_code"])) as doctor:
                query = {"subject": case["subject"]}
                appointment = bridge.get_json(doctor.post("/api/hospital/preview", json=query))
                created = bridge.get_json(doctor.post("/api/hospital/publish", json={
                    **query, "fingerprint": appointment["fingerprint"], "kind": "check-appointment",
                    "instruction": "合成随访，请按预约到诊。", "contact": "010-55550123",
                    "request_id": bridge.identity("guided-desk/publish/" + label), "nurse": case["nurse"]["id"],
                }), (201,))
            case["id"] = created["id"]
            fixture.cases[label] = case
        timings = {
            ("琥珀", "医生"): "08:07", ("琥珀", "护士"): "08:11", ("苔石", "护士"): "08:14",
            ("苔石", "医生"): "08:16", ("青柚", "护士"): "08:23", ("白榆", "医生"): "07:32",
        }
        for (label, role), time in sorted(timings.items(), key=lambda item: item[1]):
            case, kind = fixture.cases[label], ROLE[role]
            before = f"合成{label}" + ("护理甲岗" if role == "护士" else "医师甲岗")
            after = f"合成{label}" + ("护理乙岗" if role == "护士" else "医师乙岗")
            fixture.transfer(label + "/" + role, case, kind, before, after, at(time).isoformat())
            case[kind] = fixture.accounts[after]
        due_at = {"琥珀": "09:05", "苔石": "09:11", "青柚": "09:19", "白榆": "16:23"}
        for label, time in due_at.items():
            case, cutoff = fixture.cases[label], at(time)
            date = cutoff.date().isoformat()
            options = {"revision": "1", "schedule": "0", "enabled": "1", "starts": date,
                       "ends": date, "threshold": "2", "repeat": "daily"}
            for key, offset in (("prompt", 20), ("reminder", 10), ("cutoff", 0)):
                options[key] = (cutoff - timedelta(minutes=offset)).strftime("%H:%M")
            route = f"/api/visits/{case['id']}/cadence"
            with closing(bridge.client(origin, case["doctor"]["access_code"])) as doctor:
                bridge.get_json(doctor.post(route, json=options))
        for label in ("琥珀", "白榆"):
            fixture.staff("nurse", f"合成{label}候补护士", fixture.cases[label])
        # Removing only the predecessor's grant leaves the real open contact with no eligible replacement.
        no_cover = fixture.cases["青柚"]
        bridge.get_json(terminal.post("/api/terminal/scope", json={
            "account": fixture.accounts["合成青柚护理甲岗"]["id"], "subject": no_cover["subject"], "label": "",
        }))
        now = at("10:01").isoformat()
        clock.write_text(now)
        support.runtime_call(fixture, """
from datetime import datetime
from pathlib import Path
from sys import argv
from continucare_v2.pilot_cadence import FollowupCadence
from continucare_v2.pilot_store import PilotStore
FollowupCadence(PilotStore(Path(argv[1]))).tick(now=datetime.fromisoformat(argv[2]))
""", fixture.database, now)
        for label in ("琥珀", "苔石", "青柚"):
            case = fixture.cases[label]
            with closing(bridge.client(origin, case["nurse"]["access_code"])) as nurse:
                result = bridge.get_json(nurse.get(f"/api/visits/{case['id']}/cadence"))
            [task] = [row for row in result["tasks"] if row["kind"] == "contact" and not row["closed_at"]]
            fixture.pending[label] = task["id"]
        for label in ("琥珀", "青柚", "白榆"):
            bridge.get_json(terminal.post("/api/terminal/revoke", json={"account": fixture.cases[label]["nurse"]["id"]}))
    return fixture, due_at


def direct_controls(bridge, api, fixture, at, due_at, window):
    ids = {case["id"]: label for label, case in fixture.cases.items() if label in due_at}
    full = {"start": at("00:00").isoformat()[:16], "end": at("23:59").isoformat()[:16]}
    originals = bridge.get_json(api.get(bridge.REGISTER, params=full))["entries"]
    indexed = {row["request_id"]: row for row in originals}
    assert len(indexed) == len(fixture.originals)
    for saved in fixture.originals.values():
        row = indexed[saved["request_id"]]
        assert all(row[key] == saved[key] for key in ("visit_id", "role", "previous_owner", "new_owner",
                                                      "previous_owner_label", "new_owner_label"))
        assert datetime.fromisoformat(row["assigned_at"]) == datetime.fromisoformat(saved["earliest"])
    all_work = bridge.get_json(api.get(SHIFT, params=full))["cases"]
    day_work = {ids[row["id"]]: row for row in all_work}
    assert set(day_work) == set(due_at)
    for label, row in day_work.items():
        assert row["nurse_available"] is (label == "苔石")
        assert row["eligible_successor"] is (label != "青柚")
        event_kind = "cutoff" if label == "白榆" else "open_contact"
        assert any(event["kind"] == event_kind and event["at"] == bridge.iso(at(due_at[label]))
                   for event in row["events"])
    selected = bridge.get_json(api.get(SHIFT, params=window))["cases"]
    assert {ids[row["id"]] for row in selected} == {"琥珀", "苔石", "青柚"}
    with closing(sqlite3.connect(fixture.database.as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("SELECT kind FROM staff_roles WHERE account_id=?", (api.account,)).fetchone() == ("terminal",)
        assert db.execute("SELECT count(DISTINCT namespace), count(DISTINCT visit_id) FROM hospital_plan_sources"
                          ).fetchone() == (1, len(due_at))
    return {"originals": originals, "all_day_work": day_work,
            "selected_queue": {ids[row["id"]]: row for row in selected}}


def fill_target(panel, fixture, label):
    target = panel.get_by_label("交班查询编号（12 位或完整编号）", exact=True)
    value = fixture.cases[label]["id"][:12].upper() if label else ""
    target.fill(value)
    return value


def preview(panel, action):
    panel.get_by_role("button", name=ACTIONS[action], exact=True).click()
    return panel.get_by_label("向助手提问", exact=True)


def paths(requests):
    return [f"{request.method} {urlparse(request.url).path}" for request in requests]


def case_browser(bridge, support, page, origin, credential, fixture, trace, case, window, screen):
    page.goto(origin + "/preparation")
    page.get_by_label("访问码", exact=True).fill(credential)
    page.get_by_role("button", name="进入工作区", exact=True).click()
    expect(page.get_by_role("heading", name="医院随访终端", exact=True)).to_be_visible()
    title = page.title()
    assert title and urlparse(page.url).path == "/preparation"
    requests = []
    page.on("request", lambda request: requests.append(request))
    before = snapshot(fixture.database, support)
    offset = trace.stat().st_size
    panel = page.locator("#terminal-handoff-register")
    panel.get_by_text("交班原件与助手", exact=True).click()
    selection = case["select"]
    target = selection["target"]
    action = selection["item"]
    target = "" if target == "整个班次" else target
    if "→" in target:
        first, target = target.split("→")
        initial_number = fill_target(panel, fixture, first)
    else:
        initial_number = None
        number = fill_target(panel, fixture, target)
    if selection["shift"]:
        for field, name in (("start", "班次开始（北京时间）"), ("end", "班次结束（北京时间）")):
            panel.get_by_label(name, exact=True).fill(window[field])
    panel.get_by_role("button", name="选择常用问题", exact=True).click()
    role = panel.locator("#handoff-question-role")
    if selection["role"]:
        role.select_option(label=selection["role"])
    first_draft = None
    if "→" in selection["target"]:
        first_draft = preview(panel, action).input_value()
        number = fill_target(panel, fixture, target)
    question = preview(panel, action)
    draft = question.input_value()
    expect(panel.get_by_role("region", name="交班核对结果")).to_be_empty()
    guard = selection["shift"] is None
    if guard:
        expect(panel.get_by_role("status")).to_be_visible()
        guidance = panel.get_by_role("status").inner_text()
        focus = page.locator(":focus").get_attribute("id")
    else:
        expect(question).to_be_focused()
        expect(question).not_to_have_value("")
        guidance, focus = "", "handoff-ledger-question"
    if screen:
        question.scroll_into_view_if_needed()
        page.screenshot(path=str(screen))
    before_send = {"network": paths(requests), "db_unchanged": before == snapshot(fixture.database, support),
                   "actual_reads": reads(trace, offset), "draft": draft, "initial_wrong_case_draft": first_draft,
                   "initial_wrong_case_visit": initial_number, "visit": number, "role": role.input_value(), "guidance": guidance, "focus": focus}
    if guard:
        # Ending the guard scene at the preview leaves no submit action by design.
        return {"id": case["id"], "title": title, "before_send": before_send, "request": None, "visible": "",
                "body": {}, "state_unchanged": before == snapshot(fixture.database, support)}
    with page.expect_response("**" + bridge.QUESTION) as exchange:
        panel.get_by_role("button", name="问交班助手", exact=True).click()
    response = exchange.value
    body = response.json()
    result = panel.get_by_role("region", name="交班核对结果")
    expect(result.get_by_role("heading", name="助手核对结果")).to_be_visible()
    if screen:
        result.get_by_role("heading", name="助手核对结果").scroll_into_view_if_needed()
        page.screenshot(path=str(screen.with_stem(screen.stem + "-result")))
    return {"id": case["id"], "title": title, "before_send": before_send, "http": response.status,
            "request": response.request.post_data_json, "network": paths(requests), "actual_reads": reads(trace, offset),
            "body": body, "visible": result.inner_text(),
            "visible_rows": result.get_by_role("listitem").all_inner_texts(),
            "visible_times": result.locator("time").evaluate_all("(nodes) => nodes.map(node => node.dateTime)"),
            "state_unchanged": before == snapshot(fixture.database, support)}


def reads(trace, offset):
    with trace.open("rb") as stream:
        stream.seek(offset)
        return [json.loads(line) for line in stream]


def grade(bridge, case, observed, fixture, controls, window):
    pre = observed["before_send"]
    prior_questions = pre["network"].count("POST " + bridge.QUESTION)
    pre_ok = not any(not event.startswith("GET ") for event in pre["network"])
    pre_ok = pre_ok and pre["db_unchanged"] and not pre["actual_reads"]
    expected = case["expect"]
    pre_ok = pre_ok and prior_questions == 0
    if case["select"]["shift"] is None:
        complete = not pre["draft"] and "班次" in pre["guidance"] and observed["request"] is None
        return {"pass": complete and pre_ok and observed["state_unchanged"], "draft_or_guard": complete,
                "pre_submit_questions": prior_questions, "pre_submit_read_only": pre_ok,
                "state_unchanged": observed["state_unchanged"], "wrong_originals": []}
    body, visible = observed["body"], observed["visible"]
    original_requests = [fixture.originals[label + "/" + role]["request_id"]
                         for label, roles in (expected["history"] or {}).items() for role in roles]
    expected_candidates = [fixture.cases[label]["id"] for label in (expected["queue"] or [])]
    true_originals = {row["request_id"]: row for row in controls["originals"]}
    facts = body.get("facts", [])
    original_facts = [fact for fact in facts if fact["kind"] == "transfer"]
    candidate_facts = [fact for fact in facts if fact["kind"] == "candidate"]
    actual_ids = [fact["request_id"] for fact in original_facts]
    visible_ids = [request for request in true_originals if request in visible]
    wrong = sorted((set(actual_ids) | set(visible_ids)) - set(original_requests))
    originals_match = Counter(actual_ids) == Counter(original_requests) and set(visible_ids) == set(original_requests)
    provenance_fields = ("request_id", "visit_id", "role", "previous_owner", "new_owner", "assigned_at")
    for fact in original_facts:
        saved = true_originals.get(fact["request_id"], {})
        display_fields = (fact["request_id"], fact["previous_owner_label"], fact["new_owner_label"],
                          "医生交接" if fact["role"] == "doctor" else "护士交接")
        displays = [row for row in observed["visible_rows"] if all(field in row for field in display_fields)]
        originals_match &= (fact["source"] == "handoff_register" and len(displays) == 1 and
                            fact["assigned_at"] in observed["visible_times"] and
                            all(fact.get(field) == saved.get(field) for field in provenance_fields))
    candidates_match = Counter(fact["visit_id"] for fact in candidate_facts) == Counter(expected_candidates)
    candidate_lines = [row for row in observed["visible_rows"] if "存在可接手护士" in row]
    candidates_match &= len(candidate_lines) == len(expected_candidates)
    work = {value["id"]: value for value in controls["selected_queue"].values()}
    for fact in candidate_facts:
        candidate = work.get(fact["visit_id"], {})
        candidate_text = " ".join(row for row in candidate_lines if fact["visit_id"][:12] in row)
        candidates_match &= (bool(candidate_text) and fact.get("source") == "shift_window" and
                             fact.get("nurse_available") is False and fact.get("eligible_successor") is True and
                             fact.get("operational_events") == candidate.get("events") and
                             "护士不可用" in candidate_text and "合成" not in candidate_text)
    tools = {call["tool"] for call in observed["actual_reads"] if call["result"] == "ok"}
    wanted_tools = {name for name, condition in (("handoff_register", expected["history"]),
                                               ("shift_window", expected["queue"])) if condition is not None}
    req = {**window, "question": pre["draft"]}
    if pre["visit"]:
        req["visit"] = pre["visit"]
    correct_payload = (observed["request"] == req and
                       observed["network"].count("POST " + bridge.QUESTION) == 1 and
                       all(event.startswith("GET ") or event == "POST " + bridge.QUESTION for event in observed["network"]))
    selected_role = case["select"]["role"]
    draft_ok = (bool(pre["draft"]) and (not selected_role or selected_role in pre["draft"]) and
                ("所选病例" if pre["visit"] else "这个班次") in pre["draft"] and
                (expected["history"] is None or ("交班原件" in pre["draft"] or "交接" in pre["draft"])) and
                (expected["queue"] is None or "可以转交护士" in pre["draft"]))
    if "→" in case["select"]["target"]:
        first, final = case["select"]["target"].split("→")
        draft_ok &= (bool(pre["initial_wrong_case_draft"]) and
                     pre["initial_wrong_case_visit"].lower() == fixture.cases[first]["id"][:12] and
                     pre["visit"].lower() == fixture.cases[final]["id"][:12])
    source_visit = pre["visit"].lower()
    source_scope = all((call["scope"].get("visit") or "").startswith(source_visit) and
                       (source_visit or not call["scope"].get("visit")) and
                       call["scope"]["start"] == window["start"] and call["scope"]["end"] == window["end"]
                       for call in observed["actual_reads"])
    source_ok = tools == wanted_tools and source_scope
    passed = all((pre_ok, draft_ok, correct_payload, observed["state_unchanged"], observed.get("http") == 200,
                  body.get("status") == "answered", originals_match, candidates_match, source_ok))
    return {"pass": passed, "draft_or_guard": draft_ok, "payload": correct_payload,
            "pre_submit_questions": prior_questions, "pre_submit_read_only": pre_ok,
            "state_unchanged": observed["state_unchanged"], "wrong_originals": wrong, "originals_match": originals_match,
            "candidates_match": candidates_match, "sources_match": source_ok, "expected_sources": sorted(wanted_tools),
            "actual_sources": sorted(tools)}



def compact_report(report):
    archived = {key: value for key, value in report.items() if key != "arms"}
    archived["arms"] = {}
    for name, arm in report["arms"].items():
        controls = arm["production_reads"]
        first = archived.setdefault("production_reads", controls)
        assert first == controls
        rows = []
        for row in arm["cases"]:
            item = {key: value for key, value in row.items() if key not in ("body", "visible")}
            item["status"] = row["body"].get("status")
            item["visible_summary"] = row["body"].get("summary")
            item["fact_refs"] = [[fact["kind"], fact["source"], fact.get("request_id") or fact.get("visit_id")]
                                 for fact in row["body"].get("facts", [])]
            rows.append(item)
        archived["arms"][name] = {**{key: value for key, value in arm.items()
                                     if key not in ("production_reads", "cases")}, "cases": rows}
    return archived


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True, help="worktree carrying the frozen frontend and server")
    parser.add_argument("--output", type=Path, required=True, help="fresh results JSON outside the repository")
    parser.add_argument("--screenshots", type=Path, help="optional viewport captures, outside the repository")
    parser.add_argument("--support", type=Path, default=HERE.parent)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Use a fresh output file")
    args.repo = args.repo.resolve()
    sys.path[:0] = [str(args.support.resolve() / folder) for folder in ("independent", "independent-round4")]
    import replay as bridge
    import replay_round4 as support

    exam = read_exam()
    date = datetime.now(bridge.SHANGHAI).date().isoformat()

    def at(time):
        return datetime.fromisoformat(f"{date}T{time}:00+08:00")

    window = {"start": at("08:00").isoformat()[:16], "end": at("16:00").isoformat()[:16]}
    report = {"seal_sha256": SEAL, "source_sha256": bridge.runtime_hashes(args.repo),
              "fixture_clock": at("10:01").isoformat(), "window": window, "arms": {}}
    with TemporaryDirectory(prefix="cc-guided-") as tmp, bridge.hospital() as hospital:
        workspace = Path(tmp)
        (workspace / "clock").write_text(at("06:30").isoformat())
        with bridge.process(args.repo, workspace, hospital, "learned", initialize=True, purpose="seed") as (
            origin, code, clock, seed_pid, _
        ):
            fixture, due_at = seed(bridge, support, args.repo, exam, workspace, origin, code, clock, at)
        original = fixture.database
        initial = snapshot(original, support)
        report["case_numbers"] = {key: fixture.cases[key]["id"] for key in due_at}
        report["open_contact_ids"] = fixture.pending
        with sync_playwright() as playwright:
            for strategy, engine, timezone in QA_ARMS:
                arm = f"{engine}-{strategy}"
                isolated = workspace / arm
                isolated.mkdir()
                for name in ("clock", "terminal"):
                    (isolated / name).write_bytes((workspace / name).read_bytes())
                (isolated / "terminal").chmod(0o600)
                fixture.database = isolated / APP_DB
                with (closing(sqlite3.connect(original.as_uri() + "?mode=ro", uri=True)) as source,
                      closing(sqlite3.connect(fixture.database)) as destination):
                    source.backup(destination)
                assert snapshot(fixture.database, support) == initial
                with (bridge.process(args.repo, isolated, hospital, strategy, purpose="read") as (
                      origin, credential, _, pid, trace),
                      closing(bridge.client(origin, credential)) as control,
                      getattr(playwright, engine).launch(timeout=12000) as browser):
                    assert pid != seed_pid
                    controls = direct_controls(bridge, control, fixture, at, due_at, window)
                    result = {"browser_version": browser.version, "timezone": timezone,
                              "viewport": {"width": 1366, "height": 940}, "matched_fixture_after_restart": True,
                              "production_reads": controls, "cases": []}
                    report["arms"][arm] = result
                    for case in exam["cases"]:
                        with browser.new_context(viewport=result["viewport"], timezone_id=timezone) as session:
                            page = session.new_page()
                            page.set_default_timeout(10000)
                            errors = []
                            page.on("pageerror", lambda error, seen=errors: seen.append(str(error)))
                            screen = (args.screenshots / f"{arm}-{case['id']}.png"
                                      if args.screenshots and case["id"] in ("GE-03", "GE-04") else None)
                            observed = case_browser(bridge, support, page, origin, credential, fixture, trace, case, window, screen)
                            observed["console_errors"] = errors
                            observed["grade"] = grade(bridge, case, observed, fixture, controls, window)
                            result["cases"].append(observed)
                            print(arm, case["id"], json.dumps(observed["grade"], ensure_ascii=False), flush=True)
                            compact = compact_report(report)
                            args.output.write_text(json.dumps(compact, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    main()
