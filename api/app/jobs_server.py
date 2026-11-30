"""서버 모드(server)에서 돌 작업 본문 — 본 레포 Edge `wake-check` · `suggestion-generate`의 index.ts를 옮긴 것 (기준 d5fa55cd),
`voice-commit`의 index.ts 서비스 키 길(자동 정리)

스케줄러가 부름 (앱이 부르지 않음): 키 확인(requireServiceCall · isServiceCall)은 Edge 쪽 일이라 여기엔 없음.
돌려주는 값은 Edge 응답과 같은 JSON 모양 (dict):
  run_wake_check             → { checked, recorded, pushed, claimed, nudged, receipts: { checked, tokensRemoved, expired } }
  run_suggestion_generate    → { candidates, created, skipped, routine: { users, created, skipped } }
  run_voice_commit           → { pending, waiting, done, errors, left } (Edge는 202만 답하고 이 값을 로그에 남김)
`db`는 서비스 키 클라이언트(`app.shared.supabase.create_service_client()`, Edge의 createServiceClient와 같음).

연결 자리 (아직 안 함 — 스케줄러 · jobs.py 모드 로직은 이 PR에서 안 바꿈):
  `app/jobs.py`의 `Job("wake-check", …)` · `Job("suggestion-generate", …)`에 `server=` 손잡이로 연결.
  Job.Handler는 동기 `(Db, datetime) -> str | None`이므로, 연결할 때 `asyncio.run(run_wake_check(create_service_client(), now))`로 감싸고
  결과를 한 줄 요약(로그에 안 남길 값 없이 수만)으로 줄이는 어댑터가 필요함. 실패는 예외로 올려야 스케줄러가 성공 기록을 안 함.
"""

import logging
import os
from datetime import datetime
from typing import Any

from .ai import setup as ai_setup
from .ai.gateway import CallGate, LlmGateway
from .core.errors import AppError
from .shared import supabase as shared_supabase
from .shared.env import get_settings
from .shared.notify import NotifyOptions
from .shared.push_receipts import run_receipt_check
from .shared.routine_run import run_routine_suggest
from .shared.suggest_run import run_suggest
from .shared.supabase import Db
from .shared.wake import run_wake_check as run_wake_check_body
from .talk.auto_commit import run_auto_commit

log = logging.getLogger("respec.scheduler")

# 스케줄러 프로세스의 LLM 관문 — 비용 장부 · 프롬프트 판이 프로세스 동안 이어지게 하나만 (공용 httpx 클라이언트에 묶임)
_gateway: dict[str, Any] = {"client": None, "gateway": None}


def _expo_access_token() -> str | None:
    """Edge getEnv('EXPO_ACCESS_TOKEN') — 앞뒤 공백을 지우고 비면 없는 것"""
    value = (os.environ.get("EXPO_ACCESS_TOKEN") or "").strip()
    return value or None


async def run_wake_check(db: Db, now: datetime, *, push: NotifyOptions | None = None) -> dict[str, Any]:
    """wake-check/index.ts — MISSED 기록 · 푸시, 이어서 영수증 확인.
    MISSED 기록이 실패해도 영수증 확인은 돌리고(서로 안 막음), 실패는 그 뒤에 그대로 던짐.
    push는 시험이 Expo 주소를 가짜로 바꿔 끼우는 자리 (기본: env의 EXPO_ACCESS_TOKEN + 실제 Expo)"""
    options = push or NotifyOptions(access_token=_expo_access_token())
    wake: dict[str, int] | None = None
    failure: Exception | None = None
    try:
        wake = await run_wake_check_body(db, now, push=options)
    except Exception as e:  # noqa: BLE001
        failure = e
    receipts = await run_receipt_check(
        db, now, access_token=options.access_token, fetch_impl=options.fetch_impl
    )
    if failure is not None:
        raise failure
    return {**(wake or {}), "receipts": receipts}


def scheduler_gateway() -> LlmGateway:
    """실행 중인 이벤트 루프 안에서 부를 것 (스케줄러: async_runtime이 넣어 둔 클라이언트). 클라이언트가 바뀌면 새로 만듦"""
    client = shared_supabase._http()
    if _gateway["client"] is not client:
        _gateway.update(client=client, gateway=ai_setup.create_gateway(get_settings(), client))
    return _gateway["gateway"]


async def close_gateway() -> None:
    """스케줄러 종료 때 — 뒤에서 도는 프롬프트 판 읽기를 정리"""
    gateway = _gateway["gateway"]
    _gateway.update(client=None, gateway=None)
    if gateway is not None:
        await ai_setup.close(gateway)


async def run_voice_commit(
    db: Db,
    now: datetime,
    *,
    llm: LlmGateway,
    quota: CallGate | None = None,
    io_user_ids: list[str] | None = None,
) -> dict[str, Any]:
    """voice-commit/index.ts 서비스 키 길 — 자동 정리 한 번 (talk/auto_commit.py). 서버 성공 기록을 남기면 pg_cron이 Edge를
    안 부르므로, 일을 못 한 회차는 예외로 올림: AI 키가 없음(Edge는 아무것도 안 하고 202) · 시도한 정리가 모두 실패"""
    if llm.client is None:
        raise AppError("NOT_CONFIGURED", "AI가 아직 준비되지 않았어요")
    out = await run_auto_commit(
        {"service": db, "llm": llm, "quota": quota, "ioUserIds": io_user_ids or [], "now": lambda: now}
    )
    if out["errors"] and not out["done"]:
        codes = ",".join(sorted({e["code"] for e in out["errors"]}))  # 세션 번호는 안 찍음
        log.warning(
            "자동 정리가 모두 실패 errors=%d codes=%s left=%d", len(out["errors"]), codes, out["left"]
        )
        raise AppError("INTERNAL", "자동 정리가 모두 실패했어요")
    return out


async def run_suggestion_generate(db: Db, now: datetime) -> dict[str, Any]:
    """suggestion-generate/index.ts — 알람 조정 제안 만들기, 이어서 루틴 제안 (같은 18:00, 예약 하나. 앞이 실패하면 뒤는 안 함)"""
    alarm = await run_suggest(db, now)
    return {**alarm, "routine": await run_routine_suggest(db, now)}
