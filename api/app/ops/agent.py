"""scheduler 프로세스의 운영 스레드 — 1분마다 확인 · 집계해서 api의 /ops/ingest로 보냄 ("서버 안 1분" 확인)

알람 작업과 다른 스레드라 느리거나 실패해도 작업 · 하트비트를 안 막음. 이 스레드의 호출은 지표에서 뺌(instrument.SKIP).
  · api · 예측 서버 /health 가 답하는지, 걸린 시간
  · server_heartbeat(작업별 alive_at · last_success_at) · server_routes(스위치) 읽기 — 계정 목록 표(server_route_users)는 안 읽음
  · ai_calls 지점별 집계 (llm.py)
  · 이 프로세스의 바깥 호출 표본 · 컨테이너 메모리
로그에는 상태가 바뀔 때 종류만 남김 (주소 · 키 · 본문은 안 남김).
"""

import logging
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx

from ..core import safety
from ..core.config import Settings
from ..core.supabase import rest_headers, rest_url
from . import capacity, instrument
from .llm import COLUMNS, PAGE, TABLE, LlmCalls
from .registry import Registry
from .settings import OpsSettings, internal_token

log = logging.getLogger("respec.ops")

INTERVAL_SECONDS = 60.0
FIRST_DELAY_SECONDS = 5.0  # 같이 뜨는 api가 듣기 시작할 틈
PROBE_TIMEOUT_SECONDS = 3.0
SKIP = {instrument.SKIP: True}


