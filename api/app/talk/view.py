"""컨텍스트 → 한국어 글 블록 — 원본: 본 레포 `supabase/functions/_shared/ai/view.ts` (1:1 이식)

프롬프트 입력 모양이라 순수 · 결정적(같은 입력 → 같은 바이트). 현재 시각을 읽지 않음.
글 모양을 바꾸면 VIEW_VERSION을 올림. 프롬프트가 부르는 머리말 이름(### 날짜 · ### 오늘 기록 …)은 바꾸지 않음.
형식이 틀린 날짜 · 시각 · 모르는 열거값, record_date와 어긋난 날짜표는 오류(ValueError, 문구는 원본과 같음).
대화 기준일(record_date)은 KST 새벽 4시 경계 — 달력 오늘이거나 어제.
입력 객체는 원본과 같은 칸 이름의 dict, 없는 칸(undefined)은 dict에 없음.
"""

import math
import re
from typing import Any

from app.core.read import js_trim
from app.shared import js

from .types import IMPORTANCE_LABEL, WEEKDAY_KO, WEEKDAYS

VIEW_VERSION = "view.v6"

# ───────── 열거값 → 한국어 ─────────

INTENSITY_KO = {"SOFT": "약하게", "NORMAL": "보통", "STRONG": "강하게"}
ALARM_TYPE_KO = {"WAKE": "기상", "PREPARE": "준비 시작", "DEPARTURE": "출발", "ARRIVE": "도착 확인"}
REJECT_KO = {
    "NO_PERMISSION": "권한 없음",
    "AMBIGUOUS": "모호함",
    "PAST_TIME": "이미 지난 시각",
    "NOT_FOUND": "대상 없음",
}
TRANSPORT_KO = {"WALK": "도보", "TRANSIT": "대중교통", "BUS": "버스", "SUBWAY": "지하철", "CAR": "자동차"}
FACT_KIND_KO = {
    "SLEEP": "어젯밤 취침",
    "WAKE": "기상",
    "SNOOZE": "미루기",
    "DEPART": "출발",
    "ARRIVE": "도착",
    "LATE": "지각",
    "PREP_OVER": "준비 초과",
    "ROUTINE_DONE": "루틴 완료",
}
FACT_SOURCE_KO = {"AUTO": "자동", "ONE_TAP": "원탭", "MANUAL": "직접 입력"}
QUESTION_KIND_KO = {
    "CAUSE": "원인 질문",
    "IMPORTANCE": "중요도 확인",
    "TOMORROW_REASON": "내일 사유 확인",
    "PREP_CHECK": "내일 준비시간 확인",
    "ITEMS": "준비물 확인",
}
RELATION_KO = {"FRIEND": "친구", "GROUP": "그룹", "FAMILY": "가족"}
PENDING_KIND_KO = {"APPOINTMENT": "일정", "IMPORTANCE": "중요도", "ALARM_CHANGE": "알람 변경"}
SESSION_KO = {"BEFORE_SLEEP": "자기 전 대화", "AFTER_WAKE": "기상 후 대화"}
OPENING_KO = {"SUMMARY_FIRST": "요약 먼저", "QUESTION_FIRST": "질문 먼저"}


def _string(value: Any) -> str:
    """String(value) · `${value}`"""
    if value is None:
        return "null"
    if isinstance(value, str):
        return value
    if isinstance(value, int | float):
        return js.js_number_to_string(value)
    if isinstance(value, list):
        return ",".join("" if v is None else _string(v) for v in value)
    return "[object Object]"


def _is_integer(value: Any) -> bool:
    """Number.isInteger — bool은 숫자가 아님"""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    return isinstance(value, int) or value.is_integer()


def pick(mapping: dict[str, str], key: Any, what: str) -> str:
    """열거값 → 라벨. 모르는 값이면 오류."""
    if not isinstance(key, str) or key not in mapping:
        raise ValueError(f"view: 모르는 {what} 값 '{_string(key)}'")
    return mapping[key]


# ───────── 날짜 · 시각 ─────────

# JS \d는 ASCII 숫자만 · $는 맨 끝만
DATE_RE = re.compile(r"\A([0-9]{4})-([0-9]{2})-([0-9]{2})\Z")
TIME_RE = re.compile(r"\A([01][0-9]|2[0-3]):([0-5][0-9])(?::[0-5][0-9])?\Z")
ISO_RE = re.compile(
    r"\A([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2})(?::([0-9]{2})(?:\.[0-9]+)?)?(Z|[+-][0-9]{2}:?[0-9]{2})?\Z"
)
SEOUL_OFFSET_MIN = 540


def pad2(n: int) -> str:
    return f"0{n}" if n < 10 else str(n)


def ymd(d: Any, what: str = "날짜") -> tuple[int, int, int]:
    m = DATE_RE.search(d) if isinstance(d, str) else None
    if not m:
        raise ValueError(f"view: {what} 형식이 아님 '{_string(d)}' (YYYY-MM-DD)")
    y, mo, da = int(m[1]), int(m[2]), int(m[3])
    # 0~99년은 Date.UTC가 1900~1999년으로 바꿔 버림 — 1000년 전은 받지 않음
    if y < 1000:
        raise ValueError(f"view: 없는 {what} '{d}' (1000년 이후만)")
    last = js.utc_ymd(js.utc_ms(y, mo, 0))[2]
    if mo < 1 or mo > 12 or da < 1 or da > last:
        raise ValueError(f"view: 없는 {what} '{d}'")
    return y, mo, da


def weekday_of(d: str) -> str:
    """날짜의 요일 (달력 계산만, 현재 시각과 무관)"""
    y, mo, da = ymd(d)
    day = js.utc_weekday(js.utc_ms(y, mo - 1, da))  # 0 = 일
    return WEEKDAYS[(day + 6) % 7]


def add_days(d: str, n: int) -> str:
    """날짜 더하기 (n은 음수 가능)"""
    if not _is_integer(n):
        raise ValueError(f"view: addDays 일수는 정수여야 함 '{_string(n)}'")
    y, mo, da = ymd(d)
    ty, tm, td = js.utc_ymd(js.utc_ms(y, mo - 1, da + n))
    return f"{ty}-{pad2(tm)}-{pad2(td)}"


