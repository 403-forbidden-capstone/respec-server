"""본 레포 supabase/functions/_shared/briefing.ts의 서버판 — 알람 AI 음성 브리핑 순수 함수 (alarm-briefing이 씀, 앱 lib/alarmSync/briefing과 같은 규칙)

  · 일정 중요도는 목소리 · 말투 기본값만 정함. 사용자 수동 설정(profiles.alarm_voice_prefs)이 이김
  · 음성 단계: 말소리(voice_tone) 시작 단계 약 1 · 중 2 · 강 3에서 미루기 1번마다 +1(상한 3). 남은 여유 0분 이하면 4
  · 엔진: 1 · 2단계는 폰의 Android TTS, 3단계(엄마 Gacrux) · 4단계(긴급 Kore)는 미리 만든 Gemini 음성
  · 기상 = 전날 대화 다짐 + 오늘 일정, 출발 = 그 일정 시각 + 준비물 + 출발 촉구. 기록에 없는 말은 안 만듦
단계 키는 Edge의 JSON처럼 정수(GEMINI_STAGE) · 대본 texts는 글자 "1"~"4".
"""

import math
import re
from collections.abc import Sequence
from functools import cmp_to_key
from typing import Any

from .js import JS_WS, from_ms, js_max, js_min, js_number, js_number_to_string, js_trim
from .tz import format_ko_spoken_time

# Gemini TTS — 3 · 4단계. 한국어 대사는 text, 감정 · 속도 지시(영어)는 speech_metadata.style. 사용자 설정과 별개인 단계별 고정 목소리
TTS_MODEL = "gemini-3.8-flash-tts"
GEMINI_STAGE: dict[int, dict[str, str]] = {
    # 3단계 — 폭발한 한국 엄마 (지시문은 기획 확정본 그대로, 고치지 않음)
    3: {
        "voice": "Gacrux",
        "style": "\n\n".join(
            [
                "Perform in natural Korean as a furious, extremely worried Korean mother who has just discovered that her child is still sleeping and is about to miss an important appointment.",
                "Emotion: explosive anger, panic, desperation, frustration, and extreme urgency.",
                "Start with an explosive, piercing shout at the top of your voice. The very first word must be exceptionally loud, sharp, and startling, as if a Korean mother has suddenly burst into the bedroom to wake her oversleeping child.",
                "Use a mature, commanding female voice with powerful vocal projection. Sound like a real Korean mother who has completely lost her patience and is desperately trying to get her child out of bed.",
                "Speak at an extremely fast pace, significantly faster than normal conversation. Fire off short, forceful commands in rapid succession, with almost no pauses between sentences.",
                "Strongly emphasize the commands to wake up immediately. Maintain intense urgency and increase the emotional intensity throughout the speech. Sound genuinely furious and desperate, as if there is absolutely no time left to waste.",
                "Keep the delivery spontaneous, realistic, and overwhelmingly urgent. Do not sound like a professional voice actor, an announcer, or a cartoon character.",
                "Do not stretch out words, take long breaths, or slow down for dramatic effect. Maintain clear Korean pronunciation even while shouting at high speed.",
                "Do not read punctuation aloud.",
                'Deliver the command "지금 당장 일어나" with the strongest, most explosive shout in the entire speech, as if this is the mother\'s final warning. Immediately continue with the next command without slowing down.',
            ]
        ),
    },
    # 4단계 — 기존 긴급 목소리 · 지시 (앱에 든 gemini_urgent_sample.wav와 같은 설정)
    4: {
        "voice": "Kore",
        "style": "panicked, desperate shouting at the top of the voice; very fast, every phrase strongly stressed, breathless urgent intonation (forceful but never insulting)",
    },
}


def is_gemini_level(level: Any) -> bool:
    return not isinstance(level, bool) and level in (3, 4)


# 앱에 든 단계별 기본 예비 음성(res/raw)과 그 파일의 대사
GEMINI_FALLBACK_FILE: dict[int, str] = {3: "gemini_stage4_fallback.wav", 4: "gemini_urgent_sample.wav"}
GEMINI_FALLBACK_TEXT: dict[int, str] = {
    3: "야! 너 안 일어나?! 지금 몇 시인 줄 알아? 지금 당장 일어나! 빨리 일어나라고!",
    4: "야!!!!!!!!!! 지금 안 일어나면 진짜 늦어!!!! 지금 당장 일어나!!!!!!!",
}

