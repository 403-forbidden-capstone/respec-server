"""원본: 본 레포 supabase/functions/_shared/ai/voice-commit.ts — 대화 정리. 앱 [완료] 뒤 부름.

세션을 끝내지 않음 — 같은 날 다시 열면 같은 대화에 이어 말하고, 다음 [완료]가 대화 전체로 다시 정리함(commit.at_turn보다 말이 늘었을 때만).
다시 정리해도 겹치지 않음: 할 일은 같은 대화가 만든 것을 건너뜀 · 생활 기록은 빈 칸만 · 일정 · 알람은 카드 몫 · 일기는 고친 것을 안 덮음.
  1) 차지하기: server_state.rev 비교-교체로 commit = RUNNING. 앱이 [저장 안 함]을 눌렀는데 못 알린 카드(rejected_cards)도 REJECTED
  2) 추출: 대화 전체로 T2 한 번. 결과는 바로 server_state.commit.extract에 — 저장만 실패하면 다시 시도해도 T2를 또 부르지 않음
  3) 나누기: apply_final — 공개 JSON(structured.v1) 초안 + 저장할 것. 일정 · 알람은 저장하지 않고 확인 상태만
  4) 저장: 할 일 · 생활 기록 진술 칸(빈 칸만) — 단계마다 따로. 공개 JSON 저장 뒤 하루 일기(T5 한 번, 고친 일기는 그대로)
     사용자 표는 부른 사람의 RLS 클라이언트로, conversation_sessions · server_state는 서버 키
  5) 끝: commit = DONE | PARTIAL. 이미 DONE이고 그 뒤 말이 없으면 저장한 결과를 그대로

deps = {userId, userDb, service, llm(서버 LLM 관문), quota?(QuotaGate), ioUserIds?, now?() → datetime}
"""

import json
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from app.ai.gateway import edge_code, to_http_error
from app.ai.llm_types import LlmResult
from app.core.errors import AppError
from app.core.read import Reader, js_trim
from app.shared import js
from app.shared.db import must

from .context import seoul_iso
from .context_core import db_ms
from .final_core import (
    apply_final,
    drop_unasked_prep,
    drop_unstated_scores,
    finish_structured,
    is_duplicate_todo,
    record_date_in_range,
)
from .session import load_session, record_calls, save_session
from .structured_v1 import structured_problems
from .turn_core import apply_card_action
from .view import add_days, context_vars, spoken_time, view_transcript
from .voice_state import ctx_of, to_turn_state, turns_of, with_turn_state

log = logging.getLogger("respec.talk")

# RUNNING이 이만큼 지나면 앞 요청이 죽은 것으로 보고 다시 시도를 받음 (T2 19초 × 다시 시도 1번 + 저장)
COMMIT_STALE_MS = 90_000

_UNDEF: Any = object()  # JS undefined (칸이 없음 ≠ null)

_NOTHING = {"todos": 0, "daily_records": 0, "daily_journals": 0}


def _out_of(session_id: str, status: str) -> dict:
    return {"session_id": session_id, "status": status, "saved": {**_NOTHING}, "pending": [], "failed": []}


def call_io(deps: dict, result: LlmResult) -> dict | None:
    """ai_calls.io — AI_LOG_IO_USER_IDS에 든 사용자만 호출 입력 · 출력 글"""
    if deps["userId"] not in (deps.get("ioUserIds") or []):
        return None
    return {
        "input": result.user,
        "output": result.data if result.ok else None,
        "error": None if result.ok else result.reason,
    }


def _parse_ms(value: Any) -> float:
    """Date.parse — 못 읽으면 NaN"""
    if not isinstance(value, str):
        return float("nan")
    try:
        return js.ms(js.parse_iso(value))
    except (ValueError, OverflowError):
        return float("nan")


def _behind(c: dict, row: dict) -> bool:
    """이 정리 뒤에 사용자 말이 늘었는지 — at_turn이 없는 예전 정리는 세션을 끝냈으므로 늘 수 없음"""
    at_turn = c.get("at_turn", _UNDEF)
    return (
        at_turn is not _UNDEF
        and (0 if at_turn is None else at_turn) < row["server_state"]["counts"]["user_turns"]
    )


def _saved_card_ids(st: dict) -> list[str]:
    """지금 [저장]된 카드 번호 (정렬)"""
    return sorted(c["id"] for c in st["cards"] if c.get("status") == "SAVED")


