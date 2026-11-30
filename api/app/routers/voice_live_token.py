"""voice-live-token — 본 레포 Edge `voice-live-token/index.ts`의 서버판 (`POST /fn/voice-live-token`) — 실시간 음성 대화(Gemini Live) 1회용 토큰

  앱은 이 토큰으로 Gemini Live WebSocket에 바로 붙음. GEMINI_API_KEY는 서버에만 있고 앱에는 1회용 토큰만 감
  요청: 본문 없음 | { session_id } — 있으면 그 대화방의 앞 대화(같은 날 앞 구간 포함)를 지침에 붙임 (내 세션만, 못 읽으면 앞 대화 없이)
  응답: { token, model }
  오류: AUTH_REQUIRED · NOT_CONFIGURED(키 없음) · VOICE_UNAVAILABLE(Google이 토큰을 안 줌)
순서는 Edge와 같음: 토큰 확인(401) → 키 확인(503) → 본문 · 앞 대화(실패해도 계속) → 토큰 만들기.
"""

import json
import logging
import re
from typing import Any

from fastapi import APIRouter, Request

from ..core.auth import CurrentUser
from ..core.errors import AppError
from ..core.read import js_trim
from ..shared.auth import bearer_of
from ..shared.supabase import create_user_client
from ..talk.live_token import create_live_token, live_history
from ..talk.session import load_session, room_turns

log = logging.getLogger("respec.talk")

router = APIRouter()

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE | re.ASCII)


def require_gemini_key(request: Request) -> str:
    """원본 requireEnv('GEMINI_API_KEY') — 앞뒤 공백을 지우고, 비면 NOT_CONFIGURED (routine-live-token도 씀)"""
    secret = request.app.state.settings.gemini_api_key
    key = js_trim(secret.get_secret_value()) if secret is not None else ""
    if not key:
        raise AppError("NOT_CONFIGURED", "서버 설정이 아직 안 됐어요 (GEMINI_API_KEY)")
    return key


def _reject_constant(name: str) -> Any:
    raise ValueError(name)  # NaN · Infinity는 JSON이 아님


def _session_id_of(raw: bytes) -> Any:
    """원본 `raw.trim() ? JSON.parse(raw).session_id : undefined` — 본문이 null이면 오류(부른 쪽이 잡음)"""
    text = raw.decode("utf-8-sig", errors="replace")
    if not js_trim(text):
        return None
    parsed = json.loads(text, parse_constant=_reject_constant)
    if parsed is None:
        raise TypeError("본문이 null")
    return parsed.get("session_id") if isinstance(parsed, dict) else None


@router.post("/fn/voice-live-token")
async def voice_live_token(request: Request, user: CurrentUser) -> dict[str, Any]:
    user_db = create_user_client(bearer_of(request))
    key = require_gemini_key(request)
    history = ""
    day: str | None = None  # 이어 쓰는 대화방의 기준일 — Live 날짜 해석('오늘')도 그 날로
    try:
        session_id = _session_id_of(await request.body())
        if isinstance(session_id, str) and _UUID.fullmatch(session_id):
            deps = {"userId": user.user_id, "userDb": user_db, "service": user_db}
            row = await load_session(deps, session_id)
            day = (row["server_state"].get("day") or {}).get("review")
            history = live_history(await room_turns(deps, row))  # 같은 대화방의 앞 구간 말까지
    except Exception as exc:  # noqa: BLE001 — 원본: 어떤 실패든 앞 대화 없이 시작
        log.error("[voice-live-token] 앞 대화를 못 읽음 — 없이 시작: %s", type(exc).__name__)
    return await create_live_token(key, {"history": history, "day": day, "http": request.app.state.http})
