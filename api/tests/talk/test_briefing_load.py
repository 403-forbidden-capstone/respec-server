"""기상 알람 데이터 읽기(load_wake_data) → run_briefing → 대본 입력 — Edge briefing-load.test.ts의 흐름 시험 (가짜 DB)

Edge 시험의 saveTodos(voice-commit)가 넣는 줄은 같은 모양으로 직접 넣음 (voice-commit은 다른 작업이 옮김).
"""

import asyncio

from app.shared.briefing_load import load_wake_data
from app.shared.briefing_run import run_briefing
from app.shared.js import from_ms, to_iso, utc_ms
from tests.fake_db import FakeDb

TZ = "Asia/Seoul"
USER = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"


def kst_iso(d: int, h: int, m: int = 0) -> str:
    return to_iso(from_ms(utc_ms(2026, 10, d, h - 9, m)))


ALARM_AT = utc_ms(2026, 10, 14, 7 - 9, 30)  # 11/14 오전 7:30 기상 알람
DAY = "2026-11-14"


def appt(db: FakeDb, title: str, iso: str, *, importance="LOW", exception_kind=None, user=USER) -> str:
    appointment_id = db.new_id()
    db.rows("appointments").append(
        {
            "appointment_id": appointment_id,
            "creator_id": user,
            "title": title,
            "appointment_at": iso,
            "importance": importance,
            "exception_kind": exception_kind,
        }
    )
    db.rows("appointment_participants").append(
        {"participant_id": db.new_id(), "appointment_id": appointment_id, "user_id": user}
    )
    return appointment_id


def todo(db: FakeDb, title: str, appointment_id: str | None, **over) -> None:
    db.rows("todos").append(
        {
            "todo_id": db.new_id(),
            "user_id": USER,
            "appointment_id": appointment_id,
            "title": title,
            "todo_type": "ITEM",
            "due_date": DAY,
            "is_done": False,
            "created_at": kst_iso(13, 20),
            **over,
        }
    )


def seed() -> tuple[FakeDb, str, str]:
    db = FakeDb()
    lecture = appt(db, "전공 수업", kst_iso(14, 14))
    for i in range(1, 26):
        todo(db, f"준비물{i}", lecture)
    team = appt(db, "팀플 발표", kst_iso(14, 10), importance="HIGH")
    early = appt(db, "새벽 운동", kst_iso(14, 6))
    todo(db, "요가매트", early)
    canceled = appt(db, "취소된 스터디", kst_iso(14, 16), exception_kind="CANCELED")
    todo(db, "스터디 교재", canceled)
    tomorrow = appt(db, "내일 면접", kst_iso(15, 10))
    todo(db, "이력서", tomorrow, due_date="2026-11-15")
    appt(db, "남의 일정", kst_iso(14, 11), user=OTHER)
    todo(db, "이미 챙긴 것", lecture, is_done=True)
    return db, lecture, team


def load(db: FakeDb, participant_id=None):
    return asyncio.run(
        load_wake_data(db, USER, {"scheduledAtMs": ALARM_AT, "timeZone": TZ, "participantId": participant_id})
    )


def test_홈탭_AI_일정_모두_준비물은_잘리지_않고_지난_지운_다른_날_남의_것_끝낸_것은_빠짐():
    db, _lecture, team = seed()
    todo(db, "발표 자료", team, due_date=None)  # AI가 일정에 붙인 준비물 (날짜 없음)
    todo(db, "우산", None)  # AI가 날짜만 붙인 준비물
    todo(db, "과제 제출", None, todo_type="TASK")

    data = load(db)
    assert data["sessions"] == [] and data["departAtMs"] is None
    assert sorted(a["title"] for a in data["appointments"]) == sorted(["새벽 운동", "전공 수업", "팀플 발표"])
    items = [t["title"] for t in data["todos"] if t["type"] == "ITEM"]
    assert sum(t.startswith("준비물") for t in items) == 25
    assert {"발표 자료", "우산"} <= set(items)
    assert not {"요가매트", "스터디 교재", "이력서", "이미 챙긴 것"} & set(items)
    assert [t["title"] for t in data["todos"] if t["type"] == "TASK"] == ["과제 제출"]

    seen: list[dict] = []

    async def script(x):
        seen.append(x)
        return {"scripts": None, "status": "FAILED"}

    async def none(*_a):
        return None

    out = asyncio.run(
        run_briefing(
            {
                "kind": "WAKE",
                "scheduledAtMs": ALARM_AT,
                "timeZone": TZ,
                "prefs": {},
                "importance": "LOW",
                "appointmentAtMs": None,
                "prepMinutes": None,
                "travelMinutes": None,
                "done": False,
                **data,
            },
            set(),
            {"tts": None, "quota": {"reserve": none, "finish": none}, "script": script},
        )
    )
    assert [f"{a['time']} {a['title']}" for a in seen[0]["appointments"]] == [
        "오전 10시 팀플 발표",
        "오후 2시 전공 수업",
    ]
    assert len(seen[0]["items"]) == 27
    assert seen[0]["goals"] == [] and "previousDay" not in seen[0]
    for c in out["clips"]:
        for word in ["오전 10시 팀플 발표", "오후 2시 전공 수업", "준비물1", "준비물25", "발표 자료", "우산"]:
            assert word in c["text"], (c["level"], word)
        for word in ["새벽 운동", "요가매트", "취소된 스터디", "스터디 교재", "면접", "이력서"]:
            assert word not in c["text"]
    first_two = out["clips"][0]["text"] + out["clips"][1]["text"]
    assert "!" not in first_two and "！" not in first_two


def test_일정이_없어도_그날_마감_준비물_같은_줄은_한_번_전날_대화는_그_기준일만_출발_시각():
    db = FakeDb()
    appointment_id = appt(db, "팀플 발표", kst_iso(14, 10))
    todo(db, "노트북", appointment_id)
    empty = FakeDb()
    todo(empty, "우산", None)
    none = load(empty)
    assert none["appointments"] == [] and [t["title"] for t in none["todos"]] == ["우산"]

    one = load(db)
    assert [t["title"] for t in one["todos"]] == ["노트북"]

    for date in ("2026-11-13", "2026-11-12"):
        db.rows("conversation_sessions").append(
            {
                "session_id": db.new_id(),
                "user_id": USER,
                "extracted_data": {"schema_version": "structured.v1", "session": {"reference_date": date}},
            }
        )
    db.rows("alarms").append(
        {
            "alarm_id": db.new_id(),
            "user_id": USER,
            "participant_id": "p-1",
            "alarm_type": "DEPARTURE",
            "is_enabled": True,
            "scheduled_at": kst_iso(14, 9, 10),
        }
    )
    with_talk = load(db, "p-1")
    assert [s["session"]["reference_date"] for s in with_talk["sessions"]] == ["2026-11-13"]
    assert with_talk["departAtMs"] == utc_ms(2026, 10, 14, 0, 10)
    assert db.calls[-5:] == [
        "select alarms",
        "select appointment_participants",
        "select todos",
        "select todos",
        "select conversation_sessions",
    ]
