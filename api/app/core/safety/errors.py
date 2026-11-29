"""안전장치가 호출을 막았을 때의 예외 — 부르는 쪽이 자기 대체(503 안내 · P80 · 직접 입력 값)로 바꿈"""


class SafetyError(Exception):
    """보내지 않음. name = 어느 호출인지 (좌표 · 검색어 같은 값은 안 담음)"""

    def __init__(self, name: str) -> None:
        super().__init__(f"{type(self).__name__}: {name}")
        self.name = name


class CircuitOpen(SafetyError):
    """차단기가 열려 있음 — 계속 실패 중이라 잠시 안 부름"""


class Overloaded(SafetyError):
    """동시 수가 꽉 차고 줄도 꽉 참(또는 줄에서 시간 안에 차례가 안 옴)"""


class BudgetExceeded(SafetyError, TimeoutError):
    """요청 전체 마감에 남은 시간이 없음 — 시간 초과처럼 다룸"""
