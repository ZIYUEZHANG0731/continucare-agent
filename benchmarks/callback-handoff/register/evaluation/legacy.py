"""Open real pre-feature callback data with the frozen candidate and grade provenance."""

import argparse
import json
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
from evaluate import REGISTER, digest, load
from fixtures import record_day


def login(stack, origin, access):
    client = stack.enter_context(
        httpx.Client(
            base_url=origin,
            headers={"Origin": origin},
            timeout=10,
            trust_env=False,
        )
    )
    response = client.post("/api/login", json={"code": access})
    response.raise_for_status()
    client.headers["X-Continu-Actor"] = response.json()["account"]
    return client


def worker(opts):
    load(
        opts.candidate_app.resolve(), opts.candidate_manifest, opts.ward_base.resolve()
    )
    from contextlib import ExitStack

    import synthetic

    from continucare_v2.handoff import HospitalReader

    setup = json.load(sys.stdin)
    with (
        synthetic.serve(
            Path(setup["database"]), HospitalReader(setup["hospital"])
        ) as address,
        ExitStack() as stack,
    ):
        terminal = login(stack, address, setup["terminal"])
        nurse = login(stack, address, setup["nurse"])
        manual = terminal.get(
            REGISTER, params={"day": setup["day"], "visit": setup["manual_visit"]}
        )
        assert manual.status_code == 200
        [booking] = manual.json()["entries"]
        assert (
            booking["id"] == setup["manual_booking"]
            and booking["scheduled_for"] == setup["manual_at"]
        )
        assert booking["completed_at"] is None and booking["completed_by"] is None
        former = nurse.post(
            f"/api/visits/{setup['manual_visit']}/cadence/contact-receipt",
            json={
                "task": setup["task"],
                "request_id": setup["prior_attempt"],
                "operation": "attempt",
            },
        )
        assert former.status_code == 200
        assert former.json() == {"saved": True, "at": setup["recorded"]}
        register = terminal.get(
            "/api/team/plan-register", params={"number": setup["hospital_visit"]}
        )
        assert (
            register.status_code == 200
            and register.json()["entries"][0]["source"] == "hospital"
        )
        hospital = terminal.get(
            REGISTER, params={"day": setup["day"], "visit": setup["hospital_visit"]}
        )
        assert hospital.status_code == 200 and not hospital.json()["entries"]
        assert setup["hospital_booking"] not in hospital.text
    print(
        json.dumps(
            {
                "old_manual_appointment_found": True,
                "old_manual_generic_closure_is_not_exact_completion": True,
                "old_original_nurse_submission_receipt_still_verifies": True,
                "legacy_hospital_plan_visible": True,
                "legacy_hospital_appointment_without_durable_original_scope_excluded": True,
                "legacy_source_manifest_sha256": digest(opts.baseline_manifest),
                "candidate_source_manifest_sha256": digest(opts.candidate_manifest),
            }
        )
    )


def build(opts):
    Ward, synthetic, _ = load(
        opts.baseline_app.resolve(), opts.baseline_manifest, opts.ward_base.resolve()
    )
    native = synthetic.local_hospital
    upstream = []

    @contextmanager
    def observe_upstream(day):
        with native(day) as hospital:
            upstream.append(hospital.base)
            yield hospital

    with (
        TemporaryDirectory(
            dir=opts.output.resolve().parent, prefix="legacy-callback-"
        ) as temp,
        patch.object(synthetic, "local_hospital", observe_upstream),
        Ward(Path(temp), day=record_day("Q04"), population=0).online(
            seed=False
        ) as ward,
    ):
        manual = ward.start_case()
        hospital = ward.start_case(hospital=True)
        ward.set_time("17:05", tick=True)
        ward.attempt(manual, "no_answer")
        ward.attempt(hospital, "no_answer")
        ward.set_time("17:10")
        older = ward.booking(manual, "18:00")
        origin = ward.booking(hospital, "18:00")
        ward.set_time("18:05")
        marked = ward.attempt(manual, "contacted")
        ward.attempt(hospital, "contacted")
        private = {
            "database": str(ward.database),
            "hospital": upstream[0],
            "day": ward.day,
            "terminal": ward.terminal_code,
            "nurse": ward.credentials["day"],
            "manual_visit": manual.visit,
            "hospital_visit": hospital.visit,
            "manual_booking": older.id,
            "manual_at": older.at,
            "hospital_booking": origin.id,
            "prior_attempt": marked["request_id"],
            "task": marked["task"],
            "recorded": ward.stamped(),
        }
        inputs = [
            sys.executable,
            str(Path(__file__).resolve()),
            "--worker",
            "--baseline-manifest",
            str(opts.baseline_manifest),
            "--candidate-app",
            str(opts.candidate_app),
            "--candidate-manifest",
            str(opts.candidate_manifest),
            "--ward-base",
            str(opts.ward_base),
        ]
        task = subprocess.run(
            inputs,
            input=json.dumps(private),
            capture_output=True,
            check=False,
            text=True,
        )
        if task.returncode:
            print(task.stderr, file=sys.stderr)
            raise SystemExit(task.returncode)
        output = json.loads(task.stdout)
        opts.output.write_text(json.dumps(output, indent=2, ensure_ascii=False) + "\n")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--worker", action="store_true")
    p.add_argument("--baseline-app", type=Path)
    p.add_argument("--baseline-manifest", required=True, type=Path)
    p.add_argument("--candidate-app", required=True, type=Path)
    p.add_argument("--candidate-manifest", required=True, type=Path)
    p.add_argument("--ward-base", required=True, type=Path)
    p.add_argument("--output", type=Path)
    opts = p.parse_args()
    if opts.worker:
        worker(opts)
        return
    if opts.baseline_app is None or opts.output is None:
        p.error("--baseline-app and --output are required for replay")
    build(opts)


if __name__ == "__main__":
    main()
