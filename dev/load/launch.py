"""부하 · 장애 시험에서만 쓰는 컨테이너 시작 파일 — 카카오 · Expo 주소(코드에 박혀 있음)만 가짜로 바꾼 뒤 api 또는 scheduler를 띄움.
운영 이미지의 코드는 안 고침. compose.load.yml이 /load로 붙여 `python /load/launch.py api|scheduler`로 부름."""

import os
import sys

sys.path.insert(0, "/srv")

from app import kakao  # noqa: E402
from app.shared import push  # noqa: E402

BASE = os.environ["LOAD_FAKE_BASE"]
for name in ("LOCAL_KEYWORD_URL", "COORD2ADDRESS_URL", "TRANSIT_URL", "WALK_URL", "CAR_URL"):
    old = getattr(kakao, name)
    new = f"{BASE}/kakao/{name.lower()}"
    setattr(kakao, name, new)
    if hasattr(kakao, "CALL_NAMES"):
        kakao.CALL_NAMES[new] = kakao.CALL_NAMES[old]
push.EXPO_PUSH_URL = f"{BASE}/expo/send"
push.EXPO_RECEIPTS_URL = f"{BASE}/expo/receipts"

if sys.argv[1:] == ["scheduler"]:
    from app.scheduler import main

    sys.exit(main())

import uvicorn  # noqa: E402

uvicorn.run("app.main:create_app", factory=True, host="0.0.0.0", port=8000, access_log=False)
