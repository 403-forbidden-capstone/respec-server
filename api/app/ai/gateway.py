"""LLM 관문 — 지점 하나 부르기 (본 레포 `llm.ts` callLlm · `prompts/index.ts` callPoint의 서버판 + core/safety)

순서: 프롬프트(판) → 템플릿 채우기 → 비용 상한 · 사용자 횟수 → 보내기 → 답 해석(끝난 까닭 · JSON · 스키마 · 외국 글자) → ai_calls 한 줄
안전장치(값은 core/safety/config.py):
  · 시간 예산: 대화 지점(T1 · T2F)은 한 턴 15초 안(요청 마감이 더 짧으면 그만큼) — DB를 쓴 뒤에도 지킴. 시도마다 지점 시간 제한
  · 다시 하기: 429 · 5xx · 연결 끊김만 한 번(retry-after 2초 넘으면 안 함). 시간 초과는 다시 안 하고 대체 모델로
  · 헤징(대화 지점): 4초 안에 답이 없으면 대체 모델로 하나 더, 먼저 온 쓸 수 있는 답 — 남은 쪽은 취소. 비용 상한 · 동시 수에 자리가 있을 때만
  · 대체: 처음 모델이 실패(시간 초과 · 429 · 5xx · 차단 · 이상한 답)하면 대체 모델 한 번 → 그래도 안 되면 정해진 안내 문구(FAIL_MESSAGES)
    외국 글자가 섞인 답은 먼저 같은 모델로 한 번 다시(Edge와 같음, 마감이 있는 지점만) — 이때는 Edge처럼 두 번째 결과가 답
  · 차단기는 모델마다, 동시 수 8(줄 20)은 LLM 전체. 몰림이면 대체 모델도 안 보냄
Edge와 다른 것: 시간 초과 다시 보내기(Edge T1 · T2 · T3 · T4 · E4)는 안 함 · 대체 모델 · 헤징 · 비용 상한이 있음 · cost_usd가 Gemini도 남음.

call_point의 선택 칸 (E5 대화): gate = Edge 사용량 관문(보낼 때마다) · record_call=False = 부른 쪽이 ai_calls를 모아 씀

지점 설정(POINTS) 밖의 호출 (E5):
  call_custom  부른 쪽이 프롬프트 · 스키마를 주는 글 호출(기상 대본 AW 등) — llm.ts callLlm 그대로(429 · 5xx · 연결 끊김만 한 번 다시,
               기다림은 retry-after 0.2~2초 · 없으면 0.5초, 사용량 관문 gate는 보낼 때마다), 대체 모델 · 헤징 없음. 차단기 · 동시 수 · 비용 상한은 같음. 기록은 부른 쪽
  call_direct  llm.ts를 안 거치는 모델 직접 호출(TTS 음성) — 다시 보내기 없음, 차단기 · 동시 수 · 비용 상한
"""

import asyncio
import contextvars
import json
import logging
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any, Protocol

from ..core import safety
from ..core.errors import AppError
from ..core.read import clean_text, js_trim
from ..core.safety import budget, config
from .cost import DailyLedger, cost_usd, estimate_direct_usd, estimate_usd, worst_cost_usd
from .llm_types import (
    FAIL_MESSAGES,
    AiCallRecord,
    LlmClient,
    LlmClientError,
    LlmImage,
    LlmRequest,
    LlmResponse,
    LlmResult,
)
from .points import POINTS
from .prompts import Prompt, bundled_prompt
from .render import render
from .schema import (
    api_limit_problems,
    api_schema_of,
    decode_sentinels,
    from_api_output,
    load_schema,
    to_api_schema,
    validate,
)
from .stray import fix_stray

log = logging.getLogger("respec.ai")

STRAY_FLAG = "stray_script"
STRAY_FIXED_FLAG = "stray_script_fixed"
REASON_MAX = 300

_CODE_OF_KIND = {
    "rate_limit": "RATE_LIMITED",
    "overloaded": "UPSTREAM",
    "server": "UPSTREAM",
    "connection": "UPSTREAM",
    "unknown": "UPSTREAM",
    "timeout": "TIMEOUT",
    "auth": "AUTH",
    "permission": "AUTH",
    "billing": "AUTH",
    "bad_request": "BAD_REQUEST",
    "not_found": "BAD_REQUEST",
    "too_large": "BAD_REQUEST",
}
# 대체 모델로 한 번 더 해 볼 만한 실패 — 우리 요청 · 설정 탓(BAD_REQUEST · AUTH) · 거절(REFUSED) · 몰림(OVERLOADED)은 안 함
FALLBACK_CODES = frozenset(["TIMEOUT", "RATE_LIMITED", "UPSTREAM", "CIRCUIT_OPEN", "BAD_OUTPUT", "TRUNCATED"])

