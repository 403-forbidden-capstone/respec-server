"""한국어 정규화 · 검사 — 원본: 본 레포 `supabase/functions/_shared/ai/ko.ts` (1:1 이식)

같은 뜻의 다른 표기('일곱 시 반' · '7시30분' · '07:30')를 같은 값으로 모음. 서버 가드(guards)와 카드 계산(turn_core)이 씀.
언급(mention) · 날짜 값 · 결과는 TS와 같은 칸 이름(camelCase)의 dict. 위치(start · end)는 JS처럼 UTF-16 단위.
"""

import re
import unicodedata
from collections.abc import Callable, Iterator
from typing import Any

from app.core.read import JS_WHITESPACE, js_length, js_trim
from app.shared import js
from app.shared.js import JS_WS

# ───────── JS 정규식 · 문자열 맞춤 ─────────


def _re(source: str) -> re.Pattern[str]:
    r"""JS 정규식 본문을 그대로 적고 Python과 뜻이 다른 곳만 바꿈 — \d(ASCII 숫자) · \s · \S(JS 공백) · $(맨 끝) · (?<이름>"""
    out: list[str] = []
    in_class = False
    i = 0
    while i < len(source):
        c = source[i]
        if c == "\\":
            esc = source[i : i + 2]
            if esc == r"\d":
                out.append("0-9" if in_class else "[0-9]")
            elif esc == r"\s":
                out.append(JS_WS if in_class else f"[{JS_WS}]")
            elif esc == r"\S" and not in_class:
                out.append(f"[^{JS_WS}]")
            else:
                out.append(esc)
            i += 2
            continue
        if in_class:
            if c == "]":
                in_class = False
            out.append("\\[" if c == "[" else c)
        elif c == "[":
            in_class = True
            out.append(c)
            if source[i + 1 : i + 2] == "^":
                out.append("^")
                i += 1
        elif c == "$":
            out.append(r"\Z")
        elif source.startswith("(?<", i) and source[i + 3] not in "=!":
            out.append("(?P<")
            i += 3
            continue
        else:
            out.append(c)
        i += 1
    return re.compile("".join(out))


_ASTRAL = re.compile("[\U00010000-\U0010ffff]")


def _surrogates(m: re.Match[str]) -> str:
    c = ord(m[0]) - 0x10000
    return chr(0xD800 + (c >> 10)) + chr(0xDC00 + (c & 0x3FF))


def _to_units(s: str) -> str:
    """BMP 밖 글자를 서로게이트 두 칸으로 — 위치 · slice가 JS 문자열(UTF-16 단위)과 같아짐"""
    return _ASTRAL.sub(_surrogates, s)


def _from_units(s: str) -> str:
    return s.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "surrogatepass")


def _match_all(
    pattern: re.Pattern[str], s: str, behind: Callable[[str, int], bool] | None = None
) -> Iterator[re.Match[str]]:
    """s.matchAll(re). behind = Python re가 못 하는 길이가 변하는 뒤보기 — 안 맞는 위치는 버리고 다음 위치부터 다시 찾음"""
    pos = 0
    while True:
        m = pattern.search(s, pos)
        if m is None:
            return
        if behind is None or behind(s, m.start()):
            yield m
            pos = m.end()
        else:
            pos = m.start() + 1


# ───────── 숫자 읽기 ─────────

SINO_DIGIT = {
    "영": 0,
    "공": 0,
    "일": 1,
    "이": 2,
    "삼": 3,
    "사": 4,
    "오": 5,
    "육": 6,
    "륙": 6,
    "칠": 7,
    "팔": 8,
    "구": 9,
}
SINO_UNIT = {"십": 10, "백": 100, "천": 1000}
NATIVE_ONES = {
    "하나": 1,
    "한": 1,
    "둘": 2,
    "두": 2,
    "셋": 3,
    "세": 3,
    "석": 3,
    "서": 3,
    "넷": 4,
    "네": 4,
    "넉": 4,
    "너": 4,
    "다섯": 5,
    "여섯": 6,
    "일곱": 7,
    "여덟": 8,
    "여덜": 8,
    "아홉": 9,
}
NATIVE_TENS = {"열": 10, "스물": 20, "스무": 20, "서른": 30, "마흔": 40, "쉰": 50, "예순": 60}

_SINO_ONLY = _re(r"^[영공일이삼사오육칠팔구십백천]+$")


def parse_sino(s: str) -> int | None:
    if not _SINO_ONLY.search(s):
        return None
    if len(s) == 1 and s in SINO_DIGIT:
        return SINO_DIGIT[s]
    total = 0
    cur: int | None = None
    last_unit: float = float("inf")
    for ch in s:
        if ch in SINO_DIGIT:
            if cur is not None:
                return None  # '이삼' 같은 연속 숫자는 안 받음
            cur = SINO_DIGIT[ch]
        else:
            u = SINO_UNIT[ch]
            if u >= last_unit:
                return None  # '십백' · '십십'
            if cur == 0:
                return None
            total += (1 if cur is None else cur) * u
            cur = None
            last_unit = u
    return total + (0 if cur is None else cur)


def parse_native(s: str) -> int | None:
    if s in NATIVE_ONES:
        return NATIVE_ONES[s]
    if s in NATIVE_TENS:
        return NATIVE_TENS[s]
    for t, tv in NATIVE_TENS.items():
        if t == "스무":
            continue  # '스무'는 단독으로만 ('스무 살')
        if s.startswith(t):
            rest = s[len(t) :]
            if rest in NATIVE_ONES:
                return tv + NATIVE_ONES[rest]
    return None


_WS_RUN = _re(r"\s+")
_ARABIC = _re(r"^\d+(?:\.\d+)?$")


def parse_korean_number(s: str) -> int | float | None:
    """숫자 낱말 하나를 수로 — 아라비아 숫자 · 한자어('이십오') · 고유어('열두' · '열 두'). 못 읽으면 None"""
    t = _WS_RUN.sub("", to_half_width(unicodedata.normalize("NFC", s)))
    if t == "":
        return None
    if _ARABIC.search(t):
        return js.js_number(t)
    n = parse_native(t)
    return parse_sino(t) if n is None else n


_FULL_WIDTH = {ord(c): ord(c) - 0xFEE0 for c in "０１２３４５６７８９：～？！．／"}


def to_half_width(s: str) -> str:
    """전각 숫자 · 기호를 반각으로 (길이 그대로)"""
    return s.translate(_FULL_WIDTH)


def prep(text: str) -> str:
    return to_half_width(unicodedata.normalize("NFC", text))


# 영어 시각('3pm' · '9:30 AM')을 한국어 때 표시로. 원본은 i · u 플래그 — 그때 [a-z] · \b에 드는 ſ · K(켈빈)까지 맞춤
LATIN_AMPM = re.compile(
    "(?<![A-Za-z\u017f\u212a0-9:.])([0-9]{1,2})(?::([0-5][0-9]))?"
    f"[{JS_WS}]?([aApP])" + r"\.?[mM](?![A-Za-z0-9_" + "\u017f\u212a])" + r"\.?"
)


def _latin_replace(match: re.Match[str]) -> str:
    h, m, ap = match.group(1), match.group(2), match.group(3)
    if int(h) < 1 or int(h) > 12:
        return match.group(0)
    minute = f" {int(m)}분" if m and m != "00" else ""
    return f"{'오전' if ap.lower() == 'a' else '오후'} {h}시{minute}"


def latin_am_pm(s: str) -> str:
    return LATIN_AMPM.sub(_latin_replace, s)


# ───────── 시각 · 날짜 도우미 ─────────


def clock_to_hhmm(minutes: float) -> str:
    """분 → "HH:MM" (하루를 넘으면 접음)"""
    m = js.js_mod(js.js_mod(js.js_round(minutes), 1440) + 1440, 1440)
    hour = js.js_number_to_string(js.js_floor(m / 60))
    return f"{js.pad_start(hour, 2)}:{js.pad_start(js.js_number_to_string(js.js_mod(m, 60)), 2)}"


_HHMM = _re(r"^\s*(\d{1,2}):(\d{2})\s*$")


def hhmm_to_minutes(hhmm: str) -> int | None:
    """ "HH:MM" · "H:MM" → 분. 형식이 틀리면 None. "24:00"은 1440."""
    m = _HHMM.search(hhmm)
    if not m:
        return None
    h = int(m.group(1))
    mi = int(m.group(2))
    if h > 24 or mi > 59 or (h == 24 and mi != 0):
        return None
    return h * 60 + mi


DAY_MS = 86_400_000

_LOCAL_DATE = _re(r"^(\d{4})-(\d{2})-(\d{2})$")


def parse_local_date(d: Any) -> int | None:
    """'YYYY-MM-DD' → 그날 UTC 0시의 epoch 밀리초. 없는 날짜면 None"""
    m = _LOCAL_DATE.search(d) if isinstance(d, str) else None
    if not m:
        return None
    y, mo, da = int(m.group(1)), int(m.group(2)), int(m.group(3))
    t = js.utc_ms(y, mo - 1, da)
    if js.utc_ymd(t) != (y, mo, da):
        return None
    return t


def format_utc_date(t: int) -> str:
    y, mo, da = js.utc_ymd(t)
    return f"{y}-{mo:02d}-{da:02d}"


def make_date(y: float, mo: float, da: float) -> str | None:
    s = "-".join(js.pad_start(js.js_number_to_string(v), width) for v, width in ((y, 4), (mo, 2), (da, 2)))
    return None if parse_local_date(s) is None else s


def add_days(date: str, days: float) -> str:
    """날짜 더하기"""
    t = parse_local_date(date)
    if t is None:
        raise ValueError(f"날짜 형식 아님: {date}")
    return format_utc_date(int(t + days * DAY_MS))


_ISO_LOCAL = _re(
    r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?\s*(Z|z|[+-]\d{2}:?\d{2})?$"
)


