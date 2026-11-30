"""브리핑 몸통(brief_alarm) — Edge briefing-handler.test.ts · briefing-tts-timing.test.ts의 흐름 시험

앱 길과 기기 길이 같은 결과 · 기기 길은 본인 기상 알람만 · 대본 캐시 · refresh_at · Gemini는 알람 날 4시 · 정리 뒤에만 (#515)
"""

import pytest

from app.core.errors import AppError
from app.shared.briefing_refresh import COMMIT_LAG_MS
from app.shared.js import from_ms, ms, parse_iso
from tests.fake_db import FakeDb

from .briefing_support import A, B, FakeGemini, brief, kst, kst_ms


def seed_simple() -> dict:
    db = FakeDb()
    db.now = parse_iso(kst(13, 23))
    for u in (A, B):
        db.rows("profiles").append({"user_id": u, "timezone": "Asia/Seoul", "alarm_voice_prefs": None})

    def alarm(user, kind, **over):
        alarm_id = db.new_id()
        db.rows("alarms").append(
            {
                "alarm_id": alarm_id,
                "user_id": user,
                "alarm_type": kind,
                "scheduled_at": kst(14, 7, 30),
                "is_enabled": True,
                "participant_id": None,
                "voice_tone": None,
                "intensity": "NORMAL",
                "intensity_source": "AUTO",
                **over,
            }
        )
        return alarm_id

    appointment = db.new_id()
    db.rows("appointments").append(
        {
            "appointment_id": appointment,
            "creator_id": A,
            "title": "팀플 발표",
            "appointment_at": kst(14, 10),
            "importance": "HIGH",
            "exception_kind": None,
        }
    )
    db.rows("appointment_participants").append(
        {"participant_id": db.new_id(), "appointment_id": appointment, "user_id": A}
    )
    # 전날 밤 대화 — 아직 새벽 정리 전
    db.rows("conversation_sessions").append(
        {
            "session_id": db.new_id(),
            "user_id": A,
            "session_type": "BEFORE_SLEEP",
            "ended_at": None,
            "server_state": {
                "v": 1,
                "day": {"review": "2026-11-13"},
                "counts": {"user_turns": 2, "llm_calls": 2},
                "ended": False,
            },
        }
    )
    db.rpc_handlers["reserve_alarm_tts"] = lambda _args: None
    return {
        "db": db,
        "wake": alarm(A, "WAKE"),
        "depart": alarm(A, "DEPARTURE"),
        "off": alarm(A, "WAKE", is_enabled=False),
        "other": alarm(B, "WAKE"),
    }


def code_of(fn) -> str:
    with pytest.raises(AppError) as caught:
        fn()
    return caught.value.code


def test_기기_길은_본인_기상_알람만():
    s, g = seed_simple(), FakeGemini()
    db = s["db"]
    for user, key in [(A, "other"), (B, "depart"), (A, "depart"), (A, "off")]:
        assert code_of(lambda u=user, k=key: brief(db, g, u, {"alarm_id": s[k]})) == "NOT_FOUND"
    assert code_of(lambda: brief(db, g, A, {"alarm_id": "nope"})) == "VALIDATION_FAILED"
    assert code_of(lambda: brief(db, g, A, ["x"])) == "VALIDATION_FAILED"
    assert g.script == 0 and g.tts == []


def test_앱_길과_기기_길이_같은_브리핑_정리_전이면_미루고_정리_뒤_대본은_한_번만():
    s, g = seed_simple(), FakeGemini()
    db, wake = s["db"], s["wake"]
    night = brief(db, g, A, {"alarm_id": wake, "have": []}, kinds=("WAKE", "DEPARTURE"))
    assert "script" not in night and g.script == 0
    assert night["refresh_at"] == ms(parse_iso("2026-11-14T04:00:00+09:00")) + COMMIT_LAG_MS

    db.now = parse_iso(kst(14, 4, 10))
    db.rows("conversation_sessions")[0]["server_state"]["commit"] = {
        "status": "DONE",
        "at_turn": 2,
        "started_at": kst(14, 4),
        "attempts": 1,
    }
    app = brief(db, g, A, {"alarm_id": wake, "have": []}, kinds=("WAKE", "DEPARTURE"))
    assert app["script"] == "MADE" and app["refresh_at"] is None
    assert g.script == 1 and len(db.rows("wake_scripts")) == 1

    # 대본 호출 기록 한 줄 (ai_calls AW — io 없음)
    [row] = [r for r in db.rows("ai_calls") if r["point"] == "AW"]
    assert (row["user_id"], row["session_id"], row["io"], row["prompt_id"], row["prompt_version"]) == (
        A,
        None,
        None,
        "WAKE_SCRIPT",
        "v1",
    )
    assert row["ok"] is True and row["model"] == "gemini-3.5-flash-lite" and row["attempts"] == 1
    assert row["created_at"] == "2026-11-13T19:10:00.000Z"

    bg = brief(db, g, A, {"alarm_id": wake, "have": []})
    assert bg["script"] == "CACHED" and g.script == 1
    assert bg["clips"] == app["clips"]
    assert all("팀플 발표" in c["text"] for c in bg["clips"])


