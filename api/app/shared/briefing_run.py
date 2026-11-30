"""본 레포 supabase/functions/_shared/briefing-run.ts의 서버판 — alarm-briefing 함수의 판단 부분

DB에서 읽은 값(BriefingSource)으로 단계별 문장(Android TTS용)을 만들고, 3 · 4단계가 실제로 올 수 있는 알람만 그 단계의 Gemini 음성을
미리 만듦 (한도 안에서, 폰에 없는 열쇠만). 단계마다 따로 성공 · 실패. 한도가 모자라면 4단계 먼저.
Gemini가 실패 · 한도 초과여도 던지지 않음 — 폰은 예비 WAV(기상) 또는 Android TTS로 읽음.

BriefingSource = {kind, scheduledAtMs, timeZone, prefs, importance, voiceTone?, appointmentAtMs, prepMinutes, travelMinutes,
  departAtMs, done, appointments, todos, sessions}
GeminiDeps = {tts: Tts | None, quota: TtsQuota, model?, script?: async (WakeScriptInput) -> {scripts, status}, hold?}
"""

import asyncio
import logging
import time
from datetime import timedelta
from typing import Any

from ..ai.llm_types import LlmClientError
from .briefing import (
    GEMINI_STAGE,
    TTS_MODEL,
    briefing_clips,
    clean_prefs,
    needs_gemini,
    pick_appointments,
    resolve_voice,
    start_level_of,
    urgency_rule,
    wake_memo,
)
from .js import from_ms, parse_iso, to_iso
from .tz import local_date_key
from .wake_script import finalize_scripts, wake_script_input

log = logging.getLogger("respec.ai")

# 단계 결과 중 가장 나쁜 것을 앱 요약으로
_WORST_FIRST = ("FAILED", "LIMITED", "NOT_CONFIGURED", "MADE", "CACHED", "NOT_NEEDED")
# 한도가 모자랄 때 먼저 만들 단계 — 실제 지각 위험(4)이 먼저
_GEMINI_ORDER = (4, 3)
_TONE_MAP = {"CALM": "GENTLE", "NEUTRAL": "NORMAL", "DIRECT": "FIRM"}


def briefing_days(scheduled_at_ms: float, time_zone: str) -> dict[str, str]:
    """알람 날짜 · 대화 기준일 — 알람 날 아침의 전날 밤 대화는 기준일 = 알람 날 − 1"""
    day = local_date_key(from_ms(scheduled_at_ms), time_zone)
    previous = parse_iso(f"{day}T00:00:00Z") - timedelta(days=1)
    return {"day": day, "review": to_iso(previous)[:10]}


# 같은 서버 프로세스에서 같은 음성(열쇠)을 동시에 두 번 만들지 않음 — 뒤 요청은 앞 요청 결과를 기다림
_inflight: dict[str, asyncio.Task] = {}


class _QuotaLimited(Exception):
    pass


async def run_briefing(src: dict[str, Any], have: set[str], gemini: dict[str, Any]) -> dict[str, Any]:
    profile = resolve_voice(src["importance"], clean_prefs(src.get("prefs")))
    voice_tone = src.get("voiceTone")
    if voice_tone:
        # 알람의 말소리가 프로필 말투보다 우선 (profile.tone은 표시용, 단계는 startLevel이 정함)
        profile["tone"] = _TONE_MAP.get(voice_tone)
    if not profile["enabled"]:
        return {"enabled": False, "rule": None, "clips": [], "audio": [], "gemini": "NOT_NEEDED"}
    done = src.get("done")
    rule = urgency_rule(
        {
            "kind": src["kind"],
            "appointmentAtMs": None if done else src.get("appointmentAtMs"),
            "prepMinutes": src.get("prepMinutes"),
            "travelMinutes": src.get("travelMinutes"),
        },
        start_level_of(voice_tone),
    )
    model = TTS_MODEL if gemini.get("model") is None else gemini["model"]
    wake = src["kind"] == "WAKE"
    days = briefing_days(src["scheduledAtMs"], src["timeZone"])
    data = {
        "kind": src["kind"],
        "memo": wake_memo(src["sessions"], days["review"]) if wake else None,
        "appointments": pick_appointments(
            [a for a in src["appointments"] if a["atMs"] >= src["scheduledAtMs"]]
        )
        if wake
        else src["appointments"][:1],
        "todos": src["todos"],
        "departAtMs": src.get("departAtMs") if wake else None,
        "timeZone": src["timeZone"],
    }
    # Gemini(대본 · 음성)는 기상 알람이고, 그날 알람 뒤 일정이 있고, 알람 날 4시 · 정리 뒤(hold 아님)일 때만
    ai = wake and not gemini.get("hold") and len(data["appointments"]) > 0
    # 기상만: Gemini 한 번으로 1~4단계 대본 (캐시 · 한도 · 실패는 wake_scripts_for가 처리)
    make_script = gemini.get("script")
    script_input = (
        wake_script_input(data, days["day"], None if done else src.get("appointmentAtMs"))
        if ai and make_script
        else None
    )
    script = await make_script(script_input) if script_input and make_script else None
    texts = (
        finalize_scripts(script["scripts"], script_input)
        if script_input and script and script.get("scripts")
        else None
    )
    clips = briefing_clips(rule, profile, data, model, texts)
    out: dict[str, Any] = {
        "enabled": True,
        "rule": rule,
        "clips": clips,
        "audio": [],
        "gemini": "NOT_NEEDED",
        **({"script": script["status"]} if script else {}),
    }

    if not ai:
        return out
    # 4단계 먼저, 차례로 (동시에 부르면 분당 한도를 두 단계가 다퉈 4단계가 밀릴 수 있음)
    levels: dict[int, str] = {}
    for level in _GEMINI_ORDER:
        clip = next((c for c in clips if c["level"] == level), None)
        if clip is None or not needs_gemini(rule, src["kind"], src["scheduledAtMs"], level):
            continue
        r = await _gemini_clip(level, clip, have, gemini, model)
        levels[level] = r["status"]
        if r.get("audio"):
            out["audio"].append(r["audio"])
    statuses = list(levels.values())
    if not statuses:
        return out
    worst = next((s for s in _WORST_FIRST if s in statuses), "NOT_NEEDED")
    # JS 객체의 정수 키처럼 작은 단계부터
    return {**out, "gemini": worst, "levels": {str(level): levels[level] for level in sorted(levels)}}


