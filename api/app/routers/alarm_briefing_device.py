"""alarm-briefing-device — 본 레포 Edge `alarm-briefing-device/index.ts`의 서버판 (`POST /fn/alarm-briefing-device`, #515)

폰 백그라운드 갱신(네이티브 BriefingRefreshWorker)이 앱 없이 기상 알람 브리핑을 다시 받는 길.
  인증: 기기 키(Authorization: Bearer bdk_…, shared/briefing_device.py device_user) — 로그인 토큰이 아니라 JWT 검사를 안 함 (Edge verify_jwt = false)
  할 수 있는 일: 키 주인의 기상(WAKE) 알람 브리핑만. 출발 · 남의 알람 · 꺼진 알람은 NOT_FOUND. 읽기는 서버 키 + 모든 쿼리에 user_id
  요청 · 응답: alarm-briefing과 같음
순서: 기기 키 확인(401) → 본문(JSON이 아니면 {}) → 브리핑. 서버만: 키 확인 뒤 사용자당 분당 한도(429)를 로그인 길과 같이 셈.
지금 폰은 이 함수를 Edge 주소로만 부름 — 서버로 보내는 앱 · 네이티브 변경은 아직 없음.
"""

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Request

from ..core.auth import limit_user
from ..shared.briefing_device import device_user
from ..shared.briefing_handler import brief_alarm, read_briefing_body
from ..shared.supabase import create_service_client
from ..talk.tts import tts_from_settings

router = APIRouter()


@router.post("/fn/alarm-briefing-device")
async def alarm_briefing_device(request: Request) -> dict[str, Any]:
    service = create_service_client()
    user_id = await device_user(service, request.headers.get("authorization"), datetime.now(UTC))
    limit_user(request, user_id)  # 기기 키 길은 require_user를 안 거치므로 여기서 사용자당 분당 한도
    body = read_briefing_body(await request.body())
    state = request.app.state
    return await brief_alarm(
        {
            "userId": user_id,
            "db": service,
            "service": service,
            "kinds": ["WAKE"],
            "function": "alarm-briefing-device",
            "llm": state.llm,
            "tts": tts_from_settings(state.settings, state.http, state.llm, user_id),
        },
        body,
    )
