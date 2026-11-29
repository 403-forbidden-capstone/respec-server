"""안전장치 값 — 이 파일 한 곳 (아티팩트 "안전장치 설계" 표의 처음 값). 바꾸려면 여기를 고쳐 배포.

값은 기준선(11/28)에서 고른 출발점이고 부하 시험 · 장애 연습(완결점 단계 3)에서 재고 고침.
표의 줄 가운데 코드가 아닌 곳에 값이 있는 것: 컨테이너 메모리 한도(`deploy/compose.yml`) · 요청 본문 1MB(nginx `client_max_body_size`) ·
예약 작업 하트비트(`app/scheduler.py`) · pg_cron 이어받기 · AWS 경보(본 레포 · 콘솔).
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Policy:
    """바깥 호출 한 종류의 안전장치"""

    timeout: float  # 시도 하나의 시간 제한(초) — 요청 전체 마감이 더 짧으면 남은 시간만
    retries: int = 0  # 429 · 5xx · 연결 끊김만 다시 (시간 초과는 안 함)
    breaker: bool = False  # 계속 실패하면 잠시 안 부르고 바로 대체
    limit: str | None = None  # 동시 수 묶음 이름 (LIMITS)
    # 시간이 지나면 이 모듈이 기다림을 끝냄(시도는 안 끊고 버려 둠). False = 시도가 넘겨받은 httpx timeout만으로 끝남
    wall_clock: bool = True


# --- 늦음 (호출마다 시간 제한) · 잠깐 오류 (재시도) ---
# DB · 카카오는 요청이 많이 겹칠 수 있는 공용 연결 풀의 호출이라 wall_clock 끔 — 바깥에서 끊거나 버려 두고 다음을 보내면
# httpcore가 "연결 중" 자리를 영영 남겨 풀이 막힘(공용 풀 = DB · 카카오 · 로그인 확인). 시간 제한은 httpx 동작마다
KAKAO = Policy(timeout=4.0, retries=1, breaker=True, limit="kakao", wall_clock=False)
# 예측은 재시도 없음 — 실패하면 바로 P80
PREDICT = Policy(timeout=1.5, breaker=True, limit="predict")
# DB(PostgREST) 읽기만 다시 함. 쓰기는 다시 하지 않고, 도중에 끊지도 않음(저장됐는데 실패로 답하는 일 방지)
DB_READ = Policy(timeout=3.0, retries=1, wall_clock=False)
PUSH = Policy(timeout=5.0, retries=1)
PUSH_CONNECT_SECONDS = 2.5  # 푸시의 연결 시간 제한 — 연결 실패는 다시 보냄(보내지 않았으니 두 번 안 감)

# 기다림: 시도가 늘수록 두 배 + 흔들기. 첫 다시 = 0.5 ~ 1초 사이
BACKOFF_BASE_SECONDS = 0.5
BACKOFF_MAX_SECONDS = 1.0
# httpx의 "연결 자리 기다리기" 시간 제한. 이 시간 초과가 나는 순간 httpcore가 "연결 중" 자리를 영영 남기는 경우가 있어
# (공용 풀이 서서히 막힘) 평소 몰림에서는 안 나게 길게 둠. 연결 · 보내기 · 받기는 호출별 시간 제한 그대로
POOL_WAIT_SECONDS = 30.0
# 서버가 retry-after로 이보다 오래 기다리라고 하면 다시 하지 않음 (사용자가 기다리는 요청)
RETRY_AFTER_MAX_SECONDS = 2.0
# 남은 시간이 이보다 짧으면 호출을 시작하지 않음
MIN_ATTEMPT_SECONDS = 0.05
# 요청 마감 때문에 시간 제한이 이 비율보다 짧게 잘린 시도의 시간 초과는 차단기에 안 셈 (공급자 탓이 아님)
BREAKER_FULL_TIMEOUT_RATIO = 0.75

# --- 늦음 (요청 전체 마감, 초) --- 앱의 대기 시간(place 4 · suggest 20 · commit · edit 30)보다 조금 짧게.
# None = 마감 없음(반복 회차는 앱이 안 기다려도 서버가 끝까지 함). 쓰기를 한 번이라도 시작한 요청에는 마감을 더 적용하지 않음
REQUEST_BUDGETS: dict[str, float | None] = {
    "/fn/place-search": 4.0,
    "/fn/place-reverse": 4.0,
    "/fn/alarm-suggest": 18.0,
    "/fn/alarm-commit": 25.0,
    "/fn/appointment-edit": 25.0,
    "/fn/alarm-roll": None,
}
TURN_SECONDS = 15.0  # 대화 한 턴. 위 표에 없는 /fn/* 의 기본값이기도 함

# --- 계속 실패 (차단기) ---
BREAKER_WINDOW_SECONDS = 60.0
BREAKER_FAILURE_RATIO = 0.5
BREAKER_MIN_CALLS = 10
BREAKER_OPEN_SECONDS = 30.0
BREAKER_MAX_SAMPLES = 512  # 창 안에 들고 있는 결과 수 상한 (메모리 고정)

# --- 몰림 (동시 수 + 줄 길이) --- 프로세스마다 따로 셈 (api · scheduler)
LIMITS: dict[str, int] = {"llm": 8, "predict": 2, "kakao": 4}
QUEUE_SIZE = 20

# --- 사용자당 요청 제한 (완결점 2-14) --- 로그인 토큰의 사용자 id마다. 앱의 정상 사용(장소 검색 타자 · 미리보기 반복)보다 넉넉히.
# nginx의 IP당 제한(초당 30)은 그대로 — 이것은 한 계정이 여러 기기 · 스크립트로 몰아 보내는 것을 막음
USER_REQUESTS_PER_MINUTE = 120  # 다시 차는 속도
# 몰아 쓰기 한도 — 알람 상세의 + · -를 길게 누르면 값마다 미리보기를 불러 초당 17번까지 감(12초면 약 190번)
USER_REQUEST_BURST = 300
USER_LIMIT_MAX_USERS = 10_000  # 기억하는 사용자 수 상한 (메모리 고정)
