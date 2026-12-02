"""Fit one finite policy using HTTP training; replay on a separate synthetic ward."""

import argparse
import json
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory

from facts import EXPERT, Skill
from scenarios import Cases
from scoring import evaluate

VARIANTS = {
    "revision": [
        EXPERT,
        replace(EXPERT, register="before"),
        replace(EXPERT, register="exclusive"),
        replace(EXPERT, register="head"),
        replace(EXPERT, register="head", revision_select="first"),
        replace(EXPERT, appointment_from="published_at"),
        replace(EXPERT, retry=False),
    ],
    "ownership": [
        EXPERT,
        replace(EXPERT, workbench="queue"),
        replace(EXPERT, owner_from="original"),
        replace(EXPERT, retry=False),
    ],
    "shift": [
        EXPERT,
        replace(EXPERT, window_projection="in_window"),
        replace(EXPERT, retry=False),
    ],
}


def fit(ward):
    cases = ward.cases()
    selected = {}
    records = {}
    for family, variants in VARIANTS.items():
        reports = []
        eligible = []
        tasks = [case for case in cases if case.family == family]
        for order, variant in enumerate(variants):
            report = evaluate(ward.client(ward.terminal_code), tasks, variant)
            reports.append({"candidate": asdict(variant), **report})
            score = report["scores"]["all"]
            if (
                score["complete"] == score["tasks"]
                and score["off_protocol_requests"] == 0
            ):
                eligible.append(
                    (score["request_count"], score["response_bytes"], order, variant)
                )
        if not eligible:
            raise RuntimeError(
                f"No candidate satisfied the full {family} task contract"
            )
        selected[family] = min(eligible)[-1]
        records[family] = reports
    revision, owner, shift = (
        selected[name] for name in ("revision", "ownership", "shift")
    )
    if len({current.retry for current in selected.values()}) != 1:
        raise RuntimeError("Selected families have inconsistent retry results")
    skill = replace(
        revision,
        workbench=owner.workbench,
        owner_from=owner.owner_from,
        window_projection=shift.window_projection,
    )
    return {"skill": asdict(skill), "ledger": records}


def evaluate_all(ward, skill):
    return {
        name: evaluate(ward.client(ward.terminal_code), ward.cases(), strategy)
        for name, strategy in (
            ("prior", "prior"),
            ("expert", "expert"),
            ("learned", skill),
        )
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("train", "evaluate"))
    parser.add_argument("--skill", type=Path, required=True)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    evaluation = args.phase == "evaluate"
    if evaluation and args.report is None:
        parser.error("evaluation requires --report")
    with TemporaryDirectory(prefix="continucare-ward-subfacts-") as database:
        ward = Cases(
            Path(database),
            day="2026-11-16" if evaluation else "2026-09-21",
            population=40 if evaluation else 14,
        )
        with ward.online(seed=False):
            ward.prepare_new(release=evaluation)
            if evaluation:
                skill = Skill(**json.loads(args.skill.read_text())["skill"])
                args.report.write_text(
                    json.dumps(evaluate_all(ward, skill), indent=2) + "\n"
                )
            else:
                args.skill.write_text(json.dumps(fit(ward), indent=2) + "\n")


if __name__ == "__main__":
    main()
