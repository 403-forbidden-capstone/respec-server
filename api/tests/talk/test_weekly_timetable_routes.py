"""POST /fn/weekly-summary · /fn/timetable-extract — 인증 · 본문 상한 · 응답 모양 · 모델에 가는 요청 · 요청 시간 예산

DB는 FakeDb(클라이언트 만드는 함수를 바꿔 끼움), Gemini · Claude는 MockTransport. 바깥 호출 0.
"""

import base64
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.safety.middleware import budget_seconds
from app.main import create_app
from app.shared.js import from_ms, to_iso
from app.shared.timetable.extract import MAX_IMAGE_BYTES, MAX_REQUEST_CHARS
from tests.conftest import USER_ID, bearer, make_settings
from tests.fake_db import FakeDb

WEEK = "2026-11-23"
CLASS = {"title": "자료구조", "weekdays": ["월"], "start": "10:00", "end": "11:00", "place": None}


def image(size: int) -> str:
    return base64.b64encode(b"\xff\xd8\xff\xe0" + b"\x07" * (size - 4)).decode()


class World:
    def __init__(self, fake, monkeypatch, **settings) -> None:
        self.db = FakeDb()
        self.gemini: list[httpx.Request] = []
        self.claude: list[httpx.Request] = []
        self.claude_status = 200
        db = self.db
        monkeypatch.setattr("app.shared.auth.create_user_client", lambda _authorization: db)
        for router in ("weekly_summary", "timetable_extract"):
            monkeypatch.setattr(f"app.routers.{router}.create_service_client", lambda: db)

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "generativelanguage.googleapis.com":
                self.gemini.append(request)
                return httpx.Response(
                    200,
                    json={
                        "candidates": [
                            {
                                "content": {"parts": [{"text": '{"summary": "이번 주도 잘 보냈어요."}'}]},
                                "finishReason": "STOP",
                            }
                        ],
                        "usageMetadata": {"promptTokenCount": 200, "candidatesTokenCount": 30},
                        "modelVersion": "gemini-3.5-flash-lite",
                        "responseId": "g1",
                    },
                )
            if request.url.host == "api.anthropic.com":
                self.claude.append(request)
                if self.claude_status != 200:
                    error = {"type": "error", "error": {"type": "api_error", "message": "x"}}
                    return httpx.Response(self.claude_status, json=error, headers={"request-id": "req_err"})
                answer = {"rows": [CLASS], "confidence": "HIGH"}
                return httpx.Response(
                    200,
                    headers={"request-id": "req_tt"},
                    json={
                        "model": "claude-haiku-5-5",
                        "content": [{"type": "text", "text": json.dumps(answer, ensure_ascii=False)}],
                        "stop_reason": "end_turn",
                        "usage": {"input_tokens": 1500, "output_tokens": 60},
                    },
                )
            return fake.handler(request)

        self.app = create_app(
            make_settings(**{"gemini_api_key": "g-key", "anthropic_api_key": "a-key", **settings}),
            transport=httpx.MockTransport(handler),
        )

        def claim(args):
            db.rows("weekly_summaries").append(
                {
                    "user_id": args["p_user_id"],
                    "week_start": args["p_week_start"],
                    "input_hash": None,
                    "summary": None,
                    "day_dates": None,
                    "generated_at": None,
                    "claimed_until": to_iso(from_ms(4_000_000_000_000)),
                }
            )
            return True

        db.rpc_handlers["claim_weekly_summary"] = claim
        db.rows("daily_journals").append(
            {
                "user_id": USER_ID,
                "record_date": "2026-11-24",
                "ai_summary": "화요일 일기",
                "edited_summary": None,
                "is_edited": False,
            }
        )


@pytest.fixture
def make_world(fake, monkeypatch):
    opened: list[TestClient] = []

    def make(**settings) -> World:
        world = World(fake, monkeypatch, **settings)
        client = TestClient(world.app, raise_server_exceptions=False)
        client.__enter__()
        opened.append(client)
        world.client = client
        return world

    yield make
    for client in opened:
        client.__exit__(None, None, None)


def error(response) -> tuple[int, str, str]:
    body = response.json()["error"]
    return response.status_code, body["code"], body["message"]


def test_요청_시간_예산은_앱의_대기보다_짧게():
    assert budget_seconds("/fn/weekly-summary") == 19.0  # 앱 20초
    assert budget_seconds("/fn/timetable-extract") == 33.0  # 앱 35초, 모델 마감 28초


@pytest.mark.parametrize("path", ["/fn/weekly-summary", "/fn/timetable-extract"])
def test_토큰이_없으면_본문보다_먼저_401(make_world, path):
    world = make_world()
    assert error(world.client.post(path, content=b"not json"))[:2] == (401, "AUTH_REQUIRED")
    assert world.db.calls == []


