"""Train a read-only terminal skill and compare policies in independent synthetic wards."""

import argparse
import json
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

from policy import EXPERT, UI, Score, restore_skill, run_recipe, train
from synthetic import Ward


def write_json(path, payload):
    serialized = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    if path:
        path.write_text(serialized)
    else:
        print(serialized, end="")


def verify(ward, tasks, policies):
    report = {}
    for name, strategy in policies.items():
        scores = {"all": Score()}
        misses = []
        client = ward.client(ward.terminal_code)
        for task in tasks:
            answer, trace = run_recipe(client, strategy[task.goal], task.inputs)
            scores["all"].record(task.expected, answer, trace)
            scores.setdefault(task.goal, Score()).record(task.expected, answer, trace)
            if answer != task.expected:
                misses.append(
                    {
                        "scenario": task.name,
                        "kind": "unfounded_answer"
                        if task.expected is None
                        else "missed_facts",
                        "trace": trace,
                    }
                )
        report[name] = {
            "scores": {key: asdict(value) for key, value in scores.items()},
            "misses": misses,
        }
    return report


def fit(path):
    with (
        TemporaryDirectory(prefix="continucare-terminal-training-") as directory,
        Ward(Path(directory), day="2026-10-12", population=12).online() as ward,
    ):
        skills, ledger = train(ward, ward.tasks(train=True))
    write_json(
        path,
        {
            "skills": {key: asdict(value) for key, value in skills.items()},
            "ledger": ledger,
        },
    )


def evaluate(path, report):
    skills = restore_skill(json.loads(path.read_text())["skills"])
    policies = {"ui": UI, "expert": EXPERT, "learned": skills}
    results = {"environments": []}
    for scale, day in ((22, "2026-10-22"), (170, "2026-10-30")):
        with (
            TemporaryDirectory(prefix="continucare-terminal-holdout-") as directory,
            Ward(Path(directory), day=day, population=scale).online() as ward,
        ):
            before = verify(ward, ward.tasks(), policies)
            ward.change()
            after = verify(ward, ward.tasks(second=True), policies)
        results["environments"].append(
            {"visits": scale, "before": before, "after": after}
        )
    write_json(report, results)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("train", "evaluate"))
    parser.add_argument("--skill", type=Path, required=True)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    if args.phase == "train":
        fit(args.skill)
    else:
        evaluate(args.skill, args.report)


if __name__ == "__main__":
    main()
