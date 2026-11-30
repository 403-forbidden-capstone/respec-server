# wake-check `shadow` → `server` 전환 준비 (완결점 2-10)

넘기기 전 확인 조건 · SQL의 원본은 [runbook.md](runbook.md) 6-1. 이 문서는 지금까지 확인한 것과 서버에 넣을 값.

## shadow 차이 기록

| 확인 | 상태 |
|---|---|
| 실서버 shadow 로그 ↔ Edge 응답(`net._http_response`) 대조 | **안 함** — 서버 접속 · 운영 DB 조회가 필요(헤드 · 지형님). 방법: `api/README.md` "Edge와 대조하는 법" |
| 로컬 계약 시험 `wake` 그룹(Edge = 서버: `MISSED` 기록 · 푸시 · DB 행) | 11/30 서버 #35 브랜치 전체 실행에서 `wake` 30경우 모두 같음 |
| 로컬 `server` 모드 실행(부하 시험 중) | 11/30 scheduler 로그: `server job=wake-check boundary=2026-11-30T01:25:00Z checked=25 recorded=25 pushed=25 claimed=0 nudged=0 …`(시드한 미확인 알람 25개 전부 기록 · 가짜 Expo로 푸시), 다음 두 회차(01:30 · 01:35)는 `checked=0`(다시 안 보냄) |

계약 시험이 덮지 않는 것: 15분 뒤 푸시 영수증 확인(단위 시험만), 실제 Expo 전달.

## 서버에 필요한 값 (`/srv/respec/api.env`, scheduler 컨테이너가 읽음)

| 이름 | 필요 | 확인 (값은 안 찍음) |
|---|---|---|
| `SUPABASE_URL` · `SUPABASE_SECRET_KEY` | 필수 (없으면 scheduler가 안 뜸 — shadow가 돌고 있으면 이미 있음) | `sudo /usr/local/lib/respec/check-env.sh` |
| `EXPO_ACCESS_TOKEN` | Edge 비밀값 목록에 있으면 서버에도 필수. Expo 프로젝트에서 "Enhanced Security for Push Notifications"를 켰으면 없을 때 푸시가 전부 거절됨 | Edge: 대시보드 Edge Functions → Secrets에 이름이 있는지 / 서버: `sudo grep -c '^EXPO_ACCESS_TOKEN=.' /srv/respec/api.env` 가 `1` |
| `LOG_LEVEL` | `INFO`(기본) — `server job=` 줄로 확인 | |
| `HEALTH_REQUIRE_SCHEDULER` | 감시를 쓰려면 `true` | |

카카오 키 · 예측 서버 값은 wake-check에 필요 없음. 값을 넣었으면 컨테이너를 다시 만들어야 읽음(`deploy/server-setup.md`의 env 반영).

## 넘기는 순서

1. 위 표의 값 확인 → 넣었으면 반영
2. 대조(24시간, `api/README.md`) — 0이 아닌 정시 1번 이상, 수가 같음
3. SQL: `update public.server_routes set mode = 'server' where kind = 'job' and name = 'wake-check';`
4. 10분 안: 로그 `server job=wake-check boundary=…`, `server_heartbeat.last_success_at` 갱신, Edge wake-check 응답이 새로 안 쌓임: `select created from net._http_response where content::text like '{"checked"%' order by created desc limit 3;`(이 표에는 서버 관찰 · alarm-roll 응답도 쌓이므로 본문으로 거름)
5. 시험 계정 기상 알람을 확인하지 않고 두어 35분 뒤 본인 푸시가 오는지
6. 문제면 `mode = 'shadow'` (다음 회차부터 Edge)
