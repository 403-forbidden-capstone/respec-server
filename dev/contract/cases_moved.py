"""2-19로 서버에 옮긴 함수 경우 — account-delete · briefing-device · alarm-events-device · notify · suggestion-apply

  account_cases() 계정 삭제 — 지워지는 계정 D를 쪽마다 다시 만듦(prepare). Auth에 남았는지까지 견줌(probes)
  device_cases()  기기 키 발급 · 폐기(briefing-device)와 그 키로 올리는 기록(alarm-events-device). 키 · 만료 시각은 만들어지는 값이라 모양과 해시 맞음으로 견줌
  notify_cases()  다른 사람 폰에 푸시 — 권한 · 깨우기 판정 · 받는 사람 · 문구(가짜 Expo가 받은 것)
  apply_cases()   알람 조정 제안 적용 · 고쳐 적용 · 무시 · 되돌리기
토큰이 아예 없는 요청(verify_jwt 함수)은 Edge 게이트웨이 본문이 달라서 안 넣음 — 상태 401은 api/tests/test_e6_routes.py가 봄"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta
from typing import Any

import fx
from cases_push import G, edit_group_setup, nudge_group, token, wake_alarm
from fx import A, B, C, at, from_now
from harness import AUTH_BASE, USERS, Case, Env, http

# 요청 본문에 넣는 진짜 id (fx의 A · B · C는 시작 상태 SQL에서만 바뀌는 자리표시)
A_ID, B_ID, C_ID = (USERS[name][0] for name in "ABC")

# ---------- 호출 때 만들어지는 값 ----------
_KEY = re.compile(r"bdk_[A-Za-z0-9_-]{43}")
_STAMP = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?(Z|\+00:00)")


def _near(value: str, offset: timedelta) -> str | None:
    """지금 + offset의 10분 안이면 시각 글자의 끝 모양(Z · +00:00)을 돌려줌"""
    match = _STAMP.fullmatch(value)
    if not match:
        return None
    moment = datetime.fromisoformat(match.group(1) + "+00:00")
    return match.group(3) if abs(moment - datetime.now(fx.KST) - offset) < timedelta(minutes=10) else None


def clean_volatile(result: dict[str, Any]) -> dict[str, Any]:
    """기기 키 → 모양, 키 해시 → '몇 번째 응답 키의 해시인지', 호출 때 시각 · 30일 뒤 만료 → 자리표시. 맞지 않으면 원래 값 그대로(다름으로 잡힘)"""
    hashes: dict[str, str] = {}

    def collect(body: Any) -> None:
        if isinstance(body, dict) and isinstance(body.get("token"), str) and _KEY.fullmatch(body["token"]):
            hashes[hashlib.sha256(body["token"].encode()).hexdigest()] = f"<{len(hashes) + 1}번째 키의 해시>"

    collect(result.get("body"))
    for step in result.get("then", []):
        collect(step.get("body"))

    def walk(value: Any, key: str = "") -> Any:
        if isinstance(value, dict):
            return {k: walk(v, k) for k, v in value.items()}
        if isinstance(value, list):
            return [walk(v, key) for v in value]
        if not isinstance(value, str):
            return value
        if key == "token" and _KEY.fullmatch(value):
            return "<기기 키>"
        if key == "token_hash":
            return hashes.get(value, value)
        if key == "expires_at" and (tail := _near(value, timedelta(days=30))):
            return f"<30일 뒤 {tail}>"
        if key in ("responded_at", "last_used_at") and (tail := _near(value, timedelta(0))):
            return f"<지금 {tail}>"
        # 깨우기를 다시 보낼 수 있는 시각 — DB가 부른 시각 + 5분으로 만듦
        if key == "next_at" and (tail := _near(value, timedelta(minutes=5))):
            return f"<5분 뒤 {tail}>"
        return value

    return walk(result)


def ago(minutes: float) -> str:
    return from_now(-minutes)


# ---------- account-delete ----------
D = "d0000000-0000-4000-8000-00000000000d"
D_EMAIL = "contract-d@example.test"
D_PASSWORD = "contract-local-only-password"


def make_d(env: Env) -> None:
    """지워질 계정 D를 새로 만들고 로그인 (앞 쪽 실행에서 지워졌을 수 있음)"""
    admin = {"apikey": env.secret, "Authorization": f"Bearer {env.secret}"}
    http("DELETE", f"{AUTH_BASE}/admin/users/{D}", headers=admin)
    http(
        "POST",
        f"{AUTH_BASE}/admin/users",
        headers=admin,
        body={"id": D, "email": D_EMAIL, "password": D_PASSWORD, "email_confirm": True},
    )
    status, body, _ = http(
        "POST",
        f"{AUTH_BASE}/token?grant_type=password",
        headers={"apikey": env.anon},
        body={"email": D_EMAIL, "password": D_PASSWORD},
    )
    if status != 200 or body["user"]["id"] != D:
        raise RuntimeError(f"계정 D 로그인 실패({status}): {str(body)[:200]}")
    env.tokens["D"] = body["access_token"]


D_PROFILE = (
    f"insert into public.profiles (user_id, nickname, timezone, default_buffer_minutes, default_transport, handle) values ('{D}', '계약D', 'Asia/Seoul', 10, 'TRANSIT', 'contract_d') "
    "on conflict (user_id) do update set nickname = excluded.nickname, handle = excluded.handle;\n"
)
D_PROBES = {
    "auth_d": f"select count(*) from auth.users where id = '{D}'",
    "profile_d": f"select count(*) from public.profiles where user_id = '{D}'",
}


def d_data() -> str:
    """D의 개인 일정 · D가 만든 모임(B 참여)과 그 약속 · B의 모임(D 참여) · 푸시 토큰 · 친구"""
    when = at(3, 10)
    return (
        fx.appointment(1, D, when, title="개인")
        + fx.participant(11, 1, D)
        + fx.full_set(110, 1, 11, D, when)
        + fx.group(60, D, [(61, D, "JOINED"), (62, B, "JOINED")], name="D의 모임")
        + fx.appointment(2, D, at(4, 10), group=fx.uid(60), title="모임 약속")
        + fx.participant(21, 2, D)
        + fx.participant(22, 2, B)
        + fx.group(70, B, [(71, B, "JOINED"), (72, D, "JOINED")], name="B의 모임")
        + token(D, "d1")
        + token(B, "b1")
        + f"insert into public.friends (requester_id, addressee_id, status, requested_at, accepted_at) values ('{D}', '{B}', 'ACCEPTED', '{from_now(0)}', '{from_now(0)}');\n"
    )


def account(name: str, body: object | None, setup: str = "", then: list | None = None) -> Case:
    return Case(
        f"account/{name}",
        "account-delete",
        "D",
        body,
        setup=D_PROFILE + setup,
        then=then or [],
        dump=("profiles", "friends"),
        probes=D_PROBES,
        prepare=make_d,
    )


def make_d_logged_out(env: Env) -> None:
    """D로 로그인한 뒤 모든 로그인을 끝냄 — 토큰은 서명 · 만료로는 아직 멀쩡함"""
    make_d(env)
    headers = {"apikey": env.anon, "Authorization": f"Bearer {env.tokens['D']}"}
    status, body, _ = http("POST", f"{AUTH_BASE}/logout?scope=global", headers=headers)
    if status not in (200, 204):
        raise RuntimeError(f"로그아웃 실패({status}): {str(body)[:200]}")


def account_cases() -> list[Case]:
    return [
        Case(
            "account/로그아웃한 토큰 → 401 · 아무것도 안 지움",
            "account-delete",
            "D",
            None,
            setup=D_PROFILE + d_data(),
            dump=("profiles", "friends"),
            probes=D_PROBES,
            prepare=make_d_logged_out,
        ),
        account("본문 없음 · 개인 일정 · 모임 정리 뒤 삭제", None, d_data()),
        account("빈 객체 본문", {}, d_data()),
        account("내 userId를 같이 보냄", {"userId": D}, d_data()),
        account("아무것도 없는 계정", None),
        account("남의 userId → 403 · 아무것도 안 지움", {"userId": B_ID}, d_data()),
        account("userId 모양이 틀림 → 400", {"userId": "abc"}, d_data()),
        account("깨진 본문 → 400", b"not json", d_data()),
        account("삭제 뒤 같은 토큰으로 다시 → 401", None, d_data(), then=[("account-delete", "D", None)]),
    ]


# ---------- briefing-device · alarm-events-device ----------
DEVICE = fx.uid(900)
DEVICE2 = fx.uid(901)
KEY = "bdk_" + "k" * 43
OLD_KEY = "bdk_" + "o" * 43


def key_row(user: str, key: str, device: str, days: float = 1) -> str:
    expires = from_now(int(days * 24 * 60))
    return (
        "insert into public.briefing_devices (user_id, device_id, token_hash, expires_at) values "
        f"('{user}', '{device}', '{hashlib.sha256(key.encode()).hexdigest()}', '{expires}');\n"
    )


def device(name: str, body: object | None, setup: str = "", then: list | None = None) -> Case:
    return Case(
        f"device/{name}",
        "briefing-device",
        "A",
        body,
        setup=setup,
        then=then or [],
        dump=("briefing_devices",),
        clean=clean_volatile,
    )


def issue(device_id: object = DEVICE) -> dict[str, object]:
    return {"action": "issue", "device_id": device_id}


def revoke(device_id: object = DEVICE) -> dict[str, object]:
    return {"action": "revoke", "device_id": device_id}


def events_setup() -> str:
    """A의 두 시간 뒤 일정(알람 네 개 330~333 = 기상 · 준비 · 출발 · 도착) · B의 일정 없는 알람 21 · A의 기기 키"""
    when = from_now(120)
    return (
        fx.appointment(3, A, when, title="수업")
        + fx.participant(31, 3, A)
        + fx.full_set(330, 3, 31, A, when, travel=30, prepare=30)
        + wake_alarm(21, B, 5)
        + key_row(A, KEY, DEVICE)
    )


WAKE_ID, PREPARE_ID, DEPART_ID, ARRIVE_ID, OTHERS_ID = (fx.uid(n) for n in (330, 331, 332, 333, 21))


def ev(
    n: int, alarm_id: str, event_type: str, source: str = "BUTTON", minutes: float = 1, **extra: object
) -> dict[str, object]:
    return {
        "alarm_id": alarm_id,
        "client_event_id": fx.uid(500 + n),
        "event_type": event_type,
        "event_at": ago(minutes),
        "input_source": source,
        **extra,
    }


def wake_record(alarm_id: str = WAKE_ID, minutes: float = 2, reported: float | None = 3) -> dict[str, object]:
    out: dict[str, object] = {
        "alarm_id": alarm_id,
        "record_date": "2000-01-01",  # 서버가 안 쓰는 값 — 알람 기준일로 다시 계산
        "wake_confirmed_at": ago(minutes),
    }
    if reported is not None:
        out["wake_reported_at"] = ago(reported)
    return out


def events(
    name: str,
    body: object | None,
    *,
    setup: str = "",
    key: str | None = KEY,
    user: str | None = None,
    then: list | None = None,
) -> Case:
    return Case(
        f"device/기록 · {name}",
        "alarm-events-device",
        user,
        body,
        setup=events_setup() + setup,
        headers={"Authorization": f"Bearer {key}"} if key else None,
        then=then or [],
        dump=("briefing_devices", "daily_records"),
        clean=clean_volatile,
    )


def one_event() -> dict[str, object]:
    return {"events": [ev(1, WAKE_ID, "DISMISSED")]}


def today_record(confirmed: float | None, reported: float | None) -> str:
    """오늘(알람 330이 울리는 날) 이미 있는 기록"""
    value = lambda m: "null" if m is None else f"'{ago(m)}'"  # noqa: E731
    return (
        "insert into public.daily_records (record_id, user_id, record_date, wake_confirmed_at, wake_reported_at) "
        f"select '{fx.uid(700)}', user_id, (scheduled_at at time zone 'Asia/Seoul')::date, {value(confirmed)}, {value(reported)} "
        f"from public.alarms where alarm_id = '{WAKE_ID}';\n"
    )


def device_cases() -> list[Case]:
    again = ("briefing-device", "A", issue())
    all_events = {
        "events": [
            ev(1, WAKE_ID, "TRIGGERED", minutes=6),
            ev(2, WAKE_ID, "SNOOZED", minutes=5, snooze_minutes=5, sequence_no=1),
            ev(3, WAKE_ID, "DISMISSED", minutes=4),
            ev(4, PREPARE_ID, "ACKNOWLEDGED", minutes=3),
            ev(5, DEPART_ID, "ACKNOWLEDGED", minutes=2),
            ev(6, ARRIVE_ID, "ARRIVAL_CONFIRMED", minutes=1),
        ]
    }
    mixed = {
        "events": [
            ev(1, ARRIVE_ID, "DISMISSED"),
            ev(2, WAKE_ID, "WAKE_CONFIRMED"),
            ev(3, PREPARE_ID, "TRIGGERED", source="USAGE"),
            ev(4, OTHERS_ID, "DISMISSED"),
            ev(5, fx.uid(999), "DISMISSED"),
            ev(6, WAKE_ID, "DISMISSED"),
        ]
    }
    confirm = {"events": [ev(7, WAKE_ID, "WAKE_CONFIRMED", source="USAGE", minutes=2)], "wake": wake_record()}
    corrected = (
        "insert into public.alarm_events (alarm_id, user_id, event_type, event_at, input_source) values "
        f"('{WAKE_ID}', '{A}', 'WAKE_CORRECTED', '{ago(0)}', 'BUTTON');\n"
    )
    return [
        device("발급", issue()),
        Case(
            "device/로그아웃한 토큰으로 발급 → 401",
            "briefing-device",
            "D",
            issue(),
            setup=D_PROFILE,
            dump=("briefing_devices",),
            prepare=make_d_logged_out,
        ),
        device("같은 기기 다시 발급(한 줄)", issue(), then=[again]),
        device("다른 기기 두 대", issue(), then=[("briefing-device", "A", issue(DEVICE2))]),
        device("발급 뒤 폐기", issue(), then=[("briefing-device", "A", revoke())]),
        device("없는 기기 폐기", revoke()),
        device("남의 같은 기기 id를 폐기해도 남의 줄은 남음", revoke(), key_row(B, KEY, DEVICE)),
        device(
            "발급 때 내 만료된 줄을 치움",
            issue(),
            key_row(A, OLD_KEY, DEVICE2, -1) + key_row(B, KEY, DEVICE2, -1),
        ),
        device("device_id 모양이 틀림", issue("abc")),
        device("device_id가 글자가 아님", issue(3)),
        device("폐기 device_id 없음", {"action": "revoke"}),
        device("action이 다름", {"action": "renew", "device_id": DEVICE}),
        device("빈 본문 객체", {}),
        device("본문이 배열", [1]),
        device("깨진 본문", b"not json"),
        events("키 없음 → 401", one_event(), key=None),
        events("로그인 토큰으로는 안 됨 → 401", one_event(), key=None, user="A"),
        events("모르는 키 → 401", one_event(), key="bdk_" + "z" * 43),
        events("만료된 키 → 401", one_event(), setup=key_row(A, OLD_KEY, DEVICE2, -1), key=OLD_KEY),
        events("본문보다 키 확인이 먼저", b"not json", key=None),
        events("폰이 보내는 기록(출발 · 도착 원탭 반영)", all_events),
        events("허용 안 되는 조합 · 남의 알람 · 없는 알람", mixed),
        events("같은 요청을 다시 보냄", one_event(), then=[("alarm-events-device", None, one_event())]),
        events("자동 기상 확정 + 그날 기록 새로 만듦", confirm),
        events("있는 기록의 빈 칸만 채움", {"wake": wake_record()}, setup=today_record(30, None)),
        events("다 찬 기록은 그대로", {"wake": wake_record()}, setup=today_record(30, 31)),
        events("정정된 알람의 자동 확정은 거절", confirm, setup=corrected),
        events("남의 알람 기상 기록은 안 씀", {"wake": wake_record(OTHERS_ID)}),
        events("기상이 아닌 알람의 기상 기록은 안 씀", {"wake": wake_record(PREPARE_ID)}),
        events("보고 시각 없는 기상 기록", {"wake": wake_record(reported=None)}),
        events(
            "알람 창 밖의 확정은 확인한 날 기록",
            {"wake": wake_record(minutes=3 * 24 * 60, reported=None)},
        ),
        events("빈 요청 → 400", {}),
        events("빈 목록 → 400", {"events": []}),
        events("21개 → 400", {"events": [ev(n, WAKE_ID, "DISMISSED") for n in range(21)]}),
        events("필수 값 빠짐 → 400", {"events": [{"alarm_id": WAKE_ID}]}),
        events(
            "값 모양이 틀림 → 400",
            {
                "events": [
                    ev(1, "abc", "NOPE", source="X", sequence_no=0, snooze_minutes=121),
                ],
                "wake": {"alarm_id": WAKE_ID, "record_date": "11/29", "wake_confirmed_at": "어제"},
            },
        ),
        events("events가 배열이 아님 → 400", {"events": "x"}),
        events("본문이 배열 → 400", [1]),
        events("깨진 본문 → 400", b"not json"),
    ]


# ---------- notify ----------
def friend(requester: str, addressee: str, status: str = "PENDING", n: int = 800) -> str:
    now = from_now(0)  # 두 쪽이 같은 값 (표에 남는 시각도 견주므로 now()를 안 씀)
    accepted = f"'{now}'" if status == "ACCEPTED" else "null"
    return (
        "insert into public.friends (friend_id, requester_id, addressee_id, status, requested_at, accepted_at) values "
        f"('{fx.uid(n)}', '{requester}', '{addressee}', '{status}', '{now}', {accepted});\n"
    )


def notify(name: str, body: object, setup: str = "", user: str = "A", then: list | None = None) -> Case:
    return Case(f"notify/{name}", "notify", user, body, setup=setup, then=then or [], clean=clean_volatile)


def proposal_setup() -> str:
    """A가 B의 알람에 설정 권한을 갖고 방금 시각 제안을 보낸 상태"""
    when = at(1, 10)
    return (
        friend(A, B, "ACCEPTED")
        + "insert into public.sharing_permissions (owner_id, grantee_id, source_type, source_id, can_view_alarm, can_edit_alarm) values "
        f"('{B}', '{A}', 'FRIEND', '{fx.uid(800)}', true, true);\n"
        + fx.appointment(4, B, when)
        + fx.participant(41, 4, B)
        + fx.alarm(410, 41, B, "WAKE", at(1, 7, 30))
        + "insert into public.alarm_proposals (proposal_id, alarm_id, owner_id, proposer_id, from_at, to_at) values "
        f"('{fx.uid(810)}', '{fx.uid(410)}', '{B}', '{A}', '{at(1, 7, 30)}', '{at(1, 7, 10)}');\n"
    )


def notify_cases() -> list[Case]:
    to_b = {"kind": "FRIEND_REQUEST", "targetUserId": B_ID}
    asleep = wake_alarm(11, A, 5) + nudge_group(members=((52, B),))
    ping = {"kind": "WAKE_PING", "targetUserId": A_ID, "groupId": G}
    joined = {"kind": "GROUP_MEMBER_JOINED", "groupId": G}
    changed = {"kind": "GROUP_APPT_CHANGED", "groupId": G, "appointmentId": fx.uid(3)}
    group_setup = edit_group_setup() + token(B, "b1")
    return [
        notify("친구 요청", to_b, friend(A, B) + token(B, "b1")),
        notify("친구 요청 · 기기 둘", to_b, friend(A, B) + token(B, "b1") + token(B, "b2")),
        notify("친구 요청 · 받는 사람 토큰 없음", to_b, friend(A, B)),
        notify("친구 요청 · 보낸 요청이 없음 → 403", to_b, token(B, "b1")),
        notify("친구 요청 · 만료 토큰은 지움", to_b, friend(A, B) + token(B, "Gone-b") + token(B, "b2")),
        notify(
            "친구 수락",
            {"kind": "FRIEND_ACCEPTED", "targetUserId": B_ID},
            friend(B, A, "ACCEPTED") + token(B, "b1"),
        ),
        notify(
            "알람 시각 제안",
            {"kind": "ALARM_CHANGED", "targetUserId": B_ID},
            proposal_setup() + token(B, "b1"),
        ),
        notify(
            "알람 시각 제안 · 알람 id까지",
            {"kind": "ALARM_CHANGED", "targetUserId": B_ID, "alarmId": fx.uid(410)},
            proposal_setup() + token(B, "b1"),
        ),
        notify(
            "알람 시각 제안 · 다른 알람 id → 404",
            {"kind": "ALARM_CHANGED", "targetUserId": B_ID, "alarmId": fx.uid(411)},
            proposal_setup() + token(B, "b1"),
        ),
        notify(
            "알람 시각 제안 · 권한 없음 → 403",
            {"kind": "ALARM_CHANGED", "targetUserId": C_ID},
            token(C, "c1"),
        ),
        notify("깨우기", ping, asleep + token(A, "a1"), user="B", then=[("notify", "B", ping)]),
        notify(
            "깨우기 · 아직 안 울림",
            ping,
            wake_alarm(11, A, -60) + nudge_group(members=((52, B),)) + token(A, "a1"),
            user="B",
        ),
        notify("깨우기 · 토큰 없음", ping, asleep, user="B"),
        notify("깨우기 · 전송 실패면 횟수를 되돌림", ping, asleep + token(A, "Gone-a"), user="B"),
        notify("깨우기 · 모임 밖 사람 → 403", ping, asleep + token(A, "a1"), user="C"),
        notify("모임 새 멤버", joined, group_setup),
        notify("모임 약속 바뀜(조용한 푸시 같이)", changed, group_setup),
        notify("모임 알림 · 받는 사람 토큰 없음", joined, edit_group_setup()),
        notify("모임 알림 · 모임 밖 사람 → 403", joined, group_setup, user="C"),
        notify("kind 없음 → 400", {}),
        notify("모르는 kind → 400", {"kind": "NOPE", "targetUserId": B_ID}),
        notify("받는 사람 없음 → 400", {"kind": "FRIEND_REQUEST"}),
        notify("받는 사람이 null → 400", {"kind": "FRIEND_REQUEST", "targetUserId": None}),
        notify("모임 id 없음 → 400", {"kind": "GROUP_APPT_CHANGED", "targetUserId": B_ID}),
        notify(
            "값 모양이 틀림 → 400",
            {"kind": "ALARM_CHANGED", "targetUserId": "abc", "alarmId": 3, "previousAt": "어제", "newAt": 1},
        ),
        notify("본문이 배열 → 400", [1]),
        notify("깨진 본문 → 400", b"not json"),
    ]


# ---------- suggestion-apply ----------
SUGGESTION = fx.uid(200)


def series_setup(
    *,
    prepare_source: str = "AUTO",
    wake_source: str = "AUTO",
    status: str = "PENDING",
    kind: str = "PREPARE_ADVANCE",
) -> str:
    """A의 반복 일정 네 회차(지난 것 101 · 내일 102 = 제안 대상 · 103 · 이번만 지운 104)와 대기 중 '10분 앞당김' 제안"""
    out = ""
    for i, days in enumerate((-6, 1, 8, 15)):
        appt, part, base = 101 + i, 111 + i, 1010 + i * 10
        when = at(days, 10)
        out += fx.appointment(
            appt, A, when, rule="FREQ=WEEKLY", series=100, exception="CANCELED" if i == 3 else None
        ) + fx.participant(part, appt, A)
        wake = fx.minus(when, 10 + 40 + 60)
        prep = fx.minus(when, 10 + 40 + 40)
        out += fx.alarm(base, part, A, "WAKE", wake, time_source=wake_source if i == 1 else "AUTO")
        out += fx.alarm(base + 1, part, A, "PREPARE", prep, time_source=prepare_source if i == 1 else "AUTO")
        out += fx.alarm(base + 2, part, A, "DEPARTURE", fx.minus(when, 50))
        out += fx.alarm(base + 3, part, A, "ARRIVE", fx.minus(when, 10))
    return out + suggestion(1021, status=status, kind=kind)


def suggestion(
    alarm_n: int, *, status: str = "PENDING", kind: str = "PREPARE_ADVANCE", current: str = "0"
) -> str:
    done = status in ("APPLIED", "EDITED")
    result = "'10'" if done else "null"
    responded = "now()" if status != "PENDING" else "null"
    return (
        "insert into public.alarm_suggestions (suggestion_id, user_id, target_alarm_id, suggestion_type, current_value, suggested_value, result_value, status, responded_at) values "
        f"('{SUGGESTION}', '{A}', '{fx.uid(alarm_n)}', '{kind}', '{current}', '10', {result}, '{status}', {responded});\n"
    )


def single_setup(wake_minutes: int, prepare_minutes: int, depart_minutes: int) -> str:
    """반복 아닌 일정 — 알람을 지금 기준 분으로 놓음 (지난 알람 · 옮기면 지금보다 앞이 되는 알람 시험)"""
    return (
        fx.appointment(105, A, from_now(depart_minutes + 50))
        + fx.participant(115, 105, A)
        + fx.alarm(1050, 115, A, "WAKE", from_now(wake_minutes))
        + fx.alarm(1051, 115, A, "PREPARE", from_now(prepare_minutes))
        + fx.alarm(1052, 115, A, "DEPARTURE", from_now(depart_minutes))
        + suggestion(1051)
    )


def ask(action: str = "APPLY", **extra: object) -> dict[str, object]:
    return {"suggestion_id": SUGGESTION, "action": action, **extra}


def apply(name: str, body: object, setup: str, user: str = "A", then: list | None = None) -> Case:
    return Case(
        f"apply/{name}", "suggestion-apply", user, body, setup=setup, then=then or [], clean=clean_volatile
    )


def apply_cases() -> list[Case]:
    back = ("suggestion-apply", "A", ask("REVERT"))
    base = series_setup
    return [
        apply("적용(이번 · 이후 회차, 지운 회차 빼고)", ask(), base()),
        apply("고쳐 적용 25분(준비 전 활동 넘으면 기상도)", ask("EDIT", minutes=25), base()),
        apply("고쳐 적용 0분", ask("EDIT", minutes=0), base()),
        apply("고쳐 적용 120분", ask("EDIT", minutes=120), base()),
        apply("무시", ask("IGNORE"), base()),
        apply("적용 뒤 되돌리기", ask(), base(), then=[back]),
        apply("고쳐 적용 뒤 되돌리기", ask("EDIT", minutes=25), base(), then=[back]),
        apply("두 번 적용 → 409", ask(), base(), then=[("suggestion-apply", "A", ask())]),
        apply("대기 중 되돌리기 → 409", ask("REVERT"), base()),
        apply("무시한 제안 적용 → 409", ask(), base(status="IGNORED")),
        apply("남의 제안 → 404", ask(), base(), user="B"),
        apply("없는 제안 → 404", {"suggestion_id": fx.uid(299), "action": "APPLY"}, base()),
        apply("다른 종류 제안 → 422", ask(), base(kind="SOUND")),
        apply("직접 고친 준비 알람은 그대로", ask(), base(prepare_source="MANUAL")),
        apply("직접 고친 기상보다 앞서지 않음", ask("EDIT", minutes=40), base(wake_source="MANUAL")),
        apply("반복 아닌 일정", ask(), single_setup(120, 140, 180)),
        apply("지난 기상은 두고 남은 준비만", ask(), single_setup(-10, 30, 90)),
        apply("옮기면 지금보다 앞이면 알람은 그대로(당김만 저장)", ask(), single_setup(-30, 5, 45)),
        apply("빈 본문 → 400", {}, base()),
        apply("action이 다름 → 400", {"suggestion_id": SUGGESTION, "action": "GO"}, base()),
        apply("고쳐 적용에 분이 없음 → 400", ask("EDIT"), base()),
        apply("분이 121 → 400", ask("APPLY", minutes=121), base()),
        apply("분이 소수 → 400", ask("EDIT", minutes=1.5), base()),
        apply("깨진 본문 → 400", b"not json", base()),
    ]
