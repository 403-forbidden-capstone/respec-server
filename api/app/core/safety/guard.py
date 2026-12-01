"""바깥 호출 하나에 안전장치를 씌움 — 시간 예산 → 차단기 → 동시 수 → 시도(시간 제한) → 재시도

정상 길은 시도 한 번이고 결과를 그대로 돌려줌. 실패했을 때만 달라짐:
  · 429 · 5xx · 연결 끊김이면 지수 + 흔들기로 기다렸다 다시(남은 시간 안에서, 최대 policy.retries번). 시간 초과는 다시 안 함
  · 다시 해도 안 되면 마지막 응답(또는 예외)을 그대로 — 부르는 쪽의 오류 번역이 바뀌지 않음
  · 처음부터 보내지 않은 경우만 새 예외: CircuitOpen · Overloaded · BudgetExceeded (errors.py) — 부르는 쪽이 대체(503 안내 · P80 · 직접 입력 값)로
"""

import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from . import budget, config
from .breaker import Breaker, Permit
from .config import Policy
from .errors import BudgetExceeded, CircuitOpen, Overloaded
from .faults import Fault, Kind, exception_fault, response_fault
from .registry import registry

Sleep = Callable[[float], Awaitable[None]]

# 시험이 바꿔 끼움 (기다림 없애기)
_sleep: Sleep = asyncio.sleep
_random: Callable[[], float] = random.random


def http_timeout(seconds: float) -> httpx.Timeout:
    """공용 httpx 클라이언트의 호출에 넘길 시간 제한 — 연결 · 보내기 · 받기는 seconds, 풀 기다리기만 길게(config 참고)"""
    return httpx.Timeout(seconds, pool=config.POOL_WAIT_SECONDS)


def backoff_seconds(retry: int, rand: float) -> float:
    """retry번째(1부터) 다시 하기 전에 기다릴 시간 — [base·2^(n-1), 그 두 배] 안의 아무 값, 상한 max"""
    low = min(config.BACKOFF_MAX_SECONDS, config.BACKOFF_BASE_SECONDS * 2 ** (retry - 1))
    high = min(config.BACKOFF_MAX_SECONDS, low * 2)
    return low + (high - low) * rand


Remaining = Callable[[], float | None]


def _attempt_timeout(name: str, per_call: float, remaining: Remaining) -> float:
    left = remaining()
    seconds = per_call if left is None else min(per_call, left)
    if seconds < config.MIN_ATTEMPT_SECONDS and seconds < per_call:
        registry().count("budget_exceeded", name)
        raise BudgetExceeded(name)
    return seconds


def _settle(breaker: Breaker | None, permit: Permit | None, fault: Fault | None, full: bool) -> None:
    """시도 결과를 차단기에 — 우리 마감 때문에 잘린 시간 초과는 상대 탓이 아니라 안 셈"""
    if breaker is None or permit is None:
        return
    if fault is not None and fault.kind is Kind.TIMEOUT and not full:
        breaker.cancel(permit)
    else:
        breaker.record(permit, fault is None)


_abandoned: set[asyncio.Task] = set()  # 시간이 지나 버려 둔 시도 (끝날 때까지 참조를 들고 있음)


def _forget(task: asyncio.Task) -> None:
    _abandoned.discard(task)
    if not task.cancelled():
        task.exception()  # 버린 시도의 실패는 이미 시간 초과로 처리함


async def _within[T](coro: Awaitable[T], seconds: float) -> T:
    """seconds 안에 답이 없으면 TimeoutError — 그때 시도를 **끊지 않고 버려 둠**.

    시간 초과로 끊으면(asyncio.wait_for) 연결을 잡는 도중의 httpx 요청이 공용 연결 풀에 "연결 중" 자리를 영영 남기고,
    쌓이면 DB · 카카오 · 로그인 확인이 전부 멈춰 재시작해야 풀림. 버린 요청은 자기 httpx 시간 제한(같은 값)으로 끝남.
    부른 쪽이 취소하면(헤징에서 진 쪽 · 종료) 시도도 취소하고 끝난 것을 확인함
    """
    task = asyncio.ensure_future(coro)
    try:
        done, _ = await asyncio.wait({task}, timeout=seconds)
    except BaseException:
        task.cancel()
        await asyncio.wait({task})
        raise
    if done:
        return task.result()
    _abandoned.add(task)
    task.add_done_callback(_forget)
    raise TimeoutError


