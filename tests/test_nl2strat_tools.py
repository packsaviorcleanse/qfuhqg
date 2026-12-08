# -*- coding: utf-8 -*-
"""tools.py 确定性关卡测试:reconcile 集合对账 / validate 错误喂修复质量 /
related_paths 引用图预计算 / judge 分级 / check_data / 真引擎冒烟。

§8 纪律:reconcile 与授权集注入面(related_paths)先写测试后写实现。
"""
from __future__ import annotations

import pytest

from alphaprism.nl2strat import tools
from alphaprism.nl2strat.contracts import Draft, ErrCode, Fragment, IntentSpec


def _spec(fids=("f1", "f2"), symbol="159516") -> IntentSpec:
    return IntentSpec(
        run_id="pytest", symbol=symbol, start="2023-01-01", end="2024-12-31",
        fragments=[Fragment(fid, f"语义{fid}") for fid in fids])


def _valid_draft() -> Draft:
    """P0 规范形最小合法草稿:突破买入 + 门控止损。"""
    return Draft.from_entries("ok", [
        {"fragment_id": "f1", "signal": {
            "type": "cross_above_series", "ref": "prev20_high",
            "action": {"buy": "anchor", "pct_of_full": 100.0}}},
        {"fragment_id": "f2", "signal": {
            "action": {"sell": "clear_anchor"},
            "conds": [{"type": "layers_held", "layer": "anchor"},
                      {"type": "close_below_cost", "multiplier": 0.92}]}},
    ])


def _codes(errs) -> list[str]:
    return [e.code for e in errs]


def _find(errs, code) -> list:
    return [e for e in errs if e.code == code]


def _write_cache_csv(cache_dir, symbol="159516", lo="2023-01-01",
                     hi="2024-12-31") -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    rows = "\n".join(f"{d},1.0,1.1,0.9,1.0,100"
                     for d in (lo, "2023-06-01", "2024-01-01", hi))
    (cache_dir / f"{symbol}_daily.csv").write_text(
        "trade_date,open,high,low,close,volume\n" + rows + "\n", encoding="utf-8")


class TestAutoFetch:
    """行情缓存缺失自动抓取(2026-09-26 国电电力反馈):以前只能回测缓存里
    已有的标的;现在数据关卡缺文件先自动抓(腾讯日K,股票/ETF 通吃),
    只有抓取失败才报 DATA_MISSING,且文案禁止再诱导"是否已抓取"死循环。"""

    def test_autofetch_normalizes_wind_suffix(self, tmp_path, monkeypatch):
        """'600795.SH'(模型常带后缀回显)→ 归一为纯 6 位再抓。"""
        seen = []

        def fake_ensure(code, start):
            seen.append((code, start))
            _write_cache_csv(tmp_path, code)

        import backtest_engine.stock_fetch as sf
        monkeypatch.setattr(sf, "ensure_stock_cache", fake_ensure)
        monkeypatch.setattr(tools, "_cache_dir", lambda d=None: tmp_path)
        assert tools._autofetch("600795.SH", "2025-07-01") is True
        assert seen == [("600795", "2025-07-01")]

    def test_data_gate_autofetches_then_passes(self, tmp_path, monkeypatch):
        """生产路径(cache_dir=None):缺文件 → 自动抓成功 → 关卡放行零报错。"""
        monkeypatch.setattr(tools, "_cache_dir", lambda d=None: tmp_path)
        monkeypatch.setattr(tools, "_autofetch",
                            lambda code, start="": bool(_write_cache_csv(
                                tmp_path, code) or True))
        assert tools.check_data_gate(_spec()) == []

    def test_data_gate_fetch_fail_actionable_not_ask_loop(self, tmp_path, monkeypatch):
        """抓取失败 → DATA_MISSING 文案必须给行动建议(核对 A 股/手动放 CSV),
        并禁止反复追问"是否已抓取"(国电电力实测的问询死循环)。"""
        monkeypatch.setattr(tools, "_cache_dir", lambda d=None: tmp_path)
        monkeypatch.setattr(tools, "_autofetch", lambda code, start="": False)
        errs = tools.check_data_gate(_spec(symbol="600795"))
        e = _find(errs, ErrCode.DATA_MISSING)[0]
        assert "自动抓取失败" in e.msg
        assert "勿反复追问" in e.msg

    def test_data_gate_tmp_cache_never_networks(self, tmp_path):
        """测试显式传 cache_dir → 不触发抓取,直接报缺失(测试零网络)。"""
        errs = tools.check_data_gate(_spec(), cache_dir=tmp_path / "nope")
        assert _codes(errs) == [ErrCode.DATA_MISSING]


