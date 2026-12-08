# free signals: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""P4b 验证层:**零 LLM**。标的解析 + N 日应验 + critique 回填。

**关键边界(目标形态 §3.5)**:**"无法解析标的"是正常结果,不是失败。**
库中存在 `"证监会对某公司立案调查"` 这类消息——"某公司"根本不是实体,无论 Agent 多强
都无法解析。这类消息进 `unresolved` 状态并**计数**,该计数是 Agent 实体识别质量的指标。

**修掉的旧限制**:旧链路验证按 `important_news.symbol`,受 `UNIQUE(trade_date,text)`
不含 symbol 限制 → 多标的场景只保留末个;个股消息因"所属行业没有 ETF"被排除。
新链路 `news_target` 是多对多,**个股不再因为行业没有 ETF 而被排除**(§3.5)。

**复用**:方向信号 + 超额信号逻辑**不变** —— 直接调 `morning_verify._classify`
(§六 P4b:「`_classify` 保留」)。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

#: 与旧链路同口径(§六 P4b:「`INDEX_BENCH` / `EXCESS_THRESHOLD` / `N_DAYS` 保留」)。
INDEX_BENCH = "000001.SH"
EXCESS_THRESHOLD = 0.01
N_DAYS = (3, 20)

#: 极性 → 旧 `_classify` 的中文 impact(复用其判定逻辑,不重写)
_POLARITY_CN = {"bullish": "利好", "bearish": "利空", "neutral": "中性"}


# ================================================================ 标的解析


def _daily_closes(conn, code: str) -> dict[str, float]:
    rows = conn.execute(
        "SELECT trade_date, close FROM etf_kline_daily WHERE symbol=? ORDER BY trade_date",
        (code,)).fetchall()
    return {r["trade_date"]: r["close"] for r in rows}


def _next_nth_close(closes: dict[str, float], base: str, n: int):
    dates = sorted(d for d in closes if d > base)
    if len(dates) < n:
        return None, None
    d = dates[n - 1]
    return d, closes[d]


def _etf_for_industry(conn, code: str) -> str | None:
    """该行业下**池内**的 ETF 代码(有则优先用它作行业验证标的)。

    §3.5:行业 → "行业 ETF,或池内该行业个股组合"。ETF 优先(更贴行业),
    没有则退化为池内该行业个股(**个股不因行业无 ETF 而被排除**)。
    """
    row = conn.execute(
        "SELECT symbol FROM instrument_profile WHERE in_pool=1 AND kind='etf' "
        "AND sectors LIKE ? ORDER BY symbol LIMIT 1", (f'%"{code}"%',)).fetchone()
    return row["symbol"] if row else None


def _symbols_in_industry(conn, code: str) -> list[str]:
    rows = conn.execute(
        "SELECT symbol FROM instrument_profile WHERE in_pool=1 AND kind='stock' "
        "AND sectors LIKE ? ORDER BY symbol", (f'%"{code}"%',)).fetchall()
    return [r["symbol"] for r in rows]


