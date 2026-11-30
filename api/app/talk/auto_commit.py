"""원본: 본 레포 supabase/functions/_shared/ai/auto-commit.ts — 자동 정리: [완료]를 안 눌러도 서버가 지난 기준일의 대화를 정리
(voice-commit의 서비스 키 길과 서버 스케줄러 작업 "voice-commit", 10분마다). 앱이 꺼져 있어도 돎.

  대상: 정리 안 됐거나 정리 뒤 말이 는 세션 구간(BEFORE_SLEEP · 안 끝남 · 사용자 말 있음), 최근 8일에 시작한 것
  언제: 구간의 기준일(server_state.day.review = D)이 끝난 뒤 = D+1 새벽 4시(KST). 마지막 말 뒤 기다림 없음
        04:00 경계에 들어오는 말은 빠지지 않음: 정리 중이면 그 앞까지 저장(STALE), 정리 뒤면 user_turns가 늘어 다음 실행이 다시 정리
  정리: voice-commit과 같은 commit_room. 쓰기는 서버 키 + user_id 직접 걸기
  한 번에: 정리 3개 · 새 정리는 60초 안에만 시작. 남은 것은 다음 실행
  실패 · 일부 실패(FAILED · PARTIAL)는 30분 → 1 · 2 · 4 · 8시간 쉬었다 다시. 대상이 없으면 Gemini를 안 부름
"""

import logging
import math
import time
import uuid
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime
from typing import Any

from app.core.errors import AppError

from ..shared.db import must
from ..shared.js import js_json, js_max, js_min, js_number, ms, parse_iso
from .context import seoul_iso, start_of
from .ko import seoul_local
from .turn_core import day_start_iso
from .view import add_days
from .voice_commit import COMMIT_STALE_MS, commit_room

log = logging.getLogger("respec.talk")

MAX_COMMITS_PER_RUN = 3
RUN_BUDGET_MS = 60_000
_LOOKBACK_DAYS = 8
RETRY_BASE_MS = 30 * 60_000
RETRY_MAX_MS = 8 * 60 * 60_000

_COLUMNS = "session_id, user_id, started_at, turns, server_state"


def _date_parse(value: Any) -> float:
    """Date.parse — 못 읽으면 NaN"""
    if not isinstance(value, str):
        return math.nan
    try:
        return ms(parse_iso(value))
    except (ValueError, OverflowError):
        return math.nan


def due_at(review: str) -> float:
    """기준일 review의 정리 시각(ms) — 다음 날 새벽 4시 (KST)"""
    return _date_parse(day_start_iso(add_days(review, 1)))


def needs_commit(st: dict[str, Any]) -> bool:
    """정리할 말이 남았는지 — findUncommitted와 같은 판단"""
    if st.get("ended") or st["counts"].get("user_turns") == 0:
        return False
    c = st.get("commit")
    if not (c and c.get("status") == "DONE"):
        return True
    at_turn = c.get("at_turn")
    turns = st["counts"].get("user_turns")
    return not (turns is not None and (math.inf if at_turn is None else at_turn) >= turns)


def retry_at(st: dict[str, Any]) -> float:
    """앞 시도가 아직 도는 중이거나 실패 뒤 쉬는 중이면 다시 시도해도 되는 때(ms), 아니면 0"""
    c = st.get("commit")
    status = c.get("status") if c else None
    if status == "RUNNING":
        return _date_parse(c.get("started_at")) + COMMIT_STALE_MS
    if status not in ("FAILED", "PARTIAL"):
        return 0
    attempts = js_number(c["attempts"]) if "attempts" in c else math.nan
    wait = js_min(RETRY_BASE_MS * 2 ** (js_min(attempts, 5) - 1), RETRY_MAX_MS)
    finished = c.get("finished_at")
    return _date_parse(c.get("started_at") if finished is None else finished) + wait


def _is_state(v: Any) -> bool:
    """r.server_state?.v === 1"""
    return isinstance(v, dict) and not isinstance(v.get("v"), bool) and v.get("v") == 1


