"""본 레포 supabase/functions/_shared/suggest-apply.ts의 서버판 (기준 9b83edcd) — 알람 조정 제안 적용 (ALG-07 · 안건 D111 · D23 A), suggestion-apply 본문

지금은 준비 알람 당김(PREPARE_ADVANCE)만.
  적용 · 고쳐 적용 · 되돌리기: 그 일정의 이번 회차와 이후 회차의 당김 분을 바꾸고 알람 시각을 당김 차이만큼만 옮김 → 폰에 다시 걸 꾸러미
      이미 지났거나 옮긴 시각이 지금보다 앞인 알람은 그대로 두고, 당김 분 칸만 바꿈
  무시: 알람은 그대로, 제안만 IGNORED / 되돌리기: 당김을 적용 전 값(current_value)으로, 제안은 대기(PENDING)로
  준비 알람을 직접 고른 일정은 옮기지 않음
읽기는 부른 사람의 RLS 클라이언트(db), 쓰기는 service_role(write, 사용자로 좁힘). 쓰기가 여러 번인 것도 Edge와 같음.
"""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ..core.errors import AppError
from ..core.read import Reader
from .db import must
from .js import from_ms, ms, parse_iso, to_iso
from .plan import load_alarms
from .plan_core import infer_before_prepare
from .ring_package import AppointmentNotice, build_ring_packages, subtitle_for
from .supabase import Db
from .tz import safe_time_zone

MAX_ADVANCE_MINUTES = 120  # appointment_participants.prepare_advance_minutes 0 ~ 120 (#484)
_ACTIONS = ("APPLY", "EDIT", "IGNORE", "REVERT")
_DIGITS = re.compile(r"\d+", re.ASCII)


def read_apply_request(r: Reader) -> dict[str, Any]:
    """요청 { suggestion_id, action, minutes? } — minutes = 고쳐 적용할 때 이번 제안으로 더 당길 분 (0이면 당기지 않음)"""
    suggestion_id = r.uuid("suggestion_id", required=True)
    action = r.string("action", required=True)
    if action and action not in _ACTIONS:
        r.problem_at("action", "APPLY · EDIT · IGNORE · REVERT 중 하나여야 해요")
    minutes = r.int("minutes", min=0, max=MAX_ADVANCE_MINUTES)
    if action == "EDIT" and minutes is None:
        r.problem_at("minutes", "고쳐 적용할 분이 필요해요")
    return {
        "suggestion_id": suggestion_id,
        "action": action,
        **({"minutes": minutes} if minutes is not None else {}),
    }


def _ms(iso: str) -> int:
    return ms(parse_iso(iso))


def shift_for_advance(
    alarms: list[dict[str, Any]], old_advance: float, new_advance: float, prepare_minutes: float | None
) -> list[dict[str, str]]:
    """당김을 old → new로 바꿀 때 옮길 알람 (순수). prepare_minutes = 참여 조건의 준비 시간 — 준비 전 활동을 되찾는 데 씀"""
    prep = next((a for a in alarms if a["alarm_type"] == "PREPARE"), None)
    delta = new_advance - old_advance
    if not prep or prep["time_source"] == "MANUAL" or not delta:
        return []
    wake = next((a for a in alarms if a["alarm_type"] == "WAKE"), None)
    prep_at = _ms(prep["scheduled_at"]) - delta * 60_000
    out: list[dict[str, str]] = []
    if wake:
        inferred = infer_before_prepare(alarms, old_advance, prepare_minutes)
        before = 0 if inferred is None else inferred
        if wake["time_source"] == "MANUAL":
            wake_at = _ms(wake["scheduled_at"])
        else:
            wake_at = (
                _ms(wake["scheduled_at"])
                - (max(0, new_advance - before) - max(0, old_advance - before)) * 60_000
            )
        if wake_at != _ms(wake["scheduled_at"]):
            out.append({"alarm_id": wake["alarm_id"], "scheduled_at": to_iso(from_ms(wake_at))})
        prep_at = max(prep_at, wake_at)  # 준비 알람은 기상보다 앞설 수 없음 (직접 고른 기상)
    if prep_at != _ms(prep["scheduled_at"]):
        out.append({"alarm_id": prep["alarm_id"], "scheduled_at": to_iso(from_ms(prep_at))})
    return out


