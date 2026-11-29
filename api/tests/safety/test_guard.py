"""call() — 다시 하기 · 차단기 · 시간 제한 · 대체 훅을 한 번에 (가짜 시도, 네트워크 없음)"""

import asyncio

import httpx
import pytest

from app.core import safety
from app.core.safety import guard
from app.core.safety.config import Policy

POLICY = Policy(timeout=0.2, retries=1, breaker=True)


def run(coro):
    return asyncio.run(coro)


def attempts(*outcomes):
    """부를 때마다 다음 것을 돌려줌 — 숫자는 그 상태의 응답, 예외는 던짐, "hang"은 안 돌아옴"""
    log: list[float] = []
    queue = list(outcomes)

    async def attempt(seconds: float):
        log.append(seconds)
        out = queue.pop(0) if len(queue) > 1 else queue[0]
        if out == "hang":
            await asyncio.sleep(30)
        if isinstance(out, BaseException):
            raise out
        if isinstance(out, tuple):
            return httpx.Response(out[0], headers=out[1])
        return httpx.Response(out)

    attempt.log = log
    return attempt


@pytest.mark.parametrize(
    "first",
    [429, 500, 503, httpx.ConnectError("x"), httpx.ReadError("x"), httpx.RemoteProtocolError("x")],
)
def test_429_5xx_연결_끊김은_한_번_더(first):
    a = attempts(first, 200)
    assert run(safety.call(POLICY, "t", a)).status_code == 200
    assert len(a.log) == 2
    assert safety.registry().snapshot()["retries"] == {"t": 1}


@pytest.mark.parametrize("status", [200, 400, 401, 403, 404, 422])
def test_성공과_그_밖의_4xx는_한_번만(status):
    a = attempts(status)
    assert run(safety.call(POLICY, "t", a)).status_code == status
    assert len(a.log) == 1
    assert safety.registry().breaker("t").snapshot()["fail"] == 0


@pytest.mark.parametrize("first", ["hang", httpx.ReadTimeout("x"), httpx.ConnectTimeout("x")])
def test_시간_초과는_다시_안_함(first):
    a = attempts(first)
    with pytest.raises((TimeoutError, httpx.TimeoutException)):
        run(safety.call(POLICY, "t", a))
    assert len(a.log) == 1
    assert safety.registry().breaker("t").snapshot()["fail"] == 1


def test_다시_해도_실패면_마지막_응답_예외를_그대로():
    a = attempts(503, 502)
    assert run(safety.call(POLICY, "t", a)).status_code == 502
    a = attempts(httpx.ConnectError("x"), httpx.ReadError("y"))
    with pytest.raises(httpx.ReadError):
        run(safety.call(POLICY, "t", a))


def test_요청을_만들다_난_오류는_다시_안_하고_차단기에도_안_셈():
    a = attempts(httpx.InvalidURL("x"))
    with pytest.raises(httpx.InvalidURL):
        run(safety.call(POLICY, "t", a))
    assert len(a.log) == 1
    assert safety.registry().breaker("t").snapshot() == {
        "name": "t",
        "state": "closed",
        "calls": 1,
        "fail": 0,
        "opened": 0,
        "rejected": 0,
    }


def test_retry_after가_2초보다_길면_안_기다리고_그대로():
    a = attempts((429, {"retry-after": "17"}), 200)
    assert run(safety.call(POLICY, "t", a)).status_code == 429
    assert len(a.log) == 1


def test_기다림은_0_5초에서_1초_사이_retry_after가_더_길면_그만큼():
    assert guard.backoff_seconds(1, 0.0) == 0.5
    assert guard.backoff_seconds(1, 1.0) == 1.0
    assert guard.backoff_seconds(2, 0.0) == guard.backoff_seconds(2, 1.0) == 1.0
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    run(safety.call(POLICY, "t", attempts((503, {"retry-after": "1.5"}), 200), sleep=sleep))
    run(safety.call(POLICY, "t", attempts(503, 200), sleep=sleep))
    assert waits[0] == 1.5 and 0.5 <= waits[1] <= 1.0


def test_남은_시간이_기다림보다_짧으면_다시_안_함():
    a = attempts(503, 200)

    async def go():
        with safety.request_budget(0.3):  # 기다림(0.5초 이상)이 안 들어감
            return await safety.call(POLICY, "t", a)

    assert run(go()).status_code == 503
    assert len(a.log) == 1


