import hashlib
import json
import re

from .clinical_records import ENCOUNTER, FHIR_ID, record_timestamp
from .handoff import (
    DIAGNOSTIC_REPORT_CATEGORY_SYSTEM,
    DIAGNOSTIC_REPORT_CATEGORY_TOKENS,
    PATIENT_REF,
    HospitalDataError,
    HospitalReader,
)

FINAL_STATUSES = frozenset({"final", "amended", "corrected"})
OTHER_STATUSES = frozenset({"registered", "partial", "preliminary", "appended", "cancelled", "entered-in-error", "unknown"})
EFFECTIVE_DATETIME = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?"
    r"(?:Z|[+-](?:(?:0[0-9]|1[0-3]):[0-5][0-9]|14:00))"
)
SEARCH_LIMIT = 30
RESULT_LIMIT = 8


def _reference(value: object, resource_type: str) -> str:
    if not isinstance(value, dict):
        return ""
    declared_type = value.get("type")
    if declared_type is not None and declared_type not in (
        resource_type, f"http://hl7.org/fhir/StructureDefinition/{resource_type}",
    ):
        return ""
    reference = value.get("reference")
    return reference if isinstance(reference, str) else ""


def _require_text(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise HospitalDataError("invalid")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise HospitalDataError("invalid") from None
    return value


def _require_category(categories: object, category: str) -> None:
    if not isinstance(categories, list) or not categories:
        raise HospitalDataError("invalid")
    match = False
    for concept in categories:
        codings = concept.get("coding", []) if isinstance(concept, dict) else None
        if not isinstance(codings, list) or any(not isinstance(coding, dict) for coding in codings):
            raise HospitalDataError("invalid")
        match = match or any(
            coding.get("system") == DIAGNOSTIC_REPORT_CATEGORY_SYSTEM and coding.get("code") == category
            for coding in codings
        )
    if not match:
        raise HospitalDataError("invalid")


def _title(concept: object) -> str:
    if not isinstance(concept, dict):
        raise HospitalDataError("invalid")
    if "text" in concept:
        return _require_text(concept["text"])
    codings = concept.get("coding")
    if not isinstance(codings, list) or any(not isinstance(coding, dict) for coding in codings):
        raise HospitalDataError("invalid")
    names = {_require_text(coding["display"]) for coding in codings if "display" in coding}
    if len(names) != 1:
        raise HospitalDataError("invalid")
    return names.pop()


def _complete_entries(bundle: object) -> list:
    if not isinstance(bundle, dict) or bundle.get("resourceType") != "Bundle" or bundle.get("type") != "searchset":
        raise HospitalDataError("invalid")
    entries, links, total = bundle.get("entry", []), bundle.get("link", []), bundle.get("total")
    if (
        not isinstance(entries, list) or len(entries) > SEARCH_LIMIT
        or type(total) is not int or total != len(entries)
        or not isinstance(links, list)
    ):
        raise HospitalDataError("invalid")
    for link in links:
        if not isinstance(link, dict):
            raise HospitalDataError("invalid")
        relation = _require_text(link.get("relation"))
        _require_text(link.get("url"))
        if relation.lower() in {"next", "previous", "prev"}:
            raise HospitalDataError("invalid")
    return entries


def _report(resource: dict, reference: str, namespace: str, patient: str, category_token: str) -> dict:
    encounter = _reference(resource.get("encounter"), "Encounter")
    effective = resource.get("effectiveDateTime")
    meta = resource.get("meta")
    version = meta.get("versionId") if isinstance(meta, dict) else None
    if (
        not ENCOUNTER.fullmatch(encounter) or not isinstance(version, str) or not FHIR_ID.fullmatch(version)
        or not isinstance(effective, str) or not EFFECTIVE_DATETIME.fullmatch(effective)
        or "effectivePeriod" in resource or resource.get("modifierExtension") or resource.get("implicitRules")
    ):
        raise HospitalDataError("invalid")
    try:
        effective_at = record_timestamp(effective).isoformat(timespec="microseconds")
    except (ValueError, OverflowError):
        raise HospitalDataError("invalid") from None
    item = {
        "reference": reference,
        "encounter": encounter,
        "date": effective_at,
        "version": version,
        "title": _title(resource.get("code")),
        "text": _require_text(resource.get("conclusion")),
    }
    basis = [namespace, patient, category_token, resource["status"], item]
    material = json.dumps(basis, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return {**item, "basis": hashlib.sha256(material.encode("utf-8")).hexdigest()}


def read_previsit_reports(reader: HospitalReader, subject: str, category: str) -> list[dict]:
    """Return the eight latest confirmed reports in the server-selected category."""
    if not isinstance(subject, str) or not PATIENT_REF.fullmatch(subject):
        raise HospitalDataError("invalid")
    patient = f"Patient/{subject}"
    entries = _complete_entries(reader.clinical(subject, "DiagnosticReport", category=category))
    category_token = DIAGNOSTIC_REPORT_CATEGORY_TOKENS[category]
    reports = []
    seen_ids: set[str] = set()
    seen_urls: set[str] = set()
    for entry in entries:
        resource = entry.get("resource") if isinstance(entry, dict) else None
        if not isinstance(resource, dict) or resource.get("resourceType") != "DiagnosticReport":
            raise HospitalDataError("invalid")
        search = entry.get("search", {})
        if not isinstance(search, dict) or search.get("mode", "match") != "match":
            raise HospitalDataError("invalid")
        if "fullUrl" in entry:
            full_url = _require_text(entry["fullUrl"])
            if full_url in seen_urls:
                raise HospitalDataError("invalid")
            seen_urls.add(full_url)
        report_id, status = resource.get("id"), resource.get("status")
        if (
            not isinstance(report_id, str) or not FHIR_ID.fullmatch(report_id) or report_id in seen_ids
            or _reference(resource.get("subject"), "Patient") != patient or not isinstance(status, str)
        ):
            raise HospitalDataError("invalid")
        seen_ids.add(report_id)
        _require_category(resource.get("category"), category)
        if status in FINAL_STATUSES:
            reports.append(_report(resource, f"DiagnosticReport/{report_id}", reader.base.rstrip("/"),
                                   patient, category_token))
        elif status not in OTHER_STATUSES:
            raise HospitalDataError("invalid")
    return sorted(reports, key=lambda report: (report["date"], report["reference"]), reverse=True)[:RESULT_LIMIT]
