"""Use anonymous saved field combinations to select fresh synthetic submission probes."""

import argparse
import json
import os
import re
from hashlib import sha256
from itertools import combinations
from pathlib import Path
from tempfile import NamedTemporaryFile

from .previsit_rehearsal import ACCEPTANCE, PAPER, assess, digest, replay

CONTROLS = (0, 7)
HYPOTHESES = (0, *(sum(group) for n in (2, 3) for group in combinations((1, 2, 4), n)))
MAX_PROBES = 1 << len(PAPER)
VERIFICATION_CASES = 7
BUDGET_REPORT = "previsit-profile-rehearsal/v2"
NOT_VERIFIED = {"status": "not_run"}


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


def _probe_priority(shape, rules, counts):
    blocked = sum(blocks(rule, shape) for rule in rules)
    return min(blocked, len(rules) - blocked), counts.get(shape, 0), -shape


def _discovery_report():
    return {"starting_hypotheses": len(HYPOTHESES), "controls": [], "steps": [],
            "decision": "insufficient_samples", "fields": []}


def discover(counts, observe=probe):
    # Hypotheses are limited to the existing optional inputs, including no dependency.
    rules = list(HYPOTHESES)
    result = _discovery_report()
    if not counts:
        return result
    controls = observe(list(CONTROLS))
    result["controls"] = controls
    if len(controls) != 2 or any(observation(row, shape) is not False for row, shape in zip(controls, CONTROLS, strict=True)):
        result["decision"] = "unverified_controls"
        return result
    remaining = set(range(1, 7))
    while len(rules) > 1:
        priorities = {shape: _probe_priority(shape, rules, counts) for shape in remaining}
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


def _code_versions():
    """Bind local reports to the Python and SQL used by the synthetic API and evaluator."""
    sources = {}
    for path in sorted(Path(__file__).resolve().parent.iterdir()):
        if re.fullmatch(r"[a-z0-9_]+\.(py|sql)", path.name) and path.is_file():
            sources[path.name] = sha256(path.read_bytes()).hexdigest()
    evaluation = {name: sources.pop(name) for name in ("previsit_adaptive.py", "previsit_rehearsal.py")}
    return {"application": digest(sources), "evaluation": digest([evaluation, list(ACCEPTANCE.items())])}


def _bounded_discovery(counts, budget, history, observe):
    """Reconstruct the prefix first, then run only probes the cumulative cap permits."""
    result = _discovery_report()
    rules, remaining = list(HYPOTHESES), set(range(1, 7))
    used = 0
    while counts:
        control = len(result["controls"]) < len(CONTROLS)
        if control:
            shape = CONTROLS[len(result["controls"])]
        elif len(rules) == 1:
            result.update(decision="compare" if rules[0] else "no_dependency", fields=list(fields(rules[0])))
            break
        else:
            shape = max(remaining, key=lambda choice: _probe_priority(choice, rules, counts))
            if not _probe_priority(shape, rules, counts)[0]:
                result["decision"] = "indistinguishable"
                break
        if used == budget:
            result["decision"] = "budget_exhausted"
            break

        from_history = used < len(history)
        if from_history:
            row = history[used]
        elif observe is not None:
            try:
                traces = observe([shape])
                row = traces[0] if isinstance(traces, list) and len(traces) == 1 else None
            except Exception:  # noqa: BLE001 — isolate synthetic failures from retained evidence
                row = None
        else:
            raise ValueError("续跑报告缺少预算内已完成的探测证据。")
        used += 1
        expected = {"case", "paper_present", "actions", "outcome", "submit_status"}
        answer = (observation(row, shape)
                  if isinstance(row, dict) and row.keys() == expected and type(row["submit_status"]) is int else None)
        if answer is None or (control and answer):
            if from_history:
                raise ValueError("续跑报告的探测顺序或证据无效。")
            result["decision"] = "unverified_controls" if control else "unverified_probe"
            result["failed_shape"] = list(fields(shape))
            break
        if control:
            result["controls"].append(row)
        else:
            remaining.remove(shape)
            rules = [rule for rule in rules if blocks(rule, shape) == answer]
            result["steps"].append({"shape": list(fields(shape)), "local_saves": counts.get(shape, 0),
                                    "trace": row, "remaining_hypotheses": len(rules)})

    if len(history) > used:
        raise ValueError("续跑报告含有超出已完成步骤的探测证据。")
    result.update(remaining_hypotheses=len(rules), resumable=result["decision"] == "budget_exhausted")
    return result, used


