# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""L2 增强层验收(2026-09-27 两级架构)。**全部离线。**

要钉住三条:
  ① **只补三个字段** —— 判定字段一个都不许动(否则 L2 就上了灯的关键路径);
  ② **对象是事件簇代表**,不是全部消息(1,346 → 152,决定成本);
  ③ **L2 失败 → 只是细节少了**,`degraded` 只描述 L2,**绝不改变灯**。
"""
from __future__ import annotations

import json
import time

import pytest

from alphaprism.news import l2 as L2
from alphaprism.news.contract import LabelItem, PoolView

POOL = PoolView(
    industries=[{"code": "881121.TI", "name": "半导体"}],
    symbols=[{"symbol": "688012", "name": "中微公司", "sectors": ["881121.TI"]}],
)


def _raw(mid: int, text: str = "") -> dict:
    return {"id": mid, "time": f"2026-09-27T{mid % 24:02d}:00", "source": "sina",
            "text": text or f"消息 {mid}"}


def _item(mid: int, **over) -> LabelItem:
    kw = {"id": mid, "scope": "macro_policy", "polarity": "bearish",
          "severity": "high", "event_type": "sanction", "actor": "美国",
          "transmission": ["policy"]}
    kw.update(over)
    return LabelItem(**kw)


def _l2_json(mid: int, **over) -> str:
    d = {"id": mid,
         "entities": [{"name": "美国", "canonical": "美国", "type": "country",
                       "role": "actor"}],
         "event_label": "美国制裁伊朗",
         "reasoning": "官方制裁,属政策类利空"}
    d.update(over)
    return json.dumps({"items": [d]}, ensure_ascii=False)


class Cfg:
    def __init__(self, d):
        self._d = d

    def get(self, *keys, default=None):
        node = self._d
        for k in keys:
            if not isinstance(node, dict) or k not in node:
                return default
            node = node[k]
        return node


def _cfg(**agent):
    return Cfg({"news": {"agent": agent}})


# ---------------------------------------------------------------- ① 只补三个字段

def test_only_display_fields_are_written():
    """★ L2 只写 `entities`/`event_label`/`reasoning` —— 判定字段一个都不动。

    这是"L2 不上灯的关键路径"的**落点**:如果 L2 能改 `severity`,
    它就又回到了安全路径上,而它可以失败。
    """
    it = _item(1)
    before = (it.scope, it.polarity, it.severity, it.event_type, it.actor,
              list(it.transmission), it.pool_impact.industries, it.pool_impact.symbols)
    got, fails = L2.parse_l2_items(_l2_json(1), {1})
    assert fails == []
    assert L2.apply_enrichment(it, got[1]) is True
    after = (it.scope, it.polarity, it.severity, it.event_type, it.actor,
             list(it.transmission), it.pool_impact.industries, it.pool_impact.symbols)
    assert before == after, "判定字段一个都不许变"
    assert it.entities and it.event_label and it.reasoning


def test_l2_output_cannot_carry_judgement_fields():
    """即使模型硬塞 `severity`,也不得被写进去(未知字段忽略 + 白名单写回)。"""
    it = _item(1, severity="low")
    payload = json.loads(_l2_json(1))
    payload["items"][0]["severity"] = "high"          # 模型越权
    payload["items"][0]["polarity"] = "bullish"
    got, _ = L2.parse_l2_items(json.dumps(payload, ensure_ascii=False), {1})
    L2.apply_enrichment(it, got[1])
    assert it.severity == "low" and it.polarity == "bearish", \
        "L2 不得改判定字段"


def test_enrichment_reports_whether_anything_changed():
    it = _item(1)
    got, _ = L2.parse_l2_items(_l2_json(1), {1})
    assert L2.apply_enrichment(it, got[1]) is True
    assert L2.apply_enrichment(it, got[1]) is False, "第二次无变化必须返回 False(诚实计数)"


# ---------------------------------------------------------------- ② 对象选择

def test_targets_are_event_cluster_representatives():
    """★ L2 对象 = **事件簇代表**,不是全部消息(决定成本:1,346 → ~152)。"""
    items = {i: _item(i) for i in range(1, 6)}
    events = [{"representative_id": 1, "member_ids": [1, 2]},
              {"representative_id": 3, "member_ids": [3, 4, 5]}]
    assert L2.select_targets(events, items) == [1, 3]


def test_targets_skip_unknown_and_dedup():
    items = {1: _item(1)}
    events = [{"representative_id": 1}, {"representative_id": 1},
              {"representative_id": 99},          # 不在 items 里 → 跳过
              {"representative_id": None}]
    assert L2.select_targets(events, items) == [1]


def test_lamp_candidates_are_a_subset_of_list():
    """§3.3 的灯候选是 §3.4 列表准入的**子集** → 只取列表代表就覆盖了灯候选。

    (两者都要求"宏观 或 池内锚定";灯只多 `bearish` + 非 `price_echo` 两个条件。)
    """
    from alphaprism.news.contract import PoolImpact
    from alphaprism.news.workflow import Event, admit_to_lamp, admit_to_list
    for scope, pol, et, pi in [
            ("macro_policy", "bearish", "sanction", {}),
            ("industry", "bearish", "mna", {"symbols": ["688012"]}),
            ("company", "bearish", "mna", {"industries": ["881121.TI"]}),
            ("macro_policy", "neutral", "data_release", {}),
    ]:
        ev = Event(actor_id="X", direction="down", event_type=et,
                   severity="medium", polarity=pol, scope=scope,
                   pool_impact=pi)
        if admit_to_lamp(ev):
            assert admit_to_list(ev), f"灯候选必须是列表的子集: {scope}/{pol}/{et}"


# ---------------------------------------------------------------- ③ 失败不影响灯

def test_l2_failure_does_not_touch_labels():
    """★ L2 挂了 → 标签**一个字段都不变**,只记 `degraded`。"""
    items = {1: _item(1)}
    def boom(messages):
        raise RuntimeError("L2 provider down")
    run = L2.run_l2([_raw(1)], POOL, items, [1], cfg=_cfg(), chat_fn=boom)
    assert run.degraded is True and run.error
    assert run.updated == 0
    it = items[1]
    assert it.entities == [] and it.event_label == "" and it.reasoning == ""
    assert (it.scope, it.polarity, it.severity) == ("macro_policy", "bearish", "high")


def test_l2_never_raises_even_on_garbage():
    """垃圾输出不得抛异常(它是增强层,不该毁掉整轮盘前)。"""
    items = {1: _item(1)}
    run = L2.run_l2([_raw(1)], POOL, items, [1], cfg=_cfg(),
                    chat_fn=lambda m: "这不是 JSON")
    assert run.degraded is True
    assert run.updated == 0


def test_l2_rejects_hallucinated_ids():
    items = {1: _item(1)}
    run = L2.run_l2([_raw(1)], POOL, items, [1], cfg=_cfg(),
                    chat_fn=lambda m: _l2_json(999))
    assert run.rejected >= 1
    assert items[1].entities == [], "幻觉 id 不得写进任何条目"


def test_empty_targets_is_a_noop():
    run = L2.run_l2([], POOL, {}, [], cfg=_cfg(),
                    chat_fn=lambda m: (_ for _ in ()).throw(AssertionError("不该调用")))
    assert run.targets == 0 and run.calls == 0 and run.degraded is False


# ---------------------------------------------------------------- 正常路径

def test_happy_path_enriches_and_reports():
    items = {i: _item(i) for i in (1, 2)}
    def chat(messages):
        return json.dumps({"items": [
            json.loads(_l2_json(i))["items"][0] for i in (1, 2)]},
            ensure_ascii=False)
    run = L2.run_l2([_raw(1), _raw(2)], POOL, items, [1, 2], cfg=_cfg(), chat_fn=chat)
    assert run.calls == 1 and run.updated == 2 and run.degraded is False
    assert all(items[i].entities for i in (1, 2))
    rep = run.to_report()
    assert rep["l2_targets"] == 2 and rep["l2_updated"] == 2 and rep["l2_calls"] == 1


def test_batching_splits_large_target_sets():
    items = {i: _item(i) for i in range(1, 8)}
    calls = []
    def chat(messages):
        calls.append(messages[0]["content"])
        ids = [int(l.split("=")[1].split()[0]) for l in messages[0]["content"].splitlines()
               if l.startswith("- id=")]
        return json.dumps({"items": [json.loads(_l2_json(i))["items"][0] for i in ids]},
                          ensure_ascii=False)
    run = L2.run_l2([_raw(i) for i in range(1, 8)], POOL, items, list(range(1, 8)),
                    cfg=_cfg(l2_batch_size=3), chat_fn=chat)
    assert run.calls == 3, f"7 条 / 每批 3 → 3 次;实际 {run.calls}"
    assert run.updated == 7


def test_invalid_entity_is_dropped_per_item():
    """单条实体非法只丢该条,其余照常增强(逐条接纳)。"""
    items = {1: _item(1), 2: _item(2)}
    def chat(messages):
        return json.dumps({"items": [
            {"id": 1, "entities": [{"name": "x", "canonical": "x",
                                    "type": "不存在", "role": "actor"}],
             "event_label": "坏", "reasoning": ""},
            json.loads(_l2_json(2))["items"][0]]}, ensure_ascii=False)
    run = L2.run_l2([_raw(1), _raw(2)], POOL, items, [1, 2], cfg=_cfg(), chat_fn=chat)
    assert run.rejected == 1
    assert items[1].entities == [] and items[2].entities, "好的那条必须照常增强"


def test_l2_pin_inherits_l1_by_default():
    """★ L2 **默认继承 L1 的钉死项** —— 不钉死时 `llm.chat` 会沿 provider 链一路换模型。

    实测(2026-09-27 全窗验收跑):一次 L2 调用真的落到了 `groq/openai/gpt-oss-20b`
    (403 之后才换走)→ **同一批数据的 `entities` 由不同模型标过**。
    而 `entities` 是看板「实体类型 / 实体归一化」两个板块的**唯一数据源**,
    也是"这一行是谁标的"这个问题的答案。
    """
    cfg = Cfg({"news": {"agent": {"l1_models": [
        {"provider": "modelscope", "model": "Qwen/Qwen3.5-27B"}]}}})
    assert L2.l2_pinned_models(cfg) == [("modelscope", "Qwen/Qwen3.5-27B")]
    # `l1_models` 也缺席 → 两者都空(L2 侧会**告警**,不是静默不限制)
    assert L2.l2_pinned_models(Cfg({"news": {"agent": {}}})) == []


def test_l2_pin_can_be_overridden_explicitly():
    """给 L2 单独配更便宜的模型是合理的(它不影响灯),但必须是**显式**的。"""
    cfg = Cfg({"news": {"agent": {
        "l1_models": [{"provider": "modelscope", "model": "Qwen/Qwen3.5-27B"}],
        "l2_models": ["zhipu/glm-4-flash-250414"]}}})
    assert L2.l2_pinned_models(cfg) == [("zhipu", "glm-4-flash-250414")]
    # 显式置空 = 不限制(是刻意为之,不是"忘了填"的后果)
    assert L2.l2_pinned_models(Cfg({"news": {"agent": {"l2_models": []}}})) == []


def test_l2_locks_to_one_model(monkeypatch):
    """★ **L2 一轮只用一个模型**:优先用调用方给的(本轮 L1 选中的那个)。

    反例(实测真发生过):把整张候选表塞进 `restrict_to` → "哪个先答上算哪个",
    `entities` 由不同模型标过 → 看板口径与来源都不可追溯。
    """
    import alphaprism.llm as LL

    calls: list = []

    def fake_chat(messages, *, cfg=None, temperature=None, max_tokens=None,
                  timeout=None, thinking=None, restrict_to=None):
        calls.append(tuple(tuple(x) for x in (restrict_to or ())))
        ids = [int(l.split("=")[1].split()[0])
               for l in messages[0]["content"].splitlines() if l.startswith("- id=")]
        return json.dumps({"items": [json.loads(_l2_json(i))["items"][0] for i in ids]},
                          ensure_ascii=False)

    monkeypatch.setattr(LL, "chat", fake_chat)
    cfg = Cfg({"news": {"agent": {"l1_models": [
        {"provider": "a", "model": "1"}, {"provider": "b", "model": "2"}]}}})
    raw, targets = [_raw(i) for i in (1, 2, 3)], [1, 2, 3]
    # 调用方指定(正常是 pipeline 把 L1 的选择传下来) → 锁它
    L2.run_l2(raw, POOL, {i: _item(i) for i in targets}, targets, cfg=cfg,
              batch_size=3, model=("b", "2"))
    assert calls and all(c == (("b", "2"),) for c in calls), calls
    # 没指定 → 取候选**第一个**,绝不是整张表
    calls.clear()
    L2.run_l2(raw, POOL, {i: _item(i) for i in targets}, targets, cfg=cfg,
              batch_size=3)
    assert calls and all(c == (("a", "1"),) for c in calls), calls


def test_shipped_config_pins_l2_to_l1_model():
    """★ 出厂配置下 L2 与 L1 **同源**:否则看板两个板块的口径会随调用漂移。"""
    from alphaprism.config import Config
    from alphaprism.news.l1 import l1_pinned_models

    cfg = Config()
    assert L2.l2_pinned_models(cfg) == l1_pinned_models(cfg) != []


# ---------------------------------------------------------------- 并发
#
# ⚠️ 为什么 L2 需要并发(实测驱动):一次全窗 run 的 L2 目标是 **727 条**
# (不是设计时估的 152),每批 30 = 25 次调用,**串行 17.5 min** ——
# 比 L1 本身(11.6 min)还贵,而它只产出展示字段。

def _slow_chat(delay: float = 0.05, calls: list | None = None):
    """每条消息一个实体,并 `sleep(delay)` —— 用来量并发有没有真的并行。"""
    def chat(messages):
        if calls is not None:
            calls.append(messages[0]["content"])
        time.sleep(delay)
        ids = [int(l.split("=")[1].split()[0])
               for l in messages[0]["content"].splitlines() if l.startswith("- id=")]
        return json.dumps({"items": [json.loads(_l2_json(i))["items"][0] for i in ids]},
                          ensure_ascii=False)
    return chat


def test_concurrency_preserves_result_and_updated_count():
    """并发只改时序,不改结果:每批调用数、增强条数、目标数与串行完全一致。"""
    n = 12
    raw = [_raw(i) for i in range(1, n + 1)]
    targets = list(range(1, n + 1))

    def run(conc):
        items = {i: _item(i) for i in targets}
        return L2.run_l2(raw, POOL, items, targets, cfg=_cfg(l2_batch_size=3),
                         chat_fn=_slow_chat(0.0), concurrency=conc), items

    serial, it_s = run(1)
    conc, it_c = run(4)
    assert (serial.calls, serial.updated, serial.rejected, serial.degraded) == \
           (conc.calls, conc.updated, conc.rejected, conc.degraded)
    assert serial.updated == n
    assert [it_s[i].event_label for i in targets] == \
           [it_c[i].event_label for i in targets]


def test_concurrency_is_actually_parallel():
    """★ 并发要**真的并行**,不是写个参数好看:4 批 × 0.3s,并发 4 应显著快于串行。"""
    n = 12
    raw = [_raw(i) for i in range(1, n + 1)]
    targets = list(range(1, n + 1))

    def timed(conc):
        items = {i: _item(i) for i in targets}
        t = time.time()
        L2.run_l2(raw, POOL, items, targets, cfg=_cfg(l2_batch_size=3),
                  chat_fn=_slow_chat(0.3), concurrency=conc)
        return time.time() - t

    t1 = timed(1)
    t4 = timed(4)
    assert t1 > 1.0, f"串行 4 批 × 0.3s 应 >1.0s,实际 {t1:.2f}s"
    assert t4 < t1 * 0.6, f"并发 4 只拿到 {t1 / t4:.2f}× 提速(串行 {t1:.2f}s / 并发 {t4:.2f}s)"


def test_concurrency_defaults_to_two_and_is_configurable():
    """默认 2(实测:L2 串行 17.5 min,比 L1 还贵);可配;异常值不会把线程池配死。"""
    assert L2.l2_concurrency(_cfg()) == 2
    assert L2.l2_concurrency(_cfg(l2_concurrency=5)) == 5
    # ⚠️ `0` 读作**未设置** → 回落默认值(2),不是"零并发"。
    #    这是本仓库的既有约定(`... or DEFAULT`,L1 侧同款),不是这里独有的取舍;
    #    要串行请写 `l2_concurrency: 1`。
    assert L2.l2_concurrency(_cfg(l2_concurrency=0)) == 2
    # 负数无意义 → 夹到 1(否则 `max_workers<=0` 会在建池时炸)
    assert L2.l2_concurrency(_cfg(l2_concurrency=-3)) == 1


def test_one_failing_batch_does_not_kill_the_others_under_concurrency():
    """★ 并发下**单批失败不牵连其他批**:L2 是"可失败层",失败必须被局部化。"""
    n = 12
    raw = [_raw(i) for i in range(1, n + 1)]
    targets = list(range(1, n + 1))
    items = {i: _item(i) for i in targets}
    boom: list[int] = []

    def chat(messages):
        ids = [int(l.split("=")[1].split()[0])
               for l in messages[0]["content"].splitlines() if l.startswith("- id=")]
        if 4 in ids and not boom:
            boom.append(1)
            raise RuntimeError("这一批故意失败")
        return json.dumps({"items": [json.loads(_l2_json(i))["items"][0] for i in ids]},
                          ensure_ascii=False)

    run = L2.run_l2(raw, POOL, items, targets, cfg=_cfg(l2_batch_size=3),
                    chat_fn=chat, concurrency=4)
    assert run.degraded is True and "故意失败" in run.error
    assert run.updated == n - 3, f"只有坏的那批(3 条)没增强,实际增强 {run.updated}"
    assert items[1].entities and not items[4].entities
