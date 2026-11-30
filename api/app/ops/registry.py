"""한 프로세스의 지표 모음 — 주소별 응답, 바깥 호출, 예측 대체, 오늘(한국 날짜) 호출 수

키(주소 · 이름)는 코드에 있는 것만 들어오고, 그래도 넘치면 "(기타)"로 몰아 메모리가 늘지 않게 함.
scheduler는 작업 스레드가 쓰는 동안 운영 스레드가 읽으므로 잠금을 둠.
"""

import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from .rings import Ring, Sample

KST = timezone(timedelta(hours=9))  # 카카오 하루 한도 · "오늘"의 기준
KEY_LIMIT = 40
OTHER = "(기타)"
EXPORT_SECONDS = 3600
EXPORT_LIMIT = 1000  # 보내는 표본 수 상한 (이름마다 최근 것)

PREDICT_USED = 1
PREDICT_FALLBACK = 0


def kst_date(at: float) -> str:
    return datetime.fromtimestamp(at, KST).strftime("%Y-%m-%d")


def is_failure(code: int) -> bool:
    """바깥 호출 실패 — 시간 초과(-1) · 연결 실패(-2) · 그 밖의 예외(0) · HTTP 4xx · 5xx"""
    return code <= 0 or code >= 400


class Registry:
    def __init__(self, *, capacity: int = 2048, clock: Callable[[], float] = time.time) -> None:
        self.capacity = capacity
        self.clock = clock
        self.started_at = clock()
        self._routes: dict[str, Ring] = {}
        self._upstreams: dict[str, Ring] = {}
        self._predict: dict[str, Ring] = {}
        self._daily: dict[str, dict[str, dict[str, int]]] = {}  # 날짜 → 이름 → {calls, fail, limited}
        self._lock = threading.Lock()

    def _ring(self, group: dict[str, Ring], key: str) -> Ring:
        if key not in group and len(group) >= KEY_LIMIT:
            key = OTHER
        ring = group.get(key)
        if ring is None:
            ring = group[key] = Ring(self.capacity)
        return ring

    def _count(self, at: float, name: str, *, fail: bool, limited: bool = False) -> None:
        day = kst_date(at)
        names = self._daily.get(day)
        if names is None:
            names = self._daily[day] = {}
            for old in sorted(self._daily)[:-2]:  # 오늘 · 어제만 남김
                del self._daily[old]
        if name not in names and len(names) >= KEY_LIMIT:
            name = OTHER
        row = names.setdefault(name, {"calls": 0, "fail": 0, "limited": 0})
        row["calls"] += 1
        row["fail"] += int(fail)
        row["limited"] += int(limited)

    def route(self, path: str, status: int, ms: float) -> None:
        with self._lock:
            self._ring(self._routes, path).add(self.clock(), ms, status)

    def upstream(self, name: str, code: int, ms: float) -> None:
        with self._lock:
            at = self.clock()
            self._ring(self._upstreams, name).add(at, ms, code)
            self._count(at, name, fail=is_failure(code), limited=code == 429)

    def predict(self, kind: str, used: bool, ms: float) -> None:
        """예측 서버를 부르려던 한 번 — used=False면 원래 계산(P80 · 직접 넣은 준비시간)으로 떨어짐.
        ms = 알람 계산이 예측을 기다린 시간 (동시 수 줄 · 시간 제한 포함, 차단기가 열려 안 부르면 0에 가까움)"""
        with self._lock:
            at = self.clock()
            self._ring(self._predict, kind).add(at, ms, PREDICT_USED if used else PREDICT_FALLBACK)
            self._count(at, f"predict:{kind}", fail=not used)

    def route_samples(self, since: float) -> dict[str, list[Sample]]:
        with self._lock:
            return {key: ring.samples(since) for key, ring in self._routes.items()}

    def export(self, limit: int | None = EXPORT_LIMIT) -> dict:
        """최근 1시간의 바깥 호출 · 예측 표본과 날짜별 수 — scheduler가 api로 보내고, api도 같은 모양으로 합침"""
        with self._lock:
            since = self.clock() - EXPORT_SECONDS
            return {
                "started_at": self.started_at,
                "limit": min(
                    limit or self.capacity, self.capacity
                ),  # 이름마다 이 수를 채웠으면 더 있었을 수 있음
                "upstreams": {k: r.samples(since, limit) for k, r in self._upstreams.items()},
                "predict": {k: r.samples(since, limit) for k, r in self._predict.items()},
                "daily": {d: {k: dict(v) for k, v in names.items()} for d, names in self._daily.items()},
            }
