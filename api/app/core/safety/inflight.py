"""처리 중인 요청 수 상한 — 전체 · 사용자마다. 줄을 세우지 않고 바로 거절 (limiter.py는 바깥 호출용이고 줄을 섬)

본문이 큰 요청은 본문을 읽기 **전에** 자리를 잡아야 메모리에 쌓이지 않음. 잡은 쪽은 어떻게 끝나든(오류 · 취소 포함)
`finally`에서 release. 판정과 기록 사이에 await가 없어 같은 이벤트 루프의 동시 요청도 상한을 못 넘음.
"""


class InFlightCap:
    def __init__(self, total: int, per_user: int) -> None:
        self.total = total
        self.per_user = per_user
        self._users: dict[str, int] = {}  # 사용자 → 처리 중인 수 (0이 되면 지움)

    @property
    def active(self) -> int:
        return sum(self._users.values())

    def take(self, user_id: str) -> str | None:
        """자리를 잡으면 None, 못 잡으면 걸린 상한 — "user"(이 사용자 몫) · "total"(전체)"""
        mine = self._users.get(user_id, 0)
        if mine >= self.per_user:
            return "user"
        if self.active >= self.total:
            return "total"
        self._users[user_id] = mine + 1
        return None

    def release(self, user_id: str) -> None:
        """take가 None을 돌려준 요청만 부름"""
        left = self._users.get(user_id, 0) - 1
        if left > 0:
            self._users[user_id] = left
        else:
            self._users.pop(user_id, None)
