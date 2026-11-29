"""본 레포 `supabase/functions/_shared/ai/schema.ts`의 서버판 — 구조화 출력용 스키마 변형 · 응답 되돌리기 · 검증

기준 스키마(schemas/<id>.json)를 API에 보낼 때는 못 받는 키워드(pattern · maximum …)를 빼고 description 힌트로 옮김.
null 허용 칸이 API 상한(union 16)을 넘으면 대신 값(sentinel: "" · "NULL" · 0)으로 보내고 응답에서 null로 되돌림.
모델 출력은 믿지 않는 입력이라 검증은 늘 기준 스키마 전체로 함 (오류 문구는 TS와 같음 — tests/ai/test_parity.py).
Edge의 optional 모드 · restoreNulls는 지점이 안 쓰는 비교용이라 안 옮김.
"""

import json
import math
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from ..shared.js import js_json, js_number_to_string

SCHEMA_DIR = Path(__file__).parent / "schemas"
API_FORMATS = frozenset(
    ["date-time", "time", "date", "duration", "email", "hostname", "uri", "ipv4", "ipv6", "uuid"]
)
API_UNION_LIMIT = 16
API_OPTIONAL_LIMIT = 24

_KEEP = frozenset(
    {
        "type",
        "enum",
        "const",
        "description",
        "title",
        "properties",
        "required",
        "additionalProperties",
        "items",
        "anyOf",
        "allOf",
        "oneOf",
        "$ref",
        "$defs",
        "definitions",
        "format",
        "minItems",
    }
)
_DROP_SILENT = frozenset(["$id", "$schema", "$comment"])


@dataclass(frozen=True)
class ApiSchema:
    schema: dict[str, Any]
    mode: str  # union | sentinel
    stats: dict[str, int]


@lru_cache(maxsize=16)
def load_schema(schema_id: str) -> dict[str, Any]:
    if not re.fullmatch(r"[a-z0-9-]+\.v[0-9]+", schema_id):
        raise ValueError(f"스키마 이름이 틀림: {schema_id}")
    return json.loads((SCHEMA_DIR / f"{schema_id}.json").read_text(encoding="utf-8"))


@lru_cache(maxsize=16)
def api_schema_of(schema_id: str) -> ApiSchema:
    return to_api_schema(load_schema(schema_id))


# ---------------------------------------------------------------------------
# API용 변형
# ---------------------------------------------------------------------------


def to_api_schema(schema: dict[str, Any]) -> ApiSchema:
    """union이 상한 안이면 그대로(union), 넘으면 null 허용 칸을 대신 값으로(sentinel)"""
    as_union = _walk(schema, "union")
    stats = api_stats(as_union)
    if stats["unions"] <= API_UNION_LIMIT:
        return ApiSchema(as_union, "union", stats)
    as_sentinel = _walk(schema, "sentinel")
    return ApiSchema(as_sentinel, "sentinel", api_stats(as_sentinel))


def api_stats(schema: Any) -> dict[str, int]:
    stats = {"unions": 0, "optional": 0, "objects": 0, "properties": 0}

    def visit(node: Any) -> None:
        if not isinstance(node, dict):
            return
        if (isinstance(node.get("anyOf"), list) and len(node["anyOf"]) > 1) or (
            isinstance(node.get("type"), list) and len(node["type"]) > 1
        ):
            stats["unions"] += 1
        properties = node.get("properties")
        if isinstance(properties, dict):
            required = node.get("required") if isinstance(node.get("required"), list) else []
            stats["objects"] += 1
            stats["properties"] += len(properties)
            stats["optional"] += sum(1 for name in properties if name not in required)
            for sub in properties.values():
                visit(sub)
        for key in ("anyOf", "allOf"):
            if isinstance(node.get(key), list):
                for sub in node[key]:
                    visit(sub)
        if node.get("items"):
            visit(node["items"])
        if isinstance(node.get("$defs"), dict):
            for sub in node["$defs"].values():
                visit(sub)

    visit(schema)
    return stats


