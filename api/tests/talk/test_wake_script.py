"""개인화 기상 대본 — Edge wake-script.test.ts의 흐름 시험: 가짜 Gemini(LlmClient) · 가짜 DB로 한 번 호출 · 실패 대체 · 캐시 · 한도 · run_briefing 연결"""

import asyncio
import json
from datetime import UTC, datetime

import pytest

from app.ai.gateway import LlmGateway
from app.ai.llm_types import LlmClientError, LlmResponse, Usage
from app.shared.briefing import briefing_clips
from app.shared.briefing_run import run_briefing
from app.shared.js import to_iso, utc_ms
from app.shared.wake_script import (
    WAKE_SCRIPT_SYSTEM,
    WAKE_SCRIPT_USER_PER_DAY,
    finalize_scripts,
    missing_facts,
    wake_script_input,
    wake_script_key,
    wake_scripts_for,
)
from app.talk.quota import QuotaGate, QuotaLog
from tests.fake_db import FakeDb

TZ = "Asia/Seoul"
ALARM = "11111111-1111-4111-8111-111111111111"
USER = "22222222-2222-4222-8222-222222222222"
MODEL = "gemini-3.5-flash-lite"


def run(coro):
    return asyncio.run(coro)


def kst(h: int, m: int = 0) -> int:
    return utc_ms(2026, 10, 14, h - 9, m)


def brief_input(**over) -> dict:
    return {
        "kind": "WAKE",
        "memo": {
            "wakeEarly": True,
            "overslept": True,
            "lateByOversleep": True,
            "snoozeRepeat": False,
            "goals": ["알람 미루지 않고 바로 일어나기"],
        },
        "appointments": [
            {"title": "팀플 발표", "atMs": kst(10), "importance": "HIGH"},
            {"title": "전공 수업", "atMs": kst(14), "importance": "NORMAL"},
            {"title": "헬스장", "atMs": kst(18), "importance": "LOW"},
        ],
        "todos": [{"title": t, "type": "ITEM"} for t in ["노트북", "발표 자료", "운동복"]],
        "departAtMs": None,
        "timeZone": TZ,
        **over,
    }


GOOD = {
    "level1": "좋은 아침이야. 오늘은 오전 10시에 팀플 발표가 있고, 오후 2시에 전공 수업, 저녁 6시에 헬스장 일정이 있어. 노트북이랑 발표 자료, 운동복도 잊지 말고 챙기자. 어제 알람을 미루지 않고 바로 일어나기로 다짐했지. 오늘부터 실천해 보자.",
    "level2": "이제 정말 일어나야 해. 오늘 오전 10시 팀플 발표부터 오후 2시 전공 수업, 저녁 6시 헬스장까지 일정이 많잖아. 노트북, 발표 자료, 운동복도 챙겨야 하고. 어제 알람 미루지 않고 바로 일어나기로 다짐했으니까 이제 그만 자고 일어나자. 지금 준비를 시작해야 해!",
    "level3": "야! 너 어제 늦잠 자서 지각했다며! 오늘 오전 10시에 팀플 발표 있고, 오후 2시에 전공 수업, 저녁 6시에 헬스장도 가야 하잖아! 노트북이랑 발표 자료, 운동복까지 챙겨야 하는데 계속 자면 어떡해. 어제 알람 미루지 않고 바로 일어나기로 했잖아! 얼른 일어나서 준비해!",
    "level4": "야! 지금 안 일어나면 오전 10시 팀플 발표 늦는다고! 오후 2시 전공 수업에 저녁 6시 헬스장도 있잖아! 노트북, 발표 자료, 운동복 챙겨야지! 어제 알람 미루지 않고 바로 일어나기로 다짐했잖아! 지금 당장 일어나서 준비해! 빨리 일어나!",
}
ALL_FACTS = ["오전 10시", "팀플 발표", "2시", "전공 수업", "6시", "헬스장", "노트북", "발표 자료", "운동복"]


def text_of(data) -> str:
    return json.dumps(data, ensure_ascii=False)


