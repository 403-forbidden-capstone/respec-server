"""시간 초과 때 시도를 끊지 않음(연결 풀) · 못 보낸 길찾기 · 푸시 연결 실패 · 요청 마감이 안 섞임"""

import asyncio

import httpx
import pytest

from app.core import safety
from app.core.safety import budget
from app.core.safety.config import Policy
from app.core.safety.middleware import BudgetMiddleware
from app.kakao import WALK_URL, KakaoError, kakao_travel_minutes
from app.shared.push import SendOptions, send_expo_messages
from tests.shared.push_support import no_sleep
from tests.test_kakao_travel import DEST, ORIGIN, TRANSIT_JSON, fake_kakao, ok

TOKEN = "ExponentPushToken[aaaaaaaaaaaaaaaaaaaaaa]"
POLICY = Policy(timeout=0.05)


def run(coro):
    return asyncio.run(coro)


def test_시간이_지나면_시도를_끊지_않고_버려_둠():
    """wait_for로 끊으면 연결 중인 httpx 요청이 공용 연결 풀에 자리를 영영 남김 — 버려 두면 스스로 끝남"""
    seen = []

    async def attempt(_seconds: float):
        try:
            await asyncio.sleep(0.15)
        except asyncio.CancelledError:
            seen.append("cancelled")
            raise
        seen.append("finished")
        raise httpx.ReadError("늦게 온 실패")  # 버린 시도의 실패는 조용히

    async def go():
        with pytest.raises(TimeoutError):
            await safety.call(POLICY, "t", attempt)
        assert seen == []
        await asyncio.sleep(0.25)

    run(go())
    assert seen == ["finished"]


def test_부른_쪽이_취소하면_시도도_취소():
    seen = []

    async def attempt(_seconds: float):
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            seen.append("cancelled")
            raise

    async def go():
        task = asyncio.create_task(safety.call(Policy(timeout=10), "t", attempt))
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert seen == ["cancelled"]

    run(go())


@pytest.mark.parametrize("name", ["DB_READ", "KAKAO"])
def test_DB_카카오는_바깥에서_안_끊고_httpx_시간_제한만(name):
    policy = getattr(safety.config, name)
    assert policy.wall_clock is False
    limits = safety.http_timeout(policy.timeout)
    # 풀 기다리기만 길게 — 그 시간 초과가 나는 순간 httpcore가 "연결 중" 자리를 남길 수 있음
    assert (limits.connect, limits.read, limits.write, limits.pool) == (
        *[policy.timeout] * 3,
        safety.config.POOL_WAIT_SECONDS,
    )


def test_wall_clock을_끈_호출은_시도를_그대로_기다림():
    async def slow(_seconds: float):
        await asyncio.sleep(0.1)
        return httpx.Response(200)

    assert run(safety.call(Policy(timeout=0.01, wall_clock=False), "t", slow)).status_code == 200


def test_도보_구간을_못_보내면_짧은_길찾기_값_대신_실패():
    handlers = {"https://dapi.kakao.com/v2/routing/publictraffic": ok(TRANSIT_JSON), WALK_URL: ok({})}

    async def go():
        breaker = safety.registry().breaker("kakao_walk")
        breaker._open(__import__("time").monotonic())
        async with httpx.AsyncClient(transport=fake_kakao(handlers)) as client:
            await kakao_travel_minutes(client, "KEY", origin=ORIGIN, destination=DEST, transport="TRANSIT")

    with pytest.raises(KakaoError) as caught:
        run(go())
    assert caught.value.kind == "CIRCUIT_OPEN"


def push(fetch):
    return run(
        send_expo_messages(
            [{"to": TOKEN, "title": "t", "body": "b"}], SendOptions(fetch_impl=fetch, sleep=no_sleep)
        )
    )


def test_푸시_연결_시간_초과는_보내지_않은_것이라_한_번_더():
    calls = []

    async def fetch(url, **_kwargs):
        calls.append(url)
        if len(calls) == 1:
            raise httpx.ConnectTimeout("connect")
        return httpx.Response(200, json={"data": [{"status": "ok", "id": "t-1"}]})

    assert push(fetch)["sent"] == 1 and len(calls) == 2


def test_푸시_답_시간_초과는_다시_안_보냄():
    calls = []

    async def fetch(url, **_kwargs):
        calls.append(url)
        raise httpx.ReadTimeout("read")

    assert push(fetch)["failed"] == 1 and len(calls) == 1


def test_앞_요청의_마감을_물려받지_않음():
    seen = []

    async def app(_scope, _receive, _send):
        seen.append(budget.remaining())

    async def go():
        with budget.request_budget(0.001):
            for path in ("/fn/alarm-commit", "/fn/alarm-roll", "/health"):
                await BudgetMiddleware(app)({"type": "http", "path": path}, None, None)

    run(go())
    assert seen[0] > 20 and seen[1] is None and seen[2] is None
