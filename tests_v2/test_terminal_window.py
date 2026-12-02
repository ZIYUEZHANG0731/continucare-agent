from datetime import datetime, timedelta
from uuid import uuid4

from starlette.testclient import TestClient
from test_followup_cadence import act, book, status
from test_followup_cadence import cadence as cadence  # noqa: PLC0414
from test_followup_cadence import team as team  # noqa: PLC0414
from test_followup_cadence import team_on_controlled_clock as team_on_controlled_clock  # noqa: PLC0414
from test_followup_team import reassign
from test_patient_discharge import ORIGIN, send

from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_cadence import SHANGHAI, FollowupCadence, stamp
from continucare_v2.pilot_shift import read_shift_window
from continucare_v2.pilot_store import PilotStore


def test_terminal_window_reuses_current_slot_and_callback_rules_without_writing(tmp_path, monkeypatch):
    now = datetime(2026, 11, 27, 8, tzinfo=SHANGHAI)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    monkeypatch.setattr("continucare_v2.pilot_store.datetime", Clock)
    monkeypatch.setattr("continucare_v2.pilot_store.utc_now", lambda: stamp(now))
    monkeypatch.setattr("continucare_v2.pilot_cadence.datetime", Clock)
    monkeypatch.setattr("continucare_v2.pilot_shift.utc_now", lambda: stamp(now))
    store = PilotStore(tmp_path / "synthetic.sqlite")
    _, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成护士", "nurse")
    spare_id, _ = store.issue_staff("合成交班护士", "nurse")
    _, terminal_key = store.issue_staff("合成终端", "terminal")
    doctor, nurse, terminal = map(store.login, (doctor_key, nurse_key, terminal_key))
    scheduler = FollowupCadence(store)

    def case(first, last, **options):
        plan = {"kind": "check-appointment", "label": "合成隐私姓名", "instruction": "合成内部签署事项。",
                "provenance": "合成出院签署", "contact": "010-55550123", "appointment": "2026-12-03"}
        visit = store.publish(doctor, plan, uuid4().hex, nurse=nurse_id)["id"]
        code = store.release_invitation(nurse, visit, 1, uuid4().hex)
        patient = store.login(code, role="patient")
        fields = {
            "revision": "1", "schedule": "0", "enabled": "1", "starts": first, "ends": last,
            "prompt": "09:00", "reminder": "12:00", "cutoff": "17:00", "threshold": "2", "repeat": "daily", **options,
        }
        scheduler.sign(doctor, visit, fields)
        return visit, patient, fields

    sat, sun, mon = "2026-11-28", "2026-11-29", "2026-11-30"
    saturday, monday = sat + "T00:00", mon + "T00:00"
    daily, _, _ = case(sat, sun)
    weekdays, _, _ = case(sat, mon, repeat="weekdays")
    quiet, quiet_patient, _ = case(sat, sun)
    quiet_schedule = str(scheduler.status(quiet_patient, quiet)["schedule"]["id"])
    scheduler.patient_pause(quiet_patient, quiet, int(quiet_schedule), sun, uuid4().hex)
    online, _, options = case(sat, sat)
    old_schedule = str(scheduler.status(doctor, online)["schedule"]["id"])
    scheduler.sign(doctor, online, {**options, "schedule": old_schedule, "cutoff": "16:00"})
    first, _, _ = case("2026-11-27", "2026-11-27")
    last, _, _ = case("2026-11-27", "2026-11-27")
    unscheduled, _, _ = case("2026-11-27", "2026-11-27")
    overlap, _, _ = case("2026-11-27", sun)
    now = now.replace(hour=17, minute=5)
    scheduler.tick()
    for visit, when in ((first, saturday), (last, monday), (unscheduled, None), (overlap, sat + "T12:00")):
        task = scheduler.status(nurse, visit)["tasks"][0]
        scheduler.act(nurse, visit, task["id"], "reached", uuid4().hex, "", task["basis"])
        if when:
            current = scheduler.status(nurse, visit)["tasks"][0]
            scheduler.plan_callback(nurse, visit, current["id"], when, uuid4().hex, current["basis"])
    store.withdraw(doctor, first, 1)
    store.revoke(nurse_id)

    def projection():
        return {item["id"]: item for item in read_shift_window(store, terminal, saturday, monday)["cases"]}

    def counts():
        with store.tx() as db:
            return tuple(db.execute("SELECT (SELECT count(*) FROM followup_cadence_tasks),"
                                    "(SELECT count(*) FROM followup_cadence_actions),"
                                    "(SELECT count(*) FROM access_events)").fetchone())

    before = counts()
    result = projection()
    assert counts() == before and set(result) == {daily, online, first, unscheduled, overlap}
    assert not {weekdays, quiet, last} & result.keys()
    assert result[first]["events"] == [{"kind": "callback", "at": "2026-11-27T16:00:00.000+00:00", "elapsed": False}]
    assert result[unscheduled]["events"] == [{"kind": "unscheduled", "at": None, "elapsed": False}]
    assert [event["at"] for event in result[daily]["events"]] == [
        "2026-11-28T09:00:00.000+00:00", "2026-11-29T09:00:00.000+00:00",
    ]
    assert [event["at"] for event in result[online]["events"]] == ["2026-11-28T08:00:00.000+00:00"]
    assert [event["kind"] for event in result[overlap]["events"]] == ["callback", "cutoff", "cutoff"]
    assert not result[first]["nurse_available"] and result[first]["eligible_successor"]
    store.revoke(spare_id)
    assert not projection()[first]["eligible_successor"]
    now += timedelta(days=1)
    assert projection()[online]["events"][0]["elapsed"]
    scheduler.tick()
    after = counts()
    settled = projection()
    assert counts() == after and settled[online]["events"] == [{
        "kind": "open_contact", "at": "2026-11-28T08:00:00.000+00:00", "elapsed": True,
        "contact_status": "new", "next_callback": None,
    }]
    assert [event["kind"] for event in settled[daily]["events"]] == ["open_contact", "cutoff"]
    assert [event["kind"] for event in settled[overlap]["events"]] == ["callback", "open_contact", "cutoff"]
    assert not settled[online]["nurse_available"] and not settled[online]["eligible_successor"]

    app = create_pilot_app(store.path, origin=ORIGIN)
    with TestClient(app, base_url=ORIGIN) as client:
        route = "/api/terminal/shift-window"
        assert send(client, "/api/login", {"code": doctor_key}).is_success
        assert client.get(route, params={"start": saturday, "end": monday}).status_code == 403
        assert send(client, "/api/login", {"code": terminal_key}).is_success
        result = client.get(route, params={"start": saturday, "end": monday})
        assert result.is_success and result.headers["cache-control"] == "no-store"
        assert "合成隐私姓名" not in result.text and "合成内部签署事项" not in result.text
        assert client.get(route, params={"start": monday, "end": saturday}).status_code == 400


