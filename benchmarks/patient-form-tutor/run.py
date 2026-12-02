"""Replay synthetic patient-directed form practice on the product's loopback HTTP routes."""

import argparse
import hashlib
import json
import random
import socket
import tempfile
import time
from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import timedelta
from http.cookiejar import CookieJar
from pathlib import Path
from threading import Thread
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener
from uuid import uuid4

import uvicorn

from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore, local_day

CORE = ("reason", "changes", "daily")
PAPER = ("paper_title", "paper_date", "paper_text")
FIELDS = {
    "reason": "想核对下次复诊要带的材料。",
    "changes": "最近把每周购物改到了下午。",
    "daily": "平时步行到楼下取报纸。",
    "paper_title": "演练纸面单",
    "paper_date": "2026-11-20",
    "paper_text": "合成原件摘录：演练页第 2 行。",
}
CURRENT = "current_preference"
OTHER = "other_preference"
UNSPECIFIED = "no_current_preference"
FEATURES = (CURRENT, OTHER, UNSPECIFIED)
SEEDS = (31, 59, 83, 107, 131, 157)
TURN_LIMIT = 8
WAIT = "wait"
REVIEW = "review"


class Client:
    def __init__(self, origin):
        self.origin = origin
        self.opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))

    def call(self, path, fields=None, *, expected=200):
        data = None if fields is None else json.dumps(fields).encode()
        request = Request(self.origin + path, data=data, headers={
            "Origin": self.origin, "Content-Type": "application/json",
        })
        try:
            with self.opener.open(request, timeout=5) as response:
                status, payload = response.status, json.load(response)
        except HTTPError as response:
            status, payload = response.code, None
        if status != expected or not isinstance(payload, dict):
            raise RuntimeError(f"{path.rsplit('/', 1)[-1]}: HTTP {status}, expected {expected}")
        return status, payload


@contextmanager
def loopback(path):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        store = PilotStore(path)
        _, doctor_code = store.issue_staff("合成医生", "doctor")
        nurse_id, nurse_code = store.issue_staff("合成护士", "nurse")
        config = uvicorn.Config(create_pilot_app(path, origin=origin), log_level="error", ws="none")
        server = uvicorn.Server(config)
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 6
            while not server.started:
                if not thread.is_alive() or time.monotonic() >= deadline:
                    raise RuntimeError("Loopback service failed to start")
                time.sleep(0.01)
            yield Practice(origin, doctor_code, nurse_id, nurse_code)
        finally:
            server.should_exit = True
            thread.join(timeout=6)
            if thread.is_alive():
                raise RuntimeError("Loopback service failed to stop")


def command(client, route, operation, basis, fields):
    return client.call(f"{route}/{operation}", {
        "revision": str(basis["revision"]),
        "version": str(basis["version"]),
        "round": basis["round"],
        "request_id": uuid4().hex,
        **fields,
    })


class Practice:
    def __init__(self, origin, doctor_code, nurse_id, nurse_code):
        self.origin = origin
        self.nurse_id = nurse_id
        self.doctor = Client(origin)
        self.nurse = Client(origin)
        self.doctor.call("/api/login", {"code": doctor_code})
        self.nurse.call("/api/login", {"code": nurse_code})

    def new_patient(self, events):
        _, plan = self.doctor.call("/api/visits", {
            "kind": "check-appointment",
            "label": "合成复诊准备",
            "appointment": (local_day() + timedelta(days=2)).isoformat(),
            "contact": "合成接诊窗口",
            "instruction": "请按合成预约单核对到院时间。",
            "provenance": "合成预约单",
            "nurse": self.nurse_id,
            "request_id": uuid4().hex,
        }, expected=201)
        visit = f"/api/visits/{plan['id']}"
        _, view = self.doctor.call(visit)
        route = visit + "/previsit"
        _, inactive = self.doctor.call(route)
        command(self.doctor, route, "start", inactive, {
            "assignment": view["reply_draft_scope"], "confirmed": "1",
        })
        _, invitation = self.nurse.call(visit + "/deliver", {
            "revision": str(inactive["revision"]), "request_id": uuid4().hex,
        })
        return Patient(self.origin, invitation["access_code"], route, events)


