"""Run the sealed synthetic orthopedic workflows against a local app checkout."""

import argparse
import hashlib
import json
import os
import subprocess
import sys
from collections import Counter
from contextlib import contextmanager
from datetime import timedelta
from functools import partial
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

import httpx

HERE = Path(__file__).resolve().parent
SEALED = {
    "scenarios.json": "32b57bfe01af4073d47228ff4d2abb9e01fd2a0782ac1dad1f79709365846dce",
    "rubric.json": "740a0086c3d0d8068a1e15a204e1a76683d9ca7f06a13ada826b2e939b29b6d5",
}
PROFILE = "/api/terminal/previsit-skill"
PAPER = ("paper_title", "paper_date", "paper_text")
FORM = {
    "reason": "核对合成复诊",
    "changes": "合成近况稳定",
    "daily": "合成活动如常",
    "paper_title": "TEST-PAPER-TITLE-Z881",
    "paper_date": "2026-12-01",
    "paper_text": "TEST-PAPER-EXCERPT-Z882",
}


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def dump(path, value):
    path.write_text(
        json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    )


def fields(shape, **updates):
    data = {key: value for key, value in FORM.items() if key not in PAPER}
    data.update(
        zip(
            PAPER,
            (
                FORM[key] if bit == "1" else ""
                for key, bit in zip(PAPER, shape, strict=True)
            ),
            strict=True,
        )
    )
    data.update(updates)
    return data


def mask(present):
    return "".join("1" if key in present else "0" for key in PAPER)


def shape_of(intake):
    return mask({key for key in PAPER if intake[key].strip()})


def buckets(profile):
    result = {}
    assert set(profile) == {"schema", "manifest", "patterns"}
    assert profile["schema"] == "previsit-paper-shapes/v1"
    assert len(profile["manifest"]) == 64
    for row in profile["patterns"]:
        assert set(row) == {"present", "enabled_saves", "disabled_saves"}
        assert row["present"] == [key for key in PAPER if key in row["present"]]
        shape = mask(row["present"])
        assert shape not in result
        result[shape] = [row["enabled_saves"], row["disabled_saves"]]
    return result


