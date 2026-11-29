"""호스트 타이머(deploy/ops/respec_ops_host.py) — docker 없이 가짜 출력으로"""

import importlib.util
import json
from pathlib import Path

import pytest

from app.ops.settings import internal_token

SCRIPT = Path(__file__).resolve().parents[3] / "deploy" / "ops" / "respec_ops_host.py"


@pytest.fixture(scope="module")
def host():
    spec = importlib.util.spec_from_file_location("respec_ops_host", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_token_matches_api(host):
    assert host.internal_token(" sb_secret_x ") == internal_token("sb_secret_x")


def test_read_env_value(host, tmp_path):
    env = tmp_path / "api.env"
    env.write_text('SUPABASE_URL=a\nSUPABASE_SECRET_KEY="sb_secret_x"\n', encoding="utf-8")
    assert host.read_env_value(env, "SUPABASE_SECRET_KEY") == "sb_secret_x"
    assert host.read_env_value(env, "NOPE") is None


@pytest.mark.parametrize(
    ("text", "bytes_"),
    [
        ("46.5MiB", int(46.5 * 1024**2)),
        ("1.2GiB", int(1.2 * 1024**3)),
        ("0B", 0),
        ("12kB", 12000),
        ("??", None),
    ],
)
def test_parse_size(host, text, bytes_):
    assert host.parse_size(text) == bytes_


def _fake_docker(*args):
    if args[0] == "ps":
        assert "label=com.docker.compose.project=respec" in args
        return "aaa\nbbb\n"
    if args[0] == "inspect":
        return json.dumps(
            [
                {
                    "Id": "aaa-full",
                    "RestartCount": 2,
                    "HostConfig": {"Memory": 314572800},
                    "Config": {"Labels": {"com.docker.compose.service": "api"}, "Env": ["SECRET=1"]},
                    "State": {"Status": "running", "OOMKilled": False, "Health": {"Status": "healthy"}},
                },
                {
                    "Id": "bbb-full",
                    "RestartCount": 0,
                    "HostConfig": {"Memory": 0},
                    "Config": {"Labels": {"com.docker.compose.service": "prepare-ml"}},
                    "State": {"Status": "exited", "OOMKilled": True},
                },
            ]
        )
    assert args[0] == "stats" and "aaa-full" in args and "bbb-full" not in args
    return json.dumps({"ID": "aaa-full", "MemUsage": "46MiB / 300MiB"}) + "\n"


def test_containers(host):
    rows = host.containers(_fake_docker)
    assert rows[0] == {
        "name": "api",
        "used_bytes": 46 * 1024**2,
        "limit_bytes": 314572800,
        "state": "running",
        "health": "healthy",
        "restarts": 2,
        "oom_killed": False,
    }
    assert rows[1]["used_bytes"] is None and rows[1]["oom_killed"] is True and rows[1]["limit_bytes"] is None
    assert "SECRET" not in json.dumps(rows)


def test_no_containers(host):
    assert host.containers(lambda *a: "") == []


def test_report_shape(host, tmp_path):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 10 kB\nSwapTotal: 4 kB\nSwapFree: 1 kB\n", encoding="ascii")
    body = host.report(lambda *a: "", meminfo, str(tmp_path))
    assert body["source"] == "host" and body["memory"]["swap_used_bytes"] == 3 * 1024
    assert body["disk"]["total_bytes"] > 0


def test_main_without_key_fails_quietly(host, tmp_path, monkeypatch, capsys):
    (tmp_path / "api.env").write_text("SUPABASE_URL=x\n", encoding="utf-8")
    monkeypatch.setattr(host, "APP_DIR", str(tmp_path))
    assert host.main() == 1
    assert "SUPABASE_SECRET_KEY" in capsys.readouterr().err
