"""시간 예산 — 요청 전체 마감을 정하고 아래 호출에는 남은 시간만 넘김

`contextvars`에 담아 함수 인자로 안 넘겨도 같은 요청 안(gather로 나뉜 작업 포함)이면 같은 마감을 봄.
**쓰기를 한 번이라도 시작하면 마감을 더 적용하지 않음** — 여러 번 나눠 쓰는 저장 · 수정이 시간 때문에 중간에 끊기면
반쯤 바뀐 채 남으므로, 그 뒤 호출은 호출별 시간 제한만 지킴.
"""

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar


class Budget:
    __slots__ = ("_clock", "deadline", "wrote")

    def __init__(self, seconds: float, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self.deadline = clock() + seconds
        self.wrote = False

    def remaining(self) -> float:
        return max(0.0, self.deadline - self._clock())


_current: ContextVar[Budget | None] = ContextVar("respec_budget", default=None)


@contextmanager
def request_budget(
    seconds: float | None, clock: Callable[[], float] = time.monotonic
) -> Iterator[Budget | None]:
    """이 블록 안의 바깥 호출은 남은 시간 안에서만 기다림. None이면 마감 없음.
    이미 마감이 있으면 더 이른 쪽을 씀 (안에서 늘릴 수 없음)"""
    outer = _current.get()
    if seconds is None:
        yield outer
        return
    inner = Budget(seconds, clock)
    if outer is not None:
        inner.deadline = min(inner.deadline, outer.deadline)
        inner.wrote = outer.wrote
    token = _current.set(inner)
    try:
        yield inner
    finally:
        if outer is not None and inner.wrote:
            outer.wrote = True
        _current.reset(token)


@contextmanager
def no_outer_budget() -> Iterator[None]:
    """새 요청의 시작 — 앞 요청의 마감을 물려받지 않음 (같은 연결의 다음 요청 작업이 앞 요청의 context에서 만들어질 수 있음)"""
    token = _current.set(None)
    try:
        yield
    finally:
        _current.reset(token)


def remaining(*, strict: bool = False) -> float | None:
    """지금 요청의 남은 시간(초). 마감이 없거나 쓰기를 시작했으면 None.
    strict=True는 쓰기와 상관없이 — 바깥을 기다리기만 하는 호출(LLM)이 씀: 중간에 끊어도 DB가 반쯤 바뀌지 않음"""
    budget = _current.get()
    if budget is None or (budget.wrote and not strict):
        return None
    return budget.remaining()


def mark_write() -> None:
    """쓰기를 시작함 — 이 요청의 뒤 호출에는 마감을 적용하지 않음"""
    budget = _current.get()
    if budget is not None:
        budget.wrote = True


def timeout_for(per_call: float) -> float:
    """호출 하나에 쓸 시간 = 호출별 제한과 남은 시간 중 짧은 것"""
    left = remaining()
    return per_call if left is None else min(per_call, left)
