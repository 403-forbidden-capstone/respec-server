"""POST /fn/timetable-extract 동시 처리 상한 — 본문을 읽기 전에 자르고, 어떻게 끝나든 자리를 돌려놓음

앱을 같은 이벤트 루프에서 바로 부름(httpx ASGITransport). Claude는 풀어 줄 때까지 답을 미루는 가짜 · DB는 FakeDb. 바깥 호출 0.
"""

import asyncio
import base64
import json
from collections.abc import AsyncIterator

import httpx
import pytest

import app.routers.timetable_extract as timetable_router
from app.core.safety import config as safety_config
from app.core.safety.inflight import InFlightCap
from app.main import create_app
from tests.conftest import bearer, make_settings
from tests.fake_db import FakeDb

URL = "/fn/timetable-extract"
USERS = [f"{n}{n}{n}{n}{n}{n}{n}{n}-2222-3333-4444-555555555555" for n in range(1, 8)]
IMAGE = base64.b64encode(b"\xff\xd8\xff\xe0" + b"\x07" * 296).decode()
PAYLOAD = json.dumps({"media_type": "image/jpeg", "image_base64": IMAGE}).encode()
USER_BUSY = "앞서 보낸 사진을 아직 읽고 있어요. 끝난 뒤에 다시 해 주세요"
TOTAL_BUSY = "지금 사진을 읽는 요청이 몰려 있어요. 잠시 후 다시 시도해 주세요"


class World:
    def __init__(self, fake, signer, monkeypatch) -> None:
        self.signer = signer
        self.db = FakeDb()
        self.claude = 0  # Claude에 도착한 요청 수
        self.claude_status = 200
        self.release = asyncio.Event()  # 켜지 않으면 Claude가 답을 안 줌
        db = self.db
        monkeypatch.setattr("app.shared.auth.create_user_client", lambda _authorization: db)
        monkeypatch.setattr(timetable_router, "create_service_client", lambda: db)

        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host != "api.anthropic.com":
                return fake.handler(request)
            self.claude += 1
            await self.release.wait()
            if self.claude_status != 200:
                return httpx.Response(self.claude_status, json={"type": "error", "error": {"message": "x"}})
            return httpx.Response(
                200,
                json={
                    "model": "claude-haiku-5-5",
                    "content": [{"type": "text", "text": json.dumps({"rows": [], "confidence": "LOW"})}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 1500, "output_tokens": 60},
                },
            )

        self.app = create_app(
            make_settings(anthropic_api_key="a-key"), transport=httpx.MockTransport(handler)
        )

    @property
    def cap(self) -> InFlightCap:
        return self.app.state.timetable_cap

    def post(self, user: str, content=PAYLOAD):
        headers = bearer(self.signer.token(sub=user))
        return self.client.post(URL, content=content, headers=headers)

    async def until_claude(self, count: int) -> None:
        async with asyncio.timeout(5):
            while self.claude < count:
                await asyncio.sleep(0.001)


@pytest.fixture
def run(fake, signer, monkeypatch):
    """run(시험 함수) — 시험 함수는 열린 World를 받음"""

    def _run(scenario) -> None:
        async def go() -> None:
            world = World(fake, signer, monkeypatch)
            async with world.app.router.lifespan_context(world.app):
                transport = httpx.ASGITransport(app=world.app)
                async with httpx.AsyncClient(transport=transport, base_url="http://api.test") as client:
                    world.client = client
                    async with asyncio.timeout(20):
                        await scenario(world)

        asyncio.run(go())

    return _run


class Body:
    """읽었는지 알 수 있는 본문"""

    def __init__(self) -> None:
        self.read = False

    async def chunks(self) -> AsyncIterator[bytes]:
        self.read = True
        yield PAYLOAD


def busy(response: httpx.Response, message: str) -> None:
    assert response.status_code == 502, response.text
    error = {"code": "LLM_UNAVAILABLE", "message": message, "details": {"code": "RATE_LIMITED"}}
    assert response.json() == {"error": error}
    assert response.headers["retry-after"] == str(safety_config.TIMETABLE_RETRY_AFTER_SECONDS)
    assert response.headers["access-control-allow-origin"] == "*"


def test_상한_값은_2에서_4_사이_사용자마다_1():
    assert 2 <= safety_config.TIMETABLE_MAX_IN_FLIGHT <= 4
    assert safety_config.TIMETABLE_MAX_IN_FLIGHT_PER_USER == 1


def test_전체_상한을_넘으면_본문을_안_읽고_바로_거절(run):
    async def scenario(world: World) -> None:
        limit = safety_config.TIMETABLE_MAX_IN_FLIGHT
        held = [asyncio.create_task(world.post(user)) for user in USERS[:limit]]
        await world.until_claude(limit)
        assert world.cap.active == limit

        bodies = [Body() for _ in USERS[limit:]]
        over = await asyncio.gather(
            *(world.post(user, body.chunks()) for user, body in zip(USERS[limit:], bodies, strict=True))
        )
        for response in over:
            busy(response, TOTAL_BUSY)
        assert not any(body.read for body in bodies)
        assert world.claude == limit and world.cap.active == limit

        world.release.set()
        assert [r.status_code for r in await asyncio.gather(*held)] == [200] * limit
        assert world.cap.active == 0
        assert (await world.post(USERS[limit])).status_code == 200  # 자리가 나면 받음

    run(scenario)


