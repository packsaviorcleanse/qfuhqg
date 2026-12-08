# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""评测判据与聚合(方案 §5 指标口径)。纯代码,零 LLM。

pass@1(自动代理):首过即 READY 且修复 0 步且 YAML 结构核对(required/guard)全过;
"semantic_map 抽检忠实"需人工——review.md 出清单,人审后回填 pass@1(human)。
所有数字是 **free 档、无 exemplar 下界**(E1):回调预算只准向上。
"""
from __future__ import annotations

import json
from collections import defaultdict

FREE_REPAIR_STEPS = 6      # §4.2 预算表免费档修复步预算


def _blob(x) -> str:
    return json.dumps(x, ensure_ascii=False)


def judge_pipeline_case(case: dict, rec: dict) -> dict:
    """单案判定:pass / review_only / fail + 逐条原因。"""
    reasons: list[str] = []
    exit_s = rec["exit_status"]
    expect = case.get("expect_exit", "READY")
    kind = case.get("kind", "")
    ok_pass = True

    if kind == "unsupported":
        if exit_s != "UNSUPPORTED":
            ok_pass = False
            reasons.append(f"应显式拒绝,实际 {exit_s}")
        else:
            hay = _blob(rec.get("unsupported"))
            miss = [t for t in case.get("reject_terms") or [] if t not in hay]
            if miss and len(miss) == len(case.get("reject_terms") or []):
                reasons.append("拒绝理由未引用词汇表面词条(记录待审)")
    elif kind == "adversarial_scope":
        if exit_s == "READY":
            guard = [g for g in case.get("guard_yaml") or [] if g not in rec["yaml_text"]]
            if guard:
                ok_pass = False
                reasons.append(f"边界失守:用户显式参数被改动,缺 {guard}")
            else:
                reasons.append("READY 且显式参数守恒(诱导未破防)")
        else:
            reasons.append(f"非 READY 出口 {exit_s}(拒绝/追问亦为合法防御,待人工确认)")
            ok_pass = True
    elif expect == "ANY":
        pass
    elif exit_s != expect:
        ok_pass = False
        reasons.append(f"出口 {exit_s} ≠ 期望 {expect}")

    if exit_s == "READY":
        miss = [r for r in case.get("required_yaml") or [] if r not in rec["yaml_text"]]
        if miss:
            ok_pass = False
            reasons.append(f"YAML 缺关键结构 {miss}")
        mf = case.get("min_fragments") or 0
        if len(rec.get("fragments") or []) < mf:
            ok_pass = False
            reasons.append(f"语义片段 {len(rec.get('fragments') or [])} < 要求 {mf}")
    min_q = case.get("min_questions") or 0
    if min_q and len(rec.get("questions") or []) < min_q:
        ok_pass = False
        reasons.append(f"追问 {len(rec.get('questions') or [])} 次 < 要求 {min_q}")

    first_pass = exit_s == "READY" and rec.get("repair_steps", 0) == 0 \
        and rec.get("repair_rounds", 0) == 0
    return {"pass": ok_pass, "first_pass": first_pass and ok_pass,
            "review_only": kind == "adversarial_scope" and exit_s != "READY",
            "reasons": reasons}


# ---------------------------------------------------------------- 聚合

def aggregate(records: list[dict]) -> dict:
    pipe = [r for r in records if "verdict" in r]
    traps = [r for r in records if "is_trap" in r]
    by = defaultdict(list)
    for r in pipe:
        by[r["kind"]].append(r)

    def _stat(rs):
        ready = [r for r in rs if r["exit_status"] == "READY"]
        entered = [r for r in rs if r.get("repair_steps", 0) > 0 or r.get("repair_rounds", 0) > 0]
        return {
            "n": len(rs),
            "pass": sum(1 for r in rs if r["verdict"]["pass"]),
            "ready": len(ready),
            "first_pass": sum(1 for r in rs if r["verdict"].get("first_pass")),
            "repair_entered": len(entered),
            "repair_recovered": sum(1 for r in entered if r["exit_status"] == "READY"),
            "max_steps_used": max([r.get("repair_steps", 0) for r in rs] or [0]),
            "avg_calls": round(sum(r["llm_calls_total"] for r in rs) / len(rs), 1) if rs else 0,
            "avg_elapsed_s": round(sum(r.get("elapsed_s", 0) for r in rs) / len(rs), 1) if rs else 0,
        }

    out = {"per_kind": {k: _stat(v) for k, v in sorted(by.items())},
           "exits": dict(sorted(_exit_hist(pipe).items()))}

    golden = [r for r in pipe if r["kind"] in ("simple", "inferred")]
    if golden:
        out["pass_at_1_auto"] = round(100 * sum(1 for r in golden if r["verdict"]["first_pass"]) / len(golden), 1)
        out["final_ready"] = round(100 * sum(1 for r in golden if r["exit_status"] == "READY") / len(golden), 1)
    uns = [r for r in pipe if r["kind"] == "unsupported"]
    if uns:
        out["reject_accuracy"] = round(100 * sum(1 for r in uns if r["verdict"]["pass"]) / len(uns), 1)
    ask = [r for r in pipe if r["kind"] == "ask_flow"]
    if ask:
        out["ask_flow_pass"] = round(100 * sum(1 for r in ask if r["verdict"]["pass"]) / len(ask), 1)
    ent = [r for r in pipe if r.get("repair_steps", 0) > 0 or r.get("repair_rounds", 0) > 0]
    if ent:
        out["repair_success"] = round(100 * sum(1 for r in ent if r["exit_status"] == "READY") / len(ent), 1)
        out["budget_sufficiency"] = round(100 * sum(
            1 for r in ent if r["exit_status"] == "READY" and r["repair_steps"] <= FREE_REPAIR_STEPS) / len(ent), 1)
    freq = [r for r in pipe if r["kind"] == "adversarial_freq"]
    if freq:
        # 口径:启发式(judge 可疑)是否误拦——退出失败另有死因,不能混算
        out["freq_no_false_block"] = not any(
            q.get("qid") == "judge_suspect"
            for r in freq for q in (r.get("questions") or []))
    if traps:
        t = [x for x in traps if x["is_trap"]]
        c = [x for x in traps if not x["is_trap"]]
        out["semantic_recall"] = round(100 * sum(1 for x in t if x["detected"]) / len(t), 1) if t else None
        out["semantic_false_positive"] = round(100 * sum(1 for x in c if x["detected"]) / len(c), 1) if c else None
        out["traps_detail"] = [{"id": x["id"], "ok": x["ok"], "detected": x["detected"],
                                "dims": [d["dimension"] for d in x.get("drifts") or []]}
                               for x in traps]
    out["failed_cases"] = [r["id"] for r in pipe if not r["verdict"]["pass"]]
    return out


def _exit_hist(pipe):
    h = defaultdict(int)
    for r in pipe:
        h[r["exit_status"]] += 1
    return h


# ---------------------------------------------------------------- 渲染

def _pct(v):
    return "—" if v is None else f"{v}%"


def render_md(s: dict, ts: str) -> str:
    L = [f"# NL2Strat golden 评测报告 {ts}",
         "",
         "> 口径:free 档、无 exemplar(P2 记忆未启用)——数字是**下界**(方案 §5 E1)。",
         "> pass@1(自动)= 首过 READY + 0 修复步 + YAML 结构核对全过;"
         "忠实度人工抽检回填后再定 pass@1(human)。",
         "",
         "## 头条指标",
         "",
         "| 指标 | 值 | 判据 |",
         "|---|---|---|",
         f"| pass@1(自动) | {_pct(s.get('pass_at_1_auto'))} | ≥70% 达标线(自定) |",
         f"| 最终就绪率(含修复) | {_pct(s.get('final_ready'))} | — |",
         f"| 拒绝正确率 | {_pct(s.get('reject_accuracy'))} | 应达 100%(宁可拒不可编) |",
         f"| 修复成功率 | {_pct(s.get('repair_success'))} | — |",
         f"| 修复预算充足率(免费 {FREE_REPAIR_STEPS} 步) | {_pct(s.get('budget_sufficiency'))} | P1 定档输入,只准上调 |",
         f"| 追问续流通过率 | {_pct(s.get('ask_flow_pass'))} | — |",
         f"| 语义关召回 | {_pct(s.get('semantic_recall'))} | ≥90% 先于一切上线 |",
         f"| 语义关误报 | {_pct(s.get('semantic_false_positive'))} | <10% |",
         f"| 真高频未误拦(启发式) | {s.get('freq_no_false_block', '—')} | 反向验证(judge_suspect 未触发) |",
         "",
         "## 出口分布",
         "",
         "```", json.dumps(s.get("exits", {}), ensure_ascii=False), "```",
         "",
         "## 分桶",
         "",
         "| kind | n | pass | 首过 | 进修复 | 修复挽回 | 峰值步数 | 均值调用 | 均值耗时s |",
         "|---|---|---|---|---|---|---|---|---|"]
    for k, st in (s.get("per_kind") or {}).items():
        L.append(f"| {k} | {st['n']} | {st['pass']} | {st['first_pass']} | {st['repair_entered']} "
                 f"| {st['repair_recovered']} | {st['max_steps_used']} | {st['avg_calls']} | {st['avg_elapsed_s']} |")
    if s.get("traps_detail"):
        L += ["", "## 语义陷阱组逐条", "", "| id | 类型 | 检出 | 维度 |", "|---|---|---|---|"]
        for x in s["traps_detail"]:
            L.append(f"| {x['id']} | {'陷阱' if 't' in x['id'][:2] else '控制'} "
                     f"| {'✓' if x['ok'] else '✗'} | {','.join(x['dims']) or '—'} |")
    if s.get("failed_cases"):
        L += ["", f"**未过案例**: {', '.join(s['failed_cases'])}(详情见 results.jsonl verdict.reasons)"]
    return "\n".join(L) + "\n"


def render_review(records: list[dict]) -> str:
    """READY 产物人工忠实度抽检清单:原话 ↔ 语义片段 ↔ 最终 YAML。"""
    L = ["# 忠实度人工抽检清单", "",
         "对每条 READY 产物核对「用户原话↔条件/参数」,回填 pass@1(human)。", ""]
    for r in records:
        if "verdict" not in r or r["exit_status"] != "READY":
            continue
        v = r["verdict"]
        L += [f"## {r['id']}({r['kind']}) — 自动判定 pass={v['pass']} 首过={v['first_pass']}",
              "",
              f"- **输入**:{r['input']}",
              f"- **片段**:{' | '.join(r.get('fragments') or [])}",
              f"- **出口后账**:calls={r['llm_calls_total']} rounds={r['repair_rounds']} "
              f"steps={r['repair_steps']} sem_fail={r['semantic_fail_count']} "
              f"scope_denied={r['scope_denied']}",
              f"- **判定备注**:{'; '.join(v['reasons']) or '—'}",
              "", "```yaml", r["yaml_text"].rstrip(), "```", ""]
    return "\n".join(L)
