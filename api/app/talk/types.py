"""서버 AI 공통 계약의 실행 값 — 원본: 본 레포 `supabase/functions/_shared/ai/types.ts`

원본의 타입(interface · type)은 옮기지 않음 — 서버에서는 같은 칸 이름(camelCase · snake_case 그대로)의 dict.
"""

# ───────── 열거값 ─────────

# 화면 라벨 — FE 코드(10/8) 기준. DB 값은 그대로 LOW/NORMAL/HIGH.
IMPORTANCE_LABEL = {"LOW": "평소", "NORMAL": "중요", "HIGH": "매우 중요"}

REASON_TAGS = [
    "MORE_TASKS",
    "OVERSLEPT",
    "HAIR_WASH",
    "TRAFFIC",
    "UNEXPECTED",
    "ESTIMATE_SHORT",
    "ETC",
    "MAKEUP",
    "PRESENTATION",
]
REASON_LABEL = {
    "MORE_TASKS": "준비할 게 많았음",
    "OVERSLEPT": "늦잠",
    "HAIR_WASH": "씻기·머리",
    "TRAFFIC": "교통",
    "UNEXPECTED": "갑작스러운 일",
    "ESTIMATE_SHORT": "예상 자체가 짧음",
    "ETC": "기타",
    "MAKEUP": "화장",
    "PRESENTATION": "발표",
}

WEEKDAYS = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]
WEEKDAY_KO = {"MON": "월", "TUE": "화", "WED": "수", "THU": "목", "FRI": "금", "SAT": "토", "SUN": "일"}
