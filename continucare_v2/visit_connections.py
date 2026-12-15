"""Reuse prepared SQLite statements only on the pilot's high-volume visit reads."""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .pilot_store import PilotStore


class VisitConnections:
    """Each checkout has one owner. Transactions and results never cross checkouts."""

    def __init__(self, capacity: int):
        self._lock = Lock()
        self._capacity = capacity
        self._idle: list[tuple[PilotStore, int, int, sqlite3.Connection]] = []

    @contextmanager
    def lease(self, store: "PilotStore") -> Iterator[sqlite3.Connection]:
        stat = store.path.stat()
        identity = (store, stat.st_dev, stat.st_ino)
        with self._lock:
            entry = self._idle.pop() if self._idle else None
        if entry and entry[:3] == identity:
            db = entry[3]
        else:
            if entry:
                entry[3].close()
            db = store.connect(reusable=True)
        try:
            yield db
        except BaseException:
            db.close()
            raise
        with self._lock:
            if len(self._idle) < self._capacity and not db.in_transaction:
                self._idle.append((*identity, db))
                return
        db.close()

    def close(self) -> None:
        with self._lock:
            self._capacity = 0
            idle, self._idle = self._idle, []
        for *_, db in idle:
            db.close()


visit_connections: ContextVar[VisitConnections | None] = ContextVar("visit_connections", default=None)
