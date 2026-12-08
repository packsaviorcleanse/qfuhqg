# -*- coding: utf-8 -*-
"""NL2Strat 接入盘中 · strategy_live 回归(方案 §14 的 V1-V5 / V7-V8)。

纯逻辑 + 合成日线,**不依赖网络与 LLM**:日线由 `mk_daily` 合成,
`alphaprism.fetchers.etf_kline.fetch_daily` 被替换,故本文件可离线跑。

覆盖:
- 三值判定与 Kleene 传播(V2)——含「UNKNOWN 绝不能降级为 False」(V3);
- 无状态重放可复算(V4);`yaml_hash` 失配即拒跑(V5);
- 档位原样透传(V7);触发价位不被 sanitize 误杀(V8);
- 类别落在 CATEGORY_DIRECTION 白名单内(否则 replaysim 方向统计会静默失真);
- 绑定增删与显式确认(D5 登记模式);绑定失效时静默回落内置(V1 的反面)。
"""
from __future__ import annotations

import json
from datetime import datetime

import numpy as np
import pandas as pd
import pytest

from alphaprism.nl2strat.contracts import Draft
from alphaprism.planner import strategy_live as sl
from alphaprism.planner.intraday_engine import CATEGORY_DIRECTION
from alphaprism.planner.report_schema import render_conclusion_card

# ------------------------------------------------------------------ 合成日线

SYMBOL = "159516"
TODAY = "2026-10-01"


def mk_daily(n: int = 300, seed: int = 7, last: str = "2026-09-30") -> pd.DataFrame:
    """合成日线(列名与 fetch_daily 对齐)。最后一天 = `last`,不含今日。"""
    rng = np.random.default_rng(seed)
    close = 1.0 + np.cumsum(rng.normal(0, 0.01, n))
    dates = pd.bdate_range(end=pd.Timestamp(last), periods=n).strftime("%Y-%m-%d")
    return pd.DataFrame({
        "symbol": SYMBOL, "trade_date": dates,
        "open": (close * 0.999).round(4), "high": (close * 1.006).round(4),
        "low": (close * 0.994).round(4), "close": close.round(4),
        "volume": rng.integers(1_000_000, 5_000_000, n),
        "amount": None, "turnover": None, "pct_chg": 0.0,
    })


@pytest.fixture(autouse=True)
def _offline_daily(monkeypatch):
    """把 fetch_daily 换成合成日线,让 strategy_live 全程离线。"""
    import alphaprism.fetchers.etf_kline as k

    df = mk_daily()
    monkeypatch.setattr(k, "fetch_daily", lambda *a, **kw: df.copy())


def mk_facts(price: float = 1.0) -> dict:
    return {"now": "10:30", "date": TODAY,
            "etf": {"code": SYMBOL, "name": "测试", "price": price,
                    "minute": {"price": price, "high": price * 1.002,
                               "low": price * 0.998},
                    "daily": {}, "m30": {}, "vol_ratio": 1.0},
            "index": None}


def mk_holding(cost: float = 1.0, qty: int = 1000) -> dict:
    return {"holdings": [{"symbol": SYMBOL, "cost": cost, "quantity": qty,
                          "status": "持仓"}], "total_capital": None, "cash": None}


def mk_anchors() -> dict:
    return {"anchor_price": 1.0, "breakout_add": 1.05, "breakout_src": "近20日上沿",
            "breakout_is_ma": False, "resist_band": [1.08], "resist_band_src": {},
            "pullback_add": 0.97, "pullback_zone": {"upper": 0.97, "lower": 0.95,
                                                     "upper_src": "日线M10",
                                                     "lower_src": "日线M20",
                                                     "in_zone": False, "tight": False},
            "no_pullback": False, "cut_loss": 0.95, "cut_src": "日线M20",
            "stop_loss": 0.9, "stop_src": "近20日低", "ok": True, "checks": {}}


def mk_state() -> dict:
    return {"scenario": "趋势", "state_word": "蓄势", "sub_state": None,
            "spread_pct": 1.2, "on_volume": False}


# ------------------------------------------------------------------ 策略树

