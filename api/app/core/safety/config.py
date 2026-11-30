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
# 예측은 재시도 없음 — 실패하면 바로 P80. 1.5초는 줄에서 기다린 시간까지 합친 값 (app/shared/prepare_ml.py call_predict)
PREDICT = Policy(timeout=1.5, breaker=True, limit="predict")
# 예측 줄에서는 시간 제한의 이 비율(1.5초면 0.3초)까지만 기다리고, 넘으면 보내지 않고 P80. 보낸 시도가 시간 제한의
# BREAKER_FULL_TIMEOUT_RATIO보다 긴 시간을 받아야, 답 없는 예측 서버가 호출이 몰릴 때도 차단기에 세어짐
PREDICT_QUEUE_RATIO = 0.2
# DB(PostgREST) 읽기만 다시 함. 쓰기는 다시 하지 않고, 도중에 끊지도 않음(저장됐는데 실패로 답하는 일 방지)
DB_READ = Policy(timeout=3.0, retries=1, wall_clock=False)
PUSH = Policy(timeout=5.0, retries=1)
PUSH_CONNECT_SECONDS = 2.5  # 푸시의 연결 시간 제한 — 연결 실패는 다시 보냄(보내지 않았으니 두 번 안 감)
LLM = Policy(timeout=8.0, retries=1, breaker=True, limit="llm")  # 차단기는 모델마다, 동시 수는 LLM 전체
# Gemini Live 1회용 토큰(auth_tokens, app/talk/live_token.py) — Edge처럼 다시 보내지 않음. 실패는 VOICE_UNAVAILABLE
# DB 호출과 같은 공용 연결 풀을 쓰므로 동시 수를 묶음 — 줄이 꽉 차거나 차례가 안 와도 VOICE_UNAVAILABLE
LIVE_TOKEN = Policy(timeout=10.0, limit="live")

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
# (LLM 호출만은 쓰기 뒤에도 마감을 지킴). LLM을 부르는 주소를 새로 만들면 여기에 넣을 것 — 기본 15초는 T2 · E4에 짧음
REQUEST_BUDGETS: dict[str, float | None] = {
    "/fn/place-search": 4.0,
    "/fn/place-reverse": 4.0,
    "/fn/alarm-suggest": 18.0,
    "/fn/alarm-commit": 25.0,
    "/fn/appointment-edit": 25.0,
    "/fn/alarm-roll": None,
    # 대화 시작 · Live 토큰 — LLM 관문을 안 부름. 앱 대기(20초)보다 조금 짧게
    "/fn/voice-session": 18.0,
    "/fn/voice-live-token": 18.0,
    "/fn/routine-live-token": 18.0,
    # 기상 대본 15초 + 음성 두 번(30초씩) — 앱 · 폰의 대기(90초)보다 조금 짧게
    "/fn/alarm-briefing": 85.0,
    "/fn/alarm-briefing-device": 85.0,
    # 알람이 울리는 중 — 폰 읽기 한도(15초) 안
    "/fn/group-status-device": 14.0,
    # 대화 한 턴 — 원본 turn.ts의 서버 전체 마감(TURN_DEADLINE_MS 30초)과 같음 (앱 대기 40초). LLM 한 호출은 TURN_SECONDS 안
    "/fn/voice-turn": 30.0,
    # 대화 끝 정리 — T2(19초, 다시 · 대체) + T5(9초). 앱 대기(45초)보다 조금 짧게. 서비스 키 길의 뒤 작업에는 안 걸림
    "/fn/voice-commit": 43.0,
    # 모델 12초 · 다른 요청을 기다리면 15초 — 앱 대기(20초)보다 조금 짧게
    "/fn/weekly-summary": 19.0,
    # 사진 읽기: 모델 전체 마감 28초(Edge와 같음, ai/anthropic.py) + DB — 앱 대기(35초)보다 조금 짧게
    "/fn/timetable-extract": 33.0,
}
TURN_SECONDS = 15.0  # 대화 한 턴. 위 표에 없는 /fn/* 의 기본값이기도 함

