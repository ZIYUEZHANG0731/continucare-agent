import pytest
from test_clinical_rag import bundle, doc, followup
from test_followup_cadence import cadence as cadence  # noqa: PLC0414
from test_followup_cadence import team_on_controlled_clock as team_on_controlled_clock  # noqa: PLC0414
from test_followup_team import team as team  # noqa: PLC0414
from test_patient_discharge import send
from test_pilot_evidence import evidence_case as evidence_case  # noqa: PLC0414
from test_pilot_evidence import evidence_hospital as evidence_hospital  # noqa: PLC0414


@pytest.mark.parametrize(("question", "kind", "titles"), [
    ("从出院病历把餐后血糖和空腹血糖分别找出来。", "record", ["餐后血糖", "空腹血糖"]),
    ("空腹血糖以及饭后２ｈ血糖，请在出院小结中分别找原文。", "record", ["空腹血糖", "餐后2小时血糖"]),
    ("从院内随访问卷列出餐后两小时血糖、空腹血糖的原文。", "followup", ["餐后2小时血糖", "空腹血糖"]),
])
def test_doctor_checks_two_measurement_times_from_one_source_in_question_order(evidence_case, question, kind, titles):
    (_, _, doctor, _, path, *_), fields, values, calls, *_ = evidence_case
    endpoint = path + "/evidence"
    precise = "餐后2小时血糖" in titles
    measures = {
        "空腹血糖": ("fasting", "空腹血糖 5.7 mmol/L，合成原件位置甲。"),
        "餐后2小时血糖" if precise else "餐后血糖": (
            "after-meal",
            "餐后120分钟血糖 7.8 mmol/L，合成原件位置乙。" if precise else "餐后血糖 7.8 mmol/L，合成原件位置乙。",
        ),
    }
    decoy = "餐后1–2小时血糖，合成模糊时点位置丙。" if precise else "糖化血红蛋白，合成其他指标位置丙。"
    for name, make in (("record", doc), ("followup", followup)):
        values[name] = (200, bundle(
            make(decoy, subject="TEST-A", identifier="unrequested"),
            *(make(text, subject="TEST-A", identifier=identifier, encounter=f"{name}-visit")
              for identifier, text in measures.values()),
        ))

    original = send(doctor, endpoint, {**fields, "question": question})
    assert original.is_success, original.text
    body = original.json()
    assert [group["title"] for group in body["topic_groups"]] == titles
    assert calls == [kind]
    references = {}
    for group in body["topic_groups"]:
        [lane] = group["sources"]
        [citation] = lane["citations"]
        identifier, text = measures[group["title"]]
        resource = (
            f"DocumentReference/{identifier}.description@5" if kind == "record"
            else f"QuestionnaireResponse/{identifier}.item[0].answer[0].valueString@2"
        )
        assert lane["kind"] == kind and citation["text"] == text
        assert citation["reference"] == f"v1:{resource}" and citation["encounter"] == f"Encounter/{kind}-visit"
        references[group["title"]] = citation["reference"]

    def ask(utterance, continuation):
        response = send(doctor, endpoint, {**fields, "question": utterance, "continuation": continuation})
        assert response.is_success, response.text
        return response.json()

    for unclear in (
        "前面那项还是后面那项的原话？", "不是要查前面那项。", "前面那项在病历和随访问卷里原文呢？",
        "前面那项的餐后1–2小时血糖原话呢？",
        "前面那项，也一起查一下血沉。", "前面那项和血清乳酸的原值。", "前面那项和肌酐的结果。",
        "前面那项在体检问卷上的原话。", "请在问卷里查前面那项的原值。",
        "前面那项的原文以及血脂报告有没有更新？",
    ):
        clarification = ask(unclear, body["continuation"])
        assert not clarification["topic_groups"]
        assert "前者" in clarification["next_step"] and "后者" in clarification["next_step"]
        assert calls == [kind]

    selected = ask("前面那项，帮我看看原话以及落在哪份记录里。", body["continuation"])
    [earlier] = selected["topic_groups"]
    [lane] = earlier["sources"]
    assert earlier["title"] == titles[0] and lane["kind"] == kind
    assert [citation["reference"] for citation in lane["citations"]] == [references[titles[0]]]
    assert calls == [kind, kind]

    selected = ask("后面那项也看一下原话。", selected["continuation"])
    [later] = selected["topic_groups"]
    [lane] = later["sources"]
    assert later["title"] == titles[1] and lane["kind"] == kind
    assert [citation["reference"] for citation in lane["citations"]] == [references[titles[1]]]
    assert calls == [kind, kind, kind]

    other_kind = "followup" if kind == "record" else "record"
    explicit_source = "院内随访问卷" if other_kind == "followup" else "出院病历"
    switched = ask(f"请从{explicit_source}里查前面那项的原值和出处。", selected["continuation"])
    [first] = switched["topic_groups"]
    [lane] = first["sources"]
    assert first["title"] == titles[0] and lane["kind"] == other_kind
    assert [citation["text"] for citation in lane["citations"]] == [measures[titles[0]][1]]
    assert calls == [kind, kind, kind, other_kind]


@pytest.mark.parametrize("question", [
    "从出院病历把空腹和餐后血糖分别找出来。",
    "从出院病历把空腹血糖和餐后1–2小时血糖分别找出来。",
    "从出院病历把餐后血糖和餐后两小时血糖分别找出来。",
    "从出院病历把非空腹血糖和餐后血糖分别找出来。",
    "不是要查出院病历里的空腹血糖和餐后血糖。",
    "先别把空腹血糖和餐后血糖从出院病历找出来。",
    "从病历分别找空腹血糖、餐后血糖，再查肌酐。",
    "从出院病历查空腹血糖、餐后血糖以及血沉。",
    "从病历里查空腹血糖与餐后血糖，顺便抄一下血清乳酸的原值。",
    "请从出院病历以及体检问卷查空腹血糖和餐后血糖。",
    "从出院病历和随访问卷找空腹血糖和餐后血糖的原文。",
    "查病历和随访里空腹血糖、餐后血糖的原文。",
    "从出院病历找空腹血糖、餐后血糖、餐后两小时血糖。",
    "空腹血糖和餐后血糖的检查结果分别是什么？",
])
def test_unclear_measurement_pair_does_not_read_hospital(evidence_case, question):
    (_, _, doctor, _, path, *_), fields, _, calls, *_ = evidence_case
    response = send(doctor, path + "/evidence", {**fields, "question": question})
    assert response.is_success, response.text
    payload = response.json()
    assert not payload.get("topic_groups") and "写明" in payload["next_step"]
    assert {lane["kind"] for lane in payload.get("sources", [])}.isdisjoint({"record", "followup"})
    assert calls == []
