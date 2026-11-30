"""Private workbench for the same agent used from scripts."""

import hashlib
import hmac
import json
import os
import re
import secrets
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, cast

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route

from .alignment import FocusProvider
from .clinical_records import RESOURCES, RecordKind
from .handoff import HospitalReader
from .handoff_review import Planner, ReviewAgent
from .handoff_store import Ledger, RunView
from .ocr import IMAGE_TYPES, MAX_IMAGE, LocalOCR, OCRError
from .server import CSP, WEB, _bounded_body, _fields, _uuid
from .store import WorkflowError

COOKIE = "continu_agent"
SESSION = 8 * 60 * 60
SECRET = re.compile(r"[A-Za-z0-9_-]{43}")


def _review_view(result: dict) -> dict:
    return {key: value for key, value in result.items() if key not in {"trace", "mode"}}


def _run_view(result: RunView) -> dict:
    cases = [
        {**case, "result": {key: value for key, value in case["result"].items() if key != "trace"}}
        for case in result["cases"]
    ]
    return {**result, "cases": cases}


def agent_key(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as created:
            created.write(secrets.token_urlsafe(32))
    except FileExistsError:
        pass
    with path.open(encoding="ascii") as source:
        key = source.read(128).strip()
    if not SECRET.fullmatch(key):
        raise ValueError("本地工作区访问码文件无效。")
    return key


def create_handoff_app(
    database: Path, *, port: int, key: str, hospital: HospitalReader | None = None,
    focus: FocusProvider | None = None, ocr: LocalOCR | None = None, planner: Planner | None = None,
    clinical_cache_hours: int = 0,
) -> Starlette:
    ledger = Ledger(database, hospital, focus, clinical_cache_hours=clinical_cache_hours)
    reviewer = ReviewAgent(ledger, planner)
    host, origin = f"127.0.0.1:{port}", f"http://127.0.0.1:{port}"

    def sign(value: str) -> str:
        return hmac.new(key.encode("ascii"), value.encode("ascii"), hashlib.sha256).hexdigest()

    def authenticated(request: Request) -> None:
        cookie = request.cookies.get(COOKIE, "")
        if not re.fullmatch(r"\d{10,12}\.[0-9a-f]{32}\.[0-9a-f]{64}", cookie):
            raise WorkflowError(401, "请先打开你的工作区。")
        issued, nonce, digest = cookie.split(".")
        if not (0 <= time.time() - int(issued) < SESSION and hmac.compare_digest(sign(issued + "." + nonce), digest)):
            raise WorkflowError(401, "工作区会话已过期，请重新登录。")

    async def boundary(request: Request, call_next: RequestResponseEndpoint) -> Response:
        try:
            if request.headers.get("host") != host:
                raise WorkflowError(400, "请使用本机工作站地址。")
            if request.method == "POST" and request.headers.get("origin") != origin:
                raise WorkflowError(403, "请在当前工作站发起操作。")
            if request.url.path.startswith("/api/") and request.url.path != "/api/login":
                authenticated(request)
            response = await call_next(request)
        except WorkflowError as problem:
            response = JSONResponse({"error": str(problem)}, status_code=problem.status)
        response.headers.update({
            "Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "Content-Security-Policy": CSP,
            "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
            "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
        })
        return response

    async def index(_request: Request) -> Response:
        return FileResponse(WEB / "handoff.html")

    async def script(_request: Request) -> Response:
        return FileResponse(WEB / "handoff.js", media_type="text/javascript")

    async def style(_request: Request) -> Response:
        return FileResponse(WEB / "handoff.css", media_type="text/css")

    async def studio_style(_request: Request) -> Response:
        return FileResponse(WEB / "studio.css", media_type="text/css")

    async def login(request: Request) -> Response:
        entered = (await _fields(request, {"code": 80}))["code"]
        if not SECRET.fullmatch(entered) or not hmac.compare_digest(entered, key):
            raise WorkflowError(401, "访问码有误。")
        body = str(int(time.time())) + "." + secrets.token_hex(16)
        response = JSONResponse({"signed_in": True})
        response.set_cookie(COOKIE, body + "." + sign(body), httponly=True, samesite="strict", max_age=SESSION)
        return response

    async def logout(_request: Request) -> Response:
        response = JSONResponse({"signed_out": True})
        response.delete_cookie(COOKIE, httponly=True, samesite="strict")
        return response

    async def overview(_request: Request) -> Response:
        return JSONResponse({
            "runs": await run_in_threadpool(ledger.overview), "hospital": hospital is not None,
            "ocr": bool(ocr and ocr.ready),
        })

    async def start(request: Request) -> Response:
        fields = await _fields(request, {"goal": 140, "roster": 2600, "mode": 8, "request_id": 36})
        if fields["mode"] not in {"his", "manual"}:
            raise WorkflowError(400, "请选择合法的材料入口。")
        roster = []
        for line in fields["roster"].splitlines():
            if not line.strip():
                continue
            subject, separator, alias = line.partition("|")
            roster.append((subject.strip(), alias.strip() if separator else subject.strip()))
        result = await run_in_threadpool(
            ledger.start, fields["goal"], roster, connect=fields["mode"] == "his", request_id=_uuid(fields["request_id"]),
        )
        return await render_run(result, status_code=201)

    async def render_run(run: str, *, status_code: int = 200) -> Response:
        return JSONResponse(_run_view(await run_in_threadpool(ledger.view, run)), status_code=status_code)

    async def fetch_run(request: Request) -> Response:
        return await render_run(_uuid(request.path_params["run"]))

    def run_case(request: Request) -> tuple[str, str]:
        return _uuid(request.path_params["run"]), _uuid(request.path_params["case"])

    def number(raw: str) -> int:
        if not re.fullmatch(r"\d{1,6}", raw, flags=re.ASCII):
            raise WorkflowError(400, "请查看当前任务版本。")
        return int(raw)

    async def change(request: Request) -> Response:
        run, case = run_case(request)
        operation = request.path_params["operation"]
        payload: dict | None = None
        if operation == "attach":
            fields = await _fields(
                request, {"revision": 6, "label": 80, "text": 4500, "related": 1, "reviewed": 1, "historical": 1},
                verbatim=("text",),
            )
            for prop in ("related", "reviewed", "historical"):
                if fields[prop] not in {"0", "1"}:
                    raise WorkflowError(400, "请核对材料属性。")
            payload = {
                "label": fields["label"], "text": fields["text"], "related": fields["related"] == "1",
                "reviewed": fields["reviewed"] == "1", "historical": fields["historical"] == "1",
            }
        elif operation in {"use_his", "approve", "retry"}:
            fields = await _fields(request, {"revision": 6})
        else:
            raise WorkflowError(400, "未知工具操作。")
        await run_in_threadpool(ledger.change, run, number(fields["revision"]), case, operation, payload)
        return await render_run(run)

    async def bundle_body(request: Request, *, preserve_decimals: bool = False) -> dict:
        if request.headers.get("content-type", "").split(";", 1)[0] != "application/json":
            raise WorkflowError(415, "请选择从医院系统导出的 JSON。")
        try:
            payload: Any = json.loads(await _bounded_body(request, 819_200),
                                      parse_float=Decimal if preserve_decimals else None)
        except (ValueError, RecursionError, InvalidOperation):
            raise WorkflowError(400, "无法读取这份医院系统导出。") from None
        if not isinstance(payload, dict) or payload.get("resourceType") != "Bundle":
            raise WorkflowError(400, "文件须为 FHIR Bundle。")
        return payload

    async def import_bundle(request: Request) -> Response:
        run, case = run_case(request)
        version = number(request.path_params["revision"])
        await run_in_threadpool(ledger.change, run, version, case, "import", await bundle_body(request))
        return await render_run(run)

    async def import_clinical(request: Request) -> Response:
        run, case = run_case(request)
        version = number(request.path_params["revision"])
        kind = request.path_params["kind"]
        if kind not in RESOURCES:
            raise WorkflowError(400, "请选择病历或随访记录。")
        await run_in_threadpool(ledger.import_clinical, run, version, case, cast(RecordKind, kind),
                                await bundle_body(request, preserve_decimals=kind == "followup"))
        return await render_run(run)

    async def photo(request: Request) -> Response:
        if ocr is None or not ocr.ready:
            raise WorkflowError(503, "当前机器可以手工录入照片原文。")
        mime = request.headers.get("content-type", "").split(";", 1)[0]
        if mime not in IMAGE_TYPES:
            raise WorkflowError(415, "请选择 JPG、PNG 或 HEIC 图片。")
        data = await _bounded_body(request, MAX_IMAGE)
        try:
            return JSONResponse(await run_in_threadpool(ocr.recognize, bytes(data)))
        except OCRError as error:
            raise WorkflowError(error.status, str(error)) from None

    async def preview(request: Request) -> Response:
        run = _uuid(request.path_params["run"])
        return JSONResponse(await run_in_threadpool(ledger.preview, run, number(request.query_params.get("revision", ""))))

    async def history(request: Request) -> Response:
        turns = await run_in_threadpool(reviewer.history, _uuid(request.path_params["run"]))
        return JSONResponse([_review_view(turn) for turn in turns])

    async def ask(request: Request) -> Response:
        run = _uuid(request.path_params["run"])
        fields = await _fields(request, {"revision": 6, "request_id": 36, "scope": 36, "question": 240})
        scope = fields["scope"]
        result = await run_in_threadpool(
            reviewer.ask, run, number(fields["revision"]), _uuid(fields["request_id"]), fields["question"],
            scope if scope in {"queue", "remember"} else _uuid(scope),
        )
        return JSONResponse(_review_view(result))

    async def correct_case(request: Request) -> Response:
        run, case = run_case(request)
        fields = await _fields(request, {"revision": 6, "request_id": 36, "turn": 36, "kind": 8, "token": 64},
                               optional=("token",))
        kind, token = fields["kind"], fields["token"]
        if kind not in RESOURCES or token and not re.fullmatch(r"[0-9a-f]{64}", token):
            raise WorkflowError(400, "无效的引用选项。")
        await run_in_threadpool(
            ledger.correct_case, run, number(fields["revision"]), case, _uuid(fields["turn"]),
            cast(RecordKind, kind), token, _uuid(fields["request_id"]),
        )
        return await render_run(run)

    async def learning_status(_request: Request) -> Response:
        return JSONResponse(await run_in_threadpool(ledger.learning_status))

    async def change_alias(request: Request) -> Response:
        fields = await _fields(request, {"alias": 40, "operation": 8, "version": 6, "manifest": 64, "request_id": 36})
        await run_in_threadpool(ledger.change_alias, fields["alias"], fields["operation"], number(fields["version"]),
                                fields["manifest"], _uuid(fields["request_id"]))
        return JSONResponse(await run_in_threadpool(ledger.learning_status))

    async def export(request: Request) -> Response:
        fields = await _fields(request, {"revision": 6})
        data = await run_in_threadpool(ledger.export, _uuid(request.path_params["run"]), number(fields["revision"]))
        return Response(data, media_type="text/csv", headers={"Content-Disposition": 'attachment; filename="handoff.csv"'})

    return Starlette(middleware=[Middleware(BaseHTTPMiddleware, dispatch=boundary)], routes=[
        Route("/", index), Route("/handoff.js", script), Route("/handoff.css", style), Route("/studio.css", studio_style),
        Route("/api/login", login, methods=["POST"]), Route("/api/logout", logout, methods=["POST"]),
        Route("/api/runs", overview), Route("/api/runs", start, methods=["POST"]),
        Route("/api/runs/{run}", fetch_run), Route("/api/runs/{run}/export", export, methods=["POST"]),
        Route("/api/learning", learning_status), Route("/api/learning", change_alias, methods=["POST"]),
        Route("/api/runs/{run}/preview", preview),
        Route("/api/runs/{run}/review", history), Route("/api/runs/{run}/review", ask, methods=["POST"]),
        Route("/api/runs/{run}/{case}/feedback", correct_case, methods=["POST"]),
        Route("/api/runs/{run}/{case}/source/{revision}", import_bundle, methods=["POST"]),
        Route("/api/runs/{run}/{case}/clinical/{kind}/{revision}", import_clinical, methods=["POST"]),
        Route("/api/runs/{run}/{case}/{operation}", change, methods=["POST"]),
        Route("/api/ocr", photo, methods=["POST"]),
    ])
