"""본 레포 supabase/functions/_shared/briefing-handler.ts의 서버판 — 알람 하나의 음성 브리핑 만들기 (#515)

alarm-briefing(앱 로그인 토큰)과 alarm-briefing-device(폰 백그라운드 갱신, 기기 키)가 같이 씀.
db = 읽기에 쓰는 클라이언트(앱 길은 사용자 DB(RLS), 기기 길은 서비스 키 — 그래서 모든 읽기에 user_id 조건), kinds = 이 길로 받을 알람 종류.
응답에 refresh_at(ms) — 기상 알람만, 그 아침의 전날 대화가 아직 새벽 정리 전이면 다시 받을 시각. 아니면 None.
Gemini 대본 · 음성은 알람 날 새벽 4시 · 정리 뒤에만 (hold_gemini).

a = {userId, db, service, kinds, function(부른 Edge 함수 이름 — 사용량 관문을 함수마다 따로 셈),
     llm(서버 LLM 관문), tts(Tts | None — Edge의 키가 있으면 createTts), now?() → ms}
"""

import json
import logging
import re
import time
from typing import Any

from ..core.errors import INTERNAL_MESSAGE, AppError
from ..core.read import decode_body
from ..talk.quota import QuotaGate, function_log, quota_from_env
from ..talk.session import record_calls
from ..talk.tts_quota import db_tts_quota
from .briefing_load import load_wake_data
from .briefing_refresh import COMMIT_LAG_MS, briefing_refresh_at, hold_gemini
from .briefing_run import briefing_days, run_briefing
from .db import must
from .env import get_env
from .js import from_ms, ms, parse_iso, to_iso
from .ring_package import voice_tone_of
from .tz import safe_time_zone
from .wake_script import wake_scripts_for

log = logging.getLogger("respec.ai")

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE | re.ASCII)
_HASH = re.compile(r"[0-9a-f]{16}")


def _date_parse(value: Any) -> float:
    """Date.parse — 못 읽으면 NaN"""
    try:
        return ms(parse_iso(value))
    except (TypeError, ValueError, AttributeError):
        return float("nan")


def _reject_constant(name: str) -> Any:
    raise ValueError(name)  # NaN · Infinity는 JSON이 아님


