"""본 레포 supabase/functions/_shared/edit-apply.ts의 서버판 — appointment-edit의 쓰기: 바꿀 것을 모아 두었다가 DB 함수 appointment_edit_apply 한 번으로 씀 (완결점 2-11)

함수 안이 한 트랜잭션이라 어디서 실패해도 아무것도 안 바뀜. 함수 모양 · 오류는 본 레포 마이그레이션 20261129230000_appointment_edit_apply.sql (Edge와 같은 함수).
동시 수정 보호(2-12)는 20261130121000_appointment_edit_version.sql — 그 마이그레이션이 운영에 들어간 뒤에 배포해야 함.
쓰기 전에 "쓴 뒤 모습"을 알아야 하는 계산(7.1.3 기상 재판정)은 add()가 돌려주는 planned를 씀.
쓴 뒤 응답 · 폰 예약에 쓸 알람 행은 함수가 돌려준 값(DB 기본값 · 시각 모양 그대로)으로 만듦 — result()

TS와 달라진 곳: 응답만 잃은 쓰기(PostgREST 제한 시간 3초 · 게이트웨이 오류)는 ResponseLost로 올려서 호출한 쪽이 DB를 다시 읽어 확인할 수 있게 하고,
저장돼 있으면 recover()가 DB에서 알람 행을 읽어(못 읽으면 계산해 둔 값으로) result()를 쓸 수 있게 함 (Edge에는 없음).
"""

import logging
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from ..core.errors import AppError
from .db import db_fail
from .plan import ALARM_COLUMNS
from .supabase import Db

log = logging.getLogger("respec.edit")
_COLUMNS = [c.strip() for c in ALARM_COLUMNS.split(",")]

# 새 알람 행에 DB가 채우는 값 (init_schema · alarm_roll) — 계산용 모습에만 씀
INSERT_DEFAULTS: dict[str, Any] = {
    "snooze_limit": 3,
    "recurrence_rule": None,
    "original_scheduled_at": None,
    "original_time_source": None,
}


def _new_id() -> str:
    return str(uuid.uuid4())


@dataclass(frozen=True)
class PlannedWrite:
    planned: list[dict[str, Any]]  # 이 항목까지 쓴 뒤의 알람 (계산용 — DB 기본값 칸은 흉내)
    result: Callable[[], list[dict[str, Any]]]  # 쓴 뒤의 알람 (apply()가 끝난 다음에만)


class ResponseLost(AppError):
    """DB 함수 호출의 답을 못 받음 — 써졌는지 알 수 없음. 그대로 두면 다른 DB 오류와 같은 INTERNAL"""

    def __init__(self) -> None:
        super().__init__("INTERNAL", "데이터를 처리하지 못했어요. 잠시 후 다시 시도해 주세요")


def edit_conflict() -> AppError:
    """읽은 뒤 다른 곳에서 바뀜 (약속 · 알람 · 참여자) — 앱은 새로 읽고 다시 하게 안내"""
    return AppError("CONFLICT", "다른 곳에서 먼저 바뀌었어요. 새로 불러온 뒤 다시 해 주세요")


def _touched_ids(write: dict[str, Any]) -> set[str]:
    return {u["alarm_id"] for u in write["alarm_updates"]} | set(write["alarm_removes"])


