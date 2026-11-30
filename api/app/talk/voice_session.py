"""voice-session — 대화 시작 · 이어 받기 — 원본: 본 레포 `supabase/functions/_shared/ai/voice-session.ts`. LLM을 부르지 않음(첫 마디는 서버 템플릿, ai_calls 0줄)

1) 문맥 읽기(context.py) → 대화 기준일(KST 새벽 4시 경계) → 2) 그 기준일 새벽 4시 뒤에 연 대화방(안 끝난 세션)이 있으면 이어 받음.
   방의 기준일이 지금과 다르면(4시 경계 전 규칙으로 만든 방) 같은 방의 다음 구간 세션을 만듦(prev_session_id로 이음)
3) 하루 5대화(다음 구간은 안 셈) · 하루 AI 호출 300 넘으면 세션 없이 limits.reached = DAY → 4) context.v1 한 번 만들어 server_state에 저장
5) 확인할 기록 · 서버 질문 고르기 → 첫 마디 템플릿 → turns[0]

deps = {userId, userDb, service, now?() → datetime, prompts?(지점) → Prompt}
  prompts = 서버 관문의 프롬프트 판 — server_state.prompts에 적는 판. 없으면 이미지에 든 판
"""

import copy
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from app.ai.gateway import bundled_source
from app.shared import js

from .context import read_context_rows, seoul_iso
from .context_core import build_context
from .ko import seoul_local
from .opening import MAX_SESSIONS_PER_DAY, opening_message
from .session import (
    calls_cap_reached,
    count_calls_since,
    count_sessions_since,
    create_session,
    find_open_session,
    find_uncommitted,
    limits_of,
    recent_questions,
    record_question,
    room_rows,
)
from .turn_core import day_start_iso, init_turn_state, life_date, pick_server_question
from .view import SERVER_CONFIRM_OPTS, VIEW_VERSION, add_days, pick_confirm_facts
from .voice_requests import read_session_request
from .voice_state import public_card

log = logging.getLogger("respec.talk")


def _now() -> datetime:
    """new Date() — 밀리초 단위"""
    now = datetime.now(UTC)
    return now.replace(microsecond=now.microsecond // 1000 * 1000)


def _clock(deps: dict[str, Any]) -> Callable[[], datetime]:
    now = deps.get("now")
    return _now if now is None else now


def _messages_of(turns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: t[k] for k in ("role", "text", "at") if k in t} for t in turns]


