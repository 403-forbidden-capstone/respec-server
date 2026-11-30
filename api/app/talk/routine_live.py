"""아침 루틴 음성 진행 — 원본: 본 레포 `supabase/functions/_shared/ai/routine-live.ts`

기상 확인 뒤 루틴 화면에서 Gemini Live가 오늘 루틴을 한 단계씩 말로 안내 (자기 전 대화와 같은 Live, 지침 · 도구만 다름).
토큰 지침 = 루틴 안내 규칙 + 날짜 + 오늘 루틴 · 다음 알람 · 첫 일정. 도구 셋은 토큰에 잠김.
RoutineBrief = {title, goal, steps: [{title, minutes}], nextAlarm: {type, at(ISO)} | None, firstPlan: {title, at} | None}
"""

import math
from functools import cmp_to_key
from typing import Any

from app.core.read import js_trim
from app.shared import js

from .live_token import LIVE_MODEL, LIVE_SESSION_MS, live_date_note

# 언어 규칙은 자기 전 대화(LIVE_SYSTEM)와 같음 — 사용자가 말하는 언어로
ROUTINE_LIVE_SYSTEM = " ".join(
    [
        "You are the friendly voice coach of the Re:Spec Alarm app, guiding a university student through their morning routine right after they woke up.",
        "Language rule: always reply in the same language the user is speaking in their latest turn (Korean by default for the first sentence). If the user asks for another language, switch to it.",
        "Keep every reply short and spoken-friendly (one or two sentences). Be warm and energetic but calm.",
        "Start by greeting the user, say how many steps today's routine has, and present step 1 only. Then wait.",
        "Guide the steps strictly in the given order, one at a time. Never present a later step before the current one is done or skipped.",
        "When the user indicates the current step is finished (for example 했어, 다 했어, 마셨어, 끝, 응, done, in any wording or language), call the step_done function with that step number, then briefly praise and present the next step.",
        "When the user wants to skip the current step, call step_skipped with that step number, then present the next step. Never call these functions for a step you have not presented yet, and never call them twice for the same step.",
        "If the user talks about something else, answer in one short sentence and gently return to the current step. If the user says they need a moment, wait without repeating the step.",
        "After the last step is done or skipped, call routine_finished once, then close in one or two sentences using the next alarm and the first plan of the day if they are given below. Do not invent alarms or plans.",
        "A text message starting with [APP NOTE] comes from the app, not the user (for example, the user pressed a button on screen). Follow it and never read it aloud.",
        "You cannot see the screen. Never say you checked anything on the screen; the app does that when you call the functions.",
    ]
)


def _finite(v: Any) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool) and math.isfinite(v)


def _by_order(a: dict[str, Any], b: dict[str, Any]) -> float:
    x, y = a["raw"].get("order"), b["raw"].get("order")
    return x - y if _finite(x) and _finite(y) else a["index"] - b["index"]


def parse_routine_steps(json: Any) -> list[dict[str, Any]]:
    """routines.steps JSON → [{title, minutes}] (order 순). 이름 없는 칸은 빼고, 분이 없거나 이상하면 1분"""
    if not isinstance(json, list):
        return []
    kept = [
        {"raw": raw, "index": index}
        for index, raw in enumerate(json)
        if isinstance(raw, dict) and isinstance(raw.get("title"), str) and js_trim(raw["title"])
    ]
    kept.sort(key=cmp_to_key(_by_order))
    steps: list[dict[str, Any]] = []
    for x in kept:
        minutes = x["raw"].get("minutes")
        steps.append(
            {
                "title": js_trim(x["raw"]["title"]),
                "minutes": js.js_round(minutes) if _finite(minutes) and minutes > 0 else 1,
            }
        )
    return steps


def kst_clock(iso: str) -> str:
    """ISO → 한국 시각 'HH:MM'"""
    return js.to_iso(js.from_ms(js.ms(js.parse_iso(iso)) + 9 * 3_600_000))[11:16]


_ALARM_KO = {"PREPARE": "prepare alarm (준비 알람)", "DEPARTURE": "departure alarm (출발 알람)"}


def routine_brief_text(b: dict[str, Any]) -> str:
    """지침에 붙는 오늘 루틴 · 다음 알람 · 첫 일정"""
    steps = b["steps"]
    goal = f" (goal: {b['goal']})" if b.get("goal") else ""
    next_alarm, first_plan = b.get("nextAlarm"), b.get("firstPlan")
    lines = [
        "",
        "",
        f'Today\'s routine: "{b["title"]}"{goal}, {len(steps)} step{"" if len(steps) == 1 else "s"}:',
        *[
            f"{i + 1}. {s['title']} (about {js.js_number_to_string(s['minutes'])} min)"
            for i, s in enumerate(steps)
        ],
        f"Next alarm after the routine: {_ALARM_KO.get(next_alarm['type'], 'undefined')} at {kst_clock(next_alarm['at'])}."
        if next_alarm
        else "No more alarms are set for this morning.",
        f'First plan of the day: "{first_plan["title"]}" at {kst_clock(first_plan["at"])}.'
        if first_plan
        else "No plan is scheduled for the rest of today.",
    ]
    return "\n".join(lines)


def _step_parameters() -> dict[str, Any]:
    return {
        "type": "OBJECT",
        "properties": {"step": {"type": "INTEGER", "description": "Step number, starting at 1"}},
        "required": ["step"],
    }


# 도구 — 단계 번호는 1부터 (지침의 목록과 같음)
ROUTINE_TOOLS = [
    {
        "functionDeclarations": [
            {
                "name": "step_done",
                "description": "The user finished the current routine step. Call once per step, right after the user says it is done.",
                "parameters": _step_parameters(),
            },
            {
                "name": "step_skipped",
                "description": "The user wants to skip the current routine step.",
                "parameters": _step_parameters(),
            },
            {
                "name": "routine_finished",
                "description": "Every step is done or skipped. Call once before the closing sentence.",
                "parameters": {"type": "OBJECT", "properties": {}},
            },
        ],
    },
]


def routine_live_token_body(now: int, brief: str, model: str = LIVE_MODEL) -> dict[str, Any]:
    """토큰 요청 본문 — 자기 전 대화와 같은 모양 + 지침 · 도구만 루틴용"""
    return {
        "expireTime": js.to_iso(js.from_ms(now + LIVE_SESSION_MS)),
        "newSessionExpireTime": js.to_iso(js.from_ms(now + 60_000)),
        "bidiGenerateContentSetup": {
            "model": f"models/{model}",
            "generationConfig": {"responseModalities": ["AUDIO"]},
            "systemInstruction": {"parts": [{"text": ROUTINE_LIVE_SYSTEM + live_date_note(now) + brief}]},
            "tools": ROUTINE_TOOLS,
            "inputAudioTranscription": {},
            "outputAudioTranscription": {},
        },
    }