class FakeGemini:
    """준비한 답(글 · 오류)을 차례로, 받은 요청을 남김"""

    def __init__(self, *answers) -> None:
        self.answers = list(answers)
        self.requests: list = []

    async def create(self, request, *, timeout):
        self.requests.append(request)
        assert self.answers, "준비한 답이 없음 — 호출 수가 틀림"
        a = self.answers.pop(0)
        if isinstance(a, BaseException):
            raise a
        return LlmResponse(
            text=a, stop_reason="end_turn", usage=Usage(input_tokens=900, output_tokens=600), model=MODEL
        )


class Deps(dict):
    def __init__(self, client, db: FakeDb | None = None) -> None:
        db = db or FakeDb()
        calls: list = []

        async def record(call):
            calls.append(call)
            db.rows("ai_calls").append(
                {
                    "call_id": db.new_id(),
                    "user_id": USER,
                    "point": call.point,
                    "created_at": to_iso(datetime.now(UTC)),
                }
            )

        super().__init__(
            service=db,
            userId=USER,
            alarmId=ALARM,
            llm=LlmGateway(client),
            model=MODEL,
            record=record,
        )
        self.db = db
        self.calls = calls


def test_Gemini_한_번으로_4단계_보내는_글과_기록():
    g = FakeGemini(text_of(GOOD))
    d = Deps(g)
    x = wake_script_input(brief_input(), "2026-11-14")
    r = run(wake_scripts_for(d, x))
    assert r == {"scripts": GOOD, "status": "MADE"}
    assert len(g.requests) == 1
    assert [(c.point, c.ok, c.prompt_id, c.prompt_version) for c in d.calls] == [
        ("AW", True, "WAKE_SCRIPT", "v1")
    ]
    request = g.requests[0]
    assert request.system == WAKE_SCRIPT_SYSTEM
    assert (request.model, request.effort, request.max_tokens) == (MODEL, "low", 4096)
    # 실제 데이터가 user 글(JSON, 2칸 들여쓰기)로 감
    assert request.user == json.dumps(x, ensure_ascii=False, indent=2)
    assert request.schema["required"] == ["level1", "level2", "level3", "level4"]
    assert request.schema["properties"]["level1"] == {
        "type": "string",
        "description": "{maxLength: 800}",
    }
    texts = finalize_scripts(r["scripts"], x)
    assert list(texts) == ["1", "2", "3", "4"] and len(set(texts.values())) == 4
    for t in texts.values():
        assert all(w in t for w in ALL_FACTS)
        assert missing_facts(t, x) == {"appointments": False, "items": False, "goals": False}
    assert "!" not in texts["1"] + texts["2"] and "!" in texts["3"] and "!" in texts["4"]
    [saved] = d.db.rows("wake_scripts")
    assert saved["alarm_id"] == ALARM and saved["user_id"] == USER and saved["scripts"] == GOOD
    assert saved["input_hash"] == wake_script_key(x, MODEL) and saved["model"] == MODEL
    assert saved["updated_at"].endswith("Z")


@pytest.mark.parametrize(
    ("answer", "want"),
    [
        ('{"level1": "앞부분만', "FAILED"),
        (text_of({"level1": "a", "level2": "b"}), "FAILED"),
        (LlmClientError("bad_request", "400"), "FAILED"),
        (LlmClientError("rate_limit", "429"), "LIMITED"),
    ],
)
def test_잘못된_JSON_스키마_API_오류는_대본_없음_실패도_기록(answer, want):
    g = FakeGemini(answer)
    d = Deps(g)
    r = run(wake_scripts_for(d, wake_script_input(brief_input(), "2026-11-14")))
    assert r == {"scripts": None, "status": want}
    assert [c.ok for c in d.calls] == [False]
    assert d.db.rows("wake_scripts") == []


def test_키가_없으면_NOT_CONFIGURED_기록_없음():
    d = Deps(None)
    r = run(wake_scripts_for(d, wake_script_input(brief_input(), "2026-11-14")))
    assert r == {"scripts": None, "status": "NOT_CONFIGURED"} and d.calls == []


