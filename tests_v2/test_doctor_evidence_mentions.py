import pytest
from test_clinical_rag import bundle, doc, followup
from test_followup_cadence import cadence as cadence  # noqa: PLC0414
from test_followup_cadence import team_on_controlled_clock as team_on_controlled_clock  # noqa: PLC0414
from test_followup_team import team as team  # noqa: PLC0414
from test_patient_discharge import send
from test_pilot_evidence import evidence_case as evidence_case  # noqa: PLC0414
from test_pilot_evidence import evidence_hospital as evidence_hospital  # noqa: PLC0414
from test_pilot_evidence import sources

from continucare_v2.clinical_rag import match_clinical
from continucare_v2.clinical_records import extract_bundle


@pytest.mark.parametrize(("indicator", "original", "eligible"), [
    ("糖化血红蛋白", "合成肌酐归档说明：禁止当糖化血红蛋白引用，索引 39。", False),
    ("糖化血红蛋白", "合成归档说明：本条不是关于糖化血红蛋白的记录，只收录了肌酐。", False),
    ("糖化血红蛋白", "合成肌酐报告。HbA1c 仅见于索引，不能替代对应化验结果。", False),
    ("糖化血红蛋白", "合成病历：肌酐 92 μmol/L，糖化血红蛋白，本次未检测。", False),
    ("糖化血红蛋白", "合成病历：未检测糖化血红蛋白，肌酐 92 μmol/L。", False),
    ("乙肝表面抗原", "合成病历：乙肝表面抗原无阳性结果。", False),
    ("乙肝表面抗原", "合成病历：未找到乙肝表面抗原的检测结果，待核对原始报告。", False),
    ("乙肝表面抗原", "合成病历：没有找到乙肝表面抗原的化验报告。", False),
    ("乙肝表面抗原", "合成病历：乙肝表面抗原仅在索引中列了名称。", False),
    ("乙肝表面抗原", "合成病历：乙肝表面抗原的结果栏仍为空白，同页体温有记录。", False),
    ("乙肝表面抗原", "合成病历：体温的结果栏仍为空白，乙肝表面抗原报告为阴性。", True),
    ("乙肝表面抗原", "合成病历：未见到尿蛋白的报告；乙肝表面抗原检测结果为阴性。", True),
    ("空腹血糖", "空腹血糖化验申请单：计划门诊采血，本页列出了上次自述数值。", False),
    ("红细胞沉降率", "检验预约表：申请项目为红细胞沉降率，尚待采血。", False),
    ("空腹血糖", "检验报告：空腹血糖 5.6 mmol/L，申请单号另附。", True),
    ("心脏超声", "出院文件清单：包含心脏超声一项。", False),
    ("心脏超声", "合成病历：心脏超声仅有检查申请，报告未收到。", False),
    ("心脏超声", "合成病历：请携带心脏超声报告，本页没有记载检查结论。", False),
    ("心脏超声", "合成病历：心脏超声未见心包积液，其他检查原件尚未调到。", True),
    ("乙肝表面抗原", "合成病历：乙肝表面抗原检测结果为阴性。", True),
    ("乙肝表面抗原", "合成病历：本次检测未检出乙肝表面抗原。", True),
    ("糖化血红蛋白", "合成病历：因未检测肌酐，另附 HbA1c 7.1%。", True),
    ("糖化血红蛋白", "合成病历：不是肌酐而是糖化血红蛋白，结果 7.4%。", True),
    ("糖化血红蛋白", "合成病历：糖化血红蛋白未检测；更正后 HbA1c 为 7.2%。", True),
    ("糖化血红蛋白", "合成病历：HbA1c 7.3%，本次肌酐无结果。", True),
    ("空腹血糖", "合成病历：空腹血糖未测，餐后血糖 9.2 mmol/L。", False),
    ("空腹血糖", "合成病历：空腹血糖 < 5.1 mmol/L，餐后血糖未测。", True),
    ("餐后2小时血糖", "合成病历：餐后 2-3 小时血糖 8.1 mmol/L。", False),
])
def test_doctor_evidence_requires_a_relevant_mention(evidence_case, indicator, original, eligible):
    (_, _, doctor, _, path, *_), fields, values, calls, *_ = evidence_case
    values["record"] = (200, bundle(doc(original, subject="TEST-A", identifier="note", version="17")))
    result = send(doctor, path + "/evidence", {
        **fields, "question": f"请核对病历里关于{indicator}的记录。",
    })
    assert result.is_success, result.text
    assert calls == ["record"]
    record = sources(result.json())["record"]
    assert record["state"] == ("available" if eligible else "empty")
    if eligible:
        citation, = record["citations"]
        assert (citation["text"], citation["reference"], citation["version"]) == (
            original, "v1:DocumentReference/note.description@17", "17",
        )
    else:
        assert record["citations"] == []
        assert original not in result.text


