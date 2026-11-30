"""POST /fn/alarm-briefing · /fn/alarm-briefing-device · /fn/group-status-device — 인증 · 본문 · 응답 모양 · 요청 시간 예산

DB는 FakeDb(클라이언트 만드는 함수를 바꿔 끼움), Gemini는 가짜(대본 = 가짜 LlmClient, 음성 = MockTransport). 바깥 호출 0.
"""

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from app.ai.gateway import LlmGateway
from app.core.safety import config as safety_config
from app.core.safety.middleware import budget_seconds
from app.main import create_app
from app.shared.briefing_device import device_token_hash
from app.shared.js import to_iso
from app.talk import quota
from tests.conftest import USER_ID, bearer, make_settings
from tests.fake_db import FakeDb

from .briefing_support import FakeGemini

DEVICE_TOKEN = "bdk_" + "a" * 43
PAST = "2025-01-14"  # 지난 날 — Gemini를 미루지 않음(알람 날 4시 뒤)


class World:
    def __init__(self, fake, monkeypatch, *, key: str | None = "test-key") -> None:
        self.db = FakeDb()
        self.user_clients: list[str] = []
        self.gemini = FakeGemini()
        db = self.db

        def user_client(authorization: str):
            self.user_clients.append(authorization)
            return db

        monkeypatch.setattr("app.shared.auth.create_user_client", user_client)
        for router in ("alarm_briefing", "alarm_briefing_device", "group_status_device"):
            monkeypatch.setattr(f"app.routers.{router}.create_service_client", lambda: db)

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "generativelanguage.googleapis.com":
                assert request.headers["x-goog-api-key"] == "test-key"
                return self.gemini.handler(request)
            return fake.handler(request)

        self.app = create_app(make_settings(gemini_api_key=key), transport=httpx.MockTransport(handler))
        self.reserves = 0

        def reserve(_args):
            self.reserves += 1
            return f"call-{self.reserves}"

        db.rpc_handlers["reserve_alarm_tts"] = reserve
        db.rows("profiles").append({"user_id": USER_ID, "timezone": "Asia/Seoul", "alarm_voice_prefs": None})
        appointment = db.new_id()
        db.rows("appointments").append(
            {
                "appointment_id": appointment,
                "creator_id": USER_ID,
                "title": "팀플 발표",
                "appointment_at": f"{PAST}T01:00:00+00:00",
                "importance": "HIGH",
                "exception_kind": None,
            }
        )
        self.participant = db.new_id()
        db.rows("appointment_participants").append(
            {
                "participant_id": self.participant,
                "appointment_id": appointment,
                "user_id": USER_ID,
                "prepare_minutes": 30,
                "est_travel_minutes": 20,
                "departed_at": None,
                "arrived_at": None,
                # FakeDb는 왼쪽 임베드를 흉내 안 내서 줄에 같이 담음
                "appointments": {
                    "title": "팀플 발표",
                    "appointment_at": f"{PAST}T01:00:00+00:00",
                    "importance": "HIGH",
                },
            }
        )
        self.wake = self.alarm("WAKE")
        self.depart = self.alarm("DEPARTURE")
        db.rows("briefing_devices").append(
            {
                "user_id": USER_ID,
                "device_id": "22222222-2222-4222-8222-222222222222",
                "token_hash": device_token_hash(DEVICE_TOKEN),
                "expires_at": to_iso(datetime.now(UTC) + timedelta(days=1)),
            }
        )

    def alarm(self, kind: str) -> str:
        alarm_id = self.db.new_id()
        self.db.rows("alarms").append(
            {
                "alarm_id": alarm_id,
                "user_id": USER_ID,
                "alarm_type": kind,
                "scheduled_at": f"{PAST}T07:30:00+09:00",
                "is_enabled": True,
                "participant_id": self.participant,
                "voice_tone": None,
                "intensity": "NORMAL",
                "intensity_source": "AUTO",
            }
        )
        return alarm_id


