# free signals: https://194-242-56-10.sslip.io/m/gh
"""LLM 调用(盘前催化状态判定):多 provider 免费模型自动切换。

settings.yaml `llm.profiles` 为尝试顺序(配额用尽/失败自动换下一个):
  - {provider, model}   provider: openrouter / siliconflow
key 在 settings.local.yaml `llm.<provider>_key`。全部失败返回 None(调用方降级规则判定)。

★ **provider 健康记忆(2026-09-26 实测驱动)** —— 见 `_Health` / `_Registry`。

盘前一次真实 run 实测(1346 条 / 112 次 `chat()` / 233 次底层 HTTP):

| provider | 尝试 | 成功 | 累计 | 均值 |
|---|---|---|---|---|
| `qwen/qwen3.8-27b:free` | 61 | **1** | 3,386.7s | 55.5s |
| `sensenova-6.8-flash-lite` | 112 | 51 | 2,527.8s | 22.6s |
| `deepseek-ai/DeepSeek-V3` | 60 | **60** | 3,132.0s | 52.2s |

**底层 150.8 min 里有 78.5 min(52%)是"已知会失败"的重试** ——
两个推理型模型把 `max_tokens` 全花在思考上、`content` 返回空,
而**"返回空"这条分支不写 `tried_providers`**,于是每一次 `chat()` 都从表头重踩一遍。

**修法分两层,粒度不同(这是本模块的关键设计)**:

| 失败类型 | 记忆粒度 | 理由 |
|---|---|---|
| 429 / 5xx(限流) | **provider 级** | 同 provider 换模型同样会被限流(实测智谱 429 后撞 4.7-flash 又 429) |
| 空 content / 超时 | **模型条目级** | 同一 provider 下 `DeepSeek-V3` 60/60 成功,不能被 `qwen` 拖累 |
| 400/401/403/404 | 模型条目级 + **长冷却** | key 错 / 模型名错,重试无意义,直到配置变更才解除 |

**两条安全阀(缺一不可)**:
  ① 冷却期是**滑动**的,不是永久拉黑 —— 到期自动回来;
  ② **全部条目都在冷却里时强制试一遍**(`_force_open`),绝不允许"因为冷却而返回 None" ——
     否则一个错误的冷却判断会静默降级整条链路(灰灯 / 兜底词表),比慢更糟。
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from dataclasses import dataclass, field

import requests

from .config import Config
from .net import apply_network_policy

logger = logging.getLogger(__name__)

_tls = threading.local()
_thinking_lock = threading.Lock()
_thinking_models: set[str] = set()   # {"provider/model", …} 进程内共享

# 思考型模型 token 预算:思考吃的是同一个 max_tokens 池,小任务实测思考已占
# ~72%(206/287);重任务(词汇卡草稿)推理常到 500~2000 token。3 倍 + 8192 封顶
# 覆盖"内容(原预算)+思考(2~4k)";封顶避开多数服务商 max_tokens 合法域上限。
_THINK_MULTIPLE = 3
_THINK_CEILING = 8192
_TRUNC_RETRY_MULTIPLE = 2
_TRUNC_RETRY_CEILING = 12288


def mark_thinking_model(provider: str, model: str) -> bool:
    """登记思考型模型;首次登记返回 True(供日志)。"""
    key = f"{provider}/{model}"
    with _thinking_lock:
        if key in _thinking_models:
            return False
        _thinking_models.add(key)
        return True


def is_thinking_model(provider: str, model: str) -> bool:
    return f"{provider}/{model}" in _thinking_models


def _thinking_budget(max_tokens: int, retry: bool = False) -> int:
    mult, ceiling = ((_TRUNC_RETRY_MULTIPLE, _TRUNC_RETRY_CEILING) if retry
                     else (_THINK_MULTIPLE, _THINK_CEILING))
    return min(max_tokens * mult, ceiling)


def last_served_model() -> str:
    """最近一次本线程成功返回文本的 provider/model(供 trace 归因:静默回退
    后无法从日志回答"这次 run 是谁跑的")。"""
    return str(getattr(_tls, "served", "") or "")


def last_effective_max_tokens() -> int:
    """最近一次调用的实际生效 max_tokens(思考型放大后的值;供 trace 佐证)。"""
    return int(getattr(_tls, "eff_max_tokens", 0) or 0)

_ENDPOINTS = {
    "openrouter": "https://openrouter.ai/api/v1/chat/completions",
    "siliconflow": "https://api.siliconflow.cn/v1/chat/completions",
    "zhipu": "https://open.bigmodel.cn/api/paas/v4/chat/completions",
}


# ================================================================ provider 健康

#: 失败类型。粒度与冷却时长都由它决定(见模块 docstring 的表)。
KIND_RATE_LIMIT = "rate_limit"      # 429 / 5xx —— provider 级
KIND_EMPTY = "empty_content"        # content 为空(推理模型吃光 token)
KIND_TIMEOUT = "timeout"            # 超时 / 网络异常
KIND_HARD = "hard_4xx"              # 400/401/403/404 —— key 或模型名不对
KIND_SERVER = "server_error"        # 其他 HTTP 错误

#: 每类失败的**基础冷却秒数**与**上限**。冷却按连续失败次数**指数**增长(base·2^(n-1)),
#: 成功后清零 —— 这样"偶尔失败"只短暂让路,"稳定失败"迅速退到上限。
#:
#: ⚠️ **基准必须大于"一次调用的耗时",否则冷却会在两次调用之间就过期。**
#: 这是 A/B 消融实测抓出来的(2026-09-26):
#:
#: | | 每次墙钟 | 底层尝试/次 | 空耗占比 |
#: |---|---|---|---|
#: | 修复前 | 172.7s | 3.00 | **78%** |
#: | 基础冷却 120s | 111.0s | 1.80 | 43% |
#:
#: 120s 时,sensenova 在第 2 次、qwen 在第 4 次**又被重踩** —— 因为一次调用就要 111–178s,
#: 冷却在两次调用之间悄悄到期了。盘前一次调用实测 **100–170s**,故:
#:   - 空 content(单次白等最贵,实测 34–103s)→ 基础 **600s**(≈4–6 次调用),上限 1800s;
#:   - 限流(429 快速失败 ~2s,重试便宜且要察觉恢复)→ 基础 **120s**;
#:   - 超时 → 基础 **180s**。
#: 效果:66 min 的 run 里对死条目的探测从 **61 次**降到 **~7 次**,而恢复仍能在 10 min 内被发现。
_COOLDOWN: dict[str, tuple[float, float]] = {
    KIND_RATE_LIMIT: (120.0, 900.0),
    KIND_EMPTY: (600.0, 1800.0),
    KIND_TIMEOUT: (180.0, 900.0),
    KIND_SERVER: (180.0, 900.0),
    KIND_HARD: (1800.0, 21600.0),
}
#: 冷却指数退避的最大指数(防 `2**n` 溢出)。
_MAX_BACKOFF_POW = 10
#: 达到该**连续**失败次数才开冷却。空 content / hard 4xx 一次即开 ——
#: 它们是"请求形状"决定的确定性失败,再试一次只是再白等一次。
_THRESHOLD: dict[str, int] = {
    KIND_RATE_LIMIT: 1,
    KIND_EMPTY: 1,
    KIND_TIMEOUT: 2,
    KIND_SERVER: 2,
    KIND_HARD: 1,
}


@dataclass
class _Health:
    """单个条目(或 provider)的健康状态。"""
    attempts: int = 0
    ok: int = 0
    seconds: float = 0.0
    fails: int = 0                 # 连续失败数(成功清零)
    total_fails: int = 0
    last_kind: str = ""
    last_error: str = ""
    open_until: float = 0.0        # 冷却截止(timestamps 用 time.time())
    blocked: bool = False          # hard 4xx:配置不变则不解除
    reasoning_chars: int = 0       # 累计"思考"字数(**即使调用成功也要看**)
    thinking_leaks: int = 0        # 声明关思考但仍有思考的次数

    def cooling(self, now: float) -> bool:
        return self.blocked or self.open_until > now


# ================================================================ 关思考的方言
#
# ⚠️ **"关思考"没有统一参数名,而且写错不会报错**(HTTP 仍 200)。
# 2026-09-27 实测(`.tmp/probe_nothink_groq.py` 等):
#
# | provider | ✅ 正确写法 | 实测效果 | ❌ 错写法(**静默无效**) |
# |---|---|---|---|
# | modelscope | `chat_template_kwargs:{enable_thinking:false}` | 思考 24,297→**0** 字;94.4s→7.1s | `thinking:false`、`/no_think` |
# | groq | `reasoning_effort:"low"` | 思考 8,481→**50** 字 | —— |
# | zhipu | **不需要**(glm-4-flash 实测 reasoning=0) | —— | —— |
# | inkstone | **`reasoning_effort:"none"`** | 思考 261→**0** 字;compl_tok 87→**11**(2026-09-28) | `enable_thinking:false`(顶层与 `chat_template_kwargs` 都无效)、`chat_template_kwargs:{thinking:false}`、`/no_think`;顶层 `thinking:false` 直接 **400** |
#
# ⚠️ 因为"写错静默无效",本模块**只登记实测可靠的写法**,不靠猜;
# 且声明的关思考会被**响应校验**兜住(见 `chat()` 的 `thinking_leaks`)。
#
# ⚠️ **inkstone 这一行是"同名模型不等于同方言"的活证据**:它跑的也是 Qwen,
#    但 modelscope 那套 `chat_template_kwargs.enable_thinking=false` 在这里
#    **静默无效**(思考字数 261→263,纹丝不动)。方言跟的是**网关**,不是模型。
_THINKING_OFF: dict[str, dict] = {
    "modelscope": {"chat_template_kwargs": {"enable_thinking": False}},
    "groq": {"reasoning_effort": "low"},
    "inkstone": {"reasoning_effort": "none"},
}

#: **已知存在、但实测不可靠**的关思考写法。登记它只为给出**准确的告警** ——
#: 不然调用方会以为"配了就生效"。
#:
#: ⚠️ OpenRouter 的 `reasoning:{max_tokens:0}` 确实能把 `reasoning_tokens` 归零,
#: 但实测 **3 次里 2 次返回空**(content 空、message 无内容);
#: 而 `reasoning:{effort:"low"}` 虽 3/3 不返空,在短提示词上**测不出减少**
#: (基线 reasoning_tokens [113,253,191] vs effort:low [201,103,265],无统计差别)。
#: **两种都不能进 `_THINKING_OFF`。** 要用 OpenRouter 跑 L1,请换模型,
#: 或用 profile 的 `extra_body` 自担风险。
_THINKING_UNRELIABLE: dict[str, str] = {
    "openrouter": "`reasoning:{max_tokens:0}` 实测 2/3 返空;`effort:low` 未必减少",
}
#: 实测**不需要**关思考的 provider(模型本身不思考)。
#: 单列出来是为了区分"不需要"与"不知道怎么关" —— 后者必须告警。
_THINKING_NOT_NEEDED = frozenset({"zhipu"})

#: 线程本地的"最近一次响应元信息",由 `_call` 填、由 `chat()` 读。
_LAST = threading.local()


def thinking_off_body(provider: str) -> tuple[dict, str, str]:
    """→ `(要合并进请求体的字段, 状态, 说明)`;状态 ∈ `applied`/`not_needed`/`unknown`。

    `unknown` **不猜**:不往请求体里塞没验证过的字段 —— 塞了要么被静默忽略、
    要么(OpenRouter 那种)静默返空。由调用方告警,让"声明了却没生效"能被看见。
    """
    if provider in _THINKING_NOT_NEEDED:
        return {}, "not_needed", ""
    body = _THINKING_OFF.get(provider)
    if body:
        return dict(body), "applied", ""
    return {}, "unknown", _THINKING_UNRELIABLE.get(provider, "")


class _Registry:
    """进程级 provider 健康表。**跨 `chat()` 调用有效** —— 这正是修的那个 bug。

    并发安全:`batch_concurrency=4` 时多个批次线程同时 `chat()`,
    读-改-写必须加锁,否则失败计数会丢(和 `NewsBudget` 的总量线同一个问题)。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[str, _Health] = {}
        self._fingerprint = ""

    # ---- 条目键:两种粒度 ----
    @staticmethod
    def model_key(provider: str, model: str) -> str:
        return f"m:{provider}/{model}"

    @staticmethod
    def provider_key(provider: str) -> str:
        return f"p:{provider}"

    def _get(self, key: str) -> _Health:
        h = self._items.get(key)
        if h is None:
            h = self._items[key] = _Health()
        return h

    def reset(self) -> None:
        with self._lock:
            self._items.clear()
            self._fingerprint = ""

    def sync_config(self, fp: str) -> None:
        """配置指纹变了 → **清空所有健康状态**(用户改了 key / 模型名,理应重来)。

        `blocked` 的语义是"配置不变就别试了",所以配置一变必须放行;
        **连带清掉冷却与失败计数** —— 配置变更是**用户发起的低频事件**,
        此时让所有条目回到同一起跑线,比"只解除拉黑、留着上一次的冷却"
        更容易解释(否则会出现"我明明改了 key,它却说在冷却")。
        """
        with self._lock:
            if self._fingerprint and fp != self._fingerprint:
                n = sum(1 for h in self._items.values() if h.blocked)
                if n:
                    logger.info("LLM 配置已变更 → 解除 %d 个条目的长期拉黑", n)
                for h in self._items.values():
                    h.blocked = False
                    h.open_until = 0.0
                    h.fails = 0
            self._fingerprint = fp

    def cooling(self, key: str, now: float) -> bool:
        with self._lock:
            h = self._items.get(key)
            return bool(h and h.cooling(now))

    def snapshot(self) -> list[dict]:
        """健康快照(供账单/看板)。按累计耗时降序。"""
        with self._lock:
            items = [{"key": k, **vars(h)} for k, h in self._items.items()]
        for it in items:
            it["ok_rate"] = round(it["ok"] / it["attempts"], 3) if it["attempts"] else 0.0
            it["avg_seconds"] = (round(it["seconds"] / it["attempts"], 1)
                                 if it["attempts"] else 0.0)
        return sorted(items, key=lambda x: -x["seconds"])

    def record_ok(self, key: str, seconds: float,
                  provider_key: str | None = None,
                  reasoning_chars: int = 0) -> None:
        """记一次成功。**成功清零连续失败计数** → 冷却按"连续失败"退避,不累计历史。

        `provider_key` 给出时,**连带清掉该 provider 的限流连续计数** ——
        同 provider 下任一模型答上了,就说明这个 provider 现在没被限流,
        不该让上一次 429 的计数继续把后续失败直接推到长冷却。
        (只清计数与冷却,**不动计数器的 attempts/seconds** ——
         否则 provider 键会与模型键重复计账,账单就对不上了。)

        ⚠️ **`reasoning_chars` 要记**:"调用成功"不代表"没浪费" ——
        思考型模型每次多烧 ~13× 延迟却仍然返回 200,账单上不留痕就永远发现不了。
        """
        with self._lock:
            h = self._get(key)
            h.attempts += 1
            h.ok += 1
            h.seconds += seconds
            h.reasoning_chars += int(reasoning_chars or 0)
            h.fails = 0
            h.open_until = 0.0
            h.last_kind = ""
            h.last_error = ""
            if provider_key:
                p = self._items.get(provider_key)
                if p is not None:
                    p.fails = 0
                    p.open_until = 0.0
                    p.last_kind = ""

    def record_thinking_leak(self, key: str, reasoning_chars: int) -> None:
        """声明了 `thinking=false` 却仍有思考 → 计数(参数名写错的特征)。"""
        with self._lock:
            h = self._get(key)
            h.thinking_leaks += 1
            h.last_kind = "thinking_leak"

    def record_fail(self, key: str, kind: str, seconds: float,
                    error: str = "") -> bool:
        """记一次失败。→ 是否**刚刚开启**冷却(供日志,不参与判定)。"""
        base, cap = _COOLDOWN.get(kind, (60.0, 600.0))
        need = _THRESHOLD.get(kind, 1)
        with self._lock:
            h = self._get(key)
            h.attempts += 1
            h.seconds += seconds
            h.fails += 1
            h.total_fails += 1
            h.last_kind = kind
            h.last_error = error[:160]
            if kind == KIND_HARD:
                h.blocked = True
                return True
            if h.fails < need:
                return False
            was = h.open_until > time.time()
            span = base * (2 ** min(h.fails - 1, _MAX_BACKOFF_POW))
            h.open_until = time.time() + min(span, cap)
            return not was


