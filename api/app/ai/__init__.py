"""서버 LLM 모듈 — 본 레포 `supabase/functions/_shared/ai/llm.ts` · `gemini.ts` · `schema.ts` · `render.ts` · `prompts/index.ts`의 서버판
(완결점 L1 · L2의 바탕 — AI 함수 이전(E5)이 씀)

  gateway.py   지점 하나 부르기: 프롬프트 · 안전장치(시간 예산 · 재시도 · 차단기 · 동시 수 · 헤징 · 대체 모델 · 비용 상한) · 스키마 검증 · 기록 한 줄
  points.py    지점 설정(스키마 · effort · 출력 상한) — 시간 제한 · 상한 값은 core/safety/config.py
  llm_types.py 요청 · 응답 · 오류 · 결과 · ai_calls 칸
  gemini.py    Gemini generateContent REST
  schema.py    구조화 출력용 스키마 변형 · 검증
  render.py    프롬프트 템플릿 채우기
  prompts.py   프롬프트 md 읽기 · 이미지에 든 기본 판 (prompts/ · schemas/는 dev/gen_ai_assets.mjs가 만듦)
  prompt_store.py  서버 설정 표가 가리키는 판을 받아 씀 — 배포 없이 판 바꾸기 (완결점 L4)
  cost.py      단가 · 하루 비용 상한 · 사용자 하루 횟수
  records.py   ai_calls 쓰기 · 오늘 쓴 비용 읽기

지점(POINTS) 밖의 호출은 gateway.call_custom(글, 기상 대본 등) · gateway.call_direct(TTS 음성) — 차단기 · 동시 수 · 비용 장부는 같음.

Edge AI 함수는 서버가 죽었을 때의 비상용이라 그대로 둠 — 서버를 거치게 바꾸지 않음 (지형님 11/29).
"""
