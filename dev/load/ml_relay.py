"""예측 서버 앞의 중계 (이 PC의 시험 스택에서만) — api가 부르는 이름 `prepare-ml`을 이 컨테이너가 맡고, 진짜 예측 서버로 넘기며 지연을 끼움.
컨테이너를 멈추면(docker stop) 운영에서 prepare-ml이 죽은 것과 같은 실패가 api에 보임(이름이 안 풀림 · 연결 실패).

  POST /__mode {"delay": 3.0}   지금부터 /predict에 이만큼(초) 늦게 답함   GET /__mode = 지금 값 · 받은 요청 수
"""

import json
import os
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM = os.environ.get("ML_UPSTREAM", "http://prepare-ml-real:8091")
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
STATE = {"delay": 0.0, "received": 0}
LOCK = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_: object) -> None:
        pass

    def reply(self, status: int, raw: bytes) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass  # 늦춘 사이에 api가 시간 제한으로 끊음

    def forward(self, data: bytes | None) -> None:
        headers = {k: v for k, v in self.headers.items() if k.lower() in ("content-type", "x-api-key")}
        request = urllib.request.Request(UPSTREAM + self.path, data=data, headers=headers)
        try:
            with OPENER.open(request, timeout=30) as response:
                self.reply(response.status, response.read())
        except urllib.error.HTTPError as error:
            self.reply(error.code, error.read())
        except OSError:
            self.reply(502, b'{"detail":"upstream unreachable"}')

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/__mode":
            with LOCK:
                return self.reply(200, json.dumps(STATE).encode())
        self.forward(None)

    def do_POST(self) -> None:  # noqa: N802
        data = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path == "/__mode":
            with LOCK:
                STATE.update(delay=float(json.loads(data)["delay"]))
                return self.reply(200, json.dumps(STATE).encode())
        with LOCK:
            STATE["received"] += 1
            delay = STATE["delay"]
        time.sleep(delay)
        self.forward(data)


if __name__ == "__main__":
    ThreadingHTTPServer.request_queue_size = 256
    ThreadingHTTPServer(("0.0.0.0", 8091), Handler).serve_forever()
