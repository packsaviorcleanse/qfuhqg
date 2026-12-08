# -*- coding: utf-8 -*-
"""P3 持久化:把 Agent 产出与 Workflow 判定落库。**零 LLM**。

**写入语义的承重点是 `news_label` 的主键**(§4.1):
主键是 `message_id` **单列**,不是 `(message_id, run_id)`。若同一消息在两次 run
各存一行(09:15 跑一次、09:30 刷新再跑一次),验证会做两遍 → **应验率分母虚增**。
这与"命中数按事件计、不按消息计"是**同一类错误的镜像**。

故 upsert 只在**一个方向**上覆盖:

| 已有行 | 新行 | 结果 |
|---|---|---|
| 正常(`degraded=0`) | 正常 | **保持原行** —— 幂等,不重复计数 |
| 降级(`degraded=1`) | 正常 | **覆盖** —— 质量提升,仍只一行 |
| 正常 | 降级 | **不覆盖** —— 好数据不被污染 |
| 降级 | 降级 | 覆盖(同为降级,更新即可) |

两次 run 的标签差异(Agent 是概率性的)落 **trace JSONL**,不进主表 ——
主表保"一次判定",稳定性分析走 trace。
"""
from __future__ import annotations

import json
import logging

from .contract import STOP_FINALIZED, BatchResult, PoolView

logger = logging.getLogger(__name__)

#: 自选池视图的构建来源:`instrument_profile`(池内标的)+ `ths_industry`(行业名)。
def load_pool_view(conn, limit_industries: int = 200) -> PoolView:
    """库 → `PoolView`(**对池封闭的唯一来源**)。零 LLM。

    - **标的代码/行业归属**来自 `instrument_profile`(in_pool=1);
    - **标的中文名**来自 `watchlist.yaml`(⚠️ 不能用 `load_identity` 返回的 `name`
      —— 那是"该标的所属行业名"的拼接,不是股票名。若误用,池派生别名会把
      `半导体 → 688012` 这种**行业名当股票名**登记,归并全错);
    - 行业只保留**池内标的实际覆盖到的** —— 池外行业不该出现在 `pool_impact` 的可选范围。
    """
    from ..instrument import load_identity, load_pool_file

    ident, names = load_identity(conn)
    try:
        pool_names = {str(w.get("symbol")): str(w.get("name") or "")
                      for w in (load_pool_file() or [])}
    except Exception as exc:                             # noqa: BLE001  读不到就退化为无名字
        logger.warning("自选池文件读取失败(标的行将无中文名): %s", exc)
        pool_names = {}
    symbols = []
    used_codes: set[str] = set()
    for sym, prof in sorted(ident.items()):
        secs = [str(c) for c in (prof.get("sectors") or [])]
        used_codes.update(secs)
        symbols.append({"symbol": sym, "name": pool_names.get(sym, ""), "sectors": secs})
    industries = [{"code": code, "name": names.get(code, code)}
                  for code in sorted(used_codes)]
    return PoolView(industries=industries[:limit_industries], symbols=symbols)


