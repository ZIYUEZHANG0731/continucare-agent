"""Paired synthetic HTTP trial of patient-discovered, terminal-approved reply retrieval."""

import argparse
import json
import os
import sqlite3
import sys
from contextlib import ExitStack, closing
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from uuid import uuid4

import httpx

from continucare_v2.alignment import CompatibleFocus
from continucare_v2.pilot_store import PilotStore
from continucare_v2.store import WorkflowError
from continucare_v2.tool_learning import OPTIONAL, REQUIRED

from .roster_burst import seed
from .timeline_live import REVIEW, MeteredPlanner, login, serve

TRAIN = (
    "材料我整理到一半，复诊还差哪些？", "帮我核对下门诊资料还缺什么", "下周复查，我准备的东西有没有漏掉？",
    "复诊清单有哪项还没勾？", "出门前想核对一下，复诊资料齐不齐？", "复诊的准备进度怎么样？",
    "这回去医院我还有哪些材料没准备？", "门诊材料都备齐了吗？",
)
TEST = (
    "明天复诊我还差什么东西没带齐？", "这趟回诊要准备的材料，我漏了哪件？", "我先把复查的资料归了个类，还缺哪样呢",
    "进诊室之前想看看门诊清单还剩什么没勾", "要回去复诊了，准备的材料还有啥没弄完",
    "请看一下我预问诊的准备进度，还有遗漏吗",
)
EMPTY = "想对一下清单，复诊的材料齐了吗？"


def cases(store: PilotStore) -> tuple[str, list]:
    questions = (*TRAIN, *TEST, EMPTY)
    groups, assignments, _ = seed(store, {"doctor": 1, "nurse": 1, "terminal": 1, "patient": len(questions)})
    doctor, nurse = (store.login(groups[role][0][1]) for role in ("doctor", "nurse"))
    rows = []
    for (account, code, _), question in zip(groups["patient"], questions, strict=True):
        visit, = assignments[account]
        reply = ""
        if question != EMPTY:
            reply = f"请带上合成回执 {uuid4().hex}"
            patient = store.login(code, role="patient")
            version = cast(dict, store.detail(patient, visit)["task"])["version"]
            store.advance(patient, visit, 1, version, uuid4().hex, "ask", "复诊资料请帮我核实一下")
            version = cast(dict, store.detail(nurse, visit)["task"])["version"]
            store.escalate(nurse, visit, 1, version)
            store.advance(doctor, visit, 1, version, uuid4().hex, "answer", reply)
        rows.append((code, visit, question, reply))
    return groups["terminal"][0][1], rows


def rule(terminal: httpx.Client) -> dict:
    rules = terminal.get(REVIEW).raise_for_status().json()["rules"]
    return next((r for r in rules if r.get("discovered")
                 and (r["goal"], r["failed"], r["recovery"]) == ("visit", "previous", "replies")), {})


def query(origin: str, case: tuple, *, train: bool = False) -> dict:
    code, visit, question, reply = case
    with ExitStack() as stack:
        patient = login(stack, origin, "patient", code)

        def ask(ticket: str = "") -> tuple[dict, bool, str]:
            fields = {"question": question, "revision": "1"}
            if ticket:
                fields["preparation_retry"] = ticket
            plan = patient.post(f"/api/visits/{visit}/ask-plan", json=fields).raise_for_status().json()["preparation"]
            step = next((step for step in plan["steps"] if step["tool"] == "replies"), {})
            if not reply:
                return plan, step.get("state") == "empty" and step["items"] == [], ""
            items = [(item["kind"], item["text"]) for item in step.get("items", [])]
            if items and items != [("question_reply", reply)]:
                raise RuntimeError("unexpected signed evidence")
            found = step.get("state") == "found" and bool(items)
            return plan, found, step.get("resolution", {}).get("status", "")

        plan, hit, _ = ask()
        if not reply:
            return {"mode": plan["mode"], "empty": hit}
        manual = confirmed = False
        if train and not hit:
            ticket = next((o["retry"] for o in plan["offers"] if (o["failed"], o["tool"]) == ("previous", "replies")), "")
            if ticket:
                retry, found, status = ask(ticket)
                manual = found and retry["mode"] == "manual"
                # Only the synthetic training patient can confirm their exact signed receipt.
                if manual and status == "supported" and retry.get("feedback"):
                    receipt = patient.post(f"/api/visits/{visit}/timeline/feedback", json={
                        "question": question, "revision": "1", "basis": retry["feedback"], "result": "yes",
                    }).raise_for_status().json()
                    confirmed = receipt.get("helpful") is True
        return {"mode": plan["mode"], "first": hit, "manual": manual, "confirmed": confirmed}


