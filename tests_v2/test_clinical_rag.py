import base64
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Event
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from starlette.testclient import TestClient
from test_handoff_review import completion, stub_api

from continucare_v2 import clinical_rag, learning
from continucare_v2.alignment import CompatibleFocus
from continucare_v2.clinical_rag import CLINICAL_RELEASE
from continucare_v2.clinical_records import extract_bundle
from continucare_v2.handoff import HospitalReader
from continucare_v2.handoff_app import create_handoff_app
from continucare_v2.handoff_bench import bundle
from continucare_v2.handoff_review import ReviewAgent
from continucare_v2.handoff_store import Ledger

HOSPITAL_QUOTE = "出院病历：糖化血红蛋白 7.1%。请在复诊时复核检查。"
FOLLOWUP_QUOTE = "患者报告：我把自测血糖写进了日志，没有在家测糖化血红蛋白。"
BP_QUOTE = "出院记录要求保留家庭血压记录。"
BP_REPORT = "我上周在家测过血压，早上的读数已记下。"
MARKER = "PRIVATE-WORKSTATION-ONLY"


def doc(text=HOSPITAL_QUOTE, *, subject="A", encounter="one", identifier="chart-a", version="5", status="current"):
    return {"resource": {
        "resourceType": "DocumentReference", "id": identifier, "status": status, "docStatus": "final",
        "subject": {"reference": f"Patient/{subject}"}, "description": text,
        "type": {"coding": [{"system": "http://loinc.org", "code": "18842-5"}]},
        "date": "2026-11-25T09:00:00+08:00", "meta": {"versionId": version},
        "context": {"encounter": [{"reference": f"Encounter/{encounter}"}]},
        "content": [{"attachment": {"url": "https://private.invalid/attachment", "title": "Never fetch"}}],
    }}


def followup(text=FOLLOWUP_QUOTE, *, subject="A", encounter="one", identifier="call-a"):
    return {"resource": {
        "resourceType": "QuestionnaireResponse", "id": identifier, "status": "completed",
        "questionnaire": "urn:continucare:followup",
        "subject": {"reference": f"Patient/{subject}"}, "source": {"reference": f"Patient/{subject}"},
        "encounter": {"reference": f"Encounter/{encounter}"}, "authored": "2026-11-26T15:00:00+08:00",
        "meta": {"versionId": "2"}, "item": [{"linkId": "report", "answer": [{"valueString": text}]}],
    }}


@pytest.fixture
def expire_pressure_reference(monkeypatch):
    card = CLINICAL_RELEASE.get("home-bp")
    expired = replace(card, review_by=card.checked_on)
    release = replace(CLINICAL_RELEASE, cards=tuple(
        expired if entry.id == card.id else entry for entry in CLINICAL_RELEASE.cards
    ))
    day = card.checked_on + timedelta(days=1)
    for module in (clinical_rag, learning):
        monkeypatch.setattr(module, "CLINICAL_RELEASE", release)
        monkeypatch.setattr(module, "today", lambda: day)
    return expired


def test_handoff_single_topic_reads_only_matching_chart_when_reference_expires(
    tmp_path, expire_pressure_reference, monkeypatch,
):
    store = tmp_path / "offline.sqlite"
    db = Ledger(store)
    run = db.start("合成病例", [("A", "合成一")], connect=False)
    [case] = db.view(run)["cases"]
    root = f"/api/runs/{run}"
    origin = "http://127.0.0.1:8797"
    with TestClient(create_handoff_app(store, port=8797, key="R" * 43), base_url=origin) as client:
        headers = {"Origin": origin}
        assert client.post("/api/login", json={"code": "R" * 43}, headers=headers).is_success
        unrelated = "合成出院病历：文书已完成归档。"
        chart = bundle(doc(BP_QUOTE), doc(unrelated, identifier="unrelated-chart"))
        assert client.post(root + "/" + case["id"] + "/clinical/record/1", json=chart, headers=headers).is_success

        def ask(question, scope=case["id"]):
            response = client.post(root + "/review", json={
                "question": question, "scope": scope, "revision": "2", "request_id": uuid4().hex,
            }, headers=headers)
            assert response.is_success, response.text
            return response.json()

        citations = ask("查一下病历里记录的家庭血压")["citations"]
        assert [(item["source_type"], item["text"]) for item in citations] == [("record", BP_QUOTE)]
        assert ask("再查一次原文", "remember")["citations"] == citations
        definition = ask("家庭血压代表什么？", "remember")
        assert definition["citations"] == [] and definition["live_checked"] is False
        assert ask("查一下病历里记录的家庭血压")["citations"] == citations
        assert ask("查出院病历里关于我的家庭血压的记录")["citations"] == citations
        assert ask("出院记录中家庭血压的原文是什么？")["citations"] == citations

        release = clinical_rag.CLINICAL_RELEASE
        monkeypatch.setattr(clinical_rag, "CLINICAL_RELEASE", replace(
            release, cards=tuple(card for card in release.cards if card.id != expire_pressure_reference.id),
        ))
        removed = ask("再查一次原文", "remember")
        assert removed["citations"] == [] and removed["live_checked"] is False
        entire_chart = ask("请展示病历原文。")["citations"]
        assert {item["text"] for item in entire_chart} == {BP_QUOTE, unrelated}


