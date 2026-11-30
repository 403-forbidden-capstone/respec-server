"""주간 AI 요약 — Edge weekly-summary.test.ts의 흐름 시험: 가짜 Gemini(LlmClient) · 가짜 DB. 네트워크 · 키 · 비용 0
기록 0 · 1 · 3 · 7일, 같은 기록이면 다시 안 부름, 추가 · 수정 · 삭제면 다시 만듦, 지난 주 유지, 실패 · 한도, 동시 요청은 한 번만
"""

import asyncio
import json
import time
from datetime import datetime, timedelta

import pytest

from app.ai.gateway import LlmGateway
from app.ai.llm_types import LlmClientError, LlmResponse, Usage
from app.ai.schema import to_api_schema
from app.core.errors import AppError
from app.shared.js import from_ms, parse_iso, to_iso
from app.shared.weekly_summary import (
    WEEKLY_SUMMARY_POINT,
    WEEKLY_SUMMARY_SCHEMA,
    WEEKLY_SUMMARY_SYSTEM,
    WEEKLY_SUMMARY_USER_PER_DAY,
    handle_weekly_summary,
    journal_text,
    parse_request,
    weekly_input,
    weekly_key,
)
from tests.fake_db import FakeDb, FakeQuery

ME = "11111111-1111-4111-8111-111111111111"
NOW = parse_iso("2026-11-26T21:00:00+09:00")  # 목요일
WEEK = "2026-11-23"  # 그 주 월요일
PREV = "2026-11-16"
MODEL = "gemini-3.5-flash-lite"


class _YieldingQuery(FakeQuery):
    """진짜 DB처럼 한 번 양보 — 동시에 온 요청이 Edge처럼 번갈아 돌게"""

    async def _run_async(self):
        await asyncio.sleep(0)
        return self._run()


class YieldingDb(FakeDb):
    def from_(self, table: str):
        return _YieldingQuery(self, table)


class FakeModel:
    def __init__(self) -> None:
        self.seen: list = []
        self.fail = False
        self.gate: asyncio.Event | None = None  # 있으면 모델 답을 늦춤
        self.plan: list[tuple[asyncio.Event, bool]] = []  # 다음 호출 하나만 늦추거나 빈 글 (넣은 차례대로)

    async def create(self, request, *, timeout):
        self.seen.append(request)
        n = len(self.seen)  # 글 번호는 요청한 차례
        step = self.plan.pop(0) if self.plan else None
        if step is not None:
            await step[0].wait()
        elif self.gate is not None:
            await self.gate.wait()
        if self.fail:
            raise LlmClientError("server", "fake 5xx", status=500)
        summary = " " if step is not None and step[1] else f"**요약 {n}**  이번 주 기록을 돌아봤어요."
        return LlmResponse(
            text=json.dumps({"summary": summary}, ensure_ascii=False),
            stop_reason="end_turn",
            usage=Usage(input_tokens=300, output_tokens=80, cache_read_tokens=0),
            model=MODEL,
            request_id=f"req_ws_{n}",
        )

    def hold_next(self, *, empty: bool = False) -> asyncio.Event:
        event = asyncio.Event()
        self.plan.append((event, empty))
        return event


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def with_claim_rpc(db: FakeDb) -> None:
    """claim_weekly_summary 흉내 — 줄이 없으면 잠금만 든 줄, 잠금이 비었거나 지났으면 잡음"""
    claims = [0]

    def claim(args):
        claims[0] += 1
        rows = db.rows("weekly_summaries")
        # 잡을 때마다 다른 값이 되게 (Windows 시계 눈금)
        until = to_iso(from_ms(now_ms() + int(args["p_seconds"]) * 1000 + claims[0]))
        row = next(
            (
                r
                for r in rows
                if r["user_id"] == args["p_user_id"] and r["week_start"] == args["p_week_start"]
            ),
            None,
        )
        if row is None:
            rows.append(
                {
                    "user_id": args["p_user_id"],
                    "week_start": args["p_week_start"],
                    "input_hash": None,
                    "summary": None,
                    "day_dates": None,
                    "model": None,
                    "generated_at": None,
                    "claimed_until": until,
                }
            )
            return True
        if row["claimed_until"] and parse_iso(row["claimed_until"]).timestamp() * 1000 >= now_ms():
            return False
        row["claimed_until"] = until
        return True

    db.rpc_handlers["claim_weekly_summary"] = claim


