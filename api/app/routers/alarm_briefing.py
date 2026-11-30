"""alarm-briefing — 본 레포 Edge `alarm-briefing/index.ts`의 서버판 (`POST /fn/alarm-briefing`)

기상 알람 하나의 음성 브리핑을 미리 만들어 폰에 줌 (앱 lib/alarmSync/briefing.ts가 폰 예약을 맞춘 뒤 부름). 기상만 — 출발은 NOT_FOUND.
요청 { alarm_id, have?: string[] } (have = 폰에 이미 있는 Gemini 음성 열쇠) · 응답 BriefingOut(shared/briefing_run.py) + refresh_at(shared/briefing_handler.py)
로그인한 본인 알람만 (사용자 DB = RLS + user_id). 한도 셈 · 호출 기록만 서비스 키. 음성은 서버에 저장하지 않음.
순서: 토큰 확인(401) → 본문(JSON이 아니면 {}) → 브리핑.
"""

from typing import Any

from fastapi import APIRouter, Request

from ..shared.auth import CurrentUserDb
from ..shared.briefing_handler import brief_alarm, read_briefing_body
from ..shared.supabase import create_service_client
from ..talk.tts import tts_from_settings

router = APIRouter()


@router.post("/fn/alarm-briefing")
async def alarm_briefing(request: Request, user: CurrentUserDb) -> dict[str, Any]:
    body = read_briefing_body(await request.body())
    state = request.app.state
    return await brief_alarm(
        {
            "userId": user.user_id,
            "db": user.db,
            "service": create_service_client(),
            "kinds": ["WAKE"],
            "function": "alarm-briefing",
            "llm": state.llm,
            "tts": tts_from_settings(state.settings, state.http, state.llm, user.user_id),
        },
        body,
    )