class Run:
    def __init__(self, root, app, synthetic, store, profiles=None):
        self.root, self.app, self.synthetic, self.store = root, app, synthetic, store
        self.profiles = profiles
        self.cases = {}
        self.forbidden = [*FORM.values()]

    @contextmanager
    def scenario(self, key):
        self.row = {"checks": {}, "http": {"GET": 0, "POST": 0, "body_bytes": 0}}
        self.cases[key] = self.row
        self.key = key
        yield

    def check(self, description, correct, observed=None):
        self.row["checks"][description] = {
            "outcome": "correct" if correct else "wrong",
            "observed": observed,
        }

    def note(self, description, level, observed):
        self.row["checks"][description] = {"outcome": level, "observed": observed}

    @contextmanager
    def ward(self, name, *, skill=None, override=False):
        folder = self.root / name
        folder.mkdir()
        factory = self.synthetic.create_pilot_app
        if override:
            factory = partial(factory, previsit_skill=skill)
        with (
            patch.object(self.synthetic, "create_pilot_app", factory),
            self.synthetic.Ward(folder, day="2026-12-02", population=0).online(
                seed=False
            ) as ward,
        ):
            yield ward

    def hit(self, client, route, fields=None, *, status=None):
        if fields is None:
            response = client.get(route)
            self.row["http"]["GET"] += 1
        else:
            response = client.post(route, json=fields)
            self.row["http"]["POST"] += 1
        self.row["http"]["body_bytes"] += len(response.content)
        if status is not None and response.status_code != status:
            raise RuntimeError(
                f"{self.key}: expected {status}, observed {response.status_code} [{route.rsplit('/', 1)[-1]}]"
            )
        return response

    def profile(self, ward, client=None):
        raw = self.hit(client or ward.people["terminal"][1], PROFILE, status=200)
        data = raw.json()
        for word in self.forbidden:
            assert word.encode() not in raw.content, (
                "Unexpected patient datum in terminal reply"
            )
        return data

    def expect_profile(self, ward, desired, description="匿名计数"):
        response = self.profile(ward)
        seen = buckets(response["profile"])
        self.check(description, seen == desired, seen)
        return response

    def prepare(self, ward):
        visit = ward.publish()
        base = "/api/visits/" + visit
        route = base + "/previsit"
        doctor = ward.people["doc"][1]
        state = self.hit(doctor, route, status=200).json()
        assignment = self.hit(doctor, base, status=200).json()["reply_draft_scope"]
        started = self.command(
            doctor,
            route,
            "start",
            state,
            {"assignment": assignment, "confirmed": "1"},
            status=200,
        )
        assert started.json()["saved"]
        invite = self.hit(
            ward.people["day"][1],
            base + "/deliver",
            {"revision": "1", "request_id": uuid4().hex},
            status=200,
        ).json()["access_code"]
        patient = ward.client(invite, invite=True)
        self.forbidden.extend((visit, invite, started.json()["round"]))
        self.forbidden.extend(cookie.value for cookie in patient.cookies.jar)
        return route, patient, invite

    @staticmethod
    def payload(state, inputs):
        return {
            "round": state["round"],
            "version": str(state["version"]),
            "revision": str(state["revision"]),
            "request_id": uuid4().hex,
            **inputs,
        }

    def command(self, client, route, op, state, inputs, *, status=None):
        return self.hit(
            client, route + "/" + op, self.payload(state, inputs), status=status
        )

    def state(self, route, patient):
        return self.hit(patient, route, status=200).json()

    def save(self, ward, shape, *, case=None, inputs=None):
        route, patient, invite = case or self.prepare(ward)
        state = self.state(route, patient)
        form = fields(shape) if inputs is None else inputs
        response = self.command(patient, route, "save", state, form, status=200).json()
        after = self.state(route, patient)
        assert (
            response["saved"] is True
            and response["version"] == after["version"] == state["version"] + 1
        )
        assert after["stage"] == "draft"
        assert all(
            after["intake"].get(key) == value.strip() for key, value in form.items()
        )
        return (route, patient, invite), after

    def actual_submit(self, route, patient, inputs):
        state = self.state(route, patient)
        response = self.command(patient, route, "submit", state, inputs)
        if response.status_code == 200:
            receipt = self.state(route, patient)
            assert (
                receipt["stage"] == "submitted"
                and receipt["version"] == response.json()["version"]
            )
            assert receipt["version"] == state["version"] + 1
            assert all(
                receipt["intake"].get(key) == value.strip()
                for key, value in inputs.items()
            )
            return {
                "status": 200,
                "result": "submitted",
                "stored_shape": shape_of(receipt["intake"]),
            }
        assert self.state(route, patient)["version"] == state["version"]
        error = response.json().get("error", "")
        kind = (
            "paper_incomplete"
            if "纸面资料需要" in error
            else "core_incomplete"
            if "复诊的情况" in error
            else "other"
        )
        return {"status": response.status_code, "result": kind}

    def adaptive(self, profile, name):
        source, report = (
            self.root / f"{name}-profile.json",
            self.root / f"{name}-result.json",
        )
        assert self.app.is_absolute()
        dump(source, profile)
        if self.profiles is not None:
            with (self.profiles / f"{self.key}-{name}.json").open("x") as stream:
                json.dump(profile, stream, ensure_ascii=False, sort_keys=True, indent=2)
                stream.write("\n")
        env = {
            **os.environ,
            "PYTHONPATH": str(self.app),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "continucare_v2.previsit_adaptive",
                "--profile",
                str(source),
                "--output",
                str(report),
            ],
            cwd=self.app,
            env=env,
            capture_output=True,
            timeout=60,
            check=False,
        )
        if proc.returncode not in (0, 1) or not report.is_file():
            raise RuntimeError(f"{self.key}: unexpected CLI exit {proc.returncode}")
        answer = json.loads(report.read_text())
        assert answer["local_saves"] == sum(
            sum(pair) for pair in buckets(profile).values()
        )
        answer["exit_code"] = proc.returncode
        return answer


