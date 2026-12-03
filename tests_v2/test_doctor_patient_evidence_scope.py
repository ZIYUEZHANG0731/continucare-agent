from uuid import uuid4

from test_clinical_rag import bundle, doc, followup
from test_followup_cadence import amend, amendment_action, report
from test_followup_cadence import cadence as cadence  # noqa: PLC0414
from test_followup_cadence import team_on_controlled_clock as team_on_controlled_clock  # noqa: PLC0414
from test_followup_team import nurse_checkin_action
from test_followup_team import team as team  # noqa: PLC0414
from test_patient_discharge import send
from test_pilot_evidence import evidence_hospital as evidence_hospital  # noqa: PLC0414
from test_pilot_evidence import sources

ORIGINAL = "这次我报的是糖化血红蛋白 6.4%。"
CORRECTED = "这次患者更正：糖化血红蛋白 6.7%。"
CHART = "出院病历记录糖化血红蛋白 9.1%。"
QUESTIONNAIRE = "院内问卷记录患者上次自述的糖化血红蛋白 8.2%。"


def test_doctor_separates_current_corrected_self_report_from_hospital_values(evidence_hospital):
    (patient, nurse, doctor, _, path, *_), values, calls, *_ = evidence_hospital
    values["record"] = (200, bundle(doc(CHART, subject="TEST-A", encounter="chart", version="17")))
    values["followup"] = (200, bundle(followup(QUESTIONNAIRE, subject="TEST-A", encounter="survey")))
    checkin = report(patient, path, "same", ORIGINAL).json()["id"]
    assert nurse_checkin_action(nurse, path, "refer", {"checkin": checkin}).is_success
    url = path + "/evidence"
    fields = {"revision": "1", "kind": "report", "item": checkin, "basis": "", "question": ""}
    original = send(doctor, url, fields).json()
    assert sources(original)["patient"]["citations"][0]["text"] == ORIGINAL
    assert original["continuation"]

    amended = amend(patient, path, checkin, "same", CORRECTED).json()["id"]
    assert amendment_action(nurse, path, checkin, amended, "refer").is_success
    current = {**fields, "basis": amended}
    calls.clear()
    assert send(doctor, url, {**fields, "verify": original["scope"]}).status_code == 409
    assert send(doctor, url, {**current, "verify": original["scope"]}).status_code == 409
    stale = send(doctor, url, {**current, "question": "只看这次患者更正", "continuation": original["continuation"]})
    assert stale.status_code == 409 and stale.json()["code"] == "evidence_context_changed"
    assert ORIGINAL not in stale.text and CORRECTED not in stale.text

    for question in ("只看这次患者新自述中糖化血红蛋白是多少？", "只看患者刚在这里提交的近况", "给我最新更正的原文"):
        answer = send(doctor, url, {**current, "question": question}).json()
        assert list(sources(answer)) == ["patient"]
        selected, = sources(answer)["patient"]["citations"]
        assert (selected["text"], selected["source_type"], selected["version"]) == (CORRECTED, "patient", amended)
    assert not calls

    comparison = send(doctor, url, {**current, "question": "对照这次患者更正和出院病历里的糖化血红蛋白。"}).json()
    lanes = sources(comparison)
    assert list(lanes) == ["patient", "record"] and calls == ["record"]
    patient_quote, = lanes["patient"]["citations"]
    chart_quote, = lanes["record"]["citations"]
    assert (patient_quote["text"], patient_quote["version"]) == (CORRECTED, amended)
    assert (chart_quote["text"], chart_quote["version"], chart_quote["source_type"]) == (CHART, "17", "record")
    calls.clear()
    comparison = send(doctor, url, {
        **current, "question": "对照这次患者更正和出院病历中的患者自述糖化血红蛋白。",
    }).json()
    assert list(sources(comparison)) == ["patient", "record"] and calls == ["record"]

    assert send(doctor, path + "/checkins/reply", {"checkin": checkin, "body": "合成旧回复。"}).status_code == 409
    assert amendment_action(doctor, path, checkin, amended, "reply", "我已核对更正，请带上纸面报告。").is_success


