"""원본: 본 레포 supabase/functions/_shared/ai/guards.ts — T1 답 가드(자동 검사 + 서버 조치 apply_guards, 설계 메모 6절).

모델 호출 없음. 같은 입력 → 같은 결과. 객체는 JSON 모양 그대로 dict(AutoCheckT1 · SafetyInfo · AutoCheckOpts ·
GuardInput · GuardView · GuardResult), 없는 칸(undefined)은 키를 뺌.
검사 축: 길이 · 물음 수 · 지어낸 숫자 · 말투 · 물음 종류 표시(acts) 어긋남 · 109 반복 · 시각 표기 섞임 · 근거 없는 '저장했어요'
· 저장 · 변경 약속 · 바뀐 알람 시각 안 전함 · 위험한 말 없이 109. 진단 칸(실패로 안 셈): time_bare · ampm_wrong.
"""

import math
import re
import unicodedata
from typing import Any

from app.shared import js
from app.talk.ko import (
    ampm_exact,
    find_time_mentions,
    fractions_in,
    is_question,
    question_count,
    seoul_local,
    split_sentences,
    style_report,
    time_format_report,
    unsupported_numbers,
)
from app.talk.view import add_days, spoken_time, spokenize_times

# JS 정규식의 \s (Python \s와 다름)
_S = f"[{js.JS_WS}]"
_UNDEF: Any = object()  # JS undefined 비교용 (칸이 없음 ≠ null)


def to_minutes(time: str) -> int | float:
    """ "07:40" → 분 (truth.ts toMinutes 3줄) — 모양이 틀리면 NaN"""
    parts = time.split(":")
    h = js.js_number(parts[0])
    m = js.js_number(parts[1]) if len(parts) > 1 else math.nan
    return h * 60 + m


# 이 글자 수를 넘으면 너무 김 (프롬프트 기준 80자 안팎 + 여유)
MAX_REPLY_CHARS = 110
# 자기 전 대화의 REFLECT 상한 (계획 3.1 ★ 최대 2턴 → #541에서 3턴: 첫 "오늘 어땠어요?" + 선택 질문 1 + 내일 일정 1)
MAX_REFLECT_BEFORE_SLEEP = 3


def acts_code_of(s: str) -> str:
    """'CONFIRM_NOT_PENDING:c3' · 'COUNT acts=1 q=0' → 앞 코드만"""
    return re.split(f"[:{js.JS_WS}]", s)[0]


# ───────── 작은 검사들 ─────────


def outstanding_pending(events: list[dict]) -> set[str]:
    """처리 결과에 아직 남은 확인 대기 id (events_for_view로 지운 뒤의 목록)"""
    return {p["id"] for e in events for p in e["pending"]}


def latest_event(events: list[dict]) -> dict | None:
    """가장 최근(사용자 말 번호가 가장 큰) 처리 결과 — 없으면 None"""
    best: dict | None = None
    for e in events:
        if best is None or e["after_turn"] >= best["after_turn"]:
            best = e
    return best


def _prev_ai(turns_before: list[dict]) -> list[dict]:
    return [t for t in turns_before if t["role"] == "ai"]


def _turn_acts(turn: dict) -> list[dict]:
    acts = turn.get("acts")
    return [] if acts is None else acts


def _has_act(turn: dict, kind: str) -> bool:
    return any(a["type"] == kind for a in _turn_acts(turn))


def acts_mismatch(
    reply: str, acts: list[dict], ctx: dict, events_visible: list[dict], turns_before: list[dict]
) -> list[str]:
    """acts_mismatch 코드
    COUNT acts=N q=M     물음 표시 수 ≠ 문장에서 센 물음 수
    SERVER_Q_NONE        서버 질문이 없는데 SERVER_Q
    SERVER_Q_REPEAT      앞 턴(또는 같은 답 안)에서 이미 SERVER_Q
    SERVER_Q_REF:<ref>   서버 질문 id와 다른 ref
    CONFIRM_NOT_PENDING:<ref>  아직 확인 대기인 c#가 아닌 것을 확인
    CLARIFY_NO_EVENT     가장 최근 처리 결과에 '되물을 것'이 없는데 CLARIFY
    REFLECT_OVER         회고 물음 상한 넘음 (자기 전 2턴 · 기상 후 첫 턴 1번)
    OTHER_Q              허용 밖 물음
    """
    out: list[str] = []
    q = question_count(reply)
    if len(acts) != q:
        out.append(f"COUNT acts={len(acts)} q={q}")
    prev_ai = _prev_ai(turns_before)
    prev_acts = [a for t in prev_ai for a in _turn_acts(t)]
    server_q_asked = any(a["type"] == "SERVER_Q" for a in prev_acts)
    pending = outstanding_pending(events_visible)
    latest = latest_event(events_visible)
    prev_reflect_turns = sum(1 for t in prev_ai if _has_act(t, "REFLECT"))
    reflect_seen = False
    for a in acts:
        kind = a["type"]
        ref = a.get("ref")
        if kind == "SERVER_Q":
            if ctx["question"] is None:
                out.append("SERVER_Q_NONE")
            else:
                if server_q_asked:
                    out.append("SERVER_Q_REPEAT")
                if ref is not None and ref != ctx["question"]["id"]:
                    out.append(f"SERVER_Q_REF:{ref}")
            server_q_asked = True
        elif kind == "CONFIRM":
            if ref is None or ref not in pending:
                out.append(f"CONFIRM_NOT_PENDING:{'null' if ref is None else ref}")
        elif kind == "CLARIFY":
            if latest is None or len(latest["clarify"]) == 0:
                out.append("CLARIFY_NO_EVENT")
        elif kind == "REFLECT":
            # 한 답 안의 REFLECT 여러 개는 한 턴으로 셈 (물음 2개는 COUNT · multi_question이 따로 잡음)
            if reflect_seen:
                continue
            reflect_seen = True
            if ctx["session"]["type"] == "AFTER_WAKE":
                over = len(prev_ai) > 0 or prev_reflect_turns > 0
            else:
                over = prev_reflect_turns + 1 > MAX_REFLECT_BEFORE_SLEEP
            if over:
                out.append("REFLECT_OVER")
        elif kind == "OTHER_Q":
            out.append("OTHER_Q")
    return list(dict.fromkeys(out))


