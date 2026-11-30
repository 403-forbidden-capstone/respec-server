# api — 앱 요청 처리 서버 (FastAPI)

앱이 부르는 서버. 로그인 토큰을 직접 검사하고, 이후 Edge 함수를 하나씩 옮겨 받음. 구조 · 결정은 본 레포 `docs/서버_요구사항_설계_1112.md`.

## 지금 있는 것 (S1 · 완결점 1-4)

| 주소 | 하는 일 | 토큰 |
|---|---|---|
| `GET` · `HEAD /health` | 프로세스가 떠 있는가만. 본문 `{"status":"ok","version":"<배포 태그>"}` (`version` = env `APP_VERSION`, 없으면 `dev`) | 없음 |
| `GET` · `HEAD /health/deep` | 공개 키(JWKS) · DB(PostgREST) · 스케줄러 최근 실행. 하나라도 실패면 503. 결과를 5초(`HEALTH_DEEP_CACHE_SECONDS`) 재사용(실패 포함) | 없음 |
| `GET /me` | 토큰 주인의 `{"id": ...}` | 필요 |
| `POST /fn/place-search` | 장소 검색(카카오 로컬). Edge `place-search`와 같은 요청 · 응답 — 아래 "장소 함수" | 필요 |
| `POST /fn/place-reverse` | 좌표 → 주소(카카오 로컬). Edge `place-reverse`와 같은 요청 · 응답 | 필요 |
| `POST /fn/voice-turn` 등 AI 주소 10개 | AI 대화 · 브리핑 · 시간표 사진 · 주간 요약 — 아래 "AI 주소" | 필요(`-device` 둘은 기기 키) |
| `GET /ops/summary` | 운영 지표(합계 숫자만, `app/ops/`) — 아래 "운영 지표" | 팀 로그인 또는 `X-Ops-Key` |
| `OPTIONS *` | CORS 사전 확인. 토큰 없이 204 | 없음 |

`/docs` · `/redoc` · `/openapi.json`은 꺼 둠(404). 끝에 `/`를 붙인 주소(`/me/`)도 리다이렉트 없이 404.
`/health/deep`은 토큰 없이 부르므로 nginx에서 요청 수를 제한하고(AWS 세션이 분당 10회로 설정), 앱도 결과를 5초 재사용함.

## 토큰 검사 (`app/core/auth.py` · `jwks.py`)

웹 비유: 로그인 토큰 = 도장 찍힌 편지, 공개 키 목록(JWKS) = 도장 원본 모음. 서버가 목록을 받아 두고 요청마다 도장을 대조함 → Supabase Auth에 요청마다 물어보지 않아 빠름.

| 상황 | 결과 |
|---|---|
| 정상 토큰 (ES256 · 만료 전 · 발급자 · 대상 · `role=authenticated`) | 통과 (사용자당 분당 한도를 넘으면 429 `RATE_LIMITED`) |
| 헤더 없음 · Bearer 아님 | 401 `AUTH_REQUIRED` "로그인이 필요해요" |
| 깨진 문자열 · 만료 · `anon` · `service_role` · HS256 위조 · `alg: none` · 모르는 `kid` · 다른 발급자 · 다른 대상 | 401 `AUTH_REQUIRED` "로그인이 만료됐어요…" |
| 공개 키 목록을 못 받고 캐시도 없음 | 503 `AUTH_UNAVAILABLE` (401이면 앱이 사용자를 로그아웃시키므로 503) |
| 공개 키 목록을 못 받지만 캐시 있음 | 낡은 캐시로 계속 검사 |

- 캐시: 10분(`JWKS_CACHE_TTL_SECONDS`)이 지나면 새로 받아 봄. 이때 새로 받는 요청 하나만 기다리고 나머지는 낡은 캐시로 바로 검사(JWKS가 느려도 요청이 줄줄이 늦어지지 않음).
- 모르는 `kid`는 키 교체일 수 있어 새로 받아 보되, 10초(`JWKS_MIN_REFETCH_SECONDS`) 안에서는 다시 안 받음(아무 `kid`나 보내 두드리는 것 방지). 새로 받아 봐도 없으면 401. **받기가 실패해서 가릴 수 없으면 503**(정상 사용자를 로그아웃시키지 않으려고). 키 교체 직후 새 `kid` 사용자는 최대 10초 401이 될 수 있으나 Supabase는 새 키를 서명에 쓰기 전에 JWKS에 먼저 올림.
- JWKS 응답이 깨졌거나 키 하나가 깨졌으면 그 항목만 건너뛰고, 쓸 수 있는 키가 하나도 없으면 실패로 취급(캐시가 있으면 계속 사용).
- 낡은 캐시에는 상한이 없음: JWKS가 오래 안 받아져도 마지막으로 받은 키로 검사를 이어 감(토큰 만료가 1시간이라 새 토큰은 계속 통과). 키가 폐기돼도 JWKS를 다시 받기 전에는 그 키로 서명한 토큰이 통과할 수 있음.
- **알려진 한계 (기록)**: DB · Auth에 안 물으므로 **탈퇴(삭제)한 계정의 토큰도 만료(기본 1시간)까지는 통과**함. 되돌릴 수 없는 쓰기(계정 삭제 등)는 그 함수에서 Supabase Auth에 한 번 더 확인할 것(설계 S4, 2차 이후). `tests/test_auth.py::test_deleted_account_token_passes_until_expiry`가 이 동작을 고정해 둠.

## 오류 모양 (`app/core/errors.py` · `http.py`)

본 레포 `supabase/functions/_shared/errors.ts`와 같음: `{"error": {"code", "message", "details"?}}`, 코드 14개 · 상태 번호 동일(`tests/test_errors_http.py`가 표를 대조). 서버에만 있는 코드는 `AUTH_UNAVAILABLE`(503) · `OVERLOADED`(503, 몰림) 둘.
- FastAPI 기본 404 · 405 · 422도 이 모양으로 바뀜. 422는 Edge와 같이 `VALIDATION_FAILED` 400이고, 입력값(좌표 · 검색어)은 되돌려 주지 않고 위치와 종류만 줌.
- 예상 못 한 오류는 500 `INTERNAL` "잠시 후 다시 시도해 주세요". 원문은 로그에만(요청 번호와 함께).
- 모든 응답(오류 포함)에 CORS 헤더와 `X-Request-Id`. 앱이 보낸 값은 `^[A-Za-z0-9_-]{1,64}$`일 때만 그대로 쓰고 아니면 새 UUID.
- Edge와 다른 점: `OPTIONS`가 200이 아니라 204, 허용 메서드에 `GET` 추가(`/me` · `/health`).

