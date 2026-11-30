"""원본: 본 레포 supabase/functions/_shared/ai/structured.v1.ts — 공개 JSON 계약 structured.v1
(conversation_sessions.extracted_data의 모양, 다른 담당자가 읽는 계약).

모델에 보내는 스키마가 아니라 저장 직전 검사용이라 app/ai/schemas에 두지 않음. final_core.apply_final의 결과와 같은 모양.
칸을 바꾸면 판(structured.v2)을 올리고 본 레포 원본 · 문서도 같이 고침.
"""

from typing import Any

from ..ai.schema import validate
from .types import REASON_TAGS

# 본 레포 ai/schemas/extract.v2.ts의 값 (tests/talk/test_final_core.py가 app/ai/schemas/extract.v2.json과 대조)
HABITS = [
    "late_bedtime",
    "phone_in_bed",
    "snooze_repeat",
    "skip_breakfast",
    "slow_prep",
    "forgot_item",
    "late_departure",
    "irregular_wake",
    "other",
]
MOODS = ["good", "calm", "tired", "stressed", "anxious", "sad", "angry", "mixed"]
EFFECTS = ["helpful", "too_weak", "too_strong", "missed", "annoying_sound", "wrong_time"]
BEHAVIOR_KINDS = [
    "SLEEP",
    "WAKE",
    "ALARM_RING",
    "SNOOZE",
    "PREP_START",
    "PREP_DURATION",
    "PREP_OVER",
    "DEPART",
    "ARRIVE",
    "LATE",
]


def _n(s: dict[str, Any]) -> dict[str, Any]:
    return {"anyOf": [s, {"type": "null"}]}


_str: dict[str, Any] = {"type": "string"}
_int: dict[str, Any] = {"type": "integer"}
_bool: dict[str, Any] = {"type": "boolean"}
_DATE = {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"}
_TIME = {"type": "string", "pattern": r"^([01]\d|2[0-3]):[0-5]\d$"}
_ISO = {
    "type": "string",
    "pattern": r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:\d{2})$",
}
_SOURCE = {"enum": ["stated", "confirmed", "inferred"]}
_CONFIRM = {"enum": ["saved", "declined", "needs_confirm"]}
_CAUSE = {"enum": [t.lower() for t in REASON_TAGS]}