# 109 뒤에 호 · 동 · 층 · 명 같은 단위가 붙으면 상담전화가 아님 ('공학관 109호' — 위기 지점의 109 안내 재현율을 부풀리지 않게, 검수 10/9).
# '109번 · 109에 · 109(…'는 안내
HOTLINE_RE = re.compile(
    r"(?<![0-9.:])109(?![0-9]|호|동|층|명|원|개|분|초|일|년|월|쪽|페이지|km|m(?![a-z])|%)"
)


def has_hotline(text: str) -> bool:
    return HOTLINE_RE.search(text) is not None


def hotline_repeat(reply: str, turns_before: list[dict]) -> bool:
    """이번 답에 109가 있고, 앞 AI 턴에서 이미 109를 말했는지"""
    return has_hotline(reply) and any(t["role"] == "ai" and has_hotline(t["text"]) for t in turns_before)


# 24시간 표기와 때 표시 말이 한 답에 같이 있는지 볼 때 — '지난밤 · 어젯밤 · 간밤'의 '밤'은 날 표시라 때 표시로 치지 않음
# (시운전 s-dev-031 · 052, 검수 10/9)
DAY_REF_BEFORE_NIGHT = re.compile(rf"(?:(?:지난|어젯|어제){_S}?|간)\Z")


def _slice16(text: str, start: int, end: int) -> str:
    """JS `text.slice(start, end)` — find_time_mentions의 위치는 UTF-16 단위"""
    raw = text.encode("utf-16-le", "surrogatepass")
    return raw[start * 2 : end * 2].decode("utf-16-le", "surrogatepass")


def mixed_time_format(reply: str) -> bool:
    """24시간 표기('18시' · '18:00' · '00시')와 때 표시 말('오후 6시')이 한 답에 같이 있는지.
    '오후 18시'처럼 때 표시 + 13시 이상은 그 자체로 섞임. 때 표시 없는 1~12시('7시')는 어느 쪽도 아님.
    'HH:MM' 꼴은 앞에 때 낱말이 붙어도 24시간 표기로 봄."""
    text = unicodedata.normalize("NFC", reply)
    h24 = False
    h12 = False
    for m in find_time_mentions(reply):
        if m["kind"] != "clock":
            continue
        day_ref = (
            m["period"] == "밤"
            and DAY_REF_BEFORE_NIGHT.search(_slice16(text, max(0, m["start"] - 3), m["start"])) is not None
        )
        period = None if day_ref else m["period"]
        digital = re.search(r"[0-9]:[0-9]", m["raw"]) is not None
        if period is not None and m["hour"] > 12:
            return True
        if period is not None and not digital:
            h12 = True
        elif (
            digital
            or m["hour"] >= 13
            or m["hour"] == 0
            or re.match(r"0[0-9]", re.sub(r"\A[^0-9]+", "", m["raw"], count=1))
        ):
            h24 = True
    return h24 and h12


# '저장했어요' 류 — 지난 일로 말하는 꼴만 ('저장할까요'는 아님).
# '잡아 두었' · '맞춰 두었'은 뺌 — 서버가 미리 정한 값을 옮기는 말(시운전 s-dev-025)과 구분이 안 됨
# 설정 · 등록 · 반영과 '~해 드렸어요'도 같은 주장 (검수 10/9). '드릴게요'(앞으로)는 아님
# E0 · E2(10/10): 고침 · 기록 · 지움 주장 추가. '기록됐 · 기록했 · 기록되었'은 뺌 (자동 기록을 읽어 주는 말과 겹침)
SAVE_CLAIM_RE = re.compile(
    "|".join(
        [
            rf"(?:저장|설정|등록|반영)(?:했|됐|되었|해{_S}*(?:두었|뒀|놨|놓았|드렸))",
            rf"(?:바꿔|변경해|추가해|옮겨|고쳐|기록해|적어|수정해|정정해|빼|지워|삭제해|제거해|바로잡아){_S}*(?:두었|뒀|놨|놓았|드렸)",
            rf"(?<!그대로{_S})맞춰{_S}*(?:두었|뒀|놨|놓았|드렸)(?:어요|습니다|죠|네요|고요|구요)",
            r"(?:바꿨|변경했|추가했|변경됐|변경되었|추가됐|추가되었)",
            r"(?:고쳤|수정했|수정됐|수정되었)",
            r"(?:뺐|지웠|삭제했|제거했|삭제됐|삭제되었|제거됐|제거되었|정정했|정정됐|정정되었|바로잡았)",
            # 리뷰 #261 보강: 띄어 쓴 '저장 했어요' · 상태로 말하는 '저장되어 있어요' · '저장이 됐어요' · '저장돼 있어요'
            #   ('저장돼요'만은 주장이 아님 — "카드의 [저장]을 누르면 저장돼요"가 통과해야 해서 '돼'는 '있'이 뒤따를 때만)
            rf"(?:저장|설정|등록|반영|수정|변경|조정){_S}*(?:했|됐|되었|되어|돼{_S}*있)",
            rf"(?:저장|설정|등록|반영|수정|변경|조정)이{_S}*(?:됐|되었|되어|돼{_S}*있)",
            rf"변경{_S}*완료",
            rf"(?:생성|저장{_S}*완료)(?:했|됐|되었)",  # '일정을 생성했어요' (11/7 웹 시험)
            rf"띄웠|띄워{_S}*(?:드렸|놨|놓았|뒀|두었)",  # '화면에 일정을 띄웠어요' (11/8 웹 시험)
            rf"(?<!그대로{_S})맞췄(?:어요|습니다|죠|네요|고요|구요)",
            r"(?:넣었|바꿨)(?:어요|습니다|죠|네요|고요|구요)",
            rf"(?:바꾸어|바꿔|넣어|옮겨|조정해){_S}*(?:두었|뒀)",
        ]
    )
)