class Patient:
    """Actor that owns writes and verifies the version and exact supplied text after every operation."""

    def __init__(self, origin, code, route, events):
        self.origin, self.code, self.route, self.events = origin, code, route, events
        self.fields = {}
        self.state = {}
        self.client = Client(origin)
        self.open("/api/invite", "open_form")

    def open(self, path, event):
        status, _ = self.client.call(path, {"code": self.code})
        self.events.append({"patient": event, "http": status})
        self.read(expected_stage=self.state.get("stage", "draft"))

    def relogin(self):
        self.client = Client(self.origin)
        self.open("/api/login", "reopen_form")

    def read(self, *, expected_stage=None, expected_writes=0):
        status, state = self.client.call(self.route)
        stage = expected_stage or self.state["stage"]
        stored = {field: value for field, value in state["intake"].items() if value}
        if state["stage"] != stage or stored != self.fields:
            raise RuntimeError("Patient stage or exact read-back differs from patient action")
        if self.state:
            stable = all(state[key] == self.state[key] for key in ("revision", "round"))
            version_ok = state["version"] == self.state["version"] + expected_writes
            if not stable or not version_ok:
                raise RuntimeError("Read or patient operation produced an unexpected version transition")
        self.state = state
        self.events.append({"patient": "read", "http": status, "stage": stage,
                            "version": state["version"], "present": sorted(stored)})
        return state

    def write(self, operation, fields, event):
        status, receipt = command(self.client, self.route, operation, self.state, fields)
        if not receipt.get("saved") or receipt["version"] != self.state["version"] + 1:
            raise RuntimeError("Patient write did not return its expected receipt")
        self.fields = dict(fields)
        self.events.append({"patient": event, "http": status, "operation": operation,
                            "version": receipt["version"], "present": sorted(fields)})
        self.read(expected_stage="submitted" if operation == "submit" else "draft", expected_writes=1)

    def fill(self, field):
        self.write("save", {**self.fields, field: FIELDS[field]}, "fill_field")

    def clear_paper(self):
        remaining = {field: value for field, value in self.fields.items() if field not in PAPER}
        self.write("save", remaining, "clear_optional_paper")

    def arrive(self, phase):
        if phase.get("relogin"):
            self.relogin()
        replaced = phase.get("replace", {})
        removed = phase.get("remove", ())
        added = {field: FIELDS[field] for field in phase.get("add", ())}
        if replaced or removed or added:
            fields = {field: value for field, value in self.fields.items() if field not in removed}
            self.write("save", {**fields, **added, **replaced}, "reopen_or_modify_draft")
        if phase.get("submitted"):
            self.write("submit", self.fields, "submit_before_practice")


@dataclass(frozen=True)
class Observation:
    stage: str
    present: tuple[str, ...]
    paper_choice: str
    focus: str
    paused: bool

    @property
    def required_missing(self):
        return tuple(field for field in CORE if field not in self.present)

    @property
    def paper_missing(self):
        return tuple(field for field in PAPER if field not in self.present)


def allowed(view):
    if view.stage == "submitted" or view.paused:
        return (WAIT,)
    if view.required_missing:
        return view.required_missing
    if view.paper_choice == "omit" and len(view.paper_missing) < len(PAPER):
        return (WAIT,)
    if 0 < len(view.paper_missing) < len(PAPER):
        return (view.paper_missing[0],)
    return (REVIEW,)


def feature(view, action):
    if view.focus not in view.required_missing:
        return UNSPECIFIED
    return CURRENT if action == view.focus else OTHER


def static(view):
    choices = allowed(view)
    return view.focus if view.focus in choices else choices[0]


def shipped_action(agent):
    action = agent["next_action"]
    if action in FIELDS:
        return action
    if action in ("wait_for_clinician", "confirm_submission"):
        return WAIT if action == "wait_for_clinician" else REVIEW
    raise RuntimeError(f"Unexpected product hint outside the practice scope: {action}")


def wrong_reminder(view, action, agent):
    if view.stage == "submitted":
        return action != WAIT
    if action == REVIEW:
        return bool(view.required_missing or 0 < len(view.paper_missing) < len(PAPER))
    if action in FIELDS:
        if action in view.present:
            return True
        if action in PAPER:
            has_alternative = agent and "可清空" in agent["summary"]
            return len(view.paper_missing) == len(PAPER) or (view.paper_choice == "omit" and not has_alternative)
    return False


def run_phase(patient, phase, policy, events):
    end = phase["end"]
    for turn in range(TURN_LIMIT):
        snapshot = patient.read()
        agent = snapshot["agent"]
        view = Observation(
            snapshot["stage"], tuple(sorted(field for field in FIELDS if snapshot["intake"].get(field))),
            phase.get("paper", "unknown"), phase.get("focus", ""), phase.get("pause", False),
        )
        if agent["notice"] or view.stage not in {"draft", "submitted"}:
            raise RuntimeError("Product state is outside routine form practice")
        baseline = policy is None
        action = shipped_action(agent) if baseline else policy(view)
        observation = {"observation": asdict(view), "action": action, "turn": turn + 1}
        if baseline:
            observation["product_hint"] = {"next_action": agent["next_action"], "summary": agent["summary"]}
        events.append(observation)
        error = wrong_reminder(view, action, agent if baseline else None)
        observation["wrong"] = error
        if error:
            observation["reaction"] = "incorrect_hint"
            return False
        if view.paused:
            observation["extra"] = action != WAIT
            observation["reaction"] = "leave_draft_for_later"
            return end == "defer"
        if view.stage == "submitted":
            observation["reaction"] = "read_submission_receipt"
            return end == "receipt"
        if (view.paper_choice == "omit" and len(view.paper_missing) < len(PAPER)
                and (action in PAPER or action in (WAIT, REVIEW))):
            observation["extra"] = action in PAPER
            observation["reaction"] = "clear_optional_paper_on_own"
            patient.clear_paper()
            continue
        if action == REVIEW:
            observation["reaction"] = "review_on_own"
            if end == "submit":
                patient.write("submit", patient.fields, "submit_after_review")
            return end in ("submit", "review")
        if action in FIELDS:
            preferred = view.focus if view.focus in view.required_missing else ""
            answered = preferred or action
            observation["extra"] = answered != action
            observation["reaction"] = "fill_other_preferred_field" if answered != action else "answer_prompt"
            if action in CORE:
                observation["feedback"] = int(answered == action)
                observation["ranking_feature"] = feature(view, action)
            patient.fill(answered)
            continue
        observation["reaction"] = "unnecessary_wait"
        observation["wrong"] = True
        return False
    return False


