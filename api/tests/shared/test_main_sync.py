"""11/15 뒤 본 레포 main에 들어간 변경을 서버가 같게 하는지 — 말소리 설정(#535 · #533) · 순수 준비시간(#577 · #603) ·
장소 미정 · 기상 합치기(#601) · 따로 울리는 기상(#624) · 루틴 제안(#558 · #568). 편집 권한 · 되돌리기(#619)는 test_edit_run.py"""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from app.core.errors import AppError
from app.core.read import Reader
from app.shared import plan
from app.shared.calc.intensity import resolve_intensity
from app.shared.calc.pure_prep_basis import choose_pure_prep_basis, confirmed_pure_prep_history
from app.shared.commit import (
    assert_link_wake,
    commit_place_pending,
    commit_standalone,
    is_place_pending,
    persist_appointment,
)
from app.shared.js import to_iso
from app.shared.plan_core import PlanDraft, compute_plan, to_suggestion
from app.shared.requests import read_commit_request
from app.shared.routine_run import run_routine_suggest
from app.shared.server_settings import PredictSettings, SettingsRead
from tests.conftest import make_settings
from tests.fake_db import FakeDb
from tests.shared.plan_helpers import api
from tests.shared.test_commit import USER, commit_args, new_draft, setup
from tests.shared.test_plan_core import base, dest
from tests.shared.test_plan_core import kst as plan_kst
from tests.shared.w2_helpers import hm, kst

UUID_ME = "11111111-1111-4111-8111-111111111111"


def run(coro):
    return asyncio.run(coro)


# ---- 말소리 설정 ----


def test_voice_default_replaces_only_the_automatic_voice():
    auto = resolve_intensity("NORMAL", 0, {}, voice_default=None)
    assert [auto["axes"]["voice"]["level"], auto["fields"]["voiceTone"]] == [1, "NEUTRAL"]
    picked = resolve_intensity("NORMAL", 0, {}, voice_default=0)
    assert [picked["fields"]["voiceTone"], picked["fields"]["soundKey"], picked["manual"]] == [
        "CALM",
        "theme_default",
        False,
    ]
    manual = resolve_intensity("NORMAL", 0, {"voice": 2}, voice_default=0)
    assert [manual["fields"]["voiceTone"], manual["manual"]] == ["DIRECT", True]


def test_profile_voice_tone_reaches_plan_and_standalone_alarm():
    i = base(draft=PlanDraft(at=plan_kst(22, 600), destination=dest()))
    i.profile = {**i.profile, "preferred_voice_tone": "CALM"}
    suggestion = to_suggestion(compute_plan(i, api(50)))["intensity"]
    assert [suggestion["voice_tone"], suggestion["axes"]["voice"], suggestion["source"]] == [
        "CALM",
        {"level": 0, "manual": False},
        "AUTO",
    ]

    env = setup()
    env.db.rows("profiles").append(
        {"user_id": USER, "timezone": "Asia/Seoul", "preferred_voice_tone": "DIRECT"}
    )
    out = run(
        commit_standalone(env.ctx, alarm={"scheduled_at": kst(23, 420)}, edits=[], time_zone="Asia/Seoul")
    )
    assert [out["alarms"][0]["voice_tone"], out["ring_packages"][0]["voiceTone"]] == ["DIRECT", "DIRECT"]
    assert out["alarms"][0]["intensity_source"] == "AUTO"


# ---- 순수 준비시간 ----


def test_pure_prep_basis_blends_history_after_three_records():
    assert choose_pure_prep_basis(profile_minutes=None) is None
    assert choose_pure_prep_basis(profile_minutes=30) == {"source": "PROFILE", "minutes": 30}
    assert choose_pure_prep_basis(profile_minutes=30, historical_minutes=[60, 60]) == {
        "source": "PROFILE",
        "minutes": 30,
    }
    # (10 × 30 + 180) / 13 = 36.9
    assert choose_pure_prep_basis(profile_minutes=30, historical_minutes=[60, 60, 60]) == {
        "source": "HISTORY",
        "minutes": 37,
        "sampleCount": 3,
    }


def test_pure_prep_history_only_counts_confirmed_events_after_the_last_edit():
    cutoff = datetime(2026, 11, 25, tzinfo=UTC)

    def row(days, minutes, started="PREPARE_ALARM", left="LOCATION"):
        end = cutoff - timedelta(days=days)
        return {
            "prepare_started_at": to_iso(end - timedelta(minutes=minutes)),
            "departed_at": to_iso(end),
            "prepare_started_source": started,
            "departed_source": left,
        }

    rows = [row(1, 30), row(1, 30), row(2, 9), row(3, 45, started="ROUTINE_STEP"), row(4, 50, left="MANUAL")]
    rows += [row(5, 40), row(20, 60), row(-1, 30)]
    assert confirmed_pure_prep_history(rows, cutoff) == [30, 40, 60]
    assert confirmed_pure_prep_history(rows, cutoff, since=cutoff - timedelta(days=10)) == [30, 40]


