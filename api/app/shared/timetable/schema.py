"""본 레포 supabase/functions/_shared/timetable/schema.ts의 서버판 — 시간표 사진 읽기 출력 스키마 (바뀌면 id를 .v2로)

기준 스키마 — API에는 ai/schema.to_api_schema로 바꿔 보내고, 돌아온 답은 이 전체로 다시 검증.
TimetableRow = {title, weekdays(월요일부터), start "HH:MM", end "HH:MM", place | None}
TimetableExtract = {rows, confidence: HIGH | MEDIUM | LOW}
"""

from typing import Any

TIMETABLE_WEEKDAYS = ["월", "화", "수", "목", "금", "토", "일"]

_TIME = r"^([01]\d|2[0-3]):[0-5]\d$"

TIMETABLE_SCHEMA_ID = "timetable-extract.v1"

TIMETABLE_SCHEMA: dict[str, Any] = {
    "$id": TIMETABLE_SCHEMA_ID,
    "title": "TimetableExtract",
    "type": "object",
    "properties": {
        "rows": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "weekdays": {
                        "type": "array",
                        "items": {"type": "string", "enum": [*TIMETABLE_WEEKDAYS]},
                    },
                    "start": {"type": "string", "pattern": _TIME},
                    "end": {"type": "string", "pattern": _TIME},
                    "place": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                },
                "required": ["title", "weekdays", "start", "end", "place"],
                "additionalProperties": False,
            },
        },
        "confidence": {"type": "string", "enum": ["HIGH", "MEDIUM", "LOW"]},
    },
    "required": ["rows", "confidence"],
    "additionalProperties": False,
}
