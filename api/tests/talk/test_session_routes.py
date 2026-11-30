"""POST /fn/voice-session · /fn/voice-live-token · /fn/routine-live-token — 인증 · 본문 · 오류 순서가 Edge와 같은지 HTTP 수준에서.

DB는 FakeDb, Google(auth_tokens)은 가짜 전송, 로그인 토큰은 conftest의 가짜 서명 키.
"""

import json
from typing import Any

import httpx
import pytest

from app.core.safety.middleware import budget_seconds
from app.talk.live_token import LIVE_MODEL, LIVE_SYSTEM, LIVE_TOKEN_URL
from app.talk.routine_live import ROUTINE_LIVE_SYSTEM, ROUTINE_TOOLS

from ..conftest import USER_ID, bearer
from .session_seed import BODY, NOW, at

SESSION = "/fn/voice-session"
LIVE = "/fn/voice-live-token"
ROUTINE = "/fn/routine-live-token"
SESSION_ID = "aaaaaaaa-0000-4000-8000-000000000001"
ROUTINE_ID = "bbbbbbbb-0000-4000-8000-000000000001"


@pytest.fixture
def api(make_client, fake, signer, monkeypatch):
    from tests.fake_db import FakeDb

    db = FakeDb()
    db.now = at(NOW)
    db.rows("profiles").append({"user_id": USER_ID, "nickname": "지민", "timezone": "Asia/Seoul"})
    google: dict[str, Any] = {"requests": [], "reply": httpx.Response(200, json={"name": "auth_tokens/abc"})}
    original = fake.handler

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "generativelanguage.googleapis.com":
            google["requests"].append(request)
            return google["reply"]
        return original(request)

    fake.handler = handler
    authorizations: list[str] = []

    def user_client(authorization: str):
        authorizations.append(authorization)
        return db

    for module in ("voice_session", "voice_live_token", "routine_live_token"):
        monkeypatch.setattr(f"app.routers.{module}.create_user_client", user_client)
    monkeypatch.setattr("app.routers.voice_session.create_service_client", lambda: db)
    monkeypatch.setattr("app.talk.voice_session._now", lambda: at(NOW))
    monkeypatch.setattr("app.routers.routine_live_token._now_ms", lambda: 1795471200000)  # 2026-11-23T22:00Z

    class Api:
        def __init__(self) -> None:
            self.db = db
            self.google = google
            self.authorizations = authorizations
            self._client = None

        def start(self, **settings: Any):
            self._client = make_client(**{"gemini_api_key": "  test-key  ", **settings})
            return self

        def post(self, path, body=None, *, raw=None, token=True, sub=USER_ID):
            if self._client is None:
                self.start()
            headers = bearer(signer.token(sub=sub)) if token else {}
            if raw is not None:
                return self._client.post(path, content=raw, headers=headers)
            if body is None:
                return self._client.post(path, headers=headers)
            return self._client.post(path, json=body, headers=headers)

    return Api()


def error_of(response, status: int, code: str) -> dict[str, Any]:
    assert response.status_code == status, response.text
    error = response.json()["error"]
    assert error["code"] == code
    return error


@pytest.mark.parametrize("path", [SESSION, LIVE, ROUTINE])
def test_토큰_확인이_먼저이고_아무것도_안_읽음(api, path: str) -> None:
    api.start(gemini_api_key=None)
    error_of(api.post(path, raw=b"{bad", token=False), 401, "AUTH_REQUIRED")
    assert api.db.calls == [] and api.google["requests"] == [] and api.authorizations == []


@pytest.mark.parametrize("path", [SESSION, LIVE, ROUTINE])
def test_POST만_받음(api, path: str) -> None:
    api.start()
    res = api._client.get(path)
    assert error_of(res, 405, "METHOD_NOT_ALLOWED")["message"] == "POST만 받아요"


def test_요청_시간_예산() -> None:
    assert [budget_seconds(p) for p in (SESSION, LIVE, ROUTINE)] == [18.0, 18.0, 18.0]


# ───────── voice-session ─────────


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (b"", "요청 본문(JSON)이 비어 있어요"),
        (b"{bad", "요청 본문이 JSON 형식이 아니에요"),
        (b"[1]", "요청 본문은 JSON 객체여야 해요"),
    ],
)
def test_voice_session_본문_오류(api, raw: bytes, message: str) -> None:
    assert error_of(api.post(SESSION, raw=raw), 400, "VALIDATION_FAILED")["message"] == message
    assert api.db.calls == []


def test_voice_session_입력_검사(api) -> None:
    error = error_of(api.post(SESSION, {}), 400, "VALIDATION_FAILED")
    assert error["message"] == "입력값을 확인해 주세요"
    assert error["details"] == {"issues": [{"path": "session_type", "message": "필수 값이에요"}]}
    error = error_of(api.post(SESSION, {**BODY, "session_type": "ANYTIME"}), 400, "VALIDATION_FAILED")
    assert error["details"] == {"issues": [{"path": "session_type", "message": "BEFORE_SLEEP만 받아요"}]}
    assert api.db.calls == []


