# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""列表精选(curate)+ L2 重要性打分的落库与回读(2026-10-01)。

三条线:
1. `det_score`/`effective_score`:确定性回落分与 L2 打分在同一把尺上;
2. `build_picks`:宏观 top / 每标的 top / 不凑数 / 未打分计数 / 行业波及映射;
3. 落库:importance 能持久化并读回;**复用行**(旧 run_id)的 L2 增强
   经 `persist_l2_enrichment` 落库,且**只动展示列**。
"""
from __future__ import annotations

import json

import pytest

from alphaprism import db as dbmod
from alphaprism.news import store as S
from alphaprism.news import curate as C
from alphaprism.news.agent import label_from_dict
from alphaprism.news.contract import (BatchResult, LabelItem, PoolView,
                                      STOP_FINALIZED)
from alphaprism.news.normalize import normalize_batch


def ev(rid, *, scope="macro_policy", polarity="bearish", severity="medium",
       event_type="monetary_policy", importance=None, imp_reason="",
       industries=(), symbols=(), cross=1, ts="2026-10-01T08:00"):
    return {"representative_id": rid, "member_ids": [rid], "n_messages": 1,
            "severity": severity, "polarity": polarity, "scope": scope,
            "event_type": event_type, "importance": importance,
            "importance_reason": imp_reason, "cross": cross, "time": ts,
            "pool_impact": {"industries": list(industries),
                            "symbols": list(symbols)}}


POOL = PoolView(
    industries=[{"code": "881121.TI", "name": "半导体设备"}],
    symbols=[{"symbol": "688012", "name": "中微公司", "sectors": ["881121.TI"]},
             {"symbol": "600795", "name": "国电电力", "sectors": ["881145.TI"]}])


# ---------------------------------------------------------------- 1. 打分尺

def test_det_score_orders_severity_and_anchoring():
    hi = ev(1, severity="high")
    med = ev(2, severity="medium")
    anchored = ev(3, severity="medium", symbols=["688012"])
    echo = ev(4, severity="high", event_type="price_echo")
    assert C.det_score(hi) > C.det_score(med)
    assert C.det_score(anchored) > C.det_score(med)
    assert C.det_score(echo) < C.det_score(hi)      # 价格回声被压下去


def test_effective_score_same_ruler_for_scored_and_unscored():
    scored5 = ev(1, importance=5)
    unscored_high = ev(2, severity="high")
    assert C.effective_score(scored5) == 10.0
    # 打分=5 与"未打分的高危"同尺可比(10 vs 确定性 6+)
    assert C.effective_score(scored5) > C.effective_score(unscored_high)
    scored1 = ev(3, importance=1)
    assert C.effective_score(scored1) < C.effective_score(unscored_high)


def test_label_from_dict_importance_tolerant():
    ok = label_from_dict({"id": 1, "scope": "macro_policy", "polarity": "neutral",
                          "severity": "low", "event_type": "other",
                          "importance": 4, "importance_reason": "宏观级"})
    assert ok.importance == 4 and ok.importance_reason == "宏观级"
    # 越界/非整数 → None(展示字段不杀行)
    for bad in (6, 0, "高", True):
        it = label_from_dict({"id": 1, "scope": "macro_policy", "polarity": "neutral",
                              "severity": "low", "event_type": "other",
                              "importance": bad})
        assert it.importance is None, bad
    # 缺省 → None
    it = label_from_dict({"id": 1, "scope": "macro_policy", "polarity": "neutral",
                          "severity": "low", "event_type": "other"})
    assert it.importance is None and it.importance_reason == ""


# ---------------------------------------------------------------- 2. 精选

def test_build_picks_macro_top_and_no_padding():
    """宏观区取分最高的 3 条(候选 5 条),重要度低的进不去;不足不凑数。"""
    events = [ev(i, importance=imp) for i, imp in
              enumerate([2, 5, 1, 4, 3], start=10)]
    picks = C.build_picks(events, POOL)
    macro = picks["sections"][0]
    assert macro["kind"] == "macro" and macro["label"] == "宏观与政策"
    assert macro["n"] == 3
    assert [e["representative_id"] for e in macro["events"]] == [11, 13, 14]
    assert len(picks["curated_ids"]) == 3
    assert picks["unscored_n"] == 0


def test_build_picks_per_symbol_sections_from_industry():
    """行业波及 → 该行业下所有池内标的都算命中(与 per_symbol_lamp 同规则);
    没命中的标的不出 section(不凑数)。"""
    events = [
        ev(10, scope="industry", event_type="tariff",
           industries=["881121.TI"], importance=4),   # 半导体 → 688012 命中
        ev(11, scope="industry", event_type="sanction",
           industries=["881145.TI"], importance=2),   # 电力 → 600795 命中
        ev(12, importance=3),                          # 宏观,不锚定个股
    ]
    picks = C.build_picks(events, POOL)
    sym_secs = [s for s in picks["sections"] if s.get("symbol")]
    assert [s["symbol"] for s in sym_secs] == ["688012", "600795"]   # 分高的标的在前
    assert len(sym_secs[0]["events"]) == 1          # 候选不足 → 有几条给几条
    assert picks["curated_ids"] == [12, 10, 11]     # 宏观区在前,按分排
    # 每个事件的 hits_symbols 已标注(前端按标的筛选用)
    assert events[0]["hits_symbols"] == ["688012"]
    assert events[1]["hits_symbols"] == ["600795"]
    assert events[2]["hits_symbols"] == []


def test_build_picks_symbol_top_limits():
    """同一标的命中 4 条 → 只留最重要 3 条。"""
    events = [ev(10, scope="industry", industries=["881121.TI"],
                 importance=imp) for imp in (2, 3, 5, 1)]
    picks = C.build_picks(events, POOL)
    sec = next(s for s in picks["sections"] if s.get("symbol") == "688012")
    assert [e["importance"] for e in sec["events"]] == [5, 3, 2]
    assert all(e.get("pick_reason") for e in sec["events"])   # 每条都带"为什么重要"


def test_build_picks_unscored_falls_back_to_det_score():
    """未打分的事件仍按确定性分进精选(severity/锚定/多源可用)。"""
    events = [
        ev(10, severity="high", symbols=["688012"], cross=3),   # 未打分,但证据强
        ev(11, severity="low"),                                  # 未打分,证据弱
    ]
    picks = C.build_picks(events, POOL)
    macro = picks["sections"][0]["events"]
    assert [e["representative_id"] for e in macro] == [10, 11]
    assert picks["unscored_n"] == 2
    assert "确定性" in macro[0]["pick_reason"]


# ---------------------------------------------------------------- 3. 落库

def _mk_db(tmp_path):
    c = dbmod.connect(tmp_path / "t.db")
    dbmod.init_db(c)
    return c


def _label(mid, **over):
    from alphaprism.news.contract import PoolImpact
    d = dict(id=mid, scope="macro_policy", polarity="bearish", severity="medium",
             event_type="monetary_policy", actor="美国",
             transmission=["liquidity"])
    d.update(over)
    return LabelItem(**d)


def test_importance_survives_db_roundtrip(tmp_path):
    """L2 打分 → 落库 → 读回(读库路径的数据源)。"""
    conn = _mk_db(tmp_path)
    try:
        S.persist_raw(conn, "r0", "2026-10-08",
                      [{"id": None, "time": "2026-10-01T08:00", "source": "sina",
                        "text": "美联储暗示进一步降息", "cross": 1}])
        row = conn.execute("SELECT id FROM news_raw").fetchone()
        mid = int(row["id"])
        it = _label(mid, importance=5, importance_reason="重大政策")
        br = BatchResult(batch_id="L01", processed_ids=[mid], items=[it],
                         stop_reason=STOP_FINALIZED, input_ids=[mid])
        S.persist_labels(conn, "run-A", "2026-10-08", [br], {mid: ("FED", {})})
        rows = S.label_rows_by_ids(conn, [mid])
        assert rows[mid]["importance"] == 5
        assert rows[mid]["importance_reason"] == "重大政策"
    finally:
        conn.close()


def test_l2_enrichment_lands_on_reused_row_and_touches_display_only(tmp_path):
    """★★ 复用行(旧 run_id)的 L2 增强**必须**落库(主 upsert 的 WHERE 挡它);
    且只动展示列 —— 判定列(scope/actor)不被 L2 改写。"""
    conn = _mk_db(tmp_path)
    try:
        S.persist_raw(conn, "r0", "2026-10-08",
                      [{"id": None, "time": "2026-10-01T08:00", "source": "sina",
                        "text": "美联储暗示进一步降息", "cross": 1}])
        mid = int(conn.execute("SELECT id FROM news_raw").fetchone()["id"])
        # 上一轮(A)写入标签
        it0 = _label(mid)
        br0 = BatchResult(batch_id="L01", processed_ids=[mid], items=[it0],
                          stop_reason=STOP_FINALIZED, input_ids=[mid])
        S.persist_labels(conn, "run-A", "2026-10-08", [br0], {mid: ("FED", {})})
        # 本轮(B)复用 + L2 增强 → 主 upsert 不会更新它(run_id 不同、非降级)
        enriched = _label(mid, importance=4, importance_reason="行业级",
                          event_label="美联储降息预期")
        S.persist_l2_enrichment(conn, "run-B", [enriched])
        row = S.label_rows_by_ids(conn, [mid])[mid]
        assert row["event_label"] == "美联储降息预期"
        assert row["importance"] == 4
        assert row["l2_run_id"] == "run-B"          # "谁标的"可追溯
        assert row["run_id"] == "run-A"             # 判定归属仍是上一轮
        assert row["scope"] == "macro_policy" and row["actor_id"] == "FED"
        # 未增强的行不动
        plain = _label(mid)
        S.persist_l2_enrichment(conn, "run-C", [plain])
        row2 = S.label_rows_by_ids(conn, [mid])[mid]
        assert row2["l2_run_id"] == "run-B"         # 没被"空增强"覆盖
    finally:
        conn.close()
