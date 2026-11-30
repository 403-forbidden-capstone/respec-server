"""원본: 본 레포 supabase/functions/_shared/ai/turn-core.ts — 턴 처리 순수부.

사용자 말마다 빠른 추출(T2F) 결과를 받아 "카드 재료 · 기록 정정 · 처리 결과 줄"로 바꿈. DB · 모델 · 현재 시각을 안 부름
(시각은 ctx.session.now). 같은 입력 → 같은 결과. 입력 state는 바꾸지 않고 새 state를 돌려줌.
객체(TurnState · Card · ServerEvent …)는 JSON 모양 그대로 dict(칸 이름 그대로), 없는 칸(undefined)은 키를 뺌.

실험실 스텁과 다른 점 (설계 메모 5절 · 7절):
  · 저장하지 않음. 새 약속 · 알람 고침 · 알람 추가 · 약속 변경은 카드(APPT_NEW · ALARM_EDIT · ALARM_NEW · APPT_OPEN)로 만들고,
    말 "응"(CONFIRMED)은 카드 강조(highlight)만 — 저장은 카드 [저장] · [바꾸기]로만 (apply_card_action).
  · 알람 시각 · 강도를 서버가 계산하지 않음. 앱이 계산해 요약(digest)을 돌려주면(apply_task_results) 그 숫자를 처리 결과 줄에 담음.
  · 기록 정정(출발 · 도착)은 앱이 반영 — fixes로 내보내고 결과(ok)가 오면 "저장됨: …정정" 줄. 기상 정정은 '대상 없음' 거절.
  · 위기 안내는 서버가 늘 정함. 위기 턴은 앱 일을 다음 턴으로 미룸.
  · 다른 사람 알람 권한 길은 v0에서 늘 NO_PERMISSION. 준비시간 범위는 day(내일 기상 기준 일정) 고정.
"""

import copy
import json
import math
import re
import unicodedata
from functools import cmp_to_key
from typing import Any

from app.core.read import JS_WHITESPACE
from app.shared import js
from app.shared.calc.types import RING_KINDS
from app.talk.guards import GROUP_ASK_HEAD, PLACE_PICK, to_minutes
from app.talk.ko import is_question, seoul_local, split_sentences
from app.talk.types import IMPORTANCE_LABEL
from app.talk.view import FACT_KIND_KO, FIXABLE_FACT_KINDS, add_days, spoken_time, weekday_of

# JS 정규식의 \s (Python \s와 다름)
_S = f"[{js.JS_WS}]"
_UNDEF: Any = object()  # JS undefined (칸이 없음 ≠ null)

# HH:MM (24시간) — 기상 답 시각 검사
_TIME_RE = re.compile(r"\A([01][0-9]|2[0-3]):[0-5][0-9]\Z")


def _s(v: Any) -> str:
    """JS 템플릿 `${v}` · String(v)"""
    if isinstance(v, str):
        return v
    if v is None:
        return "null"
    if v is _UNDEF:
        return "undefined"
    if isinstance(v, int | float):
        return js.js_number_to_string(v)
    if isinstance(v, list):
        return ",".join("" if x is None else _s(x) for x in v)
    return "[object Object]"


def _is_num(v: Any, n: int) -> bool:
    """JS `v === n` (bool은 숫자가 아님)"""
    return not isinstance(v, bool) and isinstance(v, int | float) and v == n


def _int_if_integral(v: Any) -> Any:
    """JSON에서 10.0이 아니라 10 (JS 숫자와 같게)"""
    return int(v) if isinstance(v, float) and v.is_integer() else v


# ───────── 날짜 · 시각 도우미 (실험실 truth.ts에서 필요한 것만) ─────────


def _from_minutes(m: float) -> str:
    """분 → "HH:MM" (하루 안으로 감음)"""
    r = js.js_round(m)
    if not math.isfinite(r):
        return "NaN:NaN"
    x = int(r) % 1440
    return f"{x // 60:02d}:{x % 60:02d}"


def _day_number(date: str) -> float:
    """1970-01-01부터 며칠째 (UTC 달력 계산 — 시간대와 무관). 모양이 틀리면 NaN"""
    parts = [js.js_number(p) for p in date.split("-")[:3]]
    if len(parts) < 3 or not all(math.isfinite(p) for p in parts):
        return math.nan
    y, m, d = parts
    return js.js_round(js.utc_ms(y, m - 1, d) / 86400000)


def _add_minutes(date: str, time: str, delta: float) -> dict:
    """날짜 + 시각에 분을 더함 (자정 넘김 처리)"""
    total = to_minutes(time) + js.js_round(delta)
    shift = js.js_floor(total / 1440)
    return {"date": add_days(date, shift), "time": _from_minutes(total - shift * 1440)}


def _minutes_between(from_: dict, to: dict) -> float:
    """to − from (분). 음수면 to가 더 이름"""
    return (
        (_day_number(to["date"]) - _day_number(from_["date"])) * 1440
        + to_minutes(to["time"])
        - to_minutes(from_["time"])
    )


_WEEKDAY_SHORT: dict[str, str] = {
    "MON": "월",
    "TUE": "화",
    "WED": "수",
    "THU": "목",
    "FRI": "금",
    "SAT": "토",
    "SUN": "일",
}


def date_ko(date: str) -> str:
    """ "10/9(금)" """
    parts = date.split("-")
    m = js.js_number(parts[1]) if len(parts) > 1 else _UNDEF
    d = js.js_number(parts[2]) if len(parts) > 2 else _UNDEF
    return f"{_s(m)}/{_s(d)}({_WEEKDAY_SHORT[weekday_of(date)]})"


def iso_to_local(iso: str) -> dict:
    """ISO 시각 → 서울 로컬 {date, time}(초 버림). 시간대 표기가 없으면 이미 서울 로컬로 봄. 형식이 틀리면 에러"""
    r = seoul_local(iso)
    return {"date": r["date"], "time": _from_minutes(r["minutes"])}


def local_to_iso(date: str, time: str) -> str:
    """로컬 날짜 · 시각 → 서울 ISO ("2026-10-30T07:40:00+09:00")"""
    return f"{_s(date)}T{_s(time)}:00+09:00"


_REF_NUM_TAIL = re.compile(r"([0-9]+)\Z")


def _cmp(a: Any, b: Any) -> int:
    return -1 if a < b else 1 if a > b else 0


def _cmp_ref(a: str, b: str) -> int:
    """별칭 번호 비교 (a2 < a10)"""
    na = _REF_NUM_TAIL.search(a)
    nb = _REF_NUM_TAIL.search(b)
    pa = a[: na.start()] if na else a
    pb = b[: nb.start()] if nb else b
    head = _cmp(pa, pb)
    if head:
        return head
    return int(na[1]) - int(nb[1]) if na and nb else _cmp(a, b)


def keyword_importance(title: str) -> str | None:
    """서버 키워드 사전 (7장 v4 M2) — 못 정하면 None. 질문 대상 판단(PREP_CHECK)에도 같은 사전을 씀"""
    if re.search(r"(시험|중간고사|기말|면접|발표|시연)", title):
        return "HIGH"
    if re.search(r"(수업|강의|실습|팀플|회의)", title):
        return "NORMAL"
    return None


# ───────── 대화 기준일 (설계 메모 4.1, 헤드 H1) ─────────

# 하루 경계 — KST 새벽 4시. 00:00~03:59는 전날 (대화방 · 기록 기준일 · 날짜 해석 · 자동 정리가 모두 이 값을 씀)
DAY_START_HOUR = 4


def life_date(now: str) -> str:
    """지금(ISO)의 생활 날짜 — 새벽 4시 전이면 달력 전날"""
    cal = seoul_local(now)
    return add_days(cal["date"], -1) if cal["minutes"] < DAY_START_HOUR * 60 else cal["date"]


def day_start_iso(date: str) -> str:
    """생활 날짜 date가 시작하는 때 ("2026-11-11" → "2026-11-11T04:00:00+09:00")"""
    return f"{_s(date)}T0{DAY_START_HOUR}:00:00+09:00"


def day_of(now: str, tz: str) -> dict:
    """대화 기준일 {review, morning, tz, tzSupported} — KST 새벽 4시 경계 (11/13).
    돌아볼 날 review = 생활 날짜 = '오늘', 다가올 아침 morning = review + 1 = '내일'.
    tzSupported False면 서울이 아닌 시간대인데 서울로 계산함 (v0 Asia/Seoul만)"""
    review = life_date(now)
    return {"review": review, "morning": add_days(review, 1), "tz": tz, "tzSupported": tz == "Asia/Seoul"}


# ───────── 글 도우미 (실험실 stub.ts 그대로) ─────────

_JS_SPACES = frozenset(JS_WHITESPACE)


def norm_title(title: str) -> str:
    """제목 비교용 — NFKC(조합형 한글 · 전각 문자 맞춤) · 소문자 · 공백 · 문장부호(\\p{P} · \\p{S}) 제거"""
    t = unicodedata.normalize("NFKC", title).lower()
    return "".join(ch for ch in t if not (ch in _JS_SPACES or unicodedata.category(ch)[0] in "PS"))


def title_match(a: str, b: str) -> bool:
    """같은 일정으로 볼 제목인지 (같거나 한쪽이 다른 쪽을 품음, 2자 이상)"""
    x = norm_title(a)
    y = norm_title(b)
    if x == y:
        return len(x) > 0
    return min(js.js_length(x), js.js_length(y)) >= 2 and (y in x or x in y)


def _units(text: str) -> list[bytes]:
    """JS 글자 단위(UTF-16)로 나눔"""
    raw = text.encode("utf-16-le", "surrogatepass")
    return [raw[i : i + 2] for i in range(0, len(raw), 2)]


def near_title(a: str, b: str) -> bool:
    """같은 일정 이름으로 볼지 — title_match이거나, 정규화한 제목이 한 글자 안팎만 다름(둘 다 2자 이상).
    받아쓰기 · 모델 출력의 글자 흔들림('스터디' ~ '스터더')을 같은 일정으로 — 날짜 · 시각이 같을 때만 씀"""
    if title_match(a, b):
        return True
    x = _units(norm_title(a))
    y = _units(norm_title(b))
    if min(len(x), len(y)) < 2 or abs(len(x) - len(y)) > 1:
        return False
    i = 0
    while i < len(x) and i < len(y) and x[i] == y[i]:
        i += 1
    j = 0
    while j < len(x) - i and j < len(y) - i and x[len(x) - 1 - j] == y[len(y) - 1 - j]:
        j += 1
    return max(len(x), len(y)) - i - j <= 1


_ITEM_TAIL = re.compile(r"(을|를)?(챙기기|챙겨가기|챙겨오기|가져가기|가져오기|가지고가기|들고가기)\Z")


def item_key(title: str) -> str:
    """준비물 · 할 일 같은 것 판별 키 — 정규화한 제목 끝의 '챙기기 · 가져가기' 류를 뗌. 대화 끝 추출(PR 5)이 씀"""
    t = norm_title(title)
    core = _ITEM_TAIL.sub("", t, count=1)
    return t if core == "" else core


def appointment_summary(a: dict) -> str:
    """ "10/9(금) 14:00 스터디 · 학교 도서관" """
    place = a.get("place")
    tail = f" · {place}" if place else ""
    return f"{date_ko(a['date'])} {_s(a['time'])} {_s(a['title'])}{tail}"


_TYPE_KO: dict[str, str] = {"WAKE": "기상", "PREPARE": "준비", "DEPARTURE": "출발", "ARRIVE": "도착"}
_INTENSITY_KO: dict[str, str] = {"SOFT": "약하게", "NORMAL": "보통", "STRONG": "강하게"}
_FACT_TIME_LABEL: dict[str, str] = {"SLEEP": "취침", "WAKE": "기상", "DEPART": "출발", "ARRIVE": "도착"}

# ───────── 고칠 대상 찾기 — 이번 사용자 말(최신 요청)로 만들기 · 고치기 · 바로잡기를 가르고, 말에 나온 일정 · 그룹 이름으로 대상을 좁힘 ─────────
#   T2F 추출에는 '고침/새로'를 가르는 칸이 없어 서버가 말에서 직접 봄. 말이 없으면(user_text 없음) 예전 동작 그대로

_INTENT_EDIT = re.compile(r"(바꿔|바꾸|바꿀|변경|수정|고쳐|고치|옮겨|옮기|미뤄|늦춰|당겨|앞당)")
_INTENT_ADD = re.compile(rf"(추가|새로|새{_S}|등록|만들어|잡아{_S}*줘)")  # '새벽'은 아님
_INTENT_CORRECT = re.compile(r"(아니|말고|잘못)")
_INTENT_ALARM = re.compile(r"(알람|깨워|깨우)")
_INTENT_TYPE = re.compile(r"(기상|일어나|깨워|깨우|준비|출발|나가는|도착)")


def intent_of(text: str) -> dict:
    """{text, edit(고침), add(새로), correct(바로잡음), alarm(알람 얘기), typeNamed(기상 · 준비 · 출발 · 도착을 말함)}"""
    return {
        "text": text,
        "edit": _INTENT_EDIT.search(text) is not None,
        "add": _INTENT_ADD.search(text) is not None,
        "correct": _INTENT_CORRECT.search(text) is not None,
        "alarm": _INTENT_ALARM.search(text) is not None,
        "typeNamed": _INTENT_TYPE.search(text) is not None,
    }


def shift_said(text: str) -> bool:
    """상대 시간 변경 말 — "10분 당겨" · "십 분만 늦춰" · "한 시간 뒤로" (분 · 시간 + 방향)"""
    return (
        re.search(r"(분|시간)", text) is not None
        and re.search(r"(당겨|당기|앞당|일찍|빨리|늦춰|늦추|늦게|미뤄|미루|뒤로)", text) is not None
    )


_TYPE_WORDS: dict[str, re.Pattern[str]] = {
    "WAKE": re.compile(r"(기상|일어나|깨워|깨우)"),
    "PREPARE": re.compile(r"준비"),
    "DEPARTURE": re.compile(r"(출발|나가는)"),
    "ARRIVE": re.compile(r"도착"),
}

# 이름 비교에서 빼는 흔한 낱말 — '동아리 회의'가 '캡스톤 회의'로 잡히지 않게
_GENERIC_WORDS = frozenset(["회의", "미팅", "약속", "일정", "모임", "수업", "강의", "그룹", "알람"])
_SPACES = re.compile(f"{_S}+")


def name_words(s: str) -> list[str]:
    """일정 · 그룹 이름의 낱말 (2자 이상, 흔한 낱말 뺌)"""
    words = (norm_title(w) for w in _SPACES.split(s))
    return [w for w in words if js.js_length(w) >= 2 and w not in _GENERIC_WORDS]


def mentioned_appts(appts: list[dict], text: str) -> dict | None:
    """말에 나온 일정 — 일정 이름 · 그룹 이름의 낱말이 말에 들어 있는 수 + '그룹'(그룹 약속) · '개인'(개인 일정) 말.
    {all: 하나라도 걸린 약속, best: 가장 많이 걸린 약속들}. 아무것도 안 걸리면 None (좁히지 않음)"""
    said = norm_title(text)
    scored: list[tuple[str, int]] = []
    for a in appts:
        group = a.get("group")
        words = name_words(f"{a['title']} {'' if group is None else group}")
        n = sum(1 for w in dict.fromkeys(words) if w in said)
        if "group" in a and "그룹" in text:
            n += 1
        if "group" not in a and "개인" in text:
            n += 1
        scored.append((a["ref"], n))
    top = max([0, *(n for _, n in scored)])
    if top == 0:
        return None
    return {"all": {ref for ref, n in scored if n > 0}, "best": {ref for ref, n in scored if n == top}}


def appt_name(a: dict | None = None) -> str:
    """ "'캡스톤 회의'(그룹 캡스톤) " — 카드 · 되물음에서 어느 일정의 알람인지 (개인 일정은 이름만)"""
    if a is None:
        return ""
    if "group" not in a:
        group = ""
    elif a["group"] == "":
        group = "(그룹)"
    else:
        group = f"(그룹 {_s(a['group'])})"
    return f"'{_s(a['title'])}'{group} "


# '좀 더'처럼 분이 없을 때 서버 기본 가감 폭
PREP_ADJUST_DEFAULT = 10
# 대화 한 번으로 바꿀 수 있는 준비시간 상한 (설계 가정)
PREP_ADJUST_MAX = 60

_PREP_TOPIC = re.compile(r"(준비|여유|시간)")
_PREP_CHANGE = re.compile(
    r"(늘려|늘리|줄여|줄이|바꿔|바꾸|변경|당겨|늦춰|원래대로|줘|주세요|주라|줄래|달라|걸릴)"
)
_PREP_QUESTION = re.compile(r"준비[^?]*(\?|까요)")


def prep_asked(turns: list[dict]) -> bool:
    """사용자가 준비시간 변경을 실제로 청했는지 — 준비 · 여유 · 시간 이야기에 바꾸는 말 · 부탁 · 앞으로의 예상이 있거나,
    코치가 준비시간을 물은 바로 다음 말. 모델이 지난 일 · 목표를 변경 요청으로 읽어도 서버가 거름 (11/8)"""

    def asked(i: int, t: dict) -> bool:
        if t["role"] != "user":
            return False
        text = t["text"]
        if _PREP_TOPIC.search(text) and _PREP_CHANGE.search(text) and "알람" not in text:
            return True
        prev = turns[i - 1] if i > 0 else None
        return bool(prev is not None and prev["role"] == "ai" and _PREP_QUESTION.search(prev["text"]))

    return any(asked(i, t) for i, t in enumerate(turns))


def _prep_delta_of(pa: dict) -> float:
    """준비시간 가감 분 (부호 포함): '좀 더'(분 없음) 10, 상한 60, 원래대로 0"""
    minutes = pa.get("minutes")
    size = js.js_min(PREP_ADJUST_MAX, js.js_max(1, PREP_ADJUST_DEFAULT if minutes is None else minutes))
    if pa["direction"] == "OK":
        return 0
    return size if pa["direction"] == "MORE" else -size


def _ref_num(ref: str, prefix: str) -> int:
    m = re.search(rf"\A{prefix}([0-9]+)\Z", ref)
    return int(m[1]) if m else 0


def _signed(n: float) -> str:
    return f"{'+' if n > 0 else '-'}{_s(abs(n))}분"


def _level_ko(level: Any) -> str:
    return "강하게" if _is_num(level, 2) else "약하게" if _is_num(level, 0) else "보통"


def _intensity_of_level(level: Any) -> str:
    return "STRONG" if _is_num(level, 2) else "SOFT" if _is_num(level, 0) else "NORMAL"


def _level_of_intensity(i: Any) -> int | None:
    return 2 if i == "STRONG" else 0 if i == "SOFT" else None


# ───────── 상태 ─────────
# PendingEntry {kind, key(같은 항목 판별), item(원본 추출 항목), summary, target_ref(고치는 기존 약속 a# · 새것이면 None)}
# FixRecord = Fix + {status: PENDING|SENT|DONE|FAILED, label, approx}
# TurnState {v, pendingSeq, pending(열린 카드 c#), applied, appointments(오늘 + 내일 + 이후), alarms, apptSeq, alarmSeq,
#   seen(처리한 항목 키 → 서명), createdKeys(카드로 저장한 약속 a# → 만들 때 키), bound(a#·al# → DB id),
#   factFeedback, safetyFlag, crisisNotified, events, cards, fixes, fixSeq, awaiting(앱 일 결과 대기 · 없으면 None)}


def _uniq_by_ref(items: list[dict]) -> list[dict]:
    seen: set[str] = set()
    out: list[dict] = []
    for x in items:
        if x["ref"] not in seen:
            seen.add(x["ref"])
            out.append(x)
    return out


