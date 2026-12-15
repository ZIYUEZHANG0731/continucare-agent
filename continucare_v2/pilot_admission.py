"""Bounded HTTP admission for the single-process pilot."""

import asyncio
import re

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from .visit_connections import VisitConnections, visit_connections

# Uvicorn also counts idle keep-alives. Leave room for the 3,252-account roster
# while the independent application queue below limits actual work.
HTTP_CONNECTION_LIMIT = 4096


class PilotHttpAdmission:
    def __init__(self, app: ASGIApp, *, active: int = 24, waiting: int = 104, wait_seconds: float = 3.0):
        if active < 1 or waiting < 0 or wait_seconds <= 0:
            raise ValueError("HTTP admission needs a positive active limit and wait time and a nonnegative queue")
        self.app = app
        self._active = asyncio.Semaphore(active)
        self._waiting = 0
        self._wait_limit = waiting
        self._wait_seconds = wait_seconds

    @staticmethod
    async def _busy(scope: Scope, receive: Receive, send: Send) -> None:
        response = JSONResponse({"error": "随访工作区请求较多。请稍后重试。", "code": "pilot_overloaded"},
                                status_code=503, headers={"Retry-After": "1", "Cache-Control": "no-store"})
        await response(scope, receive, send)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if self._active.locked():
            if self._waiting >= self._wait_limit:
                await self._busy(scope, receive, send)
                return
            self._waiting += 1
            expired = False
            try:
                async with asyncio.timeout(self._wait_seconds):
                    await self._active.acquire()
            except TimeoutError:
                expired = True
            finally:
                self._waiting -= 1
            if expired:
                await self._busy(scope, receive, send)
                return
        else:
            await self._active.acquire()
        try:
            await self.app(scope, receive, send)
        finally:
            self._active.release()


_VISIT = re.compile(r"/api/visits/[0-9a-f]{32}")


def pilot_admission(app: ASGIApp, *, local: bool) -> ASGIApp:
    general = PilotHttpAdmission(app)
    if not local:
        # A slow hospital lookup must not serialize unrelated appointments.
        return general

    # Opening a chart writes an access record under BEGIN IMMEDIATE. Queue before
    # taking a worker, leaving separate capacity for staff lists, writes and login.
    detail = PilotHttpAdmission(app, active=1, waiting=3200, wait_seconds=10)
    listing = PilotHttpAdmission(app, active=2, waiting=384, wait_seconds=10)
    pool = VisitConnections(capacity=3)

    async def dispatch(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            try:
                await general(scope, receive, send)
            finally:
                pool.close()
            return
        if scope["type"] == "http" and scope["method"] == "GET":
            path = scope["path"]
            lane = listing if path == "/api/visits" else detail if _VISIT.fullmatch(path) else None
            if lane:
                token = visit_connections.set(pool)
                try:
                    await lane(scope, receive, send)
                finally:
                    visit_connections.reset(token)
                return
        await general(scope, receive, send)

    return dispatch