def test_voice_session은_AI_키_없이_첫_마디를_줌(api) -> None:
    api.start(gemini_api_key=None)
    res = api.post(SESSION, BODY)
    assert res.status_code == 200, res.text
    body = res.json()
    assert set(body) == {
        "session_id",
        "resumed",
        "rev",
        "turn_seq",
        "day",
        "messages",
        "cards",
        "limits",
        "prev_session_ids",
        "uncommitted_session_ids",
    }
    assert body["messages"] == [{"role": "ai", "text": "오늘 하루는 어땠어요?", "at": NOW}]
    assert body["limits"] == {"turns_left": 100, "sessions_left_today": 4, "reached": None}
    [row] = api.db.rows("conversation_sessions")
    assert row["user_id"] == USER_ID
    assert row["server_state"]["prompts"] == {"T1": "v1.7", "T2F": "v2-h", "T2": "v3.4"}
    assert api.google["requests"] == [] and api.db.rows("ai_calls") == []
    again = api.post(SESSION, BODY).json()
    assert (again["resumed"], again["session_id"]) == (True, body["session_id"])


def test_voice_session_DB_오류는_INTERNAL(api) -> None:
    api.db.fail_on = [{"table": "profiles", "op": "select"}]
    error_of(api.post(SESSION, BODY), 500, "INTERNAL")


# ───────── voice-live-token ─────────


def _sent_text(api) -> str:
    request = api.google["requests"][-1]
    return json.loads(request.content)["bidiGenerateContentSetup"]["systemInstruction"]["parts"][0]["text"]


def _room(api, session_id: str = SESSION_ID, user_id: str = USER_ID, **state: Any) -> None:
    api.db.rows("conversation_sessions").append(
        {
            "session_id": session_id,
            "user_id": user_id,
            "turns": [{"role": "ai", "text": "안녕하세요"}, {"role": "user", "text": "내일 발표 있어"}],
            "server_state": {"v": 1, "rev": 1, "day": {"review": "2026-10-28"}, **state},
        }
    )


@pytest.mark.parametrize("key", [None, "", "   "])
def test_voice_live_token_키가_없으면_본문보다_먼저_NOT_CONFIGURED(api, key) -> None:
    api.start(gemini_api_key=key)
    error = error_of(api.post(LIVE, raw=b"{bad"), 503, "NOT_CONFIGURED")
    assert error["message"] == "서버 설정이 아직 안 됐어요 (GEMINI_API_KEY)"
    assert api.google["requests"] == [] and api.db.calls == []


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"  \n",
        b"{bad",
        b"null",
        b"[1]",
        b'"x"',
        b"{}",
        b'{"session_id": 5}',
        b'{"session_id": "nope"}',
        b'{"session_id": NaN}',
    ],
)
def test_voice_live_token_본문이_무엇이든_앞_대화_없이_토큰(api, raw: bytes) -> None:
    _room(api)
    res = api.post(LIVE, raw=raw)
    assert res.status_code == 200, res.text
    assert res.json() == {"token": "auth_tokens/abc", "model": LIVE_MODEL}
    request = api.google["requests"][-1]
    assert str(request.url) == LIVE_TOKEN_URL
    assert request.headers["x-goog-api-key"] == "test-key"
    text = _sent_text(api)
    assert text.startswith(LIVE_SYSTEM) and "Conversation so far" not in text
    assert api.db.calls == []


def test_voice_live_token_내_방이면_앞_대화와_그_방_기준일(api) -> None:
    _room(api, "cccccccc-0000-4000-8000-000000000001")
    api.db.rows("conversation_sessions")[0]["turns"] = [{"role": "user", "text": "앞 구간 말"}]
    _room(api, prev_session_id="cccccccc-0000-4000-8000-000000000001")
    res = api.post(LIVE, {"session_id": SESSION_ID})
    assert res.status_code == 200, res.text
    text = _sent_text(api)
    assert '"today" (오늘) is 2026-10-28' in text
    assert text.endswith("User: 앞 구간 말\nAssistant: 안녕하세요\nUser: 내일 발표 있어")
    assert set(api.db.calls) == {"select conversation_sessions"}


def test_voice_live_token_남의_방은_앞_대화_없이(api) -> None:
    _room(api, user_id="someone-else")
    assert api.post(LIVE, {"session_id": SESSION_ID}).status_code == 200
    text = _sent_text(api)
    assert "Conversation so far" not in text and "2026-10-28" not in text


def test_voice_live_token_말을_못_읽어도_기준일은_남음(api) -> None:
    _room(api)
    api.db.rows("conversation_sessions")[0]["turns"] = [{"role": "user"}]  # 글 없는 줄 → 앞 대화만 포기
    assert api.post(LIVE, {"session_id": SESSION_ID}).status_code == 200
    text = _sent_text(api)
    assert '"today" (오늘) is 2026-10-28' in text and "Conversation so far" not in text


