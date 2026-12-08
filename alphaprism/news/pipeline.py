# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""P3 编排:采集 → Agent 理解 → Workflow 判定 → 输出。**唯一 LLM 面在 agent.py。**

    collect.collect_window()   抓 [上一交易日 15:00, 当日 09:15] 全部消息
      ↓
    agent.run_agent()          全部消息进 Agent(只做理解)
      ↓
    workflow.run_workflow()    确定性判定(自洽性/合并/准入/灯/覆盖率)
      ↓
    store.*                    落库
      ↓
    返回 {lamp, events, list, coverage, run_id, ...}

**三条硬边界**:
  ① 筛选**不在** LLM 里 —— 全部消息进 Agent,取舍在 Workflow(§九 旧问题 1);
  ② `all_ids` 用**采集到的输入集**,不是 Agent 自述的 `processed_ids`
     (A.8.2:校验的触发条件不能是被校验对象的输出);
  ③ **不知道就说不知道** —— 数据不可用 / Agent 降级 / 覆盖不足 → 灰灯(§八)。
"""
from __future__ import annotations

import json
import logging

from . import store
from .agent import run_agent
from .collect import collect_window
from .contract import PoolView
from .l1 import run_l1
from .l2 import l2_enabled, l2_max_targets, run_l2, select_targets
from .normalize import effective_alias_table
from .trace import NewsTrace
from .workflow import run_workflow, sort_for_list

logger = logging.getLogger(__name__)

#: `news.agent.pipeline_mode` 的合法值。
_PIPELINE_MODES = ("agent", "l1")


def pipeline_mode(cfg) -> str:
    """理解层走哪条:`l1`(受约束固定流水线)/ `agent`(自主 Agent)。

    **默认 `agent` 是刻意的**:新模式必须能与旧模式 A/B,而不是"写完就换"。
    切到 `l1` 要一次实测验收(覆盖率 / 枚举合法率 / 灯色对比 / 墙钟),
    这些读数没有拿到之前,`l1` 只是"能跑",不是"更好"。
    未知值**不静默**:告警后回落 `agent`。
    """
    from .agent import agent_cfg
    m = str(agent_cfg(cfg).get("pipeline_mode") or "agent").strip().lower()
    if m not in _PIPELINE_MODES:
        logger.warning("未知 news.agent.pipeline_mode=%r(合法:%s)→ 回落 agent",
                       m, "/".join(_PIPELINE_MODES))
        return "agent"
    return m


def _clip_understanding_window(cfg, raw: list[dict]) -> tuple[list[dict], dict]:
    """理解窗上界(§4④):`max_hours` / `max_messages`,超出按**时间倒序**截取。

    | 键 | 语义 | 依据 |
    |---|---|---|
    | `news.agent.max_hours` | 只理解**最近** N 小时 | 理解窗有上界;采集窗保持诚实不裁剪 |
    | `news.agent.max_messages` | 理解条数硬上限 | 成本上限,防长假窗口一次 run 吃 5,596 条 |

    - 超界时丢掉的是**最旧的**(§4.3:处理顺序按时间倒序,丢最旧,保最贴近开盘的);
    - 时间解析不了的条目视为"最旧"(超预算时先丢);
    - 截掉的条数**如实记账**进 `window`(`dropped_messages`),并落 `news_run`
      —— 否则"这轮为什么只理解了 36h"下周复盘时无从判断。
    """
    from .agent import agent_cfg

    a = agent_cfg(cfg)
    max_hours = float(a.get("max_hours", 0) or 0)
    max_msgs = int(a.get("max_messages", 0) or 0)
    if not max_hours and not max_msgs:
        return raw, {}
    from datetime import datetime, timedelta

    def _t(it: dict):
        try:
            return datetime.strptime(str(it.get("time") or ""), "%Y-%m-%dT%H:%M")
        except (TypeError, ValueError):
            return None

    ok = sorted(((it, _t(it)) for it in raw if _t(it) is not None),
                key=lambda p: (p[1], int(p[0].get("id") or 0)), reverse=True)
    bad = [it for it in raw if _t(it) is None]          # 无有效时间 → 视为最旧
    kept = ok + [(it, None) for it in bad]
    if max_hours:                                        # 先按小时截(理解窗)
        newest = kept[0][1] if kept and kept[0][1] is not None else None
        if newest is not None:
            floor = newest - timedelta(hours=max_hours)
            kept = [p for p in kept if p[1] is None or p[1] >= floor]
    if max_msgs:                                         # 再按条数截(成本上限)
        kept = kept[:max_msgs]
    out = [it for it, _ in kept]
    dropped = len(raw) - len(out)
    if not dropped:
        return raw, {}
    times = [p[1] for p in kept if p[1] is not None]
    info = {
        "max_hours": max_hours or 0,
        "understood_count": len(out),
        "dropped_messages": dropped,
    }
    if times:
        info["understood_hours"] = round((max(times) - min(times)).total_seconds() / 3600, 2)
        info["clip_since"] = min(times).strftime("%Y-%m-%dT%H:%M")
    logger.warning("理解窗截断:保留最近 %d 条,截掉 %d 条(最旧的)%s",
                   len(out), dropped, f",上界 {max_hours}h" if max_hours else "")
    return out, info


def _rule_fallback(raw: list[dict], keywords: dict) -> tuple[list[dict], bool]:
    """兜底路径(Agent 挂了):`KEYWORD_LIB` + 关键词命中 → **疑似极性/程度**。

    产出**只用于列表展示**,并且**灯走灰**(`fallback_used=True`)——
    兜底词表的定位由此明确:**它只做 Agent 失败时的兜底,不再试图穷举所有利空词**(§2.5)。
    """
    from ..planner.prestate import match_text

    all_kws = sorted({k for ks in (keywords or {}).values() for k in ks})
    out: list[dict] = []
    for it in raw:
        text = str(it.get("text") or "")
        hits = [h for h in match_text(text) if h["polarity"] == "利空"]
        hit_kws = [k for k in all_kws if k in text]
        if not hits and not hit_kws:
            continue
        out.append({
            "id": it.get("id"), "time": it.get("time"), "source": it.get("source"),
            "text": text, "cross": it.get("cross", 1),
            "polarity": "bearish" if hits else "neutral",
            "severity": max((h["severity"] for h in hits), default=None),
            "categories": sorted({h["category"] for h in hits}),
            "keywords": hit_kws,
        })
    return out, bool(out)


def run_morning_pipeline(cfg=None, *, conn=None, now=None,
                         agent_runner=None, trace_base_dir=None,
                         collect_fn=None, chat_fn=None) -> dict:
    """跑一轮完整盘前流水线。返回新形态的视图载荷。

    `agent_runner` / `collect_fn` / `chat_fn` 可注入 → **离线可测**(测试不联网、不花 token)。
    `conn` 给出时由调用方负责关闭。

    ⚠️ `chat_fn` **只对 `pipeline_mode: l1` 生效**(它是 L1/L2 的 LLM 出口);
    `agent` 模式下请用 `agent_runner`(两者的注入点不同:Agent 的出口在 `agent.py`,
    L1 的出口是 `run_l1(chat_fn=...)`)。
    """
    from ..config import Config
    from ..db import connect, init_db

    cfg = cfg or Config()
    own_conn = conn is None
    conn = conn or connect()
    try:
        init_db(conn)
        run_id = _new_run_id(now)

        # ---- ① 采集:完整隔夜窗 -------------------------------------------
        collected = (collect_fn or collect_window)(cfg, conn, now=now)
        raw_all = list(collected.get("raw") or [])
        health = dict(collected.get("health") or {})
        window = dict(collected.get("window") or {})
        trade_date = str(window.get("trade_date") or "")
        data_unavailable = bool(health.get("all_failed")) or bool(health.get("stale"))

        # ---- ①b 理解窗上界(§4④):采集诚实不裁,理解有界按时间倒序截取 --------
        # 截掉的条数记进 window → 落 news_run("本次理解 X/Y h"的账)。
        raw, _clip = _clip_understanding_window(cfg, raw_all)
        if _clip:
            window.update(_clip)

        # ⚠️ `collect_window` **已经**落库并把 `news_raw.id` 回填进 raw 条目 ——
        # 那是"同一消息跨 run 拿到同一个 id"的保证,覆盖率比对才有意义。
        # 这里只在**自定义 collect_fn 没落库**时补一次(否则 id 对不上,标签挂不到原文)。
        if any(not isinstance(it.get("id"), int) or isinstance(it.get("id"), bool)
               for it in raw):
            logger.warning("采集未回填 news_raw.id → 由 pipeline 补落库(覆盖率凭据需真实 id)")
            store.persist_raw(conn, run_id, trade_date, raw)

        # ---- ② 自选池(对池封闭的唯一来源)-------------------------------
        pool = store.load_pool_view(conn)

        # ---- ③ 理解(唯一 LLM 面)----------------------------------------
        # `l1` = 受约束的固定流水线(全量消息,一批一次调用);`agent` = 自主 Agent。
        # 两条路的 `run` **形状完全一致**(`L1Run` 对齐 `AgentRun`),故 ④ 之后无感。
        mode = pipeline_mode(cfg)
        # ★ 失败归因的**基线**:`provider_health()` 是进程级累计表,只有先拿一份
        #   **原始快照**再做差,才能把"灯为什么灰"归因到**这一轮** —— 否则上一轮
        #   的失败会污染这一轮的解释(实测:额度耗尽时库里只剩 coverage 下降,
        #   分不清"模型没额度"还是"消息有问题")。
        #   ⚠️ 注入 `chat_fn` 的离线测试不会产生任何 `llm.chat` 调用,
        #   此时基线取 None → 归因整段跳过(不掺假基线)。
        from ..llm import failure_summary as _fail_summary
        from ..llm import provider_health as _provider_health

        _ph_baseline = None if chat_fn is not None else _provider_health()
        trace = None
        if agent_runner is not None:
            run = agent_runner(raw, pool, cfg, conn)
            run_id = run.report["run_id"]
        else:
            trace = NewsTrace(run_id, base_dir=trace_base_dir)
            # ★ **增量复用**:已在 `news_label` 里且未降级(degraded=0)的消息,
            # 本轮直接复用标签、不再送模型。实测:同一窗口重跑会把 1346 条
            # 重新理解一遍(141 min),周一早上再跑还是 141 min,重复 90%+。
            # 取 `degraded=0` 是刻意的 —— 降级标签是上次失败的产物,复用等于固化失败。
            known = _reuse_safe(conn, raw)
            # ★ **按波增量落库**(2026-09-25 实测驱动)。
            #
            # 此前落库**只在整轮结束后做一次**(见下方 step ⑤),于是 4 次 run
            # ——含一次 54/54 跑满 141 min 的——在**全库 32 张表里 0 行**。
            # 根因不是落库逻辑坏了(副本实验证明 `persist_labels` 能写 1177 行),
            # 而是进程在 commit 之前就没了(`.bat` 关窗口即杀进程)。
            #
            # 现在每跑完一波就把这一波的标签落库:中断也只丢"正在跑的那一波"。
            # 终局仍会再写一次(带 `overwrite_own_run=True`)以修正 `inconsistent`
            # —— 它必须等 `merge_events` 对整个事件簇求并集后才知道。
            _alias = effective_alias_table(cfg, pool)
            _wave_texts = {int(it["id"]): str(it.get("text") or "")
                           for it in raw if isinstance(it.get("id"), int)}

            def _persist_wave(done: list) -> None:
                """一波跑完 → 立刻落库(**仅主线程调用**,worker 不碰 `conn`)。"""
                from .normalize import normalize_batch as _nb
                from .workflow import check_self_consistency as _csc

                items = [it for br in done for it in br.items]
                amap = _nb(items, _alias)
                # 增量阶段 `inconsistent` 只能按**单条**算(事件簇尚未归并完);
                # 终局会用簇的并集覆盖本 run 的行 → 这里不是"错的",是不完整的。
                inc = {it.id: _csc(it, _wave_texts.get(it.id, "")) for it in items}
                inc = {k: v for k, v in inc.items() if v}
                store.persist_labels(conn, run_id, trade_date, done, amap, inc)

            _cross = _sector_perf_safe(conn, pool)
            if mode == "l1":
                run = run_l1(raw, pool, run_id=run_id, cfg=cfg, trace=trace,
                             chat_fn=chat_fn, cross_ref=_cross, reuse=known,
                             on_wave=_persist_wave)
            else:
                run = run_agent(raw, pool, run_id=run_id, cfg=cfg, conn=conn,
                                trace=trace, cross_ref=_cross, reuse=known,
                                on_wave=_persist_wave)

        # ---- ④ 判定(零 LLM)--------------------------------------------
        texts = {int(it["id"]): str(it.get("text") or "")
                 for it in raw if isinstance(it.get("id"), int)}
        wf = run_workflow(run.batches, pool, texts,
                          effective_alias_table(cfg, pool), set(texts),
                          data_unavailable=data_unavailable)

        # ---- ④b 兜底:Agent 全废时用关键词表给"疑似极性/程度" --------------
        fallback_used = False
        fallback_items: list[dict] = []
        if not wf["events"]:
            kws = cfg.get("news", "keywords", default={}) or {}
            fallback_items, fallback_used = _rule_fallback(raw, kws)
            if fallback_used:
                # ★ 兜底一旦触发 → **灯走灰**(不假装"没风险")
                wf = run_workflow(run.batches, pool, texts,
                                  effective_alias_table(cfg, pool), set(texts),
                                  data_unavailable=data_unavailable,
                                  fallback_used=True)

        # ★ **"灯为什么灰"必须可读**:上面灰灯只有粗糙的归因("分析降级"/"覆盖率不足"),
        #   **分不清"模型没额度"还是"消息有问题"**。
        #   实测:钉死模型的日额度耗尽后,连 1 条消息的调用都 429,而当下库里只剩
        #   `coverage` 下降一个数 —— 没人能回头判断这轮是不是白跑。
        #   这里把 LLM 层的失败种类搬进 `lamp.reasons` → 沿 `pre_state.degrade_reason`
        #   与载荷一起出库。⚠️ **只追加,不改灯色**:归因是解释,不是判定。
        if wf["lamp"].get("level") == "gray" and _ph_baseline is not None:
            _causes = _fail_summary(_ph_baseline)
            if _causes:
                wf["lamp"]["reasons"] = (list(wf["lamp"].get("reasons") or [])
                                         + _causes)

        # ---- ④c L2 增量增强(**在灯之后**,故失败不可能影响灯色)----------
        # 只补 `entities`/`event_label`/`reasoning` 三个展示字段,对象是事件簇代表。
        # ⚠️ **规模是实测出来的**:一次全窗 run 的目标是 **727 条**(不是设计时估的 152
        #    —— `select_targets` 取的是 §3.4 **列表**准入,比 §3.3 灯准入宽得多)。
        #    727 / 每批 30 = 25 次调用;**串行要 17.5 min,比 L1 本身(11.6 min)还贵**,
        #    所以 `run_l2` 现在默认并发 2(见 `l2.DEFAULT_L2_CONCURRENCY`)。
        # ⚠️ **不回写 `actor_id`**:灯用的是上面 `wf["actor_map"]`,那是 L1 产出算的;
        #    L2 补细 `entities` 会让归一化结果变化(实测 `US`→`US_STATE`),
        #    所以持久化那一份**必须**沿用 `wf["actor_map"]`(见 ⑤)。
        # ⚠️ 条件里的 `agent_runner is None` **不是防御性写法,是正确性**(2026-09-28):
        #   `mode` 来自**配置**,而理解层可能被 `agent_runner` **注入替换**。
        #   两者会不一致(测试注入假 runner、或调用方嵌入自己的 runner),
        #   此时 L1 **根本没有跑**,L2 就没有"要增强的 L1 产出"可谈 ——
        #   更糟的是它会去打真网络,把注入的标签覆盖掉(实测让 4 个用例集体变红)。
        #   判据应当是"**理解层这一轮是不是 L1 跑的**",不是"配置里写的是什么"。
        if mode == "l1" and agent_runner is None:
            try:
                _items_by_id = {it.id: it for br in run.batches for it in br.items}
                _targets = select_targets(wf["list_events"], _items_by_id)
                # ★ L2 目标上限(§4⑥ 的"理解窗有界"同思路用到展示层):
                #   超限按**时间倒序**截取(id 大 = 消息新),截掉多少记 `l2_dropped`。
                #   展示层不设上界时,长假窗实测 661 条 → 23 次调用 ≈ 10.8 min。
                _cap = l2_max_targets(cfg)
                if _cap and len(_targets) > _cap:
                    _dropped_n = len(_targets) - _cap
                    _targets = sorted(_targets, reverse=True)[:_cap]
                    run.report["l2_dropped"] = _dropped_n
                    logger.warning("L2 目标超上限:保留最近 %d 条,截掉 %d 条(只影响展示细节,"
                                   "不影响灯与判定)", _cap, _dropped_n)
                if l2_enabled(cfg):
                    # ★ **两层同源**:把本轮 L1 选中的模型交给 L2 锁定(一层一模型,
                    #   且"这行的 entities 是谁标的"只有一个答案)。L1 的 `l1_model`
                    #   形如 `provider/model`,模型名里可能带 `/`(如 `Qwen/Qwen3.5-27B`),
                    #   所以按**第一个** `/` 切。
                    _lm = str(run.report.get("l1_model") or "")
                    _pin = ((_lm.split("/", 1)[0], _lm.split("/", 1)[1])
                            if "/" in _lm else None)
                    run.report.update(
                        run_l2(raw, pool, _items_by_id, _targets, cfg=cfg,
                               chat_fn=chat_fn, model=_pin).to_report())
                    # ★ L2 增强**落库**(2026-10-01):主 upsert 的 WHERE 会挡住
                    #   **复用行**(它们的 run_id 是上一轮的)→ 必须走展示列的
                    #   独立 UPDATE;否则读库路径(§4⑥ 默认视图)看不见 L2 成果。
                    store.persist_l2_enrichment(
                        conn, run_id,
                        [_items_by_id[i] for i in _targets if i in _items_by_id])
                else:
                    # ★ 关掉 L2 也要**留读数**:`targets>0 且 calls==0 且 未降级`
                    #   读作"这一轮刻意没开 L2",而不是"本来就没有目标"。
                    #   (真跑挂了会是 `calls==0 且 degraded=True` —— 两者可区分。)
                    run.report.update({"l2_targets": len(_targets), "l2_updated": 0,
                                       "l2_calls": 0, "l2_rejected": 0,
                                       "l2_degraded": False, "l2_error": ""})
            except Exception as exc:                          # noqa: BLE001
                # `run_l2` 自身已"绝不抛";这里是**双保险** —— 增强层再怎么写错,
                # 也不能把已经算完的灯拖下水(§8.8)。
                logger.warning("L2 增强层异常(不影响灯): %s", str(exc)[:160],
                               exc_info=True)
                run.report.update({"l2_degraded": True, "l2_error": str(exc)[:160]})

        # ---- ⑤ 落库 -----------------------------------------------------
        from .normalize import normalize_batch
        items = [it for br in run.batches for it in br.items]
        # ★ **复用 Workflow 算出的 `actor_map`**(2026-09-27)。
        #   这里原本会**再归一一次**;而 L2 增强(补 `entities`)可能让同一个
        #   `LabelItem` 归一出**不同的** `actor_id`(L1 粗:`美国` / L2 细:`美国国务院`)
        #   → **灯里的 actor 与库里的 actor_id 对不上**。
        #   复用后"灯用的"与"存的"在构造上就是同一个;`actor_map` 缺席
        #   (如注入 `agent_runner` 的测试)才退回重算。
        actor_map = wf.get("actor_map")
        if not actor_map:
            logger.warning("workflow 未返回 actor_map → 落库前重算归一化"
                           "(此时若已跑过 L2,库里的 actor_id 可能与灯不一致)")
            actor_map = normalize_batch(items, effective_alias_table(cfg, pool))
        inconsistent = {e["representative_id"]: e["inconsistent"]
                        for e in wf["events"] if e.get("inconsistent")}
        # ⚠️ `overwrite_own_run=True`:把增量阶段写的行修正到**终值**
        # (`inconsistent` 的簇并集、全量 actor_map)。**上一轮的行仍不动**
        # —— 复用不重写历史的语义不变。
        store.persist_labels(conn, run_id, trade_date, run.batches, actor_map,
                             inconsistent, overwrite_own_run=True)
        store.persist_events(conn, run_id, trade_date, wf["events"])
        store.persist_run(conn, run.report, trade_date=trade_date, window=window,
                          coverage=wf["coverage"], lamp=wf["lamp"],
                          data_unavailable=data_unavailable,
                          fallback_used=fallback_used)
        store.persist_pre_state(conn, trade_date, wf["lamp"], run_id, wf["coverage"])

        # ---- ⑥ 验证(懒跑到期项;失败不阻断视图)------------------------
        _verify_safe(conn, run_id)

        return _payload(cfg, conn, run, wf, window, health, trade_date,
                        data_unavailable, fallback_used, fallback_items,
                        trace_path=str(trace.path) if trace is not None else "",
                        pool=pool)
    finally:
        if own_conn:
            conn.close()


def _as_json_obj(raw) -> dict:
    """`news_label` 的 `pool_impact` 列(JSON **对象**)→ dict。

    ⚠️ 不能复用 `_as_json_list`:它强制返回 list,而 `pool_impact` 存的是
    `{"industries":[...],"symbols":[...]}` 对象 —— 用错会得到 `{}`(静默丢字段)。
    """
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        got = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def _reuse_safe(conn, raw: list[dict]) -> dict:
    """库里的已标注标签 → `{message_id: LabelItem}`(供 Agent 增量复用)。

    ⚠️ **逐条容错**:库里的行是上一轮写的,可能因枚举演进/手工改动而**过不了
    今天的契约校验**。一条坏行**只丢它自己**(那条会重新送模型),绝不抛出
    —— 否则一行脏数据就能让整轮盘前挂掉。
    """
    from .agent import label_from_dict
    from .store import fetch_labels_by_ids

    ids = [it["id"] for it in raw if isinstance(it.get("id"), int)]
    if not ids:
        return {}
    out: dict = {}
    dropped = 0
    for mid, row in fetch_labels_by_ids(conn, ids).items():
        try:
            # 走 `label_from_dict`(而不是直接构造 LabelItem)以便复用**同一套**
            # 枚举校验;`pool=None` 是刻意的:对池封闭在**上一轮**已校验过,
            # 这里再校验会因为"池变了"而丢掉大量本来可用的标签。
            item = label_from_dict({
                "id": mid,
                "scope": row.get("scope"),
                "polarity": row.get("polarity"),
                "severity": row.get("severity"),
                "event_type": row.get("event_type"),
                # ★ **必须带上 L1 的原始 `actor`**(2026-09-28 修):判定层的输入
                #   (`actor` → 归一化 → `actor_id` → 事件键 / 池内锚定)要在复用轮
                #   原样复活。不带它时 L1 的 actor 无处可寻(L1 不发 `entities`),
                #   整批 `actor_id` 退化成 `unknown` → **同一批消息"全新跑"与
                #   "全复用跑"的灯不一样**(实测:`l2_targets` 727 → 882)。
                "actor": row.get("actor") or "",
                "entities": _as_json_list(row.get("entities")),
                "transmission": _as_json_list(row.get("transmission")),
                "pool_impact": _as_json_obj(row.get("pool_impact")),
                "event_label": row.get("event_label") or "",
                "uncertain_fields": _as_json_list(row.get("uncertain_fields")),
                "secondary_events": row.get("secondary_events") or None,
                "reasoning": row.get("reasoning") or "",
            })
        except Exception:                                # noqa: BLE001  坏行只丢自己
            dropped += 1
            continue
        out[mid] = item
    if dropped:
        logger.warning("复用标签丢弃 %d 条(过不了当前契约校验,将重新送模型)", dropped)
    if out:
        logger.info("增量复用命中 %d/%d 条(不再送模型)", len(out), len(ids))
    return out


def _new_run_id(now=None) -> str:
    import secrets
    from datetime import datetime
    t = now or datetime.now()
    if not isinstance(t, datetime):
        t = datetime.now()
    return f"{t:%Y%m%d-%H%M}-{secrets.token_hex(2)}"


def _sector_perf_safe(conn, pool: PoolView) -> dict:
    """跟踪板块最近交易日涨跌(交叉验证参考)。取不到就空 —— 不阻断。"""
    try:
        from ..morning import _sector_perf

        label2syms: dict[str, list[str]] = {}
        for s in pool.symbols:
            for code in (s.get("sectors") or []):
                label2syms.setdefault(str(code), []).append(str(s.get("symbol")))
        return _sector_perf(conn, label2syms) or {}
    except Exception as exc:                             # noqa: BLE001
        logger.info("板块涨跌参考取不到(不阻断): %s", exc)
        return {}


def _verify_safe(conn, run_id: str | None = None) -> None:
    """到期验证(幂等)+ critique 效果回填。失败不阻断盘前视图。

    顺序(§4.1):**解析标的 → N 日验证 → 回填 critique verdict** ——
    `backfill_critique_verdict()` 与 `verify_pending()` **同一入口**触发,
    N 日验证完成后立即回填(否则 `verdict` 会永远为 NULL)。
    """
    try:
        from .verify import backfill_critique_verdict, resolve_targets, verify_pending

        res = resolve_targets(conn, run_id=run_id)
        if res.get("unresolved"):
            logger.info("验证标的无法解析 %d 条(正常结果,进看板计数)", res["unresolved"])
        v = verify_pending(conn)
        if v.get("verified"):
            logger.info("新闻验证新增 %d 条", v["verified"])
        b = backfill_critique_verdict(conn)
        if b.get("filled"):
            logger.info("critique 效果回填 %d 条", b["filled"])
    except Exception as exc:                             # noqa: BLE001
        logger.warning("新闻验证失败(不阻断视图): %s", exc)


def _as_json_list(raw) -> list:
    """`news_label` 里的 JSON 列 → list。

    已是 list 的原样返回(测试常直接塞 list);字符串则解析;解析失败给空 list
    —— 展示层不该因一条脏数据整块挂掉。
    """
    if isinstance(raw, list):
        return raw
    if not raw:
        return []
    try:
        got = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return got if isinstance(got, list) else []


def _payload(cfg, conn, run, wf: dict, window: dict, health: dict,
             trade_date: str, data_unavailable: bool, fallback_used: bool,
             fallback_items: list[dict], trace_path: str, pool=None) -> dict:
    """组装前端载荷。**列表按事件簇聚合,只展示代表消息**(§3.4 / §5.3)。"""
    lamp = dict(wf["lamp"])
    # ⚠️ **按 message_id 取,不按 run_id 取**:复用的标签行在 `news_label` 里
    # 仍挂着**上一轮的 run_id**(upsert 的 `WHERE news_label.degraded = 1` 会挡住
    # 整行更新 —— 这是有意的幂等设计),按 run_id 查会漏掉它们
    # → 复用越多,列表里"有事件没原文"的空洞越多。
    # 取的 id 全部来自本轮事件簇,故按 id 查不会引入别的 run 的噪声。
    want = {e.get("representative_id") for e in wf["list_events"]}
    for e in wf["list_events"]:
        want |= set(e.get("member_ids") or [])
    rows = store.label_rows_by_ids(conn, {i for i in want if isinstance(i, int)})
    events = sort_for_list(wf["list_events"])
    for e in events:
        rid = e.get("representative_id")
        row = rows.get(rid) or {}
        e["text"] = row.get("text") or ""
        e["time"] = row.get("ts") or ""
        e["source"] = row.get("source") or ""
        e["cross"] = row.get("cross") or 1
        # ★ L2 增强的是 `news_label.event_label`,而 `wf` 里的 `event_label` 是
        #   **L1 时刻**的代表消息标签(那时 L2 还没跑)→ L1 侧为空时取库里那份,
        #   否则 L2 白跑:字段写进了库,界面上永远看不到。
        e["event_label_cn"] = (e.get("event_label") or row.get("event_label")
                               or e.get("event_type_cn"))
        # ★ §5.2「存疑标注」:`uncertain_fields` 字段级标注 + `reasoning` 悬浮。
        # 这两项在 `news_label` 里**早已持久化**(`store.persist_labels`),但此前
        # 没有任何看板或界面读取它们 —— 数据白存,用户看不到 Agent 的自述不确定,
        # 与「不知道就说不知道」的灰灯原则不一致(§3.2 判断存疑)。
        e["uncertain_fields"] = _as_json_list(row.get("uncertain_fields"))
        e["reasoning"] = str(row.get("reasoning") or "")
        # ★ L2 的重要性打分(展示字段):列表精选的排序依据;未打分 → None(回落确定性分)
        e["importance"] = row.get("importance")
        e["importance_reason"] = str(row.get("importance_reason") or "")
        # ★ 主体显示用**中文写法**:别名匹配名 → L1 原文兜底(unknown 行也有名字);
        #   ID(actor_id)退到悬浮提示。都空 = 该消息真没有可显示的主体。
        e["actor_name"] = str(row.get("actor_name") or row.get("actor") or "")
        # ⚠️ **不要**覆盖 `e["inconsistent"]`:它由 `workflow.event_brief` 给出,
        # 是**整个事件簇**的违规并集;代表消息那一行的只是子集,覆盖会丢信息。
        # 折叠区:同一事件簇的非代表消息(只展示,不参与判定)
        members = []
        for mid in (e.get("member_ids") or []):
            if mid == rid:
                continue
            m = rows.get(mid) or {}
            members.append({"id": mid, "text": m.get("text") or "",
                            "time": m.get("ts") or "", "source": m.get("source") or "",
                            "uncertain_fields": _as_json_list(m.get("uncertain_fields")),
                            "reasoning": str(m.get("reasoning") or "")})
        e["other_messages"] = members
        e["n_other"] = len(members)

    # ---- 精选(§5.3):宏观 top2-3 + 每只命中标的 top2-3;取舍是确定性规则 ----
    # LLM 只产分(L2 的 importance),选消息永远在这里做。
    picks = {}
    if pool is not None:
        try:
            from .curate import build_picks
            picks = build_picks(events, pool)
        except Exception:                                 # noqa: BLE001
            logger.warning("列表精选失败(不影响列表本身,退回全量)", exc_info=True)

    return {
        "date": trade_date,
        "run_id": run.report["run_id"],
        "lamp": lamp,
        "events": events,
        "picks": picks,
        "coverage": wf["coverage"],
        "window": window,
        "news_health": health,
        "stats": wf["stats"],
        "report": {k: v for k, v in run.report.items() if k != "stop_reasons"},
        "trace_path": trace_path,
        "data_unavailable": data_unavailable,
        "fallback_used": fallback_used,
        "fallback_items": fallback_items,
        "merge_log": wf["merge_log"],
    }