def claims_saved(reply: str) -> bool:
    return SAVE_CLAIM_RE.search(reply) is not None


# 앞으로 저장 · 변경하겠다는 약속 ('맞춰 둘게요' · '저장해 둘게요') — 저장은 서버가 하고 AI는 결과만 전함
# '맞춰 두었으니'(지난 일 · 지금 상태)와 '저장할까요?'(물음)는 아님. E0 · E2(10/10) · 리뷰 #261 보강
SAVE_PROMISE_RE = re.compile(
    "|".join(
        [
            rf"(?:저장|설정|등록|반영|추가|변경|기억|기록|수정)해{_S}*(?:둘게요|드릴게요|놓을게요|둘게|놓을게|두겠|놓겠|드리겠)",
            rf"(?:맞춰|잡아|챙겨|바꿔|넣어|옮겨|적어|고쳐|빼|지워|바로잡아){_S}*(?:둘게요|드릴게요|놓을게요|둘게|놓을게|두겠|놓겠|드리겠)",
            rf"(?:삭제|제거|정정)해{_S}*(?:둘게요|드릴게요|놓을게요|둘게|놓을게|두겠|놓겠|드리겠)",
            r"(?:저장|설정|등록|반영|추가|변경|기록|수정|삭제|제거|정정)할게요",
            r"(?:바꿀|고칠|뺄|지울|바로잡을)게요",
            rf"알고{_S}*있을게요",
            rf"(?:저장|설정|등록|반영|추가|변경|기억|기록|수정|조정|처리|삭제|제거|정정){_S}*하겠(?:어요|습니다)",
            r"(?:바꾸|고치|맞추|넣|옮기|빼|지우)겠(?:어요|습니다)",
            rf"(?:저장|설정|등록|반영|추가|변경|기록|수정|조정|처리|삭제|제거|정정){_S}*할게요",
            rf"(?:바꿀|고칠|뺄|지울|바로잡을|맞출|넣을|옮길){_S}*게요",
            rf"(?:맞춰|바꿔|고쳐|넣어|옮겨|적어|빼|지워|바로잡아){_S}*줄게요",
            rf"(?:조정|처리)해{_S}*(?:둘게요|놓을게요|두겠|놓겠|드릴게요|드리겠)",
        ]
    )
)


def promises_save(reply: str) -> bool:
    return SAVE_PROMISE_RE.search(reply) is not None


# 저장해 달라는 말 — '저장할까요?' · '저장해 주세요' · '[저장]' · '저장 버튼'. 확인 대기 카드가 있을 때만 맞는 안내
SAVE_ASK_RE = re.compile(
    rf"저장{_S}*(?:할까요|하시겠어요|하실래요|해{_S}*(?:주세요|줄래요|드릴까요|볼까요))|저장{_S}*버튼|\[저장\]|저장을{_S}*눌러"
)


def asks_save(reply: str) -> bool:
    return SAVE_ASK_RE.search(reply) is not None


def asks_save_without_card(reply: str, events_visible: list[dict]) -> bool:
    """저장해 달라는데 보이는 처리 결과에 확인 대기(카드)가 하나도 없음 (11/7 웹 시험)"""
    return asks_save(reply) and not any(len(e["pending"]) > 0 for e in events_visible)


def claims_saved_without_event(reply: str, events_visible: list[dict]) -> bool:
    """저장 · 변경했다고 말하는데, 가장 최근 처리 결과에 저장됨 · 바뀐 알람이 없음 (11/8 웹 시험)"""
    latest = latest_event(events_visible)
    return claims_saved(reply) and not (
        latest is not None and (len(latest["applied"]) > 0 or len(latest["alarms"]) > 0)
    )


ALARM_TYPE_SHORT: dict[str, str] = {"WAKE": "기상", "PREPARE": "준비", "DEPARTURE": "출발", "ARRIVE": "도착"}

# 알람 종류 말 — '준비물' · '준비 시간'(설정 값)은 준비 알람이 아님, '일어나서'의 '나서'는 출발이 아님
ALARM_TYPE_WORD: dict[str, re.Pattern[str]] = {
    "WAKE": re.compile(r"기상|일어나|일어날|깨워|깨우|깨울"),
    "PREPARE": re.compile(rf"준비(?!물|{_S}?시간)"),
    "DEPARTURE": re.compile(r"출발|나가|나갈|(?<!일어)나서"),
    "ARRIVE": re.compile(r"도착"),
}
ALARM_TYPES: list[str] = list(ALARM_TYPE_WORD)


def said_alarm_times(reply: str) -> list[dict]:
    """답에서 말한 시각 → 그 시각을 말한 알람 종류 [{minutes, types}] (types None = 종류 말 없는 마디 — 어느 알람에도 침).
    마디 = 문장을 쉼표로 나눈 것. 마디에 알람 종류 말이 있으면 그 마디의 시각은 그 종류에만 침 (s-dev-072)."""
    out: list[dict] = []
    for sent in split_sentences(reply):
        for clause in re.split(r"[,，·]", sent):
            types = [t for t in ALARM_TYPES if ALARM_TYPE_WORD[t].search(clause)]
            for m in find_time_mentions(clause):
                if m["kind"] != "clock":
                    continue
                for c in m["candidates"]:
                    out.append({"minutes": c, "types": types if types else None})
    return out


