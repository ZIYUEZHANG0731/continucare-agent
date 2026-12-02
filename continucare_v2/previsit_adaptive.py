"""Use anonymous saved field combinations to select fresh synthetic submission probes."""

import argparse
import json
import re
from itertools import combinations
from pathlib import Path

from .previsit_rehearsal import ACCEPTANCE, PAPER, assess, digest, replay


def profile_counts(profile: object) -> dict[int, int]:
    if (not isinstance(profile, dict) or set(profile) != {"schema", "manifest", "patterns"}
            or profile["schema"] != "previsit-paper-shapes/v1" or not isinstance(profile["manifest"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", profile["manifest"])
            or not isinstance(profile["patterns"], list) or len(profile["patterns"]) > 8):
        raise ValueError("请输入终端导出的纸面字段组合文件。")
    counts = {}
    for row in profile["patterns"]:
        if not isinstance(row, dict) or set(row) != {"present", "enabled_saves", "disabled_saves"}:
            raise ValueError("字段组合记录格式无效。")
        present = row["present"]
        if not isinstance(present, list) or present != [field for field in PAPER if field in present]:
            raise ValueError("字段组合只能包含已审核的三种纸面字段。")
        values = row["enabled_saves"], row["disabled_saves"]
        if any(type(n) is not int or not 0 <= n < 2**63 for n in values) or not sum(values):
            raise ValueError("保存次数无效。")
        shape = sum(1 << bit for bit, field in enumerate(PAPER) if field in present)
        if shape in counts:
            raise ValueError("字段组合重复。")
        counts[shape] = sum(values)
    return counts


def fields(shape: int) -> tuple[str, ...]:
    return tuple(name for bit, name in enumerate(PAPER) if shape & (1 << bit))


def blocks(rule: int, shape: int) -> bool:
    return bool(shape & rule) and shape & rule != rule


def probe(shapes: list[int]) -> list[dict]:
    cases = {f"paper-{shape}": (fields(shape), "ready") for shape in shapes}
    return replay(cases, ())


def observation(trace, shape):
    if (not isinstance(trace, dict) or trace.get("case") != f"paper-{shape}"
            or trace.get("paper_present") != list(fields(shape)) or trace.get("actions") != ["confirm_submission"]):
        return None
    pair = trace.get("outcome"), trace.get("submit_status")
    if pair == ("submitted", 200):
        return False
    if pair == ("paper_incomplete", 400):
        return True
    return None


def discover(counts, observe=probe):
    # Hypotheses are limited to the existing optional inputs, including no dependency.
    rules = [0, *(sum(group) for n in (2, 3) for group in combinations((1, 2, 4), n))]
    result = {"starting_hypotheses": len(rules), "controls": [], "steps": [], "decision": "insufficient_samples", "fields": []}
    if not counts:
        return result
    controls = observe([0, 7])
    result["controls"] = controls
    if len(controls) != 2 or any(observation(row, shape) is not False for row, shape in zip(controls, (0, 7), strict=True)):
        result["decision"] = "unverified_controls"
        return result
    remaining = set(range(1, 7))
    while len(rules) > 1:
        priorities = {}
        for shape in remaining:
            blocked = sum(blocks(rule, shape) for rule in rules)
            priorities[shape] = min(blocked, len(rules) - blocked), counts.get(shape, 0), -shape
        choice = max(remaining, key=priorities.__getitem__)
        if priorities[choice][0] == 0:
            result["decision"] = "indistinguishable"
            return result
        remaining.remove(choice)
        traces = observe([choice])
        answer = observation(traces[0], choice) if len(traces) == 1 else None
        if answer is None:
            result["decision"] = "unverified_probe"
            return result
        rules = [rule for rule in rules if blocks(rule, choice) == answer]
        result["steps"].append({"shape": list(fields(choice)), "local_saves": counts.get(choice, 0),
                                "trace": traces[0], "remaining_hypotheses": len(rules)})
    result.update(decision="compare" if rules[0] else "no_dependency", fields=list(fields(rules[0])))
    return result


def rehearse(profile: dict) -> dict:
    counts = profile_counts(profile)
    discovery = discover(counts)
    report = {"schema": "previsit-profile-rehearsal/v1", "profile_digest": digest(profile),
              "local_saves": sum(counts.values()), "discovery": discovery, "gate": "abstained"}
    if discovery["decision"] == "compare":
        baseline = replay(ACCEPTANCE, ())
        trial = replay(ACCEPTANCE, tuple(discovery["fields"]))
        comparison = assess(baseline, trial)
        report.update(gate=comparison["gate"], regression={"acceptance_digest": digest(ACCEPTANCE),
                      "baseline": baseline, "candidate": trial, **comparison})
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, required=True, help="医院终端导出的匿名字段组合。")
    parser.add_argument("--output", type=Path, required=True, help="新建 JSON 文件，保存活动探针与对照。")
    args = parser.parse_args()
    try:
        if args.output.exists():
            raise FileExistsError("输出文件已存在。")
        outcome = rehearse(json.loads(args.profile.read_text(encoding="utf-8")))
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump(outcome, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps({"gate": outcome["gate"], "probes": len(outcome["discovery"]["steps"])}, ensure_ascii=False))
    raise SystemExit(0 if outcome["gate"] == "passed" else 1)