# 사용자가 고르는 목소리는 Android 오프라인 TTS 번호. Gemini 4단계는 선택할 수 없음
VOICES: tuple[dict[str, str], ...] = (
    {"id": "Sulafat", "label": "따뜻한"},
    {"id": "Zephyr", "label": "밝은"},
    {"id": "Kore", "label": "단호한"},
)

TONES: dict[str, dict[str, str]] = {
    "GENTLE": {"label": "다정하게"},
    "NORMAL": {"label": "또렷하게"},
    "FIRM": {"label": "단호하게"},
}
# JS `r.tone in TONES`는 Object.prototype의 이름도 참 (원본 그대로)
_OBJECT_PROTOTYPE = frozenset(
    [
        "__defineGetter__",
        "__defineSetter__",
        "__lookupGetter__",
        "__lookupSetter__",
        "__proto__",
        "constructor",
        "hasOwnProperty",
        "isPrototypeOf",
        "propertyIsEnumerable",
        "toLocaleString",
        "toString",
        "valueOf",
    ]
)

# 중요도별 개발팀 기본값 — 목소리 · 말투
IMPORTANCE_VOICE: dict[str, dict[str, str]] = {
    "LOW": {"voice": "Sulafat", "tone": "GENTLE"},
    "NORMAL": {"voice": "Zephyr", "tone": "NORMAL"},
    "HIGH": {"voice": "Kore", "tone": "FIRM"},
}

DEFAULT_COACH_MAX = 4


def _num(value: float) -> int | float:
    """JSON으로 나갈 때 JS처럼 정수꼴 실수는 정수로"""
    return int(value) if isinstance(value, float) and value.is_integer() else value


def _truthy(value: Any) -> bool:
    """JS 참 거짓 — 빈 목록 · 빈 객체는 참"""
    if isinstance(value, list | dict):
        return True
    return bool(value) and value == value


def _get(value: Any, key: str) -> Any:
    return value.get(key) if isinstance(value, dict) else None


def clean_prefs(raw: Any) -> dict[str, Any]:
    """DB jsonb를 믿지 않고 아는 칸 · 맞는 값만 남김"""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = {}
    if isinstance(raw.get("enabled"), bool):
        out["enabled"] = raw["enabled"]
    voice = raw.get("voice")
    if isinstance(voice, str) and any(v["id"] == voice for v in VOICES):
        out["voice"] = voice
    tone = raw.get("tone")
    if isinstance(tone, str) and (tone in TONES or tone in _OBJECT_PROTOTYPE):
        out["tone"] = tone
    coach = raw.get("coachMax")
    if type(coach) in (int, float) and coach in (1, 2, 3, 4):
        out["coachMax"] = _num(coach)
    if isinstance(raw.get("escalate"), bool):
        out["escalate"] = raw["escalate"]
    return out


def resolve_voice(importance: str, prefs: dict[str, Any] | None = None) -> dict[str, Any]:
    """사용자 수동 설정 > 중요도별 기본값"""
    prefs = {} if prefs is None else prefs
    base = IMPORTANCE_VOICE.get(importance) if isinstance(importance, str) else None
    base = base or IMPORTANCE_VOICE["LOW"]
    enabled, voice, tone = prefs.get("enabled"), prefs.get("voice"), prefs.get("tone")
    return {
        "enabled": True if enabled is None else enabled,
        "voice": base["voice"] if voice is None else voice,
        "tone": base["tone"] if tone is None else tone,
        "coachMax": DEFAULT_COACH_MAX,
        "escalate": True,
        "manual": {"voice": voice is not None, "tone": tone is not None},
    }


# 말소리(alarms.voice_tone) → 시작 단계. 모르는 값 · 빈 값은 DB 기본값 NEUTRAL과 같이 2
START_LEVEL: dict[str, int] = {"CALM": 1, "NEUTRAL": 2, "DIRECT": 3}


def start_level_of(voice_tone: str | None = None, *_: Any) -> int:  # *_: .map(startLevelOf)의 남는 인자
    return START_LEVEL.get(voice_tone, 2) if isinstance(voice_tone, str) else 2


