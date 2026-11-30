"""원본: 본 레포 supabase/functions/_shared/ai/final-core.ts — 대화 끝 정리의 순수부.

T2 전체 추출(extract.v2, 내부 모양)을 ① 공개 JSON(structured.v1 — conversation_sessions.extracted_data)과
② 저장할 것(todos · daily_records)으로 바꿈. DB · 모델 · 현재 시각을 안 부름. 저장 · 저장 결과 기록은 voice_commit.py.
객체는 JSON 모양 그대로 dict(칸 이름 그대로), 없는 칸(undefined)은 키를 뺌.

규칙:
  · 사용자 말 하나는 공개 JSON에 한 번만 '기록' — 행동 진술 behavior[](b1, b2 …)가 원본, sleep_wake · schedule_outcomes는 그 줄에서 만든 보기
  · 일정 · 알람 · 준비시간은 저장하지 않음(카드 [저장]으로만). 카드 결과로 saved · declined · needs_confirm만 적음
  · 할 일 · 준비물은 바로 저장(D32 A). 이 대화의 새 약속에 딸린 것은 그 카드를 저장했을 때만 그 약속에 연결
  · 생활 기록 표에는 사용자 진술용 칸(sleep_at · sleep_satisfaction · condition_note)의 빈 칸만, 확인된 진술만
  · 날짜 모름 · 말이 엇갈림 · 어느 일정인지 모름은 지우지 않고 status needs_confirm + issue로 남김
"""

import re
from typing import Any

from app.core.read import js_trim
from app.shared import js
from app.talk.guards import to_minutes
from app.talk.turn_core import item_key, local_to_iso, norm_title, prep_asked, title_match
from app.talk.view import add_days

STRUCTURED_VERSION = "structured.v1"
# 생활 기록 표에 쓸 수 있는 날짜 범위(돌아볼 날 기준) — 그 밖은 JSON에만
RECORD_PAST_DAYS = 7

_UNDEF: Any = object()  # JS undefined (칸이 없음 ≠ null)

APPT_CARDS = ["APPT_NEW", "APPT_OPEN"]
ALARM_CARDS = ["ALARM_EDIT", "ALARM_NEW"]
# 알람 평가 → DB alarm_feedback_type (알람 조정 담당이 쓸 때) — 맞는 값이 없으면 null
DB_FEEDBACK: dict[str, str | None] = {
    "helpful": "GOOD",
    "too_weak": "TOO_QUIET",
    "too_strong": "TOO_LOUD",
    "annoying_sound": "SOUND_DISLIKE",
    "missed": None,
    "wrong_time": None,
}


def _s(v: Any) -> str:
    """JS 템플릿 `${v}`"""
    if isinstance(v, str):
        return v
    if v is None:
        return "null"
    if v is _UNDEF:
        return "undefined"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int | float):
        return js.js_number_to_string(v)
    return str(v)


def _put(out: dict, key: str, value: Any) -> None:
    """JS 객체 칸 — undefined면 키를 뺌"""
    if value is not _UNDEF:
        out[key] = value


def _picked(src: dict, *keys: str) -> dict:
    return {k: src[k] for k in keys if k in src}


def _unique(values: list[Any]) -> list[Any]:
    """[...new Set(values)] — 처음 나온 순서"""
    out: list[Any] = []
    for v in values:
        if v not in out:
            out.append(v)
    return out


def _slice(text: str, units: int) -> str:
    """JS `slice(0, n)` — UTF-16 단위 (쌍의 반쪽은 그대로)"""
    raw = text.encode("utf-16-le", "surrogatepass")
    return raw[: units * 2].decode("utf-16-le", "surrogatepass")


def _status_of(card: dict | None, save: Any) -> str:
    if card is not None and card.get("status") == "SAVED":
        return "saved"
    if (card is not None and card.get("status") == "REJECTED") or save == "DECLINED":
        return "declined"
    return "needs_confirm"


def _appt_card_for(cards: list[dict], title: Any, date: Any) -> dict | None:
    for c in cards:
        if (
            c.get("kind") in APPT_CARDS
            and c.get("draft") is not None
            and title_match(c["draft"]["title"], title)
            and (date is None or c["draft"].get("date", _UNDEF) == date)
        ):
            return c
    return None


