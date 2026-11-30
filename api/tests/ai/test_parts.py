"""비용 · 장부 · ai_calls 쓰기 · Gemini 클라이언트(가짜 네트워크) · 조립 · /ops/summary의 llm_gateway"""

import asyncio
import json
from datetime import UTC, date, datetime
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from app.ai import records, setup
from app.ai.cost import DailyLedger, cost_usd, estimate_usd, price_of
from app.ai.gemini import BASE_URL, GeminiClient
from app.ai.llm_types import AiCallRecord, LlmClientError, LlmImage, LlmRequest, Usage
from app.ai.records import record_call, spent_since
from app.core.safety import config
from app.main import create_app
from tests.conftest import make_settings

KEY = "gm-test-key-never-print"


def run(coro):
    return asyncio.run(coro)


def request(model: str = "gemini-3.5-flash-lite", **kwargs) -> LlmRequest:
    base = {"max_tokens": 1000, "system": "가" * 100, "user": "나" * 100, "schema": {}, "effort": "low"}
    return LlmRequest(model, **{**base, **kwargs})


# --- 비용 ---


def test_단가와_비용():
    today = date(2026, 11, 29)
    usage = Usage(input_tokens=1000, output_tokens=500, cache_read_tokens=200)
    assert cost_usd("gemini-3.5-flash-lite", usage, today) == pytest.approx(
        (1000 * 0.30 + 200 * 0.03 + 500 * 2.50) / 1e6
    )
    assert price_of("gemini-3.8-flash", date(2026, 12, 31)).input == 0.75
    assert price_of("gemini-3.8-flash-001", date(2027, 1, 1)).input == 1.50
    assert cost_usd("모르는-모델", usage, today) is None
    assert cost_usd("gemini-3.5-flash-lite", None, today) is None


def test_예약_어림은_입력_더하기_출력_상한_모르는_모델은_비싼_단가():
    today = date(2026, 11, 29)
    full, sent = estimate_usd(request(), today)
    assert sent == pytest.approx(100 * 0.30 / 1e6) and full == pytest.approx(sent + 1000 * 2.50 / 1e6)
    unknown = estimate_usd(request("새-모델"), today)
    assert unknown[0] == pytest.approx((100 * 0.75 + 1000 * 3.75) / 1e6)
    with_image = estimate_usd(request(images=(LlmImage("image/png", "x"),)), today)
    assert with_image[1] > sent


def test_장부는_오늘_DB_합을_한_번_읽고_한국_날짜가_바뀌면_비움():
    now = [datetime(2026, 11, 29, 3, 0, tzinfo=UTC)]
    asked: list[datetime] = []

    async def load(since):
        asked.append(since)
        return 0.5

    ledger = DailyLedger(load_spent=load, now=lambda: now[0])

    async def go():
        assert await ledger.start("a", 0.1) is None
        assert await ledger.start("a", 0.1) is None

    run(go())
    assert asked == [datetime(2026, 11, 28, 15, 0, tzinfo=UTC)]  # 11-29 00:00 KST
    snap = ledger.snapshot()
    assert (snap["day"], snap["spent_usd"], snap["reserved_usd"], snap["users"], snap["includes_db"]) == (
        "2026-11-29",
        0.5,
        0.2,
        1,
        True,
    )
    now[0] = datetime(2026, 11, 29, 15, 0, tzinfo=UTC)  # 11-30 00:00 KST
    snap = ledger.snapshot()
    assert (snap["day"], snap["spent_usd"], snap["reserved_usd"], snap["users"]) == ("2026-11-30", 0, 0, 0)


def test_장부는_DB를_못_읽으면_메모리_값으로_가고_1분_뒤_다시():
    clock = [100.0]
    tries = []

    async def load(_since):
        tries.append(clock[0])
        if len(tries) == 1:
            raise RuntimeError("down")
        return 0.7

    ledger = DailyLedger(load_spent=load, clock=lambda: clock[0])

    async def go():
        assert await ledger.start("a", 0.1) is None
        clock[0] = 130.0
        assert await ledger.start("a", 0.1) is None
        clock[0] = 161.0
        assert await ledger.start("a", 0.1) is None

    run(go())
    assert tries == [100.0, 161.0] and ledger.spent == pytest.approx(0.7)


def test_재시작_직후_동시에_와도_오늘_비용을_읽은_뒤_상한을_봄():
    async def slow(_since):
        await asyncio.sleep(0.02)
        return 5.0

    ledger = DailyLedger(load_spent=slow)

    async def go():
        return await asyncio.gather(*(ledger.start(f"u{i}", 0.001) for i in range(5)))

    assert run(go()) == ["cost_day"] * 5


