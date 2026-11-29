"""11/15 뒤 본 레포에서 바뀐 알람 동작의 경우 (`sync` 그룹) — 말소리 설정 · 늦잠 지각 기록 · 순수 준비시간 ·
장소 미정 저장 · 따로 울리는 기상 · 공동 일정을 만든 사람이 아닌 그룹원이 고침 · 루틴 제안 · 조용한 푸시

  순수 준비시간의 기록 보정(HISTORY)은 시험 계정 A만 켜짐 — Edge는 patch_edge_expo.py가 쓰는 functions/.env,
  서버는 harness.reset의 server_settings 줄 + serve_server.py의 PURE_PREP_HISTORY_ENABLED"""

from __future__ import annotations

import fx
from cases_plan import MANUAL40, SEJONG, existing_single, new_appt
from cases_push import edit_group_setup, token
from cases_roll_edit import series_rows
from fx import A, B, C, at, from_now
from harness import Case

G = fx.uid(50)
KONKUK = {"name": "건대", "lat": 37.5404, "lng": 127.0693}


# ---------- 시작 상태 도우미 ----------
def tone(value: str, user: str = A) -> str:
    return f"update public.profiles set preferred_voice_tone = '{value}' where user_id = '{user}';\n"


def late(count: int, *, user: str = A, days_ago: int = 3, base: int = 800) -> str:
    """지난 약속 count개 — 모두 지각 도착 기록 (days_ago일 전부터 하루씩 더 과거)"""
    out = ""
    for i in range(count):
        n = base + i
        when = at(-(days_ago + i), 10)
        out += fx.appointment(n, user, when, title=f"지각 {i}")
        out += fx.participant(
            n, n, user, departed=fx.minus(when, 30), arrived=fx.minus(when, -10), actual=40, late=True
        )
    return out


def pure(minutes: int, *, user: str = A, consent: bool = False, edited_days_ago: int = 60) -> str:
    """온보딩 · 설정의 순수 준비시간. 값을 고친 시각(기록을 세기 시작하는 때)은 트리거가 지금으로 찍으므로 과거로 돌려 놓음"""
    out = f"update public.profiles set default_outing_prep_minutes = {minutes} where user_id = '{user}';\n"
    if consent:
        out += f"update public.profiles set ml_age_years = 24, ml_profile_consented_at = now() where user_id = '{user}';\n"
    out += (
        "alter table public.profiles disable trigger track_outing_prep_preference_epoch;\n"
        f"update public.profiles set default_outing_prep_updated_at = now() - interval '{edited_days_ago} days' where user_id = '{user}';\n"
        "alter table public.profiles enable trigger track_outing_prep_preference_epoch;\n"
    )
    return out


def prep_records(
    minutes: tuple[int, ...],
    *,
    user: str = A,
    start_source: str = "PREPARE_ALARM",
    depart_source: str = "LOCATION",
    base: int = 850,
    days_ago: int = 2,
) -> str:
    """지난 약속마다 준비 시작 → 출발 기록 하나 (분 = 순수 준비시간)"""
    out = ""
    for i, value in enumerate(minutes):
        n = base + i
        when = at(-(days_ago + i), 10)
        departed = fx.minus(when, 50)
        out += fx.appointment(n, user, when, title=f"준비 기록 {i}")
        out += fx.participant(n, n, user)
        out += (
            f"update public.appointment_participants set prepare_started_at = '{fx.minus(departed, value)}', "
            f"prepare_started_source = '{start_source}', departed_at = '{departed}', departed_source = '{depart_source}' "
            f"where participant_id = '{fx.uid(n)}';\n"
        )
    return out


def stored_pure(participant: int, minutes: int, source: str, *, manual: bool = False) -> str:
    extra = f", prepare_minutes = {minutes + 20}, prepare_value_source = 'MANUAL'" if manual else ""
    return (
        f"update public.appointment_participants set outing_prep_minutes = {minutes}, outing_prep_source = '{source}'{extra} "
        f"where participant_id = '{fx.uid(participant)}';\n"
    )


