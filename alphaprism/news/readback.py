# -*- coding: utf-8 -*-
"""只读回放(§4⑥):读库重建最近一轮盘前视图 —— 零 LLM,毫秒级。

动机(实测):`GET /api/morning` 每次都重跑全流水线(几十分钟级),而结果其实
**已经全部落库**(`news_run` / `news_event` / `news_label` / `pre_state`)。
用户面对的是"要么等几十分钟,要么什么都看不到"。这里用**同样的确定性规则**
(`workflow.compose_lamp`)从落库事实重建载荷 —— 不花一次模型调用。

**与在线路径的差别只有一处**:事件簇来自 `news_event`(该轮的落库事实),
不是重新归并;灯色与标的行按**现行规则**从这些事实重新合成 —— 规则未变时,
与该轮当时算出的灯完全一致(幂等);规则演进后,旧一轮按现行口径展示。

**时效必须显式区分**(§八:不能让用户把昨天的灯当成今天的):
载荷带 `run_at`(完成时刻)、`expected_trade_date`(按当前时刻解析的窗口
收口日)与 `current`(两者相等 = 今日已分析;不等则前端标注"尚未分析今日")。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime

from ..db import connect
from . import store as ns
from .workflow import (admit_to_list, classify_uncovered, compose_lamp,
                       EVENT_TYPE_SHORT, Event, LAMP_GRAY, per_symbol_lamp,
                       sort_for_list)

logger = logging.getLogger(__name__)


def _as_json_list(raw) -> list:
    """JSON 列 → list(容错;展示层不因一条脏数据挂掉,与 pipeline 同口径)。"""
    if isinstance(raw, list):
        return raw
    if not raw:
        return []
    try:
        got = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return got if isinstance(got, list) else []


def _as_json_obj(raw) -> dict:
    """`news_label.pool_impact`(JSON **对象**)→ dict(与 pipeline 同口径)。"""
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        got = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def expected_trade_date(now: datetime | None = None) -> str:
    """按**当前时刻**解析的窗口收口日(与采集同源:`resolve_window`)。"""
    from .collect import resolve_window

    _since, until = resolve_window(now)
    return until.strftime("%Y-%m-%d")


def _event_payload(e: Event, rows: dict[int, dict]) -> dict:
    """事件簇的展示形状 —— 与 `pipeline._payload` 一致(代表消息 + 折叠区)。"""
    rid = e.representative_id
    row = rows.get(rid) or {}
    payload = {
        "event_key": e.key_text, "actor_id": e.actor_id, "direction": e.direction,
        "event_type": e.event_type, "event_type_cn": EVENT_TYPE_SHORT.get(e.event_type),
        "severity": e.severity, "polarity": e.polarity, "scope": e.scope,
        "event_label": e.event_label, "member_ids": list(e.member_ids),
        "representative_id": rid, "n_messages": e.n_members,
        "status": e.status, "inconsistent": list(e.inconsistent),
        "pool_impact": dict(e.pool_impact),
        "text": row.get("text") or "", "time": row.get("ts") or "",
        "source": row.get("source") or "", "cross": row.get("cross") or 1,
        "uncertain_fields": _as_json_list(row.get("uncertain_fields")),
        "reasoning": str(row.get("reasoning") or ""),
        # ★ L2 的重要性打分(展示字段;未打分 → None,精选回落确定性分)
        "importance": row.get("importance"),
        "importance_reason": str(row.get("importance_reason") or ""),
        # ★ 主体显示用中文写法:别名匹配名 → L1 原文兜底(unknown 行也有名字)
        "actor_name": str(row.get("actor_name") or row.get("actor") or ""),
    }
    # ★ L1 侧 event_label 为空时取库里那份(L2 增强的结果,否则界面上看不到)
    payload["event_label_cn"] = (payload["event_label"] or row.get("event_label")
                                 or payload["event_type_cn"])
    members = []
    for mid in e.member_ids:
        if mid == rid:
            continue
        m = rows.get(mid) or {}
        members.append({"id": mid, "text": m.get("text") or "",
                        "time": m.get("ts") or "", "source": m.get("source") or "",
                        "uncertain_fields": _as_json_list(m.get("uncertain_fields")),
                        "reasoning": str(m.get("reasoning") or "")})
    payload["other_messages"] = members
    payload["n_other"] = len(members)
    return payload


def load_last_morning_view(cfg=None, conn=None, *,
                           now: datetime | None = None) -> dict | None:
    """读库重建**最近一轮**盘前视图。返回 `None` = 库里还没有任何一轮。

    原文按 `message_id` 取(复用行在 `news_label` 里仍挂旧 `run_id`,
    按 `run_id` 查会漏 —— 与 `pipeline._payload` 同一条纪律)。
    """
    own_conn = conn is None
    conn = conn or connect()
    try:
        run = ns.fetch_run(conn)
        if run is None:
            return None
        trade_date = str(run["trade_date"] or "")
        ev_rows = ns.fetch_events(conn, run["run_id"])

        # ---- 原文与展示字段按 message_id 取 -------------------------------
        want: set[int] = set()
        members_map: dict[int, list[int]] = {}
        for r in ev_rows:
            rid = int(r["representative_id"])
            members = [int(m) for m in _as_json_list(r["member_ids"])]
            members_map[rid] = members
            want.add(rid)
            want |= set(members)
        rows = ns.label_rows_by_ids(conn, want)

        # ---- 重建 Event(灯合成/列表准入所需判定字段,全部来自落库事实)----
        events: list[Event] = []
        for r in ev_rows:
            rid = int(r["representative_id"])
            inc: set[str] = set()
            pi: dict[str, set] = {"industries": set(), "symbols": set()}
            for mid in members_map[rid]:
                lrow = rows.get(mid) or {}
                inc |= set(_as_json_list(lrow.get("inconsistent")))
                lpi = _as_json_obj(lrow.get("pool_impact"))
                pi["industries"] |= set(lpi.get("industries") or [])
                pi["symbols"] |= set(lpi.get("symbols") or [])
            events.append(Event(
                actor_id=str(r["actor_id"] or ""), direction=str(r["direction"] or ""),
                event_type=str(r["event_type"] or ""),
                severity=str(r["severity"] or ""), polarity=str(r["polarity"] or ""),
                scope=str(r["scope"] or ""), member_ids=members_map[rid],
                representative_id=rid,
                event_label=str((rows.get(rid) or {}).get("event_label") or ""),
                status=str(r["status"] or "merged"),
                inconsistent=sorted(inc),
                pool_impact={"industries": sorted(pi["industries"]),
                             "symbols": sorted(pi["symbols"])}))
        # 灯准入按**现行规则**从落库事实重算 —— 与在线路径同一条规则(admit_to_lamp)。
        # ⚠️ 不用 `news_event.admit_lamp` 作判据:该列在 2026-09-29 之前**恒为 0**
        #   (event_brief 不含 admit_lamp 的历史缺陷,本日已修)——历史行的审计值
        #   是死的;今后写入的行,重算结果与落库值一致(用例钉住)。
        from .workflow import admit_to_lamp
        for ev in events:
            ev.admit_lamp = admit_to_lamp(ev)

        # ---- 灯:该轮事实 × 现行合成规则(零 LLM)--------------------------
        # 灰灯原因里的"限流/额度"归因 compose_lamp 复现不了 → 从 `degrade_reason`
        # 列回补(只追加,不改灯色 —— 归因是解释,不是判定)。
        from .contract import PoolView
        pool = ns.load_pool_view(conn)
        lamp = compose_lamp(
            events, degraded=bool(run["degraded"]),
            coverage=float(run["coverage"] or 0.0),
            data_unavailable=bool(run["data_unavailable"]),
            fallback_used=bool(run["fallback_used"]))
        if lamp["level"] != LAMP_GRAY:
            lamp["per_symbol"] = per_symbol_lamp(pool, events)
        stored_reasons = [s for s in str(run["degrade_reason"] or "").split(";") if s]
        for s in stored_reasons:
            if s not in (lamp.get("reasons") or []):
                lamp["reasons"] = list(lamp.get("reasons") or []) + [s]
        lamp["uncovered_reason_text"] = classify_uncovered(
            {"uncovered_reason": run["uncovered_reason"] or ""})

        cov_total = int(run["dedup_count"] or 0)
        uncovered = [int(i) for i in _as_json_list(run["uncovered_ids"])]
        coverage = {"ratio": float(run["coverage"] or 0.0),
                    "processed_count": max(0, cov_total - len(uncovered)),
                    "total": cov_total, "uncovered_ids": uncovered,
                    "uncovered_reason": run["uncovered_reason"] or "",
                    "reasons_all": [], "false_positive_batches": [],
                    "never_batched_ids": []}

        out_events = sort_for_list([_event_payload(e, rows) for e in events
                                    if admit_to_list(e)])
        # ---- 精选(§5.3):与在线路径同一份确定性规则;未打分回落确定性分 ----
        picks: dict = {}
        try:
            from .curate import build_picks
            picks = build_picks(out_events, pool)
        except Exception:                                 # noqa: BLE001
            logger.warning("列表精选失败(退回全量列表)", exc_info=True)
        since, until = str(run["window_start"] or ""), str(run["window_end"] or "")
        hours = 0.0
        try:
            t0 = datetime.strptime(since.replace("T", " "), "%Y-%m-%d %H:%M")
            t1 = datetime.strptime(until.replace("T", " "), "%Y-%m-%d %H:%M")
            hours = round((t1 - t0).total_seconds() / 3600, 2)
        except (TypeError, ValueError):
            pass
        window = {"since": since, "until": until, "hours": hours,
                  "trade_date": trade_date,
                  "max_hours": run["max_hours"] or 0,
                  "understood_hours": run["understood_hours"],
                  "understood_count": run["understood_count"],
                  "dropped_messages": run["dropped_messages"] or 0}

        report = {k: run[k] for k in (
            "run_id", "started_at", "finished_at", "raw_count", "dedup_count",
            "batches_total", "batches_done", "calls_total", "steps_used",
            "max_steps_hit", "reused_count", "reused_batches", "pipeline_mode",
            "l1_repairs", "l2_targets", "l2_updated", "l2_calls", "l2_degraded",
            "l1_model", "l1_preflight")}
        expected = expected_trade_date(now)
        return {
            "date": trade_date,
            "run_id": run["run_id"],
            "lamp": lamp,
            "events": out_events,
            "picks": picks,
            "coverage": coverage,
            "window": window,
            "news_health": None,
            "stats": {"items": cov_total, "events": len(events),
                      "lamp_hits": int(lamp.get("hits_n") or 0)},
            "report": report,
            "trace_path": "",
            "data_unavailable": bool(run["data_unavailable"]),
            "fallback_used": bool(run["fallback_used"]),
            "fallback_items": [],
            "merge_log": [],
            "cached": True,
            "run_at": str(run["finished_at"] or run["started_at"] or ""),
            "expected_trade_date": expected,
            "current": trade_date == expected,
        }
    finally:
        if own_conn:
            conn.close()
