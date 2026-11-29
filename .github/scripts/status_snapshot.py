#!/usr/bin/env python3
"""서버 상태를 밖에서 한 번 받아 status/ 에 적음 (.github/workflows/status.yml — 하루 1번 · 버튼)

받는 것: /health · /health/deep (열쇠 없이) + /ops/summary (X-Ops-Key = 환경 변수 OPS_KEY).
**이 레포는 공개라** 적는 것은 기본으로 열쇠 없이도 보이는 것(/health · /health/deep)과 세 겹이 사는지(참 · 거짓)뿐.
지표 전문은 OPS_STATUS_FULL=true(레포 Variable)일 때만 — 그러면 응답 시간 · 호출 수 · 용량이 누구에게나 보임.
서버가 답하지 않으면 그 사실을 적음. 파일은 status/<한국 날짜>.json (그날 마지막 것) · status/latest.json.
종료 코드: 0 = /health 200, 1 = 서버가 답하지 않음 (파일은 늘 적음). 표준 라이브러리만 씀. 열쇠는 화면에 안 찍음.
"""

import argparse
import contextlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta, timezone

DEFAULT_BASE = "https://api.respecalarm.com"
KST = timezone(timedelta(hours=9))
TIMEOUT = 20
ATTEMPTS = 3
WAIT = 10


def fetch(url, headers=None, *, attempts=ATTEMPTS, wait=WAIT, timeout=TIMEOUT):
    """{status, ms, error, body} — 답이 없으면(연결 실패 · 시간 초과 · 5xx) 잠깐 쉬고 다시"""
    result = {}
    for attempt in range(attempts):
        started = time.monotonic()
        request = urllib.request.Request(url, headers={"User-Agent": "respec-status", **(headers or {})})
        status, raw, error = None, b"", None
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                status, raw = response.status, response.read()
        except urllib.error.HTTPError as exc:
            status = exc.code
            with contextlib.suppress(Exception):
                raw = exc.read()
        except Exception as exc:  # noqa: BLE001 — 본문이 중간에 끊기는 등 어떤 통신 오류든 기록은 남아야 함
            error = type(getattr(exc, "reason", exc)).__name__
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = None
        result = {
            "status": status,
            "ms": round((time.monotonic() - started) * 1000),
            "error": error,
            "body": body,
        }
        if status is not None and status < 500:
            break
        if attempt + 1 < attempts:
            time.sleep(wait)
    return result


ALIVE = ("scheduler", "probe_api", "probe_ml", "db", "host_timer")


def alive_flags(summary):
    """세 겹이 사는지만 — true · false · null(그 항목이 없음)"""
    alive = summary.get("alive") if isinstance(summary, dict) else None
    if not isinstance(alive, dict):
        return None
    return {k: alive[k].get("ok") if isinstance(alive.get(k), dict) else None for k in ALIVE}


def take(base, key, *, now=None, trigger=None, full=False, **fetch_options):
    now = now or datetime.now(UTC)
    health = fetch(f"{base}/health", **fetch_options)
    deep = fetch(f"{base}/health/deep", **fetch_options)
    summary = None
    if not key:
        summary_error = "OPS_KEY 없음"
    else:
        got = fetch(f"{base}/ops/summary", {"X-Ops-Key": key}, **fetch_options)
        if got["status"] == 200 and isinstance(got["body"], dict):
            summary, summary_error = got["body"], None
        else:
            summary_error = got["error"] or f"HTTP {got['status']}"
    version = health["body"].get("version") if isinstance(health["body"], dict) else None
    snapshot = {
        "taken_at": now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "kst_date": now.astimezone(KST).strftime("%Y-%m-%d"),
        "trigger": trigger,
        "base": base,
        "up": health["status"] == 200,
        "health": {
            "status": health["status"],
            "ms": health["ms"],
            "error": health["error"],
            "version": version,
        },
        "deep": {k: deep[k] for k in ("status", "ms", "error", "body")},
        "summary_error": summary_error,
        "alive": alive_flags(summary),
    }
    if full:
        snapshot["summary"] = summary
    return snapshot


def write(snapshot, out):
    os.makedirs(out, exist_ok=True)
    text = json.dumps(snapshot, ensure_ascii=False, indent=1) + "\n"
    for name in (f"{snapshot['kst_date']}.json", "latest.json"):
        with open(os.path.join(out, name), "w", encoding="utf-8", newline="\n") as f:
            f.write(text)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", default=os.environ.get("OPS_API_BASE") or DEFAULT_BASE)
    parser.add_argument("--out", default="status")
    args = parser.parse_args(argv)
    snapshot = take(
        args.base.rstrip("/"),
        (os.environ.get("OPS_KEY") or "").strip(),
        trigger=os.environ.get("GITHUB_EVENT_NAME") or "local",
        full=(os.environ.get("OPS_STATUS_FULL") or "").strip().lower() == "true",
    )
    write(snapshot, args.out)
    health, deep = snapshot["health"], snapshot["deep"]
    print(
        f"up={snapshot['up']} health={health['status'] or health['error']} {health['ms']}ms "
        f"deep={deep['status'] or deep['error']} summary={snapshot['summary_error'] or 'ok'}"
    )
    if snapshot["summary_error"]:
        print(f"::warning::/ops/summary 를 못 받음: {snapshot['summary_error']}")
    return 0 if snapshot["up"] else 1


if __name__ == "__main__":
    sys.exit(main())
