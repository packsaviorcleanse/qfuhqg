# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""P0 契约层回归(docs/盘前方案-实施方案.md §2.1–2.3)。

**这一组测的是"契约本身",不是业务逻辑**:
  - 枚举的 `other` 有无(逻辑完备 vs 经验枚举)——这是契约的一部分,不是实现细节;
  - 三条接口纪律:`event_key`/`actor_id` 不由 Agent 输出;`processed_ids` 可确定性比对;
  - 对池封闭:`PoolImpact` 不能自由书写;
  - 幻觉校验:`processed_ids ⊆ 输入 id 集`(比 5-gram 启发式更强,确定性无阈值)。
"""
import pytest

from alphaprism.news.contract import (
    COMPLETE_ENUMS, EMPIRICAL_ENUMS, ENTITY_ROLE, ENTITY_TYPE, EVENT_TYPE,
    POLARITY, SCOPE, SEVERITY, TRANSMISSION, BatchInput, BatchResult,
    BudgetView, ContractError, Entity, GroupHint, LabelItem, Msg, PoolImpact,
    PoolView, derive_event_key, event_key_text, to_jsonable, validate_enum_design)


# ---------------------------------------------------------------- 枚举设计

def test_enum_design_is_self_consistent():
    """★ `other` 的有无是契约的一部分:经验枚举必须有,逻辑完备必须没有。"""
    validate_enum_design()          # 不抛异常即通过


def test_empirical_enums_have_other():
    for name, enum in EMPIRICAL_ENUMS.items():
        assert "other" in enum, f"{name} 是经验枚举,必须有 other 逃生口"


def test_complete_enums_have_no_other():
    for name, enum in COMPLETE_ENUMS.items():
        assert "other" not in enum, f"{name} 逻辑完备,加 other 是逻辑错误"


def test_enum_sizes_match_target_shape():
    """计数与目标形态 §2.1 逐项对应。"""
    assert len(SCOPE) == 3
    assert len(POLARITY) == 3
    assert len(SEVERITY) == 3
    assert len(ENTITY_ROLE) == 3
    assert len(TRANSMISSION) == 8          # 7 + other
    assert len(ENTITY_TYPE) == 11          # 10 + other
    assert len(EVENT_TYPE) == 15           # 14 + other


def test_event_type_groups():
    """15 类 = 政策 5 + 公司 6 + 外部 3 + 兜底 1。"""
    policy = {"monetary_policy", "fiscal_policy", "regulatory_action",
              "sanction", "tariff"}
    company = {"corporate_earnings", "mna", "product_launch",
               "contract_order", "equity_change", "rating_change"}
    external = {"geopolitics", "data_release", "price_echo"}
    assert policy | company | external | {"other"} == EVENT_TYPE
    assert len(policy) == 5 and len(company) == 6 and len(external) == 3


# ---------------------------------------------------------------- 接口纪律

def test_event_key_is_derived_not_output():
    """纪律 1:`event_key` 不在 Agent 输出里,由 Workflow 派生。"""
    fields = set(LabelItem.__dataclass_fields__)
    assert "event_key" not in fields
    assert "direction" not in fields
    item = LabelItem(id=1, scope="macro_policy", polarity="bearish",
                     severity="high", event_type="monetary_policy")
    assert item.direction() == "down"          # 派生自 polarity
    assert derive_event_key("FED", item.direction(), item.event_type) == \
        ("FED", "down", "monetary_policy")


def test_actor_id_is_not_output():
    """纪律 2:`actor_id` 不在 Agent 输出里(归一化在 Workflow)。"""
    assert "actor_id" not in set(LabelItem.__dataclass_fields__)
    assert "actor_id" not in set(Entity.__dataclass_fields__)
    assert "canonical" in set(Entity.__dataclass_fields__)   # Agent 只给 canonical


def test_confidence_is_gone():
    """`confidence` 已删除(目标形态 §2.1 / A.3),不得复活。"""
    assert "confidence" not in set(LabelItem.__dataclass_fields__)


def test_event_key_is_tuple_not_string():
    """事件键返回元组——避免分隔符歧义(§4.1)。文本形式仅供展示。"""
    key = derive_event_key("US_STATE", "down", "sanction")
    assert isinstance(key, tuple)
    assert event_key_text(key) == "US_STATE|down|sanction"


def test_derive_event_key_rejects_bad_input():
    with pytest.raises(ContractError):
        derive_event_key("FED", "sideways", "monetary_policy")
    with pytest.raises(ContractError):
        derive_event_key("FED", "down", "not_an_event")


# ---------------------------------------------------------------- 校验器

def _ok_item(**kw) -> LabelItem:
    base = dict(id=1, scope="macro_policy", polarity="bearish",
                severity="high", event_type="monetary_policy")
    base.update(kw)
    return LabelItem(**base)


def test_label_item_validates_enums():
    _ok_item().validate()
    with pytest.raises(ContractError, match="scope"):
        _ok_item(scope="galaxy").validate()
    with pytest.raises(ContractError, match="event_type"):
        _ok_item(event_type="nonsense").validate()


def test_label_item_rejects_bad_transmission():
    with pytest.raises(ContractError, match="transmission"):
        _ok_item(transmission=["liquidity", "magic"]).validate()


def test_label_item_id_must_be_positive_int():
    """id 是覆盖率凭据,不可缺失或为 0。"""
    with pytest.raises(ContractError, match="正整数"):
        _ok_item(id=0).validate()
    with pytest.raises(ContractError, match="正整数"):
        _ok_item(id="1").validate()


def test_pool_impact_is_closed_to_pool():
    """★ 对池封闭:选出来的代码必须在给定清单里,不自由书写。"""
    pool = PoolView(
        industries=[{"code": "881121.TI", "name": "半导体"}],
        symbols=[{"symbol": "688012", "name": "中微公司", "sectors": ["881121.TI"]}])
    good = _ok_item(pool_impact=PoolImpact(industries=["881121.TI"],
                                           symbols=["688012"]))
    good.validate(pool=pool)                     # 不抛即通过

    bad_ind = _ok_item(pool_impact=PoolImpact(industries=["889999.TI"]))
    with pytest.raises(ContractError, match="池外代码"):
        bad_ind.validate(pool=pool)

    bad_sym = _ok_item(pool_impact=PoolImpact(symbols=["000001"]))
    with pytest.raises(ContractError, match="池外代码"):
        bad_sym.validate(pool=pool)


def test_entity_type_and_role_validated():
    Entity(name="美国国务院", canonical="美国国务院",
           type="government_agency", role="actor").validate()
    with pytest.raises(ContractError, match="type"):
        Entity(name="X", canonical="X", type="alien", role="actor").validate()
    with pytest.raises(ContractError, match="role"):
        Entity(name="X", canonical="X", type="country", role="boss").validate()
    with pytest.raises(ContractError, match="name"):
        Entity(name="  ", canonical="X", type="country", role="actor").validate()


def test_group_hint_representative_must_be_member():
    GroupHint(message_ids=[1, 2], representative_id=1,
              group_confidence="high").validate()
    with pytest.raises(ContractError, match="代表消息"):
        GroupHint(message_ids=[1, 2], representative_id=3,
                  group_confidence="high").validate()
    with pytest.raises(ContractError, match="group_confidence"):
        GroupHint(message_ids=[1], representative_id=1,
                  group_confidence="certain").validate()


# ---------------------------------------------------------------- 覆盖率与幻觉

def test_processed_ids_must_subset_of_input():
    """★ 纪律 3 + 幻觉过滤:`processed_ids ⊆ 输入 id 集`。

    这比现行 `morning.py:251-261` 的 5-gram 子串启发式更强——确定性且无阈值。
    """
    br = BatchResult(batch_id="b01", processed_ids=[1, 2, 3],
                     items=[_ok_item(id=1), _ok_item(id=2)])
    br.validate(input_ids={1, 2, 3})              # 不抛即通过

    ghost = BatchResult(batch_id="b01", processed_ids=[1, 2, 99],
                        items=[_ok_item(id=1)])
    with pytest.raises(ContractError, match="幻觉"):
        ghost.validate(input_ids={1, 2, 3})

    ghost_item = BatchResult(batch_id="b01", processed_ids=[1],
                             items=[_ok_item(id=77)])
    with pytest.raises(ContractError, match="幻觉"):
        ghost_item.validate(input_ids={1, 2, 3})


def test_one_message_one_label_item():
    """一条消息只能产出一个 LabelItem → 结构上不可能重复输出。

    这是"删除 `morning.py:236-239` 重复输出抑制"的依据(§3.2)。
    """
    br = BatchResult(batch_id="b01", processed_ids=[1],
                     items=[_ok_item(id=1), _ok_item(id=1)])
    with pytest.raises(ContractError, match="重复"):
        br.validate(input_ids={1})


def test_batch_result_validates_pool_closure():
    pool = PoolView(industries=[{"code": "881121.TI", "name": "半导体"}])
    br = BatchResult(batch_id="b01", processed_ids=[1],
                     items=[_ok_item(id=1,
                                     pool_impact=PoolImpact(industries=["881999.TI"]))])
    with pytest.raises(ContractError, match="池外代码"):
        br.validate(input_ids={1}, pool=pool)


# ---------------------------------------------------------------- 序列化

def test_to_jsonable_roundtrip():
    inp = BatchInput(run_id="20260908-0930", batch_id="b01",
                     messages=[Msg(id=1, time="2026-09-08T02:30",
                                   source="sina", text="美联储主席讲话")],
                     pool=PoolView(industries=[{"code": "881121.TI", "name": "半导体"}]),
                     budget=BudgetView(steps_left=10, calls_left=20,
                                       max_steps=30, max_calls=60))
    js = to_jsonable(inp)
    assert js["run_id"] == "20260908-0930"
    assert js["messages"][0]["text"] == "美联储主席讲话"
    assert js["pool"]["industries"][0]["code"] == "881121.TI"
    assert js["budget"]["steps_left"] == 10
    import json
    json.dumps(js)                                # 必须可 JSON 序列化(落库/trace 用)


def test_msg_id_is_the_coverage_anchor():
    """`Msg.id` 是覆盖率检查的锚(§4.3 第 1 步),必须有。"""
    assert "id" in set(Msg.__dataclass_fields__)
    m = Msg(id=42, time="2026-09-08T02:30", source="em", text="x")
    assert m.id == 42


# ---------------------------------------------------------------- L1/L2 字段分工
#
# 2026-09-27:两级理解落地 —— L1 只出**单字符串 `actor`**,完整 `entities` 下沉 L2。
# 依据:实测 `entities` 占单条输出 **54.4%**(平均 118 字符),其中 61.6% 是 `role=actor`;
# 而事件键 `(actor_id, direction, event_type)` **只需要 actor**
# (`type` 在 Workflow 侧本来就由别名表给)。

def test_actor_is_an_l1_field_and_defaults_empty():
    """`actor` 是 L1 字段,默认空串(**说不清就留空,不猜**)。"""
    it = LabelItem(id=1, scope="macro_policy", polarity="neutral",
                   severity="low", event_type="other")
    assert it.actor == ""
    assert it.entities == [], "L1 产出没有 entities —— 那是 L2 增强"
    it.validate()                                   # 空 actor + 空 entities 必须合法


def test_actor_names_merges_l1_and_l2_without_duplicates():
    """★ **合并** `actor` 与 `entities`,不是二选一。

    二选一会让归一化结果取决于"L2 跑没跑到这条" —— 同一个 run 里混两把尺子。
    """
    it = LabelItem(
        id=1, scope="macro_policy", polarity="bearish", severity="high",
        event_type="sanction", actor="美联储",
        entities=[Entity(name="美联储", canonical="美联储", type="central_bank",
                         role="actor"),
                  Entity(name="伊朗", canonical="伊朗", type="country", role="target")])
    assert it.actor_names() == ["美联储"], "重复的 canonical 要去重"
    assert "伊朗" not in it.actor_names(), "role=target 不进事件键"


def test_actor_names_keeps_l2_actors_when_l1_actor_is_empty():
    """L1 没给出 actor(留空)时,L2 的 `role=actor` 实体要顶上。"""
    it = LabelItem(
        id=1, scope="company", polarity="bearish", severity="medium",
        event_type="mna", actor="",
        entities=[Entity(name="某公司", canonical="某公司", type="company",
                         role="actor")])
    assert it.actor_names() == ["某公司"]


def test_actor_must_be_a_string():
    it = LabelItem(id=1, scope="macro_policy", polarity="neutral", severity="low",
                   event_type="other", actor=123)
    with pytest.raises(ContractError, match="必须是字符串"):
        it.validate()


def test_label_item_without_entities_is_valid_contract():
    """★ **L1 形态必须是一等公民**:无 entities 的 LabelItem 不得被判违规。

    否则每条 L1 标签都会被 `check_self_consistency` 打上假违规,
    `inconsistent` 直接变噪声(这正是适配时要防的)。
    """
    it = LabelItem(id=1, scope="industry", polarity="bearish", severity="high",
                   event_type="geopolitics", actor="俄罗斯",
                   transmission=["risk_appetite"])
    it.validate()
    assert it.entities == []
