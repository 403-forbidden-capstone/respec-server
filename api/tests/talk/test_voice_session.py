"""voice-session 흐름 — 본 레포 `_shared/ai/voice.flow.test.ts` · `voice-commit.test.ts` 가운데 대화 시작 · 이어 받기 사례.

voice-turn · voice-commit이 만드는 상태(사용자 말 · 카드 · 정리 결과)는 가짜 DB에 직접 적음. 모델 · 네트워크 없음.
"""

import asyncio
import re
from typing import Any

import pytest

from app.ai.prompts import bundled_prompt
from app.core.errors import AppError
from app.talk.opening import MAX_USER_TURNS
from app.talk.session import load_session, room_turns
from app.talk.voice_session import CARRIED_STALE_ERROR, carry_cards, handle_voice_session, with_card_times

from .session_seed import BODY, ME, NOW, OTHER, deps_of, row_of, seed, seed_no_auto_facts, seed_tomorrow

QUESTION = "내일 10:00 캡스톤 발표 준비가 평소보다 더 걸릴 것 같아요?"


def start(db, now: str = NOW, body: Any = None, user_id: str = ME) -> dict[str, Any]:
    return asyncio.run(handle_voice_session(deps_of(db, now, user_id), BODY if body is None else body))


def test_첫_마디는_템플릿이고_LLM_기록이_없고_같은_날_다시_열면_이어_받음() -> None:
    db = seed()
    s = start(db)
    assert (s["resumed"], s["rev"], s["turn_seq"]) == (False, 1, 0)
    assert s["day"] == {"review": "2026-10-29", "morning": "2026-10-30"}
    assert [m["role"] for m in s["messages"]] == ["ai"]
    hello = s["messages"][0]["text"]
    assert "오전 7시 45분에 잠깐 나갔다 들어왔고" in hello  # 앞 출발
    assert "오전 8시 40분에 출발해서" in hello
    assert "오전 10시 7분에 도착했어요" in hello
    assert "일어났" not in hello and "지각" not in hello
    assert hello.endswith("틀린 게 있으면 말해 주세요.")
    assert s["limits"] == {"turns_left": MAX_USER_TURNS, "sessions_left_today": 4, "reached": None}
    assert db.rows("ai_calls") == []
    state = row_of(db, s["session_id"])["server_state"]
    assert state["confirm"] == ["f1", "f3", "f4"]
    assert [(f["id"], f["kind"], f["time"]) for f in state["ctx"]["today"]["facts"]] == [
        ("f1", "DEPART", "07:45"),
        ("f2", "WAKE", "08:12"),
        ("f3", "DEPART", "08:40"),
        ("f4", "ARRIVE", "10:07"),
    ]
    assert all(f["kind"] != "LATE" for f in state["ctx"]["today"]["facts"])
    assert state["prompts"] == {p: bundled_prompt(p).version for p in ("T1", "T2F", "T2")}
    assert (state["v"], state["rev"], state["counts"]) == (1, 1, {"user_turns": 0, "llm_calls": 0})
    row = row_of(db, s["session_id"])
    assert (row["user_id"], row["session_type"], row["input_mode"], row["started_at"]) == (
        ME,
        "BEFORE_SLEEP",
        "TEXT",
        NOW,
    )

    again = start(db, "2026-10-29T21:00:00+09:00")
    assert (again["resumed"], again["session_id"]) == (True, s["session_id"])
    assert again["limits"]["sessions_left_today"] == 4
    assert len(db.rows("conversation_sessions")) == 1


def test_프롬프트_판은_deps의_prompts에서_가져옴() -> None:
    db = seed()
    asked: list[str] = []

    async def source(point: str):
        asked.append(point)
        return bundled_prompt(point)

    asyncio.run(handle_voice_session({**deps_of(db), "prompts": source}, BODY))
    assert asked == ["T1", "T2F", "T2"]


def test_하루_다섯_번째_방까지_여섯_번째는_session_id_없이_DAY() -> None:
    db = seed()
    for i in range(4):
        db.rows("conversation_sessions").append(
            {
                "session_id": f"old-{i}",
                "user_id": ME,
                "session_type": "BEFORE_SLEEP",
                "input_mode": "TEXT",
                "started_at": "2026-10-29T09:00:00+09:00",
                "ended_at": "2026-10-29T09:10:00+09:00",
                "turns": [],
                "server_state": {},
            }
        )
    fifth = start(db)
    assert fifth["session_id"] is not None
    assert fifth["limits"]["sessions_left_today"] == 0
    row_of(db, fifth["session_id"])["ended_at"] = "2026-10-29T20:50:00+09:00"
    db.calls.clear()
    blocked = start(db)
    assert blocked == {
        "session_id": None,
        "resumed": False,
        "rev": 0,
        "turn_seq": 0,
        "day": {"review": "2026-10-29", "morning": "2026-10-30"},
        "messages": [],
        "cards": [],
        "limits": {"turns_left": 0, "sessions_left_today": 0, "reached": "DAY"},
        "prev_session_ids": [],
        "uncommitted_session_ids": [],
    }
    assert len(db.rows("conversation_sessions")) == 5
    assert "select ai_calls" not in db.calls  # 방 상한이 먼저면 AI 호출 수는 안 셈


