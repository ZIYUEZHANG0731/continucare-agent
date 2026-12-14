import json
import re
from base64 import urlsafe_b64decode
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from urllib.parse import parse_qs, urlsplit

import pytest
from starlette.testclient import TestClient
from test_clinical_rag import FOLLOWUP_QUOTE, HOSPITAL_QUOTE, bundle, doc, followup
from test_clinical_rag import expire_pressure_reference as expire_pressure_reference  # noqa: PLC0414
from test_followup_cadence import amend, report, status
from test_followup_cadence import cadence as cadence  # noqa: PLC0414 — shared clock fixture
from test_followup_cadence import team_on_controlled_clock as team_on_controlled_clock  # noqa: PLC0414
from test_followup_team import nurse_checkin_action, reassign
from test_followup_team import team as team  # noqa: PLC0414 — shared case fixture
from test_patient_discharge import ORIGIN, send

from continucare_v2 import clinical_rag, pilot_evidence
from continucare_v2.knowledge import RELEASE
from continucare_v2.pilot import create_pilot_app

LOCAL_QUOTE = "出院后我找到了糖化血红蛋白的纸面报告，想知道怎么向医生描述。"
CORRECTION = "更正为出院后第一次看到糖化血红蛋白的报告。"


@pytest.fixture
def evidence_hospital(team_on_controlled_clock, cadence):
    *_, source = team_on_controlled_clock
    _, move, _ = cadence
    move(0, 8)
    values = {"record": (200, bundle(doc(subject="TEST-A", encounter="discharge"))),
              "followup": (200, bundle(followup(subject="TEST-A", encounter="other-visit")))}
    calls = []
    waiting, release = Event(), Event()
    state = {"hold": False}

    def endpoint(method, path, payload, _headers):
        parsed = urlsplit(path)
        assert method == "GET" and payload is None
        query = parse_qs(parsed.query)
        assert query["patient"] == ["Patient/TEST-A"]
        kind = "record" if parsed.path.endswith("/DocumentReference") else "followup"
        if kind == "record":
            assert query["type"] == ["http://loinc.org|18842-5"]
        else:
            assert parsed.path.endswith("/QuestionnaireResponse")
            assert query["questionnaire"] == ["urn:continucare:followup"]
        calls.append(kind)
        if state["hold"] and kind == "record":
            waiting.set()
            assert release.wait(4), "HIS gate must be released"
        return values[kind]

    source["clinical"] = endpoint
    return team_on_controlled_clock, values, calls, state, waiting, release


@pytest.fixture
def evidence_case(evidence_hospital):
    team, values, calls, state, waiting, release = evidence_hospital
    patient, nurse, _, _, path, *_ = team
    checkin = report(patient, path, "same", LOCAL_QUOTE).json()["id"]
    assert nurse_checkin_action(nurse, path, "refer", {"checkin": checkin}).is_success
    fields = {"revision": "1", "kind": "report", "item": checkin, "basis": "", "question": ""}
    return team, fields, values, calls, state, waiting, release


def sources(payload):
    return {item["kind"]: item for item in payload["sources"]}


def test_doctor_evidence_uses_current_report_patient_his_and_public_sources(evidence_case):
    (patient, nurse, doctor, terminal, path, _, provision, _), fields, _values, calls, *_ = evidence_case
    url = path + "/evidence"
    for session in (patient, nurse, terminal):
        assert send(session, url, fields).status_code == 403
    _, stranger = provision("doctor", "另一合成医生")
    with stranger:
        assert send(stranger, url, fields).status_code == 404
    assert send(doctor, url, {**fields, "subject": "TEST-B"}).status_code == 400
    assert calls == []

    result = send(doctor, url, fields)
    assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
    first = result.json()
    lane = sources(first)
    assert list(lane) == ["patient", "record", "followup", "knowledge"]
    assert lane["patient"]["citations"][0]["text"] == LOCAL_QUOTE
    chart, questionnaire = lane["record"]["citations"][0], lane["followup"]["citations"][0]
    assert chart["reference"] == "v1:DocumentReference/chart-a.description@5"
    assert chart["text"] == HOSPITAL_QUOTE and questionnaire["text"] == FOLLOWUP_QUOTE
    assert (chart["encounter"], questionnaire["encounter"]) == ("Encounter/discharge", "Encounter/other-visit")
    assert "及其与本次随访的关联" in first["next_step"]
    reference = lane["knowledge"]["citations"][0]
    assert reference["url"].startswith("https://") and reference["section"] and reference["version"]
    assert "trace" not in first and len(calls) == 2
    assert send(doctor, url, {**fields, "verify": first["scope"]}).json() == {"current": True}
    assert len(calls) == 2

    definition = send(doctor, url, {**fields, "question": "这个指标代表什么？", "continuation": first["continuation"]})
    assert list(sources(definition.json())) == ["knowledge"]
    assert sources(definition.json())["knowledge"]["citations"] == [reference]
    assert len(calls) == 2

    other = report(patient, path, "same", "另一条报告。").json()["id"]
    assert nurse_checkin_action(nurse, path, "refer", {"checkin": other}).is_success
    carried = {**fields, "question": "这两份再查一次，出处是什么？", "continuation": definition.json()["continuation"]}
    assert send(doctor, url, {**carried, "item": other}).status_code == 409
    assert len(calls) == 2
    refreshed = send(doctor, url, carried).json()
    followup_now = sources(refreshed)["followup"]["citations"][0]
    assert (followup_now["reference"], followup_now["text"]) == (questionnaire["reference"], questionnaire["text"])
    assert len(calls) == 4
    assert not patient.get(path + "/checkins").json()["entries"][0]["reply"]


