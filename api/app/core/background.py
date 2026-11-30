"""응답 뒤에도 이어 도는 작업 — Edge `EdgeRuntime.waitUntil`의 서버판 (voice-commit 서비스 키 길의 자동 정리)

작업은 빈 context에서 만듦 — 부른 요청의 시간 예산(core/safety/budget)이 뒤 작업에 따라오지 않게.
종료할 때는 잠깐(compose의 stop_grace_period 30초 안) 끝나기를 기다린 뒤 닫음.
"""

import asyncio
import contextvars
from collections.abc import Coroutine
from typing import Any

SHUTDOWN_WAIT_SECONDS = 25.0


class Background:
    def __init__(self) -> None:
        self._tasks: set[asyncio.Task] = set()  # 끝날 때까지 참조를 들고 있어야 안 사라짐

    def run(self, coro: Coroutine[Any, Any, Any]) -> None:
        task = asyncio.get_running_loop().create_task(coro, context=contextvars.Context())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @property
    def running(self) -> int:
        return len(self._tasks)

    async def wait(self, timeout: float = SHUTDOWN_WAIT_SECONDS) -> None:
        """도는 작업이 끝나기를 timeout까지 기다림 (남으면 그대로 둠)"""
        if self._tasks:
            await asyncio.wait(set(self._tasks), timeout=timeout)
