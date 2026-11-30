# 계약 시험 — 로컬 Edge vs 로컬 서버 대조

같은 시작 상태에서 같은 요청을 **본 레포 Edge 함수**와 **이 레포 서버(Python)**에 보내 응답과 DB 행이 같은지 견줍니다. 서버 전환(완결점 2-4 · 2-19 · 3-1 · 3-3 · 3-4 · 3-5)의 "Edge와 같은 결과" 증거용 도구이고, 로컬 격리 스택에서만 돕니다(운영 DB · 운영 키 · 진짜 Expo는 안 부름).

```text
경우 하나 = (시작 상태 SQL, 부르는 사람, 함수, 요청)
  [Edge 쪽] DB 초기화 → 시작 상태 → 호출 → (푸시 거둠) → DB 덤프
  [서버 쪽] 같은 순서 → 정규화한 (상태 · 본문 · DB 덤프 · 보낸 푸시)를 견줌
  Edge · 서버를 번갈아 먼저 돌림
```

## 안전장치

- 연결은 `127.0.0.1`과 격리 스택 컨테이너(`supabase_db_respec-server-dev`)뿐. 경우마다 데이터 표를 `truncate`하므로 **이 스택이 아닌 DB에 쓰지 말 것**.
- 시험 계정(`contract-{a,b,c}@example.test`)은 고정 id로 격리 스택 안에만 만듦. 비밀번호도 로컬 전용 값.
- Edge · 서버 코드는 안 고침. Expo 주소만 실행 때 가짜 서버로 바꿔 끼움(아래).
- 서버 쪽 프로세스(`serve_server.py` · `server_job.py`)에는 셸 환경을 그대로 넘기지 않고 허용 목록(`clean_env.py`: PATH · 임시 · 사용자 폴더 등)과 `api.env`만 넘김. 셸에 운영 `KAKAO_REST_API_KEY` · `PREPARE_ML_*` 같은 값이 남아 있어도 서버로만 새어 들어가지 않음(`api/tests/test_dev_contract_env.py`가 지킴). Edge는 도커 안에서 돌아 셸 환경을 받지 않음.

## 준비 (순서대로)

스택 DB 볼륨이 남아 있으면 `start`가 옛 스키마로 뜸 — 본 레포 마이그레이션이 늘었으면 `npx supabase@2.119.0 --workdir dev/.stack db reset`(이 격리 스택만) 뒤 시험.

[docs/local-dev.md](../../docs/local-dev.md)의 `prepare` → `start` → `env`까지 한 뒤:

| 할 일 | 명령 (서버 레포 맨 위) |
|---|---|
| 서버 의존성 | `cd api && uv sync` ([docs/local-dev.md](../../docs/local-dev.md) 1단계). `api/.venv`가 있어야 예약 작업 실행기(`server_job.py`)가 돎 |
| `SUPABASE_PUBLISHABLE_KEY` | 따로 할 일 없음 — `local_stack.py env`가 `api.env`에 안 써 주는 이 키(없으면 서버가 `NOT_CONFIGURED` 503)를 시험 틀이 로컬 스택 `supabase status -o env`의 anon 키로 채워 서버에 넘김(`api.env`는 안 고침). 직접 적으려면 `npx supabase@2.119.0 --workdir dev/.stack status -o env`의 `PUBLISHABLE_KEY`(없으면 `ANON_KEY`) 값을 `dev/.stack/api.env`에 `SUPABASE_PUBLISHABLE_KEY=<값>` 한 줄로 |
| 가짜 Expo 서버 (28999) | `python dev/contract/fake_expo.py` |
| Edge 사본의 Expo 주소를 가짜로 | `python dev/contract/patch_edge_expo.py` (`dev/.stack` 안 사본만 고침. 순수 준비시간 시험의 켜기 값도 사본 `functions/.env`에 씀 — 비밀값 아님. `prepare`를 다시 하면 되돌아가니 그 뒤엔 다시 실행하고, 띄워 둔 `functions serve`는 다시 띄움) |
| Edge 띄우기 | `npx supabase@2.119.0 --workdir dev/.stack functions serve` |
| 서버 띄우기 | `cd api && uv run --env-file ../dev/.stack/api.env python ../dev/contract/serve_server.py` (28000. uvicorn과 같고 Expo 주소만 가짜). **local-dev.md 5단계의 서버(방법 A · B 모두 같은 28000)는 띄우지 말고 이걸로 대신함** |