def test_한_꺼번에_몰려도_상한만큼만_처리(run):
    async def scenario(world: World) -> None:
        tasks = [asyncio.create_task(world.post(user)) for user in USERS for _ in range(2)]
        limit = safety_config.TIMETABLE_MAX_IN_FLIGHT
        await world.until_claude(limit)
        async with asyncio.timeout(5):
            while sum(t.done() for t in tasks) < len(tasks) - limit:
                await asyncio.sleep(0.001)
        assert world.claude == limit
        world.release.set()
        statuses = sorted(r.status_code for r in await asyncio.gather(*tasks))
        assert statuses == [200] * limit + [502] * (len(tasks) - limit)
        assert world.cap.active == 0

    run(scenario)


def test_사용자마다_한_건_다른_사용자는_받음(run):
    async def scenario(world: World) -> None:
        first = asyncio.create_task(world.post(USERS[0]))
        await world.until_claude(1)
        body = Body()
        busy(await world.post(USERS[0], body.chunks()), USER_BUSY)
        assert not body.read
        other = asyncio.create_task(world.post(USERS[1]))
        await world.until_claude(2)
        world.release.set()
        assert (await first).status_code == 200 and (await other).status_code == 200
        assert (await world.post(USERS[0])).status_code == 200

    run(scenario)


def test_토큰이_없으면_자리를_안_잡고_401(run):
    async def scenario(world: World) -> None:
        body = Body()
        response = await world.client.post(URL, content=body.chunks())
        assert response.status_code == 401
        assert not body.read and world.cap.active == 0

    run(scenario)


def test_오류로_끝나도_자리를_돌려놓음(run, monkeypatch):
    async def scenario(world: World) -> None:
        world.release.set()
        user = USERS[0]
        for content in (b"", b"{", b"[]", b'{"media_type": "image/jpeg"}'):
            assert (await world.post(user, content)).status_code == 400
            assert world.cap.active == 0
        world.claude_status = 400  # 모델 오류 → 502
        assert (await world.post(user)).status_code == 502
        assert world.cap.active == 0
        world.claude_status = 200

        async def boom(_deps, _raw):
            raise RuntimeError("예상 못 한 오류")

        with monkeypatch.context() as patched:
            patched.setattr(timetable_router, "handle_timetable_extract", boom)
            assert (await world.post(user)).status_code == 500
        assert world.cap.active == 0
        assert (await world.post(user)).status_code == 200

    run(scenario)


def test_모델을_기다리다_취소돼도_자리를_돌려놓음(run):
    async def scenario(world: World) -> None:
        task = asyncio.create_task(world.post(USERS[0]))
        await world.until_claude(1)
        assert world.cap.active == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert world.cap.active == 0
        world.release.set()
        assert (await world.post(USERS[0])).status_code == 200

    run(scenario)


def test_본문을_받다_취소돼도_자리를_돌려놓음(run):
    async def scenario(world: World) -> None:
        reading = asyncio.Event()

        async def stuck() -> AsyncIterator[bytes]:
            yield PAYLOAD[:10]
            reading.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(world.post(USERS[0], stuck()))
        await reading.wait()
        assert world.cap.active == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert world.cap.active == 0 and world.claude == 0

    run(scenario)


def test_본문을_받다_연결이_끊겨도_자리를_돌려놓음(run):
    async def scenario(world: World) -> None:
        messages = [{"type": "http.request", "body": PAYLOAD[:10], "more_body": True}]
        headers = bearer(world.signer.token(sub=USERS[0]))

        async def receive() -> dict:
            return messages.pop(0) if messages else {"type": "http.disconnect"}

        async def send(_message: dict) -> None:
            return None

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": URL,
            "raw_path": URL.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
            "client": ("127.0.0.1", 1),
            "server": ("127.0.0.1", 80),
        }
        await world.app(scope, receive, send)
        assert not messages and world.cap.active == 0 and world.claude == 0

    run(scenario)


def test_파싱한_뒤에는_원문을_요청에_안_남김(run, monkeypatch):
    seen = []
    original = timetable_router._read_once

    async def spy(request):
        seen.append(request)
        return await original(request)

    monkeypatch.setattr(timetable_router, "_read_once", spy)

    async def scenario(world: World) -> None:
        task = asyncio.create_task(world.post(USERS[0]))
        await world.until_claude(1)
        assert not hasattr(seen[0], "_body")  # Starlette가 request.body()의 원문을 두는 칸
        world.release.set()
        assert (await task).status_code == 200

    run(scenario)


def test_InFlightCap_셈():
    cap = InFlightCap(2, 1)
    assert cap.take("a") is None
    assert cap.take("a") == "user"
    assert cap.take("b") is None
    assert cap.take("c") == "total"
    cap.release("a")
    assert cap.take("c") is None
    cap.release("b")
    cap.release("c")
    assert cap.active == 0 and cap._users == {}
