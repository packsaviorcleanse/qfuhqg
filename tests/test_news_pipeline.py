# -*- coding: utf-8 -*-
"""P3 验收:编排接线(端到端)。**离线** —— 采集与 Agent 都可注入。

验收项(§六 P3):
  - 端到端跑一轮(不联网、不花 token);
  - **断网 → 灰灯**(不是绿灯"今日正常");
  - 覆盖率标注;
  - 事件簇聚合(非代表消息归入折叠区);
  - 落库:news_raw / news_label / news_event / news_run / pre_state 扩展列;
  - 幂等:`news_label` 主键是 message_id 单列 → 两次 run 不重复计数。
"""
from __future__ import annotations

import pytest

from alphaprism.news import pipeline as P
from alphaprism.news import store as S
from alphaprism.news import workflow as W
from alphaprism.news.agent import AgentRun
from alphaprism.news.contract import (
    STOP_BATCH_CALLS, STOP_FINALIZED, STOP_SKIPPED, BatchResult, Entity, LabelItem,
    PoolImpact, PoolView,
)

POOL = PoolView(
    industries=[{"code": "881121.TI", "name": "半导体"}],
    symbols=[{"symbol": "688012", "name": "中微公司", "sectors": ["881121.TI"]}],
)

RAW = [
    {"id": 11, "time": "2026-09-25T07:40", "source": "sina", "cross": 2,
     "text": "中微公司发布业绩预告,预计前三季度净利润同比下降30%至40%。"},
    {"id": 12, "time": "2026-09-25T07:41", "source": "em", "cross": 1,
     "text": "中微公司发布业绩预告,预计前三季度净利润同比下滑30%到40%。"},
    {"id": 13, "time": "2026-09-25T02:30", "source": "em", "cross": 1,
     "text": "美联储主席鲍威尔表示,若通胀数据持续回落,年内可能进一步降息。"},
    {"id": 14, "time": "2026-09-25T03:10", "source": "sina", "cross": 1,
     "text": "焦煤、焦炭、纯碱期货大幅上涨,化工行业成本端压力缓解。"},
]

WINDOW = {"start": "2026-09-24T15:00", "end": "2026-09-25T09:15",
          "trade_date": "2026-09-25", "hours": 18.25, "batches": 1}
HEALTH = {"all_failed": False, "stale": False, "fetched_at": "2026-09-25T09:16",
          "sources": [{"source": "sina", "ok": True, "rows": 2},
                      {"source": "em", "ok": True, "rows": 2}]}


def label(mid: int, **over) -> LabelItem:
    d = dict(id=mid, scope="company", polarity="bearish", severity="medium",
             event_type="corporate_earnings",
             entities=[Entity(name="中微公司", canonical="中微公司", type="company",
                              role="actor")],
             transmission=["supply_chain"],
             pool_impact=PoolImpact(industries=[], symbols=["688012"]))
    d.update(over)
    return LabelItem(**d)


def fake_collect(raw=None, health=None, window=None):
    """模拟 `collect_window` 的契约:**落库 + 把 `news_raw.id` 回填进 raw 条目**。

    这个回填是覆盖率比对的前提(同一消息跨 run 拿到同一个 id)。
    """
    def _fn(cfg, conn, now=None):
        items = [dict(it) for it in (raw if raw is not None else RAW)]
        win = dict(window if window is not None else WINDOW)
        S.persist_raw(conn, "collect", win.get("trade_date") or "", items)
        for it in items:
            row = conn.execute(
                "SELECT id FROM news_raw WHERE trade_date=? AND ts=? AND text=?",
                (win.get("trade_date"), it["time"], it["text"])).fetchone()
            if row is not None:
                it["id"] = row["id"]
        return {"raw": items,
                "health": dict(health if health is not None else HEALTH),
                "window": win}
    return _fn


def fake_agent(batches, run_id="20260925-0915-abcd", **report_over):
    """构造一个 AgentRun(绕过 LLM)。"""
    report = {"run_id": run_id, "started_at": "2026-09-25T09:15:00",
              "finished_at": "2026-09-25T09:15:30", "raw_count": len(RAW),
              "input_count": len(RAW), "skipped_no_id": 0, "batches_total": len(batches),
              "batches_finalized": sum(1 for b in batches
                                       if b.stop_reason == STOP_FINALIZED),
              "steps_used": 2, "max_steps_hit": False, "calls_total": 2,
              "calls_by_batch": {b.batch_id: b.calls_used for b in batches},
              "critique_runs": 0, "critique_fixes": 0,
              "processed_count": sum(len(b.processed_ids) for b in batches),
              "stop_reasons": {b.batch_id: b.stop_reason for b in batches},
              "degraded": any(b.degraded for b in batches)}
    report.update(report_over)

    def _fn(raw, pool, cfg, conn):
        return AgentRun(run_id=run_id, batches=list(batches), report=report)
    return _fn


#: 真实 `news_raw.id`(由 `conn` 夹具按 RAW 顺序填充)。
#: **必须用真实 id** —— Agent 的 `message_id` 就是 `news_raw.id`(collect 回填),
#: 拿硬编码假 id 测出来的"原文回填/成员折叠"都是假的。
IDS: list[int] = []


def _seed_raw(conn) -> list[int]:
    """按 `collect_window` 的契约把 RAW 落库并回填 id。"""
    items = [dict(it) for it in RAW]
    S.persist_raw(conn, "seed", WINDOW["trade_date"], items)
    out = []
    for it in items:
        row = conn.execute(
            "SELECT id FROM news_raw WHERE trade_date=? AND ts=? AND text=?",
            (WINDOW["trade_date"], it["time"], it["text"])).fetchone()
        out.append(int(row["id"]))
    return out


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """**禁止盘前链路测试联网**。

    `run_morning_pipeline` 会走到两处外部依赖:交叉验证参考(`_sector_perf`)与
    基准指数(`_bench_closes`)。不打桩则每个用例都要等网络超时 ——
    既慢,又让"端到端离线可测"这个验收条件名不副实。

    ★ **2026-09-28 补上 `llm.chat` 这一道**(此前漏了它,后果很隐蔽):
    只挡行情/新闻抓取是不够的 —— 盘前链路还会调 LLM。此前"能过"有很大成分是
    **运气**:所有 provider 恰好都是死的(额度耗尽 / 403 / 402),真调用失败后
    测试用注入的标签继续跑。**inkstone 一上线,同一批用例立刻变红** ——
    它们其实一直在打真网络。现在一律**响亮失败**,逼调用方显式注入:
    注入 `chat_fn`(L1/L2 出口)或 monkeypatch `alphaprism.llm.chat`。
    """
    def _no_sector_perf(*_a, **_kw):
        return {}

    def _no_index(*_a, **_kw):
        raise RuntimeError("测试不联网")

    def _no_llm(*_a, **_kw):
        raise AssertionError(
            "测试**不得**调用真实 `llm.chat` —— 请注入 `chat_fn` 或 "
            "monkeypatch `alphaprism.llm.chat`(盘前链路必须离线可测)")

    monkeypatch.setattr("alphaprism.morning._sector_perf", _no_sector_perf, raising=False)
    monkeypatch.setattr("alphaprism.morning_verify.fetch_index_daily", _no_index,
                        raising=False)
    monkeypatch.setattr("alphaprism.fetchers.etf_kline.fetch_index_daily", _no_index,
                        raising=False)
    monkeypatch.setattr("alphaprism.llm.chat", _no_llm, raising=False)


@pytest.fixture()
def conn(tmp_path, monkeypatch):
    """**隔离库** + 自选池(instrument_profile + watchlist 名)+ 真实 news_raw.id。

    ⚠️ 标的**中文名必须来自 watchlist** —— `load_identity` 返回的 `name` 是
    "所属行业名"的拼接,不是股票名。若误用,池派生别名会把行业名当股票名登记。
    """
    from alphaprism import db as dbmod

    c = dbmod.connect(tmp_path / "t.db")
    dbmod.init_db(c)
    dbmod.upsert_profile(c, "688012", "stock", ["881121.TI"], ["test"], "ok")
    c.execute("INSERT OR REPLACE INTO ths_industry (code, name, level) VALUES (?,?,?)",
              ("881121.TI", "半导体", 2))
    c.commit()
    monkeypatch.setattr("alphaprism.instrument.load_pool_file",
                        lambda: [{"symbol": "688012", "name": "中微公司"}])
    IDS[:] = _seed_raw(c)
    yield c
    c.close()


def _run(conn, batches, collect=None, agent_runner=None, **kw):
    return P.run_morning_pipeline(
        None, conn=conn, now=None,
        collect_fn=collect or fake_collect(),
        agent_runner=agent_runner or fake_agent(batches), **kw)


class _Cfg:
    """`Config` 的最小替身 —— **必须复刻 `Config.get(*keys, default=)` 的签名**。

    ⚠️ 不能用普通 dict 当 cfg:`agent_cfg` 走的是 `cfg.get("news", "agent", default={})`
    (与 `config.Config.get` 同签名),普通 dict 只接受 2 个位置参数 → TypeError。
    """

    def __init__(self, data: dict) -> None:
        self._data = data

    def get(self, *keys: str, default=None):
        node = self._data
        for k in keys:
            if not isinstance(node, dict) or k not in node:
                return default
            node = node[k]
        return node


def _l1_cfg(**agent_over) -> _Cfg:
    """L1 模式的配置替身(便于逐项覆盖 `news.agent` 的键)。"""
    agent = {"pipeline_mode": "l1", "l1_batch_size": 50, "l1_max_repairs": 2,
             "l1_thinking": False, "l2_enabled": True, "l2_batch_size": 30}
    agent.update(agent_over)
    return _Cfg({"news": {"agent": agent}})


