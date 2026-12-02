"""Compare the same synthetic search actions on two checkouts through Chromium."""

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
from contextlib import contextmanager
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter, sleep
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from playwright.sync_api import sync_playwright

from continucare_v2.discharge import hospital_namespace
from continucare_v2.pilot_store import PilotStore, local_day

HOSPITAL = "http://127.0.0.1:19877/fhir"
READS = {"/api/visits", "/api/terminal", "/api/team/desk-search"}
TARGET = "合成病例03499"


@contextmanager
def server(repo, database):
    with socket.socket() as port_probe:
        port_probe.bind(("127.0.0.1", 0))
        port = port_probe.getsockname()[1]
    origin = f"http://127.0.0.1:{port}"
    program = (
        "from pathlib import Path; import sys, uvicorn; "
        "from continucare_v2.pilot import create_pilot_app; "
        "from continucare_v2.handoff import HospitalReader; "
        "app=create_pilot_app(Path(sys.argv[1]),origin=sys.argv[2],hospital=HospitalReader(sys.argv[4])); "
        "uvicorn.run(app,host='127.0.0.1',port=int(sys.argv[3]),access_log=False,log_level='warning')"
    )
    process = subprocess.Popen([sys.executable, "-c", program, str(database), origin, str(port), HOSPITAL],
                               cwd=repo, env={**os.environ, "PYTHONPATH": str(repo)})
    try:
        with httpx.Client(base_url=origin, trust_env=False, timeout=0.5) as client:
            for _ in range(100):
                try:
                    if client.get("/preparation").status_code == 200:
                        break
                except httpx.TransportError:
                    sleep(0.05)
            else:
                raise RuntimeError("Local workbench did not start")
        yield origin
    finally:
        process.terminate()
        if process.wait(timeout=12) not in (0, -15):
            raise RuntimeError("Local workbench did not stop cleanly")


def seed(db):
    store = PilotStore(db)
    staff = {role: store.issue_staff("合成" + role, "nurse" if role == "relief" else role)
             for role in ("doctor", "nurse", "relief", "terminal")}
    sessions = {role: store.login(key) for role, (_, key) in staff.items()}
    appointment = (local_day() + timedelta(days=3)).isoformat()
    namespace = hospital_namespace(HOSPITAL)
    for index in range(3500):
        label, subject = f"合成病例{index:05}", f"SYNTHETIC-{index}"
        fields = {"kind": "check-appointment", "appointment": appointment, "label": label,
                  "instruction": "合成随访安排", "provenance": "合成手工签署", "contact": "010-55550123"}
        source = None
        if index % 4 == 0:
            for role in ("nurse", "doctor"):
                store.set_hospital_scope(staff[role][0], namespace, subject, label)
            source = {"namespace": namespace, "subject": subject, "fingerprint": sha256(subject.encode()).hexdigest(),
                      "slot": {"day": appointment, "time": "09:40", "place": "合成门诊"},
                      "reference": "AP-" + str(index), "pinned": True}
        visit = store.publish(sessions["doctor"], fields, uuid4().hex, authority=source, nurse=staff["nurse"][0])["id"]
        if index == 0:
            for revision in range(1, 13):
                store.replace(sessions["doctor"], visit, revision, False, fields, authority=source)
        if index % 3 == 2:
            invite = store.release_invitation(sessions["nurse"], visit, 1, uuid4().hex)
            patient = store.login(invite, role="patient")
            store.detail(patient, visit)
            report = store.record_checkin(patient, visit, 1, "worse" if index % 2 else "same", "合成近况", uuid4().hex)
            if index % 6 == 2:
                store.refer_checkin(sessions["nurse"], visit, report)
        if label == TARGET:
            target = visit
    return staff, target


def workbench(browser, origin, role, credential, number, repeat, poll_ms):
    with browser.new_context(viewport={"width": 1200 if role == "terminal" else 390, "height": 825}) as context:
        page = context.new_page()
        requests, responses, browser_errors = [], [], []
        page.on("pageerror", lambda error: browser_errors.append(str(error)))
        page.on("request", lambda request: requests.append(
            (request.method, urlsplit(request.url).path)) if urlsplit(request.url).path in READS else None)

        def record(response):
            route = urlsplit(response.url).path
            if route in READS:
                responses.append((response.request.method, route, response.status,
                                  int(response.headers.get("content-length", "0"))))
        page.on("response", record)
        page.goto(origin + "/preparation")
        page.get_by_label("访问码", exact=True).fill(credential)
        page.get_by_role("button", name="进入工作区", exact=True).click()
        queue = page.get_by_role("region", name="随访运营" if role == "terminal" else "患者队列")
        queue.wait_for()
        home = responses.copy()
        action = []
        text = number if role == "terminal" else TARGET
        for trial in range(repeat):
            page.get_by_role("searchbox").fill(text)
            responses.clear()
            requests.clear()
            start = perf_counter()
            page.get_by_role("button", name="查找", exact=True).click()
            queue.get_by_role("heading", name="查找结果 · 1 例", exact=True).wait_for(timeout=12000)
            queue.get_by_text(number, exact=False).first.wait_for()
            entry = {"ms": round((perf_counter() - start) * 1000, 2), "requests": requests.copy(),
                     "responses": responses.copy()}
            action.append(entry)
            if trial == repeat - 1:
                page.wait_for_timeout(poll_ms)
                during = {"requests": requests.copy(), "responses": responses.copy()}
            else:
                page.get_by_role("button", name="清除查找", exact=True).click()
                queue.get_by_role("heading", name="随访交接" if role == "terminal" else "患者队列", exact=True).wait_for()
        assert not browser_errors, browser_errors
        return {"normal_first_screen": home, "search_trials": action,
                "median_first_result_ms": median(row["ms"] for row in action), "search_plus_polls": during}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", required=True, type=Path)
    parser.add_argument("--candidate", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--repeat", default=4, type=int)
    parser.add_argument("--poll-ms", default=10_500, type=int)
    parser.add_argument("--baseline-first", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.repeat <= 20 or not 0 <= args.poll_ms <= 30000:
        parser.error("repeat must be 1–20 and poll-ms 0–30000")
    with TemporaryDirectory(prefix="continucare-desk-search-") as temporary:
        temp = Path(temporary)
        source = temp / "source.sqlite"
        roles, target = seed(source)
        order = [("candidate", args.candidate.resolve()), ("baseline", args.baseline.resolve())]
        if args.baseline_first:
            order.reverse()
        results = {}
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(args=["--disable-background-timer-throttling"])
            for label, repo in order:
                database = temp / (label + ".sqlite")
                shutil.copy2(source, database)
                with server(repo, database) as origin:
                    results[label] = {}
                    for role in ("terminal", "doctor", "nurse"):
                        data = workbench(browser, origin, role, roles[role][1], target[:12].upper(), args.repeat, args.poll_ms)
                        results[label][role] = data
                        print(label, role, data["median_first_result_ms"], data["search_plus_polls"], flush=True)
            browser.close()
        args.output.write_text(json.dumps(results, indent=2) + "\n")


if __name__ == "__main__":
    main()
