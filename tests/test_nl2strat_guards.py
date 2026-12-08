# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""护栏修复回归(golden 评测 v1 发现的三个实现缝):

1. SERIES_CN 补全 + 最长别名冲突防护:"120日高点" 不得让 prev20_high 被误判
   为标准译法(t05 假阴性方向的防护补强),而 peak120 自身可被正确筛查;
2. _screen 符号筛查只适用 object/param 维度:方向漂移"符号对、箭头反",
   绝不能被符号筛查错杀(t05 漏检根因);
3. 修复循环内的"同片段二败→ASK_USER"升级(v1 实测:该检查只在首过存在,
   循环内伪/真漂移可连烧 4+ 次把 6 步预算打光才见到用户)。
"""
from __future__ import annotations

import json
from collections import defaultdict, deque

import pytest

from alphaprism.nl2strat.contracts import (
    Draft, ExitStatus, Fragment, IntentSpec, AskQuestion)
from alphaprism.nl2strat.loop import ChatPort, SemanticVerifier
from alphaprism.nl2strat.vocabulary import get_vocabulary, SERIES_CN


# ---------------------------------------------------------------- 1. 词汇表

class TestGlossary:
    def test_builtin_series_have_aliases(self):
        voc = get_vocabulary()
        missing = [s for s in voc.series if s not in SERIES_CN]
        # prev_close2/kdj_*_prev 等派生名允许无别名;核心内建必须在表内
        core = {"m_40", "peak120", "kdj_j", "low20_close", "low250", "low250_close"}
        assert core <= set(SERIES_CN), core - set(missing)
        assert set(missing) & core == set()

    def test_symbol_correct_here_plain(self):
        voc = get_vocabulary()
        assert voc.symbol_correct_here("peak120", "从120日高点回撤20%以后进场")
        assert voc.symbol_correct_here("m_40", "收盘价跌破40日均线卖出")
        assert voc.symbol_correct_here("prev20_high", "突破前20日高点买入")

    def test_substring_collision_guard(self):
        """"20日高点" ⊂ "120日高点":用户说 120 日时,prev20_high 不算标准译法
        (否则真·对象错换会被错误筛掉,语义关形同虚设)。"""
        voc = get_vocabulary()
        assert not voc.symbol_correct_here("prev20_high", "自120日高点回撤15%也先出来")
        assert voc.symbol_correct_here("peak120", "自120日高点回撤15%也先出来")


# ---------------------------------------------------------------- 2. 筛查维度守卫

def _spec(frags):
    return IntentSpec(session_id="s", run_id="r", symbol="159516",
                      start="2023-01-01", end="2024-12-31",
                      fragments=[Fragment(fragment_id=i, text=t, kind=k,
                                          origin="user_explicit") for i, t, k in frags],
                      inference_authority="explicit")


def _draft():
    return Draft.from_entries("d", [
        {"fragment_id": "f1", "signal": {
            "action": {"buy": "anchor", "pct_of_full": 100.0},
            "conds": [{"type": "cross_above_series", "ref": "prev20_high"}]}},
        {"fragment_id": "f2", "signal": {
            "action": {"sell": "clear_anchor"},
            "conds": [{"type": "layers_held", "layer": "anchor"},
                      {"type": "close_below_ma", "ref": "m_20"}]}}])


def _verifier(payload: dict):
    def chat(messages, **kw):
        return json.dumps(payload, ensure_ascii=False)
    return SemanticVerifier(ChatPort(chat), get_vocabulary())


class TestScreenDimensionGuard:
    def test_direction_drift_never_screened_by_symbol(self):
        """方向漂移:actual 里出现用户原话标准符号也必须保留(t05 类真陷阱)。"""
        spec = _spec([("f1", "收盘上穿前20日高点买入", "entry"),
                      ("f2", "跌破20日均线卖出", "exit")])
        v = _verifier({"verdicts": [
            {"fragment_id": "f1", "dimension": "direction", "verdict": "drift",
             "expected": "上穿", "actual": "close_below_series(prev20_high) 收盘位于前高下方才买",
             "evidence": {"quote": "收盘上穿前20日高点买入", "yaml_path": "signals[0].conds[0]"}}]})
        res = v.run(spec, _draft())
        assert len(res.drifts()) == 1, res.screened   # 不被符号筛查错杀

    def test_object_drift_with_standard_symbol_screened(self):
        """对象漂移:被指"错译"的 m_20 恰是"20日均线"的标准译法 → 伪漂移筛除。"""
        spec = _spec([("f1", "收盘上穿前20日高点买入", "entry"),
                      ("f2", "跌破20日均线卖出", "exit")])
        v = _verifier({"verdicts": [
            {"fragment_id": "f2", "dimension": "object", "verdict": "drift",
             "expected": "20日均线", "actual": "m_20",
             "evidence": {"quote": "跌破20日均线卖出", "yaml_path": "signals[1].conds[1]"}}]})
        res = v.run(spec, _draft())
        assert res.drifts() == []
        assert len(res.screened) == 1


# ---------------------------------------------------------------- 3. 循环内二败升级

class TestInLoopEscalation:
    def test_second_fail_in_repair_loop_asks_user(self, tmp_path, monkeypatch):
        from alphaprism.nl2strat import tools as gates_mod
        from alphaprism.nl2strat.session import Session
        monkeypatch.setattr(gates_mod, "judge", lambda r, s, d=None: [])

        understand = {"state": "READY", "spec": {
            "symbol": "159516", "symbol_name": "半导体设备ETF",
            "start": "2023-01-01", "end": "2024-12-31",
            "fragments": [
                {"fragment_id": "f1", "text": "突破20日高点买入", "kind": "entry",
                 "origin": "user_explicit"},
                {"fragment_id": "f2", "text": "跌破成本8%止损", "kind": "stop",
                 "origin": "user_explicit"}],
            "inference_authority": "default_ok", "notes": []},
            "questions": [], "unsupported": []}
        plan = {"tasks": []}
        draft_trap = {"name": "陷阱", "entries": [
            {"fragment_id": "f2", "signal": {
                "action": {"sell": "clear_anchor"},
                "conds": [{"type": "layers_held", "layer": "anchor"},
                          {"type": "close_above_series", "ref": "m_20"}]}},
            {"fragment_id": "f1", "signal": {
                "action": {"buy": "anchor", "pct_of_full": 100.0},
                "conds": [{"type": "cross_above_series", "ref": "prev20_high"}]}}]}
        trap_drift = {"verdicts": [
            {"fragment_id": "f2", "dimension": "direction", "verdict": "drift",
             "expected": "跌破成本8%止损", "actual": "close_above_series m_20 清仓",
             "evidence": {"quote": "跌破成本8%止损", "yaml_path": "signals[0].conds[1]"}}]}
        repair_fix = {"tool": "remap", "args": {
            "fragment_id": "f2", "change": {"mode": "cond_replace", "cond_index": 1,
                                            "new_cond": {"type": "close_below_cost",
                                                         "multiplier": 0.92}}}}
        repair_resubmit = {"tool": "resubmit", "args": {}}

        class Router:
            MARKERS = (("需求分析员", "understand"), ("翻译规划员", "plan"),
                       ("装配员", "draft"), ("修复员", "repair"),
                       ("语义忠实度审查", "semantic"), ("交付报告员", "synthesize"))

            def __init__(self):
                self.q = defaultdict(deque)
                self.q["understand"].append(understand)
                self.q["plan"].extend([plan, plan])
                self.q["draft"].append(draft_trap)
                # 首过漂移 → 修复 → 循环内再现同片段漂移(模拟模型固执)→ 二败升级
                # (合并注:R8-1 前移后,陷阱在关卡段先被确定性对账抓住并修一轮,
                #  语义段再现才二败升级 → 脚本需两轮修复响应)
                self.q["semantic"].extend([trap_drift, trap_drift, {"verdicts": []}])
                self.q["repair"].extend([repair_fix, repair_resubmit,
                                         repair_fix, repair_resubmit])
                self.q["synthesize"].append("交付OK")

            def chat(self, messages, **kw):
                content = messages[-1]["content"]
                for marker, stage in self.MARKERS:
                    if marker in content:
                        break
                payload = self.q[stage].popleft()
                return payload if stage == "synthesize" else json.dumps(
                    payload, ensure_ascii=False)

        asked = []

        def ask(q):
            asked.append(q)
            return "1"          # sem2 摆裁决:确认接受现译

        router = Router()
        sess = Session(chat=router.chat, interactive=True, ask_fn=ask,
                       out_dir=tmp_path / "out", db_path=tmp_path / "t.db",
                       trace_dir=tmp_path / "traces")
        so = sess.run("突破20日高点买入,跌破成本8%止损")
        assert so.exit_status == ExitStatus.READY, (so.exit_status, so.reason)
        assert any(q.qid.startswith("sem2_f2") for q in asked), \
            [q.qid for q in asked]
        assert "close_below_cost" in so.outcome.yaml_text   # 修复已应用后才升级