def _sev(conn) -> str:
    """取首条消息的 severity(幂等 / 覆盖方向测试用)。"""
    return conn.execute("SELECT severity FROM news_label WHERE message_id=?",
                        (IDS[0],)).fetchone()[0]


# ================================================================ 端到端

def test_pipeline_end_to_end_offline(conn):
    """★ P3 验收:端到端跑一轮,载荷含灯 + 事件簇 + 覆盖率 + 运行账单。"""
    items = [label(IDS[0]), label(IDS[1]), label(IDS[2], scope="macro_policy", polarity="bullish",
                                        severity="medium", event_type="monetary_policy",
                                        entities=[Entity(name="美联储",
                                                         canonical="美联储",
                                                         type="central_bank",
                                                         role="actor")],
                                        pool_impact=PoolImpact()),
             label(IDS[3], scope="industry", polarity="neutral", severity="low",
                   event_type="price_echo",
                   entities=[Entity(name="焦煤期货", canonical="焦煤期货", type="other",
                                    role="actor")],
                   pool_impact=PoolImpact())]
    br = BatchResult(batch_id="b01", processed_ids=[*IDS], items=items,
                     stop_reason=STOP_FINALIZED, input_ids=[*IDS])
    out = _run(conn, [br])

    assert out["date"] == "2026-09-25"
    assert out["run_id"] == "20260925-0915-abcd"
    assert out["coverage"]["ratio"] == 1.0
    assert out["coverage"]["uncovered_ids"] == []
    assert out["window"]["hours"] == 18.25
    assert out["lamp"]["level"] in ("green", "yellow", "red", "gray")
    assert out["stats"]["items"] == 4
    assert out["stats"]["price_echo"] == 1
    assert "report" in out and out["report"]["batches_total"] == 1


def test_pipeline_near_duplicates_merge_into_one_event(conn):
    """★ 事件簇聚合:id=11/12 是近重复(仅措辞不同)→ **归成一个事件**。

    灯按**事件**计:两条中危只算 1 次命中 → 不触发假黄灯(A.10.1)。
    """
    items = [label(IDS[0]), label(IDS[1])]
    br = BatchResult(batch_id="b01", processed_ids=list(IDS[:2]), items=items,
                     stop_reason=STOP_FINALIZED, input_ids=list(IDS[:2]))
    out = _run(conn, [br])
    assert len(out["events"]) == 1
    ev = out["events"][0]
    assert ev["n_messages"] == 2 and ev["actor_id"] == "688012"
    assert out["lamp"]["medium_n"] == 1                 # 按事件计
    assert out["lamp"]["level"] == "green"
    # 折叠区:非代表消息进入 other_messages(只展示,不参与判定)
    assert ev["n_other"] == 1
    assert ev["other_messages"][0]["id"] in IDS[:2]
    assert ev["text"]                                   # 代表消息的原文已回填


def test_pipeline_data_unavailable_makes_gray(conn):
    """★ P3 验收:**断网 → 灰灯**(旧实现是 green「今日正常」,A.2)。"""
    br = BatchResult(batch_id="b01", processed_ids=[], items=[],
                     stop_reason=STOP_FINALIZED, input_ids=[*IDS])
    out = _run(conn, [br], collect=fake_collect(
        raw=[], health={"all_failed": True, "stale": False, "sources": []}))
    assert out["lamp"]["level"] == "gray"
    assert out["data_unavailable"] is True
    assert "数据不可用" in out["lamp"]["reasons"]


def test_pipeline_stale_data_makes_gray(conn):
    br = BatchResult(batch_id="b01", processed_ids=[], items=[],
                     stop_reason=STOP_FINALIZED, input_ids=[*IDS])
    out = _run(conn, [br], collect=fake_collect(
        raw=[], health={"all_failed": False, "stale": True, "sources": []}))
    assert out["lamp"]["level"] == "gray"


def test_pipeline_coverage_gap_makes_gray_and_is_labelled(conn):
    """★ P3 验收:覆盖率标注 + 覆盖不足 → 灰灯。"""
    items = [label(IDS[0])]
    brs = [BatchResult(batch_id="b01", processed_ids=[IDS[0]], items=items,
                       stop_reason=STOP_FINALIZED, input_ids=[IDS[0]]),
           BatchResult(batch_id="b02", processed_ids=[], stop_reason=STOP_SKIPPED,
                       degraded=True, input_ids=list(IDS[1:]))]
    out = _run(conn, brs)
    assert out["coverage"]["ratio"] == 0.25
    assert out["coverage"]["uncovered_ids"] == IDS[1:]
    assert out["lamp"]["level"] == "gray"
    assert out["lamp"]["uncovered_reason_text"] == "前序批次失败后提前终止"


def test_pipeline_agent_degraded_makes_gray(conn):
    items = [label(IDS[0])]
    br = BatchResult(batch_id="b01", processed_ids=[IDS[0]], items=items,
                     stop_reason=STOP_BATCH_CALLS, degraded=True, input_ids=[IDS[0]])
    out = _run(conn, [br])
    assert out["lamp"]["level"] == "gray"


def test_pipeline_fallback_uses_keywords_and_greys_the_lamp(conn):
    """★ Agent 全废 → 关键词兜底给"疑似极性/程度",**灯走灰**(§2.5)。

    兜底词表的定位:只做 Agent 失败时的兜底,不再试图穷举所有利空词。
    """
    br = BatchResult(batch_id="b01", processed_ids=[], items=[],
                     stop_reason=STOP_SKIPPED, degraded=True,
                     input_ids=[*IDS])
    out = _run(conn, [br])
    assert out["fallback_used"] is True
    assert out["lamp"]["level"] == "gray"               # 不假装"没风险"
    assert out["fallback_items"], "关键词表应给出疑似命中(如'下降')"
    # 兜底产出只进列表展示,不进灯
    assert out["lamp"]["hits_n"] == 0


def test_pipeline_never_green_when_events_empty_and_healthy(conn):
    """健康但确实没有命中 → **绿**(这是真绿灯,不是"数据坏"的假绿灯)。

    与上一条对照:区别在 `fallback_used`/`degraded` 是否为真。
    """
    items = [label(IDS[2], scope="macro_policy", polarity="bullish",
                   severity="medium", event_type="monetary_policy",
                   entities=[Entity(name="美联储", canonical="美联储",
                                    type="central_bank", role="actor")],
                   pool_impact=PoolImpact())]
    br = BatchResult(batch_id="b01", processed_ids=[IDS[2]], items=items,
                     stop_reason=STOP_FINALIZED, input_ids=[*IDS])
    out = _run(conn, [br], collect=fake_collect(raw=[RAW[2]]))
    assert out["lamp"]["level"] == "green"
    assert out["fallback_used"] is False
    assert out["coverage"]["ratio"] == 1.0


# ================================================================ 落库

def test_pipeline_persists_all_tables(conn):
    items = [label(IDS[0]), label(IDS[1])]
    br = BatchResult(batch_id="b01", processed_ids=list(IDS[:2]), items=items,
                     stop_reason=STOP_FINALIZED, input_ids=list(IDS[:2]))
    _run(conn, [br])
    assert conn.execute("SELECT COUNT(*) FROM news_raw").fetchone()[0] == 4
    assert conn.execute("SELECT COUNT(*) FROM news_label").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM news_event").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM news_run").fetchone()[0] == 1
    row = conn.execute("SELECT * FROM news_label WHERE message_id=?",
                       (IDS[0],)).fetchone()
    assert row["actor_id"] == "688012"                  # Workflow 侧归一化结果
    assert row["event_type"] == "corporate_earnings"
    assert row["trade_date"] == "2026-09-25"
    assert '"688012"' in row["pool_impact"]


def test_pipeline_persists_run_bill_and_pre_state(conn):
    items = [label(IDS[0])]
    br = BatchResult(batch_id="b01", processed_ids=[IDS[0]], items=items,
                     stop_reason=STOP_FINALIZED, input_ids=[IDS[0]])
    _run(conn, [br], collect=fake_collect(raw=[RAW[0]]))
    run = conn.execute("SELECT * FROM news_run").fetchone()
    assert run["coverage"] == 1.0
    assert run["lamp_level"] == "green"
    assert run["window_start"] == "2026-09-24T15:00"
    assert run["window_end"] == "2026-09-25T09:15"
    assert run["batches_done"] == 1
    ps = conn.execute("SELECT * FROM pre_state WHERE trade_date='2026-09-25'").fetchone()
    assert ps["level"] == "green"
    assert ps["coverage"] == 1.0
    assert ps["run_id"] == "20260925-0915-abcd"
    assert ps["degrade_reason"] == ""                    # 正常态无降级原因


def test_pipeline_pre_state_records_degrade_reason_on_gray(conn):
    """★ 灰灯时把"为什么不知道"写进 pre_state —— 数据层也能区分"没风险"与"没数据"。"""
    br = BatchResult(batch_id="b01", processed_ids=[], items=[],
                     stop_reason=STOP_FINALIZED, input_ids=[*IDS])
    _run(conn, [br], collect=fake_collect(
        raw=[], health={"all_failed": True, "stale": False, "sources": []}))
    ps = conn.execute("SELECT * FROM pre_state WHERE trade_date='2026-09-25'").fetchone()
    assert ps["level"] == "gray"
    assert "数据不可用" in ps["degrade_reason"]