def read_briefing_body(raw: bytes) -> Any:
    """두 함수의 `req.json().catch(() => ({}))` — JSON이 아니면 {}. 본문이 null이면 Edge는 TypeError로 500 (원본 그대로).
    서버만: 다른 주소와 같은 본문 상한(10만 자)을 먼저 봄 — 넘으면 "요청이 너무 커요" (Edge의 두 함수에는 상한이 없음)"""
    text = decode_body(raw)
    try:
        body = json.loads(text, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        return {}
    if body is None:
        raise AppError("INTERNAL", INTERNAL_MESSAGE)
    return body


async def brief_alarm(a: dict[str, Any], body: Any) -> dict[str, Any]:
    """body = {alarm_id, have?} (have = 폰에 이미 있는 Gemini 음성 열쇠)"""
    user_id, db, service, kinds = a["userId"], a["db"], a["service"], a["kinds"]
    body = body if isinstance(body, dict) else {}
    alarm_id = body.get("alarm_id")
    if not isinstance(alarm_id, str) or not _UUID.fullmatch(alarm_id):
        raise AppError("VALIDATION_FAILED", "alarm_id가 필요해요")
    raw_have = body.get("have")
    have = set(
        [h for h in raw_have if isinstance(h, str) and _HASH.fullmatch(h)][:8]
        if isinstance(raw_have, list)
        else []
    )

    def now_ms() -> float:
        return a["now"]() if a.get("now") else time.time_ns() // 1_000_000

    alarm = must(
        "alarm",
        await db.from_("alarms")
        .select(
            "alarm_type, scheduled_at, is_enabled, participant_id, voice_tone, intensity, intensity_source"
        )
        .eq("alarm_id", alarm_id)
        .eq("user_id", user_id)
        .maybe_single(),
    )
    kind = alarm.get("alarm_type") if alarm else None
    kind = kind if kind in ("WAKE", "DEPARTURE") else None
    if not alarm or not kind or not alarm.get("is_enabled") or kind not in kinds:
        raise AppError("NOT_FOUND", "기상 · 출발 알람이 없어요")

    profile = must(
        "profile",
        await db.from_("profiles")
        .select("timezone, alarm_voice_prefs")
        .eq("user_id", user_id)
        .maybe_single(),
    )
    time_zone = safe_time_zone(profile.get("timezone") if profile else None)
    scheduled_at_ms = _date_parse(alarm.get("scheduled_at"))

    p = None
    if alarm.get("participant_id"):
        p = must(
            "participant",
            await db.from_("appointment_participants")
            .select(
                "appointment_id, prepare_minutes, est_travel_minutes, departed_at, arrived_at, "
                "appointments(title, appointment_at, importance)"
            )
            .eq("participant_id", alarm["participant_id"])
            .eq("user_id", user_id)
            .maybe_single(),
        )
    embedded = p.get("appointments") if p else None
    own = (
        {
            "title": embedded["title"],
            "atMs": _date_parse(embedded["appointment_at"]),
            "importance": embedded["importance"],
        }
        if embedded
        else None
    )

    appointments = [own] if own else []
    todos: list[dict[str, Any]] = []
    sessions: list[Any] = []
    depart_at_ms: float | None = None

    if kind == "DEPARTURE":
        # 그 일정의 준비물만 (안 챙긴 것, 개수 제한 없음)
        if p:
            rows = must(
                "items",
                await db.from_("todos")
                .select("title")
                .eq("user_id", user_id)
                .eq("appointment_id", p["appointment_id"])
                .eq("todo_type", "ITEM")
                .eq("is_done", False)
                .order("created_at"),
            )
            todos = [{"title": t["title"], "type": "ITEM"} for t in rows]
    else:
        # 그날 일정 · 할 일 · 준비물 · 전날 대화 · 출발 시각 (개수 제한 없음, 지운 회차 · 지난 일정의 준비물 제외)
        data = await load_wake_data(
            db,
            user_id,
            {
                "scheduledAtMs": scheduled_at_ms,
                "timeZone": time_zone,
                "participantId": alarm.get("participant_id"),
            },
        )
        appointments, todos, sessions = data["appointments"], data["todos"], data["sessions"]
        depart_at_ms = data["departAtMs"]

    # 브리핑을 만들기 전에 봄. 확인이 실패하면 정리됐는지 모름 → 대본 · 음성은 미루고 10분 뒤 다시 (문장 브리핑은 그대로)
    now = now_ms()
    review = briefing_days(scheduled_at_ms, time_zone)["review"]
    refresh_at = None
    if kind == "WAKE":
        try:
            refresh_at = await briefing_refresh_at(service, user_id, review, now)
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "[alarm-briefing] 정리 확인 실패 %s",
                exc.code if isinstance(exc, AppError) else type(exc).__name__,
            )
            refresh_at = now + COMMIT_LAG_MS

    llm = a["llm"]

    async def record(call: Any) -> None:
        await record_calls(
            {"userId": user_id, "service": service},
            None,
            [{"call": call, "io": None}],
            to_iso(from_ms(now_ms())),
        )

    async def script(data: dict[str, Any]) -> dict[str, Any]:
        return await wake_scripts_for(
            {
                "service": service,
                "userId": user_id,
                "alarmId": alarm_id,
                "llm": llm,
                "model": llm.models.primary,  # geminiModel()
                "gate": QuotaGate(quota_from_env(get_env), function_log(a["function"])),
                "record": record,
                **({"now": a["now"]} if a.get("now") else {}),
            },
            data,
        )

    p_row = p or {}
    out = await run_briefing(
        {
            "kind": kind,
            "scheduledAtMs": scheduled_at_ms,
            "timeZone": time_zone,
            "prefs": profile.get("alarm_voice_prefs") if profile else None,
            "importance": own["importance"] if own and own["importance"] is not None else "LOW",
            # 말소리 칸 = 자동(중요도 · 지각 · 잠귀) 또는 직접 고른 값 → 시작 단계. 폰 예약 꾸러미와 같은 함수
            "voiceTone": voice_tone_of(alarm),
            "appointmentAtMs": own["atMs"] if own else None,
            "prepMinutes": p_row.get("prepare_minutes"),
            "travelMinutes": p_row.get("est_travel_minutes"),
            "departAtMs": depart_at_ms,
            # 이미 출발 · 도착했으면 지각 위험을 안 따짐
            "done": p_row.get("departed_at") is not None or p_row.get("arrived_at") is not None,
            "appointments": appointments,
            "todos": todos,
            "sessions": sessions,
        },
        have,
        {
            "tts": a.get("tts"),
            "quota": db_tts_quota(service, user_id),
            # 알람 날 4시 · 전날 대화 정리 뒤에만 대본(Flash-Lite) → 음성(Gemini TTS). 그 전은 문장만
            "hold": hold_gemini(review, now, refresh_at),
            "script": script,
        },
    )
    return {**out, "refresh_at": refresh_at}
