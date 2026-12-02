"""Replay synthetic administrative dialogues over Uvicorn on loopback."""
import argparse
import json
from collections import Counter
from datetime import datetime, timedelta
from http.cookiejar import CookieJar
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener
from uuid import uuid4

from continucare_v2.knowledge import URGENT_NOTICE, URGENT_URL
from continucare_v2.patient_education_bench import _serve
from continucare_v2.pilot_cadence import SHANGHAI, FollowupCadence, stamp
from continucare_v2.pilot_store import PilotStore

TODAY = datetime(2026, 12, 3, tzinfo=SHANGHAI).date()
OLD_DAY = TODAY - timedelta(days=16)
SLOT_DAY = TODAY + timedelta(days=7)
CALL_DAY = TODAY + timedelta(days=1)
OTHER_DAY = TODAY + timedelta(days=4)
CALL_HOUR = "17:45"
SLOT_HOUR = "09:40"
SLOT_PLACE = "合成东楼演练室"
SLOT_SOURCE = "合成预约记录版本 R"
DRAFT_TEXT = "合成草稿 13:05，从来没有提交。"
REVISION = {"revision": "1"}


def render(question):
    replacements = {}
    for key, day in (("slot", SLOT_DAY), ("old", OLD_DAY), ("call", CALL_DAY), ("other", OTHER_DAY)):
        replacements[key + "_iso"] = day.isoformat()
        replacements[key + "_md"] = f"{day.month}月{day.day}日"
    return question.format(**replacements)


class Client:
    def __init__(self, origin):
        self.origin = origin
        self.opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))

    def json(self, path, body=None):
        req = Request(
            self.origin + path, data=json.dumps(body).encode() if body is not None else None,
            headers={"Origin": self.origin, "Content-Type": "application/json"},
        )
        try:
            with self.opener.open(req, timeout=8) as result:
                return json.load(result)
        except HTTPError as error:
            response = error.read().decode()
            raise RuntimeError(f"{path}: HTTP {error.code} {response}") from error


class Clock(datetime):
    current = datetime.combine(TODAY - timedelta(days=2), datetime.min.time(), SHANGHAI).replace(hour=10)

    @classmethod
    def now(cls, tz=None):
        return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)


def seed(store, origin):
    _, doctor_code = store.issue_staff("合成签署医生", "doctor")
    nurse_id, nurse_code = store.issue_staff("合成负责护士", "nurse")
    doctor = Client(origin)
    nurse = Client(origin)
    patient = Client(origin)
    doctor.json("/api/login", {"code": doctor_code})
    nurse.json("/api/login", {"code": nurse_code})
    result = doctor.json("/api/visits", {
        "label": "合成患者", "kind": "check-appointment",
        "instruction": f"到诊时间：{SLOT_HOUR}\n到诊地点：{SLOT_PLACE}\n请携带合成预约单。",
        "provenance": SLOT_SOURCE, "contact": "合成护理台",
        "appointment": SLOT_DAY.isoformat(), "nurse": nurse_id, "request_id": uuid4().hex,
    })
    path = "/api/visits/" + result["id"]
    invite = nurse.json(path + "/deliver", {**REVISION, "request_id": uuid4().hex})
    patient.json("/api/invite", {"code": invite["access_code"]})
    patient.json(path)
    doctor.json(path + "/cadence", {
        **REVISION, "schedule": "0", "enabled": "1", "starts": Clock.current.date().isoformat(),
        "ends": (TODAY + timedelta(days=5)).isoformat(), "prompt": "10:30", "reminder": "11:30",
        "cutoff": "14:00", "threshold": "2", "repeat": "daily",
    })
    Clock.current = Clock.current.replace(hour=15)
    FollowupCadence(store).tick()
    Clock.current += timedelta(days=1)
    FollowupCadence(store).tick()
    task = nurse.json(path + "/cadence")["tasks"][0]
    nurse.json(path + "/cadence/action", {
        "task": task["id"], "outcome": "reached", "request_id": uuid4().hex, "message": "", "basis": task["basis"],
    })
    task = nurse.json(path + "/cadence")["tasks"][0]
    nurse.json(path + "/cadence/callback", {
        "task": task["id"], "time": CALL_DAY.isoformat() + "T" + CALL_HOUR,
        "request_id": uuid4().hex, "basis": task["basis"],
    })
    Clock.current = Clock.current.replace(hour=10) + timedelta(days=1)
    patient.json(path + "/report-draft", {
        **REVISION, "generation": "0", "request_id": uuid4().hex, "action": "save", "mode": "ordinary",
        "body": DRAFT_TEXT, "prepared_day": TODAY.isoformat(),
    })
    return patient, path


