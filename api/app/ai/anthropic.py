"""본 레포 supabase/functions/_shared/ai/anthropic.ts의 서버판 — Claude (시간표 사진 읽기, 지점 TT)

SDK 없이 httpx로 Messages API를 부름. 보내는 것은 Edge의 @anthropic-ai/sdk 0.132.1 `messages.create`와 같게:
  POST /v1/messages · 본문 = llm.ts buildRequest의 객체 그대로(JSON) — temperature 등은 안 보냄, beta 머리글 없음
  머리글 x-api-key · anthropic-version 2023-06-01 · content-type · accept (SDK의 원격 측정 머리글 User-Agent · X-Stainless-*는 안 보냄)
  SDK 자동 재시도는 Edge에서도 끔(maxRetries 0). 모델 기본값 claude-haiku-5-5(env ANTHROPIC_MODEL), 단가는 pricing.ts

부르는 길(ClaudeGateway.call) = llm.ts callLlm(429 · 5xx · 연결 끊김만 한 번 다시, 전체 마감, 시간 초과는 다시 안 함)
  + 서버 안전장치(차단기 llm:<모델> · LLM 동시 수 · 요청 마감) + 하루 비용 장부(Gemini 관문과 같은 장부 · 사용자 하루 횟수)
  ai_calls 줄은 부른 쪽이 씀(talk/session.record_calls — Edge recordCalls와 같음)
Edge와 다른 것: 차단기 · 동시 수 · 비용 상한이 막으면 보내지 않음(CIRCUIT_OPEN · OVERLOADED · RATE_LIMITED + flags quota:*),
  요청 마감이 가까우면 시도 시간이 줄고 다시 보내지 않음.
사진을 읽는 호출 전용 — llm.ts도 사진이 있으면 외국 글자 검사 · 다시 만들기를 안 해서 옮기지 않음.
키(env ANTHROPIC_API_KEY)는 머리글로만. 로그 · 오류 글에 키 · 프롬프트 · 사진을 안 남김.
"""

import asyncio
import json
import logging
import math
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from ..core import safety
from ..core.config import Settings
from ..core.read import js_trim
from ..core.safety import budget, config
from ..shared.js import js_json, js_number, js_round
from .cost import DailyLedger
from .gateway import _CODE_OF_KIND, _llm_fault
from .llm_types import FAIL_MESSAGES, AiCallRecord, LlmClientError, LlmImage, LlmResponse, LlmResult, Usage
from .schema import api_limit_problems, decode_sentinels, to_api_schema, validate

log = logging.getLogger("respec.ai")

MESSAGES_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"  # SDK 0.132.1이 보내는 값
DEFAULT_MODEL = "claude-haiku-5-5"

# llm.ts의 다시 보내기 값
MAX_ATTEMPTS = 2  # 처음 + 다시 1번
RETRY_DEFAULT_SECONDS = 0.5
RETRY_MIN_SECONDS = 0.2
RETRY_MAX_SECONDS = 2.0
RETRY_MIN_ATTEMPT_SECONDS = 3.0
_REASON_MAX = 300


# ---------------------------------------------------------------------------
# 단가 (pricing.ts) — 100만 토큰당 달러
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _PriceCard:
    base: tuple[float, float]  # (입력, 출력)
    long_threshold: int  # 프롬프트(입력 + 캐시 쓰기 + 캐시 읽기)가 이를 넘으면 long 요율
    long: tuple[float, float]
    cache_write_mult: float
    cache_read_mult: float


HAIKU_5_5 = "claude-haiku-5-5"
_PRICES: dict[str, _PriceCard] = {
    HAIKU_5_5: _PriceCard((0.1, 0.5), 100_000, (0.5, 2.5), 1.25, 0.1),
}
# 단가를 모르는 모델(ANTHROPIC_MODEL로 바꾼 것) — ai_calls.cost_usd는 Edge처럼 비우고, 하루 비용 장부에만 넉넉한 값으로 셈
_UNKNOWN_RATE = (10.0, 50.0)
_IMAGE_TOKENS_GUESS = 5_000  # 사진 한 장의 입력 토큰 어림 (장부 예약용)


@dataclass(frozen=True)
class ClaudeUsage(Usage):
    cache_write_tokens: int | None = None


def _price_card_of(model: str) -> _PriceCard | None:
    """날짜 꼬리가 붙은 id("claude-haiku-5-5-20261001")도 같은 단가"""
    return _PRICES.get(model) or _PRICES.get(re.sub(r"-[0-9]{8}\Z", "", model))