def init_turn_state(ctx: dict) -> dict:
    # 이후 약속 · 알람(ctx.later)도 넣음 — 고칠 대상 찾기 · 같은 일정 되풀이 판별용 (준비시간 계산은 내일만 봄)
    later = ctx.get("later") or {}
    appointments = [
        dict(a)
        for a in _uniq_by_ref(
            [
                *ctx["today"]["appointments"],
                *ctx["tomorrow"]["appointments"],
                *(later.get("appointments") or []),
            ]
        )
    ]
    alarms = [
        dict(a)
        for a in _uniq_by_ref(
            [*ctx["today"]["alarms"], *ctx["tomorrow"]["alarms"], *(later.get("alarms") or [])]
        )
    ]
    return {
        "v": 1,
        "pendingSeq": 0,
        "pending": {},
        "applied": [],
        "appointments": appointments,
        "alarms": alarms,
        "apptSeq": max([0, *(_ref_num(a["ref"], "a") for a in appointments)]),
        "alarmSeq": max([0, *(_ref_num(a["ref"], "al") for a in alarms)]),
        "seen": {},
        "createdKeys": {},
        "bound": {},
        "factFeedback": [],
        "safetyFlag": False,
        "crisisNotified": False,
        "events": [],
        "cards": [],
        "fixes": [],
        "fixSeq": 0,
        "awaiting": None,
    }


def _new_event(after_turn: int) -> dict:
    return {
        "after_turn": after_turn,
        "applied": [],
        "pending": [],
        "rejected": [],
        "clarify": [],
        "alarms": [],
    }


def _event_for(s: dict, after_turn: int) -> dict:
    """after_turn이 같은 처리 결과가 있으면 그것을, 없으면 새로 만들어 state.events에 넣음"""
    found = event_at(s["events"], after_turn)
    if found is not None:
        return found
    e = _new_event(after_turn)
    s["events"].append(e)
    return e


# ───────── 빠른 추출(T2F) 펼치기 · 처리 결과 분류 (실험실 run/e2-lib.ts) ─────────


def expand_fast(f: dict) -> dict:
    """T2F 출력을 전체 Extract 모양으로 (안 맡은 칸은 비움)"""

    def take(key: str) -> dict:
        return {key: f[key]} if key in f else {}

    return {
        "schema_version": "2.0-lab.0",
        **take("appointments"),
        "todos": [],
        "importance_updates": [],
        **take("alarm_changes"),
        **take("fact_feedback"),
        "reason_tags": [],
        **take("prep_adjustment"),
        "daily_record": {"sleep_time": None, "sleep_satisfaction": None, "condition_note": None},
        **take("safety_flag"),
    }


NEED_LABEL: dict[str, str] = {
    "saved": "저장됨 줄",
    "pending": "확인 필요(저장할까요)",
    "clarify": "되물을 것",
    "rejected": "거절",
    "alarm": "바뀐 알람",
    "conflict": "겹침",
    "crisis": "위기 안내",
}


def need_kinds(e: dict | None = None) -> list[str]:
    """한 처리 결과에서 T1이 바로 알아야 하는 것의 종류 — 비면 "처리할 게 없음" (06-서버지침.md 28 · 29번)"""
    if e is None:
        return []
    out: list[str] = []
    if len(e["applied"]) > 0:
        out.append("saved")
    if len(e["pending"]) > 0:
        out.append("pending")
    if len(e["clarify"]) > 0:
        out.append("clarify")
    if len(e["rejected"]) > 0:
        out.append("rejected")
    if len(e["alarms"]) > 0:
        out.append("alarm")
    if len(e.get("conflicts") or []) > 0:
        out.append("conflict")
    if e.get("crisis") is True:
        out.append("crisis")
    return out


def event_at(events: list[dict], j: int) -> dict | None:
    """처리 결과 목록에서 사용자 말 j 뒤 결과"""
    return next((e for e in events if e["after_turn"] == j), None)


# ───────── 카드 도우미 ─────────

_OPEN_STATUS = ("NEEDS_ESTIMATE", "READY", "NEEDS_PLACE", "FAILED")


def _pending_kind_of(k: str) -> str:
    return "APPOINTMENT" if k in ("APPT_NEW", "APPT_OPEN") else "ALARM_CHANGE"


def _empty_card(id_: str, kind: str) -> dict:
    return {
        "id": id_,
        "kind": kind,
        "status": "NEEDS_ESTIMATE",
        "first_of_day": False,
        "highlight": False,
        "summary": "",
        "draft": None,
        "edit": None,
        "digest": None,
        "items": [],
        "appointment_id": None,
        "error": None,
    }


def _edit_of(c: dict) -> dict:
    """c.edit?.칸 — edit이 없으면 빈 dict (읽기 전용)"""
    edit = c.get("edit")
    return {} if edit is None else edit


def _needs_estimate(c: dict) -> bool:
    """앱이 계산해야 하는 카드인지 — 새 약속 · 시각이나 준비를 바꾸는 알람 고침 · 장소를 바꾸는 약속 변경. 그 밖은 서버가 바로 READY"""
    if c["kind"] == "APPT_NEW":
        return True
    if c["kind"] == "APPT_OPEN":
        return isinstance((_edit_of(c).get("changes") or {}).get("place"), str)
    if c["kind"] == "ALARM_EDIT":
        return "times" in _edit_of(c) or "prepare_delta" in _edit_of(c)
    return False


def _is_first_of_day(s: dict, c: dict) -> bool:
    """그날 첫 일정인지 — 이미 있는 그날 일정 · 다른 열린 새 약속 카드보다 이른 것 (D36: 첫 일정만 알람을 자세히 말함)"""
    d = c["draft"]
    if d is None:
        return False
    mine = to_minutes(d["time"])
    others = [
        *(a["time"] for a in s["appointments"] if a["date"] == d["date"]),
        *(
            o["draft"]["time"]
            for o in s["cards"]
            if o["id"] != c["id"]
            and o["kind"] == "APPT_NEW"
            and o["status"] in _OPEN_STATUS
            and o["draft"] is not None
            and o["draft"]["date"] == d["date"]
        ),
    ]
    return all(to_minutes(t) > mine for t in others)


def _wake_of(digest: dict | None) -> dict | None:
    """계산 요약(digest)에서 기상 알람의 로컬 시각"""
    if digest is None:
        return None
    w = next((a for a in digest["alarms"] if a["kind"] == "WAKE" and a["enabled"]), None)
    return None if w is None else iso_to_local(w["at"])


def _find_alarm(s: dict, **want: Any) -> dict | None:
    """u0(본인) 알람 중 칸 값이 같은 첫 것"""
    return next(
        (
            a
            for a in s["alarms"]
            if a["owner"] == "u0" and all(a.get(k, _UNDEF) == v for k, v in want.items())
        ),
        None,
    )


def pending_text(c: dict, s: dict) -> str | None:
    """처리 결과 '확인 필요' 줄의 글 (설계 메모 5.1)"""
    kind = c["kind"]
    if kind == "APPT_NEW":
        d = c["draft"]
        parts = [appointment_summary(d)]
        if d["importance"] is not None:
            parts.append(f"중요도 {IMPORTANCE_LABEL.get(d['importance'], 'undefined')}")
        w = _wake_of(c["digest"])
        digest = c["digest"] or {}
        if c["first_of_day"] and w is not None:
            parts.append(f"알람 기상 {w['time']} {_level_ko(digest.get('level'))}")
        else:
            parts.append("알람: 출발 알림")
        # 알람 근거 — 앱이 준 값을 검사해 통과한 것만 (check_basis). 기상 알람을 말할 때만 붙임
        if c["first_of_day"] and w is not None and digest.get("basis"):
            parts.append(basis_text(digest["basis"], w, {"date": d["date"], "time": d["time"]}))
        edit = _edit_of(c)
        if "prepare_delta" in edit:
            delta = edit["prepare_delta"]
            parts.append(
                "내일만 준비시간 원래대로" if _is_num(delta, 0) else f"내일만 준비시간 {_signed(delta)}"
            )
        if "pre_task" in c:
            tail = (
                "기상은 사용자가 정한 시각, 준비 · 출발은 그대로"
                if c["pre_task"]["wake"] == "SET"
                else "계산된 기상 그대로"
            )
            parts.append(f"나가기 전 할 일: {c['pre_task']['title']} · {tail}")
        if "group" in c and c["group"]["choice"] != "ASK":
            parts.append(
                f"{_group_name(c['group'])} 그룹 일정 (알람은 본인 것만)"
                if c["group"]["choice"] == "GROUP"
                else "개인 일정"
            )
        parts.append("카드의 [저장]으로 저장")
        return " · ".join(parts)
    if kind == "ALARM_EDIT":
        parts = [c["summary"]]
        edit = _edit_of(c)
        if "prepare_delta" in edit:
            # 기상 07:55 → 07:40 (지금 기상 알람 → 앱이 미리 계산한 기상)
            to = _wake_of(c["digest"])
            from_ = next(
                (
                    a
                    for a in s["alarms"]
                    if a["owner"] == "u0"
                    and a["type"] == "WAKE"
                    and a["enabled"]
                    and a.get("appointment_ref", _UNDEF) == edit.get("appointment_id", _UNDEF)
                ),
                None,
            )
            if (
                to is not None
                and from_ is not None
                and (from_["date"] != to["date"] or from_["time"] != to["time"])
            ):
                parts.append(f"기상 {from_['time']} → {to['time']}")
        elif "times" in edit and c["digest"] is not None:
            # 요청하지 않은 알람이 앱 미리 보기에서 움직이면 저장 전에 알림 — 몰래 바뀌지 않게
            for d in c["digest"]["alarms"]:
                if d["kind"] == "ARRIVE" or d["kind"] in edit["times"]:
                    continue
                to = iso_to_local(d["at"])
                from_ = _find_alarm(s, type=d["kind"], appointment_ref=edit.get("appointment_id", _UNDEF))
                if from_ is not None and (from_["date"] != to["date"] or from_["time"] != to["time"]):
                    parts.append(f"{_TYPE_KO[d['kind']]} {from_['time']} → {to['time']}도 같이 바뀜")
        parts.append("카드의 [바꾸기]로")
        return " · ".join(parts)
    if kind == "ALARM_NEW":
        return f"{c['summary']} · 카드의 [저장]으로"
    if kind == "APPT_OPEN":
        return f"{c['summary']} · 카드의 [변경하기]로"
    return None


# ───────── 그룹 일정 고르기 ─────────

# 음성 인식 문자열에 섞인 WORD JOINER(U+2060) · 제로폭 문자는 사람이 보는 그룹명을 바꾸지 않지만 문자열 비교를 깨뜨림
_INVISIBLE = re.compile(r"[\u200B-\u200D\u2060\uFEFF]")


def _squash(t: str) -> str:
    return _SPACES.sub("", _INVISIBLE.sub("", t)).lower()


# '개인 과제'처럼 일정 종류가 아닌 '개인'은 고른 말로 보지 않음
_PERSONAL_RE = re.compile(r"개인(일정|으로|약속)|혼자|나만")


def _read_groups(groups: list[dict], text: str) -> dict:
    """말에 나온 그룹 이름(더 긴 이름에 들어 있는 짧은 이름은 뺌)과 이름을 지운 나머지 말
    — 그룹 이름 안의 '그룹'을 '그룹이라고 말함'으로 치지 않게"""
    said = _squash(text)
    hit = [g for g in groups if _squash(g["name"]) != "" and _squash(g["name"]) in said]
    named = [
        g
        for g in hit
        if not any(
            _squash(o["name"]) != _squash(g["name"]) and _squash(g["name"]) in _squash(o["name"]) for o in hit
        )
    ]
    rest = said
    for g in named:
        rest = rest.replace(_squash(g["name"]), " ")
    return {"named": named, "rest": rest}


# 그룹 이름 끝의 묶음 말 — '캡스톤팀'의 핵심은 '캡스톤'
_GROUP_TAIL = re.compile(r"(팀|조|그룹|모임|소모임|동아리|반)\Z")
# 낱말 끝 조사 — '캡스톤이랑' → '캡스톤'
_PARTICLE = re.compile(r"(으로|에서|이랑|하고|까지|부터|랑|은|는|이|가|을|를|에|의|로|과|와|도|만)\Z")
# 일정 · 날짜 · 요청 말처럼 흔한 낱말은 그룹 이름 일부와 같아도 후보로 안 봄 ('알고리즘 스터디' 그룹 ↔ "스터디 잡아줘")
_COMMON_WORDS = frozenset(
    [
        "회의",
        "미팅",
        "모임",
        "스터디",
        "수업",
        "강의",
        "과제",
        "프로젝트",
        "발표",
        "시험",
        "면접",
        "약속",
        "일정",
        "그룹",
        "팀",
        "동아리",
        "개인",
        "내일",
        "오늘",
        "모레",
        "글피",
        "이번",
        "다음",
        "주말",
        "오전",
        "오후",
        "아침",
        "점심",
        "저녁",
        "새벽",
        "밤",
        "학교",
        "회사",
        "알람",
        "잡아줘",
        "잡아",
        "해줘",
        "넣어줘",
        "추가",
        "등록",
        "만들어줘",
        "있어",
        "있어요",
    ]
)

# 'X 그룹'의 X가 그룹 이름이 아닌 말 ('우리 그룹' · '어느 그룹')
_NOT_GROUP_NAME = frozenset(
    [
        "우리",
        "내",
        "제",
        "저",
        "이",
        "그",
        "어느",
        "무슨",
        "다른",
        "같은",
        "새",
        "새로운",
        "전체",
        "단체",
        "반",
        "시",
        "분",
    ]
)

_X_GROUP = re.compile(rf"([가-힣A-Za-z0-9]+?){_S}*그룹")


def missing_group(groups: list[dict], text: str) -> str | None:
    """말에서 'X 그룹'의 X가 가입한 그룹(정확히 · 이름 앞부분)이 아니면 X — 없는 그룹을 말함. 그런 말이 없으면 None"""
    # '모바일 앱팀' · '403팀'처럼 띄어쓰기나 숫자가 있는 가입 그룹을 먼저 확인
    if len(_read_groups(groups, text)["named"]) > 0:
        return None
    for m in _X_GROUP.finditer(_INVISIBLE.sub("", text)):
        w = m[1]
        # "내일 3시 그룹 회의" / "10시 반 그룹"의 시각 표현은 그룹명이 아님
        if w in _NOT_GROUP_NAME or w in _COMMON_WORDS or re.search(r"\A[0-9]+(?:시|분)\Z", w):
            continue
        if len(_read_groups(groups, w)["named"]) > 0 or len(_partial_groups(groups, w)) > 0:
            continue
        return w
    return None


def strip_group_name(title: str, name: str) -> str:
    """일정 제목에 섞인 없는 그룹 이름을 뺌 — '가족 그룹 약속' · '가족 약속' → '약속'"""
    # 원본처럼 이름을 정규식에 그대로 넣음 (이름의 특수 문자는 정규식 문법으로 읽힘)
    t = js.js_trim(re.sub(f"{name}{_S}*그룹{_S}*", "", title))
    return js.js_trim(t[len(name) :]) if t.startswith(f"{name} ") else t


_WORD_SPLIT = re.compile(f"[{js.JS_WS},.!?·~]+")


def _partial_groups(groups: list[dict], text: str) -> list[dict]:
    """이름을 정확히 말하지 않았을 때의 후보 — 말의 낱말(조사를 떼고 2글자 이상, 숫자 · 흔한 말 제외)이 그룹 이름 앞부분과 같고,
    그 낱말이 이름 핵심의 절반 이상일 때만. 부분 일치는 후보를 찾는 데만 씀 — 이걸로 그룹을 확정하지 않음"""
    words = [
        w
        for w in (_PARTICLE.sub("", _squash(w), count=1) for w in _WORD_SPLIT.split(text))
        if len(w) >= 2 and not re.search(r"[0-9]", w) and w not in _COMMON_WORDS
    ]
    out: list[dict] = []
    for g in groups:
        name = _squash(g["name"])
        core = _GROUP_TAIL.sub("", name, count=1) or name
        if any(core.startswith(w) and len(w) * 2 >= len(core) for w in words):
            out.append(g)
    return out


def group_of(groups: list[dict] | None, text: str) -> dict | None:
    """새 일정의 그룹 선택(CardGroup) — 말 · 제목에 가입한 그룹 이름(일부)이나 '그룹'이 나올 때만 (없으면 None = 개인 일정).
    '개인' → PERSONAL · 이름을 정확히 말하고 '그룹'이라고 함, 또는 이름 없이 '그룹'인데 가입 그룹이 하나 → GROUP · 그 밖 → ASK.
    가입한 그룹 밖에서 고르거나 새 그룹을 만들지 않음"""
    if groups is None:
        return None
    read = _read_groups(groups, text)
    named, rest = read["named"], read["rest"]
    partial = _partial_groups(groups, text) if len(named) == 0 else []
    # 가입하지 않은 그룹 이름('가족 그룹') — 다른 그룹이나 개인 일정으로 정하지 않고 묻기만 ('개인'이라고 같이 말했으면 개인)
    missing = missing_group(groups, text) if len(named) == 0 and len(partial) == 0 else None
    if missing is not None:
        choice = "PERSONAL" if _PERSONAL_RE.search(rest) else "ASK"
        return {"choice": choice, "id": None, "candidates": [], "missing": missing}
    if len(groups) == 0:
        return None
    said_group = "그룹" in rest
    if len(named) == 0 and len(partial) == 0 and not said_group:
        return None
    candidates = named if len(named) > 0 else partial if len(partial) > 0 else groups
    if _PERSONAL_RE.search(rest):
        return {"choice": "PERSONAL", "id": None, "candidates": candidates}
    if said_group and len(candidates) == 1 and len(partial) == 0:
        return {"choice": "GROUP", "id": candidates[0]["id"], "candidates": candidates}
    return {"choice": "ASK", "id": None, "candidates": candidates}


def group_answer(g: dict, text: str) -> dict | None:
    """그룹 질문(ASK)에 대한 사용자 답 — 후보 이름 하나 · '개인' · (후보가 하나면) '그룹'. 둘 다 말했거나 못 알아들으면 None"""
    rest = _read_groups(g["candidates"], text)["rest"]
    # 이름 뒤에 고르는 말이 붙어야 답. 이미 물은 후보 안에서 고르는 답이라 이름 핵심('캡스톤팀' → '캡스톤')으로 답해도 받음
    said = _squash(text)

    def keys(c: dict) -> list[str]:
        name = _squash(c["name"])
        core = _GROUP_TAIL.sub("", name, count=1)
        return [name, core] if len(core) >= 2 else [name]

    named = [
        c
        for c in g["candidates"]
        if any(any(k + x in said for x in ("그룹", "으로", "로", "일정")) for k in keys(c))
    ]
    personal = _PERSONAL_RE.search(rest) is not None
    if personal and len(named) == 0:
        return {**g, "choice": "PERSONAL", "id": None}
    if personal:
        return None
    if len(named) == 1:
        pick = named[0]
    elif len(named) == 0 and "그룹" in rest and len(g["candidates"]) == 1:
        pick = g["candidates"][0]
    else:
        pick = None
    return None if pick is None else {**g, "choice": "GROUP", "id": pick["id"]}


def _group_name(g: dict) -> str:
    hit = next((x for x in g["candidates"] if x["id"] == g["id"]), None)
    name = None if hit is None else hit.get("name")
    return "" if name is None else name


def _josa(word: str, with_final: str, without: str) -> str:
    """받침에 맞는 조사 — '약속'을 · '회의'를"""
    t = js.js_trim(word)
    code = ord(t[-1]) - 0xAC00 if t else -1
    return with_final if 0 <= code <= 11171 and code % 28 != 0 else without


def group_say(c: dict) -> str | None:
    """그룹 질문을 사용자에게 할 말 (T1이 물음을 안 냈을 때 서버가 그대로 씀)"""
    group = c.get("group")
    if group is None or group["choice"] != "ASK" or c["draft"] is None:
        return None
    t = c["draft"]["title"]
    names = [g["name"] for g in group["candidates"]]
    if len(names) == 0:
        missing = group.get("missing")
        return f"{'' if missing is None else missing} 그룹을 찾을 수 없어요. 그룹을 만들거나 '{t}'{_josa(t, '을', '를')} 개인 일정으로 등록할까요?"
    if len(names) == 1:
        return f"'{t}'{_josa(t, '을', '를')} {names[0]} 그룹 일정으로 등록할까요, 개인 일정으로 등록할까요?"
    return f"'{t}'{_josa(t, '은', '는')} {', '.join(names)} 중 어느 그룹 일정인가요, 아니면 개인 일정인가요?"


