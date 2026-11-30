"""wake-check shadow 대조 — 서버 scheduler 로그와 Edge 응답을 같은 정시끼리 견줌 (런북 6-1, 완결점 2-10)

표준 라이브러리만 씀. 아무 데도 접속하지 않고 받은 파일만 읽음. **Edge 결과를 먼저, 서버 로그를 나중에** 받을 것
(반대로 받으면 Edge에만 있는 정시가 생겨 실패로 봄).
  1) Edge 응답:  docs/sql/wake-check_전환.sql ② 결과를 CSV(또는 JSON)로 받아 edge1.csv (6시간 안마다 한 번씩, 파일을 늘림)
  2) 서버 로그:  ssh -i ~/.ssh/respec-server-key.pem ubuntu@<서버> 'sudo docker logs respec-scheduler-1 2>&1' > scheduler.log
  3) python dev/wake_shadow_compare.py scheduler.log edge1.csv edge2.csv …
     `heartbeat ok` 줄이 있어야 하므로 로그를 `grep "job=wake-check"`로 거르지 않음

끝 코드: 0 통과 / 1 다름 · 빠짐 · 로그 문제 · 서버 기록이 끊김
       2 판단할 만큼 안 모임 (겹친 정시가 --min-boundaries보다 적음 · 대상이 있던 정시가 없음 · 하트비트 줄이 모자람)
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
MIN_BOUNDARIES = 288  # 24시간 (api/README.md "Edge와 대조하는 법", 완결점 1-10 ①)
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
            at, checked = when(m[1]), int(m[2])
            if counts.setdefault(at, checked) != checked:
                problems.append(f"같은 정시에 서버 기록이 두 번이고 수가 다름: {line.strip()}")
        elif m := HEARTBEAT_LINE.search(line):
            beats.append(when(m[1]))
        elif PROBLEM_LINE.search(line):
            problems.append(line.strip())
    return counts, sorted(beats), problems


def read_edge(text: str) -> dict[datetime, int]:
    text = text.lstrip("\ufeff").strip()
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


def report(server_text: str, edge_texts: list[str], minimum: int = MIN_BOUNDARIES) -> tuple[int, list[str]]:
    server, beats, problems = read_server(server_text)
    edge: dict[datetime, int] = {}
    for text in edge_texts:
        for at, checked in read_edge(text).items():
            edge[at] = max(checked, edge.get(at, 0))
    rows = compare(server, edge)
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
            zero = " ← 한쪽이 0: 대상을 통째로 놓친 것일 수 있음" if found is near and 0 in (s, e) else ""
            out.append(f"  {title}: {at:%m-%d %H:%M} UTC 서버={s} Edge={e}{zero}")
    out += [f"  로그: {line}" for line in problems[:10]]
    stopped = []
    if server and edge and max(server) < max(edge):
        stopped.append(
            f"서버 shadow 기록이 Edge보다 먼저 끝남 (서버 {max(server):%m-%d %H:%M}, Edge {max(edge):%m-%d %H:%M} UTC)"
            " — 서버가 멈췄거나 서버 로그를 먼저 받음"
        )
    if rows and len(beats) > 1 and beats[-1] < rows[-1][0] - HEARTBEAT_LIMIT:
        stopped.append(f"하트비트가 겹친 기간 끝보다 먼저 끊김 (마지막 {beats[-1]:%m-%d %H:%M} UTC)")
    out += [f"  {line}" for line in stopped]
    if off or missing or problems or stopped or worst > HEARTBEAT_LIMIT:
        return 1, [*out, "판정: 실패 — 위 항목의 이유를 확인하기 전에는 넘기지 않음"]
    short = []
    if len(rows) < minimum:
        short.append(f"겹친 정시 {len(rows)}개 < {minimum}개")
    if not nonzero:
        short.append("대상이 있던 정시가 없음")
    if len(beats) < 2 or (rows and beats[0] > rows[0][0] + HEARTBEAT_LIMIT):
        short.append(
            "겹친 기간을 덮는 `heartbeat ok` 줄이 없음 (로그를 거르지 않았는지 · LOG_LEVEL=INFO인지)"
        )
    if short:
        return 2, [*out, f"판정: 부족 — {' · '.join(short)}"]
    note = " (1 차이의 이유를 적을 것)" if near else ""
    return 0, [*out, f"판정: 통과{note}"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="wake-check shadow 대조 (파일만 읽음)")
    parser.add_argument("server_log", type=Path, help="docker logs respec-scheduler-1 출력")
    parser.add_argument(
        "edge_results",
        type=Path,
        nargs="+",
        help="Edge 응답 SQL 결과 (CSV 또는 JSON: boundary, checked). 여러 번 받은 것을 모두",
    )
    parser.add_argument(
        "--min-boundaries",
        type=int,
        default=MIN_BOUNDARIES,
        help=f"겹쳐야 하는 정시 수 (기본 {MIN_BOUNDARIES} = 24시간). 줄이면 이유를 적을 것",
    )
    args = parser.parse_args(argv)
    code, lines = report(
        args.server_log.read_text(encoding="utf-8", errors="replace"),
        [path.read_text(encoding="utf-8-sig") for path in args.edge_results],
        args.min_boundaries,
    )
    print("\n".join(lines))
    return code


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    sys.exit(main())
