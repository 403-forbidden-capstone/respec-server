"""시간표 사진 읽기 — Edge timetable/extract.test.ts의 흐름 시험: 가짜 Claude(녹화한 척한 답)와 가짜 DB만. 네트워크 · 키 · 비용 0"""

import asyncio
import base64
import json
from pathlib import Path

import pytest

from app.ai.anthropic import ClaudeGateway, ClaudeUsage
from app.ai.cost import DailyLedger
from app.ai.llm_types import LlmClientError, LlmResponse
from app.core.errors import AppError
from app.shared.js import parse_iso
from app.shared.timetable.extract import (
    MAX_IMAGE_BYTES,
    MAX_REQUEST_CHARS,
    MAX_ROWS,
    MAX_TIMETABLE_CALLS_PER_DAY,
    handle_timetable_extract,
    normalize_rows,
    parse_request,
)
from app.shared.timetable.prompt import TIMETABLE_SYSTEM, TIMETABLE_USER
from tests.fake_db import FakeDb

ME = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
NOW = parse_iso("2026-10-30T10:00:00+09:00")
MODEL = "claude-haiku-5-5"
FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "timetable-answer-everytime.json").read_text(encoding="utf-8")
)


def bytes_b64(head: list[int], total: int = 300) -> str:
    return base64.b64encode(bytes(head) + bytes([7]) * (total - len(head))).decode()


JPEG = bytes_b64([0xFF, 0xD8, 0xFF, 0xE0])
PNG = bytes_b64([0x89, 0x50, 0x4E, 0x47])
WEBP = bytes_b64([0x52, 0x49, 0x46, 0x46, 0, 0, 0, 0, 0x57, 0x45, 0x42, 0x50])
OK_BODY = {"media_type": "image/jpeg", "image_base64": JPEG}

_FIXTURE_ANSWER = object()


class FakeModel:
    def __init__(self, answer) -> None:
        self.answer = answer
        self.seen: list[dict] = []

    async def create(self, body, *, timeout):
        self.seen.append(body)
        if isinstance(self.answer, Exception):
            raise self.answer
        return LlmResponse(
            text=json.dumps(self.answer, ensure_ascii=False),
            stop_reason="end_turn",
            usage=ClaudeUsage(1500, 260, 0, None, cache_write_tokens=0),
            model=MODEL,
            request_id="req_fake_tt_1",
        )


class Setup:
    def __init__(self, answer=_FIXTURE_ANSWER) -> None:
        self.db = FakeDb()
        self.db.now = NOW
        self.model = (
            None if answer is None else FakeModel(FIXTURE["answer"] if answer is _FIXTURE_ANSWER else answer)
        )

        async def no_wait(_seconds: float) -> None:
            return None

        self.ledger = DailyLedger()
        llm = None if self.model is None else ClaudeGateway(self.model, ledger=self.ledger, sleep=no_wait)
        self.deps = {
            "userId": ME,
            "userDb": self.db,
            "service": self.db,
            "llm": llm,
            "model": MODEL,
            "now": lambda: NOW,
        }

    def run(self, body=OK_BODY):
        return asyncio.run(handle_timetable_extract(self.deps, body))

    def call_row(self, user_id: str, point: str, created_at: str) -> None:
        self.db.rows("ai_calls").append(
            {"call_id": self.db.new_id(), "user_id": user_id, "point": point, "created_at": created_at}
        )


def rejected(fn, code: str) -> AppError:
    with pytest.raises(AppError) as error:
        fn()
    assert error.value.code == code
    return error.value


def row(**over) -> dict:
    return {"title": "자료구조", "weekdays": ["월"], "start": "10:00", "end": "11:00", "place": None, **over}


# ───── 요청 검사 ─────


def test_jpeg_png_webp를_받음():
    for media_type, data in (("image/jpeg", JPEG), ("image/png", PNG), ("image/webp", WEBP)):
        assert parse_request({"media_type": media_type, "image_base64": data}) == {
            "image": {"media_type": media_type, "data": data}
        }


@pytest.mark.parametrize(
    "bad",
    [
        None,
        [],
        {},
        {"media_type": "image/jpeg"},
        {"image_base64": JPEG},
        {"media_type": "image/gif", "image_base64": JPEG},
        {"media_type": "image/jpeg", "image_base64": "abc"},
        {"media_type": "image/jpeg", "image_base64": f"data:image/jpeg;base64,{JPEG}"},
        {"media_type": "image/jpeg", "image_base64": f"{JPEG}!!"},
        {"media_type": "image/jpeg", "image_base64": f"{JPEG}A"},
        {"media_type": "image/jpeg", "image_base64": f"{JPEG[:50]}\n{JPEG[50:]}"},
        {"media_type": "image/jpeg", "image_base64": "가" * 120},
    ],
)
def test_틀린_요청은_VALIDATION_FAILED(bad):
    rejected(lambda: parse_request(bad), "VALIDATION_FAILED")


