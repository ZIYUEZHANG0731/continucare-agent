import json

from continucare_v2.evaluate import CASES
from continucare_v2.patient_education_bench import replay


def test_ordinary_education_and_neighboring_personal_requests_use_the_right_patient_route(tmp_path):
    missed = {"r4-process-video", "r4-process-papers", "r4-process-medicine-questions", "r4-process-symptom-log", "blind-b-05"}
    cases = [
        row for pack in ("followup_probes_spoken_holdout.json", "followup_probes_wiki_b.json")
        for row in json.loads(CASES.with_name(pack).read_text(encoding="utf-8")) if row["id"] in missed
    ]
    assert {row["id"] for row in cases} == missed
    nearby = [
        ("own-video", "麦克风已经测试过了，我的这次视频复诊几点接入？", ["personal"]),
        ("own-documents", "我的预约通知上让我带哪几份检查报告？", ["personal"]),
        ("signed-instruction", "旧病历和检查报告我都归在一起了，医生具体要求我带哪几份？", ["personal"]),
        ("symptom-now", "平时我会记症状，但我现在头晕还越来越不舒服，怎么把情况告诉护士？", ["care"]),
        ("high-fever", "今天发烧，耳朵和腋窝量出来都很高，我还在发冷，怎么把体温记给医生？", ["care"]),
        ("urgent", "平时我会记不舒服持续了多久，但我现在胸痛、喘不上气。", ["urgent"]),
        ("mixed", "怎么把旧病历和检查报告归在一起收好？我这次复诊几点去？", ["visit-papers", "personal"]),
        ("reverse", "我这次复诊几点去？视频连线前怎么测试麦克风和摄像头？", ["personal", "telehealth"]),
    ]
    for case_id, question, parts in nearby:
        cases.append({"id": case_id, "question": question, "alternatives": [], "expected": [
            {"decision": part} if part in ("personal", "care", "urgent") else {"decision": "grounded", "required": part}
            for part in parts
        ]})
    path = tmp_path / "public-and-personal.json"
    path.write_text(json.dumps(cases, ensure_ascii=False), encoding="utf-8")
    report = replay(path)
    assert [(case["id"], case["issues"]) for case in report["cases"] if case["issues"]] == []
    assert all(case["http_stages"][-1] == "guide-history" for case in report["cases"] if case["id"] in missed)
