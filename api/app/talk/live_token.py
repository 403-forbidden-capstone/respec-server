"""Gemini Live 1회용 토큰 만들기 — 원본: 본 레포 `supabase/functions/_shared/ai/live-token.ts`

모델 · 응답 형식 · 지침은 토큰에 잠가 앱이 못 바꿈. 아침 루틴(routine_live.py)은 본문만 바꿔 같은 함수를 씀.
바깥 호출은 core/safety(LIVE_TOKEN — 시간 제한, 다시 보내지 않음). 로그에는 상태 번호 · 오류 종류만
(Google 오류 본문에는 보낸 지침 속 앞 대화 글이 되돌아올 수 있어 기본 로그에 안 남김).
"""

import json
import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx

from app.core import safety
from app.core.errors import AppError
from app.core.read import js_trim
from app.shared import js

from .turn_core import life_date
from .view import add_days

log = logging.getLogger("respec.talk")

LIVE_MODEL = "gemini-3.8-live"
LIVE_TOKEN_URL = "https://generativelanguage.googleapis.com/v1beta/auth_tokens"
# 음성 대화 한 번의 최대 길이 — 토큰 만료로 서버가 막고, 앱(useLiveVoice)도 같은 시간에 끊음 (비용 상한)
LIVE_SESSION_MS = 10 * 60_000

# 언어는 고정하지 않음 — 사용자가 지금 말하는 언어로 답하고, 바꿔 달라고 하면 바꿈
LIVE_SYSTEM = " ".join(
    [
        "You are the friendly voice assistant of the Re:Spec Alarm app, chatting with a university student before sleep about their day and tomorrow.",
        "Language rule: always reply in the same language the user is speaking in their latest turn (for example Korean, Japanese, English or any other).",
        "Do not default to a fixed language. If the user asks you to speak in another language, switch to it and keep using it until they speak or ask otherwise.",
        # 글 대화 T1.v1.7과 같은 규칙 — 답 글(출력 자막)이 대화 기록에 남음
        "When replying in Korean, never mix in Japanese kana, Chinese characters or other scripts. Repeat plan, group, place, item and to-do names exactly as the user said them; names the user deliberately said in English, Japanese or another language stay as they are.",
        "Keep replies short and natural for spoken conversation (one to three sentences), and ask one follow-up question when it helps.",
        # 카드는 앱이 대화 글에서 따로 만들고 저장은 사용자가 카드 버튼으로 함 — Live는 카드 상태를 모르므로 말하지 않게
        "When the user mentions a plan or schedule, the app picks it up from the transcript on its own and may show a confirmation card on screen a little later.",
        "You cannot see whether a card was created or saved, so never say a card or schedule was created, added or saved, and never ask the user to save or press a button; just acknowledge the plan naturally and continue the conversation.",
        "Also never say you showed, displayed or put anything on the screen. If the date or time of a plan is unclear, ask the user for it briefly.",
        # 앱이 서버 추출 결과(되물을 것)를 Live 연결에 글로 넣음 — 사용자 말이 아니라는 것 · 소리 내 읽지 않을 것
        "A text message starting with [APP NOTE] comes from the app, not the user: it lists what is still missing for a plan the user just mentioned. Ask the user only for that, in one short natural question in the language of the conversation, and never read the note aloud.",
        # 하루 기록 선택 질문 — 글 대화 T1 FOLLOW_UP과 같은 규칙
        "Optional follow-up questions: the day record is written from what the user already said, so answering is never required and you must never say it is needed to save.",
        "You may ask at most one short follow-up per topic to make the day record richer (for example why they were tired, or what to bring for a plan they mentioned). Never ask the same thing twice.",
        # 글 대화 T1 · guards MAX_REFLECT_BEFORE_SLEEP와 같은 상한 — 말이 없으면 앱이 30초 뒤 연결을 끝냄
        "Across the whole chat ask at most three day-review questions in total (for example how the day was, one follow-up, and plans for tomorrow). If the user stays silent, do not repeat or rephrase the question; the app ends the call by itself after 30 seconds of silence.",
        "If the user says they have nothing to add, does not know, wants to skip (for example 없어, 모르겠어, 넘어가, 패스, 그냥 저장해) or ignores the question, drop that topic, acknowledge briefly and move on without guessing feelings, reasons or scores.",
        "If the user wants to finish (for example 잘게, 그만, 그냥 저장해), ask nothing more and say a short good night. When a plan still needs its time or AM/PM, that question comes first; do not add a day-review question in the same turn.",
    ]
)

# 같은 대화방의 앞 대화(글 · 음성) — 지침 끝에 붙임. 최근 줄만 · 줄마다 잘라서 토큰을 아낌
LIVE_HISTORY_TURNS = 20
_LIVE_HISTORY_LINE_CHARS = 300


def _utf16_head(text: str, units: int) -> str:
    """JS `text.slice(0, units)` — UTF-16 단위. 이모지 반쪽(짝 없는 서로게이트)도 원본처럼 남김"""
    return text.encode("utf-16-le", "surrogatepass")[: units * 2].decode("utf-16-le", "surrogatepass")


def live_history(turns: list[dict[str, Any]]) -> str:
    """turns = [{role: 'user' | 'ai', text}] → 지침에 붙는 앞 대화 (없으면 빈 글)"""
    kept = [t for t in turns if js_trim(t["text"])][-LIVE_HISTORY_TURNS:]
    lines = [
        f"{'User' if t.get('role') == 'user' else 'Assistant'}: {_utf16_head(js_trim(t['text']), _LIVE_HISTORY_LINE_CHARS)}"
        for t in kept
    ]
    if not lines:
        return ""
    said = "\n".join(lines)
    return f"\n\nConversation so far in this chat room (typed or spoken). Continue naturally from it; do not repeat greetings:\n{said}"


