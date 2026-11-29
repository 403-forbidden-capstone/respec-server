"""LLM 관문 — 가짜 클라이언트만 (Gemini 실호출 · 네트워크 · 비용 0)

응답은 본 레포의 녹화 응답, 기다림 길이(헤징 · 시간 제한 · 턴)는 시험에서 아주 짧게 바꿔 씀.
"""

import asyncio
import json
import time
from datetime import UTC, datetime

import pytest

from app.ai.cost import DailyLedger
from app.ai.gateway import STRAY_FIXED_FLAG, STRAY_FLAG, LlmGateway
from app.ai.llm_types import FAIL_MESSAGES, LlmClientError, LlmImage, LlmResponse, Usage
from app.ai.points import POINT_IDS, POINTS
from app.ai.prompts import bundled_prompt
from app.ai.render import RenderError, template_vars
from app.core import safety
from app.core.safety import budget, config

from .recorded import recorded_answer

PRIMARY = config.LLM_PRIMARY_MODEL
FALLBACK = config.LLM_FALLBACK_MODEL
NOW = datetime(2026, 11, 29, 3, 0, tzinfo=UTC)
T1_OK = {"reply": "네, 알겠어요.", "acts": [], "end": False}
T3_OK = {"tags": ["OVERSLEPT"]}


def run(coro):
    return asyncio.run(coro)


def answer(data=T3_OK, *, text: str | None = None, stop: str = "end_turn", model: str | None = None):
    return LlmResponse(
        text=json.dumps(data, ensure_ascii=False) if text is None else text,
        stop_reason=stop,
        usage=Usage(input_tokens=1000, output_tokens=100, cache_read_tokens=0, thinking_tokens=20),
        model=model,
        request_id="req_1",
    )


def server_error():
    return LlmClientError("server", "500 boom", status=500)


class FakeLlm:
    """모델마다 준비한 것을 차례로 (마지막 것은 계속). "hang"은 안 돌아옴, (초, 것)은 늦게"""

    def __init__(self, primary=(), fallback=()) -> None:
        self.steps = {PRIMARY: list(primary), FALLBACK: list(fallback)}
        self.calls: list = []
        self.timeouts: list[float] = []
        self.cancelled: list[str] = []

    @property
    def models(self) -> list[str]:
        return [request.model for request in self.calls]

    async def create(self, request, *, timeout):
        self.calls.append(request)
        self.timeouts.append(timeout)
        queue = self.steps[request.model]
        assert queue, f"준비 안 된 모델 호출: {request.model}"
        step = queue.pop(0) if len(queue) > 1 else queue[0]
        try:
            if step == "hang":
                await asyncio.sleep(30)
            if isinstance(step, tuple):
                await asyncio.sleep(step[0])
                step = step[1]
        except asyncio.CancelledError:
            self.cancelled.append(request.model)
            raise
        if isinstance(step, BaseException):
            raise step
        return step


class Records(list):
    async def __call__(self, record, **extra):
        self.append((record, extra))


def gateway(client, **kwargs) -> LlmGateway:
    kwargs.setdefault("ledger", DailyLedger(now=lambda: NOW))
    return LlmGateway(client, **kwargs)


def variables(point: str) -> dict:
    return {name: "샘플" for name in template_vars(bundled_prompt(point).user)}


async def ask(gw: LlmGateway, point: str = "T3", user: str = "user-1", **kwargs):
    return await gw.call_point(point, variables(point), user_id=user, **kwargs)


@pytest.fixture
def quick_hedge(monkeypatch):
    monkeypatch.setattr(config, "LLM_HEDGE_AFTER_SECONDS", 0.02)


def short_timeout(monkeypatch, point: str, seconds: float) -> None:
    monkeypatch.setitem(config.LLM_POINT_TIMEOUTS, point, seconds)


# --- 정상 길 ---