def test_handoff_grouped_clinical_read_keeps_approved_excerpts_when_reference_expires(
    tmp_path, expire_pressure_reference, monkeypatch,
):
    store = tmp_path / "offline.sqlite"
    db = Ledger(store)
    run = db.start("合成病例", [("A", "合成一")], connect=False)
    [case] = db.view(run)["cases"]
    root = f"/api/runs/{run}"
    origin = "http://127.0.0.1:8797"
    with TestClient(create_handoff_app(store, port=8797, key="R" * 43), base_url=origin) as client:
        headers = {"Origin": origin}
        assert client.post("/api/login", json={"code": "R" * 43}, headers=headers).is_success
        route = root + "/" + case["id"] + "/clinical"
        chart = bundle(doc(BP_QUOTE), doc(HOSPITAL_QUOTE, identifier="unrequested-chart"))
        questionnaire = bundle(followup(), followup(BP_REPORT, identifier="unrequested-questionnaire"))
        assert client.post(route + "/record/1", json=chart, headers=headers).is_success
        assert client.post(route + "/followup/2", json=questionnaire, headers=headers).is_success
        result = client.post(root + "/review", json={
            "question": "核对病历里的血压，随访问卷里的糖化血红蛋白，另外看医学知识。",
            "scope": case["id"], "revision": "3", "request_id": uuid4().hex,
        }, headers=headers)
        release = clinical_rag.CLINICAL_RELEASE
        monkeypatch.setattr(clinical_rag, "CLINICAL_RELEASE", replace(
            release, cards=tuple(card for card in release.cards if card.id not in {"home-bp", "a1c"}),
        ))
        removed = client.post(root + "/review", json={
            "question": "这两项再查一次", "scope": "remember", "revision": "3", "request_id": uuid4().hex,
        }, headers=headers)
    assert result.is_success, result.text
    pressure, a1c = result.json()["items"]
    assert (pressure["topic"], a1c["topic"]) == ("home-bp", "a1c")
    assert [(ref["source_type"], ref["text"]) for ref in pressure["citations"]] == [("record", BP_QUOTE)]
    assert [(ref["source_type"], ref["text"]) for ref in a1c["citations"][:1]] == [("followup", FOLLOWUP_QUOTE)]
    assert [ref["source_type"] for ref in a1c["citations"]] == ["followup", "knowledge"]
    assert expire_pressure_reference.summary not in result.text
    assert "unrequested-chart" not in result.text and "unrequested-questionnaire" not in result.text
    assert removed.is_success, removed.text
    assert removed.json()["citations"] == [] and removed.json()["live_checked"] is False


