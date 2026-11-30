"""장애 흉내 — 호출 종류마다(카카오 · DB · 예측 · 푸시) 느림 · 5xx · 계속 실패 · 몰림에서 제때 대체가 나가는지"""

import asyncio
import json
import time
from datetime import UTC, datetime

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core import safety
from app.core.safety.config import Policy
from app.db import Db as SchedulerDb
from app.db import DbError
from app.main import create_app
from app.shared import supabase as shared_supabase
from app.shared.prepare_ml import request_ml_prediction
from app.shared.push import SendOptions, send_expo_messages
from app.shared.route import TravelDeps, resolve_auto_travel
from app.shared.survey_pure_prep import request_v2
from tests.conftest import Signer, bearer, make_settings

POINT = {"lat": 37.5, "lng": 127.0}
TOKEN = "ExponentPushToken[aaaaaaaaaaaaaaaaaaaaaa]"


def run(coro):
    return asyncio.run(coro)


def tiny(monkeypatch, name: str, **changes) -> None:
    """시험에서 시간 제한을 짧게"""
    old = getattr(safety.config, name)
    monkeypatch.setattr(safety.config, name, Policy(**{**old.__dict__, **changes}))


class Upstream:
    """바깥 서버 흉내 — script의 다음 것을 돌려줌(마지막 것은 계속). 숫자=상태, "hang"=안 옴, 예외=연결 실패"""

    def __init__(self, signer: Signer, *script, body: dict | None = None) -> None:
        self.signer = signer
        self.script = list(script)
        self.body = body or {"documents": []}
        self.calls: list[httpx.Request] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/.well-known/jwks.json"):
            return httpx.Response(200, json={"keys": [self.signer.jwk]})
        self.calls.append(request)
        step = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if step == "hang":
            # 진짜 httpx처럼 그 요청의 받기 시간 제한에서 끊김
            await asyncio.sleep(request.extensions["timeout"]["read"])
            raise httpx.ReadTimeout("timed out", request=request)
        if isinstance(step, BaseException):
            raise step
        return httpx.Response(step, json=self.body)


def search(client: TestClient, signer: Signer, query: str = "카페"):
    return client.post("/fn/place-search", json={"query": query}, headers=bearer(signer.token()))


def place_app(upstream: Upstream) -> TestClient:
    settings = make_settings(kakao_rest_api_key="kakao-key")
    return TestClient(create_app(settings, transport=httpx.MockTransport(upstream)))


# ---- 카카오 -----------------------------------------------------------------


def test_카카오_503_한_번은_다시_해서_200():
    signer = Signer("k1")
    upstream = Upstream(signer, 503, 200)
    with place_app(upstream) as client:
        response = search(client, signer)
    assert response.status_code == 200 and response.json() == {"places": []}
    assert len(upstream.calls) == 2


def test_카카오가_계속_503이면_두_번_부르고_원래_오류():
    signer = Signer("k1")
    upstream = Upstream(signer, 503)
    with place_app(upstream) as client:
        response = search(client, signer)
    assert response.status_code == 502 and response.json()["error"]["code"] == "PLACE_UNAVAILABLE"
    assert len(upstream.calls) == 2


def test_카카오가_느리면_시간_제한에서_끊고_안_다시(monkeypatch):
    tiny(monkeypatch, "KAKAO", timeout=0.05)
    signer = Signer("k1")
    upstream = Upstream(signer, "hang")
    with place_app(upstream) as client:
        response = search(client, signer)
    assert response.status_code == 502 and len(upstream.calls) == 1


def test_카카오가_계속_실패하면_차단기가_열려_안_부르고_바로_답함():
    signer = Signer("k1")
    upstream = Upstream(signer, 500)
    with place_app(upstream) as client:
        for _ in range(5):
            search(client, signer)  # 5번 × 2회 = 10건 실패
        before = len(upstream.calls)
        response = search(client, signer)
    assert before == 10 and len(upstream.calls) == 10
    assert response.json()["error"]["code"] == "PLACE_UNAVAILABLE"
    state = {b["name"]: b for b in safety.registry().snapshot()["breakers"]}
    assert state["kakao_search"]["state"] == "open" and state["kakao_search"]["rejected"] >= 1


