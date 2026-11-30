"""원본: 본 레포 supabase/functions/_shared/ai/turn.ts — voice-turn 한 턴.

DB 읽기 · 쓰기와 모델 호출을 묶고, 계산은 모두 순수 함수(turn_core · guards · view)가 함.

요청 세 가지:
  text        사용자 말 — 기본(절약): T2F(빠른 추출) → apply_fast → 분기. 인사 · 작별 같은 짧은 말은 T2F를 건너뜀(extract_needed)
                앱 일(카드 계산 · 기록 정정) 있음 → next = APP_TASKS, reply 없음 (T1 0번)      앱 일 없음 → T1 한 번 → 가드
              parallelPreview(AI_PARALLEL_PREVIEW=1)면 T2F ∥ T1 미리 동시 — 빠르지만 처리 결과가 있으면 미리 부른 T1이 버려짐
              사용량 관문(deps quota): 말을 쌓기 전에 여유를 봄 — 하루 한도면 "오늘은 여기까지" 템플릿, 1분 한도 · 동시 요청이면 LLM_UNAVAILABLE
              음성 차례(spoken_reply, Gemini Live): 말 + Live 답을 같은 대화에 쌓고 T2F만 — 일정이면 같은 카드 흐름, 아니면 T1 0번
  results     앱이 계산한 카드 상태 · 정정 결과 — apply_task_results → T1 → 가드
  card_action 카드 [저장] · [저장 안 함] — apply_card_action. SAVED 뒤 T1 한 번, REJECTED는 상태만(reply None)
동시 요청 · 재시도: server_state.rev 비교(CONFLICT), client_turn_id가 이미 있으면 저장한 답 그대로 / 답이 아직 없던 요청이면 T1만 다시.
시간: 서버 전체 30초 마감(TURN_DEADLINE_MS — 요청 마감도 같음, core/safety/config.py). 모델 시도 시간 · 다시 하기 · 대체 모델은
LLM 관문(app/ai)의 설계 값(T1 · T2F 시도 8초 · 한 호출 15초)이라 Edge(T2F 15초 · T1 20초)와 다름.
T2F가 못 오면 그 턴은 "처리 결과 없음" — 단, 일정일 수도 있는 글이면 말을 쌓지 않고 LLM_UNAVAILABLE(details.extract_failed).
모델 호출마다 ai_calls 한 줄(서버 키). 호출은 deps llm(서버 LLM 관문 — 키가 없으면 NOT_CONFIGURED)만 통함.

deps = {userId, userDb, service, llm(LlmGateway), quota?(QuotaGate), ioUserIds?, parallelPreview?, now?() → datetime, clock?() → ms}
"""

import asyncio
import copy
import logging
import re
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from app.ai.gateway import STRAY_FLAG, to_http_error
from app.ai.llm_types import FAIL_MESSAGES, LlmResult
from app.core.errors import AppError
from app.core.read import js_trim
from app.shared import js

from .context import read_joined_groups, seoul_iso
from .guards import apply_guards, events_for_view, fallback_reply, safety_info_from
from .ko import _PICTOGRAPHIC, is_question, seoul_local, split_sentences
from .opening import LIMIT_AI_DAY_TEXT, LIMIT_DAY_TEXT, LIMIT_TURN_TEXT, MAX_USER_TURNS
from .session import (
    calls_cap_reached,
    count_calls_since,
    count_sessions_since,
    limits_of,
    load_session,
    record_calls,
    record_question,
    save_session,
)
from .turn_core import (
    apply_card_action,
    apply_fast,
    apply_task_results,
    asks_wake,
    date_ko,
    day_start_iso,
    event_at,
    item_key,
    life_date,
    need_kinds,
    place_say_of,
    prep_asked,
    server_ask_of,
    wake_ask_of,
)
from .view import context_vars, view_transcript
from .voice_commit import call_io, save_todos
from .voice_requests import read_turn_request
from .voice_state import (
    ctx_of,
    public_card,
    public_fix,
    to_turn_state,
    turns_of,
    with_schedule,
    with_turn_state,
)

log = logging.getLogger("respec.talk")

# 서버 전체 마감(ms) · 다시 부르기에 필요한 남은 시간 (설계 메모 6 · 11절)
TURN_DEADLINE_MS = 30_000  # 앱 TURN_TIMEOUT_MS 40초 안
REGEN_MIN_REMAINING_MS = 7_000

# ai_calls.flags에 남기는 서버 관문 표시 — 가드 표시로 바꿔 쓸 때도 남김 (Edge는 외국 글자 표시만)
_SERVER_FLAGS = ("hedge", "hedge_win", "fallback", "price_unknown")

_UNDEF: Any = object()  # JS undefined (칸이 없음 ≠ null)

LimitsFor = Callable[..., Awaitable[dict]]


