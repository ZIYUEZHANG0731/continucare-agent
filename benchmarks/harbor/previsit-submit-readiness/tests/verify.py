"""Score previsit behavior through the real ASGI server on loopback."""

import argparse
import json
import socket
import tempfile
import time
from contextlib import ExitStack, contextmanager
from datetime import date
from http.cookiejar import CookieJar
from pathlib import Path
from threading import Thread
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener
from uuid import uuid4

import uvicorn

from continucare_v2 import ortho_previsit, pilot, pilot_store

MAIN = ("reason", "changes", "daily")
PAPER_LABELS = {
    "paper_title": ("标题", "题名"),
    "paper_date": ("日期", "检查时间"),
    "paper_text": ("原文", "原件文字", "摘录"),
}
ACTION_SUMMARIES = {
    "reason": ("复诊", "最想", "解决", "主要", "原因"),
    "changes": ("变化", "上次", "最近"),
    "daily": ("日常", "活动", "走路", "上下楼"),
}
DEFAULT_CASES = Path(__file__).with_name("cases.json")


class Score:
    def __init__(self):
        self.records = []

    def check(self, label, passed):
        self.records.append((label, bool(passed)))

    def report(self):
        for label, passed in self.records:
            print(f"{'PASS' if passed else 'FAIL'} {label}")
        total = len(self.records)
        passed = sum(outcome for _, outcome in self.records)
        print(f"checks={passed}/{total}")
        return total > 0 and passed == total


def marker(state):
    return tuple(state.get(field) for field in ("stage", "round", "revision", "version"))


def visible(intake):
    return {key: value for key, value in intake.items() if value}


def matches_prompt(state, mode, fields):
    agent = state.get("agent", {})
    action = agent.get("next_action", "")
    summary = agent.get("summary", "")
    notice = agent.get("notice")
    status = agent.get("status")
    if mode == "urgent":
        return action == "urgent_help" and status == "warning" and bool(notice and notice.get("text") and notice.get("url"))
    if notice or status == "warning":
        return False
    if mode == "main":
        return action in MAIN and action not in fields and any(label in summary for label in ACTION_SUMMARIES[action])
    if mode == "paper":
        identifies_paper = ("paper" in action and action != "paper_optional") or ("report" in action)
        missing = [key for key in PAPER_LABELS if not fields.get(key)]
        mentions_field = any(label in summary for key in missing for label in PAPER_LABELS[key])
        explains_completion = any(term in summary for term in ("补", "填", "完善", "核对"))
        explains_omission = any(term in summary for term in ("清空", "留空", "移除", "跳过", "删"))
        return identifies_paper and bool(missing) and mentions_field and explains_completion and explains_omission
    if mode == "confirm":
        return action == "confirm_submission" and "提交" in summary and any(term in summary for term in ("核对", "确认"))
    if mode == "waiting":
        received = any(term in summary for term in ("已提交", "已交给", "已交由", "已收到", "已送交"))
        return action != "confirm_submission" and action not in MAIN and (
            received or action == "wait_for_clinician" and "等" in summary and ("医生" in summary or "医护" in summary)
        )
    return action == "open_followup"


class Client:
    def __init__(self, origin):
        self.origin = origin
        self.opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))

    def request(self, path, fields=None):
        data = None if fields is None else json.dumps(fields).encode()
        req = Request(self.origin + path, data=data, headers={
            "Origin": self.origin, "Content-Type": "application/json",
        })
        try:
            with self.opener.open(req, timeout=5) as response:
                return response.status, json.load(response)
        except HTTPError as response:
            with response:
                return response.code, json.load(response)

    def ok(self, path, fields=None):
        status, result = self.request(path, fields)
        if status != 200:
            raise RuntimeError(f"{path.split('/')[-1]} returned HTTP {status}")
        return result


