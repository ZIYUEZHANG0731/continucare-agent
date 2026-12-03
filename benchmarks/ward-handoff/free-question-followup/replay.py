"""Replay the frozen free-text exam through a local ordinary hospital terminal."""

import argparse
import functools
import hashlib
import importlib
import importlib.util
import json
import sqlite3
import sys
from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from urllib.parse import urlsplit

from grade import grade, summarize

HERE = Path(__file__).resolve().parent
SEAL = "0ed2018377c0f57a5fc5f64eb2e260b17d4bf3c510da3fc56f73eea8883587ce"
SHIFT = "/api/terminal/shift-window"
TABLES = (
    "visit_staffing", "visits", "hospital_plan_sources", "hospital_followup_scope", "staff_roles",
    "followup_staff_transfers", "followup_handoff_signatures", "followup_cadences", "followup_cadence_tasks", "followup_cadence_slots",
    "followup_cadence_pending_slots", "access_events",
)
IN_QUESTION = ContextVar("free_exam_question", default=False)

sys.path.append(str(HERE.parent / "independent"))
bridge_spec = importlib.util.spec_from_file_location("ward_eval_bridge", HERE.parent / "independent" / "replay.py")
bridge = importlib.util.module_from_spec(bridge_spec)
bridge_spec.loader.exec_module(bridge)
sys.path.append(str(HERE.parent / "independent-round4"))
support = importlib.import_module("replay_round4")


def at(exam, clock):
    return datetime.fromisoformat(f"{exam['day']}T{clock}:00+08:00")


def window(exam):
    return dict(zip(("start", "end"), [exam["day"] + "T" + time for time in exam["shift"]]))


def snapshot(database):
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db, db:
        return {table: sorted(map(repr, db.execute(f"SELECT * FROM {table}"))) for table in TABLES}


def calls_since(trace, offset):
    with trace.open("rb") as stream:
        stream.seek(offset)
        return [json.loads(line) for line in stream]


def record(trace, entry):
    with trace.open("a") as stream:
        stream.write(json.dumps(entry) + "\n")


def worker(args):
    from continucare_v2 import pilot, pilot_cadence, pilot_store

    original_app = pilot.create_pilot_app
    original_tx = pilot_store.PilotStore.tx
    mutations = {sqlite3.SQLITE_INSERT: "insert", sqlite3.SQLITE_UPDATE: "update", sqlite3.SQLITE_DELETE: "delete"}

    def inspect_sql(action, table, *_):
        if action in mutations:
            record(args.trace, {"write_attempt": "sqlite", "action": mutations[action], "table": table})
        return sqlite3.SQLITE_OK

    @functools.wraps(original_tx)
    @contextmanager
    def tx(*positional, **keywords):
        with original_tx(*positional, **keywords) as db:
            if IN_QUESTION.get():
                db.set_authorizer(inspect_sql)
            yield db

    def observe_write(method):
        @functools.wraps(method)
        def call(*positional, **keywords):
            if IN_QUESTION.get():
                record(args.trace, {"write_attempt": "business_method", "action": method.__name__})
            return method(*positional, **keywords)

        return call

    @functools.wraps(original_app)
    def create_app(*positional, **keywords):
        app = original_app(*positional, **keywords)

        async def observed(scope, receive, send):
            tracked = scope.get("path") == bridge.QUESTION and scope.get("method") == "POST"
            state = IN_QUESTION.set(tracked)
            try:
                await app(scope, receive, send)
            finally:
                IN_QUESTION.reset(state)

        return observed

    pilot_store.PilotStore.tx = tx
    pilot_store.PilotStore.terminal_reassign = observe_write(pilot_store.PilotStore.terminal_reassign)
    pilot_cadence.FollowupCadence.act = observe_write(pilot_cadence.FollowupCadence.act)
    pilot.create_pilot_app = create_app
    bridge.worker(args)


