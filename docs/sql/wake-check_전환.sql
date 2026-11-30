-- wake-check shadow → server (완결점 2-10) — Supabase 대시보드 → SQL Editor에서 필요한 블록만 실행. 조건 · 순서: docs/wake-check_전환_준비.md
-- 마이그레이션이 아니라 운영 조작. ① ② ④는 읽기만, ③ ⑤는 주석을 풀어 한 줄씩


-- ① 지금 상태 — wake-check 작업 줄이 shadow여야 함
select kind, name, mode, updated_at from public.server_routes where kind = 'job' order by name;
select job_name, alive_at, last_success_at from public.server_heartbeat order by job_name;


-- ② Edge 응답 — 결과를 CSV로 받아 dev/wake_shadow_compare.py에 넣음. 보관이 짧아(보통 6시간) 24시간을 보려면 6시간 안마다 받아 파일을 늘림
select to_char(to_timestamp(floor(extract(epoch from created) / 300) * 300) at time zone 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') as boundary,
       (content::jsonb ->> 'checked')::int as checked,
       (content::jsonb ->> 'recorded')::int as recorded
from net._http_response
where content::text like '{"checked"%'
order by created desc
limit 80;


-- ③ 넘기기 — ①②와 서버의 푸시 토큰 확인이 끝난 뒤. 결과가 1줄이어야 함 (0줄 = shadow가 아니었음 → ①을 다시 봄)
-- update public.server_routes set mode = 'server' where kind = 'job' and name = 'wake-check' and mode = 'shadow' returning name, mode, updated_at;


-- ④ 넘긴 뒤 10분 안 — last_success_at이 새로 찍히고, Edge 응답의 새 줄은 안 쌓여야 함(pg_cron이 건너뜀. 넘긴 직후의 한 줄은 있을 수 있음)
select job_name, alive_at, last_success_at, now() - last_success_at as since_success from public.server_heartbeat where job_name = 'wake-check';
select created, status_code, left(content::text, 120) as content from net._http_response where content::text like '{"checked"%' order by created desc limit 3;


-- ⑤ 되돌리기 — 다음 회차부터 Edge. 겹쳐 돌아도 MISSED 기록 · 푸시는 한 번(DB 유니크 키 · claim_wake_nudges)
-- update public.server_routes set mode = 'shadow' where kind = 'job' and name = 'wake-check' returning name, mode, updated_at;
