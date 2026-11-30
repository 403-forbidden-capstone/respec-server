"""POST /fn/voice-turn · /fn/voice-commit — 두 길(본인 · 서비스 키) · 오류 순서 · 뒤 작업을 HTTP 수준에서.

DB는 FakeDb, 모델은 가짜 클라이언트(스키마 이름으로 답을 고름), 로그인 토큰은 conftest의 가짜 서명 키. 흐름 대조는 test_flows.py.
"""

import asyncio
import contextvars
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.ai.cost import DailyLedger
from app.ai.gateway import LlmGateway, Models
from app.ai.llm_types import LlmRequest, LlmResponse, Usage
from app.core.background import Background
from app.talk.auto_commit import start_auto_commit

from ..conftest import USER_ID, bearer

SESSION = "/fn/voice-session"
TURN = "/fn/voice-turn"
COMMIT = "/fn/voice-commit"
SERVICE_KEY = "sb_secret_test_value"
TURN_ID = "cccccccc-0000-4000-8000-000000000001"
NO_SESSION = "aaaaaaaa-0000-4000-8000-00000000ffff"

ANSWERS: dict[str, dict[str, Any]] = {
    "ExtractFast": {
        "appointments": [],
        "alarm_changes": [],
        "fact_feedback": [],
        "prep_adjustment": None,
        "safety_flag": False,
    },
    "T1Output": {"reply": "그랬군요.", "acts": [], "end": False},
    "Extract": {
        "schema_version": "2.1",
        "appointments": [],
        "todos": [],
        "importance_updates": [],
        "alarm_changes": [],
        "fact_feedback": [],
        "reason_tags": [],
        "prep_adjustment": None,
        "daily_record": {"sleep_time": None, "sleep_satisfaction": None, "condition_note": None},
        "safety_flag": False,
        "behavior": [],
        "alarm_feedback": [],
        "day_review": {
            "events": [{"text": "발표를 잘 끝냄", "time": None, "important": True, "source": "stated"}],
            "memorable": None,
        },
        "mood_condition": {
            "mood": [],
            "valence": None,
            "fatigue": None,
            "stress": None,
            "causes": [],
            "source": "stated",
        },
        "habit_signals": [],
        "goals_routine": {"goals": [], "wanted_routine": None},
    },
    "T4Output": {"diary": "발표를 잘 마친 하루였다."},  # T5의 스키마 이름
}


class FakeModel:
    def __init__(self) -> None:
        self.asked: list[str] = []

    async def create(self, request: LlmRequest, *, timeout: float) -> LlmResponse:
        title = request.schema["title"]
        self.asked.append(title)
        return LlmResponse(
            text=json.dumps(ANSWERS[title], ensure_ascii=False),
            stop_reason="end_turn",
            usage=Usage(input_tokens=100, output_tokens=20, cache_read_tokens=0, thinking_tokens=0),
            model=request.model,
            request_id=f"req_{len(self.asked)}",
        )


@pytest.fixture
def api(make_client, signer, monkeypatch):
    from tests.fake_db import FakeDb

    db = FakeDb()
    db.now = datetime.now(UTC)
    db.rows("profiles").append({"user_id": USER_ID, "nickname": "지민", "timezone": "Asia/Seoul"})
    model = FakeModel()
    authorizations: list[str] = []

    def user_client(authorization: str):
        authorizations.append(authorization)
        return db

    for module in ("voice_session", "voice_turn", "voice_commit"):
        monkeypatch.setattr(f"app.routers.{module}.create_user_client", user_client)
        monkeypatch.setattr(f"app.routers.{module}.create_service_client", lambda: db)

    class Api:
        def __init__(self) -> None:
            self.db = db
            self.model = model
            self.authorizations = authorizations
            self.client = None

        def start(self, *, key: bool = True):
            self.client = make_client()
            self.client.app.state.llm = LlmGateway(
                model if key else None, models=Models("시험-모델", None), ledger=DailyLedger()
            )
            return self

        def post(self, path, body=None, *, raw=None, token=True, headers=None):
            if self.client is None:
                self.start()
            if headers is None:
                headers = bearer(signer.token(sub=USER_ID)) if token else {}
            if raw is not None:
                return self.client.post(path, content=raw, headers=headers)
            return self.client.post(path, json=body, headers=headers)

        def session(self) -> dict[str, Any]:
            made = self.post(SESSION, {"session_type": "BEFORE_SLEEP", "input_mode": "TEXT"})
            assert made.status_code == 200, made.text
            self.db.calls.clear()
            self.authorizations.clear()
            return made.json()

        def say(self, session: dict[str, Any], text: str = "오늘 발표 잘 끝냈어"):
            body = {
                "session_id": session["session_id"],
                "rev": session["rev"],
                "client_turn_id": TURN_ID,
                "text": text,
            }
            return self.post(TURN, body)

        def state(self) -> dict[str, Any]:
            return self.db.rows("conversation_sessions")[0]["server_state"]

    return Api()


