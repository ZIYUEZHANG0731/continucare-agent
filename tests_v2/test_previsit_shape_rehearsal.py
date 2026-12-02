import json
from datetime import timedelta
from itertools import combinations
from uuid import uuid4

import pytest
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server
from test_previsit_prompt_review import URL, client, command, login

from continucare_v2.pilot_previsit_review import PaperPromptReview
from continucare_v2.pilot_store import PilotStore, local_day
from continucare_v2.previsit_adaptive import discover, fields, profile_counts
from continucare_v2.previsit_rehearsal import PAPER, _command
from continucare_v2.previsit_skill import RELEASED_SKILL, read_previsit_record


def test_same_shape_replays_permissions_and_restore_preserve_counts(tmp_path):
    path = tmp_path / "ward.sqlite"
    store = PilotStore(path)
    _, admin_key = store.issue_staff("合成终端", "terminal")
    _, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse, nurse_key = store.issue_staff("合成护士", "nurse")
    plan = {"kind": "check-appointment", "label": "合成病例", "appointment": (local_day() + timedelta(days=3)).isoformat(),
            "instruction": "合成复诊安排", "contact": "合成科室", "provenance": "合成资料"}
    visit = store.publish(store.login(doctor_key), plan, uuid4().hex, nurse=nurse)["id"]
    assert isinstance(visit, str)
    route = "/api/visits/" + visit
    core = {"reason": "合成待核问题", "changes": "如常", "daily": "如常"}
    with client(path) as staff, client(path) as patient:
        login(staff, doctor_key)
        assignment = staff.get(route).json()["reply_draft_scope"]
        route += "/previsit"
        _command(staff, route, "start", staff.get(route).json(), {"assignment": assignment, "confirmed": "1"}).raise_for_status()
        invitation = store.release_invitation(store.login(nurse_key), visit, 1, uuid4().hex)
        assert isinstance(invitation, str)
        patient.post("/api/invite", json={"code": invitation}).raise_for_status()
        assert patient.get(URL).status_code == staff.get(URL).status_code == 403
        login(staff, admin_key)

        def save(data, *, repeat=False):
            state = patient.get(route).json()
            sent = _command(patient, route, "save", state, data)
            sent.raise_for_status()
            if repeat:
                another = patient.post(route + "/save", json=json.loads(sent.request.content))
                assert another.json() == sent.json()
            return patient.get(route).json()

        assert staff.get(URL).json()["profile"]["patterns"] == []
        save({"reason": "合成待核问题", "paper_text": "合成未公开摘录"})
        save({**core, "paper_title": "合成标题"}, repeat=True)
        save({**core, "paper_title": "仅修改标题的文字"})
        save({**core, "changes": "现在呼吸困难。", "paper_title": "合成标题", "paper_text": "合成未公开摘录"})
        review = staff.get(URL).json()
        assert review["profile"]["patterns"] == [{"present": ["paper_title"], "enabled_saves": 1, "disabled_saves": 0}]
        staff.post(URL, json=command(review, "pause")).raise_for_status()
        state = save({**core, "paper_date": local_day().isoformat()})
        assert _command(patient, route, "submit", state, {**core, "paper_date": local_day().isoformat()}).status_code == 400
        saved = staff.get(URL).json()["profile"]
        assert profile_counts(saved) == {1: 1, 2: 1}
        assert saved["patterns"][-1]["disabled_saves"] == 1
        wire = json.dumps(saved, ensure_ascii=False)
        assert visit not in wire and invitation not in wire and all(value not in wire for value in core.values())
        copy = tmp_path / "copy.sqlite"
        store.backup(copy)
        restored = PilotStore(copy)
        _, new_key = restored.issue_staff("合成恢复终端", "terminal")
        with client(copy) as desk:
            login(desk, new_key)
            assert desk.get(URL).json()["profile"]["patterns"] == []
        with client(path) as reopened:
            login(reopened, admin_key)
            assert reopened.get(URL).json()["profile"] == saved


@pytest.mark.parametrize("required", [(), *combinations(PAPER, 2), PAPER])
def test_active_probes_identify_each_allowed_dependency_without_reading_a_patient(required):
    def synthetic(shapes):
        output = []
        for shape in shapes:
            present = list(fields(shape))
            invalid = bool(set(present).intersection(required)) and not set(required).issubset(present)
            output.append({"case": "paper-" + str(shape), "paper_present": present, "actions": ["confirm_submission"],
                           "outcome": "paper_incomplete" if invalid else "submitted", "submit_status": 400 if invalid else 200})
        return output
    for mask in range(8):
        result = discover({mask: 13}, synthetic)
        assert result["fields"] == list(required)
        assert result["decision"] == ("compare" if required else "no_dependency")
        assert len(result["steps"]) <= 3


def test_profile_validation_and_no_evidence_are_fail_closed():
    profile = {"schema": "previsit-paper-shapes/v1", "manifest": "a" * 64, "patterns": []}
    assert not profile_counts(profile)
    assert discover({}, lambda _: pytest.fail("Must not run an empty site profile"))["decision"] == "insufficient_samples"
    for bad in ({"present": ["notes"], "enabled_saves": 1, "disabled_saves": 0},
                {"present": [], "enabled_saves": True, "disabled_saves": 0},
                {"present": [], "enabled_saves": 1, "disabled_saves": 0, "note": "合成私有字段"}):
        with pytest.raises(ValueError):
            profile_counts({**profile, "patterns": [bad]})
    assert discover({1: 1}, lambda _: [])["decision"] == "unverified_controls"


def test_mobile_terminal_download_matches_its_authorized_profile(tmp_path, browser):
    store = PilotStore(tmp_path / "download.sqlite")
    _, code = store.issue_staff("合成终端", "terminal")
    record, _ = read_previsit_record(RELEASED_SKILL)
    with store.tx(write=True) as db:
        PaperPromptReview(store, record).record_shape(db, 5)
    with voice_browser_server(store.path, None) as origin, browser.new_context(
        viewport={"width": 320, "height": 568}, accept_downloads=True,
    ) as context:
        page = context.new_page()
        page.goto(origin + "/preparation")
        page.get_by_label("访问码", exact=True).fill(code)
        page.get_by_role("button", name="进入工作区", exact=True).click()
        page.locator("#terminal-previsit-skill summary").first.click()
        page.get_by_text("本院草稿复测样本", exact=True).click()
        with page.expect_download() as download:
            page.get_by_role("button", name="导出复测字段组合").click()
        assert download.value.suggested_filename == "previsit-paper-shapes.json"
        path = tmp_path / "profile.json"
        download.value.save_as(path)
        exported = json.loads(path.read_text())
        assert exported == context.request.get(origin + URL).json()["profile"]
        assert profile_counts(exported) == {5: 1}
