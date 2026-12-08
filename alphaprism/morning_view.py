# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""盘前视图(盘前方案 v3.3):市场状态灯 + 隔夜重要消息。

不依赖外部计划文档:
- 板块上下文来自自选池 + 同花顺催化剂(缺 key / 网络失败时降级为空,见 morning._build_context);
- T1 定级走 planner.prestate.compose_state(纯消息,LLM 不参与判定);
- 剧本 / 纪律 / 大盘门控已随旧版计划层下线,本模块不再产出。

供 web /api/morning 调用。
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime

from .config import WATCHLIST_FILE, Config
from .db import connect, init_db
from .fetchers import news as news_mod
from .morning import (_build_context, _llm_important_news, _rule_important_news,
                      _sector_perf)
from .morning_verify import prior_prompt
from .planner.prestate import compose_state

logger = logging.getLogger(__name__)


def _load_watchlist() -> list[dict]:
    """自选池(状态灯标的行 + 证据 sector 归属的唯一数据源,不依赖持仓卡)。"""
    try:
        if WATCHLIST_FILE.exists():
            import yaml

            return list(yaml.safe_load(WATCHLIST_FILE.read_text(encoding="utf-8")) or [])
    except Exception as exc:  # noqa: BLE001
        logger.warning("自选池读取失败(状态灯标的行降级为空): %s", exc)
    return []


def build_morning_view(cfg: Config | None = None) -> dict:
    """盘前视图(**新链路**,盘前改造 v4):灯 + 事件簇列表 + 覆盖率 + 运行账单。

    链路:`news.pipeline.run_morning_pipeline` —— 采集完整隔夜窗 → 全部消息进 Agent
    (只做理解)→ Workflow 确定性判定(灯/合并/准入/覆盖率)→ 落库。

    与旧形态的三处根本差别:
      - 采集窗从 37 分钟 → **完整隔夜 18.25h**(§1.1);
      - 筛选从"LLM 挑 5–8 条" → **全部进 Agent,取舍在 Workflow**(§九);
      - **数据不可用/降级/覆盖不足 → 灰灯**(旧实现是 green「今日正常」,A.2)。

    回滚:改用 `build_morning_view_legacy()`(保留至 P3 上线后 5 个交易日,见 §七)。
    """
    from .news.pipeline import run_morning_pipeline

    return run_morning_pipeline(cfg)


def build_morning_view_legacy(cfg: Config | None = None) -> dict:
    """**旧链路**(盘前方案 v3.3):LLM 挑 5–8 条 + `KEYWORD_LIB` 判色。

    ⚠️ **回滚用,保留期 P3 上线后 5 个交易日**(§七):
    - 保留期结束由 **P6 收尾**删除;
    - 若 5 个交易日内新链路零故障,可提前删;
    - 若期间出现**数据源/调度类**故障(非逻辑 bug),延长 5 个交易日。

    不设废弃点的话 legacy 会永久留在代码库里 —— **回滚路径长期存在 = 长期维护两套代码**,
    这恰好违背"每批可独立回滚"的初衷(回滚能力是**过渡期保障**,不是常态)。
    """
    cfg = cfg or Config()
    conn = connect()
    try:
        init_db(conn)   # 确保 important_news / pre_state / catalyst_verification 等表存在(幂等)
        ctx = _build_context(cfg, conn)
        sectors = ctx["sectors"]
        news_health = ctx.get("news_health")
        feed = ctx.get("feed") or []
        kws = cfg.get("news", "keywords", default={}) or {}
        # 板块标签会重复(池内 3 只同属"半导体设备"),故用**列表值**映射,不塌缩成一对一。
        sector_names = sorted({s["sector"] for s in sectors if s.get("sector")})
        label2syms: dict[str, list[str]] = {}
        for s in sectors:
            if s.get("sector"):
                label2syms.setdefault(s["sector"], []).append(s["symbol"])

        # ① 隔夜重要消息:坏数据(全失败/陈旧)不进列表,前端显示诚实空态
        if news_health and (news_health.get("all_failed") or news_health.get("stale")):
            important = {"summary": "", "items": []}
        else:
            sector_hits = news_mod.filter_by_keywords(feed, kws)
            important = _llm_important_news(
                feed, sector_hits, sector_names, cfg, prior=prior_prompt(conn),
                sector_perf=_sector_perf(conn, label2syms))
            if not important.get("items"):
                # AI 筛选失败(超时/限流/输出不合法)→ 降级两档:关键词命中 → 原始快讯
                important = _rule_important_news(sector_hits, sector_names, feed=feed)

        watchlist = _load_watchlist()
        _persist_important_news(conn, important, label2syms)
        _run_verification(conn)

        # ② 市场状态灯 T1(纯消息定级 + 组合/标的小灯)
        state = compose_state(important.get("items") or [], watchlist)
        for it, tag in zip(important.get("items") or [], state.get("tags") or []):
            it["pm_tag"] = tag          # 每条消息的词库命中标签(证据列表标注)
        state.pop("tags", None)
        _persist_pre_state(conn, state)

        return {"date": date.today().isoformat(),
                "summary": important.get("summary", ""),
                "news": important, "news_health": news_health, "state": state}
    finally:
        conn.close()


