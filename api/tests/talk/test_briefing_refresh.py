"""백그라운드 브리핑 갱신(#515) — Edge briefing-refresh.test.ts의 흐름 시험 (가짜 DB)"""

import asyncio

from app.shared.briefing_refresh import COMMIT_LAG_MS, briefing_refresh_at
from app.shared.js import ms, parse_iso
from tests.fake_db import FakeDb

USER = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
REVIEW = "2026-11-13"  # 11/14 아침 기상 알람의 전날 밤 대화


def at(local: str) -> int:
    return ms(parse_iso(f"{local}+09:00"))


DUE = at("2026-11-14T04:00:00")


def session(db: FakeDb, *, user=USER, review=REVIEW, turns=3, ended=False, commit=None) -> None:
    db.rows("conversation_sessions").append(
        {
            "session_id": db.new_id(),
            "user_id": user,
            "session_type": "BEFORE_SLEEP",
            "ended_at": "2026-11-13T23:00:00Z" if ended else None,
            "server_state": {
                "v": 1,
                "day": {"review": review},
                "counts": {"user_turns": turns, "llm_calls": 3},
                "ended": ended,
                **({"commit": commit} if commit else {}),
            },
        }
    )


def refresh(db: FakeDb, local: str):
    return asyncio.run(briefing_refresh_at(db, USER, REVIEW, at(local)))


def test_대화가_없거나_이미_정리됐거나_다른_날_남의_것_끝난_방이면_None():
    db = FakeDb()
    assert refresh(db, "2026-11-13T23:30:00") is None
    session(
        db,
        commit={"status": "DONE", "at_turn": 3, "started_at": "2026-11-13T19:01:00Z", "attempts": 1},
    )
    session(db, review="2026-11-12")
    session(db, user=OTHER)
    session(db, ended=True)
    session(db, turns=0)
    assert refresh(db, "2026-11-14T04:12:00") is None


def test_정리_전이면_04시10분_정리_뒤_말이_늘었으면_다시_기다림():
    db = FakeDb()
    session(db)
    assert refresh(db, "2026-11-13T23:30:00") == DUE + COMMIT_LAG_MS
    late = FakeDb()
    session(
        late,
        turns=5,
        commit={"status": "DONE", "at_turn": 3, "started_at": "2026-11-13T15:00:00Z", "attempts": 1},
    )
    assert refresh(late, "2026-11-13T23:30:00") == DUE + COMMIT_LAG_MS


def test_배치가_밀리면_지금_10분_뒤_실패_뒤_쉬는_중이면_다시_시도_10분_뒤():
    db = FakeDb()
    session(db)
    now = at("2026-11-14T04:25:00")
    assert refresh(db, "2026-11-14T04:25:00") == now + COMMIT_LAG_MS
    failed = FakeDb()
    session(
        failed,
        commit={
            "status": "FAILED",
            "started_at": "2026-11-13T19:00:00Z",
            "finished_at": "2026-11-13T19:01:00Z",
            "attempts": 1,
        },
    )  # 04:01 실패 → 30분 쉼
    assert refresh(failed, "2026-11-14T04:10:00") == at("2026-11-14T04:31:00") + COMMIT_LAG_MS