async def run_auto_commit(deps: dict[str, Any]) -> dict[str, Any]:
    """deps = {service, llm(서버 LLM 관문), quota?, ioUserIds?, now?() → datetime, elapsed?() → ms}
    → {pending(정리가 필요한 구간 수), waiting(아직 때가 아니거나 쉬는 중), done[{session_id, status}],
       errors[{session_id, code}], left(이번 실행 한도로 넘긴 수)}"""
    out: dict[str, Any] = {"pending": 0, "waiting": 0, "done": [], "errors": [], "left": 0}
    llm = deps.get("llm")
    if llm is None or llm.client is None:
        return out
    now = deps["now"]() if deps.get("now") else datetime.now(UTC)
    t0 = time.monotonic()
    elapsed: Callable[[], float] = deps.get("elapsed") or (lambda: (time.monotonic() - t0) * 1000)
    today = seoul_local(seoul_iso(now))["date"]

    # shortcut: 최근 8일 구간을 모두 읽고 정리 여부는 여기서 가름 — 사용자가 많아지면 server_state 조건을 쿼리로 옮김
    raw = must(
        "conversation_sessions",
        await deps["service"]
        .from_("conversation_sessions")
        .select(_COLUMNS)
        .eq("session_type", "BEFORE_SLEEP")
        .is_("ended_at", None)
        .gte("started_at", start_of(add_days(today, -_LOOKBACK_DAYS)))
        .order("started_at", ascending=True),
    )
    rows = [
        r
        for r in raw or []
        if isinstance(r.get("turns"), list)
        and _is_state(r.get("server_state"))
        and needs_commit(r["server_state"])
    ]
    out["pending"] = len(rows)
    if not rows:
        return out

    now_ms = ms(now)

    def is_ready(r: dict) -> bool:
        st = r["server_state"]
        return now_ms >= js_max(due_at(st["day"]["review"]), retry_at(st))

    ready = [r for r in rows if is_ready(r)]
    out["waiting"] = len(rows) - len(ready)

    # 오래된 구간부터 — 같은 방의 앞 구간이 먼저 정리돼 뒤 구간의 commit_room이 앞 구간을 다시 안 부름
    for i, r in enumerate(ready):
        if len(out["done"]) + len(out["errors"]) >= MAX_COMMITS_PER_RUN or elapsed() >= RUN_BUDGET_MS:
            out["left"] = len(ready) - i
            break
        session_id = r.get("session_id")
        try:
            res = await commit_room(
                {
                    "userId": r.get("user_id"),
                    "userDb": deps["service"],
                    "service": deps["service"],
                    "llm": llm,
                    "quota": deps.get("quota"),
                    "ioUserIds": deps.get("ioUserIds"),
                },
                session_id,
                [],
                now,
            )
            out["done"].append({"session_id": session_id, "status": res.get("status")})
        except Exception as exc:  # noqa: BLE001
            # 실패는 세션의 commit(FAILED)에 남아 다음 실행이 쉬었다 다시 · CONFLICT는 그 사이 말이 들어온 것(다음 실행)
            code = exc.code if isinstance(exc, AppError) else "INTERNAL"
            log.error(
                "[auto-commit] 정리 실패: %s %s",
                session_id,
                code if isinstance(exc, AppError) else type(exc).__name__,
            )
            out["errors"].append({"session_id": session_id, "code": code})
    return out


def start_auto_commit(
    deps: dict[str, Any],
    wait_until: Callable[[Coroutine[Any, Any, None]], None],
    logger: logging.Logger = log,
) -> dict[str, Any]:
    """배치를 응답 뒤로 미룸 — pg_net은 10초만 기다리고 끊음. 응답(202)은 "시작했다"일 뿐 — 성공 · 실패는 로그로
    (시작 → 완료(errors 있으면 error 로그) 또는 실패, 같은 run_id). wait_until = 뒤에서 돌릴 곳(끝까지 살려 둠)"""
    run_id = str(uuid.uuid4())
    logger.info("[auto-commit] 시작 run=%s", run_id)

    async def job() -> None:
        try:
            out = await run_auto_commit(deps)
        except Exception as exc:  # noqa: BLE001
            why = exc.code if isinstance(exc, AppError) else type(exc).__name__
            logger.error("[auto-commit] 실패 run=%s %s", run_id, why)
            return
        write = logger.error if out["errors"] else logger.info
        write("[auto-commit] 완료 run=%s %s", run_id, js_json(out))

    wait_until(job())
    return {"accepted": True, "run_id": run_id}