def _appt_id_of(refs: dict, ref: Any) -> str | None:
    if ref is None:
        return None
    entry = refs["appointments"].get(ref)
    return (entry.get("appointment_id") if entry is not None else None) or None


def _lower(tags: list[str]) -> list[str]:
    return [t.lower() for t in _unique(tags)]


def _clean(s: Any) -> str | None:
    if s is None or s is _UNDEF:
        return None
    trimmed = js_trim(s)
    return trimmed if trimmed else None


def _weakest(xs: list[str]) -> str:
    """여러 출처를 묶은 값의 출처 — 하나라도 짐작이면 inferred, 아니면 stated가 있으면 stated"""
    if "inferred" in xs:
        return "inferred"
    return "stated" if "stated" in xs or len(xs) == 0 else "confirmed"


def _sleep_record_date(date: str, time: str) -> str:
    """잠든 시각이 속한 기록 날짜 — 정오 뒤에 잤으면 다음 날 아침의 기록"""
    return add_days(date, 1) if to_minutes(time) >= 12 * 60 else date


def _diff(from_: str, to: str) -> int | float:
    value = js.js_max(0, to_minutes(to) - to_minutes(from_))
    return int(value) if isinstance(value, float) and value.is_integer() else value


def _link_of(b: dict, review: str, today: list[dict], refs: dict) -> dict | None:
    """행동 진술의 일정 — 돌아볼 날 일정 중 a# 또는 말한 이름이 하나에만 맞을 때만. 그 밖은 임의로 잇지 않음"""
    ref_said = b.get("appointment_ref", _UNDEF)
    title_said = b.get("appointment_title", _UNDEF)
    if ref_said is None and title_said is None:
        return (
            {"appointment_id": None, "title": None, "link": "unlinked"} if b.get("kind") == "LATE" else None
        )
    ref: Any = None
    if b.get("date", _UNDEF) == review:
        if ref_said is not None and any(a.get("ref", _UNDEF) == ref_said for a in today):
            ref = ref_said
        elif title_said is not None:
            hits = [a for a in today if title_match(a["title"], title_said)]
            if len(hits) == 1:
                ref = hits[0]["ref"]
    appointment_id = _appt_id_of(refs, ref)
    if ref is not None:
        found = next((a for a in today if a.get("ref", _UNDEF) == ref), None)
        title = found.get("title") if found is not None else None
        if title is None:
            title = title_said
    else:
        title = title_said
    return {
        "appointment_id": appointment_id,
        "title": _clean(title),
        "link": "linked" if appointment_id is not None else "unlinked",
    }


def _behavior_views(x: dict, ctx: dict, refs: dict) -> list[dict]:
    review = ctx["session"]["record_date"]
    views: list[dict] = []
    for i, b in enumerate(x["behavior"]):
        appointment = (
            _link_of(b, review, ctx["today"]["appointments"], refs)
            if b.get("kind") in ("LATE", "DEPART", "ARRIVE")
            else None
        )
        if b.get("date", _UNDEF) is None:
            issue = "no_date"
        elif _clean(b.get("uncertain", _UNDEF)) is not None:
            issue = "uncertain"
        elif b.get("kind") == "LATE" and appointment is not None and appointment["link"] == "unlinked":
            issue = "unlinked"
        else:
            issue = None
        date, time = b.get("date", _UNDEF), b.get("time", _UNDEF)
        view: dict[str, Any] = {"id": f"b{i + 1}", "kind": b["kind"].lower()}
        _put(view, "date", date)
        _put(view, "time", time)
        view["at"] = local_to_iso(date, time) if date is not None and time is not None else None
        _put(view, "minutes", b.get("minutes", _UNDEF))
        view["appointment"] = appointment
        view["reasons"] = _lower(b["reasons"])
        _put(view, "source", b.get("source", _UNDEF))
        view["status"] = "recorded" if issue is None else "needs_confirm"
        view["issue"] = issue
        view["note"] = _clean(b.get("uncertain", _UNDEF))
        views.append(view)
    # 같은 날 같은 대상의 같은 종류인데 값이 다름 = 엇갈린 진술 (고친 말은 모델이 마지막 값 하나만 냄) → 모두 확인 필요
    groups: dict[str, list[dict]] = {}
    for v in views:
        if v.get("date", _UNDEF) is None:
            continue
        appointment = v["appointment"]
        if appointment is None:
            target = ""
        else:
            target = appointment["appointment_id"]
            if target is None:
                title = appointment["title"]
                target = norm_title(v["id"] if title is None else title)
        key = f"{v['kind']}|{_s(v.get('date', _UNDEF))}|{target}"
        groups.setdefault(key, []).append(v)
    for g in groups.values():
        if len({f"{_s(v.get('time', _UNDEF))}|{_s(v.get('minutes', _UNDEF))}" for v in g}) > 1:
            for v in g:
                v["status"] = "needs_confirm"
                v["issue"] = "conflict"
    return views


