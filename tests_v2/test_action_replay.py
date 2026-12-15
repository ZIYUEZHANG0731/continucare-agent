"""HTTP action recovery tests use a synthetic endpoint double and no external network."""

import json

import pytest

from benchmarks.hospital.action_replay import (
    ACTION_REVIEW,
    INTERPRET,
    NEXT,
    RELATION,
    Reader,
    run,
)
from benchmarks.hospital.timeline_live import PROMPT
from continucare_v2.alignment import CompatibleFocus


class Synthetic(CompatibleFocus):
    recent = "supported"
    combined = "supported"

    def complete_json(self, prompt, observations, *, timeout) -> dict[str, object]:
        assert isinstance(observations, dict)
        if prompt == PROMPT:
            return {"tool": next(iter(observations["required"]), "finish")}
        if prompt == INTERPRET:
            return {"intent": "requirements"}
        if prompt == NEXT:
            return {"action": "earlier"}
        assert prompt in (ACTION_REVIEW, RELATION)
        return {"decision": self.recent if len(observations["replies"]) == 2 else self.combined}


@pytest.mark.parametrize("raw", ["supported", "unsupported", "uncertain"])
def test_replay_distinguishes_raw_decisions_from_local_checks(monkeypatch, raw):
    monkeypatch.setattr(Synthetic, "recent", raw)
    result = run(Synthetic("http://127.0.0.1:1", "synthetic", ""))
    assert result["passed"], result
    assert result["states"] == ["observing", "candidate", "verified", "active", "paused", "paused"]
    counts = result["counts"]
    assert counts["recent_raw_" + raw] == 9
    assert counts.get("recent_false_support_blocked", 0) == (9 if raw == "supported" else 0)
    assert result["recent_raw_all_correct"] is (raw == "unsupported")
    assert counts["recent_final_unsupported" if raw == "unsupported" else "recent_final_uncertain"] == 9
    assert counts["yes"] == 4 and counts["no"] == 1
    assert counts["manual_offers"] == 4 and counts["automatic"] == 2
    assert counts["action_raw_earlier"] == 6 and counts["combined_raw_supported"] == 5
    assert "身份证" not in json.dumps(result, ensure_ascii=False)


def test_failed_joint_read_cannot_be_counted_as_a_success(monkeypatch):
    monkeypatch.setattr(Synthetic, "combined", "uncertain")
    result = run(Synthetic("http://127.0.0.1:1", "synthetic", ""))
    assert not result["passed"] and not result["states"]
    assert result["error"] == "unsupported_recovery"


def test_unexpected_prompts_and_text_never_reach_the_endpoint():
    reader = Reader(Synthetic("http://127.0.0.1:1", "synthetic", ""))
    for prompt, data in [
        (INTERPRET, {"documents": ["身份证"], "clauses": [["carry"]]}),
        (NEXT, {**reader.inputs()["recent"], "text": "一楼有饮水机。"}),
        (RELATION + "extra", reader.inputs()["combined"]),
    ]:
        with pytest.raises(ValueError):
            reader.complete_json(prompt, data, timeout=1)
    assert not reader.calls and reader.rejected == 3
