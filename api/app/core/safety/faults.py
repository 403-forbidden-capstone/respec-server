"""실패 종류 — 다시 할지(429 · 5xx · 연결 끊김만) · 차단기에 실패로 셀지(여기에 시간 초과를 더함)를 가름

그 밖의 4xx(키 틀림 · 잘못된 요청)는 상대가 살아서 답한 것이라 실패로 안 셈 — 설정 오류로 차단기가 열려 원인이 가려지지 않게.
"""

from dataclasses import dataclass
from enum import Enum

import httpx


class Kind(Enum):
    TIMEOUT = "timeout"
    CONNECTION = "connection"
    RATE_LIMITED = "rate_limited"
    SERVER = "server"


@dataclass(frozen=True)
class Fault:
    kind: Kind
    retry_after: float | None = None  # 상대가 알려 준 기다릴 시간(초)

    @property
    def retryable(self) -> bool:
        return self.kind is not Kind.TIMEOUT


def retry_after_seconds(value: str | None) -> float | None:
    """Retry-After 머리글의 초. 날짜 꼴 · 이상한 값은 None"""
    try:
        seconds = float(value) if value else None
    except ValueError:
        return None
    return seconds if seconds is not None and 0 <= seconds < float("inf") else None


def status_fault(status: int, retry_after: str | None = None) -> Fault | None:
    if status == 429:
        return Fault(Kind.RATE_LIMITED, retry_after_seconds(retry_after))
    if status >= 500:
        return Fault(Kind.SERVER, retry_after_seconds(retry_after))
    return None


def response_fault(response: object) -> Fault | None:
    """httpx.Response 모양(status_code · headers)"""
    headers = getattr(response, "headers", None)
    sent = headers.get("retry-after") if headers is not None else None
    return status_fault(getattr(response, "status_code", 0), sent)


def exception_fault(exc: BaseException) -> Fault | None:
    """호출이 던진 예외. 요청을 만들다 난 오류(주소 · 글자)처럼 상대와 무관한 것은 None"""
    if isinstance(exc, TimeoutError | httpx.TimeoutException):
        return Fault(Kind.TIMEOUT)
    # 연결 실패 · 도중에 끊김 (httpx: ConnectError · ReadError · WriteError · RemoteProtocolError)
    if isinstance(exc, httpx.NetworkError | httpx.RemoteProtocolError | httpx.ProxyError | ConnectionError):
        return Fault(Kind.CONNECTION)
    return None
