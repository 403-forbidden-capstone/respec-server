"""본 레포 supabase/functions/_shared/calc/routine.ts의 서버판 (기준 d5fa55cd) — 루틴 제안: 기록에서 늦어지는 원인을 찾아 짧은 루틴 초안 (순수, 안건 D114)

원인 세 가지(늦잠 · 다시 잠듦 / 준비를 늦게 시작 / 전날 준비 부족), 기록이 있는 최근 아침 7번 중 같은 원인 4번 이상.
단계 시각은 기상 알람 기준 분(D29). 전날 밤 루틴만 시각을 고정(21:30 ~).
MorningFacts = dict (TS 키 그대로): date('YYYY-MM-DD') · weekday(0 일 ~ 6 토) · wakeAlarmAt · wakeConfirmedAt · wakeMissed ·
  prepareAlarmAt · prepareStartedAt · itemsDue · itemsLate — 시각은 epoch ms(없으면 None)
RoutineDetection = {cause, days, window} · RoutineDraft = {cause, title, goal, days, steps, reason, evidence}
"""

from collections.abc import Mapping, Sequence
from typing import Any

from ..js import js_round

__all__ = [
    "ROUTINE_CAUSES",
    "ROUTINE_DEFAULT_RULE",
    "detect_routine_cause",
    "has_morning",
    "morning_cause",
    "routine_draft",
    "suggest_routine",
]

MorningFacts = Mapping[str, Any]

# 판정 순서 = 제안 순서 (앞의 것이 일어나면 뒤의 것은 그 결과일 가능성이 큼)
ROUTINE_CAUSES: tuple[str, ...] = ("OVERSLEEP", "LATE_START", "NIGHT_PREP")

# window: 기록이 있는 최근 아침 몇 번을 볼지 · minDays: 그중 같은 원인이 몇 번 이상이면 제안
# lateWakeMinutes: 기상 확인이 첫 기상 알람보다 이 분을 넘게 늦으면 늦잠 · lateStartMinutes: 준비 알람이 울리고 이 분 이상 지나서 시작하면 늦게 시작
ROUTINE_DEFAULT_RULE: dict[str, int] = {
    "window": 7,
    "minDays": 4,
    "lateWakeMinutes": 10,
    "lateStartMinutes": 5,
}

_MIN = 60_000


def _minutes(start: float, end: float) -> float:
    return (end - start) / _MIN


def has_morning(f: MorningFacts) -> bool:
    """기록이 있는 아침인지 — 기상 알람이 있던 날만 셈"""
    return f.get("wakeAlarmAt") is not None


def morning_cause(f: MorningFacts, rule: Mapping[str, int] = ROUTINE_DEFAULT_RULE) -> str | None:
    """그날 원인 하나 (없으면 None). 순서: 늦잠 → 준비를 늦게 시작 → 전날 준비 부족"""
    if not has_morning(f):
        return None
    if f["wakeMissed"]:
        return "OVERSLEEP"
    confirmed = f.get("wakeConfirmedAt")
    if confirmed is not None and _minutes(f["wakeAlarmAt"], confirmed) > rule["lateWakeMinutes"]:
        return "OVERSLEEP"
    alarm_at, started_at = f.get("prepareAlarmAt"), f.get("prepareStartedAt")
    late_start = rule["lateStartMinutes"]
    if alarm_at is not None and started_at is not None and _minutes(alarm_at, started_at) >= late_start:
        return "LATE_START"
    if f["itemsDue"] > 0 and f["itemsLate"] > 0:
        return "NIGHT_PREP"
    return None


def detect_routine_cause(
    mornings: Sequence[MorningFacts],  # 오래된 → 최근
    *,
    rule: Mapping[str, int] = ROUTINE_DEFAULT_RULE,
    skip: Sequence[str] = (),
) -> dict[str, Any] | None:
    """기록이 있는 최근 아침 window번(모자라면 None) 중 같은 원인이 minDays번 이상인 것, 여럿이면 판정 순서로 앞의 것 하나.
    skip: 지금 루틴이 켜져 있거나, 대기 중이거나, 넘긴 뒤 기록이 3일 더 안 쌓인(D24 C) 원인 — 부르는 쪽이 정함"""
    recorded = [f for f in mornings if has_morning(f)]
    if len(recorded) < rule["window"]:
        return None
    win = recorded[-rule["window"] :]
    for cause in ROUTINE_CAUSES:
        if cause in skip:
            continue
        days = [f for f in win if morning_cause(f, rule) == cause]
        if len(days) >= rule["minDays"]:
            return {"cause": cause, "days": days, "window": rule["window"]}
    return None


