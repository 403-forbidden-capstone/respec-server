"""사용자당 요청 제한 (완결점 2-14) — 한 계정이 몰아 보내면 429 + Retry-After, 다른 계정은 그대로"""

from app.core import safety
from app.core.safety.rate import UserRateLimiter
from tests.conftest import USER_ID, bearer

OTHER_USER = "99999999-2222-3333-4444-555555555555"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_분당_한도만큼_몰아_쓰고_다_쓰면_다시_차는_속도로():
    clock = Clock()
    limiter = UserRateLimiter(60, 100, clock)  # 초당 1개씩 참
    assert [limiter.take("a") for _ in range(60)] == [None] * 60
    assert limiter.take("a") == 1
    assert limiter.take("b") is None  # 다른 사용자는 그대로
    clock.now += 1.0
    assert limiter.take("a") is None
    assert limiter.take("a") == 1
    clock.now += 3600.0  # 오래 지나도 한도까지만
    assert [limiter.take("a") for _ in range(60)] == [None] * 60
    assert limiter.take("a") is not None
    assert limiter.snapshot() == {"per_minute": 60, "tracked": 2, "limited": 3}


def test_몰아_쓰기_한도는_따로_길게_눌러도_안_막힘():
    clock = Clock()
    limiter = UserRateLimiter(
        safety.config.USER_REQUESTS_PER_MINUTE, 100, clock, burst=safety.config.USER_REQUEST_BURST
    )
    # 앱의 길게 누르기: 60ms마다 한 번, 14초
    for _ in range(233):
        assert limiter.take("a") is None
        clock.now += 0.06
    # 통은 burst까지만 참
    clock.now += 3600.0
    assert [limiter.take("a") for _ in range(300)] == [None] * 300
    assert limiter.take("a") == 1


def one_per_user(monkeypatch, count: int = 1) -> None:
    monkeypatch.setattr(safety.config, "USER_REQUESTS_PER_MINUTE", count)
    monkeypatch.setattr(safety.config, "USER_REQUEST_BURST", count)


def test_retry_after는_다시_되기까지_초_올림():
    clock = Clock()
    limiter = UserRateLimiter(2, 100, clock)  # 30초에 1개
    limiter.take("a")
    limiter.take("a")
    assert limiter.take("a") == 30
    clock.now += 14.5
    assert limiter.take("a") == 16  # 15.5초 남음


def test_사용자_수_상한_넘으면_가장_오래_안_쓴_것부터_버림():
    limiter = UserRateLimiter(1, 2, Clock())
    limiter.take("a")
    limiter.take("b")
    assert limiter.take("a") is not None  # a를 방금 씀 → b가 가장 오래됨
    limiter.take("c")  # b를 버림
    assert limiter.snapshot()["tracked"] == 2
    assert limiter.take("b") is None  # 버려진 사용자는 새 통
    assert limiter.take("c") is not None


def test_한_계정이_몰아_보내면_429와_retry_after_다른_계정은_그대로(make_client, signer, monkeypatch):
    one_per_user(monkeypatch, 5)
    client = make_client()
    mine = bearer(signer.token())
    assert [client.get("/me", headers=mine).status_code for _ in range(5)] == [200] * 5
    blocked = client.get("/me", headers={**mine, "Origin": "https://respecalarm.com"})
    assert blocked.status_code == 429
    assert blocked.json() == {
        "error": {"code": "RATE_LIMITED", "message": "요청이 몰려 있어요. 잠시 후 다시 시도해 주세요"}
    }
    assert 1 <= int(blocked.headers["retry-after"]) <= 12
    assert blocked.headers["access-control-allow-origin"] == "*"
    assert client.get("/me", headers=bearer(signer.token(sub=OTHER_USER))).status_code == 200
    # 다른 토큰(같은 사용자)도 같은 통
    assert client.get("/me", headers=bearer(signer.token(extra={"session_id": "x"}))).status_code == 429


def test_틀린_토큰은_안_세고_토큰이_없으면_401(make_client, signer, monkeypatch):
    one_per_user(monkeypatch)
    client = make_client()
    for _ in range(3):
        assert client.get("/me", headers=bearer(signer.token(exp_in=-100))).status_code == 401
        assert client.get("/me").status_code == 401
    assert client.get("/me", headers=bearer(signer.token(sub=USER_ID))).status_code == 200


def test_함수_주소도_같이_세고_서버_키_호출은_제한_없음(make_client, signer, monkeypatch):
    one_per_user(monkeypatch)
    client = make_client(supabase_publishable_key="sb_publishable_x")
    mine = bearer(signer.token())
    assert client.post("/fn/place-search", json={}, headers=mine).status_code == 400  # 토큰 확인 뒤 입력 검사
    assert client.post("/fn/place-search", json={}, headers=mine).status_code == 429
    # 서버 키 호출(반복 배치)은 사용자 확인을 안 거침 → 429가 아님
    for _ in range(3):
        status = client.post(
            "/fn/alarm-roll", json={}, headers={"apikey": "sb_secret_test_value"}
        ).status_code
        assert status != 429


def test_summary에_합계만(make_client, signer, monkeypatch):
    monkeypatch.setenv("OPS_KEY", "k" * 40)
    one_per_user(monkeypatch)
    client = make_client()
    mine = bearer(signer.token())
    client.get("/me", headers=mine)
    client.get("/me", headers=mine)
    response = client.get("/ops/summary", headers={"X-Ops-Key": "k" * 40})
    assert response.json()["safety"]["user_limit"] == {"per_minute": 1, "tracked": 1, "limited": 1}
    assert USER_ID not in response.text
