"""상태 스냅샷(.github/scripts/status_snapshot.py) — 로컬 가짜 서버로 · 서버가 죽었을 때"""

import importlib.util
import json
import socket
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / ".github" / "scripts" / "status_snapshot.py"
KEY = "k" * 40


@pytest.fixture(scope="module")
def snap():
    spec = importlib.util.spec_from_file_location("status_snapshot", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/health":
            status, body = 200, {"status": "ok", "version": "sha-1"}
        elif self.path == "/health/deep":
            status, body = 503, {"status": "fail"}
        elif self.path == "/ops/summary" and self.headers.get("X-Ops-Key") == KEY:
            status, body = 200, {"schema": 1}
        else:
            status, body = 401, {"error": {}}
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()


NOW = datetime(2026, 11, 29, 20, 0, tzinfo=UTC)  # 한국은 11/30


def test_up_server(snap, server, tmp_path):
    got = snap.take(server, KEY, now=NOW, trigger="schedule", attempts=1)
    assert got["up"] is True and got["kst_date"] == "2026-11-30"
    assert got["health"]["version"] == "sha-1" and got["deep"]["status"] == 503
    assert got["summary"] == {"schema": 1} and got["summary_error"] is None
    snap.write(got, str(tmp_path))
    assert json.loads((tmp_path / "latest.json").read_text(encoding="utf-8")) == got
    assert (tmp_path / "2026-11-30.json").exists()
    assert KEY not in (tmp_path / "latest.json").read_text(encoding="utf-8")


def test_missing_or_wrong_key_is_recorded(snap, server):
    assert snap.take(server, "", attempts=1)["summary_error"] == "OPS_KEY 없음"
    assert snap.take(server, "wrong", attempts=1)["summary_error"] == "HTTP 401"


def test_dead_server_is_recorded_and_exit_code_is_1(snap, tmp_path, monkeypatch):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    monkeypatch.setattr(snap, "WAIT", 0)
    monkeypatch.setenv("OPS_KEY", KEY)
    got = snap.take(f"http://127.0.0.1:{port}", KEY, attempts=2, wait=0, timeout=2)
    assert got["up"] is False and got["health"]["status"] is None and got["health"]["error"]
    assert got["summary"] is None and got["summary_error"]


def test_main_writes_even_when_down(snap, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        snap, "fetch", lambda *a, **k: {"status": None, "ms": 1, "error": "URLError", "body": None}
    )
    monkeypatch.setenv("OPS_KEY", KEY)
    assert snap.main(["--out", str(tmp_path)]) == 1
    assert json.loads((tmp_path / "latest.json").read_text(encoding="utf-8"))["up"] is False
    assert KEY not in capsys.readouterr().out
