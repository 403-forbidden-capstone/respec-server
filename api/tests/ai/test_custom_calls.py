"""지점 설정 밖의 호출 — gateway.call_custom(llm.ts callLlm: 기상 대본 등) · call_direct(TTS) · talk.session.record_calls. 가짜 클라이언트 · 가짜 DB만"""

import asyncio
import json
from datetime import UTC, datetime

import pytest

from app.ai.cost import DailyLedger
from app.ai.gateway import LlmGateway
from app.ai.llm_types import LlmClientError, LlmResponse, Usage
from app.core import safety
from app.core.safety import config
from app.talk.quota import QuotaGate, QuotaLog

MODEL = config.LLM_PRIMARY_MODEL
NOW = datetime(2026, 11, 29, 3, 0, tzinfo=UTC)
SCHEMA = {
    "type": "object",
    "properties": {"reply": {"type": "string", "maxLength": 10}},
    "required": ["reply"],
    "additionalProperties": False,
}


def run(coro):
    return asyncio.run(coro)


def open_breaker(name: str) -> None:
    breaker = safety.registry().breaker(name)
    while not breaker.is_open():
        breaker.record(breaker.allow(), False)


def answer(data=None, *, text: str | None = None, stop: str = "end_turn"):
    return LlmResponse(
        text=json.dumps({"reply": "네"} if data is None else data, ensure_ascii=False)
        if text is None
        else text,
        stop_reason=stop,
        usage=Usage(input_tokens=900, output_tokens=600, cache_read_tokens=0, thinking_tokens=0),
        model=MODEL,
        request_id="req_c",
    )


class Fake:
    def __init__(self, *steps) -> None:
        self.steps = list(steps)
        self.requests: list = []
        self.timeouts: list[float] = []

    async def create(self, request, *, timeout):
        self.requests.append(request)
        self.timeouts.append(timeout)
        assert self.steps, "준비한 답이 없음"
        step = self.steps.pop(0)
        if step == "hang":
            await asyncio.sleep(30)
        if isinstance(step, BaseException):
            raise step
        return step


def gateway(client, **kwargs) -> tuple[LlmGateway, list[float]]:
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    kwargs.setdefault("ledger", DailyLedger(now=lambda: NOW))
    return LlmGateway(client, sleep=sleep, **kwargs), waits


async def custom(gw: LlmGateway, **kwargs):
    args = {
        "prompt_id": "WAKE_SCRIPT",
        "prompt_version": "v1",
        "system": "s",
        "user": '{\n  "a": 1\n}',
        "schema": SCHEMA,
        "effort": "low",
        "max_tokens": 4096,
        "timeout": 5.0,
        "user_id": "user-1",
    }
    return await gw.call_custom("AW", **{**args, **kwargs})


def test_성공_보내는_글은_그대로_기록_칸이_채워지고_비용이_장부에():
    client = Fake(answer())
    gw, _ = gateway(client)
    result = run(custom(gw))
    assert result.ok and result.data == {"reply": "네"}
    call = result.call
    assert (call.point, call.prompt_id, call.prompt_version, call.model) == ("AW", "WAKE_SCRIPT", "v1", MODEL)
    assert (call.ok, call.attempts, call.input_tokens, call.output_tokens, call.stop_reason) == (
        True,
        1,
        900,
        600,
        "end_turn",
    )
    assert call.cost_usd > 0 and call.request_id == "req_c" and call.flags == []
    request = client.requests[0]
    assert (request.user, request.system, request.effort, request.max_tokens) == (
        '{\n  "a": 1\n}',
        "s",
        "low",
        4096,
    )
    assert request.schema["properties"]["reply"]["description"] == "{maxLength: 10}"
    assert client.timeouts == [5.0]
    assert gw.ledger.spent == pytest.approx(call.cost_usd)
    assert gw.ledger.reserved == 0


@pytest.mark.parametrize(
    ("step", "code"),
    [
        (answer(text="{"), "BAD_OUTPUT"),
        (answer({"reply": "열 글자를 훌쩍 넘는 아주 긴 답"}), "BAD_OUTPUT"),
        (answer(stop="max_tokens"), "TRUNCATED"),
        (answer(stop="refusal"), "REFUSED"),
        (LlmClientError("bad_request", "400", status=400), "BAD_REQUEST"),
        (LlmClientError("rate_limit", "429", status=429), "RATE_LIMITED"),
        (LlmClientError("timeout", "느림"), "TIMEOUT"),
    ],
)
def test_실패는_한_번만_값으로_대체_모델_없음(step, code):
    client = Fake(step)
    gw, waits = gateway(client)
    result = run(custom(gw))
    assert (result.ok, result.code) == (False, code)
    assert len(client.requests) == 1 and waits == []
    assert result.call.model == MODEL and result.call.ok is False and result.call.error_code == code


@pytest.mark.parametrize(
    ("error", "wait"),
    [
        (LlmClientError("server", "500", status=500), 0.5),
        (LlmClientError("connection", "끊김"), 0.5),
        (LlmClientError("overloaded", "503", status=503, retry_after=30.0), 2.0),
        (LlmClientError("rate_limit", "429", status=429, retry_after=0.01), 0.2),
    ],
)
def test_5xx_연결_끊김_짧은_429는_한_번_더(error, wait):
    client = Fake(error, answer())
    gw, waits = gateway(client)
    result = run(custom(gw))
    assert result.ok and result.call.attempts == 2 and waits == [wait]
    assert gw.ledger.reserved == 0