def test_하루_AI_호출_300을_넘으면_새_방을_안_만들고_DAY() -> None:
    db = seed()
    for i in range(300):
        db.rows("ai_calls").append(
            {"call_id": f"c{i}", "user_id": ME, "point": "T1", "created_at": "2026-10-29T10:00:00+09:00"}
        )
    s = start(db)
    assert (s["session_id"], s["limits"]["reached"]) == (None, "DAY")
    assert db.rows("conversation_sessions") == []
    assert "select user_questions" not in db.calls


def test_0시_30분에_연_대화는_전날_밤이고_같은_밤에_이어_받음() -> None:
    now = "2026-10-30T00:30:00+09:00"
    db = seed(now)
    s = start(db, now)
    assert s["day"] == {"review": "2026-10-29", "morning": "2026-10-30"}
    assert "오전 10시 7분에 도착했어요" in s["messages"][0]["text"]
    state = row_of(db, s["session_id"])["server_state"]
    assert (state["ctx"]["dates"]["today"], state["ctx"]["dates"]["tomorrow"]) == ("2026-10-29", "2026-10-30")
    assert state["ctx"]["session"]["now"] == now
    same = start(db, now)
    assert (same["resumed"], same["session_id"]) == (True, s["session_id"])


def test_기상_기록과_상관없이_0시_30분은_전날_4시부터_다음_날() -> None:
    now = "2026-10-30T00:30:00+09:00"
    db = seed(now)
    db.rows("daily_records").append(
        {
            "record_id": "r2",
            "user_id": ME,
            "record_date": "2026-10-30",
            "wake_confirmed_at": "2026-10-30T00:10:00+09:00",
        }
    )
    assert start(db, now)["day"] == {"review": "2026-10-29", "morning": "2026-10-30"}
    assert start(db, "2026-10-30T04:00:00+09:00")["day"] == {"review": "2026-10-30", "morning": "2026-10-31"}


def test_질문이_첫_마디면_user_questions_한_줄이고_같은_날_둘째_대화는_안_물음() -> None:
    db = seed()
    seed_no_auto_facts(db)
    seed_tomorrow(db)
    s = start(db)
    assert s["messages"][0]["text"] == QUESTION
    [q] = db.rows("user_questions")
    assert (q["channel"], q["kind"], q["subject_key"], q["session_id"], q["user_id"], q["asked_at"]) == (
        "CHAT",
        "PREP_CHECK",
        "PREP_CHECK:2026-10-30|캡스톤발표",
        s["session_id"],
        ME,
        NOW,
    )
    row = row_of(db, s["session_id"])
    assert row["turns"][0]["source"] == "template"
    assert row["server_state"]["question"]["asked_at"] == NOW
    row["ended_at"] = "2026-10-29T20:40:00+09:00"
    second = start(db)
    assert second["messages"][0]["text"].endswith("오늘 하루는 어땠어요?")
    assert len(db.rows("user_questions")) == 1


def test_읽어_줄_기록이_있는_날은_질문을_상태에만_두고_안_물은_것으로() -> None:
    db = seed()
    seed_tomorrow(db)
    s = start(db)
    state = row_of(db, s["session_id"])["server_state"]
    assert state["ctx"]["question"]["kind"] == "PREP_CHECK"
    assert state["question"]["asked_at"] is None
    assert db.rows("user_questions") == []


def test_질문_기록이_실패해도_대화는_만들어짐() -> None:
    db = seed()
    seed_no_auto_facts(db)
    seed_tomorrow(db)
    db.fail_on = [{"table": "user_questions", "op": "insert"}]
    s = start(db)
    assert s["session_id"] is not None and s["messages"][0]["text"] == QUESTION


def _ask(db, question_id: str, kind: str, subject_key: str, asked_at: str, channel: str = "CHAT") -> None:
    db.rows("user_questions").append(
        {
            "question_id": question_id,
            "user_id": ME,
            "channel": channel,
            "kind": kind,
            "subject_key": subject_key,
            "asked_at": asked_at,
        }
    )


