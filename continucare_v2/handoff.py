"""A bounded follow-up handoff agent. It can run without a web process."""

import http.client
import json
import re
import ssl
import unicodedata
from datetime import UTC, date, datetime, time
from decimal import Decimal, InvalidOperation
from threading import Lock
from time import monotonic
from typing import Literal, NotRequired, TypedDict
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo

from .alignment import VISIT_FIELDS, FocusProvider, _markers, compare, source_lines

PATIENT_REF = re.compile(r"[A-Za-z0-9.-]{1,64}")
DISCHARGE_SYSTEM = "http://loinc.org"
DISCHARGE_CODE = "18842-5"
DIAGNOSTIC_REPORT_CATEGORY_SYSTEM = "http://terminology.hl7.org/CodeSystem/v2-0074"
DIAGNOSTIC_REPORT_CATEGORY_TOKENS = {
    code: f"{DIAGNOSTIC_REPORT_CATEGORY_SYSTEM}|{code}" for code in ("RAD", "EC", "PF", "LAB")
}
DEFAULT_FOLLOWUP_FORM = "urn:continucare:followup"
SHANGHAI = ZoneInfo("Asia/Shanghai")
PAPER_AMBIGUITY = re.compile(r"改期|改约|已划除|原约|待回电|待确定|取消|无[须需]报到|不用到诊|[？?]")
BLOCKERS = {
    "limited": "读取结果不完整，补齐医院系统记录后再继续。",
    "identity": "先核对这份材料属于哪一次就诊。",
    "inactive": "医院记录显示此安排已取消或停止，请核对最新安排。",
    "expired": "该安排日期已过，请重读医院系统或补上新安排。",
    "multiple": "系统有多条当前预约，先核对本次交班对应哪一条。",
    "paper": "请对照纸面核对受影响的日期、时间或地点。",
    "conflict": "两处原文不同，请核对当前有效安排。",
    "missing": "请补齐可核实的预约日期和时间。",
}

Status = Literal["ready", "review", "blocked"]


class Evidence(TypedDict):
    id: str
    origin: str
    quote: str


class Appointment(TypedDict):
    id: str
    day: str
    time: str
    place: str
    quote: str
    status: str
    scheduling: NotRequired[dict]


class ReadResult(TypedDict):
    appointments: list[Appointment]
    limited: bool
    identity: bool


class Attachment(TypedDict):
    label: str
    text: str
    related: bool
    reviewed: bool
    historical: NotRequired[bool]


class CaseResult(TypedDict):
    case: str
    state: Status
    reason: str
    question: str
    candidate: Appointment | None
    citations: list[Evidence]
    trace: list[str]


def today() -> date:
    return datetime.now(SHANGHAI).date()


def _participants(resource: dict) -> list[dict]:
    participants = resource.get("participant")
    return [
        value["actor"] for value in participants
        if isinstance(value, dict) and isinstance(value.get("actor"), dict)
    ] if isinstance(participants, list) else []


SCHEDULING_CONCEPTS = ("serviceCategory", "serviceType", "specialty")
SCHEDULING_ACTOR = re.compile(r"(?:HealthcareService|Practitioner|PractitionerRole|Location)/[A-Za-z0-9.-]{1,64}")
APPOINTMENT_ACTOR = re.compile(r"((?:Patient|HealthcareService|Practitioner|PractitionerRole|Location)/[A-Za-z0-9.-]{1,64})(?:/_history/[A-Za-z0-9.-]{1,64})?")


def _schedule_text(value: object) -> str:
    if not isinstance(value, str) or len(value) > 160 or not value.isprintable():
        return ""
    return value.strip()


