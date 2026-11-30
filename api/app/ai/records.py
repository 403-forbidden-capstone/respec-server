"""ai_calls 표 (본 레포) — 호출마다 한 줄 쓰기 · 오늘 쓴 비용 읽기. 서버 키(service_role)로만

record_call = 관문이 지점 호출마다 부름, record_calls = 본 레포 `_shared/ai/session.ts` recordCalls (부른 쪽이 만든 시각 · 여러 줄)

쓰기가 실패해도 AI 답은 그대로 씀(로그에는 지점 · 오류 코드만). 비용 읽기는 cost_usd · created_at 칸만 — io · user_id · session_id는 안 읽음.
"""

import logging
from datetime import datetime
from typing import Any

from ..shared.js import to_iso
from ..shared.supabase import Db, create_service_client
from .llm_types import AiCallRecord

log = logging.getLogger("respec.ai")

TABLE = "ai_calls"
PAGE_ROWS = 1000  # PostgREST가 한 번에 주는 최대 줄 수 (Supabase max_rows 기본값) — limit을 크게 줘도 잘림
MAX_PAGES = 20


def row_of(record: AiCallRecord, *, user_id: str, session_id: str | None, io: Any) -> dict[str, Any]:
    row = record.row()
    if row["cost_usd"] is not None:
        row["cost_usd"] = round(row["cost_usd"], 6)  # numeric(10,6)
    return {**row, "user_id": user_id, "session_id": session_id, "io": io}


async def record_call(
    record: AiCallRecord,
    *,
    user_id: str,
    session_id: str | None = None,
    io: Any = None,
    db: Db | None = None,
) -> bool:
    result = (
        await (db or create_service_client())
        .from_(TABLE)
        .insert(row_of(record, user_id=user_id, session_id=session_id, io=io))
    )
    if result.error:
        log.error("ai_calls 쓰기 실패 point=%s code=%s", record.point, result.error.get("code") or "-")
        return False
    return True


async def spent_since(since: datetime, db: Db | None = None) -> float:
    """since 뒤 호출의 비용 합 — 시각순으로 이어 읽음. 못 읽으면 RuntimeError"""
    client = db or create_service_client()
    total, after = 0.0, None
    for _ in range(MAX_PAGES):
        query = (
            client.from_(TABLE)
            .select("cost_usd, created_at")
            .gte("created_at", to_iso(since))
            .not_("cost_usd", "is", None)
        )
        if after is not None:
            query = query.gt("created_at", after)
        result = await query.order("created_at").limit(PAGE_ROWS)
        if result.error or not isinstance(result.data, list):
            raise RuntimeError("ai_calls 읽기 실패")
        total += sum(float(row.get("cost_usd") or 0) for row in result.data)
        if len(result.data) < PAGE_ROWS:
            break
        after = result.data[-1]["created_at"]
    return total
