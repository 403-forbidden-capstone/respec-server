"""프롬프트 서버 관리 — 표 값 읽기 · 받은 판 검사 · 직전 판/이미지 판으로 버티기 · 요약 (네트워크 없음)"""

import asyncio
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from app.ai import prompt_store
from app.ai.cost import DailyLedger
from app.ai.gateway import LlmGateway
from app.ai.llm_types import LlmResponse
from app.ai.prompt_store import (
    Pin,
    PromptError,
    PromptStore,
    check_prompt,
    github_download,
    parse_pins,
    read_pins,
)
from app.ai.prompts import BUNDLE_DIR, bundle_info, bundled_prompt
from app.ai.render import template_vars
from app.core import safety
from app.core.safety import budget, config

COMMIT = "a" * 40
BUNDLED_T1 = bundle_info()["points"]["T1"]["name"]
REPO_ROOT = Path(__file__).resolve().parents[3]


def run(coro):
    return asyncio.run(coro)


def t1_file(version: str = "v1.8", *, extra_user: str = "", schema: str | None = None) -> bytes:
    """이미지에 든 T1에서 판만 바꾼 파일"""
    text = (BUNDLE_DIR / f"{BUNDLED_T1}.md").read_text(encoding="utf-8")
    text = text.replace(f"version: {BUNDLED_T1.split('.', 1)[1]}", f"version: {version}", 1)
    if schema:
        text = text.replace("schema: t1-reply.v1", f"schema: {schema}", 1)
    return (text + extra_user).encode("utf-8")


def pin_of(content: bytes, name: str = "T1.v1.8", commit: str = COMMIT) -> dict:
    return {"name": name, "commit": commit, "sha256": hashlib.sha256(content).hexdigest()}


def value_of(content: bytes, **kwargs) -> str:
    return json.dumps({"T1": pin_of(content, **kwargs)})


class World:
    """표 값 · 파일 · 시계를 시험이 바꿈"""

    def __init__(self) -> None:
        self.value: str | Exception = ""
        self.files: dict[tuple[str, str], bytes | Exception] = {}
        self.now = 0.0
        self.reads = 0
        self.downloads: list[tuple[str, str]] = []
        self.store = PromptStore(read=self.read, download=self.download, clock=lambda: self.now)

    async def read(self) -> str:
        self.reads += 1
        if isinstance(self.value, Exception):
            raise self.value
        return self.value

    async def download(self, commit: str, name: str) -> bytes:
        self.downloads.append((commit, name))
        found = self.files.get((commit, name), PromptError("HTTP_404"))
        if isinstance(found, Exception):
            raise found
        return found

    def publish(self, content: bytes, name: str = "T1.v1.8", commit: str = COMMIT) -> None:
        self.files[(commit, name)] = content
        self.value = value_of(content, name=name, commit=commit)

    async def after(self, seconds: float, point: str = "T1") -> str:
        """seconds 뒤의 요청 — 뒤에서 도는 읽기까지 끝낸 다음 지금 판 이름"""
        self.now += seconds
        await self.store(point)
        await self.store.settle()
        return (await self.store(point)).name


# --- 표 값 · 파일 검사 ---


@pytest.mark.parametrize("value", ["", "  ", "{}"])
def test_빈_값은_핀_없음(value):
    assert parse_pins(value) == ({}, {})


@pytest.mark.parametrize(("value", "code"), [("{", "BAD_JSON"), ("[1]", "BAD_SHAPE"), ('"x"', "BAD_SHAPE")])
def test_못_읽는_값(value, code):
    with pytest.raises(PromptError) as caught:
        parse_pins(value)
    assert caught.value.code == code


@pytest.mark.parametrize(
    ("point", "change", "code"),
    [
        ("T1", {"name": "T2.v3"}, "BAD_NAME"),
        ("T2", {"name": "T2F.v2-h"}, "BAD_NAME"),
        ("T1", {"name": "T1.v1/../../x"}, "BAD_NAME"),
        ("T1", {"name": "T1.v1?x=1"}, "BAD_NAME"),
        ("T1", {"commit": "main"}, "BAD_PIN"),
        ("T1", {"commit": "A" * 40}, "BAD_PIN"),
        ("T1", {"sha256": "1234"}, "BAD_PIN"),
        ("T1", {"commit": 1}, "BAD_PIN"),
    ],
)
def test_틀린_핀은_그_지점만_오류(point, change, code):
    good = pin_of(b"x", name="T4.v2")
    pin = {**pin_of(b"x", name=f"{point}.v9"), **change}
    pins, errors = parse_pins(json.dumps({point: pin, "T4": good}))
    assert errors == {point: code} and list(pins) == ["T4"]


