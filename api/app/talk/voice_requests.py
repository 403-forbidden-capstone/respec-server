"""voice-session · voice-turn 요청 읽기 — 원본: 본 레포 `supabase/functions/_shared/ai/voice-requests.ts`

voice-session {session_type: 'BEFORE_SLEEP', input_mode: 'TEXT', resume}
voice-turn    {session_id, rev, client_turn_id, text, spoken_reply?} | {…, results} | {…, card_action} 중 정확히 하나
              spoken_reply = 실시간 음성(Gemini Live)이 이미 소리로 한 답 — 있으면 말을 쌓고 추출만, 글 답(T1)은 안 만듦
"""

import re
from typing import Any

from app.core.errors import AppError
from app.core.read import Reader, parse_iso

ALARM_KINDS = ["WAKE", "PREPARE", "DEPARTURE", "ARRIVE"]
CARD_ID = re.compile(r"\Ac[0-9]{1,4}\Z")
FIX_ID = re.compile(r"\Ax[0-9]{1,4}\Z")
MAX_TEXT_CHARS = 1000


def read_session_request(body: Any) -> dict[str, Any]:
    r = Reader.root(body)
    session_type = r.string("session_type", required=True, max=40)
    mode = r.string("input_mode", max=40)
    mode = "TEXT" if mode is None else mode
    resume = r.bool("resume")
    resume = True if resume is None else resume
    r.finish()
    # v0는 자기 전 대화 · 글만 — AFTER_WAKE · ANYTIME · VOICE는 알지만 아직 안 함
    if session_type != "BEFORE_SLEEP":
        raise AppError(
            "VALIDATION_FAILED",
            "아직 자기 전 대화만 할 수 있어요",
            {"issues": [{"path": "session_type", "message": "BEFORE_SLEEP만 받아요"}]},
        )
    if mode != "TEXT":
        raise AppError(
            "VALIDATION_FAILED",
            "아직 글로 하는 대화만 할 수 있어요",
            {"issues": [{"path": "input_mode", "message": "TEXT만 받아요"}]},
        )
    return {"session_type": "BEFORE_SLEEP", "input_mode": "TEXT", "resume": resume}


def iso_field(r: Reader, key: str) -> str | None:
    """ISO 8601(오프셋 있음) 글자를 받아 같은 글자로 돌려줌 — 맞지 않으면 문제로 기록"""
    v = r.string(key, required=True, max=40)
    if v is None:
        return None
    if parse_iso(v) is None:
        r.problem_at(key, "시각은 오프셋이 있는 ISO 8601이어야 해요 (예: 2026-10-30T07:40:00+09:00)")
        return None
    return v


def read_alarm_entry(a: Reader) -> dict[str, Any] | None:
    kind = a.one_of("kind", ALARM_KINDS, required=True)
    at = iso_field(a, "at")
    enabled = a.bool("enabled", required=True)
    level = a.int("level", min=0, max=2)
    if kind and at and enabled is not None:
        return {"kind": kind, "at": at, "enabled": enabled, "level": level}
    return None


def read_results(r: Reader) -> dict[str, Any]:
    cards: list[dict[str, Any]] = []
    for c in r.objects("cards", max=20) or []:
        card_id = c.string("id", required=True, pattern=CARD_ID)
        status = c.one_of("status", ["READY", "NEEDS_PLACE", "FAILED"], required=True)
        error = c.string("error", max=300)
        est = c.object("estimate")
        estimate: dict[str, Any] | None = None
        if est:
            alarms: list[dict[str, Any]] = []
            for a in est.objects("alarms", required=True, max=8) or []:
                e = read_alarm_entry(a)
                if e:
                    alarms.append({"kind": e["kind"], "at": e["at"], "enabled": e["enabled"]})
            level = est.int("level", min=0, max=2)
            with_wake = est.bool("with_wake")
            estimate = {
                "alarms": alarms,
                "level": level,
                "with_wake": False if with_wake is None else with_wake,
            }
        # READY인데 계산 요약이 없으면 받을 수 없음 (요약의 범위 검사는 서버가 따로 — 여기서는 모양까지만)
        if status == "READY" and not est:
            c.problem_at("estimate", "READY는 estimate가 필요해요")
        if card_id and status:
            cards.append({"id": card_id, "status": status, "estimate": estimate, "error": error})
    fixes: list[dict[str, Any]] = []
    for f in r.objects("fixes", max=20) or []:
        fix_id = f.string("id", required=True, pattern=FIX_ID)
        ok = f.bool("ok", required=True)
        error = f.string("error", max=300)
        if fix_id and ok is not None:
            fixes.append({"id": fix_id, "ok": ok, "error": error})
    return {"cards": cards, "fixes": fixes}


def read_card_action(r: Reader) -> dict[str, Any]:
    card_id = r.string("id", required=True, pattern=CARD_ID)
    action = r.one_of("action", ["SAVED", "REJECTED", "GROUP"], required=True)
    group_id = r.uuid("group_id")  # GROUP — None = 개인 일정
    appointment_id = r.uuid("appointment_id")
    alarms: list[dict[str, Any]] = []
    for a in r.objects("alarms", max=8) or []:
        e = read_alarm_entry(a)
        if e:
            alarms.append(e)
    out = {
        "id": "" if card_id is None else card_id,
        "action": "REJECTED" if action is None else action,
        "appointment_id": appointment_id,
        "alarms": alarms,
    }
    if action == "GROUP":
        out["group_id"] = group_id
    return out


def read_turn_request(body: Any) -> dict[str, Any]:
    """{session_id, rev, client_turn_id, kind: 'text' | 'results' | 'card', …}"""
    r = Reader.root(body)
    session_id = r.uuid("session_id", required=True)
    rev = r.int("rev", required=True, min=0)
    client_turn_id = r.uuid("client_turn_id", required=True)
    base = {
        "session_id": "" if session_id is None else session_id,
        "rev": 0 if rev is None else rev,
        "client_turn_id": "" if client_turn_id is None else client_turn_id,
    }
    given = [k for k in ("text", "results", "card_action") if r.has(k) and not r.is_null(k)]
    if len(given) != 1:
        r.problem_at(
            given[0] if given else "text", "text · results · card_action 중 정확히 하나를 보내 주세요"
        )
    only = given[0] if len(given) == 1 else None
    out: dict[str, Any] | None = None
    if only == "text":
        text = r.string("text", required=True, min=1, max=MAX_TEXT_CHARS)
        spoken = r.string("spoken_reply", max=MAX_TEXT_CHARS)
        out = {**base, "kind": "text", "text": "" if text is None else text}
        if spoken is not None:
            out["spoken_reply"] = spoken
    elif only == "results":
        sub = r.object("results", required=True)
        out = {**base, "kind": "results", "results": read_results(sub) if sub else {"cards": [], "fixes": []}}
    elif only == "card_action":
        sub = r.object("card_action", required=True)
        action = read_card_action(sub) if sub else {"id": "", "action": "REJECTED"}
        out = {**base, "kind": "card", "card_action": action}
    r.finish()
    return out