def with_card_times(st: dict[str, Any], turns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """만든 때(at)가 없는 예전 카드에 때를 어림해 채움(응답에만, 저장은 안 바꿈) — 카드가 처음 나온 처리 결과가 붙은 사용자 말의 때.
    못 찾으면 앞 카드의 때(없으면 첫 말)"""
    user_at = [t.get("at") for t in turns if t.get("role") == "user"]
    events = sorted(st["events"], key=lambda e: e["after_turn"])
    prev = turns[0].get("at") if turns else None
    out: list[dict[str, Any]] = []
    for c in st["cards"]:
        if c.get("at"):
            prev = c["at"]
            out.append(c)
            continue
        draft = c.get("draft")
        title = draft.get("title") if draft is not None else None
        summary = c.get("summary")
        e = next(
            (
                x
                for x in events
                if any(p["id"] == c["id"] for p in x["pending"])
                or (bool(title) and any(f"'{title}'" in q for q in x["clarify"]))
                or (bool(summary) and any(summary in a for a in x["applied"]))
            ),
            None,
        )
        found = None
        if e is not None:
            index = e["after_turn"] - 1
            found = user_at[index] if 0 <= index < len(user_at) else None  # JS: 음수 · 범위 밖은 undefined
        at = prev if found is None else found
        prev = at
        out.append({**c, "at": at} if at else c)
    return out


async def _out_of_row(
    deps: dict[str, Any], row: dict[str, Any], resumed: bool, sessions_today: int
) -> dict[str, Any]:
    st = row["server_state"]
    room = await room_rows(deps, row)
    return {
        "session_id": row.get("session_id"),
        "resumed": resumed,
        "rev": st["rev"],
        "turn_seq": st["counts"]["user_turns"],
        "day": {"review": st["day"]["review"], "morning": st["day"]["morning"]},
        "messages": _messages_of([turn for r in room for turn in r["turns"]]),  # 같은 방의 앞 구간 말까지
        "cards": [public_card(c, st["refs"]) for c in with_card_times(st, row["turns"])],
        "limits": limits_of(st, sessions_today),
        "prev_session_ids": [r.get("session_id") for r in room[:-1]],
    }


async def handle_voice_session(deps: dict[str, Any], body: Any) -> dict[str, Any]:
    """→ {session_id, resumed, rev, turn_seq, day, messages, cards, limits, prev_session_ids, uncommitted_session_ids}
    uncommitted_session_ids = 전 기준일에 연 방 중 정리가 안 된 것 (앱이 정리 요청 목록에 넣음)"""
    now = _clock(deps)()
    out = await _open_room({**deps, "now": lambda: now}, body)
    day = life_date(seoul_iso(now))
    uncommitted = await find_uncommitted(deps, day_start_iso(add_days(day, -1)), day_start_iso(day))
    return {**out, "uncommitted_session_ids": uncommitted}


async def _open_room(deps: dict[str, Any], body: Any) -> dict[str, Any]:
    req = read_session_request(body)
    now = _clock(deps)()
    rows = await read_context_rows(deps, now)
    now_iso, days = rows["nowIso"], rows["days"]

    # 이어 받기 — 기준일 새벽 4시 뒤에 연 대화방. 기준일이 다르면 같은 방의 다음 구간 — 앞 구간에 내 말이 없으면 그냥 새 세션
    prev: dict[str, Any] | None = None
    if req["resume"]:
        open_row = await find_open_session(deps, rows["dayStart"])
        if open_row is not None and open_row["server_state"]["day"]["review"] == days["review"]:
            count = await count_sessions_since(deps, rows["dayStart"])
            return await _out_of_row(deps, open_row, True, count)
        if open_row is not None and open_row["server_state"]["counts"]["user_turns"] > 0:
            prev = open_row

    # 상한 — 오류가 아니라 limits.reached. 다음 구간은 새 방이 아니라 대화 수 상한을 안 봄 (AI 호출 상한은 봄)
    sessions_today = await count_sessions_since(deps, rows["dayStart"])
    if (prev is None and sessions_today >= MAX_SESSIONS_PER_DAY) or calls_cap_reached(
        await count_calls_since(deps, rows["dayStart"])
    ):
        return {
            "session_id": None,
            "resumed": False,
            "rev": 0,
            "turn_seq": 0,
            "day": {"review": days["review"], "morning": days["morning"]},
            "messages": [],
            "cards": [],
            "limits": {"turns_left": 0, "sessions_left_today": 0, "reached": "DAY"},
            "prev_session_ids": [],
        }

    # 문맥 한 번 — 확인할 기록 · 서버 질문 고르기 (두 번 만드는 까닭: 질문 · 확인할 기록이 여는 방식(opening)을 정함)
    since = f"{add_days(seoul_local(now_iso)['date'], -7)}T00:00:00+09:00"
    recent = await recent_questions(deps, since)
    first = build_context(rows["input"])
    confirm = pick_confirm_facts(first["context"], SERVER_CONFIRM_OPTS)
    picked = pick_server_question(first["context"], {"askedInConversation": False, "recent": recent}, now_iso)
    question = picked["question"] if picked is not None else None
    built = build_context({**rows["input"], "question": question, "confirmFactIds": confirm})
    opening = opening_message(built["context"], question, confirm)

    core = dict(init_turn_state(built["context"]))
    events = core.pop("events")
    cards = core.pop("cards")
    fixes = core.pop("fixes")
    awaiting = core.pop("awaiting")
    carried = [] if prev is None else carry_cards(prev["server_state"], built["refs"])
    # 이어 받은 카드와 번호가 겹치지 않게 새 카드 번호는 그 뒤부터
    core["pendingSeq"] = js.js_max(core["pendingSeq"], *[js.js_number(c["id"][1:]) for c in carried])
    source = deps.get("prompts") or bundled_source
    state: dict[str, Any] = {
        "v": 1,
        "rev": 1,
        "view_version": VIEW_VERSION,
        "prompts": {point: (await source(point)).version for point in ("T1", "T2F", "T2")},
        "day": {
            "review": days["review"],
            "morning": days["morning"],
            "tz": days["tz"],
            "tz_supported": days["tzSupported"],
        },
        "ctx": built["context"],
        "refs": built["refs"],
        "confirm": confirm,
        "core": core,
        "events": events,
        "cards": [*carried, *cards],
        "fixes": fixes,
        "awaiting": None
        if awaiting is None
        else {
            "client_turn_id": "",
            "after_turn": awaiting["after_turn"],
            "cards": awaiting["cards"],
            "fixes": awaiting["fixes"],
        },
        "owed": None,
        "replies": {},
        "question": None
        if picked is None
        else {
            "id": picked["question"]["id"],
            "kind": picked["question"]["kind"],
            "target": picked["question"]["target_ref"],
            "subject_key": picked["subject_key"],
            "asked_at": now_iso if opening["asksQuestion"] else None,
        },
        "counts": {"user_turns": 0, "llm_calls": 0},
        "ended": False,
        "end_reason": None,
        "prev_session_id": prev.get("session_id") if prev is not None else None,
    }
    turns = [
        {
            "n": 0,
            "role": "ai",
            "text": opening["text"],
            "at": now_iso,
            "after_turn": 0,
            "source": "template",
            "trigger": "session",
            "acts": opening["acts"],
            "end": False,
            "flags": [],
            "guard": [],
        }
    ]
    row = await create_session(deps, {"startedAt": now_iso, "turns": turns, "state": state})

    if opening["asksQuestion"] and picked is not None:
        try:
            await record_question(
                deps,
                {
                    "sessionId": row.get("session_id"),
                    "kind": picked["question"]["kind"],
                    "subjectKey": picked["subject_key"],
                    "askedAt": now_iso,
                },
            )
        except Exception as exc:  # noqa: BLE001 — 대화는 이미 만들어졌음, 예산 셈에서만 빠짐
            log.error("[user_questions] 기록 실패: %s", type(exc).__name__)
    return await _out_of_row(deps, row, prev is not None, sessions_today + 1)


# 이어 받은 카드가 아직 열린 알람 바꾸기(ALARM_EDIT)면 — 어제 문맥의 별칭이라 오늘 문맥으로는 저장할 수 없음
CARRIED_STALE_ERROR = "날짜가 바뀌어 이 카드는 저장할 수 없어요. 다시 말하거나 직접 바꿔 주세요"
_OPEN = ("NEEDS_ESTIMATE", "READY", "NEEDS_PLACE", "FAILED")


def carry_cards(prev: dict[str, Any], refs: dict[str, Any]) -> list[dict[str, Any]]:
    """같은 방의 앞 구간 카드를 다음 구간으로 — 번호 · 상태 그대로. 약속 별칭(edit.appointment_id)은 앞 구간 풀이표의 값을
    'p:a#'로 옮겨 적음(refs를 고침). 열린 ALARM_EDIT만 FAILED"""
    out: list[dict[str, Any]] = []
    for c in prev["cards"]:
        card = copy.deepcopy(c)
        edit = card.get("edit")
        alias = edit.get("appointment_id") if edit is not None else None
        if alias:
            hit = prev["refs"]["appointments"].get(alias)
            if hit is not None:
                refs["appointments"][f"p:{alias}"] = hit
            card["edit"] = {**edit, "appointment_id": f"p:{alias}" if hit is not None else None}
        if card.get("kind") == "ALARM_EDIT" and card.get("status") in _OPEN:
            card.update({"status": "FAILED", "highlight": False, "error": CARRIED_STALE_ERROR})
        out.append(card)
    return out
