"""timetable-extract — 본 레포 Edge `timetable-extract/index.ts`의 서버판 (`POST /fn/timetable-extract`) — 시간표 사진 → 수업 줄 (D66-1 A)

요청 { media_type: 'image/jpeg' | 'image/png' | 'image/webp', image_base64 } (원본 4MB 이하, data: 머리말 없이)
응답 { rows: [{ title, weekdays[], start, end, place }], confidence: HIGH | MEDIUM | LOW, left_today }
사진은 저장하지 않음 — ai_calls에는 호출 한 줄(지점 'TT')만, io는 null. 하루 10번 + 전체 AI 호출 상한
오류: AUTH_REQUIRED · VALIDATION_FAILED · RATE_LIMITED · NOT_CONFIGURED(키 없음) · LLM_UNAVAILABLE(details: { code, requestId })
본문 상한은 MAX_REQUEST_CHARS(약 533만 자) — 앞단 nginx의 본문 상한도 그만큼이어야 함.
순서: 토큰 확인(401) → 본문 → 처리. 요청 마감은 core/safety/config.py(모델 마감 28초, 앱 대기 35초).
"""

from typing import Any

from fastapi import APIRouter, Request

from ..ai.anthropic import anthropic_model, claude_from_settings
from ..core.read import read_json
from ..shared.auth import CurrentUserDb
from ..shared.supabase import create_service_client
from ..shared.timetable.extract import MAX_REQUEST_CHARS, handle_timetable_extract

router = APIRouter()


@router.post("/fn/timetable-extract")
async def timetable_extract(request: Request, user: CurrentUserDb) -> dict[str, Any]:
    body = read_json(await request.body(), MAX_REQUEST_CHARS)
    state = request.app.state
    return await handle_timetable_extract(
        {
            "userId": user.user_id,
            "userDb": user.db,
            "service": create_service_client(),
            "llm": claude_from_settings(state.settings, state.http, state.llm.ledger),
            "model": anthropic_model(state.settings),
        },
        body,
    )
