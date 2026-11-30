"""예측 서버 장애 연습 (이 PC의 격리 스택만) — 예측이 정상 · 느림 · 죽음일 때 알람 계산(alarm-suggest · alarm-commit)의 응답 시간과 P80 대체 비율.
api 폴더에서 `uv run python ../dev/load/predict_drill.py` (순서 · 환경은 README.md "예측 서버", 먼저 load.py prepare)

상태마다 api를 다시 띄워 차단기 · 지표를 비우고, 정상 요청 하나로 로그인 열쇠를 받은 뒤 예측 서버를 그 상태로 만들고
허용 계정 20명으로 보냄. "모델 씀" = 응답의 prepare.source가 MODEL, 그 밖은 P80(원래 계산)으로 떨어진 것.
/ops/summary의 predict · safety 값도 같이 적음.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import subprocess
import sys
import time
from pathlib import Path

import httpx
import load

fx = load.fx  # 계약 시험의 시각 도우미 (load.py가 경로를 넣고 불러 둔 것)
API_CONTAINER = load.CONTAINERS[0]
RELAY_CONTAINER = "respec-server-load-prepare-ml-1"
RELAY = os.environ.get("LOAD_ML_URL", "http://127.0.0.1:28392")
OPS_KEY = "load-local-only-ops-key-000000000000"  # compose.ml.yml과 같음
USERS = 20
CODEBOOK = "drill-codebook"
# (이름, 예측 서버 상태). None = 서버 설정 표에서 예측 끔
SCENARIOS: list[tuple[str, str | float | None]] = [
    ("예측 끔 (설정)", None),
    ("정상", 0.0),
    ("느림 +1초 (제한 1.5초 안)", 1.0),
    ("느림 +3초 (제한 넘김)", 3.0),
    ("죽음 (컨테이너 멈춤)", "stop"),
]


def seed(enabled: bool) -> None:
    ids = [load.user_id(i) for i in range(USERS)]
    rows = ", ".join(
        f"('{uid}', '{1 + i % 8}', '{CODEBOOK}', now() - interval '1 day', now() - interval '1 hour')"
        for i, uid in enumerate(ids)
    )
    load.sql(
        "insert into public.prepare_ml_verified_profiles (user_id, ml_age_code, codebook_version, consent_at, verified_at) "
        f"values {rows} on conflict (user_id) do update set ml_age_code = excluded.ml_age_code, codebook_version = excluded.codebook_version,"
        " consent_at = excluded.consent_at, verified_at = excluded.verified_at;"
        f"update public.server_settings set value = '{int(enabled)}' where key = 'prepare_ml_enabled';"
        f"update public.server_settings set value = '{','.join(ids)}' where key = 'prepare_ml_allowed_user_ids';"
        f"update public.server_settings set value = '{CODEBOOK}' where key = 'prepare_ml_codebook_version';"
    )


def reset() -> None:
    """예측 설정을 끄고 이 연습이 만든 일정을 지움"""
    load.sql(
        "update public.server_settings set value = '0' where key = 'prepare_ml_enabled';"
        "update public.server_settings set value = '' where key = 'prepare_ml_allowed_user_ids';"
        "delete from public.appointments where title like '예측 연습 %';"
    )


def docker(*args: str) -> None:
    subprocess.run(["docker", *args], capture_output=True, check=True)


def wait(url: str, name: str) -> None:
    for _ in range(90):
        try:
            if httpx.get(url, timeout=3, trust_env=False).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(1)
    raise SystemExit(f"{name}가 안 뜸")


def body(rng: random.Random, day: int) -> dict:
    """오전 약속 · 자동차(카카오 1번) — 그날 첫 일정이라 기상 알람이 있어 모델 값이 쓰이는 조건"""
    return {
        "appointment": {
            "appointment_at": fx.at(day, 10, rng.randrange(0, 60, 5)),
            "destination": rng.choice(load.PLACES),
            "importance": "NORMAL",
        },
        "participant": {"origin": load.HOME, "transport_type": "CAR"},
    }


async def send(http: httpx.AsyncClient, headers: dict, fn: str, payload: dict) -> dict:
    started = time.perf_counter()
    try:
        response = await http.post(f"{load.API}/fn/{fn}", json=payload, headers=headers)
        status, answer = response.status_code, response.json()
    except (httpx.HTTPError, ValueError) as exc:
        status, answer = 0, {"exc": type(exc).__name__}
    ms = (time.perf_counter() - started) * 1000
    prepare = answer.get("prepare") or {}
    return {
        "fn": fn,
        "status": status,
        "ms": ms,
        "with_wake": answer.get("with_wake"),
        "model": prepare.get("source") == "MODEL",
        "version": prepare.get("model_version"),
        "code": (answer.get("error") or {}).get("code", ""),
    }


async def scenario(state: str | float | None, args: argparse.Namespace, tokens: list[str], anon: str) -> dict:
    docker("start", RELAY_CONTAINER)
    wait(f"{RELAY}/__mode", "중계")
    httpx.post(f"{RELAY}/__mode", json={"delay": 0}, timeout=5, trust_env=False).raise_for_status()
    wait(f"{RELAY}/health", "예측 서버")
    seed(state is not None)
    docker("restart", API_CONTAINER)  # 차단기 · 지표 · 설정 캐시를 비움
    wait(f"{load.API}/health", "api")
    rng = random.Random(33)
    async with httpx.AsyncClient(timeout=35, trust_env=False) as http:
        # 로그인 열쇠 · 설정을 미리 받아 둠 — 허용 목록 밖 계정이라 예측 지표에는 안 들어감
        outsider = {"Authorization": f"Bearer {tokens[USERS]}", "apikey": anon}
        for _ in range(6):
            warm = await send(http, outsider, "alarm-suggest", body(rng, 5))
            if warm["status"] == 200:
                break
            # 공개 키(JWKS)를 한 번 못 받으면 10초 동안 전부 503이라 그 상태로 재면 값이 모두 쓸모없음
            await asyncio.sleep(11)
        else:
            raise SystemExit(f"준비 요청이 계속 실패: {warm['status']} {warm['code']}")
        if state == "stop":
            docker("stop", "-t", "1", RELAY_CONTAINER)
        elif isinstance(state, float):
            httpx.post(
                f"{RELAY}/__mode", json={"delay": state}, timeout=5, trust_env=False
            ).raise_for_status()
        people = [{"Authorization": f"Bearer {t}", "apikey": anon} for t in tokens[:USERS]]
        gate = asyncio.Semaphore(args.concurrency)

        async def one(index: int) -> dict:
            async with gate:
                # 사람마다 · 요청마다 다른 날(2 ~ 29일 뒤) — 같은 날 두 번째 일정이면 기상이 없어 모델을 안 씀
                return await send(
                    http, people[index % USERS], "alarm-suggest", body(rng, 2 + index // USERS % 28)
                )

        began = time.monotonic()
        suggests = await asyncio.gather(*(one(i) for i in range(args.suggests)))
        seconds = time.monotonic() - began
        commits = []
        for i in range(args.commits):  # 저장은 한 번에 하나 — 사람 × 날짜가 안 겹치게 30일 뒤부터
            payload = body(rng, 30 + i // USERS)
            payload["appointment"]["title"] = f"예측 연습 {i}"
            commits.append(await send(http, people[i % USERS], "alarm-commit", payload))
        summary = (await http.get(f"{load.API}/ops/summary", headers={"X-Ops-Key": OPS_KEY})).json()
    predict = next(r for r in summary["predict"] if r["kind"] == "c1w4")["h1"]
    upstream = next(r for r in summary["upstreams"] if r["name"] == "predict")["h1"]
    breaker = next((b for b in summary["safety"]["api"]["breakers"] if b["name"] == "predict"), None)
    return {
        "suggests": suggests,
        "commits": commits,
        "seconds": seconds,
        "predict": predict,
        "upstream": upstream,
        "breaker": breaker,
        "versions": sorted({r["version"] for r in suggests + commits if r["version"]}),
    }


def row(name: str, got: dict) -> str:
    cells = [name]
    for key in ("suggests", "commits"):
        rows = got[key]
        ok = [r for r in rows if r["status"] == 200]
        ms = [r["ms"] for r in rows]
        eligible = [r for r in ok if r["with_wake"] is not False]
        used = sum(r["model"] for r in eligible)
        if key == "suggests":
            fell = len(eligible) - used
            cells += [
                f"{len(ok)}/{len(rows)}",
                f"{load.pct(ms, 0.5):.0f} · {load.pct(ms, 0.95):.0f} · {max(ms):.0f}",
                f"{fell}/{len(eligible)} ({100 * fell / max(1, len(eligible)):.0f}%)",
            ]
        else:
            cells += [f"{len(ok)}/{len(rows)}", f"{load.pct(ms, 0.95):.0f} · {max(ms):.0f}"]
    p, b = got["predict"], got["breaker"]
    # p95_ms는 이 변경 전 api 이미지에는 없음 (전 · 후를 같은 대본으로 재려고 없으면 "-")
    cells.append(f"{p['attempts']} · {p['fallback']} · {p['fallback_rate']} · {p.get('p95_ms', '-')}")
    cells.append("-" if b is None else f"{b['opened']} · {b['rejected']}")
    return "| " + " | ".join(cells) + " |"


async def main_async(args: argparse.Namespace) -> None:
    anon, _ = load.keys()
    tokens = load.tokens_for(USERS + 1)
    results: dict[str, dict] = {}
    header = [
        "| 예측 상태 | 미리보기 200 | 미리보기 p50 · p95 · 최대 ms | P80 대체 (미리보기) | 저장 200 | 저장 p95 · 최대 ms | ops predict: 호출 · 대체 · 비율 · p95 ms | 차단기 열림 · 안 부른 수 |",
        "|---|---:|---:|---:|---:|---:|---|---|",
    ]
    lines = list(header)
    try:
        for name, state in SCENARIOS:
            reset()
            results[name] = await scenario(state, args, tokens, anon)
            lines.append(row(name, results[name]))
            print(lines[-1], flush=True)
            bad = [r for r in results[name]["suggests"] + results[name]["commits"] if r["status"] != 200]
            if bad:
                print(
                    "  200이 아닌 것:", sorted({(r["fn"], r["status"], r["code"]) for r in bad}), flush=True
                )
    finally:
        docker("start", RELAY_CONTAINER)
        reset()
    versions = sorted({v for r in results.values() for v in r["versions"]})
    logs = subprocess.run(
        ["docker", "logs", API_CONTAINER], capture_output=True, text=True, encoding="utf-8", errors="replace"
    )
    used_lines = [line for line in (logs.stdout + logs.stderr).splitlines() if " respec.predict " in line]
    lines += [
        "",
        f"응답에 실린 판: {versions}",
        f"동시 {args.concurrency}, 상태마다 미리보기 {args.suggests} · 저장 {args.commits}",
    ]
    used = sum(" predict used " in line for line in used_lines)
    saved = [line for line in used_lines if " predict saved " in line]
    lines.append(f"api 로그(전 상태 합): predict used {used}줄 · predict saved {len(saved)}줄")
    if saved:
        lines.append(f"  예: {saved[-1]}")
    stack = Path(load.HERE.parent / ".stack")
    (stack / "predict-drill.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (stack / "predict-drill.json").write_text(json.dumps(results, ensure_ascii=False), encoding="utf-8")
    print("\n".join(lines))
    print(f"저장: {stack / 'predict-drill.md'}")


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--suggests", type=int, default=200)
    ap.add_argument("--commits", type=int, default=40)
    ap.add_argument("--concurrency", type=int, default=5)
    args = ap.parse_args()
    load.require_local()
    host = RELAY.split("//", 1)[-1].split(":")[0]
    if host not in load.ls.LOCAL_HOSTS:
        raise SystemExit("LOAD_ML_URL은 이 PC 주소만")
    asyncio.run(main_async(args))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
