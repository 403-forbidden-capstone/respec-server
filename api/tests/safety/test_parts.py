"""안전장치 부품 — 시간 예산 · 차단기 · 동시 수 (가짜 시계, 네트워크 없음)"""

import asyncio

import pytest

from app.core import safety
from app.core.safety import budget
from app.core.safety.breaker import CLOSED, HALF_OPEN, OPEN, Breaker
from app.core.safety.limiter import Limiter
from app.core.safety.middleware import budget_seconds


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


# ---- 시간 예산 --------------------------------------------------------------


def test_마감_안에서는_남은_시간과_호출_제한_중_짧은_것():
    clock = Clock()
    assert budget.remaining() is None
    assert budget.timeout_for(4.0) == 4.0
    with safety.request_budget(15.0, clock):
        assert budget.timeout_for(4.0) == 4.0
        clock.now += 13.0
        assert budget.timeout_for(4.0) == pytest.approx(2.0)
        clock.now += 10.0
        assert budget.remaining() == 0.0
    assert budget.remaining() is None


def test_안쪽_마감은_바깥보다_늘릴_수_없음():
    clock = Clock()
    with safety.request_budget(5.0, clock):
        with safety.request_budget(60.0, clock):
            assert budget.remaining() == pytest.approx(5.0)
        with safety.request_budget(1.0, clock):
            assert budget.remaining() == pytest.approx(1.0)
        assert budget.remaining() == pytest.approx(5.0)


def test_쓰기를_시작하면_그_요청의_뒤_호출에는_마감이_없음_나눠_돈_작업에도():
    clock = Clock()

    async def go() -> tuple:
        with safety.request_budget(1.0, clock):

            async def write() -> None:
                safety.mark_write()

            await asyncio.gather(write())  # 작업이 문맥을 복사해도 같은 마감 객체
            clock.now += 100.0
            return budget.remaining(), budget.timeout_for(3.0)

    assert asyncio.run(go()) == (None, 3.0)


def test_안쪽에서_쓰면_바깥_마감도_끝():
    clock = Clock()
    with safety.request_budget(10.0, clock):
        with safety.request_budget(5.0, clock):
            safety.mark_write()
        assert budget.remaining() is None


def test_주소별_요청_마감():
    assert budget_seconds("/fn/place-search") == 4.0
    assert budget_seconds("/fn/alarm-roll") is None
    assert budget_seconds("/fn/new-route") == safety.config.TURN_SECONDS == 15.0  # 표에 없는 /fn/*
    assert budget_seconds("/fn/voice-turn") == 30.0  # 원본 turn.ts의 서버 전체 마감
    assert budget_seconds("/fn/voice-commit") == 43.0  # 앱 대기 45초보다 조금 짧게
    assert budget_seconds("/health") is None
    assert budget_seconds("/ops/summary") is None


# ---- 차단기 ----------------------------------------------------------------


def _run(breaker: Breaker, *oks: bool) -> None:
    for ok in oks:
        permit = breaker.allow()
        assert permit is not None
        breaker.record(permit, ok)


def test_10건_이상이고_절반_넘게_실패하면_열림_9건이면_안_열림():
    clock = Clock()
    b = Breaker("x", clock=clock)
    _run(b, *([False] * 9))
    assert b.snapshot()["state"] == CLOSED
    _run(b, True)  # 10건 중 9건 실패
    assert b.snapshot()["state"] == OPEN
    assert b.allow() is None
    assert b.snapshot()["opened"] == 1 and b.snapshot()["rejected"] == 1


def test_실패가_절반_미만이면_안_열리고_딱_절반이면_열림():
    b = Breaker("x", clock=Clock())
    _run(b, *([True] * 6), *([False] * 4))
    assert b.snapshot()["state"] == CLOSED
    b = Breaker("y", clock=Clock())
    _run(b, *([True] * 5), *([False] * 5))
    assert b.snapshot()["state"] == OPEN


def test_1분_지난_결과는_안_셈():
    clock = Clock()
    b = Breaker("x", clock=clock)
    _run(b, *([False] * 9))
    clock.now += 61.0
    _run(b, False)
    assert b.snapshot() == {"name": "x", "state": CLOSED, "calls": 1, "fail": 1, "opened": 0, "rejected": 0}