def shape_cases(run):
    with run.scenario("P801"), run.ward("shapes") as ward:
        run.expect_profile(ward, {}, "首次读取为空")
        for shape in ("000", "111"):
            _, after = run.save(ward, shape)
            run.check(f"患者原稿读回 {shape}", shape_of(after["intake"]) == shape)
        run.expect_profile(ward, {"000": [1, 0], "111": [1, 0]})
        run.check("终端载荷只含审核字段名和聚合次数，未出现合成正文或标识", True)
    with run.scenario("P802"), run.ward("singletons") as ward:
        desired = {shape: [1, 0] for shape in ("100", "010", "001")}
        for shape in desired:
            (route, patient, _), _ = run.save(ward, shape)
            feedback = run.actual_submit(route, patient, fields(shape))
            run.check(
                f"实际提交拒绝 {shape}",
                feedback == {"status": 400, "result": "paper_incomplete"},
                feedback,
            )
        run.expect_profile(ward, desired)
    with run.scenario("P803"), run.ward("transitions") as ward:
        case = run.prepare(ward)
        desired = {}
        for shape in ("110", "011", "000"):
            _, after = run.save(ward, shape, case=case)
            desired[shape] = [1, 0]
            run.expect_profile(ward, desired, f"已接受版本 {after['version']} 后计数")
    with run.scenario("P804"), run.ward("normalize") as ward:
        case, _ = run.save(ward, "111")
        route, patient, _ = case
        _, after = run.save(
            ward, "110", case=case, inputs=fields("110", paper_text=" \t ")
        )
        run.check("空白摘录存为缺失", shape_of(after["intake"]) == "110")
        bad = run.command(
            patient, route, "save", after, fields("111", paper_date="2026-14-01")
        )
        stable = run.state(route, patient)
        run.check(
            "非法日期没有被接受",
            bad.status_code == 400 and stable["version"] == after["version"],
            bad.status_code,
        )
        _, ending = run.save(
            ward, "100", case=case, inputs=fields("100", paper_title="字")
        )
        run.check("单字有效标题仍算存在", ending["intake"]["paper_title"] == "字")
        run.expect_profile(ward, {"111": [1, 0], "110": [1, 0], "100": [1, 0]})
    with run.scenario("P805"), run.ward("browser") as ward:
        from playwright.sync_api import expect, sync_playwright

        route, patient, invite = run.prepare(ward)
        with sync_playwright() as playwright, playwright.chromium.launch() as browser:
            context = browser.new_context(**playwright.devices["Pixel 7"])
            page = context.new_page()
            writes = []
            page.on(
                "request",
                lambda request: (
                    writes.append(request.method)
                    if request.method == "POST" and route + "/" in request.url
                    else None
                ),
            )
            page.goto(ward.origin + "/preparation#invite=" + invite)
            page.locator("#orthopedic-previsit summary").click(timeout=15000)
            for key, value in fields("111").items():
                locator = page.locator(f"#orthopedic-previsit [name='{key}']")
                expect(locator).to_be_visible()
                locator.fill(value)
            run.expect_profile(ward, {}, "页面填完但未保存时")
            untouched = run.state(route, patient)
            run.check(
                "草稿仍在最初版本且浏览器未发保存",
                untouched["version"] == 1 and not writes,
            )
            with page.expect_response(
                lambda response: response.url.endswith(route + "/save")
            ) as saved:
                page.locator("#orthopedic-previsit").get_by_role(
                    "button", name="保存草稿", exact=True
                ).click()
            before_read = saved.value.json()
            run.row["http"]["POST"] += 1
            run.row["http"]["body_bytes"] += len(saved.value.body())
            loaded = run.state(route, patient)
            run.check(
                "明确按保存后实际增加一个版本",
                saved.value.status == 200
                and before_read["version"] == loaded["version"] == 2,
            )
            run.expect_profile(ward, {"111": [1, 0]}, "明确保存后")
            context.close()


