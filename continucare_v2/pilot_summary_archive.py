"""Explicit delivery of an immutable follow-up summary to a configured FHIR inbox."""

import base64
import http.client
import json
import sqlite3
from dataclasses import dataclass, field
from threading import Lock
from urllib.parse import urlencode, urlsplit

from .discharge import VisitAuthority, hospital_namespace
from .handoff import PATIENT_REF, HospitalReader
from .pilot_store import PilotStore
from .pilot_summary import printable
from .store import WorkflowError, utc_now

IDENTIFIER = "urn:continu-care:signed-followup-summary"
LIMIT = 2_000_000
ATTACHMENT_TYPE = "text/html"


@dataclass(frozen=True)
class SignedArchive:
    summary: str
    patient: str
    appointment: str
    signed_at: str
    contents: bytes

    @property
    def query(self) -> str:
        return urlencode({"identifier": f"{IDENTIFIER}|{self.summary}"})

    def document(self) -> dict:
        return {
            "resourceType": "DocumentReference",
            "identifier": [{"system": IDENTIFIER, "value": self.summary}],
            "status": "current",
            "docStatus": "final",
            "subject": {"reference": self.patient},
            "date": self.signed_at,
            "context": {"related": [{"reference": self.appointment}]},
            "content": [{"attachment": {
                "contentType": ATTACHMENT_TYPE,
                "title": "已签院外随访小结",
                "data": base64.b64encode(self.contents).decode("ascii"),
            }}],
        }


class ArchiveUncertain(Exception):
    """The recipient or its response could not be verified."""


class ArchiveConflict(Exception):
    """A matching identifier resolves to a different or ambiguous document."""


@dataclass(frozen=True)
class HospitalSummaryArchive:
    # Reuse the read configuration's validated hospital address without enabling writes on its reader.
    hospital: HospitalReader
    token: str = field(default="", repr=False)

    def __post_init__(self) -> None:
        HospitalReader(self.hospital.base, self.token)

    @property
    def namespace(self) -> str:
        return hospital_namespace(self.hospital.base)

    def _request(self, method: str, tail: str, body: dict | None = None, condition: str = "") -> dict:
        parsed = urlsplit(self.hospital.base)
        connect = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        host = parsed.hostname
        if not host:
            raise ValueError("医院接口缺少地址。")
        client = connect(host, parsed.port, timeout=3)
        headers = {"Accept": "application/fhir+json, application/json"}
        if method == "GET" and tail.startswith("DocumentReference?"):
            # Read-after-write verification must revalidate the pre-submission empty search.
            headers["Cache-Control"] = "no-cache"
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        encoded = None
        if body is not None:
            headers["Content-Type"] = "application/fhir+json"
            headers["If-None-Exist"] = condition
            headers["Prefer"] = "return=minimal"
            encoded = json.dumps(body).encode("utf-8")
            if len(encoded) > LIMIT:
                raise WorkflowError(409, "这份小结超过接口可接收的大小，请使用已签小结另行归档。")
        try:
            client.request(method, parsed.path.rstrip("/") + "/" + tail, body=encoded, headers=headers)
            response = client.getresponse()
            if response.status == 412:
                raise ArchiveConflict
            if method == "POST":
                if response.status not in {200, 201}:
                    raise ArchiveUncertain
                return {}
            if response.status != 200:
                raise ArchiveUncertain
            data = response.read(LIMIT + 1)
            if len(data) > LIMIT:
                raise ArchiveUncertain
            payload = json.loads(data)
            if not isinstance(payload, dict):
                raise ArchiveUncertain
            return payload
        except (OSError, http.client.HTTPException, ValueError, RecursionError):
            raise ArchiveUncertain from None
        finally:
            client.close()

    def _supports_conditional_create(self) -> bool:
        metadata = self._request("GET", "metadata")
        if metadata.get("resourceType") != "CapabilityStatement" or metadata.get("fhirVersion") != "4.0.1":
            return False
        rest = metadata.get("rest")
        if not isinstance(rest, list):
            return False
        for section in rest:
            if not isinstance(section, dict) or section.get("mode") != "server" or not isinstance(section.get("resource"), list):
                continue
            for resource in section["resource"]:
                if not isinstance(resource, dict) or resource.get("type") != "DocumentReference":
                    continue
                supported = resource.get("interaction")
                if not isinstance(supported, list):
                    continue
                codes = [item.get("code") for item in supported if isinstance(item, dict)]
                if resource.get("conditionalCreate") is True and "create" in codes and "search-type" in codes:
                    return True
        return False

    def verify(self, packet: SignedArchive) -> str | None:
        bundle = self._request("GET", "DocumentReference?" + packet.query + "&_count=2")
        if bundle.get("resourceType") != "Bundle" or bundle.get("type") != "searchset":
            raise ArchiveUncertain
        links = bundle.get("link", [])
        entries = bundle.get("entry", [])
        if not isinstance(links, list) or not isinstance(entries, list):
            raise ArchiveUncertain
        if any(not isinstance(item, dict) or item.get("relation") == "next" for item in links):
            raise ArchiveConflict
        matches = []
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("resource"), dict):
                raise ArchiveUncertain
            resource = entry["resource"]
            if resource.get("resourceType") != "DocumentReference":
                raise ArchiveConflict
            matches.append(resource)
        if len(matches) > 1 or bundle.get("total", len(matches)) != len(matches):
            raise ArchiveConflict
        if not matches:
            return None
        record = matches[0]
        ref = self.hospital.base.rstrip("/") + "/"
        subject = record.get("subject")
        context = record.get("context")
        identifiers = record.get("identifier")
        if (
            record.get("status") != "current" or record.get("docStatus") != "final"
            or not isinstance(identifiers, list)
            or not any(isinstance(value, dict) and value.get("system") == IDENTIFIER and value.get("value") == packet.summary
                       for value in identifiers)
            or not isinstance(subject, dict) or subject.get("reference") not in (packet.patient, ref + packet.patient)
            or not isinstance(context, dict) or not isinstance(context.get("related"), list)
            or not any(isinstance(value, dict) and value.get("reference") in (packet.appointment, ref + packet.appointment)
                       for value in context["related"])
        ):
            raise ArchiveConflict
        content = record.get("content")
        identity = record.get("id")
        if not isinstance(content, list) or len(content) != 1 or not isinstance(content[0], dict):
            raise ArchiveConflict
        attachment = content[0].get("attachment")
        if not isinstance(attachment, dict) or attachment.get("contentType") != ATTACHMENT_TYPE:
            raise ArchiveConflict
        if attachment.get("data") != base64.b64encode(packet.contents).decode("ascii"):
            raise ArchiveConflict
        if not isinstance(identity, str) or not PATIENT_REF.fullmatch(identity):
            raise ArchiveConflict
        return "DocumentReference/" + identity

    def submit(self, packet: SignedArchive) -> None:
        if not self._supports_conditional_create():
            raise WorkflowError(409, "院内接口未确认支持小结防重复归档，可打开已签小结另行归档。")
        self._request("POST", "DocumentReference", packet.document(), packet.query)