def short_date(d: str) -> str:
    """ "10-09(금)" — 블록 안에서 쓰는 짧은 날짜"""
    ymd(d)
    return f"{d[5:]}({WEEKDAY_KO[weekday_of(d)]})"


def full_date(d: str) -> str:
    """ "2026-10-09(금)" — 모델이 그대로 베껴 쓸 수 있는 날짜"""
    ymd(d)
    return f"{d}({WEEKDAY_KO[weekday_of(d)]})"


def hhmm(t: Any, what: str = "시각") -> str:
    """ "07:40" — 초가 붙어 와도 잘라 냄"""
    m = TIME_RE.search(t) if isinstance(t, str) else None
    if not m:
        raise ValueError(f"view: {what} 형식이 아님 '{_string(t)}' (HH:MM)")
    return f"{m[1]}:{m[2]}"


def spoken_time(hour: int, minute: int) -> str:
    """시각 → 말로 하는 한국어. 00시대 밤 12시 · 01~05시 새벽 · 06~11시 오전 · 12시대 낮 12시 · 13~23시 오후, 0분은 '분' 생략.
    ko의 때 표시 읽기(period_hour)와 같은 뜻이 되게 맞춘 것."""
    if not _is_integer(hour) or hour < 0 or hour > 23 or not _is_integer(minute) or minute < 0 or minute > 59:
        raise ValueError(f"view: 없는 시각 {_string(hour)}:{_string(minute)}")
    hour, minute = int(hour), int(minute)
    if hour == 0:
        part = "밤"
    elif hour < 6:
        part = "새벽"
    elif hour < 12:
        part = "오전"
    elif hour == 12:
        part = "낮"
    else:
        part = "오후"
    h12 = 12 if hour % 12 == 0 else hour % 12
    tail = "" if minute == 0 else f" {minute}분"
    return f"{part} {h12}시{tail}"


_CLOCK_IN_TEXT = re.compile(r"(?<![0-9:])([01]?[0-9]|2[0-3]):([0-5][0-9])(?![0-9:])")


def spokenize_times(text: str) -> str:
    """글 속 'HH:MM'(초 없는 24시간 표기)을 모두 spoken_time으로. 앞뒤가 숫자 · 콜론이면 둠 ('10:30:15' · '3:1')"""
    return _CLOCK_IN_TEXT.sub(lambda m: spoken_time(int(m[1]), int(m[2])), text)


_ZONE_RE = re.compile(r"\A([+-])([0-9]{2}):?([0-9]{2})\Z")


def to_seoul(iso: str) -> dict[str, Any]:
    """ISO 시각 → 서울 로컬 {date, time, hour, month, day} (분 단위, 초 버림). 시간대 표기가 없으면 이미 서울 로컬."""
    m = ISO_RE.search(iso) if isinstance(iso, str) else None
    if not m:
        raise ValueError(f"view: ISO 시각 형식이 아님 '{_string(iso)}'")
    y, mo, da = ymd(f"{m[1]}-{m[2]}-{m[3]}", "now 날짜")
    h, mi = int(m[4]), int(m[5])
    if h > 23 or mi > 59 or (m[6] is not None and int(m[6]) > 59):
        raise ValueError(f"view: 없는 시각 '{iso}'")
    zone = m[7]
    offset = SEOUL_OFFSET_MIN
    if zone == "Z":
        offset = 0
    elif zone:
        z = _ZONE_RE.search(zone)
        # 실제 시간대는 −12:00 ~ +14:00, 분은 59까지
        if not z or int(z[2]) > 14 or int(z[3]) > 59:
            raise ValueError(f"view: 시간대 형식이 아님 '{zone}'")
        offset = (-1 if z[1] == "-" else 1) * (int(z[2]) * 60 + int(z[3]))
    t = js.utc_ms(y, mo - 1, da, h, mi) + (SEOUL_OFFSET_MIN - offset) * 60000
    ty, tm, td = js.utc_ymd(t)
    minutes = (t % js.DAY_MS) // 60_000
    hour, minute = divmod(minutes, 60)
    return {
        "date": f"{ty}-{pad2(tm)}-{pad2(td)}",
        "time": f"{pad2(hour)}:{pad2(minute)}",
        "hour": hour,
        "month": tm,
        "day": td,
    }


def now_label(iso: str) -> str:
    """ "10월 8일(목) 22:30\""""
    n = to_seoul(iso)
    return f"{n['month']}월 {n['day']}일({WEEKDAY_KO[weekday_of(n['date'])]}) {n['time']}"


# ───────── 자유 글 ─────────

# 줄바꿈으로 치는 글자: CR · LF · 세로 탭 · 폼 피드 · 정보 구분자(1C~1E) · NEL(85) · 줄/문단 구분자(2028 · 2029)
# — 어느 렌더러 · 토크나이저가 새 줄로 보든 사용자 말이 '### …' 줄을 만들지 못하게
LINE_BREAK_RE = re.compile(r"\r\n|[\n\r\x0b\x0c\x1c-\x1e\x85  ]")


def one_line(s: str, empty: str = "(빈 글)") -> str:
    """줄마다 앞뒤 공백을 걷고 빈 줄은 버린 뒤 ' / '로 이음. 빈 글이면 대체 문구."""
    if not isinstance(s, str):
        raise ValueError(f"view: 글이 문자열이 아님 '{_string(s)}'")
    t = " / ".join(p for p in (js_trim(part) for part in LINE_BREAK_RE.split(s)) if p != "")
    return empty if t == "" else t


def count(n: Any, what: str) -> int | float | None:
    if n is None:
        return None
    if isinstance(n, bool) or not isinstance(n, int | float) or not math.isfinite(n):
        raise ValueError(f"view: {what} 값이 수가 아님 '{_string(n)}'")
    return n