PromptSource = Callable[[str], Awaitable[Prompt]]
Recorder = Callable[..., Awaitable[Any]]  # recorder(record, user_id=, session_id=, io=)

# llm.ts의 다시 보내기 값 (call_custom)
EDGE_MAX_ATTEMPTS = 2  # 처음 + 다시 1번
EDGE_RETRY_DEFAULT_SECONDS = 0.5
EDGE_RETRY_MIN_SECONDS = 0.2
EDGE_RETRY_MAX_SECONDS = 2.0


class CallGate(Protocol):
    """사용량 관문 (llm.ts CallGate — app/talk/quota.py QuotaGate). 보내기 직전 acquire, 끝나면 release"""

    async def check(
        self, need: int
    ) -> dict[str, Any]: ...  # 자리를 잡지 않고 보기만 (call_point의 헤징 · 대체 전)

    async def acquire(self) -> dict[str, Any]: ...  # {"ok": True} · {"ok": False, "scope", "retryAfterS"}

    def release(self) -> None: ...


def edge_code(code: str) -> str:
    """서버에만 있는 실패 코드 → Edge 코드 — 앱 응답 · server_state에 쓸 때 (앱은 details.code RATE_LIMITED · TIMEOUT을 봄).
    ai_calls.error_code에는 서버 코드 그대로"""
    return {"CIRCUIT_OPEN": "UPSTREAM", "OVERLOADED": "RATE_LIMITED"}.get(code, code)


def to_http_error(result: LlmResult) -> AppError:
    """llm.ts toHttpError — 실패를 LLM_UNAVAILABLE(502)로. 응답에는 세분 코드 · 요청 번호만, 까닭은 로그에만"""
    log.error(
        "[ai] %s %s request_id=%s attempts=%d: %s",
        result.call.point,
        result.code,
        result.call.request_id or "-",
        result.call.attempts,
        result.reason,
    )
    return AppError(
        "LLM_UNAVAILABLE",
        result.message,
        {"code": edge_code(result.code), "requestId": result.call.request_id},
    )


class _GateBlocked(BaseException):
    """call_point: 사용량 관문이 막아 이 시도를 보내지 않음. Exception이 아니라서 safety.call이 성공 · 실패로 세지 않고
    (차단기 자리는 취소) 그대로 올라옴 — _Run.send만 잡음"""

    def __init__(self, verdict: dict[str, Any]) -> None:
        super().__init__("usage gate")
        self.verdict = verdict


def _gate_reason(verdict: dict[str, Any]) -> str:
    return f"사용량 상한({verdict['scope']})에 닿아 보내지 않음 — {verdict['retryAfterS']}초 뒤 가능"


def _edge_retryable(exc: LlmClientError) -> bool:
    """llm.ts isRetryable (retryOnTimeout false)"""
    if exc.kind == "rate_limit":
        return exc.retry_after is not None and exc.retry_after <= EDGE_RETRY_MAX_SECONDS
    return exc.kind in ("overloaded", "server", "connection")


def _edge_retry_delay(exc: LlmClientError) -> float:
    if exc.retry_after is None or not math.isfinite(exc.retry_after):
        return EDGE_RETRY_DEFAULT_SECONDS
    return min(EDGE_RETRY_MAX_SECONDS, max(EDGE_RETRY_MIN_SECONDS, exc.retry_after))


async def bundled_source(point: str) -> Prompt:
    return bundled_prompt(point)


@dataclass(frozen=True)
class Models:
    primary: str = config.LLM_PRIMARY_MODEL
    fallback: str | None = config.LLM_FALLBACK_MODEL


@dataclass
class _Outcome:
    ok: bool
    model: str
    code: str | None = None
    reason: str = ""
    data: Any = None
    response: LlmResponse | None = None
    request_id: str | None = None
    flags: list[str] = field(default_factory=list)
    gate: dict[str, Any] | None = None  # 사용량 관문이 첫 보내기 전에 막은 판정 (call_point)


def _llm_fault(exc: BaseException) -> safety.Fault | None:
    if isinstance(exc, TimeoutError):
        return safety.Fault(safety.Kind.TIMEOUT)
    if not isinstance(exc, LlmClientError):
        return None
    if exc.kind == "rate_limit":
        # 기다릴 시간을 안 알려 준 429(하루 한도 등)는 같은 모델로 다시 안 보냄 — Edge와 같음
        wait = math.inf if exc.retry_after is None else exc.retry_after
        return safety.Fault(safety.Kind.RATE_LIMITED, wait)
    if exc.kind in ("overloaded", "server"):
        return safety.Fault(safety.Kind.SERVER, exc.retry_after)
    if exc.kind == "connection":
        return safety.Fault(safety.Kind.CONNECTION)
    if exc.kind == "timeout":
        return safety.Fault(safety.Kind.TIMEOUT)
    return None  # 우리 요청 · 설정 문제는 다시 안 함, 차단기에도 안 셈


