"""장애 연습 (이 PC의 격리 스택만) — api 폴더에서 `uv run python ../dev/load/drill.py <명령>` (환경은 README.md, 먼저 load.py prepare)

modes     가짜 카카오 · 푸시 · DB 중계를 장애 상태로 바꾸고, 앱이 부르는 요청 몇 개의 상태 · 오류 코드 · 걸린 시간을 표로
          상태마다 api를 다시 띄워 차단기를 비우고, 정상 요청 하나로 로그인 열쇠를 받아 둔 뒤 장애를 걺
failover  api 컨테이너를 멈췄다 다시 켜서 DB의 자동 넘김(server_health)이 down · up으로 바뀌기까지 잰 시간
"""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path

import httpx
import load

API_CONTAINER = load.CONTAINERS[0]
NORMAL = {
    "kakao": {"delay": 0.15, "status": 200},
    "expo": {"delay": 0.2, "status": 200},
    "db": {"delay": 0.0, "down": False},
}
SCENARIOS: list[tuple[str, dict]] = [
    ("평소", {}),
    ("DB 느림 +1초", {"db": {"delay": 1.0}}),
    ("DB 느림 +4초", {"db": {"delay": 4.0}}),
    ("DB 끊김", {"db": {"down": True}}),
    ("카카오 500", {"kakao": {"status": 500}}),
    ("카카오 느림 6초", {"kakao": {"delay": 6.0}}),
    ("푸시 500", {"expo": {"status": 500}}),
    ("푸시 느림 8초", {"expo": {"delay": 8.0}}),
]
ACTIONS = ("place_search", "suggest", "commit", "edit", "notify")


def set_mode(mode: dict) -> None:
    httpx.post(f"{load.FAKE}/__mode", json={**NORMAL}, timeout=10, trust_env=False).raise_for_status()
    if mode:
        httpx.post(f"{load.FAKE}/__mode", json=mode, timeout=10, trust_env=False).raise_for_status()


def wait_healthy() -> None:
    for _ in range(60):
        try:
            if httpx.get(f"{load.API}/health", timeout=3, trust_env=False).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(1)
    raise SystemExit("api가 안 뜸")


def require_relay() -> None:
    """api가 DB 중계를 거치는지 — 직결(부하 시험 설정)이면 DB 장애가 안 걸려 정상 표가 나오므로 멈춤"""
    set_mode({"db": {"down": True}})
    subprocess.run(["docker", "restart", API_CONTAINER], capture_output=True, check=True)
    wait_healthy()
    status = httpx.get(f"{load.API}/health/deep", timeout=20, trust_env=False).status_code
    set_mode({})
    if status == 200:
        raise SystemExit(
            "api가 DB 중계를 거치지 않음 — LOAD_SUPABASE_PORT 없이 컨테이너를 --force-recreate로 다시 띄움"
        )


def describe(status: int, payload: dict) -> str:
    if status == 0:
        return str(payload.get("exc"))
    if status >= 400:
        return f"{status} {(payload.get('error') or {}).get('code', '')}"
    if "sent" in payload:
        return f"{status} sent={payload['sent']} failed={payload['failed']}{' ' + payload['reason'] if payload.get('reason') else ''}"
    travel = payload.get("travel") or {}
    note = travel.get("source") or ",".join(
        str(w.get("code", w)) if isinstance(w, dict) else str(w) for w in payload.get("warnings") or []
    )
    return f"{status} {note}".strip()


