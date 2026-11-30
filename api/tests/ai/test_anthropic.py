"""Claude 호출 (app/ai/anthropic.py) — Edge anthropic.ts + llm.ts callLlm. 진짜 Claude는 부르지 않음(MockTransport · 가짜 클라이언트)"""

import asyncio
import json

import httpx
import pytest

from app.ai.anthropic import (
    DEFAULT_MODEL,
    ClaudeClient,
    ClaudeGateway,
    ClaudeUsage,
    anthropic_model,
    build_request,
    claude_from_settings,
    cost_usd,
)
from app.ai.cost import DailyLedger
from app.ai.llm_types import LlmClientError, LlmImage, LlmResponse
from app.core import safety
from app.core.safety import config
from tests.conftest import make_settings

SCHEMA = {
    "type": "object",
    "properties": {"name": {"type": "string", "pattern": "^a"}},
    "required": ["name"],
    "additionalProperties": False,
}
IMAGE = LlmImage("image/png", "QUJD")


def body_of(**over) -> dict:
    return build_request(
        **{
            "model": DEFAULT_MODEL,
            "max_tokens": 100,
            "system": "s",
            "user": "읽어 줘",
            "images": (IMAGE,),
            "schema": SCHEMA,
            "effort": "low",
            "cache_system": False,
            **over,
        }
    )


def test_요청_본문은_llm_ts_buildRequest와_같은_칸_순서():
    body = body_of()
    assert list(body) == ["model", "max_tokens", "system", "messages", "output_config"]
    assert body["system"] == "s"
    assert body["messages"] == [
        {
            "role": "user",
            "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "QUJD"}},
                {"type": "text", "text": "읽어 줘"},
            ],
        }
    ]
    assert body["output_config"] == {
        "effort": "low",
        "format": {
            "type": "json_schema",
            "schema": {
                "type": "object",
                "properties": {"name": {"type": "string", "description": '{pattern: "^a"}'}},
                "required": ["name"],
                "additionalProperties": False,
            },
        },
    }


def test_사진이_없으면_글_하나_system_캐시_표시_thinking():
    body = body_of(images=(), cache_system=True, thinking={"type": "adaptive"})
    assert body["messages"][0]["content"] == "읽어 줘"
    assert body["system"] == [{"type": "text", "text": "s", "cache_control": {"type": "ephemeral"}}]
    assert body["thinking"] == {"type": "adaptive"}
    assert list(body)[-1] == "thinking"


def test_모델_env와_키():
    assert anthropic_model(make_settings()) == "claude-haiku-5-5"
    assert anthropic_model(make_settings(anthropic_model="  ")) == "claude-haiku-5-5"
    assert anthropic_model(make_settings(anthropic_model=" claude-x ")) == "claude-x"
    ledger = DailyLedger()
    assert claude_from_settings(make_settings(), None, ledger) is None
    assert claude_from_settings(make_settings(anthropic_api_key="   "), None, ledger) is None
    assert claude_from_settings(make_settings(anthropic_api_key=" k "), None, ledger).ledger is ledger


def test_단가():
    usage = ClaudeUsage(input_tokens=1500, output_tokens=260, cache_read_tokens=0, cache_write_tokens=0)
    assert cost_usd("claude-haiku-5-5", usage) == pytest.approx(0.00028, abs=1e-12)
    assert cost_usd("claude-haiku-5-5-20261001", usage) == cost_usd("claude-haiku-5-5", usage)
    long = ClaudeUsage(
        input_tokens=90_000, output_tokens=1000, cache_read_tokens=20_000, cache_write_tokens=0
    )
    assert cost_usd("claude-haiku-5-5", long) == pytest.approx(0.045 + 0.001 + 0.0025, abs=1e-12)
    assert cost_usd("claude-opus-5-5", usage) is None


# ───── HTTP ─────


def send(handler, body=None) -> LlmResponse:
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            return await ClaudeClient("sk-test", http).create(body or body_of(), timeout=5)

    return asyncio.run(go())


def answer(data, **over) -> dict:
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-haiku-5-5",
        "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
        "stop_reason": "end_turn",
        "stop_details": None,
        "usage": {
            "input_tokens": 1500,
            "output_tokens": 260,
            "cache_creation_input_tokens": 3,
            "cache_read_input_tokens": 4,
            "output_tokens_details": {"thinking_tokens": 7},
        },
        **over,
    }