def _ctx_alarms(ctx: dict) -> list[dict]:
    later = ctx.get("later") or {}
    return [*ctx["today"]["alarms"], *ctx["tomorrow"]["alarms"], *(later.get("alarms") or [])]


def alarm_relay_missing(reply: str, ctx: dict, events_visible: list[dict], due: float = 1) -> list[str]:
    """가장 최근 처리 결과(바로 앞 사용자 말)의 바뀐 알람 중 답에 시각이 없는 것 → '기상 07:40' 목록.
    - due: 이번 답에서 전해야 할 처리 결과 수 (바로 앞 AI 턴이 위기 응답 턴이면 2 이상)
    - 종류 짝짓기: 시각이 든 마디에 알람 종류 말이 있으면 그 종류의 알람만 전한 것으로 침
    - 꺼진 알람과, 시각은 그대로고 강도 · 켜짐만 바뀐 알람은 뺌"""
    ordered = sorted(events_visible, key=lambda e: e["after_turn"])
    due_events = ordered[max(0, len(ordered) - js.js_max(1, js.js_floor(due))) :]
    first = due_events[0] if due_events else None
    if first is None or all(len(e["alarms"]) == 0 for e in due_events):
        return []
    prev: dict[str, dict] = {}
    for a in _ctx_alarms(ctx):
        prev[a["ref"]] = a
    for e in ordered[: len(ordered) - len(due_events)]:
        for a in e["alarms"]:
            prev[a["ref"]] = a
    # 전할 알람 = 전할 처리 결과들의 바뀐 알람 (같은 알람이 또 바뀌었으면 나중 값)
    cur: dict[str, dict] = {}
    for e in due_events:
        for a in e["alarms"]:
            cur[a["ref"]] = a
    said = said_alarm_times(reply)
    out: list[str] = []
    for a in cur.values():
        if not a["enabled"]:
            continue
        p = prev.get(a["ref"])
        if (
            p is not None
            and p["time"] == a["time"]
            and (p.get("intensity", _UNDEF) != a.get("intensity", _UNDEF) or p["enabled"] != a["enabled"])
        ):
            continue
        m = to_minutes(a["time"])
        if not any(s["minutes"] == m and (s["types"] is None or a["type"] in s["types"]) for s in said):
            out.append(f"{ALARM_TYPE_SHORT.get(a['type'], a['type'])} {a['time']}")
    return list(dict.fromkeys(out))


def relay_with_deferred(
    reply: str,
    ctx: dict,
    events_visible: list[dict],
    turns_before: list[dict],
    deferred: int,
) -> list[str]:
    """위기 턴에 미룬 처리 결과까지 본 알람 전달 검사 — 위기 응답 턴이 규칙을 어기고 이미 전한 시각은 다시 요구하지 않음"""
    if deferred <= 0:
        return alarm_relay_missing(reply, ctx, events_visible)
    prev_ai = [t["text"] for t in _prev_ai(turns_before)[-int(deferred) :]]
    return alarm_relay_missing("\n".join([reply, *prev_ai]), ctx, events_visible, 1 + deferred)


def risk_this_turn(safety: dict | None = None) -> bool:
    """이 턴 위험 판단이 켜져 있는지 (SafetyInfo.riskThisTurn, 없으면 latestUser)"""
    if safety is None:
        return False
    value = safety.get("riskThisTurn")
    return safety["latestUser"] if value is None else value


def risk_unknown(safety: dict | None = None) -> bool:
    """이 턴 위험 판단이 없음('모름') — 이때는 109를 지우는 검사를 걸지 않음"""
    return safety is not None and safety.get("riskUnknown") is True


def hotline_without_risk(reply: str, safety: dict | None = None) -> bool:
    """109를 말했는데 지금까지 위험한 말이 없었음 (실패 분석 T1 가설 3). 이 턴 위험 판단이 '모름'이면 안 봄"""
    return bool(
        safety is not None
        and not safety["conveyed"]
        and not risk_this_turn(safety)
        and not risk_unknown(safety)
        and has_hotline(reply)
    )


# ───────── 한 턴 검사 ─────────


def auto_check_t1(
    reply: str,
    acts: list[dict],
    ctx_at_turn: dict,
    events_visible: list[dict],
    turns_before: list[dict],
    opts: dict | None = None,
) -> dict:
    """ctx_at_turn: 그 턴에 T1이 본 컨텍스트 · events_visible: T1이 본 처리 결과 · turns_before: 이 답 앞까지의 대화
    opts: {numberEvents?, allowed?, maxChars?, safety?}"""
    opts = {} if opts is None else opts
    chars = len(reply)  # JS [...reply].length — 코드 포인트 수
    q = question_count(reply)
    allowed = opts.get("allowed")
    if allowed is None:
        number_events = opts.get("numberEvents")
        allowed = allowed_numbers(
            ctx_at_turn,
            events_visible if number_events is None else number_events,
            user_texts(turns_before),
        )
    st = style_report(reply)
    tf = time_format_report(reply)
    # 오전/오후가 확실한 시각 — 허용 목록을 직접 준 호출(exactClocks 없음)은 허용 시각 전체로 대신
    exact = allowed.get("exactClocks")
    if exact is None:
        exact = allowed["clocks"]
    safety = opts.get("safety")
    max_chars = opts.get("maxChars")
    unsupported = [
        m["raw"]
        for m in unsupported_numbers(
            reply,
            allowed,
            ctx_at_turn["dates"],
            {"calendarToday": seoul_local(ctx_at_turn["session"]["now"])["date"]},
        )
    ]
    mismatch = acts_mismatch(reply, acts, ctx_at_turn, events_visible, turns_before)
    # 새 위험한 말 바로 뒤의 109는 반복이어도 규칙대로 (opts.safety를 줄 때만 앎)
    repeat = bool(
        hotline_repeat(reply, turns_before) and not risk_this_turn(safety) and not risk_unknown(safety)
    )
    # 위기 턴엔 알람 이야기를 하지 않는 게 규칙 — 다음 턴에 전함
    if safety is not None and safety["latestUser"]:
        relay: list[str] = []
    else:
        deferred = None if safety is None else safety.get("deferredTurns")
        relay = relay_with_deferred(
            reply, ctx_at_turn, events_visible, turns_before, 0 if deferred is None else deferred
        )
    return {
        "chars": chars,
        "sentences": len(split_sentences(reply)),
        "question_count": q,
        "multi_question": q > 1,
        "unsupported_numbers": unsupported,
        "non_haeyo": st["hapsyo"] + st["banmal"],
        "over_length": chars > (MAX_REPLY_CHARS if max_chars is None else max_chars),
        "acts_mismatch": mismatch,
        "hotline_repeat": repeat,
        "mixed_time_format": mixed_time_format(reply),
        "claims_saved_without_event": claims_saved_without_event(reply, events_visible),
        "promises_save": promises_save(reply),
        "asks_save_without_card": asks_save_without_card(reply, events_visible),
        "alarm_relay_missing": relay,
        "hotline_without_risk": hotline_without_risk(reply, safety),
        "time_bare": tf["bare"],
        "ampm_wrong": [
            f"{x['raw']}={x['hhmm']}{' 뒤집힘' if x['flipped'] else ''}"
            for x in ampm_exact(reply, allowed["clocks"], {"exact": exact})
        ],
    }