def _cards_moved(c: dict, st: dict) -> bool:
    """이 정리 뒤에 카드가 더 저장됐는지 — saved_cards 없는 예전 정리는 비교 안 함"""
    saved = c.get("saved_cards", _UNDEF)
    return saved is not _UNDEF and ",".join(_saved_card_ids(st)) != ",".join(saved)


def _settled(row: dict, now_ms: float) -> dict | None:
    """이미 끝났거나(그 뒤 새 말 · 새 저장 카드 없음) 다른 요청이 처리 중이면 그 답 — 아니면 None(이번 요청이 처리)"""
    c = row["server_state"].get("commit")
    if (
        c is not None
        and c.get("status") == "DONE"
        and not _behind(c, row)
        and not _cards_moved(c, row["server_state"])
    ):
        return c.get("out")
    if (
        c is not None
        and c.get("status") == "RUNNING"
        and now_ms - _parse_ms(c.get("started_at")) < COMMIT_STALE_MS
    ):
        return _out_of(row["session_id"], "RUNNING")
    return None


def _is_conflict(exc: Exception) -> bool:
    return isinstance(exc, AppError) and exc.code == "CONFLICT"


async def _write_commit(deps: dict, session_id: str, commit: dict) -> None:
    """commit 칸만 바꿔 씀 — 그 사이 카드 동작이 rev를 올렸으면 다시 읽어 최대 3번"""
    for _ in range(3):
        row = await load_session(deps, session_id)
        st = row["server_state"]
        try:
            await save_session(
                deps,
                session_id,
                st["rev"],
                {"turns": row["turns"], "state": {**st, "rev": st["rev"] + 1, "commit": commit}},
            )
            return
        except Exception as exc:  # noqa: BLE001
            if not _is_conflict(exc):
                raise
    raise AppError("CONFLICT", "대화 정리를 저장하지 못했어요. 잠시 후 다시 시도해 주세요")


# ───────── 저장 단계 ─────────


async def save_todos(db: Any, user_id: str, session_id: str, todos: list[dict]) -> list[str]:
    """할 일 · 준비물 — 이미 있는 것(같은 키 + 같은 약속 · 날짜, 이 대화가 만든 것)은 건너뜀. 계획 순서대로 결과.
    voice-turn도 대화 중 준비물에 씀"""
    if not todos:
        return []
    # shortcut: 최근 500개와만 비교 — 할 일이 그보다 많아지면 키로 거르는 쿼리로
    existing = must(
        "todos",
        await db.from_("todos")
        .select("title, appointment_id, due_date, source_session_id")
        .eq("user_id", user_id)
        .order("created_at", ascending=False)
        .limit(500),
    )
    existing = [] if existing is None else existing
    results = ["duplicate" if is_duplicate_todo(t, existing, session_id) else "inserted" for t in todos]
    fresh = [t for t, r in zip(todos, results, strict=True) if r == "inserted"]
    if fresh:
        rows = [
            {
                "user_id": user_id,
                **_picked_as(t, ("appointment_id", "appointment_id")),
                "source_session_id": session_id,
                **_picked_as(t, ("title", "title"), ("todo_type", "todo_type"), ("due_date", "due_date")),
            }
            for t in fresh
        ]
        must("todos", await db.from_("todos").insert(rows))
    return results


def _picked_as(source: dict, *pairs: tuple[str, str]) -> dict:
    """있는 칸만 옮김 (JS에서 undefined 칸은 JSON에서 빠짐)"""
    return {to: source[key] for key, to in pairs if key in source}


async def _save_records(db: Any, user_id: str, plan: dict, review: str, storage: list[dict]) -> int:
    """daily_records — 사용자 진술용 칸(sleep_at · sleep_satisfaction · condition_note)의 빈 칸만 채움. 이미 다른 값이 있으면
    덮지 않고 kept_existing. 새 줄이면 data_source AI"""
    written = 0
    for r in plan["records"]:
        cols = list(r["values"])
        if not record_date_in_range(r["record_date"], review):
            for c in cols:
                storage.append(
                    {
                        "table": "daily_records",
                        "key": r["record_date"],
                        "column": c,
                        "result": "skipped_out_of_range",
                    }
                )
            continue
        cur = must(
            "daily_records",
            await db.from_("daily_records")
            .select("record_id, sleep_at, sleep_satisfaction, condition_note")
            .eq("user_id", user_id)
            .eq("record_date", r["record_date"])
            .maybe_single(),
        )
        patch: dict = {}
        for c, v in r["values"].items():
            keep = cur is not None and cur.get(c) is not None and not _same_value(cur[c], v)
            if not keep:
                patch[c] = v
            storage.append(
                {
                    "table": "daily_records",
                    "key": r["record_date"],
                    "column": c,
                    "result": "kept_existing" if keep else "written",
                }
            )
        if not patch:
            continue
        if cur is not None:
            must(
                "daily_records",
                await db.from_("daily_records")
                .update(patch)
                .eq("record_id", cur.get("record_id"))
                .eq("user_id", user_id),
            )
        else:
            must(
                "daily_records",
                await db.from_("daily_records").insert(
                    {"user_id": user_id, "record_date": r["record_date"], "data_source": "AI", **patch}
                ),
            )
        written += 1
    return written


