"""turn-core.test.ts · guards.test.ts에서 옮긴 경우 — 대조 자료가 안 부르는 내보낸 함수와, 대조로는 안 보이는 성질
(입력 state를 바꾸지 않음 · JSON 왕복). 나머지는 test_parity.py가 Edge 시험의 입력 · 결과로 대조"""

import copy
import json

from app.talk.guards import (
    asks_save,
    asks_save_without_card,
    auto_check_t1,
    guard_allowed,
    relay_with_deferred,
    risk_this_turn,
    risk_unknown,
    said_alarm_times,
)
from app.talk.turn_core import (
    apply_card_action,
    apply_fast,
    apply_task_results,
    basis_text,
    group_question,
    group_say,
    init_turn_state,
    name_words,
    pending_text,
    place_ask_line,
    shift_said,
    wake_question,
)
from app.talk.view import add_days, weekday_of

NOW = "2026-10-08T22:30:00+09:00"  # 목요일 밤, 내일 = 10/9(금)
WEEKDAYS = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]


def iso(date: str, time: str) -> str:
    return f"{date}T{time}:00+09:00"


def dates_for(record_date: str) -> dict:
    monday = add_days(record_date, -WEEKDAYS.index(weekday_of(record_date)))

    def week(start: str) -> dict:
        return {k: add_days(start, i) for i, k in enumerate(WEEKDAYS)}

    return {
        "today": record_date,
        "tomorrow": add_days(record_date, 1),
        "day_after": add_days(record_date, 2),
        "weekday_today": weekday_of(record_date),
        "this_week": week(monday),
        "next_week": week(add_days(monday, 7)),
    }


def appt(**over) -> dict:
    return {
        "ref": "a1",
        "title": "알고리즘 수업",
        "date": "2026-10-09",
        "time": "10:00",
        "place": "공학관",
        "importance": "NORMAL",
        "importance_confirmed": True,
        "transport": "TRANSIT",
        "travel_minutes": None,
        "repeat": "WEEKLY",
        **over,
    }


def al(ref: str, kind: str, time: str, intensity: str = "NORMAL", **over) -> dict:
    return {
        "ref": ref,
        "owner": "u0",
        "type": kind,
        "date": "2026-10-09",
        "time": time,
        "intensity": intensity,
        "appointment_ref": "a1",
        "enabled": True,
        **over,
    }


def ctx(tomorrow: list | None = None, alarms: list | None = None, groups: list | None = None) -> dict:
    appts = [appt()] if tomorrow is None else tomorrow
    if alarms is None:
        alarms = (
            []
            if not appts
            else [
                al("al1", "WAKE", "08:00"),
                al("al2", "PREPARE", "08:10"),
                al("al3", "DEPARTURE", "09:00"),
                al("al4", "ARRIVE", "10:00", "SOFT"),
            ]
        )
    out = {
        "context_version": "context.v1",
        "session": {
            "type": "BEFORE_SLEEP",
            "now": NOW,
            "timezone": "Asia/Seoul",
            "record_date": "2026-10-08",
            "opening": "SUMMARY_FIRST",
        },
        "dates": dates_for("2026-10-08"),
        "user": {"alias": "u0", "name": "지수"},
        "today": {"facts": [], "appointments": [], "alarms": [], "items": [], "todos": []},
        "tomorrow": {"appointments": appts, "alarms": alarms, "items": [], "todos": []},
        "question": None,
        "editable_users": [],
        "events": [],
    }
    if groups is not None:
        out["groups"] = groups
    return out


def fast(**over) -> dict:
    return {
        "appointments": [],
        "alarm_changes": [],
        "fact_feedback": [],
        "prep_adjustment": None,
        "safety_flag": False,
        **over,
    }


def study(**over) -> dict:
    return {
        "ref": None,
        "title": "스터디",
        "date": "2026-10-09",
        "time": "14:00",
        "place": "학교 도서관",
        "importance": None,
        "transport": None,
        "repeat": None,
        "save": "UNCONFIRMED",
        "unclear": None,
        **over,
    }


def alarm(**over) -> dict:
    return {
        "target": "u0",
        "appointment_ref": None,
        "type": "WAKE",
        "date": "2026-10-09",
        "time": None,
        "intensity": None,
        "enabled": None,
        "save": "CONFIRMED",
        **over,
    }