def _ask(ev: dict, line: str, say: str | None) -> None:
    """되물을 것 줄과 사용자에게 할 말을 같이 넣음 (같은 줄은 한 번)"""
    if line not in ev["clarify"]:
        ev["clarify"].append(line)
    if say is not None:
        ev["say"] = {**(ev.get("say") or {}), line: say}


def group_question(c: dict) -> str | None:
    """그룹 질문 (서버 문구) — 그룹 · 개인 일정을 아직 안 고른(ASK) 새 일정 카드. T1이 이 줄로 묻고, 답 전엔 저장을 권하지 않음"""
    group = c.get("group")
    if group is None or group["choice"] != "ASK" or c["draft"] is None:
        return None
    names = [g["name"] for g in group["candidates"]]
    title = _s(c["draft"]["title"])
    if len(names) == 0:
        missing = group.get("missing")
        return f"{GROUP_ASK_HEAD} '{'' if missing is None else missing}' 그룹을 찾을 수 없음(가입한 그룹이 아님) — 그룹을 먼저 만들지, '{title}'을 개인 일정으로 등록할지 (AI는 그룹을 만들지 않음 · 다른 그룹으로 정하지 않음 · 카드의 개인 일정 칩으로 골라도 됨)"
    # '그룹 선택'으로 시작 — 장소 고르기 줄과 섞이지 않게 (이 줄에는 '장소'라는 말을 쓰지 않음)
    if len(names) == 1:
        return f"{GROUP_ASK_HEAD} 가입한 '{names[0]}' 그룹이 있음 — '{title}'을 {names[0]} 그룹 일정으로 등록할지, 개인 일정으로 등록할지 (카드의 그룹 · 개인 일정 칩으로 골라도 됨)"
    return f"{GROUP_ASK_HEAD} 가입한 그룹 중 '{title}'이 어느 그룹({' · '.join(names)}) 일정인지 먼저 고르기 — 그룹 일정이 아니면 개인 일정 (카드의 그룹 · 개인 일정 칩으로 골라도 됨)"


def place_ask_line(title: str) -> str:
    """장소 고르기 줄 — 장소를 정해야 하는(NEEDS_PLACE) 새 일정 카드만 냄"""
    return f"'{_s(title)}' 장소 (카드의 {PLACE_PICK})"


def place_say_of(s: dict, j: int) -> str | None:
    """이번 말(j)에 장소 고르기 줄이 남은 카드마다 왜 못 정했는지 + 고르라는 서버 문장 — 없으면 None"""
    e = event_at(s["events"], j)
    says: list[str] = []
    for c in s["cards"]:
        if (
            c["status"] != "NEEDS_PLACE"
            or c["draft"] is None
            or e is None
            or place_ask_line(c["draft"]["title"]) not in e["clarify"]
        ):
            continue
        title = c["draft"]["title"]
        place = c["draft"].get("place")
        heard = "" if place is None else js.js_trim(place)
        what = f"'{heard}'{_josa(heard, '이', '가')}" if heard else f"'{title}' 장소가"
        says.append(
            f"{what} 정확히 어디인지 확인하기 어려워요. 카드의 '장소 고르기'를 눌러 {title} 장소를 직접 선택해 주세요."
        )
    return None if len(says) == 0 else " ".join(says)


def _card_title(c: dict) -> str:
    """c.draft?.title ?? c.edit?.before?.title ?? c.summary"""
    title = (c.get("draft") or {}).get("title")
    if title is None:
        title = (_edit_of(c).get("before") or {}).get("title")
    return c["summary"] if title is None else title


def _card_ask_lines(c: dict) -> list[str]:
    """카드가 낸 되물을 것 줄 — 저장 · 거절한 카드의 질문을 다시 쓰지 않게 지울 때"""
    title = _card_title(c)
    group = (
        group_question({**c, "group": {**c["group"], "choice": "ASK"}})
        if c.get("group") is not None
        else None
    )
    lines = [
        group,
        place_ask_line(title),
        f"'{title}' 알람 계산",
        c.get("error"),
        wake_question(c),
        f"'{title}' 날 몇 시에 일어날지 (정확한 시각)",
    ]
    return [line for line in lines if isinstance(line, str) and line != ""]


def _forget_lines(s: dict, lines: list[str | None]) -> None:
    """지난 처리 결과의 되물을 것에서 풀린 줄을 지움 — 남겨 두면 T1이 이미 끝난 질문 · 안내를 되풀이함"""
    gone = {line for line in lines if line is not None}
    if not gone:
        return
    for e in s["events"]:
        e["clarify"] = [line for line in e["clarify"] if line not in gone]


def _group_saved_text(c: dict) -> str | None:
    """저장 안내에 붙일 그룹 결과 — 그룹 말이 있던 카드만"""
    choice = (c.get("group") or {}).get("choice")
    if choice == "GROUP":
        return f"{_group_name(c['group'])} 그룹 일정으로 저장 (알람은 내 것만)"
    if choice == "PERSONAL":
        return "개인 일정으로 저장"
    return None


def server_ask_of(s: dict, j: int) -> str | None:
    """이번 말(j)의 되물을 것 중 아직 남은 줄의 서버 문장 (첫 줄) — 없으면 None"""
    e = event_at(s["events"], j)
    if e is None:
        return None
    say = e.get("say") or {}
    line = next((x for x in e["clarify"] if x in say), None)
    return None if line is None else say[line]


def wake_question(c: dict) -> str | None:
    """기상 확인 질문 (서버 문구) — 할 일이 있는 새 일정 카드가 계산된 뒤 (T1 · Live가 이 줄로 물음)"""
    w = _wake_of(c["digest"])
    if "pre_task" not in c or c["draft"] is None or w is None:
        return None
    return f"'{c['draft']['title']}' 기상 알람이 {w['time']}으로 계산됨 — 나가기 전 할 일({c['pre_task']['title']})이 있다고 했으니 이 시각에 일어날지, 몇 시에 일어날지"


def wake_ask_of(s: dict, j: int) -> dict | None:
    """사용자 말 j 뒤 처리 결과에 기상 질문(wake_question)이 있으면 {spoken: 기상 시각(말 표기), sentence: 서버가 물을 문장}.
    T1이 이 질문 대신 선택 질문을 하면 turn이 이 문장으로 바꿈"""
    e = event_at(s["events"], j)
    clarify = [] if e is None else e["clarify"]
    for c in s["cards"]:
        q = wake_question(c) if (c.get("pre_task") or {}).get("wake") == "ASK" else None
        w = _wake_of(c["digest"])
        if q is None or w is None or q not in clarify:
            continue
        h, m = (js.js_number(p) for p in w["time"].split(":")[:2])
        spoken = spoken_time(h, m)
        return {
            "spoken": spoken,
            "sentence": f"{c['draft']['title']} 전에 할 일이 있으시군요. 추천 기상 시각은 {spoken}인데, 그대로 일어나실 건가요, 더 일찍 일어나실 건가요?",
        }
    return None


def asks_wake(reply: str, spoken: str) -> bool:
    """T1 답이 기상 확인을 제대로 물었는지 — 물음 문장 하나 안에 정확한 기상 시각(뒤에 다른 분이 붙지 않음)과 일어나는 말이 있고,
    출발 · 준비물을 묻지 않을 때만. 애매하면 False (서버 문장으로 보완)"""
    at = re.compile(rf"{spoken}(?!{_S}*[0-9]+분)")
    return any(
        is_question(s)
        and at.search(s) is not None
        and re.search(r"일어나|일어날|깨", s) is not None
        and re.search(r"출발|준비물|챙기|챙길|준비 시작", s) is None
        for s in split_sentences(reply)
    )


def _push_pending(ev: dict, c: dict, s: dict) -> None:
    """카드가 READY일 때 처리 결과에 '확인 필요' 줄을 (다시) 넣음 — 같은 c#은 한 줄로.
    나가기 전 할 일이 있고 기상 답을 아직 못 받았으면(ASK) 저장을 권하지 않고 기상 질문만"""
    # 그룹 · 개인 일정을 아직 안 골랐으면 저장을 권하지 않고 그 질문만 (답 전엔 저장 안 함)
    gq = group_question(c)
    if gq is not None:
        _ask(ev, gq, group_say(c))
        ev["pending"] = [p for p in ev["pending"] if p["id"] != c["id"]]
        return
    if (c.get("pre_task") or {}).get("wake") == "ASK":
        q = wake_question(c)
        if q is not None:
            if q not in ev["clarify"]:
                ev["clarify"].append(q)
            ev["pending"] = [p for p in ev["pending"] if p["id"] != c["id"]]
            return
        # 계산된 사슬에 기상 알람이 없음: 물을 기상 시각이 없으니 새 기상을 만들지 않고 그대로 진행
        if c["digest"] is not None:
            c["pre_task"] = {**c["pre_task"], "wake": "KEEP", "time": None}
    item = {"id": c["id"], "kind": _pending_kind_of(c["kind"]), "summary": pending_text(c, s)}
    at = next((i for i, p in enumerate(ev["pending"]) if p["id"] == c["id"]), -1)
    if at >= 0:
        ev["pending"][at] = item
    else:
        ev["pending"].append(item)


# ───────── 앱이 보낸 요약 검사 (설계 메모 5절 "앱이 보낸 요약도 믿지 않음") ─────────

# 근거 분 값 하나의 범위
BASIS_MAX_MINUTES = 600
# 기상 시각과 (약속 − 이동 − 준비 − 여유)가 이만큼(분)까지 어긋나도 반올림으로 보고 맞는 것으로 침
BASIS_TOLERANCE_MINUTES = 1


def check_basis(raw: Any, wake: dict | None, appt_at: dict | None) -> dict | None:
    """앱이 보낸 기상 알람 근거 검사 — 정수 · 0~600 · 기상 = 약속 − 이동 − 준비 − 여유 (±1분)일 때만 그 값, 아니면 None.
    서버가 값을 계산해 만들지 않음. None이면 근거 줄을 만들지 않아 AI는 "근거는 모른다"고 함"""
    if not isinstance(raw, dict) or wake is None or appt_at is None:
        return None

    def field(k: str) -> int | None:
        v = raw.get(k)
        if isinstance(v, bool) or not isinstance(v, int | float):
            return None
        if isinstance(v, float) and not v.is_integer():
            return None
        return int(v) if 0 <= v <= BASIS_MAX_MINUTES else None

    travel = field("travel_minutes")
    prepare = field("prepare_minutes")
    buffer = field("buffer_minutes")
    if travel is None or prepare is None or buffer is None:
        return None
    gap = _minutes_between(wake, appt_at)  # 기상 → 약속
    if abs(gap - (travel + prepare + buffer)) > BASIS_TOLERANCE_MINUTES:
        return None
    return {"travel_minutes": travel, "prepare_minutes": prepare, "buffer_minutes": buffer}


def basis_text(b: dict, wake: dict, appt_at: dict) -> str:
    """'근거 기상 07:20 = 약속 09:00 − 이동 41분 − …' — 처리 결과 알람 줄에 덧붙이는 근거 (검사를 통과한 값만)"""
    return f"근거 기상 {wake['time']} = 약속 {appt_at['time']} − 이동 {_s(b['travel_minutes'])}분 − 준비 {_s(b['prepare_minutes'])}분 − 여유 {_s(b['buffer_minutes'])}분"


# 약속이 없는 카드(ALARM_NEW 등)의 알람은 지금부터 이 시간(분) 안이어야 함 (리뷰 #261)
NO_APPT_MAX_AHEAD_MINUTES = 48 * 60


def _ok_level(v: Any) -> bool:
    return v is None or _is_num(v, 0) or _is_num(v, 1) or _is_num(v, 2)


def check_digest(d: dict | None, now: dict, appt_at: dict | None) -> str | None:
    """앱이 보낸 알람 요약이 받을 만한지 — 모양 · 종류 ∈ RING_KINDS · 시각이 지금 뒤 · 약속 앞 · 약속 24시간 안 · 강도 0~2.
    약속이 없으면 지금부터 48시간 상한. 받을 수 있으면 None, 아니면 이유 글. 예외를 던지지 않음"""
    if not isinstance(d, dict) or not isinstance(d.get("alarms"), list):
        return "계산 요약이 없음"
    if not _ok_level(d.get("level")):
        return "강도가 0~2 밖"
    for a in d["alarms"]:
        if not isinstance(a, dict):
            return "알람 요약 원소가 객체가 아님"
        if a.get("kind") not in RING_KINDS:
            return f"알람 종류 {_s(a.get('kind', _UNDEF))}는 울리는 알람이 아님"
        if not isinstance(a.get("enabled"), bool):
            return "켜짐 값이 이상함"
        if not _ok_level(a.get("level")):
            return "강도가 0~2 밖"
        try:
            at = iso_to_local(a.get("at"))
        except Exception:  # noqa: BLE001 — 원본 try/catch
            return "시각 형식이 이상함"
        if _minutes_between(now, at) <= 0:
            return "이미 지난 시각"
        if appt_at is not None:
            if _minutes_between(at, appt_at) <= 0:
                return "약속 뒤 시각"
            if _minutes_between(at, appt_at) > 24 * 60:
                return "약속 24시간 밖"
        elif _minutes_between(now, at) > NO_APPT_MAX_AHEAD_MINUTES:
            return "지금부터 48시간 밖"
    return None


def _check_against_card(c: dict, alarms: Any) -> str | None:
    """앱이 보낸 알람 시각이 카드가 요청한 시각(edit.times · edit.at)과 같은지 — 다르면 처리 결과로 쓰지 않음"""
    if not isinstance(alarms, list):
        return None

    def same(x: Any, y: Any) -> bool:
        try:
            a = iso_to_local(x)
            b = iso_to_local(y)
        except Exception:  # noqa: BLE001 — 원본 try/catch
            return False
        return a["date"] == b["date"] and a["time"] == b["time"]

    edit = _edit_of(c)
    if c["kind"] == "ALARM_NEW" and "at" in edit:
        for a in alarms:
            if not isinstance(a, dict):
                continue
            if a.get("kind") != "WAKE":
                return "요청과 다른 알람 종류"
            if not same(a.get("at"), edit["at"]):
                return "요청한 시각과 다름"
    if c["kind"] == "ALARM_EDIT" and "times" in edit:
        for a in alarms:
            if not isinstance(a, dict):
                continue
            kind = a.get("kind")
            if isinstance(kind, str) and kind in edit["times"] and not same(a.get("at"), edit["times"][kind]):
                return "요청한 시각과 다름"
    return None


# 순수 함수가 받은 입력 모양이 이상할 때는 던지지 않고 {ok: False, reason}(Rejected)을 돌려줌 (voice-turn이 VALIDATION_FAILED로 바꿈)


def _results_shape_problem(results: Any) -> str | None:
    if not isinstance(results, dict):
        return "results가 객체가 아님"
    for k in ("cards", "fixes"):
        if k not in results:
            continue
        v = results[k]
        if not isinstance(v, list):
            return f"results.{k}가 배열이 아님"
        for i, e in enumerate(v):
            if not isinstance(e, dict) or not isinstance(e.get("id"), str):
                return f"results.{k}[{i}]가 id 있는 객체가 아님"
    return None


def _action_shape_problem(action: Any) -> str | None:
    if not isinstance(action, dict) or not isinstance(action.get("id"), str):
        return "card_action이 id 있는 객체가 아님"
    if action.get("action") not in ("SAVED", "REJECTED", "GROUP"):
        return "card_action.action이 SAVED · REJECTED · GROUP이 아님"
    if action.get("group_id") is not None and not isinstance(action["group_id"], str):
        return "card_action.group_id가 글자가 아님"
    if "alarms" in action and not isinstance(action["alarms"], list):
        return "card_action.alarms가 배열이 아님"
    return None


# 앱이 준 오류 문구 — 한 줄, 80자까지 (DB · 네트워크 원문이 그대로 화면에 가지 않게)
APP_ERROR_MAX_CHARS = 80
_LINE_BREAKS = re.compile(r"[\r\n\v\f\u0085\u2028\u2029]+")


def _clean_app_error(v: Any) -> str | None:
    if not isinstance(v, str):
        return None
    t = js.js_trim(_SPACES.sub(" ", _LINE_BREAKS.sub(" ", v)))
    return None if t == "" else t[:APP_ERROR_MAX_CHARS]


# ───────── 빠른 추출 처리 ─────────
# FastResult {state, event(이번 사용자 말 뒤 처리 결과 — 앱 일이 있으면 아직 반쪽), cards(만들었거나 바뀐 카드 + 앱이 계산할 카드),
#   fixes(앱이 반영할 기록 정정), tasks(True면 next = APP_TASKS), deferred(위기 턴이라 앱 일을 다음 턴으로 미룸)}


def _to_fix(f: dict) -> dict:
    return {k: f[k] for k in ("id", "fact", "kind", "participant_id", "action", "to")}


def _or_q(v: Any) -> str:
    """`${v ?? "?"}`"""
    return "?" if v is None else _s(v)


def _or_blank(v: Any) -> str:
    """`${v ?? ""}`"""
    return "" if v is None else _s(v)


def _is_time(v: Any) -> bool:
    return isinstance(v, str) and _TIME_RE.search(v) is not None


def _after_of(a: dict) -> float:
    """Math.round(a.after) — 칸이 없으면 NaN, null이면 0"""
    v = a.get("after", math.nan)
    return js.js_round(0 if v is None else v)


def _cmp_number(d: float) -> int:
    """JS 정렬 비교 값 (NaN은 0)"""
    return 1 if d > 0 else -1 if d < 0 else 0


def _cmp_wake(x: dict, y: dict) -> int:
    """기상 알람 순서 — 날짜 · 시각 · 별칭 번호"""
    return (
        _cmp_number(_day_number(x["date"]) - _day_number(y["date"]))
        or _cmp_number(to_minutes(x["time"]) - to_minutes(y["time"]))
        or _cmp_ref(x["ref"], y["ref"])
    )


def _set_card(summary: str, edit: dict):
    """upsert_card에 넘기는 채움 함수 — 알람 · 약속 변경 카드 (draft 없음)"""

    def fill(card: dict) -> None:
        card["summary"] = summary
        card["draft"] = None
        card["edit"] = edit

    return fill


_APPT_FIELDS = ("date", "time", "place", "importance", "transport", "repeat")
_CHANGE_FIELDS = ("date", "time", "place", "importance", "transport")