# ---------------------------------------------------------------- reconcile

class TestReconcile:
    def test_equal_sets_pass(self):
        assert tools.reconcile(_spec(), _valid_draft()) == []

    def test_missing_fragment(self):
        d = _valid_draft()
        del d.tree["signals"][1]
        del d.fragment_of["sid_f2"]
        errs = tools.reconcile(_spec(), d)
        assert _codes(errs) == [ErrCode.MISSING_FRAGMENT]
        assert errs[0].where == "fragment:f2"

    def test_extra_signal(self):
        d = _valid_draft()
        d.fragment_of["sid_f2"] = "f9"      # 孤儿回链
        errs = tools.reconcile(_spec(), d)
        assert ErrCode.EXTRA_SIGNAL in _codes(errs)
        e = _find(errs, ErrCode.EXTRA_SIGNAL)[0]
        assert e.where == "signals[1]"

    def test_counts_equal_sets_not(self):
        # f2 缺失、f9 多余:计数相等集合不等——必须两错都出(对账基准是相等非计数)
        d = _valid_draft()
        d.fragment_of["sid_f2"] = "f9"
        spec = _spec(("f1", "f9x"))
        errs = tools.reconcile(spec, d)
        assert ErrCode.MISSING_FRAGMENT in _codes(errs)
        assert ErrCode.EXTRA_SIGNAL in _codes(errs)

    def test_inferred_default_counts_in_baseline(self):
        spec = _spec(("f1",))
        spec.fragments.append(Fragment("f2", "默认止损 8%", "stop", "inferred_default"))
        assert _codes(tools.reconcile(spec, _valid_draft())) == []   # 默认条目参与相等基准


# ---------------------------------------------------------------- validate

class TestValidateHappy:
    def test_minimal_valid(self):
        errs = tools.validate_yaml(_valid_draft(), _spec())
        assert errs == []

    def test_nested_or_valid(self):
        d = _valid_draft()
        d.tree["signals"][0]["conds"] = [
            {"type": "or", "conds": [
                {"type": "cross_above_series", "ref": "prev20_high"},
                {"type": "close_above_ma", "ref": "m_20"}]}]
        assert tools.validate_yaml(d, _spec()) == []