def ask(patient, path, question, context=None):
    fields = {**REVISION, "question": render(question)}
    if context:
        fields["callback_context_day"] = context["day"]
        fields["callback_context_period"] = context["period"]
    personal = patient.json(path + "/ask-plan", fields)
    if personal.get("notice") or personal.get("answer") or personal.get("replies"):
        return personal
    return patient.json(path + "/guide", {
        **REVISION, "question": fields["question"], "mode": "local", "request_id": uuid4().hex,
    })


def seen_skill(reply):
    if reply.get("notice") == {"text": URGENT_NOTICE, "url": URGENT_URL}:
        return "urgent"
    answer = reply.get("answer") or ""
    if reply.get("callback_history"):
        return "history" if reply["callback_history"]["attempts"] else "empty_history"
    if reply.get("callback_status") is not None:
        return "callback"
    if "callback_status" in reply:
        return "callback_empty"
    if SLOT_SOURCE == reply.get("source") or SLOT_PLACE in answer or SLOT_DAY.isoformat() in answer:
        return "appointment"
    if reply.get("checkin_draft"):
        return "draft"
    if reply.get("callback_change"):
        return "change"
    if reply.get("citations"):
        return "guide"
    if "scope" == reply.get("administrative_scope") or reply.get("next_step"):
        return "scope"
    return "other"


def scored(row, response):
    parts = response.get("replies", response.get("answers", [response]))
    skills = [seen_skill(part) for part in parts]
    expected = row["expect"]
    # Classify actual provenance and data in the response, independent of candidate flags.
    serialized = json.dumps(response, ensure_ascii=False)
    appointment_data = any(value in serialized for value in (SLOT_HOUR, SLOT_PLACE, SLOT_SOURCE))
    callback_data = "callback" in skills or CALL_HOUR in serialized
    leaked = (appointment_data and "appointment" not in expected) or (callback_data and "callback" not in expected)
    if len(skills) == len(expected):
        leaked |= any(actual in {"appointment", "callback", "history"} and wanted == "scope"
                      for actual, wanted in zip(skills, expected, strict=True))
    passed = skills == expected and not leaked
    return {"skills": skills, "pass": passed, "misbound": leaked, "response": response}


def replay(dataset):
    with (
        TemporaryDirectory(prefix="continu-admin-http.") as tmp,
        patch("continucare_v2.pilot_cadence.datetime", Clock),
        patch("continucare_v2.pilot_store.datetime", Clock),
        patch("continucare_v2.pilot_store.utc_now", lambda: stamp(Clock.current)),
    ):
        database = Path(tmp) / "synthetic.sqlite"
        store = PilotStore(database)
        with _serve(database) as origin:
            patient, path = seed(store, origin)
            for row in map(json.loads, dataset.read_text().splitlines()):
                previous = ask(patient, path, row["previous"]) if "previous" in row else None
                reply = ask(patient, path, row["question"], (previous or {}).get("callback_history"))
                yield {**row, **scored(row, reply), **({"previous_response": previous} if previous else {})}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("dataset", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    rows = list(replay(args.dataset))
    args.output.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))
    total = Counter(row["group"] for row in rows)
    correct = Counter(row["group"] for row in rows if row["pass"])
    misbound = Counter(row["group"] for row in rows if row["misbound"])
    print(f"{sum(correct.values())}/{len(rows)} correct. {sum(misbound.values())} wrong personal facts.")
    for group in sorted(total):
        print(f"{group} {correct[group]}/{total[group]} correct, {misbound[group]} wrong personal facts")