# --- LLM (app/ai) --- 모델은 env GEMINI_TEXT_MODEL · GEMINI_FALLBACK_MODEL로 바꿀 수 있음 (비우면 아래)
LLM_PRIMARY_MODEL = "gemini-3.5-flash-lite"  # Edge 기본과 같음
LLM_FALLBACK_MODEL = "gemini-3.8-flash"  # 대체 모델 (헤징 · 실패 때)
LLM_TURN_POINTS = ("T1", "T2F")  # 대화 한 턴(TURN_SECONDS) 안에서 답해야 하는 지점
# 지점별 시도 하나의 시간 제한. 대화 지점은 설계 값 8초, 나머지(밤 정리 · 일기 · 추천)는 Edge 값 그대로(8초면 정상 답도 끊김:
# T2 기준선 p50 7.0초 · p95 15초)
LLM_POINT_TIMEOUTS: dict[str, float] = {
    "T1": LLM.timeout,
    "T2F": LLM.timeout,
    "T2": 19.0,
    "T3": 4.0,
    "T4": 11.0,
    "T5": 9.0,
    "E4": 28.0,
}
# --- 꼬리 지연 (헤징) --- 이 시간 안에 답이 없으면 대체 모델로 하나 더 보내 먼저 온 답을 씀 (비용 상한 안에서만)
LLM_HEDGE_AFTER_SECONDS = 4.0
LLM_HEDGE_POINTS = ("T1", "T2F")  # 기다리는 사람이 있는 대화 지점만 (T2는 평소에도 4초를 넘어 두 배가 됨)
LLM_MIN_ATTEMPT_SECONDS = (
    3.0  # 남은 시간이 이보다(지점 제한이 더 짧으면 그만큼보다) 짧으면 다시 · 대체를 안 보냄
)

# --- 비용 --- 넘으면 안 보내고 기록(ai_calls error_code RATE_LIMITED · flags quota:*)
LLM_DAILY_COST_USD = 1.0  # 한국 날짜 하루
LLM_USER_DAILY_CALLS = 200  # 사용자 하루 논리 호출 수 (헤징 · 대체는 안 셈)
LLM_MAX_USERS = 10_000

# --- 프롬프트 판 (app/ai/prompt_store.py, 완결점 L4) ---
PROMPT_FETCH = Policy(timeout=3.0, retries=1)  # 본 레포 파일 받기 (raw.githubusercontent.com)
PROMPT_REFRESH_SECONDS = 30.0  # 표를 바꾼 뒤 서버가 이 시간 안에 다시 읽음
PROMPT_RETRY_SECONDS = 10.0  # 표를 못 읽은 뒤 다시 시도하기까지
PROMPT_FIRST_WAIT_SECONDS = 2.0  # 프로세스의 첫 읽기만 요청이 이만큼 기다림
PROMPT_MAX_BYTES = 200_000
PROMPT_HISTORY = 30  # /ops/summary에 보이는 바뀐 기록 수
PROMPT_MAX_SECTIONS = 20  # 템플릿의 구간({{#…}} · {{^…}}) 수 상한 — 깊게 겹친 파일은 채우다 터짐

# --- 계속 실패 (차단기) ---
BREAKER_WINDOW_SECONDS = 60.0
BREAKER_FAILURE_RATIO = 0.5
BREAKER_MIN_CALLS = 10
BREAKER_OPEN_SECONDS = 30.0
BREAKER_MAX_SAMPLES = 512  # 창 안에 들고 있는 결과 수 상한 (메모리 고정)

# --- 몰림 (동시 수 + 줄 길이) --- 프로세스마다 따로 셈 (api · scheduler)
LIMITS: dict[str, int] = {"llm": 8, "predict": 2, "kakao": 4, "live": 4}
QUEUE_SIZE = 20

# --- 시간표 사진 동시 처리 (app/routers/timetable_extract.py) --- 요청 하나가 모델 답이 올 때까지 사진 글(파싱한 값 · 모델 요청)을
# 메모리에 들고 있어(api 컨테이너 한도 300MB) 본문을 읽기 **전에** 처리 중인 수를 자름. 줄을 세우지 않고 바로 429 + Retry-After
TIMETABLE_MAX_IN_FLIGHT = 3  # api 프로세스 전체
TIMETABLE_MAX_IN_FLIGHT_PER_USER = 1
TIMETABLE_RETRY_AFTER_SECONDS = 10

# --- 사용자당 요청 제한 (완결점 2-14) --- 로그인 토큰의 사용자 id마다. 앱의 정상 사용(장소 검색 타자 · 미리보기 반복)보다 넉넉히.
# nginx의 IP당 제한(초당 30)은 그대로 — 이것은 한 계정이 여러 기기 · 스크립트로 몰아 보내는 것을 막음
USER_REQUESTS_PER_MINUTE = 120  # 다시 차는 속도
# 몰아 쓰기 한도 — 알람 상세의 + · -를 길게 누르면 값마다 미리보기를 불러 초당 17번까지 감(12초면 약 190번)
USER_REQUEST_BURST = 300
USER_LIMIT_MAX_USERS = 10_000  # 기억하는 사용자 수 상한 (메모리 고정)