@pytest.mark.parametrize("point", POINT_IDS)
def test_녹화_응답_지점마다_성공하고_기록_칸이_채워짐(point):
    data, expect = recorded_answer(point)
    client = FakeLlm(primary=[answer(data, model=PRIMARY)])
    records = Records()
    result = run(
        gateway(client, recorder=records).call_point(
            point,
            variables(point),
            user_id="user-1",
            session_id="session-1",
            record_io=lambda r: {"ok": r.ok},
        )
    )
    assert result.ok, (result.code, result.reason)
    assert result.data == expect
    prompt = bundled_prompt(point)
    call = result.call
    assert (call.point, call.prompt_id, call.prompt_version) == (point, prompt.id, prompt.version)
    assert (call.model, call.ok, call.error_code, call.attempts, call.flags) == (PRIMARY, True, None, 1, [])
    assert (call.input_tokens, call.output_tokens, call.thinking_tokens) == (1000, 100, 20)
    assert call.cost_usd == pytest.approx((1000 * 0.30 + 100 * 2.50) / 1e6)
    assert (call.stop_reason, call.request_id) == ("end_turn", "req_1")
    (request,) = client.calls
    spec = POINTS[point]
    assert (request.model, request.max_tokens, request.effort) == (PRIMARY, spec.max_tokens, spec.effort)
    assert request.system == prompt.system and "{{" not in request.user
    assert records == [(call, {"user_id": "user-1", "session_id": "session-1", "io": {"ok": True}})]


def test_사진은_요청에_실리고_예약_어림에_들어감():
    data, _ = recorded_answer("E4")
    client = FakeLlm(primary=[answer(data)])
    image = LlmImage("image/png", "QUJD")
    assert run(ask(gateway(client), "E4", images=(image,))).ok
    assert client.calls[0].images == (image,)


def test_키가_없으면_보내지_않고_안내_문구():
    records = Records()
    result = run(ask(gateway(None, recorder=records)))
    assert (result.ok, result.code, result.message) == (
        False,
        "NOT_CONFIGURED",
        FAIL_MESSAGES["NOT_CONFIGURED"],
    )
    assert result.call.attempts == 0 and result.call.cost_usd is None
    assert len(records) == 1


def test_기록_실패는_답을_버리지_않음():
    async def broken(_record, **_extra):
        raise RuntimeError("db")

    assert run(ask(gateway(FakeLlm(primary=[answer()]), recorder=broken))).ok


def test_템플릿_변수가_빠지면_코드_버그라_던짐():
    client = FakeLlm(primary=[answer()])
    with pytest.raises(RenderError):
        run(gateway(client).call_point("T1", {}, user_id="u"))
    assert client.calls == []


# --- 다시 하기 · 대체 모델 ---


@pytest.mark.parametrize(
    "error", [server_error(), LlmClientError("overloaded", "503"), LlmClientError("connection", "끊김")]
)
def test_5xx_연결_끊김은_같은_모델로_한_번_더(error):
    client = FakeLlm(primary=[error, answer()])
    result = run(ask(gateway(client)))
    assert result.ok and client.models == [PRIMARY, PRIMARY]
    assert result.call.attempts == 2 and result.call.flags == []


def test_429가_오래_기다리라면_같은_모델은_건너뛰고_대체_모델():
    limited = LlmClientError("rate_limit", "429", status=429, retry_after=17)
    client = FakeLlm(primary=[limited], fallback=[answer(model=FALLBACK)])
    result = run(ask(gateway(client)))
    assert result.ok and client.models == [PRIMARY, FALLBACK]
    assert (result.call.model, result.call.flags) == (FALLBACK, ["fallback"])
    assert safety.registry().snapshot()["fallbacks"] == {"llm_model": 1}


@pytest.mark.parametrize(("retry_after", "primary_calls"), [(None, 1), (1.0, 2), (3.0, 1)])
def test_429는_2초_안에_다시_하라고_할_때만_같은_모델로(retry_after, primary_calls):
    limited = LlmClientError("rate_limit", "429", status=429, retry_after=retry_after)
    client = FakeLlm(primary=[limited], fallback=[answer(model=FALLBACK)])
    assert run(ask(gateway(client))).ok
    assert client.models == [PRIMARY] * primary_calls + [FALLBACK]


@pytest.mark.parametrize(
    ("error", "billed"),
    [
        (LlmClientError("rate_limit", "429", status=429), False),
        (LlmClientError("server", "500", status=500), False),
        (LlmClientError("auth", "401", status=401), False),
        (LlmClientError("timeout", "느림"), True),
        (LlmClientError("connection", "끊김"), True),
    ],
)
def test_오류_상태로_온_답은_장부에_안_셈_결과를_모르면_입력만큼(error, billed):
    gw = gateway(FakeLlm(primary=[error], fallback=[error]))
    assert not run(ask(gw)).ok
    assert (gw.ledger.spent > 0) is billed and gw.ledger.reserved == pytest.approx(0)