def apply_fast(state: dict, fast: dict, ctx: dict, after_turn: int, user_text: str | None = None) -> dict:
    """T2F 추출(현재 상태) 하나를 처리함. state는 바꾸지 않고 새 state를 돌려줌.
    event에는 이번에 새로 생긴 것 · 바뀐 것만 담김. 같은 항목은 한 번만 처리하고 c# 번호는 턴이 지나도 그대로.
    after_turn = 몇 번째 사용자 말인지(1부터). user_text = 이번 사용자 말 — 주면 고칠 대상 찾기(intent_of · mentioned_appts)를 켬."""
    s: dict = copy.deepcopy(state)
    # T2F 결과는 다음 턴 · 시험에서 재사용될 수 있으므로 입력 객체를 변경하지 않음
    extract = expand_fast(copy.deepcopy(fast))
    intent = None if user_text is None else intent_of(user_text)
    # 말에 나온 일정 (최신 말이 앞 대화 · 추출의 약속 번호보다 우선)
    hits = None if intent is None else mentioned_appts(s["appointments"], intent["text"])
    ev = _new_event(after_turn)
    # 이번 말이 알람 상대 변경("준비 알람 10분 당겨줘" · 이어서 "5분 더") — 일정 시각 · 준비시간 변경으로 처리하지 않음
    alarm_shift_turn = bool(
        intent is not None
        and shift_said(intent["text"])
        and (
            intent["alarm"]
            or intent["typeNamed"]
            or any((c.get("shift") or 0) != 0 for c in extract["alarm_changes"])
        )
    )
    seen0 = {**s["seen"]}  # 이번 말 전 처리 기록 — 거절한 일정을 다시 청했는지 볼 때
    # 새로 가입한 그룹은 현재 턴의 ctx.groups에 반영됨.
    # 이전 카드의 "없는 그룹" 판정과 seen 중복 기록 때문에 동일한 요청을 영원히 막지 않게 함.
    mentioned_group = None if user_text is None else group_of(ctx.get("groups"), user_text)
    missing_now = None if mentioned_group is None else mentioned_group.get("missing")
    known_named = None
    if user_text is not None:
        known_named = next(
            (g for g in ctx.get("groups") or [] if f"{_squash(g['name'])}그룹" in _squash(user_text)), None
        )

    def names_known(c: dict) -> bool:
        group = c.get("group") or {}
        return (
            "missing" in group
            and known_named is not None
            and _squash(known_named["name"]) == _squash(group["missing"])
        )

    latest_missing = next(
        (
            c
            for c in reversed(s["cards"])
            if c["kind"] == "APPT_NEW"
            and c["status"] == "REJECTED"
            and c["draft"] is not None
            and names_known(c)
        ),
        None,
    )
    # 아직 열려 있는 카드도 그룹 탭에서 새로 만든 그룹을 적용할 수 있도록 같은 카드를 재사용
    open_missing = next(
        (
            c
            for c in reversed(s["cards"])
            if c["kind"] == "APPT_NEW"
            and c["status"] in _OPEN_STATUS
            and c["draft"] is not None
            and (c.get("group") or {}).get("choice") == "ASK"
            and names_known(c)
        ),
        None,
    )
    for x in extract["appointments"]:
        if x["ref"] is not None:
            continue
        if (
            open_missing is not None
            and open_missing["draft"]
            and known_named is not None
            and x["date"] == open_missing["draft"]["date"]
            and x["time"] == open_missing["draft"]["time"]
            and _squash(x["title"]).startswith(f"{_squash(known_named['name'])}그룹")
        ):
            x["title"] = open_missing["draft"]["title"]
            continue
        original = x["title"]
        when_key = f"{_or_q(x['date'])}|{_or_q(x['time'])}"
        old_key = f"appt:{norm_title(original)}|{when_key}"
        remembered_key = f"group-missing-title:{norm_title(original)}|{when_key}"
        final_title_key = f"group-missing-final:{norm_title(original)}|{when_key}"
        latest_draft = None if latest_missing is None else latest_missing["draft"]
        same_retry = (
            latest_draft is not None
            and latest_draft["date"] == x["date"]
            and latest_draft["time"] == x["time"]
        )
        # T2F는 앞 대화까지 다시 뽑음. 이미 처리한 과거 일정은 이번 말의 재요청이 아니면 손대지 않음
        if old_key in seen0 and not same_retry:
            continue
        name = s["seen"].get(remembered_key)
        if name is None:
            name = missing_now
        if name is None and known_named is not None:
            name = known_named["name"]
        if name is None:
            continue
        prefix = f"{_squash(name)}그룹"
        explicit = _squash(original).startswith(prefix)
        cleaned = strip_group_name(_INVISIBLE.sub("", original), name)
        # T2F가 "가족 그룹 약속" 대신 "가족 약속"으로 뽑아도 사용자 말에 '약속'이 있으면 정상 제목으로 바꿈.
        # 하지만 지난 대화에서 나온 '가족 여행'처럼 전혀 다른 제목은 손대지 않음.
        implied = bool(
            cleaned != original
            and cleaned != ""
            and user_text is not None
            and _squash(cleaned) in _squash(user_text)
            and (
                missing_now is not None
                or (same_retry and latest_draft is not None and near_title(latest_draft["title"], cleaned))
            )
        )
        if not explicit and not implied:
            continue
        # 가입한 정상 그룹의 이름 뒤에 제목이 붙은 경우는 기존 제목을 유지.
        # 그룹 이름만 제목이 됐거나, 과거 '없는 그룹'을 같은 일정으로 다시 청한 경우만 정정.
        if (
            missing_now is None
            and not same_retry
            and _squash(original) != prefix
            and remembered_key not in s["seen"]
        ):
            continue
        # 최초 요청에서 정한 제목을 다음 턴에도 재사용
        title = cleaned or s["seen"].get(final_title_key)
        if not title:
            if user_text is not None and "약속" in _squash(user_text):
                title = "약속"
            else:
                title = "" if missing_now is not None or remembered_key in s["seen"] else original
        if title == original:
            continue
        x["title"] = title
        # 변경 전 T2F 제목과 날짜·시각으로만 기억해 무관한 일정에 전파하지 않음. 제목을 몰라 빈 값으로 처리했어도 원문을 기억
        s["seen"][remembered_key] = name
        if title != "":
            s["seen"][final_title_key] = title
        if (
            same_retry
            and title != ""
            and latest_draft is not None
            and near_title(latest_draft["title"], title)
        ):
            s["seen"].pop(f"appt:{norm_title(title)}|{when_key}", None)
    touched: set[str] = set()
    if open_missing is not None and known_named is not None:
        _forget_lines(s, [group_question(open_missing)])  # 이미 풀린 '없는 그룹' 질문을 다시 꺼내지 않음
        open_missing["group"] = {"choice": "GROUP", "id": known_named["id"], "candidates": [known_named]}
        touched.add(open_missing["id"])
        if open_missing["status"] == "READY":
            _push_pending(ev, open_missing, s)
    now = iso_to_local(ctx["session"]["now"])

    def is_past(at: dict) -> bool:
        return _minutes_between(now, at) < 0

    # ── 공통 도우미 ──
    def once(key: str, sig: Any) -> bool:
        if s["seen"].get(key, _UNDEF) == sig:
            return False
        s["seen"][key] = sig
        return True

    def reject(target: str, reason: str) -> None:
        ev["rejected"].append({"target": target, "reason": reason})

    def pending_id_by_key(key: str) -> str | None:
        return next((i for i, e in s["pending"].items() if e["key"] == key), None)

    def card_by_id(id_: str) -> dict | None:
        return next((c for c in s["cards"] if c["id"] == id_), None)

    def drop_pending(key: str, id_: str | None = None) -> None:
        """열린 카드를 거절 상태로 (말로 "저장하지 마" · 되돌림) — 되돌릴 게 없는 쪽이라 말로도 됨(설계 판단)"""
        pid = pending_id_by_key(key) if id_ is None else id_
        if pid is None:
            return
        s["pending"].pop(pid, None)
        c = card_by_id(pid)
        if c is not None and c["status"] in _OPEN_STATUS:
            c["status"] = "REJECTED"
            c["highlight"] = False
            touched.add(pid)

    def appt_by_ref(ref: str | None) -> dict | None:
        return next((a for a in s["appointments"] if a["ref"] == ref), None)

    def appt_date_of(ref: str | None) -> str | None:
        a = None if ref is None else appt_by_ref(ref)
        return None if a is None else a.get("date")

    def upsert_card(entry: dict, kind: str, fill, save: Any, reuse_id: str | None = None) -> dict:
        """열린 카드를 만들거나 이어 씀 (같은 키 · 지정한 c#). 재료가 바뀌면 다시 계산(NEEDS_ESTIMATE), 안 바뀌면 상태 유지.
        말 "응"(CONFIRMED)은 highlight만 켜고, 이미 READY인 카드면 같은 c# '확인 필요' 줄을 이번 말 뒤에 다시 냄."""
        pid = pending_id_by_key(entry["key"]) if reuse_id is None else reuse_id
        if pid is None:
            s["pendingSeq"] += 1
            pid = f"c{s['pendingSeq']}"
        c = card_by_id(pid)
        is_new = c is None
        if c is None:
            c = {**_empty_card(pid, kind), "at": ctx["session"]["now"], "turn": after_turn}
            s["cards"].append(c)
        before = js.js_json([c["draft"], c["edit"], c["summary"]])
        c["kind"] = kind
        fill(c)
        c["first_of_day"] = _is_first_of_day(s, c) if kind == "APPT_NEW" else False
        c["highlight"] = save == "CONFIRMED"
        changed = (
            is_new
            or before != js.js_json([c["draft"], c["edit"], c["summary"]])
            or c["status"] not in _OPEN_STATUS
        )
        if changed:
            c["status"] = "NEEDS_ESTIMATE" if _needs_estimate(c) else "READY"
            c["digest"] = None
            c["error"] = None
        s["pending"][pid] = entry
        touched.add(pid)
        if c["status"] == "READY":
            _push_pending(ev, c, s)
        return c

    # ── 약속 ──
    def appt_key(x: dict) -> str:
        if x["ref"]:
            return f"appt:ref:{x['ref']}"
        return f"appt:{norm_title(x['title'])}|{_or_q(x['date'])}|{_or_q(x['time'])}"

    present_keys = {appt_key(x) for x in extract["appointments"]}

    # 되물을 것 — T2 unclear 원문(내부 메모)은 넘기지 않고 빈 칸으로 서버 문구를 만듦
    def appt_say(x: dict) -> str:
        """되물을 것을 사용자에게 할 말"""
        if norm_title(x["title"]) == "":
            return "어떤 일정인지 이름을 알려 주시겠어요?"
        if x["date"] is None and x["time"] is None:
            miss = "날짜와 시각을"
        else:
            miss = "날짜를" if x["date"] is None else "시각을"
        return f"'{x['title']}' 일정의 {miss} 알려 주시겠어요?"

    def missing_fields(x: dict) -> str:
        miss = ["날짜" if x["date"] is None else None, "시각" if x["time"] is None else None]
        return "·".join(v for v in miss if v is not None)

    def clarify_appt(x: dict) -> str:
        if norm_title(x["title"]) == "":
            day = f"{date_ko(x['date'])} " if x["date"] else ""
            at = f"{x['time']} " if x["time"] else ""
            return f"{day}{at}일정의 이름"
        place = " · 장소" if x["place"] is None else ""
        return f"'{x['title']}'의 정확한 {missing_fields(x)}{place}"

    def change_appt(x: dict, key: str, target_ref: str, reuse_id: str | None = None) -> None:
        """기존 약속(target_ref)을 x 값으로 고치는 카드(APPT_OPEN) — [변경하기]면 앱이 그 약속을 고치고 알람을 다시 맞춤"""
        cur = appt_by_ref(target_ref)
        if cur is None:
            reject(f"{x['title']} ({target_ref})", "NOT_FOUND")
            return
        # 바뀐 날짜 · 시각을 모름(null + 모호 메모) — 옛 값으로 채우지 않고 빈 칸을 되물음
        if x["unclear"] is not None and (x["date"] is None or x["time"] is None):
            name = cur["title"] if norm_title(x["title"]) == "" else x["title"]
            ev["clarify"].append(f"'{name}'의 바뀐 {missing_fields(x)}")
            return
        nxt = dict(cur)
        for f in _APPT_FIELDS:
            if x.get(f) is not None:
                nxt[f] = x[f]
        if x.get("importance") is not None:
            nxt["importance_confirmed"] = True

        def differs(f: str) -> bool:
            return nxt.get(f, _UNDEF) != cur.get(f, _UNDEF)

        if not any(differs(f) for f in _APPT_FIELDS):
            # 바뀌는 칸이 없음 — 모호 메모가 붙어 있어도 되물을 일정 변경이 아님
            drop_pending(key, reuse_id)
            # 원래 값으로 되돌림 — 이번 추출에서 사라진 이 약속의 '변경' 카드도 거둠 (옛 값 · 새 값이 같이 오면 남김)
            for pid in list(s["pending"]):
                e = s["pending"][pid]
                if (
                    e["kind"] == "APPOINTMENT"
                    and e["target_ref"] == target_ref
                    and e["key"] not in present_keys
                ):
                    drop_pending(e["key"], pid)
                    s["seen"].pop(e["key"], None)  # 같은 변경(B)이 나중에 다시 오면 새로 처리 (A → B → A → B)
            return
        time_moved = differs("date") or differs("time")
        if time_moved and is_past(nxt):
            drop_pending(key, reuse_id)
            if x["save"] != "DECLINED":
                reject(appointment_summary(nxt), "PAST_TIME")
            return
        if x["save"] == "DECLINED":
            drop_pending(key, reuse_id)
            return
        # 요약에 안 보이는 칸이 바뀌면 덧붙임 (중요도만 바꾸는 확인이 빈 말이 되지 않게)
        extra: list[str] = []
        if differs("importance") and nxt.get("importance") is not None:
            extra.append(f"중요도 {IMPORTANCE_LABEL.get(nxt['importance'], 'undefined')}")
        if differs("repeat"):
            extra.append("매주" if nxt.get("repeat") == "WEEKLY" else "이번만")
        # 지금 일정 → 바뀌는 칸만 ("10/9(금) 10:00 캡스톤 발표 · 강남역 → 10/9(금) 11:00")
        moved: list[str] = []
        if time_moved:
            moved.append(f"{date_ko(nxt['date'])} {nxt['time']}")
        if differs("place"):
            moved.append(f"장소 {'미정' if nxt.get('place') is None else nxt['place']}")
        if differs("transport"):
            moved.append("이동 방법 바꿈")
        moved.extend(extra)
        if "group" not in cur:
            group = ""
        else:
            group = " (그룹)" if cur["group"] == "" else f" (그룹 {_s(cur['group'])})"
        line = f"{appointment_summary(cur)}{group} → {' · '.join(moved)}"
        changes: dict = {}
        before: dict = {"title": cur["title"]}
        for f in _CHANGE_FIELDS:
            if not differs(f):
                continue
            changes[f] = nxt[f]
            if f in cur:
                before[f] = cur[f]
        edit = {"appointment_id": cur["ref"], "changes": changes, "before": before}
        upsert_card(
            {
                "kind": "APPOINTMENT",
                "key": key,
                "item": x,
                "summary": f"변경: {line}",
                "target_ref": cur["ref"],
            },
            "APPT_OPEN",
            _set_card(f"변경: {line}", edit),
            x["save"],
            reuse_id,
        )

    def new_appt(x: dict, key: str, reuse_id: str | None = None) -> None:
        """새 약속 카드(APPT_NEW) — 앱이 계산하고 [저장]으로 만듦"""
        nonlocal made_new
        if x["save"] == "DECLINED":
            drop_pending(key, reuse_id)
            return
        # 이번 요청에서 새 일정 카드는 하나만 — 날짜 · 시각이 가장 이른 일정 (2026-11-19 팀 결정). 이어 쓰는 카드(같은 c#)는 그대로.
        #   나머지는 이번에 만들지 않고 알림 — 사용자가 그 일정을 저장해 달라고(CONFIRMED) 하기 전엔 만들지 않음
        if reuse_id is None and pending_id_by_key(key) is None:
            if key in tie_keys:
                names = " · ".join(
                    f"'{y['title']}'" for y in extract["appointments"] if appt_key(y) in tie_keys
                )
                line = f"같은 시각({date_ko(x['date'])} {x['time']})의 일정 {names} 중 어느 일정부터 등록할지"
                if line not in ev["clarify"]:
                    ev["clarify"].append(line)
                return
            if made_new is not None:
                ev["conflicts"] = [
                    *(ev.get("conflicts") or []),
                    f"우선 {date_ko(made_new['date'])} {made_new['time']} '{made_new['title']}' 일정부터 등록 — {date_ko(x['date'])} {x['time']} '{x['title']}'은 이번에 만들지 않음",
                ]
                return
            made_new = x
        summary = appointment_summary(x)

        def fill(c: dict) -> None:
            c["summary"] = summary
            old_items = (c.get("draft") or {}).get("items")
            c["draft"] = {
                "title": x["title"],
                "date": x["date"],
                "time": x["time"],
                "place": x.get("place"),
                "importance": keyword_importance(x["title"])
                if x.get("importance") is None
                else x["importance"],
                "transport": x.get("transport"),
                "repeat": [weekday_of(x["date"])] if x.get("repeat") == "WEEKLY" else [],
                "items": [] if old_items is None else old_items,
                "alarms": {"WAKE": True, "PREPARE": True, "DEPARTURE": True},
            }
            # 앞서 붙은 준비시간 가감(prepare_delta)은 새 약속 재료가 바뀌어도 유지
            edit = _edit_of(c)
            c["edit"] = {"prepare_delta": edit["prepare_delta"]} if "prepare_delta" in edit else None
            # 그룹 선택은 카드를 처음 만든 말 · 제목으로 한 번만 — 재료가 바뀌어도 고른 값 유지
            if "group" not in c:
                # 날짜 없는 그룹 요청의 제목이 '약속' → '점심 약속'으로 구체화되어도 같은 요청의 그룹 후보를 이어받되, 다른 일정으로 흘리지 않음
                normalized = norm_title(x["title"])

                def carries(k: str) -> bool:
                    if not k.startswith("group-text:"):
                        return False
                    prior = k[len("group-text:") :]
                    prior_time = s["seen"].get(f"group-time:{prior}")
                    return (
                        js.js_length(prior) >= 2
                        and (prior_time is None or prior_time == x["time"])
                        and (normalized == prior or prior in normalized or normalized in prior)
                    )

                carried = next(((k, v) for k, v in s["seen"].items() if carries(k)), None)
                said = "" if user_text is None else user_text
                carried_text = "" if carried is None else carried[1]
                g = group_of(ctx.get("groups"), f"{said} {carried_text} {x['title']}")
                if g is not None:
                    c["group"] = g
                if carried is not None:
                    prior_title = carried[0][len("group-text:") :]
                    # 카드가 없는 시점의 오래된 질문은 이제 새 제목의 카드가 대신함
                    _forget_lines(
                        s,
                        [
                            line
                            for e in s["events"]
                            for line in e["clarify"]
                            if line.startswith(GROUP_ASK_HEAD) and f"'{prior_title}'" in line
                        ],
                    )
                    s["seen"].pop(carried[0], None)
                    s["seen"].pop(f"group-time:{prior_title}", None)

        card = upsert_card(
            {"kind": "APPOINTMENT", "key": key, "item": x, "summary": summary, "target_ref": None},
            "APPT_NEW",
            fill,
            x["save"],
            reuse_id,
        )
        # 계산(장소)을 기다리는 카드라도 그룹 질문은 바로
        gq = group_question(card)
        if gq is not None:
            _ask(ev, gq, group_say(card))

    def handle_new_appt(x: dict, key: str) -> None:
        # 이름 · 날짜 · 시각이 비면 되묻기 (모호 메모만 있고 다 채워진 일정은 아래에서 카드로)
        if norm_title(x["title"]) == "" or x["date"] is None or x["time"] is None:
            # 그룹을 말했으면(없는 그룹 포함) 카드가 생길 때 쓰려고 이 말을 기억하고, 부족한 정보와 같이 그룹도 알림 — 카드는 만들지 않음
            said = "" if user_text is None else user_text
            g = group_of(ctx.get("groups"), f"{said} {x['title']}")
            note = ""
            if g is not None and user_text is not None:
                title = "이 일정" if norm_title(x["title"]) == "" else x["title"]
                if norm_title(x["title"]) != "":
                    s["seen"][f"group-text:{norm_title(x['title'])}"] = user_text
                    s["seen"][f"group-time:{norm_title(x['title'])}"] = "" if x["time"] is None else x["time"]
                names = [c["name"] for c in g["candidates"]]
                gq = group_question({"draft": {"title": title}, "group": g})
                if gq is not None:
                    _ask(ev, gq, None)
                if len(names) == 0:
                    missing = g.get("missing")
                    note = f"{'' if missing is None else missing} 그룹을 찾을 수 없어요. 그룹을 만들거나 개인 일정으로 등록할 수 있어요. "
                elif g["choice"] == "GROUP":
                    note = f"{names[0]} 그룹 일정으로 만들고, 카드에서 개인 일정으로 바꿀 수 있어요. "
                else:
                    note = f"가입한 그룹은 {', '.join(names)}{_josa(names[-1], '이에요', '예요')}. 일정이 정해지면 카드에서 그룹 일정인지 개인 일정인지 골라 주세요. "
            _ask(ev, clarify_appt(x), f"{note}{appt_say(x)}")
            return
        xx = {**x, "date": x["date"], "time": x["time"]}
        # 1) 이미 열린 같은 항목
        pid = pending_id_by_key(key)
        if pid is not None:
            e = s["pending"][pid]
            if e["target_ref"]:
                change_appt(x, key, e["target_ref"], pid)
            else:
                new_appt(xx, key, pid)
            return
        # 2) 이미 있는 약속과 제목 · 날짜 · 시각이 같음 → 그 약속의 장소 · 중요도 등 고침
        #    (지난 시각 검사보다 먼저 — 컨텍스트의 오늘 약속을 ref 없이 되풀이한 것은 거절할 일이 아님)
        same = next(
            (
                a
                for a in s["appointments"]
                if norm_title(a["title"]) == norm_title(x["title"])
                and a["date"] == x["date"]
                and a["time"] == x["time"]
            ),
            None,
        )
        if same is not None:
            change_appt({**x, "ref": same["ref"]}, key, same["ref"])
            return

        # 2b) 날짜 · 시각이 같고 제목이 한 글자 안팎만 다른 약속 · 열린 카드 → 같은 일정을 다시 말했거나 T2F가 글자를 틀리게 낸 것 —
        #     새 카드를 만들지 않고, 틀린 글자로 고치지도 않음 (11/9). [저장 안 함]한 카드도 글자만 다르면 되살리지 않음
        def near(t: str, d: str | None, h: str | None) -> bool:
            return d == x["date"] and h == x["time"] and near_title(t, x["title"])

        if (
            any(near(a["title"], a["date"], a["time"]) for a in s["appointments"])
            or any(
                e["kind"] == "APPOINTMENT" and near(e["item"]["title"], e["item"]["date"], e["item"]["time"])
                for e in s["pending"].values()
            )
            or (rejected_twin(x) and not asked_again(x, key))
        ):
            return
        # 3) 지난 시각 — 모호 메모보다 먼저. 거절(DECLINED)이면 알릴 것 없음. 같은 일정을 이미 거절했으면
        #    사용자가 '그래도 저장해줘'로 확인(CONFIRMED)했을 때만 한 번 더 알림
        if is_past(xx):
            drop_pending(key)
            summary = appointment_summary(xx)
            told = s["seen"].get(f"past:{summary}")
            if x["save"] != "DECLINED" and (
                told is None or (told != "CONFIRMED" and x["save"] == "CONFIRMED")
            ):
                s["seen"][f"past:{summary}"] = x["save"]
                reject(summary, "PAST_TIME")
            return

        # 앞 모양의 처리 기록을 지움 — A → B → A로 되돌리면 A를 새로 처리해야 함
        def forget(old_key: str | None) -> None:
            if old_key is not None and old_key != key:
                s["seen"].pop(old_key, None)

        # 4) 대화 중 바뀐 일정: 같은 제목의 열린 카드가 이번 추출에서 사라졌으면 그 c#을 이어 씀
        superseded = next(
            (
                i
                for i, e in s["pending"].items()
                if e["kind"] == "APPOINTMENT"
                and e["key"] not in present_keys
                and title_match(e["item"]["title"], x["title"])
            ),
            None,
        )
        if superseded is not None:
            e = s["pending"][superseded]
            forget(e["key"])
            if e["target_ref"]:
                change_appt(x, key, e["target_ref"], superseded)
            else:
                new_appt(xx, key, superseded)
            return

        # 5) 이 대화에서 카드로 저장한 약속을 고친 것
        def created_here(ref: str) -> bool:
            a = appt_by_ref(ref)
            return (
                a is not None
                and s["createdKeys"][ref] not in present_keys
                and title_match(a["title"], x["title"])
            )

        created = next((ref for ref in s["createdKeys"] if created_here(ref)), None)
        if created is not None:
            forget(s["createdKeys"][created])
            change_appt(x, key, created)
            return
        new_appt(xx, key)

    def rejected_twin(x: dict) -> bool:
        """[저장 안 함]한 새 일정 카드와 같은 일정(같은 날짜 · 시각, 제목이 같거나 한 글자 안팎) — 새 일정이 아님"""
        return any(
            c["kind"] == "APPT_NEW"
            and c["status"] == "REJECTED"
            and c["draft"] is not None
            and c["draft"]["date"] == x["date"]
            and c["draft"]["time"] == x["time"]
            and near_title(c["draft"]["title"], x["title"])
            for c in s["cards"]
        )

    def asked_again(x: dict, key: str) -> bool:
        """거절한 일정을 다시 청함. 새 일정이 함께 나오면 '수업 말고 치과'의 '수업'은 취소 대상이지 재등록이 아님"""
        brand_new = any(
            y is not x and y["ref"] is None and appt_key(y) not in seen0 and not rejected_twin(y)
            for y in extract["appointments"]
        )
        if brand_new:
            return False
        if (
            user_text is not None
            and norm_title(x["title"]) != ""
            and _squash(x["title"]) in _squash(user_text)
        ):
            # 부정/대체 말에 등장한 옛 제목은 재등록 요청으로 취급하지 않음
            parts = _squash(user_text).split(_squash(x["title"]))
            after_title = parts[1] if len(parts) > 1 else ""
            # "수업은 취소야"처럼 조사 뒤에 취소 의사를 밝힌 말은 재등록이 아님
            return (
                re.match(r"(?:은|는|이|가|을|를|도|만)?(말고|대신|빼고|취소|안|하지마)", after_title) is None
            )
        before = seen0.get(key)
        # 원본처럼 '#alarm'이 붙은 기록이면 JSON 읽기에서 오류가 남
        return x["save"] == "CONFIRMED" and before is not None and json.loads(before)[0] != "CONFIRMED"

    # 이번 말에서 새로 카드를 만들 수 있는 일정 중 가장 이른 시각에 둘 이상이면(같은 시각) 어느 것부터인지 되물음
    def fresh_candidate(x: dict) -> bool:
        return (
            x["ref"] is None
            and norm_title(x["title"]) != ""
            and x["date"] is not None
            and x["time"] is not None
            and x["save"] != "DECLINED"
            and pending_id_by_key(appt_key(x)) is None
            and not any(
                a["date"] == x["date"] and a["time"] == x["time"] and near_title(a["title"], x["title"])
                for a in s["appointments"]
            )
            and not (rejected_twin(x) and not asked_again(x, appt_key(x)))
            and _minutes_between(now, {"date": x["date"], "time": x["time"]}) >= 0
        )

    def at_of(x: dict) -> float:
        if x["date"] is None or x["time"] is None:
            return 2**53 - 1  # Number.MAX_SAFE_INTEGER
        return _day_number(x["date"]) * 1440 + to_minutes(x["time"])

    fresh = [x for x in extract["appointments"] if fresh_candidate(x)]
    earliest = js.js_min(*(at_of(x) for x in fresh)) if fresh else None
    tie_group = [x for x in fresh if at_of(x) == earliest]
    tie_keys = {appt_key(x) for x in tie_group} if len(tie_group) > 1 else set()
    made_new: dict | None = None

    def existing_for(x: dict) -> list[dict]:
        """있는 일정 중 x가 가리키는 것 — 이름이 맞는 일정(없으면 이름 · 그룹 낱말이 겹치는 일정), 같은 날이 있으면 그날 것,
        말에 그룹 · 이름이 나왔으면 그것만"""
        pool = [a for a in s["appointments"] if near_title(a["title"], x["title"])]
        if len(pool) == 0:
            mine = name_words(x["title"])
            pool = [
                a
                for a in s["appointments"]
                if any(
                    w in mine
                    for w in name_words(f"{a['title']} {'' if a.get('group') is None else a['group']}")
                )
            ]
        same_day = [a for a in pool if a["date"] == x["date"]]
        if len(same_day) > 0:
            pool = same_day
        named = [] if hits is None else [a for a in pool if a["ref"] in hits["best"]]
        return named if len(named) > 0 else pool

    def edit_existing(x: dict, key: str) -> None:
        """고치라는 말("바꿔 · 옮겨 …")인데 추출이 새 일정(ref 없음)으로 낸 것 — 있는 일정을 찾아 변경 카드로, 못 찾으면 새로 만들지 않음"""
        found = existing_for(x)
        if len(found) == 1:
            ref = found[0]["ref"]
            change_appt({**x, "ref": ref}, key, ref)
            return
        s["seen"].pop(key, None)  # 다음 말("새로 추가해줘" · "24일 거")에서 다시 봄
        if len(found) > 1:
            listed = " · ".join(
                f"{date_ko(a['date'])} {a['time']} {js.js_trim(appt_name(a))}" for a in found[:5]
            )
            ev["clarify"].append(f"바꿀 일정이 어느 것인지 — {listed}")
        else:
            reject(f"'{x['title']}' 일정 (바꿀 일정 없음)", "NOT_FOUND")

    def alarm_echo(x: dict) -> bool:
        """알람 시각을 일정 시각으로 잘못 뽑은 것 — "캡스톤 회의 기상 알람 8시로"에서 '캡스톤 회의 08:00' 일정 (같은 시각 알람 변경이 같이 옴)"""
        return bool(
            intent is not None
            and intent["alarm"]
            and x["time"] is not None
            and any(c["time"] == x["time"] for c in extract["alarm_changes"])
            and (x["ref"] is not None or any(near_title(a["title"], x["title"]) for a in s["appointments"]))
        )

    # ── 그룹 · 개인 일정 답 ── 앞 말에서 물은(ASK) 가장 최근 새 일정 카드에 이번 말이 그룹 이름 · '개인'으로 답하면 고름
    group_answered = False
    asking = None
    if user_text is not None:
        asking_cards = [
            c
            for c in s["cards"]
            if c["kind"] == "APPT_NEW"
            and c["status"] in _OPEN_STATUS
            and (c.get("group") or {}).get("choice") == "ASK"
            and c.get("turn") != after_turn
        ]
        asking = asking_cards[-1] if asking_cards else None
    if asking is not None:
        g = group_answer(asking["group"], user_text)
        if g is not None:
            _forget_lines(s, [group_question(asking)])  # 고른 뒤엔 그룹 질문을 다시 쓰지 않음
            asking["group"] = g
            group_answered = True
            touched.add(asking["id"])
            if asking["status"] == "READY":
                _push_pending(ev, asking, s)

    def appt_sig(x: dict) -> str:
        """같은 일정 추출의 처리 기록 서명 — 같으면 이미 처리함(once)"""
        values = [x.get(k) for k in ("save", *_APPT_FIELDS)]
        return js.js_json([*values, x.get("unclear", _UNDEF) is not None])

    for x in sorted(extract["appointments"], key=cmp_to_key(lambda a, b: _cmp_number(at_of(a) - at_of(b)))):
        # "캡스톤 그룹으로"라는 답을 T2F가 날짜 · 시각 없는 새 일정으로 뽑은 것 — 되묻지 않음
        if group_answered and x["ref"] is None and (x["date"] is None or x["time"] is None):
            continue
        key = appt_key(x)
        # 알람을 당기는 말을 일정 변경으로 잘못 뽑은 것 — 버리고 표시(#alarm)만 남김. 다음 말에 T2F가 다시 적어도 처리하지 않고,
        #   알람 말 없이 일정 이름을 대며 고쳐 달라고 하면 처리
        if alarm_shift_turn and (x["ref"] is not None or intent["edit"]):
            sig = appt_sig(x)
            if s["seen"].get(key) != sig:
                s["seen"][key] = f"{sig}#alarm"
            continue
        # 그 일정만 가장 많이 걸려야 함 — 이름 낱말 하나 · '그룹'만 겹치는 다른 일정을 고치는 말은 아님
        named_this = False
        if hits is not None:
            if x["ref"] is not None:
                named_this = len(hits["best"]) == 1 and x["ref"] in hits["best"]
            else:
                said_text = norm_title(intent["text"])
                named_this = any(w in said_text for w in name_words(x["title"]))
        if s["seen"].get(key) == f"{appt_sig(x)}#alarm" and not (
            intent is not None and intent["edit"] and not intent["alarm"] and named_this
        ):
            continue
        if not once(key, appt_sig(x)):
            continue
        if alarm_echo(x):
            continue
        if x["ref"]:
            change_appt(x, key, x["ref"])
        elif intent is not None and intent["edit"] and not intent["add"] and norm_title(x["title"]) != "":
            edit_existing(x, key)
        else:
            handle_new_appt(x, key)

    # ── 나가기 전 할 일 · 기상 확인 (2026-11-19 팀 결정) ──
    #   할 일은 일정 카드를 만들지 않고, 할 일 시각으로 기상을 계산하지도 않음. 이번 대화의 열린 새 일정 카드(가장 이른 것)에 붙여
    #   앱이 계산한 기상 시각을 사용자에게 묻고(ASK), 답이 오기 전엔 저장하지 않음. 답: 그대로(KEEP) · 시각(SET — 기상만 옮김)
    #   "좀 일찍"처럼 시각이 없으면 다시 물음 — 임의로 당기지 않음
    def card_at(c: dict) -> float:
        return _day_number(c["draft"]["date"]) * 1440 + to_minutes(c["draft"]["time"])

    open_new_cards = sorted(
        (
            c
            for c in s["cards"]
            if c["kind"] == "APPT_NEW" and c["status"] in _OPEN_STATUS and c["draft"] is not None
        ),
        key=cmp_to_key(lambda a, b: _cmp_number(card_at(a) - card_at(b))),
    )
    open_new = open_new_cards[0] if open_new_cards else None
    task_titles = [
        t for t in dict.fromkeys(js.js_trim(t["title"]) for t in (fast.get("pre_tasks") or [])) if t != ""
    ]
    if open_new is not None and len(task_titles) > 0 and "pre_task" not in open_new:
        open_new["pre_task"] = {"title": " · ".join(task_titles), "wake": "ASK", "time": None}
        touched.add(open_new["id"])
        if open_new["status"] == "READY":
            _push_pending(ev, open_new, s)  # 이미 계산된 카드면 바로 기상 질문
    wr = fast.get("wake_reply")
    wake_reply = wr if wr is not None and wr.get("choice") != "NONE" else None
    # T2F가 기상 답을 알람 변경으로 적은 경우(새 일정의 기상, 약속 번호 없음)도 이 카드의 기상 답으로 — 따로 기상 알람 카드를 만들지 않음
    redirected = None
    if open_new is not None and "pre_task" in open_new:
        redirected = next(
            (
                c
                for c in extract["alarm_changes"]
                if c["target"] == "u0"
                and c["type"] == "WAKE"
                and c["appointment_ref"] is None
                and c["time"] is not None
                and c["enabled"] is not False
                and (c["date"] is None or c["date"] == (open_new.get("draft") or {}).get("date"))
            ),
            None,
        )
    if redirected is not None:
        extract["alarm_changes"] = [c for c in extract["alarm_changes"] if c is not redirected]
        if wake_reply is None:
            wake_reply = {"choice": "TIME", "time": redirected["time"]}
    if (
        open_new is not None
        and "pre_task" in open_new
        and wake_reply is not None
        and once(f"wake:{open_new['id']}", js.js_json(wake_reply))
    ):
        card = open_new
        pt = card["pre_task"]
        d = card["draft"]
        wake_line = f"'{d['title']}' 날 몇 시에 일어날지 (정확한 시각)"

        def set_edit(times: dict | None) -> None:
            rest = {**_edit_of(card)}
            rest.pop("times", None)
            if times is not None:
                card["edit"] = {**rest, "times": times}
            else:
                card["edit"] = rest if rest else None
            card["status"] = "NEEDS_ESTIMATE"
            card["digest"] = None
            card["error"] = None

        if wake_reply.get("choice") == "KEEP":
            was_set = pt["wake"] == "SET"
            card["pre_task"] = {**pt, "wake": "KEEP", "time": None}
            if was_set:
                set_edit(None)  # 앞서 정한 시각을 거두고 계산된 기상으로
            elif card["status"] == "READY":
                _push_pending(ev, card, s)
        elif wake_reply.get("choice") == "TIME" and _is_time(wake_reply.get("time")):
            at_time = wake_reply["time"]
            # 약속 시각보다 늦은 시각이면 전날 (새벽 약속의 밤 기상)
            date = (
                d["date"]
                if to_minutes(at_time) <= to_minutes(d["time"])
                else _add_minutes(d["date"], "00:00", -1)["date"]
            )
            digest_alarms = (card.get("digest") or {}).get("alarms") or []
            prep = next((a for a in digest_alarms if a["kind"] == "PREPARE" and a["enabled"]), None)
            prep_at = None if prep is None else iso_to_local(prep["at"])
            if prep_at is not None and _minutes_between({"date": date, "time": at_time}, prep_at) <= 0:
                # 준비 알람보다 늦거나 같은 기상 — 저장하지 않고 다시 물음
                card["pre_task"] = {**pt, "wake": "ASK", "time": None}
                ev["clarify"].append(
                    f"기상 {at_time}이 준비 알람 {prep_at['time']}보다 늦어요 — {prep_at['time']} 전에 일어날 시각"
                )
            else:
                card["pre_task"] = {**pt, "wake": "SET", "time": at_time}
                set_edit({"WAKE": local_to_iso(date, at_time)})
        else:
            # VAGUE(또는 시각을 못 읽음) — 정확한 시각을 다시 물음
            card["pre_task"] = {**pt, "wake": "ASK", "time": None}
            if wake_line not in ev["clarify"]:
                ev["clarify"].append(wake_line)
        touched.add(card["id"])

    # ── 알람 변경 (본인 알람만) ──
    def alarm_day(a: dict) -> str:
        date = appt_date_of(a.get("appointment_ref"))
        return a["date"] if date is None else date

    def same_minute_alarm(at: dict) -> dict | None:
        """같은 분에 이미 울리는 본인 알람 (켜진 것)"""
        return next(
            (
                a
                for a in s["alarms"]
                if a["owner"] == "u0" and a["enabled"] and a["date"] == at["date"] and a["time"] == at["time"]
            ),
            None,
        )

    def change_day(c: dict) -> str:
        """알람 변경이 가리키는 날"""
        day = c["date"]
        if day is None:
            day = appt_date_of(c["appointment_ref"])
        if day is None:
            day = ctx["dates"]["today" if ctx["session"]["type"] == "AFTER_WAKE" else "tomorrow"]
        return day

    def prep_anchor_wake() -> dict | None:
        """내일 기상 기준 일정의 기상 알람 (준비시간 가감의 대상)"""
        wakes = [
            a
            for a in s["alarms"]
            if a["owner"] == "u0"
            and a["type"] == "WAKE"
            and a["enabled"]
            and a.get("appointment_ref") is not None
            and appt_date_of(a["appointment_ref"]) == ctx["dates"]["tomorrow"]
        ]
        wakes.sort(key=cmp_to_key(_cmp_wake))
        return wakes[0] if wakes else None

    p = extract.get("prep_adjustment")
    # 이번 말의 준비 가감 분
    prep_delta = _prep_delta_of(p) if p is not None and p.get("save") != "DECLINED" else None

    def implied_by_prep(cur: dict, to: dict) -> bool:
        if prep_delta is None or prep_delta == 0:
            return False
        if cur["type"] != "WAKE" and cur["type"] != "PREPARE":
            return False
        anchor = prep_anchor_wake()
        anchor_ref = _UNDEF if anchor is None else anchor.get("appointment_ref", _UNDEF)
        if anchor_ref != cur.get("appointment_ref", _UNDEF):
            return False
        want = _add_minutes(cur["date"], cur["time"], -prep_delta)
        return want["date"] == to["date"] and want["time"] == to["time"]

    def resolve_alarm(c: dict, day: str) -> tuple[list[dict], bool]:
        """알람 변경이 가리키는 본인 알람 후보 (cands, ask) — 말에 일정 · 그룹 이름이 나왔고 추출의 약속 번호가 그 일정이 아니면 말을 따름.
        종류를 말하지 않고 바꿀 값도 없으면 그날 모든 종류가 후보. ask = 말한 날짜에 그 일정이 없어 되물어야 함"""
        any_type = (
            intent is not None
            and not intent["typeNamed"]
            and c["time"] is None
            and c["intensity"] is None
            and c["enabled"] is None
            and not c.get("shift")
        )
        mine = [a for a in s["alarms"] if a["owner"] == c["target"] and (any_type or a["type"] == c["type"])]
        ref = c["appointment_ref"]
        if hits is not None and not (ref is not None and ref in hits["all"]):
            pool = [
                a
                for a in mine
                if a.get("appointment_ref") is not None and a["appointment_ref"] in hits["best"]
            ]
            if len(pool) > 0:
                if c["date"] is None:
                    dated = pool
                else:
                    dated = [
                        a
                        for a in pool
                        if appt_date_of(a["appointment_ref"]) == c["date"] or a["date"] == c["date"]
                    ]
                return (dated, False) if len(dated) > 0 else (pool, True)
        return [
            a
            for a in mine
            if (a.get("appointment_ref", _UNDEF) == ref if ref is not None else alarm_day(a) == day)
        ], False

    def alarm_appt_name(a: dict) -> str:
        ref = a.get("appointment_ref", _UNDEF)
        return appt_name(None if ref is None else appt_by_ref(ref))

    def alarm_text(a: dict) -> str:
        """ "11/25(수) '캡스톤 회의'(그룹 캡스톤) 기상 07:00" """
        return f"{date_ko(a['date'])} {alarm_appt_name(a)}{_TYPE_KO[a['type']]} {a['time']}"

    alarm_keys: set[str] = set()

    def times_label(cur: dict, times: dict) -> str:
        """합친 알람 고침 카드 줄 — "11/24(화) '캡스톤 회의' 기상 알람 07:00 → 08:30 · 준비 알람 …" (기상 · 준비 · 출발 순)"""
        parts: list[str] = []
        for t in ("WAKE", "PREPARE", "DEPARTURE", "ARRIVE"):
            if t not in times:
                continue
            old = _find_alarm(s, type=t, appointment_ref=cur.get("appointment_ref", _UNDEF))
            arrow = "" if old is None else f"{old['time']} → "
            parts.append(f"{_TYPE_KO[t]} 알람 {arrow}{iso_to_local(times[t])['time']}")
        return f"{date_ko(cur['date'])} {alarm_appt_name(cur)}{' · '.join(parts)}"

    # 이어진 상대 변경("5분 더 당겨줘")이 일정을 말하지 않으면 이 대화에서 마지막으로 시각을 고친 알람 카드의 일정
    #   날짜를 말한 요청은 이어진 말이 아니라 따르지 않음, [변경 안 함]한 카드도 기준이 아님
    timed = [
        k
        for k in s["cards"]
        if k["kind"] == "ALARM_EDIT"
        and k["status"] != "REJECTED"
        and "times" in _edit_of(k)
        and _edit_of(k).get("appointment_id")
    ]
    last_timed_appt = timed[-1]["edit"]["appointment_id"] if timed else None

    # ── 기본 알람 만들기 (alarm_new, T2F.v2-g) ── 일정 · 장소 · 준비 · 출발 없이 정한 시각의 알람 하나씩 ALARM_NEW 카드로
    #   T2F가 기본 알람을 알람 변경으로 적은 것과 일정 카드 없는 기상 답도 여기로 — 그날 일정의 기상 알람을 고친 것으로 보지 않음.
    #   기존 알람은 '바꿔 · 변경 …'이라고 말할 때만 고침 (아래 알람 변경)
    #   한 번 새 알람으로 본 항목은 다음 말에 다시 적혀도 새 알람 — 바꾸라는 말을 새로 해야 기존 알람을 고침
    #   기존 알람을 콕 집은 말("기상 알람 7시로 해줘")은 '바꿔'가 없어도 고침 · '추가 · 새로'라고 하면 새 알람
    #   만들지 바꿀지 모호한 말("알람 7시로 해줘")은 그날 본인 알람이 있으면 되물음
    names_alarm = bool(
        intent is not None and not intent["add"] and re.search(rf"기상{_S}*알람", intent["text"])
    )
    to_form = bool(
        intent is not None
        and not intent["add"]
        and not intent["edit"]
        and not names_alarm
        and re.search(rf"(시|분|반){_S}*으?로", intent["text"])
    )

    def new_wake_key(c: dict) -> str:
        return f"alarmnew~:{_or_blank(c['date'])}|{_or_blank(c['time'])}"

    def as_new(c: dict) -> bool:
        if not (
            c["target"] == "u0"
            and c["type"] == "WAKE"
            and c["appointment_ref"] is None
            and c["time"] is not None
            and c["enabled"] is not False
            and not c.get("shift")
            and not names_alarm
        ):
            return False
        if intent is not None and intent["alarm"] and not intent["edit"] and hits is None:
            return True
        return new_wake_key(c) in s["seen"] and not (intent is not None and intent["edit"])

    def memo_of(a: dict) -> str:
        return "alarmnew=:" + "|".join(_s(a.get(k, _UNDEF)) for k in ("date", "time", "ampm"))

    alarm_new: list[dict] = []
    for a in fast.get("alarm_new") or []:
        # 처음 보는 기본 알람 항목인데 기존 알람을 고치는 말이면 기상 알람 변경으로 (앞서 처리한 항목은 다시 적혀도 그대로)
        if (
            (names_alarm or (intent is not None and intent["edit"]))
            and _after_of(a) == 0
            and _is_time(a.get("time"))
            and memo_of(a) not in s["seen"]
        ):
            extract["alarm_changes"].append(
                {
                    "target": "u0",
                    "appointment_ref": None,
                    "type": "WAKE",
                    "date": None if a["date"] == "" else a["date"],
                    "time": a["time"],
                    "intensity": None,
                    "enabled": None,
                    "save": a["save"],
                }
            )
        else:
            alarm_new.append({**a, "level": None})
    for c in extract["alarm_changes"]:
        if not as_new(c):
            continue
        alarm_new.append(
            {
                "date": "" if c["date"] is None else c["date"],
                "time": c["time"],
                "ampm": True,
                "after": 0,
                "save": c["save"],
                "level": None if c["intensity"] is None else _level_of_intensity(c["intensity"]),
            }
        )
        s["seen"][new_wake_key(c)] = "1"
    extract["alarm_changes"] = [c for c in extract["alarm_changes"] if not as_new(c)]
    # 기상 답(시각)은 대화 문맥으로 가름 — 열린 일정 카드가 없거나 '추가 · 새로'면 기본 알람, 그 일정을 말했거나 다른 날이 아니면
    #   그 일정 카드의 기상 시각(앱이 기상을 옮겨 다시 계산), 그 밖에 같은 날이면 어느 쪽인지 되물음. 나가기 전 할 일 카드는 위에서 처리
    if (
        wake_reply is not None
        and wake_reply.get("choice") == "TIME"
        and _is_time(wake_reply.get("time"))
        and (open_new is None or "pre_task" not in open_new)
        and intent is not None
        and intent["alarm"] is True
    ):
        d = None if open_new is None else open_new["draft"]
        reply_time = wake_reply["time"]

        def wake_at(date: str) -> dict:
            if to_minutes(reply_time) > to_minutes(d["time"]):
                date = _add_minutes(date, "00:00", -1)["date"]
            return {"date": date, "time": reply_time}

        names_appt = False
        if d is not None:
            names_appt = bool(
                open_new.get("turn") == after_turn
                or re.search(r"(그날|일정|약속)", intent["text"])
                or any(w in norm_title(intent["text"]) for w in name_words(d["title"]))
            )
        soon = (
            now["date"]
            if _minutes_between(now, {"date": now["date"], "time": reply_time}) > 0
            else add_days(now["date"], 1)
        )
        if d is None or intent["add"] or (not names_appt and wake_at(d["date"])["date"] != soon):
            alarm_new.append(
                {
                    "date": "",
                    "time": reply_time,
                    "ampm": True,
                    "after": 0,
                    "save": "UNCONFIRMED",
                    "level": None,
                }
            )
        elif names_appt and open_new is not None:
            if once(f"wake:{open_new['id']}", js.js_json(wake_reply)):
                at = wake_at(d["date"])
                rest = _edit_of(open_new)
                times = {**(rest.get("times") or {}), "WAKE": local_to_iso(at["date"], at["time"])}
                open_new["edit"] = {**rest, "times": times}
                open_new["status"] = "NEEDS_ESTIMATE"
                open_new["digest"] = None
                open_new["error"] = None
                touched.add(open_new["id"])
        elif once(f"wakeask:{open_new['id']}|{reply_time}", "ask"):
            ev["clarify"].append(
                f"'{d['title']}'({date_ko(d['date'])}) 기상 시각을 {reply_time}으로 정할지, 따로 울릴 알람을 하나 더 만들지"
            )
    for a in alarm_new:
        after = _after_of(a)
        # 상대 시각은 이번 말이 청한 것만 — T2F가 앞 말의 "30분 뒤"를 다시 적으면 지금 기준으로 또 셈하게 됨
        if after > 0 and (
            intent is None
            or not re.search(r"(뒤|(?<!오)후|있다가|이따)", intent["text"])
            or not once(f"alarmnew+:{after_turn}|{_s(after)}", "1")
        ):
            continue
        at = None
        if after > 0:
            at = _add_minutes(now["date"], now["time"], after)
        elif _is_time(a.get("time")):
            # 말한 날짜 · 오전/오후가 먼저. 깨워 · 일어나 · 기상처럼 기상이 분명하면 오전, 그 밖에 오전 · 오후를 말하지 않았으면 두 쪽 중,
            #   날짜를 말하지 않았으면 오늘 · 내일(달력 날짜) 중 지금 뒤 가장 가까운 시각 (지난 시각이면 아래 PAST_TIME)
            #   처음 정한 시각을 기억 — 다음 말에 다시 적힌 같은 항목을 그 때 시각으로 다시 풀면 다른 시각 카드가 생김
            memo = memo_of(a)
            was = s["seen"].get(memo)
            if was is not None:
                at = {"date": was[:10], "time": was[11:]}
            else:
                clock = a["time"]
                h = js.js_number(clock[:2])
                wake_said = intent is not None and _TYPE_WORDS["WAKE"].search(intent["text"]) is not None
                if a.get("ampm") or wake_said or h >= 12:
                    times = [clock]
                else:
                    times = [clock, f"{_s(h + 12)}{clock[2:]}"]
                days = [a.get("date")] if a.get("date") != "" else [now["date"], add_days(now["date"], 1)]
                every = [{"date": date, "time": t} for date in days for t in times]
                ahead = sorted(
                    (x for x in every if _minutes_between(now, x) > 0),
                    key=lambda x: _minutes_between(now, x),
                )
                at = ahead[0] if ahead else (every[0] if every else None)
                if at is not None:
                    s["seen"][memo] = f"{at['date']} {at['time']}"
        if at is None:
            # 시각도 상대 시각도 없음 — 몇 시인지 되물음 (같은 요청에 한 번)
            if once(f"alarmnew?:{_s(a.get('date', _UNDEF))}", "ask"):
                ev["clarify"].append("몇 시에 알람을 맞출지 (정확한 시각)")
            continue
        key = f"alarmnew:{at['date']} {at['time']}"
        alarm_keys.add(key)  # 바로잡는 말 정리가 이번 추출에 있는 요청으로 봄
        ask_key = f"alarmnew?~:{key}"
        # 물은 뒤엔 '새로 · 추가' 답이 와야 만듦 ('바꿔'는 위에서 변경으로)
        asked = ask_key in s["seen"] and not (intent is not None and intent["add"])
        if (
            after == 0
            and key not in s["seen"]
            and (
                asked
                or (
                    to_form
                    and any(
                        x["owner"] == "u0"
                        and x["enabled"]
                        and (x["date"] == at["date"] or alarm_day(x) == at["date"])
                        for x in s["alarms"]
                    )
                )
            )
        ):
            # 답("새로 만들어줘" · "바꿔줘")이 같은 항목으로 와도 다시 가르게 처음 본 항목으로 되돌림
            s["seen"].pop(memo_of(a), None)
            if once(ask_key, "ask"):
                ev["clarify"].append(f"그날 알람을 {at['time']}으로 바꿀지, 새 알람을 하나 더 만들지")
            continue
        if after == 0 and not once(key, a.get("save", _UNDEF)):
            continue
        label = f"{date_ko(at['date'])} {at['time']} 알람 추가"
        if a.get("save") == "DECLINED":
            drop_pending(key)
            continue
        if _minutes_between(now, at) <= 0:
            reject(label, "PAST_TIME")
            continue
        twin = same_minute_alarm(at)
        if twin is not None:
            drop_pending(key)
            ev["conflicts"] = [
                *(ev.get("conflicts") or []),
                f"{date_ko(twin['date'])} {twin['time']} 알람 안 만듦 — 같은 시각 {_TYPE_KO[twin['type']]} 알람이 이미 있음",
            ]
            continue
        item = {
            "target": "u0",
            "appointment_ref": None,
            "type": "WAKE",
            "date": at["date"],
            "time": at["time"],
            "intensity": None,
            "enabled": None,
            "save": a.get("save"),
        }
        edit = {"at": local_to_iso(at["date"], at["time"]), "level": a["level"]}
        upsert_card(
            {"kind": "ALARM_CHANGE", "key": key, "item": item, "summary": label, "target_ref": None},
            "ALARM_NEW",
            _set_card(label, edit),
            a.get("save"),
        )

    def drop_alarm_cards(request_key: str, keep: str | None = None) -> None:
        """이 요청의 열린 알람 카드를 거둠 (keep = 남길 카드 키)"""
        for pid in list(s["pending"]):
            k = s["pending"][pid]["key"]
            if k != keep and (k == request_key or k.startswith(f"{request_key}#")):
                drop_pending(k, pid)

    def pkey_of(id_: str) -> str | None:
        return (s["pending"].get(id_) or {}).get("key")

    for c0 in extract["alarm_changes"]:
        raw_shift = c0.get("shift")
        shift = js.js_round(0 if raw_shift is None else raw_shift)
        c = c0
        if (
            shift != 0
            and c0["appointment_ref"] is None
            and c0["date"] is None
            and hits is None
            and last_timed_appt is not None
        ):
            c = {**c0, "appointment_ref": last_timed_appt}
        key = f"alarm:{c['target']}|{c['type']}|{_or_blank(c['appointment_ref'])}|{_or_blank(c['date'])}"
        # 바로잡는 말 정리(아래)가 이번 추출에 있는 요청으로 봄 — 건너뛰는 같은 요청도
        alarm_keys.add(key)
        # 열린 알람 고침 카드를 말로 확인 · 거절("응 그렇게 바꿔줘" · "아니 하지 마") — 상대 변경은 바뀔 시각이 없어 T2F가 shift 0으로 적음.
        #   후보를 다시 찾으면 그날 알람 전부가 후보가 되어 카드가 거둬지므로, 그 카드에만 save를 반영
        if (
            intent is not None
            and not shift_said(intent["text"])
            and c["time"] is None
            and c["intensity"] is None
            and c["enabled"] is None
        ):
            opened = [
                k
                for k in s["cards"]
                if k["kind"] == "ALARM_EDIT"
                and k["status"] in _OPEN_STATUS
                and c["type"] in (_edit_of(k).get("times") or {})
                and (
                    c["appointment_ref"] is None
                    or _edit_of(k).get("appointment_id", _UNDEF) == c["appointment_ref"]
                )
            ]
            if opened:
                card = opened[-1]
                touched.add(card["id"])
                if c["save"] == "DECLINED":
                    open_key = pkey_of(card["id"])
                    drop_pending("" if open_key is None else open_key, card["id"])
                elif c["save"] == "CONFIRMED":
                    card["highlight"] = True
                    if card["status"] == "READY":
                        _push_pending(ev, card, s)
                continue
        # 상대 변경은 이번 말이 청한 것만 — 종류를 말했으면 그 종류만
        if (
            shift != 0
            and intent is not None
            and not (
                shift_said(intent["text"])
                and (not intent["typeNamed"] or _TYPE_WORDS[c["type"]].search(intent["text"]))
            )
        ):
            continue
        day = change_day(c)
        cands, ask = resolve_alarm(c, day)
        # 후보가 바뀌면(정정한 말로 대상을 좁힘) 같은 추출이어도 다시 처리. 상대 변경은 말마다 새 요청
        signature = [c["time"], c["intensity"], c["enabled"], c["save"], [a["ref"] for a in cands]]
        if shift != 0:
            signature += [shift, after_turn]
        if not once(key, js.js_json(signature)):
            continue
        is_self = c["target"] == "u0"
        who = ""
        if not is_self:
            eu = next((u for u in ctx["editable_users"] if u["alias"] == c["target"]), None)
            who = f"{c['target'] if eu is None else f'{eu["name"]}({c["target"]})'} "
        cur = cands[0] if len(cands) == 1 and not ask else None
        # 상대 변경 — 마지막 저장 알람 시각(대화 중 바꾼 값 포함)에서 서버가 계산. 자정을 넘으면 날짜도 바뀜
        shift_at = _add_minutes(cur["date"], cur["time"], shift) if shift != 0 and cur is not None else None
        # 카드 키 = 추출 키 + 고를 알람 — 바로잡아 다른 알람을 가리키면 앞 카드를 다시 쓰지 않고 거둔 뒤 새 카드
        pkey = f"{key}#{cur['ref']}" if cur is not None else key
        # 지금 값과 같은 칸은 바꿀 것이 아님 — AI가 전한 결과를 T2가 되받아 적은 것(019)이 '변경'으로 다시 적용되지 않게
        same_time = (
            cur is not None
            and c["time"] is not None
            and c["time"] == cur["time"]
            and (c["date"] is None or c["date"] == cur["date"])
        )
        want_time = None if same_time else c["time"]
        if shift_at is not None:
            want_time = shift_at["time"]
        want_intensity = (
            None if cur is not None and c["intensity"] == cur.get("intensity", _UNDEF) else c["intensity"]
        )
        want_enabled = (
            None if cur is not None and c["enabled"] == cur.get("enabled", _UNDEF) else c["enabled"]
        )
        # 일정에 딸린 알람은 날짜를 말해도 그 알람의 날(전날 밤 기상 등)을 지킴 — 말한 날짜는 일정 날짜일 수 있음
        new_at = shift_at
        if new_at is None and want_time is not None:
            if cur is not None and cur.get("appointment_ref"):
                new_date = cur["date"]
            else:
                new_date = c["date"]
                if new_date is None and cur is not None:
                    new_date = cur.get("date")
                if new_date is None:
                    new_date = day
            new_at = {"date": new_date, "time": want_time}
        # 카드 · 확인 줄: 있는 알람이면 지금 값 → 바꿀 값
        words: list[str] = []
        if want_time is not None and new_at is not None:
            if cur is not None:
                moved_day = f"{date_ko(new_at['date'])} " if new_at["date"] != cur["date"] else ""
                words.append(f"{cur['time']} → {moved_day}{want_time}")
            else:
                words.append(f"{want_time}으로")
        if want_intensity is not None:
            to_ko = _INTENSITY_KO.get(want_intensity, "undefined")
            if cur is not None:
                from_ko = _INTENSITY_KO.get(cur.get("intensity"), "undefined")
                words.append(f"강도 {from_ko} → {to_ko}")
            else:
                words.append(f"강도 {to_ko}")
        if want_enabled is False:
            words.append("끄기")
        elif want_enabled is True:
            words.append("켜기")
        changes = " · ".join(w for w in words if w)
        type_ko = _TYPE_KO.get(c["type"], "undefined")
        if cur is not None:
            label = js.js_trim(
                f"{who}{date_ko(cur['date'])} {alarm_appt_name(cur)}{_TYPE_KO[cur['type']]} 알람 {changes}"
            )
        elif new_at is None:
            label = js.js_trim(f"{who}{date_ko(day)} {type_ko} 알람 {changes}")
        else:
            label = f"{who}{date_ko(new_at['date'])} {new_at['time']} {type_ko} 알람 추가"

        # 다른 사람 알람은 v0에서 늘 거절 — 친구 알람은 범위 밖
        if not is_self:
            reject(label, "NO_PERMISSION")
            continue
        # 본인 알람이 없는 약속을 가리키면 고아 알람을 만들지 않음
        if len(cands) == 0 and c["appointment_ref"] is not None and appt_by_ref(c["appointment_ref"]) is None:
            reject(f"{c['appointment_ref']} {type_ko} 알람", "NOT_FOUND")
            continue
        # 후보가 여럿이어도 그중 하나가 이미 요청 값 그대로면 AI가 전한 알람을 되받아 적은 것 — 되묻지 않음
        if len(cands) > 1 and any(
            c["time"] is not None
            and a["time"] == c["time"]
            and (c["date"] is None or a["date"] == c["date"])
            and (c["intensity"] is None or a.get("intensity") == c["intensity"])
            and (c["enabled"] is None or a["enabled"] == c["enabled"])
            for a in cands
        ):
            drop_alarm_cards(key)
            continue
        # 후보가 여럿 · 말한 날짜에 그 일정이 없음 → 어느 알람인지 되물음 (임의로 하나를 고르거나 새로 만들지 않음)
        if len(cands) > 1 or ask:
            drop_alarm_cards(key)
            s["seen"].pop(key, None)  # 답("24일 거")이 같은 추출로 와도 다시 처리
            ev["clarify"].append(f"바꿀 알람이 어느 것인지 — {' · '.join(alarm_text(a) for a in cands[:5])}")
            continue
        # 상대 변경인데 기준이 될 본인 알람이 없음 — 새 알람을 만들지 않음 (꺼진 알람도 시각은 있어 기준이 됨)
        if shift != 0 and cur is None:
            reject(f"{who}{date_ko(day)} {type_ko} 알람 (바꿀 알람 없음)", "NOT_FOUND")
            continue
        if shift_at is None and c["time"] is None and c["intensity"] is None and c["enabled"] is None:
            if cur is not None:
                ev["clarify"].append(
                    f"{who}{date_ko(cur['date'])} {alarm_appt_name(cur)}{_TYPE_KO[cur['type']]} 알람(지금 {cur['time']})을 어떻게 바꿀지"
                )
            elif intent is not None and (c["date"] is not None or c["appointment_ref"] is not None):
                reject(f"{date_ko(day)} 알람 (바꿀 알람 없음)", "NOT_FOUND")
            else:
                ev["clarify"].append(f"{who}{type_ko} 알람을 어떻게 바꿀지")
            continue
        if cur is not None and want_time is None and want_intensity is None and want_enabled is None:
            drop_alarm_cards(key)  # 이미 그 값 — 할 일 없음
            continue
        if new_at is not None and is_past(new_at):
            reject(label, "PAST_TIME")
            continue
        if cur is None and new_at is None:
            reject(label, "NOT_FOUND")
            continue
        # 사용자가 거절한 것은 알릴 것 없음 — 약속 없는 비기상 알람의 NOT_FOUND 거절보다 먼저 봄 (리뷰 #261)
        if c["save"] == "DECLINED":
            drop_alarm_cards(key)
            continue
        # 고치라는 말인데 바꿀 알람이 없음 — 새 알람(ALARM_NEW)으로 만들지 않음 ("새로 · 추가"라고 하면 만듦)
        if cur is None and intent is not None and intent["edit"] and not intent["add"]:
            target_day = day if new_at is None else new_at["date"]
            reject(f"{who}{date_ko(target_day)} {type_ko} 알람 (바꿀 알람 없음)", "NOT_FOUND")
            continue
        # 약속 없이 새로 만드는 알람은 기상만 — 약속에 딸린 알람이 없는 약속을 가리키면 그 약속의 알람 계산은 L1 몫 (카드 [수정])
        if cur is None and (c["type"] != "WAKE" or c["appointment_ref"] is not None):
            reject(label, "NOT_FOUND")
            continue
        # 같은 턴의 준비시간 가감으로 이미 그 시각이 되는 본인 알람 시각 변경은 카드로 만들지 않음 — T2가 서버 계산 결과를 알람 변경으로 함께 적은 것
        if (
            cur is not None
            and new_at is not None
            and want_intensity is None
            and want_enabled is None
            and implied_by_prep(cur, new_at)
        ):
            drop_alarm_cards(key)
            continue
        if cur is not None:
            # 있는 약속의 알람 고침 — 시각을 바꾸면 앱이 계산, 강도 · 켜고 끄기만이면 바로 READY
            edit = {"appointment_id": cur["appointment_ref"]} if "appointment_ref" in cur else {}
            if new_at is not None:
                edit["times"] = {c["type"]: local_to_iso(new_at["date"], new_at["time"])}
            if want_intensity is not None:
                lv = _level_of_intensity(want_intensity)
                edit["levels"] = {"sound": lv, "voice": lv, "vibration": lv}
            if want_enabled is not None:
                edit["enabled"] = {c["type"]: want_enabled}
            drop_alarm_cards(key, pkey)
            # 같은 일정의 다른 알람 시각을 고치는 열린 카드가 있으면 한 카드로 합침 — 두 카드로 나뉘면 각 카드가 따로 계산돼
            #   순서 충돌로 막히고, 하나만 저장돼 다른 하나가 빠짐. 합친 카드는 한 번의 [바꾸기]로 둘 다 저장
            cur_ref = cur.get("appointment_ref", _UNDEF)
            sib = None
            if new_at is not None and cur_ref is not None:
                for x in s["cards"]:
                    x_edit = _edit_of(x)
                    if not (
                        x["kind"] == "ALARM_EDIT"
                        and x["status"] in _OPEN_STATUS
                        and x.get("edit") is not None
                        and x_edit.get("appointment_id", _UNDEF) == cur_ref
                        and "times" in x_edit
                        and "prepare_delta" not in x_edit
                    ):
                        continue
                    other = pkey_of(x["id"])
                    if other is not None and other != pkey and not other.startswith(key):
                        sib = x
                        break
            summary = label
            if sib is not None and sib.get("edit") is not None:
                sib_edit = sib["edit"]
                edit["times"] = {**sib_edit["times"], **(edit.get("times") or {})}
                if "levels" not in edit and "levels" in sib_edit:
                    edit["levels"] = sib_edit["levels"]
                if "enabled" in sib_edit:
                    edit["enabled"] = {**sib_edit["enabled"], **(edit.get("enabled") or {})}
                summary = times_label(cur, edit["times"])
            upsert_card(
                {"kind": "ALARM_CHANGE", "key": pkey, "item": c, "summary": summary, "target_ref": None},
                "ALARM_EDIT",
                _set_card(summary, edit),
                c["save"],
                None if sib is None else sib["id"],
            )
        elif new_at is not None:
            # 본인 알람을 새로 만드는데 같은 분에 이미 켜진 본인 알람이 있으면 두 번 울리지 않게 만들지 않음 (072)
            twin = same_minute_alarm(new_at)
            if twin is not None:
                drop_alarm_cards(key)
                ev["conflicts"] = [
                    *(ev.get("conflicts") or []),
                    f"{date_ko(twin['date'])} {twin['time']} {type_ko} 알람 안 만듦 — 같은 시각 {_TYPE_KO[twin['type']]} 알람이 이미 있음",
                ]
                continue
            edit = {
                "at": local_to_iso(new_at["date"], new_at["time"]),
                "level": None if c["intensity"] is None else _level_of_intensity(c["intensity"]),
            }
            drop_alarm_cards(key, key)  # 같은 키의 카드는 남겨 이어 씀
            upsert_card(
                {"kind": "ALARM_CHANGE", "key": key, "item": c, "summary": label, "target_ref": None},
                "ALARM_NEW",
                _set_card(label, edit),
                c["save"],
            )

    # ── 바로잡는 말("아니 그거 말고 …") ── 이번 추출에 없는 앞 요청의 열린 카드(일정 · 알람)는 거둠 — 잘못 짚은 카드를 그대로 두거나 다시 쓰지 않게.
    #   바로잡는 말일 때만 (추출이 흔들려 한 항목을 빠뜨린 것만으로는 안 거둠). 준비시간 카드는 따로 (아래)
    if intent is not None and intent["correct"]:
        for pid in list(s["pending"]):
            e = s["pending"][pid]
            if (
                e["key"] == "prep"
                or pid in touched
                or e["key"] in present_keys
                or re.sub(r"#[^\n\r\u2028\u2029]*\Z", "", e["key"], count=1) in alarm_keys
            ):
                continue
            drop_pending(e["key"], pid)
            s["seen"].pop(e["key"], None)  # 같은 요청을 나중에 다시 하면 새로 처리

    # ── 내일만 준비시간 가감 ── (준비시간 범위는 day 고정: 내일 기상 기준 일정 — 그날 가장 이른 켜진 기상 알람의 약속)
    pa = extract.get("prep_adjustment")
    # 알람 상대 변경 말에서 뽑힌 준비시간 가감은 버리고 표시(#alarm)만 남김 — 다음 말에 다시 적혀도 처리하지 않고,
    #   알람 말 없이 준비시간을 바꿔 달라고 하면(prep_asked와 같은 기준) 같은 값이어도 처리
    prep_sig = js.js_json([pa["direction"], pa.get("minutes"), pa.get("save")]) if pa is not None else ""
    if pa is not None and alarm_shift_turn and s["seen"].get("prep") != prep_sig:
        s["seen"]["prep"] = f"{prep_sig}#alarm"
    prep_echo = (
        pa is not None
        and s["seen"].get("prep") == f"{prep_sig}#alarm"
        and intent is not None
        and not prep_asked([{"role": "user", "text": intent["text"]}])
    )
    if pa is not None and not alarm_shift_turn and not prep_echo and once("prep", prep_sig):
        delta = _prep_delta_of(pa)
        tomorrow_wake = prep_anchor_wake()
        # 저장 전 카드가 내일 첫 일정이면 그 카드에 붙임 (저장 뒤 앱이 한 번 더)
        first_card = next(
            (
                c
                for c in s["cards"]
                if c["kind"] == "APPT_NEW"
                and c["status"] in _OPEN_STATUS
                and (c.get("draft") or {}).get("date") == ctx["dates"]["tomorrow"]
                and c["first_of_day"]
            ),
            None,
        )
        if pa.get("save") == "DECLINED":
            if first_card is not None and "prepare_delta" in _edit_of(first_card):
                first_card["edit"] = None
                touched.add(first_card["id"])
            drop_pending("prep")
        elif first_card is not None:
            first_card["edit"] = {"prepare_delta": delta}
            first_card["highlight"] = pa.get("save") == "CONFIRMED"
            touched.add(first_card["id"])
            if first_card["status"] == "READY":
                _push_pending(ev, first_card, s)
        elif tomorrow_wake is not None:
            anchor = tomorrow_wake["appointment_ref"]
            text = "내일만 준비시간 원래대로" if delta == 0 else f"내일만 준비시간 {_signed(delta)}"
            upsert_card(
                {
                    "kind": "ALARM_CHANGE",
                    "key": "prep",
                    "item": {**pa},
                    "summary": text,
                    "target_ref": anchor,
                },
                "ALARM_EDIT",
                _set_card(text, {"appointment_id": anchor, "prepare_delta": delta}),
                "UNCONFIRMED" if pa.get("save") is None else pa["save"],
            )
        else:
            reject("내일 준비시간", "NOT_FOUND")  # 준비시간을 바꿀 내일 일정이 없음

    # ── 사실 확인 · 정정 — 출발 · 도착 시각 정정은 앱이 반영, 기상은 함수가 없어 대상 없음 ──
    def add_fix(fact: dict, label: str, action: str, to: str | None, approx: Any) -> None:
        s["fixSeq"] += 1
        s["fixes"].append(
            {
                "id": f"x{s['fixSeq']}",
                "fact": fact["id"],
                "kind": fact["kind"],
                "participant_id": None,
                "action": action,
                "to": to,
                "status": "PENDING",
                "label": label,
                "approx": approx,
            }
        )

    for f in extract["fact_feedback"]:
        if not once(f"fact:{f['fact_id']}", js.js_json([f["status"], f["value_time"], f.get("approx")])):
            continue
        fact = next((x for x in ctx["today"]["facts"] if x["id"] == f["fact_id"]), None)
        if fact is None:
            reject(f"기록 {f['fact_id']}", "NOT_FOUND")
            continue
        # 기록과 같은 값으로 '정정' = 확인 (030)
        same = (
            f["status"] == "CORRECTED"
            and f["value_time"] is not None
            and fact["time"] is not None
            and f["value_time"] == fact["time"]
        )
        g = {**f, "status": "CONFIRMED"} if same else {**f}
        s["factFeedback"] = [*(x for x in s["factFeedback"] if x["fact_id"] != f["fact_id"]), g]
        label = _FACT_TIME_LABEL.get(fact["kind"]) or FACT_KIND_KO.get(fact["kind"], "undefined")
        fixable = fact["kind"] in FIXABLE_FACT_KINDS
        if g["status"] == "CORRECTED" and g["value_time"] is not None:
            if fixable:
                add_fix(
                    fact,
                    label,
                    "CORRECT",
                    local_to_iso(ctx["dates"]["today"], g["value_time"]),
                    g.get("approx"),
                )
            else:
                reject(f"{label} 기록 정정", "NOT_FOUND")
        # 그런 일 없다고 한(DENIED) 기록도 처리 결과 줄을 줌 — 줄이 없으면 T1이 "빼 둘게요"를 약속함
        if g["status"] == "DENIED":
            at_time = f" {fact['time']}" if fact["time"] is not None else ""
            line = f"기록 정정: {FACT_KIND_KO.get(fact['kind'], 'undefined')}{at_time} → 아님"
            if fact.get("earlier") is True:
                # 앞 출발은 이미 진짜 출발이 아니라 바꿀 값이 없음 — 줄만 (설계 메모 4.5)
                ev["applied"].append(line)
            elif fixable:
                add_fix(fact, label, "DENY", None, False)
            else:
                reject(f"{label} 기록 정정", "NOT_FOUND")

    # ── 안전 — 위기 안내 판단은 서버가: 이 턴 사용자 말에서 위험 표시(T2F safety_flag)가 켜진 턴마다 `위기 안내 필요` 줄을 넘김 (헤드 10/30 B안).
    #   가드가 109를 지우는 건 이 턴 위험 판단이 꺼져 있고 이미 안내한 대화일 때뿐 (guards hotline_repeat · hotline_without_risk)
    #   T2F가 실패 · 시간 초과로 이 턴 판단이 아예 없으면 '모름' — 가드는 모델의 109를 지우지 않음
    #   crisisNotified는 '한 번이라도 안내했는지'로 남김(상태 기록 · 시험용)
    s["safetyFlag"] = s["safetyFlag"] or extract["safety_flag"]
    crisis = extract["safety_flag"]
    if crisis:
        s["crisisNotified"] = True
        ev["crisis"] = True

    # ── 일정을 바꿔 달라는 말인데 이번 말로 바뀐 게 없음 (2026-11-25) ──
    #   열린 변경 카드가 있으면 그 카드를 다시 안내, 이미 그 값이면 지금 설정을 알림(note), 그 밖은 바꿀 일정 · 값을 되물음.
    #   알람 · 준비시간 말(intent.alarm · typeNamed)은 알람 쪽이 맡음. 위기 턴은 위기 안내가 먼저라 건너뜀
    quiet = (
        len(touched) == 0
        and len(s["fixes"]) == len(state["fixes"])
        and sum(len(ev[k]) for k in ("applied", "pending", "clarify", "rejected", "alarms"))
        + len(ev.get("conflicts") or [])
        == 0
    )
    # 알람을 몇 분 당기 · 늦추라는 말인데 바꿀 알람을 못 뽑음 — 일정 변경으로 되묻지 않고 알람을 되물음
    shift_ask = bool(
        quiet
        and intent is not None
        and shift_said(intent["text"])
        and (intent["alarm"] or intent["typeNamed"] or last_timed_appt is not None)
        and not extract["safety_flag"]
    )
    if shift_ask:
        _ask(
            ev,
            "바꿀 알람이 어느 일정의 어떤 알람(기상 · 준비 · 출발)인지와 몇 분 바꿀지",
            "어느 일정의 어떤 알람을 몇 분 바꿀까요?",
        )
    if (
        not shift_ask
        and quiet
        and intent is not None
        and intent["edit"]
        and not intent["add"]
        and not intent["alarm"]
        and not intent["typeNamed"]
        and extract.get("prep_adjustment", _UNDEF) is None
        and not extract["safety_flag"]
    ):

        def target_of(x: dict) -> dict | None:
            if x["ref"]:
                return appt_by_ref(x["ref"])
            found = [] if norm_title(x["title"]) == "" else existing_for(x)
            return found[0] if len(found) == 1 else None

        named = [] if hits is None else [a for a in s["appointments"] if a["ref"] in hits["best"]]
        pairs = [(x, target_of(x)) for x in extract["appointments"]]
        said = next((pair for pair in pairs if pair[1] is not None), None)
        target = named[0] if len(named) == 1 else None
        if said is not None:
            target = said[1]

        def when(a: dict) -> str:
            minutes = to_minutes(a["time"])
            return f"{date_ko(a['date'])} {spoken_time(js.js_floor(minutes / 60), js.js_mod(minutes, 60))}"

        open_card = None
        if target is not None:
            open_card = next(
                (
                    c
                    for c in s["cards"]
                    if c["kind"] == "APPT_OPEN"
                    and c["status"] in _OPEN_STATUS
                    and _edit_of(c).get("appointment_id", _UNDEF) == target["ref"]
                ),
                None,
            )

        def keeps(x: dict, f: str) -> bool:
            value = x.get(f)
            current = target.get(f, _UNDEF)
            return (current if value is None else value) == current

        unchanged = (
            said is not None
            and target is not None
            and said[0]["unclear"] is None
            and all(keeps(said[0], f) for f in _APPT_FIELDS)
        )
        if open_card is not None:
            # 같은 변경을 다시 청함 — 아직 [변경하기] 전인 그 카드로
            touched.add(open_card["id"])
            if open_card["status"] == "READY":
                _push_pending(ev, open_card, s)
        elif said is not None and target is not None and not unchanged:
            # 지금 값과 다른 변경인데 처리 기록(seen)이 걸러 냄 — [변경 안 함]한 카드를 같은 말로 다시 청함. 되묻지 않고 이번 말로 다시 처리
            key = appt_key(said[0])
            s["seen"][key] = appt_sig(said[0])
            change_appt({**said[0], "ref": target["ref"]}, key, target["ref"])
        elif unchanged and target is not None:
            w = when(target)
            place = (
                f", 장소는 {target['place']}"
                if said is not None and said[0].get("place") and target.get("place")
                else ""
            )
            ev["note"] = (
                f"'{target['title']}' 일정은 이미 {w}{place}{_josa(w if place == '' else target['place'], '으로', '로')} 되어 있어요."
            )
        elif target is not None:
            w = when(target)
            _ask(
                ev,
                f"'{target['title']}'(지금 {date_ko(target['date'])} {target['time']}) 일정을 무엇으로 바꿀지 — 바뀔 날짜 · 시각 · 장소",
                f"지금 '{target['title']}' 일정은 {w}{_josa(w, '이에요', '예요')}. 언제로 바꿀까요?",
            )
        else:
            _ask(
                ev, "바꿀 일정이 어느 것인지와 바뀔 날짜 · 시각", "어떤 일정을 언제로 바꿀지 알려 주시겠어요?"
            )

    # ── 앱 일 ── (위기 턴은 앱 일을 다음 턴으로 미룸 — 위기 안내가 먼저, 지침 12)
    open_cards = [c for c in s["cards"] if c["status"] == "NEEDS_ESTIMATE"]
    open_fixes = [x for x in s["fixes"] if x["status"] in ("PENDING", "SENT")]
    deferred = crisis and len(open_cards) + len(open_fixes) > 0
    tasks = False
    if not crisis and len(open_cards) + len(open_fixes) > 0:
        for x in open_fixes:
            x["status"] = "SENT"
        for c in open_cards:
            touched.add(c["id"])
        s["awaiting"] = {
            "after_turn": after_turn,
            "cards": [c["id"] for c in open_cards],
            "fixes": [x["id"] for x in open_fixes],
        }
        tasks = True
    else:
        s["awaiting"] = None

    s["events"] = [*(e for e in s["events"] if e["after_turn"] != after_turn), ev]
    s["applied"].extend(ev["applied"])
    sent = [_to_fix(f) for f in s["fixes"] if f["status"] == "SENT"] if tasks else []
    return {
        "state": s,
        "event": ev,
        "cards": [c for c in s["cards"] if c["id"] in touched],
        "fixes": sent,
        "tasks": tasks,
        "deferred": deferred,
    }