def _scheduling_details(resource: dict, actors: list[dict]) -> dict:
    """Use only fields that distinguish an appointment when its time and place are identical."""
    labels: list[str] = []
    concepts: set[tuple] = set()
    for field in SCHEDULING_CONCEPTS:
        values = resource.get(field)
        for item in values if isinstance(values, list) else ():
            if not isinstance(item, dict):
                continue
            codes = item.get("coding")
            codings = sorted({
                tuple(_schedule_text(code.get(key)) for key in ("system", "code", "display"))
                for code in (codes if isinstance(codes, list) else ()) if isinstance(code, dict)
            } - {("", "", "")})
            text = _schedule_text(item.get("text"))
            if text or codings:
                concepts.add((field, text, tuple(codings)))
                labels.extend([text] if text else [display for _, _, display in codings if display])
    participants: list[tuple[str, str]] = []
    for actor in actors:
        reference = actor.get("reference")
        if not isinstance(reference, str) or len(reference) > 240:
            continue
        kind = _absolute_actor(reference)
        if not SCHEDULING_ACTOR.fullmatch(reference) and not (kind and SCHEDULING_ACTOR.fullmatch(kind)):
            continue
        display = _schedule_text(actor.get("display"))
        participants.append((reference, display))
        if display and not (kind or reference).startswith("Location/"):
            labels.append(display)
    participants = sorted(set(participants))
    return {"concepts": sorted(concepts), "participants": participants, "labels": sorted(set(labels))}


def _absolute_actor(reference: str) -> str:
    try:
        parsed = urlsplit(reference)
    except ValueError:
        return ""
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.query or parsed.fragment or parsed.username:
        return ""
    candidate = re.search(r"/" + APPOINTMENT_ACTOR.pattern + r"$", parsed.path)
    return candidate[1] if candidate else ""


def _appointment_actor(actor: dict, base: str) -> dict:
    reference = actor.get("reference")
    if not isinstance(reference, str):
        return actor
    candidate = APPOINTMENT_ACTOR.fullmatch(reference)
    if candidate is None and base and reference.startswith(base.rstrip("/") + "/"):
        candidate = APPOINTMENT_ACTOR.fullmatch(reference[len(base.rstrip("/")) + 1:])
    # Preserve references from other FHIR bases to detect duplicate or unresolved patients.
    return {**actor, "reference": candidate[1]} if candidate else actor


def _appointment_subjects(actors: list[dict]) -> set[str]:
    subjects = set()
    for actor in actors:
        reference = actor.get("reference")
        if isinstance(reference, str) and re.fullmatch(r"Patient/[A-Za-z0-9.-]{1,64}", reference):
            subjects.add(reference)
            continue
        if actor.get("type") in ("Patient", "http://hl7.org/fhir/StructureDefinition/Patient",
                                "https://hl7.org/fhir/StructureDefinition/Patient") or (
            isinstance(reference, str) and re.search(r"(?:^|/)Patient(?:/|$)", reference)
        ):
            subjects.add("unresolved")
    return subjects