TREE_COST_STOP = {
    "name": "t", "accounts": {"full_cash": 100000, "full_allocation": 0.95},
    "layers": {"anchor": 100.0}, "series": {}, "indicators": [],
    "signals": [{"id": "sid_f1", "type": "and",
                 "conds": [{"type": "close_below_cost", "multiplier": 0.92}],
                 "action": {"sell": "clear_anchor"}}],
}

TREE_VOL_BUY = {
    "name": "t", "accounts": {"full_cash": 100000, "full_allocation": 0.95},
    "layers": {"anchor": 100.0}, "series": {}, "indicators": [],
    "signals": [{"id": "sid_f2", "type": "and",
                 "conds": [{"type": "vol_ratio_above", "ref": "vol20",
                            "threshold": 1.5}],
                 "action": {"buy": "anchor", "pct_of_full": 100}}],
}

TREE_VOL_THEN_PRICE = {
    "name": "t", "accounts": {"full_cash": 100000, "full_allocation": 0.95},
    "layers": {"anchor": 100.0}, "series": {}, "indicators": [],
    "signals": [
        {"id": "sid_a", "type": "and",
         "conds": [{"type": "vol_ratio_above", "ref": "vol20", "threshold": 1.5}],
         "action": {"buy": "anchor", "pct_of_full": 100}},
        {"id": "sid_b", "type": "and",
         "conds": [{"type": "close_below_ma", "ref": "m_20"}],
         "action": {"buy": "anchor", "pct_of_full": 100}},
    ],
}


TREE_FALSE_THEN_TRUE = {
    "name": "t", "accounts": {"full_cash": 100000, "full_allocation": 0.95},
    "layers": {"anchor": 100.0}, "series": {}, "indicators": [],
    "signals": [
        {"id": "sid_a", "type": "and",
         "conds": [{"type": "close_below_ma", "ref": "m_20"}],
         "action": {"sell": "clear_anchor"}},
        {"id": "sid_b", "type": "and",
         "conds": [{"type": "close_below_ma", "ref": "m_10"}],
         "action": {"buy": "anchor", "pct_of_full": 100}},
    ],
}


def ctx_with(close: float, series: dict | None = None, volume=None) -> dict:
    return {"date": TODAY, "open": close, "close": close, "volume": volume,
            "series": series or {}, "state": {"halted": False},
            "layers": sl.PositionLayers(), "anchor_cost": 1.0}


# ------------------------------------------------------------------ V2 三值逻辑

def test_tri_volume_cond_is_unknown():
    assert sl._eval_cond_tri(ctx_with(1.0, {"vol20": 1e6}),
                             {"type": "vol_ratio_above", "ref": "vol20",
                              "threshold": 1.5}) is None


def test_tri_price_cond_is_bool():
    r = sl._eval_cond_tri(ctx_with(0.5, {"m_20": 1.0}),
                          {"type": "close_below_ma", "ref": "m_20"})
    assert r is True
    r = sl._eval_cond_tri(ctx_with(1.5, {"m_20": 1.0}),
                          {"type": "close_below_ma", "ref": "m_20"})
    assert r is False


def test_tri_and_false_beats_unknown():
    """AND:有一项明确 False 即 False —— Kleene 里 False 是吸收元。"""
    cond = {"type": "and", "conds": [{"type": "vol_ratio_above", "ref": "vol20",
                                      "threshold": 1.5},
                                     {"type": "close_below_ma", "ref": "m_20"}]}
    # close 1.5 > m_20 1.0 → close_below_ma=False;UNKNOWN AND False = False
    ctx = ctx_with(1.5, {"vol20": 1e6, "m_20": 1.0})
    assert sl._eval_cond_tri(ctx, cond) is False


def test_tri_and_true_stays_unknown():
    """AND:UNKNOWN AND True = UNKNOWN(**不得**当成 True,更不得当成 False)。"""
    cond = {"type": "and", "conds": [{"type": "vol_ratio_above", "ref": "vol20",
                                      "threshold": 1.5},
                                     {"type": "close_below_ma", "ref": "m_20"}]}
    ctx = ctx_with(0.5, {"vol20": 1e6, "m_20": 1.0})     # close_below_ma=True
    assert sl._eval_cond_tri(ctx, cond) is None


