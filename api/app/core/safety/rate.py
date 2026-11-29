"""사용자당 요청 제한 (완결점 2-14) — 토큰의 사용자 id마다 토큰 통(token bucket). nginx의 IP당 제한과 따로

통에는 `burst`개까지 담기고 1분에 `per_minute`개씩 다시 참(한꺼번에 몰아 쓸 수 있고, 다 쓰면 차는 속도로만).
메모리는 고정: 사용자마다 숫자 둘, 사용자 수가 `max_users`를 넘으면 가장 오래 안 쓴 것부터 버림(버려진 사용자는 가득 찬 통으로 다시 시작).
api 프로세스 하나의 메모리라 배포 · 재시작하면 0부터. 같은 틀을 AI 하루 한도(app/ai)가 따로 씀.
"""

import math
import time
from collections import OrderedDict
from collections.abc import Callable


class UserRateLimiter:
    def __init__(
        self,
        per_minute: int,
        max_users: int,
        clock: Callable[[], float] = time.monotonic,
        *,
        burst: int | None = None,  # 통 크기 (없으면 per_minute)
    ) -> None:
        self.per_minute = per_minute
        self.burst = per_minute if burst is None else burst
        self.max_users = max_users
        self.limited = 0  # 막은 요청 수
        self._rate = per_minute / 60.0
        self._clock = clock
        self._buckets: OrderedDict[str, tuple[float, float]] = (
            OrderedDict()
        )  # 사용자 → (남은 개수, 마지막 시각)

    def take(self, user_id: str) -> int | None:
        """하나 씀. 되면 None, 막으면 다시 되기까지 초(올림, 1 이상)"""
        now = self._clock()
        tokens, at = self._buckets.pop(user_id, (float(self.burst), now))
        tokens = min(float(self.burst), tokens + max(0.0, now - at) * self._rate)
        wait: int | None = None
        if tokens >= 1.0:
            tokens -= 1.0
        else:
            wait = max(1, math.ceil((1.0 - tokens) / self._rate))
            self.limited += 1
        self._buckets[user_id] = (tokens, now)  # 맨 뒤 = 가장 최근
        while len(self._buckets) > self.max_users:
            self._buckets.popitem(last=False)
        return wait

    def snapshot(self) -> dict:
        """합계만 — 사용자 id는 안 담음"""
        return {"per_minute": self.per_minute, "tracked": len(self._buckets), "limited": self.limited}