def test_두_번_다_실패하면_두_번째_오류():
    client = Fake(
        LlmClientError("server", "500", status=500), LlmClientError("overloaded", "503", status=503)
    )
    gw, _ = gateway(client)
    result = run(custom(gw))
    assert (result.code, result.call.attempts) == ("UPSTREAM", 2)
    assert "overloaded 503" in result.reason


def test_429를_오래_기다리라면_다시_안_함():
    client = Fake(LlmClientError("rate_limit", "429", status=429, retry_after=17.0))
    gw, _ = gateway(client)
    assert run(custom(gw)).call.attempts == 1


def test_관문이_막으면_보내지_않고_RATE_LIMITED_attempts_0_flags_quota():
    log = QuotaLog()
    log.entries.extend({"at": log.now(), "tokens": 0} for _ in range(8))
    gate = QuotaGate({"rpm": 8, "tpm": 0, "rpd": 0, "concurrency": 0}, log)
    client = Fake()
    gw, _ = gateway(client)
    result = run(custom(gw, gate=gate))
    assert (result.code, result.call.attempts, result.call.flags) == ("RATE_LIMITED", 0, ["quota:RPM"])
    assert client.requests == [] and "60초" in result.reason
    assert gw.ledger.reserved == 0 and gw.ledger.spent == 0


def test_보낼_때마다_관문_자리_잡기와_놓기_다시_보낼_때_막히면_앞_오류():
    events: list[str] = []

    class Gate:
        def __init__(self, allow: int) -> None:
            self.allow = allow

        async def acquire(self):
            events.append("a")
            self.allow -= 1
            return {"ok": True} if self.allow >= 0 else {"ok": False, "scope": "RPM", "retryAfterS": 60}

        def release(self) -> None:
            events.append("r")

    gw, _ = gateway(Fake(LlmClientError("server", "500", status=500), answer()))
    assert run(custom(gw, gate=Gate(2))).ok
    assert events == ["a", "r", "a", "r"]
    events.clear()
    gw, _ = gateway(Fake(LlmClientError("server", "500", status=500)))
    result = run(custom(gw, gate=Gate(1)))
    assert (result.code, result.call.attempts, result.call.flags) == ("UPSTREAM", 1, [])
    assert events == ["a", "r", "a"]


def test_키가_없으면_NOT_CONFIGURED_빈_user는_BAD_REQUEST():
    gw, _ = gateway(None)
    assert run(custom(gw)).code == "NOT_CONFIGURED"
    client = Fake()
    gw, _ = gateway(client)
    assert run(custom(gw, user="  ")).code == "BAD_REQUEST"
    assert client.requests == []


def test_비용_상한이면_안_보냄(monkeypatch):
    monkeypatch.setattr(config, "LLM_DAILY_COST_USD", 0.0)
    client = Fake()
    gw, _ = gateway(client)
    result = run(custom(gw))
    assert (result.code, result.call.flags, client.requests) == ("RATE_LIMITED", ["quota:cost_day"], [])


def test_시간_초과는_다시_안_하고_차단기가_열리면_안_보냄(monkeypatch):
    gw, _ = gateway(Fake("hang"))
    result = run(custom(gw, timeout=0.02))
    assert (result.code, result.call.attempts) == ("TIMEOUT", 1)
    open_breaker(f"llm:{MODEL}")
    client = Fake()
    gw, _ = gateway(client)
    assert run(custom(gw)).code == "CIRCUIT_OPEN"
    assert client.requests == []


def test_직접_호출_성공은_어림값을_장부에_실패는_LlmClientError():
    gw, _ = gateway(None)

    async def ok(_seconds):
        return "audio"

    assert run(gw.call_direct("tts", ok, user_id="u", timeout=1.0, input_chars=100)) == "audio"
    spent = gw.ledger.spent
    assert spent > 0 and gw.ledger.reserved == 0

    async def refused(_seconds):
        raise LlmClientError("rate_limit", "429", status=429)

    with pytest.raises(LlmClientError) as caught:
        run(gw.call_direct("tts", refused, user_id="u", timeout=1.0, input_chars=100))
    assert caught.value.kind == "rate_limit"
    assert gw.ledger.spent == pytest.approx(spent) and gw.ledger.reserved == 0

    async def hang(_seconds):
        await asyncio.sleep(30)

    with pytest.raises(LlmClientError) as caught:
        run(gw.call_direct("tts", hang, user_id="u", timeout=0.02, input_chars=100))
    assert caught.value.kind == "timeout"
    assert spent < gw.ledger.spent < spent * 2  # 답을 못 받으면 입력 어림만


def test_직접_호출_상한_차단기는_보내지_않음(monkeypatch):
    sent = []

    async def send(_seconds):
        sent.append(1)

    open_breaker("llm:tts")
    gw, _ = gateway(None)
    with pytest.raises(LlmClientError) as caught:
        run(gw.call_direct("tts", send, user_id="u", timeout=1.0, input_chars=1))
    assert caught.value.kind == "overloaded"
    monkeypatch.setattr(config, "LLM_DAILY_COST_USD", 0.0)
    with pytest.raises(LlmClientError) as caught:
        run(gw.call_direct("other", send, user_id="u", timeout=1.0, input_chars=1))
    assert caught.value.kind == "rate_limit"
    assert sent == [] and gw.ledger.reserved == 0
