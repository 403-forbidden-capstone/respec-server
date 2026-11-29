"""동시 수 제한 + 줄 길이 상한 — 넘치면 기다리지 않고 바로 잘라냄 (서버가 쌓다가 죽는 대신)

`limit`개까지 동시에, 그 밖은 최대 `queue`명이 줄을 섬. 줄이 꽉 차면 바로 Overloaded, 줄에서 시간 안에 차례가 안 와도 Overloaded.
한 프로세스의 이벤트 루프 하나에서 씀(api: 서버 루프, scheduler: async_runtime 루프).
"""

import asyncio
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from .errors import Overloaded


class Limiter:
    def __init__(self, name: str, limit: int, queue: int) -> None:
        self.name = name
        self.limit = limit
        self.queue = queue
        self.active = 0
        self.rejected = 0
        self.peak = 0  # 동시에 가장 많이 돌았던 수
        self._waiters: deque[asyncio.Future[None]] = deque()

    @property
    def waiting(self) -> int:
        return len(self._waiters)

    def has_room(self) -> bool:
        """줄을 서지 않고 바로 시작할 수 있는가"""
        return self.active < self.limit and not self._waiters

    def _take(self) -> None:
        self.active += 1
        self.peak = max(self.peak, self.active)

    async def acquire(self, timeout: float) -> None:
        if self.has_room():
            self._take()
            return
        if len(self._waiters) >= self.queue:
            self.rejected += 1
            raise Overloaded(self.name)
        turn: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._waiters.append(turn)
        try:
            await asyncio.wait_for(asyncio.shield(turn), timeout)
        except BaseException as exc:
            if turn.done() and not turn.cancelled():
                self.release()  # 차례를 받은 직후 취소 · 시간 초과 — 받은 자리를 돌려놓음
            else:
                turn.cancel()
                if turn in self._waiters:
                    self._waiters.remove(turn)
            if isinstance(exc, TimeoutError):
                self.rejected += 1
                raise Overloaded(self.name) from None
            raise

    def release(self) -> None:
        # 자리를 줄 맨 앞에 바로 넘김 (active 수는 그대로)
        while self._waiters:
            turn = self._waiters.popleft()
            if not turn.done():
                turn.set_result(None)
                return
        self.active -= 1

    @asynccontextmanager
    async def slot(self, timeout: float) -> AsyncIterator[None]:
        await self.acquire(timeout)
        try:
            yield
        finally:
            self.release()

    def snapshot(self) -> dict:
        return {
            "name": self.name,
            "limit": self.limit,
            "queue": self.queue,
            "active": self.active,
            "waiting": self.waiting,
            "peak": self.peak,
            "rejected": self.rejected,
        }
