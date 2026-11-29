"""시험 도구 — 실제 ES256 키쌍으로 토큰을 만들고, Supabase는 가짜 네트워크(MockTransport)로 흉내냄.

fake_supabase.jwks_down = True 로 공개 키 목록 요청을 실패시키고, .calls 로 요청 횟수를 셈.
"""

import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from jwt.algorithms import ECAlgorithm

from app.core import safety
from app.core.config import Settings
from app.core.safety import guard as safety_guard
from app.main import create_app
from app.shared import server_settings

SUPABASE_URL = "http://supabase.test"
ISSUER = f"{SUPABASE_URL}/auth/v1"
USER_ID = "11111111-2222-3333-4444-555555555555"


@dataclass
class Signer:
    kid: str
    private_key: ec.EllipticCurvePrivateKey = field(
        default_factory=lambda: ec.generate_private_key(ec.SECP256R1())
    )

    @property
    def jwk(self) -> dict:
        jwk = ECAlgorithm.to_jwk(self.private_key.public_key(), as_dict=True)
        return {**jwk, "kid": self.kid, "alg": "ES256", "use": "sig"}

    def token(
        self,
        *,
        sub: str = USER_ID,
        role: str = "authenticated",
        aud: str = "authenticated",
        iss: str = ISSUER,
        exp_in: int = 3600,
        kid: str | None = None,
        extra: dict | None = None,
    ) -> str:
        now = int(time.time())
        claims = {
            "sub": sub,
            "role": role,
            "aud": aud,
            "iss": iss,
            "iat": now,
            "exp": now + exp_in,
            **(extra or {}),
        }
        return jwt.encode(claims, self.private_key, algorithm="ES256", headers={"kid": kid or self.kid})


@dataclass
class FakeSupabase:
    """Supabase 흉내 — 공개 키 목록(JWKS)과 PostgREST(server_heartbeat)"""

    signer: Signer
    jwks_down: bool = False
    jwks_keys: list[dict] | None = None  # None이면 signer 하나
    jwks_body: object | None = None  # 값이 있으면 {"keys": ...} 대신 이 본문을 그대로 돌려줌 (깨진 응답 흉내)
    heartbeat: list[dict] = field(default_factory=lambda: [{"alive_at": None}])
    # 서버 설정 표(public.server_settings) 줄. None이면 표가 없는 것처럼 404(읽기 실패), settings_down이면 500
    settings_rows: list[dict] | None = None
    settings_body: object | None = None  # 값이 있으면 줄 목록 대신 이 본문을 그대로(깨진 응답 흉내)
    settings_down: bool = False
    settings_requests: list[httpx.Request] = field(default_factory=list)
    rest_down: bool = False
    jwks_calls: int = 0
    rest_requests: list[httpx.Request] = field(default_factory=list)
    # 카카오(dapi.kakao.com) 흉내 — 요청을 받아 응답을 돌려주는 함수. 없으면 카카오로 나가는 요청은 시험이 실패하게 404
    kakao: Callable[[httpx.Request], httpx.Response] | None = None
    kakao_requests: list[httpx.Request] = field(default_factory=list)

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "dapi.kakao.com":
            self.kakao_requests.append(request)
            return self.kakao(request) if self.kakao else httpx.Response(404)
        if request.url.path.endswith("/.well-known/jwks.json"):
            self.jwks_calls += 1
            if self.jwks_down:
                raise httpx.ConnectError("jwks down")
            if self.jwks_body is not None:
                return httpx.Response(200, json=self.jwks_body)
            return httpx.Response(
                200, json={"keys": self.jwks_keys if self.jwks_keys is not None else [self.signer.jwk]}
            )
        if request.url.path.endswith("/rest/v1/server_heartbeat"):
            self.rest_requests.append(request)
            if self.rest_down:
                return httpx.Response(500, json={"message": "boom"})
            return httpx.Response(200, json=self.heartbeat)
        if request.url.path.endswith("/rest/v1/server_settings"):
            self.settings_requests.append(request)
            if self.settings_down:
                return httpx.Response(500, json={"message": "boom", "code": "XX000"})
            if self.settings_body is not None:
                return httpx.Response(200, json=self.settings_body)
            if self.settings_rows is None:
                return httpx.Response(404, json={"message": "no table", "code": "PGRST205"})
            return httpx.Response(200, json=self.settings_rows)
        return httpx.Response(404)


def make_settings(**overrides) -> Settings:
    base = {
        "supabase_url": SUPABASE_URL,
        "supabase_secret_key": "sb_secret_test_value",
        "jwks_min_refetch_seconds": 30,
        "health_deep_cache_seconds": 0,  # 기존 시험은 매번 새로 확인. 캐시 시험은 test_deploy_contract.py
    }
    return Settings(**{**base, **overrides})


@pytest.fixture(autouse=True)
def _fresh_server_settings_cache() -> None:
    """서버 설정 표 캐시는 프로세스 전역이라 시험끼리 값이 새지 않게 매번 비움"""
    server_settings.reset_cache()


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """개발자 PC · CI에 설정 환경 변수가 있어도 시험이 흔들리지 않게 — Settings가 읽는 변수를 전부 비움"""
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)


@pytest.fixture
def signer() -> Signer:
    return Signer(kid=f"kid-{uuid.uuid4().hex[:8]}")


@pytest.fixture
def fake(signer: Signer) -> FakeSupabase:
    return FakeSupabase(signer=signer)


@pytest.fixture
def make_client(fake: FakeSupabase):
    """make_client(**설정 덮어쓰기) → 열린 TestClient (with 블록과 같음). 끝나면 자동으로 닫음"""
    opened: list[TestClient] = []

    def _make(**overrides) -> TestClient:
        app = create_app(make_settings(**overrides), transport=httpx.MockTransport(fake.handler))
        client = TestClient(app, raise_server_exceptions=False)
        client.__enter__()
        opened.append(client)
        return client

    yield _make
    for client in opened:
        client.__exit__(None, None, None)


@pytest.fixture
def client(make_client) -> TestClient:
    return make_client()


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(autouse=True)
def _fresh_safety(monkeypatch):
    """시험마다 차단기 · 동시 수 · 세는 값을 비우고, 다시 하기 전 기다림은 없앰 (기다림 길이는 tests/safety에서 따로 확인)"""
    safety.reset()

    async def no_wait(_seconds: float) -> None:
        return None

    monkeypatch.setattr(safety_guard, "_sleep", no_wait)
    yield
    safety.reset()
