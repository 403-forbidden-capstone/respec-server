"""어떤 판이 이 알람을 정했나 (서버판 확인) — 예측 응답의 판 이름이 응답 · 로그까지 가는지, 옛 이미지(판 없음)도 그대로 쓰는지"""

import asyncio
import logging

import httpx
import pytest

from app.shared.commit import persist_appointment
from app.shared.plan_core import PlanDraft, compute_plan, to_suggestion
from app.shared.prepare_ml import request_ml_prediction
from app.shared.survey_pure_prep import BASELINE, request_v2
from tests.shared.plan_helpers import api, kst
from tests.shared.test_commit import commit_args, new_draft, setup
from tests.shared.test_plan_core import base, dest

VERSION = "v4_age_only@16cc8bd7"
URL = "http://prepare-ml:8091"


def predict(body: dict) -> dict | None:
    async def go():
        transport = httpx.MockTransport(lambda _: httpx.Response(200, json=body))
        async with httpx.AsyncClient(transport=transport) as client:
            return await request_ml_prediction(
                client, {"model": "w4_mae", "features": {}}, {"enabled": True, "url": URL, "token": "t"}
            )

    return asyncio.run(go())


GOOD = {"model": "w4_mae", "minutes": 58, "prediction_type": "point"}


def test_the_version_comes_back_with_the_value_and_is_logged(caplog):
    with caplog.at_level(logging.INFO, logger="respec.predict"):
        assert predict({**GOOD, "version": VERSION}) == {"model": "w4_mae", "minutes": 58, "version": VERSION}
    assert caplog.messages == [f"predict used model=w4_mae version={VERSION}"]


@pytest.mark.parametrize(
    "version",
    [
        None,  # 옛 이미지
        "",
        7,
        "v4_age_only",
        "v4@XYZ12345",
        "v4@16cc8bd7\npredict saved appointment_id=x",  # 가짜 로그 줄
        "../v4@16cc8bd7",
        "v" * 65 + "@16cc8bd7",
    ],
)
def test_a_missing_or_odd_version_is_dropped_but_the_value_is_still_used(version, caplog):
    body = GOOD if version is None else {**GOOD, "version": version}
    with caplog.at_level(logging.INFO, logger="respec.predict"):
        assert predict(body) == {"model": "w4_mae", "minutes": 58}
    assert caplog.messages == ["predict used model=w4_mae version=-"]


def test_the_survey_model_answer_carries_its_version():
    answer = {
        "model": "prep_start_ratio_v2",
        "training_target": "survey_start_cluster_proxy",
        "baseline_definition": BASELINE,
        "prediction_type": "ratio",
        "minutes": 27,
        "ratio": 0.9,
        "version": "v4_age_only@90f55912",
    }

    async def go():
        transport = httpx.MockTransport(lambda _: httpx.Response(200, json=answer))
        async with httpx.AsyncClient(transport=transport) as client:
            return await request_v2(client, URL, "t", {"features": {"baseline_observed": 30}})

    assert asyncio.run(go()) == {"minutes": 27, "version": "v4_age_only@90f55912"}


def suggestion(**over) -> dict:
    return to_suggestion(compute_plan(base(**over), api(50)))["prepare"]


def test_the_response_names_the_version_only_when_the_model_value_was_used():
    ml = {"model": "w4_mae", "minutes": 90, "version": VERSION}
    assert suggestion(ml_prediction=ml)["model_version"] == VERSION
    assert "model_version" not in suggestion()
    assert "model_version" not in suggestion(ml_prediction={"model": "w4_mae", "minutes": 90})  # 옛 이미지
    # 직접 넣은 준비 시간이 이기면 모델 판도 안 남음
    manual = PlanDraft(at=kst(22, 600), destination=dest(), prepare_minutes=30)
    assert "model_version" not in suggestion(ml_prediction=ml, draft=manual)


def test_the_response_names_the_survey_model_version():
    candidate = {
        "source": "MODEL",
        "model": "prep_start_ratio_v2_survey_pilot",
        "minutes": 35,
        "sampleCount": 10,
        "version": "v4_age_only@90f55912",
    }
    out = suggestion(
        draft=PlanDraft(at=kst(22, 600), destination=dest(), before_prepare_minutes=20),
        pure_prep_candidate=candidate,
    )
    assert (out["model"], out["model_version"]) == (
        "prep_start_ratio_v2_survey_pilot",
        "v4_age_only@90f55912",
    )


def commit(env, ml: dict | None, **over):
    draft = new_draft(prepare_minutes=None, **over)
    args = commit_args(draft, input_over={"ml_prediction": ml} if ml else {})
    return asyncio.run(persist_appointment(env.ctx, **args)), args


def test_saving_logs_which_version_decided_the_alarm(caplog):
    env = setup()
    with caplog.at_level(logging.INFO, logger="respec.predict"):
        response, _ = commit(env, {"model": "c1_mae", "minutes": 80, "version": "v4_age_only@e8def4a0"})
    assert caplog.messages == [
        f"predict saved appointment_id={response['appointment_id']} model=c1_mae version=v4_age_only@e8def4a0"
    ]


def test_saving_without_a_model_value_logs_nothing(caplog):
    env = setup()
    with caplog.at_level(logging.INFO, logger="respec.predict"):
        commit(env, None)
    assert caplog.messages == []