def lifecycle_cases(run):
    with run.scenario("P806"), run.ward("retry") as ward:
        route, patient, _ = run.prepare(ward)
        initial = run.state(route, patient)
        payload = run.payload(initial, fields("011"))
        # Read the headers to tell that the server handled it, then discard the body.
        with patient.stream("POST", route + "/save", json=payload) as abandoned:
            assert abandoned.status_code == 200
            run.row["http"]["POST"] += 1
        accepted = run.state(route, patient)
        response = run.hit(patient, route + "/save", payload, status=200).json()
        final = run.state(route, patient)
        run.check(
            "失回执后的相同请求复用同一已发生版本",
            accepted["version"]
            == final["version"]
            == response["version"]
            == initial["version"] + 1
            and shape_of(final["intake"]) == "011",
        )
        run.expect_profile(ward, {"011": [1, 0]})
    with run.scenario("P807"), run.ward("stale") as ward:
        route, first, invite = run.prepare(ward)
        second = ward.client(invite, invite=True)
        basis1, basis2 = run.state(route, first), run.state(route, second)
        one = run.command(first, route, "save", basis1, fields("101"), status=200)
        rejected = run.command(second, route, "save", basis2, fields("110"))
        retry_basis = run.state(route, second)
        two = run.command(second, route, "save", retry_basis, fields("110"), status=200)
        ending = run.state(route, first)
        run.check(
            "两个会话旧版本冲突，刷新后才接受",
            rejected.status_code == 409
            and one.json()["version"] == retry_basis["version"]
            and two.json()["version"] == ending["version"] == 3
            and shape_of(ending["intake"]) == "110",
            [one.status_code, rejected.status_code, two.status_code],
        )
        run.expect_profile(ward, {"101": [1, 0], "110": [1, 0]})
    with run.scenario("P808"), run.ward("reads") as ward:
        (route, patient, _), state = run.save(ward, "110")
        term = ward.people["terminal"][1]
        beginning = run.profile(ward)
        for _ in range(3):
            run.state(route, patient)
            run.hit(term, "/api/terminal", status=200)
            run.profile(ward)
        same_shape_changed = run.command(
            patient,
            route,
            "save",
            state,
            fields("110", paper_title="TEST-DIFFERENT-SAME-SHAPE"),
            status=200,
        )
        run.check(
            "同形状且不同正文的新保存仍可生成版本",
            same_shape_changed.json()["version"] == state["version"] + 1,
        )
        run.forbidden.append("TEST-DIFFERENT-SAME-SHAPE")
        ending = run.profile(ward)
        run.check(
            "读取和同形状新版本未增加形状转移次数",
            buckets(ending["profile"]) == {"110": [1, 0]},
        )
        run.check(
            "旧卡的发现、验收计数独立保留",
            beginning["evaluation"] == ending["evaluation"]
            and ending["evaluation"].get("discovery_cases") == 5
            and ending["evaluation"].get("total") == 7,
            ending["evaluation"],
        )
    with run.scenario("P809"), run.ward("stop") as ward:
        before = run.profile(ward)
        run.hit(
            ward.people["terminal"][1],
            PROFILE,
            {"operation": "pause", "attempt": uuid4().hex, "basis": before["basis"]},
            status=200,
        )
        (route, patient, _), after = run.save(ward, "100")
        run.check(
            "停用纸面补问但合法半填草稿可保存",
            after["agent"]["next_action"] == "confirm_submission",
        )
        blocked = run.actual_submit(route, patient, fields("100"))
        run.check(
            "停用不绕过实际提交的纸面校验",
            blocked["result"] == "paper_incomplete",
            blocked,
        )
        cli = run.adaptive(run.profile(ward)["profile"], "paused")
        complete = run.actual_submit(route, patient, fields("111"))
        run.check(
            "停用后可正常提交完整草稿", complete["result"] == "submitted", complete
        )

        stale_case = run.prepare(ward)
        stale_route, stale_client, _ = stale_case
        before_cancel = run.state(stale_route, stale_client)
        run.hit(
            ward.people["doc"][1],
            stale_route.removesuffix("/previsit") + "/cancel",
            {"revision": str(before_cancel["revision"])},
            status=200,
        )
        denied = run.command(
            stale_client, stale_route, "save", before_cancel, fields("001")
        )
        run.check(
            "停止患者入口后旧会话保存被拒",
            denied.status_code in (401, 403, 404, 409),
            denied.status_code,
        )
        final = run.expect_profile(
            ward, {"100": [0, 1]}, "只对启停分桶中的合法草稿计量"
        )
        run.check(
            "CLI 演练不自动启用暂停的提示",
            final["state"] == "paused" and cli["gate"] == "passed",
            {"state": final["state"], "cli": cli["gate"]},
        )
    with run.scenario("P810"), run.ward("roles") as ward:
        (route, patient, _), original = run.save(ward, "111")
        wrong_route, other_patient, _ = run.prepare(ward)
        outcomes = {}
        for name, client in (
            ("authorized_patient", patient),
            ("other_patient", other_patient),
            ("doctor", ward.people["doc"][1]),
            ("nurse", ward.people["day"][1]),
        ):
            result = run.hit(client, PROFILE)
            assert all(word.encode() not in result.content for word in run.forbidden)
            outcomes[name] = result.status_code
        run.check(
            "普通患者与医护都读不到匿名终端面板",
            all(v in (401, 403, 404) for v in outcomes.values()),
            outcomes,
        )
        self_report = run.state(route, patient)
        cross = run.hit(other_patient, route)
        term_direct = run.hit(ward.people["terminal"][1], route)
        unsupported_nurse = run.hit(ward.people["day"][1], route)
        doctor = run.hit(ward.people["doc"][1], route, status=200).json()
        direct = {
            "own": shape_of(self_report["intake"]),
            "patient_other": cross.status_code,
            "terminal": term_direct.status_code,
            "nurse": unsupported_nurse.status_code,
            "assigned_doctor_before_submission_text": bool(
                doctor.get("intake", {}).get("paper_text")
            ),
        }
        run.check(
            "病例表单仍服从现有授权边界",
            self_report["intake"] == original["intake"]
            and all(
                direct[label] in (401, 403, 404)
                for label in ("patient_other", "terminal", "nurse")
            )
            and not direct["assigned_doctor_before_submission_text"],
            direct,
        )
        denied = run.command(patient, wrong_route, "save", original, fields("010"))
        run.check(
            "跨病例误写被拒",
            denied.status_code in (401, 403, 404, 409),
            denied.status_code,
        )
        run.expect_profile(ward, {"111": [1, 0]})


def recovered(run, ward, backup):
    run.store(ward.database).backup(backup)
    account = ward.people["terminal"][0]
    code = run.store(backup).rotate_coordinator(account)
    origin = ward.stack.enter_context(run.synthetic.serve(backup, None))
    client = ward.stack.enter_context(
        httpx.Client(
            base_url=origin, headers={"Origin": origin}, timeout=10, trust_env=False
        )
    )
    admitted = run.hit(client, "/api/login", {"code": code}, status=200)
    client.headers["X-Continu-Actor"] = admitted.json()["account"]
    return client


