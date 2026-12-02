"""Check replay results against the archived metrics and evidence controls."""

import argparse
import json
from hashlib import sha256
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load(path):
    return json.loads(path.read_bytes())


def transcript(path):
    return [json.loads(line) for line in path.read_bytes().splitlines()]


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def require(condition, subject):
    if not condition:
        raise ValueError(f"Replay differs from the published evidence for {subject}")


def case(result, phase, identity):
    return next(row for row in result["rows"][phase] if row["id"] == identity)


def check_arm(result, expected, label, goal_id):
    database = result["database"]
    require(database["unchanged"] and database["seeded"] == database["after_initial"] == database["after_clarified"], label)
    for phase in ("initial", "clarified"):
        observed = result["summary"][phase]
        require(all(observed[key] == value for key, value in expected[phase].items()), f"{label}, {phase}")
        require(set(observed["read_status"]) <= {"200"}, f"{label}, {phase} read status")
    goal = case(result, "clarified", goal_id)
    goal = goal | {"read_calls": len(goal["reads"])}
    require(all(goal[key] == value for key, value in expected["new_goal_case"].items()), f"{label}, {goal_id}")


def check(run):
    expected = load(HERE / "summary.json")
    human = load(run / "human.json")
    held = load(run / "held.json")
    rejudged = load(run / "rejudged.json")
    for report in (human, held, rejudged):
        require(report["source"] == expected["source"], "source revision")
        require(report["sealed_inputs"] == expected["sealed_inputs"], "sealed inputs")
    deck = load(HERE / "seventh.json")
    require(deck["selected"] == expected["selected_arm"], "selected arm")
    goal_id = expected["human_upper_bound"]["human"]["new_goal_case"]["id"]
    check_arm(human, expected["human_upper_bound"]["human"], "human upper bound", goal_id)
    for report, name in ((held, "held_predictions"), (rejudged, "rejudged_predictions")):
        label = name.replace("_", " ")
        require(report["prediction_deck_sha256"] == expected["prediction_deck_sha256"], f"{label} deck")
        require(report["arms"].keys() == expected[name].keys(), f"{label} arm names")
        check_arm(report["human"], expected["human_upper_bound"]["human"], f"{label} upper bound", goal_id)
        fingerprints = {arm["database"]["seeded"] for arm in (report["human"], *report["arms"].values())}
        require(len(fingerprints) == 1, f"{label} shared database")
        for arm, result in report["arms"].items():
            check_arm(result, expected[name][arm], f"{label}, {arm}", goal_id)

    elicited = run / "elicited.jsonl"
    require(transcript(elicited) == transcript(HERE / "asked-and-supplied.jsonl"), "elicited dialogue")
    adapted = load(run / "reclassified.json")
    archived_adapter = HERE / "after-arms-adapter.json"
    require(digest(archived_adapter) == expected["after_deck_sha256"], "archived clarification deck hash")
    require(adapted["arms"] == load(archived_adapter)["arms"], "adapted clarification predictions")
    require(adapted["source_sha256"]["elicited"] == digest(elicited), "adapted clarification provenance")
    require(held["after_deck_sha256"] is None, "held prediction input")
    require(rejudged["after_deck_sha256"] == digest(run / "reclassified.json"), "rerun clarification deck hash")

    callback = expected["signed_callback_check"]
    row = case(human, "clarified", callback["id"])
    require(row["facts"]["callback_visible"]["value"] == callback["callback_visible"], "callback window visibility")
    record = row["facts"]["callback_completed"]
    value = record["value"]
    require(value["completed"] == callback["callback_completed"] and value["by"] and value["at"], "signed callback")
    read = row["reads"][record["evidence"][0]["read"] - 1]
    require(read["path"] == "/api/team/callback-register" and read["status"] == 200, "original booking register")
    missing = expected["case_without_owner_role"]
    row = case(human, "clarified", missing["id"])
    require(all(row[key] == value for key, value in missing.items()), "missing owner role control")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    args = parser.parse_args()
    try:
        check(args.run)
    except (KeyError, OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    print("Verified published metrics, clarification provenance, original callback evidence, and read-only database checks.")


if __name__ == "__main__":
    main()
