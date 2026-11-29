"""ai_calls 집계 — 14일 · 24시간, 이어 읽기, 실패해도 직전 값 유지"""

from datetime import UTC, datetime, timedelta

from app.ops import llm as llm_module
from app.ops.llm import COLUMNS, LlmCalls

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


def row(i: int, *, ago: timedelta, point="T1", ok=True, ms=1000, attempts=1, error=None) -> dict:
    return {
        "call_id": f"c{i}",
        "point": point,
        "model": "gemini-x",
        "ok": ok,
        "error_code": error,
        "latency_ms": ms,
        "attempts": attempts,
        "created_at": (NOW - ago).isoformat(),
    }


class Table:
    """PostgREST 흉내 — since 이상 · until 이하를 새 것부터 limit줄"""

    def __init__(self, rows: list[dict], limit: int = 2) -> None:
        self.rows, self.limit, self.calls, self.down = rows, limit, [], False

    def __call__(self, since: str, until: str | None) -> list[dict]:
        self.calls.append(since)
        if self.down:
            raise RuntimeError("HTTP 500")
        floor = datetime.fromisoformat(since)
        ceil = datetime.max.replace(tzinfo=UTC) if until is None else datetime.fromisoformat(until)
        found = [r for r in self.rows if floor <= datetime.fromisoformat(r["created_at"]) <= ceil]
        return sorted(found, key=lambda r: (r["created_at"], r["call_id"]), reverse=True)[: self.limit]


def test_never_asks_for_personal_columns():
    for column in ("io", "user_id", "session_id", "request_id"):
        assert column not in COLUMNS.split(",")


def test_pages_through_everything_and_aggregates():
    table = Table(
        [
            row(1, ago=timedelta(days=20)),  # 창 밖
            row(2, ago=timedelta(days=3), ms=1000),
            row(3, ago=timedelta(days=2), ms=3000, attempts=2),
            row(4, ago=timedelta(hours=3), ok=False, ms=9000, error="TIMEOUT"),
            row(5, ago=timedelta(hours=2), ok=False, ms=0, attempts=0, error="NOT_CONFIGURED"),
            row(6, ago=timedelta(hours=1), point="T3", ms=500),
        ]
    )
    llm = LlmCalls(table)
    llm.refresh(NOW)
    out = llm.summary(NOW)
    assert out["total"]["d14"]["calls"] == 5 and out["total"]["h24"]["calls"] == 3
    t1 = next(p for p in out["points"] if p["point"] == "T1")
    assert t1["d14"] == {
        "calls": 4,
        "fail": 2,
        "fail_rate": 0.5,
        "p50_ms": 3000,  # 시도 0(보내기 전 실패)은 걸린 시간에서 뺌
        "p95_ms": 9000,
        "retried": 1,
        "errors": {"NOT_CONFIGURED": 1, "TIMEOUT": 1},
    }
    assert out["points"][0]["point"] == "T1"
    assert out["error"] is None


def test_next_refresh_reads_only_recent_rows():
    table = Table([row(i, ago=timedelta(days=5) - timedelta(minutes=i)) for i in range(5)], limit=1000)
    llm = LlmCalls(table)
    llm.refresh(NOW)
    table.rows.append(row(99, ago=timedelta(minutes=1)))
    table.calls.clear()
    llm.refresh(NOW + timedelta(minutes=1))
    assert datetime.fromisoformat(table.calls[0]) > NOW - timedelta(days=5, minutes=15)
    assert llm.summary(NOW + timedelta(minutes=1))["total"]["d14"]["calls"] == 6


def test_full_reload_every_six_hours_drops_deleted_rows():
    table = Table([row(1, ago=timedelta(days=1)), row(2, ago=timedelta(hours=1))], limit=1000)
    llm = LlmCalls(table)
    llm.refresh(NOW)
    table.rows.pop(0)
    llm.refresh(NOW + timedelta(hours=7))
    assert llm.summary(NOW + timedelta(hours=7))["total"]["d14"]["calls"] == 1


def test_failure_keeps_previous_numbers():
    table = Table([row(1, ago=timedelta(hours=1))])
    llm = LlmCalls(table)
    llm.refresh(NOW)
    table.down = True
    llm.refresh(NOW + timedelta(minutes=1))
    out = llm.summary(NOW + timedelta(minutes=1))
    assert out["total"]["d14"]["calls"] == 1 and out["error"] == "HTTP 500"


