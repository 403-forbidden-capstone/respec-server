"""Gemini TTS · TTS 한도 — Edge ai/tts.test.ts · tts-quota.test.ts의 흐름 시험. 가짜 네트워크(MockTransport) · 가짜 DB만 (실호출 0)"""

import asyncio
import json

import httpx
import pytest

from app.ai.gateway import LlmGateway
from app.ai.llm_types import LlmClientError
from app.talk.tts import create_tts, tts_from_settings
from app.talk.tts_quota import TTS_LIMITS, db_tts_quota
from tests.conftest import make_settings
from tests.fake_db import FakeDb

REQ = {"model": "gemini-3.8-flash-tts", "text": "일어나!!", "voice": "Kore", "style": "panicked shouting"}


def run(coro):
    return asyncio.run(coro)


async def call(handler, req=REQ, timeout_ms: int = 30_000):
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        return await create_tts("k", http, timeout_ms, llm=LlmGateway(None), user_id="u")(req)


def test_성공_요청_모양과_머리글():
    seen: list[httpx.Request] = []

    def ok(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={"steps": [{"type": "model_output", "content": [{"type": "audio", "data": "UklGRg=="}]}]},
        )

    assert run(call(ok)) == {"mime": "audio/wav", "data": "UklGRg=="}
    [request] = seen
    assert request.method == "POST" and request.url.path.endswith("/v1beta/interactions")
    assert request.headers["x-goog-api-key"] == "k" and request.headers["content-type"] == "application/json"
    assert json.loads(request.content) == {
        "model": "gemini-3.8-flash-tts",
        "input": [
            {
                "type": "user_input",
                "content": [
                    {
                        "type": "text",
                        "text": "일어나!!",
                        "annotations": [{"type": "speech_metadata", "style": "panicked shouting"}],
                    }
                ],
            }
        ],
        "response_format": {"type": "audio"},
        "generation_config": {"speech_config": [{"voice": "Kore"}]},
    }


@pytest.mark.parametrize(
    ("response", "kind"),
    [
        (httpx.Response(503, text="busy"), "overloaded"),
        (httpx.Response(429, text="quota"), "rate_limit"),
        (httpx.Response(400, text="API key not valid"), "auth"),
        (httpx.Response(200, json={}), "unknown"),
    ],
)
def test_HTTP_오류_음성_없음은_LlmClientError_한_번만(response, kind):
    sent = []

    def handler(_request):
        sent.append(1)
        return response

    with pytest.raises(LlmClientError) as caught:
        run(call(handler))
    assert caught.value.kind == kind and len(sent) == 1


@pytest.mark.parametrize(
    ("error", "kind"),
    [(httpx.ConnectError("x"), "connection"), (httpx.ReadTimeout("x"), "timeout")],
)
def test_연결_실패와_시간_초과(error, kind):
    def handler(_request):
        raise error

    with pytest.raises(LlmClientError) as caught:
        run(call(handler))
    assert caught.value.kind == kind


def test_시간_제한_안에_답이_없으면_timeout():
    async def handler(_request):
        await asyncio.sleep(30)
        return httpx.Response(200)

    with pytest.raises(LlmClientError) as caught:
        run(call(handler, timeout_ms=20))
    assert caught.value.kind == "timeout"


def test_키가_없으면_None():
    gw = LlmGateway(None)

    async def go(**settings):
        async with httpx.AsyncClient() as http:
            return tts_from_settings(make_settings(**settings), http, gw, "u")

    assert run(go()) is None
    assert run(go(gemini_api_key="  ")) is None
    assert run(go(gemini_api_key=" key ")) is not None


def test_한도_예약은_DB_함수로_일_10_분_2_사용자_10():
    assert TTS_LIMITS == {"projectPerDay": 10, "projectPerMinute": 2, "userPerDay": 10}
    db = FakeDb()
    db.rpc_handlers["reserve_alarm_tts"] = lambda _args: "c-1"
    assert run(db_tts_quota(db, "me")["reserve"]("gemini-3.8-flash-tts")) == "c-1"
    assert db.rpc_calls == [
        {
            "name": "reserve_alarm_tts",
            "args": {
                "p_user_id": "me",
                "p_model": "gemini-3.8-flash-tts",
                "p_day_limit": 10,
                "p_minute_limit": 2,
                "p_user_day_limit": 10,
            },
        }
    ]


def test_한도_초과_DB_오류면_None():
    db = FakeDb()
    db.rpc_handlers["reserve_alarm_tts"] = lambda _args: None
    assert run(db_tts_quota(db, "me")["reserve"]("m")) is None
    assert run(db_tts_quota(FakeDb(), "me")["reserve"]("m")) is None  # 함수 없음 = DB 오류


def test_끝나면_예약한_AV_줄만_결과로_고침():
    db = FakeDb()
    db.rows("ai_calls").extend(
        [{"call_id": "c-1", "point": "AV", "ok": None}, {"call_id": "c-1", "point": "T1", "ok": None}]
    )
    run(db_tts_quota(db, "me")["finish"]("c-1", {"ok": False, "errorCode": "rate_limit", "latencyMs": 12.4}))
    av, other = db.rows("ai_calls")
    assert av == {
        "call_id": "c-1",
        "point": "AV",
        "ok": False,
        "error_code": "rate_limit",
        "latency_ms": 12,
        "attempts": 1,
    }
    assert other == {"call_id": "c-1", "point": "T1", "ok": None}
    db.fail_on.append({"table": "ai_calls", "op": "update"})
    run(db_tts_quota(db, "me")["finish"]("c-1", {"ok": True, "errorCode": None, "latencyMs": -3}))
