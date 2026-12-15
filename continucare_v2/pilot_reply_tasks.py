"""The local Java service owns only patient confirmations, never the doctor's signed task."""

import hashlib
import re
import sqlite3
from datetime import UTC, datetime
from http.client import HTTPConnection, HTTPException
from urllib.parse import urlsplit

from .store import WorkflowError

_PATH = "/reply-task-completions"
_UNAVAILABLE = "暂时无法核对复诊准备结果，请稍后再试。"
_MAX_BYTES = 2_000_000  # 120 reports, each with the original and up to 120 amendments.


def _digest(*parts: object) -> str:
    return hashlib.sha256(":".join(map(str, parts)).encode("ascii")).hexdigest()


def task_key(row: sqlite3.Row) -> str:
    # Each check-in and amendment has at most one immutable, signed reply.
    return _digest("signed-task-v1", row["visit_id"], row["revision"], row["checkin_id"], row["amendment"], row["due_day"])


def require_receipts(receipts: dict[str, str] | None) -> dict[str, str]:
    if receipts is None:
        raise WorkflowError(503, _UNAVAILABLE)
    return receipts


class ReplyTaskCompletions:
    def __init__(self, endpoint: str, ledger: str, source: str):
        self.port = None
        self.ledger = ledger
        self.source = source
        if endpoint:
            url = urlsplit(endpoint)
            if not url.port or endpoint != f"http://127.0.0.1:{url.port}{_PATH}":
                raise ValueError("请配置本机复诊准备回执地址。")
            self.port = url.port

    @classmethod
    def bind(cls, db: sqlite3.Connection, endpoint: str) -> "ReplyTaskCompletions | None":
        paired = db.execute("SELECT ledger,source FROM reply_task_backend").fetchone()
        if paired:
            # Removing the option, replacing the database or losing Java must never reopen the SQLite writer.
            return cls(endpoint, *paired)
        if not endpoint:
            return None
        service = cls(endpoint, "", "")
        try:
            ledger = service._post("identity")
        except WorkflowError as exc:
            raise ValueError("首次启用复诊准备回执需连接本机 Java 服务。") from exc
        if not re.fullmatch(r"[a-f0-9]{32}", ledger):
            raise ValueError("请核对复诊准备回执库标识。")
        with db:
            db.execute("INSERT INTO reply_task_backend VALUES (1,?,lower(hex(randomblob(16)))) ON CONFLICT DO NOTHING",
                       (ledger,))
            paired = db.execute("SELECT ledger,source FROM reply_task_backend").fetchone()
            if paired[0] != ledger:
                raise ValueError("复诊准备回执已与另一服务配对。")
        return cls(endpoint, *paired)

    def _post(self, *fields: str) -> str:
        if not self.port:
            raise WorkflowError(503, _UNAVAILABLE)
        connection = HTTPConnection("127.0.0.1", self.port, timeout=1.5)
        try:
            connection.request("POST", _PATH, "\n".join(fields).encode("ascii"),
                               {"Content-Type": "application/octet-stream"})
            with connection.getresponse() as response:
                if response.status == 200:
                    data = response.read(_MAX_BYTES + 1)
                    if 0 < len(data) <= _MAX_BYTES:
                        return data.decode("ascii")
        except (HTTPException, OSError, ValueError) as exc:
            raise WorkflowError(503, _UNAVAILABLE) from exc
        finally:
            connection.close()
        raise WorkflowError(503, _UNAVAILABLE)

    def receipts(self, plan: sqlite3.Row, *, complete: str = "") -> dict[str, str]:
        actor = _digest("reply-task-patient-v1", self.source, plan["patient_id"])
        scope = _digest("reply-task-visit-v1", actor, plan["id"])
        payload = self._post(self.ledger, scope, actor, *([complete] if complete else []))
        count, *rows = payload.split("\n")
        result = {}
        try:
            for row in rows:
                key, stamp = row.split(" ")
                when = datetime.fromisoformat(stamp)
                if not re.fullmatch(r"[0-9a-f]{64}", key) or not stamp.endswith("Z") or key in result:
                    raise ValueError
                result[key] = when.astimezone(UTC).isoformat(timespec="milliseconds")
        except ValueError as exc:
            raise WorkflowError(503, _UNAVAILABLE) from exc
        if count != str(len(result)) or (complete and list(result) != [complete]):
            raise WorkflowError(503, _UNAVAILABLE)
        return result
