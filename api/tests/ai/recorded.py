"""본 레포 시험의 녹화 응답(fixtures/responses.json)을 읽는 도우미

T2 녹화는 앞 판(extract.v1) 응답이라, 본 레포 llm.test.ts처럼 extract.v2가 더한 칸을 API 대신 값("" · 0)으로 붙여서 씀.
"""

import copy
import json
from pathlib import Path
from typing import Any

RESPONSES = json.loads((Path(__file__).parent / "fixtures" / "responses.json").read_text(encoding="utf-8"))

_MOOD = {"mood": [], "valence": None, "causes": [], "source": "stated"}
_V3_SENTINEL: dict[str, Any] = {
    "behavior": [],
    "alarm_feedback": [],
    "day_review": {"events": [], "memorable": ""},
    "mood_condition": {**_MOOD, "fatigue": 0, "stress": 0},
    "habit_signals": [],
    "goals_routine": {"goals": [], "wanted_routine": ""},
}
_V3_EMPTY: dict[str, Any] = {
    "behavior": [],
    "alarm_feedback": [],
    "day_review": {"events": [], "memorable": None},
    "mood_condition": {**_MOOD, "fatigue": None, "stress": None},
    "habit_signals": [],
    "goals_routine": {"goals": [], "wanted_routine": None},
}


def recorded_answer(point: str) -> tuple[Any, Any]:
    """(모델이 낸 JSON, 해석 뒤 기대값)"""
    recorded = RESPONSES[point]
    text = next(b for b in recorded["response"]["content"] if b["type"] == "text")["text"]
    raw, expect = json.loads(text), copy.deepcopy(recorded["expect"])
    if point == "T2":
        for todo in raw["todos"]:
            todo["appointment_title"] = ""
        for todo in expect["todos"]:
            todo["appointment_title"] = None
        raw.update(copy.deepcopy(_V3_SENTINEL))
        expect.update(copy.deepcopy(_V3_EMPTY))
    return raw, expect