def test_live_three_source_rag_then_model_and_his_outage(tmp_path):
    data = {"doc": HOSPITAL_QUOTE, "model": True, "hospital": 200}
    requests, observations = [], []

    def hospital(method, path, payload, headers):
        url = urlsplit(path)
        assert method == "GET" and not payload and headers["Authorization"] == "Bearer fixture-his"
        assert parse_qs(url.query)["patient"] == ["Patient/A"]
        requests.append(url.path)
        if url.path.endswith("/Appointment"):
            return 200, bundle()
        if data["hospital"] != 200:
            return data["hospital"], {}
        elif url.path.endswith("/DocumentReference"):
            assert parse_qs(url.query)["type"] == ["http://loinc.org|18842-5"]
            return 200, bundle(doc(data["doc"], version="6" if data["doc"] != HOSPITAL_QUOTE else "5"))
        elif url.path.endswith("/QuestionnaireResponse"):
            assert parse_qs(url.query)["questionnaire"] == ["urn:continucare:followup"]
            return 200, bundle(followup())
        pytest.fail("Unexpected HIS request")

    def model(method, path, payload, headers):
        assert method == "POST" and path == "/v1/chat/completions"
        user = json.loads(payload["messages"][1]["content"])
        observations.append(user)
        return (200, completion(user["available_actions"][0])) if data["model"] else (503, {})

    with stub_api(hospital) as his, stub_api(model) as api:
        path = tmp_path / "evidence.sqlite"
        provider = HospitalReader(his + "/fhir", "fixture-his")
        model_client = CompatibleFocus(api + "/v1", "tester")
        db = Ledger(path, provider, clinical_cache_hours=2)
        run = db.start("慢病随访", [("A", MARKER)], connect=True)
        case = db.view(run)["cases"][0]["id"]
        agent = ReviewAgent(db, model_client)

        answer = agent.ask(run, 1, uuid4().hex, "请核对病历和随访里关于糖化血红蛋白的记录和医学依据", case)
        assert answer["mode"] == "model"
        assert [item["source_type"] for item in answer["citations"]] == ["record", "followup", "knowledge"]
        chart, report, knowledge = answer["citations"]
        assert chart["reference"] == "v1:DocumentReference/chart-a.description@5" and chart["text"] == HOSPITAL_QUOTE
        assert report["reference"] == "v1:QuestionnaireResponse/call-a.item[0].answer[0].valueString@2"
        assert report["label"].endswith("患者自述") and report["text"] == FOLLOWUP_QUOTE
        assert knowledge["url"].startswith("https://www.cdc.gov/") and "What does the A1C" in knowledge["section"]
        assert chart["freshness"] == report["freshness"] == "本次院内读取"
        assert requests[-2:] == ["/fhir/DocumentReference", "/fhir/QuestionnaireResponse"]

        # Restart with only saved turn metadata and no model service.
        data["model"] = False
        restarted = ReviewAgent(Ledger(path, provider, clinical_cache_hours=2), model_client)
        previous_requests = len(requests)
        public = restarted.ask(run, 1, uuid4().hex, "这个指标代表什么？", "remember")
        assert public["mode"] == "fallback" and [ref["reference"] for ref in public["citations"]] == [knowledge["reference"]]
        assert len(requests) == previous_requests

        data["hospital"] = 503
        offline = restarted.ask(run, 1, uuid4().hex, "这两份再查一次，出处是什么？", "remember")
        assert "上次同步" in offline["answer"]
        assert [item["text"] for item in offline["citations"]] == [HOSPITAL_QUOTE, FOLLOWUP_QUOTE, knowledge["text"]]
        assert all("当前离线" in item["freshness"] and "北京时间" in item["retrieved_at"] for item in offline["citations"][:2])

        data.update(hospital=200, model=True, doc=HOSPITAL_QUOTE.replace("7.1%", "7.2%"))
        back = restarted.ask(run, 1, uuid4().hex, "那这两份更新了吗？", "remember")
        assert "7.2%" in back["citations"][0]["text"] and back["citations"][0]["reference"].endswith("@6")
        assert back["citations"][0]["freshness"] == "本次院内读取"

        data["hospital"] = 403
        denied = restarted.ask(run, 1, uuid4().hex, "这两份再查一次", "remember")
        assert "接口未授权" in denied["answer"] and len(denied["citations"]) == 1
        data["hospital"] = 503
        after_denial = restarted.ask(run, 1, uuid4().hex, "这两份再查一次", "remember")
        assert [item["source_type"] for item in after_denial["citations"]] == ["knowledge"]

        history = restarted.history(run)
        assert len(history) == 6 and all(not past["citations"] for past in history)
        assert db.view(run)["revision"] == 1
        with sqlite3.connect(path) as conn:
            data_in_history = str(conn.execute("SELECT metadata FROM handoff_review").fetchall())
        outside = json.dumps(observations, ensure_ascii=False)
        for forbidden in (MARKER, run, "7.2%", HOSPITAL_QUOTE, FOLLOWUP_QUOTE, "chart-a", "call-a", "https://"):
            assert forbidden not in outside and forbidden not in data_in_history
        assert case not in outside and case in data_in_history


