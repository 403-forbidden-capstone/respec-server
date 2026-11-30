"""Live 토큰 · 아침 루틴 토큰 — 본 레포 `live-token.test.ts` · `routine-live.test.ts`. Google은 가짜 전송(MockTransport)만"""

import asyncio
import json
import logging
import re
from typing import Any

import httpx
import pytest

from app.ai.prompts import bundled_prompt
from app.core import safety
from app.core.errors import AppError
from app.shared import js
from app.talk.live_token import (
    LIVE_HISTORY_TURNS,
    LIVE_MODEL,
    LIVE_SYSTEM,
    LIVE_TOKEN_URL,
    create_live_token,
    live_date_note,
    live_history,
    live_token_body,
)
from app.talk.routine_live import (
    ROUTINE_LIVE_SYSTEM,
    kst_clock,
    parse_routine_steps,
    routine_brief_text,
    routine_live_token_body,
)


def ms(iso: str) -> int:
    return js.ms(js.parse_iso(iso))


def make(handler, **opts: Any) -> dict[str, Any]:
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await create_live_token("k", {**opts, "http": client})

    return asyncio.run(go())


def test_키를_머리글로_보내고_모델_지침을_잠근_토큰() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"name": "auth_tokens/abc"})

    assert make(handler, now=0) == {"token": "auth_tokens/abc", "model": LIVE_MODEL}
    [request] = seen
    assert (request.method, str(request.url)) == ("POST", LIVE_TOKEN_URL)
    assert request.headers["x-goog-api-key"] == "k"
    assert request.headers["content-type"] == "application/json"
    body = json.loads(request.content)
    assert body["bidiGenerateContentSetup"]["model"] == f"models/{LIVE_MODEL}"
    assert body["newSessionExpireTime"] == "1970-01-01T00:01:00.000Z"
    assert body["expireTime"] == "1970-01-01T00:10:00.000Z"
    assert request.content == js.js_json(live_token_body(0)).encode()