async def modes(rounds: int) -> None:
    anon, _ = load.keys()
    me, friend = load.user_id(0), load.user_id(1)
    load.sql(
        f"delete from public.friends where requester_id in ('{me}', '{friend}') or addressee_id in ('{me}', '{friend}');"
        f"insert into public.friends (requester_id, addressee_id, status, requested_at) values ('{me}', '{friend}', 'PENDING', now());"
    )
    require_relay()
    lines = ["| 장애 상태 | 동작 | 결과 (건수) | 가장 긴 시간 ms |", "|---|---|---|---:|"]
    for name, mode in SCENARIOS:
        set_mode({})
        subprocess.run(["docker", "restart", API_CONTAINER], capture_output=True, check=True)
        wait_healthy()
        async with httpx.AsyncClient(timeout=35, trust_env=False) as http:
            user = load.VirtualUser(http, load.tokens_for(1)[0], anon)
            for action in ("commit", "place_search"):
                await user.send(action)  # 열쇠 받기 · 고칠 일정 하나
            set_mode(mode)
            extra = []
            for path in ("/health", "/health/deep"):
                try:
                    extra.append(f"{path} {(await http.get(load.API + path, timeout=15)).status_code}")
                except httpx.HTTPError as exc:
                    extra.append(f"{path} {type(exc).__name__}")
            lines.append(f"| {name} | 상태 확인 | {' · '.join(extra)} | |")
            for action in ACTIONS:
                seen: dict[str, int] = {}
                worst = 0.0
                for _ in range(rounds):
                    if action == "notify":
                        fn, body = "notify", {"kind": "FRIEND_REQUEST", "targetUserId": friend}
                    else:
                        _, fn, body = user.request(action)
                    started = time.perf_counter()
                    try:
                        response = await http.post(f"{load.API}/fn/{fn}", json=body, headers=user.headers)
                        status, payload = response.status_code, response.json()
                    except (httpx.HTTPError, ValueError) as exc:
                        status, payload = 0, {"exc": type(exc).__name__}
                    worst = max(worst, (time.perf_counter() - started) * 1000)
                    if action == "commit" and status == 200:
                        user.mine.append(payload["appointment_id"])
                    key = describe(status, payload)
                    seen[key] = seen.get(key, 0) + 1
                lines.append(
                    f"| {name} | {action} | {' / '.join(f'{k} ({v})' for k, v in seen.items())} | {worst:.0f} |"
                )
        print("\n".join(lines[-len(ACTIONS) - 1 :]), flush=True)
    set_mode({})
    out = Path(load.HERE.parent / ".stack" / "drill-modes.md")
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"저장: {out}")


def health() -> tuple[str, str]:
    state, recent = load.sql(
        "select state || ';' || recent from public.server_health where target = 'api'"
    ).split(";")
    return state, recent


def routes_of(uid: str) -> str:
    claims = json.dumps({"sub": uid, "role": "authenticated"})
    return load.sql(
        f"begin; set local role authenticated; set local request.jwt.claims = '{claims}';"
        "select string_agg(name || '=' || mode, ' ' order by name) from public.get_server_routes() where name in ('alarm-commit', 'alarm-suggest', 'place-search'); commit;"
    )


def until(target: str, started: float, limit: int = 900) -> float:
    last = ""
    while time.monotonic() - started < limit:
        state, recent = health()
        if recent != last:
            print(f"  +{time.monotonic() - started:5.0f}초  state={state} 최근={recent}", flush=True)
            last = recent
        if state == target:
            return time.monotonic() - started
        time.sleep(5)
    raise SystemExit(f"{limit}초 안에 {target}이 안 됨")


def failover() -> None:
    uid = load.user_id(0)
    probe = f"http://host.docker.internal:{load.API.rsplit(':', 1)[1]}/health"
    print(
        "pg_cron:",
        load.sql(
            "select string_agg(jobname, ', ' order by jobname) from cron.job where jobname like 'server%'"
        ),
    )
    load.sql(
        "update public.server_routes set mode = 'server' where kind = 'function' and name in ('alarm-commit', 'alarm-suggest', 'place-search');"
        f"update public.server_health set enabled = true, state = 'up', recent = '', probe_id = null, probe_url = '{probe}' where target = 'api';"
    )
    try:
        wait_healthy()
        print("시작:", routes_of(uid))
        time.sleep(130)  # 정상 관찰 두 번
        print("정상 관찰:", health())
        subprocess.run(["docker", "stop", API_CONTAINER], capture_output=True, check=True)
        stopped = time.monotonic()
        print("api 멈춤")
        down = until("down", stopped)
        print(f"down 판정까지 {down:.0f}초 / 앱이 받는 길: {routes_of(uid)}")
        time.sleep(max(0, 200 - (time.monotonic() - stopped)))  # 3분 넘게 멈춰 둠
        subprocess.run(["docker", "start", API_CONTAINER], capture_output=True, check=True)
        started = time.monotonic()
        print(f"api 켬 (멈춘 시간 {started - stopped:.0f}초)")
        up = until("up", started)
        print(f"up 복귀까지 {up:.0f}초 / 앱이 받는 길: {routes_of(uid)}")
        print(
            load.sql(
                "select at, from_state, to_state, recent from public.server_health_events order by at desc limit 2"
            )
        )
    finally:
        subprocess.run(["docker", "start", API_CONTAINER], capture_output=True)
        load.sql(
            "update public.server_routes set mode = 'edge' where kind = 'function';"
            "update public.server_health set enabled = false, state = 'up', recent = '', probe_id = null, probe_url = null where target = 'api';"
        )


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("command", choices=["modes", "failover"])
    ap.add_argument("--rounds", type=int, default=6)
    args = ap.parse_args()
    load.require_local()
    if args.command == "modes":
        asyncio.run(modes(args.rounds))
    else:
        failover()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
