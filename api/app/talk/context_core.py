"""문맥 모으기의 순수부 — 원본: 본 레포 `supabase/functions/_shared/ai/context-core.ts`

DB 행(원본 타입과 같은 칸 이름의 dict)을 context.v1로 바꿈. DB 읽기는 context.py가 함. 지금 시각을 안 씀(서울 +09:00 고정 계산).
  · 사실(facts_of): 기상 · 출발 · 도착 · 앞 출발. 원탭 · 직접 · 대화로 받은 값은 confirmed, 지각은 is_late가 True일 때만
  · 앞 출발(earlier_departures_of): 앱 listEarlierDepartures와 같은 규칙
  · 내일 알람(alarms_of): 내일 참여 행의 알람 + 일정 없는 기상. 루틴 알람 뺌
DB 행에 없는 칸(원본의 undefined)은 결과에도 넣지 않음.
"""

import math
import re
from functools import cmp_to_key
from typing import Any

from app.core.read import js_trim
from app.shared import js

from .ko import seoul_local
from .types import WEEKDAYS
from .view import add_days, weekday_of

_MISSING: Any = object()  # JS undefined (칸이 없음 ≠ null)


def _copy(out: dict[str, Any], key: str, source: dict[str, Any], source_key: str) -> None:
    """원본 칸이 있을 때만 옮김"""
    if source_key in source:
        out[key] = source[source_key]


# ───────── 시각 (DB timestamptz → 서울) ─────────

_DB_TIME = re.compile(
    r"\A([0-9]{4}-[0-9]{2}-[0-9]{2})[T ]([0-9]{2}:[0-9]{2}:[0-9]{2})(?:\.([0-9]+))?"
    r"(?:([Zz])|([+-])([0-9]{2})(?::?([0-9]{2}))?)?\Z"
)


def _norm_db_time(value: str) -> str:
    """DB가 준 시각 글자를 ISO로 — 소수 3자리 · 짧은 시차 표기(`+00`)를 맞춤"""
    m = _DB_TIME.search(js_trim(value))
    if not m:
        return value
    frac = f".{m[3][:3].ljust(3, '0')}" if m[3] else ""
    if m[4]:
        zone = "Z"
    elif m[5]:
        zone = f"{m[5]}{m[6]}:{'00' if m[7] is None else m[7]}"
    else:
        zone = ""
    return f"{m[1]}T{m[2]}{frac}{zone}"


def db_ms(value: str) -> int | float:
    """DB 시각 글자 → 밀리초 (읽을 수 없으면 NaN)"""
    text = _norm_db_time(value)
    try:
        return js.ms(js.parse_iso(text))
    except (ValueError, OverflowError):
        return math.nan


def seoul_parts(value: str) -> dict[str, Any]:
    """DB 시각 글자 → 서울 {date, time: "HH:MM", minutes}"""
    r = seoul_local(_norm_db_time(value))
    h, m = divmod(r["minutes"], 60)
    return {"date": r["date"], "time": f"{h:02d}:{m:02d}", "minutes": r["minutes"]}


# ───────── 날짜표 ─────────


def dates_of(review: str) -> dict[str, Any]:
    """상대 날짜 해석표 — 대화 기준일(돌아볼 날) 기준. this_week = review가 든 주의 월~일"""
    wd = weekday_of(review)
    monday = add_days(review, -WEEKDAYS.index(wd))

    def week(start: str) -> dict[str, str]:
        return {w: add_days(start, i) for i, w in enumerate(WEEKDAYS)}

    return {
        "today": review,
        "tomorrow": add_days(review, 1),
        "day_after": add_days(review, 2),
        "weekday_today": wd,
        "this_week": week(monday),
        "next_week": week(add_days(monday, 7)),
    }


# ───────── 앞 출발 ─────────


def stored_source(time: str | None, source: str | None) -> str | None:
    """지금 들어 있는 값의 출처 — 시각이 없으면 None, 출처 칸이 비면 옛 앱 원탭 값이라 BUTTON"""
    if time is None:
        return None
    return "BUTTON" if source is None else source


def is_response(source: str) -> bool:
    """사용자가 직접 알려 준 것 — 위치만 자동"""
    return source != "LOCATION"