@pytest.mark.parametrize("blood_pressure", ["linked", "different-encounter", "no-anchor"])
def test_two_named_indicators_have_independent_source_coverage(tmp_path, blood_pressure):
    requests, observations = [], []
    chart_a1c = doc(encounter="one")
    chart_bp = doc(BP_QUOTE, identifier="chart-bp", encounter="two")
    call_a1c = followup(encounter="one")
    decoy_bp = followup("合成血压干扰项，属于另一就诊。", identifier="call-bp-decoy", encounter="one")
    call_bp = followup(BP_REPORT, identifier="call-bp", encounter="two")
    data = {"status": 200}

    def hospital(method, path, payload, headers):
        resource = urlsplit(path).path
        requests.append(resource.rsplit("/", 1)[-1])
        if resource.endswith("/DocumentReference"):
            return 200, bundle(chart_a1c, *([] if blood_pressure == "no-anchor" else [chart_bp]))
        if resource.endswith("/QuestionnaireResponse"):
            if data["status"] != 200:
                return data["status"], {}
            linked = [call_bp] if blood_pressure == "linked" else []
            return 200, bundle(call_a1c, decoy_bp, *linked)
        return 200, bundle()

    def model(method, path, payload, headers):
        prompt = json.loads(payload["messages"][1]["content"])
        observations.append(prompt)
        return 200, completion(prompt["available_actions"][0])

    with stub_api(hospital) as his, stub_api(model) as api:
        file = tmp_path / "two-topics.sqlite"
        ledger = Ledger(file, HospitalReader(his + "/fhir"), clinical_cache_hours=0)
        run = ledger.start("合成双指标", [("A", MARKER)], connect=True)
        case = ledger.view(run)["cases"][0]["id"]
        agent = ReviewAgent(ledger, CompatibleFocus(api + "/v1", "synthetic-model"))
        prompt = "请核对病历和随访记录里的血压和糖化血红蛋白，并分别给医学依据。"
        begin = len(requests)
        result = agent.ask(run, 1, uuid4().hex, prompt, case)
        assert requests[begin:] == ["DocumentReference", "QuestionnaireResponse"]
        assert [item["topic"] for item in result["items"]] == ["home-bp", "a1c"]
        pressure, a1c = result["items"]
        assert [ref["source_type"] for ref in a1c["citations"]] == ["record", "followup", "knowledge"]
        assert [ref["text"] for ref in a1c["citations"][:2]] == [HOSPITAL_QUOTE, FOLLOWUP_QUOTE]
        assert all("call-bp-decoy" not in ref["reference"] for ref in result["citations"])
        assert pressure["citations"][-1]["reference"].startswith("knowledge:")
        if blood_pressure == "linked":
            assert [ref["text"] for ref in pressure["citations"][:2]] == [BP_QUOTE, BP_REPORT]
            assert pressure["citations"][1]["reference"] == (
                "v1:QuestionnaireResponse/call-bp.item[0].answer[0].valueString@2"
            )
        else:
            assert all(ref["source_type"] != "followup" for ref in pressure["citations"])
            assert "无法核对为同次就诊" in pressure["answer"]

        if blood_pressure == "linked":
            for separator, field in (("、", "记录"), ("以及", "记录"), ("、", "检查结果")):
                before = len(requests)
                precise = agent.ask(run, 1, uuid4().hex, (
                    "请核对病历里关于血压的记录" + separator + "随访里关于糖化血红蛋白的" + field + "，并分别给医学依据。"
                ), case)
                assert requests[before:] == ["DocumentReference", "QuestionnaireResponse"]
                pressure, a1c = precise["items"]
                assert [ref["source_type"] for ref in pressure["citations"]] == ["record", "knowledge"]
                assert [ref["source_type"] for ref in a1c["citations"]] == ["followup", "knowledge"]
                assert [ref["text"] for ref in precise["citations"] if ref["source_type"] != "knowledge"] == [
                    BP_QUOTE, FOLLOWUP_QUOTE,
                ]

        begin = len(requests)
        restarted = ReviewAgent(Ledger(file, HospitalReader(his + "/fhir"), clinical_cache_hours=0))
        ambiguous = restarted.ask(run, 1, uuid4().hex, "这个指标代表什么？", "remember")
        assert ambiguous["citations"] == [] and len(requests) == begin
        assert [choice["topic"] for choice in ambiguous["topic_choices"]] == ["home-bp", "a1c"]
        second = restarted.ask(run, 1, uuid4().hex, "那后者的随访记录和医学依据呢？", "remember")
        assert requests[begin:] == ["QuestionnaireResponse"]
        assert [ref["source_type"] for ref in second["citations"]] == ["followup", "knowledge"]
        assert second["citations"][0]["text"] == FOLLOWUP_QUOTE
        assert BP_REPORT not in json.dumps(second, ensure_ascii=False)

        data["status"] = 503
        before = len(requests)
        degraded = restarted.ask(run, 1, uuid4().hex, prompt, case)
        assert requests[before:] == ["DocumentReference", "QuestionnaireResponse"]
        assert all("当前院内接口不可达" in item["answer"] for item in degraded["items"])
        assert all("followup" not in {ref["source_type"] for ref in item["citations"]} for item in degraded["items"])
        assert [item["topic"] for item in degraded["items"]] == ["home-bp", "a1c"]
        assert all(item["citations"][-1]["source_type"] == "knowledge" for item in degraded["items"])
        if blood_pressure == "linked":
            before = len(requests)
            unclear = restarted.ask(run, 1, uuid4().hex, (
                "请核对病历里关于血压的记录、随访里关于糖化血红蛋白的记录，还有关于空腹血糖的结果。"
            ), case)
            assert len(requests) == before and unclear["citations"] == []
            assert [item["topic"] for item in unclear["topic_choices"]] == ["home-bp", "a1c", "glucose-log"]
        serialized = json.dumps(observations, ensure_ascii=False)
        assert observations and all(set(item) == {"intent", "available_actions", "observations"} for item in observations)
        for private in (MARKER, HOSPITAL_QUOTE, BP_REPORT, "chart-bp", "call-bp", "家庭自测血压", case, run):
            assert private not in serialized
        assert all(not item["citations"] and not item.get("items") for item in restarted.history(run))


