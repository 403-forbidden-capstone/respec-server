"""본 레포 `_shared/ai/gemini.ts`의 서버판 — Gemini generateContent REST (SDK 없이 httpx)

키(env GEMINI_API_KEY)는 머리글 x-goog-api-key로만. 로그 · 오류 글에 키 · 프롬프트 · 사용자 글을 안 남김.
"""

import contextlib
import json
import re
from typing import Any

import httpx

from ..core import safety
from ..shared.js import escape_surrogates
from .llm_types import LlmClientError, LlmRequest, LlmResponse, Usage

BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"
_THINKING_LEVEL = {"low": "low", "medium": "medium", "high": "high", "xhigh": "high", "max": "high"}
_REFUSAL = frozenset(["SAFETY", "RECITATION", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "IMAGE_SAFETY"])


def to_body(request: LlmRequest) -> dict[str, Any]:
    parts: list[dict[str, Any]] = [
        {"inlineData": {"mimeType": image.media_type, "data": image.data}} for image in request.images
    ]
    parts.append({"text": request.user})
    return {
        "systemInstruction": {"parts": [{"text": request.system}]},
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {
            "maxOutputTokens": request.max_tokens,
            "responseMimeType": "application/json",
            "responseJsonSchema": request.schema,
            "thinkingConfig": {"thinkingLevel": _THINKING_LEVEL[request.effort]},
        },
    }


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def from_body(body: Any, model: str) -> LlmResponse:
    body = _dict(body)
    candidates = body.get("candidates") if isinstance(body.get("candidates"), list) else []
    candidate = _dict(candidates[0] if candidates else None)
    block = _dict(body.get("promptFeedback")).get("blockReason")
    finish = candidate.get("finishReason")
    if block:
        stop = "refusal"
    elif finish == "STOP":
        stop = "end_turn"
    elif finish == "MAX_TOKENS":
        stop = "max_tokens"
    elif finish in _REFUSAL:
        stop = "refusal"
    else:
        stop = finish  # 그 밖의 값은 BAD_OUTPUT
    parts = _dict(candidate.get("content")).get("parts")
    text = "".join(
        p["text"]
        for p in (parts if isinstance(parts, list) else [])
        if isinstance(p, dict) and not p.get("thought") and isinstance(p.get("text"), str)
    )
    usage = None
    meta = body.get("usageMetadata")
    if isinstance(meta, dict):
        cached = meta.get("cachedContentTokenCount") or 0
        thoughts = meta.get("thoughtsTokenCount") or 0
        prompt = meta.get("promptTokenCount")
        usage = Usage(
            input_tokens=None if prompt is None else prompt - cached,
            output_tokens=(meta.get("candidatesTokenCount") or 0) + thoughts,
            cache_read_tokens=cached,
            thinking_tokens=thoughts,
        )
    return LlmResponse(
        text=text,
        stop_reason=stop,
        usage=usage,
        model=body.get("modelVersion") or model,
        request_id=body.get("responseId"),
        refusal_category=(block or finish) if stop == "refusal" else None,
    )


def kind_of_status(status: int, message: str) -> str:
    if status == 400:
        return "auth" if re.search("api key", message, re.IGNORECASE) else "bad_request"
    known = {
        401: "auth",
        403: "permission",
        404: "not_found",
        413: "too_large",
        429: "rate_limit",
        503: "overloaded",
    }
    if status in known:
        return known[status]
    return "server" if status >= 500 else "unknown"


def retry_delay_seconds(error: Any) -> float | None:
    """429 본문의 RetryInfo.retryDelay ("17s" · "0.5s") → 초"""
    details = _dict(error).get("details")
    for detail in details if isinstance(details, list) else []:
        delay = _dict(detail).get("retryDelay")
        if isinstance(delay, str):
            matched = re.fullmatch(r"(\d+(?:\.\d+)?)s", delay)
            return float(matched.group(1)) if matched else None
    return None


class GeminiClient:
    def __init__(self, api_key: str, client: httpx.AsyncClient) -> None:
        self._key = api_key
        self._client = client

    async def create(self, request: LlmRequest, *, timeout: float) -> LlmResponse:
        # 모델 이름은 env에서 옴 — 주소를 벗어나지 않는 글자만
        if not re.fullmatch(r"[A-Za-z0-9._-]+", request.model):
            raise LlmClientError("bad_request", "모델 이름이 틀림")
        try:
            response = await self._client.post(
                f"{BASE_URL}/{request.model}:generateContent",
                headers={"x-goog-api-key": self._key, "content-type": "application/json"},
                content=escape_surrogates(json.dumps(to_body(request), ensure_ascii=False)).encode("utf-8"),
                timeout=safety.http_timeout(timeout),
            )
        except httpx.TimeoutException:
            raise LlmClientError("timeout", "Gemini 시간 초과") from None
        except (httpx.NetworkError, httpx.RemoteProtocolError, httpx.ProxyError) as exc:
            raise LlmClientError("connection", type(exc).__name__) from None
        except (httpx.HTTPError, httpx.InvalidURL, UnicodeError) as exc:
            raise LlmClientError("unknown", type(exc).__name__) from None
        if not response.is_success:
            error: Any = None
            with contextlib.suppress(ValueError):
                error = _dict(response.json()).get("error")
            message = _dict(error).get("message")
            message = message if isinstance(message, str) else response.text[:200]
            retry_after = retry_delay_seconds(error)
            if retry_after is None:
                try:
                    header = response.headers.get("retry-after")
                    retry_after = float(header) if header else None
                except ValueError:
                    retry_after = None
            raise LlmClientError(
                kind_of_status(response.status_code, message),
                message,
                status=response.status_code,
                retry_after=retry_after,
            )
        try:
            body = response.json()
        except ValueError:
            raise LlmClientError("unknown", "Gemini 응답이 JSON이 아님") from None
        return from_body(body, request.model)
