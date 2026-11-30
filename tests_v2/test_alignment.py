from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from uuid import uuid4

import pytest
from starlette.testclient import TestClient

from continucare_v2.alignment import CompatibleFocus, compare, source_lines
from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore, local_day

ORIGIN = "http://127.0.0.1:8793"
PLAN_DAY = local_day() + timedelta(days=11)
NEXT_DAY = PLAN_DAY + timedelta(days=7)
PLAN = f"复诊日期：{PLAN_DAY.isoformat()}\n报到时间：09:00\n到诊地点：西区门诊二楼"
NEW = f"复诊日期：{NEXT_DAY.isoformat()}\n报到时间：14:30\n到诊地点：西区门诊二楼\nPRIVATE-LINE-DO-NOT-SHARE"


class Focus:
    def __init__(self, result):
        self.requests = []
        self.result = result

    def choose(self, observations):
        self.requests.append(observations)
        return self.result


def post(client, path, payload):
    return client.post(path, json=payload, headers={"Origin": ORIGIN})


def issue(staff):
    result = post(staff, "/api/visits", {
        "label": "对照核验", "kind": "check-appointment",
        "appointment": PLAN_DAY.isoformat(),
        "instruction": PLAN, "provenance": "签发源 A", "contact": "协调员现场渠道",
        "request_id": uuid4().hex,
    })
    assert result.status_code == 201, result.text
    return result.json()


def prep(patient, path, **changes):
    return post(patient, path + "/prepare", {
        "revision": "1", "title": "新预约通知", "date": "2026-11-27", "transcript": NEW,
        "request_id": uuid4().hex, **changes,
    })


@pytest.fixture
def clinic(tmp_path):
    file = tmp_path / "clinic.sqlite"
    db = PilotStore(file)
    _, staff_key = db.coordinator("核验协调员")
    _, other_key = db.coordinator("其他协调员")
    return file, staff_key, other_key


def test_comparison_is_extractive_and_provider_only_sees_facet_codes():
    model = Focus(1)
    result = compare(PLAN, NEW, model)
    assert result["focus"] == 1
    assert [entry["field"] for entry in result["differences"]] == ["date", "time"]
    assert model.requests == [[{"candidate": 0, "field": "date"}, {"candidate": 1, "field": "time"}]]
    assert result["differences"][0]["incoming"]["quote"] == source_lines(NEW)[0]
    assert compare(PLAN, NEW, Focus(True))["method"] == "fallback"
    assert compare(PLAN, NEW, Focus({"candidate": 1}))["focus"] == 0
    assert not compare(
        "日期：2026-11-27\n用药剂量：09:00", "日期：2026-11-29\n用药剂量：08:00",
    )["differences"]
    assert not compare("报到时间：09:00\n报到时间：10:00", "报到时间：08:00")["differences"]
    assert not compare("复诊日期：12月08日", "复诊日期：2026年12月08日")["differences"]
    assert not compare("复诊日期：2026年02月30日", "复诊日期：2026年02月28日")["differences"]


def test_remote_adapter_has_explicit_endpoint_and_no_cleartext_remote():
    with pytest.raises(ValueError):
        CompatibleFocus("http://provider.invalid/v1", "model")
    with pytest.raises(ValueError):
        CompatibleFocus("https://user:pass@provider.invalid/v1", "model")
    with pytest.raises(ValueError):
        CompatibleFocus("https://provider.invalid/v1?key=example", "model")
    assert "local-test-key" not in repr(CompatibleFocus("http://127.0.0.1:11440/v1", "model", "local-test-key"))