def test_voice_tone이_시작_단계_비면_전체_세기():
    s, g = seed_simple(), FakeGemini()
    db, wake = s["db"], s["wake"]
    row = next(a for a in db.rows("alarms") if a["alarm_id"] == wake)

    def start():
        return brief(db, g, A, {"alarm_id": wake})["rule"]["startLevel"]

    for voice_tone, source, want in [
        ("NEUTRAL", "AUTO", 2),
        ("DIRECT", "AUTO", 3),
        ("CALM", "MANUAL", 1),
        ("DIRECT", "MANUAL", 3),
    ]:
        row.update(voice_tone=voice_tone, intensity_source=source)
        assert start() == want
    row.update(voice_tone=None, intensity="STRONG")
    assert start() == 3


# --- Gemini를 언제 만드는지 (briefing-tts-timing.test.ts) ---


class Timing:
    def __init__(self, now: str, wake_at: str | None = None, *, appointment=True, conversation=True) -> None:
        wake_at = wake_at or kst(14, 7, 30)
        self.db = FakeDb()
        self.db.now = parse_iso(now)
        self.reserves = 0

        def reserve(_args):
            self.reserves += 1
            return f"call-{self.reserves}"

        self.db.rpc_handlers["reserve_alarm_tts"] = reserve
        self.db.rows("profiles").append({"user_id": A, "timezone": "Asia/Seoul", "alarm_voice_prefs": None})
        local = from_ms(ms(parse_iso(wake_at)) + 9 * 3_600_000)
        self.participant = self.db.new_id()
        if appointment:
            appointment_id = self.db.new_id()
            self.db.rows("appointments").append(
                {
                    "appointment_id": appointment_id,
                    "creator_id": A,
                    "title": "팀플 발표",
                    "appointment_at": kst(local.day, 10),
                    "importance": "HIGH",
                    "exception_kind": None,
                }
            )
            self.db.rows("appointment_participants").append(
                {
                    "participant_id": self.participant,
                    "appointment_id": appointment_id,
                    "user_id": A,
                    "prepare_minutes": 30,
                    "est_travel_minutes": 20,
                    "departed_at": None,
                    "arrived_at": None,
                    "appointments": None,
                }
            )
        review = from_ms(ms(parse_iso(wake_at)) + 9 * 3_600_000 - 86_400_000).date().isoformat()
        if conversation:
            self.db.rows("conversation_sessions").append(
                {
                    "session_id": self.db.new_id(),
                    "user_id": A,
                    "session_type": "BEFORE_SLEEP",
                    "ended_at": None,
                    "server_state": {
                        "v": 1,
                        "day": {"review": review},
                        "counts": {"user_turns": 2, "llm_calls": 2},
                        "ended": False,
                    },
                }
            )
        self.wake = self.alarm(wake_at)

    def alarm(self, scheduled_at: str, kind: str = "WAKE", **over) -> str:
        alarm_id = self.db.new_id()
        self.db.rows("alarms").append(
            {
                "alarm_id": alarm_id,
                "user_id": A,
                "alarm_type": kind,
                "scheduled_at": scheduled_at,
                "is_enabled": True,
                "participant_id": None,
                "voice_tone": "DIRECT",
                "intensity": "NORMAL",
                "intensity_source": "AUTO",
                **over,
            }
        )
        return alarm_id

    def set_now(self, iso: str) -> None:
        self.db.now = parse_iso(iso)

    def structured(self) -> None:
        for r in self.db.rows("conversation_sessions"):
            r["server_state"]["commit"] = {
                "status": "DONE",
                "at_turn": 2,
                "started_at": self.db.now.isoformat(),
                "attempts": 1,
            }

    def app(self, g, alarm_id, **body):
        return brief(self.db, g, A, {"alarm_id": alarm_id, **body}, kinds=("WAKE", "DEPARTURE"))

    def device(self, g, alarm_id, **body):
        return brief(self.db, g, A, {"alarm_id": alarm_id, **body})