def test_tri_or_unknown_stays_unknown():
    """OR:UNKNOWN OR False = UNKNOWN。"""
    cond = {"type": "or", "conds": [{"type": "vol_ratio_above", "ref": "vol20",
                                     "threshold": 1.5},
                                    {"type": "close_below_ma", "ref": "m_20"}]}
    ctx = ctx_with(1.5, {"vol20": 1e6, "m_20": 1.0})     # close_below_ma=False
    assert sl._eval_cond_tri(ctx, cond) is None


def test_tri_or_true_wins_over_unknown():
    cond = {"type": "or", "conds": [{"type": "vol_ratio_above", "ref": "vol20",
                                      "threshold": 1.5},
                                     {"type": "close_below_ma", "ref": "m_20"}]}
    ctx = ctx_with(0.5, {"vol20": 1e6, "m_20": 1.0})
    assert sl._eval_cond_tri(ctx, cond) is True


def test_tri_or_false_when_all_false():
    cond = {"type": "or", "conds": [{"type": "close_below_ma", "ref": "m_20"},
                                     {"type": "close_below_ma", "ref": "m_10"}]}
    ctx = ctx_with(1.5, {"m_20": 1.0, "m_10": 1.0})
    assert sl._eval_cond_tri(ctx, cond) is False


def test_tri_unknown_type_raises():
    with pytest.raises(sl._sv2.StrategyError):
        sl._eval_cond_tri(ctx_with(1.0), {"type": "future_cond"})


# ------------------------------------------------------------------ V3 不误报

def test_volume_only_signal_is_unknown_not_false():
    """V3:量能条件盘中定不了 → 整条信号「无法判定」,**不得**报成「未触发」。"""
    sig, tri = sl._eval_today(TREE_VOL_BUY, ctx_with(1.0, {"vol20": 1e6}))
    assert sig is not None and sig["id"] == "sid_f2"
    assert tri is None


def test_unknown_does_not_swallow_next_signal():
    """UNKNOWN 必须停在该信号上,不能继续往下找——否则后面那条本该触发的
    规则会被前面的 UNKNOWN 吃掉(方案 §4.2 的传播纪律)。"""
    sig, tri = sl._eval_today(TREE_VOL_THEN_PRICE,
                              ctx_with(0.5, {"vol20": 1e6, "m_20": 1.0}))
    assert sig["id"] == "sid_a" and tri is None


def test_first_false_signal_is_skipped():
    """明确 False 的信号按引擎语义跳过,继续看下一条(YAML 序)。"""
    # close 0.5 > m_20 0.4 → sid_a 不成立(False);close 0.5 < m_10 1.0 → sid_b 成立
    sig, tri = sl._eval_today(TREE_FALSE_THEN_TRUE,
                              ctx_with(0.5, {"m_20": 0.4, "m_10": 1.0}))
    assert sig["id"] == "sid_b" and tri is True


def test_first_true_signal_wins_and_scan_stops():
    sig, tri = sl._eval_today(TREE_FALSE_THEN_TRUE,
                              ctx_with(0.5, {"m_20": 1.0, "m_10": 1.0}))
    assert sig["id"] == "sid_a" and tri is True


# ------------------------------------------------------------------ V4 重放可复算

def test_replay_is_deterministic():
    df = sl._daily_with_today(SYMBOL, 1.0, 1.002, 0.998, TODAY)
    table = sl._engine_main._series_table(df)
    a = sl._replay(TREE_COST_STOP, df, table, sl._layers_from_holding(mk_holding(), SYMBOL))
    b = sl._replay(TREE_COST_STOP, df, table, sl._layers_from_holding(mk_holding(), SYMBOL))
    assert a == b


def test_replay_excludes_today_bar():
    """今日 bar 未走完,不得参与重放(否则污染 prev_close/low20_close)。"""
    df = sl._daily_with_today(SYMBOL, 1.0, 1.002, 0.998, TODAY)
    assert df["trade_date"].iloc[-1] == TODAY
    assert (df["trade_date"] < TODAY).sum() == len(df) - 1