def error_of(response, status: int, code: str) -> dict[str, Any]:
    assert response.status_code == status, response.text
    error = response.json()["error"]
    assert error["code"] == code, error
    return error


# ───────── 순서: 토큰 → 본문 → 입력 → DB ─────────


@pytest.mark.parametrize("path", [TURN, COMMIT])
def test_토큰_확인이_먼저이고_아무것도_안_읽음(api, path: str) -> None:
    api.start(key=False)
    error_of(api.post(path, raw=b"{bad", token=False), 401, "AUTH_REQUIRED")
    error_of(api.post(path, raw=b"{bad", headers=bearer("not-a-token")), 401, "AUTH_REQUIRED")
    assert api.db.calls == [] and api.authorizations == [] and api.model.asked == []


def test_서비스_키는_voice_turn을_못_부름(api) -> None:
    error_of(api.post(TURN, {}, headers=bearer(SERVICE_KEY)), 401, "AUTH_REQUIRED")
    error_of(api.post(TURN, {}, headers={"apikey": SERVICE_KEY}), 401, "AUTH_REQUIRED")
    assert api.db.calls == []


@pytest.mark.parametrize("path", [TURN, COMMIT])
def test_본문과_입력_검사는_DB보다_먼저(api, path: str) -> None:
    api.start(key=False)
    error_of(api.post(path, raw=b"{bad"), 400, "VALIDATION_FAILED")
    error_of(api.post(path, {}), 400, "VALIDATION_FAILED")
    error_of(api.post(path, {"session_id": "아님"}), 400, "VALIDATION_FAILED")
    assert api.db.calls == [] and api.model.asked == []


def test_없는_대화는_NOT_FOUND(api) -> None:
    turn = {"session_id": NO_SESSION, "rev": 1, "client_turn_id": TURN_ID, "text": "안녕"}
    error_of(api.post(TURN, turn), 404, "NOT_FOUND")
    error_of(api.post(COMMIT, {"session_id": NO_SESSION}), 404, "NOT_FOUND")
    assert api.model.asked == []


def test_모델_키가_없으면_NOT_CONFIGURED(api) -> None:
    api.start(key=False)
    error_of(api.say(api.session()), 503, "NOT_CONFIGURED")


# ───────── 대화 한 턴 → [완료] 정리 ─────────


def test_대화_한_턴과_완료_정리(api) -> None:
    session = api.session()
    said = api.say(session)
    assert said.status_code == 200, said.text
    out = said.json()
    assert out["rev"] == session["rev"] + 1 and out["next"] == "USER"
    assert "그랬군요." in out["reply"]["text"]
    assert api.model.asked == ["ExtractFast", "T1Output"]
    calls = api.db.rows("ai_calls")
    assert [(c["point"], c["user_id"], c["ok"]) for c in calls] == [
        ("T2F", USER_ID, True),
        ("T1", USER_ID, True),
    ]
    assert all(c["io"] is None for c in calls)  # AI_LOG_IO_USER_IDS가 없으면 글을 안 남김
    assert api.authorizations[0].startswith("Bearer ")

    # 같은 client_turn_id를 다시 보내면 저장한 답 그대로 (모델을 안 부름)
    again = api.say(session)
    assert again.status_code == 200 and again.json()["reply"] == out["reply"]
    assert len(api.model.asked) == 2

    done = api.post(COMMIT, {"session_id": session["session_id"]})
    assert done.status_code == 200, done.text
    body = done.json()
    assert body["status"] == "DONE" and body["saved"]["daily_journals"] == 1
    assert api.model.asked == ["ExtractFast", "T1Output", "Extract", "T4Output"]
    assert [c["point"] for c in api.db.rows("ai_calls")] == ["T2F", "T1", "T2", "T5"]
    assert api.db.rows("daily_journals")[0]["ai_summary"] == "발표를 잘 마친 하루였다."

    # 두 번째 [완료]는 저장한 결과 그대로
    repeat = api.post(COMMIT, {"session_id": session["session_id"]})
    assert repeat.status_code == 200 and repeat.json()["saved"] == body["saved"]
    assert len(api.model.asked) == 4


