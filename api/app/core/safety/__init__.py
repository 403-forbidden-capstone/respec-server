"""공통 안전장치 (완결점 R1 · L2) — 바깥 호출(카카오 · 푸시 · 예측 · DB · LLM)이 같은 모듈을 지남

  config.py    값 한 곳 (시간 제한 · 재시도 · 차단기 · 동시 수 · 요청 마감)
  budget.py    시간 예산 — 요청 전체 마감, 아래로 남은 시간만 (쓰기를 시작하면 적용 안 함)
  breaker.py   차단기 (1분 창 · 반열림 한 건 시험)
  limiter.py   동시 수 + 줄 길이 상한 (넘치면 바로 잘라냄)
  guard.py     위를 묶은 call() · 대체 훅 with_fallback() / note_fallback()
  registry.py  상태 · 세는 값 → /ops/summary의 safety

부르는 법: `response = await safety.call(safety.config.KAKAO, "kakao_walk",
              lambda seconds: client.get(..., timeout=safety.http_timeout(seconds)))`
"""

from . import config
from .budget import mark_write, request_budget, timeout_for
from .config import Policy
from .errors import BudgetExceeded, CircuitOpen, Overloaded, SafetyError
from .faults import Fault, Kind
from .guard import call, call_sync, http_timeout, note_fallback, with_fallback
from .registry import registry, reset

__all__ = [
    "BudgetExceeded",
    "CircuitOpen",
    "Fault",
    "Kind",
    "Overloaded",
    "Policy",
    "SafetyError",
    "call",
    "call_sync",
    "config",
    "http_timeout",
    "mark_write",
    "note_fallback",
    "registry",
    "request_budget",
    "reset",
    "timeout_for",
    "with_fallback",
]
