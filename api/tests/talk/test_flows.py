"""Edge 흐름 시험(voice.flow · voice.quota · voice-commit · auto-commit)의 처리 함수 호출을 서버 처리 함수로 다시 돌려 대조

자료: fixtures/flows/<시험>.json.gz (dev/ai_parity/record_flows.mjs). 호출 하나가 시험 하나. 진짜 Gemini는 안 부름.
  query  DB 쿼리를 Edge가 부른 순서대로 하나씩 맞춰 보고 Edge가 받은 결과를 돌려줌 — 표 · 조건 · 순서 · 쓰는 값이 같아야 함
         (DB 쿼리와 모델 호출이 섞인 순서까지)
  fake   Edge 시험이 부르기 전의 표를 가짜 DB(tests/fake_db.py)에 넣고 돌림 — 부른 뒤의 표가 같아야 함
둘 다 모델에 보내는 것(모델 이름 · 출력 상한 · system · user · effort · 스키마)과 돌려준 값 · 오류(코드 · 문구 · details)가 같아야 함.
서버 설계가 달라 건너뛰는 것: 시간 초과 뒤 Edge가 같은 요청을 다시 부른 호출 (서버 관문은 시간 초과를 다시 부르지 않음).
ai_calls 줄은 서버가 다르게 재는 칸만 빼고 견줌: latency_ms · cost_usd(서버 단가표) · cache_write_tokens(Gemini는 안 줌),
flags의 price_unknown(서버 단가표에 없는 시험 모델 이름) · 순서.
"""

import asyncio
import gzip
import json
from collections.abc import Generator
from functools import lru_cache
from pathlib import Path
from typing import Any

import pytest

from app.ai.cost import DailyLedger
from app.ai.gateway import LlmGateway, Models
from app.ai.llm_types import LlmClientError, LlmRequest, LlmResponse, Usage
from app.core.errors import AppError
from app.shared import js
from app.shared.supabase import Result
from app.talk.auto_commit import run_auto_commit
from app.talk.quota import QuotaGate, QuotaLog
from app.talk.turn import handle_voice_turn
from app.talk.voice_commit import commit_room, handle_voice_commit
from tests.fake_db import FakeDb

from .test_parity import decode, matches

FLOWS = Path(__file__).parent / "fixtures" / "flows"
_PASSIVE = ("now", "clock", "elapsed")


@lru_cache(maxsize=8)
def _file(name: str) -> dict[str, Any]:
    return json.loads(gzip.decompress((FLOWS / f"{name}.json.gz").read_bytes()))


def _expand(node: Any, blobs: dict[str, Any]) -> Any:
    if isinstance(node, dict):
        if len(node) == 1 and "$b" in node:
            return _expand(blobs[node["$b"]], blobs)
        return {k: _expand(v, blobs) for k, v in node.items()}
    if isinstance(node, list):
        return [_expand(v, blobs) for v in node]
    return node


def _cases() -> list[Any]:
    out = []
    for path in sorted(FLOWS.glob("*.json.gz")):
        name = path.name.removesuffix(".json.gz")
        data = _file(name)
        for i, raw in enumerate(data["cases"]):
            head = _expand(raw, data["blobs"]) if "$b" in raw else raw
            fn = _expand(head["fn"], data["blobs"])
            out.append(pytest.param(name, i, id=f"{name}-{i:03d}-{fn}"))
    return out


def _case(name: str, index: int) -> dict[str, Any]:
    data = _file(name)
    return _expand(data["cases"][index], data["blobs"])


def _skip_server_design(case: dict) -> None:
    calls = [e for e in case["events"] if e["k"] == "llm"]
    for first, second in zip(calls, calls[1:], strict=False):
        timed_out = "res" not in first and (first.get("err") or {}).get("kind") in (None, "timeout")
        if timed_out and first["req"] == second["req"]:
            pytest.skip("Edge는 시간 초과 뒤 같은 요청을 다시 부름 — 서버 관문은 다시 부르지 않음")


def _wire(value: Any) -> Any:
    """서버가 JSON으로 보내는 모양 (5.0 → 5 · NaN → null)"""
    return json.loads(js.js_json(value))


def _ai_call_rows(rows: Any) -> Any:
    def one(row: dict) -> dict:
        out = {k: v for k, v in row.items() if k not in ("latency_ms", "cost_usd", "cache_write_tokens")}
        if isinstance(out.get("flags"), list):
            out["flags"] = sorted(f for f in out["flags"] if f != "price_unknown")
        return out

    return [one(r) for r in rows] if isinstance(rows, list) else one(rows)