@pytest.mark.parametrize(("question", "expected"), [
    ("第二项的血压，不用看随访问卷", []),
    ("后者的血压，不看随访问卷", []),
    ("前者的血压，不看随访问卷", [BP_QUOTE]),
    ("不用看随访问卷，只查病历血压", [BP_QUOTE]),
    ("后者的结果，别核对随访问卷", []),
    ("第二项的血压，不要再查随访问卷", []),
    ("第二项改查病历血压，别看随访问卷", [BP_QUOTE]),
    ("不看随访问卷", []),
    ("不用看随访问卷，展示病历全文", []),
    ("核对病历血压，不用看病历", []),
])
def test_handoff_grouped_followup_honors_source_exclusion(tmp_path, question, expected):
    reads = []

    def hospital(method, path, payload, headers):
        resource = urlsplit(path).path.rsplit("/", 1)[-1]
        reads.append(resource)
        if resource == "DocumentReference":
            unrelated = doc(HOSPITAL_QUOTE, identifier="chart-a1c")
            return 200, bundle(doc(BP_QUOTE), unrelated)
        if resource == "QuestionnaireResponse":
            return 200, bundle(followup())
        return 200, bundle()

    with stub_api(hospital) as address:
        database = tmp_path / "excluded-source.sqlite"
        reader = HospitalReader(address + "/fhir")
        ledger = Ledger(database, reader)
        run = ledger.start("合成双指标", [("A", "合成患者")], connect=True)
        case = ledger.view(run)["cases"][0]["id"]
        origin, key = "http://127.0.0.1:8797", "R" * 43
        app = create_handoff_app(database, port=8797, key=key, hospital=reader)
        with TestClient(app, base_url=origin) as client:
            headers = {"Origin": origin}
            assert client.post("/api/login", json={"code": key}, headers=headers).is_success

            def ask(text, scope):
                response = client.post(f"/api/runs/{run}/review", json={
                    "question": text, "scope": scope, "revision": "1", "request_id": uuid4().hex,
                }, headers=headers)
                assert response.is_success, response.text
                return response.json()

            seed = ask("分别查病历血压，随访问卷糖化血红蛋白", case)
            assert [ref["text"] for ref in seed["citations"]] == [BP_QUOTE, FOLLOWUP_QUOTE]

            reads.clear()
            result = ask(question, "remember")
            assert reads == (["DocumentReference"] if expected else [])
            assert [ref["text"] for ref in result["citations"]] == expected