def earlier_departures_of(
    rows: list[dict[str, Any]], range_: dict[str, str] | None = None
) -> list[dict[str, Any]]:
    """앞 출발 거르기: 그날(range_ [from, to)) 위치 출발 기록 중 그 참여의 DEPARTURE 알람 줄만, 지금 출발이 응답이면 뺌,
    지금 departed_at 이상이면 뺌(그게 지금 출발) · departed_at이 비었으면 남은 줄 모두 · 시각순 → [{participantId, at}]"""
    start = db_ms(range_["from"]) if range_ else -math.inf
    end = db_ms(range_["to"]) if range_ else math.inf
    found: list[tuple[float, dict[str, Any]]] = []
    for row in rows:
        alarm = row.get("alarms")
        if not alarm or alarm.get("alarm_type") != "DEPARTURE" or not alarm.get("participant_id"):
            continue
        ms = db_ms(row["event_at"])
        if not (ms >= start and ms < end):
            continue
        current = alarm.get("appointment_participants") or {}
        departed_at = current.get("departed_at")
        source = stored_source(departed_at, current.get("departed_source"))
        if source is not None and is_response(source):
            continue
        if departed_at and ms >= db_ms(departed_at):
            continue  # 지금 출발 (또는 그 뒤)
        found.append((ms, {"participantId": alarm["participant_id"], "at": row["event_at"]}))
    found.sort(key=lambda x: x[0])
    return [departure for _, departure in found]


# ───────── 사실 ─────────


def fact_source_of(source: str | None, *_: Any) -> str:
    """출처 → 사실 출처: 폰 사용 · 위치 = 자동, 버튼 = 원탭, 직접 · 대화(VOICE) = 직접.
    남는 인자는 무시 — 원본은 `.map(factSourceOf)`로도 불림"""
    if source in ("USAGE", "LOCATION"):
        return "AUTO"
    if source == "BUTTON":
        return "ONE_TAP"
    return "MANUAL"


_FACT_RANK = {"WAKE": 0, "DEPART": 1, "ARRIVE": 2, "LATE": 3}


def _by_time_then_rank(a: dict[str, Any], b: dict[str, Any]) -> float:
    d = a["sortKey"] - b["sortKey"]
    return a["rank"] - b["rank"] if d == 0 or d != d else d  # JS `a - b || c - d`


def facts_of(input_: dict[str, Any]) -> dict[str, Any]:
    """오늘 사실 — 시각순(같으면 기상 · 출발 · 도착 · 지각 순). input_ = {review, participants, wake, earlier,
    apptRefOf(참여 행 id → a# | None)} → {facts, refs}"""
    drafts: list[dict[str, Any]] = []

    def push(d: dict[str, Any]) -> None:
        drafts.append(
            {
                **d,
                "rank": _FACT_RANK.get(d["kind"], 9),
                "sortKey": math.inf if d["at"] is None else db_ms(d["at"]),
            }
        )

    wake = input_.get("wake")
    if wake is not None:
        p = seoul_parts(wake["confirmed_at"])
        source = wake.get("input_source")
        push(
            {
                "kind": "WAKE",
                "at": wake["confirmed_at"],
                "minutes": None,
                "appt": None,
                "source": fact_source_of("MANUAL" if source is None else source),
                "text": f"기상 확인 {p['time']}",
                "ref": {"kind": "WAKE", "record_date": input_["review"]},
            }
        )
    for j in input_["participants"]:
        participant_id = j.get("participant_id")
        appt_ref = input_["apptRefOf"](participant_id)
        if j.get("departed_at"):
            src = fact_source_of(stored_source(j["departed_at"], j.get("departed_source")))
            push(
                {
                    "kind": "DEPART",
                    "at": j["departed_at"],
                    "minutes": None,
                    "appt": appt_ref,
                    "source": src,
                    "text": f"출발 {seoul_parts(j['departed_at'])['time']}",
                    "ref": {"kind": "DEPART", "participant_id": participant_id},
                }
            )
        if j.get("arrived_at"):
            src = fact_source_of(stored_source(j["arrived_at"], j.get("arrived_source")))
            push(
                {
                    "kind": "ARRIVE",
                    "at": j["arrived_at"],
                    "minutes": None,
                    "appt": appt_ref,
                    "source": src,
                    "text": f"도착 {seoul_parts(j['arrived_at'])['time']}",
                    "ref": {"kind": "ARRIVE", "participant_id": participant_id},
                }
            )
            # 지각은 DB 판정 그대로 — is_late NULL = 지각 아님
            if j.get("is_late") is True:
                minutes = j.get("late_minutes", _MISSING)
                title = j["appointment"].get("title")
                if minutes is None:
                    text = f"{title} 지각"
                else:
                    said = "undefined" if minutes is _MISSING else js.js_number_to_string(minutes)
                    text = f"{title} {said}분 지각"
                late = {
                    "kind": "LATE",
                    "at": j["arrived_at"],
                    "appt": appt_ref,
                    "source": src,
                    "text": text,
                    "ref": {"kind": "LATE", "participant_id": participant_id},
                }
                if minutes is not _MISSING:
                    late["minutes"] = minutes
                push(late)
    by_participant = {j.get("participant_id") for j in input_["participants"]}
    for e in input_["earlier"]:
        if e["participantId"] not in by_participant:
            continue  # 돌아볼 날 내 약속이 아님
        push(
            {
                "kind": "DEPART",
                "at": e["at"],
                "minutes": None,
                "appt": input_["apptRefOf"](e["participantId"]),
                "source": "AUTO",
                "text": "잠깐 나갔다 들어옴",
                "ref": {"kind": "DEPART", "participant_id": e["participantId"], "earlier_at": e["at"]},
                "earlier": True,
            }
        )
    drafts.sort(key=cmp_to_key(_by_time_then_rank))
    refs: dict[str, Any] = {}
    facts: list[dict[str, Any]] = []
    for i, d in enumerate(drafts):
        fact_id = f"f{i + 1}"
        refs[fact_id] = d["ref"]
        fact: dict[str, Any] = {
            "id": fact_id,
            "kind": d["kind"],
            "time": None if d["at"] is None else seoul_parts(d["at"])["time"],
        }
        _copy(fact, "minutes", d, "minutes")
        fact["appointment_ref"] = d["appt"]
        fact["source"] = d["source"]
        fact["confirmed"] = d["source"] != "AUTO"
        fact["text"] = d["text"]
        if d.get("earlier"):
            fact["earlier"] = True
        facts.append(fact)
    return {"facts": facts, "refs": refs}


