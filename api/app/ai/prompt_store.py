"""프롬프트 서버 관리 (완결점 L4) — 배포 없이 지점별 판을 바꿈

정본은 본 레포(공개)의 `docs/ai-lab/prompts/<이름>.md`. 서버 설정 표 `server_settings`의 `ai_prompt_active` 한 줄이
지점 → {"name": 판 이름, "commit": 40자리 커밋, "sha256": 파일 지문}을 가리키면, 서버가 그 커밋의 파일을
raw.githubusercontent.com에서 받아 지문 · 모양을 확인하고 메모리에 둠. 바꾸는 SQL은 `dev/prompt_pin.py`가 만듦.

  · 표는 PROMPT_REFRESH_SECONDS(30초)마다 다시 읽음. 뒤에서 읽고 그동안은 지금 판으로 답함
    (프로세스의 첫 읽기만 PROMPT_FIRST_WAIT_SECONDS까지 기다림)
  · 실패(표 · 내려받기 · 검사)하면 그 지점은 직전에 쓰던 판 그대로, 처음부터 실패면 이미지에 든 판(`app/ai/prompts`)
  · 값이 비었거나 · 줄이 없거나 · 지점이 빠지면 이미지에 든 판 (되돌리기)
  · 받아들이는 판: 지문 일치 · 머리말 id.version = name · 그 지점의 출력 스키마 · 템플릿 변수가 이미지 판에 있는 것만
    (이미지 판이 구간 안에서만 쓰는 변수는 그 구간 안에서만. 새 변수 · 새 스키마가 필요한 판은 코드를 바꿔 배포해야 함)
  · 지금 판과 바뀐 기록(최근 PROMPT_HISTORY개, 배포하면 비움)은 `/ops/summary`의 llm_gateway.prompts.
    호출마다 쓴 판은 ai_calls.prompt_version에 남음
"""

import asyncio
import contextlib
import contextvars
import hashlib
import json
import logging
import re
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx

from ..core import safety
from ..core.safety import config
from ..shared.js import to_iso
from ..shared.supabase import create_service_client
from .points import POINT_IDS, POINTS
from .prompts import Prompt, bundle_info, bundled_prompt, parse_prompt_md
from .render import RenderError, template_paths

log = logging.getLogger("respec.ai")