def test_daily_strips_existing_today_row():
    """腾讯/新浪日线可能已含今日行 → 必须先剥再合成,否则今日出现两次。"""
    base = mk_daily()
    with_today = pd.concat([base, pd.DataFrame([{
        "symbol": SYMBOL, "trade_date": TODAY, "open": 9.9, "high": 9.9,
        "low": 9.9, "close": 9.9, "volume": 1.0, "amount": None,
        "turnover": None, "pct_chg": 0.0}])], ignore_index=True)
    import alphaprism.fetchers.etf_kline as k
    k.fetch_daily = lambda *a, **kw: with_today.copy()      # noqa: SLF001
    df = sl._daily_with_today(SYMBOL, 1.0, 1.002, 0.998, TODAY)
    assert (df["trade_date"] == TODAY).sum() == 1
    assert float(df["close"].iloc[-1]) == 1.0


# ------------------------------------------------------------------ 绑定生命周期

def _seed_run(run_id: str, tree: dict, symbol: str = SYMBOL,
              metrics: dict | None = None) -> str:
    """往 nl2strat_run 塞一条可接入的运行记录。

    `nl2strat_run` 由 `nl2strat/trace.py` 现场建(不在 db._SCHEMA 里),而
    `trace.connect()` 默认解析到 `paths.DB_PATH` = 生产库——会绕过 conftest
    的隔离夹具。故这里在**隔离库**上执行同一份 DDL。
    """
    import yaml

    from alphaprism import db
    from alphaprism.nl2strat.contracts import RUN_TABLE_DDL

    yaml_text = yaml.safe_dump(tree, allow_unicode=True, sort_keys=False)
    intent = {"schema_version": "v1", "symbol": symbol, "symbol_name": "测试",
              "start": "2025-01-01", "end": "2026-09-30",
              "fragments": [{"fragment_id": "f1", "text": "跌破成本8%清仓",
                             "kind": "exit", "origin": "user_explicit"}]}
    conn = db.connect()
    db.init_db(conn)
    conn.executescript(RUN_TABLE_DDL)
    conn.execute(
        "INSERT OR REPLACE INTO nl2strat_run (run_id, tier, input_digest,"
        " intent_json, yaml_text, metrics_json, exit_status, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,'READY','2026-10-01 10:00:00','2026-10-01 10:00:00')",
        (run_id, "free", "d", json.dumps(intent, ensure_ascii=False), yaml_text,
         json.dumps(metrics or {}, ensure_ascii=False)))
    conn.commit()
    conn.close()
    return yaml_text


def test_no_binding_returns_none():
    assert sl.evaluate_bound_rules(SYMBOL, mk_facts(), mk_state(), mk_anchors(),
                                   {"risk_level": "正常"}, mk_holding(),
                                   datetime(2026, 10, 1, 10, 30)) is None


def test_binding_roundtrip_and_delete():
    from alphaprism import db

    _seed_run("r1", TREE_COST_STOP, metrics={"total_return_pct": 12.5})
    b, err = sl.save_binding(SYMBOL, "r1", confirmed=True)
    assert err == "" and b is not None and b.symbol == SYMBOL
    assert sl.load_binding(SYMBOL).run_id == "r1"
    assert sl.binding_matches_current_yaml(sl.load_binding(SYMBOL)) is True
    conn = db.connect()
    row = conn.execute("SELECT source, yaml_hash, confirmed_at, metrics_json"
                       " FROM strategy_binding WHERE symbol=?", (SYMBOL,)).fetchone()
    conn.close()
    assert row["source"] == "user_strategy"
    assert row["yaml_hash"] == Draft(tree=TREE_COST_STOP).yaml_hash()
    assert row["confirmed_at"]
    assert sl.delete_binding(SYMBOL) is True
    assert sl.load_binding(SYMBOL) is None
    assert sl.delete_binding(SYMBOL) is False


def test_confirmed_required():
    _seed_run("r2", TREE_COST_STOP)
    b, err = sl.save_binding(SYMBOL, "r2", confirmed=False)
    assert b is None and "确认" in err
    assert sl.load_binding(SYMBOL) is None


def test_missing_run_rejected():
    b, err = sl.save_binding(SYMBOL, "nope", confirmed=True)
    assert b is None and err