# ───────── 일정 · 알람 · 준비물 ─────────

_WEEKLY = re.compile(r"FREQ=WEEKLY", re.IGNORECASE)


def repeat_of(rule: str | None) -> str:
    """반복 규칙 — WEEKLY만 '매주', 그 밖 NONE"""
    return "WEEKLY" if isinstance(rule, str) and _WEEKLY.search(rule) else "NONE"


def appointment_of(j: dict[str, Any], ref: str) -> dict[str, Any]:
    """약속 한 줄 → Appointment (중요도 확인 칸이 DB에 없어 늘 True)"""
    appointment = j["appointment"]
    p = seoul_parts(appointment["appointment_at"])
    out: dict[str, Any] = {"ref": ref}
    _copy(out, "title", appointment, "title")
    out["date"] = p["date"]
    out["time"] = p["time"]
    if "dest_name" in appointment:
        out["place"] = None if appointment["dest_name"] == "" else appointment["dest_name"]
    _copy(out, "importance", appointment, "importance")
    out["importance_confirmed"] = True
    _copy(out, "transport", j, "transport_type")
    _copy(out, "travel_minutes", j, "est_travel_minutes")
    out["repeat"] = repeat_of(appointment.get("recurrence_rule"))
    if appointment.get("group_id"):
        group_name = (appointment.get("groups") or {}).get("group_name")
        out["group"] = "" if group_name is None else group_name
    return out