SETTING_KEY = "ai_prompt_active"
RAW_BASE = "https://raw.githubusercontent.com"
PROMPT_DIR = "docs/ai-lab/prompts"
_COMMIT = re.compile(r"[0-9a-f]{40}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_NAME_TAIL = r"\.v[0-9][A-Za-z0-9._-]{0,40}"
_SECTION_TAG = re.compile(r"\{\{\s*[#^]")


class PromptError(Exception):
    """코드만 담음 (로그 · /ops/summary에 그대로 나감)"""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Pin:
    name: str
    commit: str
    sha256: str


def _pin_of(point: str, item: object) -> Pin:
    if not isinstance(item, dict):
        raise PromptError("BAD_PIN")
    name, commit, digest = item.get("name"), item.get("commit"), item.get("sha256")
    if not (isinstance(name, str) and isinstance(commit, str) and isinstance(digest, str)):
        raise PromptError("BAD_PIN")
    # 이름은 그 지점의 프롬프트만 (주소를 벗어나는 글자도 여기서 걸림)
    if not re.fullmatch(re.escape(POINTS[point].prompt_id) + _NAME_TAIL, name):
        raise PromptError("BAD_NAME")
    if not _COMMIT.fullmatch(commit) or not _SHA256.fullmatch(digest):
        raise PromptError("BAD_PIN")
    return Pin(name, commit, digest)


def parse_pins(value: str) -> tuple[dict[str, Pin], dict[str, str]]:
    """표 값 → (지점별 핀, 지점별 오류 코드). 값 전체를 못 읽으면 PromptError. 모르는 지점 이름은 오류에 담음"""
    if value.strip() == "":
        return {}, {}
    try:
        raw = json.loads(value)
    except (ValueError, RecursionError):
        raise PromptError("BAD_JSON") from None
    if not isinstance(raw, dict):
        raise PromptError("BAD_SHAPE")
    pins: dict[str, Pin] = {}
    errors: dict[str, str] = {}
    for point, item in raw.items():
        if point not in POINTS:
            errors["(unknown)"] = "UNKNOWN_POINT"
            continue
        try:
            pins[point] = _pin_of(point, item)
        except PromptError as exc:
            errors[point] = exc.code
    return pins, errors


def check_prompt(point: str, pin: Pin, content: bytes) -> Prompt:
    """받은 파일이 쓸 수 있는 판인지 — 아니면 PromptError"""
    if len(content) > config.PROMPT_MAX_BYTES:
        raise PromptError("TOO_LARGE")
    if hashlib.sha256(content).hexdigest() != pin.sha256:
        raise PromptError("SHA_MISMATCH")
    try:
        prompt = parse_prompt_md(content.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise PromptError("BAD_FILE") from None
    if prompt.name != pin.name:
        raise PromptError("NAME_MISMATCH")
    if prompt.meta.get("schema") != POINTS[point].schema:
        raise PromptError("SCHEMA_MISMATCH")
    if not prompt.system.strip():
        raise PromptError("BAD_FILE")
    if len(_SECTION_TAG.findall(prompt.user)) > config.PROMPT_MAX_SECTIONS:
        raise PromptError("BAD_TEMPLATE")
    try:
        used = template_paths(prompt.user)
    except RenderError:
        raise PromptError("BAD_TEMPLATE") from None
    # 쓰는 자리마다: 이미지 판도 그 이름을 같거나 더 바깥 구간에서 씀 — 코드가 그 값을 줄 때만 보이는 자리여야 함
    known = template_paths(bundled_prompt(point).user)
    if not all(any(name == n and needed <= inside for n, needed in known) for name, inside in used):
        raise PromptError("UNKNOWN_VARS")
    return prompt


async def read_pins() -> str:
    """표의 `ai_prompt_active` 값 (줄이 없으면 빈 글자). 실패는 PromptError(코드)"""
    result = await create_service_client().from_("server_settings").select("value").eq("key", SETTING_KEY)
    if result.error:
        raise PromptError(str(result.error.get("code") or "DB_ERROR"))
    if not isinstance(result.data, list):
        raise PromptError("BAD_SHAPE")
    if not result.data:
        return ""
    return str(result.data[0].get("value") or "")


async def no_pins() -> str:
    """DB(서버 키)가 없을 때 — 늘 이미지에 든 판"""
    return ""


def prompt_url(commit: str, name: str) -> str:
    return f"{RAW_BASE}/{bundle_info()['repo']}/{commit}/{PROMPT_DIR}/{name}.md"


@dataclass(frozen=True)
class _Fetched:
    status_code: int
    headers: httpx.Headers  # safety.call이 Retry-After를 읽음
    content: bytes


def github_download(client: httpx.AsyncClient) -> Callable[[str, str], Awaitable[bytes]]:
    """공개 레포의 파일 받기 — 머리글 · 열쇠 없이(공용 httpx 클라이언트에는 기본 머리글이 없음). 상한을 넘으면 받다가 그만둠"""

    async def download(commit: str, name: str) -> bytes:
        async def attempt(seconds: float) -> _Fetched:
            limits = safety.http_timeout(seconds)
            async with client.stream("GET", prompt_url(commit, name), timeout=limits) as response:
                content = bytearray()
                if response.status_code == 200:
                    async for chunk in response.aiter_bytes():
                        content += chunk
                        if len(content) > config.PROMPT_MAX_BYTES:
                            raise PromptError("TOO_LARGE")
                return _Fetched(response.status_code, response.headers, bytes(content))

        fetched = await safety.call(config.PROMPT_FETCH, "prompt_fetch", attempt, remaining=lambda: None)
        if fetched.status_code != 200:
            raise PromptError(f"HTTP_{fetched.status_code}")
        return fetched.content

    return download


class PromptStore:
    """gateway의 `prompts` 자리에 넣는 것 — `await store(point)` → 지금 쓸 Prompt"""

    def __init__(
        self,
        *,
        read: Callable[[], Awaitable[str]] = read_pins,
        download: Callable[[str, str], Awaitable[bytes]],
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._read = read
        self._download = download
        self._clock = clock
        self._now = now
        self._active: dict[str, tuple[Pin, Prompt]] = {}  # 표를 따라 쓰는 판. 없는 지점은 이미지 판
        self._errors: dict[str, tuple[str, Pin | None]] = {}  # 지점 → 마지막 실패 (코드, 그 핀)
        self._rejected: dict[str, tuple[Pin, str]] = {}  # 검사에 떨어진 핀 — 핀이 바뀔 때까지 다시 안 받음
        self._table_error: str | None = None
        self._history: deque[dict] = deque(maxlen=config.PROMPT_HISTORY)
        self._next_at = float("-inf")
        self._task: asyncio.Task | None = None
        self._first_done = False  # 첫 읽기를 마쳤거나, 기다리다 포기함

    async def __call__(self, point: str) -> Prompt:
        await self.ensure_fresh()
        found = self._active.get(point)
        return found[1] if found else bundled_prompt(point)

    async def ensure_fresh(self, *, wait: bool = False) -> None:
        """때가 됐으면 뒤에서 다시 읽기 시작. 프로세스의 첫 읽기(또는 wait=True)만 잠깐 기다림. 읽기 실패는 던지지 않음"""
        loop = asyncio.get_running_loop()
        started = False
        if self._clock() >= self._next_at and (self._task is None or self._task.done()):
            # 빈 context — 요청의 시간 예산이 뒤에서 도는 읽기에 따라오지 않게
            self._task = loop.create_task(self._refresh(), context=contextvars.Context())
            started = True
        if self._task is not None and (not self._first_done or (wait and (started or not self._task.done()))):
            try:
                with contextlib.suppress(Exception):  # TimeoutError 포함 — 지금 판으로 답함
                    await asyncio.wait_for(asyncio.shield(self._task), config.PROMPT_FIRST_WAIT_SECONDS)
            finally:
                self._first_done = True

    async def settle(self) -> None:
        """뒤에서 도는 읽기가 끝날 때까지 (시험 · 종료용)"""
        if self._task is not None:
            await asyncio.gather(self._task, return_exceptions=True)

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
        await self.settle()

    async def _refresh(self) -> None:
        wait = config.PROMPT_RETRY_SECONDS
        try:
            pins, errors = parse_pins(await self._read())
        except Exception as exc:  # noqa: BLE001 — 어떤 실패든 지금 판으로 버팀. 로그는 코드만
            code = exc.code if isinstance(exc, PromptError) else type(exc).__name__
            if code != self._table_error:
                log.warning("프롬프트 판 표 읽기 실패: %s", code)
                self._note(point=None, error=code)
            self._table_error = code
        else:
            self._table_error = None
            await asyncio.gather(*(self._apply(point, pins.get(point), errors) for point in POINT_IDS))
            if "(unknown)" in errors:
                self._table_error = errors["(unknown)"]
            wait = config.PROMPT_REFRESH_SECONDS
        finally:
            self._next_at = self._clock() + wait

    async def _apply(self, point: str, pin: Pin | None, errors: dict[str, str]) -> None:
        current = self._active.get(point)
        if point in errors:
            self._failed(point, None, errors[point])
            return
        if pin is None or (current is not None and current[0] == pin):
            if pin is None and current is not None:
                del self._active[point]
                self._changed(point, current[0].name, bundle_info()["points"][point]["name"], "image", None)
            self._errors.pop(point, None)
            self._rejected.pop(point, None)
            return
        rejected = self._rejected.get(point)
        if rejected is not None and rejected[0] == pin:
            self._errors[point] = (rejected[1], pin)
            return
        try:
            content = await self._download(pin.commit, pin.name)
        except Exception as exc:  # noqa: BLE001 — 못 받으면 다음에 다시
            self._failed(point, pin, exc.code if isinstance(exc, PromptError) else type(exc).__name__)
            return
        try:
            prompt = check_prompt(point, pin, content)
        except Exception as exc:  # noqa: BLE001 — 검사하다 터지는 파일도 받지 않는 판
            code = exc.code if isinstance(exc, PromptError) else "BAD_TEMPLATE"
            self._rejected[point] = (pin, code)
            self._failed(point, pin, code)
            return
        before = current[0].name if current else bundle_info()["points"][point]["name"]
        self._active[point] = (pin, prompt)
        self._errors.pop(point, None)
        self._rejected.pop(point, None)
        self._changed(point, before, pin.name, "table", pin.commit)

    def _note(self, **entry: object) -> None:
        self._history.append({"at": to_iso(self._now()), **entry})

    def _changed(self, point: str, before: str, after: str, source: str, commit: str | None) -> None:
        log.info("프롬프트 판 바뀜 point=%s %s → %s (%s)", point, before, after, source)
        self._note(point=point, **{"from": before}, to=after, source=source, commit=commit)

    def _failed(self, point: str, pin: Pin | None, code: str) -> None:
        if self._errors.get(point) != (code, pin):  # 같은 핀의 같은 실패를 30초마다 다시 적지 않음
            log.warning("프롬프트 판을 못 바꿈 point=%s code=%s", point, code)
            self._note(point=point, to=pin.name if pin else None, error=code)
        self._errors[point] = (code, pin)

    def snapshot(self) -> dict:
        info = bundle_info()
        points = {}
        for point in POINT_IDS:
            found = self._active.get(point)
            if found:
                pin = found[0]
                name, source, commit, digest = pin.name, "table", pin.commit, pin.sha256
            else:
                entry = info["points"][point]
                name, source, commit, digest = entry["name"], "image", info["commit"], entry["sha256"]
            points[point] = {
                "name": name,
                "source": source,
                "commit": commit,
                "sha256": digest[:12],
                # 있으면 표의 판을 못 써서 위 판을 계속 쓰는 중
                "error": self._errors[point][0] if point in self._errors else None,
            }
        return {"table_error": self._table_error, "points": points, "history": list(self._history)}
