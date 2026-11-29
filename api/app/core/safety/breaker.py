"""차단기 — 최근 1분의 실패율이 넘으면 잠시 안 부르고, 그 뒤 한 건만 시험해 봄

닫힘(평소) → 창 안 결과가 `min_calls`건 이상이고 실패 비율이 `ratio` 이상이면 열림
열림 `open_seconds`초 → 바로 거절(부르는 쪽이 대체) → 시간이 지나면 반열림
반열림: 시험 한 건만 통과. 성공이면 닫힘(창 비움), 실패면 다시 열림. 시험이 취소되면 다음 호출이 다시 시험
창은 개수 상한이 있는 deque라 메모리가 늘지 않음. 다른 스레드(scheduler의 운영 스레드)가 상태를 읽어서 잠금을 둠.
"""

import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

from . import config

CLOSED = "closed"
OPEN = "open"
HALF_OPEN = "half_open"


@dataclass(frozen=True)
class Permit:
    probe: bool  # 반열림의 시험 한 건
    generation: int  # 열림 · 닫힘이 바뀔 때마다 늘어남 — 옛 판에서 시작한 호출의 결과는 버림


class Breaker:
    def __init__(
        self,
        name: str,
        *,
        window: float | None = None,
        ratio: float | None = None,
        min_calls: int | None = None,
        open_seconds: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.name = name
        self._window = config.BREAKER_WINDOW_SECONDS if window is None else window
        self._ratio = config.BREAKER_FAILURE_RATIO if ratio is None else ratio
        self._min_calls = config.BREAKER_MIN_CALLS if min_calls is None else min_calls
        self._open_seconds = config.BREAKER_OPEN_SECONDS if open_seconds is None else open_seconds
        self._clock = clock
        self._results: deque[tuple[float, bool]] = deque(maxlen=config.BREAKER_MAX_SAMPLES)
        self._lock = threading.Lock()
        self._state = CLOSED
        self._open_until = 0.0
        self._probing = False
        self._generation = 0
        self.opened = 0  # 열린 횟수
        self.rejected = 0  # 열려 있어 안 부른 횟수

    def _prune(self, now: float) -> None:
        while self._results and now - self._results[0][0] > self._window:
            self._results.popleft()

    def _state_at(self, now: float) -> str:
        if self._state == OPEN and now >= self._open_until:
            self._state = HALF_OPEN
            self._probing = False
        return self._state

    def allow(self) -> Permit | None:
        """보내도 되면 허가증, 아니면 None. 받은 허가증은 record · cancel 중 하나로 꼭 돌려줄 것"""
        with self._lock:
            state = self._state_at(self._clock())
            if state == CLOSED:
                return Permit(False, self._generation)
            if state == HALF_OPEN and not self._probing:
                self._probing = True
                return Permit(True, self._generation)
            self.rejected += 1
            return None

    def record(self, permit: Permit, ok: bool) -> None:
        with self._lock:
            now = self._clock()
            if permit.generation != self._generation:
                return  # 그 사이 열리거나 닫힘 — 지난 판의 결과
            if permit.probe:
                self._probing = False
                if ok:
                    self._close()
                else:
                    self._open(now)
                return
            if self._state != CLOSED:
                return
            self._results.append((now, ok))
            self._prune(now)
            total = len(self._results)
            failed = sum(1 for _, good in self._results if not good)
            if total >= self._min_calls and failed / total >= self._ratio:
                self._open(now)

    def cancel(self, permit: Permit) -> None:
        """결과를 판단할 수 없음(부른 쪽이 취소 · 우리 마감 때문에 잘림) — 시험 자리만 돌려놓음"""
        with self._lock:
            if permit.probe and permit.generation == self._generation:
                self._probing = False

    def _open(self, now: float) -> None:
        self._state = OPEN
        self._open_until = now + self._open_seconds
        self._results.clear()
        self._generation += 1
        self.opened += 1

    def _close(self) -> None:
        self._state = CLOSED
        self._results.clear()
        self._generation += 1

    def is_open(self) -> bool:
        """지금 바로 거절하는 상태인가 (시험 자리는 차지하지 않음)"""
        with self._lock:
            state = self._state_at(self._clock())
            return state == OPEN or (state == HALF_OPEN and self._probing)

    def snapshot(self) -> dict:
        with self._lock:
            now = self._clock()
            state = self._state_at(now)
            self._prune(now)
            return {
                "name": self.name,
                "state": state,
                "calls": len(self._results),  # 지금 창(1분) 안 결과 수 — 열려 있으면 0
                "fail": sum(1 for _, good in self._results if not good),
                "opened": self.opened,
                "rejected": self.rejected,
            }