def test_pipeline_persists_event_cluster_members(conn):
    items = [label(IDS[0]), label(IDS[1])]
    br = BatchResult(batch_id="b01", processed_ids=list(IDS[:2]), items=items,
                     stop_reason=STOP_FINALIZED, input_ids=list(IDS[:2]))
    _run(conn, [br])
    ev = conn.execute("SELECT * FROM news_event").fetchone()
    assert ev["actor_id"] == "688012" and ev["direction"] == "down"
    assert ev["event_type"] == "corporate_earnings"
    assert sorted(__import__("json").loads(ev["member_ids"])) == [*IDS[:2]]
    assert ev["status"] == "merged"


def test_news_event_keeps_one_row_per_event(conn):
    """★★ **一行 = 一个事件**:同三元组的多个独立事件不得被压成一行。

    实测抓到的 bug(2026-09-28):唯一键原本是
    `(run_id, actor_id, direction, event_type)`,而 `merge_events` **刻意不合并**
    `actor_id=unknown` 的事件(防假合并)—— 它们占事件的 92%,三元组对它们不唯一。
    于是落库用 upsert 把它们压成一行、`member_ids` 还被**覆盖**掉:
    实测一轮 1,290 条 → 内存 1,140 个事件、库里 **125 行(丢 89%)**
    (`unknown|flat|other` 一个三元组装了 237 个独立事件)。

    本用例三条消息:**同方向、同类型、actor 全为 unknown** → 内存必是 3 个事件
    → 库里必须 3 行。旧键下这里只会剩 1 行(用例会红)。
    """
    text = "【消息】某地发生突发事件,市场关注其对风险偏好的影响。"
    # ⚠️ **必须同时清掉 `entities`**:夹具默认带一个 `role=actor` 的实体,
    #    而归一化在 `actor` 为空时会**回落**到它(`actor_names()` 的回落路径)
    #    → 主体会被解析成 688012,那就不是 unknown 了(第一版用例就栽在这)。
    items = [label(i, scope="macro_policy", polarity="bearish", severity="medium",
                   event_type="geopolitics", transmission=["risk_appetite"],
                   actor="", entities=[], pool_impact=PoolImpact())
             for i in IDS[:3]]
    br = BatchResult(batch_id="b01", processed_ids=list(IDS[:3]), items=items,
                     stop_reason=STOP_FINALIZED, input_ids=list(IDS[:3]))
    out = _run(conn, [br], collect=fake_collect(
        raw=[{**RAW[j], "text": text + f"({j})"} for j in range(3)]))

    assert len(out["events"]) == 3, "unknown 各自成簇 → 内存里应是 3 个事件"
    n = conn.execute("SELECT COUNT(*) FROM news_event WHERE actor_id='unknown'"
                     ).fetchone()[0]
    n_all = conn.execute("SELECT COUNT(*) FROM news_event").fetchone()[0]
    assert n_all == 3, (f"落库丢了事件:内存 3 个 → 库里 {n_all} 行"
                        f"(旧唯一键会把同三元组压成 1 行)")


