"""본 레포 supabase/functions/_shared/group-status.ts의 서버판 — 기상 알람 그룹 상태 안내 (group-status-device)

그룹 화면과 같은 단계(group_wake_state)로 그룹원 상태를 그룹마다 한 문장. 상태를 새로 판정하지 않음 — 줄은 get_group_wake와 같은 계산 · 공유 범위
(group_wake_for_device). 본인 · 줄이 없는 사람은 빼고, 보이는 사람이 없는 그룹은 건너뜀. 3 · 4단계면 그 단계 Gemini 목소리로 음성까지('AV' 한도).
호출 한도: 울림 회차마다 조회 1번, 음성은 단계마다 1번 — 서버는 어떤 실패도 다시 시도하지 않음.
token = 이 서버가 그 사람에게 만들어 준 문장이라는 서명(HMAC-SHA256, 서버 비밀 키) — 기기 키로 아무 글이나 읽히지 못하게. Edge와 같은 글 · 같은 방식이라
같은 키를 쓰면 서로 통함.
"""

import hashlib
import hmac
import logging
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from ..ai.llm_types import LlmClientError
from ..core.errors import AppError
from ..core.read import clean_text
from .briefing import GEMINI_STAGE, TTS_MODEL
from .db import must
from .group_wake_state import wake_phase_of
from .js import js_length, js_number, js_number_to_string, js_trim, ms, parse_iso
from .ring_package import _copula as copula
from .supabase import Db
from .tz import format_ko_spoken_time

log = logging.getLogger("respec.ai")

# 서명한 문장을 음성으로 만들어 주는 시간 — 한 울림이 이보다 길면 새 단계는 Android TTS로
TOKEN_TTL_MS = 2 * 60 * 60_000
_MAX_TEXT = 2000
_MAX_SAFE_INTEGER = 2**53 - 1

# 화면 글자(map.ts wakeStateOf)의 상태 부분
_SPOKEN: dict[str, str] = {
    "ARRIVED": "도착",
    "MOVING": "이동 중",
    "DEPARTED": "출발",
    "PREPARING": "준비 중",
    "WOKE": "기상 완료",
    "RINGING": "알람 울리는 중",
    "RANG": "기상 확인 전",
    "SCHEDULED": "취침 중",
    "PREP_SCHEDULED": "준비 알람 예정",
    "NO_ALARM": "알람 없음",
}

# 앱 lib/format formatTime이 한국 시간 고정이라 같게
_TIME_ZONE = "Asia/Seoul"


def _spoken_state(row: dict[str, Any], current: datetime) -> str:
    phase = wake_phase_of(row, current)
    if phase == "PREP_SCHEDULED" and row.get("prepare_alarm_at"):
        at = parse_iso(row["prepare_alarm_at"])
        return f"{format_ko_spoken_time(at, _TIME_ZONE)} 준비 알람 예정"
    return _SPOKEN[phase]


# 이미 '님' · '그룹'으로 끝나는 이름은 한 번 더 붙이지 않음
def _person(name: str) -> str:
    trimmed = js_trim(name)
    return trimmed if trimmed.endswith("님") else f"{trimmed}님"


def _group_label(name: str) -> str:
    trimmed = js_trim(name)
    return trimmed if trimmed.endswith("그룹") else f"{trimmed} 그룹"


def group_status_text(rows: Sequence[dict[str, Any]], current: datetime) -> str | None:
    """그룹마다 한 문장, 안내할 사람이 없으면 None. rows 순서(그룹 · 이름순)를 그대로 따름"""
    groups: dict[Any, list[dict[str, Any]]] = {}
    for row in rows:
        if row.get("is_me"):
            continue
        groups.setdefault(row.get("group_id"), []).append(row)
    sentences = []
    for members in groups.values():
        states = [f"{_person(m['nickname'])}은 {_spoken_state(m, current)}" for m in members]
        label = _group_label(members[0]["group_name"])
        sentences.append(f"{label}에서 {', '.join(states)}{copula(states[-1])}.")
    return " ".join(sentences) if sentences else None


