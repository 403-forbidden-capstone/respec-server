"""격리 스택 안 Edge 함수 **사본**(dev/.stack/supabase/functions)의 모델 주소를 가짜 모델 서버로 바꾸고 시험용 AI 값을 넣음 (계약 시험 전용).

본 레포 코드는 안 건드림 — `local_stack.py prepare`가 복사한 사본만 고침(prepare를 다시 하면 되돌아가므로 그 뒤엔 다시 실행).
patch_edge_expo.py 뒤에 실행할 것(그 스크립트가 functions/.env를 새로 씀 — 이 스크립트는 있는 줄을 두고 AI 값만 바꿈).
바꾼 뒤 시험 파일이 아닌 사본 코드에 진짜 모델 주소가 남아 있으면 실패. 키는 가짜 값만.
  python dev/contract/patch_edge_ai.py [--profile default|nokey|quota-tpm|quota-rpd]"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import ai_settings as cfg

FUNCTIONS = Path(__file__).resolve().parent.parent / ".stack" / "supabase" / "functions"
FAKE = f"http://host.docker.internal:{cfg.FAKE_MODEL_PORT}"
GOOGLE = "https://generativelanguage.googleapis.com"
PATCHES = [
    ("_shared/ai/gemini.ts", f"{GOOGLE}/v1beta/models", f"{FAKE}/gemini/v1beta/models"),
    ("_shared/ai/tts.ts", f"{GOOGLE}/v1beta/interactions", f"{FAKE}/gemini/v1beta/interactions"),
    ("_shared/ai/live-token.ts", f"{GOOGLE}/v1beta/auth_tokens", f"{FAKE}/gemini/v1beta/auth_tokens"),
    # Claude는 SDK(npm:@anthropic-ai/sdk)가 부름 — 사본의 클라이언트 생성에 baseURL만 더함
    (
        "_shared/ai/anthropic.ts",
        "new Anthropic({ apiKey, maxRetries: 0 })",
        f"new Anthropic({{ apiKey, maxRetries: 0, baseURL: '{FAKE}/anthropic' }})",
    ),
]
REAL_HOSTS = ("generativelanguage.googleapis.com", "api.anthropic.com")


def leftovers() -> list[str]:
    """시험 파일이 아닌 .ts에서 진짜 모델 주소를 부르는 줄 (주석 줄은 뺌)"""
    found = []
    for path in sorted(FUNCTIONS.rglob("*.ts")):
        if path.name.endswith(".test.ts"):
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            code = line.split("//", 1)[0] if line.lstrip().startswith("//") else line
            if any(f"https://{host}" in code for host in REAL_HOSTS):
                found.append(f"{path.relative_to(FUNCTIONS).as_posix()}:{number}")
    return found


def write_env(profile: str) -> None:
    path = FUNCTIONS / ".env"
    old = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    kept = [line for line in old if line.split("=", 1)[0].strip() not in cfg.MANAGED]
    added = [f"{key}={value}" for key, value in cfg.profile_env(profile).items()]
    path.write_text("\n".join(kept + added) + "\n", encoding="utf-8", newline="\n")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--profile", default="default", choices=cfg.PROFILES)
    args = ap.parse_args()
    if not (FUNCTIONS / "_shared" / "ai" / "gemini.ts").is_file():
        print(f"사본이 없음: {FUNCTIONS} — local_stack.py prepare 먼저")
        return 1
    for name, real, fake in PATCHES:
        path = FUNCTIONS / name
        text = path.read_text(encoding="utf-8")
        if fake in text:
            print(f"{name}: 이미 바뀌어 있음")
        elif text.count(real) == 1:
            path.write_text(text.replace(real, fake), encoding="utf-8", newline="\n")
            print(f"{name}: 가짜 모델 서버로 바꿈")
        else:
            print(f"{name}: 바꿀 자리를 못 찾음 — 본 레포 코드가 바뀌었는지 확인")
            return 1
    remaining = leftovers()
    if remaining:
        print("진짜 모델 주소가 남아 있음 (시험을 돌리지 말 것):", ", ".join(remaining))
        return 1
    write_env(args.profile)
    print(f"사본 functions/.env에 AI 시험 값(프로필 {args.profile}, 가짜 키)을 씀 — 띄워 둔 functions serve는 다시 띄울 것")
    return 0


if __name__ == "__main__":
    sys.exit(main())
