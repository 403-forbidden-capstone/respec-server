"""routine-live-token — 본 레포 Edge `routine-live-token/index.ts`의 서버판 (`POST /fn/routine-live-token`) — 아침 루틴 음성 진행(Gemini Live) 1회용 토큰

  요청: { routine_id } — 내 루틴(켜진 것)만. 응답: { token, model }
  지침에 오늘 루틴 단계 · 다음 알람(준비 · 출발) · 첫 일정을 붙이고 도구 step_done · step_skipped · routine_finished를 잠금 (talk/routine_live.py)
  읽기는 부른 사람의 권한(RLS)
  오류: AUTH_REQUIRED · VALIDATION_FAILED · NOT_FOUND(내 켜진 루틴이 아니거나 단계 없음) · NOT_CONFIGURED(키 없음) · VOICE_UNAVAILABLE
순서는 Edge와 같음: 토큰 확인(401) → 키 확인(503) → 입력 검사(400) → DB → 토큰 만들기.
"""

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Request

from ..core.auth import CurrentUser
from ..core.errors import AppError
from ..core.read import Reader, read_json
from ..shared import js
from ..shared.auth import bearer_of
from ..shared.db import must
from ..shared.supabase import create_user_client
from ..talk.live_token import create_live_token
from ..talk.routine_live import parse_routine_steps, routine_brief_text, routine_live_token_body
from .voice_live_token import require_gemini_key

router = APIRouter()


def _now_ms() -> int:
    """Date.now()"""
    return js.ms(datetime.now(UTC))


@router.post("/fn/routine-live-token")
async def routine_live_token(request: Request, user: CurrentUser) -> dict[str, Any]:
    user_db = create_user_client(bearer_of(request))
    key = require_gemini_key(request)
    r = Reader.root(read_json(await request.body()))
    routine_id = r.uuid("routine_id", required=True)
    r.finish()

    row = must(
        "routines",
        await user_db.from_("routines")
        .select("title, goal, steps")
        .eq("user_id", user.user_id)
        .eq("routine_id", routine_id)
        .eq("is_active", True)
        .maybe_single(),
    )
    steps = parse_routine_steps(row.get("steps")) if row else []
    if not row or not steps:
        raise AppError("NOT_FOUND", "루틴을 찾을 수 없어요")

    # 루틴 뒤 다음 알람(준비 · 출발)과 그 일정 — 지금부터 12시간 안
    now = _now_ms()
    found = must(
        "alarms",
        await user_db.from_("alarms")
        .select("alarm_type, scheduled_at, appointment_participants(appointments(title, appointment_at))")
        .eq("user_id", user.user_id)
        .eq("is_enabled", True)
        .in_("alarm_type", ["PREPARE", "DEPARTURE"])
        .gt("scheduled_at", js.to_iso(js.from_ms(now)))
        .lt("scheduled_at", js.to_iso(js.from_ms(now + 12 * 3_600_000)))
        .order("scheduled_at", ascending=True)
        .limit(1),
    )
    next_alarm = found[0] if found else None
    plan = ((next_alarm or {}).get("appointment_participants") or {}).get("appointments")
    brief = {
        "title": row.get("title"),
        "goal": row.get("goal"),
        "steps": steps,
        "nextAlarm": {"type": next_alarm["alarm_type"], "at": next_alarm["scheduled_at"]}
        if next_alarm
        else None,
        "firstPlan": {"title": plan.get("title"), "at": plan.get("appointment_at")} if plan else None,
    }
    body = routine_live_token_body(now, routine_brief_text(brief))
    return await create_live_token(key, {"now": now, "body": body, "http": request.app.state.http})
