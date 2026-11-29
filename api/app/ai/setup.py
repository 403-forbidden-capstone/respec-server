"""관문 조립 — 앱 시작 때(main) 한 번. 키가 없으면 호출 0번으로 NOT_CONFIGURED (Edge AI는 그대로 돎)"""

import httpx

from ..core.config import Settings
from ..core.read import js_trim
from ..core.safety import config
from .cost import DailyLedger
from .gateway import LlmGateway, Models
from .gemini import GeminiClient
from .prompt_store import PromptStore, github_download, no_pins, read_pins
from .records import record_call, spent_since


def create_gateway(settings: Settings, http: httpx.AsyncClient) -> LlmGateway:
    secret = settings.gemini_api_key
    key = js_trim(secret.get_secret_value()) if secret is not None else ""
    primary = (settings.gemini_text_model or "").strip() or config.LLM_PRIMARY_MODEL
    fallback = (settings.gemini_fallback_model or "").strip() or config.LLM_FALLBACK_MODEL
    # DB(서버 키)가 있어야 기록 · 오늘 비용 읽기 · 프롬프트 판 읽기
    has_db = settings.supabase_secret_key is not None
    return LlmGateway(
        GeminiClient(key, http) if key else None,
        models=Models(primary, None if fallback == primary else fallback),
        ledger=DailyLedger(load_spent=spent_since if has_db else None),
        recorder=record_call if has_db else None,
        prompts=PromptStore(read=read_pins if has_db else no_pins, download=github_download(http)),
    )


async def refresh(gateway: LlmGateway) -> None:
    """프롬프트 판을 때가 됐으면 다시 읽고 잠깐 기다림 — /ops/summary가 LLM 호출 없이도 지금 판을 보이게"""
    if isinstance(gateway.prompts, PromptStore):
        await gateway.prompts.ensure_fresh(wait=True)


async def close(gateway: LlmGateway) -> None:
    if isinstance(gateway.prompts, PromptStore):
        await gateway.prompts.close()


def snapshot(gateway: LlmGateway) -> dict:
    """/ops/summary용 — 설정 여부 · 모델 이름 · 오늘 비용 합계 · 프롬프트 판 (키 · 사용자 id · 프롬프트 글 없음)"""
    store = gateway.prompts
    return {
        "configured": gateway.client is not None,
        "primary": gateway.models.primary,
        "fallback": gateway.models.fallback,
        "budget": gateway.ledger.snapshot(),
        "prompts": store.snapshot() if isinstance(store, PromptStore) else None,
    }