def journal_facts(sessions: list[dict], date: str) -> dict | None:
    """하루 일기에 넣을 사실 — 그날(date) 대화들의 structured.v1에서 사용자가 말했거나 확인한 것(inferred 뺌) · 기록된 행동 ·
    날짜가 그날인 것만. 저장된 일정(카드 [저장]) · 저장된 준비물 · 할 일(todos)도 넣음(D31 A).
    사건 · 기분 · 행동 · 수면 · 일정 결과 · 일정 · 할 일이 하나도 없으면 None (일기를 만들지 않음 — 습관 · 목표만으로는 안 씀)"""

    def told(x: dict) -> bool:
        return x.get("source") != "inferred"

    # 위험 판정(other.safety_flag) 대화는 어떤 칸도 일기 입력에 넣지 않음
    day = [
        s
        for s in sessions
        if s["session"].get("reference_date") == date and not s["other"].get("safety_flag")
    ]
    events = [_picked(e, "text", "time") for s in day for e in s["day_review"]["events"] if told(e)]

    def flat(t: str) -> str:
        return _SPACES.sub("", t)

    # memorable은 출처 칸이 없음 — 같은 대화의 말한 · 확인한 사건 글과 같을 때만
    memorable: list[str] = []
    for s in day:
        m = s["day_review"].get("memorable")
        if m and any(told(e) and flat(e["text"]) == flat(m) for e in s["day_review"]["events"]):
            memorable.append(m)
    mood = [
        _picked(m, "mood", "fatigue", "stress", "causes", "condition_note")
        for m in (s["mood_condition"] for s in day)
        if told(m)
        and (
            len(m["mood"]) > 0
            or m.get("fatigue", _UNDEF) is not None
            or m.get("stress", _UNDEF) is not None
            or m.get("condition_note", _UNDEF) is not None
        )
    ]
    behavior = [
        {
            **_picked(b, "kind", "time", "minutes"),
            "appointment": (b.get("appointment") or {}).get("title"),
            **_picked(b, "reasons", "note"),
        }
        for s in day
        for b in s["behavior"]
        if b.get("status") == "recorded" and told(b) and b.get("date") == date
    ]
    sleep_wake = [
        _picked(w, "sleep_at", "wake_at", "wake_delay_minutes", "overslept", "sleep_satisfaction")
        for s in day
        for w in s["sleep_wake"]
        if told(w) and w.get("date") == date
    ]
    schedule_outcomes = [
        _picked(o, "appointment_title", "is_late", "late_minutes", "causes")
        for s in day
        for o in s["schedule_outcomes"]
        if o.get("status") == "recorded" and told(o) and o.get("date") == date
    ]
    habits = [
        _picked(h, "habit", "note")
        for s in day
        for h in s["habit_signals"]
        if told(h) and h.get("date") == date
    ]
    goals = [g.get("goal_text") for s in day for g in s["goals_routine"]["goals"] if told(g)]
    # D31 A — 실제로 저장된 것만: 일정은 카드 [저장](saved), 할 일 · 준비물은 넣었거나 이미 있던 것. 여러 대화에 같은 것이 나오면 한 번만
    plans = _uniq(
        [
            {
                **_picked(a, "title"),
                "day": _day_label(a.get("date"), date),
                "time": _spoken_of(a["time"]) if a.get("time") and not a.get("unclear") else None,
            }
            for s in day
            for a in s["appointments"]
            if told(a) and a.get("status") == "saved"
        ],
        lambda p: f"{_SPACES.sub('', p['title'])}|{_s(p['day'])}|{_s(p['time'])}",
    )
    todos = _uniq(
        [
            {
                **_picked(t, "title"),
                "kind": "준비물" if t.get("type") == "ITEM" else "할 일",
                "day": _day_label(t.get("due_date"), date),
                **({"for_plan": t["appointment_title"]} if "appointment_title" in t else {}),
            }
            for s in day
            for t in s["todos"]
            if told(t) and t.get("stored") in ("inserted", "duplicate")
        ],
        lambda t: f"{_SPACES.sub('', t['title'])}|{t['kind']}|{_s(t['day'])}",
    )
    if (
        len(events)
        + len(memorable)
        + len(mood)
        + len(behavior)
        + len(sleep_wake)
        + len(schedule_outcomes)
        + len(plans)
        + len(todos)
        == 0
    ):
        return None
    return {
        "events": events,
        "memorable": memorable,
        "mood": mood,
        "behavior": behavior,
        "sleep_wake": sleep_wake,
        "schedule_outcomes": schedule_outcomes,
        "habits": habits,
        "goals": goals,
        "plans": plans,
        "todos": todos,
    }


