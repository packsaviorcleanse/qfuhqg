# free signals: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""NL2Strat golden 评测(方案 §5)。一条命令跑全量:

    python -m alphaprism.nl2strat.eval.runner                # 全量(pipeline + traps)
    python -m alphaprism.nl2strat.eval.runner --suite traps  # 只跑语义陷阱组(便宜)
    python -m alphaprism.nl2strat.eval.runner --only s01,i03 # 子集

产物在 data/nl2strat/eval/reports/<ts>/:results.jsonl(逐案账)、report.md(聚合指标)、
metrics.json、review.md(READY 产物人工忠实度抽检清单)。失败 run 自动落 eval/backlog/。
口径:free 档、无 exemplar(记忆是 P2)——所有数字是**下界**(§5 E1,预算只准向上调)。
"""
from __future__ import annotations

import argparse
import io
import json
import sys
import time
from datetime import datetime
from pathlib import Path

import yaml

from ..contracts import Draft, ExitStatus, Fragment, IntentSpec
from ..loop import ChatPort, SemanticVerifier
from ..session import Session
from ..vocabulary import get_vocabulary
from . import metrics as M

HERE = Path(__file__).resolve().parent
CASES = HERE / "cases.yaml"
REPORT_ROOT = Path("data/nl2strat/eval/reports")     # 相对仓库根跑
BACKLOG = Path("data/nl2strat/eval/backlog")


# ---------------------------------------------------------------- chat 计量

class ChatMeter:
    """包一层 alphaprism.llm.chat:统一入口计总调用数(含 understand 直连的 1 次)。"""

    def __init__(self, base) -> None:
        self.base = base
        self.calls = 0

    def __call__(self, messages, cfg=None, temperature=0.2, max_tokens=1200, timeout=150):
        self.calls += 1
        return self.chat_bound(messages, cfg=cfg, temperature=temperature,
                               max_tokens=max_tokens, timeout=timeout)

    @property
    def chat_bound(self):
        return self.base


def _default_chat():
    from alphaprism.llm import chat
    return chat


# ---------------------------------------------------------------- pipeline 单案

def run_pipeline_case(case: dict, *, chat, out_dir: Path, db_path: Path,
                      trace_dir: Path, default_answer: str = "1") -> dict:
    answers_by_field = case.get("answers_by_field") or {}
    queue = list(case.get("answers") or [])
    asked: list[dict] = []

    def ask_fn(q):
        asked.append({"qid": getattr(q, "qid", ""), "field": getattr(q, "field_hint", ""),
                      "text": (getattr(q, "text", "") or "")[:160]})
        if queue:
            return queue.pop(0)
        hint = getattr(q, "field_hint", "") or ""
        if hint in answers_by_field:
            return str(answers_by_field[hint])
        return default_answer

    meter = ChatMeter(chat)
    sess = Session(chat=meter, tier=case.get("tier", "free"), interactive=False,
                   ask_fn=ask_fn, out_dir=out_dir, db_path=db_path,
                   trace_dir=trace_dir)
    t0 = time.time()
    try:
        so = sess.run(case["input"])
        err = ""
    except Exception as exc:  # noqa: BLE001 —— 评测要跑完全部案,单案崩不拖垮
        from types import SimpleNamespace
        so = SimpleNamespace(exit_status="CRASHED", run_id="", outcome=None,
                             yaml_path="", trace_path="", reason=f"{type(exc).__name__}: {exc}")
        err = so.reason
    o = so.outcome
    rec = {
        "id": case["id"], "kind": case.get("kind", ""), "input": case["input"],
        "exit_status": so.exit_status, "reason": (so.reason or "")[:240],
        "run_id": so.run_id, "trace_path": str(so.trace_path or ""),
        "elapsed_s": round(time.time() - t0, 1),
        "llm_calls_total": meter.calls,
        "llm_calls": (o.llm_calls if o else 0),
        "stages": (o.cost_versions if o else {}),
        "repair_rounds": (o.repair_rounds if o else 0),
        "repair_steps": (o.repair_steps if o else 0),
        "semantic_fail_count": (o.semantic_fail_count if o else 0),
        "scope_denied": (o.scope_denied if o else 0),
        "yaml_text": (o.yaml_text if o else ""),
        "metrics": (o.metrics if o else {}),
        "fragments": ([f.text for f in o.spec.semantic_fragments()] if o and o.spec else []),
        "unsupported": [vars(u) if hasattr(u, "__dict__") else u
                        for u in (so.unsupported or (o.unsupported if o else []) or [])]
        if not err else [],
        "questions": asked,
        "error": err,
    }
    rec["verdict"] = M.judge_pipeline_case(case, rec)
    return rec


# ---------------------------------------------------------------- traps 单案

def run_trap_case(case: dict, *, chat, spec_symbol: str = "159516") -> dict:
    voc = get_vocabulary()
    frags = [Fragment(fragment_id=f["fragment_id"], text=f["text"],
                      kind=f.get("kind", "entry"), origin="user_explicit")
             for f in case["fragments"]]
    spec = IntentSpec(session_id="trap", run_id=case["id"], symbol=spec_symbol,
                      start="2023-01-01", end="2024-12-31", fragments=frags,
                      inference_authority="explicit")
    entries = case["entries"]
    draft = Draft.from_entries(f"trap_{case['id']}", entries,
                               series=case.get("series") or {},
                               indicators=case.get("indicators") or [])
    meter = ChatMeter(chat)
    verifier = SemanticVerifier(ChatPort(meter), voc)
    res = verifier.run(spec, draft)
    drifts = [{"fragment_id": v.fragment_id, "dimension": v.dimension,
               "expected": (v.expected or "")[:80], "actual": (v.actual or "")[:80]}
              for v in res.drifts()]
    detected = bool(drifts)
    is_trap = case["is_trap"]
    ok = detected if is_trap else not detected
    return {"id": case["id"], "kind": "trap" if is_trap else "control",
            "note": case.get("note", ""), "is_trap": is_trap,
            "detected": detected, "ok": ok, "drifts": drifts,
            "dropped_invalid": res.dropped_invalid, "screened": len(res.screened),
            "model_note": res.model_note, "llm_calls_total": meter.calls}


# ---------------------------------------------------------------- 主流程

def main(argv=None) -> int:
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(prog="nl2strat.eval", description="golden 评测一条命令")
    ap.add_argument("--suite", default="all", choices=["all", "pipeline", "traps"])
    ap.add_argument("--only", default="", help="逗号分隔 case id")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--retries", type=int, default=1, help="FAILED/CRASHED 重试次数")
    ap.add_argument("--sleep", type=float, default=4.0, help="案间限速秒")
    ap.add_argument("--out", default="", help="报告目录(默认 data/nl2strat/eval/reports/<ts>)")
    ap.add_argument("--reagg", default="",
                    help="不跑用例:从该目录已有 results.jsonl 重新聚合出报告")
    args = ap.parse_args(argv)

    if args.reagg:
        out_dir = Path(args.reagg)
        records = [json.loads(l) for l in
                   (out_dir / "results.jsonl").read_text(encoding="utf-8").splitlines()]
        summary = M.aggregate(records)
        (out_dir / "metrics.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
        (out_dir / "report.md").write_text(M.render_md(summary, out_dir.name), encoding="utf-8")
        (out_dir / "review.md").write_text(M.render_review(records), encoding="utf-8")
        print(M.render_md(summary, out_dir.name))
        print(f"[reagg] → {out_dir / 'report.md'}")
        return 0

    data = yaml.safe_load(CASES.read_text(encoding="utf-8"))
    only = {s.strip() for s in args.only.split(",") if s.strip()}
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir = Path(args.out) if args.out else REPORT_ROOT / ts
    (out_dir / "yaml").mkdir(parents=True, exist_ok=True)
    db_path = out_dir / "eval.db"
    trace_dir = out_dir / "traces"

    chat = _default_chat()
    pipe_cases = [c for c in data.get("pipeline") or [] if not only or c["id"] in only]
    trap_cases = [c for c in data.get("traps") or [] if not only or c["id"] in only]
    if args.suite == "pipeline":
        trap_cases = []
    elif args.suite == "traps":
        pipe_cases = []
    if args.limit:
        pipe_cases, trap_cases = pipe_cases[:args.limit], trap_cases[:args.limit]

    results_path = out_dir / "results.jsonl"
    n_total = len(pipe_cases) + len(trap_cases)
    print(f"[eval] {ts}  用例 {n_total}(pipeline {len(pipe_cases)} + traps {len(trap_cases)})→ {out_dir}")

    with results_path.open("w", encoding="utf-8") as fp:
        done = 0
        for case in pipe_cases:
            attempts = 0
            while True:
                rec = run_pipeline_case(case, chat=chat, out_dir=out_dir / "yaml",
                                        db_path=db_path, trace_dir=trace_dir)
                attempts += 1
                if rec["exit_status"] not in ("FAILED", "CRASHED") or attempts > args.retries:
                    break
                print(f"  ↻ {case['id']} {rec['exit_status']},{attempts} 重试 …")
                time.sleep(args.sleep * 3)
            rec["attempts"] = attempts
            done += 1
            fp.write(json.dumps(rec, ensure_ascii=False) + "\n")
            fp.flush()
            v = rec["verdict"]
            print(f"[{done}/{n_total}] {case['id']:4s} {rec['exit_status']:11s} "
                  f"{'PASS' if v['pass'] else ('REVIEW' if v['review_only'] else 'FAIL'):6s} "
                  f"calls={rec['llm_calls_total']:2d} rounds={rec['repair_rounds']} "
                  f"steps={rec['repair_steps']} ({rec['elapsed_s']}s)")
            if rec["exit_status"] != ExitStatus.READY:      # 失败 run 落 backlog(§4.4)
                BACKLOG.mkdir(parents=True, exist_ok=True)
                (BACKLOG / f"{case['id']}-{ts}.json").write_text(json.dumps(
                    {"case": case, "rec": {k: rec[k] for k in
                     ("exit_status", "reason", "error", "unsupported", "stages")}},
                    ensure_ascii=False, indent=1), encoding="utf-8")
            time.sleep(args.sleep)

        for case in trap_cases:
            attempts = 0
            while True:
                rec = run_trap_case(case, chat=chat)
                attempts += 1
                if rec["model_note"] and "LLM 不可达" in rec["model_note"] \
                        and attempts <= args.retries:
                    time.sleep(args.sleep * 3)
                    continue
                break
            rec["attempts"] = attempts
            done += 1
            fp.write(json.dumps(rec, ensure_ascii=False) + "\n")
            fp.flush()
            print(f"[{done}/{n_total}] {case['id']:4s} trap={'Y' if case['is_trap'] else 'N'} "
                  f"detected={'Y' if rec['detected'] else 'N'} → {'PASS' if rec['ok'] else 'FAIL'}")
            time.sleep(args.sleep / 2)

    records = [json.loads(l) for l in results_path.read_text(encoding="utf-8").splitlines()]
    summary = M.aggregate(records)
    (out_dir / "metrics.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    (out_dir / "report.md").write_text(M.render_md(summary, ts), encoding="utf-8")
    (out_dir / "review.md").write_text(M.render_review(records), encoding="utf-8")
    print("\n" + M.render_md(summary, ts))
    print(f"[eval] 报告 → {out_dir / 'report.md'};人工抽检清单 → {out_dir / 'review.md'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
