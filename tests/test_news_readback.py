# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""§4⑥ 只读回放 + /api/morning 读写分离(2026-09-29)。

三条线:
1. `load_last_morning_view`:空库 → None;有库 → 与在线路径同一形状、同一灯色;
2. 幂等:同一轮落库事实重放,灯/事件簇/标的行与在线路径一致;
3. Web 层:GET 读库(不打 LLM/采集)、POST 显式重跑、单飞守卫(409)。

全部离线:LLM 出口由 `chat_fn` 注入,采集由 `collect_fn` 注入。
"""
from __future__ import annotations

import json

import pytest

from alphaprism import db as dbmod
from alphaprism.news import pipeline as P
from alphaprism.news import readback as RB
from alphaprism.news import store as S
from alphaprism.news.contract import STOP_FINALIZED  # noqa: F401 (文档锚点)

# ---------------------------------------------------------------- 离线夹具

RAW = [
    {"id": 11, "time": "2026-09-25T07:40", "source": "sina", "cross": 2,
     "text": "中微公司发布业绩预告,预计前三季度净利润同比下降30%至40%。"},
    {"id": 12, "time": "2026-09-25T02:30", "source": "em", "cross": 1,
     "text": "美联储主席鲍威尔表示,若通胀数据持续回落,年内可能进一步降息。"},
]
WINDOW = {"start": "2026-09-24T15:00", "end": "2026-09-25T09:15",
          "trade_date": "2026-09-25", "hours": 18.25, "batches": 1}
HEALTH = {"all_failed": False, "stale": False, "fetched_at": "2026-09-25T09:16",
          "sources": [{"source": "sina", "ok": True, "rows": 1},
                      {"source": "em", "ok": True, "rows": 1}]}


class _Cfg:
    """`Config` 的最小替身(签名同 `Config.get(*keys, default=)`)。"""

    def __init__(self, data: dict) -> None:
        self._data = data

    def get(self, *keys: str, default=None):
        node = self._data
        for k in keys:
            if not isinstance(node, dict) or k not in node:
                return default
            node = node[k]
        return node


def _cfg(**agent_over) -> _Cfg:
    """L1 模式配置替身(L2 关掉,回放测试不关心展示增强)。"""
    agent = {"pipeline_mode": "l1", "l1_batch_size": 50, "l1_max_repairs": 2,
             "l1_thinking": False, "l2_enabled": False}
    agent.update(agent_over)
    return _Cfg({"news": {"agent": agent,
                          "actor_aliases": {"美国": {"id": "US", "type": "country"},
                                            "美联储": {"id": "FED", "type": "central_bank"},
                                            "中微公司": {"id": "688012", "type": "company"}}}})


def fake_collect():
    """模拟 `collect_window` 契约:落库 + 把 `news_raw.id` 回填进 raw。"""
    def _fn(cfg, conn, now=None):
        items = [dict(it) for it in RAW]
        win = dict(WINDOW)
        S.persist_raw(conn, "collect", win["trade_date"], items)
        for it in items:
            row = conn.execute(
                "SELECT id FROM news_raw WHERE trade_date=? AND ts=? AND text=?",
                (win["trade_date"], it["time"], it["text"])).fetchone()
            if row is not None:
                it["id"] = row["id"]
        return {"raw": items, "health": dict(HEALTH), "window": win}
    return _fn


def _chat():
    """L1 假出口:每条 macro_policy + bearish + medium + actor=美国。"""
    def chat(messages):
        import re
        prompt = messages[-1]["content"]
        ids = [int(x) for x in re.findall(r"^- id=(\d+)", prompt, re.M)]
        return json.dumps({"items": [
            {"id": i, "scope": "macro_policy", "polarity": "bearish",
             "severity": "medium", "event_type": "monetary_policy",
             "transmission": ["liquidity"], "actor": "美国"}
            for i in ids]}, ensure_ascii=False)
    return chat


@pytest.fixture()
def conn(tmp_path, monkeypatch):
    """隔离库 + 自选池 + 真实 news_raw.id(同 test_news_pipeline 的夹具契约)。"""
    c = dbmod.connect(tmp_path / "t.db")
    dbmod.init_db(c)
    dbmod.upsert_profile(c, "688012", "stock", ["881121.TI"], ["test"], "ok")
    c.execute("INSERT OR REPLACE INTO ths_industry (code, name, level) VALUES (?,?,?)",
              ("881121.TI", "半导体", 2))
    c.commit()
    monkeypatch.setattr("alphaprism.instrument.load_pool_file",
                        lambda: [{"symbol": "688012", "name": "中微公司"}])
    yield c
    c.close()


def _run_once(conn, cfg):
    return P.run_morning_pipeline(cfg, conn=conn, now=None,
                                  collect_fn=fake_collect(), chat_fn=_chat())


# ---------------------------------------------------------------- 1. 只读回放

def test_load_last_returns_none_when_db_empty(conn):
    """库里没有任何一轮 → None(前端显示诚实空态,不自动开跑)。"""
    assert RB.load_last_morning_view(_cfg(), conn) is None


def test_readback_matches_live_payload(conn):
    """回放与在线路径**同一形状**:run_id / 灯色 / 命中数 / 覆盖率 / 文本。"""
    out = _run_once(conn, _cfg())
    view = RB.load_last_morning_view(_cfg(), conn)

    assert view is not None
    assert view["run_id"] == out["run_id"]
    assert view["cached"] is True
    assert view["lamp"]["level"] == out["lamp"]["level"]
    assert view["lamp"]["hits_n"] == out["lamp"]["hits_n"]
    assert view["lamp"]["per_symbol"] == out["lamp"]["per_symbol"]
    assert view["coverage"]["ratio"] == out["coverage"]["ratio"]
    assert view["run_at"] == out["report"]["finished_at"]
    # 事件簇带原文(按 message_id join news_raw,不受"复用行挂旧 run_id"影响)
    texts = {e["text"] for e in view["events"]}
    assert any("业绩预告" in t for t in texts), texts
    # 列表准入:宏观利空必进(§3.4)
    assert view["events"], "宏观利空事件必须进列表"


def test_readback_is_idempotent_and_cheap(conn):
    """重复回放读数一致;且**零 LLM**(不打 chat)——这是它存在的意义。"""

    def _boom(*_a, **_kw):
        raise AssertionError("回放不得调用 LLM")

    import alphaprism.llm as llm

    out = _run_once(conn, _cfg())
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(llm, "chat", _boom)
        v1 = RB.load_last_morning_view(_cfg(), conn)
        v2 = RB.load_last_morning_view(_cfg(), conn)
    assert v1["lamp"]["level"] == v2["lamp"]["level"]
    assert [e["event_key"] for e in v1["events"]] == [e["event_key"] for e in v2["events"]]
    # 两种路径都给精选载荷(§5.3;宏观利空必有 section)
    for v in (v1, out):
        assert v["picks"]["sections"], "宏观利空事件必有精选 section"
        assert v["picks"]["unscored_n"] >= 0


def test_readback_recomputes_list_admission_not_stored_flag(conn):
    """列表准入不在 news_event 落库 → 回放按**现行规则**重算(§3.4)。

    事实来自库(事件键/标签),判定来自规则 —— 与在线路径同源。
    """
    out = _run_once(conn, _cfg())
    view = RB.load_last_morning_view(_cfg(), conn)
    live_admitted = {e["representative_id"] for e in out["events"]}
    replay_admitted = {e["representative_id"] for e in view["events"]}
    assert live_admitted == replay_admitted


# ---------------------------------------------------------------- 2. Web 层

@pytest.fixture()
def client(tmp_path, monkeypatch):
    """Flask test client;库重定向到 tmp(ALPHAPRISM_DB 在调用时解析)。"""
    monkeypatch.setenv("ALPHAPRISM_DB", str(tmp_path / "web.db"))
    from alphaprism.web.app import create_app
    return create_app().test_client()


def test_api_morning_get_reads_db_not_pipeline(client, tmp_path, monkeypatch):
    """★ GET 默认读库:结果在库里就**不得**触发流水线(那要几十分钟)。"""
    def _boom(cfg=None):
        raise AssertionError("GET /api/morning 不得重跑全流水线(§4⑥)")
    monkeypatch.setattr("alphaprism.morning_view.build_morning_view", _boom)

    from alphaprism.db import connect
    conn = connect()
    try:
        dbmod.init_db(conn)
        _run_once(conn, _cfg())
    finally:
        conn.close()

    r = client.get("/api/morning").get_json()
    assert r["ok"] is True and r["cached"] is True
    assert r["lamp"] and "level" in r["lamp"]


def test_api_morning_empty_state_when_no_run(client):
    """库里没有 run → 诚实空态(ok + empty),不自动烧几十分钟。"""
    r = client.get("/api/morning").get_json()
    assert r["ok"] is True and r["empty"] is True
    assert r["lamp"] is None
    assert "重新分析" in r["message"]


def test_api_morning_refresh_is_explicit(client, monkeypatch):
    """POST /api/morning/refresh 才跑流水线(显式,单飞)。"""
    calls = []

    def _fake(cfg=None):
        calls.append(1)
        return {"date": "2026-09-25", "run_id": "fake", "lamp": {"level": "green"},
                "events": [], "coverage": {"ratio": 1.0}, "window": {}, "report": {}}
    monkeypatch.setattr("alphaprism.morning_view.build_morning_view", _fake)

    r = client.post("/api/morning/refresh").get_json()
    assert r["ok"] is True and r["cached"] is False
    assert calls == [1]


def test_api_morning_refresh_single_flight(client, monkeypatch):
    """第二个重跑请求被拒(409),不并发双跑。"""
    from alphaprism.web import app as webapp

    # 在**测试线程**里占住锁,模拟"已有分析在跑";被拒的请求不得触碰流水线。
    webapp._MORNING_REFRESH_LOCK.acquire()
    try:
        def _boom(cfg=None):
            raise AssertionError("锁被占时不得开跑(单飞守卫失效)")
        monkeypatch.setattr("alphaprism.morning_view.build_morning_view", _boom)

        resp = client.post("/api/morning/refresh")
        assert resp.status_code == 409
        assert resp.get_json()["busy"] is True
    finally:
        webapp._MORNING_REFRESH_LOCK.release()
