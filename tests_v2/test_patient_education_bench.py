import json
from collections import Counter

import pytest

from continucare_v2.agent import education_urgent_notice
from continucare_v2.knowledge import RELEASE, URGENT_NOTICE, URGENT_URL
from continucare_v2.patient_education_bench import _dataset, _parts, _score, replay


def test_live_patient_http_replay_preserves_mixed_order_urgent_priority_and_history(tmp_path):
    rows = [
        {"id": "standalone", "question": "慢性肾病居家记录需要写哪些？",
         "expected": [{"decision": "grounded", "required": "ckd-followup"}], "alternatives": []},
        {"id": "mixed", "question": "慢性肾病居家记录需要写哪些？这次复诊几点到？",
         "expected": [{"decision": "grounded", "required": "ckd-followup"}, {"decision": "personal"}],
         "alternatives": []},
        {"id": "urgent", "question": "我现在胸痛，喘不上气。",
         "expected": [{"decision": "urgent"}], "alternatives": []},
        {"id": "empty-context", "question": "那张该怎么记录？",
         "expected": [{"decision": "clarify"}], "alternatives": []},
    ]
    path = tmp_path / "synthetic.json"
    path.write_text(json.dumps(rows), encoding="utf-8")
    report = replay(path)
    first, mixed, urgent, empty = report["cases"]
    assert first["http_stages"] == ["invite", "ask-plan", "guide", "guide-history"]
    assert mixed["http_stages"] == urgent["http_stages"] == ["invite", "ask-plan"]
    assert [p["channel"] for p in mixed["patient_parts"]] == ["public", "personal"]
    assert mixed["path_differences"] and not mixed["issues"]
    assert urgent["patient_reply"]["notice"] == {"text": URGENT_NOTICE, "url": URGENT_URL}
    assert empty["patient_parts"][0]["decision"] == "clarify"
    assert report["metrics"]["verified_citations"] == report["metrics"]["citation_hit_at_1"] == [2, 2]
    assert report["metrics"]["case_exact"] == [4, 4]


def test_missing_metadata_unknown_context_and_extra_parts_are_never_passing():
    row = {"id": "synthetic", "question": "已测完家庭血压该怎样记录？",
           "expected": [{"decision": "grounded", "required": "home-bp-recording"}], "alternatives": []}
    with pytest.raises(ValueError, match="no implicit history"):
        _dataset(json.dumps([{**row, "evidence_run": "requires-previous-answer"}]).encode())
    card = RELEASE.get("home-bp-recording")
    assert card
    public = card.public()
    visible = {"reference": public["id"], **public}
    del visible["version"]
    visible["url"] = "https://synthetic.invalid/unrelated"
    got = _parts({"answers": [{"citations": [visible]}, {"citations": [visible]}]})
    counts = Counter()
    issues = _score(row, got, counts)
    defect = next(item for item in issues if item["kind"] == "source_mismatch")
    assert defect["mismatched_fields"] == ["url", "version"]
    assert {"unexpected_citation", "unexpected_answer"} <= {issue["kind"] for issue in issues}
    assert counts["citations_returned"] == 2 and counts["citations_allowed"] == 1
    assert counts["verified_citations"] == 0 and counts["citation_targets_found"] == 1


@pytest.mark.parametrize("wording", [
    "刚起床突然左脸歪了。是不是等下次复诊再说？",
    "家里人倒地，怎么叫都不应，看不到正常起伏，没有正常呼吸。",
    "伤处一直流血，我用力按着也止不住。",
])
def test_current_emergency_signs_precede_education(wording):
    assert education_urgent_notice(wording) == {"text": URGENT_NOTICE, "url": URGENT_URL}


@pytest.mark.parametrize("wording", [
    "上次复健记过左脸的情况，今天写哪一栏？",
    "倒地后已经起身，现在呼吸正常，想找那天的记录。",
    "刀口之前渗了点血，现在止住了，想记录颜色。",
])
def test_recovery_and_stopped_bleeding_do_not_match_new_urgent_patterns(wording):
    assert education_urgent_notice(wording) is None
