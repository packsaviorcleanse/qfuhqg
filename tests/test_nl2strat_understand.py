# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""understand 三态与确定性核验测试(fake chat 注入,不烧配额)。"""
from __future__ import annotations

import json

from alphaprism.nl2strat.contracts import (
    STATE_NEEDS_ASK, STATE_READY, STATE_UNSUPPORTED,
)
from alphaprism.nl2strat import understand as um
from alphaprism.nl2strat.understand import (
    UnderstandService, _extract_window, merge_answers,
)
from alphaprism.nl2strat.contracts import IntentSpec, Fragment


def _chat(payload: dict):
    def chat(messages, **kw):
        return json.dumps(payload, ensure_ascii=False)
    return chat


def _understand_payload(**over):
    base = {
        "state": "READY",
        "spec": {
            "symbol": "159516", "symbol_name": "半导体设备ETF",
            "start": "2023-01-01", "end": "2024-12-31",
            "fragments": [
                {"fragment_id": "f1", "text": "突破20日高点买入", "kind": "entry",
                 "origin": "user_explicit"},
                {"fragment_id": "f2", "text": "跌破成本8%止损", "kind": "stop",
                 "origin": "user_explicit"},
            ],
            "inference_authority": "default_ok", "notes": [],
        },
        "questions": [], "unsupported": [],
    }
    base.update(over)
    return base


ORIG = "突破20日高点买入,跌破成本8%止损"