class Setup:
    def __init__(self) -> None:
        self.db = YieldingDb()
        self.db.now = NOW
        with_claim_rpc(self.db)
        self.model = FakeModel()

        async def no_wait(_seconds: float) -> None:
            return None

        async def sleep(_ms: float) -> None:
            await asyncio.sleep(0.001)

        self.deps = {
            "userId": ME,
            "userDb": self.db,
            "service": self.db,
            "llm": LlmGateway(self.model, sleep=no_wait),
            "model": MODEL,
            "now": lambda: NOW,
            "sleep": sleep,
        }

    def journal(self, date: str, text: str | None, edited: str | None = None) -> None:
        self.db.rows("daily_journals").append(
            {
                "journal_id": f"j-{date}",
                "user_id": ME,
                "record_date": date,
                "ai_summary": text,
                "edited_summary": edited,
                "is_edited": edited is not None,
            }
        )

    async def run(self, week_start: str = WEEK):
        return await handle_weekly_summary(self.deps, {"week_start": week_start})

    def user_input(self, i: int = -1) -> dict:
        return json.loads(self.model.seen[i].user)


def dates(start: str, n: int) -> list[str]:
    first = datetime.fromisoformat(start)
    return [(first + timedelta(days=i)).date().isoformat() for i in range(n)]


def sync(test):
    """async 시험을 asyncio.run으로"""

    def wrapper():
        asyncio.run(test())

    wrapper.__name__ = test.__name__
    return wrapper


async def code(awaitable) -> str:
    try:
        await awaitable
    except AppError as error:
        return error.code
    return "ok"


async def tick() -> None:
    await asyncio.sleep(0.03)


async def called(t: Setup, times: int = 1) -> None:
    """모델이 times번 불릴 때까지 — 그때는 잠금 줄이 만들어져 있음 (정해 둔 시간은 부하가 걸리면 모자람)"""
    async with asyncio.timeout(5):
        while len(t.model.seen) < times:
            await asyncio.sleep(0.001)


# ───── 기록 일수 ─────


@sync
async def test_0일은_모델을_안_부르고_summary_null():
    t = Setup()
    r = await t.run()
    assert r == {
        "week_start": WEEK,
        "week_end": "2026-11-29",
        "dates": [],
        "summary": None,
        "generated_at": None,
        "stale": False,
    }
    assert list(r) == ["week_start", "week_end", "dates", "summary", "generated_at", "stale"]
    assert t.model.seen == []
    assert t.db.rows("weekly_summaries") == []


@sync
async def test_1일은_그날_글만_보내고_나머지는_비었다고_알림():
    t = Setup()
    t.journal("2026-11-25", "팀플 회의를 하고 일찍 잤다.")
    r = await t.run()
    assert len(t.model.seen) == 1
    assert r["dates"] == ["2026-11-25"]
    assert r["summary"] == "요약 1 이번 주 기록을 돌아봤어요."  # 마크다운 · 겹친 공백 정리
    assert r["generated_at"] == "2026-11-26T12:00:00.000Z"
    sent = t.user_input()
    assert sent["recorded_day_count"] == 1
    assert [d["date"] for d in sent["days"]] == ["2026-11-25"]
    assert len(sent["missing_dates"]) == 6
    rows = [c for c in t.db.rows("ai_calls") if c["point"] == WEEKLY_SUMMARY_POINT]
    assert len(rows) == 1
    row = rows[0]
    assert row["io"] is None and row["session_id"] is None and row["user_id"] == ME
    assert (row["prompt_id"], row["prompt_version"], row["model"]) == ("WEEKLY_SUMMARY", "v1", MODEL)
    assert row["ok"] is True and row["error_code"] is None and row["attempts"] == 1
    assert (row["input_tokens"], row["output_tokens"], row["request_id"]) == (300, 80, "req_ws_1")
    assert row["created_at"] == "2026-11-26T21:00:00+09:00"
    saved = t.db.rows("weekly_summaries")[0]
    assert saved["model"] == MODEL and saved["claimed_until"] is None
    assert saved["day_dates"] == ["2026-11-25"]