class TestValidateFeedsRepair:
    def test_unknown_cond_with_candidates(self):
        d = _valid_draft()
        d.tree["signals"][1]["conds"][1]["type"] = "close_under_ma"
        errs = tools.validate_yaml(d, _spec())
        e = _find(errs, ErrCode.UNKNOWN_COND)[0]
        assert e.where == "signals[1].conds[1]"
        assert "close_below_ma" in e.candidates      # 拼写近似给足

    def test_unknown_cond_invented_temporal_type_guided(self):
        """回归(trace 87d3d77789):模型发明 signal_id_ref 表达"次日" →
        difflib 空候选 → 旧报错零指引,模型只能连环乱改烧预算。现在:空候选
        必须给全类型表;时序味类型必须带"次日=默认行为,直接删除本条件"指引。"""
        d = _valid_draft()
        d.tree["signals"][1]["conds"][1] = {"type": "signal_id_ref", "ref": "sid_f1"}
        e = _find(tools.validate_yaml(d, _spec()), ErrCode.UNKNOWN_COND)[0]
        assert e.candidates == []                    # 拼写确实无近似
        assert "默认行为" in e.msg and "删除" in e.msg
        assert "pct_drop" in e.msg                   # 全类型表在场

    def test_unknown_cond_abs_price_value_guided(self):
        """回归(国电电力 36373b4777):修复段发明 close_below{value:5} 表达
        "低于5元" → 报错必须点破"常数价格不可表达,改用参考位",阻断连环硬凑。"""
        d = _valid_draft()
        d.tree["signals"][1]["conds"][1] = {"type": "close_below", "value": 5}
        e = _find(tools.validate_yaml(d, _spec()), ErrCode.UNKNOWN_COND)[0]
        assert "不可表达" in e.msg and "参考位" in e.msg

    def test_days_since_bad_since_carries_delete_advice(self):
        """草稿层 days_since.since 指向序列名(trace 87d3d77789:since=prev_close2)
        → 报错必须点破"次日是默认行为,删整个条件",而非只让模型换 ref 瞎试。"""
        d = _valid_draft()
        d.tree["signals"][1]["conds"][1] = {"type": "days_since", "ge": 1,
                                            "since": "prev20_high"}
        e = _find(tools.validate_yaml(d, _spec()), ErrCode.SIGNAL_ID_REF_UNDEFINED)[0]
        assert "默认行为" in e.msg and "days_since" in e.msg

    def test_ref_undefined_related_series_definition(self):
        """kimi #3 场景:REF_UNDEFINED(vol5) 自动带出 series.vol5 定义处。"""
        d = _valid_draft()
        d.tree["series"]["vol5"] = {"type": "rolling_mean", "source": "volume",
                                    "lookback": 5}   # 撞内建名 → SHADOW(见下测)
        errs = tools.validate_yaml(d, _spec())
        assert _find(errs, ErrCode.SERIES_SHADOW)

        d2 = _valid_draft()
        d2.tree["signals"][0]["conds"][0]["ref"] = "vol55"
        errs = tools.validate_yaml(d2, _spec())
        e = _find(errs, ErrCode.REF_UNDEFINED)[0]
        assert e.where == "signals[0].conds[0]"
        assert "series.vol55" in e.related_paths     # 前向扩权边零试错
        assert "vol5" in e.candidates or "vol20" in e.candidates

    def test_series_def_error_brings_all_users(self):
        """反向边:series 定义错误 → related 带上引用它的全部 cond 路径。"""
        d = _valid_draft()
        d.tree["series"]["myvol"] = {"type": "rolling_avg", "source": "volume",
                                     "lookback": 5}
        d.tree["signals"][0]["conds"][0]["ref"] = "myvol"
        errs = tools.validate_yaml(d, _spec())
        e = _find(errs, ErrCode.SERIES_DEF_INVALID)[0]
        assert e.where.startswith("series.myvol")
        assert "signals[0].conds[0]" in e.related_paths

    def test_param_missing(self):
        d = _valid_draft()
        del d.tree["signals"][0]["conds"][0]["ref"]
        errs = tools.validate_yaml(d, _spec())
        e = _find(errs, ErrCode.PARAM_MISSING)[0]
        assert e.where == "signals[0].conds[0]" and "ref" in e.msg

    def test_param_missing_chaining_cond_points_at_signal_id(self):
        """回归:after_signal 缺 ref 的候选必须是"前置信号 id"而非序列名。
        生产 trace 149196a46c:候选全是序列名(adx14/anchor_cost…),模型在黑暗中
        连试 3 种写法烧光 6 步预算。"""
        d = _valid_draft()
        d.tree["signals"][0]["conds"].append({"type": "after_signal"})
        errs = tools.validate_yaml(d, _spec())
        e = _find(errs, ErrCode.PARAM_MISSING)[0]
        assert any("sid_" in c for c in e.candidates)
        assert not any(c in ("adx14", "anchor_cost", "m_20") for c in e.candidates)

    def test_param_invalid_type(self):
        d = _valid_draft()
        d.tree["signals"][1]["conds"][1]["multiplier"] = "0.92x"
        errs = tools.validate_yaml(d, _spec())
        assert _find(errs, ErrCode.PARAM_INVALID)

    def test_unknown_layer_action(self):
        d = _valid_draft()
        d.tree["signals"][0]["action"] = {"buy": "trial", "pct_of_full": 10}
        errs = tools.validate_yaml(d, _spec())
        e = _find(errs, ErrCode.UNKNOWN_ACTION)[0]
        assert "anchor" in e.candidates

    def test_closed_multilayer_keys(self):
        d = _valid_draft()
        d.tree["signals"][0]["halt_add"] = True
        d.tree["signals"][0]["action"]["shared_cap"] = "main_cap"
        errs = tools.validate_yaml(d, _spec())
        assert len(_find(errs, ErrCode.P0_SUBSET_VIOLATION)) >= 2

    def test_exit_ungated_flagged(self):
        """退出先于持仓成立:无门控 sell 在空仓吞信号 → 指路 layers_held。"""
        d = _valid_draft()
        d.tree["signals"][1]["conds"] = [{"type": "close_below_cost", "multiplier": 0.92}]
        errs = tools.validate_yaml(d, _spec())
        e = _find(errs, ErrCode.EXIT_BEFORE_ENTRY)[0]
        assert e.where == "signals[1]" and "layers_held" in str(e.candidates)

    def test_entry_gated_flagged(self):
        """回归:买入信号被持仓门控死锁 → 静态关卡必抓(曾漏检 → 零成交,
        NO_TRADES 无定位,修复烧 6 步仍 EXHAUSTED,trace 1d6432e3d3)。"""
        d = _valid_draft()
        d.tree["signals"][0]["conds"] = [{"type": "layers_held", "layer": "anchor"},
                                         {"type": "close_above_series", "ref": "prev20_high"}]
        errs = tools.validate_yaml(d, _spec())
        e = _find(errs, ErrCode.ENTRY_GATED)[0]
        assert e.where == "signals[0]"
        assert "删除" in e.candidates[0] and "买入" in e.candidates[0]

    def test_signal_id_ref_undefined(self):
        d = _valid_draft()
        d.tree["signals"][1]["conds"][1] = {"type": "days_since", "since": "right_initial",
                                            "ge": 20}
        errs = tools.validate_yaml(d, _spec())
        e = _find(errs, ErrCode.SIGNAL_ID_REF_UNDEFINED)[0]
        assert "sid_f1" in e.candidates     # 真 id 近似给足

    def test_no_entry_signal(self):
        d = _valid_draft()
        d.tree["signals"][0]["action"] = {"sell": "clear_anchor"}
        errs = tools.validate_yaml(d, _spec())
        assert _find(errs, ErrCode.SCHEMA_VIOLATION)

    def test_duplicate_ids(self):
        d = _valid_draft()
        d.tree["signals"][1]["id"] = "sid_f1"
        errs = tools.validate_yaml(d, _spec())
        assert _find(errs, ErrCode.DUPLICATE_SIGNAL_ID)

    def test_accounts_lock(self):
        d = _valid_draft()
        d.tree["accounts"]["commission_rate"] = 0.0
        errs = tools.validate_yaml(d, _spec())
        assert _find(errs, ErrCode.P0_SUBSET_VIOLATION)

    def test_layers_wrong_name(self):
        d = _valid_draft()
        d.tree["signals"][1]["conds"][0]["layer"] = "main"
        errs = tools.validate_yaml(d, _spec())
        assert _find(errs, ErrCode.P0_SUBSET_VIOLATION)

    def test_empty_and_nested_too_deep(self):
        d = _valid_draft()
        d.tree["signals"][0]["conds"] = [{"type": "and", "conds": []}]
        assert _find(tools.validate_yaml(d, _spec()), ErrCode.EMPTY_CONDS)
        d2 = _valid_draft()
        d2.tree["signals"][0]["conds"] = [{"type": "and", "conds": [
            {"type": "and", "conds": [
                {"type": "and", "conds": [
                    {"type": "j_below", "threshold": 1}]}]}]}]
        assert _find(tools.validate_yaml(d2, _spec()), ErrCode.SCHEMA_VIOLATION)


