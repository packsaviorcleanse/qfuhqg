"""P0 采集层:隔夜时间窗抓取 + 字面去重 + 落库。

**要解决的问题(实施方案 §3.1)**:
  现行 `fetch_feeds` 只做「拼接 → 去重 → 排序」,**没有时间窗裁剪**。
  实测 `pages=1 / page_size=50` 的新浪 50 条只跨 **0.8 小时**,
  `morning.py:207` 的 `feed[:40]` 更是只覆盖 **37 分钟**——
  而隔夜窗需要 18.25 小时(约 1187 条 / 24 页),**现行配置缺口约 24 倍**。

**时间窗定义(目标形态 §1.1)**:上一交易日 15:00 → 当日 09:15。

**去重口径(目标形态 §1.2)**:字面去重,复用现行 `(时间[:16], 文本[:30])` 键。
  ⚠️ 字面去重**不足以**解决近重复——实测 183 条里仍有 22 对相似度 ≥0.75
  (17 对 ≥0.85)。近重复由 Workflow 的**事件键归并**处理,不在本层。
"""
from __future__ import annotations

import logging
from datetime import datetime

from ..db import connect, init_db
from ..fetchers import news as news_mod

logger = logging.getLogger(__name__)

#: 隔夜窗结束时刻(目标形态 §1.1:当日 09:15)
WINDOW_END_HOUR, WINDOW_END_MIN = 9, 15
#: 隔夜窗起点时刻(上一交易日 15:00)
WINDOW_START_HOUR = 15
#: 采集页数上限。实测新浪 ~65 条/h,18.25h ≈ 1187 条 → 24 页(50/页)。
#: 取 26 页留余量;再多的页数收益递减且易触发限流。
#: ⚠️ 读 `news.window_pages`,**不读 `news.pages`**——后者是现行链路的配置
#: (1 页 ≈ 0.8h)。新链路若共用它会互相牵制:调大则现行盘前每次多花 ~40s
#: 抓取,却几乎不增加有效输入(现行 prompt 只取 `feed[:40]` ≈ 37 分钟)。
DEFAULT_MAX_PAGES = 26
#: 单批消息数(§4.2)。Agent 批大小,影响 max_steps 推导。
BATCH_SIZE = 25


def _prev_trading_day(anchor: datetime) -> "date":
    """`anchor` 日**之前**(不含当日)最近一个交易日(实现见 `fuyao`)。"""
    from ..fetchers import fuyao

    return fuyao.prev_trading_day(anchor)


def _next_trading_day(anchor: datetime) -> "date":
    """`anchor` 日**之后**(不含当日)最近一个交易日(实现见 `fuyao`)。

    ⚠️ 这里**曾经是 bug 源头**。同花顺日历是滚动窗口(`max` = 最近一个
    **已收口**交易日),对 `max` 之后的任何日期都答"非交易日",于是前向扫描
    永远失败、退化到 `anchor + 1 天` → 窗口落到**周六**:

        2026-09-04(周五)22:00 → trade_date=2026-09-05(周六)   ← 实测
        2026-09-25(中秋休市)13:58 → trade_date=2026-09-26(周六) ← 实测

    即**每个周五盘后与整个周末的 run 都会写出错误 trade_date**,同一批消息
    在 `news_raw` 里按不同 `trade_date` 存成多行——正是 P0 要消灭的
    "同消息重复计数"在原始层复活。修法见 `fuyao.trading_calendar`
    (同花顺 ∪ 新浪全量日历,后者含未来日期)。
    """
    from ..fetchers import fuyao

    return fuyao.next_trading_day(anchor)


def resolve_window(now: datetime | None = None) -> tuple[datetime, datetime]:
    """→ (since, until):一个完整的隔夜窗 = 上一交易日 15:00 → 交易日 09:15。

    **收口日(session day)的确定**——只看 `now` 是否落在"今日 09:15 之前",
    且**今日必须是交易日**:

    | 情形 | 条件 | 收口日 | 窗口 |
    |---|---|---|---|
    | **盘前** | 今日是交易日且 `now < 今日 09:15` | 今日 | 上一交易日 15:00 → 今日 09:15 |
    | **盘后** | 今日是交易日且 `now >= 15:00` | **下一交易日** | 今日 15:00 → 下一交易日 09:15 |
    | **非交易日** | 今日休市(周末/节假日) | **下一交易日** | 上一交易日 15:00 → 下一交易日 09:15 |
    | **盘中回看** | 今日是交易日且 `09:15 <= now < 15:00` | 今日 | 上一交易日 15:00 → 今日 09:15 |

    ⚠️ **"非交易日"必须与"盘后"走同一条路**(都锚定下一交易日):
    周末/长假里 `now` 落在哪一天纯属偶然,窗口只应由**交易日**界定。
    实测 2026-09-05(周六)08:00 曾得到 `trade_date=2026-09-05` 周六、
    09-25(中秋休市)13:58 曾得到 42.25h 的 `09-24 15:00..09-26 09:15`——
    两者都把"日历答不出未来"当成了"今天之后没有交易日"。

    ⚠️ **盘中回看是必需的**:若盘后仍锚定"今日 09:15",则 `until` 已过去,
    当前抓到的消息(20:00 之后的)会被**全部当作"太晚"裁掉 → 0 条**。
    实测踩过:22:47 运行时 1350 条全被裁光。盘中回看同理——
    下一个窗口的起点(今日 15:00)还没到,锚定它会得到空集。
    """
    from datetime import time as _time

    from ..fetchers import fuyao

    now = now or datetime.now()
    today = now.date()
    today_end = now.replace(hour=WINDOW_END_HOUR, minute=WINDOW_END_MIN,
                            second=0, microsecond=0)
    midnight = datetime.combine(today, _time(0, 0))

    if fuyao.is_trading_day(now.strftime("%Y%m%d")) and now < today_end:
        session_day = today                            # 盘前:今日收口
    else:
        # 盘后 / 周末 / 节假日:一律锚定**下一交易日**
        session_day = _next_trading_day(midnight)

    until = datetime.combine(session_day, _time(WINDOW_END_HOUR, WINDOW_END_MIN))
    since = datetime.combine(_prev_trading_day(datetime.combine(session_day, _time(0, 0))),
                             _time(WINDOW_START_HOUR, 0))

    if since > now:
        # 盘中回看:下一窗口尚未开始累积 → 退回最近一个已收口的窗口
        session_day = today
        until = today_end
        since = datetime.combine(
            _prev_trading_day(midnight), _time(WINDOW_START_HOUR, 0))
    return since, until