def seoul_local(iso: str) -> dict[str, Any]:
    """ISO 시각 → 서울 로컬 {date, minutes}. 시간대 표시가 없으면 이미 서울 로컬로 봄"""
    if not isinstance(iso, str):  # 원본은 iso.trim()에서 TypeError
        raise TypeError("iso.trim is not a function")
    m = _ISO_LOCAL.search(js_trim(iso))
    if not m:
        raise ValueError(f"ISO 시각 형식 아님: {iso}")
    year, month, day, hour, minute = (int(m.group(i)) for i in range(1, 6))
    date = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    if parse_local_date(date) is None or hour > 23 or minute > 59 or int(m.group(6) or 0) > 59:
        raise ValueError(f"없는 날짜 · 시각: {iso}")
    if not m.group(7):
        return {"date": date, "minutes": hour * 60 + minute}
    # 시간대는 직접 계산 ('+0900'처럼 콜론 없는 표기도 받게)
    tz = m.group(7).upper()
    off = 0 if tz == "Z" else (-1 if tz[0] == "-" else 1) * (int(tz[1:3]) * 60 + int(tz[-2:]))
    t = js.utc_ms(year, month - 1, day, hour, minute) - off * 60_000
    local = t + 9 * 3_600_000  # Asia/Seoul = +09:00 (서머타임 없음)
    ly, lm, ld = js.utc_ymd(local)
    return {"date": format_utc_date(js.utc_ms(ly, lm - 1, ld)), "minutes": (local % DAY_MS) // 60_000}


# ───────── 시각 · 길이 · 횟수 · 날짜 찾기 ─────────

# 붙여 쓴 한 글자 고유어('두' · '세' · '네' · '한') 바로 앞에 와도 되는 글자
PREV_OK = "에은는고서도랑엔쯤일후전침녁밤벽낮심늘낼레욜날터지요제가이을를와과로만나데면까"
# 원본 (?<=^|[^가-힣]|[PREV_OK]) — 길이가 같은 뒤보기 둘로 나눠 적음
B = rf"(?:(?<![가-힣])|(?<=[{PREV_OK}]))"
NATIVE_HOUR = rf"(?:{B}(?:열\s?한|열\s?두|열|한|두|세|네)|다섯|여섯|일곱|여덟|여덜|아홉)"
NATIVE_ONE_ALT = "하나|한|둘|두|셋|세|넷|네|다섯|여섯|일곱|여덟|여덜|아홉"
NATIVE_NUM = (
    rf"(?:{B}(?:(?:열|스물|서른|마흔|쉰)\s?(?:{NATIVE_ONE_ALT})|스무|스물|서른|마흔|쉰|열|하나|한|둘|두|셋|세|넷|네)"
    r"|다섯|여섯|일곱|여덟|여덜|아홉)"
)
NATIVE_NUM_LOOSE = (
    rf"(?:(?:열|스물|서른|마흔|쉰)\s?(?:{NATIVE_ONE_ALT})|{NATIVE_ONE_ALT}|스무|스물|서른|마흔|쉰|열)"
)
SINO2 = "(?:[이삼사오육칠팔구]?십[일이삼사오육칠팔구]?)"  # 10~99
SINO1_ALL = "[일이삼사오육칠팔구]"
SINO1_SAFE = "[일삼오육칠팔]"  # '이분' · '사분' · '구분'은 낱말이라 홀로 쓰인 분에선 뺌
PERIOD_RE = r"(?<p>오전|오후|아침|저녁|밤|새벽|낮|점심)(?:\s*때)?(?:\s*에)?\s*"  # '점심때 1시' · '아침에 7시'
# 고유어 시 뒤에 붙으면 낱말이 되는 글자 ('두 시험' · '세 시작' · '한시름' …)
NOT_SI = "간|작|험|즌|계|절|켜|킬|켰|키|트|설|합|민|급|각|름|적|바삐"
# 숫자 시 뒤에는 '시간' · '시즌'만 막음
NOT_SI_DIGIT = "간|즌"
NOT_BUN = "의|기|류|야|석|명|노|해|리|위|홍|식|배|수|들|께|담|량"  # '분의' · '분기' · '분류' …
# '반' 바로 뒤에 붙으면 낱말이 되는 글자 (반찬 · 반대 · 반납 …)
AFTER_HALF = "(?!찬|대|드시|납|복|년|영|환|짝|성|려|응|값|팔|바지|죽|항|품|칙|박|숙)"
BEON_NOUNS = "출구|버스|문제|째|방|칸|게이트|트랙|홀|좌석|자리|줄|승강장|플랫폼|타자|채널|창구|항목|레인|라인|문항|국도|노선|정류장"
# '분' 없이 쓴 두 자리 분('7시 40에' · '7시30')이 다른 단위 숫자가 아님을 보는 뒤 단위
NOT_MIN_UNIT = "분|초|시|일|월|년|번|회|개|명|층|호|살|원|%|학년|단계|교시|퍼|키로|km|kg|주|달|박|점|기|장|권|쪽|페이지|등|위|강|학기|개월|조|팀|차|동|관|도씨|℃"
MIN_PART = (
    rf"(?:\s*(?<half>반){AFTER_HALF}|\s*(?<md>\d{{1,2}})\s*분|\s*(?<ms>{SINO2}|{SINO1_ALL})\s*분"
    rf"|\s*(?<mb>[0-5]\d)(?![\d.:~/-]|\s*(?:{NOT_MIN_UNIT}|[~-]\s*\d)))?"
)
# 진행 분수 '1/3단계' · '2/3 완료' · '루틴 1/3' — 날짜(1월 3일)가 아님
FRACTION_AFTER = "단계|세트|문항|항목|가지|과목|챕터|회차|개(?![가-힣])|완료|달성|성공"
FRACTION_BEFORE = "루틴|진행률|진척도|진척|달성률|달성|체크리스트"
# 'N일'이 날 수로만 읽히는 뒤 낱말
DAY_COUNT_AFTER = r"(?=째|치|씩|간(?![가-힣])|간[에은는도이을의만]|\s*(?:동안|연속|내내|마다|간격|만에|중(?![가-힣])|중[에엔]|이상|이내|넘게|남짓|가량|정도|째|씩|있었|있어|있고|있는|있던|있으|됐|되었|남았|남은)|\s+간(?![가-힣]))"
NATIVE_DAYS = {"이틀": 2, "사흘": 3, "나흘": 4, "닷새": 5, "엿새": 6, "열흘": 10}  # '하루'는 관용어라 뺌
NATIVE_DAY_RANGES = {"하루이틀": [1, 2], "이틀사흘": [2, 3], "사나흘": [3, 4]}
DAY_OFFSET_AFTER = _re(
    r"^\s*(?:전|후|뒤|만(?!\s*에))"
)  # '이틀 뒤 · 전 · 후' · '이틀만' — '이틀 만에'는 날 수
# '날이 · 날은 N일' — 앞이 꾸미는 말이면 날 수, 명사면 날짜
NAL_BEFORE = _re(r"(?:^|[^가-힣])([가-힣]+)\s+날[이은도만]\s*$")

RE: dict[str, re.Pattern[str]] = {
    "fractionAfter": _re(
        rf"(?<![\d/.:-])(?<n>\d{{1,2}})\s*\/\s*(?<d>\d{{1,2}})(?![\d/])(?=\s*(?:{FRACTION_AFTER}))"
    ),
    # 길이가 변하는 뒤보기는 _after_fraction_word가 봄
    "fractionBefore": _re(r"(?<n>\d{1,2})\s*\/\s*(?<d>\d{1,2})(?![\d/])"),
    # '어젯밤 · 지난밤 · 어제 밤 · 간밤' — '밤'은 남겨 뒤 시각의 때 표시로 씀
    "dateNight": _re(rf"{B}(?:어젯|어제|지난|간)(?=밤)|{B}(?:어제|지난)(?=\s밤)"),
    # (?<!박\s*)는 _not_after_bak가 봄
    "dayCount": _re(rf"(?<![\d.:/~-])(?:(?<rs>\d{{1,3}})\s*[~-]\s*)?(?<d>\d{{1,3}})\s*일{DAY_COUNT_AFTER}"),
    # '최근 7일' · '7일 중 3일'의 '3일' — 앞 낱말은 _after_count_word가 봄
    "dayCountBefore": _re(r"(?<![\d.])(?<d>\d{1,3})\s*일(?!\s*차)"),
    # '늦은 날이 2일' — '날이'는 _after_nal, 앞 낱말은 NAL_BEFORE
    "dayCountNal": _re(r"(?<![\d.])(?<d>\d{1,3})\s*일(?!\s*차)"),
    "dayNative": _re(rf"{B}(?<n>하루\s?이틀|이틀\s?사흘|사나흘|{'|'.join(NATIVE_DAYS)})"),
    "dateIso": _re(r"(?<!\d)(?<y>\d{4})-(?<m>\d{1,2})-(?<d>\d{1,2})(?!\d)"),
    "dateMd": _re(r"(?<!\d)(?:(?<y>\d{4})\s*년\s*)?(?<m>\d{1,2})\s*월\s*(?<d>\d{1,2})\s*일(?!차|간|째|동안)"),
    # '5/10분' · '1/2번' · '3/2단계'는 날짜가 아님
    "dateSlash": _re(
        r"(?<![\d/.:])(?<m>\d{1,2})\/(?<d>\d{1,2})(?![\d/]|\s*(?:분|시간|번|회|개(?![가-힣])|명|초|배|%|퍼센트|등분|조각|씩|단계|세트|문항|항목))"
    ),
    "dateMonthRel": _re(r"(?<mo>다다음\s?달|다음\s?달|담달|이번\s?달)\s*(?<d>\d{1,2})\s*일(?!차|간|째|동안)"),
    # '3일 연속' · '1박 2일'은 날짜가 아님. (?<!박\s*)는 _not_after_bak가 봄
    "dateDay": _re(
        r"(?<![\d.:/~-])(?<d>\d{1,2})일(?!차|간|째|치|동안|어|할|하|해|했|단|반|정|이상|이내|전|후|뒤|만|씩|\s*(?:연속|내내|마다|간격|짜리)|\s+(?:전|후|뒤|동안|만에|째))"
    ),
    "dateRel": _re(
        r"(?<k>(?:내일|낼)\s?(?:모레|모래)|모레|오늘|내일|어제|어저께|어젯(?=\s?(?:밤|저녁|새벽|아침))|"
        r"낼(?=$|[^가-힣\s]|은|도|는|부터|까지|모레|\s*(?:오전|오후|아침|저녁|밤|새벽|낮|점심|몇|\d|열|한|두|세|네|다섯|여섯|일곱|여덟|아홉|일정|약속|수업|스터디|모임|학교|출근|시험|발표|알람|뭐|일찍|늦게|봐|보자|만나)))"
    ),
    "dateWeekday": _re(
        r"(?:(?<w>다다음\s?주|다음\s?다음\s?주|다담주|이번\s?주|금주|담주|다음\s?주|저번\s?주|지난\s?주|다음)\s?)?(?<d>[월화수목금토일])(?:요일|욜)"
    ),
    "noon": _re(r"정오|자정"),
    "clockColon": _re(
        rf"(?:{PERIOD_RE})?(?<![\d:.])(?<h>\d{{1,2}}):(?<m>[0-5]\d)(?::[0-5]\d)?(?![\d:])"
    ),  # 초('08:12:30')는 버림
    "clockKo": _re(
        rf"(?:{PERIOD_RE})?(?:(?<rs>\d{{1,2}})\s*[~-]\s*)?(?:(?<![\d.:])(?<hd>\d{{1,2}})\s*시(?!{NOT_SI_DIGIT})"
        rf"|(?<hn>{NATIVE_HOUR})\s*시(?!{NOT_SI})){MIN_PART}"
    ),
    "ordinal": _re(rf"(?:(?<![\d.])(?<d>\d+)|(?<n>첫|{NATIVE_NUM}))\s*(?:번\s*)?째"),
    "rangeNative": _re(rf"{B}(?<r>한두|두세|서너|너덧|네다섯|대여섯|두어)\s*(?<u>시간|번)"),
    "durHour": _re(
        r"(?:(?<![\d.])(?<rs>\d+(?:\.\d+)?)\s*[~-]\s*)?"
        rf"(?:(?<![\d.])(?<hd>\d+(?:\.\d+)?)|(?<hn>{NATIVE_NUM})|{B}(?<hs>{SINO2}))\s*시간{MIN_PART}"
    ),  # rs: '3~4시간'의 앞쪽
    "durHalfHour": _re(rf"{B}반\s?시간"),
    "durList": _re(rf"(?<![\d.])\d+(?:\s*[/,·]\s*\d+)+\s*(?<u>분)(?!{NOT_BUN})"),
    "durMin": _re(
        r"(?:(?<![\d.])(?<rs>\d+)\s*[~-]\s*)?"
        rf"(?:(?<![\d.])(?<d>\d+)|{B}(?<s>{SINO2}|{SINO1_SAFE}))\s*분(?!{NOT_BUN})"
    ),
    "countDigit": _re(
        rf"(?<![\d.])(?<n>\d+)\s*(?<u>번|회)(?!째|지|호|길|방|선|의|차|사|식|장|원|관|역|화|복|전|\s*(?:{BEON_NOUNS}))"
    ),
    # 횟수는 '번' 뒤를 더 엄하게 보고 앞 글자 제한은 풂 — 받아쓰기형 '알람두번미뤘어'
    "countNative": _re(
        rf"(?<n>{NATIVE_NUM_LOOSE})\s*번(?!째|지|호|길|방|역|갈|거|쩍|뜩|개|복|화|성|식|민|뇌|창|영|져|\s*(?:{BEON_NOUNS}))"
    ),
    "struct": _re(
        r"(?<![\d.])(?<n>\d+(?:\.\d+)?)\s*(?<u>호선|학년|층|단계|교시|호실|호관|호|동|관|차시|주차|차|등|위|강|학기|개월|년|월|일|조|팀|명|개|살|장|권|쪽|페이지|퍼센트|%|번|회|원|km|키로|분|초|주|달|박|점|기)"
    ),
    "bare": _re(r"(?<![\d.])\d+(?:\.\d+)?"),
}

_FRACTION_BEFORE_WORDS = tuple(FRACTION_BEFORE.split("|"))
_DAY_COUNT_BEFORE_WORDS = ("최근", "요즘", "중", "중에", "중에서", "가운데", "일수가", "일수는")


def _after_fraction_word(s: str, i: int) -> bool:
    r"""(?<=(?:FRACTION_BEFORE)\s*(?:은|는|을|를|이|가|도|률|율)?\s*)"""
    t = s[:i].rstrip(JS_WHITESPACE)
    if t.endswith(_FRACTION_BEFORE_WORDS):
        return True
    if t and t[-1] in "은는을를이가도률율":
        return t[:-1].rstrip(JS_WHITESPACE).endswith(_FRACTION_BEFORE_WORDS)
    return False


def _not_after_bak(s: str, i: int) -> bool:
    r"""(?<!박\s*)"""
    return not s[:i].rstrip(JS_WHITESPACE).endswith("박")


def _after_count_word(s: str, i: int) -> bool:
    r"""(?<=(?:최근|요즘|중|중에|중에서|가운데|일수가|일수는)\s*)"""
    return s[:i].rstrip(JS_WHITESPACE).endswith(_DAY_COUNT_BEFORE_WORDS)


def _after_nal(s: str, i: int) -> bool:
    r"""(?<=날[이은도만]\s*)"""
    t = s[:i].rstrip(JS_WHITESPACE)
    return len(t) >= 2 and t[-2] == "날" and t[-1] in "이은도만"


RANGE_NATIVE = {
    "한두": (1, 2),
    "두세": (2, 3),
    "서너": (3, 4),
    "너덧": (4, 5),
    "네다섯": (4, 5),
    "대여섯": (5, 6),
    "두어": (2, 2),
}
WEEKDAY_OF = {"월": "MON", "화": "TUE", "수": "WED", "목": "THU", "금": "FRI", "토": "SAT", "일": "SUN"}


def period_hour(h: int, p: str) -> int:
    """때 표시 → 시. 1~12시에만 씀 (13시 이상 · 0시 · '07시'는 24시간 표기 그대로)
    오전 · 새벽 h%12 · 아침 h · 오후 12면 12 아니면 h+12 · 낮 12면 12, 1~6이면 h+12 · 점심 12면 12, 1~5면 h+12
    저녁 12면 0 아니면 h+12 · 밤 12면 0, 1~4면 h, 아니면 h+12 · 정오 12:00 · 자정 00:00"""
    if p in ("오전", "새벽"):
        return h % 12
    if p == "아침":
        return h
    if p == "오후":
        return 12 if h == 12 else h + 12
    if p == "낮":
        return 12 if h == 12 else (h + 12 if h <= 6 else h)
    if p == "점심":
        return 12 if h == 12 else (h + 12 if h <= 5 else h)
    if p == "저녁":
        return 0 if h == 12 else h + 12
    if p == "밤":
        return 0 if h == 12 else (h if h <= 4 else h + 12)  # 밤 12시 = 자정, 밤 1시 = 01:00
    return h


def clock_mention(
    base: dict[str, Any], hour: Any, minute: Any, period: str | None, zero_padded: bool
) -> dict[str, Any] | None:
    if not float(hour).is_integer() or hour < 0 or hour > 24 or minute < 0 or minute > 59:
        return None
    amb = False
    if hour == 0 or hour >= 13 or zero_padded:
        value = (hour % 24) * 60 + minute
        candidates = [value]
    elif period:
        value = period_hour(hour, period) * 60 + minute
        candidates = [value]
    else:
        amb = True
        value = hour * 60 + minute  # 쓴 그대로 (12시 = 낮 12시)
        alt = minute if hour == 12 else (hour + 12) * 60 + minute
        candidates = [value, alt]
    return {
        **base,
        "kind": "clock",
        "value": value,
        "hour": hour,
        "minute": minute,
        "period": period,
        "hour12Ambiguous": amb,
        "candidates": candidates,
        "approx": False,
        "relation": None,
    }


SFX_APPROX = _re(
    r"^\s*(?:쯤|즈음|무렵|정도|가량|언저리|남짓|안팎|이상|넘게|이내|내로|안으로|안에|경(?=$|[^가-힣]|[에까부은는이])|께(?=$|[^가-힣]|[에까부]))"
)
SFX_BEFORE = _re(r"^\s*(?:이전|전)(?=$|[^가-힣]|[에까은는도부으엔])")
SFX_AFTER = _re(r"^\s*(?:이후|후|뒤|넘어서|넘어|넘|지나서|지나)(?=$|[^가-힣]|[에까은는도부으엔서])")
SFX_UNTIL = _re(r"^\s*까지")
SFX_FROM = _re(r"^\s*부터")
SFX_PARTICLE = _re(r"^\s*(?:만큼|만|이나|이|은|는|도|씩)")
MOD_RES: list[tuple[str, re.Pattern[str]]] = [
    ("more", _re(r"^\s*(?:더(?![라니군욱])|늘려|늘리|늘릴|추가)")),
    ("less", _re(r"^\s*(?:덜|줄여|줄이|줄일|빼)")),
    ("earlier", _re(r"^\s*(?:일찍|빨리|먼저|앞당|당겨|당기)")),
    ("later", _re(r"^\s*(?:늦게|늦춰|늦추|늦어|늦었|늦|미뤄|미루|미룰|뒤로)")),
    ("before", SFX_BEFORE),
    ("after", _re(r"^\s*(?:이후|후|뒤|있다가|있다|이따가|이따)(?=$|[^가-힣]|[에까은는도부으엔서])")),
]


def scan_clock_suffix(s: str, pos: int) -> dict[str, Any]:
    end = pos
    approx = False
    relation: str | None = None
    bare_jeon = False  # '이전'이 아닌 '전' — '8시 10분 전'(= 7:50)으로도 읽힘
    for _ in range(3):
        rest = s[end:]
        m: re.Match[str] | None = None
        if not approx:
            m = SFX_APPROX.search(rest)
            if m:
                approx = True
                end += len(m[0])
                continue
        if relation:
            break
        if m := SFX_BEFORE.search(rest):
            relation = "before"
            bare_jeon = js_trim(m[0]) == "전"
        elif m := SFX_AFTER.search(rest):
            relation = "after"
        elif m := SFX_UNTIL.search(rest):
            relation = "until"
        elif m := SFX_FROM.search(rest):
            relation = "from"
        if not m:
            break
        end += len(m[0])
    return {"end": end, "approx": approx, "relation": relation, "bareJeon": bare_jeon}


def scan_duration_suffix(s: str, pos: int) -> dict[str, Any]:
    end = pos
    approx = False
    modifier: str | None = None
    for _ in range(3):
        rest = s[end:]
        if not approx:
            m = SFX_APPROX.search(rest)
            if m:
                approx = True
                end += len(m[0])
                continue
        if modifier:
            break
        # 조사는 뒤에 방향 낱말이 올 때만 먹음 ('20분만 더' · '20분이 더')
        p = SFX_PARTICLE.search(rest)
        off = len(p[0]) if p else 0
        hit: tuple[str, int] | None = None
        for try_off in (0, off) if p else (0,):
            for mod, pattern in MOD_RES:
                mm = pattern.search(rest[try_off:])
                if mm:
                    hit = (mod, try_off + len(mm[0]))
                    break
            if hit:
                break
        if not hit:
            break
        modifier = hit[0]
        end += hit[1]
        # '10분 더 일찍' · '10분 더 늦게'는 방향이 먼저 — '더'는 강조일 뿐
        if modifier == "more":
            after = s[end:]
            for mod, pattern in MOD_RES:
                if mod != "earlier" and mod != "later":
                    continue
                mm = pattern.search(after)
                if mm:
                    modifier = mod
                    end += len(mm[0])
                    break
    return {"end": end, "approx": approx, "modifier": modifier}


_APPROX_PREFIX = _re(r"(?:^|[^가-힣])(?:한|약|대략|대충|거의)\s*$")


def approx_prefix(s: str, start: int) -> bool:
    return _APPROX_PREFIX.search(s[max(0, start - 4) : start]) is not None


def num_of(g: str | None) -> int | float | None:
    return None if g is None else parse_korean_number(g)


def minute_of(g: dict[str, str | None], bad: int) -> int | float:
    """MIN_PART가 잡은 분. 없으면 0, 못 읽으면 bad"""
    if g["half"]:
        return 30
    if g["md"] is not None:
        return int(g["md"])
    if g["ms"] is not None:
        n = num_of(g["ms"])
        return bad if n is None else n
    if g["mb"] is not None:
        return int(g["mb"])  # '7시 40에'
    return 0


_NADU = _re(r"(?:^|[^가-힣])나$")


def is_nadu_slang(s: str, st: int, hn: str | None) -> bool:
    """'나두(나도) 시간 없어'의 '두'는 숫자가 아님"""
    return hn is not None and hn.startswith("두") and _NADU.search(s[max(0, st - 2) : st]) is not None


# 동사 '두다'의 높임 '두시-' ('그대로 두시면') — 2시가 아님. 뒤 꼴만으로 동사인 것
DU_VERB_STRONG = _re(
    r"^(?:는\s*(?:게(?!임)|거(?!리|울|의)|걸(?!음)|건(?!강|물|너)|것|데(?!이)|대로|편(?!의|지)|동안|만큼)|는지|길|기(?:로|를|에|만|도|는|가)|려|도록)"
)
# 시각 + 이다 준말로도 읽히는 꼴 — 앞이 보조 동사 자리일 때만 동사
DU_VERB_WEAK = _re(r"^(?:는|면|고|죠|지|니|라|잖|던|겠)")
# 끝이 ㅏ · ㅓ 모음이어도 '-아/어'가 아니라 조사인 낱말 끝
DU_PARTICLE_END = _re(r"[가나와서]$")
DU_ADVERB = _re(r"^(?:그대로|그냥|따로|미리|계속|일단|좀|잠깐|넉넉히|넉넉하게|여유있게|조금|더)$")
DU_NOT_AUX = {"이따", "아까", "나", "너", "저", "내가", "제가", "벌써", "아마", "먼저"}
AUX_SINGLE = {"켜", "꺼", "써", "해", "놔", "둬", "줘", "봐", "떠", "펴", "재", "깨"}
_OBJECT_END = _re(r"[을를]$")


def aux_context(w: str) -> bool:
    """앞 낱말이 '-아/어' · 목적어(을/를) · 부사라 뒤 '두시-'가 동사 자리인지"""
    if DU_ADVERB.search(w):
        return True
    if w in DU_NOT_AUX:
        return False
    if len(w) >= 2 and _OBJECT_END.search(w):
        return True
    if len(w) == 1:
        return w in AUX_SINGLE
    if DU_PARTICLE_END.search(w):
        return False
    c = ord(w[-1]) - 0xAC00
    if c < 0 or c >= 11172 or c % 28 != 0:
        return False  # 받침 없음
    vowel = (c // 28) % 21
    return vowel in (0, 1, 4, 6, 9, 10, 14)  # ㅏ ㅐ ㅓ ㅕ ㅘ ㅙ ㅝ


_LAST_HANGUL_WORD = _re(r"([가-힣]+)\s*$")


def du_verb(s: str, hour_start: int, tail_start: int) -> bool:
    """'두시'(분 없이, 때 표시 없이) 뒤가 동사 어미면 True. tail = '시' 바로 뒤부터"""
    tail = s[tail_start : tail_start + 12]
    if DU_VERB_STRONG.search(tail):
        return True
    if not DU_VERB_WEAK.search(tail):
        return False
    m = _LAST_HANGUL_WORD.search(s[max(0, hour_start - 12) : hour_start])
    return m is not None and aux_context(_WS_RUN.sub("", m[1]))


_DAY_AFTER_WORD = _re(r"모레|모래")
_ABOUT = _re(r"^\s*정도")
_HAN_SI_IDIOM = _re(r"^\s*(?:도\s*(?:\S+\s*){0,2}(?:못|안|않|없)|라도|가\s*급)")
_SENTENCE_START = _re(r"(?:^|[.!?\n]\s*)$")
_NE_ANSWER = _re(r"^\s*시간\s*(?:은|이|도)?\s*(?:괜찮|돼|되|있|없|맞|충분)")
_DIGITS = _re(r"\d+")


def find_time_mentions(text: str) -> list[dict[str, Any]]:
    """글에서 시각 · 길이 · 횟수 · 날짜를 찾음. 겹치면 먼저 잡힌 쪽(진행 분수 → 날짜 · 날 수 → 시각 → 서수 → 길이 → 횟수 → 기타).
    구조 숫자('1번 출구' · '3학년')와 진행 분수는 kind 'other', '3일 동안' · '이틀'은 count(unit 'days'), '어젯밤'은 last_night."""
    s = _to_units(latin_am_pm(prep(text)))
    taken = bytearray(len(s))
    out: list[dict[str, Any]] = []

    def free(a: int, b: int) -> bool:
        if any(taken[a:b]):
            return False
        return b > a

    def fill(a: int, b: int) -> None:
        for i in range(a, min(b, len(taken))):
            taken[i] = 1

    def claim(m: dict[str, Any]) -> None:
        fill(m["start"], m["end"])
        out.append(m)

    def base(start: int, end: int) -> dict[str, Any]:
        return {"raw": _from_units(s[start:end]), "start": start, "end": end}

    # 0) 진행 분수 ('루틴 1/3단계') — 날짜보다 먼저 (분자 ≤ 분모일 때만)
    for pattern, behind in ((RE["fractionAfter"], None), (RE["fractionBefore"], _after_fraction_word)):
        for m in _match_all(pattern, s, behind):
            st, en = m.start(), m.end()
            n = int(m["n"])
            d = int(m["d"])
            if not free(st, en) or d < 1 or n > d:
                continue
            claim({**base(st, en), "kind": "other", "value": n, "unit": "분수", "denominator": d})

    # 1) 날짜
    for m in _match_all(RE["dateIso"], s):
        st, en = m.start(), m.end()
        if not free(st, en) or make_date(int(m["y"]), int(m["m"]), int(m["d"])) is None:
            continue
        value = {"type": "absolute", "year": int(m["y"]), "month": int(m["m"]), "day": int(m["d"])}
        claim({**base(st, en), "kind": "date", "value": value})
    for key_name in ("dateMd", "dateSlash"):
        for m in _match_all(RE[key_name], s):
            g = m.groupdict()
            st, en = m.start(), m.end()
            mo = int(g["m"])
            da = int(g["d"])
            if not free(st, en) or mo < 1 or mo > 12 or da < 1 or da > 31:
                continue
            year = int(g["y"]) if g.get("y") else None
            value = {"type": "absolute", "year": year, "month": mo, "day": da}
            claim({**base(st, en), "kind": "date", "value": value})
    for m in _match_all(RE["dateNight"], s):
        st, en = m.start(), m.end()
        if not free(st, en):
            continue
        claim({**base(st, en), "kind": "date", "value": {"type": "relative", "key": "last_night"}})
    for m in _match_all(RE["dateRel"], s):
        st, en = m.start(), m.end()
        if not free(st, en):
            continue
        k = _WS_RUN.sub("", m["k"])
        if _DAY_AFTER_WORD.search(k):
            key = "day_after"
        elif k == "오늘":
            key = "today"
        elif k == "내일" or k == "낼":
            key = "tomorrow"
        else:
            key = "yesterday"
        claim({**base(st, en), "kind": "date", "value": {"type": "relative", "key": key}})
    for m in _match_all(RE["dateWeekday"], s):
        st, en = m.start(), m.end()
        if not free(st, en):
            continue
        w = _WS_RUN.sub("", m["w"] or "")
        if w in ("", "이번주", "금주"):
            week = "this"
        elif w in ("다다음주", "다음다음주", "다담주"):
            week = "after_next"
        elif w in ("저번주", "지난주"):
            week = "last"
        else:
            week = "next"
        explicit = w != "" and w != "다음"
        value = {"type": "weekday", "week": week, "weekday": WEEKDAY_OF[m["d"]], "explicit": explicit}
        claim({**base(st, en), "kind": "date", "value": value})
    for m in _match_all(RE["dateMonthRel"], s):
        st, en = m.start(), m.end()
        da = int(m["d"])
        if not free(st, en) or da < 1 or da > 31:
            continue
        mo_word = _WS_RUN.sub("", m["mo"])
        month_offset = 0 if mo_word == "이번달" else (2 if mo_word == "다다음달" else 1)
        value = {"type": "absolute", "year": None, "month": None, "day": da, "monthOffset": month_offset}
        claim({**base(st, en), "kind": "date", "value": value})
    # 날 수 ('3일 동안' · '최근 7일 중 3일') — 월이 붙은 날짜 뒤, 일만 쓴 날짜 앞. raw는 숫자 + '일'까지만
    # dayCountBefore · dayCountNal은 본문이 같아 Python re가 같은 객체를 돌려줌 — 이름으로 가름
    for key_name, behind in (
        ("dayCount", _not_after_bak),
        ("dayCountBefore", _after_count_word),
        ("dayCountNal", _after_nal),
    ):
        for m in _match_all(RE[key_name], s, behind):
            g = m.groupdict()
            st, en = m.start(), m.end()
            if not free(st, en):
                continue
            v = int(g["d"])
            # '날이 N일'은 앞이 꾸미는 말일 때만 날 수 — '발표 날이 9일'은 날짜로 남김
            both = False  # 날짜로도 읽힘
            if key_name == "dayCountNal":
                nal = NAL_BEFORE.search(s[:st])
                w = nal[1] if nal else ""
                last = w[-1] if w else None
                if not (last == "던" or jong(last) == J_N or jong(last) == J_L):
                    continue
                both = True
            elif _ABOUT.search(s[en:]):
                both = True
            lo = int(g["rs"]) if g.get("rs") is not None else None
            rng = None if lo is None else [min(lo, v), max(lo, v)]
            c = {
                **base(st, en),
                "kind": "count",
                "value": rng[0] if rng else v,
                "range": rng,
                "native": False,
                "unit": "days",
            }
            if both and not rng and 1 <= v <= 31:
                c["dateDay"] = v
            claim(c)
    for m in _match_all(RE["dayNative"], s):
        st, en = m.start(), m.end()
        if not free(st, en):
            continue
        k = _WS_RUN.sub("", m["n"])
        rng = NATIVE_DAY_RANGES.get(k)
        v = rng[0] if rng else NATIVE_DAYS[k]
        # '이틀 뒤 · 전 · 후 · 만'은 날짜로도 읽혀 검사하지 않는 구조 숫자
        if DAY_OFFSET_AFTER.search(s[en:]):
            claim({**base(st, en), "kind": "other", "value": v, "unit": "일"})
            continue
        claim(
            {
                **base(st, en),
                "kind": "count",
                "value": v,
                "range": list(rng) if rng else None,
                "native": True,
                "unit": "days",
            }
        )
    for m in _match_all(RE["dateDay"], s, _not_after_bak):
        st, en = m.start(), m.end()
        da = int(m["d"])
        if not free(st, en) or da < 1 or da > 31:
            continue
        value = {"type": "absolute", "year": None, "month": None, "day": da}
        claim({**base(st, en), "kind": "date", "value": value})

    # 2) 시각
    for m in _match_all(RE["noon"], s):
        st = m.start()
        if not free(st, st + 2):
            continue
        sfx = scan_clock_suffix(s, st + 2)
        v = 720 if m[0] == "정오" else 0
        c = clock_mention(base(st, sfx["end"]), 12 if m[0] == "정오" else 0, 0, m[0], False)
        claim({**c, "value": v, "candidates": [v], "approx": sfx["approx"], "relation": sfx["relation"]})
    for m in _match_all(RE["clockColon"], s):
        g = m.groupdict()
        st = m.start()
        sfx = scan_clock_suffix(s, m.end())
        if not free(st, sfx["end"]):
            continue
        padded = len(g["h"]) == 2 and g["h"].startswith("0")
        c = clock_mention(base(st, sfx["end"]), int(g["h"]), int(g["m"]), g["p"], padded)
        if c:
            approx = sfx["approx"] or approx_prefix(s, st)
            claim({**c, "approx": approx, "relation": sfx["relation"]})
    for m in _match_all(RE["clockKo"], s):
        g = m.groupdict()
        st = m.start()
        sfx = scan_clock_suffix(s, m.end())
        if not free(st, sfx["end"]):
            continue
        hour = int(g["hd"]) if g["hd"] is not None else num_of(g["hn"])
        if hour is None or (g["hn"] is not None and hour > 12):
            continue
        # 관용어 '한 시도 못 쉬었어' · '한시라도 빨리'
        if g["hn"] == "한" and _HAN_SI_IDIOM.search(s[m.end() :]):
            continue
        if is_nadu_slang(s, st, g["hn"]):
            continue
        minute_given = any(g[name] is not None for name in ("half", "md", "ms", "mb"))
        if (
            g["hn"] == "두"
            and not g["p"]
            and g["rs"] is None
            and not minute_given
            and du_verb(s, st, m.end())
        ):
            continue
        minute = minute_of(g, -1)
        period = g["p"]
        padded = g["hd"] is not None and len(g["hd"]) == 2 and g["hd"].startswith("0")  # '07시' = 24시간 표기
        approx = sfx["approx"] or approx_prefix(s, st)
        if g["rs"] is not None:
            # '7~8시' — 앞쪽 시도 같은 때 표시로 따로 냄
            rs_start, rs_end = m.span("rs")
            hour_start = m.start("hd") if g["hd"] is not None else m.start("hn")
            first = clock_mention(base(st if g["p"] else rs_start, rs_end), int(g["rs"]), 0, period, False)
            second = clock_mention(base(hour_start, sfx["end"]), hour, minute, period, False)
            if first and second:
                claim({**first, "approx": approx})
                claim({**second, "approx": approx, "relation": sfx["relation"]})
                fill(st, sfx["end"])
            continue
        c = clock_mention(base(st, sfx["end"]), hour, minute, period, padded)
        if not c:
            continue
        candidates = c["candidates"]
        # '8시 10분 전'은 '8:10보다 앞'과 '7:50' 둘 다로 읽힘 — 분을 '분'까지 말했고 '이전'이 아닌 '전'일 때만
        if (
            sfx["relation"] == "before"
            and sfx["bareJeon"]
            and (g["md"] is not None or g["ms"] is not None)
            and 1 <= minute <= 30
        ):
            minus = [js.js_mod(js.js_mod(v - 2 * minute, 1440) + 1440, 1440) for v in candidates]
            candidates = [*candidates, *[v for v in minus if v not in candidates]]
        claim({**c, "candidates": candidates, "approx": approx, "relation": sfx["relation"]})

    # 3) 서수 ('첫 번째' · '둘째') — 횟수로 세지 않음
    for m in _match_all(RE["ordinal"], s):
        st, en = m.start(), m.end()
        if not free(st, en):
            continue
        d = m["d"]
        v = js.js_number(d) if d is not None else (1 if m["n"] == "첫" else num_of(m["n"]))
        claim({**base(st, en), "kind": "other", "value": v, "unit": "번째"})

    # 4) 길이 · 횟수 범위 ('한두 시간' · '두세 번')
    for m in _match_all(RE["rangeNative"], s):
        st = m.start()
        lo, hi = RANGE_NATIVE[m["r"]]
        if m["u"] == "시간":
            sfx = scan_duration_suffix(s, m.end())
            if not free(st, sfx["end"]):
                continue
            claim(
                {
                    **base(st, sfx["end"]),
                    "kind": "duration",
                    "value": lo * 60,
                    "range": None if lo == hi else [lo * 60, hi * 60],
                    "approx": True,
                    "modifier": sfx["modifier"],
                }
            )
        else:
            en = m.end()
            if not free(st, en):
                continue
            claim(
                {
                    **base(st, en),
                    "kind": "count",
                    "value": lo,
                    "range": None if lo == hi else [lo, hi],
                    "native": True,
                    "unit": "times",
                }
            )

    # 5) 길이
    for m in _match_all(RE["durHour"], s):
        g = m.groupdict()
        st = m.start()
        sfx = scan_duration_suffix(s, m.end())
        if not free(st, sfx["end"]):
            continue
        if g["hd"] is not None:
            h = js.js_number(g["hd"])
        else:
            h = num_of(g["hn"] if g["hn"] is not None else g["hs"])
        if h is None:
            continue
        # 문장 첫 '네 시간 괜찮아요'의 '네'는 대답
        if g["hn"] == "네" and _SENTENCE_START.search(s[:st]) and _NE_ANSWER.search(s[st + 1 :]):
            continue
        if is_nadu_slang(s, st, g["hn"]):
            continue
        v = js.js_round(h * 60 + minute_of(g, 0))
        # '3~4시간' — 범위 앞쪽은 시간만
        lo = None if g["rs"] is None else js.js_round(js.js_number(g["rs"]) * 60)
        rng = None if lo is None else [js.js_min(lo, v), js.js_max(lo, v)]
        claim(
            {
                **base(st, sfx["end"]),
                "kind": "duration",
                "value": rng[0] if rng else v,
                "range": rng,
                "approx": sfx["approx"] or approx_prefix(s, st) or rng is not None,
                "modifier": sfx["modifier"],
            }
        )
    for m in _match_all(RE["durHalfHour"], s):
        st = m.start()
        sfx = scan_duration_suffix(s, m.end())
        if not free(st, sfx["end"]):
            continue
        claim(
            {
                **base(st, sfx["end"]),
                "kind": "duration",
                "value": 30,
                "range": None,
                "approx": sfx["approx"],
                "modifier": sfx["modifier"],
            }
        )
    for m in _match_all(RE["durList"], s):
        # '5/10/15분' · '5, 10, 15분' — 각 숫자를 길이로
        st, en = m.start(), m.end()
        if not free(st, en):
            continue
        for n in _DIGITS.finditer(m[0]):
            a = st + n.start()
            last = a + len(n[0]) == en - len(m["u"])
            b = en if last else a + len(n[0])
            claim(
                {
                    **base(a, b),
                    "kind": "duration",
                    "value": js.js_number(n[0]),
                    "range": None,
                    "approx": False,
                    "modifier": None,
                }
            )
        fill(st, en)
    for m in _match_all(RE["durMin"], s):
        g = m.groupdict()
        st = m.start()
        sfx = scan_duration_suffix(s, m.end())
        if not free(st, sfx["end"]):
            continue
        v = js.js_number(g["d"]) if g["d"] is not None else num_of(g["s"])
        if v is None:
            continue
        lo = None if g["rs"] is None else js.js_number(g["rs"])
        claim(
            {
                **base(st, sfx["end"]),
                "kind": "duration",
                "value": v if lo is None else lo,
                "range": None if lo is None else [lo, v],
                "approx": sfx["approx"] or approx_prefix(s, st) or lo is not None,
                "modifier": sfx["modifier"],
            }
        )

    # 6) 횟수
    for m in _match_all(RE["countDigit"], s):
        st, en = m.start(), m.end()
        if not free(st, en):
            continue
        claim(
            {
                **base(st, en),
                "kind": "count",
                "value": js.js_number(m["n"]),
                "range": None,
                "native": False,
                "unit": "times",
            }
        )
    for m in _match_all(RE["countNative"], s):
        st, en = m.start(), m.end()
        v = num_of(m["n"])
        if not free(st, en) or v is None:
            continue
        claim({**base(st, en), "kind": "count", "value": v, "range": None, "native": True, "unit": "times"})

    # 7) 그 밖의 숫자 (구조 숫자 · 단위 없는 숫자)
    for m in _match_all(RE["struct"], s):
        st, en = m.start(), m.end()
        if not free(st, en):
            continue
        claim({**base(st, en), "kind": "other", "value": js.js_number(m["n"]), "unit": m["u"]})
    for m in _match_all(RE["bare"], s):
        st, en = m.start(), m.end()
        if not free(st, en):
            continue
        claim({**base(st, en), "kind": "other", "value": js.js_number(m[0]), "unit": ""})

    return sorted(out, key=lambda x: x["start"])


# ───────── 12시간 모호성 풀기 ─────────

# 약속 시각에서 흔히 오후로 읽는 시 — 기본값이 아니라 옵션으로만 씀
APPOINTMENT_PM_HOURS = [1, 2, 3, 4, 5, 6, 7]


def resolve_clock(mention: dict[str, Any], opts: dict[str, Any] | None = None) -> dict[str, Any]:
    """opts: defaultPeriod('AM' · 'PM' · 'AUTO') · pmHours · after(분, 주면 그 뒤 가장 가까운 해석 — defaultPeriod보다 우선)"""
    opts = {} if opts is None else opts

    def done(minutes: float, by: str) -> dict[str, Any]:
        return {
            "minutes": minutes,
            "hhmm": clock_to_hhmm(minutes),
            "ambiguous": mention["hour12Ambiguous"],
            "by": by,
        }

    if not mention["hour12Ambiguous"]:
        return done(mention["value"], "explicit")
    h = js.js_mod(mention["hour"], 12)
    am = h * 60 + mention["minute"]
    pm = (h + 12) * 60 + mention["minute"]
    if "after" in opts:
        after = 0 if opts["after"] is None else opts["after"]

        def fwd(c: float) -> float:
            return js.js_mod(js.js_mod(c - after, 1440) + 1440, 1440)

        return done(am if fwd(am) <= fwd(pm) else pm, "after")
    default = opts.get("defaultPeriod")
    if default == "AM":
        return done(am, "option")
    if default == "PM":
        return done(pm, "option")
    if default == "AUTO":
        pm_hours = opts.get("pmHours")
        pm_hours = APPOINTMENT_PM_HOURS if pm_hours is None else pm_hours
        return done(pm, "option") if mention["hour"] in pm_hours else done(mention["value"], "literal")
    return done(mention["value"], "literal")


# ───────── 날짜 풀기 ─────────


def _resolved(date: str | None, reason: str | None = None) -> dict[str, Any]:
    """모호하지 않은 결과 {date, ambiguous: false, alternative: null[, reason]}"""
    out: dict[str, Any] = {"date": date, "ambiguous": False, "alternative": None}
    if reason is not None:
        out["reason"] = reason
    return out


def weekday_date(
    v: dict[str, Any], today: str, this_week: dict[str, str], next_week: dict[str, str]
) -> dict[str, Any]:
    """요일 언급 풀기 — today · 이번 주 · 다음 주 표를 받아서"""
    this_w = this_week[v["weekday"]]
    next_w = next_week[v["weekday"]]
    if v["week"] == "last":
        return _resolved(add_days(this_w, -7))
    if v["week"] == "after_next":
        return _resolved(add_days(next_w, 7))
    if v["week"] == "this":
        if not v["explicit"] and this_w < today:
            return {
                "date": next_w,
                "ambiguous": True,
                "alternative": this_w,
                "reason": "요일만 말함 — 이번 주 그 요일은 지나서 다음 주로 봄",
            }
        return _resolved(this_w)
    if not v["explicit"] and this_w > today:
        return {
            "date": next_w,
            "ambiguous": True,
            "alternative": this_w,
            "reason": "'다음 X요일' — 이번 주 X요일일 수도 있음",
        }
    return _resolved(next_w)


def calendar_shift(today: str, calendar_today: str | None) -> int:
    """달력 오늘이 대화 기준일보다 며칠 뒤인지 (안 주면 0 · 앞서면 0)"""
    if calendar_today is None:
        return 0
    a = parse_local_date(today)
    b = parse_local_date(calendar_today)
    if a is None or b is None:
        return 0
    return max(0, js.js_round((b - a) / DAY_MS))


def resolve_relative_date(
    mention: dict[str, Any], ctx_dates: dict[str, Any], calendar_today: str | None = None
) -> dict[str, Any]:
    """날짜 언급(또는 날짜 값)을 컨텍스트 날짜표(대화 기준일 = dates.today)로 풂 → {date, ambiguous, alternative, reason?}

    자정 뒤(calendarToday ≠ today)의 상대 날짜 · 요일은 다르게 읽힐 수 있으면 ambiguous. 요일만 말했는데 지났으면 다음 주,
    일만 말했는데 지났으면 다음 달, 월 · 일만 말한 날짜는 반년 넘게 지났으면 내년."""
    v = mention["value"] if "kind" in mention else mention
    today = ctx_dates["today"]
    if v["type"] == "relative":
        if v["key"] == "today":
            date = today
        elif v["key"] == "tomorrow":
            date = ctx_dates["tomorrow"]
        elif v["key"] == "day_after":
            date = ctx_dates["day_after"]
        else:
            date = add_days(today, -1)
        shift = calendar_shift(today, calendar_today)
        if shift != 0:
            return {
                "date": date,
                "ambiguous": True,
                "alternative": add_days(date, shift),
                "reason": "자정이 지난 뒤 말한 상대 날짜 — 달력 날짜로 뜻했을 수 있음 (대화 기준일 ≠ 달력 오늘)",
            }
        return _resolved(date)
    if v["type"] == "weekday":
        r = weekday_date(v, today, ctx_dates["this_week"], ctx_dates["next_week"])
        shift = calendar_shift(today, calendar_today)
        if shift == 0:
            return r
        # 자정 뒤: 달력 날짜 기준으로도 풀어 보고 다르면 모호. 일 → 월 자정이면 '이번 주'도 바뀜
        cal = add_days(today, shift)
        crosses = cal == ctx_dates["next_week"]["MON"]

        def shifted(w: dict[str, str]) -> dict[str, str]:
            return {k: add_days(d, 7) for k, d in w.items()}

        if crosses:
            c = weekday_date(v, cal, ctx_dates["next_week"], shifted(ctx_dates["next_week"]))
        else:
            c = weekday_date(v, cal, ctx_dates["this_week"], ctx_dates["next_week"])
        if c["date"] == r["date"]:
            return r
        return {
            "date": r["date"],
            "ambiguous": True,
            "alternative": c["date"],
            "reason": "자정이 지난 뒤 말한 요일 — 달력 날짜 기준이면 다른 날 (대화 기준일 ≠ 달력 오늘)",
        }
    ty = js.js_number(today[0:4])
    tm = js.js_number(today[5:7])
    if v["year"] is not None and v["month"] is not None:
        d = make_date(v["year"], v["month"], v["day"])
        return _resolved(d) if d else _resolved(None, "없는 날짜")
    if v["month"] is not None:
        # 반년 넘게 지났거나 올해엔 없는 날(2/29)이면 다음 해들에서 찾음
        floor = add_days(today, -180)
        for y in range(ty, ty + 5):
            d = make_date(y, v["month"], v["day"])
            if d and d >= floor:
                return _resolved(d)
        return _resolved(None, "없는 날짜")
    if v["day"] < 1 or v["day"] > 31:
        return _resolved(None, "없는 날짜")
    if "monthOffset" in v:
        # '다음 달 15일' — 달을 말했으니 지났어도 넘기지 않음
        k = tm - 1 + (v["monthOffset"] or 0)
        d = make_date(ty + js.js_floor(k / 12), js.js_mod(k, 12) + 1, v["day"])
        return _resolved(d) if d else _resolved(None, "없는 날짜")
    this_month = make_date(ty, tm, v["day"])
    if this_month and this_month >= today:
        return _resolved(this_month)
    # 지났거나 이번 달엔 없는 날 → 그 날이 있는 다음 달 (1/31에 '30일' → 3/30)
    nxt: str | None = None
    k = 1
    while k <= 3 and not nxt:
        mo = js.js_mod(tm - 1 + k, 12) + 1
        nxt = make_date(ty + js.js_floor((tm - 1 + k) / 12), mo, v["day"])
        k += 1
    return {
        "date": nxt,
        "ambiguous": True,
        "alternative": this_month,
        "reason": "월 없이 일만 말함 — 이번 달 그 날은 지나서 다음 달로 봄"
        if this_month
        else "이번 달엔 없는 날 — 그 날이 있는 다음 달로 봄",
    }


# ───────── 문장 나누기 · 말투 ─────────

# Extended_Pictographic (Python re에 \p가 없어 Node 24 · Unicode 17의 범위를 적음)
_PICTOGRAPHIC = (
    r"\u00A9\u00AE\u203C\u2049\u2122\u2139\u2194-\u2199\u21A9\u21AA\u231A\u231B\u2328\u23CF"
    r"\u23E9-\u23F3\u23F8-\u23FA\u24C2\u25AA\u25AB\u25B6\u25C0\u25FB-\u25FE\u2600-\u2604\u260E"
    r"\u2611\u2614\u2615\u2618\u261D\u2620\u2622\u2623\u2626\u262A\u262E\u262F\u2638-\u263A\u2640"
    r"\u2642\u2648-\u2653\u265F\u2660\u2663\u2665\u2666\u2668\u267B\u267E\u267F\u2692-\u2697\u2699"
    r"\u269B\u269C\u26A0\u26A1\u26A7\u26AA\u26AB\u26B0\u26B1\u26BD\u26BE\u26C4\u26C5\u26C8"
    r"\u26CE\u26CF\u26D1\u26D3\u26D4\u26E9\u26EA\u26F0-\u26F5\u26F7-\u26FA\u26FD\u2702\u2705"
    r"\u2708-\u270D\u270F\u2712\u2714\u2716\u271D\u2721\u2728\u2733\u2734\u2744\u2747\u274C\u274E"
    r"\u2753-\u2755\u2757\u2763\u2764\u2795-\u2797\u27A1\u27B0\u27BF\u2934\u2935\u2B05-\u2B07"
    r"\u2B1B\u2B1C\u2B50\u2B55\u3030\u303D\u3297\u3299\U0001F004\U0001F02C-\U0001F02F"
    r"\U0001F094-\U0001F09F\U0001F0AF\U0001F0B0\U0001F0C0\U0001F0CF\U0001F0D0\U0001F0F6-\U0001F0FF"
    r"\U0001F170\U0001F171\U0001F17E\U0001F17F\U0001F18E\U0001F191-\U0001F19A\U0001F1AE-\U0001F1E5"
    r"\U0001F201-\U0001F20F\U0001F21A\U0001F22F\U0001F232-\U0001F23A\U0001F23C-\U0001F23F"
    r"\U0001F249-\U0001F25F\U0001F266-\U0001F321\U0001F324-\U0001F393\U0001F396\U0001F397"
    r"\U0001F399-\U0001F39B\U0001F39E-\U0001F3F0\U0001F3F3-\U0001F3F5\U0001F3F7-\U0001F3FA"
    r"\U0001F400-\U0001F4FD\U0001F4FF-\U0001F53D\U0001F549-\U0001F54E\U0001F550-\U0001F567"
    r"\U0001F56F\U0001F570\U0001F573-\U0001F57A\U0001F587\U0001F58A-\U0001F58D\U0001F590"
    r"\U0001F595\U0001F596\U0001F5A4\U0001F5A5\U0001F5A8\U0001F5B1\U0001F5B2\U0001F5BC"
    r"\U0001F5C2-\U0001F5C4\U0001F5D1-\U0001F5D3\U0001F5DC-\U0001F5DE\U0001F5E1\U0001F5E3"
    r"\U0001F5E8\U0001F5EF\U0001F5F3\U0001F5FA-\U0001F64F\U0001F680-\U0001F6C5"
    r"\U0001F6CB-\U0001F6D2\U0001F6D5-\U0001F6E5\U0001F6E9\U0001F6EB-\U0001F6F0"
    r"\U0001F6F3-\U0001F6FF\U0001F7DA-\U0001F7FF\U0001F80C-\U0001F80F\U0001F848-\U0001F84F"
    r"\U0001F85A-\U0001F85F\U0001F888-\U0001F88F\U0001F8AE\U0001F8AF\U0001F8BC-\U0001F8BF"
    r"\U0001F8C2-\U0001F8CF\U0001F8D9-\U0001F8FF\U0001F90C-\U0001F93A\U0001F93C-\U0001F945"
    r"\U0001F947-\U0001F9FF\U0001FA58-\U0001FA5F\U0001FA6E-\U0001FAFF\U0001FC00-\U0001FFFD"
)
# 그림 문자 · 이모지 꾸밈(FE0F · ZWJ · 피부색)
_EMOJI = _PICTOGRAPHIC + r"\uFE0F\u200D\U0001F3FB-\U0001F3FF"

TERM = _re(r"^[.?!…。~]$")
CONTENT = _re(r"[가-힣A-Za-z0-9]")
LAUGH_OR_EMOJI = _re(r"^[ㄱ-ㅎㅏ-ㅣ^" + _EMOJI + r"]$")
TAIL = _re(r"""^[ㄱ-ㅎㅏ-ㅣ^;'"”’」』)\]>*""" + _EMOJI + r"]$")
TRAIL_RE = _re(r"""[\s.?!…。~,'"”’」』^;:)\]>*\-–—ㄱ-ㅎㅏ-ㅣ""" + _EMOJI + r"]+$")
# 띄어쓰기만 있고 문장부호가 없는 글(받아쓰기형)에서 문장 끝으로 볼 존댓말 어미
POLITE_FINAL = _re(r"(?:[어아에예세네지까나가래데고구걸군게해워봐줘돼와셔여려쳐져니]요|죠)$")

J_N = 4  # ㄴ 받침
J_L = 8  # ㄹ 받침
J_B = 17  # ㅂ 받침


def jong(ch: str | None) -> int:
    if not ch:
        return -1
    c = ord(ch[0]) - 0xAC00
    return c % 28 if 0 <= c < 11172 else -1


def _char_at(s: str, i: int) -> str | None:
    """JS s[i] — 범위를 벗어나면(음수 포함) None"""
    return s[i] if 0 <= i < len(s) else None


_BRACKET_TAIL = _re(r"\s*[([][^()[\]]*[)\]]\s*$")


def last_token(sentence: str) -> str:
    """문장 끝 토큰(공백 기준). 끝의 문장부호 · 이모지 · ㅋㅋ · 괄호 묶음은 뺌"""
    t = js_trim(prep(sentence))
    for _ in range(6):
        before = t
        t = TRAIL_RE.sub("", _BRACKET_TAIL.sub("", t, count=1), count=1)
        if t == before:
            break
    return _WS_RUN.split(t)[-1]


_HANGUL_END = _re(r"[가-힣]+$")


def last_word(sentence: str) -> str:
    """문장 끝 낱말(한글 부분만)"""
    m = _HANGUL_END.search(last_token(sentence))
    return m[0] if m else ""


_HAPSYO_END = _re(r"(?:십시오|시오|읍시다|슴다|슴까|십쇼)$")
_HAPSYO_B = _re(r"(?:니다|니까|시다|니당|니닷)$")


def is_hapsyo_word(w: str) -> bool:
    if _HAPSYO_END.search(w):
        return True  # 알겠슴다 · 주십쇼
    m = _HAPSYO_B.search(w)
    return m is not None and jong(_char_at(w, m.start() - 1)) == J_B  # 합니다 · 갑니까 · 있습니다


_NOT_HANGUL_END = _re(r"[^가-힣]$")


def ends_with_polite_final(buf: str) -> bool:
    """받아쓰기형에서 공백 앞 낱말이 문장을 끝내는지"""
    # 끝 64칸(UTF-16)만 봄 — 긴 받아쓰기 글에서 제곱 시간이 안 되게
    t = _from_units(_to_units(buf[-64:])[-64:]).rstrip(JS_WHITESPACE)
    if t == "" or _NOT_HANGUL_END.search(t):
        return False
    w = last_word(t)
    return (
        len(w) >= 2
        and bool(POLITE_FINAL.search(w) or is_hapsyo_word(w))
        and not any(w.endswith(n) for n in NOUN_YO)
    )


_LINE_BREAK = re.compile(r"\r?\n")
_ASCII_DIGIT = _re(r"\d")
_ASCII_ALPHA = _re(r"[A-Za-z]")
_LIST_NUMBER = _re(r"^\d{1,2}\.$")


def _is_space(c: str) -> bool:
    return c != "" and c in JS_WHITESPACE


def split_sentences(text: str) -> list[str]:
    """글을 문장으로 나눔 — 마침표 · 물음표 · 느낌표 · 말줄임 · 물결(뒤가 공백) · 줄바꿈, 공백 앞 ㅋㅋ · 이모지 묶음,
    문장부호 없는 존댓말 끝. '1.5시간' · '7시~8시'는 안 끊고, 내용 없는 조각은 앞 문장에 붙임"""
    raw: list[str] = []
    for line in _LINE_BREAK.split(prep(text)):
        chars = list(line)
        n = len(chars)
        buf = ""

        def push() -> None:
            nonlocal buf
            t = js_trim(buf)
            if t:
                raw.append(t)
            buf = ""

        i = 0
        while i < n:
            c = chars[i]
            prev = chars[i - 1] if i > 0 else ""
            nxt = chars[i + 1] if i + 1 < n else ""
            if TERM.search(c):
                buf += c
                if c == "." and _ASCII_DIGIT.search(prev) and _ASCII_DIGIT.search(nxt):  # 1.5
                    i += 1
                    continue
                if c == "." and _ASCII_ALPHA.search(nxt):  # a.m.
                    i += 1
                    continue
                # 7시~8시 · 월~금은 안 끊고, 존댓말 끝 뒤 물결('좋아요~내일 봐요')은 끊음
                if (
                    c == "~"
                    and nxt != ""
                    and not _is_space(nxt)
                    and not TERM.search(nxt)
                    and not TAIL.search(nxt)
                    and not ends_with_polite_final(buf[:-1])
                ):
                    i += 1
                    continue
                if c == "." and _LIST_NUMBER.search(js_trim(buf)) and _is_space(nxt):  # 번호 목록 '1. 준비물'
                    i += 1
                    continue
                while i + 1 < n and (TERM.search(chars[i + 1]) or TAIL.search(chars[i + 1])):
                    i += 1
                    buf += chars[i]
                push()
            elif LAUGH_OR_EMOJI.search(c):
                had_content = CONTENT.search(buf) is not None
                j = i
                while j < n and (
                    LAUGH_OR_EMOJI.search(chars[j]) or TERM.search(chars[j]) or TAIL.search(chars[j])
                ):
                    buf += chars[j]
                    j += 1
                i = j - 1
                if had_content and (j >= n or _is_space(chars[j])):
                    push()
            elif _is_space(c):
                # 뒤에 ㅋㅋ · 이모지가 오면 그 묶음까지 이 문장에 붙임
                j = i + 1
                while j < n and _is_space(chars[j]):
                    j += 1
                if ends_with_polite_final(buf) and not (j < n and LAUGH_OR_EMOJI.search(chars[j])):
                    push()
                else:
                    buf += c
            else:
                buf += c
            i += 1
        push()
    out: list[str] = []
    for t in raw:
        if not CONTENT.search(t) and out:
            out[-1] += f" {t}"
        else:
            out.append(t)
    return out


POLITE_WORDS = {
    "네",
    "넵",
    "넹",
    "넴",
    "녜",
    "예",
    "옙",
    "네네",
    "넵넵",
    "넹넹",
    "넴넴",
    "예예",
    "옙옙",
    "네넵",
    "아니요",
    "아뇨",
}
# 낱말 목록은 띄어 쓴 글 하나로 적음 (원본 목록과 눈으로 대조하기 쉽게)
BANMAL_WORDS = set("응 웅 엉 어 응응 웅웅 아니 그래 그치 오키 오케이 콜 굿 몰라 그럼 안녕 ㅇㅇ".split())  # noqa: SIM905
INTERJECTIONS = set("아 와 오 헐 대박 음 흠 앗 아하 오호 우와 와우 에휴 아이고 휴 흐음".split())  # noqa: SIM905
NOUN_YO = ["필요", "중요", "주요", "소요", "수요", "강요", "요요", "동요", "개요"]
# 반말 어미처럼 끝나는 명사 (조각 문장 '내일 영어'를 반말로 세지 않게)
NOUN_BLOCK = (  # noqa: SIM905
    "영어 국어 단어 언어 상어 연어 오징어 언니 어머니 할머니 남자 여자 글자 숫자 "
    "의자 과자 모자 상자 혼자 부자 피자 문자 환자 기자 이자 카메라 미래 노래 거래 "
    "가게 무게 동네 가지 편지 휴지 까지 처지 의지 바다 하나 누나 바나나 시대 기대 "
    "반대 군대 침대 회사 교사 의사 도서 순서 주소 학교 과제 "
    # 앱 · 일상 명사 — '알림 메시지' · '다음 주 휴가' · '학교에서' 같은 조각
    "메시지 페이지 강아지 돼지 아버지 금지 휴가 평가 작가 요가 물가 보고서 문서 신청서 "
    "교과서 계약서 독서 안내 실내 올해 새해 이해 오해 방해 배려 고려 스피커 스티커 "
    "소파 아빠 오빠 사이다 감자 분야 마다 에서 "
    # 문장 중간 '-해,' 검사용 — '피해, 손해'는 명사
    "피해 손해 견해 동해 서해 남해 매해"
).split()
BANMAL_END = _re(
    r"(?:구나|구만|거든|잖아|더라|든지|든가|다고|라고|냐고|자고|려고|는데|은데|던데|인데|한데|운데|는걸|은걸|던걸|그래|뭐래|이래|저래|했대|었대|았대|겠대|는대|렇대|셈)$"
)

_HAEYO_END = _re(r"(?:요|죠|죵|쵸|욬)$")
_HAEYO_NASAL = _re(r"[어아에예세해네까나가지게래데고구걸군워봐줘돼와셔자](?:용|여|염|욤)$")


def is_haeyo_word(w: str) -> bool:
    if w == "요" or any(w.endswith(n) for n in NOUN_YO):
        return False
    if _HAEYO_END.search(w):
        return True  # 그쵸 · 알겠어욬
    return _HAEYO_NASAL.search(w) is not None  # 했어용 · 좋아염 · 잘자용


# 끝 글자 — '꺼 · 켜 · 미뤄 · 바꿔 · 슬퍼'처럼 어/아가 줄어든 꼴 포함
_BANMAL_LAST = "어아해돼봐와줘워야지다냐니자라네군가나서내파빠려쳐져펴커써퍼뻐떠꺼켜껴겨혀뎌텨둬놔꿔춰뤄눠숴"


def is_banmal_word(w: str) -> bool:
    if any(w.endswith(n) for n in NOUN_BLOCK):
        return False
    if BANMAL_END.search(w):
        return True
    if not w:
        return False
    last = w[-1]
    prev = _char_at(w, len(w) - 2)
    if last in "게께래까걸" and jong(prev) == J_L:
        return True  # 할게 · 할래 · 할까 · 할걸
    if last == "까" and prev == "니":
        return True  # 그러니까 (합쇼체는 앞에서 걸러짐)
    return last in _BANMAL_LAST


# 문장 중간(쉼표 · 띄어쓰기 앞)의 반말 끝맺음. 이음말('-는데,' · '-고,' · '위해,')과 헷갈리지 않는 꼴만 봄
J_SS = 20  # ㅆ 받침 (했 · 잤 · 었 · 겠)
MID_BANMAL_WORDS = {
    "좋아",
    "싫어",
    "그래",
    "맞아",
    "몰라",
    "괜찮아",
    "알았어",
    "알겠어",
    "됐어",
    "그치",
    "있지",
    "있잖아",
}
# 쉼표 앞 '-해,'는 이음말이 흔해 상태 · 기분 낱말만 반말로 봄
FEEL_HAE = _re(
    r"(?:피곤|미안|불안|답답|심심|우울|속상|행복|다행|궁금|필요|중요|대단|충분|편|불편|당연|이상|급|섭섭|서운|억울|창피|신기|뿌듯|든든|지루)해$"
)
ADJ_NE = _re(r"(?:하|좋|많|없|있|되|늦|맞|싫|같|괜찮|이|르|크|쁘|프|빠)네$")
# '-구나'가 아니라 낱말 + 조사 '나'('누구나' · '친구나')이거나 부사 '더구나'
GUNA_NOT_END = _re(r"(?:누|더|친|도|가|야|축|농|배|연|요|입|출|기|인|창|탁|문|공|항|완|용|어|경)구나$")
# 반말 마디 뒤에 이 말이 오면 남의 말 · 속생각을 옮긴 것
QUOTE_AFTER = _re(r"^(?:라고|라며|라는|란\s|하고(?!\s*싶)|싶)")


def past_before(w: str, end_len: int) -> bool:
    """끝말 앞 글자가 과거 · 추측 ('했' · '었' · '겠') — '있'은 과거가 아님"""
    ch = _char_at(w, len(w) - end_len - 1)
    return jong(ch) == J_SS and ch != "있"


_GUNA_JANHA = _re(r"(?:구나|잖아)$")
_MID_END = _re(r"(?:구먼|구만|는군|더라|(?:거|이|뭐|건)야)$")
_MID_JI = _re(r"(?:그렇|그러|맞|좋)지$")


def mid_banmal_word(w: str, comma: bool) -> bool:
    """문장 중간 낱말이 끝맺은 반말인지 — '-구나 · -잖아 · 과거 -거든'은 어디서든, 나머지는 쉼표 앞에서만"""
    if _GUNA_JANHA.search(w) and not GUNA_NOT_END.search(w):
        return True
    if w.endswith("거든") and past_before(w, 2):
        return True
    if not comma:
        return False
    if w in MID_BANMAL_WORDS:
        return True
    if _MID_END.search(w):
        return True
    last = w[-1] if w else ""
    if last and last in "군네지다어아" and past_before(w, 1):
        return True  # 했군 · 했네 · 늦었다 · 수고했어
    if last == "네" and ADJ_NE.search(w):
        return True  # 좋네 · 늦잠이네
    if _MID_JI.search(w):
        return True
    return FEEL_HAE.search(w) is not None  # 피곤해, · 미안해,


_QUOTED = _re(r"""(["'“‘「『])[^"'”’」』]*["'”’」』]""")
_MID_CLAUSE = _re(r"([가-힣]+)(\s*,\s*|\s+)")


def mid_banmal_clause(sentence: str) -> str | None:
    """문장 안에 끝맺은 반말 마디가 있으면 그 낱말 (마지막 낱말은 sentence_style이 따로 봄)"""
    # 따옴표 안은 옮긴 말이라 지움 (길이 그대로)
    t = _QUOTED.sub(lambda q: " " * js_length(q[0]), prep(sentence))
    last_content = -1  # 마지막 내용 글자 위치 — 그 앞의 마디만 '중간'
    for i in range(len(t) - 1, -1, -1):
        if CONTENT.search(t[i]):
            last_content = i
            break
    for m in _MID_CLAUSE.finditer(t):
        if m.end() > last_content:
            break
        w = m[1]
        if len(w) < 2 or any(w.endswith(n) for n in NOUN_BLOCK):
            continue
        if QUOTE_AFTER.search(t[m.end() :]):
            continue
        if mid_banmal_word(w, "," in m[2]):
            return w
    return None


def sentence_style(sentence: str) -> str:
    """문장 하나의 말투: haeyo · hapsyo · banmal · unknown. 끝이 해요체여도 중간에 끝맺은 반말 마디가 있으면 banmal"""
    st = final_style(sentence)
    if st != "banmal" and mid_banmal_clause(sentence) is not None:
        return "banmal"
    return st


_STYLE_NOISE = _re(r"[\s.?!…~,]")
_JAMO_BANMAL = _re(r"^(?:ㅇㅇ+|ㅇㅋ(?:ㅇㅋ)*|ㄱㄱ+|ㄴㄴ+|ㅇㅈ)$")
_BARE_YO = _re(r"[^가-힣]요$")


def final_style(sentence: str) -> str:
    bare = _STYLE_NOISE.sub("", prep(sentence))
    if _JAMO_BANMAL.search(bare):
        return "banmal"
    w = last_word(sentence)
    if not w:
        return "unknown"
    if w == "요" and _BARE_YO.search(last_token(sentence)):
        return "haeyo"  # '08:12요' · 'OK요'
    if w in POLITE_WORDS:
        return "haeyo"
    if w in BANMAL_WORDS or w == "마":
        return "banmal"  # '늦지 마' · '걱정 마'
    if w in INTERJECTIONS:
        return "unknown"
    if is_hapsyo_word(w):
        return "hapsyo"
    if is_haeyo_word(w):
        return "haeyo"
    if is_banmal_word(w):
        return "banmal"
    return "unknown"


def style_report(text: str) -> dict[str, Any]:
    detail = [{"text": t, "style": sentence_style(t)} for t in split_sentences(text)]
    r: dict[str, Any] = {
        "sentences": len(detail),
        "haeyo": 0,
        "hapsyo": 0,
        "banmal": 0,
        "unknown": 0,
        "detail": detail,
    }
    for d in detail:
        r[d["style"]] += 1
    return r


# ───────── 물음 세기 ─────────

QUESTION_WORDS = set(
    "어때요 어때 어땠어요 어땠어 어떠세요 어떠셨어요 뭐예요 뭐에요 뭐야 뭔데 뭐지 왜요 왜 언제요 언제야 어디요 어디야".split()  # noqa: SIM905
)

# 동사 '-나다'(만나다 · 일어나다 · 끝나다 …)의 해요체 — '?' 없이는 물음 아님
NA_VERB_YO = _re(
    "(?:^|만|끝|떠|일어|나타|벗어|태어|늘어|헤어|빠져|뛰어|생각|기억|짜증|소리|눈물|냄새|큰일|난리|^지|^신|^화|^겁|^열|^땀|^티|^탈)나(?:요|용|여)$"
)
_KKAYO_END = _re(r"(?:까요|나요|까용|나용|까여|나여)$")
_CONNECTIVE_NI = _re(r"(?:테니|보니)$")
_NYA_END = _re(r"(?:냐|냥|니)$")


def is_question(sentence: str) -> bool:
    """물음 문장인지: '?' 또는 까요 · 나요 · ㄴ가요 · ㅂ니까 · 냐 · 니 · ㄹ까 · 의문사 단독. '죠'는 '?'가 있을 때만"""
    t = prep(sentence)
    if "?" in t:
        return True
    w = last_word(t)
    if not w:
        return False
    if NA_VERB_YO.search(w):
        return False
    if _KKAYO_END.search(w):
        return True
    if w.endswith("가요") and len(w) >= 3 and jong(_char_at(w, len(w) - 3)) == J_N:
        return True  # 괜찮은가요 · 인가요
    if w.endswith("니까") and jong(_char_at(w, len(w) - 3)) == J_B:
        return True  # 합니까
    if w in QUESTION_WORDS:
        return True
    if w == "아니" or any(w.endswith(n) for n in NOUN_BLOCK):
        return False
    if _CONNECTIVE_NI.search(w):
        return False  # '할 테니' · '생각해 보니'는 이음말
    if _NYA_END.search(w):
        return True
    return w.endswith("까") and jong(_char_at(w, len(w) - 2)) == J_L  # 할까 · 갈까


def question_count(text: str) -> int:
    return len([t for t in split_sentences(text) if is_question(t)])


# ───────── 지어낸 숫자 찾기 ─────────


def fraction_key(m: dict[str, Any]) -> str:
    """진행 분수의 비교 키 'N/M'"""
    value = "null" if m["value"] is None else js.js_number_to_string(m["value"])
    return f"{value}/{js.js_number_to_string(m['denominator'])}"


def fractions_in(text: str) -> list[str]:
    """글 속 진행 분수 키 목록 ('루틴 2/3단계 완료' → ['2/3'])"""
    return [fraction_key(m) for m in find_time_mentions(text) if m["kind"] == "other" and m["unit"] == "분수"]


def _day_of(date: str) -> int | float:
    return js.js_number(date[8:10])


def unsupported_numbers(
    text: str,
    allowed: dict[str, Any],
    ctx_dates: dict[str, Any] | None = None,
    opts: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """허용 목록(clocks · durations · counts · dates · dayCounts? · fractions?)에 없는 언급 = 지어낸 숫자 후보.
    때 표시 없는 시각은 오전 · 오후 중 하나만 맞아도 통과, 서수 · 구조 숫자 · 관용어 '한 번'은 걸지 않음.
    opts: calendarToday · implicitDateKeys(기본 오늘 · 내일 · 지난밤)"""
    opts = {} if opts is None else opts
    clocks = {js.js_mod(js.js_mod(c, 1440) + 1440, 1440) for c in allowed["clocks"]}
    durations = set(allowed["durations"])
    counts = set(allowed["counts"])
    dates = set(allowed["dates"])
    day_counts = set(allowed["dayCounts"]) if allowed.get("dayCounts") is not None else counts
    fractions = set(allowed["fractions"]) if allowed.get("fractions") is not None else None
    implicit_keys = opts.get("implicitDateKeys")
    implicit = set(["today", "tomorrow", "last_night"] if implicit_keys is None else implicit_keys)

    def date_ok(m: dict[str, Any]) -> bool:
        v = m["value"]
        if v["type"] == "relative" and v["key"] in implicit:
            return True
        if v["type"] == "absolute":
            if v["month"] is None and "monthOffset" in v and ctx_dates is not None:
                d = resolve_relative_date(v, ctx_dates)["date"]
                return d is not None and d in dates
            if v["month"] is None:
                return any(_day_of(d) == v["day"] for d in allowed["dates"])
            if v["year"] is not None:
                return (make_date(v["year"], v["month"], v["day"]) or "") in dates
            return any(
                js.js_number(d[5:7]) == v["month"] and _day_of(d) == v["day"] for d in allowed["dates"]
            )
        if ctx_dates is None:
            return True
        r = resolve_relative_date(m, ctx_dates, opts.get("calendarToday"))
        return any(d is not None and d in dates for d in (r["date"], r["alternative"]))

    def unsupported(m: dict[str, Any]) -> bool:
        kind = m["kind"]
        if kind == "clock":
            return not any(c in clocks for c in m["candidates"])
        if kind == "duration":
            rng = m["range"]
            if rng is not None:
                return not (rng[0] in durations and rng[1] in durations)
            return m["value"] not in durations
        if kind == "count":
            if m["unit"] == "times" and m["native"] and m["value"] == 1 and m["range"] is None:
                return False  # '한 번 더' · '한번 볼게요'
            ok = day_counts if m["unit"] == "days" else counts
            if "dateDay" in m and any(_day_of(d) == m["dateDay"] for d in allowed["dates"]):
                return False
            rng = m["range"]
            if rng is not None:
                return not (rng[0] in ok and rng[1] in ok)
            return m["value"] not in ok
        if kind == "date":
            return not date_ok(m)
        if kind == "other":
            return m["unit"] == "분수" and fractions is not None and fraction_key(m) not in fractions
        return False

    return [m for m in find_time_mentions(text) if unsupported(m)]


# ───────── 시각 표기 형식 · 오전/오후 정확도 ─────────

DAY_REF_BEFORE_NIGHT = _re(r"(?:(?:지난|어젯|어제)\s?|간)$")
_DIGITAL = _re(r"\d:\d")
_PADDED = _re(r"^0\d")
_LEADING_NON_DIGITS = _re(r"^[^0-9]+")


def clock_forms(text: str) -> list[dict[str, Any]]:
    """시각 언급마다 표기 형식 — form '24h' · '12h'(때 표시 + 1~12시, 정오 · 자정) · 'bare'(때 표시 없는 1~12시)
    → [{mention, form, dayRefNight, selfMixed}]. selfMixed = 때 표시 + 13시 이상 ('오후 18시')"""
    s = _to_units(prep(text))
    out: list[dict[str, Any]] = []
    for m in find_time_mentions(text):
        if m["kind"] != "clock":
            continue
        day_ref_night = m["period"] == "밤" and (
            DAY_REF_BEFORE_NIGHT.search(s[max(0, m["start"] - 3) : m["start"]]) is not None
        )
        self_mixed = False
        if m["period"] == "정오" or m["period"] == "자정":
            form = "12h"
        else:
            digital = _DIGITAL.search(m["raw"]) is not None
            padded = _PADDED.search(_LEADING_NON_DIGITS.sub("", m["raw"], count=1)) is not None
            marker = m["period"] is not None
            out_of_12 = m["hour"] >= 13 or m["hour"] == 0
            marked_digital12 = (
                digital and marker and not day_ref_night and not padded and 1 <= m["hour"] <= 12
            )
            if not marked_digital12 and (digital or out_of_12 or padded):
                form = "24h"
                self_mixed = marker and not day_ref_night and out_of_12
            else:
                form = "12h" if marker else "bare"
        out.append({"mention": m, "form": form, "dayRefNight": day_ref_night, "selfMixed": self_mixed})
    return out


def time_format_report(text: str) -> dict[str, Any]:
    """{has24h, has12h, bare(원문 조각), mixed(24시간 · 때 표시가 섞임), selfMixed}"""
    items = clock_forms(text)
    has24h = any(i["form"] == "24h" for i in items)
    has12h = any(i["form"] == "12h" for i in items)
    self_mixed = [i["mention"]["raw"] for i in items if i["selfMixed"]]
    return {
        "has24h": has24h,
        "has12h": has12h,
        "bare": [i["mention"]["raw"] for i in items if i["form"] == "bare"],
        "mixed": (has24h and has12h) or len(self_mixed) > 0,
        "selfMixed": self_mixed,
    }


def exact_clocks_in(text: str) -> list[int]:
    """글 속 시각 중 오전/오후가 확실한 것의 분 — ampm_exact의 opts.exact 모으기용"""
    return [
        c
        for m in find_time_mentions(text)
        if m["kind"] == "clock" and not m["hour12Ambiguous"]
        for c in m["candidates"]
    ]


def ampm_exact(
    text: str, allowed_clock_minutes: list[float], opts: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    """때 표시가 있는 시각을 허용 시각과 정확히 비교 → [{raw, start, end, minutes, hhmm, period, flipped}].
    opts.exact(오전/오후가 확실한 분)를 주면 그 반대쪽(±12시간)으로 바꾼 것도 걸음"""
    opts = {} if opts is None else opts

    def norm(c: float) -> float:
        return js.js_mod(js.js_mod(js.js_round(c), 1440) + 1440, 1440)

    allowed = {norm(c) for c in allowed_clock_minutes}
    exact = {norm(c) for c in opts["exact"]} if opts.get("exact") is not None else None
    out: list[dict[str, Any]] = []
    for m in find_time_mentions(text):
        if m["kind"] != "clock" or m["period"] is None:
            continue
        if exact is not None and any(norm(c) in exact for c in m["candidates"]):
            continue
        flip_exact = exact is not None and any(norm(c + 720) in exact for c in m["candidates"])
        if not flip_exact and any(norm(c) in allowed for c in m["candidates"]):
            continue
        out.append(
            {
                "raw": m["raw"],
                "start": m["start"],
                "end": m["end"],
                "minutes": m["value"],
                "hhmm": clock_to_hhmm(m["value"]),
                "period": m["period"],
                "flipped": flip_exact or any(norm(c + 720) in allowed for c in m["candidates"]),
            }
        )
    return out
