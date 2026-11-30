"""AI 계약 시험의 공통 값 — 가짜 모델 서버 포트 · 가짜 키 · 프로필별 환경 값 (Edge 사본 functions/.env와 서버 실행기가 같은 값을 씀)

프로필:
  default    키 있음 · 사용량 관문(AI_LIMIT_*) 끔 — 관문은 프로세스 메모리에 쌓여 경우 순서에 따라 결과가 달라지므로
  nokey      Gemini · Anthropic 키 없음
  quota-tpm  AI_LIMIT_TPM=1 — 앞선 호출 수와 상관없이 늘 1분 토큰 상한에 막힘
  quota-rpd  AI_LIMIT_RPD=1 — 두 번 이상 부를 턴(글: 추출 + 답)은 늘 하루 상한에 막힘
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import local_stack as ls  # noqa: E402

FAKE_MODEL_PORT = ls.SERVER_PORT + 998  # 가짜 Expo(+999) 옆
GEMINI_KEY = "contract-fake-gemini-key"  # 시험 전용 가짜 값 (진짜 키를 쓰지 않음)
ANTHROPIC_KEY = "contract-fake-anthropic-key"
LOG_IO_USER = "a0000000-0000-4000-8000-00000000000a"  # harness.USERS["A"] — ai_calls.io까지 견줌

PROFILES = ("default", "nokey", "quota-tpm", "quota-rpd")
# 이 시험이 정하는 이름 — 프로필을 넣을 때 전부 지운 뒤 아래 값만 다시 넣음
MANAGED = (
    "GEMINI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_TEXT_MODEL",
    "GEMINI_FALLBACK_MODEL",
    "ANTHROPIC_MODEL",
    "AI_LIMIT_RPM",
    "AI_LIMIT_TPM",
    "AI_LIMIT_RPD",
    "AI_LIMIT_CONCURRENCY",
    "AI_PARALLEL_PREVIEW",
    "AI_LOG_IO_USER_IDS",
    "CONTRACT_AI_PROFILE",
)


def profile_env(profile: str) -> dict[str, str]:
    if profile not in PROFILES:
        raise ValueError(f"모르는 프로필: {profile} ({' · '.join(PROFILES)})")
    env = {
        "CONTRACT_AI_PROFILE": profile,
        "AI_LIMIT_RPM": "0",
        "AI_LIMIT_TPM": "0",
        "AI_LIMIT_RPD": "0",
        "AI_LIMIT_CONCURRENCY": "0",
        "AI_LOG_IO_USER_IDS": LOG_IO_USER,
    }
    if profile != "nokey":
        env["GEMINI_API_KEY"] = GEMINI_KEY
        env["ANTHROPIC_API_KEY"] = ANTHROPIC_KEY
    if profile == "quota-tpm":
        env["AI_LIMIT_TPM"] = "1"
    if profile == "quota-rpd":
        env["AI_LIMIT_RPD"] = "1"
    return env