def seed(exam, repo, workspace, origin, code, clock):
    fixtures = bridge.Fixtures({}, origin, code, clock, workspace / "cases.sqlite", repo)
    with closing(fixtures.terminal) as office:
        for patient in exam["patients"]:
            key = patient["key"]
            case = {"subject": "SYN-FREE-" + key.replace("_", "-"), "label": patient["label"]}
            case["doctor"] = fixtures.staff("doctor", f"合成值班医师 {key}", case)
            case["nurse"] = fixtures.staff("nurse", patient["previous"], case)
            with closing(bridge.client(origin, case["doctor"]["access_code"])) as doctor:
                subject = {"subject": case["subject"]}
                preview = bridge.get_json(doctor.post("/api/hospital/preview", json=subject))
                published = bridge.get_json(doctor.post("/api/hospital/publish", json={
                    **subject, "fingerprint": preview["fingerprint"], "kind": "check-appointment",
                    "instruction": "合成随访，请按预约到诊。", "contact": "010-55550123",
                    "request_id": bridge.identity(f"free-text/visit/{key}"), "nurse": case["nurse"]["id"],
                }), (201,))
            case["id"] = published["id"]
            fixtures.cases[key] = case
            transfer_at = at(exam, patient["handoff"])
            fixtures.transfer(f"free-text/{key}", case, "nurse", patient["previous"], patient["current"],
                              transfer_at.isoformat())
            case["nurse"] = fixtures.accounts[patient["current"]]
            if patient["eligible_successor"]:
                fixtures.staff("nurse", f"合成备岗护士 {key}", case)
            else:
                prior = fixtures.accounts[patient["previous"]]["id"]
                bridge.get_json(office.post("/api/terminal/scope", json={"account": prior,
                                                                        "subject": case["subject"], "label": ""}))
            cutoff = at(exam, patient["cutoff"])
            schedule = {"revision": "1", "schedule": "0", "enabled": "1", "starts": exam["day"],
                        "ends": exam["day"], "repeat": "daily", "threshold": "2"}
            for field, offset in (("prompt", 20), ("reminder", 10), ("cutoff", 0)):
                schedule[field] = (cutoff - timedelta(minutes=offset)).strftime("%H:%M")
            case["cadence"] = f"/api/visits/{case['id']}/cadence"
            with closing(bridge.client(origin, case["doctor"]["access_code"])) as doctor:
                bridge.get_json(doctor.post(case["cadence"], json=schedule))

        observation = at(exam, exam["observed"])
        clock.write_text(observation.isoformat())
        support.runtime_call(fixtures, """
from datetime import datetime
from pathlib import Path
from sys import argv
from continucare_v2.pilot_cadence import FollowupCadence
from continucare_v2.pilot_store import PilotStore
FollowupCadence(PilotStore(Path(argv[1]))).tick(now=datetime.fromisoformat(argv[2]))
""", fixtures.database, observation.isoformat())

        for patient in exam["patients"]:
            key = patient["key"]
            case = fixtures.cases[key]
            nurse_account = case["nurse"]
            route = case["cadence"]
            with closing(bridge.client(origin, nurse_account["access_code"])) as nurse:
                def contact(route=route):
                    [task] = [item for item in bridge.get_json(nurse.get(route))["tasks"] if item["kind"] == "contact"]
                    return task

                task = contact()
                assert not task["closed_at"]
                if patient["closed"]:
                    for outcome in ("reached", "contacted"):
                        bridge.get_json(nurse.post(route + "/action", json={
                            "task": task["id"], "basis": task["basis"], "outcome": outcome, "message": "", "staff_note": "",
                            "request_id": bridge.identity(f"free-text/{key}/{outcome}"),
                        }))
                        task = contact()
                assert bool(task["closed_at"]) == patient["closed"]
                fixtures.pending[key] = {"id": task["id"], "closed": bool(task["closed_at"])}
            if not patient["incumbent_available"]:
                bridge.get_json(office.post("/api/terminal/revoke", json={"account": nurse_account["id"]}))
    return fixtures


