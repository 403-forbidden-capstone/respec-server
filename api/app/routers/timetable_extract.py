"""timetable-extract — 본 레포 Edge `timetable-extract/index.ts`의 서버판 (`POST /fn/timetable-extract`) — 시간표 사진 → 수업 줄 (D66-1 A)

요청 { media_type: 'image/jpeg' | 'image/png' | 'image/webp', image_base64 } (원본 4MB 이하, data: 머리말 없이)
응답 { rows: [{ title, weekdays[], start, end, place }], confidence: HIGH | MEDIUM | LOW, left_today }
사진은 저장하지 않음 — ai_calls에는 호출 한 줄(지점 'TT')만, io는 null. 하루 10번 + 전체 AI 호출 상한
오류: AUTH_REQUIRED · VALIDATION_FAILED · RATE_LIMITED · NOT_CONFIGURED(키 없음) · LLM_UNAVAILABLE(details: { code, requestId })
본문 상한은 MAX_REQUEST_CHARS(약 533만 자) — 앞단 nginx의 본문 상한도 그만큼이어야 함.
순서: 토큰 확인(401) → 동시 처리 자리(502) → 본문 → 처리. 요청 마감은 core/safety/config.py(모델 마감 28초, 앱 대기 35초).
서버만: 처리 중인 요청은 전체 · 사용자마다 상한(core/safety/config.py TIMETABLE_*)이 있고, 넘으면 본문을 읽지 않고 바로
LLM_UNAVAILABLE(details.code RATE_LIMITED) + Retry-After — 본문이 커서 겹치면 컨테이너 메모리가 모자람.
코드를 RATE_LIMITED로 안 주는 까닭: 앱은 그것을 하루 횟수를 다 쓴 것으로 알림(mobile onboarding/photo.ts).
"""

from typing import Any

from fastapi import APIRouter, Request

from ..ai.anthropic import anthropic_model, claude_from_settings
from ..core.errors import AppError
from ..core.read import read_json
from ..core.safety import config as safety_config
from ..shared.auth import CurrentUserDb
from ..shared.supabase import create_service_client
from ..shared.timetable.extract import MAX_REQUEST_CHARS, handle_timetable_extract

router = APIRouter()

BUSY_MESSAGES = {
    "user": "앞서 보낸 사진을 아직 읽고 있어요. 끝난 뒤에 다시 해 주세요",
    "total": "지금 사진을 읽는 요청이 몰려 있어요. 잠시 후 다시 시도해 주세요",
}


async def _read_once(request: Request) -> bytes:
    """`request.body()`는 원문을 요청 객체에 남겨 모델 답이 올 때까지 안 놓음 — 흘려 읽어 파싱 뒤에는 남지 않게"""
    return b"".join([chunk async for chunk in request.stream()])


@router.post("/fn/timetable-extract")
async def timetable_extract(request: Request, user: CurrentUserDb) -> dict[str, Any]:
    state = request.app.state
    full = state.timetable_cap.take(user.user_id)  # 본문을 읽기 전에
    if full is not None:
        retry_after = str(safety_config.TIMETABLE_RETRY_AFTER_SECONDS)
        raise AppError(
            "LLM_UNAVAILABLE",
            BUSY_MESSAGES[full],
            {"code": "RATE_LIMITED"},
            headers={"Retry-After": retry_after},
        )
    try:
        body = read_json(await _read_once(request), MAX_REQUEST_CHARS)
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
    finally:
        state.timetable_cap.release(user.user_id)  # 오류 · 취소 · 연결 끊김 포함