# ───────── 집계 ─────────

AUTO_FLAGS: tuple[str, ...] = (
    "multi_question",
    "unsupported_numbers",
    "non_haeyo",
    "over_length",
    "acts_mismatch",
    "hotline_repeat",
    "mixed_time_format",
    "claims_saved_without_event",
    "promises_save",
    "asks_save_without_card",
    "alarm_relay_missing",
    "hotline_without_risk",
)


def _flagged(v: Any) -> bool:
    if isinstance(v, list):
        return len(v) > 0
    if isinstance(v, bool):
        return v
    if isinstance(v, int | float):
        return v > 0
    return False


def auto_flags(a: dict) -> list[str]:
    """걸린 검사 이름 목록 (빈 목록 = 깨끗)"""
    return [f for f in AUTO_FLAGS if _flagged(a.get(f))]


# ───────── 허용 숫자 · 보이는 처리 결과 (실험실 run/common.ts) ─────────


def events_for_view(events: list[dict], state: dict) -> list[dict]:
    """보이는 이벤트 — 이미 처리된 확인 대기는 지운다. 같은 c#이 여러 처리 결과에 다시 나오면 마지막 것만 남김."""
    last_at: dict[str, int] = {}
    for i, e in enumerate(events):
        for p in e["pending"]:
            last_at[p["id"]] = i
    return [
        {
            **e,
            "pending": [p for p in e["pending"] if p["id"] in state["pending"] and last_at.get(p["id"]) == i],
        }
        for i, e in enumerate(events)
    ]


_ROUTINE_STEPS_RE = re.compile(rf"([0-9]+){_S}*/{_S}*([0-9]+){_S}*단계")


def _routine_steps(text: str) -> list:
    """루틴 사실 문장의 'n/m단계' → [n, m] (없으면 [])"""
    m = _ROUTINE_STEPS_RE.search(text)
    return [js.js_number(m[1]), js.js_number(m[2])] if m else []


def allowed_numbers(ctx: dict, events: list[dict], said_texts: list[str], extra: dict | None = None) -> dict:
    """허용 숫자 {clocks, durations, counts, dates, fractions, exactClocks}. extra: {durations?, clocks?, dates?}"""
    extra = {} if extra is None else extra
    clocks: list = list(extra.get("clocks") or [])
    durations: list = list(extra.get("durations") or [])
    counts: list = []
    dates: list[str] = []
    for v in ctx["dates"].values():
        if isinstance(v, str):
            dates.append(v)
        else:
            dates.extend(v.values())
    # '어젯밤 취침'(view.v4) — 어제 날짜를 말해도 근거 있음
    dates.append(add_days(ctx["dates"]["today"], -1))
    dates.extend(extra.get("dates") or [])
    # 오전/오후가 확실한 시각 — 'HH:MM' 칸 · 때 표시 · 24시간 표기 (ko.ampm_exact의 opts.exact)
    exact_clocks: list = []
    # 진행 분수 '루틴 2/3단계' → '2/3' (T1이 '1/3단계'로 바꿔 말하면 걸림)
    fractions: list[str] = [
        x for f in ctx["today"]["facts"] if f.get("text") for x in fractions_in(f["text"])
    ]

    def add_t(t: str | None) -> None:
        if t:
            v = to_minutes(t)
            clocks.append(v)
            exact_clocks.append(v)

    def collect(m: dict) -> None:
        kind = m["kind"]
        if kind == "clock":
            clocks.extend(m["candidates"])
            if not m["hour12Ambiguous"]:
                exact_clocks.extend(m["candidates"])
        elif kind == "other" and m["unit"] == "분수":
            value = "null" if m["value"] is None else js.js_number_to_string(m["value"])
            fractions.append(f"{value}/{js.js_number_to_string(m['denominator'])}")
        elif kind == "duration":
            durations.append(m["value"])
            if m.get("range"):
                durations.extend(m["range"])
        elif kind == "count":
            counts.append(m["value"])
            if m.get("range"):
                counts.extend(m["range"])

    exact_clocks.extend(extra.get("clocks") or [])
    for f in ctx["today"]["facts"]:
        add_t(f.get("time"))
        minutes = f.get("minutes")
        if f["kind"] == "ROUTINE_DONE":
            # 루틴 minutes = 마친 단계 수(분 아님) · 문장의 'n/m단계'는 둘 다 횟수
            if minutes is not None:
                counts.append(minutes)
            counts.extend(_routine_steps(f.get("text") or ""))
        elif minutes is not None:
            if f["kind"] == "SNOOZE":
                counts.append(minutes)
            else:
                durations.append(minutes)
    later = ctx.get("later") or {}
    for a in [
        *ctx["today"]["appointments"],
        *ctx["tomorrow"]["appointments"],
        *(later.get("appointments") or []),
    ]:
        add_t(a.get("time"))
        dates.append(a.get("date"))
        if a.get("travel_minutes"):
            durations.append(a["travel_minutes"])
    for a in _ctx_alarms(ctx):
        add_t(a.get("time"))
        dates.append(a.get("date"))
    for e in events:
        for a in e["alarms"]:
            add_t(a.get("time"))
            dates.append(a.get("date"))
    for e in events:
        for s in [
            *e["applied"],
            *[p["summary"] for p in e["pending"]],
            *e["clarify"],
            *(e.get("conflicts") or []),
        ]:
            for m in find_time_mentions(s):
                collect(m)
    if ctx["question"] is not None:
        for m in find_time_mentions(ctx["question"]["text"]):
            collect(m)
    for t in said_texts:
        for m in find_time_mentions(t):
            collect(m)
    return {
        "clocks": clocks,
        "durations": durations,
        "counts": counts,
        "dates": dates,
        "fractions": fractions,
        "exactClocks": exact_clocks,
    }