def alarms_of(input_: dict[str, Any]) -> dict[str, Any]:
    """내일 알람 — 내일 참여 행의 알람 + 일정 없는 기상(지금 뒤 ~ until(기본 morning) 24시). 루틴 알람 뺌.
    input_ = {tomorrow: [{participant_id, ref}], alarms, morning, now, until?} → {alarms, refs(al# → alarm_id)}"""
    ref_of = {t.get("participant_id"): t.get("ref") for t in input_["tomorrow"]}
    now_ms = db_ms(input_["now"])
    until = input_.get("until")
    end_ms = db_ms(f"{add_days(input_['morning'] if until is None else until, 1)}T00:00:00+09:00")
    mine: list[dict[str, Any]] = []
    for row in input_["alarms"]:
        if row.get("alarm_type") == "ROUTINE" or row.get("routine_id", _MISSING) is not None:
            continue
        ms = db_ms(row["scheduled_at"])
        participant_id = row.get("participant_id", _MISSING)
        if participant_id is not None:
            ref = ref_of.get(participant_id)
            if ref is not None:
                mine.append({"row": row, "appt": ref, "ms": ms})
        elif row.get("alarm_type") == "WAKE" and ms > now_ms and ms <= end_ms:
            mine.append({"row": row, "appt": None, "ms": ms})  # 일정 없는 기상

    def by(a: dict[str, Any], b: dict[str, Any]) -> float:
        d = a["ms"] - b["ms"]
        if d == 0 or d != d:
            return -1 if a["row"]["alarm_id"] < b["row"]["alarm_id"] else 1
        return d

    mine.sort(key=cmp_to_key(by))
    refs: dict[str, Any] = {}
    alarms: list[dict[str, Any]] = []
    for i, item in enumerate(mine):
        row = item["row"]
        ref = f"al{i + 1}"
        refs[ref] = {"alarm_id": row.get("alarm_id")}
        p = seoul_parts(row["scheduled_at"])
        alarm: dict[str, Any] = {"ref": ref, "owner": "u0"}
        _copy(alarm, "type", row, "alarm_type")
        alarm["date"] = p["date"]
        alarm["time"] = p["time"]
        _copy(alarm, "intensity", row, "intensity")
        alarm["appointment_ref"] = item["appt"]
        _copy(alarm, "enabled", row, "is_enabled")
        if row.get("time_source") is not None:
            alarm["time_source"] = row["time_source"]
        alarms.append(alarm)
    return {"alarms": alarms, "refs": refs}


def items_of(
    todos: list[dict[str, Any]], tomorrow_appointment_ids: list[str], morning: str
) -> dict[str, Any]:
    """준비물 · 할 일 요약 — 안 끝낸 것 중 내일 약속에 딸렸거나 마감이 내일인 것. ITEM = 준비물, TASK = 할 일"""
    ids = set(tomorrow_appointment_ids)
    open_todos = [
        t
        for t in todos
        if not t.get("is_done")
        and (
            (t.get("appointment_id") is not None and t["appointment_id"] in ids)
            or t.get("due_date") == morning
        )
    ]
    tasks: list[dict[str, Any]] = []
    for t in open_todos:
        if t.get("todo_type") == "TASK":
            task: dict[str, Any] = {}
            _copy(task, "title", t, "title")
            _copy(task, "due_date", t, "due_date")
            tasks.append(task)
    return {
        "items": [t.get("title") for t in open_todos if t.get("todo_type") == "ITEM"],
        "todos": tasks,
    }


def user_name_of(nickname: str | None) -> str:
    """profiles.nickname이 비거나 'AI'면 "나" (대화 글에서 사용자 말과 AI 말이 섞이지 않게)"""
    n = js_trim("" if nickname is None else nickname)
    return "나" if n in ("", "AI") else n


def opening_of(confirm_fact_ids: list[str], question: dict[str, Any] | None) -> str:
    """여는 방식 — 확인할 기록이 없고 서버 질문만 있으면 질문 먼저"""
    return "QUESTION_FIRST" if len(confirm_fact_ids) == 0 and question is not None else "SUMMARY_FIRST"


# ───────── 전체 ─────────