def test_모르는_지점과_E4_이름():
    pins, errors = parse_pins(json.dumps({"T9": {}, "E4": pin_of(b"x", name="ASSIST_E4.v2"), "T3": "글"}))
    assert errors == {"(unknown)": "UNKNOWN_POINT", "T3": "BAD_PIN"}
    assert pins["E4"].name == "ASSIST_E4.v2"


def pin_for(content: bytes, name: str = "T1.v1.8") -> Pin:
    return Pin(name, COMMIT, hashlib.sha256(content).hexdigest())


def test_받은_판이_통과():
    content = t1_file()
    prompt = check_prompt("T1", pin_for(content), content)
    assert prompt.name == "T1.v1.8" and prompt.system == bundled_prompt("T1").system


@pytest.mark.parametrize(
    ("content", "code"),
    [
        (t1_file("v1.9"), "NAME_MISMATCH"),
        (t1_file(schema="t3-reason.v1"), "SCHEMA_MISMATCH"),
        (t1_file(extra_user="\n{{새_변수}}\n"), "BAD_TEMPLATE"),
        (t1_file(extra_user="\n{{new_var}}\n"), "UNKNOWN_VARS"),
        (t1_file(extra_user="\n{{#context}}\n"), "BAD_TEMPLATE"),
        (b"just text", "BAD_FILE"),
        (b"\xff\xfe", "BAD_FILE"),
        (
            b"---\nid: T1\nversion: v1.8\nschema: t1-reply.v1\n---\n## system\n\n## user\n{{context}}\n",
            "BAD_FILE",
        ),
    ],
)
def test_쓸_수_없는_파일(content, code):
    with pytest.raises(PromptError) as caught:
        check_prompt("T1", pin_for(content), content)
    assert caught.value.code == code


def test_지문이_다르거나_너무_크면_거절(monkeypatch):
    content = t1_file()
    with pytest.raises(PromptError, match="SHA_MISMATCH"):
        check_prompt("T1", pin_for(content), content + b" ")
    monkeypatch.setattr(config, "PROMPT_MAX_BYTES", 10)
    with pytest.raises(PromptError, match="TOO_LARGE"):
        check_prompt("T1", pin_for(content), content)


def test_받는_판의_변수는_이미지_판_안이면_빠져도_됨():
    assert "transcript" in template_vars(bundled_prompt("T1").user)
    content = b"---\nid: T1\nversion: v2\nschema: t1-reply.v1\n---\n## system\nS\n## user\n{{context}}\n"
    assert check_prompt("T1", pin_for(content, "T1.v2"), content).user == "{{context}}"


@pytest.mark.parametrize(
    ("user", "ok"),
    [
        ("{{target_line}}{{#mode_hybrid}}{{rule_block}}{{/mode_hybrid}}", True),
        (
            "{{#mode_hybrid}}{{#mode_hybrid}}{{rule_block}} {{target_line}}{{/mode_hybrid}}{{/mode_hybrid}}",
            True,
        ),
        ("{{rule_block}}", False),  # 구간 밖 — 통계 방식에서는 값이 없을 수 있음
        ("{{#mode_stats}}{{rule_block}}{{/mode_stats}}", False),
        ("{{^mode_hybrid}}{{rule_block}}{{/mode_hybrid}}", False),
    ],
)
def test_구간_안에서만_쓰던_변수는_구간_안에서만(user, ok):
    meta = bundled_prompt("E4")
    content = (
        f"---\nid: ASSIST_E4\nversion: v9\nschema: {meta.meta['schema']}\n---\n## system\nS\n## user\n{user}\n"
    ).encode()
    pin = pin_for(content, "ASSIST_E4.v9")
    if ok:
        assert check_prompt("E4", pin, content).version == "v9"
    else:
        with pytest.raises(PromptError, match="UNKNOWN_VARS"):
            check_prompt("E4", pin, content)


@pytest.mark.parametrize("point", ["T1", "T2F", "T2", "T3", "T4", "T5", "E4"])
def test_이미지에_든_판은_스스로_통과(point):
    name = bundle_info()["points"][point]["name"]
    content = (BUNDLE_DIR / f"{name}.md").read_bytes().replace(b"\r\n", b"\n")
    assert check_prompt(point, pin_for(content, name), content).name == name