def test_next_shift_keeps_a_missed_booked_callback_visible_until_rebooked_or_closed(
    cadence, team_on_controlled_clock, monkeypatch,
):
    fields, move, _ = cadence
    patient, old, doctor, terminal, path, visit, provision, _ = team_on_controlled_clock
    day = fields["starts"]
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    observed = move(0, 17)
    monkeypatch.setattr("continucare_v2.pilot_shift.utc_now", lambda: stamp(observed))
    first_attempt = stamp(observed)
    task = status(old, path)["tasks"][0]
    assert act(old, path, task, "no_answer").is_success
    task = status(old, path)["tasks"][0]
    assert book(old, path, task, day + "T18:00").is_success
    incoming_id, incoming = provision("nurse", "本班合成回访护士")

    def events():
        response = terminal.get("/api/terminal/shift-window", params={"start": day + "T19:00", "end": day + "T20:00"})
        assert response.is_success
        row = next((item for item in response.json()["cases"] if item["id"] == visit), None)
        if row:
            assert row["nurse"] == "本班合成回访护士"
        return row["events"] if row else []

    with incoming:
        assert reassign(terminal, visit, "nurse", incoming_id).is_success
        assert not events()
        observed = move(0, 18, 5)
        callback = stamp(observed.replace(minute=0))
        assert events() == [{
            "kind": "carried_callback", "at": callback, "elapsed": True,
            "last_attempt": first_attempt, "contact_status": "not_reached",
        }]
        task = status(incoming, path)["tasks"][0]
        assert act(incoming, path, task, "no_answer", disposition="due").is_success
        task = status(incoming, path)["tasks"][0]
        assert not task["next_callback"]
        upcoming = events()
        assert len(upcoming) == 1 and upcoming[0]["kind"] == "unscheduled"
        assert upcoming[0]["contact_status"] == "not_reached"
        assert upcoming[0]["last_attempt"] == stamp(move(0, 18, 5))
        assert book(incoming, path, task, day + "T19:15").is_success
        booked = events()
        assert len(booked) == 1 and booked[0]["kind"] == "callback"
        assert booked[0]["contact_status"] == "not_reached"
        observed = move(0, 19, 15)
        task = status(incoming, path)["tasks"][0]
        assert act(incoming, path, task, "contacted").is_success
        assert not events()


def test_next_shift_carries_one_unhandled_missing_checkin_without_counting_it_twice(
    cadence, team_on_controlled_clock, monkeypatch,
):
    fields, move, _ = cadence
    patient, _, doctor, terminal, path, visit, provision, _ = team_on_controlled_clock
    day = fields["starts"]
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    cutoff = move(0, 17)
    observed = move(0, 18)
    monkeypatch.setattr("continucare_v2.pilot_shift.utc_now", lambda: stamp(observed))
    incoming_id, incoming = provision("nurse", "合成夜班护士")

    def read(start, end):
        result = terminal.get("/api/terminal/shift-window", params={"start": day + "T" + start, "end": day + "T" + end})
        assert result.is_success
        return result.json()

    with incoming:
        assert reassign(terminal, visit, "nurse", incoming_id).is_success
        old = read("16:00", "18:00")
        assert old["checkins"]["unreported"] == 1
        assert [event["kind"] for event in old["cases"][0]["events"]] == ["open_contact"]
        current = read("18:00", "22:00")
        assert current["checkins"]["total"] == 0
        assert len(current["cases"]) == 1
        row = current["cases"][0]
        assert row["id"] == visit and row["nurse"] == "合成夜班护士"
        assert row["events"] == [{"kind": "carried_contact", "at": stamp(cutoff), "elapsed": True}]
        task = status(incoming, path)["tasks"][0]
        assert act(incoming, path, task, "contacted").is_success
        assert not read("18:00", "22:00")["cases"]
