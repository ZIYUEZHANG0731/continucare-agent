"""Run synthetic patient timeline tasks against the selected model over real HTTP."""

import argparse
import json
import os
import socket
import sqlite3
import sys
from collections import Counter
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Condition, Thread
from time import monotonic, sleep
from uuid import uuid4

import httpx
import uvicorn

from continucare_v2.alignment import CompatibleFocus
from continucare_v2.chat import ModelUnavailable
from continucare_v2.handoff_review import Planner
from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore
from continucare_v2.store import WorkflowError
from continucare_v2.timeline_workspace import OPTIONAL, PROMPT, REQUIRED

from .roster_burst import seed

REVIEW = "/api/terminal/tool-learning"
RULE = ("visit", "previous", "reports")
STATES = {"empty", "found", "corrected", "unavailable", "uncertain", "unresolved"}
TOOLS = frozenset(tool for goals in (REQUIRED, OPTIONAL) for tools in goals.values() for tool in tools)
TRAINING_CASES = 3
TRAINING = "training_visit"
BEFORE = "visit_before_approval"
AFTER = "visit_after_approval"
CORRECTED = "followup_corrected"
EMPTY = "followup_empty"


def tool_list(value: object, allowed: frozenset[str]) -> bool:
    return isinstance(value, list) and all(isinstance(tool, str) and tool in allowed for tool in value)


def safe_observations(prompt: str, value: object) -> bool:
    if prompt != PROMPT or not isinstance(value, dict) or set(value) != {"goal", "available", "required", "results"}:
        return False
    goal, results = value["goal"], value["results"]
    return (
        isinstance(goal, str) and goal in {"visit", "followup"}
        and tool_list(value["available"], TOOLS | {"finish"}) and tool_list(value["required"], TOOLS)
        and isinstance(results, list)
        and all(isinstance(step, dict) and set(step) == {"tool", "state"}
                and isinstance(step["tool"], str) and step["tool"] in TOOLS
                and isinstance(step["state"], str) and step["state"] in STATES for step in results)
    )


class MeteredPlanner:
    def __init__(self, model: CompatibleFocus, limit: int):
        self.model, self.limit = model, limit
        self.ready = Condition()
        self.counts: Counter[str] = Counter()
        self.selected: Counter[str] = Counter()
        self.pending = 0

    def complete_json(self, prompt: str, observations: object, *, timeout: float) -> dict[str, object]:
        if not safe_observations(prompt, observations):
            with self.ready:
                self.counts["input_rejected"] += 1
            raise ValueError("unexpected planner input")
        assert isinstance(observations, dict)
        with self.ready:
            if self.counts["sent"] >= self.limit:
                self.counts["budget_exhausted"] += 1
                raise ValueError("planner call budget reached")
            self.counts["sent"] += 1
            self.pending += 1
        started = monotonic()
        outcome = "provider_error"
        chosen = ""
        try:
            reply = self.model.complete_json(prompt, observations, timeout=timeout)
            tool = reply.get("tool")
            if set(reply) == {"tool"} and isinstance(tool, str) and tool in observations["available"]:
                outcome, chosen = "valid", tool
            else:
                outcome = "noncompliant"
            return reply
        except ModelUnavailable:
            outcome = "upstream_unavailable"
            raise
        except ValueError as error:
            if str(error) in {"model response schema", "model response too long"}:
                outcome = "noncompliant"
            raise
        finally:
            if monotonic() - started >= timeout:
                outcome = "deadline_reached"
            with self.ready:
                self.counts[outcome] += 1
                if outcome == "valid":
                    self.selected[chosen] += 1
                self.pending -= 1
                self.ready.notify_all()

    def report(self) -> dict:
        with self.ready:
            self.ready.wait_for(lambda: not self.pending, timeout=2)
            fields = ("sent", "valid", "noncompliant", "deadline_reached", "upstream_unavailable",
                      "provider_error", "input_rejected", "budget_exhausted")
            return {name: self.counts[name] for name in fields} | {
                "limit": self.limit, "unfinished": self.pending, "valid_tool_choices": dict(self.selected),
            }


