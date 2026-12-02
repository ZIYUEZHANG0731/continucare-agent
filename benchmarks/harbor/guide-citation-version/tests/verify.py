"""Exercise the patient HTTP API on disposable loopback ports and a synthetic database."""

import json
import socket
import tempfile
import time
from contextlib import contextmanager
from datetime import date
from functools import partial
from http.cookiejar import CookieJar
from pathlib import Path
from threading import Thread
from unittest.mock import patch
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener
from uuid import uuid4

import uvicorn

from continucare_v2 import pilot, pilot_store
from continucare_v2.harness import CareHarness
from continucare_v2.knowledge import PACK, RELEASE, load_release

DAY = date(2026, 12, 3)
QUESTIONS = [
    ("复诊资料袋怎么核对？", "visit-papers", "2026.11.8", "材料编号"),
    ("待领报告卡怎么核对？", "pending-results", "2026.12.2", "领取窗口"),
    ("出院联系单怎么核对？", "care-contact", "2026.12.3", "联络台"),
]
SOURCES = {
    "visit-papers": ("https://example.org/continucare-synthetic/visit-papers", "材料编号", "2026-11-29", "2027-11-27"),
    "pending-results": ("https://example.org/continucare-synthetic/pending-results", "领取窗口", "2026-11-29", "2027-11-27"),
    "care-contact": ("https://example.org/continucare-synthetic/care-contact", "联络台", "2026-11-29", "2027-11-27"),
}
FIELDS = {"reference", "title", "summary", "publisher", "source_title", "url", "section", "checked_on", "review_by", "version"}


@contextmanager
def patient_server(path, release, code):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        with patch.object(pilot, "CareHarness", partial(CareHarness, release=release)):
            app = pilot.create_pilot_app(path, origin=origin)
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
        thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 6
            while not server.started:
                if not thread.is_alive() or time.monotonic() >= deadline:
                    raise RuntimeError("Synthetic guide server did not start")
                time.sleep(0.01)
            client = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))

            def request(route, body=None):
                data = None if body is None else json.dumps(body).encode()
                req = Request(origin + route, data=data, headers={"Origin": origin, "Content-Type": "application/json"})
                with client.open(req, timeout=5) as response:
                    return json.load(response)

            request("/api/login", {"code": code})
            yield request
        finally:
            server.should_exit = True
            thread.join(timeout=6)


def verify(work):
    path = work / "synthetic.sqlite"
    store = pilot_store.PilotStore(path)
    _, staff_code = store.coordinator("合成协调员")
    visit = store.publish(store.login(staff_code), {
        "kind": "check-appointment", "label": "合成患者", "appointment": "2026-12-08",
        "contact": "合成病区", "instruction": "核对预约单。", "provenance": "合成预约单",
    }, uuid4().hex)
    route = f"/api/visits/{visit['id']}/guide"
    code = visit["access_code"]
    checks = {}

    def ask(text):
        return {"question": text, "revision": "1", "mode": "local", "request_id": uuid4().hex}

    def check_answer(name, response, reference, version, text):
        answers = response.get("answers", [])
        cards = answers[0].get("citations", []) if len(answers) == 1 else []
        target = cards[0] if len(cards) == 1 else {}
        provenance = tuple(target.get(field) for field in ("url", "section", "checked_on", "review_by"))
        checks[name + ".source"] = (target.get("reference") == reference and provenance == SOURCES[reference]
                                    and text in target.get("summary", ""))
        checks[name + ".version"] = target.get("version") == version
        checks[name + ".fields"] = set(target) == FIELDS

    # Archived answers carry a distinct, valid edition for one card while its clinical content stays identical.
    archived_json = json.loads(PACK.read_bytes())
    first = QUESTIONS[0]
    legacy_version = "2026.11.1"
    next(card for card in archived_json["cards"] if card["id"] == first[1])["version"] = legacy_version
    archived_path = work / "archive.json"
    archived_path.write_text(json.dumps(archived_json, ensure_ascii=False), encoding="utf-8")
    prior = ask(first[0])
    with patient_server(path, load_release(archived_path), code) as request:
        check_answer("archived.post", request(route, prior), first[1], legacy_version, first[3])
    with patient_server(path, RELEASE, code) as request:
        check_answer("archived.retry", request(route, prior), first[1], legacy_version, first[3])
        entries = request(route + "?revision=1")["entries"]
        checks["archived.one_history_entry"] = [entry["id"] for entry in entries] == [prior["request_id"]]
        check_answer("archived.history", entries[0]["result"] if entries else {}, first[1], legacy_version, first[3])
        for question, ref, version, text in QUESTIONS:
            check_answer("current." + ref, request(route, ask(question)), ref, version, text)
        for name, question in [("unsupported", "法院开庭要带什么？"), ("care", "我的药量可以自己加倍吗？")]:
            answer = request(route, ask(question))["answers"][0]
            checks[name] = (answer.get("citations") == [] and answer.get("can_ask_staff") is True
                            and bool(answer.get("next_step")) and "version" not in answer)
        emergency = request(route, ask("我现在呼吸困难。"))
        checks["urgent"] = set(emergency) == {"notice"} and bool(emergency["notice"].get("text"))
    for name, passed in checks.items():
        print(f"{'PASS' if passed else 'FAIL'} {name}")
    return all(checks.values())


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory, patch.object(pilot, "local_day", return_value=DAY), \
            patch.object(pilot_store, "local_day", return_value=DAY):
        raise SystemExit(0 if verify(Path(directory)) else 1)
