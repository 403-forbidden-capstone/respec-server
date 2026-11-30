"""tests/talk 공통 — 프로세스 전역 상태(사용량 관문의 보낸 기록)를 시험마다 비움"""

import pytest

from app.talk import quota


@pytest.fixture(autouse=True)
def _fresh_quota_log(monkeypatch):
    monkeypatch.setattr(quota, "_shared_log", quota.QuotaLog())
