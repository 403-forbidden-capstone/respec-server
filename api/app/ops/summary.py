"""/ops/summary 본문 만들기 — api가 직접 잰 값 + scheduler · 호스트 타이머가 마지막으로 보낸 값

담는 것은 합계 숫자와 이름(주소 · 작업 · 컨테이너 · 지점 · 모델)뿐. 보낸 쪽 본문은 아는 칸만 옮겨 담음.
"""

import time
from datetime import UTC, datetime
from typing import Any

from .registry import OTHER, PREDICT_USED, Registry, is_failure, kst_date
from .rings import p50_p95

WINDOWS = (("m5", 300), ("h1", 3600))
STALE_SECONDS = 180  # 1분마다 오는 보고가 이만큼 없으면 끊긴 것으로 봄
SCHEMA = 1

# 카카오 일간 무료 쿼터 (developers.kakao.com 쿼터 문서, 2026-11-29 확인). Edge 함수도 같은 키를 쓰므로 여기 수는 서버를 거친 몫만
DAILY_LIMITS = {
    "kakao_search": 100_000,
    "kakao_address": 100_000,
    "kakao_transit": 1_000,
    "kakao_walk": 1_000,
    "kakao_car": 10_000,
}
ALWAYS_UPSTREAMS = (*DAILY_LIMITS, "push_send", "push_receipts", "predict", "supabase")
PREDICT_KINDS = ("c1w4", "pure_prep_v2")
APP_ROUTE_PREFIXES = ("/fn/", "/me")  # "서버 응답 시간" 합계에 넣는 주소 (상태 확인 주소는 뺌)


class ReportStore:
    """출처(scheduler · host)별 마지막 보고 하나"""

    def __init__(self) -> None:
        self._latest: dict[str, tuple[dict[str, Any], float]] = {}

    def put(self, source: str, report: dict[str, Any], at: float) -> None:
        self._latest[source] = (report, at)

    def get(self, source: str) -> tuple[dict[str, Any], float] | tuple[None, None]:
        return self._latest.get(source, (None, None))


