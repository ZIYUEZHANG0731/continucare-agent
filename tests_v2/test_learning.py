import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import pytest
from starlette.testclient import TestClient
from test_clinical_rag import bundle, doc, stub_api

from continucare_v2.handoff import HospitalReader
from continucare_v2.handoff_app import create_handoff_app
from continucare_v2.handoff_review import ReviewAgent
from continucare_v2.handoff_store import Ledger
from continucare_v2.store import WorkflowError

ALIAS = "三月平均糖指标是什么"
TARGET = "病历糖化血红蛋白"
SECOND_TOPIC = "病历血压"
EXPECTED = ["a-note", "z-note", "z-note", "z-note", None, "a1c", None, "home-bp"]


def charts(subject, version="5", first="原稿", preferred="复核稿"):
    return bundle(
        doc(f"糖化血红蛋白和血压的随访摘要 · {first}", subject=subject, identifier="z-note", version=version),
        doc(f"糖化血红蛋白和血压的随访摘要 · {preferred}", subject=subject, identifier="a-note", version=version),
    )


def seed(path):
    ledger = Ledger(path)
    run = ledger.start("合成随访", [("A", "病例甲"), ("B", "病例乙")], connect=False)
    a, b = [row["id"] for row in ledger.view(run)["cases"]]
    ledger.import_clinical(run, 1, a, "record", charts("A"))
    ledger.import_clinical(run, 2, b, "record", charts("B"))
    return ledger, run, a, b


def ask(ledger, run, case, question, request_id=None):
    return ReviewAgent(ledger).ask(run, ledger.view(run)["revision"], request_id or uuid4().hex, question, case)


def first_ref(answer):
    if not answer["citations"]:
        return None
    ref = answer["citations"][0]["reference"]
    if ref.startswith("knowledge:"):
        return ref.split(":")[2]
    return ref.split("/")[1].split(".")[0]


def correct(ledger, run, case, answer):
    token = next(option["token"] for option in answer["feedback"][0]["options"] if "/a-note." in option["reference"])
    ledger.correct_case(run, answer["revision"], case, answer["request_id"], "record", token, uuid4().hex)


def publish_alias(ledger, operation):
    status = ledger.learning_status()
    proposal = status["proposals"][0]
    ledger.change_alias(proposal["id"], operation, status["version"], proposal["evaluation"]["manifest"], uuid4().hex)


class CaseWideLedger(Ledger):
    """Comparison variant using the same evidence token across all topics on a case."""

    def case_preferences(self, run, version, case, topic):
        return super().case_preferences(run, version, case, "a1c")


def benchmark(path, mode):
    ledger, run, a, b = seed(path)
    initial = ask(ledger, run, a, TARGET)
    if mode != "baseline":
        correct(ledger, run, a, initial)
    reopened = CaseWideLedger(path) if mode == "case-wide" else Ledger(path)
    outcomes = [first_ref(ask(reopened, run, case, question))
                for case, question in ((a, TARGET), (b, TARGET), (a, SECOND_TOPIC))]
    revision = ledger.view(run)["revision"]
    ledger.import_clinical(run, revision, a, "record", charts("A", version="6"))
    outcomes.append(first_ref(ask(reopened, run, a, TARGET)))
    outcomes.append(first_ref(ask(reopened, run, a, ALIAS)))
    ask(reopened, run, b, ALIAS)
    if mode != "baseline":
        publish_alias(reopened, "release")
    outcomes.append(first_ref(ask(reopened, run, b, ALIAS)))
    if mode != "baseline":
        publish_alias(reopened, "rollback")
    outcomes.extend(first_ref(ask(reopened, run, b, q)) for q in (ALIAS, "家庭血压怎么测"))
    gates = {
        "other_case": outcomes[1] == "z-note",
        "different_topic": outcomes[2] == "z-note",
        "new_version": outcomes[3] == "z-note",
        "pending_inactive": outcomes[4] is None,
        "rollback": outcomes[6] is None,
        "existing_topic": outcomes[7] == "home-bp",
    }
    return {
        "corpus": "feedback/1", "implementation": mode, "python": ".".join(map(str, sys.version_info[:3])),
        "actual": outcomes, "expected": EXPECTED, "exact": sum(a == b for a, b in zip(outcomes, EXPECTED, strict=True)),
        "total": len(EXPECTED), "gates": gates,
    }


