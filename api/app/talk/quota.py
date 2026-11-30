"""본 레포 supabase/functions/_shared/ai/quota.ts의 서버판 — Gemini 프로젝트 한도(RPM · TPM · RPD)를 넘기 전에 서버가 먼저 막음

사용량은 이 프로세스의 메모리(QuotaLog)에서 셈 — DB를 쓰지 않음. 설정(0 = 끔): AI_LIMIT_RPM · AI_LIMIT_TPM · AI_LIMIT_RPD · AI_LIMIT_CONCURRENCY.
TPM은 입력 토큰 기준이고 보낸 뒤에야 알 수 있어서 한 번에 CALL_TOKENS_GUESS로 어림해 미리 셈.
판정 · 기록은 await 없이 한 번에 일어나 같은 프로세스의 동시 요청도 한도를 못 넘음. Edge 인스턴스와는 따로 셈.
기록은 Edge처럼 **함수마다 따로**(function_log) — Edge는 함수 인스턴스가 따로라, 설정(env 이름 · 기본값)은 같아도
한 함수의 호출이 다른 함수의 한도를 안 깎음. api · scheduler 프로세스끼리도 따로.
"""

import math
import time
from collections.abc import Callable
from typing import Any

from ..shared.js import js_number

DEFAULT_QUOTA: dict[str, int] = {"rpm": 8, "tpm": 200_000, "rpd": 300, "concurrency": 4}

# 한 번 호출의 입력 토큰 어림값 — 실측 T1 · T2F 입력(약 2,300~4,800)보다 넉넉히
CALL_TOKENS_GUESS = 6000


def quota_from_env(get: Callable[[str], str | None]) -> dict[str, int]:
    def num(name: str, fallback: int) -> int:
        raw = get(name)
        v = math.nan if raw is None else js_number(raw)
        return math.floor(v) if raw is not None and math.isfinite(v) and v >= 0 else fallback

    return {
        "rpm": num("AI_LIMIT_RPM", DEFAULT_QUOTA["rpm"]),
        "tpm": num("AI_LIMIT_TPM", DEFAULT_QUOTA["tpm"]),
        "rpd": num("AI_LIMIT_RPD", DEFAULT_QUOTA["rpd"]),
        "concurrency": num("AI_LIMIT_CONCURRENCY", DEFAULT_QUOTA["concurrency"]),
    }


def check_quota(
    limits: dict[str, Any], usage: dict[str, Any], in_flight: int, need: int = 1
) -> dict[str, Any]:
    """need개 요청을 더 보내도 되는지 — 하루 한도가 먼저(그날은 끝), 그다음 1분 한도 · 동시 요청"""
    if limits["rpd"] > 0 and usage["dayRequests"] + need > limits["rpd"]:
        return {"ok": False, "scope": "RPD", "retryAfterS": 3600}
    if limits["rpm"] > 0 and usage["minuteRequests"] + need > limits["rpm"]:
        return {"ok": False, "scope": "RPM", "retryAfterS": 60}
    if limits["tpm"] > 0 and usage["minuteTokens"] + need * usage["callTokens"] > limits["tpm"]:
        return {"ok": False, "scope": "TPM", "retryAfterS": 60}
    if limits["concurrency"] > 0 and in_flight + 1 > limits["concurrency"]:
        return {"ok": False, "scope": "CONCURRENCY", "retryAfterS": 5}
    return {"ok": True}


class QuotaLog:
    """이 서버 프로세스에서 보낸 요청 기록 — 1분 · 24시간 창으로 셈"""

    def __init__(self) -> None:
        self.entries: list[dict[str, float]] = []
        self.in_flight = 0
        self.call_tokens = CALL_TOKENS_GUESS
        self.now: Callable[[], float] = lambda: time.time_ns() // 1_000_000

    def usage(self) -> dict[str, float]:
        t = self.now()
        self.entries = [e for e in self.entries if e["at"] > t - 24 * 3_600_000]
        minute = [e for e in self.entries if e["at"] > t - 60_000]
        return {
            "minuteRequests": len(minute),
            "minuteTokens": sum(e["tokens"] for e in minute),
            "dayRequests": len(self.entries),
            "callTokens": self.call_tokens,
        }


_function_logs: dict[str, QuotaLog] = {}  # Edge 함수 이름 → 보낸 기록


def function_log(function: str) -> QuotaLog:
    """이 Edge 함수의 보낸 기록 — voice-commit은 앱 길 · 서비스 키 길 · 서버 작업이 같은 이름"""
    return _function_logs.setdefault(function, QuotaLog())


class QuotaGate:
    """요청 하나(Run)의 관문 — 보내기 직전 acquire(자리 잡기), 끝나면 release. log는 보통 function_log(함수 이름)"""

    def __init__(self, limits: dict[str, Any], log: QuotaLog) -> None:
        self._limits = limits
        self._log = log
        self._held = 0

    async def check(self, need: int) -> dict[str, Any]:
        """미리 보기 — need개를 보낼 여유가 있는지 (자리를 잡지는 않음)"""
        return check_quota(self._limits, self._log.usage(), self._log.in_flight, need)

    async def acquire(self) -> dict[str, Any]:
        """요청 하나를 보내기 직전 — 통과하면 기록하고 자리를 잡음. 보낸 뒤 꼭 release"""
        v = check_quota(self._limits, self._log.usage(), self._log.in_flight, 1)
        if v["ok"]:
            self._log.entries.append({"at": self._log.now(), "tokens": self._log.call_tokens})
            self._log.in_flight += 1
            self._held += 1
        return v

    def release(self) -> None:
        if self._held > 0:
            self._held -= 1
            self._log.in_flight -= 1