def by_when(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """날짜 · 시각 순 정렬 (같으면 들어온 순서 유지)"""
    return sorted(items, key=lambda x: f"{_string(x['date'])} {_string(x['time'])}")


# ───────── 날짜 블록 ─────────


def session_now(ctx: dict[str, Any]) -> dict[str, Any]:
    """세션의 지금(서울). 이 보기는 context.v1 · Asia/Seoul(+09:00 고정 계산)만 다룸."""
    version = ctx.get("context_version")
    if version != "context.v1":
        raise ValueError(f"view: 모르는 context_version '{_string(version)}' (context.v1만)")
    timezone = ctx["session"].get("timezone")
    if timezone != "Asia/Seoul":
        raise ValueError(f"view: session.timezone '{_string(timezone)}' — Asia/Seoul만 (+09:00 고정 계산)")
    return to_seoul(ctx["session"]["now"])


def check_dates(d: dict[str, Any], rec: str) -> None:
    """날짜표가 record_date로 만든 값과 같은지 — 모델이 그대로 베끼는 값이라 하나라도 어긋나면 오류"""

    def eq(label: str, got: Any, want: str) -> None:
        ymd(got, label)
        if got != want:
            raise ValueError(f"view: {label} '{got}'가 record_date {rec} 기준 값 '{want}'와 다름")

    eq("dates.today", d.get("today", "undefined"), rec)
    eq("dates.tomorrow", d.get("tomorrow", "undefined"), add_days(rec, 1))
    eq("dates.day_after", d.get("day_after", "undefined"), add_days(rec, 2))
    wd = weekday_of(rec)
    if d.get("weekday_today") != wd:
        got = _string(d.get("weekday_today"))
        raise ValueError(f"view: dates.weekday_today '{got}'가 record_date {rec}의 요일 {wd}와 다름")
    # 주는 월~일, this_week = record_date가 든 주
    monday = add_days(rec, -WEEKDAYS.index(wd))
    for i, k in enumerate(WEEKDAYS):
        this_day = (d.get("this_week") or {}).get(k, "undefined")
        next_day = (d.get("next_week") or {}).get(k, "undefined")
        eq(f"dates.this_week {k}", this_day, add_days(monday, i))
        eq(f"dates.next_week {k}", next_day, add_days(monday, 7 + i))


def view_dates(ctx: dict[str, Any]) -> str:
    """지금: 10월 8일(목) 22:30 · 기록 날짜 2026-10-08 · 자기 전 대화 / 오늘 · 내일 · 모레 / 이번 주 / 다음 주.
    record_date가 달력 어제면(KST 00:00~03:59 대화) 둘째 줄에 새벽 줄. 오늘 · 어제가 아니면 오류."""
    now = session_now(ctx)
    rec = ctx["session"]["record_date"]
    ymd(rec, "record_date")
    midnight_passed = rec != now["date"]
    if midnight_passed and rec != add_days(now["date"], -1):
        raise ValueError(
            f"view: record_date {rec}가 지금({now['date']} {now['time']})의 달력 오늘 · 어제가 아님 — 대화 기준일(dayOf)을 확인"
        )
    d = ctx["dates"]
    check_dates(d, rec)
    session = pick(SESSION_KO, ctx["session"].get("type"), "세션 종류")
    lines = [f"지금: {now_label(ctx['session']['now'])} · 기록 날짜 {rec} · {session}"]
    if midnight_passed:
        # 11/12 01:00 예: '오늘 발표' → 11/11 · '내일 아침 9시' → 11/12 · '3시간 뒤' → 11/12 04:00
        night = (
            f"하루는 새벽 4시에 바뀌어 이 대화의 '오늘'은 {full_date(rec)} · '어제'는 {full_date(add_days(rec, -1))} · '내일'은 {full_date(d['tomorrow'])} · '모레'는 {full_date(d['day_after'])}로 셈"
            f" · '이따가' · 'N시간 뒤' · '자고 일어나서'처럼 지금부터 앞으로를 말하면 지금 시각({full_date(now['date'])} {now['time']}) 기준으로 셈"
            " · 날짜나 오전 · 오후가 분명하지 않거나 셈한 일정이 지금보다 이전이면 사용자에게 확인"
        )
        # 일요일 밤 → 월요일 새벽: 기록상 '이번 주'는 끝난 주라 어느 주인지 모호
        if weekday_of(rec) == "SUN":
            night += " · 달력으로는 이미 월요일이라 '이번 주'·'다음 주'가 어느 주인지도 확인 필요"
        lines.append(night)
    lines.append(
        f"오늘 {full_date(d['today'])} · 내일 {full_date(d['tomorrow'])} · 모레 {full_date(d['day_after'])}"
    )

    def week(w: dict[str, str]) -> str:
        return " · ".join(f"{WEEKDAY_KO[k]} {w[k]}" for k in WEEKDAYS)

    lines.append(f"이번 주: {week(d['this_week'])}")
    lines.append(f"다음 주: {week(d['next_week'])}")
    return "\n".join(lines)


# ───────── 오늘 사실 ─────────


def fact_main(f: dict[str, Any]) -> str:
    """사실 본문 ("지각 20분", "기상 08:37") — 출처 · 약속 표시는 뺀 것.
    minutes의 뜻은 종류마다 다름: 미루기 = 횟수 · 지각/준비 초과 = 분 · 도착 = 지각 분 · 루틴 = 완료 단계 수."""
    label = pick(FACT_KIND_KO, f.get("kind"), "사실 종류")
    # 없는 칸(undefined)은 원본처럼 오류 — 문구에 'undefined'가 남게 같은 글자를 기본값으로
    time = f.get("time", "undefined")
    t = None if time is None else hhmm(time, f"사실 {_string(f.get('id'))} 시각")
    n = count(f.get("minutes", "undefined"), f"사실 {_string(f.get('id'))} minutes")
    at = "" if t is None else f" · {t}"
    text = one_line("" if f.get("text") is None else f["text"], "")
    n_text = "" if n is None else _string(n)
    kind = f["kind"]
    if kind == "SNOOZE":
        main = f"미루기{at}" if n is None else f"미루기 {n_text}번{at}"
    elif kind == "LATE":
        main = f"지각{at}" if n is None else f"지각 {n_text}분{at}"
    elif kind == "PREP_OVER":
        # 'N분 초과'는 'N분 넘게 걸림'으로 읽혀 뜻을 풀어 씀
        main = f"준비가 예상보다 더 걸림{at}" if n is None else f"준비가 예상보다 {n_text}분 더 걸림{at}"
    elif kind == "ARRIVE":
        main = f"도착{'' if t is None else f' {t}'}{'' if n is None else f' · 지각 {n_text}분'}"
    elif kind == "ROUTINE_DONE":
        # 루틴 이름 · 'n/m단계'는 서버 문장에 있음. 문장이 없을 때만 단계 수를 붙임
        main = f"루틴 완료{'' if t is None else f' {t}'}"
        if text != "":
            return f"{main} — {text}"
        return main if n is None else f"{main}{'' if t is None else ' ·'} {n_text}단계"
    else:
        main = f"{label}{'' if t is None else f' {t}'}{'' if n is None else f' · {n_text}분'}"
    # 값이 비어 있는 사실은 서버 문장을 붙임
    if t is None and n is None and text != "":
        main += f" — {text}"
    return main


def fact_line(f: dict[str, Any]) -> str:
    ref = f" · {f['appointment_ref']} 기준" if f.get("appointment_ref") else ""
    src = pick(FACT_SOURCE_KO, f.get("source"), "사실 출처")
    confirmed = " · 확인됨" if f.get("confirmed") else ""
    return f"[{_string(f.get('id'))}] {fact_main(f)}{ref} ({src}{confirmed})"


def view_facts(ctx: dict[str, Any]) -> str:
    """ "[f2] 출발 09:05 (자동)" — 한 줄에 사실 하나, 서버가 준 순서 그대로"""
    facts = ctx["today"]["facts"]
    return "오늘 기록 없음" if len(facts) == 0 else "\n".join(fact_line(f) for f in facts)


# ───────── 확인할 기록 (서버가 고름) ─────────

# 확인 대상에서 빼는 파생 사실 — 원 기록(기상 · 출발 · 도착)에서 서버가 계산하는 값
DERIVED_FACTS = ("LATE", "PREP_OVER")
# 고르는 순서 — 출발 · 도착 감지 먼저(자동 감지 오류가 가장 잦음), 다음 기상
CONFIRM_RANK = {
    "DEPART": 0,
    "ARRIVE": 0,
    "WAKE": 1,
    "SLEEP": 2,
    "SNOOZE": 3,
    "ROUTINE_DONE": 4,
    "LATE": 9,
    "PREP_OVER": 9,
}
CONFIRM_FACTS_MAX = 3
CONFIRM_FACTS_MIN = 2
# 대화로 고칠 길이 붙은 사실 종류 — 출발 · 도착은 정정 함수가 있음. 기상은 대화 정정 함수가 생길 때까지 읽어 주기만 함
FIXABLE_FACT_KINDS = ["DEPART", "ARRIVE"]

# 서버 규칙: 자동 감지 값만(원탭 · 직접 · 대화로 받은 값은 confirmed) · 채우기 없음 · 기상 기록은 읽지 않음(고칠 길이 생기면 다시 넣음)
# 옵션 칸: wakeAlways(기본 True) · fill(기본 True) · kinds(기본 모두) · departFirst(기본 False — 출발 → 도착 → 앞 출발 차례)
SERVER_CONFIRM_OPTS: dict[str, Any] = {
    "wakeAlways": True,
    "fill": False,
    "kinds": [*FIXABLE_FACT_KINDS],
    "departFirst": True,
}


def pick_confirm_facts(ctx: dict[str, Any], opts: dict[str, Any] | None = None) -> list[str]:
    """서버가 고르는 '확인할 기록' — 확인됨 · 파생(지각 · 준비 초과)은 뺌. 자동 · 미확인 출발 · 도착 · 기상 3개까지,
    2개보다 적으면 나머지로 채움(fill). 자동 · 미확인 기상은 늘 넣음(wakeAlways). 결과는 서버가 준 순서의 f# 목록."""
    opts = {} if opts is None else opts

    def rank(f: dict[str, Any]) -> int:
        pick(FACT_KIND_KO, f.get("kind"), "사실 종류")  # 모르는 종류면 오류
        return (0 if f.get("source") == "AUTO" else 10) + CONFIRM_RANK[f["kind"]]

    # 같은 등급 안의 차례(departFirst): 출발 0 → 도착 1 → 앞 출발 2
    def sub(f: dict[str, Any]) -> int:
        return 2 if f.get("earlier") is True else (1 if f["kind"] == "ARRIVE" else 0)

    kinds = opts.get("kinds")
    ranked = [(f, i, rank(f)) for i, f in enumerate(ctx["today"]["facts"])]
    cands = sorted(
        (
            c
            for c in ranked
            if not c[0].get("confirmed")
            and c[0]["kind"] not in DERIVED_FACTS
            and (kinds is None or c[0]["kind"] in kinds)
        ),
        key=lambda c: (c[2], sub(c[0]) if opts.get("departFirst") else 0, c[1]),
    )
    auto = [c for c in cands if c[2] <= CONFIRM_RANK["WAKE"]]
    # 자동 · 미확인 기상 기록이 있으면 첫 번째를 꼭 넣고, 남은 자리를 출발 · 도착(없으면 다른 기상)으로
    wake = None
    if opts.get("wakeAlways") is not False:
        wakes = sorted((c for c in auto if c[0]["kind"] == "WAKE"), key=lambda c: c[1])
        wake = wakes[0] if wakes else None
    rest = [c for c in auto if c is not wake]
    picked = [wake, *rest[: CONFIRM_FACTS_MAX - 1]] if wake else rest[:CONFIRM_FACTS_MAX]
    if opts.get("fill") is not False:
        for c in cands:
            if len(picked) >= CONFIRM_FACTS_MIN:
                break
            if all(p is not c for p in picked):
                picked.append(c)
    return [c[0]["id"] for c in sorted(picked, key=lambda c: c[1])]


def view_confirm_facts(ids: list[str]) -> str:
    """ "확인할 기록(서버가 고름): f2 · f4\""""
    body = "없음" if len(ids) == 0 else " · ".join(one_line(i) for i in ids)
    return f"확인할 기록(서버가 고름): {body}"


# ───────── 일정 ─────────


def importance_text(a: dict[str, Any]) -> str:
    if a.get("importance", "") is None:
        return "중요도 미정"
    label = pick(IMPORTANCE_LABEL, a.get("importance"), "중요도")
    unconfirmed = "" if a.get("importance_confirmed") else ", 미확인"
    return f"중요도 {label}({a['importance']}{unconfirmed})"


def move_text(a: dict[str, Any]) -> str:
    tr = None if a.get("transport", "") is None else pick(TRANSPORT_KO, a.get("transport"), "이동 수단")
    mins = count(a.get("travel_minutes", "undefined"), f"일정 {_string(a.get('ref'))} travel_minutes")
    if tr is not None and mins is not None:
        return f"이동 {tr} {_string(mins)}분"
    if tr is not None:
        return f"이동 {tr}"
    if mins is not None:
        return f"이동 {_string(mins)}분"
    return "이동 미정"


def appt_head(a: dict[str, Any]) -> str:
    ref = _string(a.get("ref"))
    date = short_date(a.get("date"))
    time = hhmm(a.get("time"), f"일정 {ref} 시각")
    return f"[{ref}] {date} {time} {one_line(a.get('title'), '(제목 없음)')}"


def is_before(date: str, time: str, now: dict[str, Any]) -> bool:
    """지금(서울)보다 이른 날짜 · 시각인지 — 같은 분은 안 지남"""
    return f"{date} {time}" < f"{now['date']} {now['time']}"


def appt_line(a: dict[str, Any], now: dict[str, Any] | None = None) -> str:
    place = "" if a.get("place", "") is None else one_line(a.get("place"), "")
    head = appt_head(a)
    # 시작 시각이 이미 지난 일정 — 앞일로 안내하지 않게
    past = now is not None and is_before(a["date"], hhmm(a["time"]), now)
    parts = [
        f"{head} · 지남" if past else head,
        "장소 미정" if place == "" else f"장소 {place}",
        importance_text(a),
        move_text(a),
    ]
    if "group" in a:
        parts.append("그룹 약속" if a["group"] == "" else f"그룹 약속({one_line(a['group'])})")
    repeat = a.get("repeat")
    if repeat == "WEEKLY":
        parts.append("매주 반복")
    elif repeat != "NONE":
        raise ValueError(f"view: 모르는 반복 값 '{_string(repeat)}'")
    return " · ".join(parts)


def view_appointments(items: list[dict[str, Any]], label: str, now: str | None = None) -> str:
    """ "[a2] 10-09(금) 10:00 캡스톤 발표 · 장소 강남 · …" 날짜 · 시각 순. 비었으면 "{label} 없음".
    now(ISO)를 주면 시작 시각이 지난 일정 제목 뒤에 '지남'."""
    n = None if now is None else to_seoul(now)
    if len(items) == 0:
        return f"{label} 없음"
    return "\n".join(appt_line(a, n) for a in by_when(items))


# ───────── 알람 ─────────


def owner_label(alias: str, names: dict[str, str]) -> str:
    return f"{one_line(names[alias])}({alias})" if alias in names else alias


def alarm_line(a: dict[str, Any], o: dict[str, Any]) -> str:
    """o: date? · now? · names · changedAfter? · isNew?(changedAfter와 함께 — '새로 생김' · '바뀜')"""
    ref = _string(a.get("ref"))
    ymd(a.get("date"), f"알람 {ref} 날짜")
    time = hhmm(a.get("time"), f"알람 {ref} 시각")
    same_day = "date" in o and a["date"] == o["date"]
    when = time if same_day else f"{short_date(a['date'])} {time}"
    kind = pick(ALARM_TYPE_KO, a.get("type"), "알람 종류")
    intensity = pick(INTENSITY_KO, a.get("intensity"), "강도")
    parts = [f"[{ref}] {kind} {when}", f"{intensity}({a['intensity']})"]
    if a.get("appointment_ref"):
        parts.append(f"{a['appointment_ref']} 기준")
    if a.get("owner") != "u0":
        parts.append(f"{owner_label(a.get('owner'), o['names'])} 알람")
    if not a.get("enabled"):
        parts.append("꺼짐")
    if o.get("now") and is_before(a["date"], time, o["now"]):
        parts.append("지남")
    if "changedAfter" in o:
        mark = "새로 생김" if o.get("isNew") else "바뀜"
        parts.append(f"{mark}(사용자 말 {_string(o['changedAfter'])} 뒤)")
    return " · ".join(parts)


def view_alarms(items: list[dict[str, Any]], opts: dict[str, Any] | None = None) -> str:
    """ "[al1] 기상 07:40 · 강하게(STRONG) · a2 기준" — 날짜 · 시각 순.
    opts: date?(이 날짜 알람은 시각만) · now?(지난 알람에 '지남') · names?(별칭 → 이름) · label?(비었을 때 앞말)"""
    opts = {} if opts is None else opts
    if len(items) == 0:
        label = opts.get("label")
        return f"{'알람' if label is None else label} 없음"
    names = opts.get("names")
    o: dict[str, Any] = {"names": {} if names is None else names}
    if "date" in opts:
        o["date"] = opts["date"]
    if "now" in opts:
        o["now"] = to_seoul(opts["now"])
    return "\n".join(alarm_line(a, o) for a in by_when(items))


def effective_alarms(
    base: list[dict[str, Any]], events: list[dict[str, Any]], date: str, day_refs: set[str]
) -> dict[str, Any]:
    """서버 처리 결과의 알람을 그날 목록에 덮어씀 → {list, changed(al# → 마지막으로 바뀐 사용자 말 번호)}.
    그날 블록 = 그날 날짜이거나 그날 약속에 딸린 그 전 날짜 알람. 다른 날로 옮겨 간 알람은 뺌. 뒤의 처리 결과가 이김."""
    items = [*base]
    changed: dict[str, int] = {}

    def belongs(a: dict[str, Any]) -> bool:
        return a["date"] == date or (
            a.get("appointment_ref", "") is not None
            and a.get("appointment_ref") in day_refs
            and a["date"] < date
        )

    for e in sorted_events(events):
        for a in e["alarms"]:
            ymd(a.get("date"), f"알람 {_string(a.get('ref'))} 날짜")
            at = next((i for i, x in enumerate(items) if x["ref"] == a["ref"]), -1)
            if at >= 0:
                if belongs(a) or a["date"] == items[at]["date"]:
                    items[at] = a
                else:
                    del items[at]
                    changed.pop(a["ref"], None)
                    continue
            elif belongs(a):
                items.append(a)
            else:
                continue
            changed[a["ref"]] = e["after_turn"]
    return {"list": items, "changed": changed}


# ───────── 준비물 · 할 일 ─────────


def todo_line(t: dict[str, Any]) -> str:
    due = f" · 마감 {short_date(t['due_date'])}" if t.get("due_date") else ""
    return f"- {one_line(t.get('title'), '(제목 없음)')}{due}"


def view_items(items: list[str], todos: list[dict[str, Any]], day: str = "") -> str:
    """준비물 · 할 일 목록. day를 주면 "내일 준비물:"처럼 앞에 붙임."""
    head = "준비물" if day == "" else f"{day} 준비물"
    lines: list[str] = []
    if len(items) == 0:
        lines.append(f"{head} 없음")
    else:
        lines.extend([f"{head}:", *[f"- {one_line(s)}" for s in items]])
    if len(todos) == 0:
        lines.append("할 일 없음")
    else:
        lines.extend(["할 일:", *[todo_line(t) for t in todos]])
    return "\n".join(lines)


# ───────── 서버 질문 ─────────


def target_text(ctx: dict[str, Any], ref: str) -> str:
    fact = next((f for f in ctx["today"]["facts"] if f.get("id") == ref), None)
    if fact is not None:
        appt_ref = f" · {fact['appointment_ref']} 기준" if fact.get("appointment_ref") else ""
        return f"[{fact['id']}] {fact_main(fact)}{appt_ref}"
    appts = [*ctx["today"]["appointments"], *ctx["tomorrow"]["appointments"]]
    appt = next((a for a in appts if a.get("ref") == ref), None)
    if appt is not None:
        return appt_head(appt)
    return f"{ref} (목록에 없음)"


def view_question(ctx: dict[str, Any]) -> str:
    """[q1] 원인 질문 · 대상 [f6] 준비 18분 초과 · a1 기준 / 뜻: … / 보기: …"""
    q = ctx["question"]
    if q is None:
        return "서버 질문 없음"
    head = [f"[{_string(q.get('id'))}] {pick(QUESTION_KIND_KO, q.get('kind'), '질문 종류')}"]
    if q.get("target_ref"):
        head.append(f"대상 {target_text(ctx, q['target_ref'])}")
    lines = [" · ".join(head), f"뜻: {one_line(q.get('text'))}"]
    if len(q["options"]) > 0:
        lines.append(f"보기: {' / '.join(one_line(s) for s in q['options'])}")
    return "\n".join(lines)


# ───────── 알람 바꿀 수 있는 사람 ─────────


def names_of(ctx: dict[str, Any]) -> dict[str, str]:
    """별칭 → 이름 (u0 = 본인 포함)"""
    names = {"u0": ctx["user"]["name"]}
    for u in ctx["editable_users"]:
        names[u["alias"]] = u["name"]
    return names


def view_editable_users(ctx: dict[str, Any]) -> str:
    """본인 · 바꿀 수 있는 사람마다 되는 것 · 안 되는 것. '끄기·늦추기는 본인만'은 늘 붙임."""
    lines = [
        f"[u0] {one_line(ctx['user'].get('name'))}(본인) — 본인 알람은 추가·앞당기기·늦추기·끄기 모두 가능"
    ]
    if len(ctx["editable_users"]) == 0:
        lines.append("알람을 바꿀 수 있는 다른 사람 없음")
    for u in ctx["editable_users"]:
        if not u.get("can_add") and not u.get("can_earlier"):
            can = "바꿀 수 있는 것 없음"
        else:
            add = "가능" if u.get("can_add") else "불가"
            earlier = "가능" if u.get("can_earlier") else "불가"
            can = f"알람 추가(모닝콜) {add} · 앞당기기 {earlier} · 끄기·늦추기 불가"
        relation = pick(RELATION_KO, u.get("relation"), "관계")
        lines.append(f"[{_string(u.get('alias'))}] {one_line(u.get('name'))} · {relation} — {can}")
    lines.append("끄기·늦추기는 본인만 — 다른 사람 알람은 끄거나 늦출 수 없음")
    lines.append("목록에 없는 사람의 알람은 바꿀 수 없음")
    return "\n".join(lines)


# ───────── 서버 처리 결과 ─────────


def sorted_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for e in events:
        # 사용자 말 번호는 1부터 — 0이면 Turn.index(0부터)를 넣은 것
        turn = e.get("after_turn")
        if not _is_integer(turn) or turn < 1:
            raise ValueError(f"view: after_turn 값이 이상함 '{_string(turn)}' (사용자 말 번호, 1부터)")
    return sorted(events, key=lambda e: e["after_turn"])


# 위기 안내 줄 — 가장 최근 처리 결과면 이번 답에서 안내, 그 앞이면 이미 했으니 되풀이하지 않음
CRISIS_NOW_LINE = "- 위기 안내 필요: 이번 답에서 위기 안내를 한 번 할 것 (서버가 정함)"
CRISIS_DONE_LINE = "- 위기 안내: 이미 함 — 다시 하지 않음"

# 무음 줄 — 서버가 받아쓰기 빈 결과를 세어 정함. 가장 최근 처리 결과일 때만 지시, 앞의 것은 이미 한 일로 적음
SILENCE_FIRST_LINE = "- 무음: 사용자가 대답하지 않음 (1번째) — 직전 물음을 한 번만 짧게 다시 물을 것, 재촉 · 사과 없이 (서버가 정함)"
SILENCE_SECOND_LINE = (
    "- 무음: 사용자가 또 대답하지 않음 (2번째) — 더 묻지 말고 짧게 마무리하고 end를 true로 (서버가 정함)"
)
SILENCE_DONE_LINE = "- 무음: 사용자가 대답하지 않았음 — 이미 지나감"


def event_lines(e: dict[str, Any], o: dict[str, Any], is_new: Any, latest: bool) -> list[str]:
    lines = [f"사용자 말 {_string(e['after_turn'])} 뒤:"]
    if e.get("crisis") is True:
        lines.append(CRISIS_NOW_LINE if latest else CRISIS_DONE_LINE)
    if "silence" in e:
        if latest:
            lines.append(SILENCE_FIRST_LINE if e["silence"] == 1 else SILENCE_SECOND_LINE)
        else:
            lines.append(SILENCE_DONE_LINE)
    for s in e["applied"]:
        lines.append(f"- 저장됨: {one_line(s)}")
    for p in e["pending"]:
        kind = pick(PENDING_KIND_KO, p.get("kind"), "확인 항목 종류")
        lines.append(f"- 확인 필요 [{_string(p.get('id'))}] {kind}: {one_line(p.get('summary'))}")
    for r in e["rejected"]:
        reason = pick(REJECT_KO, r.get("reason"), "거절 사유")
        lines.append(f"- 거절: {one_line(r.get('target'))} ({reason})")
    for c in e["clarify"]:
        lines.append(f"- 되물을 것: {one_line(c)}")
    for c in e.get("conflicts") or []:
        lines.append(f"- 겹침: {one_line(c)}")
    for a in by_when(e["alarms"]):
        lines.append(f"- {'새 알람' if is_new(a) else '바뀐 알람'}: {alarm_line(a, o)}")
    if len(lines) == 1:
        lines.append("- 바뀐 것 없음")
    return lines


def context_alarm_refs(ctx: dict[str, Any]) -> set[str]:
    """컨텍스트 알람(오늘 + 내일 + 이후)의 al# — 여기 없는 알람이 처리 결과에 나오면 대화 중 새로 생긴 것"""
    later = (ctx.get("later") or {}).get("alarms") or []
    return {a["ref"] for a in [*ctx["today"]["alarms"], *ctx["tomorrow"]["alarms"], *later]}


def view_events(ctx: dict[str, Any]) -> str:
    """사용자 말 j 뒤: 위기 · 무음 · 저장됨 · 확인 필요 · 거절 · 되물을 것 · 겹침 · 새 알람 / 바뀐 알람.
    새 알람 · 바뀐 알람은 change 칸(NEW · CHANGED)을 따르고, 없으면 컨텍스트 · 앞 결과에 없던 al#이 새 알람."""
    if len(ctx["events"]) == 0:
        return "서버 처리 결과 없음"
    o = {"names": names_of(ctx), "now": session_now(ctx)}
    ordered = sorted_events(ctx["events"])
    seen = context_alarm_refs(ctx)
    last_turn = ordered[-1]["after_turn"] if ordered else None
    out: list[str] = []
    for e in ordered:
        fresh = {
            a["ref"]
            for a in e["alarms"]
            if (a["ref"] not in seen if "change" not in a else a["change"] == "NEW")
        }
        for a in e["alarms"]:
            seen.add(a["ref"])
        out.extend(event_lines(e, o, lambda a, fresh=fresh: a["ref"] in fresh, e["after_turn"] == last_turn))
    return "\n".join(out)


def assert_event_turns(events: list[dict[str, Any]], turns: list[dict[str, Any]]) -> None:
    """after_turn은 사용자 말 번호(1부터)여야 함 — 사용자 말 수보다 큰 번호가 있으면 오류(실행기용)."""
    users = len([t for t in turns if t.get("role") == "user"])
    for e in sorted_events(events):
        if e["after_turn"] > users:
            raise ValueError(
                f"view: after_turn {_string(e['after_turn'])}인데 대화에는 사용자 말 {users}개뿐 —after_turn은 사용자 말 번호(1부터, 대화 기록의 '나 N')여야 함 (Turn.index를 넣지 않았는지 확인)"
            )


# ───────── 대화 기록 ─────────


def view_transcript(turns: list[dict[str, Any]], opts: dict[str, Any] | None = None) -> str:
    """AI 1: … / 나 1: … — 역할마다 1부터 따로 셈(사용자 번호 = after_turn). 한 턴은 늘 한 줄.
    opts: userName(기본 "나") · aiName(기본 "AI") · showActs(AI 줄 끝 물음 종류) · recent(최근 줄만, 번호는 전체 기준)"""
    opts = {} if opts is None else opts
    if len(turns) == 0:
        return "아직 대화 없음"
    # 빈 이름이면 기본 이름
    user_name = one_line("나" if opts.get("userName") is None else opts["userName"], "나")
    ai_name = one_line("AI" if opts.get("aiName") is None else opts["aiName"], "AI")
    # 별명이 'AI'면 사용자 말이 AI 말처럼 보임 — 두 이름이 같으면 오류
    if user_name == ai_name:
        raise ValueError(
            f"view: 사용자 줄 이름 '{user_name}'이 AI 줄 이름과 같음 — 누가 한 말인지 구분이 안 됨"
        )
    ai = 0
    user = 0
    lines: list[str] = []
    for t in turns:
        role = t.get("role")
        if role == "ai":
            ai += 1
            head = f"{ai_name} {ai}"
        elif role == "user":
            user += 1
            head = f"{user_name} {user}"
        else:
            raise ValueError(f"view: 모르는 턴 역할 '{_string(role)}'")
        line = f"{head}: {one_line(t.get('text'), '(말 없음)')}"
        acts = t.get("acts")
        if opts.get("showActs") and role == "ai" and acts:
            shown = " · ".join(
                f"{_string(a.get('type'))} {one_line(a['ref'])}" if a.get("ref") else _string(a.get("type"))
                for a in acts
            )
            line += f" [{shown}]"
        lines.append(line)
    skip = 0 if "recent" not in opts else max(0, len(lines) - (opts["recent"] or 0))
    if skip == 0:
        return "\n".join(lines)
    return "\n".join([f"(앞 대화 {_string(skip)}줄 생략)", *lines[int(skip) :]])


# ───────── 전체 컨텍스트 ─────────


def view_context(ctx: dict[str, Any], opts: dict[str, Any] | None = None) -> str:
    """고정 머리말로 모든 블록을 묶음. AFTER_WAKE는 내일 대신 오늘 일정 · 알람 · 준비물, BEFORE_SLEEP의 '오늘 기록'에는 오늘 일정도.
    알람 블록에는 처리 결과의 바뀐 알람을 덮어씀. 일정 · 알람 모두 지금보다 이른 것에는 '지남'.
    opts(모두 기본 끔): confirmFacts(True = 서버가 고른 확인할 기록, 목록 = 그 f#) · spokenTimes(모든 'HH:MM'을 말하는 시각으로)"""
    opts = {} if opts is None else opts
    kind = ctx["session"].get("type")
    pick(SESSION_KO, kind, "세션 종류")
    after = kind == "AFTER_WAKE"
    day = ctx["today"] if after else ctx["tomorrow"]
    day_date = ctx["dates"].get("today") if after else ctx["dates"].get("tomorrow")
    day_ko = "오늘" if after else "내일"
    now = session_now(ctx)
    dates = view_dates(ctx)  # 날짜표 검사를 다른 블록보다 먼저

    record = view_facts(ctx)
    confirm = opts.get("confirmFacts")
    if isinstance(confirm, list) or confirm:  # JS에서는 빈 목록도 참
        ids = confirm if isinstance(confirm, list) else pick_confirm_facts(ctx, SERVER_CONFIRM_OPTS)
        record += f"\n{view_confirm_facts(ids)}"
    if not after and len(ctx["today"]["appointments"]) > 0:
        today_list = view_appointments(ctx["today"]["appointments"], "오늘 일정", ctx["session"]["now"])
        record += f"\n오늘 일정:\n{today_list}"

    day_refs = {a["ref"] for a in day["appointments"]}
    effective = effective_alarms(day["alarms"], ctx["events"], day_date, day_refs)
    items, changed = effective["list"], effective["changed"]
    known = context_alarm_refs(ctx)
    o = {"date": day_date, "now": now, "names": names_of(ctx)}

    def line(a: dict[str, Any]) -> str:
        if a["ref"] not in changed:
            return alarm_line(a, o)
        return alarm_line(a, {**o, "changedAfter": changed[a["ref"]], "isNew": a["ref"] not in known})

    alarms = f"{day_ko} 알람 없음" if len(items) == 0 else "\n".join(line(a) for a in by_when(items))

    # 여는 방식 — T1 프롬프트가 이 값(SUMMARY_FIRST · QUESTION_FIRST)으로 첫 턴을 가름
    opening_value = ctx["session"].get("opening")
    opening = f"대화 여는 방식: {pick(OPENING_KO, opening_value, '여는 방식')}({opening_value})"

    sections: list[tuple[str, str]] = [
        ("날짜", f"{dates}\n{opening}"),
        ("오늘 기록", record),
        (f"{day_ko} 일정", view_appointments(day["appointments"], f"{day_ko} 일정", ctx["session"]["now"])),
        (f"{day_ko} 알람", alarms),
    ]
    # 이후 일정 · 알람 — 고칠 대상을 말할 때만 찾아 쓰는 목록 (있을 때만 붙임)
    later = ctx.get("later")
    if later is not None and (len(later["appointments"]) > 0 or len(later["alarms"]) > 0):
        appointments = view_appointments(later["appointments"], "이후 일정")
        later_alarms = view_alarms(later["alarms"], {"names": names_of(ctx), "label": "이후 알람"})
        sections.append(
            ("이후 일정·알람 (사용자가 고쳐 달라고 할 때만 참고)", f"{appointments}\n{later_alarms}")
        )
    sections.append(("준비물·할 일", view_items(day["items"], day["todos"], day_ko)))
    sections.append(("서버 질문", view_question(ctx)))
    sections.append(("알람 바꿀 수 있는 사람", view_editable_users(ctx)))
    sections.append(("서버 처리 결과", view_events(ctx)))
    text = "\n\n".join(f"### {h}\n{b}" for h, b in sections)
    # 말로 하는 시각은 모든 검사를 끝낸 글에 마지막으로 바꿈 — 서버 문장과 질문 안의 시각도 같이
    return spokenize_times(text) if opts.get("spokenTimes") else text


def context_vars(ctx: dict[str, Any], opts: dict[str, Any] | None = None) -> dict[str, Any]:
    """프롬프트 템플릿에 넣을 값 묶음. {{context}} 하나로 다 넣거나 블록을 골라 씀. 참/거짓 칸은 섹션으로."""
    opts = {} if opts is None else opts
    now = session_now(ctx)
    confirm = opts.get("confirmFacts")
    if not isinstance(confirm, list):
        confirm = pick_confirm_facts(ctx, SERVER_CONFIRM_OPTS)

    def sp(s: str) -> str:  # 블록을 따로 쓰는 템플릿도 같은 시각 말씨
        return spokenize_times(s) if opts.get("spokenTimes") else s

    session = ctx["session"]
    return {
        "context": view_context(ctx, opts),
        # 서버가 고른 확인할 기록 줄 — {{context}}에는 opts.confirmFacts일 때만, 이 칸은 늘 채움
        "confirm_facts": view_confirm_facts(confirm),
        "dates": sp(view_dates(ctx)),
        "facts": sp(view_facts(ctx)),
        "question": sp(view_question(ctx)),
        "editable_users": view_editable_users(ctx),
        "events": sp(view_events(ctx)),
        "user_name": one_line(ctx["user"].get("name")),
        "session_type": session["type"],
        "session_label": pick(SESSION_KO, session.get("type"), "세션 종류"),
        "is_before_sleep": session["type"] == "BEFORE_SLEEP",
        "is_after_wake": session["type"] == "AFTER_WAKE",
        "opening": session.get("opening"),
        "opening_label": pick(OPENING_KO, session.get("opening"), "여는 방식"),
        "opening_summary_first": session.get("opening") == "SUMMARY_FIRST",
        "opening_question_first": session.get("opening") == "QUESTION_FIRST",
        "has_question": ctx["question"] is not None,
        "has_events": len(ctx["events"]) > 0,
        # 자정이 지난 대화인지 — 기록 날짜(대화 기준일)가 달력 어제
        "is_late_night": session["record_date"] != now["date"],
        "now_local": sp(now_label(session["now"])),
        "record_date": session["record_date"],
        "today": ctx["dates"]["today"],
        "tomorrow": ctx["dates"]["tomorrow"],
        "day_after": ctx["dates"]["day_after"],
        "view_version": VIEW_VERSION,
    }