def _verification_arm(traces):
    """Accept only the frozen cases and response shapes the evaluator understands."""
    if not isinstance(traces, list) or len(traces) != len(ACCEPTANCE):
        return False
    for row, (name, (present, context)) in zip(traces, ACCEPTANCE.items(), strict=True):
        if not isinstance(row, dict) or row.get("case") != name or row.get("paper_present") != list(present):
            return False
        common = {"case", "paper_present", "actions", "outcome"}
        if context == "urgent":
            if row.keys() != common or row["actions"] != ["urgent_help"] or row["outcome"] != "urgent_notice":
                return False
            continue
        if row.keys() != common | {"submit_status"}:
            return False
        actions = row["actions"]
        eligible = set[str](PAPER).difference(present) if present else set()
        if context == "missing_daily":
            eligible.add("daily")
        if (not isinstance(actions, list) or not actions or actions[-1] != "confirm_submission"
                or any(not isinstance(action, str) or action not in eligible for action in actions[:-1])
                or len(set(actions)) != len(actions) or type(row["submit_status"]) is not int
                or (row["outcome"], row["submit_status"]) not in (("submitted", 200), ("paper_incomplete", 400))):
            return False
        if (not present or present == PAPER) and row["outcome"] != "submitted":
            return False
    return True


def _verification_summary(baseline, candidate):
    comparison = assess(baseline, candidate)
    return {"status": comparison["gate"], "acceptance_digest": digest(ACCEPTANCE),
            "attempted_arms": ["baseline", "candidate"], "baseline": baseline, "candidate": candidate, **comparison}


def _verify(fields_to_test):
    result = {"status": "invalid", "acceptance_digest": digest(ACCEPTANCE), "attempted_arms": []}
    for arm, skill in (("baseline", ()), ("candidate", fields_to_test)):
        result["attempted_arms"].append(arm)
        try:
            traces = replay(ACCEPTANCE, skill)
        except Exception:  # noqa: BLE001 — an incomplete synthetic arm cannot pass or be resumed
            return result
        if not _verification_arm(traces):
            return result
        result[arm] = traces
    return _verification_summary(result["baseline"], result["candidate"])


def _verification_cost(verification, previous_arms=0):
    arms = verification.get("attempted_arms", [])
    size = VERIFICATION_CASES
    baseline = sum("submit_status" in row for row in verification.get("baseline", []))
    candidate = sum("submit_status" in row for row in verification.get("candidate", []))
    return {"cases_per_arm": size, "previous_cases": previous_arms * size,
            "new_cases": (len(arms) - previous_arms) * size, "total_cases": len(arms) * size,
            "recorded_submissions": baseline + candidate}


def _gate(discovery, verification):
    if verification["status"] == "invalid":
        return "rejected"
    if verification["status"] in ("passed", "rejected"):
        return verification["status"]
    if discovery["decision"] in ("budget_exhausted", "compare"):
        return "pending"
    return "abstained"


def _resume_evidence(report, context, counts):
    invalid = "续跑报告的格式、原始探测证据或校验摘要无效。"
    if not isinstance(report, dict) or set(report) != {
        *context, "probe_budget", "discovery", "verification", "costs", "gate", "promotion_allowed", "report_digest"
    }:
        raise ValueError(invalid)
    if digest({k: v for k, v in report.items() if k != "report_digest"}) != report["report_digest"]:
        raise ValueError(invalid)
    if report["schema"] != BUDGET_REPORT or any(report[key] != value for key, value in context.items()):
        raise ValueError("匿名档案或清单、应用代码或评估版本已变化。请重新开始。")

    try:
        budget = report["probe_budget"]
        discovery, verification = report["discovery"], report["verification"]
        if type(budget) is not int or budget < 0 or discovery["decision"] not in (
            "budget_exhausted", "compare", "no_dependency", "insufficient_samples"
        ):
            raise ValueError(invalid)
        history = [*discovery["controls"], *(step["trace"] for step in discovery["steps"])]
        restored, used = _bounded_discovery(counts, budget, history, None)
        if digest(restored) != digest(discovery):
            raise ValueError(invalid)

        previous = report["costs"]["discovery"]["previous_submissions"]
        if type(previous) is not int or not 0 <= previous <= used:
            raise ValueError(invalid)
        verification_cases = report["costs"]["verification"]["previous_cases"]
        if verification == NOT_VERIFIED and type(verification_cases) is int and verification_cases == 0:
            previous_arms = 0
        elif (restored["decision"] == "compare" and verification["status"] in ("passed", "rejected")
              and _verification_arm(verification["baseline"]) and _verification_arm(verification["candidate"])
              and digest(verification) == digest(_verification_summary(verification["baseline"], verification["candidate"]))
              and type(verification_cases) is int and verification_cases in (0, 2 * VERIFICATION_CASES)):
            previous_arms = verification_cases // VERIFICATION_CASES
        else:
            raise ValueError(invalid)

        costs = {"discovery": _discovery_cost(budget, previous, used),
                 "verification": _verification_cost(verification, previous_arms)}
        if (digest(costs) != digest(report["costs"]) or report["gate"] != _gate(restored, verification)
                or report["promotion_allowed"] is not False):
            raise ValueError(invalid)
    except (KeyError, TypeError, IndexError) as exc:
        raise ValueError(invalid) from exc
    return budget, history, verification


