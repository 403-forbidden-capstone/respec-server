"""alarm-briefing 판단 부분 — Edge briefing-run.test.ts의 흐름 시험 (가짜 TTS · 가짜 한도): 3 · 4단계 Gemini · 캐시 · 한도 · 429 · 동시 요청 · 출발"""

import asyncio

import pytest

from app.ai.llm_types import LlmClientError
from app.shared.briefing import GEMINI_STAGE
from app.shared.briefing_run import briefing_days, run_briefing
from app.shared.js import utc_ms


def run(coro):
    return asyncio.run(coro)


def kst(h: int, m: int = 0) -> int:
    return utc_ms(2026, 10, 11, h - 9, m)


# 10시 약속 · 준비 50 · 이동 40 → 8:25는 3단계, 8:30부터는 4단계
def source(**over) -> dict:
    return {
        "kind": "WAKE",
        "scheduledAtMs": kst(7, 30),
        "timeZone": "Asia/Seoul",
        "prefs": {},
        "importance": "LOW",
        "appointmentAtMs": kst(10),
        "prepMinutes": 50,
        "travelMinutes": 40,
        "departAtMs": kst(9, 10),
        "done": False,
        "appointments": [
            {"title": "팀플 회의", "atMs": kst(10), "importance": "LOW"},
            {"title": "지난 일", "atMs": kst(6), "importance": "NORMAL"},
        ],
        "todos": [],
        "sessions": [
            {
                "schema_version": "structured.v1",
                "session": {"reference_date": "2026-11-10"},
                "goals_routine": {
                    "goals": [{"habit": "irregular_wake", "goal_text": "일찍", "source": "stated"}]
                },
            }
        ],
        **over,
    }


class Fakes:
    """allow: 예약 가능 횟수(정수) 또는 늘 가능 / 불가. fail: 모든 호출 실패, fail_voice: 그 목소리만 실패"""

    def __init__(self, *, allow=True, fail=None, fail_voice=None) -> None:
        self.calls: list[dict] = []
        self.records: list[tuple] = []
        self.checks = 0

        async def tts(req):
            self.calls.append(req)
            await asyncio.sleep(0.005)
            if fail:
                raise fail
            if fail_voice == req["voice"]:
                raise RuntimeError("down")
            return {"mime": "audio/wav", "data": "UklGRg=="}

        async def reserve(_model):
            self.checks += 1
            ok = allow if isinstance(allow, bool) else self.checks <= allow
            return f"call-{self.checks}" if ok else None

        async def finish(_call_id, r):
            self.records.append((r["ok"], r["errorCode"]))

        self.deps = {"tts": tts, "quota": {"reserve": reserve, "finish": finish}}


def audio_levels(out) -> list[int]:
    return [a["level"] for a in out["audio"]]


def clip(out, level: int) -> dict:
    return next(c for c in out["clips"] if c["level"] == level)


def test_기준일_11월11일_아침_알람의_전날_밤_대화는_11월10일():
    assert briefing_days(kst(7), "Asia/Seoul") == {"day": "2026-11-11", "review": "2026-11-10"}


def test_4단계_먼저_3단계_다음_단계마다_한_번_1_2단계는_Android_문장():
    f = Fakes()
    out = run(run_briefing(source(), set(), f.deps))
    assert out["gemini"] == "MADE"
    assert out["levels"] == {"3": "MADE", "4": "MADE"}
    assert [(c["voice"], c["style"]) for c in f.calls] == [
        (GEMINI_STAGE[4]["voice"], GEMINI_STAGE[4]["style"]),
        (GEMINI_STAGE[3]["voice"], GEMINI_STAGE[3]["style"]),
    ]
    assert [c["model"] for c in f.calls] == ["gemini-3.8-flash-tts"] * 2
    assert f.calls[0]["text"] == clip(out, 4)["text"] and f.calls[1]["text"] == clip(out, 3)["text"]
    assert f.calls[0]["text"].startswith("야! 너 안 일어나?! 지금 안 일어나면 진짜 늦어!")
    assert audio_levels(out) == [4, 3]
    assert [a["hash"] for a in out["audio"]] == [clip(out, 4)["hash"], clip(out, 3)["hash"]]
    assert [c["level"] for c in out["clips"]] == [1, 2, 3, 4]
    assert '어제 다짐한 "일찍", 오늘 실천해 보자' in out["clips"][0]["text"]
    assert "지난 일" not in out["clips"][0]["text"]
    assert f.records == [(True, None), (True, None)]
    assert list(out) == ["enabled", "rule", "clips", "audio", "gemini", "levels"]