def api_limit_problems(schema: Any) -> list[str]:
    stats = api_stats(schema)
    out = []
    if stats["unions"] > API_UNION_LIMIT:
        out.append(f"union 칸 {stats['unions']}개 > API 상한 {API_UNION_LIMIT}")
    if stats["optional"] > API_OPTIONAL_LIMIT:
        out.append(f"선택 칸 {stats['optional']}개 > API 상한 {API_OPTIONAL_LIMIT}")
    return out


def _is_null_schema(node: Any) -> bool:
    return (
        isinstance(node, dict)
        and node.get("type") == "null"
        and all(k in ("type", "description") for k in node)
    )


def _non_null_branch(node: dict[str, Any]) -> dict[str, Any] | None:
    """anyOf [X, null] 또는 type [T, "null"] 이면 null 아닌 쪽"""
    any_of = node.get("anyOf")
    if isinstance(any_of, list) and len(any_of) == 2:
        index = next((i for i, s in enumerate(any_of) if _is_null_schema(s)), -1)
        if index < 0:
            return None
        other = any_of[1 - index]
        if not isinstance(other, dict):
            return None
        outer = {k: v for k, v in node.items() if k != "anyOf"}
        merged = {**other, **outer}
        notes = [d for d in (outer.get("description"), other.get("description")) if isinstance(d, str) and d]
        if notes:
            merged["description"] = "\n\n".join(notes)
        return merged
    types = node.get("type")
    if isinstance(types, list) and len(types) == 2 and "null" in types:
        out = {**node, "type": next((t for t in types if t != "null"), None)}
        if isinstance(out.get("enum"), list):
            out["enum"] = [v for v in out["enum"] if v is not None]
        return out
    return None


def _primitive_type_of(values: list[Any]) -> str | None:
    def kind(v: Any) -> str:
        if v is None:
            return "null"
        if isinstance(v, bool):
            return "boolean"
        if isinstance(v, int) or (isinstance(v, float) and v.is_integer()):
            return "integer"
        if isinstance(v, float):
            return "number"
        return "string" if isinstance(v, str) else "object"

    kinds = {kind(v) for v in values}
    if len(kinds) != 1:
        return None
    found = kinds.pop()
    return found if found in ("string", "integer", "number", "boolean") else None


@dataclass(frozen=True)
class Sentinel:
    value: str | int
    note: str


def sentinel_for(raw: Any) -> Sentinel | None:
    """기준 스키마의 null 허용 칸 하나에 쓸 대신 값 — 보낼 때와 되돌릴 때가 같은 함수를 씀"""
    if not isinstance(raw, dict):
        return None
    branch = _non_null_branch(raw)
    if branch is None:
        return None
    declared = branch.get("type")
    enum = branch.get("enum")
    kind = (
        declared
        if isinstance(declared, str)
        else (_primitive_type_of(enum) if isinstance(enum, list) else None)
    )
    if isinstance(enum, list):
        if kind != "string":
            return None
        value = "__NULL__" if "NULL" in enum else "NULL"
        return Sentinel(value, f'"{value}" = null (해당 없음 · 말하지 않음)')
    if kind == "string" and "const" not in branch:
        return Sentinel("", '빈 문자열 "" = null (해당 없음 · 말하지 않음)')
    minimum = branch.get("minimum")
    if kind in ("integer", "number") and _is_number(minimum) and minimum > 0:
        return Sentinel(0, "0 = null (해당 없음 · 말하지 않음)")
    return None