_SPACES = re.compile(f"[{js.JS_WS}]+")


def _picked(source: dict, *keys: str) -> dict:
    return {k: source[k] for k in keys if k in source}


def _s(v: Any) -> str:
    """JS 템플릿 `${v}` (글 · null)"""
    return "null" if v is None else str(v)


def _uniq(xs: list[dict], key: Callable[[dict], str]) -> list[dict]:
    """같은 키는 처음 것만"""
    seen: set[str] = set()
    out: list[dict] = []
    for x in xs:
        k = key(x)
        if k not in seen:
            seen.add(k)
            out.append(x)
    return out


def _day_label(d: str | None, date: str) -> str | None:
    """일기 날짜 기준 '오늘 · 내일 · 모레' — 그 밖은 날짜 그대로, 모르면 None"""
    if d is None:
        return None
    labels = {date: "오늘", add_days(date, 1): "내일", add_days(date, 2): "모레"}
    return labels.get(d, d)


def _spoken_of(hhmm: str) -> str:
    return spoken_time(js.js_number(hhmm[0:2]), js.js_number(hhmm[3:5]))


MOOD_KO: dict[str, tuple[str, str]] = {
    "good": ("좋고", "좋은"),
    "calm": ("차분하고", "차분한"),
    "tired": ("피곤하고", "피곤한"),
    "stressed": ("스트레스가 많고", "스트레스가 많은"),
    "anxious": ("불안하고", "불안한"),
    "sad": ("슬프고", "슬픈"),
    "angry": ("화가 나고", "화가 난"),
    "mixed": ("마음이 복잡하고", "마음이 복잡한"),
}


def _josa(w: str, a: str, b: str) -> str:
    """받침이 있으면 a, 없으면 b (한글이 아니면 a)"""
    c = ord(w[-1]) - 0xAC00 if w else -1
    return b if 0 <= c < 11172 and c % 28 == 0 else a


def fallback_diary(f: dict) -> str:
    """T5가 쓸 사실이 있는데 빈 글을 줬을 때의 대체 일기 — 사실 목록의 값만 이어 붙임(지어내지 않음).
    오늘 기분 · 사건 → 일정 → 준비물 · 할 일 순, 두세 문장"""
    out: list[str] = []
    moods = [m for m in dict.fromkeys(m for x in f["mood"] for m in x["mood"]) if m in MOOD_KO]
    if moods:
        words = [MOOD_KO[m][1 if i == len(moods) - 1 else 0] for i, m in enumerate(moods)]
        out.append(f"오늘은 {' '.join(words)} 하루였다.")
    if f["events"]:
        texts = [
            "" if e.get("text") is None else e["text"] for e in f["events"]
        ]  # JS join은 없는 값을 빈 글로
        out.append(f"{', '.join(texts)}.")
    for p in f["plans"][:2]:
        head = " ".join(x for x in (p.get("day"), f"{p['time']}에" if p.get("time") else None) if x)
        out.append(js_trim_start(f"{head} {p['title']}{_josa(p['title'], '이', '가')} 예정되어 있다."))
    items = [t["title"] for t in f["todos"] if t["kind"] == "준비물"]
    tasks = [t["title"] for t in f["todos"] if t["kind"] == "할 일"]
    if items:
        out.append(f"{', '.join(items)}{_josa(items[-1], '을', '를')} 챙기기로 했다.")
    if tasks:
        out.append(f"{', '.join(tasks)}{_josa(tasks[-1], '을', '를')} 하기로 했다.")
    return " ".join(out)


_LEADING = re.compile(f"\\A[{js.JS_WS}]+")


def js_trim_start(text: str) -> str:
    return _LEADING.sub("", text)


