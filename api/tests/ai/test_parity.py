"""본 레포 TS와 대조 — 정답은 `dev/gen_ai_assets.mjs`가 본 레포 커밋의 TS를 돌려 만든 것 (fixtures/parity.json)

지점 설정 · 이미지에 든 프롬프트(바이트 지문까지) · 템플릿 채우기(오류 문구까지) · 구조화 출력 스키마 변형 · 검증 오류 ·
외국 글자 고치기 · Gemini 요청 본문 · 응답 읽기. 본 레포가 바뀌면 생성 스크립트를 다시 돌리고 이 시험이 맞는지 봄.
"""

import hashlib
import json
from pathlib import Path

import pytest

from app.ai import gemini, schema
from app.ai.points import POINT_IDS, POINTS
from app.ai.prompts import BUNDLE_DIR, bundle_info, bundled_prompt, parse_prompt_md
from app.ai.render import RenderError, render, template_vars
from app.ai.stray import fix_stray
from app.core.safety import config

from .recorded import recorded_answer

FIXTURES = Path(__file__).parent / "fixtures"
PARITY = json.loads((FIXTURES / "parity.json").read_text(encoding="utf-8"))


def test_생성_자료가_같은_커밋():
    assert bundle_info()["commit"] == PARITY["commit"]


def test_지점_설정이_TS와_같음():
    assert tuple(PARITY["points"]) == POINT_IDS == tuple(POINTS)
    for point, ts in PARITY["points"].items():
        mine = POINTS[point]
        assert (ts["schema"], ts["effort"], ts["maxTokens"], ts["cacheSystem"]) == (
            mine.schema,
            mine.effort,
            mine.max_tokens,
            mine.cache_system,
        ), point
        assert (ts["thinking"] is not None) == mine.adaptive_thinking, point
        assert ts["prompt"].startswith(mine.prompt_id + "."), point
        assert bundle_info()["points"][point]["name"] == ts["prompt"], point
        # 대화 지점(T1 · T2F)은 설계 값 8초, 나머지는 Edge 값 그대로
        expected = config.LLM.timeout if point in config.LLM_TURN_POINTS else ts["timeoutMs"] / 1000
        assert config.LLM_POINT_TIMEOUTS[point] == expected, point


@pytest.mark.parametrize("point", POINT_IDS)
def test_이미지에_든_프롬프트가_TS_모듈과_같고_지문이_맞음(point):
    entry = bundle_info()["points"][point]
    raw = (BUNDLE_DIR / f"{entry['name']}.md").read_bytes()
    assert hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest() == entry["sha256"]
    prompt = bundled_prompt(point)
    ts = PARITY["prompts"][point]
    assert (prompt.id, prompt.version, dict(prompt.meta), prompt.system, prompt.user) == (
        ts["id"],
        ts["version"],
        ts["meta"],
        ts["system"],
        ts["user"],
    )
    assert prompt.meta["schema"] == POINTS[point].schema


@pytest.mark.parametrize("case", PARITY["markdown"], ids=lambda c: repr(c["text"][:30]))
def test_프롬프트_md_읽기와_오류_문구(case):
    expected = case["expected"]
    if "error" in expected:
        with pytest.raises(ValueError) as caught:
            parse_prompt_md(case["text"])
        assert str(caught.value) == expected["error"]
        return
    p = parse_prompt_md(case["text"])
    ok = expected["ok"]
    assert (p.id, p.version, dict(p.meta), p.system, p.user) == (
        ok["id"],
        ok["version"],
        ok["meta"],
        ok["system"],
        ok["user"],
    )


@pytest.mark.parametrize("case", PARITY["render"], ids=lambda c: c["name"])
def test_템플릿_채우기(case):
    expected = case["expected"]
    if "error" in expected:
        with pytest.raises(RenderError) as caught:
            render(case["template"], case["vars"])
        assert str(caught.value) == expected["error"]
    else:
        assert render(case["template"], case["vars"]) == expected["ok"]
        if "names" in case:
            assert template_vars(case["template"]) == case["names"]


@pytest.mark.parametrize("schema_id", sorted(PARITY["schemas"]))
def test_스키마_API_변형(schema_id):
    ts = PARITY["schemas"][schema_id]
    mine = schema.api_schema_of(schema_id)
    assert mine.mode == ts["mode"]
    assert mine.stats == ts["stats"]
    # 키 순서까지 같아야 함 (구조화 출력은 속성 순서대로 생성)
    assert json.dumps(mine.schema, ensure_ascii=False) == json.dumps(ts["api"], ensure_ascii=False)
    assert schema.api_limit_problems(mine.schema) == ts["limits"] == []


@pytest.mark.parametrize("schema_id", sorted(PARITY["schemas"]))
def test_응답_되돌리기와_검증_오류(schema_id):
    base = schema.load_schema(schema_id)
    for case in PARITY["schemas"][schema_id]["cases"]:
        decoded = schema.from_api_output(schema_id, case["data"])
        assert decoded == case["decoded"], case["data"]
        assert schema.validate(base, decoded) == case["errors"], case["data"]


@pytest.mark.parametrize("point", POINT_IDS)
def test_본_레포_녹화_응답이_같은_답으로(point):
    raw, expect = recorded_answer(point)
    schema_id = POINTS[point].schema
    data = schema.from_api_output(schema_id, raw)
    assert schema.validate(schema.load_schema(schema_id), data) == []
    assert data == expect


@pytest.mark.parametrize("case", PARITY["stray"], ids=lambda c: c["data"].get("title", ""))
def test_외국_글자_고치기(case):
    data, left, fixed = fix_stray(case["data"], case["source"])
    assert {"data": data, "left": left, "fixed": fixed} == case["expected"]


@pytest.mark.parametrize("point", POINT_IDS)
def test_gemini_요청_본문(point):
    from app.ai.llm_types import LlmRequest

    prompt = bundled_prompt(point)
    spec = POINTS[point]
    request = LlmRequest(
        "gemini-3.5-flash-lite",
        spec.max_tokens,
        prompt.system,
        "안녕 {{x}}",
        schema.api_schema_of(spec.schema).schema,
        spec.effort,
    )
    assert gemini.to_body(request) == PARITY["gemini"]["requests"][point]


def test_gemini_응답_읽기():
    for case in PARITY["gemini"]["responses"]:
        got = gemini.from_body(case["body"], "m")
        ts = case["expected"]
        assert got.text == "".join(b["text"] for b in ts["content"])
        assert got.stop_reason == ts["stop_reason"]
        assert got.refusal_category == (ts["stop_details"] or {}).get("category")
        assert got.model == ts["model"] and got.request_id == ts["request_id"]
        if ts["usage"] is None:
            assert got.usage is None
        else:
            u = ts["usage"]
            assert (
                got.usage.input_tokens,
                got.usage.output_tokens,
                got.usage.cache_read_tokens,
                got.usage.thinking_tokens,
            ) == (
                u["input_tokens"],
                u["output_tokens"],
                u["cache_read_input_tokens"],
                u["output_tokens_details"]["thinking_tokens"],
            )


def test_gemini_상태_종류와_기다릴_시간():
    for case in PARITY["gemini"]["statusKinds"]:
        assert gemini.kind_of_status(case["status"], case["message"]) == case["kind"], case
    for case in PARITY["gemini"]["retryDelays"]:
        delay = gemini.retry_delay_seconds(case["err"])
        assert delay == (None if case["ms"] is None else pytest.approx(case["ms"] / 1000))
