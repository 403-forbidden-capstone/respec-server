"""비용 — Gemini 단가 · 하루 비용 상한 · 사용자 하루 횟수 (상한 값은 core/safety/config.py)

단가는 100만 토큰당 달러, 표준 유료 등급. 출처: ai.google.dev/gemini-api/docs/pricing (2026-11-29 확인).
생각(thinking) 토큰은 출력에 포함. 캐시 보관료(시간당)는 서버가 명시 캐시를 안 써서 안 셈.
본 레포 Edge는 Gemini 단가표가 없어 ai_calls.cost_usd가 NULL — 서버를 지난 호출은 값이 남음.

장부(DailyLedger)는 한국 날짜로 하루: 쓴 돈 + 보내는 중인 몫(예약)이 상한을 넘으면 안 보냄.
  · 예약 = 입력 어림(글자 2개 = 1토큰) + 출력 상한 전부. 답이 오면 실제 값으로 바꾸고, 못 받은 요청(시간 초과 · 취소)은 입력 어림만 셈
  · 처음 쓸 때 ai_calls의 오늘 비용 합을 한 번 읽어 배포 · 재시작 뒤에도 이어 셈(못 읽으면 메모리 값, 1분 뒤 다시)
  · 사용자 하루 횟수는 메모리에만(재시작하면 0부터) — ai_calls의 사용자 칸은 읽지 않음
  · api 프로세스 하나의 장부. scheduler에서 LLM을 부르게 되면 따로 셈
"""

import asyncio
import logging
import math
import re
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone

from ..core.safety import config
from .llm_types import LlmRequest, Usage

log = logging.getLogger("respec.ai")

KST = timezone(timedelta(hours=9))
LOAD_RETRY_SECONDS = 60.0


@dataclass(frozen=True)
class Price:
    input: float
    output: float
    cache_read: float


# (적용 시작일, 단가) — 날짜가 지난 것 중 마지막
PRICES: dict[str, tuple[tuple[date, Price], ...]] = {
    "gemini-3.5-flash-lite": ((date.min, Price(0.30, 2.50, 0.03)),),
    "gemini-3.8-flash": (
        (date.min, Price(0.75, 3.75, 0.075)),  # 2026-12-31까지 도입 가격
        (date(2027, 1, 1), Price(1.50, 7.50, 0.15)),
    ),
}
IMAGE_TOKENS_GUESS = 1200
# 글이 아닌 답(TTS 음성)의 출력 토큰 어림 — 음성 단가표가 없어 가장 비싼 글 단가로 셈 (장부의 상한 확인용, ai_calls에는 안 적음)
DIRECT_OUTPUT_TOKENS_GUESS = 2000


def price_of(model: str, today: date) -> Price | None:
    """모델 이름(끝에 -001 같은 숫자 꼬리는 같은 모델)의 오늘 단가. 모르면 None"""
    name = model if model in PRICES else re.sub(r"(-\d+)+$", "", model)
    steps = PRICES.get(name)
    if steps is None:
        return None
    return next(price for start, price in reversed(steps) if start <= today)


def _worst(today: date) -> Price:
    prices = [price_of(m, today) for m in PRICES]
    return Price(
        max(p.input for p in prices),
        max(p.output for p in prices),
        max(p.cache_read for p in prices),
    )


def cost_usd(model: str, usage: Usage | None, today: date) -> float | None:
    price = price_of(model, today)
    if price is None or usage is None:
        return None
    return _cost(price, usage)


def _cost(price: Price, usage: Usage) -> float:
    total = (
        max(0, usage.input_tokens or 0) * price.input
        + max(0, usage.cache_read_tokens or 0) * price.cache_read
        + max(0, usage.output_tokens or 0) * price.output
    )
    return round(total / 1e6, 9)


def worst_cost_usd(usage: Usage, today: date) -> float:
    """단가표에 없는 모델의 사용량 — 가장 비싼 단가로"""
    return _cost(_worst(today), usage)


def estimate_usd(request: LlmRequest, today: date) -> tuple[float, float]:
    """(보내기 전 예약 = 입력 + 출력 상한, 답을 못 받았을 때 셀 값 = 입력만). 모르는 모델은 가장 비싼 단가로"""
    price = price_of(request.model, today) or _worst(today)
    tokens = math.ceil((len(request.system) + len(request.user)) / 2) + IMAGE_TOKENS_GUESS * len(
        request.images
    )
    sent = tokens * price.input / 1e6
    return round(sent + request.max_tokens * price.output / 1e6, 9), round(sent, 9)