def test_doctor_multi_topic_evidence_preserves_sources_and_discards_failed_read(evidence_case):
    (patient, _, doctor, _, path, *_), fields, values, calls, *_ = evidence_case
    url = path + "/evidence"
    chart_pressure = "合成病历家庭血压：实际晨测原文。"
    chart_decoy = "合成病历糖化血红蛋白：不应当从此入口为第二项引用。"
    followup_glucose = "合成随访糖化血红蛋白：已向护士转述的原文。"
    followup_decoy = "合成随访家庭血压：不应当从此入口为第一项引用。"
    values["record"] = (200, bundle(
        doc(chart_pressure, subject="TEST-A", identifier="pressure-chart"),
        doc(chart_decoy, subject="TEST-A", identifier="glucose-chart"),
    ))
    values["followup"] = (200, bundle(
        followup(followup_glucose, subject="TEST-A", identifier="glucose-questionnaire"),
        followup(followup_decoy, subject="TEST-A", identifier="pressure-questionnaire"),
    ))
    question = "请核对病历里关于家庭血压的结果和随访里关于糖化血红蛋白的记录，另外看医学知识。"
    first = send(doctor, url, {**fields, "question": question})
    assert first.is_success, first.text
    payload = first.json()
    assert [group["topic"] for group in payload["topic_groups"]] == ["home-bp", "a1c"]
    assert list(sources(payload)) == ["patient"]
    pressure, glucose = map(sources, payload["topic_groups"])
    assert list(pressure) == ["record", "knowledge"] and list(glucose) == ["followup", "knowledge"]
    assert pressure["record"]["citations"][0]["text"] == chart_pressure
    assert glucose["followup"]["citations"][0]["text"] == followup_glucose
    assert "knowledge:" in pressure["knowledge"]["citations"][0]["reference"]
    assert all(quote not in first.text for quote in (chart_decoy, followup_decoy))
    assert sorted(calls) == ["followup", "record"]
    separated = send(doctor, url, {
        **fields, "question": "病历里关于家庭血压的结果？随访里关于糖化血红蛋白的记录？",
    })
    assert separated.is_success
    lanes = [list(sources(group)) for group in separated.json()["topic_groups"]]
    assert lanes == [["record"], ["followup"]] and sorted(calls[-2:]) == ["followup", "record"]
    assert all(quote not in separated.text for quote in (chart_decoy, followup_decoy))

    first_only = send(doctor, url, {**fields, "question": "前者出处？", "continuation": payload["continuation"]}).json()
    assert [group["topic"] for group in first_only["topic_groups"]] == ["home-bp"]
    assert list(sources(first_only["topic_groups"][0])) == ["record", "knowledge"]
    assert calls[-1:] == ["record"]
    second_only = send(doctor, url, {**fields, "question": "后者呢？", "continuation": payload["continuation"]}).json()
    assert [group["topic"] for group in second_only["topic_groups"]] == ["a1c"]
    assert list(sources(second_only["topic_groups"][0])) == ["followup", "knowledge"]
    assert calls[-1:] == ["followup"]
    count = len(calls)
    vague = send(doctor, url, {**fields, "question": "这个指标的原文呢？", "continuation": payload["continuation"]}).json()
    assert [choice["topic"] for choice in vague["topic_choices"]] == ["home-bp", "a1c"]
    assert vague["topic_groups"] == [] and len(calls) == count
    multiple = send(doctor, url, {
        **fields, "question": "前者的病历和后者的随访", "continuation": payload["continuation"],
    }).json()
    assert multiple["topic_groups"] == [] and len(calls) == count
    definition = send(doctor, url, {
        **fields, "question": "这个指标代表什么？", "continuation": payload["continuation"],
    }).json()
    assert definition["topic_groups"] == [] and len(calls) == count
    after_clarifying = send(doctor, url, {
        **fields, "question": "后者的原文", "continuation": definition["continuation"],
    }).json()
    assert list(sources(after_clarifying["topic_groups"][0])) == ["followup", "knowledge"]
    assert calls[-1] == "followup"
    count += 1
    assert len(calls) == count
    singular = send(doctor, url, {
        **fields, "question": "这两项重查", "continuation": second_only["continuation"],
    }).json()
    assert singular["topic_groups"] == [] and len(calls) == count
    specific = send(doctor, url, {
        **fields, "question": "病历里关于家庭血压的记录以及随访里关于肌酐的记录。",
    }).json()
    pressure, creatinine = map(sources, specific["topic_groups"])
    assert pressure["record"]["citations"][0]["text"] == chart_pressure
    assert creatinine["followup"] == {"kind": "followup", "state": "empty", "citations": []}
    assert len(calls) == count + 2

    values["record"] = (503, {})
    recovered = send(doctor, url, {**fields, "question": question}).json()
    pressure, glucose = map(sources, recovered["topic_groups"])
    assert pressure["record"] == {"kind": "record", "state": "offline", "citations": []}
    assert glucose["followup"]["citations"][0]["text"] == followup_glucose
    assert "院内出院病历暂未核实" in recovered["next_step"] and "核对" in recovered["next_step"]
    assert "原件" in recovered["next_step"] and "院内随访问卷" not in recovered["next_step"]
    assert chart_pressure not in str(recovered)
    assert sorted(calls[-2:]) == ["followup", "record"]
    assert patient.get(path + "/checkins").json()["entries"][0]["reply"] is None


def test_doctor_single_topic_reads_only_matching_chart_when_reference_expires(
    evidence_case, expire_pressure_reference, monkeypatch,
):
    (_, _, doctor, _, path, *_), fields, values, calls, *_ = evidence_case
    chart = "合成病历家庭血压记录已核对。"
    values["record"] = (200, bundle(
        doc(chart, subject="TEST-A"), doc(HOSPITAL_QUOTE, subject="TEST-A", identifier="unrelated-chart"),
    ))
    url = path + "/evidence"
    result = send(doctor, url, {**fields, "question": "查一下病历里记录的家庭血压"})
    assert result.is_success, result.text
    payload = result.json()
    lanes = sources(payload)
    assert [citation["text"] for citation in lanes["record"]["citations"]] == [chart]
    assert lanes["knowledge"] == {"kind": "knowledge", "state": "empty", "citations": []}
    assert calls == ["record"]

    reread = send(doctor, url, {
        **fields, "question": "再查一次原文", "continuation": payload["continuation"],
    })
    assert reread.is_success, reread.text
    assert sources(reread.json())["record"] == lanes["record"] and calls == ["record", "record"]
    definition = send(doctor, url, {**fields, "question": "家庭血压代表什么？"})
    assert definition.is_success, definition.text
    assert all(not lane["citations"] for lane in definition.json()["sources"])

    chart_only = send(doctor, url, {**fields, "question": "别查本次患者近况，只查病历里记录的家庭血压。"})
    assert chart_only.is_success, chart_only.text
    assert sources(chart_only.json()) == {"record": lanes["record"]}
    assert calls == ["record", "record", "record"]

    release = clinical_rag.CLINICAL_RELEASE
    monkeypatch.setattr(clinical_rag, "CLINICAL_RELEASE", replace(
        release, cards=tuple(card for card in release.cards if card.id != expire_pressure_reference.id),
    ))
    removed = send(doctor, url, {
        **fields, "question": "再查一次原文", "continuation": payload["continuation"],
    })
    assert removed.is_success, removed.text
    assert removed.json()["sources"] == [] and calls == ["record", "record", "record"]


@pytest.mark.parametrize("public", [False, True])
def test_doctor_grouped_citations_keep_independent_hospital_source_when_reference_expires(
    evidence_case, expire_pressure_reference, public,
):
    (_, _, doctor, _, path, *_), fields, values, calls, *_ = evidence_case
    chart = "合成病历家庭血压记录已核对。"
    survey = "合成随访问卷记录了患者的自测血糖。"
    values["record"] = (200, bundle(doc(chart, subject="TEST-A"),
                                   doc(survey, subject="TEST-A", identifier="wrong-source-sugar")))
    values["followup"] = (200, bundle(followup(survey, subject="TEST-A"),
                                     followup(chart, subject="TEST-A", identifier="wrong-source-pressure")))
    question = "查病历里的血压，随访问卷里的血糖"
    if public:
        question += "，另外看医学知识。"
    response = send(doctor, path + "/evidence", {**fields, "question": question})
    assert response.is_success, response.text
    pressure, glucose = response.json()["topic_groups"]
    assert (pressure["topic"], glucose["topic"]) == ("home-bp", "glucose-log")
    chart_lanes, survey_lanes = sources(pressure), sources(glucose)
    assert list(chart_lanes) == (["record", "knowledge"] if public else ["record"])
    assert list(survey_lanes) == (["followup", "knowledge"] if public else ["followup"])
    assert [citation["text"] for citation in chart_lanes["record"]["citations"]] == [chart]
    assert [citation["text"] for citation in survey_lanes["followup"]["citations"]] == [survey]
    if public:
        assert chart_lanes["knowledge"] == {"kind": "knowledge", "state": "empty", "citations": []}
        [public_citation] = survey_lanes["knowledge"]["citations"]
        assert ":glucose-log:" in public_citation["reference"]
    assert expire_pressure_reference.summary not in response.text
    assert sorted(calls) == ["followup", "record"]


@pytest.mark.parametrize("connector, qualifier", [("和", ""), ("与", "读数"), ("和", "的原值")])
def test_doctor_can_bind_bare_indicators_to_their_separate_sources_without_a_comma(evidence_case, connector, qualifier):
    (_, _, doctor, _, path, *_), fields, values, calls, *_ = evidence_case
    chart = "合成病历里，家庭血压已登记。"
    survey = "合成随访问卷里，糖化血红蛋白 7.0%。"
    values["record"] = (200, bundle(doc(chart, subject="TEST-A"),
                                   doc(survey, subject="TEST-A", identifier="wrong-source-a1c")))
    values["followup"] = (200, bundle(followup(survey, subject="TEST-A"),
                                     followup(chart, subject="TEST-A", identifier="wrong-source-pressure")))
    question = "查病历里的血压" + connector + "随访问卷里的糖化血红蛋白" + qualifier
    request = {**fields, "question": question}
    for _ in range(2):
        calls.clear()
        response = send(doctor, path + "/evidence", request)
        assert response.is_success, response.text
        payload = response.json()
        pressure, a1c = payload["topic_groups"]
        assert (pressure["topic"], a1c["topic"]) == ("home-bp", "a1c")
        chart_lanes, survey_lanes = sources(pressure), sources(a1c)
        assert list(chart_lanes) == ["record"] and list(survey_lanes) == ["followup"]
        assert [citation["text"] for citation in chart_lanes["record"]["citations"]] == [chart]
        assert [citation["text"] for citation in survey_lanes["followup"]["citations"]] == [survey]
        assert sorted(calls) == ["followup", "record"]
        request["continuation"] = payload["continuation"]