def test_1_밤_12시에_내일_알람을_만들면_문장만_대본_음성_0회():
    g, s = FakeGemini(), Timing(kst(14, 0))
    out = s.app(g, s.wake, have=[])
    assert g.tts == [] and g.script == 0 and s.reserves == 0
    assert out["gemini"] == "NOT_NEEDED" and "script" not in out
    assert [c["level"] for c in out["clips"]] == [1, 2, 3, 4]
    assert out["refresh_at"] == kst_ms(14, 4, 10)


def test_2_잘못_만든_새벽_알람은_음성_0회_정리_뒤_진짜_알람은_만듦():
    g, s = FakeGemini(), Timing(kst(14, 0))
    wrong = s.alarm(kst(14, 2))
    s.app(g, wrong, have=[])
    s.set_now(kst(14, 1, 50))
    s.device(g, wrong, have=[])
    assert g.tts == [] and g.script == 0

    alarms = s.db.rows("alarms")
    alarms.remove(next(a for a in alarms if a["alarm_id"] == wrong))
    assert code_of(lambda: s.app(g, wrong)) == "NOT_FOUND"
    assert g.tts == [] and s.reserves == 0

    s.set_now(kst(14, 4, 10))
    s.structured()
    out = s.device(g, s.wake, have=[])
    assert len(out["audio"]) > 0 and s.reserves == len(g.tts)


def test_3_정리_전이면_미루고_정리_뒤_최신_대본으로_TTS():
    g, s = FakeGemini(), Timing(kst(14, 4, 10))
    early = s.device(g, s.wake, have=[])
    assert g.script + len(g.tts) == 0 and early["refresh_at"] == kst_ms(14, 4, 20)

    s.set_now(kst(14, 4, 20))
    s.structured()
    out = s.device(g, s.wake, have=[])
    assert out["refresh_at"] is None and out["script"] == "MADE" and g.script == 1 and len(g.tts) >= 1
    for a in out["audio"]:
        clip = next(c for c in out["clips"] if c["level"] == a["level"])
        assert a["hash"] == clip["hash"] and "팀플 발표" in clip["text"]
        assert any(clip["text"][:10] in body for body in g.tts)
    assert any(a["level"] == 3 for a in out["audio"])
    # AV 예약 줄 결과 · 보낸 대본 입력은 DB 값 JSON (2칸 들여쓰기)
    assert g.script_requests[0].user.startswith('{\n  "date": "2026-11-14",\n  "timezone": "Asia/Seoul",')


def test_4_며칠_뒤_알람은_그날_4시_전에는_0회():
    g, s = FakeGemini(), Timing(kst(14, 12), kst(17, 7, 30))
    for now in [kst(14, 12), kst(15, 9), kst(16, 23, 59), kst(17, 3, 59)]:
        s.set_now(now)
        s.app(g, s.wake, have=[])
    assert g.script + len(g.tts) == 0 and s.reserves == 0
    s.set_now(kst(17, 4, 10))
    s.structured()
    s.device(g, s.wake, have=[])
    assert g.script == 1 and len(g.tts) >= 1


def test_5_폰에_있는_열쇠면_다시_안_부름():
    g, s = FakeGemini(), Timing(kst(14, 4, 10))
    s.structured()
    first = s.device(g, s.wake, have=[])
    made = len(g.tts)
    assert made >= 1
    have = [a["hash"] for a in first["audio"]]
    s.set_now(kst(14, 6, 0))
    again = s.app(g, s.wake, have=have)
    bg = s.device(g, s.wake, have=have)
    assert len(g.tts) == made and g.script == 1
    assert again["script"] == "CACHED" and again["gemini"] == "CACHED" and bg["gemini"] == "CACHED"
    assert again["clips"] == first["clips"] and s.reserves == made


