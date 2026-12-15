"""A reviewed correction can guide the model but has no right to change the record."""

import json
import sys
from hashlib import sha256

import pytest
from starlette.testclient import TestClient
from test_patient_discharge import ORIGIN, send
from test_patient_question_history import answer, ask, publish
from test_preparation_semantics import query
from test_semantic_lessons import receipt, training
from test_timeline_workspace import Script

from continucare_v2 import __main__ as cli
from continucare_v2.answer_resolution import RELATION
from continucare_v2.lesson_review import (
    WITH_EXAMPLES,
    LessonReview,
    contract,
    load_review,
)
from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore
from continucare_v2.preparation_semantics import INTERPRET
from continucare_v2.semantic_lessons import learn


def artifact():
    validation = {
        "cases": 18, "hinted": 2, "gains": 1, "losses": 0, "unavailable": 0, "unstable": 0,
        "raw_false_support": 0, "new_raw_false_support": 0, "false_support": 0,
        "by_intent": {
            "verification": {"cases": 6, "hinted": 2, "gains": 1},
            "requirements": {"cases": 12, "hinted": 0, "gains": 0},
        },
    }
    samples = training()
    samples[0][0]["replies"][0][0]["concepts"].insert(1, "done")
    return {"contract": contract("synthetic"), "validation": validation, "lessons": learn(samples)}


def write_package(tmp_path, data):
    path = tmp_path / "candidate.json"
    raw = json.dumps(data).encode()
    path.write_bytes(raw)
    return str(path), sha256(raw).hexdigest()


@pytest.mark.parametrize("change", [
    lambda d: d.update(contract=contract("replaced")),
    lambda d: d.update(lessons=[]),
    lambda d: d.update(metadata="unreviewed"),
    lambda d: d["lessons"][0].update(question=[["unrestricted"]]),
    lambda d: d["validation"].update(gains=0),
    lambda d: d["validation"].update(losses=1),
    lambda d: d["validation"].update(false_support=1),
])
def test_matching_digest_alone_does_not_enable_bad_examples(tmp_path, change):
    data = artifact()
    change(data)
    with pytest.raises(ValueError, match="纠错包"):
        load_review(Script(), "synthetic", *write_package(tmp_path, data))


def test_approved_reader_cannot_rewrite_another_intent_or_a_tool_call(tmp_path):
    filename, approved = write_package(tmp_path, artifact())
    with pytest.raises(ValueError, match="纠错包"):
        load_review(Script(), "synthetic", filename, "0" * 64)
    stub = Script()
    reader = load_review(stub, "synthetic", filename, approved)
    stub.choices = [{"tool": "finish"}, {"decision": "uncertain"}]
    reader.complete_json("plan", {"available": ["finish"]}, timeout=1)
    assert stub.calls == [{"available": ["finish"]}]
    data = receipt("chart")
    result = reader.complete_json(RELATION, data, timeout=1)
    assert result == {"decision": "uncertain"}
    assert stub.calls[-1]["examples"][0]["decision"] == "unsupported" and "examples" not in data


def test_lesson_is_only_context_on_patient_route(tmp_path):
    store = PilotStore(tmp_path / "visit.sqlite")
    visit, invite, doctor, nurse, *_ = publish(store)
    assert visit and invite
    ask(store, store.login(invite, role="patient"), visit, "请确认资料。")
    answer(store, doctor, nurse, visit, "病历已收到。")
    observed = []

    class Model:
        def complete_json(self, prompt, observations, *, timeout) -> dict[str, object]:
            observed.append((prompt, observations))
            assert timeout > 0
            if prompt == INTERPRET:
                return {"intent": "verification"}
            return {"decision": "supported"}  # Must not upgrade a receipt to approval.

    model = Model()
    reader = load_review(model, "synthetic", *write_package(tmp_path, artifact()))
    planner = Script()
    planner.choices = ["previous", "agenda", "replies", "finish"]
    app = create_pilot_app(store.path, origin=ORIGIN, timeline_planner=planner,
                           timeline_interpreter=model, timeline_reviewer=reader)
    with TestClient(app, base_url=ORIGIN) as patient:
        send(patient, "/api/invite", {"code": invite}).raise_for_status()
        plan = query(patient, "/api/visits/" + visit, "我的病历审核了吗？").raise_for_status().json()["preparation"]
        step = next(item for item in plan["steps"] if item["tool"] == "replies")
        assert step["resolution"]["status"] != "supported" and "feedback" not in plan
        assert step["items"][0]["text"] == "病历已收到。"
    assert [p for p, _ in observed] == [INTERPRET, WITH_EXAMPLES]
    assert "examples" not in observed[0][1]
    hints = observed[1][1]["examples"]
    assert "insurance" not in str(hints) and "item1" in str(hints)
    assert "病历" not in str([v for _, v in observed]) and "examples" not in str(plan)


def test_cli_requires_opt_in_and_only_wraps_reviewer(tmp_path, monkeypatch):
    args = ["care", "--pilot", "--db", str(tmp_path / "care.sqlite"),
            "--pilot-semantic-lessons", *write_package(tmp_path, artifact())]
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2
    args.extend(["--pilot-timeline-planning", "--model-base-url", "http://127.0.0.1:8888/v1", "--model", "synthetic"])
    seen = {}
    monkeypatch.setattr(cli, "create_pilot_app", lambda *a, **kw: seen.update(kw))
    monkeypatch.setattr(cli.uvicorn, "run", lambda *a, **kw: None)
    cli.main()
    assert isinstance(seen["timeline_reviewer"], LessonReview)
    assert seen["timeline_reviewer"].reader is seen["timeline_interpreter"]
    assert seen["timeline_planner"] is not seen["timeline_reviewer"]
