"""본 레포 supabase/functions/_shared/routine-run.ts의 서버판 (기준 d5fa55cd) — 루틴 제안 만들기 (안건 D114)

suggestion-generate가 알람 조정 제안 다음에 부름 (매일 18:00 KST).
재료: DB 함수 routine_suggestion_inputs(p_now) — 사람마다 최근 21일 아침 기록. 규칙: calc/routine.py suggest_routine
결과: routine_suggestions에 PENDING 한 줄 (원인 · 이름 · 근거 · 초안)
건너뜀 (사람마다):
  · 기다리는 제안이 있으면 그 사람은 아무것도 안 만듦 (한 사람에 하나, 표의 유일 색인도 막음)
  · 받아들여 만든 루틴이 켜져 있는 원인 (루틴이 꺼졌거나 지워졌으면 다시 후보)
  · 넘긴 원인은 넘긴 뒤 기록이 있는 아침이 3번 쌓일 때까지 (D24 C)
"""

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from .calc.routine import suggest_routine
from .db import db_fail, must
from .js import ms, parse_iso, to_iso
from .supabase import Db

ROUTINE_IGNORE_WAIT = 3  # D24 C — 넘긴 뒤 기록이 있는 아침 몇 번


def _ms_or_none(value: str | None) -> int | None:
    return None if value is None else ms(parse_iso(value))


def to_morning(r: Mapping[str, Any]) -> dict[str, Any]:
    due, late = r.get("items_due"), r.get("items_late")
    return {
        "date": r["record_date"],
        "weekday": r["weekday"],
        "wakeAlarmAt": _ms_or_none(r.get("wake_alarm_at")),
        "wakeConfirmedAt": _ms_or_none(r.get("wake_confirmed_at")),
        "wakeMissed": bool(r.get("wake_missed")),
        "prepareAlarmAt": _ms_or_none(r.get("prepare_alarm_at")),
        "prepareStartedAt": _ms_or_none(r.get("prepare_started_at")),
        "itemsDue": 0 if due is None else due,
        "itemsLate": 0 if late is None else late,
    }


def skip_for(
    existing: Sequence[Mapping[str, Any]], mornings: Sequence[Mapping[str, Any]]
) -> list[str] | None:
    """그 사람에게 이번에 건너뛸 원인 — None이면 아무것도 안 만듦(기다리는 제안이 있음)"""
    if any(s["status"] == "PENDING" for s in existing):
        return None
    skip: dict[str, None] = {}
    for s in existing:
        if s["status"] == "ACCEPTED" and s["routine_active"]:
            skip[s["cause"]] = None
        if s["status"] == "IGNORED" and s.get("responded_at"):
            responded = ms(parse_iso(s["responded_at"]))
            after = sum(1 for m in mornings if m["wakeAlarmAt"] is not None and m["wakeAlarmAt"] > responded)
            if after < ROUTINE_IGNORE_WAIT:
                skip[s["cause"]] = None
    return list(skip)


def plan_routine_suggestions(
    rows: Sequence[Mapping[str, Any]], existing: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """재료 → 넣을 제안 (순수)"""
    by_user: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        by_user.setdefault(r["user_id"], []).append(to_morning(r))
    out: list[dict[str, Any]] = []
    for user_id, mornings in by_user.items():
        mornings.sort(key=lambda m: m["date"])
        skip = skip_for([s for s in existing if s["user_id"] == user_id], mornings)
        if skip is None:
            continue
        d = suggest_routine(mornings, skip=skip)
        if not d:
            continue
        out.append(
            {
                "user_id": user_id,
                "cause": d["cause"],
                "title": d["title"],
                "reason": d["reason"],
                "evidence": d["evidence"],
                "draft": {"goal": d["goal"], "days": d["days"], "steps": d["steps"]},
            }
        )
    return out


async def run_routine_suggest(db: Db, now: datetime) -> dict[str, int]:
    """{users, created, skipped}"""
    rows = (
        must(
            "routine_suggestion_inputs",
            await db.rpc("routine_suggestion_inputs", {"p_now": to_iso(now)}),
        )
        or []
    )
    users = list(dict.fromkeys(r["user_id"] for r in rows))
    if not users:
        return {"users": 0, "created": 0, "skipped": 0}
    prior = must(
        "routine_suggestions",
        await db.from_("routine_suggestions")
        .select("user_id, cause, status, responded_at, routine_id")
        .in_("user_id", users),
    )
    routine_ids = list(dict.fromkeys(p["routine_id"] for p in prior if p.get("routine_id")))
    active: set[str] = set()
    if routine_ids:
        found = must(
            "routines",
            await db.from_("routines").select("routine_id, is_active").in_("routine_id", routine_ids),
        )
        active = {r["routine_id"] for r in found if r["is_active"]}
    existing = [
        {
            "user_id": p["user_id"],
            "cause": p["cause"],
            "status": p["status"],
            "responded_at": p.get("responded_at"),
            "routine_active": bool(p.get("routine_id")) and p["routine_id"] in active,
        }
        for p in prior
    ]
    created = 0
    skipped = 0
    for plan in plan_routine_suggestions(rows, existing):
        error = (await db.from_("routine_suggestions").insert(plan)).error
        if not error:
            created += 1
        elif error.get("code") == "23505":
            skipped += 1  # 그사이 기다리는 제안이 생김
        else:
            db_fail("routine_suggestions insert", error)
    return {"users": len(users), "created": created, "skipped": skipped}
