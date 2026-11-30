"""본 레포 supabase/functions/_shared/timetable/extract.ts의 서버판 — 시간표 사진 읽기(timetable-extract)의 본체

요청 검사 → 하루 한도 → Claude(사진 읽기) → 출력 다시 검사 → ai_calls 한 줄.
사진은 이 함수 안에서만 쓰고 어디에도 저장하지 않음: ai_calls.io는 늘 None, 로그에도 안 찍음.
Edge와 다른 것: 모델 호출은 서버 안전장치 · 비용 장부를 지남 (ai/anthropic.py).
"""

import asyncio
import base64
import re
from datetime import UTC, datetime
from typing import Any

from ...ai.gateway import to_http_error
from ...ai.llm_types import LlmImage
from ...core.errors import AppError
from ...core.read import Reader
from ...talk.context import seoul_iso, start_of
from ...talk.ko import seoul_local
from ...talk.opening import MAX_AI_CALLS_PER_DAY
from ...talk.session import record_calls
from .. import js
from ..db import must
from ..supabase import Db
from .prompt import TIMETABLE_PROMPT_ID, TIMETABLE_PROMPT_VERSION, TIMETABLE_SYSTEM, TIMETABLE_USER
from .schema import TIMETABLE_SCHEMA, TIMETABLE_WEEKDAYS

# 하루에 시간표 사진을 읽을 수 있는 횟수 (ai_calls point 'TT' 줄 수, 성공 · 실패 모두 셈). 전체 하루 AI 호출 상한(300)도 같이 지킴
MAX_TIMETABLE_CALLS_PER_DAY = 10
# 사진 한 장 상한 (원본 바이트). 앱은 갤러리 사진을 이 안으로 줄여 보냄
MAX_IMAGE_BYTES = 4_000_000
# 요청 본문 글자 상한 — base64는 원본의 4/3배 + JSON 여유
MAX_REQUEST_CHARS = js.js_ceil((MAX_IMAGE_BYTES * 4) / 3) + 2_000
# 한 사진에서 받는 수업 줄 상한 · 글자 상한 (앱 확인 화면 칸 크기)
MAX_ROWS = 30
MAX_TITLE_CHARS = 40
MAX_PLACE_CHARS = 40

_MEDIA_TYPES = ["image/jpeg", "image/png", "image/webp"]
_BASE64 = re.compile(r"[A-Za-z0-9+/]+={0,2}")


def _magic_of(head: bytes) -> str | None:
    """파일 첫 바이트가 말한 종류와 맞는지 — 확장자만 바꾼 파일이 공급자 400으로 가지 않게 먼저 거름"""
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG"):
        return "image/png"
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "image/webp"
    return None


def parse_request(raw: Any) -> dict[str, Any]:
    """→ {image: {media_type, data}}"""
    r = Reader.root(raw)
    media_type = r.one_of("media_type", _MEDIA_TYPES, required=True)
    data = r.string("image_base64", required=True, min=100)
    r.finish()
    if media_type is None or data is None:
        raise AppError("VALIDATION_FAILED", "사진을 읽지 못했어요")
    if not _BASE64.fullmatch(data) or len(data) % 4 != 0:
        raise AppError("VALIDATION_FAILED", "사진 데이터 형식이 맞지 않아요")
    padding = 2 if data.endswith("==") else 1 if data.endswith("=") else 0
    if len(data) // 4 * 3 - padding > MAX_IMAGE_BYTES:
        raise AppError("VALIDATION_FAILED", "사진이 너무 커요. 더 작은 사진으로 다시 골라 주세요")
    if _magic_of(base64.b64decode(data[:16])) != media_type:
        raise AppError("VALIDATION_FAILED", "사진 종류가 맞지 않아요. 캡처한 사진을 다시 골라 주세요")
    return {"image": {"media_type": media_type, "data": data}}


# 제어문자 · 글자 방향을 뒤집는 문자(U+202A–202E, U+2066–2069) · 폭 없는 문자(U+200B–200F, U+FEFF) · U+0085는 공백으로
# — 사진 속 글이 확인 화면의 글자 순서를 바꾸지 못하게
_CONTROL = re.compile("[\\u0000-\\u001f\\u007f-\\u0085\\u200b-\\u200f\\u202a-\\u202e\\u2066-\\u2069\\ufeff]")
_SPACES = re.compile(f"[{js.JS_WS}]+")


def _clean(s: str, max_chars: int) -> str:
    """글자(코드 포인트) 수로 자름 — 이모지를 반으로 쪼개지 않게 (원본 Array.from)"""
    return js.js_trim(_SPACES.sub(" ", _CONTROL.sub(" ", s)))[:max_chars]


def _minutes_of(hhmm: str) -> float:
    return js.js_number(hhmm[0:2]) * 60 + js.js_number(hhmm[3:5])