def _positive(value: float | None) -> float:
    """토큰 수 읽기 — 없거나 음수면 0"""
    return value if value is not None and value > 0 else 0


def _tokens_of(usage: Usage) -> tuple[float, float, float, float]:
    """(입력, 출력, 캐시 쓰기, 캐시 읽기)"""
    return (
        _positive(usage.input_tokens),
        _positive(usage.output_tokens),
        _positive(getattr(usage, "cache_write_tokens", None)),
        _positive(usage.cache_read_tokens),
    )


def cost_usd(model: str, usage: Usage) -> float | None:
    """실제 비용(달러). 모르는 모델이면 None"""
    card = _price_card_of(model)
    if card is None:
        return None
    input_, output, write, read = _tokens_of(usage)
    rate_in, rate_out = card.long if input_ + write + read > card.long_threshold else card.base
    total = (
        input_ * rate_in / 1e6
        + write * (rate_in * card.cache_write_mult) / 1e6
        + read * (rate_in * card.cache_read_mult) / 1e6
        + output * rate_out / 1e6
    )
    return js_round(total * 1e9) / 1e9


def _ledger_cost(model: str, usage: Usage | None, unknown: float) -> float:
    """받은 답 하나를 장부에 셀 값. 사용량이 없으면 unknown(입력 어림)"""
    if usage is None:
        return unknown
    actual = cost_usd(model, usage)
    if actual is not None:
        return actual
    input_, output, write, read = _tokens_of(usage)
    return ((input_ + write + read) * _UNKNOWN_RATE[0] + output * _UNKNOWN_RATE[1]) / 1e6


def _estimate_usd(model: str, system: str, user: str, images: int, max_tokens: int) -> tuple[float, float]:
    """(보내기 전 예약 = 입력 + 출력 상한, 답을 못 받았을 때 셀 값 = 입력만)"""
    card = _price_card_of(model)
    rate_in, rate_out = card.base if card is not None else _UNKNOWN_RATE
    tokens = math.ceil((len(system) + len(user)) / 2) + _IMAGE_TOKENS_GUESS * images
    sent = tokens * rate_in / 1e6
    return round(sent + max_tokens * rate_out / 1e6, 9), round(sent, 9)


# ---------------------------------------------------------------------------
# 요청 · 응답
# ---------------------------------------------------------------------------


def anthropic_model(settings: Settings) -> str:
    """anthropic.ts model() — ANTHROPIC_MODEL(선택)이 없으면 Haiku 5.5"""
    return js_trim(settings.anthropic_model or "") or DEFAULT_MODEL


def build_request(
    *,
    model: str,
    max_tokens: int,
    system: str,
    user: str,
    images: tuple[LlmImage, ...],
    schema: dict[str, Any],
    effort: str,
    thinking: dict[str, Any] | None = None,
    cache_system: bool = True,
) -> dict[str, Any]:
    """llm.ts buildRequest — 칸 · 순서가 보내는 JSON 그대로. 사진은 user 글 앞 image 블록"""
    content: Any = user
    if images:
        content = [
            {
                "type": "image",
                "source": {"type": "base64", "media_type": image.media_type, "data": image.data},
            }
            for image in images
        ]
        content.append({"type": "text", "text": user})
    request: dict[str, Any] = {
        "model": model,
        "max_tokens": max_tokens,
        "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
        if cache_system
        else system,
        "messages": [{"role": "user", "content": content}],
        "output_config": {
            "effort": effort,
            "format": {"type": "json_schema", "schema": to_api_schema(schema).schema},
        },
    }
    if thinking is not None:
        request["thinking"] = thinking
    return request


