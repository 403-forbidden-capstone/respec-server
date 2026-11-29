"""notify — 본 레포 Edge `notify/index.ts`의 서버판 (`POST /fn/notify`) — 다른 사람 폰에 푸시

  요청: { kind, targetUserId?, groupId?, appointmentId?, alarmId? } · 응답: { sent, failed, reason?, ping? }
  권한은 DB 함수(can_send_push · plan_wake_ping · plan_group_push), 문구는 종류별 고정 — 본문은 shared/notify.py
순서도 Edge와 같음: 로그인 확인(401) → 입력 검사(400) → 보내기. 보내는 사람은 토큰의 사용자.
"""

import os

from fastapi import APIRouter, Request

from ..core.auth import CurrentUser
from ..core.read import Reader, read_json
from ..shared.notify import NotifyOptions, read_notify_request, run_notify
from ..shared.supabase import create_service_client

router = APIRouter()


@router.post("/fn/notify")
async def notify(request: Request, user: CurrentUser) -> dict:
    ask = read_notify_request(Reader.root(read_json(await request.body())))
    # getEnv: 앞뒤 공백을 지우고, 비면 없는 것으로 (EXPO_ACCESS_TOKEN은 선택)
    token = (os.environ.get("EXPO_ACCESS_TOKEN") or "").strip() or None
    return await run_notify(create_service_client(), user.user_id, ask, NotifyOptions(access_token=token))
