# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""把「pipeline 真的把 on_wave 接线下去」补进测试。

⚠️ 为什么必须单独测:现有 pipeline 测试**全部注入 `agent_runner=...`**,
那会整段跳过 `run_agent` 调用点 —— 于是
`pipeline.py:139` 的 `on_wave=_persist_wave` 接线**一行都没被覆盖**。
本文件用"假 run_agent"替换 `pipeline.run_agent`(而不是替换 agent_runner),
从而真正走到那段接线。
"""
from __future__ import annotations

import pytest

from alphaprism.news import pipeline as P
from alphaprism.news.agent import AgentRun, label_from_dict
from alphaprism.news.contract import BatchResult, STOP_FINALIZED

IDS = [1, 2, 3, 4]


def _raw() -> list[dict]:
    return [{"id": i, "time": f"2026-09-25T1{i}:00", "source": "sina",
             "text": f"中微公司发布业绩预告 {i}", "cross": 1} for i in IDS]


def _lab(i: int, **over):
    d = {"id": i, "scope": "company", "polarity": "bearish", "severity": "medium",
         "event_type": "corporate_earnings",
         "entities": [{"name": "中微公司", "canonical": "中微公司",
                       "type": "company", "role": "actor"}],
         "transmission": ["supply_chain"],
         "pool_impact": {"industries": [], "symbols": ["688012"]},
         "event_label": "业绩不及预期", "reasoning": "测试"}
    d.update(over)
    return label_from_dict(d)


def _report(rid: str, n: int, reused: int = 0) -> dict:
    return {"run_id": rid, "processed_count": n, "reused_count": reused,
            "reused_batches": 1 if reused else 0, "batches": 1, "calls_used": 1,
            "steps_used": 1, "max_batch_calls": 1, "max_steps": 10, "max_calls": 10,
            "stop_reasons": {},
            "coverage": {"total": n, "labeled": n, "ratio": 1.0,
                         "uncovered_ids": []}}


def _collect(*_a, **_k) -> dict:
    return {"raw": _raw(), "health": {}, "window": {
        "trade_date": "2026-09-25", "since": "2026-09-24T15:00",
        "until": "2026-09-25T09:15", "hours": 18.25}}


@pytest.fixture
def conn(tmp_path):
    from alphaprism import db as dbmod

    c = dbmod.connect(str(tmp_path / "pipe.db"))
    dbmod.init_db(c)
    c.executemany(
        "INSERT INTO news_raw(id, run_id, trade_date, ts, source, text, cross,"
        " fetched_at) VALUES (?,?,?,?,?,?,?,?)",
        [(r["id"], "S", "2026-09-25", r["time"], r["source"], r["text"], 1, "x")
         for r in _raw()])
    c.commit()
    yield c
    c.close()


def test_pipeline_wires_on_wave_into_run_agent(conn, monkeypatch):
    """★ pipeline 必须把 `on_wave` 传给 `run_agent`,且回调当场就能落库。

    这验证的是**接线**,不是 agent 内部 —— agent 内部由
    `test_news_wave_persist.py` 的前半部分覆盖。
    """
    # ★ 出厂默认已切 `l1`(2026-09-28),而本文件守的是 **Agent 路径**的接线
    #   → 必须**显式钉住被测模式**,否则 pipeline 会走 L1,这组用例测的就不是
    #   它要守的东西了(切模式当天真的集体红了,记一笔)。
    monkeypatch.setattr(P, "pipeline_mode", lambda _cfg: "agent")
    seen: dict = {}

    def fake_run_agent(raw, pool, **kw):
        seen["on_wave"] = kw.get("on_wave")
        br = BatchResult(batch_id="b01", processed_ids=list(IDS),
                         items=[_lab(i) for i in IDS],
                         stop_reason=STOP_FINALIZED, input_ids=list(IDS))
        assert kw.get("on_wave") is not None, "pipeline 没把 on_wave 传下来"
        kw["on_wave"]([br])          # 模拟 agent 在"波末"回调
        # ★ 增量落库应**当场**可见(不是等终局)
        seen["rows_at_wave"] = conn.execute(
            "SELECT COUNT(*) FROM news_label").fetchone()[0]
        return AgentRun(run_id="R", batches=[br], report=_report("R", len(IDS)))

    monkeypatch.setattr(P, "run_agent", fake_run_agent)
    out = P.run_morning_pipeline(None, conn=conn, now=None, collect_fn=_collect)

    assert seen["on_wave"] is not None
    assert seen["rows_at_wave"] == len(IDS), \
        f"波末就该有 {len(IDS)} 行,实际 {seen['rows_at_wave']}"
    assert out["run_id"] == "R"
    # 终局再写一次 → 主键 message_id 保证**不重复**
    assert conn.execute("SELECT COUNT(*) FROM news_label").fetchone()[0] == len(IDS)


def test_pipeline_final_pass_overwrites_own_incremental_rows(conn, monkeypatch):
    """终局的 `overwrite_own_run=True` 必须能**修正**增量写的行。

    场景:增量阶段 severity=low(单条判定),终局 severity=medium(全量)。
    若终局写不进去,库里会永远留着增量阶段的旧值。
    """
    monkeypatch.setattr(P, "pipeline_mode", lambda _cfg: "agent")   # 同上游:钉住 Agent 路径
    def fake_run_agent(raw, pool, **kw):
        inc = BatchResult(batch_id="b01", processed_ids=[1],
                          items=[_lab(1, severity="low")],
                          stop_reason=STOP_FINALIZED, input_ids=[1])
        kw["on_wave"]([inc])                          # 增量:severity=low
        assert conn.execute("SELECT severity FROM news_label WHERE message_id=1"
                            ).fetchone()[0] == "low"
        fin = BatchResult(batch_id="b01", processed_ids=[1], items=[_lab(1)],
                          stop_reason=STOP_FINALIZED, input_ids=[1])
        return AgentRun(run_id="R", batches=[fin], report=_report("R", 1))

    monkeypatch.setattr(P, "run_agent", fake_run_agent)
    P.run_morning_pipeline(None, conn=conn, now=None, collect_fn=_collect)

    assert conn.execute("SELECT severity FROM news_label WHERE message_id=1"
                        ).fetchone()[0] == "medium", \
        "终局没能修正增量写的行 —— overwrite_own_run 失效"


def test_pipeline_passes_reuse_from_incremental_rows(conn, monkeypatch):
    """中断留下的行,下一轮 pipeline **必须**能取到并复用。"""
    monkeypatch.setattr(P, "pipeline_mode", lambda _cfg: "agent")   # 同上游:钉住 Agent 路径
    # 先手工造一行"上一轮中断留下"的标签
    from alphaprism.news import store
    from alphaprism.news.normalize import normalize_batch
    br = BatchResult(batch_id="b01", processed_ids=[1], items=[_lab(1)],
                     stop_reason=STOP_FINALIZED, input_ids=[1])
    store.persist_labels(conn, "OLD-RUN", "2026-09-25", [br],
                         normalize_batch([_lab(1)], {}))

    seen: dict = {}

    def fake_run_agent(raw, pool, **kw):
        seen["reuse"] = kw.get("reuse") or {}
        br2 = BatchResult(batch_id="b01", processed_ids=list(IDS),
                          items=[_lab(i) for i in IDS],
                          stop_reason=STOP_FINALIZED, input_ids=list(IDS))
        return AgentRun(run_id="R2", batches=[br2],
                        report=_report("R2", len(IDS), reused=len(seen["reuse"])))

    monkeypatch.setattr(P, "run_agent", fake_run_agent)
    P.run_morning_pipeline(None, conn=conn, now=None, collect_fn=_collect)

    assert 1 in seen["reuse"], f"上一轮的行没被复用:{sorted(seen['reuse'])}"