def detached(
    when_wake: str, *, participant: int = 1, appt: int = 1, user: str = A, appt_when: str | None = None
) -> str:
    """오후 일정(자동으로는 기상 없음)에 기상을 직접 골라 따로 울리는 상태 — 준비 · 출발 · 도착은 자동, 기상만 직접"""
    appt_when = appt_when or at(3, 15)
    return (
        fx.appointment(appt, user, appt_when)
        + fx.participant(participant, appt, user, prepare=15)
        + fx.alarm(100 + appt * 10, participant, user, "WAKE", when_wake, time_source="MANUAL")
        + fx.full_set(
            100 + appt * 10,
            appt,
            participant,
            user,
            appt_when,
            prepare=15,
            before_prepare=0,
            kinds=("PREPARE", "DEPARTURE", "ARRIVE"),
        )
        + f"update public.appointment_participants set wake_detached = true where participant_id = '{fx.uid(participant)}';\n"
    )


def upd(patch: dict, appt: int = 1, scope: str = "this", **extra: object) -> dict:
    return {"action": "UPDATE", "appointment_id": fx.uid(appt), "scope": scope, "patch": patch, **extra}


def new_body(when: str, participant: dict | None = None, **extra: object) -> dict:
    return {"appointment": new_appt(when, title="계약 약속"), "participant": participant or MANUAL40, **extra}


# ---------- 말소리 설정 (profiles.preferred_voice_tone) ----------
def voice_cases() -> list[Case]:
    t3 = at(3, 10)
    sug = {"appointment": new_appt(t3), "participant": MANUAL40}

    def c(name: str, fn: str, body: object, setup: str) -> Case:
        return Case(f"sync/말소리 · {name}", fn, "A", body, setup=setup)

    return [
        c("미리보기 DIRECT", "alarm-suggest", sug, tone("DIRECT")),
        c(
            "미리보기 CALM · 매우 중요 + 지각 2회",
            "alarm-suggest",
            {"appointment": new_appt(t3, importance="HIGH"), "participant": MANUAL40},
            tone("CALM") + late(2),
        ),
        c(
            "미리보기 · 일정에서 직접 고른 말소리가 이김",
            "alarm-suggest",
            {**sug, "levels": {"voice": 2}},
            tone("CALM"),
        ),
        c("저장 DIRECT", "alarm-commit", new_body(t3), tone("DIRECT")),
        c(
            "저장 NEUTRAL · 매우 중요",
            "alarm-commit",
            {"appointment": new_appt(t3, title="중요", importance="HIGH"), "participant": MANUAL40},
            tone("NEUTRAL"),
        ),
        c(
            "기존 약속 · 저장된 직접 강도가 설정보다 먼저",
            "alarm-commit",
            {"appointment_id": fx.uid(1), "participant": MANUAL40},
            tone("DIRECT")
            + existing_single(
                t3,
                intensity_source="MANUAL",
                intensity="SOFT",
                voice="CALM",
                sound="theme_calm",
                vibration="NONE",
            ),
        ),
        c(
            "일정 없는 알람 CALM",
            "alarm-commit",
            {"type": "STANDALONE", "alarm": {"scheduled_at": at(2, 7)}},
            tone("CALM"),
        ),
        c(
            "일정 없는 알람 · 직접 고른 말소리",
            "alarm-commit",
            {"type": "STANDALONE", "alarm": {"scheduled_at": at(2, 7), "levels": {"voice": 2}}},
            tone("CALM"),
        ),
        c(
            "수정(시각 늦춤, 확인함) DIRECT",
            "appointment-edit",
            upd({"appointment_at": at(3, 11)}, confirmed=True),
            tone("DIRECT") + existing_single(t3),
        ),
        c("반복 새 회차 CALM", "alarm-roll", {}, tone("CALM") + series_rows(A, 1, at(1, 9), "FREQ=DAILY")),
    ]


