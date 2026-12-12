from urllib.parse import parse_qs, urlsplit

import pytest
from test_handoff_review import stub_api

from continucare_v2.handoff import HospitalDataError, HospitalReader
from continucare_v2.previsit_reports import read_previsit_reports

CATEGORY_SYSTEM = "http://terminology.hl7.org/CodeSystem/v2-0074"


def report(code, *, system=CATEGORY_SYSTEM, report_id="test-report", status="final"):
    return {"resource": {
        "resourceType": "DiagnosticReport", "id": report_id, "status": status,
        "category": [{"coding": [{"system": system, "code": code}]}],
        "subject": {"reference": "Patient/TEST-A"}, "encounter": {"reference": "Encounter/test-visit"},
        "effectiveDateTime": "2026-12-01T08:00:00+08:00", "meta": {"versionId": "1"},
        "code": {"text": "合成检查报告"}, "conclusion": "合成院内原文。",
    }}


def searchset(*entries):
    return {"resourceType": "Bundle", "type": "searchset", "total": len(entries), "entry": entries}


def test_hospital_reader_searches_diagnostic_reports_with_the_exact_category():
    requests = []

    def upstream(method, path, *_args):
        requests.append((method, path))
        return 200, searchset()

    with stub_api(upstream) as address:
        HospitalReader(address + "/r4").clinical("TEST-A", "DiagnosticReport", category="EC")
    [(method, path)] = requests
    query = urlsplit(path)
    assert (method, query.path) == ("GET", "/r4/DiagnosticReport")
    assert parse_qs(query.query) == {
        "patient": ["Patient/TEST-A"], "_count": ["30"], "_total": ["accurate"],
        "category": [f"{CATEGORY_SYSTEM}|EC"], "status": ["final,amended,corrected"],
    }


@pytest.mark.parametrize("category", ["RAD", "EC", "PF", "LAB"])
def test_previsit_reports_read_only_confirmed_reports_from_the_requested_category(category):
    requests = []

    def upstream(_method, path, *_args):
        requests.append(parse_qs(urlsplit(path).query)["category"])
        return 200, searchset(report(category), report(category, report_id="preliminary", status="preliminary"))

    with stub_api(upstream) as address:
        result = read_previsit_reports(HospitalReader(address), "TEST-A", category)
    assert requests == [[f"{CATEGORY_SYSTEM}|{category}"]]
    [item] = result
    assert item == {
        "reference": "DiagnosticReport/test-report", "encounter": "Encounter/test-visit",
        "date": "2026-12-01T00:00:00.000000+00:00", "version": "1", "title": "合成检查报告",
        "text": "合成院内原文。", "basis": item["basis"],
    }
    assert len(item["basis"]) == 64


@pytest.mark.parametrize(("code", "system", "status"), [
    ("RAD", CATEGORY_SYSTEM, "final"),
    ("EC", "urn:synthetic:other-category-system", "final"),
    ("LAB", CATEGORY_SYSTEM, "preliminary"),
])
def test_previsit_reports_reject_a_mismatched_entry_in_a_mixed_searchset(code, system, status):
    bundle = searchset(report("EC"), report(code, system=system, report_id="wrong-report", status=status))
    with stub_api(lambda *_args: (200, bundle)) as address, pytest.raises(HospitalDataError) as raised:
        read_previsit_reports(HospitalReader(address), "TEST-A", "EC")
    assert raised.value.state == "invalid"


@pytest.mark.parametrize("category", ["", "ec", "EC,RAD", f"{CATEGORY_SYSTEM}|EC"])
def test_previsit_reports_reject_an_unsupported_category_before_sending_a_request(category):
    requests = []

    def upstream(_method, path, *_args):
        requests.append(path)
        return 200, searchset()

    with stub_api(upstream) as address, pytest.raises(HospitalDataError) as raised:
        read_previsit_reports(HospitalReader(address), "TEST-A", category)
    assert raised.value.state == "invalid"
    assert requests == []


def test_previsit_report_basis_binds_the_requested_category():
    entry = report("EC")
    entry["resource"]["category"].append({"coding": [{"system": CATEGORY_SYSTEM, "code": "RAD"}]})
    with stub_api(lambda *_args: (200, searchset(entry))) as address:
        reader = HospitalReader(address)
        [cardiology] = read_previsit_reports(reader, "TEST-A", "EC")
        [orthopedics] = read_previsit_reports(reader, "TEST-A", "RAD")
        assert read_previsit_reports(reader, "TEST-A", "RAD") == [orthopedics]
    assert cardiology.pop("basis") != orthopedics.pop("basis")
    assert cardiology == orthopedics
