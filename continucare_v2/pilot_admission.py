"""Opt-in HTTP admission limits for the single-process pilot."""

import asyncio

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

HTTP_CONNECTION_LIMIT = 160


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