def test_남은_시간만큼만_기다리고_마감_때문에_잘린_시간_초과는_차단기에_안_셈():
    a = attempts("hang")

    async def go():
        with safety.request_budget(0.1):
            await safety.call(Policy(timeout=4.0, breaker=True), "t", a)

    with pytest.raises(TimeoutError):
        run(go())
    assert a.log[0] == pytest.approx(0.1, abs=0.02)
    assert safety.registry().breaker("t").snapshot()["calls"] == 0


def test_남은_시간이_없으면_안_보내고_budget_exceeded():
    a = attempts(200)

    async def go():
        with safety.request_budget(0.0):
            await safety.call(POLICY, "t", a)

    with pytest.raises(safety.BudgetExceeded):
        run(go())
    assert a.log == []
    assert safety.registry().snapshot()["budget_exceeded"] == {"t": 1}


def test_차단기가_열리면_안_보내고_바로_circuit_open():
    a = attempts(500)

    async def go():
        for _ in range(10):
            try:
                await safety.call(Policy(timeout=1.0, breaker=True), "t", a)
            except safety.CircuitOpen:
                break

    run(go())
    sent = len(a.log)
    assert sent == 10
    with pytest.raises(safety.CircuitOpen):
        run(safety.call(Policy(timeout=1.0, breaker=True), "t", a))
    assert len(a.log) == sent


def test_다시_하려는데_차단기가_열렸으면_앞_결과를_그대로():
    policy = Policy(timeout=1.0, breaker=True)
    for _ in range(9):
        run(safety.call(policy, "t", attempts(500)))
    a = attempts(503, 200)
    assert run(safety.call(Policy(timeout=1.0, retries=1, breaker=True), "t", a)).status_code == 503
    assert len(a.log) == 1


def test_동시_수를_넘고_줄이_차면_overloaded(monkeypatch):
    monkeypatch.setitem(safety.config.LIMITS, "tiny", 1)
    monkeypatch.setattr(safety.config, "QUEUE_SIZE", 0)
    safety.reset()
    policy = Policy(timeout=1.0, limit="tiny")

    async def go():
        gate = asyncio.Event()

        async def slow(_seconds):
            await gate.wait()
            return httpx.Response(200)

        first = asyncio.create_task(safety.call(policy, "t", slow))
        await asyncio.sleep(0)
        with pytest.raises(safety.Overloaded):
            await safety.call(policy, "t", slow)
        gate.set()
        return (await first).status_code

    assert run(go()) == 200
    assert safety.registry().snapshot()["limits"][0]["rejected"] == 1


def test_취소되면_동시_수와_차단기_시험_자리를_돌려놓음():
    policy = Policy(timeout=5.0, breaker=True, limit="kakao")

    async def go():
        task = asyncio.create_task(safety.call(policy, "t", attempts("hang")))
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(go())
    assert safety.registry().limiter("kakao").active == 0
    assert safety.registry().breaker("t").snapshot()["calls"] == 0


def test_대체_훅은_잡는_예외만_대체하고_셈():
    async def broken():
        raise safety.CircuitOpen("t")

    async def instead(exc):
        return f"대체: {type(exc).__name__}"

    assert (
        run(safety.with_fallback("guide", broken, instead, catch=(safety.SafetyError,)))
        == "대체: CircuitOpen"
    )
    assert safety.registry().snapshot()["fallbacks"] == {"guide": 1}

    async def bug():
        raise KeyError("x")

    with pytest.raises(KeyError):
        run(safety.with_fallback("guide", bug, instead, catch=(safety.SafetyError,)))


def test_동기_재시도는_읽기_길만_한_번_더():
    calls: list[int] = []

    def send():
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ConnectError("x")
        return httpx.Response(200)

    waits: list[float] = []
    assert safety.call_sync(safety.config.DB_READ, "db", send, sleep=waits.append).status_code == 200
    assert len(calls) == 2 and 0.5 <= waits[0] <= 1.0
    calls.clear()

    def always():
        calls.append(1)
        return httpx.Response(503)

    assert safety.call_sync(safety.config.DB_READ, "db", always, sleep=waits.append).status_code == 503
    assert len(calls) == 2