class TimeoutPlanner:
    def complete_json(self, prompt: str, observations: object, *, timeout: float) -> dict[str, object]:
        raise TimeoutError("simulated model timeout")


@contextmanager
def serve(database: Path, planner: Planner | None, reviewer: Planner | None = None, *,
          interpreter: Planner | None = None) -> Iterator[str]:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        app = create_pilot_app(database, origin=origin, timeline_planner=planner, timeline_reviewer=reviewer,
                               timeline_interpreter=interpreter)
        config = uvicorn.Config(app, log_level="critical", access_log=False, ws="none")
        server = uvicorn.Server(config)
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            for _ in range(200):
                if server.started:
                    break
                if not thread.is_alive():
                    raise RuntimeError("loopback service exited")
                sleep(0.025)
            else:
                raise RuntimeError("loopback service readiness")
            yield origin
        finally:
            server.should_exit = True
            thread.join(8)
            if thread.is_alive():
                raise RuntimeError("loopback service did not stop")


@dataclass(frozen=True)
class Case:
    client: httpx.Client
    path: str
    original: str = ""
    correction: str = ""


def login(stack: ExitStack, origin: str, role: str, code: str) -> httpx.Client:
    client = stack.enter_context(httpx.Client(base_url=origin, headers={"Origin": origin}, trust_env=False, timeout=10))
    path = "/api/invite" if role == "patient" else "/api/login"
    client.post(path, json={"code": code}).raise_for_status()
    return client


def make_case(client: httpx.Client, visit: str, *, corrected: bool) -> Case:
    path = f"/api/visits/{visit}"
    if not corrected:
        return Case(client, path)
    original = "合成近况 " + uuid4().hex
    correction = "合成更正 " + uuid4().hex
    report = client.post(path + "/checkins", json={
        "revision": "1", "trend": "same", "body": original, "request_id": uuid4().hex,
    }).raise_for_status().json()
    client.post(path + "/checkins/amend", json={
        "checkin": report["id"], "previous": "", "trend": "same",
        "body": correction, "request_id": uuid4().hex,
    }).raise_for_status()
    return Case(client, path, original, correction)


def corrected_report(case: Case, steps: list, body: str) -> bool:
    reports = [step for step in steps if step["tool"] == "reports"]
    return (len(reports) == 1 and reports[0]["state"] == "corrected" and len(reports[0]["items"]) == 1
            and reports[0]["items"][0]["text"] == case.correction and case.original not in body)


def retry_training(case: Case, response: dict, counts: Counter[str], statuses: Counter[int]) -> bool:
    counts["eligible"] += 1
    try:
        receipt = next((offer.get("retry") for offer in response.get("offers", [])
                        if offer.get("failed") == "previous" and offer.get("tool") == "reports"), None)
        if not isinstance(receipt, str) or not receipt:
            return False
        counts["attempted"] += 1
        corrected = case.client.post(case.path + "/timeline/ask", json={
            "revision": "1", "goal": "visit", "retry": receipt,
        })
        statuses[corrected.status_code] += 1
        if corrected.is_success:
            result = corrected.json()
            steps = result["steps"]
            recovery_steps = [(step["tool"], step["state"]) for step in steps if step["tool"] in {"previous", "reports"}]
            if (result["mode"] == "manual" and not result.get("partial")
                    and recovery_steps == [("previous", "empty"), ("reports", "corrected")]
                    and corrected_report(case, steps, corrected.text)):
                counts["completed"] += 1
                return True
    except httpx.RequestError:
        counts["transport_error"] += 1
    except (AttributeError, KeyError, TypeError, ValueError):
        counts["invalid_response"] += 1
    return False