def test_doctor_shared_sources_keep_the_indicator_after_both_source_names(evidence_case):
    (_, _, doctor, _, path, *_), fields, values, calls, *_ = evidence_case
    chart = "合成病历家庭血压记录已核对。"
    survey = "合成随访问卷家庭血压记录已核对。"
    values["record"] = (200, bundle(doc(chart, subject="TEST-A")))
    values["followup"] = (200, bundle(followup(survey, subject="TEST-A")))
    response = send(doctor, path + "/evidence", {
        **fields, "question": "看病历和随访问卷里的血压，另外看家庭血糖的医学依据。",
    })
    assert response.is_success, response.text
    pressure, glucose = response.json()["topic_groups"]
    assert (pressure["topic"], glucose["topic"]) == ("home-bp", "glucose-log")
    pressure_lanes = sources(pressure)
    assert list(pressure_lanes) == ["record", "followup"] and list(sources(glucose)) == ["knowledge"]
    assert [c["text"] for c in pressure_lanes["record"]["citations"]] == [chart]
    assert [c["text"] for c in pressure_lanes["followup"]["citations"]] == [survey]
    assert sorted(calls) == ["followup", "record"]


def test_doctor_does_not_read_unfiltered_hospital_data_for_a_removed_topic(evidence_case, monkeypatch):
    (_, _, doctor, _, path, *_), fields, values, calls, *_ = evidence_case
    url = path + "/evidence"
    chart = "合成病历家庭血压记录已核对。"
    values["record"] = (200, bundle(doc(chart, subject="TEST-A")))
    initial = send(doctor, url, {**fields, "question": "查病历里的血压，随访问卷里的血糖"})
    assert initial.is_success
    chart_group, _ = initial.json()["topic_groups"]
    assert [c["text"] for c in sources(chart_group)["record"]["citations"]] == [chart]
    calls.clear()
    release = clinical_rag.CLINICAL_RELEASE
    monkeypatch.setattr(clinical_rag, "CLINICAL_RELEASE", replace(
        release, cards=tuple(card for card in release.cards if card.id != "home-bp"),
    ))
    response = send(doctor, url, {
        **fields, "question": "前者的原文", "continuation": initial.json()["continuation"],
    })
    assert response.is_success, response.text
    [group] = response.json()["topic_groups"]
    assert group["topic"] == "home-bp" and group["sources"] == []
    assert calls == [] and chart not in response.text


@pytest.mark.parametrize(("question", "card_id"), [
    ("COPD的随访，医学出处是什么？", "copd-followup"),
    ("慢性肾脏病的医学依据里，要记录什么？", "ckd-followup"),
])
def test_doctor_can_read_new_mainland_reference_without_hospital_call(evidence_case, question, card_id):
    (_, _, doctor, _, path, *_), fields, _, calls, *_ = evidence_case
    result = send(doctor, path + "/evidence", {**fields, "question": question})
    assert result.is_success
    lanes = sources(result.json())
    assert list(lanes) == ["knowledge"] and not calls
    citation = lanes["knowledge"]["citations"][0]
    assert citation["reference"].startswith("knowledge:2026.11.2:" + card_id + ":")
    assert citation["url"].startswith("https://www.nhc.gov.cn/") and citation["section"]



@pytest.mark.parametrize(("question", "card_id"), [
    ("心力衰竭的体重记录医学依据是什么？", "heart-failure-weight"),
    ("脑卒中出院后康复的医学依据是什么？", "stroke-rehab-log"),
    ("呼气峰流速记录的医学依据是什么？", "home-peak-flow-recording"),
    ("家用指夹血氧记录的医学依据是什么？", "home-oxygen-recording"),
])
def test_doctor_reads_the_same_versioned_recovery_source_as_the_patient(evidence_case, question, card_id):
    (_, _, doctor, _, path, *_), fields, _, calls, *_ = evidence_case
    result = send(doctor, path + "/evidence", {**fields, "question": question})
    assert result.is_success, result.text
    lanes = sources(result.json())
    assert list(lanes) == ["knowledge"] and not calls
    [citation] = lanes["knowledge"]["citations"]
    public_card = RELEASE.get(card_id)
    assert public_card and citation["text"] == public_card.summary and citation["url"] == public_card.url
    assert citation["reference"] == f"knowledge:{public_card.version}:{card_id}:{public_card.digest[:12]}"


def test_peak_flow_reuses_the_exact_patient_report_chart_and_questionnaire_without_matching_fev1(evidence_hospital):
    (patient, nurse, doctor, _, path, *_), values, calls, *_ = evidence_hospital
    patient_report = "合成家庭呼气峰流速 360.0（单位待核对）。"
    checkin = report(patient, path, "same", patient_report).json()["id"]
    assert nurse_checkin_action(nurse, path, "refer", {"checkin": checkin}).is_success
    request = {"revision": "1", "kind": "report", "item": checkin, "basis": "", "question": ""}
    chart_text = "合成出院病历：呼气峰流量原话记录。"
    decoy = "FEV1 1.8 L，合成哮喘日记的其他肺功能项目。"
    values["record"] = (200, bundle(doc(chart_text, subject="TEST-A"),
                                   doc(decoy, subject="TEST-A", identifier="different-indicator")))
    response = followup(subject="TEST-A", encounter="asthma-followup")
    response["resource"]["item"] = [
        {"linkId": "fev1", "text": "FEV1", "answer": [{"valueQuantity": {"value": 1.8, "unit": "L"}}]},
        {"linkId": "pef", "text": "PEF", "answer": [{"valueQuantity": {"value": "WIRE_DECIMAL", "unit": "L/min"}}]},
    ]
    raw = json.dumps(bundle(response), ensure_ascii=False).replace('"WIRE_DECIMAL"', "360.00").encode()
    values["followup"] = (200, raw)
    initial = send(doctor, path + "/evidence", request)
    assert initial.is_success
    evidence = initial.json()
    lane = sources(evidence)
    assert list(lane) == ["patient", "record", "followup", "knowledge"]
    assert [item["text"] for item in lane["patient"]["citations"]] == [patient_report]
    assert [item["text"] for item in lane["record"]["citations"]] == [chart_text]
    [saved] = lane["followup"]["citations"]
    assert saved["text"] == "PEF：360.00 L/min"
    assert saved["reference"] == "v1:QuestionnaireResponse/call-a.item[1].answer[0].valueQuantity@2"
    assert saved["encounter"] == "Encounter/asthma-followup"
    assert lane["knowledge"]["citations"][0]["url"] == "https://www.nhlbi.nih.gov/sites/default/files/publications/SoYouHaveAsthma_PRINT-reduced-filesize.pdf#page=29"
    assert sorted(calls) == ["followup", "record"]

    values["record"] = (503, {})
    retry = send(doctor, path + "/evidence", {
        **request, "question": "再查出院病历和随访记录。", "continuation": evidence["continuation"],
    })
    assert retry.is_success
    lane = sources(retry.json())
    assert lane["record"]["state"] == "offline" and lane["record"]["citations"] == []
    assert [item["text"] for item in lane["followup"]["citations"]] == ["PEF：360.00 L/min"]
    assert decoy not in retry.text
    assert sorted(calls) == ["followup", "followup", "record", "record"]