def _clean(value: Any) -> Any:
    """모델 답의 짝 없는 서로게이트 → U+FFFD, NUL은 지움 — DB(jsonb · text)에 못 넣는 글자"""
    if isinstance(value, str):
        return clean_text(value).replace("\x00", "")
    if isinstance(value, list):
        return [_clean(v) for v in value]
    if isinstance(value, dict):
        return {_clean(k): _clean(v) for k, v in value.items()}
    return value


def _interpret(
    point: str, request: LlmRequest, response: LlmResponse, base: dict[str, Any] | None = None
) -> _Outcome:
    """llm.ts callOnce의 응답 해석. base = 부른 쪽이 준 기준 스키마(call_custom). 없으면 지점 설정의 스키마"""
    model = request.model

    def fail(code: str, reason: str, flags: list[str] | None = None) -> _Outcome:
        return _Outcome(
            False, model, code, reason, response=response, request_id=response.request_id, flags=flags or []
        )

    stop = response.stop_reason
    if stop == "refusal":
        category = response.refusal_category
        return fail("REFUSED", f"모델이 답을 거절함 (refusal{f' — {category}' if category else ''})")
    text = response.text
    if stop == "max_tokens":
        return fail(
            "TRUNCATED",
            f"max_tokens {request.max_tokens}에 닿아 출력이 잘림"
            if js_trim(text)
            else f"max_tokens {request.max_tokens}를 생각에 다 써서 답이 없음",
        )
    if stop != "end_turn":
        return fail("BAD_OUTPUT", f"예상 못 한 stop_reason: {stop}")
    if not js_trim(text):
        return fail("BAD_OUTPUT", "빈 답 — JSON 없음")

    def reject(_constant: str) -> None:
        raise ValueError("JSON이 아닌 상수")  # NaN · Infinity — JS JSON.parse는 거절함

    try:
        parsed = _clean(json.loads(text, parse_constant=reject))
    except (ValueError, RecursionError):
        return fail("BAD_OUTPUT", "JSON 파싱 실패 (모델 출력이 JSON이 아님)")
    if base is None:
        schema_id = POINTS[point].schema
        data = from_api_output(schema_id, parsed)
        errors = validate(load_schema(schema_id), data)
    else:
        data = decode_sentinels(base, parsed) if to_api_schema(base).mode == "sentinel" else parsed
        errors = validate(base, data)
    if errors:
        more = f" 외 {len(errors) - 5}건" if len(errors) > 5 else ""
        return fail("BAD_OUTPUT", f"스키마: {' / '.join(errors[:5])}{more}")
    # 사진을 읽는 지점(한자 과목명 가능)은 원문이 글이 아니라 안 봄
    fixed_count = 0
    if not request.images:
        data, left, fixed_count = fix_stray(data, request.user)
        if left:
            return fail("BAD_OUTPUT", f"입력에 없는 외국 글자가 섞임: {' '.join(left)}", [STRAY_FLAG])
    return _Outcome(
        True,
        model,
        data=data,
        response=response,
        request_id=response.request_id,
        flags=[STRAY_FIXED_FLAG] if fixed_count else [],
    )


