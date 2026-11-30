"""wake-check shadow 대조 — 서버 scheduler 로그와 Edge 응답을 같은 정시끼리 견줌 (런북 6-1, 완결점 2-10)

표준 라이브러리만 씀. 아무 데도 접속하지 않고 파일 두 개만 읽음.
  1) 서버 로그:  ssh -i ~/.ssh/respec-server-key.pem ubuntu@<서버> 'sudo docker logs respec-scheduler-1 2>&1' > scheduler.log
  2) Edge 응답:  docs/sql/wake-check_전환.sql ② 결과를 CSV(또는 JSON)로 받아 edge.csv
  3) python dev/wake_shadow_compare.py scheduler.log edge.csv

끝 코드: 0 통과 / 1 다름 · 빠짐 · 로그 문제 있음 / 2 판단할 만큼 안 모임 (겹친 정시가 없거나 대상이 있던 정시가 없음)
"""

import argparse
import csv
import io
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

UTC = timezone.utc  # noqa: UP017 — 시스템 Python 3.10에서도 돌게 (datetime.UTC는 3.11부터)
STEP = timedelta(minutes=5)
HEARTBEAT_LIMIT = timedelta(minutes=6)
SERVER_LINE = re.compile(r"shadow job=wake-check boundary=(\S+) checked=(\d+)")
PROBLEM_LINE = re.compile(
    r"회차 놓침 job=wake-check|shadow 실패 job=wake-check|shadow 예외 job=wake-check|heartbeat 쓰기 실패"
)
HEARTBEAT_LINE = re.compile(r"heartbeat ok at=(\S+)")


def when(text: str) -> datetime:
    """'2026-11-30T01:25:00Z' · '2026-11-30 01:25:00'(시간대 없음 = UTC) → UTC"""
    t = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    return t.replace(tzinfo=UTC) if t.tzinfo is None else t.astimezone(UTC)


def read_server(text: str) -> tuple[dict[datetime, int], list[datetime], list[str]]:
    counts: dict[datetime, int] = {}
    beats: list[datetime] = []
    problems: list[str] = []
    for line in text.splitlines():
        if m := SERVER_LINE.search(line):
            counts[when(m[1])] = int(m[2])
        elif m := HEARTBEAT_LINE.search(line):
            beats.append(when(m[1]))
        elif PROBLEM_LINE.search(line):
            problems.append(line.strip())
    return counts, sorted(beats), problems


def read_edge(text: str) -> dict[datetime, int]:
    text = text.lstrip("﻿").strip()
    rows = json.loads(text) if text.startswith("[") else list(csv.DictReader(io.StringIO(text)))
    counts: dict[datetime, int] = {}
    for row in rows:
        at, checked = when(row["boundary"]), int(row["checked"])
        counts[at] = max(checked, counts.get(at, 0))  # 한 정시에 두 번 부르면 뒤의 것은 0 (이미 기록됨)
    return counts


def compare(
    server: dict[datetime, int], edge: dict[datetime, int]
) -> list[tuple[datetime, int | None, int | None]]:
    """양쪽 기록이 겹치는 기간의 모든 정시 (한쪽에 없으면 None)"""
    if not server or not edge:
        return []
    low, high = max(min(server), min(edge)), min(max(server), max(edge))
    rows = []
    at = low
    while at <= high:
        rows.append((at, server.get(at), edge.get(at)))
        at += STEP
    return rows


def report(server_text: str, edge_text: str) -> tuple[int, list[str]]:
    server, beats, problems = read_server(server_text)
    rows = compare(server, read_edge(edge_text))
    missing = [r for r in rows if r[1] is None or r[2] is None]
    both = [r for r in rows if r[1] is not None and r[2] is not None]
    same = [r for r in both if r[1] == r[2]]
    near = [r for r in both if abs(r[1] - r[2]) == 1]
    off = [r for r in both if abs(r[1] - r[2]) > 1]
    nonzero = [r for r in both if r[1] > 0 and r[2] > 0]
    gaps = [b - a for a, b in zip(beats, beats[1:], strict=False)]
    worst = max(gaps, default=timedelta(0))
    span = f"{rows[0][0]:%m-%d %H:%M} ~ {rows[-1][0]:%m-%d %H:%M} UTC" if rows else "없음"
    out = [
        f"겹친 기간: {span} (정시 {len(rows)}개)",
        f"같음 {len(same)} · 1 차이 {len(near)} · 2 이상 차이 {len(off)} · 한쪽에 없음 {len(missing)}",
        f"대상이 있던 정시(양쪽 0 초과): {len(nonzero)}",
        f"로그 문제 줄: {len(problems)} · 하트비트 최대 간격: {int(worst.total_seconds())}초",
    ]
    for title, found in (("1 차이 (이유를 적을 것)", near), ("2 이상 차이", off), ("한쪽에 없음", missing)):
        for at, s, e in found[:20]:
            out.append(f"  {title}: {at:%m-%d %H:%M} UTC 서버={s} Edge={e}")
    out += [f"  로그: {line}" for line in problems[:10]]
    if off or missing or problems or worst > HEARTBEAT_LIMIT:
        return 1, [*out, "판정: 실패 — 위 항목의 이유를 확인하기 전에는 넘기지 않음"]
    if not rows or not nonzero:
        return 2, [*out, "판정: 부족 — 겹친 정시와 대상이 있던 정시가 하나 이상 있어야 함"]
    note = " (1 차이의 이유를 적을 것)" if near else ""
    return 0, [*out, f"판정: 통과{note}"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="wake-check shadow 대조 (파일만 읽음)")
    parser.add_argument("server_log", type=Path, help="docker logs respec-scheduler-1 출력")
    parser.add_argument(
        "edge_result", type=Path, help="Edge 응답 SQL 결과 (CSV 또는 JSON: boundary, checked)"
    )
    args = parser.parse_args(argv)
    code, lines = report(
        args.server_log.read_text(encoding="utf-8", errors="replace"),
        args.edge_result.read_text(encoding="utf-8-sig"),
    )
    print("\n".join(lines))
    return code


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    sys.exit(main())