# ---------- 늦잠 지각 기록 ----------
def late_cases() -> list[Case]:
    t3 = at(3, 10)
    sug = {"appointment": new_appt(t3), "participant": MANUAL40}

    def c(name: str, fn: str, body: object, setup: str) -> Case:
        return Case(f"sync/지각 기록 · {name}", fn, "A", body, setup=setup)

    return [
        c("1회(안 올림)", "alarm-suggest", sug, late(1)),
        c("2회(한 단계 올림)", "alarm-suggest", sug, late(2)),
        c("2회지만 4주 밖", "alarm-suggest", sug, late(2, days_ago=35)),
        c("저장 3회", "alarm-commit", new_body(t3), late(3)),
        c("저장 2회 + 말소리 설정", "alarm-commit", new_body(t3), late(2) + tone("NEUTRAL")),
        c(
            "일정 없는 알람(지각 안 씀)",
            "alarm-commit",
            {"type": "STANDALONE", "alarm": {"scheduled_at": at(2, 7)}},
            late(3),
        ),
        c(
            "수정(시각 늦춤, 확인함) 2회",
            "appointment-edit",
            upd({"appointment_at": at(3, 11)}, confirmed=True),
            late(2) + existing_single(t3),
        ),
        c("반복 새 회차 2회", "alarm-roll", {}, late(2) + series_rows(A, 1, at(1, 9), "FREQ=DAILY")),
    ]


