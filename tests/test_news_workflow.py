# free signals: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""P2 验收:Workflow 判定(零 LLM)。

**全部用固定输入断言,不调 LLM**(实施方案 §六 P2 验收)。
验收项逐条对应目标形态 §3.1 / §3.2 / §3.3 / §4.3 与 A.6.1 / A.10.1。
"""
from __future__ import annotations

import ast
import pathlib

import pytest

from alphaprism.news import normalize as N
from alphaprism.news import workflow as W
from alphaprism.news.contract import (
    STOP_BATCH_CALLS, STOP_CALLS_TOTAL, STOP_FINALIZED, STOP_OUTPUT_INVALID,
    STOP_SKIPPED, STOP_STEPS_EXHAUSTED, BatchResult, Entity, LabelItem, PoolImpact,
    PoolView,
)

PKG = pathlib.Path(W.__file__).parent

#: 真实别名表(直接读 settings.yaml —— 断言的是**生产配置**能被正确归一化)。
ALIASES = N.default_alias_table()

POOL = PoolView(
    industries=[{"code": "881121.TI", "name": "半导体"},
                {"code": "881101.TI", "name": "贵金属"}],
    symbols=[{"symbol": "688012", "name": "中微公司", "sectors": ["881121.TI"]},
             {"symbol": "600547", "name": "山东黄金", "sectors": ["881101.TI"]}],
)

#: 实际用于判定的别名表 = 人工表 + **池派生**条目。
#: 池派生是关键:池内主体(如 `中微公司`)若不登记就落到 unknown →
#: 既不参与跨批合并,近重复也并不掉 → 假黄灯(A.10.1)。
EFF = N.effective_alias_table(None, POOL)


def ent(name: str, type_: str = "country", role: str = "actor", canonical=None) -> Entity:
    return Entity(name=name, canonical=canonical or name, type=type_, role=role)


def item(mid: int, *, actor=("美国", "country"), polarity="bearish", severity="medium",
         event_type="sanction", scope="macro_policy", transmission=("policy",),
         pool_impact=None, **over) -> LabelItem:
    entities = [ent(*actor)] if actor else []
    pi = pool_impact or {}
    d = dict(id=mid, scope=scope, polarity=polarity, severity=severity,
             event_type=event_type, entities=entities,
             transmission=list(transmission),
             pool_impact=PoolImpact(industries=list(pi.get("industries") or []),
                                    symbols=list(pi.get("symbols") or [])))
    d.update(over)
    return LabelItem(**d)


# ================================================================ 硬边界

def test_workflow_does_not_import_llm():
    """★ §一 硬边界:`workflow.py` 与 `normalize.py` **不 import `llm`**。

    "Workflow 只做决定,不做理解"必须是**结构上**成立,不是口头约定。
    用 `ast` 扫源码(比字符串匹配可靠:注释与文档串不算)。
    """
    for name in ("workflow.py", "normalize.py"):
        tree = ast.parse((PKG / name).read_text(encoding="utf-8"))
        mods: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                mods.add(node.module or "")
                mods.update(f"{node.module}.{a.name}" for a in node.names)
        for m in mods:
            assert "llm" not in m.lower(), f"{name} 不得 import {m}"
            assert "openai" not in m.lower() and "requests" not in m.lower(), m


# ================================================================ actor 归一化

def test_us_state_dept_not_collapsed_to_us():
    """★ 验收硬项(实测 4 条生产数据):`美国国务院` → `US_STATE`,**不是** `US`。

    这是 A.6.1 的核心案例——错误集中在**制裁类**消息,恰是最需要准确的地缘政治类。
    """
    aid, meta = N.normalize_actor([ent("美国国务院", "government_agency")], ALIASES)
    assert aid == "US_STATE" and aid != "US"
    assert meta["type"] == "government_agency"


def test_energy_dept_hits_prefix_protection():
    """★ 验收硬项:`美国能源部` 命中前缀防护,不塌缩为 `US`。"""
    aid, _ = N.normalize_actor([ent("美国能源部", "government_agency")], ALIASES)
    assert aid == "US_DOE" and aid != "US"


def test_all_measured_compound_actors_resolve_correctly():
    """生产数据实测的复合主体名逐个核对(A.6.1 的表)。"""
    cases = [("美国国务院", "US_STATE"), ("美国国防部", "US_DOD"),
             ("美国能源部", "US_DOE"), ("伊朗海军", None)]
    for name, expect in cases:
        aid, _ = N.normalize_actor([ent(name)], ALIASES)
        if expect:
            assert aid == expect, name
        else:
            # `伊朗海军` 未登记机构 → 不得塌缩为 `IR`(宁可 unknown,不可错并)
            assert aid == N.UNKNOWN, f"{name} 塌缩成了 {aid} —— 假合并"


def test_prefix_protection_falls_through_to_unknown_not_shorter_alias():
    """未登记的 "国家 + 机构后缀" → **unknown**(不猜),不退回更短的别名。"""
    aid, _ = N.normalize_actor([ent("美国农业部", "government_agency")], {})
    assert aid == N.UNKNOWN
    aid2, _ = N.normalize_actor([ent("伊朗革命卫队")], ALIASES)
    assert aid2 == N.UNKNOWN


def test_country_prefixed_company_registered_by_full_name():
    """国名前缀的公司必须**显式登记**,靠最长匹配命中(而非被 `中国` 吞掉)。"""
    assert N.normalize_actor([ent("中国石化", "company")], ALIASES)[0] == "SINOPEC"
    assert N.normalize_actor([ent("中国石油", "company")], ALIASES)[0] == "PETROCHINA"
    # 更长的全名优先于较短的公司名(规则①)
    assert N.normalize_actor([ent("中国石油化工", "company")], ALIASES)[0] == "SINOPEC"


def test_longest_match_wins_generally():
    for name, expect in [("美国国务院", "US_STATE"), ("美国", "US"),
                         ("美联储", "FED"), ("Federal Reserve", "FED"),
                         ("FOMC", "FED"), ("中国", "CN")]:
        assert N.normalize_actor([ent(name)], ALIASES)[0] == expect, name


def test_cross_language_aliases_share_one_id():
    """跨语言同表登记,**不做机器翻译**(目标形态 §2.2)。"""
    ids = {N.normalize_actor([ent(a, "central_bank")], ALIASES)[0]
           for a in ("美联储", "Fed", "Federal Reserve", "FOMC")}
    assert ids == {"FED"}


def test_unknown_is_a_normal_result_and_counted():
    aid, meta = N.normalize_actor([ent("某个不知名机构")], ALIASES)
    assert aid == N.UNKNOWN and meta == {}
    # 无 actor 实体 → 也是 unknown(不是异常)
    assert N.normalize_actor([ent("中微公司", "company", "target")], ALIASES)[0] == N.UNKNOWN
    assert N.normalize_actor([], ALIASES)[0] == N.UNKNOWN


def test_actor_uses_canonical_when_present():
    """归一化读 `canonical`(Agent 认为的标准名),不是 `name`(原文写法)。"""
    aid, meta = N.normalize_actor(
        [ent("鲍威尔主席", "person", canonical="鲍威尔")], ALIASES)
    assert aid == "FED" and meta["matched_name"] == "鲍威尔"


def test_longest_match_flag_recorded_for_board():
    """看板要的"最长匹配触发次数":**同时命中多个别名**时置位(子串碰撞风险)。

    `美国国务院` 同时命中 `美国国务院` / `国务院` / `美国` → 3 个候选 → 规则①在起作用。
    `美联储` 只命中 1 个 → 无碰撞。
    """
    _aid, meta = N.normalize_actor([ent("美国国务院")], ALIASES)
    assert meta["candidates"] >= 3 and meta["longest_match"] is True
    assert meta["alias"] == "美国国务院"          # 取的是最长的那个
    _aid2, meta2 = N.normalize_actor([ent("美联储")], ALIASES)
    assert meta2["candidates"] == 1 and meta2["longest_match"] is False


def test_production_alias_table_is_healthy():
    """生产别名表必须无**硬错误**(缺 id / type 越界 / 同别名多 id)。"""
    assert N.validate_alias_table(ALIASES) == []


def test_production_alias_table_has_no_unreviewed_prefix_risk():
    """前缀风险是**复核提示**不是错误;生产表里每一处都必须有显式登记兜住。"""
    notes = N.alias_collision_notes(ALIASES)
    assert notes, "生产表必然存在 country 前缀(如 美国 ⊂ 美国国务院)"
    # 每个被提示的前缀组合,其长别名都已显式登记(故规则②只是双保险)
    assert all("已登记全名" in n for n in notes)


def test_validate_alias_table_catches_problems():
    bad = {"X": {"type": "country"},                     # 缺 id
           "Y": {"id": "Y1", "type": "not_a_type"},      # type 越界
           "Z": {"id": "Z1", "type": "country"},
           "Z2": {"id": "Z2", "type": "country"}}
    problems = N.validate_alias_table(bad)
    assert any("缺 id" in p for p in problems)
    assert any("不在封闭枚举" in p for p in problems)


# ================================================================ 自洽性检查

def test_self_consistency_seven_checks():
    """7 项检查逐项触发(§2.6)。"""
    # ① scope=company 无 company 实体
    assert "scope_company_without_company_entity" in W.check_self_consistency(
        item(1, scope="company", actor=("美国", "country")))
    # ② 非中性却无传导渠道
    assert "polarity_without_transmission" in W.check_self_consistency(
        item(2, transmission=()))
    # ③ 有事件键却无 actor
    assert "event_key_without_actor" in W.check_self_consistency(
        item(3, actor=None))
    # ④ price_echo 与 scope 不一致
    assert "price_echo_scope_company" in W.check_self_consistency(
        item(4, event_type="price_echo", scope="company",
             actor=("中微公司", "company")))
    # ⑤ price_echo 不得标高危
    assert "price_echo_high_severity" in W.check_self_consistency(
        item(5, event_type="price_echo", severity="high", scope="industry"))
    # ⑥ 消歧优先级(正则探针):标 tariff 却写"实体清单"
    assert any("disambiguation_suspect" in b for b in W.check_self_consistency(
        item(6, event_type="tariff"), "美方将多家企业列入实体清单"))
    # ⑦ 最长匹配是计数项,不在 check 里判定
    assert W.check_self_consistency(
        item(7, actor=("中微公司", "company"), scope="company",
             event_type="corporate_earnings",
             pool_impact={"industries": [], "symbols": ["688012"]})) == []


def test_self_consistency_is_unconditional():
    """★ A.8.2:校验的触发条件**不能是被校验对象的输出** —— 不设任何准入条件。"""
    import inspect
    sig = inspect.signature(W.check_self_consistency)
    assert list(sig.parameters) == ["item", "text"]      # 没有 severity 之类的闸门
    # 低危/中性条目**照样跑**检查(若按 severity 过滤,漏判永远查不出来)
    assert W.check_self_consistency(item(8, severity="low", transmission=())) \
        == ["polarity_without_transmission"]


def test_disambiguation_probes_match_prompt_rules():
    """探针与 prompt 的规则**同源**(两者都由单测锁住)。"""
    from alphaprism.news.prompts import DISAMBIGUATION_RULES
    assert len(W._PROBES) == len(DISAMBIGUATION_RULES) == 9
    for p, r in zip(W._PROBES, DISAMBIGUATION_RULES):
        assert p["event_type"] == r["probe"]["event_type"]
        assert p["expect"] == r["probe"]["expect"]


def test_price_echo_with_company_action_is_flagged():
    """★ 第 9 条探针:判了 `price_echo` 却含**主体动作** → 必须标 suspect。

    这是实测抓到的真事故:三个模型**一致**把
    「Akamai涨21%,此前与Anthropic签署116亿美元协议」判成 price_echo,
    而 price_echo 按 §3.3 **不进灯** → 116 亿美元的协议对灯完全不可见。
    """
    cases = [
        "Akamai美股盘前涨21%，此前公司与Anthropic签署了价值116亿美元的云计算协议。",
        "Nanexa股价在与诺和诺德达成全球许可协议后上涨150%。",
        "受ANTHROPIC协议提振，AKAMAI股价上涨16%，创5月8日以来最大涨幅。",
        "宁德时代股价涨5%，公司公告中标120亿元储能订单。",
    ]
    for i, text in enumerate(cases, start=1):
        bad = W.check_self_consistency(
            item(i, event_type="price_echo", scope="industry"), text)
        assert any(x.startswith("disambiguation_suspect:price_echo")
                   for x in bad), f"应标 suspect: {text}"


def test_genuine_price_echo_is_not_flagged():
    """★ 反向也必须成立:**真的**只有价格数字时不得误标(否则 inconsistent 变噪声)。

    实测该探针的误报极低:全库 200 条 price_echo 里只有 1 条含主体动作词。
    """
    genuine = [
        "纽约期金突破4690美元/盎司，日内涨2.60%",
        "焦煤、焦炭、纯碱期货大幅上涨，化工行业成本端压力缓解。",
        "现货黄金日内涨2%，现报4609.98美元/盎司。",
        "PTA主力合约跌2%，报5624元。",
        "夜盘期货多数上涨，焦煤焦炭纯碱领涨。",
    ]
    for i, text in enumerate(genuine, start=1):
        bad = W.check_self_consistency(
            item(i, event_type="price_echo", scope="industry"), text)
        assert not any(x.startswith("disambiguation_suspect:price_echo")
                       for x in bad), f"不该标 suspect: {text}"


# ================================================================ L1/L2 适配
#
# 2026-09-27:两级理解落地 —— L1 只出单字符串 `actor`,完整 `entities` 下沉 L2。
# 自洽性检查必须对"无 entities"的条目**退化用 actor 判**,而不是一律报违规。

def _l1_item(mid=1, **over):
    """造一条 **L1 形态**的标签:只有 `actor`,**没有 `entities`**。"""
    from alphaprism.news.contract import LabelItem
    kw = {"id": mid, "scope": "industry", "polarity": "bearish",
          "severity": "medium", "event_type": "geopolitics",
          "actor": "美国", "transmission": ["risk_appetite"]}
    kw.update(over)
    return LabelItem(**kw)


def test_l1_item_with_actor_passes_consistency():
    """★ L1 形态(有 actor、无 entities)**不得**被报 `event_key_without_actor`。

    否则每条 L1 标签都成假违规 → `inconsistent` 变噪声、看板失真。
    """
    bad = W.check_self_consistency(_l1_item())
    assert "event_key_without_actor" not in bad, bad
    assert bad == [], bad


def test_l1_item_without_actor_is_flagged():
    """但 L1 **真的没给 actor** 时必须报 —— 那正是实测 76 条 `event_key_without_actor`。"""
    bad = W.check_self_consistency(_l1_item(actor=""))
    assert "event_key_without_actor" in bad


def test_scope_company_without_entities_uses_actor():
    """`scope=company` 且无 entities 时,退化为校验 `actor` 是否存在。"""
    ok = W.check_self_consistency(_l1_item(scope="company", actor="中微公司"))
    assert "scope_company_without_actor" not in ok
    bad = W.check_self_consistency(_l1_item(scope="company", actor=""))
    assert "scope_company_without_actor" in bad


def test_scope_company_with_entities_keeps_original_check():
    """有 entities 时**必须**保持原判据(有 company 实体)—— 不能因为适配就放松。"""
    from alphaprism.news.contract import Entity
    it = _l1_item(scope="company", actor="某主体",
                  entities=[Entity(name="x", canonical="x", type="country",
                                   role="actor")])
    bad = W.check_self_consistency(it)
    assert "scope_company_without_company_entity" in bad


def test_normalize_label_uses_actor_without_entities():
    """★ 归一化必须只靠 L1 的 `actor` 就能跑通(不需要 entities)。"""
    it = _l1_item(actor="美国国务院")
    got = N.normalize_batch([it], {"美国": {"id": "US", "type": "country"},
                                   "美国国务院": {"id": "US_STATE",
                                              "type": "government_agency"}})
    actor_id, meta = got[1]
    assert actor_id == "US_STATE", "最长匹配优先,不能被 `美国` 抢走"
    assert meta["longest_match"] is True


def test_normalize_label_merges_l1_actor_and_l2_entities():
    """L1 的 `actor` 与 L2 的 `entities` **合并**:两条路径给出同一个 actor_id。"""
    from alphaprism.news.contract import Entity
    alias = {"美联储": {"id": "FED", "type": "central_bank"}}
    only_actor = _l1_item(actor="美联储")
    with_entities = _l1_item(actor="", entities=[
        Entity(name="美联储", canonical="美联储", type="central_bank", role="actor")])
    both = _l1_item(actor="美联储", entities=[
        Entity(name="美联储", canonical="美联储", type="central_bank", role="actor")])
    ids = {N.normalize_batch([x], alias)[1][0]
           for x in (only_actor, with_entities, both)}
    assert ids == {"FED"}, f"三种形态必须一致(否则 L2 跑到与否会改结果): {ids}"


def test_normalize_prefers_l1_actor_over_l2_entities():
    """★ **判定层的 `actor` 优先于展示层的 `entities`**(2026-09-28 按实测改)。

    旧行为是"两处合并、跨候选名取最长" —— 它修掉了 `A.6.1` 的子串假合并,但引入了
    一个更贵的问题:**L2 的 `entities` 会跨轮回流**。实测同一批消息:
      - 首轮(全新,`actor=美国`)→ `US`;
      - 次轮(复用,读回同一行,而 L2 已把 `美国国务院` 写进 `entities`)
        → 合并取最长 → **`US_STATE`**。
    后果不只是"更精确":`actor_id` 参与**事件键**与**池内锚定** →
    **同一个输入、同一份标签,两轮的灯不一样**(实测 `l2_targets` 727 → 882)。

    所以规则改为:**`actor` 非空时只用它**;为空才回落到 `entities`
    (兼容老库/旧 Agent 路径写的行)。这与"灯只依赖 L1"是同一条纪律。
    """
    from alphaprism.news.contract import Entity
    alias = {"美国": {"id": "US", "type": "country"},
             "美国国务院": {"id": "US_STATE", "type": "government_agency"}}
    # L1 粗 + L2 细并存 → **判定层赢**
    both = _l1_item(actor="美国", entities=[
        Entity(name="美国国务院", canonical="美国国务院",
               type="government_agency", role="actor")])
    assert N.normalize_batch([both], alias)[1][0] == "US"
    # actor 为空才回落(老行/旧路径):此时仍是"跨候选名取最长"
    legacy = _l1_item(actor="", entities=[
        Entity(name="美国", canonical="美国", type="country", role="actor"),
        Entity(name="美国国务院", canonical="美国国务院",
               type="government_agency", role="actor")])
    assert N.normalize_batch([legacy], alias)[1][0] == "US_STATE"


def test_normalize_result_is_independent_of_call_order():
    """★ 归一化结果**不再随 `entities` 变化** —— 这是"复用等价于首轮"的前提。

    (旧行为下"加进 entities 之后归一结果会变"被当作固有性质,靠"`actor_map` 只算一次"
    来兜;但那只管**一轮之内**。跨轮靠的是**规则本身**:判定层字段优先。)
    """
    from alphaprism.news.contract import Entity
    alias = {"美国": {"id": "US", "type": "country"},
             "美国国务院": {"id": "US_STATE", "type": "government_agency"}}
    it = _l1_item(actor="美国")
    before = N.normalize_batch([it], alias)[1][0]
    it.entities = [Entity(name="美国国务院", canonical="美国国务院",
                          type="government_agency", role="actor")]
    after = N.normalize_batch([it], alias)[1][0]
    assert (before, after) == ("US", "US"), \
        "L2 补 entities **不得**改变判定层的 actor_id"
    # ★ 关键不变量:复用同一份 map 时,结果**不随再算一次而变**
    reused = N.normalize_batch([it], alias)          # 落库复用的那一份
    assert reused[1][0] == after


def test_workflow_returns_actor_map_for_persistence_reuse():
    """★ `run_workflow` 必须把 `actor_map` 带出来 —— 否则落库只能重算,两处会对不上。"""
    from alphaprism.news.contract import BatchResult
    items = [_l1_item(1, actor="美国")]
    br = BatchResult(batch_id="L01", processed_ids=[1], items=items,
                     stop_reason="finalized", input_ids=[1])
    out = W.run_workflow([br], PoolView(), {1: "美国制裁伊朗"},
                         {"美国": {"id": "US", "type": "country"}}, {1})
    assert "actor_map" in out and out["actor_map"][1][0] == "US"
    assert out["lamp"]["level"] in ("green", "yellow", "red", "gray")

# ================================================================ 跨批合并

def _merge(items, aliases=None, texts=None):
    amap = N.normalize_batch(items, ALIASES if aliases is None else aliases)
    return W.merge_events(items, amap, texts or {})


def test_exact_event_key_merges():
    evs, log = _merge([item(1), item(2)])
    assert len(evs) == 1 and sorted(evs[0].member_ids) == [1, 2]
    assert log[0]["why"] == "exact" and log[0]["merged"] == 2


def test_severity_takes_max_within_cluster():
    evs, _ = _merge([item(1, severity="low"), item(2, severity="high")])
    assert len(evs) == 1 and evs[0].severity == "high"


def test_direction_conflict_never_merges():
    """★ 验收硬项:方向冲突(加息 vs 降息)**绝不合并**。"""
    evs, log = _merge([
        item(1, actor=("美联储", "central_bank"), event_type="monetary_policy",
             polarity="bearish"),          # 加息
        item(2, actor=("美联储", "central_bank"), event_type="monetary_policy",
             polarity="bullish"),          # 降息
    ])
    assert len(evs) == 2
    assert all(e.status == "pending_arbitration" for e in evs)
    assert all(e.member_ids == [e.representative_id] for e in evs)   # 没并
    assert any("direction_conflict" in str(x.get("why")) for x in log)


def test_same_direction_merges_even_if_polarity_differs_in_severity():
    evs, _ = _merge([item(1, severity="low"), item(2, severity="medium")])
    assert len(evs) == 1


def test_unknown_actor_does_not_merge():
    """★ 验收硬项:`actor_id=unknown` 不参与跨批合并(否则所有 unknown 并成一个事件)。"""
    evs, _ = _merge([item(1, actor=("无名机构A", "other")),
                     item(2, actor=("无名机构B", "other"))])
    assert len(evs) == 2                       # 两条都 unknown → 独立成簇
    assert all(e.actor_id == N.UNKNOWN for e in evs)
    assert all("不参与跨批合并" in " ".join(e.merge_log) for e in evs)


def test_different_event_type_does_not_merge():
    evs, _ = _merge([item(1, event_type="sanction"), item(2, event_type="tariff")])
    assert len(evs) == 2


def test_merge_unions_pool_impact_and_inconsistencies():
    evs, _ = _merge([
        item(1, pool_impact={"industries": ["881121.TI"], "symbols": []}),
        item(2, pool_impact={"industries": [], "symbols": ["688012"]}),
    ])
    assert evs[0].pool_impact["industries"] == ["881121.TI"]
    assert evs[0].pool_impact["symbols"] == ["688012"]


# ================================================================ 准入与灯色

def test_price_echo_never_enters_lamp():
    """★ 验收硬项:`price_echo` 不进灯——它是实测最大的失败源(A.5.2)。"""
    evs, _ = _merge([item(1, event_type="price_echo", scope="industry",
                          actor=("焦煤期货", "other"), severity="high")])
    assert evs[0].admit_lamp is False
    lamp = W.compose_lamp(evs)
    assert lamp["level"] == W.LAMP_GREEN and lamp["hits_n"] == 0


def test_macro_bearish_enters_lamp_even_without_pool_impact():
    """§3.3 第一行:宏观与政策类利空**不管是否波及池内**都进灯。"""
    evs, _ = _merge([item(1, scope="macro_policy",
                          pool_impact={"industries": [], "symbols": []})])
    assert evs[0].admit_lamp is True


def test_industry_bearish_needs_pool_anchor():
    """行业/公司类:须锚定池内(池外的不进灯)。"""
    outside, _ = _merge([item(1, scope="industry", event_type="price_echo",
                              actor=("光伏", "industry"))])
    assert outside[0].admit_lamp is False
    inside, _ = _merge([item(2, scope="industry", actor=("半导体", "industry"),
                             event_type="tariff",
                             pool_impact={"industries": ["881121.TI"], "symbols": []})])
    assert inside[0].admit_lamp is True


def test_bullish_never_enters_lamp():
    evs, _ = _merge([item(1, polarity="bullish", severity="high")])
    assert evs[0].admit_lamp is False


def test_pending_arbitration_never_enters_lamp():
    """不确定就不动:待仲裁的簇不进灯。"""
    evs, _ = _merge([
        item(1, actor=("美联储", "central_bank"), event_type="monetary_policy",
             polarity="bearish", severity="high"),
        item(2, actor=("美联储", "central_bank"), event_type="monetary_policy",
             polarity="bullish", severity="high"),
    ])
    assert all(not e.admit_lamp for e in evs)
    assert W.compose_lamp(evs)["level"] == W.LAMP_GREEN


def test_high_severity_hit_makes_red():
    evs, _ = _merge([item(1, severity="high")])
    lamp = W.compose_lamp(evs)
    assert lamp["level"] == W.LAMP_RED and lamp["high_n"] == 1


def test_two_medium_events_make_yellow():
    evs, _ = _merge([
        item(1, severity="medium"),
        item(2, severity="medium", actor=("伊朗", "country"), event_type="sanction"),
    ])
    lamp = W.compose_lamp(evs)
    assert lamp["level"] == W.LAMP_YELLOW and lamp["medium_n"] == 2


def test_one_medium_event_is_green():
    lamp = W.compose_lamp(_merge([item(1, severity="medium")])[0])
    assert lamp["level"] == W.LAMP_GREEN


def test_near_duplicate_messages_count_as_one_hit():
    """★ 验收硬项(A.10.1):2 条**近重复**中危 → **只算 1 次命中** → 不触发黄灯。

    实测字面去重后仍有 22 对近重复(17 对 ≥0.85)。若按消息计,同一事件的重复报道
    会虚增出**假黄灯**。修法:进灯前按事件键归并(此处正是该能力的验收)。
    """
    dup = [
        item(1, severity="medium", event_type="corporate_earnings",
             actor=("中微公司", "company"), scope="company",
             pool_impact={"industries": [], "symbols": ["688012"]}),
        item(2, severity="medium", event_type="corporate_earnings",
             actor=("中微公司", "company"), scope="company",
             pool_impact={"industries": [], "symbols": ["688012"]}),
    ]
    evs, _ = _merge(dup, EFF)
    assert len(evs) == 1 and evs[0].n_members == 2      # 两条消息 → 一个事件
    assert evs[0].actor_id == "688012"                  # 池派生归一化生效
    lamp = W.compose_lamp(evs)
    assert lamp["medium_n"] == 1                        # ★ 命中按**事件**计
    assert lamp["level"] == W.LAMP_GREEN                # 不触发假黄灯
    # 对照:若误按消息计,就会是 2 → 假黄灯
    assert sum(e.n_members for e in evs if e.admit_lamp) == 2


def test_pool_derived_aliases_are_lower_priority_than_manual_table():
    """人工表覆盖池派生 —— 池是自动派生,人工表是审阅过的。"""
    pool = PoolView(industries=[], symbols=[
        {"symbol": "600028", "name": "中国石化", "sectors": []}])
    eff = N.effective_alias_table(None, pool)
    assert eff["中国石化"]["id"] == "SINOPEC"           # 人工表赢
    assert N.normalize_actor([ent("中国石化", "company")], eff)[0] == "SINOPEC"


def test_pool_aliases_cover_symbols_and_industries():
    pa = N.pool_aliases(POOL)
    assert pa["中微公司"] == {"id": "688012", "type": "company"}
    assert pa["半导体"] == {"id": "881121.TI", "type": "industry"}
    assert N.normalize_actor([ent("中微公司", "company")], EFF)[0] == "688012"


def test_shipped_alias_table_covers_high_frequency_persons():
    """★ 出厂别名表覆盖高频政治人物(2026-10-02 补)。

    实测动机:同一新闻的两个来源(sina 13:59 / 东财 14:10)主体都是"普京",
    但别名表没有它 → `actor_id=unknown` → **unknown 不参与合并**(防假合并)
    → 两条各自成簇,列表出现重复条目。

    ⚠️ **人/国家分开登记**:普京 ≠ 俄罗斯 —— 否则"俄罗斯农业部"会与
    "普京讲话"错并(假合并比假分裂更危险,§3.1)。
    """
    from alphaprism.config import Config
    eff = N.effective_alias_table(Config(), POOL)
    for name, want in (("普京", "RU_PUTIN"), ("特朗普", "US_TRUMP"),
                       ("泽连斯基", "UA_ZELENSKY")):
        assert eff.get(name, {}).get("id") == want, f"{name} 未登记/登记错"
        assert N.normalize_actor([ent(name, "person")], eff)[0] == want
    # 反例:人名**不得**塌缩成国家(否则假合并)
    for name in ("普京", "特朗普", "泽连斯基"):
        assert N.normalize_actor([ent(name, "person")], eff)[0] not in (
            "RU", "US", "UA")


def test_compose_lamp_empty_with_degraded_annotates_not_gray():
    """★ 判据粒度修正(§4⑤):局部批次降级 + 覆盖率达标 → **不**整盏走灰,只标注。

    旧判据是"任何一批非 finalized → gray"(§7.4 实测:2/24 批出状况、覆盖率 99.5%,
    整盏走灰、`lamp_hits=[]` → 66 分钟产出不可用)。灰灯留给**结构性**失败。
    """
    lamp = W.compose_lamp([], degraded=True)
    assert lamp["level"] != W.LAMP_GRAY
    assert any("部分批次未跑完" in r for r in lamp["reasons"])


def test_gray_lamp_has_four_trigger_sources():
    """灰灯触发源逐个断言(§2.7;判据粒度修正后,灰灯 = **结构性**失败)。"""
    assert W.compose_lamp([], data_unavailable=True)["level"] == W.LAMP_GRAY
    assert W.compose_lamp([], coverage=0.3)["level"] == W.LAMP_GRAY
    assert W.compose_lamp([], fallback_used=True)["level"] == W.LAMP_GRAY
    # degraded 单独出现不再触发灰灯(覆盖率达标时只标注)
    assert W.compose_lamp([], degraded=True)["level"] != W.LAMP_GRAY
    # 但 degraded 在灰灯里**可见**(补充结构性原因)
    gray = W.compose_lamp([], data_unavailable=True, degraded=True)
    assert any("部分批次未跑完" in r for r in gray["reasons"])
    assert "覆盖率不足" in W.compose_lamp([], coverage=0.3)["reasons"][0]


def test_coverage_floor_is_placeholder_but_present():
    """代码需要初值,但**验收不接受它当定论**(目标形态 §十 #7)。"""
    assert W.COVERAGE_FLOOR == 0.5
    assert W.compose_lamp([], coverage=0.5)["level"] != W.LAMP_GRAY   # 恰好在线上 → 不算不足
    assert W.compose_lamp([], coverage=0.499)["level"] == W.LAMP_GRAY


def test_gray_lamp_suppresses_red():
    """灰灯优先于红:数据不可信时不给任何灯色承诺。"""
    evs, _ = _merge([item(1, severity="high")])
    assert W.compose_lamp(evs)["level"] == W.LAMP_RED
    assert W.compose_lamp(evs, coverage=0.3)["level"] == W.LAMP_GRAY


# ================================================================ 标的行

def test_per_symbol_lamp_gives_every_pool_symbol_a_light():
    """§5.2:池内**每只标的都有灯**,即使没有消息命中——那是绿灯,不是"未识别"。"""
    rows = W.per_symbol_lamp(POOL, [])
    assert [r["symbol"] for r in rows] == ["688012", "600547"]
    assert all(r["level"] == "green" for r in rows)


def test_per_symbol_lamp_from_pool_impact_is_deterministic():
    evs, _ = _merge([item(1, severity="high", event_type="corporate_earnings",
                          actor=("中微公司", "company"), scope="company",
                          pool_impact={"industries": [], "symbols": ["688012"]})])
    rows = {r["symbol"]: r for r in W.per_symbol_lamp(POOL, evs)}
    assert rows["688012"]["level"] == "red" and rows["688012"]["hits"] == ["公司财报"]
    assert rows["600547"]["level"] == "green"            # 未命中 → 绿灯


def test_industry_impact_reaches_symbols_in_that_industry():
    """行业命中 → 波及该行业下的所有池内标的(池内映射来自 PoolView)。"""
    evs, _ = _merge([item(1, severity="medium", scope="industry",
                          actor=("半导体", "industry"), event_type="tariff",
                          pool_impact={"industries": ["881121.TI"], "symbols": []})])
    rows = {r["symbol"]: r for r in W.per_symbol_lamp(POOL, evs)}
    assert rows["688012"]["level"] == "yellow"
    assert rows["600547"]["level"] == "green"


def test_per_symbol_lamp_ignores_bullish_and_price_echo():
    evs, _ = _merge([
        item(1, polarity="bullish", severity="high",
             pool_impact={"industries": [], "symbols": ["688012"]}),
        item(2, event_type="price_echo", severity="high", scope="industry",
             actor=("焦煤期货", "other"),
             pool_impact={"industries": [], "symbols": ["688012"]}),
    ])
    assert all(r["level"] == "green" for r in W.per_symbol_lamp(POOL, evs))


# ================================================================ 覆盖率

def _br(bid, processed, stop=STOP_FINALIZED, items=None, input_ids=None):
    """构造批结果。`input_ids` 默认取 processed(本批完整)——与生产一致。"""
    return BatchResult(batch_id=bid, processed_ids=list(processed),
                       items=items or [], stop_reason=stop,
                       input_ids=list(processed if input_ids is None else input_ids))


def test_coverage_full():
    cov = W.coverage_check({1, 2, 3}, [_br("b01", [1, 2, 3])])
    assert cov["ratio"] == 1.0 and cov["uncovered_ids"] == []
    assert cov["uncovered_reason"] == ""


def test_coverage_partial_reports_ids_and_ratio():
    cov = W.coverage_check({1, 2, 3, 4}, [_br("b01", [1, 2]), _br("b02", [3])])
    assert cov["ratio"] == 0.75 and cov["uncovered_ids"] == [4]


def test_coverage_reason_prioritizes_false_positive():
    """目标达成**假阳性**优先归类——它是最理想也最不可信的停法(§4.3)。

    b01 拿到 2 条却只处理了 1 条、还自称 finalized → 假阳性。
    """
    cov = W.coverage_check({1, 2, 3}, [
        _br("b01", [1], stop=STOP_FINALIZED, input_ids=[1, 2]),
        _br("b02", [], stop=STOP_STEPS_EXHAUSTED, input_ids=[3]),
    ])
    assert cov["uncovered_reason"] == "finalized_but_incomplete"
    assert cov["false_positive_batches"] == ["b01"]
    assert "自认为做完" in W.classify_uncovered(cov)


def test_coverage_reasons_map_five_entries():
    """五个未覆盖入口都能归类(§4.3)。"""
    cases = [(STOP_STEPS_EXHAUSTED, "circuit_breaker"),
             (STOP_BATCH_CALLS, "batch_cap"),
             (STOP_CALLS_TOTAL, "total_cap"),
             (STOP_OUTPUT_INVALID, "parse_failure"),
             (STOP_SKIPPED, "upstream_failure")]
    for stop, expect in cases:
        cov = W.coverage_check({1}, [_br("b01", [], stop=stop, input_ids=[1])])
        assert cov["uncovered_reason"] == expect, stop
        assert W.classify_uncovered(cov)


def test_coverage_detects_partition_gap():
    """★ 第六类入口:**批次划分遗漏** —— 输入 id 从未进入任何批次。

    这是切分/采集侧的 bug(不是模型行为),必须与"模型没做完"区分开。
    用全局输入集比对才能发现;靠 `processed_ids` 自述永远发现不了。
    """
    cov = W.coverage_check({1, 2, 3, 9}, [_br("b01", [1, 2, 3], input_ids=[1, 2, 3])])
    assert cov["never_batched_ids"] == [9]
    assert cov["uncovered_reason"] == "partition_gap"
    assert "批次划分遗漏" in W.classify_uncovered(cov)
    # 未被遗漏时不得误报
    cov2 = W.coverage_check({1, 2}, [_br("b01", [1, 2], input_ids=[1, 2])])
    assert cov2["never_batched_ids"] == [] and cov2["uncovered_reason"] == ""


def test_coverage_reason_ignores_batches_that_were_complete():
    """本批处理完整 → **不**算它的错(归因不冤枉人)。

    b02 被跳过是别的原因,但 b01 自己完整,故主因不是 b01 的假阳性。
    """
    cov = W.coverage_check({1, 2}, [
        _br("b01", [1], stop=STOP_FINALIZED, input_ids=[1]),
        _br("b02", [], stop=STOP_SKIPPED, input_ids=[2]),
    ])
    assert cov["false_positive_batches"] == []
    assert cov["uncovered_reason"] == "upstream_failure"


def test_coverage_empty_input_is_full():
    cov = W.coverage_check(set(), [])
    assert cov["ratio"] == 1.0


# ================================================================ 端到端(零 LLM)

def test_run_workflow_end_to_end_without_llm():
    """固定输入 → 完整判定。**不调 LLM**。"""
    items = [
        item(1, actor=("美联储", "central_bank"), event_type="monetary_policy",
             severity="high"),                                  # 宏观高危 → 红
        item(2, actor=("美国国务院", "government_agency"), event_type="sanction",
             severity="low"),
    ]
    br = BatchResult(batch_id="b01", processed_ids=[1, 2], items=items,
                     stop_reason=STOP_FINALIZED)
    out = W.run_workflow([br], POOL, {1: "美联储加息", 2: "美国国务院制裁"},
                         EFF, {1, 2})
    assert out["lamp"]["level"] == W.LAMP_RED
    assert out["coverage"]["ratio"] == 1.0
    assert out["stats"]["items"] == 2
    # actor 归一化在 Workflow 侧完成(Agent 不输出 actor_id)
    actors = {e["actor_id"] for e in out["events"]}
    assert actors == {"FED", "US_STATE"}
    # 依据行含事件类型中文名 + actor
    assert any("货币政策" in ln and "FED" in ln for ln in out["lamp"]["evidence"])


def test_run_workflow_local_batch_failure_with_full_coverage_annotates_not_gray():
    """★ §7.4-① 的复现:局部批次没跑完、覆盖率达标 → **灯色照常合成**。

    2 批里 1 批 degraded,但 processed 覆盖全部输入 → 灯不得走灰;
    降级标注在 `reasons` 里诚实可见。
    """
    items = [item(1, severity="medium", actor=("美联储", "central_bank"),
                  event_type="monetary_policy")]
    brs = [BatchResult(batch_id="b01", processed_ids=[1], items=items,
                       stop_reason=STOP_FINALIZED, input_ids=[1]),
           BatchResult(batch_id="b02", processed_ids=[2],
                       stop_reason=STOP_OUTPUT_INVALID, degraded=True,
                       input_ids=[2])]
    out = W.run_workflow(brs, POOL, {1: "美联储加息", 2: "x"}, EFF, {1, 2})
    assert out["coverage"]["ratio"] == 1.0
    assert out["lamp"]["level"] == W.LAMP_GREEN        # 高危 0 / 中危 1(<2) → 绿
    assert any("部分批次未跑完" in r for r in out["lamp"]["reasons"])


def test_run_workflow_degraded_batch_with_low_coverage_makes_gray():
    """降级 + 覆盖率不足 → 仍然灰(结构性失败)。"""
    items = [item(1, severity="high")]
    brs = [BatchResult(batch_id="b01", processed_ids=[1], items=items,
                       stop_reason=STOP_FINALIZED, input_ids=[1, 2, 3])]
    out = W.run_workflow(brs, POOL, {1: "x"}, EFF, {1, 2, 3})
    assert out["lamp"]["level"] == W.LAMP_GRAY


def test_run_workflow_gray_lamp_does_not_override_per_symbol():
    """★ §7.4-②:灰灯时 `per_symbol` **不得**被标的小灯覆盖。

    实测:gray「数据不可用」+ 化工ETF red 并排 —— 用户没法解释。
    灰灯时标的行不产出(空列表),知道就说不知道。
    """
    items = [item(1, severity="high", scope="company",
                  actor=("中微公司", "company"), event_type="corporate_earnings",
                  pool_impact={"industries": [], "symbols": ["688012"]})]
    br = BatchResult(batch_id="b01", processed_ids=[1], items=items,
                     stop_reason=STOP_FINALIZED, input_ids=[1, 2, 3, 4])
    out = W.run_workflow([br], POOL, {1: "x"}, EFF, {1, 2, 3, 4})
    assert out["coverage"]["ratio"] == 0.25            # 4 条只理解 1 条 → 灰
    assert out["lamp"]["level"] == W.LAMP_GRAY
    assert out["lamp"]["per_symbol"] == []


def test_run_workflow_coverage_gap_makes_gray():
    """★ A.8.3 的失效场景:输入 3 条,只处理了 1 条(33% < 下限)→ 灯不得给绿灯承诺。"""
    items = [item(1, severity="low")]
    brs = [BatchResult(batch_id="b01", processed_ids=[1], items=items,
                       stop_reason=STOP_FINALIZED, input_ids=[1]),
           BatchResult(batch_id="b02", processed_ids=[], stop_reason=STOP_SKIPPED,
                       degraded=True, input_ids=[2, 3])]
    out = W.run_workflow(brs, POOL, {1: "x"}, EFF, {1, 2, 3})
    assert out["coverage"]["ratio"] < W.COVERAGE_FLOOR
    assert 2 in out["coverage"]["uncovered_ids"]
    assert out["lamp"]["level"] == W.LAMP_GRAY
    assert out["lamp"]["uncovered_reason_text"] == "前序批次失败后提前终止"


def test_run_workflow_boundary_coverage_annotates_not_gray():
    """恰好在下限上(2 条处理了 1 条 = 50%)→ 只标注、不整盏走灰(§4⑤)。

    丢 0.5% 不算"不知道",丢到下限以下才算 —— 粒度修正后这里与 §7.4 一致。
    """
    items = [item(1, severity="low")]
    brs = [BatchResult(batch_id="b01", processed_ids=[1], items=items,
                       stop_reason=STOP_FINALIZED, input_ids=[1]),
           BatchResult(batch_id="b02", processed_ids=[], stop_reason=STOP_SKIPPED,
                       degraded=True, input_ids=[2])]
    out = W.run_workflow(brs, POOL, {1: "x"}, EFF, {1, 2})
    assert out["coverage"]["ratio"] == 0.5
    assert out["lamp"]["level"] == W.LAMP_GREEN
    assert any("部分批次未跑完" in r for r in out["lamp"]["reasons"])


def test_run_workflow_all_ids_is_input_set_not_agent_claim():
    """★ 回归:`all_ids` 必须是**输入集**,不是"各批 processed_ids 的并集"。

    用后者等于拿被校验对象的自述当基准 → 覆盖率恒为 100% → **整个检查失效**
    (A.8.2「校验的触发条件不能是被校验对象的输出」的同类错误)。
    """
    items = [item(1, severity="high")]
    br = BatchResult(batch_id="b01", processed_ids=[1], items=items,
                     stop_reason=STOP_FINALIZED, input_ids=[1])
    # 输入集有 4 条,Agent 只声明处理了 1 条 → 覆盖率 25%,不得算满分
    out = W.run_workflow([br], POOL, {1: "x"}, EFF, {1, 2, 3, 4})
    assert out["coverage"]["total"] == 4
    assert out["coverage"]["ratio"] == 0.25
    assert out["coverage"]["uncovered_ids"] == [2, 3, 4]
    assert out["lamp"]["level"] == W.LAMP_GRAY       # 覆盖率不足 → 灰灯


def test_run_workflow_is_finalized_but_incomplete_detected():
    """目标达成**假阳性**:自称 finalized,但**本批自己的切片**没处理完。

    这是最理想也最不可信的停法(§4.3):批拿到 2 条,只处理 1 条就宣布做完。
    """
    items = [item(1, severity="high")]
    br = BatchResult(batch_id="b01", processed_ids=[1], items=items,
                     stop_reason=STOP_FINALIZED,       # 自称做完了
                     input_ids=[1, 2])                 # 但本批有 2 条
    out = W.run_workflow([br], POOL, {1: "x"}, EFF, {1, 2})
    assert out["coverage"]["false_positive_batches"] == ["b01"]
    assert out["coverage"]["uncovered_reason"] == "finalized_but_incomplete"
    assert "自认为做完" in out["lamp"]["uncovered_reason_text"]


def test_run_workflow_stats_for_board():
    items = [item(1, event_type="price_echo", scope="industry",
                  actor=("焦煤期货", "other")),
             item(2, actor=("无名", "other"))]
    br = BatchResult(batch_id="b01", processed_ids=[1, 2], items=items,
                     stop_reason=STOP_FINALIZED)
    out = W.run_workflow([br], POOL, {}, EFF, {1, 2})
    assert out["stats"]["price_echo"] == 1
    assert out["stats"]["unknown_actor"] == 2      # 焦煤期货 + 无名 都未登记


def test_list_admission_and_sorting():
    """§3.4:列表 = 宏观全部 + 池内行业/公司;排序 严重程度 > 池相关性 > 时间。"""
    items = [
        item(1, scope="macro_policy", severity="low", polarity="neutral"),
        item(2, scope="industry", actor=("光伏", "industry"), severity="high",
             event_type="tariff", pool_impact={"industries": [], "symbols": []}),
        item(3, scope="industry", actor=("半导体", "industry"), severity="medium",
             event_type="tariff", pool_impact={"industries": ["881121.TI"],
                                               "symbols": []}),
    ]
    br = BatchResult(batch_id="b01", processed_ids=[1, 2, 3], items=items,
                     stop_reason=STOP_FINALIZED)
    out = W.run_workflow([br], POOL, {}, EFF, {1, 2})
    ids = {e["representative_id"] for e in out["list_events"]}
    assert ids == {1, 3}                            # 2 是池外行业 → 不进列表
    ordered = W.sort_for_list(out["list_events"])
    assert [e["representative_id"] for e in ordered] == [3, 1]   # 严重+锚定优先
