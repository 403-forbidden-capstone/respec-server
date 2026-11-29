"""account-delete — 본 레포 Edge `account-delete/index.ts`의 서버판 (`POST /fn/account-delete`, 설정 > [계정 삭제], 친구 12장)

  입력: 본문 없음 또는 {} (본인만. userId를 보내면 로그인한 사람 것과 같아야 하고 다르면 403)
  응답: { deleted: true, groups_left, groups_deleted, group_appointments_kept }
  순서도 Edge와 같음: 로그인 확인(401) → 본문 확인(400 · 403) → 서버 키로 준비 → 계정 삭제 (본문은 shared/account.py)
토큰은 서명 확인(JWKS) 뒤 Auth에 한 번 더 물음 (shared/auth_admin.py require_live_user — Edge의 auth.getUser와 같음).
  서버만 다른 곳: Auth에 못 닿음 · 5xx · 오류 코드 없는 거절은 AUTH_UNAVAILABLE 503 (Edge는 이때도 401 — 앱이 "이미 지워졌을 수 있음"으로 읽지 않게 가름)
"""

from fastapi import APIRouter, Request

from ..core.auth import CurrentUser, extract_bearer
from ..shared.account import read_account_delete_body, run_account_delete
from ..shared.auth_admin import AuthAdmin, require_live_user
from ..shared.env import anon_key, service_key, supabase_url
from ..shared.supabase import create_service_client

router = APIRouter()


@router.post("/fn/account-delete")
async def account_delete(request: Request, user: CurrentUser) -> dict:
    auth = AuthAdmin(request.app.state.http, supabase_url(), service_key())
    token = extract_bearer(request.headers.get("authorization")) or ""
    await require_live_user(auth, token, anon_key(), user.user_id)
    read_account_delete_body(await request.body(), user.user_id)
    return await run_account_delete(create_service_client(), auth.delete_user, user.user_id)
