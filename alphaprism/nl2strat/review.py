# free signals: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""R8-1 四轴确定性复核(§9.1):零 LLM 的"漏/加/方向/数字"对账。

设计纪律(§9.1 决议):
- 确定性为主,LLM 只兜可疑块——本模块全程零 LLM 调用;
- 宁漏不误:查不了的(词表外说法/无方向词)一律不报,绝不误伤;
- 证据逐字:片段必须逐字出自原话(空格归一后子串),否则降级不参与对账;
- 数字对账只认 %(百分比)与 N日(窗口)两类数字,推导规则按条件语义
  (止损8%→multiplier 0.92 = 1-8/100)。
"""
from __future__ import annotations

import re

from .contracts import ErrCode, Fragment, IntentSpec, StratError

_WS_RE = re.compile(r"\s+")
_SYMBOL_RE = re.compile(r"(?<!\d)\d{6}(?!\d)")
_DATEISH_RE = re.compile(r"\d{4}[-/年]|^\d{4}$")
_NUM_CTX_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(%|日)")
_DIGITS_RE = re.compile(r"\d+(?:\.\d+)?")

# 方向词(价格向+量能向;量能词随 R8-4 一并入表)
_DOWN_WORDS = re.compile(r"跌破|低于|回落|回调|回撤|下跌|跌幅|回踩|缩量|下穿|跌回")
_UP_WORDS = re.compile(r"突破|高于|上穿|站上|涨破|反弹|涨|放量|升破")
_NEGATORS = ("不", "未", "没", "假")      # 「不低于」「未跌破」「假突破」≠方向词——否定前缀不计


def _dir_hit(text: str, pattern: re.Pattern) -> bool:
    """方向词命中(否定感知):匹配词紧邻两字符内有不/未/没 → 该次出现不计。

    宁漏不误:s03 实测「成交量**不低于**20日均量1.5倍」里的"低于"子串
    把上行表述误判成下行,烧掉整轮修复预算。"""
    for m in pattern.finditer(text):
        pre = text[max(0, m.start() - 2):m.start()]
        if not any(c in _NEGATORS for c in pre):
            return True
    return False

# 条件族(方向):按注册表类型名显式列出;不在表内 = 中性(不参与方向对账)
_UP_CONDS = {"close_above_series", "cross_above_series", "close_above_ma",
             "recovery_pct", "pos_ok", "kdj_golden_cross", "vol_ratio_above"}
_DOWN_CONDS = {"close_below_series", "close_below_ma", "close_below_rolling",
               "close_below_cost", "pct_drop", "consecutive_down", "panic_drop",
               "drawdown_above", "j_below", "vol_ratio_below"}

# kind 关键词交叉(确定性修正 LLM 的 kind 错标)
_KIND_KEYWORDS: dict[str, tuple[str, ...]] = {
    "stop": ("止损",),
    "take_profit": ("止盈",),
    "exit": ("卖出", "清仓", "离场", "退出"),
    "entry": ("买入", "买进", "建仓", "进场"),
}


def _norm(s: str) -> str:
    return _WS_RE.sub("", str(s or ""))


# ---------------------------------------------------------------- 「且」保真合并

#: 与类连接词(长词在前,防「且」抢先匹配「并且」的子串);「或」类不在此列——
#: "A或B买入" 拆成两条独立规则语义不变,不合并。
_CONJ_WORDS = ("并且", "而且", "同时", "且")
#: 可合并的片段类别(同为 actionable 语义;kind=other 不动,宁漏不误)
_MERGE_KINDS = {"entry", "exit", "stop", "take_profit", "time_exit"}


def merge_conjoined_fragments(spec: IntentSpec, original_text: str) -> list[str]:
    """「且」保真:被 且/并且/同时/而且 连接的同类片段被 LLM 拆散 → 确定性合并(零 LLM)。

    拆散会把『与』变『或』(任一条触发即动作),语义就错了。合并条件(宁漏不误):
    两片段 kind 相同且属可执行语义类,且在原话中逐字连续
    (A+连接词+B 是原话的连续子串,空格归一);合并文本取原话连续跨度。"""
    norm_text = _norm(original_text or "")
    notes: list[str] = []
    changed = True
    while changed:                       # 链式(A且B且C)合并到不再变化为止
        changed = False
        frags = [f for f in spec.fragments if f.text]
        for i in range(len(frags)):
            if changed:
                break
            for j in range(len(frags)):
                if i == j:
                    continue
                a, b = frags[i], frags[j]
                if a.kind != b.kind or a.kind not in _MERGE_KINDS:
                    continue
                for conj in _CONJ_WORDS:
                    span = _norm(a.text) + conj + _norm(b.text)
                    if span in norm_text:
                        notes.append(
                            f"合并被「{conj}」连接的同类片段:{b.fragment_id} 并入 "
                            f"{a.fragment_id}(原话连续:「{span[:40]}」)"
                            "——拆散会把『且』变『或』")
                        a.text = span
                        spec.fragments = [f for f in spec.fragments
                                          if f.fragment_id != b.fragment_id]
                        changed = True
                        break
                if changed:
                    break
    return notes


# ---------------------------------------------------------------- understand 出口

def added_fragments(spec: IntentSpec, original_text: str) -> list[str]:
    """加轴:origin=user_explicit 的片段必须逐字出自原话(空格归一后子串)。
    返回违例 fragment_id 列表。"""
    norm_text = _norm(original_text)
    bad = []
    for f in spec.fragments:
        if f.origin == "user_explicit" and f.text \
                and _norm(f.text) not in norm_text:
            bad.append(f.fragment_id)
    return bad


def uncovered_blocks(original_text: str, fragments: list[Fragment]) -> list[str]:
    """漏轴:原话按标点切块,未被任何片段覆盖、且不是标的/日期槽位的块。

    覆盖判定双向归一子串(块⊆片段 或 片段⊆块,防截取边界差一两个字)。"""
    norm_text = _norm(original_text)
    frag_norms = [_norm(f.text) for f in fragments if f.text]
    out = []
    for blk in re.split(r"[,，。;；、\n]+", original_text or ""):
        nb = _norm(blk)
        if len(nb) < 4:
            continue
        if _SYMBOL_RE.search(nb) or _DATEISH_RE.search(nb):
            continue                       # 标的/时间窗槽位,由专用兜底提取
        if any(nb in fn or fn in nb for fn in frag_norms if fn):
            continue
        out.append(blk.strip())
    return out


def review_kinds(spec: IntentSpec) -> list[str]:
    """kind 关键词交叉:片段文本的关键词与 LLM 标的 kind 冲突时,按关键词
    确定性修正并注记(只修强证据:文本含他类关键词且不含本类关键词)。"""
    notes: list[str] = []
    for f in spec.fragments:
        if f.kind not in _KIND_KEYWORDS:
            continue
        own = any(w in f.text for w in _KIND_KEYWORDS[f.kind])
        if own:
            continue
        for other, words in _KIND_KEYWORDS.items():
            if other == f.kind:
                continue
            if any(w in f.text for w in words):
                notes.append(f"片段 {f.fragment_id} 分类修正:{f.kind}→{other}"
                             f"(关键词证据:{f.text[:30]})")
                f.kind = other
                break
    return notes


def review_understand(spec: IntentSpec, original_text: str) -> tuple[list[str], list[str]]:
    """understand 出口五轴复核(零 LLM)。返回 (notes, unused_blocks)。

    - 且保真:被「且/并且/同时」连接的同类片段被拆散 → 确定性合并(拆散=且变或);
    - 加轴违例:片段降级 kind=other(不参与对账/装配)+ 注记——核验不通过≠丢弃,
      spec 留痕可审计;若它是唯一语义片段,下游 q_semantics 自然追问;
    - 漏轴:未覆盖块注记(呈现于技术日志;澄清卡路由属 R8-3);
    - kind 交叉:确定性修正。
    """
    notes = merge_conjoined_fragments(spec, original_text)
    for fid in added_fragments(spec, original_text):
        f = next(x for x in spec.fragments if x.fragment_id == fid)
        notes.append(f"片段 {fid} 非原话逐字,降级不参与对账:「{f.text[:40]}」")
        f.kind = "other"
    notes += review_kinds(spec)
    unused = uncovered_blocks(original_text, spec.fragments)
    for blk in unused:
        notes.append(f"原话这段未映射到规则(如是策略意图请修改/补充):「{blk[:40]}」")
    return notes, unused


# ---------------------------------------------------------------- 草稿级对账

def _iter_conds(node: dict) -> list[dict]:
    """平铺信号条件(含 and/or 嵌套)。"""
    out: list[dict] = []
    for c in (node.get("conds") or []):
        if not isinstance(c, dict):
            continue
        out.append(c)
        if c.get("type") in ("and", "or") and isinstance(c.get("conds"), list):
            out.extend(_iter_conds(c))
    return out


def _number_pool(conds: list[dict]) -> set[float]:
    """片段实现参数里的全部数字面量 + 推导(止损8%→multiplier 0.92→8)。"""
    pool: set[float] = set()

    def add(v) -> None:
        try:
            pool.add(round(float(v), 4))
        except (TypeError, ValueError):
            pass

    for c in conds:
        for v in c.values():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                add(v)
            elif isinstance(v, str):
                for d in _DIGITS_RE.findall(v):
                    add(d)
        m = c.get("multiplier")
        if isinstance(m, (int, float)) and 0 < m < 1:
            add(round(100 * (1 - m), 2))       # 0.92 → 8(百分比止损口径)
        # 量能阈值推导(R8-4):threshold 是"倍数",用户口径有三种——
        # 倍数本身(0.7倍/1.5倍)、占均量百分比(80%→0.8)、超出百分比(高于均量
        # 50%→1.5)。推导只扩池(宁漏不误):真漂移的方向/对象仍由其他轴把关。
        t = c.get("threshold")
        if c.get("type") in ("vol_ratio_above", "vol_ratio_below") \
                and isinstance(t, (int, float)) and not isinstance(t, bool):
            add(round(t * 100, 2))             # 0.8 → 80
            if t > 1:
                add(round((t - 1) * 100, 2))   # 1.5 → 50
    return pool


def audit_draft_semantics(spec: IntentSpec, draft) -> list[StratError]:
    """方向反轴 + 数字错轴(确定性,SEMANTIC_DRIFT/repair 路由,修复子循环可解)。

    - 方向:片段文本方向词(跌系/涨系)与该片段全部实现条件的方向族冲突 → 报;
      无方向词、条件混族、条件全中性 → 不报(宁漏不误);
    - 数字:片段文本里的 %(百分比)/N日(窗口)数字必须落在实现参数数字池
      (含 multiplier→百分比推导、ref/类型名内嵌数字如 prev20_high→20)。
    """
    errors: list[StratError] = []
    for f in spec.semantic_fragments():
        idxs = draft.indexes_of_fragment(f.fragment_id)
        if not idxs:
            continue                           # 缺映射由 reconcile 负责
        conds: list[dict] = []
        for i in idxs:
            conds.extend(_iter_conds(draft.signals()[i]))
        if not conds:
            continue
        types = {c.get("type") for c in conds}
        up_types, down_types = types & _UP_CONDS, types & _DOWN_CONDS
        text = f.text
        up_hit, down_hit = _dir_hit(text, _UP_WORDS), _dir_hit(text, _DOWN_WORDS)
        if up_types and not down_types and down_hit and not up_hit:
            errors.append(StratError(
                code=ErrCode.SEMANTIC_DRIFT, where=f"fragment:{f.fragment_id}",
                msg=f"确定性对账[direction]:片段「{text[:30]}」是下行表述,"
                    f"实现条件全是上行族({sorted(up_types)})"))
        elif down_types and not up_types and up_hit and not down_hit:
            errors.append(StratError(
                code=ErrCode.SEMANTIC_DRIFT, where=f"fragment:{f.fragment_id}",
                msg=f"确定性对账[direction]:片段「{text[:30]}」是上行表述,"
                    f"实现条件全是下行族({sorted(down_types)})"))
        pool = _number_pool(conds)
        for m in _NUM_CTX_RE.finditer(text):
            val = float(m.group(1))
            if not any(abs(val - p) < 0.05 for p in pool):
                errors.append(StratError(
                    code=ErrCode.SEMANTIC_DRIFT, where=f"fragment:{f.fragment_id}",
                    msg=f"确定性对账[number]:片段「{text[:30]}」的 {m.group(0)}"
                        f" 未落在实现参数里(现:{sorted(pool)})"))
    return errors
