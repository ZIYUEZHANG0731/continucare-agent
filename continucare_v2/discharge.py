"""Bind a published patient plan to one authorized hospital appointment."""

import hashlib
import http.client
import json
import re
import unicodedata
from datetime import date
from typing import Literal, NotRequired, TypedDict

from .alignment import _markers
from .handoff import (
    PATIENT_REF,
    Appointment,
    HospitalDataError,
    HospitalReader,
    HospitalReadError,
    compact_bundle,
    read_appointments,
    today,
    work_case,
)
from .store import WorkflowError

CONTACT = re.compile(r"(?<!\d)(?:\+86[ -]?)?(?:1[3-9]\d{9}|0\d{2,3}[ -]?\d{7,8}|400[ -]?\d{3}[ -]?\d{4})(?!\d)")


class VisitSlot(TypedDict):
    day: str
    time: str
    place: str


class PaperField(TypedDict):
    name: Literal["day", "time", "place"]
    paper: str
    authority: str | None
    state: Literal["matching", "different", "unavailable"]


def paper_values(fields: dict[str, str]) -> VisitSlot:
    day, time, place = fields["day"], fields["time"], fields["place"]
    if not any((day, time, place)):
        raise WorkflowError(400, "请照纸面填写至少一项。")
    if day:
        try:
            if date.fromisoformat(day).isoformat() != day:
                raise ValueError
        except ValueError:
            raise WorkflowError(400, "请选择有效的纸面复诊日期。") from None
    if time and not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", time):
        raise WorkflowError(400, "请输入有效的纸面时间。")
    return {"day": day, "time": time, "place": place}


def paper_comparison(paper: VisitSlot, slot: VisitSlot | None, source: str | None) -> dict:
    def match_value(value: str) -> str:
        return re.sub(r"[\s。]+", "", unicodedata.normalize("NFKC", value)).casefold()

    fields: list[PaperField] = []
    for name in ("day", "time", "place"):
        written = paper[name]
        if not written:
            continue
        authority = (slot[name] or None) if slot else None
        result = "unavailable" if not authority else "matching" if match_value(written) == match_value(authority) else "different"
        fields.append({"name": name, "paper": written, "authority": authority, "state": result})
    states = {field["state"] for field in fields}
    if not slot:
        state = "unavailable"
    elif "different" in states:
        state = "different"
    elif "unavailable" in states:
        state = "incomplete"
    else:
        state = "matching"
    return {"state": state, "source": source, "fields": fields}


class VisitAuthority(TypedDict):
    namespace: str
    subject: str
    fingerprint: str
    slot: VisitSlot
    reference: str
    pinned: NotRequired[bool]


class VisitChoice(TypedDict):
    reference: str
    slot: VisitSlot
    labels: list[str]


class BoundVisit(VisitAuthority):
    granted: NotRequired[bool]
    stopped: NotRequired[bool]


def hospital_namespace(address: str) -> str:
    return hashlib.sha256(address.rstrip("/").encode()).hexdigest()


class AppointmentReadUnavailable(WorkflowError):
    def __init__(self, state: HospitalReadError):
        self.state: HospitalReadError = state
        super().__init__(503, "医院预约暂时读不到。可通过原来的人工渠道核对。")


class SelectedAppointmentChanged(WorkflowError):
    def __init__(self):
        super().__init__(409, "所选院内预约已有变化。请重新读取，核对后再签发。")


def check_visit_reference(reference: str) -> None:
    if reference and not (reference.startswith("Appointment/") and PATIENT_REF.fullmatch(reference[12:])):
        raise WorkflowError(400, "院内预约编号有误。请重新读取。")


def _read_schedule(reader: HospitalReader, subject: str, *, scheduling: bool) -> dict:
    try:
        return compact_bundle(reader.read(subject), subject, scheduling=scheduling, base=reader.base)
    except HospitalDataError as problem:
        raise AppointmentReadUnavailable(problem.state) from None
    except (ValueError, OSError, http.client.HTTPException):
        raise AppointmentReadUnavailable("invalid") from None


def _slot(record: Appointment) -> VisitSlot:
    return {"day": record["day"], "time": record["time"], "place": record["place"]}