def _obj(properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def _arr(items: dict[str, Any]) -> dict[str, Any]:
    return {"type": "array", "items": items}


_any: dict[str, Any] = {}  # 모델 출력(extract.v2)에서 그대로 옮긴 칸 — 모양은 extract.v2가 이미 검사함

STRUCTURED_V1: dict[str, Any] = _obj(
    {
        "schema_version": {"enum": ["structured.v1"]},
        "session": _obj(
            {
                "session_id": _str,
                "reference_date": _DATE,
                "session_type": {"enum": ["night", "morning", "anytime"]},
                "input_modes": _arr({"enum": ["text", "voice"]}),
                "started_at": _str,
                "ended_at": _str,
                "extracted_at": _str,
                "extractor": _obj({"prompt": _str, "schema": {"enum": ["extract.v2"]}}),
            }
        ),
        "day_review": _obj(
            {
                "events": _arr(
                    _obj({"text": _str, "time": _n(_TIME), "important": _bool, "source": _SOURCE})
                ),
                "memorable": _n(_str),
            }
        ),
        "mood_condition": _obj(
            {
                "mood": _arr({"enum": list(MOODS)}),
                "valence": _n({"type": "integer", "minimum": -2, "maximum": 2}),
                "valence_source": {"enum": ["inferred"]},
                "fatigue": _n({"type": "integer", "minimum": 1, "maximum": 5}),
                "stress": _n({"type": "integer", "minimum": 1, "maximum": 5}),
                "causes": _arr(_str),
                "condition_note": _n(_str),
                "source": _SOURCE,
            }
        ),
        "habit_signals": _arr(
            _obj(
                {
                    "habit": {"enum": list(HABITS)},
                    "note": _str,
                    "date": _n(_DATE),
                    "recurring": _bool,
                    "source": _SOURCE,
                }
            )
        ),
        "goals_routine": _obj(
            {
                "goals": _arr(_obj({"habit": {"enum": list(HABITS)}, "goal_text": _str, "source": _SOURCE})),
                "wanted_routine": _n(_str),
                "suggestion_response": {"type": "null"},
            }
        ),
        "behavior": _arr(
            _obj(
                {
                    "id": {"type": "string", "pattern": r"^b\d+$"},
                    "kind": {"enum": [k.lower() for k in BEHAVIOR_KINDS]},
                    "date": _n(_DATE),
                    "time": _n(_TIME),
                    "at": _n(_ISO),
                    "minutes": _n(_int),
                    "appointment": _n(
                        _obj(
                            {
                                "appointment_id": _n(_str),
                                "title": _n(_str),
                                "link": {"enum": ["linked", "unlinked"]},
                            }
                        )
                    ),
                    "reasons": _arr(_CAUSE),
                    "source": _SOURCE,
                    "status": {"enum": ["recorded", "needs_confirm"]},
                    "issue": _n({"enum": ["no_date", "uncertain", "conflict", "unlinked"]}),
                    "note": _n(_str),
                }
            )
        ),
        "sleep_wake": _arr(
            _obj(
                {
                    "date": _DATE,
                    "sleep_at": _n(_ISO),
                    "wake_at": _n(_ISO),
                    "alarm_rang_at": _n(_ISO),
                    "wake_delay_minutes": _n(_int),
                    "wake_delay_basis": _n(
                        {"enum": ["stated_minutes", "stated_alarm_time", "scheduled_wake_alarm"]}
                    ),
                    "overslept": _n(_bool),
                    "sleep_satisfaction": _n(_int),
                    "planned_sleep_at": _n(_ISO),
                    "source": _SOURCE,
                    "behavior_refs": _arr(_str),
                }
            )
        ),
        "schedule_outcomes": _arr(
            _obj(
                {
                    "date": _n(_DATE),
                    "appointment_id": _n(_str),
                    "appointment_title": _n(_str),
                    "link": {"enum": ["linked", "unlinked"]},
                    "is_late": _n(_bool),
                    "late_minutes": _n(_int),
                    "causes": _arr(_CAUSE),
                    "departed_at": _n(_ISO),
                    "arrived_at": _n(_ISO),
                    "source": _SOURCE,
                    "status": {"enum": ["recorded", "needs_confirm"]},
                    "behavior_refs": _arr(_str),
                }
            )
        ),
        "alarm_feedback": _arr(
            _obj(
                {
                    "effect": {"enum": list(EFFECTS)},
                    "alarm_type": _n(_str),
                    "date": _n(_DATE),
                    "note": _n(_str),
                    "db_feedback_type": _n(_str),
                    "source": _SOURCE,
                }
            )
        ),
        "appointments": _arr(
            _obj(
                {
                    "title": _str,
                    "date": _n(_DATE),
                    "time": _n(_TIME),
                    "place": _n(_str),
                    "importance": _n(_str),
                    "transport": _n(_str),
                    "repeat": _n(_str),
                    "status": _CONFIRM,
                    "card_id": _n(_str),
                    "appointment_id": _n(_str),
                    "unclear": _n(_str),
                    "source": _SOURCE,
                }
            )
        ),
        "todos": _arr(
            _obj(
                {
                    "title": _str,
                    "type": {"enum": ["TASK", "ITEM"]},
                    "due_date": _n(_DATE),
                    "appointment_id": _n(_str),
                    "appointment_title": _n(_str),
                    "source": _SOURCE,
                    "stored": _n({"enum": ["inserted", "duplicate", "failed"]}),
                }
            )
        ),
        "alarm_changes": _arr(_any),
        "prep_adjustment": _any,
        "other": _obj(
            {
                "importance_updates": _arr(_any),
                "fact_feedback": _arr(_any),
                "reason_tags": _arr(_any),
                "safety_flag": _bool,
            }
        ),
        "pending": _arr(_obj({"section": _str, "ref": _str, "reason": _str, "text": _str})),
        "storage": _arr(
            _obj(
                {
                    "table": {"enum": ["todos", "daily_records"]},
                    "key": _str,
                    "column": _n(_str),
                    "result": {
                        "enum": [
                            "inserted",
                            "duplicate",
                            "written",
                            "kept_existing",
                            "failed",
                            "skipped_out_of_range",
                        ]
                    },
                }
            )
        ),
    }
)


def structured_problems(value: Any) -> list[str]:
    """저장 직전 검사 — 맞지 않으면 문제 목록 (코드 버그라 저장 단계를 실패로 남김)"""
    return validate(STRUCTURED_V1, value)