def test_장부가_기억하는_사용자_수는_상한(monkeypatch):
    monkeypatch.setattr(config, "LLM_MAX_USERS", 3)
    ledger = DailyLedger()

    async def go():
        for i in range(10):
            await ledger.start(f"u{i}", 0.0)

    run(go())
    assert ledger.snapshot()["users"] == 3


# --- ai_calls ---


class FakeDb:
    def __init__(self, data=None, error=None) -> None:
        self.result = SimpleNamespace(data=data, error=error)
        self.log: list = []

    def __getattr__(self, name):
        def step(*args, **_kwargs):
            self.log.append((name, args))
            return self

        return step

    def __await__(self):
        async def done():
            return self.result

        return done().__await__()


def record(**kwargs) -> AiCallRecord:
    return AiCallRecord("T1", "T1", "v1.7", "gemini-3.5-flash-lite", **kwargs)


def test_ai_calls_한_줄():
    db = FakeDb()
    ok = run(
        record_call(record(ok=True, cost_usd=0.0012345678), user_id="u", session_id="s", io={"a": 1}, db=db)
    )
    assert ok
    (table, insert) = db.log
    assert table == ("from_", ("ai_calls",))
    row = insert[1][0]
    assert set(row) == {
        "point",
        "prompt_id",
        "prompt_version",
        "model",
        "ok",
        "error_code",
        "latency_ms",
        "attempts",
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "thinking_tokens",
        "cost_usd",
        "stop_reason",
        "request_id",
        "flags",
        "user_id",
        "session_id",
        "io",
    }
    assert (row["cost_usd"], row["user_id"], row["session_id"], row["io"]) == (0.001235, "u", "s", {"a": 1})


def test_ai_calls_쓰기_실패는_거짓(caplog):
    db = FakeDb(error={"code": "23503", "message": "비밀 자세한 글"})
    assert run(record_call(record(), user_id="u", db=db)) is False
    assert "23503" in caplog.text and "비밀 자세한 글" not in caplog.text


def test_오늘_비용은_비용_시각_칸만_읽음():
    db = FakeDb(data=[{"cost_usd": 0.1}, {"cost_usd": "0.25"}, {"cost_usd": None}])
    assert run(spent_since(datetime(2026, 11, 28, 15, 0, tzinfo=UTC), db=db)) == pytest.approx(0.35)
    selected = [args for name, args in db.log if name == "select"]
    assert selected == [("cost_usd, created_at",)]
    with pytest.raises(RuntimeError):
        run(spent_since(datetime(2026, 11, 28, tzinfo=UTC), db=FakeDb(error={"code": "x"})))


