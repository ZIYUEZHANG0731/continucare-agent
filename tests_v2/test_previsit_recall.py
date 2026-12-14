from uuid import uuid4

import pytest
from starlette.testclient import TestClient
from test_followup_cadence import cadence as cadence  # noqa: PLC0414
from test_ortho_previsit import command
from test_patient_discharge import ORIGIN, send

from continucare_v2.pilot import create_pilot_app


@pytest.mark.parametrize("remember", [True, False])
def test_ask_plan_rechecks_consent_for_explicit_prior_signed_recall(cadence, remember):
    _, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成接诊医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成护士", "nurse")
    physician, nurse = store.login(doctor_key), store.login(nurse_key)
    app = create_pilot_app(store.path, origin=ORIGIN)
    doctor, old_patient, patient = (TestClient(app, base_url=ORIGIN) for _ in range(3))
    send(doctor, "/api/login", {"code": doctor_key}).raise_for_status()
    carry = "下次带合成原始影像光盘。"
    historical = "上次医生让我复诊带什么？"
    current = "这次复诊要带什么？"
    instruction = "本次预约请带合成身份证。"
    unavailable = {"answer": "当前没有可核对的上次复诊确认事项。"}

    def visit(client, day):
        appointment = move(day, 8).date().isoformat()
        plan = {"kind": "check-appointment", "label": "合成患者", "appointment": appointment,
                "instruction": instruction, "contact": "合成科室", "provenance": "合成本次预约"}
        key = store.publish(physician, plan, uuid4().hex, nurse=nurse_id)["id"]
        code = store.release_invitation(nurse, key, 1, uuid4().hex)
        send(client, "/api/invite", {"code": code}).raise_for_status()
        return key, f"/api/visits/{key}", plan

    def start(path):
        previsit = path + "/previsit"
        assignment = doctor.get(path).json()["reply_draft_scope"]
        command(doctor, previsit, "start", doctor.get(previsit).json(), assignment=assignment,
                data={"confirmed": "1", "specialty": "orthopedics"}).raise_for_status()

    prior_key, prior, _ = visit(old_patient, 0)
    start(prior)
    old_round = prior + "/previsit"
    intake = {"reason": "合成患者原话", "changes": "如常", "daily": "如常", "remember": "1" if remember else ""}
    command(old_patient, old_round, "submit", old_patient.get(old_round).json(), data=intake).raise_for_status()
    decision = {"confirmed": "1", "source": "none", "carry": carry if remember else "", "note": "合成完整签署内容"}
    command(doctor, old_round, "sign", doctor.get(old_round).json(), data=decision,
            assignment=doctor.get(prior).json()["reply_draft_scope"]).raise_for_status()
    signed = old_patient.get(old_round).json()["signed"]
    current_key, path, plan = visit(patient, 1)
    start(path)
    old_state = old_patient.get(old_round).json()
    proof = send(old_patient, old_round + "/handoff-code", {
        "revision": "1", "round": old_state["round"], "version": str(old_state["version"]), "request_id": uuid4().hex,
    }).raise_for_status().json()["code"]
    route = path + "/previsit"

    def ask(question=historical, revision="1"):
        result = send(patient, path + "/ask-plan", {"question": question, "revision": revision})
        assert result.headers["Cache-Control"] == "no-store"
        return result.raise_for_status().json()

    def brief():
        result = send(patient, path + "/timeline/ask", {"goal": "visit", "revision": "2"})
        return {step["tool"]: step["items"] for step in result.raise_for_status().json()["steps"]}

    replay = {"question": historical, "request_id": uuid4().hex, "mode": "local"}

    def check_no_guide_history(revision):
        assert send(patient, path + "/guide", {**replay, "revision": revision}).status_code == 400
        assert patient.get(path + "/guide?revision=" + revision).raise_for_status().json()["entries"] == []

    assert ask() == unavailable
    assert ask(current)["answer"] == instruction
    basis = {"confirmed": "1", "revision": "1", "assignment": doctor.get(path).json()["reply_draft_scope"],
             "round": doctor.get(route).json()["round"]}
    proof_fields = {**basis, "request_id": uuid4().hex, "prior": prior_key, "proof": proof}
    linked = send(doctor, route + "/link", proof_fields).raise_for_status().json()
    previous = patient.get(route).json()["previous"]
    if remember:
        assert previous["text"] == carry
        answer = ask()
        assert answer["answer"] == carry
        reference = {key: signed[key] for key in ("appointment", "at", "author", "specialty", "specialty_label")}
        assert answer["previsit_memory"] == {**reference, "round": old_state["round"], "version": old_state["version"]}
        assert all(str(signed[k]) in answer["source"] for k in ("appointment", "author", "specialty_label"))
        assert ask("上次医生说我这次需要带哪些资料？")["answer"] == carry
        assert ask("上回大夫交代了什么？")["answer"] == carry
        replies = ask(historical + current)["replies"]
        assert [reply["answer"] for reply in replies] == [carry, instruction]
    else:
        assert previous is None and ask() == unavailable
    for unrelated in ("上次说了什么？", "我不是问上次医生交代了什么。", "这次是什么时候复诊？",
                      "上次医生说了什么？我现在喘不上气。"):
        assert carry not in str(ask(unrelated))
    check_no_guide_history("1")

    command(patient, route, "save", patient.get(route).json(), data={"reason": "本次填写的合成原因"}).raise_for_status()
    store.replace(physician, current_key, 1, False, {**plan, "instruction": "新版预约请带合成预约单。"})
    assert ask(current, revision="2")["answer"] == "新版预约请带合成预约单。"
    assert ask(revision="2")["answer"] == (carry if remember else unavailable["answer"])
    assert patient.get(route).json()["agent"]["next_action"] == "changes"
    summary = brief()
    assert [item["text"] for item in summary["previous"]] == ([carry] if remember else [])
    assert summary["agenda"][0]["text"] == patient.get(route).json()["agent"]["summary"]
    assert "合成完整签署内容" not in str(summary)
    assert carry not in patient.get(path + "/timeline?revision=2").text
    assert send(patient, path + "/ask-plan", {"question": historical, "revision": "1"}).status_code == 409
    assert send(old_patient, path + "/ask-plan", {"question": historical, "revision": "2"}).status_code == 404

    send(doctor, route + "/unlink", {**basis, "revision": "2", "assignment": doctor.get(path).json()["reply_draft_scope"],
                                    "request_id": uuid4().hex, "link": linked["link"]}).raise_for_status()
    assert ask(revision="2") == unavailable
    assert brief()["previous"] == []
    assert ask("上回大夫交代了什么？", revision="2") == unavailable
    assert patient.get(route).json()["previous"] is None
    check_no_guide_history("2")