def test_explicit_hospital_questionnaire_stays_distinct_from_current_patient_report(evidence_hospital):
    (patient, nurse, doctor, _, path, *_), values, calls, *_ = evidence_hospital
    values["record"] = (200, bundle(doc(CHART, subject="TEST-A", encounter="chart")))
    values["followup"] = (200, bundle(followup(QUESTIONNAIRE, subject="TEST-A", encounter="survey")))
    checkin = report(patient, path, "same", ORIGINAL).json()["id"]
    assert nurse_checkin_action(nurse, path, "refer", {"checkin": checkin}).is_success
    url = path + "/evidence"
    fields = {"revision": "1", "kind": "report", "item": checkin, "basis": ""}

    for wording in ("院内问卷的糖化血红蛋白是多少？", "院内问卷里的这次患者自述是关于糖化血红蛋白吗？"):
        answer = send(doctor, url, {**fields, "question": wording}).json()
        patient_quote, = sources(answer)["patient"]["citations"]
        questionnaire_quote, = sources(answer)["followup"]["citations"]
        assert (patient_quote["text"], patient_quote["source_type"]) == (ORIGINAL, "patient")
        assert (questionnaire_quote["text"], questionnaire_quote["source_type"], questionnaire_quote["version"]) == (
            QUESTIONNAIRE, "followup", "2")
        assert "患者自述" in questionnaire_quote["label"]
    assert calls == ["followup", "followup"]

    chart_only = send(doctor, url, {**fields, "question": "核对出院病历里记录的本次患者自述糖化血红蛋白。"}).json()
    assert sources(chart_only)["record"]["citations"][0]["text"] == CHART and calls[-1:] == ["record"]
    assert "followup" not in sources(chart_only)

    both = send(doctor, url, {**fields, "question": "核对出院病历和院内问卷里的糖化血红蛋白。"}).json()
    assert {"record", "followup"} <= sources(both).keys()
    assert sorted(calls[-2:]) == ["followup", "record"]
    calls.clear()
    mixed = send(doctor, url, {**fields, "question": "出院病历的糖化血红蛋白是患者这次新自述吗？"}).json()
    assert list(sources(mixed)) == ["patient"] and "写明要核对的指标和来源" in mixed["next_step"]
    decision = send(doctor, url, {**fields, "question": "根据这次患者自述和院内问卷，该不该停药？"}).json()
    assert list(sources(decision)) == ["patient"] and "由负责医护核对" in decision["next_step"]
    assert not calls


def test_excluding_current_patient_source_only_reads_one_explicit_alternative(evidence_hospital):
    (patient, nurse, doctor, _, path, *_), values, calls, *_ = evidence_hospital
    values["record"] = (200, bundle(doc(CHART, subject="TEST-A", version="17")))
    values["followup"] = (200, bundle(followup(QUESTIONNAIRE, subject="TEST-A")))
    checkin = report(patient, path, "same", ORIGINAL).json()["id"]
    assert nurse_checkin_action(nurse, path, "refer", {"checkin": checkin}).is_success
    url = path + "/evidence"
    fields = {"revision": "1", "kind": "report", "item": checkin, "basis": ""}

    for wording, kind, text in (
        ("不用看这次患者自述，只查出院病历里的糖化血红蛋白", "record", CHART),
        ("不要看本次患者自述，只查出院病历里的糖化血红蛋白原文和出处。", "record", CHART),
        ("只核对院内问卷里的糖化血红蛋白，别引用本次患者自述。", "followup", QUESTIONNAIRE),
    ):
        calls.clear()
        result = send(doctor, url, {**fields, "question": wording})
        assert result.is_success, result.text
        assert list(sources(result.json())) == [kind] and calls == [kind]
        [citation] = sources(result.json())[kind]["citations"]
        assert citation["text"] == text and ORIGINAL not in result.text

    calls.clear()
    for wording in (
        "不用看这次患者自述，只查出院病历。",
        "不用看这次患者自述，核对出院病历和院内问卷里的糖化血红蛋白。",
        "不用看这次患者自述，只查出院病历里的糖化血红蛋白和肌酸激酶。",
        "不用看这次患者自述，不看病历里的糖化血红蛋白。",
        "不用看这次患者自述。",
        "不用看这次患者自述，该不该停药？",
    ):
        result = send(doctor, url, {**fields, "question": wording})
        assert result.is_success, result.text
        assert result.json()["sources"] == [] and result.json()["next_step"]
        assert ORIGINAL not in result.text and not calls


def test_current_patient_source_does_not_include_prior_signed_reply_context(evidence_hospital):
    (patient, nurse, doctor, _, path, *_), _, calls, *_ = evidence_hospital
    checkin = report(patient, path, "same", ORIGINAL).json()["id"]
    assert nurse_checkin_action(nurse, path, "refer", {"checkin": checkin}).is_success
    signed = "合成医生回复，请补充纸面报告。"
    assert send(doctor, path + "/checkins/reply", {"checkin": checkin, "body": signed}).is_success
    submitted = send(patient, path + "/checkins", {
        "revision": "1", "trend": "unsure", "body": CORRECTED, "request_id": uuid4().hex,
        "separate": "1", "reply_checkin": checkin, "reply_amendment": "",
    })
    assert submitted.is_success, submitted.text
    supplement = submitted.json()["id"]
    assert nurse_checkin_action(nurse, path, "refer", {"checkin": supplement}).is_success
    url = path + "/evidence"
    fields = {"revision": "1", "kind": "report", "item": supplement, "basis": "", "question": ""}
    context = send(doctor, url, fields).json()
    assert [item["text"] for item in sources(context)["patient"]["citations"]] == [CORRECTED, ORIGINAL, signed]
    calls.clear()
    current = send(doctor, url, {**fields, "question": "只看这次患者自述的原文。"}).json()
    assert [item["text"] for item in sources(current)["patient"]["citations"]] == [CORRECTED]
    assert not calls


