"""2-19로 옮긴 다섯 길(account-delete · briefing-device · alarm-events-device · notify · suggestion-apply)의 HTTP 층 —
순서(인증 → 입력)와 인증 방식이 Edge와 같은지. 본문 계산은 tests/shared의 시험이 보므로 여기서는 본문 함수 · Supabase 클라이언트를 가짜로 바꿈."""

import pytest

from app.core.safety.rate import UserRateLimiter
from app.routers import account_delete, alarm_events_device, briefing_device, notify, suggestion_apply
from app.shared.auth_admin import AuthApiError

from .conftest import USER_ID, bearer
from .fake_db import FakeDb

ID = "11111111-1111-4111-8111-111111111111"
JWT_PATHS = ("/fn/account-delete", "/fn/briefing-device", "/fn/notify", "/fn/suggestion-apply")


@pytest.mark.parametrize("path", JWT_PATHS)
def test_로그인_토큰이_없으면_본문보다_먼저_401(client, path):
    res = client.post(path, json={})
    assert res.status_code == 401 and res.json()["error"]["code"] == "AUTH_REQUIRED"


@pytest.mark.parametrize("path", (*JWT_PATHS, "/fn/alarm-events-device"))
def test_GET은_405(client, path):
    res = client.get(path)
    assert res.status_code == 405 and res.json()["error"]["code"] == "METHOD_NOT_ALLOWED"


def error_of(res, status: int, code: str):
    assert res.status_code == status, res.text
    assert res.json()["error"]["code"] == code
    return res.json()["error"]


# ---------- account-delete ----------


@pytest.fixture
def account(client, signer, monkeypatch):
    class State:
        user: str | AuthApiError = USER_ID
        deleted: list = []
        service = FakeDb()

        def post(self, **kwargs):
            return client.post("/fn/account-delete", headers=bearer(signer.token()), **kwargs)

    state = State()
    state.deleted = []
    state.service = FakeDb()
    state.service.rpc_handlers["prepare_account_delete"] = lambda _a: {
        "groups_left": 1,
        "groups_deleted": 0,
        "group_appointments_kept": 2,
    }

    class FakeAuth:
        def __init__(self, *_a) -> None:
            pass

        async def get_user(self, _token, _anon):
            return state.user

        async def delete_user(self, user_id):
            state.deleted.append(user_id)

    monkeypatch.setattr(account_delete, "AuthAdmin", FakeAuth)
    monkeypatch.setattr(account_delete, "anon_key", lambda: "anon")
    monkeypatch.setattr(account_delete, "create_service_client", lambda: state.service)
    return state


def test_본문_없이_불러도_내_계정을_지움(account):
    res = account.post()
    assert res.status_code == 200, res.text
    assert res.json() == {
        "deleted": True,
        "groups_left": 1,
        "groups_deleted": 0,
        "group_appointments_kept": 2,
    }
    assert account.deleted == [USER_ID]


def test_Auth가_코드로_거절하면_401_못_닿거나_코드가_없으면_503(account):
    for user, status, code in (
        (AuthApiError("session missing", status=403, code="session_not_found"), 401, "AUTH_REQUIRED"),
        (AuthApiError("user not found", status=404, code="user_not_found"), 401, "AUTH_REQUIRED"),
        (AuthApiError("Invalid API key", status=401), 503, "AUTH_UNAVAILABLE"),  # 서버 열쇠가 틀림
        (AuthApiError("ConnectError"), 503, "AUTH_UNAVAILABLE"),
        (AuthApiError("boom", status=500), 503, "AUTH_UNAVAILABLE"),
        (ID, 401, "AUTH_REQUIRED"),
    ):
        account.user = user
        error_of(account.post(), status, code)
    assert account.deleted == []


def test_남의_id나_깨진_본문은_지우기_전에_거절(account):
    error_of(account.post(json={"userId": ID}), 403, "FORBIDDEN")
    error_of(account.post(content=b"not json"), 400, "VALIDATION_FAILED")
    assert account.deleted == [] and account.service.rpc_calls == []


# ---------- briefing-device · alarm-events-device ----------


@pytest.fixture
def device_db(monkeypatch):
    db = FakeDb()
    db.auth_answer = USER_ID  # briefing-device가 Auth에 물었을 때의 답 (시험이 바꿈)

    class FakeAuth:
        def __init__(self, *_a) -> None:
            pass

        async def get_user(self, _token, _anon):
            return db.auth_answer

    monkeypatch.setattr(briefing_device, "AuthAdmin", FakeAuth)
    monkeypatch.setattr(briefing_device, "anon_key", lambda: "anon")
    db.rows("profiles").append({"user_id": USER_ID, "timezone": "Asia/Seoul"})
    db.rows("alarms").append({"alarm_id": ID, "user_id": USER_ID, "alarm_type": "PREPARE"})
    monkeypatch.setattr(briefing_device, "create_service_client", lambda: db)
    monkeypatch.setattr(alarm_events_device, "create_service_client", lambda: db)
    return db


