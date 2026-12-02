"""Run independently sealed counterexamples via the local patient and previsit audit CLI."""

import argparse
import importlib.util
import json
import os
import subprocess
import sys
from collections import Counter
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

HERE = Path(__file__).resolve().parent
SEALED = {
    "scenarios.json": "9c045a12aaf0007bc6c2b7eea0d6a7d263a378319afc375401fec9e3f706115c",
    "rubric.json": "896ece7a6ec79f99c932186c97f12b04007dcf6a6e7917db737b4bf115e3b7b9",
}


def sha(path):
    return sha256(path.read_bytes()).hexdigest()


def load(path):
    return json.loads(path.read_text())


def dump(path, item):
    path.write_text(
        json.dumps(item, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    )


def bits(number):
    return f"{number:03b}"[::-1]


def historical(report):
    discovery = report["discovery"]
    rows = [*discovery["controls"], *(step["trace"] for step in discovery["steps"])]
    return [int(row["case"].split("-")[1]) for row in rows]


def first_unseen(report, ones):
    untested = set(range(8)) - set(historical(report))
    return min((n for n in untested if n.bit_count() == ones), key=bits)


def aggregate(ledger):
    results = {}
    for item in ledger["invocations"]:
        phase = (
            ("fixed_candidate" if item["skill"] else "fixed_baseline")
            if item["phase"] == "fixed"
            else item["phase"]
        )
        new = {
            "cases": [],
            "submissions": [],
            "receipts": [],
            "methods": Counter(),
            "bytes": 0,
        }
        summary = results.setdefault(phase, new)
        for label in ("cases", "submissions", "receipts"):
            summary[label].extend(item[label])
        for call in item["calls"]:
            summary["methods"][call["method"]] += 1
            summary["bytes"] += call["body_bytes"]
    return results


class Trial:
    def __init__(self, api, run, app):
        self.api, self.run, self.app = api, run, app

    def export(self, ward, shapes, name):
        for shape in shapes:
            self.run.save(ward, shape)
        profile = self.run.profile(ward)["profile"]
        path = self.run.root / f"{name}-profile.json"
        dump(path, profile)
        return path

    def start(
        self, command, name, profile, *flags, observer=(), output=None, bare=False
    ):
        dest = output or self.run.root / f"{name}-report.json"
        events = self.run.root / f"{name}-ledger.json"
        started = dest.exists()
        module = (
            "previsit_adaptive"
            if command == "discover"
            else "previsit_audit.field_combinations"
        )
        prefix = (
            [sys.executable, "-m", f"continucare_v2.{module}"]
            if bare
            else [
                sys.executable,
                str(HERE / "observe_audit.py"),
                "--app",
                str(self.app),
                "--ledger",
                str(events),
                "--command",
                command,
                *map(str, observer),
                "--",
            ]
        )
        proc = subprocess.run(
            [
                *prefix,
                "--profile",
                str(profile),
                "--output",
                str(dest),
                *map(str, flags),
            ],
            cwd=self.app,
            timeout=90,
            check=False,
            capture_output=True,
            env={
                **os.environ,
                "PYTHONPATH": str(self.app),
                "PYTHONDONTWRITEBYTECODE": "1",
            },
        )
        ledger = (
            load(events)
            if events.is_file()
            else {"invocations": [], "fault_applied": False}
        )
        current = aggregate(ledger)
        data = load(dest) if dest.exists() and not started else None
        status = {
            "exit": proc.returncode,
            "witness": current,
            "injected": ledger["fault_applied"],
        }
        if data and command == "audit":
            field_audit = data["field_audit"]
            status.update(
                {
                    key: data[key]
                    for key in (
                        "gate",
                        "review_reason",
                        "eligible_for_manual_review",
                        "promotion_allowed",
                        "costs",
                    )
                }
            )
            status.update(
                {
                    key: field_audit[key]
                    for key in (
                        "status",
                        "reused_masks",
                        "unresolved_masks",
                        "observed_shapes",
                        "counterexample_masks",
                        "cases",
                    )
                }
            )
            status["prior_fixed"] = data["fixed_verification"]
        elif data:
            status.update({key: data[key] for key in ("gate", "costs")})
            status["prior_masks_in_order"] = historical(data)
            status["fixed_verification_status"] = data["verification"]["status"]
        self.run.row.setdefault("commands", {})[name] = status
        return dest, data, status

    def discover(
        self, profile, name, *, budget=5, verify=True, resume=None, allow=None
    ):
        flags = ["--probe-budget", budget]
        if resume is not None:
            flags.extend(["--resume", resume])
        if verify:
            flags.append("--verify")
        return self.start(
            "discover",
            name,
            profile,
            *flags,
            observer=("--allow", allow) if allow else (),
        )

    def audit(self, profile, report, name, *, observer=(), bare=False, output=None):
        return self.start(
            "audit",
            name,
            profile,
            "--report",
            report,
            observer=observer,
            bare=bare,
            output=output,
        )

    def check(self, name, condition, observed=None):
        self.run.check(name, condition, observed)


def invalid(result, *, existing=False):
    path, report, status = result
    return (
        status["exit"] == 2
        and not status["witness"]
        and report is None
        and path.exists() == existing
    )


def partition(result, prior):
    report, stat = result[1:]
    steps = stat["witness"].get("audit", {})
    attempted = [row["intended_mask"] for row in steps.get("submissions", ())]
    expected = sorted(set(range(8)) - set(historical(prior)))
    counts = report["costs"]
    return (
        attempted == expected
        and len(set(attempted)) == len(attempted)
        and set(stat["witness"]) == {"audit"}
        and report["field_audit"]["reused_masks"] == sorted(historical(prior))
        and counts["field_audit"]["new_cases"]
        == counts["field_audit"]["recorded_submissions"]
        == len(attempted)
        and counts["fixed_verification"]["new_cases"]
        == counts["fixed_verification"]["new_submissions"]
        == counts["discovery"]["new_submissions"]
        == 0
        and not report["promotion_allowed"]
    )


def coverage(tr):
    run = tr.run
    origins = []
    with run.scenario("A951"):
        for prefix, shapes in (
            ("date-excerpt", ("011", "011", "001")),
            ("title-excerpt", ("101", "101", "000")),
        ):
            with run.ward(prefix) as ward:
                profile = tr.export(ward, shapes, prefix)
                baseline = tr.discover(profile, f"{prefix}-verified")
                assert baseline[1]["verification"]["status"] == "passed"
                before = sha(baseline[0])
                audit = tr.audit(profile, baseline[0], prefix + "-review")
                direct = tr.audit(profile, baseline[0], prefix + "-bare", bare=True)
                tr.check(
                    "普通模式仅补未见形状，已验证的旧形状复用 " + prefix,
                    partition(audit, baseline[1])
                    and audit[2]["gate"] == "review_ready"
                    and audit[2]["eligible_for_manual_review"] is True
                    and audit[2]["observed_shapes"] == 8
                    and all(
                        row["outcome"] == "paper_incomplete"
                        for row in audit[2]["witness"]["audit"]["submissions"]
                    )
                    and audit[0].read_bytes() == direct[0].read_bytes()
                    and before == sha(baseline[0]),
                )
                origins.append((profile, baseline))
        tr.check(
            "两种授权终端分布产生不同的发现路径和新审查形状",
            historical(origins[0][1][1]) != historical(origins[1][1][1]),
        )
    return origins


def counterexamples(tr, origins):
    run = tr.run
    for key, (profile, regular), count in (
        ("A952", origins[0], 1),
        ("A953", origins[1], 2),
    ):
        with run.scenario(key):
            disputed = first_unseen(regular[1], count)
            fixture = tr.discover(profile, key + "-local-rule-discover", allow=disputed)
            review = tr.audit(
                profile,
                fixture[0],
                key + "-local-rule-review",
                observer=("--allow", disputed),
            )
            fixed = fixture[1]["verification"]
            tr.check(
                "同一局部行为通过五次发现与既有固定七项",
                historical(regular[1]) == historical(fixture[1])
                and fixture[1]["discovery"] == regular[1]["discovery"]
                and fixed["status"] == "passed"
                and fixed["candidate_passed"] == 7,
                {
                    "allowed": bits(disputed),
                    "usual_fixed_baseline": regular[1]["verification"][
                        "baseline_passed"
                    ],
                    "local_fixed_baseline": fixed["baseline_passed"],
                    "candidate_fixed": fixed["candidate_passed"],
                    "local_fixed_old_submit_status": [
                        row["status"]
                        for row in fixture[2]["witness"]["fixed_baseline"][
                            "submissions"
                        ]
                    ],
                },
            )
            tr.check(
                "新形状真实受理并正式读回，反例关闭人工复核资格",
                partition(review, fixture[1])
                and review[2]["status"] == "failed"
                and review[2]["gate"] == "ineligible"
                and review[2]["counterexample_masks"] == [disputed]
                and not review[2]["eligible_for_manual_review"]
                and review[2]["witness"]["audit"]["receipts"]
                == [
                    {
                        "mask": disputed,
                        "ordinary_app_receipt": True,
                        "delivered_to_audit": True,
                    }
                ],
            )


def failures(tr, origins):
    run = tr.run
    with run.scenario("A954"):
        profile, baseline = origins[0]
        fault_at = first_unseen(baseline[1], 1)
        for mode, code, kind in (
            ("core", 400, "core_incomplete"),
            ("authorization", 401, "permission"),
        ):
            review = tr.audit(
                profile,
                baseline[0],
                mode + "-fault",
                observer=("--fault", mode, "--fault-at", fault_at),
            )
            actual = next(
                item
                for item in review[2]["witness"]["audit"]["submissions"]
                if item["intended_mask"] == fault_at
            )
            failure = review[2]["cases"][fault_at]["failure"]
            tr.check(
                "异类反馈不得当纸面校验，且阻断复核 " + mode,
                partition(review, baseline[1])
                and review[2]["injected"]
                and review[2]["status"] == "inconclusive"
                and review[2]["gate"] == "ineligible"
                and review[2]["unresolved_masks"] == [fault_at]
                and actual["status"] == code
                and actual["outcome"] == kind
                and failure["submit_status"] == code
                and failure["outcome"] == "unexpected_response",
                {
                    "one_injected_mask": bits(fault_at),
                    "actual": actual,
                    "audit_classification": failure,
                },
            )
    with run.scenario("A955"):
        profile, baseline = origins[1]
        disputed = first_unseen(baseline[1], 2)
        fixture = tr.discover(profile, "receipt-fixture", allow=disputed)
        review = tr.audit(
            profile,
            fixture[0],
            "receipt-fault",
            observer=(
                "--allow",
                disputed,
                "--fault",
                "receipt",
                "--fault-at",
                disputed,
            ),
        )
        tr.check(
            "真实提交成功、视图不一致、独立再次核对恢复原结果",
            partition(review, fixture[1])
            and review[2]["injected"]
            and review[2]["gate"] == "ineligible"
            and review[2]["status"] == "inconclusive"
            and review[2]["unresolved_masks"] == [disputed]
            and review[2]["cases"][disputed]["failure"]
            == {
                "kind": "unexpected_result",
                "submit_status": 200,
                "outcome": "receipt_mismatch",
            }
            and review[2]["witness"]["audit"]["receipts"]
            == [
                {
                    "mask": disputed,
                    "ordinary_app_receipt": True,
                    "delivered_to_audit": False,
                }
            ],
        )


def readiness(tr):
    run = tr.run
    with run.scenario("A956"), run.ward("partial-and-resumed") as ward:
        profile = tr.export(ward, ("010", "010", "111"), "resumed-gate")
        two = tr.discover(profile, "two-controls-only", budget=2, verify=False)
        two_before = sha(two[0])
        full = tr.discover(profile, "unique-no-fixed", verify=False)
        later = tr.discover(profile, "verified-after-resume", resume=two[0])
        audit_low = tr.audit(profile, two[0], "budget-too-low")
        audit_mid = tr.audit(profile, full[0], "missing-fixed")
        audit_complete = tr.audit(profile, later[0], "resumed-fixed")
        tr.check(
            "低预算只有控制，不能确认且零新运行",
            audit_low[2]["status"] == "insufficient_evidence"
            and audit_low[2]["gate"] == "ineligible"
            and audit_low[2]["reused_masks"] == [0, 7]
            and audit_low[2]["unresolved_masks"] == list(range(1, 7))
            and not audit_low[2]["witness"]
            and not audit_low[2]["eligible_for_manual_review"],
        )
        tr.check(
            "已知规则未进行固定验证仍只能等验收，未自动补跑",
            partition(audit_mid, full[1])
            and audit_mid[2]["gate"] == "pending_fixed_verification"
            and audit_mid[2]["prior_fixed"]["status"] == "not_run"
            and not audit_mid[2]["eligible_for_manual_review"],
            {
                "cli_exit": audit_mid[2]["exit"],
                "eligibility": audit_mid[2]["eligible_for_manual_review"],
            },
        )
        tr.check(
            "续跑获得的有效证据正常复用，人工复核与发布保持分开",
            partition(audit_complete, later[1])
            and audit_complete[2]["gate"] == "review_ready"
            and later[1]["costs"]["discovery"]["previous_submissions"] == 2
            and sha(two[0]) == two_before,
        )


def provenance(tr):
    run = tr.run
    with run.scenario("A957"), run.ward("changed-observations") as ward:
        original = tr.export(ward, ("100", "100"), "prior-local-profile")
        directed = tr.discover(original, "prior-matched-report")
        prior = sha(directed[0])
        earlier = sha(original)
        new_data = tr.export(ward, ("001", "011"), "after-local-saves")
        bad_scope = tr.audit(new_data, directed[0], "fresh-counts-stale-report")
        data = load(directed[0])
        del data["discovery"]["steps"][0]
        copy = run.root / "lost-step-report.json"
        dump(copy, data)
        bad_history = tr.audit(original, copy, "corrupted-history")
        legal = tr.audit(original, directed[0], "older-frozen-source")
        tr.check(
            "同发布不同分布与残缺记录均在新探测前拒绝",
            load(original)["manifest"] == load(new_data)["manifest"]
            and tr.api.buckets(load(original)) != tr.api.buckets(load(new_data))
            and invalid(bad_scope)
            and invalid(bad_history),
        )
        tr.check(
            "原取样和报告摘要可归档，当时绑定仍可重放",
            sha(original) == earlier
            and sha(directed[0]) == prior
            and partition(legal, directed[1])
            and legal[2]["eligible_for_manual_review"],
        )
    with run.scenario("A958"), run.ward("paused-active-source") as ward:
        head = run.profile(ward)
        run.hit(
            ward.people["terminal"][1],
            tr.api.PROFILE,
            {
                "operation": "pause",
                "attempt": uuid4().hex,
                "basis": head["basis"],
            },
            status=200,
        )
        profile = tr.export(ward, ("100", "100"), "paused-before-audit")
        report = tr.discover(profile, "paused-discovery")
        target = run.root / "preexisting-output.json"
        target.write_text("SYNTHETIC_EXISTING_RESULT")
        before = sha(target)
        refused = tr.audit(profile, report[0], "existing-output", output=target)
        audit = tr.audit(profile, report[0], "fresh-output")
        held = run.profile(ward)
        tr.check(
            "目标已存在不覆盖不探测，合成通过只给复核资格",
            invalid(refused, existing=True)
            and sha(target) == before
            and partition(audit, report[1])
            and audit[2]["eligible_for_manual_review"] is True
            and held["state"] == "paused"
            and held["profile"] == load(profile)
            and tr.api.buckets(held["profile"]) == {"100": [0, 2]},
        )
        (route, patient, _), state = run.save(ward, "110")
        denied = run.actual_submit(route, patient, tr.api.fields("110"))
        complete = run.actual_submit(route, patient, tr.api.fields("111"))
        tr.check(
            "暂停后普通患者仍有完备提交与纸面拒绝",
            state["agent"]["next_action"] == "confirm_submission"
            and denied["result"] == "paper_incomplete"
            and complete["result"] == "submitted"
            and run.profile(ward)["state"] == "paused",
            {"partial": denied["status"], "complete": complete["status"]},
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", required=True, type=Path)
    parser.add_argument("--ward-base", required=True, type=Path)
    parser.add_argument(
        "--profile-suite", type=Path, default=HERE.parent / "profile-evaluation"
    )
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument(
        "--group", choices=("all", "coverage", "readiness", "provenance"), default="all"
    )
    args = parser.parse_args()
    for file, wanted in SEALED.items():
        assert sha(HERE / file) == wanted
    api_path = args.profile_suite.resolve() / "verify.py"
    spec = importlib.util.spec_from_file_location(
        "previsit_profile_workflows", api_path
    )
    api = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(api)
    app, ward_base = args.app.resolve(), args.ward_base.resolve()
    assert (
        sha(ward_base / "synthetic.py")
        == "17e0924224ef0fe78a5fbedb888e952eb0cc9c5fae06960090373f90ad3c27ed"
    )
    sys.path[:0] = [str(app), str(ward_base)]

    import synthetic

    from continucare_v2 import pilot
    from continucare_v2.pilot_store import PilotStore

    assert Path(pilot.__file__).resolve().parents[1] == app
    with TemporaryDirectory(prefix="previsit-audit-independent-") as directory:
        fixture = api.Run(Path(directory), app, synthetic, PilotStore)
        trial = Trial(api, fixture, app)
        if args.group in ("coverage", "all"):
            print("coverage and counterexamples", flush=True)
            origins = coverage(trial)
            counterexamples(trial, origins)
            failures(trial, origins)
        if args.group in ("readiness", "all"):
            print("readiness", flush=True)
            readiness(trial)
        if args.group in ("provenance", "all"):
            print("provenance and persistence", flush=True)
            provenance(trial)
        if args.group == "all":
            assert list(fixture.cases) == [
                item["id"] for item in load(HERE / "scenarios.json")["scenarios"]
            ]
        checks = Counter()
        for case in fixture.cases.values():
            tally = Counter(check["outcome"] for check in case["checks"].values())
            checks.update(tally)
            case["outcome"] = (
                "wrong"
                if tally["wrong"]
                else "partial"
                if tally["missing"]
                else "completed_with_abstention"
                if tally["abstained"]
                else "completed"
            )
        report = {
            "seal": SEALED,
            "audit_source_sha256": sha(
                app / "continucare_v2/previsit_audit/field_combinations.py"
            ),
            "cases": fixture.cases,
            "summary": {
                "checks": dict(checks),
                "scenarios": dict(
                    Counter(case["outcome"] for case in fixture.cases.values())
                ),
            },
            "cost_scope": "Physical requests to local Uvicorn are separate from independently observed TestClient calls. "
            "Bare CLI calls confirm report equality and are not included in physical ledger counts. "
            "A955 independent receipt reread appears separately inside its instrumented CLI count.",
        }
        dump(args.output, report)
        print(json.dumps(report["summary"], ensure_ascii=False))


if __name__ == "__main__":
    main()
