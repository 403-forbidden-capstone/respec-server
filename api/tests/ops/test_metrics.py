"""링 버퍼 · 지표 모음 · 용량 읽기 — 메모리가 늘지 않는지, 셈이 맞는지"""

from datetime import datetime

from app.ops import capacity
from app.ops.registry import KEY_LIMIT, KST, OTHER, Registry, kst_date
from app.ops.rings import Ring, p50_p95, percentile


def test_ring_keeps_only_latest_and_never_grows():
    ring = Ring(4)
    sizes = (ring._t.buffer_info()[1], ring._ms.buffer_info()[1], ring._code.buffer_info()[1])
    for i in range(1000):
        ring.add(float(i), i * 1.5, 200)
    assert len(ring) == 4
    assert [t for t, _, _ in ring.samples()] == [996.0, 997.0, 998.0, 999.0]
    assert (ring._t.buffer_info()[1], ring._ms.buffer_info()[1], ring._code.buffer_info()[1]) == sizes
    assert [t for t, _, _ in ring.samples(since=998.0)] == [998.0, 999.0]
    assert [t for t, _, _ in ring.samples(limit=2)] == [998.0, 999.0]


def test_ring_clamps_codes_into_two_bytes():
    ring = Ring(2)
    ring.add(1.0, 1.0, 10**9)
    assert ring.samples()[0][2] == 32767


def test_percentile_nearest_rank():
    values = [float(v) for v in range(1, 101)]
    assert percentile(values, 50) == 50
    assert percentile(values, 95) == 95
    assert percentile([7.0], 95) == 7
    assert percentile([], 95) is None
    assert p50_p95([]) == {"p50_ms": None, "p95_ms": None}


def test_registry_bounds_keys():
    registry = Registry(capacity=2)
    for i in range(KEY_LIMIT + 30):
        registry.route(f"/x/{i}", 200, 1)
        registry.upstream(f"u{i}", 200, 1)
    routes = registry.route_samples(0)
    assert len(routes) == KEY_LIMIT + 1 and OTHER in routes
    exported = registry.export()
    assert len(exported["upstreams"]) == KEY_LIMIT + 1
    assert all(len(v) <= 2 for v in exported["upstreams"].values())
    assert all(len(day) <= KEY_LIMIT + 1 for day in exported["daily"].values())


def test_daily_counts_roll_over_at_korean_midnight_and_keep_two_days():
    now = [datetime(2026, 11, 29, 23, 59, tzinfo=KST).timestamp()]
    registry = Registry(clock=lambda: now[0])
    registry.upstream("kakao_walk", 200, 10)
    registry.upstream("kakao_walk", 429, 10)
    registry.upstream("kakao_walk", -1, 10)
    first = kst_date(now[0])
    assert registry.export()["daily"][first]["kakao_walk"] == {"calls": 3, "fail": 2, "limited": 1}
    for day in (30, 31):  # 11/30, 12/1
        now[0] = datetime(2026, 11, 30, 0, 1, tzinfo=KST).timestamp() + (day - 30) * 86400
        registry.upstream("kakao_walk", 200, 10)
    assert sorted(registry.export()["daily"]) == ["2026-11-30", "2026-12-01"]


def test_predict_fallback_is_counted():
    registry = Registry()
    registry.predict("c1w4", True, 12.0)
    registry.predict("c1w4", False, 1500.0)
    exported = registry.export()
    assert [(ms, code) for _, ms, code in exported["predict"]["c1w4"]] == [(12.0, 1), (1500.0, 0)]
    assert next(iter(exported["daily"].values()))["predict:c1w4"]["fail"] == 1


def test_container_memory_cgroup_v2_subtracts_inactive_file(tmp_path):
    (tmp_path / "memory.current").write_text("1000\n")
    (tmp_path / "memory.max").write_text("5000\n")
    (tmp_path / "memory.stat").write_text("anon 100\ninactive_file 300\n")
    (tmp_path / "memory.events").write_text("oom 0\noom_kill 2\n")
    assert capacity.container_memory(tmp_path) == {"used_bytes": 700, "limit_bytes": 5000, "oom_kills": 2}
    (tmp_path / "memory.max").write_text("max\n")
    assert capacity.container_memory(tmp_path)["limit_bytes"] is None


def test_container_memory_unreadable_is_none(tmp_path):
    assert capacity.container_memory(tmp_path / "none") is None


def test_host_memory_reads_swap(tmp_path):
    path = tmp_path / "meminfo"
    path.write_text("MemTotal: 2000 kB\nMemAvailable: 500 kB\nSwapTotal: 100 kB\nSwapFree: 40 kB\n")
    assert capacity.host_memory(path) == {
        "total_bytes": 2000 * 1024,
        "available_bytes": 500 * 1024,
        "swap_total_bytes": 100 * 1024,
        "swap_used_bytes": 60 * 1024,
    }
    assert capacity.host_memory(tmp_path / "none") is None