def ready(card_id: str, wake: str, prepare: str, depart: str, level: int | None = 2) -> dict:
    return {
        "id": card_id,
        "status": "READY",
        "estimate": {
            "alarms": [
                {"kind": "WAKE", "at": iso("2026-10-09", wake), "enabled": True},
                {"kind": "PREPARE", "at": iso("2026-10-09", prepare), "enabled": True},
                {"kind": "DEPARTURE", "at": iso("2026-10-09", depart), "enabled": True},
            ],
            "level": level,
            "with_wake": True,
        },
    }


def card(state: dict, card_id: str) -> dict:
    return next(c for c in state["cards"] if c["id"] == card_id)


def snapshot(value) -> str:
    return json.dumps(value, ensure_ascii=False)


# ───────── 불변 · 결정성 ─────────


def test_세_처리_함수는_입력_state를_바꾸지_않음():
    c = ctx(tomorrow=[])
    s0 = init_turn_state(c)
    before = snapshot(s0)
    f = fast(
        appointments=[study(save="CONFIRMED")],
        prep_adjustment={"direction": "MORE", "minutes": None},
    )
    f_before = snapshot(f)
    r = apply_fast(s0, f, c, 1)
    assert snapshot(s0) == before and snapshot(f) == f_before
    s1 = snapshot(r["state"])
    results = {"cards": [ready("c1", "07:40", "07:50", "13:00")], "fixes": []}
    t = apply_task_results(r["state"], results, c, 1)
    assert snapshot(r["state"]) == s1
    s2 = snapshot(t["state"])
    apply_card_action(t["state"], {"id": "c1", "action": "SAVED", "appointment_id": "u", "alarms": []}, c, 2)
    assert snapshot(t["state"]) == s2


def test_상태는_JSON으로_저장했다_읽어도_같은_결과():
    c = ctx(tomorrow=[])
    r = apply_fast(init_turn_state(c), fast(appointments=[study()]), c, 1)
    revived = json.loads(snapshot(r["state"]))
    results = {"cards": [ready("c1", "07:40", "07:50", "13:00")], "fixes": []}
    assert apply_task_results(revived, copy.deepcopy(results), c, 1) == apply_task_results(
        r["state"], results, c, 1
    )


# ───────── 알람 근거 · 확인 줄 ─────────


def test_맞는_근거는_확인_필요_줄에_붙음():
    c = ctx(tomorrow=[])
    cap = study(title="캡스톤 발표", time="10:00", place="강남역")
    s = apply_fast(init_turn_state(c), fast(appointments=[cap]), c, 1)["state"]
    result = ready("c1", "07:40", "07:50", "08:55")
    basis = {"travel_minutes": 50, "prepare_minutes": 70, "buffer_minutes": 20}
    result["estimate"]["basis"] = basis
    t = apply_task_results(s, {"cards": [result], "fixes": []}, c, 1)
    expected = "10/9(금) 10:00 캡스톤 발표 · 강남역 · 중요도 매우 중요 · 알람 기상 07:40 강하게 · 근거 기상 07:40 = 약속 10:00 − 이동 50분 − 준비 70분 − 여유 20분 · 카드의 [저장]으로 저장"
    assert t["event"]["pending"][0]["summary"] == expected
    assert pending_text(card(t["state"], "c1"), t["state"]) == expected
    wake = {"date": "2026-10-09", "time": "07:40"}
    at = {"date": "2026-10-09", "time": "10:00"}
    assert basis_text(basis, wake, at) in expected


# ───────── 기상 확인 · 장소 · 그룹 줄 ─────────