def _json(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


# ---------------------------------------------------------------- news_label

_LABEL_COLS = ("message_id", "run_id", "trade_date", "scope", "polarity", "severity",
               "transmission", "event_type", "event_label", "actor_id", "actor_name",
               "pool_impact", "entities", "alias_candidates", "longest_match",
               "uncertain_fields", "secondary_events", "reasoning",
               "inconsistent", "degraded",
               # ★ L1 的原始 `actor`(2026-09-28)。追加在**末尾**是刻意的:
               #   `vals` 元组按同一顺序构造,末尾追加不会打乱已有 20 列的对位。
               "actor",
               # ★ L2 展示打分(2026-10-01):importance / 理由 / 增强来源轮。
               #   同样追加在末尾(同一理由);L2 跑在 persist 之前,这里顺带落。
               "importance", "importance_reason", "l2_run_id")


def _entities_json(it) -> str:
    """`LabelItem.entities` → JSON(看板 `entity_type` 维度的唯一数据来源)。

    此前**完全没有持久化实体列表**,于是:
      - 看板第 7 项「枚举完备性」缺 `entity_type` 维度(`boards._enums`
        那一行因 `col is None` 被静默跳过);
      - 第 8 项「实体归一化」只剩 `actor_id`,`target`/`affected` 角色不可见。
    """
    out = []
    for e in (it.entities or []):
        out.append({"name": getattr(e, "name", ""),
                    "canonical": getattr(e, "canonical", ""),
                    "type": getattr(e, "type", ""),
                    "role": getattr(e, "role", "")})
    return _json(out)


def persist_labels(conn, run_id: str, trade_date: str, batch_results: list[BatchResult],
                   actor_map: dict[int, tuple[str, dict]],
                   inconsistent: dict[int, list[str]] | None = None,
                   overwrite_own_run: bool = False) -> int:
    """写 `news_label`(每条消息一行)。返回**实际写入或更新**的行数。

    ⚠️ `degraded` 的方向性覆盖见模块 docstring —— 这是防"同消息重复计数"的关键。

    `overwrite_own_run=True` 时,**额外**允许覆盖"本 run 自己写过的行"。
    用途:按波增量落库(`run_agent(on_wave=...)`)先写了标签,但 `inconsistent`
    的终值要等 `merge_events` 对整个事件簇求并集才知道(`workflow.py:229`)。
    终局再调一次本函数即可把这些行修正到终值。
    ⚠️ 判据是 `news_label.run_id = excluded.run_id` **且新数据非降级** ——
    ① 上一轮的行(run_id 不同)仍不被覆盖,复用不重写历史的语义不受影响;
    ② `degraded` 的方向性(好数据不被坏数据污染)是**承重不变量**,
       故降级数据**永远**盖不掉正常数据,哪怕 run_id 相同。
    """
    inconsistent = inconsistent or {}
    n = 0
    for br in batch_results:
        degraded = 1 if br.degraded else 0
        for it in br.items:
            actor_id, meta = actor_map.get(it.id, ("", {}))
            vals = (it.id, run_id, trade_date, it.scope, it.polarity, it.severity,
                    _json(list(it.transmission)), it.event_type, it.event_label or "",
                    actor_id, str(meta.get("matched_name") or ""),
                    _json({"industries": list(it.pool_impact.industries),
                           "symbols": list(it.pool_impact.symbols)}),
                    _entities_json(it),
                    int(meta.get("candidates") or 0),
                    1 if meta.get("longest_match") else 0,
                    _json(list(it.uncertain_fields)), it.secondary_events or "",
                    it.reasoning or "", _json(inconsistent.get(it.id) or []), degraded,
                    # ★ L1 的原始 `actor`(**判定层的输入**,不是展示字段)。
                    #   落它才能让"复用轮"重构出与首轮等价的 LabelItem —— 见
                    #   `db._SCHEMA` 里 `actor` 列的注释与 `pipeline._reuse_safe`。
                    it.actor or "",
                    # ★ L2 展示打分(跑在 persist 之前,顺带落)
                    it.importance, it.importance_reason or "",
                    run_id if (it.importance is not None or it.entities) else "")
            conn.execute(
                f"INSERT INTO news_label ({','.join(_LABEL_COLS)}) "
                f"VALUES ({','.join('?' * len(_LABEL_COLS))}) "
                "ON CONFLICT(message_id) DO UPDATE SET "
                + ",".join(f"{c}=excluded.{c}" for c in _LABEL_COLS[1:])
                + (" WHERE news_label.degraded = 1"
                   " OR (news_label.run_id = excluded.run_id"
                   " AND excluded.degraded = 0)"
                   if overwrite_own_run else
                   " WHERE news_label.degraded = 1"),
                vals)
            n += 1
    conn.commit()
    return n


# ---------------------------------------------------------------- L2 增强(展示列)

def persist_l2_enrichment(conn, run_id: str, items: list) -> int:
    """把 L2 增强**只写展示列**(2026-10-01)。返回实际更新的行数。

    为什么需要独立于 `persist_labels`:主 upsert 的 WHERE 是
    `degraded=1 OR (run_id=excluded.run_id 且非降级)` —— **复用行**的
    `run_id` 是上一轮的,永远过不了这个 WHERE → L2 给它们补的
    `event_label`/`entities`/`importance` 会**静默不落库**。
    而读库路径(§4⑥)现在成了默认视图:不落库 = L2 白跑、下次打开看不见。

    ⚠️ 纪律:**只写展示列**(event_label/reasoning/entities/importance/
    importance_reason/l2_run_id),判定列(scope/polarity/severity/event_type/
    actor/actor_id/pool_impact…)一个不碰 —— 那是"灯只依赖 L1"的落点。
    `l2_run_id` 记增强来自哪一轮("这行的 entities 是谁标的"可追溯)。
    """
    n = 0
    for it in items:
        enriched = bool(it.importance is not None or it.event_label
                        or it.reasoning or it.entities)
        if not enriched:
            continue
        cur = conn.execute(
            "UPDATE news_label SET event_label=?, reasoning=?, entities=?,"
            " importance=?, importance_reason=?, l2_run_id=?"
            " WHERE message_id=? AND degraded=0",
            (it.event_label or "", it.reasoning or "", _entities_json(it),
             it.importance, it.importance_reason or "", run_id, it.id))
        n += cur.rowcount if cur.rowcount > 0 else 0
    conn.commit()
    return n


# ---------------------------------------------------------------- news_event

def persist_events(conn, run_id: str, trade_date: str, events: list[dict]) -> int:
    """写 `news_event`(归并后的事件簇 = 灯的命中计数单位)。**一行 = 一个事件。**

    ⚠️ **唯一键是 `(run_id, representative_id)`**(2026-09-28 修):
    原实现落在 `(run_id, actor_id, direction, event_type)` 上,并靠 upsert "翻状态"。
    但 `merge_events` **刻意不合并** `actor_id=unknown` 的事件(防假合并),
    而它们占**事件的 92%** —— 三元组对它们根本不唯一,于是落库把上千个独立事件
    压成 1 行,`member_ids` 还被**覆盖**掉。实测一轮 1,290 条:
    **内存 1,140 个事件 → 库里 125 行,丢 89%**(`unknown|flat|other` 一个三元组
    装了 237 个独立事件)。灯不受影响(它在内存里算),**坏的是库/看板/账单**。
    """
    n = 0
    for e in events:
        # `INSERT OR REPLACE`:同一 `(run_id, representative_id)` 重写时覆盖自己,
        # 不同代表消息(= 不同事件)**各占一行** —— 这正是要的语义。
        conn.execute(
            "INSERT OR REPLACE INTO news_event (run_id, trade_date, actor_id, direction,"
            " event_type, event_key, severity, polarity, scope, representative_id,"
            " member_ids, merge_log, status, admit_lamp) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (run_id, trade_date, e["actor_id"], e["direction"], e["event_type"],
             e["event_key"], e["severity"], e["polarity"], e["scope"],
             e["representative_id"], _json(e["member_ids"]),
             _json([{"why": w} for w in (e.get("merge_log") or [])]),
             e.get("status") or "merged", 1 if e.get("admit_lamp") else 0))
        n += 1
    conn.commit()
    return n