Edge는 도커 안에서 돌아 가짜 서버를 `host.docker.internal:28999`로 부름.

## 실행

```bash
python dev/contract/run.py                          # 전부 (13그룹 · 476경우, 10분쯤)
python dev/contract/run.py --group wake,editpush    # 그룹만
python dev/contract/run.py --only "토큰 없음"        # 이름에 글자가 든 경우만
python dev/contract/run.py --out dev/.stack/계약시험.json   # 경우별 요약(응답 · 보낸 푸시)과 다른 곳을 저장 (dev/.stack은 .gitignore 대상)
```

| 그룹 | 대상 | 경우 |
|---|---|---|
| `suggest` | alarm-suggest (미리보기 · 없는 날짜 3) | 44 |
| `commit` | alarm-commit (저장 · 없는 날짜 1) | 48 |
| `roll` | alarm-roll (본인 길 · 배치) | 23 |
| `edit` | appointment-edit (수정 · 삭제 · 복원 · 나가기 · 중간 실패 원자성 4 · 동시 수정 6 · 없는 날짜 1) | 62 |
| `wake` | wake-check — 본인 미확인 · 친구 '깨워 볼까요?' · 후속 '일어났어요' | 30 |
| `editpush` | appointment-edit 공동 약속 푸시 — 바뀜 · 취소 · 조용한 푸시 · 확인 필요 | 20 |
| `suggestgen` | suggestion-generate (후보 · 만든 수 · 건너뛴 수 · 두 번째 실행) | 18 |
| `sync` | 11/15 뒤 바뀐 알람 동작 — 말소리 설정 · 늦잠 지각 기록 · 순수 준비시간(설정 · 기록 보정) · 장소 미정 저장 · 따로 울리는 기상 · 일정 없는 기상 합치기 · 만든 사람이 아닌 그룹원의 수정 · 삭제 · 루틴 제안 (`cases_sync.py`) | 115 |
| `account` | account-delete — 정리 뒤 삭제 · 남의 id 403 · 깨진 본문 · 삭제 뒤 같은 토큰 401. 로그아웃한 토큰 401. 지워지는 시험 계정 D는 쪽마다 다시 만들고, Auth에 남았는지도 견줌 (`cases_moved.py`) | 9 |
| `device` | briefing-device(기기 키 발급 · 폐기)와 그 키로 부르는 alarm-events-device(키 확인 401 · 받는 조합 · 남의 알람 · 다시 보내기 · 그날 기록 · 정정 · 입력 오류) · 로그아웃한 토큰으로 발급 401 | 39 |
| `notify` | notify — 친구 요청 · 수락 · 알람 시각 제안 · 깨우기(판정 · 횟수 되돌리기) · 모임 알림 · 만료 토큰 · 권한 403 · 입력 오류 | 27 |
| `apply` | suggestion-apply — 적용 · 고쳐 적용 · 무시 · 되돌리기 · 직접 고친 알람 · 지난 알람 · 404 · 409 · 422 · 입력 오류 | 24 |
| `keys` | alarm-commit 요청 키(`Idempotency-Key`) — **서버만**(Edge는 키를 무시): 같은 키 · 같은 요청 → 같은 응답 · 행 안 늘어남, 같은 키 · 다른 본문 → 409, 키 길이 · 글자 경계, 사용자별 키, 실패한 요청의 키는 안 남음, 장소 미정 저장의 `resend` 다시 보내기 | 17 |

출력: `같음` / `다름` + `[Edge 상태/서버 상태 행:표별 행 수 푸시:보낸 수 응답:…]`. 다른 경우는 다른 곳을 `$.body.…` 경로로 최대 12줄 보여 줌.

## 무엇을 견주나

