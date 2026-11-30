"""대화 세션 저장 · 읽기 (DB 쪽) — 원본: 본 레포 `supabase/functions/_shared/ai/session.ts`

conversation_sessions 한 줄이 한 대화. turns(말) · server_state(서버만 쥐는 값)의 안쪽 모양은 원본의 StoredTurn · ServerState · CommitState와 같은 칸 이름의 dict.
deps = {userId, userDb(부른 사람의 RLS — 읽기), service(서버 키 — 쓰기)}. 두 클라이언트 모두 user_id를 직접 걸어 남의 줄에 닿지 않게 함(남의 세션 = NOT_FOUND).
동시 요청 · 재시도: server_state.rev 비교-교체, 0줄이면 CONFLICT.
SessionRow = {session_id, user_id, session_type, input_mode, started_at, ended_at, turns, server_state}
"""

import logging
import math
from typing import Any

from app.core.errors import AppError
from app.shared import js
from app.shared.db import must, safe_db_message
from app.shared.supabase import Db

from .context import seoul_iso
from .context_core import db_ms
from .opening import MAX_AI_CALLS_PER_DAY, MAX_SESSIONS_PER_DAY, MAX_USER_TURNS

log = logging.getLogger("respec.talk")

_SESSION_COLUMNS = "session_id, user_id, session_type, input_mode, started_at, ended_at, turns, server_state"

# ai_calls에 AiCallRecord에서 그대로 옮기는 칸 (원본 insert 순서)
_CALL_COLUMNS = (
    "point",
    "prompt_id",
    "prompt_version",
    "model",
    "ok",
    "error_code",
    "latency_ms",
    "attempts",
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "thinking_tokens",
    "cost_usd",
    "stop_reason",
    "request_id",
    "flags",
)


def _is_number(v: Any) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool)


def _is_state(v: Any) -> bool:
    return isinstance(v, dict) and _is_number(v.get("v")) and v["v"] == 1 and _is_number(v.get("rev"))