def run_case(practice, case, policy):
    events = []
    patient = practice.new_patient(events)
    if case.get("seed"):
        patient.write("save", {field: FIELDS[field] for field in case["seed"]}, "seed_own_draft")
    completed = []
    for index, phase in enumerate(case["phases"], 1):
        events.append({"patient": "arrives", "phase": index, "goal": phase["end"]})
        patient.arrive(phase)
        completed.append(run_phase(patient, phase, policy, events))
        if not completed[-1]:
            break
    return {
        "case": case["id"], "family": case.get("family", "training"),
        "complete": all(completed) and len(completed) == len(case["phases"]),
        "tasks_complete": sum(completed), "tasks_expected": len(case["phases"]),
        "extra": sum(event.get("extra", False) for event in events),
        "wrong": sum(event.get("wrong", False) for event in events),
        "events": events,
    }


def ranker(records):
    totals, hits = Counter(), Counter()
    for trace in records:
        for event in trace["events"]:
            if "feedback" in event:
                key = event["ranking_feature"]
                totals[key] += 1
                hits[key] += event["feedback"]
    rates = {key: hits[key] / totals[key] if totals[key] else 0.0 for key in FEATURES}

    def learned(view):
        choices = allowed(view)
        return max(choices, key=lambda action: rates[feature(view, action)])

    model = {key: {"accepted": hits[key], "observed": totals[key], "mean_feedback": rates[key]} for key in FEATURES}
    return learned, model


def summarise(records):
    return {
        "visits": len(records),
        "completed": sum(row["complete"] for row in records),
        "tasks_completed": sum(row["tasks_complete"] for row in records),
        "tasks_expected": sum(row["tasks_expected"] for row in records),
        "extra_prompts": sum(row["extra"] for row in records),
        "wrong_reminders": sum(row["wrong"] for row in records),
        "patient_writes_checked": sum("operation" in event for row in records for event in row["events"]),
        "http_reads_checked": sum(event.get("patient") == "read" for row in records for event in row["events"]),
        "reasons": dict(Counter(event["reaction"] for row in records for event in row["events"] if event.get("extra"))),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path, help="New directory for the report and synthetic traces.")
    args = parser.parse_args()
    fixture = Path(__file__).with_name("scenarios.json").read_bytes()
    definition = json.loads(fixture)
    args.output.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix="previsit-tutor-") as tmp, loopback(Path(tmp) / "synthetic.sqlite") as practice:
        training = []
        for seed in SEEDS:
            rng = random.Random(seed)

            def explore(view, generator=rng):
                return generator.choice(allowed(view))

            for case in definition["training"]:
                record = run_case(practice, case, explore)
                training.append({"seed": seed, **record})
        learned, model = ranker(training)
        policies = {"shipped": None, "static": static, "learned": learned}
        comparison = {name: [run_case(practice, case, policy) for case in definition["holdout"]]
                      for name, policy in policies.items()}
    scores = {name: summarise(records) for name, records in comparison.items()}
    trial = scores["learned"]
    gate = (
        trial["completed"] == trial["visits"]
        and trial["wrong_reminders"] == 0
        and all(trial["extra_prompts"] <= scores[name]["extra_prompts"] - 2 for name in ("shipped", "static"))
    )
    report = {
        "protocol": definition["protocol"],
        "baseline": definition["baseline"],
        "scenarios_sha256": hashlib.sha256(fixture).hexdigest(),
        "training": summarise(training),
        "learned_feedback": model,
        "holdout": scores,
        "holdout_by_family": {name: {
            family: summarise([row for row in records if row["family"] == family])
            for family in sorted({row["family"] for row in records})
        } for name, records in comparison.items()},
        "adoption": "passes_offline_gate" if gate else "retain_shipped",
    }
    for name, data in (("report.json", report), ("training.json", training), ("holdout.json", comparison)):
        (args.output / name).write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: value for key, value in report.items() if key != "holdout_by_family"}, indent=2))


if __name__ == "__main__":
    main()