# ---------------------------------------------------------------------------
# 남은 여유 = 약속 − 이동 − (현재 시각 + 준비). 정확히 0분 경계를 구분하기 위해 시간 차이를 초 단위로 계산
#   기상: 약속 − 지금 − 준비 − 이동 / 출발: 약속 − 지금 − 이동
# ---------------------------------------------------------------------------

SLACK_SAFE_OVER = 30  # 이 분 초과면 여유
SLACK_CAUTION_OVER = 15  # 15 초과 ~ 30 이하 주의
SLACK_DANGER_OVER = 5  # 위험 구분(표시용) — 음성 단계에는 안 씀
SLACK_URGENT_OVER = 0  # 0분 이하는 Gemini 4단계


def _finite(n: Any) -> bool:
    return type(n) in (int, float) and math.isfinite(n)


def _known(n: Any) -> bool:
    return _finite(n) and n >= 0


def slack_minutes(s: dict[str, Any], now_ms: float) -> float | None:
    """남은 여유(분). 약속 시각 · 이동(기상이면 준비도)을 모르면 None"""
    appointment = s.get("appointmentAtMs")
    if not _finite(appointment) or not _known(s.get("travelMinutes")):
        return None
    if s.get("kind") == "WAKE" and not _known(s.get("prepMinutes")):
        return None
    used = s["travelMinutes"] + (s["prepMinutes"] if s.get("kind") == "WAKE" else 0)
    return _num((appointment - now_ms) / 60_000 - used)


def late_risk(slack: float | None, done: bool = False) -> str:
    """done = 이미 출발했거나(출발 기록) 기상 알람인데 이미 기상 확인함 → 지각 위험을 따지지 않음"""
    if done:
        return "DONE"
    if slack is None:
        return "UNKNOWN"
    if slack > SLACK_SAFE_OVER:
        return "SAFE"
    if slack > SLACK_CAUTION_OVER:
        return "CAUTION"
    if slack > SLACK_DANGER_OVER:
        return "DANGER"
    if slack > SLACK_URGENT_OVER:
        return "IMMINENT"
    return "URGENT"


def speech_level(snooze_count: float, risk: str, max_level: float, start_level: float = 1) -> int | float:
    """여유 0분 이하면 4, 아니면 시작 단계 + 미루기(상한 3). 미루기만으로는 4가 안 됨"""
    truncated = js_number(start_level)
    if math.isfinite(truncated):
        truncated = math.trunc(truncated)
    if truncated != truncated or truncated == 0:
        truncated = 1
    start = js_min(js_max(1, truncated), 3)
    level = 4 if risk == "URGENT" else js_min(start + js_max(0, snooze_count), 3)
    return _num(js_max(1, js_min(level, max_level)))


# ---------------------------------------------------------------------------
# 폰에서는 예약 시 계산해 저장한 여유 0분 시각과 현재 시간을 비교. startLevel = 말소리 시작 단계(없으면 1)
# ---------------------------------------------------------------------------


def _threshold_at_ms(s: dict[str, Any], slack: float) -> float | None:
    appointment = s.get("appointmentAtMs")
    if not _finite(appointment) or not _known(s.get("travelMinutes")):
        return None
    if s.get("kind") == "WAKE" and not _known(s.get("prepMinutes")):
        return None
    used = s["travelMinutes"] + (s["prepMinutes"] if s.get("kind") == "WAKE" else 0)
    return _num(appointment - (used + slack) * 60_000)


def urgent_at_ms(s: dict[str, Any]) -> float | None:
    """여유가 정확히 0분이 되는 시각. 4단계 Gemini(또는 Android 대체)로 변경"""
    return _threshold_at_ms(s, SLACK_URGENT_OVER)


def urgency_rule(s: dict[str, Any], start_level: int = 1) -> dict[str, Any]:
    return {"urgentAtMs": urgent_at_ms(s), "maxLevel": 4, "startLevel": start_level}


def level_at(rule: dict[str, Any], snooze_count: float, now_ms: float) -> int | float:
    urgent_at = rule.get("urgentAtMs")
    urgent = urgent_at is not None and now_ms >= urgent_at
    start = rule.get("startLevel")
    return speech_level(
        snooze_count, "URGENT" if urgent else "SAFE", rule["maxLevel"], 1 if start is None else start
    )


