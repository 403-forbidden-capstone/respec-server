"""알람 조정 제안 적용 (본 레포 suggest-apply.test.ts 이식) — 당김 차이만큼 알람 옮기기(순수) · 적용 / 되돌리기 / 무시 / 고쳐 적용(가짜 DB)"""

import asyncio
import functools
from datetime import UTC, datetime, timedelta

import pytest

from app.core.errors import AppError
from app.core.read import Reader
from app.shared.js import parse_iso, to_iso
from app.shared.suggest_apply import ApplyCtx, read_apply_request, run_suggest_apply, shift_for_advance

from ..fake_db import FakeDb


def async_test(fn):
    @functools.wraps(fn)
    def wrapper():
        asyncio.run(fn())

    return wrapper


def kst(day: int, h: int, m: int) -> str:
    """5월 day일 한국 시각 h:m"""
    return to_iso(datetime(2025, 5, day, tzinfo=UTC) + timedelta(hours=h - 9, minutes=m))


def hm(iso: str) -> str:
    return (parse_iso(iso) + timedelta(hours=9)).strftime("%H:%M")


def alarm(id_: str, kind: str, at: str, **over):
    return {
        "alarm_id": id_, "participant_id": "pt", "user_id": "u1", "alarm_type": kind, "scheduled_at": at,
        "intensity": "NORMAL", "voice_tone": "NEUTRAL", "sound_key": "theme_default", "vibration": None,
        "is_enabled": True, "snooze_limit": 3, "time_source": "AUTO", "intensity_source": "AUTO",
        "recurrence_rule": None, **over,
    }  # fmt: skip


def day(d: int, wake: tuple[int, int], prep: tuple[int, int], **over):
    """9시 수업: 출발 8:25(이동 30 · 여유 5), 준비 시간 60 → 기상 7:25, 준비 전 활동 20 → 준비 7:45"""
    return [
        alarm(f"w{d}", "WAKE", kst(d, *wake)),
        alarm(f"p{d}", "PREPARE", kst(d, *prep), **over),
        alarm(f"d{d}", "DEPARTURE", kst(d, 8, 25)),
    ]


def moved(rows) -> list[str]:
    return [f"{x['alarm_id']} {hm(x['scheduled_at'])}" for x in rows]


def test_당김_차이만큼_옮김():
    assert moved(shift_for_advance(day(23, (7, 25), (7, 45)), 0, 10, 60)) == ["p23 07:35"]
    assert moved(shift_for_advance(day(23, (7, 25), (7, 35)), 10, 25, 60)) == ["w23 07:20", "p23 07:20"]
    assert moved(shift_for_advance(day(23, (7, 20), (7, 20)), 25, 0, 60)) == ["w23 07:25", "p23 07:45"]


def test_직접_고른_알람은_두고_준비는_기상보다_앞서지_않음():
    assert shift_for_advance(day(23, (7, 25), (7, 45), time_source="MANUAL"), 0, 10, 60) == []
    assert shift_for_advance(day(23, (7, 25), (7, 45)), 10, 10, 60) == []
    manual = [
        alarm("w", "WAKE", kst(23, 7, 40), time_source="MANUAL"),
        alarm("p", "PREPARE", kst(23, 7, 45)),
        alarm("d", "DEPARTURE", kst(23, 8, 25)),
    ]
    assert moved(shift_for_advance(manual, 0, 10, 60)) == ["p 07:40"]
    no_wake = [alarm("p", "PREPARE", kst(23, 8, 0)), alarm("d", "DEPARTURE", kst(23, 8, 25))]
    assert moved(shift_for_advance(no_wake, 0, 10, 15)) == ["p 07:50"]


def test_요청_검사():
    sid = "11111111-1111-4111-8111-111111111111"
    root = Reader.root({"suggestion_id": sid, "action": "EDIT", "minutes": 5})
    assert read_apply_request(root) == {"suggestion_id": sid, "action": "EDIT", "minutes": 5}
    for body, paths in (
        ({}, ["suggestion_id", "action"]),
        ({"suggestion_id": sid, "action": "GO"}, ["action"]),
        ({"suggestion_id": sid, "action": "EDIT"}, ["minutes"]),
        ({"suggestion_id": sid, "action": "APPLY", "minutes": 121}, ["minutes"]),
    ):
        root = Reader.root(body)
        read_apply_request(root)
        assert [i["path"] for i in root.issues] == paths, body