def test_질문_예산_7일에_3개와_같은_일정_24시간() -> None:
    week = seed()
    seed_no_auto_facts(week)
    seed_tomorrow(week)
    for i, day in enumerate(["2026-10-23", "2026-10-25", "2026-10-27"]):
        _ask(week, f"q{i}", "IMPORTANCE", f"IMPORTANCE:{i}", f"{day}T21:00:00+09:00", "CHIP")
    assert start(week)["messages"][0]["text"].endswith("오늘 하루는 어땠어요?")

    same = seed()
    seed_no_auto_facts(same)
    seed_tomorrow(same)
    _ask(same, "q9", "PREP_CHECK", "PREP_CHECK:2026-10-30|캡스톤발표", "2026-10-28T22:00:00+09:00", "CARD")
    assert start(same)["messages"][0]["text"].endswith("오늘 하루는 어땠어요?")


def test_질문_예산의_하루는_대화_기준일() -> None:
    now = "2026-10-30T00:20:00+09:00"
    same_night = seed(now)
    seed_no_auto_facts(same_night)
    seed_tomorrow(same_night)
    _ask(same_night, "q1", "PREP_CHECK", "PREP_CHECK:other", "2026-10-29T23:50:00+09:00")
    a = start(same_night, now)
    assert a["day"] == {"review": "2026-10-29", "morning": "2026-10-30"}
    assert a["messages"][0]["text"].endswith("오늘 하루는 어땠어요?")

    next_night = seed(now)
    seed_no_auto_facts(next_night)
    seed_tomorrow(next_night)
    _ask(next_night, "q1", "PREP_CHECK", "PREP_CHECK:other", "2026-10-28T23:50:00+09:00")
    assert start(next_night, now)["messages"][0]["text"] == QUESTION


def test_남의_방은_이어_받지_않음() -> None:
    db = seed()
    db.rows("profiles").append({"user_id": OTHER, "nickname": "서연", "timezone": "Asia/Seoul"})
    mine = start(db)
    theirs = start(db, user_id=OTHER)
    assert theirs["session_id"] != mine["session_id"]
    assert theirs["resumed"] is False


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"session_type": "AFTER_WAKE", "input_mode": "TEXT"}, "아직 자기 전 대화만 할 수 있어요"),
        ({"session_type": "BEFORE_SLEEP", "input_mode": "VOICE"}, "아직 글로 하는 대화만 할 수 있어요"),
        ([1], "요청 본문은 JSON 객체여야 해요"),
    ],
)
def test_요청_모양이_틀리면_DB를_안_읽음(body: Any, message: str) -> None:
    db = seed()
    with pytest.raises(AppError) as error:
        asyncio.run(handle_voice_session(deps_of(db), body))
    assert (error.value.code, error.value.message) == ("VALIDATION_FAILED", message)
    assert db.calls == []


def test_resume_false면_열린_방이_있어도_새_방() -> None:
    db = seed()
    first = start(db)
    second = start(db, body={**BODY, "resume": False})
    assert second["session_id"] != first["session_id"] and second["resumed"] is False
    assert second["limits"]["sessions_left_today"] == 3


def test_쿼리_순서() -> None:
    db = seed()
    start(db)
    assert db.calls == [  # Edge voice-session을 같은 시드로 돌린 순서
        "select profiles",
        "select daily_records",
        "select appointment_participants",
        "select alarm_events",
        "select alarm_events",
        "select todos",
        "select group_members",
        "select alarms",  # 내일 이후 참여 행이 없어 참여 알람은 안 읽음
        "select conversation_sessions",  # 열린 방
        "select conversation_sessions",  # 오늘 방 수
        "select ai_calls",
        "select user_questions",
        "insert conversation_sessions",
        "select conversation_sessions",  # 정리 안 된 방
    ]


# ───────── 앞 구간 이어 받기 (4시 경계 전 규칙으로 만든 방) ─────────

AT_1AM = "2026-10-30T01:00:00+09:00"  # 기준일 10/29
AT_9AM = "2026-10-30T09:00:00+09:00"  # 기준일 10/30
TOMORROW = "2026-10-30"
DRAFT = {
    "title": "스터디",
    "date": TOMORROW,
    "time": "14:00",
    "place": "도서관",
    "importance": None,
    "transport": None,
    "repeat": [],
    "items": [],
    "alarms": {"WAKE": True, "PREPARE": True, "DEPARTURE": True},
}


