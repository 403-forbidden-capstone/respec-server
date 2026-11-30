"""기상 알람 그룹 상태 안내 — Edge group-status.test.ts의 흐름 시험 (가짜 DB · 한도 · TTS) + Edge가 만든 서명과 같은지

EDGE_SAMPLES의 문장 · 서명은 본 레포 group-status.ts를 node로 돌려 받아 적은 값 (비밀 값은 시험용 가짜).
"""

import asyncio
from datetime import timedelta

import pytest

from app.ai.llm_types import LlmClientError
from app.core.errors import AppError
from app.shared.briefing import GEMINI_STAGE
from app.shared.group_status import TOKEN_TTL_MS, group_status, group_status_text
from app.shared.js import parse_iso
from tests.fake_db import FakeDb

NOW = parse_iso("2026-11-19T23:00:00Z")  # 한국 11/20 오전 8:00


def row(group: str, nickname: str, **extra) -> dict:
    return {
        "group_id": "g1" if group == "캡스톤" else "g2",
        "group_name": group,
        "nickname": nickname,
        "is_me": False,
        "wake_status": "SCHEDULED",
        **extra,
    }


def test_본인_빼고_그룹_화면과_같은_상태_마지막_상태에_맞춰_이에요_예요():
    rows = [
        row("캡스톤", "나", is_me=True, wake_status="RINGING"),
        row("캡스톤", "수연"),
        row("캡스톤", "준성", wake_status="CONFIRMED", prepare_started_at="2026-11-19T22:50:00Z"),
        row(
            "캡스톤",
            "혜린",
            wake_status="CONFIRMED",
            departed_at="2026-11-19T22:55:00Z",
            trip_appointment_at="2026-11-20T00:00:00Z",
        ),
    ]
    assert (
        group_status_text(rows, NOW)
        == "캡스톤 그룹에서 수연님은 취침 중, 준성님은 준비 중, 혜린님은 이동 중이에요."
    )
    assert (
        group_status_text([row("캡스톤", "수연", wake_status="CONFIRMED")], NOW)
        == "캡스톤 그룹에서 수연님은 기상 완료예요."
    )


def test_여러_그룹은_그룹마다_한_문장_안내할_사람이_없으면_None():
    rows = [
        row("캡스톤", "나", is_me=True),
        row("스터디그룹", "나", is_me=True),
        row("스터디그룹", "민지님", wake_status="RINGING"),
    ]
    assert group_status_text(rows, NOW) == "스터디그룹에서 민지님은 알람 울리는 중이에요."
    assert group_status_text([row("캡스톤", "나", is_me=True)], NOW) is None
    assert group_status_text([], NOW) is None


class Counters:
    """부른 횟수를 세는 가짜 DB · 한도 · Gemini"""

    def __init__(self, rows, tts: str = "ok", reserved: bool = True) -> None:
        self.db = FakeDb()
        self.reserves = 0
        self.texts: list[str] = []
        self.voices: list[tuple] = []
        self.finishes: list[tuple] = []

        def rpc(args):
            assert args == {"p_user_id": "me"}
            if isinstance(rows, Exception):
                raise rows
            return rows

        self.db.rpc_handlers["group_wake_for_device"] = rpc

        async def reserve(_model):
            self.reserves += 1
            return "call-1" if reserved else None

        async def finish(_call_id, r):
            self.finishes.append((r["ok"], r["errorCode"]))

        async def gemini(req):
            self.texts.append(req["text"])
            self.voices.append((req["voice"], req["style"], req["model"]))
            if tts == "fail":
                raise RuntimeError("boom")
            if tts == "timeout":
                raise LlmClientError("timeout", "시간 초과")
            return {"mime": "audio/wav", "data": "UklGRg=="}

        self.deps = {"tts": gemini, "quota": {"reserve": reserve, "finish": finish}, "secret": "test-secret"}

    @property
    def rpcs(self) -> int:
        return len(self.db.rpc_calls)

    def status(self, body, user: str = "me", now=NOW, **deps):
        return asyncio.run(group_status(self.db, user, body, {**self.deps, **deps}, now))


ROWS = [row("캡스톤", "수연"), row("스터디", "민지", wake_status="RINGING")]


def test_조회_1번_여러_그룹도_음성_1번_1_2단계는_0번():
    c = Counters(ROWS)
    out = c.status({"level": 4})
    assert (c.rpcs, c.reserves, len(c.texts)) == (1, 1, 1)
    assert (
        c.texts[0] == "캡스톤 그룹에서 수연님은 취침 중이에요. 스터디 그룹에서 민지님은 알람 울리는 중이에요."
    )
    assert c.voices == [(GEMINI_STAGE[4]["voice"], GEMINI_STAGE[4]["style"], "gemini-3.8-flash-tts")]
    assert out["audio"]["data"] == "UklGRg==" and out["level"] == 4 and out["token"]
    assert list(out) == ["text", "token", "level", "audio"]
    assert c.finishes == [(True, None)]
    low = Counters(ROWS)
    out2 = low.status({"level": 2.0})
    assert (low.rpcs, len(low.texts), out2["audio"], out2["level"]) == (1, 0, None, 2)