@sync
async def test_모델에_보내는_요청_모양():
    t = Setup()
    t.journal("2026-11-24", "화요일")
    await t.run()
    request = t.model.seen[0]
    assert request.model == MODEL and request.max_tokens == 1024 and request.effort == "low"
    assert request.system == WEEKLY_SUMMARY_SYSTEM and request.images == ()
    assert request.schema == to_api_schema(WEEKLY_SUMMARY_SCHEMA).schema
    days = [{"date": "2026-11-24", "weekday": "화", "text": "화요일"}]
    assert request.user == weekly_input(WEEK, days)
    assert request.user.startswith('{\n  "period": "2026-11-23 ~ 2026-11-29",\n  "recorded_day_count": 1,')
    assert t.db.rows("weekly_summaries")[0]["input_hash"] == weekly_key(days)


@sync
async def test_3일은_빈_일기를_빼고_고친_일기는_고친_글로():
    t = Setup()
    t.journal("2026-11-23", "월요일 일기")
    t.journal("2026-11-24", "   ")
    t.journal("2026-11-26", "AI 원본", "내가 고친 글")
    t.journal("2026-11-27", "금요일 일기")
    r = await t.run()
    assert r["dates"] == ["2026-11-23", "2026-11-26", "2026-11-27"]
    assert [d["text"] for d in t.user_input()["days"]] == ["월요일 일기", "내가 고친 글", "금요일 일기"]
    assert t.user_input()["recorded_day_count"] == 3


@sync
async def test_7일은_빈_날_없음():
    t = Setup()
    for d in dates(WEEK, 7):
        t.journal(d, f"{d} 일기")
    r = await t.run()
    assert len(r["dates"]) == 7
    assert t.user_input()["missing_dates"] == []


@sync
async def test_주_밖의_일기는_안_셈():
    t = Setup()
    t.journal("2026-11-22", "지난 일요일")
    t.journal("2026-11-30", "다음 월요일")
    t.journal("2026-11-29", "이번 일요일")
    assert (await t.run())["dates"] == ["2026-11-29"]


# ───── 갱신과 캐시 ─────


@sync
async def test_기록이_그대로면_다시_안_부름():
    t = Setup()
    t.journal("2026-11-24", "화요일")
    a = await t.run()
    b = await t.run()
    assert len(t.model.seen) == 1
    assert a == b


@sync
async def test_추가_수정_삭제마다_다시_만들고_모두_지우면_요약도_지움():
    t = Setup()
    t.journal("2026-11-24", "화요일")
    await t.run()
    t.journal("2026-11-25", "수요일")  # 추가
    assert (await t.run())["dates"] == ["2026-11-24", "2026-11-25"]
    tue = next(j for j in t.db.rows("daily_journals") if j["record_date"] == "2026-11-24")
    tue.update(edited_summary="화요일 고침", is_edited=True)  # 수정
    await t.run()
    assert t.user_input()["days"][0]["text"] == "화요일 고침"
    t.db.tables["daily_journals"] = [
        j for j in t.db.rows("daily_journals") if j["record_date"] != "2026-11-25"
    ]  # 삭제
    assert (await t.run())["dates"] == ["2026-11-24"]
    assert len(t.model.seen) == 4
    t.db.tables["daily_journals"] = []
    empty = await t.run()
    assert empty["summary"] is None
    assert t.db.rows("weekly_summaries") == []
    assert len(t.model.seen) == 4