def groups_of(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """가입한(JOINED) 그룹 행 → 그룹 후보 [{id, name}] — 이름을 못 읽은 그룹은 뺌"""
    out: list[dict[str, Any]] = []
    for g in rows:
        name = (g.get("groups") or {}).get("group_name")
        if js_trim("" if name is None else name) != "":
            group: dict[str, Any] = {}
            _copy(group, "id", g, "group_id")
            group["name"] = js_trim(name)
            out.append(group)
    return out


# 내일 뒤 며칠까지 고칠 대상(약속 · 알람)으로 읽을지 — 대화 화제가 아니라 찾기용
LATER_DAYS = 7


def build_context(input_: dict[str, Any]) -> dict[str, Any]:
    """DB 행 → {context(context.v1, events는 빈 목록), refs}. 별칭 a# = 돌아볼 날 약속 먼저(시각순), 그다음 내일 · 이후 약속.
    input_ = {type?, now, days: {review, morning}, nickname, participants, alarms, wake, earlierRows, earlierRange?,
    todos, question?, confirmFactIds?, groups?}"""
    review, morning = input_["days"]["review"], input_["days"]["morning"]

    def day_of_join(j: dict[str, Any]) -> str:
        return seoul_parts(j["appointment"]["appointment_at"])["date"]

    def compare_time(a: dict[str, Any], b: dict[str, Any]) -> float:
        d = db_ms(a["appointment"]["appointment_at"]) - db_ms(b["appointment"]["appointment_at"])
        if d == 0 or d != d:
            return -1 if a["participant_id"] < b["participant_id"] else 1
        return d

    by_time = cmp_to_key(compare_time)
    participants = input_["participants"]
    review_joins = sorted((j for j in participants if day_of_join(j) == review), key=by_time)
    morning_joins = sorted((j for j in participants if day_of_join(j) == morning), key=by_time)
    until = add_days(morning, LATER_DAYS)
    later_joins = sorted((j for j in participants if morning < day_of_join(j) <= until), key=by_time)
    ref_map: dict[str, str] = {}
    refs: dict[str, Any] = {"appointments": {}, "alarms": {}, "facts": {}}
    for i, j in enumerate([*review_joins, *morning_joins, *later_joins]):
        ref = f"a{i + 1}"
        ref_map[j.get("participant_id")] = ref
        target: dict[str, Any] = {}
        _copy(target, "appointment_id", j, "appointment_id")
        _copy(target, "participant_id", j, "participant_id")
        refs["appointments"][ref] = target

    def appt_ref_of(participant_id: str) -> str | None:
        return ref_map.get(participant_id)

    def to_appt(j: dict[str, Any]) -> dict[str, Any]:
        return appointment_of(j, ref_map.get(j.get("participant_id")))

    earlier = earlier_departures_of(input_["earlierRows"], input_.get("earlierRange"))
    found = facts_of(
        {
            "review": review,
            "participants": review_joins,
            "wake": input_.get("wake"),
            "earlier": earlier,
            "apptRefOf": appt_ref_of,
        }
    )
    facts = found["facts"]
    refs["facts"] = found["refs"]

    al = alarms_of(
        {
            "tomorrow": [
                {"participant_id": j.get("participant_id"), "ref": ref_map.get(j.get("participant_id"))}
                for j in [*morning_joins, *later_joins]
            ],
            "alarms": input_["alarms"],
            "morning": morning,
            "now": input_["now"],
            "until": until,
        }
    )
    refs["alarms"] = al["refs"]
    # 이후 약속에 딸린 알람 · 내일 뒤 날짜의 일정 없는 기상은 later로 (내일 블록 · 준비시간 계산에는 안 섞음)
    later_refs = {ref_map.get(j.get("participant_id")) for j in later_joins}

    def is_later(a: dict[str, Any]) -> bool:
        if a["appointment_ref"] is not None:
            return a["appointment_ref"] in later_refs
        return a["date"] > morning

    stuff = items_of(input_["todos"], [j.get("appointment_id") for j in morning_joins], morning)
    question = input_.get("question")
    # 이름을 못 읽은 그룹은 말과 맞춰 볼 수 없어 뺌
    group_rows = input_.get("groups")
    groups = groups_of([] if group_rows is None else group_rows)

    session_type = input_.get("type")
    confirm_ids = input_.get("confirmFactIds")
    session = {
        "type": "BEFORE_SLEEP" if session_type is None else session_type,
        "now": input_["now"],
        "timezone": "Asia/Seoul",
        "record_date": review,
        "opening": opening_of([] if confirm_ids is None else confirm_ids, question),
    }
    context: dict[str, Any] = {
        "context_version": "context.v1",
        "session": session,
        "dates": dates_of(review),
        "user": {"alias": "u0", "name": user_name_of(input_.get("nickname"))},
        "today": {
            "facts": facts,
            "appointments": [to_appt(j) for j in review_joins],
            "alarms": [],
            "items": [],
            "todos": [],
        },
        "tomorrow": {
            "appointments": [to_appt(j) for j in morning_joins],
            "alarms": [a for a in al["alarms"] if not is_later(a)],
            "items": stuff["items"],
            "todos": stuff["todos"],
        },
    }
    if len(later_joins) > 0 or any(is_later(a) for a in al["alarms"]):
        context["later"] = {
            "appointments": [to_appt(j) for j in later_joins],
            "alarms": [a for a in al["alarms"] if is_later(a)],
        }
    context["question"] = question
    context["editable_users"] = []  # 친구 알람은 v0 범위 밖
    context["events"] = []
    if len(groups) > 0:
        context["groups"] = groups
    return {"context": context, "refs": refs}