def test_6_TTS가_실패해도_문장_브리핑은_그대로():
    g, s = FakeGemini(tts_ok=False), Timing(kst(14, 4, 10))
    s.structured()
    out = s.device(g, s.wake, have=[])
    assert len(g.tts) >= 1
    assert out["enabled"] is True and out["gemini"] == "FAILED" and out["audio"] == []
    assert [c["level"] for c in out["clips"]] == [1, 2, 3, 4] and all(c["text"] for c in out["clips"])


def test_정리_확인이_실패하면_미루고_10분_뒤():
    g, s = FakeGemini(), Timing(kst(14, 4, 10))
    real = s.db.from_

    def failing(table):
        query = real(table)
        if table != "conversation_sessions":
            return query
        select = query.select

        def only_refresh(columns="", **kwargs):
            if columns == "server_state":
                raise RuntimeError("db down")
            return select(columns, **kwargs)

        query.select = only_refresh
        return query

    s.db.from_ = failing
    out = s.device(g, s.wake, have=[])
    assert g.script + len(g.tts) == 0
    assert out["refresh_at"] == kst_ms(14, 4, 10) + COMMIT_LAG_MS


def test_출발_준비_알람은_NOT_FOUND_종류를_허용해도_대본_음성_0회():
    g, s = FakeGemini(), Timing(kst(14, 4, 10))
    s.structured()
    depart = s.alarm(kst(14, 9, 10), "DEPARTURE", participant_id=s.participant, voice_tone="DIRECT")
    prepare = s.alarm(kst(14, 8, 30), "PREPARE", participant_id=s.participant)
    for alarm_id in (depart, prepare):
        assert code_of(lambda i=alarm_id: s.device(g, i)) == "NOT_FOUND"
    old = s.app(g, depart, have=[])
    assert old["gemini"] == "NOT_NEEDED" and old["audio"] == [] and old["refresh_at"] is None
    assert g.script + len(g.tts) == 0 and s.reserves == 0


def test_7_오늘_일정이_없는_날은_0회_알람_행은_그대로():
    g, s = FakeGemini(), Timing(kst(14, 4, 10), kst(14, 7, 30), appointment=False)
    s.structured()
    repeat = s.alarm(kst(14, 6, 30), "WAKE", voice_tone="CALM")
    before = [dict(a) for a in s.db.rows("alarms")]
    for alarm_id in (s.wake, repeat):
        out = s.device(g, alarm_id, have=[])
        assert out["enabled"] is True and "script" not in out and out["audio"] == []
        assert [c["level"] for c in out["clips"]] == [1, 2, 3, 4]
    assert g.script + len(g.tts) == 0 and s.reserves == 0
    assert s.db.rows("alarms") == before


def test_8_전날_대화가_없어도_일정이_있으면_4시_뒤_만듦():
    g, s = FakeGemini(), Timing(kst(14, 4, 10), conversation=False)
    out = s.device(g, s.wake, have=[])
    assert out["refresh_at"] is None and out["script"] == "MADE" and g.script == 1 and len(out["audio"]) >= 1
    assert all("팀플 발표" in c["text"] for c in out["clips"])


def test_출발_알람_앱_길은_그_일정_준비물만_읽음():
    g, s = FakeGemini(), Timing(kst(14, 4, 10))
    appointment = s.db.rows("appointment_participants")[0]
    appointment["appointments"] = {"title": "팀플 발표", "appointment_at": kst(14, 10), "importance": "HIGH"}
    depart = s.alarm(kst(14, 9, 10), "DEPARTURE", participant_id=s.participant)
    for title, done in [("노트북", False), ("이미 챙김", True)]:
        s.db.rows("todos").append(
            {
                "todo_id": s.db.new_id(),
                "user_id": A,
                "appointment_id": appointment["appointment_id"],
                "title": title,
                "todo_type": "ITEM",
                "is_done": done,
            }
        )
    out = s.app(g, depart, have=[])
    assert "노트북" in out["clips"][0]["text"] and "이미 챙김" not in out["clips"][0]["text"]
    assert out["rule"]["urgentAtMs"] == kst_ms(14, 9, 40)
    assert g.script + len(g.tts) == 0
