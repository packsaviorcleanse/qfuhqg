# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""llm.py 思考型模型自动放大 token 预算。

背景:sensenova 系列默认开思考,思考与答案共用同一个 max_tokens 池(小任务实测
思考占 ~72%:206/287)。截断 → content 空 → 旧逻辑静默换下一个模型,思考模型
形同虚设。策略:响应带 reasoning 字段即登记;登记后调用 ×3(≤8192);仍截断
再 ×2(≤12288)重试一次;设置页探针判定即预登记。
"""
from __future__ import annotations

import pytest

from alphaprism import llm

PROFILE = [{"provider": "sensenova", "model": "m-lite",
            "base_url": "https://x.example/v1"}]


@pytest.fixture(autouse=True)
def _clean_registry():
    llm._thinking_models.clear()
    yield
    llm._thinking_models.clear()


class _FakeCfg:
    def __init__(self, *a, **k):
        pass

    def get(self, *args, **kw):
        if args and str(args[-1]).endswith("_key"):
            return "test-key"
        return kw.get("default")


def _wire(monkeypatch, script, caps):
    """script: [(text, saw_reasoning)] 按序弹出;caps 记录每次 max_tokens。"""
    seq = list(script)

    def fake_call(url, key, model, messages, temperature, max_tokens,
                  timeout, extra=None):
        caps.append(max_tokens)
        return seq.pop(0)

    monkeypatch.setattr(llm, "Config", _FakeCfg)
    monkeypatch.setattr(llm, "_profiles", lambda cfg: PROFILE)
    monkeypatch.setattr(llm, "_call", fake_call)


def test_pads_only_after_reasoning_evidence(monkeypatch):
    """首次调用按原预算;响应带 reasoning 字段 → 登记 → 后续调用 ×3(≤8192)。"""
    caps: list[int] = []
    _wire(monkeypatch, [("ok", True), ("ok2", True)], caps)
    assert llm.chat([{"role": "user", "content": "p"}],
                    max_tokens=1400) == "ok"
    assert caps == [1400]                       # 证据出现前不动原预算
    assert llm.chat([{"role": "user", "content": "p"}],
                    max_tokens=1400) == "ok2"
    assert caps[1] == min(1400 * 3, 8192) == 4200
    assert llm.last_effective_max_tokens() == 4200   # 观测面:生效预算可证


def test_truncated_thinking_retries_bigger_before_fallback(monkeypatch):
    """首响应 content 空 + reasoning 证据:当场登记并升预算 ×2 重试一次,
    成功即返回——不再白白落到下一 profile(旧病:思考模型形同虚设)。"""
    caps: list[int] = []
    _wire(monkeypatch, [("", True), ("rescued", False)], caps)
    assert llm.chat([{"role": "user", "content": "p"}],
                    max_tokens=1400) == "rescued"
    assert caps == [1400, 2800]                 # 首用原预算,重试 ×2
    assert llm.is_thinking_model("sensenova", "m-lite")


def test_non_thinking_model_never_padded(monkeypatch):
    caps: list[int] = []
    _wire(monkeypatch, [("ok", False), ("ok", False)], caps)
    for _ in range(2):
        assert llm.chat([{"role": "user", "content": "p"}],
                        max_tokens=1200) == "ok"
    assert caps == [1200, 1200]
    assert not llm.is_thinking_model("sensenova", "m-lite")


def test_test_connection_seeds_registry(monkeypatch):
    """设置页探针判定思考型 → 预登记,首次管线调用即享受放大预算。"""

    class _Resp:
        status_code = 200

        @staticmethod
        def json():
            return {"choices": [{"message": {"role": "assistant",
                                             "reasoning": "思考中"}}]}

    monkeypatch.setattr(llm.requests, "post",
                        lambda *a, **k: _Resp())
    ok, msg = llm.test_connection("sensenova", "m-lite",
                                  base_url="https://x.example/v1", key="k")
    assert ok and "思考型" in msg
    # R3 反馈回归:文案必须说清"已自动放大,无需手动调",不能再让用户困惑
    assert "已自动放大" in msg and "无需手动调整" in msg
    assert llm.is_thinking_model("sensenova", "m-lite")
