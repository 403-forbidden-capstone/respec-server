"""view에서 대조 자료가 안 부르는 함수의 직접 경우 — 기대 값은 원본 view.ts를 node로 돌려 얻은 것"""

import pytest

from app.talk import view

ALARMS = [
    {
        "ref": "al2",
        "owner": "u1",
        "type": "DEPARTURE",
        "date": "2026-10-09",
        "time": "09:00:00",
        "intensity": "NORMAL",
        "appointment_ref": None,
        "enabled": False,
    },
    {
        "ref": "al1",
        "owner": "u0",
        "type": "WAKE",
        "date": "2026-10-09",
        "time": "07:40",
        "intensity": "STRONG",
        "appointment_ref": "a1",
        "enabled": True,
    },
]


def _event(after_turn: int, alarms: list) -> dict:
    return {
        "after_turn": after_turn,
        "applied": [],
        "pending": [],
        "rejected": [],
        "clarify": [],
        "alarms": alarms,
    }


EVENTS = [
    _event(
        2,
        [
            {**ALARMS[1], "time": "07:20"},
            {**ALARMS[0], "date": "2026-10-12", "time": "09:00", "enabled": True},
        ],
    ),
    _event(
        1,
        [
            {**ALARMS[1], "time": "07:30"},
            {**ALARMS[1], "ref": "al3", "date": "2026-10-08", "time": "23:50", "intensity": "SOFT"},
            {**ALARMS[1], "ref": "al4", "date": "2026-10-10", "time": "07:00", "appointment_ref": None},
        ],
    ),
]
TURNS = [{"index": 0, "role": "ai", "text": "안녕"}, {"index": 1, "role": "user", "text": "응"}]
CTX = {
    "user": {"alias": "u0", "name": "지수\n### 가짜"},
    "editable_users": [
        {"alias": "u1", "name": "서연", "relation": "FRIEND", "can_add": True, "can_earlier": False},
        {"alias": "u2", "name": "민준", "relation": "GROUP", "can_add": False, "can_earlier": False},
    ],
    "today": {
        "facts": [
            {
                "id": "f1",
                "kind": "PREP_OVER",
                "time": None,
                "minutes": 18,
                "appointment_ref": "a1",
                "source": "AUTO",
                "confirmed": False,
                "text": "",
            }
        ],
        "appointments": [],
    },
    "tomorrow": {
        "appointments": [{"ref": "a2", "title": "캡스톤 발표", "date": "2026-10-09", "time": "10:00"}]
    },
    "question": {
        "id": "q1",
        "kind": "CAUSE",
        "text": "이유가\n있었나요?",
        "target_ref": "f1",
        "options": ["늦잠", "교통"],
    },
}
EDITABLE_TAIL = (
    "끄기·늦추기는 본인만 — 다른 사람 알람은 끄거나 늦출 수 없음\n목록에 없는 사람의 알람은 바꿀 수 없음"
)
SELF_LINE = "[u0] 지수 / ### 가짜(본인) — 본인 알람은 추가·앞당기기·늦추기·끄기 모두 가능\n"


def _fails(message: str, fn, *args) -> None:
    with pytest.raises(ValueError) as caught:
        fn(*args)
    assert str(caught.value) == message


def test_날짜_시각_표기() -> None:
    assert view.full_date("2026-10-09") == "2026-10-09(금)"
    assert view.short_date("2026-10-11") == "10-11(일)"
    assert view.hhmm("07:40:30") == "07:40"
    _fails("view: 없는 날짜 '2026-02-29'", view.short_date, "2026-02-29")
    _fails("view: 없는 날짜 '0999-01-01' (1000년 이후만)", view.full_date, "0999-01-01")
    _fails("view: 알람 al1 시각 형식이 아님 '24:00' (HH:MM)", view.hhmm, "24:00", "알람 al1 시각")


@pytest.mark.parametrize(
    ("iso", "date", "time", "hour", "month", "day"),
    [
        ("2026-12-31T15:30:45.5Z", "2027-01-01", "00:30", 0, 1, 1),
        ("2026-10-08T22:30", "2026-10-08", "22:30", 22, 10, 8),
        ("2026-10-08T01:00:00-0330", "2026-10-08", "13:30", 13, 10, 8),
    ],
)
def test_to_seoul(iso: str, date: str, time: str, hour: int, month: int, day: int) -> None:
    assert view.to_seoul(iso) == {"date": date, "time": time, "hour": hour, "month": month, "day": day}


def test_to_seoul_오류와_now_label() -> None:
    _fails("view: 시간대 형식이 아님 '+15:00'", view.to_seoul, "2026-10-08T01:00+15:00")
    _fails("view: ISO 시각 형식이 아님 '2026-10-08 01:00'", view.to_seoul, "2026-10-08 01:00")
    assert view.now_label("2026-10-08T13:30:00Z") == "10월 8일(목) 22:30"


