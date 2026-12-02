"""Normalize the small, read-only hospital evidence contract used by the case reviewer."""

import base64
import binascii
import re
from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal, NotRequired, TypedDict

from .handoff import (
    DEFAULT_FOLLOWUP_FORM,
    DISCHARGE_CODE,
    DISCHARGE_SYSTEM,
    HospitalDataError,
    HospitalReader,
)

RecordKind = Literal["record", "followup"]
RESOURCES: dict[RecordKind, Literal["DocumentReference", "QuestionnaireResponse"]] = {
    "record": "DocumentReference", "followup": "QuestionnaireResponse",
}
FHIR_ID = re.compile(r"[A-Za-z0-9.-]{1,64}")
ENCOUNTER = re.compile(r"Encounter/[A-Za-z0-9.-]{1,64}")
PLAIN_UTF8 = re.compile(r'text/plain(?:[ \t]*;[ \t]*charset[ \t]*=[ \t]*(?:utf-8|"utf-8"))?', re.ASCII | re.IGNORECASE)


class RecordExcerpt(TypedDict):
    locator: str
    text: str
    version: str
    dated: str
    encounter: str
    patient_report: bool


class ClinicalRead(TypedDict):
    state: str
    read_at: str
    excerpts: list[RecordExcerpt]
    source_scope: NotRequired[str]


def record_timestamp(value: object) -> datetime:
    if not isinstance(value, str) or len(value) > 40:
        raise ValueError("record has no valid timestamp")
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None or not 2 <= stamp.year <= 9998:
        raise ValueError("record timestamp needs a normal calendar date and timezone")
    stamp = stamp.astimezone(UTC)
    if not 2 <= stamp.year <= 9998:
        raise ValueError("record timestamp is outside the display range")
    return stamp


