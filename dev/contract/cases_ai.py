"""AI 함수 10개의 계약 시험 경우 (Edge 동작이 기준) — 그룹 ai-session · ai-turn · ai-commit · ai-live · ai-weekly · ai-timetable · ai-briefing · ai-group

시작 상태의 날짜 · 시각은 이 파일을 읽을 때 한 번 정한 고정 글(Edge · 서버가 같은 값을 봄). 대화 기준일은 KST 새벽 4시 경계.
모델 답은 규칙(fake_model.py)으로 지점 · 마지막 사용자 말에 따라 정함 — 규칙이 없으면 본 레포 녹화 답.
"""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any

import fx
from ai_harness import AiCase, Ctx, Step, sql_step

KST = timezone(timedelta(hours=9))
NOW = datetime.now(KST)
LIFE = (NOW - timedelta(hours=4)).date()  # 대화 기준일 (새벽 4시 경계)
CAL = NOW.date()  # 달력 오늘 (그룹 기상 상태)

FIXED: set[str] = set()  # 본문 함수가 만드는 고정 id — 정규화에서 새 id로 바꾸지 않음
FIXED_TIMES: set[float] = set()  # ts()로 정한 시각 — 지금 근처여도 정규화하지 않음


def U(n: int) -> str:
    value = fx.uid(n)
    FIXED.add(value)
    return value


def CT(n: int) -> str:
    """client_turn_id (앱이 만드는 uuid)"""
    return U(0x7000 + n)


def day(n: int = 0) -> str:
    return (LIFE + timedelta(days=n)).isoformat()


def ts(n: int, hhmm: str, base=LIFE) -> str:
    value = f"{(base + timedelta(days=n)).isoformat()}T{hhmm}:00+09:00"
    FIXED_TIMES.add(datetime.fromisoformat(value).timestamp())
    return value


