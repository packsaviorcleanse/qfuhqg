# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""P2 Workflow 判定:**零 LLM**。Agent 的输出进来,确定性规则做最终判定。

**硬边界(§一)**:本模块**不 import `llm`**。这条由单测用 `ast` 扫源码断言
——"Workflow 只做决定,不做理解"必须是**结构上**成立,不是口头约定。

职责(§2.5–§2.8):
  ① 自洽性检查(7 项,无条件跑)      —— 防幻觉的唯一前置闸门
  ② 事件键派生 + 跨批合并             —— 命中数的计数单位
  ③ 准入(灯 / 列表)                 —— §3.3 准入表
  ④ 灯色合成 + 覆盖率检查             —— 含"数据不可用 → 灰灯"那个 bug 的修法
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .contract import (
    EVENT_TYPE, POLARITY, SEVERITY, STOP_FINALIZED, BatchResult, LabelItem,
    PoolView, derive_event_key, event_key_text,
)
from .normalize import UNKNOWN

#: 覆盖率下限(**占位初值**,目标形态 §十 #7 的结论是"先只记录 + 展示,不定硬阈值")。
#: 代码需要一个初值(否则 `compose_lamp` 写不下去),但**验收不接受它当定论**。
#: 取 0.5:低于此值意味着过半消息未分析,此时"没发现利空"完全不可信,宁可灰灯。
COVERAGE_FLOOR = 0.5

#: 灯色。
LAMP_RED, LAMP_YELLOW, LAMP_GREEN, LAMP_GRAY = "red", "yellow", "green", "gray"

#: 灰灯的文案。**这是修掉 `compose_state([]) → green` 那个 bug 的地方**:
#: 数据缺失被表达成"没有风险"是最危险的一种失败方向(A.2)。
#: (hint 末尾不加句号——它是面板里的短句,后面紧跟别的小字,句号显冗余)
GRAY_TEXT = {"name": "数据不可用", "hint": "本次未能取得完整判断依据，请勿据此放宽纪律"}
STATE_TEXT = {
    LAMP_GREEN:  {"name": "今日正常", "hint": "无干扰，按计划执行"},
    LAMP_YELLOW: {"name": "今日谨慎", "hint": "有干扰，少动不追涨"},
    LAMP_RED:    {"name": "今日警惕", "hint": "风险高，只守仓，止损照旧"},
}

DIRECTION = {"bullish": "up", "bearish": "down", "neutral": "flat"}

#: 事件类型的中文名(依据展示用;与 prompts.EVENT_TYPE_CN 同源,此处只留短名)。
EVENT_TYPE_SHORT = {
    "monetary_policy": "货币政策", "fiscal_policy": "财政政策",
    "regulatory_action": "监管处罚", "sanction": "制裁", "tariff": "关税",
    "corporate_earnings": "公司财报", "mna": "并购", "product_launch": "产品发布",
    "contract_order": "合同订单", "equity_change": "股权变动",
    "rating_change": "评级变动", "geopolitics": "地缘政治",
    "data_release": "数据发布", "price_echo": "价格播报", "other": "其他",
}

#: 未覆盖原因分类(§4.3 的五个入口)。`skipped` 也归入"前序批次失败"。
UNCOVERED_REASONS = {
    STOP_FINALIZED: "finalized_but_incomplete",   # ★ 目标达成假阳性
    "steps_exhausted": "circuit_breaker",
    "batch_calls_exhausted": "batch_cap",
    "calls_exhausted": "total_cap",
    "output_invalid": "parse_failure",
    "skipped": "upstream_failure",
}


# ================================================================ ① 自洽性检查

