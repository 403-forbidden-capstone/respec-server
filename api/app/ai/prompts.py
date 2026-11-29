"""프롬프트 글 읽기 — 본 레포 `prompts/gen.mjs` parsePromptMd의 서버판 + 이미지에 든 기본 판

원본은 본 레포 `docs/ai-lab/prompts/<ID>.<판>.md`. 형식:
  ---  머리말(id · version · model · effort · schema · thinking)  ---
  ## system  (모델에 보내는 그대로)
  ## user    ({{변수}} 템플릿 — render.py로 채움)
기본 판(`prompts/*.md` · `prompts/bundled.json`)은 `dev/gen_ai_assets.mjs`가 본 레포 커밋에서 바이트 그대로 가져옴.
"""

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from ..core.read import js_trim

BUNDLE_DIR = Path(__file__).parent / "prompts"
_SECTION = re.compile(r"^##[ \t]+(system|user)[ \t]*$", re.IGNORECASE)


@dataclass(frozen=True)
class Prompt:
    id: str  # ai_calls.prompt_id
    version: str  # ai_calls.prompt_version
    meta: Mapping[str, str]  # 머리말의 나머지 (model · effort · schema · thinking)
    system: str
    user: str  # {{변수}} 템플릿 원문

    @property
    def name(self) -> str:
        return f"{self.id}.{self.version}"


def _normalize_newlines(text: str) -> str:
    return re.sub(r"\r\n?", "\n", text.removeprefix("﻿"))


def _trim_block(lines: list[str]) -> str:
    start = 0
    while start < len(lines) and js_trim(lines[start]) == "":
        start += 1
    return "\n".join(lines[start:]).rstrip()


def parse_prompt_md(text: str) -> Prompt:
    lines = _normalize_newlines(text).split("\n")
    i = 0
    while i < len(lines) and js_trim(lines[i]) == "":
        i += 1
    if (js_trim(lines[i]) if i < len(lines) else "") != "---":
        raise ValueError("첫 줄이 --- 머리말이 아님")
    i += 1

    fields: dict[str, str] = {}
    closed = False
    while i < len(lines):
        line = js_trim(lines[i])
        i += 1
        if line == "---":
            closed = True
            break
        if line == "" or line.startswith("#"):
            continue
        colon = line.find(":")
        if colon < 0:
            raise ValueError(f"머리말 줄에 ':'가 없음 — '{line}'")
        key = js_trim(line[:colon])
        value = js_trim(line[colon + 1 :])
        if key in fields:
            raise ValueError(f"머리말 키 '{key}'가 두 번 나옴")
        if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
            value = value[1:-1]
        if value == "":
            raise ValueError(f"머리말 '{key}' 값이 비어 있음")
        fields[key] = value
    if not closed:
        raise ValueError("머리말을 닫는 --- 가 없음")

    prompt_id, version = fields.get("id"), fields.get("version")
    if not prompt_id or not version:
        raise ValueError("머리말에 id · version이 있어야 함")
    meta = {k: v for k, v in fields.items() if k not in ("id", "version")}

    body: dict[str, list[str]] = {}
    current: list[str] | None = None
    for line in lines[i:]:
        matched = _SECTION.match(line)
        if matched:
            name = matched.group(1).lower()
            if name in body:
                raise ValueError(f"'## {name}' 구획이 두 번 나옴")
            current = body[name] = []
            continue
        if current is None:
            if js_trim(line) != "":
                raise ValueError("'## system'/'## user' 앞에 내용이 있음")
            continue
        current.append(line)
    if "system" not in body or "user" not in body:
        raise ValueError("'## system' · '## user' 구획이 둘 다 있어야 함")
    system, user = _trim_block(body["system"]), _trim_block(body["user"])
    if user == "":
        raise ValueError("'## user' 구획이 비어 있음")
    if "{{" in system:
        raise ValueError("'## system'에 {{ 가 있음 — system은 변수 없이 쓰는 규칙이라 모듈에 그대로 굳힘")
    return Prompt(prompt_id, version, meta, system, user)


@lru_cache(maxsize=1)
def bundle_info() -> dict:
    """{repo, commit, points: {지점: {name, sha256}}}"""
    return json.loads((BUNDLE_DIR / "bundled.json").read_text(encoding="utf-8"))


@lru_cache(maxsize=16)
def bundled_prompt(point: str) -> Prompt:
    """이미지에 든 기본 판"""
    name = bundle_info()["points"][point]["name"]
    return parse_prompt_md((BUNDLE_DIR / f"{name}.md").read_text(encoding="utf-8"))