def test_카카오가_몰려_줄이_차면_바로_503_overloaded(monkeypatch):
    monkeypatch.setitem(safety.config.LIMITS, "kakao", 0)
    monkeypatch.setattr(safety.config, "QUEUE_SIZE", 0)
    safety.reset()
    signer = Signer("k1")
    upstream = Upstream(signer, 200)
    with place_app(upstream) as client:
        response = search(client, signer)
    assert response.status_code == 503 and response.json()["error"]["code"] == "OVERLOADED"
    assert upstream.calls == []


def test_길찾기가_막히면_근사값으로_대체하고_셈():
    async def blocked(_args):
        from app.kakao import KakaoError

        raise KakaoError("CIRCUIT_OPEN")

    auto = run(
        resolve_auto_travel(
            {"origin": POINT, "destination": {"lat": 37.6, "lng": 127.1}, "transport": "TRANSIT"},
            TravelDeps(kakao=blocked),
        )
    )
    assert auto.choice.source == "ESTIMATE" and auto.choice.needs_confirmation
    assert auto.warnings[0]["detail"] == "CIRCUIT_OPEN"
    assert safety.registry().snapshot()["fallbacks"] == {"route": 1}


# ---- DB (PostgREST) --------------------------------------------------------


def db_call(upstream: Upstream, build):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            shared_supabase.configure(make_settings(), client)
            try:
                return await build(shared_supabase.create_service_client())
            finally:
                shared_supabase.configure(None, None)

    return run(go())


def test_db_읽기는_502_연결_끊김에_한_번_더():
    for first in (502, httpx.RemoteProtocolError("closed")):
        upstream = Upstream(Signer("k1"), first, 200, body=[{"a": 1}])
        result = db_call(upstream, lambda db: db.from_("t").select("a"))
        assert result.error is None and result.data == [{"a": 1}]
        assert len(upstream.calls) == 2


@pytest.mark.parametrize(
    "write",
    [
        lambda db: db.from_("t").insert({"a": 1}),
        lambda db: db.from_("t").update({"a": 1}).eq("id", 1),
        lambda db: db.from_("t").delete().eq("id", 1),
        lambda db: db.rpc("f", {}),
    ],
)
def test_db_쓰기와_rpc는_다시_안_함(write):
    upstream = Upstream(Signer("k1"), 503, body={"message": "x", "code": "XX"})
    result = db_call(upstream, write)
    assert result.error and len(upstream.calls) == 1


def test_db_읽기가_느리면_시간_제한에서_끊고_error로(monkeypatch):
    tiny(monkeypatch, "DB_READ", timeout=0.05)
    upstream = Upstream(Signer("k1"), "hang")
    result = db_call(upstream, lambda db: db.from_("t").select("a"))
    assert result.error["message"].startswith("ReadTimeout") and result.error["code"] == ""
    assert len(upstream.calls) == 1


def test_db_요청_마감이_다하면_읽기는_안_보내지만_쓰기를_시작한_뒤에는_보냄():
    upstream = Upstream(Signer("k1"), 200, body=[])

    async def build(db):
        with safety.request_budget(0.0):
            first = await db.from_("t").select("a")
            await db.from_("t").insert({"a": 1})
            second = await db.from_("t").select("a")
        return first, second

    first, second = db_call(upstream, build)
    assert first.error["message"].startswith("BudgetExceeded")
    assert second.error is None
    assert [r.method for r in upstream.calls] == ["POST", "GET"]


