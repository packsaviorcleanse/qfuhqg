# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""NL2Strat 接入盘中 · 端到端链路(方案 §12 M1 验收)。

用 **临时库 + Flask test_client**,不写生产库、不联网:
- 行情 fetcher 全部替换为合成日线/分时,故 `build_deterministic_advice` 可离线跑;
- 走真实 HTTP 端点(connect-info / binding POST/GET/DELETE)+ 真实 `_deterministic_snapshot`,
  验证「接入 → 建议改由用户策略驱动 → 归档带 source → 断开回落内置」整条链。

V1(无绑定时逐字节回归)以「同一输入两次调用、source 与 advice_md 结构一致」验证:
无绑定的返回体不带任何策略字段,前端徽标 `v-if` 也不渲染。
"""
from __future__ import annotations

import json
from datetime import datetime

import numpy as np
import pandas as pd
import pytest

from alphaprism import db
from alphaprism.config import Config
from alphaprism.nl2strat.contracts import RUN_TABLE_DDL

SYMBOL = "159516"
RUN_ID = "e2e1"
TREE = {
    "name": "t", "accounts": {"full_cash": 100000, "full_allocation": 0.95},
    "layers": {"anchor": 100.0}, "series": {}, "indicators": [],
    "signals": [
        {"id": "sid_f1", "type": "and",
         "conds": [{"type": "close_below_cost", "multiplier": 0.92}],
         "action": {"sell": "clear_anchor"}},
    ],
}


# ------------------------------------------------------------------ 离线取数

def _daily(n=300, seed=11):
    rng = np.random.default_rng(seed)
    close = 1.0 + np.cumsum(rng.normal(0, 0.01, n))
    dates = pd.bdate_range(end="2026-09-30", periods=n).strftime("%Y-%m-%d")
    return pd.DataFrame({"symbol": SYMBOL, "trade_date": dates,
                         "open": (close * .999).round(4), "high": (close * 1.006).round(4),
                         "low": (close * .994).round(4), "close": close.round(4),
                         "volume": rng.integers(1_000_000, 5_000_000, n),
                         "amount": None, "turnover": None, "pct_chg": 0.0})


def _minute():
    ts = pd.date_range("2026-10-01 09:30", periods=60, freq="min").strftime("%Y-%m-%d %H:%M")
    price = np.linspace(1.20, 1.10, 60)      # 尾盘 1.10,远低于成本 1.30
    return pd.DataFrame({"symbol": SYMBOL, "ts": ts, "price": price,
                         "vol": 1000.0, "amount": 1000.0, "avg_price": price,
                         "prev_close": 1.25})


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    """把盘中取数与 LLM 调用全部换成合成/空桩,保证本文件离线可跑。

    ⚠️ `fetch_daily` 要 patch **两处**:`intraday` 顶层已把原函数绑进自己
    命名空间(必须 patch `it.fetch_daily`),而 `strategy_live._daily_source`
    是函数内 import(读 `etf_kline` 模块属性,必须 patch `k.fetch_daily`)。
    漏任一处 → 用户策略/风控底座悄悄打真实网络(实测:腾讯 501 + 一次
    LLM 真实超时,测试从 12s 拖到 191s 且断言失真)。
    """
    import alphaprism.fetchers.etf_kline as k
    import alphaprism.planner.intraday as it

    for mod in (it, k):
        monkeypatch.setattr(mod, "fetch_daily", lambda *a, **kw: _daily())
    monkeypatch.setattr(it, "fetch_30m", lambda *a, **kw: pd.DataFrame())
    monkeypatch.setattr(it, "fetch_minute", lambda *a, **kw: _minute())
    monkeypatch.setattr(it, "fetch_orderbook", lambda *a, **kw: {})
    monkeypatch.setattr(it, "fetch_etf_fund_flow", lambda *a, **kw: {})
    monkeypatch.setattr(it, "fetch_name", lambda s: "测试ETF")
    monkeypatch.setattr(it, "_fetch_index", lambda now: None)
    # LLM 桩:空串 = 调用失败 → 各段回退程序底线句(离线且确定)。
    # 结论卡在绑定生效时本来就不走 LLM(方案 §11),所以照样能验证 override 贯通。
    monkeypatch.setattr(it, "_llm_chat", lambda *a, **kw: "")


@pytest.fixture()
def client():
    from alphaprism.web.app import create_app

    app = create_app()
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c


def _seed(metrics=None):
    import yaml

    conn = db.connect()
    db.init_db(conn)
    conn.executescript(RUN_TABLE_DDL)
    conn.execute(
        "INSERT OR REPLACE INTO holdings (symbol,name,cost,quantity,status)"
        " VALUES (?,?,?,?,?)", (SYMBOL, "测试ETF", 1.30, 1000, "持仓"))
    conn.execute(
        "INSERT OR REPLACE INTO nl2strat_run (run_id,tier,input_digest,intent_json,"
        "yaml_text,metrics_json,exit_status,created_at,updated_at)"
        " VALUES (?,?,?,?,?,?,'READY','2026-10-01 10:00:00','2026-10-01 10:00:00')",
        (RUN_ID, "free", "d",
         json.dumps({"schema_version": "v1", "symbol": SYMBOL,
                     "symbol_name": "测试ETF", "start": "2025-01-01", "end": "2026-09-30",
                     "fragments": [{"fragment_id": "f1",
                                    "text": "跌破成本8%清仓",
                                    "kind": "exit", "origin": "user_explicit"}]},
                    ensure_ascii=False),
         yaml.safe_dump(TREE, allow_unicode=True, sort_keys=False),
         json.dumps(metrics if metrics is not None
                    else {"total_return_pct": 8.2, "max_drawdown_pct": -6.1,
                          "trade_count": 12}, ensure_ascii=False)))
    conn.commit()
    conn.close()


# ------------------------------------------------------------------ V1 无绑定

def test_snapshot_without_binding_is_builtin(client):
    _seed()
    r = client.get(f"/api/snapshot/tech/facts?code={SYMBOL}").get_json()
    assert r["ok"] and r["source"] == "builtin"
    assert r["strategy_label"] == "" and r["strategy_verdict"] is None
    # 两次调用结构一致(无绑定 = 内置路径零变化)
    r2 = client.get(f"/api/snapshot/tech/facts?code={SYMBOL}").get_json()
    assert r2["source"] == r["source"]
    assert r2["signal"]["state_word"] == r["signal"]["state_word"]


def test_panel_endpoint_unaffected(client):
    _seed()
    assert client.get("/api/snapshot/panel").get_json()["ok"] is True


# ------------------------------------------------------------------ 披露层

def test_connect_info_exposes_rules_metrics_disclosure(client):
    _seed()
    r = client.get(f"/api/nl2strat/run/{RUN_ID}/connect-info").get_json()
    assert r["ok"] and r["symbol"] == SYMBOL
    assert r["rules"] and r["rules"][0]["text"] == "跌破成本8%清仓"
    assert r["rules"][0]["kind"] == "卖出/清仓"
    assert r["metrics"]["trade_count"] == 12
    assert any("不代表未来表现" in d for d in r["disclosures"])
    assert r["label"]


def test_connect_info_404_without_yaml(client):
    _seed()
    r = client.get("/api/nl2strat/run/nosuch/connect-info")
    assert r.status_code == 404


# ------------------------------------------------------------------ 登记模式

def test_binding_requires_explicit_confirm(client):
    _seed()
    r = client.post("/api/strategy/binding",
                    json={"code": SYMBOL, "run_id": RUN_ID, "confirmed": False})
    assert r.status_code == 400
    assert client.get(f"/api/strategy/binding?code={SYMBOL}").get_json()["bound"] is False


def test_binding_rejects_missing_fields(client):
    _seed()
    assert client.post("/api/strategy/binding", json={"code": SYMBOL}).status_code == 400
    assert client.post("/api/strategy/binding", json={"run_id": RUN_ID}).status_code == 400


# ------------------------------------------------------------------ 主链路

def test_connect_drives_advice_and_archive(client):
    """接入 → 建议改由用户策略驱动 → 归档带 source=User → 断开回落内置。"""
    _seed()
    r = client.get(f"/api/snapshot/tech/facts?code={SYMBOL}").get_json()
    assert r["category"] != "清仓"        # 内置:现价 1.10 < 成本 1.30 但内置不看成本

    b = client.post("/api/strategy/binding",
                    json={"code": SYMBOL, "run_id": RUN_ID, "confirmed": True})
    assert b.status_code == 200 and b.get_json()["run_id"] == RUN_ID

    g = client.get(f"/api/strategy/binding?code={SYMBOL}").get_json()
    assert g["bound"] is True and g["stale"] is False
    assert g["label"] and g["confirmed_at"]

    r2 = client.get(f"/api/snapshot/tech/facts?code={SYMBOL}").get_json()
    assert r2["source"] == "user_strategy"
    assert r2["strategy_label"] == g["label"]
    assert r2["signal"]["signal_type"] == "清仓"
    assert r2["signal"]["state_word"] == "你的规则:清仓触发"
    assert r2["strategy_verdict"]["fired"] is True
    # 建议正文回显**用户原话**(不是渲染后的条件白话),触发价位来自规则参数
    assert "跌破成本8%清仓" in r2["signal"]["one_sentence"]
    assert "1.196" in r2["signal"]["one_sentence"]

    # 深入分析卡:结论卡 + 规则段(LLM 桩掉时仍是程序输出)
    an = client.get(f"/api/snapshot/tech/analysis?code={SYMBOL}").get_json()
    assert "按你连接的策略" in an["markdown"]
    assert "你的规则" in an["markdown"]
    assert "1.196" in an["markdown"]

    # 归档带来源(V11:按 source 分层统计的前提)
    conn = db.connect()
    row = conn.execute("SELECT source, run_id, category, state_word"
                       " FROM advice_archive WHERE symbol=?", (SYMBOL,)).fetchone()
    conn.close()
    assert row["source"] == "user_strategy"
    assert row["run_id"] == RUN_ID
    assert row["category"] == "清仓"

    d = client.delete(f"/api/strategy/binding/{SYMBOL}")
    assert d.status_code == 200 and d.get_json()["removed"] is True

    r3 = client.get(f"/api/snapshot/tech/facts?code={SYMBOL}").get_json()
    assert r3["source"] == "builtin"
    assert client.get(f"/api/strategy/binding?code={SYMBOL}").get_json()["bound"] is False

    conn = db.connect()
    row = conn.execute("SELECT source FROM advice_archive WHERE symbol=?",
                       (SYMBOL,)).fetchone()
    conn.close()
    assert row["source"] == "builtin"      # 断开后新归档回落 builtin(不污染分层统计)


def test_binding_get_requires_code(client):
    _seed()
    assert client.get("/api/strategy/binding").status_code == 400


def test_stale_binding_flagged(client):
    """策略在策略页被改过 → binding 报 stale,建议明确要求重新接入。"""
    _seed()
    client.post("/api/strategy/binding",
                json={"code": SYMBOL, "run_id": RUN_ID, "confirmed": True})
    import yaml

    from alphaprism.nl2strat.contracts import Draft

    changed = json.loads(json.dumps(TREE))
    changed["signals"][0]["conds"][0]["multiplier"] = 0.80
    conn = db.connect()
    conn.execute("UPDATE nl2strat_run SET yaml_text=? WHERE run_id=?",
                 (yaml.safe_dump(changed, allow_unicode=True, sort_keys=False), RUN_ID))
    conn.commit()
    conn.close()

    g = client.get(f"/api/strategy/binding?code={SYMBOL}").get_json()
    assert g["stale"] is True
    r = client.get(f"/api/snapshot/tech/facts?code={SYMBOL}").get_json()
    assert r["source"] == "user_strategy"
    assert r["signal"]["state_word"] == "你的规则:无法判定"
    assert "重新接入" in r["signal"]["one_sentence"]


def test_analysis_endpoint_keeps_strategy_verdict(client):
    """深入分析卡(LLM 层)也必须同源:结论卡用程序卡,且带上规则段。"""
    _seed()
    client.post("/api/strategy/binding",
                json={"code": SYMBOL, "run_id": RUN_ID, "confirmed": True})
    r = client.get(f"/api/snapshot/tech/analysis?code={SYMBOL}").get_json()
    assert r["ok"] is True
    assert "按你连接的策略" in r["markdown"]