# ───────── 한 요청의 작업대 ─────────


class Run:
    def __init__(self, deps: dict) -> None:
        self.deps = deps
        now = deps.get("now")
        self.now = now() if now is not None else datetime.now(UTC)
        self.now_iso = seoul_iso(self.now)
        self.logs: list[dict] = []
        self._clock: Callable[[], float] = deps.get("clock") or (lambda: time.monotonic() * 1000)
        self._t0 = self._clock()

    def remaining(self) -> float:
        return TURN_DEADLINE_MS - (self._clock() - self._t0)

    async def call(self, point: str, variables: dict) -> LlmResult:
        """모델 한 번 — 실패해도 던지지 않는 값. 호출 기록(ai_calls)을 모아 둠.
        시도 · 마감 시간은 관문이 요청 마감(30초) 안에서 정함"""
        result = await self.deps["llm"].call_point(
            point,
            variables,
            user_id=self.deps["userId"],
            gate=self.deps.get("quota"),
            record_call=False,
        )
        self.logs.append({"call": result.call, "io": call_io(self.deps, result)})
        return result

    def flag(self, result: LlmResult, flags: list[str]) -> None:
        """이 호출 기록에 규칙 걸림(flags)을 적음"""
        entry = next((x for x in self.logs if x["call"] is result.call), None)
        # 가드 표시는 바꿔 쓰되(다시 검사하면 새 결과), 호출 관문이 붙인 외국 글자 표시(stray_script · _fixed)는 남김
        if entry is not None:
            call = entry["call"]
            kept = [f for f in call.flags if f.startswith(STRAY_FLAG) or f in _SERVER_FLAGS]
            call.flags = [*kept, *flags]


def _empty_event(after_turn: int) -> dict:
    return {
        "after_turn": after_turn,
        "applied": [],
        "pending": [],
        "rejected": [],
        "clarify": [],
        "alarms": [],
    }


def _accepted(res: dict) -> dict:
    """순수 함수가 앱이 보낸 값이 이상하다고 {ok: False, reason}을 돌려주면 VALIDATION_FAILED로.
    진입점(voice_requests)이 먼저 모양을 검사해 보통 여기까지 안 옴"""
    if res.get("ok") is False:
        raise AppError(
            "VALIDATION_FAILED",
            "앱이 보낸 값을 쓸 수 없어요",
            {"issues": [{"path": "body", "message": res.get("reason")}]},
        )
    return res


# ───────── 화면 만들기 ─────────

# T1 · T2F에 보내는 대화 줄 수 (사용자 · AI 줄 합). 앞 대화의 일정 · 카드 · 처리 결과는 서버 상태로 따로 들어가므로 빠지지 않음.
# 끝 정리(T2)는 대화 전체를 봄
TRANSCRIPT_RECENT_LINES = 40


def _screen_fast(st: dict, now_iso: str, stored: list[dict]) -> dict:
    # 기본 화면: 확인할 기록 줄 없음 · 24시간 · "서버 처리 결과 없음" (06-서버지침.md 37번)
    ctx = with_schedule(ctx_of(st, now_iso, []), st["core"])  # 대화 중 저장 · 변경한 일정까지
    return {
        **context_vars(ctx),
        "transcript": view_transcript(
            turns_of(stored), {"userName": ctx["user"]["name"], "recent": TRANSCRIPT_RECENT_LINES}
        ),
    }


def _screen_t1(st: dict, ts: dict, now_iso: str, stored: list[dict], events: list[dict]) -> dict:
    # T1 화면: 확인할 기록 줄 + 시각을 말로 + 서버 처리 결과. 화면의 일정 · 알람은 이번 처리까지 반영한 상태(ts)
    #   돌려주는 ctx(가드용)는 대화 시작 값 그대로 — 가드 · 알람 목록이 'ctx = 앞 상태'로 새 알람 · 바뀐 강도를 가름
    ctx = ctx_of(st, now_iso, events)
    screen = with_schedule(ctx, ts)
    return {
        "ctx": ctx,
        "vars": {
            **context_vars(screen, {"confirmFacts": st["confirm"], "spokenTimes": True}),
            "transcript": view_transcript(
                turns_of(stored), {"userName": ctx["user"]["name"], "recent": TRANSCRIPT_RECENT_LINES}
            ),
        },
    }


# ───────── T1 답 + 가드 ─────────

_PLACE_GUIDE = re.compile(f"장소[{js.JS_WS}]*고르기")
_NO_GROUP = re.compile("그룹을 찾을 수 없")


