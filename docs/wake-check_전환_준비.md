# wake-check `shadow` → `server` 전환 준비 (완결점 2-10)

조건의 원본은 [runbook.md](runbook.md) 6-1. 이 문서는 지금까지 확인한 것, 넘기기 판단, 순서.

## 판단 (2026-11-30)

**지금 바로는 넘기지 않음.** 아래 두 가지가 끝나면 넘겨도 됨.

| # | 남은 것 | 이유 |
|---|---|---|
| 1 | 서버 `api.env`의 `EXPO_ACCESS_TOKEN`과 Expo 인증 통과 확인 (1절) | Edge에는 있음(10/29), 서버에는 11/16 기록 기준 없음(그 뒤 확인 기록 없음). 토큰이 틀렸거나 필요한데 없으면 푸시만 실패함: `MISSED` 기록이 먼저 남고 작업은 성공으로 적혀 Edge가 이어받지 않으며 **다시 보내지 않음** |
| 2 | 실서버 shadow ↔ Edge 대조 통과 (2절, 6-1 기준 24시간) | 결과가 아직 없음. 코드와 로컬 시험은 같지만 운영 값(키 · 설정 · 대상)에서의 확인은 이것뿐 |

## 확인한 것

| 확인 | 결과 |
|---|---|
| 실서버 상태 (11/30, 공개 주소) | `/health` 200 `version sha-45192df`, `/health/deep`의 `db` · `auth` · `scheduler` 모두 `ok` |
| Edge와 서버 코드 | 본 레포 `supabase/functions/wake-check` · `_shared/wake.ts` · `push*.ts`는 11/14 뒤 변경 없음 |
| 로컬 계약 시험 `wake` (Edge = 서버: `MISSED` 기록 · 푸시 · DB 행) | 11/30 본 레포 `b9618b54` + 서버 #41 브랜치에서 30 / 30 같음 |
| 로컬 `server` 모드 실행 (부하 시험 중, 11/30) | `checked=25 recorded=25 pushed=25`, 다음 두 회차 `checked=0` (다시 안 보냄) |
| 푸시가 401 · 403일 때 (`app/shared/push.py` · `notify.py`) | 로그 `[notify] 푸시 전송 실패 WAKE_MISSED PUSH_NOT_CONFIGURED …`. 작업 자체는 성공 |
| `server` 모드 실행 시각 | **정시**(Edge와 같은 때, 지금 시각 기준). 그 전에는 정시 30초 전에 돌아 07:00 알람이 07:34:30에 처리됐음 — 11/30 고침. `tests/test_scheduler.py`, 로컬 스택에서 실제 스케줄러로 확인 |
| 실서버 shadow ↔ Edge 대조 | **안 함** (서버 접속 · 운영 DB 조회 필요) |

계약 시험이 덮지 않는 것: 15분 뒤 푸시 영수증 확인(단위 시험만), 실제 Expo 전달, 실행 시각(스케줄러 시험이 따로 봄).

## 서버에 필요한 값 (`/srv/respec/api.env`, scheduler 컨테이너가 읽음)

| 이름 | 필요 |
|---|---|
| `SUPABASE_URL` · `SUPABASE_SECRET_KEY` | 필수. shadow가 돌고 있으면 이미 있음 |
| `EXPO_ACCESS_TOKEN` | 필수로 봄 (위 판단 1). api 컨테이너의 `notify` · 약속 수정 푸시도 같은 값을 씀 |
| `LOG_LEVEL` | `INFO`(기본). 더 높으면 대조에 쓸 줄이 안 남음 |
| `HEALTH_REQUIRE_SCHEDULER` | 감시 메일을 받으려면 `true` |

카카오 키 · 예측 서버 값은 wake-check에 필요 없음.

## 순서

서버 접속 명령은 [runbook.md](runbook.md) 맨 위(`ubuntu` = 관리 계정, `deploy` = 배포 계정). 값은 어디에도 찍지 않음.

