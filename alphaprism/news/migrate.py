# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""P4a 迁移:`pre_state` 扩列(幂等,可重复执行)。

**DDL 归属**(§4.4):
  - **新表 DDL 进 `db.py:_SCHEMA`**(`CREATE TABLE IF NOT EXISTS` 本身幂等,
    `init_db()` 已负责建表,集中一处可读);
  - **`pre_state` 扩列**在本模块 —— 沿用 `db.py:_migrate_catalyst_status` 的既有模式
    (`PRAGMA table_info` 查列 → 缺则 `ALTER`)。SQLite 的 `ALTER TABLE ADD COLUMN`
    幂等性靠"先查再加"保证。

**回滚**:新表可 `DROP`;`pre_state` 扩列**无害**(旧代码不读新列)。

> ⚠️ **批次顺序的一处调整(如实记录)**:实施方案把 `migrate.py` 排在 **P4a**,
> 但 P3 的 `persist_pre_state` 需要 `coverage` / `degrade_reason` 两列。
> 若等到 P4a 才建,P3 上线后会**静默写不进去**(只留一条 warning)。
> 故 `pre_state` 扩列**提前到 P3 一并交付**;P4a 保留
> "建验证表 + 回滚与幂等验证"两件事,并把本模块纳入其验收范围。
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

#: `pre_state` 需要补充的列:`(列名, 类型)`。
#: - `coverage`       本轮消息覆盖率(与灯一起留痕,便于事后判断灯是否可信)
#: - `degrade_reason` 灰灯原因("为什么不知道")—— 把 A.2 那个 bug 在**数据层**也修掉:
#:                    历史记录里能区分"没风险"与"没数据"
#: - `event_hits`     命中的事件键列表(JSON)
#: - `run_id`         回指 `news_run`(可下钻到那一轮的批次/调用/未覆盖 id)
PRE_STATE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("coverage", "REAL"),
    ("degrade_reason", "TEXT"),
    ("event_hits", "TEXT"),
    ("run_id", "TEXT"),
)

#: `news_label` 需要补充的列。
#: - `entities` Agent 抽取的实体列表(JSON)。此前**完全没有持久化**,
#:   导致看板第 7 项「枚举完备性」的 `entity_type` 维度**无从统计**
#:   (`boards._enums` 里那一行因 `col is None` 被静默 `continue` 跳过),
#:   第 8 项「实体归一化」也只剩 `actor_id`,看不到 `target`/`affected` 角色。
#:   ⚠️ 新库由 `db._SCHEMA` 建出该列;老库靠这里 `ALTER` 补。
NEWS_LABEL_COLUMNS: tuple[tuple[str, str], ...] = (
    ("entities", "TEXT"),
    ("alias_candidates", "INTEGER"),   # 该消息的 actor 名称**同时命中几个别名**
    ("longest_match", "INTEGER"),      # 是否触发了"最长匹配优先"(candidates>1)
    # ★ L1 的原始 `actor`(2026-09-28)。**必须迁移**:老库的 `news_label` 没有它,
    #   而"复用轮"要靠它重构判定层输入 —— 缺列会让整批 `actor_id` 退化成 `unknown`,
    #   于是"全新跑"与"全复用跑"的灯会不一样(实测)。
    ("actor", "TEXT"),
    # ★ L2 展示打分(2026-10-01):importance 1-5 + 理由 + 增强来源轮。
    #   只服务列表精选排序,不进灯/判定。
    ("importance", "INTEGER"),
    ("importance_reason", "TEXT"),
    ("l2_run_id", "TEXT"),
)

#: `news_run` 需要补充的列(真实 run 暴露的可观测性缺口)。
NEWS_RUN_COLUMNS: tuple[tuple[str, str], ...] = (
    ("rejected_calls", "INTEGER"),
    # 增量复用读数:老库靠这里 ALTER 补(新库由 `db._SCHEMA` 直接建出)
    ("reused_count", "INTEGER"),
    ("reused_batches", "INTEGER"),
    # 两级架构读数(2026-09-27)。**必须迁移而不是只改建表语句**:本机生产库是
    # 早就存在的 `news_run`,光改 `_SCHEMA` 对它无效 → 老库会静默少这几列。
    ("pipeline_mode", "TEXT"),
    ("l1_repairs", "INTEGER"),
    ("l2_targets", "INTEGER"),
    ("l2_updated", "INTEGER"),
    ("l2_calls", "INTEGER"),
    ("l2_degraded", "INTEGER"),
    # ★ "这轮为什么灰"?与 `pre_state.degrade_reason` 同义,但**按轮**留痕:
    #   实测额度耗尽时 `coverage` 只会降一个数,回头看不出这轮是不是白跑;
    #   `pre_state` 只存当天一份会被覆盖,`news_run` 留的是每一轮。
    ("degrade_reason", "TEXT"),
    # ★ 本轮 L1 实际用的模型 + 预检结论(2026-09-28)。
    #   跨轮比较必须能按模型分组 —— 实测跨模型 severity 一致率仅 13%。
    ("l1_model", "TEXT"),
    ("l1_preflight", "TEXT"),
    # ★ 理解窗上界的账(2026-09-29,§4④):老库靠这里 ALTER 补。
    ("max_hours", "REAL"),
    ("understood_hours", "REAL"),
    ("understood_count", "INTEGER"),
    ("dropped_messages", "INTEGER"),
)