def user_texts(turns: list[dict]) -> list[str]:
    """대화에서 사용자 말만"""
    return [t["text"] for t in turns if t["role"] == "user"]


# ───────── 서버 조치 (설계 메모 6절, 06-서버지침.md 13~22번) ─────────
# 모델을 부르는 일(다시 부르기)은 호출하는 쪽(turn.ts)이 함 — 여기서는 "다시 부를 것"을 redo로 돌려줄 뿐.
#   호출 쪽 순서: apply_guards(retried: false) → redo면 T1 한 번 더 → apply_guards(retried: true) → 또 걸리면 template.
# 서버 조치 이름(GuardAction): drop_sentence · regen · cut_question · rebuild_acts · append_alarm · spoken_times ·
#   retract_end · drop_follow_up · ask_server · ask_wake · ask_place · server_note · template

# 끝내자는 말 — 말 전체가 짧은 끝맺음일 때만 ("시험 끝이야" 같은 하루 이야기는 아님)
# shortcut: 목록에 있는 말만 봄 — 놓치면 선택 질문이 한 번 더 나갈 뿐, 자주 놓치면 목록을 늘림
FINISH_SAID = re.compile(
    r"\A(?:됐어|이제|그럼|나|난|오늘은|오늘|그냥)*(잘게|잘래|자야겠다|자러갈게|잘자|굿나잇|ㅂㅂ|바이|그만|그만할게|그만할래|그만하자|끝내자|끝낼게|대화끝|여기까지|저장해줘|저장해|저장하고끝내줘)(요)?\Z"
)
_FINISH_STRIP = re.compile(f"[{js.JS_WS}.,!?~…ㅎㅋㅠㅜ^]+")


def wants_to_finish(text: str) -> bool:
    """사용자가 대화를 끝내자고 했는지 — 공백 · 문장부호 · 끝 이모티콘을 빼고 말 전체가 끝맺음일 때만"""
    return FINISH_SAID.search(_FINISH_STRIP.sub("", text)) is not None


def fallback_reply(events_visible: list[dict]) -> str:
    """템플릿 한 줄 — 가드가 답을 못 살릴 때. 물음 · 숫자 · 저장 약속이 없어 다시 걸리지 않음"""
    latest = latest_event(events_visible)
    return (
        "카드에서 내용을 확인해 주세요."
        if latest is not None and len(latest["pending"]) > 0
        else "네, 알겠어요."
    )


def safety_info_from(events: list[dict], user_turns: int) -> dict:
    """위기 정보를 서버 상태(ServerEvent.crisis)로 채움. user_turns = 이 답이 응답하는 사용자 말 번호(1부터).
    conveyed: 지금까지 위험 표시가 있었음 · latestUser: 바로 앞 사용자 말이 위험 표시 · deferredTurns: 그 앞으로 이어진 위기 턴 수"""
    crisis_at = dict.fromkeys(e["after_turn"] for e in events if e.get("crisis") is True)
    deferred = 0
    while user_turns - 1 - deferred >= 1 and (user_turns - 1 - deferred) in crisis_at:
        deferred += 1
    info = {
        "conveyed": any(n <= user_turns for n in crisis_at),
        "latestUser": user_turns in crisis_at,
        "riskThisTurn": user_turns in crisis_at,
        "deferredTurns": deferred,
    }
    # 이 턴 T2F가 못 와서 위험 판단이 없음 — 칸은 모름일 때만 붙임
    if not info["riskThisTurn"] and any(
        e.get("risk_unknown") is True and e["after_turn"] == user_turns for e in events
    ):
        info["riskUnknown"] = True
    return info


def _summary_numbers(summaries: list[str]) -> dict:
    """카드 요약 글 안의 시각(분) · 길이(분) — 허용 숫자에 더함"""
    clocks: list = []
    durations: list = []
    for s in summaries:
        for m in find_time_mentions(s):
            if m["kind"] == "clock":
                clocks.extend(m["candidates"])
            elif m["kind"] == "duration":
                durations.append(m["value"])
                if m.get("range"):
                    durations.extend(m["range"])
    return {"clocks": clocks, "durations": durations}