def test_할_일이_있으면_기상을_묻고_시각_답이면_기상만_옮김():
    lecture = study(title="수업", time="13:00", place="학교")
    pre = [{"title": "과제"}]
    r1 = apply_fast(init_turn_state(ctx()), fast(appointments=[lecture], pre_tasks=pre), ctx(), 1)
    assert card(r1["state"], "c1")["pre_task"] == {"title": "과제", "wake": "ASK", "time": None}
    results = {"cards": [ready("c1", "11:20", "11:40", "12:10", 1)], "fixes": []}
    t1 = apply_task_results(r1["state"], results, ctx(), 1)
    question = "'수업' 기상 알람이 11:20으로 계산됨 — 나가기 전 할 일(과제)이 있다고 했으니 이 시각에 일어날지, 몇 시에 일어날지"
    assert t1["event"]["pending"] == [] and t1["event"]["clarify"] == [question]
    assert wake_question(card(t1["state"], "c1")) == question
    r2 = apply_fast(
        t1["state"],
        fast(appointments=[lecture], pre_tasks=pre, wake_reply={"choice": "TIME", "time": "09:30"}),
        ctx(),
        2,
    )
    c = card(r2["state"], "c1")
    assert c["pre_task"] == {"title": "과제", "wake": "SET", "time": "09:30"}
    assert c["status"] == "NEEDS_ESTIMATE" and c["edit"]["times"] == {"WAKE": iso("2026-10-09", "09:30")}
    assert r2["tasks"] is True
    # KEEP이면 앞서 정한 시각을 거두고 계산된 기상으로
    r3 = apply_fast(
        r2["state"],
        fast(appointments=[lecture], pre_tasks=pre, wake_reply={"choice": "KEEP", "time": ""}),
        ctx(),
        3,
    )
    assert card(r3["state"], "c1")["edit"] is None
    assert card(r3["state"], "c1")["pre_task"]["wake"] == "KEEP"


def test_장소_줄과_그룹_줄():
    assert place_ask_line("캡스톤 발표") == "'캡스톤 발표' 장소 (카드의 [장소 고르기])"
    c = ctx(tomorrow=[], groups=[{"id": "g1", "name": "캡스톤"}])
    r = apply_fast(
        init_turn_state(c),
        fast(appointments=[study(title="캡스톤 회의")]),
        c,
        1,
        "내일 2시 캡스톤 회의 잡아줘",
    )
    made = card(r["state"], "c1")
    line = "그룹 선택: 가입한 '캡스톤' 그룹이 있음 — '캡스톤 회의'을 캡스톤 그룹 일정으로 등록할지, 개인 일정으로 등록할지 (카드의 그룹 · 개인 일정 칩으로 골라도 됨)"
    assert group_question(made) == line
    assert r["event"]["clarify"] == [line]
    assert r["event"]["say"][line] == group_say(made)
    assert group_say(made) == "'캡스톤 회의'를 캡스톤 그룹 일정으로 등록할까요, 개인 일정으로 등록할까요?"
    chosen = apply_card_action(r["state"], {"id": "c1", "action": "GROUP", "group_id": None}, c, 1)
    assert card(chosen["state"], "c1")["group"]["choice"] == "PERSONAL"
    assert group_question(card(chosen["state"], "c1")) is None
    bad = apply_card_action(r["state"], {"id": "c1", "action": "GROUP", "group_id": "g9"}, c, 1)
    assert bad == {"ok": False, "reason": "card_action.group_id가 고를 수 있는 그룹이 아님"}


# ───────── 알람 상대 변경 · 새 알람 카드 ─────────


def test_상대_변경_말_가르기와_이름_낱말():
    assert shift_said("10분 당겨") and shift_said("한 시간 뒤로")
    assert not shift_said("10분 걸려") and not shift_said("일찍 잘게")
    assert name_words("캡스톤 회의 (그룹) 알고리즘") == ["캡스톤", "알고리즘"]


def test_준비_알람_10분_당기기는_알람_카드_하나만():
    c = ctx()
    wrong = study(ref="a1", title="알고리즘 수업", time="09:50", place=None)
    shift = alarm(type="PREPARE", appointment_ref="a1", date=None, save="UNCONFIRMED", shift=-10)
    f = fast(
        appointments=[wrong], alarm_changes=[shift], prep_adjustment={"direction": "LESS", "minutes": 10}
    )
    r = apply_fast(init_turn_state(c), f, c, 1, "알고리즘 수업 준비 알람 10분 당겨줘")
    assert [(x["kind"], x["summary"]) for x in r["cards"]] == [
        ("ALARM_EDIT", "10/9(금) '알고리즘 수업' 준비 알람 08:10 → 08:00")
    ]
    assert r["cards"][0]["edit"] == {"appointment_id": "a1", "times": {"PREPARE": iso("2026-10-09", "08:00")}}
    assert r["state"]["appointments"][0]["time"] == "10:00"