def test_머리글과_본문():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=answer({"name": "a"}), headers={"request-id": "req_1"})

    response = send(handler)
    request = seen[0]
    assert request.method == "POST" and str(request.url) == "https://api.anthropic.com/v1/messages"
    assert request.headers["x-api-key"] == "sk-test"
    assert request.headers["anthropic-version"] == "2023-06-01"
    assert request.headers["content-type"] == "application/json"
    assert request.headers["accept"] == "application/json"
    assert "authorization" not in request.headers and "anthropic-beta" not in request.headers
    assert json.loads(request.content) == body_of()
    assert "읽어 줘".encode() in request.content  # JSON.stringify처럼 한글 그대로
    assert response.text == '{"name": "a"}' and response.stop_reason == "end_turn"
    assert response.request_id == "req_1" and response.model == "claude-haiku-5-5"
    assert response.usage == ClaudeUsage(1500, 260, 4, 7, cache_write_tokens=3)


def test_생각_블록은_건너뛰고_글_블록만_이음():
    content = [
        {"type": "thinking", "thinking": "..."},
        {"type": "text", "text": "ab"},
        {"type": "text", "text": "cd"},
    ]
    response = send(lambda _r: httpx.Response(200, json=answer({}, content=content)))
    assert response.text == "abcd" and response.request_id is None


@pytest.mark.parametrize(
    ("status", "error_type", "kind"),
    [
        (400, "invalid_request_error", "bad_request"),
        (400, "billing_error", "billing"),
        (401, "authentication_error", "auth"),
        (403, "permission_error", "permission"),
        (404, "not_found_error", "not_found"),
        (413, "request_too_large", "too_large"),
        (422, None, "unknown"),
        (429, "rate_limit_error", "rate_limit"),
        (429, "overloaded_error", "rate_limit"),
        (500, "api_error", "server"),
        (503, "overloaded_error", "overloaded"),
        (529, None, "overloaded"),
    ],
)
def test_오류_종류(status, error_type, kind):
    body = {"type": "error", "error": {"type": error_type, "message": "boom"}} if error_type else None

    def handler(_request):
        headers = {"request-id": "req_e"}
        if body is None:
            return httpx.Response(status, text="<html>", headers=headers)
        return httpx.Response(status, json=body, headers=headers)

    with pytest.raises(LlmClientError) as error:
        send(handler)
    assert (error.value.kind, error.value.status, error.value.request_id) == (kind, status, "req_e")
    assert error.value.retry_after is None
    assert "sk-test" not in str(error.value)


@pytest.mark.parametrize(
    ("headers", "seconds"),
    [
        ({"retry-after-ms": "1500", "retry-after": "9"}, 1.5),
        ({"retry-after": "2"}, 2),
        ({"retry-after-ms": "abc", "retry-after": "1"}, 1),
        ({"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"}, None),
        ({"retry-after-ms": "-1"}, None),
        ({}, None),
    ],
)
def test_retry_after(headers, seconds):
    with pytest.raises(LlmClientError) as error:
        send(lambda _r: httpx.Response(429, json={}, headers=headers))
    assert error.value.retry_after == seconds


@pytest.mark.parametrize(
    ("raised", "kind"),
    [
        (httpx.ReadTimeout("t"), "timeout"),
        (httpx.ConnectError("c"), "connection"),
        (httpx.RemoteProtocolError("p"), "connection"),
        (httpx.LocalProtocolError("bad header"), "unknown"),
    ],
)
def test_연결_오류(raised, kind):
    def handler(_request):
        raise raised

    with pytest.raises(LlmClientError) as error:
        send(handler)
    assert error.value.kind == kind and error.value.status is None


def test_JSON이_아닌_200은_unknown():
    with pytest.raises(LlmClientError) as error:
        send(lambda _r: httpx.Response(200, text="oops"))
    assert error.value.kind == "unknown"


# ───── 관문 ─────


class FakeClaude:
    """준비한 답(LlmResponse · 오류 · 함수)을 차례로, 받은 본문과 시간 제한을 남김"""

    def __init__(self, *steps) -> None:
        self.steps = list(steps)
        self.seen: list[dict] = []
        self.timeouts: list[float] = []

    async def create(self, body, *, timeout):
        self.seen.append(body)
        self.timeouts.append(timeout)
        step = self.steps.pop(0)
        if callable(step):
            step = step()
        if isinstance(step, BaseException):
            raise step
        return step


def ok(data=None, **over) -> LlmResponse:
    return LlmResponse(
        **{
            "text": json.dumps({"name": "a"} if data is None else data),
            "stop_reason": "end_turn",
            "usage": ClaudeUsage(1500, 260, 0, None, cache_write_tokens=0),
            "model": "claude-haiku-5-5",
            "request_id": "req_ok",
            **over,
        }
    )