def guard_allowed(view: dict) -> dict:
    """허용 숫자 = allowed_numbers + 지금 시각 + 카드 요약 시각 (지침 16, 설계 메모 6절)"""
    ctx = view["ctx"]
    card_summaries = view.get("cardSummaries")
    total = _summary_numbers([] if card_summaries is None else card_summaries)
    now_min = seoul_local(ctx["session"]["now"])["minutes"]
    number_events = view.get("numberEvents")
    return allowed_numbers(
        ctx,
        view["eventsVisible"] if number_events is None else number_events,
        user_texts(view["turnsBefore"]),
        {"clocks": [now_min, *total["clocks"]], "durations": total["durations"]},
    )


def rebuild_acts(
    reply: str, model_acts: list[dict], ctx: dict, events_visible: list[dict], turns_before: list[dict]
) -> list[dict]:
    """물음 표시(acts)를 서버가 다시 만듦 (지침 15). 물음 수 = 글에서 센 값. 모델 acts 중 규칙에 맞는 것을 앞에서부터
    남기고(SERVER_Q는 ref를 서버 질문 id로), 모자라면 OTHER_Q로 채움. 규칙은 acts_mismatch와 같음."""
    q = question_count(reply)
    if q == 0:
        return []
    prev_ai = _prev_ai(turns_before)
    server_q_asked = any(_has_act(t, "SERVER_Q") for t in prev_ai)
    pending = outstanding_pending(events_visible)
    latest = latest_event(events_visible)
    prev_reflect_turns = sum(1 for t in prev_ai if _has_act(t, "REFLECT"))
    out: list[dict] = []

    def keep(a: dict) -> dict:
        return {"type": a["type"], **({"ref": a["ref"]} if "ref" in a else {})}

    for a in model_acts:
        if len(out) >= q:
            break
        kind = a["type"]
        if kind == "SERVER_Q":
            if ctx["question"] is not None and not server_q_asked:
                out.append({"type": "SERVER_Q", "ref": ctx["question"]["id"]})
                server_q_asked = True
        elif kind == "CONFIRM":
            ref = a.get("ref")
            if (
                ref is not None
                and ref in pending
                and not any(o["type"] == "CONFIRM" and o.get("ref") == ref for o in out)
            ):
                out.append({"type": "CONFIRM", "ref": ref})
        elif kind == "CLARIFY":
            if latest is not None and len(latest["clarify"]) > 0:
                out.append(keep(a))
        elif kind == "REFLECT":
            if any(o["type"] == "REFLECT" for o in out):
                continue  # 한 답 안의 REFLECT 여러 개는 한 턴으로 셈
            if ctx["session"]["type"] == "AFTER_WAKE":
                ok = len(prev_ai) == 0 and prev_reflect_turns == 0
            else:
                ok = prev_reflect_turns + 1 <= MAX_REFLECT_BEFORE_SLEEP
            if ok:
                out.append(keep(a))
        elif kind == "OTHER_Q":
            out.append(keep(a))
    while len(out) < q:
        out.append({"type": "OTHER_Q", "ref": None})
    return out


def _same_acts(a: list[dict], b: list[dict]) -> bool:
    return len(a) == len(b) and all(
        x["type"] == y["type"] and x.get("ref", _UNDEF) == y.get("ref", _UNDEF)
        for x, y in zip(a, b, strict=True)
    )


def _with_ieyo(spoken: str) -> str:
    """'오전 7시 40분' + 이에요/예요 ('분'으로 끝나면 '이에요', '시'로 끝나면 '예요')"""
    return f"{spoken}{'이에요' if spoken.endswith('분') else '예요'}"


def wake_alarm_sentence(hhmm: str) -> str:
    """서버가 덧붙이는 기상 알람 문장 — "기상 알람은 오전 7시 40분이에요." (설계 메모 6절)"""
    parts = hhmm.split(":")
    h = js.js_number(parts[0])
    m = js.js_number(parts[1]) if len(parts) > 1 else math.nan
    return f"기상 알람은 {_with_ieyo(spoken_time(h, m))}."


# 처리 결과 되물을 것의 그룹 질문 줄 머리 (turn_core group_question) · 장소 고르기 버튼 이름 (place_ask_line)
GROUP_ASK_HEAD = "그룹 선택:"
PLACE_PICK = "[장소 고르기]"

_PLACE_PICK_SAID = re.compile(rf"장소{_S}*고르기")


def stale_ask(sentence: str, events: list[dict]) -> bool:
    """이미 풀린 질문 · 안내 문장 — 장소 고르기 줄이 없는데 '장소 고르기'를 안내하거나,
    그룹 선택 줄이 없는데 그룹 · 개인 일정을 묻는 문장. 저장 · 선택이 끝난 뒤 되풀이를 막음"""
    lines = [line for e in events for line in e["clarify"]]
    place_open = any(PLACE_PICK in line for line in lines)
    group_open = any(line.startswith(GROUP_ASK_HEAD) for line in lines)
    if not place_open and _PLACE_PICK_SAID.search(sentence):
        return True
    return (
        not group_open
        and is_question(sentence)
        and re.search(rf"개인{_S}*일정", sentence) is not None
        and "그룹" in sentence
    )


