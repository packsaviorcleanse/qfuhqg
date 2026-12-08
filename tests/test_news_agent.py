# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""P1 验收:Agent 运行时(唯一 LLM 面)。

**全部离线** —— LLM 决策面经 `next_action` / `chat_fn` 注入,测试不联网、不花 token。

验收项(实施方案 §六 P1):
  - 单批可跑通,输出通过契约校验;
  - `processed_ids ⊆ 输入 id 集`(幻觉过滤);
  - 预算耗尽行为可测(**单批上限 / 总量上限各一例**);
  - **`finalize` 不带 `processed_ids` 必须报错**(不能退化成自我报告)。
"""
from __future__ import annotations

import json
import re

import pytest

from alphaprism.news import agent as A
from alphaprism.news import prompts as P
from alphaprism.news.agent import NewsBudget
from alphaprism.news.contract import (
    ENTITY_TYPE, EVENT_TYPE, GROUP_CONFIDENCE, POLARITY, SCOPE, SEVERITY,
    STOP_BATCH_CALLS, STOP_CALLS_TOTAL, STOP_FINALIZED, STOP_OUTPUT_INVALID,
    STOP_SKIPPED, STOP_STEPS_EXHAUSTED, TRANSMISSION, BatchInput, BatchResult,
    BudgetView, ContractError, Msg, PoolView,
)

POOL = PoolView(
    industries=[{"code": "881121.TI", "name": "半导体"}],
    symbols=[{"symbol": "688012", "name": "中微公司", "sectors": ["881121.TI"]}],
)


# ---------------------------------------------------------------- 夹具/工具

class Script:
    """按脚本出动作;脚本用尽后**重复最后一个** → 用于测预算耗尽。"""

    def __init__(self, actions, repeat_last: bool = True):
        self.actions = list(actions)
        self.repeat_last = repeat_last
        self.prompts: list[str] = []

    def __call__(self, prompt: str) -> dict:
        self.prompts.append(prompt)
        if not self.actions:
            return {}
        act = self.actions.pop(0)
        if self.repeat_last and not self.actions:
            self.actions.append(act)
        return act


def msg(i: int, text: str = "中微公司发布业绩预告", time: str = "") -> Msg:
    return Msg(id=i, time=time or f"2026-09-08T{i:02d}:00", source="sina", text=text)


def label(i: int, **over) -> dict:
    d = {
        "id": i, "scope": "company", "polarity": "bearish", "severity": "medium",
        "event_type": "corporate_earnings",
        "entities": [{"name": "中微公司", "canonical": "中微公司",
                      "type": "company", "role": "actor"}],
        "transmission": ["supply_chain"],
        "pool_impact": {"industries": [], "symbols": ["688012"]},
        "event_label": "业绩不及预期", "reasoning": "净利润下滑",
    }
    d.update(over)
    return d


def classify(*items, groups=None) -> dict:
    args = {"items": list(items)}
    if groups is not None:
        args["groups"] = groups
    return {"tool": "classify", "args": args}


def finalize(*ids) -> dict:
    return {"tool": "finalize", "args": {"processed_ids": list(ids)}}


def auto_driver(*, do_finalize: bool = True):
    """模拟一个**听话的模型**:从提示词里读出本批 id → 全量 classify → finalize。

    用于跨批行为测试(每批的 id 不同,固定脚本会撞上幻觉校验)。
    `do_finalize=False` 时反复重分类 → 用于测预算耗尽。
    """
    done: set[int] = set()

    def _fn(prompt: str) -> dict:
        ids = {int(x) for x in re.findall(r"^- id=(\d+)", prompt, re.M)}
        todo = sorted(ids - done)
        if todo:
            done.update(todo)
            return classify(*[label(i) for i in todo])
        return finalize(*sorted(ids)) if do_finalize else classify(*[label(i)
                                                                     for i in sorted(ids)])
    return _fn


def make_agent(actions, *, messages=None, budget=None, critique_fn=None):
    msgs = messages if messages is not None else [msg(1), msg(2)]
    budget = budget or NewsBudget(max_steps=50, max_calls=50)
    inp = BatchInput(run_id="r1", batch_id="b01", messages=msgs, pool=POOL,
                     budget=budget.view(), cross_ref={})
    return A.BatchAgent(inp=inp, budget=budget, next_action=Script(actions),
                        critique_fn=critique_fn)


# ================================================================ 预算推导
# 目标形态 §4.2 / A.8.1:三个上限由**批次数 × 批大小**推导,职责是防死循环/失控。
#
# ⚠️ 初稿曾按"每批 2 次调用"推导(max_steps=142 / max_calls=88),**真实 LLM 冒烟推翻了它**:
#    模型在 5 条消息的批里逐条调用 classify → 于 max_calls=2 处被截断 → 覆盖 40% → 降级。
#    "熔断跑在正常路径上" = 参数失配。现按**粒度引导所需的调用数**推导。

def test_calls_per_batch_follows_granularity_guidance():
    assert A.calls_per_batch(25) == 5 + A.STRUCTURAL_CALLS_PER_BATCH      # ceil(25/5)=5
    assert A.calls_per_batch(5) == 1 + A.STRUCTURAL_CALLS_PER_BATCH
    assert A.calls_per_batch(1) == 1 + A.STRUCTURAL_CALLS_PER_BATCH


def test_derived_budgets_for_p0_measured_scale():
    """P0 实测规模:44 批 × 25 条 → 单批 9、总量 396、步数 604。

    对比初稿(3 / 88 / 142):总量与步数都要**大得多**——因为粒度假设从
    "整批一次 classify"修正为"每 5 条一次"(prompt 引导的粒度)。
    """
    assert A.derive_max_batch_calls(25) == 9
    assert A.derive_max_calls(44, 25) == 396
    assert A.derive_max_steps(44, 25) == 604


def test_budgets_are_derived_not_magic_numbers():
    """在批大小固定时,增量严格线性于批次数 —— 不能是与规模脱钩的魔法数。

    (用**增量**而不是比值:常数余量在小规模下会干扰比值,但线性增量不受影响。)
    """
    per_batch = A.derive_max_batch_calls(25)
    for f in (lambda n: A.derive_max_calls(n, 25), lambda n: A.derive_max_steps(n, 25)):
        vals = [f(n) for n in (1, 10, 44, 100)]
        assert vals == sorted(vals)
    assert A.derive_max_calls(100, 25) - A.derive_max_calls(10, 25) == 90 * per_batch
    assert A.derive_max_steps(100, 25) - A.derive_max_steps(10, 25) \
        == int(90 * per_batch * (1 + A.STEPS_SLACK_RATIO))


def test_total_cap_is_sum_of_per_batch_allowances_not_a_squeeze():
    """总量 = 各批允许量之和(**失效保护**,不是成本紧缩杠杆)。

    若总量小于该值,正常路径会被截断 —— 实测已见(覆盖 40% → 灰灯)。
    成本控制靠批大小 + prompt 粒度引导 + 账单观测。
    """
    assert A.derive_max_calls(10, 25) == 10 * A.derive_max_batch_calls(25)
    assert A.derive_max_calls(44, 25) > 44 * A.calls_per_batch(25)


def test_steps_are_looser_than_calls_to_absorb_rejections():
    """被拒动作**占步不占调用** → 步数上限必须比调用上限宽松。"""
    assert A.derive_max_steps(44, 25) > A.derive_max_calls(44, 25)


def test_budget_two_levels_reset_semantics():
    b = NewsBudget(max_steps=100, max_calls=10, max_batch_calls=2)
    b.begin_batch()
    assert b.spend_call() and b.spend_call()
    assert b.can_call() == STOP_BATCH_CALLS          # 单批上限先到
    b.begin_batch()
    assert b.can_call() == ""                        # 新批重置**单批**计数
    assert b.calls_left == 8                         # 总量计数跨批连续


def test_budget_default_batch_cap_is_derived():
    assert NewsBudget(max_steps=10, max_calls=10).max_batch_calls \
        == A.derive_max_batch_calls(A.BATCH_SIZE)


def test_budget_from_config_overrides_granularity_and_margins():
    cfg = {"news": {"agent": {"items_per_classify_call": 5, "structural_calls_per_batch": 2,
                              "dig_in_calls_per_batch": 2, "steps_slack_ratio": 1.0,
                              "steps_margin": 0}}}
    b = A.budget_from_config(cfg, 10, 25)
    assert b.max_batch_calls == 9 and b.max_calls == 90
    assert b.max_steps == 10 * 9 * 2 + 0


def test_budget_from_config_cannot_decouple_from_scale():
    """配置只能调粒度与余量,**不能**把上限变成与规模脱钩的魔法数。"""
    small = A.budget_from_config({"news": {"agent": {}}}, 1, 25)
    large = A.budget_from_config({"news": {"agent": {}}}, 44, 25)
    assert large.max_steps > small.max_steps and large.max_calls > small.max_calls


# ================================================================ 动作解析

def test_parse_action_json_takes_first_object_ignoring_prose():
    text = '好的,我的动作是:\n{"tool":"finalize","args":{"processed_ids":[1]}}\n以上。'
    assert A.parse_action_json(text)["tool"] == "finalize"


def test_parse_action_json_handles_nested_and_broken():
    assert A.parse_action_json('{"tool":"classify","args":{"items":[{"id":1}]}}')["tool"] \
        == "classify"
    assert A.parse_action_json("no json here") is None
    assert A.parse_action_json("") is None
    assert A.parse_action_json("[1,2,3]") is None


# ---- 裸标签补信封(★ 真实 run 实测缺陷,批 b03)----
# 2026-09-25 首次联网跑:模型连发 3 次**没有信封**的裸标签,被当成"动作 ''"拒绝,
# 连续 3 次触发 MAX_CONSECUTIVE_FAILURES → 整批 output_invalid → **25 条消息全丢**。
# 信封是可推断的(带 id + 标签字段的裸对象 = classify 的单条 items),不该丢数据。

#: 真实 trace 里 b03 第 1 次输出的原样复刻(节选)。
_BARE_LABEL = ('{"id": 51, "scope": "industry", "polarity": "bullish", '
               '"severity": "medium", "event_type": "product_launch", '
               '"entities": [{"name": "中信证券", "canonical": "中信证券", '
               '"type": "company", "role": "actor"}], '
               '"transmission": ["supply_chain", "sentiment"], "pool_impact": {}, '
               '"event_label": "高阶智驾加速渗透", "uncertain_fields": [], '
               '"reasoning": "中信证券研报指出高阶智驾渗透率提升。"}')


def test_bare_label_without_envelope_gets_wrapped_as_classify():
    """★ 裸标签必须被补成 `classify` 动作 —— 否则整批 25 条消息被丢弃。"""
    act = A.parse_action_json(_BARE_LABEL)
    assert act is not None
    assert act["tool"] == "classify", f"应补成 classify,实际 {act.get('tool')!r}"
    items = act["args"]["items"]
    assert len(items) == 1 and items[0]["id"] == 51
    assert items[0]["event_type"] == "product_launch"


def test_bare_label_wrapped_action_is_actually_accepted_by_the_loop():
    """补出的信封要能**真的被 Agent 循环接纳**(不只是形状对)。"""
    it = A.label_from_dict(json.loads(_BARE_LABEL), pool=POOL, input_ids={51})
    assert it.id == 51 and it.event_type == "product_launch"


def test_bare_items_array_gets_wrapped_as_classify():
    """顶层 `{"items":[...]}`(少了两层信封)也要补 —— 同样高置信。"""
    src = {"items": [
        {"id": 51, "scope": "industry", "polarity": "bullish", "severity": "medium",
         "event_type": "product_launch"},
        {"id": 52, "scope": "company", "polarity": "bearish", "severity": "low",
         "event_type": "corporate_earnings"},
    ]}
    act = A.parse_action_json(json.dumps(src))
    assert act["tool"] == "classify"
    assert [i["id"] for i in act["args"]["items"]] == [51, 52]


def test_items_array_with_non_labels_is_not_guessed():
    """`items` 里混了不像标签的东西 → **不补**(可能不是 classify)。"""
    src = {"items": [{"foo": 1}, {"id": 2}]}          # 都没有标签指纹字段
    got = A.parse_action_json(json.dumps(src))
    assert got == src, "不该被臆测成 classify"
    # 空 items 也不补
    assert A.parse_action_json('{"items": []}') == {"items": []}


def test_envelope_is_left_untouched():
    """已有信封的输出**不得**被改动(补信封只针对裸标签)。"""
    src = {"tool": "finalize", "args": {"processed_ids": [1, 2]}}
    assert A.parse_action_json(json.dumps(src)) == src


def test_partial_envelope_is_not_guessed():
    """残缺信封(有 tool 无 args / 有 args 无 tool)**不猜** —— 交给 `_dispatch` 拒绝。

    补信封只处理**高置信**的裸标签;模糊形状宁可拒绝,不可臆测动作类型。
    """
    # 有 tool 无 args → 原样返回(不是裸标签,不补)
    got = A.parse_action_json('{"tool": "classify"}')
    assert got == {"tool": "classify"}, "有 tool 的不该被当成裸标签改写"
    # 有 args 无 tool → 原样返回
    got2 = A.parse_action_json('{"args": {"items": []}}')
    assert got2 == {"args": {"items": []}}, "有 args 的不该被补出 tool"


def test_object_with_id_but_no_label_fields_is_not_guessed():
    """只有 `id`、没有任何标签指纹字段 → **不补**(可能是别的东西)。"""
    got = A.parse_action_json('{"id": 51, "note": "hello"}')
    assert got == {"id": 51, "note": "hello"}, "不该被臆测成 classify"


def test_normalize_action_never_invents_a_tool_for_unknown_shapes():
    """各种奇怪形状都不该被臆测成 `classify`。"""
    for obj in ({}, {"foo": 1}, {"items": []}, {"tool": None}, {"id": 1},
                {"id": 1, "polarity": None}, {"id": 1, "severity": None},
                {"polarity": "bullish"}, {"severity": "high"}):
        got = A._normalize_action(dict(obj))
        assert got.get("tool") != "classify", f"不该补出 classify: {obj}"


def test_label_from_dict_rejects_value_outside_closed_enum():
    with pytest.raises(ContractError, match="不在封闭枚举"):
        A.label_from_dict(label(1, polarity="positive"), pool=POOL, input_ids={1})
    with pytest.raises(ContractError, match="不在封闭枚举"):
        A.label_from_dict(label(1, event_type="货币政策"), pool=POOL, input_ids={1})


def test_label_from_dict_ignores_unknown_keys():
    """已删除的 `confidence` 等多余字段进不了下游 —— 不是脏数据。"""
    it = A.label_from_dict(label(1, confidence="high", impact="利空"),
                           pool=POOL, input_ids={1})
    assert not hasattr(it, "confidence")


def test_label_from_dict_requires_id():
    with pytest.raises(ContractError):
        A.label_from_dict(label(1, id=None), pool=POOL, input_ids={1})


def test_pool_impact_out_of_pool_is_rejected():
    with pytest.raises(ContractError, match="池外代码"):
        A.label_from_dict(label(1, pool_impact={"industries": [], "symbols": ["000001"]}),
                          pool=POOL, input_ids={1})


def test_lookup_pool_view_matches_code_and_name():
    assert A.lookup_pool_view(POOL, "半导体")[0]["kind"] == "industry"
    assert A.lookup_pool_view(POOL, "688012")[0]["kind"] == "symbol"
    assert A.lookup_pool_view(POOL, "中微")[0]["symbol"] == "688012"
    assert A.lookup_pool_view(POOL, "不存在的东西") == []


# ================================================================ 单批循环

def test_finalize_happy_path():
    ag = make_agent([classify(label(1), label(2)), finalize(1, 2)])
    res = ag.run()
    assert res.stop_reason == STOP_FINALIZED
    assert res.processed_ids == [1, 2]
    assert len(res.items) == 2
    assert res.degraded is False
    assert res.calls_used == 2 and res.steps_used == 2


def test_finalize_without_processed_ids_must_error():
    """★ 验收硬项:`finalize` 不带 `processed_ids` 必须报错(不能退化成自我报告)。"""
    ag = make_agent([classify(label(1), label(2)),
                     {"tool": "finalize", "args": {}}])
    res = ag.run()
    assert res.stop_reason == STOP_OUTPUT_INVALID     # 连续拒绝后中止
    assert res.stop_reason != STOP_FINALIZED
    assert ag.contract_errors >= A.MAX_CONSECUTIVE_FAILURES
    assert "processed_ids" in ag.next_action.prompts[-1]   # 错误文本回到了模型看得见处


def test_finalize_declared_set_must_equal_labeled_set():
    ag = make_agent([classify(label(1), label(2)), finalize(1)])
    res = ag.run()
    assert res.stop_reason == STOP_OUTPUT_INVALID
    assert res.processed_ids == [1, 2]                # 如实记录实际产出,不是声明


def test_finalize_empty_processed_ids_rejected():
    ag = make_agent([classify(label(1)), finalize()])
    assert ag.run().stop_reason == STOP_OUTPUT_INVALID


def test_processed_ids_can_never_exceed_input_ids():
    """★ 验收硬项:幻觉过滤 —— 输出 id 必须在输入集内。"""
    ag = make_agent([classify(label(1), label(999)), finalize(1, 999)])
    res = ag.run()
    assert res.stop_reason == STOP_OUTPUT_INVALID
    assert 999 not in set(res.processed_ids)
    assert set(res.processed_ids) <= {1, 2}


def test_classify_accepts_good_items_and_reports_bad_ones():
    """★ 逐条接纳(真实 LLM 冒烟推翻了初稿的"整动作原子")。

    实测:模型给期货消息标了自造的 `entity.type='commodity'`,整动作原子会把同一次
    调用里 **3 条合法标签一起废掉** → 模型逐条重发 → 4 次调用白花 → 该批 output_invalid。
    现在:合法条目照常落库,非法条目**只丢它自己**,原因精确回给模型。
    """
    ag = make_agent([classify(label(1), label(2, severity="huge")), finalize(1)])
    res = ag.run()
    assert res.stop_reason == STOP_FINALIZED          # 该批照常做完
    assert sorted(ag.items) == [1]                    # 只有合法的那条落库
    assert any("id=2" in p and "severity" in p for p in ag.next_action.prompts)


def test_classify_all_items_rejected_counts_as_output_unavailable():
    """一条都没接纳 → 计"输出不可用"(连续多次即中止),不静默通过。"""
    ag = make_agent([classify(label(1, polarity="bull"), label(2, severity="huge"))])
    res = ag.run()
    assert res.stop_reason == STOP_OUTPUT_INVALID
    assert ag.items == {}
    assert ag.contract_errors >= A.MAX_CONSECUTIVE_FAILURES


def test_entity_type_commodity_is_rejected_with_mapping_hint():
    """实测缺口:模型会自造 `commodity` 表示大宗商品/期货 —— 拒绝并**给出映射指引**。

    枚举不偷偷加值(目标形态 §2.1:新增类型需人工确认);缺口已记入文档供 P2 复核。
    """
    bad = label(1, entities=[{"name": "焦煤期货", "canonical": "焦煤期货",
                              "type": "commodity", "role": "actor"}])
    with pytest.raises(ContractError, match="commodity"):
        A.label_from_dict(bad, pool=POOL, input_ids={1})
    with pytest.raises(ContractError, match="industry"):
        A.label_from_dict(bad, pool=POOL, input_ids={1})
    ok = label(1, entities=[{"name": "焦煤期货", "canonical": "焦煤期货",
                             "type": "other", "role": "actor"}])
    assert A.label_from_dict(ok, pool=POOL, input_ids={1}).entities[0].type == "other"


def test_unknown_action_is_not_executed_and_returns_observation():
    ag = make_agent([{"tool": "delete_everything", "args": {}},
                     classify(label(1), label(2)), finalize(1, 2)])
    res = ag.run()
    assert res.stop_reason == STOP_FINALIZED          # 单次越界不致命
    assert len(res.items) == 2


def test_batch_calls_exhausted():
    """★ 验收硬项(预算第一级):单批调用上限耗尽 → 该批 degraded 且如实记账。"""
    ag = make_agent([classify(label(1))],
                    budget=NewsBudget(max_steps=50, max_calls=50, max_batch_calls=3))
    res = ag.run()
    assert res.stop_reason == STOP_BATCH_CALLS
    assert res.calls_used == 3
    assert res.degraded is True
    assert res.processed_ids == [1]                   # 已产出的标签不丢


def test_rejected_actions_do_not_consume_call_budget():
    """★ 回归:被拒的动作**不扣调用预算**,否则 `MAX_CONSECUTIVE_FAILURES` 与
    `MAX_BATCH_CALLS` 抢跑,阈值变成结构上不可达 —— 满屏垃圾输出会被记成
    「某批反复深挖」,覆盖率账单的归因就错了。真实成本仍如实进 `calls_used`。
    """
    assert A.MAX_CONSECUTIVE_FAILURES >= 2
    ag = make_agent([classify(label(1)), {"tool": "bogus", "args": {}}],
                    budget=NewsBudget(max_steps=50, max_calls=2, max_batch_calls=2))
    res = ag.run()
    assert res.stop_reason == STOP_OUTPUT_INVALID     # 归因正确,不是 batch_calls_exhausted
    assert ag.rejected_calls == A.MAX_CONSECUTIVE_FAILURES
    assert res.calls_used == 1 + A.MAX_CONSECUTIVE_FAILURES   # 账单诚实:含被拒的调用


def test_total_calls_exhausted_blocks_later_batches():
    """★ 验收硬项(预算第二级):总量上限跨批生效 —— 后面的批一次都调不动。"""
    run = A.run_agent(_raw(2), POOL, run_id="r", batch_size=1,
                      budget=NewsBudget(max_steps=50, max_calls=3, max_batch_calls=50),
                      next_action=auto_driver(do_finalize=False))
    assert run.report["batches_total"] == 2
    assert run.batches[0].stop_reason == STOP_CALLS_TOTAL
    assert run.batches[0].calls_used == 3
    assert run.batches[1].stop_reason == STOP_CALLS_TOTAL
    assert run.batches[1].calls_used == 0             # 后面的批一次都没调
    assert run.report["calls_total"] == 3


def test_steps_exhausted_is_reported_as_circuit_breaker():
    ag = make_agent([classify(label(1))],
                    budget=NewsBudget(max_steps=1, max_calls=50))
    res = ag.run()
    assert res.stop_reason == STOP_STEPS_EXHAUSTED
    assert res.degraded is True


def test_output_invalid_after_consecutive_failures():
    ag = make_agent([{"tool": "bogus", "args": {}}])
    res = ag.run()
    assert res.stop_reason == STOP_OUTPUT_INVALID
    assert res.calls_used == A.MAX_CONSECUTIVE_FAILURES
    assert res.processed_ids == []


def test_contract_error_returns_observation_to_model():
    """违约不是静默降级:错误文本要回到模型看得见的地方。"""
    ag = make_agent([classify(label(1, polarity="bull")), classify(label(1), label(2)),
                     finalize(1, 2)])
    ag.run()
    assert any("[reject]" in p and "polarity" in p for p in ag.next_action.prompts)


def test_mark_uncertain_marks_fields_without_changing_values():
    ag = make_agent([classify(label(1), label(2)),
                     {"tool": "mark_uncertain", "args": {"id": 1, "fields": ["severity"]}},
                     finalize(1, 2)])
    res = ag.run()
    it = next(i for i in res.items if i.id == 1)
    assert it.uncertain_fields == ["severity"]
    assert it.severity == "medium"                    # 只标记,不改值


def test_mark_uncertain_rejects_unknown_field():
    ag = make_agent([classify(label(1)), classify(label(2)),
                     {"tool": "mark_uncertain", "args": {"id": 1, "fields": ["confidence"]}},
                     finalize(1, 2)])
    res = ag.run()
    assert res.stop_reason == STOP_FINALIZED          # 单次违约不致命
    assert next(i for i in res.items if i.id == 1).uncertain_fields == []


def test_self_critique_applies_fix_and_records_before_after():
    critique = lambda _p: '{"verdicts":[{"id":1,"field":"severity","after":"high",' \
                          '"reason":"波及面更大"}]}'
    ag = make_agent([classify(label(1), label(2)),
                     {"tool": "self_critique", "args": {"message_ids": [1]}},
                     finalize(1, 2)], critique_fn=critique)
    res = ag.run()
    it = next(i for i in res.items if i.id == 1)
    assert it.severity == "high"
    assert ag.critique_runs == 1
    assert ag.critique_records == [{"message_id": 1, "field": "severity",
                                    "before_val": "medium", "after_val": "high",
                                    "reason": "波及面更大"}]


def test_self_critique_invalid_value_keeps_original():
    critique = lambda _p: '{"verdicts":[{"id":1,"field":"severity","after":"超高"}]}'
    ag = make_agent([classify(label(1), label(2)),
                     {"tool": "self_critique", "args": {"message_ids": [1]}},
                     finalize(1, 2)], critique_fn=critique)
    res = ag.run()
    assert next(i for i in res.items if i.id == 1).severity == "medium"
    assert ag.critique_records == []                  # 非法修正不记账


def test_self_critique_no_change_is_not_recorded():
    critique = lambda _p: '{"verdicts":[{"id":1,"field":"severity","after":"medium"}]}'
    ag = make_agent([classify(label(1), label(2)),
                     {"tool": "self_critique", "args": {"message_ids": [1]}},
                     finalize(1, 2)], critique_fn=critique)
    ag.run()
    assert ag.critique_records == []                  # 修正率的分母要干净


def test_self_critique_on_unlabeled_id_rejected():
    critique = lambda _p: '{"verdicts":[]}'
    ag = make_agent([classify(label(1)), classify(label(2)),
                     {"tool": "self_critique", "args": {"message_ids": [99]}},
                     finalize(1, 2)], critique_fn=critique)
    res = ag.run()
    assert res.stop_reason == STOP_FINALIZED
    assert ag.critique_runs == 0


def test_lookup_pool_does_not_consume_call_budget():
    """`lookup_pool` 是确定性本地查询:不扣调用预算,模型才会放心用它核对池子。

    行为化断言:预算只够 classify + finalize,若 lookup 也扣预算,本批会因
    `calls_exhausted` 停住 —— 能 finalize 就证明它免费。
    """
    ag = make_agent([{"tool": "lookup_pool", "args": {"query": "半导体"}},
                     classify(label(1), label(2)), finalize(1, 2)],
                    budget=NewsBudget(max_steps=50, max_calls=2, max_batch_calls=5))
    res = ag.run()
    assert res.stop_reason == STOP_FINALIZED
    assert res.calls_used == 3                        # 三次决策都是真实 LLM 调用
    assert any("lookup_pool" in p for p in ag.next_action.prompts)   # 观察回到了模型


# ================================================================ run_agent

def _raw(n: int, start: int = 1) -> list[dict]:
    return [{"id": i, "time": f"2026-09-08T{(i % 24):02d}:00", "source": "sina",
             "text": f"消息{i}"} for i in range(start, start + n)]


def test_split_batches_orders_newest_first():
    msgs = [msg(i, time=f"2026-09-08T{i:02d}:00") for i in range(1, 5)]
    bs = A.split_batches(msgs, batch_size=2)
    assert [[m.id for m in b] for b in bs] == [[4, 3], [2, 1]]


def test_run_agent_splits_and_reports():
    ids = list(range(1, 6))
    run = A.run_agent(_raw(5), POOL, run_id="r", next_action=auto_driver(),
                      batch_size=5)
    assert run.report["batches_total"] == 1
    assert run.report["batches_finalized"] == 1
    assert run.report["input_count"] == 5
    assert run.report["processed_count"] == 5
    assert run.report["degraded"] is False
    assert run.report["stop_reasons"] == {"b01": STOP_FINALIZED}
    assert run.processed_ids() == set(ids)
    assert run.report["calls_total"] == 2             # classify + finalize
    assert run.report["calls_total"] == sum(run.report["calls_by_batch"].values())
    assert set(run.report) >= {"run_id", "calls_total", "calls_by_batch", "steps_used",
                               "max_steps_hit", "critique_runs", "critique_fixes",
                               "batches_finalized", "skipped_no_id", "rejected_calls"}


def test_run_agent_multi_batch_uses_derived_budget():
    """44 批的实测规模下,预算由批次数推导 —— 正常轮次**不应**触发熔断。"""
    run = A.run_agent(_raw(6), POOL, run_id="r", next_action=auto_driver(),
                      batch_size=2)
    assert run.report["batches_total"] == 3
    assert run.report["batches_finalized"] == 3
    assert run.report["max_steps_hit"] is False
    assert run.report["degraded"] is False
    assert all(b.stop_reason == STOP_FINALIZED for b in run.batches)


def test_run_agent_skips_raw_without_id_and_counts_it():
    """没有 id 就没有覆盖率凭据 —— 跳过并计数,不能冒充输入集成员。"""
    raw = _raw(2) + [{"id": None, "time": "2026-09-08T03:00", "source": "sina",
                      "text": "无 id 的消息"}]
    run = A.run_agent(raw, POOL, run_id="r", batch_size=50,
                      next_action=Script([classify(label(1), label(2)),
                                          finalize(1, 2)]))
    assert run.report["raw_count"] == 3
    assert run.report["input_count"] == 2
    assert run.report["skipped_no_id"] == 1


def test_run_agent_stops_after_consecutive_invalid_batches():
    """LLM 不可达时**不把预算烧光**:连续 2 批输出失败后,其余如实记为 skipped。

    ⚠️ **显式钉并发=1**:该断言描述的是**串行**语义(逐批判定)。
    并发下熔断在**波边界**判定,一波内已启动的批次不中断 —— 语义不同。
    不显式钉的话,本用例会读真实 `settings.yaml`,配置一改就假红。
    """
    run = A.run_agent(_raw(4), POOL, run_id="r", batch_size=1,
                      chat_fn=lambda _m: "", budget=NewsBudget(
                          max_steps=100, max_calls=100, max_batch_calls=10),
                      cfg={"news": {"agent": {"batch_concurrency": 1}}})
    reasons = [b.stop_reason for b in run.batches]
    assert reasons[0] == STOP_OUTPUT_INVALID
    assert reasons[1] == STOP_OUTPUT_INVALID
    assert reasons[2] == STOP_SKIPPED and reasons[3] == STOP_SKIPPED
    assert run.report["calls_total"] == 2 * A.MAX_CONSECUTIVE_FAILURES
    assert run.report["degraded"] is True


def test_run_agent_breaker_at_wave_boundary_under_concurrency():
    """★ 并发下熔断在**波边界**判定 → 最多多跑 `concurrency-1` 批。

    这是并发的**已知语义代价**(不是 bug):一波内的批次已并行启动,无法中断。
    用 `concurrency=3` + 9 个单条批次验证:
    第 1 波 3 批全部跑完(都是 output_invalid)后才判定熔断 → 其余 6 批 skipped。
    """
    run = A.run_agent(_raw(9), POOL, run_id="r", batch_size=1,
                      chat_fn=lambda _m: "", budget=NewsBudget(
                          max_steps=200, max_calls=200, max_batch_calls=10),
                      cfg={"news": {"agent": {"batch_concurrency": 3}}})
    reasons = [b.stop_reason for b in run.batches]
    assert reasons[:3] == [STOP_OUTPUT_INVALID] * 3, \
        f"第 1 波 3 批应都跑完(波内不中断),实际 {reasons}"
    assert reasons[3:] == [STOP_SKIPPED] * 6, \
        f"第 2 波起应全部 skipped,实际 {reasons}"
    # 批序必须稳定(账单/工作流依赖顺序)
    assert [b.batch_id for b in run.batches] == [f"b{i:02d}" for i in range(1, 10)]


def test_run_agent_breaker_does_not_skip_fully_reused_batches():
    """★ 熔断触发后,**整批已复用**的批次不该被记成 `skipped`。

    熔断的目的是"停止烧调用",而复用批次**根本不烧调用**。若无条件 skip:
      - 明明有标签的消息被记成未处理 → 覆盖率假性下跌;
      - `degraded=True` → 下一轮又得重跑,复用白做。

    构造:批大小 1,共 4 批;前 2 批必失败(触发熔断,阈值 2),
    后 2 批**全部已复用** → 应仍是 finalized。
    """
    from alphaprism.news.agent import label_from_dict

    msgs = [msg(i) for i in (1, 2, 3, 4)]
    # ⚠️ `split_batches` 按时间**倒序**切批(批 1 = 最新),而 `msg(i)` 的时间是
    # `T{i:02d}:00` → id 越大越新 → 批序 = [4, 3, 2, 1]。
    # 要让**后两批**(批 3、4 = id 2、1)可复用,必须复用 id **1、2**。
    reuse = {i: label_from_dict(label(i)) for i in (1, 2)}

    # 前两批返回空(非法输出)→ 连续 2 次 invalid → 熔断
    script = Script([{}, {}], repeat_last=True)
    run = A.run_agent([{"id": m.id, "time": m.time, "source": m.source, "text": m.text}
                       for m in msgs], POOL, run_id="brk", batch_size=1,
                      next_action=script, reuse=reuse,
                      budget=NewsBudget(max_steps=100, max_calls=100, max_batch_calls=10))

    reasons = [b.stop_reason for b in run.batches]
    assert reasons[:2] == [STOP_OUTPUT_INVALID, STOP_OUTPUT_INVALID], reasons
    # ★ 后两批已复用 → 不得被 skip
    assert reasons[2:] == [STOP_FINALIZED, STOP_FINALIZED], \
        f"已复用的批次被熔断误伤: {reasons}"
    assert run.report["reused_count"] == 2
    # 覆盖率:4 条里 2 条有标签(复用)+ 2 条失败 → 不得因熔断而多丢
    assert {b.batch_id: b.degraded for b in run.batches}["b03"] is False
    assert {b.batch_id: b.degraded for b in run.batches}["b04"] is False


def test_run_agent_writes_trace(tmp_path):
    from alphaprism.news.trace import NewsTrace
    tr = NewsTrace("r-trace", base_dir=tmp_path)
    A.run_agent(_raw(2), POOL, run_id="r-trace", trace=tr, batch_size=50,
                next_action=Script([classify(label(1), label(2)), finalize(1, 2)]))
    kinds = [e["kind"] for e in tr.read_all()]
    assert kinds[0] == "run_meta" and kinds[-1] == "run_end"
    assert "action" in kinds and "batch_end" in kinds and "classify" in kinds


def test_run_agent_persists_critique_records(tmp_path):
    from alphaprism.db import connect, init_db
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    try:
        critique = lambda _p: '{"verdicts":[{"id":1,"field":"severity","after":"high"}]}'
        A.run_agent(_raw(2), POOL, run_id="r", conn=conn, batch_size=50,
                    critique_fn=critique,
                    next_action=Script([classify(label(1), label(2)),
                                        {"tool": "self_critique",
                                         "args": {"message_ids": [1]}},
                                        finalize(1, 2)]))
        rows = conn.execute("SELECT run_id, message_id, field, before_val, after_val, "
                            "verdict FROM news_critique").fetchall()
        assert len(rows) == 1
        assert (rows[0]["run_id"], rows[0]["message_id"], rows[0]["field"]) == ("r", 1, "severity")
        assert (rows[0]["before_val"], rows[0]["after_val"]) == ("medium", "high")
        assert rows[0]["verdict"] is None             # 由 P4b 回填
    finally:
        conn.close()


def test_batch_result_validates_against_input_ids():
    with pytest.raises(ContractError, match="幻觉|不在"):
        BatchResult(batch_id="b01", processed_ids=[1],
                    items=[A.label_from_dict(label(2), pool=POOL, input_ids={1, 2})]
                    ).validate(input_ids={1})


# ================================================================ 提示词

def test_glossary_covers_every_enum_value():
    """提示词与契约**不得漂移**:每个封闭取值都要有中文对照,反之亦然。"""
    pairs = [(P.SCOPE_CN, SCOPE), (P.POLARITY_CN, POLARITY), (P.SEVERITY_CN, SEVERITY),
             (P.TRANSMISSION_CN, TRANSMISSION), (P.EVENT_TYPE_CN, EVENT_TYPE),
             (P.ENTITY_TYPE_CN, ENTITY_TYPE), (P.GROUP_CONFIDENCE_CN, GROUP_CONFIDENCE)]
    for mapping, enum in pairs:
        assert set(mapping) == set(enum), (mapping, enum)


def test_prompt_lists_all_15_event_types_and_9_rules():
    sp = P.system_prompt()
    for et in EVENT_TYPE:
        assert et in sp
    # 8 → 9:2026-09-27 新增 `price_echo vs contract_order`(实测三模型一致把
    # "有签约动作的消息"判成 price_echo,而 price_echo 不进灯 → 事件对灯不可见)
    assert len(P.DISAMBIGUATION_RULES) == 9
    for r in P.DISAMBIGUATION_RULES:
        assert r["left"] in sp and r["right"] in sp


def test_prompt_forbids_event_type_values_in_transmission():
    """★ 硬约束:transmission 不得填 event_type 的取值(2026-10-02 补)。

    实测动机:消息 11720 被模型填成 `transmission:["supply_chain","geopolitics"]`
    —— `geopolitics` 是 event_type 的取值,不是渠道 → 契约逐条拒绝 → 补发 2 轮
    返回**逐字相同**的非法值 → 该批 `output_invalid` → 整轮 degraded。
    与既有那条"不要把 event_type 填进 scope"同体例(§15.2 的 GLM 失败同型)。

    ★ 配对消融(2026-10-02,单条真实消息):加规则前 2/2 返回非法值;
      加规则后首轮即返回合法渠道 `["supply_chain","sentiment","commodity"]`。
    """
    for sp in (P.system_prompt(), P.l1_system_prompt()):
        assert "transmission" in sp
        assert "不要把 event_type 的取值填进去" in sp, "L1/L0 提示词缺该硬约束"
        assert "geopolitics" in sp and "sanction" in sp   # 举例里点名这两个高频混淆值


def test_repair_prompt_renders_rejection_reasons():
    """补发提示词要**逐条渲染**被拒原因(它承诺过"原因见下")。"""
    from alphaprism.news.contract import Msg
    msgs = [Msg(id=7, time="2026-10-02T13:00", source="sina", text="俄粮食出口受阻")]
    reasons = ["id=7: transmission='geopolitics' 不在合法枚举内;"
               "合法取值:['commodity','fx','liquidity','other','policy',"
               "'risk_appetite','sentiment','supply_chain']"]
    body = P.l1_repair_prompt(msgs, reasons)
    assert "未被接受" in body
    assert "transmission='geopolitics'" in body          # 原因真的在里面
    assert "id=7" in body                                # 消息也在
    # 不给原因时退化为旧形态(不崩、不编造)
    plain = P.l1_repair_prompt(msgs)
    assert "被拒的原因" not in plain and "id=7" in plain


def test_priority_order_matches_target_doc():
    """通用优先级必须与目标形态 §2.1 一致(重叠时按序取先命中者)。

    ⚠️ 消歧规则与优先级组**不是一对一**:如 `sanction vs regulatory_action`
    靠"看主体"判定,不进优先级表。故这里分别断言,不强行映射。

    ★ 2026-09-27 新增第 5 组 `contract_order > price_echo`(规则 9)。
      只写实测过的那条边界,**不编造全序** —— 曾写成 13 项链,链内前 12 项之间
      并没有优先级,渲染出来会误导模型推断不存在的次序。
    """
    assert [tuple(g) for g in P.PRIORITY_ORDER] == [
        ("sanction", "tariff", "geopolitics"),
        ("regulatory_action", "corporate_earnings"),
        ("mna", "equity_change"),
        ("price_echo", "data_release"),
        ("contract_order", "price_echo"),
    ]
    for r in P.DISAMBIGUATION_RULES:
        assert r["left"] in EVENT_TYPE and r["right"] in EVENT_TYPE
        assert r["rule"].strip()
        assert r["probe"]["event_type"] in EVENT_TYPE
        assert r["probe"]["expect"] in EVENT_TYPE


def test_price_echo_is_last_in_priority_order():
    """★ `price_echo` 不得在"有事件"的类型**之前**。

    这条防的是"顺手把 price_echo 往前挪" —— 它一旦优先,就会吞掉真实事件,
    而 price_echo 按 §3.3 不进灯,吞掉等于对灯完全不可见。
    唯一例外是 `price_echo > data_release`(A.5.2 定的,纯价格数字优先于统计发布)。
    """
    for group in P.PRIORITY_ORDER:
        if "price_echo" not in group:
            continue
        if group == ("price_echo", "data_release"):
            continue
        assert group[-1] == "price_echo", f"price_echo 必须在该组最后: {group}"


def test_prompt_states_processed_ids_requirement_and_no_confidence():
    sp = P.system_prompt()
    assert "processed_ids" in sp
    assert "列出 id 才算" in sp
    # 已删除的**消息级** confidence 不得回流(分组置信度 group_confidence 是保留项)
    assert '"confidence"' not in sp
    assert "group_confidence" in sp


def test_prompt_closed_enum_wording_is_not_open_ended():
    """事件类型必须是**封闭枚举**,不能写成"货币政策、公司财报…等"的开放列表。"""
    sp = P.system_prompt()
    assert "封闭枚举" in sp
    assert "等" not in P.EVENT_TYPE_CN["other"].replace("(兜底)", "")  # 逃生口不当开放词


def test_batch_prompt_includes_pool_and_message_ids():
    inp = BatchInput(run_id="r", batch_id="b01", messages=[msg(7)], pool=POOL,
                     budget=BudgetView(1, 1, 1, 1), cross_ref={"半导体": "+1.2%"})
    text = P.batch_prompt(inp)
    assert "id=7" in text and "688012" in text and "881121.TI" in text
    assert "半导体" in text


def test_critique_prompt_only_asks_for_corrections():
    it = A.label_from_dict(label(3), pool=POOL, input_ids={3})
    text = P.critique_prompt([msg(3)], [it])
    assert "只输出**需要修正**的项" in text and "verdicts" in text


# ================================================================ DDL(P1 三表)

@pytest.fixture()
def conn(tmp_path):
    from alphaprism.db import connect, init_db
    c = connect(tmp_path / "t.db")
    init_db(c)
    yield c
    c.close()


def test_p1_tables_and_columns(conn):
    assert {r["name"] for r in conn.execute("PRAGMA table_info(news_label)")} == {
        "message_id", "run_id", "trade_date", "scope", "polarity", "severity",
        "transmission", "event_type", "event_label", "actor_id", "actor_name",
        "pool_impact", "uncertain_fields", "secondary_events", "reasoning",
        "inconsistent", "degraded", "created_at",
        # ③④ 新增:实体列表(看板 entity_type 维度)+ 最长匹配计数
        "entities", "alias_candidates", "longest_match",
        # ★ L1 的原始 `actor`(判定层字段,复用轮靠它重构输入)
        "actor",
        # ★ L2 展示打分(2026-10-01):importance / 理由 / 增强来源轮
        "importance", "importance_reason", "l2_run_id"}
    assert {r["name"] for r in conn.execute("PRAGMA table_info(news_critique)")} == {
        "id", "run_id", "message_id", "field", "before_val", "after_val",
        "verdict", "created_at"}
    assert {"calls_by_batch", "coverage", "uncovered_reason", "lamp_hits",
            "critique_runs", "critique_fixes", "max_steps_hit",
            "fallback_used"} <= {r["name"] for r in conn.execute(
                "PRAGMA table_info(news_run)")}


def test_news_label_primary_key_is_message_id_only(conn):
    """★ 主键必须是 `message_id` **单列**:加 run_id 会让同一消息跨 run 重复计数
    → 验证做两遍 → 应验率分母虚增(§4.1)。"""
    pk = [r["name"] for r in conn.execute("PRAGMA table_info(news_label)")
          if r["pk"]]
    assert pk == ["message_id"]


def test_p0_table_still_intact(conn):
    assert {r["name"] for r in conn.execute("PRAGMA table_info(news_raw)")} == {
        "id", "run_id", "trade_date", "ts", "source", "text", "cross", "fetched_at"}
