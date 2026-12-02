"""Replay the ten independently sealed previsit budget and continuation workflows."""

import argparse
import importlib.util
import json
import os
import signal
import subprocess
import sys
from collections import Counter
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import httpx

HERE = Path(__file__).resolve().parent
SEALED = {
    "scenarios.json": "464d730f260d0ee3ea4dfc418e25961b7fe3a5489ea9fd15721cb87e48a3d43d",
    "rubric.json": "dd7336fa055d010d44893b74e3ce3f7a8fe97dc3b0a080014c6bf57f795e26e1",
}


def load(path):
    return json.loads(path.read_text())


def dump(path, data):
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    )


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def module_at(path):
    spec = importlib.util.spec_from_file_location("profile_independent_verify", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def pattern(mask):
    return format(mask, "03b")[::-1]


def remaining(discovery):
    # Independent projection over no dependency, the three pairs, and all three.
    rules = ({}, {0, 1}, {0, 2}, {1, 2}, {0, 1, 2})
    result = []
    for rule in rules:
        for check in discovery["steps"]:
            present = {"paper_title": 0, "paper_date": 1, "paper_text": 2}
            seen = {present[key] for key in check["shape"]}
            incomplete = bool(seen.intersection(rule)) and not set(rule).issubset(seen)
            if incomplete != (check["trace"]["outcome"] == "paper_incomplete"):
                break
        else:
            result.append("".join("1" if bit in rule else "0" for bit in range(3)))
    return result


def operations(path):
    result = {}
    for call in load(path)["replay_invocations"]:
        phase = call["mode"]
        if phase == "validation":
            phase = "verify_candidate" if call["skill"] else "verify_baseline"
        item = result.setdefault(
            phase,
            {
                "cases": [],
                "physical_http": {},
                "body_bytes": 0,
                "case_shapes": [],
                "submit_status": [],
            },
        )
        item["cases"].extend(call["cases"])
        if phase == "discovery":
            item["case_shapes"].extend(
                pattern(int(label.split("-")[1])) for label in call["cases"]
            )
        for hit in call["calls"]:
            item["physical_http"][hit["method"]] = (
                item["physical_http"].get(hit["method"], 0) + 1
            )
            item["body_bytes"] += hit["body_bytes"]
            if hit["category"] == "submit":
                item["submit_status"].append(hit["status"])
    return result


class Trial:
    def __init__(self, run, api, app, baseline, observer):
        self.run, self.api, self.app, self.baseline, self.observer = (
            run,
            api,
            app,
            baseline,
            observer,
        )

    def export(self, ward, shapes, filename):
        for shape in shapes:
            self.run.save(ward, shape)
        profile = self.run.profile(ward)["profile"]
        target = self.run.root / (filename + ".json")
        dump(target, profile)
        return target

    def call(self, label, profile, *options, baseline=False, output=None, direct=False):
        where = self.baseline if baseline else self.app
        output = output or self.run.root / (label + "-report.json")
        originally_present = output.exists()
        ledger = self.run.root / (label + "-ledger.json")
        prefix = (
            [sys.executable, "-m", "continucare_v2.previsit_adaptive"]
            if direct
            else [
                sys.executable,
                str(self.observer),
                "--app",
                str(where),
                "--ledger",
                str(ledger),
                "--",
            ]
        )
        command = [
            *prefix,
            "--profile",
            str(profile),
            "--output",
            str(output),
            *map(str, options),
        ]
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": str(where)}
        process = subprocess.run(
            command, cwd=where, env=env, check=False, capture_output=True, timeout=90
        )
        data = None
        if output.exists() and not originally_present:
            try:
                data = load(output)
            except (ValueError, UnicodeDecodeError):
                pass
        wire = operations(ledger) if ledger.exists() else {}
        submit_count = len(wire.get("discovery", {}).get("submit_status", []))
        fixed_count = sum(
            len(item["submit_status"])
            for phase, item in wire.items()
            if phase != "discovery"
        )
        score = {
            "exit": process.returncode,
            "output_created": output.exists() and not originally_present,
            "physical_discovery_submissions": submit_count,
            "physical_verification_submissions": fixed_count,
            "physical_phases": wire,
        }
        if data and data.get("schema") == "previsit-profile-rehearsal/v2":
            score.update(
                {
                    "reported_cost": data["costs"],
                    "gate": data["gate"],
                    "decision": data["discovery"]["decision"],
                    "remaining_independent": remaining(data["discovery"]),
                    "readmitted": data["promotion_allowed"],
                }
            )
            if not direct:
                assert submit_count == data["costs"]["discovery"]["new_submissions"], (
                    "physical and reported discovery disagree"
                )
                was_run = data["costs"]["verification"]["new_cases"] != 0
                if was_run:
                    assert (
                        fixed_count
                        == data["costs"]["verification"]["recorded_submissions"]
                    )
                else:
                    assert fixed_count == 0
        elif data and data.get("schema") == "previsit-profile-rehearsal/v1":
            score.update(
                {"gate": data["gate"], "decision": data["discovery"]["decision"]}
            )
        self.run.row.setdefault("cli_calls", {})[label] = score
        return process.returncode, output, data, score

    def budget(
        self, label, profile, n, *, resume=None, verify=False, output=None, direct=False
    ):
        flags = ["--probe-budget", n]
        if resume:
            flags.extend(["--resume", resume])
        if verify:
            flags.append("--verify")
        return self.call(label, profile, *flags, output=output, direct=direct)

    def check(self, name, okay, evidence=None):
        self.run.check(name, okay, evidence)

    @staticmethod
    def state(result):
        return (
            result[3].get("gate"),
            result[3].get("decision"),
            result[3]["physical_discovery_submissions"],
        )

    @staticmethod
    def invalid(result):
        return (
            result[0] == 2
            and not result[1].exists()
            and result[3]["physical_discovery_submissions"] == 0
        )


def budget_cases(tr):
    run = tr.run
    with run.scenario("B901"), run.ward("zero-through-two") as ward:
        profile = tr.export(ward, ("111", "000"), "positive-controls")
        outputs = [tr.budget(f"cap-{n}", profile, n, verify=True) for n in range(3)]
        state = [tr.state(res) for res in outputs]
        tr.check(
            "零、一、二均尊重真实总上限并保留不确定",
            state == [("pending", "budget_exhausted", n) for n in range(3)]
            and all(
                res[3]["physical_verification_submissions"] == 0
                and len(res[3]["remaining_independent"]) == 5
                for res in outputs
            ),
            state,
        )
        tr.check(
            "两次实际正控制分别全空和完整，真实提交均通过",
            outputs[2][3]["physical_phases"]["discovery"]["case_shapes"]
            == ["000", "111"]
            and outputs[2][3]["physical_phases"]["discovery"]["submit_status"]
            == [200, 200],
        )
        old = tr.call("old-default", profile, baseline=True)
        old_flags = tr.call(
            "old-capped", profile, "--probe-budget", 2, "--verify", baseline=True
        )
        tr.check(
            "旧版默认演练但不支持限制预算或单独验收",
            old[3]["gate"] == "passed"
            and old[3]["physical_discovery_submissions"] == 5
            and old[3]["physical_verification_submissions"] == 12
            and tr.invalid(old_flags),
        )
        again = run.profile(ward)["profile"]
        tr.check("演练与读不会写回原医院观测", again == load(profile))
    with run.scenario("B902"), run.ward("below-full") as ward:
        profile = tr.export(ward, ("011", "011", "011", "100", "000"), "pair-led")
        full = tr.call("implicit-with-verification", profile, "--verify")
        total = full[3]["physical_discovery_submissions"]
        partial = tr.budget("one-below-full", profile, total - 1, verify=True)
        tr.check(
            "发现预算最后一项前仍未得唯一结论",
            full[3]["gate"] == "passed"
            and full[3]["remaining_independent"] == ["111"]
            and tr.state(partial) == ("pending", "budget_exhausted", total - 1)
            and len(partial[3]["remaining_independent"]) > 1
            and partial[3]["physical_verification_submissions"] == 0,
            {
                "unlimited_unique": full[3]["remaining_independent"],
                "shorter_remaining": partial[3]["remaining_independent"],
            },
        )
        tr.check(
            "正控制与覆盖顺序、有效反馈可独立归纳",
            total == 5
            and full[3]["physical_phases"]["discovery"]["case_shapes"][:3]
            == ["000", "111", "011"]
            and full[3]["physical_phases"]["discovery"]["submit_status"]
            == [200, 200, 400, 400, 400],
        )
    with run.scenario("B903"), run.ward("split-steps") as ward:
        profile = tr.export(ward, ("101", "000", "101"), "title-excerpt-led")
        start = tr.budget("start-two", profile, 2)
        saved = digest(start[1])
        middle = tr.budget("middle-four", profile, 4, resume=start[1])
        aligned = digest(middle[1])
        end = tr.budget("end-five", profile, 5, resume=middle[1], verify=True)
        fresh = tr.budget("fresh-with-verify", profile, 5, verify=True)
        direct = tr.budget("direct-module", profile, 5, verify=True, direct=True)
        split = [start, middle, end]
        schedule = [
            shape
            for item in split
            for shape in item[3]["physical_phases"]["discovery"]["case_shapes"]
        ]
        incremental = [item[3]["physical_discovery_submissions"] for item in split]
        tr.check(
            "两项控制和中间探针均只物理提交一次",
            incremental == [2, 2, 1]
            and schedule == fresh[3]["physical_phases"]["discovery"]["case_shapes"]
            and len(set(schedule)) == 5,
            {"one_physical_order": schedule, "new_per_process": incremental},
        )
        tr.check(
            "续跑与一次完成得出等价流程，常规 CLI 和观察版输出一致",
            end[2]["discovery"] == fresh[2]["discovery"]
            and end[2]["verification"] == fresh[2]["verification"]
            and fresh[1].read_bytes() == direct[1].read_bytes()
            and end[3]["physical_verification_submissions"] == 12,
        )
        tr.check(
            "原两阶段报告与医院源分布仍有原始摘要",
            digest(start[1]) == saved
            and digest(middle[1]) == aligned
            and run.profile(ward)["profile"] == load(profile),
        )
    with run.scenario("B904"), run.ward("completed-repeat") as ward:
        profile = tr.export(ward, ("100", "111"), "replay-controls")
        partial = tr.budget("orig-four", profile, 4)
        checkpoint = digest(partial[1])
        lower = tr.budget("under-spent", profile, 3, resume=partial[1])
        same = tr.budget("equal-cap", profile, 4, resume=partial[1], verify=True)
        completed = tr.budget(
            "completed-with-verification", profile, 7, resume=partial[1], verify=True
        )
        learned_only = tr.budget("discovery-only", profile, 5, resume=partial[1])
        verify_only = tr.call(
            "verify-pinned-discovery", profile, "--resume", learned_only[1], "--verify"
        )
        tr.check(
            "晚一步单独验收时只跑两个固定臂",
            tr.state(learned_only) == ("pending", "compare", 1)
            and learned_only[3]["physical_verification_submissions"] == 0
            and tr.state(verify_only) == ("passed", "compare", 0)
            and verify_only[3]["physical_verification_submissions"] == 12
            and verify_only[2]["verification"] == completed[2]["verification"],
        )
        snapshot = digest(completed[1])
        reread = tr.call(
            "reread-completed", profile, "--resume", completed[1], "--verify"
        )
        tr.check(
            "更低拒绝，同上限只读回复旧证据",
            tr.invalid(lower)
            and tr.state(same) == ("pending", "budget_exhausted", 0)
            and same[3]["physical_verification_submissions"] == 0,
        )
        tr.check(
            "已完成记录续跑不重复发现或固定验收",
            reread[3]["gate"] == "passed"
            and not reread[3]["physical_phases"]
            and reread[2]["verification"] == completed[2]["verification"]
            and reread[2]["costs"]["verification"]["previous_cases"] == 14
            and digest(partial[1]) == checkpoint
            and digest(completed[1]) == snapshot,
        )


def scope_integrity_cases(tr):
    run = tr.run
    with run.scenario("B905"), run.ward("same-release") as ward:
        old = tr.export(ward, ("100", "100", "101"), "profile-before-save")
        partial = tr.budget("local-report", old, 3)
        original = digest(partial[1])
        newer = tr.export(ward, ("011", "011", "011"), "profile-after-save")
        tr.check(
            "普通终端同一发布下返回真实新增形状",
            load(old)["manifest"] == load(newer)["manifest"]
            and tr.api.buckets(load(newer))
            == {"100": [2, 0], "101": [1, 0], "011": [3, 0]},
        )
        invalid = tr.budget("mix-new-counts", newer, 5, resume=partial[1])
        from_before = tr.budget(
            "continue-with-pinned-export", old, 5, resume=partial[1]
        )
        fresh = tr.budget("new-export-new-rehearsal", newer, 5)
        tr.check(
            "同版本新分布不得混入旧顺序，原取样仍可续",
            tr.invalid(invalid)
            and tr.state(from_before) == ("pending", "compare", 2)
            and fresh[3]["physical_phases"]["discovery"]["case_shapes"][2] == "011"
            and digest(partial[1]) == original,
        )
    with run.scenario("B906"), run.ward("release-binding") as ward:
        primary = tr.export(ward, ("011", "100"), "original-release")
        start = tr.budget("original-release-partial", primary, 3)
        original = digest(start[1])
        variant = load(primary)
        variant["manifest"] = sha256(
            b"independent synthetic alternative release"
        ).hexdigest()
        altered = run.root / "alternative-manifest-profile.json"
        dump(altered, variant)
        mixed = tr.budget(
            "attempt-alternative-release-resume", altered, 5, resume=start[1]
        )
        fresh = tr.budget("fresh-alternative-release", altered, 5)
        tr.check(
            "同分布的不同合法格式清单必须另开演练",
            tr.api.buckets(variant) == tr.api.buckets(load(primary))
            and tr.invalid(mixed)
            and tr.state(fresh) == ("pending", "compare", 5)
            and digest(start[1]) == original,
            {
                "fresh_requires_new_submissions": fresh[3][
                    "physical_discovery_submissions"
                ]
            },
        )
        run.note(
            "从两个已发布应用分别导出不同清单",
            "missing",
            "现场只有一套可导出的已发布资料。替代清单输入通过 CLI 验证版本绑定；它不是另一份医院实际发布",
        )
    with run.scenario("B907"), run.ward("corrupt-copy") as ward:
        profile = tr.export(ward, ("010", "100", "010"), "integrity-input")
        first = tr.budget("valid-short", profile, 3)
        good_digest = digest(first[1])
        omitted = load(first[1])
        omitted["discovery"]["controls"].pop()
        omission = run.root / "omitted-control.json"
        dump(omission, omitted)
        corrupted = load(first[1])
        corrupted["discovery"]["steps"][0]["trace"]["submit_status"] = 200
        inconsistent = run.root / "inconsistent-status.json"
        dump(inconsistent, corrupted)
        defends = [
            tr.budget("omitted-rejected", profile, 5, resume=omission),
            tr.budget("contradiction-rejected", profile, 5, resume=inconsistent),
        ]
        real = tr.budget("remain-valid", profile, 5, resume=first[1])
        tr.check(
            "遗漏一条控制或把拒绝状态换成成功的副本均拒绝且没有新探针",
            all(tr.invalid(item) for item in defends),
        )
        tr.check(
            "原件摘要一致且仍可只补两次",
            digest(first[1]) == good_digest
            and tr.state(real) == ("pending", "compare", 2),
        )
        run.note(
            "防有意改写既有文件承诺",
            "abstained",
            "损坏检测依赖无密钥的摘要与回放结构检查。验证未建立来源签名，不从摘要一致推出确是原患者提交",
        )
    with run.scenario("B908"), run.ward("semantic-feedback") as ward:
        from continucare_v2.previsit_adaptive import _bounded_discovery

        profile = tr.export(ward, ("110", "000"), "public-input")
        t = tr.budget("real-valid-partial", profile, 3)
        raw_good = t[2]["discovery"]
        controls = raw_good["controls"]
        case, state = run.save(ward, "111", inputs=tr.api.fields("111", daily=""))
        route, patient, _ = case
        core = run.actual_submit(route, patient, tr.api.fields("111", daily=""))
        with httpx.Client(
            base_url=ward.origin, headers={"Origin": ward.origin}, trust_env=False
        ) as guest:
            guest_reply = run.command(
                guest, route, "submit", state, tr.api.fields("110")
            )
        tr.check(
            "独立真实提交确定其它必答项失败与普通会话失效",
            core == {"status": 400, "result": "core_incomplete"}
            and guest_reply.status_code == 401,
            {"core": core, "guest_status": guest_reply.status_code},
        )
        profile_counts = {0: 1, 3: 1}
        codes = [
            (core["result"], core["status"]),
            ("auth_unavailable", guest_reply.status_code),
        ]
        observed = {}
        for kind, status in codes:

            def probe(shapes, kind=kind, status=status):
                [shape] = shapes
                assert shape == 3
                return [
                    {
                        "case": "paper-3",
                        "paper_present": ["paper_title", "paper_date"],
                        "actions": ["confirm_submission"],
                        "outcome": kind,
                        "submit_status": status,
                    }
                ]

            report, attempts = _bounded_discovery(profile_counts, 5, controls, probe)
            observed[kind] = {
                "decision": report["decision"],
                "charged": attempts,
                "retained_valid_discriminators": len(report["steps"]),
            }
        expected = {
            "decision": "unverified_probe",
            "charged": 3,
            "retained_valid_discriminators": 0,
        }
        tr.check(
            "内部分类保留不确定，非法回应占实际尝试且不添依赖证据",
            set(remaining(raw_good)) != {"111"}
            and all(item == expected for item in observed.values()),
            observed,
        )
        run.note(
            "公共 CLI 注入临时失效的独立反馈",
            "abstained",
            "正常 CLI 没有此故障注入参数。内部回放分类使用真实 API 状态，公开 CLI 仅运行应用正常合成数据",
        )


def recovery_cases(tr):
    run = tr.run
    with run.scenario("B909"), run.ward("durable-checkpoint") as ward:
        profile = tr.export(ward, ("101", "101"), "recovery-profile")
        first = tr.budget("recoverable", profile, 3)
        snapshot = digest(first[1])
        copy = run.root / "truncated-transport.json"
        payload = first[1].read_bytes()
        copy.write_bytes(payload[: len(payload) // 2])
        damaged = digest(copy)
        rejected = tr.budget("truncate-rejected", profile, 5, resume=copy)
        existing = run.root / "existing-target.json"
        existing.write_text("TEST_EXISTING_OUTPUT")
        before = digest(existing)
        collision = tr.budget(
            "existing-target", profile, 5, resume=first[1], output=existing
        )
        same_file = tr.budget("same-path", profile, 5, resume=first[1], output=first[1])
        killed_output = run.root / "not-published-after-signal.json"
        killed_event = run.root / "interrupted-verified-endpoint.json"
        subprocess_tmp = run.root / "interrupted-process-data"
        subprocess_tmp.mkdir()
        crashed = subprocess.run(
            [
                sys.executable,
                str(HERE / "interrupt_after_submit.py"),
                "--app",
                str(tr.app),
                "--event",
                str(killed_event),
                "--",
                "--profile",
                str(profile),
                "--output",
                str(killed_output),
                "--probe-budget",
                "5",
                "--resume",
                str(first[1]),
            ],
            cwd=tr.app,
            env={
                **os.environ,
                "TMPDIR": str(subprocess_tmp),
                "PYTHONPATH": str(tr.app),
                "PYTHONDONTWRITEBYTECODE": "1",
            },
            timeout=90,
            capture_output=True,
            check=False,
        )
        assert killed_event.exists()
        physical = load(killed_event)
        tr.check(
            "新发现返回后真实终止进程未发布部分文件",
            crashed.returncode == -signal.SIGTERM
            and physical == {"path_class": "previsit_submit", "status": 400}
            and not killed_output.exists()
            and digest(first[1]) == snapshot,
            {
                **physical,
                "exit": crashed.returncode,
                "new_report_exists": killed_output.exists(),
            },
        )
        continued = tr.budget("resume-clean", profile, 5, resume=first[1], verify=True)
        tr.check(
            "截断记录明确拒绝且保留原件、未覆盖既存目标",
            tr.invalid(rejected)
            and collision[0] == same_file[0] == 2
            and not collision[3]["physical_phases"]
            and not same_file[3]["physical_phases"]
            and digest(existing) == before
            and digest(first[1]) == snapshot
            and digest(copy) == damaged,
        )
        tr.check(
            "完整检查点仍可续，发现和固定验证分别实际计量",
            tr.state(continued) == ("passed", "compare", 2)
            and continued[3]["physical_verification_submissions"] == 12,
        )
        run.note(
            "进程崩溃的电源持久性",
            "abstained",
            "执行了 SIGTERM 和截断复制，未测试整机掉电。信号中断当次尚未保存的真实提交不进入续跑证据",
        )
    with run.scenario("B910"), run.ward("paused-restored") as ward:
        head = run.profile(ward)
        run.hit(
            ward.people["terminal"][1],
            tr.api.PROFILE,
            {"operation": "pause", "attempt": uuid4().hex, "basis": head["basis"]},
            status=200,
        )
        frozen = tr.export(ward, ("100", "110"), "paused-probe-source")
        pause_low = tr.budget("paused-low", frozen, 3)
        restored_client = tr.api.recovered(
            run, ward, run.root / "budget-restore.sqlite"
        )
        restored = run.profile(ward, restored_client)
        source = run.profile(ward)
        target = run.root / "restored-profile.json"
        dump(target, restored["profile"])
        misbound = tr.budget("blocked-restored-resume", target, 5, resume=pause_low[1])
        empty = tr.budget("restored-fresh", target, 5, verify=True)
        completion = tr.budget(
            "paused-completion", frozen, 5, resume=pause_low[1], verify=True
        )
        tr.check(
            "正常备份恢复后状态需复核，未带原匿名计数或探针",
            restored["state"] == "needs_review"
            and tr.api.buckets(restored["profile"]) == {}
            and source["state"] == "paused"
            and tr.api.buckets(source["profile"]) == {"100": [0, 1], "110": [0, 1]}
            and tr.invalid(misbound)
            and tr.state(empty) == ("abstained", "insufficient_samples", 0),
        )
        tr.check(
            "原暂停库合成演练可结束但不自动推广",
            tr.state(completion) == ("passed", "compare", 2)
            and completion[2]["promotion_allowed"] is False
            and run.profile(ward)["state"] == "paused",
        )
        (route, patient, _), state = run.save(ward, "110")
        invalid = run.actual_submit(route, patient, tr.api.fields("110"))
        proper = run.actual_submit(route, patient, tr.api.fields("111"))
        tr.check(
            "暂停库现行患者正常草稿仍可用，业务校验正常",
            state["agent"]["next_action"] == "confirm_submission"
            and invalid["result"] == "paper_incomplete"
            and proper["result"] == "submitted"
            and run.profile(ward)["state"] == "paused",
            {"partial": invalid["status"], "complete": proper["status"]},
        )


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--app", required=True, type=Path)
    cli.add_argument("--baseline", required=True, type=Path)
    cli.add_argument("--ward-base", required=True, type=Path)
    cli.add_argument(
        "--profile-suite", type=Path, default=HERE.parent / "profile-evaluation"
    )
    cli.add_argument("--output", required=True, type=Path)
    cli.add_argument(
        "--group",
        choices=["all", "budget", "scope-integrity", "recovery"],
        default="all",
    )
    args = cli.parse_args()
    here = args.profile_suite.resolve()
    app, baseline, ward_base = [
        path.resolve() for path in (args.app, args.baseline, args.ward_base)
    ]
    for file, wanted in SEALED.items():
        assert digest(HERE / file) == wanted
    api = module_at(here / "verify.py")
    assert (
        digest(ward_base / "synthetic.py")
        == "17e0924224ef0fe78a5fbedb888e952eb0cc9c5fae06960090373f90ad3c27ed"
    )
    sys.path[:0] = [str(app), str(ward_base)]

    import synthetic

    from continucare_v2 import pilot
    from continucare_v2.pilot_store import PilotStore

    assert Path(pilot.__file__).resolve().parents[1] == app
    assert Path(synthetic.__file__).resolve().parent == ward_base
    file = Path("continucare_v2/previsit_adaptive.py")
    with TemporaryDirectory(prefix="previsit-budget-synthetic-") as temp:
        run = api.Run(Path(temp), app, synthetic, PilotStore)
        trial = Trial(run, api, app, baseline, here / "observe_cli.py")
        suites = {
            "budget": budget_cases,
            "scope-integrity": scope_integrity_cases,
            "recovery": recovery_cases,
        }
        for name, check in suites.items():
            if args.group in {name, "all"}:
                print(name, flush=True)
                check(trial)
        if args.group == "all":
            assert list(run.cases) == [
                case["id"] for case in load(HERE / "scenarios.json")["scenarios"]
            ]
        findings = Counter()
        for case in run.cases.values():
            totals = Counter(row["outcome"] for row in case["checks"].values())
            findings.update(totals)
            case["outcome"] = (
                "wrong"
                if totals["wrong"]
                else "partial"
                if totals["missing"]
                else "completed_with_abstention"
                if totals["abstained"]
                else "completed"
            )
        report = {
            "seal": SEALED,
            "application": digest(app / file),
            "baseline": digest(baseline / file),
            "cost_scope": "Explicit live localhost setup/reads/writes separate from in-process observed CLI route calls. "
            "Direct bare invocation establishes output equality only and has no instrumented cost.",
            "summary": {
                "cases": dict(Counter(item["outcome"] for item in run.cases.values())),
                "checks": dict(findings),
            },
            "cases": run.cases,
        }
        dump(args.output, report)
        print(json.dumps(report["summary"], ensure_ascii=False))


if __name__ == "__main__":
    main()