def test_other_errors_show_only_their_kind():
    def boom(_since: str, _until: str | None) -> list[dict]:
        raise ValueError("text-that-may-hold-values")

    llm = LlmCalls(boom)
    llm.refresh(NOW)
    assert llm.summary(NOW)["error"] == "ValueError"


def hourly(count: int) -> list[dict]:
    """c1이 가장 새 것"""
    return [row(i, ago=timedelta(hours=i)) for i in range(1, count + 1)]


def test_row_limit_keeps_the_newest_and_says_so(monkeypatch):
    monkeypatch.setattr(llm_module, "MAX_ROWS", 5)
    llm = LlmCalls(Table(hourly(12), limit=3))
    llm.refresh(NOW)
    out = llm.summary(NOW)
    assert out["total"]["d14"]["calls"] == 5 and out["capped"] is True
    assert out["covered_from"] == (NOW - timedelta(hours=5)).isoformat()
    assert out["points"][0]["last_at"] == (NOW - timedelta(hours=1)).isoformat()


def test_page_limit_keeps_the_newest_and_says_so(monkeypatch):
    monkeypatch.setattr(llm_module, "MAX_PAGES", 2)
    llm = LlmCalls(Table(hourly(12), limit=3))
    llm.refresh(NOW)
    out = llm.summary(NOW)
    # 2쪽 = 3 + 2줄 (경계 한 줄은 겹침)
    assert out["total"]["d14"]["calls"] == 5 and out["capped"] is True
    assert out["points"][0]["last_at"] == (NOW - timedelta(hours=1)).isoformat()


def test_complete_read_is_not_capped(monkeypatch):
    monkeypatch.setattr(llm_module, "MAX_ROWS", 5)
    llm = LlmCalls(Table(hourly(5), limit=2))
    llm.refresh(NOW)
    out = llm.summary(NOW)
    assert out["total"]["d14"]["calls"] == 5
    assert out["capped"] is False and out["covered_from"] is None


def test_capped_stays_on_short_reads_until_a_full_reload_fits(monkeypatch):
    monkeypatch.setattr(llm_module, "MAX_ROWS", 5)
    table = Table(hourly(8), limit=1000)
    llm = LlmCalls(table)
    llm.refresh(NOW)
    table.rows.append(row(99, ago=timedelta(minutes=1)))
    table.calls.clear()
    llm.refresh(NOW + timedelta(minutes=1))
    out = llm.summary(NOW + timedelta(minutes=1))
    # 이어 읽기 — 최근 구간만 다시 읽고, 가장 옛 줄을 버림
    assert datetime.fromisoformat(table.calls[0]) > NOW - timedelta(hours=2)
    assert out["total"]["d14"]["calls"] == 5 and out["capped"] is True
    assert out["covered_from"] == (NOW - timedelta(hours=4)).isoformat()
    del table.rows[2:]
    llm.refresh(NOW + timedelta(hours=7))
    assert llm.summary(NOW + timedelta(hours=7))["capped"] is False


def test_gap_in_a_short_read_forces_a_full_reload(monkeypatch):
    table = Table([row(100, ago=timedelta(days=1))], limit=3)
    llm = LlmCalls(table)
    llm.refresh(NOW)
    monkeypatch.setattr(llm_module, "MAX_PAGES", 2)
    table.rows += [row(i, ago=timedelta(minutes=i)) for i in range(1, 13)]
    llm.refresh(NOW + timedelta(minutes=1))
    assert llm.summary(NOW + timedelta(minutes=1))["capped"] is True
    monkeypatch.setattr(llm_module, "MAX_PAGES", 60)
    table.calls.clear()
    llm.refresh(NOW + timedelta(minutes=2))
    assert datetime.fromisoformat(table.calls[0]) < NOW - timedelta(days=13)
    out = llm.summary(NOW + timedelta(minutes=2))
    assert out["total"]["d14"]["calls"] == 13 and out["capped"] is False


def test_bad_rows_are_skipped():
    table = Table([row(1, ago=timedelta(hours=1))], limit=1000)
    table.rows.append({"call_id": "x", "created_at": NOW.isoformat()})
    llm = LlmCalls(table)
    llm.refresh(NOW)
    assert llm.summary(NOW)["total"]["d14"]["calls"] == 1