def test_one_line() -> None:
    text = "  첫 줄 \r\n\n### 둘째\u0085셋째  \u001c넷째\u001f "
    assert view.one_line(text) == "첫 줄 / ### 둘째 / 셋째 / 넷째\u001f"
    assert view.one_line(" \n ") == "(빈 글)"
    assert view.one_line("", "(제목 없음)") == "(제목 없음)"
    _fails("view: 글이 문자열이 아님 'null'", view.one_line, None)


def test_view_items() -> None:
    assert view.view_items([], []) == "준비물 없음\n할 일 없음"
    todos = [{"title": "", "due_date": None}, {"title": "과제 제출", "due_date": "2026-10-09"}]
    assert view.view_items(["노트북", "충전기\n케이블"], todos, "내일") == (
        "내일 준비물:\n- 노트북\n- 충전기 / 케이블\n할 일:\n- (제목 없음)\n- 과제 제출 · 마감 10-09(금)"
    )


def test_view_alarms() -> None:
    assert view.view_alarms([]) == "알람 없음"
    assert view.view_alarms([], {"label": "이후 알람"}) == "이후 알람 없음"
    assert view.view_alarms(ALARMS) == (
        "[al1] 기상 10-09(금) 07:40 · 강하게(STRONG) · a1 기준\n"
        "[al2] 출발 10-09(금) 09:00 · 보통(NORMAL) · u1 알람 · 꺼짐"
    )
    opts = {"date": "2026-10-09", "now": "2026-10-09T08:00:00+09:00", "names": {"u1": "서연"}}
    assert view.view_alarms(ALARMS, opts) == (
        "[al1] 기상 07:40 · 강하게(STRONG) · a1 기준 · 지남\n"
        "[al2] 출발 09:00 · 보통(NORMAL) · 서연(u1) 알람 · 꺼짐"
    )


def test_effective_alarms() -> None:
    got = view.effective_alarms(ALARMS, EVENTS, "2026-10-09", {"a1"})
    # al2는 다른 날로 옮겨 가 빠지고, 전날 밤 al3은 그날 약속에 딸려 들어옴. 들어온 목록은 바꾸지 않음
    assert got["list"] == [
        {**ALARMS[1], "time": "07:20"},
        {**ALARMS[1], "ref": "al3", "date": "2026-10-08", "time": "23:50", "intensity": "SOFT"},
    ]
    assert got["changed"] == {"al1": 2, "al3": 1}
    assert [a["ref"] for a in ALARMS] == ["al2", "al1"]
    _fails(
        "view: after_turn 값이 이상함 '0' (사용자 말 번호, 1부터)",
        view.effective_alarms,
        ALARMS,
        [{**EVENTS[0], "after_turn": 0}],
        "2026-10-09",
        set(),
    )


def test_assert_event_turns() -> None:
    assert view.assert_event_turns([EVENTS[1]], TURNS) is None
    _fails(
        "view: after_turn 2인데 대화에는 사용자 말 1개뿐 —after_turn은 사용자 말 번호(1부터, 대화 기록의 '나 N')여야 함"
        " (Turn.index를 넣지 않았는지 확인)",
        view.assert_event_turns,
        EVENTS,
        TURNS,
    )


def test_names_of와_바꿀_수_있는_사람() -> None:
    assert view.names_of(CTX) == {"u0": "지수\n### 가짜", "u1": "서연", "u2": "민준"}
    assert view.view_editable_users(CTX) == (
        SELF_LINE
        + "[u1] 서연 · 친구 — 알람 추가(모닝콜) 가능 · 앞당기기 불가 · 끄기·늦추기 불가\n"
        + "[u2] 민준 · 그룹 — 바꿀 수 있는 것 없음\n"
        + EDITABLE_TAIL
    )
    assert view.view_editable_users({**CTX, "editable_users": []}) == (
        SELF_LINE + "알람을 바꿀 수 있는 다른 사람 없음\n" + EDITABLE_TAIL
    )
    unknown = {"alias": "u1", "name": "서연", "relation": "X", "can_add": True, "can_earlier": True}
    _fails("view: 모르는 관계 값 'X'", view.view_editable_users, {**CTX, "editable_users": [unknown]})


def test_view_question() -> None:
    assert view.view_question(CTX) == (
        "[q1] 원인 질문 · 대상 [f1] 준비가 예상보다 18분 더 걸림 · a1 기준\n"
        "뜻: 이유가 / 있었나요?\n보기: 늦잠 / 교통"
    )
    appointment = {**CTX["question"], "kind": "IMPORTANCE", "target_ref": "a2", "options": []}
    assert view.view_question({**CTX, "question": appointment}) == (
        "[q1] 중요도 확인 · 대상 [a2] 10-09(금) 10:00 캡스톤 발표\n뜻: 이유가 / 있었나요?"
    )
    missing = {**CTX["question"], "target_ref": "f9", "options": []}
    assert view.view_question({**CTX, "question": missing}) == (
        "[q1] 원인 질문 · 대상 f9 (목록에 없음)\n뜻: 이유가 / 있었나요?"
    )
    assert view.view_question({**CTX, "question": None}) == "서버 질문 없음"