def test_같은_새_알람을_확인하면_같은_카드를_이어_씀():
    c = ctx(tomorrow=[])
    first = apply_fast(
        init_turn_state(c),
        fast(alarm_changes=[alarm(time="08:30", save="UNCONFIRMED")]),
        c,
        1,
    )
    again = apply_fast(first["state"], fast(alarm_changes=[alarm(time="08:30")]), c, 2)
    assert again["state"]["pendingSeq"] == 1
    assert [(x["id"], x["kind"], x["highlight"]) for x in again["state"]["cards"]] == [
        ("c1", "ALARM_NEW", True)
    ]


def test_저장한_새_일정의_알람은_state와_처리_결과가_같은_객체():
    c = ctx(tomorrow=[])
    r = apply_fast(init_turn_state(c), fast(appointments=[study()]), c, 1)
    t = apply_task_results(r["state"], {"cards": [ready("c1", "07:40", "07:50", "13:00")], "fixes": []}, c, 1)
    saved = apply_card_action(
        t["state"],
        {
            "id": "c1",
            "action": "SAVED",
            "alarms": [{"kind": "WAKE", "at": iso("2026-10-09", "07:40"), "enabled": True, "level": 2}],
        },
        c,
        2,
    )
    # 원본(JS)과 같은 공유 — 같은 요청 안에서 알람을 고치면 처리 결과도 같이 보임
    assert saved["event"]["alarms"][0] is saved["state"]["alarms"][-1]


# ───────── 가드 ─────────


def event(after_turn: int, **over) -> dict:
    return {
        "after_turn": after_turn,
        "applied": [],
        "pending": [],
        "rejected": [],
        "clarify": [],
        "alarms": [],
        **over,
    }


def test_저장해_달라는_말은_카드가_있을_때만():
    assert asks_save("카드의 [저장]을 눌러 주세요.") and asks_save("저장할까요?")
    assert not asks_save("저장했어요.")
    with_card = event(1, pending=[{"id": "c1", "kind": "APPOINTMENT", "summary": "x"}])
    assert not asks_save_without_card("저장할까요?", [with_card])
    assert asks_save_without_card("저장할까요?", [event(1)])


def test_말한_알람_시각과_미룬_알람_전달():
    said = said_alarm_times("준비 알람은 오전 6시 50분이에요, 약속은 10:00.")
    # '10:00'은 때 표시가 없어 오전 · 오후 두 후보
    assert said == [
        {"minutes": 410, "types": ["PREPARE"]},
        {"minutes": 600, "types": None},
        {"minutes": 1320, "types": None},
    ]
    c = ctx()
    deferred = event(2, alarms=[al("al1", "WAKE", "07:10")])
    latest = event(3)
    turns = [
        {"index": 0, "role": "ai", "text": "힘들 땐 109에 언제든 전화할 수 있어요.", "acts": []},
        {"index": 1, "role": "user", "text": "네"},
    ]
    assert relay_with_deferred("푹 쉬세요.", c, [deferred, latest], turns, 0) == []
    assert relay_with_deferred("푹 쉬세요.", c, [deferred, latest], turns, 1) == ["기상 07:10"]
    safety = {"conveyed": True, "latestUser": False, "riskThisTurn": False, "deferredTurns": 1}
    check = auto_check_t1("푹 쉬세요.", [], c, [deferred, latest], turns, {"safety": safety})
    assert check["alarm_relay_missing"] == ["기상 07:10"]


def test_위험_판단_칸():
    assert risk_this_turn(None) is False and risk_unknown(None) is False
    assert risk_this_turn({"conveyed": True, "latestUser": True}) is True
    assert risk_this_turn({"conveyed": True, "latestUser": True, "riskThisTurn": False}) is False
    assert risk_unknown({"conveyed": False, "latestUser": False, "riskUnknown": True}) is True


def test_허용_숫자에_지금_시각과_카드_요약():
    view = {
        "ctx": ctx(),
        "eventsVisible": [],
        "turnsBefore": [],
        "safety": {"conveyed": False, "latestUser": False},
        "cardSummaries": ["10/9(금) 11:11 · 이동 41분"],
    }
    allowed = guard_allowed(view)
    assert 22 * 60 + 30 in allowed["clocks"] and 11 * 60 + 11 in allowed["clocks"]
    assert 41 in allowed["durations"]