def test_대체도_실패하면_처음_실패를_답하고_까닭에_둘_다():
    client = FakeLlm(
        primary=[LlmClientError("timeout", "느림")],
        fallback=[LlmClientError("not_found", "no model", status=404)],
    )
    result = run(ask(gateway(client)))
    assert (result.code, result.call.model, result.call.attempts) == ("TIMEOUT", PRIMARY, 2)
    assert "BAD_REQUEST" in result.reason and "no model" in result.reason


def test_실패_까닭이_로그에_남음(caplog):
    client = FakeLlm(primary=[LlmClientError("auth", "API key not valid", status=400)])
    assert run(ask(gateway(client))).code == "AUTH"
    assert "API key not valid" in caplog.text


def test_모델_답의_못_쓰는_글자는_바꾸고_받음():
    client = FakeLlm(primary=[answer(text='{"reply": "좋아요 \\ud83d\\u0000!", "acts": [], "end": false}')])
    result = run(ask(gateway(client), "T1"))
    assert result.ok, result.reason
    assert result.data["reply"] == "좋아요 \ufffd!"
    result.data["reply"].encode("utf-8")


def test_단가표에_없는_모델도_상한에_셈():
    from app.ai.gateway import Models

    class Any_(FakeLlm):
        async def create(self, request, *, timeout):
            self.calls.append(request)
            return answer(model="gemini-flash-latest")

    gw = gateway(Any_(), models=Models("gemini-flash-latest", None))
    result = run(ask(gw))
    expected = (1000 * 0.75 + 100 * 3.75) / 1e6
    assert result.call.cost_usd == pytest.approx(expected) and result.call.flags == ["price_unknown"]
    assert gw.ledger.spent == pytest.approx(expected)


def test_기록이_요청의_시간_예산을_끄지_않음():
    async def writes(_record, **_extra):
        budget.mark_write()  # DB 쓰기가 하는 일

    async def go():
        with safety.request_budget(5.0):
            await ask(gateway(FakeLlm(primary=[answer()]), recorder=writes))
            return budget.remaining()

    assert run(go()) is not None


def test_시간_초과는_같은_모델로_다시_안_하고_대체_모델(monkeypatch):
    short_timeout(monkeypatch, "T3", 0.03)
    client = FakeLlm(primary=["hang"], fallback=[answer()])
    result = run(ask(gateway(client)))
    assert result.ok and client.models == [PRIMARY, FALLBACK]


def test_클라이언트가_낸_시간_초과도_같음():
    client = FakeLlm(
        primary=[LlmClientError("timeout", "느림")], fallback=[LlmClientError("timeout", "느림")]
    )
    result = run(ask(gateway(client)))
    assert (result.code, result.message) == ("TIMEOUT", FAIL_MESSAGES["TIMEOUT"])
    assert client.models == [PRIMARY, FALLBACK] and result.call.attempts == 2


def test_둘_다_실패하면_정해진_안내_문구():
    client = FakeLlm(primary=[server_error()], fallback=[server_error()])
    gw = gateway(client)
    result = run(ask(gw))
    assert (result.ok, result.code, result.message) == (False, "UPSTREAM", FAIL_MESSAGES["UPSTREAM"])
    assert client.models == [PRIMARY, PRIMARY, FALLBACK] and result.call.attempts == 3
    assert result.call.error_code == "UPSTREAM" and "샘플" not in (result.reason or "")
    assert safety.registry().snapshot()["fallbacks"] == {"llm_model": 1, "llm_guide": 1}
    assert gw.ledger.reserved == pytest.approx(0)


@pytest.mark.parametrize(
    ("kind", "code"), [("bad_request", "BAD_REQUEST"), ("auth", "AUTH"), ("not_found", "BAD_REQUEST")]
)
def test_우리_요청_설정_문제는_다시도_대체도_안_함(kind, code):
    client = FakeLlm(primary=[LlmClientError(kind, "x", status=400)])
    result = run(ask(gateway(client)))
    assert (result.code, client.models) == (code, [PRIMARY])


def test_거절은_대체하지_않음():
    client = FakeLlm(primary=[answer(text="", stop="refusal")])
    result = run(ask(gateway(client)))
    assert (result.code, client.models) == ("REFUSED", [PRIMARY])


