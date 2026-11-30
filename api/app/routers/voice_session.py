"""voice-session — 본 레포 Edge `voice-session/index.ts`의 서버판 (`POST /fn/voice-session`) — 자기 전 대화 시작 · 이어 받기 (상세설계서 5장 5.4.7)

  요청: { session_type: 'BEFORE_SLEEP', input_mode: 'TEXT', resume }  응답: 세션 번호 · 대화 기준일 · 첫 마디(서버 템플릿) · 카드 · 상한
  LLM을 안 부르므로 AI 키가 없어도 동작. 읽기는 부른 사람의 RLS, 세션 줄 쓰기는 서버 키
  오류: AUTH_REQUIRED · VALIDATION_FAILED · INTERNAL. 하루 대화 상한은 오류가 아니라 session_id: null + limits.reached: 'DAY'
순서는 Edge와 같음: 토큰 확인(401) → 본문 JSON(400) → 입력 검사(400) → DB.
"""

from typing import Any

from fastapi import APIRouter, Request

from ..core.auth import CurrentUser
from ..core.read import read_json
from ..shared.auth import bearer_of
from ..shared.supabase import create_service_client, create_user_client
from ..talk.voice_session import handle_voice_session

router = APIRouter()


@router.post("/fn/voice-session")
async def voice_session(request: Request, user: CurrentUser) -> dict[str, Any]:
    user_db = create_user_client(bearer_of(request))
    body = read_json(await request.body())
    deps = {
        "userId": user.user_id,
        "userDb": user_db,
        "service": create_service_client(),
        "prompts": request.app.state.llm.prompts,  # server_state.prompts = 관문이 쓰는 판
    }
    return await handle_voice_session(deps, body)
