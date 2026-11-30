"""Numbers that patients explicitly authorize for their current follow-up team."""

import re
import sqlite3
import unicodedata
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, TypedDict

from .handoff import SHANGHAI
from .store import WorkflowError

if TYPE_CHECKING:
    from .pilot_store import PilotStore

CONSENT_DAYS = 30
_NUMBER = re.compile(r"(?:1[3-9][0-9]{9}|0[0-9]{2,3}[0-9]{7,8})")


class CallbackContactSettings(TypedDict):
    generation: int
    ending: str | None
    expires_at: str | None
    can_save: bool


def _at(now: datetime) -> str:
    return now.astimezone(UTC).isoformat(timespec="milliseconds")


def _normalized_number(value: str) -> str:
    canonical = re.sub(r"[\s-]", "", unicodedata.normalize("NFKC", value)).removeprefix("+86")
    if not _NUMBER.fullmatch(canonical):
        raise WorkflowError(400, "请填写大陆手机号或带区号的座机号码。")
    return canonical


def _contact(db: sqlite3.Connection, visit: str) -> sqlite3.Row | None:
    return db.execute("SELECT generation,request_id,number,expires_at FROM followup_callback_contacts WHERE visit_id=?",
                      (visit,)).fetchone()


def _settings(contact: sqlite3.Row | None, current: str, *, can_save: bool) -> CallbackContactSettings:
    if contact and contact["number"] and contact["expires_at"] > current:
        return {"generation": contact["generation"], "ending": contact["number"][-4:],
                "expires_at": contact["expires_at"], "can_save": can_save}
    return {"generation": contact["generation"] if contact else 0, "ending": None, "expires_at": None, "can_save": can_save}


def current_callback_number(db: sqlite3.Connection, visit: str, now: datetime) -> str | None:
    expire_callback_contacts(db, _at(now), visit)
    contact = _contact(db, visit)
    return contact["number"] if contact else None


def expire_callback_contacts(db: sqlite3.Connection, at: str, visit: str | None = None) -> None:
    db.execute(
        """UPDATE followup_callback_contacts
           SET number=NULL, expires_at=NULL, request_id=NULL, generation=generation+1
           WHERE number IS NOT NULL AND expires_at<=:at AND (:visit IS NULL OR visit_id=:visit)""",
        {"at": at, "visit": visit},
    )


class CallbackContacts:
    def __init__(self, store: "PilotStore"):
        self.store = store

    def _can_save(self, db: sqlite3.Connection, row: sqlite3.Row, now: datetime) -> bool:
        day = now.astimezone(SHANGHAI).date().isoformat()
        return bool(row["nurse_id"] and self.store._reception(db, row, day)["available"])

    def settings(self, token: str, visit: str) -> CallbackContactSettings:
        with self.store.tx(write=True) as db:
            actor = self.store._actor(db, token, "patient")
            row = self.store._visit(db, actor, visit)
            now = datetime.now(UTC)
            expire_callback_contacts(db, _at(now), visit)
            return _settings(_contact(db, visit), _at(now), can_save=self._can_save(db, row, now))

    def write(self, token: str, visit: str, revision: int, generation: int, request_id: str,
              *, action: str, value: str, consent: str) -> CallbackContactSettings:
        if action == "save" and consent == "1":
            number = _normalized_number(value)
        elif action == "revoke" and not value and not consent:
            number = None
        else:
            raise WorkflowError(400, "请单独确认是否同意护士使用号码回拨。")
        with self.store.tx(write=True) as db:
            actor = self.store._actor(db, token, "patient")
            row = self.store._visit(db, actor, visit)
            now = datetime.now(UTC)
            can_save = self._can_save(db, row, now)
            expire_callback_contacts(db, _at(now), visit)
            contact = _contact(db, visit)
            prior = _settings(contact, _at(now), can_save=can_save)
            if contact and contact["request_id"] == request_id:
                if contact["generation"] != generation + 1 or contact["number"] != number:
                    raise WorkflowError(409, "这次请求已用于其他回访设置。")
                return prior
            if prior["generation"] != generation or (number and row["revision"] != revision):
                raise WorkflowError(409, "回访设置或随访安排有更新，请重新核对。")
            if number and not can_save:
                raise WorkflowError(409, "当前随访暂不能保存回访号码。")
            expires = _at(now + timedelta(days=CONSENT_DAYS)) if number else None
            db.execute(
                """INSERT INTO followup_callback_contacts VALUES (?,?,?,?,?)
                   ON CONFLICT(visit_id) DO UPDATE SET generation=excluded.generation,request_id=excluded.request_id,
                       number=excluded.number,expires_at=excluded.expires_at""",
                (visit, generation + 1, request_id, number, expires),
            )
            self.store._audit(db, actor["id"], visit, "consented_callback_contact" if number else "revoked_callback_contact")
            return {"generation": generation + 1, "ending": number[-4:] if number else None,
                    "expires_at": expires, "can_save": can_save}