def test_voice_live_token_Google이_안_주면_VOICE_UNAVAILABLE(api) -> None:
    api.google["reply"] = httpx.Response(403, json={"error": {"message": "no"}})
    error = error_of(api.post(LIVE), 503, "VOICE_UNAVAILABLE")
    assert error == {"code": "VOICE_UNAVAILABLE", "message": "음성 세션을 만들지 못했어요"}
    assert len(api.google["requests"]) == 1


# ───────── routine-live-token ─────────


def _routine(api, **over: Any) -> None:
    api.db.rows("routines").append(
        {
            "routine_id": ROUTINE_ID,
            "user_id": USER_ID,
            "is_active": True,
            "title": "아침",
            "goal": None,
            "steps": [{"order": 1, "title": "물 한 잔", "minutes": 3}],
            **over,
        }
    )


def test_routine_live_token_키_확인이_본문보다_먼저(api) -> None:
    api.start(gemini_api_key=None)
    error_of(api.post(ROUTINE, raw=b""), 503, "NOT_CONFIGURED")


@pytest.mark.parametrize(
    ("body", "issues"),
    [
        ({}, [{"path": "routine_id", "message": "필수 값이에요"}]),
        ({"routine_id": "x"}, [{"path": "routine_id", "message": "UUID 형식이 아니에요"}]),
    ],
)
def test_routine_live_token_입력_검사(api, body, issues) -> None:
    assert error_of(api.post(ROUTINE, body), 400, "VALIDATION_FAILED")["details"] == {"issues": issues}
    assert api.db.calls == []


def test_routine_live_token_빈_본문(api) -> None:
    assert (
        error_of(api.post(ROUTINE, raw=b""), 400, "VALIDATION_FAILED")["message"]
        == "요청 본문(JSON)이 비어 있어요"
    )


@pytest.mark.parametrize(
    "over",
    [{"user_id": "someone-else"}, {"is_active": False}, {"steps": []}, {"steps": [{"title": " "}]}, None],
)
def test_routine_live_token_내_켜진_루틴과_단계가_없으면_NOT_FOUND(api, over) -> None:
    if over is not None:
        _routine(api, **over)
    error = error_of(api.post(ROUTINE, {"routine_id": ROUTINE_ID}), 404, "NOT_FOUND")
    assert error["message"] == "루틴을 찾을 수 없어요"
    assert api.db.calls == ["select routines"] and api.google["requests"] == []


def test_routine_live_token_다음_알람과_첫_일정을_붙여_보냄(api) -> None:
    _routine(api)

    def alarm(alarm_id: str, scheduled_at: str, alarm_type: str, **over: Any) -> None:
        api.db.rows("alarms").append(
            {
                "alarm_id": alarm_id,
                "user_id": USER_ID,
                "is_enabled": True,
                "alarm_type": alarm_type,
                "scheduled_at": scheduled_at,
                "appointment_participants": {
                    "appointments": {"title": alarm_id, "appointment_at": "2026-11-24T00:00:00+00:00"}
                },
                **over,
            }
        )

    alarm("past", "2026-11-23T21:00:00+00:00", "PREPARE")
    alarm("off", "2026-11-23T22:10:00+00:00", "PREPARE", is_enabled=False)
    alarm("wake", "2026-11-23T22:11:00+00:00", "WAKE")
    alarm("others", "2026-11-23T22:12:00+00:00", "PREPARE", user_id="someone-else")
    alarm("departure", "2026-11-23T23:10:00+00:00", "DEPARTURE")
    alarm("first", "2026-11-23T22:30:00+00:00", "PREPARE")
    alarm("far", "2026-11-24T11:00:00+00:00", "PREPARE")
    res = api.post(ROUTINE, {"routine_id": ROUTINE_ID.upper()})
    assert res.status_code == 200, res.text
    assert res.json() == {"token": "auth_tokens/abc", "model": LIVE_MODEL}
    sent = json.loads(api.google["requests"][-1].content)
    assert sent["expireTime"] == "2026-11-23T22:10:00.000Z"
    assert sent["bidiGenerateContentSetup"]["tools"] == ROUTINE_TOOLS
    text = _sent_text(api)
    assert text.startswith(ROUTINE_LIVE_SYSTEM)
    assert text.endswith(
        '\n\nToday\'s routine: "아침", 1 step:\n1. 물 한 잔 (about 3 min)\n'
        "Next alarm after the routine: prepare alarm (준비 알람) at 07:30.\n"
        'First plan of the day: "first" at 09:00.'
    )
    assert api.db.calls == ["select routines", "select alarms"]


def test_routine_live_token_알람이_없으면_없다고(api) -> None:
    _routine(api, goal="천천히")
    assert api.post(ROUTINE, {"routine_id": ROUTINE_ID}).status_code == 200
    assert _sent_text(api).endswith(
        "No more alarms are set for this morning.\nNo plan is scheduled for the rest of today."
    )