# --- 저장소 ---


def test_표가_가리키는_판을_받아_쓰고_30초_안에는_다시_안_읽음():
    world = World()
    world.publish(t1_file())

    async def go():
        assert (await world.store("T1")).name == "T1.v1.8"  # 첫 요청은 기다려서 바로 새 판
        assert (await world.store("T2")).name == bundle_info()["points"]["T2"]["name"]
        assert world.reads == 1 and len(world.downloads) == 1
        await world.after(29)
        assert world.reads == 1
        await world.after(2)
        assert world.reads == 2 and len(world.downloads) == 1  # 같은 핀은 다시 안 받음

    run(go())
    snap = world.store.snapshot()
    assert snap["points"]["T1"] == {
        "name": "T1.v1.8",
        "source": "table",
        "commit": COMMIT,
        "sha256": hashlib.sha256(t1_file()).hexdigest()[:12],
        "error": None,
    }
    assert snap["points"]["T2"]["source"] == "image"
    (entry,) = snap["history"]
    assert (entry["point"], entry["from"], entry["to"], entry["source"]) == (
        "T1",
        BUNDLED_T1,
        "T1.v1.8",
        "table",
    )
    assert entry["at"].endswith("Z")


def test_판을_바꾸면_다음_읽기_뒤부터_새_판():
    world = World()
    world.publish(t1_file())

    async def go():
        assert await world.after(0) == "T1.v1.8"
        world.publish(t1_file("v1.9"), name="T1.v1.9", commit="b" * 40)
        world.now += 31
        assert (await world.store("T1")).name == "T1.v1.8"  # 이번 요청은 지금 판, 읽기는 뒤에서
        await world.store.settle()
        assert (await world.store("T1")).name == "T1.v1.9"

    run(go())


def test_실패하면_직전_판_처음부터면_이미지_판():
    world = World()
    world.value = value_of(t1_file())  # 파일이 아직 없음(404)

    async def go():
        assert await world.after(0) == BUNDLED_T1
        assert world.store.snapshot()["points"]["T1"]["error"] == "HTTP_404"
        world.files[(COMMIT, "T1.v1.8")] = t1_file()
        assert await world.after(31) == "T1.v1.8"  # 받기 실패는 다음에 다시
        world.value = value_of(t1_file("v1.9"), name="T1.v1.9")
        world.files[(COMMIT, "T1.v1.9")] = t1_file("v1.9") + b"changed"
        assert await world.after(31) == "T1.v1.8"  # 지문이 다르면 직전 판
        count = len(world.downloads)
        assert await world.after(31) == "T1.v1.8"
        assert len(world.downloads) == count  # 검사에 떨어진 핀은 다시 안 받음
        for broken in (RuntimeError("down"), "{", json.dumps({"T1": "글"})):
            world.value = broken
            assert await world.after(31) == "T1.v1.8"

    run(go())
    snap = world.store.snapshot()
    assert snap["points"]["T1"]["error"] == "BAD_PIN" and snap["points"]["T1"]["source"] == "table"
    errors = [e["error"] for e in snap["history"] if "error" in e]
    assert errors == ["HTTP_404", "SHA_MISMATCH", "RuntimeError", "BAD_JSON", "BAD_PIN"]


def test_표를_못_읽으면_10초_뒤_다시_같은_실패는_한_번만_적음():
    world = World()
    world.value = PromptError("PGRST205")

    async def go():
        await world.after(0)
        await world.after(9)
        assert world.reads == 1
        await world.after(2)
        assert world.reads == 2

    run(go())
    snap = world.store.snapshot()
    assert snap["table_error"] == "PGRST205" and len(snap["history"]) == 1


@pytest.mark.parametrize("value", ["", "{}", json.dumps({"T4": {}})])
def test_지점을_빼면_이미지_판으로_되돌아감(value):
    world = World()
    world.publish(t1_file())

    async def go():
        assert await world.after(0) == "T1.v1.8"
        world.value = value
        assert await world.after(31) == BUNDLED_T1

    run(go())
    last = [e for e in world.store.snapshot()["history"] if "from" in e][-1]
    assert (last["from"], last["to"], last["source"]) == ("T1.v1.8", BUNDLED_T1, "image")


