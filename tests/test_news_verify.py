# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""P4b 验收:验证层(零 LLM)。

验收项(§六 P4b):
  - **个股消息可验证**(当前不可);
  - `unresolved` 计数正确(`"证监会对某公司立案调查"` 应进 `unresolved`,
    **这是正常结果不是失败**);
  - `aggregate_stats` 换数据源 + 换维度,分层**保持单维**;
  - critique 回填后 `verdict` **不再全为 NULL**;
  - 旧表全程冻结(分表读、分别标注)。
"""
from __future__ import annotations

import json

import pytest

from alphaprism.news import verify as V

# ---------------------------------------------------------------- 夹具


@pytest.fixture(autouse=True)
def _no_network(conn, monkeypatch):
    """**禁止测试联网**:基准指数改从测试库的 `etf_kline_daily` 读。

    ⚠️ 不打这个桩会有两个后果:① 测试去拉真实指数,慢且不确定;
    ② **测试会依赖实时行情** —— `excess` 由真实指数算出,断言随行情漂移。
    现在基准完全由测试控制(写 `000001.SH` 的 K 线即可),确定性可复现。
    """
    import pandas as pd

    def _from_db(symbol, start=None, end=None):
        rows = conn.execute(
            "SELECT trade_date, close FROM etf_kline_daily WHERE symbol=? "
            "ORDER BY trade_date", (symbol,)).fetchall()
        return pd.DataFrame([{"trade_date": r["trade_date"], "close": r["close"]}
                             for r in rows])

    monkeypatch.setattr("alphaprism.morning_verify.fetch_index_daily", _from_db,
                        raising=False)
    monkeypatch.setattr("alphaprism.fetchers.etf_kline.fetch_index_daily", _from_db,
                        raising=False)


@pytest.fixture()
def conn(tmp_path):
    from alphaprism import db as dbmod

    c = dbmod.connect(tmp_path / "t.db")
    dbmod.init_db(c)
    # 池内:一只 ETF(半导体行业)+ 两只个股(同行业,一只另属贵金属)
    dbmod.upsert_profile(c, "512480", "etf", ["881121.TI"], ["t"], "ok")
    dbmod.upsert_profile(c, "688012", "stock", ["881121.TI"], ["t"], "ok")
    dbmod.upsert_profile(c, "600547", "stock", ["881101.TI"], ["t"], "ok")
    dbmod.upsert_profile(c, "300750", "stock", ["881101.TI"], ["t"], "ok")
    c.commit()
    yield c
    c.close()


def _kline(conn, symbol: str, rows: list[tuple[str, float]]) -> None:
    for d, close in rows:
        conn.execute(
            "INSERT OR REPLACE INTO etf_kline_daily (symbol, trade_date, open, high,"
            " low, close, volume) VALUES (?,?,?,?,?,?,?)",
            (symbol, d, close, close, close, close, 1000))
    conn.commit()


def _bench(conn, closes=None) -> None:
    """写基准指数 K 线(**测试自己控制**):默认横盘,便于算出干净的应验/未应验。"""
    _kline(conn, V.INDEX_BENCH, closes or [
        ("2026-09-01", 3000.0), ("2026-09-02", 3000.0),
        ("2026-09-03", 3000.0), ("2026-09-04", 3000.0)])


def _label(conn, mid: int, *, polarity="bearish", scope="company",
           severity="medium", event_type="corporate_earnings", pi=None,
           run_id="r1", trade_date="2026-09-01") -> None:
    conn.execute(
        "INSERT OR REPLACE INTO news_label (message_id, run_id, trade_date, scope,"
        " polarity, severity, transmission, event_type, pool_impact, degraded)"
        " VALUES (?,?,?,?,?,?,?,?,?,0)",
        (mid, run_id, trade_date, scope, polarity, severity, '["policy"]',
         event_type, json.dumps(pi if pi is not None
                                else {"industries": [], "symbols": ["688012"]})))
    conn.commit()


# ================================================================ 标的解析

def test_individual_stock_message_is_verifiable(conn):
    """★ 验收硬项:**个股消息可验证**(旧链路因 UNIQUE 不含 symbol 而不可)。"""
    _label(conn, 1, pi={"industries": [], "symbols": ["688012"]})
    stat = V.resolve_targets(conn, run_id="r1")
    assert stat["ok"] == 1 and stat["unresolved"] == 0
    row = conn.execute("SELECT * FROM news_target").fetchone()
    assert (row["target_kind"], row["target_code"]) == ("stock", "688012")
    assert row["resolve_status"] == "ok" and row["variant"] == "post_critique"


def test_industry_message_uses_industry_etf(conn):
    """行业消息 → 该行业**池内 ETF** 优先。"""
    _label(conn, 1, scope="industry", event_type="tariff",
           pi={"industries": ["881121.TI"], "symbols": []})
    V.resolve_targets(conn, run_id="r1")
    rows = conn.execute("SELECT * FROM news_target").fetchall()
    assert [(r["target_kind"], r["target_code"]) for r in rows] == [("industry", "512480")]
    assert "ETF" in rows[0]["reason"]


def test_industry_without_etf_falls_back_to_pool_stocks(conn):
    """★ §3.5:行业无 ETF → 退化为**池内该行业个股组合**。

    个股**不再**因为"所属行业没有 ETF"而被排除出验证。
    """
    conn.execute("UPDATE instrument_profile SET kind='stock' WHERE symbol='512480'")
    conn.commit()
    _label(conn, 1, scope="industry", event_type="tariff",
           pi={"industries": ["881121.TI"], "symbols": []})
    V.resolve_targets(conn, run_id="r1")
    rows = conn.execute("SELECT * FROM news_target ORDER BY target_code").fetchall()
    codes = [r["target_code"] for r in rows]
    assert codes == ["512480", "688012"]            # 该行业下的全部池内标的
    assert all("无 ETF" in r["reason"] for r in rows)


def test_macro_message_resolves_to_index(conn):
    """宏观与政策类且无池内指向 → 大盘指数。"""
    _label(conn, 1, scope="macro_policy", event_type="monetary_policy",
           pi={"industries": [], "symbols": []})
    V.resolve_targets(conn, run_id="r1")
    row = conn.execute("SELECT * FROM news_target").fetchone()
    assert (row["target_kind"], row["target_code"]) == ("index", V.INDEX_BENCH)


def test_unresolvable_message_counts_as_unresolved_not_failure(conn):
    """★ 验收硬项:`"证监会对某公司立案调查"` → `unresolved` + **计数**。

    "某公司"根本不是实体,无论 Agent 多强都无法解析 ——
    **这是正常结果,不是失败**(§3.5)。该计数是 Agent 实体识别质量的指标。
    """
    _label(conn, 1, scope="company", event_type="regulatory_action",
           pi={"industries": [], "symbols": []})       # 公司级但无池内指向
    stat = V.resolve_targets(conn, run_id="r1")
    assert stat["unresolved"] == 1 and stat["unresolved_ids"] == [1]
    row = conn.execute("SELECT * FROM news_target").fetchone()
    assert row["resolve_status"] == "unresolved"
    assert "无法解析" in row["reason"]
    # 计数进看板
    u = V.unresolved_stats(conn)
    assert u["unresolved"] == 1 and u["labeled_messages"] == 1 and u["rate"] == 1.0


def test_resolve_status_has_no_excluded_value(conn):
    """`resolve_status` 取值只有 ok|partial|unresolved —— **不借用 `excluded`**。

    `instrument_profile` 的 `excluded` 指"标的本身不参与板块身份",含义不同(§4.1)。
    """
    _label(conn, 1, pi={"industries": [], "symbols": ["688012"]})
    _label(conn, 2, scope="company", pi={"industries": [], "symbols": []})
    V.resolve_targets(conn, run_id="r1")
    vals = {r["resolve_status"] for r in conn.execute(
        "SELECT resolve_status FROM news_target").fetchall()}
    assert vals <= {"ok", "partial", "unresolved"}


def test_resolve_targets_is_idempotent(conn):
    _label(conn, 1, pi={"industries": [], "symbols": ["688012"]})
    V.resolve_targets(conn, run_id="r1")
    V.resolve_targets(conn, run_id="r1")
    assert conn.execute("SELECT COUNT(*) FROM news_target").fetchone()[0] == 1


def test_multiple_targets_per_message(conn):
    """多对多:一条消息可挂多个验证标的(旧 schema 的硬限制由此修掉)。

    本用例:显式指向 688012,同时行业 881101.TI **无 ETF** → 退化为池内该行业
    两只个股(600547 / 300750)。三者都要落成 target。
    """
    _label(conn, 1, pi={"industries": ["881101.TI"], "symbols": ["688012"]})
    V.resolve_targets(conn, run_id="r1")
    rows = conn.execute(
        "SELECT target_code FROM news_target ORDER BY target_code").fetchall()
    assert [r["target_code"] for r in rows] == ["300750", "600547", "688012"]


# ================================================================ N 日验证

def test_verify_pending_produces_outcomes(conn):
    """个股消息 → 3 日后应验(利空 + 价格下跌 + 跑输大盘)。"""
    _label(conn, 1, polarity="bearish", pi={"industries": [], "symbols": ["688012"]})
    _kline(conn, "688012", [("2026-09-01", 100.0), ("2026-09-02", 99.0),
                            ("2026-09-03", 98.0), ("2026-09-04", 95.0)])
    _bench(conn)
    V.resolve_targets(conn, run_id="r1")
    res = V.verify_pending(conn, n_days=(3,))
    assert res["verified"] == 1
    row = conn.execute("SELECT * FROM news_target_verification").fetchone()
    assert row["outcome"] == "应验" and row["n_day"] == 3
    assert row["excess"] is not None and row["excess"] < 0


def test_verify_pending_skips_unexpired(conn):
    _label(conn, 1, pi={"industries": [], "symbols": ["688012"]})
    _kline(conn, "688012", [("2026-09-01", 100.0), ("2026-09-02", 99.0)])
    V.resolve_targets(conn, run_id="r1")
    assert V.verify_pending(conn, n_days=(3,))["verified"] == 0


def test_verify_pending_is_idempotent(conn):
    _label(conn, 1, pi={"industries": [], "symbols": ["688012"]})
    _kline(conn, "688012", [("2026-09-01", 100.0), ("2026-09-02", 99.0),
                            ("2026-09-03", 98.0), ("2026-09-04", 95.0)])
    _bench(conn)
    V.resolve_targets(conn, run_id="r1")
    assert V.verify_pending(conn, n_days=(3,))["verified"] == 1
    assert V.verify_pending(conn, n_days=(3,))["verified"] == 0


def test_neutral_message_is_unjudgeable(conn):
    """中性消息无预期方向 → 无法判定(与旧 `_classify` 同口径)。"""
    _label(conn, 1, polarity="neutral", pi={"industries": [], "symbols": ["688012"]})
    _kline(conn, "688012", [("2026-09-01", 100.0), ("2026-09-02", 101.0),
                            ("2026-09-03", 102.0), ("2026-09-04", 103.0)])
    V.resolve_targets(conn, run_id="r1")
    V.verify_pending(conn, n_days=(3,))
    assert conn.execute("SELECT outcome FROM news_target_verification"
                        ).fetchone()[0] == "无法判定"


def test_each_message_verified_independently_of_clustering(conn):
    """★ §3.6:每条消息**独立进验证**,不因聚类而合并。"""
    for mid in (1, 2):
        _label(conn, mid, pi={"industries": [], "symbols": ["688012"]})
    _kline(conn, "688012", [("2026-09-01", 100.0), ("2026-09-02", 99.0),
                            ("2026-09-03", 98.0), ("2026-09-04", 95.0)])
    _bench(conn)
    V.resolve_targets(conn, run_id="r1")
    assert V.verify_pending(conn, n_days=(3,))["verified"] == 2   # 两条各自一条结果
    assert conn.execute("SELECT COUNT(*) FROM news_target_verification"
                        ).fetchone()[0] == 2


# ================================================================ 聚合(单维)

def _seed_verified(conn, mid, *, scope, severity, event_type, polarity,
                   outcome, excess, n_day=20, trade_date="2026-09-01"):
    _label(conn, mid, polarity=polarity, scope=scope, severity=severity,
           event_type=event_type, pi={"industries": [], "symbols": ["688012"]},
           trade_date=trade_date)
    V.resolve_targets(conn, run_id="r1")
    tid = conn.execute("SELECT id FROM news_target WHERE message_id=?",
                       (mid,)).fetchone()[0]
    conn.execute("INSERT OR REPLACE INTO news_target_verification "
                 "(target_id, n_day, outcome, excess) VALUES (?,?,?,?)",
                 (tid, n_day, outcome, excess))
    conn.commit()


def test_aggregate_stats_uses_new_source_and_dims(conn):
    """★ 验收硬项:数据源换成新表,维度换成 `(scope/severity/event_type)`。"""
    _seed_verified(conn, 1, scope="macro_policy", severity="high",
                   event_type="monetary_policy", polarity="bearish",
                   outcome="应验", excess=-0.03)
    _seed_verified(conn, 2, scope="company", severity="medium",
                   event_type="corporate_earnings", polarity="bearish",
                   outcome="未应验", excess=0.01)
    st = V.aggregate_stats(conn, n_day=20)
    assert st["source"] == "new"
    assert st["dimensions"] == ["scope", "severity", "event_type"]
    assert {b["key"] for b in st["by_scope"]} == {"macro_policy", "company"}
    assert {b["key"] for b in st["by_event_type"]} == {"monetary_policy",
                                                       "corporate_earnings"}
    assert st["total"]["n"] == 2 and st["total"]["hit"] == 1


def test_aggregate_stats_is_single_dimension_not_cross(conn):
    """★ §5.4:分层**单维**,不做笛卡尔积交叉。

    若交叉,格子数一多每格就永远到不了 n≥20(样本量算术见 A.9)。
    """
    _seed_verified(conn, 1, scope="macro_policy", severity="high",
                   event_type="monetary_policy", polarity="bearish",
                   outcome="应验", excess=-0.03)
    _seed_verified(conn, 2, scope="company", severity="medium",
                   event_type="corporate_earnings", polarity="bearish",
                   outcome="应验", excess=-0.02)
    st = V.aggregate_stats(conn, n_day=20)
    # 单维:每维的 n 之和 = 总样本数(交叉则会被拆成更细的格子)
    assert sum(b["n"] for b in st["by_scope"]) == st["total"]["n"]
    assert sum(b["n"] for b in st["by_severity"]) == st["total"]["n"]
    assert sum(b["n"] for b in st["by_event_type"]) == st["total"]["n"]
    # 每个分层的键都是**单字段值**,不是组合键
    for b in st["by_scope"] + st["by_severity"] + st["by_event_type"]:
        assert "|" not in b["key"] and "/" not in b["key"]


def test_aggregate_stats_flags_small_samples(conn):
    """样本不足诚实标注(n < 20)。"""
    _seed_verified(conn, 1, scope="company", severity="low",
                   event_type="mna", polarity="bearish", outcome="应验", excess=-0.01)
    st = V.aggregate_stats(conn, n_day=20)
    assert st["total"]["small_sample"] is True
    assert all(b["small_sample"] for b in st["by_scope"])


def test_aggregate_stats_excludes_neutral(conn):
    _seed_verified(conn, 1, scope="company", severity="low", event_type="mna",
                   polarity="neutral", outcome="无法判定", excess=None)
    assert V.aggregate_stats(conn, n_day=20)["total"]["n"] == 0


def test_alpha_curve_one_point_per_message(conn):
    """alpha 曲线:**一消息一入曲线点**(同一消息多 target 不重复入)。"""
    _label(conn, 1, polarity="bearish",
           pi={"industries": ["881121.TI"], "symbols": ["688012"]})
    V.resolve_targets(conn, run_id="r1")
    for tid in [r[0] for r in conn.execute("SELECT id FROM news_target").fetchall()]:
        conn.execute("INSERT OR REPLACE INTO news_target_verification "
                     "(target_id, n_day, outcome, excess) VALUES (?,20,?,?)",
                     (tid, "应验", -0.02))
    conn.commit()
    st = V.aggregate_stats(conn, n_day=20)
    assert len(st["alpha_curve"]) == 1              # 2 个 target → 1 个曲线点


def test_legacy_stats_kept_separate(conn):
    """★ §4.3:旧数据**分表读、分别标注**,不与新数据合并。

    两套分类口径不同(10 类词表 vs 15 类枚举),合并后应验率会被口径差异污染。
    """
    _seed_verified(conn, 1, scope="company", severity="low", event_type="mna",
                   polarity="bearish", outcome="应验", excess=-0.01)
    old = V.legacy_stats(conn, n_day=20)
    assert old["source"] == "legacy" and old["label"] == "旧口径"
    new = V.aggregate_stats(conn, n_day=20)
    assert new["source"] == "new"
    assert new["total"]["n"] == 1 and old["total"]["n"] == 0   # 各读各的表


# ================================================================ critique 回填

def _critique(conn, mid, field_name, before, after) -> None:
    conn.execute(
        "INSERT INTO news_critique (run_id, message_id, field, before_val, after_val)"
        " VALUES ('r1',?,?,?,?)", (mid, field_name, before, after))
    conn.commit()


def test_backfill_polarity_flip_is_correct(conn):
    """★ 验收硬项:critique 回填后 `verdict` **不再全为 NULL**。

    实测已确认:`_classify()` 的 outcome 只取决于 `(方向, p0, pn, excess)`,
    而 `p0/pn/excess` **是同一 target 共享的** → 方向翻转即 outcome 翻转,可确定性重算。
    """
    # 价格下跌 + 跑输大盘 → 利空"应验"
    _label(conn, 1, polarity="bearish", pi={"industries": [], "symbols": ["688012"]})
    _kline(conn, "688012", [("2026-09-01", 100.0), ("2026-09-02", 99.0),
                            ("2026-09-03", 98.0), ("2026-09-04", 95.0)])
    _bench(conn)
    V.resolve_targets(conn, run_id="r1")
    V.verify_pending(conn, n_days=(3,))
    # critique 把 polarity 从 bullish 改成 bearish → 修正前是"未应验",修正后"应验"
    _critique(conn, 1, "polarity", '"bullish"', '"bearish"')
    res = V.backfill_critique_verdict(conn, n_days=(3,))
    assert res["filled"] == 1
    assert conn.execute("SELECT verdict FROM news_critique").fetchone()[0] == "correct"


def test_backfill_polarity_flip_is_wrong(conn):
    """反向:修正前"应验"、修正后"未应验" → `wrong`。"""
    _label(conn, 1, polarity="bullish", pi={"industries": [], "symbols": ["688012"]})
    _kline(conn, "688012", [("2026-09-01", 100.0), ("2026-09-02", 99.0),
                            ("2026-09-03", 98.0), ("2026-09-04", 95.0)])
    _bench(conn)
    V.resolve_targets(conn, run_id="r1")
    V.verify_pending(conn, n_days=(3,))
    # 修正前是 bearish(跌 → 应验),修正后是 bullish(跌 → 未应验)
    _critique(conn, 1, "polarity", '"bearish"', '"bullish"')
    V.backfill_critique_verdict(conn, n_days=(3,))
    assert conn.execute("SELECT verdict FROM news_critique").fetchone()[0] == "wrong"


def test_backfill_other_fields_stay_unknown(conn):
    """只改 `severity`/`scope`/`event_type` → **outcome 不变** → `unknown`。

    (outcome 只取决于方向与价格,这些字段不改变方向。)
    """
    _label(conn, 1, pi={"industries": [], "symbols": ["688012"]})
    _kline(conn, "688012", [("2026-09-01", 100.0), ("2026-09-02", 99.0),
                            ("2026-09-03", 98.0), ("2026-09-04", 95.0)])
    _bench(conn)
    V.resolve_targets(conn, run_id="r1")
    V.verify_pending(conn, n_days=(3,))
    for f, b, a in (("severity", '"medium"', '"high"'),
                    ("scope", '"industry"', '"macro_policy"'),
                    ("event_type", '"other"', '"mna"')):
        _critique(conn, 1, f, b, a)
    V.backfill_critique_verdict(conn, n_days=(3,))
    verdicts = [r[0] for r in conn.execute("SELECT verdict FROM news_critique").fetchall()]
    assert verdicts == ["unknown", "unknown", "unknown"]


def test_backfill_pool_impact_uses_pre_variant(conn):
    """`pool_impact` 变了 → 用 `variant='pre_critique'` 的 target 比对。

    这正是 `news_target.variant` 列的存在理由(§4.1):critique 改了 pool_impact 时,
    "修正前判断"指向的是**另一个标的**,其价格数据不在原 target 行上。
    """
    # 修正后指向 688012(下跌 → 应验)
    _label(conn, 1, polarity="bearish", pi={"industries": [], "symbols": ["688012"]})
    _kline(conn, "688012", [("2026-09-01", 100.0), ("2026-09-02", 99.0),
                            ("2026-09-03", 98.0), ("2026-09-04", 95.0)])
    # 修正前指向 600547(上涨 → 利空未应验)
    _kline(conn, "600547", [("2026-09-01", 100.0), ("2026-09-02", 101.0),
                            ("2026-09-03", 102.0), ("2026-09-04", 105.0)])
    _bench(conn)
    _critique(conn, 1, "pool_impact",
              json.dumps({"industries": [], "symbols": ["600547"]}),
              json.dumps({"industries": [], "symbols": ["688012"]}))
    stat = V.resolve_targets(conn, run_id="r1")
    assert stat["ok"] == 1
    variants = {r["variant"] for r in conn.execute(
        "SELECT variant FROM news_target").fetchall()}
    assert variants == {"post_critique", "pre_critique"}   # 第二份 target 被落下来
    V.verify_pending(conn, n_days=(3,))
    V.backfill_critique_verdict(conn, n_days=(3,))
    assert conn.execute("SELECT verdict FROM news_critique").fetchone()[0] == "correct"


def test_backfill_is_idempotent(conn):
    """已回填的不再重复处理(只回填 `verdict IS NULL` 的)。"""
    _label(conn, 1, pi={"industries": [], "symbols": ["688012"]})
    _critique(conn, 1, "severity", '"medium"', '"high"')
    assert V.backfill_critique_verdict(conn, n_days=(3,))["filled"] == 1
    assert V.backfill_critique_verdict(conn, n_days=(3,))["filled"] == 0


def test_backfill_without_verification_stays_unknown(conn):
    """未到期 → `unknown`(不能凭空判对错)。"""
    _label(conn, 1, pi={"industries": [], "symbols": ["688012"]})
    _critique(conn, 1, "polarity", '"bullish"', '"bearish"')
    V.resolve_targets(conn, run_id="r1")
    V.backfill_critique_verdict(conn, n_days=(3,))       # 无 K 线 → 无结果
    assert conn.execute("SELECT verdict FROM news_critique").fetchone()[0] == "unknown"


# ================================================================ 旧表冻结

def test_legacy_tables_untouched(conn):
    """旧表全程冻结:新链路不写 `important_news` / `catalyst_verification`。"""
    _label(conn, 1, pi={"industries": [], "symbols": ["688012"]})
    _kline(conn, "688012", [("2026-09-01", 100.0), ("2026-09-02", 99.0),
                            ("2026-09-03", 98.0), ("2026-09-04", 95.0)])
    _bench(conn)
    V.resolve_targets(conn, run_id="r1")
    V.verify_pending(conn, n_days=(3,))
    assert conn.execute("SELECT COUNT(*) FROM important_news").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM catalyst_verification").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM news_target_verification"
                        ).fetchone()[0] == 1