class EditBatch:
    def __init__(self, new_id: Callable[[], str] = _new_id) -> None:
        self._entries: list[
            tuple[dict[str, Any], list[dict[str, Any]]]
        ] = []  # (p_participants 항목, existing)
        self._written: list[list[dict[str, Any]]] | None = None
        self._expected: list[list[dict[str, Any]]] = []  # 항목마다 고치고 만든 알람의 계산한 모습
        self._new_id = new_id

    def __len__(self) -> int:
        return len(self._entries)

    def add(
        self,
        *,
        user_id: str,
        participant_id: str,
        existing: Sequence[dict[str, Any]],
        fields: dict[str, Any] | None = None,
        diff: Any = None,
    ) -> PlannedWrite:
        """한 참여자의 참여 칸 · 알람 변경을 담음. 순서가 그대로 쓰는 순서 (같은 참여를 두 번 담으면 뒤 항목의 existing은 앞 항목의 planned).
        planned의 순서 = 고친 것 → 만든 것 → 손대지 않은 것"""
        update = list(diff.update) if diff is not None else []
        insert = list(diff.insert) if diff is not None else []
        remove = list(diff.remove) if diff is not None else []
        before = list(existing)
        by_id = {a["alarm_id"]: a for a in before}
        # 이 호출에서 처음 고치는 알람에만 읽을 때의 켜짐 · 시각을 실음 — 앞 항목이 고치거나 만든 알람의 existing은 DB에서 읽은 값이 아니라 계산한 모습
        written = {
            x["alarm_id"] for w, _ in self._entries for x in (*w["alarm_updates"], *w["alarm_inserts"])
        }

        def with_expect(u: dict[str, Any]) -> dict[str, Any]:
            old = by_id.get(u["alarm_id"])
            if old is None or u["alarm_id"] in written:
                return u
            return {**u, "expect": {"is_enabled": old["is_enabled"], "scheduled_at": old["scheduled_at"]}}

        write: dict[str, Any] = {
            "user_id": user_id,
            "participant_id": participant_id,
            "fields": fields,
            "alarm_updates": [with_expect(u) for u in update],
            "alarm_inserts": [{**w, "alarm_id": self._new_id()} for w in insert],
            "alarm_removes": remove,
        }
        index = len(self._entries)
        self._entries.append((write, before))
        touched = _touched_ids(write)
        planned = [
            *[{**by_id[u["alarm_id"]], **u["patch"]} for u in update],
            *[
                {**INSERT_DEFAULTS, **w, "user_id": user_id, "participant_id": participant_id}
                for w in write["alarm_inserts"]
            ],
            *[a for a in before if a["alarm_id"] not in touched],
        ]
        self._expected.append(
            [{k: a.get(k) for k in _COLUMNS} for a in planned[: len(update) + len(write["alarm_inserts"])]]
        )
        return PlannedWrite(planned=planned, result=lambda: self._result_of(index))

    async def apply(
        self,
        service: Db,
        user_id: str,
        *,
        action: str,
        appointment_id: str,
        expect: dict[str, Any] | None = None,
        delete_ids: Sequence[str] = (),
        clear_rule: bool = False,
        patch: dict[str, Any] | None = None,
        clear_attempts: dict[str, Any] | None = None,
    ) -> str:
        """쓰기 — 한 번만 부름. "GONE" = 지우기 · 빠지기인데 대상 약속이 그사이 없어짐 (아무것도 안 씀)"""
        result = await service.rpc(
            "appointment_edit_apply",
            {
                "p_user_id": user_id,
                "p_action": action,
                "p_appointment_id": appointment_id,
                "p_expect": expect,
                "p_delete_ids": list(delete_ids),
                "p_participants": [write for write, _ in self._entries],
                "p_clear_rule": clear_rule,
                "p_patch": patch,
                "p_clear_attempts": clear_attempts,
            },
        )
        if result.error:
            _apply_fail(result.error)
        out = result.data
        if out["status"] == "OK":
            self._written = out["alarms"]
        return out["status"]

    async def recover(self, service: Db) -> bool:
        """ResponseLost 뒤에 약속 행이 새 값일 때 — 항목마다 고치고 만든 알람 행을 DB에서 읽어 result()를 쓸 수 있게 함.
        False = 우리가 만든 알람이 DB에 없음(약속 행이 같아도 이 쓰기가 들어간 것이 아님).
        알람을 다시 못 읽으면 계산해 둔 값으로 채우고 True — 여기서 실패하면 참여자 알림이 영영 안 감"""
        wanted = [
            [*[u["alarm_id"] for u in w["alarm_updates"]], *[i["alarm_id"] for i in w["alarm_inserts"]]]
            for w, _ in self._entries
        ]
        every = list(dict.fromkeys(x for ids in wanted for x in ids))
        by_id: dict[str, dict[str, Any]] = {}
        if every:
            found = await service.from_("alarms").select(ALARM_COLUMNS).in_("alarm_id", every)
            if found.error:
                log.warning("[appointment-edit] 저장한 알람을 다시 읽지 못해 계산한 값으로 이어 감")
                self._written = self._expected
                return True
            by_id = {r["alarm_id"]: r for r in found.data}
        if any(i["alarm_id"] not in by_id for w, _ in self._entries for i in w["alarm_inserts"]):
            return False
        self._written = [[by_id[x] for x in ids if x in by_id] for ids in wanted]
        return True

    def _result_of(self, index: int) -> list[dict[str, Any]]:
        """index번째 항목까지 쓴 뒤의 알람: 그 항목이 고친 것 · 만든 것(함수가 돌려준 행) → 손대지 않은 것(앞 항목이 썼으면 그 값)"""
        if self._written is None:
            raise RuntimeError("EditBatch: apply()가 끝나기 전에는 결과가 없음")
        latest: dict[str, dict[str, Any]] = {}
        for rows in self._written[:index]:
            for row in rows:
                latest[row["alarm_id"]] = row
        write, existing = self._entries[index]
        touched = _touched_ids(write)
        return [
            *self._written[index],
            *[latest.get(a["alarm_id"], a) for a in existing if a["alarm_id"] not in touched],
        ]


def _apply_fail(error: dict[str, Any]) -> None:
    """함수 오류 → 서버 함수 오류. 그 밖의 DB 오류(제약 위반 · 권한)는 다른 쓰기와 같은 규칙(db.py)"""
    code = error.get("code")
    message = str(error.get("message") or "")
    if code == "P0001" and "EDIT_CONFLICT" in message:
        raise edit_conflict()
    if code == "P0001" and "EDIT_FORBIDDEN" in message:
        raise AppError("FORBIDDEN", "이 약속은 지울 수 없어요")
    if code == "P0002":
        raise AppError("NOT_FOUND", "일정을 찾을 수 없어요")
    try:
        db_fail("appointment_edit_apply", error)
    except AppError as exc:
        if not code:  # 네트워크 실패 · 제한 시간 · JSON이 아닌 오류 답 — DB 코드가 없음
            raise ResponseLost() from exc
        raise
