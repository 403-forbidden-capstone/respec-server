"""voice-turn — 본 레포 Edge `voice-turn/index.ts`의 서버판 (`POST /fn/voice-turn`) — 자기 전 대화 한 턴

  요청: { session_id, rev, client_turn_id, text, spoken_reply? } | { …, results } | { …, card_action } 중 하나
  응답: { rev, turn_seq, next: USER | APP_TASKS, reply, cards(전체 목록), fixes, limits }
  T2F(빠른 추출) → 턴 처리(turn_core) → T1(대화 답) → 가드(guards). 모델 호출마다 ai_calls 한 줄(서버 키)
  오류: AUTH_REQUIRED · VALIDATION_FAILED · NOT_FOUND · CONFLICT(rev 어긋남) · NOT_CONFIGURED(키 없음)
        · LLM_UNAVAILABLE(details: { cards, fixes }) · INTERNAL
  서버 전체 마감 30초(talk/turn.py TURN_DEADLINE_MS · core/safety/config.py REQUEST_BUDGETS) — 앱 타임아웃 40초
  env: GEMINI_API_KEY · GEMINI_TEXT_MODEL(선택) · AI_LIMIT_*(선택, 사용량 관문, 0 = 끔)
       · AI_PARALLEL_PREVIEW(선택, 1이면 T2F ∥ T1 미리) · AI_LOG_IO_USER_IDS(선택, 이 사용자들의 호출 입력 · 출력 글만 ai_calls.io에)
순서는 Edge와 같음: 토큰 확인(401) → 본문 JSON(400) → 입력 검사(400) → DB.
"""

from typing import Any

from fastapi import APIRouter, Request

from ..core.auth import CurrentUser
from ..core.read import read_json
from ..shared.auth import bearer_of
from ..shared.env import get_env
from ..shared.supabase import create_service_client, create_user_client
from ..talk.quota import QuotaGate, function_log, quota_from_env
from ..talk.turn import handle_voice_turn

router = APIRouter()


@router.post("/fn/voice-turn")
async def voice_turn(request: Request, user: CurrentUser) -> dict[str, Any]:
    user_db = create_user_client(bearer_of(request))
    body = read_json(await request.body())
    settings = request.app.state.settings
    deps = {
        "userId": user.user_id,
        "userDb": user_db,
        "service": create_service_client(),
        "llm": request.app.state.llm,
        "ioUserIds": settings.ai_log_io_ids,
        # 사용량 관문 — 글 대화 · 일정 추출 호출을 이 프로세스 메모리에서 셈 (voice-turn 몫만)
        "quota": QuotaGate(quota_from_env(get_env), function_log("voice-turn")),
        "parallelPreview": (settings.ai_parallel_preview or "").strip() == "1",
    }
    return await handle_voice_turn(deps, body)