@pytest.mark.parametrize(
    "over", [{"scheduledAtMs": kst(6) - 86_400_000}, {"travelMinutes": None}, {"done": True}]
)
def test_긴급_불가면_3단계만(over):
    f = Fakes()
    out = run(run_briefing(source(**over), set(), f.deps))
    assert out["levels"] == {"3": "MADE"}
    assert [c["voice"] for c in f.calls] == ["Gacrux"]
    assert audio_levels(out) == [3] and len(out["clips"]) == 4


def test_폰에_열쇠가_있으면_다시_안_만듦_단계마다_따로():
    first = run(run_briefing(source(), set(), Fakes().deps))
    f = Fakes()
    again = run(run_briefing(source(), {a["hash"] for a in first["audio"]}, f.deps))
    assert again["gemini"] == "CACHED" and len(f.calls) + f.checks == 0
    only4 = next(a["hash"] for a in first["audio"] if a["level"] == 4)
    g = Fakes()
    part = run(run_briefing(source(), {only4}, g.deps))
    assert part["levels"] == {"3": "MADE", "4": "CACHED"}
    assert [c["voice"] for c in g.calls] == ["Gacrux"]


def test_한도_초과는_LIMITED_429는_기록하고_LIMITED_그_밖은_FAILED():
    limited = Fakes(allow=False)
    a = run(run_briefing(source(), set(), limited.deps))
    assert a["gemini"] == "LIMITED" and a["levels"] == {"3": "LIMITED", "4": "LIMITED"}
    assert limited.calls == [] and a["audio"] == []
    assert clip(a, 4)["text"].startswith("야! 너 안 일어나")

    r429 = Fakes(fail=LlmClientError("rate_limit", "quota", status=429))
    assert run(run_briefing(source(), set(), r429.deps))["gemini"] == "LIMITED"
    assert r429.records == [(False, "rate_limit"), (False, "rate_limit")]

    for fail, code in [
        (LlmClientError("connection", "offline"), "connection"),
        (LlmClientError("timeout", "slow"), "timeout"),
        (RuntimeError("down"), "unknown"),
    ]:
        boom = Fakes(fail=fail)
        c = run(run_briefing(source(), set(), boom.deps))
        assert c["gemini"] == "FAILED" and c["audio"] == []
        assert boom.records == [(False, code), (False, code)]


def test_한도가_하나면_4단계_먼저():
    f = Fakes(allow=1)
    out = run(run_briefing(source(), set(), f.deps))
    assert out["levels"] == {"3": "LIMITED", "4": "MADE"}
    assert audio_levels(out) == [4] and out["gemini"] == "LIMITED"
    assert [c["voice"] for c in f.calls] == ["Kore"]


def test_단계마다_따로_성공_실패():
    f = Fakes(fail_voice="Kore")
    out = run(run_briefing(source(), set(), f.deps))
    assert out["levels"] == {"3": "MADE", "4": "FAILED"}
    assert audio_levels(out) == [3] and out["audio"][0]["hash"] == clip(out, 3)["hash"]
    assert out["gemini"] == "FAILED"


def test_같은_음성을_동시에_두_번_요청해도_단계마다_한_번():
    f = Fakes()

    async def go():
        return await asyncio.gather(
            run_briefing(source(), set(), f.deps), run_briefing(source(), set(), f.deps)
        )

    x, y = run(go())
    assert len(f.calls) == 2 and f.checks == 2
    assert [a["hash"] for a in x["audio"]] == [a["hash"] for a in y["audio"]]


def test_한_요청이_끊겨도_같이_기다리는_요청은_음성을_받음():
    f = Fakes()

    async def go():
        first = asyncio.create_task(run_briefing(source(), set(), f.deps))
        await asyncio.sleep(0.001)
        second = asyncio.create_task(run_briefing(source(), set(), f.deps))
        await asyncio.sleep(0.001)
        first.cancel()
        return await second

    out = run(go())
    assert audio_levels(out) == [4, 3] and len(f.calls) == 2


