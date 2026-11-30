"""본 레포 supabase/functions/_shared/ai/tts-quota.ts의 서버판 — 알람 3 · 4단계 음성(Gemini TTS) 호출 한도 (ai_calls.point = 'AV')

프로젝트 전체 최근 24시간 10회 · 최근 1분 2회 · 사용자별 최근 24시간 10회. DB 함수 reserve_alarm_tts가 한도 확인 + 예약 줄 넣기를
한 트랜잭션에서 함(Edge와 같은 함수 · 같은 한도라 두 곳이 같이 셈) → 예약에 성공했을 때만 Gemini를 부름. 예약 줄은 실패해도 남아 한도에 셈.
"""

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from ..shared.js import js_round
from ..shared.supabase import Db

log = logging.getLogger("respec.ai")

TTS_POINT = "AV"
TTS_LIMITS = {"projectPerDay": 10, "projectPerMinute": 2, "userPerDay": 10}

# TtsQuota = {"reserve": (model) -> 예약 줄 id 또는 None, "finish": (call_id, {ok, errorCode, latencyMs}) -> None}
TtsQuota = dict[str, Callable[..., Awaitable[Any]]]


def db_tts_quota(service: Db, user_id: str) -> TtsQuota:
    """서비스 키 클라이언트로 (사용자 RLS로는 프로젝트 전체를 못 셈). user_id는 로그인 토큰 · 기기 키에서 온 값만"""

    async def reserve(model: str) -> str | None:
        result = await service.rpc(
            "reserve_alarm_tts",
            {
                "p_user_id": user_id,
                "p_model": model,
                "p_day_limit": TTS_LIMITS["projectPerDay"],
                "p_minute_limit": TTS_LIMITS["projectPerMinute"],
                "p_user_day_limit": TTS_LIMITS["userPerDay"],
            },
        )
        if result.error:
            log.error("[alarm-briefing] 호출 예약 실패 — Gemini 없이 %s", result.error.get("code") or "-")
            return None
        return result.data if isinstance(result.data, str) else None

    async def finish(call_id: str, r: dict[str, Any]) -> None:
        """예약한 줄을 결과로 고침. 실패해도 던지지 않음 (예약 줄이 남아 한도에는 그대로 셈)"""
        result = await (
            service.from_("ai_calls")
            .update(
                {
                    "ok": r["ok"],
                    "error_code": r["errorCode"],
                    "latency_ms": max(0, js_round(r["latencyMs"])),
                    "attempts": 1,
                }
            )
            .eq("call_id", call_id)
            .eq("point", TTS_POINT)
        )
        if result.error:
            log.error("[alarm-briefing] 호출 기록 실패 %s", result.error.get("code") or "-")

    return {"reserve": reserve, "finish": finish}