def test_source_only_readback_uses_unique_bound_indicator_and_refreshes_questionnaire(evidence_hospital):
    (patient, nurse, doctor, _, path, *_), values, calls, *_ = evidence_hospital
    values["record"] = (200, bundle(doc("合成出院病历：空腹血糖 6.27 mmol/L。", subject="TEST-A")))
    original = "合成随访问卷：家庭血压 127.0/81.0 mmHg（旧版）。"
    revised = "合成随访问卷：家庭血压 128.5/82.5 mmHg。"
    values["followup"] = (200, bundle(followup(original, subject="TEST-A", identifier="pressure-a")))
    checkin = report(patient, path, "same", "本次合成患者自述另有纸面记录。").json()["id"]
    assert nurse_checkin_action(nurse, path, "refer", {"checkin": checkin}).is_success
    url = path + "/evidence"
    fields = {"revision": "1", "kind": "report", "item": checkin, "basis": ""}
    prior = send(doctor, url, {
        **fields, "question": "核对出院病历里的空腹血糖还有随访问卷里的家庭血压。",
    }).json()
    assert [item["topic"] for item in prior["topic_groups"]] == ["glucose-log", "home-bp"]
    assert sorted(calls) == ["followup", "record"]
    updated = followup(revised, subject="TEST-A", identifier="pressure-a")
    updated["resource"]["meta"]["versionId"] = "6"
    values["followup"] = (200, bundle(updated))
    for wording in ("这次只看院内随访问卷，抄一下实际写的读数和出处。", "本次只看院内随访问卷，列出原始数值及来源。"):
        calls.clear()
        answer = send(doctor, url, {**fields, "question": wording, "continuation": prior["continuation"]}).json()
        [item] = answer["topic_groups"]
        assert item["topic"] == "home-bp" and list(sources(item)) == ["followup"] and calls == ["followup"]
        [citation] = sources(item)["followup"]["citations"]
        assert citation["text"] == revised and original not in str(answer)
        assert citation["reference"] == "v1:QuestionnaireResponse/pressure-a.item[0].answer[0].valueString@6"

    calls.clear()
    unknown = send(doctor, url, {**fields, "continuation": answer["continuation"],
                                "question": "再查院内随访问卷里的呼吸频率，把原始数值和出处给我看。"}).json()
    assert not calls and not unknown["topic_groups"] and "写明" in unknown["next_step"]


def test_named_questionnaire_readback_after_clarification_respects_bound_indicator(evidence_hospital):
    (patient, nurse, doctor, _, path, *_), values, calls, *_ = evidence_hospital
    values["record"] = (200, bundle(doc(CHART, subject="TEST-A")))
    pef = "院内随访问卷，呼气峰流速实际读数为 310.5 L/min。"
    values["followup"] = (200, bundle(
        followup(pef, subject="TEST-A", identifier="pef-a"),
        followup("院内随访问卷，FEV1 实际读数为 2.1 L。", subject="TEST-A", identifier="wrong-indicator"),
    ))
    checkin = report(patient, path, "same", "合成患者带了纸面记录。").json()["id"]
    assert nurse_checkin_action(nurse, path, "refer", {"checkin": checkin}).is_success
    url = path + "/evidence"
    fields = {"revision": "1", "kind": "report", "item": checkin, "basis": ""}
    original = send(doctor, url, {
        **fields, "question": "核对出院病历里的糖化血红蛋白还有随访问卷里的呼气峰流速。",
    }).json()
    assert sorted(calls) == ["followup", "record"]
    calls.clear()
    unclear = send(doctor, url, {**fields, "continuation": original["continuation"],
                                "question": "就那一条，把原始数值和出处发给我。"}).json()
    assert not calls and "写明指标" in unclear["next_step"] and unclear["continuation"]

    for wording in ("只回查问卷里的呼气峰流速，把原始数值和出处发给我看。", "请回查问卷里的 PEF，把实际记录和来源给我看。"):
        calls.clear()
        answer = send(doctor, url, {**fields, "question": wording, "continuation": unclear["continuation"]}).json()
        [item] = answer["topic_groups"]
        assert item["topic"] == "home-peak-flow-recording" and list(sources(item)) == ["followup"] and calls == ["followup"]
        [citation] = sources(item)["followup"]["citations"]
        assert citation["text"] == pef and "wrong-indicator" not in str(answer)
        assert citation["reference"] == "v1:QuestionnaireResponse/pef-a.item[0].answer[0].valueString@2"

    calls.clear()
    for wording in ("只回查问卷里的糖化血红蛋白，把原始数值和出处发给我看。",
                    "只看满意度问卷里的呼气峰流速，列出原始读数和出处。"):
        answer = send(doctor, url, {**fields, "question": wording, "continuation": unclear["continuation"]}).json()
        assert not calls and pef not in str(answer)
    without_context = send(doctor, url, {**fields, "question": "回查问卷里的呼气峰流速，把原始读数给我看。"}).json()
    assert not calls and pef not in str(without_context)