# ---------------------------------------------------------------- news_run

_RUN_COLS = ("run_id", "trade_date", "started_at", "finished_at", "window_start",
             "window_end", "raw_count", "dedup_count", "batches_total", "batches_done",
             "calls_total", "calls_by_batch", "steps_used", "max_steps_hit", "coverage",
             "uncovered_ids", "uncovered_reason", "degraded", "fallback_used",
             "data_unavailable", "lamp_level", "lamp_hits", "critique_runs",
             "critique_fixes", "rejected_calls", "reused_count", "reused_batches",
             # 两级架构读数(见 `db._SCHEMA` 的注释:没有它们,两轮 run 在库里
             # 长得一模一样 → 换架构前后无从比对)
             "pipeline_mode", "l1_repairs", "l2_targets", "l2_updated", "l2_calls",
             "l2_degraded", "degrade_reason", "l1_model", "l1_preflight",
             # 理解窗上界的账(§4④):max_hours / understood_hours / understood_count /
             # dropped_messages —— "本次理解 X/Y h"落库,复盘才有据可查
             "max_hours", "understood_hours", "understood_count", "dropped_messages")


def persist_run(conn, report: dict, *, trade_date: str, window: dict, coverage: dict,
                lamp: dict, data_unavailable: bool, fallback_used: bool) -> None:
    """写 `news_run`(每轮运行账单 —— 看板 9 个板块的主数据源)。"""
    row = {
        "run_id": report["run_id"], "trade_date": trade_date,
        "started_at": report.get("started_at"), "finished_at": report.get("finished_at"),
        # ⚠️ `collect_window` 发的键是 `since`/`until`,**不是** `start`/`end`。
        # 此前只读 `start`/`end` → 生产库里 `window_start`/`window_end` **一直是 NULL**
        # (测试夹具恰好用 `start`/`end`,所以测试通过而生产静默写 NULL —— 夹具掩盖了 bug)。
        # 两套键都认,向后兼容。
        "window_start": window.get("since") or window.get("start"),
        "window_end": window.get("until") or window.get("end"),
        "raw_count": report.get("raw_count"), "dedup_count": report.get("input_count"),
        "batches_total": report.get("batches_total"),
        "batches_done": report.get("batches_finalized"),
        "calls_total": report.get("calls_total"),
        "calls_by_batch": _json(report.get("calls_by_batch") or {}),
        "steps_used": report.get("steps_used"),
        "max_steps_hit": 1 if report.get("max_steps_hit") else 0,
        "coverage": coverage.get("ratio"),
        "uncovered_ids": _json(coverage.get("uncovered_ids") or []),
        "uncovered_reason": coverage.get("uncovered_reason") or "",
        "degraded": 1 if report.get("degraded") else 0,
        "fallback_used": 1 if fallback_used else 0,
        "data_unavailable": 1 if data_unavailable else 0,
        "lamp_level": lamp.get("level"),
        "lamp_hits": _json([h.get("event_key") for h in (lamp.get("hits") or [])]),
        # ★ 增量复用读数(未送模型 = 省下的钱与时间)
        "reused_count": report.get("reused_count") or 0,
        "reused_batches": report.get("reused_batches") or 0,
        "critique_runs": report.get("critique_runs") or 0,
        "critique_fixes": report.get("critique_fixes") or 0,
        # ★ 逐条拒绝的标签数。`_act_classify` 是"逐条接纳":单条非法只丢该条,
        # 其余照常落库 —— 容错好,但**丢了多少条只有这个数看得见**。
        # 真实 run 实测:434 条提交里 63 条被拒(14.5%),此前这个数字
        # 只存在于内存 report 里,**从不落库** → 看板上完全看不到。
        "rejected_calls": report.get("rejected_calls") or 0,
        # ★ 两级架构读数(2026-09-27)。`mode` 由 L1 的 report 直接给;
        #   `run_agent` 不发这个键 → 老路径落回 `agent`(与 DEFAULT 一致)。
        "pipeline_mode": str(report.get("mode") or "agent"),
        "l1_repairs": report.get("l1_repairs") or 0,
        "l2_targets": report.get("l2_targets") or 0,
        "l2_updated": report.get("l2_updated") or 0,
        "l2_calls": report.get("l2_calls") or 0,
        "l2_degraded": 1 if report.get("l2_degraded") else 0,
        # ★ "这轮为什么灰"(`2026-09-28`):与 `pre_state.degrade_reason` 同源
        #   —— 都是 `lamp["reasons"]`。区别是 `pre_state` 每天只有一行会被覆盖,
        #   `news_run` 留的是**每一轮**,事后回查"这轮是不是白跑"才有可能。
        "degrade_reason": ";".join(lamp.get("reasons") or []),
        # ★ 本轮 L1 实际用的模型 + 预检结论(2026-09-28)。
        #   `l1` 路径的 report 里有;`agent` 路径没有 → 落空串(明确表示"不是 L1 轮")。
        "l1_model": str(report.get("l1_model") or ""),
        "l1_preflight": str(report.get("l1_preflight") or ""),
        # ★ 理解窗上界的账(§4④)。裁剪信息由 pipeline 写进 window 后传到这里。
        "max_hours": window.get("max_hours") or 0,
        "understood_hours": window.get("understood_hours"),
        "understood_count": window.get("understood_count"),
        "dropped_messages": window.get("dropped_messages") or 0,
    }
    conn.execute(
        f"INSERT OR REPLACE INTO news_run ({','.join(_RUN_COLS)}) "
        f"VALUES ({','.join('?' * len(_RUN_COLS))})",
        tuple(row[c] for c in _RUN_COLS))
    conn.commit()