# ---------- 순수 준비시간 ----------
def pure_cases() -> list[Case]:
    t3 = at(3, 10)
    sug = {"appointment": new_appt(t3), "participant": MANUAL40}
    history = pure(30, consent=True) + prep_records((45, 50, 40))

    def c(name: str, fn: str, body: object, setup: str, user: str = "A") -> Case:
        return Case(f"sync/순수 준비 · {name}", fn, user, body, setup=setup)

    def auto(minutes: int) -> dict:
        return {**MANUAL40, "prepare_minutes": minutes, "prepare_value_source": "AUTO"}

    return [
        c("설정값 미리보기", "alarm-suggest", sug, pure(35)),
        c("설정값 저장", "alarm-commit", new_body(t3), pure(35)),
        c(
            "설정값 저장 · 준비 전 활동 직접",
            "alarm-commit",
            new_body(t3, {**MANUAL40, "before_prepare_minutes": 5}),
            pure(35),
        ),
        c(
            "설정값 + 직접 준비 시간",
            "alarm-commit",
            new_body(t3, {**MANUAL40, "prepare_minutes": 25, "prepare_value_source": "MANUAL"}),
            pure(35),
        ),
        c("자동 미리보기 값이 그대로(55분)", "alarm-commit", new_body(t3, auto(55)), pure(35)),
        c("자동 미리보기 값이 달라짐(422)", "alarm-commit", new_body(t3, auto(1)), pure(35)),
        c(
            "저녁 일정(기상 없음)",
            "alarm-commit",
            {"appointment": new_appt(at(3, 20), title="저녁"), "participant": MANUAL40},
            pure(35),
        ),
        c(
            "공동 약속은 설정값만",
            "alarm-commit",
            {"appointment": new_appt(t3, title="모임", group_id=G), "participant": MANUAL40},
            history + fx.group(50, A, [(51, A, "JOINED"), (52, B, "JOINED")]),
        ),
        c(
            "직접 고른 기상이 있으면 안 씀",
            "alarm-commit",
            new_body(t3, manual_times={"WAKE": at(3, 7)}),
            pure(35),
        ),
        c(
            "기존 약속 · 저장된 직접 준비 시간 유지",
            "alarm-commit",
            {"appointment_id": fx.uid(1), "participant": MANUAL40},
            pure(35) + existing_single(t3) + stored_pure(1, 25, "MANUAL", manual=True),
        ),
        c(
            "수정(시각 늦춤, 확인 먼저)",
            "appointment-edit",
            upd({"appointment_at": at(3, 11)}),
            pure(35) + existing_single(t3),
        ),
        c(
            "수정(시각 늦춤, 확인함)",
            "appointment-edit",
            upd({"appointment_at": at(3, 11)}, confirmed=True),
            pure(35) + existing_single(t3),
        ),
        c(
            "수정 · 저장된 직접 준비 시간 유지",
            "appointment-edit",
            upd({"appointment_at": at(3, 11)}, confirmed=True),
            pure(35) + existing_single(t3) + stored_pure(1, 25, "MANUAL", manual=True),
        ),
        c(
            "복원(이번만 지운 회차)",
            "appointment-edit",
            {"action": "RESTORE", "appointment_id": fx.uid(2)},
            pure(35) + series_rows(A, 1, at(2, 9), "FREQ=DAILY", count=4, canceled=(1,)),
        ),
        c("반복 새 회차", "alarm-roll", {}, pure(35) + series_rows(A, 1, at(1, 9), "FREQ=DAILY")),
        c("기록 3건 보정 미리보기", "alarm-suggest", sug, history),
        c("기록 3건 보정 저장", "alarm-commit", new_body(t3), history),
        c(
            "기록 2건뿐(설정값)",
            "alarm-commit",
            new_body(t3),
            pure(30, consent=True) + prep_records((45, 50)),
        ),
        c("동의 없음(설정값)", "alarm-commit", new_body(t3), pure(30) + prep_records((45, 50, 40))),
        c(
            "설정을 고치기 전 기록은 안 셈",
            "alarm-commit",
            new_body(t3),
            pure(30, consent=True, edited_days_ago=0) + prep_records((45, 50, 40)),
        ),
        c(
            "위치 확인이 아닌 출발은 안 셈",
            "alarm-commit",
            new_body(t3),
            pure(30, consent=True) + prep_records((45, 50, 40), depart_source="BUTTON"),
        ),
        c(
            "허용 목록 밖 계정(설정값)",
            "alarm-commit",
            new_body(t3),
            pure(30, user=B, consent=True) + prep_records((45, 50, 40), user=B),
            user="B",
        ),
        c("기록 보정 반복 새 회차", "alarm-roll", {}, history + series_rows(A, 1, at(1, 9), "FREQ=DAILY")),
        c(
            "기록 보정 수정(시각 늦춤, 확인함)",
            "appointment-edit",
            upd({"appointment_at": at(3, 11)}, confirmed=True),
            history + existing_single(t3),
        ),
    ]


# ---------- 장소 미정 저장 ----------
def pending(title: str = "캡스톤 회의", when: str | None = None, **extra: object) -> dict:
    return {
        "type": "PLACE_PENDING",
        "appointment": {"title": title, "appointment_at": when or at(3, 13), **extra},
    }


def pending_row(n: int = 1, user: str = A, when: str | None = None) -> str:
    return fx.appointment(
        n, user, when or at(3, 13), title="캡스톤 회의", dest="", lat=None, lng=None
    ) + fx.participant(n, n, user, est=None, origin=None, olat=None, olng=None)