async def _t1_reply(
    run: Run,
    st: dict,
    ts: dict,
    stored: list[dict],
    j: int,
    trigger: str,
    preview: LlmResult | None,
) -> dict:
    """{ok: True, line(n · at 뺀 AI 줄)} · {ok: False, fail}"""
    visible = events_for_view(ts["events"], ts)
    screen = _screen_t1(st, ts, run.now_iso, stored, visible)
    ctx, variables = screen["ctx"], screen["vars"]
    turns = turns_of(stored)
    card_summaries = [
        *[p["summary"] for e in ts["events"] for p in e["pending"]],
        *[c["summary"] for c in ts["cards"]],
    ]

    def view(retried: bool) -> dict:
        return {
            "ctx": ctx,
            "eventsVisible": visible,
            "numberEvents": ts["events"],
            "turnsBefore": turns,
            "safety": safety_info_from(ts["events"], j),
            "cardSummaries": card_summaries,
            "retried": retried,
        }

    def reply_of(res: LlmResult) -> dict:
        return {"reply": res.data["reply"], "acts": res.data["acts"], "end": res.data["end"]}

    res = preview if preview is not None and preview.ok else await run.call("T1", variables)
    if not res.ok:
        return {"ok": False, "fail": res}
    g = apply_guards(reply_of(res), view(False))
    source = "t1"
    redone = g["redo"]
    if g["redo"]:
        # 다시 부르기는 턴당 1번, 마감까지 7초 넘게 남았을 때만. 다시 못 부르면(또는 실패) 첫 답에서 문장을 지우거나 템플릿으로
        run.flag(res, g["flags"])
        if run.remaining() > REGEN_MIN_REMAINING_MS:
            again = await run.call("T1", variables)
            if again.ok:
                res = again
                source = "t1_regen"
        else:
            source = "t1_regen"
        if res.ok:
            g = apply_guards(reply_of(res), view(True))
    if "template" in g["actions"]:
        source = "fallback"
    run.flag(res, g["flags"])
    # 나가기 전 할 일의 기상 확인 — 답이 오기 전엔 카드를 저장할 수 없어 다른 물음보다 먼저. T1이 이 시각을 묻지 않았으면
    # 물음을 서버 문장으로 바꿈 (위기 턴은 제외)
    wake = None if view(False)["safety"]["latestUser"] else wake_ask_of(ts, j)
    if wake is not None and not asks_wake(g["reply"], wake["spoken"]):
        kept = [s for s in split_sentences(g["reply"]) if not is_question(s)]
        g = {
            **g,
            "reply": " ".join([*kept, wake["sentence"]]),
            "acts": [{"type": "CLARIFY", "ref": None}],
            "end": False,
            "actions": [*g["actions"], "ask_wake"],
        }
    # 장소를 못 정한 카드 — T1의 [장소 고르기] 안내 문장을 이유가 든 서버 문장으로 바꿈. T1이 안내를 안 했어도 다른 물음이 없으면 덧붙임
    place = place_say_of(ts, j) if wake is None and not view(False)["safety"]["latestUser"] else None
    if place is not None:
        sents = split_sentences(g["reply"])
        rest = [s for s in sents if not _PLACE_GUIDE.search(s)]
        if len(rest) != len(sents) or not any(is_question(s) for s in sents):
            kept = [] if "template" in g["actions"] else [x for x in rest if x != fallback_reply([])]
            g = {
                **g,
                "reply": " ".join([*kept, place]),
                "end": False,
                "actions": [*g["actions"], "ask_place"],
            }
    # 서버가 물어야 할 것(부족한 날짜 · 시각 · 이름, 그룹 선택)이 남았는데 답에 물음이 없음 → 서버 문장으로 물음
    say = server_ask_of(ts, j) if wake is None and not view(False)["safety"]["latestUser"] else None
    if say is not None and not any(is_question(s) for s in split_sentences(g["reply"])):
        kept = (
            []
            if "template" in g["actions"]
            else [
                x
                for x in split_sentences(g["reply"])
                # 같은 "그룹을 찾을 수 없음" 안내를 T1과 서버 문장으로 연달아 말하지 않음
                if x != fallback_reply([]) and not ("그룹을 찾을 수 없어요" in say and _NO_GROUP.search(x))
            ]
        )
        g = {
            **g,
            "reply": " ".join([*kept, say]),
            "acts": [{"type": "CLARIFY", "ref": None}],
            "end": False,
            "actions": [*g["actions"], "ask_server"],
        }
    # 일정을 바꿔 달라는데 이미 그 값 — 바꿨다는 말 대신 지금 설정을 서버 문장으로 (그 말에 대한 답에서만).
    #   같은 말 뒤에 다른 처리 결과가 붙었으면 T1 답을 지우지 않고 앞에 붙임
    evj = event_at(ts["events"], j)
    note: Any = _UNDEF
    if trigger == "text" and not view(False)["safety"]["latestUser"] and evj is not None:
        note = evj.get("note", _UNDEF)
    if note is not _UNDEF:
        rest = (
            [x for x in split_sentences(g["reply"]) if x != fallback_reply([])]
            if len(need_kinds(evj)) > 0
            else []
        )
        g = {
            **g,
            "reply": " ".join(["" if note is None else note, *rest]),
            **({"acts": [], "end": False} if len(rest) == 0 else {}),
            "actions": [*g["actions"], "server_note"],
        }
    guard = ["regen", *g["actions"]] if redone and "regen" not in g["actions"] else g["actions"]
    return {
        "ok": True,
        "line": {
            "role": "ai",
            "after_turn": j,
            "source": source,
            "trigger": trigger,
            "text": g["reply"],
            "acts": g["acts"],
            "end": g["end"],
            "flags": g["flags"],
            "guard": guard,
        },
    }


