"""부하 · 장애 시험용 가짜 바깥 서비스 (이 PC에서만) — 진짜 카카오 · Expo · 운영 DB는 안 부름

  가짜 카카오 · Expo  http://<host>:FAKE_PORT/kakao/<이름> · /expo/send · /expo/receipts
  DB 중계(TCP)        127.0.0.1:PROXY_PORT → 127.0.0.1:UPSTREAM_PORT(로컬 Supabase 게이트웨이). 서버가 보내는 조각마다 늦추거나 끊을 수 있음
  조절                POST http://127.0.0.1:FAKE_PORT/__mode  {"kakao": {"delay": 0.2, "status": 200}, "expo": {...}, "db": {"delay": 0, "down": false}}
                      바꾼 칸만 덮음. GET /__mode = 지금 값 · 받은 요청 수

쓰는 법: python dev/load/fakes.py --upstream 28321   (포트 기본값: 가짜 28399 · DB 중계 28390)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

# 지연 기본값(초)은 평소 카카오 · Expo 응답을 흉내 낸 값 — 실측이 아니라 가정
MODE: dict[str, dict[str, object]] = {
    "kakao": {"delay": 0.15, "status": 200},
    "expo": {"delay": 0.2, "status": 200},
    "db": {"delay": 0.0, "down": False},
}
COUNTS: dict[str, int] = {}
LOCK = threading.Lock()


def kakao_body(name: str) -> object:
    if name == "local_keyword_url":
        return {
            "documents": [
                {
                    "id": str(1000 + i),
                    "place_name": f"시험 장소 {i}",
                    "x": f"{127.07 + i / 1000:.6f}",
                    "y": f"{37.55 + i / 1000:.6f}",
                    "road_address_name": "서울 광진구 능동로 209",
                    "address_name": "서울 광진구 군자동 98",
                    "category_name": "교육 > 대학교",
                }
                for i in range(5)
            ]
        }
    if name == "coord2address_url":
        return {
            "documents": [
                {"road_address": {"address_name": "서울 광진구 능동로 209", "building_name": "시험관"}}
            ]
        }
    if name == "transit_url":
        # 첫 · 마지막 구간이 도보가 아닌 경로 → 서버가 앞뒤 도보를 도보 길찾기 2번으로 더 부름(요청당 카카오 3번)
        step = {"properties": {"type": "BUS"}, "path": {"points": [[127.01, 37.55], [127.07, 37.55]]}}
        return {
            "status": "OK",
            "routes": [{"properties": {"totalTime": 2400, "type": "BUS"}, "steps": [step]}],
        }
    if name == "walk_url":
        return {"status": "OK", "route": {"properties": {"totalTime": 900}}}
    return {"routes": [{"result_code": 0, "summary": {"duration": 1500}}]}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_: object) -> None:
        pass

    def reply(self, status: int, payload: object) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def serve_fake(self, kind: str, body: object) -> None:
        with LOCK:
            COUNTS[kind] = COUNTS.get(kind, 0) + 1
            delay, status = float(MODE[kind]["delay"]), int(MODE[kind]["status"])
        time.sleep(delay)
        self.reply(status, body if status == 200 else {"message": "fake failure"})

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/__mode":
            with LOCK:
                return self.reply(200, {"mode": MODE, "counts": COUNTS})
        if path.startswith("/kakao/"):
            return self.serve_fake("kakao", kakao_body(path.rsplit("/", 1)[-1]))
        self.reply(404, {})

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        data = json.loads(self.rfile.read(length) or b"null")
        path = urlparse(self.path).path
        if path == "/__mode":
            with LOCK:
                for kind, patch in (data or {}).items():
                    MODE[kind].update(patch)
                return self.reply(200, {"mode": MODE})
        if path == "/expo/send":
            messages = data if isinstance(data, list) else [data]
            return self.serve_fake(
                "expo", {"data": [{"status": "ok", "id": str(uuid.uuid4())} for _ in messages]}
            )
        if path == "/expo/receipts":
            return self.serve_fake("expo", {"data": {}})
        self.reply(404, {})


async def pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, *, slow: bool) -> None:
    try:
        while chunk := await reader.read(65536):
            if MODE["db"]["down"]:
                break
            if slow and MODE["db"]["delay"]:
                await asyncio.sleep(float(MODE["db"]["delay"]))
            writer.write(chunk)
            await writer.drain()
    except (ConnectionError, asyncio.CancelledError):
        pass
    finally:
        writer.close()


async def proxy(upstream: int, port: int) -> None:
    async def handle(client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter) -> None:
        if MODE["db"]["down"]:
            client_writer.close()
            return
        try:
            server_reader, server_writer = await asyncio.open_connection("127.0.0.1", upstream)
        except OSError:
            client_writer.close()
            return
        await asyncio.gather(
            pipe(client_reader, server_writer, slow=True), pipe(server_reader, client_writer, slow=False)
        )

    server = await asyncio.start_server(handle, "127.0.0.1", port, backlog=512)
    async with server:
        await server.serve_forever()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--upstream", type=int, default=28321)
    ap.add_argument("--proxy-port", type=int, default=28390)
    ap.add_argument("--fake-port", type=int, default=28399)
    args = ap.parse_args()
    ThreadingHTTPServer.request_queue_size = 512
    fake = ThreadingHTTPServer(
        ("127.0.0.1", args.fake_port), Handler
    )  # 컨테이너는 host.docker.internal로 부름(Docker Desktop)
    threading.Thread(target=fake.serve_forever, daemon=True).start()
    print(
        f"가짜 카카오 · Expo :{args.fake_port} / DB 중계 :{args.proxy_port} → 127.0.0.1:{args.upstream}",
        flush=True,
    )
    asyncio.run(proxy(args.upstream, args.proxy_port))


if __name__ == "__main__":
    main()