def test_fingertip_oxygen_retrieval_preserves_patient_provenance_and_does_not_read_pr_as_spo2(evidence_hospital):
    (patient, nurse, doctor, _, path, *_), values, calls, *_ = evidence_hospital
    patient_report = "合成家庭指夹血氧 2026-11-30 20:20（北京时间）\nSpO₂ 97.0%\n测量时是否吸氧：不清楚"
    checkin = report(patient, path, "same", patient_report).json()["id"]
    assert nurse_checkin_action(nurse, path, "refer", {"checkin": checkin}).is_success
    chart_text = "合成院内病历原文：指夹血氧饱和度 96%。"
    chart_decoy = "合成院内病历原文：PR 75 次/分。"
    values["record"] = (200, bundle(doc(chart_text, subject="TEST-A"),
                                   doc(chart_decoy, subject="TEST-A", identifier="pulse-not-oxygen")))
    response = followup(subject="TEST-A", encounter="home-observation")
    response["resource"]["item"] = [
        {"linkId": "pr", "text": "PR 脉率", "answer": [{"valueQuantity": {"value": 76, "unit": "次/分"}}]},
        {"linkId": "spo2", "text": "SpO2", "answer": [{"valueQuantity": {"value": "WIRE_DECIMAL", "unit": "%"}}]},
    ]
    body = json.dumps(bundle(response), ensure_ascii=False).replace('"WIRE_DECIMAL"', "95.00").encode()
    values["followup"] = (200, body)
    reply = send(doctor, path + "/evidence", {"revision": "1", "kind": "report", "item": checkin, "basis": "", "question": ""})
    assert reply.is_success, reply.text
    current = sources(reply.json())
    actual = current["patient"]["citations"][0]
    assert actual["text"] == patient_report and checkin in actual["reference"] and actual["label"].startswith("患者自报")
    assert [item["text"] for item in current["record"]["citations"]] == [chart_text]
    assert [item["text"] for item in current["followup"]["citations"]] == ["SpO2：95.00 %"]
    [public] = current["knowledge"]["citations"]
    card = RELEASE.get("home-oxygen-recording")
    assert card
    assert public["reference"] == f"knowledge:2026.12.7:home-oxygen-recording:{card.digest[:12]}"
    assert public["url"] == "https://www.fda.gov/consumers/consumer-updates/pulse-oximeter-basics"
    assert sorted(calls) == ["followup", "record"]


def test_three_topic_continuation_and_wrong_encounter_stay_explicit(evidence_case):
    (_, _, doctor, _, path, *_), fields, values, calls, *_ = evidence_case
    url = path + "/evidence"
    values["record"] = (200, bundle(doc("合成出院病历的空腹血糖原文。", subject="TEST-A", encounter="episode-one")))
    values["followup"] = (200, bundle(followup("合成另一就诊的空腹血糖自述。", subject="TEST-A", encounter="episode-two")))
    question = (
        "请核对病历里关于血压的记录、随访里关于糖化血红蛋白的记录"
        "以及病历和随访关于空腹血糖的记录，并分别给医学依据。"
    )
    first = send(doctor, url, {**fields, "question": question})
    assert first.is_success, first.text
    result = first.json()
    assert len(result["continuation"]) > 400
    assert [group["topic"] for group in result["topic_groups"]] == ["home-bp", "a1c", "glucose-log"]
    third = result["topic_groups"][2]
    assert "不能确认" in third["note"]
    assert sources(third)["record"]["citations"][0]["encounter"] == "Encounter/episode-one"
    assert sources(third)["followup"]["citations"][0]["encounter"] == "Encounter/episode-two"
    assert sorted(calls) == ["followup", "record"]
    next_turn = send(doctor, url, {**fields, "question": "第三项出处", "continuation": result["continuation"]})
    assert next_turn.is_success, next_turn.text
    assert [group["topic"] for group in next_turn.json()["topic_groups"]] == ["glucose-log"]


@pytest.mark.parametrize("question", [
    "请查出院病历里关于空腹血糖的记录。",
    "查出院小结里的空腹血糖原文。",
])
def test_fasting_glucose_citation_excludes_post_meal_glucose_in_refresh(evidence_case, question):
    (_, _, doctor, _, path, *_), fields, values, calls, *_ = evidence_case
    url = path + "/evidence"
    exact = "合成出院记录的空腹血糖原文。"
    decoy = "合成出院记录的餐后血糖原文。"
    values["record"] = (200, bundle(
        doc(decoy, subject="TEST-A", identifier="post-meal"),
        doc(exact, subject="TEST-A", identifier="fasting"),
    ))
    first = send(doctor, url, {**fields, "question": question})
    assert first.is_success, first.text
    payload = first.json()
    assert [item["text"] for item in sources(payload)["record"]["citations"]] == [exact]
    repeat = send(doctor, url, {**fields, "question": "上次的原文再查。", "continuation": payload["continuation"]})
    assert repeat.is_success, repeat.text
    assert [item["text"] for item in sources(repeat.json())["record"]["citations"]] == [exact]
    general = send(doctor, url, {**fields, "question": "病历里关于血糖的记录。"})
    assert general.is_success, general.text
    assert {item["text"] for item in sources(general.json())["record"]["citations"]} == {exact, decoy}
    assert calls == ["record", "record", "record"]


def test_composite_fasting_glucose_shows_unavailable_match_per_indicator(evidence_case):
    (_, _, doctor, _, path, *_), fields, values, calls, *_ = evidence_case
    url = path + "/evidence"
    pressure = "合成随访里的家庭血压原文。"
    decoy = "合成出院病历里的餐后血糖原文。"
    values["record"] = (200, bundle(
        doc(decoy, subject="TEST-A", identifier="post-meal"),
        doc("合成病历注明非空腹血糖。", subject="TEST-A", identifier="not-fasting"),
    ))
    values["followup"] = (200, bundle(followup(pressure, subject="TEST-A", identifier="pressure")))
    first = send(doctor, url, {
        **fields,
        "question": "查病历里关于空腹血糖的记录，以及随访里关于家庭血压的记录。",
    })
    assert first.is_success, first.text
    payload = first.json()
    fasting, blood_pressure = payload["topic_groups"]
    assert sources(fasting)["record"] == {"kind": "record", "state": "empty", "citations": []}
    assert [item["text"] for item in sources(blood_pressure)["followup"]["citations"]] == [pressure]
    assert sorted(calls) == ["followup", "record"]
    continued = send(doctor, url, {**fields, "question": "第一项的原文", "continuation": payload["continuation"]})
    assert continued.is_success, continued.text
    [only_fasting] = continued.json()["topic_groups"]
    assert sources(only_fasting)["record"]["citations"] == []
    assert calls[-1] == "record" and len(calls) == 3


def test_doctor_requests_distinct_measurements_when_two_glucose_scopes_share_a_topic(evidence_case):
    (_, _, doctor, _, path, *_), fields, _, calls, *_ = evidence_case
    result = send(doctor, path + "/evidence", {
        **fields,
        "question": "病历里关于空腹血糖的记录，以及随访里关于指尖血糖的记录。",
    })
    assert result.is_success, result.text
    assert result.json()["topic_groups"] == []
    assert "分别" in result.json()["next_step"] and calls == []


@pytest.mark.parametrize(("wording", "label"), [
    ("查出院病历里的餐后血糖。", "餐后血糖"),
    ("查病历里关于餐后两小时血糖的记录。", "餐后2小时血糖"),
])
def test_post_meal_citations_keep_requested_timing_in_follow_up(evidence_case, wording, label):
    (_, _, doctor, _, path, *_), fields, values, calls, *_ = evidence_case
    exact = "合成病历：餐后120分钟血糖原文。"
    decoy = "合成病历：空腹血糖原文。"
    values["record"] = (200, bundle(
        doc(decoy, subject="TEST-A", identifier="fasting"),
        doc(exact, subject="TEST-A", identifier="two-hour"),
    ))
    url = path + "/evidence"
    first = send(doctor, url, {**fields, "question": wording})
    assert first.is_success, first.text
    evidence = first.json()
    assert evidence["topic"] == label
    assert [item["text"] for item in sources(evidence)["record"]["citations"]] == [exact]
    repeat = send(doctor, url, {**fields, "question": "刚才那项原文再查。", "continuation": evidence["continuation"]})
    assert repeat.is_success, repeat.text
    assert [item["text"] for item in sources(repeat.json())["record"]["citations"]] == [exact]
    assert calls == ["record", "record"]