def _sleep_wake(views: list[dict], x: dict, ctx: dict) -> list[dict]:
    review = ctx["session"]["record_date"]
    ok = [v for v in views if v["status"] == "recorded"]
    by_date: dict[str, list[dict]] = {}
    for v in ok:
        if v["kind"] not in ("sleep", "wake", "alarm_ring"):
            continue
        d = (
            _sleep_record_date(v["date"], v["time"])
            if v["kind"] == "sleep" and v.get("time") is not None
            else v["date"]
        )
        by_date.setdefault(d, []).append(v)
    planned = x["daily_record"].get("sleep_time", _UNDEF)
    satisfaction = x["daily_record"].get("sleep_satisfaction", _UNDEF)
    if (satisfaction is not None or planned is not None) and review not in by_date:
        by_date[review] = []
    wake_alarm = next(
        (
            a
            for a in ctx["today"]["alarms"]
            if a.get("type") == "WAKE" and a.get("enabled") and a.get("date") == review
        ),
        None,
    )
    out: list[dict] = []
    for date in sorted(by_date):
        vs = by_date[date]

        def pick(k: str, vs: list[dict] = vs) -> dict | None:
            return next((v for v in vs if v["kind"] == k), None)

        sleep = pick("sleep")
        wake = pick("wake")
        ring = pick("alarm_ring")
        delay: Any = None
        basis: str | None = None
        if wake is not None and wake.get("minutes") is not None:
            delay, basis = wake["minutes"], "stated_minutes"
        elif wake is not None and wake.get("time") and ring is not None and ring.get("time"):
            delay, basis = _diff(ring["time"], wake["time"]), "stated_alarm_time"
        elif wake is not None and wake.get("time") and date == review and wake_alarm is not None:
            delay, basis = _diff(wake_alarm["time"], wake["time"]), "scheduled_wake_alarm"
        if delay is not None:
            overslept: bool | None = delay > 0
        else:
            overslept = True if wake is not None and "overslept" in wake["reasons"] else None
        row: dict[str, Any] = {
            "date": date,
            "sleep_at": sleep["at"] if sleep is not None else None,
            "wake_at": wake["at"] if wake is not None else None,
            "alarm_rang_at": ring["at"] if ring is not None else None,
            "wake_delay_minutes": delay,
            "wake_delay_basis": basis,
            "overslept": overslept,
        }
        _put(row, "sleep_satisfaction", satisfaction if date == review else None)
        # 오늘 밤 예정 — 정오 전 시각(00:30)이면 달력으로 다음 날
        planned_at = None
        if date == review and planned is not None:
            day = add_days(review, 1) if to_minutes(planned) < 12 * 60 else review
            planned_at = local_to_iso(day, planned)
        row["planned_sleep_at"] = planned_at
        row["source"] = _weakest([v.get("source") for v in vs])
        row["behavior_refs"] = [v["id"] for v in vs]
        out.append(row)
    return out