@pytest.mark.parametrize("original", [
    "合成自述：我把自测血糖写进了日志，没有在家测糖化血红蛋白。",
    "合成自述：糖化血红蛋白，没在家测。",
])
def test_doctor_distinguishes_a_patient_reporting_no_home_test_from_a_reading(evidence_case, original):
    (_, _, doctor, _, path, *_), fields, values, calls, *_ = evidence_case
    values["followup"] = (200, bundle(followup(original, subject="TEST-A")))
    status = send(doctor, path + "/evidence", {
        **fields, "question": "随访问卷里有没有说她在家测过糖化血红蛋白？",
    })
    assert status.is_success, status.text
    citation, = sources(status.json())["followup"]["citations"]
    assert (citation["text"], citation["label"], citation["version"]) == (original, "随访记录 · 患者自述", "2")

    reading = send(doctor, path + "/evidence", {
        **fields, "question": "随访问卷里的糖化血红蛋白原值是多少？",
    })
    assert reading.is_success, reading.text
    assert sources(reading.json())["followup"] == {"kind": "followup", "state": "empty", "citations": []}
    assert original not in reading.text
    assert calls == ["followup", "followup"]


def test_two_directory_or_missing_mentions_do_not_displace_the_actual_result(evidence_case):
    (_, _, doctor, _, path, *_), fields, values, calls, *_ = evidence_case
    original = "合成检验：尿白蛋白定性为阴性。"
    rows = [
        ("z-index", "索引写着尿白蛋白仅在目录中占位。"),
        ("y-absent", "没有查到尿白蛋白的检验结果。"),
        ("finding", original),
    ]
    values["record"] = (200, bundle(*(doc(text, subject="TEST-A", identifier=rid, version="9") for rid, text in rows)))
    response = send(doctor, path + "/evidence", {**fields, "question": "病历里关于尿白蛋白的记录。"})
    assert response.is_success and calls == ["record"]
    [citation] = sources(response.json())["record"]["citations"]
    assert (citation["text"], citation["reference"]) == (original, "v1:DocumentReference/finding.description@9")


@pytest.mark.parametrize(("indicator", "field", "recorded", "unreported"), [
    ("空腹血糖", "原始数值", "空腹静脉血糖 ＜ ５．２０ mmol/L。", "空腹血糖：复查拟于次晨完成。"),
    ("血清镁", "实际读数", "血清镁，结果为 0.62 mmol/L。", "血清镁 1 次，本周已缴费。"),
    ("血清镁", "实际读数", "血清镁：0.62 mmol/L；血钾未检。", "血清镁，血钾 3.2 mmol/L。"),
    ("尿亚硝酸盐", "检测结果", "尿亚硝酸盐检测为阴性。", "尿亚硝酸盐，尿白细胞阳性。"),
    ("尿亚硝酸盐", "检验结论", "本次检测未检出尿亚硝酸盐。", "尿亚硝酸盐，已领取检验报告。"),
    ("胸部超声", "检查结论", "胸部超声：未见明显胸腔积液。", "胸部超声：未见本次检验报告。"),
])
def test_result_requests_require_a_finding_linked_to_the_indicator(evidence_case, indicator, field, recorded, unreported):
    (_, _, doctor, _, path, *_), fields, values, calls, *_ = evidence_case
    decoy = doc(unreported, subject="TEST-A", identifier="z-unreported", version="4")
    real = doc(recorded, subject="TEST-A", identifier="finding", version="11")
    question = f"请核对出院病历里关于{indicator}的{field}。"

    # The most recent matching name can lack a finding. Check both a mixed
    # result set and a completed source read with nothing eligible.
    for row, expected in (([real], "available"), ([], "empty")):
        values["record"] = (200, bundle(decoy, *row))
        response = send(doctor, path + "/evidence", {**fields, "question": question})
        assert response.is_success, response.text
        lane = sources(response.json())["record"]
        assert lane["state"] == expected and unreported not in response.text
        assert [(quote["text"], quote["reference"]) for quote in lane["citations"]] == (
            [(recorded, "v1:DocumentReference/finding.description@11")] if row else []
        )
    assert calls == ["record", "record"]


