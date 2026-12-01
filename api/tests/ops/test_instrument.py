"""바깥 호출 재기 — 이름 가르기, 실제 호출 함수(카카오 · 푸시)가 세지는지, 감시 호출은 빠지는지, 예측 대체 셈"""

import asyncio
import importlib

import httpx
import pytest

from app.kakao import reverse_address
from app.ops import instrument
from app.ops.registry import Registry
from app.shared import plan, survey_pure_prep
from app.shared.push import send_expo_messages

SUPABASE = "https://ref.supabase.co"
ML = "http://prepare-ml:8091"


@pytest.fixture
def registry():
    registry = Registry()
    instrument.install(registry, supabase_url=SUPABASE, ml_url=ML)
    yield registry
    instrument.uninstall()


def _codes(registry: Registry, name: str) -> list[int]:
    return [code for *_, code in registry.export()["upstreams"].get(name, [])]


@pytest.mark.parametrize(
    ("url", "name"),
    [
        ("https://dapi.kakao.com/v2/local/search/keyword.json?query=a", "kakao_search"),
        ("https://dapi.kakao.com/v2/local/geo/coord2address.json?x=1", "kakao_address"),
        ("https://dapi.kakao.com/v2/routing/publictraffic?a=1", "kakao_transit"),
        ("https://dapi.kakao.com/v2/routing/walk", "kakao_walk"),
        ("https://apis-navi.kakaomobility.com/v1/directions", "kakao_car"),
        ("https://dapi.kakao.com/v2/new", "kakao_other"),
        ("https://exp.host/--/api/v2/push/send", "push_send"),
        ("https://exp.host/--/api/v2/push/getReceipts", "push_receipts"),
        ("http://prepare-ml:8091/predict", "predict"),
        ("https://generativelanguage.googleapis.com/v1beta/models/x:generateContent", "llm_gemini"),
        ("https://api.anthropic.com/v1/messages", "llm_claude"),
        ("https://ref.supabase.co/rest/v1/alarms", "supabase"),
        ("https://example.com/", "other"),
    ],
)
def test_classify(url, name):
    got = instrument.classify(
        httpx.URL(url),
        supabase=instrument._origin_of(SUPABASE),
        ml=instrument._origin_of(ML),
    )
    assert got == name


def test_classify_predict_behind_https_prefix():
    ml = instrument._origin_of("https://api.respecalarm.com/ml")
    assert (
        instrument.classify(httpx.URL("https://api.respecalarm.com/ml/predict"), supabase=None, ml=ml)
        == "predict"
    )


def test_real_kakao_call_is_recorded_without_query(registry):
    async def go():
        transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"documents": []}))
        async with httpx.AsyncClient(transport=transport) as client:
            await reverse_address(client, "key", lat=37.5, lng=127.0)

    asyncio.run(go())
    assert _codes(registry, "kakao_address") == [200]
    assert "127" not in repr(registry.export()["upstreams"].keys())


def test_push_with_its_own_client_is_recorded(registry, monkeypatch):
    """push.py는 클라이언트를 직접 만듦 — send를 감싸므로 그래도 세짐"""
    original = httpx.AsyncClient.__init__

    def init(self, *args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(
            lambda _: httpx.Response(200, json={"data": [{"status": "ok", "id": "1"}]})
        )
        original(self, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", init)
    result = asyncio.run(send_expo_messages([{"to": "ExponentPushToken[abc]", "title": "t", "body": "b"}]))
    assert result["sent"] == 1
    assert _codes(registry, "push_send") == [200]


@pytest.mark.parametrize(
    ("error", "code"),
    [(httpx.ReadTimeout("x"), -1), (httpx.ConnectError("x"), -2), (ValueError("x"), 0)],
)
def test_errors_are_recorded_and_raised(registry, error, code):
    def handler(_):
        raise error

    with httpx.Client(transport=httpx.MockTransport(handler)) as client, pytest.raises(type(error)):
        client.get("https://dapi.kakao.com/v2/routing/walk")
    assert _codes(registry, "kakao_walk") == [code]


def test_wait_for_timeout_counts_as_timeout(registry):
    async def slow(_):
        await asyncio.sleep(1)
        return httpx.Response(200)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(slow)) as client:
            await asyncio.wait_for(client.post(f"{ML}/predict"), 0.01)

    with pytest.raises(TimeoutError):
        asyncio.run(go())
    assert _codes(registry, "predict") == [-1]


def test_skip_marker_is_not_recorded(registry):
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200))) as client:
        client.get(f"{SUPABASE}/rest/v1/x", extensions={instrument.SKIP: True})
    assert registry.export()["upstreams"] == {}


def test_prediction_functions_exist_and_fallback_is_counted(registry):
    """이름이 바뀌면(알람 계산 코드를 옮길 때) 예측 대체 비율이 조용히 비므로 여기서 실패해야 함"""
    for module_name, function, _ in instrument.PREDICT_FUNCTIONS:
        assert getattr(importlib.import_module(module_name), function).__wrapped__

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(500))) as client:
            a = await plan.request_ml_prediction(
                client,
                {"model": "c1_mae", "features": {}},
                {"enabled": True, "url": "http://127.0.0.1:8091", "token": "t"},
            )
            b = await survey_pure_prep.request_v2(client, ML, "t", {"features": {"baseline_observed": 30}})
            return a, b

    assert asyncio.run(go()) == (None, None)
    predict = registry.export()["predict"]
    assert [c for *_, c in predict["c1w4"]] == [0]
    assert [c for *_, c in predict["pure_prep_v2"]] == [0]


def test_prediction_wait_time_is_recorded(registry):
    """알람 계산이 예측을 기다린 시간이 /ops/summary의 predict 줄(p95)이 됨"""

    async def slow(_):
        await asyncio.sleep(0.05)
        return httpx.Response(500)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(slow)) as client:
            return await plan.request_ml_prediction(
                client,
                {"model": "c1_mae", "features": {}},
                {"enabled": True, "url": "http://127.0.0.1:8091", "token": "t"},
            )

    assert asyncio.run(go()) is None
    [(_, ms, code)] = registry.export()["predict"]["c1w4"]
    assert code == 0 and 40 <= ms < 1500


def test_uninstall_restores(registry):
    instrument.uninstall()
    assert not hasattr(httpx.AsyncClient.send, "__wrapped__")
    assert not hasattr(plan.request_ml_prediction, "__wrapped__")


def test_install_twice_wraps_once(registry):
    instrument.install(registry, supabase_url=SUPABASE, ml_url=ML)
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200))) as client:
        client.get("https://exp.host/--/api/v2/push/send")
    assert _codes(registry, "push_send") == [200]