def _walk(node: Any, mode: str) -> dict[str, Any]:
    if not isinstance(node, dict):
        return {}  # true/false 스키마 — API가 못 받음
    out: dict[str, Any] = {}
    hint: dict[str, Any] = {}
    types = node.get("type")
    is_object = (
        types == "object"
        or (isinstance(types, list) and "object" in types)
        or isinstance(node.get("properties"), dict)
    )

    for key, value in node.items():
        if key in _DROP_SILENT:
            continue
        if key not in _KEEP:
            hint[key] = value
            continue
        if key == "properties":
            if not isinstance(value, dict):
                continue
            members: dict[str, Any] = {}
            for name, sub in value.items():
                walked = _walk(sub, mode)
                if mode == "sentinel":
                    sentinel = sentinel_for(sub)
                    branch = _non_null_branch(walked) if sentinel else None
                    if sentinel and branch is not None:
                        if isinstance(branch.get("enum"), list):
                            branch["enum"] = [*branch["enum"], sentinel.value]
                        notes = [branch["description"] if isinstance(branch.get("description"), str) else ""]
                        # "" 대신 값은 format(date …)과 같이 못 냄 → 힌트로 옮김
                        if sentinel.value == "" and isinstance(branch.get("format"), str):
                            notes.append(f"{{format: {js_json(branch['format'])}}}")
                            del branch["format"]
                        notes.append(sentinel.note)
                        branch["description"] = "\n\n".join(n for n in notes if n)
                        walked = branch
                members[name] = walked
            out[key] = members
        elif key in ("$defs", "definitions"):
            if isinstance(value, dict):
                out[key] = {name: _walk(sub, mode) for name, sub in value.items()}
        elif key == "items":
            if isinstance(value, list):
                hint[key] = value  # 옛 튜플 문법
            else:
                out[key] = _walk(value, mode)
        elif key in ("anyOf", "allOf", "oneOf"):
            if isinstance(value, list):
                out["anyOf" if key == "oneOf" else key] = [_walk(sub, mode) for sub in value]
        elif key == "additionalProperties":
            continue  # 객체에서는 아래에서 false로 강제
        elif key == "format":
            if isinstance(value, str) and value in API_FORMATS:
                out["format"] = value
            else:
                hint[key] = value
        elif key == "minItems":
            if value in (0, 1) and not isinstance(value, bool):
                out["minItems"] = value
            else:
                hint[key] = value
        else:
            out[key] = json.loads(json.dumps(value))

    if is_object:
        out["additionalProperties"] = False
    if "type" not in out and not out.get("anyOf") and not out.get("allOf") and not out.get("$ref"):
        values = (
            out["enum"] if isinstance(out.get("enum"), list) else ([out["const"]] if "const" in out else None)
        )
        inferred = _primitive_type_of(values) if values is not None else None
        if inferred:
            out["type"] = inferred
    if hint:
        text = "{" + ", ".join(f"{k}: {js_json(v)}" for k, v in hint.items()) + "}"
        description = out.get("description")
        out["description"] = (
            f"{description}\n\n{text}" if isinstance(description, str) and description else text
        )
    return out


# ---------------------------------------------------------------------------
# API 출력 → 기준 모양
# ---------------------------------------------------------------------------

_NULL_WORDS = frozenset(["null", "없음", "해당없음", "말하지않음"])


