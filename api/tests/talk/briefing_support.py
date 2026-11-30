"""브리핑 흐름 시험 도구 — 가짜 Gemini(대본 = 가짜 LlmClient, 음성 = httpx MockTransport) · 가짜 DB. 진짜 Gemini는 부르지 않음"""

import asyncio
import json

import httpx

from app.ai.gateway import LlmGateway
from app.ai.llm_types import LlmResponse, Usage
from app.shared.briefing_handler import brief_alarm
from app.shared.js import from_ms, to_iso, utc_ms
from app.talk.tts import create_tts
from tests.fake_db import FakeDb

A = "11111111-1111-4111-8111-111111111111"
B = "22222222-2222-4222-8222-222222222222"
SCRIPTS = {
    "level1": "좋은 아침이에요. 오늘 오전 10시에 팀플 발표가 있어요.",
    "level2": "일어날 시간이에요. 오전 10시 팀플 발표 잊지 마세요.",
    "level3": "이제 정말 일어나야 해요. 오전 10시 팀플 발표예요.",
    "level4": "지금 바로 일어나요. 오전 10시 팀플 발표예요.",
}


def kst_ms(d: int, h: int, m: int = 0) -> int:
    return utc_ms(2026, 10, d, h - 9, m)


def kst(d: int, h: int, m: int = 0) -> str:
    return to_iso(from_ms(kst_ms(d, h, m)))


class FakeGemini:
    """script = 대본(글) 호출 수, tts = 음성 호출에 보낸 본문"""

    def __init__(self, *, tts_ok: bool = True) -> None:
        self.script = 0
        self.script_requests: list = []
        self.tts: list[str] = []
        self.tts_ok = tts_ok

    async def create(self, request, *, timeout):
        self.script += 1
        self.script_requests.append(request)
        return LlmResponse(
            text=json.dumps(SCRIPTS, ensure_ascii=False),
            stop_reason="end_turn",
            usage=Usage(input_tokens=10, output_tokens=10),
        )

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.tts.append(request.content.decode("utf-8"))
        if not self.tts_ok:
            return httpx.Response(500, json={"error": {"message": "tts off in test"}})
        return httpx.Response(
            200,
            json={
                "steps": [
                    {
                        "type": "model_output",
                        "content": [{"type": "audio", "mime_type": "audio/wav", "data": "UklGRg=="}],
                    }
                ]
            },
        )


def brief(db: FakeDb, gemini: FakeGemini, user: str, body, *, kinds=("WAKE",), now_ms: int | None = None):
    """brief_alarm 한 번 — now_ms = Date.now 흉내 (없으면 db.now)"""

    async def go():
        llm = LlmGateway(gemini)
        async with httpx.AsyncClient(transport=httpx.MockTransport(gemini.handler)) as http:
            clock = (lambda: now_ms) if now_ms is not None else (lambda: int(db.now.timestamp() * 1000))
            return await brief_alarm(
                {
                    "userId": user,
                    "db": db,
                    "service": db,
                    "kinds": list(kinds),
                    "function": "alarm-briefing",
                    "llm": llm,
                    "tts": create_tts("test-key", http, llm=llm, user_id=user),
                    "now": clock,
                },
                body,
            )

    return asyncio.run(go())
