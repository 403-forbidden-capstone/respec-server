"""가짜 모델 서버 (계약 시험 전용) — Gemini generateContent · TTS(interactions) · Live 1회용 토큰(auth_tokens) · Anthropic Messages.
진짜 모델(Google · Anthropic)은 부르지 않음. 키는 시험용 가짜 값만(ai_settings.py).

  POST /gemini/v1beta/models/<모델>:generateContent   글 · JSON 답
  POST /gemini/v1beta/interactions                    TTS 음성(요청 내용에서 만든 작은 WAV)
  POST /gemini/v1beta/auth_tokens                     Live 1회용 토큰
  POST /anthropic/v1/messages                         Claude (시간표 사진)
  GET  /__log      받은 요청 목록 [{seq, api, point, path, headers(키 값 없음), body, answered}]
  POST /__script   {"rules": [...]}  이 경우의 답 규칙 (기록 · 번호도 비움)
  POST /__reset    규칙 · 기록 비우기

답 고르기(요청 내용으로만 — 같은 요청이면 Edge · 서버에 같은 답):
  지점 = 요청의 출력 스키마 칸 이름(T1 · T2F · T2 · T5 · AW · WS), Claude는 TT, 그 밖은 api 이름(TTS · LIVE)
  규칙 = {"point": 지점, "contains": user 글에 있어야 하는 글자?, "model": 모델 이름?, "times": 이 규칙을 쓸 횟수?, "reply": 답}
         위에서부터 처음 맞는 것. 맞는 규칙이 없으면 본 레포 녹화 자료(사본의 fixtures)의 답
  답     = {"json": 값} · {"text": 글} · {"status": 번호, "error"?, "headers"?, "raw"?} · {"finish": "SAFETY" 등} · {"block": "SAFETY"}
           · {"stop": Claude stop_reason} · {"delay": 초} · {"drop": true}(답 없이 끊음) · {"body": 응답 본문 그대로} · {"usage": {...}}
           · TTS {"no_audio": true} · LIVE {"name": 값 | null}
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import struct
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import ai_settings as cfg  # noqa: E402

FIXTURES = HERE.parent / ".stack" / "supabase" / "functions" / "_shared"
HOST, PORT = "127.0.0.1", cfg.FAKE_MODEL_PORT
LOCK = threading.Lock()
LOG: list[dict] = []
RULES: list[dict] = []
COUNTS: dict[str, int] = {}

# 비교하는 머리글 (키 값은 안 남기고 가짜 키와 같은지만). 그 밖(User-Agent · X-Stainless-* · 연결 관리)은 안 봄 — README "정규화"
KEPT_HEADERS = ("content-type", "accept", "anthropic-version", "anthropic-beta", "authorization")
KEY_HEADERS = {"x-goog-api-key": cfg.GEMINI_KEY, "x-api-key": cfg.ANTHROPIC_KEY}

AW_ANSWER = {
    "level1": "좋은 아침이야. 어제 세운 다짐을 기억하자. 천천히 일어나 보자.",
    "level2": "이제 일어나야 해. 오늘은 꼭 바로 일어나자. 지금 준비를 시작하자.",
    "level3": "야! 얼른 일어나! 어제 약속했잖아! 이불에서 나와!",
    "level4": "야! 지금 당장 일어나! 시간이 없어! 빨리 움직여!",
}
WS_ANSWER = {
    "summary": "이번 주에는 발표 준비를 꾸준히 한 점이 눈에 띄어요. 기록한 날마다 할 일을 챙긴 것을 잘했어요. 다음 주에는 조금 일찍 잠들어 보면 어떨까요."
}
T5_DEFAULT = {"diary": "오늘은 수업에 다녀오고 팀플 발표를 준비했다."}


FIXTURE_POINTS = ("T1", "T2F", "T2", "T5", "AW", "WS", "TT")
CACHE: dict[str, tuple[str, dict]] = {}


def _fixture(point: str) -> tuple[str, dict]:
    """본 레포 녹화 자료의 (답 글, 사용량) — 시작할 때 한 번 읽어 둠(실행 중에 사본 파일을 읽으면 Windows에서 functions serve가
    "File change detected"로 다시 뜨는 일이 있었음)"""
    if point not in CACHE:
        CACHE[point] = _load_fixture(point)
    return CACHE[point]


def _load_fixture(point: str) -> tuple[str, dict]:
    if point == "TT":
        raw = json.loads((FIXTURES / "timetable" / "fixtures" / "answer-everytime.json").read_text(encoding="utf-8"))
        return json.dumps(raw["answer"], ensure_ascii=False), {"input_tokens": 1600, "output_tokens": 240}
    path = FIXTURES / "ai" / "fixtures" / f"{point}.json"
    if not path.is_file():
        answer = {"AW": AW_ANSWER, "WS": WS_ANSWER, "T5": T5_DEFAULT}.get(point, {})
        return json.dumps(answer, ensure_ascii=False), {"input_tokens": 900, "output_tokens": 180}
    raw = json.loads(path.read_text(encoding="utf-8"))["response"]
    text = "".join(b.get("text", "") for b in raw["content"] if b.get("type") == "text")
    if point == "T2":  # 녹화(T2.v2)는 지금 출력 스키마(extract.v2)의 새 칸이 없음 → 빈 값으로 채움
        text = json.dumps(_complete_t2(json.loads(text)), ensure_ascii=False)
    return text, raw["usage"]


def _complete_t2(answer: dict) -> dict:
    empty = {
        "behavior": [],
        "alarm_feedback": [],
        "day_review": {"events": [], "memorable": ""},
        "mood_condition": {"mood": [], "valence": None, "fatigue": 0, "stress": 0, "causes": [], "source": "inferred"},
        "habit_signals": [],
        "goals_routine": {"goals": [], "wanted_routine": ""},
    }
    out = {**empty, **answer}
    out["todos"] = [{"appointment_title": "", **todo} for todo in out.get("todos") or []]
    return out


def point_of(api: str, body: Any) -> str:
    if api == "tts":
        return "TTS"
    if api == "token":
        return "LIVE"
    if api == "anthropic":
        return "TT"
    schema = ((body or {}).get("generationConfig") or {}).get("responseJsonSchema") or {}
    props = set((schema.get("properties") or {}).keys())
    if {"reply", "acts", "end"} <= props:
        return "T1"
    if "level1" in props:
        return "AW"
    if props == {"summary"}:
        return "WS"
    if "diary" in props:
        return "T5"
    if "schema_version" in props:
        return "T2"
    if "fact_feedback" in props:
        return "T2F"
    return "?"


def user_text(api: str, body: Any) -> str:
    if not isinstance(body, dict):
        return ""
    if api == "generate":
        return "".join(
            p.get("text", "") for c in body.get("contents") or [] for p in c.get("parts") or [] if isinstance(p, dict)
        )
    if api == "tts":
        return "".join(
            c.get("text", "") for i in body.get("input") or [] for c in i.get("content") or [] if isinstance(c, dict)
        )
    if api == "anthropic":
        out = []
        for message in body.get("messages") or []:
            content = message.get("content")
            if isinstance(content, str):
                out.append(content)
            else:
                out.extend(b.get("text", "") for b in content or [] if isinstance(b, dict))
        return "".join(out)
    return json.dumps(body, ensure_ascii=False)


def _transcript_tail(text: str) -> str:
    """대화 지점의 user 글에서 '내 말'을 고르는 contains는 마지막 사용자 줄만 봄 (앞 대화의 글에 다시 걸리지 않게)"""
    marker = "### 대화"
    if marker not in text:
        return text
    lines = [line for line in text.split(marker, 1)[1].splitlines() if line.strip()]
    mine = [line for line in lines if ": " in line and not line.startswith("AI ")]
    return mine[-1] if mine else text


def pick_rule(point: str, model: str, text: str) -> dict:
    with LOCK:
        for rule in RULES:
            if rule.get("point") not in (point, None):
                continue
            if rule.get("model") and rule["model"] != model:
                continue
            if rule.get("contains") and rule["contains"] not in _transcript_tail(text):
                continue
            if "times" in rule:
                if rule["times"] <= 0:
                    continue
                rule["times"] -= 1
            return dict(rule.get("reply") or {})
    return {}


def wav_of(seed: str) -> str:
    """요청 내용(모델 · 문장 · 목소리 · 지시)에서 정해지는 작은 WAV — 다른 요청이면 다른 음성"""
    samples = hashlib.sha256(seed.encode("utf-8", "replace")).digest()
    header = b"RIFF" + struct.pack("<I", 36 + len(samples)) + b"WAVEfmt " + struct.pack(
        "<IHHIIHH", 16, 1, 1, 24000, 48000, 2, 16
    ) + b"data" + struct.pack("<I", len(samples))
    return base64.b64encode(header + samples).decode("ascii")


def gemini_answer(point: str, model: str, number: int, reply: dict) -> dict:
    text, usage = _fixture(point)
    if "json" in reply:
        text = json.dumps(reply["json"], ensure_ascii=False)
    if "text" in reply:
        text = reply["text"]
    usage = reply.get("usage") or usage
    thinking = (usage.get("output_tokens_details") or {}).get("thinking_tokens", 0)
    cached = usage.get("cache_read_input_tokens", 0)
    out: dict[str, Any] = {
        "candidates": [
            {
                "content": {"role": "model", "parts": [{"thought": True, "text": "생각"}, {"text": text}]},
                "finishReason": reply.get("finish", "STOP"),
                "index": 0,
            }
        ],
        "usageMetadata": {
            "promptTokenCount": usage.get("input_tokens", 0) + cached,
            "candidatesTokenCount": usage.get("output_tokens", 0) - thinking,
            "cachedContentTokenCount": cached,
            "thoughtsTokenCount": thinking,
        },
        "modelVersion": model,
        "responseId": f"resp_fake_{point}_{number}",
    }
    if "block" in reply:
        out = {"promptFeedback": {"blockReason": reply["block"]}, "modelVersion": model, "responseId": out["responseId"]}
    return out


def anthropic_answer(model: str, number: int, reply: dict) -> dict:
    text, usage = _fixture("TT")
    if "json" in reply:
        text = json.dumps(reply["json"], ensure_ascii=False)
    if "text" in reply:
        text = reply["text"]
    stop = reply.get("stop", "end_turn")
    return {
        "id": f"msg_fake_TT_{number}",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [{"type": "text", "text": text}],
        "stop_reason": stop,
        "stop_sequence": None,
        "stop_details": {"type": "refusal", "category": "cyber"} if stop == "refusal" else None,
        "usage": reply.get("usage") or usage,
    }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_: object) -> None:  # 접속 로그는 찍지 않음
        pass

    def _reply(self, status: int, payload: object, headers: dict[str, str] | None = None, raw: str | None = None) -> None:
        data = raw.encode("utf-8") if raw is not None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json" if raw is None else "text/plain")
            self.send_header("Content-Length", str(len(data)))
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(data)
        except OSError:  # 부른 쪽이 시간 초과로 먼저 끊음
            pass

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/__log":
            with LOCK:  # 짝 없는 서러게이트(이모지 가운데를 자른 글)도 그대로 돌려주게 ASCII 이스케이프로
                return self._reply(200, None, raw=json.dumps(list(LOG), ensure_ascii=True))
        self._reply(404, {})

    def _kept_headers(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for name, value in self.headers.items():
            low = name.lower()
            if low in KEY_HEADERS:
                out[low] = "<가짜 키>" if value == KEY_HEADERS[low] else "<다른 값>"
            elif low == "authorization":
                out[low] = "<있음>"
            elif low in KEPT_HEADERS or low.startswith("x-goog-"):
                out[low] = value
        return out

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = {"<JSON 아님>": raw[:200].decode("utf-8", "replace")}
        if self.path == "/__reset":
            with LOCK:
                LOG.clear()
                RULES.clear()
                COUNTS.clear()
            return self._reply(200, {"ok": True})
        if self.path == "/__script":
            with LOCK:
                LOG.clear()
                RULES.clear()
                COUNTS.clear()
                RULES.extend((body or {}).get("rules") or [])
            return self._reply(200, {"ok": True})
        path = self.path
        model = ""
        if path.startswith("/gemini/v1beta/models/") and ":generateContent" in path:
            api = "generate"
            model = path.split("/gemini/v1beta/models/", 1)[1].split(":", 1)[0]
        elif path.split("?")[0] == "/gemini/v1beta/interactions":
            api, model = "tts", str((body or {}).get("model", ""))
        elif path.split("?")[0] == "/gemini/v1beta/auth_tokens":
            api = "token"
            model = str(((body or {}).get("bidiGenerateContentSetup") or {}).get("model", ""))
        elif path.split("?")[0] == "/anthropic/v1/messages":
            api, model = "anthropic", str((body or {}).get("model", ""))
        else:
            with LOCK:
                LOG.append({"seq": len(LOG) + 1, "api": "unknown", "point": "?", "path": path, "headers": {}, "body": body})
            return self._reply(404, {"error": {"message": "모르는 주소"}})
        point = point_of(api, body)
        reply = pick_rule(point, model, user_text(api, body))
        with LOCK:
            COUNTS[point] = number = COUNTS.get(point, 0) + 1
            answered = "ok"
            if reply.get("drop"):
                answered = "drop"
            elif "status" in reply:
                answered = f"status {reply['status']}"
            elif reply:
                answered = ",".join(sorted(reply))
            LOG.append(
                {
                    "seq": len(LOG) + 1,
                    "api": api,
                    "point": point,
                    "path": path,
                    "headers": self._kept_headers(),
                    "body": body,
                    "answered": answered,
                }
            )
        if reply.get("delay"):
            time.sleep(float(reply["delay"]))
        if reply.get("drop"):
            self.close_connection = True
            with contextlib.suppress(OSError):
                self.connection.shutdown(2)
            return None
        if "status" in reply:
            error = reply.get("error") or (
                {"type": "error", "error": {"type": "api_error", "message": "fake error"}}
                if api == "anthropic"
                else {"error": {"code": reply["status"], "message": "fake error", "status": "FAKE"}}
            )
            headers = dict(reply.get("headers") or {})
            if api == "anthropic":
                headers.setdefault("request-id", f"req_fake_TT_{number}")
            return self._reply(reply["status"], error, headers, reply.get("raw"))
        if "body" in reply:
            return self._reply(200, reply["body"])
        if "raw" in reply:
            return self._reply(200, None, raw=reply["raw"])
        if api == "generate":
            return self._reply(200, gemini_answer(point, model, number, reply))
        if api == "anthropic":
            return self._reply(200, anthropic_answer(model, number, reply), {"request-id": f"req_fake_TT_{number}"})
        if api == "tts":
            if reply.get("no_audio"):
                return self._reply(200, {"steps": [{"type": "model_output", "content": [{"type": "text", "text": "음성 없음"}]}]})
            seed = json.dumps(body, ensure_ascii=False, sort_keys=True)
            return self._reply(
                200,
                {"steps": [{"type": "model_output", "content": [{"type": "audio", "mime_type": "audio/wav", "data": wav_of(seed)}]}]},
            )
        setup = (body or {}).get("bidiGenerateContentSetup") or {}
        seed = json.dumps([setup.get("model"), setup.get("tools")], ensure_ascii=False, sort_keys=True)
        name = reply["name"] if "name" in reply else "auth_tokens/fake-" + hashlib.sha256(seed.encode()).hexdigest()[:16]
        return self._reply(200, {} if name is None else {"name": name})


if __name__ == "__main__":
    if not (FIXTURES / "ai" / "fixtures").is_dir():
        sys.exit(f"녹화 자료가 없음: {FIXTURES} — local_stack.py prepare 먼저")
    for name in FIXTURE_POINTS:
        _fixture(name)
    print(f"가짜 모델 서버 http://{HOST}:{PORT}", flush=True)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