@pytest.mark.parametrize(
    "bad",
    [
        answer(text="", stop="max_tokens"),
        answer(text="{안 닫힘"),
        answer(text='{"tags": NaN}'),
        answer({"tags": ["없는 값"]}),
        answer(text="  "),
        answer(stop="OTHER"),
    ],
)
def test_이상한_답은_대체_모델로(bad):
    client = FakeLlm(primary=[bad], fallback=[answer()])
    result = run(ask(gateway(client)))
    assert result.ok and client.models == [PRIMARY, FALLBACK]
    # 두 요청의 비용을 모두 셈
    assert result.call.cost_usd == pytest.approx(
        (1000 * 0.30 + 100 * 2.50) / 1e6 + (1000 * 0.75 + 100 * 3.75) / 1e6
    )


def test_대체_모델이_없으면_한_번으로_끝():
    from app.ai.gateway import Models

    client = FakeLlm(primary=[LlmClientError("timeout", "느림")])
    result = run(ask(gateway(client, models=Models(PRIMARY, None))))
    assert (result.code, client.models) == ("TIMEOUT", [PRIMARY])


# --- 외국 글자 ---

STRAY = {"reply": "알겠어요 привет", "acts": [], "end": False}


def test_대화_지점의_외국_글자는_같은_모델로_다시_만듦():
    client = FakeLlm(primary=[answer(STRAY), answer(T1_OK)])
    result = run(ask(gateway(client), "T1"))
    assert result.ok and client.models == [PRIMARY, PRIMARY]
    assert result.call.flags == [STRAY_FLAG]


def test_다시_만들어도_섞이면_BAD_OUTPUT():
    client = FakeLlm(primary=[answer(STRAY)])
    result = run(ask(gateway(client), "T1"))
    assert (result.code, client.models) == ("BAD_OUTPUT", [PRIMARY, PRIMARY])


def test_밤_정리_지점의_외국_글자는_대체_모델로():
    data, _ = recorded_answer("T4")
    broken = json.loads(json.dumps(data))
    key = next(k for k, v in broken.items() if isinstance(v, str) and v)
    broken[key] = broken[key] + " привет"
    client = FakeLlm(primary=[answer(broken)], fallback=[answer(data)])
    result = run(ask(gateway(client), "T4"))
    assert result.ok, (result.code, result.reason)
    assert client.models == [PRIMARY, FALLBACK] and STRAY_FLAG in result.call.flags


def test_끼인_글자를_고치면_다시_안_보냄():
    client = FakeLlm(primary=[answer({"reply": "캡ス톤 발표네요", "acts": [], "end": False})])
    values = variables("T1")
    values["transcript"] = "사용자: 캡스톤 발표 있어"
    result = run(gateway(client).call_point("T1", values, user_id="u"))
    assert result.ok and result.data["reply"] == "캡스톤 발표네요"
    assert result.call.flags == [STRAY_FIXED_FLAG] and len(client.calls) == 1


# --- 헤징 (대화 지점) ---


def test_4초_안에_답이_없으면_대체_모델로_하나_더_보내_먼저_온_답(quick_hedge):
    client = FakeLlm(primary=["hang"], fallback=[answer(T1_OK, model=FALLBACK)])
    gw = gateway(client)
    result = run(ask(gw, "T1"))
    assert result.ok and client.models == [PRIMARY, FALLBACK]
    assert client.cancelled == [PRIMARY]  # 진 쪽은 취소
    assert result.call.flags == ["hedge", "hedge_win", "fallback"]
    assert (result.call.model, result.call.attempts) == (FALLBACK, 2)
    # 장부: 이긴 답의 실제 비용 + 취소한 요청의 입력 어림, 예약은 남지 않음
    assert gw.ledger.spent > result.call.cost_usd and gw.ledger.reserved == pytest.approx(0)


def test_헤징_뒤_처음_모델이_먼저_오면_그_답(quick_hedge):
    client = FakeLlm(primary=[(0.05, answer(T1_OK, model=PRIMARY))], fallback=["hang"])
    result = run(ask(gateway(client), "T1"))
    assert result.ok and result.call.model == PRIMARY and result.call.flags == ["hedge"]
    assert client.cancelled == [FALLBACK]


def test_먼저_온_것이_실패면_남은_쪽을_기다림(quick_hedge):
    client = FakeLlm(
        primary=[(0.05, LlmClientError("bad_request", "x"))], fallback=[(0.1, answer(T1_OK, model=FALLBACK))]
    )
    result = run(ask(gateway(client), "T1"))
    assert result.ok and result.call.model == FALLBACK


