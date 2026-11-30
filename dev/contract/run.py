"""계약 시험 실행 — python dev/contract/run.py [--only 글자] [--group suggest|commit|roll|edit] [--out 결과.json]
각 경우를 Edge · 서버 순서를 번갈아 가며 돌려 같음 / 다름을 찍고, 다른 경우는 다른 곳(최대 12줄)을 보여 줌.
Edge(`supabase functions serve`, 본 레포 코드) · 서버(uvicorn 28000)가 떠 있어야 함 — docs/local-dev.md"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import harness as h

# AI 함수 그룹 (cases_ai.py · ai_harness.py) — 가짜 모델 서버 · patch_edge_ai.py가 필요해 기본 목록에는 안 넣음
AI_GROUPS = ("ai-session", "ai-turn", "ai-commit", "ai-live", "ai-weekly", "ai-timetable", "ai-briefing", "ai-group")


def load(groups: set[str]) -> list[h.Case]:
    cases: list[h.Case] = []
    if groups & {"suggest", "commit"}:
        import cases_plan

        if "suggest" in groups:
            cases += cases_plan.suggest_cases()
        if "commit" in groups:
            cases += cases_plan.commit_cases()
    if groups & {"roll", "edit"}:
        import cases_roll_edit

        if "roll" in groups:
            cases += cases_roll_edit.roll_cases()
        if "edit" in groups:
            cases += cases_roll_edit.edit_cases()
    if "sync" in groups:
        import cases_sync

        cases += cases_sync.sync_cases()
    if groups & {"account", "device", "notify", "apply"}:
        import cases_moved

        if "account" in groups:
            cases += cases_moved.account_cases()
        if "device" in groups:
            cases += cases_moved.device_cases()
        if "notify" in groups:
            cases += cases_moved.notify_cases()
        if "apply" in groups:
            cases += cases_moved.apply_cases()
    if groups & {"wake", "editpush", "suggestgen"}:
        import cases_push

        if "wake" in groups:
            cases += cases_push.wake_cases()
        if "editpush" in groups:
            cases += cases_push.edit_push_cases()
        if "suggestgen" in groups:
            cases += cases_push.suggest_gen_cases()
    return cases


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="")
    ap.add_argument(
        "--group",
        default="suggest,commit,roll,edit,wake,editpush,suggestgen,sync,account,device,notify,apply,keys",
        help="suggest,commit,roll,edit(앞 4개) · wake,editpush,suggestgen(푸시 · 예약 작업, 가짜 Expo 필요) · sync(11/15 뒤 바뀐 동작) · account,device,notify,apply(2-19로 옮긴 함수, notify는 가짜 Expo 필요) · keys(요청 키, 서버만) · ai-session,ai-turn,ai-commit,ai-live,ai-weekly,ai-timetable,ai-briefing,ai-group(AI 함수, 가짜 모델 서버 필요) · ai(AI 전부)",
    )
    ap.add_argument("--profile", default="default", help="AI 그룹의 시험 설정 default · nokey · quota-tpm · quota-rpd (patch_edge_ai.py --profile과 같게)")
    ap.add_argument("--out", default="")
    ap.add_argument("--show", action="store_true", help="같은 경우도 응답 상태를 보여 줌")
    args = ap.parse_args()
    groups = set(args.group.split(","))
    if "ai" in groups:
        groups = (groups - {"ai"}) | set(AI_GROUPS)
    ai_groups = [g for g in AI_GROUPS if g in groups]
    groups -= set(AI_GROUPS)
    if ai_groups and not groups:
        return 1 if run_ai(ai_groups, args, args.out) else 0
    cases = [c for c in load(groups) if args.only in c.name]
    env = h.setup_env()
    report: list[dict] = []
    same = 0
    started = time.time()
    for i, case in enumerate(cases):
        fixed = h.fixed_ids(
            set(
                h.UUID_RE.findall(
                    case.setup
                    + json.dumps(case.body, ensure_ascii=False, default=str)
                    + json.dumps([t[2] for t in case.then], ensure_ascii=False, default=str)
                )
            )
        )
        try:
            ok, diffs, edge, server = h.compare(case, env, fixed, edge_first=(i % 2 == 0))
        except Exception as exc:  # 틀 자체의 오류는 경우를 건너뛰고 기록
            print(f"ERROR  {case.name}: {str(exc)[:300]}")
            report.append({"name": case.name, "result": "error", "detail": str(exc)[:500]})
            continue
        same += ok
        db = edge["db"] or {}
        rows = " ".join(
            f"{k[:4]}{len(db.get(k, []))}"
            for k in ("appointments", "appointment_participants", "alarms")
            if db.get(k)
        )
        pushes = [(edge.get("expo") or {}).get("messages") or []] + [
            (t.get("expo") or {}).get("messages") or [] for t in edge.get("then", [])
        ]
        sent = "+".join(str(len(p)) for p in pushes)
        status = (
            f"{edge['status']}/{server['status']}"
            + (f" 행:{rows}" if rows else "")
            + (f" 푸시:{sent}" if any(pushes) else "")
        )
        if case.fn in h.JOB_FUNCS and isinstance(edge["body"], dict):
            status += f" 응답:{json.dumps(edge['body'], ensure_ascii=False)[:90]}"
            for t in edge.get("then", []):
                if isinstance(t["body"], dict):
                    status += " 이어서:" + json.dumps(
                        {k: v for k, v in t["body"].items() if k != "receipts"}, ensure_ascii=False
                    )
        print(f"{'같음' if ok else '다름'}  {case.name}  [{status}]")
        if not ok:
            for d in diffs:
                print(f"       {d}")
        summary = {
            "body": edge["body"],
            "expo": (edge.get("expo") or {}).get("messages"),
            "then": [
                {"body": t["body"], "expo": (t.get("expo") or {}).get("messages")}
                for t in edge.get("then", [])
            ],
        }
        report.append(
            {
                "name": case.name,
                "result": "same" if ok else "diff",
                "status": status,
                "diffs": diffs,
                "summary": summary,
                "edge": edge if not ok else None,
                "server": server if not ok else None,
            }
        )
    print(
        f"\n합계 {same}/{len(cases)} 같음 · 다름 {sum(1 for r in report if r['result'] == 'diff')} · 틀 오류 {sum(1 for r in report if r['result'] == 'error')} ({time.time() - started:.0f}초)"
    )
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=1)
    key_failed = run_keys(env, args.only) if "keys" in groups else 0
    # 기존 그룹과 같이 돌리면 AI 결과는 <이름>.ai.json에 따로
    ai_out = str(Path(args.out).with_suffix(".ai.json")) if args.out else ""
    ai_failed = run_ai(ai_groups, args, ai_out) if ai_groups else 0
    return 1 if key_failed or ai_failed else 0


def run_ai(groups: list[str], args: argparse.Namespace, out: str) -> int:
    """AI 함수 그룹(ai_harness.py) → 틀 오류 수"""
    import ai_harness

    return ai_harness.run(groups, args.only, args.profile, out)


def run_keys(env: h.Env, only: str) -> int:
    """요청 키 경우(서버만) — 호출마다 응답과 DB 줄 수를 거둬 기대와 견줌. 틀린 경우 수를 돌려줌"""
    import cases_keys as k

    cases = [c for c in k.key_cases() if only in c.name]
    failed = 0
    for case in cases:
        h.reset(case.setup)
        results = []
        for step in case.steps:
            status, body = h.call("server", "alarm-commit", step.user, step.body, env, headers=step.headers)
            counts = h.sql(
                "select (select count(*) from public.appointments) || ',' || (select count(*) from public.alarms) || ',' || (select count(*) from private.request_keys)"
            ).split(",")
            results.append(k.Result(status, body, int(counts[0]), int(counts[1]), int(counts[2])))
        problems = case.check(results)
        summary = " → ".join(f"{r.status}(약속{r.appointments} 알람{r.alarms} 키{r.keys})" for r in results)
        print(f"{'통과' if not problems else '실패'}  {case.name}  [{summary}]")
        for problem in problems:
            print(f"       {problem}")
        failed += bool(problems)
    print(f"\n요청 키 {len(cases) - failed}/{len(cases)} 통과 · 실패 {failed}")
    return failed


if __name__ == "__main__":
    raise SystemExit(main())
