"""본 레포 `supabase/functions/_shared/ai/render.ts`의 서버판 — 프롬프트 템플릿 채우기 (머스태시 문법 일부)

지원: {{name}} · {{a.b}} · {{#list}}…{{/list}}(배열 반복, {{.}} = 지금 항목) · {{#flag}}…{{/flag}}(참이면 한 번)
      {{^name}}…{{/name}}(빈 배열 · 거짓이면) · {{! 주석}}. HTML 이스케이프 없음.
엄격함: 모르는 이름 · None · dict를 그대로 넣으면 RenderError (서버 코드 버그라 500으로 올라감).
섹션 · 주석 태그만 있는 줄은 줄째 지움. 넣은 값은 다시 채우지 않음(사용자 말 속 {{…}} 무시). 같은 입력 → 같은 글.
오류 문구까지 TS와 같음 (tests/ai/test_parity.py가 TS 결과와 대조).
"""

import math
import re
from dataclasses import dataclass, field
from typing import Any

from ..shared.js import js_number_to_string


class RenderError(Exception):
    pass


@dataclass
class _Text:
    s: str


@dataclass
class _Var:
    name: str
    line: int


@dataclass
class _Section:
    name: str
    inverted: bool
    line: int
    children: list[Any] = field(default_factory=list)


_SIGIL_KIND = {"!": "comment", "#": "section", "^": "inverted", "/": "close", "&": "var"}
# 이름 규칙: "." 또는 a · a.b · list.0 (첫 마디는 숫자로 시작 못 함)
_NAME = re.compile(r"^(?:\.|[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)*)$")
_BLANK_BEFORE = re.compile(r"^[ \t]*$")
_BLANK_AFTER = re.compile(r"^[ \t\r]*$")


def _js_trim(s: str) -> str:
    from ..core.read import js_trim

    return js_trim(s)


def _parse(tpl: str) -> list[Any]:
    if not isinstance(tpl, str):
        raise RenderError("render: 템플릿이 문자열이 아님")
    root: list[Any] = []
    opened: list[_Section] = []
    out = root
    i = 0

    def push_text(s: str) -> None:
        if s != "":
            out.append(_Text(s))

    while i < len(tpl):
        start = tpl.find("{{", i)
        if start < 0:
            push_text(tpl[i:])
            break
        line = tpl.count("\n", 0, start) + 1
        close = tpl.find("}}", start + 2)
        if close < 0:
            raise RenderError(f"render: 닫히지 않은 태그 '{{{{' ({line}번째 줄)")
        raw = _js_trim(tpl[start + 2 : close])
        end = close + 2

        sigil = raw[:1]
        if sigil == ">":
            raise RenderError(f"render: 부분 템플릿 {{{{>…}}}}은 지원하지 않음 ({line}번째 줄)")
        if sigil == "=":
            raise RenderError(f"render: 구분자 바꾸기 {{{{=…=}}}}는 지원하지 않음 ({line}번째 줄)")
        if sigil == "{":
            raise RenderError(
                f"render: {{{{{{…}}}}}}는 지원하지 않음 — 이스케이프가 없으니 {{{{name}}}}으로 충분 ({line}번째 줄)"
            )
        marked = _SIGIL_KIND.get(sigil)
        kind = marked or "var"
        name = "" if kind == "comment" else (_js_trim(raw[1:]) if marked else raw)
        if kind != "comment" and not _NAME.match(name):
            raise RenderError(f"render: 잘못된 이름 '{{{{{raw}}}}}' ({line}번째 줄)")

        # 섹션 · 주석 태그 하나만 있는 줄은 줄째 지움
        text_end = start
        if kind != "var":
            line_start = tpl.rfind("\n", 0, start) + 1
            newline = tpl.find("\n", end)
            line_end = len(tpl) if newline < 0 else newline
            if (
                line_start >= i
                and _BLANK_BEFORE.match(tpl[line_start:start])
                and _BLANK_AFTER.match(tpl[end:line_end])
            ):
                text_end = line_start
                end = len(tpl) if newline < 0 else newline + 1
        push_text(tpl[i:text_end])
        i = end

        if kind == "comment":
            continue
        if kind == "var":
            out.append(_Var(name, line))
        elif kind in ("section", "inverted"):
            if name == ".":
                raise RenderError(f"render: 섹션 이름으로 '.'은 쓸 수 없음 ({line}번째 줄)")
            node = _Section(name, kind == "inverted", line)
            out.append(node)
            opened.append(node)
            out = node.children
        else:
            if not opened:
                raise RenderError(f"render: 열린 섹션 없이 {{{{/{name}}}}} ({line}번째 줄)")
            top = opened.pop()
            if top.name != name:
                mark = "^" if top.inverted else "#"
                raise RenderError(
                    f"render: {{{{/{name}}}}}가 열린 섹션 {{{{{mark}{top.name}}}}}({top.line}번째 줄)와 다름 ({line}번째 줄)"
                )
            out = opened[-1].children if opened else root
    if opened:
        unclosed = opened[-1]
        mark = "^" if unclosed.inverted else "#"
        raise RenderError(f"render: 닫히지 않은 섹션 {{{{{mark}{unclosed.name}}}}} ({unclosed.line}번째 줄)")
    return root


