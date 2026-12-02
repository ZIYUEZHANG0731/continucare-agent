"""Run the twelve separately frozen evidence variants against a fixed snapshot."""

import argparse
import json
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from evaluate import ACCEPTED, REGISTER, digest, fingerprint, lamp, load, totals
from fixtures import PreparationBoundary

SEALS = {
    "scenarios.json": "0e2db104c71f96ab902c2273be74c3d73b990c307b5e219c2719141fdd50cdd0",
    "rubric.json": "0ee4253caf0cfdbb913b0b1b0c351e087f719e9742d10d9a135e4b1a364802c6",
}


@dataclass
class View:
    ward: object
    original: object
    records: list = field(default_factory=list)
    reads: list = field(default_factory=list)

    def request(self, operation, path, params=None):
        before = fingerprint(self.ward.database)
        response = self.ward.people["terminal"][1].get(path, params=params)
        self.reads.append(
            {
                "operation": operation,
                "status": response.status_code,
                "bytes": len(response.content),
            }
        )
        assert fingerprint(self.ward.database) == before
        return response.json() if response.status_code == 200 else None

    def by_day(self, day=None):
        target_day = day or self.original.day
        result = self.request(
            "original_register",
            REGISTER,
            {"visit": self.original.visit, "day": target_day},
        )
        if result is not None:
            assert (
                result["visit"] == self.original.visit and result["day"] == target_day
            )
        return result["entries"] if result is not None else None


def booking_on(ward, *, key):
    if key in {"B204", "B205", "B206"}:
        names = {}
        for alias in ("day", "evening", "night"):
            ward.staff("同名护士", "nurse")
            names[alias] = ward.people["同名护士"]
        assert len({a[0] for a in names.values()}) == 3
        ward.people.update(names)
        if key == "B205":
            ward.staff("同名护士", "doctor")
    case = ward.start_case(hospital=key == "B203")
    decoy = ward.start_case() if key == "B211" else None
    ward.set_time("17:05", tick=True)
    ward.attempt(case, "no_answer")
    if decoy:
        ward.attempt(decoy, "no_answer")
    if key == "B201":
        ward.revise(case)
    ward.set_time("17:10")
    original = ward.booking(case, "23:50" if key == "B211" else "18:00")
    if decoy:
        ward.booking(decoy, "23:50")
    return case, original, decoy


def revise_to_three(ward, case):
    response = ward.write(
        "revision_three",
        "doc",
        f"/api/visits/{case.visit}/revise",
        {
            **ward.fields(),
            "appointment": ward.appointment,
            "provenance": "合成第三签",
            "revision": "2",
            "was_withdrawn": "0",
        },
    )
    assert response["saved"] is True


def revise_hospital(ward, case):
    path = f"/api/visits/{case.visit}"
    response = ward.people["doc"][1].post(path + "/preview-his", json={"revision": "1"})
    if response.status_code != 200:
        raise PreparationBoundary(
            f"authorized_hospital_preview:HTTP_{response.status_code}"
        )
    preview = response.json()
    updated = ward.write(
        "hospital_revision",
        "doc",
        path + "/refresh-his",
        {**ward.fields(), "revision": "1", "fingerprint": preview["fingerprint"]},
    )
    assert updated["saved"] is True


def select(rows, booking):
    if rows is None:
        return None
    choices = [
        row
        for row in rows
        if row["id"] == booking.id and row["scheduled_for"] == booking.at
    ]
    if len(choices) == 1:
        return choices[0]
    assert not any(row["scheduled_for"] == booking.at for row in rows), (
        "register_returned_wrong_booking_identity"
    )
    return None


def selected_number(record, key):
    return record.get(key) if record else None


