# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""`alphaprism.llm` 的 provider 健康记忆(2026-09-26 实测驱动)。

**修的是什么**:盘前一次真实 run 实测 233 次底层 HTTP 里 78.5 min(52%)是
"已知会失败"的重试 —— 两个推理型模型把 `max_tokens` 花在思考上、`content` 返回空,
而"返回空"这条分支**不写 `tried_providers`**,于是 112 次 `chat()` 每次都从表头重踩。

**本文件锁住四条不变量**(缺一条修复就会退回去):
  ① 空 content **必须**记进健康表,且**跨 `chat()` 调用**有效(不是每次重来);
  ② 粒度:**条目级**(空 content)vs **provider 级**(429)—— 不能互相牵连;
  ③ **安全阀**:全在冷却里时**强制试一遍**,绝不静默返回 None;
  ④ 冷却**会到期**,不是永久拉黑(否则一次抖动 = 永久失去一个 provider)。
"""
from __future__ import annotations

import pytest
import requests

from alphaprism import llm


# ---------------------------------------------------------------- 夹具

class _Cfg:
    """`Config` 的最小替身 —— **必须复刻 `Config.get(*keys, default=)` 的签名**。

    ⚠️ 不能用普通 dict 当 cfg:`llm.chat` 走的是 `cfg.get("llm","profiles",default=[])`
    (与 `config.Config.get` 同签名),普通 dict 只接受 2 个位置参数会直接 TypeError。
    (初版夹具就踩了这个,12 个用例一起红 —— 记下来免得再犯。)
    """

    def __init__(self, data: dict) -> None:
        self._data = data

    def get(self, *keys: str, default=None):
        node = self._data
        for k in keys:
            if not isinstance(node, dict) or k not in node:
                return default
            node = node[k]
        return node


def _cfg(n: int = 1) -> _Cfg:
    """一个最小 `cfg`:n 个 provider,每个一个模型,均有 key。"""
    profs = [{"provider": f"p{i}", "model": f"m{i}",
              "base_url": f"https://p{i}.example/v1"} for i in range(1, n + 1)]
    return _Cfg({"llm": {**{f"p{i}_key": f"k{i}" for i in range(1, n + 1)},
                         "profiles": profs}}) 


@pytest.fixture(autouse=True)
def _clean_registry():
    """每个用例前后清空进程级健康表 —— 它跨用例泄漏会让断言飘。"""
    llm.reset_provider_health()
    yield
    llm.reset_provider_health()


def _http_error(code: int):
    resp = requests.Response()
    resp.status_code = code
    return requests.exceptions.HTTPError(f"HTTP {code}", response=resp)


def _cfg_1_extra() -> _Cfg:
    """一个**必带 base_url** 的单条目 cfg(归因测试组共用)。

    ⚠️ 自定义 provider 不给 `base_url` 会被当成"配置不可用"跳过(夹具踩过)。
    """
    return _Cfg({"llm": {"p1_key": "k",
                         "profiles": [{"provider": "p1", "model": "m1",
                                       "base_url": "https://p1.example/v1"}]}})


def _caller(script: dict):
    """`_call` 的替身:`{model: 行为}`。行为可以是字符串(成功)、
    None(空 content)、或 Exception 实例/类(抛出)。

    ⚠️ 签名必须与真实 `_call` 逐字一致(含 `extra`) —— 少一个参数会被当成调用失败,
    10 个用例一起红(这个坑踩过一次)。
    """
    calls: list[str] = []

    def fake(url, key, model, messages, temperature, max_tokens, timeout, extra=None):
        calls.append(model)
        act = script.get(model, "ok")
        if isinstance(act, Exception):
            raise act
        if isinstance(act, type) and issubclass(act, Exception):
            raise act()
        if act is None:                     # 空 content(融合后 _call 返回元组)
            return "", False
        return (act, False)                 # (text, saw_reasoning)——合并适配
    fake.calls = calls
    return fake


# ---------------------------------------------------------------- ① 核心 bug

def test_empty_content_is_recorded_and_remempered_across_calls(monkeypatch):
    """★ 本轮修的核心 bug:空 content 必须被记住,**跨 `chat()` 调用**。

    修前:每次 `chat()` 都重踩 `m1`(实测 112 次里 61 次白踩)。
    修后:第一次失败后进冷却,后续调用直接跳过。
    """
    fake = _caller({"m1": None, "m2": "answer"})       # m1 永远返回空
    monkeypatch.setattr(llm, "_call", fake)
    cfg = _cfg(2)

    assert llm.chat([{"role": "user", "content": "x"}], cfg=cfg) == "answer"
    assert fake.calls == ["m1", "m2"], "第一次:踩完 m1 再走 m2"

    fake.calls.clear()
    for _ in range(5):                                  # 后续 5 次调用
        assert llm.chat([{"role": "user", "content": "x"}], cfg=cfg) == "answer"
    assert fake.calls == ["m2"] * 5, (
        f"空 content 必须跨调用记住 → 这 5 次都不该再碰 m1;实际 {fake.calls}")


def test_empty_content_health_snapshot_exposes_the_waste(monkeypatch):
    """账单面:`provider_health()` 要能直接读出"谁在空转、白耗多久"。"""
    monkeypatch.setattr(llm, "_call", _caller({"m1": None, "m2": "answer"}))
    llm.chat([{"role": "user", "content": "x"}], cfg=_cfg(2))

    snap = {s["key"]: s for s in llm.provider_health()}
    m1 = snap[llm._Registry.model_key("p1", "m1")]
    assert m1["attempts"] == 1 and m1["ok"] == 0
    assert m1["last_kind"] == llm.KIND_EMPTY
    assert m1["open_until"] > 0, "应当已开冷却"
    assert m1["ok_rate"] == 0.0


# ---------------------------------------------------------------- ② 粒度

def test_rate_limit_is_provider_level_and_skips_its_other_models(monkeypatch):
    """429 = **provider 级**:同 provider 的另一个模型也要一起跳过。

    依据 2026-08-29 实测:智谱 429 后还撞 4.7-flash 又 429。
    """
    cfg = _Cfg({"llm": {"zhipu_key": "k", "other_key": "k", "profiles": [
        {"provider": "zhipu", "model": "flash"},
        {"provider": "zhipu", "model": "flash-2"},      # 同 provider 第二个模型
        # ⚠️ 自定义 provider 必须给 base_url:没有它 `_chat_url` 返回 "" →
        #    条目会被当成"配置不可用"跳过(夹具踩过一次,记下来)
        {"provider": "other", "model": "good", "base_url": "https://other.example/v1"},
    ]}})
    fake = _caller({"flash": _http_error(429), "flash-2": "should-not-be-used",
                    "good": "answer"})
    monkeypatch.setattr(llm, "_call", fake)

    assert llm.chat([{"role": "user", "content": "x"}], cfg=cfg) == "answer"
    assert fake.calls == ["flash", "good"], (
        f"429 后同 provider 的 flash-2 必须被跳过;实际 {fake.calls}")

    # 且 provider 级冷却**跨调用**有效
    fake.calls.clear()
    llm.chat([{"role": "user", "content": "x"}], cfg=cfg)
    assert fake.calls == ["good"], f"zhipu 整组应在冷却里;实际 {fake.calls}"


def test_empty_content_does_not_drag_down_same_provider_model(monkeypatch):
    """空 content = **条目级**:不能牵连同 provider 的其他模型。

    实测依据:同一 run 里 `DeepSeek-V3` 60/60 成功,`qwen` 1/61 ——
    若按厂商粒度拉黑,会把唯一能干活的模型一起带走。
    """
    cfg = _Cfg({"llm": {"sf_key": "k", "profiles": [
        {"provider": "sf", "model": "reasoner-bad",
         "base_url": "https://sf.example/v1"},         # 空 content
        {"provider": "sf", "model": "deepseek-good",
         "base_url": "https://sf.example/v1"},         # 同 provider,正常
    ]}})
    fake = _caller({"reasoner-bad": None, "deepseek-good": "answer"})
    monkeypatch.setattr(llm, "_call", fake)

    assert llm.chat([{"role": "user", "content": "x"}], cfg=cfg) == "answer"
    fake.calls.clear()
    assert llm.chat([{"role": "user", "content": "x"}], cfg=cfg) == "answer"
    assert fake.calls == ["deepseek-good"], (
        f"同 provider 的好模型不能被坏模型牵连;实际 {fake.calls}")

    # provider 级键**不得**被写入(否则就变成厂商粒度了)
    keys = {s["key"] for s in llm.provider_health()}
    assert llm._Registry.provider_key("sf") not in keys


# ---------------------------------------------------------------- ③ 安全阀

def test_force_open_when_everything_is_cooling(monkeypatch):
    """★ 安全阀:全部条目在冷却里 → **强制试一遍**,不返回 None。

    没有这条,一个错误的冷却判断会让整条链路静默降级(灰灯 / 兜底词表),
    那比慢更糟 —— 而且**看不见**。
    """
    fake = _caller({"m1": None})
    monkeypatch.setattr(llm, "_call", fake)
    cfg = _cfg(1)

    assert llm.chat([{"role": "user", "content": "x"}], cfg=cfg) is None
    fake.calls.clear()

    # 现在唯一的条目在冷却里 → 必须仍然尝试(而不是直接 None)
    assert llm.chat([{"role": "user", "content": "x"}], cfg=cfg) is None
    assert fake.calls == ["m1"], "全冷却时必须强制试一遍,不能静默返回 None"


def test_empty_profiles_returns_none_without_forcing(monkeypatch):
    """没有**配置齐全**的条目时不该"强制试" —— 那不是冷却造成的。"""
    fake = _caller({})
    monkeypatch.setattr(llm, "_call", fake)
    cfg = _Cfg({"llm": {"profiles": [{"provider": "p1", "model": "m1"}]}})  # 无 key
    assert llm.chat([{"role": "user", "content": "x"}], cfg=cfg) is None
    assert fake.calls == []


# ---------------------------------------------------------------- ④ 冷却到期

def test_cooldown_outlasts_a_typical_call():
    """★ **基础冷却必须长于一次调用的耗时** —— A/B 消融实测抓出来的。

    盘前一次调用实测 **100–170s**(25 条消息 + 重 schema)。基础冷却若取 120s,
    它会在**两次调用之间**就到期 → 死条目在第 2 次、第 4 次被重新踩上,
    消融实测空耗只从 78% 降到 43%。取 600s 后 66 min 的 run 里探测次数 61 → ~7。
    """
    empty_base = llm._COOLDOWN[llm.KIND_EMPTY][0]
    assert empty_base >= 600.0, (
        f"空 content 的基础冷却 {empty_base}s 短于一次调用(100–170s)—— "
        "会在两次调用之间过期,修复基本失效")

    # 限流是**快速失败**(~2s),重试便宜且必须能察觉恢复 → 允许比空 content 短
    assert llm._COOLDOWN[llm.KIND_RATE_LIMIT][0] < empty_base, \
        "429 快速且廉价,不该用和空 content 一样长的冷却"

    # 上限必须 ≥ 基础,且指数退避要真的能顶到上限
    for kind, (base, cap) in llm._COOLDOWN.items():
        assert cap >= base, f"{kind} 的上限 {cap} 小于基础 {base}"


def test_repeated_failures_back_off_exponentially_to_the_cap():
    """连续失败 → 冷却指数增长,**最终顶到上限**(稳定失败的条目迅速让路)。"""
    spans = []
    for _ in range(6):
        before = llm.time.time()
        llm._REGISTRY.record_fail(llm._Registry.model_key("p", "m"),
                                  llm.KIND_EMPTY, 1.0)
        h = {s["key"]: s for s in llm.provider_health()}[
            llm._Registry.model_key("p", "m")]
        spans.append(round(h["open_until"] - before))
    assert spans[0] < spans[1] < spans[2], f"应当指数增长;实际 {spans}"
    assert spans[-1] == llm._COOLDOWN[llm.KIND_EMPTY][1], \
        f"应当顶到上限 {llm._COOLDOWN[llm.KIND_EMPTY][1]};实际 {spans}"
    assert len(set(spans[2:])) < len(spans[2:]), f"应当已触顶;实际 {spans}"


def test_cooldown_expires_and_provider_returns(monkeypatch):
    """冷却**必须会到期** —— 否则一次抖动 = 永久失去一个 provider。"""
    fake = _caller({"m1": None, "m2": "answer"})
    monkeypatch.setattr(llm, "_call", fake)
    cfg = _cfg(2)
    llm.chat([{"role": "user", "content": "x"}], cfg=cfg)     # m1 进冷却

    # 把时钟拨到冷却之后:m1 应当重新被尝试(此时它已恢复)
    real_time = llm.time.time
    monkeypatch.setattr(llm.time, "time", lambda: real_time() + 10_000)
    fake.calls.clear()
    fake_script = _caller({"m1": "recovered", "m2": "answer"})
    monkeypatch.setattr(llm, "_call", fake_script)
    assert llm.chat([{"role": "user", "content": "x"}], cfg=cfg) == "recovered"
    assert fake_script.calls == ["m1"], "冷却到期后 m1 必须回到候选里"


def test_success_clears_provider_level_streak(monkeypatch):
    """同 provider 下任一模型答上了 → 该 provider 的限流计数也要清零。

    否则一次 429 的计数会长期残留,让**后续**的失败直接跳到长冷却。
    """
    cfg = _Cfg({"llm": {"zhipu_key": "k", "profiles": [
        {"provider": "zhipu", "model": "flash"},
        {"provider": "zhipu", "model": "flash-2"},
    ]}})
    pkey = llm._Registry.provider_key("zhipu")

    # 第一次:flash 429 → provider 级冷却;本次调用里 flash-2 会被整组跳过
    fake = _caller({"flash": _http_error(429), "flash-2": "answer"})
    monkeypatch.setattr(llm, "_call", fake)
    assert llm.chat([{"role": "user", "content": "x"}], cfg=cfg) is None
    assert fake.calls == ["flash"], "429 后同 provider 的第二个模型必须被跳过"
    snap = {s["key"]: s for s in llm.provider_health()}
    assert snap[pkey]["fails"] == 1

    # 时钟拨到 provider 冷却之后 → flash 这次答上了
    real_time = llm.time.time
    monkeypatch.setattr(llm.time, "time", lambda: real_time() + 10_000)
    monkeypatch.setattr(llm, "_call", _caller({"flash": "answer"}))
    assert llm.chat([{"role": "user", "content": "x"}], cfg=cfg) == "answer"

    snap = {s["key"]: s for s in llm.provider_health()}
    p = snap[llm._Registry.provider_key("zhipu")]
    assert p["fails"] == 0, "provider 级连续失败计数必须被成功清零"
    assert p["attempts"] == 1, "但**不能**把成功也计进 provider 键(会与模型键重复计账)"


# ---------------------------------------------------------------- 失败分类

@pytest.mark.parametrize("code,kind,provider_level", [
    (429, llm.KIND_RATE_LIMIT, True),
    (500, llm.KIND_RATE_LIMIT, True),
    (503, llm.KIND_RATE_LIMIT, True),
    (401, llm.KIND_HARD, False),
    (403, llm.KIND_HARD, False),
    (404, llm.KIND_HARD, False),
    (418, llm.KIND_SERVER, False),
])
def test_error_classification(code, kind, provider_level):
    got_kind, got_level = llm._classify_error(_http_error(code))
    assert got_kind == kind and got_level is provider_level


def test_timeout_is_entry_level_and_needs_two_failures(monkeypatch):
    """超时是**偶发**的 → 条目级,且**连续两次**才开冷却(避免一次抖动就换路)。"""
    fake = _caller({"m1": requests.exceptions.Timeout("t"), "m2": "answer"})
    monkeypatch.setattr(llm, "_call", fake)
    cfg = _cfg(2)

    llm.chat([{"role": "user", "content": "x"}], cfg=cfg)
    snap = {s["key"]: s for s in llm.provider_health()}
    m1 = snap[llm._Registry.model_key("p1", "m1")]
    assert m1["open_until"] == 0.0, "第一次超时不该开冷却(阈值 2)"

    fake.calls.clear()
    llm.chat([{"role": "user", "content": "x"}], cfg=cfg)      # 第二次超时
    snap = {s["key"]: s for s in llm.provider_health()}
    assert snap[llm._Registry.model_key("p1", "m1")]["open_until"] > 0, \
        "连续两次超时后应开冷却"


def test_hard_4xx_blocks_until_config_changes(monkeypatch):
    """400/401/403/404 = key 错 / 模型名错 → **长期拉黑,直到配置变更**。

    "配置变更"的判据是 profiles + key 的指纹:用户改了配置就该重试
    (他正是在修这个问题)。
    """
    fake = _caller({"m1": _http_error(401), "m2": "answer"})
    monkeypatch.setattr(llm, "_call", fake)
    cfg = _cfg(2)
    llm.chat([{"role": "user", "content": "x"}], cfg=cfg)

    snap = {s["key"]: s for s in llm.provider_health()}
    assert snap[llm._Registry.model_key("p1", "m1")]["blocked"] is True

    fake.calls.clear()
    llm.chat([{"role": "user", "content": "x"}], cfg=cfg)
    assert fake.calls == ["m2"], "拉黑期内不再尝试 m1"

    # 用户改了 key → 解除拉黑(即使冷却还没到期)。
    # ⚠️ 断言的是"**m1 又被尝试了**",不是"这轮只用 m1" ——
    #    m1 的 key 在替身里仍然是坏的(仍返回 401),所以它会再失败一次再落到 m2。
    #    这正是期望行为:配置变更 = 给它一次重来的机会。
    cfg2 = _cfg(2)
    cfg2._data["llm"]["p1_key"] = "new-key"
    fake.calls.clear()
    llm.chat([{"role": "user", "content": "x"}], cfg=cfg2)
    assert fake.calls[:1] == ["m1"], (
        f"配置变更后必须重试被拉黑的条目;实际 {fake.calls}")


# ---------------------------------------------------------------- 配置读取

def test_models_without_key_or_url_are_skipped(monkeypatch):
    """缺 key / 未知 provider 且无 base_url → 不尝试(也不该被当成"冷却")。"""
    fake = _caller({"good": "answer"})
    monkeypatch.setattr(llm, "_call", fake)
    cfg = _Cfg({"llm": {"good_key": "k", "profiles": [
        {"provider": "nokey", "model": "m"},                       # 无 key
        {"provider": "unknown", "model": "m"},                     # 无 base_url
        {"provider": "good", "model": "good", "base_url": "https://g/v1"},
    ]}})
    assert llm.chat([{"role": "user", "content": "x"}], cfg=cfg) == "answer"
    assert fake.calls == ["good"]


def test_base_url_is_normalized_for_custom_provider(monkeypatch):
    """自定义 provider(如 tokenrouter)的 base_url 要自动补 `/chat/completions`。"""
    seen = {}

    def fake(url, key, model, messages, temperature, max_tokens, timeout, extra=None):
        seen["url"] = url
        return "answer", False

    monkeypatch.setattr(llm, "_call", fake)
    cfg = _Cfg({"llm": {"x_key": "k", "profiles": [
        {"provider": "x", "model": "m", "base_url": "https://api.x.com/v1"}]}})
    llm.chat([{"role": "user", "content": "x"}], cfg=cfg)
    assert seen["url"] == "https://api.x.com/v1/chat/completions"


# ---------------------------------------------------------------- 关思考

def _capture_body(monkeypatch, reply="answer"):
    """抓请求体,并模拟 `_call` 的元信息落点。"""
    seen = {}

    def fake(url, key, model, messages, temperature, max_tokens, timeout, extra=None):
        seen["extra"] = extra
        llm._LAST.meta = {"content_chars": len(reply), "reasoning_chars": 0,
                          "finish_reason": "stop", "reasoning_tokens": 0}
        return reply, False

    monkeypatch.setattr(llm, "_call", fake)
    return seen


@pytest.mark.parametrize("provider,model,expect", [
    # 两种**实测可靠**的方言(2026-09-27)
    ("modelscope", "Qwen/Qwen3.5-27B",
     {"chat_template_kwargs": {"enable_thinking": False}}),
    ("groq", "openai/gpt-oss-20b", {"reasoning_effort": "low"}),
])
def test_thinking_off_uses_the_provider_dialect(monkeypatch, provider, model, expect):
    """★ 关思考**没有统一参数名**,必须按 provider 翻译。

    实测把参数名写错**不会报错**(HTTP 仍 200),只是每次多花 ~13× 延迟
    (modelscope 94.4s → 7.1s;写 `thinking:false` 或 `/no_think` 均无效)。
    """
    seen = _capture_body(monkeypatch)
    cfg = _Cfg({"llm": {f"{provider}_key": "k", "profiles": [
        {"provider": provider, "model": model,
         "base_url": f"https://{provider}.example/v1"}]}})
    assert llm.chat([{"role": "user", "content": "x"}], cfg=cfg,
                    thinking=False) == "answer"
    assert seen["extra"] == expect, f"{provider} 的方言不对: {seen['extra']}"


def test_openrouter_is_deliberately_not_registered(monkeypatch, caplog):
    """★ OpenRouter **故意不登记** —— 它的两种写法实测都不可用:

    `reasoning:{max_tokens:0}` 3 次里 2 次**返回空**;`reasoning:{effort:"low"}`
    在短提示词上测不出减少。把它放进表里 = 让调用方以为"配了就生效"。
    """
    import logging as _logging

    seen = _capture_body(monkeypatch)
    cfg = _Cfg({"llm": {"openrouter_key": "k", "profiles": [
        {"provider": "openrouter", "model": "x/y:free"}]}})
    with caplog.at_level(_logging.WARNING, logger="alphaprism.llm"):
        llm.chat([{"role": "user", "content": "x"}], cfg=cfg, thinking=False)
    assert seen["extra"] is None, "不可靠的写法绝不能发出去"
    msg = " ".join(r.getMessage() for r in caplog.records)
    assert "未登记或不可靠" in msg and "返空" in msg, f"告警要说明原因;实际 {msg}"
    assert llm._THINKING_OFF.get("openrouter") is None, "不得登记进可靠表"


def test_thinking_off_can_be_declared_in_the_profile(monkeypatch):
    """profile 里 `thinking: false` 与调用方 `thinking=False` 等价。"""
    seen = _capture_body(monkeypatch)
    cfg = _Cfg({"llm": {"groq_key": "k", "profiles": [
        {"provider": "groq", "model": "m", "thinking": False,
         "base_url": "https://g/v1"}]}})
    llm.chat([{"role": "user", "content": "x"}], cfg=cfg)
    assert seen["extra"] == {"reasoning_effort": "low"}

    # 调用方显式 True 可以覆盖 profile 的声明(不干预)
    seen2 = _capture_body(monkeypatch)
    llm.chat([{"role": "user", "content": "x"}], cfg=cfg, thinking=True)
    assert seen2["extra"] is None


def test_unknown_provider_thinking_off_warns_and_sends_nothing(monkeypatch, caplog):
    """★ 不知道方言时**不猜**:既不发未验证的参数,也**必须告警**。

    猜一个参数名发过去,大概率被静默忽略 —— 那就又回到"配好了但没生效"。
    """
    import logging as _logging

    seen = _capture_body(monkeypatch)
    cfg = _Cfg({"llm": {"mystery_key": "k", "profiles": [
        {"provider": "mystery", "model": "m", "base_url": "https://m/v1"}]}})
    with caplog.at_level(_logging.WARNING, logger="alphaprism.llm"):
        llm.chat([{"role": "user", "content": "x"}], cfg=cfg, thinking=False)
    assert seen["extra"] is None, "不知道方言就不该乱发参数"
    assert any("关思考" in r.getMessage() for r in caplog.records), \
        f"必须告警;实际 {[r.getMessage() for r in caplog.records]}"


def test_provider_that_does_not_think_needs_no_param(monkeypatch):
    """`zhipu/glm-4-flash` 实测 reasoning=0 → 不需要参数(但也不算"未知")。"""
    seen = _capture_body(monkeypatch)
    cfg = _Cfg({"llm": {"zhipu_key": "k", "profiles": [
        {"provider": "zhipu", "model": "glm-4-flash-250414"}]}})
    llm.chat([{"role": "user", "content": "x"}], cfg=cfg, thinking=False)
    assert seen["extra"] is None


def test_profile_extra_body_is_an_escape_hatch_for_new_providers(monkeypatch):
    """新 provider 没登记时,profile 可以自己给 `extra_body`(逃生口,优先级更高)。"""
    seen = _capture_body(monkeypatch)
    cfg = _Cfg({"llm": {"newp_key": "k", "profiles": [
        {"provider": "newp", "model": "m", "base_url": "https://n/v1",
         "extra_body": {"enable_thinking": False, "top_k": 1}}]}})
    llm.chat([{"role": "user", "content": "x"}], cfg=cfg)
    assert seen["extra"] == {"enable_thinking": False, "top_k": 1}


def test_thinking_leak_is_counted_and_warned(monkeypatch, caplog):
    """★ **声明关思考却没关**必须被抓住 —— 这是参数名写错的特征。

    写错时 HTTP 200、content 也正常,唯一症状就是响应里还带思考。
    """
    import logging as _logging

    def fake(url, key, model, messages, temperature, max_tokens, timeout, extra=None):
        llm._LAST.meta = {"content_chars": 10, "reasoning_chars": 8481,
                          "finish_reason": "stop", "reasoning_tokens": 2000}
        return "answer", False

    monkeypatch.setattr(llm, "_call", fake)
    cfg = _Cfg({"llm": {"groq_key": "k", "profiles": [
        {"provider": "groq", "model": "m", "base_url": "https://g/v1"}]}})
    with caplog.at_level(_logging.WARNING, logger="alphaprism.llm"):
        assert llm.chat([{"role": "user", "content": "x"}], cfg=cfg,
                        thinking=False) == "answer"

    snap = {s["key"]: s for s in llm.provider_health()}
    h = snap[llm._Registry.model_key("groq", "m")]
    assert h["thinking_leaks"] == 1, "泄漏必须计数"
    assert h["reasoning_chars"] == 8481, "思考字数要进账单"
    assert any("未生效" in r.getMessage() for r in caplog.records)


def test_reasoning_is_recorded_even_without_declaring(monkeypatch):
    """没声明关思考时也要记思考字数 —— 否则"悄悄贵 13×"在账单上不可见。"""
    def fake(url, key, model, messages, temperature, max_tokens, timeout, extra=None):
        llm._LAST.meta = {"content_chars": 10, "reasoning_chars": 12345,
                          "finish_reason": "stop", "reasoning_tokens": 3000}
        return "answer", False

    monkeypatch.setattr(llm, "_call", fake)
    cfg = _Cfg({"llm": {"zhipu_key": "k", "profiles": [
        {"provider": "zhipu", "model": "m"}]}})
    llm.chat([{"role": "user", "content": "x"}], cfg=cfg)
    snap = {s["key"]: s for s in llm.provider_health()}
    h = snap[llm._Registry.model_key("zhipu", "m")]
    assert h["reasoning_chars"] == 12345
    assert h["thinking_leaks"] == 0, "没声明就不算泄漏,只记账"


def test_thinking_off_does_not_change_failover_semantics(monkeypatch):
    """关思考是**请求体**的事,不得影响健康表/降级链的既有语义。"""
    fake = _caller({"m1": None, "m2": "answer"})
    monkeypatch.setattr(llm, "_call", fake)
    cfg = _Cfg({"llm": {"p1_key": "k", "p2_key": "k", "profiles": [
        {"provider": "p1", "model": "m1", "base_url": "https://p1/v1"},
        {"provider": "p2", "model": "m2", "base_url": "https://p2/v1"}]}})
    assert llm.chat([{"role": "user", "content": "x"}], cfg=cfg,
                    thinking=False) == "answer"
    assert fake.calls == ["m1", "m2"]
    snap = {s["key"]: s for s in llm.provider_health()}
    assert snap[llm._Registry.model_key("p1", "m1")]["last_kind"] == llm.KIND_EMPTY



def test_agent_run_logs_provider_bill(monkeypatch, caplog):
    """run 结束时必须打一行 provider 账单 —— 52% 白耗此前**在日志里没有痕迹**。"""
    import logging as _logging

    from alphaprism.news import agent as A

    monkeypatch.setattr(llm, "_call", _caller({"m1": None, "m2": "answer"}))
    llm.chat([{"role": "user", "content": "x"}], cfg=_cfg(2))     # 造一条失败记录

    # ⚠️ 必须显式抬到 INFO:logger 的**有效级别**来自 root(WARNING),
    #    否则 `logger.info` 在 handler 之前就被过滤掉了(初版这么踩的)
    with caplog.at_level(_logging.INFO, logger="alphaprism.news.agent"):
        A._log_provider_bill()

    joined = " ".join(r.getMessage() for r in caplog.records)
    assert "provider 账单" in joined, f"应打出账单行;实际 {caplog.records}"
    assert "无产出占比" in joined
    assert "m1" in joined and "0/1" in joined, "账单要能看出谁在空转"


def test_provider_bill_never_raises(monkeypatch):
    """账单是**观测**,绝不能因为它出错而毁掉整轮盘前。"""
    from alphaprism.news import agent as A

    def boom():
        raise RuntimeError("health store exploded")

    monkeypatch.setattr(llm, "provider_health", boom)
    A._log_provider_bill()          # 不抛即通过


def test_registry_is_thread_safe(monkeypatch):
    """`batch_concurrency=4` → 多线程同时 `chat()`,失败计数不能丢。"""
    import threading

    def fake(url, key, model, messages, temperature, max_tokens, timeout, extra=None):
        return "", False                                # 恒定空 content

    monkeypatch.setattr(llm, "_call", fake)
    cfg = _cfg(1)
    errs: list[BaseException] = []

    def worker():
        try:
            for _ in range(20):
                llm.chat([{"role": "user", "content": "x"}], cfg=cfg)
        except BaseException as exc:                    # noqa: BLE001
            errs.append(exc)

    ts = [threading.Thread(target=worker) for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()

    assert not errs, f"并发下不应抛异常: {errs}"
    snap = {s["key"]: s for s in llm.provider_health()}
    h = snap[llm._Registry.model_key("p1", "m1")]
    assert h["attempts"] == 80, f"80 次尝试一次都不能丢;实际 {h['attempts']}"


# ================================================================ 失败归因
#
# ⚠️ 背景(2026-09-28 实测):钉死模型的免费日额度耗尽后,连 1 条消息的调用都 429,
# 而当时库里只剩 `coverage` 掉了一个数 —— 分不清"模型没额度"还是"消息有问题"。

def test_failure_summary_is_empty_when_nothing_failed():
    assert llm.failure_summary() == []


def test_failure_summary_names_the_kind_and_the_entry(monkeypatch):
    """★ 失败要能**带着名字和种类**被读出来 —— 否则"灯为什么灰"回查不动。

    依据(2026-09-28 实测):钉死模型的免费日额度耗尽后,连 1 条消息的调用都 429,
    当时库里只剩 `coverage` 掉一个数,没有一处写着"是额度"。
    ⚠️ 归因的**粒度必须与失败一致**:429 是 provider 级(`p:p1`),不该杜撰到模型条目;
    空 content 是条目级,才该点名到模型。
    """
    # 臂 1:provider 级(429)→ 归因落在 **provider** 上
    monkeypatch.setattr(llm, "_call", lambda *a, **k: (_ for _ in ()).throw(
        _http_error(429)))
    llm.reset_provider_health()
    assert llm.chat([{"role": "user", "content": "x"}], cfg=_cfg_1_extra()) is None
    out = llm.failure_summary()
    assert out, "失败后必须给出归因"
    text = "; ".join(out)
    assert "限流/额度" in text, f"429 必须翻成「限流/额度」;实际 {text!r}"
    assert "p:p1" in text and "m:p1/m1" not in text, (
        f"429 是 provider 级,只该点名 provider;实际 {text!r}")

    # 臂 2:条目级(空 content)→ 才点名到 **模型**
    monkeypatch.setattr(llm, "_call", lambda *a, **k: ("", False))
    llm.reset_provider_health()
    # ⚠️ 空返回时 `chat()` 自己返回 `None`(没有可换的下一个) —— 别断言成 ""
    assert llm.chat([{"role": "user", "content": "x"}], cfg=_cfg_1_extra()) is None
    out = llm.failure_summary()
    text = "; ".join(out)
    assert "返回空" in text, f"空 content 必须翻成「返回空」;实际 {text!r}"
    assert "m:p1/m1" in text, f"空 content 是条目级,必须点名模型;实际 {text!r}"


def test_failure_summary_with_baseline_reports_only_new_failures(monkeypatch):
    """带 `before` 基线时只报**本轮新增**的失败 —— 否则跨轮污染。

    实测来源:进程级健康表是累计的,上一轮的失败不该记到这一轮头上。
    """
    def flaky(url, key, model, messages, temperature, max_tokens, timeout,
              extra=None):
        raise _http_error(429)

    monkeypatch.setattr(llm, "_call", flaky)
    cfg = _cfg_1_extra()
    before = llm.provider_health()
    llm.chat([{"role": "user", "content": "x"}], cfg=cfg)
    after = llm.provider_health()

    no_base = llm.failure_summary()
    with_base = llm.failure_summary(before)
    assert no_base and with_base, "两份都该有归因"
    # 增量口径下不该凭空多出别的条目
    assert len(with_base) <= len(no_base)
