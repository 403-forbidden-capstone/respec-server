"""프로세스의 안전장치 상태 — 차단기 · 동시 수 묶음 · 세는 값. `/ops/summary`가 합계만 읽어 감

이름은 코드에 있는 것만 들어오고(호출 종류), 그래도 넘치면 "(기타)"로 몰아 메모리가 늘지 않음.
"""

import threading

from . import config
from .breaker import Breaker
from .limiter import Limiter

NAME_LIMIT = 40
OTHER = "(기타)"


class Registry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._breakers: dict[str, Breaker] = {}
        self._limiters: dict[str, Limiter] = {}
        self._counts: dict[str, dict[str, int]] = {"retries": {}, "fallbacks": {}, "budget_exceeded": {}}

    def breaker(self, name: str) -> Breaker:
        with self._lock:
            if name not in self._breakers and len(self._breakers) >= NAME_LIMIT:
                name = OTHER
            found = self._breakers.get(name)
            if found is None:
                found = self._breakers[name] = Breaker(name)
            return found

    def limiter(self, group: str) -> Limiter:
        with self._lock:
            found = self._limiters.get(group)
            if found is None:
                found = self._limiters[group] = Limiter(group, config.LIMITS[group], config.QUEUE_SIZE)
            return found

    def count(self, what: str, name: str) -> None:
        with self._lock:
            table = self._counts[what]
            if name not in table and len(table) >= NAME_LIMIT:
                name = OTHER
            table[name] = table.get(name, 0) + 1

    def snapshot(self) -> dict:
        """합계만 — 사용자 · 요청 내용은 없음. 프로세스가 시작한 뒤의 수"""
        with self._lock:
            breakers = list(self._breakers.values())
            limiters = list(self._limiters.values())
            counts = {what: dict(table) for what, table in self._counts.items()}
        return {
            "breakers": sorted((b.snapshot() for b in breakers), key=lambda b: b["name"]),
            "limits": sorted((q.snapshot() for q in limiters), key=lambda q: q["name"]),
            **counts,
        }


_registry = Registry()


def registry() -> Registry:
    return _registry


def reset() -> None:
    """시험이 상태를 비움"""
    global _registry
    _registry = Registry()
