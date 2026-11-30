"""본 레포 supabase/functions/_shared/briefing-load.ts의 서버판 — 기상 알람 하나의 브리핑 재료 읽기

일정: 그날(사용자 시간대) 내가 참여한 일정 중 이번만 지운(CANCELED) 회차를 뺀 것. 알람 시각 이후만 고르는 것은 run_briefing이 함.
할 일 · 준비물(안 끝낸 것만, 개수 제한 없음): 안내할 일정(알람 시각 이후 · 안 지운 것)에 붙은 것 + 일정에 안 붙은 그날 마감인 것.
전날 대화가 없어도 일정 · 준비물은 그대로 — sessions만 빈 목록. 사용자 DB(RLS) 또는 서비스 키 + user_id로 본인 것만.
"""

import math
from typing import Any

from .briefing_run import briefing_days
from .db import must
from .js import from_ms, ms, parse_iso, to_iso
from .supabase import Db
from .tz import local_day_range


def _date_parse(value: str) -> float:
    """Date.parse — 못 읽으면 NaN"""
    try:
        return ms(parse_iso(value))
    except (TypeError, ValueError, AttributeError):
        return math.nan


async def load_wake_data(db: Db, user_id: str, a: dict[str, Any]) -> dict[str, Any]:
    """a = {scheduledAtMs, timeZone, participantId} → {appointments, todos, sessions, departAtMs}"""
    days = briefing_days(a["scheduledAtMs"], a["timeZone"])
    day, review = days["day"], days["review"]
    bounds = local_day_range(from_ms(a["scheduledAtMs"]), a["timeZone"])

    depart_at_ms: float | None = None
    if a.get("participantId"):
        dep = must(
            "departure",
            await db.from_("alarms")
            .select("scheduled_at")
            .eq("user_id", user_id)
            .eq("participant_id", a["participantId"])
            .eq("alarm_type", "DEPARTURE")
            .eq("is_enabled", True)
            .limit(1),
        )
        depart_at_ms = _date_parse(dep[0]["scheduled_at"]) if dep else None

    day_rows = [
        r
        for r in must(
            "day appointments",
            await db.from_("appointment_participants")
            .select("appointment_id, appointments!inner(title, appointment_at, importance, exception_kind)")
            .eq("user_id", user_id)
            .gte("appointments.appointment_at", to_iso(bounds["start"]))
            .lt("appointments.appointment_at", to_iso(bounds["end"])),
        )
        if r["appointments"].get("exception_kind") != "CANCELED"
    ]
    appointments = [
        {
            "title": r["appointments"]["title"],
            "atMs": _date_parse(r["appointments"]["appointment_at"]),
            "importance": r["appointments"]["importance"],
        }
        for r in day_rows
    ]
    ahead = [
        r["appointment_id"]
        for r in day_rows
        if _date_parse(r["appointments"]["appointment_at"]) >= a["scheduledAtMs"]
    ]

    # 두 번 읽어 합침 (안내할 일정에 붙은 것 · 그날 마감인 것)
    cols = "todo_id, title, todo_type, appointment_id"
    linked = (
        must(
            "todos",
            await db.from_("todos")
            .select(cols)
            .eq("user_id", user_id)
            .eq("is_done", False)
            .in_("appointment_id", ahead)
            .order("created_at"),
        )
        if ahead
        else []
    )
    due_today = must(
        "todos",
        await db.from_("todos")
        .select(cols)
        .eq("user_id", user_id)
        .eq("is_done", False)
        .eq("due_date", day)
        .is_("appointment_id", None)
        .order("created_at"),
    )
    seen: set[str] = set()
    todos = []
    for t in [*linked, *due_today]:
        if t["todo_id"] not in seen:
            seen.add(t["todo_id"])
            todos.append({"title": t["title"], "type": t["todo_type"]})

    sessions = [
        s["extracted_data"]
        for s in must(
            "sessions",
            await db.from_("conversation_sessions")
            .select("extracted_data")
            .eq("user_id", user_id)
            .eq("extracted_data->session->>reference_date", review),
        )
        if s.get("extracted_data") is not None
    ]

    return {"appointments": appointments, "todos": todos, "sessions": sessions, "departAtMs": depart_at_ms}
