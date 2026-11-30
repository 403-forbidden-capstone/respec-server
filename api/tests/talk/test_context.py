"""context.py · context_core.py — 본 레포 `context-core.test.ts`의 사실(factsOf) 사례와 DB 읽기(readContextRows) — 대조 자료가 안 부르는 것"""

import asyncio
from typing import Any

import pytest

from app.core.errors import AppError
from app.talk.context import PARTICIPANT_COLUMNS, read_context_rows, read_joined_groups, seoul_iso
from app.talk.context_core import facts_of, is_response
from app.talk.view import view_facts

from .session_seed import ME, NOW, at, deps_of, seed, seed_tomorrow


def _join(participant_id: str, **over: Any) -> dict[str, Any]:
    return {
        "participant_id": participant_id,
        "appointment_id": f"ap-{participant_id}",
        "user_id": "me",
        "transport_type": "TRANSIT",
        "est_travel_minutes": 30,
        "departed_at": None,
        "departed_source": None,
        "arrived_at": None,
        "arrived_source": None,
        "is_late": None,
        "late_minutes": None,
        "appointment": {
            "appointment_id": f"ap-{participant_id}",
            "title": "자료구조",
            "appointment_at": "2026-10-29T10:00:00+09:00",
            "dest_name": "공학관",
            "importance": "NORMAL",
            "recurrence_rule": None,
        },
        **over,
    }


def _facts(participants: list, wake: Any = None, earlier: list | None = None) -> dict[str, Any]:
    return facts_of(
        {
            "review": "2026-10-29",
            "apptRefOf": lambda pid: "a1" if pid == "p1" else None,
            "participants": participants,
            "wake": wake,
            "earlier": earlier or [],
        }
    )


def test_지각은_is_late가_True일_때만() -> None:
    arrived = {"arrived_at": "2026-10-29T10:20:00+09:00", "arrived_source": "LOCATION"}
    none = _facts([_join("p1", **arrived, is_late=None)])
    assert [f["kind"] for f in none["facts"]] == ["ARRIVE"]
    assert "지각" not in view_facts({"today": {"facts": none["facts"]}})
    assert [f["kind"] for f in _facts([_join("p1", **arrived, is_late=False)])["facts"]] == ["ARRIVE"]
    late = _facts([_join("p1", **arrived, is_late=True, late_minutes=14)])["facts"]
    assert [(f["id"], f["kind"], f["minutes"], f["appointment_ref"], f["text"]) for f in late] == [
        ("f1", "ARRIVE", None, "a1", "도착 10:20"),
        ("f2", "LATE", 14, "a1", "자료구조 14분 지각"),
    ]
    unknown = _facts([_join("p1", **arrived, is_late=True)])["facts"]
    assert unknown[1]["text"] == "자료구조 지각" and unknown[1]["minutes"] is None


def test_자동은_확인_안_됨_원탭_직접은_확인됨() -> None:
    facts = _facts(
        [
            _join(
                "p1",
                departed_at="2026-10-29T09:20:00+09:00",
                departed_source="LOCATION",
                arrived_at="2026-10-29T09:58:00+09:00",
                arrived_source="BUTTON",
            )
        ],
        {"confirmed_at": "2026-10-29T08:12:00+09:00", "input_source": "USAGE"},
    )["facts"]
    assert [(f["kind"], f["time"], f["source"], f["confirmed"]) for f in facts] == [
        ("WAKE", "08:12", "AUTO", False),
        ("DEPART", "09:20", "AUTO", False),
        ("ARRIVE", "09:58", "ONE_TAP", True),
    ]
    for source in ("MANUAL", None):
        wake = _facts([], {"confirmed_at": "2026-10-29T07:00:00+09:00", "input_source": source})["facts"][0]
        assert (wake["source"], wake["confirmed"]) == ("MANUAL", True)
    one_tap = _facts([_join("p1", departed_at="2026-10-29T09:20:00+09:00", departed_source=None)])["facts"][0]
    assert (one_tap["source"], one_tap["confirmed"]) == ("ONE_TAP", True)
    assert [is_response(s) for s in ("BUTTON", "LOCATION", "MANUAL")] == [True, False, True]


def test_앞_출발은_시각_자리에_끼고_돌아볼_날_내_약속만() -> None:
    found = _facts(
        [_join("p1", departed_at="2026-10-29T08:40:00+09:00", departed_source="LOCATION")],
        {"confirmed_at": "2026-10-29T08:12:00+09:00", "input_source": "USAGE"},
        [
            {"participantId": "p1", "at": "2026-10-29T07:45:00+09:00"},
            {"participantId": "pX", "at": "2026-10-29T06:00:00+09:00"},
        ],
    )
    assert [
        (f["id"], f["kind"], f["time"], f["text"], f.get("earlier", False), f["appointment_ref"])
        for f in found["facts"]
    ] == [
        ("f1", "DEPART", "07:45", "잠깐 나갔다 들어옴", True, "a1"),
        ("f2", "WAKE", "08:12", "기상 확인 08:12", False, None),
        ("f3", "DEPART", "08:40", "출발 08:40", False, "a1"),
    ]
    assert found["refs"]["f1"] == {
        "kind": "DEPART",
        "participant_id": "p1",
        "earlier_at": "2026-10-29T07:45:00+09:00",
    }
    assert found["refs"]["f2"] == {"kind": "WAKE", "record_date": "2026-10-29"}


