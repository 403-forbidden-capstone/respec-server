"""서버 AI 프롬프트 판 바꾸기 SQL 만들기 (완결점 L4) — DB에는 아무것도 안 함, SQL을 찍기만

  cd api
  uv run python ../dev/prompt_pin.py --main-repo <본 레포 클론> --point T1 --name T1.v1.8 [--ref origin/main]
  uv run python ../dev/prompt_pin.py --point T1 --reset            # 이미지에 든 판으로 되돌림

본 레포에서 그 커밋의 파일을 읽어 서버와 같은 검사(지점 · 스키마 · 템플릿 변수)를 하고, 커밋과 sha256을 담은 SQL을 냄.
찍힌 SQL을 Supabase SQL 편집기에서 실행하면 서버가 약 1분 안에 읽음. 확인: `/ops/summary`의 llm_gateway.prompts.
커밋은 GitHub에 올라가 있어야 함(서버가 raw.githubusercontent.com에서 받음).
"""

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "api"))

from app.ai.points import POINT_IDS  # noqa: E402
from app.ai.prompt_store import PROMPT_DIR, SETTING_KEY, PromptError, check_prompt, parse_pins  # noqa: E402


def git(repo: Path, *args: str) -> bytes:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True)
    if done.returncode != 0:
        sys.exit(f"git {args[0]} 실패: {done.stderr.decode('utf-8', 'replace').strip()}")
    return done.stdout


# 0줄이면 본 레포 마이그레이션이 아직 안 들어간 것 — 조용히 지나가지 않게 바뀐 줄을 보여 줌
_RETURNING = (
    "returning key, value;  -- 한 줄이 안 나오면 본 레포 마이그레이션(ai_prompt_active 키)이 아직 없음"
)


def reset_sql(point: str) -> str:
    return (
        f"-- {point}: 이미지에 든 판으로\n"
        "update public.server_settings\n"
        f"   set value = case when value = '' then '' else coalesce(nullif((value::jsonb - '{point}')::text, '{{}}'), '') end\n"
        f" where key = '{SETTING_KEY}'\n"
        f"{_RETURNING}"
    )


def pin_sql(point: str, pin: dict) -> str:
    patch = json.dumps({point: pin}, ensure_ascii=True, separators=(",", ":"))
    return (
        f"-- {point}: {pin['name']} (다른 지점의 값은 그대로)\n"
        "update public.server_settings\n"
        f"   set value = (coalesce(nullif(value, ''), '{{}}')::jsonb || '{patch}'::jsonb)::text\n"
        f" where key = '{SETTING_KEY}'\n"
        f"{_RETURNING}"
    )


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--point", required=True, choices=POINT_IDS)
    parser.add_argument("--reset", action="store_true")
    parser.add_argument("--main-repo", type=Path)
    parser.add_argument("--name", help="판 이름 (파일 이름에서 .md를 뺀 것)")
    parser.add_argument("--ref", default="origin/main", help="커밋 · 브랜치 (기본 origin/main)")
    args = parser.parse_args()
    if args.reset:
        print(reset_sql(args.point))
        return
    if not args.main_repo or not args.name:
        parser.error("--main-repo 와 --name 이 필요함 (되돌리기는 --reset)")
    commit = git(args.main_repo, "rev-parse", "--verify", f"{args.ref}^{{commit}}").decode().strip()
    content = git(args.main_repo, "show", f"{commit}:{PROMPT_DIR}/{args.name}.md")
    pin = {"name": args.name, "commit": commit, "sha256": hashlib.sha256(content).hexdigest()}
    pins, errors = parse_pins(json.dumps({args.point: pin}))
    try:
        if errors:
            raise PromptError(errors[args.point])
        check_prompt(args.point, pins[args.point], content)
    except PromptError as exc:
        sys.exit(f"서버가 받지 않는 판: {exc.code}")
    if not git(args.main_repo, "branch", "-r", "--contains", commit).strip():
        print("-- 주의: 이 커밋은 원격 브랜치에 없음. GitHub에 올린 뒤 실행할 것")
    print(pin_sql(args.point, pin))


if __name__ == "__main__":
    main()