# ---------------------------------------------------------------- judge

class TestJudge:
    def _eq(self, n=250, start_year=2023, slope=1.0):
        """n 根日历日线、单调日期、净值随斜率波动(避免 FLAT_EQUITY 误触)。"""
        from datetime import date, timedelta
        d0 = date(start_year, 1, 2)
        out = []
        for i in range(n):
            dt = d0 + timedelta(days=i)
            out.append({"date": dt.isoformat(), "equity": 100000 + i * slope})
        return out

    def test_no_trades_hard(self):
        errs = tools.judge({"trades": [], "equity": self._eq()}, _spec())
        assert _codes(errs) == [ErrCode.NO_TRADES]

    def test_no_trades_with_draft_profiles_deadlock(self):
        """回归:带草稿的 NO_TRADES 要给信号侧写与可执行候选(定位到死锁信号)。"""
        d = _valid_draft()
        d.tree["signals"][0]["conds"] = [{"type": "layers_held", "layer": "anchor"}]
        errs = tools.judge({"trades": [], "equity": self._eq()}, _spec(), d)
        e = errs[0]
        assert "signals[0](buy)" in e.msg and "layers_held" in e.msg
        assert any("删除" in c for c in e.candidates)

    def test_flat_equity_hard(self):
        t = [{"side": "BUY"}, {"side": "SELL"}]
        errs = tools.judge({"trades": t, "equity": self._eq(250, slope=0.0)}, _spec())
        assert ErrCode.FLAT_EQUITY in _codes(errs)

    def test_suspect_turnover_without_hint(self):
        t = [{"side": "BUY"}] * 600          # 600 笔 / 1 年 = 600 笔/年
        errs = tools.judge({"trades": t, "equity": self._eq(365)}, _spec())
        assert _codes(errs) == [ErrCode.SUSPECT_TURNOVER]

    def test_high_freq_hint_exempts(self):
        spec = _spec()
        spec.fragments[0].text = "做短线高频轮动"
        t = [{"side": "BUY"}] * 600
        assert tools.judge({"trades": t, "equity": self._eq(365)}, spec) == []

    def test_long_word_mismatch(self):
        spec = _spec()
        spec.fragments[0].text = "突破买入拿住不动"
        t = [{"side": "BUY"}] * 200          # 200 笔/年:>52 但 <250
        errs = tools.judge({"trades": t, "equity": self._eq(365)}, spec)
        assert _codes(errs) == [ErrCode.SUSPECT_FREQ_MISMATCH]

    def test_normal_run_passes(self):
        t = [{"side": "BUY"}] * 6
        eq = self._eq(365)
        assert tools.judge({"trades": t, "equity": eq}, _spec()) == []