def test_헤징_둘_다_실패면_더_보내지_않음(quick_hedge):
    client = FakeLlm(primary=[(0.05, server_error())], fallback=[server_error()])
    result = run(ask(gateway(client), "T1"))
    assert result.code == "UPSTREAM" and client.models.count(FALLBACK) == 1


def test_빨리_답하면_헤징_없음(quick_hedge):
    client = FakeLlm(primary=[answer(T1_OK)])
    result = run(ask(gateway(client), "T1"))
    assert result.ok and client.models == [PRIMARY] and result.call.flags == []


def test_대화가_아닌_지점은_헤징_없음(quick_hedge):
    data, _ = recorded_answer("T4")
    client = FakeLlm(primary=[(0.06, answer(data))])
    assert run(ask(gateway(client), "T4")).ok
    assert client.models == [PRIMARY]


def test_비용_상한에_자리가_없으면_헤징을_안_보냄(quick_hedge, monkeypatch):
    monkeypatch.setattr(config, "LLM_DAILY_COST_USD", 0.012)
    client = FakeLlm(primary=[(0.06, answer(T1_OK))])
    result = run(ask(gateway(client), "T1"))
    assert result.ok and client.models == [PRIMARY]
    assert result.call.flags == ["quota:cost_day"]


def test_동시_수에_자리가_없으면_헤징을_안_보냄(quick_hedge, monkeypatch):
    monkeypatch.setitem(config.LIMITS, "llm", 1)
    client = FakeLlm(primary=[(0.06, answer(T1_OK))])
    result = run(ask(gateway(client), "T1"))
    assert result.ok and client.models == [PRIMARY] and result.call.flags == []


def test_부르는_쪽이_취소하면_두_요청_모두_끊고_예약을_돌려놓음(quick_hedge):
    client = FakeLlm(primary=["hang"], fallback=["hang"])
    gw = gateway(client)

    async def cancel_midway():
        task = asyncio.create_task(ask(gw, "T1"))
        await asyncio.sleep(0.08)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(cancel_midway())
    assert sorted(client.cancelled) == sorted([PRIMARY, FALLBACK])
    assert gw.ledger.reserved == pytest.approx(0)
    assert safety.registry().limiter("llm").active == 0


def test_늘_무응답인_처음_모델은_차단기가_열려_바로_대체(quick_hedge, monkeypatch):
    monkeypatch.setattr(config, "BREAKER_MIN_CALLS", 2)
    client = FakeLlm(primary=["hang"], fallback=[answer(T1_OK, model=FALLBACK)])
    gw = gateway(client)

    async def three():
        return [await ask(gw, "T1") for _ in range(3)]

    results = run(three())
    assert all(r.ok for r in results)
    assert client.models == [PRIMARY, FALLBACK, PRIMARY, FALLBACK, FALLBACK]
    assert results[2].call.attempts == 1


def test_처음_모델이_거절하면_헤징_답으로_바꾸지_않음(quick_hedge):
    client = FakeLlm(
        primary=[(0.05, answer(text="", stop="refusal"))], fallback=[(0.2, answer(T1_OK, model=FALLBACK))]
    )
    result = run(ask(gateway(client), "T1"))
    assert result.code == "REFUSED" and client.cancelled == [FALLBACK]


# --- 시간 예산 ---


def test_대화_한_턴_시간_안에서만_기다림(monkeypatch):
    monkeypatch.setattr(config, "TURN_SECONDS", 0.3)
    short_timeout(monkeypatch, "T1", 0.2)
    client = FakeLlm(primary=["hang"], fallback=["hang"])
    started = time.monotonic()
    result = run(ask(gateway(client), "T1"))
    assert time.monotonic() - started < 2
    # 남은 0.1초로는 대체를 보내지 않음
    assert (result.code, client.models) == ("TIMEOUT", [PRIMARY])
    assert client.timeouts == [pytest.approx(0.2)]


def test_요청_마감은_DB를_쓴_뒤에도_LLM에는_적용():
    client = FakeLlm(primary=["hang"])

    async def after_write():
        with safety.request_budget(0.1):
            budget.mark_write()
            return await ask(gateway(client))

    started = time.monotonic()
    result = run(after_write())
    assert time.monotonic() - started < 1
    assert result.code == "TIMEOUT" and client.timeouts[0] <= 0.1001