def test_paused_binding_inactive():
    from alphaprism import db

    _seed_run("r3", TREE_COST_STOP)
    sl.save_binding(SYMBOL, "r3", confirmed=True)
    conn = db.connect()
    conn.execute("UPDATE strategy_binding SET status='paused' WHERE symbol=?", (SYMBOL,))
    conn.commit()
    conn.close()
    assert sl.load_binding(SYMBOL).active is False
    assert sl.evaluate_bound_rules(SYMBOL, mk_facts(), mk_state(), mk_anchors(),
                                   {"risk_level": "正常"}, mk_holding(),
                                   datetime(2026, 10, 1, 10, 30)) is None


# ------------------------------------------------------------------ V5 失配拒跑

def test_stale_yaml_hash_blocks_execution():
    _seed_run("r4", TREE_COST_STOP)
    sl.save_binding(SYMBOL, "r4", confirmed=True)
    # 用户在策略页改了规则(同 run_id 换内容)
    _seed_run("r4", TREE_VOL_BUY)
    assert sl.binding_matches_current_yaml(sl.load_binding(SYMBOL)) is False
    ov = sl.evaluate_bound_rules(SYMBOL, mk_facts(), mk_state(), mk_anchors(),
                                 {"risk_level": "正常"}, mk_holding(),
                                 datetime(2026, 10, 1, 10, 30))
    assert ov is not None
    assert ov.state["state_word"] == sl.SW_UNKNOWN
    assert "重新接入" in ov.card["one_sentence"]


# ------------------------------------------------------------------ V7 / V8 / 契约

def test_override_passthrough_and_contract():
    _seed_run("r5", TREE_COST_STOP)
    sl.save_binding(SYMBOL, "r5", confirmed=True)
    facts = mk_facts(price=0.5)          # 现价远低于成本 1.0 → 必触发
    anchors = mk_anchors()
    ov = sl.evaluate_bound_rules(SYMBOL, facts, mk_state(), anchors,
                                 {"risk_level": "正常"}, mk_holding(),
                                 datetime(2026, 10, 1, 10, 30))
    assert ov is not None
    # V7:档位原样透传,七条不变量天然成立
    assert ov.anchors is anchors
    # 触发的是卖出规则
    assert ov.verdict.tri is True
    assert "sell" in ov.verdict.action
    assert ov.state["state_word"] == sl.SW_TRIGGER_SELL
    # 类别必须落在 CATEGORY_DIRECTION(否则 replaysim 方向统计失真)
    assert ov.card["signal_type"] in CATEGORY_DIRECTION
    # 结论卡可被既有渲染器直接渲染
    md = render_conclusion_card(ov.card)
    assert "结论卡" in md and "清仓" in md


def test_trigger_price_from_user_rule():
    _seed_run("r6", TREE_COST_STOP)
    sl.save_binding(SYMBOL, "r6", confirmed=True)
    ov = sl.evaluate_bound_rules(SYMBOL, mk_facts(price=0.5), mk_state(), mk_anchors(),
                                 {"risk_level": "正常"}, mk_holding(),
                                 datetime(2026, 10, 1, 10, 30))
    # 成本 1.0 × 0.92 = 0.92,数字来自用户规则参数,不是模型编的
    assert ov.verdict.trigger_price == pytest.approx(0.92, abs=1e-3)
    assert "持仓成本" in ov.verdict.price_src
    assert "0.920" in ov.rules_md


def test_rules_md_whitelists_price_for_sanitize():
    """V8:sanitize_v2 的价位白名单来自 snapshot_md,策略价位必须在里面。"""
    from alphaprism.planner.intraday_engine import sanitize_v2

    _seed_run("r7", TREE_COST_STOP)
    sl.save_binding(SYMBOL, "r7", confirmed=True)
    ov = sl.evaluate_bound_rules(SYMBOL, mk_facts(price=0.5), mk_state(), mk_anchors(),
                                 {"risk_level": "正常"}, mk_holding(),
                                 datetime(2026, 10, 1, 10, 30))
    snapshot_md = ("## 盘面状态(程序输出,LLM 不得修改)\n"
                   "| 项目 | 值 |\n|---|---|\n") + ov.rules_md
    text = "你的规则触发了,跌破 0.920 按你的策略清仓卖出。"
    _out, degraded, issues = sanitize_v2(text, snapshot_md, ov.state, ov.anchors,
                                          ov.catalyst)
    assert not any("价位不在白名单" in i for i in issues), issues
    assert degraded is False