class _Run:
    """논리 호출 하나 — 보낸 수 · 비용 · 기록 칸을 모음"""

    def __init__(
        self,
        gateway: "LlmGateway",
        point: str,
        request: LlmRequest,
        record: AiCallRecord,
        turn: bool,
        timeout: float | None = None,  # 지점 설정 밖의 호출만 (call_custom)
        gate: CallGate | None = None,  # call_point의 사용량 관문 (call_custom은 send_custom에 따로 넘김)
    ) -> None:
        self.gateway = gateway
        self.point = point
        self.request = request
        self.record = record
        self.turn = turn
        self.gate = gate
        self.timeout = config.LLM_POINT_TIMEOUTS[point] if timeout is None else timeout
        self.min_attempt = min(self.timeout, config.LLM_MIN_ATTEMPT_SECONDS)
        self.fallback_tried = False

    def left(self) -> float | None:
        # 요청 마감(대화 지점은 한 턴)을 DB를 쓴 뒤에도 지킴 — LLM을 기다리다 끊어도 DB가 반쯤 바뀌지 않음
        return budget.remaining(strict=True)

    def enough_time(self) -> bool:
        left = self.left()
        return left is None or left >= self.min_attempt

    def flag(self, *flags: str) -> None:
        for flag in flags:
            if flag not in self.record.flags:
                self.record.flags.append(flag)

    def add_cost(self, cost: float) -> None:
        self.record.cost_usd = (self.record.cost_usd or 0.0) + cost

    def estimate(self, model: str) -> tuple[float, float]:
        return estimate_usd(replace(self.request, model=model), self.gateway.ledger.today())

    def priced(self, model: str, response: LlmResponse) -> float | None:
        """받은 답 하나의 비용 — 기록에 더하고 돌려줌 (단가를 모르면 가장 비싼 단가)"""
        actual = cost_usd(response.model or model, response.usage, self.gateway.ledger.today())
        if actual is None:
            actual = cost_usd(model, response.usage, self.gateway.ledger.today())
        if actual is None and response.usage is not None:
            # 단가표에 없는 모델 — 가장 비싼 단가로 세어 상한이 걸리게
            actual = worst_cost_usd(response.usage, self.gateway.ledger.today())
            self.flag("price_unknown")
        if actual is not None:
            self.add_cost(actual)
        return actual

    def client_failure(self, model: str, exc: LlmClientError) -> _Outcome:
        reason = f"{exc.kind}{f' {exc.status}' if exc.status else ''}: {exc}"
        return _Outcome(
            False, model, _CODE_OF_KIND.get(exc.kind, "UPSTREAM"), reason, request_id=exc.request_id
        )

    async def send(self, model: str, *, retries: int, reserved: float) -> _Outcome:
        """모델 하나에 보내기(다시 하기 포함). reserved = 이 보내기를 위해 장부에 예약한 돈 — 끝나면 실제 값으로 바꿈"""
        request = replace(self.request, model=model)
        sent = 0
        actual: float | None = None
        last: LlmClientError | None = None  # 관문이 다시 보내기를 막았을 때 답할 앞 시도의 오류

        async def attempt(seconds: float) -> LlmResponse:
            nonlocal sent, last
            # 사용량 관문은 보낼 때마다 (llm.ts callOnce와 같음 — 다시 보내기 · 대체 · 헤징 포함)
            if self.gate is not None:
                verdict = await self.gate.acquire()
                if not verdict["ok"]:
                    raise _GateBlocked(verdict)
            sent += 1
            self.record.attempts += 1
            try:
                return await self.gateway.client.create(request, timeout=seconds)
            except LlmClientError as exc:
                last = exc
                raise
            finally:
                if self.gate is not None:
                    self.gate.release()

        try:
            response = await safety.call(
                config.LLM,
                f"llm:{model}",
                attempt,
                classify=lambda _response: None,
                on_error=_llm_fault,
                timeout=self.timeout,
                retries=retries,
                remaining=self.left,
                min_attempt=self.min_attempt,
            )
            actual = self.priced(model, response)
            return _interpret(self.point, request, response)
        except _GateBlocked as blocked:
            if last is None:
                return _Outcome(False, model, "RATE_LIMITED", "사용량 관문", gate=blocked.verdict)
            if last.status is not None:
                actual = 0.0
            return self.client_failure(model, last)  # 다시 보내기만 막힘 → 앞 시도의 실패 (llm.ts)
        except safety.CircuitOpen:
            return _Outcome(False, model, "CIRCUIT_OPEN", "차단기가 열려 있음")
        except safety.Overloaded:
            return _Outcome(False, model, "OVERLOADED", "동시 수 · 줄 상한")
        except TimeoutError:
            return _Outcome(
                False, model, "TIMEOUT", f"응답이 {self.timeout:g}초(또는 남은 시간) 안에 오지 않음"
            )
        except LlmClientError as exc:
            if exc.status is not None:
                actual = 0.0  # 공급자가 오류 상태로 답한 요청은 청구되지 않음 (429가 이어져도 상한이 안 닳게)
            return self.client_failure(model, exc)
        except Exception as exc:  # noqa: BLE001 — 클라이언트의 버그도 실패 값으로 (예외 글에 사용자 글이 섞일 수 있어 종류만)
            return _Outcome(False, model, "UPSTREAM", type(exc).__name__)
        finally:
            if sent == 0:
                self.gateway.ledger.settle(reserved, 0.0)
            else:
                # 보냈는데 결과를 모르면(시간 초과 · 연결 끊김 · 헤징에서 진 쪽 취소) 입력 어림만큼 쓴 것으로
                self.gateway.ledger.settle(
                    reserved, actual if actual is not None else self.estimate(model)[1]
                )

    async def send_custom(
        self, reserved: float, schema: dict[str, Any], gate: CallGate | None
    ) -> tuple[_Outcome, dict[str, Any] | None]:
        """llm.ts callOnce의 보내기 — (결과, 처음 보내기 전에 관문이 막았으면 그 판정). 장부의 예약은 끝에 한 번 실제 값으로"""
        model = self.request.model
        sent = 0
        actual: float | None = None
        outcome: _Outcome | None = None
        blocked: dict[str, Any] | None = None

        async def attempt(seconds: float) -> LlmResponse:
            nonlocal sent, actual
            sent += 1
            actual = None
            self.record.attempts += 1
            return await self.gateway.client.create(self.request, timeout=seconds)

        try:
            for number in range(1, EDGE_MAX_ATTEMPTS + 1):
                if gate is not None:
                    verdict = await gate.acquire()
                    if not verdict["ok"]:
                        blocked = verdict
                        break
                try:
                    response = await safety.call(
                        config.LLM,
                        f"llm:{model}",
                        attempt,
                        classify=lambda _response: None,
                        on_error=_llm_fault,
                        timeout=self.timeout,
                        retries=0,
                        remaining=self.left,
                        min_attempt=self.min_attempt,
                    )
                    actual = self.priced(model, response)
                    return _interpret(self.point, self.request, response, schema), None
                except safety.CircuitOpen:
                    outcome = outcome or _Outcome(False, model, "CIRCUIT_OPEN", "차단기가 열려 있음")
                    break
                except safety.Overloaded:
                    outcome = outcome or _Outcome(False, model, "OVERLOADED", "동시 수 · 줄 상한")
                    break
                except safety.BudgetExceeded:
                    outcome = outcome or _Outcome(False, model, "TIMEOUT", "요청 마감에 남은 시간이 없음")
                    break
                except TimeoutError:
                    reason = f"응답이 {self.timeout:g}초(또는 남은 시간) 안에 오지 않음"
                    outcome = _Outcome(False, model, "TIMEOUT", reason)
                    break
                except LlmClientError as exc:
                    if exc.status is not None:
                        actual = 0.0
                    outcome = self.client_failure(model, exc)
                    if number >= EDGE_MAX_ATTEMPTS or not _edge_retryable(exc):
                        break
                    wait = _edge_retry_delay(exc)
                    left = self.left()
                    if left is not None and left < wait + self.min_attempt:
                        break
                    safety.registry().count("retries", f"llm:{model}")
                    await self.gateway.sleep(wait)
                except Exception as exc:  # noqa: BLE001 — send와 같게 종류만
                    outcome = _Outcome(False, model, "UPSTREAM", type(exc).__name__)
                    break
                finally:
                    if gate is not None:
                        gate.release()
            if outcome is None:  # 첫 보내기 전에 관문이 막음 (llm.ts: 앞 시도의 오류가 있으면 그것이 답)
                return _Outcome(False, model, "RATE_LIMITED", "사용량 관문"), blocked
            return outcome, None
        finally:
            if sent == 0:
                self.gateway.ledger.settle(reserved, 0.0)
            else:
                self.gateway.ledger.settle(
                    reserved, actual if actual is not None else self.estimate(model)[1]
                )

    def reserve(self, model: str) -> float | None:
        estimate = self.estimate(model)[0]
        if self.gateway.ledger.reserve(estimate):
            return estimate
        self.flag("quota:cost_day")
        return None

    def fallback_model(self) -> str | None:
        fallback = self.gateway.models.fallback
        return fallback if fallback and fallback != self.request.model else None

    async def gate_has_room(self) -> bool:
        return self.gate is None or (await self.gate.check(1))["ok"]

    async def start_hedge(self) -> asyncio.Task | None:
        fallback = self.fallback_model()
        if fallback is None or not self.enough_time() or not await self.gate_has_room():
            return None
        registry = safety.registry()
        if not registry.limiter(config.LLM.limit).has_room() or registry.breaker(f"llm:{fallback}").is_open():
            return None
        reserved = self.reserve(fallback)
        if reserved is None:
            return None
        self.flag("hedge")
        self.fallback_tried = True
        return asyncio.create_task(self.send(fallback, retries=0, reserved=reserved))

    @staticmethod
    def count_slow(model: str) -> None:
        """헤징에 져서 끊은 요청도 그 모델의 차단기에 실패 하나 — 안 세면 늘 무응답이어도 차단기가 안 열림"""
        breaker = safety.registry().breaker(f"llm:{model}")
        permit = breaker.allow()
        if permit is not None:
            breaker.record(permit, False)

    async def first_round(self, reserved: float) -> tuple[_Outcome, bool]:
        """처음 모델 + 필요하면 헤징 → (처음 쓸 수 있는 답 또는 처음 모델의 실패, 헤징이 이겼나)"""
        primary = asyncio.create_task(
            self.send(self.request.model, retries=config.LLM.retries, reserved=reserved)
        )
        tasks = [primary]
        hedge_beat_primary = False
        try:
            if self.point in config.LLM_HEDGE_POINTS:
                done, _ = await asyncio.wait({primary}, timeout=config.LLM_HEDGE_AFTER_SECONDS)
                if not done:
                    hedge = await self.start_hedge()
                    if hedge is not None:
                        tasks.append(hedge)
                        await asyncio.sleep(0)  # 시작한 뒤에야 취소 때 정산(finally)이 돎
            pending = set(tasks)
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in sorted(done, key=tasks.index):  # 같이 끝나면 처음 모델 먼저
                    outcome = task.result()
                    if outcome.ok:
                        hedge_beat_primary = task is not primary and not primary.done()
                        return outcome, task is not primary
                    if task is primary and outcome.code == "REFUSED":
                        return outcome, False  # 처음 모델의 거절은 대체 답으로 바꾸지 않음
            return primary.result(), False
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(
                *tasks, return_exceptions=True
            )  # 진 쪽 · 취소된 요청의 정산이 끝난 뒤 돌아감
            if hedge_beat_primary:
                self.count_slow(self.request.model)

    async def run(self, reserved: float) -> _Outcome:
        outcome, hedge_won = await self.first_round(reserved)
        if hedge_won:
            self.flag("hedge_win", "fallback")
        if outcome.ok or outcome.gate is not None:  # 관문이 막으면 대체도 안 보냄
            return outcome
        # 다음 한 번: 외국 글자는 같은 모델로 다시 만들기(마감이 있는 지점), 그 밖의 일시 실패는 대체 모델
        stray = STRAY_FLAG in outcome.flags
        if stray:
            self.flag(STRAY_FLAG)
        if stray and self.turn and not self.fallback_tried:
            next_model: str | None = outcome.model
        elif outcome.code in FALLBACK_CODES and not self.fallback_tried:
            next_model = self.fallback_model()
        else:
            next_model = None
        # 외국 글자 다시 만들기는 llm.ts callLlm처럼 — 관문이 막거나 실패해도 두 번째가 답
        regenerate = stray and next_model == outcome.model
        if next_model is None or not self.enough_time():
            return outcome
        if not regenerate and not await self.gate_has_room():
            return outcome
        again = self.reserve(next_model)
        if again is None:
            return outcome
        is_fallback = next_model != self.request.model
        if is_fallback:
            self.fallback_tried = True
            safety.note_fallback("llm_model")
        second = await self.send(next_model, retries=0, reserved=again)
        if STRAY_FLAG in second.flags:
            self.flag(STRAY_FLAG)
        if second.ok:
            if is_fallback:
                self.flag("fallback")
            return second
        if regenerate:
            return second
        # 두 번째도 실패 → 처음 실패를 답함(까닭에 둘 다). 처음 것이 차단기에 막혀 안 보낸 것이면 두 번째가 더 알려 줌
        if outcome.code == "CIRCUIT_OPEN" and second.code != "CIRCUIT_OPEN":
            return second
        outcome.reason = f"{outcome.reason} / 다시 보냄({next_model}): {second.code} {second.reason}"
        return outcome