def estimate_direct_usd(input_chars: int, today: date) -> tuple[float, float]:
    """llm.ts를 안 거치는 직접 호출(TTS)의 (예약 = 입력 + 출력 어림, 답을 못 받았을 때 = 입력만) — 가장 비싼 단가로"""
    price = _worst(today)
    sent = math.ceil(input_chars / 2) * price.input / 1e6
    return round(sent + DIRECT_OUTPUT_TOKENS_GUESS * price.output / 1e6, 9), round(sent, 9)


def kst_day(now: datetime) -> date:
    return now.astimezone(KST).date()


def day_start(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=KST).astimezone(UTC)


class DailyLedger:
    def __init__(
        self,
        *,
        load_spent: Callable[[datetime], Awaitable[float]] | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._load = load_spent
        self._now = now
        self._clock = clock
        self._day: date | None = None
        self._calls: OrderedDict[str, int] = OrderedDict()
        self.spent = 0.0
        self.reserved = 0.0
        self.loaded = False
        self.blocked_cost = 0
        self.blocked_user = 0
        self._next_load = 0.0
        self._loading = asyncio.Lock()  # 첫 읽기를 동시에 온 요청이 함께 기다림

    def today(self) -> date:
        return kst_day(self._now())

    def _roll(self) -> None:
        day = self.today()
        if day != self._day:
            self._day = day
            self._calls.clear()
            self.spent = self.reserved = 0.0
            self.loaded = False
            self._next_load = 0.0

    async def _ensure_loaded(self) -> None:
        if self.loaded or self._load is None:
            return
        async with self._loading:  # 읽는 동안 온 요청은 기다렸다가 그 값으로 상한을 봄
            if self.loaded or self._clock() < self._next_load:
                return  # 방금 못 읽었으면 1분 동안은 메모리 값으로
            await self._load_today()

    async def _load_today(self) -> None:
        self._next_load = self._clock() + LOAD_RETRY_SECONDS
        day = self._day
        try:
            already = await self._load(day_start(day))
        except Exception as exc:  # noqa: BLE001 — 못 읽어도 호출은 계속 (메모리 값)
            log.warning("오늘 AI 비용 읽기 실패: %s", type(exc).__name__)
            return
        if day == self._day:
            self.spent = max(self.spent, already)  # 읽은 합에는 이 프로세스가 이미 적은 줄도 들어 있음
            self.loaded = True

    async def start(self, user_id: str, estimate: float) -> str | None:
        """논리 호출 하나를 시작 — 되면 None(횟수 +1, estimate 예약), 막으면 "user_day" · "cost_day" """
        self._roll()
        await self._ensure_loaded()
        if self._calls.get(user_id, 0) >= config.LLM_USER_DAILY_CALLS:
            self.blocked_user += 1
            return "user_day"
        if not self.reserve(estimate):
            return "cost_day"
        self._calls[user_id] = self._calls.pop(user_id, 0) + 1
        while len(self._calls) > config.LLM_MAX_USERS:
            self._calls.popitem(last=False)
        return None

    def reserve(self, estimate: float) -> bool:
        """요청 하나 더(헤징 · 대체) 보낼 돈이 남았는가 — 되면 예약"""
        self._roll()
        if self.spent + self.reserved + estimate > config.LLM_DAILY_COST_USD:
            self.blocked_cost += 1
            return False
        self.reserved += estimate
        return True

    def settle(self, estimate: float, actual: float) -> None:
        self._roll()
        self.reserved = max(0.0, self.reserved - estimate)
        self.spent += actual

    def snapshot(self) -> dict:
        """합계만 — 사용자 id는 안 담음"""
        self._roll()
        return {
            "day": self._day.isoformat(),
            "cap_usd": config.LLM_DAILY_COST_USD,
            "spent_usd": round(self.spent, 6),
            "reserved_usd": round(self.reserved, 6),
            "includes_db": self.loaded,
            "user_daily_calls": config.LLM_USER_DAILY_CALLS,
            "users": len(self._calls),
            "blocked_cost": self.blocked_cost,
            "blocked_user": self.blocked_user,
        }
