"""Replay the sealed second-round ward handoff exam against a local checkout."""

import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent
FROZEN_SHA256 = "f1ee0465361c5e69f36a5eda228382ea737fee2cf09538eb27e82070efa77597"
ENDPOINT = "/api/terminal/handoff-question"


def load_prior_replay():
    path = HERE.parents[1] / "independent" / "replay.py"
    spec = spec_from_file_location("prior_replay", path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write_json(path, value):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write("\n")


def supplied_scope(row, cases, shift):
    scope = {"visit": cases["selected"]["visit"], **shift}
    override = row.get("request_override")
    if override == "omit selected case ID":
        scope.pop("visit")
    elif override == "omit shift or make it incomplete":
        scope.pop("end")
    return scope


def grade(prior, row, payload, body, status, cases, observed):
    scope = {field: payload.get(field, "") for field in ("visit", "start", "end")}
    result = prior.check(body, status, row, cases, scope)
    reads = [event for event in observed if event["type"] == "read"]
    result.update(
        observed_source_reads=[record["source"] for record in reads],
        observed_read_scope_matches=all(record["scope"] == scope for record in reads),
        declared_reads_match_observation=[record["source"] for record in reads] == result["tools"],
        business_write_attempts=sum(event["type"] == "business-write" for event in observed),
    )
    result["pass"] = (
        all(result[key] for key in (
            "source_match", "evidence_match", "scope_match", "competing_case_excluded",
            "observed_read_scope_matches", "declared_reads_match_observation",
        ))
        and result["business_write_attempts"] == 0
    )
    return result


def read_trace(path, start):
    with path.open("rb") as audit:
        audit.seek(start)
        return [json.loads(line) for line in audit]


def browser_replay(origin, login_code, cases, shift, rows, prior, trace_path):
    from playwright.sync_api import expect, sync_playwright

    selected = cases["selected"]
    competing = cases["competing"]
    results = []
    with (
        sync_playwright() as playwright,
        playwright.chromium.launch() as browser,
        browser.new_context() as context,
    ):
        desk = context.new_page()
        desk.goto(origin + "/preparation")
        desk.get_by_label("访问码", exact=True).fill(login_code)
        desk.get_by_role("button", name="进入工作区", exact=True).click()
        expect(desk.get_by_role("heading", name="医院随访终端")).to_be_visible()
        panel = desk.locator("#terminal-handoff-register")
        panel.get_by_text("交班原件与助手", exact=True).click()
        region = panel.get_by_role("region", name="交班核对结果")
        inputs = {
            "visit": panel.get_by_label("交班查询编号（12 位或完整编号）"),
            "start": panel.get_by_label("班次开始（北京时间）"),
            "end": panel.get_by_label("班次结束（北京时间）"),
        }
        for row in rows:
            supplied = supplied_scope(row, cases, shift)
            for key, control in inputs.items():
                control.fill(supplied.get(key, ""))
            panel.get_by_label("向助手提问").fill(row["question"])
            start = trace_path.stat().st_size
            with desk.expect_response("**" + ENDPOINT) as asked:
                panel.get_by_role("button", name="问交班助手").click()
            response = asked.value
            expect(region.get_by_role("heading", name="助手核对结果")).to_be_visible()
            result = grade(
                prior, row, supplied, response.json(), response.status, cases, read_trace(trace_path, start),
            )
            text = region.inner_text().casefold()
            selected_case_visible = selected["visit"][:12].casefold() in text
            selected_receipt_visible = selected["receipt"].casefold() in text
            competing_case_visible = any(value.casefold() in text for value in (
                competing["visit"][:12], competing["receipt"], "合成相邻病例",
            ))
            route = row["expected_route"]
            if route == "current_handoff_candidates":
                correct_display = selected_case_visible and not selected_receipt_visible
            elif route == "handoff_history":
                correct_display = selected_case_visible and selected_receipt_visible
            else:
                correct_display = not selected_case_visible and not selected_receipt_visible
            result.update(
                posted_scope_matches=response.request.post_data_json == {"question": row["question"], **supplied},
                selected_case_visible=selected_case_visible,
                selected_receipt_visible=selected_receipt_visible,
                competing_case_visible=competing_case_visible,
                display_matches_evidence=correct_display and not competing_case_visible,
            )
            result["pass"] = result["pass"] and result["posted_scope_matches"] and result["display_matches_evidence"]
            results.append(result)
        return {"version": browser.version, "rows": results}


def serve():
    import inspect
    import sqlite3
    from contextlib import contextmanager
    from functools import wraps

    from continucare_v2 import ward_handoff_skill as skill
    from continucare_v2.__main__ import main
    from continucare_v2.pilot_store import PilotStore

    watched_tables = frozenset(load_prior_replay().BUSINESS_STATE)
    audit_path = Path(os.environ["WARD_AUDIT_TRACE"])

    def audit(event):
        with audit_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(event) + "\n")

    def observe(source, original):
        signature = inspect.signature(original)

        @wraps(original)
        def read(*args, **kwargs):
            values = signature.bind(*args, **kwargs)
            values.apply_defaults()
            scope = {key: str(values.arguments.get(key) or "") for key in ("visit", "start", "end")}
            audit({"type": "read", "source": source, "scope": scope})
            return original(*args, **kwargs)

        return read

    def inspect_write(action, table, *_):
        if table in watched_tables and action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
            audit({"type": "business-write"})
        return sqlite3.SQLITE_OK

    original_tx = PilotStore.tx

    @contextmanager
    def track_writes(*args, **kwargs):
        with original_tx(*args, **kwargs) as database:
            database.set_authorizer(inspect_write)
            yield database

    for source in ("shift_window", "handoff_register"):
        method = "read_" + source
        setattr(skill, method, observe(source, getattr(skill, method)))
    PilotStore.tx = track_writes
    sys.argv.pop(1)
    main()