def execute(cases: list[Case], goal: str, *, scheduled: int, training: bool = False) -> dict:
    counts: Counter[str] = Counter()
    statuses: Counter[int] = Counter()
    retries: Counter[str] = Counter()
    retry_statuses: Counter[int] = Counter()
    for case in cases:
        counts["attempted"] += 1
        try:
            response = case.client.post(case.path + "/timeline/ask", json={"revision": "1", "goal": goal})
            statuses[response.status_code] += 1
            if not response.is_success:
                continue
            result = response.json()
            steps = result["steps"]
            states = {step["tool"]: step["state"] for step in steps}
            if result["mode"] == "fallback":
                counts["fallback"] += 1
            elif result["mode"] == "model":
                counts["model"] += 1
            names = [step["tool"] for step in steps]
            if len(names) != len(states) or result["partial"] or not set(REQUIRED[goal]).issubset(states):
                continue
            exact = (corrected_report(case, steps, response.text) if case.correction else
                     states.get("reports") == "empty" and not any(step["items"] for step in steps
                                                                    if step["tool"] == "reports"))
            if goal == "visit":
                previous_empty = states["previous"] == "empty"
                counts["previous_empty"] += previous_empty
                if previous_empty and "reports" in states and names.index("previous") < names.index("reports"):
                    counts["recovery_attempts"] += 1
                    counts["recovered_report"] += exact
                required_completed = previous_empty and states["agenda"] == "found"
                completed = required_completed and exact
                if training and previous_empty and "reports" not in states:
                    manual_completed = retry_training(case, result, retries, retry_statuses)
                    counts["recovered_by_patient_choice"] += required_completed and manual_completed
            else:
                completed = states["replies"] == "empty" and exact
                required_completed = completed
            counts["required_completed"] += required_completed
            counts["model_required_completed"] += required_completed and result["mode"] == "model"
            counts["completed"] += completed
            counts["model_completed"] += completed and result["mode"] == "model"
        except httpx.RequestError:
            counts["transport_error"] += 1
        except (KeyError, TypeError, ValueError):
            counts["invalid_response"] += 1
    fields = ("attempted", "completed", "required_completed", "model_required_completed", "model_completed", "model", "fallback",
              "transport_error", "invalid_response")
    if goal == "visit":
        fields += ("previous_empty", "recovery_attempts", "recovered_report")
    summary = {name: counts[name] for name in fields} | {
        "scheduled": scheduled, "skipped": scheduled - len(cases), "http_status": dict(statuses),
    }
    if training:
        summary["completed_after_patient_choice"] = counts["completed"] + counts["recovered_by_patient_choice"]
        retry_fields = ("eligible", "attempted", "completed", "transport_error", "invalid_response")
        summary["patient_retry"] = {name: retries[name] for name in retry_fields} | {"http_status": dict(retry_statuses)}
    return summary


def acceptance(tasks: dict, measured: dict, approved: bool) -> dict:
    missing = []
    if not approved:
        missing.append("approval_not_verified")
    for name, outcome in tasks.items():
        metric = {TRAINING: "completed_after_patient_choice", BEFORE: "required_completed"}.get(name, "completed")
        live_metric = "model_required_completed" if name in {TRAINING, BEFORE} else "model_completed"
        if outcome[metric] != outcome["scheduled"] or outcome[live_metric] != outcome["scheduled"] or outcome["fallback"]:
            missing.append(name)
    if tasks[AFTER]["recovered_report"] != tasks[AFTER]["scheduled"]:
        missing.append("approved_recovery_after_empty_read")
    if not measured["valid"]:
        missing.append("no_valid_model_choice")
    if measured["input_rejected"] or measured["budget_exhausted"] or measured["unfinished"]:
        missing.append("incomplete_model_audit")
    return {"passed": not missing, "missing": missing}


def reopen_cases(stack: ExitStack, origin: str, cases: list[Case], people: list[tuple[str, str, str]]) -> list[Case]:
    return [replace(case, client=login(stack, origin, "patient", code))
            for case, (_, code, _) in zip(cases, people, strict=True)]


