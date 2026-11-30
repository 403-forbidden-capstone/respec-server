"""build_summary — 표본 상한 표시 · 멈춘 컨테이너 · 오래된 scheduler 값"""

from app.ops.registry import Registry
from app.ops.summary import STALE_SECONDS, ReportStore, build_summary

NOW = 1_800_000_000.0
MEMORY = {"capacity": {"container": {"used_bytes": 30, "limit_bytes": 100}}}


def registry(capacity: int = 2048) -> Registry:
    return Registry(capacity=capacity, clock=lambda: NOW)


def build(reg: Registry, reports: ReportStore | None = None) -> dict:
    return build_summary(
        version="v", registry=reg, reports=reports or ReportStore(), own_capacity={}, now=NOW
    )


def containers(reports: ReportStore) -> dict:
    return {c["name"]: c for c in build(registry(), reports)["capacity"]["containers"]}


def test_capped_only_when_samples_hit_the_limit():
    reg = registry(capacity=3)
    for _ in range(5):
        reg.route("/fn/a", 200, 10)
        reg.upstream("kakao_walk", 200, 10)
    reg.route("/fn/b", 200, 10)
    out = build(reg)
    rows = {r["path"]: r for r in out["routes"]}
    assert rows["/fn/a"]["h1"]["count"] == 3 and rows["/fn/a"]["h1"]["capped"] is True
    assert rows["/fn/b"]["h1"]["capped"] is False
    assert out["routes_total"]["h1"]["capped"] is True
    walk = next(u for u in out["upstreams"] if u["name"] == "kakao_walk")
    assert walk["h1"]["capped"] is True and walk["today"]["calls"] == 5


def test_own_samples_are_not_cut_to_the_export_limit():
    reg = registry()
    for _ in range(1200):
        reg.upstream("supabase", 200, 5)
    row = next(u for u in build(reg)["upstreams"] if u["name"] == "supabase")
    assert row["h1"]["count"] == 1200 and row["h1"]["capped"] is False


def test_stopped_container_has_no_memory_value():
    reports = ReportStore()
    reports.put("scheduler", MEMORY, NOW)
    reports.put("host", {"containers": [{"name": "scheduler", "state": "exited", "restarts": 2}]}, NOW)
    row = containers(reports)["scheduler"]
    assert row["state"] == "exited" and row["used_bytes"] is None and row["restarts"] == 2


def test_old_scheduler_report_does_not_show_its_memory():
    reports = ReportStore()
    reports.put("scheduler", MEMORY, NOW - STALE_SECONDS)
    assert containers(reports)["scheduler"]["used_bytes"] == 30
    reports.put("scheduler", MEMORY, NOW - STALE_SECONDS - 1)
    assert "scheduler" not in containers(reports)


def test_predict_row_has_counts_fallback_rate_and_wait_time():
    reg = registry()
    for ms in range(1, 19):  # 18건 성공 1 ~ 18ms
        reg.predict("c1w4", True, ms)
    reg.predict("c1w4", False, 1500)  # 대체 2건
    reg.predict("c1w4", False, 0)
    scheduler = registry()
    scheduler.predict("pure_prep_v2", False, 30)
    reports = ReportStore()
    reports.put("scheduler", {"metrics": scheduler.export()}, NOW)
    rows = {r["kind"]: r for r in build(reg, reports)["predict"]}
    assert rows["c1w4"]["h1"] == {
        "attempts": 20,
        "fallback": 2,
        "fallback_rate": 0.1,
        "p50_ms": 9,
        "p95_ms": 18,
    }
    assert rows["c1w4"]["today"] == {"attempts": 20, "fallback": 2, "fallback_rate": 0.1}
    assert rows["pure_prep_v2"]["h1"]["p95_ms"] == 30


def test_predict_row_without_calls_has_no_rate_or_wait_time():
    row = next(r for r in build(registry())["predict"] if r["kind"] == "c1w4")
    assert row["h1"] == {
        "attempts": 0,
        "fallback": 0,
        "fallback_rate": None,
        "p50_ms": None,
        "p95_ms": None,
    }