def test_feedback_benchmark_selects_topic_bound_preference(tmp_path):
    broad = benchmark(tmp_path / "broad.sqlite", "case-wide")
    winner = benchmark(tmp_path / "scoped.sqlite", "scoped")
    assert broad["exact"] == 7 and not broad["gates"]["different_topic"]
    assert winner["exact"] == 8 and all(winner["gates"].values())


def test_verified_feedback_undo_and_old_version_reject(tmp_path):
    ledger, run, a, b = seed(tmp_path / "case.sqlite")
    first = ask(ledger, run, a, TARGET)
    token = next(it["token"] for it in first["feedback"][0]["options"] if "/a-note." in it["reference"])
    request = uuid4().hex
    with pytest.raises(WorkflowError) as wrong_case:
        ledger.correct_case(run, 3, b, first["request_id"], "record", token, request)
    assert wrong_case.value.status == 409
    with pytest.raises(WorkflowError) as forged:
        ledger.correct_case(run, 3, a, first["request_id"], "record", "f" * 64, request)
    assert forged.value.status == 400
    ledger.correct_case(run, 3, a, first["request_id"], "record", token, request)
    ledger.correct_case(run, 3, a, first["request_id"], "record", token, request)
    assert ledger.view(run)["revision"] == 4
    with pytest.raises(WorkflowError) as changed_request:
        ledger.correct_case(run, 3, a, first["request_id"], "record", "", request)
    assert changed_request.value.status == 409
    after = ask(Ledger(ledger.path), run, a, TARGET)
    assert first_ref(after) == "a-note" and "优先显示已核对的引用" in after["answer"]
    ledger.correct_case(run, 4, a, after["request_id"], "record", "", uuid4().hex)
    assert first_ref(ask(Ledger(ledger.path), run, a, TARGET)) == "z-note"
    with pytest.raises(WorkflowError) as stale:
        ledger.correct_case(run, 3, a, first["request_id"], "record", token, uuid4().hex)
    assert stale.value.status == 409


def test_repeated_public_miss_approval_rollback_and_independent_scope_holdout(tmp_path):
    ledger, run, a, b = seed(tmp_path / "rules.sqlite")
    idempotent = uuid4().hex
    assert first_ref(ask(ledger, run, a, ALIAS, idempotent)) is None
    ask(ledger, run, a, ALIAS, idempotent)
    assert ledger.learning_status()["proposals"] == []
    ask(ledger, run, b, ALIAS)
    proposal = ledger.learning_status()["proposals"][0]
    assert not proposal["active"] and proposal["evaluation"]["passed"]
    key, manifest = proposal["id"], proposal["evaluation"]["manifest"]

    with pytest.raises(WorkflowError) as invalid:
        ledger.change_alias(key, "release", 0, "0" * 64, uuid4().hex)
    assert invalid.value.status == 409

    def promote(request):
        try:
            ledger.change_alias(key, "release", 0, manifest, request)
        except WorkflowError as problem:
            return problem.status
        return 200

    requests = [uuid4().hex, uuid4().hex]
    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(promote, requests))
    assert sorted(statuses) == [200, 409]
    assert first_ref(ask(ledger, run, b, ALIAS)) == "a1c"
    for sequence in (
        ["CR和家庭血压怎么测", "CR是什么"],
        ["CR是什么", "CR和家庭血压怎么测"],
    ):
        for question in sequence:
            assert first_ref(ask(ledger, run, b, question)) == ("home-bp" if "家庭血压" in question else None)
    assert first_ref(ask(ledger, run, b, ALIAS)) == "a1c"
    ledger.change_alias(key, "rollback", 1, manifest, uuid4().hex)
    assert promote(requests[statuses.index(200)]) == 200
    resumed = ask(ledger, run, "remember", "这个指标代表什么？")
    assert not resumed["citations"]
    assert first_ref(ask(Ledger(ledger.path), run, b, ALIAS)) is None
    assert ledger.alias_state() == (2, frozenset())