def _chain(chain: list[list[Any]]) -> list[list[Any]]:
    """TS · Python 쿼리 체인을 같은 모양으로"""
    table = chain[0][1][0]
    out = []
    for method, args in chain:
        if method == "select":
            columns = args[0] if args and args[0] else "*"
            opts = args[1] if len(args) > 1 and args[1] else {}
            out.append(["select", ["".join(columns.split()), opts.get("count"), bool(opts.get("head"))]])
        elif method == "order":
            opts = args[1] if len(args) > 1 and args[1] else {}
            out.append(["order", [args[0], opts.get("ascending", True)]])
        elif method in ("insert", "upsert") and table == "ai_calls":
            out.append([method, [_ai_call_rows(args[0]), *args[1:]]])
        else:
            out.append([method, args])
    return out


class Script:
    """Edge가 남긴 사건(DB · 모델 · 시각)을 순서대로"""

    def __init__(self, events: list[dict], *, strict: bool) -> None:
        self.events = events
        self.strict = strict  # True = DB와 모델이 섞인 순서까지
        self.used: set[int] = set()
        self.last = -1
        self.problems: list[str] = []
        self._now = [e["v"] for e in events if e["k"] == "now"]
        self._elapsed = [e["v"] for e in events if e["k"] == "elapsed"]
        self._n_now = self._n_elapsed = 0

    def fail(self, message: str) -> None:
        self.problems.append(message)

    def throws_now(self, table: str) -> str | None:
        """Edge 시험이 from을 바꿔 바로 던지게 한 자리면 그 문구"""
        for i, e in enumerate(self.events):
            if i in self.used or e["k"] in _PASSIVE:
                continue
            if "throwNow" in e and e["chain"] == [["from", [table]]]:
                self.used.add(i)
                self.last = i
                return e["throwNow"]
            return None
        return None

    def take(self, kind: str) -> dict | None:
        for i, e in enumerate(self.events):
            if i in self.used or e["k"] in _PASSIVE or (not self.strict and e["k"] != kind):
                continue
            if e["k"] != kind:
                self.fail(f"순서가 다름: 서버는 {kind}, Edge는 {_short(e)}")
                return None
            self.used.add(i)
            self.last = i
            return e
        self.fail(f"Edge에는 없는 {kind} 호출")
        return None

    def left(self) -> list[str]:
        return [
            _short(e)
            for i, e in enumerate(self.events)
            if i not in self.used and e["k"] in (("db", "llm") if self.strict else ("llm",))
        ]

    def clock(self) -> float:
        """그 자리의 Edge 시계 — 마지막으로 맞춘 사건 다음의 DB · 모델 사건 앞에서 마지막으로 읽은 값"""
        value = None
        for i, e in enumerate(self.events):
            if i > self.last and e["k"] not in _PASSIVE:
                break
            if e["k"] == "clock":
                value = e["v"]
        if value is None:
            value = next((e["v"] for e in self.events if e["k"] == "clock"), 0)
        return value

    def now(self):
        value = self._now[min(self._n_now, len(self._now) - 1)]
        self._n_now += 1
        return js.parse_iso(value)

    def elapsed(self) -> float:
        value = self._elapsed[min(self._n_elapsed, len(self._elapsed) - 1)]
        self._n_elapsed += 1
        return value


def _short(e: dict) -> str:
    if e["k"] == "db":
        return f"db[{e.get('client')}] {json.dumps(e['chain'], ensure_ascii=False)[:200]}"
    return e["k"]


class ReplayQuery:
    def __init__(self, db: "ReplayDb", chain: list[list[Any]]) -> None:
        self.db = db
        self.chain = chain

    def _add(self, method: str, *args: Any) -> "ReplayQuery":
        self.chain.append([method, list(args)])
        return self

    def select(self, columns: str = "*", *, count: str | None = None, head: bool = False):
        return self._add("select", columns, {"count": count, "head": head})

    def insert(self, rows: Any):
        return self._add("insert", rows)

    def upsert(self, rows: Any, **opts: Any):
        return self._add("upsert", rows, opts)

    def update(self, values: Any):
        return self._add("update", values)

    def delete(self):
        return self._add("delete")

    def eq(self, column: str, value: Any):
        return self._add("eq", column, value)

    def neq(self, column: str, value: Any):
        return self._add("neq", column, value)

    def gt(self, column: str, value: Any):
        return self._add("gt", column, value)

    def gte(self, column: str, value: Any):
        return self._add("gte", column, value)

    def lt(self, column: str, value: Any):
        return self._add("lt", column, value)

    def lte(self, column: str, value: Any):
        return self._add("lte", column, value)

    def is_(self, column: str, value: Any):
        return self._add("is", column, value)

    def in_(self, column: str, values: list[Any]):
        return self._add("in", column, values)

    def not_(self, column: str, operator: str, value: Any):
        return self._add("not", column, operator, value)

    def order(self, column: str, *, ascending: bool = True):
        return self._add("order", column, {"ascending": ascending})

    def limit(self, n: int):
        return self._add("limit", n)

    def single(self):
        return self._add("single")

    def maybe_single(self):
        return self._add("maybeSingle")

    async def _run(self) -> Result:
        script = self.db.script
        sent = _chain(_wire(self.chain))  # 보내는 순간의 값
        event = script.take("db")
        if event is None:
            raise RuntimeError("대조 자료에 없는 쿼리")
        if event["client"] != self.db.label:
            script.fail(f"다른 클라이언트: 서버 {self.db.label} · Edge {event['client']} {sent[0]}")
        problem = matches(_chain(event["chain"]), sent)
        if problem:
            script.fail(f"쿼리가 다름 {sent[0]}: {problem}")
        if "throw" in event:
            raise RuntimeError(event["throw"])
        res = event.get("res") or {}
        return Result(data=res.get("data"), error=res.get("error"), count=res.get("count"))

    def __await__(self) -> Generator[Any, None, Result]:
        return self._run().__await__()


