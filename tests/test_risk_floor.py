# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""NL2Strat 接入盘中 · 风控底座(方案 §10 / §12 M3)。

底座不是新机制:个股已验证的 R3/R4 本来就是 `_CONDS` 的 `close_below_rolling`,
`low20_close`/`low250_close` 本来就是 `_series_table` 的两列。这里锁住的是
**裁决语义**与**口径**,不是判定本身。

合成日线两种形态:
- `decline`:单调下行 → R3/R4 同时成立 → 必须报更严重的 R4(顺序即严重度)
- `recover`:先深跌后长期上行 → 只破 20日低 → 只报 R3
"""
from __future__ import annotations

import json
from datetime import datetime

import numpy as np
import pandas as pd
import pytest

from alphaprism import db
from alphaprism.nl2strat.contracts import RUN_TABLE_DDL
from alphaprism.planner import strategy_live as sl
from alphaprism.planner.intraday_engine import CATEGORY_DIRECTION

SYMBOL = "159516"
TODAY = "2026-10-01"
COST = 1.00


# ------------------------------------------------------------------ 合成日线

def mk_etf_daily(kind="decline", n=320, seed=31):
    if kind == "decline":
        # 单调下行:最后一根收盘是近250日最低收盘 → R4 与 R3 同时成立
        close = 1.0 * (1 - 0.004) ** np.arange(n)
    else:
        # 先深跌后长期上行:当前只可能破 20日低,不可能破 250日低
        half = n // 3
        down = 1.0 * (1 - 0.006) ** np.arange(half)
        up = down[-1] * (1.006) ** np.arange(n - half)
        close = np.concatenate([down, up])
    dates = pd.bdate_range(end="2026-09-30", periods=n).strftime("%Y-%m-%d")
    return pd.DataFrame({"symbol": SYMBOL, "trade_date": dates,
                         "open": (close * .999).round(4), "high": (close * 1.002).round(4),
                         "low": (close * .998).round(4), "close": close.round(4),
                         "volume": 1_000_000})


def _breakout_low(kind="decline"):
    """今日现价取到足以击穿底座阈值的位置。

    必须走 `_daily_with_today`:阈值读自**含今日合成行**那张表的最后一行。
    直接在原始日线上算会少算最新一根(单调下行序列里最新的那根正是最低的),
    拿到偏高的阈值 → 判定不成立。
    """
    from backtest_engine.main import _series_table

    df = sl._daily_with_today(SYMBOL, 1.0, 1.0, 1.0, TODAY)
    tbl = _series_table(df)
    return (round(float(tbl["low250_close"].iloc[-1]) * 0.999, 6),
            round(float(tbl["low20_close"].iloc[-1]) * 0.999, 6))


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    import alphaprism.fetchers.etf_kline as k
    import alphaprism.planner.intraday as it

    state = {"df": mk_etf_daily(), "price": None}
    # ⚠️ 两处都要 patch:`strategy_live._daily_source` 是函数内 import(读模块
    # 属性,patch k 即可),而 `intraday` 顶层 `from ..fetchers import fetch_daily`
    # 已把原函数绑进自己命名空间(patch 模块属性**不会**影响它)。漏掉后者会
    # 直接打真实网络(测试里表现为腾讯 501)。
    monkeypatch.setattr(k, "fetch_daily", lambda *a, **kw: state["df"].copy())
    monkeypatch.setattr(it, "fetch_daily", lambda *a, **kw: state["df"].copy())
    monkeypatch.setattr(it, "fetch_30m", lambda *a, **kw: pd.DataFrame())
    monkeypatch.setattr(it, "fetch_minute", lambda *a, **kw: pd.DataFrame())
    monkeypatch.setattr(it, "fetch_orderbook", lambda *a, **kw: {})
    monkeypatch.setattr(it, "fetch_etf_fund_flow", lambda *a, **kw: {})
    monkeypatch.setattr(it, "fetch_name", lambda s: "测试ETF")
    monkeypatch.setattr(it, "_fetch_index", lambda now: None)
    monkeypatch.setattr(it, "_llm_chat", lambda *a, **kw: "")
    return state


def _set_price(state, price):
    """把现价注入合成 minute(快照与底座读同一个数)。"""
    import alphaprism.fetchers.etf_kline as k
    import alphaprism.planner.intraday as it

    df = pd.DataFrame({"symbol": SYMBOL, "ts": [f"{TODAY} 10:30"],
                       "price": [price], "vol": [1.0], "amount": [1.0],
                       "avg_price": [price], "prev_close": [price * 1.01]})
    k.fetch_minute = lambda *a, **kw: df.copy()      # noqa: SLF001
    it.fetch_minute = lambda *a, **kw: df.copy()     # noqa: SLF001
    state["price"] = price


def mk_facts(price, kind="decline"):
    return {"now": "10:30", "date": TODAY,
            "etf": {"code": SYMBOL, "name": "测试", "price": price,
                    "minute": {"price": price, "high": price * 1.001,
                               "low": price * 0.999},
                    "daily": {}, "m30": {}, "vol_ratio": 1.0},
            "index": None}


def mk_card(category="买入", sentence="建议买入"):
    return {"one_sentence": sentence, "signal_type": category,
            "time_sensitivity": "当日收盘", "priority": "程序",
            "trigger": {"verb": "站上", "price_level": "1.100",
                        "confirm": "放量", "action": category},
            "invalidation": {"verb": "跌破", "price_level": "0.950",
                             "source": "减仓档", "action": "减仓"}}


def mk_state(word="右侧初现"):
    return {"scenario": "趋势", "state_word": word, "sub_state": None,
            "spread_pct": 1.0, "on_volume": True}


NOW = datetime(2026, 10, 1, 10, 30)


# ------------------------------------------------------------------ 适用范围

def test_floor_only_for_etf():
    assert sl.floor_applies("159516") is True
    assert sl.floor_applies("512890") is True
    assert sl.floor_applies("688256") is False        # 个股已有独立风控
    assert sl.floor_applies("600795") is False


def test_floor_tree_is_r3_r4_native_conditions():
    """底座必须就是 R3/R4 那两个原生条件(不是另写一套)。"""
    from backtest_engine.core import strategy_v2 as sv2

    ids = [s["id"] for s in sl.FLOOR_TREE["signals"]]
    assert ids == ["rf_r4", "rf_r3"]                  # 严重在前
    refs = [s["conds"][0]["ref"] for s in sl.FLOOR_TREE["signals"]]
    assert refs == ["low250_close", "low20_close"]
    for s in sl.FLOOR_TREE["signals"]:
        assert s["conds"][0]["type"] in sv2._CONDS    # 走同一个注册表


# ------------------------------------------------------------------ 判定

def test_floor_silent_when_price_normal(_offline):
    _offline["df"] = mk_etf_daily("recover")
    _offline["price"] = float(mk_etf_daily("recover")["close"].iloc[-1])
    f = sl.evaluate_risk_floor(SYMBOL, mk_facts(_offline["price"], "recover"), NOW)
    assert f is not None and f.fired is False


def test_r4_wins_when_both_fire(_offline):
    _offline["df"] = mk_etf_daily("decline")
    px, p250 = _breakout_low("decline")
    f = sl.evaluate_risk_floor(SYMBOL, mk_facts(px, "decline"), NOW)
    assert f.fired is True
    assert f.signal_id == "rf_r4" and f.level == "严重"
    # 阈值就是序列表里那一列的当日值,不另算
    assert f.threshold == pytest.approx(p250, abs=1e-3)


def test_r3_only_when_250_intact(_offline):
    _offline["df"] = mk_etf_daily("recover")
    _, p20 = _breakout_low("recover")
    f = sl.evaluate_risk_floor(SYMBOL, mk_facts(p20, "recover"), NOW)
    assert f.fired is True
    assert f.signal_id == "rf_r3" and f.level == "风险"
    assert f.rule == "跌破近20日最低收盘"


def test_floor_none_for_stock_code(_offline):
    assert sl.evaluate_risk_floor("688256", {"price": 10.0}, NOW) is None


def test_floor_threshold_note_explains_caliber(_offline):
    """底座用「最低收盘」,关键价位表用「最低价」——必须自己说清,不许混称。"""
    _offline["df"] = mk_etf_daily("decline")
    px, _ = _breakout_low("decline")
    f = sl.evaluate_risk_floor(SYMBOL, mk_facts(px, "decline"), NOW)
    assert "最低收盘" in f.threshold_note
    assert "最低价" in f.threshold_note
    assert "不是同一个数" in f.threshold_note


# ------------------------------------------------------------------ 强度阶梯

def _fired(sig="rf_r3", level="风险", th=0.95):
    return sl.Floor(fired=True, tri=True, signal_id=sig, rule="跌破近20日最低收盘",
                    level=level, ref="low20_close", threshold=th,
                    threshold_note="底座用「最低收盘」口径且不含当日，"
                                    "与关键价位表的「近20日低」不是一个数")


def test_l0_only_reports_keeps_direction():
    g = sl.apply_floor_gate("买入", mk_card(), mk_state(), _fired(),
                            level=sl.LEVEL_PROMPT)
    assert g.active is True
    assert g.blocked_add is False and g.forced_sell is False
    assert g.category == "买入"            # 方向不动
    assert "风控底座" in g.note


def test_l1_blocks_add_only():
    g = sl.apply_floor_gate("买入", mk_card(), mk_state(), _fired(),
                            level=sl.LEVEL_BLOCK_ADD)
    assert g.blocked_add is True
    assert g.category == "等待确认"
    assert CATEGORY_DIRECTION[g.category] is None    # 不给方向
    assert g.card["one_sentence"] == "风控底座:跌破近20日最低收盘（0.950），已暂停新增"
    assert g.card["trigger"] == {} and g.card["invalidation"] == {}
    assert g.state["state_word"] == sl.SW_FLOOR_BLOCK


@pytest.mark.parametrize("cat", sorted(sl.DOWN_CATEGORIES))
def test_l1_never_blocks_exit(cat):
    """D7 铁律:风控底座管「进」不管「出」,卖出类一律照常。"""
    g = sl.apply_floor_gate(cat, mk_card(cat), mk_state(), _fired(),
                            level=sl.LEVEL_BLOCK_ADD)
    assert g.blocked_add is False
    assert g.category == cat


@pytest.mark.parametrize("cat", ["观望", "持有", "等待确认"])
def test_l1_leaves_neutral_directions(cat):
    g = sl.apply_floor_gate(cat, mk_card(cat), mk_state(), _fired(),
                            level=sl.LEVEL_BLOCK_ADD)
    assert g.category == cat
    assert g.blocked_add is False


def test_l1_conflict_with_user_strategy_is_spread_open():
    """与用户策略冲突 → 把两条规则原样摊开,由用户裁决,系统不判谁对。"""
    g = sl.apply_floor_gate("买入", mk_card(), mk_state(), _fired(),
                            user_label="跌破前低就加仓", level=sl.LEVEL_BLOCK_ADD)
    assert g.blocked_add is True
    assert "跌破前低就加仓" in g.conflict
    assert "风控底座" in g.conflict
    assert "由你决定" in g.conflict
    # 系统没有替用户选边:既没说"照策略执行"也没说"照底座执行"
    assert "建议执行" not in g.conflict and "应该" not in g.conflict


def test_l2_forces_sell_when_explicitly_enabled():
    g = sl.apply_floor_gate("观望", mk_card("观望"), mk_state(), _fired(),
                            level=sl.LEVEL_FORCE_SELL)
    assert g.forced_sell is True
    assert g.category == "减仓"
    assert CATEGORY_DIRECTION["减仓"] == "down"


def test_l2_does_not_double_down_on_sell():
    g = sl.apply_floor_gate("清仓", mk_card("清仓"), mk_state(), _fired(),
                            level=sl.LEVEL_FORCE_SELL)
    assert g.forced_sell is False
    assert g.category == "清仓"


def test_no_floor_passthrough_identical_objects():
    card, state = mk_card(), mk_state()
    g = sl.apply_floor_gate("买入", card, state, None)
    assert g.category == "买入" and g.active is False
    assert g.card == card and g.state is not state and g.state == state


def test_not_fired_passthrough():
    g = sl.apply_floor_gate("买入", mk_card(), mk_state(),
                            sl.Floor(fired=False), level=sl.LEVEL_FORCE_SELL)
    assert g.active is False and g.category == "买入"


def test_floor_level_from_cfg_bounds():
    from alphaprism.config import Config

    cfg = Config()
    assert sl.floor_level_of(cfg) == sl.LEVEL_BLOCK_ADD      # 缺省 L1
    assert sl.floor_enabled(cfg) is True


def test_floor_note_md_content():
    g = sl.apply_floor_gate("买入", mk_card(), mk_state(), _fired(),
                            user_label="x", level=sl.LEVEL_BLOCK_ADD)
    md = sl.floor_note_md(g)
    assert "风控底座生效" in md and "已暂停新增" in md
    assert "卖出类操作不受影响" in md
    assert "由你决定" in md
    assert "不是一个数" in md
    assert sl.floor_note_md(sl.apply_floor_gate("买入", mk_card(), mk_state(),
                                                None)) == ""


# ------------------------------------------------------------------ 端到端

def _seed_bind(client, tree=None):
    import yaml

    tree = tree or {
        "name": "t", "accounts": {"full_cash": 100000, "full_allocation": 0.95},
        "layers": {"anchor": 100.0}, "series": {}, "indicators": [],
        "signals": [{"id": "sid_f1", "type": "and",
                     "conds": [{"type": "close_below_cost", "multiplier": 0.92}],
                     "action": {"sell": "clear_anchor"}}]}
    conn = db.connect()
    db.init_db(conn)
    conn.executescript(RUN_TABLE_DDL)
    conn.execute("INSERT OR REPLACE INTO holdings (symbol,name,cost,quantity,status)"
                 " VALUES (?,?,?,?,?)", (SYMBOL, "测试", COST, 1000, "持仓"))
    conn.execute(
        "INSERT OR REPLACE INTO nl2strat_run (run_id,tier,input_digest,intent_json,"
        "yaml_text,metrics_json,exit_status,created_at,updated_at)"
        " VALUES ('f1','free','d',?,?,?,'READY','2026-10-01 10:00:00','2026-10-01 10:00:00')",
        (json.dumps({"schema_version": "v1", "symbol": SYMBOL,
                     "symbol_name": "测试", "start": "2025-01-01", "end": "2026-09-30",
                     "fragments": [{"fragment_id": "f1", "text": "跌破成本8%清仓",
                                    "kind": "stop", "origin": "user_explicit"}]},
                    ensure_ascii=False),
         yaml.safe_dump(tree, allow_unicode=True, sort_keys=False),
         json.dumps({"total_return_pct": 5.0, "max_drawdown_pct": -8.0})))
    conn.commit()
    conn.close()


@pytest.fixture()
def client(_offline):
    from alphaprism.web.app import create_app

    app = create_app()
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c



def test_e2e_floor_active_archives_risk_floor(client, _offline):
    """底座命中且无用户策略 → 归档 source=risk_floor(不是 builtin)。"""
    _offline["df"] = mk_etf_daily("decline")
    px, _ = _breakout_low("decline")
    _set_price(_offline, px)
    r = client.get(f"/api/snapshot/tech/facts?code={SYMBOL}").get_json()
    assert r["ok"] and r["floor"]["active"] is True
    assert r["floor"]["level"] == "严重"
    # 底座信息必须**回传给界面**(事实表是纯客观的,底座行不能塞进去)
    assert "风控底座" in r["floor"]["note"]
    assert "跌破近250日最低收盘" in r["floor"]["note"]
    assert "不是同一个数" in r["floor"]["threshold_note"]
    conn = db.connect()
    row = conn.execute("SELECT source FROM advice_archive WHERE symbol=?",
                       (SYMBOL,)).fetchone()
    conn.close()
    assert row["source"] == "risk_floor"


def test_e2e_floor_does_not_override_user_strategy_source(client, _offline):
    """底座 + 用户策略同时存在 → source 仍是 user_strategy,底座状态另记。"""
    _offline["df"] = mk_etf_daily("decline")
    px, _ = _breakout_low("decline")
    _set_price(_offline, px)
    _seed_bind(client)
    client.post("/api/strategy/binding",
                json={"code": SYMBOL, "run_id": "f1", "confirmed": True})
    r = client.get(f"/api/snapshot/tech/facts?code={SYMBOL}").get_json()
    assert r["source"] == "user_strategy"
    assert r["floor"]["active"] is True
    # 用户策略是清仓(卖出)→ 底座不否决(D7),方向保持
    assert r["signal"]["signal_type"] == "清仓"
    assert r["floor"]["blocked_add"] is False
    conn = db.connect()
    row = conn.execute("SELECT source, run_id FROM advice_archive WHERE symbol=?",
                       (SYMBOL,)).fetchone()
    conn.close()
    assert row["source"] == "user_strategy" and row["run_id"] == "f1"


def test_e2e_floor_silent_when_off(client, _offline):
    _offline["df"] = mk_etf_daily("recover")
    last = float(mk_etf_daily("recover")["close"].iloc[-1])
    _set_price(_offline, last)
    r = client.get(f"/api/snapshot/tech/facts?code={SYMBOL}").get_json()
    assert r["floor"]["active"] is False
    conn = db.connect()
    row = conn.execute("SELECT source FROM advice_archive WHERE symbol=?",
                       (SYMBOL,)).fetchone()
    conn.close()
    assert row["source"] == "builtin"


# ------------------------------------------------------------------ 闭环

def test_source_layer_stats_and_api(client):
    """按来源分层的应验率:闭环(方案 §12 M3)。"""
    conn = db.connect()
    db.init_db(conn)
    conn.execute("DELETE FROM advice_verification")
    conn.execute("DELETE FROM advice_archive")
    for i, (src, cat) in enumerate([("builtin", "买入"), ("builtin", "买入"),
                                    ("user_strategy", "清仓"),
                                    ("risk_floor", "减仓")], start=1):
        cur = conn.execute(
            "INSERT INTO advice_archive (trade_date,symbol,created_at,anchor_price,"
            " scenario,state_word,risk_level,category,advice_md,snapshot_md,degraded,"
            " source,run_id) VALUES (?,?,?,?,?,?,?,?,?,?,0,?,?)",
            (f"2026-09-0{i}", SYMBOL, "10:30", 1.0, "s", "w", "正常", cat,
             "md", "snap", src, "r1" if src == "user_strategy" else ""))
        conn.execute(
            "INSERT INTO advice_verification (archive_id,n_day,outcome,move_pct,"
            " direction_correct) VALUES (?,5,?,?,?)",
            (cur.lastrowid, "应验" if i % 2 else "未应验", 3.0,
             1 if i % 2 else 0))
    conn.commit()
    conn.close()

    r = client.get("/api/verify/by-source?n_day=5").get_json()
    assert r["ok"] and r["n_day"] == 5
    by = {s["category"]: s for s in r["stats"]}
    assert set(by) == {"builtin", "user_strategy", "risk_floor"}
    assert by["builtin"]["n"] == 2 and by["builtin"]["hit_rate"] == 50.0
    assert by["user_strategy"]["hit_rate"] == 100.0
    assert by["risk_floor"]["hit_rate"] == 0.0
    assert all(s["small_sample"] is True for s in r["stats"])   # 样本<10 只展示
    # 报告把三个来源分别标名,不混为一谈
    for name in ("系统内置", "用户连接的策略", "风控底座"):
        assert name in r["report"]
    assert "不是一个一回事" not in r["report"]


def test_source_layer_backfills_null_to_builtin():
    """老库若仍有 NULL source,统计口径必须落 builtin 而非"未知"。"""
    from alphaprism.planner.advice_verify import advice_verification_stats

    conn = db.connect()
    db.init_db(conn)
    conn.execute("DELETE FROM advice_verification")
    conn.execute("DELETE FROM advice_archive")
    cur = conn.execute(
        "INSERT INTO advice_archive (trade_date,symbol,created_at,anchor_price,"
        " scenario,state_word,risk_level,category,advice_md,snapshot_md,degraded)"
        " VALUES ('2026-09-01',?, '10:30',1.0,'s','w','正常','买入','md','snap',0)",
        (SYMBOL,))
    conn.execute("UPDATE advice_archive SET source=NULL WHERE id=?",
                 (cur.lastrowid,))
    conn.execute("INSERT INTO advice_verification (archive_id,n_day,outcome)"
                 " VALUES (?,5,'应验')", (cur.lastrowid,))
    conn.commit()
    conn.close()
    stats = advice_verification_stats(5, layer="source")
    assert [s["category"] for s in stats] == ["builtin"]