def test_첫_읽기가_늦으면_잠깐만_기다리고_이미지_판(monkeypatch):
    monkeypatch.setattr(config, "PROMPT_FIRST_WAIT_SECONDS", 0.02)
    gate = asyncio.Event
    state: dict = {}

    async def slow_read():
        await state["gate"].wait()
        return value_of(t1_file())

    async def download(_commit, _name):
        return t1_file()

    async def go():
        state["gate"] = gate()
        store = PromptStore(read=slow_read, download=download)
        started = asyncio.get_running_loop().time()
        assert (await store("T1")).name == BUNDLED_T1
        assert (await store("T1")).name == BUNDLED_T1  # 두 번째부터는 안 기다림
        assert asyncio.get_running_loop().time() - started < 0.5
        state["gate"].set()
        await store.settle()
        assert (await store("T1")).name == "T1.v1.8"
        await store.close()

    run(go())


def test_뒤에서_도는_읽기는_요청의_시간_예산을_안_물려받음():
    seen = []

    async def read():
        seen.append(budget.remaining(strict=True))
        return ""

    async def go():
        with safety.request_budget(0.5):
            await PromptStore(read=read, download=None)("T1")

    run(go())
    assert seen == [None]


def test_바뀐_기록은_상한(monkeypatch):
    monkeypatch.setattr(config, "PROMPT_HISTORY", 3)
    world = World()

    async def go():
        for i in range(5):
            world.publish(t1_file(f"v2.{i}"), name=f"T1.v2.{i}")
            await world.after(31)

    run(go())
    assert [e["to"] for e in world.store.snapshot()["history"]] == ["T1.v2.2", "T1.v2.3", "T1.v2.4"]


def test_관문의_기록에_쓴_판이_남음():
    world = World()
    world.publish(t1_file())
    sent = []

    class Client:
        async def create(self, request, *, timeout):
            sent.append(request)
            return LlmResponse(json.dumps({"reply": "네", "acts": [], "end": False}), "end_turn")

    gateway = LlmGateway(Client(), ledger=DailyLedger(), prompts=world.store)
    variables = {name: "샘플" for name in template_vars(bundled_prompt("T1").user)}
    result = run(gateway.call_point("T1", variables, user_id="u"))
    assert result.ok and (result.call.prompt_id, result.call.prompt_version) == ("T1", "v1.8")


@pytest.mark.parametrize(
    ("extra", "code"),
    [
        ("\n" + "{{#context}}" * 1500 + "x" + "{{/context}}" * 1500, "BAD_TEMPLATE"),
        ("\n" + "{{ #context}}" * 21 + "x" + "{{/context}}" * 21, "BAD_TEMPLATE"),
        ("\n{{.}}\n", "UNKNOWN_VARS"),
    ],
)
def test_채우다_터지는_판은_받지_않고_다른_지점은_계속(extra, code):
    world = World()
    world.publish(t1_file(extra_user=extra))

    async def go():
        assert await world.after(0) == BUNDLED_T1
        assert (await world.store("T3")).id == "T3"

    run(go())
    assert world.store.snapshot()["points"]["T1"]["error"] == code


def test_검사하다_모르는_예외가_나도_이미지_판(monkeypatch):
    def boom(*_args):
        raise RecursionError

    monkeypatch.setattr(prompt_store, "check_prompt", boom)
    world = World()
    world.publish(t1_file())

    async def go():
        assert await world.after(0) == BUNDLED_T1

    run(go())
    assert world.store.snapshot()["points"]["T1"]["error"] == "BAD_TEMPLATE"


def test_핀이_바뀌면_같은_오류도_다시_적음():
    world = World()

    async def go():
        for name in ("T1.v8", "T1.v8", "T1.v9"):
            world.value = value_of(b"x", name=name)
            await world.after(31)

    run(go())
    assert [e["to"] for e in world.store.snapshot()["history"]] == ["T1.v8", "T1.v9"]


def test_요약은_새로_읽은_것을_기다려_보여_줌():
    world = World()

    async def go():
        await world.after(0)
        world.publish(t1_file())
        world.now += 31
        await world.store.ensure_fresh(wait=True)
        assert world.store.snapshot()["points"]["T1"]["name"] == "T1.v1.8"

    run(go())


# --- 표 · 받기 · 요약 ---


def test_표에서_한_줄만_읽음(make_client, fake):
    client = make_client()
    fake.settings_rows = [{"value": '{"x": 1}'}]
    assert client.portal.call(read_pins) == '{"x": 1}'
    (request,) = fake.settings_requests
    assert dict(request.url.params) == {"select": "value", "key": "eq.ai_prompt_active"}
    fake.settings_rows = []
    assert client.portal.call(read_pins) == ""
    fake.settings_rows = None
    with pytest.raises(PromptError, match="PGRST205"):
        client.portal.call(read_pins)