def test_5xx는_한_번_더():
    g = FakeGemini(LlmClientError("server", "500", status=500), text_of(GOOD))
    d = Deps(g)
    d["llm"].sleep = lambda _s: asyncio.sleep(0)
    r = run(wake_scripts_for(d, wake_script_input(brief_input(), "2026-11-14")))
    assert r["status"] == "MADE" and d.calls[0].attempts == 2


def test_사용량_관문이_막으면_LIMITED_호출_0번():
    log = QuotaLog()
    gate = QuotaGate({"rpm": 0, "tpm": 1, "rpd": 0, "concurrency": 0}, log)
    g = FakeGemini()
    d = Deps(g)
    d["gate"] = gate
    r = run(wake_scripts_for(d, wake_script_input(brief_input(), "2026-11-14")))
    assert r["status"] == "LIMITED" and g.requests == []
    assert (d.calls[0].attempts, d.calls[0].flags) == (0, ["quota:TPM"])
    assert log.in_flight == 0


def test_캐시_같으면_저장된_대본_바뀌면_새로_만들고_열쇠도_바뀜():
    g = FakeGemini(text_of(GOOD), text_of({**GOOD, "level3": f"{GOOD['level3']} 충전기도!"}))
    d = Deps(g)
    x = wake_script_input(brief_input(), "2026-11-14")
    assert run(wake_scripts_for(d, x))["status"] == "MADE"
    assert len(d.db.rows("wake_scripts")) == 1
    again = run(wake_scripts_for(d, x))
    assert again == {"scripts": GOOD, "status": "CACHED"} and len(g.requests) == 1

    changed = brief_input(todos=[*brief_input()["todos"], {"title": "충전기", "type": "ITEM"}])
    x2 = wake_script_input(changed, "2026-11-14")
    assert wake_script_key(x2, MODEL) != wake_script_key(x, MODEL)
    r2 = run(wake_scripts_for(d, x2))
    assert r2["status"] == "MADE" and len(g.requests) == 2 and len(d.db.rows("wake_scripts")) == 1
    assert wake_script_key(wake_script_input(brief_input(memo=None), "2026-11-14"), "m") != wake_script_key(
        x, "m"
    )
    assert wake_script_key(x, "other-model") != wake_script_key(x, MODEL)

    rule = {"urgentAtMs": None, "maxLevel": 4}
    profile = {"voice": "Kore", "tone": "FIRM"}
    a = briefing_clips(rule, profile, brief_input(), None, finalize_scripts(GOOD, x))
    b = briefing_clips(rule, profile, changed, None, finalize_scripts(r2["scripts"], x2))
    assert a[2]["hash"] != b[2]["hash"]


def test_하루_상한이면_부르지_않음_개인화할_것이_없으면_NOT_NEEDED():
    g = FakeGemini()
    d = Deps(g)
    for _ in range(WAKE_SCRIPT_USER_PER_DAY):
        d.db.rows("ai_calls").append(
            {
                "call_id": d.db.new_id(),
                "user_id": USER,
                "point": "AW",
                "created_at": to_iso(datetime.now(UTC)),
            }
        )
    assert run(wake_scripts_for(d, wake_script_input(brief_input(), "2026-11-14")))["status"] == "LIMITED"
    empty = wake_script_input(brief_input(memo=None, appointments=[], todos=[]), "2026-11-14")
    assert run(wake_scripts_for(d, empty)) == {"scripts": None, "status": "NOT_NEEDED"}
    assert g.requests == []


@pytest.mark.parametrize(
    ("table", "op", "want", "sent"),
    [
        ("wake_scripts", "select", "FAILED", 0),
        ("ai_calls", "select", "LIMITED", 0),
        ("wake_scripts", "upsert", "MADE", 1),
    ],
)
def test_DB_실패_캐시를_못_읽으면_안_부름_저장_실패는_대본을_그대로_씀(table, op, want, sent):
    g = FakeGemini(text_of(GOOD))
    d = Deps(g)
    d.db.fail_on.append({"table": table, "op": op})
    r = run(wake_scripts_for(d, wake_script_input(brief_input(), "2026-11-14")))
    assert r["status"] == want and len(g.requests) == sent