# ---------------------------------------------------------------- pre_state


def persist_pre_state(conn, trade_date: str, lamp: dict, run_id: str,
                      coverage: dict) -> None:
    """T1 定级写库(每日一份)。**扩展列**:`coverage` / `degrade_reason` /
    `event_hits` / `run_id`(见 `news/migrate.py`)。

    灰灯时 `degrade_reason` 记下"为什么不知道"—— 这是把 A.2 那个 bug
    (数据坏 → 绿灯)在**数据层**上也修掉:历史记录里能看出当时是"没风险"还是"没数据"。
    """
    from .workflow import classify_uncovered
    degrade_reason = ";".join(lamp.get("reasons") or [])
    if coverage.get("uncovered_reason"):
        degrade_reason = (degrade_reason + "; " if degrade_reason else "") \
            + classify_uncovered(coverage)
    try:
        conn.execute(
            "INSERT INTO pre_state (trade_date, level, name, hint, evidence,"
            " per_symbol, hits, bonus, coverage, degrade_reason, event_hits, run_id,"
            " updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,datetime('now','localtime'))"
            " ON CONFLICT(trade_date) DO UPDATE SET level=excluded.level,"
            " name=excluded.name, hint=excluded.hint, evidence=excluded.evidence,"
            " per_symbol=excluded.per_symbol, hits=excluded.hits, bonus=excluded.bonus,"
            " coverage=excluded.coverage, degrade_reason=excluded.degrade_reason,"
            " event_hits=excluded.event_hits, run_id=excluded.run_id,"
            " updated_at=excluded.updated_at",
            (trade_date, lamp["level"], lamp["name"], lamp["hint"],
             _json(lamp.get("evidence") or []), _json(lamp.get("per_symbol") or []),
             _json(lamp.get("hits") or []), _json(lamp.get("bonus") or {}),
             lamp.get("coverage"), degrade_reason,
             _json([h.get("event_key") for h in (lamp.get("hits") or [])]), run_id))
        conn.commit()
    except Exception as exc:  # noqa: BLE001  持久化失败不影响盘前视图
        logger.warning("pre_state 写入失败(可能未跑 news/migrate): %s", exc)


