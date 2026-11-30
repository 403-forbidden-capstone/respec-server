# AI 함수 서버판 — Edge TypeScript를 1:1로 옮기는 규칙 (E5)

원본 = 본 레포 `supabase/functions/`. 목표는 **응답 · DB 쓰기 · 모델에 보내는 글이 Edge와 같은 것**. 고치거나 개선하지 않음(원본의 버그로 보이는 것도 그대로 옮기고 주석 한 줄).

## 파일 짝

| 본 레포 | 서버 |
|---|---|
| `_shared/ai/<이름>.ts` | `app/talk/<이름>.py` (`-` · `.`은 `_`) |
| `_shared/<이름>.ts` | `app/shared/<이름>.py` |
| `_shared/timetable/<이름>.ts` | `app/shared/timetable/<이름>.py` |
| `<함수>/index.ts` | `app/routers/<함수>.py` (`POST /fn/<함수>`) |

이미 옮긴 것은 다시 만들지 않음: `llm.ts` · `gemini.ts` · `schema.ts` · `render.ts` · `pricing.ts` · `prompts/` · `ai/schemas/` → `app/ai/`(관문 `gateway.py`), `read.ts` → `app/core/read.py`, `errors.ts` → `app/core/errors.py`, `http.ts` → `app/core/http.py`, `supabase.ts` · `db.ts` → `app/shared/supabase.py` · `db.py`, `tz.ts` → `app/shared/tz.py`, `calc/` → `app/shared/calc/`, `ring-package.ts` → `app/shared/ring_package.py`, `env.ts` · `keys.ts` · `auth.ts` → `app/shared/`.

## 이름 · 값

- 함수 · 변수는 `snake_case`, 상수는 그대로 `UPPER_CASE`, 클래스는 같은 이름. 파일 안 순서 · 인자 순서 · 개수는 원본과 같게 (객체 인자는 dict 하나로 받음)
- 객체(TS interface · type)는 **같은 칸 이름(camelCase 그대로)의 dict**. dataclass로 바꾸지 않음. 목록은 list, `Map`은 dict, `Set`은 set
- `undefined`인 칸은 dict에 **넣지 않고**, `null`은 `None`으로 넣음 (응답 JSON이 같아야 함)
- 날짜 `Date` = UTC `datetime`. `toISOString()` = `app.shared.js.to_iso`, `getTime()` = `js.ms`. 시간대 계산은 `app.shared.tz`
- 원본의 주석은 필요한 것만 한국어로 짧게. 각 파일 머리에 원본 경로 한 줄

## JavaScript와 다른 곳 (틀리기 쉬움)

- 정규식: JS의 `\d` `\w` `\b`는 ASCII. Python은 한글을 `\w`로 보므로 **`\d` → `[0-9]`, `\w` → `[A-Za-z0-9_]`, `\b` → ASCII 경계**(`(?a:\b)`). `\s`는 JS 공백 집합 — Python 기본 `\s`와 거의 같음(`﻿`만 다름). `$`는 `\Z`, `.replace`(g 없음)는 `count=1`, `$1` → `\1`, `lastIndex` · sticky는 `pattern.match(s, pos)`
- `Math.round` = `js.js_round`(0.5는 위로), 숫자 → 글자는 `js.js_number_to_string`, `Number(x)` = `js.js_number`
- 글자 길이 · `slice`: JS는 UTF-16 단위. 이모지가 섞일 수 있는 곳의 길이 제한 · 자르기는 UTF-16 기준으로
- `??`는 None일 때만, `||`는 빈 글 · 0도. `[...new Set(a)]`는 처음 나온 순서. `sort()`는 안정 정렬, 비교 함수는 `functools.cmp_to_key`
- `localeCompare`는 한글에서 코드 순서와 같음. 영문 대소문자가 섞인 정렬이면 확인할 것

## 서버 공통

- 오류: `HttpError(code, message, details)` → `AppError(code, message, details)` (같은 코드 · 문구)
- DB: `app.shared.supabase.Db` — supabase-js와 같은 모양 (`await db.from_("t").select("…").eq("a", v)` → `Result(data, error, count)`, `.is_` · `.in_` · `.not_` · `.maybe_single()`), `must("이름", await …)`. 모든 쿼리 · 조건 · 순서를 원본과 같게
- LLM: `request.app.state.llm`(`app.ai.gateway.LlmGateway.call_point`). `llm.ts`의 `callPoint`와 다른 점이 있으면 관문을 넓히고 까닭을 적음. `ai_calls` 칸은 원본과 같게
- 바깥 호출은 `app.core.safety.call` + `safety.http_timeout()` (README 안전장치 절). `asyncio.wait_for`로 httpx 요청을 끊지 않음
- 지금 시각 · 난수는 원본처럼 인자로 받을 수 있게 (시험이 넣음)

## 시험

1. 대조 자료: `node dev/ai_parity/record.mjs --repo <본 레포> --modules ai/ko,ai/view` → `api/tests/talk/fixtures/*.json.gz` (Edge 시험이 부른 입력 · 결과). 옮긴 모듈마다 만들고 커밋
2. 대조: `cd api && uv run pytest tests/talk` — 전부 같아야 함. 못 대조하는 함수만 `test_parity.py`의 `SKIP`에 까닭과 함께
3. 시험이 안 부르는 함수는 `record.mjs`가 이름을 알려 줌 → 원본 흐름 시험(`*.test.ts`)에서 중요한 것을 pytest로 옮김
4. 처리 함수(handler — DB · 모델을 받는 것)는 원본의 흐름 시험을 가짜 DB · 가짜 모델로 pytest에 옮김. **진짜 Gemini · Claude는 부르지 않음**
5. `uv run ruff check .` · `uv run ruff format --check .`