class ReplayDb:
    def __init__(self, label: str, script: Script) -> None:
        self.label = label
        self.script = script

    def from_(self, table: str) -> ReplayQuery:
        thrown = self.script.throws_now(table)
        if thrown is not None:
            raise RuntimeError(thrown)
        return ReplayQuery(self, [["from", [table]]])

    def rpc(self, name: str, args: dict | None = None) -> ReplayQuery:
        return ReplayQuery(self, [["rpc", [name, args or {}]]])


class ReplayClient:
    def __init__(self, script: Script, fake: FakeDb | None) -> None:
        self.script = script
        self.fake = fake

    async def create(self, request: LlmRequest, *, timeout: float) -> LlmResponse:
        event = self.script.take("llm")
        if event is None:
            raise LlmClientError("unknown", "대조 자료에 없는 모델 호출")
        want = event["req"]
        system = want["system"]
        if not isinstance(system, str):
            system = "".join(block["text"] for block in system)
        content = want["messages"][0]["content"]
        if not isinstance(content, str):
            content = "".join(block.get("text", "") for block in content)
        output = want["output_config"]
        for what, expected, actual in (
            ("model", want["model"], request.model),
            ("max_tokens", want["max_tokens"], request.max_tokens),
            ("system", system, request.system),
            ("user", content, request.user),
            ("effort", output["effort"], request.effort),
            ("schema", output["format"]["schema"], _wire(request.schema)),
        ):
            problem = matches(expected, actual)
            if problem:
                self.script.fail(
                    f"모델 요청 {what}: {problem if what == 'schema' else _diff(expected, actual)}"
                )
        if self.fake is not None and "tables" in event:  # 시험이 모델을 기다리는 사이 DB를 고침
            self.fake.tables = json.loads(json.dumps(event["tables"]))
        if "res" in event:
            res = event["res"]
            usage = res.get("usage")
            details = (usage or {}).get("output_tokens_details") or {}
            return LlmResponse(
                text="".join(b.get("text", "") for b in res["content"] if b["type"] == "text"),
                stop_reason=res.get("stop_reason"),
                usage=None
                if usage is None
                else Usage(
                    input_tokens=usage.get("input_tokens"),
                    output_tokens=usage.get("output_tokens"),
                    cache_read_tokens=usage.get("cache_read_input_tokens"),
                    thinking_tokens=details.get("thinking_tokens"),
                ),
                model=res.get("model"),
                request_id=res.get("request_id"),
                refusal_category=(res.get("stop_details") or {}).get("category"),
            )
        err = event.get("err")
        if err is None:
            raise LlmClientError("timeout", "답이 안 옴")
        wait = err.get("retryAfterMs")
        raise LlmClientError(
            err.get("kind") or "unknown",
            err["message"],
            status=err.get("status"),
            request_id=err.get("requestId"),
            retry_after=None if wait is None else wait / 1000,
        )


def _diff(expected: Any, actual: Any) -> str:
    if not isinstance(expected, str) or not isinstance(actual, str):
        return f"{expected!r} ≠ {actual!r}"[:300]
    at = next((i for i, (a, b) in enumerate(zip(expected, actual, strict=False)) if a != b), None)
    at = min(len(expected), len(actual)) if at is None else at
    return f"{at}번째 글자부터 다름 {expected[max(0, at - 60) : at + 60]!r} ≠ {actual[max(0, at - 60) : at + 60]!r}"