def pending_cases() -> list[Case]:
    t = at(3, 13)

    def c(
        name: str, body: object, setup: str = "", then: list | None = None, fn: str = "alarm-commit"
    ) -> Case:
        return Case(f"sync/장소 미정 · {name}", fn, "A", body, setup=setup, then=then or [])

    return [
        c("저장", pending()),
        c("저장 · 중요도 · 이동수단", pending(importance="HIGH", transport_type="WALK")),
        c("저장 · 시험 제목은 자동 중요도", pending("자료구조 시험")),
        c(
            "다시 보냄(resend) — 같은 일정을 돌려줌",
            pending(when=t),
            then=[("alarm-commit", "A", {**pending(when=t), "resend": True})],
        ),
        c("appointment 안의 resend는 안 봄", pending(resend=True)),
        c(
            "같은 제목 · 시각 새 요청은 하나 더",
            pending(when=t),
            then=[("alarm-commit", "A", pending(when=t))],
        ),
        c("지난 시각(422)", pending(when=from_now(-30))),
        c("장소를 같이 보냄(400)", pending(destination=SEJONG)),
        c("반복을 같이 보냄(400)", pending(recurrence_rule="FREQ=DAILY")),
        c("참여 조건을 같이 보냄(400)", {**pending(), "participant": MANUAL40}),
        c("제목 없음(400)", {"type": "PLACE_PENDING", "appointment": {"appointment_at": t}}),
        c(
            "장소를 안 정한 채 미리보기(둘 다 500 — 본 레포 동작)",
            {"appointment_id": fx.uid(1)},
            pending_row(),
            fn="alarm-suggest",
        ),
        c(
            "수정 · 시각만(알람 안 만듦)",
            upd({"appointment_at": at(3, 15)}),
            pending_row(),
            fn="appointment-edit",
        ),
        c("수정 · 제목만", upd({"title": "새 제목"}), pending_row(), fn="appointment-edit"),
        c("수정 · 중요도만", upd({"importance": "HIGH"}), pending_row(), fn="appointment-edit"),
        c(
            "수정 · 좌표 없는 장소",
            upd({"destination": {"name": "이름만"}}),
            pending_row(),
            fn="appointment-edit",
        ),
        c(
            "수정 · 장소를 정함(이동시간만)",
            upd({"destination": SEJONG}),
            pending_row(),
            fn="appointment-edit",
        ),
        c(
            "장소를 안 정한 채 알람 저장(둘 다 500 — 본 레포 동작)",
            {"appointment_id": fx.uid(1), "participant": MANUAL40},
            pending_row(),
        ),
        c(
            "장소를 정한 뒤 알람 저장",
            upd({"destination": SEJONG}),
            pending_row(),
            then=[("alarm-commit", "A", {"appointment_id": fx.uid(1), "participant": MANUAL40})],
            fn="appointment-edit",
        ),
        c(
            "삭제",
            {"action": "DELETE", "appointment_id": fx.uid(1), "scope": "this"},
            pending_row(),
            fn="appointment-edit",
        ),
    ]


