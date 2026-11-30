"""바깥 호출 재기 — httpx의 send 한 곳을 감싸서 이름 · 걸린 시간 · 결과만 셈 (주소 쿼리 · 머리글 · 본문은 안 봄)

한 곳에서 감싸는 이유: 카카오 · 푸시 · 예측 서버를 부르는 파일이 여럿이고 클라이언트를 저마다 만듦(push.py · plan.py …).
새로 생기는 호출(LLM 관문 등)도 코드를 안 고쳐도 재짐. 감시 자신의 호출은 요청 확장 값 SKIP으로 뺌.
예측은 "불렀지만 원래 계산으로 떨어진 것"까지 세려고 두 함수를 감쌈 — 이름이 바뀌면 tests/ops/test_instrument.py가 실패함.
재는 코드의 오류는 삼킴 (지표 때문에 호출이 깨지면 안 됨).
"""

import asyncio
import functools
import importlib
import logging
import time
from typing import Any

import httpx

from .registry import Registry

log = logging.getLogger("respec.ops")

SKIP = "respec_ops_skip"

_KAKAO = {
    ("dapi.kakao.com", "/v2/local/search/keyword.json"): "kakao_search",
    ("dapi.kakao.com", "/v2/local/geo/coord2address.json"): "kakao_address",
    ("dapi.kakao.com", "/v2/routing/publictraffic"): "kakao_transit",
    ("dapi.kakao.com", "/v2/routing/walk"): "kakao_walk",
    ("apis-navi.kakaomobility.com", "/v1/directions"): "kakao_car",
}
# (모듈, 함수, 예측 종류) — 결과가 None이면 원래 계산으로 떨어진 것
PREDICT_FUNCTIONS = (
    ("app.shared.plan", "request_ml_prediction", "c1w4"),
    ("app.shared.survey_pure_prep", "request_v2", "pure_prep_v2"),
)

Origin = tuple[str, int]

_state: dict[str, Any] = {"registry": None, "supabase": None, "ml": None}
_originals: dict[tuple[Any, str], Any] = {}


def _origin(url: httpx.URL) -> Origin:
    return url.host, url.port or (443 if url.scheme == "https" else 80)


def _origin_of(raw: str | None) -> Origin | None:
    if not raw:
        return None
    try:
        url = httpx.URL(raw.strip())
    except (httpx.InvalidURL, ValueError):
        return None
    return _origin(url) if url.host else None


def classify(url: httpx.URL, *, supabase: Origin | None, ml: Origin | None) -> str:
    host, path = url.host, url.path
    if path.endswith("/predict") and (_origin(url) == ml or host == "prepare-ml"):
        return "predict"
    if name := _KAKAO.get((host, path)):
        return name
    if host.endswith(("kakao.com", "kakaomobility.com")):
        return "kakao_other"
    if host == "exp.host":
        if path.endswith("/push/send"):
            return "push_send"
        if path.endswith("/push/getReceipts"):
            return "push_receipts"
    if host == "generativelanguage.googleapis.com":  # LLM 관문이 서버에 생기면 여기로 셈
        return "llm_gemini"
    if host == "api.anthropic.com":
        return "llm_claude"
    if supabase is not None and _origin(url) == supabase:
        return "supabase"
    return "other"


def _code_of(exc: BaseException) -> int:
    # CancelledError: asyncio.wait_for의 시간 제한(예측 서버 1.5초 등)이 send를 끊은 경우
    if isinstance(exc, httpx.TimeoutException | asyncio.CancelledError | TimeoutError):
        return -1
    if isinstance(exc, httpx.TransportError):
        return -2
    return 0


def _name_of(request: httpx.Request) -> str | None:
    try:
        if _state["registry"] is None or request.extensions.get(SKIP):
            return None
        return classify(request.url, supabase=_state["supabase"], ml=_state["ml"])
    except Exception:  # noqa: BLE001
        return None


def _record(name: str, code: int, started: float) -> None:
    try:
        _state["registry"].upstream(name, code, (time.perf_counter() - started) * 1000)
    except Exception:  # noqa: BLE001
        log.debug("바깥 호출 기록 실패", exc_info=False)


def _patch(owner: Any, name: str, wrapper_of: Any) -> None:
    if (owner, name) in _originals:
        return
    original = getattr(owner, name, None)
    if original is None:
        log.warning("지표를 붙일 함수가 없음: %s.%s", getattr(owner, "__name__", owner), name)
        return
    _originals[(owner, name)] = original
    setattr(owner, name, functools.wraps(original)(wrapper_of(original)))


def _async_send(original: Any) -> Any:
    async def send(self: httpx.AsyncClient, request: httpx.Request, *args: Any, **kwargs: Any):
        name = _name_of(request)
        if name is None:
            return await original(self, request, *args, **kwargs)
        started = time.perf_counter()
        try:
            response = await original(self, request, *args, **kwargs)
        except BaseException as exc:
            _record(name, _code_of(exc), started)
            raise
        _record(name, response.status_code, started)
        return response

    return send


def _sync_send(original: Any) -> Any:
    def send(self: httpx.Client, request: httpx.Request, *args: Any, **kwargs: Any):
        name = _name_of(request)
        if name is None:
            return original(self, request, *args, **kwargs)
        started = time.perf_counter()
        try:
            response = original(self, request, *args, **kwargs)
        except BaseException as exc:
            _record(name, _code_of(exc), started)
            raise
        _record(name, response.status_code, started)
        return response

    return send


def _predicting(kind: str) -> Any:
    def wrapper_of(original: Any) -> Any:
        async def call(*args: Any, **kwargs: Any):
            started = time.perf_counter()
            result = await original(*args, **kwargs)
            try:
                if _state["registry"] is not None:
                    elapsed = (time.perf_counter() - started) * 1000
                    _state["registry"].predict(kind, result is not None, elapsed)
            except Exception:  # noqa: BLE001
                log.debug("예측 기록 실패", exc_info=False)
            return result

        return call

    return wrapper_of


def install(registry: Registry, *, supabase_url: str | None, ml_url: str | None) -> None:
    """프로세스에서 한 번 감쌈. 다시 부르면 기록할 곳만 바뀜"""
    _state.update(registry=registry, supabase=_origin_of(supabase_url), ml=_origin_of(ml_url))
    _patch(httpx.AsyncClient, "send", _async_send)
    _patch(httpx.Client, "send", _sync_send)
    for module_name, function, kind in PREDICT_FUNCTIONS:
        _patch(importlib.import_module(module_name), function, _predicting(kind))


def uninstall() -> None:
    """시험이 원래대로 되돌림"""
    for (owner, name), original in _originals.items():
        setattr(owner, name, original)
    _originals.clear()
    _state.update(registry=None, supabase=None, ml=None)