def test_기록이_던져도_대본은_그대로():
    g = FakeGemini(text_of(GOOD))
    d = Deps(g)

    async def boom(_call):
        raise RuntimeError("db")

    d["record"] = boom
    assert run(wake_scripts_for(d, wake_script_input(brief_input(), "2026-11-14")))["status"] == "MADE"


# --- run_briefing 연결 ---


def source(**over) -> dict:
    return {
        "kind": "WAKE",
        "scheduledAtMs": kst(7, 30),
        "timeZone": TZ,
        "prefs": {},
        "importance": "HIGH",
        "appointmentAtMs": kst(10),
        "prepMinutes": 50,
        "travelMinutes": 40,
        "departAtMs": None,
        "done": False,
        "appointments": brief_input()["appointments"],
        "todos": brief_input()["todos"],
        "sessions": [
            {
                "schema_version": "structured.v1",
                "session": {"reference_date": "2026-11-13"},
                "goals_routine": {
                    "goals": [
                        {
                            "habit": "snooze_repeat",
                            "goal_text": "알람 미루지 않고 바로 일어나기",
                            "source": "stated",
                        },
                        {"habit": "other", "goal_text": "짐작한 목표", "source": "inferred"},
                    ]
                },
                "schedule_outcomes": [{"is_late": True, "causes": ["overslept"], "source": "stated"}],
            }
        ],
        **over,
    }


async def _none(*_a):
    return None


NO_TTS = {"tts": None, "quota": {"reserve": _none, "finish": _none}}


def test_run_briefing_대본이_clips에_들어감():
    seen = []

    async def script(x):
        seen.append(x)
        return {"scripts": GOOD, "status": "MADE"}

    out = run(run_briefing(source(), set(), {**NO_TTS, "script": script}))
    assert out["script"] == "MADE"
    assert seen[0]["goals"] == ["알람 미루지 않고 바로 일어나기"] and seen[0]["date"] == "2026-11-14"
    assert seen[0]["appointments"][0]["thisAlarm"] is True
    assert [c["level"] for c in out["clips"]] == [1, 2, 3, 4]
    assert out["clips"][0]["text"].startswith("좋은 아침이야. 오늘은 오전 10시 팀플 발표,")
    assert "!" not in out["clips"][1]["text"]
    assert out["clips"][2]["text"].startswith("야! 오늘 오전 10시 팀플 발표,")
    assert "너 어제 늦잠 자서 지각했다며!" in out["clips"][2]["text"]
    assert [(c["pitch"], c["rate"]) for c in out["clips"]] == [(1, 1), (1, 1), (1.7, 1.5), (1.7, 1.5)]
    template = run(run_briefing(source(), set(), NO_TTS))
    assert "script" not in template and template["clips"][3]["hash"] != out["clips"][3]["hash"]


def test_run_briefing_대본_실패면_템플릿_전체_정보():
    async def script(_x):
        return {"scripts": None, "status": "FAILED"}

    out = run(run_briefing(source(), set(), {**NO_TTS, "script": script}))
    assert out["script"] == "FAILED"
    for c in out["clips"]:
        for w in [
            "오전 10시 팀플 발표",
            "오후 2시 전공 수업",
            "오후 6시 헬스장",
            "노트북",
            "발표 자료",
            "운동복",
            "알람 미루지 않고 바로 일어나기",
        ]:
            assert w in c["text"], (c["level"], w)
    assert "!" not in out["clips"][0]["text"] + out["clips"][1]["text"]


def test_run_briefing_전날_대화는_늘_넣고_출발은_대본_없음():
    seen = []

    async def script(x):
        seen.append(x)
        return {"scripts": None, "status": "FAILED"}

    run(run_briefing(source(prefs={"personal": False}), set(), {**NO_TTS, "script": script}))
    assert "알람 미루지 않고 바로 일어나기" in seen[0]["goals"]
    run(run_briefing(source(sessions=[]), set(), {**NO_TTS, "script": script}))
    assert seen[1]["goals"] == [] and "previousDay" not in seen[1]
    run(run_briefing(source(kind="DEPARTURE"), set(), {**NO_TTS, "script": script}))
    assert len(seen) == 2