def compact_bundle(raw: dict, subject: str, *, scheduling: bool = False, base: str = "") -> dict:
    """Persist the authorized scheduling projection, excluding unrelated records and extras."""
    if raw.get("resourceType") != "Bundle" or raw.get("type") != "searchset":
        return {}
    entries, links = raw.get("entry", []), raw.get("link", [])
    if not isinstance(entries, list) or len(entries) > 100 or not isinstance(links, list):
        return {}
    total = raw.get("total")
    if ("total" in raw and (type(total) is not int or total < len(entries))) or any(
        not isinstance(link, dict) or not isinstance(link.get("relation"), str) or not link["relation"].strip()
        for link in links
    ):
        return {}
    safe: list[dict] = []
    for entry in entries:
        resource = entry.get("resource") if isinstance(entry, dict) else None
        if not isinstance(resource, dict) or resource.get("resourceType") != "Appointment":
            safe.append({})
            continue
        actors = [_appointment_actor(actor, base) for actor in _participants(resource)]
        actual = _appointment_subjects(actors)
        reduced: dict = {"resourceType": "Appointment", "id": "rejected-scope", "status": "unknown"}
        full_url = entry.get("fullUrl")
        if base and isinstance(full_url, str) and full_url.startswith(("http://", "https://")) \
                and full_url != f"{base.rstrip('/')}/Appointment/{resource.get('id', '')}":
            safe.append({"resource": reduced})
            continue
        if actual == {"Patient/" + subject}:
            if not isinstance(resource.get("id"), str) or not PATIENT_REF.fullmatch(resource["id"]):
                safe.append({})
                continue
            if not isinstance(resource.get("status"), str) or len(resource["status"]) > 50:
                safe.append({})
                continue
            for key in ("id", "start", "status"):
                value = resource.get(key)
                if isinstance(value, str) and len(value) <= 100:
                    reduced[key] = value
            meta = resource.get("meta")
            if isinstance(meta, dict):
                reduced["meta"] = {
                    key: meta[key] for key in ("lastUpdated", "versionId")
                    if isinstance(meta.get(key), str) and len(meta[key]) <= 100
                }
            reduced["participant"] = [{"actor": {"reference": "Patient/" + subject}}] + [
                {"actor": {"reference": actor["reference"], "display": _schedule_text(actor["display"])}}
                for actor in actors if isinstance(actor.get("reference"), str)
                and actor["reference"].startswith("Location/") and len(actor["reference"]) <= 100
                and isinstance(actor.get("display"), str) and len(actor["display"]) <= 120
            ]
            if scheduling:
                reduced["_scheduling"] = _scheduling_details(resource, actors)
        safe.append({"resource": reduced})
    partial = type(total) is int and total > len(entries)
    return {
        "resourceType": "Bundle", "type": "searchset", "entry": safe,
        "link": [{"relation": "next"}] if partial or any(
            link["relation"].strip().casefold() == "next" for link in links
        )
        else [],
    }


def _appointment(resource: dict, reference: str) -> Appointment:
    exact_start = ""
    try:
        raw = resource.get("start", "")
        if not isinstance(raw, str) or not raw:
            raise ValueError
        stamp = datetime.fromisoformat(raw)
        if stamp.tzinfo is None:
            raise ValueError
        local = stamp.astimezone(SHANGHAI)
        exact_start = stamp.astimezone(UTC).isoformat()
        day, time = local.date().isoformat(), local.strftime("%H:%M")
    except (ValueError, OverflowError):
        day, time = "", ""
    addresses = {
        item["display"] for item in _participants(resource)
        if isinstance(item.get("reference"), str) and item["reference"].startswith("Location/")
        and isinstance(item.get("display"), str) and item["display"].strip()
    }
    place = next(iter(addresses)) if len(addresses) == 1 else ""
    status = resource["status"]
    result: Appointment = {
        "id": reference, "day": day, "time": time, "place": place, "status": status,
        "quote": "\n".join(line for line in [
            f"状态：{status}", f"复诊日期：{day}" if day else "", f"报到时间：{time}" if time else "",
            f"到诊地点：{place}" if place else "",
        ] if line),
    }
    if isinstance(details := resource.get("_scheduling"), dict):
        result["scheduling"] = {**details, "instant": exact_start}
    return result