def test_material_stays_private_and_human_can_sign_updated_plan(clinic):
    file, staff_key, other_key = clinic
    model = Focus(0)
    app = create_pilot_app(file, origin=ORIGIN, focus=model)
    with TestClient(app, base_url=ORIGIN) as staff, TestClient(app, base_url=ORIGIN) as patient, TestClient(
        app, base_url=ORIGIN,
    ) as stranger:
        assert staff.get("/api/studio").status_code == 401
        assert post(staff, "/api/login", {"code": staff_key}).status_code == 200
        assert post(stranger, "/api/login", {"code": other_key}).status_code == 200
        case = issue(staff)
        path = "/api/studio/" + case["id"]
        assert post(patient, "/api/login", {"code": case["access_code"]}).status_code == 200
        assert stranger.get(path).status_code == 404
        req = uuid4().hex
        created = prep(patient, path, request_id=req)
        assert created.status_code == 201, created.text
        draft = created.json()["id"]
        assert prep(patient, path, request_id=req).json()["id"] == draft
        assert len(model.requests) == 1
        assert prep(patient, path, request_id=req, title="其他文档").status_code == 409
        assert staff.get(path).json()["drafts"] == []
        assert prep(staff, path).status_code == 403
        thread = path + "/" + draft
        answer = {"version": "1", "response": "人工说明", "basis": "门诊台账", "request_id": uuid4().hex}
        assert post(staff, thread + "/keep", answer).status_code == 404
        share = {
            "version": "0", "before": "0", "after": "0", "question": "哪天复诊？", "request_id": uuid4().hex,
            "recipient": patient.get(path).json()["recipient"],
        }
        urgent = post(patient, thread + "/share", {**share, "question": "胸痛喘不过气怎么办？"})
        assert urgent.json()["notice"]
        assert post(patient, thread + "/share", {**share, "after": "999"}).status_code == 400
        assert post(patient, thread + "/share", share).status_code == 200
        assert post(patient, thread + "/share", share).status_code == 200

        visible = staff.get(path)
        assert "PRIVATE-LINE" not in visible.text
        assert "transcript" not in visible.json()["drafts"][0]
        row = visible.json()["drafts"][0]
        assert row["state"] == "waiting"
        assert row["events"][0]["record"]["after"] == f"复诊日期：{NEXT_DAY.isoformat()}"
        assert post(patient, thread + "/keep", answer).status_code == 403
        new_plan = {
            **answer, "instruction": f"复诊日期：{NEXT_DAY.isoformat()}\n报到时间：14:30",
            "appointment": NEXT_DAY.isoformat(),
        }
        assert post(staff, thread + "/update", new_plan).status_code == 200
        assert post(staff, thread + "/update", new_plan).status_code == 200
        current = patient.get(path).json()
        assert current["plan"]["revision"] == 2
        assert current["drafts"][0]["state"] == "answered"
        assert current["drafts"][0]["baseline"]["text"] == PLAN
        assert current["drafts"][0]["events"][-1]["actor"] == "核验协调员"
        assert post(patient, thread + "/seen", {"version": "2", "request_id": uuid4().hex}).status_code == 200
        assert patient.get(path).json()["drafts"][0]["state"] == "closed"


def test_concurrent_plan_edit_cannot_save_old_comparison(clinic):
    file, staff_key, _ = clinic
    entered, release = Event(), Event()

    class Slow:
        def choose(self, _observations):
            entered.set()
            assert release.wait(4)
            return 0

    app = create_pilot_app(file, origin=ORIGIN, focus=Slow())
    with TestClient(app, base_url=ORIGIN) as staff, TestClient(app, base_url=ORIGIN) as patient, ThreadPoolExecutor() as pool:
        assert post(staff, "/api/login", {"code": staff_key}).status_code == 200
        case = issue(staff)
        path = "/api/studio/" + case["id"]
        assert post(patient, "/api/login", {"code": case["access_code"]}).status_code == 200
        pending = pool.submit(prep, patient, path)
        try:
            assert entered.wait(2)
            assert post(staff, "/api/visits/" + case["id"] + "/cancel", {"revision": "1"}).status_code == 200
        finally:
            release.set()
        assert pending.result().status_code == 409
        assert patient.get(path).json()["drafts"] == []
