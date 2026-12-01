# respec-server

[Re:Spec Alarm](https://github.com/403-forbidden-capstone)의 알람 서버입니다.

![FastAPI](https://img.shields.io/badge/FastAPI-24292f?style=flat-square&logo=fastapi&logoColor=white)
![Python](https://img.shields.io/badge/Python-24292f?style=flat-square&logo=python&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-24292f?style=flat-square&logo=docker&logoColor=white)
![AWS EC2](https://img.shields.io/badge/AWS_EC2-24292f?style=flat-square&logo=amazonec2&logoColor=white)
![nginx](https://img.shields.io/badge/nginx-24292f?style=flat-square&logo=nginx&logoColor=white)

## 역할

약속 하나가 들어오면 그 사람의 기상 · 준비 · 출발 알람을 계산하고, 알람이 울린 뒤에는 실제로 일어났는지 확인하는 일을 맡습니다.

| 맡는 일 | 내용 |
|---|---|
| 알람 계산 | 약속 시각에서 이동시간 · 준비시간을 역산 |
| 준비시간 예측 | CatBoost 모델로 개인 준비시간 예측 |
| 백그라운드 작업 | 기상 확인, 반복 알람 회차 생성, 저녁 제안 |
| LLM 호출 | 대화에서 의도 추출 → 실행 → 응답 |
| 이동시간 | 카카오 길찾기, 실패하면 추정값 |
| 알람 관리 · 푸시 | 알람 변경 · 기상 · 약속 알림 발송 |

처음에는 이 일을 전부 Supabase Edge 함수가 했습니다. Edge 함수는 요청이 올 때만 떴다가 사라지기 때문에, 계속 떠 있어야 하는 일을 맡기기 어려웠습니다.

| 서버 분리 이유 | 내용 |
|---|---|
| 모델 서빙 | 준비시간 예측 모델을 같은 인스턴스에서 서빙하고 알람 계산에서 바로 호출 |
| 상태를 기억함 | 외부 API 연결 재사용, 장애가 난 API 차단, 사용자별 호출 · 비용 집계 |
| 정해진 시각에 일함 | 5분마다 기상 확인 · 반복 회차, 매일 저녁 제안 |

## 구조

<img src="docs/img/architecture.png" alt="시스템 구성도: Android 앱, 알람 서버, Supabase, 외부 API" />

AWS EC2 한 대에서 Docker 컨테이너 셋(`api` · `scheduler` · `prepare-ml`)이 nginx 뒤에서 돕니다. 데이터와 로그인은 Supabase에 있고, 서버는 계산과 외부 호출만 맡습니다.

## 설계 의도

알람 서비스라서 "서버가 멈춰도 알람은 울리고 저장은 되어야 한다"를 기준으로 삼았습니다.

| 구조 | 이유 |
|---|---|
| Edge 함수를 지우지 않고 예비로 둠 | 서버 한 대가 멈추면 전부 멈춤. 함수마다 처리할 곳을 DB 표 한 줄(`server_routes`)로 정하고, 서버가 멈추면 Edge가 이어받고 살아나면 돌아옴 |
| 한 번에 옮기지 않고 단계로 | `edge` → `canary`(지정 계정만) → `server`. 문제가 생기면 표 한 줄로 되돌림 |
| 옮긴 결과를 대조 | 같은 요청을 Edge와 서버에 보내 응답 · DB 행이 같은지 비교한 뒤에만 전환 |
| 배포 실패는 스스로 복구 | 배포 직후 점검이 실패하면 직전 정상 버전으로 자동 되돌림 |
| 외부 장애를 서버 안에서 끊음 | 카카오 · Gemini가 느리거나 멈추면 시간 제한 · 차단기 · 대체 응답으로 다른 요청을 지킴 |
| LLM 호출을 한 곳으로 | 대체 모델 · 비용 상한 · 프롬프트 판 교체를 한 군데에서 관리 |

## 검증 결과

| 실험 | 결과 | 문서 |
|---|---|---|
| 서버 멈춤 연습 | 멈춘 뒤 200초에 전부 Edge로, 켠 뒤 309초에 복귀(운영) | [장애 연습 5종](docs/drills/README.md) |
| LLM 공급자 장애 | 주 모델이 계속 503이거나 멈출 때 서버 실패 0, Edge는 전부 실패(로컬) | [전 · 후 숫자](docs/llm_P1-P5_전후.md) |
| 부하 시험 | 서버 한 대가 실패 없이 받은 가장 큰 단계는 동시 60명(p95 444ms) | [결과](dev/load/results/2026-11-30.md) |

## 팀

| 이름 | 맡은 일 | 작업 |
|---|---|---|
| 김지형 [@vmgfh878-art](https://github.com/vmgfh878-art) | 서버 설계 · 배포 · 스케줄러 · 알람 계산과 AI 함수 이전 · 장애 대응 · 운영 지표 | [PR](https://github.com/403-forbidden-capstone/respec-server/pulls?q=is%3Apr+is%3Amerged+author%3Avmgfh878-art) |
| 유혜린 [@hyeren22](https://github.com/hyeren22) | 준비시간 예측(CatBoost) 계산 경로 · 예측 서버 이미지 | [PR](https://github.com/403-forbidden-capstone/respec-server/pulls?q=is%3Apr+is%3Amerged+author%3Ahyeren22) |

## 코드 구조

| 위치 | 내용 |
|---|---|
| `api/app/routers` | `/fn/*` 주소. Edge 함수 이름과 1:1 |
| `api/app/shared` | 알람 계산 · 저장 · 수정 · 반복 · 기상 확인 · 푸시 |
| `api/app/talk` · `ai` | AI 대화, LLM 관문, 프롬프트 판 |
| `api/app/core/safety` | 시간 예산 · 차단기 · 동시 수 · 요청 제한 |
| `api/app/scheduler.py` | 백그라운드 작업, 하트비트 |
| `deploy/` · `dev/` | 배포 · 자동 복구 스크립트, 대조 시험 · 부하 시험 도구 |

## 운영 문서

| 보고 싶은 것 | 문서 |
|---|---|
| 로컬에서 띄우기(서버 + 격리 Supabase + 로그인 토큰) | [`docs/local-dev.md`](docs/local-dev.md) |
| 이상이 생겼을 때 되돌리기 · SQL · 데모 전날 점검표 | [`docs/runbook.md`](docs/runbook.md) |
| 서버(EC2)를 처음부터 다시 세우기 | [`deploy/server-setup.md`](deploy/server-setup.md) |
| AWS를 전부 끊는 순서 | [`docs/종료_런북.md`](docs/종료_런북.md) |
| 팀원이 서버를 보는 길 · 공용 열쇠로 접속(Termius · 터미널) | [`docs/team-access.md`](docs/team-access.md) |
| 서버 코드 설명(토큰 검사 · 오류 모양 · 스케줄러 · 설정 이름) | [`api/README.md`](api/README.md) |
| 지금 느린지 · 살아 있는지 | 아래 "운영 지표" · 웹 `/ops.html` · [`status/`](status) |
| Edge와 서버 결과 대조 시험 | [`dev/contract/README.md`](dev/contract/README.md) |

설계 · 결정 기록은 본 레포(`respec-alarm-capstone`) `docs/서버_*_1112.md`.

## 1. 구조

```mermaid
flowchart LR
  app["앱 · 웹"] -->|"HTTPS api.respecalarm.com"| nginx
  subgraph ec2["EC2 t4g.small (서울) · docker compose"]
    nginx["nginx<br/>HTTPS · 요청 제한 · CORS"] --> api["api (FastAPI)<br/>/health · /me · /fn/*"]
    nginx -. "/ml/* 서버끼리만" .-> ml["prepare-ml<br/>(1-11 대기)"]
    sched["scheduler<br/>5분 · 10분 · 18:00 작업 · 하트비트"]
  end
  api --> sb[("Supabase<br/>DB · 로그인")]
  sched --> sb
  app -. "표 읽기 get_server_routes()<br/>최대 5분 캐시" .-> sb
  app -. "표가 edge면 옛 길" .-> edge["Supabase Edge 함수"]
  cron["pg_cron (DB 안)"] -->|"run_job: 서버가 최근 성공했으면 건너뜀,<br/>아니면 Edge 호출"| edge
```

- **스위치 표** `public.server_routes (kind, name, mode)`: 함수 줄(앱이 부르는 Edge 함수) = `edge` · `canary`(지정 계정만) · `server`, 작업 줄(예약 작업) = `edge` · `shadow`(세기만) · `server`. 앱은 호출 때 표를 보고 Edge · 서버 중 고르고(읽기 함수는 서버가 못 쓸 상태면 자동으로 Edge), pg_cron은 서버가 멈추면 Edge로 이어받음. 표를 못 읽으면 전부 `edge`.
- **scheduler**는 api와 같은 이미지에 시작 명령만 다름. 1분마다 `server_heartbeat.alive_at`을 갱신하고(`/health/deep`이 15분 넘게 멈추면 감시 메일), 작업 줄이 `shadow` · `server`인 작업만 함.
- 서버가 부르는 곳: Supabase(DB · 로그인 공개 키), 카카오(장소 · 길찾기), Expo Push(푸시 모듈), Gemini · Claude(AI 주소 · 자동 정리). 비밀값은 서버 env 파일에만(`/srv/respec/*.env`, 이름 목록 = `.env.example`).
- 예측 켜기 값(`prepare_ml_enabled` · `prepare_ml_allowed_user_ids` · `prepare_ml_codebook_version`)은 서버 전용 설정 표 `public.server_settings`에서 읽음(2-3, 30초 캐시 · 읽기 실패면 직전 값, 처음부터 실패면 꺼짐). env에는 없음 — 바꾸려면 SQL 편집기에서 표를 고치고 `/health/deep`의 `ml`(켜짐 · 판 · 허용 계정 수 · `source`)로 확인. 주소 · 토큰(`PREPARE_ML_URL` · `_API_TOKEN`)만 env. 지금 서버는 예측을 안 부름(`prepare-ml`이 안 떠 있음, 1-11 대기).

## 2. 배포 길

```text
PR 머지(main) ──(api/** · deploy/** · .env.example 변경일 때만)──▶ Actions deploy.yml
   └ arm64 이미지 2개를 GHCR에: respec-api:<sha-7자리> · respec-deploy:<sha-7자리>(compose · versions · env.example 묶음)
   └ SSH(deploy 계정, 강제 명령)로 "deploy sha-…" 한 줄
        서버 deploy.sh: 묶음 받기 → 점검(compose 문법 · 정책 · env 이름) → 교체(up -d --wait)
                        → 배포 직후 점검(/health 버전 · /me 401 · OPTIONS 204 · 시험 계정 /me 200)
                        통과 = 이 버전을 마지막 정상으로 기록 / 실패 = 직전 정상 버전으로 자동 되돌림
```

- 켜고 끄는 스위치: 레포 Variable `DEPLOY_ENABLED`(`true`일 때만 배포). `docs/**` · README만 바꾸면 배포가 안 돎.
- 배포는 한 번에 하나(서버 잠금) — 연달아 머지하면 순서대로. SSH가 끊겨도 서버에서 끝까지 돎.
- **PC 길**(Actions가 막혔을 때): `deploy/build-push.sh`(PC에서 arm64 빌드 → GHCR → 같은 `deploy` 명령). 11/15에 실제로 한 번 돌려 통과. 절차 `docs/runbook.md` 3절.
- nginx · 배포 스크립트 · bootstrap은 root 소유라 **배포로는 안 바뀜** — 바꾸는 PR은 "서버 반영: 필요"를 적고 `bootstrap.sh`를 다시 돌림(`deploy/server-setup.md` 8절).
- 현재 배포 태그 = `curl -s https://api.respecalarm.com/health`의 `version`.

## 3. 되돌리기

| 무엇 | 어떻게 | 걸리는 시간 |
|---|---|---|
| 앱 → 서버 함수 | `update public.server_routes set mode = 'edge' where kind = 'function' and name = '…'` (전부면 `where mode <> 'edge'`) | 앱이 표를 다시 읽을 때(최대 5분) |
| 예약 작업 | 같은 표의 `kind = 'job'` 줄을 `edge`로 | 다음 회차(5분 안) |
| pg_cron 명령(M1) | 원복 SQL(`supabase/ops/server-switch-rollback.sql`, 본 레포) · 다시 적용 SQL | 즉시 · 확인 20분 안 |
| 서버 이미지 | `ssh deploy@서버 rollback`(마지막 정상) 또는 `deploy sha-<이전>`(한 칸 전). 배포 실패는 자동 | 약 30 ~ 40초 |
| 서버가 멈춤 | pg_cron이 알아서 Edge로 이어받음(최악 약 17분, 문서에는 "20분 안") | — |

SQL 전문 · 확인 방법 · 이어받기 시간표 · 데모 전날 점검표는 [`docs/runbook.md`](docs/runbook.md). 서버를 새로 세우거나 끊는 일은 `deploy/server-setup.md` · `docs/종료_런북.md`.

## 운영 지표 · 살아 있음

`GET /ops/summary`가 합계 숫자만 줌(사용자 id · 토큰 · 요청 본문 · IP 없음): 주소별 응답 p50 · p95, 바깥 호출(카카오 하루 한도 · 푸시 · 예측 · Supabase), 예측이 원래 계산으로 떨어진 비율, 컨테이너 · 디스크 · 스왑, 하트비트 · 작업 · 스위치, LLM 지점별 14일(`ai_calls`, io · user_id · session_id는 안 읽음). 보는 곳은 웹 개발 보드의 "운영" 탭(`/ops.html`). 접근은 팀 로그인(`OPS_ALLOWED_USER_IDS`) 또는 `X-Ops-Key`(`OPS_KEY`).

| 겹 | 무엇 | 주기 | 끊기면 보이는 곳 |
|---|---|---|---|
| 서버 안 | scheduler의 운영 스레드가 api · 예측 서버 `/health` 확인 · 호스트 타이머가 컨테이너 메모리 · 재시작 수 | 1분 | 운영 화면 "서버 안" |
| DB 하트비트 | `server_heartbeat.alive_at`(기존) | 1분 | `/health/deep` · 운영 화면 · pg_cron이 Edge로 이어받음 |
| 바깥 | UptimeRobot(5분) · Actions `status`(09:23 KST · 버튼)가 `status/*.json` 커밋 | 5분 · 하루 | 메일 · Actions 실패 · `status/latest.json` |

이 레포는 공개라 `status/`에는 서버가 답하는지(`/health` · `/health/deep`)와 세 겹이 사는지(참 · 거짓)만 적음. 지표 전문까지 남기려면 레포 Variable `OPS_STATUS_FULL=true` — 응답 시간 · 호출 수 · 용량이 누구에게나 보임.

지표는 서버 메모리에만 있음(고정 크기라 안 늘어남) → 배포 · 재시작하면 응답 시간과 오늘 호출 수가 0부터. 카카오 수는 서버를 거친 것만(Edge도 같은 키를 씀).

## 4. 함수별 담당

Edge 함수 24개 중 23개의 서버판이 있음. **현재 모드는 운영 `server_routes`를 읽기만 해서 확인한 값**(11/15 18:39 KST, `canary` 대상 계정 0명). `(2-19)`를 단 다섯은 그 뒤에 옮긴 것이라 본 레포 마이그레이션 `20261129235500`이 적용되면 `edge`로 줄이 생김. `(E5)`를 단 AI 함수 10개와 자동 정리 작업 줄은 본 레포 마이그레이션 `20261130011500_server_routes_ai.sql`이 적용되면 `edge`로 줄이 생김(줄이 없으면 `edge`).

| Edge 함수 | 서버 쪽 | 스위치 키 `(kind, name)` | 현재 모드 |
|---|---|---|---|
| `place-search` | `POST /fn/place-search` | `function · place-search` | `edge` |
| `place-reverse` | `POST /fn/place-reverse` | `function · place-reverse` | `edge` |
| `alarm-suggest` (미리보기) | `POST /fn/alarm-suggest` | `function · alarm-suggest` | `edge` |
| `alarm-commit` (저장) | `POST /fn/alarm-commit` | `function · alarm-commit` | `edge` |
| `alarm-roll` (앱이 부름) | `POST /fn/alarm-roll` | `function · alarm-roll` | `edge` |
| `appointment-edit` (수정 · 삭제 · 복원 · 나가기) | `POST /fn/appointment-edit` | `function · appointment-edit` | `edge` |
| `account-delete` (계정 삭제) | `POST /fn/account-delete` | `function · account-delete` | `edge` (2-19) |
| `notify` (다른 사람 폰에 푸시) | `POST /fn/notify` | `function · notify` | `edge` (2-19) |
| `suggestion-apply` (알람 조정 제안 적용) | `POST /fn/suggestion-apply` | `function · suggestion-apply` | `edge` (2-19) |
| `briefing-device` (기기 키 발급 · 폐기) | `POST /fn/briefing-device` | `function · briefing-device` | `edge` (2-19) |
| `alarm-events-device` (폰 네이티브의 기록 올리기, 기기 키) | `POST /fn/alarm-events-device` | `function · alarm-events-device` | `edge` (2-19) |
| `voice-session` (대화 시작) | `POST /fn/voice-session` | `function · voice-session` | `edge` (E5) |
| `voice-turn` (대화 한 턴) | `POST /fn/voice-turn` | `function · voice-turn` | `edge` (E5) |
| `voice-commit` (앱이 부름, 대화 끝 정리) | `POST /fn/voice-commit` | `function · voice-commit` | `edge` (E5) |
| `voice-live-token` (실시간 음성 토큰) | `POST /fn/voice-live-token` | `function · voice-live-token` | `edge` (E5) |
| `routine-live-token` (아침 루틴 음성 토큰) | `POST /fn/routine-live-token` | `function · routine-live-token` | `edge` (E5) |
| `alarm-briefing` (기상 브리핑) | `POST /fn/alarm-briefing` | `function · alarm-briefing` | `edge` (E5) |
| `alarm-briefing-device` (기기 키) | `POST /fn/alarm-briefing-device` | `function · alarm-briefing-device` | `edge` (E5) |
| `group-status-device` (기기 키) | `POST /fn/group-status-device` | `function · group-status-device` | `edge` (E5) |
| `weekly-summary` (주간 요약) | `POST /fn/weekly-summary` | `function · weekly-summary` | `edge` (E5) |
| `timetable-extract` (시간표 사진, Claude) | `POST /fn/timetable-extract` | `function · timetable-extract` | `edge` (E5) |
| `alarm-roll` (5분마다 반복 회차) | scheduler | `job · alarm-roll` | `edge` |
| `wake-check` (5분마다 기상 확인) | scheduler | `job · wake-check` | `edge` |
| `suggestion-generate` (매일 18:00 KST 제안) | scheduler | `job · suggestion-generate` | `edge` |
| `voice-commit` (10분마다 대화 자동 정리) | scheduler | `job · voice-commit` | `edge` (E5) |

기기 키로 부르는 `alarm-events-device` · `alarm-briefing-device` · `group-status-device` 줄은 `server`로 바꿔도 폰에 닿지 않음: 네이티브가 앱이 저장한 Edge 주소로만 부름. 넘기려면 앱 · 네이티브 변경이 필요하고 네이티브 길에는 자동 넘김이 없음.

(2-19) 다섯 줄은 그 서버판이 배포된 것(`/health`의 `version`)을 확인한 뒤에만 `canary` · `server`로. 배포 전에 켜면 404이고 쓰기 함수는 Edge로 되돌아가지 않음.

(E5) 줄도 같음. 추가로 서버 env에 `GEMINI_API_KEY`(시간표 사진은 `ANTHROPIC_API_KEY`)가 있어야 하고, nginx 변경(브리핑 대기 · 시간표 본문 크기)을 서버에 반영한 뒤에 켬 — [`docs/runbook.md`](docs/runbook.md) 8절.

옮기지 않은 것:

| Edge 함수 | 상태 |
|---|---|
| `alarm-suggest-ml-test` | 안 옮김(개발용) |

DB 안 예약 작업 `friend-requests-expire` · `friend-records-purge`는 그대로. `voice-auto-commit`은 본 레포 마이그레이션 `20261130011500`부터 `run_job('voice-commit')` — 작업 줄이 `edge`면 지금처럼 Edge를 부름. 코드 위치는 `api/app/routers/`(경로) · `api/app/jobs*.py`(예약 작업) · 시험은 `api/tests/` + `dev/contract/`.

## 5. 측정값

이미 잰 값만(날짜 · 출처). 없는 칸은 "테스트 기간에 잼".

| 항목 | 값 | 날짜 · 출처 |
|---|---|---|
| 서버 | t4g.small(2 vCPU · 메모리 2GB) · swap 2GB · gp3 20GiB | 11/14 U5 |
| 컨테이너 메모리 | api 46MiB(한도 300) · scheduler 31MiB(한도 256). 서버 전체 사용 694MB / 1,834MB, swap 0 | 11/15 `docker stats` · `free` |
| 메모리 합계 ≤ 1.1GB(예측 서버 포함) · 24시간 뒤 swap | **테스트 기간에 잼**(예측 서버 1-11 뒤) | — |
| 디스크 | 5.5GB / 19GB(30%) | 11/15 `df` |
| 이미지 크기 | 258MB(api · scheduler 공용) | 11/15 `docker images` |
| `/health` 응답 | 서버 안 p50 8ms(10회) · PC에서 HTTPS p50 34ms · 최대 120ms(10회) | 11/15 |
| `/health/deep` 응답 | 94 ~ 179ms(3회, 공개 키 · DB · 스케줄러 확인 포함) | 11/15 |
| 함수 p95 (Edge 대비) · 카카오 일 사용량 · CPU 크레딧 잔량 | **테스트 기간에 잼** | — |
| 배포 시간 | Actions 76 ~ 111초(최근 8회 중 7회, 앞 배포를 기다린 1회는 157초) · 서버에서 `deploy` 35 ~ 38초(PC 길 38초 포함) | 11/15 Actions 기록 · `deploy.log` |
| 이미지 되돌리기 | 한 칸 전 32초 · 복귀 30초(교체 순간 `/health` 약 2초 502) | 11/15 실서버 |
| 재부팅 복구 | SSH 19초 · 컨테이너 30초 · HTTPS `/health` 26초(기준 180초) | 11/15 1-13 ④ |
| 감시 | api 정지 → 10분 안 메일 · 스케줄러 15분 정체 → 메일 3~4분 안(5분 주기) · 복구 메일 확인 | 11/15 UptimeRobot |
| 인증서 | 만료 2027-02-12(자동 갱신, `certbot.timer`) | 11/15 `certbot certificates` |
| 시험 | api pytest 1113 통과(1 건너뜀) · deploy 시험 5묶음(check-env 30 · smoke 38 · deploy 140 · compose 78 · nginx 99) · 계약 시험(Edge ↔ 서버) 230경우 중 227 같음 — 다른 3은 401 본문 모양(알려진 차이, `dev/contract/README.md`) | 11/15 |
| 로컬에서 처음부터 띄우기 | 새 폴더에서 문서대로 64초(레포 받기 8 · pytest 14 · prepare 5 · Supabase start 28 · env 3 · 서버 1 · check 4, 캐시 있는 상태). 처음 하는 PC는 이미지 받기로 몇 분 더 | 11/15 `docs/local-dev.md` |

## 개발

```bash
cd api && uv sync && uv run pytest                       # 서버 시험
bash deploy/tests/run.sh                                  # 배포 스크립트 · compose · nginx 시험(CI와 같음)
```

`deploy/tests/run.sh`는 bash(Windows는 Git Bash)와 Docker가 필요함. `shellcheck`가 없으면 정적 분석은 건너뛰고 CI에서 돎. 로컬 Supabase · 로그인 토큰까지 띄우는 순서는 [`docs/local-dev.md`](docs/local-dev.md).