_REGISTRY = _Registry()


def reset_provider_health() -> None:
    """清空健康表(**测试与"手动恢复"用**)。"""
    _REGISTRY.reset()


def provider_health() -> list[dict]:
    """当前 provider 健康快照。真实 HTTP 账 —— 与 `news_run.calls_total` 同口径可对账。"""
    return _REGISTRY.snapshot()


#: 失败种类 → 给人看的中文。**只用于 `degrade_reason`**(看板/库里的"灯为什么灰"),
#: 不参与任何判定 —— 这是可观测性,不是逻辑。
_KIND_CN: dict[str, str] = {
    KIND_RATE_LIMIT: "限流/额度",
    KIND_EMPTY: "返回空",
    KIND_TIMEOUT: "超时",
    KIND_HARD: "凭据或模型名错",
    KIND_SERVER: "服务端错误",
}


def failure_summary(before: list[dict] | None = None) -> list[str]:
    """→ 本轮理解层的**失败归因**(给人看的字符串列表)。

    `before` 给出时做**增量**对比(只数本轮**新增**尝试里的失败),否则用全表。
    ⚠️ **只读**:不改任何计数、不参与任何判定 —— 它是把"灯为什么灰"
    从日志搬进 `degrade_reason`。不然库与看板只能看到覆盖率掉了一个数,
    分不清"模型没额度"还是"消息本身有问题"(实测:免费档日额度耗尽后,
    连一条消息的调用都 429,库里却只剩 `coverage` 下降,查无实据)。
    """

    def _key(d: dict) -> str:
        return str(d.get("key") or "")

    prev = {_key(d): d for d in (before or [])}
    out: dict[str, list[str]] = {}
    for d in provider_health():
        b = prev.get(_key(d))
        if before is not None:
            # ★ 增量口径:只看**本轮新增了尝试**的条目,再看它**最后一次**是不是失败
            # (`last_kind` 在成功时被清空 → "本轮有成功"的条目不会被抓进来)。
            grows = (int(d.get("attempts") or 0)
                     - int((b or {}).get("attempts") or 0))
            if grows <= 0:
                continue
        kind = str(d.get("last_kind") or "")
        if not kind:
            continue
        f = int(d.get("fails") or 0)
        name = _KIND_CN.get(kind, kind)
        out.setdefault(name, []).append(
            f"{_key(d)}" + (f"(连续{f}次)" if f > 1 else ""))
    return [f"{name}:{','.join(sorted(keys))}"
            for name, keys in sorted(out.items())]


