"""요청마다 전체 마감을 정하는 순수 ASGI 미들웨어 — 값은 config.REQUEST_BUDGETS. /fn/* 밖(상태 확인 · 운영)은 마감 없음"""

from starlette.types import ASGIApp, Receive, Scope, Send

from . import config
from .budget import no_outer_budget, request_budget

PREFIX = "/fn/"


def budget_seconds(path: str) -> float | None:
    if path in config.REQUEST_BUDGETS:
        return config.REQUEST_BUDGETS[path]
    return config.TURN_SECONDS if path.startswith(PREFIX) else None


class BudgetMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        with no_outer_budget(), request_budget(budget_seconds(scope["path"])):
            await self.app(scope, receive, send)