@pytest.fixture
def world(fake, monkeypatch):
    w = World(fake, monkeypatch)
    with TestClient(w.app, raise_server_exceptions=False) as client:
        w.app.state.llm = LlmGateway(w.gemini)
        w.client = client
        yield w


def device(token: str = DEVICE_TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def error(response) -> tuple[int, str, str]:
    body = response.json()["error"]
    return response.status_code, body["code"], body["message"]


def test_요청_시간_예산은_앱과_폰의_대기보다_짧게():
    assert budget_seconds("/fn/alarm-briefing") == 85.0
    assert budget_seconds("/fn/alarm-briefing-device") == 85.0
    assert budget_seconds("/fn/group-status-device") == 14.0
    assert safety_config.REQUEST_BUDGETS["/fn/group-status-device"] < 15


def test_앱_길은_로그인_토큰_브리핑과_음성(world, signer):
    assert error(world.client.post("/fn/alarm-briefing", json={})) == (
        401,
        "AUTH_REQUIRED",
        "로그인이 필요해요",
    )
    assert error(world.client.post("/fn/alarm-briefing", json={}, headers=device()))[:2] == (
        401,
        "AUTH_REQUIRED",
    )
    headers = bearer(signer.token())
    for content in (b"", b"not json", b"[1]", b"5", b'{"alarm_id": 1}', b'{"alarm_id": NaN}'):
        response = world.client.post("/fn/alarm-briefing", content=content, headers=headers)
        assert error(response) == (400, "VALIDATION_FAILED", "alarm_id가 필요해요"), content
    # 본문이 null이면 Edge는 500 (원본 그대로)
    assert error(world.client.post("/fn/alarm-briefing", content=b"null", headers=headers))[:2] == (
        500,
        "INTERNAL",
    )

    response = world.client.post(
        "/fn/alarm-briefing", json={"alarm_id": world.wake, "have": []}, headers=headers
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert list(body) == ["enabled", "rule", "clips", "audio", "gemini", "script", "levels", "refresh_at"]
    assert body["script"] == "MADE" and body["gemini"] == "MADE" and body["refresh_at"] is None
    assert body["levels"] == {"3": "MADE", "4": "MADE"} and [a["level"] for a in body["audio"]] == [4, 3]
    assert [c["level"] for c in body["clips"]] == [1, 2, 3, 4]
    assert body["clips"][0] == {
        **body["clips"][0],
        "pitch": 1,
        "rate": 1,
        "voiceIndex": 0,
    }
    assert '"pitch":1,"rate":1,' in response.text  # JSON.stringify처럼 1.0이 아니라 1
    assert world.user_clients and all(a.startswith("Bearer ") for a in world.user_clients)
    # 음성 두 번 = 예약 두 번 · AV 줄 갱신, 대본 호출은 AW 한 줄
    assert world.reserves == 2 and len(world.gemini.tts) == 2
    assert [r["point"] for r in world.db.rows("ai_calls")] == ["AW"]

    response = world.client.post("/fn/alarm-briefing", json={"alarm_id": world.depart}, headers=headers)
    assert error(response) == (404, "NOT_FOUND", "기상 · 출발 알람이 없어요")


def test_기기_길은_기기_키_기상만(world, signer):
    url = "/fn/alarm-briefing-device"
    assert error(world.client.post(url, json={})) == (401, "AUTH_REQUIRED", "기기 키가 필요해요")
    assert error(world.client.post(url, json={}, headers=bearer(signer.token())))[:2] == (
        401,
        "AUTH_REQUIRED",
    )
    unknown = device("bdk_" + "b" * 43)
    assert error(world.client.post(url, json={}, headers=unknown)) == (
        401,
        "AUTH_REQUIRED",
        "기기 키가 만료됐어요",
    )
    response = world.client.post(url, json={"alarm_id": world.wake}, headers=device())
    assert response.status_code == 200, response.text
    assert response.json()["script"] == "MADE"
    assert error(world.client.post(url, json={"alarm_id": world.depart}, headers=device()))[0] == 404
    assert world.user_clients == []
    assert world.db.rows("briefing_devices")[0]["last_used_at"]


def test_Gemini_키가_없으면_음성은_NOT_CONFIGURED_대본도(fake, monkeypatch):
    w = World(fake, monkeypatch, key=None)
    with TestClient(w.app, raise_server_exceptions=False) as client:
        response = client.post("/fn/alarm-briefing-device", json={"alarm_id": w.wake}, headers=device())
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["gemini"] == "NOT_CONFIGURED" and body["script"] == "NOT_CONFIGURED"
    assert body["audio"] == [] and w.reserves == 0 and w.gemini.tts == []


def test_그룹_상태_문장_서명_음성(world):
    url = "/fn/group-status-device"
    world.db.rpc_handlers["group_wake_for_device"] = lambda args: [
        {
            "group_id": "g1",
            "group_name": "캡스톤",
            "nickname": "수연",
            "is_me": False,
            "wake_status": "SCHEDULED",
        }
    ]
    assert error(world.client.post(url, json={"level": 3})) == (401, "AUTH_REQUIRED", "기기 키가 필요해요")
    assert error(world.client.post(url, content=b"", headers=device())) == (
        400,
        "VALIDATION_FAILED",
        "요청 본문(JSON)이 비어 있어요",
    )
    assert (
        error(world.client.post(url, content=b"x", headers=device()))[2] == "요청 본문이 JSON 형식이 아니에요"
    )

    first = world.client.post(url, json={"level": 3}, headers=device()).json()
    assert first["text"] == "캡스톤 그룹에서 수연님은 취침 중이에요."
    assert first["level"] == 3 and first["audio"] == {"mime": "audio/wav", "data": "UklGRg=="}
    assert first["token"].split(".")[0].isdigit() and len(first["token"].split(".")[1]) == 64
    assert world.db.rpc_calls[0] == {"name": "group_wake_for_device", "args": {"p_user_id": USER_ID}}
    assert '"voice":"Gacrux"' in world.gemini.tts[0]

    again = world.client.post(
        url, json={"level": 4, "text": first["text"], "token": first["token"]}, headers=device()
    )
    assert again.status_code == 200 and again.json()["audio"] is not None
    assert [c["name"] for c in world.db.rpc_calls].count("group_wake_for_device") == 1
    wrong = world.client.post(
        url, json={"level": 4, "text": "다른 글", "token": first["token"]}, headers=device()
    )
    assert error(wrong) == (400, "VALIDATION_FAILED", "이 서버가 만든 안내 문장이 아니에요")
    assert len(world.gemini.tts) == 2


def test_그룹_상태_TTS가_실패하면_글만(world):
    world.db.rpc_handlers["group_wake_for_device"] = lambda args: [
        {
            "group_id": "g1",
            "group_name": "캡스톤",
            "nickname": "수연",
            "is_me": False,
            "wake_status": "SCHEDULED",
        }
    ]
    world.gemini.tts_ok = False
    response = world.client.post("/fn/group-status-device", json={"level": 4}, headers=device())
    assert response.status_code == 200
    assert response.json()["audio"] is None and response.json()["text"]
    assert len(world.gemini.tts) == 1  # 다시 안 부름


GROUP_ROW = {
    "group_id": "g1",
    "group_name": "캡스톤",
    "nickname": "수연",
    "is_me": False,
    "wake_status": "SCHEDULED",
}


def one_request_per_user(monkeypatch) -> None:
    """앱을 만들기 전에 부를 것 — 사용자당 한도를 1건으로"""
    monkeypatch.setattr(safety_config, "USER_REQUESTS_PER_MINUTE", 1)
    monkeypatch.setattr(safety_config, "USER_REQUEST_BURST", 1)


@pytest.mark.parametrize(
    ("url", "body"),
    [
        ("/fn/alarm-briefing-device", {"alarm_id": "00000000-0000-4000-8000-000000000000"}),
        ("/fn/group-status-device", {"level": 3}),
    ],
)
def test_기기_길도_사용자당_분당_한도_429(fake, monkeypatch, url, body):
    one_request_per_user(monkeypatch)
    w = World(fake, monkeypatch)
    w.db.rpc_handlers["group_wake_for_device"] = lambda args: [GROUP_ROW]
    with TestClient(w.app, raise_server_exceptions=False) as client:
        # 틀린 기기 키는 안 셈
        assert client.post(url, json=body, headers=device("bdk_" + "b" * 43)).status_code == 401
        assert client.post(url, json=body, headers=device()).status_code != 429
        done = (len(w.db.rpc_calls), len(w.gemini.tts), w.gemini.script)
        blocked = client.post(url, json=body, headers=device())
    assert error(blocked) == (429, "RATE_LIMITED", "요청이 몰려 있어요. 잠시 후 다시 시도해 주세요")
    assert 1 <= int(blocked.headers["retry-after"]) <= 60
    assert (len(w.db.rpc_calls), len(w.gemini.tts), w.gemini.script) == done  # 막힌 요청은 아무것도 안 함


def test_기기_길과_로그인_길은_같은_사용자_통(fake, signer, monkeypatch):
    one_request_per_user(monkeypatch)
    w = World(fake, monkeypatch)
    with TestClient(w.app, raise_server_exceptions=False) as client:
        assert client.post("/fn/alarm-briefing", json={}, headers=bearer(signer.token())).status_code == 400
        assert client.post("/fn/alarm-briefing-device", json={}, headers=device()).status_code == 429


@pytest.mark.parametrize("url", ["/fn/alarm-briefing", "/fn/alarm-briefing-device"])
def test_브리핑_본문_상한_10만_자(world, signer, url):
    headers = device() if url.endswith("-device") else bearer(signer.token())
    # 상한까지는 JSON이 아니면 예전처럼 {}
    for content in ("x" * 100_000, '{"pad": "' + "a" * 99_000 + '"}', ""):
        response = world.client.post(url, content=content, headers=headers)
        assert error(response) == (400, "VALIDATION_FAILED", "alarm_id가 필요해요")
    big_json = '{"alarm_id": "' + world.wake + '", "pad": "' + "a" * 100_000 + '"}'
    # 글자 수는 UTF-16 단위 (이모지 하나 = 2)
    for content in ("x" * 100_001, big_json, "\U0001f600" * 50_001):
        response = world.client.post(url, content=content.encode(), headers=headers)
        assert error(response) == (400, "VALIDATION_FAILED", "요청이 너무 커요")
    assert world.gemini.script == 0 and world.reserves == 0


def test_사용량_관문은_앱_길과_기기_길이_따로(world, signer, monkeypatch):
    monkeypatch.setenv("AI_LIMIT_RPM", "1")

    def script_of(url: str, headers: dict[str, str]) -> str:
        world.db.rows("wake_scripts").clear()  # 저장된 대본을 지워 매번 모델 길로
        response = world.client.post(url, json={"alarm_id": world.wake}, headers=headers)
        assert response.status_code == 200, response.text
        return response.json()["script"]

    assert script_of("/fn/alarm-briefing", bearer(signer.token())) == "MADE"
    assert script_of("/fn/alarm-briefing-device", device()) == "MADE"
    assert world.gemini.script == 2
    # 같은 길의 두 번째는 1분 1건에 걸림
    assert script_of("/fn/alarm-briefing", bearer(signer.token())) != "MADE"
    assert script_of("/fn/alarm-briefing-device", device()) != "MADE"
    assert world.gemini.script == 2
    assert {name: len(log.entries) for name, log in quota._function_logs.items()} == {
        "alarm-briefing": 1,
        "alarm-briefing-device": 1,
    }
