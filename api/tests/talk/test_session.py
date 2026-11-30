"""session.py — 본 레포 `_shared/ai/session.ts`의 DB 함수 (대조 자료가 안 부르는 것). 가짜 DB"""

import asyncio
import copy
import logging
from typing import Any

import pytest

from app.ai.llm_types import AiCallRecord
from app.core.errors import AppError
from app.talk import session
from tests.fake_db import FakeDb

from .session_seed import ME, NOW, OTHER, deps_of

STATE = {"v": 1, "rev": 1, "counts": {"user_turns": 0}, "ended": False}


def _row(db: FakeDb, session_id: str, **over: Any) -> dict[str, Any]:
    row = {
        "session_id": session_id,
        "user_id": ME,
        "session_type": "BEFORE_SLEEP",
        "input_mode": "TEXT",
        "started_at": NOW,
        "ended_at": None,
        "turns": [],
        "server_state": copy.deepcopy(STATE),
        **over,
    }
    db.rows("conversation_sessions").append(row)
    return row


def run(coro):
    return asyncio.run(coro)


def error_of(coro) -> AppError:
    with pytest.raises(AppError) as caught:
        asyncio.run(coro)
    return caught.value


@pytest.mark.parametrize(
    "over",
    [
        {"server_state": {}},  # 앱이 연 빈 세션
        {"server_state": {"v": 2, "rev": 1}},
        {"server_state": {"v": True, "rev": 1}},
        {"server_state": {"v": 1, "rev": "1"}},
        {"turns": None},
        {"user_id": OTHER},
    ],
)
def test_서버가_만든_내_줄이_아니면_NOT_FOUND(over: dict[str, Any]) -> None:
    db = FakeDb()
    _row(db, "s1", **over)
    e = error_of(session.load_session(deps_of(db), "s1"))
    assert (e.code, e.message) == ("NOT_FOUND", "대화를 찾을 수 없어요")


def test_세션_읽기와_DB_오류() -> None:
    db = FakeDb()
    row = _row(db, "s1")
    assert run(session.load_session(deps_of(db), "s1")) == row
    db.fail_on = [{"table": "conversation_sessions", "op": "select"}]
    assert error_of(session.load_session(deps_of(db), "s1")).code == "INTERNAL"


def test_열린_방은_가장_최근의_안_끝난_서버_줄() -> None:
    db = FakeDb()
    _row(db, "old", started_at="2026-10-29T10:00:00+09:00")
    _row(db, "empty", started_at="2026-10-29T19:00:00+09:00", server_state={})
    _row(db, "ended-state", started_at="2026-10-29T18:00:00+09:00", server_state={**STATE, "ended": True})
    _row(db, "ended", started_at="2026-10-29T17:00:00+09:00", ended_at=NOW)
    _row(db, "yesterday", started_at="2026-10-29T03:00:00+09:00")
    found = run(session.find_open_session(deps_of(db), "2026-10-29T04:00:00+09:00"))
    assert found["session_id"] == "old"
    assert run(session.find_open_session(deps_of(db), "2026-10-30T04:00:00+09:00")) is None


def test_저장은_rev가_같을_때만() -> None:
    db = FakeDb()
    _row(db, "s1")
    nxt = {"turns": [{"n": 0}], "state": {**STATE, "rev": 2}}
    run(session.save_session(deps_of(db), "s1", 1, nxt))
    assert db.rows("conversation_sessions")[0]["server_state"]["rev"] == 2
    e = error_of(session.save_session(deps_of(db), "s1", 1, {"turns": [], "state": {**STATE, "rev": 2}}))
    assert (e.code, e.message) == ("CONFLICT", "대화가 다른 곳에서 바뀌었어요. 다시 불러와 주세요")
    assert db.rows("conversation_sessions")[0]["turns"] == [{"n": 0}]
    other = error_of(session.save_session(deps_of(db, user_id=OTHER), "s1", 2, nxt))
    assert other.code == "CONFLICT"


def test_새_세션_줄과_모양이_틀리면_INTERNAL() -> None:
    db = FakeDb()
    row = run(session.create_session(deps_of(db), {"startedAt": NOW, "turns": [], "state": STATE}))
    assert (row["user_id"], row["session_type"], row["input_mode"], row["started_at"]) == (
        ME,
        "BEFORE_SLEEP",
        "TEXT",
        NOW,
    )
    e = error_of(session.create_session(deps_of(db), {"startedAt": NOW, "turns": [], "state": {"v": 0}}))
    assert (e.code, e.message) == ("INTERNAL", "대화를 만들지 못했어요. 잠시 후 다시 시도해 주세요")


def test_수_세기는_user_id와_범위로() -> None:
    db = FakeDb()
    _row(db, "a", started_at="2026-10-29T03:59:00+09:00")
    _row(db, "b", started_at="2026-10-29T04:00:00+09:00")
    _row(db, "c", user_id=OTHER)
    db.rows("ai_calls").extend(
        [
            {"call_id": "1", "user_id": ME, "created_at": NOW},
            {"call_id": "2", "user_id": OTHER, "created_at": NOW},
        ]
    )
    deps = deps_of(db)
    assert run(session.count_sessions_since(deps, "2026-10-29T04:00:00+09:00")) == 1
    assert run(session.count_calls_since(deps, "2026-10-29T04:00:00+09:00")) == 1
    db.fail_on = [{"table": "ai_calls", "op": "select"}]
    assert error_of(session.count_calls_since(deps, NOW)).code == "INTERNAL"