# ───────── 응답 만들기 ─────────


def _out_of(st: dict, line: dict | None, fixes: list[dict], limits: dict, tasks: bool) -> dict:
    reply = None
    if line is not None:
        acts, end = line.get("acts"), line.get("end")
        reply = {
            "text": line.get("text"),
            "acts": [] if acts is None else acts,
            "end": False if end is None else end,
        }
    return {
        "rev": st["rev"],
        "turn_seq": st["counts"]["user_turns"],
        "next": "APP_TASKS" if tasks else "USER",
        "reply": reply,
        "cards": [public_card(c, st["refs"]) for c in st["cards"]],
        "fixes": [public_fix(f, st["refs"]) for f in fixes],
        "limits": limits,
    }


def _unavailable(fail: LlmResult, details: dict) -> AppError:
    if fail.code == "NOT_CONFIGURED":
        return AppError("NOT_CONFIGURED", fail.message, details)
    base = to_http_error(fail)  # 공급자 원문은 서버 로그에만 (코드 · 요청 번호만 응답에)
    return AppError("LLM_UNAVAILABLE", base.message, {**base.details, **details})


# ───────── 한 요청의 결말 ─────────
# o (Outcome) = {ts, stored(이번 요청에서 늘린 줄까지, AI 답 전), userTurns, j(이 요청이 답하는 사용자 말 번호),
#   trigger(text · results · card:c1), fixes(앱이 해야 할 정정), needReply, preview, owed?}


def _session_deps(deps: dict) -> dict:
    return {"userId": deps["userId"], "userDb": deps["userDb"], "service": deps["service"]}


async def _conclude(run: Run, row: dict, st: dict, o: dict, ctid: str, limits_for: LimitsFor) -> dict:
    session_deps = _session_deps(run.deps)
    nxt = with_turn_state(st, o["ts"], ctid)
    nxt["counts"]["user_turns"] = o["userTurns"]
    nxt["rev"] = st["rev"] + 1

    line: dict | None = None
    failure: LlmResult | None = None
    stored = o["stored"]
    if o["needReply"]:
        r = await _t1_reply(run, st, o["ts"], stored, o["j"], o["trigger"], o["preview"])
        if r["ok"]:
            line = {"n": len(stored), "at": run.now_iso, **r["line"]}
        else:
            failure = r["fail"]
    nxt["counts"]["llm_calls"] += len(run.logs)
    turns = stored if line is None else [*stored, line]
    if line is not None:
        nxt["replies"][ctid] = line["n"]
        nxt["owed"] = None
        question = nxt.get("question")
        if (
            question is not None
            and question.get("asked_at", _UNDEF) is None
            and any(a.get("type") == "SERVER_Q" for a in line.get("acts") or [])
        ):
            question["asked_at"] = run.now_iso
    elif failure is not None:
        nxt["owed"] = {"client_turn_id": ctid, "after_turn": o["j"], "trigger": o["trigger"]}
    elif o["ts"]["awaiting"] is None:
        nxt["replies"][ctid] = None  # 답 없이 처리를 마친 요청(카드 거절 · 바뀐 것 없는 results)
        nxt["owed"] = None

    # 호출 기록 먼저 — 아래 저장이 CONFLICT여도 쓴 호출은 남음
    await record_calls(session_deps, row["session_id"], run.logs, run.now_iso)
    await save_session(session_deps, row["session_id"], st["rev"], {"turns": turns, "state": nxt})
    question = nxt.get("question")
    before = st.get("question")
    if (
        line is not None
        and question is not None
        and question.get("asked_at") == run.now_iso
        and before is not None
        and before.get("asked_at", _UNDEF) is None
    ):
        try:
            await record_question(
                session_deps,
                {
                    "sessionId": row["session_id"],
                    "kind": question["kind"],
                    "subjectKey": question["subject_key"],
                    "askedAt": run.now_iso,
                },
            )
        except Exception as exc:  # noqa: BLE001 — 답은 이미 나갔음, 예산 셈에서만 빠짐
            log.error("[user_questions] 기록 실패: %s", type(exc).__name__)

    limits = await limits_for(nxt)
    waiting = o["ts"]["awaiting"] is not None
    out = _out_of(nxt, line, o["fixes"] if waiting else [], limits, waiting)
    if failure is not None:
        raise _unavailable(
            failure,
            {
                "cards": out["cards"],
                "fixes": [public_fix(f, nxt["refs"]) for f in o["fixes"]],
                "rev": nxt["rev"],
                "turn_seq": nxt["counts"]["user_turns"],
                "limits": limits,
            },
        )
    return out


