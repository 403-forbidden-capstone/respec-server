# LLM 문제 P1 ~ P5 — 전 · 후 숫자 (완결점 3-2)

2026-11-30 측정. 서버 `4481ee7`(#29 ~ #32 · #40 포함) · Edge 본 레포 `871c1e6`.

**운영 반영할 값**: Google AI Studio에서 flash-lite 분당 한도를 먼저 확인. 30 이상이면 `AI_LIMIT_CONCURRENCY=0`(지금 8 · 동시 12명은 좋아지고 40명 몰림은 나빠짐), 30 미만이면 `AI_LIMIT_RPM` · `AI_LIMIT_RPD`를 실제 한도 아래로 낮춤 (P2)

## 요약

| 문제 | 처음 숫자 | 바꾼 것 | 다시 잰 숫자 | 남은 것 |
|---|---|---|---|---|
| P1 한 단계 더 거쳐 늦어짐 | 운영 대화 호출 p50 1.5초 · p95 7.6초(한 번에 성공) | 늘 떠 있는 서버 · 연결 재사용 · 시도 8초 | 서버 처리 시간은 Edge와 비슷(로컬, 모델 0초 p50 서버 54 ~ 73ms · Edge 53 ~ 62ms) | 운영 '후' · 네트워크 왕복은 안 잼 |
| P2 몰리면 429 | 운영 301건 중 분당 관문에 막힘 1건 · 알람 음성 `rate_limit` 1건 | 동시 8 · 줄 20, 11/30 서버 한도 올림 | 동시 12턴 성공: 옛 값 4 → 지금 값 8 → 동시 수 관문을 끄면 12. 40명 몰림은 끄면 9 → 6 | Gemini 실제 한도 확인(11/6 기록은 분당 15) |
| P3 공급자가 느리거나 멈춤 | 운영 대화 호출 244건 중 실패 24(9.8%) | 4초 헤징 · 대체 모델 · 차단기 | 로컬: 주 모델이 늘 503이거나 30초 멈추면 서버 실패 0 · Edge 전부 실패. 503 25%는 서버 30/30 · Edge 26/30, 12초 지연 20%는 둘 다 30/30(p95 5.6초 · 12.1초) | 두 모델 다 503이면 둘 다 실패. 호출 2번짜리 턴 · 운영 값은 안 잼 |
| P4 비용이 새는 곳 | Gemini 비용 칸이 빈칸(못 잼) | 비용 기록 · 하루 1달러 · 사용자 하루 200호출 | 상한에서 멈춤(로컬). 실제 대화 한 턴 약 0.0022달러 · 최대 0.0031달러 → 1달러 ≈ 300턴 이상 | 경보 없음. 음성 비용은 `ai_calls`에 안 남음. 횟수는 메모리 |
| P5 서버가 멈추면 AI도 | AI는 Edge 직결(해당 없음) | AI도 서버 + Edge 사본 · 자동 넘김 | 운영 연습: 멈춘 뒤 200초에 전부 Edge, 켠 뒤 309초에 복귀 | 연습 중 AI 호출은 안 해 봄 |

## 재는 방법

| 구분 | 방법 | 한계 |
|---|---|---|
| 운영 | `ai_calls` 14일(11/17 ~ 11/30 14:30) 301줄을 11/30 14:58에 읽어 합계만. `io` · `user_id` · `session_id` 안 읽음(아래 SQL과 같은 규칙) | 서버가 처리한 Gemini 글 호출이 0건(비용 칸이 있는 줄 없음) → 운영 '후'는 **표본 없음**. 301줄 중 122줄이 11/25 하루 |
| 로컬 | PC 한 대의 격리 Supabase에서 Edge(`functions serve`)와 서버에 같은 `voice-turn`을 보냄. 모델은 가짜 서버(지연 · 503 지정) | 운영의 네트워크 거리 · 첫 호출 지연 · Edge 인스턴스 분산 · 실제 Gemini 한도는 없음. 표본 1 ~ 301턴, 조건마다 한 번씩 |
| 실제 모델 | 새 호출 없음. 같은 날 #40 스모크(로컬) 숫자를 다시 씀 | 표본 10쌍 |

가짜 답이라 한 턴의 모델 호출 수가 실제와 다름: 순서대로 시험(P1 · P3 · P4)은 LLM 호출 1번, 몰림 시험(P2)은 1 ~ 3번(실제 1 ~ 2번).

## P1 — 한 단계 더 거쳐서 늦어짐

**처음** (운영, 대화 두 지점 T1 · T2F)

| 결과 | 건수 | p50 | p95 |
|---|---|---|---|
| 한 번에 성공 | 184 | 1.54초 | 7.59초 |
| 다시 해서 성공 | 36 | 6.47초 | 21.84초 |
| 실패 | 24 | 5.93초 | 15.44초 |

**바꾼 것**: 요청이 서버(늘 떠 있음)를 지남 · 공용 HTTP 클라이언트로 연결 재사용 · 시도 하나 8초 · 시간 초과는 다시 안 보냄(#29 · #31 · #40).

**다시 잼** (`voice-turn` 전체 시간)

| 조건 | 턴 | Edge p50 · p95 | 서버 p50 · p95 |
|---|---|---|---|
| 가짜 모델 0초 (= 서버 · 함수가 쓰는 시간) | 30 | 62 · 88ms | 64 · 76ms |
| 가짜 모델 0초, 한 사람 110턴 | 110 | 53 · 84ms | 73 · 195ms |
| 가짜 모델 0초, 한 사람 301턴 (성공한 턴만) | Edge 300 · 서버 199 | 60 · 83ms | 54 · 79ms |
| 가짜 모델 1.5초 | 20 | 1,566 · 1,575ms | 1,566 · 1,590ms |
| 띄운 뒤 첫 호출 (여러 시험) | 각 1 | 329 ~ 466ms (한 번은 15.3초) | 44 ~ 274ms |
| 실제 Gemini (#40 스모크, 10쌍) | 10 | p50 1.9초 | p50 1.55초 |

- 로컬에서 서버가 쓰는 시간은 Edge와 비슷함(110턴 시험에서는 서버가 더 느림). 늦음의 대부분은 모델 응답 시간
- 운영의 앱 → 서버 · 서버 → DB 왕복은 안 잼. 로컬은 PC 한 대라 거리 차이가 없음
- 실제 Gemini 10쌍은 서버에 유리한 조건(9쌍에서 서버를 나중에 불러 캐시를 받음, 음성 · 글 턴이 섞임)

## P2 — 몰리면 한도 초과

**처음**: 운영 301줄 중 분당 관문에 막힌 것 1건(T1, `quota:RPM`) · 알람 음성에서 Gemini 호출이 낸 `rate_limit` 실패 1건. 사용량이 적어 잘 안 보임.

**바꾼 것**

- 서버 안전장치: LLM 동시 8 · 줄 20, 사용자당 분당 120요청(#29 · #30 · #31). 줄이 차거나 줄에서 8초 넘게 기다리면 거절
- 함수별 분당 관문 기본값 8(`AI_LIMIT_RPM`)은 Edge와 같은 값이지만 **서버는 1프로세스 합산이라 올림**(Edge는 인스턴스마다 따로 셈): 11/30 서버 `api.env`에 `AI_LIMIT_RPM=30` · `AI_LIMIT_RPD=3000` · `AI_LIMIT_CONCURRENCY=8`(다음 배포 때 적용, 비용 상한은 그대로)
- SQS 줄은 안 만듦

**주의 — Gemini 쪽 한도**: 11/6에 확인해 본 레포 `supabase/functions/_shared/ai/quota.ts`에 적어 둔 flash-lite 프로젝트 한도는 분당 15 · 하루 500으로, 올린 값(30 · 3000)보다 작음. 관문은 함수마다 따로 세서 합은 더 커질 수 있음. AI Studio에서 지금 한도를 확인하기 전에는 올린 효과를 말할 수 없음. 한도를 넘겨 Gemini가 429를 주는 상황은 아래 시험에 없음.

**다시 잼** (성공 / 보낸 턴, 거절은 모두 `LLM_UNAVAILABLE` · `RATE_LIMITED`)

| 몰림 | Edge 기본 | 서버 옛 값(분당 8 · 동시 4) | 서버 지금 값(30 · 8) | 서버 동시 관문 끔(30 · 0) | Edge 관문 다 끔 | 서버 관문 다 끔 |
|---|---|---|---|---|---|---|
| 12명 동시, 모델 1.5초 | 4/12 | 4/12 | 8/12 (p95 4.8초) | 12/12 (p95 6.2초) | 12/12 (p95 5.2초) | 12/12 (p95 7.8초) |
| 12명 5초 간격, 모델 1.5초 | 3/12 | 3/12 | 10/12 | — | — | — |
| 40명 동시, 모델 3초 | — | — | 9/40 | 6/40 | 40/40 (p95 9.9초) | 24/40 (p95 27.6초) |

- "관문 다 끔" = `AI_LIMIT_RPM` · `TPM` · `RPD` · `CONCURRENCY` 모두 0. p95는 성공 · 실패를 합친 턴 시간
- 12명 동시에서 지금 값의 거절 4건은 `AI_LIMIT_CONCURRENCY=8` 때문. 관문은 줄을 세우지 않고 바로 거절해 안전장치의 줄(20)이 안 쓰임
- 0이면 12턴 모두 성공. 다만 6턴은 두 번째 호출(답 검사 뒤 다시 부르기)이 분당 30에 막힌 채 첫 답으로 끝났고, p95 6.2초는 목표 6초를 조금 넘음
- 40명 동시에서는 0이 더 나쁨(9 → 6). 16턴은 줄이 차거나 줄에서 8초를 기다리다 거절, 18턴은 첫 호출 뒤 두 번째 호출이 분당 30에 막혀 약 10초가 지나 거절. 실패까지 걸린 시간 중간값이 1.0초 → 9.9초
- 0이면 함수별 동시 수 상한이 없어짐. api 안의 모든 LLM 호출이 동시 8 · 줄 20을 나눠 써서 대화 정리 · 주간 요약 · 브리핑의 긴 호출이 대화를 밀 수 있음. `api.env`는 scheduler도 같이 읽음. 이 영향과 메모리는 안 잼
- 5초 간격 몰림은 0으로 안 잼. 모든 몰림 시험은 한 번씩 잰 값
- 더 큰 몰림의 병목은 분당 30(한 턴 호출이 2번이면 분당 15턴, 분당 토큰 기본 20만 · 한 번 6,000 어림이면 분당 약 33번). 올리려면 Gemini 실제 한도가 먼저
- Edge 숫자는 로컬 인스턴스 하나의 값. 운영 Edge는 인스턴스가 나뉘어 관문이 더 느슨함

## P3 — 공급자가 느리거나 멈춤

**처음**: 운영 대화 호출 244건 중 실패 24(9.8%), 다시 해서 성공 36(14.8%). 전체 실패 코드 `UPSTREAM` 25 · `TIMEOUT` 5 · `RATE_LIMITED` 1 · `rate_limit`(알람 음성) 1.

**바꾼 것**(#31): 429 · 5xx · 끊김만 1번 다시 · 4초 안에 답이 없으면 대체 모델(gemini-3.8-flash)로 하나 더(헤징, 대화 지점 T1 · T2F만) · 실패하면 대체 모델 · 모델별 차단기(1분 10건 이상 중 절반 실패면 30초) · 그래도 안 되면 안내 문구.

**다시 잼** (로컬, 분당 관문 끔, 정상 응답 1.5초)

| 장애 흉내 (주 모델) | 턴 | Edge 성공 | Edge p50 · p95 | 서버 성공 | 서버 p50 · p95 | 서버가 한 일 |
|---|---|---|---|---|---|---|
| 없음 | 20 | 20 | 1.56 · 1.60초 | 20 | 1.57 · 1.59초 | — |
| 25% 확률로 503 | 30 | 26 | 1.57 · 2.57초 | 30 | 1.56 · 3.26초 | 대체 4 |
| 20% 확률로 12초 지연 | 30 | 30 | 1.57 · 12.09초 | 30 | 1.58 · 5.57초 | 헤징 3 |
| 늘 503 | 20 | 0 | 1.59 · 1.61초(실패) | 20 | 1.58 · 3.20초 | 대체 20. 차단 중(30초)에는 주 모델을 안 부르고, 지나면 1번 시험 |
| 30초 멈춤 | 8 | 0 | 15.05 · 15.06초(실패) | 8 | 5.57 · 5.60초 | 헤징 8 |
| 두 모델 다 503 | 8 | 0 | 1.59 · 1.63초 | 0 | 1.92 · 2.48초 | 처음 5턴은 둘 다 시도, 그 뒤는 대체만 부르고 안내 |

- 목표(p95 6초 이하 · 실패 3% 이하): 두 모델이 다 죽는 경우를 빼면, **호출이 1번인 턴**은 로컬 흉내에서 충족
- 호출이 2번인 턴은 안 잼. 어림으로 20% 지연이면 약 7초, 30초 멈춤이면 차단기가 열리기 전 약 11초. 운영 값은 아직 없음
- 설계의 "대화 한 턴 15초"는 **LLM 호출 하나**에 걸림. 한 턴(호출 2번 이상)의 마감은 요청 마감 30초(`core/safety/config.py` `REQUEST_BUDGETS`, Edge와 같음) → 완결점의 "한 턴 최대 15초"를 지키려면 코드 변경 필요
- 헤징 · 대체는 호출이 늘어 비용이 더 듦(대체 모델 단가가 더 높음)

## P4 — 비용이 새는 곳

**처음**: 운영 Gemini 줄의 `cost_usd`가 전부 빈칸. 있던 상한은 Edge 함수별 관문(분당 8 · 분당 토큰 20만 · 하루 300 · 동시 4, 인스턴스마다), 알람 음성(TTS) 프로젝트 하루 10 · 분당 2, 앱 규칙의 하루 대화 5개 · 대화당 말 100 · 한 사람 하루 AI 호출 300(DB로 셈).

**바꾼 것**(#31): 서버가 Gemini 호출마다 비용 기록(단가표: flash-lite 100만 토큰당 입력 0.30 · 출력 2.50달러) · 하루 1달러(한국 날짜, 헤징 · 대체 포함) · 사용자 하루 200호출. 막으면 `RATE_LIMITED` + `flags` `quota:*`.

**다시 잼**

| 시험 | Edge | 서버 |
|---|---|---|
| 실제 Gemini 대화 한 턴 비용(#40 스모크 9턴, 캐시를 뺀 어림) | 기록 없음 | 평균 약 0.0022달러 · 최대 0.0031달러 → 1달러 ≈ 300턴 이상 |
| 한 번 0.30달러짜리 가짜 응답 6턴(분당 관문 끔) | 6턴 모두 보냄(비용으로 막는 것 없음) | 4턴 뒤 2턴 거절(`quota:cost_day`), 장부 1.20달러 |
| 한 사람이 301턴(분당 관문 끔, 한 턴 호출 1번) | 300턴 성공 뒤 새 대화를 안 줌(앱 규칙 하루 300) | 199턴 성공, 201번째 호출부터 거절(깨우기 1번 포함, `quota:user_day`). 거절 줄도 앱 규칙의 300에 셈 |

- 위 한 턴 비용은 대화만. 알람 음성 · 대화 정리 비용은 빠짐. `ai_calls` 기록값 평균 0.0015달러는 바로 앞 Edge 호출의 캐시가 섞인 값이라 쓰지 않음
- 상한은 보내기 전 어림값으로 판단 → 마지막 호출만큼 넘을 수 있음(위의 1.20달러)
- `ai_calls.cost_usd`에는 답을 받은 글 호출만 남음. 알람 음성(TTS) · 헤징에서 진 쪽 · 시간 초과는 메모리 장부에 어림값으로만 셈 → 다시 켜면(`ai_calls`에서 합을 다시 읽음) 그만큼 빠짐
- 사용자별 횟수는 메모리라 배포하면 0부터. api · scheduler가 장부를 따로 듦
- 상한에 닿았을 때의 경보 메일은 없음(2-3 CloudWatch 뒤)

## P5 — 서버가 멈추면 AI도 멈춤

**처음**: AI는 Edge가 Gemini를 바로 불러 서버와 무관.

**바꾼 것**: AI 함수를 서버로(11/30, 시간표 사진만 Edge) · Edge 사본 유지(`edge_fallback`) · DB가 1분마다 `/health`를 봐서 5번 중 3번 실패면 앱에 `edge`를 돌려주고, 5번 연속 성공이면 다시 `server`(본 레포 #676).

**다시 잼**

| 11/30 운영 장애 연습 | 시각(KST) | 걸린 시간 |
|---|---|---|
| api 멈춤 | 14:48:40 | — |
| `down` 기록(502, 관찰 `ooooooofff`) → 앱 길 21개 전부 `edge`, Edge `place-search` 200(2,140ms) | 14:52:00 | 멈춘 뒤 **200초** |
| api 다시 켬 | 14:52:51 | — |
| `up` 기록(200) → 다시 서버, `place-search` 87ms | 14:58:00 | 켠 뒤 **309초** |

- 로컬 연습(#37): 넘김 218초 · 복귀 358초
- 로컬 DB 확인(11/30): `api`가 `down`이면 AI 10개를 포함한 함수 21개가 모두 `edge`, `up`이면 20개 `server`(시간표 사진 제외)
- 운영 연습에서 AI 호출은 안 해 봄. 넘어가기 전 약 3분 20초 동안 서버로 간 AI 호출은 실패할 것이고, 앱이 새 길을 받기까지 최대 1분이 더 걸릴 수 있음(11/29 전에 만든 앱은 최대 5분)
- 폰이 기기 키로 직접 부르는 알람 길은 서버를 못 쓰면 그 자리에서 Edge로 한 번 더 부름(코드 확인, 연습에서는 안 해 봄)
- `/health`는 살아 있고 AI만 고장(Gemini 키 · AI 주소만의 nginx 설정)이면 넘어가지 않음 → 그때는 스위치를 손으로(`docs/runbook.md`)

## 다음에 할 것

1. 서버로 나간 AI 호출이 쌓이면 아래 SQL을 다시 돌려 P1 · P3 · P4의 운영 '후'를 채움. 실패 줄은 비용 칸이 비어 서버 · Edge를 못 가림 → `server_health_events`의 `down` 구간은 빼고 봄
2. Gemini 실제 한도를 확인하고 맨 위 "운영 반영할 값" 반영 (P2)
3. 한 턴 전체 마감을 15초로 할지 결정, 호출 2번짜리 턴 재기 (P3)
4. 연습 때 AI 한 턴도 불러 보기 (P5)

<details><summary>운영 집계 SQL (읽기 전용 · 합계만 · io · user_id · session_id 안 읽음)</summary>

```sql
-- 완결점 3-2 — LLM 문제 P1 ~ P5의 운영 숫자 (읽기 전용 · 합계만)
-- io · user_id · session_id 칸은 읽지 않음. SQL 편집기에 통째로 붙여 한 번 실행하면 JSON 한 칸이 나옴.
-- side: 서버가 처음 Gemini 비용을 적은 때(= AI 스위치를 server로 바꾼 뒤 첫 성공)를 경계로
--   edge_before = 그 전(전부 Edge) · server = 그 뒤 서버 · edge_after = 그 뒤 비용 없이 성공한 Gemini 줄(Edge 길)
--   claude = 시간표 사진(두 곳 다 비용을 적어 나누지 않음)
--   AV(알람 음성)는 두 곳 다 비용 칸이 비어 경계 뒤 줄은 server에 넣음
with sw as (
  select min(created_at) as at from public.ai_calls where model like 'gemini%' and cost_usd is not null
),
c as (
  select
    case
      when model not like 'gemini%' then 'claude'
      when (select at from sw) is null or created_at < (select at from sw) then 'edge_before'
      when ok and cost_usd is null and point <> 'AV' then 'edge_after'
      else 'server'
    end as side,
    point, model, ok, error_code, latency_ms, attempts, cost_usd, flags, created_at
  from public.ai_calls
  where created_at >= now() - interval '14 days'
),
points as (
  select side, point,
    count(*) as calls,
    count(*) filter (where not ok) as failed,
    count(*) filter (where attempts > 1) as retried,
    count(*) filter (where error_code = 'RATE_LIMITED') as rate_limited,
    round(percentile_cont(0.5) within group (order by latency_ms) filter (where attempts > 0)) as p50_ms,
    round(percentile_cont(0.95) within group (order by latency_ms) filter (where attempts > 0)) as p95_ms,
    max(latency_ms) as max_ms,
    round(sum(cost_usd), 5) as cost_usd,
    to_char(min(created_at) at time zone 'Asia/Seoul', 'MM-DD HH24:MI') as first_kst,
    to_char(max(created_at) at time zone 'Asia/Seoul', 'MM-DD HH24:MI') as last_kst
  from c group by side, point
),
chat as (  -- 대화 한 턴의 두 지점 (T2F · T1): 한 번에 성공 / 재시도 뒤 성공 / 실패
  select side,
    case when not ok then 'failed' when attempts > 1 then 'retried_ok' else 'first_ok' end as outcome,
    count(*) as calls,
    round(percentile_cont(0.5) within group (order by latency_ms)) as p50_ms,
    round(percentile_cont(0.95) within group (order by latency_ms)) as p95_ms
  from c where point in ('T1', 'T2F') group by 1, 2
),
errors as (
  select side, coalesce(error_code, 'UNKNOWN') as error_code, count(*) as calls from c where not ok group by 1, 2
),
daily as (
  select to_char(created_at at time zone 'Asia/Seoul', 'MM-DD') as day, side,
    count(*) as calls, count(cost_usd) as calls_with_cost, round(sum(cost_usd), 5) as cost_usd
  from c group by 1, 2
),
flag_counts as (
  select side, f as flag, count(*) as calls from c, unnest(c.flags) as f group by 1, 2
)
select jsonb_pretty(jsonb_build_object(
  'taken_at', to_char(now() at time zone 'Asia/Seoul', 'MM-DD HH24:MI'),
  'server_since', (select to_char(at at time zone 'Asia/Seoul', 'MM-DD HH24:MI') from sw),
  'points', (select coalesce(jsonb_agg(to_jsonb(p) order by side, calls desc), '[]') from points p),
  'chat', (select coalesce(jsonb_agg(to_jsonb(x) order by side, outcome), '[]') from chat x),
  'errors', (select coalesce(jsonb_agg(to_jsonb(e) order by side, calls desc), '[]') from errors e),
  'daily', (select coalesce(jsonb_agg(to_jsonb(d) order by day desc, side), '[]') from daily d),
  'flags', (select coalesce(jsonb_agg(to_jsonb(g) order by side, calls desc), '[]') from flag_counts g),
  -- P5: 지금 스위치 · 자동 넘김 설정과 지난 넘김 기록
  'routes', (select jsonb_agg(to_jsonb(r)) from (select kind, mode, count(*) as n from public.server_routes group by kind, mode order by kind, mode) r),
  'health', (select jsonb_agg(to_jsonb(h)) from (select target, enabled, state, probe_url is not null as has_probe, to_char(last_observed_at at time zone 'Asia/Seoul', 'MM-DD HH24:MI') as observed_kst from public.server_health order by target) h),
  'health_events', (select coalesce(jsonb_agg(to_jsonb(e)), '[]') from (select to_char(at at time zone 'Asia/Seoul', 'MM-DD HH24:MI') as at_kst, target, from_state, to_state from public.server_health_events order by at desc limit 10) e)
)) as result;
```

</details>
