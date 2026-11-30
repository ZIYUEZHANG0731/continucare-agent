"""One-time access from a nurse's bedside receipt to a patient's phone."""

import base64
import importlib.util
import io
import ipaddress
import json
import re
import secrets
import sqlite3
from time import time
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from .store import WorkflowError, token_hash

if TYPE_CHECKING:
    from .pilot_store import PilotStore

BEDSIDE_SECONDS = 90


def _private_https(origin: str) -> bool:
    parsed = urlsplit(origin)
    host = (parsed.hostname or "").removesuffix(".").lower()
    if parsed.scheme != "https" or not host or host == "localhost" or host.endswith(".localhost"):
        return False
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        last_label = host.rsplit(".", 1)[-1]
        return "." in host and not re.fullmatch(r"(?:[0-9]+|0x[0-9a-f]*)", last_label)
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return not (address.is_loopback or address.is_unspecified or address.is_link_local)


def _invalid_code() -> WorkflowError:
    return WorkflowError(401, "此扫码入口已失效。请让护士重新显示，或使用原邀请链接。")


def expire_bedside_codes(db: sqlite3.Connection, current: int) -> None:
    db.execute("DELETE FROM followup_bedside_codes WHERE expires_at<=?", (current,))


class BedsideAccess:
    def __init__(self, store: "PilotStore", origin: str):
        self.store = store
        self.origin = origin
        self.ready = _private_https(origin) and importlib.util.find_spec("segno") is not None

    def _proof(self, db: sqlite3.Connection, nurse: sqlite3.Row, visit: str, revision: int,
               expected_invitation: str | None = None) -> tuple[str, str]:
        row = self.store._visit(db, nurse, visit)
        self.store._plan_open(row, revision)
        self.store._require_referral_doctor(db, row)
        invitation = db.execute(
            """SELECT request_id,actor_id,revision FROM invitation_requests WHERE visit_id=? ORDER BY rowid DESC LIMIT 1""",
            (visit,),
        ).fetchone()
        if (not row["invitation_at"] or not invitation or invitation["actor_id"] != nurse["id"]
                or invitation["revision"] != revision or (expected_invitation and invitation["request_id"] != expected_invitation)):
            raise WorkflowError(409, "邀请回执已有更新。请在当前随访重新打开患者入口。")
        patient = db.execute("SELECT id,credential_hash FROM accounts WHERE id=? AND revoked_at IS NULL",
                             (row["patient_id"],)).fetchone()
        if not patient:
            raise WorkflowError(409, "患者入口已停用。")
        assignment = db.execute(
            "SELECT nurse_basis,doctor_basis FROM followup_staffing_current WHERE id=?", (visit,),
        ).fetchone()
        if assignment is None:
            raise WorkflowError(409, "随访团队待核对。")
        bound = self.store._bound_source(db, visit, revision)
        grants = []
        if bound:
            if not self.store._bound_granted(db, row, bound):
                raise WorkflowError(409, "医护授权有更新。请核对当前随访团队。")
            grants = [item["grant_id"] for item in db.execute(
                """SELECT grant_id FROM hospital_followup_grants
                   WHERE account_id IN (?,?) AND namespace=? AND subject=? ORDER BY account_id""",
                (row["nurse_id"], row["coordinator_id"], bound["namespace"], bound["subject"]),
            )]
        material = [visit, revision, nurse["id"], row["coordinator_id"], list(assignment), grants,
                    invitation["request_id"], patient["id"], patient["credential_hash"]]
        return patient["id"], token_hash(json.dumps(material, separators=(",", ":")))

    def create(self, token: str, visit: str, revision: int, invitation: str) -> tuple[str, int]:
        if not self.ready:
            raise WorkflowError(404, "当前工作台使用原邀请链接。")
        with self.store.tx(write=True) as db:
            nurse = self.store._actor(db, token, "nurse")
            _, proof = self._proof(db, nurse, visit, revision, invitation)
            now = int(time())
            expire_bedside_codes(db, now)
            raw, expires = secrets.token_urlsafe(32), now + BEDSIDE_SECONDS
            db.execute(
                """INSERT INTO followup_bedside_codes (visit_id,code_hash,nurse_id,revision,proof,expires_at)
                   VALUES (?,?,?,?,?,?)
                   ON CONFLICT(visit_id) DO UPDATE SET code_hash=excluded.code_hash,nurse_id=excluded.nurse_id,
                       revision=excluded.revision,proof=excluded.proof,expires_at=excluded.expires_at,
                       redeemed_session_hash=NULL,redeemed_scan_hash=NULL,can_recover=0""",
                (visit, token_hash(raw), nurse["id"], revision, proof, expires),
            )
            self.store._audit(db, nurse["id"], visit, "created_bedside_invite")
            return raw, expires

    def image(self, token: str, visit: str, revision: int, invitation: str) -> dict[str, str | int]:
        raw, expires = self.create(token, visit, revision, invitation)
        from segno import make_qr

        output = io.BytesIO()
        make_qr(self.origin + "/preparation#bedside=" + raw, error="m").save(output, kind="png", scale=6, border=4)
        return {"png": base64.b64encode(output.getvalue()).decode("ascii"),
                "expires_at": expires, "valid_for": max(0, expires - int(time()))}

    def redeem(self, raw: str, scan: str, current_session: str, reminder_device: str) -> tuple[str, str]:
        if not self.ready:
            raise _invalid_code()
        with self.store.tx(write=True) as db:
            now = int(time())
            code = db.execute("SELECT * FROM followup_bedside_codes WHERE code_hash=? AND expires_at>?",
                              (token_hash(raw), now)).fetchone()
            if code is None:
                raise _invalid_code()
            nurse = db.execute(
                """SELECT a.id,r.kind AS role FROM accounts a JOIN staff_roles r ON r.account_id=a.id
                   WHERE a.id=? AND a.revoked_at IS NULL AND r.kind='nurse'""", (code["nurse_id"],),
            ).fetchone()
            if not nurse:
                raise _invalid_code()
            try:
                patient, proof = self._proof(db, nurse, code["visit_id"], code["revision"])
            except WorkflowError:
                raise _invalid_code() from None
            if not secrets.compare_digest(proof, code["proof"]):
                raise _invalid_code()
            existing = None
            if current_session:
                try:
                    existing = self.store._actor(db, current_session)["id"]
                except WorkflowError:
                    pass
            scan_hash = token_hash(scan)
            previous = code["redeemed_session_hash"]
            if previous:
                if not secrets.compare_digest(scan_hash, code["redeemed_scan_hash"]):
                    raise _invalid_code()
                if existing == patient and secrets.compare_digest(token_hash(current_session), previous):
                    return current_session, patient
            if existing and existing != patient:
                raise WorkflowError(409, "此设备已登录另一个账号。请用患者自己的手机扫码，或回到原工作区退出后再扫。")
            if previous:
                if existing or not code["can_recover"] or not db.execute(
                    "DELETE FROM account_sessions WHERE token_hash=? AND account_id=? AND expires>?",
                    (previous, patient, now),
                ).rowcount:
                    raise _invalid_code()
                db.execute("DELETE FROM followup_push_device_sessions WHERE session_hash=?", (previous,))
            value = current_session if existing == patient else self.store._issue_session(db, patient, reminder_device)
            db.execute(
                """UPDATE followup_bedside_codes SET redeemed_session_hash=?,redeemed_scan_hash=?,can_recover=?
                   WHERE visit_id=?""",
                (token_hash(value), scan_hash, int(not previous and not existing), code["visit_id"]),
            )
            event = "recovered_bedside_invite" if previous else "redeemed_bedside_invite"
            self.store._audit(db, patient, code["visit_id"], event)
            return value, patient
