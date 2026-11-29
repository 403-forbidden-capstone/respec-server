"""운영 지표 — `/ops/summary` (합계 숫자만: 사용자 id · 토큰 · 요청 본문 · IP는 안 담음)

모으는 길
  api 프로세스      주소별 응답 시간(middleware) · 바깥 호출(instrument) · 자기 컨테이너 메모리 · 디스크
  scheduler 프로세스  1분마다(agent): api · 예측 서버가 사는지, 하트비트 · 스위치 표, ai_calls 집계, 자기 호출 · 메모리
                      → 같은 compose 망으로 api의 /ops/ingest에 보냄
  호스트 타이머     1분마다(deploy/ops/respec_ops_host.py): 컨테이너별 메모리 · 재시작 수 → 127.0.0.1의 /ops/ingest
                      (docker 소켓 · 호스트 폴더를 컨테이너에 붙이지 않음 — 타이머가 없어도 나머지는 그대로 나옴)
메모리는 늘지 않음: 표본은 고정 크기 링 버퍼(rings.py), 키(주소 · 바깥 호출 이름)는 정해진 목록, ai_calls는 줄 수 상한.
밖으로 여는 것은 GET /ops/summary 하나(nginx). /ops/ingest는 nginx가 404로 막고, 서버 키에서 만든 내부 토큰이 있어야 받음.
"""
