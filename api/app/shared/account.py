"""본 레포 supabase/functions/_shared/account.ts의 서버판 (기준 9b83edcd) — 계정 삭제의 본문

본인만: 요청에 사용자 id를 받지 않고(보내면 로그인한 사람 것과 같아야 함, 다르면 403) 로그인한 사람의 계정만 지움
순서: ① DB 함수 prepare_account_delete(개인 약속 삭제 · 모든 그룹 나가기 · 푸시 토큰 삭제) ② 계정(auth.admin.deleteUser) 삭제
중간에 실패하면 다시 부르면 이어서 끝남. 연결(로그인 확인 · 본문 읽기)은 routers/account_delete.py
"""

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from ..core.errors import AppError
from ..core.read import Reader, js_trim, read_json
from .auth_admin import DELETE_TIMEOUT_SECONDS, AuthApiError
from .db import safe_db_message
from .supabase import Db

log = logging.getLogger("respec.account")

DeleteUser = Callable[[str], Awaitable[AuthApiError | None]]


def read_account_delete_request(root: Reader, caller_id: str) -> None:
    """요청 읽기: 비어 있거나 {}이면 본인. userId를 같이 보내면 로그인한 사람 것이어야 함"""
    user_id = root.uuid("userId")
    root.finish()
    if user_id is not None and user_id.lower() != caller_id.lower():
        raise AppError("FORBIDDEN", "내 계정만 삭제할 수 있어요")


def read_account_delete_body(raw: bytes, caller_id: str) -> None:
    """본문이 아예 없거나 공백뿐이면 {}로 받음(앱은 본문 없이 부름), 있으면 JSON이어야 하고(아니면 400) 위 검사"""
    has_body = len(js_trim(raw.decode("utf-8-sig", errors="replace"))) > 0
    read_account_delete_request(Reader.root(read_json(raw) if has_body else {}), caller_id)


def _count(value: Any) -> bool:
    """Number.isInteger(v) && v >= 0 — 불리언은 숫자가 아님, 5.0은 정수"""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    return value >= 0 and float(value).is_integer()


async def run_account_delete(service: Db, delete_user: DeleteUser, user_id: str) -> dict[str, Any]:
    prepare = service.rpc("prepare_account_delete", {"p_user_id": user_id})
    prepared = await prepare.timeout(DELETE_TIMEOUT_SECONDS)
    if prepared.error:
        # 권한 오류(42501)도 사용자에게는 일반 500 — 다시 해도 같은 서버 쪽 문제라 사용자가 고칠 수 없음
        log.error(
            "[account-delete] prepare_account_delete %s %s",
            prepared.error.get("code") or "",
            safe_db_message(prepared.error.get("message")),
        )
        raise AppError("INTERNAL", "데이터를 처리하지 못했어요. 잠시 후 다시 시도해 주세요")
    counts = prepared.data if isinstance(prepared.data, dict) else None
    keys = ("groups_left", "groups_deleted", "group_appointments_kept")
    if counts is None or not all(_count(counts.get(k)) for k in keys):
        # 준비가 됐는지 확실하지 않으면 계정을 지우지 않음
        log.error("[account-delete] prepare_account_delete 응답이 약속과 다름")
        raise AppError("INTERNAL", "데이터를 처리하지 못했어요. 잠시 후 다시 시도해 주세요")

    removed = await delete_user(user_id)
    if removed is not None:
        # 이미 없는 계정만 끝난 것으로 봄 — 같은 계정을 동시에 두 번 지울 때. 코드 없는 일반 404(주소 오류 · 게이트웨이)는 실패로 둠
        gone = removed.code == "user_not_found" or (
            removed.status == 404 and _says_user_not_found(removed.message)
        )
        if not gone:
            log.error("[account-delete] 계정 삭제 실패 status=%s code=%s", removed.status, removed.code)
            raise AppError("INTERNAL", "계정을 지우지 못했어요. 잠시 후 다시 시도해 주세요")
    return {"deleted": True, **{k: int(counts[k]) for k in keys}}


def _says_user_not_found(message: str) -> bool:
    """TS /user.*not.*found/i"""
    text = message.lower()
    at = text.find("user")
    if at < 0:
        return False
    not_at = text.find("not", at + 4)
    return not_at >= 0 and text.find("found", not_at + 3) >= 0
