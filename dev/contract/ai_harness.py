"""AI 함수 계약 시험 틀 (로컬 격리 스택 전용) — 모델은 가짜 모델 서버(fake_model.py)

  경우 하나 = (시작 상태 SQL, 가짜 모델 답 규칙, 부르기 순서)
  [한쪽] DB 비우기 → 시작 상태 → 서버 프로세스 상태 비우기 · 가짜 모델 규칙 넣기 → 차례로 부르기 → 응답 · DB(public 표 전부) · 모델 요청 · 푸시 거두기
  Edge · 서버 쪽 결과를 정규화(시각 · 새 id 등, README "AI 정규화")해서 견줌. 다른 곳은 전부 보여 줌
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

import ai_settings as cfg
import harness as h

UTC = timezone.utc  # noqa: UP017 — 호스트 Python 3.10에도 돌게
FAKE = f"http://127.0.0.1:{cfg.FAKE_MODEL_PORT}"
CONTRACT = f"http://127.0.0.1:{h.ls.SERVER_PORT}/__contract"
KST = timezone(timedelta(hours=9))
WEEKDAY_KO = "월화수목금토일"

# 비우는 표(h.reset의 목록 밖) · 되돌리는 값
AI_RESET = """
truncate public.briefing_devices, public.weekly_summaries, public.user_questions cascade;
update public.profiles set alarm_voice_prefs = '{}'::jsonb;
"""
# 시험과 무관한 기반 표 — 덤프에서 뺌 (경우마다 h.reset이 같은 값으로 되돌리거나 예약 작업이 시각을 씀)
SKIP_TABLES = {"server_heartbeat", "server_routes", "server_route_users", "server_settings", "server_health", "server_health_events"}


# ---------------------------------------------------------------------------
# 경우
# ---------------------------------------------------------------------------


@dataclass
class Step:
    fn: str  # 함수 이름, "$sql"이면 body가 SQL
    user: str | None = "A"  # A · B · C, None(토큰 없음), "bad"(틀린 토큰), "service"(서비스 키), "legacy"(옛 service_role 키), "bdk_…"(기기 키)
    body: Any = None  # 값 · 함수(ctx) → 값
    raw: bytes | None = None  # 본문을 글자 그대로 (body 대신)
    method: str = "POST"
    on: str | None = None  # 이 단계만 정한 쪽("edge" · "server")이 처리 — 같은 시작 상태 만들기 · 교차 시험
    wait: bool = False  # 응답 뒤에 도는 작업(자동 정리)이 끝날 때까지 기다림
    during: tuple[float, str] | None = None  # (초, SQL) — 부르는 동안 그 초 뒤에 DB를 바꿈
    headers: dict[str, str] | None = None


def sql_step(statement: str | Callable[[Ctx], str]) -> Step:
    return Step("$sql", None, statement)


@dataclass
class AiCase:
    group: str
    name: str
    steps: list[Step]
    setup: str = ""  # 시작 상태 SQL — {A} {B} {C}는 시험 계정 id
    rules: list[dict] = field(default_factory=list)  # 가짜 모델 답 규칙 (fake_model.py)
    profile: str = "default"
    fallback: bool = True  # False = 서버의 대체 모델을 끔 (설계로 다른 부분을 빼고 나머지를 견줌)
    note: str = ""  # 알고 있는 · 설계로 다른 점 (다르면 같이 보여 줌)


@dataclass
class Ctx:
    side: str
    env: h.Env
    responses: list[tuple[int, Any]] = field(default_factory=list)

    def body(self, index: int = 0) -> dict:
        value = self.responses[index][1] if index < len(self.responses) else None
        return value if isinstance(value, dict) else {}

    def find(self, key: str) -> Any:
        """가장 최근 응답(오류면 error.details)에서 그 칸의 값"""
        for _, value in reversed(self.responses):
            if not isinstance(value, dict):
                continue
            if value.get(key) is not None:
                return value[key]
            details = (value.get("error") or {}).get("details") if isinstance(value.get("error"), dict) else None
            if isinstance(details, dict) and details.get(key) is not None:
                return details[key]
        return None


def user_ids() -> dict[str, str]:
    return {k: v[0] for k, v in h.USERS.items()}


def fill(statement: str) -> str:
    """{A} {B} {C}만 바꿈 (jsonb 글의 중괄호는 그대로)"""
    for key, value in user_ids().items():
        statement = statement.replace("{" + key + "}", value)
    return statement


# ---------------------------------------------------------------------------
# 호출 · 거두기
# ---------------------------------------------------------------------------


@dataclass
class AiEnv:
    base: h.Env
    legacy: str  # Edge 함수 안의 SUPABASE_SERVICE_ROLE_KEY(legacy JWT) — Edge의 첫 서버 키 ("legacy" 호출 · 그룹 안내 서명 확인)
    skew: float = 0.0  # DB 시계 − 호스트 시계 (초)


def _edge_service_role() -> str | None:
    """격리 스택 Edge 컨테이너의 SUPABASE_SERVICE_ROLE_KEY (로컬 시험 값, 화면에 안 찍음) — status의 SERVICE_ROLE_KEY와 다른 JWT"""
    name = h.DB_CONTAINER.replace("supabase_db_", "supabase_edge_runtime_")
    done = subprocess.run(
        ["docker", "inspect", "--format", "{{json .Config.Env}}", name], capture_output=True, text=True, encoding="utf-8"
    )
    if done.returncode != 0:
        return None
    env = dict(item.split("=", 1) for item in json.loads(done.stdout) if "=" in item)
    return env.get("SUPABASE_SERVICE_ROLE_KEY")


def setup_env() -> AiEnv:
    base = h.setup_env()
    legacy = _edge_service_role()
    if not legacy:
        raise SystemExit("Edge 컨테이너의 SUPABASE_SERVICE_ROLE_KEY를 못 읽음 — functions serve가 떠 있는지 확인")
    db_now = float(h.sql("select extract(epoch from clock_timestamp())"))
    return AiEnv(base=base, legacy=legacy, skew=db_now - time.time())


def server_secret() -> str:
    """서버(api.env)의 SUPABASE_SECRET_KEY — 그룹 안내 token 서명 확인에만 씀 (화면에 안 찍음)"""
    return h.clean_env.load_env_file(h.clean_env.API_ENV).get("SUPABASE_SECRET_KEY", "")


def _port_busy(message: object) -> bool:
    """Windows 임시 포트가 바닥남(다른 부하 시험 등) — 연결 자체를 못 한 것이라 다시 해도 됨"""
    return "10048" in str(message)


def _http(method: str, url: str, **kw: Any) -> tuple[int, Any, dict[str, str]]:
    for _ in range(60):
        status, body, headers = h.http(method, url, **kw)
        if not (status == 0 and _port_busy(body)):
            break
        time.sleep(2)
    return status, body, headers


def preflight(env: AiEnv, profile: str) -> list[str]:
    problems = []
    if _http("GET", FAKE + "/__log", timeout=5)[0] != 200:
        problems.append(f"가짜 모델 서버가 안 떠 있음 ({FAKE}) — python dev/contract/fake_model.py")
    status, body, _ = _http("GET", CONTRACT + "/idle", timeout=5)
    if status != 200:
        problems.append("서버 계약 주소(/__contract)가 없음 — dev/contract/serve_server.py로 띄웠는지 확인")
    env_file = h.HERE.parent / ".stack" / "supabase" / "functions" / ".env"
    marker = f"CONTRACT_AI_PROFILE={profile}"
    if not env_file.is_file() or marker not in env_file.read_text(encoding="utf-8").splitlines():
        problems.append(f"Edge 사본이 프로필 {profile}이 아님 — patch_edge_ai.py --profile {profile} 뒤 functions serve를 다시 띄울 것")
    if _http("POST", h.EDGE_BASE + "voice-session", headers={"apikey": env.base.anon}, body={}, timeout=60)[0] != 401:
        problems.append("Edge voice-session이 401을 안 줌 — functions serve가 떠 있는지 확인")
    return problems


def _headers_for(user: str | None, env: AiEnv) -> dict[str, str]:
    anon = env.base.anon
    if user is None:
        return {}
    if user == "bad":
        token = env.base.tokens["A"]
        return {"Authorization": f"Bearer {token[:-4]}AAAA", "apikey": anon}
    if user == "service":
        return {"Authorization": f"Bearer {env.base.secret}", "apikey": env.base.secret}
    if user == "legacy":
        return {"Authorization": f"Bearer {env.legacy}", "apikey": env.legacy}
    if user in env.base.tokens:
        return {"Authorization": f"Bearer {env.base.tokens[user]}", "apikey": anon}
    return {"Authorization": f"Bearer {user}", "apikey": anon}  # 기기 키 · 모양이 틀린 키


def _body_bytes(body: Any) -> bytes:
    """앱(JSON.stringify)처럼 — 짝 없는 서러게이트는 \\uXXXX 이스케이프로 보냄"""
    text = json.dumps(body, ensure_ascii=False)
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError:
        return json.dumps(body).encode("ascii")


def _call(side: str, step: Step, body: Any, env: AiEnv) -> tuple[int, Any]:
    url = (h.EDGE_BASE if side == "edge" else h.SERVER_BASE) + step.fn
    headers = {**_headers_for(step.user, env), **(step.headers or {})}
    if step.raw is not None:
        data: bytes | None = step.raw
    else:
        data = None if body is None else _body_bytes(body)
    request = urllib.request.Request(url, data=data, method=step.method, headers=headers)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    for _ in range(60):
        try:
            with h.OPENER.open(request, timeout=120) as res:
                status, raw = res.status, res.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as err:
            status, raw = err.code, err.read().decode("utf-8", "replace")
        except OSError as err:
            if _port_busy(err):
                time.sleep(2)
                continue
            raise RuntimeError(f"{side} {step.fn} 연결 실패: {err}") from err
        break
    else:
        raise RuntimeError(f"{side} {step.fn}: 임시 포트가 계속 바닥남")
    try:
        return status, json.loads(raw) if raw else None
    except ValueError:
        return status, raw


def _model_log() -> list[dict]:
    status, log, _ = _http("GET", FAKE + "/__log", timeout=10)
    if status != 200 or not isinstance(log, list):  # 못 읽으면 양쪽 모두 빈 목록으로 "같음"이 되므로 틀 오류
        raise RuntimeError(f"가짜 모델 기록을 못 읽음 {status} {str(log)[:200]}")
    return log


def _wait_background(side: str) -> None:
    """뒤에서 도는 작업이 끝날 때까지 — 가짜 모델 요청이 3초 동안 안 늘고, 처리 중(RUNNING) 대화가 없고, 서버는 뒤 작업 0 (최대 90초)"""
    quiet_since, last = time.monotonic(), -1
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        time.sleep(0.5)
        count = len(_model_log())
        running = int(
            h.sql(
                "select count(*) from public.conversation_sessions where server_state->'commit'->>'status' = 'RUNNING' and (server_state->'commit'->>'started_at')::timestamptz > now() - interval '60 seconds'"
            )
        )
        busy = 0
        if side == "server":
            status, body, _ = _http("GET", CONTRACT + "/idle", timeout=5)
            busy = body.get("busy", 0) if status == 200 else 1
        if count != last or running or busy:
            quiet_since, last = time.monotonic(), count
        elif time.monotonic() - quiet_since >= 3:
            return


_TABLES: list[str] = []


def tables() -> list[str]:
    if not _TABLES:
        names = h.sql(
            "select string_agg(table_name, ',' order by table_name) from information_schema.tables where table_schema = 'public' and table_type = 'BASE TABLE'"
        ).split(",")
        _TABLES.extend(t for t in names if t not in SKIP_TABLES)
    return _TABLES


def dump_all() -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    names = tables()
    for start in range(0, len(names), 40):
        selects = ", ".join(
            f"'{t}', (select coalesce(json_agg(row_to_json(x)), '[]'::json) from public.{t} x)"
            for t in names[start : start + 40]
        )
        out.update(h.sql_json(f"select json_build_object({selects});"))
    return out


def run_side(side: str, case: AiCase, env: AiEnv) -> dict[str, Any]:
    if any(step.user == "legacy" for step in case.steps):  # functions serve가 다시 떴으면 바뀐 키
        env.legacy = _edge_service_role() or env.legacy
    started = time.time() + env.skew
    h.reset()
    h.sql(fill(AI_RESET + case.setup))
    status, body, _ = _http(
        "POST", CONTRACT + "/reset", body={"profile": case.profile, "fallback": case.fallback}, timeout=60
    )
    if status != 200:
        raise RuntimeError(f"서버 상태 비우기 실패 {status} {str(body)[:200]}")
    _http("POST", FAKE + "/__script", body={"rules": case.rules}, timeout=10)
    h.expo_reset()
    ctx = Ctx(side=side, env=env.base)
    steps: list[dict[str, Any]] = []
    for step in case.steps:
        if step.fn == "$sql":
            statement = step.body(ctx) if callable(step.body) else step.body
            h.sql(fill(statement))
            continue
        used = step.on or side
        body = step.body(ctx) if callable(step.body) else step.body
        worker = None
        if step.during is not None:
            delay, statement = step.during

            def later(delay: float = delay, statement: str = statement) -> None:
                time.sleep(delay)
                h.sql(fill(statement))

            worker = threading.Thread(target=later, daemon=True)
            worker.start()
        status, payload = _call(used, step, body, env)
        if worker is not None:
            worker.join()
        if step.wait:
            _wait_background(used)
        ctx.responses.append((status, payload))
        steps.append({"fn": step.fn, "status": status, "body": payload, "_side": used})
    model = _model_log()
    expo = h.expo_view()
    rows = dump_all()
    return {
        "steps": steps,
        "db": rows,
        "model": model,
        "expo": (expo or {}).get("messages") or [],
        "_window": (started, time.time() + env.skew),
    }


# ---------------------------------------------------------------------------
# 정규화 (README "AI 정규화"의 목록과 같아야 함)
# ---------------------------------------------------------------------------

ISO_RE = re.compile(
    r"(?<!\d)(\d{4})-(\d{2})-(\d{2})([T ])(\d{2}):(\d{2})(?::(\d{2})(\.\d+)?)?(Z|[+-]\d{2}(?::?\d{2})?)"
)
TOKEN_RE = re.compile(r"\d{13}\.[0-9a-f]{64}")
# 지금에서 이만큼(초) 떨어진 시각을 "지금+N초"로 — 그 밖의 시각은 글자 그대로 견줌 (README "AI 정규화")
#   0 · 30 · 60 · 600: 함수가 쓰는 시각 · 잠금 시각 / 604800: 새 모임 초대 코드 만료(7일)
#   그 밖의 값은 그 경우의 SQL이 "now() - interval" · "started_at - interval"로 옮긴 만큼만 (case_offsets)
OFFSETS = (0, 30, 60, 600, 604800)
SHIFT_RE = re.compile(r"(?:now\(\)|started_at)\s*-\s*interval\s+'(\d+)\s+(second|minute|hour|day)s?'")
UNITS = {"second": 1, "minute": 60, "hour": 3600, "day": 86400}
SLACK = 3.0


def _spoken(hour: int, minute: int) -> str:
    part = "밤" if hour == 0 else "새벽" if hour < 6 else "오전" if hour < 12 else "낮" if hour == 12 else "오후"
    return f"{part} {hour % 12 or 12}시{'' if minute == 0 else f' {minute}분'}"


def _epoch(m: re.Match) -> float | None:
    y, mo, d, _, hh, mi, ss, frac, zone = m.groups()
    try:
        if zone == "Z":
            tz = UTC
        else:
            sign = 1 if zone[0] == "+" else -1
            digits = zone[1:].replace(":", "")
            tz = timezone(sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:] or 0)))
        value = datetime(int(y), int(mo), int(d), int(hh), int(mi), int(ss or 0), tzinfo=tz)
    except ValueError:
        return None
    return value.timestamp() + float(frac or 0)


class Normalizer:
    def __init__(self, window: tuple[float, float], fixed_times: frozenset[float] = frozenset(), offsets: tuple[int, ...] = OFFSETS) -> None:
        self.start, self.end = window
        self.offsets = offsets
        self.fixed_times = fixed_times  # 경우가 글자로 정한 시각 — 지금 근처여도 바꾸지 않음
        self.minutes: list[tuple[str, str]] = []
        t = datetime.fromtimestamp(self.start - 60, KST).replace(second=0, microsecond=0)
        last = datetime.fromtimestamp(self.end + SLACK, KST)
        while t <= last:
            wd = WEEKDAY_KO[t.weekday()]
            clock, spoken = f"{t:%H:%M}", _spoken(t.hour, t.minute)
            label = f"{t.month}월 {t.day}일({wd})"
            for value in (clock, spoken):
                self.minutes.append((f"{label} {value}", "<지금 날짜 · 시각>"))
                self.minutes.append((f"{t:%Y-%m-%d}({wd}) {value}", "<지금 날짜 · 시각>"))
            self.minutes.append((f"Now: {t:%Y-%m-%d} {clock}", "Now: <지금 날짜 · 시각>"))
            t += timedelta(minutes=1)
        self.minutes.sort(key=lambda pair: -len(pair[0]))  # 긴 것부터 ("오전 11시"가 "오전 11시 1분"의 앞부분을 먹지 않게)

    def offset_of(self, epoch: float) -> int | None:
        for offset in self.offsets:
            if self.start - SLACK <= epoch - offset <= self.end + SLACK:
                return offset
        return None

    def _iso(self, m: re.Match) -> str:
        zone = m.group(9)
        value = _epoch(m)
        if value is None or value in self.fixed_times:
            return m.group(0)
        offset = self.offset_of(value)
        if offset is None:
            return m.group(0)
        text = m.group(0)
        if zone == "+00:00":  # DB(row_to_json)가 쓰는 모양 — 소수 자리 수가 값에 따라 달라 지움
            text = re.sub(r"\.\d+(?=\+00:00$)", "", text)
        shape = re.sub(r"\d", "#", text)  # 글자 모양(자리 수 · 시간대 표기)은 남겨 다르면 드러나게
        return f"<지금{f'{offset:+d}초' if offset else ''} {shape}>"

    def text(self, value: str) -> str:
        value = ISO_RE.sub(self._iso, value)
        for found, mark in self.minutes:
            if found in value:
                value = value.replace(found, mark)
        return value

    def walk(self, value: Any) -> Any:
        if isinstance(value, dict):
            return {k: self.walk(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.walk(v) for v in value]
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, int) and not isinstance(value, bool) and value > 10**12:  # epoch ms (refresh_at 등)
            offset = self.offset_of(value / 1000)
            if offset is not None:
                return f"<지금ms{f'{offset:+d}초' if offset else ''}>"
        return value


def _token_mark(body: Any, side: str, env: AiEnv, norm: Normalizer) -> Any:
    """group-status-device 응답의 서명(token = 발급 시각.HMAC) → 그 응답을 준 쪽의 서버 키로 맞는지만"""
    if not isinstance(body, dict) or not isinstance(body.get("token"), str) or not isinstance(body.get("text"), str):
        return body
    token = body["token"]
    if not TOKEN_RE.fullmatch(token):
        return body
    issued = token.split(".")[0]
    def signed(secret: str) -> bool:
        return any(
            hmac.new(secret.encode(), f"{uid}\n{issued}\n{body['text']}".encode(), hashlib.sha256).hexdigest()
            == token.split(".")[1]
            for uid in user_ids().values()
        )

    ok = signed(env.legacy if side == "edge" else server_secret())
    if not ok and side == "edge":  # functions serve가 다시 뜨면 컨테이너의 키가 바뀜 — 새로 읽어 한 번 더
        env.legacy = _edge_service_role() or env.legacy
        ok = signed(env.legacy)
    when = "지금" if norm.offset_of(int(issued) / 1000) == 0 else issued
    return {**body, "token": f"<서명 {'맞음' if ok else '틀림'} · 발급 {when}>"}


def _mask_row(table: str, row: dict) -> dict:
    if table == "profiles":  # 시험 계정을 만든 때 · 되돌린 때
        row = {**row, "created_at": "<계정>", "updated_at": "<계정>"}
    if table == "groups" and row.get("invite_code"):  # DB가 만드는 무작위 초대 코드
        row = {**row, "invite_code": "<초대 코드>"}
    if table == "ai_calls":
        row = dict(row)
        latency = row.get("latency_ms")
        if isinstance(latency, int) and latency >= 0:
            row["latency_ms"] = "<ms>"
        if str(row.get("model", "")).startswith("gemini"):  # Edge는 Gemini 단가표가 없어 NULL, 서버는 계산 (설계로 다름)
            row["cost_usd"] = "<Gemini 비용: 비교 안 함>"
    return row


def _made_order(row: dict) -> tuple[str, str, str]:
    return tuple(str(row.get(k) or "") for k in ("created_at", "started_at", "updated_at"))  # type: ignore[return-value]


def normalize(
    result: dict[str, Any], env: AiEnv, fixed: set[str], fixed_times: frozenset[float], offsets: tuple[int, ...]
) -> dict[str, Any]:
    norm = Normalizer(result["_window"], fixed_times, offsets)
    steps = []
    for step in result["steps"]:
        body = _token_mark(step["body"], step["_side"], env, norm)
        steps.append({"fn": step["fn"], "status": step["status"], "body": norm.walk(body)})
    db = {  # 먼저 만든 차례(정규화 전 값)로 늘어놓음 — 정규화 뒤 내용이 같은 줄은 이 차례를 지킴 (안정 정렬)
        table: [norm.walk(_mask_row(table, row)) for row in sorted(rows, key=_made_order)]
        for table, rows in result["db"].items()
    }
    model = [
        {k: norm.walk(v) for k, v in request.items() if k != "seq"} for request in result["model"]
    ]
    expo = norm.walk(result["expo"])

    # 새 id는 처음 나온 칸 이름별로 번호 — 한쪽에 줄이 더 있어도(ai_calls 등) 다른 칸의 번호가 밀리지 않게
    mapping: dict[str, str] = {}
    counts: dict[str, int] = {}

    def assign(value: Any, name: str = "id") -> None:
        if isinstance(value, dict):
            for k, v in value.items():
                assign(v, k)
        elif isinstance(value, list):
            for v in value:
                assign(v, name)
        elif isinstance(value, str):
            for found in h.UUID_RE.findall(value):
                if found not in fixed and found not in mapping:
                    counts[name] = counts.get(name, 0) + 1
                    mapping[found] = f"<새 {name} {counts[name]}>"

    def key_of(row: dict) -> str:
        return h.UUID_RE.sub(
            lambda m: m.group(0) if m.group(0) in fixed else "<uuid>",
            json.dumps(row, sort_keys=True, ensure_ascii=False),
        )

    def call_key(row: dict) -> tuple[str, str, str]:  # 호출 줄은 지점 · 답 번호 차례 (부른 차례와 비슷하게 맞춰 견주기 쉽게)
        return (str(row.get("point")), str(row.get("request_id") or "~"), key_of(row))

    for table in sorted(db):
        db[table] = sorted(db[table], key=call_key if table == "ai_calls" else key_of)
        for row in db[table]:
            assign(row)
    assign([s["body"] for s in steps])
    assign(model)

    def swap(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: swap(v) for k, v in value.items()}
        if isinstance(value, list):
            return [swap(v) for v in value]
        if isinstance(value, str):
            return h.UUID_RE.sub(lambda m: mapping.get(m.group(0), m.group(0)), value)
        return value

    return {"steps": swap(steps), "db": swap(db), "model": swap(model), "expo": swap(expo)}


def _case_text(case: AiCase) -> str:
    """경우가 글자로 정한 것 (시작 상태 · 고정 본문 · 모델 답 규칙)"""
    text = case.setup + json.dumps(
        [[s.body if not callable(s.body) else None, s.user] for s in case.steps], ensure_ascii=False, default=str
    )
    return text + json.dumps(case.rules, ensure_ascii=False)


def case_offsets(case: AiCase) -> tuple[int, ...]:
    statements = [case.setup]
    statements += [s.body for s in case.steps if s.fn == "$sql" and isinstance(s.body, str)]
    statements += [s.during[1] for s in case.steps if s.during is not None]
    shifted = {-int(n) * UNITS[unit] for n, unit in SHIFT_RE.findall("\n".join(statements))}
    return OFFSETS + tuple(sorted(shifted - set(OFFSETS), reverse=True))


def fixed_times(case: AiCase) -> frozenset[float]:
    import cases_ai

    found = {_epoch(m) for m in ISO_RE.finditer(_case_text(case))}
    return frozenset(t for t in found if t is not None) | frozenset(cases_ai.FIXED_TIMES)


def fixed_ids(case: AiCase) -> set[str]:
    text = _case_text(case)
    # 부르는 쪽이 함수로 만드는 본문 속 고정 id(client_turn_id 등)는 cases_ai.FIXED에 모음
    import cases_ai

    return h.fixed_ids(set(h.UUID_RE.findall(fill(text))) | cases_ai.FIXED)


def compare(case: AiCase, env: AiEnv, *, edge_first: bool) -> tuple[list[str], dict, dict]:
    order = ["edge", "server"] if edge_first else ["server", "edge"]
    raw = {side: run_side(side, case, env) for side in order}
    fixed, times = fixed_ids(case), fixed_times(case)
    offsets = case_offsets(case)
    edge, server = (normalize(raw[side], env, fixed, times, offsets) for side in ("edge", "server"))
    return h.diff(edge, server, limit=40), edge, server


def _summary(edge: dict, server: dict) -> str:
    statuses = ",".join(
        str(a["status"]) if a["status"] == b["status"] else f"{a['status']}/{b['status']}"
        for a, b in zip(edge["steps"], server["steps"], strict=False)
    )
    models = f"{len(edge['model'])}" if len(edge["model"]) == len(server["model"]) else f"{len(edge['model'])}/{len(server['model'])}"
    rows = " ".join(
        f"{name}{len(edge['db'].get(table, []))}"
        for table, name in (
            ("conversation_sessions", "대화"),
            ("ai_calls", "호출"),
            ("todos", "할일"),
            ("daily_records", "기록"),
            ("daily_journals", "일기"),
            ("weekly_summaries", "주간"),
            ("wake_scripts", "대본"),
        )
        if edge["db"].get(table)
    )
    return f"{statuses} 모델:{models}" + (f" {rows}" if rows else "")


def run(groups: list[str], only: str, profile: str, out: str) -> int:
    """AI 그룹 실행 → 틀 오류 수"""
    import cases_ai

    sys.stdout.reconfigure(errors="backslashreplace")  # 모델 요청에 짝 없는 서러게이트가 있어도 다른 곳을 찍게
    cases = cases_ai.load()
    picked = [c for c in cases if c.group in groups and only in c.name]
    skipped = [c for c in picked if c.profile != profile]
    picked = [c for c in picked if c.profile == profile]
    if not picked:
        print(f"AI 경우 없음 (프로필 {profile}, 다른 프로필이라 뺀 수 {len(skipped)})")
        return 0
    env = setup_env()
    problems = preflight(env, profile)
    if problems:
        print("\n".join(problems))
        return len(picked)
    print(f"\nAI 계약 시험 — {len(picked)}경우 (프로필 {profile}, DB 시계 차이 {env.skew:+.1f}초)")
    report: list[dict] = []
    totals: dict[str, list[int]] = {}
    started = time.time()
    for i, case in enumerate(picked):
        counts = totals.setdefault(case.group, [0, 0, 0])
        began = time.time()
        try:
            diffs, edge, server = compare(case, env, edge_first=(i % 2 == 0))
        except Exception as exc:  # 틀 자체의 오류는 경우를 건너뛰고 기록
            counts[2] += 1
            print(f"ERROR  {case.group}/{case.name}: {type(exc).__name__}: {str(exc)[:600]}", flush=True)
            report.append({"group": case.group, "name": case.name, "result": "error", "detail": str(exc)[:2000]})
            continue
        counts[1 if diffs else 0] += 1
        took = time.time() - began
        print(f"{'다름' if diffs else '같음'}  {case.group}/{case.name}  [{_summary(edge, server)} {took:.0f}초]", flush=True)
        if diffs:
            if case.note:
                print(f"       설명: {case.note}")
            for line in diffs[:16]:
                print(f"       {line}")
            if len(diffs) > 16:
                print(f"       … 다른 곳 {len(diffs)}곳{' 이상' if len(diffs) >= 40 else ''} (--out 파일에 전부)")
        report.append(
            {
                "group": case.group,
                "name": case.name,
                "result": "diff" if diffs else "same",
                "note": case.note,
                "diffs": diffs,
                "edge": edge,
                "server": server,
            }
        )
    print(f"\n{'그룹':<14}{'같음':>6}{'다름':>6}{'틀 오류':>8}")
    for group, (same, diff, error) in totals.items():
        print(f"{group:<16}{same:>6}{diff:>6}{error:>8}")
    sums = [sum(v[i] for v in totals.values()) for i in range(3)]
    print(
        f"AI 합계 {sums[0]}/{len(picked)} 같음 · 다름 {sums[1]} · 틀 오류 {sums[2]} ({time.time() - started:.0f}초)"
        + (f" · 다른 프로필이라 뺀 경우 {len(skipped)}" if skipped else "")
    )
    if out:
        with open(out, "w", encoding="utf-8", errors="backslashreplace") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=1)
    return sums[2]