@sync
async def test_주차가_바뀌어도_지난_주_요약은_남고_다시_보면_부르지_않음():
    t = Setup()
    t.journal("2026-11-17", "지난주 화요일")
    prev = await t.run(PREV)
    t.journal("2026-11-24", "이번 주 화요일")
    cur = await t.run(WEEK)
    assert len(t.db.rows("weekly_summaries")) == 2
    assert await t.run(PREV) == prev
    assert cur["summary"] != prev["summary"]
    assert len(t.model.seen) == 2


# ───── 실패 ─────


@sync
async def test_모델_실패는_저장된_요약이_있으면_stale_없으면_LLM_UNAVAILABLE():
    t = Setup()
    t.journal("2026-11-24", "화요일")
    t.model.fail = True
    with pytest.raises(AppError) as error:
        await t.run()
    assert error.value.code == "LLM_UNAVAILABLE"
    assert error.value.message == "AI가 지금 답하지 못해요"
    assert error.value.details == {"code": "UPSTREAM", "requestId": None}
    row = t.db.rows("ai_calls")[0]
    assert row["ok"] is False and row["error_code"] == "UPSTREAM" and row["attempts"] == 2
    t.model.fail = False
    ok = await t.run()
    t.journal("2026-11-25", "수요일")
    t.model.fail = True
    stale = await t.run()
    assert {**stale, "stale": False} == ok
    assert stale["stale"] is True
    assert t.db.rows("weekly_summaries")[0]["claimed_until"] is None


@sync
async def test_하루_한도를_넘으면_부르지_않음():
    t = Setup()
    t.journal("2026-11-24", "화요일")
    for i in range(WEEKLY_SUMMARY_USER_PER_DAY):
        t.db.rows("ai_calls").append(
            {"call_id": f"c{i}", "user_id": ME, "point": WEEKLY_SUMMARY_POINT, "created_at": to_iso(NOW)}
        )
    with pytest.raises(AppError) as error:
        await t.run()
    assert error.value.code == "RATE_LIMITED"
    assert t.model.seen == [] and t.db.rpc_calls == []


@sync
async def test_하루_넘게_지난_호출은_한도에_안_셈():
    t = Setup()
    t.journal("2026-11-24", "화요일")
    old = to_iso(NOW - timedelta(hours=24, seconds=1))
    for i in range(WEEKLY_SUMMARY_USER_PER_DAY):
        t.db.rows("ai_calls").append(
            {"call_id": f"c{i}", "user_id": ME, "point": WEEKLY_SUMMARY_POINT, "created_at": old}
        )
    assert (await t.run())["stale"] is False


@sync
async def test_키_없음은_NOT_CONFIGURED_저장된_글이_있으면_stale():
    for llm in (None, LlmGateway(None)):
        t = Setup()
        t.deps["llm"] = llm
        t.journal("2026-11-24", "화요일")
        with pytest.raises(AppError) as error:
            await t.run()
        assert error.value.code == "NOT_CONFIGURED"
        assert t.db.rows("ai_calls") == [] and t.db.rpc_calls == []
    t = Setup()
    t.journal("2026-11-24", "화요일")
    first = await t.run()
    t.journal("2026-11-25", "수요일")
    t.deps["llm"] = None
    assert await t.run() == {**first, "stale": True}


@sync
async def test_사용량_관문에_막히면_보내지_않고_기록_한_줄():
    class Closed:
        async def check(self, need):
            return {"ok": False, "scope": "RPD", "retryAfterS": 3600}

        async def acquire(self):
            return {"ok": False, "scope": "RPD", "retryAfterS": 3600}

        def release(self):
            raise AssertionError("잡지 않은 자리는 안 풂")

    t = Setup()
    t.deps["gate"] = Closed()
    t.journal("2026-11-24", "화요일")
    with pytest.raises(AppError) as error:
        await t.run()
    assert error.value.details == {"code": "RATE_LIMITED", "requestId": None}
    assert t.model.seen == []
    row = t.db.rows("ai_calls")[0]
    assert row["attempts"] == 0 and row["flags"] == ["quota:RPD"] and row["cost_usd"] is None
    assert t.db.rows("weekly_summaries")[0]["claimed_until"] is None


