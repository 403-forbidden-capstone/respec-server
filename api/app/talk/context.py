"""문맥 모으기 (DB 읽기) — 원본: 본 레포 `supabase/functions/_shared/ai/context.ts`

voice-session이 대화 시작 때 한 번 읽음. 읽은 행의 해석은 context_core.py. 읽기는 모두 부른 사람의 RLS 클라이언트(userDb).
  ① 프로필 · ② 돌아볼 날 기상 기록 · ③ 돌아볼 날 ~ 내일 + LATER_DAYS일 참여 약속 · ④ 그날 기상 확인 기록 · ⑤ 앞 출발 ·
  ⑥ 안 끝낸 할 일 · ⑧ 가입한 그룹 · ⑦ 내일 ~ 이후 알람
시각은 서울 +09:00 고정 — 다른 시간대면 서울로 보고 tzSupported False.
"""

import asyncio
from datetime import datetime
from typing import Any

from app.shared import js
from app.shared.db import must
from app.shared.supabase import Db, Result
from app.shared.tz import safe_time_zone

from .context_core import LATER_DAYS, groups_of, seoul_parts
from .turn_core import day_of, day_start_iso
from .view import add_days


def seoul_iso(d: datetime) -> str:
    """서울 ISO 시각 ("2026-10-29T20:30:00+09:00")"""
    t = js.from_ms(js.ms(d) + 9 * 3_600_000)
    return f"{js.to_iso(t)[:19]}+09:00"


def start_of(date: str) -> str:
    """서울 날짜 0시"""
    return f"{date}T00:00:00+09:00"


PARTICIPANT_COLUMNS = "participant_id, appointment_id, user_id, transport_type, est_travel_minutes, departed_at, departed_source, arrived_at, arrived_source, is_late, late_minutes, appointments!inner(appointment_id, title, appointment_at, dest_name, importance, recurrence_rule, group_id, groups(group_name))"

_ALARM_COLUMNS = (
    "alarm_id, participant_id, routine_id, alarm_type, scheduled_at, intensity, is_enabled, time_source"
)


def _read(context: str, result: Result) -> Any:
    return must(context, result)


async def _no_rows() -> Result:
    return Result(data=[])


