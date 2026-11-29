"""격리 스택 안 Edge 함수 **사본**(dev/.stack/supabase/functions)의 Expo 주소를 가짜 서버로 바꿈 (계약 시험 전용).

본 레포 코드는 안 건드림 — `local_stack.py prepare`가 복사한 사본만 고침(prepare를 다시 하면 되돌아가므로 그 뒤엔 다시 실행).
Edge 함수는 도커 안에서 돌아서 호스트의 가짜 서버는 host.docker.internal로 접근함. 여러 번 실행해도 같음.
순수 준비시간 시험의 켜기 값(비밀 아님)도 사본의 functions/.env에 같이 씀.
  python dev/contract/patch_edge_expo.py"""

from __future__ import annotations

from pathlib import Path

from harness import USERS

FUNCTIONS = Path(__file__).resolve().parent.parent / ".stack" / "supabase" / "functions"
STACK_PUSH = FUNCTIONS / "_shared" / "push.ts"
# 사본의 functions/.env — `functions serve`가 알아서 읽음. 비밀값 없음: 순수 준비시간의 기록 보정을 시험 계정 A만 켬(서버 쪽은 harness · serve_server)
FLAGS = (
    f"PURE_PREP_APPLY_ENABLED=1\nPURE_PREP_HISTORY_ENABLED=1\nPURE_PREP_ALLOWED_USER_IDS={USERS['A'][0]}\n"
)
REAL = "https://exp.host"
FAKE = "http://host.docker.internal:28999"


def main() -> int:
    if not STACK_PUSH.is_file():
        print(f"사본이 없음: {STACK_PUSH} — local_stack.py prepare 먼저")
        return 1
    (FUNCTIONS / ".env").write_text(FLAGS, encoding="utf-8", newline="\n")
    print("사본 functions/.env에 시험용 켜기 값을 씀 (이미 띄운 functions serve는 다시 띄울 것)")
    text = STACK_PUSH.read_text(encoding="utf-8")
    if REAL in text:
        STACK_PUSH.write_text(text.replace(REAL, FAKE), encoding="utf-8", newline="\n")
        print("사본 push.ts의 Expo 주소를 가짜 서버로 바꿈")
    elif FAKE in text:
        print("이미 바뀌어 있음")
    else:
        print("Expo 주소를 못 찾음 — 본 레포 push.ts가 바뀌었는지 확인")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