class SummaryArchives:
    def __init__(self, store: PilotStore, destination: HospitalSummaryArchive):
        self.store, self.destination = store, destination
        self._locks = tuple(Lock() for _ in range(16))

    def _load(
        self, db: sqlite3.Connection, token: str, visit: str, summary: str, *, current_only: bool = False,
    ) -> tuple[sqlite3.Row, VisitAuthority, str]:
        actor = self.store._actor(db, token, "doctor")
        row = self.store._visit(db, actor, visit)
        self.store._require_recovered_plan(db, row)
        saved = db.execute(
            "SELECT * FROM followup_signed_summaries WHERE visit_id=? AND id=?", (visit, summary),
        ).fetchone()
        if saved is None:
            raise WorkflowError(404, "找不到可以归档的随访小结。")
        current = self.store._bound_source(db, visit, row["revision"])
        binding = self.store._bound_source(db, visit, saved["revision"])
        if not (
            binding and current and binding["namespace"] == self.destination.namespace
            and (current["namespace"], current["subject"]) == (binding["namespace"], binding["subject"])
            and (not current_only or saved["revision"] == row["revision"])
            and PATIENT_REF.fullmatch(binding["subject"]) and binding["reference"].startswith("Appointment/")
            and PATIENT_REF.fullmatch(binding["reference"][12:])
        ):
            raise WorkflowError(409, "小结与当前院内预约不一致。请核对当前安排，再签署新小结。")
        self.store._hospital_label(db, actor["id"], binding["namespace"], binding["subject"])
        return saved, binding, actor["id"]

    def deliver(self, token: str, visit: str, summary: str, *, write: bool, verify: bool = True) -> dict:
        with self._locks[int(summary[0], 16)]:
            with self.store.tx(write=write) as db:
                saved, binding, actor = self._load(db, token, visit, summary, current_only=write)
                prior = db.execute(
                    """SELECT state,document,checked_at,body FROM followup_summary_archives WHERE summary_id=?""",
                    (summary,),
                ).fetchone()
                if prior and (prior["state"] == "confirmed" or not verify):
                    return {key: prior[key] for key in ("state", "document", "checked_at")}
                if not prior and not write:
                    return {"state": "unsent", "document": None, "checked_at": None}
                body = prior["body"] if prior else printable(dict(saved), None).encode("utf-8")
                packet = SignedArchive(summary, "Patient/" + binding["subject"], binding["reference"], saved["signed_at"], body)
                if not prior:
                    db.execute(
                        """INSERT INTO followup_summary_archives
                           (summary_id,state,body) VALUES (?, 'pending', ?)""", (summary, packet.contents),
                    )
                    self.store._audit(db, actor, visit, "requested_hospital_summary_archive")
            document = None
            try:
                document = self.destination.verify(packet)
                if not document and write:
                    with self.store.tx() as db:
                        self._load(db, token, visit, summary, current_only=True)
                    self.destination.submit(packet)
                    document = self.destination.verify(packet)
                state = "confirmed" if document else ("pending" if write else "not_found")
            except ArchiveUncertain:
                state = "pending"
            except ArchiveConflict:
                state = "conflict"
            checked_at = utc_now()
            with self.store.tx(write=True) as db:
                self._load(db, token, visit, summary)
                db.execute(
                    """UPDATE followup_summary_archives SET state=?,document=?,checked_at=? WHERE summary_id=?
                       AND state<>'confirmed'""", (state, document, checked_at, summary),
                )
                receipt = db.execute(
                    """SELECT state,document,checked_at FROM followup_summary_archives WHERE summary_id=?""",
                    (summary,),
                ).fetchone()
                if state == "confirmed":
                    self.store._audit(db, actor, visit, "confirmed_hospital_summary_archive")
            return dict(receipt)