def _outcomes(views: list[dict]) -> list[dict]:
    groups: dict[str, list[dict]] = {}
    for v in views:
        a = v["appointment"]
        if a is None:
            continue
        # 일정을 모르는 지각은 서로 묶지 않음(한 줄씩), 아는 일정 · 이름은 날짜별로 묶음
        key = a["appointment_id"]
        if key is None:
            key = f"t:{norm_title(a['title'])}" if a["title"] is not None else f"b:{v['id']}"
        groups.setdefault(f"{_s(v.get('date', _UNDEF))}|{key}", []).append(v)
    out: list[dict] = []
    for vs in groups.values():
        usable = [v for v in vs if v["issue"] is None or v["issue"] == "unlinked"]
        late = next((v for v in usable if v["kind"] == "late"), None)
        a = vs[0]["appointment"]
        row: dict[str, Any] = {}
        _put(row, "date", vs[0].get("date", _UNDEF))
        row["appointment_id"] = a["appointment_id"]
        row["appointment_title"] = a["title"]
        row["link"] = a["link"]
        late_minutes = late.get("minutes", _UNDEF) if late is not None else _UNDEF
        row["is_late"] = None if late is None else not (_is_number(late_minutes) and float(late_minutes) == 0)
        row["late_minutes"] = None if late_minutes is _UNDEF else late_minutes
        row["causes"] = _unique([r for v in usable for r in v["reasons"]])
        row["departed_at"] = next((v["at"] for v in usable if v["kind"] == "depart"), None)
        row["arrived_at"] = next((v["at"] for v in usable if v["kind"] == "arrive"), None)
        row["source"] = _weakest([v.get("source") for v in vs])
        row["status"] = "recorded" if all(v["status"] == "recorded" for v in vs) else "needs_confirm"
        row["behavior_refs"] = [v["id"] for v in vs]
        out.append(row)
    return out


def _is_number(v: Any) -> bool:
    return not isinstance(v, bool) and isinstance(v, int | float)