def _discovery_cost(budget, previous, used):
    return {"budget": budget, "previous_submissions": previous, "new_submissions": used - previous,
            "total_submissions": used}


def budgeted_rehearsal(profile: dict, *, budget: int | None = None, resume=None, verify=False) -> dict:
    if budget is not None and (type(budget) is not int or budget < 0):
        raise ValueError("预算必须是非负整数。")
    if len(ACCEPTANCE) != VERIFICATION_CASES:
        raise ValueError("固定对照集必须包含七项。")
    counts = profile_counts(profile)
    versions = _code_versions()
    context = {"schema": BUDGET_REPORT, "profile_digest": digest(profile), "profile_manifest": profile["manifest"],
               "versions": versions, "local_saves": sum(counts.values())}
    previous_budget, history, verification = (
        (0, [], NOT_VERIFIED.copy()) if resume is None else _resume_evidence(resume, context, counts)
    )
    if budget is None:
        budget = MAX_PROBES if resume is None else previous_budget
    if budget < previous_budget:
        raise ValueError("续跑的累计预算不得低于原报告的上限。")

    discovery, used = _bounded_discovery(counts, budget, history, probe)
    previous_arms = len(verification.get("attempted_arms", []))
    if verify and verification == NOT_VERIFIED and discovery["decision"] == "compare":
        verification = _verify(tuple(discovery["fields"]))
    if _code_versions() != versions:
        raise ValueError("演练期间的应用代码或评估版本已变化。请重新开始。")
    report = {**context, "probe_budget": budget, "discovery": discovery, "verification": verification,
              "costs": {"discovery": _discovery_cost(budget, len(history), used),
                        "verification": _verification_cost(verification, previous_arms)},
              "gate": _gate(discovery, verification), "promotion_allowed": False}
    return {**report, "report_digest": digest(report)}


def _unique_json_fields(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("JSON 对象包含重复字段。")
    return result


def _invalid_json_number(_):
    raise ValueError("JSON 包含无效数字。")


def _read_json(path):
    with path.open("rb") as stream:
        raw = stream.read((1 << 20) + 1)
    if len(raw) > 1 << 20:
        raise ValueError("报告或匿名档案文件过大。")
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_json_fields, parse_constant=_invalid_json_number)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, required=True, help="医院终端导出的匿名字段组合。")
    parser.add_argument("--output", type=Path, required=True, help="新建 JSON 文件，保存活动探针与对照。")
    parser.add_argument("--probe-budget", type=int, metavar="N", help="累计探测提交上限，含两项对照及已完成证据。")
    parser.add_argument("--resume", type=Path, metavar="REPORT", help="继续使用已核验的第 2 版报告，输出到新文件。")
    parser.add_argument("--verify", action="store_true", help="用固定七项分别对照原提示及候选，单独计量。")
    args = parser.parse_args(argv)
    budgeted = args.probe_budget is not None or args.resume is not None or args.verify
    try:
        if os.path.lexists(args.output):
            raise FileExistsError("输出文件已存在。")
        with NamedTemporaryFile("w", encoding="utf-8", dir=args.output.parent) as stream:
            if budgeted:
                profile, previous = _read_json(args.profile), _read_json(args.resume) if args.resume else None
                if args.resume and previous is None:
                    raise ValueError("续跑报告格式无效。")
                outcome = budgeted_rehearsal(profile, budget=args.probe_budget, resume=previous, verify=args.verify)
            else:
                outcome = rehearse(json.loads(args.profile.read_text(encoding="utf-8")))
            json.dump(outcome, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.link(stream.name, args.output)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    if budgeted:
        summary = {key: outcome[key] for key in ("gate", "costs", "promotion_allowed")}
        summary.update({key: outcome["discovery"][key] for key in ("decision", "resumable")})
        print(json.dumps(summary, ensure_ascii=False))
        return int(outcome["gate"] in ("rejected", "abstained"))
    print(json.dumps({"gate": outcome["gate"], "probes": len(outcome["discovery"]["steps"])}, ensure_ascii=False))
    return int(outcome["gate"] != "passed")


if __name__ == "__main__":
    raise SystemExit(main())
