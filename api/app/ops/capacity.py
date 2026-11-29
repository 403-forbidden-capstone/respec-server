"""용량 — 컨테이너 안에서 읽을 수 있는 것: 자기 컨테이너 메모리 / 한도(cgroup), 호스트 메모리 · 스왑(/proc/meminfo),
디스크(overlay 아래 파일 시스템 = 호스트 루트). 다른 컨테이너 값은 호스트 타이머가 보냄. 못 읽으면 None.
"""

import os
import shutil
from pathlib import Path

CGROUP = Path("/sys/fs/cgroup")
MEMINFO = Path("/proc/meminfo")
_UNLIMITED = 1 << 60  # cgroup v1은 한도가 없으면 아주 큰 수


def _int(path: Path) -> int | None:
    try:
        return int(path.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None


def _table(path: Path) -> dict[str, int]:
    out: dict[str, int] = {}
    try:
        for line in path.read_text(encoding="ascii").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                out[parts[0].rstrip(":")] = int(parts[1])
    except OSError:
        pass
    return out


def container_memory(root: Path = CGROUP) -> dict[str, int | None] | None:
    """`docker stats`와 같은 셈: 사용량 = 전체 − 비활성 파일 캐시"""
    used = _int(root / "memory.current")  # cgroup v2
    if used is not None:
        inactive = _table(root / "memory.stat").get("inactive_file", 0)
        events = _table(root / "memory.events")
        return {
            "used_bytes": max(0, used - inactive),
            "limit_bytes": _int(root / "memory.max"),  # "max"(한도 없음)면 None
            "oom_kills": events.get("oom_kill"),
        }
    v1 = root / "memory"
    used = _int(v1 / "memory.usage_in_bytes")
    if used is None:
        return None
    limit = _int(v1 / "memory.limit_in_bytes")
    inactive = _table(v1 / "memory.stat").get("total_inactive_file", 0)
    return {
        "used_bytes": max(0, used - inactive),
        "limit_bytes": None if limit is None or limit >= _UNLIMITED else limit,
        "oom_kills": None,
    }


def host_memory(path: Path = MEMINFO) -> dict[str, int] | None:
    table = _table(path)  # 값은 kB
    if "MemTotal" not in table:
        return None
    swap_total = table.get("SwapTotal", 0)
    return {
        "total_bytes": table["MemTotal"] * 1024,
        "available_bytes": table.get("MemAvailable", 0) * 1024,
        "swap_total_bytes": swap_total * 1024,
        "swap_used_bytes": max(0, swap_total - table.get("SwapFree", 0)) * 1024,
    }


def disk(path: str = "/") -> dict[str, int] | None:
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return None
    return {"total_bytes": usage.total, "used_bytes": usage.used, "free_bytes": usage.free}


def load_average() -> list[float] | None:
    try:
        return [round(v, 2) for v in os.getloadavg()]
    except (AttributeError, OSError):  # Windows
        return None


def snapshot() -> dict:
    return {
        "container": container_memory(),
        "memory": host_memory(),
        "disk": disk(),
        "load": load_average(),
    }