def engine_for(level: int, has_gemini_clip: bool) -> str:
    """3 · 4단계이고 Gemini 음성(개인화 캐시 또는 예비 WAV)이 있을 때만 Gemini"""
    return "GEMINI" if is_gemini_level(level) and has_gemini_clip else "ANDROID"


# 기상은 해제 전까지 무기한 울릴 수 있어 하루 전부터 캐시 준비. 출발 알림은 한 번 읽고 끝남
GEMINI_WINDOW_MIN: dict[str, int] = {"WAKE": 24 * 60, "DEPARTURE": 1}


def needs_gemini(rule: dict[str, Any], kind: str, ring_at_ms: float, level: int = 4) -> bool:
    """그 단계의 개인화 Gemini 음성이 필요한지 — 이 알람이 울리는 동안 실제로 그 단계가 될 수 있을 때만"""
    if rule["maxLevel"] < level:
        return False
    until = ring_at_ms + GEMINI_WINDOW_MIN.get(kind, math.nan) * 60_000
    if level == 4:
        urgent = rule.get("urgentAtMs")
        return urgent is not None and urgent < until
    start = rule.get("startLevel")
    return kind == "WAKE" or (1 if start is None else start) >= 3


def levels_to_prepare(rule: dict[str, Any]) -> list[int]:
    """미리 만들 단계 — 1 ~ 상한"""
    return [level for level in (1, 2, 3, 4) if level <= rule["maxLevel"]]


# Android TTS 높낮이 · 속도 — 단계별 고정값 (네이티브 BriefingRules.FALLBACK_VOICE와 같은 값). JSON에 1.0이 아니라 1
_LEVEL_VOICE: dict[int, dict[str, float]] = {
    1: {"pitch": 1, "rate": 1},
    2: {"pitch": 1, "rate": 1},
    3: {"pitch": 1.7, "rate": 1.5},
    4: {"pitch": 1.7, "rate": 1.5},
}

# Android 목소리 번호 — 늘 0(폰의 오프라인 한국어 목소리 중 이름순 첫째)
ANDROID_VOICE_INDEX = 0


def android_voice(_profile: dict[str, Any], level: int) -> dict[str, Any]:
    """높낮이 · 속도는 단계 고정값, 목소리 번호는 고정"""
    return {**_LEVEL_VOICE.get(level, {}), "voiceIndex": ANDROID_VOICE_INDEX}


# ---------------------------------------------------------------------------
# 전날 대화에서 꺼낸 기상 동기 — structured.v1에서 사용자가 직접 말했거나(stated) 확인한(confirmed) 것만
# ---------------------------------------------------------------------------

_WAKE_HABITS = frozenset(["snooze_repeat", "irregular_wake"])
_GOAL_MAX_CHARS = 60
_GOAL_MAX = 5


def _told(x: Any) -> bool:
    return _get(x, "source") in ("stated", "confirmed")


