# -*- coding: utf-8 -*-
"""列表精选(§5.3「按事件簇聚合,不堆砌」的落地):从列表准入的事件簇里
选出最重要的几条,其余折叠。

**分工纪律**(与整条流水线一致):重要性打分由 L2 产出(`importance` 1-5,
展示字段);**取舍由本模块的确定性规则做** —— LLM 只产分,不选消息。

选择规则(2026-10-01 用户拍板):
- **宏观与政策类**:最重要的 2-3 条;
- **每只池内标的**:命中它的最重要的 2-3 条(没有命中的标的**不出** section
  —— 标的行小灯已表达"没消息=绿灯",列表不重复);
- 候选不足**有几条给几条,不凑数**;
- **未打分的**(L2 未跑到/失败/超 `l2_max_targets` 截掉)回落**确定性分**:
  severity × 池锚定 × 多源 × 类型惩罚(price_echo)。同一把尺,排序不失效。

⚠️ 打分对象是**事件簇代表**(与 L2 的对象一致),不是每条消息。
⚠️ 本模块零 LLM;灯与判定完全不读这里。
"""
from __future__ import annotations

_SEV_RANK = {"high": 3, "medium": 2, "low": 1}

#: 每个精选区的默认条数(宏观 2-3 / 每标的 2-3;候选不足给实际的,不凑数)。
MACRO_TOP = 3
SYMBOL_TOP = 3


def det_score(e: dict) -> float:
    """确定性重要性分(≈0-10 粗标尺)—— L2 未打分时的回落。

    只用**落库的判定事实**:severity / pool_impact / scope / cross / event_type。
    """
    s = _SEV_RANK.get(str(e.get("severity") or ""), 0) * 2.0        # 0/2/4/6
    pi = e.get("pool_impact") or {}
    if pi.get("symbols"):
        s += 2.0                    # 直接命中个股:最强锚定
    elif pi.get("industries"):
        s += 1.2                    # 行业波及
    if str(e.get("scope") or "") == "macro_policy":
        s += 1.5                    # 宏观(灯准入的第一行)
    cross = int(e.get("cross") or 1)
    if cross > 1:
        s += min(1.0, 0.2 * (cross - 1))    # 多源转载:可信度佐证
    if e.get("event_type") == "price_echo":
        s -= 2.0                    # 价格回声:可看,但几乎不该进精选
    return round(s, 2)


def effective_score(e: dict) -> float:
    """同一把尺:L2 打过分的用 importance×2(5 分 → 10),否则确定性分。"""
    imp = e.get("importance")
    if imp is not None:
        return float(int(imp) * 2)
    return det_score(e)


def pick_reason(e: dict) -> str:
    """"为什么重要"的展示文案:L2 的理由优先,未打分给确定性依据。"""
    if e.get("importance_reason"):
        return str(e["importance_reason"])
    parts = []
    sev = str(e.get("severity") or "")
    if sev:
        parts.append({"high": "高危", "medium": "中度", "low": "轻度"}[sev] + "利空"
                     if e.get("polarity") == "bearish" else
                     {"high": "高影响", "medium": "中等影响", "low": "低影响"}[sev])
    pi = e.get("pool_impact") or {}
    if pi.get("symbols"):
        parts.append("直接命中自选标的")
    elif pi.get("industries"):
        parts.append("波及池内行业")
    if int(e.get("cross") or 1) > 1:
        parts.append(f"{e['cross']} 源转载")
    return "确定性排序(" + " · ".join(parts) + ")" if parts else "确定性排序"


def hits_symbols(e: dict, pool) -> list[str]:
    """该事件命中的**池内标的代码**(与 `workflow.per_symbol_lamp` 同一规则):
    pool_impact.symbols 直接命中;industries 波及该行业下所有池内标的。"""
    pi = e.get("pool_impact") or {}
    syms = set(str(s) for s in (pi.get("symbols") or []))
    ind = set(str(i) for i in (pi.get("industries") or []))
    if ind:
        for s in pool.symbols:
            if set(s.get("sectors") or []) & ind:
                syms.add(str(s.get("symbol")))
    return sorted(syms)


def build_picks(events: list[dict], pool, *,
                macro_top: int = MACRO_TOP, symbol_top: int = SYMBOL_TOP) -> dict:
    """→ 精选载荷。`events` = **列表准入后**的事件簇行(两种载荷路径同一形状)。

    section 是**结构化的**(`kind`/`label`/`n`),标题的视觉形态(路牌/标签)
    由前端渲染 —— 后端不排版。

    返回 `{"sections": [...], "curated_ids": [...], "unscored_n": int}`;
    每个 section = `{"kind": "macro"|"symbol", "label", "n", "symbol"?,
                     "events": [事件簇行(带 pick_reason)]}`。
    """
    for e in events:
        e["hits_symbols"] = hits_symbols(e, pool)

    sections: list[dict] = []
    curated_ids: list[int] = []

    # ---- ① 宏观与政策(§3.4 第一行:全部进列表 → 这里只留最重要的)----
    macro = sorted((e for e in events if str(e.get("scope") or "") == "macro_policy"),
                   key=effective_score, reverse=True)[:macro_top]
    if macro:
        for e in macro:
            e["pick_reason"] = pick_reason(e)
        sections.append({"kind": "macro", "label": "宏观与政策",
                         "n": len(macro), "events": macro})
        curated_ids += [int(e["representative_id"]) for e in macro]

    # ---- ② 每只命中的池内标的 ----
    sym_rows: list[tuple[float, dict]] = []
    for s in pool.symbols:
        sym = str(s.get("symbol"))
        hit = sorted((e for e in events if sym in (e.get("hits_symbols") or [])),
                     key=effective_score, reverse=True)
        if not hit:
            continue                              # 没命中 → 不出 section(不凑数)
        top = hit[:symbol_top]
        for e in top:
            e["pick_reason"] = pick_reason(e)
        name = s.get("name") or sym
        sym_rows.append((effective_score(top[0]),
                         {"kind": "symbol", "symbol": sym,
                          "label": f"{name}({sym})" if name else sym,
                          "n": len(top), "events": top}))
        curated_ids += [int(e["representative_id"]) for e in top]
    # 影响最大的标的排前面
    for _score, sec in sorted(sym_rows, key=lambda p: -p[0]):
        sections.append(sec)

    return {"sections": sections, "curated_ids": curated_ids,
            "unscored_n": sum(1 for e in events if e.get("importance") is None)}