def _cards(row: dict[str, Any], cards: list[dict[str, Any]]) -> None:
    row["server_state"]["cards"] = [
        {
            "id": f"c{i + 1}",
            "kind": "APPT_NEW",
            "status": "READY",
            "first_of_day": False,
            "highlight": False,
            "summary": "",
            "edit": None,
            "digest": None,
            "items": [],
            "appointment_id": None,
            "error": None,
            "draft": {**DRAFT, "title": "", "place": None},
            **c,
        }
        for i, c in enumerate(cards)
    ]


def _say(row: dict[str, Any], *lines: tuple[str, str]) -> None:
    for text, when in lines:
        row["turns"].append({"n": len(row["turns"]), "role": "user", "text": text, "at": when})
        row["server_state"]["counts"]["user_turns"] += 1


def _legacy_night(db) -> str:
    """01시에 연 방(기준일 10/29)을 10/30 08:00에 연 것으로 — 배포 전 규칙 방 흉내"""
    night = start(db, AT_1AM)
    row_of(db, night["session_id"])["started_at"] = "2026-10-30T08:00:00+09:00"
    return night["session_id"]


def test_앞_구간_방을_4시_뒤에_열면_같은_방의_다음_구간() -> None:
    db = seed(AT_1AM)
    seed_tomorrow(db)
    night = _legacy_night(db)
    old = row_of(db, night)
    _say(old, ("오늘 팀플 발표 끝냈어", AT_1AM), ("내일 2시에 도서관에서 스터디 있어", AT_1AM))
    _cards(
        old,
        [
            {"status": "READY", "summary": "스터디", "draft": dict(DRAFT)},
            {
                "kind": "ALARM_EDIT",
                "status": "READY",
                "draft": None,
                "edit": {"appointment_id": "a1", "times": {}},
            },
            {"status": "SAVED", "appointment_id": "ap-team", "summary": "팀플"},
        ],
    )
    old["server_state"]["core"]["pendingSeq"] = 0

    s = start(db, AT_9AM)
    assert (s["resumed"], s["day"]["review"]) == (True, TOMORROW)
    texts = [m["text"] for m in s["messages"]]
    assert "오늘 팀플 발표 끝냈어" in texts
    assert s["messages"][-1]["role"] == "ai"
    assert [(c["id"], c["status"]) for c in s["cards"]] == [
        ("c1", "READY"),
        ("c2", "FAILED"),
        ("c3", "SAVED"),
    ]
    assert s["cards"][1]["error"] == CARRIED_STALE_ERROR
    assert (
        s["cards"][1]["edit"]["appointment_id"]
        == old["server_state"]["refs"]["appointments"]["a1"]["appointment_id"]
    )
    sid = s["session_id"]
    assert sid != night
    state = row_of(db, sid)["server_state"]
    assert state["prev_session_id"] == night
    assert s["prev_session_ids"] == [night]
    assert state["counts"]["user_turns"] == 0
    assert state["core"]["pendingSeq"] == 3  # 새 카드는 c4부터
    assert state["refs"]["appointments"]["p:a1"] == old["server_state"]["refs"]["appointments"]["a1"]
    assert old["server_state"]["cards"][1]["status"] == "READY"  # 앞 구간 상태는 안 바꿈
    assert s["uncommitted_session_ids"] == []

    again = start(db, "2026-10-30T21:00:00+09:00")
    assert again["session_id"] == sid
    assert "오늘 팀플 발표 끝냈어" in [m["text"] for m in again["messages"]]
    deps = deps_of(db)
    room = asyncio.run(room_turns(deps, asyncio.run(load_session(deps, sid))))
    assert [t["text"] for t in room if t["role"] == "user"] == [
        "오늘 팀플 발표 끝냈어",
        "내일 2시에 도서관에서 스터디 있어",
    ]

    next_day = start(db, "2026-10-31T04:00:00+09:00")
    assert next_day["session_id"] != sid
    assert row_of(db, next_day["session_id"])["server_state"]["prev_session_id"] is None


def test_앞_구간은_방_수_상한을_안_보지만_AI_호출_상한은_봄() -> None:
    db = seed(AT_1AM)
    night = _legacy_night(db)
    _say(row_of(db, night), ("안녕", AT_1AM))
    for i in range(5):
        db.rows("conversation_sessions").append(
            {
                "session_id": f"old-{i}",
                "user_id": ME,
                "session_type": "BEFORE_SLEEP",
                "input_mode": "TEXT",
                "started_at": "2026-10-30T08:30:00+09:00",
                "ended_at": "2026-10-30T08:40:00+09:00",
                "turns": [],
                "server_state": {},
            }
        )
    s = start(db, AT_9AM)
    assert s["session_id"] is not None and s["prev_session_ids"] == [night]
    assert s["limits"]["sessions_left_today"] == 0


