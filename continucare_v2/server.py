"""Same-origin interface for the synthetic local workspace."""

import json
import re
from pathlib import Path
from threading import Lock
from typing import cast
from uuid import UUID

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import ClientDisconnect, Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route

from .agent import local_qwen, urgent_notice
from .clinic_time import local_day
from .dialogue import DialogueProvider
from .harness import CareHarness
from .knowledge import RELEASE, URGENT_NOTICE, URGENT_URL
from .models import EvidenceRanker
from .ocr import IMAGE_TYPES, MAX_IMAGE, LocalOCR, OCRError
from .store import PEOPLE, SESSION_AGE, Role, Store, WorkflowError, utc_now

COOKIE = "continu_v2"
WEB = Path(__file__).with_name("web")
MAX_BODY = 24 * 1024
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' blob:; "
    "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
)


def _token(request: Request) -> str:
    token = request.cookies.get(COOKIE, "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        raise WorkflowError(401, "请先进入演示工作区。")
    return token


async def _bounded_body(request: Request, limit: int) -> bytearray:
    body = bytearray()
    try:
        async for chunk in request.stream():
            if len(body) + len(chunk) > limit:
                raise WorkflowError(413, "输入太大，请缩小后再试。")
            body.extend(chunk)
    except ClientDisconnect:
        raise WorkflowError(400, "请求连接已断开，请重试。") from None
    return body


async def _fields(
    request: Request,
    limits: dict[str, int],
    *,
    optional: tuple[str, ...] = (),
    omittable: tuple[str, ...] = (),
    verbatim: tuple[str, ...] = (),
    sparse: tuple[str, ...] = (),
) -> dict[str, str]:
    if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
        raise WorkflowError(415, "请使用 JSON 提交。")
    try:
        payload = json.loads(await _bounded_body(request, MAX_BODY))
    except (ValueError, RecursionError):
        raise WorkflowError(400, "请求格式有误。") from None
    if not isinstance(payload, dict) or not set(limits) - set(omittable) <= payload.keys() <= limits.keys():
        raise WorkflowError(400, "请求字段有误。")
    fields: dict[str, str] = {}
    for key, limit in limits.items():
        if key in sparse and key not in payload:
            continue
        value = payload.get(key, "")
        if not isinstance(value, str) or len(value) > limit or "\x00" in value:
            raise WorkflowError(400, "输入格式有误或太长。")
        if key not in verbatim:
            value = value.strip()
        try:
            value.encode("utf-8")
        except UnicodeError:
            raise WorkflowError(400, "输入格式有误。") from None
        if not value.strip() and key not in optional and key not in omittable:
            raise WorkflowError(400, "请填写后再提交。")
        fields[key] = value
    return fields


def _uuid(value: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{32}|[0-9a-f-]{36}", value):
        raise WorkflowError(400, "记录标识有误。")
    try:
        return UUID(value).hex
    except ValueError:
        raise WorkflowError(400, "记录标识有误。") from None


def create_app(
    db_path: Path, *, port: int = 8787, enable_qwen: bool = False,
    ranker: EvidenceRanker | None = None, dialogue: DialogueProvider | None = None,
    ocr: LocalOCR | None = None,
) -> Starlette:
    store = Store(db_path)
    harness = CareHarness(ranker=ranker, classifier=local_qwen if enable_qwen else None, dialogue=dialogue)
    # Serialize retries of the same request without holding a database transaction over inference.
    evidence_locks = tuple(Lock() for _ in range(16))
    host = f"127.0.0.1:{port}"
    origin = f"http://{host}"

    async def boundary(request: Request, call_next: RequestResponseEndpoint) -> Response:
        if request.headers.get("host") != host:
            response = JSONResponse({"error": "请使用本机演示地址。"}, status_code=400)
        elif request.method == "POST" and request.headers.get("origin") != origin:
            response = JSONResponse({"error": "此操作只允许在演示页面内发起。"}, status_code=403)
        else:
            try:
                response = await call_next(request)
            except WorkflowError as exc:
                response = JSONResponse({"error": str(exc)}, status_code=exc.status)
        response.headers.update({
            "Cache-Control": "no-store",
            "Content-Security-Policy": CSP,
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
        })
        return response

    async def index(_request: Request) -> Response:
        return FileResponse(WEB / "index.html")

    async def script(_request: Request) -> Response:
        return FileResponse(WEB / "app.js", media_type="text/javascript")

    async def evidence_script(_request: Request) -> Response:
        return FileResponse(WEB / "evidence.js", media_type="text/javascript")

    async def care_script(_request: Request) -> Response:
        return FileResponse(WEB / "care.js", media_type="text/javascript")

    async def styles(_request: Request) -> Response:
        return FileResponse(WEB / "styles.css", media_type="text/css")

    async def session_start(request: Request) -> Response:
        await _fields(request, {})
        try:
            token = _token(request)
            await run_in_threadpool(store.session, token)
        except WorkflowError:
            token = await run_in_threadpool(store.start)
        response = JSONResponse({"ready": True})
        response.set_cookie(COOKIE, token, max_age=SESSION_AGE, httponly=True, samesite="strict")
        return response

    async def session_switch(request: Request) -> Response:
        token = _token(request)
        fields = await _fields(request, {"role": 10})
        role = fields["role"]
        if role not in PEOPLE:
            raise WorkflowError(400, "这个演示角色不可用。")
        await run_in_threadpool(store.switch, token, cast(Role, role))
        return JSONResponse({"ready": True})

    async def ocr_image(request: Request) -> Response:
        token = _token(request)
        if (await run_in_threadpool(store.session, token)).role != "patient":
            raise WorkflowError(403, "请使用患者视角识别照片。")
        if ocr is None or not ocr.ready:
            raise WorkflowError(503, "本机识别暂不可用。你可以手动填写。")
        content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if content_type not in IMAGE_TYPES:
            raise WorkflowError(415, "请选择 JPG、PNG 或 HEIC 图片。")
        payload = await _bounded_body(request, MAX_IMAGE)
        try:
            result = await run_in_threadpool(ocr.recognize, bytes(payload))
        except OCRError as error:
            raise WorkflowError(error.status, str(error)) from None
        if (await run_in_threadpool(store.session, token)).role != "patient":
            raise WorkflowError(403, "请切回患者视角重新识别照片。")
        return JSONResponse(result)

    async def state(request: Request) -> Response:
        data = await run_in_threadpool(store.state, _token(request))
        today = local_day()
        data.update({
            "knowledge": [card.public() for card in RELEASE.cards if card.active(today)],
            "knowledge_release": RELEASE.version,
            "ranking_model": ranker.name if ranker and not dialogue else None,
            "dialogue_model": dialogue.name if dialogue else None,
            "ocr_ready": bool(ocr and ocr.ready),
            "urgent": {"text": URGENT_NOTICE, "url": URGENT_URL},
            "model_enabled": enable_qwen,
        })
        return JSONResponse(data)

    async def draft(request: Request) -> Response:
        token = _token(request)
        fields = await _fields(request, {"message": 1200, "request_id": 36}, verbatim=("message",))
        request_id = _uuid(fields["request_id"])
        if (await run_in_threadpool(store.session, token)).role != "patient":
            raise WorkflowError(403, "当前演示身份不能编辑患者草稿。")
        message = fields["message"]
        proposal = await run_in_threadpool(harness.draft, message)
        record = await run_in_threadpool(store.draft, token, request_id, message, proposal)
        return JSONResponse({"id": record})

    async def care_step(request: Request) -> Response:
        token = _token(request)
        step = request.path_params["step"]
        fields = await _fields(
            request, {"version": 3, "action": 12, "detail": 800, "request_id": 36},
            optional=("detail",),
        )
        request_id = _uuid(fields["request_id"])
        if not re.fullmatch(r"[0-9]+", fields["version"]):
            raise WorkflowError(400, "事项版本有误。")
        action = fields["action"]
        detail = fields["detail"]
        if action == "ask" and (notice := urgent_notice(detail)) is not None:
            if (await run_in_threadpool(store.session, token)).role != "patient":
                raise WorkflowError(403, "当前演示身份不能发送协助请求。")
            return JSONResponse({"notice": notice})
        await run_in_threadpool(
            store.advance_care, token, step, int(fields["version"]), request_id, action, detail,
        )
        return JSONResponse({"saved": True})

    async def evidence_history(request: Request) -> Response:
        records = await run_in_threadpool(store.evidence_history, _token(request))
        return JSONResponse({"runs": records})

    async def ask(request: Request) -> Response:
        token = _token(request)
        fields = await _fields(
            request, {"question": 800, "request_id": 36, "parent": 36, "context_card": 46},
            optional=("parent", "context_card"), verbatim=("question",),
        )
        request_id = _uuid(fields["request_id"])
        parent = _uuid(fields["parent"]) if fields["parent"] else None
        card_id = fields["context_card"] or None
        if (parent is None) != (card_id is None):
            raise WorkflowError(400, "请选择一条引用资料，或开启新问题。")
        question = fields["question"]
        notice = urgent_notice(question)

        def execute_safety() -> dict[str, object]:
            result = harness.inquire(question, safety_notice=notice, allow_model=False)
            try:
                replay, _ = store.prepare_evidence(token, request_id, question, parent, card_id)
                if replay is not None:
                    return replay
                return store.save_evidence(token, request_id, question, parent, card_id, result)
            except WorkflowError as error:
                if error.status not in (404, 409):
                    raise
                # A full history or unavailable reference cannot mask an urgent notice.
                return {
                    "id": request_id, "parent_id": None, "context_card": None, "created_at": utc_now(),
                    "question": question, "result": result, "saved": False,
                }

        if notice is not None:
            return JSONResponse(await run_in_threadpool(execute_safety))

        def execute() -> dict[str, object]:
            with evidence_locks[int(request_id[0], 16)]:
                replay, context = store.prepare_evidence(token, request_id, question, parent, card_id)
                if replay is not None:
                    return replay
                result = harness.inquire(question, context)
                return store.save_evidence(token, request_id, question, parent, card_id, result)

        return JSONResponse(await run_in_threadpool(execute))

    async def confirm(request: Request) -> Response:
        token = _token(request)
        record = _uuid(request.path_params["record"])
        fields = await _fields(
            request, {"observations": 1600, "questions": 1600}, optional=("observations", "questions")
        )
        if not fields["observations"] and not fields["questions"]:
            raise WorkflowError(400, "请保留至少一条记录或问题。")
        await run_in_threadpool(
            store.transition, token, record, "confirmed", fields["observations"], fields["questions"]
        )
        return JSONResponse({"id": record})

    async def handoff(request: Request) -> Response:
        token = _token(request)
        record = _uuid(request.path_params["record"])
        fields = await _fields(request, {"note": 1200})
        await run_in_threadpool(store.transition, token, record, "handed_off", fields["note"])
        return JSONResponse({"id": record})

    async def reply(request: Request) -> Response:
        token = _token(request)
        record = _uuid(request.path_params["record"])
        fields = await _fields(request, {"body": 1200, "role": 10})
        role = fields["role"]
        if role not in ("nurse", "doctor"):
            raise WorkflowError(403, "当前演示身份不能回复随访。")
        await run_in_threadpool(
            store.transition, token, record, "replied", fields["body"], reply_as=role
        )
        return JSONResponse({"id": record})

    return Starlette(
        middleware=[Middleware(BaseHTTPMiddleware, dispatch=boundary)],
        routes=[
            Route("/", index),
            Route("/journal", index),
            Route("/knowledge", index),
            Route("/app.js", script),
            Route("/evidence.js", evidence_script),
            Route("/care.js", care_script),
            Route("/styles.css", styles),
            Route("/api/session", session_start, methods=["POST"]),
            Route("/api/role", session_switch, methods=["POST"]),
            Route("/api/state", state),
            Route("/api/drafts", draft, methods=["POST"]),
            Route("/api/care/{step}", care_step, methods=["POST"]),
            Route("/api/ocr", ocr_image, methods=["POST"]),
            Route("/api/evidence", evidence_history),
            Route("/api/evidence", ask, methods=["POST"]),
            Route("/api/records/{record}/confirm", confirm, methods=["POST"]),
            Route("/api/records/{record}/handoff", handoff, methods=["POST"]),
            Route("/api/records/{record}/reply", reply, methods=["POST"]),
        ],
    )
