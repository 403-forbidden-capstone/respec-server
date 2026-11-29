"""Supabase Auth 호출 두 가지 — 본 레포 Edge가 supabase-js로 하던 `auth.getUser(token)`과 `auth.admin.deleteUser(id)`를 httpx로

계정 삭제(account-delete)만 씀. 다른 함수는 토큰을 서버가 직접 확인(core/auth.py JWKS)하지만, 되돌릴 수 없는 쓰기는 Auth에 한 번 더 물음
(JWKS 확인만으로는 이미 지워진 계정의 토큰이 만료까지 통과함 — 설계 S4).
요청 모양은 auth-js와 같게: GET /auth/v1/user · DELETE /auth/v1/admin/users/<id> {"should_soft_delete": false}.
네트워크 실패도 예외 대신 AuthApiError로 돌려줌. 토큰 · 키 · 응답 본문은 로그에 안 남김.
"""

from dataclasses import dataclass
from typing import Any

import httpx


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
            )
        except httpx.HTTPError as exc:
            return AuthApiError(message=type(exc).__name__)
        return None if response.is_success else _error_of(response)