# --- 차단기 · 몰림 ---


def test_차단기가_열리면_바로_대체_모델(monkeypatch):
    monkeypatch.setattr(config, "BREAKER_MIN_CALLS", 2)
    client = FakeLlm(primary=[server_error()], fallback=[answer(model=FALLBACK)])
    gw = gateway(client)

    async def twice():
        return await ask(gw), await ask(gw)

    first, second = run(twice())
    assert first.ok and second.ok
    assert client.models == [PRIMARY, PRIMARY, FALLBACK, FALLBACK]  # 두 번째는 처음 모델을 안 부름
    assert second.call.attempts == 1
    names = {b["name"]: b["state"] for b in safety.registry().snapshot()["breakers"]}
    assert names == {f"llm:{PRIMARY}": "open", f"llm:{FALLBACK}": "closed"}


def test_두_모델_모두_열려_있으면_보내지_않고_안내(monkeypatch):
    monkeypatch.setattr(config, "BREAKER_MIN_CALLS", 1)
    client = FakeLlm(primary=[LlmClientError("timeout", "x")], fallback=[LlmClientError("timeout", "x")])
    gw = gateway(client)

    async def twice():
        await ask(gw)
        return await ask(gw)

    second = run(twice())
    assert (second.code, second.call.attempts, second.call.cost_usd) == ("CIRCUIT_OPEN", 0, None)
    assert len(client.calls) == 2 and gw.ledger.reserved == pytest.approx(0)


def test_동시_수와_줄이_꽉_차면_바로_거절(monkeypatch):
    monkeypatch.setitem(config.LIMITS, "llm", 1)
    monkeypatch.setattr(config, "QUEUE_SIZE", 0)
    client = FakeLlm(primary=[(0.05, answer())], fallback=[answer()])
    gw = gateway(client)

    async def together():
        return await asyncio.gather(ask(gw, user="a"), ask(gw, user="b"))

    first, second = run(together())
    assert first.ok
    assert (second.code, second.message, second.call.attempts) == (
        "OVERLOADED",
        FAIL_MESSAGES["OVERLOADED"],
        0,
    )
    assert client.models == [PRIMARY] and gw.ledger.reserved == pytest.approx(0)


# --- 비용 · 횟수 상한 ---


def test_하루_비용_상한을_넘으면_안_보내고_기록():
    async def spent(_since):
        return 0.999999

    client = FakeLlm(primary=[answer()])
    records = Records()
    gw = gateway(client, ledger=DailyLedger(load_spent=spent, now=lambda: NOW), recorder=records)
    result = run(ask(gw))
    assert (result.code, result.call.attempts, result.call.flags) == ("RATE_LIMITED", 0, ["quota:cost_day"])
    assert client.calls == [] and records[0][0].error_code == "RATE_LIMITED"


def test_대체_모델을_보낼_돈이_없으면_처음_실패를_돌려줌(monkeypatch):
    monkeypatch.setattr(config, "LLM_DAILY_COST_USD", 0.004)  # 처음 모델 예약은 들어가고 대체는 안 들어감
    client = FakeLlm(primary=[LlmClientError("timeout", "x")])
    result = run(ask(gateway(client)))
    assert (result.code, client.models) == ("TIMEOUT", [PRIMARY])
    assert result.call.flags == ["quota:cost_day"]


def test_사용자_하루_횟수(monkeypatch):
    monkeypatch.setattr(config, "LLM_USER_DAILY_CALLS", 2)
    client = FakeLlm(primary=[answer()])
    gw = gateway(client)

    async def calls():
        return [await ask(gw, user=u) for u in ("a", "a", "a", "b")]

    results = run(calls())
    assert [r.ok for r in results] == [True, True, False, True]
    assert results[2].call.flags == ["quota:user_day"] and results[2].code == "RATE_LIMITED"
    assert len(client.calls) == 3


def test_모르는_예외는_종류만_남김(caplog):
    client = FakeLlm(primary=[ValueError("비밀 글")], fallback=[ValueError("비밀 글")])
    result = run(ask(gateway(client)))
    assert (
        result.code == "UPSTREAM" and result.reason.startswith("ValueError") and "비밀" not in result.reason
    )
    assert "비밀 글" not in caplog.text and "샘플" not in caplog.text