def test_scheduler_db_읽기도_한_번_더_쓰기는_한_번(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _s: None)
    statuses = [503, 200]

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        if request.method == "GET":
            return httpx.Response(statuses.pop(0), json=[{"name": "wake-check", "mode": "server"}])
        return httpx.Response(503)

    calls: list[str] = []
    db = SchedulerDb(make_settings(), transport=httpx.MockTransport(handler))
    assert db.read_job_modes() == {"wake-check": "server"}
    with pytest.raises(DbError):
        db.record_success("wake-check", datetime.now(UTC))
    db.close()
    assert calls == ["GET", "GET", "POST"]


# ---- 예측 서버 --------------------------------------------------------------


def predict_c1(upstream) -> object:
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            return await request_ml_prediction(
                client,
                {"model": "c1_mae", "features": {}},
                {"enabled": True, "url": "http://prepare-ml:8091", "token": "t"},
            )

    return run(go())


def test_예측이_느리면_p80로_none_다시_안_함(monkeypatch):
    tiny(monkeypatch, "PREDICT", timeout=0.1)
    monkeypatch.setattr("app.shared.prepare_ml.ML_TIMEOUT_DEFAULT_MS", 100)
    upstream = Upstream(Signer("k1"), "hang")
    assert predict_c1(upstream) is None
    assert len(upstream.calls) == 1


def test_예측이_계속_실패하면_차단기가_열려_안_부름_두_모델이_같은_차단기():
    upstream = Upstream(Signer("k1"), 500)
    for _ in range(10):
        assert predict_c1(upstream) is None
    assert predict_c1(upstream) is None
    assert len(upstream.calls) == 10

    async def pilot():
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            return await request_v2(
                client, "http://prepare-ml:8091", "t", {"features": {"baseline_observed": 30}}
            )

    assert run(pilot()) is None
    assert len(upstream.calls) == 10


def test_예측_동시_2_줄_넘치면_none(monkeypatch):
    monkeypatch.setitem(safety.config.LIMITS, "predict", 0)
    monkeypatch.setattr(safety.config, "QUEUE_SIZE", 0)
    safety.reset()
    upstream = Upstream(Signer("k1"), 200)
    assert predict_c1(upstream) is None and upstream.calls == []


C1 = ({"model": "c1_mae", "features": {}}, {"enabled": True, "url": "http://prepare-ml:8091", "token": "t"})


def predict_budget(monkeypatch, seconds: float) -> None:
    tiny(monkeypatch, "PREDICT", timeout=seconds)
    monkeypatch.setattr("app.shared.prepare_ml.ML_TIMEOUT_DEFAULT_MS", int(seconds * 1000))


async def timed(coro) -> tuple[object, float]:
    started = time.monotonic()
    result = await coro
    return result, time.monotonic() - started


def test_예측은_줄_대기까지_합쳐_시간_제한_안(monkeypatch):
    predict_budget(monkeypatch, 0.5)
    upstream = Upstream(Signer("k1"), "hang")

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            pilot = {"features": {"baseline_observed": 30}}
            first = [asyncio.create_task(timed(request_ml_prediction(client, *C1))) for _ in range(2)]
            await asyncio.sleep(0.2)  # 자리 2개가 찬 뒤에 옴 — 앞 호출은 0.3초 뒤에 자리를 비움
            late = [timed(request_ml_prediction(client, *C1)) for _ in range(2)]
            late += [timed(request_v2(client, "http://prepare-ml:8091", "t", pilot)) for _ in range(2)]
            return await asyncio.gather(*first, *late)

    results = run(go())
    assert [value for value, _ in results] == [None] * 6
    assert max(took for _, took in results) < 0.65  # 줄 대기를 따로 세면 0.3 + 0.5 = 0.8초
    assert len(upstream.calls) == 2  # 늦게 온 네 건은 0.1초만 기다리고 보내지 않음


