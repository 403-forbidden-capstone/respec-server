# wake-check `shadow` → `server` 전환 준비 (완결점 2-10)

조건의 원본은 [runbook.md](runbook.md) 6-1. 이 문서는 지금까지 확인한 것, 넘기기 판단, 순서.

## 판단 (2026-11-30)

**지금 바로는 넘기지 않음.** 아래 두 가지가 확인되면 넘겨도 됨.

| # | 남은 확인 | 이유 |
|---|---|---|
| 1 | 서버 `api.env`에 `EXPO_ACCESS_TOKEN` | Edge에는 있음(10/29), 서버에는 11/16 기록 기준 없음(그 뒤 확인 기록 없음). Expo의 푸시 보안이 켜져 있으면 토큰 없는 푸시는 거절됨. 기록(`MISSED`)이 먼저 남아 **다시 보내지 않으므로 그 알림은 영영 안 감** |
| 2 | 실서버 shadow ↔ Edge 대조 1회 통과 | 결과가 아직 없음. 코드와 로컬 시험은 같지만 운영 값(키 · 설정 · 대상)에서의 확인은 이것뿐 |

## 확인한 것

| 확인 | 결과 |
|---|---|
| 실서버 상태 (11/30, 공개 주소) | `/health` 200 `version sha-45192df`, `/health/deep`의 `db` · `auth` · `scheduler` 모두 `ok` |
| Edge와 서버 코드 | 본 레포 `supabase/functions/wake-check` · `_shared/wake.ts` · `push*.ts`는 11/14 뒤 변경 없음 |
| 로컬 계약 시험 `wake` (Edge = 서버: `MISSED` 기록 · 푸시 · DB 행) | 11/30 본 레포 `b9618b54` + 서버 #41 브랜치에서 30 / 30 같음 |
| 로컬 `server` 모드 실행 (부하 시험 중, 11/30) | `checked=25 recorded=25 pushed=25`, 다음 두 회차 `checked=0` (다시 안 보냄) |
| 실서버 shadow ↔ Edge 대조 | **안 함** (서버 접속 · 운영 DB 조회 필요) |

계약 시험이 덮지 않는 것: 15분 뒤 푸시 영수증 확인(단위 시험만), 실제 Expo 전달.

## 서버에 필요한 값 (`/srv/respec/api.env`, scheduler 컨테이너가 읽음)

| 이름 | 필요 |
|---|---|
| `SUPABASE_URL` · `SUPABASE_SECRET_KEY` | 필수. shadow가 돌고 있으면 이미 있음 |
| `EXPO_ACCESS_TOKEN` | 필수로 봄 (위 판단 1) |
| `LOG_LEVEL` | `INFO`(기본). 더 높으면 대조에 쓸 줄이 안 남음 |
| `HEALTH_REQUIRE_SCHEDULER` | 감시 메일을 받으려면 `true` |

카카오 키 · 예측 서버 값은 wake-check에 필요 없음.

## 순서

서버 접속 명령은 [runbook.md](runbook.md) 맨 위(`ubuntu` = 관리 계정, `deploy` = 배포 계정). 값은 어디에도 찍지 않음.

### 1. 토큰 (대조보다 먼저 — 컨테이너를 다시 만들면 로그가 새로 시작함)

```bash
sudo grep -c '^EXPO_ACCESS_TOKEN=.' /srv/respec/api.env        # 1이면 이미 있음 → 마지막 줄 확인만
sudo nano /srv/respec/api.env                                  # EXPO_ACCESS_TOKEN=<Edge와 같은 Expo 접근 토큰>
sudo /usr/local/lib/respec/check-env.sh                        # 파일마다 OK
```

반영: PC에서 지금 태그를 그대로 다시 배포 (`status`의 `API_TAG`).

```bash
ssh -i ~/.ssh/respec-deploy-key deploy@<서버> status
ssh -i ~/.ssh/respec-deploy-key deploy@<서버> "deploy <API_TAG>"
```

확인 (서버에서, `set`이 나와야 함):

```bash
sudo docker exec respec-scheduler-1 sh -c '[ -n "$EXPO_ACCESS_TOKEN" ] && echo set || echo empty'
```

`empty`면 컨테이너가 다시 안 만들어진 것 → 같은 설정으로 다시 만듦:

```bash
sudo docker compose -p respec --project-directory /srv/respec -f /srv/respec/compose.yml --env-file /srv/respec/deploy.env --env-file /srv/respec/versions.env up -d --force-recreate api scheduler
```

토큰 값은 Expo 계정의 접근 토큰. Supabase Secrets는 값을 다시 보여 주지 않으므로, 처음 받은 곳의 사본이 없으면 Expo에서 새로 발급해 **Edge와 서버 두 곳에 같이** 넣음.

### 2. 대조

1. 대상 만들기: 시험 계정에 기상 알람을 두고 **확인하지 않음**. 울리고 30분이 지난 뒤의 첫 정시에 대상 1건이 됨.
2. 그 정시가 지나면(그리고 1의 반영 뒤 최소 몇 회차가 쌓이면) 두 파일을 만듦. Edge 응답은 보통 6시간만 남음.

```bash
ssh -i ~/.ssh/respec-server-key.pem ubuntu@<서버> 'sudo docker logs respec-scheduler-1 2>&1' > scheduler.log
```

Edge 쪽: [sql/wake-check_전환.sql](sql/wake-check_전환.sql) ② 결과를 CSV로 받아 `edge.csv`.

```bash
python dev/wake_shadow_compare.py scheduler.log edge.csv
```

`판정: 통과`(끝 코드 0)여야 함. `1 차이`가 있으면 이유(정시 직전 30초 안에 확인이 들어옴 등)를 적음. `부족`이면 더 모음, `실패`면 넘기지 않음. 두 파일은 올리지 않음.

### 3. 넘기기

[sql/wake-check_전환.sql](sql/wake-check_전환.sql) ③ — 결과 1줄. 반영은 다음 회차(5분 안).

### 4. 10분 안 확인

- SQL ④: `last_success_at`이 새로 찍힘, Edge wake-check 응답의 새 줄이 안 쌓임
- 서버 로그: `server job=wake-check boundary=… checked=… recorded=… pushed=…`, `server 실패` · `server 예외` 없음
- 실제 알림: 시험 계정 기상 알람을 확인하지 않고 두어 35분 뒤 본인 폰에 '기상 확인' 알림이 옴. `pushed`가 0이 아니어야 함

### 5. 문제면 되돌리기

SQL ⑤ (`mode = 'shadow'`) — 다음 회차부터 Edge. 서버가 멈추면 이 SQL 없이도 pg_cron이 Edge를 부름([runbook.md](runbook.md) 5절).