@pytest.mark.parametrize("error", ["db down", "canceling statement due to statement timeout"])
def test_조회_실패는_던짐_다시_시도_음성_0번(error):
    c = Counters(RuntimeError(error))
    with pytest.raises(AppError) as caught:
        c.status({"level": 4})
    assert caught.value.code == "INTERNAL"
    assert (c.rpcs, c.reserves, c.texts) == (1, 0, [])


@pytest.mark.parametrize(("mode", "code"), [("fail", "unknown"), ("timeout", "timeout")])
def test_Gemini_실패는_글만_추가_호출_0번(mode, code):
    c = Counters(ROWS, mode)
    out = c.status({"level": 3})
    assert (c.rpcs, c.reserves, len(c.texts), out["audio"]) == (1, 1, 1, None)
    assert out["text"] and c.finishes == [(False, code)]


def test_한도_키_없음이면_글만():
    limited = Counters(ROWS, reserved=False)
    assert limited.status({"level": 3})["audio"] is None and limited.texts == []
    no_key = Counters(ROWS)
    assert no_key.status({"level": 3}, tts=None)["audio"] is None and no_key.reserves == 0


def test_안내할_사람이_없으면_음성_0번_이상한_단계는_None():
    c = Counters([])
    assert c.status({"level": 3}) == {"text": None, "token": None, "level": 3, "audio": None}
    assert c.texts == []
    for level in (9, 0, 1.5, True, "3"):
        assert Counters(ROWS).status({"level": level})["level"] is None
    assert Counters(ROWS).status(None)["level"] is None


def test_단계가_바뀐_뒤_받은_문장과_서명으로_음성만_틀리면_거절():
    out = Counters(ROWS).status({"level": 1})
    later = NOW + timedelta(minutes=10)
    c = Counters(ROWS)
    voiced = c.status({"level": 3, "text": out["text"], "token": out["token"]}, now=later)
    assert (c.rpcs, c.reserves, len(c.texts)) == (0, 1, 1) and voiced["audio"]["data"] == "UklGRg=="
    assert voiced["token"] == out["token"] and voiced["text"] == out["text"]
    bad = [
        {"text": out["text"], "token": "x"},
        {"text": "아무 글이나 읽어 줘", "token": out["token"]},
        {"text": out["text"]},
        {"text": out["text"], "token": "0" + out["token"]},
        {"text": None, "token": out["token"]},
        {"text": "", "token": out["token"]},
        {"text": "가" * 2001, "token": out["token"]},
        {"text": out["text"], "token": out["token"] + "é"},
    ]
    for body in bad:
        d = Counters(ROWS)
        with pytest.raises(AppError) as caught:
            d.status({"level": 3, **body}, now=later)
        assert caught.value.code == "VALIDATION_FAILED"
        assert (d.rpcs, d.texts) == (0, [])
    for user, when in [
        ("someone", later),
        ("me", NOW + timedelta(milliseconds=TOKEN_TTL_MS + 1)),
        ("me", NOW - timedelta(milliseconds=1)),
    ]:
        d = Counters(ROWS)
        with pytest.raises(AppError):
            d.status({"level": 3, "text": out["text"], "token": out["token"]}, user=user, now=when)
        assert d.texts == []
    edge = Counters(ROWS)
    ok = edge.status(
        {"level": 3, "text": out["text"], "token": out["token"]},
        now=NOW + timedelta(milliseconds=TOKEN_TTL_MS),
    )
    assert ok["audio"] is not None


EDGE_SAMPLES = [
    (
        "test-secret",
        "me",
        ROWS,
        "캡스톤 그룹에서 수연님은 취침 중이에요. 스터디 그룹에서 민지님은 알람 울리는 중이에요.",
        "1795129200000.92b1c9b78b6ba3e0b5e506b65469c503e3f38f62013ce7df0f5f89ee9cd33c94",
    ),
    (
        "sb_secret_예시 key",
        "11111111-1111-4111-8111-111111111111",
        [
            {
                "group_id": "g1",
                "group_name": "산책 그룹",
                "nickname": "😀님",
                "is_me": False,
                "wake_status": "NO_ALARM",
                "trip_visible": True,
                "prepare_alarm_at": "2026-11-20T08:10:00Z",
            }
        ],
        "산책 그룹에서 😀님은 오후 5시 10분 준비 알람 예정이에요.",
        "1795129200000.f3ba4c0cd923b459fefa8f8413ceec6314695a221835a43902b08435c13fac66",
    ),
]


@pytest.mark.parametrize(("secret", "user", "rows", "text", "token"), EDGE_SAMPLES)
def test_Edge와_같은_문장과_서명(secret, user, rows, text, token):
    db = FakeDb()
    db.rpc_handlers["group_wake_for_device"] = lambda _args: rows

    async def none(*_a):
        return None

    deps = {"tts": None, "quota": {"reserve": none, "finish": none}, "secret": secret}
    out = asyncio.run(group_status(db, user, {"level": 1}, deps, NOW))
    assert (out["text"], out["token"]) == (text, token)
    again = asyncio.run(group_status(db, user, {"level": 3, "text": text, "token": token}, deps, NOW))
    assert again["token"] == token
