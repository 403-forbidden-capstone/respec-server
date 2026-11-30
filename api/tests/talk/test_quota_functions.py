"""사용량 관문은 Edge 함수마다 따로 셈 — 주소 · 서버 작업이 자기 함수 이름의 기록을 쓰는지 (env 이름 · 기본값은 같음)

처리 함수는 가짜로 바꿔 받은 관문만 봄. 바깥 호출 0.
"""

import asyncio
from datetime import UTC, datetime

import pytest

from app import jobs
from app.talk.quota import DEFAULT_QUOTA, QuotaGate, function_log, quota_from_env
from tests.conftest import bearer

SECRET = "sb_secret_test_value"


def test_함수마다_따로_세고_같은_이름은_같은_기록():
    assert function_log("voice-turn") is function_log("voice-turn")
    assert function_log("voice-turn") is not function_log("voice-commit")
    turn = QuotaGate(DEFAULT_QUOTA, function_log("voice-turn"))

    async def go() -> None:
        for _ in range(DEFAULT_QUOTA["rpm"]):
            assert (await turn.acquire())["ok"]
            turn.release()
        assert (await turn.acquire())["scope"] == "RPM"
        for name in ("voice-commit", "weekly-summary", "alarm-briefing", "alarm-briefing-device"):
            assert (await QuotaGate(DEFAULT_QUOTA, function_log(name)).check(1))["ok"], name

    asyncio.run(go())


def test_동시_요청_수도_함수마다():
    limits = quota_from_env({"AI_LIMIT_CONCURRENCY": "1"}.get)

    async def go() -> None:
        assert (await QuotaGate(limits, function_log("voice-turn")).acquire())["ok"]
        assert (await QuotaGate(limits, function_log("voice-turn")).acquire())["scope"] == "CONCURRENCY"
        assert (await QuotaGate(limits, function_log("weekly-summary")).acquire())["ok"]

    asyncio.run(go())


@pytest.mark.parametrize(
    ("path", "router", "handler", "key", "function"),
    [
        ("/fn/voice-turn", "voice_turn", "handle_voice_turn", "quota", "voice-turn"),
        ("/fn/voice-commit", "voice_commit", "handle_voice_commit", "quota", "voice-commit"),
        ("/fn/weekly-summary", "weekly_summary", "handle_weekly_summary", "gate", "weekly-summary"),
    ],
)
def test_주소는_자기_함수의_기록을_씀(make_client, signer, monkeypatch, path, router, handler, key, function):
    seen: list = []

    async def fake(deps, _body):
        seen.append(deps[key])
        return {}

    monkeypatch.setattr(f"app.routers.{router}.{handler}", fake)
    monkeypatch.setattr("app.shared.auth.create_user_client", lambda _a: object())
    for name in ("create_user_client", "create_service_client"):
        monkeypatch.setattr(f"app.routers.{router}.{name}", lambda *_a: object(), raising=False)
    response = make_client().post(path, json={}, headers=bearer(signer.token()))
    assert response.status_code == 200, response.text
    assert seen[0]._log is function_log(function)


def test_voice_commit_서비스_키_길도_같은_기록(make_client, monkeypatch):
    seen: list = []

    def fake_start(deps, _wait_until):
        seen.append(deps["quota"])
        return {"accepted": True, "run_id": "r"}

    monkeypatch.setattr("app.routers.voice_commit.start_auto_commit", fake_start)
    monkeypatch.setattr("app.routers.voice_commit.create_service_client", lambda: object())
    client = make_client(supabase_secret_key=SECRET)
    response = client.post("/fn/voice-commit", headers={"apikey": SECRET})
    assert response.status_code == 202, response.text
    assert seen[0]._log is function_log("voice-commit")


def test_서버_작업_voice_commit도_같은_이름의_기록(monkeypatch):
    seen: list = []

    async def fake_run(_db, _now, *, llm, quota, io_user_ids):
        seen.append(quota)
        return {"pending": 0, "waiting": 0, "done": [], "errors": [], "left": 0}

    monkeypatch.setattr(jobs, "run_voice_commit", fake_run)
    monkeypatch.setattr(jobs, "create_service_client", lambda: object())
    monkeypatch.setattr(jobs, "scheduler_gateway", lambda: object())
    monkeypatch.setattr(jobs, "get_settings", lambda: type("S", (), {"ai_log_io_ids": []})())
    monkeypatch.setattr(jobs.runtime, "run", asyncio.run)
    jobs.voice_commit_server(None, datetime.now(UTC))
    assert seen[0]._log is function_log("voice-commit")
