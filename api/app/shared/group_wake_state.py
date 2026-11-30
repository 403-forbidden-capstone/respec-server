"""본 레포 supabase/functions/_shared/group-wake-state.ts의 서버판 — 그룹원 한 사람의 상태 단계 (그룹 화면 · 기상 알람 그룹 안내가 같이 씀)

위가 우선: 도착 → 출발(약속 + 60분 전이면 이동 중) → 준비 시작 → 서버 기상 단계. 기상 알람이 없는 날 출발 · 도착 공유를 켠 사람은 준비 알람 예정.
"""

from collections.abc import Callable
from datetime import datetime
from typing import Any

from .js import ms, parse_iso

# 출발 뒤 이 시간(분)이 지나면 도착 기록이 없어도 '이동 중'을 안 붙임 (약속 + 60분)
MOVING_UNTIL_AFTER_APPOINTMENT_MINUTES = 60


def is_moving(row: dict[str, Any], current: datetime, parse: Callable[[str], datetime] = parse_iso) -> bool:
    """이동 중 = 출발했고 도착이 없고 약속 + 60분 전. 약속 시각을 모르면(옛 값) 이동 중으로 봄"""
    if not row.get("departed_at") or row.get("arrived_at"):
        return False
    if not row.get("trip_appointment_at"):
        return True
    try:
        appointment = ms(parse(row["trip_appointment_at"]))
    except ValueError:
        return False  # JS: Invalid Date와의 비교는 false
    return ms(current) < appointment + MOVING_UNTIL_AFTER_APPOINTMENT_MINUTES * 60_000


def stage_of(status: str) -> str:
    """서버 6단계 → 화면 3단계 + 알람 없음. 모르는 값은 RANG — 기상 완료로 잘못 보이지 않게"""
    if status == "SCHEDULED":
        return "SCHEDULED"
    if status == "CONFIRMED":
        return "WOKE"
    if status == "NO_ALARM":
        return "NO_ALARM"
    return "RANG"


def wake_phase_of(
    row: dict[str, Any], current: datetime, parse: Callable[[str], datetime] = parse_iso
) -> str:
    """'준비 중'은 준비 시작 체크가 있을 때만"""
    if row.get("arrived_at"):
        return "ARRIVED"
    if row.get("departed_at"):
        return "MOVING" if is_moving(row, current, parse) else "DEPARTED"
    if row.get("prepare_started_at"):
        return "PREPARING"
    stage = stage_of(row.get("wake_status"))
    if stage == "WOKE":
        return "WOKE"
    if stage == "RANG":
        return "RINGING" if row.get("wake_status") == "RINGING" else "RANG"
    if stage == "SCHEDULED":
        return "SCHEDULED"
    return "PREP_SCHEDULED" if row.get("trip_visible") and row.get("prepare_alarm_at") else "NO_ALARM"
