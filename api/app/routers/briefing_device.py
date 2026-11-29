"""briefing-device — 본 레포 Edge `briefing-device/index.ts`의 서버판 (`POST /fn/briefing-device`, #515)

요청: { action: 'issue' | 'revoke', device_id: uuid } — 앱이 로그인 토큰으로 부름
응답: issue → { token, expires_at } (원문은 이 응답에만), revoke → { revoked: true }
줄은 서버 키로만 씀 (briefing_devices는 앱 권한 없음) — 늘 로그인한 user_id로. 본문은 shared/briefing_device.py
30일 가는 키를 내주므로 토큰은 서명 확인(JWKS) 뒤 Auth에 한 번 더 물음 (로그아웃한 토큰 거절 — Edge의 auth.getUser와 같음).
  서버만 다른 곳: Auth에 못 닿음 · 5xx · 오류 코드 없는 거절은 AUTH_UNAVAILABLE 503 (Edge는 401)
"""

from datetime import UTC, datetime

from fastapi import APIRouter, Request

from ..core.auth import CurrentUser, extract_bearer
from ..core.errors import AppError
from ..core.read import read_json
from ..shared.auth_admin import AuthAdmin, require_live_user
from ..shared.briefing_device import issue_device_key, revoke_device_key
from ..shared.env import anon_key, service_key, supabase_url
from ..shared.supabase import create_service_client

router = APIRouter()


@router.post("/fn/briefing-device")
async def briefing_device(request: Request, user: CurrentUser) -> dict:
    auth = AuthAdmin(request.app.state.http, supabase_url(), service_key())
    token = extract_bearer(request.headers.get("authorization")) or ""
    await require_live_user(auth, token, anon_key(), user.user_id)
    body = read_json(await request.body())
    body = body if isinstance(body, dict) else {}
    device_id = body.get("device_id") if isinstance(body.get("device_id"), str) else ""
    if body.get("action") == "issue":
        return await issue_device_key(create_service_client(), user.user_id, device_id, datetime.now(UTC))
    if body.get("action") == "revoke":
        await revoke_device_key(create_service_client(), user.user_id, device_id)
        return {"revoked": True}
    raise AppError("VALIDATION_FAILED", "action은 'issue' 또는 'revoke'예요")