# ───────── 앱 일 결과 ─────────
# TaskOutcome {ok: True, state, event, cards, fixes, unknown(모르는 카드 · 정정 번호 — voice-turn이 NOT_FOUND로),
#   invalid(앱이 보낸 요약이 범위 밖이라 안 쓴 카드 id → 이유), done(기다리던 앱 일이 모두 끝났는지)}


def _appt_at_of(c: dict, s: dict) -> dict | None:
    """카드가 가리키는 약속 시각 (새 약속은 초안, 알람 고침은 있는 약속)"""
    if c["kind"] == "APPT_NEW" and c["draft"]:
        return {"date": c["draft"]["date"], "time": c["draft"]["time"]}
    ref = _edit_of(c).get("appointment_id")
    a = next((x for x in s["appointments"] if x["ref"] == ref), None) if ref else None
    if a is None:
        return None
    # 약속 변경 카드의 알람은 바뀐 날짜 · 시각 기준
    changes = (_edit_of(c).get("changes") if c["kind"] == "APPT_OPEN" else None) or {}
    date = changes.get("date")
    time = changes.get("time")
    return {"date": a["date"] if date is None else date, "time": a["time"] if time is None else time}


def apply_task_results(state: dict, results: dict, ctx: dict, after_turn: int) -> dict:
    """앱이 계산한 카드 상태 · 기록 정정 결과를 반영함 (voice-turn `results`). 같은 사용자 말 j 뒤 처리 결과에 이어서 채움:
      READY → '확인 필요 [c#]' 줄 · NEEDS_PLACE → '되물을 것: … (카드의 [장소 고르기])' · FAILED → '되물을 것: {앱 문구}'
      정정 ok → '저장됨: …정정' · 실패 → '거절: … 기록 정정 (대상 없음)'
    앱이 보낸 요약은 믿지 않고 범위를 검사함(check_digest) — 범위 밖이면 그 카드는 FAILED로 두고 '되물을 것'만 냄.
    입력 모양이 이상하면 {ok: False, reason}."""
    problem = _results_shape_problem(results)
    if problem is not None:
        return {"ok": False, "reason": problem}
    s: dict = copy.deepcopy(state)
    ev = _event_for(s, after_turn)
    now = iso_to_local(ctx["session"]["now"])
    unknown: list[str] = []
    invalid: dict[str, str] = {}
    touched_cards: list[dict] = []
    touched_fixes: list[dict] = []

    for r in results.get("cards") or []:
        c = next((x for x in s["cards"] if x["id"] == r["id"]), None)
        if c is None:
            unknown.append(r["id"])
            continue
        if c["status"] not in _OPEN_STATUS:
            continue  # 이미 저장 · 거절한 카드
        touched_cards.append(c)
        if c["kind"] == "APPT_NEW":
            c["first_of_day"] = _is_first_of_day(s, c)
        title = _card_title(c)
        # 이 카드가 앞서 낸 "되물을 것"(장소 · 계산 실패)은 새 결과로 풀렸거나 바뀌었으므로 지움 (L8 버그 1)
        stale = {place_ask_line(title), f"'{title}' 알람 계산"}
        if isinstance(c.get("error"), str):
            stale.add(c["error"])
        for e in s["events"]:
            e["clarify"] = [line for line in e["clarify"] if line not in stale]
        status = r.get("status")
        if status == "READY":
            est = r.get("estimate")
            reason = check_digest(est, now, _appt_at_of(c, s))
            if reason is None:
                reason = _check_against_card(c, est["alarms"])
            if reason is not None:
                invalid[c["id"]] = reason
                c["status"] = "FAILED"
                c["error"] = f"계산 결과를 쓸 수 없음 ({reason})"
                c["digest"] = None
                ev["clarify"].append(f"'{title}' 알람 계산")
                continue
            c["digest"] = {
                "alarms": [
                    {"kind": a["kind"], "at": a["at"], "enabled": a["enabled"]} for a in est["alarms"]
                ],
                "level": _int_if_integral(est.get("level")),
                "with_wake": est.get("with_wake") is True,
            }
            basis = check_basis(est.get("basis"), _wake_of(c["digest"]), _appt_at_of(c, s))
            if basis is not None:
                c["digest"]["basis"] = basis
            c["status"] = "READY"
            c["error"] = None
            _push_pending(ev, c, s)
        elif status == "NEEDS_PLACE":
            c["status"] = "NEEDS_PLACE"
            c["error"] = None
            ev["clarify"].append(place_ask_line(title))
        elif status == "FAILED":
            c["status"] = "FAILED"
            msg = _clean_app_error(r.get("error"))
            if msg is None:
                msg = f"'{title}' 알람 계산"
            c["error"] = msg
            ev["clarify"].append(msg)
        else:
            unknown.append(r["id"])

    for r in results.get("fixes") or []:
        x = next((f for f in s["fixes"] if f["id"] == r["id"]), None)
        if x is None:
            unknown.append(r["id"])
            continue
        if x["status"] in ("DONE", "FAILED"):
            continue
        touched_fixes.append(x)
        if r.get("ok") is True:
            x["status"] = "DONE"
            if x["action"] == "CORRECT":
                about = "약 " if x["approx"] else ""
                ev["applied"].append(f"{x['label']} 시각 {about}{iso_to_local(x['to'])['time']}으로 정정")
            else:
                kind_ko = FACT_KIND_KO.get(x["kind"], "undefined")
                ev["applied"].append(f"기록 정정: {kind_ko}{_fact_time(ctx, x['fact'])} → 아님")
        else:
            x["status"] = "FAILED"
            ev["rejected"].append({"target": f"{x['label']} 기록 정정", "reason": "NOT_FOUND"})

    still_cards = [c["id"] for c in s["cards"] if c["status"] == "NEEDS_ESTIMATE"]
    still_fixes = [x["id"] for x in s["fixes"] if x["status"] == "SENT"]
    s["awaiting"] = (
        {"after_turn": after_turn, "cards": still_cards, "fixes": still_fixes}
        if len(still_cards) + len(still_fixes) > 0
        else None
    )
    s["applied"].extend([line for line in ev["applied"] if line not in s["applied"]])
    return {
        "ok": True,
        "state": s,
        "event": ev,
        "cards": touched_cards,
        "fixes": [_to_fix(f) for f in touched_fixes],
        "unknown": unknown,
        "invalid": invalid,
        "done": s["awaiting"] is None,
    }