@pytest.mark.parametrize("path", ["/fn/weekly-summary", "/fn/timetable-extract"])
def test_본문_오류와_GET(make_world, signer, path):
    world = make_world()
    headers = bearer(signer.token())
    assert error(world.client.post(path, content=b"", headers=headers)) == (
        400,
        "VALIDATION_FAILED",
        "요청 본문(JSON)이 비어 있어요",
    )
    assert (
        error(world.client.post(path, content=b"{", headers=headers))[2] == "요청 본문이 JSON 형식이 아니에요"
    )
    assert (
        error(world.client.post(path, content=b"[]", headers=headers))[2] == "요청 본문은 JSON 객체여야 해요"
    )
    assert error(world.client.get(path, headers=headers)) == (405, "METHOD_NOT_ALLOWED", "POST만 받아요")


def test_주간_요약(make_world, signer):
    world = make_world()
    response = world.client.post(
        "/fn/weekly-summary", json={"week_start": WEEK}, headers=bearer(signer.token())
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body == {
        "week_start": WEEK,
        "week_end": "2026-11-29",
        "dates": ["2026-11-24"],
        "summary": "이번 주도 잘 보냈어요.",
        "generated_at": body["generated_at"],
        "stale": False,
    }
    assert len(world.gemini) == 1 and world.claude == []
    request = world.gemini[0]
    assert request.url.path.endswith("/models/gemini-3.5-flash-lite:generateContent")
    sent = json.loads(request.content)
    assert sent["generationConfig"]["maxOutputTokens"] == 1024
    assert sent["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "low"}
    call = world.db.rows("ai_calls")[0]
    assert (call["point"], call["user_id"], call["io"], call["request_id"]) == ("WS", USER_ID, None, "g1")


def test_주간_요약은_본문_상한_10만_자(make_world, signer):
    world = make_world()
    big = json.dumps({"week_start": WEEK, "pad": "a" * 100_000})
    response = world.client.post("/fn/weekly-summary", content=big, headers=bearer(signer.token()))
    assert error(response) == (400, "VALIDATION_FAILED", "요청이 너무 커요")


def test_주간_요약_Gemini_키가_없으면_503(make_world, signer):
    world = make_world(gemini_api_key=None)
    response = world.client.post(
        "/fn/weekly-summary", json={"week_start": WEEK}, headers=bearer(signer.token())
    )
    assert error(response) == (503, "NOT_CONFIGURED", "AI가 아직 준비되지 않았어요")
    assert world.gemini == []


def test_시간표_가장_큰_사진도_받음(make_world, signer):
    world = make_world()
    payload = {"media_type": "image/jpeg", "image_base64": image(MAX_IMAGE_BYTES)}
    response = world.client.post("/fn/timetable-extract", json=payload, headers=bearer(signer.token()))
    assert response.status_code == 200, response.text
    assert response.json() == {"rows": [CLASS], "confidence": "HIGH", "left_today": 9}
    assert len(world.claude) == 1 and world.gemini == []
    request = world.claude[0]
    assert request.headers["x-api-key"] == "a-key" and request.headers["anthropic-version"] == "2023-06-01"
    sent = json.loads(request.content)
    assert sent["model"] == "claude-haiku-5-5"
    assert sent["messages"][0]["content"][0]["source"]["data"] == payload["image_base64"]
    call = world.db.rows("ai_calls")[0]
    assert (call["point"], call["io"], call["request_id"], call["cost_usd"]) == (
        "TT",
        None,
        "req_tt",
        0.00018,
    )


def test_시간표_ANTHROPIC_MODEL(make_world, signer):
    world = make_world(anthropic_model=" claude-other ")
    payload = {"media_type": "image/jpeg", "image_base64": image(300)}
    assert (
        world.client.post("/fn/timetable-extract", json=payload, headers=bearer(signer.token())).status_code
        == 200
    )
    assert json.loads(world.claude[0].content)["model"] == "claude-other"


def test_시간표_본문_상한(make_world, signer):
    world = make_world()
    body = "x" * (MAX_REQUEST_CHARS + 1)
    response = world.client.post("/fn/timetable-extract", content=body, headers=bearer(signer.token()))
    assert error(response) == (400, "VALIDATION_FAILED", "요청이 너무 커요")
    assert world.db.calls == []


def test_시간표_키가_없으면_503(make_world, signer):
    world = make_world(anthropic_api_key=None)
    payload = {"media_type": "image/jpeg", "image_base64": image(300)}
    response = world.client.post("/fn/timetable-extract", json=payload, headers=bearer(signer.token()))
    assert error(response) == (503, "NOT_CONFIGURED", "AI가 아직 준비되지 않았어요")
    assert world.claude == [] and world.db.rows("ai_calls") == []


def test_시간표_Claude_오류는_502(make_world, signer):
    world = make_world()
    world.claude_status = 400
    payload = {"media_type": "image/jpeg", "image_base64": image(300)}
    response = world.client.post("/fn/timetable-extract", json=payload, headers=bearer(signer.token()))
    assert response.status_code == 502
    assert response.json() == {
        "error": {
            "code": "LLM_UNAVAILABLE",
            "message": "AI 요청을 처리하지 못했어요",
            "details": {"code": "BAD_REQUEST", "requestId": "req_err"},
        }
    }
    call = world.db.rows("ai_calls")[0]
    assert (call["error_code"], call["attempts"], call["request_id"]) == ("BAD_REQUEST", 1, "req_err")
