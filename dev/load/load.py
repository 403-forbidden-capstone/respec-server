"""부하 시험 (이 PC의 격리 스택만) — 가상 사용자가 앱처럼 장소 검색 · 미리보기 · 저장 · 수정 · 삭제 · 반복 만들기를 보내고,
컨테이너 메모리 · CPU를 재서 단계별 표와 그래프를 만듦. api 폴더에서 `uv run python ../dev/load/load.py <명령>` (순서 · 환경은 README.md)

  prepare  시험 계정 · 프로필 · 반복 일정 · 미확인 알람 시드, 예약 작업 3개를 server 모드로, dev/.stack/load.env 씀
  smoke    동작 하나씩 한 번 보내 상태를 확인
  run      단계별 동시 사용자 (--stages 10,30,60) + 마지막에 한 사람 몰아 보내기(분당 한도 확인). 결과 JSON
  report   결과 JSON → 표(markdown) · 그래프(SVG)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

import httpx
import jwt

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE.parent / "contract")]
import fx  # noqa: E402  (계약 시험의 시작 상태 SQL 도우미)
import local_stack as ls  # noqa: E402

API = os.environ.get("LOAD_API_URL", "http://127.0.0.1:28300")
FAKE = os.environ.get("LOAD_FAKE_URL", "http://127.0.0.1:28399")
DB = os.environ.get("LOAD_DB_CONTAINER", "supabase_db_respec-server-dev")
CONTAINERS = ("respec-server-load-api-1", "respec-server-load-scheduler-1")
PASSWORD = "load-local-only-password"
FALLBACK_WARNINGS = ("KAKAO_FAILED", "KAKAO_PARTIAL")
HOME = {"name": "집", "lat": 37.5547, "lng": 126.9707}
PLACES = [
    {"name": "세종대", "lat": 37.5509, "lng": 127.0736},
    {"name": "강남역", "lat": 37.4979, "lng": 127.0276},
    {"name": "홍대입구", "lat": 37.5572, "lng": 126.9245},
]
# 동작과 비중 — 일정 하나를 만들 때 장소 검색 → 미리보기 → 저장, 가끔 고치기 · 지우기라는 앱 흐름을 보고 정한 가정 (실측 비율 아님)
MIX = {
    "place_search": 30,
    "place_reverse": 5,
    "suggest": 30,
    "commit": 12,
    "edit": 12,
    "delete": 3,
    "roll": 8,
}


def require_local() -> None:
    """시험 토큰 · 부하가 이 PC 밖으로 나가지 않게 — 주소를 환경 변수로 바꿔도 로컬만"""
    for name, url in (("LOAD_API_URL", API), ("LOAD_FAKE_URL", FAKE)):
        parsed = urlparse(url)
        if parsed.scheme != "http" or parsed.hostname not in ls.LOCAL_HOSTS:
            raise SystemExit(f"{name}은 이 PC 주소(http://127.0.0.1:포트)만 받음: {url}")


def degraded(payload: dict) -> str:
    """200이지만 카카오 값을 못 받아 대신한 응답이면 그 이름, 아니면 빈 문자열"""
    source = (payload.get("travel") or {}).get("source")
    if source in ("CACHED", "ESTIMATE"):
        return source
    codes = [w.get("code") for w in payload.get("warnings") or [] if isinstance(w, dict)]
    return next((c for c in codes if c in FALLBACK_WARNINGS), "")


def user_id(i: int) -> str:
    return f"10adc0de-0000-4000-8000-{i:012x}"


def keys() -> tuple[str, str]:
    status = ls._status()
    return (
        status.get("PUBLISHABLE_KEY") or status["ANON_KEY"],
        status.get("SECRET_KEY") or status["SERVICE_ROLE_KEY"],
    )


def sql(statement: str) -> str:
    done = subprocess.run(
        ["docker", "exec", "-i", DB, "psql", "-U", "postgres", "-d", "postgres", "-v", "ON_ERROR_STOP=1", "-At", "-q", "-f", "-"],
        input=statement, capture_output=True, text=True, encoding="utf-8",
    )  # fmt: skip
    if done.returncode:
        raise SystemExit(f"SQL 실패: {done.stderr.strip()[:500]}")
    return done.stdout.strip()


# ---------- prepare ----------
def prepare(users: int) -> None:
    # 마이그레이션 기본값은 운영 /health를 1분마다 부름 — 시드보다 먼저 끄고 주소도 비움
    sql("update public.server_health set enabled = false, probe_id = null, probe_url = null;")
    anon, secret = keys()
    base = f"http://127.0.0.1:{ls.API_PORT}/auth/v1"
    admin = {"apikey": secret, "Authorization": f"Bearer {secret}"}
    # 늘 새로 시드 — 지난 시험의 일정 · 확인 기록이 남으면 같은 조건이 아님. 시험 계정만 지움(연결된 행은 같이 지워짐)
    sql("delete from auth.users where email like 'load-%@example.test';")
    with httpx.Client(timeout=30, trust_env=False) as http:
        for i in range(users):
            body = {
                "id": user_id(i),
                "email": f"load-{i}@example.test",
                "password": PASSWORD,
                "email_confirm": True,
            }
            http.post(f"{base}/admin/users", headers=admin, json=body)  # 있으면 422 — 그대로
    statements = []
    for i in range(users):
        uid = user_id(i)
        statements.append(
            "insert into public.profiles (user_id, nickname, timezone, default_buffer_minutes, default_transport, home_name, home_lat, home_lng, default_prepare_minutes, handle) values "
            f"('{uid}', '부하{i}', 'Asia/Seoul', 10, 'TRANSIT', '집', 37.5547, 126.9707, 60, 'load_{i}') on conflict (user_id) do update set nickname = excluded.nickname, default_buffer_minutes = excluded.default_buffer_minutes,"
            " default_transport = excluded.default_transport, home_name = excluded.home_name, home_lat = excluded.home_lat, home_lng = excluded.home_lng,"
            " default_prepare_minutes = excluded.default_prepare_minutes, handle = excluded.handle;\n"
            f"insert into public.push_tokens (user_id, token) values ('{uid}', 'ExponentPushToken[load{i}]') on conflict do nothing;\n"
        )
        if sql(f"select count(*) from public.appointments where creator_id = '{uid}'") == "0":
            # 지난주 반복 일정 하나 (alarm-roll이 다음 회차를 만듦)
            n = 500_000 + i * 10
            when = fx.at(-6, 9 + i % 10)
            statements.append(
                fx.appointment(n, uid, when, rule="FREQ=WEEKLY", series=n)
                + fx.participant(n, n, uid)
                + fx.full_set(n + 1, n, n, uid, when)
            )
    sql("".join(statements))
    missed = "".join(
        fx.alarm(900_000 + i, None, user_id(i), "WAKE", fx.from_now(-32 - i % 20))
        for i in range(0, users, 10)
    )
    sql(missed.replace(");\n", ") on conflict do nothing;\n"))
    sql("update public.server_routes set mode = 'server' where kind = 'job';")
    env = f"SUPABASE_PUBLISHABLE_KEY={anon}\nKAKAO_REST_API_KEY=load-test-fake-key\n"
    (HERE.parent / ".stack" / "load.env").write_text(env, encoding="utf-8", newline="\n")
    print(f"시험 계정 {users}개 · 반복 일정 · 미확인 알람 준비. dev/.stack/load.env 씀(값은 안 찍음)")


# ---------- 가상 사용자 ----------
class VirtualUser:
    def __init__(self, http: httpx.AsyncClient, token: str, anon: str) -> None:
        self.http = http
        self.headers = {"Authorization": f"Bearer {token}", "apikey": anon}
        self.mine: list[str] = []

    def when(self) -> str:
        return fx.at(random.randint(1, 40), random.randint(7, 21), random.randrange(0, 60, 5))

    def plan_body(self) -> dict:
        return {
            "appointment": {
                "appointment_at": self.when(),
                "destination": random.choice(PLACES),
                "importance": "NORMAL",
            },
            "participant": {
                "origin": HOME,
                "transport_type": random.choice(["TRANSIT", "TRANSIT", "WALK", "CAR"]),
            },
        }

    def request(self, action: str) -> tuple[str, str, dict]:
        if action in ("edit", "delete") and not self.mine:
            action = "commit"
        if action == "place_search":
            return (
                action,
                "place-search",
                {"query": random.choice(["세종대", "강남역", "카페", "도서관"]), "lat": 37.55, "lng": 127.07},
            )
        if action == "place_reverse":
            return action, "place-reverse", {"lat": 37.5509, "lng": 127.0736}
        if action in ("suggest", "commit"):
            body = self.plan_body()
            if action == "commit":
                body["appointment"]["title"] = f"수업 {random.randint(1, 999)}"
            return action, f"alarm-{action}", body
        if action == "roll":
            return action, "alarm-roll", {}
        if action == "delete":
            return (
                action,
                "appointment-edit",
                {"action": "DELETE", "appointment_id": self.mine.pop(0), "scope": "this"},
            )
        patch = (
            {"title": f"수정 {random.randint(1, 999)}"}
            if random.random() < 0.5
            else {"appointment_at": self.when()}
        )
        return (
            action,
            "appointment-edit",
            {"action": "UPDATE", "appointment_id": random.choice(self.mine), "scope": "this", "patch": patch},
        )

    async def send(self, action: str) -> list:
        action, fn, body = self.request(action)
        started = time.perf_counter()
        try:
            response = await self.http.post(f"{API}/fn/{fn}", json=body, headers=self.headers)
            status = response.status_code
            payload = response.json() if response.content else {}
        except (httpx.HTTPError, ValueError) as exc:
            return [action, 0, type(exc).__name__, round((time.perf_counter() - started) * 1000, 1)]
        ms = round((time.perf_counter() - started) * 1000, 1)
        code = degraded(payload) if status < 400 else str((payload.get("error") or {}).get("code", ""))
        if action == "commit" and status == 200 and payload.get("appointment_id"):
            self.mine.append(payload["appointment_id"])
        return [action, status, code, ms]


def tokens_for(count: int) -> list[str]:
    """로컬 스택의 서명 열쇠로 시험 계정 토큰을 직접 만듦 — 로컬 GoTrue의 로그인 횟수 제한(5분 30번)에 안 걸리게. 이 열쇠는 이 PC의 격리 스택 것"""
    jwk = json.loads((HERE.parent / ".stack" / "supabase" / "signing_keys.json").read_text(encoding="utf-8"))[
        0
    ]
    key = jwt.algorithms.ECAlgorithm.from_jwk(json.dumps(jwk))
    now = int(time.time())
    base = {
        "iss": f"http://127.0.0.1:{ls.API_PORT}/auth/v1",
        "aud": "authenticated",
        "role": "authenticated",
        "iat": now,
        "exp": now + 3 * 3600,
    }
    return [
        jwt.encode({**base, "sub": user_id(i)}, key, algorithm="ES256", headers={"kid": jwk["kid"]})
        for i in range(count)
    ]


# ---------- 컨테이너 측정 ----------
def mib(text: str) -> float:
    number = float("".join(c for c in text if c.isdigit() or c == "."))
    return number * {"GiB": 1024.0, "MiB": 1.0, "KiB": 1 / 1024}.get(text.strip()[-3:], 1 / 1024 / 1024)


def sample(stop: threading.Event, out: list) -> None:
    fmt = "{{.Name}};{{.MemUsage}};{{.CPUPerc}}"
    while not stop.is_set():
        done = subprocess.run(
            ["docker", "stats", "--no-stream", "--format", fmt, *CONTAINERS], capture_output=True, text=True
        )
        for line in done.stdout.splitlines():
            name, memory, cpu = line.split(";")
            out.append([time.time(), name.split("-")[-2], mib(memory.split("/")[0]), float(cpu.rstrip("%"))])
        stop.wait(2)


def container_state() -> dict:
    state = {}
    for name in CONTAINERS:
        short = name.split("-")[-2]
        inspect = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.OOMKilled}};{{.RestartCount}}", name],
            capture_output=True,
            text=True,
        ).stdout.strip()
        peak = subprocess.run(
            ["docker", "exec", name, "cat", "/sys/fs/cgroup/memory.peak"], capture_output=True, text=True
        ).stdout.strip()
        events = subprocess.run(
            ["docker", "exec", name, "cat", "/sys/fs/cgroup/memory.events"], capture_output=True, text=True
        ).stdout
        oom = dict(line.split() for line in events.splitlines() if line)
        state[short] = {
            "oom_killed": inspect.split(";")[0] == "true",
            "restarts": int(inspect.split(";")[-1] or 0),
            "peak_mib": round(int(peak) / 1048576, 1) if peak.isdigit() else None,
            "oom_kill_events": int(oom.get("oom_kill", 0)),
        }
    return state


async def stage(users: list[VirtualUser], seconds: int, think: tuple[float, float]) -> list:
    results: list = []
    deadline = time.monotonic() + seconds
    names, weights = list(MIX), list(MIX.values())

    async def loop(user: VirtualUser, index: int) -> None:
        await asyncio.sleep(min(10.0, seconds / 4) * index / max(1, len(users)))  # 한꺼번에 시작하지 않음
        while time.monotonic() < deadline:
            results.append(await user.send(random.choices(names, weights)[0]))
            await asyncio.sleep(random.uniform(*think))

    await asyncio.gather(*(loop(u, i) for i, u in enumerate(users)))
    return results


async def run(stages: list[int], seconds: int, think: tuple[float, float], out: Path) -> None:
    anon, _ = keys()
    random.seed(1)
    # 메모리로 죽은 적은 Docker 이벤트를 시험 내내 받아 셈 (다시 뜬 컨테이너는 cgroup 기록이 0부터)
    command = ["docker", "events", "--filter", "event=oom"]
    for name in CONTAINERS:
        command += ["--filter", f"container={name}"]
    watch = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    fakes_before = httpx.get(f"{FAKE}/__mode", trust_env=False).json()["counts"]
    # 분당 한도 확인용 계정 하나를 따로 (마지막 번호)
    tokens = tokens_for(max(stages) + 1)
    limits = httpx.Limits(max_connections=1000, max_keepalive_connections=500)
    report: dict = {
        "started": datetime.now().isoformat(timespec="seconds"),
        "seconds": seconds,
        "think": think,
        "mix": MIX,
        "stages": [],
    }
    samples: list = []
    stop = threading.Event()
    sampler = threading.Thread(target=sample, args=(stop, samples), daemon=True)
    sampler.start()
    async with httpx.AsyncClient(timeout=35, limits=limits, trust_env=False) as http:
        people = [VirtualUser(http, t, anon) for t in tokens]
        for count in stages:
            begin = time.time()
            results = await stage(people[:count], seconds, think)
            window = [s for s in samples if begin <= s[0] <= time.time()]
            peaks = {
                kind: {
                    "mem_mib": max((s[2] for s in window if s[1] == kind), default=0),
                    "cpu": max((s[3] for s in window if s[1] == kind), default=0),
                }
                for kind in ("api", "scheduler")
            }
            report["stages"].append(
                {
                    "users": count,
                    "elapsed": round(time.time() - begin, 1),
                    "peaks": peaks,
                    "state": container_state(),
                    "results": results,
                }
            )
            bad = sum(1 for r in results if r[1] == 0 or r[1] >= 500)
            print(
                f"{count}명: 요청 {len(results)} · 5xx+연결 실패 {bad} · 429 {sum(r[1] == 429 for r in results)} · api {peaks['api']['mem_mib']:.0f}MiB",
                flush=True,
            )
            out.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
            await asyncio.sleep(10)
        greedy = people[-1]
        started = time.time()
        gate = asyncio.Semaphore(10)

        async def hit() -> list:
            async with gate:
                return await greedy.send("place_search")

        burst = await asyncio.gather(*(hit() for _ in range(500)))  # 한꺼번에 담기는 양(300)을 넘겨 막히는지
        report["burst"] = {
            "sent": 500,
            "seconds": round(time.time() - started, 1),
            "ok": sum(r[1] == 200 for r in burst),
            "limited": sum(r[1] == 429 for r in burst),
        }
    stop.set()
    sampler.join(timeout=10)
    report["final_state"] = container_state()
    alive = watch.poll() is None  # 중간에 끊겼으면 0이라고 말할 수 없음
    watch.terminate()
    events = watch.communicate(timeout=30)[0]
    report["oom_events"] = len(events.splitlines()) if alive else None
    after = httpx.get(f"{FAKE}/__mode", trust_env=False).json()["counts"]
    report["fake_counts"] = {k: v - fakes_before.get(k, 0) for k, v in after.items()}  # 이번 실행 몫만
    logs = subprocess.run(
        ["docker", "logs", CONTAINERS[1]], capture_output=True, text=True, encoding="utf-8", errors="replace"
    )
    lines = (logs.stdout + logs.stderr).splitlines()
    report["jobs"] = [line.split(" INFO ")[-1] for line in lines if " job=" in line]
    out.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    print("분당 한도 확인:", report["burst"], "\n끝:", report["final_state"])


# ---------- report ----------
def pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, round(q * len(ordered) + 0.5) - 1))]


def summary(stage_data: dict) -> dict:
    rows = stage_data["results"]
    ms = [r[3] for r in rows]
    bad = sum(1 for r in rows if r[1] == 0 or r[1] >= 500)
    return {
        "users": stage_data["users"], "n": len(rows), "rps": len(rows) / stage_data["elapsed"], "p50": pct(ms, 0.5), "p95": pct(ms, 0.95),
        "bad": bad, "bad_rate": 100 * bad / max(1, len(rows)), "limited": sum(r[1] == 429 for r in rows),
        "degraded": sum(1 for r in rows if 200 <= r[1] < 300 and r[2]),
        "other4xx": sum(400 <= r[1] < 500 and r[1] != 429 for r in rows), "peaks": stage_data["peaks"], "state": stage_data["state"],
    }  # fmt: skip


def svg(stages: list[dict], path: Path) -> None:
    width, height, pad = 760, 520, 56
    plot = (width - 2 * pad) / max(1, len(stages))
    top = max(max(s["p95"] for s in stages), 1) * 1.15
    mem_top = 300.0
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" font-family="sans-serif" font-size="12">',
        f'<rect width="{width}" height="{height}" fill="#ffffff"/>',
        f'<text x="{pad}" y="22" font-size="15" fill="#111">동시 사용자별 응답 시간(ms) — 진한 막대 p95, 연한 막대 p50, 막대 위 오류율</text>',
        f'<text x="{pad}" y="292" font-size="15" fill="#111">api 컨테이너 최대 메모리(MiB, 상한 300) · scheduler(상한 256)</text>',
    ]
    base1, base2 = 250, 480
    for value in (0, 0.5, 1):
        y1, y2 = base1 - 200 * value, base2 - 160 * value
        parts.append(
            f'<line x1="{pad}" x2="{width - pad}" y1="{y1}" y2="{y1}" stroke="#ddd"/><text x="{pad - 8}" y="{y1 + 4}" text-anchor="end" fill="#555">{top * value:.0f}</text>'
        )
        parts.append(
            f'<line x1="{pad}" x2="{width - pad}" y1="{y2}" y2="{y2}" stroke="#ddd"/><text x="{pad - 8}" y="{y2 + 4}" text-anchor="end" fill="#555">{mem_top * value:.0f}</text>'
        )
    for i, s in enumerate(stages):
        x = pad + plot * i + plot / 2
        for key, color, shift in (("p50", "#9cc9c4", -22), ("p95", "#0f766e", 2)):
            h = 200 * s[key] / top
            parts.append(
                f'<rect x="{x + shift}" y="{base1 - h}" width="20" height="{h}" fill="{color}"/><text x="{x + shift + 10}" y="{base1 - h - 4}" text-anchor="middle" fill="#222">{s[key]:.0f}</text>'
            )
        parts.append(
            f'<text x="{x}" y="{base1 + 18}" text-anchor="middle" fill="#111">{s["users"]}명 · 오류 {s["bad_rate"]:.1f}%</text>'
        )
        for kind, color, shift in (("api", "#0f766e", -22), ("scheduler", "#94a3b8", 2)):
            value = s["peaks"][kind]["mem_mib"]
            h = 160 * value / mem_top
            parts.append(
                f'<rect x="{x + shift}" y="{base2 - h}" width="20" height="{h}" fill="{color}"/><text x="{x + shift + 10}" y="{base2 - h - 4}" text-anchor="middle" fill="#222">{value:.0f}</text>'
            )
        parts.append(f'<text x="{x}" y="{base2 + 18}" text-anchor="middle" fill="#111">{s["users"]}명</text>')
    parts.append("</svg>")
    path.write_text("\n".join(parts), encoding="utf-8")


def report(source: Path, md: Path, graph: Path) -> None:
    data = json.loads(source.read_text(encoding="utf-8"))
    stages = [summary(s) for s in data["stages"]]
    lines = [
        "| 동시 사용자 | 요청 | 초당 | p50 ms | p95 ms | 5xx · 연결 실패 | 대체 200 | 429 | 그 밖 4xx | api 최대 메모리 · CPU | scheduler 최대 메모리 · CPU | OOM · 재시작 |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|---|",
    ]
    for s in stages:
        p, st = s["peaks"], s["state"]
        oom = sum(c["oom_kill_events"] for c in st.values())
        restarts = sum(c["restarts"] for c in st.values())
        lines.append(
            f"| {s['users']} | {s['n']} | {s['rps']:.1f} | {s['p50']:.0f} | {s['p95']:.0f} | {s['bad']} ({s['bad_rate']:.1f}%) | {s['degraded']} ({100 * s['degraded'] / max(1, s['n']):.1f}%) | {s['limited']} | {s['other4xx']} | "
            f"{p['api']['mem_mib']:.0f}MiB · {p['api']['cpu']:.0f}% | {p['scheduler']['mem_mib']:.0f}MiB · {p['scheduler']['cpu']:.0f}% | {oom} · {restarts} |"
        )
    lines += [
        "",
        "동작별 p95 ms (괄호 = 5xx · 연결 실패 수)",
        "",
        "| 동작 | " + " | ".join(f"{s['users']}명" for s in stages) + " |",
        "|---|" + "---:|" * len(stages),
    ]
    for action in data["mix"]:
        cells = []
        for s in data["stages"]:
            rows = [r for r in s["results"] if r[0] == action]
            bad = sum(1 for r in rows if r[1] == 0 or r[1] >= 500)
            cells.append(f"{pct([r[3] for r in rows], 0.95):.0f} ({bad})" if rows else "-")
        lines.append(f"| {action} | " + " | ".join(cells) + " |")
    codes: dict[str, int] = {}
    for s in data["stages"]:
        for r in s["results"]:
            if r[1] == 0 or r[1] >= 400:
                key = f"{s['users']}명 {r[0]} {r[1]} {r[2]}"
                codes[key] = codes.get(key, 0) + 1
    lines += [
        "",
        "오류 내역: "
        + (" / ".join(f"{k} × {v}" for k, v in sorted(codes.items(), key=lambda x: -x[1])[:25]) or "없음"),
    ]
    fallbacks: dict[str, int] = {}
    for s in data["stages"]:
        for r in s["results"]:
            if 200 <= r[1] < 300 and r[2]:
                key = f"{s['users']}명 {r[0]} {r[2]}"
                fallbacks[key] = fallbacks.get(key, 0) + 1
    top = sorted(fallbacks.items(), key=lambda x: -x[1])[:25]
    lines += [
        "",
        "대체 200 내역: " + (" / ".join(f"{k} × {v}" for k, v in top) or "없음"),
        "",
        f"한 사람이 몰아 보내기: {data.get('burst')}",
        f"Docker OOM 이벤트: {data.get('oom_events')}",
        f"끝 상태: {data.get('final_state')}",
        f"가짜 카카오 · 푸시가 받은 요청: {data.get('fake_counts')}",
    ]
    md.write_text("\n".join(lines) + "\n", encoding="utf-8")
    svg(stages, graph)
    print("\n".join(lines))


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("command", choices=["prepare", "smoke", "run", "report"])
    ap.add_argument("--users", type=int, default=241)
    ap.add_argument("--stages", default="10,30,60")
    ap.add_argument("--seconds", type=int, default=150)
    ap.add_argument("--think", default="3,9", help="요청 사이 쉬는 시간(초) 최소,최대")
    ap.add_argument("--out", default=str(HERE.parent / ".stack" / "load-result.json"))
    ap.add_argument("--md", default="")
    ap.add_argument("--svg", default="")
    args = ap.parse_args()
    require_local()
    if args.command == "prepare":
        prepare(args.users)
    elif args.command == "smoke":

        async def once() -> None:
            anon, _ = keys()
            token = tokens_for(1)[0]
            async with httpx.AsyncClient(timeout=35, trust_env=False) as http:
                user = VirtualUser(http, token, anon)
                for action in (
                    "place_search",
                    "place_reverse",
                    "suggest",
                    "commit",
                    "edit",
                    "edit",
                    "roll",
                    "delete",
                ):
                    print(await user.send(action))

        asyncio.run(once())
    elif args.command == "run":
        think = tuple(float(x) for x in args.think.split(","))
        asyncio.run(run([int(x) for x in args.stages.split(",")], args.seconds, think, Path(args.out)))
    else:
        out = Path(args.out)
        report(out, Path(args.md or out.with_suffix(".md")), Path(args.svg or out.with_suffix(".svg")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