def _deps(case: dict, script: Script, user_db: Any, service: Any, fake: FakeDb | None) -> dict:
    given = case["deps"]
    gateway = LlmGateway(
        ReplayClient(script, fake) if given["llm"] else None,
        models=Models(given["model"] or "시험-모델", None),  # 대체 · 헤징 없이 — Edge와 같은 호출 수
        ledger=DailyLedger(),
    )
    deps: dict[str, Any] = {"llm": gateway, "service": service}
    if given["userId"] is not None:
        deps["userId"] = given["userId"]
        deps["userDb"] = user_db
    if given["ioUserIds"] is not None:
        deps["ioUserIds"] = given["ioUserIds"]
    if given["parallelPreview"] is not None:
        deps["parallelPreview"] = given["parallelPreview"]
    quota = given["quota"]
    if quota is not None:
        used = QuotaLog()
        used.entries = [dict(e) for e in quota["entries"]]
        used.in_flight = quota["inFlight"]
        used.call_tokens = quota["callTokens"]
        used.now = lambda: quota["now"]
        deps["quota"] = QuotaGate(quota["limits"], used)
    kinds = {e["k"] for e in case["events"]}
    if "now" in kinds:
        deps["now"] = script.now
    if "clock" in kinds:
        deps["clock"] = script.clock
    if "elapsed" in kinds:
        deps["elapsed"] = script.elapsed
    return deps


async def _call(fn: str, deps: dict, args: list[Any]) -> Any:
    if fn == "handleVoiceTurn":
        return await handle_voice_turn(deps, *args)
    if fn == "handleVoiceCommit":
        return await handle_voice_commit(deps, *args)
    if fn == "commitRoom":
        return await commit_room(deps, *args)
    assert fn == "runAutoCommit", fn
    return await run_auto_commit(deps)


def _outcome(case: dict, script: Script, deps: dict) -> None:
    args = [decode(a) for a in case["args"]]
    want = case.get("error")
    try:
        result = asyncio.run(_call(case["fn"], deps, args))
    except AppError as error:
        if want is None:
            script.fail(f"오류가 남: {error.code} {error.message} {error.details}")
        elif (want["code"], want["message"]) != (error.code, error.message):
            script.fail(f"오류가 다름: {want['code']} {want['message']} ≠ {error.code} {error.message}")
        else:
            problem = matches(want["details"], None if error.details is None else _wire(error.details))
            if problem:
                script.fail(f"오류 details: {problem}")
        return
    except Exception as error:  # noqa: BLE001 — Edge도 같은 예외를 던졌는지 봄
        if want is None or want["message"] != str(error):
            script.fail(f"예외 {type(error).__name__}: {error}")
        return
    if want is not None:
        script.fail(f"오류가 나야 함: {want['code']} {want['message']}")
        return
    problem = matches(case["result"], _wire(result))
    if problem:
        script.fail(f"돌려준 값: {problem}")


def _report(script: Script) -> None:
    left = script.left()
    if left:
        script.fail(f"Edge만 부른 것 {len(left)}개: {left[:3]}")
    assert not script.problems, "\n".join(script.problems[:8])


@pytest.mark.parametrize(("name", "index"), _cases())
def test_query_순서까지_Edge와_같음(name: str, index: int) -> None:
    case = _case(name, index)
    assert not case["deps"]["customQuota"]
    _skip_server_design(case)
    script = Script(case["events"], strict=True)
    deps = _deps(case, script, ReplayDb("user", script), ReplayDb("service", script), None)
    _outcome(case, script, deps)
    _report(script)


def _fake_db(case: dict) -> FakeDb:
    before = case["before"]
    db = FakeDb()
    db.tables = json.loads(json.dumps(before["tables"]))
    db._seq = before["seq"]
    db.now = js.parse_iso(before["now"])
    db.fail_on = [dict(f) for f in before["failOn"]]
    return db


def _table_rows(tables: dict, name: str) -> Any:
    rows = _wire(tables.get(name) or [])
    return _ai_call_rows(rows) if name == "ai_calls" else rows


@pytest.mark.parametrize(("name", "index"), _cases())
def test_fake_가짜_DB의_결과가_Edge와_같음(name: str, index: int) -> None:
    case = _case(name, index)
    if not case["fakeOk"] or case["concurrent"]:
        pytest.skip("Edge 시험이 DB를 바꿔 끼웠거나 겹쳐 부른 호출 — query 대조만")
    _skip_server_design(case)
    script = Script(case["events"], strict=False)
    db = _fake_db(case)
    deps = _deps(case, script, db, db, db)
    _outcome(case, script, deps)
    after = case["after"]["tables"]
    for table in sorted(set(after) | set(db.tables)):
        problem = matches(_table_rows(after, table), _table_rows(db.tables, table))
        if problem:
            script.fail(f"표 {table}: {problem}")
    _report(script)
