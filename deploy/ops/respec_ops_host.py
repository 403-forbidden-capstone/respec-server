#!/usr/bin/env python3
"""호스트 타이머(respec-ops-host.timer, 1분) — 컨테이너 안에서 못 보는 값을 모아 api의 /ops/ingest로 보냄

보내는 것: compose 서비스별 메모리 사용 / 한도 · 상태 · 헬스 · 재시작 수 · OOM 여부, 호스트 메모리 · 스왑 · 디스크 · 부하.
docker 소켓을 컨테이너에 붙이지 않으려고 호스트에서 읽음 (docker 그룹인 deploy 계정으로 돎). bootstrap.sh가
/usr/local/lib/respec/ops-host.py 로 설치함. 표준 라이브러리만 씀.
비밀값: api.env의 SUPABASE_SECRET_KEY에서 내부 토큰만 만들어 보냄(키 자체는 안 보내고 화면 · 로그에도 안 찍음).
실패하면 종료 코드 1 (journalctl -u respec-ops-host). api가 내려가 있으면 다음 회차에 다시.
"""

import hashlib
import hmac
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

APP_DIR = os.environ.get("RESPEC_APP_DIR", "/srv/respec")
URL = os.environ.get("RESPEC_OPS_URL", "http://127.0.0.1:8000/ops/ingest")
PROJECT = "respec"
INTERNAL_LABEL = b"respec-ops-ingest-v1"  # api/app/ops/settings.py 와 같아야 함
UNITS = {
    "B": 1,
    "kB": 1000,
    "KB": 1000,
    "MB": 1000**2,
    "GB": 1000**3,
    "KiB": 1024,
    "MiB": 1024**2,
    "GiB": 1024**3,
    "TiB": 1024**4,
}


def read_env_value(path, name):
    """NAME=값 줄에서 값(따옴표 · 공백 제거). 없으면 None"""
    value = None
    with open(path, encoding="utf-8") as f:
        for line in f:
            if line.startswith(name + "="):
                value = line.split("=", 1)[1].strip().strip("\"'").strip()
    return value or None


def internal_token(secret_key):
    return hmac.new(secret_key.strip().encode(), INTERNAL_LABEL, hashlib.sha256).hexdigest()


def parse_size(text):
    """docker stats의 '46.1MiB' → 바이트"""
    text = text.strip()
    number = text.rstrip("BKMGTikb")
    unit = text[len(number) :]
    try:
        return int(float(number) * UNITS[unit])
    except (ValueError, KeyError):
        return None


def docker(*args):
    return subprocess.run(["docker", *args], check=True, capture_output=True, text=True, timeout=30).stdout


def containers(run=docker):
    ids = run("ps", "-aq", "--filter", f"label=com.docker.compose.project={PROJECT}").split()
    if not ids:
        return []
    inspected = json.loads(run("inspect", *ids))
    usage = {}
    running = [c["Id"] for c in inspected if c.get("State", {}).get("Status") == "running"]
    if running:
        lines = run("stats", "--no-stream", "--no-trunc", "--format", "{{json .}}", *running)
        for line in lines.splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            used = str(row.get("MemUsage", "")).split("/")[0]
            usage[row.get("ID") or row.get("Container")] = parse_size(used)
    out = []
    for c in inspected:
        state = c.get("State", {})
        name = c.get("Config", {}).get("Labels", {}).get("com.docker.compose.service")
        limit = c.get("HostConfig", {}).get("Memory") or None
        out.append(
            {
                "name": name,
                "used_bytes": usage.get(c["Id"]),
                "limit_bytes": limit,
                "state": state.get("Status"),
                "health": (state.get("Health") or {}).get("Status"),
                "restarts": c.get("RestartCount"),
                "oom_killed": state.get("OOMKilled"),
            }
        )
    return [row for row in out if row["name"]]


def host_memory(path="/proc/meminfo"):
    table = {}
    with open(path, encoding="ascii") as f:
        for line in f:
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                table[parts[0].rstrip(":")] = int(parts[1]) * 1024
    swap = table.get("SwapTotal", 0)
    return {
        "total_bytes": table.get("MemTotal"),
        "available_bytes": table.get("MemAvailable"),
        "swap_total_bytes": swap,
        "swap_used_bytes": max(0, swap - table.get("SwapFree", 0)),
    }


def report(run=docker, meminfo="/proc/meminfo", root="/"):
    usage = shutil.disk_usage(root)
    return {
        "source": "host",
        "at": time.time(),
        "containers": containers(run),
        "memory": host_memory(meminfo),
        "disk": {"total_bytes": usage.total, "used_bytes": usage.used, "free_bytes": usage.free},
        "load": [round(v, 2) for v in os.getloadavg()] if hasattr(os, "getloadavg") else None,
    }


def send(body, token, url=URL):
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        method="POST",
        headers={"Content-Type": "application/json", "X-Ops-Internal": token},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return response.status


def main():
    secret = read_env_value(os.path.join(APP_DIR, "api.env"), "SUPABASE_SECRET_KEY")
    if not secret:
        print("api.env에 SUPABASE_SECRET_KEY가 없음", file=sys.stderr)
        return 1
    try:
        send(report(), internal_token(secret))
    except urllib.error.HTTPError as exc:
        print(f"보내기 실패: HTTP {exc.code}", file=sys.stderr)
        return 1
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        print(f"실패: {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