def _pretty(value: Any, depth: int = 0) -> str:
    """JSON.stringify(value, null, 2) — 숫자 · 글자 표기는 JS와 같게 (T5에 보내는 사실 글)"""
    pad = "  " * (depth + 1)
    end = "  " * depth
    if isinstance(value, dict):
        if not value:
            return "{}"
        body = ",\n".join(f"{pad}{js.js_json(str(k))}: {_pretty(v, depth + 1)}" for k, v in value.items())
        return f"{{\n{body}\n{end}}}"
    if isinstance(value, list | tuple):
        if not value:
            return "[]"
        body = ",\n".join(f"{pad}{_pretty(v, depth + 1)}" for v in value)
        return f"[\n{body}\n{end}]"
    return js.js_json(value)


async def _save_journal(
    deps: dict,
    session_id: str,
    date: str,
    now_iso: str,
    extracted_at: str | None,
    force: bool = False,
) -> int:
    """daily_journals — 그날 대화 전부(같은 reference_date)의 structured.v1로 T5 일기 1~2문장을 ai_summary에 (하루 한 줄).
    고친 일기(is_edited)는 안 건드림 · 이번 추출 뒤에 이 대화로 이미 만든 일기는 다시 안 만듦 · 쓸 사실이 없으면 안 씀.
    force = 정리 뒤 카드가 더 저장됨. 모델 실패는 던짐 → 이 단계만 실패(PARTIAL)"""
    db = deps["userDb"]
    cur = must(
        "daily_journals",
        await db.from_("daily_journals")
        .select("journal_id, is_edited, source_session_id, ai_summary, generated_at")
        .eq("user_id", deps["userId"])
        .eq("record_date", date)
        .maybe_single(),
    )
    # extractedAt 없음 = 예전 정리 — 이 대화의 일기가 있으면 그대로
    up_to_date = bool(
        not force
        and cur is not None
        and cur.get("source_session_id") == session_id
        and cur.get("ai_summary")
        and (
            extracted_at is None
            or (cur.get("generated_at") is not None and db_ms(cur["generated_at"]) >= _parse_ms(extracted_at))
        )
    )
    if (cur is not None and cur.get("is_edited")) or up_to_date:
        return 0
    sessions = must(
        "conversation_sessions",
        await deps["service"]
        .from_("conversation_sessions")
        .select("extracted_data")
        .eq("user_id", deps["userId"])
        .eq("extracted_data->session->>reference_date", date)
        .order("started_at", ascending=True),
    )
    data = [s.get("extracted_data") for s in sessions or []]
    facts = journal_facts(
        [d for d in data if isinstance(d, dict) and d.get("schema_version") == "structured.v1"], date
    )
    if facts is None:
        return 0
    variables = {"date_line": date, "facts": _pretty(facts)}
    res = await deps["llm"].call_point(
        "T5", variables, user_id=deps["userId"], gate=deps.get("quota"), record_call=False
    )
    await record_calls(deps, session_id, [{"call": res.call, "io": call_io(deps, res)}], now_iso)
    if not res.ok:
        raise RuntimeError(f"T5 실패: {res.code}")
    diary = js_trim(res.data["diary"])
    if diary == "":
        # 쓸 사실이 있는데 빈 글 — 사실 값만으로 만든 문장으로 저장 (로그엔 개수만, 글은 안 남김)
        diary = fallback_diary(facts)
        log.warning(
            "[voice-commit] T5 빈 일기 → 대체 문장 %s",
            json.dumps(
                {
                    "session_id": session_id,
                    "counts": {k: len(v) for k, v in facts.items()},
                    "fallback": diary != "",
                }
            ),
        )
        if diary == "":
            return 0
    row = {"ai_summary": diary, "source_session_id": session_id, "generated_at": now_iso}
    # is_edited = false 조건 — 읽은 뒤 사용자가 고쳤으면 덮지 않음(0줄 → 쓴 수 0)
    if cur is not None:
        updated = must(
            "daily_journals",
            await db.from_("daily_journals")
            .update(row)
            .eq("journal_id", cur.get("journal_id"))
            .eq("user_id", deps["userId"])
            .eq("is_edited", False)
            .select("journal_id"),
        )
        return 0 if updated is None else len(updated)
    must(
        "daily_journals",
        await db.from_("daily_journals").insert({"user_id": deps["userId"], "record_date": date, **row}),
    )
    return 1


_ISO_PREFIX = re.compile(r"\A[0-9]{4}-[0-9]{2}-[0-9]{2}T")