_MISSING = object()


def _get(scope: Any, key: str) -> Any:
    """JS hasKey + 읽기 — dict의 키, 배열의 length · 숫자 칸만"""
    if isinstance(scope, dict):
        return scope.get(key, _MISSING)
    if isinstance(scope, list | tuple):
        if key == "length":
            return len(scope)
        if key.isascii() and key.isdigit() and int(key) < len(scope):
            return scope[int(key)]
    return _MISSING


def _lookup(name: str, stack: list[Any], line: int) -> Any:
    """안쪽 범위부터. 첫 마디를 찾은 범위에서만 나머지 마디를 따라감"""
    if name == ".":
        return stack[-1]
    segments = name.split(".")
    for scope in reversed(stack):
        value = _get(scope, segments[0])
        if value is _MISSING:
            continue
        for segment in segments[1:]:
            value = _get(value, segment)
            if value is _MISSING:
                raise RenderError(f"render: 모르는 변수 {{{{{name}}}}} — '{segment}' 없음 ({line}번째 줄)")
        return value
    raise RenderError(f"render: 모르는 변수 {{{{{name}}}}} ({line}번째 줄)")


def _to_text(value: Any, name: str, line: int) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        if isinstance(value, float) and not math.isfinite(value):
            raise RenderError(f"render: {{{{{name}}}}} 값이 유한한 수가 아님 ({line}번째 줄)")
        return js_number_to_string(value)
    if value is None:
        raise RenderError(
            f"render: {{{{{name}}}}} 값이 null — 섹션({{{{#…}}}}/{{{{^…}}}})으로 감싸 주세요 ({line}번째 줄)"
        )
    if isinstance(value, list | tuple):
        raise RenderError(
            f"render: {{{{{name}}}}}는 배열 — {{{{#{name}}}}}…{{{{/{name}}}}}로 반복해 주세요 ({line}번째 줄)"
        )
    kind = "object" if isinstance(value, dict) else type(value).__name__
    raise RenderError(f"render: {{{{{name}}}}} 값을 글자로 넣을 수 없음({kind}) ({line}번째 줄)")


def _truthy(value: Any) -> bool:
    """JS Boolean() — 빈 배열만 따로(길이), 빈 객체는 참"""
    if isinstance(value, list | tuple):
        return len(value) > 0
    if isinstance(value, dict):
        return True
    if isinstance(value, float) and math.isnan(value):
        return False
    return bool(value)


def _emit(nodes: list[Any], stack: list[Any], out: list[str]) -> None:
    for node in nodes:
        if isinstance(node, _Text):
            out.append(node.s)
        elif isinstance(node, _Var):
            out.append(_to_text(_lookup(node.name, stack, node.line), node.name, node.line))
        else:
            value = _lookup(node.name, stack, node.line)
            if node.inverted:
                if not _truthy(value):
                    _emit(node.children, stack, out)
            elif isinstance(value, list | tuple):
                for item in value:
                    _emit(node.children, [*stack, item], out)
            elif _truthy(value):
                _emit(node.children, [*stack, value], out)


def render(template: str, variables: dict[str, Any]) -> str:
    if not isinstance(variables, dict):
        raise RenderError("render: vars는 객체여야 함")
    out: list[str] = []
    _emit(_parse(template), [variables], out)
    return "".join(out)


def template_paths(template: str) -> list[tuple[str, frozenset[tuple[str, bool]]]]:
    """(쓰는 이름, 그 자리를 감싼 구간들의 (이름, 뒤집힘)) — 구간 안에서만 있는 변수를 밖에서 쓰는지 가릴 때 ('.' 제외)"""
    found: list[tuple[str, frozenset[tuple[str, bool]]]] = []

    def walk(nodes: list[Any], inside: frozenset[tuple[str, bool]]) -> None:
        for node in nodes:
            if isinstance(node, _Text):
                continue
            if node.name != ".":
                found.append((node.name, inside))
            if isinstance(node, _Section):
                walk(node.children, inside | {(node.name, node.inverted)})

    walk(_parse(template), frozenset())
    return found


def template_vars(template: str) -> list[str]:
    """템플릿이 쓰는 이름 목록 (처음 나온 순서, '.' 제외)"""
    seen: list[str] = []

    def walk(nodes: list[Any]) -> None:
        for node in nodes:
            if isinstance(node, _Text):
                continue
            if node.name != "." and node.name not in seen:
                seen.append(node.name)
            if isinstance(node, _Section):
                walk(node.children)

    walk(_parse(template))
    return seen
