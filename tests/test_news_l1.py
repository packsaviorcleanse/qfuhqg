# free signals: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""L1 固定流水线验收(2026-09-27 两级架构)。

**全部离线** —— LLM 出口经 `chat_fn` 注入,不联网、不花 token。

要钉住的六条(缺一条架构就退回"自主 Agent"):
  ① **一次调用做完一批** —— 不是"每批 4.56 次";
  ② **覆盖率凭据 = 返回的 id 集合**,与本批输入集做**确定性**比对(§4.3);
  ③ **漏条要能补发**,且补发**只带缺的那几条**(不是重跑整批);
  ④ **漏条要能被归因**(`finalized_but_incomplete`),不能算作"做完了";
  ⑤ **整批复用 = 零 LLM**(与 `run_agent` 同一语义);
  ⑥ **模型钉死**:白名单里没有就**失败**,绝不退回别的模型(换模型会改灯色)。
"""
from __future__ import annotations

import json
import re

import pytest

from alphaprism.news import l1 as L1
from alphaprism.news.contract import (
    STOP_FINALIZED, STOP_OUTPUT_INVALID, STOP_SKIPPED, LabelItem, Msg, PoolView,
)

POOL = PoolView(
    industries=[{"code": "881121.TI", "name": "半导体"}],
    symbols=[{"symbol": "688012", "name": "中微公司", "sectors": ["881121.TI"]}],
)


# ---------------------------------------------------------------- 夹具

def _msg(mid: int, text: str = "") -> dict:
    return {"id": mid, "time": f"2026-09-27T{mid % 24:02d}:00", "source": "sina",
            "text": text or f"测试消息 {mid}"}


def _item_json(mid: int, **over) -> dict:
    d = {"id": mid, "scope": "macro_policy", "polarity": "bearish",
         "severity": "medium", "event_type": "sanction",
         "transmission": ["policy"], "actor": "美国",
         "pool_impact": {"industries": [], "symbols": []}}
    d.update(over)
    return d


class Script:
    """按脚本返回 JSON 文本;脚本用尽后**重复最后一个**(便于测"反复漏条")。"""

    def __init__(self, payloads, repeat_last: bool = True):
        self.payloads = list(payloads)
        self.repeat_last = repeat_last
        self.prompts: list[str] = []

    def __call__(self, messages):
        self.prompts.append(messages[0]["content"])
        if not self.payloads:
            return ""
        p = self.payloads.pop(0)
        if self.repeat_last and not self.payloads:
            self.payloads.append(p)
        return p if isinstance(p, str) else json.dumps(p, ensure_ascii=False)


def _cfg(**agent) -> dict:
    return {"news": {"agent": agent}}


class Cfg:
    """`Config.get(*keys, default=)` 的最小替身。"""

    def __init__(self, d):
        self._d = d

    def get(self, *keys, default=None):
        node = self._d
        for k in keys:
            if not isinstance(node, dict) or k not in node:
                return default
            node = node[k]
        return node


# ---------------------------------------------------------------- ① 一次调用一批

def test_one_call_per_batch_when_model_returns_everything():
    """★ L1 的本质:**一批 = 一次调用**(对照 L0 的 4.56 次/批)。"""
    raw = [_msg(i) for i in range(1, 4)]
    chat = Script([{"items": [_item_json(i) for i in range(1, 4)]}])
    run = L1.run_l1(raw, POOL, cfg=Cfg(_cfg(l1_batch_size=50)), chat_fn=chat)

    assert len(chat.prompts) == 1, "一次调用必须做完一整批"
    assert run.report["calls_total"] == 1
    assert run.report["processed_count"] == 3
    assert run.report["degraded"] is False
    assert run.batches[0].stop_reason == STOP_FINALIZED


def test_batch_size_is_l1_specific_and_defaults_to_50():
    """L1 的批大小与 L0 的 25 **刻意不同** —— L1 一次必须装下一整批。"""
    assert L1.DEFAULT_L1_BATCH_SIZE == 50
    assert L1.l1_batch_size(Cfg(_cfg())) == 50
    assert L1.l1_batch_size(Cfg(_cfg(l1_batch_size=20))) == 20


# ---------------------------------------------------------------- ③④ 漏条与补发

def test_missing_ids_trigger_bounded_repair_with_only_the_missing():
    """★ 漏条 → 补发,且补发**只带缺的那几条**(不是重跑整批)。"""
    raw = [_msg(i) for i in range(1, 5)]
    chat = Script([
        {"items": [_item_json(1), _item_json(2)]},          # 漏了 3、4
        {"items": [_item_json(3), _item_json(4)]},          # 补上
    ])
    run = L1.run_l1(raw, POOL, cfg=Cfg(_cfg(l1_batch_size=50)), chat_fn=chat)

    assert run.report["calls_total"] == 2
    assert run.report["l1_repairs"] == 1
    assert run.report["processed_count"] == 4
    # 第二次 prompt **只含** 3 与 4
    second = chat.prompts[1]
    assert "id=3" in second and "id=4" in second
    assert "id=1" not in second and "id=2" not in second, "补发不得重跑整批"


def test_unrepaired_missing_ids_are_attributed_not_hidden():
    """★ 补发用尽仍有漏条 → 停法仍是 `finalized`(**对,因为模型确实返回了**),
    由覆盖率检查归因成 `finalized_but_incomplete` —— **不能算作"做完了"**。
    """
    from alphaprism.news.workflow import coverage_check
    raw = [_msg(i) for i in range(1, 5)]
    chat = Script([{"items": [_item_json(1), _item_json(2)]}], repeat_last=True)
    run = L1.run_l1(raw, POOL, cfg=Cfg(_cfg(l1_batch_size=50, l1_max_repairs=1)),
                    chat_fn=chat)

    assert run.batches[0].stop_reason == STOP_FINALIZED
    cov = coverage_check({1, 2, 3, 4}, run.batches)
    assert cov["ratio"] == pytest.approx(0.5)
    assert cov["uncovered_reason"] == "finalized_but_incomplete", \
        "漏条必须归因到'模型自称做完但实际漏了',不能算成功"
    assert sorted(cov["uncovered_ids"]) == [3, 4]


def test_max_repairs_zero_means_one_shot():
    """`l1_max_repairs=0` → 只调一次,漏了就漏了(便于对照实验)。"""
    raw = [_msg(i) for i in range(1, 4)]
    chat = Script([{"items": [_item_json(1)]}])
    run = L1.run_l1(raw, POOL, cfg=Cfg(_cfg(l1_batch_size=50, l1_max_repairs=0)),
                    chat_fn=chat)
    assert run.report["calls_total"] == 1
    assert run.report["l1_repairs"] == 0
    assert run.report["processed_count"] == 1


# ---------------------------------------------------------------- 逐条接纳

def test_per_item_accept_only_resends_the_bad_one():
    """★ 逐条接纳:一条非法**只丢那一条**,并**只补发那一条**。

    依据(实测):GLM-4-Flash 有 **32–36%** 的条目把 `event_type` 的值填进了 `scope`。
    整动作原子会把同一次调用里的合法标签一起废掉。
    """
    raw = [_msg(i) for i in range(1, 4)]
    chat = Script([
        {"items": [_item_json(1), _item_json(2, scope="geopolitics"),  # 非法 scope
                   _item_json(3)]},
        {"items": [_item_json(2)]},                                  # 补那一条
    ])
    run = L1.run_l1(raw, POOL, cfg=Cfg(_cfg(l1_batch_size=50)), chat_fn=chat)

    assert run.report["rejected_calls"] >= 1, "非法条目必须计数(落库进账单)"
    assert run.report["processed_count"] == 3
    assert "id=2" in chat.prompts[1]
    assert "id=1" not in chat.prompts[1] and "id=3" not in chat.prompts[1]


def test_repair_round_feeds_back_the_rejection_reason(monkeypatch):
    """★★ 补发提示词必须**真的带上被拒原因**(2026-10-02 实测修)。

    此前它第一行写着"上一次输出未被接受(原因见下)",下面却**什么都没有** ——
    模型无从知道自己错在哪,补发轮**原样再错一遍**。实测:消息 11720 的
    `transmission` 填了 `geopolitics`(event_type 的取值),补发 2 轮返回
    **逐字相同**的非法值 → 该批 `output_invalid` → 整轮 degraded。

    这里用一个**只在看到原因后才答对**的假模型:第 1 轮故意填非法 transmission,
    第 2 轮只有提示词里出现那条原因时才返回合法值 —— 从而把"原因确实回传了"
    钉成契约(缺了它这条用例必红)。
    """
    raw = [_msg(1)]
    seen: list[str] = []

    def chat(messages):
        prompt = messages[0]["content"]
        seen.append(prompt)
        if len(seen) == 1:
            return json.dumps({"items": [_item_json(1, transmission=["geopolitics"])]},
                              ensure_ascii=False)
        # 只有拿到原因才改对(否则继续错) —— 模拟真实模型的行为边界
        assert "未被接受" in prompt
        if "transmission" in prompt:
            return json.dumps({"items": [_item_json(1)]}, ensure_ascii=False)
        return json.dumps({"items": [_item_json(1, transmission=["geopolitics"])]},
                          ensure_ascii=False)

    run = L1.run_l1(raw, POOL, cfg=Cfg(_cfg(l1_batch_size=50)), chat_fn=chat)

    assert len(seen) >= 2, "第 1 轮应被拒并触发补发"
    assert "transmission=" in seen[1], (
        f"补发提示词没有回传被拒原因;实际尾部: {seen[1][-200:]}")
    assert "geopolitics" in seen[1], "原因里应带非法的那个取值"
    # 模型据此改对 → 该条被接纳,批 finalized
    assert run.report["processed_count"] == 1
    assert run.batches[0].items[0].transmission != ["geopolitics"]


def test_all_items_rejected_leaves_batch_output_invalid():
    raw = [_msg(1)]
    chat = Script([{"items": [_item_json(1, severity="超高")]}])
    run = L1.run_l1(raw, POOL, cfg=Cfg(_cfg(l1_batch_size=50, l1_max_repairs=0)),
                    chat_fn=chat)
    assert run.batches[0].stop_reason == STOP_OUTPUT_INVALID
    assert run.batches[0].degraded is True
    assert run.report["processed_count"] == 0


def test_chat_failure_is_skipped_not_faked():
    """调用抛异常 → 该批如实记未处理,**不得伪造任何标签**。"""
    def boom(messages):
        raise RuntimeError("provider down")
    run = L1.run_l1([_msg(1)], POOL, cfg=Cfg(_cfg()), chat_fn=boom)
    assert run.batches[0].stop_reason == STOP_SKIPPED
    assert run.report["processed_count"] == 0
    assert run.report["degraded"] is True


def test_unparseable_output_is_output_invalid():
    chat = Script(["这不是 JSON"])
    run = L1.run_l1([_msg(1)], POOL,
                    cfg=Cfg(_cfg(l1_max_repairs=0)), chat_fn=chat)
    assert run.batches[0].stop_reason == STOP_OUTPUT_INVALID


def test_empty_llm_response_is_output_invalid():
    """空 content(实测两个 provider 的失败模式)→ 不得当成"无事件"。"""
    chat = Script([""])
    run = L1.run_l1([_msg(1)], POOL, cfg=Cfg(_cfg(l1_max_repairs=0)), chat_fn=chat)
    assert run.batches[0].stop_reason == STOP_OUTPUT_INVALID
    assert run.report["degraded"] is True


# ---------------------------------------------------------------- ⑤ 复用

def test_full_batch_reuse_is_zero_llm():
    """★ 整批已标注 → **零 LLM**(与 `run_agent` 同一语义)。"""
    raw = [_msg(i) for i in range(1, 4)]
    known = {i: LabelItem(id=i, scope="macro_policy", polarity="neutral",
                          severity="low", event_type="other") for i in range(1, 4)}
    chat = Script([])

    def _explode(messages):
        raise AssertionError("整批复用时不得调用 LLM")
    run = L1.run_l1(raw, POOL, cfg=Cfg(_cfg()), chat_fn=_explode, reuse=known)
    assert run.report["calls_total"] == 0
    assert run.report["reused_batches"] == 1
    assert run.report["processed_count"] == 3
    assert run.batches[0].stop_reason == STOP_FINALIZED


def test_partial_reuse_keeps_the_reused_items_in_the_result():
    """★★ **部分复用**的批不得丢掉已复用的条目(实测抓到的真 bug)。

    触发条件是"库里大部分有、少数几条要重标"—— 这是**最常见的复用形态**。
    此前 `_one` 在部分复用分支里只返回新标的 `items`,`known` 被丢掉:
    全窗实测(1,346 条,库里已有 1,344 行)复用轮**丢掉 48 条** →
    覆盖率 0.9985 → **0.9643**、事件簇 768→736、灯命中 229→**223**。
    也就是"复用"改掉了灯 —— 而它最不该改的就是这个。
    """
    raw = [_msg(i) for i in range(1, 11)]
    # 前 7 条已在库里;后 3 条要模型标
    known = {i: LabelItem(id=i, scope="macro_policy", polarity="neutral",
                          severity="low", event_type="other") for i in range(1, 8)}
    chat = Script([{"items": [_item_json(i) for i in range(8, 11)]}])
    run = L1.run_l1(raw, POOL, cfg=Cfg(_cfg()), chat_fn=chat, reuse=known)

    got = sorted(it.id for br in run.batches for it in br.items)
    assert got == list(range(1, 11)), (
        f"部分复用丢了条目:期望 1..10,实际 {got}")
    assert run.report["processed_count"] == 10
    # 复用计数也必须如实(此前的写法用它去数 `items`,恒为 0)
    assert run.report["reused_count"] == 7, run.report["reused_count"]
    assert run.report["calls_total"] == 1
    assert run.report["batches_finalized"] == 1
    # 覆盖率凭据 = 本批输入集
    assert sorted(run.batches[0].processed_ids) == list(range(1, 11))


def test_partial_reuse_survives_a_failed_call():
    """★ 部分复用 + 模型这一批全挂:已复用的条目**仍然要留下**(只是该批降级)。"""
    raw = [_msg(i) for i in range(1, 6)]
    known = {i: LabelItem(id=i, scope="macro_policy", polarity="neutral",
                          severity="low", event_type="other") for i in range(1, 4)}
    chat = Script(["这不是 JSON"])
    run = L1.run_l1(raw, POOL, cfg=Cfg(_cfg(l1_max_repairs=0)), chat_fn=chat,
                    reuse=known)

    got = sorted(it.id for br in run.batches for it in br.items)
    assert got == [1, 2, 3], f"调用失败不该把已复用的条目一起丢掉;实际 {got}"
    assert run.report["reused_count"] == 3
    assert run.batches[0].degraded is True, "这一批确实没标成,必须如实降级"


# ---------------------------------------------------------------- ⑥ 钉死模型

def _fake_llm_calls(monkeypatch, *, bad_pins=(), good_reply=True):
    """把真实 `llm.chat` 换成假的,并**记录每次调用的 `restrict_to`**。

    `bad_pins` 里的模型返回**不能过契约**的东西(用来演"预检失败");
    其它模型返回一条合法 item。
    返回 `calls` 列表;`timeout` 用来区分"预检"(60s)与"正式调用"(150s)。
    """
    import alphaprism.llm as LL

    calls: list[dict] = []

    def fake_chat(messages, *, cfg=None, temperature=None, max_tokens=None,
                  timeout=None, thinking=None, restrict_to=None):
        pins = tuple(tuple(x) for x in (restrict_to or ()))
        calls.append({"pins": pins, "timeout": timeout, "max_tokens": max_tokens})
        prompt = messages[0]["content"]
        if pins and pins[0] in {tuple(p) for p in bad_pins}:
            return "这不是 JSON"                       # 预检必失败
        ids = [int(x) for x in re.findall(r"^- id=(\d+)", prompt, re.M)]
        if not ids or not good_reply:
            return "{}"
        return json.dumps({"items": [_item_json(i) for i in ids]},
                          ensure_ascii=False)

    monkeypatch.setattr(LL, "chat", fake_chat)
    return calls


def test_pinned_models_are_read_from_config():
    cfg = Cfg(_cfg(l1_models=[{"provider": "modelscope",
                               "model": "Qwen/Qwen3.5-27B"}]))
    assert L1.l1_pinned_models(cfg) == [("modelscope", "Qwen/Qwen3.5-27B")]


def test_pinned_models_accepts_shorthand():
    cfg = Cfg(_cfg(l1_models=["modelscope/Qwen/Qwen3.5-27B"]))
    assert L1.l1_pinned_models(cfg) == [("modelscope", "Qwen/Qwen3.5-27B")]


# ---------------------------------------------------------------- ⑥b 预检 + 锁定
#
# ★ 语义(2026-09-28,用户拍板后明确):
#     候选**列表**只用于"在这一轮开跑前选一个";选中后**锁定整轮**。
#     所以"换模型"只能发生在轮与轮之间,绝不发生在同一轮内部 ——
#     同一轮里混两个模型 = 灯由两种标定拼成。

def test_preflight_picks_first_passing_candidate_and_locks_it(monkeypatch):
    """★ 预检选中的模型**锁定整轮**:所有正式调用只出现这一个 `restrict_to`。"""
    calls = _fake_llm_calls(monkeypatch, bad_pins={("bad", "m1")})
    cfg = Cfg(_cfg(l1_models=[{"provider": "bad", "model": "m1"},
                              {"provider": "good", "model": "m2"}],
                   l1_preflight=True))
    run = L1.run_l1([_msg(1), _msg(2)], POOL, cfg=cfg)

    assert run.report["l1_model"] == "good/m2", run.report["l1_model"]
    assert "bad/m1" in run.report["l1_preflight"], run.report["l1_preflight"]
    assert "good/m2 通过" in run.report["l1_preflight"]

    pre = [c for c in calls if c["timeout"] == L1.DEFAULT_PREFLIGHT_TIMEOUT]
    lab = [c for c in calls if c["timeout"] != L1.DEFAULT_PREFLIGHT_TIMEOUT]
    # ★ 重试语义(2026-10-01):坏候选最多试 2 次 → bad 出现两次,good 一次
    assert [c["pins"] for c in pre] == [(("bad", "m1"),), (("bad", "m1"),),
                                        (("good", "m2"),)], \
        f"预检每候选最多试 2 次;实际 {[c['pins'] for c in pre]}"
    assert lab, "应该有正式调用"
    assert all(c["pins"] == (("good", "m2"),) for c in lab), (
        f"正式调用必须**全部**锁定选中模型(否则同轮混模型);实际 "
        f"{[c['pins'] for c in lab]}")


def test_preflight_off_uses_the_first_candidate_without_probing(monkeypatch):
    calls = _fake_llm_calls(monkeypatch)
    cfg = Cfg(_cfg(l1_models=[{"provider": "a", "model": "1"},
                              {"provider": "b", "model": "2"}],
                   l1_preflight=False))
    run = L1.run_l1([_msg(1)], POOL, cfg=cfg)
    assert run.report["l1_model"] == "a/1"
    assert "预检已关闭" in run.report["l1_preflight"]
    assert all(c["timeout"] != L1.DEFAULT_PREFLIGHT_TIMEOUT for c in calls), \
        "关掉预检后不该有预检调用"


def test_all_candidates_failing_still_locks_the_first_and_records_why(monkeypatch):
    """★ 候选全灭时**不能**放弃整轮:锁定首选继续,并把失败原因留痕。

    依据:预检可能被瞬时抖动误杀(实测 zhipu 侧限流时,任何模型都答不上)。
    继续跑的话坏批各自失败 → 覆盖率不足 → 灯走灰,而 `l1_preflight` 里
    留着"候选全灭"的证据 —— 这比"静默换模型"诚实得多。
    """
    calls = _fake_llm_calls(monkeypatch, bad_pins={("a", "1"), ("b", "2")})
    cfg = Cfg(_cfg(l1_models=[{"provider": "a", "model": "1"},
                              {"provider": "b", "model": "2"}],
                   l1_preflight=True))
    run = L1.run_l1([_msg(1)], POOL, cfg=cfg)
    assert run.report["l1_model"] == "a/1", "全灭时锁定**首选**"
    assert "a/1" in run.report["l1_preflight"] and "b/2" in run.report["l1_preflight"]
    lab = [c for c in calls if c["timeout"] != L1.DEFAULT_PREFLIGHT_TIMEOUT]
    assert all(c["pins"] == (("a", "1"),) for c in lab), "正式调用仍只用一个模型"


def test_preflight_is_skipped_when_everything_is_reused(monkeypatch):
    """整批复用 → 零调用,连预检都不该发(省一次调用)。"""
    calls = _fake_llm_calls(monkeypatch)
    known = {1: LabelItem(id=1, scope="macro_policy", polarity="neutral",
                          severity="low", event_type="other")}
    cfg = Cfg(_cfg(l1_models=[{"provider": "a", "model": "1"}], l1_preflight=True))
    run = L1.run_l1([_msg(1)], POOL, cfg=cfg, reuse=known)
    assert run.report["calls_total"] == 0
    assert "跳过预检" in run.report["l1_preflight"]
    assert calls == [], f"整批复用不该有任何 LLM 调用;实际 {calls}"


def test_preflight_retry_rescues_a_transient_failure(monkeypatch):
    """★ 预检**重试一次**救回被抖动误杀的候选(2026-10-01 实测驱动)。

    当晚实跑:Qwen3.5-27B 被一次"缺 items 数组"杀掉,整轮落到更慢的
    Qwen3.8-27B(64s/次 vs 45s/次)→ 多付 ~9 min。预检是**单条**最小请求,
    而"小批量格式不稳"(§9.3)是各家通病 —— 第 2 次通过就该选定它。
    """
    import alphaprism.llm as LL

    calls: list[tuple] = []
    state = {"n": 0}

    def fake_chat(messages, *, cfg=None, temperature=None, max_tokens=None,
                  timeout=None, thinking=None, restrict_to=None):
        pins = tuple(tuple(x) for x in (restrict_to or ()))
        calls.append(pins)
        if timeout == L1.DEFAULT_PREFLIGHT_TIMEOUT:      # 预检调用
            state["n"] += 1
            if state["n"] == 1:
                return "[{\"oops\": true}]"              # 第 1 次:裸数组但没有合法 item
            ids = [int(x) for x in
                   re.findall(r"^- id=(\d+)", messages[0]["content"], re.M)]
            return json.dumps({"items": [_item_json(i) for i in ids]},
                              ensure_ascii=False)
        ids = [int(x) for x in
               re.findall(r"^- id=(\d+)", messages[0]["content"], re.M)]
        return json.dumps({"items": [_item_json(i) for i in ids]},
                          ensure_ascii=False)

    monkeypatch.setattr(LL, "chat", fake_chat)
    cfg = Cfg(_cfg(l1_models=[{"provider": "modelscope", "model": "Qwen3.5-27B"}],
                   l1_preflight=True))
    run = L1.run_l1([_msg(1)], POOL, cfg=cfg)
    assert run.report["l1_model"] == "modelscope/Qwen3.5-27B"
    # 调用总数 = 预检 2 次(第 1 次失败 + 第 2 次通过)+ 正式 1 次 = 3
    assert len(calls) == 3, f"预检试 2 次 + 正式 1 次;实际 {len(calls)}"


def test_parse_l1_items_accepts_bare_array():
    """★ 外层包壳容忍裸数组(§9.3:小批量格式退化是各家通病)。

    逐条契约校验**不变**:裸数组里缺 id 的元素照样逐条被拒。
    """
    ok = json.dumps([_item_json(1), _item_json(2)], ensure_ascii=False)
    acc, fails, how = L1.parse_l1_items(ok, {1, 2})
    assert how == "ok" and [it.id for it in acc] == [1, 2] and fails == []
    # 裸数组里混一条坏数据 → 只拒那一条
    mixed = json.dumps([_item_json(1), {"scope": "macro_policy"}],
                       ensure_ascii=False)
    acc2, fails2, _ = L1.parse_l1_items(mixed, {1, 2})
    assert [it.id for it in acc2] == [1] and len(fails2) == 1
    # 空裸数组 = 通过解析但零接纳(how=ok,交给覆盖率记账)
    acc3, fails3, how3 = L1.parse_l1_items("[]", {1})
    assert how3 == "ok" and acc3 == [] and fails3 == []


def test_preflight_rejects_a_model_that_connects_but_labels_illegally(monkeypatch):
    """★ 预检要**验契约**,不是"测连通"。

    实测教训:`zhipu/glm-4-flash-250414` 连得上、HTTP 200、不报错,
    但覆盖率只有 28.5% —— 它把 `event_type` 的值填进 `scope`。
    只测连通性会把它当成可用模型。
    """
    import alphaprism.llm as LL

    def fake_chat(messages, *, cfg=None, temperature=None, max_tokens=None,
                  timeout=None, thinking=None, restrict_to=None):
        # 能答、格式是 JSON,但 scope 填了 event_type 的取值 → 必须被预检拦下
        ids = [int(x) for x in re.findall(r"^- id=(\d+)", messages[0]["content"], re.M)]
        items = [_item_json(i) for i in ids]
        for it in items:
            it["scope"] = "geopolitics"
        return json.dumps({"items": items}, ensure_ascii=False)

    monkeypatch.setattr(LL, "chat", fake_chat)
    cfg = Cfg(_cfg(l1_models=[{"provider": "glm", "model": "flash"}],
                   l1_preflight=True))
    run = L1.run_l1([_msg(1)], POOL, cfg=cfg)
    assert "产出不合法" in run.report["l1_preflight"], run.report["l1_preflight"]
    assert "scope='geopolitics'" in run.report["l1_preflight"]
    assert run.report["l1_model"] == "glm/flash", "全灭时仍锁定首选(可解释地失败)"


def test_restrict_to_never_falls_back_to_other_models(monkeypatch):
    """★ **换模型 = 换灯色**(实测 severity 三方一致率 13%)。

    所以 `restrict_to` 里一个都没匹配时必须**返回 None**(→ 灯走灰),
    **绝不**退回别的模型顶上。灰灯是诚实的,换模型的红/绿是"看起来可信但不可比"。
    """
    import alphaprism.llm as LL
    LL.reset_provider_health()
    called: list[str] = []

    def fake_call(url, key, model, messages, temperature, max_tokens, timeout,
                  extra=None):
        called.append(model)
        return "answer", False

    monkeypatch.setattr(LL, "_call", fake_call)
    cfg = Cfg({"llm": {"good_key": "k", "profiles": [
        {"provider": "good", "model": "other-model",
         "base_url": "https://good.example/v1"}]}})
    out = LL.chat([{"role": "user", "content": "x"}], cfg=cfg,
                  restrict_to=[("modelscope", "Qwen/Qwen3.5-27B")])
    assert out is None
    assert called == [], "不得退回白名单外的模型"


def test_restrict_to_uses_the_whitelisted_model(monkeypatch):
    import alphaprism.llm as LL
    LL.reset_provider_health()
    called: list[str] = []

    def fake_call(url, key, model, messages, temperature, max_tokens, timeout,
                  extra=None):
        called.append(model)
        return "answer", False

    monkeypatch.setattr(LL, "_call", fake_call)
    cfg = Cfg({"llm": {"a_key": "k", "b_key": "k", "profiles": [
        {"provider": "a", "model": "unwanted", "base_url": "https://a.example/v1"},
        {"provider": "b", "model": "wanted", "base_url": "https://b.example/v1"}]}})
    assert LL.chat([{"role": "user", "content": "x"}], cfg=cfg,
                   restrict_to=[("b", "wanted")]) == "answer"
    assert called == ["wanted"]


def test_shipped_l1_pin_matches_a_real_profile():
    """★★ **出厂配置里的 L1 钉死项必须真的匹配到一个 profile**。

    这条守的是一个**静默失败**:`l1_models` 的 `model` 写错一个字符
    (如 `Qwen3.5-27B` 漏了 `Qwen/` 前缀)→ `restrict_to` 一个都不匹配 →
    `llm.chat` 返回 `None` → **L1 每次都失败** → 灯永久走灰。
    全过程只有一条 warning,盘前界面看起来只是"今天没数据"。

    ⚠️ 必须用**真的** `Config()` 与**真的** `_profiles`,不能用替身 ——
    替身里的 profiles 是测试自己编的,正好绕开了"出厂配置写错"这件事。
    """
    from alphaprism.config import Config
    from alphaprism.llm import _profiles

    cfg = Config()
    pinned = L1.l1_pinned_models(cfg)
    assert pinned, "出厂配置必须钉死 L1 模型(§11.7:换模型 = 换灯色)"
    have = {(str(p.get("provider", "")).strip(), str(p.get("model", "")).strip())
            for p in _profiles(cfg)}
    missing = [f"{p}/{m}" for p, m in pinned if (p, m) not in have]
    assert not missing, (f"L1 钉死的模型不在 `llm.profiles` 里:{missing} —— "
                         f"这会让 L1 每次都返回 None,灯永久走灰")


def test_shipped_l1_turns_thinking_off():
    """★ 出厂配置必须显式关掉 L1 的思考(§11.5 实测 **13×** 提速)。

    ⚠️ 断言 `is False` 而不是"假值":`None` 是"不干预",**不是**"关"——
    这两者在 `llm.chat` 里走的分支完全不同(`thinking=False` 才会去查
    `_THINKING_OFF` 方言表)。
    """
    from alphaprism.config import Config
    from alphaprism.news.agent import layer_thinking

    got = layer_thinking(Config(), "l1")
    assert got is False, f"L1 未关思考(读到 {got!r}):思考会让 L1 慢约 13×"


def test_thinking_declaration_is_per_layer():
    """★ 分层声明:`l1_thinking` 只影响 L1,不动旧 Agent 这个**对照组**。"""
    from alphaprism.news.agent import layer_thinking

    cfg = Cfg({"news": {"agent": {"l1_thinking": False}}})
    assert layer_thinking(cfg, "l1") is False
    assert layer_thinking(cfg, "l2") is None, "未声明的层不得被 L1 的声明带上"
    assert layer_thinking(cfg, "agent") is None
    # 显式 `null` == 不干预(与"键不存在"同义)
    assert layer_thinking(Cfg({"news": {"agent": {"l1_thinking": None}}}),
                          "l1") is None
    # 回落:`l1_thinking` 缺席时读旧键 `thinking`
    assert layer_thinking(Cfg({"news": {"agent": {"thinking": True}}}),
                          "l1") is True
    # 分层键优先于旧键
    assert layer_thinking(Cfg({"news": {"agent": {"thinking": True,
                                                  "l1_thinking": False}}}),
                          "l1") is False


# ---------------------------------------------------------------- 并发与顺序

def test_concurrency_keeps_batch_order_and_coverage():
    """并发只改时序,不改批序与覆盖(与 L0 的 `run_agent` 同一保证)。"""
    raw = [_msg(i) for i in range(1, 61)]

    def chat(messages):
        # 从 prompt 里解析出本批 id,原样回标签
        ids = [int(x.split("=")[1].split()[0])
               for x in messages[0]["content"].splitlines() if x.startswith("- id=")]
        return json.dumps({"items": [_item_json(i) for i in ids]},
                          ensure_ascii=False)

    run = L1.run_l1(raw, POOL, cfg=Cfg(_cfg(l1_batch_size=20, l1_concurrency=4)),
                    chat_fn=chat, concurrency=4)
    assert [b.batch_id for b in run.batches] == ["L01", "L02", "L03"]
    assert run.report["processed_count"] == 60
    assert run.report["calls_total"] == 3, "一批一次调用"


# ---------------------------------------------------------------- actor 贯通

def test_l1_actor_flows_into_normalization():
    """L1 的 `actor` 必须能独立跑通归一化(事件键不依赖 L2 的 entities)。"""
    from alphaprism.news import normalize as N
    from alphaprism.news.workflow import merge_events
    raw = [_msg(1, "美国宣布对伊朗实施新一轮制裁。")]
    chat = Script([{"items": [_item_json(1, actor="美国国务院"),
                              _item_json(2)][:1]}])
    run = L1.run_l1(raw, POOL, cfg=Cfg(_cfg()), chat_fn=chat)
    items = run.batches[0].items
    assert items[0].entities == [], "L1 不产 entities"
    amap = N.normalize_batch(items, {"美国": {"id": "US", "type": "country"},
                                     "美国国务院": {"id": "US_STATE",
                                                "type": "government_agency"}})
    assert amap[1][0] == "US_STATE"
    events, _ = merge_events(items, amap, {1: "美国宣布对伊朗实施新一轮制裁。"})
    assert events[0].actor_id == "US_STATE", "事件键用上了 L1 的 actor"


def test_l1_output_has_no_entities_but_is_valid():
    """L1 的标签**没有 entities 也必须合法** —— 否则契约会把整层拒掉。"""
    chat = Script([{"items": [_item_json(1)]}])
    run = L1.run_l1([_msg(1)], POOL, cfg=Cfg(_cfg()), chat_fn=chat)
    it = run.batches[0].items[0]
    assert it.entities == []
    assert it.actor == "美国"
    it.validate(pool=POOL)                     # 不抛即通过
