"""본 레포 supabase/functions/_shared/calc/pure-prep-basis.ts의 서버판 (기준 d5fa55cd) — 순수 준비시간(준비 시작 → 출발)의 기준 고르기

기상 ~ 출발 기록(옛 단위)은 여기서 안 씀.
PurePrepCandidate = dict: source('MANUAL'|'MODEL'|'HISTORY'|'PROFILE') · minutes · model?(MODEL만) · sampleCount?
TS의 `choosePurePrepBasis`에 있는 직접 값(manualMinutes) · 모델 출력(prediction · allowActualModel) 갈래는 서버 함수가 부르지 않아 옮기지 않음
(직접 값은 plan_core의 storedManual, 모델은 survey_pure_prep.py가 처리).
"""

import math
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from ..js import js_round, ms, parse_iso

__all__ = ["PURE_PREP_PROFILE_PRIOR", "choose_pure_prep_basis", "confirmed_pure_prep_history"]

PurePrepCandidate = dict[str, Any]

# 사용자가 직접 적은 값의 무게 (기록 10건과 같음) — 설정을 바꾼 값을 옛 기록이 바로 덮지 않게
PURE_PREP_PROFILE_PRIOR = 10
_MIN_HISTORY = 3
_MAX_HISTORY = 30


def _valid(x: Any) -> bool:
    return type(x) in (int, float) and math.isfinite(x) and 5 <= x <= 240


def _valid_observed(x: Any) -> bool:
    """5 ~ 9분은 직접 적은 값으로는 맞지만 자동 추정에 쓰기엔 튐 (D107의 관측 하한 10분)"""
    return _valid(x) and x >= 10


def choose_pure_prep_basis(
    *, profile_minutes: Any = None, historical_minutes: Sequence[float] = ()
) -> PurePrepCandidate | None:
    """historical_minutes = 끝난 실제 준비 기록(분), 최신순. 3건 이상이면 프로필 값을 앞선 값으로 섞음, 아니면 프로필 값"""
    observations = [v for v in historical_minutes if _valid_observed(v)][:_MAX_HISTORY]
    profile = profile_minutes if _valid(profile_minutes) else None
    if len(observations) >= _MIN_HISTORY:
        total = sum(observations)
        blended = (
            total / len(observations)
            if profile is None
            else (PURE_PREP_PROFILE_PRIOR * profile + total) / (PURE_PREP_PROFILE_PRIOR + len(observations))
        )
        return {"source": "HISTORY", "minutes": js_round(blended), "sampleCount": len(observations)}
    if profile is not None:
        return {"source": "PROFILE", "minutes": profile}
    return None


def _parse_ms(value: Any) -> int | None:
    """JS Date.parse — 못 읽으면 None"""
    try:
        return ms(parse_iso(str(value)))
    except (ValueError, TypeError, OverflowError):
        return None


def confirmed_pure_prep_history(
    records: Sequence[Mapping[str, Any]],
    cutoff: datetime,
    max_records: int = _MAX_HISTORY,
    since: datetime | None = None,
) -> list[float]:
    """실제로 끝난 지난 일만 — 준비 알람으로 시작해 위치로 출발이 확인된 것. 설정을 고친 뒤(since) 시작한 것만. 분, 출발 최신순"""
    before = ms(cutoff)
    after = None if since is None else ms(since)
    seen: set[tuple[int, int]] = set()
    found: list[tuple[int, float]] = []
    for r in records:
        if (
            r.get("prepare_started_source") != "PREPARE_ALARM"
            or r.get("departed_source") != "LOCATION"
            or not r.get("prepare_started_at")
            or not r.get("departed_at")
        ):
            continue
        start = _parse_ms(r["prepare_started_at"])
        depart = _parse_ms(r["departed_at"])
        if start is None or depart is None:
            continue
        minutes = (depart - start) / 60_000
        if (
            depart >= before
            or depart <= start
            or (after is not None and start < after)
            or not _valid_observed(minutes)
            or (start, depart) in seen
        ):
            continue
        seen.add((start, depart))
        found.append((depart, minutes))
    found.sort(key=lambda item: item[0], reverse=True)  # 안정 정렬 — 같은 출발 시각은 읽은 순서 (JS와 같음)
    return [minutes for _, minutes in found[: max(0, min(_MAX_HISTORY, max_records))]]