def test_키_없음_NOT_CONFIGURED_끄면_아무것도_안_만듦_예전_상한_설정은_무시():
    quota = Fakes().deps["quota"]
    assert run(run_briefing(source(), set(), {"tts": None, "quota": quota}))["gemini"] == "NOT_CONFIGURED"
    f = Fakes()
    assert run(run_briefing(source(prefs={"enabled": False}), set(), f.deps)) == {
        "enabled": False,
        "rule": None,
        "clips": [],
        "audio": [],
        "gemini": "NOT_NEEDED",
    }
    capped = run(run_briefing(source(prefs={"coachMax": 3, "escalate": False}), set(), f.deps))
    assert capped["gemini"] == "MADE" and [c["level"] for c in capped["clips"]] == [1, 2, 3, 4]
    assert len(f.calls) == 2


def test_출발_알람은_대본_음성_예약_0회():
    dep = source(
        kind="DEPARTURE",
        scheduledAtMs=kst(9, 20),
        voiceTone="NEUTRAL",
        appointments=[{"title": "면접", "atMs": kst(10), "importance": "HIGH"}],
        todos=[{"title": "이력서", "type": "ITEM"}],
    )
    scripts = []

    async def script(x):
        scripts.append(x)
        return {"scripts": None, "status": "MADE"}

    for over in [
        {},
        {"voiceTone": "DIRECT"},
        {"scheduledAtMs": kst(9, 15), "voiceTone": "DIRECT"},
        {"scheduledAtMs": kst(9)},
    ]:
        f = Fakes()
        out = run(run_briefing({**dep, **over}, set(), {**f.deps, "script": script}))
        assert out["gemini"] == "NOT_NEEDED" and "levels" not in out and out["audio"] == []
        assert f.calls == [] and f.checks == 0
    assert scripts == []


def test_알람_뒤_일정이_없으면_대본_음성_0회_템플릿은_그대로_hold도_같음():
    scripts = []

    async def script(x):
        scripts.append(x)
        return {"scripts": None, "status": "MADE"}

    for over, hold in [
        (
            {
                "appointments": [{"title": "지난 일", "atMs": kst(6), "importance": "NORMAL"}],
                "appointmentAtMs": None,
            },
            False,
        ),
        ({}, True),
    ]:
        f = Fakes()
        out = run(run_briefing(source(**over), set(), {**f.deps, "script": script, "hold": hold}))
        assert scripts == [] and f.calls == [] and f.checks == 0
        assert out["enabled"] is True and [c["level"] for c in out["clips"]] == [1, 2, 3, 4]
        assert "script" not in out


def test_말소리가_시작_단계_음성_열쇠는_같음():
    for voice_tone, start in [("CALM", 1), ("NEUTRAL", 2), ("DIRECT", 3), (None, 2)]:
        out = run(run_briefing(source(voiceTone=voice_tone), set(), Fakes().deps))
        assert out["rule"]["startLevel"] == start
        assert out["rule"]["urgentAtMs"] == kst(10) - 90 * 60_000
        assert len(out["clips"]) == 4
    a = run(run_briefing(source(voiceTone="CALM"), set(), Fakes().deps))
    b = run(run_briefing(source(voiceTone="DIRECT"), set(), Fakes().deps))
    assert [c["hash"] for c in a["clips"]] == [c["hash"] for c in b["clips"]]


def test_예약이_던지거나_None이면_안_부르고_LIMITED():
    f = Fakes()

    async def reserve(_model):
        raise RuntimeError("db down")

    async def finish(*_a):
        return None

    out = run(run_briefing(source(), set(), {**f.deps, "quota": {"reserve": reserve, "finish": finish}}))
    assert out["gemini"] == "LIMITED" and f.calls == [] and len(out["clips"]) == 4


def test_여러_알람이_동시에_와도_원자적_예약_한도를_넘기지_않고_4단계_먼저():
    reserved = []
    calls = []

    async def reserve(_model):
        if len(reserved) < 2:
            reserved.append(1)
            return f"call-{len(reserved)}"
        return None

    async def finish(*_a):
        return None

    async def tts(req):
        calls.append(req)
        await asyncio.sleep(0.005)
        return {"mime": "audio/wav", "data": "UklGRg=="}

    deps = {"tts": tts, "quota": {"reserve": reserve, "finish": finish}}

    async def go():
        return await asyncio.gather(
            *(
                run_briefing(
                    source(appointments=[{"title": f"일정{i}", "atMs": kst(10), "importance": "LOW"}]),
                    set(),
                    deps,
                )
                for i in range(6)
            )
        )

    outs = run(go())
    audio = [a for o in outs for a in o["audio"]]
    assert len(calls) == 2 and len(audio) == 2
    assert all(a["level"] == 4 for a in audio)
