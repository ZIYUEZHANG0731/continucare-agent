import csv
import os
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4
from zoneinfo import ZoneInfo

from continucare_v2.pilot_report_drafts import PatientReportDrafts
from continucare_v2.pilot_store import PilotStore

HERE = Path(__file__).resolve().parent
SHANGHAI = ZoneInfo("Asia/Shanghai")
DAY = date.fromisoformat(os.environ.get("EXAM_FIXTURE_DATE", "2026-12-03"))
EXAM_TIME = datetime.combine(DAY, time(3, 5), SHANGHAI)
AP_OLD = DAY + timedelta(days=3)
AP_NEW = DAY + timedelta(days=8)
CALL_OLD = datetime.combine(DAY + timedelta(days=1), time(11, 47), SHANGHAI)
CALL_NEW = datetime.combine(DAY + timedelta(days=2), time(16, 26), SHANGHAI)
SUB_OLD = "过道走了六步，窗台边休息。"
SUB_NEW = "走到青色长椅旁，坐下记了三笔。"
DRAFT = "合成草稿：在纸上画了两朵云。"


def stamp(point):
    return point.astimezone(UTC).isoformat()


class ExamClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return EXAM_TIME.astimezone(tz) if tz else EXAM_TIME.replace(tzinfo=None)


@contextmanager
def fixture_clock():
    with (
        patch("continucare_v2.pilot_store.datetime", ExamClock),
        patch("continucare_v2.pilot_cadence.datetime", ExamClock),
        patch("continucare_v2.pilot_store.utc_now", lambda: stamp(EXAM_TIME)),
    ):
        yield


def make_state(store, nurse_code, doctor, nurse, label, state, unverified):
    def plan(day, time_value, place):
        return {"label": label, "contact": "合成随访团队工作台", "kind": "check-appointment",
                    "appointment": day.isoformat(), "instruction": f"报到时间：{time_value}\n到诊地点：{place}",
                    "provenance": "合成签发核验"}

    previous = plan(AP_OLD, "09:51", "西楼合成诊区")
    current = plan(AP_NEW, "14:38", "东楼合成诊区")
    publication = store.publish(doctor, previous, uuid4().hex, nurse=nurse)
    visit = publication["id"]
    old_report = None
    new_report = None
    old_call = None
    new_call = None

    store.replace(doctor, visit, 1, False, current)
    revision = 2
    code = store.release_invitation(store.login(nurse_code), visit, revision, uuid4().hex)
    patient = store.login(code)
    if state == "full":
        old_at = stamp(datetime.combine(DAY - timedelta(days=2), time(8, 34), SHANGHAI))
        new_at = stamp(datetime.combine(DAY, time(1, 53), SHANGHAI))
        with patch("continucare_v2.pilot_store.utc_now", return_value=old_at):
            old_report = store.record_checkin(patient, visit, revision, "same", SUB_OLD, uuid4().hex)
        with patch("continucare_v2.pilot_store.utc_now", return_value=new_at):
            new_report = store.record_checkin(patient, visit, revision, "same", SUB_NEW, uuid4().hex)
        with store.tx(write=True) as db:
            opened = stamp(datetime.combine(DAY, time(0, 8), SHANGHAI))
            cadence_id = db.execute(
                "INSERT INTO followup_cadences (visit_id,revision,doctor_id,signed_at,starts,ends,prompt,reminder,cutoff,threshold,enabled) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?) RETURNING id",
                (visit, revision, db.execute("SELECT issued_by FROM visits WHERE id=?", (visit,)).fetchone()[0],
                 opened, DAY.isoformat(), (DAY + timedelta(days=3)).isoformat(), "08:00", "10:00", "12:00", 2, 1),
            ).fetchone()[0]
            task_id, attempt, old_call, new_call = [uuid4().hex for _ in range(4)]
            db.execute("INSERT INTO followup_cadence_tasks VALUES (?,?,?,?,?,?,?,?,?)",
                       (task_id, cadence_id, visit, "contact", DAY.isoformat(), "synthetic", opened, None, "no_answer"))
            db.execute("INSERT INTO followup_cadence_actions VALUES (?,?,?,?,?,?)",
                       (attempt, task_id, nurse, "no_answer",
                        stamp(datetime.combine(DAY, time(0, 12), SHANGHAI)), ""))
            for booking, when, minute in [(old_call, CALL_OLD, 17), (new_call, CALL_NEW, 19)]:
                at = stamp(datetime.combine(DAY, time(0, minute), SHANGHAI))
                db.execute("INSERT INTO followup_cadence_callbacks VALUES (?,?,?,?,?)",
                           (booking, task_id, nurse, at, stamp(when)))
                db.execute("INSERT INTO followup_cadence_callback_revisions VALUES (?,?,?)",
                           (booking, "a" * 64, attempt))
    if state in {"full", "draft_only"}:
        PatientReportDrafts(store).write(patient, visit, revision, 0, uuid4().hex,
                                        {"mode": "ordinary", "body": DRAFT, "trend": "same",
                                         "prepared_day": DAY.isoformat(), "revision": revision,
                                         "origin_revision": revision}, DAY)
    if unverified:
        authority = {"namespace": "synthetic-hospital", "subject": "synthetic-" + label,
                     "fingerprint": "8" * 64, "slot": {"day": AP_NEW.isoformat(), "time": "14:38",
                                                     "place": "东楼合成诊区"},
                     "reference": "synthetic-" + label}
        with store.tx(write=True) as db:
            store._write_source(db, visit, revision, authority)
            for staff_id in (nurse, db.execute("SELECT issued_by FROM visits WHERE id=?", (visit,)).fetchone()[0]):
                db.execute("INSERT INTO hospital_followup_scope (account_id,namespace,subject,label) VALUES (?,?,?,?)",
                           (staff_id, authority["namespace"], authority["subject"], "合成档案"))
    return {"code": code, "visit": visit, "revision": revision, "old_report": old_report, "new_report": new_report,
                "old_call": old_call, "new_call": new_call, "state": state, "unverified": unverified}


def prepare(db):
    store = PilotStore(db)
    _, doctor_code = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_code = store.issue_staff("合成护士", "nurse")
    doctor = store.login(doctor_code)
    profiles = {}
    with (HERE / "cases.tsv").open() as cases:
        for case in csv.DictReader(cases, delimiter="\t"):
            ident = case["id"]
            state = case["state"]
            # Even blank follow-up requires a signed plan. Model lack of a current verifiable
            # booking via an inaccessible synthetic upstream binding on those two controls.
            unavailable = ident in {"43", "45"}
            profiles[ident] = make_state(store, nurse_code, doctor, nurse_id, "合成样本" + ident,
                                         "empty" if state == "turn_clear" else state, unavailable)
            if state == "turn_clear":
                profiles[ident]["previous"] = make_state(store, nurse_code, doctor, nurse_id,
                                                         "合成上一份档案" + ident, "full", False)
    facts = {"AP_NEW": AP_NEW.isoformat(), "AP_OLD": AP_OLD.isoformat(), "CALL_NEW": stamp(CALL_NEW),
             "CALL_OLD": stamp(CALL_OLD), "SUB_NEW": SUB_NEW, "SUB_OLD": SUB_OLD, "DRAFT": DRAFT}
    return {"facts": facts, "profiles": profiles}