def test_explicit_new_indicator_never_uses_previous_or_unrelated_evidence(tmp_path):
    texts = [HOSPITAL_QUOTE]
    requests = []

    def hospital(method, path, payload, headers):
        resource = urlsplit(path).path
        requests.append(resource)
        if resource.endswith("/DocumentReference"):
            return 200, bundle(doc(texts[0]))
        if resource.endswith("/QuestionnaireResponse"):
            return 200, bundle(followup())
        return 200, bundle()

    database = tmp_path / "clinical-source-coverage.sqlite"
    with stub_api(hospital) as address:
        ledger = Ledger(database, HospitalReader(address + "/fhir", "synthetic-his"))
        run = ledger.start("合成指标查证", [("A", "合成患者")], connect=True)
        case = ledger.view(run)["cases"][0]["id"]
        agent = ReviewAgent(ledger)

        def ask(question, scope="remember"):
            return agent.ask(run, 1, uuid4().hex, question, scope)

        seed = ask("核对病历和随访里关于糖化血红蛋白的记录和医学依据", case)
        assert [ref["source_type"] for ref in seed["citations"]] == ["record", "followup", "knowledge"]
        source = seed["citations"][-1]["reference"]
        before = len(requests)
        pronoun = ask("那这个指标代表什么？")
        assert [ref["reference"] for ref in pronoun["citations"]] == [source]
        changed = ask("那肌钙蛋白是什么？")
        assert changed["citations"] == [] and "没有找到可对应的条目" in changed["answer"]
        assert len(requests) == before
        referred = ask("这个指标代表什么？")
        assert referred["citations"] == [] and "请再写明" in referred["answer"]

        missing = ask("请核对病历里关于肌钙蛋白的记录和医学依据。", case)
        assert missing["citations"] == []
        assert "病历摘要中没有找到本次可引用的资料" in missing["answer"]
        assert "没有找到可对应的条目" in missing["answer"]
        assert requests[before:] == ["/fhir/DocumentReference"]
        retried = ask("那再查一次原文。")
        assert retried["citations"] == [] and "请再写明" in retried["answer"]
        assert requests[before:] == ["/fhir/DocumentReference"]
        split_topics = ask("请核对病历里关于肌钙蛋白的记录，和糖化血红蛋白的医学依据区分开。")
        assert split_topics["citations"] == [] and "病历摘要中没有找到本次可引用的资料" in split_topics["answer"]
        assert requests[before:] == ["/fhir/DocumentReference"] * 2
        assert [ref["text"] for ref in ask("请展示病历原文。", case)["citations"]] == [HOSPITAL_QUOTE]

        texts[0] = "合成出院摘要：医护已记录肌钙蛋白检查。"
        partial = ask("请核对病历里关于肌钙蛋白的记录和医学依据。", case)
        assert [(ref["source_type"], ref["text"]) for ref in partial["citations"]] == [("record", texts[0])]
        assert "没有找到可对应的条目" in partial["answer"]

    with sqlite3.connect(database) as conn:
        assert all("肌钙蛋白" not in row[0] for row in conn.execute("SELECT metadata FROM handoff_review"))


def test_authorized_import_then_scope_switch_and_mismatched_encounter(tmp_path):
    store = tmp_path / "local.sqlite"
    db = Ledger(store)
    run = db.start("对照", [("A", "合成一"), ("B", "合成二")], connect=False)
    first, second = [case["id"] for case in db.view(run)["cases"]]
    origin = "http://127.0.0.1:8797"
    with TestClient(create_handoff_app(store, port=8797, key="R" * 43), base_url=origin) as client:
        headers = {"Origin": origin}

        def post(path, payload):
            return client.post(path, json=payload, headers=headers)

        root = f"/api/runs/{run}"
        path = f"{root}/{first}/clinical/record/1"
        assert post(path, bundle(doc(BP_QUOTE))).status_code == 401
        assert post("/api/login", {"code": "R" * 43}).status_code == 200
        assert post(path, bundle(doc("另一患者", subject="B"))).status_code == 400
        assert post(path, bundle(doc(BP_QUOTE))).status_code == 200
        assert post(f"{root}/{first}/clinical/followup/2", bundle(followup(BP_REPORT, encounter="another"))).status_code == 200

        def ask(question, scope):
            response = post(f"{root}/review", {
                "question": question, "scope": scope, "revision": "3", "request_id": uuid4().hex,
            })
            assert response.status_code == 200
            return response.json()

        combined = ask("院内病历和随访记录里的血压怎么写？", first)
        assert [quote["source_type"] for quote in combined["citations"]] == ["record", "knowledge"]
        assert combined["citations"][0]["text"] == BP_QUOTE
        assert "未找到与病历具有同一就诊编号" in combined["answer"]
        only_followup = ask("那随访记录呢？", "remember")
        assert "离线导入" in only_followup["answer"] and only_followup["citations"][0]["text"] == BP_REPORT
        other = ask("再查一次，资料出处是什么？", second)
        assert not other["citations"]
        result = ask("血压药能停药吗？", first)
        assert result["intent"] == "请医护核对" and not result["citations"]
        guide = ask("家里怎么量血压？", second)
        assert [item["source_type"] for item in guide["citations"]] == ["knowledge"]
        assert "WS/T 872" in guide["citations"][0]["source_title"]