- 응답 상태 · 본문, DB 표(`appointments` · `appointment_participants` · `alarms` · `user_edit_logs` · `roll_attempts` · `groups` · `group_members` · `push_sends` · `alarm_events` · `push_tokens` · `push_tickets` · `alarm_suggestions` · `routine_suggestions`)의 행.
- 푸시: 가짜 Expo가 받은 메시지(받는 토큰 · 제목 · 본문 · 채널 · 데이터 · 조용한 푸시 여부)를 내용순으로. 호출마다 따로 거둠.
- 뺀 것: `request_id` · 행 id(새로 생긴 것은 `<새N>`으로 번호 매김) · 만든 · 고친 · 보낸 시각 · 초대 코드. 이 값들은 같은지 못 봄.
- `account` · `device` 그룹은 표를 더 견줌(`profiles` · `friends` / `briefing_devices` · `daily_records`). 부를 때 만들어지는 값은 모양으로 바꿔 견줌: 기기 키(모양), 키 해시(그 응답 키의 SHA-256인지), 30일 뒤 만료 · 지금 시각 · 깨우기 `next_at`(지금 + 5분)은 10분 안인지와 글자 끝 모양(`cases_moved.py` `clean_volatile`).
- 예약 작업(wake-check · suggestion-generate)은 서버에 HTTP 길이 없어 `server_job.py`가 스케줄러가 부르는 본문(`app/jobs_server.py`)을 지금 시각으로 한 번 돌리고 Edge 응답과 같은 모양의 JSON을 견줌. Edge는 서비스 키로 HTTP 호출.
- `keys` 그룹은 Edge와 견주지 않고 서버 응답과 DB 줄 수(약속 · 알람 · `private.request_keys`)가 기대와 맞는지만 확인(`통과` / `실패`). 경우 사이에 `private.request_keys`도 비움
- `then=[…]`: 같은 상태에서 이어 부름(두 번 돌림 · 그 사이 DB를 바꾸는 `("$sql", None, "SQL")`).

## 못 덮는 것

- **카카오 길찾기 경로**: Edge의 호출 주소가 코드에 박혀 있어 가짜로 못 바꿈. 이동시간은 직접 입력 · 근사 · 저장된 값만 시험함.
- **현재 시각을 못 바꿈**: 시작 상태를 지금 기준 상대 시각으로 만들고 경계(30분 · 10분 · 5분)에서 충분히 떨어진 값을 씀. 자정 가까이(23:50 이후)는 친구 알림 경우가 안 맞을 수 있음. 5분 지남 허용 경계 · 푸시 영수증(15분 뒤)은 시험 안 함.
- 진짜 Expo · FCM 전달, 운영 게이트웨이의 응답 본문 모양, 동시 호출, 실행 시간.
- `suggestion-generate`의 `skipped`(동시에 겹쳐 돌 때만 생김).

## 알려진 차이

- 장소를 안 정한 일정에 `alarm-suggest` · `alarm-commit`을 부르면 Edge · 서버 **둘 다 500**(`INTERNAL`) — 다른 점은 아니지만 본 레포 동작에 남은 문제. `sync/장소 미정 …(둘 다 500)` 두 경우가 지금 모습을 기록함
- `토큰 없음(401)`: `verify_jwt = true`인 함수(alarm-suggest · alarm-commit · appointment-edit)는 Edge 게이트웨이가 본문(`{code: UNAUTHORIZED_NO_AUTH_HEADER, message, msg}`)을 만들고, 서버는 `{error: {code: AUTH_REQUIRED, message}}`. 상태는 둘 다 401이고 앱(`mobile/src/lib/edge.ts`)은 상태로 `AUTH_REQUIRED`를 골라 영향 없음. `account-delete` · `briefing-device` · `notify` · `suggestion-apply`도 같음(이 넷의 '토큰 없음'은 경우에 안 넣고 `api/tests/test_e6_routes.py`가 401을 봄).
- 푸시(`notify` · wake-check · 약속 수정): 서버는 한 번 보내기의 시간 제한 5초 · 연결 2.5초이고 시간 초과는 다시 보내지 않음(`core/safety/config.py` `PUSH`). Edge와 다를 수 있으나 가짜 Expo가 바로 답하는 계약 시험에는 안 나타남
- `account-delete` · `briefing-device`: 토큰 확인 중 Auth에 못 닿음 · 5xx · 오류 코드 없는 거절(서버 열쇠가 틀림)이면 서버는 `AUTH_UNAVAILABLE` 503, Edge는 401. 서버가 일부러 가른 것(401이면 앱이 '계정이 이미 지워졌을 수 있음'으로 읽음). 이 상황은 계약 시험으로 못 만들어 `api/tests/test_e6_routes.py`가 봄
