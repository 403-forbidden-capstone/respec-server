"""call_point의 사용량 관문(gate) · 기록 끄기(record_call=False) — 본 레포 llm.ts callOnce의 gate 처리 (E5 대화)"""

from app.ai.gateway import _gate_reason
from app.talk.quota import QuotaGate, QuotaLog

from .test_gateway import (
    FALLBACK,
    PRIMARY,
    FakeLlm,
    Records,
    answer,
    ask,
    gateway,
    quick_hedge,  # noqa: F401 — fixture
    run,
    server_error,
)


def limited(rpm: int) -> tuple[QuotaGate, QuotaLog]:
    log = QuotaLog()
    return QuotaGate({"rpm": rpm, "tpm": 0, "rpd": 0, "concurrency": 0}, log), log


def test_첫_보내기_전에_막히면_보내지_않고_quota_표시() -> None:
    client = FakeLlm(primary=[answer()])
    records = Records()
    gate, log = limited(1)
    log.entries.append({"at": log.now(), "tokens": 0})
    gw = gateway(client, recorder=records)
    result = run(ask(gw, "T1", gate=gate))
    assert (result.ok, result.code, result.call.attempts) == (False, "RATE_LIMITED", 0)
    assert result.call.flags == ["quota:RPM"]
    assert result.reason == _gate_reason({"scope": "RPM", "retryAfterS": 60})
    assert result.call.model == PRIMARY and client.calls == []
    assert len(records) == 1
    assert gw.ledger.snapshot()["spent_usd"] == 0


def test_다시_보내기만_막히면_앞_시도의_실패() -> None:
    client = FakeLlm(primary=[server_error()], fallback=[answer()])
    gate, log = limited(1)
    result = run(ask(gateway(client), "T3", gate=gate))
    assert (result.ok, result.code, result.call.attempts) == (False, "UPSTREAM", 1)
    assert client.models == [PRIMARY]  # 다시 · 대체 모두 관문이 막음
    assert log.in_flight == 0


def test_보낼_때마다_관문에_셈() -> None:
    client = FakeLlm(primary=[server_error()], fallback=[answer()])
    gate, log = limited(10)
    result = run(ask(gateway(client), "T3", gate=gate))
    assert result.ok and client.models == [PRIMARY, PRIMARY, FALLBACK]
    assert len(log.entries) == 3 and log.in_flight == 0


def test_자리가_없으면_헤징을_안_보냄(quick_hedge) -> None:  # noqa: F811
    client = FakeLlm(primary=[(0.08, answer({"reply": "네.", "acts": [], "end": False}))])
    gate, log = limited(1)
    result = run(ask(gateway(client), "T1", gate=gate))
    assert result.ok and client.models == [PRIMARY]
    assert "hedge" not in result.call.flags and len(log.entries) == 1


def test_record_call_False면_기록하지_않음() -> None:
    records = Records()
    result = run(ask(gateway(FakeLlm(primary=[answer()]), recorder=records), "T3", record_call=False))
    assert result.ok and records == []