class OpsAgent:
    def __init__(
        self,
        settings: Settings,
        ops: OpsSettings,
        registry: Registry,
        *,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if settings.supabase_secret_key is None:
            raise ValueError("SUPABASE_SECRET_KEY가 없음")
        secret = settings.supabase_secret_key.get_secret_value().strip()
        self._settings = settings
        self._ops = ops
        self._registry = registry
        self._clock = clock
        self._token = internal_token(secret)
        self._db_headers = rest_headers(secret)
        self._client = httpx.Client(timeout=max(settings.http_timeout_seconds, 10.0), transport=transport)
        self._llm = LlmCalls(self._ai_calls_page)
        self._tables: dict[str, list[dict[str, Any]]] = {"heartbeat": [], "routes": []}
        self._problems: dict[str, str | None] = {}
        self._stop = threading.Event()

    # --- 읽기 ---

    def _get_rows(self, table: str, params: dict[str, str | list[str]]) -> list[dict[str, Any]]:
        response = self._client.get(
            rest_url(self._settings.supabase_url, table),
            params=params,
            headers=self._db_headers,
            extensions=SKIP,
        )
        if not response.is_success:
            raise RuntimeError(f"HTTP {response.status_code}")
        rows = response.json()
        if not isinstance(rows, list):
            raise RuntimeError("모양 이상")
        return rows

    def _ai_calls_page(self, since: str, until: str | None) -> list[dict[str, Any]]:
        created = [f"gte.{since}"] + ([] if until is None else [f"lte.{until}"])
        return self._get_rows(
            TABLE,
            {
                "select": COLUMNS,
                "created_at": created,
                "order": "created_at.desc,call_id.desc",
                "limit": str(PAGE),
            },
        )

    def _read_tables(self) -> dict[str, Any]:
        try:
            heartbeat = self._get_rows("server_heartbeat", {"select": "job_name,alive_at,last_success_at"})
            routes = self._get_rows("server_routes", {"select": "kind,name,mode", "order": "kind,name"})
        except Exception as exc:  # noqa: BLE001
            error = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
            self._note("db", error)
            return {"ok": False, "error": error, "at": self._clock(), **self._tables}
        self._note("db", None)
        self._tables = {"heartbeat": heartbeat, "routes": routes}
        return {"ok": True, "error": None, "at": self._clock(), **self._tables}

    def _probe(self, name: str, url: str, headers: dict[str, str] | None = None) -> dict[str, Any]:
        started = time.perf_counter()
        status, version, error = None, None, None
        try:
            response = self._client.get(url, headers=headers, timeout=PROBE_TIMEOUT_SECONDS, extensions=SKIP)
            status = response.status_code
            if response.is_success:
                try:
                    body = response.json()
                    version = body.get("version") if isinstance(body, dict) else None
                except ValueError:
                    pass
        except (httpx.HTTPError, httpx.InvalidURL, UnicodeError) as exc:
            error = type(exc).__name__
        ok = status == 200
        self._note(name, None if ok else error or f"HTTP {status}")
        return {
            "ok": ok,
            "status": status,
            "error": error,
            "ms": round((time.perf_counter() - started) * 1000),
            "version": version,
            "at": self._clock(),
        }

    def _note(self, name: str, problem: str | None) -> None:
        """상태가 바뀔 때만 로그 (1분마다 같은 줄이 쌓이지 않게)"""
        before = self._problems.get(name)
        if problem != before:
            if problem:
                log.warning("운영 확인 실패 %s: %s", name, problem)
            elif before:
                log.info("운영 확인 회복 %s", name)
        self._problems[name] = problem

    # --- 한 번 ---

    def collect(self) -> dict[str, Any]:
        api = self._ops.api_url.rstrip("/")
        probes: dict[str, Any] = {"api": self._probe("api", f"{api}/health"), "ml": None}
        if ml_url := (self._settings.prepare_ml_url or "").strip():
            token = self._settings.prepare_ml_api_token
            headers = {"x-api-key": token.get_secret_value().strip()} if token else None
            probes["ml"] = self._probe("ml", f"{ml_url.rstrip('/')}/health", headers)
        now = datetime.fromtimestamp(self._clock(), UTC)
        self._llm.refresh(now)
        return {
            "source": "scheduler",
            "at": self._clock(),
            "version": self._settings.app_version,
            "probes": probes,
            "db": self._read_tables(),
            "llm": self._llm.summary(now),
            "capacity": capacity.snapshot(),
            "metrics": self._registry.export(),
            "safety": safety.registry().snapshot(),
        }

    def push(self, report: dict[str, Any]) -> bool:
        try:
            response = self._client.post(
                f"{self._ops.api_url.rstrip('/')}/ops/ingest",
                json=report,
                headers={"X-Ops-Internal": self._token},
                extensions=SKIP,
            )
        except (httpx.HTTPError, httpx.InvalidURL, UnicodeError) as exc:
            self._note("push", type(exc).__name__)
            return False
        self._note("push", None if response.is_success else f"HTTP {response.status_code}")
        return response.is_success

    def run_once(self) -> bool:
        return self.push(self.collect())

    # --- 스레드 ---

    def run(self) -> None:
        delay = FIRST_DELAY_SECONDS
        while not self._stop.wait(delay):
            started = time.monotonic()
            try:
                self.run_once()
            except Exception as exc:  # noqa: BLE001 — 지표의 버그가 스레드를 죽이지 않게
                log.error("운영 스레드 예외: %s", type(exc).__name__)
            delay = max(1.0, INTERVAL_SECONDS - (time.monotonic() - started))

    def stop(self) -> None:
        self._stop.set()


def start_ops_agent(settings: Settings) -> OpsAgent | None:
    """scheduler.main이 부름. 실패해도 None — 지표 때문에 알람 작업이 못 뜨면 안 됨"""
    try:
        registry = Registry()
        instrument.install(registry, supabase_url=settings.supabase_url, ml_url=settings.prepare_ml_url)
        agent = OpsAgent(settings, OpsSettings(), registry)
        threading.Thread(target=agent.run, name="ops-agent", daemon=True).start()
    except Exception as exc:  # noqa: BLE001
        log.error("운영 스레드를 못 띄움: %s", type(exc).__name__)
        return None
    return agent