def test_오늘_비용은_1000줄_넘어도_이어_읽음(monkeypatch, fake):
    monkeypatch.setattr(records, "PAGE_ROWS", 2)
    rows = [{"cost_usd": 0.1, "created_at": f"2026-11-29T00:00:0{i}.5+00:00"} for i in range(5)]
    asked: list[list[str]] = []

    def pages(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/rest/v1/ai_calls"):
            return fake.handler(request)
        filters = request.url.params.get_list("created_at")
        asked.append(filters)
        after = next((f[3:] for f in filters if f.startswith("gt.")), "")
        assert request.url.params["order"] == "created_at.asc" and request.url.params["limit"] == "2"
        return httpx.Response(200, json=[r for r in rows if r["created_at"] > after][:2])

    with TestClient(create_app(make_settings(), transport=httpx.MockTransport(pages))) as client:
        total = client.portal.call(spent_since, datetime(2026, 11, 28, 15, 0, tzinfo=UTC))
    assert total == pytest.approx(0.5) and len(asked) == 3
    assert asked[0] == ["gte.2026-11-28T15:00:00.000Z"] and asked[1][1] == f"gt.{rows[1]['created_at']}"


# --- Gemini 클라이언트 ---


def gemini(handler):
    seen: list[httpx.Request] = []

    def wrapped(sent: httpx.Request) -> httpx.Response:
        seen.append(sent)
        return handler(sent)

    async def create(llm_request=None):
        async with httpx.AsyncClient(transport=httpx.MockTransport(wrapped)) as http:
            return await GeminiClient(KEY, http).create(llm_request or request(), timeout=1.0)

    return create, seen


def test_gemini_요청_주소와_키_머리글():
    body = {
        "candidates": [{"content": {"parts": [{"text": "{}"}]}, "finishReason": "STOP"}],
        "responseId": "r1",
    }
    create, seen = gemini(lambda _: httpx.Response(200, json=body))
    response = run(create())
    assert (response.text, response.stop_reason, response.request_id) == ("{}", "end_turn", "r1")
    (sent,) = seen
    assert str(sent.url) == f"{BASE_URL}/gemini-3.5-flash-lite:generateContent"
    assert sent.headers["x-goog-api-key"] == KEY and KEY not in str(sent.url)
    assert json.loads(sent.content)["generationConfig"]["maxOutputTokens"] == 1000


def test_gemini_짝_없는_서러게이트는_이스케이프해_보냄():
    body = {"candidates": [{"content": {"parts": [{"text": "{}"}]}, "finishReason": "STOP"}]}
    create, seen = gemini(lambda _: httpx.Response(200, json=body))
    run(create(request(user="그리고 \ud83d")))
    (sent,) = seen
    assert b"\\ud83d" in sent.content  # ?로 바꾸지 않음 (Edge의 JSON.stringify와 같음)
    assert json.loads(sent.content)["contents"][0]["parts"][0]["text"] == "그리고 \ud83d"


@pytest.mark.parametrize(
    ("response", "kind", "retry_after"),
    [
        (
            httpx.Response(429, json={"error": {"message": "quota", "details": [{"retryDelay": "1.5s"}]}}),
            "rate_limit",
            1.5,
        ),
        (httpx.Response(400, json={"error": {"message": "API key not valid"}}), "auth", None),
        (httpx.Response(400, json={"error": {"message": "bad field"}}), "bad_request", None),
        (httpx.Response(503, text="<html>"), "overloaded", None),
        (httpx.Response(500, headers={"retry-after": "3"}, json=[]), "server", 3.0),
        (httpx.Response(500, headers={"retry-after": "Wed, 21 Oct"}), "server", None),
        (httpx.Response(200, text="not json"), "unknown", None),
    ],
)
def test_gemini_오류_종류(response, kind, retry_after):
    create, _ = gemini(lambda _: response)
    with pytest.raises(LlmClientError) as caught:
        run(create())
    assert (caught.value.kind, caught.value.retry_after) == (kind, retry_after)
    assert KEY not in str(caught.value)


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (httpx.ConnectError("x"), "connection"),
        (httpx.ReadTimeout("x"), "timeout"),
        (httpx.RemoteProtocolError("x"), "connection"),
    ],
)
def test_gemini_연결_문제(error, kind):
    def boom(_):
        raise error

    create, _ = gemini(boom)
    with pytest.raises(LlmClientError) as caught:
        run(create())
    assert caught.value.kind == kind


@pytest.mark.parametrize("model", ["../x", "a/b", "m?key=1", ""])
def test_이상한_모델_이름은_보내지_않음(model):
    create, seen = gemini(lambda _: httpx.Response(200))
    with pytest.raises(LlmClientError) as caught:
        run(create(request(model)))
    assert caught.value.kind == "bad_request" and seen == []


# --- 조립 · 운영 요약 ---


def test_키가_없거나_비면_클라이언트_없음():
    async def go():
        async with httpx.AsyncClient() as http:
            assert setup.create_gateway(make_settings(), http).client is None
            assert setup.create_gateway(make_settings(gemini_api_key="   "), http).client is None

    run(go())


def test_모델_env와_DB_열쇠():
    async def go():
        async with httpx.AsyncClient() as http:
            gw = setup.create_gateway(
                make_settings(gemini_api_key=KEY, gemini_text_model=" a ", gemini_fallback_model="a"), http
            )
            assert isinstance(gw.client, GeminiClient)
            assert (gw.models.primary, gw.models.fallback) == ("a", None) and gw.recorder is record_call
            plain = setup.create_gateway(make_settings(supabase_secret_key=None), http)
            assert (plain.models.primary, plain.models.fallback) == (
                config.LLM_PRIMARY_MODEL,
                config.LLM_FALLBACK_MODEL,
            )
            assert plain.recorder is None

    run(go())


def test_summary에_모델과_오늘_비용_합계만(monkeypatch, make_client):
    monkeypatch.setenv("OPS_KEY", "k" * 40)
    client = make_client(gemini_api_key=KEY)
    response = client.get("/ops/summary", headers={"X-Ops-Key": "k" * 40})
    body = response.json()["llm_gateway"]
    assert (body["configured"], body["primary"], body["fallback"]) == (
        True,
        config.LLM_PRIMARY_MODEL,
        config.LLM_FALLBACK_MODEL,
    )
    assert body["budget"]["cap_usd"] == 1.0 and body["budget"]["spent_usd"] == 0
    assert KEY not in response.text