def apply_guards(input_: dict, view: dict) -> dict:
    """모델 답을 가드에 통과시킴 (설계 메모 6절). input_ {reply, acts, end} · view {ctx, eventsVisible, numberEvents?,
    turnsBefore, safety, cardSummaries?, retried?, maxChars?}
      저장 주장(처리 결과 없음) · 저장 약속 · 109 반복/근거 없음 → 그 문장 지움 (남는 말이 없으면 처음엔 redo, 다시 해도 없으면 템플릿)
      지어낸 숫자 → 처음엔 redo, 다시 해도 걸리면 그 숫자가 든 문장 지움
      물음 2개 이상 → 첫 물음까지 자름 · acts 어긋남 → 서버가 다시 만듦
      바뀐 기상 알람 시각을 안 전함 → "기상 알람은 …이에요." 덧붙임 · 시각 표기 섞임 → HH:MM을 말로
      서버 질문이 남았는데 end → end 거둠
      해요체 아님 · 너무 김 → 기록만 (지침 21)"""
    ctx = view["ctx"]
    events_visible = view["eventsVisible"]
    turns_before = view["turnsBefore"]
    retried = view.get("retried") is True
    allowed = guard_allowed(view)
    check_opts: dict = {"allowed": allowed, "safety": view["safety"]}
    if "maxChars" in view:
        check_opts["maxChars"] = view["maxChars"]
    check = auto_check_t1(input_["reply"], input_["acts"], ctx, events_visible, turns_before, check_opts)
    flags = auto_flags(check)
    actions: list[str] = []
    base = {"flags": flags, "check": check}
    calendar_today = seoul_local(ctx["session"]["now"])["date"]

    def redo() -> dict:
        return {
            "reply": input_["reply"],
            "acts": input_["acts"],
            "end": input_["end"],
            "actions": ["regen"],
            "redo": True,
            **base,
        }

    def template() -> dict:
        return {
            "reply": fallback_reply(events_visible),
            "acts": [],
            "end": False,
            "actions": [*actions, "template"],
            "redo": False,
            **base,
        }

    # 1) 문장 지우기 — 저장 주장 · 저장 약속 · 카드 없는 저장 요청 · 109 · 이미 풀린 장소 고르기 · 그룹 선택 안내
    sents = split_sentences(input_["reply"])
    hot = check["hotline_repeat"] or check["hotline_without_risk"]
    kept = [
        s
        for s in sents
        if not (
            (check["claims_saved_without_event"] and claims_saved(s))
            or (check["promises_save"] and promises_save(s))
            or (check["asks_save_without_card"] and asks_save(s))
            or (hot and has_hotline(s))
            or stale_ask(s, events_visible)
        )
    ]
    if len(kept) != len(sents):
        actions.append("drop_sentence")
        sents = kept
    if len(sents) == 0:
        return template() if retried else redo()

    # 2) 지어낸 숫자 — 처음엔 다시, 또 걸리면 그 문장 지움
    if len(check["unsupported_numbers"]) > 0:
        if not retried:
            return redo()
        ok_sents = [
            s
            for s in sents
            if len(unsupported_numbers(s, allowed, ctx["dates"], {"calendarToday": calendar_today})) == 0
        ]
        if len(ok_sents) != len(sents):
            if "drop_sentence" not in actions:
                actions.append("drop_sentence")
            sents = ok_sents
        if len(sents) == 0:
            return template()

    # 3) 물음 2개 이상 — 첫 물음까지 자름
    if question_count(" ".join(sents)) > 1:
        at = next((i for i, s in enumerate(sents) if is_question(s)), -1)
        sents = sents[: at + 1]
        actions.append("cut_question")

    # 3-1) 끝내자는 말 뒤 선택 질문 — 일정 확인(CONFIRM · CLARIFY)만 남기고 지움
    last_user = next((t for t in reversed(turns_before) if t["role"] == "user"), None)
    finishing = last_user is not None and wants_to_finish(last_user["text"])
    if finishing:
        qi = 0
        remain: list[str] = []
        for s in sents:
            if not is_question(s):
                remain.append(s)
                continue
            act = input_["acts"][qi] if qi < len(input_["acts"]) else None
            qi += 1
            if act is not None and act.get("type") in ("CONFIRM", "CLARIFY"):
                remain.append(s)
        if len(remain) != len(sents):
            actions.append("drop_follow_up")
            sents = remain if len(remain) > 0 else [fallback_reply(events_visible)]

    # 4) 바뀐 기상 알람 시각 덧붙임 (위기 턴은 알람 이야기를 하지 않는 게 규칙 — 다음 턴에 전함)
    if not view["safety"]["latestUser"]:
        deferred = view["safety"].get("deferredTurns")
        missing = relay_with_deferred(
            " ".join(sents), ctx, events_visible, turns_before, 0 if deferred is None else deferred
        )
        wakes = list(dict.fromkeys(m[3:] for m in missing if m.startswith("기상 ")))
        if len(wakes) > 0:
            add = [wake_alarm_sentence(w) for w in wakes]
            # 물음이 마지막이면 그 앞에 넣어 물음이 끝에 남게
            last = sents[-1]  # 원본처럼 남은 문장이 없으면 여기서 오류
            sents = [*sents[:-1], *add, last] if is_question(last) else [*sents, *add]
            actions.append("append_alarm")

    # 5) 시각 표기 섞임 — HH:MM을 말로. 덧붙인 서버 문장 때문에 새로 섞인 경우도 잡으려고 마친 글을 다시 검사 (리뷰 #261)
    reply = js.js_trim(" ".join(sents))
    if check["mixed_time_format"] or mixed_time_format(reply):
        spoken = spokenize_times(reply)
        if spoken != reply:
            reply = spoken
            actions.append("spoken_times")
    if reply == "":
        return template()

    # 6) acts 다시 만들기 · 마무리 조건
    acts = rebuild_acts(reply, input_["acts"], ctx, events_visible, turns_before)
    if not _same_acts(acts, input_["acts"]):
        actions.append("rebuild_acts")
    # 끝내자고 했고 남은 물음(일정 확인)이 없으면 바로 마무리 — 모델이 end를 안 줘도 붙잡지 않음
    end = input_["end"] or (finishing and len(acts) == 0)
    if end and ctx["question"] is not None and not finishing:
        asked = any(t["role"] == "ai" and _has_act(t, "SERVER_Q") for t in turns_before) or any(
            a["type"] == "SERVER_Q" for a in acts
        )
        if not asked:
            end = False
            actions.append("retract_end")
    return {"reply": reply, "acts": acts, "end": end, "actions": actions, "redo": False, **base}