# ---------------------------------------------------------------- news_raw

def persist_raw(conn, run_id: str, trade_date: str, raw: list[dict]) -> int:
    """写 `news_raw`(覆盖率比对与审计的唯一输入集)。`(trade_date, ts, text)` 幂等。"""
    from datetime import datetime
    now = datetime.now().isoformat(timespec="seconds")
    n = 0
    for it in raw:
        conn.execute(
            "INSERT INTO news_raw (run_id, trade_date, ts, source, text, cross, fetched_at)"
            " VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(trade_date, ts, text) DO UPDATE SET cross=excluded.cross,"
            " run_id=excluded.run_id",
            (run_id, trade_date, str(it.get("time") or ""), str(it.get("source") or ""),
             str(it.get("text") or ""), int(it.get("cross") or 1), now))
        n += 1
    conn.commit()
    return n


def fetch_raw_ids(conn, trade_date: str) -> dict[int, str]:
    """取某交易日的 `news_raw` → `{id: text}`,供 Workflow 的消歧探针与列表展示。"""
    rows = conn.execute(
        "SELECT id, text FROM news_raw WHERE trade_date = ?", (trade_date,)).fetchall()
    return {int(r["id"]): str(r["text"]) for r in rows}


# ---------------------------------------------------------------- 只读回放(§4⑥)