def test_키를_발급받아_기록을_올리고_폐기하면_못_씀(client, signer, device_db):
    mine = bearer(signer.token())
    issued = client.post("/fn/briefing-device", json={"action": "issue", "device_id": ID}, headers=mine)
    assert issued.status_code == 200, issued.text
    key = {"Authorization": f"Bearer {issued.json()['token']}"}
    event = {
        "alarm_id": ID,
        "client_event_id": ID,
        "event_type": "DISMISSED",
        "event_at": "2026-11-19T07:25:00+09:00",
        "input_source": "BUTTON",
    }
    sent = client.post("/fn/alarm-events-device", json={"events": [event]}, headers=key)
    assert sent.status_code == 200, sent.text
    assert sent.json() == {"stored": 1, "skipped": 0, "wake_recorded": False}
    assert device_db.rows("alarm_events")[0]["user_id"] == USER_ID
    revoked = client.post("/fn/briefing-device", json={"action": "revoke", "device_id": ID}, headers=mine)
    assert revoked.json() == {"revoked": True}
    error_of(
        client.post("/fn/alarm-events-device", json={"events": [event]}, headers=key), 401, "AUTH_REQUIRED"
    )


def test_기기_길은_로그인_토큰을_안_받고_키_확인이_본문보다_먼저(client, signer, device_db):
    for headers in ({}, bearer(signer.token())):
        error_of(
            client.post("/fn/alarm-events-device", content=b"not json", headers=headers), 401, "AUTH_REQUIRED"
        )
    assert device_db.rows("alarm_events") == []


def test_로그아웃한_토큰으로는_키를_안_내줌(client, signer, device_db):
    device_db.auth_answer = AuthApiError("Session not found", status=403, code="session_not_found")
    body = {"action": "issue", "device_id": ID}
    error_of(
        client.post("/fn/briefing-device", json=body, headers=bearer(signer.token())), 401, "AUTH_REQUIRED"
    )
    assert device_db.rows("briefing_devices") == []


def test_기기_키_길도_사용자당_한도(client, signer, device_db):
    mine = bearer(signer.token())
    issued = client.post("/fn/briefing-device", json={"action": "issue", "device_id": ID}, headers=mine)
    key = {"Authorization": f"Bearer {issued.json()['token']}"}
    client.app.state.user_limiter = UserRateLimiter(per_minute=1, max_users=10)
    assert client.post("/fn/alarm-events-device", json={}, headers=key).status_code == 400
    blocked = client.post("/fn/alarm-events-device", json={}, headers=key)
    error_of(blocked, 429, "RATE_LIMITED")
    assert int(blocked.headers["retry-after"]) >= 1


def test_action이_다르면_400(client, signer, device_db):
    mine = bearer(signer.token())
    for body in ({}, {"action": "renew", "device_id": ID}, [1]):
        res = client.post("/fn/briefing-device", json=body, headers=mine)
        assert error_of(res, 400, "VALIDATION_FAILED")["message"] == "action은 'issue' 또는 'revoke'예요"
    res = client.post("/fn/briefing-device", json={"action": "issue", "device_id": 3}, headers=mine)
    assert error_of(res, 400, "VALIDATION_FAILED")["message"] == "device_id가 필요해요"


# ---------- notify · suggestion-apply ----------


def test_notify는_토큰의_사용자를_보낸_사람으로_넘김(client, signer, monkeypatch):
    seen: list = []

    async def fake_run(service, sender, ask, options):
        seen.append((service, sender, ask, options.access_token))
        return {"sent": 1, "failed": 0}

    monkeypatch.setattr(notify, "run_notify", fake_run)
    monkeypatch.setattr(notify, "create_service_client", lambda: "SERVICE-DB")
    monkeypatch.setenv("EXPO_ACCESS_TOKEN", "  expo-token  ")
    mine = bearer(signer.token())
    res = client.post("/fn/notify", json={"kind": "FRIEND_REQUEST", "targetUserId": ID}, headers=mine)
    assert res.json() == {"sent": 1, "failed": 0}
    service, sender, ask, token = seen[0]
    assert (service, sender, token) == ("SERVICE-DB", USER_ID, "expo-token")
    error_of(client.post("/fn/notify", json={"kind": "NOPE"}, headers=mine), 400, "VALIDATION_FAILED")
    assert len(seen) == 1


def test_suggestion_apply는_읽기는_사용자_쓰기는_서버_클라이언트(client, signer, monkeypatch):
    seen: list = []

    async def fake_run(ctx, ask):
        seen.append((ctx, ask))
        return {
            "suggestion_id": ID,
            "status": "IGNORED",
            "advance": None,
            "ring_packages": [],
            "moved_alarm_ids": [],
        }

    monkeypatch.setattr(suggestion_apply, "run_suggest_apply", fake_run)
    monkeypatch.setattr(suggestion_apply, "create_user_client", lambda auth: ("USER-DB", auth))
    monkeypatch.setattr(suggestion_apply, "create_service_client", lambda: "SERVICE-DB")
    token = signer.token()
    res = client.post(
        "/fn/suggestion-apply", json={"suggestion_id": ID, "action": "IGNORE"}, headers=bearer(token)
    )
    assert res.status_code == 200, res.text
    ctx, ask = seen[0]
    assert (ctx.db, ctx.write, ctx.user_id) == (("USER-DB", f"Bearer {token}"), "SERVICE-DB", USER_ID)
    assert ask == {"suggestion_id": ID, "action": "IGNORE"}
    res = client.post("/fn/suggestion-apply", json={"action": "IGNORE"}, headers=bearer(token))
    error_of(res, 400, "VALIDATION_FAILED")
    assert len(seen) == 1
