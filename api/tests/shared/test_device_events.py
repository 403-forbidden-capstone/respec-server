"""폰 네이티브가 앱 없이 올리는 기록 (본 레포 device-events.test.ts 이식) — 번호 충돌 무시 · 남의 알람 건너뜀 · 빈 칸만 채움 · 기록일 · 정정"""

import asyncio
import functools

import pytest

from app.core.errors import AppError
from app.shared.device_events import device_event_allowed, record_device_events, wake_day
from app.shared.supabase import Result

from ..fake_db import FakeDb

A = "11111111-1111-4111-8111-111111111111"
B = "22222222-2222-4222-8222-222222222222"
MINE = "00000000-0000-4000-8000-0000000000a1"
WAKE = "00000000-0000-4000-8000-0000000000a2"
OTHERS = "00000000-0000-4000-8000-0000000000b1"
E1 = "4b7f478f-5a2a-542a-92dc-9be071c05742"
E2 = "9070d2b1-d569-5c26-acb3-e2e41be9c886"
E3 = "7b7f478f-5a2a-542a-92dc-9be071c05745"


def async_test(fn):
    @functools.wraps(fn)
    def wrapper():
        asyncio.run(fn())

    return wrapper


def seed() -> FakeDb:
    db = FakeDb()
    for user in (A, B):
        db.rows("profiles").append({"user_id": user, "timezone": "Asia/Seoul"})
    for alarm_id, user, kind in ((MINE, A, "DEPARTURE"), (WAKE, A, "WAKE"), (OTHERS, B, "DEPARTURE")):
        db.rows("alarms").append(
            {"alarm_id": alarm_id, "user_id": user, "alarm_type": kind, "is_enabled": True}
        )
    return db


def tap(**over):
    return {
        "alarm_id": MINE,
        "client_event_id": E1,
        "event_type": "ACKNOWLEDGED",
        "event_at": "2026-11-19T07:25:00.000Z",
        "sequence_no": 1,
        "input_source": "BUTTON",
        **over,
    }


def wake_of(**over):
    return {
        "alarm_id": WAKE,
        "record_date": "2026-11-19",
        "wake_confirmed_at": "2026-11-19T06:31:30.000Z",
        "wake_reported_at": "2026-11-19T06:30:00.000Z",
        **over,
    }


def confirm(event_id: str, at: str, **over):
    return tap(
        alarm_id=WAKE,
        event_type="WAKE_CONFIRMED",
        client_event_id=event_id,
        event_at=at,
        input_source="USAGE",
        **over,
    )


@async_test
async def test_버튼_기록은_키_주인으로_같은_번호는_한_줄():
    db = seed()
    assert await record_device_events(db, A, {"events": [tap()]}) == {
        "stored": 1,
        "skipped": 0,
        "wake_recorded": False,
    }
    await record_device_events(db, A, {"events": [tap()]})
    [row] = db.rows("alarm_events")
    assert (row["user_id"], row["client_event_id"], row["input_source"]) == (A, E1, "BUTTON")


@async_test
async def test_남의_알람과_없는_알람은_건너뜀():
    db = seed()
    events = [tap(alarm_id=OTHERS), tap(alarm_id="00000000-0000-4000-8000-0000000000ff", client_event_id=E2)]
    out = await record_device_events(db, A, {"events": events})
    assert out == {"stored": 0, "skipped": 2, "wake_recorded": False}
    assert db.rows("alarm_events") == []


@async_test
async def test_자동_기상_확정은_하루_기록의_빈_칸_먼저_이벤트는_뒤():
    db = seed()
    wake = wake_of()
    event = confirm(E2, wake["wake_confirmed_at"])
    out = await record_device_events(db, A, {"events": [event], "wake": wake})
    assert out == {"stored": 1, "skipped": 0, "wake_recorded": True}
    assert db.calls.index("upsert alarm_events") > db.calls.index("insert daily_records")
    [record] = db.rows("daily_records")
    assert record["wake_confirmed_at"] == wake["wake_confirmed_at"]
    assert record["wake_reported_at"] == wake["wake_reported_at"]
    assert record["data_source"] == "ALARM"
    later = {**wake, "wake_confirmed_at": "2026-11-19T06:50:00.000Z"}
    await record_device_events(db, A, {"events": [event], "wake": later})
    assert len(db.rows("daily_records")) == 1 and len(db.rows("alarm_events")) == 1
    assert db.rows("daily_records")[0]["wake_confirmed_at"] == wake["wake_confirmed_at"]