class LlmGateway:
    def __init__(
        self,
        client: LlmClient | None,
        *,
        models: Models | None = None,
        ledger: DailyLedger | None = None,
        prompts: PromptSource = bundled_source,
        recorder: Recorder | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,  # call_custom의 다시 보내기 전 기다림
    ) -> None:
        self.client = client
        self.models = models or Models()
        self.ledger = ledger or DailyLedger()
        self.prompts = prompts
        self.recorder = recorder
        self._clock = clock
        self.sleep = sleep
        self._recording: set[asyncio.Task] = set()  # 도는 중인 기록 작업 (참조를 들고 있어야 안 사라짐)

    async def call_point(
        self,
        point: str,
        variables: dict[str, Any],
        *,
        user_id: str,
        session_id: str | None = None,
        images: tuple[LlmImage, ...] = (),
        record_io: Callable[[LlmResult], Any] | None = None,
        gate: CallGate | None = None,
        record_call: bool = True,
    ) -> LlmResult:
        """지점 하나. 실패는 던지지 않고 값으로(RenderError 같은 코드 버그만 던짐). ai_calls 한 줄은 recorder가 씀
        (record_io를 주면 그 값이 io 칸). record_call=False면 부른 쪽이 씀(대화 — 한 요청의 호출을 모아 한 번에, talk.session.record_calls).
        gate = 사용량 관문(llm.ts gate) — 보낼 때마다 acquire. 첫 보내기 전에 막히면 RATE_LIMITED(flags quota:*), 대체 · 헤징도 안 보냄"""
        prompt = await self.prompts(point)
        spec = POINTS[point]
        record = AiCallRecord(point, prompt.id, prompt.version, self.models.primary)
        user = render(prompt.user, variables).rstrip()  # 키가 없어도 채움 (원본 callPoint와 같음)
        if self.client is None:
            result = self._failed(record, "NOT_CONFIGURED", "GEMINI_API_KEY가 없어 호출하지 않음")
        else:
            api = api_schema_of(spec.schema)
            request = LlmRequest(
                self.models.primary, spec.max_tokens, prompt.system, user, api.schema, spec.effort, images
            )
            problems = self._setup_problems(request, spec.cache_system)
            if problems:
                result = self._failed(record, "BAD_REQUEST", f"요청 설정 오류: {' / '.join(problems)}")
            else:
                result = await self._send(point, request, record, user_id, gate)
        result = replace(result, user=user)
        if self.recorder is not None and record_call:
            # 빈 context의 작업으로 — 기록(DB 쓰기)이 부른 요청의 시간 예산을 끄지 않게. 부른 쪽이 취소돼도 끝까지 씀
            task = asyncio.get_running_loop().create_task(
                self._record(point, result, user_id, session_id, record_io), context=contextvars.Context()
            )
            self._recording.add(task)
            task.add_done_callback(self._recording.discard)
            await asyncio.shield(task)
        self._log_failure(point, result)
        return result

    async def call_custom(
        self,
        point: str,
        *,
        prompt_id: str,
        prompt_version: str,
        system: str,
        user: str,
        schema: dict[str, Any],
        effort: str,
        max_tokens: int,
        timeout: float,
        user_id: str,
        model: str | None = None,
        gate: CallGate | None = None,
        cache_system: bool = True,
    ) -> LlmResult:
        """지점 설정(POINTS) 밖의 글 호출 — llm.ts callLlm(마감 없는 호출: 대체 모델 · 헤징 · 시간 초과 다시 보내기 · 외국 글자 다시 만들기 없음).
        user는 그대로 보냄. 실패는 값으로. ai_calls 기록은 부른 쪽이 (talk.session.record_calls)"""
        model = model or self.models.primary
        record = AiCallRecord(point, prompt_id, prompt_version, model)
        if self.client is None:
            result = self._failed(record, "NOT_CONFIGURED", "GEMINI_API_KEY가 없어 호출하지 않음")
        else:
            request = LlmRequest(model, max_tokens, system, user, to_api_schema(schema).schema, effort)
            problems = self._setup_problems(request, cache_system)
            if not timeout > 0:
                problems.append(f"timeout은 양수 ({timeout})")
            if problems:
                result = self._failed(record, "BAD_REQUEST", f"요청 설정 오류: {' / '.join(problems)}")
            else:
                result = await self._send_custom(point, request, record, schema, user_id, timeout, gate)
        self._log_failure(point, result)
        return result

    async def _send_custom(
        self,
        point: str,
        request: LlmRequest,
        record: AiCallRecord,
        schema: dict[str, Any],
        user_id: str,
        timeout: float,
        gate: CallGate | None,
    ) -> LlmResult:
        run = _Run(self, point, request, record, False, timeout)
        reserved = run.estimate(request.model)[0]
        blocked = await self.ledger.start(user_id, reserved)
        if blocked is not None:
            run.flag(f"quota:{blocked}")
            return self._failed(record, "RATE_LIMITED", f"비용 · 횟수 상한({blocked})에 닿아 보내지 않음")
        started = self._clock()
        outcome, gated = await run.send_custom(reserved, schema, gate)
        if gated is not None:
            return self._blocked(run, gated, started)
        return self._finish(run, outcome, started)

    async def call_direct[T](
        self,
        model: str,
        send: Callable[[float], Awaitable[T]],
        *,
        user_id: str,
        timeout: float,
        input_chars: int,
    ) -> T:
        """llm.ts를 안 거치는 모델 직접 호출(TTS 음성) — 비용 상한 · 사용자 횟수 → 차단기 · 동시 수 · 시간 제한. 다시 · 대체 없음(Edge와 같음).
        send(초)는 실패를 LlmClientError로 던질 것. 안 보낸 것(상한 · 차단기 · 동시 수 · 시간)도 LlmClientError로 → 부른 쪽의 기존 실패 길.
        ai_calls 줄은 부른 쪽이 씀(TTS는 reserve_alarm_tts · finish — Edge처럼 cost_usd는 안 적고 장부에만 어림값)"""
        reserved, unknown_cost = estimate_direct_usd(input_chars, self.ledger.today())
        blocked = await self.ledger.start(user_id, reserved)
        if blocked is not None:
            raise LlmClientError("rate_limit", f"비용 · 횟수 상한({blocked})에 닿아 보내지 않음")
        sent = False
        actual: float | None = None

        async def attempt(seconds: float) -> T:
            nonlocal sent
            sent = True
            return await send(seconds)

        try:
            result = await safety.call(
                config.LLM,
                f"llm:{model}",
                attempt,
                classify=lambda _response: None,
                on_error=_llm_fault,
                timeout=timeout,
                retries=0,
                remaining=lambda: budget.remaining(strict=True),
            )
            actual = reserved
            return result
        except safety.CircuitOpen:
            raise LlmClientError("overloaded", "차단기가 열려 있음") from None
        except safety.Overloaded:
            raise LlmClientError("rate_limit", "동시 수 · 줄 상한") from None
        except TimeoutError:
            raise LlmClientError("timeout", f"응답이 {timeout:g}초(또는 남은 시간) 안에 오지 않음") from None
        except LlmClientError as exc:
            if exc.status is not None:
                actual = 0.0
            raise
        finally:
            if not sent:
                self.ledger.settle(reserved, 0.0)
            else:
                self.ledger.settle(reserved, actual if actual is not None else unknown_cost)

    @staticmethod
    def _log_failure(point: str, result: LlmResult) -> None:
        if not result.ok:
            # 공급자 오류 원문은 앱에 안 보내고 로그에만 (프롬프트 · 키는 reason에 없음)
            log.warning(
                "[ai] %s %s request_id=%s attempts=%d %s",
                point,
                result.code,
                result.call.request_id or "-",
                result.call.attempts,
                result.reason or "",
            )

    async def _record(
        self,
        point: str,
        result: LlmResult,
        user_id: str,
        session_id: str | None,
        record_io: Callable[[LlmResult], Any] | None,
    ) -> None:
        try:
            await self.recorder(
                result.call,
                user_id=user_id,
                session_id=session_id,
                io=record_io(result) if record_io else None,
            )
        except Exception as exc:  # noqa: BLE001 — 기록 실패가 답을 버리지 않게
            log.error("ai_calls 기록 실패 point=%s: %s", point, type(exc).__name__)

    @staticmethod
    def _setup_problems(request: LlmRequest, cache_system: bool) -> list[str]:
        out = []
        if request.max_tokens < 1:
            out.append(f"max_tokens는 1 이상 정수 ({request.max_tokens})")
        if not js_trim(request.user):
            out.append("user 글이 비어 있음")
        if cache_system and not js_trim(request.system):
            out.append("system 글이 비어 있음")
        out.extend(f"{problem} (400)" for problem in api_limit_problems(request.schema))
        return out

    @staticmethod
    def _failed(record: AiCallRecord, code: str, reason: str) -> LlmResult:
        record.ok, record.error_code = False, code
        safety.note_fallback("llm_guide")  # 정해진 안내 문구로
        return LlmResult(False, record, code=code, message=FAIL_MESSAGES[code], reason=reason[:REASON_MAX])

    async def _send(
        self,
        point: str,
        request: LlmRequest,
        record: AiCallRecord,
        user_id: str,
        gate: CallGate | None,
    ) -> LlmResult:
        turn = point in config.LLM_TURN_POINTS
        with safety.request_budget(config.TURN_SECONDS if turn else None):
            run = _Run(self, point, request, record, turn, gate=gate)
            reserved = run.estimate(request.model)[0]
            blocked = await self.ledger.start(user_id, reserved)
            if blocked is not None:
                run.flag(f"quota:{blocked}")
                return self._failed(record, "RATE_LIMITED", f"비용 · 횟수 상한({blocked})에 닿아 보내지 않음")
            started = self._clock()
            outcome = await run.run(reserved)
        if outcome.gate is not None:
            return self._blocked(run, outcome.gate, started)
        return self._finish(run, outcome, started)

    def _blocked(self, run: _Run, verdict: dict[str, Any], started: float) -> LlmResult:
        """사용량 관문이 처음 보내기 전에 막음 (llm.ts: attempts 0 · flags quota:범위)"""
        record = run.record
        record.latency_ms = max(0, round((self._clock() - started) * 1000))
        run.flag(f"quota:{verdict['scope']}")
        return self._failed(record, "RATE_LIMITED", _gate_reason(verdict))

    def _finish(self, run: _Run, outcome: _Outcome, started: float) -> LlmResult:
        """결과 하나를 기록 칸에 옮겨 LlmResult로 (llm.ts makeCall)"""
        record = run.record
        record.latency_ms = max(0, round((self._clock() - started) * 1000))
        record.model = (outcome.response.model if outcome.response else None) or outcome.model
        record.stop_reason = outcome.response.stop_reason if outcome.response else None
        record.request_id = outcome.request_id
        if outcome.response and outcome.response.usage:
            usage = outcome.response.usage
            record.input_tokens = usage.input_tokens
            record.output_tokens = usage.output_tokens
            record.cache_read_tokens = usage.cache_read_tokens
            record.thinking_tokens = usage.thinking_tokens
        if record.cost_usd is not None:
            record.cost_usd = round(record.cost_usd, 9)
        if outcome.ok:
            run.flag(*outcome.flags)
            record.ok = True
            return LlmResult(True, record, data=outcome.data)
        run.flag(*outcome.flags)
        return self._failed(record, outcome.code or "UPSTREAM", outcome.reason)