def run(model: CompatibleFocus, rounds: int) -> dict:
    patients = TRAINING_CASES + 3 * rounds
    trial_count = patients + rounds
    # A tool is attempted once per task and finish occupies one remaining choice.
    limit = max(len(REQUIRED[goal]) + len(OPTIONAL[goal]) for goal in ("visit", "followup")) * trial_count
    planner = MeteredPlanner(model, limit)
    with TemporaryDirectory(prefix="synthetic-timeline-") as folder:
        database = Path(folder) / "pilot.sqlite"
        store = PilotStore(database)
        groups, assignments, _ = seed(store, {
            "doctor": 1, "nurse": 1, "terminal": 1, "patient": patients,
        })
        with serve(database, planner) as origin, ExitStack() as stack:
            terminal_code = groups["terminal"][0][1]
            terminal = login(stack, origin, "terminal", terminal_code)
            cases = []
            for index, (account, code, _) in enumerate(groups["patient"]):
                visit, = assignments[account]
                patient = login(stack, origin, "patient", code)
                cases.append(make_case(patient, visit, corrected=index < patients - rounds))
            training = execute(cases[:TRAINING_CASES], "visit", scheduled=TRAINING_CASES, training=True)
            candidate = next(rule for rule in terminal.get(REVIEW).raise_for_status().json()["rules"]
                             if (rule["goal"], rule["failed"], rule["recovery"]) == RULE)
            heldout = slice(TRAINING_CASES, TRAINING_CASES + rounds)
            approved_db = Path(folder) / "approved.sqlite"
            if candidate["can_approve"]:
                # Fork the disposable synthetic database before the first held-out read.
                with closing(store.connect()) as source, closing(sqlite3.connect(approved_db)) as copy:
                    source.backup(copy)
            before = execute(cases[heldout], "visit", scheduled=rounds)
            approved = False
            after = execute([], "visit", scheduled=rounds)
            if candidate["can_approve"]:
                with serve(approved_db, planner) as approved_origin, ExitStack() as approved_stack:
                    terminal = login(approved_stack, approved_origin, "terminal", terminal_code)
                    fields = {name: candidate[name] for name in ("goal", "failed", "recovery", "basis")}
                    terminal.post(REVIEW, json=fields | {"operation": "approve"}).raise_for_status()
                    approved = True
                    after_cases = reopen_cases(approved_stack, approved_origin, cases[heldout], groups["patient"][heldout])
                    after = execute(after_cases, "visit", scheduled=rounds)
            corrected = execute(cases[-2 * rounds:-rounds], "followup", scheduled=rounds)
            empty = execute(cases[-rounds:], "followup", scheduled=rounds)
        offline = {}
        for name, arm_db in ((BEFORE, database), (AFTER, approved_db)):
            if approved:
                with serve(arm_db, TimeoutPlanner()) as origin, ExitStack() as stack:
                    offline_cases = reopen_cases(stack, origin, cases[heldout], groups["patient"][heldout])
                    offline[name] = execute(offline_cases, "visit", scheduled=rounds)
            else:
                offline[name] = execute([], "visit", scheduled=rounds)
    measured = planner.report()
    tasks = {TRAINING: training, BEFORE: before, AFTER: after, CORRECTED: corrected, EMPTY: empty}
    return {
        "schema_version": 2, "rounds": rounds, "model_calls": measured,
        "approval": {"training_positive": candidate["positive"], "training_negative": candidate["negative"],
                     "training_verified": candidate["shadow_verified"], "approved": approved},
        "tasks": tasks, "acceptance": acceptance(tasks, measured, approved),
        "timeout_control": {"simulation": "immediate_model_timeout", "tasks": offline},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True, help="Allow model requests for synthetic tasks.")
    parser.add_argument("--rounds", type=int, choices=range(1, 6), required=True)
    args = parser.parse_args()
    base = os.environ.get("CONTINUCARE_MODEL_BASE_URL")
    model = os.environ.get("CONTINUCARE_MODEL_NAME")
    if not base or not model:
        parser.error("set CONTINUCARE_MODEL_BASE_URL and CONTINUCARE_MODEL_NAME in the runtime environment")
    try:
        endpoint = CompatibleFocus.configured(base, model, os.environ.get("CONTINUCARE_MODEL_API_KEY", ""))
    except ValueError:
        parser.error("invalid model configuration")
    try:
        result = run(endpoint, args.rounds)
    except (httpx.HTTPError, OSError, RuntimeError, KeyError, ValueError, StopIteration, WorkflowError):
        print("Synthetic HTTP setup or approval failed. No result was recorded.", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return int(not result["acceptance"]["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