def _offline(_request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("offline")


def _slow(_request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("slow")


@pytest.mark.parametrize(
    "handler",
    [
        lambda _r: httpx.Response(400, text="bad"),
        lambda _r: httpx.Response(500, json={"error": {}}),
        _offline,
        _slow,
        lambda _r: httpx.Response(200, json={}),
        lambda _r: httpx.Response(200, json={"name": ""}),
        lambda _r: httpx.Response(200, json=[1]),
    ],
)
def test_Google이_거절하거나_연결이_안_되거나_이름이_없으면_VOICE_UNAVAILABLE(handler) -> None:
    with pytest.raises(AppError) as error:
        make(handler, log=lambda *_: None)
    assert (error.value.code, error.value.message, error.value.status) == (
        "VOICE_UNAVAILABLE",
        "음성 세션을 만들지 못했어요",
        503,
    )


def test_한_번만_보냄() -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(503)

    with pytest.raises(AppError):
        make(handler, log=lambda *_: None)
    assert len(calls) == 1


@pytest.mark.parametrize("answer", [b"not json", b"null", b'{"name": NaN}'])
def test_성공_상태인데_JSON이_아니면_예외_원본처럼_500(answer: bytes) -> None:
    with pytest.raises((ValueError, TypeError)):
        make(lambda _r: httpx.Response(200, content=answer))


def test_실패_원인은_로그에만_기본_로그에는_오류_본문을_안_남김(caplog) -> None:
    logged: list[tuple] = []
    with pytest.raises(AppError):
        make(lambda _r: httpx.Response(400, text="User: 비밀 말"), log=lambda *a: logged.append(a))
    assert logged == [("gemini auth_tokens failed", 400, "User: 비밀 말")]
    with caplog.at_level(logging.ERROR, logger="respec.talk"), pytest.raises(AppError):
        make(lambda _r: httpx.Response(400, text="User: 비밀 말"))
    assert "gemini auth_tokens failed 400" in caplog.text and "비밀" not in caplog.text
    logged.clear()
    with pytest.raises(AppError):
        make(_offline, log=lambda *a: logged.append(a))
    assert logged == [
        ("gemini auth_tokens fetch failed", "ConnectError"),
        ("gemini auth_tokens failed", None, None),
    ]


def test_앞_대화는_지침_끝에_최근_줄만_빈_줄은_뺌() -> None:
    turns = [
        {"role": "ai", "text": "오늘 하루는 어땠어요?"},
        {"role": "user", "text": "내일 9시에 세종대에서 수업 있어"},
        {"role": "ai", "text": "  "},
    ]
    history = live_history(turns)
    assert history.endswith("Assistant: 오늘 하루는 어땠어요?\nUser: 내일 9시에 세종대에서 수업 있어")
    setup = live_token_body(0, LIVE_MODEL, history)["bidiGenerateContentSetup"]
    assert setup["systemInstruction"]["parts"][0]["text"] == LIVE_SYSTEM + live_date_note(0) + history
    assert live_history([]) == ""
    assert (
        "never say a card or schedule was created, added or saved, and never ask the user to save"
        in LIVE_SYSTEM
    )
    many = [{"role": "user", "text": f"말{i}"} for i in range(30)]
    lines = [line for line in live_history(many).split("\n") if line.startswith("User:")]
    assert len(lines) == LIVE_HISTORY_TURNS and lines[0] == "User: 말10"


def test_300자_자르기는_UTF16_단위이고_이모지_반쪽은_이스케이프로_보냄() -> None:
    history = live_history([{"role": "user", "text": "가" * 299 + "\U0001f600끝"}])
    assert history.endswith("가\ud83d")
    seen: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.content)
        return httpx.Response(200, json={"name": "t"})

    make(handler, now=0, history=history)
    assert b"\\ud83d" in seen[0]
    pair = live_history([{"role": "user", "text": "가" * 298 + "\U0001f600끝"}])
    assert pair.endswith("가\U0001f600")


def test_날짜_규칙은_KST_새벽_4시() -> None:
    note = live_date_note(ms("2026-11-12T01:00:00+09:00"))
    assert "Now: 2026-11-12 01:00." in note
    assert (
        '"today" (오늘) is 2026-11-11, "yesterday" (어제) is 2026-11-10, "tomorrow" (내일) is 2026-11-12, "the day after tomorrow" (모레) is 2026-11-13'
        in note
    )
    assert re.search("이따가.*N시간 뒤.*자고 일어나서.*use the current time", note)
    assert '"today" (오늘) is 2026-11-12' in live_date_note(ms("2026-11-12T04:00:00+09:00"))
    year = live_date_note(ms("2027-01-01T03:59:00+09:00"))
    assert '"today" (오늘) is 2026-12-31' in year and '"tomorrow" (내일) is 2027-01-01' in year


def test_이어_쓰는_방의_기준일이_있으면_그_날이_오늘() -> None:
    now = ms("2026-11-13T04:05:00+09:00")
    note = live_date_note(now, "2026-11-12")
    assert "Now: 2026-11-13 04:05." in note
    assert (
        '"today" (오늘) is 2026-11-12, "yesterday" (어제) is 2026-11-11, "tomorrow" (내일) is 2026-11-13'
        in note
    )
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.content.decode())
        return httpx.Response(200, json={"name": "t"})

    make(handler, now=now, day="2026-11-12")
    assert '\\"today\\" (오늘) is 2026-11-12' in sent[0]


def test_선택_질문_정책이_글_T1과_Live에_같음() -> None:
    t1 = bundled_prompt("T1").system
    for word in ("없어", "모르겠어", "넘어가", "패스", "그냥 저장해", "잘게", "그만"):
        assert word in t1 and word in LIVE_SYSTEM
    assert "답을 들어야만 저장되는 물음처럼 말하지 마" in t1
    assert "answering is never required and you must never say it is needed to save" in LIVE_SYSTEM
    assert "REFLECT · ASK_TOMORROW · FOLLOW_UP을 합쳐 최대 3번" in t1
    assert "at most three day-review questions in total" in LIVE_SYSTEM


def test_루틴_단계_읽기() -> None:
    steps = parse_routine_steps(
        [
            {"order": 2, "title": "창문 열고 불 켜기", "offset": 443, "minutes": 3, "is_alarm": True},
            {"order": 1, "title": " 물 한 잔 ", "offset": 440, "minutes": 3, "is_alarm": False},
            {"order": 3, "title": "", "minutes": 5},
            {"order": 4, "title": "스트레칭", "minutes": -2},
            "x",
        ]
    )
    assert steps == [
        {"title": "물 한 잔", "minutes": 3},
        {"title": "창문 열고 불 켜기", "minutes": 3},
        {"title": "스트레칭", "minutes": 1},
    ]
    assert parse_routine_steps(None) == [] and parse_routine_steps({"title": "x"}) == []
    assert parse_routine_steps([{"title": "a", "minutes": 2.5}, {"title": "b", "minutes": True}]) == [
        {"title": "a", "minutes": 3},
        {"title": "b", "minutes": 1},
    ]