def _to_iso(s: str) -> str:
    """快讯时间字符串 → ISO "YYYY-MM-DDTHH:MM"。解析失败原样返回。"""
    dt = news_mod._parse_ts(s)
    return dt.strftime("%Y-%m-%dT%H:%M") if dt else (s or "")


def collect_window(cfg=None, conn=None, now: datetime | None = None,
                   max_pages: int | None = None) -> dict:
    """抓取 [上一交易日 15:00, 当日 09:15] 的全部消息。

    返回 {raw: [{id, time, source, text, cross}], health: {...}, window: {...}}

    - `raw` 的 `id` 在落库后回填为 `news_raw.id`(**覆盖率比对的唯一凭据**,§4.3);
    - 落库用 `INSERT OR IGNORE`(靠 `UNIQUE(trade_date, ts, text)` 去重),
      **重复运行不产生重复行**,也不改变既有 id —— 否则跨 run 的 id 会漂。
    """
    from ..config import Config

    cfg = cfg or Config()
    pages = max_pages or int(cfg.get("news", "window_pages",
                                    default=cfg.get("news", "pages",
                                                    default=DEFAULT_MAX_PAGES)))
    page_size = int(cfg.get("news", "page_size", default=50))
    since, until = resolve_window(now)

    feed = news_mod.fetch_feeds(pages=pages, page_size=page_size,
                                since=since, until=until)
    items = feed["items"]
    run_id = (now or datetime.now()).strftime("%Y%m%d-%H%M")
    # ⚠️ trade_date 取**窗口收口的交易日**(until 的日期),不是 run 的日历日。
    # 若取 now.date():盘后 22:47 与次日盘前 08:00 跑同一窗口会得到不同 trade_date,
    # 同一条消息因 `UNIQUE(trade_date, ts, text)` 被存成 2–3 行 ——
    # 正是 `news_label` 主键设计里要避免的"同消息重复计数",会在 news_raw 上复活。
    trade_date = until.strftime("%Y-%m-%d")

    raw = [{"id": None, "time": _to_iso(it.get("time") or ""),
            "source": it.get("source") or _guess_source(it),
            "text": (it.get("text") or "").strip(),
            "cross": int(it.get("cross") or 1)}
           for it in items if (it.get("text") or "").strip()]

    own_conn = conn is None
    if own_conn:
        # ⚠️ 不写 `connect(DEFAULT_DB)`——那会在导入时绑定真实库路径,
        # 使测试无法重定向,并让 pytest 直接写生产库(已实测踩到)。
        # `connect()` 无参调用在**调用时**解析 DEFAULT_DB,可被 monkeypatch。
        conn = connect()
        init_db(conn)
    try:
        _persist(conn, run_id, trade_date, raw, feed["fetched_at"])
        conn.commit()
    finally:
        if own_conn:
            conn.close()

    health = {
        "any_ok": feed["any_ok"],
        "all_failed": feed["all_failed"],
        "stale": feed["stale"],
        "latest_ts": feed["latest_ts"],
        "sources": [{"source": s.source, "ok": s.ok, "rows": s.rows,
                     "error": s.error} for s in feed["sources"]],
    }
    # ★ **声称窗口 vs 实际可达**(用户实测暴露的诚实性问题):
    #   周五 20:00 跑 → `resolve_window` 锚定**下一交易日**(09-28)09:15,
    #   于是 `hours` = 90.25h,但其中 **61.3h 是未来**(还没发生,不可能有消息),
    #   另有 6.0h 在 feed 回溯范围之外。实际 `news_raw` 只覆盖 22.95h。
    #   页面只标"90.25h"会让人误以为拿到了完整隔夜数据 → 这里把真实跨度算出来,
    #   让展示层能说"90.25h 窗口 · 实际拿到 22.9h"。
    span = _actual_span(raw, since, until, now)
    window = {
        "since": since.strftime("%Y-%m-%dT%H:%M"),
        "until": until.strftime("%Y-%m-%dT%H:%M"),
        "hours": round((until - since).total_seconds() / 3600, 2),
        "pages": pages,
        "page_size": page_size,
        "batches": max(1, (len(raw) + BATCH_SIZE - 1) // BATCH_SIZE),
        # 实际可达(见 `_actual_span` 的说明)
        **span,
        **feed.get("window", {}),
        # ⚠️ 必须**显式带出** trade_date,且放在 spread **之后**(不被覆盖):
        # `pipeline` 从 `window["trade_date"]` 取它去落 news_label / news_event /
        # news_run / news_target / pre_state。曾经漏了这一项 → 下游全拿到空串
        # (实测 `window` 只有 7 个键,而 `pipeline.py:85` 读 `window.get("trade_date")`
        # → `''`)。
        "trade_date": trade_date,
    }
    logger.info("采集完成:窗口 %s → %s (%.1fh),%d 条,分 %d 批",
                window["since"], window["until"], window["hours"],
                len(raw), window["batches"])
    return {"raw": raw, "health": health, "window": window, "run_id": run_id}


def _actual_span(raw: list[dict], since: datetime, until: datetime,
                 now: datetime | None = None) -> dict:
    """算出**实际拿到数据**的时间跨度与"未来占比"(§ 诚实展示)。

    三个数各有分工,缺一个都会误导:

    | 键 | 含义 | 为什么必须单独给 |
    |---|---|---|
    | `data_since`/`data_until` | 实际最早/最晚消息时间 | 窗口边界≠数据边界 |
    | `data_hours` | 实际跨度(小时) | 与 `hours` 对比才知道缺口多大 |
    | `future_hours` | 窗口里**尚未发生**的部分 | 周五盘后跑,窗口锚到下周一是**设计如此**,但那段时间不可能有消息 |
    | `reachable_ratio` | `data_hours / hours` | 一眼看出"拿到多少" |

    ⚠️ `future_hours` 用 `now`(调用时刻)算,不是用 `data_until` —— 数据到哪儿
    取决于源的回溯能力,而"未来"是**客观时间**决定的,两者不能混。
    """
    times: list[datetime] = []
    for it in raw:
        try:
            times.append(datetime.strptime(str(it.get("time") or ""), "%Y-%m-%dT%H:%M"))
        except (TypeError, ValueError):
            continue
    # ⚠️ 必须用**调用方注入的 now**(与 `resolve_window` 同源)。
    # 若这里自己调 `datetime.now()`,测试注入 2026-09-08 的窗口时真实时间已是
    # 09-25 → `future_hours` 恒为 0,断言会飘。
    now = now or datetime.now()
    # 窗口里"还没发生"的那一段(now 之后的窗口部分)
    future = (until - max(now, since)).total_seconds() / 3600 if until > now else 0.0
    if not times:
        return {"data_since": "", "data_until": "", "data_hours": 0.0,
                "future_hours": round(max(0.0, future), 2), "reachable_ratio": 0.0}
    lo, hi = min(times), max(times)
    data_hours = (hi - lo).total_seconds() / 3600
    total = (until - since).total_seconds() / 3600
    return {
        "data_since": lo.strftime("%Y-%m-%dT%H:%M"),
        "data_until": hi.strftime("%Y-%m-%dT%H:%M"),
        "data_hours": round(data_hours, 2),
        "future_hours": round(max(0.0, future), 2),
        # 分母是**声称窗口**(`hours`),分子是**真实数据跨度**。
        # 注意:这个比值**不是**"覆盖率" —— 覆盖率是"消息被理解的比例"(§4.3)。
        # 它衡量的是"这个窗口里有多少时间真的有数据"。
        "reachable_ratio": round(data_hours / total, 4) if total > 0 else 0.0,
    }


def _guess_source(it: dict) -> str:
    """合并后条目不带 source 字段时的兜底标注(仅审计用)。"""
    return it.get("source") or ("sina" if it.get("tag") else "em")


def _persist(conn, run_id: str, trade_date: str, raw: list[dict],
             fetched_at: str) -> None:
    """落 `news_raw`,并把自增 id 回填进 `raw` 条目。

    `INSERT OR IGNORE` + 回查:已存在的行不重复插入,但**仍取回它的 id**,
    这样同一消息在不同 run 里拿到**同一个 id** —— 覆盖率比对才有意义。
    """
    for it in raw:
        conn.execute(
            "INSERT OR IGNORE INTO news_raw"
            "(run_id, trade_date, ts, source, text, cross, fetched_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (run_id, trade_date, it["time"], it["source"], it["text"],
             it["cross"], fetched_at))
    conn.commit()
    for it in raw:
        row = conn.execute(
            "SELECT id FROM news_raw WHERE trade_date=? AND ts=? AND text=?",
            (trade_date, it["time"], it["text"])).fetchone()
        if row is not None:
            it["id"] = row["id"]