def download_with(handler):
    seen = []

    def wrapped(request):
        seen.append(request)
        return handler(request)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wrapped)) as http:
            return await github_download(http)(COMMIT, "T1.v1.8")

    return go, seen


def test_파일_받기는_공개_주소만_열쇠_없이():
    go, seen = download_with(lambda _: httpx.Response(200, content=b"abc"))
    assert run(go()) == b"abc"
    (request,) = seen
    assert str(request.url) == (
        "https://raw.githubusercontent.com/403-forbidden-capstone/respec-alarm-capstone/"
        f"{COMMIT}/docs/ai-lab/prompts/T1.v1.8.md"
    )
    assert "authorization" not in request.headers and "apikey" not in request.headers


def test_파일_받기_실패():
    go, seen = download_with(lambda _: httpx.Response(404))
    with pytest.raises(PromptError, match="HTTP_404"):
        run(go())
    assert len(seen) == 1
    go, seen = download_with(lambda _: httpx.Response(200, content=b"x" * (config.PROMPT_MAX_BYTES + 1)))
    with pytest.raises(PromptError, match="TOO_LARGE"):
        run(go())
    assert len(seen) == 1
    go, seen = download_with(lambda _: httpx.Response(302, headers={"location": "https://example.com"}))
    with pytest.raises(PromptError, match="HTTP_302"):
        run(go())
    assert len(seen) == 1  # 다른 곳으로 따라가지 않음

    def boom(_):
        raise httpx.ConnectError("x")

    go, seen = download_with(boom)
    with pytest.raises(httpx.ConnectError):
        run(go())
    assert len(seen) == 2


def test_summary에_지점별_판과_기록(monkeypatch, make_client, fake):
    monkeypatch.setenv("OPS_KEY", "k" * 40)
    fake.settings_rows = [
        {"value": value_of(t1_file())}
    ]  # 가짜 네트워크에는 raw.githubusercontent.com이 없음(404)
    client = make_client()
    body = client.get("/ops/summary", headers={"X-Ops-Key": "k" * 40}).json()["llm_gateway"]["prompts"]
    assert body["table_error"] is None
    assert body["points"]["T1"]["name"] == BUNDLED_T1 and body["points"]["T1"]["error"] == "HTTP_404"
    assert body["history"][0]["to"] == "T1.v1.8" and body["history"][0]["error"] == "HTTP_404"
    assert bundled_prompt("T1").system[:20] not in json.dumps(body, ensure_ascii=False)


# --- SQL 만드는 도구 ---


def pin_tool(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(REPO_ROOT / "dev" / "prompt_pin.py"), *args],
        capture_output=True,
        encoding="utf-8",
        cwd=cwd,
    )


def test_prompt_pin은_커밋의_파일로_SQL을_만들고_안_받는_판은_거절(tmp_path):
    def git(*args):
        subprocess.run(
            ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
            check=True,
            capture_output=True,
        )

    folder = tmp_path / "docs" / "ai-lab" / "prompts"
    folder.mkdir(parents=True)
    (folder / "T1.v1.8.md").write_bytes(t1_file())
    (folder / "T1.v1.9.md").write_bytes(t1_file("v1.9", extra_user="\n{{new_var}}\n"))
    git("init", "-q")
    git("config", "core.autocrlf", "false")
    git("add", ".")
    git("commit", "-qm", "x")
    done = pin_tool(
        "--main-repo", str(tmp_path), "--point", "T1", "--name", "T1.v1.8", "--ref", "HEAD", cwd=tmp_path
    )
    assert done.returncode == 0, done.stderr
    assert hashlib.sha256(t1_file()).hexdigest() in done.stdout
    assert "where key = 'ai_prompt_active'\nreturning key, value;" in done.stdout.replace("\r\n", "\n")
    assert "원격 브랜치에 없음" in done.stdout
    bad = pin_tool(
        "--main-repo", str(tmp_path), "--point", "T1", "--name", "T1.v1.9", "--ref", "HEAD", cwd=tmp_path
    )
    assert bad.returncode != 0 and "UNKNOWN_VARS" in bad.stderr and "update" not in bad.stdout
    reset = pin_tool("--point", "T1", "--reset", cwd=tmp_path)
    assert reset.returncode == 0 and "value::jsonb - 'T1'" in reset.stdout