def _count(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    return value


def _from_body(body: dict[str, Any], request_id: str | None) -> LlmResponse:
    content = body.get("content")
    text = "".join(
        block["text"]
        for block in (content if isinstance(content, list) else [])
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
    )
    usage = None
    raw = body.get("usage")
    if isinstance(raw, dict):
        details = raw.get("output_tokens_details")
        usage = ClaudeUsage(
            input_tokens=_count(raw.get("input_tokens")),
            output_tokens=_count(raw.get("output_tokens")),
            cache_read_tokens=_count(raw.get("cache_read_input_tokens")),
            thinking_tokens=_count(details.get("thinking_tokens")) if isinstance(details, dict) else None,
            cache_write_tokens=_count(raw.get("cache_creation_input_tokens")),
        )
    stop = body.get("stop_reason")
    stop_details = body.get("stop_details")
    category = stop_details.get("category") if isinstance(stop_details, dict) else None
    model = body.get("model")
    return LlmResponse(
        text=text,
        stop_reason=stop if isinstance(stop, str) else None,
        usage=usage,
        model=model if isinstance(model, str) else None,
        request_id=request_id,
        refusal_category=category if isinstance(category, str) else None,
    )


def _retry_after(headers: httpx.Headers) -> float | None:
    """retry-after-ms(밀리초) 또는 retry-after(초 숫자) → 초. 날짜 꼴 · 못 읽는 값은 None"""
    for name, unit in (("retry-after-ms", 1000), ("retry-after", 1)):
        sent = headers.get(name)
        if sent:
            number = js_number(sent)
            if math.isfinite(number) and number >= 0:
                return number / unit
    return None


def _kind_of(status: int, error_type: str | None) -> str:
    """anthropic.ts toClientError의 SDK 오류 → 종류 (순서가 우선순위)"""
    if error_type == "billing_error":
        return "billing"
    if status == 429:
        return "rate_limit"
    if status == 529 or error_type == "overloaded_error":
        return "overloaded"
    known = {400: "bad_request", 401: "auth", 403: "permission", 404: "not_found", 413: "too_large"}
    if status in known:
        return known[status]
    return "server" if status >= 500 else "unknown"


def _error_of(response: httpx.Response) -> LlmClientError:
    try:
        body: Any = response.json()
    except (ValueError, RecursionError):
        body = None
    error = body.get("error") if isinstance(body, dict) else None
    error_type = error.get("type") if isinstance(error, dict) else None
    # SDK의 오류 글: "<상태> <본문>" — 로그에만 남음
    try:
        shown = js_json(body) if body is not None else response.text
    except (TypeError, RecursionError):
        shown = response.text
    return LlmClientError(
        _kind_of(response.status_code, error_type if isinstance(error_type, str) else None),
        f"{response.status_code} {shown[:_REASON_MAX]}" if shown else f"{response.status_code} (본문 없음)",
        status=response.status_code,
        request_id=response.headers.get("request-id"),
        retry_after=_retry_after(response.headers),
    )


class ClaudeTransport(Protocol):
    async def create(self, body: dict[str, Any], *, timeout: float) -> LlmResponse:
        """body = Messages API 요청 본문. 실패는 LlmClientError로 던짐"""
        ...


class ClaudeClient:
    def __init__(self, api_key: str, client: httpx.AsyncClient) -> None:
        self._key = api_key
        self._client = client

    async def create(self, body: dict[str, Any], *, timeout: float) -> LlmResponse:
        try:
            response = await self._client.post(
                MESSAGES_URL,
                headers={
                    "accept": "application/json",
                    "content-type": "application/json",
                    "x-api-key": self._key,
                    "anthropic-version": ANTHROPIC_VERSION,
                },
                content=json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode(
                    "utf-8", errors="replace"
                ),
                timeout=safety.http_timeout(timeout),
            )
        except httpx.TimeoutException:
            raise LlmClientError("timeout", "Claude 시간 초과") from None
        except (httpx.LocalProtocolError, httpx.UnsupportedProtocol, httpx.InvalidURL, UnicodeError) as exc:
            raise LlmClientError("unknown", type(exc).__name__) from None  # 요청을 만들 수 없음
        except httpx.HTTPError as exc:  # SDK의 APIConnectionError
            raise LlmClientError("connection", type(exc).__name__) from None
        if not response.is_success:
            raise _error_of(response)
        try:
            answer = response.json()
        except (ValueError, RecursionError):
            answer = None
        if not isinstance(answer, dict):
            raise LlmClientError("unknown", "Claude 응답이 JSON이 아님")
        return _from_body(answer, response.headers.get("request-id"))


# ---------------------------------------------------------------------------
# 호출 (llm.ts callLlm)
# ---------------------------------------------------------------------------


def _retryable(exc: LlmClientError) -> bool:
    """llm.ts isRetryable (retryOnTimeout false)"""
    if exc.kind == "rate_limit":
        return exc.retry_after is not None and exc.retry_after <= RETRY_MAX_SECONDS
    return exc.kind in ("overloaded", "server", "connection")


def _retry_delay(exc: LlmClientError) -> float:
    if exc.retry_after is None or not math.isfinite(exc.retry_after):
        return RETRY_DEFAULT_SECONDS
    return min(RETRY_MAX_SECONDS, max(RETRY_MIN_SECONDS, js_round(exc.retry_after * 1000) / 1000))


def _reject_constant(name: str) -> None:
    raise ValueError(name)  # NaN · Infinity — JS JSON.parse는 거절함


def _interpret(response: LlmResponse, schema: dict[str, Any], max_tokens: int) -> tuple[str | None, Any]:
    """llm.ts callOnce의 응답 해석 → 성공 (None, 답) · 실패 (코드, 까닭)"""
    stop = response.stop_reason
    if stop == "refusal":
        category = response.refusal_category
        return "REFUSED", f"모델이 답을 거절함 (refusal{f' — {category}' if category else ''})"
    text = response.text
    if stop == "max_tokens":
        return "TRUNCATED", (
            f"max_tokens {max_tokens}에 닿아 출력이 잘림"
            if js_trim(text)
            else f"max_tokens {max_tokens}를 생각에 다 써서 답이 없음"
        )
    if stop == "model_context_window_exceeded":
        return "TRUNCATED", "문맥 창을 넘어 출력이 잘림"
    if stop != "end_turn":
        return "BAD_OUTPUT", f"예상 못 한 stop_reason: {'null' if stop is None else stop}"
    if not js_trim(text):
        return "BAD_OUTPUT", "빈 답 — JSON 없음"
    try:
        parsed = json.loads(text, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        return "BAD_OUTPUT", "JSON 파싱 실패 (모델 출력이 JSON이 아님)"
    data = decode_sentinels(schema, parsed) if to_api_schema(schema).mode == "sentinel" else parsed
    errors = validate(schema, data)
    if errors:
        more = f" 외 {len(errors) - 5}건" if len(errors) > 5 else ""
        return "BAD_OUTPUT", f"스키마: {' / '.join(errors[:5])}{more}"
    return None, data


class ClaudeGateway:
    def __init__(
        self,
        client: ClaudeTransport,
        *,
        ledger: DailyLedger,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.client = client
        self.ledger = ledger
        self._clock = clock
        self._sleep = sleep

    async def call(
        self,
        point: str,
        *,
        prompt_id: str,
        prompt_version: str,
        model: str,
        system: str,
        user: str,
        images: tuple[LlmImage, ...],
        schema: dict[str, Any],
        effort: str,
        max_tokens: int,
        timeout: float,
        user_id: str,
        deadline: float | None = None,  # 전체 마감(초, 첫 시도 시작부터) — 다시 보내기는 남은 시간 안에서만
        thinking: dict[str, Any] | None = None,
        cache_system: bool = True,
    ) -> LlmResult:
        """사진을 읽는 호출 하나. 실패는 던지지 않고 값으로"""
        record = AiCallRecord(point, prompt_id, prompt_version, model)
        problems = []
        if max_tokens < 1:
            problems.append(f"max_tokens는 1 이상 정수 ({max_tokens})")
        if not timeout > 0:
            problems.append(f"timeout은 양수 ({timeout})")
        if deadline is not None and not deadline > 0:
            problems.append(f"deadline은 양수 ({deadline})")
        if not js_trim(user):
            problems.append("user 글이 비어 있음")
        if cache_system and not js_trim(system):
            problems.append("system 글이 비어 있음")
        problems.extend(f"{p} (400)" for p in api_limit_problems(to_api_schema(schema).schema))
        if problems:
            return self._failed(record, "BAD_REQUEST", f"요청 설정 오류: {' / '.join(problems)}")
        body = build_request(
            model=model,
            max_tokens=max_tokens,
            system=system,
            user=user,
            images=images,
            schema=schema,
            effort=effort,
            thinking=thinking,
            cache_system=cache_system,
        )
        reserved, unknown_cost = _estimate_usd(model, system, user, len(images), max_tokens)
        blocked = await self.ledger.start(user_id, reserved)
        if blocked is not None:
            record.flags.append(f"quota:{blocked}")
            return self._failed(record, "RATE_LIMITED", f"비용 · 횟수 상한({blocked})에 닿아 보내지 않음")
        started = self._clock()
        response, failure = await self._send(
            record, body, model, timeout, deadline, started, reserved, unknown_cost
        )
        record.latency_ms = max(0, js_round((self._clock() - started) * 1000))
        if response is None:
            code, reason, record.request_id = failure
            return self._failed(record, code, reason)
        record.model = response.model or model
        record.stop_reason = response.stop_reason
        record.request_id = response.request_id
        usage = response.usage
        if usage is not None:
            record.input_tokens = usage.input_tokens
            record.output_tokens = usage.output_tokens
            record.cache_read_tokens = usage.cache_read_tokens
            record.cache_write_tokens = getattr(usage, "cache_write_tokens", None)
            record.thinking_tokens = usage.thinking_tokens
            record.cost_usd = cost_usd(record.model, usage)
        code, value = _interpret(response, schema, max_tokens)
        if code is not None:
            return self._failed(record, code, value)
        record.ok = True
        return LlmResult(True, record, data=value)

    async def _send(
        self,
        record: AiCallRecord,
        body: dict[str, Any],
        model: str,
        timeout: float,
        deadline: float | None,
        started: float,
        reserved: float,
        unknown_cost: float,
    ) -> tuple[LlmResponse | None, tuple[str, str, str | None]]:
        """보내기(다시 보내기 포함) → (답, _) 또는 (None, (코드, 까닭, 요청 번호)). 끝나면 장부의 예약을 실제 값으로"""
        name = f"llm:{model}"
        spent = 0.0
        in_flight = False  # 보냈는데 아직 결과를 모름
        failure: tuple[str, str, str | None] | None = None
        attempt_seconds = timeout

        async def attempt(seconds: float) -> LlmResponse:
            nonlocal in_flight
            in_flight = True
            record.attempts += 1
            return await self.client.create(body, timeout=seconds)

        try:
            for number in range(1, MAX_ATTEMPTS + 1):
                try:
                    response = await safety.call(
                        config.LLM,
                        name,
                        attempt,
                        classify=lambda _response: None,
                        on_error=_llm_fault,
                        timeout=attempt_seconds,
                        retries=0,
                        remaining=lambda: budget.remaining(strict=True),
                    )
                    in_flight = False
                    spent += _ledger_cost(response.model or model, response.usage, unknown_cost)
                    return response, ("", "", None)
                except safety.CircuitOpen:
                    failure = failure or ("CIRCUIT_OPEN", "차단기가 열려 있음", None)
                    break
                except safety.Overloaded:
                    failure = failure or ("OVERLOADED", "동시 수 · 줄 상한", None)
                    break
                except safety.BudgetExceeded:
                    failure = failure or ("TIMEOUT", "요청 마감에 남은 시간이 없음", None)
                    break
                except TimeoutError:
                    failure = ("TIMEOUT", f"timeout: 응답이 {attempt_seconds:g}초 안에 오지 않음", None)
                    break
                except LlmClientError as exc:
                    if exc.status is not None:
                        in_flight = False  # 공급자가 오류 상태로 답한 요청은 청구되지 않음
                    elif in_flight:
                        spent, in_flight = spent + unknown_cost, False
                    status = f" {exc.status}" if exc.status else ""
                    code = _CODE_OF_KIND.get(exc.kind, "UPSTREAM")
                    failure = (code, f"{exc.kind}{status}: {exc}", exc.request_id)
                    if number >= MAX_ATTEMPTS or not _retryable(exc):
                        break
                    wait = _retry_delay(exc)
                    need = min(timeout, RETRY_MIN_ATTEMPT_SECONDS)
                    if deadline is not None:
                        left = deadline - (self._clock() - started) - wait
                        if left < need:
                            break
                        attempt_seconds = min(timeout, left)
                    request_left = budget.remaining(strict=True)
                    if request_left is not None and request_left < wait + need:
                        break
                    safety.registry().count("retries", name)
                    await self._sleep(wait)
                except Exception as exc:  # noqa: BLE001 — 클라이언트의 버그도 실패 값으로 (예외 글은 안 남김)
                    failure = ("UPSTREAM", type(exc).__name__, None)
                    break
            return None, failure or ("UPSTREAM", "보내지 못함", None)
        finally:
            self.ledger.settle(reserved, spent + (unknown_cost if in_flight else 0.0))

    @staticmethod
    def _failed(record: AiCallRecord, code: str, reason: str) -> LlmResult:
        record.ok, record.error_code = False, code
        safety.note_fallback("llm_guide")  # 정해진 안내 문구로
        reason = reason[:_REASON_MAX]
        # 공급자 오류 원문은 앱에 안 보내고 로그에만 (llm.ts toHttpError의 로그)
        log.warning(
            "[ai] %s %s request_id=%s attempts=%d %s",
            record.point,
            code,
            record.request_id or "-",
            record.attempts,
            reason,
        )
        return LlmResult(False, record, code=code, message=FAIL_MESSAGES[code], reason=reason)


def claude_from_settings(
    settings: Settings, http: httpx.AsyncClient, ledger: DailyLedger
) -> ClaudeGateway | None:
    """anthropic.ts anthropicClient() — 키가 없으면(앞뒤 공백을 지우고 비면) None → 호출 0번, NOT_CONFIGURED"""
    secret = settings.anthropic_api_key
    key = js_trim(secret.get_secret_value()) if secret is not None else ""
    return ClaudeGateway(ClaudeClient(key, http), ledger=ledger) if key else None