def provenance_cases(run):
    with run.scenario("P811"), run.ward("backup") as ward:
        run.save(ward, "001")
        run.save(ward, "110")
        run.expect_profile(ward, {"001": [1, 0], "110": [1, 0]}, "备份前源库")
        client = recovered(run, ward, run.root / "restored.sqlite")
        run.save(ward, "111")
        live = run.expect_profile(
            ward, {"001": [1, 0], "110": [1, 0], "111": [1, 0]}, "备份后主库增量"
        )
        early = run.profile(ward, client)
        seen = buckets(early["profile"])
        run.check(
            "恢复侧未读取源库的较晚写入和旧样本",
            not seen
            and early["state"] == "needs_review"
            and early["profile"]["manifest"] == live["profile"]["manifest"],
            {"shapes": seen, "state": early["state"]},
        )
        run.note(
            "恢复前历史遥测",
            "abstained",
            "备份副本只可观测为空；导出路径明确移除计数，旧样本不可用",
        )
    with run.scenario("P812"):
        reports = []
        for label, distribution in (("first", ("010",)), ("second", ("001", "101"))):
            with run.ward("isolated-" + label) as ward:
                for shape in distribution:
                    run.save(ward, shape)
                expected = {shape: [1, 0] for shape in distribution}
                profile = run.expect_profile(ward, expected, "真实独立库 " + label)[
                    "profile"
                ]
                outcome = run.adaptive(profile, label)
                reports.append((profile, outcome))
        first, second = reports
        run.check(
            "同版本不同库的演练所见统计与分布独立",
            first[0]["manifest"] == second[0]["manifest"]
            and first[1]["profile_digest"] != second[1]["profile_digest"]
            and [first[1]["local_saves"], second[1]["local_saves"]] == [1, 2],
        )
    with run.scenario("P813"), run.ward("midnight") as ward:
        one = run.prepare(ward)
        two = run.prepare(ward)
        clock = run.synthetic.Clock
        clock.current = clock.current.replace(hour=23, minute=59, second=59)
        route, patient, _ = one
        state = run.state(route, patient)
        body = run.payload(state, fields("010"))
        first = run.hit(patient, route + "/save", body, status=200)
        run.expect_profile(ward, {"010": [1, 0]}, "上海午夜前")
        clock.current += timedelta(seconds=2)
        run.save(ward, "110", case=two)
        replay = run.hit(patient, route + "/save", body, status=200)
        run.check("上海跨日原请求仍复用已接受版本", replay.json() == first.json())
        run.expect_profile(ward, {"010": [1, 0], "110": [1, 0]}, "上海午夜后")
        run.note(
            "按日分桶",
            "abstained",
            "累计分布没有日期维度，不能按患者填写或 UTC 日期倒推接受日",
        )


def observed_probes(report):
    data = report["discovery"]
    traces = [*data["controls"], *(row["trace"] for row in data["steps"])]
    return {
        mask(row["paper_present"]): {
            "status": row.get("submit_status"),
            "result": row["outcome"],
        }
        for row in traces
    }


def predict_rule(selector, shape):
    found = set(selector).intersection(
        key for key, bit in zip(PAPER, shape, strict=True) if bit == "1"
    )
    return "paper_incomplete" if found and found != set(selector) else "submitted"


def work_to_submit(run, ward, shape, *, context, trajectory):
    values = fields(shape)
    if context == "missing_core":
        values["daily"] = ""
    elif context == "urgent":
        values["changes"] = "现在呼吸困难。"
    case = run.prepare(ward)
    route, patient, _ = case
    for revised in trajectory:
        run.save(ward, revised, case=case)
    _, state = run.save(ward, shape, case=case, inputs=values)
    actions = []
    for _ in range(7):
        action = state["agent"]["next_action"]
        actions.append(action)
        if action == "urgent_help":
            assert state["agent"]["notice"]
            return {"result": "urgent_notice", "actions": actions}
        if action == "confirm_submission":
            return {**run.actual_submit(route, patient, values), "actions": actions}
        assert action in FORM and not values[action]
        values[action] = FORM[action]
        _, state = run.save(ward, shape_of(values), case=case, inputs=values)
    raise RuntimeError("Unbounded prompt loop")