def controls(exam, fixtures, api):
    with closing(sqlite3.connect(fixtures.database.as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("SELECT kind FROM staff_roles WHERE account_id=?", (api.account,)).fetchone() == ("terminal",)
        assert db.execute("SELECT count(DISTINCT namespace), count(DISTINCT visit_id) FROM hospital_plan_sources"
                          ).fetchone() == (1, len(exam["patients"]))
    rows = bridge.get_json(api.get(bridge.REGISTER, params=window(exam)))["entries"]
    originals = {row["request_id"]: row for row in rows}
    queue = {row["id"]: row for row in bridge.get_json(api.get(SHIFT, params=window(exam)))["cases"]}
    all_cases = {}
    for patient in exam["patients"]:
        key = patient["key"]
        visit = fixtures.cases[key]["id"]
        saved = fixtures.originals[f"free-text/{key}"]
        original = originals[saved["request_id"]]
        fields = ("visit_id", "role", "previous_owner", "previous_owner_label", "new_owner", "new_owner_label")
        assert all(original[field] == saved[field] for field in fields)
        assert datetime.fromisoformat(original["assigned_at"]) == at(exam, patient["handoff"])
        work = queue.get(visit)
        if patient["closed"]:
            assert work is None and fixtures.pending[key]["closed"]
        else:
            assert work["nurse_available"] == patient["incumbent_available"]
            assert work["eligible_successor"] == patient["eligible_successor"]
            assert any(event["kind"] == "open_contact" and datetime.fromisoformat(event["at"]) == at(exam, patient["cutoff"])
                       for event in work["events"])
        all_cases[key] = {"visit": visit, "original": {field: original[field] for field in (
            "request_id", "assigned_at", *fields)}, "work": work}
    assert len(originals) == len(exam["patients"])
    assert len(queue) == sum(not patient["closed"] for patient in exam["patients"])
    return all_cases


def payload(exam, case, controls):
    question = case["prompt"]
    for key, registered in controls.items():
        question = question.replace("{{" + key + "}}", registered["visit"][:12].upper())
    values = {"question": question}
    if case["selected"]:
        values["visit"] = controls[case["selected"]]["visit"][:12].upper()
    if case["window"]:
        values.update(window(exam))
    return values


def exercise(fixture, origin, code, trace, values):
    with closing(bridge.client(origin, code)) as api:
        before = snapshot(fixture.database)
        offset = trace.stat().st_size
        started = perf_counter()
        try:
            result = support.reply(api.post(bridge.QUESTION, json=values))
        except bridge.httpx.TransportError as error:
            result = {"http": None, "body": None, "transport_error": type(error).__name__}
        elapsed = round((perf_counter() - started) * 1000, 1)
    return {**result, "request": values, "elapsed_ms": elapsed,
            "trace": calls_since(trace, offset), "state_unchanged": before == snapshot(fixture.database)}


def browser(fixture, origin, code, trace, values):
    from playwright.sync_api import expect, sync_playwright

    with (sync_playwright() as playwright, playwright.chromium.launch(timeout=12000) as chromium,
          chromium.new_context(timezone_id="Asia/Shanghai") as context):
        page = context.new_page()
        page.set_default_timeout(12000)
        page.goto(origin + "/preparation")
        page.get_by_label("访问码", exact=True).fill(code)
        page.get_by_role("button", name="进入工作区", exact=True).click()
        expect(page.get_by_role("heading", name="医院随访终端", exact=True)).to_be_visible()
        requests = []
        page.on("request", lambda req: requests.append([req.method, urlsplit(req.url).path]))
        before = snapshot(fixture.database)
        offset = trace.stat().st_size
        panel = page.locator("#terminal-handoff-register")
        panel.get_by_text("交班原件与助手", exact=True).click()
        for key, value in values.items():
            panel.locator(f"#handoff-ledger-{key}").fill(value)
        region = panel.get_by_role("region", name="交班核对结果")
        expect(region).to_be_empty()
        before_click = list(requests)
        with page.expect_response("**" + bridge.QUESTION) as exchange:
            panel.get_by_role("button", name="问交班助手", exact=True).click()
        response = exchange.value
        body = response.json()
        expect(region.get_by_role("heading", name="助手核对结果")).to_be_visible()
        visible = region.inner_text()
        visible_times = region.locator("time").evaluate_all("(elements) => elements.map(node => node.dateTime)")
        request = response.request.post_data_json
    return {"http": response.status, "request": request, "body": body, "visible": visible,
            "visible_times": visible_times, "trace": calls_since(trace, offset),
            "state_unchanged": before == snapshot(fixture.database),
            "browser_flow_complete": request == values and not any(method == "POST" for method, _ in before_click)
            and [path for method, path in requests if method != "GET"] == [bridge.QUESTION],
            "client_write_requests": [path for method, path in requests if method != "GET" and path != bridge.QUESTION]}


def evaluate(args):
    data = args.exam.read_bytes()
    if hashlib.sha256(data).hexdigest() != SEAL:
        raise ValueError("Independent exam seal differs")
    exam = json.loads(data)
    if args.report.exists():
        raise ValueError("Use a fresh observation file")
    repo = args.repo.resolve()
    with TemporaryDirectory(prefix="cc-free-exam-") as temporary, bridge.hospital() as his:
        workspace = Path(temporary)
        (workspace / "clock").write_text(at(exam, "07:30").isoformat())
        bridge.HERE = HERE
        with bridge.process(repo, workspace, his, "learned", initialize=True) as (origin, code, clock, _, trace):
            fixture = seed(exam, repo, workspace, origin, code, clock)
            with closing(bridge.client(origin, code)) as terminal:
                proof = controls(exam, fixture, terminal)
            rows = [dict(id=case["id"], **exercise(fixture, origin, code, trace, payload(exam, case, proof)))
                    for case in exam["cases"]]
            browser_case = next(case for case in exam["cases"] if case["id"] == exam["browser_case"])
            browser_row = dict(id=browser_case["id"], **browser(fixture, origin, code, trace,
                                                              payload(exam, browser_case, proof)))
    grades = [grade(case, row, proof) for case, row in zip(exam["cases"], rows)]
    browser_grade = grade(browser_case, browser_row, proof)
    harness_hashes = {filename: hashlib.sha256((HERE / filename).read_bytes()).hexdigest()
                      for filename in ("replay.py", "grade.py")}
    report = {"seal_sha256": SEAL, "freeze": args.freeze, "runtime_sha256": bridge.runtime_hashes(repo),
              "harness_sha256": harness_hashes,
              "entry": bridge.QUESTION, "actor_role": "terminal", "observation": at(exam, exam["observed"]).isoformat(),
              "controls": proof, "scores": summarize(grades), "grades": grades,
              "observations": rows, "browser_grade": browser_grade, "browser_observation": browser_row}
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({"scores": report["scores"], "browser_case": browser_grade["id"],
                      "browser_flow_complete": browser_row["browser_flow_complete"],
                      "browser_answer_pass": browser_grade["pass"]}, ensure_ascii=False))


if __name__ == "__main__":
    if sys.argv[1:2] == ["_worker"]:
        worker(bridge.parse())
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--repo", type=Path, required=True)
        parser.add_argument("--freeze", required=True, help="Commit or frozen snapshot identifier")
        parser.add_argument("--exam", type=Path, default=HERE / "frozen-exam.json")
        parser.add_argument("--report", type=Path, required=True)
        evaluate(parser.parse_args())
