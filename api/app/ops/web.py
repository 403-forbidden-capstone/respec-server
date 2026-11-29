"""HTTP 쪽 — 주소별 응답 시간 미들웨어 · GET /ops/summary · POST /ops/ingest

/ops/summary 접근: 팀 로그인 토큰(OPS_ALLOWED_USER_IDS에 있는 계정) 또는 X-Ops-Key = OPS_KEY. 둘 다 안 넣으면 아무도 못 봄.
/ops/ingest: 서버 안에서만 (nginx가 404) + 서버 키에서 만든 내부 토큰(X-Ops-Internal).
api 프로세스에만 붙임(setup) — scheduler는 이 파일(FastAPI)을 안 읽어 메모리를 아낌.
"""

import hmac
import json
import time

from fastapi import APIRouter, FastAPI, Request, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ..ai import setup as ai_setup
from ..core import safety
from ..core.auth import require_user
from ..core.config import Settings
from ..core.errors import AppError
from ..core.http import EdgeJSONResponse
from . import capacity, instrument
from .registry import OTHER, Registry
from .settings import OpsSettings, internal_token
from .summary import ReportStore, build_summary

MAX_REPORT_BYTES = 2_000_000
SOURCES = ("scheduler", "host")

router = APIRouter()


class OpsMetricsMiddleware:
    """주소(라우트 모양)별 상태 · 걸린 시간. /ops/*는 감시 자신이라 안 셈, 없는 주소는 한 묶음"""

    def __init__(self, app: ASGIApp, registry: Registry) -> None:
        self.app = app
        self.registry = registry

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"].startswith("/ops/"):
            await self.app(scope, receive, send)
            return
        started = time.perf_counter()
        status = 500  # 응답을 못 보내고 예외가 나가면 500

        async def capture(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, capture)
        finally:
            path = getattr(scope.get("route"), "path", None) or OTHER
            self.registry.route(path, status, (time.perf_counter() - started) * 1000)


def _same(sent: str, expected: str) -> bool:
    return hmac.compare_digest(sent.encode("utf-8", "replace"), expected.encode())


async def _authorize_summary(request: Request) -> None:
    ops = request.app.state.ops_settings
    sent = request.headers.get("x-ops-key")
    if sent is not None:
        key = ops.summary_key()
        if key is not None and _same(sent, key):
            return
        raise AppError("AUTH_REQUIRED", "운영 열쇠가 맞지 않아요")
    user = await require_user(request)
    if user.user_id.lower() not in ops.allowed_ids():
        # 본인 계정 id만 돌려줌 — 허용 목록(OPS_ALLOWED_USER_IDS)에 넣을 값
        raise AppError("FORBIDDEN", "운영 화면을 볼 수 있는 계정이 아니에요", {"user_id": user.user_id})


def setup(app: FastAPI, settings: Settings, *, ops: OpsSettings | None = None) -> None:
    """main.create_app이 맨 바깥 미들웨어를 더하기 전에 부름"""
    registry = Registry()
    app.state.ops_settings = ops or OpsSettings()
    app.state.ops_registry = registry
    app.state.ops_reports = ReportStore()
    app.include_router(router)
    app.add_middleware(OpsMetricsMiddleware, registry=registry)
    instrument.install(registry, supabase_url=settings.supabase_url, ml_url=settings.prepare_ml_url)


@router.get("/ops/summary")
async def ops_summary(request: Request) -> EdgeJSONResponse:
    await _authorize_summary(request)
    state = request.app.state
    if getattr(state, "llm", None):
        await ai_setup.refresh(state.llm)  # LLM 호출이 없어도 지금 프롬프트 판이 보이게
    body = build_summary(
        version=state.settings.app_version,
        registry=state.ops_registry,
        reports=state.ops_reports,
        own_capacity=capacity.snapshot(),
        own_safety=safety.registry().snapshot(),
        user_limit=state.user_limiter.snapshot() if getattr(state, "user_limiter", None) else None,
        llm_gateway=ai_setup.snapshot(state.llm) if getattr(state, "llm", None) else None,
    )
    return EdgeJSONResponse(body, headers={"Cache-Control": "no-store"})


@router.post("/ops/ingest")
async def ops_ingest(request: Request) -> Response:
    secret = request.app.state.settings.supabase_secret_key
    sent = request.headers.get("x-ops-internal")
    if secret is None or sent is None or not _same(sent, internal_token(secret.get_secret_value())):
        raise AppError("AUTH_REQUIRED", "내부 토큰이 맞지 않아요")
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_REPORT_BYTES:
            raise AppError("VALIDATION_FAILED", "보고가 너무 커요")
        chunks.append(chunk)
    try:
        report = json.loads(b"".join(chunks))
    except ValueError:
        raise AppError("VALIDATION_FAILED", "JSON이 아니에요") from None
    if not isinstance(report, dict) or report.get("source") not in SOURCES:
        raise AppError("VALIDATION_FAILED", "알 수 없는 보고예요")
    request.app.state.ops_reports.put(report["source"], report, time.time())
    return Response(status_code=204)
