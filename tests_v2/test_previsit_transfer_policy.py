import json
from dataclasses import replace
from uuid import uuid4

import pytest

from continucare_v2.pilot_store import PilotStore
from continucare_v2.previsit_profiles import PROFILES
from continucare_v2.previsit_transfer import TransferReview
from continucare_v2.store import WorkflowError

SOURCES = ("respiratory", "orthopedics")
TARGET = "nephrology"
RULE = {"present": ["weight_context"], "absent": ["weight_value"], "ask": "weight_value"}
NARROW_RULE = {**RULE, "absent": ["weight_value", "weight_when"]}


@pytest.fixture
def desk(tmp_path):
    store = PilotStore(tmp_path / "synthetic.sqlite")
    _, code = store.issue_staff("合成终端", "terminal")
    return TransferReview(store), store.login(code)


def record(review, specialty, present, choice="complete"):
    profile = PROFILES[specialty]
    names = {field.role: field.name for field in profile.fields}
    intake = {name: "合成内容" if role in present else "  " for role, name in names.items()}
    with review.store.tx(write=True) as db:
        review.record(db, profile, intake, names.get(choice, choice))


def teach(review, source):
    record(review, source, ["context"], "value")
    record(review, source, ["context", "value"])
    record(review, source, ["when"])


def read(review, token, target=TARGET):
    return next(item for item in review.read(token)["profiles"] if item["specialty"] == target)


def suggestions(review):
    with review.store.tx() as db:
        return review.suggestions(db, PROFILES[TARGET])


def test_held_out_target_and_both_controls_required_in_two_distinct_sources(desk):
    review, token = desk
    teach(review, TARGET)
    teach(review, SOURCES[0])
    teach(review, SOURCES[0])
    record(review, SOURCES[1], ["context"], "value")
    assert read(review, token)["state"] == "insufficient"
    record(review, SOURCES[1], ["when"])
    assert read(review, token)["rules"] == []
    record(review, SOURCES[1], ["context", "value"])
    profile = read(review, token)
    assert profile["state"] == "pending"
    assert profile["rules"] == [RULE]
    assert suggestions(review) == []
    assert "合成内容" not in json.dumps(profile, ensure_ascii=False)
    sources = profile["evidence"][0]["sources"]
    assert {s["label"]: (s["missing"], s["complete"], s["contrast"]) for s in sources} == {
        "呼吸科": (2, 2, 2), "骨科": (1, 1, 1)
    }
    assert all("exceptions" not in source for source in sources)


def test_narrow_rule_requires_two_non_target_exceptions_and_fresh_terminal_review(desk):
    review, token = desk
    for source in (*SOURCES, TARGET):
        teach(review, source)
    broad = read(review, token)
    assert review.change(token, TARGET, "enable", broad["basis"], uuid4().hex) == {"revision": 1}
    assert suggestions(review) == [RULE]

    record(review, TARGET, ["context", "when"])
    profile = read(review, token)
    assert profile["rules"] == [] and profile["history"][0]["suspended_at"]
    assert not suggestions(review)
    for _ in range(2):
        record(review, SOURCES[0], ["context", "when"])
    assert read(review, token)["rules"] == []

    record(review, SOURCES[1], ["context", "when"])
    narrow = read(review, token)
    assert narrow["state"] == "needs_review" and narrow["rules"] == [NARROW_RULE]
    assert narrow["history"][0]["policy"]["evidence"] == broad["evidence"]
    assert not suggestions(review)
    assert narrow["evidence"] == [{
        "ask": "weight_value",
        "sources": [
            {"specialty": "orthopedics", "label": "骨科", "missing": 1, "complete": 1,
             "contrast": 1, "exceptions": 1},
            {"specialty": "respiratory", "label": "呼吸科", "missing": 1, "complete": 1,
             "contrast": 1, "exceptions": 2},
        ],
    }]
    assert "合成内容" not in json.dumps(narrow, ensure_ascii=False)
    assert review.change(token, TARGET, "enable", narrow["basis"], uuid4().hex) == {"revision": 2}
    review = TransferReview(PilotStore(review.store.path))
    assert suggestions(review) == [NARROW_RULE]


@pytest.mark.parametrize("missing_control", ["positive", "filled", "contrast"])
def test_each_narrow_source_needs_all_controls(desk, missing_control):
    review, token = desk
    teach(review, SOURCES[0])
    record(review, SOURCES[0], ["context", "when"])
    for control, present, choice in (
        ("positive", ["context"], "value"),
        ("filled", ["context", "value"], "complete"),
        ("contrast", ["when"], "complete"),
        ("exception", ["context", "when"], "complete"),
    ):
        if control != missing_control:
            record(review, SOURCES[1], present, choice)
    assert read(review, token)["rules"] == []


