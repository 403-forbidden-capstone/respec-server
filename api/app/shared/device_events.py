"""본 레포 supabase/functions/_shared/device-events.ts의 서버판 (기준 9b83edcd) — 폰 네이티브가 앱을 열지 않고 올리는 기록 (alarm-events-device의 본문)

인증은 호출하는 쪽(기기 키, briefing_device.device_user)이 하고, 여기는 키 주인의 user_id만 받음 (서버 키로 쓰므로 모든 쿼리에 user_id 조건)
· alarm_events: client_event_id 유일 + 충돌 무시. 그 알람이 키 주인 것이 아니면 건너뜀
· 받는 조합은 폰이 실제로 보내는 것만 (device_event_allowed). 나머지는 조용히 건너뜀(stored · skipped에 안 셈)
· wake: daily_records의 빈 칸만 채움 → 그 뒤에 이벤트. record_date는 폰 값을 안 쓰고 서버가 알람 기준일(DB private.wake_day와 같은 규칙)로 다시 계산 (G14)
· 정정(WAKE_CORRECTED)된 알람의 자동 확정은 거절 (G9)
원탭 → appointment_participants는 alarm_events INSERT 트리거가 함 — 여기서는 안 건드림
"""

import re
from datetime import datetime, timedelta
from typing import Any

from ..core.errors import AppError
from ..core.read import Reader
from .db import must
from .js import parse_iso, to_iso
from .supabase import Db
from .tz import local_date_key

# 폰이 이 길로 올릴 수 있는 종류 — 알림 버튼 · 울림 · 미루기 · 해제 · 자동 기상 확정
DEVICE_EVENT_TYPES = (
    "TRIGGERED",
    "SNOOZED",
    "ACKNOWLEDGED",
    "ARRIVAL_CONFIRMED",
    "DISMISSED",
    "WAKE_CONFIRMED",
)
_INPUT_SOURCES = ("BUTTON", "USAGE")
_RING_ALARM_TYPES = ("WAKE", "PREPARE", "DEPARTURE", "ARRIVE")  # 울리고 미루는 알람
_DISMISS_ALARM_TYPES = ("WAKE", "PREPARE", "DEPARTURE")  # 해제 기록을 올리는 알람
_MAX_EVENTS = 20
_DAY = re.compile(r"\A\d{4}-\d{2}-\d{2}\Z", re.ASCII)


def device_event_allowed(event_type: str, input_source: str, alarm_type: str) -> bool:
    """이 알람 종류 · 출처 조합을 폰이 보내는지 (키가 새도 이 밖의 기록은 못 만듦)"""
    if event_type == "WAKE_CONFIRMED":
        return alarm_type == "WAKE" and input_source == "USAGE"
    if event_type in ("TRIGGERED", "SNOOZED"):
        return input_source == "BUTTON" and alarm_type in _RING_ALARM_TYPES
    if event_type == "DISMISSED":
        return input_source == "BUTTON" and alarm_type in _DISMISS_ALARM_TYPES
    if event_type in ("ACKNOWLEDGED", "ARRIVAL_CONFIRMED"):
        return input_source == "BUTTON"
    return False


def _iso(value: datetime | None) -> str | None:
    return None if value is None else to_iso(value)


def _parse(raw: Any) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    root = Reader.root(raw)
    events: list[dict[str, Any]] = []
    for e in root.objects("events", max=_MAX_EVENTS) or []:
        alarm_id = e.uuid("alarm_id", required=True) or ""
        client_event_id = e.uuid("client_event_id", required=True) or ""
        event_type = e.one_of("event_type", DEVICE_EVENT_TYPES, required=True) or "ACKNOWLEDGED"
        event_at = _iso(e.date("event_at", required=True)) or ""
        sequence_no = e.int("sequence_no", min=1, max=1000)
        snooze_minutes = e.int("snooze_minutes", min=1, max=120)
        input_source = e.one_of("input_source", _INPUT_SOURCES, required=True) or "BUTTON"
        events.append(
            {
                "alarm_id": alarm_id,
                "client_event_id": client_event_id,
                "event_type": event_type,
                "event_at": event_at,
                "sequence_no": 1 if sequence_no is None else sequence_no,
                "snooze_minutes": snooze_minutes,
                "input_source": input_source,
            }
        )
    w = root.object("wake")
    wake = None
    if w is not None:
        wake = {
            "alarm_id": w.uuid("alarm_id", required=True) or "",
            "record_date": w.string("record_date", required=True, pattern=_DAY) or "",
            "wake_confirmed_at": _iso(w.date("wake_confirmed_at", required=True)) or "",
            "wake_reported_at": _iso(w.date("wake_reported_at")),
        }
    root.finish()
    if not events and not wake:
        raise AppError("VALIDATION_FAILED", "올릴 기록이 없어요")
    return events, wake


