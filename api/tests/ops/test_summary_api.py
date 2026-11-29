"""/ops/summary 접근 · /ops/ingest · 한 바퀴(scheduler 운영 스레드 → api → summary)"""

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.ops.agent import OpsAgent
from app.ops.registry import Registry
from app.ops.settings import OpsSettings, internal_token
from tests.conftest import SUPABASE_URL, USER_ID, bearer, make_settings

KEY = "k" * 40
SECRET = "sb_secret_test_value"
INTERNAL = {"X-Ops-Internal": internal_token(SECRET)}
OTHER_USER = "99999999-2222-3333-4444-555555555555"


@pytest.fixture
def ops_env(monkeypatch):
    monkeypatch.setenv("OPS_KEY", KEY)
    monkeypatch.setenv("OPS_ALLOWED_USER_IDS", f" {USER_ID.upper()} , not-a-uuid")


def test_closed_by_default(client, signer):
    assert client.get("/ops/summary").status_code == 401
    assert client.get("/ops/summary", headers={"X-Ops-Key": ""}).status_code == 401
    assert client.get("/ops/summary", headers=bearer(signer.token())).status_code == 403


def test_key_and_allowed_login(ops_env, client, signer):
    assert client.get("/ops/summary", headers={"X-Ops-Key": KEY}).status_code == 200
    assert client.get("/ops/summary", headers={"X-Ops-Key": KEY + "x"}).status_code == 401
    ok = client.get("/ops/summary", headers=bearer(signer.token()))
    assert ok.status_code == 200 and ok.headers["cache-control"] == "no-store"
    denied = client.get("/ops/summary", headers=bearer(signer.token(sub=OTHER_USER)))
    assert denied.status_code == 403
    assert denied.json()["error"]["details"] == {"user_id": OTHER_USER}
    assert client.get("/ops/summary", headers=bearer(signer.token(exp_in=-100))).status_code == 401
    assert client.get("/ops/summary", headers=bearer(signer.token(role="anon"))).status_code == 401


def test_wrong_key_does_not_fall_back_to_token(ops_env, client, signer):
    headers = {**bearer(signer.token()), "X-Ops-Key": "wrong"}
    assert client.get("/ops/summary", headers=headers).status_code == 401


def test_short_key_is_ignored(monkeypatch, make_client):
    monkeypatch.setenv("OPS_KEY", "short")
    assert make_client().get("/ops/summary", headers={"X-Ops-Key": "short"}).status_code == 401


def test_preflight_allows_authorization(client):
    res = client.options("/ops/summary", headers={"Origin": "https://respecalarm.com"})
    assert res.status_code == 204
    assert "authorization" in res.headers["access-control-allow-headers"]


def test_routes_are_measured_but_ops_and_unknown_paths_are_not_separate_keys(ops_env, client):
    client.get("/me")
    client.get("/health")
    client.get("/nope/12345")
    client.get("/ops/summary", headers={"X-Ops-Key": KEY})
    body = client.get("/ops/summary", headers={"X-Ops-Key": KEY}).json()
    rows = {r["path"]: r for r in body["routes"]}
    assert rows["/me"]["m5"] == {**rows["/me"]["m5"], "count": 1, "c4xx": 1, "c5xx": 0}
    assert rows["/health"]["h1"]["count"] == 1
    assert rows["(기타)"]["h1"]["count"] == 1
    assert not any(path.startswith("/ops") or "12345" in path for path in rows)
    assert body["routes_total"]["h1"]["count"] == 1  # 상태 확인 · 없는 주소는 합계에서 뺌


def test_unhandled_error_is_counted_as_500(ops_env, make_client):
    client = make_client()

    @client.app.get("/fn/boom-for-test")
    async def boom():
        raise RuntimeError("x")

    assert client.get("/fn/boom-for-test").status_code == 500
    body = client.get("/ops/summary", headers={"X-Ops-Key": KEY}).json()
    row = next(r for r in body["routes"] if r["path"] == "/fn/boom-for-test")
    assert row["h1"]["c5xx"] == 1


def test_ingest_needs_internal_token(client):
    assert client.post("/ops/ingest", json={"source": "host"}).status_code == 401
    wrong = {"X-Ops-Internal": internal_token("sb_secret_other")}
    assert client.post("/ops/ingest", json={"source": "host"}, headers=wrong).status_code == 401
    assert client.post("/ops/ingest", json={"source": "x"}, headers=INTERNAL).status_code == 400
    assert client.post("/ops/ingest", content=b"{", headers=INTERNAL).status_code == 400
    assert client.post("/ops/ingest", content=b" " * 2_000_001, headers=INTERNAL).status_code == 400
    assert client.post("/ops/ingest", json={"source": "host"}, headers=INTERNAL).status_code == 204