def test_two_hour_glucose_citation_needs_an_explicit_equivalent_time_per_row(evidence_case):
    (_, _, doctor, _, path, *_), fields, values, calls, *_ = evidence_case
    exact = "合成随访：饭后２ｈ血糖原文。"
    rows = [exact, "餐后血糖原文。电话等了120分钟。", "餐后1.2小时血糖原文。", "餐后12小时血糖原文。",
            "餐后1–2小时血糖原文。", "餐后220min血糖原文。", "空腹血糖原文。"]
    values["followup"] = (200, bundle(*[
        followup(text, subject="TEST-A", identifier=f"timing-{index}") for index, text in enumerate(rows)
    ]))
    result = send(doctor, path + "/evidence", {**fields, "question": "再查随访里的餐后120分钟血糖。"})
    assert result.is_success, result.text
    assert [item["text"] for item in sources(result.json())["followup"]["citations"]] == [exact]
    assert calls == ["followup"]


@pytest.mark.parametrize("same_source", [False, True])
def test_two_explicit_glucose_measurements_remain_separate_through_follow_ups(evidence_case, same_source):
    (_, _, doctor, _, path, *_), fields, values, calls, *_ = evidence_case
    url = path + "/evidence"
    fasting = "合成记录：空腹血糖。"
    exact = "合成记录：餐后120分钟血糖。"
    decoy = "其他测量：餐后30分钟血糖。"
    chart = [doc(fasting, subject="TEST-A", identifier="fasting"), doc(decoy, subject="TEST-A", identifier="other-time")]
    if same_source:
        chart.append(doc(exact, subject="TEST-A", identifier="after-meal"))
    values["record"] = (200, bundle(*chart))
    values["followup"] = (200, bundle(
        followup(exact, subject="TEST-A", identifier="after-meal"),
        followup(fasting, subject="TEST-A", identifier="fasting"),
    ))
    source = "病历" if same_source else "随访问卷"
    second_kind = "record" if same_source else "followup"
    first = send(doctor, url, {
        **fields, "question": f"病历里关于空腹血糖的记录；{source}里关于餐后2小时血糖的记录。",
    })
    assert first.is_success, first.text
    result = first.json()
    left, right = result["topic_groups"]
    assert left["topic"] != right["topic"]
    assert [group["title"] for group in (left, right)] == ["空腹血糖", "餐后2小时血糖"]
    assert [item["text"] for item in sources(left)["record"]["citations"]] == [fasting]
    assert [item["text"] for item in sources(right)[second_kind]["citations"]] == [exact]
    assert sorted(calls) == (["record"] if same_source else ["followup", "record"])
    before = len(calls)

    def continue_with(question, continuation):
        fetched = send(doctor, url, {**fields, "question": question, "continuation": continuation})
        assert fetched.is_success, fetched.text
        return fetched.json()

    unclear = continue_with("这个指标的原文呢？", result["continuation"])
    assert not unclear["topic_groups"] and len(calls) == before
    assert "前者" in unclear["next_step"] and "后者" in unclear["next_step"]
    second = continue_with("后者的原文。", unclear["continuation"])
    [only_second] = second["topic_groups"]
    assert only_second["title"] == "餐后2小时血糖" and calls[before:] == [second_kind]
    assert [item["text"] for item in sources(only_second)[second_kind]["citations"]] == [exact]
    mention = continue_with("前者的医学依据。", second["continuation"])
    [only_first] = mention["topic_groups"]
    assert only_first["title"] == "空腹血糖" and list(sources(only_first)) == ["knowledge"]
    assert sources(only_first)["knowledge"]["citations"] and calls[before:] == [second_kind]


@pytest.mark.parametrize("wording", [
    "查病历里的空腹和餐后血糖。",
    "查病历里的餐后1.2小时血糖。",
    "查病历里的餐后1–2小时血糖。",
    "查病历里的非空腹血糖。",
])
def test_explicit_meal_timing_does_not_broaden_ambiguous_lookup(evidence_case, wording):
    (_, _, doctor, _, path, *_), fields, _, calls, *_ = evidence_case
    result = send(doctor, path + "/evidence", {**fields, "question": wording})
    assert result.is_success, result.text
    assert not calls and result.json()["next_step"]