#: 消歧探针:命中 → 说明该标签**可能违反消歧优先级**(告警,不硬拒)。
#: 正则与 `prompts.DISAMBIGUATION_RULES[*]["probe"]` 同源,但此处独立编译,
#: 避免 workflow 反向依赖 prompts 的渲染逻辑(两者都由单测锁住一致性)。
def _compile_probes() -> list[dict]:
    from .prompts import DISAMBIGUATION_RULES
    out = []
    for r in DISAMBIGUATION_RULES:
        p = r["probe"]
        out.append({"event_type": p["event_type"], "expect": p["expect"],
                    "re": re.compile(p["pattern"]),
                    "rule": f"{r['left']} vs {r['right']}: {r['rule']}"})
    return out


_PROBES = _compile_probes()


def check_self_consistency(item: LabelItem, text: str = "") -> list[str]:
    """7 项自洽性检查(§2.6)。**无条件跑,不由 Agent 决定是否执行。**

    返回违规项列表(空 = 通过)。性质是**廉价的确定性校验**——防幻觉,不是判对错。

    ★ **L1/L2 拆分后的适配(2026-09-27)**:L1 产出**没有 `entities`**(那是 L2 增强),
    所以 ①③ 两项对"无 entities"的条目**退化为用 `actor` 判**,而不是一律报违规 ——
    否则每条 L1 标签都会被打上假违规,`inconsistent` 直接变噪声。
    """
    bad: list[str] = []
    has_company = any(e.type == "company" for e in item.entities)
    has_actor = (bool(str(getattr(item, "actor", "") or "").strip())
                 or any(e.role == "actor" for e in item.entities))

    # ① scope=company 须有 type=company 实体;L1(无 entities)退化为"须有 actor"
    if item.scope == "company":
        if item.entities:
            if not has_company:
                bad.append("scope_company_without_company_entity")
        elif not has_actor:
            bad.append("scope_company_without_actor")
    # ② polarity≠neutral 须能说出传导渠道
    if item.polarity != "neutral" and not item.transmission:
        bad.append("polarity_without_transmission")
    # ③ 有事件键须有主体(L1 的 `actor` 或 L2 的 role=actor 实体,**任一即可**)
    if item.polarity != "neutral" and not has_actor:
        bad.append("event_key_without_actor")
    # ④ price_echo 与 scope 一致(价格播报没有公司事件)
    if item.event_type == "price_echo" and item.scope == "company":
        bad.append("price_echo_scope_company")
    # ⑤ price_echo 不得进灯 —— 由 `admit_to_lamp` 强制,此处只标一致性
    if item.event_type == "price_echo" and item.severity == "high":
        bad.append("price_echo_high_severity")
    # ⑥ event_type 须符合消歧优先级(正则探针)
    if text:
        for p in _PROBES:
            if item.event_type == p["event_type"] and p["re"].search(text):
                bad.append(f"disambiguation_suspect:{p['event_type']}->{p['expect']}")
                break
    # ⑦ actor 归一化须为最长匹配 —— 计数项,不在此判定(见 normalize 的 meta)
    return bad


# ================================================================ ② 事件与合并


@dataclass
class Event:
    """归并后的**事件簇** —— 灯的命中计数单位(§3.3)。"""
    actor_id: str
    direction: str
    event_type: str
    severity: str
    polarity: str
    scope: str
    member_ids: list[int] = field(default_factory=list)
    representative_id: int = 0
    event_label: str = ""
    status: str = "merged"            # merged | pending_arbitration
    admit_lamp: bool = False
    admit_list: bool = True
    merge_log: list[str] = field(default_factory=list)
    inconsistent: list[str] = field(default_factory=list)
    pool_impact: dict = field(default_factory=dict)

    @property
    def key(self) -> tuple:
        return (self.actor_id, self.direction, self.event_type)

    @property
    def key_text(self) -> str:
        return event_key_text(self.key)

    @property
    def n_members(self) -> int:
        return len(self.member_ids)


_SEV_ORDER = {"high": 3, "medium": 2, "low": 1}


def _severest(events: list[Event]) -> str:
    return max((e.severity for e in events), key=lambda s: _SEV_ORDER.get(s, 0))