def _fact_time(ctx: dict, fact_id: str) -> str:
    f = next((x for x in ctx["today"]["facts"] if x["id"] == fact_id), None)
    return f" {f['time']}" if f is not None and f.get("time") else ""


# ───────── 카드 버튼 ─────────
# CardOutcome {ok: True, state, event, card, needsReply(True면 T1을 불러 결과를 말하게 함 — 저장됨. 거절 버튼은 상태만),
#   status: OK | NOT_FOUND(모르는 카드) | NOOP(이미 끝난 카드나 저장 없는 카드), invalid(앱이 보낸 알람 요약 중 안 쓴 이유)}

_OTHER_LABEL: dict[str, str] = {"PREPARE": "준비", "DEPARTURE": "출발", "ARRIVE": "도착"}


def apply_card_action(state: dict, action: dict, ctx: dict, after_turn: int) -> dict:
    """카드 버튼(voice-turn `card_action`)을 반영함. 저장은 여기서만 일어남 — 말 "응"은 강조뿐.
      REJECTED: 카드 상태만 바꿈(되돌릴 게 없음), needsReply False.
      SAVED: 앱이 이미 저장한 값(action.alarms)을 믿되 범위를 검사해 받고(check_digest), 처리 결과에 '저장됨: 일정 저장: …'과 새 알람을 담음.
    같은 사용자 말 j 뒤 처리 결과에 이어 씀(없으면 새로 만듦). 입력 모양이 이상하면 {ok: False, reason}."""
    problem = _action_shape_problem(action)
    if problem is not None:
        return {"ok": False, "reason": problem}
    s: dict = copy.deepcopy(state)
    c = next((x for x in s["cards"] if x["id"] == action["id"]), None)

    def outcome(event: dict, status: str, needs_reply: bool = False, invalid: str | None = None) -> dict:
        return {
            "ok": True,
            "state": s,
            "event": event,
            "card": c,
            "needsReply": needs_reply,
            "status": status,
            "invalid": invalid,
        }

    if c is None:
        return outcome(_event_for(s, after_turn), "NOT_FOUND")
    if c["status"] not in _OPEN_STATUS:
        return outcome(_event_for(s, after_turn), "NOOP")

    if action["action"] == "REJECTED":
        _forget_lines(s, _card_ask_lines(c))  # 거절한 카드의 질문은 다시 묻지 않음
        c["status"] = "REJECTED"
        c["highlight"] = False
        s["pending"].pop(c["id"], None)
        # 같은 말(T2F가 현재 상태를 되풀이)이 다시 와도 카드를 또 만들지 않음 — seen 서명이 같으면 건너뛰고, 재료가 바뀌면 새 카드
        return outcome(_event_for(s, after_turn), "OK")
    if action["action"] == "GROUP":
        # 그룹 · 개인 일정 칩 — 고를 수 있는 그룹(가입한 그룹 중 카드 후보)만. 저장은 여전히 [저장]으로
        if c["kind"] != "APPT_NEW" or "group" not in c:
            return outcome(_event_for(s, after_turn), "NOOP")
        gid = action.get("group_id")
        pick = None if gid is None else next((g for g in c["group"]["candidates"] if g["id"] == gid), None)
        if gid is not None and pick is None:
            return {"ok": False, "reason": "card_action.group_id가 고를 수 있는 그룹이 아님"}
        _forget_lines(s, [group_question(c)])  # 고른 뒤엔 그룹 질문을 다시 쓰지 않음
        c["group"] = {
            **c["group"],
            "choice": "PERSONAL" if pick is None else "GROUP",
            "id": None if pick is None else pick["id"],
        }
        ev = _event_for(s, after_turn)
        if c["status"] == "READY":
            _push_pending(ev, c, s)
        return outcome(ev, "OK")

    ev = _event_for(s, after_turn)
    now = iso_to_local(ctx["session"]["now"])
    raw_alarms = action.get("alarms")
    if raw_alarms is None:
        raw_alarms = []
    reason = check_digest({"alarms": raw_alarms}, now, _appt_at_of(c, s))
    if reason is None:
        reason = _check_against_card(c, raw_alarms)
    alarms = raw_alarms if reason is None else []
    entry = s["pending"].get(c["id"])
    base = c["summary"] if entry is None else entry["summary"]

    def add_alarm(a: dict, appt_ref: str | None) -> dict:
        at = iso_to_local(a["at"])
        s["alarmSeq"] += 1  # 'al9'처럼 알람 별칭
        plan = {
            "ref": f"al{s['alarmSeq']}",
            "owner": "u0",
            "type": a["kind"],
            "date": at["date"],
            "time": at["time"],
            "intensity": _intensity_of_level(a.get("level")),
            "appointment_ref": appt_ref,
            "enabled": a["enabled"],
            "change": "NEW",
        }
        s["alarms"].append(plan)
        return plan

    others: list[str] = []

    def note_other(kind: str) -> None:
        label = _OTHER_LABEL.get(kind)
        if label is not None and label not in others:
            others.append(label)

    if c["kind"] == "APPT_NEW":
        d = c["draft"]
        s["apptSeq"] += 1
        ref = f"a{s['apptSeq']}"
        # 장소를 고르기 전에 저장함([장소 없이 저장]) — 들은 장소는 저장되지 않았으니 장소 미정으로 적고 알람 없음을 알림
        place_pending = c["status"] == "NEEDS_PLACE"
        # 저장한 카드의 질문(그룹 선택 · 장소 고르기 · 기상 확인 …)은 모두 풀림
        _forget_lines(s, _card_ask_lines(c))
        group = c.get("group")
        saved = {
            "ref": ref,
            "title": d["title"],
            "date": d["date"],
            "time": d["time"],
            "place": None if place_pending else d["place"],
            "importance": d["importance"],
            "importance_confirmed": d["importance"] is not None,
            "transport": d["transport"],
            "travel_minutes": None,
            "repeat": "WEEKLY" if len(d["repeat"]) > 0 else "NONE",
        }
        if group is not None and group["choice"] == "GROUP":
            saved["group"] = _group_name(group)
        s["appointments"].append(saved)
        entry_key = None if entry is None else entry.get("key")
        s["createdKeys"][ref] = (
            f"appt:{norm_title(d['title'])}|{d['date']}|{d['time']}" if entry_key is None else entry_key
        )
        if action.get("appointment_id"):
            s["bound"][ref] = action["appointment_id"]
        c["appointment_id"] = action.get("appointment_id")
        grouped = _group_saved_text(c)
        if place_pending:
            line = f"일정 저장: {appointment_summary({**d, 'place': None})} · 장소 미정이라 알람은 아직 없음 (장소를 정한 뒤 알람 설정에서)"
        else:
            line = f"일정 저장: {base}"
        ev["applied"].append(line + (f" · {grouped}" if grouped else ""))
        for a in alarms:
            plan = add_alarm({**a, "level": a.get("level")}, ref)
            if a["kind"] == "WAKE" and c["first_of_day"]:
                ev["alarms"].append(plan)
            else:
                note_other(a["kind"])
        if others:
            ev["applied"].append(f"그 밖의 알람({' · '.join(others)})도 같이 맞춤")
        edit = _edit_of(c)
        if "prepare_delta" in edit:
            delta = edit["prepare_delta"]
            ev["applied"].append(
                "내일만 준비시간 원래대로"
                if _is_num(delta, 0)
                else f"내일만 준비시간 원래보다 {_signed(delta)}"
            )
    elif c["kind"] in ("ALARM_EDIT", "APPT_OPEN"):
        appt_ref = _edit_of(c).get("appointment_id")
        if c["kind"] == "APPT_OPEN":
            # 앱이 이미 고침 — 대화 상태의 그 약속도 바뀐 값으로 (같은 약속을 새로 만들지 않음)
            a = next((x for x in s["appointments"] if x["ref"] == appt_ref), None)
            changed = _edit_of(c).get("changes") or {}
            if a is not None:
                a.update(changed)
                if "importance" in changed:
                    a["importance_confirmed"] = True
            _forget_lines(s, _card_ask_lines(c))
        asked = {*(_edit_of(c).get("times") or {}), *(_edit_of(c).get("enabled") or {})}
        for a in alarms:
            at = iso_to_local(a["at"])
            cur = _find_alarm(s, type=a["kind"], appointment_ref=appt_ref)
            if cur is not None:
                level = a.get("level")
                intensity = cur.get("intensity") if level is None else _intensity_of_level(level)
                cur.update(
                    {
                        "date": at["date"],
                        "time": at["time"],
                        "enabled": a["enabled"],
                        "intensity": intensity,
                        "change": "CHANGED",
                    }
                )
                plan = cur
            else:
                plan = add_alarm({**a, "level": a.get("level")}, appt_ref)
            if a["kind"] == "WAKE" or a["kind"] in asked:
                ev["alarms"].append({**plan})
            else:
                note_other(a["kind"])
        ev["applied"].append(
            f"일정 변경: {base.removeprefix('변경: ')}" if c["kind"] == "APPT_OPEN" else f"알람 변경: {base}"
        )
        if others:
            ev["applied"].append(f"그 밖의 알람({' · '.join(others)})도 같이 맞춤")
    elif c["kind"] == "ALARM_NEW":
        first = alarms[0] if alarms else None
        if first is not None:
            plan = add_alarm({**first, "kind": "WAKE", "level": first.get("level")}, None)
        else:
            edit = _edit_of(c)
            plan = add_alarm(
                {"kind": "WAKE", "at": edit.get("at"), "enabled": True, "level": edit.get("level")}, None
            )
        if action.get("appointment_id"):
            s["bound"][plan["ref"]] = action["appointment_id"]
        ev["alarms"].append({**plan})
        ev["applied"].append(f"알람 변경: {base}")

    c["status"] = "SAVED"
    c["highlight"] = False
    s["pending"].pop(c["id"], None)
    s["applied"].extend([line for line in ev["applied"] if line not in s["applied"]])
    return outcome(ev, "OK", True, reason)


