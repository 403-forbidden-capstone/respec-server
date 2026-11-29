"""suggestion-apply — 본 레포 Edge `suggestion-apply/index.ts`의 서버판 (`POST /fn/suggestion-apply`, ALG-07 · 안건 D111 · D23 A)

  요청: { suggestion_id, action: APPLY | EDIT | IGNORE | REVERT, minutes? } · 응답: { suggestion_id, status, advance, ring_packages, moved_alarm_ids }
  읽기는 부른 사람의 RLS, 쓰기는 service_role(사용자로 좁힘). 본문은 shared/suggest_apply.py
순서도 Edge와 같음: 로그인 확인(401) → 입력 검사(400) → 적용.
"""

from datetime import UTC, datetime

from fastapi import APIRouter, Request

from ..core.auth import CurrentUser
from ..core.read import Reader, read_json
from ..shared.auth import bearer_of
from ..shared.suggest_apply import ApplyCtx, read_apply_request, run_suggest_apply
from ..shared.supabase import create_service_client, create_user_client

router = APIRouter()


def _now() -> datetime:
    """new Date() — 밀리초 단위"""
    now = datetime.now(UTC)
    return now.replace(microsecond=now.microsecond // 1000 * 1000)


@router.post("/fn/suggestion-apply")
async def suggestion_apply(request: Request, user: CurrentUser) -> dict:
    root = Reader.root(read_json(await request.body()))
    ask = read_apply_request(root)
    root.finish()
    ctx = ApplyCtx(
        db=create_user_client(bearer_of(request)),
        write=create_service_client(),
        user_id=user.user_id,
        now=_now(),
    )
    return await run_suggest_apply(ctx, ask)
