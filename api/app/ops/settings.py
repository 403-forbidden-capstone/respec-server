"""운영 지표 설정 — `OPS_*` 환경 변수 (core/config.py를 안 건드리려고 따로 읽음)"""

import hashlib
import hmac
import logging
import re

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

log = logging.getLogger("respec.ops")

MIN_KEY_LENGTH = 24  # 짧은 열쇠는 없는 것으로 봄 (openssl rand -hex 32 = 64글자)
# 서버 키에서 내부 토큰을 만들 때 쓰는 이름표 — deploy/ops/respec_ops_host.py와 같아야 함 (tests/ops/test_host_report.py가 대조)
INTERNAL_LABEL = b"respec-ops-ingest-v1"
_UUID = re.compile(r"^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$")


class OpsSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="OPS_", extra="ignore", env_ignore_empty=True, hide_input_in_errors=True
    )

    # OPS_KEY — X-Ops-Key (GitHub Action · 서버끼리)
    key: SecretStr | None = None
    # OPS_ALLOWED_USER_IDS — 팀 로그인 토큰 허용 목록(쉼표로 나눈 Supabase 계정 id)
    allowed_user_ids: str | None = None
    # OPS_API_URL — scheduler가 api를 부르는 주소(compose 서비스 이름)
    api_url: str = "http://api:8000"

    def summary_key(self) -> str | None:
        if self.key is None:
            return None
        value = self.key.get_secret_value().strip()
        if len(value) < MIN_KEY_LENGTH:
            log.warning("OPS_KEY가 %d글자보다 짧아 쓰지 않음", MIN_KEY_LENGTH)
            return None
        return value

    def allowed_ids(self) -> frozenset[str]:
        items = (s.strip().lower() for s in (self.allowed_user_ids or "").split(","))
        return frozenset(s for s in items if _UUID.match(s))


def internal_token(secret_key: str) -> str:
    """/ops/ingest용 — 같은 api.env를 읽는 쪽(api · scheduler · 호스트 타이머)만 만들 수 있고, 서버 키 자체는 안 보냄"""
    return hmac.new(secret_key.strip().encode(), INTERNAL_LABEL, hashlib.sha256).hexdigest()