def read_appointments(bundle: dict | None, identity: str) -> ReadResult:
    output: ReadResult = {"appointments": [], "limited": False, "identity": False}
    if bundle is None:
        return output
    if bundle.get("resourceType") != "Bundle" or bundle.get("type") != "searchset":
        output["limited"] = True
        return output
    entries = bundle.get("entry", [])
    links = bundle.get("link", [])
    if not isinstance(entries, list) or len(entries) > 100 or not isinstance(links, list):
        output["limited"] = True
        return output
    total = bundle.get("total")
    output["limited"] = (type(total) is int and total > len(entries)) or any(
        isinstance(link, dict) and link.get("relation") == "next" for link in links
    )
    seen: dict[str, tuple[Appointment, datetime | None]] = {}
    for entry in entries:
        resource = entry.get("resource") if isinstance(entry, dict) else None
        if not isinstance(resource, dict) or resource.get("resourceType") != "Appointment":
            output["limited"] = True
            continue
        identifier = resource.get("id")
        status = resource.get("status")
        if not isinstance(identifier, str) or not PATIENT_REF.fullmatch(identifier) or not isinstance(status, str):
            output["limited"] = True
            continue
        subjects = {
            item["reference"] for item in _participants(resource)
            if isinstance(item.get("reference"), str) and item["reference"].startswith("Patient/")
        }
        if subjects != {"Patient/" + identity}:
            output["identity"] = True
            continue
        reference = "Appointment/" + identifier
        record = _appointment(resource, reference)
        meta = resource.get("meta")
        version = _revision_time(meta.get("lastUpdated")) if isinstance(meta, dict) else None
        previous = seen.get(reference)
        if previous is not None and record != previous[0]:
            if previous[1] is None or version is None or version == previous[1]:
                output["limited"] = True
                continue
            if version < previous[1]:
                continue
        if previous is None or previous[0] != record or (
            version is not None and (previous[1] is None or version > previous[1])
        ):
            seen[reference] = record, version
    output["appointments"] = [record for record, _ in seen.values()]
    return output


def _revision_time(text: object) -> datetime | None:
    if not isinstance(text, str):
        return None
    try:
        value = datetime.fromisoformat(text)
        return value if value.tzinfo is not None else None
    except ValueError:
        return None


def _paper_candidate(attachment: Attachment) -> Appointment | None:
    text = attachment["text"]
    day_rows, time_rows, place_rows = (_markers(text, name) for name in ("date", "time", "place"))
    if len(day_rows) != 1 or len(day_rows[0]["value"]) != 10 or len(time_rows) != 1 or len(place_rows) > 1:
        return None
    return {
        "id": "reviewed-material", "status": "reviewed",
        "day": day_rows[0]["value"], "time": time_rows[0]["value"],
        "place": "",
        "quote": "\n".join(value["quote"] for value in [day_rows[0], time_rows[0], *place_rows[:1]]),
    }


def work_case(
    case: str, bundle: dict | None, subject: str, attachment: Attachment | None = None,
    focus: FocusProvider | None = None, *, on: date | None = None, allow_his_after_check: bool = False,
    ignore_cancelled_history: bool = False,
) -> CaseResult:
    stamp = (on or today()).isoformat()
    result = read_appointments(bundle, subject)
    trace = ["读取医院安排" if bundle is not None else "等待医院安排", "核对预约状态与患者归属"]
    sources: list[Evidence] = []
    status: Status = "review"
    reason = "missing"
    question = ""
    candidate: Appointment | None = None
    current = [a for a in result["appointments"] if (not a["day"] or a["day"] >= stamp)
               and not (ignore_cancelled_history and a["status"] == "cancelled")]
    active = [a for a in current if a["status"] == "booked"]
    for item in current:
        sources.append({"id": item["id"], "origin": "医院系统", "quote": item["quote"]})
    if attachment:
        sources.append({"id": "local-source", "origin": attachment["label"], "quote": attachment["text"]})
        trace.append("核对补充材料范围")
    # Never let a paper supplement silently override the hospital's current record.
    normalized_paper = unicodedata.normalize("NFKC", attachment["text"]) if attachment else ""
    identifiers = re.findall(r"(?m)^\s*患者(?:编号|标识)\s*:\s*([A-Za-z0-9.-]+)", normalized_paper)
    if result["identity"] or attachment and (not attachment["related"] or set(identifiers) - {subject}):
        status, reason = "blocked", "identity"
    elif result["limited"]:
        status, reason = "blocked", "limited"
    elif any(a["status"] in {"cancelled", "noshow", "entered-in-error"} for a in current):
        status, reason = "blocked", "inactive"
    elif len(current) > 1:
        reason = "multiple"
    elif current and not active:
        reason = "missing"
    elif attachment and not attachment.get("historical") and (
        not attachment["reviewed"]
        or (PAPER_AMBIGUITY.search(normalized_paper) and (active or _markers(attachment["text"], "time")))
    ):
        reason = "paper"
    elif len(active) == 1:
        candidate = active[0]
        if not candidate["day"] or not candidate["time"]:
            candidate = None
        elif attachment and not attachment.get("historical"):
            comparison = compare(candidate["quote"], attachment["text"], focus)
            trace.append("比较日期、时间与地点的原文")
            uncertain = any(
                sum(pattern.fullmatch(line) is not None for line in source_lines(attachment["text"]))
                != len(_markers(attachment["text"], facet))
                or len(_markers(attachment["text"], facet)) > 1
                for facet, pattern in VISIT_FIELDS.items()
            )
            if uncertain:
                candidate, reason = None, "paper"
            elif comparison["differences"] and not allow_his_after_check:
                candidate = None
                reason = "conflict"
                item = next((d for d in comparison["differences"] if d["id"] == comparison["focus"]), None)
                if item is not None:
                    question = f"两份材料中的{item['label']}不同。请核对目前有效的医院安排。"
            elif comparison["differences"]:
                trace.append("采纳人工核对过的医院记录")
    elif attachment and not attachment.get("historical"):
        candidate = _paper_candidate(attachment)
        if candidate and candidate["day"] < stamp:
            candidate = None
    if candidate:
        status, reason = "ready", ""
    trace += ["校验可执行字段", "生成候选交班条目" if candidate else "暂停并给出缺口"]
    return {
        "case": case, "state": status, "reason": reason, "question": question or BLOCKERS.get(reason, ""),
        "candidate": candidate, "citations": sources, "trace": trace,
    }