def resolve_targets(conn, run_id: str | None = None, trade_date: str | None = None,
                    rows: list[dict] | None = None) -> dict:
    """把 `news_label` 的 `pool_impact` 解析成验证标的,写 `news_target`。幂等。

    返回 `{"ok":n,"partial":n,"unresolved":n,"unresolved_ids":[...]}`。

    解析规则(§3.5):

    | 消息指向 | 验证对象 |
    |---|---|
    | 个股(`pool_impact.symbols`) | 个股自身 |
    | 行业(`pool_impact.industries`) | 该行业 ETF,或池内该行业个股组合 |
    | 大盘(`scope=macro_policy` 且无池内指向) | 指数 `000001.SH` |
    | 都解析不出 | `unresolved` + 计数(**正常结果,不是失败**) |
    """
    where, args = [], []
    if run_id:
        where.append("run_id=?")
        args.append(run_id)
    if trade_date:
        where.append("trade_date=?")
        args.append(trade_date)
    sql = ("SELECT message_id, run_id, trade_date, scope, polarity, pool_impact "
           "FROM news_label")
    if where:
        sql += " WHERE " + " AND ".join(where)
    rows = rows if rows is not None else [dict(r) for r in conn.execute(sql, args).fetchall()]

    # critique 改了 pool_impact 的 → 落一份 pre_critique 变体(§4.1:代价有界)
    pre = _pre_critique_impacts(conn, [r["message_id"] for r in rows])

    stat = {"ok": 0, "partial": 0, "unresolved": 0, "unresolved_ids": []}
    for r in rows:
        mid = int(r["message_id"])
        for variant, pi in (("post_critique", _load(r.get("pool_impact"))),
                            ("pre_critique", pre.get(mid))):
            if variant == "pre_critique" and pi is None:
                continue
            targets = _targets_for(conn, r, pi)
            if not targets:
                if variant == "post_critique":
                    _insert(conn, mid, r, "index", INDEX_BENCH, variant, "unresolved",
                            "无法解析验证标的(实体不可识别或未命中池)")
                    stat["unresolved"] += 1
                    stat["unresolved_ids"].append(mid)
                continue
            for kind, code, reason in targets:
                _insert(conn, mid, r, kind, code, variant, "ok", reason)
                if variant == "post_critique":
                    stat["ok"] += 1
    conn.commit()
    return stat


def _load(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}


def _targets_for(conn, row: dict, pi: dict) -> list[tuple[str, str, str]]:
    """一条消息 → `[(kind, code, reason)]`。空 = 解析不出(→ unresolved)。"""
    out: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str]] = set()

    def add(kind: str, code: str, reason: str) -> None:
        if code and (kind, code) not in seen:
            seen.add((kind, code))
            out.append((kind, code, reason))

    for sym in pi.get("symbols") or []:
        add("stock", str(sym), "消息直接指向该标的")
    for code in pi.get("industries") or []:
        etf = _etf_for_industry(conn, str(code))
        if etf:
            add("industry", etf, f"行业 {code} 的池内 ETF")
        else:
            # ★ 没有行业 ETF 时退化为**池内该行业个股组合** ——
            # 个股不因"所属行业没有 ETF"而被排除出验证(§3.5)
            for sym in _symbols_in_industry(conn, str(code)):
                add("stock", sym, f"行业 {code} 无 ETF → 退化为池内个股")
    if not out and row.get("scope") == "macro_policy":
        add("index", INDEX_BENCH, "宏观与政策类 → 大盘指数")
    return out


def _insert(conn, mid: int, row: dict, kind: str, code: str, variant: str,
            status: str, reason: str) -> None:
    conn.execute(
        "INSERT INTO news_target (message_id, run_id, trade_date, target_kind,"
        " target_code, variant, resolve_status, reason) VALUES (?,?,?,?,?,?,?,?) "
        "ON CONFLICT(message_id, target_kind, target_code, variant) DO UPDATE SET "
        "resolve_status=excluded.resolve_status, reason=excluded.reason",
        (mid, row.get("run_id") or "", row.get("trade_date") or "", kind, code,
         variant, status, reason))


def _pre_critique_impacts(conn, mids: list[int]) -> dict[int, dict]:
    """从 `news_critique.before_val` 取"修正前的 pool_impact"(仅 critique 命中项)。

    这比"运行时落一份 pre 变体"更省:critique 记录本来就存了修正前的值(§4.1)。
    """
    if not mids:
        return {}
    q = ",".join("?" * len(mids))
    rows = conn.execute(
        f"SELECT message_id, before_val FROM news_critique WHERE field='pool_impact' "
        f"AND message_id IN ({q}) ORDER BY id", mids).fetchall()
    out: dict[int, dict] = {}
    for r in rows:
        out.setdefault(int(r["message_id"]), _load(r["before_val"]))
    return out


# ================================================================ N 日验证


