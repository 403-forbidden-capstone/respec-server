"""LLM 지점별 집계 — 운영 `ai_calls`(본 레포)를 최근 14일만. **io · user_id · session_id 칸은 읽지 않음**

Supabase 전송량을 아끼려고 처음(그리고 6시간마다)만 14일을 다 읽고, 평소에는 마지막으로 본 시각 10분 앞부터만 더 읽음.
**새 것부터** 읽음 — 줄이 상한(MAX_ROWS · MAX_PAGES)을 넘으면 빠지는 것은 늘 옛 줄이고, 그때는 capped · covered_from으로 알림.
들고 있는 것은 줄마다 작은 값 몇 개뿐. 읽기에 실패하면 직전 집계를 그대로 두고 error를 표시.
"""

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

from .rings import p50_p95

log = logging.getLogger("respec.ops")

TABLE = "ai_calls"
COLUMNS = "call_id,point,model,ok,error_code,latency_ms,attempts,created_at"
WINDOW = timedelta(days=14)
RECENT = timedelta(hours=24)
FULL_EVERY = timedelta(hours=6)
OVERLAP = timedelta(minutes=10)
PAGE = 1000
MAX_PAGES = 60
MAX_ROWS = 30_000
ERROR_TOP = 5

# (since, until) ISO 글자 — created_at이 since 이상 · until 이하(None이면 끝까지)인 줄을 새 것부터 최대 PAGE줄
FetchPage = Callable[[str, str | None], list[dict[str, Any]]]


class Call(NamedTuple):
    at: datetime
    point: str
    model: str
    ok: bool
    error: str | None
    latency_ms: int
    attempts: int


def _parse(row: Any) -> tuple[str, Call] | None:
    try:
        at = datetime.fromisoformat(str(row["created_at"]).replace("Z", "+00:00"))
        if at.tzinfo is None:
            return None
        error = row.get("error_code")
        return str(row["call_id"]), Call(
            at,
            str(row["point"])[:16],
            str(row.get("model") or "")[:80],
            bool(row["ok"]),
            None if error is None else str(error)[:40],
            int(row["latency_ms"]),
            int(row.get("attempts") if row.get("attempts") is not None else 1),
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def _stats(calls: list[Call]) -> dict[str, Any]:
    total = len(calls)
    failed = [c for c in calls if not c.ok]
    errors: dict[str, int] = {}
    for c in failed:
        code = c.error or "UNKNOWN"
        errors[code] = errors.get(code, 0) + 1
    return {
        "calls": total,
        "fail": len(failed),
        "fail_rate": round(len(failed) / total, 4) if total else None,
        # attempts 0 = 요청을 보내기 전에 실패(키 없음 등) — 걸린 시간에서는 뺌
        **p50_p95(c.latency_ms for c in calls if c.attempts > 0),
        "retried": sum(1 for c in calls if c.attempts > 1),
        "errors": dict(sorted(errors.items(), key=lambda kv: (-kv[1], kv[0]))[:ERROR_TOP]),
    }


class LlmCalls:
    def __init__(self, fetch_page: FetchPage) -> None:
        self._fetch = fetch_page
        self._rows: dict[str, Call] = {}
        self._full_at: datetime | None = None
        self._as_of: datetime | None = None
        self._error: str | None = None
        self._capped = False  # 창 안의 줄을 다 못 들고 있음 (집계는 최근 것만)

    def _read(self, since: str, rows: dict[str, Call]) -> bool:
        """새 것부터 since까지 읽어 rows에 담음. since까지 다 읽었으면 True, 상한에 먼저 닿으면 False"""
        read: set[str] = set()
        until: str | None = None
        until_at: datetime | None = None
        for _ in range(MAX_PAGES):
            new, oldest, oldest_at = 0, until, until_at
            for raw in self._fetch(since, until):
                parsed = _parse(raw)
                if parsed is None:
                    continue
                key, call = parsed
                new += key not in read
                read.add(key)
                rows[key] = call
                if oldest_at is None or call.at < oldest_at:
                    oldest, oldest_at = str(raw["created_at"]), call.at
            if new == 0 and oldest_at == until_at:
                return True
            if len(read) > MAX_ROWS:  # 더 읽어도 버릴 옛 줄
                return False
            until, until_at = oldest, oldest_at
        return False

    def refresh(self, now: datetime) -> None:
        full = self._full_at is None or now - self._full_at >= FULL_EVERY
        floor = now - WINDOW
        rows: dict[str, Call] = {} if full else dict(self._rows)
        since = floor
        if rows:
            since = max(floor, max(c.at for c in rows.values()) - OVERLAP)
        try:
            complete = self._read(since.isoformat(), rows)
        except Exception as exc:  # noqa: BLE001 — 직전 집계를 계속 씀. 로그는 종류만
            # RuntimeError(우리가 만든 "HTTP 500" 등)만 글, 그 밖은 종류 이름 (예외 글에 값이 섞일 수 있음)
            error = str(exc)[:60] if isinstance(exc, RuntimeError) else type(exc).__name__
            if error != self._error:  # 같은 실패가 이어지면 한 번만 로그
                log.warning("ai_calls 읽기 실패: %s", error)
            self._error = error
            return
        kept = {k: c for k, c in rows.items() if c.at >= floor}
        trimmed = len(kept) > MAX_ROWS
        if trimmed:
            kept = dict(sorted(kept.items(), key=lambda kv: kv[1].at)[-MAX_ROWS:])
        self._rows = kept
        # 이어 읽기에서는 전체를 다시 읽기 전까지 "일부" 표시를 유지
        self._capped = trimmed or not complete or (not full and self._capped)
        self._as_of = now
        self._error = None
        if full:
            self._full_at = now
        elif not complete:
            self._full_at = None  # 사이가 빔 → 다음 회차에 전체를 다시

    def summary(self, now: datetime) -> dict[str, Any]:
        calls = [c for c in self._rows.values() if c.at >= now.astimezone(UTC) - WINDOW]
        recent_from = now - RECENT
        points: list[dict[str, Any]] = []
        for point in sorted({c.point for c in calls}):
            mine = [c for c in calls if c.point == point]
            points.append(
                {
                    "point": point,
                    "d14": _stats(mine),
                    "h24": _stats([c for c in mine if c.at >= recent_from]),
                    "models": sorted({c.model for c in mine if c.model})[:6],
                    "last_at": max(c.at for c in mine).isoformat(),
                }
            )
        points.sort(key=lambda p: -p["d14"]["calls"])
        return {
            "window_days": WINDOW.days,
            "as_of": None if self._as_of is None else self._as_of.isoformat(),
            "error": self._error,
            "capped": self._capped,
            # 일부만일 때 집계에 담긴 가장 오래된 시각
            "covered_from": min(c.at for c in calls).isoformat() if self._capped and calls else None,
            "total": {"d14": _stats(calls), "h24": _stats([c for c in calls if c.at >= recent_from])},
            "points": points,
        }