def apply_final(x: dict, ctx: dict, refs: dict, cards: list[dict]) -> dict:
    review = ctx["session"]["record_date"]
    safe = not x.get("safety_flag")

    appointments: list[dict] = []
    for a in x["appointments"]:
        ref = a.get("ref", _UNDEF)
        card = None
        if ref is not None:
            card = next(
                (
                    c
                    for c in cards
                    if c.get("kind") in APPT_CARDS
                    and (c["edit"].get("appointment_id", _UNDEF) if c.get("edit") is not None else _UNDEF)
                    == ref
                ),
                None,
            )
        if card is None:
            card = _appt_card_for(cards, a.get("title"), a.get("date"))
        status = _status_of(card, a.get("save"))
        row = _picked(a, "title", "date", "time", "place", "importance", "transport", "repeat")
        row["status"] = status
        card_id = card.get("id") if card is not None else None
        row["card_id"] = card_id
        appointment_id = None
        if status == "saved" and card is not None:
            appointment_id = card.get("appointment_id")
        if appointment_id is None:
            appointment_id = _appt_id_of(refs, None if ref is _UNDEF else ref)
        row["appointment_id"] = appointment_id
        _put(row, "unclear", a.get("unclear", _UNDEF))
        row["source"] = "confirmed" if a.get("save") == "CONFIRMED" else "stated"
        appointments.append(row)

    alarm_changes: list[dict] = []
    for c in x["alarm_changes"]:
        target = c.get("appointment_ref", _UNDEF)
        found = next(
            (
                k
                for k in cards
                if k.get("kind") in ALARM_CARDS and (k.get("edit") or {}).get("appointment_id") == target
            ),
            None,
        )
        alarm_changes.append({**c, "status": _status_of(found, c.get("save"))})

    def has_delta(c: dict) -> bool:
        delta = (c.get("edit") or {}).get("prepare_delta")
        return _is_number(delta) and delta != 0

    prep_card = next((c for c in cards if has_delta(c)), None)
    prep = x["prep_adjustment"]
    prep_adjustment = (
        None
        if prep is None or prep.get("direction") == "OK"
        else {**prep, "status": _status_of(prep_card, prep.get("save"))}
    )

    # 할 일 · 준비물 — 같은 대화 안 겹침(같은 키 + 같은 약속)은 하나만 저장 대상
    todos: list[dict] = []
    todo_targets: list[int | None] = []
    todo_views: list[dict] = []
    seen: dict[str, int] = {}
    for t in x["todos"]:
        title = _slice(js_trim(t["title"]), 100)
        if title == "":
            continue
        appointment_id: Any = _appt_id_of(refs, t.get("appointment_ref"))
        said_title = t.get("appointment_title", _UNDEF)
        if appointment_id is None and said_title is not None:
            card = _appt_card_for(cards, said_title, None)
            if card is not None and card.get("status") == "SAVED":
                # 거절 · 미확인 일정이면 준비물만 남김 (D32 A)
                appointment_id = card.get("appointment_id")
        key = f"{item_key(title)}|{'' if appointment_id is None else appointment_id}"
        view: dict[str, Any] = {"title": title}
        _put(view, "type", t.get("type", _UNDEF))
        _put(view, "due_date", t.get("due_date", _UNDEF))
        view["appointment_id"] = appointment_id
        view["appointment_title"] = _clean(said_title)
        view["source"] = "stated"
        view["stored"] = None
        todo_views.append(view)
        if key in seen:
            todo_targets.append(None)
            continue
        seen[key] = len(todos)
        todo_targets.append(len(todos))
        plan: dict[str, Any] = {"title": title}
        _put(plan, "todo_type", t.get("type", _UNDEF))
        _put(plan, "due_date", t.get("due_date", _UNDEF))
        plan["appointment_id"] = appointment_id
        todos.append(plan)

    behavior = _behavior_views(x, ctx, refs)
    sleep_wake = _sleep_wake(behavior, x, ctx)
    schedule_outcomes = _outcomes(behavior)
    note = _clean(x["daily_record"].get("condition_note")) if safe else None

    # 생활 기록 표 — 확인된 진술만, 날짜 범위 안만 (밖은 저장 결과에 skipped_out_of_range)
    records: dict[str, dict] = {}

    def put(d: str, k: str, v: Any) -> None:
        records[d] = {**records.get(d, {}), k: v}

    for s in sleep_wake:
        sleep_source = next(
            (b.get("source") for b in behavior if b["id"] in s["behavior_refs"] and b["kind"] == "sleep"),
            None,
        )
        if s["sleep_at"] is not None and sleep_source != "inferred":
            put(s["date"], "sleep_at", s["sleep_at"])
    satisfaction = x["daily_record"].get("sleep_satisfaction", _UNDEF)
    if satisfaction is not None and satisfaction is not _UNDEF:
        put(review, "sleep_satisfaction", satisfaction)
    if note is not None:
        put(review, "condition_note", _slice(note, 200))

    m = x["mood_condition"]
    mood: dict[str, Any] = {"mood": _unique(m["mood"])}
    _put(mood, "valence", m.get("valence", _UNDEF))
    mood["valence_source"] = "inferred"
    _put(mood, "fatigue", m.get("fatigue", _UNDEF))
    _put(mood, "stress", m.get("stress", _UNDEF))
    mood["causes"] = [c for c in (js_trim(c) for c in m["causes"]) if c] if safe else []
    mood["condition_note"] = note
    _put(mood, "source", m.get("source", _UNDEF))

    alarm_feedback: list[dict] = []
    for f in x["alarm_feedback"]:
        row = _picked(f, "effect", "alarm_type", "date")
        row["note"] = _clean(f.get("note", _UNDEF))
        _put(row, "db_feedback_type", DB_FEEDBACK.get(f.get("effect"), _UNDEF))
        _put(row, "source", f.get("source", _UNDEF))
        alarm_feedback.append(row)

    day_review = x["day_review"]
    goals_routine = x["goals_routine"]
    draft: dict[str, Any] = {
        "schema_version": STRUCTURED_VERSION,
        "day_review": {
            "events": [
                {**e, "text": js_trim(e["text"])}
                for e in day_review["events"]
                if _clean(e.get("text", _UNDEF)) is not None
            ]
            if safe
            else [],
            "memorable": _clean(day_review.get("memorable", _UNDEF)) if safe else None,
        },
        "mood_condition": mood,
        "habit_signals": [
            {**h, "note": js_trim(h["note"])}
            for h in x["habit_signals"]
            if _clean(h.get("note", _UNDEF)) is not None
        ],
        "goals_routine": {
            "goals": [g for g in goals_routine["goals"] if _clean(g.get("goal_text", _UNDEF)) is not None],
            "wanted_routine": _clean(goals_routine.get("wanted_routine", _UNDEF)),
            "suggestion_response": None,
        },
        "behavior": behavior,
        "sleep_wake": sleep_wake,
        "schedule_outcomes": schedule_outcomes,
        "alarm_feedback": alarm_feedback,
        "appointments": appointments,
        "todos": todo_views,
        "alarm_changes": alarm_changes,
        "prep_adjustment": prep_adjustment,
        "other": _picked(x, "importance_updates", "fact_feedback", "reason_tags", "safety_flag"),
        "pending": [],
    }
    draft["pending"] = _pending_of(draft)
    return {
        "draft": draft,
        "todos": todos,
        "todoTargets": todo_targets,
        "records": [{"record_date": d, "values": values} for d, values in records.items()],
    }