def _config_fingerprint(cfg: Config) -> str:
    """profiles + 各 provider key 的指纹。**不落明文 key**(只进哈希)。"""
    profs = _profiles(cfg)
    keys = {}
    for p in profs:
        prov = str(p.get("provider", "")).strip()
        if prov and prov not in keys:
            keys[prov] = str(cfg.get("llm", f"{prov}_key", default="") or "")
    blob = json.dumps({"p": profs, "k": keys}, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _profiles(cfg: Config) -> list[dict]:
    return list(cfg.get("llm", "profiles", default=[]) or [])


def _classify_error(exc: Exception) -> tuple[str, bool]:
    """异常 → `(失败类型, 是否 provider 级)`。

    | 情形 | 类型 | 粒度 |
    |---|---|---|
    | HTTP 429/500/502/503 | `rate_limit` | **provider 级**(同 provider 换模型同样被限流) |
    | HTTP 400/401/403/404 | `hard_4xx` | 条目级 + 长期拉黑 |
    | 其他 HTTP 4xx | `server_error` | 条目级 |
    | 超时 / 连接错误 | `timeout` | 条目级 |

    `provider_level=True` 表示**整组跳过该 provider** ——
    这是 2026-08-29 实测定的(智谱 429 后还撞 4.7-flash 又 429)。
    """
    if isinstance(exc, requests.exceptions.HTTPError):
        resp = getattr(exc, "response", None)
        code = getattr(resp, "status_code", 0) or 0
        if code in (429, 500, 502, 503):
            return KIND_RATE_LIMIT, True
        if code in (400, 401, 403, 404):
            return KIND_HARD, False
        return KIND_SERVER, False
    return KIND_TIMEOUT, False


def _readable(prof: dict, cfg: Config) -> tuple[str, str, str, str] | None:
    """条目是否**配置可用** → `(provider, model, key, url)`;不可用返回 None。

    ⚠️ "配置可用"与"值得尝试"是两件事:前者看 key/model/url 是否齐全,
    后者还要看健康表(见 `_eligible`)。分开是为了让"全在冷却里"能被识别出来
    —— 那时应当**强制试一遍**,而不是当作"没配置"静默返回 None。
    """
    provider = str(prof.get("provider", "")).strip()
    model = str(prof.get("model", "")).strip()
    key = str(cfg.get("llm", f"{provider}_key", default="") or "").strip()
    url = _chat_url(str(prof.get("base_url") or ""), provider)
    if not url or not model or not key:
        return None
    return provider, model, key, url


def _eligible(profiles: list[dict], cfg: Config, now: float,
              force_open: bool) -> list[tuple[str, str, str, str, dict]]:
    """可尝试的条目 → `[(provider, model, key, url, profile)]`,**保持 profiles 顺序**。

    过滤规则:
      - **provider 级冷却**(限流)→ 该 provider 的**所有**条目一起跳过
        (同 provider 换模型无效,2026-08-29 实测);
      - **条目级冷却**(空 content / 超时 / hard 4xx)→ 只跳该条目。

    ⚠️ **不去重同一 provider 的多个 profile**:它们本来就是"配额用尽换下一个"的
    降级链(`glm-4-flash` → `glm-4.7-flash`)。按 provider 去重会把这条链砍掉。
    同 provider 的组内跳过由**本次调用**的 `tried_providers` 负责(仅限流时触发)。

    返回里带上 `profile` 本身,是为了让 `chat()` 能读到 profile 级声明
    (`thinking` / `extra_body`)—— 否则关思考只能靠调用方传参。
    """
    out: list[tuple[str, str, str, str, dict]] = []
    for prof in profiles:
        got = _readable(prof, cfg)
        if got is None:
            continue
        provider, model, key, url = got
        if not force_open:
            if _REGISTRY.cooling(_Registry.provider_key(provider), now):
                continue
            if _REGISTRY.cooling(_Registry.model_key(provider, model), now):
                continue
        out.append((provider, model, key, url, prof))
    return out


def chat(messages: list[dict], cfg: Config | None = None,
         temperature: float = 0.2, max_tokens: int = 1200,
         timeout: int = 150, thinking: bool | None = None,
         restrict_to: list[tuple[str, str]] | None = None) -> str | None:
    """按 profiles 顺序尝试,返回首个成功的文本;全部失败返回 None。

    **每一次尝试都记进 `_REGISTRY`**(进程级,跨调用有效),冷却中的条目直接跳过 ——
    这是"每次都从表头重踩一遍死 provider"那个 52% 白耗的修法。

    限流智能切换(2026-08-29):429/5xx = provider 级限流,同 provider 换模型无效,
    立即跳过该 provider 的所有 profile(避免智谱 429 后还撞 4.7-flash 又 429)。

    ⚠️ **安全阀**:若"配置齐全"的条目全在冷却里,本函数会**强制放开冷却试一遍**,
    而不是返回 None。理由见模块 docstring —— 静默降级(灰灯/兜底)比慢更糟。

    ★ **`thinking`** —— 关思考的**意图**,由调用方给;方言由 `_THINKING_OFF` 翻译:
      - `thinking=False` → 关(applied / not_needed / **unknown 会告警**);
      - `thinking=None`(默认)→ 看 profile 的 `thinking: false` 声明;
      - `thinking=True` → 不干预。

    ⚠️ **不要"试一次看有没有思考再决定"**:实测同一模型开/关思考会**改掉约 20% 的标签**
      (方向反转 2.5%)。逐次自适应 = 同一轮 run 里混了两个标注者 ——
      正是 §11.7 要禁的"混尺子"。所以这是**声明**,不是**探测**。

    ★ **`restrict_to`** —— 把可用的 `(provider, model)` **钉死**在一个白名单里。
      给 L1 用。**这是 §11.7 的硬结论**:实测同一批消息换模型,
      `severity` 三方一致率只有 **13%**(低于随机)、`polarity` 28% ——
      **换模型 = 换标定 = 换灯色**。所以:

      - 白名单里的模型全挂了 → **返回 None(灯走灰)**,**绝不**退回别的模型;
      - 白名单为空列表 → 视为"钉死到空",同样返回 None(而不是放开)——
        配置写错时要**响亮地失败**,不能静默用上别的模型。
    """
    cfg = cfg or Config()
    profiles = _profiles(cfg)
    if restrict_to is not None:
        allow = {(str(p).strip(), str(m).strip()) for p, m in restrict_to}
        kept = [p for p in profiles
                if (str(p.get("provider", "")).strip(),
                    str(p.get("model", "")).strip()) in allow]
        if not kept:
            logger.warning("LLM restrict_to=%s 在当前 profiles 里**一个都没匹配** → "
                           "调用失败(不退回其它模型:换模型会改灯色)",
                           sorted(allow))
            return None
        profiles = kept
    _REGISTRY.sync_config(_config_fingerprint(cfg))

    now = time.time()
    plan = _eligible(profiles, cfg, now, force_open=False)
    if not plan and any(_readable(p, cfg) for p in profiles):
        # 有可用配置、只是全在冷却里 —— 强制试,并记一条**必须可见**的告警
        plan = _eligible(profiles, cfg, now, force_open=True)
        logger.warning("LLM 全部 %d 个条目均在冷却中 —— 强制试一遍"
                       "(不允许因冷却而静默降级)", len(plan))

    tried_providers: set[str] = set()
    for prof_got in plan:
        provider, model, key, url = prof_got[:4]
        prof = prof_got[4] if len(prof_got) > 4 else {}
        if provider in tried_providers:
            continue     # 该 provider 本次调用已判定限流
        mkey = _Registry.model_key(provider, model)
        pkey = _Registry.provider_key(provider)

        # ---- 关思考:调用方说了算 > profile 声明 > 不说 ----
        # `thinking=False` 读作"这个任务不要思考" → 要把思考**关掉**。
        # ⚠️ 别写成 `want_off = thinking` —— 那样 False 会变成"不关",正好反了(踩过)。
        declared = prof.get("thinking")
        want_off = (thinking is False) if thinking is not None else (declared is False)
        extra: dict = {}
        if want_off:
            extra, how, why = thinking_off_body(provider)
            if how == "unknown":
                logger.warning("LLM[%s/%s] 声明了 thinking=false,但**该 provider 的关思考"
                               "写法未登记或不可靠** —— 不会塞任何未验证的参数。%s"
                               "请在实测后登记进 llm._THINKING_OFF",
                               provider, model, (why + ";") if why else "")
        profile_extra = prof.get("extra_body")
        if isinstance(profile_extra, dict):
            extra = {**extra, **profile_extra}     # profile 的逃生口优先级更高

        t0 = time.time()
        try:
            # 分支侧兜底:已登记的思考型模型自动放大 max_tokens——
            # 关思考方言生效的模型不会看到思考字段 → 不会被登记 → 不放大;
            # 关不掉/未配置关思考的 → 检测到思考即登记并放大。两套策略在同一路径互洽。
            eff = (_thinking_budget(max_tokens)
                   if is_thinking_model(provider, model) else max_tokens)
            _tls.eff_max_tokens = eff    # 观测:trace 可证"这次用了多大预算"
            text, saw_r = _call(url, key, model, messages, temperature, eff,
                                timeout, extra or None)
            if saw_r and mark_thinking_model(provider, model):
                logger.info("LLM[%s/%s] 检测为思考型:后续调用 max_tokens 自动放大 "
                            "%d 倍(≤%d)", provider, model,
                            _THINK_MULTIPLE, _THINK_CEILING)
        except Exception as exc:  # noqa: BLE001
            dt = time.time() - t0
            kind, provider_level = _classify_error(exc)
            if provider_level:
                tried_providers.add(provider)
                opened = _REGISTRY.record_fail(pkey, kind, dt, str(exc))
                logger.warning("LLM[%s/%s] 限流(%s),整组跳过 provider%s",
                               provider, model, str(exc)[:60],
                               "(已开冷却)" if opened else "")
            else:
                opened = _REGISTRY.record_fail(mkey, kind, dt, str(exc))
                logger.warning("LLM[%s/%s] 失败[%s](%s),切换下一个%s",
                               provider, model, kind, str(exc)[:60],
                               "(已开冷却)" if opened else "")
            continue
        dt = time.time() - t0
        meta = getattr(_LAST, "meta", None) or {}
        if text:
            _tls.served = f"{provider}/{model}"      # 观测:本次由谁服务(分支侧)
            _REGISTRY.record_ok(mkey, dt, provider_key=pkey,
                                reasoning_chars=int(meta.get("reasoning_chars") or 0))
            # ★ **声明关思考却没关**必须可见:参数名写错时 HTTP 仍 200,
            #   只是每次调用多花 ~13× 延迟(实测 94.4s → 7.1s)。不校验就永远发现不了。
            if want_off and int(meta.get("reasoning_chars") or 0) > 0:
                _REGISTRY.record_thinking_leak(mkey, int(meta["reasoning_chars"]))
                logger.warning("LLM[%s/%s] 声明 thinking=false **未生效** —— "
                               "响应仍带 %d 字思考(tok=%s);参数名可能写错",
                               provider, model, meta["reasoning_chars"],
                               meta.get("reasoning_tokens"))
            return text
        # 分支侧兜底:content 空 + 已登记的思考型 → 同模型升预算重试一次
        # (重试成功走 record_ok,不进"空 content"冷却;仍空才交给下方统一记账)
        if is_thinking_model(provider, model):
            retry = _thinking_budget(max_tokens, retry=True)
            logger.warning("LLM[%s/%s] content 空(疑思考耗尽预算),升 max_tokens "
                           "%d→%d 重试一次", provider, model, eff, retry)
            try:
                text, _ = _call(url, key, model, messages, temperature, retry,
                                timeout, extra or None)
            except Exception as exc:  # noqa: BLE001 —— 重试失败交给下方统一记账
                logger.warning("LLM[%s/%s] 升预算重试失败(%s)",
                               provider, model, str(exc)[:60])
            if text:
                _tls.served = f"{provider}/{model}"
                _REGISTRY.record_ok(mkey, time.time() - t0, provider_key=pkey,
                                    reasoning_chars=int(
                                        (getattr(_LAST, "meta", None) or {})
                                        .get("reasoning_chars") or 0))
                return text
        # ★ **空 content 也记进健康表** —— 这是本轮修的核心 bug:
        #   此前这里只 warning,于是每次 chat() 都重踩同一个推理模型(实测 61/112 次)。
        opened = _REGISTRY.record_fail(mkey, KIND_EMPTY, dt, "content 为空")
        logger.warning("LLM[%s/%s] 返回空,切换下一个%s", provider, model,
                       "(已开冷却)" if opened else "")
    logger.info("LLM 全部可用模型失败,返回 None(调用方降级规则)")
    return None


def _chat_url(base_url: str, provider: str) -> str:
    """规范化聊天端点:接受完整端点或常规 Base URL(自动补 /chat/completions)。

    行业惯例(OpenAI SDK 等):Base URL 指向 API 根(如 https://api.deepseek.com/v1),
    客户端负责拼接 /chat/completions。内置服务商的 _ENDPOINTS 已是完整端点,幂等通过。
    """
    url = str(base_url or "").strip() or _ENDPOINTS.get(provider)
    if not url:
        return ""
    url = url.rstrip("/")
    if not url.endswith("/chat/completions"):
        url += "/chat/completions"
    return url


def test_connection(provider: str, model: str,
                    base_url: str = "", key: str = "",
                    timeout: int = 20) -> tuple[bool, str]:
    """测试单个 LLM 连接(Web 设置面板「测试连接」)。

    用最小请求(1 token)验证 Base URL + API Key 是否有效;
    返回 (ok, message),不写任何配置、不落日志明文 key。
    """
    url = _chat_url(base_url, provider)
    if not url:
        return False, f"未知服务商「{provider}」且未填 Base URL"
    if not model:
        return False, "缺少模型名称"
    if not key:
        return False, "没有可用的 API Key(请在表单中输入或先保存)"
    try:
        apply_network_policy(True)
        resp = requests.post(
            url,
            json={"model": model,
                  "messages": [{"role": "user", "content": "ping"}],
                  "max_tokens": 1},
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            timeout=timeout,
        )
        if resp.status_code >= 400:
            detail = ""
            try:
                js = resp.json()
                err = js.get("error") if isinstance(js, dict) else js
                detail = str(err)[:160]
            except Exception:  # noqa: BLE001
                detail = resp.text[:160]
            return False, f"HTTP {resp.status_code}: {detail or '请求被拒绝'}"
        # HTTP 200 但 content 为空:reasoning 模型(如 glm-4.6/qwq)只输出思考,max_tokens=1 时
        # content 必为 null——连接是通的,但「测试成功」会误导用户以为可用,实际一用就截断。
        try:
            msg = (resp.json().get("choices") or [{}])[0].get("message") or {}
            if not msg.get("content") and (msg.get("reasoning_content") or msg.get("reasoning")):
                if mark_thinking_model(provider, model):
                    logger.info("LLM[%s/%s] 设置页探针判定思考型,已登记自动放大预算",
                                provider, model)
                return True, ("连接成功(检测到思考型模型:系统已自动放大其 token 预算,"
                              "无需手动调整;思考会略增响应延迟)")
        except Exception:  # noqa: BLE001
            pass
        return True, f"连接成功({model})"
    except Exception as exc:  # noqa: BLE001
        return False, f"请求失败: {str(exc)[:160]}"


def _call(url: str, key: str, model: str, messages: list[dict],
          temperature: float, max_tokens: int, timeout: int,
          extra: dict | None = None) -> tuple[str, bool]:
    """单次 HTTP 调用。`extra` 会被**合并进请求体**(关思考的方言走这里)。

    ⚠️ 顺带把**响应元信息**存进线程本地的 `_LAST.meta`(content/思考/token 用量),
    供 `chat()` 做"声明了关思考、实际没关"的校验 —— 这是本模块唯一能发现
    **参数名写错却不报错**的地方(实测:`thinking:false`、顶层 `reasoning_effort`
    都会被静默忽略,HTTP 仍 200)。
    返回 (text, saw_reasoning):saw_reasoning=响应带思考字段(思考型证据,
    调用方据此登记该模型并放大后续预算)。
    """
    apply_network_policy(True)
    _LAST.meta = None                       # 先清,避免相邻调用读到上一次的元信息
    body: dict = {"model": model, "messages": messages,
                  "temperature": temperature, "max_tokens": max_tokens}
    if extra:
        # per-profile 透传(sensenova thinking/reasoning_effort 等 provider 私有参数)
        body.update(extra)
    resp = requests.post(
        url,
        json=body,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        timeout=timeout,
    )
    resp.raise_for_status()
    js = resp.json()
    choice = (js.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    content = msg.get("content")
    reasoning = msg.get("reasoning_content") or msg.get("reasoning") or ""
    saw_reasoning = bool(reasoning)
    usage = js.get("usage") or {}
    _LAST.meta = {
        "content_chars": len(str(content or "")),
        "reasoning_chars": len(str(reasoning)),
        "finish_reason": str(choice.get("finish_reason") or ""),
        "prompt_tokens": usage.get("prompt_tokens"),
        "completion_tokens": usage.get("completion_tokens"),
        "reasoning_tokens": (usage.get("completion_tokens_details") or {})
                            .get("reasoning_tokens"),
    }
    if content:
        return str(content), saw_reasoning
    # reasoning 模型(如 z-ai/glm-5.3-free)可能把 token 预算全花在思考上,content 为 null:
    # finish=length = 思考未完成即截断,输出必然残缺 → 返回空让上层升预算重试或换下一个;
    # 不返回 reasoning_content(那是思考过程,不是答案)。
    finish = str(choice.get("finish_reason") or "")
    if saw_reasoning:
        logger.warning("LLM[%s] reasoning 模型 content 为空(finish=%s,max_tokens=%d)——"
                       "token 预算被思考耗尽", model, finish, max_tokens)
    return "", saw_reasoning
