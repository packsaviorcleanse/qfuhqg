# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""NL2Strat 接入盘中 · 个股链路(M2)。

个股与 ETF 的取数形状完全不同:facts 平铺在顶层(qt 快照)、日线来自
`data/kline_cache/{code}_daily.csv` 而非 `fetch_daily`。本文件把这三条
都换成合成桩,故可离线跑。

重点覆盖:
- **可成交性**(方案 §13.1,M2 的核心增量):涨停买不进 / 跌停卖不掉 / 停牌,
  以及"触发但成交不了 → 不给方向"(类别落等待确认,CATEGORY_DIRECTION 映射 None,
  盘后验证不会把没成交的信号当一次真实加减仓统计方向对错);
- **免责声明不丢**:个股买卖表述的合规边界,接管建议时必须原样保留;
- 风险监控的事实与轨迹**不被策略方向覆盖**(风险是事实,方向是判断);
- 绑定生效时分析卡转纯程序输出,不经 LLM(否则必然与快照卡自相矛盾);
- 无绑定时逐字段回归(个股模式零变化)。
"""
from __future__ import annotations

import json
from datetime import datetime

import numpy as np
import pandas as pd
import pytest

from alphaprism import db
from alphaprism.nl2strat.contracts import RUN_TABLE_DDL
from alphaprism.planner.intraday_engine import CATEGORY_DIRECTION

SYMBOL = "688256"          # 科创板 → stock_type 判个股
RUN_ID = "stk1"
COST = 100.0

#: 跌破成本8%清仓(个股最典型的用户规则)
TREE_STOP = {
    "name": "t", "accounts": {"full_cash": 100000, "full_allocation": 0.95},
    "layers": {"anchor": 100.0}, "series": {}, "indicators": [],
    "signals": [
        {"id": "sid_f1", "type": "and",
         "conds": [{"type": "and", "conds": [
             {"type": "layers_held", "layer": "anchor"},
             {"type": "close_below_cost", "multiplier": 0.92}]}],
         "action": {"sell": "clear_anchor"}},
    ],
}

#: 站上前20日高点全仓买入(突破日最容易涨停 → 买不进的那一类)
TREE_BUY = {
    "name": "t", "accounts": {"full_cash": 100000, "full_allocation": 0.95},
    "layers": {"anchor": 100.0}, "series": {}, "indicators": [],
    "signals": [
        {"id": "sid_f1", "type": "and",
         "conds": [{"type": "cross_above_series", "ref": "prev20_high"}],
         "action": {"buy": "anchor", "pct_of_full": 100}},
    ],
}


def _daily(n=300, seed=23, base=100.0):
    """个股日线(列名同 stock_fetch:trade_date/open/high/low/close/volume)。"""
    rng = np.random.default_rng(seed)
    close = base * (1 + np.cumsum(rng.normal(0, 0.008, n)))
    dates = pd.bdate_range(end="2026-09-30", periods=n).strftime("%Y-%m-%d")
    return pd.DataFrame({"symbol": SYMBOL, "trade_date": dates,
                         "open": (close * .999).round(3), "high": (close * 1.005).round(3),
                         "low": (close * .995).round(3), "close": close.round(3),
                         "volume": rng.integers(100_000, 900_000, n)})


def _qt(price, *, at_up=False, at_down=False, suspended=False,
        prev_close=None, limit_up=None, limit_down=None):
    """合成 qt 快照(stock_qt._parse_qt_reply 的字段集合)。"""
    prev = prev_close if prev_close is not None else price
    return {"name": "测试股份", "price": price, "prev_close": prev,
            "open": prev, "high": max(price, prev), "low": min(price, prev),
            "volume_hand": 0 if suspended else 12345,
            "limit_up": limit_up, "limit_down": limit_down,
            "suspended": suspended, "at_limit_up": at_up,
            "at_limit_down": at_down, "time": "20261001103000",
            "pct_chg": round((price / prev - 1) * 100, 2),
            "turnover_pct": 1.2, "amplitude_pct": 2.0}


@pytest.fixture(autouse=True)
def _offline(monkeypatch, tmp_path):
    """qt 快照 + 个股日线全部换成合成;**禁止真实网络**。

    ⚠️ 必须 patch `stock_fetch.ensure_stock_cache` 本身,而不是只 patch
    `stock_risk._engine_cache_path`——后者不是 `strategy_live` 读日线的入口。
    漏掉的后果:个股日线走真实 `data/kline_cache` / 真实网络,测试能过但
    根本没测到东西(实测踩过:缓存首日晚于完整性阈值 → 触发重拉 → 501)。
    """
    import alphaprism.fetchers.stock_qt as sq
    import alphaprism.planner.stock_risk as sr

    def _no_network(*a, **kw):
        raise AssertionError("测试里不应打真实网络(个股日线/快照都应走桩)")

    cache = tmp_path / "kline_cache"
    cache.mkdir()
    (cache / f"{SYMBOL}_daily.csv").write_text(
        _daily().to_csv(index=False), encoding="utf-8")
    monkeypatch.setattr("backtest_engine.stock_fetch.ensure_stock_cache",
                        lambda code, start="": _daily())
    monkeypatch.setattr("backtest_engine.stock_fetch.fetch_stock_daily",
                        _no_network)

    state = {"snap": _qt(COST * 0.85)}   # 默认已跌破成本8% → 止损规则成立
    monkeypatch.setattr(sq, "fetch_stock_snapshot",
                        lambda codes: {c: state["snap"] for c in codes})
    monkeypatch.setattr(sr, "_ensure_cache", lambda code: None)
    monkeypatch.setattr(sr, "_engine_cache_path",
                        lambda code: cache / f"{code}_daily.csv")
    monkeypatch.setattr(sr, "_m30_context", lambda code: None)
    monkeypatch.setattr(sr, "_llm_stock_analysis",
                        lambda *a, **kw: (None, "桩:不给 LLM"))   # 断言未被调用
    # expose
    sr._test_state = state
    return state


@pytest.fixture()
def client(_offline):
    from alphaprism.web.app import create_app

    app = create_app()
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c


def _seed(tree, run_id=RUN_ID, qty=1000):
    import yaml

    conn = db.connect()
    db.init_db(conn)
    conn.executescript(RUN_TABLE_DDL)
    conn.execute(
        "INSERT OR REPLACE INTO holdings (symbol,name,cost,quantity,status)"
        " VALUES (?,?,?,?,?)", (SYMBOL, "测试股份", COST, qty, "持仓"))
    conn.execute(
        "INSERT OR REPLACE INTO nl2strat_run (run_id,tier,input_digest,intent_json,"
        "yaml_text,metrics_json,exit_status,created_at,updated_at)"
        " VALUES (?,?,?,?,?,?,'READY','2026-10-01 10:00:00','2026-10-01 10:00:00')",
        (run_id, "free", "d",
         json.dumps({"schema_version": "v1", "symbol": SYMBOL,
                     "symbol_name": "测试股份", "start": "2025-01-01",
                     "end": "2026-09-30",
                     "fragments": [{"fragment_id": "f1",
                                    "text": "跌破成本8%就止损清仓",
                                    "kind": "stop", "origin": "user_explicit"}]},
                    ensure_ascii=False),
         yaml.safe_dump(tree, allow_unicode=True, sort_keys=False),
         json.dumps({"total_return_pct": 3.1, "max_drawdown_pct": -11.0,
                     "trade_count": 9}, ensure_ascii=False)))
    conn.commit()
    conn.close()


def _bind(client, confirmed=True):
    r = client.post("/api/strategy/binding",
                    json={"code": SYMBOL, "run_id": RUN_ID, "confirmed": confirmed})
    assert r.status_code == 200, r.get_json()


# ------------------------------------------------------------------ 无绑定回归

def test_stock_snapshot_without_binding_unchanged(client):
    """个股模式零变化:source=builtin、走风险监控、信号类型 risk_monitor。"""
    _seed(TREE_STOP)
    r = client.get(f"/api/snapshot/tech/facts?code={SYMBOL}").get_json()
    assert r["ok"] and r["mode"] == "stock"
    assert r["source"] == "builtin"
    assert r["strategy_verdict"] is None
    assert r["signal"]["signal_type"] == "risk_monitor"
    assert r["signal"]["scenario"] == "个股风险监控"
    # 风险监控的建议词仍是原词表(减仓/清仓/回补/持有/警惕)
    assert r["category"] in ("减仓", "清仓", "回补", "持有", "警惕")


def test_stock_analysis_without_binding_uses_risk_llm(client):
    """未绑定 → 仍走风险解读降级链(桩掉 LLM)。"""
    _seed(TREE_STOP)
    r = client.get(f"/api/snapshot/tech/analysis?code={SYMBOL}").get_json()
    assert r["ok"] is True
    assert "按你连接的策略" not in r["markdown"]


# ------------------------------------------------------------------ 接入生效

def test_stock_stop_rule_drives_advice(client):
    """现价跌破成本8% → 建议改为「清仓」,且回显用户原话。"""
    _seed(TREE_STOP)
    _bind(client)
    r = client.get(f"/api/snapshot/tech/facts?code={SYMBOL}").get_json()
    assert r["source"] == "user_strategy"
    assert r["signal"]["signal_type"] == "清仓"
    assert CATEGORY_DIRECTION[r["signal"]["signal_type"]] == "down"
    assert "跌破成本8%" in r["signal"]["one_sentence"]
    assert r["strategy_verdict"]["fired"] is True


def test_disclaimer_preserved(client):
    """合规铁律:接管建议时 DISCLAIMER 必须原样保留在 advice_md。"""
    from alphaprism.planner.stock_risk import DISCLAIMER

    _seed(TREE_STOP)
    _bind(client)
    r = client.get(f"/api/snapshot/tech/facts?code={SYMBOL}").get_json()
    # markdown(风险事实表)与 advice_md(建议)两处都要能拿到 DISCLAIMER
    conn = db.connect()
    row = conn.execute("SELECT advice_md FROM advice_archive WHERE symbol=?",
                       (SYMBOL,)).fetchone()
    conn.close()
    assert row is not None and DISCLAIMER in row["advice_md"]
    assert "按你连接的策略" in row["advice_md"]


def test_risk_facts_not_overwritten_by_direction(client):
    """风险是事实,方向是判断:风险事实表必须留在 markdown 里,不被策略段顶掉。"""
    from alphaprism.planner.stock_risk import DISCLAIMER

    _seed(TREE_STOP)
    _bind(client)
    r = client.get(f"/api/snapshot/tech/facts?code={SYMBOL}").get_json()
    # markdown 仍是 stock_risk 的快照卡(免责声明 + 状态轨迹 + 事实表)
    assert DISCLAIMER in r["markdown"]
    assert "持仓成本" in r["markdown"]
    assert "状态轨迹" in r["markdown"]
    # 方向那一侧换成用户策略
    assert r["panel"]["status_word"] == "你的规则:清仓触发"
    # 风险等级仍来自 R 档位,不因策略方向改变
    assert r["signal"]["risk_level"] in ("正常", "关注", "升级")


def test_archive_source_for_stock(client):
    _seed(TREE_STOP)
    _bind(client)
    client.get(f"/api/snapshot/tech/facts?code={SYMBOL}")
    conn = db.connect()
    row = conn.execute("SELECT source, run_id, category FROM advice_archive"
                       " WHERE symbol=?", (SYMBOL,)).fetchone()
    conn.close()
    assert row["source"] == "user_strategy"
    assert row["run_id"] == RUN_ID
    assert row["category"] == "清仓"


def test_stock_analysis_switches_to_program_output(client):
    """绑定生效 → 分析卡转纯程序策略解读(LLM 桩若被调用测试即失败)。"""
    _seed(TREE_STOP)
    _bind(client)
    r = client.get(f"/api/snapshot/tech/analysis?code={SYMBOL}").get_json()
    assert r["ok"] is True and r["degraded"] is False
    assert "按你连接的策略" in r["markdown"]
    assert "触发条件" in r["markdown"]
    assert "建议类别" in r["markdown"]


# ------------------------------------------------------------------ 可成交性

def _above_breakout(mult=1.02) -> float:
    """按盘中真正用的那条序列算出"站上前20日高点"所需的现价(不猜)。

    必须走 `_daily_with_today`:阈值取自**含今日合成行**的那张表的最后一行。
    直接在原始日线上算会少算最新一根,拿到偏低的阈值(rolling_max 内部
    shift(1),不含当日,所以今日 high 不影响阈值——这也是为何用 100 先合成
    一行再读阈值是安全的)。
    """
    from alphaprism.planner import strategy_live as sl
    from backtest_engine.main import _series_table

    df = sl._daily_with_today(SYMBOL, COST, COST, COST, "2026-10-01")
    return round(float(_series_table(df)["prev20_high"].iloc[-1]) * mult, 3)


def test_limit_up_blocks_buy(client, _offline):
    """突破买入信号 + 涨停 → 「触发但买不进」,且不给方向。"""
    _seed(TREE_BUY)
    _bind(client)
    px = _above_breakout()
    _offline["snap"] = _qt(px, at_up=True, prev_close=px / 1.1,
                           limit_up=px, limit_down=round(px / 1.1 * 0.9, 3))
    r = client.get(f"/api/snapshot/tech/facts?code={SYMBOL}").get_json()
    v = r["strategy_verdict"]
    assert v["fired"] is True, f"现价 {px} 应高于前20日高点,突破条件应成立"
    assert v["blocked"] == "buy" and "涨停" in v["blocked_why"]
    assert r["signal"]["state_word"] == "你的规则:触发但无法成交"
    # 不给方向:CATEGORY_DIRECTION 映射 None,盘后验证不当成一次真实买入
    assert CATEGORY_DIRECTION[r["signal"]["signal_type"]] is None
    assert "买不进" in r["signal"]["one_sentence"]


def test_limit_down_defers_sell(client, _offline):
    """清仓信号 + 跌停 → 「卖不掉,按你的策略顺延」,同样不给方向。"""
    _seed(TREE_STOP)
    _bind(client)
    prev = COST
    _offline["snap"] = _qt(COST * 0.9, at_down=True, prev_close=prev,
                           limit_up=round(prev * 1.1, 3),
                           limit_down=round(prev * 0.9, 3))
    r = client.get(f"/api/snapshot/tech/facts?code={SYMBOL}").get_json()
    v = r["strategy_verdict"]
    assert v["fired"] is True
    assert v["blocked"] == "sell" and "跌停" in v["blocked_why"]
    assert r["signal"]["state_word"] == "你的规则:触发但无法成交"
    assert CATEGORY_DIRECTION[r["signal"]["signal_type"]] is None
    assert "卖不掉" in r["signal"]["one_sentence"]


def test_suspended_blocks_both(client, _offline):
    _seed(TREE_STOP)
    _bind(client)
    _offline["snap"] = _qt(COST * 0.85, suspended=True, prev_close=COST)
    r = client.get(f"/api/snapshot/tech/facts?code={SYMBOL}").get_json()
    assert r["strategy_verdict"]["blocked"] == "both"
    assert "停牌" in r["strategy_verdict"]["blocked_why"]
    assert r["signal"]["state_word"] == "你的规则:触发但无法成交"
    assert "停牌" in r["signal"]["one_sentence"]


def test_not_blocked_gives_direction(client, _offline):
    """未触涨停/跌停 → 正常给方向(对照:别把可成交的单也误判成受阻)。"""
    _seed(TREE_STOP)
    _bind(client)
    _offline["snap"] = _qt(COST * 0.85, prev_close=COST)
    r = client.get(f"/api/snapshot/tech/facts?code={SYMBOL}").get_json()
    assert r["strategy_verdict"]["blocked"] == ""
    assert r["signal"]["state_word"] == "你的规则:清仓触发"
    assert CATEGORY_DIRECTION[r["signal"]["signal_type"]] == "down"


def test_blocked_reason_appears_in_analysis(client, _offline):
    """分析卡要说清「这一条回测里看不到」。"""
    _seed(TREE_BUY)
    _bind(client)
    px = _above_breakout()
    _offline["snap"] = _qt(px, at_up=True, prev_close=px / 1.1,
                           limit_up=px, limit_down=round(px / 1.1 * 0.9, 3))
    r = client.get(f"/api/snapshot/tech/analysis?code={SYMBOL}").get_json()
    assert "涨停" in r["markdown"]
    assert "回测里看不到" in r["markdown"]


# ------------------------------------------------------------------ 其它

def test_connect_info_stock_disclosure(client):
    """个股连接层必须披露"回测未考虑涨跌停与印花税"(D5 披露入口)。"""
    _seed(TREE_STOP)
    r = client.get(f"/api/nl2strat/run/{RUN_ID}/connect-info").get_json()
    assert any("涨跌停" in d for d in r["disclosures"]), r["disclosures"]
    assert any("印花税" in d for d in r["disclosures"])
    assert not any("建模" in d for d in r["disclosures"])   # 技术词不得出现


def test_daily_source_uses_stock_cache(monkeypatch, tmp_path):
    """个股必须走 kline_cache 而不是 ETF 取数器(口径统一铁律)。"""
    import alphaprism.planner.strategy_live as sl

    seen = {}

    def boom(*a, **kw):
        raise AssertionError("个股不应走 ETF fetch_daily")

    monkeypatch.setattr("alphaprism.fetchers.etf_kline.fetch_daily", boom)
    monkeypatch.setattr("backtest_engine.stock_fetch.ensure_stock_cache",
                        lambda code, start="": seen.update(code=code, start=start)
                        or _daily())
    df = sl._daily_source(SYMBOL)
    assert seen["code"] == SYMBOL
    assert "trade_date" in df.columns and len(df) == 300


def test_daily_source_stock_failure_does_not_fall_back_to_etf(monkeypatch):
    """个股日线取不到 → None(回落内置),**不许**退回 ETF 取数器换口径。"""
    import alphaprism.fetchers.etf_kline as ek
    import alphaprism.planner.strategy_live as sl

    monkeypatch.setattr(ek, "fetch_daily",
                        lambda *a, **kw: pytest.fail("个股失败时不得走 ETF 取数器"))

    def boom(*a, **kw):
        raise RuntimeError("缓存拉取失败")

    monkeypatch.setattr("backtest_engine.stock_fetch.ensure_stock_cache", boom)
    assert sl._daily_source(SYMBOL) is None


def test_daily_source_stock_empty_is_none(monkeypatch):
    """缓存返回空表也要 None,不能当成"有数据只有 0 行"。"""
    import alphaprism.planner.strategy_live as sl

    monkeypatch.setattr("backtest_engine.stock_fetch.ensure_stock_cache",
                        lambda code, start="": pd.DataFrame())
    assert sl._daily_source(SYMBOL) is None


def test_daily_source_etf_uses_fetcher(monkeypatch):
    """ETF 路径不受 M2 改动影响。"""
    import alphaprism.fetchers.etf_kline as ek
    import alphaprism.planner.strategy_live as sl

    monkeypatch.setattr(ek, "fetch_daily", lambda *a, **kw: _daily())
    df = sl._daily_source("159516")
    assert df is not None and len(df) == 300


def test_spot_normalizes_both_shapes():
    """两种 facts 形状归一成同一份 spot。"""
    import alphaprism.planner.strategy_live as sl

    etf = sl._spot({"etf": {"minute": {"price": 1.5, "high": 1.6, "low": 1.4}}})
    stk = sl._spot({"price": 100.0, "high": 105.0, "low": 95.0,
                    "at_limit_up": True})
    assert etf["price"] == 1.5 and etf["kind"] == "etf"
    assert etf["at_limit_up"] is False          # ETF 无涨跌停锁死语义
    assert stk["price"] == 100.0 and stk["kind"] == "stock"
    assert stk["at_limit_up"] is True
    assert sl._spot({"nope": 1}) == {}


def test_tradability_matrix():
    import alphaprism.planner.strategy_live as sl

    assert sl._tradability({}) == ("", "")
    assert sl._tradability({"suspended": True})[0] == "both"
    assert sl._tradability({"at_limit_up": True})[0] == "buy"
    assert sl._tradability({"at_limit_down": True})[0] == "sell"
    # 停牌优先于涨跌停(两者同时为真时按"完全无法成交"表述)
    assert sl._tradability({"suspended": True, "at_limit_up": True})[0] == "both"