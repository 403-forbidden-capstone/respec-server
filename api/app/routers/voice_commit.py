"""voice-commit — 본 레포 Edge `voice-commit/index.ts`의 서버판 (`POST /fn/voice-commit`) — AI 대화 끝 정리

두 길을 같은 주소가 가름 (Edge verify_jwt = false — 키 확인은 코드에서):
  본인 길: 앱 [완료] 뒤 로그인 토큰으로 한 번, 실패하면 같은 요청을 다시 보냄(결과는 한 번만 저장)
  자동 정리 길: 서비스 키로 부름(is_service_call) — [완료] 없이 지난 기준일 대화를 정리 (talk/auto_commit.py). 본문은 안 읽음
    부른 쪽(pg_net)이 10초만 기다려 바로 202 { accepted, run_id }로 답하고 정리는 뒤에서 — 결과는 로그([auto-commit] 시작 · 완료 · 실패)
    서버 스케줄러는 같은 일을 작업 "voice-commit"으로 직접 함 (app/jobs.py)
  요청: { session_id, rejected_cards?: [카드 번호], refresh?: true }
  응답: { session_id, status: DONE | PARTIAL | RUNNING | SKIPPED | STALE, saved: { todos, daily_records, daily_journals },
          pending, failed }
  오류: AUTH_REQUIRED · VALIDATION_FAILED · NOT_FOUND · CONFLICT · NOT_CONFIGURED(키 없음) · LLM_UNAVAILABLE · INTERNAL
  처리 순서 · 다시 시도 규칙은 talk/voice_commit.py. 앱 타임아웃 45초 — 요청 마감 43초(core/safety/config.py)
  env: voice-turn과 같음
순서는 Edge와 같음: 서비스 키면 202 → 토큰 확인(401) → 본문 JSON(400) → 입력 검사(400) → DB.
"""

from typing import Any

from fastapi import APIRouter, Request

from ..core.auth import require_user
from ..core.http import EdgeJSONResponse
from ..core.read import read_json
from ..shared.auth import bearer_of, is_service_call
from ..shared.env import get_env
from ..shared.supabase import create_service_client, create_user_client
from ..talk.auto_commit import start_auto_commit
from ..talk.quota import QuotaGate, function_log, quota_from_env
from ..talk.voice_commit import handle_voice_commit

router = APIRouter()


@router.post("/fn/voice-commit", response_model=None)
async def voice_commit(request: Request) -> Any:
    state = request.app.state
    io_user_ids = state.settings.ai_log_io_ids
    # 본인 길 · 서비스 키 길이 같은 voice-commit 몫을 셈
    quota = QuotaGate(quota_from_env(get_env), function_log("voice-commit"))
    if is_service_call(request):
        deps = {
            "service": create_service_client(),
            "llm": state.llm,
            "ioUserIds": io_user_ids,
            "quota": quota,
        }
        # 요청의 시간 예산을 안 물려받는 뒤 작업 (core/background.py)
        return EdgeJSONResponse(start_auto_commit(deps, state.background.run), status_code=202)
    user = await require_user(request)
    user_db = create_user_client(bearer_of(request))
    body = read_json(await request.body())
    deps = {
        "userId": user.user_id,
        "userDb": user_db,
        "service": create_service_client(),
        "llm": state.llm,
        "ioUserIds": io_user_ids,
        "quota": quota,
    }
    return await handle_voice_commit(deps, body)
