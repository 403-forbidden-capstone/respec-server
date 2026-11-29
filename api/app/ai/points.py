"""지점 설정 — 본 레포 `_shared/prompts/index.ts` POINTS의 서버판 (tests/ai/test_parity.py가 TS 값과 대조)

지점: T1 대화 답 · T2F 빠른 추출 · T2 대화 끝 추출 · T3 이유 태그 · T4 일기(대화 없는 날) · T5 하루 일기 · E4 추천 비서.
시간 제한 · 헤징 · 대체 모델 · 비용 상한은 여기가 아니라 core/safety/config.py (값 한 곳).
"""

from dataclasses import dataclass
from typing import Literal

Effort = Literal["low", "medium", "high", "xhigh", "max"]
POINT_IDS = ("T1", "T2F", "T2", "T3", "T4", "T5", "E4")  # ai_calls.point (DB check 제약에 있는 이름)


@dataclass(frozen=True)
class Point:
    prompt_id: str  # 이 지점에 쓸 수 있는 프롬프트 id (파일 이름 앞부분)
    schema: str  # schemas/<id>.json
    effort: Effort
    max_tokens: int
    adaptive_thinking: bool  # Claude 전용 칸 — Gemini는 effort로만 조절
    cache_system: bool = True


POINTS: dict[str, Point] = {
    "T1": Point("T1", "t1-reply.v1", "low", 2048, False),
    "T2F": Point("T2F", "extract-fast.v5", "low", 4096, True),
    "T2": Point("T2", "extract.v2", "medium", 4096, False),
    "T3": Point("T3", "t3-reason.v1", "low", 1024, False),
    "T4": Point("T4", "t4-diary.v1", "medium", 4096, False),
    "T5": Point("T5", "t4-diary.v1", "low", 1024, False),
    "E4": Point("ASSIST_E4", "assist-e4.v1", "medium", 8000, False),
}