def admit_to_lamp(event: Event) -> bool:
    """§3.3 准入表。灯的定位:**覆盖宏观利空 + 锚定自选池**。

    两者由**同一张表**定义,不存在"是否保留全市场敏感度"的二选一(§3.3 / A.10.2)。
    """
    if event.polarity != "bearish":
        return False                                  # 利好/中性不进灯
    if event.event_type == "price_echo":
        return False                                  # ★ 价格播报不进灯(A.5.2)
    if event.status == "pending_arbitration":
        return False                                  # 待仲裁的不进灯(不确定就不动)
    if event.scope == "macro_policy":
        return True                                   # 宏观利空:不管是否波及池内
    pi = event.pool_impact or {}
    return bool(pi.get("industries") or pi.get("symbols"))   # 行业/公司:须锚定池内


def admit_to_list(event: Event) -> bool:
    """§3.4 准入表:列表 = 宏观与政策类全部 + 自选池相关的行业/公司类。"""
    if event.scope == "macro_policy":
        return True
    pi = event.pool_impact or {}
    return bool(pi.get("industries") or pi.get("symbols"))


def merge_events(items: list[LabelItem], actor_map: dict[int, tuple[str, dict]],
                 texts: dict[int, str] | None = None) -> tuple[list[Event], list[dict]]:
    """跨批合并:按**事件键**做确定性匹配(§3.1)。**不基于自由文本 topic_label。**

    | 情形 | 动作 |
    |---|---|
    | 事件键完全匹配 | 合并 |
    | 部分匹配(仅 actor + event_type 同,方向不同) | 标 `pending_arbitration` |
    | **方向冲突(加息 vs 降息)** | **绝不合并** |
    | `actor_id == unknown` | **不参与合并** |

    ⚠️ **已知问题(2026-09-28 实测,尚未改)**:`(actor_id, direction, event_type)`
    这个键对**粗类型**太宽 —— 实测一次 1,290 条的全窗里,成员≥3 的已解析桶有
    **23 个,23 个全是"混桶"**(成员两两文本相似度中位 0.00–0.12):
    `UK|flat|other` 把"警察服务局/移民改革/难民安置/边境管控/空军基地逮捕"并成
    一个"事件";`US|flat|other` 把"财长任命/美国运通/夏威夷火山/参议院选举"并成
    `一个`。而 `_severest` 让簇的严重度取**成员最大值** → 会产生
    `severity=high` 但 `polarity=neutral` 这种自相矛盾的簇(灯会忽略它)。
    影响面(离线对拍):收紧为"同三元组 **且** 文本近重复才合并"后
    事件 1,140→1,288、命中 31→37、`medium_n` 17→21,**灯色不变(red)**;
    阈值在 0.2–0.85 之间结果完全一致(说明这些桶里几乎没有真近重复)。
    → 是**计数口径与证据可信度**的问题,不是灯色问题。详见性能排查文档 §16。

    返回 `(events, merge_log)`。
    """
    texts = texts or {}
    events: list[Event] = []
    by_key: dict[tuple, Event] = {}
    # 同 (actor, event_type) 但方向不同的组 → 待仲裁
    partial: dict[tuple, list[Event]] = {}
    log: list[dict] = []

    for it in items:
        actor_id, meta = actor_map.get(it.id, (UNKNOWN, {}))
        direction = DIRECTION.get(it.polarity, "flat")
        bad = check_self_consistency(it, texts.get(it.id, ""))
        ev = Event(
            actor_id=actor_id, direction=direction, event_type=it.event_type,
            severity=it.severity, polarity=it.polarity, scope=it.scope,
            member_ids=[it.id], representative_id=it.id,
            event_label=it.event_label or "", inconsistent=bad,
            pool_impact={"industries": list(it.pool_impact.industries),
                         "symbols": list(it.pool_impact.symbols)},
        )
        if actor_id == UNKNOWN:
            # ★ unknown **不参与合并** —— 否则所有 unknown 会并成一个事件(假合并)
            ev.merge_log.append("actor=unknown → 独立成簇,不参与跨批合并")
            events.append(ev)
            continue
        key = (actor_id, direction, it.event_type)
        hit = by_key.get(key)
        if hit is None:
            by_key[key] = ev
            events.append(ev)
            partial.setdefault((actor_id, it.event_type), []).append(ev)
            continue
        hit.member_ids.extend(ev.member_ids)
        hit.severity = _severest([hit, ev])
        hit.inconsistent = sorted(set(hit.inconsistent) | set(ev.inconsistent))
        for k in ("industries", "symbols"):
            hit.pool_impact[k] = sorted(set(hit.pool_impact.get(k) or [])
                                        | set(ev.pool_impact.get(k) or []))
        hit.merge_log.append(f"并入 message_id={it.id}(事件键完全匹配)")
        log.append({"event_key": event_key_text(key), "merged": it.id,
                    "into_representative": hit.representative_id, "why": "exact"})

    # 部分匹配 → 待仲裁。**方向冲突绝不合并**(加息 vs 降息)。
    for (actor_id, etype), group in partial.items():
        dirs = {e.direction for e in group}
        if len(dirs) <= 1:
            continue
        for e in group:
            e.status = "pending_arbitration"
            e.merge_log.append(
                f"同主体同事件类型但方向冲突({sorted(dirs)})→ 待仲裁,不合并")
            log.append({"event_key": e.key_text, "status": "pending_arbitration",
                        "why": f"direction_conflict:{sorted(dirs)}"})

    for ev in events:
        ev.admit_lamp = admit_to_lamp(ev)
        ev.admit_list = admit_to_list(ev)
    return events, log


