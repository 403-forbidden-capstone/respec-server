"""본 레포 supabase/functions/_shared/ai/tts.ts의 서버판 — Gemini TTS 한 번: 문장 하나를 정한 목소리 · 발화 지시로 WAV(24kHz · 모노 · 16비트)로 받음

Interactions API (POST /v1beta/interactions): input[].content[] 글 조각의 annotations에 speech_metadata.style, generation_config.speech_config[].voice,
  response_format audio. 응답 steps[] 중 model_output의 content[] audio 조각 data(base64). 소리 크기는 폰의 알람 볼륨이 정함.
Edge와 다른 것(서버 안전장치): 관문 call_direct를 지남 — 차단기 · 동시 수 · 비용 상한 · 요청 마감. 막히면 LlmClientError(상한 · 동시 수 = rate_limit,
  차단기 = overloaded) → 부른 쪽의 기존 실패 길. 키(x-goog-api-key) · 문장은 로그에 안 남김.
"""

from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from ..ai.gateway import LlmGateway
from ..ai.gemini import kind_of_status
from ..ai.llm_types import LlmClientError
from ..core import safety
from ..core.config import Settings
from ..core.read import js_trim
from ..shared.js import js_json

URL = "https://generativelanguage.googleapis.com/v1beta/interactions"
TTS_TIMEOUT_MS = 30_000

# TtsRequest = {model, text, voice, style} · TtsAudio = {mime, data(base64)}
Tts = Callable[[dict[str, str]], Awaitable[dict[str, str]]]


def tts_body(req: dict[str, str]) -> dict[str, Any]:
    return {
        "model": req["model"],
        "input": [
            {
                "type": "user_input",
                "content": [
                    {
                        "type": "text",
                        "text": req["text"],
                        "annotations": [{"type": "speech_metadata", "style": req["style"]}],
                    }
                ],
            }
        ],
        "response_format": {"type": "audio"},
        "generation_config": {"speech_config": [{"voice": req["voice"]}]},
    }


def _get(value: Any, key: str) -> Any:
    return value.get(key) if isinstance(value, dict) else None


def audio_of(body: Any) -> dict[str, Any] | None:
    """응답에서 마지막 오디오 조각. 없으면 None (모양이 이상한 응답은 Edge에서 TypeError — 서버는 None, 둘 다 'unknown' 실패)"""
    steps = _get(body, "steps")
    parts: list[Any] = []
    for step in steps if isinstance(steps, list) else []:
        if _get(step, "type") != "model_output":
            continue
        content = _get(step, "content")
        if content is None:
            continue
        parts.extend(content if isinstance(content, list) else [content])
    found = [
        p
        for p in parts
        if _get(p, "type") == "audio" and isinstance(_get(p, "data"), str) and len(p["data"]) > 0
    ]
    if not found:
        return None
    audio = found[-1]
    mime = audio.get("mime_type")
    return {"mime": "audio/wav" if mime is None else mime, "data": audio["data"]}


def _clip(text: str, units: int) -> str:
    """JS text.slice(0, units) — UTF-16 단위"""
    return text.encode("utf-16-le", errors="surrogatepass")[: units * 2].decode("utf-16-le", errors="replace")


def create_tts(
    api_key: str,
    client: httpx.AsyncClient,
    timeout_ms: int = TTS_TIMEOUT_MS,
    *,
    llm: LlmGateway,
    user_id: str,
) -> Tts:
    async def tts(req: dict[str, str]) -> dict[str, str]:
        async def send(seconds: float) -> dict[str, str]:
            try:
                response = await client.post(
                    URL,
                    headers={"x-goog-api-key": api_key, "content-type": "application/json"},
                    content=js_json(tts_body(req)).encode("utf-8", errors="replace"),
                    timeout=safety.http_timeout(seconds),
                )
            except httpx.TimeoutException:
                raise LlmClientError("timeout", "Gemini TTS 시간 초과") from None
            except (httpx.HTTPError, httpx.InvalidURL, UnicodeError) as exc:
                raise LlmClientError("connection", type(exc).__name__) from None
            if not response.is_success:
                text = response.text
                raise LlmClientError(
                    kind_of_status(response.status_code, text),
                    _clip(text, 300),
                    status=response.status_code,
                )
            audio = audio_of(
                response.json()
            )  # JSON이 아니면 예외 그대로 (Edge res.json()과 같음 → 'unknown')
            if audio is None:
                raise LlmClientError("unknown", "응답에 음성이 없어요")
            return audio

        return await llm.call_direct(
            req["model"],
            send,
            user_id=user_id,
            timeout=timeout_ms / 1000,
            input_chars=len(req["text"]) + len(req["style"]),
        )

    return tts


def tts_from_settings(
    settings: Settings,
    client: httpx.AsyncClient,
    llm: LlmGateway,
    user_id: str,
    timeout_ms: int = TTS_TIMEOUT_MS,
) -> Tts | None:
    """Edge의 `getEnv('GEMINI_API_KEY') ? createTts(key) : null` — 서버는 설정의 키 (앞뒤 공백 지우고 비면 없음)"""
    secret = settings.gemini_api_key
    key = js_trim(secret.get_secret_value()) if secret is not None else ""
    return create_tts(key, client, timeout_ms, llm=llm, user_id=user_id) if key else None
