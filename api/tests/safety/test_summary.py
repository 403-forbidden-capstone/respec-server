"""/ops/summary의 safety — 차단기 · 동시 수 · 다시 보낸 수 · 대체한 수 (api 자기 것 + scheduler 보고), 합계만"""

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core import safety
from app.main import create_app
from app.ops.agent import OpsAgent
from app.ops.registry import Registry
from app.ops.settings import OpsSettings, internal_token
from tests.conftest import Signer, bearer, make_settings

KEY = "k" * 40
SECRET = "sb_secret_test_value"
INTERNAL = {"X-Ops-Internal": internal_token(SECRET)}


@pytest.fixture
def ops_env(monkeypatch):
    monkeypatch.setenv("OPS_KEY", KEY)


def upstream(signer: Signer):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/.well-known/jwks.json"):
            return httpx.Response(200, json={"keys": [signer.jwk]})
        return httpx.Response(500)

    return httpx.MockTransport(handler)


def test_summary에_api의_차단기_동시_수_재시도가_나오고_좌표_검색어는_없음(ops_env):
    signer = Signer("k1")
    with TestClient(create_app(make_settings(kakao_rest_api_key="kk"), transport=upstream(signer))) as client:
        client.post(
            "/fn/place-search",
            json={"query": "비밀검색어", "lat": 37.123456, "lng": 127.0},
            headers=bearer(signer.token()),
        )
        response = client.get("/ops/summary", headers={"X-Ops-Key": KEY})
    body = response.json()["safety"]
    assert body["scheduler"] is None
    (breaker,) = body["api"]["breakers"]
    assert breaker == {
        "name": "kakao_search",
        "state": "closed",
        "calls": 2,
        "fail": 2,
        "opened": 0,
        "rejected": 0,
    }
    (limit,) = body["api"]["limits"]
    assert limit["name"] == "kakao" and limit["limit"] == 4 and limit["queue"] == 20 and limit["active"] == 0
    # db 1 = 요약이 프롬프트 판 표를 읽다가 500을 한 번 더 해 본 것
    assert body["api"]["retries"] == {"kakao_search": 1, "db": 1}
    assert body["api"]["fallbacks"] == {} and body["api"]["budget_exceeded"] == {}
    assert "비밀검색어" not in response.text and "37.123456" not in response.text


def test_scheduler_보고의_safety는_아는_칸만(ops_env, client):
    report = {
        "source": "scheduler",
        "safety": {
            "breakers": [
                {
                    "name": "kakao_car",
                    "state": "open",
                    "calls": 0,
                    "fail": 0,
                    "opened": 1,
                    "rejected": 3,
                    "x": 1,
                }
            ],
            "limits": "이상한 값",
            "retries": {"db": 2, "bad": "글"},
            "secret": "싣지 않음",
        },
    }
    assert client.post("/ops/ingest", json=report, headers=INTERNAL).status_code == 204
    body = client.get("/ops/summary", headers={"X-Ops-Key": KEY}).json()["safety"]["scheduler"]
    assert body == {
        "breakers": [
            {"name": "kakao_car", "state": "open", "calls": 0, "fail": 0, "opened": 1, "rejected": 3}
        ],
        "limits": [],
        "retries": {"db": 2},
        "fallbacks": {},
        "budget_exceeded": {},
    }


def test_scheduler_운영_스레드가_자기_safety를_보냄():
    safety.note_fallback("route")
    agent = OpsAgent(
        make_settings(),
        OpsSettings(api_url="http://api.test"),
        Registry(),
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=[])),
    )
    report = agent.collect()
    assert report["safety"]["fallbacks"] == {"route": 1}