# ================================================================ ③ 灯色合成


def compose_lamp(events: list[Event], *, degraded: bool = False,
                 coverage: float = 1.0, data_unavailable: bool = False,
                 fallback_used: bool = False) -> dict:
    """灯色合成(§3.3 + §2.7)。**灰灯的结构性触发源**:

    | 触发源 | 含义 |
    |---|---|
    | `data_unavailable` | 采集全失败 / 陈旧(§1.3) |
    | `coverage < COVERAGE_FLOOR` | 覆盖率不足(§4.3) |
    | `fallback_used` | 关键词兜底被触发(Agent 挂了) |

    ⚠️ **判据粒度从"批次"改为"覆盖率"(2026-09-29,§4⑤/§7.4 实测驱动)**:
    `degraded`(某批没跑完)**不再整盏走灰** —— 覆盖率达标时局部批次失败
    **只标注**(写进 `reasons`,灯色照常合成)。§7.4 的实测:2/24 批出状况、
    覆盖率 99.5%,旧判据整盏走灰、`lamp_hits=[]` → 66 分钟的产出不可用。
    "不知道就说不知道"不变:丢 0.5% 的消息不算"不知道";
    拿不到数据、兜底词表、覆盖率不足,才算。

    ⚠️ 这是修掉 `compose_state([]) → green「今日正常」` 的地方**(A.2):
    数据缺失被表达成"没有风险"是最危险的一种失败方向。

    **命中数按"事件"计,不按"消息"计**(A.10.1):`events` 是**归并后**的事件簇,
    同一事件的近重复措辞只算 1 次命中——否则"中危 ≥2"会被重复报道虚增出**假黄灯**。
    """
    reasons: list[str] = []
    if data_unavailable:
        reasons.append("数据不可用")
    if fallback_used:
        reasons.append("分析降级")
    if coverage < COVERAGE_FLOOR:
        reasons.append(f"覆盖率不足({coverage:.0%})")
    if degraded:
        # 局部批次降级:**只标注,不改灯色**。灰灯时它补充结构性原因;
        # 非灰灯时它单独成行(前端「降级原因」位渲染,诚实可见)。
        reasons.append("部分批次未跑完" if reasons
                       else "部分批次未跑完(覆盖率达标,仅标注)")
    if data_unavailable or fallback_used or coverage < COVERAGE_FLOOR:
        return {"level": LAMP_GRAY, "name": GRAY_TEXT["name"],
                "hint": GRAY_TEXT["hint"], "reasons": reasons,
                "evidence": [], "hits": [], "bonus": {}, "per_symbol": [],
                "coverage": round(coverage, 4), "hits_n": 0}

    hits = [e for e in events if e.admit_lamp]
    high = [e for e in hits if e.severity == "high"]
    medium = [e for e in hits if e.severity == "medium"]
    if high:
        level = LAMP_RED
    elif len(medium) >= 2:
        # ⚠️ 阈值 ≥2 是 **v1 暂定**,待验证账单校准(A.10.2)——不是已定参数
        level = LAMP_YELLOW
    else:
        level = LAMP_GREEN
    st = STATE_TEXT[level]
    return {
        "level": level, "name": st["name"], "hint": st["hint"],
        "reasons": reasons,           # 非灰灯时只可能是 degraded 的标注(可为空)
        "evidence": evidence_lines(hits),
        "hits": [event_brief(e) for e in hits],
        "bonus": {"利好": sum(1 for e in events if e.polarity == "bullish"),
                  "中性": sum(1 for e in events if e.polarity == "neutral")},
        "per_symbol": [],
        "coverage": round(coverage, 4),
        "hits_n": len(hits),
        "medium_n": len(medium),
        "high_n": len(high),
    }