# ───── 동시 요청 ─────


@sync
async def test_같은_주를_동시에_3번_요청해도_Gemini는_한_번_모두_같은_글():
    t = Setup()
    t.journal("2026-11-24", "화요일")
    t.model.gate = asyncio.Event()
    tasks = [asyncio.create_task(t.run()) for _ in range(3)]
    await called(t)
    await tick()  # 셋 다 잠금 단계까지 감
    t.model.gate.set()
    a, b, c = await asyncio.gather(*tasks)
    assert len(t.model.seen) == 1
    assert b == a and c == a
    assert a["stale"] is False
    assert t.db.rows("weekly_summaries")[0]["claimed_until"] is None  # 저장하며 잠금도 풂


@sync
async def test_잡은_요청이_실패하면_기다린_요청은_CONFLICT_잠금은_풀림():
    t = Setup()
    t.journal("2026-11-24", "화요일")
    t.model.gate = asyncio.Event()
    t.model.fail = True
    first = asyncio.create_task(code(t.run()))
    second = asyncio.create_task(code(t.run()))
    await called(t)
    await tick()
    t.model.gate.set()
    assert await asyncio.gather(first, second) == ["LLM_UNAVAILABLE", "CONFLICT"]

    def calls() -> int:
        return sum(1 for c in t.db.rows("ai_calls") if c["point"] == WEEKLY_SUMMARY_POINT)

    assert calls() == 1  # 실패한 요청의 호출 한 줄 (5xx 다시 시도는 그 안의 시도)
    t.model.gate = None
    t.model.fail = False
    assert len((await t.run())["dates"]) == 1
    assert calls() == 2


@sync
async def test_남의_주_다른_주는_잠금이_따로():
    t = Setup()
    t.journal("2026-11-17", "지난주")
    t.journal("2026-11-24", "이번 주")
    prev, cur = await asyncio.gather(t.run(PREV), t.run(WEEK))
    assert len(t.model.seen) == 2
    assert [prev["dates"], cur["dates"]] == [["2026-11-17"], ["2026-11-24"]]


# ───── 잠금 주인 · 만드는 사이 바뀐 기록 ─────


def week_row(t: Setup) -> dict:
    return next(r for r in t.db.rows("weekly_summaries") if r["week_start"] == WEEK)


def expire(t: Setup) -> None:
    week_row(t)["claimed_until"] = to_iso(from_ms(now_ms() - 1000))


@sync
async def test_잠금이_지나_다른_요청이_잡으면_앞_요청은_그_잠금과_글을_안_건드림():
    t = Setup()
    t.journal("2026-11-24", "화요일")
    before = len(t.model.seen)
    open_a = t.model.hold_next()
    a = asyncio.create_task(t.run())
    await called(t, before + 1)
    expire(t)  # A의 잠금이 지남 (모델이 30초를 넘김)
    await asyncio.sleep(0.005)  # 두 잠금의 시각이 같은 밀리초가 되지 않게
    open_b = t.model.hold_next()
    b = asyncio.create_task(t.run())
    await called(t, before + 2)
    lock_b = week_row(t)["claimed_until"]
    assert lock_b and parse_iso(lock_b).timestamp() * 1000 > now_ms()
    open_a.set()
    ra = await a
    assert ra["summary"] == "요약 1 이번 주 기록을 돌아봤어요."  # 지금 기록으로 만든 글이라 돌려는 줌
    assert week_row(t)["claimed_until"] == lock_b
    assert week_row(t)["summary"] is None  # A는 저장 안 함
    open_b.set()
    rb = await b
    assert rb["summary"] == "요약 2 이번 주 기록을 돌아봤어요."
    assert (week_row(t)["summary"], week_row(t)["claimed_until"]) == (rb["summary"], None)