async def _group_audio(text: str, level: int, deps: dict[str, Any]) -> dict[str, str] | None:
    tts, quota = deps.get("tts"), deps["quota"]
    if not tts:
        return None
    try:
        call_id = await quota["reserve"](TTS_MODEL)
    except Exception:  # noqa: BLE001
        call_id = None
    if not call_id:
        return None
    started = time.monotonic()

    async def finish(ok: bool, error_code: str | None) -> None:
        latency = (time.monotonic() - started) * 1000
        try:
            await quota["finish"](call_id, {"ok": ok, "errorCode": error_code, "latencyMs": latency})
        except Exception:  # noqa: BLE001
            log.warning("[group-status] 호출 기록 실패")

    try:
        audio = await tts({"model": TTS_MODEL, "text": text, **GEMINI_STAGE[level]})
    except Exception as exc:  # noqa: BLE001 — 폰이 Android TTS로 읽음
        await finish(False, exc.kind if isinstance(exc, LlmClientError) else "unknown")
        # 공급자 오류 원문에는 보낸 글(그룹원 이름)이 섞일 수 있어 종류 · 상태 번호만
        reason = f"{exc.kind} {exc.status or '-'}" if isinstance(exc, LlmClientError) else type(exc).__name__
        log.warning("[group-status] %s단계 음성을 못 만듦 — 폰이 Android TTS로: %s", level, reason)
        return None
    await finish(True, None)
    return audio


def _utf8(value: str) -> bytes:
    """TextEncoder — 짝 없는 서로게이트는 U+FFFD"""
    return clean_text(value).encode("utf-8")


def _sign(secret: str, user_id: str, issued_at: int, text: str) -> str:
    issued = js_number_to_string(issued_at)
    mac = hmac.new(_utf8(secret), _utf8(f"{user_id}\n{issued}\n{text}"), hashlib.sha256).hexdigest()
    return f"{issued}.{mac}"


def _verified(secret: str, user_id: str, token: Any, text: str, now_ms: int) -> bool:
    if not isinstance(token, str):
        return False
    issued_at = js_number(token.split(".")[0])
    if isinstance(issued_at, float):
        if not issued_at.is_integer():
            return False
        issued_at = int(issued_at)
    if abs(issued_at) > _MAX_SAFE_INTEGER or issued_at > now_ms or now_ms - issued_at > TOKEN_TTL_MS:
        return False
    expected = _sign(secret, user_id, issued_at, text)
    return hmac.compare_digest(expected.encode("utf-8"), token.encode("utf-8", errors="surrogatepass"))


async def group_status(
    service: Db, user_id: str, body: Any, deps: dict[str, Any], now: datetime | None = None
) -> dict[str, Any]:
    """body = {level: 지금 울리는 음성 단계 1~4, text?, token?}. 돌려주는 level = 받은 단계. deps = {tts, quota, secret}
    text 없음 → 조회 1번(실패면 던짐) + 3 · 4단계면 음성 1번 · text 있음 → 서명 확인 뒤 음성 1번만 (DB 안 읽음)"""
    now = datetime.now(UTC) if now is None else now
    b = body if isinstance(body, dict) else {}
    raw_level = b.get("level")
    level = int(raw_level) if type(raw_level) in (int, float) and raw_level in (1, 2, 3, 4) else None

    async def voiced(text: str | None) -> dict[str, str] | None:
        return await _group_audio(text, level, deps) if text and level in (3, 4) else None

    if "text" in b:
        text = b["text"]
        if (
            not isinstance(text, str)
            or not text
            or js_length(text) > _MAX_TEXT
            or not _verified(deps["secret"], user_id, b.get("token"), text, ms(now))
        ):
            raise AppError("VALIDATION_FAILED", "이 서버가 만든 안내 문장이 아니에요")
        return {"text": text, "token": b.get("token"), "level": level, "audio": await voiced(text)}
    rows = must("group wake", await service.rpc("group_wake_for_device", {"p_user_id": user_id})) or []
    text = group_status_text(rows, now)
    token = _sign(deps["secret"], user_id, ms(now), text) if text else None
    return {"text": text, "token": token, "level": level, "audio": await voiced(text)}