def event_brief(e: Event) -> dict:
    return {"event_key": e.key_text, "actor_id": e.actor_id, "direction": e.direction,
            "event_type": e.event_type, "event_type_cn": EVENT_TYPE_SHORT.get(e.event_type),
            "severity": e.severity, "polarity": e.polarity, "scope": e.scope,
            "event_label": e.event_label, "member_ids": list(e.member_ids),
            "representative_id": e.representative_id, "n_messages": e.n_members,
            "status": e.status, "inconsistent": list(e.inconsistent),
            "pool_impact": e.pool_impact,
            # ★ 准入判定要**落库**(2026-09-29,只读回放是第一个读者):
            #   缺了它,`persist_events` 写出的 `news_event.admit_lamp` 恒为 0 ——
            #   "当时哪些事件进了灯"在库里永远查不到。
            "admit_lamp": bool(e.admit_lamp)}


def evidence_lines(hits: list[Event]) -> list[str]:
    """灯的依据行:按 (事件类型, 严重级) 聚合,**按事件计**。"""
    agg: dict[tuple[str, str], list[Event]] = {}
    for e in hits:
        agg.setdefault((e.event_type, e.severity), []).append(e)
    lines = []
    for (etype, sev), evs in sorted(agg.items(),
                                    key=lambda kv: -_SEV_ORDER.get(kv[0][1], 0)):
        cn = EVENT_TYPE_SHORT.get(etype, etype)
        actors = sorted({e.actor_id for e in evs})
        n_ev, n_msg = len(evs), sum(e.n_members for e in evs)
        extra = f"·{n_msg}条消息" if n_msg > n_ev else ""
        lines.append(f"利空·{'高危' if sev == 'high' else '中度' if sev == 'medium' else '轻度'}"
                     f"「{cn}」×{n_ev}事件{extra}({'/'.join(actors)})")
    return lines


def per_symbol_lamp(pool: PoolView, events: list[Event]) -> list[dict]:
    """标的行:**池内每只标的一枚小灯**(§5.2),即使没有消息命中——那是绿灯。

    数据源改为 `pool_impact`(**确定性**),不再用文本匹配
    (现行 `_per_symbol_labels` 用 `_theme_grams` + `core_txt_inside` 做粗匹配)。
    """
    levels: dict[str, str] = {}
    hits: dict[str, list[str]] = {}
    for e in events:
        if e.polarity != "bearish" or e.event_type == "price_echo":
            continue
        if e.status == "pending_arbitration":
            continue
        pi = e.pool_impact or {}
        # 行业命中 → 波及该行业下的所有池内标的;标的命中 → 只波及它自己
        syms = set(pi.get("symbols") or [])
        for s in pool.symbols:
            if set(s.get("sectors") or []) & set(pi.get("industries") or []):
                syms.add(str(s.get("symbol")))
        for sym in syms:
            cur = levels.get(sym, "green")
            if _SEV_ORDER.get(e.severity, 0) > _SEV_ORDER.get(cur, 0):
                levels[sym] = e.severity
            hits.setdefault(sym, []).append(EVENT_TYPE_SHORT.get(e.event_type, e.event_type))
    out = []
    for s in pool.symbols:
        sym = str(s.get("symbol"))
        sev = levels.get(sym, "green")
        out.append({"symbol": sym, "name": s.get("name") or "",
                    "level": {"high": "red", "medium": "yellow"}.get(sev, "green"),
                    "hits": sorted(set(hits.get(sym) or []))})
    return out