HospitalReadError = Literal["offline", "denied", "invalid"]
AppointmentReadOutcome = Literal["responded", "offline", "denied", "invalid"]
APPOINTMENT_OBSERVATION_SECONDS = 15 * 60


class AppointmentReadObservation(TypedDict):
    state: Literal["not_observed"] | AppointmentReadOutcome
    observed_at: str | None


class HospitalDataError(ValueError):
    def __init__(self, state: HospitalReadError):
        self.state: HospitalReadError = state
        super().__init__("医院接口暂不可用或结果无法核实。")


class HospitalReader:
    """Read one authorized patient scope. No write or server-followed pagination."""

    def __init__(self, base: str, token: str = "", *, followup_form: str = DEFAULT_FOLLOWUP_FORM):
        parsed = urlsplit(base)
        if (
            parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.query or parsed.fragment
            or parsed.username or parsed.password or (parsed.scheme == "http" and parsed.hostname != "127.0.0.1")
            or (token and not re.fullmatch(r"[!-~]{1,1000}", token))
        ):
            raise ValueError("医院接口需为 HTTPS 或本机地址。")
        form = urlsplit(followup_form)
        if not re.fullmatch(r"[!-~]{1,240}", followup_form) or not (
            form.scheme == "urn" and form.path or form.scheme in {"http", "https"} and form.netloc
        ):
            raise ValueError("随访问卷配置需要唯一的 FHIR canonical。")
        self.base, self.token, self.followup_form = base, token, followup_form
        self._appointment_lock = Lock()
        self._appointment_sequence = 0
        self._latest_appointment: tuple[int, float, datetime, AppointmentReadOutcome] | None = None
        _ = parsed.port

    def read(self, subject: str) -> dict:
        if not PATIENT_REF.fullmatch(subject):
            raise ValueError("请输入从医院端选定的患者标识。")
        start = datetime.combine(today(), time.min, tzinfo=SHANGHAI)
        with self._appointment_lock:
            self._appointment_sequence += 1
            sequence = self._appointment_sequence
        try:
            result = self._fetch("Appointment", {"patient": "Patient/" + subject, "_count": 50,
                                                 "date": "ge" + start.isoformat()})
        except HospitalDataError as problem:
            self._observe_appointment(sequence, problem.state)
            raise
        self._observe_appointment(sequence, "responded")
        return result

    def _observe_appointment(self, sequence: int, outcome: AppointmentReadOutcome) -> None:
        with self._appointment_lock:
            if self._latest_appointment is None or sequence > self._latest_appointment[0]:
                now = datetime.now(UTC)
                # Keep the terminal signal coarse and independent of the read's subject or payload.
                bucket = now.replace(minute=now.minute // 5 * 5, second=0, microsecond=0)
                self._latest_appointment = sequence, monotonic(), bucket, outcome

    def appointment_observation(self) -> AppointmentReadObservation:
        with self._appointment_lock:
            observed = self._latest_appointment
            if observed is None or monotonic() - observed[1] >= APPOINTMENT_OBSERVATION_SECONDS:
                return {"state": "not_observed", "observed_at": None}
            return {"state": observed[3], "observed_at": observed[2].isoformat()}

    def clinical(
        self, subject: str, resource: Literal["DocumentReference", "QuestionnaireResponse", "DiagnosticReport"],
        *, category: str = "RAD",
    ) -> dict:
        if not PATIENT_REF.fullmatch(subject) or resource not in {"DocumentReference", "QuestionnaireResponse", "DiagnosticReport"}:
            raise HospitalDataError("invalid")
        params: dict[str, str | int] = {"patient": "Patient/" + subject, "_count": 30}
        if resource == "QuestionnaireResponse":
            params["questionnaire"] = self.followup_form
        elif resource == "DiagnosticReport":
            if not isinstance(category, str) or category not in DIAGNOSTIC_REPORT_CATEGORY_TOKENS:
                raise HospitalDataError("invalid")
            params.update({"category": DIAGNOSTIC_REPORT_CATEGORY_TOKENS[category], "_total": "accurate",
                           "status": "final,amended,corrected"})
        else:
            params["type"] = f"{DISCHARGE_SYSTEM}|{DISCHARGE_CODE}"
        return self._fetch(resource, params)

    def patient_identity(self, subject: str) -> dict:
        if not PATIENT_REF.fullmatch(subject):
            raise HospitalDataError("invalid")
        return self._fetch("Patient/" + subject, {}, expected="Patient")

    def _fetch(self, resource: str, params: dict[str, str | int], *, expected: str = "Bundle") -> dict:
        parsed = urlsplit(self.base)
        host = parsed.hostname
        if not host:
            raise ValueError("医院接口缺少地址。")
        connect = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        client = connect(host, parsed.port, timeout=5)
        # A previously empty search may otherwise hide a newly scheduled or filed result.
        headers = {"Accept": "application/fhir+json, application/json", "Cache-Control": "no-cache"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        try:
            path = parsed.path.rstrip("/") + "/" + resource + ("?" + urlencode(params) if params else "")
            client.request("GET", path, headers=headers)
            response = client.getresponse()
            if response.status in {401, 403}:
                raise HospitalDataError("denied")
            if response.status in {408, 429, 500, 502, 503, 504}:
                raise HospitalDataError("offline")
            if response.status != 200:
                raise HospitalDataError("invalid")
            encoded = response.read(819_201)
            if len(encoded) > 819_200:
                raise HospitalDataError("invalid")
            payload = json.loads(encoded, parse_float=Decimal if resource == "QuestionnaireResponse" else None)
            if not isinstance(payload, dict) or payload.get("resourceType") != expected:
                raise HospitalDataError("invalid")
            return payload
        except (ssl.SSLError, json.JSONDecodeError, UnicodeError, RecursionError, InvalidOperation):
            raise HospitalDataError("invalid") from None
        except (OSError, http.client.RemoteDisconnected):
            raise HospitalDataError("offline") from None
        except http.client.HTTPException:
            raise HospitalDataError("invalid") from None
        finally:
            client.close()