def server_error(**over) -> LlmClientError:
    return LlmClientError("server", "fake 5xx", **{"status": 500, **over})


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def run_call(fake, *, ledger=None, clock=None, budget_seconds=None, **over):
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        if clock is not None:
            clock.now += seconds

    ledger = ledger or DailyLedger()
    gateway = ClaudeGateway(fake, ledger=ledger, sleep=sleep, **({"clock": clock} if clock else {}))

    async def go():
        with safety.request_budget(budget_seconds):
            return await gateway.call(
                "TT",
                **{
                    "prompt_id": "TT",
                    "prompt_version": "v1",
                    "model": DEFAULT_MODEL,
                    "system": "s",
                    "user": "u",
                    "images": (IMAGE,),
                    "schema": SCHEMA,
                    "effort": "low",
                    "max_tokens": 3000,
                    "timeout": 25.0,
                    "deadline": 28.0,
                    "cache_system": False,
                    "user_id": "u1",
                    **over,
                },
            )

    return asyncio.run(go()), waits, ledger


def test_성공_기록_칸과_장부():
    fake = FakeClaude(ok())
    result, waits, ledger = run_call(fake)
    assert result.ok and result.data == {"name": "a"} and waits == []
    call = result.call.row()
    assert call == {
        "point": "TT",
        "prompt_id": "TT",
        "prompt_version": "v1",
        "model": "claude-haiku-5-5",
        "ok": True,
        "error_code": None,
        "latency_ms": call["latency_ms"],
        "attempts": 1,
        "input_tokens": 1500,
        "output_tokens": 260,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "thinking_tokens": None,
        "cost_usd": 0.00028,
        "stop_reason": "end_turn",
        "request_id": "req_ok",
        "flags": [],
    }
    assert ledger.spent == pytest.approx(0.00028) and ledger.reserved == pytest.approx(0)
    assert fake.timeouts == [25.0]


def test_모르는_모델은_cost_usd를_비우고_장부에는_넉넉히():
    result, _, ledger = run_call(FakeClaude(ok(model="claude-opus-5-5")), model="claude-opus-5-5")
    assert result.call.cost_usd is None and result.call.flags == []
    assert ledger.spent == pytest.approx((1500 * 10 + 260 * 50) / 1e6)


def test_5xx는_0_5초_뒤_한_번_다시():
    fake = FakeClaude(server_error(), ok())
    result, waits, ledger = run_call(fake)
    assert result.ok and result.call.attempts == 2 and waits == [0.5]
    assert ledger.spent == pytest.approx(0.00028) and ledger.reserved == pytest.approx(0)


def test_두_번_실패하면_UPSTREAM_요청_번호는_마지막_오류():
    fake = FakeClaude(server_error(request_id="r1"), server_error(request_id="r2"))
    result, _, ledger = run_call(fake)
    assert (result.ok, result.code, result.message) == (False, "UPSTREAM", "AI가 지금 답하지 못해요")
    assert result.call.attempts == 2 and result.call.request_id == "r2"
    assert result.call.model == DEFAULT_MODEL and result.call.cost_usd is None
    assert result.call.stop_reason is None and result.call.input_tokens is None
    assert ledger.spent == 0 and ledger.reserved == pytest.approx(0)


@pytest.mark.parametrize(
    ("error", "attempts", "code", "waits"),
    [
        (LlmClientError("rate_limit", "429", status=429), 1, "RATE_LIMITED", []),
        (LlmClientError("rate_limit", "429", status=429, retry_after=2.5), 1, "RATE_LIMITED", []),
        (LlmClientError("rate_limit", "429", status=429, retry_after=1.2), 2, None, [1.2]),
        (LlmClientError("overloaded", "529", status=529, retry_after=60), 2, None, [2.0]),
        (LlmClientError("connection", "ConnectError", retry_after=0.01), 2, None, [0.2]),
        (LlmClientError("timeout", "t"), 1, "TIMEOUT", []),
        (LlmClientError("bad_request", "400", status=400), 1, "BAD_REQUEST", []),
        (LlmClientError("auth", "401", status=401), 1, "AUTH", []),
        (LlmClientError("billing", "400", status=400), 1, "AUTH", []),
        (LlmClientError("too_large", "413", status=413), 1, "BAD_REQUEST", []),
        (RuntimeError("bug"), 1, "UPSTREAM", []),
    ],
)
def test_다시_보내기_규칙(error, attempts, code, waits):
    result, waited, _ = run_call(FakeClaude(error, ok()))
    assert (result.call.attempts, result.code, waited) == (attempts, code, waits)