## 로그에 안 남기는 것

토큰 · 키 · 좌표 · 장소 검색어 · 푸시 토큰 · 요청 본문 · 쿼리 문자열. 로그 한 줄은 `request_id · method · path(퍼센트 인코딩) · status · ms`만.
- 예상 못 한 오류는 요청 번호 · 예외 종류 · 코드 위치(`파일:줄:함수`)만 남기고 **예외 메시지는 안 남김**(좌표 · 검색어 · 키가 섞일 수 있어서).
- `httpx`(나가는 요청 URL을 쿼리째 찍음)와 `httpcore` 로그는 WARNING 이상만. 설정이 틀려 기동이 실패해도 오류 글에 입력값이 안 나옴(`hide_input_in_errors`).
- uvicorn은 반드시 `--no-access-log`로 띄울 것(접근 로그에는 쿼리 문자열이 찍힘).
- `tests/`가 토큰 · 쿼리 문자열 · 입력값 · 예외 메시지가 로그와 응답에 없는지 확인함.

## 설정 (환경 변수)

값은 서버의 env 파일에만 둠(코드 · 레포 · 로그에 없음). **빈 문자열은 "없음"으로 읽음**(선택 변수가 비어도 기본값이 쓰이고, 필수 변수가 비면 기동 실패). 이름과 뜻:

| 이름 | 필수 | 뜻 |
|---|---|---|
| `SUPABASE_URL` | 예 | Supabase 프로젝트 주소. 로컬은 [`docs/local-dev.md`](../docs/local-dev.md)의 격리 스택 `http://127.0.0.1:28321` (본 레포 기본 로컬 스택 54321은 HS256 토큰이라 서버가 거절함) |
| `SUPABASE_JWT_ISSUER` | 아니오 | 토큰의 `iss`가 `SUPABASE_URL/auth/v1`과 다를 때만 |
| `SUPABASE_JWKS_URL` | 아니오 | 공개 키 목록 주소가 기본(`SUPABASE_URL/auth/v1/.well-known/jwks.json`)과 다를 때만 (로컬 compose: 컨테이너가 호스트의 Supabase를 부르는 주소) |
| `SUPABASE_SECRET_KEY` | scheduler는 예, api는 `/health/deep`에 | 서버 전용 Supabase 키(`sb_secret_…`). PostgREST로 `server_routes` · `server_heartbeat`를 읽고 `server_heartbeat`에 씀(scheduler), `/health/deep`이 `server_heartbeat`를 읽음(api). 없으면 **scheduler는 시작하지 않고 종료 코드 1**, api는 deep의 db 검사가 실패 |
| `KAKAO_REST_API_KEY` | `/fn/place-*`에 | 카카오 REST API 키(카카오 로컬 사용 설정이 켜진 것). **없으면 `/fn/place-*`가 `NOT_CONFIGURED`(503)** — 앱은 읽기 함수의 이 오류를 Edge로 한 번 더 보내므로 서버가 떠 있으면 키를 넣기 전에 표를 켜도 동작은 안전함. 단 `.env.example`에는 필수 이름이라 표준 배포 길(`deploy.sh`의 `check-env.sh`)에서는 값이 비면 배포 전 점검이 막음. 값은 로그 · 응답에 안 나옴 |
| `JWT_AUDIENCE` | 아니오 | 기본 `authenticated` |
| `JWT_LEEWAY_SECONDS` | 아니오 | 시계 어긋남 허용, 기본 10 |
| `JWKS_CACHE_TTL_SECONDS` · `JWKS_MIN_REFETCH_SECONDS` · `HTTP_TIMEOUT_SECONDS` | 아니오 | 기본 600 · 10 · 3 |
| `HEALTH_REQUIRE_SCHEDULER` · `SCHEDULER_STALE_MINUTES` | 아니오 | 스케줄러(S3, 1-10)가 배포돼 `alive_at`이 올라오는 것을 확인한 뒤 `true`로. 켜면 `server_heartbeat.alive_at`이 15분 넘게 멈추면 deep 실패 |
| `APP_VERSION` | 아니오 | 배포 태그(`sha-…`). compose가 api · scheduler에 넣어 줌. `/health`의 `version`, 없으면 `dev`. `/health`는 토큰 없이 부를 수 있으므로 **배포 태그 말고 다른 값은 넣지 않음** |
| `HEALTH_DEEP_CACHE_SECONDS` | 아니오 | `/health/deep` 결과 재사용 시간(초), 기본 5, **0~60만 받음**. 0은 캐시만 끔(확인은 한 번에 하나씩 순서대로 함) |
| `LOG_LEVEL` | 아니오 | 기본 `INFO` (대소문자 무관, DEBUG · INFO · WARNING · ERROR · CRITICAL) |
| `PREPARE_ML_URL` · `PREPARE_ML_API_TOKEN` | 아니오 | 준비시간 예측 서버 주소 · 토큰(비밀). 둘 다 있어야 예측 호출 후보가 됨. **켜기 조건 3개(켜짐 · 허용 계정 · 코드북 판)는 env가 아니라 아래 서버 설정 표** |
| `PURE_PREP_HISTORY_ENABLED` | 아니오 | `1`이면 순수 준비시간을 준비 시작 → 출발 기록으로 보정(Edge 비밀 `PURE_PREP_HISTORY_ENABLED`와 같음). 서버 설정 표 `pure_prep_apply_enabled` · `pure_prep_allowed_user_ids`가 허용하고 본인 동의가 있을 때만. 없으면 사용자가 설정한 값만 씀 |
| `OPS_KEY` | 아니오 | `/ops/summary`의 `X-Ops-Key`(GitHub Action용). 24글자보다 짧으면 없는 것으로 봄 |
| `OPS_ALLOWED_USER_IDS` | 아니오 | `/ops/summary`를 로그인 토큰으로 볼 Supabase 계정 id(쉼표). 비면 로그인으로는 아무도 못 봄 |
| `OPS_API_URL` | 아니오 | scheduler의 운영 스레드가 api를 부르는 주소. 기본 `http://api:8000`(compose 서비스 이름). compose 밖에서 둘을 직접 띄울 때만 |

## 예측 켜기 조건 — 서버 설정 표 (`app/shared/server_settings.py`, S7a · 완결점 2-3)