class TestUnderstand:
    def test_ready(self):
        us = UnderstandService(_chat(_understand_payload()))
        r = us.run(ORIG)
        assert r.state == STATE_READY
        assert r.spec.symbol == "159516"
        assert len(r.spec.fragments) == 2

    def test_abs_price_deterministic_reject_no_llm(self):
        """R8-3 判定树:绝对价格='可澄清'而非'真不可表达'——预扫描仍零 LLM 先拦,
        出口从硬拒 UNSUPPORTED 改为澄清卡(选项=策划表,全可执行;NEEDS_ASK)。"""
        calls = []

        def spy(messages, **kw):
            calls.append(1)
            return json.dumps(_understand_payload(), ensure_ascii=False)

        r = UnderstandService(spy).run(
            "国电电力,若低于5元且为20日低点,全仓买入;"
            "高于5元且突破前期高点,卖出,回测区间为2025-07-01到2026-07-01")
        assert r.state == STATE_NEEDS_ASK
        assert calls == []                       # 预扫描先行,LLM 未被调用
        q = r.questions[0]
        assert q.qid.startswith("q_clarify")
        assert "低于5元" in q.text               # 点名命中的短语
        assert q.options and len(q.options) >= 2
        assert all("元" not in o.split("(")[0] for o in q.options)   # 改写不含绝对价位
        assert any("回撤" in o for o in q.options)
        assert any("均线" in o for o in q.options)
        assert q.payload.get("phrase") == "低于5元"
        assert len(q.payload.get("rewrites") or []) == len(q.options)

    def test_abs_price_up_direction_candidates(self):
        """「高于5元」走 up 候选组(升破均线/突破前高),不带回撤选项。"""
        r = UnderstandService(_chat(_understand_payload())).run("高于8元卖出")
        q = r.questions[0]
        assert any("升破" in o for o in q.options)
        assert any("突破" in o for o in q.options)
        assert not any("回撤" in o for o in q.options)

    def test_clarify_option_pick_reapplies(self):
        """裁决续跑:选序号 1 → 原话替换短语 → 重过预扫描+重抽取;裁决落注记。"""
        seen_prompts = []

        def chat(messages, **kw):
            seen_prompts.append(messages[-1]["content"])
            return json.dumps(_understand_payload(
                spec={"symbol": "159516", "symbol_name": "半导体设备ETF",
                      "start": "2023-01-01", "end": "2024-12-31",
                      "fragments": [
                          {"fragment_id": "f1", "text": "从近期高点回撤超过5%",
                           "kind": "entry", "origin": "user_explicit"}],
                      "inference_authority": "default_ok", "notes": []}),
                ensure_ascii=False)

        us = UnderstandService(chat)
        r1 = us.run("低于5元买入")
        assert r1.state == STATE_NEEDS_ASK
        r2 = us.clarify_reapply(r1.questions[0], "1")
        assert r2.state == STATE_READY
        assert any("澄清裁决" in n and "从近期高点回撤超过5%" in n
                   for n in r2.spec.notes)
        assert len(seen_prompts) == 1            # 澄清卡本身零 LLM,裁决后才重抽取
        user_input = seen_prompts[0].split("用户输入:\n")[-1]
        assert user_input == "从近期高点回撤超过5%买入"
        assert "低于5元" not in user_input       # 命中短语已在原话中被替换

    def test_clarify_free_input_passes_rescan(self):
        """自由输入兜底:直接写'跌破60日均线' → 原样作改写,重过预扫描通过。"""
        def chat(messages, **kw):
            return json.dumps(_understand_payload(), ensure_ascii=False)

        us = UnderstandService(chat)
        r1 = us.run("低于5元买入")
        r2 = us.clarify_reapply(r1.questions[0], "跌破60日均线")
        assert r2.state == STATE_READY
        assert any("「低于5元」→「跌破60日均线」" in n for n in r2.spec.notes)

    def test_clarify_free_input_still_abs_price_terminal(self):
        """自由输入仍是绝对价位('跌破5.5元') → UNSUPPORTED 终局,最多一问,
        不再回澄清卡;且零 LLM(预扫描终局)。"""
        calls = []

        def spy(messages, **kw):
            calls.append(1)
            return json.dumps(_understand_payload(), ensure_ascii=False)

        us = UnderstandService(spy)
        r1 = us.run("低于5元买入")
        r2 = us.clarify_reapply(r1.questions[0], "跌破5.5元")
        assert r2.state == STATE_UNSUPPORTED
        assert calls == []
        assert any("绝对价格" in u.text for u in r2.unsupported)
        assert any(u.nearest_alternative for u in r2.unsupported)

    def test_clarify_decline_without_input_terminal(self):
        """选'都不是'但没给说法 → 终局拒(不问第二轮)。"""
        us = UnderstandService(_chat(_understand_payload()))
        r1 = us.run("低于5元买入")
        r2 = us.clarify_reapply(r1.questions[0], "都不是")
        assert r2.state == STATE_UNSUPPORTED

    def test_second_abs_phrase_gets_own_card(self):
        """另一短语的绝对价(高于5元)在裁决后由预扫描自然接第二张卡
        (不同歧义各问一次;同歧义最多一问由终局拒保证)。"""
        def chat(messages, **kw):
            return json.dumps(_understand_payload(), ensure_ascii=False)

        us = UnderstandService(chat)
        r1 = us.run("低于5元买入,高于5元卖出")
        assert r1.questions[0].payload["phrase"] == "低于5元"
        r2 = us.clarify_reapply(r1.questions[0], "2")   # 选"跌破20日均线"
        assert r2.state == STATE_NEEDS_ASK
        assert r2.questions[0].payload["phrase"] == "高于5元"

    def test_pct_and_year_do_not_trip_abs_price(self):
        """百分比(8%)与年份(2024年)不得误伤。"""
        us = UnderstandService(_chat(_understand_payload()))
        r = us.run(ORIG + ",2024年全年")
        assert r.state == STATE_READY

    def test_unsupported_exits(self):
        p = _understand_payload(
            state="UNSUPPORTED",
            unsupported=[{"text": "ROE>15%才买", "reason": "引擎无财务因子",
                          "nearest_alternative": "技术面趋势过滤"}])
        r = UnderstandService(_chat(p)).run("ROE>15%才买")
        assert r.state == STATE_UNSUPPORTED
        assert "ROE" in r.unsupported[0].text

    def test_junk_llm_output_is_needs_ask_not_crash(self):
        def bad_chat(messages, **kw):
            return "抱歉,我不确定"
        r = UnderstandService(bad_chat).run("随便说点什么")
        assert r.state == STATE_NEEDS_ASK
        assert r.questions[0].qid == "q_parse"

    def test_unknown_symbol_asks(self, monkeypatch):
        monkeypatch.setattr(um, "_resolve_symbols", lambda kw: [])   # 零网络
        p = _understand_payload()
        p["spec"]["symbol"] = "999999"
        r = UnderstandService(_chat(p)).run(ORIG)
        assert r.state == STATE_NEEDS_ASK
        assert any(q.field_hint == "symbol" for q in r.questions)

    def test_missing_window_default_ok_injects(self):
        p = _understand_payload()
        p["spec"]["start"] = ""
        p["spec"]["end"] = ""
        r = UnderstandService(_chat(p)).run(ORIG)
        assert r.state == STATE_READY
        assert r.spec.start and r.spec.end
        assert any("缺省注入" in n for n in r.spec.notes)

    def test_missing_window_explicit_asks(self):
        p = _understand_payload()
        p["spec"]["start"] = ""
        p["spec"]["end"] = ""
        p["spec"]["inference_authority"] = "explicit"
        r = UnderstandService(_chat(p)).run(ORIG)
        assert r.state == STATE_NEEDS_ASK
        assert any(q.field_hint == "start" for q in r.questions)

    def test_no_semantic_fragments_asks(self):
        p = _understand_payload()
        p["spec"]["fragments"] = []
        r = UnderstandService(_chat(p)).run(ORIG)
        assert r.state == STATE_NEEDS_ASK
        assert any(q.field_hint == "语义" for q in r.questions)

    def test_slots_prefilled_from_text_when_model_misses(self):
        """回归:原话里明明有标的与时间窗,模型漏提取也不许反问用户。
        生产实测:"159516,2024年全年,…"被反问 6 位代码与回测区间(两者都在原话)。"""
        p = _understand_payload()
        p["spec"]["symbol"] = ""
        p["spec"]["start"] = ""
        p["spec"]["end"] = ""
        p["spec"]["inference_authority"] = "explicit"
        p["spec"]["fragments"] = [
            {"fragment_id": "f1", "text": "价格回落到20日均线以下就清仓", "kind": "exit",
             "origin": "user_explicit"},
            {"fragment_id": "f2", "text": "重新站上20日均线再满仓", "kind": "entry",
             "origin": "user_explicit"},
        ]
        text = "159516,2024年全年,价格回落到20日均线以下就清仓,重新站上20日均线再满仓"
        r = UnderstandService(_chat(p)).run(text)
        assert r.state == STATE_READY, [q.text for q in r.questions]
        assert r.spec.symbol == "159516"
        assert (r.spec.start, r.spec.end) == ("2024-01-01", "2024-12-31")
        assert any("从原话提取" in n for n in r.spec.notes)

    def test_window_unparseable_ask_shows_format(self):
        """回归:真要追问区间时,文案必须给出期望格式(曾只写 YYYY-MM-DD,
        用户不知道起止怎么给)。"""
        p = _understand_payload()
        p["spec"]["start"] = ""
        p["spec"]["end"] = ""
        p["spec"]["inference_authority"] = "explicit"
        r = UnderstandService(_chat(p)).run(ORIG)
        q = next(q for q in r.questions if q.field_hint == "start")
        assert "2024-01-01" in q.text and "2024-12-31" in q.text