def normalize_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """모델 출력은 믿지 않는 입력 — 앱이 그대로 쓸 수 있는 줄만 남김. → {rows, dropped}
    버리는 줄: 이름이 빈 것 · 요일이 없는 것 · 끝이 시작보다 늦지 않은 것 · 똑같은 줄(중복)"""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    dropped = 0
    for row in rows:
        title = _clean(row["title"], MAX_TITLE_CHARS)
        days = [d for d in TIMETABLE_WEEKDAYS if d in row["weekdays"]]  # 월요일부터 순서 · 중복 없음
        place = None if row["place"] is None else _clean(row["place"], MAX_PLACE_CHARS) or None
        if not title or len(days) == 0 or _minutes_of(row["end"]) <= _minutes_of(row["start"]):
            dropped += 1
            continue
        key = f"{title}|{''.join(days)}|{row['start']}|{row['end']}|{place if place is not None else ''}"
        if key in seen:
            dropped += 1
            continue
        seen.add(key)
        if len(out) >= MAX_ROWS:
            dropped += 1
            continue
        out.append(
            {"title": title, "weekdays": days, "start": row["start"], "end": row["end"], "place": place}
        )
    return {"rows": out, "dropped": dropped}


async def _count_today(db: Db, user_id: str, since_iso: str, point: str | None = None) -> int:
    query = (
        db.from_("ai_calls")
        .select("call_id", count="exact", head=True)
        .eq("user_id", user_id)
        .gte("created_at", since_iso)
    )
    if point is not None:
        query = query.eq("point", point)
    res = await query
    must("ai_calls", res)
    return res.count if res.count is not None else 0


async def handle_timetable_extract(deps: dict[str, Any], raw: Any) -> dict[str, Any]:
    """deps = {userId, userDb(부른 사람의 RLS — 오늘 호출 수 읽기), service(서버 키 — ai_calls 쓰기),
    llm(ai/anthropic.ClaudeGateway, 키가 없으면 None), model, now?} → {rows, confidence, left_today}"""
    req = parse_request(raw)
    llm = deps.get("llm")
    if llm is None:
        raise AppError("NOT_CONFIGURED", "AI가 아직 준비되지 않았어요")

    now = deps["now"]() if deps.get("now") else datetime.now(UTC)
    now_iso = seoul_iso(now)
    since = start_of(seoul_local(now_iso)["date"])
    user_id = deps["userId"]
    # 한도는 호출 전에 확인하고 기록은 호출 뒤에 쌓이므로, 같은 사용자가 동시에 여러 번 보내면 그 몇 번은 함께 통과할 수 있음
    today, everything = await asyncio.gather(
        _count_today(deps["userDb"], user_id, since, "TT"), _count_today(deps["userDb"], user_id, since)
    )
    if today >= MAX_TIMETABLE_CALLS_PER_DAY or everything >= MAX_AI_CALLS_PER_DAY:
        raise AppError(
            "RATE_LIMITED",
            "오늘은 사진으로 넣을 수 있는 횟수를 다 썼어요. 내일 다시 하거나 직접 넣어 주세요",
            {"left_today": 0},
        )

    result = await llm.call(
        "TT",
        prompt_id=TIMETABLE_PROMPT_ID,
        prompt_version=TIMETABLE_PROMPT_VERSION,
        model=deps["model"],
        system=TIMETABLE_SYSTEM,
        user=TIMETABLE_USER,
        images=(LlmImage(**req["image"]),),
        schema=TIMETABLE_SCHEMA,
        effort="low",
        max_tokens=3_000,
        thinking=None,
        cache_system=False,
        timeout=25.0,
        deadline=28.0,
        user_id=user_id,
    )
    # 성공 · 실패 모두 한 줄 남김(한도 셈의 근거). io는 늘 None — 사진도 읽은 글도 보관하지 않음
    await record_calls(
        {"userId": user_id, "userDb": deps["userDb"], "service": deps["service"]},
        None,
        [{"call": result.call, "io": None}],
        now_iso,
    )
    if not result.ok:
        raise to_http_error(result)

    normalized = normalize_rows(result.data["rows"])
    rows, dropped = normalized["rows"], normalized["dropped"]
    # 버린 줄이 있고 모델이 HIGH라고 했으면 MEDIUM으로 내림. 읽은 수업이 없으면 늘 LOW
    confidence = result.data["confidence"]
    if len(rows) == 0:
        confidence = "LOW"
    elif dropped > 0 and confidence == "HIGH":
        confidence = "MEDIUM"
    return {
        "rows": rows,
        "confidence": confidence,
        "left_today": max(0, MAX_TIMETABLE_CALLS_PER_DAY - today - 1),
    }