@async_test
async def test_앱이_먼저_쓴_값은_안_덮고_빈_칸만():
    db = seed()
    db.rows("daily_records").append(
        {
            "user_id": A,
            "record_date": "2026-11-19",
            "wake_confirmed_at": "2026-11-19T06:31:00.000Z",
            "wake_reported_at": None,
            "data_source": "ALARM",
        }
    )
    db.rows("alarm_events").append(
        {"user_id": A, "alarm_id": WAKE, "client_event_id": E2, "event_type": "WAKE_CONFIRMED",
         "event_at": "2026-11-19T06:31:00.000Z", "input_source": "USAGE"}
    )  # fmt: skip
    wake = wake_of(wake_confirmed_at="2026-11-19T06:35:00.000Z")
    await record_device_events(db, A, {"events": [confirm(E2, wake["wake_confirmed_at"])], "wake": wake})
    assert len(db.rows("alarm_events")) == 1
    assert db.rows("alarm_events")[0]["event_at"] == "2026-11-19T06:31:00.000Z"
    assert db.rows("daily_records")[0]["wake_confirmed_at"] == "2026-11-19T06:31:00.000Z"
    assert db.rows("daily_records")[0]["wake_reported_at"] == wake["wake_reported_at"]


@async_test
async def test_남의_알람이나_WAKE가_아닌_알람의_wake는_안_씀():
    for alarm_id in (OTHERS, MINE):
        db = seed()
        out = await record_device_events(db, A, {"wake": wake_of(alarm_id=alarm_id)})
        assert out["wake_recorded"] is False and db.rows("daily_records") == []


@async_test
async def test_모양이_틀리면_400_아무것도_안_씀():
    db = seed()
    for body in (
        {"events": [tap(event_type="SNOOZE")]},
        {"events": [tap(client_event_id="abc")]},
        {"events": [tap(event_at="내일 아침")]},
        {"events": [tap(input_source="LOCATION")]},
        {"wake": wake_of(record_date="11/19")},
        {},
        {"events": [tap() for _ in range(21)]},
        [1],
    ):
        with pytest.raises(AppError) as caught:
            await record_device_events(db, A, body)
        assert caught.value.code == "VALIDATION_FAILED", body
    assert db.rows("alarm_events") == []


def test_받는_조합():
    ok = [
        ("WAKE_CONFIRMED", "USAGE", "WAKE"),
        ("DISMISSED", "BUTTON", "WAKE"),
        ("DISMISSED", "BUTTON", "PREPARE"),
        ("DISMISSED", "BUTTON", "DEPARTURE"),
        ("ACKNOWLEDGED", "BUTTON", "PREPARE"),
        ("ARRIVAL_CONFIRMED", "BUTTON", "ARRIVE"),
        *[
            (t, "BUTTON", k)
            for t in ("TRIGGERED", "SNOOZED")
            for k in ("WAKE", "PREPARE", "DEPARTURE", "ARRIVE")
        ],
    ]
    refused = [
        ("WAKE_CONFIRMED", "BUTTON", "WAKE"),
        ("WAKE_CONFIRMED", "USAGE", "DEPARTURE"),
        ("DISMISSED", "BUTTON", "ARRIVE"),
        ("DISMISSED", "BUTTON", "ROUTINE"),
        ("DISMISSED", "USAGE", "WAKE"),
        ("ACKNOWLEDGED", "USAGE", "PREPARE"),
        ("TRIGGERED", "BUTTON", "ROUTINE"),
        ("SNOOZED", "USAGE", "WAKE"),
        ("SNOOZED", "LOCATION", "WAKE"),
        ("WAKE_CORRECTED", "BUTTON", "WAKE"),
    ]
    assert all(device_event_allowed(*c) for c in ok)
    assert not any(device_event_allowed(*c) for c in refused)


@async_test
async def test_안_받는_조합은_개수에_안_셈_snooze는_보낸_것만():
    db = seed()
    events = [
        tap(snooze_minutes=5),
        tap(client_event_id=E2, event_type="WAKE_CONFIRMED", alarm_id=WAKE),
        tap(client_event_id=E3, event_type="DISMISSED", input_source="USAGE"),
    ]
    out = await record_device_events(db, A, {"events": events})
    assert out == {"stored": 1, "skipped": 0, "wake_recorded": False}
    [row] = db.rows("alarm_events")
    assert row["snooze_minutes"] == 5 and row["sequence_no"] == 1