def seed(status: str = "PENDING") -> FakeDb:
    """묶음 S: 22일(지난 회차) · 23일(제안 대상) · 24일 · 25일(이번만 지움) — 지금 22일 20:00"""
    db = FakeDb()
    db.rows("alarm_suggestions").append(
        {"suggestion_id": "s1", "user_id": "u1", "target_alarm_id": "p23", "suggestion_type": "PREPARE_ADVANCE",
         "status": status, "current_value": "0", "suggested_value": "10", "result_value": None, "responded_at": None}
    )  # fmt: skip
    db.rows("profiles").append({"user_id": "u1", "timezone": "Asia/Seoul"})
    for d in (22, 23, 24, 25):
        db.rows("appointments").append(
            {"appointment_id": f"a{d}", "series_id": "S", "appointment_at": kst(d, 9, 0), "title": "수업",
             "dest_name": "세종대학교", "exception_kind": "CANCELED" if d == 25 else None}
        )  # fmt: skip
        db.rows("appointment_participants").append(
            {"participant_id": f"pt{d}", "appointment_id": f"a{d}", "user_id": "u1", "prepare_minutes": 60,
             "prepare_advance_minutes": 0, "est_travel_minutes": 30}
        )  # fmt: skip
        for a in day(d, (7, 25), (7, 45)):
            db.rows("alarms").append({**a, "participant_id": f"pt{d}"})
    return db


def ctx_of(db: FakeDb) -> ApplyCtx:
    return ApplyCtx(db=db, write=db, user_id="u1", now=parse_iso(kst(22, 20, 0)))


def prep_of(db: FakeDb, d: int) -> str:
    return hm(next(a for a in db.rows("alarms") if a["alarm_id"] == f"p{d}")["scheduled_at"])


def advance_of(db: FakeDb, d: int) -> int:
    return next(p for p in db.rows("appointment_participants") if p["participant_id"] == f"pt{d}")[
        "prepare_advance_minutes"
    ]


@async_test
async def test_적용은_이번과_이후_회차_되돌리면_원래대로():
    db = seed()
    done = await run_suggest_apply(ctx_of(db), {"suggestion_id": "s1", "action": "APPLY"})
    assert [prep_of(db, d) for d in (22, 23, 24, 25)] == ["07:45", "07:35", "07:35", "07:45"]
    assert [advance_of(db, d) for d in (22, 23, 24, 25)] == [0, 10, 10, 0]
    assert (done["status"], done["advance"]) == ("APPLIED", 10)
    assert sorted(f"{p['alarmId']} {p['type']}" for p in done["ring_packages"]) == [
        "p23 PREPARE",
        "p24 PREPARE",
    ]
    assert sorted(done["moved_alarm_ids"]) == ["p23", "p24"]
    row = db.rows("alarm_suggestions")[0]
    assert (row["status"], row["result_value"]) == ("APPLIED", "10")

    back = await run_suggest_apply(ctx_of(db), {"suggestion_id": "s1", "action": "REVERT"})
    assert [prep_of(db, 23), prep_of(db, 24)] == ["07:45", "07:45"]
    assert [advance_of(db, 23), advance_of(db, 24)] == [0, 0]
    assert back["status"] == "PENDING"  # D23 A — 대기로
    assert row["result_value"] is None and row["responded_at"] is None


@async_test
async def test_고쳐_적용과_무시():
    db = seed()
    done = await run_suggest_apply(ctx_of(db), {"suggestion_id": "s1", "action": "EDIT", "minutes": 5})
    assert (prep_of(db, 23), advance_of(db, 23), done["status"]) == ("07:40", 5, "EDITED")
    assert db.rows("alarm_suggestions")[0]["result_value"] == "5"
    db = seed()
    done = await run_suggest_apply(ctx_of(db), {"suggestion_id": "s1", "action": "IGNORE"})
    assert (prep_of(db, 23), advance_of(db, 23), done["status"], done["advance"]) == (
        "07:45",
        0,
        "IGNORED",
        None,
    )


@async_test
async def test_상태_종류_없는_제안():
    other = seed()
    other.rows("alarm_suggestions")[0]["suggestion_type"] = "SOUND"
    for db, ask, code in (
        (seed("APPLIED"), {"suggestion_id": "s1", "action": "APPLY"}, "CONFLICT"),
        (seed(), {"suggestion_id": "s1", "action": "REVERT"}, "CONFLICT"),
        (seed(), {"suggestion_id": "nope", "action": "APPLY"}, "NOT_FOUND"),
        (other, {"suggestion_id": "s1", "action": "APPLY"}, "UNPROCESSABLE"),
    ):
        with pytest.raises(AppError) as caught:
            await run_suggest_apply(ctx_of(db), ask)
        assert caught.value.code == code