ISSUE_KO = {
    "no_date": "날짜를 모름",
    "uncertain": "말이 애매함",
    "conflict": "엇갈린 진술",
    "unlinked": "어느 일정인지 모름",
}


def _pending_of(d: dict) -> list[dict]:
    """확인이 필요한 것 — 저장하지 않았지만 JSON에는 남은 것"""
    out: list[dict] = []
    for i, a in enumerate(d["appointments"]):
        if a["status"] != "needs_confirm":
            continue
        unclear = a.get("unclear")
        tail = f" ({unclear})" if unclear else ""
        out.append(
            {
                "section": "appointments",
                "ref": f"appointments[{i}]",
                "reason": "unclear" if unclear else "unconfirmed",
                "text": f"일정 확인 필요: {_s(a.get('title', _UNDEF))}{tail}",
            }
        )
    for i, c in enumerate(d["alarm_changes"]):
        if c["status"] == "needs_confirm":
            out.append(
                {
                    "section": "alarm_changes",
                    "ref": f"alarm_changes[{i}]",
                    "reason": "unconfirmed",
                    "text": f"알람 변경 확인 필요: {_s(c.get('type', _UNDEF))}",
                }
            )
    prep = d["prep_adjustment"]
    if prep is not None and prep["status"] == "needs_confirm":
        out.append(
            {
                "section": "prep_adjustment",
                "ref": "prep_adjustment",
                "reason": "unconfirmed",
                "text": "준비시간 변경 확인 필요",
            }
        )
    for b in d["behavior"]:
        if b["issue"] is not None:
            tail = f" ({b['note']})" if b["note"] else ""
            out.append(
                {
                    "section": "behavior",
                    "ref": b["id"],
                    "reason": b["issue"],
                    "text": f"{b['kind']} 기록 확인 필요: {ISSUE_KO[b['issue']]}{tail}",
                }
            )
    return out


# JS 정규식의 \s · \d
_S = f"[{js.JS_WS}]"

# shortcut: 숫자 점수 표현만 봄("4점" · "8/10" · "피로도 4") — "다섯 점"처럼 글자로 쓴 숫자는 못 알아봄(점수가 지워지는 쪽이라 안전), 필요해지면 말 숫자도
#   키워드 바로 뒤 숫자만("피로도 4") — "피곤해. 앞으로 12시"의 시각 숫자를 점수로 보지 않게
SCORE_SAID = re.compile(
    rf"[0-9]+{_S}*(점|/{_S}*(5|10)(?a:\b))|(피로도?|스트레스){_S}*(는|가|도|지수)?{_S}*[0-9]"
)