def history_db(minutes: list[int], cutoff: datetime) -> FakeDb:
    db = FakeDb()
    for n, value in enumerate(minutes, start=1):
        end = cutoff - timedelta(days=n)
        db.rows("appointment_participants").append(
            {
                "user_id": UUID_ME,
                "prepare_started_at": to_iso(end - timedelta(minutes=value)),
                "departed_at": to_iso(end),
                "prepare_started_source": "PREPARE_ALARM",
                "departed_source": "LOCATION",
            }
        )
    return db


@pytest.mark.parametrize(
    "consent, apply_on, history_env, expected",
    [
        (None, True, True, "PROFILE"),  # 동의가 없으면 설정값
        ("2026-11-01T00:00:00Z", False, True, "PROFILE"),  # 설정 표 허용이 꺼짐
        ("2026-11-01T00:00:00Z", True, False, "PROFILE"),  # env 기록 보정이 꺼짐
        ("2026-11-01T00:00:00Z", True, True, "HISTORY"),
    ],
)
def test_pure_prep_history_gate(monkeypatch, consent, apply_on, history_env, expected):
    now = datetime(2026, 11, 25, tzinfo=UTC)

    async def settings_read():
        return SettingsRead(
            PredictSettings(pure_prep_apply_enabled=apply_on, pure_prep_allowed_user_ids=UUID_ME), "table"
        )

    monkeypatch.setattr(plan, "predict_settings", settings_read)
    got = run(
        plan.load_pure_prep_candidate(
            history_db([60, 60, 60], now),
            UUID_ME,
            {"default_outing_prep_minutes": 30, "ml_profile_consented_at": consent},
            now,
            now + timedelta(days=1),
            settings=make_settings(pure_prep_history_enabled=history_env),
        )
    )
    assert got["source"] == expected
    assert got["minutes"] == (37 if expected == "HISTORY" else 30)


def test_stored_manual_prepare_survives_replanning():
    participant = {"prepare_minutes": 75, "prepare_value_source": "MANUAL", "est_travel_minutes": 50}
    i = base(
        draft=PlanDraft(at=plan_kst(22, 600), destination=dest()),
        participant=participant,
        pure_prep_candidate={"source": "PROFILE", "minutes": 30},
    )
    result = compute_plan(i, api(50))
    assert [result.prepare["minutes"], result.prepare["source"], result.prepare_target] == [
        75,
        "MANUAL",
        "WAKE_TO_DEPART",
    ]


def test_commit_records_provenance_and_clears_pure_columns_when_unused():
    env = setup()
    args = commit_args(new_draft())  # prepare_minutes를 숫자로만 보냄(옛 앱)
    run(persist_appointment(env.ctx, **args))
    (participant,) = env.db.rows("appointment_participants")
    assert [
        participant["prepare_value_source"],
        participant["outing_prep_minutes"],
        participant["outing_prep_source"],
        participant["wake_detached"],
    ] == ["LEGACY", None, None, False]


def test_auto_prepare_value_is_a_snapshot_not_an_override():
    request = read_commit_request(
        Reader.root(
            {
                "appointment": {
                    "title": "회의",
                    "appointment_at": to_iso(kst(22, 600)),
                    "destination": {"name": "세종대학교"},
                },
                "participant": {"prepare_minutes": 55, "prepare_value_source": "AUTO"},
            }
        )
    )
    draft = request.draft
    assert [draft.prepare_minutes, draft.auto_prepare_snapshot_minutes, draft.prepare_value_source] == [
        None,
        55,
        "AUTO",
    ]


# ---- 장소 미정 · 기상 합치기 ----


def test_place_pending_request_rejects_place_and_alarm_fields():
    root = Reader.root(
        {
            "type": "PLACE_PENDING",
            "appointment": {"title": "회의", "appointment_at": to_iso(kst(23, 600)), "group_id": "x"},
            "kinds": [],
        }
    )
    read_commit_request(root)
    with pytest.raises(AppError) as info:
        root.finish()
    assert sorted(i["path"] for i in info.value.details["issues"]) == ["appointment.group_id", "kinds"]