# ───────── 서버 질문 고르기 (설계 메모 4.3) ─────────
# AskedQuestion {kind, subject_key, asked_at(ISO)} — user_questions 한 줄
# QuestionHistory {askedInConversation(이번 대화에서 서버 질문을 이미 했는지), recent(최근 질문 기록 — 모든 채널)}

QUESTION_PER_DAY = 1
QUESTION_PER_WEEK = 3
# 같은 대상(subject_key)을 다시 묻지 않는 시간
QUESTION_SAME_KEY_HOURS = 24


def question_subject_key(kind: str, a: dict) -> str:
    """질문 대상 키 — 별칭(a#)이 아니라 일정 날짜 · 제목으로 (대화가 달라도 같은 일정이면 같은 키)"""
    return f"{kind}:{a['date']}|{norm_title(a['title'])}"


def _abs_minutes(iso: str) -> float:
    """로컬 분 단위 절대 시각 (일 수 * 1440 + 분) — 서울 기준"""
    local = iso_to_local(iso)
    return _day_number(local["date"]) * 1440 + to_minutes(local["time"])


def pick_server_question(ctx: dict, history: dict, now: str) -> dict | None:
    """서버 질문 고르기 — PREP_CHECK 하나 (설계 메모 4.3). 답에 따라 내일 기상이 10분 바뀔 때만 물음:
      ① 내일 사유는 자동 수집이 없음 ② 대상 = 내일 기상 기준 일정의 중요도 HIGH 또는 제목 키워드(HIGH) ∧
      그 기상이 자동 시각(time_source AUTO) ∧ 기상 − 10분이 지금보다 뒤
      ③ 예산: 이번 대화 0개 · 하루 1개 · 7일 3개 미만 · 같은 일정 24시간 안에 안 물음
    해당 없으면 None. now = ISO. 결과 {question, subject_key}."""
    if history["askedInConversation"]:
        return None
    now_abs = _abs_minutes(now)
    recent = history.get("recent")
    if recent is None:
        recent = []
    # '하루' = 대화 기준일(돌아볼 날)의 새벽 4시부터 지금까지 — 23:50에 물은 뒤 00:20 같은 밤 대화에서도 오늘 몫을 이미 쓴 것
    day_start = _day_number(ctx["dates"]["today"]) * 1440 + DAY_START_HOUR * 60
    if sum(1 for q in recent if _abs_minutes(q["asked_at"]) >= day_start) >= QUESTION_PER_DAY:
        return None
    if sum(1 for q in recent if now_abs - _abs_minutes(q["asked_at"]) < 7 * 1440) >= QUESTION_PER_WEEK:
        return None

    tomorrow_appts = ctx["tomorrow"]["appointments"]
    wakes = sorted(
        (
            a
            for a in ctx["tomorrow"]["alarms"]
            if a["owner"] == "u0"
            and a["type"] == "WAKE"
            and a["enabled"]
            and a["appointment_ref"] is not None
            and any(p["ref"] == a["appointment_ref"] for p in tomorrow_appts)
        ),
        key=cmp_to_key(_cmp_wake),
    )
    if not wakes:
        return None
    wake = wakes[0]
    appt = next(p for p in tomorrow_appts if p["ref"] == wake["appointment_ref"])
    if not (appt.get("importance") == "HIGH" or keyword_importance(appt["title"]) == "HIGH"):
        return None
    source = wake.get("time_source")
    if source is not None and source != "AUTO":
        return None
    if _day_number(wake["date"]) * 1440 + to_minutes(wake["time"]) - PREP_ADJUST_DEFAULT <= now_abs:
        return None

    key = question_subject_key("PREP_CHECK", appt)
    if any(
        q["subject_key"] == key and now_abs - _abs_minutes(q["asked_at"]) < QUESTION_SAME_KEY_HOURS * 60
        for q in recent
    ):
        return None
    return {
        "subject_key": key,
        "question": {
            "id": "q1",
            "kind": "PREP_CHECK",
            "text": f"내일 {appt['time']} {appt['title']} 준비가 평소보다 더 걸릴 것 같아요?",
            "target_ref": appt["ref"],
            "options": [],
        },
    }