def test_루틴_지침_글() -> None:
    text = routine_brief_text(
        {
            "title": "일어나자마자 2단계",
            "goal": "다시 잠들지 않기",
            "steps": [{"title": "물 한 잔", "minutes": 3}, {"title": "창문 열고 불 켜기", "minutes": 3}],
            "nextAlarm": {"type": "PREPARE", "at": "2026-11-23T22:30:00Z"},
            "firstPlan": {"title": "수업", "at": "2026-11-24T00:00:00Z"},
        }
    )
    assert 'Today\'s routine: "일어나자마자 2단계" (goal: 다시 잠들지 않기), 2 steps:' in text
    assert "1. 물 한 잔 (about 3 min)\n2. 창문 열고 불 켜기 (about 3 min)" in text
    assert "prepare alarm (준비 알람) at 07:30." in text
    assert 'First plan of the day: "수업" at 09:00.' in text
    empty = routine_brief_text(
        {
            "title": "루틴",
            "goal": None,
            "steps": [{"title": "세수", "minutes": 10}],
            "nextAlarm": None,
            "firstPlan": None,
        }
    )
    assert "1 step:" in empty
    assert "No more alarms are set for this morning.\nNo plan is scheduled for the rest of today." in empty
    assert kst_clock("2026-11-23T22:05:00Z") == "07:05"


def test_루틴_토큰_본문은_지침_도구를_잠금_그대로_보냄() -> None:
    now = ms("2026-11-23T22:00:00Z")
    body = routine_live_token_body(now, "\n\nBRIEF")
    setup = body["bidiGenerateContentSetup"]
    assert setup["model"] == f"models/{LIVE_MODEL}"
    system = setup["systemInstruction"]["parts"][0]["text"]
    assert system.startswith(ROUTINE_LIVE_SYSTEM) and "Date rule" in system and system.endswith("BRIEF")
    assert [f["name"] for f in setup["tools"][0]["functionDeclarations"]] == [
        "step_done",
        "step_skipped",
        "routine_finished",
    ]
    assert body["newSessionExpireTime"] == js.to_iso(js.from_ms(now + 60_000))
    assert body["expireTime"] == js.to_iso(js.from_ms(now + 600_000))
    assert setup["inputAudioTranscription"] == {}
    sent: list[Any] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"name": "auth_tokens/abc"})

    assert make(handler, body=body) == {"token": "auth_tokens/abc", "model": LIVE_MODEL}
    assert sent == [body]


def _held_calls(count: int) -> tuple[list[int], list[Any]]:
    """토큰 count개를 한꺼번에 — Google은 풀어 줄 때까지 답을 안 줌. → (동시에 가장 많이 도착한 수 · 도착한 수, 결과들)"""
    release = asyncio.Event()
    seen = [0, 0, 0]  # 지금, 가장 많았던 수, 전부

    async def handler(_request: httpx.Request) -> httpx.Response:
        seen[0] += 1
        seen[1] = max(seen[1], seen[0])
        seen[2] += 1
        await release.wait()
        seen[0] -= 1
        return httpx.Response(200, json={"name": "auth_tokens/abc"})

    async def go() -> list[Any]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            opts = {"http": client, "log": lambda *_: None}
            tasks = [asyncio.create_task(create_live_token("k", opts)) for _ in range(count)]
            async with asyncio.timeout(5):
                for _ in range(50):  # 줄 · 거절까지 자리를 잡게
                    await asyncio.sleep(0)
                while seen[0] < min(count, safety.config.LIMITS["live"]):
                    await asyncio.sleep(0.001)
                seen_before = seen[:]
                release.set()
                results = await asyncio.gather(*tasks, return_exceptions=True)
            assert seen_before[0] == seen_before[2]  # 풀기 전에는 상한만큼만 도착
            return results

    results = asyncio.run(go())
    return seen[1:], results


def test_동시에_4개까지만_보내고_나머지는_줄() -> None:
    assert safety.config.LIVE_TOKEN.limit == "live" and safety.config.LIMITS["live"] == 4
    (peak, total), results = _held_calls(10)
    assert (peak, total) == (4, 10)
    assert [r["token"] for r in results] == ["auth_tokens/abc"] * 10
    [bucket] = safety.registry().snapshot()["limits"]
    assert (bucket["name"], bucket["active"], bucket["waiting"], bucket["peak"]) == ("live", 0, 0, 4)


def test_줄까지_차면_보내지_않고_VOICE_UNAVAILABLE(monkeypatch) -> None:
    monkeypatch.setattr(safety.config, "QUEUE_SIZE", 0)
    (peak, total), results = _held_calls(6)
    assert (peak, total) == (4, 4)
    refused = [r for r in results if isinstance(r, AppError)]
    assert [(e.code, e.status) for e in refused] == [("VOICE_UNAVAILABLE", 503)] * 2
