"""Supabase Auth 호출 두 가지 — 본 레포 Edge가 supabase-js로 하던 `auth.getUser(token)`과 `auth.admin.deleteUser(id)`를 httpx로

계정 삭제(account-delete)와 기기 키 발급 · 폐기(briefing-device)가 씀. 다른 함수는 토큰을 서버가 직접 확인(core/auth.py JWKS)하지만,
되돌릴 수 없는 쓰기와 오래 가는 열쇠 발급은 Auth에 한 번 더 물음 (JWKS 확인만으로는 로그아웃 · 계정 삭제 뒤의 토큰이 만료까지 통과함 — 설계 S4).
요청 모양은 auth-js와 같게: GET /auth/v1/user · DELETE /auth/v1/admin/users/<id> {"should_soft_delete": false}.
네트워크 실패도 예외 대신 AuthApiError로 돌려줌. 토큰 · 키 · 응답 본문은 로그에 안 남김.
"""

import logging
from dataclasses import dataclass
from typing import Any

import httpx

from ..core import safety
from ..core.auth import MSG_EXPIRED, MSG_UNAVAILABLE
from ..core.errors import AppError

log = logging.getLogger("respec.auth_admin")

# 계정 삭제는 딸린 줄을 같이 지워 공용 제한(HTTP_TIMEOUT_SECONDS, 기본 3초)보다 오래 걸릴 수 있음 (Edge에는 제한이 없음)
DELETE_TIMEOUT_SECONDS = 20.0


@dataclass(frozen=True)
class AuthApiError:
    message: str
    status: int | None = None  # None = Auth에 못 닿음
    code: str | None = None  # GoTrue error_code (예: user_not_found)


def _error_of(response: httpx.Response) -> AuthApiError:
    try:
        body: Any = response.json()
    except ValueError:
        body = None
    body = body if isinstance(body, dict) else {}
    text = next(
        (v for k in ("msg", "message", "error_description", "error") if isinstance(v := body.get(k), str)),
        f"HTTP {response.status_code}",
    )
    code = body.get("error_code") or body.get("code")
    return AuthApiError(
        message=text, status=response.status_code, code=code if isinstance(code, str) else None
    )


class AuthAdmin:
    def __init__(self, http: httpx.AsyncClient, supabase_url: str, service_key: str) -> None:
        self._http = http
        self._base = f"{supabase_url.rstrip('/')}/auth/v1"
        self._service_key = service_key

    async def get_user(self, token: str, anon_key: str) -> str | AuthApiError:
        """토큰의 주인 id. Auth가 거절하면(지워진 계정 · 끝난 로그인) 그 상태 번호의 AuthApiError"""
        try:
            response = await self._http.get(
                f"{self._base}/user", headers={"apikey": anon_key, "Authorization": f"Bearer {token}"}
            )
        except httpx.HTTPError as exc:
            return AuthApiError(message=type(exc).__name__)
        if response.status_code != 200:
            return _error_of(response)
        try:
            user_id = response.json().get("id")
        except (ValueError, AttributeError):
            user_id = None
        if not isinstance(user_id, str) or not user_id:
            return AuthApiError(message="no user in response", status=response.status_code)
        return user_id

    async def delete_user(self, user_id: str) -> AuthApiError | None:
        try:
            response = await self._http.request(
                "DELETE",
                f"{self._base}/admin/users/{user_id}",
                headers={"apikey": self._service_key, "Authorization": f"Bearer {self._service_key}"},
                json={"should_soft_delete": False},
                timeout=safety.http_timeout(DELETE_TIMEOUT_SECONDS),
            )
        except httpx.HTTPError as exc:
            return AuthApiError(message=type(exc).__name__)
        return None if response.is_success else _error_of(response)


async def require_live_user(auth: AuthAdmin, token: str, anon_key: str, user_id: str) -> None:
    """서명 확인(JWKS)을 지난 토큰을 Auth에 한 번 더 물음 — 끝난 로그인 · 지워진 계정은 거절 (Edge의 auth.getUser와 같음).
    AUTH_REQUIRED는 Auth가 오류 코드를 달고 401 · 403 · 404로 거절했을 때만. 코드 없는 거절(서버 열쇠가 틀림 · 게이트웨이) · 못 닿음 · 5xx는
    AUTH_UNAVAILABLE — 앱이 401을 '계정이 이미 지워짐'으로 읽고 기기를 비우지 않게"""
    found = await auth.get_user(token, anon_key)
    if isinstance(found, AuthApiError):
        if found.status in (401, 403, 404) and found.code:
            raise AppError("AUTH_REQUIRED", MSG_EXPIRED)
        log.warning("Auth 확인 실패 status=%s code=%s", found.status, found.code)
        raise AppError("AUTH_UNAVAILABLE", MSG_UNAVAILABLE)
    if found != user_id:
        raise AppError("AUTH_REQUIRED", MSG_EXPIRED)