@pytest.mark.parametrize("fault", ["other-subject", "paged", "duplicate", "expired-copy", "superseded"])
def test_his_bad_or_old_source_cannot_be_used_as_current(tmp_path, fault):
    state = "start"

    def hospital(method, path, payload, headers):
        if path.startswith("/Appointment"):
            return 200, bundle()
        if state == "start":
            return 200, bundle(doc())
        if fault == "other-subject":
            return 200, bundle(doc(subject="B"))
        if fault == "paged":
            return 200, bundle(doc(), page=True)
        if fault == "duplicate":
            return 200, bundle(doc(), doc())
        if fault == "superseded":
            return 200, bundle(doc(status="superseded"))
        return 503, {}

    with stub_api(hospital) as api:
        db = Ledger(tmp_path / "bad.sqlite", HospitalReader(api), clinical_cache_hours=1)
        run = db.start("合成交班", [("A", "合成病例")], connect=True)
        case = db.view(run)["cases"][0]["id"]
        agent = ReviewAgent(db)
        assert agent.ask(run, 1, uuid4().hex, "查病历", case)["citations"]
        if fault == "expired-copy":
            with sqlite3.connect(db.path) as conn:
                conn.execute("UPDATE handoff_clinical SET read_at = ?",
                             ((datetime.now(UTC) - timedelta(hours=2)).isoformat(),))
        state = "changed"
        result = agent.ask(run, 1, uuid4().hex, "再查一次", "remember")
        assert result["case"] == case and not result["citations"]


def test_local_knowledge_pack_specificity_and_provenance():
    assert len(CLINICAL_RELEASE.cards) == 11
    for card in CLINICAL_RELEASE.cards:
        assert card.publisher and card.section and card.url.startswith("https://") and len(card.digest) == 64


@pytest.mark.parametrize("media_type", ["text/plain", "text/plain; charset=utf-8", 'Text/Plain; Charset="UTF-8"'])
def test_inline_chart_and_nested_followup_have_exact_field_anchors(tmp_path, media_type):
    db = Ledger(tmp_path / "inline.sqlite")
    run = db.start("合成随访", [("A", "病例 A")], connect=False)
    case = db.view(run)["cases"][0]["id"]
    chart = doc()
    prefix = "出院前信息\n\n"
    original = prefix + HOSPITAL_QUOTE
    chart["resource"]["content"].append({"attachment": {
        "contentType": media_type, "data": base64.b64encode(original.encode()).decode(),
    }})
    report = followup()
    report["resource"]["item"] = [{"linkId": "group", "item": report["resource"]["item"]}]
    db.import_clinical(run, 1, case, "record", bundle(chart))
    db.import_clinical(run, 2, case, "followup", bundle(report))
    agent = ReviewAgent(db)
    answer = agent.ask(run, 3, uuid4().hex, "看一下病历和随访记录的糖化血红蛋白", case)
    first, second, reference = answer["citations"]
    assert first["reference"].endswith(f"content[1].attachment.data[text:{len(prefix)}-{len(original)}]@5")
    assert first["text"] == HOSPITAL_QUOTE
    assert second["text"] == FOLLOWUP_QUOTE and "item[0].item[0].answer[0].valueString" in second["reference"]
    assert reference["source_type"] == "knowledge"
    resumed = agent.ask(run, 3, uuid4().hex, "那这个指标是什么？", "remember")
    assert [item["reference"] for item in resumed["citations"]] == [reference["reference"]]


@pytest.mark.parametrize("media_type", ["text/html", "text/plain; charset=utf-16", "text/plain; charset=utf-8; charset=gbk"])
def test_unhandled_attachment_format_is_not_read_as_utf8(media_type):
    chart = doc(text="")
    chart["resource"]["content"] = [{"attachment": {
        "contentType": media_type, "data": base64.b64encode(HOSPITAL_QUOTE.encode()).decode(),
    }}]
    assert extract_bundle(bundle(chart), "A", "record") == []