def _to_row(raw: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(raw.get("turns"), list) or not _is_state(raw.get("server_state")):
        return None  # 서버가 만든 줄이 아님(앱이 연 빈 세션 등)
    return raw


# ───────── 읽기 ─────────


async def load_session(deps: dict[str, Any], session_id: str) -> dict[str, Any]:
    """세션 한 줄. 내 것이 아니거나 없거나 서버 상태가 없으면 NOT_FOUND"""
    raw = must(
        "conversation_sessions",
        await deps["userDb"]
        .from_("conversation_sessions")
        .select(_SESSION_COLUMNS)
        .eq("session_id", session_id)
        .eq("user_id", deps["userId"])
        .maybe_single(),
    )
    row = None if raw is None else _to_row(raw)
    if row is None:
        raise AppError("NOT_FOUND", "대화를 찾을 수 없어요")
    return row


async def find_open_session(deps: dict[str, Any], since_iso: str) -> dict[str, Any] | None:
    """오늘의 대화방 — since_iso(기준일 KST 새벽 4시) 뒤에 시작했고 아직 안 끝난 것 중 가장 최근.
    [완료]는 세션을 끝내지 않으므로 같은 기준일에 다시 열면 같은 방. ended(예전 방식으로 끝낸 세션)는 이어 받지 않음"""
    rows = must(
        "conversation_sessions",
        await deps["userDb"]
        .from_("conversation_sessions")
        .select(_SESSION_COLUMNS)
        .eq("user_id", deps["userId"])
        .eq("session_type", "BEFORE_SLEEP")
        .is_("ended_at", None)
        .gte("started_at", since_iso)
        .order("started_at", ascending=False),
    )
    for raw in rows or []:
        row = _to_row(raw)
        if row is not None and not row["server_state"].get("ended"):
            return row
    return None


async def find_uncommitted(deps: dict[str, Any], since_iso: str, until_iso: str) -> list[str]:
    """[since_iso, until_iso)에 연 방 중 정리가 안 됐거나 정리 뒤 말이 는 것 — 앱이 대신 정리하게.
    예전 방식으로 끝낸(ended) 세션 · 말 없는 방은 뺌"""
    rows = must(
        "conversation_sessions",
        await deps["userDb"]
        .from_("conversation_sessions")
        .select("session_id, server_state")
        .eq("user_id", deps["userId"])
        .eq("session_type", "BEFORE_SLEEP")
        .is_("ended_at", None)
        .gte("started_at", since_iso)
        .lt("started_at", until_iso),
    )

    def pending(r: dict[str, Any]) -> bool:
        state = r.get("server_state")
        if not _is_state(state) or state.get("ended") or state["counts"]["user_turns"] == 0:
            return False
        c = state.get("commit") or {}
        at_turn = c.get("at_turn")
        done = (
            c.get("status") == "DONE"
            and (math.inf if at_turn is None else at_turn) >= state["counts"]["user_turns"]
        )
        return not done

    return [r.get("session_id") for r in rows or [] if pending(r)]


async def room_rows(deps: dict[str, Any], row: dict[str, Any]) -> list[dict[str, Any]]:
    """대화방의 세션 줄 — 앞 구간(prev_session_id)들 + 이 세션, 오래된 것부터. 앞 구간을 못 읽으면 이 세션만"""
    prev = row["server_state"].get("prev_session_id")
    if not prev:
        return [row]
    try:
        return [*(await room_rows(deps, await load_session(deps, prev))), row]
    except Exception as exc:  # noqa: BLE001 — 원본: 어떤 실패든 이 세션만
        log.error("[conversation_sessions] 앞 구간을 못 읽음: %s", type(exc).__name__)
        return [row]


async def room_turns(deps: dict[str, Any], row: dict[str, Any]) -> list[dict[str, Any]]:
    """대화방의 말 전부 (화면 · Live 앞 대화)"""
    return [turn for r in await room_rows(deps, row) for turn in r["turns"]]


async def _count_since(
    db: Db, table: str, user_id: str, column: str, since_iso: str, until_iso: str | None = None
) -> int:
    q = db.from_(table).select(column, count="exact", head=True).eq("user_id", user_id).gte(column, since_iso)
    if until_iso is not None:
        q = q.lt(column, until_iso)
    res = await q
    if res.error:
        must(table, res)
    return 0 if res.count is None else res.count


async def count_sessions_since(deps: dict[str, Any], since_iso: str) -> int:
    """오늘 시작한 대화 수 — 하루 5대화 상한. 앱이 줄을 지워 줄이는 허점은 AI 호출 수 상한이 막음"""
    return await _count_since(
        deps["userDb"], "conversation_sessions", deps["userId"], "started_at", since_iso
    )


async def count_calls_since(deps: dict[str, Any], since_iso: str) -> int:
    """오늘 AI 호출 수 — ai_calls는 서버 키만 쓰는 표라 앱이 못 줄임"""
    return await _count_since(deps["userDb"], "ai_calls", deps["userId"], "created_at", since_iso)


async def recent_questions(deps: dict[str, Any], since_iso: str) -> list[dict[str, Any]]:
    """최근 질문 기록(모든 채널) — 질문 예산 셈. → [{kind, subject_key, asked_at(서울 ISO)}]"""
    rows = must(
        "user_questions",
        await deps["userDb"]
        .from_("user_questions")
        .select("kind, subject_key, asked_at")
        .eq("user_id", deps["userId"])
        .gte("asked_at", since_iso)
        .order("asked_at", ascending=False),
    )
    # DB가 준 시각 글자('…+00' 등)를 서울 ISO로 맞춰 줌 — turn_core는 서울 ISO만 읽음
    return [
        {
            "kind": r.get("kind"),
            "subject_key": r.get("subject_key"),
            "asked_at": seoul_iso(js.from_ms(db_ms(r["asked_at"]))),
        }
        for r in rows or []
    ]


# ───────── 쓰기 (서버 키) ─────────


async def create_session(deps: dict[str, Any], input_: dict[str, Any]) -> dict[str, Any]:
    """새 세션 줄. input_ = {startedAt, turns, state}. 하루 상한 확인은 부르는 쪽 몫"""
    raw = must(
        "conversation_sessions",
        await deps["service"]
        .from_("conversation_sessions")
        .insert(
            {
                "user_id": deps["userId"],
                "session_type": "BEFORE_SLEEP",
                "input_mode": "TEXT",
                "started_at": input_["startedAt"],
                "turns": input_["turns"],
                "server_state": input_["state"],
            }
        )
        .select(_SESSION_COLUMNS)
        .single(),
    )
    row = _to_row(raw)
    if row is None:
        raise AppError("INTERNAL", "대화를 만들지 못했어요. 잠시 후 다시 시도해 주세요")
    return row


async def save_session(
    deps: dict[str, Any], session_id: str, expected_rev: int, next_: dict[str, Any]
) -> None:
    """turns · server_state를 씀(next_ = {turns, state}). 기대한 rev와 다르면 CONFLICT.
    state.rev는 부르는 쪽이 +1 해서 넘김"""
    rows = must(
        "conversation_sessions",
        await deps["service"]
        .from_("conversation_sessions")
        .update({"turns": next_["turns"], "server_state": next_["state"]})
        .eq("session_id", session_id)
        .eq("user_id", deps["userId"])
        .eq("server_state->>rev", js.js_number_to_string(expected_rev))
        .select("session_id"),
    )
    if not rows:
        raise AppError("CONFLICT", "대화가 다른 곳에서 바뀌었어요. 다시 불러와 주세요")


async def record_question(deps: dict[str, Any], input_: dict[str, Any]) -> None:
    """서버 질문을 물었다는 기록 (질문 예산 셈). input_ = {sessionId, kind, subjectKey, askedAt}"""
    must(
        "user_questions",
        await deps["service"]
        .from_("user_questions")
        .insert(
            {
                "user_id": deps["userId"],
                "channel": "CHAT",
                "kind": input_["kind"],
                "subject_key": input_["subjectKey"],
                "session_id": input_["sessionId"],
                "asked_at": input_["askedAt"],
            }
        ),
    )


async def record_calls(
    deps: dict[str, Any], session_id: str | None, logs: list[dict[str, Any]], created_at: str
) -> None:
    """모델 호출 기록(ai_calls) — 호출마다 한 줄. logs = [{call: AiCallRecord, io}] (io는 시드 · 팀 계정만, 아니면 None).
    기록이 실패해도 던지지 않음(로그만). 대화에 속하지 않는 호출은 session_id None.
    ai/records.py row_of를 안 쓰는 까닭: 원본은 비용을 반올림하지 않고 created_at을 부른 쪽 값으로 넣음"""
    if not logs:
        return
    try:
        rows = []
        for item in logs:
            call = item["call"].row()
            rows.append(
                {
                    "user_id": deps["userId"],
                    "session_id": session_id,
                    **{column: call[column] for column in _CALL_COLUMNS},
                    "io": item.get("io"),
                    "created_at": created_at,
                }
            )
        res = await deps["service"].from_("ai_calls").insert(rows)
        if res.error:
            log.error(
                "[ai_calls] 기록 실패: %s %s",
                res.error.get("code") or "",
                safe_db_message(res.error.get("message")),
            )
    except Exception as exc:  # noqa: BLE001 — 기록 실패가 사용자의 턴을 막지 않게
        log.error("[ai_calls] 기록 실패: %s", type(exc).__name__)


# ───────── 상한 ─────────


def limits_of(state: dict[str, Any], sessions_today: int, reached: str | None = None) -> dict[str, Any]:
    turns_left = js.js_max(0, MAX_USER_TURNS - state["counts"]["user_turns"])
    if reached is None:
        reached = "TURN" if turns_left == 0 else None
    return {
        "turns_left": turns_left,
        "sessions_left_today": js.js_max(0, MAX_SESSIONS_PER_DAY - sessions_today),
        "reached": reached,
    }


def calls_cap_reached(calls_today: int) -> bool:
    return calls_today >= MAX_AI_CALLS_PER_DAY