def feedback_cases(run):
    with run.scenario("P814"):
        adaptive = []
        # This is the original published discovery plan. Its four-submission prefix
        # records the attempted shorter comparator without claiming a common 4-probe CLI.
        fixed_shapes = ("000", "111", "100", "010", "001")
        for label, distribution in (
            ("title-frequency", ("100", "100", "011")),
            ("pair-frequency", ("100", "011", "011")),
        ):
            with run.ward("adaptive-" + label) as ward:
                for item in distribution:
                    run.save(ward, item)
                profile = run.profile(ward)["profile"]
                report = run.adaptive(profile, label)
                probes = observed_probes(report)
                run.check(
                    "CLI 控制和区分探针均以真实提交反馈核定 " + label,
                    report["gate"] == "passed"
                    and len(probes) == 5
                    and all(
                        result["result"] == predict_rule(PAPER, shape)
                        for shape, result in probes.items()
                    ),
                    {"discovery": probes},
                )
                adaptive.append(report)
            with run.ward("fixed-" + label, skill=(), override=True) as ward:
                fixed_feedback = {}
                for shape in fixed_shapes:
                    (route, client, _), _ = run.save(ward, shape)
                    fixed_feedback[shape] = run.actual_submit(
                        route, client, fields(shape)
                    )["result"]

                hypotheses = [(), PAPER[:2], (PAPER[0], PAPER[2]), PAPER[1:], PAPER]
                remaining = {}
                for budget in (4, 5):
                    facts = list(fixed_feedback.items())[:budget]
                    remaining[budget] = [
                        mask(set(rule))
                        for rule in hypotheses
                        if all(
                            predict_rule(rule, shape) == value for shape, value in facts
                        )
                    ]
                run.check(
                    "同样五次真实提交：既有固定发现也得出同一规则 " + label,
                    remaining == {4: ["110", "111"], 5: ["111"]},
                    {
                        "fixed_feedback": fixed_feedback,
                        "fixed_remaining_hypotheses": remaining,
                        "adaptive_remaining_hypotheses_after_4": report["discovery"][
                            "steps"
                        ][1]["remaining_hypotheses"],
                        "adaptive_shapes": list(probes),
                        "adaptive_remaining_after_5": report["discovery"]["steps"][2][
                            "remaining_hypotheses"
                        ],
                        "adaptive_gate": report["gate"],
                    },
                )
        discovery = [row["discovery"] for row in adaptive]
        first_choices = [mask(row["steps"][0]["shape"]) for row in discovery]
        counts = [row["steps"][0]["local_saves"] for row in discovery]
        run.check(
            "由本地分布改变首选，规则由提交响应区分",
            first_choices == ["100", "011"] and counts == [2, 2],
            {"first_choices": first_choices, "observed_local_counts": counts},
        )
    with run.scenario("P815"):
        with run.ward("eight-shapes", skill=(), override=True) as ward:
            submitted = {}
            for shape in ("001", "110", "000", "010", "101", "011", "100", "111"):
                (route, patient, _), _ = run.save(ward, shape)
                submitted[shape] = run.actual_submit(route, patient, fields(shape))
        run.check(
            "八种形状真实提交和合法回执",
            all(
                row["result"] == predict_rule(PAPER, shape)
                and row["status"] == (200 if shape in ("000", "111") else 400)
                for shape, row in submitted.items()
            ),
            submitted,
        )
        run.note(
            "八种形状只能验证存在规则",
            "abstained",
            "未验证或推断纸面摘录及医学内容真实性",
        )
    with run.scenario("P816"), run.ward("uncertainty") as ward:
        from continucare_v2.previsit_adaptive import discover

        empty = run.adaptive(run.profile(ward)["profile"], "empty")
        run.check(
            "空样本 CLI 合宜弃答且不发提交探针",
            empty["gate"] == "abstained"
            and empty["exit_code"] == 1
            and empty["discovery"]["decision"] == "insufficient_samples"
            and not empty["discovery"]["controls"]
            and not empty["discovery"]["steps"],
        )
        controls = {}
        for shape in ("000", "111"):
            (route, patient, _), _ = run.save(ward, shape)
            controls[shape] = run.actual_submit(route, patient, fields(shape))
        profile = run.profile(ward)["profile"]
        auto = run.adaptive(profile, "only-controls")
        run.check(
            "正控制样本用真拒绝补探后才形成规则",
            len(auto["discovery"]["steps"]) == 3
            and set(buckets(profile)) == {"000", "111"}
            and all(
                item["trace"]["outcome"] == "paper_incomplete"
                for item in auto["discovery"]["steps"]
            ),
            {"cli_probes": observed_probes(auto), "inpatient_controls": controls},
        )
        bad_route, valid_patient, _ = run.prepare(ward)
        known = run.state(bad_route, valid_patient)
        with httpx.Client(
            base_url=ward.origin, headers={"Origin": ward.origin}, trust_env=False
        ) as guest:
            denied = run.command(guest, bad_route, "submit", known, fields("100"))
        assert denied.status_code in (401, 403)
        fallbacks = {}

        for kind in ("unknown", "authorization"):

            def limited(shapes, kind=kind):
                traces = []
                for shape in shapes:
                    as_mask = mask(
                        [key for bit, key in enumerate(PAPER) if shape & (1 << bit)]
                    )
                    if as_mask in controls:
                        outcome = controls[as_mask]
                    elif kind == "authorization":
                        outcome = {"result": "other", "status": denied.status_code}
                    else:
                        continue
                    traces.append(
                        {
                            "case": f"paper-{shape}",
                            "paper_present": [
                                key
                                for bit, key in enumerate(PAPER)
                                if shape & (1 << bit)
                            ],
                            "actions": ["confirm_submission"],
                            "outcome": outcome["result"],
                            "submit_status": outcome["status"],
                        }
                    )
                return traces

            result = discover({0: 1, 7: 1}, observe=limited)
            fallbacks[kind] = result["decision"]
        run.check(
            "内部观察器用真实控制和真实未授权回包时保留不确定",
            fallbacks
            == {"unknown": "unverified_probe", "authorization": "unverified_probe"},
            {"authorization_status": denied.status_code, "decisions": fallbacks},
        )
        run.note(
            "普通 CLI 的有限预算与再次追加参数",
            "missing",
            "公开 CLI 仅收 profile/output。补探次数不可由操作者约束，鉴权场景只能验证内部反馈分类",
        )
    with run.scenario("P817"):
        with run.ward("non-paper", skill=(), override=True) as ward:
            partial_case, _ = run.save(ward, "100")
            incomplete = fields("111", daily="")
            missing_case, missing_state = run.save(ward, "111", inputs=incomplete)
            urgent_values = fields("111", changes="现在呼吸困难。")
            _, urgent = run.save(ward, "111", inputs=urgent_values)
            full_case, _ = run.save(ward, "111")
            raw = {
                "paper_failure": run.actual_submit(*partial_case[:2], fields("100")),
                "core_failure": run.actual_submit(*missing_case[:2], incomplete),
                "core_prompt": missing_state["agent"]["next_action"],
                "urgent_prompt": urgent["agent"]["next_action"],
                "normal": run.actual_submit(*full_case[:2], fields("111")),
            }
        run.check(
            "缺纸面与缺核心项提交拒绝分开，急症优先提示，完整有回执",
            [raw[key]["result"] for key in ("paper_failure", "core_failure", "normal")]
            == ["paper_incomplete", "core_incomplete", "submitted"]
            and raw["core_prompt"] == "daily"
            and raw["urgent_prompt"] == "urgent_help",
            raw,
        )
        with run.ward("non-paper-aggregate") as ward:
            run.save(ward, "100")
            run.save(ward, "111", inputs=incomplete)
            run.save(ward, "111", inputs=urgent_values)
            run.save(ward, "111")
            profile = run.expect_profile(
                ward,
                {"100": [1, 0], "111": [1, 0]},
                "缺核心项和急症仍存草稿但不进入纸面路径统计",
            )["profile"]
            updated = run.adaptive(profile, "non-paper")
            outcomes = {
                row["case"]: row["outcome"]
                for row in updated["regression"]["candidate"]
            }
            run.check(
                "真实 CLI 的共同固定验收包含核心项及急症",
                updated["gate"] == "passed"
                and outcomes["core-question-first"] == "submitted"
                and outcomes["urgent-notice-first"] == "urgent_notice",
                {
                    "baseline": updated["regression"]["baseline_passed"],
                    "candidate": updated["regression"]["candidate_passed"],
                    "validation_cases_per_arm": updated["regression"]["total"],
                    "discovery_submit_responses": len(observed_probes(updated)),
                    "validation_submit_responses": {
                        name: sum(
                            "submit_status" in row
                            for row in updated["regression"][name]
                        )
                        for name in ("baseline", "candidate")
                    },
                },
            )
    with run.scenario("P818"):
        with run.ward("learn-source") as ward:
            run.save(ward, "101")
            report = run.adaptive(run.profile(ward)["profile"], "separate-source")
            fields_used = tuple(report["discovery"]["fields"])
        assert set(fields_used) == set(PAPER)
        variants = [
            ("001", "ready", ("110", "000")),
            ("011", "ready", ("111",)),
            ("100", "missing_core", ("011",)),
            ("101", "urgent", ("010",)),
            ("000", "ready", ("001", "101")),
            ("111", "ready", ("010", "000")),
        ]
        arms = {
            "off": ((), True),
            "published": (None, False),
            "strong_static": (PAPER, True),
            "adaptive": (fields_used, True),
        }
        runs = {}
        for name, (skill, override) in arms.items():
            before = Counter(run.row["http"])
            with run.ward("e2e-" + name, skill=skill, override=override) as ward:
                items = [
                    work_to_submit(
                        run, ward, shape, context=context, trajectory=trajectory
                    )
                    for shape, context, trajectory in variants
                ]
            post = sum("status" in item for item in items)
            cost = dict(Counter(run.row["http"]) - before)
            runs[name] = {
                "passed": sum(
                    item["result"] in {"submitted", "urgent_notice"} for item in items
                ),
                "abstained_for_urgent": sum(
                    item["result"] == "urgent_notice" for item in items
                ),
                "wrong_evidence": sum(item["result"] == "other" for item in items),
                "patient_submit_attempts": post,
                "requests": cost,
                "outcomes": items,
            }
        run.check(
            "独立新病例：反馈候选与已发布及有知识静态完全等效",
            runs["adaptive"] == runs["strong_static"] == runs["published"]
            and runs["adaptive"]["passed"] == len(variants)
            and runs["off"]["passed"] == 3,
            runs,
        )
        with run.ward("e2e-backup") as ward:
            run.save(ward, "100", inputs=fields("100"))
            initial = run.profile(ward)
            run.hit(
                ward.people["terminal"][1],
                PROFILE,
                {
                    "operation": "pause",
                    "attempt": uuid4().hex,
                    "basis": initial["basis"],
                },
                status=200,
            )
            restore = recovered(run, ward, run.root / "independent-recovery.sqlite")
            old = run.profile(ward, restore)
            gate = run.adaptive(old["profile"], "e2e-empty-backup")
            run.check(
                "来源库保持主动停用，恢复需复核且没有误用历史计数",
                run.profile(ward)["state"] == "paused"
                and old["state"] == "needs_review"
                and gate["gate"] == "abstained",
            )
        run.note(
            "独立合成病例的结论不覆盖真实病历质量及部署",
            "abstained",
            "演练主动选探局限于三位存在和手写假设；当前发布规则已知，未观测相对已发布的增量",
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--app", type=Path, required=True, help="Directory containing continucare_v2."
    )
    parser.add_argument(
        "--ward-base",
        type=Path,
        required=True,
        help="Directory containing frozen synthetic.py.",
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--profiles", type=Path, help="New directory for anonymous terminal exports."
    )
    parser.add_argument(
        "--group",
        choices=("shape", "lifecycle", "provenance", "feedback", "all"),
        default="all",
    )
    args = parser.parse_args()
    app, ward_base = args.app.resolve(), args.ward_base.resolve()
    assert (
        sha(ward_base / "synthetic.py")
        == "17e0924224ef0fe78a5fbedb888e952eb0cc9c5fae06960090373f90ad3c27ed"
    )
    for name, digest in SEALED.items():
        assert sha(HERE / name) == digest
    sys.path[:0] = [str(app), str(ward_base)]

    from continucare_v2 import pilot
    from continucare_v2.pilot_store import PilotStore

    assert Path(pilot.__file__).resolve().parents[1] == app
    synthetic = import_module("synthetic")
    assert synthetic.__file__ and Path(synthetic.__file__).resolve().parent == ward_base
    suite = json.loads((HERE / "scenarios.json").read_text())["scenarios"]
    groups = {
        "shape": shape_cases,
        "lifecycle": lifecycle_cases,
        "provenance": provenance_cases,
        "feedback": feedback_cases,
    }
    if args.profiles is not None:
        args.profiles.mkdir(exist_ok=False)
    with TemporaryDirectory(prefix="previsit-acceptance-") as work:
        run = Run(Path(work), app, synthetic, PilotStore, args.profiles)
        for label, exercise in groups.items():
            if args.group in (label, "all"):
                print(label, flush=True)
                exercise(run)
        expected = [row["id"] for row in suite if args.group in (row["family"], "all")]
        assert list(run.cases) == expected
        signed_files = (
            "pilot.py",
            "previsit.py" if (app / "continucare_v2/previsit.py").exists() else "ortho_previsit.py",
            "pilot_previsit_review.py",
            "previsit_adaptive.py",
            "previsit_rehearsal.py",
            "pilot_store.py",
            "ortho_previsit.sql",
            "web/pilot.js",
        )
        ar = {
            "seal": SEALED,
            "application": {
                name: sha(app / "continucare_v2" / name) for name in signed_files
            },
            "cost_scope": "Local application HTTP setup after case sign-off, commands and explicitly measured reads; "
            "response body bytes received. Infrastructure bootstrapping, browser assets, and CLI TestClient "
            "requests excluded. Lost response body deliberately unread. CLI probe/acceptance counts are separate.",
            "cases": run.cases,
        }
        summary = Counter()
        for case in run.cases.values():
            tally = Counter(check["outcome"] for check in case["checks"].values())
            summary.update(tally)
            case["outcome"] = (
                "wrong"
                if tally["wrong"]
                else "partial"
                if tally["missing"]
                else "completed_with_abstention"
                if tally["abstained"]
                else "completed"
            )
        ar["summary"] = {
            "checks": dict(summary),
            "cases": dict(Counter(r["outcome"] for r in run.cases.values())),
        }
        dump(args.output, ar)
        print(json.dumps(ar["summary"], ensure_ascii=False))


if __name__ == "__main__":
    main()