def test_state_word_outside_builtin_vocab():
    """自定义状态词不得落进内置五级场景词表——否则会被读成系统判定。"""
    from alphaprism.planner.intraday_engine import suggest_category

    for sw in (sl.SW_TRIGGER_BUY, sl.SW_TRIGGER_SELL, sl.SW_UNKNOWN, sl.SW_IDLE):
        assert sw not in ("破位退出", "超跌试多", "右侧初现", "变盘前兆",
                          "区间震荡", "左侧观望", "蓄势", "右侧确认")
        # 内置映射对未知状态词回落「观望」,证明它不会被误认成内置语义
        assert suggest_category("", {"state_word": sw}) == "观望"


def test_volume_signal_surfaces_unknown_not_silence():
    _seed_run("r8", TREE_VOL_BUY)
    sl.save_binding(SYMBOL, "r8", confirmed=True)
    ov = sl.evaluate_bound_rules(SYMBOL, mk_facts(price=1.0), mk_state(), mk_anchors(),
                                 {"risk_level": "正常"}, mk_holding(),
                                 datetime(2026, 10, 1, 10, 30))
    assert ov.verdict.tri is None
    assert ov.state["state_word"] == sl.SW_UNKNOWN
    assert ov.card["signal_type"] == sl.CAT_UNKNOWN
    assert "定不了" in ov.card["one_sentence"]
    assert "无法判定" in ov.rules_md


def test_idle_when_no_signal_fires():
    """现价高于止损线、且策略只含一条已不成立的规则 → 未触发。"""
    tree = {"name": "t", "series": {}, "indicators": [],
            "signals": [{"id": "sid_z", "type": "and",
                         "conds": [{"type": "close_below_cost", "multiplier": 0.5}],
                         "action": {"sell": "clear_anchor"}}]}
    _seed_run("r9", tree)
    sl.save_binding(SYMBOL, "r9", confirmed=True)
    ov = sl.evaluate_bound_rules(SYMBOL, mk_facts(price=1.2), mk_state(), mk_anchors(),
                                 {"risk_level": "正常"}, mk_holding(),
                                 datetime(2026, 10, 1, 10, 30))
    assert ov.verdict.tri is False
    assert ov.state["state_word"] == sl.SW_IDLE
    assert ov.card["signal_type"] == sl.CAT_IDLE
    assert ov.card["trigger"] == {}


def test_idle_never_leaks_placeholder(monkeypatch):
    """回归:所有信号都不成立时 `sig=None`,此前会掉进占位串
    「（规则文本未取到）」并直接显示给用户——未触发态必须按策略整体措辞,
    且要告诉用户"在盯什么条件",否则"没触发"是个黑盒。"""
    tree = {"name": "t", "series": {}, "indicators": [],
            "signals": [{"id": "sid_z", "type": "and",
                         "conds": [{"type": "close_below_cost", "multiplier": 0.5}],
                         "action": {"sell": "clear_anchor"}}]}
    _seed_run("r13", tree)
    sl.save_binding(SYMBOL, "r13", confirmed=True)
    ov = sl.evaluate_bound_rules(SYMBOL, mk_facts(price=1.2), mk_state(), mk_anchors(),
                                 {"risk_level": "正常"}, mk_holding(),
                                 datetime(2026, 10, 1, 10, 30))
    one = ov.card["one_sentence"]
    assert "规则文本未取到" not in one
    assert "（" not in one and ")" not in one      # 占位串形态
    assert one == "规则尚未触发"
    # 未触发也要说清在盯什么条件
    assert "触发条件" in ov.rules_md
    assert "收盘≤持仓成本×0.5" in ov.rules_md


