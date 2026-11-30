"""대화 시작 · 세션 시험의 시드 — 본 레포 `_shared/ai/voice.flow.test.ts`의 seed · seedTomorrow · seedNoAutoFacts와 같음"""

from datetime import datetime
from typing import Any

from app.shared import js
from tests.fake_db import FakeDb

ME = "u-me"
OTHER = "u-other"
NOW = "2026-10-29T20:30:00+09:00"
BODY = {"session_type": "BEFORE_SLEEP", "input_mode": "TEXT", "resume": True}


def at(iso: str) -> datetime:
    return js.parse_iso(iso)


def seed(now: str = NOW) -> FakeDb:
    """10/29 기상 08:12 폰 사용 · 07:45 위치 출발(앞 출발) · 08:40 위치 출발 · 10:00 수업 도착 10:07 위치(지각 아님)"""
    db = FakeDb()
    db.now = at(now)
    db.rows("profiles").append({"user_id": ME, "nickname": "지민", "timezone": "Asia/Seoul"})
    db.rows("daily_records").append(
        {
            "record_id": "r1",
            "user_id": ME,
            "record_date": "2026-10-29",
            "wake_confirmed_at": "2026-10-29T08:12:00+09:00",
        }
    )
    db.rows("alarm_events").append(
        {
            "event_id": 1,
            "alarm_id": "al-wake",
            "user_id": ME,
            "event_type": "WAKE_CONFIRMED",
            "event_at": "2026-10-29T08:12:00+09:00",
            "input_source": "USAGE",
        }
    )
    db.rows("appointments").append(
        {
            "appointment_id": "ap-class",
            "creator_id": ME,
            "title": "캡스톤 수업",
            "appointment_at": "2026-10-29T10:00:00+09:00",
            "dest_name": "공학관",
            "importance": "NORMAL",
            "recurrence_rule": None,
        }
    )
    db.rows("appointment_participants").append(
        participant(
            "pt-class",
            "ap-class",
            est_travel_minutes=30,
            departed_at="2026-10-29T08:40:00+09:00",
            departed_source="LOCATION",
            arrived_at="2026-10-29T10:07:00+09:00",
            arrived_source="LOCATION",
            is_late=False,
        )
    )
    db.rows("alarms").append(
        alarm("al-dep", "pt-class", "DEPARTURE", "2026-10-29T08:00:00+09:00", intensity="NORMAL")
    )
    for event_id, event_at in ((2, "2026-10-29T07:45:00+09:00"), (3, "2026-10-29T08:40:00+09:00")):
        db.rows("alarm_events").append(
            {
                "event_id": event_id,
                "alarm_id": "al-dep",
                "user_id": ME,
                "event_type": "ACKNOWLEDGED",
                "event_at": event_at,
                "input_source": "LOCATION",
            }
        )
    return db


def participant(participant_id: str, appointment_id: str, **over: Any) -> dict[str, Any]:
    return {
        "participant_id": participant_id,
        "appointment_id": appointment_id,
        "user_id": ME,
        "transport_type": "SUBWAY",
        "est_travel_minutes": 50,
        "departed_at": None,
        "departed_source": None,
        "arrived_at": None,
        "arrived_source": None,
        "is_late": None,
        "late_minutes": None,
        **over,
    }


def alarm(
    alarm_id: str, participant_id: str | None, alarm_type: str, scheduled_at: str, **over: Any
) -> dict[str, Any]:
    return {
        "alarm_id": alarm_id,
        "user_id": ME,
        "participant_id": participant_id,
        "routine_id": None,
        "alarm_type": alarm_type,
        "scheduled_at": scheduled_at,
        "intensity": "STRONG",
        "is_enabled": True,
        "time_source": "AUTO",
        **over,
    }


def seed_tomorrow(db: FakeDb) -> None:
    db.rows("appointments").append(
        {
            "appointment_id": "ap-t",
            "creator_id": ME,
            "title": "캡스톤 발표",
            "appointment_at": "2026-10-30T10:00:00+09:00",
            "dest_name": "강남역",
            "importance": "HIGH",
            "recurrence_rule": None,
        }
    )
    db.rows("appointment_participants").append(participant("pt-t", "ap-t"))
    db.rows("alarms").append(alarm("al-t", "pt-t", "WAKE", "2026-10-30T07:40:00+09:00"))


def seed_no_auto_facts(db: FakeDb) -> None:
    """읽어 줄 기록이 없는 날(기상 기록만 확정 입력) — 서버 질문이 첫 마디가 됨"""
    db.tables["alarm_events"] = []
    db.tables["appointment_participants"] = [
        p for p in db.rows("appointment_participants") if p["participant_id"] != "pt-class"
    ]
    db.tables["appointments"] = [a for a in db.rows("appointments") if a["appointment_id"] != "ap-class"]
    db.rows("alarm_events").append(
        {
            "event_id": 9,
            "alarm_id": "al-wake",
            "user_id": ME,
            "event_type": "WAKE_CONFIRMED",
            "event_at": "2026-10-29T08:12:00+09:00",
            "input_source": "BUTTON",
        }
    )


def deps_of(db: FakeDb, now: str = NOW, user_id: str = ME) -> dict[str, Any]:
    return {"userId": user_id, "userDb": db, "service": db, "now": lambda: at(now)}


def row_of(db: FakeDb, session_id: str) -> dict[str, Any]:
    return next(r for r in db.rows("conversation_sessions") if r["session_id"] == session_id)