def _text(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        return ""
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise HospitalDataError("invalid") from None
    return value


def _encounter(value: object) -> str:
    ref = value.get("reference") if isinstance(value, dict) else None
    return ref if isinstance(ref, str) and ENCOUNTER.fullmatch(ref) else ""


def _document_fields(resource: dict) -> list[tuple[str, str]]:
    fields = []
    attachments = resource.get("content", [])
    if not isinstance(attachments, list) or len(attachments) > 8:
        raise HospitalDataError("invalid")
    for index, item in enumerate(attachments):
        attachment = item.get("attachment") if isinstance(item, dict) else None
        if not isinstance(attachment, dict):
            continue
        media_type = attachment.get("contentType")
        if not isinstance(media_type, str) or not PLAIN_UTF8.fullmatch(media_type):
            continue
        data = attachment.get("data")
        if not isinstance(data, str) or len(data) > 32_768:
            continue
        try:
            text = _text(base64.b64decode(data, validate=True).decode("utf-8"))
        except (binascii.Error, UnicodeError):
            raise HospitalDataError("invalid") from None
        start = 0
        for separator in re.finditer(r"\r?\n[ \t]*\r?\n|\Z", text):
            end = separator.start()
            if text[start:end].strip():
                locator = f"content[{index}].attachment.data[text:{start}-{end}]"
                fields.append((locator, text[start:end]))
            start = separator.end()
    if not fields and (description := _text(resource.get("description"))):
        fields.append(("description", description))
    return fields


def _decimal_text(value: object) -> str:
    if type(value) is int or isinstance(value, Decimal) and value.is_finite():
        return str(value)
    return ""


def _numeric_answer(kind: str, value: object) -> str:
    if kind == "valueInteger":
        return str(value) if type(value) is int and -(2**31) <= value < 2**31 else ""
    if kind == "valueDecimal":
        return _decimal_text(value)
    if kind != "valueQuantity" or not isinstance(value, dict):
        return ""
    raw = _decimal_text(value.get("value"))
    comparator = value.get("comparator", "")
    unit, code = _text(value.get("unit")), _text(value.get("code"))
    if not raw or comparator not in ("", "<", "<=", ">=", ">") or (code and not _text(value.get("system"))):
        return ""
    if unit and code and unit != code:
        unit += f"（{code}）"
    unit = unit or code
    return f"{comparator}{raw} {unit}" if unit else f"{comparator}{raw}（单位未提供）"


def _form_answer(answer: dict, label: object) -> tuple[str, str] | None:
    choices = [key for key in answer if key.startswith("value")]
    if len(choices) != 1:
        return None
    kind = choices[0]
    if kind == "valueString":
        text = _text(answer[kind])
        return (kind, text) if text else None
    name = _text(label)
    if not name:
        return None
    value = _numeric_answer(kind, answer[kind])
    return (kind, f"{name}：{value}") if value else None


def _form_fields(items: object, path: str = "item", *, depth: int = 0) -> list[tuple[str, str]]:
    if depth > 5 or not isinstance(items, list) or len(items) > 50:
        raise HospitalDataError("invalid")
    fields = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise HospitalDataError("invalid")
        entry = f"{path}[{index}]"
        if "item" in item:
            fields.extend(_form_fields(item["item"], entry + ".item", depth=depth + 1))
        answers = item.get("answer", [])
        if not isinstance(answers, list) or len(answers) > 30 or answers and "item" in item:
            raise HospitalDataError("invalid")
        for sub_index, answer in enumerate(answers):
            if not isinstance(answer, dict):
                raise HospitalDataError("invalid")
            position = f"{entry}.answer[{sub_index}]"
            if found := _form_answer(answer, item.get("text")):
                kind, text = found
                fields.append((position + "." + kind, text))
            if "item" in answer:
                fields.extend(_form_fields(answer["item"], position + ".item", depth=depth + 1))
    return fields


def extract_bundle(
    payload: dict, subject: str, kind: RecordKind, *, followup_form: str = DEFAULT_FOLLOWUP_FORM,
) -> list[RecordExcerpt]:
    entries, links, total = payload.get("entry", []), payload.get("link", []), payload.get("total")
    if (
        payload.get("resourceType") != "Bundle" or payload.get("type") != "searchset"
        or not isinstance(entries, list) or len(entries) > 30 or not isinstance(links, list)
        or any(not isinstance(link, dict) or link.get("relation") == "next" for link in links)
        or total is not None and (type(total) is not int or total != len(entries))
    ):
        raise HospitalDataError("invalid")
    excerpts = []
    seen = set()
    for entry in entries:
        resource = entry.get("resource") if isinstance(entry, dict) else None
        if not isinstance(resource, dict) or resource.get("resourceType") != RESOURCES[kind]:
            raise HospitalDataError("invalid")
        ref = resource.get("subject")
        if not isinstance(ref, dict) or ref.get("reference") != "Patient/" + subject:
            raise HospitalDataError("invalid")
        identifier = resource.get("id")
        if not isinstance(identifier, str) or not FHIR_ID.fullmatch(identifier) or identifier in seen:
            raise HospitalDataError("invalid")
        seen.add(identifier)
        status = resource.get("status")
        if not isinstance(status, str):
            raise HospitalDataError("invalid")
        if kind == "record":
            concept = resource.get("type")
            codes = concept.get("coding") if isinstance(concept, dict) else None
            if not isinstance(codes, list) or not any(
                isinstance(code, dict) and code.get("system") == DISCHARGE_SYSTEM and code.get("code") == DISCHARGE_CODE
                for code in codes
            ):
                raise HospitalDataError("invalid")
            if status != "current" or resource.get("docStatus") not in ("final", "amended"):
                continue
            context = resource.get("context")
            refs = context.get("encounter", []) if isinstance(context, dict) else []
            encounter = _encounter(refs[0]) if isinstance(refs, list) and len(refs) == 1 else ""
            stamp = resource.get("date")
        else:
            if resource.get("questionnaire") != followup_form:
                raise HospitalDataError("invalid")
            if status not in {"completed", "amended"}:
                continue
            encounter = _encounter(resource.get("encounter"))
            stamp = resource.get("authored")
        try:
            dated = record_timestamp(stamp).isoformat()
        except ValueError:
            continue
        meta = resource.get("meta")
        version = meta.get("versionId") if isinstance(meta, dict) else None
        if not isinstance(version, str) or not FHIR_ID.fullmatch(version):
            version = ""
        # Oversized fields are omitted rather than quoting a possibly negated fragment.
        fields = _document_fields(resource) if kind == "record" else _form_fields(resource.get("item", []))
        for field, text in fields:
            if len(text) <= 1500:
                excerpts.append({
                    "locator": f"{RESOURCES[kind]}/{identifier}.{field}", "text": text,
                    "version": version, "dated": dated, "encounter": encounter,
                    "patient_report": kind == "followup" and isinstance(resource.get("source"), dict)
                    and resource["source"].get("reference") == "Patient/" + subject,
                })
    if len(excerpts) > 60:
        raise HospitalDataError("invalid")
    return sorted(excerpts, key=lambda item: (item["dated"], item["locator"]), reverse=True)


def read_hospital_excerpts(reader: HospitalReader, subject: str, kind: RecordKind) -> list[RecordExcerpt]:
    return extract_bundle(reader.clinical(subject, RESOURCES[kind]), subject, kind,
                          followup_form=reader.followup_form)