def _items(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _wake_habit(x: Any) -> bool:
    habit = _get(x, "habit")
    return isinstance(habit, str) and habit in _WAKE_HABITS


def _utf16_length(value: str) -> int:
    return len(value.encode("utf-16-le", errors="surrogatepass")) // 2


def wake_memo(sessions: Sequence[Any], review_date: str) -> dict[str, Any] | None:
    """그 기준일(알람 날 − 1)의 대화들에서 꺼냄. 꺼낼 것이 없으면 None
    goals = 사용자가 직접 말하거나 확인한 다짐 · 목표 문장 전부 (너무 긴 문장만 뺌)"""
    day = [
        s
        for s in sessions
        if _get(s, "schema_version") == "structured.v1"
        and _get(_get(s, "session"), "reference_date") == review_date
        and not _truthy(_get(_get(s, "other"), "safety_flag"))
    ]
    goals = [g for s in day for g in _items(_get(_get(s, "goals_routine"), "goals")) if _told(g)]
    wake_early = any(_wake_habit(g) for g in goals)
    habits = [h for s in day for h in _items(_get(s, "habit_signals")) if _told(h)]
    overslept = any(
        any(_told(w) and _get(w, "overslept") is True for w in _items(_get(s, "sleep_wake"))) for s in day
    ) or any(_wake_habit(h) for h in habits)
    snooze_repeat = any(_get(h, "habit") == "snooze_repeat" for h in habits)
    late_by_oversleep = any(
        any(
            _told(o) and _get(o, "is_late") is True and "overslept" in (_get(o, "causes") or [])
            for o in _items(_get(s, "schedule_outcomes"))
        )
        for s in day
    )
    texts: list[str] = []
    for g in goals:
        raw = _get(g, "goal_text")
        text = js_trim("" if raw is None else raw)
        if 0 < _utf16_length(text) <= _GOAL_MAX_CHARS and text not in texts:
            texts.append(text)
    texts = texts[:_GOAL_MAX]
    if not wake_early and not overslept and not late_by_oversleep and not texts:
        return None
    return {
        "wakeEarly": wake_early,
        "overslept": overslept or late_by_oversleep,
        "lateByOversleep": late_by_oversleep,
        "snoozeRepeat": snooze_repeat,
        "goals": texts,
    }


# ---------------------------------------------------------------------------
# 일정 고르기 · 브리핑 문장
# ---------------------------------------------------------------------------

# 기상 알람은 오늘 일정을 빠짐없이 안내함
MAX_APPOINTMENTS = math.inf
_IMPORTANCE_RANK: dict[str, int] = {"HIGH": 2, "NORMAL": 1, "LOW": 0}


def pick_appointments(
    appointments: Sequence[dict[str, Any]], max: float = MAX_APPOINTMENTS
) -> list[dict[str, Any]]:
    """DB에 있는 일정만, 시간순. 많으면 가장 가까운 일정 + 중요한 일정 순으로 max개를 고른 뒤 다시 시간순"""
    ordered = sorted(
        (a for a in appointments if js_trim(a["title"]) and _finite(a.get("atMs"))), key=lambda a: a["atMs"]
    )
    if len(ordered) <= max:
        return ordered
    first, rest = ordered[0], ordered[1:]

    def by(a: dict[str, Any], b: dict[str, Any]) -> float:
        rank = _IMPORTANCE_RANK.get(b.get("importance"), math.nan) - _IMPORTANCE_RANK.get(
            a.get("importance"), math.nan
        )
        return rank if rank and rank == rank else a["atMs"] - b["atMs"]

    chosen = [first, *sorted(rest, key=cmp_to_key(by))[: int(max) - 1]]
    return sorted(chosen, key=lambda a: a["atMs"])


def _join(xs: Sequence[str]) -> str:
    return ", ".join(xs)


def _spoken(at_ms: float, time_zone: str) -> str:
    return format_ko_spoken_time(from_ms(at_ms), time_zone)


def _appt_line(a: dict[str, Any], time_zone: str) -> str:
    return f"{_spoken(a['atMs'], time_zone)} {js_trim(a['title'])}"


def _titles(todos: Sequence[dict[str, Any]], kind: str) -> list[str]:
    return [t for t in (js_trim(x["title"]) for x in todos if x.get("type") == kind) if t]


def _schedule_sentence(data: dict[str, Any]) -> str:
    appts = [_appt_line(a, data["timeZone"]) for a in data["appointments"]]
    if not appts:
        return "오늘은 등록된 일정이 없어."
    if len(appts) == 1:
        return f"오늘은 {appts[0]} 일정이 있어."
    return f"오늘은 {_join(appts)} 순서로 일정이 있어."


def _important_sentence(data: dict[str, Any]) -> str | None:
    important = next((a for a in data["appointments"] if a.get("importance") == "HIGH"), None)
    return f"특히 {js_trim(important['title'])} 일정은 중요하니까 꼭 챙기자." if important else None


def _item_sentence(data: dict[str, Any], strong: bool = False) -> str | None:
    items = _titles(data["todos"], "ITEM")
    if not items:
        return None
    return f"{_join(items)} 챙겨야지!" if strong else f"챙길 것은 {_join(items)}."


def _task_sentence(data: dict[str, Any]) -> str | None:
    tasks = _titles(data["todos"], "TASK")
    return f"오늘 할 일은 {_join(tasks)}." if tasks else None


def _depart_sentence(data: dict[str, Any], strong: bool) -> str | None:
    if data.get("departAtMs") is None:
        return None
    t = _spoken(data["departAtMs"], data["timeZone"])
    return f"{t}에는 나가야 해!" if strong else f"{t}에는 나가야 해."


def _quoted(goals: Sequence[str]) -> str:
    return ", ".join(f'"{g}"' for g in goals)


def _present(lines: Sequence[str | None]) -> list[str]:
    return [s for s in lines if s is not None]


# 다짐 · 반성 문장 — 사용자가 말한 것만 (memo 칸이 true일 때만 그 문장). 다짐 문장이 있으면 모든 단계에서 빠짐없이
def _memo_gentle(m: dict[str, Any] | None) -> list[str]:
    if not m:
        return []
    return _present(
        [
            f"어제 다짐한 {_quoted(m['goals'])}, 오늘 실천해 보자."
            if m["goals"]
            else "어제 오늘부터는 일찍 일어나겠다고 했잖아."
            if m["wakeEarly"]
            else None,
            "늦잠 때문에 지각했던 거, 오늘은 다르게 해 보자."
            if m["lateByOversleep"]
            else "요즘 늦잠 때문에 힘들다고 했었지."
            if m["overslept"] and not m["wakeEarly"]
            else None,
        ]
    )


def _memo_firm(m: dict[str, Any] | None) -> list[str]:
    if not m:
        return []
    return _present(
        [
            f"어제 {_quoted(m['goals'])}, 이렇게 다짐했잖아."
            if m["goals"]
            else "어제 일찍 일어나겠다고 했잖아."
            if m["wakeEarly"]
            else None,
            "어제처럼 늦잠 자면 안 되잖아." if m["lateByOversleep"] else None,
        ]
    )


def _memo_shout(m: dict[str, Any] | None) -> list[str]:
    if not m:
        return []
    return _present(
        [
            "너 어제 늦잠 자서 지각했다며!" if m["lateByOversleep"] else None,
            f"어제 {_quoted(m['goals'])} 다짐했잖아!"
            if m["goals"]
            else "너 어제 일찍 일어나고 싶다며!"
            if m["wakeEarly"]
            else None,
            "다짐했으면 오늘 실천해야지!" if m["lateByOversleep"] or m["wakeEarly"] or m["goals"] else None,
        ]
    )


# 모든 단계에 오늘 전체 일정 · 준비물 · 다짐을 넣음 — 단계마다 말투 · 구성 · 세기만 달라짐 (Gemini 대본이 없을 때의 템플릿)
def _wake_text(level: int, data: dict[str, Any]) -> list[str | None]:
    schedule = _schedule_sentence(data)
    memo = data.get("memo")
    if level == 1:
        return [
            "좋은 아침이야.",
            schedule,
            _important_sentence(data),
            _item_sentence(data),
            _task_sentence(data),
            *_memo_gentle(memo),
            _depart_sentence(data, False),
            "슬슬 일어나서 준비해 보자.",
        ]
    if level == 2:
        return [
            "이제 정말 일어나야 해.",
            schedule,
            _item_sentence(data),
            *_memo_firm(memo),
            _depart_sentence(data, False),
            "이제 그만 자고 지금 준비를 시작하자.",
        ]
    if level == 3:
        return [
            "야! 이제 진짜 일어나야 돼!",
            *_memo_shout(memo),
            schedule,
            _item_sentence(data, True),
            _depart_sentence(data, True),
            "얼른 일어나서 준비해!",
        ]
    return [
        "야! 너 안 일어나?! 지금 안 일어나면 진짜 늦어!",
        schedule,
        _item_sentence(data, True),
        *_memo_shout(memo),
        "지금 당장 일어나! 빨리 일어나라고!",
    ]


def _departure_text(level: int, data: dict[str, Any]) -> list[str | None]:
    a = data["appointments"][0] if data["appointments"] else None
    what = _appt_line(a, data["timeZone"]) if a else None
    items = _titles(data["todos"], "ITEM")
    item_line = f"챙길 것: {_join(items)}." if items else None
    if level == 1:
        return [f"{what} 갈 시간이야." if what else "나갈 시간이야.", item_line, "이제 출발하자!"]
    if level == 2:
        return [
            f"{what}, 늦지 않게 지금 나가야 해!" if what else "늦지 않게 지금 나가야 해!",
            item_line,
            "바로 출발해!",
        ]
    if level == 3:
        return ["야, 지금 바로 나가야 돼.", f"{what} 있잖아." if what else None, item_line, "얼른 출발해!"]
    return [
        "야! 지금 당장 나가!",
        f"이러다 {js_trim(a['title'])} 늦는다고!" if a else "이러다 늦는다고!",
        f"{_join(items)} 챙기고 바로 출발해!" if items else "바로 출발해!",
    ]


_REPEATED_MARK = re.compile(r"([!?])\1+")
_MANY_MARKS = re.compile(r"[!?]{3,}")


def speakable(s: str) -> str:
    """소리 내 읽기 전에 이어 붙은 느낌표 · 물음표만 줄임 ("회의!!!" → "회의!", "?!?!" → "?!")"""
    return _MANY_MARKS.sub(lambda m: m.group()[:2], _REPEATED_MARK.sub(r"\1", s))


_EXCLAIM_NEXT_TO_QUESTION = re.compile(r"[!！]+(?=[?？])|(?<=[?？])[!！]+")
_EXCLAIM = re.compile(r"[!！]+")
_REPEATED_DOT = re.compile(rf"\.(?:[{JS_WS}]*\.)+")
_QUESTION_DOT = re.compile(r"([?？])\.")
_DOT_BEFORE_LETTER = re.compile(r"\.(?=[가-힣A-Za-z])")


def no_exclaim(s: str) -> str:
    """Android TTS용 — 느낌표를 지움 (네이티브 BriefingRules.androidText와 같은 규칙)
    "?!" · "!?"는 "?"로, 나머지 느낌표는 마침표로 바꾸고 바로 뒤에 글자가 붙어 있으면 띄어 씀. 이어진 마침표는 하나로"""
    s = _EXCLAIM_NEXT_TO_QUESTION.sub("", s)
    s = _EXCLAIM.sub(".", s)
    s = _REPEATED_DOT.sub(".", s)
    s = _QUESTION_DOT.sub(r"\1", s)
    s = _DOT_BEFORE_LETTER.sub(". ", s)
    return js_trim(s)


def is_android_level(level: int) -> bool:
    """1 · 2단계는 Android TTS가 읽음 — 느낌표 없이. 3 · 4단계는 Gemini TTS용이라 느낌표를 둠"""
    return level <= 2


def briefing_text(level: int, data: dict[str, Any]) -> str:
    """단계별 알람 음성 문장 — 알람이 울리는 동안 이 문장 하나를 읽음"""
    parts = _departure_text(level, data) if data.get("kind") == "DEPARTURE" else _wake_text(level, data)
    text = speakable(" ".join(s for s in parts if s))
    return no_exclaim(text) if is_android_level(level) else text


# ---------------------------------------------------------------------------
# 캐시 열쇠 — 문장 · 목소리 · 지시 · 모델이 같으면 같은 음성 (서버 · 앱 · 시험에서 같은 값: FNV-1a 64비트)
# ---------------------------------------------------------------------------


def _template(parts: dict[str, Any], key: str) -> str:
    """JS `${parts.key}` — 없으면 undefined, None이면 null"""
    if key not in parts:
        return "undefined"
    value = parts[key]
    if value is None:
        return "null"
    return js_number_to_string(value) if isinstance(value, int | float) else str(value)


def clip_hash(parts: dict[str, Any]) -> str:
    s = "\x00".join(_template(parts, key) for key in ("model", "voice", "style", "text"))
    h = 0xCBF29CE484222325
    for ch in s:
        h ^= ord(ch)
        h = (h * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
    return f"{h:016x}"


def briefing_clips(
    rule: dict[str, Any],
    profile: dict[str, Any],
    data: dict[str, Any],
    model: str | None = None,
    texts: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """단계별 문장 + Android TTS 값 + 캐시 열쇠 (3 · 4단계는 그 단계의 Gemini 모델 · 목소리 · 지시 · 대사가 다 들어감)
    texts = 미리 만든 개인화 기상 대본(wake_script.finalize_scripts). 없는 단계는 템플릿 문장. model None = TTS_MODEL"""
    model = TTS_MODEL if model is None else model
    out = []
    for level in levels_to_prepare(rule):
        given = texts.get(str(level)) if texts else None
        if given:
            text = no_exclaim(given) if is_android_level(level) else given
        else:
            text = briefing_text(level, data)
        g = GEMINI_STAGE[level] if is_gemini_level(level) else {"voice": profile.get("voice"), "style": ""}
        key = clip_hash({"text": text, "voice": g["voice"], "style": g["style"], "model": model})
        out.append({"level": level, "text": text, "hash": key, **android_voice(profile, level)})
    return out