def test_첫_마디만_있던_방은_잇지_않음() -> None:
    db = seed(AT_1AM)
    night = _legacy_night(db)
    day = start(db, AT_9AM)
    assert day["session_id"] != night and day["resumed"] is False
    assert row_of(db, day["session_id"])["server_state"]["prev_session_id"] is None
    assert len(day["messages"]) == 1


def test_정리_안_된_전_기준일_방을_알리고_정리_뒤에는_안_알림() -> None:
    db = seed()
    night = start(db)["session_id"]
    _say(row_of(db, night), ("오늘 팀플 발표 끝냈어", NOW))
    late = start(db, "2026-10-30T00:40:00+09:00")
    assert late["session_id"] == night and late["uncommitted_session_ids"] == []
    day = start(db, AT_9AM)
    assert day["session_id"] != night
    assert day["uncommitted_session_ids"] == [night]
    state = row_of(db, night)["server_state"]
    for commit, listed in (
        ({"status": "DONE", "at_turn": 1}, False),
        ({"status": "DONE"}, False),
        ({"status": "DONE", "at_turn": 0}, True),
        ({"status": "FAILED", "at_turn": 1}, True),
        (None, True),
    ):
        state["commit"] = commit
        assert start(db, "2026-10-30T09:10:00+09:00")["uncommitted_session_ids"] == (
            [night] if listed else []
        )
    state["commit"] = None
    state["ended"] = True
    assert start(db, "2026-10-30T09:10:00+09:00")["uncommitted_session_ids"] == []


def test_만든_때가_없는_카드는_처음_나온_처리_결과의_말_때로_채움() -> None:
    db = seed()
    sid = start(db)["session_id"]
    row = row_of(db, sid)
    _say(row, ("안녕", "t1"), ("스터디 약속이 있어", "t2"), ("피곤했어", "t3"))
    _cards(
        row,
        [
            {"status": "SAVED", "summary": "10/30(금) 14:00 스터디 · 도서관", "draft": dict(DRAFT)},
            {
                "status": "REJECTED",
                "summary": "10/30(금) 14:00 스터더 · 도서간",
                "draft": {**DRAFT, "title": "스터더"},
            },
            {"status": "READY", "summary": ""},
        ],
    )
    row["server_state"]["events"] = [
        {
            "after_turn": 3,
            "applied": [],
            "pending": [],
            "rejected": [],
            "clarify": ["'스터더' 장소 (카드의 [장소 고르기])"],
            "alarms": [],
        },
        {
            "after_turn": 2,
            "applied": [],
            "pending": [{"id": "c1", "kind": "APPOINTMENT", "summary": ""}],
            "rejected": [],
            "clarify": [],
            "alarms": [],
        },
    ]
    s = start(db)
    assert [(c["id"], c["at"]) for c in s["cards"]] == [("c1", "t2"), ("c2", "t3"), ("c3", "t3")]
    assert all("at" not in c for c in row["server_state"]["cards"])  # 저장된 상태는 안 바꿈
    dated = {
        **row["server_state"],
        "cards": [{**row["server_state"]["cards"][0], "at": "2026-10-29T21:00:00+09:00"}],
    }
    assert with_card_times(dated, [])[0]["at"] == "2026-10-29T21:00:00+09:00"


def test_첫_말_전_처리_결과는_범위_밖_번호라_앞_카드_때() -> None:
    state = {
        "cards": [{"id": "c1", "draft": None, "summary": "x"}],
        "events": [{"after_turn": 0, "applied": ["x"], "pending": [], "clarify": []}],
    }
    turns = [{"role": "ai", "at": "a0"}, {"role": "user", "at": "u1"}]
    assert with_card_times(state, turns)[0]["at"] == "a0"
    assert "at" not in with_card_times(state, [])[0]


def test_이어_받는_카드의_모르는_별칭은_None() -> None:
    prev = {
        "cards": [{"id": "c1", "kind": "APPT_EDIT", "status": "READY", "edit": {"appointment_id": "a99"}}],
        "refs": {"appointments": {}},
    }
    refs: dict[str, Any] = {"appointments": {}}
    [card] = carry_cards(prev, refs)
    assert card["edit"] == {"appointment_id": None}
    assert (card["status"], refs["appointments"]) == ("READY", {})
    assert prev["cards"][0]["edit"] == {"appointment_id": "a99"}


def test_말의_시각은_초까지의_서울_ISO() -> None:
    assert re.fullmatch(r"20[0-9-]{8}T[0-9:]{8}\+09:00", start(seed())["messages"][0]["at"])