class _Racing:
    """첫 읽기는 빈 값, 첫 쓰기는 23505 — 그 사이 다른 곳이 하루 기록을 만든 상황"""

    def __init__(self, db: FakeDb) -> None:
        self.db, self.selects = db, 0

    def from_(self, table: str):
        query = self.db.from_(table)
        if table != "daily_records":
            return query
        outer = self

        class _Q:
            def select(self, *args, **kwargs):
                outer.selects += 1
                if outer.selects == 1:
                    return _Answer(Result(data=None))
                return query.select(*args, **kwargs)

            def insert(self, _rows):
                return _Answer(Result(error={"code": "23505", "message": "duplicate key"}))

            def __getattr__(self, name):
                return getattr(query, name)

        return _Q()


class _Answer:
    def __init__(self, result: Result) -> None:
        self.result = result

    def __getattr__(self, _name):
        return lambda *a, **k: self

    def __await__(self):
        async def run():
            return self.result

        return run().__await__()


@async_test
async def test_하루_기록_만들기가_겹치면_다시_읽어_빈_칸만():
    db = seed()
    db.rows("daily_records").append(
        {"user_id": A, "record_date": "2026-11-19", "wake_confirmed_at": None,
         "wake_reported_at": "2026-11-19T06:20:00.000Z", "data_source": "ALARM"}
    )  # fmt: skip
    wake = wake_of(wake_confirmed_at="2026-11-19T06:31:00.000Z")
    out = await record_device_events(_Racing(db), A, {"wake": wake})
    assert out["wake_recorded"]
    [row] = db.rows("daily_records")
    assert row["wake_confirmed_at"] == wake["wake_confirmed_at"]
    assert row["wake_reported_at"] == "2026-11-19T06:20:00.000Z"


def test_기록일_알람_6시간_전부터_18시간_뒤까지는_알람이_울린_날():
    alarm = "2026-11-19T14:50:00.000Z"  # 한국 11/19 23:50
    assert wake_day(alarm, "2026-11-19T15:10:00.000Z", "Asia/Seoul") == "2026-11-19"
    assert wake_day(alarm, "2026-11-19T08:50:00.000Z", "Asia/Seoul") == "2026-11-19"  # 6시간 전(포함)
    assert wake_day(alarm, "2026-11-20T08:50:00.000Z", "Asia/Seoul") == "2026-11-20"  # 18시간 뒤(제외)
    assert wake_day(alarm, "2026-11-20T23:00:00.000Z", "Asia/Seoul") == "2026-11-21"
    assert wake_day(None, "2026-11-19T15:10:00.000Z", "Asia/Seoul") == "2026-11-20"
    assert wake_day(alarm, "2026-11-19T15:10:00.000Z", "America/New_York") == "2026-11-19"
    # DB가 돌려주는 모양(+00:00)도 같게
    assert wake_day("2026-11-19T14:50:00+00:00", "2026-11-19T15:10:00.000Z", "Asia/Seoul") == "2026-11-19"


@async_test
async def test_폰의_record_date는_무시하고_사람_시간대의_알람_기준일():
    db = seed()
    db.rows("profiles")[0]["timezone"] = "America/New_York"
    next(a for a in db.rows("alarms") if a["alarm_id"] == WAKE)["scheduled_at"] = "2026-11-20T04:00:00+00:00"
    wake = {"alarm_id": WAKE, "record_date": "2026-11-20", "wake_confirmed_at": "2026-11-20T05:30:00.000Z"}
    await record_device_events(db, A, {"wake": wake})
    [row] = db.rows("daily_records")
    assert row["record_date"] == "2026-11-19" and row["wake_reported_at"] is None


@async_test
async def test_정정된_알람의_자동_확정은_거절_1일_뒤와_남의_정정은_통과():
    at = "2026-11-19T06:31:30.000Z"

    def corrected_by(user: str) -> FakeDb:
        db = seed()
        db.rows("alarm_events").append(
            {"user_id": user, "alarm_id": WAKE, "client_event_id": E3, "event_type": "WAKE_CORRECTED",
             "event_at": "2026-11-19T06:40:00+00:00", "input_source": "BUTTON"}
        )  # fmt: skip
        return db

    db = corrected_by(A)
    out = await record_device_events(db, A, {"events": [confirm(E2, at)], "wake": wake_of()})
    assert out == {"stored": 0, "skipped": 1, "wake_recorded": False}
    assert db.rows("daily_records") == [] and len(db.rows("alarm_events")) == 1
    assert (await record_device_events(db, A, {"events": [confirm(E2, "2026-11-19T06:55:00.000Z")]}))[
        "stored"
    ] == 1
    assert (await record_device_events(db, A, {"events": [confirm(E1, "2026-11-20T06:31:00.000Z")]}))[
        "stored"
    ] == 1
    assert (await record_device_events(corrected_by(B), A, {"events": [confirm(E2, at)]}))["stored"] == 1
