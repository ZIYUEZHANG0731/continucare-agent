"""Exercise discovery, approval and suspension through the authenticated patient and terminal APIs."""

from contextlib import ExitStack

from starlette.testclient import TestClient
from test_answer_resolution import feedback
from test_patient_discharge import ORIGIN, send
from test_patient_question_history import answer, ask, publish
from test_reply_recovery import RECENT, earlier, review
from test_timeline_learning import approve, rule
from test_timeline_workspace import Script

from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore


def test_confirmed_supplements_enable_automatic_review_until_a_patient_rejects_it(tmp_path):
    store = PilotStore(tmp_path / "earlier.sqlite")
    _, key = store.issue_staff("合成审核人", "terminal")
    planner, reader = Script(), Script()
    app = create_pilot_app(store.path, origin=ORIGIN, timeline_planner=planner,
                           timeline_interpreter=reader, timeline_reviewer=reader)
    with ExitStack() as stack:
        terminal = stack.enter_context(TestClient(app, base_url=ORIGIN))
        send(terminal, "/api/login", {"code": key}).raise_for_status()

        def patient(item, *, original=""):
            visit, invite, doctor, nurse, *_ = publish(store)
            assert visit and invite
            token = store.login(invite, role="patient")
            for text in (original or f"复诊请带上{item}。", *RECENT):
                ask(store, token, visit, "复诊要带哪些资料？")
                answer(store, doctor, nurse, visit, text)
            session = stack.enter_context(TestClient(app, base_url=ORIGIN))
            send(session, "/api/invite", {"code": invite}).raise_for_status()
            return session, "/api/visits/" + visit

        def first(case: tuple[TestClient, str], question: str, *, automatic=False):
            planner.choices = ["previous", "agenda", "replies", "finish"]
            reader.choices = [{"intent": "requirements"}, {"decision": "unsupported"}, {"action": "earlier"}]
            if automatic:
                reader.choices.append({"decision": "supported"})
            plan = review(*case, question)
            assert plan["mode"] == "model" and not reader.choices
            return plan

        for number, item in enumerate(("身份证", "转诊单", "出院小结"), 1):
            case = patient(item)
            question = f"我这次复诊还要带{item}吗？"
            ticket = earlier(first(case, question))
            assert ticket
            reader.choices = [{"decision": "unsupported"}, {"decision": "supported"}]
            selected = review(*case, question, ticket)
            pending = rule(terminal, "visit", "earlier")
            assert (pending["failed"], pending["positive"], pending["pending"]) == ("replies_gap", number - 1, 1)
            assert approve(terminal, pending).status_code == 409
            feedback(case, selected["feedback"], "yes", question).raise_for_status()

        verified = rule(terminal, "visit", "earlier")
        assert verified["discovered"] and verified["can_approve"] and verified["positive"] == 3
        question = "随访卡要不要带去复诊？"
        assert earlier(first(patient("随访卡"), question))
        approve(terminal, verified).raise_for_status()
        verified_active = rule(terminal, "visit", "earlier")
        # Approval must not override the current model's decision to clarify.
        planner.choices = ["previous", "agenda", "replies", "finish"]
        reader.choices = [{"intent": "requirements"}, {"decision": "unsupported"}, {"action": "task"}]
        clarify = review(*patient("出生证"), "我这次复诊还需要带出生证吗？")
        assert clarify.get("clarify") == "task" and "feedback" not in clarify
        assert not any(s["tool"] == "earlier" for s in clarify["steps"])
        assert rule(terminal, "visit", "earlier") == verified_active
        # No positive credit or source penalty when the document is present
        # but the reader or local resolver cannot establish the answer.
        for original, decision in [
            ("随访卡已登记。", {"decision": "unsupported"}),
            ("随访卡是否需要携带还要核实。", {"decision": "uncertain"}),
            ("请带随访卡。", "offline"),
            # Two mentions in the same family may have lost a qualifier.
            # Do not accept them as equivalent or penalize the lookup.
            ("请携带蓝色随访卡。", {"decision": "unsupported"}),
        ]:
            planner.choices = ["previous", "agenda", "replies", "finish"]
            reader.choices = [{"intent": "requirements"}, {"decision": "unsupported"},
                              {"action": "earlier"}, decision]
            missed = review(*patient("随访卡", original=original), question)
            assert any(s["tool"] == "earlier" for s in missed["steps"]) and "feedback" not in missed
            assert rule(terminal, "visit", "earlier")["state"] == "active"
        assert rule(terminal, "visit", "earlier") == {
            **verified_active, "causes": {"reading": 1, "uncertain": 2, "unavailable": 1, "source": 0},
        }
        fresh = patient("随访卡")
        automatic = first(fresh, question, automatic=True)
        extra, = (s for s in automatic["steps"] if s["tool"] == "earlier")
        assert extra["resolution"]["status"] == "supported" and not earlier(automatic)
        assert [item["text"] for item in extra["items"]] == ["复诊请带上随访卡。"]
        feedback(fresh, automatic["feedback"], "no", question).raise_for_status()
        paused = rule(terminal, "visit", "earlier")
        assert (paused["state"], paused["last_decision"], paused["unhelpful"]) == ("paused", "counterexample", 1)
        final = first(patient("检查报告"), "复诊时需要携带检查报告吗？")
        assert earlier(final) and "feedback" not in final and all(s["tool"] != "earlier" for s in final["steps"])
