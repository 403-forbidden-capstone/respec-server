"""사용량 관문 — Edge ai/quota.test.ts의 흐름 시험 (callLlm + 관문은 tests/ai/test_custom_calls.py)"""

import asyncio

from app.talk.quota import CALL_TOKENS_GUESS, DEFAULT_QUOTA, QuotaGate, QuotaLog, quota_from_env

LIMITS = {"rpm": 10, "tpm": 1000, "rpd": 100, "concurrency": 2}


def run(coro):
    return asyncio.run(coro)


def log_with(call_tokens: int = 100, minute_requests: int = 0, minute_tokens: int = 0) -> QuotaLog:
    log = QuotaLog()
    log.call_tokens = call_tokens
    for _ in range(minute_requests):
        log.entries.append({"at": log.now(), "tokens": 0})
    if minute_tokens:
        log.entries.append({"at": log.now(), "tokens": minute_tokens})
    return log


def test_기본값_비우면_기본값_숫자가_아니거나_음수면_기본값_0은_끔():
    assert DEFAULT_QUOTA == {"rpm": 8, "tpm": 200_000, "rpd": 300, "concurrency": 4}
    assert quota_from_env(lambda _n: None) == DEFAULT_QUOTA
    values = {"AI_LIMIT_RPM": "8", "AI_LIMIT_TPM": "200000", "AI_LIMIT_RPD": "300"}
    assert quota_from_env(values.get) == {**DEFAULT_QUOTA}
    odd = {
        "AI_LIMIT_RPM": "15",
        "AI_LIMIT_TPM": "abc",
        "AI_LIMIT_RPD": "-3",
        "AI_LIMIT_CONCURRENCY": "0",
    }
    assert quota_from_env(odd.get) == {"rpm": 15, "tpm": 200_000, "rpd": 300, "concurrency": 0}
    # JS Number("") = 0, Number("1.9") → floor 1, "Infinity"는 유한하지 않아 기본값
    assert (
        quota_from_env({"AI_LIMIT_RPM": "", "AI_LIMIT_TPM": "1.9", "AI_LIMIT_RPD": "Infinity"}.get)["rpm"]
        == 0
    )
    assert quota_from_env({"AI_LIMIT_TPM": "1.9"}.get)["tpm"] == 1
    assert quota_from_env({"AI_LIMIT_RPD": "Infinity"}.get)["rpd"] == 300


def test_요청_안에서_토큰이_쌓이는_것도_막음():
    gate = QuotaGate({"rpm": 0, "rpd": 0, "concurrency": 0, "tpm": 1000}, log_with(100, 0, 700))

    async def go():
        for _ in range(3):
            assert (await gate.acquire())["ok"] is True  # 800 · 900 · 1000
            gate.release()
        return await gate.acquire()  # 1100 > 1000

    v = run(go())
    assert (v["ok"], v["scope"]) == (False, "TPM")


def test_다시_시도도_한_번으로_셈():
    gate = QuotaGate({**LIMITS, "rpm": 3}, log_with(100, 1))

    async def go():
        assert (await gate.acquire())["ok"]
        gate.release()
        assert (await gate.acquire())["ok"]
        gate.release()
        return await gate.acquire()

    v = run(go())
    assert (v["ok"], v["scope"]) == (False, "RPM")


def test_같은_기록을_쓰는_관문_여럿이_동시에_와도_합이_한도를_넘지_않음():
    log = log_with(6000, 7)
    gates = [QuotaGate(DEFAULT_QUOTA, log) for _ in range(4)]

    async def go():
        return await asyncio.gather(*(g.acquire() for g in gates))

    assert sum(v["ok"] for v in run(go())) == 1
    assert log.usage()["minuteRequests"] == 8


def test_동시_요청_자리는_release로_돌려줌_막힌_acquire는_자리를_안_잡음():
    log = log_with()
    gate = QuotaGate({**LIMITS, "rpm": 0, "concurrency": 1}, log)
    other = QuotaGate({**LIMITS, "rpm": 0, "concurrency": 1}, log)

    async def go():
        assert (await gate.acquire())["ok"]
        assert log.in_flight == 1
        assert not (await other.acquire())["ok"]
        other.release()  # 잡지 않은 자리는 놓지 않음
        assert log.in_flight == 1
        gate.release()
        assert log.in_flight == 0

    run(go())


def test_1분_안은_요청과_토큰_하루는_24시간():
    now = 1_794_000_000_000
    log = QuotaLog()
    log.now = lambda: now
    log.entries.extend(
        [
            {"at": now - 10_000, "tokens": 400},
            {"at": now - 30_000, "tokens": 50},
            {"at": now - 3_600_000, "tokens": 950},
            {"at": now - 25 * 3_600_000, "tokens": 1},
        ]
    )
    assert log.usage() == {
        "minuteRequests": 2,
        "minuteTokens": 450,
        "dayRequests": 3,
        "callTokens": CALL_TOKENS_GUESS,
    }
    assert len(log.entries) == 3


def test_1분이_지나면_다시_보낼_수_있음():
    clock = [1_000_000]
    log = QuotaLog()
    log.now = lambda: clock[0]
    gate = QuotaGate(DEFAULT_QUOTA, log)

    async def go():
        for _ in range(8):
            assert (await gate.acquire())["ok"]
            gate.release()
        assert not (await gate.acquire())["ok"]
        clock[0] += 61_000
        assert (await gate.acquire())["ok"]

    run(go())