def drop_unstated_scores(x: dict, user_texts: list[str]) -> dict:
    """모델 출력 중 사용자 직접 진술로 단정하면 안 되는 것을 걸러 냄 (프롬프트 규칙만으로는 안 지켜짐 — 11/8 실제 호출):
    · 피로 · 스트레스 점수: 사용자 말에 점수 표현이 없으면 null
    · 감정 원인: 이유를 잇는 말이 없으면 비움 · phone_in_bed: 잠자리 말이 없으면 출처 inferred (기분 mood는 그대로)
    · 목표의 습관: 그 습관을 직접 말한 신호(stated · confirmed)가 없으면 other"""

    def said(pattern: re.Pattern[str]) -> bool:
        return any(pattern.search(t) for t in user_texts)

    m = x["mood_condition"]
    # '자기 전 휴대폰'은 잠자리를 말했을 때만 사용자 진술 — "새벽 1시까지 휴대폰을 봤어"의 분류는 짐작(11/8)
    habits = [
        {**h, "source": "inferred"}
        if h.get("habit") == "phone_in_bed" and h.get("source") != "inferred" and not said(BED_SAID)
        else h
        for h in x["habit_signals"]
    ]

    def goal(g: dict) -> dict:
        if g.get("habit") == "other" or any(
            h.get("habit", _UNDEF) == g.get("habit", _UNDEF) and h.get("source") != "inferred" for h in habits
        ):
            return g
        return {**g, "habit": "other"}

    mood = dict(m)
    if not said(SCORE_SAID):
        mood["fatigue"] = None
        mood["stress"] = None
    # 감정 원인은 사용자가 이유로 이어 말했을 때만 — "발표는 잘 끝났는데 너무 피곤해"를 원인 '발표'로 확정한 일(11/8)
    if not said(CAUSE_SAID):
        mood["causes"] = []
    return {
        **x,
        "habit_signals": habits,
        # 목표의 습관은 사용자가 그 습관을 말한 신호가 있을 때만 — 목표 문장은 그대로
        "goals_routine": {**x["goals_routine"], "goals": [goal(g) for g in x["goals_routine"]["goals"]]},
        "mood_condition": mood,
    }


def drop_unasked_prep(x: dict, turns: list[dict]) -> dict:
    """사용자가 청하지 않은 준비시간 변경은 버림 — 대화 중 카드와 같은 기준(turn_core prep_asked). 지난 일은 behavior, 바람은 goals에 이미 남음"""
    if x.get("prep_adjustment", _UNDEF) is None or prep_asked(turns):
        return x
    return {**x, "prep_adjustment": None}


# shortcut: 이어 주는 말 · 잠자리 말을 글자로만 봄 — 말투가 다르면 원인을 비우는 쪽(안전), 자주 놓치면 목록을 늘림
#   '-아서 · -어서'(마쳐서 · 늦어서)는 말끝의 '서'로 보되 장소의 '에서'(도서관에서)는 뺌
CAUSE_SAID = re.compile(rf"(때문|라서|느라|니까|으니|탓|[가-힣](?<!에)서(?=[{js.JS_WS},.!?~]|\Z))")
BED_SAID = re.compile(rf"(자기{_S}*전|잠들기|누워|침대|이불|잠자리)")


def finish_structured(plan: dict, session: dict, storage: list[dict], todo_results: list[Any]) -> dict:
    """세션 정보 · 저장 결과를 붙여 공개 JSON 완성"""
    todos: list[dict] = []
    for i, t in enumerate(plan["draft"]["todos"]):
        target = plan["todoTargets"][i] if i < len(plan["todoTargets"]) else _UNDEF
        if target is None:
            stored: Any = "duplicate"
        elif target is not _UNDEF and 0 <= target < len(todo_results):
            stored = todo_results[target]
        else:
            stored = None
        todos.append({**t, "stored": stored})
    return {**plan["draft"], "session": session, "todos": todos, "storage": storage}


def is_duplicate_todo(t: dict, existing: list[dict], session_id: str) -> bool:
    """이미 있는 할 일과 겹치는지 — 같은 키 + 같은 약속이고, 약속이 없으면 같은 날짜이거나 이 대화가 만든 것 (재시도 · 카드 준비물 · 지난 대화와 겹침 막기)"""
    key = item_key(t["title"])

    def same(e: dict) -> bool:
        if item_key(e["title"]) != key:
            return False
        # 같은 대화가 이미 넣은 같은 이름은 약속 · 날짜가 달라도 겹침 — 대화 중(voice-turn)에 바로 넣은 준비물을 끝 정리(T2)가 약속에 붙여 또 넣지 않게
        if e.get("source_session_id", _UNDEF) == session_id:
            return True
        appointment_id = t.get("appointment_id", _UNDEF)
        return e.get("appointment_id") == appointment_id and (
            appointment_id is not None or e.get("due_date", _UNDEF) == t.get("due_date", _UNDEF)
        )

    return any(same(e) for e in existing)


def record_date_in_range(date: str, review: str) -> bool:
    """날짜가 생활 기록 표에 쓸 범위 안인지"""
    return date >= add_days(review, -RECORD_PAST_DAYS) and date <= add_days(review, 1)
