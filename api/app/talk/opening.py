"""서버 템플릿 글(첫 마디 · 상한 안내) — 원본: 본 레포 `supabase/functions/_shared/ai/opening.ts`. LLM을 부르지 않음(ai_calls 0줄)

첫 마디 세 경우: ① 확인할 기록이 있음 → 요약 한 번 + "틀린 게 있으면 말해 주세요." ② 기록 없음 · 서버 질문 → 질문 글 그대로
③ 둘 다 없음 → "오늘 하루는 어땠어요?". 시각은 말로, 지각은 말하지 않음.
"""

from functools import cmp_to_key
from typing import Any

from app.shared import js

from .view import spoken_time

# 대화당 사용자 말 상한(대화방이 하루 하나라 곧 하루 말 상한) · 하루 새 대화방 수 · 하루 AI 호출 수
MAX_USER_TURNS = 100
MAX_SESSIONS_PER_DAY = 5
MAX_AI_CALLS_PER_DAY = 300

# 대화 길이 상한(MAX_USER_TURNS)
LIMIT_TURN_TEXT = "오늘 대화가 길어져서 여기까지예요. [완료]를 누르면 정리하고, 내일 새 대화에서 이어가요."
# 사용자 하루 상한(대화방 수 · AI 호출 수)
LIMIT_DAY_TEXT = "오늘 AI 대화는 여기까지예요. 내일 다시 이야기해요."
# 앱 전체의 하루 AI 사용량(quota.py)에 닿음 — 내 탓이 아니라는 걸 알 수 있게
LIMIT_AI_DAY_TEXT = "오늘은 AI 대화를 더 할 수 없어요. 일정은 직접 만들 수 있고, 내일 다시 이야기해요."

_MISSING: Any = object()  # JS undefined (칸이 없음 ≠ null)


def _spoken(hhmm: str) -> str:
    parts = hhmm.split(":")
    return spoken_time(js.js_number(parts[0]), js.js_number(parts[1]) if len(parts) > 1 else None)


def opening_facts(ctx: dict[str, Any], confirm_ids: list[str]) -> list[dict[str, Any]]:
    """첫 마디가 읽어 줄 기록 = 서버가 고른 확인할 기록을 시각 순서로"""
    return [
        f for f in ctx["today"]["facts"] if f["id"] in confirm_ids and f.get("time", _MISSING) is not None
    ]


def _clause(f: dict[str, Any], next_: dict[str, Any] | None, last: bool) -> str:
    """한 줄 이어 말하기: 이어지는 꼴(…고)과 끝 꼴(…어요)"""
    t = _spoken(f["time"])
    if f["kind"] == "WAKE":  # 지금은 확인할 기록에 기상이 없어 안 쓰임
        return f"{t}에 {'일어났어요' if last else '일어났고'}"
    if f["kind"] == "ARRIVE":
        return f"{t}에 {'도착했어요' if last else '도착했고'}"
    if f.get("earlier") is True:
        return f"{t}에 {'잠깐 나갔다 들어왔어요' if last else '잠깐 나갔다 들어왔고'}"
    if last:
        return f"{t}에 출발했어요"
    return f"{t}에 {'출발해서' if next_ is not None and next_['kind'] == 'ARRIVE' else '출발했고'}"


def summary_sentence(facts: list[dict[str, Any]]) -> str:
    """ "오늘 오전 8시 12분에 일어났고 오전 10시 7분에 도착했어요." """
    last = len(facts) - 1
    said = [_clause(f, facts[i + 1] if i < last else None, i == last) for i, f in enumerate(facts)]
    return f"오늘 {' '.join(said)}."


def _earlier_first(x: dict[str, Any], y: dict[str, Any]) -> int:
    return -1 if x["date"] + x["time"] < y["date"] + y["time"] else 1


def tomorrow_sentence(ctx: dict[str, Any]) -> str | None:
    """내일 기상 한 줄 — 내일 가장 이른 켜진 기상 알람. 일정에 딸렸으면 그 일정을 말함. 없으면 None"""
    wakes = sorted(
        (
            a
            for a in ctx["tomorrow"]["alarms"]
            if a.get("owner") == "u0" and a.get("type") == "WAKE" and a.get("enabled")
        ),
        key=cmp_to_key(_earlier_first),
    )
    if not wakes:
        return None
    wake = wakes[0]
    intensity = wake.get("intensity")
    level = "강하게 " if intensity == "STRONG" else "약하게 " if intensity == "SOFT" else ""
    ref = wake.get("appointment_ref")
    appt = (
        None
        if ref is None
        else next((a for a in ctx["tomorrow"]["appointments"] if a.get("ref") == ref), None)
    )
    if appt is None:
        return f"내일은 {_spoken(wake['time'])}에 {level}깨워요."
    return f"내일은 {_spoken(appt['time'])} {appt.get('title')} 일정이 있어서 {_spoken(wake['time'])}에 {level}깨워요."


def opening_message(
    ctx: dict[str, Any], question: dict[str, Any] | None, confirm_ids: list[str]
) -> dict[str, Any]:
    """→ {text, acts, asksQuestion} — asksQuestion이면 질문 기록(user_questions)을 남김"""
    facts = opening_facts(ctx, confirm_ids)
    tomorrow = tomorrow_sentence(ctx)
    if facts:
        said = [summary_sentence(facts), tomorrow, "틀린 게 있으면 말해 주세요."]
        return {"text": " ".join(s for s in said if s is not None), "acts": [], "asksQuestion": False}
    if question is not None:
        return {
            "text": question["text"],
            "acts": [{"type": "SERVER_Q", "ref": question["id"]}],
            "asksQuestion": True,
        }
    said = [tomorrow, "오늘 하루는 어땠어요?"]
    return {
        "text": " ".join(s for s in said if s is not None),
        "acts": [{"type": "REFLECT", "ref": None}],
        "asksQuestion": False,
    }