def run(checkout, rows, browser_ids):
    prior = load_prior_replay()
    with tempfile.TemporaryDirectory(prefix="ward-learning-http-") as directory:
        database = Path(directory) / "isolated.sqlite"
        trace_path = Path(directory) / "observed.jsonl"
        trace_path.touch()
        store, login_code, cases, shift = prior.seed(database)
        with socket.socket() as reserve:
            reserve.bind(("127.0.0.1", 0))
            port = reserve.getsockname()[1]
        origin = f"http://127.0.0.1:{port}"
        command = [
            sys.executable, "-P", "-B", str(Path(__file__).resolve()), "--serve",
            "--pilot", "--db", str(database), "--port", str(port),
        ]
        env = {key: value for key, value in os.environ.items() if key in {"PATH", "LANG", "LC_ALL"}}
        env.update(PYTHONPATH=str(checkout), WARD_AUDIT_TRACE=str(trace_path))
        process = subprocess.Popen(command, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        try:
            with httpx.Client(base_url=origin, headers={"Origin": origin}, trust_env=False) as client:
                for _ in range(100):
                    try:
                        client.get("/preparation").raise_for_status()
                        break
                    except httpx.TransportError:
                        if process.poll() is not None:
                            raise RuntimeError("Pilot exited during startup: " + process.stderr.read()) from None
                        time.sleep(0.1)
                else:
                    raise RuntimeError("Pilot did not listen over HTTP")
                client.post("/api/login", json={"code": login_code}).raise_for_status()
                before = prior.snapshot(store)
                report = []
                for row in rows:
                    supplied = supplied_scope(row, cases, shift)
                    start = trace_path.stat().st_size
                    response = client.post(ENDPOINT, json={"question": row["question"], **supplied})
                    result = grade(
                        prior, row, supplied, response.json(), response.status_code, cases,
                        read_trace(trace_path, start),
                    )
                    report.append(result)
                browser_rows = [row for row in rows if row["id"] in browser_ids]
                browser = browser_replay(origin, login_code, cases, shift, browser_rows, prior, trace_path) if browser_rows else None
                return report, browser, prior.snapshot(store) == before
        finally:
            process.terminate()
            try:
                process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--checkout", type=Path, default=Path.cwd())
    parser.add_argument("--public-feedback", type=Path)
    parser.add_argument("--browser", action="append", default=[], metavar="CASE_ID")
    outputs = parser.add_mutually_exclusive_group(required=True)
    outputs.add_argument("--output", type=Path)
    outputs.add_argument("--write-feedback", type=Path)
    args = parser.parse_args()

    checkout = args.checkout.resolve()
    sys.path.insert(0, str(checkout))
    frozen = (HERE / "frozen.json").read_bytes()
    assert sha256(frozen).hexdigest() == FROZEN_SHA256
    exam = json.loads(frozen)
    if args.write_feedback:
        write_json(args.write_feedback, {
            "version": 1,
            "observed": exam["observed"][0]["question"],
            "independent": exam["independent"][0]["question"],
            "source": "shift_window",
            "case": "open",
        })
        return

    rows = [row for group in ("observed", "independent", "controls") for row in exam[group]]
    if args.public_feedback:
        public = json.loads(args.public_feedback.read_text())
        if (public["source"], public.get("case", "open")) != ("shift_window", "open"):
            parser.error("public feedback must use the open-work fixture")
        rows.append({
            "id": "public-N02", "question": public["independent"],
            "expected_route": "current_handoff_candidates",
        })
    unknown = set(args.browser).difference(row["id"] for row in rows)
    if unknown:
        parser.error("unknown browser case identifiers: " + ", ".join(sorted(unknown)))
    results, browser, unchanged = run(checkout, rows, args.browser)
    asset = checkout / "continucare_v2/data/ward_question_routes.json"
    write_json(args.output, {
        "frozen_sha256": FROZEN_SHA256, "asset_sha256": sha256(asset.read_bytes()).hexdigest(),
        "http_path": ENDPOINT, "real_loopback_uvicorn": True, "business_state_unchanged": unchanged,
        "rows": results, "chromium": browser,
    })
    for row in results:
        print(row["id"], row["status"], row["observed_source_reads"], row["pass"])
    print("business_state_unchanged", unchanged)
    if browser:
        for row in browser["rows"]:
            print("chromium", browser["version"], row["id"], row["pass"])


if __name__ == "__main__":
    if sys.argv[1:2] == ["--serve"]:
        serve()
    else:
        main()