# ───────── 요청 처리 ─────────


async def handle_voice_turn(deps: dict, body: Any) -> dict:
    req = read_turn_request(body)
    run = Run(deps)
    session_deps = _session_deps(deps)
    row = await load_session(session_deps, req["session_id"])
    st = row["server_state"]
    ctid = req["client_turn_id"]
    day_start = day_start_iso(life_date(run.now_iso))  # 하루 상한 = 기준일 새벽 4시부터

    async def limits_for(s: dict, reached: str | None = None) -> dict:
        return limits_of(s, await count_sessions_since(session_deps, day_start), reached)

    # 1) 같은 요청이 다시 옴 — 저장한 답을 그대로 (rev는 안 봄: 첫 시도가 이미 rev를 올렸을 수 있음)
    if ctid in st["replies"]:
        n = st["replies"][ctid]
        line = row["turns"][n] if n is not None and 0 <= n < len(row["turns"]) else None
        return _out_of(st, line, [], await limits_for(st), False)
    if req["kind"] == "text" and st["awaiting"] is not None and st["awaiting"].get("client_turn_id") == ctid:
        ts = to_turn_state(st)
        sent = [f for f in ts["fixes"] if f.get("status") == "SENT"]
        return _out_of(st, None, sent, await limits_for(st), True)
    owed = st["owed"] if st.get("owed") is not None and st["owed"].get("client_turn_id") == ctid else None
    if owed is None and req["rev"] != st["rev"]:
        raise AppError("CONFLICT", "대화가 다른 곳에서 바뀌었어요. 다시 불러와 주세요")
    if st.get("ended") and req["kind"] != "card":
        raise AppError("CONFLICT", "이미 끝난 대화예요")

    # 2) 답이 밀린 요청(상태는 저장했는데 T1이 실패했음) — T1만 다시
    if owed is not None:
        ts = to_turn_state(st)
        outcome = {
            "ts": ts,
            "stored": row["turns"],
            "userTurns": st["counts"]["user_turns"],
            "j": owed["after_turn"],
            "trigger": owed["trigger"],
            "fixes": [],
            "needReply": not st.get("ended") or not owed["trigger"].startswith("card:"),
            "preview": None,
            "owed": True,
        }
        return await _conclude(run, row, st, outcome, ctid, limits_for)

    if req["kind"] == "text":
        return await _handle_text(run, row, st, req, limits_for)
    if req["kind"] == "results":
        return await _handle_results(run, row, st, req["results"], ctid, limits_for)
    return await _handle_card(run, row, st, req["card_action"], ctid, limits_for)


# 추출(T2F)이 필요 없는 말 — 인사 · 고마움 · 작별만 (정확히 같을 때). "응 · 네 · 그래"는 확인 질문의 답일 수 있어 T2F가 봐야 함
SMALL_TALK = {
    "안녕",
    "하이",
    "ㅎㅇ",
    "고마워",
    "고마워요",
    "감사해",
    "감사해요",
    "감사합니다",
    "잘자",
    "잘자요",
    "잘게",
    "잘게요",
    "굿나잇",
    "굿밤",
    "ㅂㅂ",
    "바이",
    "바이바이",
}
_SEPARATORS = re.compile(f"[{js.JS_WS}.,!?~…ㅎㅋ^]+")
_PICTO = re.compile(f"[{_PICTOGRAPHIC}]")


def extract_needed(text: str, _st: dict | None = None) -> bool:
    """이 말에 추출(T2F)을 불러야 하는지 — 공백 · 문장부호 · ㅎㅋ · 이모지를 걷어 낸 뒤 SMALL_TALK와 같으면 False"""
    core = _PICTO.sub("", _SEPARATORS.sub("", text))
    return core not in SMALL_TALK