**먼저 배포를 끝냄**: 올릴 api 변경(#41, 실행 시각 고침)과 1절의 토큰 반영을 모두 마친 뒤 2절을 시작함. 컨테이너가 다시 만들어지면 로그가 새로 시작하므로, 대조가 끝날 때까지 서버 레포의 `api/**` · `deploy/**` 머지 · 배포 · env 반영을 하지 않음.

### 1. 토큰

```bash
sudo grep -c '^EXPO_ACCESS_TOKEN=.' /srv/respec/api.env        # 1이면 이미 있음 → 아래 '확인' 두 개만
sudo nano /srv/respec/api.env                                  # EXPO_ACCESS_TOKEN=<Expo 접근 토큰>
sudo /usr/local/lib/respec/check-env.sh                        # 파일마다 OK
```

토큰 값은 Expo 계정의 접근 토큰. Supabase Secrets는 값을 다시 보여 주지 않으므로 처음 받은 곳의 사본이 없으면 Expo에서 새로 발급해 **서버에만** 넣음. 지금 동작하는 Edge의 값은 바꾸지 않고, Expo의 옛 토큰도 지우지 않음.

반영: PC에서 지금 태그를 그대로 다시 배포 (`status`의 `API_TAG`).

```bash
ssh -i ~/.ssh/respec-deploy-key deploy@<서버> status
ssh -i ~/.ssh/respec-deploy-key deploy@<서버> "deploy <API_TAG>"
```

확인 1 (서버에서, `set`이 나와야 함):

```bash
sudo docker exec respec-scheduler-1 sh -c '[ -n "$EXPO_ACCESS_TOKEN" ] && echo set || echo empty'
```

`empty`면 컨테이너가 다시 안 만들어진 것 → 같은 설정으로 다시 만듦:

```bash
sudo docker compose -p respec --project-directory /srv/respec -f /srv/respec/compose.yml --env-file /srv/respec/deploy.env --env-file /srv/respec/versions.env up -d --force-recreate api scheduler
```

확인 2 — Expo가 이 토큰을 받는지. 없는 기기 번호로 한 건을 보내 보는 것이라 아무에게도 알림이 가지 않고 DB를 건드리지 않음:

```bash
sudo docker exec -i respec-scheduler-1 python - <<'EOF'
import asyncio, os
from app.shared import push
m = {"to": "ExponentPushToken[respec-token-check]", "title": "t", "body": "b"}
r = asyncio.run(push.send_expo_messages([m], push.SendOptions(os.environ.get("EXPO_ACCESS_TOKEN"))))
print(r.get("reason") or "거절 없음", "sent=%d failed=%d" % (r["sent"], r["failed"]))
EOF
```

| 출력 | 뜻 |
|---|---|
| `거절 없음 …` | 통과 (`sent` · `failed` 수는 상관없음) |
| `PUSH_NOT_CONFIGURED …` | 토큰이 틀렸거나 필요한데 없음 → 넘기지 않음 |
| `PUSH_UNAVAILABLE …` | 판단 못 함(연결 · Expo 쪽) → 잠시 뒤 다시. 계속 이러면 로그 · 네트워크를 확인하기 전에는 넘기지 않음 |

(이 명령은 로컬에서 가짜 Expo 응답으로만 확인함. 실제 Expo에는 보내 보지 않음.)

### 2. 대조

1. 대상 만들기: 시험 계정에 기상 알람을 두고 **확인하지 않음**. 울리고 30분이 지난 뒤의 첫 정시에 대상 1건이 됨. 대조 기간 안에 1건 이상 있어야 함.
2. **6시간 안마다** [sql/wake-check_전환.sql](sql/wake-check_전환.sql) ② 결과를 CSV로 받음(`edge1.csv`, `edge2.csv` …). Edge 응답은 보통 6시간만 남음.
3. 마지막 Edge 결과를 받은 **뒤에** 서버 로그를 받아 견줌. 로그를 `grep`으로 거르지 않음(`heartbeat ok` 줄이 필요).

```bash
ssh -i ~/.ssh/respec-server-key.pem ubuntu@<서버> 'sudo docker logs respec-scheduler-1 2>&1' > scheduler.log
```

```bash
python dev/wake_shadow_compare.py scheduler.log edge1.csv edge2.csv edge3.csv edge4.csv edge5.csv
```

| 판정 (끝 코드) | 할 일 |
|---|---|
| 통과 (0) | 겹친 정시 288개(24시간) 이상, 대상 있던 정시 있음. `1 차이`가 있으면 이유(정시 직전 30초 안에 확인이 들어옴 등)를 적음 |
| 실패 (1) | 넘기지 않음. 다름 · 빠짐 · 로그 문제 · 서버 기록 끊김의 이유를 먼저 봄 |
| 부족 (2) | 더 모음 |

24시간보다 짧게 보고 넘기는 것은 지형님 결정 — `--min-boundaries <정시 수>`(12 = 1시간)로 돌리고 이유를 적음. 받은 파일들은 올리지 않음.

### 3. 넘기기

[sql/wake-check_전환.sql](sql/wake-check_전환.sql) ③ — 결과 1줄. 다음 회차부터 서버. 정시 직전 30초 사이에 실행하면 그 정시 한 번은 Edge가 처리함.

서버의 **첫 정시에는 Edge도 같이 돎**(서버 성공 기록이 아직 없어 pg_cron이 한 번 더 부름). 기록 · 푸시는 DB 유니크 키 · `claim_wake_nudges`가 한 번만 되게 함. 그 회차의 서버 로그가 `recorded=0`이어도 Edge가 먼저 처리한 것.

### 4. 확인

10분 안:

- SQL ④: `last_success_at`이 새로 찍힘, Edge wake-check 응답의 새 줄이 안 쌓임(넘긴 직후의 한 줄은 정상)
- 서버 로그에 `server job=wake-check boundary=… checked=… recorded=… pushed=…`가 있고 실패 줄이 없음:

```bash
sudo docker logs --since 15m respec-scheduler-1 2>&1 | grep -E "job=wake-check|푸시 전송 실패|푸시 실패|푸시 영수증|회차 놓침"
```

35분 뒤 실제 알림: 시험 계정 기상 알람을 확인하지 않고 두면 본인 폰에 '기상 확인' 알림이 옴(`pushed`가 0이 아님). 안 오거나 위 명령에 `server 실패` · `server 예외` · `푸시 … 실패` 줄이 있으면 5절. 넘긴 다음 날에도 같은 명령을 `--since 24h`로 한 번 더 봄.

### 5. 문제면 되돌리기

SQL ⑤ (`mode = 'shadow'`) — 다음 회차부터 Edge. 서버가 멈추면 이 SQL 없이도 pg_cron이 Edge를 부름([runbook.md](runbook.md) 5절). 이미 `MISSED`로 기록되고 푸시만 실패한 알람은 되돌려도 다시 보내지 않음.
