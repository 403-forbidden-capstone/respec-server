# 부하 시험 · 장애 연습 도구 (완결점 3-1 · 3-4)

**이 PC의 격리 스택에서만 돎.** 진짜 카카오 · Expo · 운영 DB는 안 부르고, 스크립트는 로컬 주소(127.0.0.1 · localhost)만 받음.

본 레포 마이그레이션 `20261130113000` 전의 코드로 만든 로컬 DB는 `start` 직후부터 **운영 서버 `/health`를 1분마다 GET**함(자동 넘김 관찰). 그 뒤 코드로 만든 DB는 확인 주소가 비어 있음. 아래 4번 `prepare`는 어느 쪽이든 끄고 비움 — 옛 DB를 부하 시험 없이 쓸 때는 `update public.server_health set enabled = false, probe_url = null;`.

```text
가상 사용자(load.py) → api 컨테이너(상한 300MiB) → 로컬 격리 Supabase  (부하 시험: 바로 / 장애 연습: fakes.py의 DB 중계를 거쳐)
                       scheduler 컨테이너(256MiB)  → 가짜 카카오 · Expo(fakes.py)
두 컨테이너는 CPU 코어 0 · 1을 같이 씀 (t4g.small의 vCPU 2개 흉내)
```

## 준비

| 순서 | 명령 (모두 서버 레포 맨 위에서) |
|---|---|
| 1. 격리 스택 · 환경 파일 | `docs/local-dev.md`의 `prepare` → `start` → `env` |
| 2. 이미지 | `docker build -f api/Dockerfile api -t respec-api:load` |
| 3. 가짜 서비스 · DB 중계 (창 하나 차지) | `python dev/load/fakes.py --upstream 28321` |
| 4. 시험 계정 · 시드 · `dev/.stack/load.env` | `uv run --directory api python ../dev/load/load.py prepare` |
| 5. 서버 컨테이너 (부하 시험) | `LOAD_SUPABASE_PORT=28321 docker compose -f dev/load/compose.load.yml up -d` — DB에 바로 |
| 5. 서버 컨테이너 (장애 연습) | `docker compose -f dev/load/compose.load.yml up -d --force-recreate` — DB 중계를 거침(기본값) |
| 6. 확인 | `uv run --directory api python ../dev/load/load.py smoke` (전부 200) |

- `prepare`는 지난 시험 계정을 지우고 새로 시드한 뒤, 예약 작업 3개를 `server`로 바꾸고 자동 넘김을 끔
- 부하 시험은 DB 중계를 거치지 않음: 파이썬 중계는 동시 120명을 넘으면 연결을 못 받아 서버에 500이 생김(서버 한계가 아님)
- 포트를 바꿔 띄웠으면 `fakes.py --upstream … --proxy-port … --fake-port …`, compose는 `LOAD_SUPABASE_PORT` · `LOAD_FAKE_PORT` · `LOAD_API_PORT`, 스크립트는 `LOAD_API_URL` · `LOAD_FAKE_URL` · `LOAD_DB_CONTAINER`를 같이 맞춤

## 실행

```bash
uv run --directory api python ../dev/load/load.py run --stages 10,30,60,120,240 --seconds 150   # 약 14분
uv run --directory api python ../dev/load/load.py report     # dev/.stack/load-result.md · .svg
# 아래 장애 연습은 컨테이너를 DB 중계 설정으로 다시 띄운 뒤(5번 둘째 줄) — 직결이면 drill.py가 멈춤
uv run --directory api python ../dev/load/drill.py modes     # 장애 상태별 요청 결과
uv run --directory api python ../dev/load/drill.py failover  # 자동 넘김 · 복귀 시간
```

내리기: `docker compose -f dev/load/compose.load.yml down`, `fakes.py` 창 닫기, 격리 스택 `stop`.

## 예측 서버 (완결점 3-3)

예측이 정상 · 느림 · 죽음일 때 알람 계산(`alarm-suggest` · `alarm-commit`)의 응답 시간과 P80 대체 비율. 위 준비 1 ~ 4 · 가짜 서비스(3번)까지 한 뒤:

```bash
docker build -t respec-prepare-ml:local <본 레포>/services/prepare-ml
export LOAD_ML_IMAGE=respec-prepare-ml:local LOAD_ML_MODELS=<c1_mae.cbm · w4_mae.cbm이 있는 폴더의 절대 경로>   # 깃 밖에 둠
LOAD_SUPABASE_PORT=28321 docker compose -f dev/load/compose.load.yml -f dev/load/compose.ml.yml up -d api prepare-ml prepare-ml-real
uv run --directory api python ../dev/load/predict_drill.py        # dev/.stack/predict-drill.md
docker compose -f dev/load/compose.load.yml -f dev/load/compose.ml.yml down
```

- api가 부르는 `prepare-ml`은 지연을 끼우는 중계(`ml_relay.py`)이고 그 뒤에 진짜 예측 이미지. 중계 컨테이너를 멈추는 것이 "죽음"
- 대본이 로컬 DB에 예측 설정(`server_settings`)을 켜고 시험 계정 20개의 검증 프로필을 넣음. 끝나면 설정만 끄고 프로필 행은 로컬 DB에 남음
- 모델 파일이 없으면 본 레포 `services/prepare-ml/make_test_models.py`로 가짜 모델을 만들어 길만 확인할 수 있음(값 · 속도는 의미 없음)

## 가정 (결과를 읽을 때)

| 항목 | 가정 |
|---|---|
| 동시 사용자 | 한 사람이 3 ~ 9초 쉬고 요청 하나 (실제 앱보다 잦음) |
| 동작 비중 | 장소 검색 30 · 주소 5 · 미리보기 30 · 저장 12 · 수정 12 · 삭제 3 · 반복 만들기 8 — 일정 만드는 흐름으로 정한 값, 실측 아님 |
| 이동 수단 | 대중교통 50% · 도보 25% · 자동차 25%. 대중교통은 요청당 카카오 3번(경로 + 앞뒤 도보) |
| 바깥 지연 | 카카오 150ms · 푸시 200ms 고정 |
| DB | 같은 PC라 왕복이 거의 0 (운영은 서버 ↔ Supabase 네트워크가 더해짐) |
| CPU | 서버 컨테이너만 x86 코어 2개에 묶음 — t4g.small(ARM, CPU 크레딧, 기본 20%)과 다름. 부하 생성기 · DB 중계 · 로컬 Supabase도 같은 PC의 CPU를 씀. 크레딧 소진은 못 잼 |
| 예약 작업 | 거의 쉼 — 미확인 기상 알람 25건이 한 번, 반복 시드는 직접 입력이라 길찾기 0. scheduler 수치는 대기 상태에 가까움 |
| 앞단 | nginx(IP당 제한) 없이 api에 바로 |
| 예측 서버 | 끔 (11/29 운영 상태 `ml.enabled: false`) |
| '…역' 검색 | 보조 호출이 실패해도 서버가 삼켜 정상 200으로 답함 — 대체 응답으로 안 셈 |
| 대체 200 | 200이지만 카카오 값을 못 받아 근사 · 기록값 · 일부 구간으로 답한 것(`travel.source`, 경고 `KAKAO_FAILED` · `KAKAO_PARTIAL`) — 오류율과 따로 셈 |