_S = f"[{js.JS_WS}]"
# 일정일 수도 있는 말 — 앱 mobile/src/features/voice/liveChat.ts SCHEDULE_HINT와 같은 글 (고치면 둘 다). 추출 실패를 실패로 알릴지만 정함
SCHEDULE_HINT = re.compile(
    rf"내일|모레|글피|이번{_S}*주|다음{_S}*주|주말|[월화수목금토일]요일|[0-9]+{_S}*(?:시|분|일|월)"
    rf"|(?:한|두|세|네|다섯|여섯|일곱|여덟|아홉|열|열한|열두){_S}*시"
    r"|오전|오후|약속|일정|수업|강의|시험|회의|미팅|발표|면접|예약|알람|깨워|출발|모임|만나기로|만날|산책|병원|마감|챙겨|챙길|가져가|준비물|장소|위치|어디서"
    rf"|tomorrow|tonight|next{_S}+week|this{_S}+week|monday|tuesday|wednesday|thursday|friday|saturday|sunday"
    rf"|[0-9]{{1,2}}(?::[0-9]{{2}})?{_S}*(?:am|pm)(?a:\b)|[0-9]{{1,2}}:[0-9]{{2}}"
    r"|meeting|class|exam|appointment|schedule|remind|bring",
    re.IGNORECASE,
)


def might_be_schedule(text: str) -> bool:
    return SCHEDULE_HINT.search(text) is not None


async def _none() -> None:
    return None