def live_date_note(now: int, day: str | None = None) -> str:
    """날짜 해석 — 글 대화와 같은 KST 새벽 4시 규칙. now(ms) = 토큰을 만드는 때.
    day = 이어 쓰는 대화방의 기준일 — 있으면 '오늘'은 그 날"""
    iso = js.to_iso(js.from_ms(now))
    kst = js.to_iso(js.from_ms(now + 9 * 3_600_000))
    today = life_date(iso) if day is None else day
    return (
        f"\n\nDate rule (Korea time). Now: {kst[:10]} {kst[11:16]}. The day changes at 4 AM, not at midnight: "
        f'"today" (오늘) is {today}, "yesterday" (어제) is {add_days(today, -1)}, "tomorrow" (내일) is {add_days(today, 1)}, "the day after tomorrow" (모레) is {add_days(today, 2)}. '
        'Expressions counted from now, like "later" (이따가), "in N hours" (N시간 뒤) or "after I wake up" (자고 일어나서), use the current time. Explicit dates are used as said. '
        "If the date or AM/PM is unclear, or a plan would fall before now, ask the user."
    )


def live_token_body(
    now: int, model: str = LIVE_MODEL, history: str = "", day: str | None = None
) -> dict[str, Any]:
    """토큰 요청 본문. uses는 생략하면 1회 (REST에서는 설정과 함께 보내지 않음)"""
    return {
        "expireTime": js.to_iso(js.from_ms(now + LIVE_SESSION_MS)),  # 대화 한 번의 최대 길이
        "newSessionExpireTime": js.to_iso(js.from_ms(now + 60_000)),  # 1분 안에 연결해야 함
        "bidiGenerateContentSetup": {
            "model": f"models/{model}",
            "generationConfig": {"responseModalities": ["AUDIO"]},
            "systemInstruction": {"parts": [{"text": LIVE_SYSTEM + live_date_note(now, day) + history}]},
            "inputAudioTranscription": {},  # 내 말 · AI 말을 글로도 받아 화면에 보여 줌
            "outputAudioTranscription": {},
        },
    }


_LONE_SURROGATE = re.compile("[" + chr(0xD800) + "-" + chr(0xDFFF) + "]")


def _encode_body(body: Any) -> bytes:
    """JSON.stringify 그대로 — 짝 없는 서로게이트는 \\udXXX 이스케이프"""
    return _LONE_SURROGATE.sub(lambda m: f"\\u{ord(m.group()):04x}", js.js_json(body)).encode("utf-8")


def _default_log(message: str, *details: Any) -> None:
    log.error("%s %s", message, details[0] if details else "")


def _reject_constant(name: str) -> Any:
    raise ValueError(name)  # NaN · Infinity는 JSON이 아님


def _unavailable() -> AppError:
    return AppError("VOICE_UNAVAILABLE", "음성 세션을 만들지 못했어요")


async def create_live_token(api_key: str, opts: dict[str, Any] | None = None) -> dict[str, Any]:
    """→ {token, model}. 실패하면 VOICE_UNAVAILABLE.
    opts = {http?(공용 httpx 클라이언트 — 원본 fetchFn 자리), now?(ms), model?, history?, day?,
    body?(다른 지침 · 도구의 토큰), log?(message, *details)}"""
    opts = opts or {}
    http: httpx.AsyncClient | None = opts.get("http")
    now = opts.get("now")
    if now is None:
        now = js.ms(datetime.now(UTC))
    model = LIVE_MODEL if opts.get("model") is None else opts["model"]
    history = "" if opts.get("history") is None else opts["history"]
    body = opts.get("body")
    write_log: Callable[..., None] = opts.get("log") or _default_log
    content = _encode_body(live_token_body(now, model, history, opts.get("day")) if body is None else body)

    async def send(client: httpx.AsyncClient) -> httpx.Response:
        return await safety.call(
            safety.config.LIVE_TOKEN,
            "live_token",
            lambda seconds: client.post(
                LIVE_TOKEN_URL,
                headers={"x-goog-api-key": api_key, "content-type": "application/json"},
                content=content,
                timeout=safety.http_timeout(seconds),
            ),
        )

    res: httpx.Response | None
    try:
        if http is None:
            async with httpx.AsyncClient() as own:
                res = await send(own)
        else:
            res = await send(http)
    except Exception as exc:  # noqa: BLE001 — 원본 fetch 실패(.catch)와 같게
        write_log("gemini auth_tokens fetch failed", type(exc).__name__)
        res = None
    if res is None or not res.is_success:
        write_log(
            "gemini auth_tokens failed",
            None if res is None else res.status_code,
            None if res is None else res.text,
        )
        raise _unavailable()
    # 원본 res.json() — JSON이 아니거나 null이면 500 (원본 그대로)
    parsed = json.loads(res.content.decode("utf-8-sig", errors="replace"), parse_constant=_reject_constant)
    if parsed is None:
        raise TypeError("auth_tokens 답이 null")
    name = parsed.get("name") if isinstance(parsed, dict) else None
    if name is None or name is False or name == "" or name == 0:  # JS `!name`
        raise _unavailable()
    return {"token": name, "model": model}