def test_최근_질문은_서울_ISO로_최신부터() -> None:
    db = FakeDb()
    # PostgREST가 주는 UTC 글자(마이크로초 · +00)도 서울 ISO로
    for i, asked_at in enumerate(["2026-10-27T12:00:00.123456+00", "2026-10-28T23:50:00+09:00"]):
        db.rows("user_questions").append(
            {
                "question_id": f"q{i}",
                "user_id": ME,
                "kind": "PREP_CHECK",
                "subject_key": f"k{i}",
                "asked_at": asked_at,
            }
        )
    got = run(session.recent_questions(deps_of(db), "2026-10-01T00:00:00+09:00"))
    assert got == [
        {"kind": "PREP_CHECK", "subject_key": "k1", "asked_at": "2026-10-28T23:50:00+09:00"},
        {"kind": "PREP_CHECK", "subject_key": "k0", "asked_at": "2026-10-27T21:00:00+09:00"},
    ]


def test_질문_기록_칸() -> None:
    db = FakeDb()
    run(
        session.record_question(
            deps_of(db), {"sessionId": "s1", "kind": "PREP_CHECK", "subjectKey": "k", "askedAt": NOW}
        )
    )
    [row] = db.rows("user_questions")
    row.pop("question_id")
    row.pop("answered_at")
    assert row == {
        "user_id": ME,
        "channel": "CHAT",
        "kind": "PREP_CHECK",
        "subject_key": "k",
        "session_id": "s1",
        "asked_at": NOW,
    }


def _record(**over: Any) -> AiCallRecord:
    record = AiCallRecord("T1", "T1", "v1.7", "gemini-3.5-flash-lite")
    for key, value in over.items():
        setattr(record, key, value)
    return record


class _Capture:
    """insert에 넘긴 줄을 그대로 남기는 가짜 — 칸 모양 확인용"""

    def __init__(self) -> None:
        self.inserted: list[Any] = []
        self.db = FakeDb()

    def from_(self, table: str):
        query = self.db.from_(table)
        original = query.insert

        def insert(rows):
            self.inserted.append((table, copy.deepcopy(rows)))
            return original(rows)

        query.insert = insert
        return query


def test_ai_calls_칸은_Edge와_같고_비용은_반올림_안_함() -> None:
    service = _Capture()
    call = _record(ok=True, latency_ms=12, attempts=1, cost_usd=0.0000123456789, flags=["hedge"])
    run(
        session.record_calls(
            {"userId": ME, "service": service},
            "s1",
            [{"call": call, "io": None}, {"call": _record(error_code="TIMEOUT"), "io": {"input": "글"}}],
            NOW,
        )
    )
    [(table, rows)] = service.inserted
    assert table == "ai_calls"
    assert list(rows[0]) == [
        "user_id",
        "session_id",
        "point",
        "prompt_id",
        "prompt_version",
        "model",
        "ok",
        "error_code",
        "latency_ms",
        "attempts",
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "thinking_tokens",
        "cost_usd",
        "stop_reason",
        "request_id",
        "flags",
        "io",
        "created_at",
    ]
    assert rows[0]["cost_usd"] == 0.0000123456789
    assert (rows[0]["session_id"], rows[0]["io"], rows[0]["created_at"], rows[0]["flags"]) == (
        "s1",
        None,
        NOW,
        ["hedge"],
    )
    assert (rows[1]["error_code"], rows[1]["io"], rows[1]["ok"]) == ("TIMEOUT", {"input": "글"}, False)


def test_ai_calls_기록은_빈_목록이면_안_쓰고_실패해도_안_던짐(caplog) -> None:
    db = FakeDb()
    run(session.record_calls({"userId": ME, "service": db}, None, [], NOW))
    assert db.calls == []
    db.fail_on = [{"table": "ai_calls", "op": "insert"}]
    with caplog.at_level(logging.ERROR, logger="respec.talk"):
        run(session.record_calls({"userId": ME, "service": db}, None, [{"call": _record(), "io": None}], NOW))

        class Broken:
            def from_(self, _table):
                raise RuntimeError("비밀 글")

        run(
            session.record_calls(
                {"userId": ME, "service": Broken()}, None, [{"call": _record(), "io": None}], NOW
            )
        )
    assert db.rows("ai_calls") == []
    assert "RuntimeError" in caplog.text and "비밀 글" not in caplog.text


def test_앞_구간을_못_읽으면_이_세션만() -> None:
    db = FakeDb()
    first = _row(db, "first", turns=[{"text": "a"}])
    second = _row(db, "second", turns=[{"text": "b"}], server_state={**STATE, "prev_session_id": "first"})
    third = _row(db, "third", turns=[{"text": "c"}], server_state={**STATE, "prev_session_id": "second"})
    deps = deps_of(db)
    assert [r["session_id"] for r in run(session.room_rows(deps, third))] == ["first", "second", "third"]
    assert [t["text"] for t in run(session.room_turns(deps, third))] == ["a", "b", "c"]
    first["user_id"] = OTHER  # 중간부터 못 읽으면 그 앞은 빠짐
    assert [r["session_id"] for r in run(session.room_rows(deps, third))] == ["second", "third"]
    second["server_state"]["prev_session_id"] = "nope"
    assert [r["session_id"] for r in run(session.room_rows(deps, second))] == ["second"]


def test_상한() -> None:
    assert session.limits_of({"counts": {"user_turns": 100}}, 7) == {
        "turns_left": 0,
        "sessions_left_today": 0,
        "reached": "TURN",
    }
    assert session.limits_of({"counts": {"user_turns": 3}}, 1, "DAY") == {
        "turns_left": 97,
        "sessions_left_today": 4,
        "reached": "DAY",
    }
    assert [session.calls_cap_reached(n) for n in (299, 300)] == [False, True]
