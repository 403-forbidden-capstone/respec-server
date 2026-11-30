"""계약 시험 서버 실행기(serve_server.py)의 AI 부분 — 서버 코드는 안 고치고 이 실행기에서 실행 때 값만 바꿈.

  · 모델 주소(Gemini generateContent · TTS · Live 토큰 · Claude Messages) 모듈 값 → 가짜 모델 서버
  · 공용 httpx 클라이언트는 로컬 주소만 보냄(create_app의 transport 인자) — 진짜 모델 · 바깥 서비스로 나가지 않음
  · 가짜 키 · 사용량 상한 등 시험 값(ai_settings.profile_env) — Edge 사본의 functions/.env와 같은 값
  · 이 실행기에만 있는 주소(서버 코드에는 없음)
      POST /__contract/reset {profile, fallback}  경우 사이에 프로세스 안 상태(차단기 · 동시 수 · 사용자 횟수 · 비용 장부 · 사용량 관문)를 비우고
                                                  프로필 값 · 대체 모델 켜기를 바꿈
      GET  /__contract/idle                       응답 뒤에 도는 작업(자동 정리 · 호출 기록) 수
"""

from __future__ import annotations

import asyncio
import importlib
import os

import ai_settings as cfg
import httpx
from fastapi import Request

LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
# (모듈, 주소 상수, 가짜 서버의 길). 모듈이 아직 없으면(이식 전) 건너뜀 — 모듈이 있는데 상수가 없으면 실패
MODEL_URLS = (
    ("app.ai.gemini", "BASE_URL", "/gemini/v1beta/models"),
    ("app.talk.tts", "URL", "/gemini/v1beta/interactions"),
    ("app.talk.live_token", "LIVE_TOKEN_URL", "/gemini/v1beta/auth_tokens"),
    ("app.ai.anthropic", "MESSAGES_URL", "/anthropic/v1/messages"),
)


class LocalOnly(httpx.AsyncHTTPTransport):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.host not in LOCAL_HOSTS:
            raise httpx.ConnectError(f"계약 시험: 바깥 주소로는 보내지 않음 ({request.url.host})", request=request)
        return await super().handle_async_request(request)


def apply_env(profile: str) -> None:
    for name in cfg.MANAGED:
        os.environ.pop(name, None)
    os.environ.update(cfg.profile_env(profile))


def patch_urls() -> list[str]:
    base = f"http://127.0.0.1:{cfg.FAKE_MODEL_PORT}"
    patched = []
    for module_name, attr, path in MODEL_URLS:
        try:
            module = importlib.import_module(module_name)
        except ModuleNotFoundError as exc:
            if exc.name == module_name:
                continue
            raise
        if not hasattr(module, attr):
            raise SystemExit(f"{module_name}.{attr}가 없음 — 서버 코드가 바뀌었는지 확인 (serve_ai.py MODEL_URLS)")
        setattr(module, attr, base + path)
        patched.append(f"{module_name}.{attr}")
    return patched


def _busy(app) -> int:
    background = getattr(app.state, "background", None)
    recording = getattr(getattr(app.state, "llm", None), "_recording", ())
    return (background.running if background is not None else 0) + len(recording)


def _add_routes(app) -> None:
    async def reset(request: Request) -> dict:
        from app.ai import setup as ai_setup
        from app.ai.gateway import Models
        from app.core import safety
        from app.core.config import Settings
        from app.core.safety import config as safety_config
        from app.core.safety.rate import UserRateLimiter
        from app.shared import supabase as shared_supabase

        body = await request.json()
        profile = body.get("profile") or "default"
        state = request.app.state
        for _ in range(200):  # 앞 경우의 뒤 작업이 다음 경우의 DB를 건드리지 않게 최대 20초 기다림
            if not _busy(request.app):
                break
            await asyncio.sleep(0.1)
        apply_env(profile)
        safety.reset()
        state.user_limiter = UserRateLimiter(
            safety_config.USER_REQUESTS_PER_MINUTE,
            safety_config.USER_LIMIT_MAX_USERS,
            burst=safety_config.USER_REQUEST_BURST,
        )
        try:
            quota = importlib.import_module("app.talk.quota")
        except ModuleNotFoundError:
            quota = None
        if quota is not None:
            quota._shared_log.entries.clear()
            quota._shared_log.in_flight = 0
        settings = Settings()  # 바뀐 환경에서 다시
        state.settings = settings
        shared_supabase.configure(settings, state.http)
        await ai_setup.close(state.llm)
        state.llm = ai_setup.create_gateway(settings, state.http)
        if body.get("fallback") is False:
            state.llm.models = Models(state.llm.models.primary, None)
        return {
            "profile": profile,
            "configured": state.llm.client is not None,
            "primary": state.llm.models.primary,
            "fallback": state.llm.models.fallback,
        }

    async def idle(request: Request) -> dict:
        return {"busy": _busy(request.app)}

    app.add_api_route("/__contract/reset", reset, methods=["POST"])
    app.add_api_route("/__contract/idle", idle, methods=["GET"])


def install() -> None:
    """serve_server.py가 서버를 띄우기 전에 한 번 — app.main.create_app을 감싼 것으로 바꿈"""
    apply_env("default")
    patched = patch_urls()
    main = importlib.import_module("app.main")
    original = main.create_app

    def create_contract_app(*args, **kwargs):
        kwargs.setdefault("transport", LocalOnly())
        app = original(*args, **kwargs)
        _add_routes(app)
        return app

    main.create_app = create_contract_app
    print(f"AI 시험 값 적용: 모델 주소 {len(patched)}곳 → 127.0.0.1:{cfg.FAKE_MODEL_PORT} ({', '.join(patched)})", flush=True)