def _same_value(a: Any, b: Any) -> bool:
    """같은 값인지 — 시각은 DB가 돌려준 글자 모양(+00:00)과 달라도 같은 순간이면 같음"""
    if _strict_equal(a, b):
        return True
    return (
        isinstance(a, str)
        and isinstance(b, str)
        and _ISO_PREFIX.search(b) is not None
        and _parse_ms(a) == _parse_ms(b)
    )


def _strict_equal(a: Any, b: Any) -> bool:
    """JS `===` (JSON 값 — 불리언은 숫자와 다름, 5 === 5.0). 객체 · 목록은 같은 객체만"""
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if isinstance(a, int | float) and isinstance(b, int | float):
        return a == b
    if isinstance(a, str) and isinstance(b, str):
        return a == b
    return a is b


def _input_modes(row: dict) -> list[str]:
    """이 대화의 입력 방식 — 사용자 말 바로 뒤 AI 줄이 Live(소리로 한 답)면 음성, 아니면 글"""
    modes: set[str] = set()
    turns = row["turns"]
    for i, t in enumerate(turns):
        if t.get("role") == "user":
            nxt = turns[i + 1] if i + 1 < len(turns) else None
            modes.add("voice" if nxt is not None and nxt.get("source") == "live" else "text")
    return [m for m in ("text", "voice") if m in modes]


SESSION_TYPE = {"BEFORE_SLEEP": "night", "AFTER_WAKE": "morning", "ANYTIME": "anytime"}


def _transcript_of(row: dict) -> str:
    """transcript 칸 — 말 단위 turns를 글 한 덩어리로 (음성 차례도 받아쓴 글만)"""
    return "\n".join(
        f"{'사용자' if t.get('role') == 'user' else 'AI'}: {t.get('text')}" for t in row["turns"]
    )


_CARD_ID = re.compile(r"\Ac[0-9]{1,4}\Z")


def _read_rejected(r: Reader) -> list[str]:
    """rejected_cards — 카드 번호(c1 …) 배열, 없으면 빈 배열"""
    v = r.json("rejected_cards")
    if v is None:
        return []
    if (
        not isinstance(v, list)
        or len(v) > 50
        or not all(isinstance(x, str) and _CARD_ID.search(x) for x in v)
    ):
        r.problem_at("rejected_cards", "카드 번호(c1 …) 배열이어야 해요")
        return []
    return list(dict.fromkeys(v))


def _with_rejected(st: dict, ids: list[str], now_iso: str) -> dict:
    """앱이 거절한 카드를 서버 상태에 반영 — 아직 열린 카드만 REJECTED (끝난 카드 · 모르는 카드는 건너뜀)"""
    ts = to_turn_state(st)
    changed = False
    for card_id in ids:
        res = apply_card_action(
            ts, {"id": card_id, "action": "REJECTED"}, ctx_of(st, now_iso, []), st["counts"]["user_turns"]
        )
        if res["ok"] and res["status"] == "OK":
            ts = res["state"]
            changed = True
    if not changed:
        return st
    awaiting = st.get("awaiting")
    ctid = awaiting.get("client_turn_id") if awaiting is not None else None
    return with_turn_state(st, ts, "" if ctid is None else ctid)


# ───────── 요청 처리 ─────────


def _now(deps: dict) -> datetime:
    now = deps.get("now")
    return now() if now is not None else datetime.now(UTC)


async def handle_voice_commit(deps: dict, body: Any) -> dict:
    r = Reader.root(body)
    session_id = r.uuid("session_id", required=True) or ""
    rejected = _read_rejected(r)
    # refresh — 카드를 [저장]한 뒤 앱이 보냄: 이미 정리한 대화의 일기만 고침. 정리한 적 없거나 그 뒤 새 말이 있으면 SKIPPED
    refresh = r.bool("refresh") is True
    r.finish()
    return await commit_room(deps, session_id, rejected, _now(deps), refresh)


async def commit_room(
    deps: dict, session_id: str, rejected: list[str], now: datetime, refresh: bool = False
) -> dict:
    """대화방 정리 — 같은 방의 앞 구간(prev_session_id)을 먼저 그 구간의 기준일로 정리하고 이 세션을 정리.
    앞 구간을 못 끝냈으면 이 세션 결과를 PARTIAL(failed에 previous_session)로"""
    sd = {"userId": deps["userId"], "userDb": deps["userDb"], "service": deps["service"]}
    row = await load_session(sd, session_id)
    prev_id = row["server_state"].get("prev_session_id")
    prev_done = True
    if prev_id:
        try:
            p = await commit_room(deps, prev_id, rejected, now, refresh)
            prev_done = p.get("status") in ("DONE", "SKIPPED")
        except Exception as exc:  # noqa: BLE001
            log.error("[voice-commit] 앞 구간 정리 실패: %s", _why(exc))
            prev_done = False
    out = await _commit_session(deps, row, rejected, now, refresh)
    if prev_done or out.get("status") == "RUNNING":
        return out
    return {**out, "status": "PARTIAL", "failed": [*out["failed"], "previous_session"]}


