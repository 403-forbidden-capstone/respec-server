"""계정 삭제 본문 (본 레포 account.test.ts 이식) · Auth 호출 모양 (shared/auth_admin.py)"""

import asyncio
import functools
import json

import httpx
import pytest

from app.core.errors import AppError
from app.core.read import Reader
from app.shared.account import read_account_delete_body, read_account_delete_request, run_account_delete
from app.shared.auth_admin import AuthAdmin, AuthApiError

from ..fake_db import FakeDb

ME = "abcdef12-1111-4111-8111-aabbccddeeff"  # 16진 글자가 있어야 대소문자 비교를 시험할 수 있음
OTHER = "22222222-2222-4222-8222-222222222222"
COUNTS = {"groups_left": 3, "groups_deleted": 1, "personal_deleted": 2, "group_appointments_kept": 4}


def async_test(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        asyncio.run(fn(*args, **kwargs))

    return wrapper


def service_with(prepare=None, *, calls: list | None = None) -> FakeDb:
    db = FakeDb()

    def handler(args):
        if calls is not None:
            calls.append(("prepare_account_delete", args))
        return prepare() if prepare else dict(COUNTS)

    db.rpc_handlers["prepare_account_delete"] = handler
    return db


def deleter(*results, calls: list | None = None):
    queue = list(results)

    async def delete_user(user_id: str):
        if calls is not None:
            calls.append(("delete_user", user_id))
        return queue.pop(0) if queue else None

    return delete_user


async def failed(coro) -> AppError:
    with pytest.raises(AppError) as caught:
        await coro
    assert caught.value.status == 500 and caught.value.details is None
    return caught.value


@async_test
async def test_준비_다음에_계정_삭제_순서와_응답():
    calls: list = []
    result = await run_account_delete(service_with(calls=calls), deleter(calls=calls), ME)
    assert result == {"deleted": True, "groups_left": 3, "groups_deleted": 1, "group_appointments_kept": 4}
    assert calls == [("prepare_account_delete", {"p_user_id": ME}), ("delete_user", ME)]


@async_test
async def test_준비가_실패하면_계정을_지우지_않고_일반_문구_500():
    def broken():
        raise RuntimeError("secret detail")

    calls: list = []
    error = await failed(run_account_delete(service_with(broken), deleter(calls=calls), ME))
    assert "secret" not in error.message and calls == []


@async_test
async def test_준비_응답의_수가_0_이상의_정수가_아니면_지우지_않음():
    for bad in (None, {}, *[{**COUNTS, "groups_left": v} for v in ("1", None, True, 1.5, -1)]):
        calls: list = []
        await failed(run_account_delete(service_with(lambda bad=bad: bad), deleter(calls=calls), ME))
        assert calls == [], bad


@async_test
async def test_삭제가_실패하면_오류_다시_부르면_끝남():
    db = service_with()
    delete = deleter(AuthApiError("auth down", status=500))
    error = await failed(run_account_delete(db, delete, ME))
    assert "auth down" not in error.message
    assert (await run_account_delete(db, delete, ME))["deleted"]


@async_test
async def test_이미_없는_계정은_끝난_것으로_봄_이유_없는_404는_실패():
    for gone in (
        AuthApiError("User not found", status=404),
        AuthApiError("gone", code="user_not_found"),
        AuthApiError("gone", status=404, code="user_not_found"),
    ):
        assert (await run_account_delete(service_with(), deleter(gone), ME))["deleted"]
    for other in (
        AuthApiError("Not Found", status=404),
        AuthApiError("upstream", status=404, code="something_else"),
        AuthApiError("User not found but 500", status=500),
        AuthApiError("ConnectError"),
    ):
        await failed(run_account_delete(service_with(), deleter(other), ME))


def test_본인만_요청_검사():
    for ok in ({}, {"userId": ME}, {"userId": ME.upper()}, {"confirm": True}):
        read_account_delete_request(Reader.root(ok), ME)
    read_account_delete_request(Reader.root({"userId": ME}), ME.upper())
    for body, status in (({"userId": OTHER}, 403), ({"userId": "not-a-uuid"}, 400)):
        with pytest.raises(AppError) as caught:
            read_account_delete_request(Reader.root(body), ME)
        assert caught.value.status == status


def test_본문이_없거나_공백뿐이면_본인():
    for raw in (b"", b"  \n ", b"{}", json.dumps({"userId": ME}).encode()):
        read_account_delete_body(raw, ME)
    for raw, status in ((json.dumps({"userId": OTHER}).encode(), 403), (b"not json", 400), (b"[1]", 400)):
        with pytest.raises(AppError) as caught:
            read_account_delete_body(raw, ME)
        assert caught.value.status == status


# ---------- Auth 호출 ----------


def admin_with(handler) -> tuple[AuthAdmin, list[httpx.Request], httpx.AsyncClient]:
    seen: list[httpx.Request] = []

    def route(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(route))
    return AuthAdmin(client, "http://supabase.test/", "sb_secret_x"), seen, client


@async_test
async def test_삭제_요청은_auth_js와_같은_모양():
    admin, seen, client = admin_with(lambda _r: httpx.Response(200, json={}))
    async with client:
        assert await admin.delete_user(ME) is None
    request = seen[0]
    assert request.method == "DELETE"
    assert str(request.url) == f"http://supabase.test/auth/v1/admin/users/{ME}"
    assert json.loads(request.content) == {"should_soft_delete": False}
    assert request.headers["apikey"] == "sb_secret_x"
    assert request.headers["authorization"] == "Bearer sb_secret_x"
    assert request.extensions["timeout"]["read"] == 20.0  # 공용 3초가 아님


@async_test
async def test_계정_정리_DB_함수도_오래_기다림():
    db = service_with()
    await run_account_delete(db, deleter(), ME)
    assert db.rpc_calls[0]["timeout"] == 20.0


@async_test
async def test_Auth_오류_본문에서_상태와_코드를_읽음():
    body = {"code": 404, "error_code": "user_not_found", "msg": "User not found"}
    admin, _, client = admin_with(lambda _r: httpx.Response(404, json=body))
    async with client:
        error = await admin.delete_user(ME)
    assert error == AuthApiError("User not found", status=404, code="user_not_found")

    def down(_r):
        raise httpx.ConnectError("down")

    admin, _, client = admin_with(down)
    async with client:
        assert (await admin.delete_user(ME)).status is None
        assert (await admin.get_user("tok", "anon")).status is None


@async_test
async def test_토큰_주인_확인():
    admin, seen, client = admin_with(lambda _r: httpx.Response(200, json={"id": ME}))
    async with client:
        assert await admin.get_user("tok", "anon") == ME
    assert seen[0].headers["authorization"] == "Bearer tok" and seen[0].headers["apikey"] == "anon"
    admin, _, client = admin_with(lambda _r: httpx.Response(403, json={"msg": "session missing"}))
    async with client:
        assert (await admin.get_user("tok", "anon")).status == 403
