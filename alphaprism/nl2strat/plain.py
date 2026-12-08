# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""nl2strat 规则树 → 白话渲染(共用层)。

**为什么独立成模块**:这套渲染原先住在 `web/nl2strat.py`,但 `planner/strategy_live.py`
(盘中执行用户策略)也要用同一套白话,把「你的策略『跌破成本8%清仓』」这句话
从规则树里渲染出来。若 planner 反向 import web 会形成层环(且 web 顶层依赖
flask),故提到此处由两侧共同 import。

**单一事实源**:条件白话模板 = `_COND_CN`;序列中文名 = `vocabulary.SERIES_CN`。
注册表新增未映射类型降级为 `type(参数)` 直陈,不猜中文(与原实现一致)。

渲染永远只描述规则树本身,不引入任何模型推断——这是「系统复述用户规则 ≠ 荐股」
这条合规姿态的技术前提。
"""
from __future__ import annotations

import re

from .vocabulary import SERIES_CN

#: 条件类型 → 白话模板(R3 渲染层映射;{ref} 走 SERIES_CN 中文,前置信号引用
#: 走「原话规则」标签;注册表新增未映射类型降级为 type(参数) 直陈,不猜中文)。
COND_CN = {
    "cross_above_series": "收盘上穿{ref}",
    "close_above_series": "收盘站上{ref}",
    "close_below_series": "收盘跌破{ref}",
    "close_above_ma": "收盘高于{ref}",
    "close_below_ma": "收盘低于{ref}",
    "close_below_rolling": "收盘跌破{ref}",
    "vol_ratio_above": "放量:当日量≥{ref}×{threshold}",
    "vol_ratio_below": "缩量:当日量≤{ref}×{threshold}",
    "adx_above": "趋势强度(ADX)高于{threshold}",
    "kdj_golden_cross": "KDJ低位金叉(K上穿D)",
    "j_below": "KDJ J值低于{threshold}",
    "days_since": "距{since}触发已过{ge}~{le}个交易日",
    "after_signal": "在前置信号{ref}触发后",
    "layers_held": "当前有持仓",
    "layers_any": "任一层有持仓",
    "layers_empty": "当前空仓",
    "pct_drop": "单日跌幅≥{threshold}%",
    "consecutive_down": "连续{n}根阴线",
    "drawdown_above": "自{ref}高点回撤≥{threshold}%",
    "close_below_cost": "收盘≤持仓成本×{multiplier}",
    "hold_days_ge": "已持有≥{days}个交易日",
    "recovery_pct": "自入场后高点回撤修复{pct}%后止盈",
    "ma_spread_below": "短中期均线粘合(5/10/20日均线收拢)",
    "panic_drop": "单日恐慌急跌(跌幅≥1.5×ATR波幅)",
    "pos_ok": "现价贴近近一年低点(位置到位)",
}

#: 片段种类 → 白话标签(与 contracts.FRAGMENT_KINDS 对齐)。
#: 前端 `app.js:n2sKindLabel` 是同一张表的独立副本——前端不 import Python,
#: 两边字面量一致即可;改动时两边同改。
KIND_LABELS = {
    "entry": "买入",
    "exit": "卖出/清仓",
    "stop": "止损",
    "take_profit": "止盈",
    "time_exit": "时间退出",
    "other": "规则",
}

#: web 层历史私有名(别名保兼容,避免既有测试与调用点失效)
_COND_CN = COND_CN


def ref_cn(v) -> str:
    """序列名 → 中文口径(SERIES_CN 首别名;不在表内如实显原名)。"""
    s = str(v)
    return SERIES_CN[s][0] if s in SERIES_CN else s


def num_cn(v) -> str:
    """参数数值展示:整值浮点去小数尾(10.0%→10%);其余原样。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    return str(int(f)) if f.is_integer() else str(v)


def cond_plain(cond: dict, sig_label) -> str:
    """单条件 → 一句白话(and/or 递归展开;缺省可选参数连同连接符去掉)。"""
    t = str(cond.get("type") or "")
    if t in ("and", "or"):
        joiner = " 且 " if t == "and" else " 或 "
        parts = [cond_plain(c, sig_label) for c in (cond.get("conds") or [])
                 if isinstance(c, dict)]
        return joiner.join(p for p in parts if p)
    tpl = COND_CN.get(t)
    if tpl is None:
        kv = ",".join(f"{k}={num_cn(v)}" for k, v in sorted(cond.items())
                      if k not in ("type", "path", "conds"))
        return f"{t}({kv})" if kv else (t or "(空条件)")
    out = tpl
    for k, v in cond.items():
        if k in ("type", "path", "conds"):
            continue
        if k in ("since", "ref") and t in ("after_signal", "days_since"):
            sv = sig_label(str(v))          # 前置信号 → 「原话规则」
        elif k == "ref":
            sv = ref_cn(v)
        else:
            sv = num_cn(v)
        out = out.replace("{" + k + "}", str(sv))
    return re.sub(r"[~×]?\{[a-z_]+\}", "", out)


def action_plain(act) -> str:
    """信号动作 → 用户语言(P0 单层:buy=买入,sell=清仓;pct_of_full 折算仓位)。"""
    if not isinstance(act, dict) or not act:
        return ""
    if "buy" in act:
        try:
            p = float(act.get("pct_of_full"))
        except (TypeError, ValueError):
            p = None
        if p is not None and p >= 100:
            return "全仓买入"
        if p is not None and p > 0:
            return f"买入(约{p:g}%仓)"
        return "买入"
    if "sell" in act:
        return "清仓卖出"
    return ",".join(f"{k}={v}" for k, v in sorted(act.items()))


def cond_list_of(sig: dict) -> list[dict]:
    """信号 → 条件列表(显式 conds;平铺单条件归一,与引擎 _signal_conds 同口径)。"""
    conds = sig.get("conds")
    if isinstance(conds, list) and conds:
        return [c for c in conds if isinstance(c, dict)]
    flat = {k: v for k, v in sig.items()
            if k not in ("id", "action", "conds", "type")}
    if sig.get("type") and sig.get("type") not in ("and", "or"):
        flat["type"] = sig["type"]
        return [flat]
    return []


def signal_conds_tri(sig: dict) -> list[dict]:
    """信号 → 条件列表,归一为单层 and(与 strategy_v2._signal_conds 同口径)。"""
    return cond_list_of(sig)