def test_말한_종류와_첫_바이트가_다르면_거절():
    for media_type, data in (("image/png", JPEG), ("image/jpeg", bytes_b64([1, 2, 3, 4]))):
        error = rejected(
            lambda m=media_type, d=data: parse_request({"media_type": m, "image_base64": d}),
            "VALIDATION_FAILED",
        )
        assert "사진 종류" in error.message


def test_원본_상한을_넘으면_거절_안이면_통과():
    big = bytes_b64([0xFF, 0xD8, 0xFF, 0xE0], MAX_IMAGE_BYTES + 3)
    error = rejected(
        lambda: parse_request({"media_type": "image/jpeg", "image_base64": big}), "VALIDATION_FAILED"
    )
    assert "너무 커요" in error.message
    fit = bytes_b64([0xFF, 0xD8, 0xFF, 0xE0], MAX_IMAGE_BYTES)
    assert parse_request({"media_type": "image/jpeg", "image_base64": fit})["image"]["data"] == fit
    assert MAX_REQUEST_CHARS == 5_335_334
    assert len(json.dumps({"media_type": "image/webp", "image_base64": fit})) <= MAX_REQUEST_CHARS


# ───── 출력 정리 ─────


def test_요일은_월요일부터_이름_공백_정리_장소_비면_null():
    rows = normalize_rows([row(title=" 자료\n구조 ", weekdays=["수", "월", "수"], place="  ")])["rows"]
    assert rows == [row(title="자료 구조", weekdays=["월", "수"], place=None)]


def test_버리는_줄을_셈():
    result = normalize_rows(
        [
            row(),
            row(),
            row(title=" "),
            row(start="12:00", end="12:00"),
            row(weekdays=[]),
            row(title="다른 수업"),
        ]
    )
    assert (len(result["rows"]), result["dropped"]) == (2, 4)


def test_줄_상한():
    result = normalize_rows([row(title=f"수업{i}") for i in range(MAX_ROWS + 5)])
    assert (len(result["rows"]), result["dropped"]) == (MAX_ROWS, 5)


def test_이모지를_안_쪼개고_방향_폭없는_문자는_공백으로():
    result = normalize_rows([row(title="가" * 39 + "\U0001f600\U0001f600", place="a‮b​c\u0085d")])
    assert len(result["rows"][0]["title"]) == 40 and result["rows"][0]["title"].endswith("\U0001f600")
    assert result["rows"][0]["place"] == "a b c d"


def test_글자_길이_상한():
    cleaned = normalize_rows([row(title="가" * 60, place="나" * 60)])["rows"][0]
    assert len(cleaned["title"]) == 40 and len(cleaned["place"]) == 40


# ───── 본체 ─────


def test_성공_사진을_보내고_정리된_줄_호출은_TT_한_줄():
    t = Setup()
    out = t.run()
    assert [[r["title"], "".join(r["weekdays"]), r["start"], r["end"], r["place"]] for r in out["rows"]] == [
        ["자료구조", "월수", "10:30", "12:00", "공학관 301"],
        ["운영체제", "화목", "13:00", "14:30", "정보관 B102"],
        ["캡스톤디자인", "금", "09:00", "11:50", None],
    ]
    assert out["confidence"] == "MEDIUM"  # 버린 줄 3개 → HIGH에서 한 단계 내림
    assert out["left_today"] == MAX_TIMETABLE_CALLS_PER_DAY - 1
    assert list(out) == ["rows", "confidence", "left_today"]

    assert len(t.model.seen) == 1
    body = t.model.seen[0]
    assert body["model"] == MODEL and body["max_tokens"] == 3000 and body["system"] == TIMETABLE_SYSTEM
    content = body["messages"][0]["content"]
    assert content[0] == {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/jpeg", "data": JPEG},
    }
    assert content[1] == {"type": "text", "text": TIMETABLE_USER}
    assert body["output_config"]["effort"] == "low" and "thinking" not in body

    calls = t.db.rows("ai_calls")
    assert len(calls) == 1
    call = calls[0]
    assert (call["point"], call["prompt_id"], call["prompt_version"]) == ("TT", "TT", "v1")
    assert call["user_id"] == ME and call["session_id"] is None and call["io"] is None
    assert call["ok"] is True and call["input_tokens"] == 1500 and call["cost_usd"] == 0.00028
    assert call["created_at"] == "2026-10-30T10:00:00+09:00"
    # 사진 글자가 어느 표에도 남지 않음
    assert JPEG[:40] not in json.dumps(t.db.tables, ensure_ascii=False)