def fetch_run(conn, run_id: str | None = None) -> dict | None:
    """取某一轮 `news_run` 行;`run_id=None` 取**最近一轮**(按 started_at 倒序)。

    供只读路径"看上次结果"用 —— 结果早已落库,只差一个读它的入口。
    """
    if run_id:
        row = conn.execute("SELECT * FROM news_run WHERE run_id = ?", (run_id,)).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM news_run ORDER BY started_at DESC, run_id DESC LIMIT 1").fetchone()
    return dict(row) if row is not None else None


def fetch_events(conn, run_id: str) -> list[dict]:
    """取某轮 `news_event` 全部事件簇行(只读回放用;一行 = 一个事件)。"""
    rows = conn.execute(
        "SELECT * FROM news_event WHERE run_id = ?", (run_id,)).fetchall()
    return [dict(r) for r in rows]


def label_rows(conn, run_id: str) -> list[dict]:
    """取某 run 的标签行(供列表展示:代表消息的原文与标签)。"""
    rows = conn.execute(
        "SELECT l.*, r.ts AS ts, r.source AS source, r.text AS text, r.cross AS cross "
        "FROM news_label l LEFT JOIN news_raw r ON r.id = l.message_id "
        "WHERE l.run_id = ? ORDER BY l.message_id", (run_id,)).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------- 增量复用

#: `IN (...)` 的分片大小。SQLite 的变量上限默认 32766(老版本 999),
#: 1346 条一轮的规模**必须分片** —— 否则 `too many SQL variables`。
_SQL_CHUNK = 400


def fetch_labels_by_ids(conn, ids) -> dict[int, dict]:
    """按 `message_id` 取**可复用**的标签行(`degraded = 0` 才算)。

    ★ 这是"增量复用"的数据来源。动机(实测):同一窗口重复跑,**Agent 把 1346 条
    重新理解一遍** —— 54 批 × 73.8s = 141 min,周一早上再跑还是 141 min,重复 90%+。

    ⚠️ **只复用 `degraded = 0`**:降级标签是"这批没跑完/输出不可用"的产物,
    复用它等于把上次的失败固化下来(好数据才配被复用)。
    """
    want = sorted({int(i) for i in ids})
    out: dict[int, dict] = {}
    for i in range(0, len(want), _SQL_CHUNK):
        chunk = want[i:i + _SQL_CHUNK]
        if not chunk:
            continue
        rows = conn.execute(
            "SELECT * FROM news_label WHERE degraded = 0 AND message_id IN "
            f"({','.join('?' * len(chunk))})", chunk).fetchall()
        for r in rows:
            out[int(r["message_id"])] = dict(r)
    return out


def label_rows_by_ids(conn, ids) -> dict[int, dict]:
    """按 `message_id` 取标签行 + 原文(供载荷回填)。

    ⚠️ 载荷**必须按 `message_id` 取,不能按 `run_id` 取**:复用来的标签行
    在 `news_label` 里仍挂着**上一轮的 `run_id`**(upsert 的
    `WHERE news_label.degraded = 1` 会挡住整行更新,这是**有意**的幂等设计)——
    按 `run_id` 查会把这些行漏掉 → 复用越多,列表里"有事件没原文"的空洞越多。
    """
    want = sorted({int(i) for i in ids})
    out: dict[int, dict] = {}
    for i in range(0, len(want), _SQL_CHUNK):
        chunk = want[i:i + _SQL_CHUNK]
        if not chunk:
            continue
        rows = conn.execute(
            "SELECT l.*, r.ts AS ts, r.source AS source, r.text AS text, r.cross AS cross "
            "FROM news_label l LEFT JOIN news_raw r ON r.id = l.message_id "
            f"WHERE l.message_id IN ({','.join('?' * len(chunk))})", chunk).fetchall()
        for r in rows:
            out[int(r["message_id"])] = dict(r)
    return out
