"""고정 크기 링 버퍼 — 표본(시각 · 걸린 ms · 결과 코드)이 아무리 많아도 메모리가 늘지 않음 (한 칸 14바이트, 처음에 다 잡음)"""

import math
from array import array
from collections.abc import Iterable

Sample = tuple[float, float, int]  # (유닉스 시각, ms, 코드 — HTTP 상태, 음수 · 0은 부르는 쪽이 정함)


class Ring:
    __slots__ = ("capacity", "_code", "_ms", "_next", "_size", "_t")

    def __init__(self, capacity: int = 2048) -> None:
        self.capacity = capacity
        self._t = array("d", bytes(8 * capacity))
        self._ms = array("f", bytes(4 * capacity))
        self._code = array("h", bytes(2 * capacity))
        self._next = 0
        self._size = 0

    def __len__(self) -> int:
        return self._size

    def add(self, at: float, ms: float, code: int) -> None:
        i = self._next
        self._t[i] = at
        self._ms[i] = ms
        self._code[i] = max(-32768, min(32767, code))
        self._next = (i + 1) % self.capacity
        self._size = min(self.capacity, self._size + 1)

    def samples(self, since: float = -math.inf, limit: int | None = None) -> list[Sample]:
        """since 이후 표본, 오래된 것부터. limit이 있으면 최근 limit개만"""
        start = (self._next - self._size) % self.capacity
        out: list[Sample] = []
        for k in range(self._size):
            i = (start + k) % self.capacity
            if self._t[i] >= since:
                out.append((self._t[i], round(self._ms[i], 1), self._code[i]))
        return out if limit is None else out[-limit:]


def percentile(ordered: list[float], p: float) -> float | None:
    """정렬된 값의 p 백분위 (가장 가까운 순위 방식). 값이 없으면 None"""
    if not ordered:
        return None
    rank = max(1, math.ceil(p / 100 * len(ordered)))
    return ordered[rank - 1]


def p50_p95(values: Iterable[float]) -> dict[str, int | None]:
    ordered = sorted(values)
    p50, p95 = percentile(ordered, 50), percentile(ordered, 95)
    return {
        "p50_ms": None if p50 is None else round(p50),
        "p95_ms": None if p95 is None else round(p95),
    }