# ================================================================ ④ 覆盖率


def coverage_check(all_ids: set[int], batch_results: list[BatchResult]) -> dict:
    """覆盖率检查(§2.8)。**这是"自我报告不可信"的解法**:

    Agent 说"全处理完了"不算数,**列出 ID 才算**。Workflow 拿它与输入集做确定性比对。
    **这是记账,不是投票**,成本几乎为零。

    `uncovered_reason` 用**优先级**归类(一个批次的停法可能同时匹配多个入口,
    取最能解释"为什么没覆盖"的那个):

    1. **批次划分遗漏** —— 某个输入 id **从未出现在任何批次的输入切片里**。
       这是切分/采集侧的 bug,不是模型行为,必须最先暴露。
    2. **目标达成假阳性** —— 该批自称 `finalized`,**但它自己那批还有缺口**。
       判据用 `BatchResult.input_ids`(**本批切片**),不是全局输入集:否则
       "别的批没跑完"会被误判成本批的假阳性 → **归因错误、看板失真**。
    3. 其余按停法归类。
    """
    processed = {i for br in batch_results for i in br.processed_ids}
    uncovered = all_ids - processed
    reasons: list[str] = []
    false_positives: list[str] = []
    batched: set[int] = set()
    for br in batch_results:
        batched |= set(br.input_ids)
        if br.false_positive:
            false_positives.append(br.batch_id)
            reasons.append("finalized_but_incomplete")
        elif br.missing_ids():
            reasons.append(UNCOVERED_REASONS.get(br.stop_reason, br.stop_reason or "unknown"))
    never_batched = sorted(all_ids - batched) if batched else []
    if never_batched:
        reasons.append("partition_gap")
    order = ["partition_gap", "finalized_but_incomplete", "circuit_breaker", "batch_cap",
             "total_cap", "parse_failure", "upstream_failure"]
    reason = next((r for r in order if r in reasons), "unknown") if uncovered else ""
    return {
        "ratio": (len(processed & all_ids) / len(all_ids)) if all_ids else 1.0,
        "processed_count": len(processed & all_ids),
        "total": len(all_ids),
        "uncovered_ids": sorted(uncovered),
        "uncovered_reason": reason,
        "reasons_all": sorted(set(reasons)),
        "false_positive_batches": false_positives,
        "never_batched_ids": never_batched,
    }


def classify_uncovered(coverage: dict) -> str:
    """未覆盖原因 → 中文说明(看板与灯文案用)。"""
    return {
        "": "",
        "partition_gap": "批次划分遗漏(输入未进入任何批次)",
        "finalized_but_incomplete": "模型自认为做完,实际漏了",
        "circuit_breaker": "步数熔断(参数失配的信号)",
        "batch_cap": "某批反复深挖被掐",
        "total_cap": "全批次调用上限耗尽",
        "parse_failure": "输出解析失败",
        "upstream_failure": "前序批次失败后提前终止",
        "unknown": "未归类",
    }.get(coverage.get("uncovered_reason") or "", "")


# ================================================================ 编排入口


