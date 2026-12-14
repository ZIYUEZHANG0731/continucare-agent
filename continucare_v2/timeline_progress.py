from __future__ import annotations

import re
import sqlite3
from http.client import HTTPConnection, HTTPException
from urllib.parse import urlsplit

from .pilot_store import PilotStore
from .store import WorkflowError

_HASH = re.compile(r"[0-9a-f]{64}")
_CONFLICT = "阅读进度已在别处更新，请刷新后再试。"
_UNAVAILABLE = "阅读进度暂不可用，请稍后再试。"


def is_progress_hash(value: object) -> bool:
    return isinstance(value, str) and _HASH.fullmatch(value) is not None


class TimelineProgress:
    """Store one personal timeline bookmark per verified scope."""

    def __init__(self, store: PilotStore | None, endpoint: str = ""):
        if store is None and not endpoint:
            raise ValueError("A SQLite store or Java endpoint is required")
        self.store = store
        self.endpoint = endpoint

    def read(self, scope: str) -> str:
        self._validate(scope)
        if self.endpoint:
            return self._post(scope)
        assert self.store is not None
        try:
            with self.store.tx() as db:
                row = db.execute("SELECT snapshot FROM timeline_progress WHERE scope = ?", (scope,)).fetchone()
                return row["snapshot"] if row else ""
        except sqlite3.Error as exc:
            raise WorkflowError(503, _UNAVAILABLE) from exc

    def save(self, scope: str, previous: str, snapshot: str) -> None:
        self._validate(scope, snapshot)
        if previous != "":
            self._validate(previous)
        if self.endpoint:
            self._post(scope, previous, snapshot)
            return
        assert self.store is not None
        try:
            with self.store.tx(write=True) as db:
                row = db.execute("SELECT snapshot FROM timeline_progress WHERE scope = ?", (scope,)).fetchone()
                current = row["snapshot"] if row else ""
                if current == snapshot:
                    return
                if current != previous:
                    raise WorkflowError(409, _CONFLICT)
                db.execute(
                    """INSERT INTO timeline_progress(scope, snapshot) VALUES (?, ?)
                       ON CONFLICT(scope) DO UPDATE SET snapshot = excluded.snapshot""",
                    (scope, snapshot),
                )
        except sqlite3.Error as exc:
            raise WorkflowError(503, _UNAVAILABLE) from exc

    @staticmethod
    def _validate(*values: str) -> None:
        if not all(is_progress_hash(value) for value in values):
            raise WorkflowError(400, "阅读进度格式无效。")

    def _post(self, *values: str) -> str:
        try:
            url = urlsplit(self.endpoint)
            if (url.scheme != "http" or url.netloc != f"127.0.0.1:{url.port}" or not url.port
                    or url.path != "/timeline-progress" or url.query or url.fragment):
                raise ValueError("Expected a loopback timeline progress endpoint")
            connection = HTTPConnection("127.0.0.1", url.port, timeout=2.5)
            try:
                connection.request("POST", url.path, "\n".join(values).encode("ascii"),
                                   {"Content-Type": "application/octet-stream"})
                with connection.getresponse() as response:
                    if len(values) == 3 and response.status == 409:
                        raise WorkflowError(409, _CONFLICT)
                    if len(values) == 3 and response.status == 204:
                        return ""
                    if len(values) == 1 and response.status == 200:
                        current = response.read(65).decode("ascii")
                        if current == "" or is_progress_hash(current):
                            return current
            finally:
                connection.close()
        except (ValueError, OSError, HTTPException) as exc:
            raise WorkflowError(503, _UNAVAILABLE) from exc
        raise WorkflowError(503, _UNAVAILABLE)