@dataclass
class ApplyCtx:
    db: Db  # 부른 사람의 RLS 클라이언트 (읽기)
    write: Db  # service_role (쓰기, 사용자로 좁힘)
    user_id: str
    now: datetime


def _int(value: str | None) -> int:
    return int(value) if value is not None and _DIGITS.fullmatch(value) else 0


async def run_suggest_apply(ctx: ApplyCtx, req: dict[str, Any]) -> dict[str, Any]:
    s = must(
        "alarm_suggestions",
        await ctx.db.from_("alarm_suggestions")
        .select(
            "suggestion_id, user_id, target_alarm_id, suggestion_type, status, current_value, suggested_value, result_value"
        )
        .eq("suggestion_id", req["suggestion_id"])
        .eq("user_id", ctx.user_id)
        .maybe_single(),
    )
    if not s:
        raise AppError("NOT_FOUND", "제안을 찾지 못했어요")
    if s["suggestion_type"] != "PREPARE_ADVANCE" or not s["target_alarm_id"]:
        raise AppError("UNPROCESSABLE", "이 제안은 여기서 적용할 수 없어요")
    reverting = req["action"] == "REVERT"
    wrong = s["status"] not in ("APPLIED", "EDITED") if reverting else s["status"] != "PENDING"
    if wrong:
        raise AppError(
            "CONFLICT", "적용한 제안만 되돌릴 수 있어요" if reverting else "이미 처리한 제안이에요"
        )

    at = to_iso(ctx.now)
    if req["action"] == "IGNORE":
        must(
            "alarm_suggestions",
            await ctx.write.from_("alarm_suggestions")
            .update({"status": "IGNORED", "responded_at": at})
            .eq("suggestion_id", s["suggestion_id"])
            .eq("user_id", ctx.user_id),
        )
        return {
            "suggestion_id": s["suggestion_id"],
            "status": "IGNORED",
            "advance": None,
            "ring_packages": [],
            "moved_alarm_ids": [],
        }

    current = _int(s["current_value"])
    if req["action"] == "APPLY":
        advance = _int(s["suggested_value"])
    elif req["action"] == "EDIT":
        advance = min(MAX_ADVANCE_MINUTES, current + (req.get("minutes") or 0))
    else:
        advance = current

    # 대상 알람 → 그 회차 → 같은 묶음의 이번 회차 · 이후 회차 (이번만 지운 회차 빼고)
    target = must(
        "alarms",
        await ctx.db.from_("alarms")
        .select("participant_id")
        .eq("alarm_id", s["target_alarm_id"])
        .eq("user_id", ctx.user_id)
        .maybe_single(),
    )
    if not (target or {}).get("participant_id"):
        raise AppError("NOT_FOUND", "제안한 알람을 찾지 못했어요")
    own = must(
        "appointment_participants",
        await ctx.db.from_("appointment_participants")
        .select("appointment_id")
        .eq("participant_id", target["participant_id"])
        .eq("user_id", ctx.user_id)
        .maybe_single(),
    )
    if not own:
        raise AppError("NOT_FOUND", "제안한 일정을 찾지 못했어요")
    base = must(
        "appointments",
        await ctx.db.from_("appointments")
        .select("series_id, appointment_at")
        .eq("appointment_id", own["appointment_id"])
        .maybe_single(),
    )
    if not base:
        raise AppError("NOT_FOUND", "제안한 일정을 찾지 못했어요")
    if base["series_id"]:
        found = must(
            "appointments",
            await ctx.db.from_("appointments")
            .select("appointment_id, appointment_at, title, dest_name, exception_kind")
            .eq("series_id", base["series_id"])
            .gte("appointment_at", base["appointment_at"]),
        )
        occurrences = [o for o in found if o.get("exception_kind") != "CANCELED"]
    else:
        occurrences = must(
            "appointments",
            await ctx.db.from_("appointments")
            .select("appointment_id, appointment_at, title, dest_name")
            .eq("appointment_id", own["appointment_id"]),
        )
    by_id = {o["appointment_id"]: o for o in occurrences}
    participants: list[dict[str, Any]] = []
    if by_id:
        participants = must(
            "appointment_participants",
            await ctx.db.from_("appointment_participants")
            .select(
                "participant_id, appointment_id, prepare_minutes, prepare_advance_minutes, est_travel_minutes"
            )
            .in_("appointment_id", list(by_id))
            .eq("user_id", ctx.user_id),
        )
    profile = must(
        "profiles",
        await ctx.db.from_("profiles").select("timezone").eq("user_id", ctx.user_id).maybe_single(),
    )
    tz = safe_time_zone((profile or {}).get("timezone"))
    now_ms = ms(ctx.now)

    ring_packages: list[dict[str, Any]] = []
    moved: list[str] = []
    for p in participants:
        occ = by_id[p["appointment_id"]]
        alarms = await load_alarms(ctx.db, p["participant_id"], ctx.user_id)
        planned = shift_for_advance(
            alarms, max(0, p.get("prepare_advance_minutes") or 0), advance, p.get("prepare_minutes")
        )
        before = {a["alarm_id"]: a for a in alarms}
        shifts = [
            x
            for x in planned
            if x["alarm_id"] in before
            and _ms(before[x["alarm_id"]]["scheduled_at"]) > now_ms
            and _ms(x["scheduled_at"]) > now_ms
        ]
        for x in shifts:
            must(
                "alarms",
                await ctx.write.from_("alarms")
                .update({"scheduled_at": x["scheduled_at"], "last_calculated_at": at})
                .eq("alarm_id", x["alarm_id"])
                .eq("user_id", ctx.user_id),
            )
            moved.append(x["alarm_id"])
        must(
            "appointment_participants",
            await ctx.write.from_("appointment_participants")
            .update({"prepare_advance_minutes": advance})
            .eq("participant_id", p["participant_id"])
            .eq("user_id", ctx.user_id),
        )
        if shifts:
            moved_to = {x["alarm_id"]: x["scheduled_at"] for x in shifts}
            updated = [
                {**a, "scheduled_at": moved_to[a["alarm_id"]]} if a["alarm_id"] in moved_to else a
                for a in alarms
            ]
            appointment_at = parse_iso(occ["appointment_at"])
            # 문구(출발까지 몇 분)는 같은 회차의 출발 알람을 기준으로 만들어서 전부 넘기고, 돌려주는 건 옮긴 알람만
            packages = build_ring_packages(
                alarms=updated,
                title=occ["title"],
                subtitle=subtitle_for(appointment_at, occ.get("dest_name"), tz),
                appointment=AppointmentNotice(
                    appointment_at=appointment_at, travel_minutes=p.get("est_travel_minutes"), time_zone=tz
                ),
            )
            ring_packages.extend(pkg for pkg in packages if pkg["alarmId"] in moved_to)

    status = {"APPLY": "APPLIED", "EDIT": "EDITED"}.get(req["action"], "PENDING")
    patch = (
        {"status": status, "result_value": None, "responded_at": None}
        if reverting
        else {"status": status, "result_value": str(advance), "responded_at": at}
    )
    must(
        "alarm_suggestions",
        await ctx.write.from_("alarm_suggestions")
        .update(patch)
        .eq("suggestion_id", s["suggestion_id"])
        .eq("user_id", ctx.user_id),
    )
    return {
        "suggestion_id": s["suggestion_id"],
        "status": status,
        "advance": advance,
        "ring_packages": ring_packages,
        "moved_alarm_ids": moved,
    }