def run(model: CompatibleFocus) -> dict:
    limit = (len(TRAIN) + 2 * len(TEST) + 1) * (len(REQUIRED["visit"]) + len(OPTIONAL["visit"]))
    planner = MeteredPlanner(model, limit)
    training, pairs, counterexample = [], [], {}
    missing = []
    approval: dict = {"isolated": False}
    with TemporaryDirectory(prefix="synthetic-preparation-") as folder, ExitStack() as stack:
        database, twin = Path(folder) / "original.sqlite", Path(folder) / "approved.sqlite"
        store = PilotStore(database)
        code, rows = cases(store)
        original = stack.enter_context(serve(database, planner))
        terminal = login(stack, original, "terminal", code)
        for row in rows[:len(TRAIN)]:
            training.append(query(original, row, train=True))
            if sum(t["confirmed"] for t in training) == 3:
                break
        training_counts = {key: sum(t[key] for t in training) for key in ("first", "manual", "confirmed")}
        candidate = rule(terminal)
        approval.update({k: candidate.get(k) for k in (
            "positive", "negative", "shadow_verified", "helpful", "unhelpful", "pending",
        )})
        if training_counts["confirmed"] < 3:
            missing.append("insufficient_training")
        elif not (candidate.get("can_approve") and candidate["positive"] == candidate["helpful"] == 3
                  and not candidate["negative"]):
            missing.append("verified_manual_evidence")
        else:
            with closing(store.connect()) as source, closing(sqlite3.connect(twin)) as copy:
                source.backup(copy)
            approved = stack.enter_context(serve(twin, planner))
            reviewer = login(stack, approved, "terminal", code)
            fields = {k: candidate[k] for k in ("goal", "failed", "recovery", "basis")}
            reviewer.post(REVIEW, json=fields | {"operation": "approve"}).raise_for_status()
            arms = {"original": original, "approved": approved}
            for i, row in enumerate(rows[len(TRAIN):-1]):
                order = list(arms) if i % 2 == 0 else list(reversed(arms))
                pairs.append({"order": order, **{k: query(arms[k], row) for k in order}})
            approval["isolated"] = rule(terminal)["state"] == "verified" and rule(reviewer)["state"] == "active"
            if not approval["isolated"]:
                missing.append("isolated_approval")
            if not all(p["approved"]["first"] for p in pairs):
                missing.append("approved_signed_replies")
            counterexample = query(approved, rows[-1])
            final = rule(reviewer)
            counterexample["paused"] = final["state"] == "paused" and final["last_decision"] == "counterexample"
            if not counterexample["empty"] or not counterexample["paused"]:
                missing.append("counterexample_pause")
    calls = planner.report()
    trials = training + [p[arm] for p in pairs for arm in p["order"]] + ([counterexample] if counterexample else [])
    fallback = sum(t["mode"] != "model" for t in trials)
    if fallback or calls["sent"] != calls["valid"] or not calls["valid"] or any(
        calls[k] for k in ("input_rejected", "budget_exhausted", "unfinished")
    ):
        missing.append("model_only")
    gains = sum(not p["original"]["first"] and p["approved"]["first"]
                and p["original"]["mode"] == p["approved"]["mode"] == "model" for p in pairs)
    if pairs and not gains:
        missing.append("no_observed_gain")
    return {"approval": approval, "training": training, "training_counts": training_counts,
            "pairs": pairs, "counterexample": counterexample, "model_calls": calls,
            "fallback": fallback, "paired_gains": gains, "acceptance": {"passed": not missing, "missing": missing}}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True, help="Allow model requests for synthetic tasks.")
    parser.parse_args()
    base = os.environ.get("CONTINUCARE_MODEL_BASE_URL")
    model = os.environ.get("CONTINUCARE_MODEL_NAME")
    if not base or not model:
        parser.error("set CONTINUCARE_MODEL_BASE_URL and CONTINUCARE_MODEL_NAME in the runtime environment")
    try:
        endpoint = CompatibleFocus.configured(base, model, os.environ.get("CONTINUCARE_MODEL_API_KEY", ""))
    except ValueError:
        parser.error("invalid model configuration")
    try:
        result = run(endpoint)
    except (httpx.HTTPError, OSError, RuntimeError, KeyError, ValueError, StopIteration, WorkflowError):
        print("Synthetic HTTP setup or approval failed. No result was recorded.", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return int(not result["acceptance"]["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