# ───────── 서비스 키 길 — 202로 바로 답하고 뒤에서 ─────────


@pytest.mark.parametrize("header", ["apikey", "authorization"])
def test_서비스_키는_202로_답하고_뒤에서_정리(api, header: str, caplog: pytest.LogCaptureFixture) -> None:
    session = api.session()
    assert api.say(session).status_code == 200
    api.state()["day"]["review"] = (
        (datetime.now(UTC) - timedelta(days=2)).date().isoformat()
    )  # 정리할 때가 지남
    headers = {"apikey": SERVICE_KEY} if header == "apikey" else bearer(SERVICE_KEY)
    with caplog.at_level(logging.INFO, logger="respec.talk"):
        started = api.post(COMMIT, raw=b"{bad", headers=headers)  # 본문은 안 읽음
        assert started.status_code == 202, started.text
        body = started.json()
        assert body["accepted"] is True and body["run_id"]
        api.client.portal.call(api.client.app.state.background.wait)
    assert api.state()["commit"]["status"] == "DONE"
    assert api.model.asked[2:] == ["Extract", "T4Output"]
    messages = [r.getMessage() for r in caplog.records if r.getMessage().startswith("[auto-commit]")]
    assert messages[0] == f"[auto-commit] 시작 run={body['run_id']}"
    assert messages[-1].startswith(f"[auto-commit] 완료 run={body['run_id']}")
    assert '"status":"DONE"' in messages[-1]


def test_서비스_키_길은_모델_키가_없어도_202(api) -> None:
    api.start(key=False)
    started = api.post(COMMIT, headers={"apikey": SERVICE_KEY})
    assert started.status_code == 202 and started.json()["accepted"] is True
    api.client.portal.call(api.client.app.state.background.wait)
    assert api.db.calls == []


# ───────── start_auto_commit · 뒤 작업 ─────────


class _Broken:
    def from_(self, _table: str):
        raise RuntimeError("db down: 비밀 글")


def test_뒤_작업이_실패해도_예외가_안_새고_error_로그(caplog: pytest.LogCaptureFixture) -> None:
    jobs: list[Any] = []
    gateway = LlmGateway(FakeModel(), models=Models("시험-모델", None), ledger=DailyLedger())
    started = start_auto_commit({"service": _Broken(), "llm": gateway}, jobs.append)
    assert started["accepted"] is True and len(jobs) == 1
    with caplog.at_level(logging.INFO, logger="respec.talk"):
        asyncio.run(jobs[0])
    failed = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert [r.getMessage() for r in failed] == [f"[auto-commit] 실패 run={started['run_id']} RuntimeError"]


def test_뒤_작업은_부른_쪽의_context를_안_물려받고_wait가_끝까지_기다림() -> None:
    mark: contextvars.ContextVar[str] = contextvars.ContextVar("mark", default="없음")
    seen: list[str] = []

    async def main() -> None:
        mark.set("요청의 값")
        background = Background()

        async def job() -> None:
            await asyncio.sleep(0)
            seen.append(mark.get())

        background.run(job())
        assert background.running == 1
        await background.wait(timeout=1)
        assert background.running == 0

    asyncio.run(main())
    assert seen == ["없음"]
