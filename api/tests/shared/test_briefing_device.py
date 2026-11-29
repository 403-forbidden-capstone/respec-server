"""기기 전용 키(#515) — 발급 · 다시 발급 · 폐기 · 만료 · 다른 사용자 차단 (본 레포 briefing-device.test.ts 이식)"""

import asyncio
import functools
import json
import re
from datetime import UTC, datetime, timedelta

import pytest

from app.core.errors import AppError
from app.shared.briefing_device import (
    DEVICE_KEY_TTL,
    device_token_hash,
    device_user,
    issue_device_key,
    revoke_device_key,
)
from app.shared.js import parse_iso, to_iso

from ..fake_db import FakeDb

A = "11111111-1111-4111-8111-111111111111"
B = "22222222-2222-4222-8222-222222222222"
PHONE = "33333333-3333-4333-8333-333333333333"
NOW = datetime(2026, 11, 14, tzinfo=UTC)


def async_test(fn):
    @functools.wraps(fn)
    def wrapper():
        asyncio.run(fn())

    return wrapper


async def refused(db, header, now=NOW):
    with pytest.raises(AppError) as caught:
        await device_user(db, header, now)
    assert caught.value.code == "AUTH_REQUIRED"


def bearer(token: str) -> str:
    return f"Bearer {token}"


def test_해시는_Edge와_같은_SHA256_16진수():
    # node: createHash('sha256').update('bdk_' + 'a'.repeat(43)).digest('hex')
    token = "bdk_" + "a" * 43
    assert device_token_hash(token) == __import__("hashlib").sha256(token.encode()).hexdigest()
    assert re.fullmatch(r"[0-9a-f]{64}", device_token_hash(token))


@async_test
async def test_발급한_키로_사용자를_알아냄_서버에는_해시만_30일_만료():
    db = FakeDb()
    out = await issue_device_key(db, A, PHONE, NOW)
    token = out["token"]
    assert re.fullmatch(r"bdk_[A-Za-z0-9_-]{43}", token)
    assert parse_iso(out["expires_at"]) == NOW + DEVICE_KEY_TTL
    [row] = db.rows("briefing_devices")
    assert row["token_hash"] == device_token_hash(token)
    assert token[4:] not in json.dumps(db.rows("briefing_devices"))
    assert await device_user(db, bearer(token), NOW + timedelta(seconds=1)) == A
    assert row["last_used_at"] == to_iso(NOW + timedelta(seconds=1))
    assert await device_user(db, f"  bearer   {token}  ", NOW) == A  # 대소문자 · 공백은 Edge처럼 받음


@async_test
async def test_없음_모양_틀림_지어낸_키_만료_폐기_예전_키는_거절():
    db = FakeDb()
    for header in (None, "", bearer("eyJhbGciOi.jwt.like"), bearer("bdk_" + "a" * 43), "Basic x"):
        await refused(db, header)
    first = await issue_device_key(db, A, PHONE, NOW)
    await refused(db, bearer(first["token"]), NOW + DEVICE_KEY_TTL)  # 만료
    second = await issue_device_key(db, A, PHONE, NOW)  # 다시 발급 — 같은 줄의 해시만 바뀜
    assert len(db.rows("briefing_devices")) == 1
    await refused(db, bearer(first["token"]))
    assert await device_user(db, bearer(second["token"]), NOW) == A
    await revoke_device_key(db, A, PHONE)  # 로그아웃
    await refused(db, bearer(second["token"]))


@async_test
async def test_계정마다_따로_남의_줄은_못_지움_만료된_줄은_다음_발급_때_치움():
    db = FakeDb()
    a = await issue_device_key(db, A, PHONE, NOW)
    b = await issue_device_key(db, B, PHONE, NOW)
    assert await device_user(db, bearer(a["token"]), NOW) == A
    assert await device_user(db, bearer(b["token"]), NOW) == B
    await revoke_device_key(db, B, PHONE)
    assert await device_user(db, bearer(a["token"]), NOW) == A
    other = "44444444-4444-4444-8444-444444444444"
    await issue_device_key(db, A, other, NOW + DEVICE_KEY_TTL + timedelta(milliseconds=1))
    assert [r["device_id"] for r in db.rows("briefing_devices")] == [other]
    for bad in (issue_device_key(db, A, "not-a-uuid", NOW), revoke_device_key(db, A, "")):
        with pytest.raises(AppError) as caught:
            await bad
        assert caught.value.code == "VALIDATION_FAILED"