def test_30초_뒤_한_건만_시험_성공하면_닫히고_실패하면_다시_30초():
    clock = Clock()
    b = Breaker("x", clock=clock)
    _run(b, *([False] * 10))
    clock.now += 29.9
    assert b.allow() is None
    clock.now += 0.2
    probe = b.allow()
    assert probe is not None and probe.probe
    assert b.snapshot()["state"] == HALF_OPEN
    assert b.allow() is None  # 시험 중에는 다른 호출 막음
    b.record(probe, False)
    assert b.snapshot()["state"] == OPEN
    clock.now += 30.0
    probe = b.allow()
    b.record(probe, True)
    assert b.snapshot()["state"] == CLOSED
    assert b.allow() is not None


def test_취소된_시험은_자리를_돌려놓고_옛_판의_결과는_버림():
    clock = Clock()
    b = Breaker("x", clock=clock)
    old = b.allow()
    _run(b, *([False] * 10))
    clock.now += 31.0
    probe = b.allow()
    b.record(old, True)  # 열리기 전에 시작한 호출의 늦은 성공 — 닫지 않음
    assert b.snapshot()["state"] == HALF_OPEN
    b.cancel(probe)
    assert b.allow() is not None  # 다시 시험 가능


# ---- 동시 수 · 줄 -----------------------------------------------------------


def test_동시_수만큼만_돌고_줄이_차면_바로_거절():
    async def go() -> dict:
        limiter = Limiter("x", 2, 1)
        gate = asyncio.Event()
        running: list[int] = []

        async def job() -> None:
            async with limiter.slot(5.0):
                running.append(1)
                await gate.wait()

        first = [asyncio.create_task(job()) for _ in range(3)]  # 2 실행 + 1 대기
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert (limiter.active, limiter.waiting, len(running)) == (2, 1, 2)
        with pytest.raises(safety.Overloaded):
            await limiter.acquire(5.0)  # 줄도 꽉 참 → 기다리지 않음
        gate.set()
        await asyncio.gather(*first)
        return limiter.snapshot()

    snapshot = asyncio.run(go())
    assert (snapshot["active"], snapshot["waiting"], snapshot["peak"], snapshot["rejected"]) == (0, 0, 2, 1)


def test_줄에서_시간_안에_차례가_안_오면_거절하고_자리는_안_샘():
    async def go() -> tuple:
        limiter = Limiter("x", 1, 5)
        await limiter.acquire(1.0)
        with pytest.raises(safety.Overloaded):
            await limiter.acquire(0.02)
        assert limiter.waiting == 0
        limiter.release()
        await limiter.acquire(0.02)  # 다시 바로 들어감
        limiter.release()
        return limiter.active, limiter.rejected

    assert asyncio.run(go()) == (0, 1)


def test_줄에서_취소돼도_자리가_안_샘():
    async def go() -> int:
        limiter = Limiter("x", 1, 5)
        await limiter.acquire(1.0)
        waiter = asyncio.create_task(limiter.acquire(5.0))
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        limiter.release()
        assert limiter.waiting == 0
        return limiter.active

    assert asyncio.run(go()) == 0


def test_차례를_받은_직후_취소돼도_자리를_돌려놓음():
    async def go() -> int:
        limiter = Limiter("x", 1, 5)
        await limiter.acquire(1.0)
        waiter = asyncio.create_task(limiter.acquire(5.0))
        await asyncio.sleep(0)
        limiter.release()  # 차례를 넘김
        waiter.cancel()  # 깨어나기 전에 취소
        with pytest.raises(asyncio.CancelledError):
            await waiter
        return limiter.active

    assert asyncio.run(go()) == 0


def test_설정_값_표_그대로():
    c = safety.config
    assert (c.KAKAO.timeout, c.PREDICT.timeout, c.DB_READ.timeout, c.PUSH.timeout) == (4.0, 1.5, 3.0, 5.0)
    assert (c.KAKAO.retries, c.PREDICT.retries, c.DB_READ.retries, c.PUSH.retries) == (1, 0, 1, 1)
    assert (
        c.BREAKER_WINDOW_SECONDS,
        c.BREAKER_FAILURE_RATIO,
        c.BREAKER_MIN_CALLS,
        c.BREAKER_OPEN_SECONDS,
    ) == (
        60.0,
        0.5,
        10,
        30.0,
    )
    assert c.LIMITS == {"llm": 8, "predict": 2, "kakao": 4, "live": 4} and c.QUEUE_SIZE == 20
    assert c.KAKAO.breaker and c.PREDICT.breaker and not c.DB_READ.breaker and not c.PUSH.breaker