@pytest.mark.parametrize("same_source", [False, True])
def test_independently_scoped_indicator_without_a_card_keeps_its_exact_source(evidence_case, same_source):
    (_, _, doctor, _, path, *_), fields, values, calls, *_ = evidence_case
    url = path + "/evidence"
    chart_pressure = "合成病历中的家庭血压原文。"
    current = "合成的血清肌酐原文。"
    substitutions = "合成的尿肌酐原文。"
    pressure = doc(chart_pressure, subject="TEST-A", identifier="pressure")
    if same_source:
        values["record"] = (200, bundle(
            pressure, doc(current, subject="TEST-A", identifier="serum"),
            doc(substitutions, subject="TEST-A", identifier="urine"),
        ))
    else:
        values["record"] = (200, bundle(pressure, doc("其他病历的血清肌酐原文。", subject="TEST-A", identifier="old")))
        values["followup"] = (200, bundle(
            followup(current, subject="TEST-A", identifier="serum"),
            followup(substitutions, subject="TEST-A", identifier="urine"),
        ))
    source = "病历" if same_source else "随访"
    question = f"病历里关于家庭血压的记录；{source}里关于血清肌酐的记录。"
    response = send(doctor, url, {**fields, "question": question})
    assert response.is_success, response.text
    payload = response.json()
    left, right = payload["topic_groups"]
    assert [group["title"] for group in (left, right)] == ["家庭血压", "血清肌酐"]
    assert [entry["text"] for entry in sources(left)["record"]["citations"]] == [chart_pressure]
    kind = "record" if same_source else "followup"
    assert list(sources(right)) == [kind]
    assert [entry["text"] for entry in sources(right)[kind]["citations"]] == [current]
    assert sorted(calls) == (["record"] if same_source else ["followup", "record"])
    encoded = payload["continuation"].split(".", 1)[0]
    context = json.loads(urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
    known, opaque = context["query"]["indicator_positions"]
    assert known == {"sources": ["record"], "topic": "home-bp", "alias": "家庭血压"}
    assert opaque["sources"] == [kind] and set(opaque) == {"sources", "handle"}
    previous_count = len(calls)
    referent = send(doctor, url, {**fields, "question": "后者的原文。", "continuation": payload["continuation"]})
    assert referent.is_success
    [recalled] = referent.json()["topic_groups"]
    assert [entry["text"] for entry in sources(recalled)[kind]["citations"]] == [current]
    assert calls[previous_count:] == [kind]
    previous_count = len(calls)
    source_only = send(doctor, url, {**fields, "question": "只查病历那项", "continuation": payload["continuation"]}).json()
    if same_source:
        assert not source_only.get("topic_groups") and len(calls) == previous_count
    else:
        [known] = source_only["topic_groups"]
        assert known["topic"] == "home-bp" and calls[previous_count:] == ["record"]


def test_source_named_before_literal_metric_keeps_both_originals(evidence_case):
    (_, _, doctor, _, path, *_), fields, values, calls, *_ = evidence_case
    enzyme = "肌酸激酶 84 U/L（合成病历原文）"
    pressure = "家庭血压 118/76 mmHg（合成随访问卷原文）"
    values["record"] = (200, bundle(doc(enzyme, subject="TEST-A", identifier="enzyme")))
    values["followup"] = (200, bundle(followup(pressure, subject="TEST-A", identifier="pressure")))
    response = send(doctor, path + "/evidence", {
        **fields, "question": "请查出院小结里的肌酸激酶，还有院内随访问卷中的家庭血压。",
    })
    assert response.is_success, response.text
    payload = response.json()
    chart, survey = payload["topic_groups"]
    assert [chart["title"], survey["title"]] == ["肌酸激酶", "家庭血压"]
    assert list(sources(chart)) == ["record"] and list(sources(survey)) == ["followup"]
    assert [item["text"] for item in sources(chart)["record"]["citations"]] == [enzyme]
    assert [item["text"] for item in sources(survey)["followup"]["citations"]] == [pressure]
    assert sorted(calls) == ["followup", "record"]
    encoded = payload["continuation"].split(".", 1)[0]
    context = json.loads(urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
    opaque, known = context["query"]["indicator_positions"]
    assert known == {"sources": ["followup"], "topic": "home-bp", "alias": "家庭血压"}
    assert opaque["sources"] == ["record"] and set(opaque) == {"sources", "handle"}


def test_mixed_indicators_keep_only_known_ordered_lookups_and_read_fresh_sources(evidence_case):
    (patient, _, doctor, _, path, _, provision, _), fields, values, calls, *_ = evidence_case
    url = path + "/evidence"
    private_term = "合成专用肌酸激酶"
    values["record"] = (200, bundle(
        doc(f"{private_term} 88 U/L", subject="TEST-A", encounter="discharge"),
        doc(f"{private_term} 91 U/L", subject="TEST-A", encounter="different", identifier="other-chart"),
    ))
    original = followup("糖化血红蛋白 6.35%", subject="TEST-A", encounter="followup", identifier="mixed-a1c")
    values["followup"] = (200, bundle(original, followup("家庭血压 121/76 mmHg", subject="TEST-A", identifier="decoy")))

    def ask(question, token=""):
        response = send(doctor, url, {**fields, "question": question, "continuation": token})
        assert response.is_success, response.text
        return response.json()

    initial = ask(f"查出院病历里的{private_term}；院内随访问卷里的糖化血红蛋白。")
    assert [group["title"] for group in initial["topic_groups"]] == [private_term, "糖化血红蛋白"]
    token = initial["continuation"]
    encoded = token.split(".", 1)[0]
    context = json.loads(urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
    assert context["query"]["indicator_positions"] == [
        {"sources": ["record"]}, {"sources": ["followup"], "topic": "a1c", "alias": "糖化血红蛋白"},
    ]
    assert sorted(calls) == ["followup", "record"]
    calls.clear()

    for question in ("前者的原文", "查出院病历那项", "后者和前者的出处", "不要查后者", "前者去问卷里再查", "第三项原文",
                     "查出院病历里的第一项；查院内随访问卷里的第二项。", "后者，原句和联系电话再核对一遍。",
                     "后者资料已更新，给我最新的身份证号码。"):
        cautious = ask(question, token)
        assert not cautious.get("topic_groups") and "指标" in cautious["next_step"]
    vague = ask("这个指标的原文呢？", token)
    assert not vague.get("topic_groups") and "指标" in vague["next_step"]
    assert calls == []

    follow = ask("只查第二项的原文", vague["continuation"])
    [a1c] = follow["topic_groups"]
    [citation] = sources(a1c)["followup"]["citations"]
    assert a1c["topic"] == "a1c" and calls == ["followup"]
    assert citation["text"] == "糖化血红蛋白 6.35%" and citation["version"] == "2"
    assert citation["encounter"] == "Encounter/followup"
    assert private_term not in str(follow)
    named = ask("只回查问卷里的糖化血红蛋白，把原始数值和出处发给我看。", token)
    [named_group] = named["topic_groups"]
    [named_citation] = sources(named_group)["followup"]["citations"]
    assert named_citation["reference"] == citation["reference"] and calls == ["followup", "followup"]
    calls.clear()

    revised = followup("糖化血红蛋白 6.72%", subject="TEST-A", encounter="followup", identifier="mixed-a1c")
    revised["resource"]["meta"]["versionId"] = "3"
    values["followup"] = (200, bundle(revised))
    updated = ask("随访问卷刚更新了，后者再核对一下，原数和出处给我看。", follow["continuation"])
    [a1c] = updated["topic_groups"]
    [citation] = sources(a1c)["followup"]["citations"]
    assert citation["text"] == "糖化血红蛋白 6.72%" and citation["version"] == "3"
    assert citation["reference"].endswith("@3") and "6.35%" not in str(updated)
    assert calls == ["followup"]
    calls.clear()

    _, stranger = provision("doctor", "未分配的合成医生")
    with stranger:
        blocked = send(stranger, url, {**fields, "question": "后者出处", "continuation": token})
        assert blocked.status_code == 404
    amendment = amend(patient, path, fields["item"], "same", CORRECTION).json()["id"]
    stale = send(doctor, url, {**fields, "basis": amendment, "question": "后者出处", "continuation": token})
    assert stale.status_code == 409 and stale.json()["code"] == "evidence_context_changed"
    assert calls == []


def test_unknown_later_indicator_rechecks_only_the_original_source_and_uses_new_version(evidence_case):
    (patient, _, doctor, _, path, *_), fields, values, calls, *_ = evidence_case
    url = path + "/evidence"
    values["record"] = (200, bundle(doc(subject="TEST-A", encounter="orthopedics")))
    title, identifier = "合成乳酸脱氢酶", "literal.metric"

    def response(value, version, *, encounter="survey", identifier=identifier):
        item = followup(f"{title} {value} U/L", subject="TEST-A", encounter=encounter, identifier=identifier)
        item["resource"]["meta"]["versionId"] = version
        if version == "3":
            item["resource"]["item"].insert(0, {"linkId": "moved", "answer": [{"valueString": "合成非目标项"}]})
        return item

    def ask(question, continuation=""):
        result = send(doctor, url, {**fields, "question": question, "continuation": continuation})
        assert result.is_success, result.text
        return result.json()

    values["followup"] = (200, bundle(response(112, "2")))
    initial = ask(f"请查出院病历里的糖化血红蛋白，还有院内随访问卷里的{title}。")
    token = initial["continuation"]
    encoded = token.split(".", 1)[0]
    context = json.loads(urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
    opaque = context["query"]["indicator_positions"][1]
    assert set(opaque) == {"sources", "handle"} and re.fullmatch(r"[0-9a-f]{24}", opaque["handle"])
    assert title not in str(context) and identifier not in str(context) and "Encounter/survey" not in str(context)

    calls.clear()
    prior = ask("后面那项，出处与原句也回查一遍。", token)
    [old] = prior["topic_groups"]
    [old_citation] = sources(old)["followup"]["citations"]
    assert old_citation["text"] == f"{title} 112 U/L" and old_citation["reference"].endswith("@2")
    assert calls == ["followup"]

    calls.clear()
    values["followup"] = (200, bundle(response(139, "3")))
    for wording in ("后者版本已经更新的话，重新核对当前的出处与原句。", "问卷后来修订了，后者再查一下，原数和出处都给我。"):
        fresh = ask(wording, prior["continuation"])
        [reported] = fresh["topic_groups"]
        [citation] = sources(reported)["followup"]["citations"]
        assert citation["text"] == f"{title} 139 U/L"
        assert citation["reference"].endswith("item[1].answer[0].valueString@3")
        assert citation["encounter"] == "Encounter/survey" and "112 U/L" not in str(fresh)
    assert calls == ["followup", "followup"]

    calls.clear()
    first = ask("前者，给我原句及出处。", fresh["continuation"])
    [prior_chart] = first["topic_groups"]
    [chart_citation] = sources(prior_chart)["record"]["citations"]
    assert chart_citation["text"] == HOSPITAL_QUOTE and calls == ["record"]

    for entries in ([], [response(170, "4", encounter="other")], [response(170, "4", identifier="other-resource")],
                    [response(139, "3"), response(148, "4", identifier="second-resource")]):
        calls.clear()
        values["followup"] = (200, bundle(*entries))
        unclear = ask("后者的原文", token)
        assert unclear["topic_groups"] == [] and "写明" in unclear["next_step"]
        assert calls == ["followup"]

    calls.clear()
    values["followup"] = (503, {})
    unavailable = ask("后者的原文", token)
    [offline] = unavailable["topic_groups"]
    assert sources(offline)["followup"] == {"kind": "followup", "state": "offline", "citations": []}
    assert calls == ["followup"]

    calls.clear()
    amendment = amend(patient, path, fields["item"], "same", CORRECTION).json()["id"]
    stale = send(doctor, url, {**fields, "basis": amendment, "question": "后者的原文", "continuation": token})
    assert stale.status_code == 409 and stale.json()["code"] == "evidence_context_changed" and calls == []


@pytest.mark.parametrize("failure", ["expired", "evicted", "missing-encounter", "missing-match"])
def test_unknown_indicator_context_without_live_anchor_requests_clarification(evidence_case, monkeypatch, failure):
    (_, _, doctor, _, path, *_), fields, values, calls, *_ = evidence_case
    url = path + "/evidence"

    if failure == "expired":
        monkeypatch.setattr(pilot_evidence, "LITERAL_CONTEXT_SECONDS", 0)
    if failure == "evicted":
        monkeypatch.setattr(pilot_evidence, "LITERAL_CONTEXT_LIMIT", 1)
    item = followup("合成乳酸脱氢酶 140 U/L", subject="TEST-A")
    if failure == "missing-encounter":
        item["resource"].pop("encounter")
    values["followup"] = (200, bundle() if failure == "missing-match" else bundle(item))
    question = "查出院病历里的糖化血红蛋白；院内随访问卷里的合成乳酸脱氢酶。"
    initial = send(doctor, url, {**fields, "question": question}).json()
    if failure == "evicted":
        assert send(doctor, url, {**fields, "question": question}).is_success
    calls.clear()
    response = send(doctor, url, {**fields, "question": "后者出处", "continuation": initial["continuation"]})
    assert response.is_success and response.json()["topic_groups"] == [] and calls == []
    assert "写明" in response.json()["next_step"]


def test_one_chart_and_one_public_reference_keep_their_independent_results(evidence_case):
    (_, _, doctor, _, path, *_), fields, values, calls, *_ = evidence_case
    values["record"] = (503, {})
    question = "病历里关于血清肌酐的记录；糖化血红蛋白的医学依据是什么？"
    first = send(doctor, path + "/evidence", {**fields, "question": question})
    assert first.is_success, first.text
    chart, publication = first.json()["topic_groups"]
    assert sources(chart)["record"] == {"kind": "record", "state": "offline", "citations": []}
    [card] = sources(publication)["knowledge"]["citations"]
    assert card["reference"].startswith("knowledge:") and card["section"]
    assert calls == ["record"]


@pytest.mark.parametrize("question", [
    "病历里关于家庭血压的记录；关于血清肌酐的记录。",
    "病历里关于家庭血压的记录；不用查随访里关于血清肌酐的记录。",
    "病历里关于家庭血压的记录；随访里关于血清肌酐的记录；该不该停药？",
])
def test_independent_plan_does_not_use_an_unstated_source_or_act_on_medical_decisions(evidence_case, question):
    (_, _, doctor, _, path, *_), fields, _, calls, *_ = evidence_case
    result = send(doctor, path + "/evidence", {**fields, "question": question})
    assert result.is_success, result.text
    assert not result.json().get("topic_groups") and not calls
    assert result.json()["next_step"]


@pytest.mark.parametrize(("kind", "value", "expected"), [
    ("valueQuantity", {"value": "WIRE_DECIMAL", "comparator": "<=", "unit": "mmHg"}, "<=118.40 mmHg"),
    ("valueQuantity", {"value": "WIRE_DECIMAL", "code": "mm[Hg]", "system": "http://unitsofmeasure.org"},
     "118.40 mm[Hg]"),
    ("valueQuantity", {"value": "WIRE_DECIMAL"}, "118.40（单位未提供）"),
    ("valueDecimal", "WIRE_DECIMAL", "118.40"),
    ("valueInteger", 0, "0"),
])
def test_structured_hospital_questionnaire_preserves_measurement_precision_and_locator(
    evidence_case, kind, value, expected,
):
    (_, _, doctor, _, path, *_), fields, values, calls, *_ = evidence_case
    questionnaire = followup(subject="TEST-A", encounter="synthetic-visit")
    questionnaire["resource"]["item"] = [{"linkId": "home", "answer": [{"item": [
        {"linkId": "pressure", "text": "家庭血压", "answer": [{kind: value}]},
    ]}]}]
    raw = json.dumps(bundle(questionnaire), ensure_ascii=False).replace('"WIRE_DECIMAL"', "118.40").encode()
    values["followup"] = (200, raw)
    result = send(doctor, path + "/evidence", {**fields, "question": "再查随访里关于家庭血压的记录。"})
    assert result.is_success, result.text
    [citation] = sources(result.json())["followup"]["citations"]
    assert citation["text"] == "家庭血压：" + expected
    assert citation["reference"] == f"v1:QuestionnaireResponse/call-a.item[0].answer[0].item[0].answer[0].{kind}@2"
    assert citation["label"] == "随访记录 · 患者自述" and citation["encounter"] == "Encounter/synthetic-visit"
    assert calls == ["followup"]


def test_structured_questionnaire_omits_individual_ambiguous_measurements(evidence_case):
    (_, _, doctor, _, path, *_), fields, values, calls, *_ = evidence_case
    questionnaire = followup(subject="TEST-A")
    questionnaire["resource"]["item"] = [
        {"linkId": "no-display", "answer": [{"valueQuantity": {"value": 9, "unit": "mmHg"}}]},
        {"linkId": "bad-type", "text": "家庭血压", "answer": [{"valueInteger": False}, {"valueDecimal": "7.10"}]},
        {"linkId": "bad-comparator", "text": "家庭血压",
         "answer": [{"valueQuantity": {"value": 9, "comparator": "≈", "unit": "mmHg"}}]},
        {"linkId": "bad-choice", "text": "家庭血压",
         "answer": [{"valueQuantity": {"value": 9, "unit": "mmHg"}, "valueString": "家庭血压的冲突文字"}]},
        {"linkId": "valid", "text": "家庭血压", "answer": [{"valueString": "合成家庭血压原始文字。"}]},
    ]
    values["followup"] = (200, bundle(questionnaire))
    result = send(doctor, path + "/evidence", {**fields, "question": "随访里关于家庭血压的记录。"})
    assert result.is_success, result.text
    [citation] = sources(result.json())["followup"]["citations"]
    assert citation["text"] == "合成家庭血压原始文字。" and calls == ["followup"]


@pytest.mark.parametrize(
    ("record_response", "state"), [(503, "offline"), (403, "denied"), (200, "invalid"), (204, "invalid")],
)
def test_one_his_failure_preserves_other_sources_without_stale_private_text(evidence_case, record_response, state):
    (_, _, doctor, _, path, *_), fields, values, calls, *_ = evidence_case
    url = path + "/evidence"
    original = send(doctor, url, fields).json()
    wrong_subject = "WRONG-RECORD-MUST-STAY-OUT"
    values["record"] = (record_response, bundle(doc(wrong_subject, subject="TEST-B")) if record_response == 200 else {})
    payload = send(doctor, url, {**fields, "question": "这两份重新查", "continuation": original["continuation"]}).json()
    lanes = sources(payload)
    assert lanes["record"] == {"kind": "record", "state": state, "citations": []}
    assert HOSPITAL_QUOTE not in str(payload) and wrong_subject not in str(payload)
    assert "院内出院病历暂未核实" in payload["next_step"] and "出具科室" in payload["next_step"]
    assert [lanes[key]["state"] for key in ("patient", "followup", "knowledge")] == ["available"] * 3
    assert len(calls) == 4


@pytest.mark.parametrize("change", ["correction", "doctor-returned", "hospital-scope", "hospital-restored"])
def test_clinical_read_rechecks_current_work_after_his_returns(evidence_case, change):
    (patient, _, doctor, terminal, path, visit, provision, _), fields, _, _, state, entered, release = evidence_case
    url = path + "/evidence"
    original = send(doctor, url, fields).json()
    actor = doctor.get("/api/visits").json()["actor"]["id"]
    state["hold"] = True
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(send, doctor, url, fields)
        try:
            assert entered.wait(3)
            if change == "correction":
                assert amend(patient, path, fields["item"], "same", CORRECTION).is_success
            elif change == "doctor-returned":
                replacement, other = provision("doctor", "合成交班医生")
                with other:
                    assert reassign(terminal, visit, "doctor", replacement).is_success
                    assert reassign(terminal, visit, "doctor", actor).is_success
            else:
                assert send(terminal, "/api/terminal/scope", {
                    "account": actor, "subject": "TEST-A", "label": "",
                }).is_success
                if change == "hospital-restored":
                    assert send(terminal, "/api/terminal/scope", {
                        "account": actor, "subject": "TEST-A", "label": "恢复合成患者授权",
                    }).is_success
        finally:
            release.set()
        lost = pending.result(timeout=5)
    assert lost.status_code == (404 if change == "hospital-scope" else 409)
    assert HOSPITAL_QUOTE not in lost.text and LOCAL_QUOTE not in lost.text
    assert send(doctor, url, {**fields, "verify": original["scope"]}).status_code == lost.status_code


def test_trend_evidence_uses_signed_schedule_dates_and_latest_correction(evidence_hospital, cadence):
    (patient, _, doctor, _, path, *_), _, calls, *_ = evidence_hospital
    schedule, move, _ = cadence
    assert send(doctor, path + "/cadence", schedule).is_success
    dates = []
    for day in (0, 1):
        dates.append(move(day, 11).date().isoformat())
        assert report(patient, path, "worse", LOCAL_QUOTE).is_success
    task = next(item for item in status(doctor, path)["tasks"] if item["kind"] == "trend")
    fields = {"revision": "1", "kind": "trend", "item": task["id"], "basis": task["basis"], "question": ""}
    url = path + "/evidence"
    initial = send(doctor, url, fields).json()
    assert [row["dated"] for row in sources(initial)["patient"]["citations"]] == dates
    initial_rows = sources(initial)["patient"]["citations"]
    checkin = initial_rows[-1]["reference"].split(":")[1]
    amended = amend(patient, path, checkin, "worse", CORRECTION).json()["id"]
    assert send(doctor, url, {**fields, "verify": initial["scope"]}).status_code == 409
    assert len(calls) == 2
    fields["basis"] = next(item for item in status(doctor, path)["tasks"] if item["id"] == task["id"])["basis"]
    revised = send(doctor, url, fields).json()
    latest = sources(revised)["patient"]["citations"][-1]
    assert latest["text"] == CORRECTION and latest["version"] == amended
    assert send(doctor, url, {**fields, "continuation": initial["continuation"]}).status_code == 409


def test_pilot_evidence_requires_specific_indicator_and_rejects_invalid_continuation(evidence_case):
    (_, _, doctor, _, path, *_), fields, _, calls, *_ = evidence_case
    url = path + "/evidence"
    vague = send(doctor, url, {**fields, "question": "查一下出院病历"})
    assert vague.is_success
    assert "写明指标名称" in vague.json()["next_step"]
    assert list(sources(vague.json())) == ["patient"]
    decision = send(doctor, url, {**fields, "question": "该不该停药？"})
    assert "由负责医护核对" in decision.json()["next_step"]
    invalid = send(doctor, url, {**fields, "question": "这个指标代表什么？", "continuation": "invalid"})
    assert invalid.status_code == 409 and invalid.json()["code"] == "evidence_context_changed"
    assert calls == []


def test_doctor_reads_a_duration_qualified_indicator_without_using_other_measurements(evidence_case):
    (_, _, doctor, _, path, *_), fields, values, calls, *_ = evidence_case
    url = path + "/evidence"
    exact = "48小时尿钙：5.32 mmol/48h。"
    values["record"] = (200, bundle(
        doc("24小时尿钙：3.13 mmol/24h。", subject="TEST-A", identifier="other-duration"),
        doc("尿钙：2.96 mmol/L。", subject="TEST-A", identifier="unqualified"),
        doc("48小时尿钠：109 mmol/48h。", subject="TEST-A", identifier="other-indicator"),
        doc(exact, subject="TEST-A", identifier="timed-calcium", version="7"),
    ))

    result = send(doctor, url, {**fields, "question": "请从出院病历查有关４８小时尿钙的数值，并核对原件。"})
    assert result.is_success, result.text
    [citation] = sources(result.json())["record"]["citations"]
    assert (citation["text"], citation["reference"]) == (exact, "v1:DocumentReference/timed-calcium.description@7")
    assert calls == ["record"]
    calls.clear()

    for wording in ("查病历里关于48小时和24小时尿钙的数值。", "查病历里关于48小时尿钙和尿钠的数值。",
                    "查病历里关于48小时检查的数值。", "请查出院病历里关于48小时的数值。"):
        response = send(doctor, url, {**fields, "question": wording})
        assert response.is_success and "写明指标" in response.json()["next_step"]
        assert not response.json().get("topic_groups") and calls == []


def test_his_evidence_needs_enabled_clinical_reads_and_open_plan(evidence_case, tmp_path):
    (_, _, doctor, _, path, *_), fields, _, calls, *_ = evidence_case
    url = path + "/evidence"
    fresh = send(doctor, url, fields).json()
    assert sources(fresh)["record"]["state"] == "available" and len(calls) == 2
    restricted = create_pilot_app(tmp_path / "team.sqlite", origin=ORIGIN)
    with TestClient(restricted, base_url=ORIGIN, cookies=doctor.cookies) as visit_desk:
        result = send(visit_desk, url, fields).json()
        assert sources(result)["record"]["state"] == "disabled" and len(calls) == 2
        assert sources(result)["patient"]["citations"][0]["text"] == LOCAL_QUOTE

    assert send(doctor, path + "/cancel", {"revision": "1"}).is_success
    assert send(doctor, url, {**fields, "verify": fresh["scope"]}).status_code == 409
    stopped = send(doctor, url, fields).json()
    assert sources(stopped)["record"]["state"] == "stopped" and len(calls) == 2
    assert sources(stopped)["knowledge"]["state"] == "available"


def test_doctor_rechecks_a_unique_source_without_switching_topics(evidence_case):
    (_, _, doctor, _, path, *_), fields, values, calls, *_ = evidence_case
    chart = "合成病历原文，家庭血压登记在出院日。"
    before = "合成问卷原文，糖化血红蛋白报告核对编号为银页。"
    after = "合成更正的问卷原文，糖化血红蛋白报告核对编号为绿页。"
    values["record"] = (200, bundle(doc(chart, subject="TEST-A")))
    values["followup"] = (200, bundle(followup(before, subject="TEST-A")))

    def ask(question, prior=""):
        response = send(doctor, path + "/evidence", {**fields, "question": question, "continuation": prior})
        assert response.is_success
        return response.json()

    first = ask("核对出院病历里的家庭血压还有随访问卷里的糖化血红蛋白。")
    assert [group["topic"] for group in first["topic_groups"]] == ["home-bp", "a1c"]
    assert sorted(calls) == ["followup", "record"]
    calls.clear()
    values["followup"] = (200, bundle(followup(after, subject="TEST-A")))
    narrow = ask("别查病历里的家庭血压，只查随访问卷里的糖化血红蛋白。")
    assert calls == ["followup"] and "record" not in sources(narrow)
    calls.clear()
    updated = ask("只看随访问卷那项的原文。", first["continuation"])
    [item] = updated["topic_groups"]
    assert item["topic"] == "a1c" and calls == ["followup"]
    assert [c["text"] for c in sources(item)["followup"]["citations"]] == [after]
    assert before not in str(updated)
    calls.clear()
    multiple = ask("病历里的家庭血压以及病历里的糖化血红蛋白。")
    assert calls == ["record"]
    calls.clear()
    choice = ask("再查病历里的那项。", multiple["continuation"])
    assert not calls and choice["topic_groups"] == []
    assert {item["topic"] for item in choice["topic_choices"]} == {"home-bp", "a1c"}