def test_place_pending_saves_without_alarms_and_resend_returns_the_same_event():
    env = setup()
    env.db.rows("profiles").append(
        {"user_id": USER, "timezone": "Asia/Seoul", "default_buffer_minutes": 15, "default_transport": "WALK"}
    )
    request = read_commit_request(
        Reader.root(
            {
                "type": "PLACE_PENDING",
                "appointment": {"title": "회의", "appointment_at": to_iso(kst(23, 600))},
            }
        )
    )
    first = run(commit_place_pending(env.ctx, appointment=request.place_pending))
    (appointment,) = env.db.rows("appointments")
    (participant,) = env.db.rows("appointment_participants")
    assert is_place_pending(appointment)
    assert [
        participant["est_travel_minutes"],
        participant["transport_type"],
        participant["buffer_minutes"],
    ] == [
        None,
        "WALK",
        15,
    ]
    assert [first["alarms"], first["ring_packages"], first["warnings"][0]["code"]] == [
        [],
        [],
        "PLACE_PENDING",
    ]

    request.place_pending.resend = True
    again = run(commit_place_pending(env.ctx, appointment=request.place_pending))
    assert again["appointment_id"] == first["appointment_id"]
    assert len(env.db.rows("appointments")) == 1


def test_place_pending_past_time_is_rejected():
    env = setup()
    request = read_commit_request(
        Reader.root(
            {
                "type": "PLACE_PENDING",
                "appointment": {"title": "회의", "appointment_at": to_iso(kst(21, 600))},
            }
        )
    )
    with pytest.raises(AppError) as info:
        run(commit_place_pending(env.ctx, appointment=request.place_pending))
    assert info.value.details == {"reason": "PAST_TIME"}


def test_linked_standalone_wake_is_deleted_with_the_save_and_canceled_on_the_phone():
    env = setup()
    loose = {
        "alarm_id": "loose",
        "user_id": USER,
        "participant_id": None,
        "routine_id": None,
        "alarm_type": "WAKE",
        "scheduled_at": to_iso(kst(22, 450)),
        "is_enabled": True,
        "recurrence_rule": None,
    }
    env.db.rows("alarms").append(dict(loose))
    args = commit_args(new_draft(manual_times={"WAKE": kst(22, 450)}))
    out = run(persist_appointment(env.ctx, **args, link_wake=loose))
    assert "loose" in out["canceled_alarm_ids"]
    assert all(a["alarm_id"] != "loose" for a in env.db.rows("alarms"))
    assert [hm(a["scheduled_at"]) for a in out["alarms"] if a["alarm_type"] == "WAKE"] == ["07:30"]
    assert all(a["alarm_id"] != "loose" for a in out["alarms"])


def test_link_wake_check_needs_a_wake_alarm_in_the_plan():
    plan_with_wake = compute_plan(base(), api(50))
    assert_link_wake(plan_with_wake, PlanDraft(), {"alarm_id": "x"}, [])
    assert_link_wake(plan_with_wake, PlanDraft(), None, [{"alarm_type": "WAKE"}])  # 이미 합쳐진 뒤 다시 보냄
    with pytest.raises(AppError) as missing:
        assert_link_wake(plan_with_wake, PlanDraft(), None, [])
    assert missing.value.code == "NOT_FOUND"
    with pytest.raises(AppError) as off:
        assert_link_wake(plan_with_wake, PlanDraft(enabled={"WAKE": False}), {"alarm_id": "x"}, [])
    assert off.value.details == {"reason": "NO_WAKE"}


# ---- 루틴 제안 ----


def morning(day: int, late_wake: int) -> dict:
    wake = datetime(2026, 11, day, 22, 0, tzinfo=UTC)
    return {
        "user_id": "u1",
        "record_date": f"2026-11-{day + 1:02d}",
        "weekday": (day + 1) % 7,
        "wake_alarm_at": to_iso(wake),
        "wake_confirmed_at": to_iso(wake + timedelta(minutes=late_wake)),
        "wake_missed": False,
        "prepare_alarm_at": None,
        "prepare_started_at": None,
        "items_due": 0,
        "items_late": 0,
    }


def test_routine_suggest_creates_one_pending_row_and_then_waits():
    db = FakeDb()
    rows = [morning(d, 20 if d % 2 else 0) for d in range(1, 8)]
    db.rpc_handlers["routine_suggestion_inputs"] = lambda args: rows
    now = datetime(2026, 11, 10, 9, 0, tzinfo=UTC)
    assert run(run_routine_suggest(db, now)) == {"users": 1, "created": 1, "skipped": 0}
    (row,) = db.rows("routine_suggestions")
    assert [row["cause"], row["title"], row["draft"]["goal"]] == [
        "OVERSLEEP",
        "일어나자마자 2단계",
        "다시 잠들지 않기",
    ]
    assert row["reason"] == "최근 아침 7번 중 4번, 기상 알람 뒤 평균 20분 만에 일어났어요"
    row["status"] = "PENDING"  # DB 기본값
    assert run(run_routine_suggest(db, now)) == {"users": 1, "created": 0, "skipped": 0}