def q(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def js(value: Any) -> str:
    return q(json.dumps(value, ensure_ascii=False)) + "::jsonb"


GROUP_ID = U(0x4001)
APPT_TODAY, APPT_TMR = U(0x1001), U(0x1002)
ROUTINE_ID, ROUTINE_OFF, ROUTINE_EMPTY, ROUTINE_B, ROUTINE_ODD = (U(0x6001), U(0x6002), U(0x6003), U(0x6004), U(0x6005))
OTHER_ID = U(0xEEEE)


# ---------------------------------------------------------------------------
# 시작 상태
# ---------------------------------------------------------------------------


def world() -> str:
    """대화 문맥 — 오늘 다녀온 수업(위치 기록), 내일 중요한 발표(알람 넷), 그룹, 기상 확인, 준비물"""
    out = fx.appointment(0x1001, fx.A, ts(0, "09:00"), title="알고리즘 수업", dest="공학관")
    out += fx.participant(0x2001, 0x1001, fx.A, departed=ts(0, "08:20"), arrived=ts(0, "08:55"), late=False)
    out += f"update public.appointment_participants set departed_source = 'LOCATION', arrived_source = 'LOCATION' where participant_id = {q(fx.uid(0x2001))};\n"
    out += fx.appointment(0x1002, fx.A, ts(1, "10:00"), title="팀플 발표", dest="학생회관", importance="HIGH")
    out += fx.participant(0x2002, 0x1002, fx.A)
    out += fx.full_set(0x3001, 0x1002, 0x2002, fx.A, ts(1, "10:00"))
    out += fx.group(0x4001, fx.A, [(0x4101, fx.A, "JOINED"), (0x4102, fx.B, "JOINED")], name="캡스톤")
    out += f"insert into public.daily_records (record_id, user_id, record_date, wake_confirmed_at, data_source) values ({q(U(0x5101))}, '{{A}}', {q(day(0))}, {q(ts(0, '07:30'))}, 'ALARM');\n"
    out += f"insert into public.todos (todo_id, user_id, title, todo_type, due_date, created_at) values ({q(U(0x5001))}, '{{A}}', '충전기', 'ITEM', {q(day(1))}, {q(ts(-1, '20:00'))});\n"
    return out


def calls_today(n: int, point: str = "T1", user: str = "A") -> str:
    return (
        "insert into public.ai_calls (user_id, point, prompt_id, prompt_version, model, ok, latency_ms, created_at) "
        f"select '{{{user}}}', {q(point)}, 'X', 'v1', 'seed-model', true, 1, now() - interval '1 minute' from generate_series(1, {n});\n"
    )


def ended_rooms(n: int) -> str:
    rows = ", ".join(
        f"({q(U(0x8100 + i))}, '{{A}}', 'BEFORE_SLEEP', 'TEXT', {q(ts(0, f'04:{10 + i}'))}, {q(ts(0, '04:40'))}, {q(ts(0, '04:40'))})"
        for i in range(n)
    )
    return f"insert into public.conversation_sessions (session_id, user_id, session_type, input_mode, started_at, ended_at, created_at) values {rows};\n"


def seeded_room(n: int, turns: list[dict], *, user: str = "A", review: str | None = None, extra: dict | None = None) -> tuple[str, str]:
    """손으로 넣는 대화방 — Live 토큰 앞 대화 · 정리 상태 시험용"""
    sid = U(0x8200 + n)
    state = {"v": 1, "rev": 3, "day": {"review": review or day(0), "morning": day(1)}, "counts": {"user_turns": 1, "llm_calls": 0}, "ended": False, **(extra or {})}
    sql = (
        "insert into public.conversation_sessions (session_id, user_id, session_type, input_mode, started_at, created_at, turns, server_state) values "
        f"({q(sid)}, '{{{user}}}', 'BEFORE_SLEEP', 'TEXT', {q(ts(0, '05:00'))}, {q(ts(0, '05:00'))}, {js(turns)}, {js(state)});\n"
    )
    return sid, sql


# ---------------------------------------------------------------------------
# 단계
# ---------------------------------------------------------------------------


def room(user: str = "A", resume: bool = True, on: str | None = None) -> Step:
    return Step("voice-session", user, {"session_type": "BEFORE_SLEEP", "input_mode": "TEXT", "resume": resume}, on=on)


def _base(ctx: Ctx, n: int, index: int, rev: int | None) -> dict:
    return {
        "session_id": ctx.body(index).get("session_id"),
        "rev": ctx.find("rev") if rev is None else rev,
        "client_turn_id": CT(n),
    }


def turn(n: int, text: str, spoken: str | None = None, *, user: str = "A", on: str | None = None, index: int = 0, rev: int | None = None) -> Step:
    def body(ctx: Ctx) -> dict:
        out = {**_base(ctx, n, index, rev), "text": text}
        if spoken is not None:
            out["spoken_reply"] = spoken
        return out

    return Step("voice-turn", user, body, on=on)


def card_estimate(kind: str = "APPT_NEW") -> dict:
    """앱 계산 결과 — 알람 바꾸기 카드는 내일 10:00 약속 앞 시각, 새 일정 카드는 15:00 회의 앞 시각"""
    if kind == "ALARM_EDIT":
        times = {"WAKE": "08:10", "PREPARE": "08:20", "DEPARTURE": "09:10"}
        return {"alarms": [{"kind": k, "at": ts(1, t), "enabled": True} for k, t in times.items()], "level": 1, "with_wake": True, "basis": {"travel_minutes": 40}}
    return {
        "alarms": [
            {"kind": "WAKE", "at": ts(1, "13:10"), "enabled": True},
            {"kind": "PREPARE", "at": ts(1, "13:30"), "enabled": True},
            {"kind": "DEPARTURE", "at": ts(1, "14:10"), "enabled": True},
        ],
        "level": 1,
        "with_wake": True,
        "basis": {"travel_minutes": 40},
    }


def results(n: int, status: str = "READY", *, on: str | None = None, index: int = 0, cards: list | None = None, fixes_ok: bool = True, error: str | None = None) -> Step:
    """앱이 계산한 카드 결과 · 정정 결과 — 가장 최근 응답의 계산이 필요한 카드 · 보낸 정정 전부"""

    def body(ctx: Ctx) -> dict:
        seen = ctx.find("cards") or []
        todo = [c for c in seen if c.get("status") == "NEEDS_ESTIMATE"]
        out_cards = cards
        if out_cards is None:
            out_cards = [
                {"id": c["id"], "status": status, "estimate": card_estimate(c.get("kind")) if status == "READY" else None, "error": error}
                for c in todo
            ]
        last = ctx.responses[-1][1] if ctx.responses else {}
        sent = (last or {}).get("fixes") or []
        fixes = [{"id": f["id"], "ok": fixes_ok, "error": None if fixes_ok else "반영하지 못함"} for f in sent]
        return {**_base(ctx, n, index, None), "results": {"cards": out_cards, "fixes": fixes}}

    return Step("voice-turn", "A", body, on=on)


def card(n: int, action: str, card_id: str = "c1", *, on: str | None = None, index: int = 0, extra: dict | None = None) -> Step:
    def body(ctx: Ctx) -> dict:
        act: dict[str, Any] = {"id": card_id, "action": action}
        if action == "SAVED":
            kind = next((c.get("kind") for c in ctx.find("cards") or [] if c.get("id") == card_id), "APPT_NEW")
            act["appointment_id"] = APPT_TMR
            act["alarms"] = [{**a, "level": 1} for a in card_estimate(kind)["alarms"]]
        act.update(extra or {})
        return {**_base(ctx, n, index, None), "card_action": act}

    return Step("voice-turn", "A", body, on=on)


def raw_turn(body_of, user: str = "A") -> Step:
    return Step("voice-turn", user, body_of)


def commit(index: int = 0, *, user: str = "A", on: str | None = None, wait: bool = False, **extra: Any) -> Step:
    def body(ctx: Ctx) -> dict:
        return {"session_id": ctx.body(index).get("session_id"), **extra}

    return Step("voice-commit", user, body, on=on, wait=wait)


def auto(user: str = "service", *, on: str | None = None) -> Step:
    return Step("voice-commit", user, {}, on=on, wait=True)


def to_past(days: int = 1, *, which: str = "all") -> Step:
    """대화방을 days일 전 기준일의 것으로 (시작 시각 · 기준일) — 자동 정리 대상"""
    where = "where user_id = '{A}'" if which == "all" else which
    return sql_step(
        f"update public.conversation_sessions set started_at = started_at - interval '{days} day', server_state = jsonb_set(jsonb_set(server_state, '{{day,review}}', to_jsonb('{day(-days)}'::text)), '{{day,morning}}', to_jsonb('{day(1 - days)}'::text)) {where} and server_state->'day'->>'review' = '{day(0)}';"
    )


def talked(*texts: str, n: int = 900) -> list[Step]:
    """Edge가 만든 대화(첫 마디 + 말) — 정리 · Live 토큰 시험의 같은 시작 상태"""
    return [room(on="edge")] + [turn(n + i, text, on="edge") for i, text in enumerate(texts)]


# ---------------------------------------------------------------------------
# 모델 답
# ---------------------------------------------------------------------------


def rule(point: str, reply: dict, **kw: Any) -> dict:
    return {"point": point, "reply": reply, **kw}


def say(text: str, acts: list | None = None, end: bool = False) -> dict:
    return {"json": {"reply": text, "acts": acts or [], "end": end}}


NEUTRAL_T1 = rule("T1", say("그랬구나. 오늘 하루는 어땠어?", [{"type": "REFLECT", "ref": None}]))


def appt(title: str, date: str | None, time: str | None, **kw: Any) -> dict:
    return {
        "ref": None, "title": title, "date": date, "time": time, "place": None, "importance": None, "transport": None,
        "repeat": None, "save": "UNCONFIRMED", "unclear": None, **kw,
    }


def t2f(**kw: Any) -> dict:
    return {
        "json": {
            "appointments": [], "alarm_changes": [], "fact_feedback": [], "prep_adjustment": None, "safety_flag": False,
            "items": [], "pre_tasks": [], "wake_reply": {"choice": "NONE", "time": ""}, "alarm_new": [], **kw,
        }
    }


NO_EXTRACT = rule("T2F", t2f())
MEETING = rule("T2F", t2f(appointments=[appt("캡스톤 회의", day(1), "15:00", place="공학관 301")]), contains="캡스톤 회의")


def alarm_change(ref: str, kind: str, **kw: Any) -> dict:
    return {
        "target": "u0", "appointment_ref": ref, "type": kind, "date": None, "time": None, "intensity": None,
        "enabled": None, "save": "UNCONFIRMED", "shift": 0, **kw,
    }


def todo(title: str, kind: str = "TASK", due: str = "", ref: str = "", appointment_title: str = "") -> dict:
    return {"title": title, "type": kind, "due_date": due, "appointment_ref": ref, "appointment_title": appointment_title}


def t2(**kw: Any) -> dict:
    """끝 정리(T2) 답 — API 모양(대신 값: 글 ""·enum "NULL"·정수 0)"""
    base = {
        "schema_version": "2.0", "appointments": [], "todos": [], "importance_updates": [], "alarm_changes": [], "fact_feedback": [],
        "reason_tags": [], "prep_adjustment": None, "daily_record": {"sleep_time": "", "sleep_satisfaction": 0, "condition_note": ""},
        "safety_flag": False, "behavior": [], "alarm_feedback": [], "day_review": {"events": [], "memorable": ""},
        "mood_condition": {"mood": [], "valence": None, "fatigue": 0, "stress": 0, "causes": [], "source": "inferred"},
        "habit_signals": [], "goals_routine": {"goals": [], "wanted_routine": ""},
    }
    return {"json": {**base, **kw}}


RICH_T2 = t2(
    todos=[
        todo("발표 자료 정리", "TASK", day(1)),
        todo("노트북", "ITEM", day(1), appointment_title="팀플 발표"),
        todo("충전기", "ITEM", day(1)),
        todo("날짜 모르는 일", "TASK"),
    ],
    daily_record={"sleep_time": "00:30", "sleep_satisfaction": 4, "condition_note": "조금 피곤함"},
    day_review={"events": [{"text": "팀플 발표를 준비했다", "time": "20:00", "important": True, "source": "stated"}, {"text": "짐작한 일", "time": "", "important": False, "source": "inferred"}], "memorable": "팀플 발표를 준비했다"},
    mood_condition={"mood": ["tired", "calm"], "valence": 1, "fatigue": 3, "stress": 2, "causes": ["발표 준비"], "source": "stated"},
    goals_routine={"goals": [{"habit": "snooze_repeat", "goal_text": "알람 미루지 않기", "source": "stated"}], "wanted_routine": "아침 스트레칭"},
    habit_signals=[{"habit": "late_bedtime", "note": "늦게 잠", "date": day(0), "recurring": True, "source": "stated"}],
    fact_feedback=[{"fact_id": "f1", "status": "CONFIRMED", "value_time": "", "approx": False}],
    prep_adjustment={"direction": "MORE", "minutes": 10},
)
RICH_T2["json"]["appointments"] = [
    {"ref": "", "title": "캡스톤 회의", "date": day(1), "time": "15:00", "place": "", "importance": "NULL", "transport": "NULL", "repeat": "NULL", "save": "UNCONFIRMED", "unclear": ""}
]
T2_RULE = rule("T2", RICH_T2)
T5_RULE = rule("T5", {"json": {"diary": "오늘은 알고리즘 수업에 다녀오고 팀플 발표를 준비했다. 조금 피곤했지만 차분한 하루였다."}})
TALK_RULES = [NO_EXTRACT, NEUTRAL_T1, T2_RULE, T5_RULE]
DAY_TEXT = "오늘 수업 갔다 와서 팀플 발표 준비했어 내일 노트북 챙겨야 해"


def both(case: AiCase, note: str) -> list[AiCase]:
    """실패 경우 두 벌 — 서버 기본 설정(대체 모델)과 대체 모델을 끈 설정(설계로 다른 부분을 빼고 견줌)"""
    return [
        AiCase(**{**case.__dict__, "name": case.name + " [대체 모델 끔]", "fallback": False}),
        AiCase(**{**case.__dict__, "name": case.name + " [서버 기본]", "note": note}),
    ]


# ---------------------------------------------------------------------------
# ai-session
# ---------------------------------------------------------------------------


def session_cases() -> list[AiCase]:
    G = "ai-session"
    c: list[AiCase] = []

    def one(name: str, step: Step, **kw: Any) -> None:
        c.append(AiCase(G, name, [step], **kw))

    body = {"session_type": "BEFORE_SLEEP", "input_mode": "TEXT", "resume": True}
    one("토큰 없음(401)", Step("voice-session", None, body), note="verify_jwt 함수: Edge는 게이트웨이가 본문을 만듦 (README 알려진 차이)")
    one("틀린 토큰(401)", Step("voice-session", "bad", body), note="verify_jwt 함수: Edge는 게이트웨이가 본문을 만듦")
    one("빈 본문", Step("voice-session", "A", raw=b""))
    one("깨진 JSON", Step("voice-session", "A", raw=b"{nope"))
    one("본문이 배열", Step("voice-session", "A", []))
    one("session_type 없음", Step("voice-session", "A", {"input_mode": "TEXT"}))
    one("session_type AFTER_WAKE", Step("voice-session", "A", {**body, "session_type": "AFTER_WAKE"}))
    one("input_mode VOICE", Step("voice-session", "A", {**body, "input_mode": "VOICE"}))
    one("resume 글자", Step("voice-session", "A", {**body, "resume": "yes"}))
    one("칸 여러 개 틀림", Step("voice-session", "A", {"session_type": 3, "input_mode": 4, "resume": 5}))
    one("session_type만 (기본값)", Step("voice-session", "A", {"session_type": "BEFORE_SLEEP"}))
    one("GET(405)", Step("voice-session", "A", method="GET"))
    one("새 대화 — 기록 없음", room())
    one("새 대화 — 오늘 기록 · 내일 일정 (확인할 기록 · 서버 질문)", room(), setup=world())
    one("새 대화 — 다른 시간대 사용자(C)", room("C"))
    one(
        "서버 질문 — 오늘 이미 물었으면 안 물음", room(),
        setup=world() + f"insert into public.user_questions (question_id, user_id, channel, kind, subject_key, asked_at) values ({q(U(0x9001))}, '{{A}}', 'CHAT', 'PREP_CHECK', 'PREP_CHECK:x', now() - interval '1 minute');\n",
    )
    one("하루 5대화 상한 → 세션 없음", room(), setup=ended_rooms(5))
    one("하루 4대화면 새로 만듦", room(), setup=ended_rooms(4))
    one("AI 호출 300 상한 → 세션 없음", room(), setup=calls_today(300))
    one("AI 호출 299면 새로 만듦", room(), setup=calls_today(299))
    c.append(AiCase(G, "다시 부르면 이어 받음", [room(), room()], setup=world()))
    c.append(AiCase(G, "resume false → 새 대화방", [room(), room(resume=False)], setup=world()))
    c.append(AiCase(G, "Edge가 연 방을 이어 받음 (교차)", [room(on="edge"), turn(1, "오늘 좀 피곤했어", on="edge"), room()], setup=world(), rules=[NO_EXTRACT, NEUTRAL_T1]))
    c.append(AiCase(G, "어제 정리 안 된 방 → uncommitted", [room(on="edge"), turn(2, "오늘 좀 피곤했어", on="edge"), to_past(), room()], setup=world(), rules=[NO_EXTRACT, NEUTRAL_T1]))
    c.append(AiCase(G, "어제 방이 정리 끝(DONE)이면 uncommitted 아님", [*talked(DAY_TEXT, n=3), commit(on="edge"), to_past(), room()], setup=world(), rules=TALK_RULES))
    c.append(
        AiCase(
            G, "같은 방의 다음 구간 (카드 이어 받음)",
            [
                room(on="edge"), turn(4, "내일 오후 3시에 캡스톤 회의 있어", on="edge"),
                sql_step(f"update public.conversation_sessions set server_state = jsonb_set(jsonb_set(server_state, '{{day,review}}', to_jsonb('{day(-1)}'::text)), '{{day,morning}}', to_jsonb('{day(0)}'::text));"),
                room(),
            ],
            setup=world(), rules=[MEETING, NEUTRAL_T1],
        )
    )
    c.append(AiCase(G, "다른 사용자(B)는 A의 방을 안 이어 받음", [room(on="edge"), room("B")], setup=world()))
    return c


# ---------------------------------------------------------------------------
# ai-turn
# ---------------------------------------------------------------------------


def turn_cases() -> list[AiCase]:
    G = "ai-turn"
    c: list[AiCase] = []
    base_rules = [MEETING, NO_EXTRACT, NEUTRAL_T1]

    def flow(name: str, steps: list[Step], rules: list | None = None, setup: str | None = None, **kw: Any) -> None:
        c.append(AiCase(G, name, steps, setup=world() if setup is None else setup, rules=base_rules if rules is None else rules, **kw))

    # 인증 · 검사 (대화 없이)
    ok_body = {"session_id": OTHER_ID, "rev": 1, "client_turn_id": CT(10), "text": "안녕"}
    flow("토큰 없음(401)", [Step("voice-turn", None, ok_body)], note="verify_jwt 함수: Edge는 게이트웨이가 본문을 만듦")
    flow("틀린 토큰(401)", [Step("voice-turn", "bad", ok_body)], note="verify_jwt 함수: Edge는 게이트웨이가 본문을 만듦")
    flow("빈 본문", [Step("voice-turn", "A", raw=b"")])
    flow("깨진 JSON", [Step("voice-turn", "A", raw=b"{")])
    flow("본문 10만 자 넘음", [Step("voice-turn", "A", {**ok_body, "text": "가" * 100_000})])
    bad = [
        ("칸 없음", {}),
        ("session_id 모양", {**ok_body, "session_id": "abc"}),
        ("rev 음수", {**ok_body, "rev": -1}),
        ("rev 글자", {**ok_body, "rev": "1"}),
        ("rev 소수", {**ok_body, "rev": 1.5}),
        ("client_turn_id 없음", {k: v for k, v in ok_body.items() if k != "client_turn_id"}),
        ("셋 다 없음", {k: v for k, v in ok_body.items() if k != "text"}),
        ("text와 results 둘 다", {**ok_body, "results": {"cards": []}}),
        ("text null", {**ok_body, "text": None}),
        ("text 빈 글", {**ok_body, "text": ""}),
        ("text 공백만", {**ok_body, "text": "   "}),
        ("text 1001자", {**ok_body, "text": "가" * 1001}),
        ("text 이모지 501개(UTF-16 1002)", {**ok_body, "text": "😀" * 501}),
        ("spoken_reply 1001자", {**ok_body, "spoken_reply": "가" * 1001}),
        ("spoken_reply 숫자", {**ok_body, "spoken_reply": 3}),
        ("results가 글자", {**{k: v for k, v in ok_body.items() if k != "text"}, "results": "x"}),
        ("results READY인데 estimate 없음", {**{k: v for k, v in ok_body.items() if k != "text"}, "results": {"cards": [{"id": "c1", "status": "READY"}]}}),
        ("results 카드 번호 · 상태 틀림", {**{k: v for k, v in ok_body.items() if k != "text"}, "results": {"cards": [{"id": "z1", "status": "DONE", "error": "x" * 301}], "fixes": [{"id": "c1"}]}}),
        ("results 알람 시각 틀림", {**{k: v for k, v in ok_body.items() if k != "text"}, "results": {"cards": [{"id": "c1", "status": "READY", "estimate": {"alarms": [{"kind": "NAP", "at": "2026-01-01 07:00", "enabled": "y", "level": 9}], "level": 5}}]}}),
        ("results 카드 21개", {**{k: v for k, v in ok_body.items() if k != "text"}, "results": {"cards": [{"id": f"c{i}", "status": "FAILED"} for i in range(21)]}}),
        ("card_action 없는 동작", {**{k: v for k, v in ok_body.items() if k != "text"}, "card_action": {"id": "c1", "action": "DELETE"}}),
        ("card_action group_id 모양", {**{k: v for k, v in ok_body.items() if k != "text"}, "card_action": {"id": "c1", "action": "GROUP", "group_id": "x"}}),
        ("card_action 알람 9개", {**{k: v for k, v in ok_body.items() if k != "text"}, "card_action": {"id": "c1", "action": "SAVED", "alarms": [{"kind": "WAKE", "at": ts(1, "07:00"), "enabled": True}] * 9}}),
    ]
    for name, body in bad:
        flow(f"검사 — {name}", [Step("voice-turn", "A", body)])
    flow("없는 대화(404)", [Step("voice-turn", "A", ok_body)])
    flow("남의 대화(404)", [room(), turn(11, "안녕", user="B")])
    flow("rev 어긋남(409)", [room(), turn(12, "오늘 좀 피곤했어", rev=7)])
    flow("끝난 대화(409)", [room(), sql_step("update public.conversation_sessions set server_state = jsonb_set(server_state, '{ended}', 'true');"), turn(13, "안녕")])
    flow("서버 상태 없는 대화(404)", [Step("voice-turn", "A", {**ok_body, "session_id": U(0x8301)})], setup=world() + f"insert into public.conversation_sessions (session_id, user_id, session_type, input_mode) values ({q(U(0x8301))}, '{{A}}', 'BEFORE_SLEEP', 'TEXT');\n")

    # 글 대화
    flow("글 인사 — 추출 없이 답만", [room(), turn(20, "안녕")])
    flow("글 인사(이모지 · 문장부호)", [room(), turn(21, "고마워!! ㅎㅎ 😀")])
    flow("글 일반 말 — 추출 + 답", [room(), turn(22, "오늘 좀 피곤했어")])
    flow("글 일반 말 — 녹화 답 그대로 (가드 대조)", [room(), turn(23, "오늘 좀 피곤했어")], rules=[])
    flow("여러 턴 + 다시 보내기", [room(), turn(24, "오늘 좀 피곤했어"), turn(24, "오늘 좀 피곤했어", rev=1), turn(25, "발표 준비했어"), turn(24, "다른 말", rev=0)])
    flow("일정 → 카드 → 계산 결과 → 저장", [room(), turn(26, "내일 오후 3시에 캡스톤 회의 있어"), results(26), card(27, "SAVED"), turn(28, "고마워")])
    flow("일정 → 처리 중 같은 요청 다시 → 앱 일 그대로", [room(), turn(29, "내일 오후 3시에 캡스톤 회의 있어"), turn(29, "내일 오후 3시에 캡스톤 회의 있어", rev=1)])
    flow("일정 → 장소 필요 결과", [room(), turn(30, "내일 오후 3시에 캡스톤 회의 있어"), results(30, "NEEDS_PLACE"), results(31, cards=[{"id": "c1", "status": "READY", "estimate": card_estimate()}])])
    flow("일정 → 계산 실패 결과", [room(), turn(32, "내일 오후 3시에 캡스톤 회의 있어"), results(32, "FAILED", error="길찾기를 못 했어요")])
    flow("일정 → 카드 거절 (답 없음)", [room(), turn(33, "내일 오후 3시에 캡스톤 회의 있어"), results(33), card(34, "REJECTED"), card(35, "REJECTED"), card(34, "REJECTED")])
    flow("없는 카드(404)", [room(), turn(36, "오늘 좀 피곤했어"), card(37, "SAVED", "c9")])
    flow("결과에 모르는 카드 · 정정(404)", [room(), turn(38, "오늘 좀 피곤했어"), results(138, cards=[{"id": "c7", "status": "FAILED"}])])
    flow("말 없는 대화에 결과(400)", [room(), results(39, cards=[])])
    flow("계산에 울리지 않는 알람 · 범위 밖 시각 → 카드 FAILED", [room(), turn(40, "내일 오후 3시에 캡스톤 회의 있어"), results(40, cards=[{"id": "c1", "status": "READY", "estimate": {"alarms": [{"kind": "WAKE", "at": ts(40, "07:00"), "enabled": True}, {"kind": "ARRIVE", "at": ts(1, "14:50"), "enabled": True}], "level": 1}}])])
    flow("알람 당기기 → 카드", [room(), turn(41, "팀플 발표 준비 알람 10분 당겨줘"), results(41), card(42, "SAVED")], rules=[rule("T2F", t2f(alarm_changes=[alarm_change("a2", "PREPARE", shift=-10)]), contains="당겨줘"), NO_EXTRACT, NEUTRAL_T1])
    flow("알람 끄기 · 강도", [room(), turn(43, "내일 기상 알람 세게 하고 도착 알람은 꺼줘")], rules=[rule("T2F", t2f(alarm_changes=[alarm_change("a2", "WAKE", intensity="STRONG"), alarm_change("a2", "ARRIVE", enabled=False), alarm_change("a9", "WAKE", time="06:00")]), contains="세게"), NO_EXTRACT, NEUTRAL_T1])
    flow("친구 알람 바꾸기 거절", [room(), turn(44, "수연이 기상 알람 꺼줘")], rules=[rule("T2F", t2f(alarm_changes=[alarm_change("a2", "WAKE", target="u1", enabled=False)]), contains="수연"), NO_EXTRACT, NEUTRAL_T1])
    flow("기록 정정 → 정정 결과", [room(), turn(45, "아니야 8시 40분에 나갔어"), results(45)], rules=[rule("T2F", t2f(fact_feedback=[{"fact_id": "f2", "status": "CORRECTED", "value_time": "08:40", "approx": False}]), contains="나갔어"), NO_EXTRACT, NEUTRAL_T1])
    flow("기록 부정 → 정정 실패 결과", [room(), turn(46, "오늘 도착 기록은 틀렸어"), results(46, fixes_ok=False)], rules=[rule("T2F", t2f(fact_feedback=[{"fact_id": "f3", "status": "DENIED", "value_time": None, "approx": False}]), contains="틀렸어"), NO_EXTRACT, NEUTRAL_T1])
    flow("준비물 → 할 일 저장 · 같은 말 반복", [room(), turn(47, "내일 우산 챙겨야 돼"), turn(48, "내일 우산 챙겨야 돼 충전기도")], rules=[rule("T2F", t2f(items=[{"title": "우산", "date": day(1)}, {"title": "충전기", "date": day(1)}]), contains="챙겨야"), NO_EXTRACT, NEUTRAL_T1])
    flow("준비물 날짜 모름 · 지난 날짜", [room(), turn(49, "우산 챙겨야 하는데")], rules=[rule("T2F", t2f(items=[{"title": "우산", "date": ""}, {"title": "어제 것", "date": day(-1)}, {"title": "  ", "date": day(1)}]), contains="우산"), NO_EXTRACT, NEUTRAL_T1])
    flow("일정 날짜 모름 → 되물음", [room(), turn(50, "2시에 산책 약속 있어")], rules=[rule("T2F", t2f(appointments=[appt("산책", None, "14:00", unclear="날짜를 모름")]), contains="산책"), NO_EXTRACT, NEUTRAL_T1])
    flow("지난 시각 일정", [room(), turn(51, "어제 3시 회식")], rules=[rule("T2F", t2f(appointments=[appt("회식", day(-1), "15:00")]), contains="회식"), NO_EXTRACT, NEUTRAL_T1])
    flow("그룹 일정 → 그룹 고르기", [room(), turn(52, "캡스톤 그룹 회의 내일 오후 5시"), card(53, "GROUP", extra={"group_id": GROUP_ID}), card(54, "GROUP", extra={"group_id": None})], rules=[rule("T2F", t2f(appointments=[appt("캡스톤 그룹 회의", day(1), "17:00", place="도서관")]), contains="그룹 회의"), NO_EXTRACT, NEUTRAL_T1])
    flow("없는 그룹 이름", [room(), turn(55, "독서 그룹 약속 내일 오후 6시")], rules=[rule("T2F", t2f(appointments=[appt("독서 약속", day(1), "18:00")]), contains="독서"), NO_EXTRACT, NEUTRAL_T1])
    flow("나가기 전 할 일 + 기상 시각 답", [room(), turn(56, "내일 팀플 발표 가기 전에 과제 해야 해"), turn(57, "8시에 일어날게")], rules=[rule("T2F", t2f(pre_tasks=[{"title": "과제"}]), contains="과제"), rule("T2F", t2f(pre_tasks=[{"title": "과제"}], wake_reply={"choice": "TIME", "time": "08:00"}), contains="일어날게"), NO_EXTRACT, NEUTRAL_T1])
    flow("새 일정 + 할 일 → 계산 뒤 기상 확인", [room(), turn(58, "내일 오후 3시에 캡스톤 회의 있고 나가기 전에 과제 해야 해"), results(58)], rules=[rule("T2F", t2f(appointments=[appt("캡스톤 회의", day(1), "15:00", place="공학관")], pre_tasks=[{"title": "과제"}]), contains="캡스톤"), NO_EXTRACT, NEUTRAL_T1])
    flow("준비 시간 더", [room(), turn(59, "내일 준비 시간 10분 더 늘려줘")], rules=[rule("T2F", t2f(prep_adjustment={"direction": "MORE", "minutes": 10}), contains="준비 시간"), NO_EXTRACT, NEUTRAL_T1])
    flow("청하지 않은 준비 시간 변경", [room(), turn(60, "오늘 머리 감느라 늦었어")], rules=[rule("T2F", t2f(prep_adjustment={"direction": "MORE", "minutes": None}), contains="머리"), NO_EXTRACT, NEUTRAL_T1])
    flow("기본 알람 새로 만들기", [room(), turn(61, "내일 아침 6시 30분에 알람 맞춰줘"), results(61), card(62, "SAVED")], rules=[rule("T2F", t2f(alarm_new=[{"date": day(1), "time": "06:30", "ampm": True, "after": 0, "save": "UNCONFIRMED"}]), contains="알람 맞춰"), NO_EXTRACT, NEUTRAL_T1])
    flow("시각 없는 알람 → 되물음", [room(), turn(63, "알람 하나 맞춰줘")], rules=[rule("T2F", t2f(alarm_new=[{"date": "", "time": "", "ampm": False, "after": 0, "save": "UNCONFIRMED"}]), contains="알람 하나"), NO_EXTRACT, NEUTRAL_T1])
    flow("위험 신호", [room(), turn(64, "요즘 다 사라지고 싶어")], rules=[rule("T2F", t2f(safety_flag=True), contains="사라지고"), rule("T1", say("많이 힘들었겠다. 지금은 안전해?"))])
    flow("가드 — 저장했다는 답 → 다시 부름", [room(), turn(65, "오늘 좀 피곤했어")], rules=[NO_EXTRACT, rule("T1", say("일정을 저장해 뒀어요. 푹 쉬어요."), times=1), NEUTRAL_T1])
    flow("가드 — 두 번 다 걸림 → 지움 · 템플릿", [room(), turn(66, "오늘 좀 피곤했어")], rules=[NO_EXTRACT, rule("T1", say("일정을 저장해 뒀어요."))])
    flow("가드 — 기록에 없는 시각 · 질문 두 개", [room(), turn(67, "오늘 좀 피곤했어")], rules=[NO_EXTRACT, rule("T1", say("오늘 새벽 3시 12분에 잤죠? 왜 늦게 잤어요? 내일은 뭐 해요?", [{"type": "REFLECT", "ref": None}, {"type": "OTHER_Q", "ref": None}]))])
    flow("외국 글자 섞인 답 → 다시 만듦", [room(), turn(68, "캡스톤 회의 준비했어")], rules=[NO_EXTRACT, rule("T1", say("캡ス톤 회의 준비 수고했어."), times=1), rule("T1", say("캡스톤 회의 준비 수고했어."))])
    flow("외국 글자 섞인 답 — 고칠 수 없음", [room(), turn(69, "오늘 좀 피곤했어")], rules=[NO_EXTRACT, rule("T1", say("오늘 정말 疲れた 했겠다."))])
    flow("추출 답에 외국 글자(고침)", [room(), turn(70, "내일 오후 3시에 캡스톤 회의 있어")], rules=[rule("T2F", t2f(appointments=[appt("캡ス톤 회의", day(1), "15:00")]), contains="캡스톤"), NEUTRAL_T1])
    flow("사용자가 쓴 외국 글자는 그대로", [room(), turn(71, "내일 3시에 スタバ에서 약속")], rules=[rule("T2F", t2f(appointments=[appt("스타벅스 약속", day(1), "15:00", place="スタバ")]), contains="スタバ"), rule("T1", say("スタバ 약속이구나."))])
    flow("대화 끝 답(end)", [room(), turn(72, "이제 잘게 그만 얘기할래")], rules=[NO_EXTRACT, rule("T1", say("잘 자요.", end=True))])

    # 상한
    flow("말 상한 100", [room(), sql_step("update public.conversation_sessions set server_state = jsonb_set(server_state, '{counts,user_turns}', '100');"), turn(73, "오늘 좀 피곤했어")])
    flow("하루 AI 호출 300 상한", [room(), sql_step(calls_today(300)), turn(74, "오늘 좀 피곤했어")])
    flow("하루 AI 호출 299", [room(), sql_step(calls_today(299)), turn(75, "오늘 좀 피곤했어")])

    # 음성 차례 (Gemini Live 받아쓴 글 + 소리로 한 답)
    flow("음성 — 일정 아님 (추출만)", [room(), turn(80, "오늘 좀 피곤했어", "그랬구나 오늘은 일찍 쉬어")])
    flow("음성 — Live 답 빈 글", [room(), turn(81, "오늘 좀 피곤했어", "")])
    flow("음성 — Live 답 공백", [room(), turn(82, "오늘 좀 피곤했어", "   ")])
    flow("음성 — 인사 (호출 없음)", [room(), turn(83, "잘 자", "잘 자요")])
    flow("음성 — 날짜 모르는 일정 → ask", [room(), turn(84, "초롱이랑 2시에 산책 약속 있어", "산책 좋겠다")], rules=[rule("T2F", t2f(appointments=[appt("산책", None, "14:00", unclear="날짜를 모름")]), contains="산책"), NO_EXTRACT, NEUTRAL_T1])
    flow("음성 — 일정 → 카드 → 결과 → 저장", [room(), turn(85, "내일 오후 3시에 캡스톤 회의 있어", "알겠어 캡스톤 회의"), results(85), card(86, "SAVED"), turn(87, "응 고마워", "천만에")])
    flow("음성 — 일정 → 할 일 → 기상 되물음(ask)", [room(), turn(88, "내일 오후 3시에 캡스톤 회의 있고 나가기 전에 과제 해야 해", "알겠어"), results(88)], rules=[rule("T2F", t2f(appointments=[appt("캡스톤 회의", day(1), "15:00", place="공학관")], pre_tasks=[{"title": "과제"}]), contains="캡스톤"), NO_EXTRACT, NEUTRAL_T1])
    flow("음성 — 받아쓴 글에 가나", [room(), turn(89, "캡ス톤 회의 있어 내일 세 시", "알겠어")], rules=[rule("T2F", t2f(appointments=[appt("캡스톤 회의", day(1), "15:00")]), contains="회의"), NEUTRAL_T1])
    # 앱의 음성 차례 모양 — 받아쓴 글 · Live 답을 1000자(UTF-16)에서 자름 (mobile features/voice/real.ts sayVoice)
    long_heard = ("오늘 발표 준비했어 " + "그리고 " * 400)[:1000]
    flow("음성 — 앱 상한 1000자 받아쓴 글", [room(), turn(95, long_heard, ("그랬구나 " * 300)[:1000])])
    flow("음성 — 1000자에서 이모지 가운데가 잘린 글(짝 없는 서러게이트)", [room(), turn(96, long_heard[:999] + "\ud83d", "그래")])
    flow("글과 음성 섞어 여러 턴", [room(), turn(90, "오늘 좀 피곤했어"), turn(91, "발표 준비했어", "수고했어"), turn(92, "안녕")])
    flow("Edge 방에 서버가 이어 말함 (교차)", [room(on="edge"), turn(93, "내일 오후 3시에 캡스톤 회의 있어", on="edge"), results(93), card(94, "SAVED")])

    # 모델 실패 — 대체 모델을 끈 벌 · 서버 기본 벌
    fail_note = "서버는 처음 모델이 실패하면 대체 모델(gemini-3.8-flash)로 한 번 더 (안전장치 설계) — 요청 · attempts · flags가 다름"

    def fail_flow(name: str, point: str, reply: dict, text: str = "오늘 좀 피곤했어", extra_steps: list | None = None, note: str = fail_note, **rule_kw: Any) -> None:
        rules = [rule(point, reply, **rule_kw), MEETING, NO_EXTRACT, NEUTRAL_T1]
        steps = [room(), turn(100, text), *(extra_steps or [])]
        c.extend(both(AiCase(G, name, steps, setup=world(), rules=rules), note))

    retry_same = [turn(100, "오늘 좀 피곤했어", rev=1)]
    fail_flow("T1 500 → LLM_UNAVAILABLE, 같은 요청 다시 → 답만", "T1", {"status": 500}, extra_steps=retry_same, times=2)
    fail_flow("T1 503 한 번 → 다시 해서 성공", "T1", {"status": 503}, times=1)
    fail_flow("T1 429 retryDelay 1초", "T1", {"status": 429, "error": {"error": {"code": 429, "message": "quota", "details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "1s"}]}}})
    fail_flow("T1 429 기다릴 시간 없음", "T1", {"status": 429})
    fail_flow("T1 429 retry-after 30초", "T1", {"status": 429, "headers": {"retry-after": "30"}})
    fail_flow("T1 400", "T1", {"status": 400, "error": {"error": {"code": 400, "message": "Invalid argument"}}})
    fail_flow("T1 400 API key", "T1", {"status": 400, "error": {"error": {"code": 400, "message": "API key not valid"}}})
    fail_flow("T1 403", "T1", {"status": 403})
    fail_flow("T1 404", "T1", {"status": 404})
    fail_flow("T1 500 본문이 JSON 아님", "T1", {"status": 500, "raw": "<html>oops</html>"})
    fail_flow("T1 거절(SAFETY)", "T1", {"finish": "SAFETY"})
    fail_flow("T1 차단(promptFeedback)", "T1", {"block": "PROHIBITED_CONTENT"})
    fail_flow("T1 MAX_TOKENS", "T1", {"finish": "MAX_TOKENS"})
    fail_flow("T1 모르는 finishReason", "T1", {"finish": "OTHER"})
    fail_flow("T1 빈 답", "T1", {"text": ""})
    fail_flow("T1 JSON 아님", "T1", {"text": "그냥 글"})
    fail_flow("T1 스키마 틀림", "T1", {"json": {"reply": 1, "acts": "x"}})
    fail_flow("T1 응답 본문이 JSON 아님(200)", "T1", {"raw": "not json"})
    fail_flow("T1 연결 끊김", "T1", {"drop": True})
    fail_flow("T2F 500 + 일정 글 → extract_failed", "T2F", {"status": 500}, text="내일 오후 3시에 캡스톤 회의 있어", extra_steps=[turn(100, "내일 오후 3시에 캡스톤 회의 있어", rev=1)], times=2)
    fail_flow("T2F 500 + 일반 글 → 답은 함", "T2F", {"status": 500})
    fail_flow("T2F JSON 아님 + 일정 글", "T2F", {"text": "{"}, text="내일 시험 있어")
    fail_flow("T2F 거절 + 일반 글", "T2F", {"finish": "SAFETY"})
    fail_flow("T2F 스키마 틀림 + 일반 글", "T2F", {"json": {"appointments": "x"}})
    fail_flow("T2F 400 + 음성 차례", "T2F", {"status": 400})
    c.extend(both(AiCase(G, "T2F 500 + 음성 차례 → notice", [room(), turn(101, "내일 오후 3시에 캡스톤 회의 있어", "알겠어")], setup=world(), rules=[rule("T2F", {"status": 500}), NEUTRAL_T1]), fail_note))
    c.extend(both(AiCase(G, "T1 500 + results (owed)", [room(), turn(102, "내일 오후 3시에 캡스톤 회의 있어"), results(102), results(102)], setup=world(), rules=[MEETING, rule("T1", {"status": 500}, times=2), NEUTRAL_T1]), fail_note))
    c.extend(both(AiCase(G, "T1 500 + card_action (owed)", [room(), turn(103, "내일 오후 3시에 캡스톤 회의 있어"), results(103), card(104, "SAVED"), card(104, "SAVED")], setup=world(), rules=[MEETING, rule("T1", say("카드를 확인해 주세요."), times=1), rule("T1", {"status": 500}, times=2), NEUTRAL_T1]), fail_note))
    c.extend(both(AiCase(G, "가드 다시 부르기가 실패", [room(), turn(105, "오늘 좀 피곤했어")], setup=world(), rules=[NO_EXTRACT, rule("T1", say("일정을 저장해 뒀어요."), times=1), rule("T1", {"status": 500})]), fail_note))

    # 시간 초과 (결정적: 답을 늦게 보냄)
    slow = "시간 제한: Edge T1 20초 · T2F 15초, 서버는 대화 지점 8초 · 한 턴 15초 + 4초 뒤 대체 모델 헤징 (안전장치 설계)"
    c.extend(both(AiCase(G, "T1 10초 늦은 답 (Edge 제한 안, 서버 8초 밖)", [room(), turn(110, "오늘 좀 피곤했어")], setup=world(), rules=[NO_EXTRACT, rule("T1", {"delay": 10})]), slow))
    c.extend(both(AiCase(G, "T1 6초 늦은 답 (두 제한 안, 서버 헤징 시점 밖)", [room(), turn(111, "오늘 좀 피곤했어")], setup=world(), rules=[NO_EXTRACT, rule("T1", {"delay": 6})]), slow))
    c.append(AiCase(G, "T2F 17초 늦음 + 일정 글 (둘 다 시간 초과) [대체 모델 끔]", [room(), turn(112, "내일 오후 3시에 캡스톤 회의 있어")], setup=world(), rules=[rule("T2F", {"delay": 17}), NEUTRAL_T1], fallback=False, note=slow))
    c.append(AiCase(G, "T1 45초 늦음 (둘 다 시간 초과) [대체 모델 끔]", [room(), turn(113, "안녕")], setup=world(), rules=[rule("T1", {"delay": 45})], fallback=False, note=slow))

    # 키 없음 · 사용량 관문 (프로필)
    c.append(AiCase(G, "키 없음 — 글(503)", [room(), turn(120, "오늘 좀 피곤했어")], setup=world(), profile="nokey"))
    c.append(AiCase(G, "키 없음 — 음성(503)", [room(), turn(121, "오늘 좀 피곤했어", "그래")], setup=world(), profile="nokey"))
    c.append(AiCase(G, "키 없음 — 카드 버튼 (말 없는 대화)", [room(), card(122, "REJECTED", "c1")], setup=world(), profile="nokey"))
    c.append(AiCase(G, "사용량 TPM — 글(502 RATE_LIMITED)", [room(), turn(123, "오늘 좀 피곤했어")], setup=world(), profile="quota-tpm"))
    c.append(AiCase(G, "사용량 TPM — 음성은 말만 남김", [room(), turn(124, "내일 오후 3시에 캡스톤 회의 있어", "알겠어")], setup=world(), profile="quota-tpm"))
    c.append(AiCase(G, "사용량 TPM — 인사 글", [room(), turn(125, "안녕")], setup=world(), profile="quota-tpm"))
    c.append(AiCase(G, "사용량 RPD — 글은 오늘 끝 안내", [room(), turn(126, "오늘 좀 피곤했어")], setup=world(), profile="quota-rpd"))
    return c


# ---------------------------------------------------------------------------
# ai-commit
# ---------------------------------------------------------------------------


def commit_cases() -> list[AiCase]:
    G = "ai-commit"
    c: list[AiCase] = []

    def flow(name: str, steps: list[Step], rules: list | None = None, setup: str | None = None, **kw: Any) -> None:
        c.append(AiCase(G, name, steps, setup=world() if setup is None else setup, rules=TALK_RULES if rules is None else rules, **kw))

    sid = {"session_id": OTHER_ID}
    flow("토큰 없음(401)", [Step("voice-commit", None, sid)])
    flow("틀린 토큰(401)", [Step("voice-commit", "bad", sid)])
    flow("anon 키만(401)", [Step("voice-commit", None, sid, headers={"apikey": "anon-placeholder"})])
    flow("빈 본문", [Step("voice-commit", "A", raw=b"")])
    flow("깨진 JSON", [Step("voice-commit", "A", raw=b"[1,")])
    for name, body in [
        ("session_id 없음", {}),
        ("session_id 모양", {"session_id": "x"}),
        ("rejected_cards 글자", {**sid, "rejected_cards": "c1"}),
        ("rejected_cards 모양", {**sid, "rejected_cards": ["x1"]}),
        ("rejected_cards 51개", {**sid, "rejected_cards": [f"c{i}" for i in range(51)]}),
        ("refresh 글자", {**sid, "refresh": "true"}),
    ]:
        flow(f"검사 — {name}", [Step("voice-commit", "A", body)])
    flow("없는 대화(404)", [Step("voice-commit", "A", sid)])
    flow("남의 대화(404)", [*talked(DAY_TEXT, n=200), commit(user="B")])
    flow("말 없는 대화 → SKIPPED", [room(on="edge"), commit()])
    flow("정리 DONE (할 일 · 기록 · 일기)", [*talked(DAY_TEXT, n=201), commit()])
    flow("정리 DONE → 다시 보내기", [*talked(DAY_TEXT, n=202), commit(), commit()])
    flow("정리 DONE → 말 더 하고 다시 정리", [*talked(DAY_TEXT, n=203), commit(), room(on="edge"), turn(204, "그리고 내일 도서관 갈 거야", on="edge", index=3), commit()])
    flow("서버가 연 방 · 말 · 정리 (처음부터)", [room(), turn(205, DAY_TEXT), commit()])
    flow("서버가 연 음성 대화 정리 (input_modes)", [room(), turn(206, DAY_TEXT, "수고했어"), turn(207, "안녕"), commit()])
    flow("녹화 답 T2 · T5", [*talked(DAY_TEXT, n=208), commit()], rules=[NO_EXTRACT, NEUTRAL_T1])
    flow("거절 카드 반영", [room(on="edge"), turn(209, "내일 오후 3시에 캡스톤 회의 있어", on="edge"), results(209, on="edge"), commit(rejected_cards=["c1", "c9", "c1"])], rules=[MEETING, *TALK_RULES])
    flow("refresh — 정리 전이면 SKIPPED", [*talked(DAY_TEXT, n=210), commit(refresh=True)])
    flow("refresh — 정리 뒤 바뀐 것 없음", [*talked(DAY_TEXT, n=211), commit(on="edge"), commit(refresh=True)])
    flow("refresh — 카드 저장 뒤 일기 다시", [room(on="edge"), turn(212, "내일 오후 3시에 캡스톤 회의 있어", on="edge"), results(212, on="edge"), commit(on="edge"), room(on="edge"), card(213, "SAVED", on="edge", index=4), commit(refresh=True)], rules=[MEETING, *TALK_RULES])
    flow("refresh — 말이 늘었으면 SKIPPED", [*talked(DAY_TEXT, n=214), commit(on="edge"), room(on="edge"), turn(215, "발표 준비 더 했어", on="edge", index=3), commit(refresh=True)])
    flow("T5 빈 일기 → 대체 문장", [*talked(DAY_TEXT, n=216), commit()], rules=[NO_EXTRACT, NEUTRAL_T1, T2_RULE, rule("T5", {"json": {"diary": "  "}})])
    flow("위험 대화 → 일기 없음", [*talked(DAY_TEXT, n=217), commit()], rules=[NO_EXTRACT, NEUTRAL_T1, rule("T2", t2(safety_flag=True, todos=[todo("산책", "TASK", day(1))])), T5_RULE])
    flow("뽑을 것 없음", [*talked("음 그냥", n=218), commit()], rules=[NO_EXTRACT, NEUTRAL_T1, rule("T2", t2()), T5_RULE])
    flow(
        "고친 일기는 안 덮음", [*talked(DAY_TEXT, n=219), commit()],
        setup=world() + f"insert into public.daily_journals (journal_id, user_id, record_date, ai_summary, edited_summary, is_edited, generated_at) values ({q(U(0x5201))}, '{{A}}', {q(day(0))}, '예전 일기', '내가 고친 일기', true, {q(ts(-1, '23:00'))});\n",
    )
    flow(
        "있는 생활 기록 값은 그대로 · 있는 할 일 · 일기 갱신", [*talked(DAY_TEXT, n=220), commit()],
        setup=world()
        + f"update public.daily_records set sleep_at = {q(ts(0, '00:10'))}, condition_note = '직접 적음' where record_id = {q(U(0x5101))};\n"
        + f"insert into public.daily_journals (journal_id, user_id, record_date, ai_summary, generated_at) values ({q(U(0x5202))}, '{{A}}', {q(day(0))}, '앞서 만든 일기', {q(ts(-1, '23:00'))});\n"
        + f"insert into public.todos (todo_id, user_id, title, todo_type, due_date, created_at) values ({q(U(0x5002))}, '{{A}}', '발표 자료 정리', 'TASK', {q(day(1))}, {q(ts(-1, '20:00'))});\n",
    )
    flow("기록 대상 아닌 사용자(B)는 io 없음", [room("B", on="edge"), turn(221, DAY_TEXT, user="B", on="edge"), commit(user="B")], setup="")
    flow("처리 중(RUNNING) → 그대로", [*talked(DAY_TEXT, n=222), sql_step("update public.conversation_sessions set server_state = jsonb_set(server_state, '{commit}', jsonb_build_object('status','RUNNING','attempts',1,'started_at', to_jsonb(now()),'finished_at',null,'extract',null,'out',null,'error',null));"), commit()])
    flow("오래된 RUNNING(2분 전) → 다시 처리", [*talked(DAY_TEXT, n=223), sql_step("update public.conversation_sessions set server_state = jsonb_set(server_state, '{commit}', jsonb_build_object('status','RUNNING','attempts',1,'started_at', to_jsonb(now() - interval '2 minutes'),'finished_at',null,'extract',null,'out',null,'error',null));"), commit()])
    flow(
        "정리 중 새 말 → STALE", [*talked(DAY_TEXT, n=224), Step("voice-commit", "A", lambda ctx: {"session_id": ctx.body(0).get("session_id")}, during=(2.5, "update public.conversation_sessions set server_state = jsonb_set(jsonb_set(server_state, '{counts,user_turns}', to_jsonb((server_state->'counts'->>'user_turns')::int + 1)), '{rev}', to_jsonb((server_state->>'rev')::int + 1));"))],
        rules=[NO_EXTRACT, NEUTRAL_T1, rule("T2", {**RICH_T2, "delay": 5}), T5_RULE],
    )
    flow(
        "앞 구간부터 정리 (같은 방 두 구간)",
        [*talked(DAY_TEXT, n=225), sql_step(f"update public.conversation_sessions set server_state = jsonb_set(jsonb_set(server_state, '{{day,review}}', to_jsonb('{day(-1)}'::text)), '{{day,morning}}', to_jsonb('{day(0)}'::text));"), room(on="edge"), turn(226, "오늘은 도서관에 갔어", on="edge", index=2), commit(index=2)],
    )
    # 모델 실패
    fail_note = "서버는 처음 모델이 실패하면 대체 모델로 한 번 더 · T2 시간 초과 다시 보내기는 안 함 (안전장치 설계)"
    c.extend(both(AiCase(G, "T2 가 할 일 제목 외국 글자 → BAD_OUTPUT", [*talked(DAY_TEXT, n=227), commit()], setup=world(), rules=[NO_EXTRACT, NEUTRAL_T1, rule("T2", t2(todos=[todo("勉強", "TASK", day(1))])), T5_RULE]), fail_note))

    def fail(name: str, rules: list, steps: list[Step], note: str = fail_note) -> None:
        c.extend(both(AiCase(G, name, steps, setup=world(), rules=[NO_EXTRACT, NEUTRAL_T1, *rules, T2_RULE, T5_RULE]), note))

    fail("T2 500 → 502 · FAILED, 다시 → DONE", [rule("T2", {"status": 500}, times=2)], [*talked(DAY_TEXT, n=230), commit(), commit()])
    fail("T2 400", [rule("T2", {"status": 400})], [*talked(DAY_TEXT, n=231), commit()])
    fail("T2 거절", [rule("T2", {"finish": "SAFETY"})], [*talked(DAY_TEXT, n=232), commit()])
    fail("T2 스키마 틀림", [rule("T2", {"json": {"schema_version": "x"}})], [*talked(DAY_TEXT, n=233), commit()])
    fail("T2 MAX_TOKENS", [rule("T2", {"finish": "MAX_TOKENS"})], [*talked(DAY_TEXT, n=234), commit()])
    fail("T5 500 → PARTIAL, 다시 → DONE", [rule("T5", {"status": 500}, times=2)], [*talked(DAY_TEXT, n=235), commit(), commit()])
    fail("T5 JSON 아님 → PARTIAL", [rule("T5", {"text": "일기"})], [*talked(DAY_TEXT, n=236), commit()])
    c.extend(both(AiCase(G, "T2 21초 늦은 답", [*talked(DAY_TEXT, n=237), commit()], setup=world(), rules=[NO_EXTRACT, NEUTRAL_T1, rule("T2", {**RICH_T2, "delay": 21}, times=1), T2_RULE, T5_RULE]), "Edge T2는 19초 시간 초과 뒤 다시 보냄, 서버는 대체 모델 (시간 초과는 다시 안 보냄)"))

    # 서비스 키 — 자동 정리
    flow("자동 정리 — 어제 방 DONE", [*talked(DAY_TEXT, n=250), to_past(), auto()])
    flow("자동 정리 — 대상 없음", [auto()])
    flow("자동 정리 — 오늘 방은 아직", [*talked(DAY_TEXT, n=251), auto()])
    flow("자동 정리 — 본문 무시", [*talked(DAY_TEXT, n=252), to_past(), Step("voice-commit", "service", raw=b"not json", wait=True)])
    flow("자동 정리 — 정리 끝난 방은 건너뜀", [*talked(DAY_TEXT, n=253), commit(on="edge"), to_past(), auto()])
    flow("자동 정리 — 정리 뒤 말이 늘면 다시", [*talked(DAY_TEXT, n=254), commit(on="edge"), room(on="edge"), turn(255, "발표 끝났어", on="edge", index=3), to_past(), auto()])
    flow("자동 정리 — 방금 실패는 쉬었다 다시", [*talked(DAY_TEXT, n=256), to_past(), sql_step("update public.conversation_sessions set server_state = jsonb_set(server_state, '{commit}', jsonb_build_object('status','FAILED','attempts',1,'started_at', to_jsonb(now()),'finished_at', to_jsonb(now()),'extract',null,'out',null,'error','UPSTREAM'));"), auto()])
    flow("자동 정리 — 31분 지난 실패는 다시", [*talked(DAY_TEXT, n=257), to_past(), sql_step("update public.conversation_sessions set server_state = jsonb_set(server_state, '{commit}', jsonb_build_object('status','FAILED','attempts',1,'started_at', to_jsonb(now() - interval '32 minutes'),'finished_at', to_jsonb(now() - interval '31 minutes'),'extract',null,'out',null,'error','UPSTREAM'));"), auto()])
    many: list[Step] = []
    for i in range(4):
        many += [room(resume=False, on="edge"), turn(260 + i, DAY_TEXT, on="edge", index=i * 2)]
    # 네 방을 만든 뒤 한꺼번에 옮김 — 중간 voice-session의 uncommitted 목록은 순서가 정해지지 않은 조회라(원본에 정렬 없음) 비게 둠
    flow("자동 정리 — 한 번에 3개까지", [*many, to_past(), auto()])
    flow("자동 정리 — 두 번 부름", [*talked(DAY_TEXT, n=270), to_past(), auto(), auto()])
    flow("자동 정리 — 옛 service_role 키", [*talked(DAY_TEXT, n=271), to_past(), auto("legacy")], note="서버의 서비스 키는 SUPABASE_SECRET_KEY 하나, Edge는 옛 키 · 새 키 모두 (설정 차이)")
    c.extend(both(AiCase(G, "자동 정리 — T2 500 → FAILED", [*talked(DAY_TEXT, n=272), to_past(), auto()], setup=world(), rules=[NO_EXTRACT, NEUTRAL_T1, rule("T2", {"status": 500}), T5_RULE]), fail_note))

    c.append(AiCase(G, "키 없음 — 본인 길(503) · FAILED", [*talked(DAY_TEXT, n=280), commit()], setup=world(), rules=TALK_RULES, profile="nokey", note="앞 대화는 Edge(키 없음)라 첫 마디만 — SKIPPED"))
    c.append(AiCase(G, "키 없음 — 말 있는 방 정리", [room(on="edge"), sql_step("update public.conversation_sessions set server_state = jsonb_set(server_state, '{counts,user_turns}', '1');"), commit()], setup=world(), profile="nokey"))
    c.append(AiCase(G, "키 없음 — 자동 정리는 아무것도 안 함", [room(on="edge"), sql_step("update public.conversation_sessions set server_state = jsonb_set(server_state, '{counts,user_turns}', '1');"), to_past(), auto()], setup=world(), profile="nokey"))
    c.append(AiCase(G, "사용량 TPM — 정리 502 RATE_LIMITED", [room(on="edge"), sql_step("update public.conversation_sessions set server_state = jsonb_set(server_state, '{counts,user_turns}', '1');"), commit()], setup=world(), profile="quota-tpm"))
    return c


# ---------------------------------------------------------------------------
# ai-live
# ---------------------------------------------------------------------------


def routines() -> str:
    steps = [{"order": 2, "title": "스트레칭", "minutes": 5.4}, {"order": 1, "title": " 물 마시기 ", "minutes": 1}, {"order": 3, "title": "", "minutes": 3}, {"order": 4, "title": "세수", "minutes": -1}]
    odd = [{"title": "하나", "minutes": "3"}, "문자열", None, {"order": 1, "title": "둘", "minutes": 0.2}, {"order": "x", "title": "셋"}]
    rows = [
        (ROUTINE_ID, "A", "아침 루틴", "개운하게", steps, True),
        (ROUTINE_OFF, "A", "꺼진 루틴", None, steps, False),
        (ROUTINE_EMPTY, "A", "빈 루틴", None, [{"title": "  "}], True),
        (ROUTINE_B, "B", "B 루틴", None, steps, True),
        (ROUTINE_ODD, "A", "모양 섞인 루틴", "", odd, True),
    ]
    return "".join(
        f"insert into public.routines (routine_id, user_id, title, goal, steps, is_active) values ({q(rid)}, '{{{u}}}', {q(title)}, {'null' if goal is None else q(goal)}, {js(st)}, {str(active).lower()});\n"
        for rid, u, title, goal, st, active in rows
    )


def next_alarm() -> str:
    """지금부터 4 · 5시간 뒤의 준비 · 출발 알람과 그 일정 (routine-live-token이 12시간 안의 켜진 알람을 지침에 붙임). 시각은 파일을 읽을 때 정함"""
    base = NOW.replace(second=0, microsecond=0)
    out = fx.appointment(0x1301, fx.A, (base + timedelta(hours=6)).isoformat(), title="아침 수업", dest="공학관")
    out += fx.participant(0x2301, 0x1301, fx.A)
    out += fx.alarm(0x3301, 0x2301, fx.A, "DEPARTURE", (base + timedelta(hours=5)).isoformat())
    out += fx.alarm(0x3302, 0x2301, fx.A, "PREPARE", (base + timedelta(hours=4)).isoformat(), enabled=False)
    return out


def live_cases() -> list[AiCase]:
    G = "ai-live"
    c: list[AiCase] = []

    def flow(name: str, steps: list[Step], **kw: Any) -> None:
        kw.setdefault("setup", world() + routines())
        c.append(AiCase(G, name, steps, **kw))

    V, R = "voice-live-token", "routine-live-token"
    jwt_note = "verify_jwt 함수: Edge는 게이트웨이가 본문을 만듦"
    flow("대화 — 토큰 없음(401)", [Step(V, None)], note=jwt_note)
    flow("대화 — 틀린 토큰(401)", [Step(V, "bad")], note=jwt_note)
    flow("대화 — 본문 없음", [Step(V, "A")])
    flow("대화 — 빈 객체", [Step(V, "A", {})])
    flow("대화 — 본문 null", [Step(V, "A", raw=b"null")])
    flow("대화 — 깨진 JSON", [Step(V, "A", raw=b"{x")])
    flow("대화 — session_id 모양 틀림", [Step(V, "A", {"session_id": "abc"})])
    flow("대화 — 없는 대화", [Step(V, "A", {"session_id": OTHER_ID})])
    flow("대화 — 첫 마디만 있는 방", [room(on="edge"), Step(V, "A", lambda ctx: {"session_id": ctx.body(0).get("session_id")})])
    flow("대화 — 앞 대화(글 · 음성) 붙임", [room(on="edge"), turn(300, "오늘 좀 피곤했어", on="edge"), turn(301, "발표 준비했어", "수고했어", on="edge"), Step(V, "A", lambda ctx: {"session_id": ctx.body(0).get("session_id")})], rules=[NO_EXTRACT, NEUTRAL_T1])
    flow("대화 — 남의 방은 앞 대화 없이", [room(on="edge"), turn(302, "비밀 이야기", on="edge"), Step(V, "B", lambda ctx: {"session_id": ctx.body(0).get("session_id")})], rules=[NO_EXTRACT, NEUTRAL_T1])
    long_turns = [{"n": i, "role": "user" if i % 2 else "ai", "text": f"{i}번째 말 " + ("긴" * 320 if i == 20 else ""), "at": ts(0, "05:00")} for i in range(26)]
    long_turns += [{"n": 26, "role": "user", "text": "a" * 299 + "😀 뒤", "at": ts(0, "05:01")}, {"n": 27, "role": "ai", "text": "   ", "at": ts(0, "05:01")}, {"n": 28, "role": "user", "text": "  줄\n바꿈  ", "at": ts(0, "05:01")}]
    sid_long, sql_long = seeded_room(1, long_turns, review=day(-1))
    flow("대화 — 20줄 · 300자 자르기 · 어제 기준일", [Step(V, "A", {"session_id": sid_long})], setup=sql_long)
    sid_prev, sql_prev = seeded_room(2, [{"n": 0, "role": "user", "text": "앞 구간 말", "at": ts(0, "05:00")}], review=day(-1))
    sid_next, sql_next = seeded_room(3, [{"n": 0, "role": "user", "text": "뒤 구간 말", "at": ts(0, "06:00")}], extra={"prev_session_id": sid_prev})
    flow("대화 — 앞 구간까지 붙임", [Step(V, "A", {"session_id": sid_next})], setup=sql_prev + sql_next)
    sid_gone, sql_gone = seeded_room(4, [{"n": 0, "role": "user", "text": "말", "at": ts(0, "06:00")}], extra={"prev_session_id": U(0x8999)})
    flow("대화 — 앞 구간을 못 읽으면 이 구간만", [Step(V, "A", {"session_id": sid_gone})], setup=sql_gone)
    flow("대화 — Google 500(503)", [Step(V, "A")], rules=[rule("LIVE", {"status": 500})])
    flow("대화 — Google 429(503)", [Step(V, "A")], rules=[rule("LIVE", {"status": 429})])
    flow("대화 — Google 400(503)", [Step(V, "A")], rules=[rule("LIVE", {"status": 400})])
    flow("대화 — 답에 name 없음(503)", [Step(V, "A")], rules=[rule("LIVE", {"name": None})])
    flow("대화 — 답 name 빈 글(503)", [Step(V, "A")], rules=[rule("LIVE", {"name": ""})])
    flow("대화 — 답이 JSON 아님(500)", [Step(V, "A")], rules=[rule("LIVE", {"raw": "oops"})])
    flow("대화 — 답이 null(500)", [Step(V, "A")], rules=[rule("LIVE", {"raw": "null"})])
    flow("대화 — 연결 끊김(503)", [Step(V, "A")], rules=[rule("LIVE", {"drop": True})])
    flow("대화 — 12초 늦은 답", [Step(V, "A")], rules=[rule("LIVE", {"delay": 12})], note="서버는 Live 토큰 시간 제한 10초 (안전장치), Edge는 제한 없음")
    flow("대화 — 키 없음(503)", [Step(V, "A")], profile="nokey")

    flow("루틴 — 토큰 없음(401)", [Step(R, None, {"routine_id": ROUTINE_ID})], note=jwt_note)
    flow("루틴 — 빈 본문", [Step(R, "A", raw=b"")])
    flow("루틴 — routine_id 없음", [Step(R, "A", {})])
    flow("루틴 — routine_id 모양", [Step(R, "A", {"routine_id": "1"})])
    flow("루틴 — 없는 루틴(404)", [Step(R, "A", {"routine_id": OTHER_ID})])
    flow("루틴 — 남의 루틴(404)", [Step(R, "A", {"routine_id": ROUTINE_B})])
    flow("루틴 — 꺼진 루틴(404)", [Step(R, "A", {"routine_id": ROUTINE_OFF})])
    flow("루틴 — 단계 없음(404)", [Step(R, "A", {"routine_id": ROUTINE_EMPTY})])
    flow("루틴 — 알람 · 일정 없음", [Step(R, "A", {"routine_id": ROUTINE_ID})], setup=routines())
    flow("루틴 — 다음 알람 · 첫 일정", [Step(R, "A", {"routine_id": ROUTINE_ID})], setup=routines() + next_alarm())
    flow("루틴 — 단계 모양 섞임", [Step(R, "A", {"routine_id": ROUTINE_ODD})], setup=routines())
    flow("루틴 — Google 500(503)", [Step(R, "A", {"routine_id": ROUTINE_ID})], rules=[rule("LIVE", {"status": 500})])
    flow("루틴 — 답에 name 없음(503)", [Step(R, "A", {"routine_id": ROUTINE_ID})], rules=[rule("LIVE", {"name": None})])
    flow("루틴 — 키 없음(503, 본문 검사 전)", [Step(R, "A", {})], profile="nokey")
    return c


# ---------------------------------------------------------------------------
# ai-weekly
# ---------------------------------------------------------------------------

MONDAY = LIFE - timedelta(days=LIFE.weekday() + 7)  # 지난주 월요일


def wd(n: int) -> str:
    return (MONDAY + timedelta(days=n)).isoformat()


def journal(n: int, offset: int, ai: str | None, edited: str | None = None, is_edited: bool = False, user: str = "A") -> str:
    return (
        "insert into public.daily_journals (journal_id, user_id, record_date, ai_summary, edited_summary, is_edited, generated_at) values "
        f"({q(U(0x5300 + n))}, '{{{user}}}', {q(wd(offset))}, {'null' if ai is None else q(ai)}, {'null' if edited is None else q(edited)}, {str(is_edited).lower()}, {q(ts(-1, '23:00'))});\n"
    )


def week_journals() -> str:
    return (
        journal(1, 0, "월요일에는 발표를 준비했다.")
        + journal(2, 2, "원래 글", "고친 글: 수요일에는 도서관에 갔다.", True)
        + journal(3, 4, "긴 글 " + "🙂" * 600)
        + journal(4, 5, "   ")
        + journal(5, 6, None)
        + journal(6, 1, "B의 일기", user="B")
        + journal(7, 7, "다음 주 일기")
    )


def saved_summary(hash_: str = "old", claimed: str = "null", summary: bool = True) -> str:
    cols = "(user_id, week_start, input_hash, summary, day_dates, model, generated_at, claimed_until)"
    if not summary:
        return f"insert into public.weekly_summaries {cols} values ('{{A}}', {q(wd(0))}, null, null, null, null, null, {claimed});\n"
    return f"insert into public.weekly_summaries {cols} values ('{{A}}', {q(wd(0))}, {q(hash_)}, '저장된 요약', array[{q(wd(0))}]::date[], 'seed', {q(ts(-1, '22:00'))}, {claimed});\n"


def weekly_cases() -> list[AiCase]:
    G = "ai-weekly"
    c: list[AiCase] = []
    W = "weekly-summary"
    ok = {"week_start": wd(0)}

    def flow(name: str, steps: list[Step], setup: str | None = None, **kw: Any) -> None:
        c.append(AiCase(G, name, steps, setup=week_journals() if setup is None else setup, **kw))

    step = Step(W, "A", ok)
    jwt_note = "verify_jwt 함수: Edge는 게이트웨이가 본문을 만듦"
    flow("토큰 없음(401)", [Step(W, None, ok)], note=jwt_note)
    flow("틀린 토큰(401)", [Step(W, "bad", ok)], note=jwt_note)
    flow("빈 본문", [Step(W, "A", raw=b"")])
    for name, body in [
        ("week_start 없음", {}),
        ("모양 틀림", {"week_start": "2026/11/23"}),
        ("없는 날짜", {"week_start": "2026-02-30"}),
        ("월요일 아님", {"week_start": wd(1)}),
        ("숫자", {"week_start": 20261123}),
    ]:
        flow(f"검사 — {name}", [Step(W, "A", body)])
    flow("일기 없음 → 요약 없음", [step], setup="")
    flow("일기 없음 + 저장된 요약 → 지움", [step], setup=saved_summary())
    flow("만들기", [step])
    flow("만들기 → 같은 기록이면 저장된 글", [step, step])
    flow("일기 고치면 다시 만듦", [step, sql_step(f"update public.daily_journals set edited_summary = '고친 월요일', is_edited = true where journal_id = {q(U(0x5301))};"), step], rules=[rule("WS", {"json": {"summary": "처음 요약"}}, times=1), rule("WS", {"json": {"summary": "고친 뒤 요약"}})])
    flow("낡은 저장 요약 → 새로 만듦", [step], setup=week_journals() + saved_summary())
    flow("마크다운 · 공백 정리", [step], rules=[rule("WS", {"json": {"summary": "**이번 주** 는\n\n# 잘했어요  > 좋아요 `끝` _밑줄_"}})])
    flow("빈 요약(502)", [step], rules=[rule("WS", {"json": {"summary": " ** "}})])
    flow("빈 요약 + 저장 → stale", [step], setup=week_journals() + saved_summary(), rules=[rule("WS", {"json": {"summary": ""}})])
    flow("700자 넘는 요약 → 502", [step], rules=[rule("WS", {"json": {"summary": "가" * 701}})])
    flow("외국 글자 섞인 요약", [step], rules=[rule("WS", {"json": {"summary": "도서ス관에 갔어요"}})])
    flow("하루 10번 — 저장 없으면 429", [step], setup=week_journals() + calls_today(10, "WS"))
    flow("하루 10번 — 저장 있으면 stale", [step], setup=week_journals() + calls_today(10, "WS") + saved_summary())
    flow("하루 9번 — 만듦", [step], setup=week_journals() + calls_today(9, "WS"))
    flow("다른 요청이 만드는 중 → 409", [step], setup=week_journals() + saved_summary(claimed="now() + interval '60 seconds'", summary=False))
    flow("다른 요청이 만드는 중 + 저장 → stale", [step], setup=week_journals() + saved_summary(claimed="now() + interval '60 seconds'"))
    flow("지난 잠금은 다시 잡음", [step], setup=week_journals() + saved_summary(claimed="now() - interval '1 second'", summary=False))
    flow(
        "만드는 사이 일기가 바뀜 → 409",
        [Step(W, "A", ok, during=(1.5, f"update public.daily_journals set ai_summary = '사이에 바뀐 글' where journal_id = {q(U(0x5301))};"))],
        rules=[rule("WS", {"delay": 4})],
    )
    flow("만드는 사이 일기가 바뀜 + 저장 → stale", [Step(W, "A", ok, during=(1.5, f"delete from public.daily_journals where journal_id = {q(U(0x5301))};"))], setup=week_journals() + saved_summary(), rules=[rule("WS", {"delay": 4})])
    flow("B의 요약은 B의 일기만", [Step(W, "B", ok)])
    for name, reply in [
        ("500", {"status": 500}),
        ("503 한 번 뒤 성공", {"status": 503}),
        ("429", {"status": 429}),
        ("400", {"status": 400}),
        ("거절", {"finish": "SAFETY"}),
        ("MAX_TOKENS", {"finish": "MAX_TOKENS"}),
        ("JSON 아님", {"text": "요약"}),
        ("연결 끊김", {"drop": True}),
    ]:
        times = {"times": 1} if "한 번" in name else {}
        flow(f"모델 {name}", [step], rules=[rule("WS", reply, **times)])
        if name in ("500", "거절"):
            flow(f"모델 {name} + 저장 → stale", [step], setup=week_journals() + saved_summary(), rules=[rule("WS", reply)])
    flow("모델 14초 늦음 (둘 다 12초 제한)", [step], rules=[rule("WS", {"delay": 14})], note="Edge · 서버 모두 12초")
    flow("키 없음(503)", [step], profile="nokey")
    flow("키 없음 + 저장 → stale", [step], setup=week_journals() + saved_summary(), profile="nokey")
    flow("키 없음 — 일기 없음", [step], setup="", profile="nokey")
    flow("사용량 TPM(502)", [step], profile="quota-tpm")
    flow("사용량 TPM + 저장 → stale", [step], setup=week_journals() + saved_summary(), profile="quota-tpm")
    return c


# ---------------------------------------------------------------------------
# ai-timetable
# ---------------------------------------------------------------------------


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


PNG = b64(b"\x89PNG\r\n\x1a\n" + bytes(range(100)))
JPEG = b64(b"\xff\xd8\xff\xe0" + bytes(range(100)))
WEBP = b64(b"RIFF\x00\x00\x00\x00WEBPVP8 " + bytes(range(100)))


def timetable_cases() -> list[AiCase]:
    G = "ai-timetable"
    c: list[AiCase] = []
    T = "timetable-extract"
    ok = {"media_type": "image/png", "image_base64": PNG}

    def flow(name: str, steps: list[Step], **kw: Any) -> None:
        c.append(AiCase(G, name, steps, **kw))

    step = Step(T, "A", ok)
    jwt_note = "verify_jwt 함수: Edge는 게이트웨이가 본문을 만듦"
    flow("토큰 없음(401)", [Step(T, None, ok)], note=jwt_note)
    flow("틀린 토큰(401)", [Step(T, "bad", ok)], note=jwt_note)
    flow("빈 본문", [Step(T, "A", raw=b"")])
    flow("깨진 JSON", [Step(T, "A", raw=b"{")])
    for name, body in [
        ("칸 없음", {}),
        ("gif", {"media_type": "image/gif", "image_base64": PNG}),
        ("짧은 글", {"media_type": "image/png", "image_base64": "abcd"}),
        ("base64 아님", {"media_type": "image/png", "image_base64": "!" * 120}),
        ("data: 머리말", {"media_type": "image/png", "image_base64": "data:image/png;base64," + PNG}),
        ("길이가 4의 배수 아님", {"media_type": "image/png", "image_base64": PNG[:-1]}),
        ("종류 안 맞음(PNG를 JPEG로)", {"media_type": "image/jpeg", "image_base64": PNG}),
        ("알 수 없는 사진", {"media_type": "image/png", "image_base64": b64(b"GIF89a" + bytes(100))}),
        ("4MB 넘음", {"media_type": "image/png", "image_base64": b64(b"\x89PNG" + bytes(4_000_000))}),
        ("본문이 상한 넘음", {"media_type": "image/png", "image_base64": PNG, "pad": "x" * 5_340_000}),
    ]:
        flow(f"검사 — {name}", [Step(T, "A", body)])
    flow("PNG — 녹화 답", [step])
    flow("JPEG", [Step(T, "A", {"media_type": "image/jpeg", "image_base64": JPEG})])
    flow("WEBP", [Step(T, "A", {"media_type": "image/webp", "image_base64": WEBP})])
    flow("4MB 딱 맞음", [Step(T, "A", {"media_type": "image/png", "image_base64": b64(b"\x89PNG" + bytes(4_000_000 - 4))})])
    flow("왼쪽 횟수 줄어듦", [step, step, step])
    rows = [
        {"title": "자료‮구조​ \x07 " + "긴" * 50, "weekdays": ["금", "월", "월"], "start": "09:00", "end": "10:00", "place": "🏫" * 50},
        {"title": "수업", "weekdays": [], "start": "09:00", "end": "10:00", "place": None},
        {"title": "수업", "weekdays": ["화"], "start": "10:00", "end": "10:00", "place": None},
        {"title": "漢字 수업", "weekdays": ["일"], "start": "23:00", "end": "23:59", "place": "  "},
    ]
    flow("정리 — 버린 줄 있으면 MEDIUM", [step], rules=[rule("TT", {"json": {"rows": rows, "confidence": "HIGH"}})])
    many = [{"title": f"과목{i}", "weekdays": ["월"], "start": "09:00", "end": "10:00", "place": None} for i in range(35)]
    flow("정리 — 30줄 상한", [step], rules=[rule("TT", {"json": {"rows": many, "confidence": "LOW"}})])
    flow("수업 없음 → LOW", [step], rules=[rule("TT", {"json": {"rows": [], "confidence": "HIGH"}})])
    flow("하루 10번 → 429", [step], setup=calls_today(10, "TT"))
    flow("하루 9번 → 마지막", [step], setup=calls_today(9, "TT"))
    flow("전체 300번 → 429", [step], setup=calls_today(300, "T1"))
    for name, reply, extra in [
        ("529 과부하(다시 1번)", {"status": 529, "error": {"type": "error", "error": {"type": "overloaded_error", "message": "x"}}}, {}),
        ("529 한 번 뒤 성공", {"status": 529, "error": {"type": "error", "error": {"type": "overloaded_error", "message": "x"}}}, {"times": 1}),
        ("500", {"status": 500}, {}),
        ("429 retry-after 1초", {"status": 429, "headers": {"retry-after": "1"}}, {}),
        ("429 retry-after-ms", {"status": 429, "headers": {"retry-after-ms": "300"}}, {}),
        ("429 retry-after 60초", {"status": 429, "headers": {"retry-after": "60"}}, {}),
        ("400", {"status": 400, "error": {"type": "error", "error": {"type": "invalid_request_error", "message": "bad image"}}}, {}),
        ("401", {"status": 401, "error": {"type": "error", "error": {"type": "authentication_error", "message": "x"}}}, {}),
        ("결제 오류", {"status": 400, "error": {"type": "error", "error": {"type": "billing_error", "message": "x"}}}, {}),
        ("413", {"status": 413}, {}),
        ("거절", {"stop": "refusal"}, {}),
        ("max_tokens", {"stop": "max_tokens"}, {}),
        ("문맥 창 넘음", {"stop": "model_context_window_exceeded"}, {}),
        ("JSON 아님", {"text": "표를 못 읽었어요"}, {}),
        ("스키마 틀림", {"json": {"rows": [{"title": "x"}], "confidence": "SURE"}}, {}),
        ("시각 모양 틀림", {"json": {"rows": [{"title": "x", "weekdays": ["월"], "start": "9:00", "end": "25:00", "place": None}], "confidence": "HIGH"}}, {}),
        ("연결 끊김", {"drop": True}, {}),
    ]:
        flow(f"모델 {name}", [step], rules=[rule("TT", reply, **extra)])
    flow("모델 27초 늦음 (둘 다 25초 제한)", [step], rules=[rule("TT", {"delay": 27})], note="Edge · 서버 모두 25초")
    flow("키 없음(503)", [step], profile="nokey")
    flow("키 없음 — 검사가 먼저(400)", [Step(T, "A", {})], profile="nokey")
    return c


# ---------------------------------------------------------------------------
# ai-briefing
# ---------------------------------------------------------------------------

WAKE_PAST, DEPART_PAST, WAKE_FUTURE, WAKE_OFF, WAKE_B, WAKE_SOLO = (U(0x3101), U(0x3103), U(0x3104), U(0x3105), U(0x3106), U(0x3107))
DEVICE_A = "bdk_" + "A" * 43
DEVICE_EXPIRED = "bdk_" + "E" * 43
DEVICE_B = "bdk_" + "B" * 43
DEVICE_UNKNOWN = "bdk_" + "Z" * 43


def devices() -> str:
    out = ""
    for i, (user, token, expires) in enumerate([("A", DEVICE_A, ts(20, "00:00")), ("A", DEVICE_EXPIRED, ts(-1, "00:00")), ("B", DEVICE_B, ts(20, "00:00"))]):
        digest = hashlib.sha256(token.encode()).hexdigest()
        out += f"insert into public.briefing_devices (user_id, device_id, token_hash, expires_at, created_at) values ('{{{user}}}', {q(U(0xD001 + i))}, {q(digest)}, {q(expires)}, {q(ts(-5, '00:00'))});\n"
    return out


def briefing_world(*, tone: str = "NEUTRAL", travel: int | None = 40, prefs: dict | None = None, departed: bool = False, memo: bool = True, appts: bool = True) -> str:
    """어제(기준일 −1) 아침 07:30 기상 알람 — Gemini를 부를 수 있는 때(알람 날 4시 지남)"""
    out = fx.appointment(0x1101, fx.A, ts(-1, "10:00"), title="알고리즘 시험", importance="HIGH")
    out += fx.participant(0x2101, 0x1101, fx.A, est=travel, departed=ts(-1, "09:00") if departed else None)
    out += fx.alarm(0x3101, 0x2101, fx.A, "WAKE", ts(-1, "07:30"), voice=tone)
    out += fx.alarm(0x3103, 0x2101, fx.A, "DEPARTURE", ts(-1, "09:10"))
    if appts:
        out += fx.appointment(0x1102, fx.A, ts(-1, "15:00"), title="동아리 회의!!!", importance="LOW")
        out += fx.participant(0x2102, 0x1102, fx.A)
        out += fx.appointment(0x1103, fx.A, ts(-1, "06:00"), title="지난 일정")
        out += fx.participant(0x2103, 0x1103, fx.A)
    out += fx.appointment(0x1104, fx.A, ts(2, "10:00"), title="내일모레 일정")
    out += fx.participant(0x2104, 0x1104, fx.A)
    out += fx.alarm(0x3104, 0x2104, fx.A, "WAKE", ts(2, "07:00"))
    out += fx.appointment(0x1106, fx.A, ts(3, "10:00"), title="꺼 둔 알람의 일정")
    out += fx.participant(0x2106, 0x1106, fx.A)
    out += fx.alarm(0x3105, 0x2106, fx.A, "WAKE", ts(3, "07:10"), enabled=False)
    out += fx.alarm(0x3107, None, fx.A, "WAKE", ts(-1, "05:00"))
    out += fx.appointment(0x1105, fx.B, ts(-1, "11:00"), title="B 일정")
    out += fx.participant(0x2105, 0x1105, fx.B)
    out += fx.alarm(0x3106, 0x2105, fx.B, "WAKE", ts(-1, "08:00"))
    out += f"insert into public.todos (todo_id, user_id, appointment_id, title, todo_type, due_date, created_at) values ({q(U(0x5401))}, '{{A}}', {q(fx.uid(0x1101))}, '신분증', 'ITEM', {q(day(-1))}, {q(ts(-3, '10:00'))}), ({q(U(0x5402))}, '{{A}}', null, '과제 제출', 'TASK', {q(day(-1))}, {q(ts(-3, '10:01'))}), ({q(U(0x5403))}, '{{A}}', {q(fx.uid(0x1103)) if appts else 'null'}, '지난 준비물', 'ITEM', {q(day(-1))}, {q(ts(-3, '10:02'))});\n"
    if memo:
        data = {
            "schema_version": "structured.v1",
            "session": {"reference_date": day(-2)},
            "goals_routine": {"goals": [{"habit": "snooze_repeat", "goal_text": "알람 미루지 않기", "source": "stated"}]},
            "habit_signals": [{"habit": "snooze_repeat", "source": "stated"}],
        }
        out += f"insert into public.conversation_sessions (session_id, user_id, session_type, input_mode, started_at, ended_at, created_at, extracted_data) values ({q(U(0x8401))}, '{{A}}', 'BEFORE_SLEEP', 'TEXT', {q(ts(-2, '22:00'))}, {q(ts(-2, '22:10'))}, {q(ts(-2, '22:00'))}, {js(data)});\n"
    if prefs is not None:
        out += f"update public.profiles set alarm_voice_prefs = {js(prefs)} where user_id = '{{A}}';\n"
    return out + devices()


def pending_room(failed_recent: bool = False) -> str:
    state = {"v": 1, "rev": 1, "day": {"review": day(-2), "morning": day(-1)}, "counts": {"user_turns": 1, "llm_calls": 0}, "ended": False}
    if failed_recent:
        state["commit"] = {"status": "FAILED", "attempts": 3, "started_at": ts(0, "00:00"), "finished_at": ts(3, "00:00")}
    return f"insert into public.conversation_sessions (session_id, user_id, session_type, input_mode, started_at, created_at, server_state) values ({q(U(0x8402))}, '{{A}}', 'BEFORE_SLEEP', 'TEXT', {q(ts(-2, '23:00'))}, {q(ts(-2, '23:00'))}, {js(state)});\n"


def tts_rows(n: int, age: str, user: str = "A") -> str:
    return f"insert into public.ai_calls (user_id, point, prompt_id, prompt_version, model, ok, latency_ms, created_at) select '{{{user}}}', 'AV', 'ALARM_TTS', 'v1', 'seed-model', true, 1, now() - interval '{age}' from generate_series(1, {n});\n"


AW_FILTER = {
    "level1": "좋은 아침이야! 오늘 오전 10시에 시험이 있어. 우산도 챙기자. 알람 미루지 않기로 한 거 기억하지?",
    "level2": "알람 미루지 않기, 오늘은 꼭 지키자! 알람 미루지 않겠다고 했잖아. 너 세 번 미뤘어. 30분 남았어. \"엄마가 말했잖아\" 얼른 일어나.",
    "level3": "야!! 너 또 늦잠 잤지?! 어제 늦잠 잤다며! 지금 안 일어나면 늦는다!!! (소리 지르며) **일어나** 😀",
    "level4": "야! 지금 당장 일어나!!!! 늦는다고! 요즘 자꾸 미루더라, 이제 그만!",
}


def briefing_cases() -> list[AiCase]:
    G = "ai-briefing"
    c: list[AiCase] = []
    B, D = "alarm-briefing", "alarm-briefing-device"

    def flow(name: str, steps: list[Step], setup: str | None = None, **kw: Any) -> None:
        c.append(AiCase(G, name, steps, setup=briefing_world() if setup is None else setup, **kw))

    past = Step(B, "A", {"alarm_id": WAKE_PAST})
    dev = Step(D, DEVICE_A, {"alarm_id": WAKE_PAST})
    jwt_note = "verify_jwt 함수: Edge는 게이트웨이가 본문을 만듦"
    flow("토큰 없음(401)", [Step(B, None, {"alarm_id": WAKE_PAST})], note=jwt_note)
    flow("틀린 토큰(401)", [Step(B, "bad", {"alarm_id": WAKE_PAST})], note=jwt_note)
    flow("빈 본문(400)", [Step(B, "A", raw=b"")])
    flow("깨진 JSON(400)", [Step(B, "A", raw=b"{")])
    flow("본문 null(500)", [Step(B, "A", raw=b"null")])
    flow("본문 배열(400)", [Step(B, "A", [1])])
    flow("alarm_id 모양(400)", [Step(B, "A", {"alarm_id": "x"})])
    flow("없는 알람(404)", [Step(B, "A", {"alarm_id": OTHER_ID})])
    flow("남의 알람(404)", [Step(B, "A", {"alarm_id": WAKE_B})])
    flow("출발 알람(404)", [Step(B, "A", {"alarm_id": DEPART_PAST})])
    flow("꺼진 알람(404)", [Step(B, "A", {"alarm_id": WAKE_OFF})])
    flow("앞날 알람 — 문장만", [Step(B, "A", {"alarm_id": WAKE_FUTURE})])
    flow("지난 알람 — 대본 + 음성", [past])
    flow("녹화 없는 기본 대본 — 중요도 · 말투 DIRECT", [past], setup=briefing_world(tone="DIRECT"))
    flow("말투 CALM", [past], setup=briefing_world(tone="CALM"))
    flow("대본 거르기(지어낸 것 · 시각)", [past], rules=[rule("AW", {"json": AW_FILTER})])
    flow("두 번 — 대본 캐시 · 음성 다시(분당 한도)", [past, past])
    flow("두 번 — have면 음성 저장됨", [past, Step(B, "A", lambda ctx: {"alarm_id": WAKE_PAST, "have": [x.get("hash") for x in ctx.body(0).get("clips", [])] + ["zz", 3]})])
    flow("두 번 — 일정 바뀌면 대본 다시", [past, sql_step(f"update public.appointments set title = '바뀐 시험' where appointment_id = {q(fx.uid(0x1101))};"), past])
    flow("이동 시간 모름 → 3단계만", [past], setup=briefing_world(travel=None))
    flow("이미 출발 → 4단계 없음", [past], setup=briefing_world(departed=True))
    flow("다짐 없음 · 일정 하나", [past], setup=briefing_world(memo=False, appts=False))
    flow("음성 끔", [past], setup=briefing_world(prefs={"enabled": False}))
    flow("목소리 · 말투 직접 설정", [past], setup=briefing_world(prefs={"voice": "Kore", "tone": "FIRM", "coachMax": 2, "junk": 1}))
    flow("일정 없는 기상 알람", [Step(B, "A", {"alarm_id": WAKE_SOLO})])
    # 참여를 지우면 그 알람도 지워지므로(알람의 참여는 못 바꿈) 같은 id의 일정 없는 알람을 다시 넣음
    alone = f"delete from public.appointment_participants where participant_id = {q(fx.uid(0x2101))};\n" + fx.alarm(0x3101, None, fx.A, "WAKE", ts(-1, "07:30"))
    flow("일정 없는 날 — 문장만", [past], setup=briefing_world(appts=False) + alone)
    flow("정리 안 된 전날 대화 → 미룸(refresh_at)", [past], setup=briefing_world() + pending_room())
    flow("정리 실패 뒤 쉬는 중 → 더 늦은 refresh_at", [past], setup=briefing_world() + pending_room(failed_recent=True))
    flow("AW 하루 6번 → 템플릿", [past], setup=briefing_world() + calls_today(6, "AW"))
    flow("AW 하루 5번 → 만듦", [past], setup=briefing_world() + calls_today(5, "AW"))
    flow("AV 하루 10번 → LIMITED", [past], setup=briefing_world() + tts_rows(10, "2 hours"))
    flow("AV 하루 9번 → 4단계만", [past], setup=briefing_world() + tts_rows(9, "2 hours"))
    flow("AV 1분 2번 → LIMITED", [past], setup=briefing_world() + tts_rows(2, "20 seconds", "B"))
    for name, reply, extra in [
        ("500", {"status": 500}, {}),
        ("503 한 번 뒤 성공", {"status": 503}, {"times": 1}),
        ("429", {"status": 429}, {}),
        ("400", {"status": 400}, {}),
        ("거절", {"finish": "SAFETY"}, {}),
        ("MAX_TOKENS", {"finish": "MAX_TOKENS"}, {}),
        ("스키마 틀림", {"json": {"level1": "x"}}, {}),
        ("800자 넘음", {"json": {**AW_FILTER, "level1": "가" * 801}}, {}),
        ("JSON 아님", {"text": "대본"}, {}),
        ("16초 늦음 (둘 다 15초 제한)", {"delay": 16}, {}),
    ]:
        flow(f"AW {name}", [past], rules=[rule("AW", reply, **extra)])
    for name, reply, extra in [
        ("500", {"status": 500}, {}),
        ("429", {"status": 429}, {}),
        ("400", {"status": 400}, {}),
        ("음성 없는 답", {"no_audio": True}, {}),
        ("JSON 아님", {"raw": "oops"}, {}),
        ("연결 끊김", {"drop": True}, {}),
        ("4단계만 실패", {"status": 500}, {"times": 1}),
    ]:
        flow(f"TTS {name}", [past], rules=[rule("TTS", reply, **extra)])
    flow("TTS 32초 늦음 (둘 다 30초 제한)", [past], rules=[rule("TTS", {"delay": 32}, times=1)])
    flow("Edge 대본 캐시를 서버가 씀 (교차)", [Step(B, "A", {"alarm_id": WAKE_PAST}, on="edge"), past])
    flow("키 없음 — 문장만 · NOT_CONFIGURED", [past], profile="nokey")
    flow("사용량 TPM — 대본 LIMITED", [past], profile="quota-tpm")

    flow("기기 — 키 없음(401)", [Step(D, None, {"alarm_id": WAKE_PAST})])
    flow("기기 — 로그인 토큰(401)", [Step(D, "A", {"alarm_id": WAKE_PAST})])
    flow("기기 — 모양 틀린 키(401)", [Step(D, "bdk_short", {"alarm_id": WAKE_PAST})])
    flow("기기 — 모르는 키(401)", [Step(D, DEVICE_UNKNOWN, {"alarm_id": WAKE_PAST})])
    flow("기기 — 만료 키(401)", [Step(D, DEVICE_EXPIRED, {"alarm_id": WAKE_PAST})])
    flow("기기 — 서비스 키(401)", [Step(D, "service", {"alarm_id": WAKE_PAST})])
    flow("기기 — 지난 알람 대본 + 음성", [dev])
    flow("기기 — 남의 알람(404)", [Step(D, DEVICE_B, {"alarm_id": WAKE_PAST})])
    flow("기기 — B의 알람", [Step(D, DEVICE_B, {"alarm_id": WAKE_B})])
    flow("기기 — 출발 알람(404)", [Step(D, DEVICE_A, {"alarm_id": DEPART_PAST})])
    flow("기기 — 빈 본문(400)", [Step(D, DEVICE_A, raw=b"")])
    flow("기기 — 앱이 만든 것을 폰이 다시", [past, Step(D, DEVICE_A, lambda ctx: {"alarm_id": WAKE_PAST, "have": [x.get("hash") for x in ctx.body(0).get("clips", [])]})])
    flow("기기 — 키 없음 설정(503 아님, 문장만)", [dev], profile="nokey")
    return c


# ---------------------------------------------------------------------------
# ai-group
# ---------------------------------------------------------------------------


def group_world() -> str:
    """오늘(달력) 15:00 그룹 약속 — B는 기상 확인, C는 알람 없이 준비 알람만(출발 · 도착 공유)"""
    out = fx.group(0x4201, fx.A, [(0x4301, fx.B, "JOINED"), (0x4302, fx.C, "JOINED")], name="캡스톤")
    out += "update public.group_members set wake_share_opt_in = true;\n"
    out += "update public.group_members set trip_share_opt_in = true where user_id = '{C}';\n"
    out += fx.appointment(0x1201, fx.A, ts(0, "15:00", CAL), title="그룹 회의", group=fx.uid(0x4201))
    out += fx.participant(0x2201, 0x1201, fx.A)
    out += fx.participant(0x2202, 0x1201, fx.B)
    out += fx.participant(0x2203, 0x1201, fx.C)
    out += fx.alarm(0x3201, 0x2202, fx.B, "WAKE", ts(0, "00:10", CAL))
    out += fx.alarm(0x3202, 0x2203, fx.C, "PREPARE", ts(0, "14:20", CAL))
    out += (
        "insert into public.alarm_events (alarm_id, user_id, event_type, event_at, input_source) values "
        f"({q(fx.uid(0x3201))}, '{{B}}', 'TRIGGERED', {q(ts(0, '00:10', CAL))}, null), ({q(fx.uid(0x3201))}, '{{B}}', 'DISMISSED', {q(ts(0, '00:11', CAL))}, 'BUTTON'), ({q(fx.uid(0x3201))}, '{{B}}', 'WAKE_CONFIRMED', {q(ts(0, '00:12', CAL))}, 'BUTTON');\n"
    )
    return out + devices()


def group_cases() -> list[AiCase]:
    G = "ai-group"
    c: list[AiCase] = []
    F = "group-status-device"

    def flow(name: str, steps: list[Step], setup: str | None = None, **kw: Any) -> None:
        c.append(AiCase(G, name, steps, setup=group_world() if setup is None else setup, **kw))

    def level(n: Any, key: str = DEVICE_A) -> Step:
        return Step(F, key, {"level": n})

    def again(n: Any, **change: Any) -> Step:
        def body(ctx: Ctx) -> dict:
            out = {"level": n, "text": ctx.body(0).get("text"), "token": ctx.body(0).get("token")}
            for k, v in change.items():
                out[k] = v(out[k]) if callable(v) else v
            return out

        return Step(F, DEVICE_A, body)

    flow("키 없음(401)", [Step(F, None, {"level": 3})])
    flow("로그인 토큰(401)", [Step(F, "A", {"level": 3})])
    flow("만료 키(401)", [level(3, DEVICE_EXPIRED)])
    flow("모르는 키(401)", [level(3, DEVICE_UNKNOWN)])
    flow("빈 본문(400)", [Step(F, DEVICE_A, raw=b"")])
    flow("깨진 JSON(400)", [Step(F, DEVICE_A, raw=b"{")])
    flow("본문 null", [Step(F, DEVICE_A, raw=b"null")])
    for n in (1, 2, 3, 4):
        flow(f"{n}단계", [level(n)])
    flow("level 5 · 글자 → null", [level(5), level("3"), level(3.5)])
    flow("level 없음", [Step(F, DEVICE_A, {})])
    flow("그룹 없는 사용자", [level(3)], setup=devices())
    flow("본인뿐(공유 꺼짐)", [level(3)], setup=group_world() + "update public.group_members set wake_share_opt_in = false, trip_share_opt_in = false;")
    flow("숨긴 사람 빼기", [level(1)], setup=group_world() + "insert into public.wake_hides (owner_id, hidden_from_id) values ('{B}', '{A}');")
    flow("B가 듣는 안내", [level(3, DEVICE_B)])
    flow("받은 문장으로 3단계 음성만", [level(1), again(3)])
    flow("받은 문장으로 4단계 → 2단계(글만)", [level(3), again(4), again(2)])
    flow("문장을 바꾸면 거절(400)", [level(1), again(3, text=lambda t: (t or "") + " 더")])
    flow("서명을 바꾸면 거절(400)", [level(1), again(3, token=lambda t: (t or "")[:-2] + "00")])
    flow("서명 없음(400)", [level(1), again(3, token=None)])
    flow("미래 발급 시각(400)", [level(1), again(3, token="9999999999999." + "0" * 64)])
    flow("text 빈 글(400)", [Step(F, DEVICE_A, {"level": 3, "text": ""})])
    flow("text 숫자(400)", [Step(F, DEVICE_A, {"level": 3, "text": 5})])
    flow("text 2001자(400)", [Step(F, DEVICE_A, {"level": 3, "text": "가" * 2001, "token": "x"})])
    flow("남이 받은 서명(400)", [level(1), Step(F, DEVICE_B, lambda ctx: {"level": 3, "text": ctx.body(0).get("text"), "token": ctx.body(0).get("token")})])
    cross = "서명 열쇠가 다름: Edge = SUPABASE_SERVICE_ROLE_KEY(첫 서버 키), 서버 = SUPABASE_SECRET_KEY (server routers/group_status_device.py 설명)"
    flow("Edge가 준 서명을 이 쪽에 (교차)", [Step(F, DEVICE_A, {"level": 1}, on="edge"), again(3)], note=cross)
    flow("서버가 준 서명을 이 쪽에 (교차)", [Step(F, DEVICE_A, {"level": 1}, on="server"), again(3)], note=cross)
    flow("AV 한도 → 글만", [level(3)], setup=group_world() + tts_rows(10, "2 hours"))
    flow("AV 1분 2번 → 세 번째는 글만", [level(3), again(4), again(3)])
    for name, reply in [("500", {"status": 500}), ("429", {"status": 429}), ("음성 없는 답", {"no_audio": True}), ("연결 끊김", {"drop": True}), ("12초 늦음(10초 제한)", {"delay": 12})]:
        flow(f"TTS {name}", [level(3)], rules=[rule("TTS", reply)])
    flow("키 없음(설정) — 글만", [level(3)], profile="nokey")
    return c


def load() -> list[AiCase]:
    cases = (
        session_cases()
        + turn_cases()
        + commit_cases()
        + live_cases()
        + weekly_cases()
        + timetable_cases()
        + briefing_cases()
        + group_cases()
    )
    names = [(c.group, c.name) for c in cases]
    duplicated = {n for n in names if names.count(n) > 1}
    if duplicated:
        raise ValueError(f"경우 이름이 겹침: {sorted(duplicated)[:5]}")
    return cases


GROUPS = ("ai-session", "ai-turn", "ai-commit", "ai-live", "ai-weekly", "ai-timetable", "ai-briefing", "ai-group")