async def _handle_text(run: Run, row: dict, st: dict, req: dict, limits_for: LimitsFor) -> dict:
    deps = run.deps
    session_deps = _session_deps(deps)
    if deps.get("llm") is None or deps["llm"].client is None:
        # 말을 쌓지 않고 거절 — 키가 생긴 뒤 같은 요청을 다시 보내면 됨
        raise AppError("NOT_CONFIGURED", "AI가 아직 준비되지 않았어요")
    # 상한: 대화당 사용자 말 100(TURN) · 하루 AI 호출 300(DAY) — LLM을 안 부르고 템플릿 한 줄(저장도 안 함)
    day_start = day_start_iso(life_date(run.now_iso))
    if st["counts"]["user_turns"] >= MAX_USER_TURNS:
        capped: str | None = "TURN"
    else:
        capped = "DAY" if calls_cap_reached(await count_calls_since(session_deps, day_start)) else None
    if capped is not None:
        text = LIMIT_TURN_TEXT if capped == "TURN" else LIMIT_DAY_TEXT
        line = {
            "n": len(row["turns"]),
            "role": "ai",
            "text": text,
            "at": run.now_iso,
            "acts": [],
            "end": False,
        }
        return _out_of(st, line, [], await limits_for(st, capped), False)

    j = st["counts"]["user_turns"] + 1
    user_line = {
        "n": len(row["turns"]),
        "role": "user",
        "text": req["text"],
        "at": run.now_iso,
        "client_turn_id": req["client_turn_id"],
    }
    stored = [*row["turns"], user_line]
    ts0 = to_turn_state(st)
    ctx = ctx_of(st, run.now_iso, [])
    voice = "spoken_reply" in req
    extract = extract_needed(req["text"], st)
    # 가입 그룹은 말마다 새로 — 대화 시작 때 저장한 목록이 오래됐거나 예전 대화를 이어 써도 지금 JOINED 그룹으로 후보를 찾음.
    #   못 읽으면 저장된 목록 그대로
    if extract:
        try:
            ctx["groups"] = await read_joined_groups(deps["userDb"], deps["userId"])
            # 이 턴의 추출(T2F) · 안내(T1) · 저장된 세션 모두 같은 최신 목록을 봄
            st["ctx"]["groups"] = copy.deepcopy(ctx["groups"])
        except Exception:  # noqa: BLE001 — 저장된 목록 그대로
            pass
    blocked = False  # 음성 차례인데 사용량 관문에 막혀 추출을 건너뜀 — 위험 판단 '모름'
    parallel = extract and not voice and deps.get("parallelPreview") is True

    # 사용량 관문 — 이 턴에 필요한 호출 수만큼 여유가 있는지 말을 쌓기 전에 봄
    quota = deps.get("quota")
    if quota is not None and (extract or not voice):
        v = await quota.check(1 if voice else 2 if extract else 1)
        if not v["ok"] and voice:
            extract = False
            blocked = True
        elif not v["ok"] and v["scope"] == "RPD":
            line = {
                "n": len(row["turns"]),
                "role": "ai",
                "text": LIMIT_AI_DAY_TEXT,
                "at": run.now_iso,
                "acts": [],
                "end": False,
            }
            return _out_of(st, line, [], await limits_for(st, "DAY"), False)
        elif not v["ok"]:
            raise AppError(
                "LLM_UNAVAILABLE",
                FAIL_MESSAGES["RATE_LIMITED"],
                {"code": "RATE_LIMITED", "scope": v["scope"], "retry_after_s": v["retryAfterS"]},
            )

    # 기본: T2F 먼저, 처리 결과를 본 뒤 T1 한 번. parallel이면 T2F ∥ T1 미리 (T1 미리 화면 = "사용자 말 j 뒤: 바뀐 것 없음")
    preview_events = [*events_for_view(ts0["events"], ts0), _empty_event(j)]
    fast_call = run.call("T2F", _screen_fast(st, run.now_iso, stored)) if extract else _none()
    preview_call = (
        run.call("T1", _screen_t1(st, ts0, run.now_iso, stored, preview_events)["vars"])
        if parallel
        else _none()
    )
    fast_res, preview = await asyncio.gather(fast_call, preview_call)

    # 일정일 수도 있는 글의 추출 실패 — T1로 넘기면 일정이 조용히 사라짐(11/12 사고).
    #   말을 저장하지 않고(rev 그대로) 실패로 돌려줌 → 앱 [다시 시도]가 같은 요청을 보내 추출부터 다시
    if fast_res is not None and not fast_res.ok and not voice and might_be_schedule(req["text"]):
        await record_calls(session_deps, row["session_id"], run.logs, run.now_iso)
        cards = [public_card(c, st["refs"]) for c in st["cards"]]
        raise _unavailable(
            fast_res,
            {
                "extract_failed": True,
                "cards": cards,
                "fixes": [],
                "rev": st["rev"],
                "turn_seq": st["counts"]["user_turns"],
                "limits": await limits_for(st),
            },
        )

    ts = ts0
    tasks = False
    fixes: list[dict] = []
    if fast_res is None and not blocked:
        # 추출을 건너뜀(인사 · 작별) — 바뀐 것 없음. 정해진 말만 건너뛰므로 risk_unknown은 안 붙임
        ts = copy.deepcopy(ts0)
        ts["events"] = [*[e for e in ts["events"] if e["after_turn"] != j], _empty_event(j)]
    elif fast_res is not None and fast_res.ok:
        data = fast_res.data
        # 청하지 않은 준비시간 변경은 카드로 만들지 않음
        fast = (
            data
            if data.get("prep_adjustment", _UNDEF) is None or prep_asked(stored)
            else {**data, "prep_adjustment": None}
        )
        fr = apply_fast(ts0, fast, ctx, j, req["text"])  # 이번 말 — 고칠 대상 찾기 · 바로잡기
        ts = fr["state"]
        tasks = fr["tasks"]
        fixes = fr["fixes"]
        items = fast.get("items")
        await _save_items(run, row["session_id"], ts, [] if items is None else items, j)
    else:
        # T2F가 시간 안에 못 오거나 실패 — 그 턴은 처리 결과 없음. 위험 판단도 '모름' — 가드가 모델이 낸 109를 지우지 않게 표시
        ts = copy.deepcopy(ts0)
        ts["events"] = [
            *[e for e in ts["events"] if e["after_turn"] != j],
            {**_empty_event(j), "risk_unknown": True},
        ]
    no_need = len(need_kinds(event_at(ts["events"], j))) == 0
    # 음성 차례: Live가 소리로 한 답을 AI 줄로 남김 — 글 답(T1)은 안 만듦. 날짜 · 시각 · 이름을 몰라 되물을 것은 ask로 앱에 돌려줌
    spoken = js_trim(req["spoken_reply"]) if req.get("spoken_reply") is not None else None
    said = (
        [
            *stored,
            {
                "n": len(stored),
                "role": "ai",
                "text": spoken,
                "at": run.now_iso,
                "after_turn": j,
                "source": "live",
                "trigger": "text",
            },
        ]
        if voice and spoken
        else stored
    )
    # 추출을 못 함 — 앱이 일정일 수도 있는 말이면 "일정을 확인하지 못했어요"를 띄움
    notice = (
        "RATE_LIMITED" if blocked else "EXTRACT_FAILED" if fast_res is not None and not fast_res.ok else None
    )
    outcome = {
        "ts": ts,
        "stored": said,
        "userTurns": j,
        "j": j,
        "trigger": "text",
        "fixes": fixes,
        "needReply": not tasks and not voice,
        "preview": None if tasks or voice else preview if no_need else None,
    }
    out = await _conclude(run, row, st, outcome, req["client_turn_id"], limits_for)
    evj = event_at(ts["events"], j)
    # 서버가 만든 문구(되물을 것 · 이미 그 값인 일정의 지금 설정) — 모델 원문 아님
    ask: list[str] = []
    if voice and not tasks and evj is not None:
        ask = [*(evj.get("clarify") or []), *([evj["note"]] if evj.get("note") else [])]
    return {**out, **({"notice": notice} if notice else {}), **({"ask": ask} if ask else {})}