def _why(exc: Exception) -> str:
    """로그에 남길 까닭 — 종류 · 오류 코드만 (예외 글에는 사용자 글 · DB 값이 섞일 수 있음)"""
    return exc.code if isinstance(exc, AppError) else type(exc).__name__


async def _commit_session(
    deps: dict, row: dict, rejected: list[str], now: datetime, refresh: bool = False
) -> dict:
    session_id = row["session_id"]
    now_iso = seoul_iso(now)
    sd = {"userId": deps["userId"], "userDb": deps["userDb"], "service": deps["service"]}
    early = _settled(row, js.ms(now))
    if early is not None:
        return early
    if row["server_state"]["counts"]["user_turns"] == 0:
        return _out_of(session_id, "SKIPPED")  # 첫 마디만 있는 대화 — 끝내지도 않음
    before = row["server_state"].get("commit")
    if refresh and (before is None or before.get("extract") is None or _behind(before, row)):
        return _out_of(session_id, "SKIPPED")

    # 1) 차지하기 — 겹친 요청은 rev 비교에서 하나만 이김. 세션은 끝내지 않음
    st = _with_rejected(row["server_state"], rejected, now_iso)
    prev = st.get("commit")
    at_turn = st["counts"]["user_turns"]  # 이번 정리가 다루는 말 수
    # 앞 시도의 추출은 같은 말까지 뽑은 것일 때만 다시 씀
    reuse = prev is not None and prev.get("extract") is not None and not _behind(prev, row)
    # 같은 추출을 다시 나누는데 카드가 더 저장됐으면 일기도 새로
    cards_saved = reuse and (_cards_moved(prev, st) or prev.get("redo_journal") is True)
    attempts = prev.get("attempts") if prev is not None else None
    commit: dict = {
        "status": "RUNNING",
        "attempts": (0 if attempts is None else attempts) + 1,
        "started_at": now_iso,
        "finished_at": None,
        "at_turn": at_turn,
        "extracted_at": prev.get("extracted_at") if reuse else None,
        "extract": prev.get("extract") if reuse else None,
        "out": None,
        "error": None,
    }
    try:
        await save_session(
            sd,
            session_id,
            st["rev"],
            {"turns": row["turns"], "state": {**st, "rev": st["rev"] + 1, "commit": commit}},
        )
    except Exception as exc:
        if not _is_conflict(exc):
            raise
        again = _settled(await load_session(sd, session_id), js.ms(now))
        if again is not None:
            return again
        raise  # 그 사이 말 · 카드가 바뀜 — 앱이 다음 열기 때 다시 보냄

    # 2) 추출 (앞 시도가 같은 말까지 이미 뽑았으면 그대로)
    extract = commit["extract"]
    if extract is None:
        ctx = ctx_of(st, now_iso, [])
        variables = {
            **context_vars(ctx),
            "transcript": view_transcript(turns_of(row["turns"]), {"userName": ctx["user"]["name"]}),
        }
        res = await deps["llm"].call_point(
            "T2", variables, user_id=deps["userId"], gate=deps.get("quota"), record_call=False
        )
        await record_calls(sd, session_id, [{"call": res.call, "io": call_io(deps, res)}], now_iso)
        if not res.ok:
            error = edge_code(res.code)
            await _write_commit(
                sd, session_id, {**commit, "status": "FAILED", "finished_at": now_iso, "error": error}
            )
            if res.code == "NOT_CONFIGURED":
                raise AppError("NOT_CONFIGURED", res.message)
            base = to_http_error(res)  # 공급자 원문은 서버 로그에만
            raise AppError("LLM_UNAVAILABLE", base.message, base.details)
        extract = res.data
        commit["extract"] = extract
        commit["extracted_at"] = now_iso
        await _write_commit(sd, session_id, commit)

    # 3) 나누기 4) 저장 — 카드는 그 사이 저장됐을 수 있어 지금 상태로
    latest = (await load_session(sd, session_id))["server_state"]
    user_texts = [t["text"] for t in row["turns"] if t.get("role") == "user"]
    plan = apply_final(
        drop_unasked_prep(drop_unstated_scores(extract, user_texts), row["turns"]),
        latest["ctx"],
        latest["refs"],
        latest["cards"],
    )
    saved = {**_NOTHING}
    failed: list[str] = []
    storage: list[dict] = []
    todo_results: list[str | None] = [None for _ in plan["todos"]]

    async def step(name: str, fn: Callable[[], Awaitable[None]]) -> None:
        try:
            await fn()
        except Exception as exc:  # noqa: BLE001 — 단계마다 따로 (원본)
            log.error("[voice-commit] %s 저장 실패: %s", name, _why(exc))
            failed.append(name)

    async def todos_step() -> None:
        nonlocal todo_results
        todo_results = await save_todos(deps["userDb"], deps["userId"], session_id, plan["todos"])
        saved["todos"] = sum(1 for r in todo_results if r == "inserted")

    await step("todos", todos_step)
    if "todos" in failed:
        todo_results = ["failed" for _ in plan["todos"]]
    for i, t in enumerate(plan["todos"]):
        result = todo_results[i] if i < len(todo_results) else None
        storage.append(
            {
                "table": "todos",
                "key": t["title"],
                "column": None,
                "result": "failed" if result is None else result,
            }
        )

    async def records_step() -> None:
        saved["daily_records"] = await _save_records(
            deps["userDb"], deps["userId"], plan, st["day"]["review"], storage
        )

    await step("daily_records", records_step)
    if "daily_records" in failed:
        # 실패한 날짜 · 칸도 결과에 남김 (다시 시도하면 채워짐)
        for r in plan["records"]:
            if any(x["table"] == "daily_records" and x["key"] == r["record_date"] for x in storage):
                continue
            for c in r["values"]:
                storage.append(
                    {"table": "daily_records", "key": r["record_date"], "column": c, "result": "failed"}
                )

    structured_saved = False

    async def sessions_step() -> None:
        nonlocal structured_saved
        prompt = await deps["llm"].prompts("T2")
        session_type = SESSION_TYPE.get(row.get("session_type"))
        structured = finish_structured(
            plan,
            {
                "session_id": session_id,
                "reference_date": st["day"]["review"],
                "session_type": "anytime" if session_type is None else session_type,
                "input_modes": _input_modes(row),
                "started_at": row.get("started_at"),
                "ended_at": now_iso,
                "extracted_at": now_iso,
                "extractor": {"prompt": f"{prompt.id}@{prompt.version}", "schema": "extract.v2"},
            },
            storage,
            todo_results,
        )
        problems = structured_problems(structured)
        if problems:
            raise RuntimeError(f"structured.v1 검사 실패: {' / '.join(problems[:5])}")
        must(
            "conversation_sessions",
            await deps["service"]
            .from_("conversation_sessions")
            .update(
                {
                    "transcript": _transcript_of(row),
                    "extracted_data": structured,
                    "apply_status": "APPLIED" if not failed else "PENDING",
                }
            )
            .eq("session_id", session_id)
            .eq("user_id", deps["userId"]),
        )
        structured_saved = True

    await step("conversation_sessions", sessions_step)

    # 일기는 공개 JSON이 저장된 뒤에만. 이번 대화가 위험 판정이면 일기 단계를 건너뜀
    async def journal_step() -> None:
        saved["daily_journals"] = await _save_journal(
            deps, session_id, st["day"]["review"], now_iso, commit.get("extracted_at"), cards_saved
        )

    if structured_saved and not plan["draft"]["other"].get("safety_flag"):
        await step("daily_journals", journal_step)

    # 5) 끝 — 저장한 답은 at_turn까지의 결과. 정리하는 사이 새 말이 왔으면 이 요청에는 STALE
    out = {
        "session_id": session_id,
        "status": "DONE" if not failed else "PARTIAL",
        "saved": saved,
        "pending": [p["text"] for p in plan["draft"]["pending"]],
        "failed": failed,
    }
    redo = cards_saved and (not structured_saved or "daily_journals" in failed)
    await _write_commit(
        sd,
        session_id,
        {
            **commit,
            "status": "DONE" if out["status"] == "DONE" else "PARTIAL",
            "finished_at": now_iso,
            "out": out,
            "error": None if not failed else ",".join(failed),
            "saved_cards": _saved_card_ids(latest),
            **({"redo_journal": True} if redo else {}),
        },
    )
    if out["status"] == "DONE":
        counts = (await load_session(sd, session_id))["server_state"]["counts"]
        if counts["user_turns"] > at_turn:
            return {**out, "status": "STALE"}
    return out