def test_explicit_followup_result_preserves_structured_quantity_and_source(evidence_case):
    (_, _, doctor, _, path, *_), fields, values, calls, *_ = evidence_case
    form = followup(subject="TEST-A")
    form["resource"]["item"] = [
        {"linkId": "fasting", "text": "空腹血糖",
         "answer": [{"valueQuantity": {"value": 6.4, "comparator": "<=", "unit": "mmol/L"}}]},
        {"linkId": "after-meal", "text": "餐后血糖",
         "answer": [{"valueQuantity": {"value": 9.3, "unit": "mmol/L"}}]},
    ]
    values["followup"] = (200, bundle(form))
    result = send(doctor, path + "/evidence", {
        **fields, "question": "请核对随访问卷里关于空腹血糖的检查结果，把读数和出处给我。",
    })
    assert result.is_success, result.text
    assert calls == ["followup"]
    [quote] = sources(result.json())["followup"]["citations"]
    assert quote["reference"] == "v1:QuestionnaireResponse/call-a.item[0].answer[0].valueQuantity@2"
    assert quote["text"] == "空腹血糖：<=6.4 mmol/L"


@pytest.mark.parametrize("separation", ["：", "，"])
def test_questionnaire_heading_with_report_not_received_preserves_other_findings(evidence_case, separation):
    (_, _, doctor, _, path, *_), fields, values, calls, *_ = evidence_case
    negative = "甲型流感抗原：阴性（-）。"
    unavailable = f"甲型流感抗原{separation}复诊时还没有拿到报告；呼气峰流速：308.5 L/min。"
    pending = followup(unavailable, subject="TEST-A", identifier="pending-report")
    # The display label can be included in a free-text answer. The locator
    # still points to the original answer rather than to the form's item label.
    pending["resource"]["item"][0]["text"] = "甲型流感抗原"
    pending["resource"]["meta"]["versionId"] = "9"
    finding = followup(negative, subject="TEST-A", identifier="finding")
    finding["resource"]["meta"]["versionId"] = "4"
    values["followup"] = (200, bundle(pending, finding))

    result = send(doctor, path + "/evidence", {
        **fields, "question": "请核对院内随访问卷里关于甲型流感抗原的原文。",
    })
    assert result.is_success, result.text
    [quote] = sources(result.json())["followup"]["citations"]
    assert (quote["text"], quote["reference"]) == (
        negative, "v1:QuestionnaireResponse/finding.item[0].answer[0].valueString@4",
    )

    receipt = followup("甲型流感抗原：报告已交患者。", subject="TEST-A", identifier="receipt")
    values["followup"] = (200, bundle(pending, finding, receipt))
    result = send(doctor, path + "/evidence", {
        **fields, "question": "请核对院内随访问卷里关于甲型流感抗原的结果，给实际写的阴性或阳性和出处。",
    })
    assert result.is_success, result.text
    assert [quote["text"] for quote in sources(result.json())["followup"]["citations"]] == [negative]

    other = send(doctor, path + "/evidence", {
        **fields, "question": "请核对院内随访问卷里关于呼气峰流速的读数。",
    })
    assert other.is_success, other.text
    [quote] = sources(other.json())["followup"]["citations"]
    assert (quote["text"], quote["reference"]) == (
        unavailable, "v1:QuestionnaireResponse/pending-report.item[0].answer[0].valueString@9",
    )
    assert calls == ["followup", "followup", "followup"]


@pytest.mark.parametrize("measurement", [False, True])
def test_numeric_literal_cannot_match_the_end_of_a_longer_number(measurement):
    actual = "8小时尿钙：2.11 mmol。"
    records = extract_bundle(bundle(
        doc("48小时尿钙：7.40 mmol。", identifier="longer"),
        doc("1.8小时尿钙：0.33 mmol。", identifier="decimal"),
        doc(actual, identifier="actual"),
    ), "A", "record")
    assert [row["text"] for row in match_clinical(records, None, "8小时尿钙", measurement=measurement)] == [actual]


def test_repeat_result_request_filters_title_only_rows_from_a_refreshed_version(evidence_case):
    (_, _, doctor, _, path, *_), fields, values, calls, *_ = evidence_case
    heading = "合成出院摘要：糖化血红蛋白报告请到检验窗口领取。"
    values["record"] = (200, bundle(doc(heading, subject="TEST-A", version="10")))
    original = send(doctor, path + "/evidence", {
        **fields, "question": "请查出院病历里关于糖化血红蛋白的原文。",
    })
    assert original.is_success, original.text
    assert sources(original.json())["record"]["citations"][0]["text"] == heading

    measured = "合成出院病历：糖化血红蛋白为 6.47%。"
    values["record"] = (200, bundle(
        doc(heading, subject="TEST-A", identifier="z-heading", version="11"),
        doc(measured, subject="TEST-A", version="11"),
    ))
    refreshed = send(doctor, path + "/evidence", {
        **fields, "question": "再查病历里的糖化血红蛋白，给实际数值和出处。",
        "continuation": original.json()["continuation"],
    })
    assert refreshed.is_success, refreshed.text
    [quote] = sources(refreshed.json())["record"]["citations"]
    assert quote["reference"] == "v1:DocumentReference/chart-a.description@11" and quote["text"] == measured
    assert calls == ["record", "record"]