# ---------------------------------------------------------------- check_data / dsl_card

class TestObservationTools:
    def test_check_data_ok_and_missing(self):
        r = tools.check_data("159516", "2023-01-01", "2023-12-31")
        assert r["ok"] and r["window_bars"] > 100
        r2 = tools.check_data("999999")
        assert not r2["ok"] and r2["error"] == ErrCode.DATA_MISSING

    def test_dsl_card_search(self):
        assert "close_below_cost" in tools.dsl_card("止损")

    def test_engine_error_where_parse(self):
        d = _valid_draft()
        assert tools._where_from_engine_msg("未知条件类型: foo", d) == "signals"


# ---------------------------------------------------------------- 真引擎冒烟(确定性零 LLM)

class TestEngineGateSmoke:
    def test_valid_draft_runs(self):
        """P0 规范形(anchor 单层满配)在真引擎上跑通且有成交。"""
        spec = _spec()
        result, errs = tools.run_backtest_gate(_valid_draft(), spec)
        assert errs == [], [e.to_dict() for e in errs]
        assert result and result["metrics"]["trade_count"] >= 1

    def test_engine_error_fed_back(self):
        d = _valid_draft()
        d.tree["signals"][0]["conds"][0]["ref"] = "nope99"     # validate 会拦;绕过直接跑
        spec = _spec()
        result, errs = tools.run_backtest_gate(d, spec)
        # 引擎对缺失 ref 返回 None 视为 False(显式失败在条件求值)→ 零成交硬伤
        assert errs and errs[0].code in (ErrCode.NO_TRADES, ErrCode.ENGINE_ERROR)


# ---------------------------------------------------------------- R4 基准对照(同期买入持有)

