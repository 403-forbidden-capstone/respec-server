"""voice-session · voice-turn이 같이 쓰는 모양 바꾸기 — 원본: 본 레포 `supabase/functions/_shared/ai/voice-state.ts`

TurnState(turn_core) ↔ server_state의 core · events · cards · fixes · awaiting 칸, 앱에 내보내는 카드 · 정정 모양
(모델이 쓴 별칭 a# · f#은 DB id로), turns → 프롬프트 화면용 Turn[].
"""

import copy
import re
from typing import Any

# ───────── TurnState ↔ server_state ─────────

_APPOINTMENT_ALIAS = re.compile(r"\Aa[0-9]+\Z")
_ALARM_ALIAS = re.compile(r"\Aal[0-9]+\Z")


def to_turn_state(st: dict[str, Any]) -> dict[str, Any]:
    """server_state → turn_core가 다루는 한 덩어리. 입력을 안 바꾸도록 복사해서 줌"""
    state = copy.deepcopy(st)
    awaiting = state["awaiting"]
    return {
        **state["core"],
        "events": state["events"],
        "cards": state["cards"],
        "fixes": state["fixes"],
        "awaiting": None
        if awaiting is None
        else {key: awaiting[key] for key in ("after_turn", "cards", "fixes")},
    }


def with_turn_state(st: dict[str, Any], ts: dict[str, Any], client_turn_id: str) -> dict[str, Any]:
    """turn_core 결과를 server_state에 담은 새 상태 (rev · counts 등은 그대로 복사). awaiting에는 이번 요청의 client_turn_id"""
    nxt = copy.deepcopy(st)
    core = copy.deepcopy(ts)
    events = core.pop("events")
    cards = core.pop("cards")
    fixes = core.pop("fixes")
    awaiting = core.pop("awaiting")
    nxt["core"] = core
    nxt["events"] = events
    nxt["cards"] = cards
    nxt["fixes"] = fixes
    nxt["awaiting"] = (
        None
        if awaiting is None
        else {
            "client_turn_id": client_turn_id,
            "after_turn": awaiting["after_turn"],
            "cards": awaiting["cards"],
            "fixes": awaiting["fixes"],
        }
    )
    # 카드로 저장한 약속 · 알람의 DB id를 별칭 풀이표(refs)에 옮겨 적음 — 앱이 알려 준 값 (turn_core bound)
    refs = nxt["refs"]
    for alias, db_id in core["bound"].items():
        if _APPOINTMENT_ALIAS.search(alias) and alias not in refs["appointments"]:
            refs["appointments"][alias] = {"appointment_id": db_id, "participant_id": ""}
        elif _ALARM_ALIAS.search(alias) and alias not in refs["alarms"]:
            refs["alarms"][alias] = {"alarm_id": db_id}
    # 기록 정정 대상(참여 행 id)을 사실 별칭에서 풀어 채움
    for f in nxt["fixes"]:
        if f.get("participant_id") is None:
            f["participant_id"] = (refs["facts"].get(f["fact"]) or {}).get("participant_id")
    return nxt


def ctx_of(st: dict[str, Any], now_iso: str, events: list[dict[str, Any]]) -> dict[str, Any]:
    """이번 요청 시각의 컨텍스트 — 저장한 스냅숏에 지금 시각과 보여 줄 처리 결과만 바꿔 끼움"""
    return {
        **copy.deepcopy(st["ctx"]),
        "session": {**st["ctx"]["session"], "now": now_iso},
        "events": copy.deepcopy(events),
    }


def with_schedule(ctx: dict[str, Any], s: dict[str, Any]) -> dict[str, Any]:
    """모델 화면(T2F · T1)의 일정 · 알람을 대화의 지금 상태(카드로 저장 · 변경한 값)로 바꿔 끼움. s = {appointments, alarms}.

    세션 시작 스냅숏만 보여 주면 대화 중 만든 · 바꾼 일정이 안 보임 — 별칭(a#)도 상태와 같게."""
    today = ctx["dates"]["today"]
    tomorrow = ctx["dates"]["tomorrow"]

    def day_of(date: str) -> str:
        if date <= today:
            return "today"
        return "tomorrow" if date == tomorrow else "later"

    appt_day = {a["ref"]: day_of(a["date"]) for a in s["appointments"]}

    def pick(xs: list[dict[str, Any]], day: Any) -> dict[str, list[dict[str, Any]]]:
        return {name: [x for x in xs if day(x) == name] for name in ("today", "tomorrow", "later")}

    def alarm_day(a: dict[str, Any]) -> str:
        ref = a.get("appointment_ref")
        return (appt_day.get(ref) if ref is not None else None) or day_of(a["date"])

    ap = pick(copy.deepcopy(s["appointments"]), lambda a: day_of(a["date"]))
    al = pick(copy.deepcopy(s["alarms"]), alarm_day)
    out = {k: v for k, v in ctx.items() if k != "later"}
    out["today"] = {**ctx["today"], "appointments": ap["today"], "alarms": al["today"]}
    out["tomorrow"] = {**ctx["tomorrow"], "appointments": ap["tomorrow"], "alarms": al["tomorrow"]}
    if len(ap["later"]) > 0 or len(al["later"]) > 0:
        out["later"] = {"appointments": ap["later"], "alarms": al["later"]}
    return out


def _copied(source: dict[str, Any], *keys: str) -> dict[str, Any]:
    """있는 칸만 옮김 — 없는 칸(undefined)은 결과에도 없음"""
    return {k: source[k] for k in keys if k in source}


def turns_of(stored: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for i, t in enumerate(stored):
        turn = {"index": i, **_copied(t, "role", "text")}
        if t.get("role") == "ai":
            acts = t.get("acts")
            turn["acts"] = [] if acts is None else acts
        out.append(turn)
    return out


# ───────── 앱에 내보내는 모양 ─────────


def public_card(c: dict[str, Any], refs: dict[str, Any]) -> dict[str, Any]:
    """카드 하나 — 계산 요약(digest)은 서버 안에만. draft.place는 늘 글자(못 들었으면 ''),
    edit.appointment_id는 DB 약속 id로 풂(모르는 별칭이면 None)"""
    edit = None if c["edit"] is None else copy.deepcopy(c["edit"])
    if edit is not None and edit.get("appointment_id") is not None:
        known = refs["appointments"].get(edit["appointment_id"]) or {}
        edit = {**edit, "appointment_id": known.get("appointment_id")}
    draft = None
    if c["draft"] is not None:
        place = c["draft"].get("place")
        draft = {**copy.deepcopy(c["draft"]), "place": "" if place is None else place}
    pre_task = c.get("pre_task")
    group = c.get("group")
    return {
        **_copied(c, "id", "kind", "status", "first_of_day", "highlight", "summary"),
        "draft": draft,
        "edit": edit,
        **_copied(c, "appointment_id", "error"),
        "at": c.get("at"),
        "turn": c.get("turn"),
        "pre_task": None if pre_task is None else {**pre_task},
        "group": None if group is None else copy.deepcopy(group),
    }


def public_fix(f: dict[str, Any], refs: dict[str, Any]) -> dict[str, Any]:
    participant_id = f.get("participant_id")
    if participant_id is None:
        participant_id = (refs["facts"].get(f.get("fact")) or {}).get("participant_id")
    return {
        **_copied(f, "id", "fact", "kind"),
        "participant_id": "" if participant_id is None else participant_id,
        **_copied(f, "action", "to"),
    }