async def call[T](
    policy: Policy,
    name: str,
    attempt: Callable[[float], Awaitable[T]],
    *,
    classify: Callable[[Any], Fault | None] = response_fault,
    on_error: Callable[[BaseException], Fault | None] = exception_fault,
    timeout: float | None = None,
    retries: int | None = None,
    sleep: Sleep | None = None,
    remaining: Remaining = budget.remaining,
    min_attempt: float | None = None,
    queue_timeout: float | None = None,
) -> T:
    """attempt는 받은 초를 그 호출의 httpx timeout으로도 넘길 것(_within 참고).
    name = 지표 · 차단기 이름. attempt(남은 초)는 시도 하나. timeout · retries · sleep은 policy 값을 바꿀 때만.
    remaining = 남은 시간을 주는 함수(기본 요청 마감), min_attempt = 다시 보내려면 남아 있어야 하는 시간,
    queue_timeout = 줄에서 차례를 기다리는 최대(기본은 시도에 쓸 수 있는 시간만큼) — 넘으면 Overloaded"""
    per_call = policy.timeout if timeout is None else timeout
    max_retries = policy.retries if retries is None else retries
    breaker = registry().breaker(name) if policy.breaker else None
    limiter = registry().limiter(policy.limit) if policy.limit else None
    done = 0  # 다시 한 횟수
    last_result: Any = None
    last_error: BaseException | None = None

    def give_up() -> Any:
        if last_error is not None:
            raise last_error
        return last_result

    while True:
        try:
            seconds = _attempt_timeout(name, per_call, remaining)
            permit = breaker.allow() if breaker is not None else None
            if breaker is not None and permit is None:
                raise CircuitOpen(name)
            try:
                if limiter is not None:
                    await limiter.acquire(seconds if queue_timeout is None else min(seconds, queue_timeout))
                try:
                    if limiter is not None:
                        seconds = _attempt_timeout(name, per_call, remaining)  # 줄에서 기다린 만큼 줄어듦
                    full = seconds >= per_call * config.BREAKER_FULL_TIMEOUT_RATIO
                    fault: Fault | None = None
                    try:
                        if policy.wall_clock:
                            result = await _within(attempt(seconds), seconds)
                        else:
                            result = await attempt(seconds)
                    except Exception as exc:  # noqa: BLE001 — 어떤 실패든 종류를 가린 뒤 그대로 올림
                        fault = on_error(exc)
                        last_error, last_result = exc, None
                    else:
                        fault = classify(result)
                        last_error, last_result = None, result
                    _settle(breaker, permit, fault, full)
                    permit = None
                finally:
                    if limiter is not None:
                        limiter.release()
            finally:
                if breaker is not None and permit is not None:
                    breaker.cancel(permit)  # 보내지 못함 · 취소됨
        except (CircuitOpen, BudgetExceeded, Overloaded):
            if done == 0:
                raise
            return give_up()  # 다시 하려다 막힘 → 앞 시도의 결과를 그대로

        if fault is None or not fault.retryable or done >= max_retries:
            return give_up()
        if fault.retry_after is not None and fault.retry_after > config.RETRY_AFTER_MAX_SECONDS:
            return give_up()
        wait = backoff_seconds(done + 1, _random())
        if fault.retry_after is not None:
            wait = max(wait, fault.retry_after)
        left = remaining()
        needed = config.MIN_ATTEMPT_SECONDS if min_attempt is None else min_attempt
        if left is not None and left < wait + needed:
            return give_up()
        done += 1
        registry().count("retries", name)
        await (sleep or _sleep)(wait)


def call_sync[T](
    policy: Policy,
    name: str,
    attempt: Callable[[], T],
    *,
    classify: Callable[[Any], Fault | None] = response_fault,
    sleep: Callable[[float], None] = time.sleep,
) -> T:
    """동기 길(scheduler의 DB 읽기)의 재시도만 — 시간 제한은 부르는 클라이언트가, 차단기 · 동시 수는 안 씀"""
    done = 0
    while True:
        error: Exception | None = None
        try:
            result = attempt()
            fault = classify(result)
        except Exception as exc:  # noqa: BLE001
            error, fault = exc, exception_fault(exc)
        if fault is None or not fault.retryable or done >= policy.retries:
            if error is not None:
                raise error
            return result
        done += 1
        registry().count("retries", name)
        sleep(backoff_seconds(done, _random()))


def note_fallback(name: str) -> None:
    """대체 길로 갔음을 셈 (예: 길찾기 → 직접 입력 · 근사값)"""
    registry().count("fallbacks", name)


async def with_fallback[T](
    name: str,
    primary: Callable[[], Awaitable[T]],
    fallback: Callable[[BaseException], Awaitable[T]],
    *,
    catch: tuple[type[BaseException], ...] = (Exception,),
) -> T:
    """대체 훅 — primary가 catch에 든 예외를 던지면 fallback의 값을 씀 (횟수는 `/ops/summary`에)"""
    try:
        return await primary()
    except catch as exc:
        note_fallback(name)
        return await fallback(exc)