def test_또렷하고_버린_줄도_없으면_HIGH_그대로():
    assert Setup({"rows": [row()], "confidence": "HIGH"}).run()["confidence"] == "HIGH"
    assert Setup({"rows": [row(), row()], "confidence": "LOW"}).run()["confidence"] == "LOW"


def test_읽은_줄이_없으면_빈_줄_LOW():
    t = Setup({"rows": [], "confidence": "HIGH"})
    assert t.run() == {"rows": [], "confidence": "LOW", "left_today": MAX_TIMETABLE_CALLS_PER_DAY - 1}
    assert len(t.db.rows("ai_calls")) == 1


def test_요청이_틀리면_모델도_기록도_없음():
    t = Setup()
    rejected(lambda: t.run({"media_type": "image/jpeg"}), "VALIDATION_FAILED")
    assert t.model.seen == [] and t.db.rows("ai_calls") == [] and t.db.calls == []


def test_키가_없으면_NOT_CONFIGURED_기록_없음():
    t = Setup(None)
    rejected(t.run, "NOT_CONFIGURED")
    assert t.db.rows("ai_calls") == [] and t.db.calls == []


def test_하루_한도_어제_것은_안_셈():
    t = Setup()
    for _ in range(MAX_TIMETABLE_CALLS_PER_DAY - 1):
        t.call_row(ME, "TT", "2026-10-30T00:30:00+09:00")
    t.call_row(ME, "TT", "2026-10-29T23:59:00+09:00")  # 어제
    assert t.run()["left_today"] == 0  # 마지막 한 번은 통과
    error = rejected(t.run, "RATE_LIMITED")
    assert error.details == {"left_today": 0}
    assert len(t.model.seen) == 1


def test_다른_사람의_호출은_안_셈():
    t = Setup()
    for _ in range(MAX_TIMETABLE_CALLS_PER_DAY):
        t.call_row(OTHER, "TT", "2026-10-30T09:00:00+09:00")
    t.run()


def test_하루_전체_AI_호출_상한():
    t = Setup()
    for _ in range(300):
        t.call_row(ME, "T1", "2026-10-30T09:00:00+09:00")
    rejected(t.run, "RATE_LIMITED")
    assert t.model.seen == []


def test_모델_5xx는_LLM_UNAVAILABLE_실패도_한_줄():
    t = Setup(LlmClientError("server", "fake 5xx", status=500))
    error = rejected(t.run, "LLM_UNAVAILABLE")
    assert error.details == {"code": "UPSTREAM", "requestId": None}
    calls = t.db.rows("ai_calls")
    assert len(calls) == 1
    assert calls[0]["ok"] is False and calls[0]["point"] == "TT" and calls[0]["io"] is None
    assert calls[0]["attempts"] == 2 and calls[0]["cost_usd"] is None


@pytest.mark.parametrize(
    "bad",
    [
        {"rows": [{**row(), "start": "9:00"}], "confidence": "HIGH"},
        {"rows": [{**row(), "start": "０９:00"}], "confidence": "HIGH"},
        {"rows": [{**row(), "end": "11:00\n"}], "confidence": "HIGH"},
        {"rows": [{**row(), "weekdays": ["Mon"]}], "confidence": "HIGH"},
        {"rows": [row()], "confidence": "SURE"},
        {"rows": [row()]},
    ],
)
def test_스키마에_안_맞는_답은_BAD_OUTPUT(bad):
    t = Setup(bad)
    error = rejected(t.run, "LLM_UNAVAILABLE")
    assert error.details == {"code": "BAD_OUTPUT", "requestId": "req_fake_tt_1"}
    assert t.db.rows("ai_calls")[0]["error_code"] == "BAD_OUTPUT"


def test_기록이_실패해도_결과는_돌려줌():
    t = Setup()
    t.db.fail_on.append({"table": "ai_calls", "op": "insert"})
    assert len(t.run()["rows"]) == 3


def test_횟수_읽기_실패는_INTERNAL_모델_안_부름():
    t = Setup()
    t.db.fail_on.append({"table": "ai_calls", "op": "select"})
    rejected(t.run, "INTERNAL")
    assert t.model.seen == []