async def read_context_rows(deps: dict[str, Any], now: datetime) -> dict[str, Any]:
    """deps = {userId, userDb} → {nowIso, days, dayStart, input(build_context 입력, question · confirmFactIds는 부르는 쪽)}"""
    user_id, user_db = deps["userId"], deps["userDb"]
    now_iso = seoul_iso(now)
    # 대화 기준일 — 새벽 4시 경계 (시간대는 경고 플래그에만, 계산은 서울)
    first = day_of(now_iso, "Asia/Seoul")
    review, morning = first["review"], first["morning"]

    # ① 프로필 · ② 돌아볼 날 기상 기록
    profile, records = await asyncio.gather(
        user_db.from_("profiles").select("timezone, nickname").eq("user_id", user_id).maybe_single(),
        user_db.from_("daily_records")
        .select("record_date, wake_confirmed_at")
        .eq("user_id", user_id)
        .eq("record_date", review),
    )
    prof = _read("profiles", profile)
    recs = _read("daily_records", records)
    recs = [] if recs is None else recs
    days = day_of(now_iso, safe_time_zone(prof.get("timezone") if prof else None))
    review_start = start_of(review)
    review_end = start_of(add_days(review, 1))
    window_end = start_of(add_days(morning, 1 + LATER_DAYS))

    # ③ 참여 약속 · ④ 기상 확인 출처 · ⑤ 앞 출발 · ⑥ 할 일 · ⑧ 가입한 그룹(새 일정을 그룹 일정으로 걸 후보)
    parts, wake_events, earlier, todo_res, group_res = await asyncio.gather(
        user_db.from_("appointment_participants")
        .select(PARTICIPANT_COLUMNS)
        .eq("user_id", user_id)
        .gte("appointments.appointment_at", review_start)
        .lt("appointments.appointment_at", window_end),
        user_db.from_("alarm_events")
        .select("event_at, input_source")
        .eq("user_id", user_id)
        .eq("event_type", "WAKE_CONFIRMED")
        .gte("event_at", review_start)
        .lt("event_at", review_end)
        .order("event_at", ascending=True),
        user_db.from_("alarm_events")
        .select(
            "event_at, alarms(alarm_type, participant_id, appointment_participants(departed_at, departed_source))"
        )
        .eq("user_id", user_id)
        .eq("event_type", "ACKNOWLEDGED")
        .eq("input_source", "LOCATION")
        .gte("event_at", review_start)
        .lt("event_at", review_end),
        user_db.from_("todos")
        .select("todo_id, appointment_id, title, todo_type, due_date, is_done")
        .eq("user_id", user_id)
        .eq("is_done", False),
        user_db.from_("group_members")
        .select("group_id, groups(group_name)")
        .eq("user_id", user_id)
        .eq("invite_status", "JOINED"),
    )
    participants: list[dict[str, Any]] = []
    for p in _read("appointment_participants", parts) or []:
        rest = {k: v for k, v in p.items() if k != "appointments"}
        participants.append({**rest, "appointment": p.get("appointments")})

    # ⑦ 내일 ~ 이후 알람 — 내일 · 이후 참여 행의 알람 + 일정 없는 기상(지금 뒤 ~ 창 끝)
    morning_ids = [
        p.get("participant_id")
        for p in participants
        if seoul_parts(p["appointment"]["appointment_at"])["date"] >= morning
    ]
    part_alarms, solo_alarms = await asyncio.gather(
        _no_rows()
        if len(morning_ids) == 0
        else user_db.from_("alarms")
        .select(_ALARM_COLUMNS)
        .eq("user_id", user_id)
        .in_("participant_id", morning_ids),
        user_db.from_("alarms")
        .select(_ALARM_COLUMNS)
        .eq("user_id", user_id)
        .is_("participant_id", None)
        .is_("routine_id", None)
        .eq("alarm_type", "WAKE")
        .gt("scheduled_at", now_iso)
        .lt("scheduled_at", window_end),
    )
    alarms = [*(_read("alarms", part_alarms) or []), *(_read("alarms", solo_alarms) or [])]

    # 기상 기록: 시각은 daily_records, 출처는 그날 첫 WAKE_CONFIRMED 기록(없으면 직접 입력으로 봄 — context_core)
    review_record = next((r for r in recs if r.get("record_date") == review), None)
    wake_rows = _read("alarm_events", wake_events) or []
    first_wake = wake_rows[0] if wake_rows else None
    confirmed_at = review_record.get("wake_confirmed_at") if review_record else None
    if confirmed_at is None and first_wake:
        confirmed_at = first_wake.get("event_at")
    wake = (
        None
        if confirmed_at is None
        else {
            "confirmed_at": confirmed_at,
            "input_source": first_wake.get("input_source") if first_wake else None,
        }
    )

    earlier_rows = _read("alarm_events", earlier)
    todos = _read("todos", todo_res)
    groups = _read("group_members", group_res)
    return {
        "nowIso": now_iso,
        "days": days,
        "dayStart": day_start_iso(review),
        "input": {
            "type": "BEFORE_SLEEP",
            "now": now_iso,
            "days": {"review": review, "morning": morning},
            "nickname": prof.get("nickname") if prof else None,
            "participants": participants,
            "alarms": alarms,
            "wake": wake,
            "earlierRows": [] if earlier_rows is None else earlier_rows,
            "earlierRange": {"from": review_start, "to": review_end},
            "todos": [] if todos is None else todos,
            "groups": [] if groups is None else groups,
        },
    }


async def read_joined_groups(user_db: Db, user_id: str) -> list[dict[str, Any]]:
    """지금 가입한(JOINED) 그룹 — voice-turn이 말마다 다시 읽음. 부른 사람의 RLS 클라이언트로"""
    result = (
        await user_db.from_("group_members")
        .select("group_id, groups(group_name)")
        .eq("user_id", user_id)
        .eq("invite_status", "JOINED")
    )
    rows = _read("group_members", result)
    return groups_of([] if rows is None else rows)