# ---------------------------------------------------------------- 持久化(自 playbook 迁入,零 model 依赖)

def _persist_important_news(conn, important: dict, label2syms: dict[str, list[str]]) -> None:
    """当日重要消息写入 important_news(验证输入)。按 (trade_date, text) upsert。

    `label2syms` 的值为**列表**:同一板块标签下的多只标的都要记一行,
    否则"半导体设备"的消息只会挂到 3 只半导体标的中的 1 只上,另 2 只验证不到。
    ⚠️ `important_news` 的冲突键是 `(trade_date, text)`,**不含 symbol** ——
    故多标的场景下后续行的 upsert 会覆盖前一行的 symbol,这是**既有 schema 的限制**
    (P5a 迁移会引入 `news_verification_target` 表来正解)。此处不掩盖,见下方日志。
    """
    try:
        cfg = Config()
        kws_map = cfg.get("news", "keywords", default={}) or {}
        all_kws = sorted({k for ks in kws_map.values() for k in ks})
        today = date.today().isoformat()
        now = datetime.now().isoformat(timespec="seconds")
        multi = 0
        for it in (important.get("items") or []):
            text = (it.get("text") or "").strip()
            if not text:
                continue
            label = it.get("sector") or "其他"
            syms = label2syms.get(label) or [None]
            if len(syms) > 1:
                multi += 1
            hit_kws = [k for k in all_kws if k in text]
            for sym in syms:
                conn.execute(
                    "INSERT INTO important_news (trade_date, sector, symbol, text, impact, confidence, "
                    "type, source_grade, cross, source, keywords, fetched_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(trade_date, text) DO UPDATE SET impact=excluded.impact, "
                    "confidence=excluded.confidence, type=excluded.type, source_grade=excluded.source_grade, "
                    "cross=excluded.cross, keywords=excluded.keywords",
                    (today, label, sym,
                     text, it.get("impact", "中性"), it.get("confidence"), it.get("type"),
                     it.get("source_grade"), it.get("cross", 1), it.get("source"),
                     json.dumps(hit_kws, ensure_ascii=False), now))
        conn.commit()
        if multi:
            logger.warning(
                "important_news: %d 条消息的板块标签对应多只标的,"
                "但冲突键 (trade_date,text) 不含 symbol → 仅末个标的被保留(待 P5a 迁移修复)", multi)
    except Exception as exc:  # noqa: BLE001  持久化失败不影响盘前视图
        logger.warning("important_news 写入失败: %s", exc)


def _persist_pre_state(conn, state: dict) -> None:
    """T1 定级写库(每日一份;盘中 C15 读取作当日下限,接线后置)。失败容忍。"""
    try:
        conn.execute(
            "INSERT INTO pre_state (trade_date, level, name, hint, evidence,"
            " per_symbol, hits, bonus, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,datetime('now','localtime'))"
            " ON CONFLICT(trade_date) DO UPDATE SET level=excluded.level, name=excluded.name,"
            " hint=excluded.hint, evidence=excluded.evidence, per_symbol=excluded.per_symbol,"
            " hits=excluded.hits, bonus=excluded.bonus, updated_at=excluded.updated_at",
            (date.today().isoformat(), state["level"], state["name"], state["hint"],
             json.dumps(state.get("evidence") or [], ensure_ascii=False),
             json.dumps(state.get("per_symbol") or [], ensure_ascii=False),
             json.dumps(state.get("hits") or [], ensure_ascii=False),
             json.dumps(state.get("bonus") or {}, ensure_ascii=False)))
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        logger.warning("pre_state 写入失败: %s", exc)


def _run_verification(conn) -> None:
    """到期催化判定跑 N 日验证(幂等)。失败不阻断盘前视图。"""
    try:
        from .morning_verify import verify_pending

        res = verify_pending(conn)
        if res.get("verified"):
            logger.info("催化验证新增 %d 条", res["verified"])
    except Exception as exc:  # noqa: BLE001
        logger.warning("催化验证失败(不阻断视图): %s", exc)
