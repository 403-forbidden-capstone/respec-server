"""본 레포 `llm.ts` fixStray의 서버판 — 한국어 답 · 이름에 섞인 외국 글자 ("캡스톤" → "캡ス톤", Gemini Flash-Lite)

원문(source = 사용자 말 + 컨텍스트의 DB 이름)으로 고치고, 못 고친 글자(left)가 있으면 부르는 쪽이 다시 만들거나 실패로 봄.
허용: 원문에 있는 외국 글자(사용자가 쓴 이름 · DB의 외국어 이름), 단 한글 사이에 끼인 것은 늘 섞임으로 봄.
고치기: 끼인 덩어리 앞뒤 한글 줄기로 만든 틀이 원문에서 한 가지 글자로만 맞으면 그 덩어리만 바꿈.
라틴(영어)은 약어 · 사용자가 쓴 이름에 흔해서 안 봄. 가타카나 가운뎃점(U+30FB)은 나열 기호로도 써서 뺌.
"""

import re
from typing import Any

# 키릴 · 아랍 · 데바나가리 · 태국 · 히라가나/가타카나(U+30FB 제외) · 가타카나 확장 · 한자(확장 A · 기본 · 호환) · 반각 가타카나
_RANGES = (
    "\u0400-\u04ff\u0600-\u06ff\u0900-\u097f\u0e00-\u0e7f"
    "\u3040-\u30fa\u30fc-\u30ff\u31f0-\u31ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff66-\uff9f"
)
FOREIGN = re.compile(f"[{_RANGES}]")
FOREIGN_RUN = re.compile(f"[{_RANGES}]+")
_WORD = re.compile(r"\S+")
_HANGUL_BEFORE = re.compile(r"[가-힣]+$")
_HANGUL_AFTER = re.compile(r"^[가-힣]+")


def _is_hangul(text: str, at: int) -> bool:
    return 0 <= at < len(text) and "가" <= text[at] <= "힣"


def _sandwiched(text: str, at: int, length: int) -> bool:
    return _is_hangul(text, at - 1) and _is_hangul(text, at + length)


def fix_stray(data: Any, source: str) -> tuple[Any, list[str], int]:
    """(고친 답, 못 고친 글자 목록, 고친 덩어리 수)"""
    allowed: set[str] = set()
    for match in FOREIGN_RUN.finditer(source):
        if not _sandwiched(source, match.start(), len(match.group())):
            allowed.update(match.group())
    left: dict[str, None] = {}  # 순서가 있는 집합
    fixed = 0

    def fix_run(run: str, before: str, after: str) -> str | None:
        for n in range(len(after), 0, -1):
            pattern = f"{before}([가-힣]{{{len(run)}}}){after[:n]}"
            hits = {m.group(1) for m in re.finditer(pattern, source)}
            if len(hits) == 1:
                return hits.pop()
            if len(hits) > 1:
                return None  # 줄기를 더 줄이면 더 여럿이 맞음
        return None

    def fix_word(match: re.Match[str]) -> str:
        nonlocal fixed
        word = match.group()
        failed = False
        runs = 0

        def fix_one(found: re.Match[str]) -> str:
            nonlocal failed, runs
            run, at = found.group(), found.start()
            inside = _sandwiched(word, at, len(run))
            if not inside and all(c in allowed for c in run):
                return run
            if not inside:
                failed = True
                return run
            before = _HANGUL_BEFORE.search(word[:at]).group()
            after = _HANGUL_AFTER.search(word[at + len(run) :]).group()
            to = fix_run(run, before, after)
            if to is not None:
                runs += 1
                return to
            # 못 고쳐도 원문에 글자 그대로 있는 덩어리(이미 저장된 깨진 이름 · 받아쓰기 그대로)는 둠
            if before + run + after[0] not in source:
                failed = True
            return run

        out = FOREIGN_RUN.sub(fix_one, word)
        if not failed:
            fixed += runs
            return out
        for c in FOREIGN.findall(word):
            left[c] = None
        return word

    def walk(value: Any) -> Any:
        if isinstance(value, str):
            return _WORD.sub(fix_word, value)
        if isinstance(value, list):
            return [walk(v) for v in value]
        if isinstance(value, dict):
            return {k: walk(v) for k, v in value.items()}
        return value

    out = walk(data)
    return out, list(left), fixed