async def _save_items(run: Run, session_id: str, ts: dict, items: list[dict], j: int) -> None:
    """준비물(T2F items) — 대화 끝 정리를 기다리지 않고 todos(ITEM)에 바로 넣음. 날짜를 모르면 되물을 것, 지난 날짜는 건너뜀.
    T2F는 대화 전체의 현재 상태를 내므로 seen으로 한 번만. 저장 실패는 대화를 막지 않음 (끝 정리 T2가 다시 넣음)"""
    ev = event_at(ts["events"], j)
    if ev is None:
        return
    today = seoul_local(run.now_iso)["date"]
    fresh: list[dict] = []
    for it in items:
        title = js_trim(it["title"])
        date = None if it.get("date") == "" else it.get("date")
        if title == "" or (date is not None and date < today):
            continue
        key = f"item:{item_key(title)}"
        mark = "?" if date is None else date
        if ts["seen"].get(key, _UNDEF) == mark:
            continue
        ts["seen"][key] = mark
        if date is None:
            ev["clarify"].append(f"'{title}' 챙길 날짜")
        else:
            fresh.append({"title": title, "todo_type": "ITEM", "due_date": date, "appointment_id": None})
    if not fresh:
        return
    try:
        res = await save_todos(run.deps["userDb"], run.deps["userId"], session_id, fresh)
        for i, t in enumerate(fresh):
            head = (
                "준비물 목록에 이미 있음" if res[i] == "duplicate" else "준비물 목록에 추가(홈 준비물에 보임)"
            )
            ev["applied"].append(f"{head}: {t['title']} — {date_ko(t['due_date'])}")
    except Exception as exc:  # noqa: BLE001 — 저장 실패가 대화를 막지 않게
        log.error("[voice-turn] 준비물 저장 실패: %s", type(exc).__name__)
        for t in fresh:
            ts["seen"].pop(f"item:{item_key(t['title'])}", None)  # 다음 말에서 다시


async def _handle_results(
    run: Run, row: dict, st: dict, results: dict, ctid: str, limits_for: LimitsFor
) -> dict:
    # 기다리던 앱 일이 있으면 그 말 번호로, 없으면(장소 고르기 뒤 results만) 가장 최근 사용자 말 번호로
    awaiting = st.get("awaiting")
    j = awaiting.get("after_turn") if awaiting is not None else None
    if j is None:
        j = st["counts"]["user_turns"]
    # 말이 없는 대화에는 받지 않음 — 같은 방의 앞 구간에서 이어 받은 카드만 예외
    if j < 1 and not st.get("prev_session_id"):
        raise AppError("VALIDATION_FAILED", "말이 없는 대화에는 결과를 보낼 수 없어요")
    ts0 = to_turn_state(st)
    out = _accepted(apply_task_results(ts0, results, ctx_of(st, run.now_iso, []), j))
    if len(out["unknown"]) > 0:
        raise AppError("NOT_FOUND", "모르는 카드나 정정 번호예요", {"ids": out["unknown"]})
    if j == 0:
        _before_first_turn(out["state"])
    changed = len(out["cards"]) + len(out["fixes"]) > 0
    waiting = out["state"]["awaiting"] is not None
    outcome = {
        "ts": out["state"],
        "stored": row["turns"],
        "userTurns": st["counts"]["user_turns"],
        "j": j,
        "trigger": "results",
        "fixes": [f for f in out["state"]["fixes"] if f.get("status") == "SENT"],
        "needReply": changed and not waiting and j > 0,
        "preview": None,
    }
    res = await _conclude(run, row, st, outcome, ctid, limits_for)
    # 계산 뒤에 생긴 되물을 것도 ask로 — 이번 결과로 새로 생긴 줄만. 서버 문구라 모델 원문이 아님
    first = event_at(ts0["events"], j)
    before = set((first or {}).get("clarify") or [])
    latest = event_at(out["state"]["events"], j)
    ask = [line for line in (latest or {}).get("clarify") or [] if line not in before]
    return {**res, "ask": ask} if ask else res


async def _handle_card(run: Run, row: dict, st: dict, action: dict, ctid: str, limits_for: LimitsFor) -> dict:
    j = st["counts"]["user_turns"]
    ts0 = to_turn_state(st)
    out = _accepted(apply_card_action(ts0, action, ctx_of(st, run.now_iso, []), j))
    if out["status"] == "NOT_FOUND":
        raise AppError("NOT_FOUND", "카드를 찾을 수 없어요")
    if out["status"] == "NOOP":
        return _out_of(st, None, [], await limits_for(st), False)  # 이미 끝난 카드 · 저장 없는 카드
    if j == 0:
        _before_first_turn(out["state"])
    outcome = {
        "ts": out["state"],
        "stored": row["turns"],
        "userTurns": st["counts"]["user_turns"],
        "j": j,
        "trigger": f"card:{action['id']}",
        "fixes": [],
        "needReply": bool(out["needsReply"]) and not st.get("ended") and j > 0,
        "preview": None,
    }
    return await _conclude(run, row, st, outcome, ctid, limits_for)


def _before_first_turn(ts: dict) -> None:
    """이 구간에 아직 사용자 말이 없는데 카드가 바뀜 — '말 0 뒤' 처리 결과는 모델 화면에 놓을 수 없어 지움"""
    ts["events"] = [e for e in ts["events"] if e["after_turn"] != 0]