def verify_pending(conn, cfg=None, n_days=N_DAYS) -> dict:
    """对所有到期未验证的 `news_target` 跑 N 日验证,写 `news_target_verification`。幂等。

    **每条消息独立进验证**(§3.6):不因聚类而合并 —— 聚类只影响展示。
    """
    from ..morning_verify import _bench_closes, _classify

    targets = conn.execute(
        "SELECT t.id, t.message_id, t.trade_date, t.target_code, t.target_kind,"
        " l.polarity, l.scope FROM news_target t "
        "LEFT JOIN news_label l ON l.message_id = t.message_id "
        "WHERE t.resolve_status='ok' ORDER BY t.trade_date, t.id").fetchall()
    if not targets:
        return {"verified": 0, "n_targets": 0}

    done = {(r["target_id"], r["n_day"]) for r in conn.execute(
        "SELECT target_id, n_day FROM news_target_verification").fetchall()}
    closes_cache: dict[str, dict] = {}
    bench: dict[str, float] = {}
    try:
        bench = _bench_closes(conn, cfg, [{"trade_date": t["trade_date"]} for t in targets],
                              n_days)
    except Exception as exc:                             # noqa: BLE001
        logger.warning("基准指数取不到(超额信号降级): %s", exc)

    verified = 0
    for t in targets:
        code = t["target_code"]
        if code not in closes_cache:
            closes_cache[code] = _daily_closes(conn, code)
        closes = closes_cache[code]
        p0 = closes.get(t["trade_date"])
        if p0 is None:
            continue                                     # 判定日无 K 线 → 无法验证
        impact = _POLARITY_CN.get(t["polarity"] or "", "中性")
        for n in n_days:
            if (t["id"], n) in done:
                continue
            end_date, pn = _next_nth_close(closes, t["trade_date"], n)
            if end_date is None:
                continue                                 # 未到期
            excess = None
            b0, bn = bench.get(t["trade_date"]), bench.get(end_date)
            if b0 and bn:
                excess = (pn / p0 - 1) - (bn / b0 - 1)
            outcome, evidence = _classify(impact, p0, pn, excess)
            conn.execute(
                "INSERT OR REPLACE INTO news_target_verification "
                "(target_id, n_day, outcome, evidence, excess, verified_at) "
                "VALUES (?,?,?,?,?, datetime('now','localtime'))",
                (t["id"], n, outcome, evidence, excess))
            verified += 1
    conn.commit()
    return {"verified": verified, "n_targets": len(targets)}


# ================================================================ critique 回填


def backfill_critique_verdict(conn, n_days=N_DAYS) -> dict:
    """回填 `news_critique.verdict`(§4.1)。**与 `verify_pending()` 同一入口触发**。

    判定规则:对比**修正前**与**修正后**两条判断各自的应验结果 ——
    修正后应验且修正前未应验 → `correct`;反之 → `wrong`;同结果或未到期 → `unknown`。

    ⚠️ **初稿在此处有一个实质缺口:`before_outcome` 的输入不存在**。
    原因:`news_target_verification` 里只有**修正后**判断的验证结果 ——
    验证标的解析读的是 `news_label`(修正后的标签),修正前的判断从未进过验证流程。

    **修法(按 critique 改了什么分两支)**:

    | critique 改了什么 | `before_outcome` 怎么得到 | 额外存储 |
    |---|---|---|
    | 只改 `polarity` | **由同一 target 行的价格数据重算** —— `_classify()` 的 outcome 只取决于 `(方向, p0, pn, excess)`,而 `p0/pn/excess` 是**同一 target 共享的**,只有方向不同 | 零 |
    | 改了 `pool_impact` | 用 `variant='pre_critique'` 的 target 自己的价格 | 有界(仅 critique 命中项) |
    | 其它字段(`severity`/`scope`/`event_type`) | **outcome 不变**(它只取决于方向与价格)→ 必然同结果 → `unknown` | 零 |
    """
    from ..morning_verify import _classify

    rows = conn.execute(
        "SELECT id, message_id, field, before_val, after_val FROM news_critique "
        "WHERE verdict IS NULL ORDER BY id").fetchall()
    if not rows:
        return {"filled": 0, "pending": 0}

    filled = 0
    for c in rows:
        mid = int(c["message_id"])
        field_name = str(c["field"])
        verdict = "unknown"
        if field_name == "polarity":
            verdict = _verdict_from_polarity(conn, mid, c["before_val"], n_days)
        elif field_name == "pool_impact":
            verdict = _verdict_from_variant(conn, mid, n_days)
        conn.execute("UPDATE news_critique SET verdict=? WHERE id=?",
                     (verdict, c["id"]))
        filled += 1
    conn.commit()
    return {"filled": filled, "pending": 0}


