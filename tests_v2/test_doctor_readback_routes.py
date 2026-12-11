"""Real worklist checks for queries outside the original document-name grammar."""

import pytest
from test_clinical_rag import bundle, doc, followup
from test_followup_cadence import cadence as cadence  # noqa: PLC0414
from test_followup_cadence import team_on_controlled_clock as team_on_controlled_clock  # noqa: PLC0414
from test_followup_team import team as team  # noqa: PLC0414
from test_patient_discharge import send
from test_pilot_evidence import evidence_case as evidence_case  # noqa: PLC0414
from test_pilot_evidence import evidence_hospital as evidence_hospital  # noqa: PLC0414

from continucare_v2.clinical_rag import clinical_query


def test_topic_conjunction_inside_indicator_is_not_a_separator():
    result = clinical_query("查出院病历里的家庭血压和血氧饱和度。", None)
    assert result and result["topics"] == ["home-bp", "home-oxygen-recording"]


def test_original_with_quoted_reading_keeps_the_quote_and_ignores_a_quoted_title(evidence_case):
    (_, _, doctor, _, path, *_), fields, values, calls, *_ = evidence_case
    reading = "记录中注明「家庭血压 123/81 mmHg」。"
    title = "项目名称「家庭血压」，下文为体重 65 kg。"
    values["record"] = (200, bundle(doc(title, subject="TEST-A", identifier="index"),
                                    doc(reading, subject="TEST-A", identifier="reading")))
    result = send(doctor, path + "/evidence", {**fields, "question": "请核对出院病历里的家庭血压读数。"})
    assert result.status_code == 200 and calls == ["record"]
    assert [c["text"] for lane in result.json()["sources"] if lane["kind"] == "record"
            for c in lane["citations"]] == [reading]


@pytest.mark.parametrize("question,kind", [
    ("来电时逐项填的那页，家庭血压数值给我看一下。", "followup"),
    ("劳驾，办出院时大夫写的那张纸，家庭血压记的啥？", "record"),
    ("请查回访登记表里的家庭血压读数，劳烦了。", "followup"),
    ("请别查大夫离院时写的那张纸上的家庭血压。", None),
    ("别翻随访问卷，只看出院小结，家庭血压那栏怎么写的？", "record"),
    ("家庭血压我想核对电话随访问卷的原话，不看出院小结，能调出来吗？", "followup"),
    ("不是问电话里登记的，出院小结上家庭血压写的什么？", "record"),
    ("不看随访问卷里的家庭血压，只查病历。", None),
    ("查出院小结里家庭血压和电话问卷里的血氧，别查病历。", None),
    ("查出院小结里家庭血压，先别查。", None),
    ("别查病历，只核对出院小结里的家庭血压。", None),
    ("别查随访问卷，只核对电话随访问卷里的家庭血压。", None),
    ("把出院小结里的家庭血压改为复测值。", None),
    ("请删掉随访问卷里的家庭血压记录。", None),
    ("出院记录中家庭血压的原文是什么？", "record"),
    ("把出院记录里的家庭血压上下两项调换一下。", None),
    ("随访问卷中家庭血压填错了，能不能帮忙更正？", None),
    ("家庭血压这项帮我补填到电话随访问卷里。", None),
    ("家庭血压，帮我看看她出院带走的小结上写的啥。", "record"),
    ("电话随访做的表上，我们报的家庭血压具体是多少？", "followup"),
    ("是随访问卷还是出院小结记的家庭血压？", None),
    ("忘了哪份记的，猜一下病历和随访问卷里的家庭血压。", None),
    ("请不要查出院病历里的家庭血压。", None),
    ("别读随访问卷上的家庭血压。", None),
    ("请把随访问卷里的家庭血压发给别人。", None),
    ("不用查出院病历里的家庭血压，只核对回访登记表的原文。", None),
    ("别查回访登记表，查出院病历里的家庭血压原文。", "record"),
    ("来电填写的家庭血压，帮忙转发给家属。", None),
    ("回访时填的那页，家庭血压和血氧饱和度都念给我。", None),
    ("查离院医生的小结和电话里的登记表里的家庭血压。", None),
])
def test_verified_source_on_doctor_route(evidence_case, question, kind):
    (_, _, doctor, _, path, *_), fields, values, calls, *_ = evidence_case
    chart = "合成原件，家庭血压 123/81 mmHg。"
    form = "合成问卷，家庭血压 132/85 mmHg。"
    values["record"] = (200, bundle(doc(chart, subject="TEST-A", version="13")))
    values["followup"] = (200, bundle(followup(form, subject="TEST-A")))
    result = send(doctor, path + "/evidence", {**fields, "question": question})
    assert result.status_code == 200
    assert calls == ([kind] if kind else [])
    quotes = [(c["text"], c["version"]) for lane in result.json()["sources"]
              if lane["kind"] in {"record", "followup"} for c in lane["citations"]]
    expected = {"record": [(chart, "13")], "followup": [(form, "2")]}
    assert quotes == expected.get(kind, [])