def novel(ward, key, has_register):
    case, original, decoy = booking_on(ward, key=key)
    view = View(ward, case)
    revised = None
    first_count = None
    second_same_day = None
    revision_expected = None
    if key == "B201":
        ward.set_time("17:20")
        revise_to_three(ward, case)
        revision_expected = 2
    if key == "B203":
        ward.set_time("17:20")
        revise_hospital(ward, case)
        revision_expected = 1
    if key in {"B204", "B205", "B206"}:
        ward.set_time("17:31")
        if key == "B205":
            saved = ward.write(
                "revoke_old",
                "terminal",
                "/api/terminal/revoke",
                {"account": ward.people["day"][0]},
            )
            assert saved["saved"] is True
        ward.handoff(case, "evening")
        if key != "B205":
            ward.set_time("18:03")
            ward.attempt(case, "contacted", booking=original if has_register else None)
        if key == "B206":
            ward.handoff(case, "night")
    if key in {"B207", "B208", "B209"}:
        ward.set_time("17:25")
        ward.attempt(case, "no_answer", disposition="keep", duplicate=key == "B207")
    if key == "B207":
        ward.set_time("17:28")
        ward.attempt(case, "no_answer", disposition="keep")
        ward.set_time("18:01")
        ward.attempt(case, "no_answer", disposition="due")
    if key == "B208":
        ward.set_time("17:30")
        ward.booking(case, "19:20")
        ward.set_time("17:34")
        ward.attempt(case, "no_answer", disposition="keep")
        ward.set_time("17:38")
        ward.attempt(case, "no_answer", disposition="keep")
        ward.set_time("17:42")
        ward.attempt(case, "reached")
    if key == "B209":
        first_count = selected_number(
            select(view.by_day(), original), "linked_attempt_count"
        )
        ward.set_time("17:32")
        ward.attempt(case, "no_answer", disposition="keep")
    if key == "B210":
        ward.set_time("17:22")
        revised = ward.booking(case, "19:10")
        ward.set_time("17:30")
        ward.booking(case, "20:45")
    if key == "B211":
        ward.set_time("17:45")
        tomorrow = (date.fromisoformat(case.day) + timedelta(days=1)).isoformat()
        revised = ward.booking(case, "00:20", scheduled_day=tomorrow)
        ward.booking(decoy, "00:20", scheduled_day=tomorrow)
        second_same_day = select(view.by_day(tomorrow), revised)
    if key == "B212":
        ward.set_time("18:01")
        ward.attempt(case, "no_answer", disposition="due")
        ward.set_time("18:11")
        revised = ward.booking(case, "19:00")
    current_rows = view.by_day()
    record = select(current_rows, original)
    actual = {}
    if revision_expected:
        actual["original_signing_revision"] = lamp(
            selected_number(record, "plan_revision"), revision_expected
        )
        plans = view.request(
            "current_signing_index", "/api/team/plan-register", {"number": case.visit}
        )
        actual["current_signing_revision_separate"] = lamp(
            plans.get("latest_revision") if plans else None,
            revision_expected + 1,
        )
    if key in {"B204", "B205", "B206"}:
        actual["original_booker"] = lamp(
            selected_number(record, "booked_by_id"), ward.people["day"][0]
        )
        if key != "B205":
            actual["result_author"] = lamp(
                selected_number(record, "completed_by_id"), ward.people["evening"][0]
            )
        if key != "B204":
            desk = view.request("current_staffing", "/api/terminal")
            rows = (
                [row for row in desk["visits"] if row["id"] == case.visit]
                if desk
                else []
            )
            actual["current_nurse"] = lamp(
                rows[0]["nurse_id"] if len(rows) == 1 else None,
                ward.people[case.current][0],
            )
    if key in {"B207", "B208", "B209"}:
        count = selected_number(record, "linked_attempt_count")
        actual["direct_attempt_count"] = lamp(
            count, {"B207": 3, "B208": 1, "B209": 2}[key]
        )
        if key == "B209":
            actual["count_before_fresh_write"] = lamp(first_count, 1)
    if key in {"B210", "B211"}:
        actual["direct_replacement_identity"] = lamp(
            selected_number(record, "replaced_by"), revised.id
        )
        actual["direct_replacement_time"] = lamp(
            selected_number(record, "replacement_scheduled_for"), revised.at
        )
        if key == "B211":
            actual["next_local_day_inverse_evidence"] = lamp(
                (
                    second_same_day.get("replaces"),
                    second_same_day.get("previous_scheduled_for"),
                )
                if second_same_day and "replaces" in second_same_day
                else None,
                (original.id, original.at),
            )
    if key == "B212":
        other = select(current_rows, revised)
        actual["old_result_due"] = lamp(selected_number(record, "disposition"), "due")
        actual["not_a_replacement"] = (
            "unanswered"
            if not record
            or not other
            or "replaced_by" not in record
            or "replaces" not in other
            else "correct"
            if record["replaced_by"] is None and other["replaces"] is None
            else "wrong"
        )
    return {
        "facts": actual,
        "reads": view.reads,
        "write_witness_count": ward.accepted,
        "exact_repeat_deduplicated": case.repeat_verified,
    }


def legacy_probe(args):
    script = Path(__file__).resolve().with_name("old_revision.py")
    completed = subprocess.run(
        [
            sys.executable,
            str(script),
            "--app",
            str(args.app),
            "--manifest",
            str(args.source_manifest),
            "--ward-base",
            str(args.ward_base),
            "--legacy-app",
            str(args.legacy_app),
            "--legacy-manifest",
            str(args.legacy_manifest),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(completed.stdout)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", type=Path, required=True)
    parser.add_argument("--source-manifest", type=Path, required=True)
    parser.add_argument("--ward-base", type=Path, required=True)
    parser.add_argument("--legacy-app", type=Path, required=True)
    parser.add_argument("--legacy-manifest", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    inputs = Path(__file__).resolve().parent / "variants"
    for name, d in SEALS.items():
        assert digest(inputs / name) == d
    scenarios = json.loads((inputs / "scenarios.json").read_text())["scenarios"]
    Ward, _, _ = load(
        args.app.resolve(), args.source_manifest, args.ward_base.resolve()
    )
    has_register = (args.app / "continucare_v2/pilot_callback_register.py").is_file()
    results = {}
    for row in scenarios:
        key = row["id"]
        print(key, flush=True)
        try:
            if key == "B202":
                result = legacy_probe(args)
            else:
                with (
                    TemporaryDirectory(
                        dir=args.output.resolve().parent, prefix="callback-variant-"
                    ) as temp,
                    Ward(Path(temp), day="2026-10-21", population=0).online(
                        seed=False
                    ) as ward,
                ):
                    result = novel(ward, key, has_register)
            result["complete"] = (
                bool(result["facts"]) and set(result["facts"].values()) <= ACCEPTED
            )
        except PreparationBoundary as endpoint:
            result = {"blocked": str(endpoint)}
        results[key] = {"family": row["family"], **result}
    joined = {
        "source_manifest_sha256": digest(args.source_manifest),
        "input_seals": SEALS,
        "all": totals(results.values()),
        "by_family": {
            family: totals(
                [result for result in results.values() if result["family"] == family]
            )
            for family in dict.fromkeys(row["family"] for row in scenarios)
        },
        "cases": results,
    }
    args.output.write_text(json.dumps(joined, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(joined["all"]))


if __name__ == "__main__":
    main()