def test_예측_줄에서_기다린_호출은_남은_시간만_받음(monkeypatch):
    predict_budget(monkeypatch, 1.0)
    received: list[float] = []

    async def slow(request: httpx.Request) -> httpx.Response:
        received.append(request.extensions["timeout"]["read"])
        await asyncio.sleep(0.05)
        return httpx.Response(200, json={"model": "c1_mae", "minutes": 71, "prediction_type": "point"})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(slow)) as client:
            return await asyncio.gather(*(request_ml_prediction(client, *C1) for _ in range(3)))

    assert run(go()) == [{"model": "c1_mae", "minutes": 71}] * 3
    assert received[0] > 0.98 and received[1] > 0.98
    assert 0.75 < received[2] < 0.97  # 앞 두 건(0.05초)을 기다린 만큼 줄어듦


def test_예측_요청_마감이_더_짧으면_그_시간():
    upstream = Upstream(Signer("k1"), "hang")

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            with safety.request_budget(0.2):
                return await timed(request_ml_prediction(client, *C1))

    value, took = run(go())
    assert value is None and took < 0.6 and len(upstream.calls) == 1


def test_예측이_답_없으면_호출이_계속_몰려도_차단기가_열림(monkeypatch):
    """줄에서 오래 기다린 짧은 시도만 이어지면 시간 초과가 안 세어져 차단기가 안 열림 — 줄 대기 상한이 막음"""
    predict_budget(monkeypatch, 0.3)
    upstream = Upstream(Signer("k1"), "hang")

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            tasks = []
            for _ in range(60):  # 0.04초마다 한 건 — 자리 2개가 계속 차 있음
                tasks.append(asyncio.create_task(request_ml_prediction(client, *C1)))
                await asyncio.sleep(0.04)
            return await asyncio.gather(*tasks)

    assert run(go()) == [None] * 60
    state = {b["name"]: b for b in safety.registry().snapshot()["breakers"]}
    assert state["predict"]["state"] == "open" and state["predict"]["rejected"] >= 1
    assert len(upstream.calls) < 30


# ---- 푸시 -------------------------------------------------------------------


def push_once(handler_script: list, sleeps: list[int]):
    async def fetch_impl(url, *, method="POST", headers, body, timeout):
        sent.append(timeout)
        step = handler_script.pop(0) if len(handler_script) > 1 else handler_script[0]
        if step == "hang":
            await asyncio.sleep(30)
        if step == 200:
            n = len(json.loads(body))
            return httpx.Response(200, json={"data": [{"status": "ok", "id": "i"}] * n})
        return httpx.Response(step, json={})

    async def sleep(ms: int) -> None:
        sleeps.append(ms)

    sent: list[float] = []
    result = run(
        send_expo_messages(
            [{"to": TOKEN, "title": "t", "body": "b"}], SendOptions(fetch_impl=fetch_impl, sleep=sleep)
        )
    )
    return result, sent


def test_푸시_429는_0_5_1초_뒤_한_번_더_제한은_5초():
    sleeps: list[int] = []
    result, sent = push_once([429, 200], sleeps)
    assert result["sent"] == 1 and sent == [5.0, 5.0]
    assert len(sleeps) == 1 and 500 <= sleeps[0] <= 1000


def test_푸시_400은_다시_안_함():
    result, sent = push_once([400], [])
    assert result["reason"] == "PUSH_UNAVAILABLE" and len(sent) == 1


def test_푸시는_차단기_없이_늘_보냄():
    for _ in range(12):
        push_once([500], [])
    result, sent = push_once([200], [])
    assert result["sent"] == 1
    assert safety.registry().snapshot()["breakers"] == []


def test_설정_표_읽기_실패는_한_번_더_하고_직전_값(monkeypatch):
    """예측 켜기 조건 읽기도 DB 읽기라 한 번 더"""
    from app.shared.server_settings import SettingsCache, read_table

    upstream = Upstream(Signer("k1"), 503, body={"message": "x"})

    async def build(_db):
        return await SettingsCache(read_table).get()

    got = db_call(upstream, build)
    assert got.source == "unavailable" and len(upstream.calls) == 2