def test_마감_안에서만_남은_시간으로_다시():
    clock = Clock()

    def slow_error(seconds):
        def step():
            clock.now += seconds
            return server_error()

        return step

    fake = FakeClaude(slow_error(10), ok())
    result, _, _ = run_call(fake, clock=clock)
    assert result.ok and fake.timeouts == [25.0, pytest.approx(28 - 10 - 0.5)]
    assert result.call.latency_ms == 10_500
    # 남은 시간이 3초 미만이면 다시 안 보냄
    fake = FakeClaude(slow_error(24.6), ok())
    result, waits, _ = run_call(fake, clock=clock)
    assert (result.code, result.call.attempts, waits) == ("UPSTREAM", 1, [])


def test_요청_마감이_가까우면_시도_시간이_줄고_다시_안_보냄():
    fake = FakeClaude(server_error(), ok())
    result, waits, _ = run_call(fake, budget_seconds=3.0)
    assert (result.code, result.call.attempts, waits) == ("UPSTREAM", 1, [])
    assert fake.timeouts[0] <= 3.0


def test_답이_안_오면_TIMEOUT_장부에는_입력_어림():
    class Silent:
        async def create(self, body, *, timeout):
            await asyncio.sleep(0.3)
            raise AssertionError("버려진 시도")

    result, _, ledger = run_call(Silent(), timeout=0.05, deadline=None)
    assert (result.code, result.call.attempts) == ("TIMEOUT", 1)
    assert ledger.spent > 0 and ledger.reserved == pytest.approx(0)


@pytest.mark.parametrize(
    ("response", "code"),
    [
        (ok(stop_reason="refusal", refusal_category="cyber"), "REFUSED"),
        (ok(stop_reason="max_tokens"), "TRUNCATED"),
        (ok(stop_reason="model_context_window_exceeded"), "TRUNCATED"),
        (ok(stop_reason="tool_use"), "BAD_OUTPUT"),
        (ok(stop_reason=None), "BAD_OUTPUT"),
        (ok(text="  "), "BAD_OUTPUT"),
        (ok(text="not json"), "BAD_OUTPUT"),
        (ok(text='{"name": NaN}'), "BAD_OUTPUT"),
        (ok(data={"name": "b"}), "BAD_OUTPUT"),
        (ok(data={"name": "a", "extra": 1}), "BAD_OUTPUT"),
    ],
)
def test_이상한_답(response, code):
    result, _, ledger = run_call(FakeClaude(response))
    assert (result.ok, result.code) == (False, code)
    assert result.call.request_id == "req_ok" and result.call.cost_usd == pytest.approx(0.00028)
    assert result.call.stop_reason == response.stop_reason
    assert ledger.spent == pytest.approx(0.00028)


def test_비용_상한이면_안_보내고_기록(monkeypatch):
    monkeypatch.setattr(config, "LLM_DAILY_COST_USD", 0.0)
    fake = FakeClaude()
    result, _, _ = run_call(fake)
    assert (result.code, result.call.attempts, result.call.flags) == ("RATE_LIMITED", 0, ["quota:cost_day"])
    assert fake.seen == []


def test_사용자_하루_횟수(monkeypatch):
    monkeypatch.setattr(config, "LLM_USER_DAILY_CALLS", 1)
    ledger = DailyLedger()
    assert run_call(FakeClaude(ok()), ledger=ledger)[0].ok
    result = run_call(FakeClaude(), ledger=ledger)[0]
    assert result.call.flags == ["quota:user_day"]


def test_차단기가_열리면_안_보냄():
    breaker = safety.registry().breaker(f"llm:{DEFAULT_MODEL}")
    for _ in range(config.BREAKER_MIN_CALLS):
        breaker.record(breaker.allow(), False)
    fake = FakeClaude()
    result, _, ledger = run_call(fake)
    assert (result.code, result.call.attempts, fake.seen) == ("CIRCUIT_OPEN", 0, [])
    assert ledger.spent == 0 and ledger.reserved == pytest.approx(0)


def test_요청_설정_오류는_안_보냄():
    fake = FakeClaude()
    result, _, _ = run_call(fake, user=" ", max_tokens=0)
    assert result.code == "BAD_REQUEST" and result.call.attempts == 0 and fake.seen == []
