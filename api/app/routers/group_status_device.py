"""group-status-device — 본 레포 Edge `group-status-device/index.ts`의 서버판 (`POST /fn/group-status-device`)

기상 알람이 울릴 때 폰 네이티브(GroupStatusVoice)가 그룹원 상태 안내를 받는 길. 울림마다(첫 울림 · 미루기 뒤 다시 울림) 한 번.
  인증: 기기 키(shared/briefing_device.py) — alarm-events-device와 같은 키 (JWT 검사 안 함)
  할 수 있는 일: 키 주인이 그룹 화면에서 보는 그룹원 상태 읽기뿐 (group_wake_for_device)
  요청 { level: 1~4, text?, token? } · 응답 { text, token, level, audio: { mime, data(base64 WAV) } | null } — 규칙 · 서명은 shared/group_status.py
순서: 기기 키 확인(401) → 본문 확인(400) → 조회 · 음성. 서버만: 키 확인 뒤 사용자당 분당 한도(429)를 로그인 길과 같이 셈.
서명 열쇠는 서버 키(SUPABASE_SECRET_KEY) — Edge의 첫 서버 키와 같은 값일 때만 두 곳의 token이 서로 통함.
"""

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Request

from ..core.auth import limit_user
from ..core.read import read_json
from ..shared.briefing_device import device_user
from ..shared.env import service_key
from ..shared.group_status import group_status
from ..shared.js import from_ms, ms
from ..shared.supabase import create_service_client
from ..talk.tts import tts_from_settings
from ..talk.tts_quota import db_tts_quota

router = APIRouter()

# 알람이 울리는 중이라 오래 못 기다림 — 넘으면 글만 주고 폰이 그 단계 Android TTS로 (폰 읽기 한도 15초 안)
GROUP_TTS_TIMEOUT_MS = 10_000


@router.post("/fn/group-status-device")
async def group_status_device(request: Request) -> dict[str, Any]:
    service = create_service_client()
    user_id = await device_user(service, request.headers.get("authorization"), datetime.now(UTC))
    limit_user(request, user_id)  # 기기 키 길은 require_user를 안 거치므로 여기서 사용자당 분당 한도
    state = request.app.state
    deps = {
        "tts": tts_from_settings(state.settings, state.http, state.llm, user_id, GROUP_TTS_TIMEOUT_MS),
        "quota": db_tts_quota(service, user_id),
        "secret": service_key(),
    }
    body = read_json(await request.body())
    return await group_status(service, user_id, body, deps, from_ms(ms(datetime.now(UTC))))