class TestExtractWindow:
    def test_year_full(self):
        assert _extract_window("2024年全年") == ("2024-01-01", "2024-12-31")
        assert _extract_window("2024年") == ("2024-01-01", "2024-12-31")

    def test_ranges(self):
        assert _extract_window("2023-01-01到2024-12-31") == ("2023-01-01", "2024-12-31")
        assert _extract_window("2023到2024年") == ("2023-01-01", "2024-12-31")

    def test_none(self):
        assert _extract_window("突破20日高点买入") == ("", "")
        assert _extract_window("近3年翻倍") == ("", "")


class TestMergeAnswers:
    def test_merge_bumps_revision(self):
        spec = IntentSpec(symbol="", fragments=[Fragment("f1", "x")])
        spec2 = merge_answers(spec, {"symbol": "159516", "start": "2023-01-01"})
        assert spec2.symbol == "159516" and spec2.revision == 2

    def test_merge_window_range_in_one_answer(self):
        """回归:用户按提示把起止一并答进一格 → 拆开双填(曾只塞给 start,
        end 仍空 → 重核验又追问,死循环)。"""
        spec = IntentSpec(symbol="159516", fragments=[Fragment("f1", "x")],
                          start="", end="")
        spec2 = merge_answers(spec, {"q_window": "2024-01-01,2024-12-31"})
        assert (spec2.start, spec2.end) == ("2024-01-01", "2024-12-31")


# ---------------------------------------------------------------- 标的名称/关键词(2026-09-28)

NAME_ORIG = "中微公司,2024年全年,突破20日高点买入,跌破成本8%止损"