@sync
async def test_잠금을_잃은_요청이_실패해도_다른_요청의_잠금은_그대로():
    t = Setup()
    t.journal("2026-11-24", "화요일")
    before = len(t.model.seen)
    open_a = t.model.hold_next(empty=True)
    a = asyncio.create_task(code(t.run()))
    await called(t, before + 1)
    expire(t)
    await asyncio.sleep(0.005)  # 두 잠금의 시각이 같은 밀리초가 되지 않게
    open_b = t.model.hold_next()
    b = asyncio.create_task(t.run())
    await called(t, before + 2)
    lock_b = week_row(t)["claimed_until"]
    open_a.set()
    assert await a == "LLM_UNAVAILABLE"
    assert week_row(t)["claimed_until"] == lock_b
    open_b.set()
    assert (await b)["stale"] is False


@sync
async def test_만드는_사이_일기를_고치면_저장하지_않고_다음_요청이_다시_만듦():
    t = Setup()
    t.journal("2026-11-24", "화요일")
    before = len(t.model.seen)
    open_ = t.model.hold_next()
    a = asyncio.create_task(code(t.run()))
    await called(t, before + 1)
    t.db.rows("daily_journals")[0].update(edited_summary="화요일 고침", is_edited=True)
    open_.set()
    assert await a == "CONFLICT"  # 저장된 글도 없어서
    assert (week_row(t)["summary"], week_row(t)["claimed_until"]) == (None, None)
    again = await t.run()
    assert t.user_input()["days"][0]["text"] == "화요일 고침"
    assert again["stale"] is False
    assert week_row(t)["summary"] == again["summary"]


@sync
async def test_저장된_요약이_있는데_일기가_바뀌면_저장된_글을_stale로():
    t = Setup()
    t.journal("2026-11-24", "화요일")
    first = await t.run()
    t.journal("2026-11-25", "수요일")
    before = len(t.model.seen)
    open_ = t.model.hold_next()
    a = asyncio.create_task(t.run())
    await called(t, before + 1)
    t.journal("2026-11-26", "목요일")
    open_.set()
    r = await a
    assert (r["summary"], r["dates"], r["stale"]) == (first["summary"], ["2026-11-24"], True)
    assert week_row(t)["summary"] == first["summary"]


@sync
async def test_만드는_사이_일기를_모두_지우면_저장하지_않고_다음_요청은_줄_삭제():
    t = Setup()
    t.journal("2026-11-24", "화요일")
    before = len(t.model.seen)
    open_ = t.model.hold_next()
    a = asyncio.create_task(code(t.run()))
    await called(t, before + 1)
    t.db.tables["daily_journals"] = []
    open_.set()
    assert await a == "CONFLICT"
    again = await t.run()
    assert (again["summary"], again["dates"]) == (None, [])
    assert t.db.rows("weekly_summaries") == []


@sync
async def test_DB_읽기_오류는_INTERNAL():
    t = Setup()
    t.db.fail_on.append({"table": "daily_journals", "op": "select"})
    with pytest.raises(AppError) as error:
        await t.run()
    assert error.value.code == "INTERNAL"


# ───── 요청 · 글 규칙 ─────


def test_월요일_YYYY_MM_DD만_받음():
    assert parse_request({"week_start": WEEK}) == WEEK
    bad = [{"week_start": "2026-11-24"}, {"week_start": "2026-02-30"}, {"week_start": "11/23"}, {}]
    for raw in [*bad, {"week_start": "2026-13-01"}, {"week_start": "２０２６-11-23"}]:
        with pytest.raises(AppError) as error:
            parse_request(raw)
        assert error.value.code == "VALIDATION_FAILED"


def test_journal_text는_고쳤을_때만_고친_글():
    row = {"record_date": WEEK, "ai_summary": " AI ", "edited_summary": None, "is_edited": False}
    assert journal_text(row) == "AI"
    assert journal_text({**row, "ai_summary": "AI", "edited_summary": "고침", "is_edited": True}) == "고침"
    assert journal_text({**row, "ai_summary": "AI", "edited_summary": "남은 글"}) == "AI"
