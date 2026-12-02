import json

import pytest

from continucare_v2.previsit_rehearsal import (
    ACCEPTANCE,
    assess,
    reflect,
    rehearse,
    replay,
)
from continucare_v2.previsit_skill import (
    PAPER_PROMPTS,
    RELEASED_SKILL,
    checked_fields,
    load_previsit_skill,
)


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def rehearsal(tmp_path_factory):
    output = tmp_path_factory.mktemp("evolution") / "run"
    result = rehearse(output)
    return output, result


def test_discovery_derives_reviewable_candidate_from_anonymous_outcomes(rehearsal):
    output, _ = rehearsal
    discovery = read(output / "discovery.json")
    assert all(set(row) == {"case", "paper_present", "actions", "submit_status", "outcome"} for row in discovery)
    reflection = read(output / "reflection.json")
    assert reflection["failed_cases"] == ["title-alone", "date-alone", "excerpt-alone"]
    assert reflection["decision"] == "propose" and reflection["consistent_rules"] == 1
    assert read(output / "candidate.json")["gate"] == "pending"
    with pytest.raises(ValueError, match="验收状态"):
        load_previsit_skill(output / "candidate.json")
    assert load_previsit_skill(output / "approved.json") == tuple(PAPER_PROMPTS)
    assert read(output / "approved.json") == read(RELEASED_SKILL)


def test_no_target_failure_or_unrelated_failure_yields_no_candidate(rehearsal):
    output, _ = rehearsal
    traces = read(output / "discovery.json")
    for row in traces:
        row["outcome"] = "submitted"
    assert reflect(traces)[1] == ()
    traces[1]["outcome"] = "unexpected_response"
    traces[2]["outcome"] = "paper_incomplete"
    assert reflect(traces)[0]["decision"] == "abstain"
    with pytest.raises(ValueError):
        reflect(traces[1:])


def test_gate_compares_held_cases_with_rollback_and_rejects_an_incomplete_rule(rehearsal):
    output, result = rehearsal
    assert (result["baseline_passed"], result["candidate_passed"], result["total"]) == (3, 7, 7)
    assert result["gate"] == "passed" and result["regressed"] == []
    comparison = read(output / "comparison.json")
    restored = replay(ACCEPTANCE, load_previsit_skill(None))
    assert restored == comparison["baseline"]
    trial = replay(ACCEPTANCE, ("paper_title", "paper_date"))
    verdict = assess(restored, trial)
    assert verdict["gate"] == "rejected" and verdict["candidate_passed"] < verdict["total"]
    assert assess(restored, restored)["gate"] == "rejected"
    with pytest.raises(ValueError):
        assess(restored, comparison["candidate"][:-1])


@pytest.mark.parametrize("fields", [[], ["paper_text"], ["paper_date", "paper_title"], ["paper_title", "reason"],
                                    ["paper_title", "paper_title"], [{"unknown": True}, "paper_text"]])
def test_rule_cannot_select_unreviewed_fields_or_change_order(fields):
    with pytest.raises(ValueError):
        checked_fields(fields)


def test_release_requires_replay_digests(tmp_path):
    artifact = read(RELEASED_SKILL)
    del artifact["comparison_digest"]
    path = tmp_path / "invalid.json"
    path.write_text(json.dumps(artifact))
    with pytest.raises(ValueError, match="记录摘要"):
        load_previsit_skill(path)


def test_custom_release_binds_the_fields_to_its_replayed_evidence(rehearsal, tmp_path):
    output, _ = rehearsal
    artifact = read(output / "approved.json")
    path = tmp_path / "approved.json"
    path.write_text(json.dumps(artifact))
    with pytest.raises(ValueError, match="记录缺失"):
        load_previsit_skill(path)
    for name in ("discovery.json", "comparison.json"):
        (tmp_path / name).write_bytes((output / name).read_bytes())
    assert load_previsit_skill(path) == tuple(PAPER_PROMPTS)
    artifact["fields"] = artifact["fields"][:2]
    path.write_text(json.dumps(artifact))
    with pytest.raises(ValueError, match="证据不一致"):
        load_previsit_skill(path)