# ---------- 따로 울리는 기상 (wake_detached) · 일정 없는 기상 합치기 ----------
def wake_cases() -> list[Case]:
    t3 = at(3, 15)

    def c(name: str, fn: str, body: object, setup: str = "", then: list | None = None) -> Case:
        return Case(f"sync/따로 기상 · {name}", fn, "A", body, setup=setup, then=then or [])

    base = detached(at(3, 8))
    series = series_rows(A, 1, at(1, 15), "FREQ=DAILY", kinds=("PREPARE", "DEPARTURE", "ARRIVE")) + (
        fx.alarm(1010, 1, A, "WAKE", at(1, 8), time_source="MANUAL")
        + f"update public.appointment_participants set wake_detached = true, prepare_minutes = 15 where participant_id = '{fx.uid(1)}';\n"
    )
    return [
        c(
            "저녁 일정에 기상 시각을 직접 고름",
            "alarm-commit",
            new_body(at(3, 20), manual_times={"WAKE": at(3, 8)}),
        ),
        c(
            "직접 고름 · 미리보기",
            "alarm-suggest",
            {"appointment": new_appt(at(3, 20)), "participant": MANUAL40, "manual_times": {"WAKE": at(3, 8)}},
        ),
        c(
            "같은 날 두 번째 일정에 기상 직접",
            "alarm-commit",
            new_body(at(3, 14), manual_times={"WAKE": at(3, 6)}),
            existing_single(at(3, 9)),
        ),
        c(
            "기존 약속 다시 저장 — 유지",
            "alarm-commit",
            {"appointment_id": fx.uid(1), "participant": MANUAL40},
            base,
        ),
        c(
            "기상을 자동으로 되돌림",
            "alarm-commit",
            {"appointment_id": fx.uid(1), "participant": MANUAL40, "manual_times": {"WAKE": None}},
            base,
        ),
        c("수정 · 시각 늦춤(확인 먼저)", "appointment-edit", upd({"appointment_at": at(3, 17)}), base),
        c(
            "수정 · 시각 늦춤(확인함, 기상은 그대로)",
            "appointment-edit",
            upd({"appointment_at": at(3, 17)}, confirmed=True),
            base,
        ),
        c("수정 · 오전으로 옮김", "appointment-edit", upd({"appointment_at": at(3, 11)}), base),
        c("수정 · 장소 변경", "appointment-edit", upd({"destination": KONKUK}), base),
        c("수정 · 중요도만", "appointment-edit", upd({"importance": "HIGH"}), base),
        c(
            "수정 + 순수 준비시간",
            "appointment-edit",
            upd({"appointment_at": at(3, 17)}, confirmed=True),
            pure(35) + base,
        ),
        c("반복 새 회차", "alarm-roll", {}, series),
        c(
            "일정 없는 기상 합치기",
            "alarm-commit",
            {"appointment_id": fx.uid(1), "participant": MANUAL40, "link_wake_alarm_id": fx.uid(700)},
            fx.appointment(1, A, at(3, 10)) + fx.alarm(700, None, A, "WAKE", at(3, 7)),
        ),
        c(
            "합치기 · 다시 보냄",
            "alarm-commit",
            {"appointment_id": fx.uid(1), "participant": MANUAL40, "link_wake_alarm_id": fx.uid(700)},
            fx.appointment(1, A, at(3, 10)) + fx.alarm(700, None, A, "WAKE", at(3, 7)),
            then=[
                (
                    "alarm-commit",
                    "A",
                    {"appointment_id": fx.uid(1), "participant": MANUAL40, "link_wake_alarm_id": fx.uid(700)},
                )
            ],
        ),
        c(
            "합치기 · 남의 알람(404)",
            "alarm-commit",
            {"appointment_id": fx.uid(1), "participant": MANUAL40, "link_wake_alarm_id": fx.uid(701)},
            fx.appointment(1, A, at(3, 10)) + fx.alarm(701, None, B, "WAKE", at(3, 7)),
        ),
        c(
            "합치기 · 기상이 없는 일정(422)",
            "alarm-commit",
            {
                "appointment_id": fx.uid(1),
                "participant": MANUAL40,
                "link_wake_alarm_id": fx.uid(700),
                "enabled": {"WAKE": False},
            },
            fx.appointment(1, A, at(3, 10)) + fx.alarm(700, None, A, "WAKE", at(3, 7)),
        ),
        c(
            "합치기 · 새 일정에는 못 씀(400)",
            "alarm-commit",
            new_body(at(3, 10), link_wake_alarm_id=fx.uid(700)),
            fx.alarm(700, None, A, "WAKE", at(3, 7)),
        ),
        c(
            "수정 · 일정 시각 변경 뒤 한 번 더",
            "appointment-edit",
            upd({"appointment_at": at(3, 17)}, confirmed=True),
            base,
            then=[("appointment-edit", "A", upd({"appointment_at": t3}))],
        ),
    ]