def test_migrate_rebuilds_news_event_unique_key(conn):
    """★ 老库的 `news_event` 换键迁移:**幂等**,且换完能装下同三元组的多个事件。"""
    from alphaprism.news.migrate import migrate

    ins = ("INSERT INTO news_event (run_id, trade_date, actor_id, direction,"
           " event_type, event_key, severity, polarity, scope, representative_id,"
           " member_ids, merge_log, status, admit_lamp)"
           " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)")
    base = ("R", "2026-09-29", "unknown", "down", "geopolitics",
            "unknown|down|geopolitics", "medium", "bearish", "macro_policy")

    # 先把表换成**旧键**形状(模拟本机那个已存在的生产库)
    conn.execute("DROP TABLE news_event")
    conn.executescript("""
        CREATE TABLE news_event (
          event_id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL,
          trade_date TEXT NOT NULL, actor_id TEXT NOT NULL, direction TEXT NOT NULL,
          event_type TEXT NOT NULL, event_key TEXT NOT NULL, severity TEXT NOT NULL,
          polarity TEXT NOT NULL, scope TEXT NOT NULL, representative_id INTEGER,
          member_ids TEXT, merge_log TEXT, status TEXT NOT NULL DEFAULT 'merged',
          admit_lamp INTEGER DEFAULT 0,
          UNIQUE (run_id, actor_id, direction, event_type));
    """)
    conn.commit()
    old_upsert = (" ON CONFLICT(run_id, actor_id, direction, event_type)"
                  " DO UPDATE SET representative_id=excluded.representative_id")
    conn.execute(ins + old_upsert, base + (1, "[1]", "[]", "merged", 1))
    conn.execute(ins + old_upsert, base + (2, "[2]", "[]", "merged", 1))
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM news_event").fetchone()[0] == 1, \
        "旧键下同三元组的两个独立事件被压成 1 行 —— 这正是要修的"

    res = migrate(conn)
    assert res["news_event_rebuilt"] is True
    # 新键:同三元组、不同代表消息 → 各占一行
    conn.execute(ins, base + (3, "[3]", "[]", "merged", 1))
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM news_event").fetchone()[0] == 2
    assert migrate(conn)["news_event_rebuilt"] is False, "换键必须幂等"
    # 索引也重建好了(否则查询会退化成全表扫)
    idx = {r["name"] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='news_event'")}
    assert {"idx_news_event_run", "idx_news_event_type", "idx_news_event_key"} <= idx


# ================================================================ 增量复用


def _real_raw(*idx: int) -> list[dict]:
    """`RAW` 的副本,但 `id` 换成**库里真实的 `news_raw.id`**。

    ⚠️ 模块级 `RAW` 的 id 是硬编码的 11-14(仅作占位),`fake_collect` 只在
    它自己的副本上回填真 id。凡是要按 id 查库的地方都必须用本函数 ——
    否则查询恒为空,测试会"通过"地验证一个空集合。
    """
    return [{**RAW[i], "id": IDS[i]} for i in (idx or range(len(RAW)))]



def test_reuse_safe_roundtrips_real_db_json(conn):
    """★ `_reuse_safe` 必须能读懂**库里真实落下的 JSON**。

    这是复用链路最易错的一环:`pool_impact` 存的是 JSON **对象**,
    `entities`/`transmission` 存的是 JSON **数组** —— 若用同一个
    "强制转 list" 的解析器,`pool_impact` 会静默变成 `{}`(丢池指向)。
    """
    good = BatchResult(batch_id="b01", processed_ids=[IDS[0]], items=[label(IDS[0])],
                       stop_reason=STOP_FINALIZED, input_ids=[IDS[0]])
    _run(conn, [good], collect=fake_collect(raw=[RAW[0]]))

    known = P._reuse_safe(conn, _real_raw(0))
    assert set(known) == {IDS[0]}, "应命中 1 条已标注标签"
    it = known[IDS[0]]
    assert it.id == IDS[0]
    assert it.scope == "company" and it.polarity == "bearish"
    assert it.event_type == "corporate_earnings"
    assert it.pool_impact.symbols == ["688012"], "pool_impact 对象未被解析丢字段"
    assert it.transmission == ["supply_chain"], "transmission 数组往返"
    assert [e.canonical for e in it.entities] == ["中微公司"], "entities 往返"


def test_reuse_safe_skips_degraded_labels(conn):
    """★ 降级标签**不**可复用 —— 复用等于把上次的失败固化成"已完成"。"""
    bad = BatchResult(batch_id="b01", processed_ids=[IDS[0]], items=[label(IDS[0])],
                      stop_reason=STOP_BATCH_CALLS, degraded=True, input_ids=[IDS[0]])
    _run(conn, [bad], collect=fake_collect(raw=[RAW[0]]))
    assert conn.execute("SELECT degraded FROM news_label").fetchone()[0] == 1
    assert P._reuse_safe(conn, _real_raw(0)) == {}, "降级标签必须重新送模型"


def test_reuse_safe_drops_poison_row_without_raising(conn):
    """★ 一行脏数据**只丢它自己**,不能让整轮盘前挂掉。"""
    good = BatchResult(batch_id="b01", processed_ids=[IDS[0]], items=[label(IDS[0])],
                       stop_reason=STOP_FINALIZED, input_ids=[IDS[0]])
    _run(conn, [good], collect=fake_collect(raw=[RAW[0]]))
    # 手工把枚举改成非法值(模拟枚举演进/人工改库)
    conn.execute("UPDATE news_label SET scope='bogus_scope' WHERE message_id=?", (IDS[0],))
    conn.commit()
    known = P._reuse_safe(conn, _real_raw(0))      # 不抛异常
    assert known == {}, "非法枚举的行应被丢弃(该条重新送模型)"


def test_pipeline_passes_reuse_to_agent(conn, monkeypatch, tmp_path):
    """★ 端到端:第二轮真的把**已标注**的消息交给 Agent 复用(零 LLM)。

    走真实 `run_agent`(只把 `next_action` 换成脚本驱动),因此验证的是
    "pipeline → run_agent → 复用"这条**真接线**,而不是打桩后的假路径。
    """
    import re

    from alphaprism.news import agent as A

    def _driver(prompt: str) -> dict:
        """听话的假模型:从提示词读本批 id → 全量 classify → finalize。

        本模块**不能**复用 `tests/test_news_agent.py` 的 `auto_driver`(不同模块),
        故此处就地实现一个等价的最小版。
        """
        ids = sorted({int(x) for x in re.findall(r"^- id=(\d+)", prompt, re.M)})
        done = _driver.done
        todo = [i for i in ids if i not in done]
        if todo:
            done.update(todo)
            return {"tool": "classify",
                    "args": {"items": [_label_json(i) for i in todo]}}
        return {"tool": "finalize", "args": {"processed_ids": ids}}
    _driver.done: set = set()

    def _label_json(i: int) -> dict:
        """`LabelItem` → JSON 对象(Agent 的 classify 收 JSON,不收 dataclass)。"""
        it = label(i)
        return {"id": it.id, "scope": it.scope, "polarity": it.polarity,
                "severity": it.severity, "event_type": it.event_type,
                "entities": [{"name": e.name, "canonical": e.canonical,
                              "type": e.type, "role": e.role} for e in it.entities],
                "transmission": list(it.transmission),
                "pool_impact": {"industries": list(it.pool_impact.industries),
                                "symbols": list(it.pool_impact.symbols)},
                "event_label": "探针", "reasoning": "探针"}

    real_run_agent = A.run_agent
    seen: dict = {}

    def spy(raw, pool, **kw):
        seen["reuse"] = kw.get("reuse")
        return real_run_agent(raw, pool, next_action=_driver, **kw)

    monkeypatch.setattr(P, "run_agent", spy)
    # ★ 出厂默认已切 `l1`(2026-09-28),本用例守的是 **Agent 路径**的复用接线
    #   → 显式钉住被测模式,否则 pipeline 走 L1,`run_agent` 根本不会被调用。
    monkeypatch.setattr(P, "pipeline_mode", lambda _cfg: "agent")

    def go():
        # ⚠️ 必须直接调 `run_morning_pipeline`:`_run` 会把 `agent_runner=None`
        # 兜成默认假 Agent,那样就**绕过**了真实复用接线,测了个寂寞。
        # ⚠️ `trace_base_dir` 必须给:真 `run_agent` 会建 `NewsTrace`,不给就落到
        # **生产的 `data/news/traces/`** —— 测试污染生产目录(P0 已踩过一次)。
        return P.run_morning_pipeline(None, conn=conn, now=None,
                                      collect_fn=fake_collect(), agent_runner=None,
                                      trace_base_dir=tmp_path)

    # 第一轮:全量送模型(落库 4 条标签)
    r1 = go()
    assert seen["reuse"] == {}, "首轮库里没有标签 → 复用集为空"
    assert conn.execute("SELECT COUNT(*) FROM news_label").fetchone()[0] == len(IDS)
    assert r1["report"]["calls_total"] > 0, "首轮应真的调了模型"

    # 第二轮:同样 4 条消息,全部已标注 → 复用、零调用
    r2 = go()
    assert set(seen["reuse"]) == set(IDS), "第二轮应复用全部 4 条"
    assert r2["report"]["calls_total"] == 0, "★ 第二轮零 LLM 调用"
    assert r2["report"]["reused_count"] == len(IDS)
    assert r2["coverage"]["ratio"] == 1.0, "复用后覆盖率仍 100%"


def test_payload_finds_reused_labels_by_message_id(conn):
    """★ 复用行挂着**上一轮的 run_id** → `_payload` 必须按 message_id 取。

    否则复用越多,列表里"有事件、没原文"的空洞越多 —— 而且不会报错,
    只是静默少字段。这是复用功能**最隐蔽**的回归点。
    """
    br = BatchResult(batch_id="b01", processed_ids=sorted(IDS), items=[label(i) for i in IDS],
                     stop_reason=STOP_FINALIZED, input_ids=sorted(IDS))
    _run(conn, [br], collect=fake_collect())
    first_run = conn.execute("SELECT run_id FROM news_label LIMIT 1").fetchone()[0]

    # 第二轮用**另一个 run_id**,但标签行仍是第一轮的 run_id(upsert 不覆盖正常行)
    r2 = _run(conn, [br], collect=fake_collect(),
              agent_runner=fake_agent([br], run_id="20260925-1030-ffff"))
    assert r2["report"]["run_id"] != first_run
    reused_rows = conn.execute(
        "SELECT COUNT(*) FROM news_label WHERE run_id=?", (first_run,)).fetchone()[0]
    assert reused_rows == len(IDS), "正常行应保留旧 run_id(幂等设计)"

    # 关键断言:第二轮 payload 里的事件仍带原文
    texts = [e.get("text") for e in r2["events"]]
    assert texts, "第二轮应有事件"
    assert all(texts), f"标签行 run_id 不同时事件丢了原文: {texts}"
    assert any("中微公司" in (t or "") for t in texts), "原文内容应来自 news_raw"


def test_persist_run_stores_window_since_until(conn):
    """★ `collect_window` 发的键是 `since`/`until`(不是 `start`/`end`)。

    此前 `persist_run` 只读 `start`/`end` → 生产库 `window_start/end` **一直是 NULL**;
    测试夹具恰好用 `start`/`end`,所以测试通过而生产静默写 NULL。
    """
    br = BatchResult(batch_id="b01", processed_ids=sorted(IDS), items=[label(i) for i in IDS],
                     stop_reason=STOP_FINALIZED, input_ids=sorted(IDS))
    win = {"since": "2026-09-24T15:00", "until": "2026-09-25T09:15",
           "hours": 18.25, "trade_date": "2026-09-25", "batches": 1}
    _run(conn, [br], collect=fake_collect(window=win))
    row = conn.execute("SELECT window_start, window_end FROM news_run").fetchone()
    assert row["window_start"] == "2026-09-24T15:00", "since 键必须被识别"
    assert row["window_end"] == "2026-09-25T09:15", "until 键必须被识别"


def test_persist_run_stores_reused_count(conn):
    """复用读数必须进 `news_run` —— 否则"为什么周一还是 3 小时"查无实据。"""
    br = BatchResult(batch_id="b01", processed_ids=sorted(IDS), items=[label(i) for i in IDS],
                     stop_reason=STOP_FINALIZED, input_ids=sorted(IDS))
    _run(conn, [br], collect=fake_collect(),
         agent_runner=fake_agent([br], reused_count=4, reused_batches=1))
    row = conn.execute("SELECT reused_count, reused_batches FROM news_run").fetchone()
    assert row["reused_count"] == 4
    assert row["reused_batches"] == 1


def test_persist_run_stores_l1_model_and_preflight(conn):
    """★ **本轮用的哪个模型**必须落库(2026-09-28)。

    跨轮比较的前提:实测跨模型 `severity` 一致率只有 13%,所以"灯变了"
    必须先能分辨"风险变了"还是"换模型了"。
    """
    br = BatchResult(batch_id="b01", processed_ids=sorted(IDS), items=[label(i) for i in IDS],
                     stop_reason=STOP_FINALIZED, input_ids=sorted(IDS))
    _run(conn, [br], collect=fake_collect(),
         agent_runner=fake_agent([br], l1_model="modelscope/Qwen/Qwen3.5-27B",
                                 l1_preflight="modelscope/Qwen/Qwen3.5-27B 通过"))
    row = conn.execute("SELECT l1_model, l1_preflight FROM news_run").fetchone()
    assert row["l1_model"] == "modelscope/Qwen/Qwen3.5-27B"
    assert "通过" in row["l1_preflight"]

    # `agent` 路径没有这两项 → 落空串(**明确表示"不是 L1 轮"**,不是 NULL)
    conn.execute("DELETE FROM news_run")
    conn.commit()
    _run(conn, [br])
    row = conn.execute("SELECT l1_model, l1_preflight FROM news_run").fetchone()
    assert row["l1_model"] == "" and row["l1_preflight"] == ""


# ================================================================ 幂等

def test_news_label_idempotent_across_runs(conn):
    """★ 关键:同一消息在两次 run 只存**一行** → 验证不会被重复计数。

    主键是 `message_id` **单列**;若加 `run_id` 进主键,验证会做两遍 →
    应验率分母虚增(§4.1)。
    """
    items = [label(IDS[0])]
    br = BatchResult(batch_id="b01", processed_ids=[IDS[0]], items=items,
                     stop_reason=STOP_FINALIZED, input_ids=[IDS[0]])
    _run(conn, [br], collect=fake_collect(raw=[RAW[0]]))
    _run(conn, [br], collect=fake_collect(raw=[RAW[0]]),
         agent_runner=fake_agent([br], run_id="20260925-0930-ef01"))
    assert conn.execute("SELECT COUNT(*) FROM news_label").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM news_run").fetchone()[0] == 2


def test_normal_run_overwrites_degraded_label_only(conn):
    """覆盖方向:降级行**可被**正常行修正;正常行**不被**降级行污染。"""
    good = BatchResult(batch_id="b01", processed_ids=[IDS[0]], items=[label(IDS[0])],
                       stop_reason=STOP_FINALIZED, input_ids=[IDS[0]])
    bad = BatchResult(batch_id="b01", processed_ids=[IDS[0]],
                      items=[label(IDS[0], severity="high")],
                      stop_reason=STOP_BATCH_CALLS, degraded=True, input_ids=[IDS[0]])
    # 先降级后正常 → 被修正
    _run(conn, [bad], collect=fake_collect(raw=[RAW[0]]))
    assert _sev(conn) == "high"
    _run(conn, [good], collect=fake_collect(raw=[RAW[0]]))
    assert _sev(conn) == "medium"
    # 先正常后降级 → 不被污染
    _run(conn, [bad], collect=fake_collect(raw=[RAW[0]]))
    assert _sev(conn) == "medium"


def test_news_raw_idempotent_by_trade_date_ts_text(conn):
    """`(trade_date, ts, text)` 唯一 → 同一消息重复采集**不新增行**,且 id 稳定。

    id 稳定是覆盖率比对的前提(collect 的 `INSERT OR IGNORE` + 回查就是为此)。
    """
    items = [label(IDS[0])]
    br = BatchResult(batch_id="b01", processed_ids=[IDS[0]], items=items,
                     stop_reason=STOP_FINALIZED, input_ids=[IDS[0]])
    before = conn.execute("SELECT COUNT(*) FROM news_raw").fetchone()[0]
    out1 = _run(conn, [br], collect=fake_collect(raw=[RAW[0]]))
    out2 = _run(conn, [br], collect=fake_collect(raw=[RAW[0]]))
    assert conn.execute("SELECT COUNT(*) FROM news_raw").fetchone()[0] == before
    assert out1["coverage"]["total"] == out2["coverage"]["total"] == 1


# ================================================================ ② 存疑/理由透出

def test_uncertain_fields_and_reasoning_reach_payload(conn):
    """★ §5.2「存疑标注」:`uncertain_fields` + `reasoning` 必须到达前端载荷。

    **缺陷**:两者早已持久化进 `news_label`(`store.persist_labels` 写、
    `label_rows` 也 `SELECT l.*` 取得到),但 `_payload` **从不把它们放进
    `events[]`** —— 前端 `app.js` / `index.html` 里 `uncertain` 与 `reasoning`
    的出现次数都是 **0**。数据白存,用户看不到 Agent 自述的不确定,
    与「不知道就说不知道」的灰灯原则(§3.2 判断存疑)相悖。
    """
    it = label(IDS[0], uncertain_fields=["severity", "transmission"],
               reasoning="原文只给区间,未给一致预期,故 severity 存疑。")
    br = BatchResult(batch_id="b01", processed_ids=[IDS[0]], items=[it],
                     stop_reason=STOP_FINALIZED, input_ids=[IDS[0]])
    out = _run(conn, [br], collect=fake_collect(raw=[RAW[0]]))

    evs = out["events"]
    assert evs, "应有事件簇"
    e = evs[0]
    assert e["uncertain_fields"] == ["severity", "transmission"]
    assert "severity 存疑" in e["reasoning"]


def test_payload_does_not_clobber_event_level_inconsistent(conn):
    """★ `events[].inconsistent` 由 `workflow.event_brief` 给出,**不得**被覆盖。

    它是**事件簇**层面的自洽性违规并集(§2.6),不是代表消息那一行的子集。
    `_payload` 里若顺手写 `e["inconsistent"] = rows[representative_id][...]`,
    就会把簇级并集换成单条消息的结果 → 静默丢信息。

    这里用**契约探针**:构造一条**必然**违反自洽性检查的消息(有事件键但
    没有 `role=actor` 实体),确认它出现在事件簇的并集里 —— 即 `_payload`
    没有把它冲掉。
    """
    from alphaprism.news.workflow import check_self_consistency

    # 有 event_type 但**无 actor 实体** → 违反自洽性规则③
    bad = label(IDS[0], entities=[])
    assert check_self_consistency(bad), "构造的消息应触发自洽性违规"

    br = BatchResult(batch_id="b01", processed_ids=[IDS[0]], items=[bad],
                     stop_reason=STOP_FINALIZED, input_ids=[IDS[0]])
    out = _run(conn, [br], collect=fake_collect(raw=[RAW[0]]))

    assert out["events"], "应有事件簇"
    inc = out["events"][0].get("inconsistent")
    assert inc, ("事件簇的 inconsistent 为空 —— 被代表消息的子集覆盖了"
                 "(workflow 的并集应保留违规项)")


def test_uncertain_fields_tolerates_dirty_json(conn):
    """脏 JSON 不该让整个列表渲染挂掉(展示层要稳)。"""
    from alphaprism.news.pipeline import _as_json_list

    assert _as_json_list(None) == []
    assert _as_json_list("") == []
    assert _as_json_list("not json") == []
    assert _as_json_list('{"a":1}') == []            # dict 不是 list → 空
    assert _as_json_list('["x","y"]') == ["x", "y"]
    assert _as_json_list(["already"]) == ["already"]


# ================================================================ ③ 实体持久化

def test_entities_are_persisted(conn):
    """★ ③ `Entity` 必须落库 —— 否则看板 `entity_type` 维度无从统计。

    **缺陷**:`LabelItem.entities` 此前**没有任何一张表存它**(33 张表全无实体列),
    于是 `boards._enums` 里 `("entity_type", None, False)` 那一行被
    `if col is None: continue` **静默跳过** —— 看板上只有 2/3 个维度,
    而 `entity_type` 恰恰是最容易漏的一维(§5.3 表格第 7 项要求三维各一行)。
    """
    import json as _json_mod

    it = label(IDS[0], entities=[
        Entity(name="中微公司", canonical="中微公司", type="company", role="actor"),
        Entity(name="美国国务院", canonical="美国国务院", type="government_agency",
               role="target"),
    ])
    br = BatchResult(batch_id="b01", processed_ids=[IDS[0]], items=[it],
                     stop_reason=STOP_FINALIZED, input_ids=[IDS[0]])
    _run(conn, [br], collect=fake_collect(raw=[RAW[0]]))

    raw = conn.execute("SELECT entities FROM news_label WHERE message_id=?",
                       (IDS[0],)).fetchone()["entities"]
    ents = _json_mod.loads(raw)
    assert len(ents) == 2
    assert {e["type"] for e in ents} == {"company", "government_agency"}
    assert {e["role"] for e in ents} == {"actor", "target"}
    assert ents[0]["canonical"] == "中微公司"


def test_enums_board_has_all_three_dimensions(conn):
    """★ ③ 枚举看板必须有 **3** 个维度(`entity_type` 不再被跳过)。"""
    from alphaprism.news.boards import _enums

    it = label(IDS[0])
    br = BatchResult(batch_id="b01", processed_ids=[IDS[0]], items=[it],
                     stop_reason=STOP_FINALIZED, input_ids=[IDS[0]])
    _run(conn, [br], collect=fake_collect(raw=[RAW[0]]))

    board = _enums(conn)
    fields = [d["field"] for d in board["dimensions"]]
    assert fields == ["event_type", "transmission", "entity_type"], \
        f"应有三个维度,实际 {fields}"


def test_enums_entity_type_counts_other(conn):
    """`entity_type=other` 的消息要被计进 `other`(逃生口用量是枚举体检的核心)。"""
    from alphaprism.news.boards import _enums

    it = label(IDS[0], entities=[
        Entity(name="某新型主体", canonical="某新型主体", type="other", role="actor")])
    br = BatchResult(batch_id="b01", processed_ids=[IDS[0]], items=[it],
                     stop_reason=STOP_FINALIZED, input_ids=[IDS[0]])
    _run(conn, [br], collect=fake_collect(raw=[RAW[0]]))

    dim = {d["field"]: d for d in _enums(conn)["dimensions"]}
    assert dim["entity_type"]["other"] == 1
    assert dim["entity_type"]["n"] == 1
    assert dim["entity_type"]["other_rate"] == 1.0


def test_enums_entity_type_denominator_is_messages_with_entities(conn):
    """无实体的消息**不计入** `entity_type` 分母(否则会显得覆盖率虚低)。"""
    from alphaprism.news.boards import _enums

    with_e = label(IDS[0])
    without = label(IDS[1], entities=[])
    br = BatchResult(batch_id="b01", processed_ids=[IDS[0], IDS[1]],
                     items=[with_e, without],
                     stop_reason=STOP_FINALIZED, input_ids=[IDS[0], IDS[1]])
    _run(conn, [br], collect=fake_collect(raw=[RAW[0], RAW[1]]))

    dim = {d["field"]: d for d in _enums(conn)["dimensions"]}
    assert dim["event_type"]["n"] == 2          # 全部消息
    assert dim["entity_type"]["n"] == 1         # 只有带实体的那条
    assert "分母" in dim["entity_type"]["note"]


# ================================================================ ④ 最长匹配

def test_longest_match_is_persisted_and_counted(conn, monkeypatch):
    """★ ④ `longest_match` 必须落库并被看板计数。

    **缺陷**:`normalize.normalize_actor` 早就返回了 `meta["longest_match"]` /
    `meta["candidates"]`,但 `store.persist_labels` **从不落库**,
    `boards._actors()` 也从不统计 —— 而 `BOARDS["actors"]` 的描述里
    明写着"最长匹配触发次数"。描述承诺了,数据却不存在。
    """
    from alphaprism.news import pipeline as _P
    from alphaprism.news.boards import _actors

    # 别名表:让 "中微公司" 同时命中 "中微" 与 "中微公司" → candidates=2 → 触发最长匹配
    alias = {"中微": {"id": "688012", "type": "company"},
             "中微公司": {"id": "688012", "type": "company"}}
    monkeypatch.setattr(_P, "effective_alias_table", lambda cfg, pool: dict(alias))

    it = label(IDS[0])
    br = BatchResult(batch_id="b01", processed_ids=[IDS[0]], items=[it],
                     stop_reason=STOP_FINALIZED, input_ids=[IDS[0]])
    _run(conn, [br], collect=fake_collect(raw=[RAW[0]]))

    row = conn.execute("SELECT actor_id, alias_candidates, longest_match "
                       "FROM news_label WHERE message_id=?", (IDS[0],)).fetchone()
    assert row["actor_id"] == "688012"
    assert row["alias_candidates"] == 2, "应同时命中两个别名"
    assert row["longest_match"] == 1, "candidates>1 → 最长匹配被触发"

    board = _actors(conn)
    assert board["longest_match"] == 1
    assert board["collision_messages"] == 1
    assert board["max_candidates"] == 2


def test_longest_match_zero_when_no_collision(conn, monkeypatch):
    """无子串碰撞时 `longest_match` 为 0(不能虚报触发次数)。"""
    from alphaprism.news import pipeline as _P
    from alphaprism.news.boards import _actors

    monkeypatch.setattr(_P, "effective_alias_table",
                        lambda cfg, pool: {"中微公司": {"id": "688012", "type": "company"}})

    it = label(IDS[0])
    br = BatchResult(batch_id="b01", processed_ids=[IDS[0]], items=[it],
                     stop_reason=STOP_FINALIZED, input_ids=[IDS[0]])
    _run(conn, [br], collect=fake_collect(raw=[RAW[0]]))

    board = _actors(conn)
    assert board["longest_match"] == 0
    assert board["max_candidates"] == 1


def test_actors_board_exposes_alias_hit_distribution(conn):
    """§5.3 第 8 项还要求「别名命中分布」—— 此前也没有。"""
    from alphaprism.news.boards import _actors

    it = label(IDS[0])
    br = BatchResult(batch_id="b01", processed_ids=[IDS[0]], items=[it],
                     stop_reason=STOP_FINALIZED, input_ids=[IDS[0]])
    _run(conn, [br], collect=fake_collect(raw=[RAW[0]]))

    board = _actors(conn)
    assert board["alias_hits"], "应有别名命中分布"
    assert board["alias_hits"][0]["name"] == "中微公司"
    assert board["alias_hits"][0]["n"] == 1


# ================================================================ 可观测性

def test_rejected_calls_is_persisted(conn):
    """★ 逐条被拒的标签数必须落库 —— 否则"静默丢标签"在看板上不可见。

    `_act_classify` 是**逐条接纳**(单条非法只丢该条),容错好;但代价是
    "丢了多少条"只存在于内存 report 里。真实 run 实测 434 条提交里 **63 条被拒
    (14.5%)** —— 这个数字此前**从不落库**,看板上完全看不到。
    """
    it = label(IDS[0])
    br = BatchResult(batch_id="b01", processed_ids=[IDS[0]], items=[it],
                     stop_reason=STOP_FINALIZED, input_ids=[IDS[0]])
    out = _run(conn, [br], collect=fake_collect(raw=[RAW[0]]))
    run_id = out["run_id"]
    row = conn.execute("SELECT rejected_calls FROM news_run WHERE run_id=?",
                       (run_id,)).fetchone()
    assert row is not None
    assert row["rejected_calls"] is not None, "该列必须被写入(可为 0,但不能是 NULL)"


def test_coverage_board_survives_missing_rejected_calls_column(conn):
    """★ 老库(未迁移)上 `_coverage` **不能抛** `no such column`。

    `init_db` 会调迁移,但 `db.py:522` 的 `_migrate_news` 有意"失败不阻断建库"
    —— 所以"列缺失"是**预期内**状态。看板必须降级到 0,而不是整块挂掉。
    (这是本次真实 run 验收时**实际踩到**的:`_coverage` 硬引用了新列。)
    """
    from alphaprism.news.boards import _coverage

    conn.execute("DROP TABLE IF EXISTS news_run")
    conn.execute(                                  # 旧版 DDL:无 rejected_calls
        "CREATE TABLE news_run (run_id TEXT PRIMARY KEY, trade_date TEXT,"
        " coverage REAL, uncovered_ids TEXT, uncovered_reason TEXT,"
        " raw_count INTEGER, dedup_count INTEGER)")
    conn.execute("INSERT INTO news_run(run_id, trade_date, coverage, raw_count,"
                 " dedup_count) VALUES('old1','2026-09-28',0.9,100,95)")
    conn.commit()

    board = _coverage(conn)                        # 不抛 = 通过
    assert board["runs"] == 1
    assert board["series"][0]["rejected"] == 0, "缺列时降级为 0"
    assert board["total_rejected"] == 0


def test_coverage_board_exposes_rejected_count(conn):
    """看板 coverage 板块要能读出被拒条数。"""
    from alphaprism.news.boards import _coverage

    it = label(IDS[0])
    br = BatchResult(batch_id="b01", processed_ids=[IDS[0]], items=[it],
                     stop_reason=STOP_FINALIZED, input_ids=[IDS[0]])
    _run(conn, [br], collect=fake_collect(raw=[RAW[0]]))

    board = _coverage(conn)
    assert board["series"], "应有 1 轮"
    assert "rejected" in board["series"][0]
    assert board["total_rejected"] == 0


# ================================================================ 迁移

def test_migrate_adds_pre_state_columns_idempotently(conn):
    """★ P4a:迁移幂等(连跑两次结果一致),且新表都在。"""
    from alphaprism.news.migrate import migrate

    cols = {r["name"] for r in conn.execute("PRAGMA table_info(pre_state)")}
    assert {"coverage", "degrade_reason", "event_hits", "run_id"} <= cols
    r1 = migrate(conn)
    r2 = migrate(conn)
    assert r1["added"] == [] and r2["added"] == []      # 已由 init_db 建好
    # `pre_state` 四列 + `news_label` 三列(③④)+ `news_run` 列(逐条拒绝计数 /
    # 增量复用读数 / **两级架构读数**)。
    # ⚠️ `degrade_reason` 在这里**同名字**:`pre_state` 与 `news_run` 各有一列,
    #    集合是跨表的名字并集,只会出现一次。
    assert set(r1["existing"]) == {
        "coverage", "degrade_reason", "event_hits", "run_id",
        "entities", "alias_candidates", "longest_match", "rejected_calls",
        "reused_count", "reused_batches",
        "pipeline_mode", "l1_repairs", "l2_targets", "l2_updated", "l2_calls",
        "l2_degraded",
        # ★ L1 的原始 `actor`(判定层字段)也走迁移补列
        "actor",
        # ★ 本轮 L1 实际用的模型 + 预检结论(跨轮比较的前提)
        "l1_model", "l1_preflight",
        # ★ 理解窗上界的账(§4④):max_hours / understood_hours /
        #   understood_count / dropped_messages
        "max_hours", "understood_hours", "understood_count", "dropped_messages",
        # ★ L2 展示打分(2026-10-01):importance / 理由 / 增强来源轮
        "importance", "importance_reason", "l2_run_id"}
    assert set(r1["tables"]) == {"news_raw", "news_label", "news_event", "news_run",
                                 "news_critique", "news_target",
                                 "news_target_verification"}
    assert all(v > 0 for v in r1["tables"].values())


def test_migrate_rollback_drops_only_new_verification_tables(conn):
    """★ P4a:回滚只 DROP P4a 的新表;`pre_state` 扩列**不回滚**(无害)。"""
    from alphaprism.news.migrate import rollback

    res = rollback(conn)
    assert res["dropped"] == ["news_target_verification", "news_target"]
    names = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert "news_target" not in names and "news_target_verification" not in names
    # 其余新表与扩列都还在(P3 的产物不受影响)
    assert {"news_raw", "news_label", "news_event", "news_run"} <= names
    assert {r["name"] for r in conn.execute("PRAGMA table_info(pre_state)")} >= {
        "coverage", "degrade_reason"}


def test_old_tables_untouched_by_migration(conn):
    """旧表全程冻结:迁移不得动 `important_news` / `catalyst_verification`。"""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(important_news)")}
    assert "run_id" not in cols                         # 旧表**没有** run_id(实测确认)
    assert conn.execute("SELECT COUNT(*) FROM important_news").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM catalyst_verification").fetchone()[0] == 0


# ================================================== 两级架构(L1 固定流水线 + L2)
#
# 这一组测的是**接线**(§8.7):`pipeline_mode` 真的换掉了理解层,而不是只换了个名字。
# 全部离线:LLM 出口由 `chat_fn` 注入(见 `run_morning_pipeline(chat_fn=...)`)。

_L1_SYS_MARK = "A 股盘前消息理解器"
_L2_SYS_MARK = "补充标注员"


def _ids_in(prompt: str) -> list[int]:
    """从 prompt 的 `- id=<n>` 行抽本批 id(L1/L2 的消息行格式一致)。"""
    import re
    return [int(x) for x in re.findall(r"^- id=(\d+)", prompt, re.M)]


def _l1_reply(prompt: str) -> str:
    """L1 假输出:每条 macro_policy + bearish + medium + actor=美国。"""
    import json
    return json.dumps({"items": [
        {"id": i, "scope": "macro_policy", "polarity": "bearish",
         "severity": "medium", "event_type": "monetary_policy",
         "transmission": ["liquidity"], "actor": "美国"}
        for i in _ids_in(prompt)]}, ensure_ascii=False)


def _make_chat(*, l2_entity: str = "美国国务院", l2_type: str = "government_agency",
               l2_boom: bool = False, l1_boom: bool = False):
    """一个能同时充当 L1 与 L2 出口的假 `chat_fn`(按系统提示词分流)。

    ⚠️ **分流靠提示词内容**,不是靠调用顺序 —— 顺序在补发/L2 分片下并不稳定。
    """
    import json

    def chat(messages: list[dict]):
        prompt = messages[-1]["content"]
        if _L2_SYS_MARK in prompt:
            if l2_boom:
                raise RuntimeError("L2 故意失败")
            return json.dumps({"items": [
                {"id": i,
                 "entities": [{"name": l2_entity, "canonical": l2_entity,
                               "type": l2_type, "role": "actor"}],
                 "event_label": f"事件{i}", "reasoning": "测试用一句话"}
                for i in _ids_in(prompt)]}, ensure_ascii=False)
        assert _L1_SYS_MARK in prompt, "未知提示词 —— 分流标记失效了"
        if l1_boom:
            raise RuntimeError("L1 故意失败")
        return _l1_reply(prompt)

    return chat


def _alias_cfg(**agent_over) -> _Cfg:
    """带别名表的 L1 配置 —— 别名是 actor_id 不变式测试的前提。"""
    cfg = _l1_cfg(**agent_over)
    cfg._data["news"]["actor_aliases"] = {
        "美国": {"id": "US", "type": "country"},
        # `美国国务院` 是**更长的**别名:一旦 L2 把细名补进 entities,
        # 重新归一化就会得到 US_STATE —— 这正是"灯与库可能对不上"的触发条件。
        "美国国务院": {"id": "US_STATE", "type": "government_agency"},
    }
    return cfg


def _run_l1(conn, cfg, chat, **kw):
    return P.run_morning_pipeline(cfg, conn=conn, now=None,
                                  collect_fn=fake_collect(), chat_fn=chat, **kw)


# ---------------------------------------------------------------- 模式选择

def test_pipeline_mode_defaults_to_agent():
    """★ 默认必须是 `agent`:新架构要能与旧架构 A/B,而不是"写完就换"。"""
    assert P.pipeline_mode(_Cfg({})) == "agent"
    assert P.pipeline_mode(_Cfg({"news": {"agent": {}}})) == "agent"


def test_pipeline_mode_accepts_l1_case_insensitively():
    assert P.pipeline_mode(_Cfg({"news": {"agent": {"pipeline_mode": "l1"}}})) == "l1"
    assert P.pipeline_mode(_Cfg({"news": {"agent": {"pipeline_mode": " L1 "}}})) == "l1"


def test_unknown_pipeline_mode_warns_and_falls_back_to_agent(caplog):
    """未知取值**不静默**:告警 + 回落 `agent`(拼错 `l2` 不该悄悄跑成 L1)。"""
    import logging
    with caplog.at_level(logging.WARNING):
        got = P.pipeline_mode(_Cfg({"news": {"agent": {"pipeline_mode": "l2"}}}))
    assert got == "agent"
    assert any("pipeline_mode" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------- L1 走通

def test_l1_mode_runs_l1_not_agent_and_covers_everything(conn):
    """★ `pipeline_mode: l1` → 理解层真的换成 L1,且**全量覆盖**。

    4 条消息 / 一批 / 一次调用 —— L1 的"一进一出"在读数上就该长这样:
    `calls_total == 1`、`max_steps_hit == 0`(没有动作空间,不可能熔断)。
    """
    out = _run_l1(conn, _alias_cfg(), _make_chat())
    assert out["report"]["mode"] == "l1_fixed"
    assert out["report"]["calls_total"] == 1
    assert out["report"]["max_steps_hit"] is False
    assert out["report"]["l1_repairs"] == 0          # 首轮就给全 → 无补发
    assert out["coverage"]["ratio"] == 1.0
    assert out["coverage"]["uncovered_ids"] == []
    assert out["stats"]["items"] == 4
    assert out["lamp"]["level"] in ("green", "yellow", "red", "gray")
    # 灯用的是 L1 的 actor(别名表 → US),不是原文
    assert out["events"] and out["events"][0]["actor_id"] == "US"


def test_l1_mode_persists_mode_and_repairs_to_news_run(conn):
    """★ 两级架构读数必须**落库**:否则两轮 run 在库里长得一模一样,无从比对。"""
    out = _run_l1(conn, _alias_cfg(), _make_chat())
    row = conn.execute("SELECT pipeline_mode, l1_repairs, l2_targets, l2_updated, "
                       "l2_calls, l2_degraded FROM news_run WHERE run_id=?",
                       (out["run_id"],)).fetchone()
    assert row["pipeline_mode"] == "l1_fixed"
    assert row["l1_repairs"] == 0
    assert row["l2_targets"] > 0 and row["l2_updated"] > 0
    assert row["l2_calls"] >= 1 and row["l2_degraded"] == 0


def test_l1_repair_round_only_resends_missing_items(conn):
    """★ 有界补发:首轮漏一条 → 只补那一条(不是重发整批)。

    这是 L1 与旧 Agent 的关键差别之一:旧 Agent 的"再分类"会把整批重来。
    """
    seen: list[list[int]] = []

    def chat(messages: list[dict]):
        prompt = messages[-1]["content"]
        if _L2_SYS_MARK in prompt:
            return None                                   # L2 直接不干活(不影响灯)
        ids = _ids_in(prompt)
        seen.append(ids)
        if len(seen) == 1:
            ids = ids[:-1]                                # 首轮故意漏最后一条
        return _l1_reply_ids(ids)

    out = _run_l1(conn, _alias_cfg(), chat)
    assert len(seen) == 2, "首轮漏一条 → 应当只补发一轮"
    assert len(seen[1]) == 1, f"补发轮应只带漏掉的那条,实际 {seen[1]}"
    assert out["report"]["l1_repairs"] == 1
    assert out["coverage"]["ratio"] == 1.0


def _l1_reply_ids(ids: list[int]) -> str:
    import json
    return json.dumps({"items": [
        {"id": i, "scope": "macro_policy", "polarity": "bearish",
         "severity": "medium", "event_type": "monetary_policy",
         "transmission": ["liquidity"], "actor": "美国"} for i in ids]},
        ensure_ascii=False)


def test_l1_total_failure_goes_gray_not_green(conn):
    """★ L1 全挂 → **灰灯**(诚实),且覆盖率凭据如实为 0。

    这条守的是"不知道就说不知道":调用失败必须表现为"没数据",
    而不是"没风险"(灯绿)。
    """
    out = _run_l1(conn, _alias_cfg(l2_enabled=False), _make_chat(l1_boom=True))
    assert out["coverage"]["ratio"] == 0.0
    assert out["coverage"]["uncovered_ids"]
    assert out["lamp"]["level"] == "gray"
    assert out["report"]["degraded"] is True


def test_l1_unpinned_models_warns(caplog):
    """★ 未钉死模型要**响亮**:换模型 = 换标定 = 换灯色(§11.7)。"""
    import logging
    from alphaprism.news.l1 import run_l1
    from alphaprism.news.contract import PoolView
    with caplog.at_level(logging.WARNING):
        run_l1([], PoolView(), cfg=_Cfg({"news": {"agent": {}}}),
               chat_fn=lambda _m: None)
    assert any("未钉死" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------- L2 边界

def test_l2_enriches_representatives_and_reaches_the_payload(conn):
    """★ L2 只补展示字段,且**必须真的到得了界面**(写进库但界面看不到 = 白跑)。"""
    out = _run_l1(conn, _alias_cfg(), _make_chat())
    assert out["report"]["l2_updated"] > 0
    rid = out["events"][0]["representative_id"]
    row = conn.execute("SELECT event_label, reasoning, entities FROM news_label "
                       "WHERE message_id=?", (rid,)).fetchone()
    assert row["event_label"] == f"事件{rid}"
    assert row["reasoning"] == "测试用一句话"
    assert "美国国务院" in row["entities"]
    # 载荷里也要有(此前只读 workflow 的 event_label → L2 的值永远看不到)
    assert out["events"][0]["event_label_cn"] == f"事件{rid}"
    assert out["events"][0]["reasoning"] == "测试用一句话"


def test_l2_does_not_change_the_lamp(conn):
    """★ **L2 不影响灯**:同一条消息、同一份 L1 标签,开/关 L2 的灯逐字相同。

    两轮之间清掉 `news_label` —— 否则第二轮整批复用、零调用,测的就不是 L2 了。
    """
    off = _run_l1(conn, _alias_cfg(l2_enabled=False), _make_chat())
    conn.execute("DELETE FROM news_label")
    conn.commit()
    on = _run_l1(conn, _alias_cfg(l2_enabled=True), _make_chat())

    assert off["report"]["l2_targets"] > 0               # 有目标,但**一次都没跑**
    assert off["report"]["l2_calls"] == 0
    assert off["report"]["l2_degraded"] is False         # 是"关掉",不是"跑挂了"
    assert on["report"]["l2_updated"] > 0                # 打开 → 真的补了东西
    assert on["lamp"] == off["lamp"]
    assert on["coverage"] == off["coverage"]
    assert on["stats"] == off["stats"]
    assert ([e["representative_id"] for e in on["events"]]
            == [e["representative_id"] for e in off["events"]])


def test_l2_failure_leaves_lamp_and_coverage_untouched(conn):
    """★ L2 调用失败 → `l2_degraded=True`,而**灯/覆盖率一个字都不变**。"""
    good = _run_l1(conn, _alias_cfg(), _make_chat())
    conn.execute("DELETE FROM news_label")               # 清掉,避免复用干扰下一轮
    conn.commit()
    bad = _run_l1(conn, _alias_cfg(), _make_chat(l2_boom=True))

    assert good["report"]["l2_degraded"] is False
    assert bad["report"]["l2_degraded"] is True
    assert "L2 故意失败" in bad["report"]["l2_error"]
    assert bad["report"]["l2_updated"] == 0
    # 灯与覆盖率:L2 挂了也**完全一致**
    assert bad["lamp"] == good["lamp"]
    assert bad["coverage"] == good["coverage"]
    row = conn.execute("SELECT l2_degraded FROM news_run WHERE run_id=?",
                       (bad["run_id"],)).fetchone()
    assert row["l2_degraded"] == 1
    # 而**没有** L2 的那次供数:`l2_updated` 必须如实为 0(不是"假装成功")
    assert good["report"]["l2_updated"] > 0


# ================================================== 灯为什么灰（失败归因）
#
# ⚠️ 背景实测:钉死模型的免费日额度耗尽后,连 1 条消息的调用都 429,当时库里只剩
# `coverage` 掉一个数 —— 分不清"模型没额度"还是"消息有问题"。

def test_gray_lamp_carries_the_provider_cause(conn, monkeypatch):
    """★ 灰灯的 `reasons` 必须带上 **LLM 层的失败归因**,并落进 `degrade_reason`。

    用 monkeypatch 打桩 `llm.failure_summary`(真实 HTTP 账由 llm 组的单测背书,
    这里只验证**接线**:归因 → `lamp.reasons` → 载荷 → 库里两处)。
    """
    import alphaprism.llm as LL

    monkeypatch.setattr(LL, "failure_summary",
                        lambda before=None: ["限流/额度:p1/m1(连续3次)"])
    # degraded 批 → 灯灰
    br = BatchResult(batch_id="b01", processed_ids=[], items=[],
                     stop_reason=STOP_BATCH_CALLS, degraded=True,
                     input_ids=list(IDS))
    out = _run(conn, [br])

    assert out["lamp"]["level"] == "gray"
    assert "限流/额度:p1/m1(连续3次)" in out["lamp"]["reasons"], \
        f"归因必须进灯;实际 reasons={out['lamp']['reasons']!r}"
    row = conn.execute("SELECT degrade_reason FROM news_run WHERE run_id=?",
                       (out["run_id"],)).fetchone()
    assert "限流/额度" in row["degrade_reason"], f"实际 {row['degrade_reason']!r}"


def test_gray_lamp_cause_hidden_when_there_is_no_provider_traffic(conn, monkeypatch):
    """★ 没有任何真实 LLM 流量的轮子,不得**凭空编**一条归因。

    `chat_fn` 注入 → `llm.chat` 从未被调 → 基线为 `None` → 归因整段跳过。
    (实测反例的镜像:额度耗尽那轮该有归因;而纯离线轮无需编。)
    """
    import alphaprism.llm as LL

    calls: list = []
    monkeypatch.setattr(LL, "failure_summary",
                        lambda *a, **k: (calls.append(a), ["x"])[1])
    out = _run_l1(conn, _alias_cfg(), lambda _m: "not-json")   # 输出解析不了 → 灰灯

    assert out["lamp"]["level"] == "gray"
    assert calls == [], f"`failure_summary` 不该被调用;实际 {calls}"
    assert all("额度" not in r for r in out["lamp"]["reasons"]), \
        f"没有真实 LLM 失败就不该出现归因;实际 {out['lamp']['reasons']!r}"


# ================================================== 复用的幂等性(actor 必须能读回)
#
# ★ 这一组守的是一个**实测抓到的缺陷**(2026-09-28):
#   `_reuse_safe` 重构 `LabelItem` 时没有 `actor`(因为 `news_label` 根本没有这一列),
#   而 L1 **只发 `actor`、不发 `entities`** → 复用轮的整批 `actor_id` 退化成 `unknown`
#   → 事件键与池内锚定全变 → **同一批消息"全新跑"与"全复用跑"的灯不一样**
#   (实测:`l2_targets` 727 → 882)。

def test_reuse_roundtrips_l1_actor_and_keeps_actor_id(conn):
    """★★ 第二轮(全复用、零调用)必须与首轮得到**同一个** `actor_id` 与**同色灯**。

    ⚠️ **灯的比对要按"判定字段"比,不能整字典比**:`lamp["hits"]` 里带着展示字段
    `event_label`,而它在两轮里天然不同 —— 首轮 workflow 跑在 L2 **之前**(标签还是空),
    复用轮读回的行已经含 L2 写进去的展示字段。这不影响灯色,也不是缺陷;
    但它说明"灯载荷"里混着展示字段,整字典相等是个过强的断言。
    """
    cfg = _alias_cfg()
    chat = _make_chat()

    first = _run_l1(conn, cfg, chat)
    assert first["report"]["calls_total"] > 0, "首轮应当真的调用模型"
    rid = first["events"][0]["representative_id"]
    assert first["events"][0]["actor_id"] == "US"

    second = _run_l1(conn, cfg, chat)
    assert second["report"]["calls_total"] == 0, "第二轮应整批复用、零调用"
    assert second["report"]["reused_count"] > 0
    rid2 = second["events"][0]["representative_id"]
    assert rid2 == rid, "复用轮的事件簇代表都变了 —— 事件键已经不可比"
    assert second["events"][0]["actor_id"] == "US", (
        "复用轮丢了 L1 的 `actor` → actor_id 退化成 unknown/别的值;"
        "这会让同一批消息两轮的灯不一样")

    # ★ 判定字段与灯色:两轮必须**逐字相同**
    def _judge(lamp: dict) -> dict:
        return {"level": lamp.get("level"), "hits_n": lamp.get("hits_n"),
                "reasons": lamp.get("reasons"), "medium_n": lamp.get("medium_n"),
                "bonus": lamp.get("bonus"),
                "hits": sorted((h.get("event_key"), h.get("actor_id"),
                                h.get("direction"), h.get("severity"))
                               for h in (lamp.get("hits") or []))}

    assert _judge(second["lamp"]) == _judge(first["lamp"]), "同输入两轮的灯必须一致"
    assert second["stats"] == first["stats"]


def test_actor_survives_the_db_roundtrip(conn):
    """★ 判定层字段必须能在库里**原样读回**(这是复用的前提,不是审计需求)。"""
    out = _run_l1(conn, _alias_cfg(), _make_chat())
    rid = out["events"][0]["representative_id"]
    row = conn.execute("SELECT actor FROM news_label WHERE message_id=?",
                       (rid,)).fetchone()
    assert row["actor"] == "美国", f"L1 的 actor 没落库;实际 {row['actor']!r}"


def test_l2_finer_entities_do_not_move_actor_id(conn):
    """★★ **L2 补细 `entities` 不得改掉 `actor_id`** —— 一轮之内与跨轮都不得。

    触发条件(实测踩过):L1 粗标 `actor=美国` → `US`;L2 把 `entities` 补成
    `美国国务院`。若归一化去看 `entities`,就会得到 `US_STATE`(最长匹配优先),
    会出现 **灯里是 US、库里是 US_STATE**;更贵的是**跨轮**:下一轮复用读回同一行,
    灯就跟着漂(实测 `l2_targets` 727 → 882)。
    修法两条:① `actor_names` 在 `actor` 非空时**只**用它;
    ② 落库复用 `workflow` 算出的 `actor_map`(不重算)。
    """
    from alphaprism.news.normalize import effective_alias_table, normalize_label

    cfg = _alias_cfg()
    out = _run_l1(conn, cfg, _make_chat(l2_entity="美国国务院"))
    rid = out["events"][0]["representative_id"]
    row = conn.execute("SELECT actor_id, entities FROM news_label WHERE message_id=?",
                       (rid,)).fetchone()
    # 灯与库一致(都是 L1 的粗标结果)
    assert out["events"][0]["actor_id"] == "US"
    assert row["actor_id"] == "US"
    # 而且 **L2 真的补上了更细的实体**(否则这个用例是空跑)
    assert "美国国务院" in (row["entities"] or "")

    # 反证:拿**L2 补完的**那份标签重算,**仍然**必须是 US
    # —— 判定层的归一化只看判定层字段。
    enriched = LabelItem(id=rid, scope="macro_policy", polarity="bearish",
                         severity="medium", event_type="monetary_policy",
                         actor="美国", entities=[
                             Entity(name="美国国务院", canonical="美国国务院",
                                    type="government_agency", role="actor")])
    again, _ = normalize_label(enriched, effective_alias_table(cfg, POOL))
    assert again == "US", "L2 的 entities 又参与了归一化 —— 灯会跨轮漂"
    # 回落路径仍然活着:老行没有 `actor`,只能靠 entities(此时取最长)
    legacy = LabelItem(id=rid, scope="macro_policy", polarity="bearish",
                       severity="medium", event_type="monetary_policy", actor="",
                       entities=[Entity(name="美国国务院", canonical="美国国务院",
                                        type="government_agency", role="actor")])
    assert normalize_label(legacy, effective_alias_table(cfg, POOL))[0] == "US_STATE"


# ---------------------------------------------------------------- 理解窗上界(§4④)

def test_understanding_window_clips_oldest_beyond_max_messages(conn):
    """★ `max_messages` 上界:超界按**时间倒序**截取 —— 丢的是最旧的(§4.3)。

    RAW 四条时间:07:40 / 07:41 / 02:30 / 03:10 → 保留最新的 2 条
    (07:41、07:40),截掉 02:30 与 03:10 的两条。
    """
    out = _run_l1(conn, _l1_cfg(max_messages=2), _make_chat())
    assert out["report"]["input_count"] == 2
    assert out["window"]["dropped_messages"] == 2
    assert out["coverage"]["total"] == 2            # 覆盖率以**理解输入集**为分母
    assert out["coverage"]["ratio"] == 1.0
    times = {e["time"] for e in out["events"]}
    assert times <= {"2026-09-25T07:40", "2026-09-25T07:41"}, times


def test_understanding_window_max_hours_keeps_recent(conn):
    """`max_hours` 上界:只理解最近 N 小时(普通隔夜窗不受影响的反例同文件验证)。"""
    out = _run_l1(conn, _l1_cfg(max_hours=1), _make_chat())
    assert out["report"]["input_count"] == 2        # 07:40 / 07:41 在最新 1h 内
    assert out["window"]["dropped_messages"] == 2


def test_understanding_window_default_off(conn):
    """不配置上界 → 行为与旧路径完全一致(一条不裁)。"""
    out = _run_l1(conn, _l1_cfg(), _make_chat())
    assert out["report"]["input_count"] == len(RAW)
    assert "dropped_messages" not in out["window"]