def test_offline_questionnaire_import_keeps_exact_quantity_value(tmp_path):
    database = tmp_path / "typed-questionnaire.sqlite"
    ledger = Ledger(database)
    run = ledger.start("核对合成问卷", [("A", "合成病例")], connect=False)
    case = ledger.view(run)["cases"][0]["id"]
    report = followup()
    report["resource"]["item"] = [{"linkId": "glucose", "text": "空腹血糖",
        "answer": [{"valueQuantity": {"value": "WIRE_DECIMAL", "unit": "mmol/L"}}]}]
    payload = json.dumps(bundle(report)).replace('"WIRE_DECIMAL"', "7.10").encode()
    origin = "http://127.0.0.1:8797"
    with TestClient(create_handoff_app(database, port=8797, key="R" * 43), base_url=origin) as client:
        headers = {"Origin": origin}
        assert client.post("/api/login", json={"code": "R" * 43}, headers=headers).is_success
        route = f"/api/runs/{run}/{case}/clinical/followup/1"
        imported = client.post(route, content=payload, headers={**headers, "Content-Type": "application/json"})
        assert imported.is_success, imported.text
    read = ledger.clinical_read(run, 2, case, "followup")
    assert read["state"] == "imported"
    [excerpt] = read["excerpts"]
    assert excerpt["text"] == "空腹血糖：7.10 mmol/L"
    assert excerpt["locator"] == "QuestionnaireResponse/call-a.item[0].answer[0].valueQuantity"


def test_his_denial_race_invalidates_preexisting_cache(tmp_path):
    first_at_his, release_first = Event(), Event()

    def hospital(method, path, payload, headers):
        if path.startswith("/Appointment"):
            return 200, bundle()
        request_id = headers["Authorization"]
        if request_id == "Bearer concurrent":
            if not first_at_his.is_set():
                first_at_his.set()
                assert release_first.wait(4)
                return 403, {}
            if release_first.is_set():
                return 503, {}
            return 200, bundle(doc())
        pytest.fail("Missing scoped credential")

    with stub_api(hospital) as url:
        db = Ledger(tmp_path / "concurrent.sqlite", HospitalReader(url, "concurrent"), clinical_cache_hours=2)
        run = db.start("权限并发", [("A", "合成病例")], connect=True)
        case = db.view(run)["cases"][0]["id"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            late_denial = pool.submit(db.clinical_read, run, 1, case, "record")
            assert first_at_his.wait(4)
            try:
                assert db.clinical_read(run, 1, case, "record")["state"] == "live"
            finally:
                release_first.set()
            assert late_denial.result(timeout=4)["state"] == "denied"
        retry = db.clinical_read(run, 1, case, "record")
        assert retry["state"] == "offline" and retry["excerpts"] == []


@pytest.mark.parametrize("mutation", ["wrong-form", "wrong-document-type", "multiple-encounters", "time-overflow"])
def test_unrelated_or_invalid_material_is_not_joined(tmp_path, mutation):
    charts = [doc()]
    response = followup()
    if mutation == "wrong-form":
        response["resource"]["questionnaire"] = "urn:some-unrelated-form"
    if mutation == "wrong-document-type":
        charts[0]["resource"]["type"]["coding"][0]["code"] = "not-a-discharge-summary"
    if mutation == "multiple-encounters":
        charts.append(doc("曾在另一次就诊测糖化血红蛋白。", encounter="two", identifier="chart-two"))
    if mutation == "time-overflow":
        charts[0]["resource"]["date"] = "9999-12-31T23:59:59Z"

    def hospital(method, path, payload, headers):
        path = urlsplit(path).path
        if path == "/Appointment":
            return 200, bundle()
        if path == "/DocumentReference":
            return 200, bundle(*charts)
        return 200, bundle(response)

    with stub_api(hospital) as url:
        db = Ledger(tmp_path / "contract.sqlite", HospitalReader(url))
        run = db.start("合成病例", [("A", "病例甲")], connect=True)
        case = db.view(run)["cases"][0]["id"]
        answer = ReviewAgent(db).ask(run, 1, uuid4().hex, "病历和随访里关于糖化血红蛋白的出处？", case)
        found = {quote["source_type"] for quote in answer["citations"]}
        assert "knowledge" in found
        if mutation in {"wrong-form", "multiple-encounters"}:
            assert "followup" not in found
        else:
            assert "record" not in found


def test_explicit_key_file_is_only_for_official_endpoint(tmp_path, monkeypatch):
    keyfile = tmp_path / "model-secret"
    keyfile.write_text("DEEPSEEK_API_KEY=fixture_file_value\n")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fixture_env_value")
    provider = CompatibleFocus.configured("https://api.deepseek.com", "deepseek-flash", "", deepseek_env=keyfile)
    assert provider.key == "fixture_file_value" and provider.key not in repr(provider)
    with pytest.raises(ValueError, match="官方 HTTPS"):
        CompatibleFocus.configured("https://api.deepseek.com.example.test", "another", "", deepseek_env=keyfile)
