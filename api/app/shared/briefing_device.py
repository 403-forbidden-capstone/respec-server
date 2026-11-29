"""본 레포 supabase/functions/_shared/briefing-device.ts의 서버판 (기준 9b83edcd) — 기기 전용 키 (#515)

폰 네이티브가 앱 없이 새벽에 본인 기상 브리핑을 받고, 알림 버튼 기록 · 자동 기상 판정을 올릴 때(alarm-events-device) 쓰는 키.
  발급 · 폐기: briefing-device (앱 로그인 토큰). 확인: Authorization: Bearer bdk_…
  서버에는 SHA-256 해시만 (briefing_devices.token_hash). 원문은 발급 응답에 한 번만 실리고 폰에만 남음
  한 사용자 · 한 기기에 한 줄 — 다시 발급하면 해시가 바뀌어 예전 키는 바로 못 씀. 로그아웃 = 줄 삭제
Edge와 같은 표 · 같은 해시라 어느 쪽에서 발급한 키든 양쪽에서 통함.
"""

import base64
import hashlib
import re
import secrets
from datetime import datetime, timedelta
from typing import Any

from ..core.errors import AppError
from .db import must
from .js import parse_iso, to_iso
from .supabase import Db

# 키 수명 — 앱을 열 때 남은 기간이 7일 밑이면 앱이 새로 받음 (mobile lib/alarmSync/briefingDevice.ts)
DEVICE_KEY_TTL = timedelta(days=30)
_PREFIX = "bdk_"
_TOKEN = re.compile(r"bdk_[A-Za-z0-9_-]{43}")
_BEARER = re.compile(r"Bearer\s+(\S+)", re.IGNORECASE | re.ASCII)
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE | re.ASCII)


def new_device_token() -> str:
    """새 키 원문 — 32바이트 난수 base64url (43자)"""
    return _PREFIX + base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii").rstrip("=")


def device_token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def valid_device_id(device_id: Any) -> bool:
    return isinstance(device_id, str) and _UUID.fullmatch(device_id) is not None


async def issue_device_key(service: Db, user_id: str, device_id: str, now: datetime) -> dict[str, str]:
    """이 기기의 키 발급 · 다시 발급 — 같은 (사용자, 기기) 줄의 해시를 바꿈. 이 사용자의 만료된 줄은 같이 치움"""
    if not valid_device_id(device_id):
        raise AppError("VALIDATION_FAILED", "device_id가 필요해요")
    must(
        "expired device keys",
        await service.from_("briefing_devices").delete().eq("user_id", user_id).lt("expires_at", to_iso(now)),
    )
    token = new_device_token()
    expires_at = to_iso(now + DEVICE_KEY_TTL)
    must(
        "device key",
        await service.from_("briefing_devices").upsert(
            {
                "user_id": user_id,
                "device_id": device_id,
                "token_hash": device_token_hash(token),
                "expires_at": expires_at,
                "last_used_at": None,
            },
            on_conflict="user_id,device_id",
        ),
    )
    return {"token": token, "expires_at": expires_at}


async def revoke_device_key(service: Db, user_id: str, device_id: str) -> None:
    """로그아웃 — 이 사용자의 그 기기 줄만 지움 (남의 줄은 못 지움)"""
    if not valid_device_id(device_id):
        raise AppError("VALIDATION_FAILED", "device_id가 필요해요")
    must(
        "revoke device key",
        await service.from_("briefing_devices").delete().eq("user_id", user_id).eq("device_id", device_id),
    )


async def device_user(service: Db, authorization: str | None, now: datetime) -> str:
    """요청의 기기 키 → 사용자 id. 없거나 · 모양이 틀리거나 · 폐기됐거나 · 만료면 AUTH_REQUIRED (폰은 갱신만 멈추고 저장된 브리핑으로 울림)"""
    match = _BEARER.fullmatch((authorization or "").strip())
    if not match or not _TOKEN.fullmatch(match.group(1)):
        raise AppError("AUTH_REQUIRED", "기기 키가 필요해요")
    token_hash = device_token_hash(match.group(1))
    row = must(
        "device key",
        await service.from_("briefing_devices")
        .select("user_id, device_id, expires_at")
        .eq("token_hash", token_hash)
        .maybe_single(),
    )
    if not row or parse_iso(row["expires_at"]) <= now:
        raise AppError("AUTH_REQUIRED", "기기 키가 만료됐어요")
    # 마지막 사용 시각은 기록용 — 못 써도 요청은 처리함
    await service.from_("briefing_devices").update({"last_used_at": to_iso(now)}).eq("token_hash", token_hash)
    return row["user_id"]