def _iso(at: float | None) -> str | None:
    if at is None:
        return None
    try:
        return datetime.fromtimestamp(float(at), UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _age(now: float, at: Any) -> int | None:
    if isinstance(at, str):
        try:
            at = datetime.fromisoformat(at.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    if not isinstance(at, int | float):
        return None
    return max(0, round(now - at))


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _pick(row: Any, keys: tuple[str, ...]) -> dict[str, Any] | None:
    return {k: row.get(k) for k in keys} if isinstance(row, dict) else None


def _samples(raw: Any) -> list[tuple[float, float, int]]:
    out = []
    for row in _list(raw):
        try:
            out.append((float(row[0]), float(row[1]), int(row[2])))
        except (TypeError, ValueError, IndexError, KeyError):
            continue
    return out


def _route_window(samples: list[tuple[float, float, int]]) -> dict[str, Any]:
    return {
        "count": len(samples),
        **p50_p95(ms for _, ms, _ in samples),
        "c4xx": sum(1 for *_, code in samples if 400 <= code < 500),
        "c5xx": sum(1 for *_, code in samples if code >= 500),
    }


def _upstream_window(samples: list[tuple[float, float, int]]) -> dict[str, Any]:
    return {
        "count": len(samples),
        **p50_p95(ms for _, ms, _ in samples),
        "fail": sum(1 for *_, code in samples if is_failure(code)),
        "timeout": sum(1 for *_, code in samples if code == -1),
        "limited": sum(1 for *_, code in samples if code == 429),
    }


def _since(samples: list, from_at: float) -> list:
    return [s for s in samples if s[0] >= from_at]


def _capped(series: list, limit: int, from_at: float) -> bool:
    """표본이 상한까지 찼고 가장 오래된 것도 창 안 → 창의 실제 수는 더 많음 (화면은 수 뒤에 +)"""
    return limit > 0 and len(series) >= limit and series[0][0] >= from_at


def _routes(now: float, registry: Registry) -> tuple[list[dict], dict]:
    by_path = registry.route_samples(now - 3600)
    app_paths = [p for p in by_path if p.startswith(APP_ROUTE_PREFIXES)]

    def window(paths: list[str], seconds: int) -> dict[str, Any]:
        from_at = now - seconds
        return {
            **_route_window([x for p in paths for x in _since(by_path[p], from_at)]),
            "capped": any(_capped(by_path[p], registry.capacity, from_at) for p in paths),
        }

    rows = [
        {"path": path, **{w: window([path], s) for w, s in WINDOWS}}
        for path in sorted(by_path, key=lambda p: (p == OTHER, p))
    ]
    return rows, {w: window(app_paths, s) for w, s in WINDOWS}


def _upstreams(now: float, exports: list[dict]) -> list[dict]:
    today = kst_date(now)
    names = list(ALWAYS_UPSTREAMS)
    for export in exports:
        names += [n for n in _dict(export.get("upstreams")) if n not in names]
    rows = []
    for name in names:
        series = [(_samples(_dict(e.get("upstreams")).get(name)), e.get("limit")) for e in exports]
        samples = [s for rows_, _ in series for s in rows_]
        counts = {"calls": 0, "fail": 0, "limited": 0}
        for export in exports:
            day = _dict(_dict(_dict(export.get("daily")).get(today)).get(name))
            for key in counts:
                counts[key] += int(day.get(key) or 0)
        rows.append(
            {
                "name": name,
                "today": counts,
                "daily_limit": DAILY_LIMITS.get(name),
                **{
                    w: {
                        **_upstream_window(_since(samples, now - s)),
                        "capped": any(
                            isinstance(limit, int) and _capped(rows_, limit, now - s)
                            for rows_, limit in series
                        ),
                    }
                    for w, s in WINDOWS
                },
            }
        )
    return rows


def _predict(now: float, exports: list[dict]) -> list[dict]:
    today = kst_date(now)
    rows = []
    for kind in PREDICT_KINDS:
        recent = _since([s for e in exports for s in _samples(_dict(e.get("predict")).get(kind))], now - 3600)
        attempts = fallback = 0
        for export in exports:
            day = _dict(_dict(_dict(export.get("daily")).get(today)).get(f"predict:{kind}"))
            attempts += int(day.get("calls") or 0)
            fallback += int(day.get("fail") or 0)
        fell = sum(1 for *_, code in recent if code != PREDICT_USED)
        rows.append(
            {
                "kind": kind,
                "h1": {
                    "attempts": len(recent),
                    "fallback": fell,
                    "fallback_rate": round(fell / len(recent), 4) if recent else None,
                    # 알람 계산이 예측을 기다린 시간 (성공 · 대체 모두) — "예측이 죽어도 얼마나 늦어지나"
                    **p50_p95(ms for _, ms, _ in recent),
                },
                "today": {
                    "attempts": attempts,
                    "fallback": fallback,
                    "fallback_rate": round(fallback / attempts, 4) if attempts else None,
                },
            }
        )
    return rows


def _probe(now: float, raw: Any) -> dict | None:
    row = _pick(raw, ("ok", "status", "error", "ms", "version", "at"))
    if row is None:
        return None
    at = row.pop("at")
    return {**row, "at": _iso(at), "age_s": _age(now, at)}


def _jobs(now: float, db: dict) -> tuple[list[dict], list[dict]]:
    switches = [r for r in (_pick(x, ("kind", "name", "mode")) for x in _list(db.get("routes"))) if r]
    modes = {s["name"]: s["mode"] for s in switches if s["kind"] == "job"}
    jobs = []
    for row in _list(db.get("heartbeat")):
        if not isinstance(row, dict):
            continue
        name = row.get("job_name")
        jobs.append(
            {
                "name": name,
                "mode": modes.get(name),
                "alive_age_s": _age(now, row.get("alive_at")),
                "success_age_s": _age(now, row.get("last_success_at")),
            }
        )
    return sorted(jobs, key=lambda j: str(j["name"])), switches


def _containers(own: dict, sched: dict, host: dict) -> list[dict]:
    """호스트 타이머가 살아 있으면 그 값(재시작 수 · 상태까지), 없으면 api · scheduler가 스스로 읽은 값"""
    found: dict[str, dict] = {}
    for name, capacity in (("api", own), ("scheduler", _dict(sched.get("capacity")))):
        if memory := _pick(capacity.get("container"), ("used_bytes", "limit_bytes", "oom_kills")):
            found[name] = {"name": name, "source": "self", **memory}
    for row in _list(host.get("containers")):
        picked = _pick(
            row, ("name", "used_bytes", "limit_bytes", "state", "health", "restarts", "oom_killed")
        )
        if picked and picked["name"]:
            before = found.get(picked["name"], {})
            known = {k: v for k, v in picked.items() if v is not None}
            merged = {**before, **known, "source": "host"}
            if merged.get("state") not in (None, "running"):
                merged["used_bytes"] = None  # 멈춘 컨테이너의 옛 값을 지금 값처럼 보이지 않게
            found[picked["name"]] = merged
    order = ("api", "scheduler", "prepare-ml")
    return sorted(
        found.values(), key=lambda c: (order.index(c["name"]) if c["name"] in order else 9, c["name"])
    )


SAFETY_ROWS = {
    "breakers": ("name", "state", "calls", "fail", "opened", "rejected"),
    "limits": ("name", "limit", "queue", "active", "waiting", "peak", "rejected"),
}
SAFETY_COUNTS = ("retries", "fallbacks", "budget_exceeded")


def _safety(raw: Any) -> dict | None:
    """안전장치 상태(core/safety/registry.py) — 아는 칸만, 합계 숫자와 호출 이름뿐"""
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {
        key: [r for r in (_pick(x, fields) for x in _list(raw.get(key))) if r]
        for key, fields in SAFETY_ROWS.items()
    }
    for key in SAFETY_COUNTS:
        out[key] = {str(name)[:40]: n for name, n in _dict(raw.get(key)).items() if isinstance(n, int)}
    return out


def _llm_gateway(raw: Any) -> dict | None:
    row = _pick(raw, ("configured", "primary", "fallback"))
    if row is None:
        return None
    budget_keys = (
        "day",
        "cap_usd",
        "spent_usd",
        "reserved_usd",
        "includes_db",
        "user_daily_calls",
        "users",
        "blocked_cost",
        "blocked_user",
    )
    return {
        **row,
        "budget": _pick(_dict(raw).get("budget"), budget_keys),
        "prompts": _prompts(_dict(raw).get("prompts")),
    }


def _prompts(raw: Any) -> dict | None:
    """프롬프트 판 — 지점마다 지금 판과 바뀐 기록 (이름 · 커밋 · 지문 · 오류 코드만, 글은 없음)"""
    if not isinstance(raw, dict):
        return None
    points = _dict(raw.get("points"))
    history = raw.get("history") if isinstance(raw.get("history"), list) else []
    return {
        "table_error": raw.get("table_error"),
        "points": {
            point: _pick(row, ("name", "source", "commit", "sha256", "error"))
            for point, row in points.items()
        },
        "history": [
            {
                k: v
                for k, v in _dict(entry).items()
                if k in ("at", "point", "from", "to", "source", "commit", "error")
            }
            for entry in history
        ],
    }


def build_summary(
    *,
    version: str,
    registry: Registry,
    reports: ReportStore,
    own_capacity: dict,
    own_safety: dict | None = None,
    user_limit: dict | None = None,
    llm_gateway: dict | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    now = time.time() if now is None else now
    sched, sched_at = reports.get("scheduler")
    host, host_at = reports.get("host")
    sched = sched or {}
    host_fresh = host_at is not None and now - host_at <= STALE_SECONDS
    sched_fresh = sched_at is not None and now - sched_at <= STALE_SECONDS
    fresh_host = (host or {}) if host_fresh else {}

    exports = [registry.export(limit=None), _dict(sched.get("metrics"))]
    routes, routes_total = _routes(now, registry)
    db = _dict(sched.get("db"))
    jobs, switches = _jobs(now, db)
    probes = _dict(sched.get("probes"))

    return {
        "schema": SCHEMA,
        "generated_at": _iso(now),
        "server": {
            "version": version,
            "started_at": _iso(registry.started_at),
            "uptime_s": _age(now, registry.started_at),
        },
        "alive": {
            "scheduler": None
            if sched_at is None
            else {
                "reported_at": _iso(sched_at),
                "age_s": _age(now, sched_at),
                "ok": now - sched_at <= STALE_SECONDS,
                "version": sched.get("version"),
                "started_at": _iso(_dict(sched.get("metrics")).get("started_at")),
            },
            "probe_api": _probe(now, probes.get("api")),
            "probe_ml": _probe(now, probes.get("ml")),
            "db": None
            if not db
            else {"ok": db.get("ok"), "error": db.get("error"), "age_s": _age(now, db.get("at"))},
            "host_timer": None
            if host_at is None
            else {"reported_at": _iso(host_at), "age_s": _age(now, host_at), "ok": host_fresh},
        },
        "jobs": jobs,
        "switches": switches,
        "routes_total": routes_total,
        "routes": routes,
        "upstreams": _upstreams(now, exports),
        "predict": _predict(now, exports),
        "llm": sched.get("llm") if isinstance(sched.get("llm"), dict) else None,
        # 서버 LLM 관문 — 설정 여부 · 모델 · 오늘 비용(상한 · 쓴 돈 · 막은 수). api 프로세스 것
        "llm_gateway": _llm_gateway(llm_gateway),
        # 차단기 · 동시 수 · 다시 보낸 수 · 대체한 수 (프로세스가 시작한 뒤). scheduler 값은 보고가 끊기면 None
        "safety": {
            "api": _safety(own_safety),
            "scheduler": _safety(sched.get("safety")) if sched_fresh else None,
            # 사용자당 분당 한도 — 한도 · 기억 중인 사용자 수 · 막은 요청 수 (사용자 id 없음)
            "user_limit": _pick(user_limit, ("per_minute", "tracked", "limited")),
        },
        "capacity": {
            "containers": _containers(own_capacity, sched if sched_fresh else {}, fresh_host),
            "disk": fresh_host.get("disk") or own_capacity.get("disk"),
            "memory": fresh_host.get("memory") or own_capacity.get("memory"),
            "load": fresh_host.get("load") or own_capacity.get("load"),
        },
    }
