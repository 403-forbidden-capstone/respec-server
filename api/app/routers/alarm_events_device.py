"""alarm-events-device — 본 레포 Edge `alarm-events-device/index.ts`의 서버판 (`POST /fn/alarm-events-device`)

폰 네이티브(WorkManager)가 앱을 열지 않고 알림 버튼 기록 · 자동 기상 판정을 올리는 길.
  인증: 기기 키(Authorization: Bearer bdk_…) — 로그인 토큰이 아니라서 JWT 검사를 안 하고 shared/briefing_device.py device_user로 확인 (Edge도 verify_jwt = false)
  요청: { events?: [...], wake?: {...} } · 응답: { stored, skipped, wake_recorded } (본문은 shared/device_events.py)
순서도 Edge와 같음: 기기 키 확인(401) → 본문 확인(400) → 쓰기. 서버만: 키 확인 뒤 사용자당 분당 한도(429)를 로그인 길과 같이 셈.
지금 폰은 이 함수를 Edge 주소로만 부름(앱 lib/alarmSync/briefingDevice.ts가 기기 키와 함께 넣는 주소) — 서버로 보내는 앱 · 네이티브 변경은 아직 없음.
"""

from datetime import UTC, datetime

from fastapi import APIRouter, Request

from ..core.auth import limit_user
from ..core.read import read_json
from ..shared.briefing_device import device_user
from ..shared.device_events import record_device_events
from ..shared.supabase import create_service_client

router = APIRouter()


@router.post("/fn/alarm-events-device")
async def alarm_events_device(request: Request) -> dict:
    service = create_service_client()
    user_id = await device_user(service, request.headers.get("authorization"), datetime.now(UTC))
    limit_user(request, user_id)  # 기기 키 길은 require_user를 안 거치므로 여기서 사용자당 분당 한도
    return await record_device_events(service, user_id, read_json(await request.body()))
