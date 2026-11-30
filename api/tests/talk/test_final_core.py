"""final_core · structured_v1 — 대조 자료(test_parity.py) 밖의 확인: 스키마 열거값이 모델 스키마(extract.v2)와 같음"""

from typing import Any

from app.ai.schema import load_schema
from app.talk import structured_v1


def _enums(node: Any, out: list[list[Any]]) -> list[list[Any]]:
    if isinstance(node, dict):
        if isinstance(node.get("enum"), list):
            out.append(node["enum"])
        for value in node.values():
            _enums(value, out)
    elif isinstance(node, list):
        for value in node:
            _enums(value, out)
    return out


def test_열거값은_extract_v2와_같음() -> None:
    found = _enums(load_schema("extract.v2"), [])
    for values in (
        structured_v1.HABITS,
        structured_v1.MOODS,
        structured_v1.EFFECTS,
        structured_v1.BEHAVIOR_KINDS,
    ):
        assert values in found