def test_feedback_http_scope_and_origin(tmp_path):
    db, run, a, _ = seed(tmp_path / "api.sqlite")
    result = ask(db, run, a, TARGET)
    origin = "http://127.0.0.1:8795"
    with TestClient(create_handoff_app(db.path, port=8795, key="X" * 43), base_url=origin) as client:
        assert client.get("/api/learning").status_code == 401
        client.post("/api/login", json={"code": "X" * 43}, headers={"Origin": origin})
        case_path = f"/api/runs/{run}/{a}/feedback"
        fields = {"revision": "3", "turn": result["request_id"], "request_id": uuid4().hex,
                  "kind": "record", "token": result["feedback"][0]["options"][1]["token"]}
        assert client.post(case_path, json=fields, headers={"Origin": "https://example.test"}).status_code == 403
        assert client.post(case_path, json=fields, headers={"Origin": origin}).json()["revision"] == 4


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("variant", choices=("baseline", "case-wide", "scoped"))
    args = parser.parse_args()
    with TemporaryDirectory() as temp:
        print(json.dumps(benchmark(Path(temp) / "synthetic.sqlite", args.variant), ensure_ascii=False))


def test_rolled_back_alias_cannot_authorize_queued_feedback(tmp_path):
    db, run, a, b = seed(tmp_path / "pending.sqlite")
    ask(db, run, a, ALIAS)
    ask(db, run, b, ALIAS)
    publish_alias(db, "release")
    assert first_ref(ask(db, run, a, ALIAS)) == "a1c"
    assert ask(db, run, "remember", "是不是应该调整药量")["intent"] == "请医护核对"
    evidence = ask(db, run, "remember", "再查病历")
    assert evidence["feedback"]
    publish_alias(db, "rollback")
    publish_alias(db, "release")
    with pytest.raises(WorkflowError, match="检索规则已变"):
        correct(db, run, a, evidence)
    assert first_ref(ask(db, run, a, TARGET)) == "z-note"


def test_revocation_between_read_and_confirmation_blocks_feedback(tmp_path):
    revoked = False

    def his(method, path, payload, headers):
        if path.startswith("/Appointment"):
            return 200, bundle()
        return (403, {}) if revoked else (200, charts("A"))

    class DelayedLedger(Ledger):
        simulate = False

        def clinical_read(self, run, version, case, kind):
            nonlocal revoked
            result = super().clinical_read(run, version, case, kind)
            if self.simulate:
                revoked = True
                assert super().clinical_read(run, version, case, kind)["state"] == "denied"
            return result

    with stub_api(his) as address:
        db = DelayedLedger(tmp_path / "live.sqlite", HospitalReader(address), clinical_cache_hours=1)
        run = db.start("合成随访", [("A", "病例甲")], connect=True)
        case = db.view(run)["cases"][0]["id"]
        answer = ask(db, run, case, TARGET)
        db.simulate = True
        with pytest.raises(WorkflowError, match="原文已变化或暂不可读"):
            correct(db, run, case, answer)
        assert db.case_preferences(run, 1, case, "a1c") == {}
        assert db.view(run)["revision"] == 1


def test_same_locator_and_version_with_changed_contents_is_not_promoted(tmp_path):
    db, run, a, _ = seed(tmp_path / "same-version.sqlite")
    correct(db, run, a, ask(db, run, a, TARGET))
    db.import_clinical(run, 4, a, "record", charts("A", preferred="修改过的复核稿"))
    result = ask(db, run, a, TARGET)
    assert first_ref(result) == "z-note"
    assert result["feedback"][0]["saved"] and not result["feedback"][0]["active"]
