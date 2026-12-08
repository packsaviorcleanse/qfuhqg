# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""P5 数据看板:9 个板块的聚合。**零 LLM,只读。**

对应目标形态 §七。三条通用约定:
  - **样本不足的组诚实标注**(`small_sample`,n < 20);
  - **分层单维**(不做多维交叉,理由见 §5.4 / A.9);
  - **新旧数据分表读、分别标注**(§4.3):两套分类口径不同,合并会被口径差异污染。

> 看板冷启动无数据是**已知且可接受**的(§4.3):需跑 2–4 周积累。
> 故每个板块都返回 `n` 与 `small_sample`,前端据此显式标灰,而不是画一条假曲线。
"""
from __future__ import annotations

import json
import logging

logger = logging.getLogger(__name__)

#: 板块键 → (标题, 说明)。顺序即前端展示顺序。
BOARDS = {
    "verification": ("应验率账单", "单维分层:范围 / 事件类型 / 严重级各自独立统计,不做交叉"),
    "critique": ("Critique 效果账单", "修正率 / 修正正确率 / 漏检率"),
    "alpha": ("alpha 曲线", "信息层 alpha(一消息一入曲线点);新旧分两条,不合并"),
    "fallback": ("兜底触发账单", "关键词表兜底率 / Agent 失败率 / 数据不可用率"),
    "calls": ("Agent 调用账单", "每批调用次数 / 总调用次数"),
    "coverage": ("覆盖率账单", "每轮覆盖率 + 未覆盖原因分类"),
    "enums": ("枚举完备性账单", "封闭字段的 `other` 占比,**分维度看**"),
    "actors": ("实体归一化账单", "`unknown` 占比 / 别名命中分布 / 最长匹配触发次数"),
    "price_echo": ("价格回声账单", "`price_echo` 占比及其应验率"),
}


def _json(raw, default):
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw) if raw else default
    except (TypeError, ValueError):
        return default


def _rate(num: int, den: int) -> float:
    return round(num / den, 4) if den else 0.0


# ---------------------------------------------------------------- 各板块


def _verification(conn) -> dict:
    from .verify import aggregate_stats, legacy_stats, unresolved_stats

    new = aggregate_stats(conn, n_day=20)
    out = {"new": new, "legacy": legacy_stats(conn, n_day=20),
           "unresolved": unresolved_stats(conn),
           # 顶层 `small_sample`:前端用统一字段挂"样本不足"角标
           "small_sample": new["total"]["small_sample"]}
    # 可下钻:列出全部分层键(**排序**保证展示稳定)
    out["dimensions"] = {
        "scope": sorted(b["key"] for b in new["by_scope"]),
        "severity": sorted(b["key"] for b in new["by_severity"]),
        "event_type": sorted(b["key"] for b in new["by_event_type"]),
    }
    return out


def _critique(conn) -> dict:
    rows = conn.execute(
        "SELECT field, verdict, COUNT(*) AS n FROM news_critique GROUP BY field, verdict"
    ).fetchall()
    by_field: dict[str, dict] = {}
    for r in rows:
        d = by_field.setdefault(r["field"], {"n": 0, "correct": 0, "wrong": 0, "unknown": 0})
        d["n"] += r["n"]
        d[r["verdict"] or "unknown"] += r["n"]
    total = conn.execute("SELECT COUNT(*) AS n FROM news_critique").fetchone()["n"] or 0
    graded = conn.execute(
        "SELECT COUNT(*) AS n FROM news_critique WHERE verdict IN ('correct','wrong')"
    ).fetchone()["n"] or 0
    correct = conn.execute(
        "SELECT COUNT(*) AS n FROM news_critique WHERE verdict='correct'"
    ).fetchone()["n"] or 0
    run = conn.execute(
        "SELECT SUM(critique_runs) AS r, SUM(critique_fixes) AS f FROM news_run"
    ).fetchone()
    fixes = run["f"] or 0
    # 修正率 = 修正条数 / 触发 critique 的次数(每轮 critique 平均改几条)
    runs = run["r"] or 0
    return {
        "by_field": [{"field": k, **v} for k, v in sorted(by_field.items())],
        "total": total, "graded": graded,
        "correct_rate": _rate(correct, graded),     # 修正正确率(已回填部分)
        "critique_runs": runs, "critique_fixes": fixes,
        "fix_rate": _rate(fixes, runs),
        "small_sample": graded < 20,
        "note": "verdict 由 P4b 回填;**n_day=3 需 3 个交易日、20 需 20 个交易日**才能观测到",
    }


def _alpha(conn) -> dict:
    from .verify import aggregate_stats, legacy_stats

    new = aggregate_stats(conn, n_day=20)["alpha_curve"]
    old = legacy_stats(conn, n_day=20)["alpha_curve"]
    return {"new": new, "legacy": old,
            "note": "两套分类口径不同(10 类词表 vs 15 类枚举)→ **分两条画,不合并**",
            "small_sample": len(new) < 20}


def _fallback(conn) -> dict:
    rows = conn.execute(
        "SELECT trade_date, degraded, fallback_used, data_unavailable, coverage "
        "FROM news_run ORDER BY trade_date").fetchall()
    n = len(rows)
    return {
        "series": [{"date": r["trade_date"], "degraded": r["degraded"],
                    "fallback": r["fallback_used"], "unavailable": r["data_unavailable"],
                    "coverage": r["coverage"]} for r in rows],
        "runs": n,
        "degrade_rate": _rate(sum(1 for r in rows if r["degraded"]), n),
        "fallback_rate": _rate(sum(1 for r in rows if r["fallback_used"]), n),
        "unavailable_rate": _rate(sum(1 for r in rows if r["data_unavailable"]), n),
        "small_sample": n < 20,
    }


def _calls(conn) -> dict:
    rows = conn.execute(
        "SELECT run_id, trade_date, calls_total, calls_by_batch, steps_used,"
        " max_steps_hit, batches_total, batches_done FROM news_run ORDER BY trade_date"
    ).fetchall()
    n = len(rows)
    return {
        "series": [{"date": r["trade_date"], "calls": r["calls_total"],
                    "steps": r["steps_used"], "batches": r["batches_total"],
                    "done": r["batches_done"], "max_steps_hit": r["max_steps_hit"]}
                   for r in rows],
        "runs": n,
        "avg_calls": round(sum(r["calls_total"] or 0 for r in rows) / n, 2) if n else 0,
        "avg_calls_per_batch": round(
            sum((r["calls_total"] or 0) for r in rows)
            / max(1, sum((r["batches_total"] or 0) for r in rows)), 2),
        # ★ 熔断是**异常路径**(§4.2):频繁触发 = 参数失配的信号
        "circuit_breaker_runs": sum(1 for r in rows if r["max_steps_hit"]),
        "detail": [{"run_id": r["run_id"], "date": r["trade_date"],
                    "calls_by_batch": _json(r["calls_by_batch"], {})} for r in rows[-10:]],
        "small_sample": n < 20,
    }


def _coverage(conn) -> dict:
    from .workflow import classify_uncovered

    # ★ `rejected_calls` 是后加的列,**老库上可能还不存在**:
    # `init_db` 会调迁移,但 `_migrate_news` 有意"失败不阻断建库"
    # (`db.py:522`)—— 于是"列缺失"是**预期内**的状态,不能让它把看板打挂。
    # 缺列时退化为 0,而不是抛 `no such column`。
    has_rej = "rejected_calls" in {
        r["name"] for r in conn.execute("PRAGMA table_info(news_run)")}
    rej_sel = "rejected_calls" if has_rej else "0 AS rejected_calls"

    rows = conn.execute(
        "SELECT run_id, trade_date, coverage, uncovered_ids, uncovered_reason,"
        f" raw_count, dedup_count, {rej_sel} FROM news_run "
        "ORDER BY trade_date").fetchall()
    n = len(rows)
    reasons: dict[str, int] = {}
    for r in rows:
        if r["uncovered_reason"]:
            reasons[r["uncovered_reason"]] = reasons.get(r["uncovered_reason"], 0) + 1
    return {
        "series": [{"date": r["trade_date"], "coverage": r["coverage"],
                    "uncovered": len(_json(r["uncovered_ids"], [])),
                    "reason": r["uncovered_reason"],
                    "reason_text": classify_uncovered({"uncovered_reason": r["uncovered_reason"]}),
                    "raw": r["raw_count"], "dedup": r["dedup_count"],
                    # ★ 逐条被拒的标签数。它**不是**覆盖率的一部分(被拒的条目
                    # 模型通常会重发),但它是"模型输出质量"的直接读数 ——
                    # 真实 run 实测 14.5%,此前完全不可见。
                    "rejected": r["rejected_calls"] or 0} for r in rows],
        "runs": n,
        "avg_coverage": round(sum(r["coverage"] or 0 for r in rows) / n, 4) if n else 0,
        "total_rejected": sum(int(r["rejected_calls"] or 0) for r in rows),
        # 六类入口(§4.3 + 批次划分遗漏)
        "reasons": [{"key": k, "n": v, "text": classify_uncovered({"uncovered_reason": k})}
                    for k, v in sorted(reasons.items(), key=lambda kv: -kv[1])],
        "small_sample": n < 20,
    }


def _enums(conn) -> dict:
    """★ 封闭字段的 `other` 占比,**分维度看**。

    否则 `price_echo` 这类**分类缺失**会被误判成"枚举不够"(§八 关键设计原则)。

    三个维度(**缺一不可**,§5.3 表格第 7 项):
      - `event_type`   直接取自 `news_label.event_type`;
      - `transmission` 取自 JSON 列表列;
      - `entity_type`  **需从 `news_label.entities` 的 JSON 里展开** ——
        此前该维度因"没有实体列"被 `if col is None: continue` 静默跳过,
        于是看板上只有 2/3 个维度,而 `entity_type` 恰恰是最容易漏的一维。
    """
    total = conn.execute("SELECT COUNT(*) AS n FROM news_label").fetchone()["n"] or 0
    out = []
    # ---- 标量列:event_type ----
    rows = conn.execute("SELECT event_type AS v FROM news_label").fetchall()
    n_other = sum(1 for r in rows if str(r["v"]) == "other")
    out.append({"field": "event_type", "n": total, "other": n_other,
                "other_rate": _rate(n_other, total), "small_sample": total < 20})
    # ---- JSON 列表列:transmission ----
    rows = conn.execute("SELECT transmission AS v FROM news_label").fetchall()
    n_other = 0
    for r in rows:
        vals = _json(r["v"], [])
        if any(str(v) == "other" for v in (vals if isinstance(vals, list) else [vals])):
            n_other += 1
    out.append({"field": "transmission", "n": total, "other": n_other,
                "other_rate": _rate(n_other, total), "small_sample": total < 20})
    # ---- 实体 JSON 列:entity_type(展开每条消息的所有实体)----
    # 口径:一条消息只要有**任一**实体的 type 是 `other`,该消息计一次 ——
    # 与上面两维"该字段出现 other 即计一次"保持一致(按**消息**计数,不按实体计数)。
    rows = conn.execute("SELECT entities AS v FROM news_label").fetchall()
    n_other = 0
    n_with_entity = 0
    for r in rows:
        ents = _json(r["v"], [])
        if not isinstance(ents, list) or not ents:
            continue
        n_with_entity += 1
        if any(str((e or {}).get("type")) == "other"
               for e in ents if isinstance(e, dict)):
            n_other += 1
    out.append({"field": "entity_type", "n": n_with_entity, "other": n_other,
                "other_rate": _rate(n_other, n_with_entity),
                "small_sample": n_with_entity < 20,
                # 与另两维口径不同的地方要**说清楚**,否则会被误读成"覆盖率低"
                "note": "分母 = 有实体的消息数(无实体消息不计入)"})
    return {
        "dimensions": out,
        "total_labels": total,
        "small_sample": total < 20,
        # 阈值**先不定**(§十 #6):无历史数据支撑,先记录 + 展示,跑 2–4 周再定
        "note": "阈值未定:先记录 + 展示,跑 2–4 周再定(目标形态 §十 #6)",
    }


def _actors(conn) -> dict:
    rows = conn.execute(
        "SELECT actor_id, COUNT(*) AS n FROM news_label GROUP BY actor_id "
        "ORDER BY n DESC").fetchall()
    total = sum(r["n"] for r in rows)
    unknown = next((r["n"] for r in rows if r["actor_id"] == "unknown"), 0)
    # ★ 最长匹配触发次数(§5.3 第 8 项明写要这个数)。
    # 此前**算不出来**:`normalize.normalize_actor` 早就返回了
    # `meta["longest_match"]` / `meta["candidates"]`,但 `store.persist_labels`
    # 从不落库 → 看板描述里承诺的"最长匹配触发次数"一直是空话。
    # 现在按**消息**计:一条消息的 actor 名称同时命中 >1 个别名即计一次。
    lm_rows = conn.execute(
        "SELECT COALESCE(SUM(longest_match), 0) AS lm,"
        " COALESCE(SUM(CASE WHEN alias_candidates > 1 THEN 1 ELSE 0 END), 0) AS multi,"
        " COALESCE(MAX(alias_candidates), 0) AS mx FROM news_label").fetchone()
    n_longest = int(lm_rows["lm"] or 0)
    n_multi = int(lm_rows["multi"] or 0)
    # 别名命中分布(命中最多的是哪些别名)
    alias_hits: dict[str, int] = {}
    for r in conn.execute(
            "SELECT actor_name, COUNT(*) AS n FROM news_label "
            "WHERE actor_name IS NOT NULL AND actor_name <> '' "
            "GROUP BY actor_name ORDER BY n DESC LIMIT 20").fetchall():
        alias_hits[str(r["actor_name"])] = r["n"]
    from .normalize import alias_collision_notes, default_alias_table
    try:
        table = default_alias_table()
        notes = alias_collision_notes(table)
        n_alias = len(table)
    except Exception as exc:                             # noqa: BLE001
        logger.warning("别名表读取失败: %s", exc)
        notes, n_alias = [], 0
    return {
        "unknown": unknown, "total": total,
        "unknown_rate": _rate(unknown, total),
        "top": [{"actor_id": r["actor_id"], "n": r["n"]} for r in rows[:20]],
        "alias_entries": n_alias,
        "alias_hits": [{"name": k, "n": v} for k, v in alias_hits.items()],
        # ★ 看板描述承诺的两个计数,现在真的有数
        "longest_match": n_longest,
        "longest_match_rate": _rate(n_longest, total),
        "collision_messages": n_multi,
        "max_candidates": int(lm_rows["mx"] or 0),
        "collision_notes": notes[:20],
        "note": "`unknown` 是**正常结果**,不是错误(不猜;假合并比假分裂更危险)",
        "small_sample": total < 20,
    }


def _price_echo(conn) -> dict:
    total = conn.execute("SELECT COUNT(*) AS n FROM news_label").fetchone()["n"] or 0
    echo = conn.execute(
        "SELECT COUNT(*) AS n FROM news_label WHERE event_type='price_echo'"
    ).fetchone()["n"] or 0
    rows = conn.execute(
        "SELECT v.outcome, COUNT(*) AS n FROM news_target_verification v "
        "JOIN news_target t ON t.id=v.target_id "
        "JOIN news_label l ON l.message_id=t.message_id "
        "WHERE l.event_type='price_echo' AND v.n_day=20 GROUP BY v.outcome").fetchall()
    hits = sum(r["n"] for r in rows if r["outcome"] == "应验")
    n_echo_v = sum(r["n"] for r in rows)
    suspect = _price_echo_suspects(conn)
    return {
        "count": echo, "total": total, "rate": _rate(echo, total),
        "verified": n_echo_v, "hit": hits, "hit_rate": _rate(hits, n_echo_v),
        # ★ 这是要验证的**诊断**:它是实测最大失败源(§11.6「行业涨价」类应验率 14%)
        "note": "预期应验率显著低于其它类(§11.6 实测「行业涨价」类仅 14%)",
        "small_sample": n_echo_v < 20,
        # ---- 探针(第 9 条消歧规则,**零 LLM**,2026-09-27 新增)----
        # `price_echo` 按 §3.3 **不进灯**。所以"价格播报里藏着事件"= **对灯不可见**。
        # 实测:200 条 price_echo 里 8 条命中(全库口径只 1/200),
        # 而有事件的各类里该判别式命中 39–87% → **有区分力,不是关键词噪声**。
        # ⚠️ 探针只给**可见性**,不给**保护** —— 命中的仍不进灯(见 §13.4)。
        "suspect": suspect,
    }


#: `inconsistent` 里属于第 9 条探针的前缀。**只认前缀**,不认整串 ——
#: `expect` 将来可能改(如 contract_order → 别的类型),看板不该跟着脆。
PRICE_ECHO_SUSPECT_PREFIX = "disambiguation_suspect:price_echo"


def _price_echo_suspects(conn) -> dict:
    """`price_echo` 里被第 9 条探针命中("价格播报里藏着事件")的计数与样例。

    这是**该盲区的唯一观测口**:命中的消息仍不进灯,只能靠这个数看趋势。
    """
    rows = conn.execute(
        "SELECT message_id, trade_date, polarity, severity, inconsistent"
        " FROM news_label WHERE event_type='price_echo'").fetchall()
    hit: list[dict] = []
    for r in rows:
        flags = _json(r["inconsistent"], [])
        if not isinstance(flags, list):
            continue
        if any(str(f).startswith(PRICE_ECHO_SUSPECT_PREFIX) for f in flags):
            hit.append({"message_id": r["message_id"], "trade_date": r["trade_date"],
                        "polarity": r["polarity"], "severity": r["severity"]})
    return {
        "n": len(hit),
        "of": len(rows),
        "rate": _rate(len(hit), len(rows)),
        "rows": hit[:50],
        "note": ("`price_echo` 不进灯(§3.3),故这些命中的事件**对灯不可见**;"
                 "探针只给可见性、不给保护(详见性能排查文档 §13.4)"),
        "small_sample": len(rows) < 20,
    }


_BUILDERS = {
    "verification": _verification, "critique": _critique, "alpha": _alpha,
    "fallback": _fallback, "calls": _calls, "coverage": _coverage,
    "enums": _enums, "actors": _actors, "price_echo": _price_echo,
}


def build_boards(conn, keys: list[str] | None = None) -> dict:
    """9 个板块概览(懒刷新:前端进 tab 才拉)。单个板块失败**不影响其余**。"""
    keys = keys or list(BOARDS)
    out: dict[str, dict] = {}
    for k in keys:
        if k not in _BUILDERS:
            out[k] = {"error": "未知板块"}
            continue
        try:
            data = _BUILDERS[k](conn)
            data["title"], data["desc"] = BOARDS[k]
            out[k] = data
        except Exception as exc:                         # noqa: BLE001  一个板块坏不拖垮全页
            logger.warning("看板板块 %s 失败: %s", k, exc, exc_info=True)
            out[k] = {"title": BOARDS[k][0], "desc": BOARDS[k][1], "error": str(exc)}
    return out


def board_detail(conn, key: str, limit: int = 200) -> dict:
    """单板块下钻:返回明细行(分页由前端做,数据量小)。"""
    if key == "verification":
        rows = conn.execute(
            "SELECT l.message_id, l.trade_date, l.scope, l.severity, l.event_type,"
            " l.polarity, l.actor_id, t.target_code, v.n_day, v.outcome, v.excess,"
            " v.evidence FROM news_target_verification v "
            "JOIN news_target t ON t.id=v.target_id "
            "JOIN news_label l ON l.message_id=t.message_id "
            "ORDER BY l.trade_date DESC, l.message_id DESC LIMIT ?", (limit,)).fetchall()
        return {"key": key, "rows": [dict(r) for r in rows]}
    if key == "coverage":
        rows = conn.execute(
            "SELECT run_id, trade_date, coverage, uncovered_ids, uncovered_reason,"
            " batches_total, batches_done, calls_total, steps_used, max_steps_hit"
            " FROM news_run ORDER BY trade_date DESC LIMIT ?", (limit,)).fetchall()
        return {"key": key, "rows": [dict(r) for r in rows]}
    if key == "critique":
        rows = conn.execute(
            "SELECT id, run_id, message_id, field, before_val, after_val, verdict,"
            " created_at FROM news_critique ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return {"key": key, "rows": [dict(r) for r in rows]}
    if key == "actors":
        rows = conn.execute(
            "SELECT message_id, actor_id, actor_name, event_type, scope"
            " FROM news_label ORDER BY message_id DESC LIMIT ?", (limit,)).fetchall()
        return {"key": key, "rows": [dict(r) for r in rows]}
    if key == "calls":
        rows = conn.execute(
            "SELECT run_id, trade_date, calls_total, calls_by_batch, steps_used,"
            " batches_total, batches_done, max_steps_hit FROM news_run"
            " ORDER BY trade_date DESC LIMIT ?", (limit,)).fetchall()
        return {"key": key, "rows": [dict(r) for r in rows]}
    if key == "price_echo":
        # 下钻 = 第 9 条探针命中的那些(**最该先看的一批**):
        # 判成"价格播报"却含主体动作 → 事件对灯不可见。
        rows = conn.execute(
            "SELECT l.message_id, l.trade_date, l.polarity, l.severity, l.actor_id,"
            " l.inconsistent, r.text FROM news_label l"
            " LEFT JOIN news_raw r ON r.id = l.message_id"
            " WHERE l.event_type='price_echo'"
            " ORDER BY (l.inconsistent LIKE ?) DESC, l.message_id DESC LIMIT ?",
            (f"%{PRICE_ECHO_SUSPECT_PREFIX}%", limit)).fetchall()
        return {"key": key, "rows": [dict(r) for r in rows],
                "sorted_by": f"含 {PRICE_ECHO_SUSPECT_PREFIX} 的排前"}
    return {"key": key, "rows": [], "note": "该板块无明细下钻"}
