"""LLM 요청 · 응답 · 오류 · 결과 모양 — 본 레포 `_shared/ai/llm.ts`의 타입

결과는 던지지 않는 값: LlmResult.ok로 가르고, 실패면 부르는 쪽이 AI 칸만 비우고 나머지는 그대로 진행.
"""

from dataclasses import asdict, dataclass, field
from typing import Any, Protocol

# 공급자 오류 종류 (LlmClientError.kind)
#   rate_limit(429) · overloaded(503) · server(5xx) · timeout · connection · bad_request(400) · auth(401) · permission(403)
#   · not_found(404) · too_large(413) · billing · unknown
ERROR_KINDS = (
    "rate_limit",
    "overloaded",
    "server",
    "timeout",
    "connection",
    "bad_request",
    "auth",
    "permission",
    "not_found",
    "too_large",
    "billing",
    "unknown",
)


class LlmClientError(Exception):
    def __init__(
        self,
        kind: str,
        message: str,
        *,
        status: int | None = None,
        request_id: str | None = None,
        retry_after: float | None = None,  # 초
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.status = status
        self.request_id = request_id
        self.retry_after = retry_after


@dataclass(frozen=True)
class LlmImage:
    media_type: str  # image/jpeg · png · webp · gif
    data: str  # base64 (data: 머리말 없이)


@dataclass(frozen=True)
class LlmRequest:
    model: str
    max_tokens: int
    system: str
    user: str
    schema: dict[str, Any]  # API 변형 (schema.to_api_schema)
    effort: str
    images: tuple[LlmImage, ...] = ()


@dataclass(frozen=True)
class Usage:
    input_tokens: int | None = None  # 캐시 읽기를 뺀 값
    output_tokens: int | None = None  # 생각 토큰 포함
    cache_read_tokens: int | None = None
    thinking_tokens: int | None = None


@dataclass(frozen=True)
class LlmResponse:
    text: str  # 생각 조각을 뺀 답 글
    stop_reason: str | None  # end_turn · max_tokens · refusal · 그 밖
    usage: Usage | None = None
    model: str | None = None  # 응답에 적힌 모델
    request_id: str | None = None
    refusal_category: str | None = None


class LlmClient(Protocol):
    async def create(self, request: LlmRequest, *, timeout: float) -> LlmResponse:
        """실패는 LlmClientError로 던짐. timeout(초) 안에 못 받으면 부르는 쪽이 끊음"""
        ...


# 실패 코드 — ai_calls.error_code
#   NOT_CONFIGURED 키 없음 · TIMEOUT · RATE_LIMITED(공급자 429 · 우리 비용 · 횟수 상한) · UPSTREAM · AUTH · BAD_REQUEST(우리 요청)
#   · REFUSED · TRUNCATED · BAD_OUTPUT · CIRCUIT_OPEN(차단기) · OVERLOADED(동시 수 · 줄)
FAIL_MESSAGES: dict[str, str] = {
    "NOT_CONFIGURED": "AI가 아직 준비되지 않았어요",
    "TIMEOUT": "AI 응답이 늦어요. 잠시 후 다시 시도해 주세요",
    "RATE_LIMITED": "AI 요청이 몰렸어요. 잠시 후 다시 시도해 주세요",
    "UPSTREAM": "AI가 지금 답하지 못해요",
    "AUTH": "AI 연결 설정에 문제가 있어요",
    "BAD_REQUEST": "AI 요청을 처리하지 못했어요",
    "REFUSED": "AI가 이 내용에는 답하지 못해요",
    "TRUNCATED": "AI 답이 중간에 끊겼어요",
    "BAD_OUTPUT": "AI 답을 읽지 못했어요",
    "CIRCUIT_OPEN": "AI가 지금 답하지 못해요",
    "OVERLOADED": "AI 요청이 몰렸어요. 잠시 후 다시 시도해 주세요",
}


@dataclass
class AiCallRecord:
    """ai_calls 표 한 줄과 같은 칸 (user_id · session_id · io · created_at은 records.py가 붙임)"""

    point: str
    prompt_id: str
    prompt_version: str
    model: str  # 답한 모델 (없으면 처음 부른 모델)
    ok: bool = False
    error_code: str | None = None
    latency_ms: int = 0  # 첫 시도부터 끝까지 (다시 · 대체 · 헤징 포함)
    attempts: int = 0  # 보낸 요청 수 (안 보냈으면 0)
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    thinking_tokens: int | None = None
    cost_usd: float | None = None  # 답을 받은 요청들의 합. 하나도 못 받았으면 None
    stop_reason: str | None = None
    request_id: str | None = None
    flags: list[str] = field(
        default_factory=list
    )  # hedge · hedge_win · fallback · stray_script(_fixed) · quota:*

    def row(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class LlmResult:
    ok: bool
    call: AiCallRecord
    data: Any = None  # 성공: 스키마를 통과한 답
    code: str | None = None  # 실패: 코드
    message: str | None = None  # 실패: 화면에 보여 줘도 되는 정해진 안내 문구
    reason: str | None = None  # 실패: 개발자용 까닭 (로그에만, 300자)
    user: str | None = None  # call_point가 채운 user 글 (보낸 그대로 — ai_calls.io의 input)