class TestBenchmarkBuyHold:
    #: 与 engine.yaml 同源的双边费用因子(买入端 1/((1+s)(1+c)),卖出端 (1-s)(1-c))
    from backtest_engine.main import _engine_defaults as _ed
    _D = _ed()
    _BUY_F = 1.0 / ((1 + _D["slippage_rate"]) * (1 + _D["commission_rate"]))
    _SELL_F = (1 - _D["slippage_rate"]) * (1 - _D["commission_rate"])

    def _csv(self, cache_dir, closes, dates=None, symbol="159516",
             no_open=False) -> None:
        cache_dir.mkdir(parents=True, exist_ok=True)
        ds = dates or [f"2024-01-{d:02d}" for d in range(1, len(closes) + 1)]
        rows = "\n".join(f"{d},{c},1.1,0.9,{c},100" for d, c in zip(ds, closes))
        head = "trade_date,high,low,close,volume\n" if no_open else \
            "trade_date,open,high,low,close,volume\n"
        (cache_dir / f"{symbol}_daily.csv").write_text(head + rows + "\n",
                                                        encoding="utf-8")

    @staticmethod
    def _result(equity_vals, total_return=8.0) -> dict:
        return {"metrics": {"total_return_pct": total_return},
                "equity": [{"date": f"2024-01-{i + 1:02d}", "equity": v}
                           for i, v in enumerate(equity_vals)]}

    def test_stats_curve_and_excess(self, tmp_path):
        """开盘入场+双边费用口径可复算:净收益=价格收益×买入端×卖出端因子;
        曲线首点=买入成本口径(≈0.9993),末点=净收益;策略基准等长。"""
        self._csv(tmp_path, [10.0, 11.0, 9.0, 12.0])
        b = tools._benchmark_vs_buyhold(
            self._result([100000.0, 104000.0, 101000.0, 108000.0], total_return=8.0),
            _spec(), tmp_path)
        assert b["kind"] == "buy_hold"
        assert b["total_return_pct"] == round((1.2 * self._BUY_F * self._SELL_F - 1) * 100, 2)
        assert b["max_drawdown_pct"] == round((11 - 9) / 11 * 100, 2)
        assert b["excess_return_pct"] == round(
            8.0 - (1.2 * self._BUY_F * self._SELL_F - 1) * 100, 2)
        cv = b["curve"]
        assert cv["strategy"][0] == 1.0
        assert cv["benchmark"][0] == round(self._BUY_F, 4)      # 首日=买入成本
        assert cv["benchmark"][-1] == round(1.2 * self._BUY_F * self._SELL_F, 4)
        assert len(cv["strategy"]) == len(cv["benchmark"])

    def test_window_filter(self, tmp_path):
        """区间外行不计入基准(与回测窗口同口径);窗内 <2 行 → 降级空。"""
        self._csv(tmp_path, [10.0, 11.0, 12.0],
                  dates=["2023-12-30", "2024-01-02", "2024-06-01"])
        s = _spec()
        s.start, s.end = "2024-01-01", "2024-02-01"
        assert tools._benchmark_vs_buyhold(self._result([1, 1.05, 1.1]), s, tmp_path) == {}
        s.end = "2024-06-30"
        b = tools._benchmark_vs_buyhold(self._result([1, 1.05, 1.1]), s, tmp_path)
        assert b["total_return_pct"] == round(
            (12 / 11 * self._BUY_F * self._SELL_F - 1) * 100, 2)

    def test_curve_downsample_keeps_endpoints(self, tmp_path):
        """>50 点等距下采样(≤52,保首尾);基准按比例位置对齐策略曲线。"""
        n = 300
        closes = [10.0 + i * 0.01 for i in range(n)]
        self._csv(tmp_path, closes)
        eqv = [100000.0 + i * 10.0 for i in range(n)]
        b = tools._benchmark_vs_buyhold(self._result(eqv), _spec(), tmp_path)
        cs, cb = b["curve"]["strategy"], b["curve"]["benchmark"]
        assert len(cs) <= 52 and cs[0] == 1.0
        assert cs[-1] == round(eqv[-1] / eqv[0], 4)
        assert cb[-1] == round(closes[-1] / closes[0] * self._BUY_F * self._SELL_F, 4)

    def test_missing_data_degrades_silent(self, tmp_path):
        """缺 CSV / 缺 open 列 / 收盘不足 / 权益过短 → 全部静默空(展示面不挡管线)。"""
        assert tools._benchmark_vs_buyhold(self._result([1, 1.1]), _spec(), tmp_path) == {}
        self._csv(tmp_path, [10.0, 11.0], no_open=True)          # 旧缓存无 open 列
        assert tools._benchmark_vs_buyhold(self._result([1, 1.1]), _spec(), tmp_path) == {}
        self._csv(tmp_path, [10.0])
        assert tools._benchmark_vs_buyhold(self._result([1, 1.1]), _spec(), tmp_path) == {}
        assert tools._benchmark_vs_buyhold(self._result([1.0]), _spec(), tmp_path) == {}

    def test_gate_adds_benchmark_to_metrics(self):
        """真引擎冒烟:关卡把基准并入 metrics(§4.3 基准对比落地);
        metrics_json 全量 <2000 字符——超了会被 DB 截断,历史回看 json 解析炸。"""
        result, errs = tools.run_backtest_gate(_valid_draft(), _spec())
        assert errs == [], [e.to_dict() for e in errs]
        b = result["metrics"]["benchmark"]
        assert b["kind"] == "buy_hold" and "curve" in b
        tr = result["metrics"]["total_return_pct"]
        assert b["excess_return_pct"] == round(tr - b["total_return_pct"], 2)
        from alphaprism.nl2strat.contracts import json_dumps
        assert len(json_dumps(result["metrics"])) < 2000
