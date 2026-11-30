"""weekly-summary — 본 레포 Edge `weekly-summary/index.ts`의 서버판 (`POST /fn/weekly-summary`) — R02 주간 AI 요약

요청 { week_start: 'YYYY-MM-DD' (월요일) } · 응답 { week_start, week_end, dates, summary | null, generated_at, stale }
오류: AUTH_REQUIRED · VALIDATION_FAILED · RATE_LIMITED(하루 10번) · NOT_CONFIGURED(키 없음) · LLM_UNAVAILABLE — 저장된 요약이 있으면 오류 대신 stale
처리 규칙은 shared/weekly_summary.py. 순서: 토큰 확인(401) → 본문 → 요약.
"""

from typing import Any

from fastapi import APIRouter, Request

from ..core.read import read_json
from ..shared.auth import CurrentUserDb
from ..shared.env import get_env
from ..shared.supabase import create_service_client
from ..shared.weekly_summary import handle_weekly_summary
from ..talk.quota import QuotaGate, function_log, quota_from_env

router = APIRouter()


@router.post("/fn/weekly-summary")
async def weekly_summary(request: Request, user: CurrentUserDb) -> dict[str, Any]:
    body = read_json(await request.body())
    llm = request.app.state.llm
    return await handle_weekly_summary(
        {
            "userId": user.user_id,
            "userDb": user.db,
            "service": create_service_client(),
            "llm": llm,
            "model": llm.models.primary,  # geminiModel()
            "gate": QuotaGate(quota_from_env(get_env), function_log("weekly-summary")),
        },
        body,
    )