async def record_device_events(service: Db, user_id: str, raw: Any) -> dict[str, Any]:
    """키 주인(user_id)의 기록을 씀. 같은 요청을 다시 보내도 같은 결과 (번호 충돌 무시 · 빈 칸만 채움)"""
    events, wake = _parse(raw)
    ids = list(dict.fromkeys([*[e["alarm_id"] for e in events], *([wake["alarm_id"]] if wake else [])]))
    found = must(
        "device alarms",
        await service.from_("alarms")
        .select("alarm_id, alarm_type, scheduled_at")
        .eq("user_id", user_id)
        .in_("alarm_id", ids),
    )
    alarms = {a["alarm_id"]: a for a in found}
    mine = {alarm_id: a["alarm_type"] for alarm_id, a in alarms.items()}

    # 정정된 알람 — 자동 확정(USAGE)이 들어올 알람만 조회
    wanted = [
        *[e["alarm_id"] for e in events if e["event_type"] == "WAKE_CONFIRMED"],
        *([wake["alarm_id"]] if wake else []),
    ]
    confirm_ids = [x for x in dict.fromkeys(wanted) if mine.get(x) == "WAKE"]
    corrections: list[dict[str, Any]] = []
    if confirm_ids:
        corrections = must(
            "device corrections",
            await service.from_("alarm_events")
            .select("alarm_id, event_at")
            .eq("user_id", user_id)
            .eq("event_type", "WAKE_CORRECTED")
            .in_("alarm_id", confirm_ids),
        )

    def corrected(alarm_id: str, confirmed_at: str) -> bool:
        return _is_corrected(corrections, alarm_id, confirmed_at)

    wake_recorded = False
    if (
        wake
        and mine.get(wake["alarm_id"]) == "WAKE"
        and not corrected(wake["alarm_id"], wake["wake_confirmed_at"])
    ):
        tz = await _user_time_zone(service, user_id)
        alarm_at = alarms.get(wake["alarm_id"], {}).get("scheduled_at")
        day = wake_day(alarm_at, wake["wake_confirmed_at"], tz)
        await _fill_daily_record(service, user_id, {**wake, "record_date": day})
        wake_recorded = True
    owned = [e for e in events if e["alarm_id"] in mine]
    allowed = [
        e for e in owned if device_event_allowed(e["event_type"], e["input_source"], mine[e["alarm_id"]])
    ]
    refused = [
        e for e in allowed if e["event_type"] == "WAKE_CONFIRMED" and corrected(e["alarm_id"], e["event_at"])
    ]
    rows = [{**e, "user_id": user_id} for e in allowed if e not in refused]
    if rows:
        must(
            "device events",
            await service.from_("alarm_events").upsert(
                rows, on_conflict="client_event_id", ignore_duplicates=True
            ),
        )
    return {
        "stored": len(rows),
        "skipped": len(events) - len(owned) + len(refused),
        "wake_recorded": wake_recorded,
    }


def _is_corrected(corrections: list[dict[str, Any]], alarm_id: str, confirmed_at: str) -> bool:
    """정정 시각이 확정 시각 이후 1일 안이면 그 확정은 정정된 것 (DB private.block_confirm_after_correction과 같음)"""
    at = parse_iso(confirmed_at)
    return any(
        c["alarm_id"] == alarm_id and at <= parse_iso(c["event_at"]) < at + timedelta(days=1)
        for c in corrections
    )


async def _user_time_zone(service: Db, user_id: str) -> str:
    row = must(
        "device profile",
        await service.from_("profiles").select("timezone").eq("user_id", user_id).maybe_single(),
    )
    return (row or {}).get("timezone") or "Asia/Seoul"


def wake_day(alarm_at: str | None, confirmed_at: str, time_zone: str) -> str:
    """기상 확인이 어느 '날'의 것인가 — DB private.wake_day와 같은 규칙. 알람 시각 6시간 전 ~ 18시간 뒤면 알람이 울린 날, 아니면 확인한 날. 날짜는 그 사람 시간대"""
    at = parse_iso(confirmed_at)
    base = at
    if alarm_at:
        alarm = parse_iso(alarm_at)
        if alarm - timedelta(hours=6) <= at < alarm + timedelta(hours=18):
            base = alarm
    return local_date_key(base, time_zone)


async def _fill_daily_record(service: Db, user_id: str, wake: dict[str, Any]) -> None:
    """그날 기록의 빈 칸만 채움 — 이미 있는 값은 덮지 않음 (앱 realWake.ts writeDailyRecord와 같음)"""

    async def read() -> dict[str, Any] | None:
        return must(
            "device daily record",
            await service.from_("daily_records")
            .select("wake_confirmed_at, wake_reported_at")
            .eq("user_id", user_id)
            .eq("record_date", wake["record_date"])
            .maybe_single(),
        )

    record = await read()
    if not record:
        inserted = await service.from_("daily_records").insert(
            {
                "user_id": user_id,
                "record_date": wake["record_date"],
                "wake_confirmed_at": wake["wake_confirmed_at"],
                "wake_reported_at": wake["wake_reported_at"],
                "data_source": "ALARM",
            }
        )
        if not inserted.error:
            return
        if inserted.error.get("code") != "23505":
            must("device daily record insert", inserted)
        record = await read()  # 그 사이 다른 곳이 만들었으면 그 줄을 다시 읽어 빈 칸만 채움
    record = record or {}
    patch: dict[str, Any] = {}
    if not record.get("wake_confirmed_at"):
        patch["wake_confirmed_at"] = wake["wake_confirmed_at"]
    if not record.get("wake_reported_at") and wake["wake_reported_at"]:
        patch["wake_reported_at"] = wake["wake_reported_at"]
    if not patch:
        return
    must(
        "device daily record update",
        await service.from_("daily_records")
        .update(patch)
        .eq("user_id", user_id)
        .eq("record_date", wake["record_date"]),
    )