# ---------- 공동 일정 — 만든 사람(A)이 아닌 그룹원(B)이 고침 ----------
def group_cases() -> list[Case]:
    t3 = at(3, 10)
    tok = (("{A}", "a1"), ("{B}", "b1"), ("{C}", "c1"))
    base = edit_group_setup(with_c=True, tokens=tok)

    def c(name: str, user: str, body: object, setup: str = base, then: list | None = None) -> Case:
        return Case(
            f"sync/그룹원 수정 · {name}", "appointment-edit", user, body, setup=setup, then=then or []
        )

    def u(patch: dict, **extra: object) -> dict:
        return upd(patch, appt=3, **extra)

    dele = {"action": "DELETE", "appointment_id": fx.uid(3), "scope": "this"}
    leave = {"action": "LEAVE", "appointment_id": fx.uid(3)}
    past = (
        fx.group(50, A, [(51, A, "JOINED"), (52, B, "JOINED")])
        + fx.appointment(3, A, at(-2, 10), group=G, title="지난 모임")
        + fx.participant(31, 3, A)
        + fx.participant(32, 3, B)
    )
    left = base + f"delete from public.group_members where group_id = '{G}' and user_id = '{{B}}';\n"
    no_creator = (  # 만든 사람이 탈퇴해 비어 있는 약속 (creator_id는 뒤에서 못 바꾸므로 처음부터 비워 넣음)
        fx.group(50, A, [(51, A, "JOINED"), (52, B, "JOINED"), (53, C, "JOINED")])
        + fx.appointment(3, None, t3, group=G, title="모임")
        + fx.participant(31, 3, A)
        + fx.full_set(330, 3, 31, A, t3)
        + fx.participant(32, 3, B, origin="B집", olat=37.56, olng=126.99, est=30)
        + fx.full_set(340, 3, 32, B, t3, travel=30)
        + "".join(token(u, n) for u, n in tok)
    )
    records = base + (
        f"update public.appointment_participants set departed_at = '{from_now(-60)}', departed_source = 'BUTTON' where participant_id = '{fx.uid(31)}';\n"
    )
    return [
        c("시각 앞당김", "B", u({"appointment_at": at(3, 9)})),
        c("시각 늦춤(확인 먼저)", "B", u({"appointment_at": at(3, 11)})),
        c("시각 늦춤(확인함)", "B", u({"appointment_at": at(3, 11)}, confirmed=True)),
        c("제목", "B", u({"title": "B가 고친 이름"})),
        c("장소(확인함)", "B", u({"destination": KONKUK}, confirmed=True)),
        c("중요도(확인 먼저)", "B", u({"importance": "HIGH"})),
        c("중요도(확인함)", "B", u({"importance": "HIGH"}, confirmed=True)),
        c(
            "참여 행이 없는 그룹원",
            "C",
            u({"title": "C가 고침"}),
            edit_group_setup(tokens=tok)
            + f"insert into public.group_members (group_member_id, group_id, user_id, invite_status, joined_at) values ('{fx.uid(53)}', '{G}', '{{C}}', 'JOINED', now());\n",
        ),
        c("그룹 밖 사람(404)", "C", u({"title": "x"}), edit_group_setup(tokens=tok)),
        c("그룹을 나간 사람(404)", "B", u({"title": "x"}), left),
        c("나간 사람이 삭제(deleted false)", "B", dele, left),
        c("만든 사람이 비어 있는 약속 수정", "B", u({"appointment_at": at(3, 9)}), no_creator),
        c("만든 사람이 비어 있는 약속 삭제", "B", dele, no_creator),
        c("삭제", "B", dele),
        c("삭제 두 번", "B", dele, then=[("appointment-edit", "B", dele)]),
        c("지난 약속 수정", "B", u({"title": "x"}), past),
        c("지난 약속 삭제(422)", "B", dele, past),
        c("만든 사람이 지난 약속 삭제(422)", "A", dele, past),
        c("만든 사람이 빠지기", "A", leave),
        c(
            "만든 사람이 빠진 뒤 그룹원이 고침",
            "A",
            leave,
            then=[("appointment-edit", "B", u({"appointment_at": at(3, 9)}))],
        ),
        c(
            "그룹원이 고친 뒤 만든 사람이 고침",
            "B",
            u({"title": "B"}),
            then=[("appointment-edit", "A", u({"title": "A"}))],
        ),
        c("출발 기록이 있는 약속 삭제(422)", "B", dele, records),
        c("출발 기록이 있는 약속 시각 변경", "B", u({"appointment_at": at(3, 9)}), records),
        c(
            "B가 알림 끈 상태로 A가 수정(조용한 푸시)",
            "A",
            u({"appointment_at": t3, "title": "조용"}),
            edit_group_setup(with_c=True, off=("{B}",), tokens=tok),
        ),
        c(
            "A가 B를 차단 — 조용한 푸시",
            "A",
            u({"title": "차단"}),
            base + "insert into public.user_blocks (blocker_id, blocked_id) values ('{A}', '{B}');\n",
        ),
        c(
            "기기 토큰이 없는 그룹원",
            "B",
            u({"appointment_at": at(3, 9)}),
            edit_group_setup(with_c=True, tokens=(("{A}", "a1"),)) + token(B, "b9"),
        ),
    ]