def _columns(conn, table: str) -> set[str]:
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}


def _rebuild_news_event(conn) -> bool:
    """把 `news_event` 的**唯一键**从三列三元组换成 `(run_id, representative_id)`。

    → 是否真的重建了(**幂等**:已是新键就什么都不做)。

    ⚠️ **为什么必须重建而不是 ADD COLUMN**:唯一键写在建表语句里,SQLite 改不了
    (`sqlite_autoindex` 也删不掉),只能"新建 → 拷 → 删旧 → 改名"。

    ⚠️ **老行救不回来**:旧键把上千个独立事件压成了一行,`member_ids` 是被覆盖后的
    残留 —— 重建只保证**结构**正确,历史行里的丢件是永久损失(实测丢了 89%)。
    """
    import re

    from ..db import _SCHEMA

    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND "
                       "name='news_event'").fetchone()
    if row is None:
        return False
    if "unique(run_id,representative_id)" in (row["sql"] or "").replace(" ", "").lower():
        return False                                   # 已是新键
    m = re.search(r"(CREATE TABLE IF NOT EXISTS news_event\s*\(.*?\n\));", _SCHEMA, re.S)
    if not m:
        return False                                   # 找不到新 DDL,不动(宁可不动)
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(news_event)")]
    col_list = ",".join(cols)
    conn.execute("ALTER TABLE news_event RENAME TO news_event_old")
    conn.execute(m.group(1))
    conn.execute(f"INSERT INTO news_event ({col_list}) "
                 f"SELECT {col_list} FROM news_event_old")
    conn.execute("DROP TABLE news_event_old")
    # 索引随被删的表一起没了 → 用 `_SCHEMA` 重建(全是 IF NOT EXISTS,幂等)
    conn.executescript(_SCHEMA)
    conn.commit()
    logger.warning("news_event 唯一键已重建为 (run_id, representative_id);"
                   "老行里的丢件无法追回(旧键把独立事件压成了一行)")
    return True


def migrate(conn) -> dict:
    """P4a 迁移(幂等):`pre_state` / `news_label` / `news_run` 扩列 + `news_event` 换键。

    返回 `{"added": [...], "existing": [...], "tables": {...}, "news_event_rebuilt": bool}`,
    便于验收比对。
    """
    from ..db import _SCHEMA

    # ⚠️ 换键要在扩列**之前**做:重建会把旧表整表拷过来,若先扩了列,列清单就对不上了
    #    (`news_event` 目前没有扩列项,但把顺序写死免得将来踩)。
    rebuilt = _rebuild_news_event(conn)

    added, existing = [], []
    for table, spec in (("pre_state", PRE_STATE_COLUMNS),
                        ("news_label", NEWS_LABEL_COLUMNS),
                        ("news_run", NEWS_RUN_COLUMNS)):
        have = _columns(conn, table)
        for col, typ in spec:
            if col in have:
                existing.append(col)
                continue
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
            added.append(col)
    conn.commit()
    # 新表:确认 _SCHEMA 里的建表语句都已生效(init_db 负责执行,此处只做体检)
    tables = {}
    for name in ("news_raw", "news_label", "news_event", "news_run", "news_critique",
                 "news_target", "news_target_verification"):
        if f"CREATE TABLE IF NOT EXISTS {name}" in _SCHEMA:
            tables[name] = len(_columns(conn, name)) if _columns(conn, name) else 0
    if added:
        logger.info("pre_state 扩列: %s", added)
    return {"added": added, "existing": existing, "tables": tables,
            "news_event_rebuilt": rebuilt}


def rollback(conn) -> dict:
    """回滚 **P4a 的新表**(`DROP`)。

    ⚠️ `pre_state` 的扩列**不回滚**:SQLite 3.35+ 才支持 `DROP COLUMN`,且旧代码
    本就不读新列 —— 留着无害,强行回滚反而增加风险(§七 回滚策略)。
    """
    dropped = []
    for name in ("news_target_verification", "news_target"):
        conn.execute(f"DROP TABLE IF EXISTS {name}")
        dropped.append(name)
    conn.commit()
    return {"dropped": dropped, "note": "pre_state 扩列不回滚(无害:旧代码不读新列)"}