준비시간 예측(CatBoost, 실험)을 켜는 조건 3개를 서버가 본 레포 `public.server_settings` 표(#525)에서 읽음. 혜린님이 SSH 없이 Supabase SQL 편집기에서 바꿈. 예측 서버 주소 · 토큰만 env(`PREPARE_ML_URL` · `PREPARE_ML_API_TOKEN`).

| 표 키 | 값 | 비어 있거나 없으면 |
|---|---|---|
| `prepare_ml_enabled` | `1`이면 켜짐 (`0` · 그 밖은 꺼짐) | 꺼짐 |
| `prepare_ml_allowed_user_ids` | 쉼표로 이은 UUID | 아무도 안 됨 |
| `prepare_ml_codebook_version` | 공식 매핑 판 이름 | 예측 안 함 |

- **표가 항상 이김**: 이 3개는 env로 읽지 않음(`Settings`에 칸이 없음). 서버 `api.env`에 옛 `PREPARE_ML_ENABLED` 등이 남아 있어도 무시되므로 지워도 되고 안 지워도 됨
- 읽기: 서비스 키로 표 3줄을 한 번에, **메모리에 30초** 재사용(요청마다 DB를 안 부름). 예측 서버 주소 · 토큰이 없거나 그 계획이 예측을 허용하지 않으면 표는 읽지도 않음
- 읽기 실패(DB 오류 · 표 없음)면 **직전에 읽은 값을 계속 씀**, 처음부터 못 읽으면 **예측 꺼짐**. 실패 뒤 10초 뒤에 다시 시도. 로그는 오류 코드만
- `/health/deep`의 `ml`: `{"enabled", "codebook_version", "allowed_count", "source"}` — 켜짐 · 코드북 판 · 허용 계정 **수**(계정 id는 안 보임) · 읽은 곳(`table` 방금 표에서 / `stale` 읽기 실패로 직전 값 / `unavailable` 한 번도 못 읽어 꺼짐). 정보라 `status`와 HTTP 상태에는 안 들어감
- 표를 바꾸면 **최대 30초 + `/health/deep` 결과 캐시(기본 5초) 안에** `/health/deep`에 보임 (완결점 2-3: 1분 안)
- 확인 절차(운영): Supabase 대시보드 SQL Editor에서 `update public.server_settings set value = '<허용할 user_id>' where key = 'prepare_ml_allowed_user_ids';` 한 줄 → 1분 안에 `GET /health/deep`(토큰 없이)의 `ml.allowed_count`가 바뀜. 값 바꾸는 문장 모음은 본 레포 `supabase/ops/server-settings.sql`

**어떤 판이 답했나** (완결점 3-3): 예측 서버가 `version`(`<모델 폴더>@<.cbm 해시 앞 8자리>`)을 주면 미리보기 응답의 `prepare.model_version`과 로그(`respec.predict`)에 남김: 값을 받을 때 `predict used model=… version=…`(api · 반복 회차는 scheduler 로그), 알람 저장(`alarm-commit`)이 모델 값으로 저장할 때 `predict saved appointment_id=… model=… version=…`. **일정 수정 · 반복 회차의 저장에는 `saved` 줄이 없음**(`used`만). DB에는 판 칸이 없음. 옛 예측 이미지는 판을 안 주고(로그에 `-`) 값은 그대로 씀. 판 바꾸기 · 되돌리기는 [`docs/runbook.md`](../docs/runbook.md) 9절.

`/ops/summary`의 `predict`(종류 `c1w4` · `pure_prep_v2`, 프로세스 메모리 값): 최근 1시간 `h1` = 호출 `attempts` · 대체 `fallback` · 비율 `fallback_rate` · 알람 계산이 예측을 기다린 시간 `p50_ms` · `p95_ms`(성공 · 대체 모두, 차단기가 열려 안 부른 것은 0에 가까움), 오늘 `today` = 호출 · 대체 · 비율. 지금 판은 `alive.probe_ml.version`(C1 · W4만. 설문 모델의 판은 예측 서버 `/health`의 `versions`).

## 스케줄러 (`app/scheduler.py` · `jobs.py` · `db.py`, S3 · 완결점 1-10)

예약 작업을 도는 프로세스(하나라 중복 없음). 설계 7절. 웹 비유: pg_cron(Supabase)이 "5분마다 Edge 함수를 부르는 알람"이라면, 이 프로세스는 같은 일을 서버가 대신 하되 **표(`server_routes`)가 허락한 작업만** 하는 일꾼임.
설계 7절은 APScheduler라고 했으나 **직접 만든 1초 틱 루프**임: 의존성이 늘지 않고, 가짜 시계로 정시 · 늦음 · 시계 역행을 결정적으로 시험할 수 있고, SIGTERM · Windows Ctrl+C로 바로 정상 종료됨. 정시는 5분 · 하루 한 번뿐이라 스케줄 문법이 필요 없음.

| 하는 일 | 내용 |
|---|---|
| 하트비트 | 1분마다 `server_heartbeat.alive_at`에 지금 시각을 씀(작업 줄 4개 전부, mode와 상관없이). `/health/deep`이 이것이 15분 넘게 멈추면 실패로 답함(`HEALTH_REQUIRE_SCHEDULER=true`일 때). `last_success_at`은 이 경로가 안 건드림. 표에는 마지막 값 하나만 남으므로 성공은 5분에 한 줄 `heartbeat ok at=…`(INFO)로 로그에 남김 |
| 작업 정시 | UTC 정시에 깨어남: `wake-check` · `alarm-roll` 5분마다(`:00 :05 …`, pg_cron `*/5`와 같은 시각), `suggestion-generate` 매일 09:00 UTC = 18:00 KST, `voice-commit` 10분마다(`:00 :10 …`, pg_cron `voice-auto-commit`과 같은 정시). 돌 때마다 `server_routes`(`kind = 'job'`)를 새로 읽음 |
| `edge` | 아무것도 안 함 (pg_cron이 Edge를 부름). 표에 줄이 없어도 같음 |
| `shadow` | 세기만 함(쓰기 · 푸시 없음). 지금 구현된 것은 `wake-check`뿐: `find_missed_wake_alarms(p_now := 다음 정시, 24시간)`의 행 수를 로그 한 줄로 — `shadow job=wake-check boundary=2026-11-15T03:05:00Z checked=2`. 알람 · 사용자 번호는 안 찍고 수만 |
| `server` | 서버가 실제로 함(정시에, 지금 시각 기준으로 처리). 네 작업 모두 구현 — 아래 표. 성공하면 `last_success_at` 기록, **실패하면 안 씀**(로그에는 오류 코드 · 종류만) → pg_cron이 Edge를 이어받음. 본문은 async라 프로세스 시작 때 만든 이벤트 루프 하나 · httpx 클라이언트 하나(`app/async_runtime.py`)에서 돌리고 종료 때 닫음. 구현이 없는 작업이 `server`로 정해지면(지금은 없음) `shadow`로 **낮추고 오류 로그**, `last_success_at`은 안 씀 |
| 표를 못 읽음 · 모르는 값 | `edge`로 봄 (서버는 아무것도 안 함) |
| 되돌리기 | `update server_routes set mode = 'edge' where kind = 'job' and name = '…'` — 다음 회차부터 서버는 안 함. 서버가 멈춰도 pg_cron이 Edge로 이어받음 |

| 작업 | edge | shadow | server |
|---|---|---|---|
| `wake-check` | 안 함 | `find_missed_wake_alarms` 행 수만 로그 | `run_wake_check` — MISSED 기록 · 푸시(`EXPO_ACCESS_TOKEN` 선택) · 영수증 확인 |
| `alarm-roll` | 안 함 | 구현 없음(안 함) | `run_alarm_roll` 배치 길 — 카카오 길찾기는 `KAKAO_REST_API_KEY`가 있을 때만(없으면 Edge와 같게 길찾기 없이) |
| `suggestion-generate` | 안 함 | 구현 없음(안 함) | `run_suggestion_generate` |
| `voice-commit` | 안 함 | 구현 없음(안 함) | `run_voice_commit` — 지난 기준일 대화 자동 정리(한 회차 3개 · 새 정리는 60초 안에만 시작). AI 키가 없거나 시도한 정리가 모두 실패하면 실패. 계속 실패할 때는 [`docs/runbook.md`](../docs/runbook.md) 8절 |

**shadow가 정시 30초 전부터 정시 전까지만 도는 이유**: pg_cron이 정시에 Edge `wake-check`를 부르면 Edge가 MISSED를 기록해서, 그 뒤에 서버가 세면 후보가 0이 됨(이미 기록된 것은 `find_missed_wake_alarms`가 뺌). 그래서 정시 30초 전에 **정시를 기준 시각으로** 세어 Edge가 정시에 보게 될 후보와 같은 수를 얻음. 틱이 막혔다 정시를 넘겨 깨어나면 그 회차는 건너뜀(`회차 놓침` 로그). 앞당김이 없는 작업은 정시 뒤 60초까지는 한 번 돎. **`server`인 `wake-check`는 앞당기지 않음**: Edge와 같이 정시에 지금 시각 기준으로 돌고(60초까지), '알람 + 30분'이 정시인 알람을 그 회차에 처리함. 앞당김 구간에서 `server`를 읽은 회차는 정시에 표를 다시 읽어, 그 사이 `edge`로 되돌렸으면 안 돌고 `shadow`로 되돌렸으면 세지 않음(`정시 전에 못 셈` 로그). 시계가 뒤로 가면(시간 맞춤) `시계가 뒤로 감` 로그와 함께 하트비트 · 정시를 지금 기준으로 다시 잡음.

**Edge와 대조하는 법 (24시간 shadow, 완결점 1-10 ①)** — 증거 셋:
1. **서버가 센 수 = 같은 정시에 Edge가 처리한 수**: 서버 쪽은 `docker logs`의 `shadow job=wake-check boundary=… checked=…` 줄, Edge 쪽은 Supabase SQL 편집기의 `net._http_response`. 응답 보관이 짧아(보통 6시간) 24시간 동안 6시간마다 한 번씩 결과를 파일로 저장해 모음(5분 정시라 하루 288건):
   ```sql
   select to_timestamp(floor(extract(epoch from created) / 300) * 300) at time zone 'UTC' as boundary,
          (content::jsonb->>'checked')::int as checked, (content::jsonb->>'recorded')::int as recorded
   from net._http_response where content::text like '{"checked"%' order by created desc limit 80;
   ```
   `boundary`(UTC, 서버 로그의 `boundary=…Z`와 같은 정시)로 맞춰 봄. 수가 다르면 이유를 적음(정시 직전 30초 안에 기상 확인이 들어옴 · Edge 시작이 늦음 등 ±1은 정상). 에러 응답은 `like`에 안 걸려 빠짐.
2. **`alive_at` 간격 6분 이하**: `docker logs`의 `heartbeat ok at=…` 줄(5분마다) 사이 간격이 6분 이하이고 `heartbeat 쓰기 실패` 줄이 없음. `HEALTH_REQUIRE_SCHEDULER=true`면 15분 넘게 멈출 때 감시 메일도 옴.
3. **기간 안 대상 1건 이상**: 위 `checked`가 0이 아닌 정시가 하나라도 있어야 함. 없으면 시험 계정에 알람 시각이 30분 넘게 지난 켜진 기상 알람을 만들어 두고(확인하지 않음) 그 정시를 봄.

대조하는 동안 `LOG_LEVEL`을 INFO로 둘 것(WARNING 이상이면 `shadow`와 `heartbeat ok` 줄이 안 남음). PostgREST `max-rows`(기본 1000)가 후보 수를 자를 수 있으나 Edge(supabase-js)도 같음.

실패는 루프를 안 멈춤: DB 호출 실패 · 작업의 예외는 로그(오류 종류 · 상태 번호만)를 남기고 다음 회차로 감. 하트비트 쓰기 실패는 1분 뒤 다시 시도(`alive_at`이 멈추면 감시가 알림). `last_success_at`은 서버 시계로 씀(EC2는 NTP 동기화 — `run_job`의 12분 창에 비해 오차가 작음).

**한계**: 키가 아예 없으면 스케줄러가 바로 종료(코드 1)해 배포 직후 점검에서 드러나지만, 키가 틀려(401) 쓰기가 계속 실패하거나 M1이 적용되지 않았을 땐 죽지 않고 1분마다 경고만 남김 — 이때는 `/health/deep`의 db 검사 · 감시가 잡음. 동기 단일 스레드라 한 작업이 오래 걸리면 같은 틱의 하트비트 · 다른 작업이 밀림(3차 핸들러에 시간 상한을 둘 것).

## 안전장치 (`app/core/safety/`, 완결점 R1 · L2)

바깥 호출(카카오 · 푸시 · 예측 서버 · DB · AI)이 같은 모듈을 지남. **값은 `app/core/safety/config.py` 한 곳** — 바꾸면 배포.

| 호출 | 시간 제한 | 다시 하기 | 차단기 | 동시 수(줄) | 막히거나 실패하면 |
|---|---|---|---|---|---|
| 카카오(주소마다) | 4초(httpx 동작마다) | 429 · 5xx · 연결 끊김 1번 | 주소마다 | 4 (20) | 장소 함수는 502 · 몰림이면 503 `OVERLOADED` · 길찾기는 내 기록 중앙값 → 직선 근사(확인 필요) |
| 예측 서버 | 1.5초 (줄 대기 포함, 줄에서는 0.3초까지) | 안 함 | 하나 | 2 (20) | P80 · 직접 넣은 준비시간 |
| 푸시(Expo) | 5초(연결 2.5초) | 429 · 5xx · 연결 실패(연결 시간 초과 포함) 1번 | 안 씀 | 안 씀 | 실패로 셈(시간 초과는 다시 안 보냄 — 두 번 갈 수 있어서) |
| DB 읽기(GET · HEAD) | 3초(httpx 동작마다) | 429 · 5xx · 연결 끊김 1번 | 안 씀 | 안 씀 | 기존 오류 번역 |
| DB 쓰기 · rpc | 3초(httpx 동작마다) | 안 함 | 안 씀 | 안 씀 | 도중에 끊지 않음 |
| Gemini Live 토큰 | 10초 | 안 함 | 안 씀 | 4 (20) | 503 `VOICE_UNAVAILABLE` (DB와 같은 연결 풀이라 동시 수를 묶음) |

- **요청 마감**: 요청마다 전체 시간(장소 4 · 미리보기 18 · 저장 · 수정 25 · AI 주소는 아래 "AI 주소" 표 · 그 밖의 `/fn/*` 15초, 반복 회차는 없음)을 정하고 바깥 호출은 남은 시간만 기다림. **쓰기를 한 번이라도 시작하면 그 요청에는 마감을 더 적용하지 않음**(반쯤 저장되는 것 방지).
- **예측의 1.5초**는 줄에서 기다린 시간까지 합친 값(`app/shared/prepare_ml.py` `call_predict`). 줄에서는 0.3초(`PREDICT_QUEUE_RATIO`)까지만 기다리고 넘으면 보내지 않음 — 줄에서 오래 기다린 짧은 시도만 남으면 시간 초과가 차단기에 안 세어져, 답 없는 예측 서버를 계속 부르게 됨.
- 다시 하기 전 기다림은 0.5 ~ 1초(흔들기). `Retry-After`가 2초보다 길면 다시 안 함. 남은 시간이 모자라도 안 함.
- 차단기: 1분 안 10건 이상 · 실패 절반 이상이면 30초 동안 안 부르고 바로 대체, 그 뒤 한 건 시험. 4xx(429 빼고)는 실패로 안 셈.
- 동시 수 · 차단기 상태는 프로세스(api · scheduler)마다 따로이고 배포하면 0부터. `/ops/summary`의 `safety`에 합계(차단기 · 동시 수 · 다시 보낸 수 · 대체한 수)만 보임.
- **DB · 카카오는 바깥에서 기다림을 끊지 않음** (`Policy.wall_clock=False`): 공용 연결 풀(DB · 카카오 · 로그인 확인)의 요청을 끊거나 버려 두고 다음을 보내면 httpcore가 "연결 중" 자리를 영영 남겨, 응답이 느리고 몰릴 때 풀 전체가 막힘(재시작해야 풀림). 시간 제한은 `safety.http_timeout(초)`(연결 · 보내기 · 받기 각각, 풀 기다리기만 30초). 새 호출을 붙일 때 `timeout=safety.http_timeout(seconds)`를 꼭 넘길 것. 예측 · 푸시처럼 `wall_clock`이 켜진 호출은 시간이 지나면 시도를 안 끊고 버려 둠.
- 차단기 · 몰림에 막혀 **보내지 못한** 길찾기: 도보 구간이면 짧은 값을 내지 않고 길찾기 실패로(대체 값 · 확인 필요), 반복 회차는 하루 몫 · 재시도 기록 없이 다음 실행에서 다시.
- 장애 흉내 시험: `tests/safety/`.
- **사용자당 요청 제한**(완결점 2-14, `core/safety/rate.py`): 로그인 토큰의 사용자 id마다 몰아 쓰기 300(`USER_REQUEST_BURST`, 알람 상세 + · - 길게 누르기가 안 막히게) · 1분에 120개씩 다시 참(`USER_REQUESTS_PER_MINUTE`). 넘으면 429 `RATE_LIMITED` + `Retry-After`(초). 틀린 토큰은 안 세고(401), 서버 키 호출(반복 배치)은 제한 없음. 기억하는 사용자 10,000명 상한. `/ops/summary`의 `safety.user_limit`에 막은 수만. nginx의 IP당 제한은 그대로. 기기 키 길(`alarm-events-device` · `alarm-briefing-device` · `group-status-device`)도 키 주인의 같은 통으로 셈.
- **시간표 사진 동시 처리**(`core/safety/inflight.py`): api 전체 3건 · 사용자마다 1건(`TIMETABLE_MAX_IN_FLIGHT*`). 본문을 읽기 전에 자리를 잡고, 넘으면 줄 없이 바로 502 `LLM_UNAVAILABLE`(`details.code` `RATE_LIMITED`) + `Retry-After` 10초 (앱이 `RATE_LIMITED`는 하루 횟수 초과로 알려서) — 사진 본문이 커서 겹치면 컨테이너 메모리(300MB)가 모자람.

## 서버 LLM 관문 (`app/ai/`, 완결점 L1 · L2)

Edge `_shared/ai/llm.ts` · `prompts/index.ts` · `render.ts`의 서버판. AI 주소(아래)와 scheduler의 `voice-commit` 작업이 부름. 스위치 표가 `edge`인 동안 앱의 AI는 Edge가 하고, Edge 코드는 비상용으로 그대로 둠.

부르는 법: `await request.app.state.llm.call_point("T1", 변수, user_id=…, session_id=…, record_io=…)` → `LlmResult`. 실패해도 던지지 않음(`ok` · `code` · 화면에 보여도 되는 `message`). 템플릿 변수가 틀린 코드 버그만 던짐.

| 파일 | 하는 일 |
|---|---|
| `gateway.py` | 지점 하나 부르기: 프롬프트 → 비용 · 횟수 상한 → 보내기(다시 · 헤징 · 대체) → 답 검사 → `ai_calls` 한 줄 |
| `points.py` | 지점별 프롬프트 이름 · 스키마 · 생각 강도 · 출력 상한 (T1 · T2F · T2 · T3 · T4 · T5 · E4) |
| `prompts.py` · `render.py` · `schema.py` · `stray.py` | 프롬프트 md · 템플릿 · 구조화 출력 스키마 · 외국 글자 고치기 |
| `gemini.py` · `llm_types.py` | Gemini REST 클라이언트(키는 머리글로만) · 요청 · 결과 · 기록 칸 |
| `cost.py` · `records.py` · `setup.py` | 단가 · 하루 상한 장부 · `ai_calls` 쓰기 · 앱 시작 때 조립 |
| `prompt_store.py` | 지점별로 쓸 프롬프트 판 (아래 "프롬프트 판 바꾸기") |

| 안전장치 (값은 `core/safety/config.py`) | 값 |
|---|---|
| 시간 제한 | 시도 하나: T1 · T2F 8초, T2 19 · T3 4 · T4 11 · T5 9 · E4 28초(Edge 값). T1 · T2F는 한 턴 15초 안 |
| 다시 하기 | 429(`retry-after`가 2초 이하로 온 것만) · 5xx · 연결 끊김만 같은 모델로 1번. 시간 초과는 안 함 |
| 헤징 | T1 · T2F에서 4초 안에 답이 없으면 대체 모델로 하나 더, 먼저 온 답 (비용 · 동시 수에 자리가 있을 때만) |
| 대체 | 시간 초과 · 429 · 5xx · 차단 · 이상한 답이면 대체 모델 1번 → 그래도 안 되면 처음 실패의 안내 문구. 거절은 대체 안 함. 헤징에 져서 끊은 요청은 처음 모델 차단기에 실패로 셈 |
| 차단기 · 동시 수 | 모델마다 차단기, LLM 전체 동시 8 · 줄 20 |
| 비용 | 한국 날짜 하루 $1 · 사용자 하루 200번. 넘으면 안 보내고 `ai_calls`에 `RATE_LIMITED` + `flags` `quota:*` |

- env: `GEMINI_API_KEY`(없으면 호출 0번, `NOT_CONFIGURED`) · `GEMINI_TEXT_MODEL`(비우면 `gemini-3.5-flash-lite`) · `GEMINI_FALLBACK_MODEL`(비우면 `gemini-3.8-flash`). 셋 다 선택
- `/ops/summary`의 `llm_gateway`: 설정 여부 · 모델 이름 · 오늘 비용 합계와 막은 수 (키 · 사용자 id 없음). 요청 수 · 재시도 · 차단기는 `safety`에 `llm:<모델>` 이름으로
- 단가(`cost.py`)는 2026-11-29 공식 가격표 값. 모델 · 가격이 바뀌면 여기를 고침. 단가표에 없는 모델은 가장 비싼 단가로 계산해 `cost_usd`에 남기고 `flags`에 `price_unknown`
- 하루 비용은 메모리 + 처음 쓸 때 `ai_calls`의 오늘 `cost_usd` 합. 사용자 횟수는 메모리에만(배포하면 0부터)
- **라우트를 만들 때**: `REQUEST_BUDGETS`에 그 주소의 마감을 넣을 것 — 안 넣으면 `/fn/*` 기본 15초가 T2(19초) · E4(28초)를 자름
- Edge와 다른 것: 시간 초과 다시 보내기를 안 함 · 대체 모델 · 헤징 · 비용 상한 · Gemini 호출의 `cost_usd`가 남음 · 분당 · 하루 사용량 관문(`quota.ts`)은 `app/talk/quota.py`(env `AI_LIMIT_RPM` · `TPM` · `RPD` · `CONCURRENCY`, 비우면 8 · 200000 · 300 · 4, 0 = 끔) — Edge처럼 함수마다 따로 메모리에서 셈
- 프롬프트 · 스키마 · 시험 기대값은 `node dev/gen_ai_assets.mjs --main-repo <본 레포 클론>`으로 만듦(손으로 안 고침). 본 레포가 바뀌면 다시 돌리고 `pytest tests/ai`
- 시험은 가짜 클라이언트 · 가짜 네트워크만 씀 (Gemini 실호출 없음)

### AI 주소 10개 (E5)

Edge의 같은 이름 함수와 같은 요청 · 응답 · DB 쓰기 · 모델 요청. 코드는 `app/routers/` · `app/talk/` · `app/shared/`.

| 주소 (`POST /fn/…`) | 하는 일 | 요청 마감(초) |
|---|---|---|
| `voice-session` | 자기 전 대화 시작 | 18 |
| `voice-turn` | 대화 한 턴 | 30 |
| `voice-commit` | 대화 끝 정리(서비스 키로 부르면 자동 정리, 202) | 43 |
| `voice-live-token` · `routine-live-token` | Gemini Live 1회용 토큰 | 18 |
| `alarm-briefing` · `alarm-briefing-device` | 기상 브리핑(`-device`는 기기 키) | 85 |
| `group-status-device` | 그룹원 상태 안내(기기 키) | 14 |
| `weekly-summary` | 주간 AI 요약 | 19 |
| `timetable-extract` | 시간표 사진 → 수업 줄(Claude) | 33 |

env: `GEMINI_API_KEY` · `ANTHROPIC_API_KEY`(시간표 사진, 없으면 `NOT_CONFIGURED`) · `ANTHROPIC_MODEL` · `AI_LIMIT_*` · `AI_PARALLEL_PREVIEW` · `AI_LOG_IO_USER_IDS` (뜻은 `.env.example`)

### 프롬프트 판 바꾸기 (배포 없이, 완결점 L4)

글의 정본은 본 레포(공개)의 `docs/ai-lab/prompts/<이름>.md`. 서버 설정 표 `server_settings`의 `ai_prompt_active` 값이 지점마다 쓸 판을 가리킴:

```json
{"T1": {"name": "T1.v1.8", "commit": "<40자리 커밋>", "sha256": "<파일 지문 64자리>"}}
```

**먼저 한 번**: 표의 CHECK가 아는 키만 받아서, 본 레포 마이그레이션으로 `ai_prompt_active` 키를 늘려야 함(적용 전에는 줄이 없어 이미지에 든 판만 씀).

1. 새 판 파일을 본 레포에 올림(GitHub에 push된 커밋)
2. `cd api && uv run python ../dev/prompt_pin.py --main-repo <본 레포 클론> --point T1 --name T1.v1.8` → SQL이 찍힘(서버와 같은 검사를 통과한 판만)
3. SQL을 Supabase SQL 편집기에서 실행. 되돌리기: `--point T1 --reset`
4. 약 1분 뒤 `/ops/summary`의 `llm_gateway.prompts`에서 `source: "table"` · `error: null` 확인

- 서버는 표를 30초마다 다시 읽고, 핀이 바뀌면 그 커밋의 파일을 받아 sha256 · 이름 · 출력 스키마 · 템플릿 변수를 확인한 뒤 메모리에 둠
- **실패하면** 직전에 쓰던 판, 처음부터면 이미지에 든 판(`app/ai/prompts`). 배포 · 재시작 직후 GitHub를 못 부르면 이미지 판으로 시작
- 새 템플릿 변수나 새 출력 스키마가 필요한 판은 표로 못 바꿈(코드와 같이 배포). 이미지 판이 `{{#…}}` 구간 안에서만 쓰는 변수는 그 구간 안에서만 쓸 수 있음
- 바뀐 기록은 `/ops/summary`에 최근 30개(배포하면 비움). 호출마다 쓴 판은 `ai_calls.prompt_version`
- Edge AI의 프롬프트는 이 표와 상관없음(본 레포 Edge 배포를 따름)

## 장소 함수 (`routers/places.py` · `kakao.py` · `kakao_parse.py` · `core/read.py`, S4 · 완결점 1-12)

Edge `place-search` · `place-reverse`의 서버판 — 앱이 `callEdge()`로 표(`server_routes`)에 따라 주소만 바꿔 부름(본 레포 M2, 서버 설계 S3). 웹 비유: 같은 API를 Express에서 FastAPI로 옮기되 URL의 앞부분만 다르고(`/functions/v1/<이름>` → `/fn/<이름>`) 요청 · 응답 · 오류 JSON은 같음(다른 곳은 아래 "알려진 차이"만).

| | `POST /fn/place-search` | `POST /fn/place-reverse` |
|---|---|---|
| 요청 | `{ query(1~100자), lat?, lng?, limit?(1~15, 기본 10) }` — lat · lng는 같이 | `{ lat, lng }` 둘 다 필수 |
| 응답 | `{ places: [{ id, name, address, lat, lng, category? }] }`, 결과가 없으면 빈 배열 | `{ place: { address, roadAddress, buildingName } \| null }` — 주소 없는 곳(바다 · 국외)은 `null` |

순서는 Edge와 같음: **토큰 확인(401) → 입력 검사(400, `details.issues[{path, message}]`) → 키 확인(503 `NOT_CONFIGURED`) → 카카오 호출 → 오류 번역**.

| 카카오 쪽 | 서버가 돌려주는 것 |
|---|---|
| 401 · 403 (키가 틀림 · 카카오 로컬 사용 설정이 꺼짐) | 503 `NOT_CONFIGURED` |
| 429 | 429 `RATE_LIMITED` (한 번 더 해 본 뒤) |
| 시간 초과(4초) · 5xx · 연결 실패 · 깨진 응답 · 그 밖의 상태 · 차단기 열림 | 502 `PLACE_UNAVAILABLE` (5xx · 연결 실패는 한 번 더 해 본 뒤) |
| 동시 4 · 줄 20이 꽉 참 | 503 `OVERLOADED` (서버에만 있는 코드) |

- 검색: 정확도순으로 부르고 기준 좌표(x = 경도, y = 위도)는 치우침으로만 씀. 같은 이름의 여러 지점(스타벅스)은 기준 좌표에서 가까운 순. 검색어가 "…역"으로 끝나면 지하철역(SW8)을 따로 찾아 맨 위에 두고(겹치는 곳은 한 번), 이 보조 호출이 실패해도 본 검색은 계속함
- **JS와 맞춘 곳** (같은 입력이 같은 결과가 되도록 `core/read.py` · `kakao_parse.py`): 글자 수는 UTF-16 단위(이모지 하나 = 2) · trim은 JS가 지우는 글자 · `true`는 숫자가 아님 · `NaN` · `Infinity`는 JSON이 아님 · `5.0`은 정수 · `1e400`은 숫자가 아님 · 본문 맨 앞 UTF-8 BOM은 지움(Fetch `req.text()`와 같음) · 짝 없는 서로게이트(`\ud800`)는 검색어에서 U+FFFD로 바뀌고 응답에는 `\udXXX`로 나감 · 카카오 키 앞뒤 공백은 JS trim으로 지움 · 카카오 좌표 글자 `""`는 0 · 카카오로 보내는 좌표 글자와 응답 좌표는 JS 숫자 형식(`37.0` → `37`, `1e-7`) · "…역" 판정의 공백도 JS 기준
- **알려진 차이** (앱에 영향 없음, 같게 맞추지 않음): `OPTIONS`는 서버 204 · Edge 200 · 이 두 주소에 GET은 405(Edge 모양 오류) · 정수가 4300자리를 넘거나 깊이 3000 넘게 중첩된 본문은 서버가 "JSON 형식이 아니에요" 400, Edge는 필드별 이슈 400 · 16진수 숫자 글자(`Number("0x10")` = 16)는 서버가 숫자로 안 읽음 · 응답 본문의 아주 작은 좌표 글자는 모양만 다름(`-1.2345e-05` ↔ `-0.000012345`, JSON으로 읽으면 같은 값) · 리다이렉트(3xx)는 서버가 안 따라가 502(카카오 HTTPS 엔드포인트는 안 함)
- 키 · 좌표 · 검색어는 로그 · 오류 본문에 안 남김(위 "로그에 안 남기는 것"). 응답은 저장하지 않음(카카오 약관)
- **Edge 기대값 대조 시험**(Edge ↔ 서버를 한꺼번에 돌리는 시험이 아님 — Edge가 카카오 주소를 코드에 고정해 못 함): `tests/test_kakao_parse.py`는 Edge `_shared/kakao-parse.test.ts`의 샘플 · 기대값을 그대로 옮긴 것이라 서버판이 같은 값을 내면 같은 응답이 나감. `tests/test_read.py` · `tests/test_places.py`는 입력 검사 문구 · 순서 · 오류 번역표를 HTTP 수준에서 대조함. **Edge의 기대값이 바뀌면 이 시험도 같이 바꿀 것**
- **재생 스크립트** `dev/replay_places.py`: 고정 입력 20건(검색 10 · 주소 7 · 잘못된 입력 3)을 `--rounds`번(기본 3 = 양쪽 60건) Edge · 서버에 번갈아 보냄. 아래가 전부 맞아야 통과(종료 코드 0), 아니면 1:
  - 요청이 양쪽 30건 이상 (첫 바퀴는 Edge 콜드 스타트를 빼려고 데우기로 버리고 셈에 안 넣음, `--no-warmup`으로 끔)
  - 케이스마다 양쪽이 **기대한 상태**로 답함 — 정상 입력 200 · 잘못된 입력 400. 양쪽이 똑같이 502(키 만료 · 한도 초과)여도 "같은 오류"로 통과하지 않음. 서버 5xx는 한 번이라도 있으면 실패
  - 같은 입력의 응답(상태 + JSON)이 Edge · 서버에서 같음. 어긋나면 케이스 이름과 양쪽 상태 번호를 찍음
  - 같은 입력으로 잰 p95가 서버 ≤ Edge. 클라이언트에서 연결을 매번 새로 맺어 재므로 서버 처리 시간 자체가 아니라 연결 포함 값임(클라이언트 → EC2와 클라이언트 → Supabase 경로도 다름)

  canary 24시간 · 서버 5xx 0(nginx 로그) · Edge 자동 대체 0(앱 로그)은 이 스크립트가 재지 않음. 환경 변수 `REPLAY_SUPABASE_URL` · `REPLAY_ANON_KEY` · `REPLAY_EMAIL` · `REPLAY_PASSWORD`(점검용 시험 계정) · `REPLAY_SERVER_URL`로만 받고 화면 · 파일에 안 찍음:
  ```bash
  python dev/replay_places.py
  ```
- **서버 로그 확인 (끝 칸 1-12 ④)**: 재생 뒤 서버 로그에 토큰 · 좌표 · 검색어가 0건이어야 함. 패턴은 재생 입력 목록에서 만든 것을 씀(입력이 바뀌어도 어긋나지 않게) — 환경 변수 없이 `python dev/replay_places.py --print-grep`으로 찍어, 서버(EC2)에서는 `docker logs respec-api-1 2>&1 | grep -E "<찍힌 패턴>"`(로컬은 `docker compose -f compose.local.yml logs api | grep -E …`) 결과가 비어 있어야 함. 서버 compose는 `API_TAG` 환경 변수가 필수라 `docker compose logs`를 그냥 부르면 실패할 수 있어 컨테이너 이름으로 읽음
- 켜는 순서: ① 서버 env에 `KAKAO_REST_API_KEY` 반영 ② 재생 스크립트 통과 ③ 표에서 `place-search` · `place-reverse`를 `canary`(시험 계정만, `server_route_users`)로 — 본 레포 `supabase/README.md` "서버 전환 스위치" ④ 24시간 동안 요청 30건 이상 · 서버 5xx 0 · Edge 자동 대체 0 확인 ⑤ 안 되면 `edge`로 한 줄(`update server_routes set mode = 'edge' where kind = 'function' and name = '…'`). 끝나도 값은 `canary`로 둠(전체 전환은 2-6과 같이)
- 켜기 전 앱 쪽 전제: canary가 서버를 부르려면 서버 주소(`EXPO_PUBLIC_API_BASE_URL`)가 든 M2 빌드 · 웹 빌드여야 함(옛 APK는 계속 Edge만 부름) · `server_route_users`의 사용자는 `profiles`에 있는 계정 · 앱은 표를 최대 5분 뒤에 반영함. ④의 "서버 5xx 0"은 nginx 접근 로그의 상태 열에서, "Edge 자동 대체 0"은 앱 로그(`__DEV__` 빌드만)에서 셈 — 재생 스크립트는 이 둘을 재지 않음

## 운영 지표 (`app/ops/`)

| 파일 | 하는 일 |
|---|---|
| `web.py` | 주소별 응답 시간 미들웨어, `GET /ops/summary`, `POST /ops/ingest`(서버 안 보고, nginx는 404) |
| `instrument.py` | httpx `send` 한 곳을 감싸 바깥 호출을 이름 · ms · 결과로만 셈(쿼리 · 머리글 · 본문은 안 봄). 예측 함수 두 개는 원래 계산으로 떨어졌는지도 셈 |
| `registry.py` · `rings.py` | 고정 크기 링 버퍼(이름 상한 40, 이름마다 2048표본) — 메모리가 안 늘어남. 오늘(한국 날짜) 호출 수 |
| `agent.py` | scheduler 프로세스의 별도 스레드, 1분마다 api · 예측 서버 확인 · 하트비트 · 스위치 · `ai_calls` 집계 → `/ops/ingest`. 실패해도 알람 작업은 계속 |
| `llm.py` | `ai_calls`에서 `call_id,point,model,ok,error_code,latency_ms,attempts,created_at`만. 처음 · 6시간마다 14일, 평소엔 새 줄만. 새 것부터 읽고, 3만 줄을 넘으면 최근 것만 세며 `capped` · `covered_from`으로 알림 |
| `capacity.py` | cgroup 메모리 · `/proc/meminfo` · 디스크 |
| `summary.py` · `settings.py` | 본문 만들기(아는 칸만 옮김) · `OPS_*` 설정 · 내부 토큰(서버 키의 HMAC) |

다른 컨테이너 메모리 · 재시작 수는 호스트 타이머(`deploy/ops/`, bootstrap이 설치)가 보냄. 타이머가 없어도 나머지는 그대로 나옴.
새 바깥 호출(예: 서버의 LLM 관문)은 코드를 안 고쳐도 `instrument.classify`가 주소로 셈 — 이름을 따로 주려면 거기에 한 줄.

## 컨테이너 (`Dockerfile`)

api와 scheduler가 같은 이미지를 쓰고 시작 명령만 다름. 빌드 컨텍스트는 `api/`: `docker build -f api/Dockerfile api`.
- api: 기본 CMD `uvicorn app.main:create_app --factory --host 0.0.0.0 --port 8000 --no-access-log` (포트 8000)
- scheduler: compose가 `python -m app.scheduler`로 덮어씀. 아래 "스케줄러" 절. `SUPABASE_SECRET_KEY`가 없으면 바로 종료(코드 1) → 배포 직후 점검("running · 재시작 0")에서 드러남
- 비밀값은 이미지에 없음(실행할 때 env로), 비루트 사용자(uid 10001), 개발 도구 없음. 이미지 안 `python`이 PATH에 있음(compose 헬스체크가 씀)

## 개발

```bash
cd api
uv sync             # Python 3.12 + 라이브러리 (uv.lock 그대로)
uv run pytest       # 시험
uv run ruff check . && uv run ruff format --check .
```

로컬 Supabase · Edge 함수와 함께 띄우고 로컬 토큰으로 `/me`를 확인하는 순서(`compose.local.yml` 포함)는 [`docs/local-dev.md`](../docs/local-dev.md)에 있음.