def _avg(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _median(values: Sequence[float]) -> float | None:
    if not values:
        return None
    s = sorted(values)
    m = len(s) // 2
    return s[m] if len(s) % 2 else (s[m - 1] + s[m]) / 2


def _uniq_days(days: Sequence[int]) -> list[int]:
    return sorted(set(days))


def _step(name: str, minutes: int, alarm: bool, offset: int | None, at: str | None) -> dict[str, Any]:
    return {"name": name, "minutes": minutes, "alarm": alarm, "offsetFromWake": offset, "at": at}


def routine_draft(d: Mapping[str, Any]) -> dict[str, Any]:
    """원인 → 루틴 초안 (이름 · 요일 · 단계 · 근거 한 줄). 사용자는 루틴 편집(A04)에서 고쳐 저장"""
    days: list[MorningFacts] = d["days"]
    dates = [f["date"] for f in days]
    head = f"최근 아침 {d['window']}번 중 {len(days)}번"
    if d["cause"] == "OVERSLEEP":
        late = [
            _minutes(f["wakeAlarmAt"], f["wakeConfirmedAt"])
            for f in days
            if not f["wakeMissed"] and f.get("wakeConfirmedAt") is not None
        ]
        missed = sum(1 for f in days if f["wakeMissed"])
        a = _avg(late)
        tail = (
            f"기상 알람 뒤 평균 {js_round(a)}분 만에 일어났어요"
            if a is not None
            else "일어났는지 확인이 안 됐어요"
        )
        extra = f" (확인이 안 된 날 {missed}번 포함)" if a is not None and missed else ""
        return {
            "cause": d["cause"],
            "title": "일어나자마자 2단계",
            "goal": "다시 잠들지 않기",
            "days": _uniq_days([f["weekday"] for f in days]),
            "steps": [
                _step("물 한 잔", 2, False, 0, None),
                _step("창문 열고 불 켜기", 3, True, 3, None),
            ],
            "reason": f"{head}, {tail}{extra}",
            "evidence": {"dates": dates, "average": None if a is None else js_round(a), "missed": missed},
        }
    if d["cause"] == "LATE_START":
        delays = [_minutes(f["prepareAlarmAt"], f["prepareStartedAt"]) for f in days]
        gaps = [
            _minutes(f["wakeAlarmAt"], f["prepareAlarmAt"])
            for f in days
            if f.get("prepareAlarmAt") is not None
        ]
        gap = _median(gaps)
        start = js_round(
            0 if gap is None else gap
        )  # 준비 알람의 기상 기준 분 — 첫 단계가 준비 알람과 같은 때
        a = _avg(delays)
        assert a is not None  # 이 원인은 minDays번 이상 센 뒤라 비지 않음
        return {
            "cause": d["cause"],
            "title": "준비 바로 시작",
            "goal": "준비 알람에 맞춰 시작하기",
            "days": _uniq_days([f["weekday"] for f in days]),
            "steps": [
                _step("세수", 10, False, start, None),
                _step("옷 입기", 10, True, start + 10, None),
            ],
            "reason": f"{head}, 준비 알람이 울리고 평균 {js_round(a)}분 뒤에 시작했어요",
            "evidence": {"dates": dates, "average": js_round(a), "missed": 0},
        }
    # 전날 준비 부족 — 문제가 난 아침의 전날 밤 (월요일 아침이면 일요일 밤)
    return {
        "cause": d["cause"],
        "title": "전날 밤 준비",
        "goal": "아침에 챙길 것 줄이기",
        "days": _uniq_days([(f["weekday"] + 6) % 7 for f in days]),
        "steps": [
            _step("준비물 챙기기", 10, True, None, "21:30"),
            _step("옷 꺼내 두기", 5, False, None, "21:40"),
        ],
        "reason": f"{head}, 준비물을 아침에야 챙겼어요",
        "evidence": {"dates": dates, "average": None, "missed": 0},
    }


def suggest_routine(
    mornings: Sequence[MorningFacts],
    *,
    rule: Mapping[str, int] = ROUTINE_DEFAULT_RULE,
    skip: Sequence[str] = (),
) -> dict[str, Any] | None:
    """한 번에: 원인 찾기 → 초안 (없으면 None)"""
    d = detect_routine_cause(mornings, rule=rule, skip=skip)
    return routine_draft(d) if d else None