def run_workflow(batch_results: list[BatchResult], pool: PoolView,
                 texts: dict[int, str], alias_table: dict, all_ids: set[int], *,
                 data_unavailable: bool = False,
                 fallback_used: bool = False) -> dict:
    """Agent 产出 → 判定结果(灯 + 事件 + 列表 + 覆盖率)。**零 LLM。**

    ⚠️ `all_ids` 是**输入集**(Agent 被喂进去的全部消息 id),**必须由调用方给出**。
    它**不能**用"各批 `processed_ids` 的并集"代替——那等于拿被校验对象的自述当基准,
    覆盖率恒为 100%,**整个检查失效**(这正是 A.8.2「校验的触发条件不能是被校验对象的
    输出」的同类错误)。故此处**必填**,不给默认值。

    `alias_table` 建议传 `normalize.effective_alias_table(cfg, pool)`
    —— 池派生条目让池内主体能参与合并(否则近重复并不掉 → 假黄灯)。
    """
    items = [it for br in batch_results for it in br.items]
    degraded = any(br.degraded for br in batch_results)
    from .normalize import normalize_batch
    actor_map = normalize_batch(items, alias_table)
    events, merge_log = merge_events(items, actor_map, texts)

    coverage = coverage_check(set(all_ids), batch_results)
    lamp = compose_lamp(events, degraded=degraded, coverage=coverage["ratio"],
                        data_unavailable=data_unavailable,
                        fallback_used=fallback_used)
    # ★ **灰灯时标的行一并不产出**(§7.4-②,2026-09-29 修):
    #   `compose_lamp` 灰灯路径返回 `per_symbol: []`,但这里原本**无条件覆盖**,
    #   实测同一份载荷里出现过 gray「数据不可用」+ 化工ETF red 并排 ——
    #   「今天数据不可用、别据此放宽纪律」与「某标的红灯」是自相矛盾的信号。
    #   不知道就说不知道 → 灰灯时标的行不判定,而不是拿不可信的判定去填。
    if lamp["level"] != LAMP_GRAY:
        lamp["per_symbol"] = per_symbol_lamp(pool, events)
    lamp["uncovered_reason_text"] = classify_uncovered(coverage)

    lamp_events = [event_brief(e) for e in events if e.admit_lamp]
    list_events = [event_brief(e) for e in events if e.admit_list]
    unknown_n = sum(1 for a, _m in actor_map.values() if a == UNKNOWN)
    return {
        "lamp": lamp,
        "events": [event_brief(e) for e in events],
        "lamp_events": lamp_events,
        "list_events": list_events,
        "coverage": coverage,
        "merge_log": merge_log,
        # ★ **归一化结果要带出去复用**(2026-09-27,L1/L2 拆分后发现的隐患)。
        #   `pipeline` 落库前原本会**再归一一次**;而 L2 增强(补 `entities`)
        #   可能让同一个 `LabelItem` 归一出**不同的** `actor_id`
        #   (L1 粗:`美国` / L2 细:`美国国务院`) →
        #   **灯里的 actor 与库里的 actor_id 对不上**。
        #   带出去复用后,"灯用的"与"存的"在构造上就是同一个。
        "actor_map": actor_map,
        "stats": {
            "items": len(items),
            "events": len(events),
            "lamp_hits": len(lamp_events),
            "unknown_actor": unknown_n,
            "inconsistent": sum(1 for it in items if check_self_consistency(it)),
            "price_echo": sum(1 for it in items if it.event_type == "price_echo"),
            "pending_arbitration": sum(1 for e in events
                                       if e.status == "pending_arbitration"),
            "merge_ops": len(merge_log),
        },
    }


#: 供 §3.4 列表排序:严重程度 > 与自选池的相关性 > 时间。
def sort_for_list(events: list[dict]) -> list[dict]:
    def rank(e: dict) -> tuple:
        pi = e.get("pool_impact") or {}
        anchored = 1 if (pi.get("symbols") or pi.get("industries")) else 0
        return (-_SEV_ORDER.get(e.get("severity"), 0), -anchored,
                -int(e.get("representative_id") or 0))
    return sorted(events, key=rank)
