# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""按波增量落库(`on_wave`)+ `overwrite_own_run` 的回归测试。

## 为什么有这组测试

2026-09-25 实测:4 次 run —— 含一次 54/54 跑满 141 min 的 —— 在**全库 32 张表里
0 行落库**。根因不是落库逻辑坏了(副本实验证明 `persist_labels` 能写 1177 行),
而是**落库只在整轮结束后做一次**(`pipeline.py` step ⑤),
进程在 commit 之前就没了(`.bat` 关窗口 = 杀进程)。

这组测试锁死三件事:
  ① 中断时**已完成的那几波不丢**(核心价值);
  ② 中断后重跑能**复用**已落库的标签(否则保住行也没意义);
  ③ `degraded` 的方向性**不被**新机制破坏(承重不变量,§4.1)。
"""
from __future__ import annotations

import re

import pytest

from alphaprism.news import agent as A
from alphaprism.news import store
from alphaprism.news.contract import (BatchResult, PoolView, STOP_BATCH_CALLS,
                                      STOP_FINALIZED)
from alphaprism.news.normalize import normalize_batch
from alphaprism.news.workflow import check_self_consistency

POOL = PoolView(symbols=[{"symbol": "688012", "name": "中微公司"}], industries=[])


def _raw(n: int) -> list[dict]:
    """`n` 条原始消息(与 test_news_agent.py 的口径一致)。"""
    return [{"id": i, "time": f"2026-09-25T{i % 24:02d}:00", "source": "sina",
             "text": f"中微公司发布业绩预告 {i}", "cross": 1}
            for i in range(1, n + 1)]


def _label(i: int) -> dict:
    return {"id": i, "scope": "company", "polarity": "bearish", "severity": "medium",
            "event_type": "corporate_earnings",
            "entities": [{"name": "中微公司", "canonical": "中微公司",
                          "type": "company", "role": "actor"}],
            "transmission": ["supply_chain"],
            "pool_impact": {"industries": [], "symbols": ["688012"]},
            "event_label": "业绩不及预期", "reasoning": "测试"}


def _driver(*, kill_after_batches: int | None = None):
    """听话的模型:每批 classify 全部 id → finalize。

    `kill_after_batches=k` 时,**第 k+1 批**的第一次调用抛 `KeyboardInterrupt`
    (模拟关窗口 / 进程被杀)。
    """
    done: set[int] = set()
    finished = {"n": 0}

    def _fn(prompt: str) -> dict:
        ids = {int(x) for x in re.findall(r"^- id=(\d+)", prompt, re.M)}
        if not ids:
            return {"tool": "finalize", "args": {"processed_ids": []}}
        if kill_after_batches is not None and finished["n"] >= kill_after_batches:
            raise KeyboardInterrupt("模拟关窗口 / 进程被杀")
        todo = sorted(ids - done)
        if todo:
            done.update(todo)
            return {"tool": "classify",
                    "args": {"items": [_label(i) for i in todo]}}
        finished["n"] += 1
        return {"tool": "finalize", "args": {"processed_ids": sorted(ids)}}
    return _fn


def _wave_writer(conn, run_id: str, trade_date: str = "2026-09-25"):
    """与 `pipeline._persist_wave` 同构的落库回调。"""
    def _w(batch_done):
        items = [it for br in batch_done for it in br.items]
        amap = normalize_batch(items, {})
        inc = {it.id: check_self_consistency(it, "") for it in items}
        inc = {k: v for k, v in inc.items() if v}
        store.persist_labels(conn, run_id, trade_date, batch_done, amap, inc)
    return _w


def _run(raw, conn, run_id, *, batch_size, kill_after_batches=None, on_wave=None,
         reuse=None):
    return A.run_agent(raw, POOL, run_id=run_id, chat_fn=lambda m: "{}",
                       next_action=_driver(kill_after_batches=kill_after_batches),
                       batch_size=batch_size, on_wave=on_wave, reuse=reuse,
                       cfg={"news": {"agent": {"batch_concurrency": 1}}})


def _seed_raw(conn, n: int) -> None:
    rows = _raw(n)
    conn.executemany(
        "INSERT INTO news_raw(id, run_id, trade_date, ts, source, text, cross,"
        " fetched_at) VALUES (?,?,?,?,?,?,?,?)",
        [(r["id"], "R-SEED", "2026-09-25", r["time"], r["source"], r["text"], 1, "x")
         for r in rows])
    conn.commit()


@pytest.fixture
def conn(tmp_path):
    from alphaprism import db as dbmod

    c = dbmod.connect(str(tmp_path / "wave.db"))
    dbmod.init_db(c)
    yield c
    c.close()


# ================================================================ ① 中断不丢

def test_interrupted_run_keeps_completed_waves(conn):
    """★ 核心:跑 3 批,第 3 批被杀 → 前 2 批的标签**必须已在库里**。

    修复前这里是 0 行(141 min 全丢的根因)。
    """
    _seed_raw(conn, 60)
    with pytest.raises(KeyboardInterrupt):
        _run(_raw(60), conn, "RUN-1", batch_size=20, kill_after_batches=2,
             on_wave=_wave_writer(conn, "RUN-1"))

    n = conn.execute("SELECT COUNT(*) FROM news_label").fetchone()[0]
    assert n == 40, f"中断后应保住前 2 批 40 行,实际 {n}"
    assert conn.execute("SELECT COUNT(DISTINCT run_id) FROM news_label"
                        ).fetchone()[0] == 1


def test_interrupted_run_leaves_no_news_run_row(conn):
    """`news_run` 是**终局**产物 → 中断时不该有(诚实:没跑完就不记成跑完了)。"""
    _seed_raw(conn, 40)
    with pytest.raises(KeyboardInterrupt):
        _run(_raw(40), conn, "RUN-1", batch_size=20, kill_after_batches=1,
             on_wave=_wave_writer(conn, "RUN-1"))
    assert conn.execute("SELECT COUNT(*) FROM news_run").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM news_label").fetchone()[0] == 20


def test_full_run_persists_everything_once(conn):
    """不中断时,按波落库 + 终局覆盖**不产生重复行**(主键 message_id)。"""
    _seed_raw(conn, 40)
    run = _run(_raw(40), conn, "RUN-1", batch_size=20,
               on_wave=_wave_writer(conn, "RUN-1"))
    assert run.report["processed_count"] == 40
    assert conn.execute("SELECT COUNT(*) FROM news_label").fetchone()[0] == 40


# ================================================================ ② 重跑复用

def test_rerun_after_interrupt_reuses_persisted_waves(conn):
    """★ 闭环:中断 → 重跑 → 复用已落库的,LLM 工作**真的省下来**。

    光保住行没意义;必须能被 `_reuse_safe` → `run_agent(reuse=...)` 吃到。
    """
    from alphaprism.news.pipeline import _reuse_safe

    _seed_raw(conn, 60)
    with pytest.raises(KeyboardInterrupt):
        _run(_raw(60), conn, "RUN-1", batch_size=20, kill_after_batches=2,
             on_wave=_wave_writer(conn, "RUN-1"))
    assert conn.execute("SELECT COUNT(*) FROM news_label").fetchone()[0] == 40

    known = _reuse_safe(conn, _raw(60))
    assert len(known) == 40, f"应能复用 40 条,实际 {len(known)}"

    run2 = _run(_raw(60), conn, "RUN-2", batch_size=20,
                on_wave=_wave_writer(conn, "RUN-2"), reuse=known)
    assert run2.report["reused_count"] == 40
    assert run2.report["reused_batches"] == 2
    assert run2.report["processed_count"] == 60


def test_reuse_does_not_rewrite_previous_run_rows(conn):
    """复用来的行**保持上一轮的 run_id** —— 不重写历史。"""
    from alphaprism.news.pipeline import _reuse_safe

    _seed_raw(conn, 40)
    _run(_raw(40), conn, "RUN-1", batch_size=20,
         on_wave=_wave_writer(conn, "RUN-1"))
    before = {r["message_id"]: r["run_id"] for r in
              conn.execute("SELECT message_id, run_id FROM news_label")}

    known = _reuse_safe(conn, _raw(40))
    _run(_raw(40), conn, "RUN-2", batch_size=20,
         on_wave=_wave_writer(conn, "RUN-2"), reuse=known)

    after = {r["message_id"]: r["run_id"] for r in
             conn.execute("SELECT message_id, run_id FROM news_label")}
    assert after == before, "复用不该改动上一轮的行"
    assert set(after.values()) == {"RUN-1"}


# ================================================================ ③ degraded 方向性

def test_overwrite_own_run_does_not_let_degraded_clobber_good(conn):
    """★ 承重不变量:`degraded` 的方向性**不因** `overwrite_own_run` 而失效。

    这是我在实现时**真的写错过**的地方 —— 第一版条件只有
    `news_label.run_id = excluded.run_id`,于是同 run_id 的降级行
    会盖掉正常行(medium → high),被
    `test_normal_run_overwrites_degraded_label_only` 抓到。
    修法:额外要求 `excluded.degraded = 0`。
    """
    from alphaprism.news.agent import label_from_dict

    good = BatchResult(batch_id="b01", processed_ids=[1],
                       items=[label_from_dict(_label(1))],
                       stop_reason=STOP_FINALIZED, input_ids=[1])
    bad_lab = _label(1)
    bad_lab["severity"] = "high"
    bad = BatchResult(batch_id="b01", processed_ids=[1],
                      items=[label_from_dict(bad_lab)],
                      stop_reason=STOP_BATCH_CALLS, degraded=True, input_ids=[1])

    _seed_raw(conn, 1)
    store.persist_labels(conn, "R", "2026-09-25", [good], {})
    assert _sev(conn) == "medium"
    # 同一 run_id 的降级行**不得**覆盖正常行
    store.persist_labels(conn, "R", "2026-09-25", [bad], {}, overwrite_own_run=True)
    assert _sev(conn) == "medium", "降级数据盖掉了正常数据 —— 方向性被破坏"
    # 但正常行**可以**修正降级行
    store.persist_labels(conn, "R", "2026-09-25", [good], {}, overwrite_own_run=True)
    assert _sev(conn) == "medium"


def test_overwrite_own_run_can_fix_own_degraded_row(conn):
    """`overwrite_own_run` 的**目的**:把本 run 增量写的行修正到终值。"""
    from alphaprism.news.agent import label_from_dict

    bad_lab = _label(1)
    bad_lab["severity"] = "high"
    bad = BatchResult(batch_id="b01", processed_ids=[1],
                      items=[label_from_dict(bad_lab)],
                      stop_reason=STOP_BATCH_CALLS, degraded=True, input_ids=[1])
    good = BatchResult(batch_id="b01", processed_ids=[1],
                       items=[label_from_dict(_label(1))],
                       stop_reason=STOP_FINALIZED, input_ids=[1])

    _seed_raw(conn, 1)
    store.persist_labels(conn, "R", "2026-09-25", [bad], {})
    assert _sev(conn) == "high"
    store.persist_labels(conn, "R", "2026-09-25", [good], {}, overwrite_own_run=True)
    assert _sev(conn) == "medium"


def test_overwrite_own_run_still_respects_other_runs(conn):
    """别人的行(run_id 不同、非降级)**不被**覆盖。"""
    from alphaprism.news.agent import label_from_dict

    a_lab = _label(1)
    a_lab["severity"] = "low"
    a = BatchResult(batch_id="b01", processed_ids=[1],
                    items=[label_from_dict(a_lab)],
                    stop_reason=STOP_FINALIZED, input_ids=[1])
    b = BatchResult(batch_id="b01", processed_ids=[1],
                    items=[label_from_dict(_label(1))],
                    stop_reason=STOP_FINALIZED, input_ids=[1])

    _seed_raw(conn, 1)
    store.persist_labels(conn, "RUN-A", "2026-09-25", [a], {})
    store.persist_labels(conn, "RUN-B", "2026-09-25", [b], {},
                         overwrite_own_run=True)
    row = conn.execute("SELECT severity, run_id FROM news_label "
                       "WHERE message_id=1").fetchone()
    assert row["severity"] == "low" and row["run_id"] == "RUN-A"


def _sev(conn) -> str:
    return conn.execute("SELECT severity FROM news_label WHERE message_id=1"
                        ).fetchone()[0]


# ================================================================ ④ on_wave 契约

def test_on_wave_called_once_per_wave_with_only_new_batches(conn):
    """每波调一次,且**只交新完成的批**(游标不重复交)。"""
    _seed_raw(conn, 60)
    seen: list[list[str]] = []

    def _w(batch_done):
        seen.append([br.batch_id for br in batch_done])

    _run(_raw(60), conn, "RUN-1", batch_size=20, on_wave=_w)
    assert sum(len(x) for x in seen) == 3, f"3 批应各交一次,实际 {seen}"
    flat = [b for x in seen for b in x]
    assert len(flat) == len(set(flat)), f"有批被重复交:{flat}"


def test_on_wave_absent_is_still_fine(conn):
    """`on_wave=None`(旧调用方式)完全不受影响 —— 向后兼容。"""
    _seed_raw(conn, 40)
    run = _run(_raw(40), conn, "RUN-1", batch_size=20)
    assert run.report["processed_count"] == 40
    assert conn.execute("SELECT COUNT(*) FROM news_label").fetchone()[0] == 0


def test_on_wave_exception_does_not_kill_the_run(conn):
    """落库回调**抛异常**不该让整轮挂掉(落库是副作用,不是主流程)。"""
    _seed_raw(conn, 40)
    calls = {"n": 0}

    def _boom(batch_done):
        calls["n"] += 1
        raise RuntimeError("模拟落库失败")

    run = _run(_raw(40), conn, "RUN-1", batch_size=20, on_wave=_boom)
    assert calls["n"] >= 1, "回调根本没被调用"
    assert run.report["processed_count"] == 40, "落库失败不该影响 agent 产出"


def test_on_wave_receives_fully_reused_batches(conn):
    """整批复用时也走 `on_wave` —— 否则终局之前这些批在库里是空档。"""
    from alphaprism.news.pipeline import _reuse_safe

    _seed_raw(conn, 40)
    _run(_raw(40), conn, "RUN-1", batch_size=20,
         on_wave=_wave_writer(conn, "RUN-1"))
    known = _reuse_safe(conn, _raw(40))
    seen: list[int] = []
    _run(_raw(40), conn, "RUN-2", batch_size=20, reuse=known,
         on_wave=lambda bd: seen.append(sum(len(br.items) for br in bd)))
    assert sum(seen) == 40, f"复用批未交给 on_wave:{seen}"