def _payload_symbol(symbol="", symbol_name="中微公司"):
    """理解段载荷:标的留空/给名称(模拟"用户只写了名称"的小模型输出)。"""
    return {"state": "READY", "spec": {
        "symbol": symbol, "symbol_name": symbol_name,
        "start": "2024-01-01", "end": "2024-12-31",
        "fragments": [
            {"fragment_id": "f1", "text": "突破20日高点买入", "kind": "entry",
             "origin": "user_explicit"},
            {"fragment_id": "f2", "text": "跌破成本8%止损", "kind": "stop",
             "origin": "user_explicit"},
        ],
        "inference_authority": "default_ok", "notes": []},
        "questions": [], "unsupported": []}


class TestSymbolResolve:
    """标的可写名称/简称:代码只来自解析接口(不臆测);多候选交用户点选(A 案)。"""

    def test_name_unique_hit_resolves(self, monkeypatch):
        monkeypatch.setattr(um, "_resolve_symbols",
                            lambda kw: [{"symbol": "688012", "name": "中微公司"}])
        r = UnderstandService(_chat(_payload_symbol())).run(NAME_ORIG)
        assert r.state == STATE_READY
        assert r.spec.symbol == "688012" and r.spec.symbol_name == "中微公司"
        assert any("名称解析" in n for n in r.spec.notes)

    def test_name_ambiguous_asks_with_options(self, monkeypatch):
        monkeypatch.setattr(um, "_resolve_symbols", lambda kw: [
            {"symbol": "688012", "name": "中微公司"},
            {"symbol": "688380", "name": "中微半导"}])
        r = UnderstandService(_chat(_payload_symbol())).run(NAME_ORIG)
        assert r.state == STATE_NEEDS_ASK
        q = r.questions[0]
        assert q.qid == "q_symbol_pick" and q.field_hint == "symbol"
        assert q.options == ["688012 中微公司", "688380 中微半导"]   # 不自动猜

    def test_name_not_found_asks_code_or_name(self, monkeypatch):
        monkeypatch.setattr(um, "_resolve_symbols", lambda kw: [])
        r = UnderstandService(_chat(_payload_symbol())).run(NAME_ORIG)
        assert r.state == STATE_NEEDS_ASK
        q = r.questions[0]
        assert q.qid == "q_symbol" and "名称" in q.text

    def test_valid_code_without_local_cache_passes(self, monkeypatch):
        """本地没缓存 ≠ 不可回测:在线确认有效即放行,行情由回测关卡自动抓。"""
        monkeypatch.setattr(um.UnderstandService, "_symbol_fact",
                            lambda self, s: None)
        monkeypatch.setattr(um, "_resolve_symbols",
                            lambda kw: [{"symbol": "688012", "name": "中微公司"}])
        r = UnderstandService(_chat(_payload_symbol(symbol="688012"))).run(NAME_ORIG)
        assert r.state == STATE_READY
        assert r.spec.symbol == "688012" and r.spec.symbol_name == "中微公司"
        assert any("自动抓取" in n for n in r.spec.notes)

    def test_invalid_code_asks_after_failed_confirm(self, monkeypatch):
        monkeypatch.setattr(um.UnderstandService, "_symbol_fact",
                            lambda self, s: None)
        monkeypatch.setattr(um, "_resolve_symbols", lambda kw: [])
        r = UnderstandService(_chat(_payload_symbol(symbol="999999"))).run(NAME_ORIG)
        assert r.state == STATE_NEEDS_ASK
        assert r.questions[0].qid == "q_symbol_unknown"

    def test_picked_option_merges_code(self):
        """点选「688012 中微公司」→ merge_answers 确定性取出 6 位代码。"""
        spec = IntentSpec(symbol="", symbol_name="中微公司")
        merged = merge_answers(spec, {"symbol": "688012 中微公司"})
        assert merged.symbol == "688012"

    def test_answer_with_name_then_resolves(self, monkeypatch):
        """对"请给标的"追问答的是名称 → 存 symbol_name,重核验走名称解析,不死循环。"""
        merged = merge_answers(IntentSpec(symbol="", symbol_name=""),
                               {"symbol": "中微公司"})
        assert merged.symbol == "" and merged.symbol_name == "中微公司"
        monkeypatch.setattr(um, "_resolve_symbols",
                            lambda kw: [{"symbol": "688012", "name": "中微公司"}])
        r = UnderstandService(lambda m, **k: None).reverify(merged)
        assert r.spec.symbol == "688012"
