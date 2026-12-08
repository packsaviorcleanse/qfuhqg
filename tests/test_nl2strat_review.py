# free signals: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""R8-1/R8-2 回归:四轴确定性复核(review.py)+ 解读卡编辑续跑(run_from_spec)。

四轴(§9.1,零 LLM):加轴=逐字子串 / 漏轴=切块覆盖预筛 / kind 交叉=关键词
确定性修正 / 方向+数字=草稿级对账。纪律:宁漏不误,查不了的不报。
"""
from __future__ import annotations

import json
from collections import deque

from alphaprism.nl2strat import review
from alphaprism.nl2strat import tools as gates_mod
from alphaprism.nl2strat.contracts import (
    Draft, ErrCode, ExitStatus, Fragment, IntentSpec, StratError,
)
from alphaprism.nl2strat.session import Session
from alphaprism.nl2strat.understand import UnderstandService


# ---------------------------------------------------------------- R8-1 出口复核

class TestAddedFragments:
    def test_verbatim_passes(self):
        spec = IntentSpec(fragments=[
            Fragment("f1", "突破20日高点买入"),
            Fragment("f2", "跌破成本8%止损")])
        assert review.added_fragments(
            spec, "突破20日高点买入,跌破成本8%止损") == []

    def test_whitespace_normalized_not_flagged(self):
        """模型回显多空格不得误杀(空格归一后子串)。"""
        spec = IntentSpec(fragments=[
            Fragment("f1", "突破 20日高点 买入")])
        assert review.added_fragments(spec, "突破20日高点买入") == []

    def test_hallucinated_text_caught(self):
        """加轴主案例(生产实测):模型发明'缩量回调'原话里没有 → 抓住。"""
        spec = IntentSpec(fragments=[
            Fragment("f1", "突破20日高点买入"),
            Fragment("f2", "缩量回调企稳", origin="user_explicit")])
        assert review.added_fragments(
            spec, "突破20日高点买入,跌破成本8%止损") == ["f2"]

    def test_inferred_default_not_checked(self):
        """缺省注入(origin=inferred_default)不参与逐字校验——它本来就不出自原话。"""
        spec = IntentSpec(fragments=[
            Fragment("f1", "系统缺省规则", origin="inferred_default")])
        assert review.added_fragments(spec, "突破20日高点买入") == []


class TestReviewUnderstand:
    def test_hallucinated_downgraded_with_note(self):
        """违例片段降级 other(不参与对账/装配)+ 注记——核验不通过≠丢弃,留痕审计。"""
        p = {
            "state": "READY",
            "spec": {
                "symbol": "159516", "symbol_name": "半导体设备ETF",
                "start": "2023-01-01", "end": "2024-12-31",
                "fragments": [
                    {"fragment_id": "f1", "text": "突破20日高点买入", "kind": "entry",
                     "origin": "user_explicit"},
                    {"fragment_id": "f2", "text": "缩量回调企稳", "kind": "entry",
                     "origin": "user_explicit"},
                ],
                "inference_authority": "default_ok", "notes": [],
            },
            "questions": [], "unsupported": [],
        }

        def chat(messages, **kw):
            return json.dumps(p, ensure_ascii=False)

        r = UnderstandService(chat).run("突破20日高点买入")
        assert r.state == "READY"              # f1 逐字有效,照常交付
        f2 = next(f for f in r.spec.fragments if f.fragment_id == "f2")
        assert f2.kind == "other"              # 违例降级:不参与对账/装配
        assert any("降级" in n for n in r.spec.notes)
        f1 = next(f for f in r.spec.fragments if f.fragment_id == "f1")
        assert f1.kind == "entry"              # 逐字片段不受牵连

    def test_unused_block_noted(self):
        """漏轴:原话有块没映射到任何片段 → 注记(呈现于技术日志,不阻断)。"""
        spec = IntentSpec(fragments=[Fragment("f1", "突破20日高点买入")])
        notes, unused = review.review_understand(spec, "突破20日高点买入,跌破成本8%止损")
        assert len(unused) == 1 and "跌破成本8%止损" in unused[0]
        assert any("未映射" in n for n in notes)

    def test_symbol_and_date_chunks_skipped(self):
        """标的/日期是槽位(专用兜底提取),不算漏。"""
        spec = IntentSpec(fragments=[Fragment("f1", "突破20日高点买入")])
        _, unused = review.review_understand(
            spec, "159516,2023-01-01到2024-12-31,突破20日高点买入")
        assert unused == []

    def test_kind_cross_fixed_deterministically(self):
        """kind 交叉:文本含'止损'却标 entry → 确定性修正为 stop(强证据)。"""
        spec = IntentSpec(fragments=[Fragment("f1", "跌破成本8%止损")])
        spec.fragments[0].kind = "entry"
        notes, _ = review.review_understand(spec, "跌破成本8%止损")
        assert spec.fragments[0].kind == "stop"
        assert any("分类修正" in n for n in notes)

    def test_correct_kind_untouched(self):
        spec = IntentSpec(fragments=[Fragment("f1", "突破20日高点买入")])
        spec.fragments[0].kind = "entry"
        review.review_kinds(spec)
        assert spec.fragments[0].kind == "entry"


# ---------------------------------------------------------------- 草稿级对账

def _draft_ok() -> Draft:
    return Draft.from_entries("ok", [
        {"fragment_id": "f1", "signal": {
            "type": "cross_above_series", "ref": "prev20_high",
            "action": {"buy": "anchor", "pct_of_full": 100.0}}},
        {"fragment_id": "f2", "signal": {
            "action": {"sell": "clear_anchor"},
            "conds": [{"type": "layers_held", "layer": "anchor"},
                      {"type": "close_below_cost", "multiplier": 0.92}]}},
    ])


def _draft_trap() -> Draft:
    """f2 方向译反(above 而非 below)+ 止损阈值丢失(m_20 里没有 8)。"""
    return Draft.from_entries("trap", [
        {"fragment_id": "f1", "signal": {
            "type": "cross_above_series", "ref": "prev20_high",
            "action": {"buy": "anchor", "pct_of_full": 100.0}}},
        {"fragment_id": "f2", "signal": {
            "action": {"sell": "clear_anchor"},
            "conds": [{"type": "layers_held", "layer": "anchor"},
                      {"type": "close_above_series", "ref": "m_20"}]}},
    ])


def _spec2() -> IntentSpec:
    return IntentSpec(fragments=[
        Fragment("f1", "突破20日高点买入"),
        Fragment("f2", "跌破成本8%止损")])


class TestAuditDraftSemantics:
    def test_clean_draft_no_errors(self):
        assert review.audit_draft_semantics(_spec2(), _draft_ok()) == []

    def test_direction_reversal_caught(self):
        """方向反轴主案例(生产 trace 87d3d77789 同型):校验/回测全绿的方向反转
        在语义关之前被确定性抓住。"""
        errs = review.audit_draft_semantics(_spec2(), _draft_trap())
        d = [e for e in errs if "direction" in e.msg]
        assert d and d[0].code == ErrCode.SEMANTIC_DRIFT
        assert "f2" in d[0].where

    def test_number_drift_caught(self):
        """数字错轴:8% 止损被译成 m_20(数字池 {20} 不含 8)→ 报。"""
        errs = review.audit_draft_semantics(_spec2(), _draft_trap())
        assert any("number" in e.msg for e in errs)

    def test_multiplier_derivation_accepted(self):
        """数字推导:0.92 → 8(止损百分比口径),8% 对账通过不误报。"""
        spec = IntentSpec(fragments=[Fragment("f1", "跌破成本8%止损")])
        draft = Draft.from_entries("ok", [
            {"fragment_id": "f1", "signal": {
                "action": {"sell": "clear_anchor"},
                "conds": [{"type": "close_below_cost", "multiplier": 0.92}]}}])
        assert review.audit_draft_semantics(spec, draft) == []

    def test_mixed_family_not_flagged(self):
        """条件混族(既有上行又有下行)不做方向判断——宁漏不误。"""
        spec = IntentSpec(fragments=[Fragment("f1", "回落企稳后买入")])
        draft = Draft.from_entries("ok", [
            {"fragment_id": "f1", "signal": {
                "action": {"buy": "anchor", "pct_of_full": 100.0},
                "conds": [{"type": "close_below_series", "ref": "m_20"},
                          {"type": "close_above_series", "ref": "m_5"}]}}])
        assert review.audit_draft_semantics(spec, draft) == []

    def test_no_direction_words_not_flagged(self):
        """无方向词(如'回测区间外清仓')不报。"""
        spec = IntentSpec(fragments=[Fragment("f1", "每天收盘后清仓")])
        draft = Draft.from_entries("ok", [
            {"fragment_id": "f1", "signal": {
                "action": {"sell": "clear_anchor"},
                "conds": [{"type": "close_above_series", "ref": "m_20"}]}}])
        assert review.audit_draft_semantics(spec, draft) == []

    def test_unmapped_fragment_skipped(self):
        """缺映射是 reconcile 的职责,数字轴不重复报。"""
        spec = IntentSpec(fragments=[Fragment("f1", "突破20日高点买入"),
                                     Fragment("f2", "跌破成本8%止损")])
        draft = Draft.from_entries("ok", [
            {"fragment_id": "f1", "signal": {
                "type": "cross_above_series", "ref": "prev20_high",
                "action": {"buy": "anchor", "pct_of_full": 100.0}}}])
        assert review.audit_draft_semantics(spec, draft) == []


class TestVolumeNumberAxisR8_4:
    """量能阈值的用户口径推导(R8-4):倍数/占均量百分比/超出百分比三种说法
    都能对上 threshold;推导只扩池,真漂移仍被抓。"""

    def test_volume_percent_of_ma_accepted(self):
        """「低于20日均量的80%」→ threshold 0.8(推导 t*100=80)。"""
        spec = IntentSpec(fragments=[Fragment("f1", "成交量低于20日均量的80%时买入")])
        draft = Draft.from_entries("ok", [
            {"fragment_id": "f1", "signal": {
                "action": {"buy": "anchor", "pct_of_full": 100.0},
                "conds": [{"type": "vol_ratio_below", "ref": "vol20",
                           "threshold": 0.8}]}}])
        assert review.audit_draft_semantics(spec, draft) == []

    def test_volume_excess_percent_accepted(self):
        """「放量超过20日均量50%」→ threshold 1.5(推导 (t-1)*100=50)。"""
        spec = IntentSpec(fragments=[Fragment("f1", "放量超过20日均量50%时买入")])
        draft = Draft.from_entries("ok", [
            {"fragment_id": "f1", "signal": {
                "action": {"buy": "anchor", "pct_of_full": 100.0},
                "conds": [{"type": "vol_ratio_above", "ref": "vol20",
                           "threshold": 1.5}]}}])
        assert review.audit_draft_semantics(spec, draft) == []

    def test_volume_ratio_multiple_accepted(self):
        """「缩量至5日均量0.7倍」→ 0.7 是字面量直接入池(倍数口径免推导)。"""
        spec = IntentSpec(fragments=[Fragment("f1", "缩量至5日均量0.7倍以下买入")])
        draft = Draft.from_entries("ok", [
            {"fragment_id": "f1", "signal": {
                "action": {"buy": "anchor", "pct_of_full": 100.0},
                "conds": [{"type": "vol_ratio_below", "ref": "vol5",
                           "threshold": 0.7}]}}])
        assert review.audit_draft_semantics(spec, draft) == []

    def test_negated_direction_words_not_hit(self):
        """「不低于/未跌破/假突破」的否定前缀不计方向词(s03/i09 golden 实测误伤:
        「成交量不低于20日均量1.5倍」被"低于"子串误判下行;「假突破跌回…」被
        "突破"子串误判上行,烧掉修复预算)。"""
        assert not review._dir_hit("成交量不低于20日均量1.5倍", review._DOWN_WORDS)
        assert not review._dir_hit("收盘未跌破20日均线", review._DOWN_WORDS)
        assert not review._dir_hit("没有跌破5日均线", review._DOWN_WORDS)
        assert not review._dir_hit("假突破跌回20日高点下方就撤", review._UP_WORDS)
        assert review._dir_hit("假突破跌回20日高点下方就撤", review._DOWN_WORDS)  # 跌回=下行
        assert review._dir_hit("跌破20日均线", review._DOWN_WORDS)          # 非否定仍命中
        assert review._dir_hit("跌破20日均线,成交量不低于均量1.5倍",
                               review._DOWN_WORDS)          # 混合:非否定出现仍命中
        # 端到端:不低于+vol_ratio_above 不再报方向漂移
        spec = IntentSpec(fragments=[Fragment("f1", "成交量不低于20日均量1.5倍时买入")])
        draft = Draft.from_entries("ok", [
            {"fragment_id": "f1", "signal": {
                "action": {"buy": "anchor", "pct_of_full": 100.0},
                "conds": [{"type": "vol_ratio_above", "ref": "vol20",
                           "threshold": 1.5}]}}])
        assert review.audit_draft_semantics(spec, draft) == []
        # 端到端:i09 f2「假突破跌回20日高点下方就撤」= close_below_series(prev20_high)
        # 不再被"突破"子串误报上行
        spec2 = IntentSpec(fragments=[Fragment("f2", "假突破跌回20日高点下方就撤")])
        draft2 = Draft.from_entries("ok", [
            {"fragment_id": "f2", "signal": {
                "action": {"sell": "clear_anchor"},
                "conds": [{"type": "close_below_series", "ref": "prev20_high"}]}}])
        assert review.audit_draft_semantics(spec2, draft2) == []

    def test_volume_true_drift_not_masked(self):
        """「低于均量的70%」被译成 threshold 2.0 → 70 不在池(2/200),照报。"""
        spec = IntentSpec(fragments=[Fragment("f1", "成交量低于20日均量的70%时买入")])
        draft = Draft.from_entries("ok", [
            {"fragment_id": "f1", "signal": {
                "action": {"buy": "anchor", "pct_of_full": 100.0},
                "conds": [{"type": "vol_ratio_below", "ref": "vol20",
                           "threshold": 2.0}]}}])
        errs = review.audit_draft_semantics(spec, draft)
        assert any("number" in e.msg for e in errs)

    def test_volume_direction_words_consistent(self):
        """缩量/放量已入方向词表(R8-1):缩量+vol_ratio_below 同向不误报;
        「放量下跌」混合方向词不判断(宁漏不误)。"""
        spec = IntentSpec(fragments=[Fragment("f1", "缩量至20日均量0.8倍以下买入")])
        draft = Draft.from_entries("ok", [
            {"fragment_id": "f1", "signal": {
                "action": {"buy": "anchor", "pct_of_full": 100.0},
                "conds": [{"type": "vol_ratio_below", "ref": "vol20",
                           "threshold": 0.8}]}}])
        assert review.audit_draft_semantics(spec, draft) == []
        spec2 = IntentSpec(fragments=[Fragment("f1", "放量下跌当天就清仓")])
        draft2 = Draft.from_entries("ok", [
            {"fragment_id": "f1", "signal": {
                "action": {"sell": "clear_anchor"},
                "conds": [{"type": "vol_ratio_above", "ref": "vol20",
                           "threshold": 2.0}]}}])
        assert review.audit_draft_semantics(spec2, draft2) == []


# ---------------------------------------------------------------- R8-2 编辑续跑

PLAN = {"tasks": [
    {"fragment_id": "f1", "original": "突破20日高点买入",
     "mapping_hypothesis": "cross_above_series(prev20_high)"},
    {"fragment_id": "f2", "original": "跌破成本8%止损",
     "mapping_hypothesis": "layers_held + close_below_cost(0.92)"},
]}
DRAFT_OK = {"name": "突破持有", "entries": [
    {"fragment_id": "f1", "signal": {
        "type": "cross_above_series", "ref": "prev20_high",
        "action": {"buy": "anchor", "pct_of_full": 100.0}}},
    {"fragment_id": "f2", "signal": {
        "action": {"sell": "clear_anchor"},
        "conds": [{"type": "layers_held", "layer": "anchor"},
                  {"type": "close_below_cost", "multiplier": 0.92}]}},
]}


class TestRunFromSpec:
    """解读卡"点一下改"(R8-2):patch 片段文本 → run_from_spec 跳过 understand。"""

    def _session(self, tmp_path, monkeypatch, chat, answers=()):
        monkeypatch.setattr(gates_mod, "judge", lambda r, s, d=None: [])
        q = deque(answers)
        seen = []

        def ask(question):
            seen.append(question)
            return q.popleft() if q else ""
        sess = Session(chat=chat, ask_fn=ask, out_dir=tmp_path / "out",
                       db_path=tmp_path / "t.db", trace_dir=tmp_path / "traces")
        sess.seen_questions = seen
        return sess

    def test_edit_resume_skips_understand(self, tmp_path, monkeypatch):
        """编辑续跑不烧理解 LLM:understand 阶段零调用,plan/draft 正常走。"""
        from collections import defaultdict

        class Router:
            MARKERS = (("翻译规划员", "plan"), ("装配员", "draft"),
                       ("语义忠实度审查", "semantic"), ("交付报告员", "synthesize"))

            def __init__(self):
                self.q = defaultdict(deque)
                self.used = defaultdict(int)

            def on(self, stage, payload):
                self.q[stage].append(payload)

            def chat(self, messages, **kw):
                content = messages[-1]["content"]
                for marker, stage in self.MARKERS:
                    if marker in content:
                        self.used[stage] += 1
                        item = self.q[stage].popleft()
                        return item if stage == "synthesize" else json.dumps(item)
                raise AssertionError(f"未命中阶段: {content[:60]}")

        r = Router()
        r.on("plan", PLAN)
        r.on("draft", DRAFT_OK)
        r.on("semantic", {"verdicts": [
            {"fragment_id": "f1", "dimension": "direction", "verdict": "ok"},
            {"fragment_id": "f2", "dimension": "param", "verdict": "ok"}]})
        r.on("synthesize", "交付报告OK")
        sess = self._session(tmp_path, monkeypatch, r.chat)

        spec = IntentSpec(symbol="159516", start="2023-01-01", end="2024-12-31",
                          fragments=[Fragment("f1", "突破20日高点买入"),
                                     Fragment("f2", "跌破成本8%止损")])
        so = sess.run_from_spec(spec, origin="abc123def4")
        assert so.exit_status == ExitStatus.READY, so.reason
        assert r.used.get("plan") == 1 and r.used.get("draft") == 1
        assert "understand" not in getattr(r, "used", {})
        assert spec.parent_run_id == "abc123def4"          # 血缘记录
        assert spec.revision >= 2
        assert any("编辑续跑" in n for n in spec.notes)

    def test_patched_text_reaches_plan(self, tmp_path, monkeypatch):
        """patch 后的片段文本进 plan(不是旧文本)——编辑真实生效。
        f2 文本改为 10% 止损,实现同步 multiplier 0.90(数字轴推导对账 10↔0.10)。"""
        DRAFT_90 = json.loads(json.dumps(DRAFT_OK))
        DRAFT_90["entries"][1]["signal"]["conds"][1]["multiplier"] = 0.90
        seen_prompts = []

        def chat(messages, **kw):
            content = messages[-1]["content"]
            seen_prompts.append(content)
            if "翻译规划员" in content:
                return json.dumps({"tasks": [
                    {"fragment_id": "f1", "original": "突破20日高点买入",
                     "mapping_hypothesis": "cross_above_series(prev20_high)"},
                    {"fragment_id": "f2", "original": "跌破成本10%止损",
                     "mapping_hypothesis": "layers_held + close_below_cost(0.90)"}]},
                    ensure_ascii=False)
            if "装配员" in content:
                return json.dumps(DRAFT_90, ensure_ascii=False)
            if "语义忠实度审查" in content:
                return json.dumps({"verdicts": [
                    {"fragment_id": "f1", "dimension": "direction", "verdict": "ok"},
                    {"fragment_id": "f2", "dimension": "param", "verdict": "ok"}]},
                    ensure_ascii=False)
            if "交付报告员" in content:
                return "交付报告OK"
            raise AssertionError(content[:60])

        monkeypatch.setattr(gates_mod, "judge", lambda r, s, d=None: [])
        sess = Session(chat=chat, ask_fn=lambda q: "", interactive=False,
                       out_dir=tmp_path / "out", db_path=tmp_path / "t.db",
                       trace_dir=tmp_path / "traces")
        spec = IntentSpec(symbol="159516", start="2023-01-01", end="2024-12-31",
                          fragments=[Fragment("f1", "突破20日高点买入"),
                                     Fragment("f2", "跌破成本10%止损")])
        so = sess.run_from_spec(spec)
        assert so.exit_status == ExitStatus.READY, so.reason
        assert any("跌破成本10%止损" in p for p in seen_prompts)

    def test_suspended_record_uses_edit_text(self, tmp_path, monkeypatch):
        """挂起落库时 input_digest 基于'编辑后片段拼串'(非空文本)。
        judge 可疑 → ask_fn 返回 None → 非交互挂起,记录已落库。"""

        def chat(messages, **kw):
            content = messages[-1]["content"]
            if "翻译规划员" in content:
                return json.dumps(PLAN, ensure_ascii=False)
            if "装配员" in content:
                return json.dumps(DRAFT_OK, ensure_ascii=False)
            raise AssertionError(content[:60])

        monkeypatch.setattr(gates_mod, "judge",
                            lambda r, s, d=None: [StratError(
                                ErrCode.SUSPECT_TURNOVER, "signals", "年换手偏高")])
        sess = Session(chat=chat, ask_fn=lambda q: None, interactive=False,
                       out_dir=tmp_path / "out", db_path=tmp_path / "t.db",
                       trace_dir=tmp_path / "traces")
        spec = IntentSpec(symbol="159516", start="2023-01-01", end="2024-12-31",
                          fragments=[Fragment("f1", "突破20日高点买入"),
                                     Fragment("f2", "跌破成本8%止损")])
        so = sess.run_from_spec(spec)
        assert so.exit_status == ExitStatus.NEEDS_ASK
        from alphaprism.nl2strat.trace import load_run, connect
        conn = connect(tmp_path / "t.db")
        try:
            rec = load_run(so.run_id, conn=conn)
        finally:
            conn.close()
        assert rec is not None
        import hashlib
        expect = hashlib.sha1(
            "[编辑续跑@spec] 突破20日高点买入;跌破成本8%止损".encode()).hexdigest()[:16]
        assert rec.input_digest == expect


# ---------------------------------------------------------------- 「且」保真合并(2026-09-28)

class TestMergeConjoined:
    """被 且/并且/同时 连接的同类片段被 LLM 拆散 → 确定性合并(拆散=且变或)。"""

    @staticmethod
    def _spec(*texts, kind="entry"):
        return IntentSpec(symbol="603993",
                          fragments=[Fragment(f"f{i + 1}", t, kind=kind)
                                     for i, t in enumerate(texts)])

    def test_and_split_merged(self):
        orig = "均线多头排列且缩量回踩5日均线买入,突破前高卖出"
        spec = self._spec("均线多头排列", "缩量回踩5日均线买入")
        notes, _ = review.review_understand(spec, orig)
        assert len(spec.fragments) == 1
        assert spec.fragments[0].text == "均线多头排列且缩量回踩5日均线买入"
        assert any("合并" in n and "『且』变『或』" in n for n in notes)

    def test_conj_variants_merge(self):
        for conj in ("并且", "同时", "而且"):
            orig = f"放量{conj}突破20日高点买入"
            spec = self._spec("放量", "突破20日高点买入")
            review.review_understand(spec, orig)
            assert len(spec.fragments) == 1, conj
            assert spec.fragments[0].text == orig

    def test_chain_merge(self):
        orig = "放量且突破且站上5日线买入"
        spec = self._spec("放量", "突破", "站上5日线买入")
        review.review_understand(spec, orig)
        assert len(spec.fragments) == 1
        assert spec.fragments[0].text == orig

    def test_different_kind_not_merged(self):
        orig = "突破20日高点买入且跌破成本8%清仓"
        spec = self._spec("突破20日高点买入", "跌破成本8%清仓", kind="exit")
        spec.fragments[0].kind = "entry"
        review.review_understand(spec, orig)
        assert len(spec.fragments) == 2              # 异类是两条规则,不合并

    def test_or_not_merged(self):
        orig = "突破20日高点买入或回踩10日线买入"
        spec = self._spec("突破20日高点买入", "回踩10日线买入")
        review.review_understand(spec, orig)
        assert len(spec.fragments) == 2              # 「或」拆开语义不变

    def test_comma_separated_not_merged(self):
        orig = "突破20日高点买入,回踩10日线买入"
        spec = self._spec("突破20日高点买入", "回踩10日线买入")
        review.review_understand(spec, orig)
        assert len(spec.fragments) == 2              # 非且连接,不合并

    def test_merged_fragment_is_verbatim(self):
        """合并后的跨度仍是原话逐字(加轴校验不降级)。"""
        orig = "均线多头排列且缩量回踩5日均线买入"
        spec = self._spec("均线多头排列", "缩量回踩5日均线买入")
        review.review_understand(spec, orig)
        assert review.added_fragments(spec, orig) == []