class _Recording:
    """부른 쿼리 체인을 적음 — Edge와 같은 칸 · 조건 · 순서인지"""

    def __init__(self, db) -> None:
        self.db = db
        self.chains: list[list[Any]] = []

    def from_(self, table: str):
        query = self.db.from_(table)
        chain: list[Any] = [table]
        self.chains.append(chain)

        class Proxy:
            def __getattr__(_self, name: str):
                def call(*args: Any, **kwargs: Any):
                    chain.append((name, *args, *kwargs.items()))
                    getattr(query, name)(*args, **kwargs)
                    return _self

                return call

            def __await__(_self):
                return query.__await__()

        return Proxy()


def test_읽는_쿼리의_칸_조건_순서() -> None:
    db = seed()
    seed_tomorrow(db)
    recording = _Recording(db)
    rows = asyncio.run(read_context_rows({"userId": ME, "userDb": recording}, at(NOW)))
    mine = ("eq", "user_id", ME)
    day = [("gte", "event_at", "2026-10-29T00:00:00+09:00"), ("lt", "event_at", "2026-10-30T00:00:00+09:00")]
    columns = (
        "alarm_id, participant_id, routine_id, alarm_type, scheduled_at, intensity, is_enabled, time_source"
    )
    assert recording.chains == [
        ["profiles", ("select", "timezone, nickname"), mine, ("maybe_single",)],
        [
            "daily_records",
            ("select", "record_date, wake_confirmed_at"),
            mine,
            ("eq", "record_date", "2026-10-29"),
        ],
        [
            "appointment_participants",
            ("select", PARTICIPANT_COLUMNS),
            mine,
            ("gte", "appointments.appointment_at", "2026-10-29T00:00:00+09:00"),
            ("lt", "appointments.appointment_at", "2026-11-07T00:00:00+09:00"),
        ],
        [
            "alarm_events",
            ("select", "event_at, input_source"),
            mine,
            ("eq", "event_type", "WAKE_CONFIRMED"),
            *day,
            ("order", "event_at", ("ascending", True)),
        ],
        [
            "alarm_events",
            (
                "select",
                "event_at, alarms(alarm_type, participant_id, appointment_participants(departed_at, departed_source))",
            ),
            mine,
            ("eq", "event_type", "ACKNOWLEDGED"),
            ("eq", "input_source", "LOCATION"),
            *day,
        ],
        [
            "todos",
            ("select", "todo_id, appointment_id, title, todo_type, due_date, is_done"),
            mine,
            ("eq", "is_done", False),
        ],
        [
            "group_members",
            ("select", "group_id, groups(group_name)"),
            mine,
            ("eq", "invite_status", "JOINED"),
        ],
        ["alarms", ("select", columns), mine, ("in_", "participant_id", ["pt-t"])],
        [
            "alarms",
            ("select", columns),
            mine,
            ("is_", "participant_id", None),
            ("is_", "routine_id", None),
            ("eq", "alarm_type", "WAKE"),
            ("gt", "scheduled_at", NOW),
            ("lt", "scheduled_at", "2026-11-07T00:00:00+09:00"),
        ],
    ]
    assert rows["dayStart"] == "2026-10-29T04:00:00+09:00"
    assert rows["days"] == {
        "review": "2026-10-29",
        "morning": "2026-10-30",
        "tz": "Asia/Seoul",
        "tzSupported": True,
    }
    data = rows["input"]
    assert data["now"] == rows["nowIso"] == NOW
    assert data["wake"] == {"confirmed_at": "2026-10-29T08:12:00+09:00", "input_source": "USAGE"}
    assert [p["participant_id"] for p in data["participants"]] == ["pt-class", "pt-t"]
    assert all("appointments" not in p and p["appointment"]["title"] for p in data["participants"])
    assert [a["alarm_id"] for a in data["alarms"]] == ["al-t"]


def test_프로필_기록이_없고_다른_시간대() -> None:
    db = seed()
    db.tables["profiles"] = [{"user_id": ME, "nickname": None, "timezone": "America/New_York"}]
    db.tables["daily_records"] = []
    db.tables["alarm_events"] = []
    rows = asyncio.run(read_context_rows(deps_of(db), at(NOW)))
    assert rows["days"]["tzSupported"] is False
    assert rows["input"]["wake"] is None and rows["input"]["nickname"] is None


def test_읽기_실패는_그_표의_오류() -> None:
    db = seed()
    db.fail_on = [{"table": "todos", "op": "select"}]
    with pytest.raises(AppError) as error:
        asyncio.run(read_context_rows(deps_of(db), at(NOW)))
    assert error.value.code == "INTERNAL"


def test_가입한_그룹() -> None:
    db = seed()
    for group_id, status, groups in (
        ("g1", "JOINED", {"group_name": " 캡스톤팀 "}),
        ("g2", "JOINED", None),
        ("g3", "INVITED", {"group_name": "초대만"}),
    ):
        db.rows("group_members").append(
            {"group_id": group_id, "user_id": ME, "invite_status": status, "groups": groups}
        )
    assert asyncio.run(read_joined_groups(db, ME)) == [{"id": "g1", "name": "캡스톤팀"}]


def test_서울_ISO() -> None:
    assert seoul_iso(at("2026-10-29T15:20:00.999Z")) == "2026-10-30T00:20:00+09:00"