# ---------- 루틴 제안 (suggestion-generate) ----------
def oversleep_mornings(
    user: str, missed: int, *, total: int = 7, base: int = 900, how: str = "missed"
) -> str:
    """지난 total일의 7시 기상 알람 — 앞의 missed일은 늦잠(미확인 기록 또는 20분 늦은 기상 확인)"""
    out = ""
    for i in range(total):
        n = base + i
        when = at(-(i + 1), 7)
        out += fx.alarm(n, None, user, "WAKE", when)
        if how == "missed" and i < missed:
            out += (
                "insert into public.alarm_events (alarm_id, user_id, event_type, event_at) values "
                f"('{fx.uid(n)}', '{user}', 'MISSED', '{fx.minus(when, -30)}');\n"
            )
        else:
            minutes = 20 if i < missed else 2
            out += (
                "insert into public.alarm_events (alarm_id, user_id, event_type, event_at, input_source) values "
                f"('{fx.uid(n)}', '{user}', 'WAKE_CONFIRMED', '{fx.minus(when, -minutes)}', 'BUTTON');\n"
            )
    return out


def routine_row(user: str, cause: str, status: str, *, responded_days_ago: int | None = None) -> str:
    responded = f"'{at(-responded_days_ago, 12)}'" if responded_days_ago is not None else "null"
    return (
        "insert into public.routine_suggestions (user_id, cause, title, reason, evidence, draft, status, responded_at) values "
        f"('{user}', '{cause}', '이전 제안', '이전 근거', '{{{{}}}}', '{{{{}}}}', '{status}', {responded});\n"
    )


def routine_cases() -> list[Case]:
    again = ("suggestion-generate", None, None)

    def c(name: str, setup: str, then: list | None = None) -> Case:
        return Case(
            f"sync/루틴 제안 · {name}",
            "suggestion-generate",
            None,
            None,
            setup=setup,
            service=True,
            then=then or [],
        )

    four = oversleep_mornings(A, 4)
    return [
        c("미확인 4/7 → 만듦", four),
        c("늦은 기상 확인 4/7 → 만듦", oversleep_mornings(A, 4, how="late")),
        c("3/7 → 안 만듦", oversleep_mornings(A, 3)),
        c("기록 6일뿐", oversleep_mornings(A, 5, total=6)),
        c("두 번 돌림", four, then=[again]),
        c("두 사람", four + oversleep_mornings(B, 5, base=920)),
        c("대기 중 제안이 있음", four + routine_row(A, "NIGHT_PREP", "PENDING")),
        c(
            "넘긴 뒤 기록 1번(다시 안 만듦)",
            four + routine_row(A, "OVERSLEEP", "IGNORED", responded_days_ago=2),
        ),
        c(
            "넘긴 뒤 기록 3번 넘음(다시 만듦)",
            four + routine_row(A, "OVERSLEEP", "IGNORED", responded_days_ago=10),
        ),
    ]


def sync_cases() -> list[Case]:
    return (
        voice_cases()
        + late_cases()
        + pure_cases()
        + pending_cases()
        + wake_cases()
        + group_cases()
        + routine_cases()
    )