@pytest.mark.parametrize(("specialty", "present", "choice"), [
    (TARGET, ["context", "when"], "value"),
    ("cardiology", ["context", "when"], "value"),
    (SOURCES[0], ["context"], "when"),
    (SOURCES[0], ["context", "value"], "when"),
    (SOURCES[0], ["when"], "context"),
])
def test_one_inconsistent_or_competing_vote_stops_an_enabled_narrow_rule(desk, specialty, present, choice):
    review, token = desk
    for source in SOURCES:
        teach(review, source)
        record(review, source, ["context", "when"])
    review.change(token, TARGET, "enable", read(review, token)["basis"], uuid4().hex)
    assert suggestions(review) == [NARROW_RULE]

    record(review, specialty, present, choice)
    profile = read(review, token)
    assert profile["state"] == "needs_review" and profile["rules"] == []
    assert profile["history"][0]["suspended_at"]
    assert not suggestions(review)


def test_enable_requires_current_votes_then_pause_and_retry_survive_restart(desk):
    review, token = desk
    for source in SOURCES:
        teach(review, source)
    old = read(review, token)
    record(review, SOURCES[0], ["context"], "value")
    with pytest.raises(WorkflowError) as stale:
        review.change(token, TARGET, "enable", old["basis"], uuid4().hex)
    assert stale.value.status == 409
    current = read(review, token)
    receipt = (TARGET, "enable", current["basis"], uuid4().hex)
    assert review.change(token, *receipt) == {"revision": 1}
    review = TransferReview(PilotStore(review.store.path))
    assert suggestions(review) == [RULE]
    record(review, SOURCES[0], ["context"], "value")
    enabled = read(review, token)
    assert enabled["state"] == "enabled" and suggestions(review) == [RULE]
    assert enabled["history"][0]["policy"]["evidence"] == current["evidence"]
    assert enabled["evidence"] != current["evidence"]
    assert review.change(token, TARGET, "pause", enabled["basis"], uuid4().hex) == {"revision": 2}
    assert review.change(token, *receipt) == {"revision": 1}
    assert read(review, token)["state"] == "paused" and suggestions(review) == []


@pytest.mark.parametrize("conflict", [TARGET, SOURCES[0], "cardiology"])
def test_one_conflicting_vote_stops_an_enabled_rule(desk, conflict):
    review, token = desk
    for source in SOURCES:
        teach(review, source)
    review.change(token, TARGET, "enable", read(review, token)["basis"], uuid4().hex)
    record(review, conflict, ["context", "when"])
    profile = read(review, token)
    assert profile["state"] == "needs_review"
    assert profile["rules"] == [] and suggestions(review) == []
    with pytest.raises(WorkflowError) as blocked:
        review.change(token, TARGET, "enable", profile["basis"], uuid4().hex)
    assert blocked.value.status == 409


def teach_single_relation_with_context_and_time(review):
    for source in SOURCES:
        record(review, source, ["context", "when"], "value")
        record(review, source, ["context", "value", "when"])
        record(review, source, ["when"])


def add_competing_request(review):
    for source in SOURCES:
        record(review, source, ["context", "value"], "when")
        record(review, source, ["value"])


def test_target_vote_cannot_resolve_ambiguity_among_sources(desk):
    review, token = desk
    teach_single_relation_with_context_and_time(review)
    add_competing_request(review)
    assert read(review, token)["rules"] == []
    record(review, TARGET, ["context"], "value")
    assert read(review, token)["rules"] == []


def test_two_source_singleton_controls_recover_both_specific_prompts(desk):
    review, token = desk
    teach_single_relation_with_context_and_time(review)
    review.change(token, TARGET, "enable", read(review, token)["basis"], uuid4().hex)
    assert suggestions(review) == [RULE]

    add_competing_request(review)
    record(review, SOURCES[0], ["context"])
    record(review, TARGET, ["context"])
    assert read(review, token)["rules"] == [] and suggestions(review) == []

    record(review, SOURCES[1], ["context"])
    profile = read(review, token)
    assert profile["state"] == "needs_review" and profile["history"][0]["suspended_at"]
    assert {
        rule["ask"]: (set(rule["present"]), rule["absent"])
        for rule in profile["rules"]
    } == {
        "weight_value": ({"weight_when", "weight_context"}, ["weight_value"]),
        "weight_when": ({"weight_value", "weight_context"}, ["weight_when"]),
    }
    for row in profile["evidence"]:
        controls = set(next(rule["present"] for rule in profile["rules"] if rule["ask"] == row["ask"]))
        assert {source["specialty"] for source in row["sources"]} == set(SOURCES)
        for source in row["sources"]:
            assert (source["missing"], source["complete"], source["contrast"]) == (1, 1, 2)
            assert source["singleton_contrasts"] == dict.fromkeys(controls, 1)
    assert "合成内容" not in json.dumps(profile, ensure_ascii=False)
    assert suggestions(review) == []

    review.change(token, TARGET, "enable", profile["basis"], uuid4().hex)
    assert suggestions(review) == profile["rules"]
    record(review, TARGET, ["context", "when"])
    revised = read(review, token)
    assert revised["state"] == "needs_review" and revised["history"][0]["suspended_at"]
    assert [rule["ask"] for rule in revised["rules"]] == ["weight_when"]
    assert suggestions(review) == []
    review.change(token, TARGET, "enable", revised["basis"], uuid4().hex)
    assert suggestions(review) == revised["rules"]