def _is_null_text(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    text = re.sub(r"\s+", "", value).lower()
    return text == "" or text in _NULL_WORDS


def from_api_output(schema_id: str, data: Any) -> Any:
    if api_schema_of(schema_id).mode != "sentinel":
        return data
    return decode_sentinels(load_schema(schema_id), data)


def decode_sentinels(schema: dict[str, Any], data: Any) -> Any:
    return _decode(schema, data, schema)


def _resolve_pointer(root: Any, ref: str) -> Any:
    if ref == "#":
        return root
    if not ref.startswith("#/"):
        return None
    current = root
    for raw in ref[2:].split("/"):
        key = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(current, list):
            if not key.isdigit() or int(key) >= len(current):
                return None
            current = current[int(key)]
        elif isinstance(current, dict) and key in current:
            current = current[key]
        else:
            return None
    return current


def _deref(node: Any, root: Any) -> Any:
    for _ in range(32):
        if not (isinstance(node, dict) and isinstance(node.get("$ref"), str)):
            break
        target = _resolve_pointer(root, node["$ref"])
        if target is None:
            break
        node = target
    return node


def _pick_branch(node: dict[str, Any], data: Any, root: Any) -> dict[str, Any] | None:
    any_of = node.get("anyOf")
    if not isinstance(any_of, list):
        return None
    for raw in any_of:
        branch = _deref(raw, root)
        if not isinstance(branch, dict):
            continue
        if isinstance(data, list):
            fits = branch.get("type") == "array" or "items" in branch
        else:
            fits = branch.get("type") == "object" or isinstance(branch.get("properties"), dict)
        if fits:
            return branch
    return None


def _decode(node: Any, data: Any, root: Any) -> Any:
    node = _deref(node, root)
    if not isinstance(node, dict) or not isinstance(data, dict | list):
        return data
    branch = _pick_branch(node, data, root)
    if branch is not None:
        return _decode(branch, data, root)
    if isinstance(data, list):
        items = node.get("items")
        return [_decode(items, x, root) for x in data] if isinstance(items, dict) else data
    properties = node.get("properties")
    if not isinstance(properties, dict):
        return data
    out: dict[str, Any] = {}
    for key, value in data.items():
        sub = properties.get(key)
        sentinel = None if sub is None else sentinel_for(sub)
        if sentinel and (_same(value, sentinel.value) or (sentinel.value == "" and _is_null_text(value))):
            out[key] = None
        else:
            out[key] = value if sub is None else _decode(sub, value, root)
    return out


# ---------------------------------------------------------------------------
# 검증 (기준 스키마 전체) — "경로: 문구"
# ---------------------------------------------------------------------------

_ANNOTATION = frozenset(["$id", "$schema", "$comment", "title", "description", "default", "examples"])
_CHECKED = frozenset(
    {
        "type",
        "properties",
        "required",
        "additionalProperties",
        "items",
        "enum",
        "anyOf",
        "pattern",
        "minimum",
        "maximum",
        "maxLength",
    }
)
_TYPE_NAMES = frozenset(["string", "number", "integer", "boolean", "null", "array", "object"])


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def _same(a: Any, b: Any) -> bool:
    """JS === 와 deepEqual — 불리언과 수는 다름, 1 == 1.0"""
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b, strict=True))
    if type(a) in (int, float) and type(b) in (int, float):
        return a == b
    return type(a) is type(b) and a == b


@lru_cache(maxsize=64)
def _pattern(source: str) -> re.Pattern[str]:
    # JS 정규식(u): \d \w는 ASCII, $는 글의 끝(파이썬의 $는 끝 줄바꿈 앞도 맞음 → \Z)
    converted = re.sub(r"(?<!\\)\$(?![^\[]*\])", r"\\Z", source)
    return re.compile(converted, re.ASCII)


def _verify_schema(node: Any, at: str) -> None:
    """모르는 키워드 · 틀린 모양은 코드 버그라 던짐"""
    where = at or "(root)"
    if not isinstance(node, dict):
        raise ValueError(f"스키마 {where}: 객체여야 함 (true/false 스키마는 지원 안 함)")
    for key, value in node.items():
        if key in _ANNOTATION:
            continue
        if key not in _CHECKED:
            raise ValueError(
                f"스키마 {where}: 지원 안 하는 키워드 '{key}' (validate가 지원하는 것만 쓸 수 있음)"
            )
        if key == "type":
            names = value if isinstance(value, list) else [value]
            if not names or not all(isinstance(t, str) and t in _TYPE_NAMES for t in names):
                raise ValueError(f"스키마 {where}: type이 틀림")
        elif key == "properties":
            if not isinstance(value, dict):
                raise ValueError(f"스키마 {where}: properties는 객체")
            for name, sub in value.items():
                _verify_schema(sub, f"{at}/properties/{name}")
        elif key == "required":
            if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
                raise ValueError(f"스키마 {where}: required는 글자 목록")
        elif key == "additionalProperties":
            if not isinstance(value, bool):
                raise ValueError(f"스키마 {where}: additionalProperties는 true · false만 지원")
        elif key == "items":
            _verify_schema(value, f"{at}/items")
        elif key in ("enum", "anyOf"):
            if not isinstance(value, list) or not value:
                raise ValueError(f"스키마 {where}: {key}는 비지 않은 목록")
            if key == "anyOf":
                for i, sub in enumerate(value):
                    _verify_schema(sub, f"{at}/anyOf/{i}")
        elif key == "pattern":
            if not isinstance(value, str):
                raise ValueError(f"스키마 {where}: pattern은 글자")
            _pattern(value)
        elif not _is_number(value):
            raise ValueError(f"스키마 {where}: {key}는 수")