def _verdict_from_polarity(conn, mid: int, before_val, n_days) -> str:
    """方向翻转 → 用**同一 target** 的价格重算修正前的 outcome,再比对。

    已实测确认成立:同一组价格 `p0=100, pn=105, excess=+3%` 下,
    `利好 → 应验`、`利空 → 未应验` —— **方向翻转即 outcome 翻转**,可确定性重算。
    """
    from ..morning_verify import _classify

    before = str(before_val or "").strip().strip('"')
    after = conn.execute("SELECT polarity FROM news_label WHERE message_id=?",
                         (mid,)).fetchone()
    if not after or before == after["polarity"]:
        return "unknown"
    rows = conn.execute(
        "SELECT t.target_code, t.trade_date, v.n_day, v.outcome "
        "FROM news_target t JOIN news_target_verification v ON v.target_id = t.id "
        "WHERE t.message_id=? AND t.variant='post_critique'", (mid,)).fetchall()
    for r in rows:
        closes = _daily_closes(conn, r["target_code"])
        p0 = closes.get(r["trade_date"])
        _end, pn = _next_nth_close(closes, r["trade_date"], int(r["n_day"]))
        if p0 is None or pn is None:
            continue
        excess = _excess_for(conn, r["trade_date"], int(r["n_day"]), p0, pn)
        before_outcome, _ev = _classify(_POLARITY_CN.get(before, "中性"), p0, pn, excess)
        if before_outcome == r["outcome"]:
            continue                                     # 同结果 → unknown
        if r["outcome"] == "应验" and before_outcome == "未应验":
            return "correct"
        if r["outcome"] == "未应验" and before_outcome == "应验":
            return "wrong"
    return "unknown"


def _verdict_from_variant(conn, mid: int, n_days) -> str:
    """`pool_impact` 变了 → 用 `pre_critique` 变体的 target 自己的验证结果比对。"""
    rows = conn.execute(
        "SELECT t.variant, v.outcome FROM news_target t "
        "JOIN news_target_verification v ON v.target_id = t.id "
        "WHERE t.message_id=? AND v.n_day=?", (mid, n_days[0])).fetchall()
    by = {}
    for r in rows:
        by.setdefault(r["variant"], []).append(r["outcome"])
    pre, post = by.get("pre_critique") or [], by.get("post_critique") or []
    if not pre or not post:
        return "unknown"
    if "应验" in post and "应验" not in pre:
        return "correct"
    if "应验" in pre and "应验" not in post:
        return "wrong"
    return "unknown"


def _excess_for(conn, trade_date: str, n: int, p0: float, pn: float):
    """重算超额(基准取不到 → None,与验证时同口径)。"""
    from ..morning_verify import _bench_closes
    try:
        bench = _bench_closes(conn, None, [{"trade_date": trade_date}], (n,))
    except Exception:                                    # noqa: BLE001
        return None
    dates = sorted(d for d in bench if d > trade_date)
    if len(dates) < n:
        return None
    end = dates[n - 1]
    b0, bn = bench.get(trade_date), bench.get(end)
    if not (b0 and bn):
        return None
    return (pn / p0 - 1) - (bn / b0 - 1)


# ================================================================ 聚合(单维)


def _bucket(agg: dict, key: str, outcome: str) -> None:
    d = agg.setdefault(key, {"n": 0, "hit": 0, "partial": 0, "miss": 0, "na": 0})
    d["n"] += 1
    d[{"应验": "hit", "部分应验": "partial", "未应验": "miss"}.get(outcome, "na")] += 1


def _to_list(buckets: dict, min_n: int = 0) -> list[dict]:
    out = []
    for k, d in buckets.items():
        rate = d["hit"] / d["n"] if d["n"] else 0.0
        out.append({"key": k, "n": d["n"], "hit": d["hit"], "partial": d["partial"],
                    "miss": d["miss"], "na": d["na"], "hit_rate": round(rate, 3),
                    # ★ 样本不足诚实标注(§5.3 通用约定)
                    "small_sample": d["n"] < 20})
    return sorted(out, key=lambda x: -x["n"])