@pytest.mark.parametrize("omitted", ["pair", "first_singleton", "second_singleton", "filled"])
def test_specific_prompt_needs_each_control_in_each_source(desk, omitted):
    review, token = desk
    for source in SOURCES:
        for key, present, choice in (
            ("pair", ["when", "context"], "value"),
            ("first_singleton", ["when"], "complete"),
            ("second_singleton", ["context"], "complete"),
            ("filled", ["value", "when", "context"], "complete"),
        ):
            if source == SOURCES[0] or key != omitted:
                record(review, source, present, choice)
    record(review, TARGET, ["when", "context"], "value")
    record(review, TARGET, ["when"])
    record(review, TARGET, ["context"])
    record(review, TARGET, ["value", "when", "context"])
    assert read(review, token)["rules"] == []


def test_specific_prompt_cannot_use_a_disputed_singleton_control(desk):
    review, token = desk
    teach_single_relation_with_context_and_time(review)
    for source in SOURCES:
        record(review, source, ["context"])
    assert [rule["ask"] for rule in read(review, token)["rules"]] == ["weight_value"]

    record(review, "cardiology", ["when"], "context")
    assert read(review, token)["rules"] == []


def test_rule_returning_after_conflict_stays_off_until_another_review(desk):
    review, token = desk
    teach_single_relation_with_context_and_time(review)
    review.change(token, TARGET, "enable", read(review, token)["basis"], uuid4().hex)
    assert suggestions(review) == [RULE]
    add_competing_request(review)
    assert not suggestions(review)
    record(review, SOURCES[1], ["context"], "value")
    restarted = TransferReview(PilotStore(review.store.path))
    profile = read(restarted, token)
    assert profile["rules"] == [RULE] and profile["state"] == "needs_review"
    assert not suggestions(restarted)
    assert profile["history"][0]["suspended_at"]
    restarted.change(token, TARGET, "enable", profile["basis"], uuid4().hex)
    assert suggestions(restarted) == [RULE]


def test_new_source_version_does_not_inherit_old_votes(desk, monkeypatch):
    review, token = desk
    for source in SOURCES:
        teach(review, source)
    current = read(review, token)
    review.change(token, TARGET, "enable", current["basis"], uuid4().hex)
    monkeypatch.setitem(PROFILES, SOURCES[0], replace(PROFILES[SOURCES[0]], version=2))
    assert read(review, token)["rules"] == [] and suggestions(review) == []
    teach(review, SOURCES[0])
    updated = read(review, token)
    assert updated["rules"] == [RULE] and updated["state"] == "needs_review"
    assert suggestions(review) == []


@pytest.mark.parametrize("present,choice", [(["when"], "context"), (["context", "value"], "when")])
def test_disputed_positive_or_negative_control_is_not_clean_evidence(desk, present, choice):
    review, token = desk
    for source in SOURCES:
        teach(review, source)
    record(review, SOURCES[0], present, choice)
    assert read(review, token)["rules"] == []


def test_decision_receipt_is_bound_to_actor_specialty_and_snapshot(desk, tmp_path):
    review, token = desk
    for source in SOURCES:
        teach(review, source)
    current = read(review, token)
    receipt = (TARGET, "enable", current["basis"], uuid4().hex)
    assert review.change(token, *receipt) == {"revision": 1}
    _, key = review.store.issue_staff("合成备用终端", "terminal")
    other = review.store.login(key)
    with pytest.raises(WorkflowError) as wrong_actor:
        review.change(other, *receipt)
    assert wrong_actor.value.status == 409
    with pytest.raises(WorkflowError) as wrong_target:
        review.change(token, "cardiology", *receipt[1:])
    assert wrong_target.value.status == 409
    path = tmp_path / "copy.sqlite"
    review.store.backup(path)
    copy = TransferReview(PilotStore(path))
    restored = copy.store.login(copy.store.rotate_coordinator(review.store.session_account(token)))
    assert read(copy, restored)["rules"] == []
    for source in SOURCES:
        teach(copy, source)
    assert read(copy, restored)["state"] == "needs_review"
    assert not suggestions(copy) and suggestions(review) == [RULE]
    with pytest.raises(WorkflowError) as wrong_snapshot:
        copy.change(restored, *receipt)
    assert wrong_snapshot.value.status == 409
    assert copy.change(restored, TARGET, "enable", read(copy, restored)["basis"], uuid4().hex) == {"revision": 2}
    assert suggestions(copy) == [RULE]
