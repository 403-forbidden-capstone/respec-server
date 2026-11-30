"""본 레포 Edge 시험에서 받아 적은 입력 · 결과(dev/ai_parity/record.mjs)를 Python 함수에 넣어 대조

fixtures/<모듈>.json.gz가 있는 모듈마다 시험 하나. TS 모듈 → Python 모듈은 module_path 규칙, 함수 이름은 snake_case.
옮기지 않는 함수는 SKIP에 까닭과 함께 적음. 인자 순서 · 개수는 TS와 같아야 함(객체 인자는 dict 하나).
"""

import asyncio
import gzip
import importlib
import inspect
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from app.core.errors import AppError
from app.shared import js

FIXTURES = Path(__file__).parent / "fixtures"
# "모듈:함수" → 대조하지 않는 까닭 (지금 시각 · 난수에 기대는 것 등)
SKIP: dict[str, str] = {}


def _relink_saved_alarms(args: list[Any]) -> None:
    """Edge 시험은 앞 호출이 돌려준 상태를 그대로 넘김 — 새 일정을 저장한 처리 결과의 알람은 state.alarms와 같은 객체라
    뒤의 고침이 같이 바뀜(structuredClone도 공유를 지킴). JSON으로 받아 적으면 사라지는 이 공유를 되살림."""
    state = args[0]
    by_ref = {a["ref"]: a for a in state["alarms"]}
    for event in state["events"]:
        if any(line.startswith("일정 저장: ") for line in event["applied"]):
            event["alarms"] = [by_ref[a["ref"]] if by_ref.get(a["ref"]) == a else a for a in event["alarms"]]


# "모듈:함수" → 부르기 전에 인자를 손보는 함수 (받아 적을 때 잃는 것을 되살릴 때만)
RESTORE = {"ai/turn-core:applyCardAction": _relink_saved_alarms}


def module_path(ts: str) -> str:
    """ai/turn-core → app.talk.turn_core · briefing-run → app.shared.briefing_run · timetable/extract → app.shared.timetable.extract"""
    parts = [p.replace("-", "_").replace(".", "_") for p in ts.split("/")]
    if parts[0] == "ai":
        return ".".join(["app.talk", *parts[1:]])
    return ".".join(["app.shared", *parts])


def snake(name: str) -> str:
    if name.isupper():
        return name
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", name).lower()


def decode(value: Any) -> Any:
    if isinstance(value, list):
        return [decode(v) for v in value]
    if not isinstance(value, dict):
        return value
    if "$u" in value:
        return None
    if "$num" in value:
        return float(value["$num"].replace("Infinity", "inf"))
    if "$date" in value:
        return None if value["$date"] is None else js.parse_iso(value["$date"])
    if "$map" in value:
        return {decode(k): decode(v) for k, v in value["$map"]}
    if "$set" in value:
        return {decode(v) for v in value["$set"]}
    return {k: decode(v) for k, v in value.items()}