def _eligible(bundle: dict, subject: str) -> list[Appointment]:
    result = read_appointments(bundle, subject)
    if result["limited"] or result["identity"]:
        raise WorkflowError(409, "医院预约的归属或读取范围还无法确认。请先在医院系统核对。")
    day = today().isoformat()
    return sorted(
        (item for item in result["appointments"] if item["status"] == "booked" and item["day"] >= day
         and item["time"] and item["place"]),
        key=lambda item: (item["day"], item["time"], item["place"], item["id"]),
    )


def _authority(reader: HospitalReader, subject: str, record: Appointment, *, pinned: bool) -> VisitAuthority:
    slot = _slot(record)
    namespace = hospital_namespace(reader.base)
    material: list[object] = [record["id"], slot]
    if pinned:
        material.extend((namespace, subject, record.get("scheduling", {})))
    fingerprint = hashlib.sha256(
        json.dumps(material, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    source: VisitAuthority = {"namespace": namespace, "subject": subject, "fingerprint": fingerprint,
                              "slot": slot, "reference": record["id"]}
    if pinned:
        source["pinned"] = True
    return source


def read_visit(
    reader: HospitalReader, subject: str, *, existing_plan: bool = False, reference: str = "", pinned: bool = True,
) -> VisitAuthority:
    check_visit_reference(reference)
    bundle = _read_schedule(reader, subject, scheduling=bool(reference))
    if reference:
        try:
            record = next((item for item in _eligible(bundle, subject) if item["id"] == reference), None)
        except WorkflowError:
            raise SelectedAppointmentChanged() from None
        if record is None:
            raise SelectedAppointmentChanged()
        return _authority(reader, subject, record, pinned=pinned)
    result = work_case("复诊预约", bundle, subject, ignore_cancelled_history=existing_plan)
    record = result["candidate"]
    if not record or not all(_slot(record).values()):
        raise WorkflowError(409, "医院系统中还没有唯一、完整的有效安排。请先在医院系统核对。")
    return _authority(reader, subject, record, pinned=False)


def read_bound_visit(reader: HospitalReader, bound: VisitAuthority) -> VisitAuthority:
    return read_visit(reader, bound["subject"], reference=bound["reference"], pinned=bool(bound.get("pinned")))


def offer_visits(
    reader: HospitalReader, subject: str, *, preferred: str = "", reference: str = "",
) -> tuple[VisitAuthority | None, list[VisitChoice]]:
    check_visit_reference(reference)
    bundle = _read_schedule(reader, subject, scheduling=True)
    records = _eligible(bundle, subject)
    if not records:
        raise WorkflowError(409, "暂未读到日期、时间和地点齐全的有效预约。请先在医院系统核对。")
    selected = next((item for item in records if item["id"] == (reference or preferred)), None)
    if reference and not selected:
        raise SelectedAppointmentChanged()
    if not selected and len(records) == 1:
        candidate = work_case("复诊预约", bundle, subject, ignore_cancelled_history=bool(preferred))["candidate"]
        selected = records[0] if candidate and candidate["id"] == records[0]["id"] else None
    choices: list[VisitChoice] = [
        {"reference": item["id"], "slot": _slot(item), "labels": item.get("scheduling", {}).get("labels", [])}
        for item in records
    ]
    return _authority(reader, subject, selected, pinned=True) if selected else None, choices


def hospital_plan_fields(fields: dict[str, str], source: VisitAuthority) -> dict[str, str]:
    return {**fields, "appointment": source["slot"]["day"], "provenance": "院内预约 · " + source["reference"]}


def manual_slot(day: str, instruction: str) -> VisitSlot:
    times, places = _markers(instruction, "time"), _markers(instruction, "place")
    return {"day": day, "time": times[0]["value"] if len(times) == 1 else "",
            "place": re.split(r"[:：]", places[0]["quote"], maxsplit=1)[1].strip() if len(places) == 1 else ""}


def phone(contact: str) -> str:
    match = CONTACT.search(contact)
    return re.sub(r"[ -]", "", match[0]) if match else ""


def appointment_question(question: str) -> str:
    if re.search(r"改期|改时间|改预约|取消预约|怎么联系|电话|联系谁|找谁|人工", question):
        return "contact"
    if re.search(r"准备|带什么|带哪|要带|注意事项|出院(?:小结|须知|说明).{0,12}(?:写了什么|说什么|要做什么|怎么做)", question):
        return "preparation"
    if re.search(r"几点|什么时候|复诊时间|报到时间|哪天|几号|周几|哪儿|哪里|在哪|地点|去哪个|怎么走|在哪儿", question):
        return "appointment"
    return ""