async def _make_audio(level: int, clip: dict[str, Any], gemini: dict[str, Any], model: str) -> dict[str, str]:
    quota, tts = gemini["quota"], gemini["tts"]
    stage = GEMINI_STAGE[level]
    # DB가 한도 확인과 예약을 한 번에 — 예약에 성공했을 때만 Gemini를 부름
    try:
        call_id = await quota["reserve"](model)
    except Exception:  # noqa: BLE001 — 예약 실패 → 예비 WAV · Android TTS
        call_id = None
    if not call_id:
        raise _QuotaLimited()
    started = time.monotonic()

    async def finish(ok: bool, error_code: str | None) -> None:
        latency = (time.monotonic() - started) * 1000
        try:
            await quota["finish"](call_id, {"ok": ok, "errorCode": error_code, "latencyMs": latency})
        except Exception:  # noqa: BLE001
            log.warning("[alarm-briefing] 호출 기록 실패")

    try:
        audio = await tts(
            {"model": model, "text": clip["text"], "voice": stage["voice"], "style": stage["style"]}
        )
    except Exception as exc:
        await finish(False, exc.kind if isinstance(exc, LlmClientError) else "unknown")
        raise
    await finish(True, None)
    return audio


def _forget(key: str, task: asyncio.Task) -> None:
    if _inflight.get(key) is task:
        del _inflight[key]
    if not task.cancelled():
        task.exception()  # 기다리는 쪽이 모두 떠났어도 예외를 읽어 둠


async def _gemini_clip(
    level: int, clip: dict[str, Any], have: set[str], gemini: dict[str, Any], model: str
) -> dict[str, Any]:
    if clip["hash"] in have:
        return {"status": "CACHED"}
    if not gemini.get("tts"):
        return {"status": "NOT_CONFIGURED"}

    key = clip["hash"]
    pending = _inflight.get(key)
    if pending is None or pending.get_loop() is not asyncio.get_running_loop():
        # 예약부터 맵에 올려 둠 — 같은 프로세스에 동시에 온 같은 요청은 예약도 한 번
        pending = asyncio.create_task(_make_audio(level, clip, gemini, model))
        _inflight[key] = pending
        pending.add_done_callback(lambda task, key=key: _forget(key, task))
    try:
        audio = await asyncio.shield(pending)  # 한 요청이 끊겨도 같이 기다리는 요청의 음성은 계속 만듦
    except _QuotaLimited:
        return {"status": "LIMITED"}
    except Exception as exc:  # noqa: BLE001
        # 공급자 오류 원문에는 보낸 글이 섞일 수 있어 종류 · 상태 번호만
        reason = f"{exc.kind} {exc.status or '-'}" if isinstance(exc, LlmClientError) else type(exc).__name__
        log.warning(
            "[alarm-briefing] %s단계 음성을 못 만듦 — 폰은 예비 WAV · Android TTS로: %s", level, reason
        )
        limited = isinstance(exc, LlmClientError) and exc.kind == "rate_limit"
        return {"status": "LIMITED" if limited else "FAILED"}
    return {
        "status": "MADE",
        "audio": {"level": level, "hash": key, "mime": audio["mime"], "data": audio["data"]},
    }