def matches(expected: Any, actual: Any, path: str = "$") -> str | None:
    """다르면 첫 다른 곳, 같으면 None. dict 칸은 있고 없음까지 같아야 함(JSON 응답이 달라지므로)"""
    if isinstance(expected, dict) and "$u" in expected:
        return None if actual is None else f"{path}: undefined 자리에 {actual!r}"
    if isinstance(expected, dict) and "$date" in expected:
        got = js.to_iso(actual) if isinstance(actual, datetime) else actual
        return None if got == expected["$date"] else f"{path}: 날짜 {expected['$date']} ≠ {got!r}"
    if isinstance(expected, dict) and "$map" in expected:
        if not isinstance(actual, dict):
            return f"{path}: Map 자리에 {type(actual).__name__}"
        return matches(expected["$map"], [[k, v] for k, v in actual.items()], path)
    if isinstance(expected, dict) and "$set" in expected:
        if not isinstance(actual, set | frozenset | list | tuple):
            return f"{path}: Set 자리에 {type(actual).__name__}"
        return matches(sorted(expected["$set"], key=repr), sorted(actual, key=repr), path)
    if isinstance(expected, dict) and "$num" in expected:
        return (
            None
            if isinstance(actual, float) and repr(actual) == repr(decode(expected))
            else f"{path}: {expected}"
        )
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return f"{path}: 객체 자리에 {actual!r}"[:300]
        if set(expected) != set(actual):
            return f"{path}: 칸이 다름 — 빠짐 {sorted(set(expected) - set(actual))} · 더 있음 {sorted(set(actual) - set(expected))}"
        return next(filter(None, (matches(v, actual[k], f"{path}.{k}") for k, v in expected.items())), None)
    if isinstance(expected, list):
        if not isinstance(actual, list | tuple) or len(actual) != len(expected):
            return f"{path}: 목록 {expected!r} ≠ {actual!r}"[:300]
        return next(
            filter(
                None,
                (
                    matches(e, a, f"{path}[{i}]")
                    for i, (e, a) in enumerate(zip(expected, actual, strict=True))
                ),
            ),
            None,
        )
    if isinstance(expected, bool) or isinstance(actual, bool) or expected is None or actual is None:
        return (
            None
            if expected is actual or (type(expected) is type(actual) and expected == actual)
            else f"{path}: {expected!r} ≠ {actual!r}"
        )
    if isinstance(expected, int | float):
        return (
            None
            if isinstance(actual, int | float) and abs(expected - actual) < 1e-9
            else f"{path}: {expected!r} ≠ {actual!r}"
        )
    return None if expected == actual else f"{path}: {expected!r} ≠ {actual!r}"[:400]


def run_case(fn: Any, case: dict[str, Any], restore: Any = None) -> str | None:
    raw = list(case["args"])
    while raw and isinstance(raw[-1], dict) and "$u" in raw[-1]:
        raw.pop()  # 끝의 undefined는 기본값을 쓰게
    args = [decode(a) for a in raw]
    if restore is not None:
        restore(args)
    try:
        result = fn(*args)
        if inspect.iscoroutine(result):
            result = asyncio.run(result)
    except AppError as error:
        want = case.get("error")
        if want is None:
            return f"오류가 남: {error.code} {error.message}"
        if want.get("code") not in (None, error.code) or want["message"] != error.message:
            return f"오류가 다름: {want.get('code')} {want['message']!r} ≠ {error.code} {error.message!r}"
        return None
    except Exception as error:  # noqa: BLE001 — 대조 결과로 보여 줌
        want = case.get("error")
        if want is None:
            return f"예외 {type(error).__name__}: {error}"[:300]
        return (
            None
            if want["message"] == str(error)
            else f"예외 문구가 다름: {want['message']!r} ≠ {str(error)!r}"
        )
    if "error" in case:
        return f"오류가 나야 함: {case['error']['message']}"
    problem = matches(case["result"], result)
    if problem:
        return problem
    if "args_after" in case:
        return matches(case["args_after"][: len(args)], args, "$args_after")
    return None


@pytest.mark.parametrize("path", sorted(FIXTURES.glob("*.json.gz")), ids=lambda p: p.name.split(".json")[0])
def test_Edge와_같은_결과(path: Path) -> None:
    data = json.loads(gzip.decompress(path.read_bytes()))
    module = importlib.import_module(module_path(data["module"]))
    missing = sorted(
        {
            c["fn"]
            for c in data["cases"]
            if not hasattr(module, snake(c["fn"])) and f"{data['module']}:{c['fn']}" not in SKIP
        }
    )
    assert not missing, f"{module.__name__}에 없는 함수: {missing}"
    problems: list[str] = []
    failed = 0
    for case in data["cases"]:
        if f"{data['module']}:{case['fn']}" in SKIP:
            continue
        restore = RESTORE.get(f"{data['module']}:{case['fn']}")
        problem = run_case(getattr(module, snake(case["fn"])), case, restore)
        if problem:
            failed += 1
            if sum(p.startswith(case["fn"] + " ") for p in problems) < 3:
                problems.append(
                    f"{case['fn']} args={json.dumps(case['args'], ensure_ascii=False)[:500]}\n    {problem}"
                )
    assert not failed, f"{failed}/{len(data['cases'])}건 다름:\n" + "\n".join(problems[:15])