def test_host_report_overrides_container_values(ops_env, client):
    report = {
        "source": "host",
        "containers": [
            {
                "name": "prepare-ml",
                "used_bytes": 100,
                "limit_bytes": 500,
                "restarts": 3,
                "oom_killed": False,
                "state": "running",
                "health": "healthy",
                "secret": "x",
            },
        ],
        "disk": {"total_bytes": 10, "used_bytes": 5, "free_bytes": 5},
    }
    client.post("/ops/ingest", json=report, headers=INTERNAL)
    body = client.get("/ops/summary", headers={"X-Ops-Key": KEY}).json()
    ml = next(c for c in body["capacity"]["containers"] if c["name"] == "prepare-ml")
    assert ml["restarts"] == 3 and ml["source"] == "host" and "secret" not in ml
    assert body["capacity"]["disk"]["used_bytes"] == 5
    assert body["alive"]["host_timer"]["ok"] is True


def test_broken_reports_do_not_break_summary(ops_env, client):
    junk = {
        "source": "scheduler",
        "metrics": {"upstreams": {"kakao_walk": [[1], "x", None]}, "daily": []},
        "db": {"heartbeat": ["x"], "routes": 3},
        "capacity": 5,
        "probes": "no",
        "llm": "no",
    }
    assert client.post("/ops/ingest", json=junk, headers=INTERNAL).status_code == 204
    assert client.get("/ops/summary", headers={"X-Ops-Key": KEY}).status_code == 200


def test_full_loop_from_scheduler_agent(ops_env, make_client, signer):
    client = make_client()
    now = datetime.now(UTC)
    seen: list[httpx.Request] = []

    def network(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        host, path = request.url.host, request.url.path
        if host == "api" and path == "/health":
            return httpx.Response(200, json={"status": "ok", "version": "sha-abc1234"})
        if host == "api" and path == "/ops/ingest":
            res = client.post("/ops/ingest", content=request.content, headers=dict(request.headers))
            return httpx.Response(res.status_code)
        if host == "prepare-ml":
            raise httpx.ConnectError("down")
        if path.endswith("/server_heartbeat"):
            at = (now - timedelta(seconds=30)).isoformat()
            return httpx.Response(
                200, json=[{"job_name": "wake-check", "alive_at": at, "last_success_at": None}]
            )
        if path.endswith("/server_routes"):
            return httpx.Response(200, json=[{"kind": "job", "name": "wake-check", "mode": "shadow"}])
        if path.endswith("/ai_calls"):
            return httpx.Response(
                200,
                json=[
                    {
                        "call_id": "c1",
                        "point": "T1",
                        "model": "m",
                        "ok": True,
                        "error_code": None,
                        "latency_ms": 900,
                        "attempts": 1,
                        "created_at": (now - timedelta(minutes=5)).isoformat(),
                    }
                ],
            )
        return httpx.Response(404)

    settings = make_settings(prepare_ml_url="http://prepare-ml:8091", prepare_ml_api_token="ml-token")
    registry = Registry()
    registry.upstream("kakao_walk", 200, 120)
    agent = OpsAgent(settings, OpsSettings(), registry, transport=httpx.MockTransport(network))
    assert agent.run_once() is True

    ai = next(r for r in seen if r.url.path.endswith("/ai_calls"))
    assert ai.url.params["select"] == "call_id,point,model,ok,error_code,latency_ms,attempts,created_at"
    assert str(ai.url).startswith(SUPABASE_URL)
    assert ai.url.params["order"] == "created_at.desc,call_id.desc"  # 새 것부터
    assert all(r.extensions.get("respec_ops_skip") for r in seen)
    assert not any(r.url.path.endswith("server_route_users") for r in seen)

    text = client.get("/ops/summary", headers={"X-Ops-Key": KEY}).text
    body = json.loads(text)
    alive = body["alive"]
    assert alive["scheduler"]["ok"] is True
    assert alive["probe_api"]["ok"] is True and alive["probe_api"]["version"] == "sha-abc1234"
    assert alive["probe_ml"] == {**alive["probe_ml"], "ok": False, "error": "ConnectError"}
    assert alive["db"]["ok"] is True
    assert body["jobs"] == [
        {
            "name": "wake-check",
            "mode": "shadow",
            "alive_age_s": body["jobs"][0]["alive_age_s"],
            "success_age_s": None,
        }
    ]
    walk = next(u for u in body["upstreams"] if u["name"] == "kakao_walk")
    assert walk["today"]["calls"] == 1 and walk["daily_limit"] == 1000 and walk["h1"]["p50_ms"] == 120
    assert body["llm"]["total"]["d14"]["calls"] == 1
    # 합계만 — 계정 id · 토큰 · 키 · 비밀값이 본문에 없음
    for secret in (USER_ID, SECRET, "ml-token", KEY, internal_token(SECRET)):
        assert secret not in text


def test_agent_survives_dead_everything():
    def dead(_):
        raise httpx.ConnectError("x")

    agent = OpsAgent(make_settings(), OpsSettings(), Registry(), transport=httpx.MockTransport(dead))
    assert agent.run_once() is False
    report = agent.collect()
    assert report["db"]["ok"] is False and report["probes"]["api"]["ok"] is False
    assert report["llm"]["error"]
