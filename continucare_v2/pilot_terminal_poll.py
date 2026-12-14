"""Skip rebuilding an unchanged terminal board when the current process can prove freshness."""

import sqlite3
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from threading import Lock

from .handoff import SHANGHAI, AppointmentReadObservation
from .pilot_store import PilotStore
from .store import utc_now

Version = tuple[int, int]
DatabaseFile = tuple[int, int, int, int]


def matches_etag(condition: str, tag: str) -> bool:
    return condition.strip() == "*" or any(
        entry.strip().removeprefix("W/") == tag.removeprefix("W/") for entry in condition.split(",")
    )


@dataclass(frozen=True)
class TerminalSnapshot:
    version: Version
    tag: str
    observation: AppointmentReadObservation | None
    captured: datetime
    through: datetime
    compact_roster: bool


def _terminal_deadline(status: dict, captured: datetime) -> datetime:
    tomorrow = captured.astimezone(SHANGHAI).date() + timedelta(days=1)
    deadline = datetime.combine(tomorrow, time.min, SHANGHAI)
    health = status["cadence_health"]
    if not health["stalled"] and health["last_tick"]:
        deadline = min(deadline, datetime.fromisoformat(health["last_tick"]) + timedelta(seconds=90))
    for row in status["visits"]:
        if row["last_action"] == "ask" and row["last_question_at"] and not row["overdue"]:
            deadline = min(deadline, datetime.fromisoformat(row["last_question_at"]) + timedelta(hours=24))
        if row["contact_due"] and row["callback_planned"]:
            deadline = min(deadline, datetime.fromisoformat(row["callback_at"]))
    return deadline


class TerminalPoll:
    def __init__(self, store: PilotStore):
        self.store = store
        self._lock = Lock()
        self._db: sqlite3.Connection | None = None
        self._file: DatabaseFile | None = None
        self._connection_serial = 0
        self._saved: OrderedDict[str, TerminalSnapshot] = OrderedDict()

    def _file_version(self) -> DatabaseFile:
        stat = self.store.path.stat()
        return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns

    def _reset(self) -> None:
        if self._db is not None:
            self._db.close()
            self._db = None
        self._file = None
        self._saved.clear()

    def close(self) -> None:
        with self._lock:
            self._reset()

    def version(self) -> Version | None:
        with self._lock:
            try:
                current_file = self._file_version()
                if self._db is None or self._file != current_file:
                    self._reset()
                    self._db = sqlite3.connect(
                        self.store.path.absolute().as_uri() + "?mode=ro", uri=True,
                        timeout=0.1, isolation_level=None, check_same_thread=False,
                    )
                    self._connection_serial += 1
                    self._file = current_file
                # SQLite data_version is comparable only within this particular connection.
                value = self._db.execute("PRAGMA data_version").fetchone()[0]
                if current_file == self._file_version():
                    return self._connection_serial, value
            except (OSError, sqlite3.Error):
                pass
            self._reset()
            return None

    def unchanged(
        self, token: str, condition: str, observation: AppointmentReadObservation | None, *, compact_roster: bool,
    ) -> str | None:
        if not condition:
            return None
        with self.store.tx() as db:
            actor = self.store._actor(db, token, "terminal")["id"]
        version = self.version()
        now = datetime.fromisoformat(utc_now())
        with self._lock:
            saved = self._saved.get(actor)
            if (saved and saved.version == version and saved.compact_roster == compact_roster
                    and saved.captured <= now < saved.through
                    and saved.observation == observation and matches_etag(condition, saved.tag)):
                self._saved.move_to_end(actor)
                return saved.tag
        return None

    def remember(self, actor: str, before: Version | None, status: dict, tag: str) -> None:
        if before is None or before != self.version():
            return
        try:
            captured = datetime.fromisoformat(status["as_of"])
            through = _terminal_deadline(status, captured)
        except (KeyError, TypeError, ValueError):
            return
        observed = status["hospital_appointment_read"]
        snapshot = TerminalSnapshot(before, tag, observed, captured, through, "shared_owner_ids" in status)
        with self._lock:
            self._saved[actor] = snapshot
            self._saved.move_to_end(actor)
            if len(self._saved) > 16:
                self._saved.popitem(last=False)