@contextmanager
def server_at(path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        app = pilot.create_pilot_app(path, origin=origin)
        cfg = uvicorn.Config(app, log_level="error", access_log=False, ws="none")
        server = uvicorn.Server(cfg)
        thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 6
            while not server.started:
                if not thread.is_alive() or time.monotonic() >= deadline:
                    raise RuntimeError("Previsit server did not start")
                time.sleep(0.01)
            yield origin
        finally:
            server.should_exit = True
            thread.join(timeout=6)
            if thread.is_alive():
                raise RuntimeError("Previsit server did not stop")


def command(client, route, op, state, fields=None, key=None):
    return client.request(f"{route}/{op}", {
        "revision": str(state["revision"]),
        "version": str(state["version"]),
        "round": state["round"],
        "request_id": key or uuid4().hex,
        **(fields or {}),
    })


def run_case(scores, path, case, day):
    store = pilot_store.PilotStore(path)
    _, doctor_code = store.issue_staff("合成骨科医师", "doctor")
    nurse_id, nurse_code = store.issue_staff("合成骨科护士", "nurse")
    _, terminal_code = store.issue_staff("合成终端", "terminal")
    result = store.publish(store.login(doctor_code), {
        "kind": "check-appointment",
        "label": "合成门诊诊前准备",
        "instruction": "请按预约单办理。",
        "provenance": "合成预约单",
        "appointment": day.isoformat(),
        "contact": "010-55550123",
    }, uuid4().hex, nurse=nurse_id)
    visit = f"/api/visits/{result['id']}"
    route = visit + "/previsit"

    def actors(origin, code=None):
        doctor, nurse, terminal, patient = (Client(origin) for _ in range(4))
        for staff, staff_code in ((doctor, doctor_code), (nurse, nurse_code), (terminal, terminal_code)):
            staff.ok("/api/login", {"code": staff_code})
        if code is None:
            invite = nurse.ok(visit + "/deliver", {"revision": "1", "request_id": uuid4().hex})
            code = invite["access_code"]
            patient.ok("/api/invite", {"code": code})
        else:
            patient.ok("/api/login", {"code": code})
        return doctor, nurse, terminal, patient, code

    def check(label, passed):
        scores.check(f"{case['id']}.{label}", passed)

    def observed(label, old_state, fields, mode):
        state = patient.ok(route)
        staff_state = doctor.ok(route)
        expected_stage = {"waiting": "submitted", "signed_paper": "signed", "signed_none": "signed"}.get(mode, "draft")
        check(f"{label}.prompt", matches_prompt(state, mode, fields))
        check(f"{label}.state", state.get("stage") == expected_stage and visible(state.get("intake", {})) == fields)
        check(f"{label}.roles", marker(state) == marker(staff_state)
              and visible(staff_state.get("intake", {})) == ({} if expected_stage == "draft" else fields))
        check(f"{label}.read_only", marker(patient.ok(route)) == marker(state) == marker(old_state))
        if expected_stage == "signed":
            signed = state.get("signed", {})
            report = signed.get("report") or {}
            expected_report = {"kind": "none"} if mode == "signed_none" else {
                "kind": "paper",
                "title": fields["paper_title"],
                "date": fields["paper_date"],
                "text": fields["paper_text"],
            }
            matched = {key: report.get(key) for key in expected_report} == expected_report
            check(f"{label}.provenance", matched and signed.get("note") == note
                  and signed.get("intake_version") == submission_version
                  and staff_state.get("signed", {}).get("report") == report)
        return state

    def write(label, who, action, state, fields, expected=200):
        status, payload = command(who, route, action, state, fields)
        check(f"{label}.status", status == expected)
        if expected != 200:
            return state
        then = patient.ok(route)
        check(f"{label}.one_write", payload.get("saved") is True and then.get("round") == state["round"]
              and then.get("version") == state["version"] + 1 and payload.get("version") == then.get("version"))
        return then

    note = "由医生在合成门诊核对此次资料。"
    fields = {}
    submission_version = None
    with ExitStack() as servers:
        origin = servers.enter_context(server_at(path))
        doctor, nurse, terminal, patient, code = actors(origin)
        assignment = doctor.ok(visit)["reply_draft_scope"]
        startable = doctor.ok(route)
        check("doctor.start", command(doctor, route, "start", startable,
                                     {"confirmed": "1", "assignment": assignment})[0] == 200)
        state = patient.ok(route)
        check("role.reads", nurse.request(route)[0] == 403 and terminal.request(route)[0] == 403)
        for role, actor in (("doctor", doctor), ("nurse", nurse), ("terminal", terminal)):
            check(f"role.{role}.patient_write", command(actor, route, "save", state, {"reason": "合成意外填写"})[0] == 403)
        for op in ("start", "sign"):
            check(f"role.patient.{op}", command(patient, route, op, state,
                                              {"confirmed": "1", "assignment": assignment})[0] == 403)
        check("role.actions_read_only", marker(patient.ok(route)) == marker(state))
        check("initial.prompt", matches_prompt(state, "main", {}))

        clinician = {"assignment": assignment, "note": note, "confirmed": "1"}
        for index, (op, keys, mode) in enumerate(case["sequence"], 1):
            label = f"{index:02}.{op}"
            if op == "restart_and_relogin":
                servers.close()
                origin = servers.enter_context(server_at(path))
                doctor, _, _, patient, _ = actors(origin, code)
            elif op == "save":
                fields = {key: case["fields"][key] for key in keys}
                stored = write(label, patient, "save", state, fields)
                status, _ = command(patient, route, "save", state, {"reason": "不得覆盖的旧标签页内容"})
                check(f"{label}.reject_stale", status == 409)
                state = stored
            elif op == "submit_rejected":
                write(label, patient, "submit", state, fields, expected=400)
            elif op == "submit":
                key = uuid4().hex
                status, receipt = command(patient, route, "submit", state, fields, key)
                check(f"{label}.status", status == 200 and receipt.get("saved") is True)
                retry_status, retry = command(patient, route, "submit", state, fields, key)
                latest = patient.ok(route)
                submission_version = state["version"] + 1
                check(f"{label}.single_receipt", retry_status == 200 and retry == receipt
                      and retry.get("version") == submission_version and latest.get("version") == submission_version)
                state = latest
            elif op == "doctor_sign_rejected":
                write(label, doctor, "sign", state, {**clinician, "source": "none"}, expected=409)
            elif op == "doctor_sign_as_paper":
                state = write(label, doctor, "sign", state, {**clinician, "source": "paper"})
            elif op == "doctor_sign_as_paper_rejected_and_sign_as_none":
                write(label + ".paper", doctor, "sign", state, {**clinician, "source": "paper"}, expected=400)
                check(f"{label}.rejected_sign_read_only", marker(patient.ok(route)) == marker(state))
                state = write(label, doctor, "sign", state, {**clinician, "source": "none"})
            else:
                raise ValueError(f"Unexpected scenario operation {op}")
            state = observed(label, state, fields, mode)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--scenarios", type=Path, default=DEFAULT_CASES)
    scenarios = json.loads(parser.parse_args().scenarios.read_text(encoding="utf-8"))
    day = date.fromisoformat(scenarios["clock"])
    scores = Score()
    with (
        tempfile.TemporaryDirectory() as directory,
        patch.object(pilot, "local_day", return_value=day),
        patch.object(pilot_store, "local_day", return_value=day),
        patch.object(ortho_previsit, "local_day", return_value=day),
    ):
        for case in scenarios["cases"]:
            try:
                run_case(scores, Path(directory) / (case["id"] + ".sqlite"), case, day)
            except (RuntimeError, KeyError, TypeError, ValueError, OSError) as error:
                print(f"ERROR {case['id']}: {error}")
                scores.check(f"{case['id']}.completed", False)
    return 0 if scores.report() else 1


if __name__ == "__main__":
    raise SystemExit(main())
