"""본 레포 supabase/functions/_shared/briefing-refresh.ts의 서버판 — 백그라운드 브리핑 갱신(#515)

이 기상 알람의 전날 대화가 아직 새벽 정리(구조화) 전인지 보고, 그렇다면 폰이 다시 받을 시각을 정함.
"정리 전" 판단은 자동 정리(talk/auto_commit.py)와 같은 식 — 그 배치가 실제로 정리할 구간만 기다림.
"""

from ..talk.auto_commit import due_at, needs_commit, retry_at
from .db import must
from .js import js_max
from .supabase import Db

# 자동 정리는 pg_cron 10분마다 + 정리 한 번 T2 · T5 1분 안팎 → 정리 예정 시각 10분 뒤에 다시 봄 (04:00 정리 → 04:10)
COMMIT_LAG_MS = 10 * 60_000


async def briefing_refresh_at(service: Db, user_id: str, review: str, now_ms: float) -> float | None:
    """기준일 review(= 알람 날 − 1)의 대화 중 자동 정리를 기다리는 구간이 있으면 다시 받을 시각(ms), 없으면 None
    정리 예정(실패 뒤 쉬는 중이면 그 끝) + 10분. 이미 지났는데 아직이면 지금 + 10분. 여러 구간이면 가장 늦은 것"""
    rows = (
        must(
            "refresh sessions",
            await service.from_("conversation_sessions")
            .select("server_state")
            .eq("user_id", user_id)
            .eq("session_type", "BEFORE_SLEEP")
            .is_("ended_at", None)
            .eq("server_state->day->>review", review),
        )
        or []
    )
    at: float | None = None
    for row in rows:
        st = row.get("server_state")
        v = st.get("v") if isinstance(st, dict) else None
        if type(v) not in (int, float) or v != 1 or not needs_commit(st):
            continue
        ready = js_max(due_at(st["day"].get("review")), retry_at(st))
        nxt = js_max(ready + COMMIT_LAG_MS, now_ms + COMMIT_LAG_MS)
        at = js_max(nxt if at is None else at, nxt)
    return at


def hold_gemini(review: str, now_ms: float, refresh_at: float | None) -> bool:
    """지금 Gemini(대본 · 음성)를 아직 부르지 않을지 — 알람 날 새벽 4시 전이거나 정리를 기다리는 대화가 있으면 True"""
    return now_ms < due_at(review) or refresh_at is not None