def aggregate_stats(conn, n_day: int = 20) -> dict:
    """新链路聚合:数据源 `news_label` + `news_target_verification`,维度 `(scope/severity/event_type)`。

    **分层保持单维**(§5.4):每个维度各自独立统计,**不做交叉** ——
    门槛是 n ≥ 20 且差异显著,格子数一多每格就永远到不了 20(样本量算术见 A.9)。

    ⚠️ 这是**重写**,不是改几行 bucket:数据源从 `important_news` 换成新表。
    旧数据(`important_news` + `catalyst_verification`)**分表读、分别标注**,不合并
    —— 两套分类口径不同(10 类词表 vs 15 类枚举),合并后应验率会被口径差异污染(§4.3)。
    """
    rows = conn.execute(
        "SELECT v.outcome, v.excess, l.scope, l.severity, l.event_type, l.polarity,"
        " l.trade_date, l.message_id FROM news_target_verification v "
        "JOIN news_target t ON t.id = v.target_id "
        "JOIN news_label l ON l.message_id = t.message_id "
        "WHERE v.n_day=? AND t.variant='post_critique' AND l.polarity != 'neutral' "
        "ORDER BY l.trade_date, l.message_id", (n_day,)).fetchall()

    by_scope: dict = {}
    by_severity: dict = {}
    by_type: dict = {}
    by_transmission: dict = {}
    cum, alpha_curve = 0.0, []
    seen_msg: set[int] = set()
    for r in rows:
        _bucket(by_scope, r["scope"] or "其他", r["outcome"])
        _bucket(by_severity, r["severity"] or "其他", r["outcome"])
        _bucket(by_type, r["event_type"] or "其他", r["outcome"])
        # alpha 曲线:一消息一入曲线点(同一消息多 target 时只入一次,避免重复计)
        mid = int(r["message_id"])
        if r["excess"] is not None and mid not in seen_msg:
            seen_msg.add(mid)
            cum += r["excess"] if r["polarity"] == "bullish" else -r["excess"]
            alpha_curve.append([r["trade_date"], round(cum, 4)])

    n_all = len(rows)
    hit = sum(d["hit"] for d in by_scope.values())
    return {
        "by_scope": _to_list(by_scope),
        "by_severity": _to_list(by_severity),
        "by_event_type": _to_list(by_type),
        "alpha_curve": alpha_curve,
        "total": {"n": n_all, "hit": hit,
                  "hit_rate": round(hit / n_all, 3) if n_all else 0.0,
                  "small_sample": n_all < 20},
        "dimensions": ["scope", "severity", "event_type"],   # 单维,不交叉
        "source": "new",
    }


def legacy_stats(conn, n_day: int = 20) -> dict:
    """旧口径聚合(标注「旧口径」,与新版**分开展示、不合并**)。

    `important_news` 与 `catalyst_verification` **均无 `run_id` 列**(实测),
    故"按 run_id 过滤"不可执行 —— 正确做法是**按数据来源表区分**(§4.3)。
    """
    from ..morning_verify import aggregate_stats as _old

    try:
        out = _old(conn, n_day=n_day)
    except Exception as exc:                             # noqa: BLE001
        logger.warning("旧口径聚合失败(看板降级): %s", exc)
        return {"by_type": [], "by_confidence": [], "alpha_curve": [], "total": {"n": 0},
                "source": "legacy", "label": "旧口径"}
    out["source"] = "legacy"
    out["label"] = "旧口径"
    return out


def unresolved_stats(conn) -> dict:
    """`unresolved` 计数 —— **Agent 实体识别质量的指标**(§3.5)。"""
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM news_target WHERE resolve_status='unresolved'"
    ).fetchone()
    total = conn.execute("SELECT COUNT(DISTINCT message_id) AS n FROM news_target"
                         ).fetchone()["n"] or 0
    msgs = conn.execute("SELECT COUNT(*) AS n FROM news_label").fetchone()["n"] or 0
    n = row["n"] or 0
    return {"unresolved": n, "labeled_messages": msgs, "targeted_messages": total,
            "rate": round(n / msgs, 4) if msgs else 0.0}