def _is_type(name: str, data: Any) -> bool:
    if name == "string":
        return isinstance(data, str)
    if name == "number":
        return _is_number(data)
    if name == "integer":
        return _is_number(data) and float(data).is_integer()
    if name == "boolean":
        return isinstance(data, bool)
    if name == "null":
        return data is None
    if name == "array":
        return isinstance(data, list)
    return name == "object" and isinstance(data, dict)


def _pointer(path: str, key: str | int) -> str:
    return f"{path}/{str(key).replace('~', '~0').replace('/', '~1')}"


def _check(node: dict[str, Any], data: Any, path: str, out: list[str]) -> None:
    where = path or "(root)"

    def push(message: str) -> None:
        line = f"{where}: {message}"
        if line not in out:
            out.append(line)

    if "type" in node:
        names = node["type"] if isinstance(node["type"], list) else [node["type"]]
        if not any(_is_type(t, data) for t in names):
            push(f"must be {','.join(names)}")
    enum = node.get("enum")
    if isinstance(enum, list) and not any(_same(v, data) for v in enum):
        push(f"must be equal to one of the allowed values ({'|'.join(js_json(v) for v in enum)})")
    any_of = node.get("anyOf")
    if isinstance(any_of, list):
        passed = False
        branch_errors: list[str] = []
        for branch in any_of:
            sub: list[str] = []
            _check(branch, data, path, sub)
            if not sub:
                passed = True
                break
            branch_errors.extend(sub)
        if not passed:
            for error in branch_errors:
                if error not in out:
                    out.append(error)
            push("must match a schema in anyOf")
    if _is_number(data):
        if "maximum" in node and data > node["maximum"]:
            push(f"must be <= {js_number_to_string(node['maximum'])}")
        if "minimum" in node and data < node["minimum"]:
            push(f"must be >= {js_number_to_string(node['minimum'])}")
    if isinstance(data, str):
        if "maxLength" in node and len(data) > node["maxLength"]:
            push(f"must NOT have more than {js_number_to_string(node['maxLength'])} characters")
        if "pattern" in node and not _pattern(node["pattern"]).search(data):
            push(f'must match pattern "{node["pattern"]}"')
    if isinstance(data, list):
        items = node.get("items")
        if isinstance(items, dict):
            for i, value in enumerate(data):
                _check(items, value, _pointer(path, i), out)
    elif isinstance(data, dict):
        properties = node.get("properties") if isinstance(node.get("properties"), dict) else {}
        for name in node.get("required") or []:
            if name not in data:
                push(f"must have required property '{name}'")
        if node.get("additionalProperties") is False:
            for key in data:
                if key not in properties:
                    push(f"must NOT have additional properties '{key}'")
        for name, sub in properties.items():
            if name in data:
                _check(sub, data[name], _pointer(path, name), out)


def validate(schema: dict[str, Any], data: Any) -> list[str]:
    """오류 줄 목록 (비면 통과). 스키마가 지원 밖 키워드를 쓰면 ValueError"""
    _verify_schema(schema, "")
    errors: list[str] = []
    _check(schema, data, "", errors)
    return errors