def test_multi_signal_idle_lists_all_watched(monkeypatch):
    """两条规则都不成立 → 两条触发条件都要列出来。"""
    tree = {"name": "t", "series": {}, "indicators": [],
            "signals": [
                # 合成日线的 m_20 ≈ 1.0,price=1.2 在其上方 → close_below_ma 不成立
                {"id": "sid_a", "type": "and",
                 "conds": [{"type": "close_below_ma", "ref": "m_20"}],
                 "action": {"buy": "anchor", "pct_of_full": 100}},
                {"id": "sid_b", "type": "and",
                 "conds": [{"type": "close_below_cost", "multiplier": 0.92}],
                 "action": {"sell": "clear_anchor"}},
            ]}
    _seed_run("r14", tree)
    sl.save_binding(SYMBOL, "r14", confirmed=True)
    ov = sl.evaluate_bound_rules(SYMBOL, mk_facts(price=1.2), mk_state(), mk_anchors(),
                                 {"risk_level": "正常"}, mk_holding(),
                                 datetime(2026, 10, 1, 10, 30))
    assert ov.verdict.tri is False
    assert "触发条件" in ov.rules_md
    assert "收盘低于" in ov.rules_md and "收盘≤持仓成本×0.92" in ov.rules_md


def test_buy_signal_category_is_up():
    tree = {"name": "t", "series": {}, "indicators": [],
            "signals": [{"id": "sid_b", "type": "and",
                         "conds": [{"type": "close_below_ma", "ref": "m_20"}],
                         "action": {"buy": "anchor", "pct_of_full": 100}}]}
    _seed_run("r10", tree)
    sl.save_binding(SYMBOL, "r10", confirmed=True)
    df = sl._daily_with_today(SYMBOL, 0.5, 0.501, 0.499, TODAY)
    m20 = float(sl._engine_main._series_table(df)["m_20"].iloc[-1])
    ov = sl.evaluate_bound_rules(SYMBOL, mk_facts(price=m20 * 0.99), mk_state(),
                                 mk_anchors(), {"risk_level": "正常"}, mk_holding(),
                                 datetime(2026, 10, 1, 10, 30))
    assert ov.verdict.tri is True
    assert ov.state["state_word"] == sl.SW_TRIGGER_BUY
    assert CATEGORY_DIRECTION[ov.card["signal_type"]] == "up"
    # 买入只报「触发」,执行时点由策略语义决定(收盘判定→次日开盘)
    assert "明日开盘" in ov.card["time_sensitivity"]


def test_short_daily_falls_back():
    """历史不足 → 返回 None 走内置,不猜。"""
    import alphaprism.fetchers.etf_kline as k
    k.fetch_daily = lambda *a, **kw: mk_daily(n=5).copy()   # noqa: SLF001
    _seed_run("r11", TREE_COST_STOP)
    sl.save_binding(SYMBOL, "r11", confirmed=True)
    assert sl.evaluate_bound_rules(SYMBOL, mk_facts(), mk_state(), mk_anchors(),
                                   {"risk_level": "正常"}, mk_holding(),
                                   datetime(2026, 10, 1, 10, 30)) is None


def test_exception_falls_back_silently(monkeypatch):
    """增强面永不阻断盘中快照:求值抛异常必须静默回落内置。"""
    _seed_run("r12", TREE_COST_STOP)
    sl.save_binding(SYMBOL, "r12", confirmed=True)

    def boom(*a, **kw):
        raise RuntimeError("模拟策略求值炸了")

    monkeypatch.setattr(sl, "_replay", boom)
    assert sl.evaluate_bound_rules(SYMBOL, mk_facts(), mk_state(), mk_anchors(),
                                   {"risk_level": "正常"}, mk_holding(),
                                   datetime(2026, 10, 1, 10, 30)) is None


def test_layers_from_holding_uses_real_position():
    layers = sl._layers_from_holding(mk_holding(cost=1.23, qty=500), SYMBOL)
    assert layers.anchor == 500
    assert layers.anchor_cost == pytest.approx(1.23)
    assert layers.shares("anchor") == 500
    # 无持仓 → 空仓,close_below_cost 因此不成立(引擎要求 anchor_cost>0)
    assert sl._layers_from_holding({"holdings": []}, SYMBOL).anchor == 0