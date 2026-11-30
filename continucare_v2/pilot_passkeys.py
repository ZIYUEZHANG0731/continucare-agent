"""Optional patient reauthentication on the pilot's canonical HTTPS origin."""

import secrets
import sqlite3
import time
from ipaddress import ip_address
from typing import Literal
from urllib.parse import urlsplit

from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import (
    parse_authentication_credential_json,
    parse_client_data_json,
    parse_registration_credential_json,
)
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (
    AuthenticatorAttachment,
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from .pilot_store import SESSION_SECONDS, PilotStore
from .store import WorkflowError, token_hash, utc_now

PasskeyPurpose = Literal["enroll", "enter"]
CHALLENGE_SECONDS = 120
RECENT_SECONDS = 600


def _cannot_verify(purpose: PasskeyPurpose) -> WorkflowError:
    return WorkflowError(422 if purpose == "enroll" else 401,
                         "未能通过通行密钥验证。请重试，或打开医院最近发给你的随访邀请。")


class PilotPasskeys:
    challenge_lifetime = CHALLENGE_SECONDS

    def __init__(self, store: PilotStore, origin: str):
        self.store = store
        self.origin = origin
        host = urlsplit(origin).hostname
        if not host or not origin.startswith("https://"):
            raise ValueError("患者通行密钥需要规范 HTTPS 地址。")
        try:
            ip_address(host)
        except ValueError:
            pass
        else:
            raise ValueError("患者通行密钥需要使用站点域名。")
        self.rp_id = host

    @staticmethod
    def _recent_patient(db: sqlite3.Connection, session: str) -> str:
        actor = PilotStore._actor(db, session, "patient")
        expires = db.execute("SELECT expires FROM account_sessions WHERE token_hash=?", (token_hash(session),)).fetchone()[0]
        if expires - SESSION_SECONDS < int(time.time()) - RECENT_SECONDS:
            raise WorkflowError(409, "请先用医院最近发的邀请或访问码重新进入，然后设置通行密钥。")
        return actor["id"]

    @staticmethod
    def _signed_out(db: sqlite3.Connection, session: str) -> None:
        if not session:
            return
        try:
            PilotStore._actor(db, session)
        except WorkflowError as error:
            if error.status == 401:
                return
            raise
        raise WorkflowError(409, "这个浏览器已登录。请先退出当前工作区，再使用通行密钥进入。")

    def status(self, session: str) -> dict[str, bool]:
        with self.store.tx() as db:
            actor = self.store._actor(db, session, "patient")
            return {"registered": db.execute(
                "SELECT 1 FROM patient_passkeys WHERE account_id=? LIMIT 1", (actor["id"],),
            ).fetchone() is not None}

    def clear(self, session: str) -> None:
        with self.store.tx(write=True) as db:
            actor = self.store._actor(db, session, "patient")
            removed = db.execute("DELETE FROM patient_passkeys WHERE account_id=?", (actor["id"],)).rowcount
            db.execute(
                "DELETE FROM passkey_challenges WHERE session_hash IN (SELECT token_hash FROM account_sessions WHERE account_id=?)",
                (actor["id"],),
            )
            if removed:
                self.store._audit(db, actor["id"], None, "patient_passkeys_cleared")

    def options(self, purpose: PasskeyPurpose, session: str, previous: str) -> tuple[str, str]:
        browser = secrets.token_urlsafe(32)
        challenge = secrets.token_bytes(32)
        with self.store.tx(write=True) as db:
            if purpose == "enroll":
                account = self._recent_patient(db, session)
                ids = db.execute(
                    "SELECT credential_id FROM patient_passkeys WHERE account_id=?", (account,),
                ).fetchall()
                if len(ids) >= 8:
                    raise WorkflowError(409, "已达到通行密钥数量上限。可先取消现有通行密钥。")
                options = options_to_json(generate_registration_options(
                    rp_id=self.rp_id, rp_name="ContinuCare 随访", user_name="随访账户",
                    user_display_name="随访账户", user_id=bytes.fromhex(account), challenge=challenge, timeout=60000,
                    exclude_credentials=[PublicKeyCredentialDescriptor(id=row[0]) for row in ids],
                    authenticator_selection=AuthenticatorSelectionCriteria(
                        authenticator_attachment=AuthenticatorAttachment.PLATFORM, resident_key=ResidentKeyRequirement.REQUIRED,
                        user_verification=UserVerificationRequirement.REQUIRED,
                    ),
                ))
            else:
                self._signed_out(db, session)
                options = options_to_json(generate_authentication_options(
                    rp_id=self.rp_id, challenge=challenge, timeout=60000,
                    user_verification=UserVerificationRequirement.REQUIRED,
                ))
            now = int(time.time())
            db.execute("DELETE FROM passkey_challenges WHERE expires<=?", (now,))
            if previous:
                db.execute("DELETE FROM passkey_challenges WHERE browser_hash=?", (token_hash(previous),))
            db.execute(
                "INSERT INTO passkey_challenges VALUES (?,?,?,?,?)",
                (token_hash(browser), purpose, challenge, token_hash(session) if purpose == "enroll" else None,
                 now + CHALLENGE_SECONDS),
            )
        return browser, options

    def _challenge(self, db: sqlite3.Connection, purpose: PasskeyPurpose, browser: str, session: str) -> sqlite3.Row | None:
        if not browser:
            return None
        return db.execute(
            """SELECT challenge FROM passkey_challenges
               WHERE browser_hash=? AND purpose=? AND expires>? AND session_hash IS ?""",
            (token_hash(browser), purpose, int(time.time()), token_hash(session) if purpose == "enroll" else None),
        ).fetchone()

    def finish(
        self, purpose: PasskeyPurpose, session: str, browser: str, payload: str, device: str,
    ) -> tuple[str, str] | None:
        failure = _cannot_verify(purpose)
        # Consume the challenge and complete the verified mutation under the same write lock.
        try:
            with self.store.tx(write=True) as db:
                attempted = self._challenge(db, purpose, browser, session)
                if attempted is None:
                    raise failure
                db.execute("DELETE FROM passkey_challenges WHERE browser_hash=?", (token_hash(browser),))
                try:
                    return self._finish(db, purpose, session, attempted["challenge"], payload, device)
                except WorkflowError as error:
                    failure = error
                except (WebAuthnException, ValueError, TypeError, OverflowError, RecursionError):
                    # Commit the consumed challenge even when the authenticator response fails.
                    pass
        except sqlite3.IntegrityError:
            raise failure from None
        raise failure

    def _finish(
        self, db: sqlite3.Connection, purpose: PasskeyPurpose, session: str, challenge: bytes, payload: str, device: str,
    ) -> tuple[str, str] | None:
        if purpose == "enroll":
            account = self._recent_patient(db, session)
            credential = parse_registration_credential_json(payload)
            if parse_client_data_json(credential.response.client_data_json).cross_origin:
                raise ValueError("Cross-origin ceremony")
            proof = verify_registration_response(
                credential=credential, expected_challenge=challenge, expected_rp_id=self.rp_id,
                expected_origin=self.origin, require_user_verification=True,
            )
            if db.execute("SELECT count(*) FROM patient_passkeys WHERE account_id=?", (account,)).fetchone()[0] >= 8:
                raise ValueError("Credential limit reached")
            if not db.execute(
                "INSERT INTO patient_passkeys VALUES (?,?,?,?,?) ON CONFLICT(credential_id) DO NOTHING",
                (proof.credential_id, account, proof.credential_public_key, proof.sign_count, utc_now()),
            ).rowcount:
                raise ValueError("Credential already registered")
            self.store._audit(db, account, None, "patient_passkey_added")
            return None

        self._signed_out(db, session)
        assertion = parse_authentication_credential_json(payload)
        if parse_client_data_json(assertion.response.client_data_json).cross_origin:
            raise ValueError("Cross-origin ceremony")
        record = db.execute(
            """SELECT p.* FROM patient_passkeys p JOIN accounts a ON a.id=p.account_id
               WHERE p.credential_id=? AND a.role='patient' AND a.revoked_at IS NULL
               AND NOT EXISTS (SELECT 1 FROM visits v JOIN visit_staffing s ON s.visit_id=v.id
                               WHERE v.patient_id=a.id AND s.invitation_at IS NULL)""",
            (assertion.raw_id,),
        ).fetchone()
        if record is None or assertion.response.user_handle != bytes.fromhex(record["account_id"]):
            raise ValueError("Unknown credential")
        confirmed = verify_authentication_response(
            credential=assertion, expected_challenge=challenge, expected_rp_id=self.rp_id, expected_origin=self.origin,
            credential_public_key=record["public_key"], credential_current_sign_count=record["sign_count"],
            require_user_verification=True,
        )
        db.execute("UPDATE patient_passkeys SET sign_count=? WHERE credential_id=?",
                   (confirmed.new_sign_count, record["credential_id"]))
        return self.store._issue_session(db, record["account_id"], device), record["account_id"]
