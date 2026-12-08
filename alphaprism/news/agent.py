"""P1 Agent 运行时:**唯一 LLM 面**。

**职责边界(目标形态 §2.3)**:Agent 只做理解,不做决定。系统只定义目标与产出格式,
**不预设调用次数与流程**——调用几次、是否查池、是否 self_critique、如何处理模糊边界,
全由 Agent 自己决定;但**自主权在成本上限之内行使**(约束的是上限,不是方式)。

照搬 `nl2strat/repair.py` 的成熟模式(实施方案 §0.3「可复用资产」):
  - 动作空间**封闭**(5 个动作;越界不执行、只回一条观察);
  - **约束靠代码不靠 prompt**——契约校验在**应用时**做,违约抛 `ContractError`,
    由分发层转成观察回给模型(不是静默降级,也不是炸掉整批);
  - **两级预算**(单批调用上限 + 全批次总调用上限),**不做按动作类型的细配额**
    (A.7:盘前动作同质,细配额是过度设计);
  - LLM 决策面经 `next_action(prompt) -> dict` 注入 → 与模型解耦、纯函数化可测。

**三个上限全部由"批次数 × 批大小"推导**(目标形态 §4.2 / A.8.1),不是一个手填的数。
`max_steps` 的职责是**防死循环**,不是成本杠杆;成本控制靠**批大小 + prompt 的粒度引导 +
账单观测**(§4.2)。

⚠️ **粒度假设是实测推翻了初稿的地方**(附录四 发现 1):初稿按"每批 2 次调用"推导,
实测模型在 5 条消息的批里**逐条调用** classify → 于 `max_calls=2` 处被截断 → 覆盖 40% →
整批降级。**熔断跑在正常路径上 = 参数失配**。现按 `ITEMS_PER_CLASSIFY_CALL` 所引导的
粒度推导,并同步在 prompt 里说明成本模型。
"""
from __future__ import annotations

import json
import logging
import math
import secrets
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

from . import prompts
from .collect import BATCH_SIZE
from .contract import (
    ENTITY_ROLE, ENTITY_TYPE, EVENT_TYPE, GROUP_CONFIDENCE, POLARITY, SCOPE,
    SEVERITY, STOP_BATCH_CALLS, STOP_CALLS_TOTAL, STOP_FINALIZED,
    STOP_OUTPUT_INVALID, STOP_SKIPPED, STOP_STEPS_EXHAUSTED, TRANSMISSION,
    BatchInput, BatchResult, BudgetView, ContractError, Entity, GroupHint,
    LabelItem, Msg, PoolImpact, PoolView,
)
from .trace import NewsTrace

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- 预算推导
# P0 实测(实施方案 §六 P0 验收):隔夜窗入窗 1080 条 ÷ 每批 25 条 = **44 批**。
# ⚠️ 不是文档 §4.2 早期的 16–20 批估计——按它设定会在**正常路径上频繁熔断**。
#
# ⚠️ 二稿修正(真实 LLM 冒烟实测):初稿按"每批 2 次调用"推导预算,**实测被推翻**。
#    实测 glm-4-flash 在 5 条消息的批里**逐条调用** classify(step1→id105,step2→id104),
#    于 max_calls=2 处被截断 → 覆盖 2/5=40% → 整批降级。
#    **这正是 A.8.1 说的"参数失配":熔断跑在了正常路径上。**
#    根因是粒度假设错了——"一次 classify 覆盖整批"是**期望**,不是**保证**;
#    而 prompt 明确允许"分多次 classify"。修法两条(缺一不可):
#      ① prompt 说明成本模型并给出粒度引导(逐条调用会耗光额度 → 后面的消息没被分析);
#      ② 预算按**粒度引导所需**推导,并留深挖余量。
#    单靠①不行:模型看过"调用剩 2"仍逐条调用(它优先"仔细"而非"省")。

#: 每次 `classify` 应覆盖的消息数 —— **粒度引导的下限**,不是硬性流程约束
#: (目标形态 §2.3:系统不预设调用次数)。它是预算推导的基准。
ITEMS_PER_CLASSIFY_CALL = 5
#: 每批的结构性调用:finalize + 余量(重分类 / 工具往返)。
STRUCTURAL_CALLS_PER_BATCH = 2
#: 单批额外允许的深挖调用(critique / 再分类)。
DIG_IN_CALLS_PER_BATCH = 2
#: 步数余量系数:覆盖被拒动作(critique / 重试 / 越界输出)。
STEPS_SLACK_RATIO = 0.5
#: 步数全局余量(常数项)。
STEPS_MARGIN = 10
#: 单批内"输出不可用"的连续容忍次数(未知动作 / 契约拒绝 / 解析失败)。
#: 超过即中止该批 → `STOP_OUTPUT_INVALID`(§4.3 五个未覆盖入口之一)。
MAX_CONSECUTIVE_FAILURES = 3
#: 连续多少批"输出失败"就中止整轮 —— LLM 不可达时不必把预算烧光。
MAX_CONSECUTIVE_INVALID_BATCHES = 2
#: 单次决策调用的输出上限:25 条消息的标签 JSON 可能很长(实测留足余量)。
MAX_TOKENS_DECISION = 4000
#: 决策温度:闭集分类要的是稳定,不是创意。
TEMPERATURE_DECISION = 0.1

#: 封闭动作集(§六 P1)——5 项,与目标形态 §2.3 的五项自主权一一对应。
TOOL_NAMES = ("classify", "lookup_pool", "self_critique", "mark_uncertain", "finalize")

#: **不消耗调用预算**的动作:`lookup_pool` 是确定性本地查询(零额外 LLM),
#: 让它免费,模型才会放心地用它核对自选池(§2.3「是否调用工具」由 Agent 决定)。
FREE_TOOLS = frozenset({"lookup_pool"})

#: 可被 `mark_uncertain` 标记 / `self_critique` 修正的字段(判断类字段)。
#: `id` 不在内:身份不可改;`reasoning`/`event_label` 是展示文本,不是判断。
MARKABLE_FIELDS = frozenset({"scope", "polarity", "severity", "event_type",
                             "transmission", "pool_impact", "entities"})


def calls_per_batch(batch_size: int) -> int:
    """一批的**期望**调用数 = 按粒度引导所需的 classify 次数 + 结构性调用。

    P0 实测 batch_size=25、`ITEMS_PER_CLASSIFY_CALL=5` → `5 + 2 = 7`。
    """
    return math.ceil(max(1, batch_size) / ITEMS_PER_CLASSIFY_CALL) + STRUCTURAL_CALLS_PER_BATCH


def derive_max_batch_calls(batch_size: int) -> int:
    """单批调用上限(§2.4 第一级:防止某一批反复深挖)= 期望值 + 深挖余量。"""
    return calls_per_batch(batch_size) + DIG_IN_CALLS_PER_BATCH


def derive_max_calls(batches: int, batch_size: int = BATCH_SIZE) -> int:
    """全批次总调用上限(§2.4 第二级:防止总量失控)。

    **取各批允许量之和 —— 它是失效保护,不是成本紧缩杠杆。**

    ⚠️ 不要把它设成小于该值:那会让**正常路径被截断**。实测证据:5 条消息的批、
    总量 2 → 模型逐条调用 → 覆盖 40% → 整批降级、灯走灰。
    真正的成本控制靠三处:批大小、prompt 的粒度引导、`calls_total` 账单观测
    (目标形态 §4.2「要控成本,杠杆在批大小和总调用上限,不在 max_steps」)。
    """
    return max(batches, 1) * derive_max_batch_calls(batch_size)


def derive_max_steps(batches: int, batch_size: int = BATCH_SIZE) -> int:
    """`max_steps` 由**批次数 × 单批允许量**推导(目标形态 §4.2 / A.8.1)。

    P0 实测:44 批 × 单批 9 → `44×9×1.5 + 10 = 604`。

    职责是**防死循环**,不是控成本——所以它刻意宽松(还要容纳被拒动作:
    它们占步不占调用)。熔断应当是异常路径:正常轮次频繁熔断 = 参数失配,
    应调大而非接受。
    """
    per_batch = derive_max_batch_calls(batch_size)
    return int(batches * per_batch * (1 + STEPS_SLACK_RATIO)) + STEPS_MARGIN


def agent_cfg(cfg=None) -> dict:
    """取 `news.agent` 段;取不到返回 `{}`(回落模块常量)。"""
    if cfg is None:
        try:
            from ..config import Config
            cfg = Config()
        except Exception:                            # 配置缺失不应阻断单测
            return {}
    if isinstance(cfg, dict):
        return (cfg.get("news") or {}).get("agent") or {}
    return cfg.get("news", "agent", default={}) or {}


#: `layer_thinking` 的"键不存在"哨兵 —— 与"显式写了 null"区分开。
_MISSING = object()


def layer_thinking(cfg, layer: str):
    """取**某一层**的 `thinking` 声明:`news.agent.<layer>_thinking`。

    缺席时回落 `news.agent.thinking`(旧键,历史上只给自主 Agent 用)。
    两者都没有 → `None` = **不干预**(§11.6:开/关思考会改掉约 20% 的标签,
    所以"关"必须有实测背书,不能由默认值悄悄做掉)。

    **为什么要分层而不是一个全局键**:L1/L2 与旧 Agent 的诉求相反 ——
    L1 是"全量、受约束、不需要思考"的一层(关掉实测 13× 提速),
    而旧 Agent 是**对照路径**,关掉它等于**同时改掉 A/B 的对照组**。
    """
    a = agent_cfg(cfg)
    v = a.get(f"{layer}_thinking", _MISSING)
    if v is _MISSING:
        v = a.get("thinking")
    return None if v is None else bool(v)


def budget_from_config(cfg, batches: int, batch_size: int = BATCH_SIZE) -> NewsBudget:
    """按 `news.agent` 段构造预算(settings.yaml → 代码的接线点)。

    三个上限**全部由批次数与批大小推导**——配置只能调粒度与余量,
    **不能把它们变成与规模脱钩的魔法数**;否则"参数失配 → 正常路径频繁熔断"会复发。
    """
    a = agent_cfg(cfg)
    items = max(1, int(a.get("items_per_classify_call", ITEMS_PER_CLASSIFY_CALL)))
    structural = max(1, int(a.get("structural_calls_per_batch", STRUCTURAL_CALLS_PER_BATCH)))
    dig_in = max(0, int(a.get("dig_in_calls_per_batch", DIG_IN_CALLS_PER_BATCH)))
    slack = float(a.get("steps_slack_ratio", STEPS_SLACK_RATIO))
    margin = int(a.get("steps_margin", STEPS_MARGIN))
    cpb = math.ceil(max(1, batch_size) / items) + structural
    per_batch = cpb + dig_in
    n = max(batches, 1)
    return NewsBudget(max_steps=int(n * per_batch * (1 + slack)) + margin,
                      max_calls=n * per_batch, max_batch_calls=per_batch)


@dataclass
class NewsBudget:
    """两级预算(目标形态 §2.4):**单批调用上限 + 全批次总调用上限**。

    `steps` 与 `calls` 是两条独立的线:
      - **step** = 一次循环迭代 = 一次决策(一次 `next_action`);
      - **call** = 一次 LLM 调用 = 决策调用 + critique 调用。

    `max_steps` / `max_calls` / `max_batch_calls` 三者**全部由批次数与批大小推导**
    (见 `derive_max_steps` / `derive_max_calls` / `derive_max_batch_calls`)。

    ★ **并发安全**(`batch_concurrency > 1` 时多个批次共用一个 budget 实例):
      - **总量线**(`steps_left` / `calls_left`)是全 run 共享资源 → 用 `_lock` 保护,
        否则两个线程同时 `spend_call()` 会**超发**(读-改-写竞态);
      - **单批线**(`batch_calls`)是**每批私有**的 → 存进 `threading.local`,
        `begin_batch()` 只重置**当前线程**的计数。此前它是普通字段,
        并发下 `b02` 的 `begin_batch()` 会把 `b01` 已用次数清零 →
        `max_batch_calls` 形同虚设(单批上限被别的批次洗掉)。
      - `batch_calls` 由字段改为**属性**:读写仍走 `budget.batch_calls`(调用方无感)。
    """
    max_steps: int
    max_calls: int
    max_batch_calls: int = 0        # 0 → 按 BATCH_SIZE 推导(见 derive_max_batch_calls)
    steps_left: int = field(init=False)
    calls_left: int = field(init=False)
    #: 单批计数(线程私有)+ 总量计数锁。`repr=False`:不进日志/断言噪音。
    _batch_local: threading.local = field(default_factory=threading.local,
                                          init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock,
                                  init=False, repr=False)

    def __post_init__(self) -> None:
        if self.max_batch_calls <= 0:
            self.max_batch_calls = derive_max_batch_calls(BATCH_SIZE)
        self.steps_left = self.max_steps
        self.calls_left = self.max_calls

    @property
    def batch_calls(self) -> int:
        """**当前线程**这一批已消耗的调用数。"""
        return getattr(self._batch_local, "n", 0)

    def begin_batch(self) -> None:
        """新批开始:重置**本线程**的单批计数(总量计数跨批连续)。"""
        self._batch_local.n = 0

    def can_call(self) -> str:
        """→ 可调用返回 `""`;否则返回阻塞原因(两级之一,即 `STOP_*` 常量)。"""
        if self.calls_left <= 0:
            return STOP_CALLS_TOTAL
        if self.batch_calls >= self.max_batch_calls:
            return STOP_BATCH_CALLS
        return ""

    def spend_step(self) -> bool:
        with self._lock:
            if self.steps_left <= 0:
                return False
            self.steps_left -= 1
            return True

    def spend_call(self) -> bool:
        with self._lock:
            if self.calls_left <= 0:
                return False
            self.calls_left -= 1
        self._batch_local.n = self.batch_calls + 1
        return True

    def view(self) -> BudgetView:
        """给 Agent 看的快照(§2.3:Workflow 只报数,不指挥)。"""
        with self._lock:
            return BudgetView(steps_left=self.steps_left, calls_left=self.calls_left,
                              max_steps=self.max_steps, max_calls=self.max_calls)


# ---------------------------------------------------------------- 动作解析


def parse_action_json(text: str) -> dict | None:
    """从模型输出里取**首个可解析的 JSON 对象**;取不到返回 None。

    与 `nl2strat/repair.parse_action_json` 同套路,但本模块**不 import nl2strat**
    ——那是另一条流水线,复用其"模式"而非其代码,避免两条链路互相牵制(§0.3)。

    解析成功后再过一道 `_normalize_action`:模型有时**不套信封**,直接吐一个标签项
    (见该函数注释),那样会被当成"动作 ''"拒绝三次 → 整批 `output_invalid`。
    """
    if not text:
        return None
    dec = json.JSONDecoder()
    idx = text.find("{")
    while idx >= 0:
        try:
            obj, _ = dec.raw_decode(text[idx:])
        except json.JSONDecodeError:
            idx = text.find("{", idx + 1)
            continue
        return _normalize_action(obj) if isinstance(obj, dict) else None
    return None


#: 标签项的"指纹"字段:出现这些键说明模型给的是**一条标签**,不是动作信封。
_LABEL_FINGERPRINT = ("polarity", "severity", "event_type", "scope")


def _normalize_action(obj: dict) -> dict:
    """把模型漏掉信封的输出**补回**成动作;补不了就原样返回(交由 `_dispatch` 拒绝)。

    ⚠️ **真实 run 实测(2026-09-25,首次联网跑,批 b03)**:
    模型连发 3 次裸标签 ——

        {"id": 51, "scope": "industry", "polarity": "bullish", ...}

    而没有 `{"tool": "classify", "args": {"items": [...]}}` 信封。
    `_dispatch` 只能报"动作 '' 不在封闭动作集",连续 3 次触发
    `MAX_CONSECUTIVE_FAILURES` → 该批 `output_invalid` → **25 条消息被整批丢弃**
    (trace: `batch_end b03 stop_reason=output_invalid processed=0`)。

    这不是模型"不听话",而是**信封是可推断的**:一个带 `id` 且带标签字段的裸对象,
    语义上只可能是 `classify` 的单条 items。补信封比丢弃 25 条消息**更符合**
    「全部消息进 Agent、取舍在 Workflow」(§九)的架构契约 —— 后者才是浪费。

    只认**高置信**的裸标签(必须同时有 `id` 与至少一个标签指纹字段);
    其余形状一律原样返回,不猜。

    另有一种同样高置信的形状:**顶层就是 `{"items":[...]}`**
    (模型只丢了 `tool`/`args` 两层,没丢 items)。判据是 items 里**每一项都像标签**
    —— 只错一层时补回去是安全的;混进别的东西就原样返回。
    """
    if "tool" in obj or "args" in obj:
        return obj                      # 已有信封(或残缺信封)→ 交给 _dispatch 判
    # 形状二:{"items": [<标签>, ...]}(少了两层信封)
    items = obj.get("items")
    if isinstance(items, list) and items and all(
            isinstance(x, dict) and "id" in x
            and any(x.get(k) is not None for k in _LABEL_FINGERPRINT)
            for x in items):
        return {"tool": "classify", "args": {"items": items}}
    # 形状一:单条裸标签
    if "id" not in obj:
        return obj
    # 指纹字段必须**有实际取值** —— `{"id":1,"polarity":null}` 不是标签。
    if not any(obj.get(k) is not None for k in _LABEL_FINGERPRINT):
        return obj
    return {"tool": "classify", "args": {"items": [obj]}}


def _as_id(value: Any) -> int:
    if value is None or isinstance(value, bool):
        raise ContractError(f"id={value!r} 非法:必须是正整数")
    if isinstance(value, int):
        mid = value
    elif isinstance(value, str) and value.strip().lstrip("-").isdigit():
        mid = int(value.strip())
    else:
        raise ContractError(f"id={value!r} 非法:必须是正整数")
    if mid <= 0:
        raise ContractError(f"id={mid} 非法:必须是正整数")
    return mid


def _as_list(value: Any, field_name: str) -> list:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ContractError(f"{field_name} 必须是数组")
    return value


def _as_importance(value: Any) -> int | None:
    """L2 的重要性打分(1-5)→ 宽容解析。**展示字段不杀行**:
    缺省/None → None(未打分);越界或非整数 → None(精选回落确定性排序)。
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int) and 1 <= value <= 5:
        return value
    if isinstance(value, float) and value.is_integer() and 1 <= value <= 5:
        return int(value)
    if isinstance(value, str) and value.strip().isdigit() and 1 <= int(value) <= 5:
        return int(value)
    return None


def _pick_enum(field_name: str, value: Any, enum, hint: str = "") -> str:
    if value is None:
        raise ContractError(f"{field_name} 缺失 —— 必须从封闭枚举里选:{sorted(enum)}"
                            + (f";{hint}" if hint else ""))
    v = str(value).strip()
    if v not in enum:
        raise ContractError(f"{field_name}={v!r} 不在封闭枚举内;合法取值:{sorted(enum)}"
                            + (f";{hint}" if hint else ""))
    return v


#: 实测发现(真实 LLM 冒烟):模型会自造 `entity.type='commodity'` 表示大宗商品/期货品种。
#: 枚举里没有这一类,而 15 类事件里也没有 —— 修法是**给映射指引**,不是偷偷加值
#: (目标形态 §2.1:新增类型需人工确认)。该缺口已记入文档,供 P2 复核枚举时参考。
ENTITY_TYPE_HINT = ("注意:没有 commodity 这个取值 —— 大宗商品/期货品种请用 industry(板块)"
                    "或 other(单个品种)")


def _parse_entity(d: Any) -> Entity:
    if not isinstance(d, dict):
        raise ContractError("entities 元素必须是 JSON 对象")
    name = str(d.get("name") or "").strip()
    if not name:
        raise ContractError("entities 元素缺 name —— 原文写法是审计凭据")
    e = Entity(name=name,
               canonical=str(d.get("canonical") or name).strip() or name,
               type=_pick_enum("entity.type", d.get("type"), ENTITY_TYPE,
                               hint=ENTITY_TYPE_HINT),
               role=_pick_enum("entity.role", d.get("role"), ENTITY_ROLE))
    e.validate()
    return e


def _parse_pool_impact(d: Any, pool: PoolView | None) -> PoolImpact:
    if d is None:
        return PoolImpact()
    if not isinstance(d, dict):
        raise ContractError("pool_impact 必须是对象 {\"industries\":[],\"symbols\":[]}")
    pi = PoolImpact(
        industries=[str(x) for x in _as_list(d.get("industries"), "pool_impact.industries")],
        symbols=[str(x) for x in _as_list(d.get("symbols"), "pool_impact.symbols")])
    if pool is not None:
        bad_i = set(pi.industries) - pool.industry_codes()
        if bad_i:
            raise ContractError(f"pool_impact.industries 含池外代码 {sorted(bad_i)} —— "
                                f"对池封闭:只能从池清单里选")
        bad_s = set(pi.symbols) - pool.symbol_codes()
        if bad_s:
            raise ContractError(f"pool_impact.symbols 含池外代码 {sorted(bad_s)} —— "
                                f"对池封闭:只能从池清单里选")
    return pi


def label_from_dict(d: Any, *, pool: PoolView | None = None,
                    input_ids: set[int] | None = None) -> LabelItem:
    """JSON 对象 → `LabelItem`。**已知字段一律严格校验**,违约抛 `ContractError`。

    未知键**忽略**:模型的习惯性多余字段(如已删除的 `confidence`)进不了任何下游字段,
    不构成脏数据;原始输出在 trace 里留痕。但**已知字段的取值一个都不放过**——
    静默降级会让脏数据流进灯与账单。
    """
    if not isinstance(d, dict):
        raise ContractError(f"items 元素必须是 JSON 对象,收到 {type(d).__name__}")
    it = LabelItem(
        id=_as_id(d.get("id")),
        scope=_pick_enum("scope", d.get("scope"), SCOPE),
        polarity=_pick_enum("polarity", d.get("polarity"), POLARITY),
        severity=_pick_enum("severity", d.get("severity"), SEVERITY),
        event_type=_pick_enum("event_type", d.get("event_type"), EVENT_TYPE),
        # ★ L1 字段:事件主体单字符串。说不清就留空,**不猜**(归一化在 Workflow 侧做)
        actor=str(d.get("actor") or "").strip(),
        entities=[_parse_entity(e) for e in _as_list(d.get("entities"), "entities")],
        transmission=[_pick_enum("transmission", c, TRANSMISSION)
                      for c in _as_list(d.get("transmission"), "transmission")],
        pool_impact=_parse_pool_impact(d.get("pool_impact"), pool),
        event_label=str(d.get("event_label") or ""),
        uncertain_fields=[str(f) for f in _as_list(d.get("uncertain_fields"),
                                                   "uncertain_fields")],
        secondary_events=(str(d["secondary_events"]) if d.get("secondary_events") else None),
        reasoning=str(d.get("reasoning") or ""),
        # ★ L2 展示打分(宽容解析):展示字段不杀行 —— 越界/非整数取 None,
        #   列表精选会回落到确定性排序;与判定字段(严格枚举)刻意不同。
        importance=_as_importance(d.get("importance")),
        importance_reason=str(d.get("importance_reason") or ""),
    )
    if input_ids is not None and it.id not in input_ids:
        raise ContractError(f"id={it.id} 不在本批输入集内(本批 {len(input_ids)} 条)—— 幻觉")
    it.validate(pool=pool)
    return it


def group_from_dict(d: Any, *, input_ids: set[int] | None = None) -> GroupHint:
    if not isinstance(d, dict):
        raise ContractError("groups 元素必须是 JSON 对象")
    ids = [_as_id(x) for x in _as_list(d.get("message_ids"), "groups.message_ids")]
    if not ids:
        raise ContractError("groups.message_ids 不可为空")
    if input_ids is not None:
        ghost = set(ids) - input_ids
        if ghost:
            raise ContractError(f"groups.message_ids 含输入集外的 id {sorted(ghost)} —— 幻觉")
    g = GroupHint(message_ids=ids,
                  representative_id=_as_id(d.get("representative_id")),
                  group_confidence=_pick_enum("group_confidence",
                                              d.get("group_confidence"),
                                              GROUP_CONFIDENCE))
    g.validate()
    return g


def _coerce_field(field_name: str, value: Any, pool: PoolView | None) -> Any:
    """`self_critique` 修正值的类型化转换:只接受**可被确定性校验**的取值。"""
    if field_name in ("scope", "polarity", "severity", "event_type"):
        enum = {"scope": SCOPE, "polarity": POLARITY, "severity": SEVERITY,
                "event_type": EVENT_TYPE}[field_name]
        return _pick_enum(field_name, value, enum)
    if field_name == "transmission":
        return [_pick_enum("transmission", c, TRANSMISSION)
                for c in _as_list(value, "transmission")]
    if field_name == "pool_impact":
        return _parse_pool_impact(value, pool)
    if field_name == "entities":
        return [_parse_entity(e) for e in _as_list(value, "entities")]
    raise ContractError(f"字段 {field_name!r} 不可被 critique 修正"
                        f"(可修正:{sorted(MARKABLE_FIELDS)})")


def _val_text(v: Any) -> str:
    return v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str)


# ---------------------------------------------------------------- 单批循环


class BatchAgent:
    """单批的最小自主循环:模型每步看结果自主选动作,直到 `finalize` / 预算尽。

    与 `RepairAgent` 同构,但**没有"轮"的概念**(盘前不需要 resubmit 语义),
    且**没有 give_up**——Agent 不判断"做不动了",做不动就走预算耗尽(异常路径)。
    """

    def __init__(self, *, inp: BatchInput, budget: NewsBudget,
                 next_action: Callable[[str], dict],
                 critique_fn: Callable[[str], str | None] | None = None,
                 pool_lookup: Callable[[str], list[dict]] | None = None,
                 trace: NewsTrace | None = None) -> None:
        self.inp = inp
        self.budget = budget
        self.next_action = next_action
        self.critique_fn = critique_fn
        self.pool_lookup = pool_lookup
        self.trace = trace
        self._input_ids = {m.id for m in inp.messages}
        self._static = prompts.system_prompt() + "\n\n" + prompts.batch_prompt(inp)

        self.items: dict[int, LabelItem] = {}          # 按 id 索引(重分类即覆盖)
        self.groups: list[GroupHint] = []
        self.critique_records: list[dict] = []
        self.step_no = 0
        self.calls_used = 0          # ★ 真实 LLM 调用数(**含被拒的** → 账单诚实)
        self.rejected_calls = 0      # 其中"输出不可用"的那部分(诊断用)
        self.critique_runs = 0
        self.contract_errors = 0
        self.consecutive_failures = 0
        self._observations: list[str] = []
        self._abort = ""

    # ---------- 公共面 ----------
    def run(self) -> BatchResult:
        self.budget.begin_batch()
        self._emit("batch_start", batch_id=self.inp.batch_id,
                   messages=len(self.inp.messages),
                   steps_left=self.budget.steps_left, calls_left=self.budget.calls_left)
        while True:
            if self.budget.steps_left <= 0:
                return self._finish(STOP_STEPS_EXHAUSTED)
            blocked = self.budget.can_call()
            if blocked:
                return self._finish(blocked)
            prompt = self._render()
            action = self.next_action(prompt) or {}
            self.step_no += 1
            self.budget.spend_step()
            self.calls_used += 1                     # 每次决策都是一次真实 LLM 调用
            self._emit("action", batch_id=self.inp.batch_id, step=self.step_no,
                       tool=str(action.get("tool") or "") if isinstance(action, dict) else "",
                       action=action)
            out = self._dispatch(action)
            if out is not None:
                return out
            if self._abort:
                return self._finish(self._abort)

    # ---------- 内部 ----------
    def _emit(self, kind: str, **payload: Any) -> None:
        if self.trace is not None:
            self.trace.event(kind, **payload)

    def _observe(self, name: str, text: str) -> None:
        """工具观察:只活一轮(渲染后即截断)——照搬 `repair.WorkingMemory` 的消费即截断。"""
        self._observations.append(f"[{name}] {text}")

    def _ok(self) -> None:
        self.consecutive_failures = 0

    def _reject(self, msg: str) -> None:
        """拒绝一个**未执行**的动作。

        ⚠️ **不消耗调用预算**——它消耗的是"输出不可用"配额(下面这个计数器)。
        若让它也扣预算,`MAX_CONSECUTIVE_FAILURES` 就会与 `MAX_BATCH_CALLS` 抢跑:
        一批只要先成功做过一次 classify,就只剩 `max_batch_calls-1` 次机会,
        阈值 3 变成**结构上不可达** → 满屏垃圾输出被记成"某批反复深挖"
        (覆盖率账单的归因就错了)。真实成本仍如实计入 `calls_used`。
        """
        self.contract_errors += 1
        self.rejected_calls += 1
        self.consecutive_failures += 1
        self._observe("reject", f"动作被拒绝(未执行):{msg}")
        self._emit("reject", batch_id=self.inp.batch_id, step=self.step_no, msg=msg)
        if self.consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
            self._abort = STOP_OUTPUT_INVALID

    def _spend_extra_call(self) -> None:
        """预算外的额外 LLM 调用(critique):同时扣预算与记账。"""
        if self.budget.spend_call():
            self.calls_used += 1

    def _render(self) -> str:
        parts = [self._static, "", "【已产出标签(本批累积)】"]
        if self.items:
            for it in self.items.values():
                line = (f"- id={it.id} scope={it.scope} polarity={it.polarity} "
                        f"severity={it.severity} type={it.event_type}")
                if it.uncertain_fields:
                    line += f" uncertain={','.join(it.uncertain_fields)}"
                parts.append(line)
        else:
            parts.append("(无 —— 先用 classify 产出标签)")
        parts.append("")
        parts.append(f"【预算】步剩 {self.budget.steps_left} / 调用剩 {self.budget.calls_left}"
                     f"(本批已用 {self.budget.batch_calls}/{self.budget.max_batch_calls})")
        if self._observations:
            parts.append("")
            parts.extend(self._observations)
            self._observations = []                  # 消费即截断
        return "\n".join(parts)

    def _dispatch(self, action: Any) -> BatchResult | None:
        if not isinstance(action, dict):
            self._reject(f"动作必须是 JSON 对象,收到 {type(action).__name__}")
            return None
        tool = str(action.get("tool") or "")
        if tool not in TOOL_NAMES:
            self._reject(f"动作 {tool!r} 不在封闭动作集 {list(TOOL_NAMES)}")
            return None
        args = action.get("args") or {}
        if not isinstance(args, dict):
            self._reject("args 必须是 JSON 对象")
            return None
        try:
            out = getattr(self, f"_act_{tool}")(args)
        except ContractError as exc:
            self._reject(str(exc))
            return None
        if tool not in FREE_TOOLS:                   # 已执行的动作 → 扣调用预算
            self.budget.spend_call()
        return out

    # ---- 动作实现(读 / 写 / 终局)----
    def _act_classify(self, args: dict) -> BatchResult | None:
        raw_items = args.get("items")
        if not isinstance(raw_items, list) or not raw_items:
            raise ContractError("classify 需要非空 items 数组")
        # **逐条**校验与接纳 —— 单条非法**只丢该条**,其余照常落库。
        # 实测依据:模型给 "焦煤、焦炭、纯碱期货" 标了自造的 entity.type='commodity',
        # 初稿的"整动作原子"把同一次调用里 3 条**合法**标签一起废掉,
        # 模型只好逐条重发 → 4 次调用白花 → 该批 output_invalid(覆盖 3/5)。
        # 逐条接纳后,非法条目的原因**精确回给模型**(它只需重发那一条)。
        accepted: list[LabelItem] = []
        failures: list[str] = []
        for r in raw_items:
            try:
                accepted.append(label_from_dict(r, pool=self.inp.pool,
                                                input_ids=self._input_ids))
            except ContractError as exc:
                mid = r.get("id") if isinstance(r, dict) else None
                failures.append(f"id={mid}: {exc}")
        groups: list[GroupHint] = []
        for g in _as_list(args.get("groups"), "groups"):
            try:
                groups.append(group_from_dict(g, input_ids=self._input_ids))
            except ContractError as exc:
                failures.append(f"分组: {exc}")
        if not accepted and failures:
            # 一条都没接纳 → 计一次"输出不可用"(连续多次即中止该批)
            raise ContractError("items 全部被拒绝 —— " + " | ".join(failures))
        for it in accepted:
            self.items[it.id] = it                   # 同一 id 重分类 → 覆盖
        seen = {tuple(sorted(g.message_ids)) for g in self.groups}
        for g in groups:
            key = tuple(sorted(g.message_ids))
            if key not in seen:
                self.groups.append(g)
                seen.add(key)
        self._ok()
        msg = f"已记录 {len(accepted)} 条标签" + (f",{len(groups)} 个事件分组" if groups else "")
        if failures:
            msg += (f";有 {len(failures)} 条被拒(需重发,别丢掉这些 id):"
                    + " | ".join(failures))
        self._observe("classify", msg)
        self._emit("classify", batch_id=self.inp.batch_id, step=self.step_no,
                   ids=[it.id for it in accepted], rejected=len(failures))
        return None

    def _act_lookup_pool(self, args: dict) -> BatchResult | None:
        q = str(args.get("query") or "").strip()
        if not q:
            raise ContractError("lookup_pool 需要 query")
        rows = (self.pool_lookup(q) if self.pool_lookup
                else lookup_pool_view(self.inp.pool, q))
        self._ok()
        self._observe("lookup_pool",
                      json.dumps(rows, ensure_ascii=False) if rows else f"池内无匹配「{q}」")
        return None

    def _act_self_critique(self, args: dict) -> BatchResult | None:
        raw_ids = args.get("message_ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            raise ContractError("self_critique 需要非空 message_ids 数组")
        mids = [_as_id(x) for x in raw_ids]
        unknown = [m for m in mids if m not in self.items]
        if unknown:
            raise ContractError(f"self_critique 指向尚未产出标签的 id {unknown} —— 先 classify")
        if not self.critique_fn:
            self._ok()
            self._observe("self_critique", "本档未启用 critique,未执行")
            return None
        blocked = self.budget.can_call()
        if blocked:
            self._ok()
            self._observe("self_critique", f"调用预算已用尽({blocked}),未执行")
            return None
        picked = set(mids)
        prompt = prompts.critique_prompt([m for m in self.inp.messages if m.id in picked],
                                         [self.items[m] for m in mids])
        text = self.critique_fn(prompt)
        self._spend_extra_call()
        self.critique_runs += 1
        verdicts = [v for v in ((parse_action_json(text) or {}).get("verdicts") or [])
                    if isinstance(v, dict)]
        applied = self._apply_verdicts(verdicts)
        self._ok()
        self._emit("critique", batch_id=self.inp.batch_id, step=self.step_no,
                   message_ids=mids, verdicts=len(verdicts), applied=len(applied))
        self._observe("self_critique",
                      f"抽查 {len(mids)} 条 → 修正 {len(applied)} 条" if applied
                      else f"抽查 {len(mids)} 条 → 未发现问题")
        return None

    def _apply_verdicts(self, verdicts: list[dict]) -> list[dict]:
        """逐条应用修正。**单条非法只丢该条**(保留原值),不影响其余 —— 
        与 `classify` 的"整动作原子"不同:这里的每条修正是独立的,旧值仍在。"""
        applied: list[dict] = []
        for v in verdicts:
            try:
                mid = _as_id(v.get("id"))
                field_name = str(v.get("field") or "")
                it = self.items.get(mid)
                if it is None:
                    raise ContractError(f"id={mid} 不在本批已产出标签内")
                before = getattr(it, field_name, None)
                after = _coerce_field(field_name, v.get("after"), self.inp.pool)
                if after == before:
                    continue                         # 无变化不记账(修正率的分母才干净)
                setattr(it, field_name, after)
                applied.append({"message_id": mid, "field": field_name,
                                "before_val": _val_text(before), "after_val": _val_text(after),
                                "reason": str(v.get("reason") or "")})
            except ContractError as exc:
                self._observe("critique", f"该条修正被丢弃:{exc}")
        self.critique_records.extend(applied)
        return applied

    def _act_mark_uncertain(self, args: dict) -> BatchResult | None:
        mid = _as_id(args.get("id"))
        fields = args.get("fields")
        if not isinstance(fields, list) or not fields:
            raise ContractError("mark_uncertain 需要非空 fields 数组")
        it = self.items.get(mid)
        if it is None:
            raise ContractError(f"mark_uncertain 指向的 id={mid} 尚未产出标签 —— 先 classify")
        bad = [str(f) for f in fields if str(f) not in MARKABLE_FIELDS]
        if bad:
            raise ContractError(f"未知字段 {bad};可标记字段:{sorted(MARKABLE_FIELDS)}")
        it.uncertain_fields = sorted(set(it.uncertain_fields) | {str(f) for f in fields})
        self._ok()
        self._observe("mark_uncertain", f"id={mid} 已标记存疑字段 {sorted(set(map(str, fields)))}")
        return None

    def _act_finalize(self, args: dict) -> BatchResult | None:
        # ★ 覆盖率凭据:**不带 processed_ids 的 finalize 必须报错**,不能退化成自我报告
        if "processed_ids" not in args:
            raise ContractError(
                "finalize 必须显式给出 processed_ids —— 它是覆盖率的唯一凭据;"
                "说「做完了」不算数,列出处理过的 id 才算(§4.3)")
        raw_ids = args.get("processed_ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            raise ContractError(
                "finalize.processed_ids 必须是非空数组(空列表等于宣称本批零产出)")
        declared = {_as_id(x) for x in raw_ids}
        ghost = declared - self._input_ids
        if ghost:
            raise ContractError(f"processed_ids 含输入集外的 id {sorted(ghost)} —— 幻觉")
        labeled = set(self.items)
        if declared != labeled:
            missing = sorted(labeled - declared)
            extra = sorted(declared - labeled)
            raise ContractError(
                f"processed_ids 必须与已产出标签的 id 集合完全一致"
                f"(声明 {len(declared)} 条 / 已产出 {len(labeled)} 条)"
                + (f";已产出但未声明:{missing}" if missing else "")
                + (f";声明但无标签:{extra}" if extra else "")
                + ";若某条消息没有事件,也应给出 neutral/other 标签")
        return self._finish(STOP_FINALIZED, declared)

    def _finish(self, stop_reason: str, processed: set[int] | None = None) -> BatchResult:
        """收口。**非 finalized 一律 degraded** —— 停法本身就是降级信号(§2.8)。

        预算耗尽时 `processed_ids` 取**实际已产出标签的 id**(不是空集):
        它可被确定性比对,是诚实记录,不是声明。
        """
        res = BatchResult(
            batch_id=self.inp.batch_id,
            processed_ids=sorted(processed if processed is not None else self.items),
            items=list(self.items.values()),
            groups=list(self.groups),
            steps_used=self.step_no,
            calls_used=self.calls_used,
            degraded=stop_reason != STOP_FINALIZED,
            stop_reason=stop_reason,
            input_ids=sorted(self._input_ids))
        res.validate(input_ids=self._input_ids, pool=self.inp.pool)
        self._emit("batch_end", batch_id=self.inp.batch_id, stop_reason=stop_reason,
                   steps=self.step_no, calls=self.calls_used,
                   items=len(res.items), processed=len(res.processed_ids))
        return res


# ---------------------------------------------------------------- 批切分与 run


def lookup_pool_view(pool: PoolView, query: str, limit: int = 20) -> list[dict]:
    """确定性池查询(零 LLM):按代码/名称子串匹配行业与标的。

    零 LLM 是关键——`lookup_pool` 只读不判,不消耗调用预算。
    """
    q = (query or "").strip()
    if not q:
        return []
    out: list[dict] = []
    for ind in pool.industries:
        if q in str(ind.get("code", "")) or q in str(ind.get("name", "")):
            out.append({"kind": "industry", "code": ind.get("code"), "name": ind.get("name")})
    for s in pool.symbols:
        if q in str(s.get("symbol", "")) or q in str(s.get("name", "")):
            out.append({"kind": "symbol", "symbol": s.get("symbol"), "name": s.get("name"),
                        "sectors": s.get("sectors") or []})
    return out[:limit]


def to_messages(raw: list[dict]) -> tuple[list[Msg], int]:
    """`collect_window` 的 raw → `Msg`。

    ⚠️ **id 缺失的条目跳过并计数**:没有 id 就没有覆盖率凭据(§4.3 第 1 步),
    不能拿它冒充输入集成员——那会让覆盖率虚高。
    """
    msgs: list[Msg] = []
    skipped = 0
    for it in raw:
        mid = it.get("id")
        if not isinstance(mid, int) or isinstance(mid, bool) or mid <= 0:
            skipped += 1
            continue
        msgs.append(Msg(id=mid, time=str(it.get("time") or ""),
                        source=str(it.get("source") or ""),
                        text=str(it.get("text") or "")))
    return msgs, skipped


def split_batches(messages: list[Msg], batch_size: int = BATCH_SIZE) -> list[list[Msg]]:
    """按**时间倒序**切批:批 1 = 最新的一批。

    处理顺序按时间倒序(目标形态 §4.3):一旦未覆盖,丢掉的是**最旧**的消息,
    而不是最贴近开盘的。
    """
    if not messages:
        return []
    ordered = sorted(messages, key=lambda m: (m.time, m.id), reverse=True)
    size = max(1, int(batch_size))
    return [ordered[i:i + size] for i in range(0, len(ordered), size)]


def _new_run_id(now: datetime) -> str:
    """`YYYYMMDD-HHMM-xxxx`。后缀避免同一分钟内两次 run 撞 `news_run` 主键。"""
    return f"{now:%Y%m%d-%H%M}-{secrets.token_hex(2)}"


@dataclass
class AgentRun:
    """一次 run 的产出:逐批结果 + 运行账单(供 `news_run` 落库)。"""
    run_id: str
    batches: list[BatchResult]
    report: dict
    trace_path: str = ""

    def processed_ids(self) -> set[int]:
        return {i for b in self.batches for i in b.processed_ids}

    def items(self) -> list[LabelItem]:
        return [it for b in self.batches for it in b.items]


def default_chat_fn(cfg=None, *, max_tokens: int = MAX_TOKENS_DECISION,
                    temperature: float = TEMPERATURE_DECISION
                    ) -> Callable[[list[dict]], str | None]:
    """把 `llm.chat` 包成 `(messages) -> text|None` 端口(**多 provider 降级原样复用**)。

    ★ **`news.agent.thinking`**(可选)一路透传给 `llm.chat(thinking=...)` ——
    L1 是"全量、受约束、不能思考"的一层(实测思考会多花 ~13× 延迟,
    且开关思考会改掉约 20% 的标签),所以它**必须能显式声明不要思考**。

    ⚠️ 留 `None` 是刻意的:**不声明 = 不干预**,而不是"默认关"。
    因为"关"会改标签 —— 那是需要实测背书的决定,不该由默认值悄悄做掉。
    """
    from ..llm import chat as _chat

    thinking = agent_cfg(cfg).get("thinking")

    def _fn(messages: list[dict]) -> str | None:
        return _chat(messages, cfg=cfg, temperature=temperature,
                     max_tokens=max_tokens, timeout=150, thinking=thinking)
    return _fn


def make_llm_action_fn(chat_fn: Callable[[list[dict]], str | None]) -> Callable[[str], dict]:
    """把 chat 端口包成 `next_action(提示词) -> 单个 JSON 动作`。

    不可达 / 解析失败 → 返回 `{}`(空动作)。循环层把它计成一次"输出不可用",
    连续 `MAX_CONSECUTIVE_FAILURES` 次即中止该批(`STOP_OUTPUT_INVALID`)。
    """
    def act(prompt: str) -> dict:
        text = chat_fn([{"role": "user", "content": prompt}]) or ""
        return parse_action_json(text) or {}
    return act


def save_critique_records(conn, run_id: str, records: list[dict]) -> int:
    """落 `news_critique`。**Agent 跑 critique 时即写入**(§六 P1);
    `verdict`(修正对错)由 P4b 的 `backfill_critique_verdict()` 回填。

    只记**真正改变了取值**的修正(无变化不进表),这样修正率的分母才干净。
    """
    if not records:
        return 0
    for r in records:
        conn.execute(
            "INSERT INTO news_critique(run_id, message_id, field, before_val, after_val) "
            "VALUES (?,?,?,?,?)",
            (run_id, r["message_id"], r["field"], r["before_val"], r["after_val"]))
    conn.commit()
    return len(records)


def run_agent(raw: list[dict], pool: PoolView, *, run_id: str | None = None,
              cfg=None, chat_fn: Callable[[list[dict]], str | None] | None = None,
              next_action: Callable[[str], dict] | None = None,
              critique_fn: Callable[[str], str | None] | None = None,
              pool_lookup: Callable[[str], list[dict]] | None = None,
              trace: NewsTrace | None = None, budget: NewsBudget | None = None,
              batch_size: int | None = None, cross_ref: dict | None = None,
              conn=None, reuse: dict[int, LabelItem] | None = None,
              on_wave: Callable[[list[BatchResult]], None] | None = None,
              stop_after_invalid_batches: int = MAX_CONSECUTIVE_INVALID_BATCHES) -> AgentRun:
    """跑一轮:切批 → 逐批自主循环 → 汇总账单。

    返回 `AgentRun`(`.batches` 即 §一 调用链里的 `batch_results[]`,`.report` 是运行账单)。

    - **批 1 = 最新的 25 条**(时间倒序处理);
    - `next_action` / `critique_fn` / `chat_fn` 均可注入 → 离线可测、与模型解耦;
    - `conn` 给出时,critique 记录**当场落 `news_critique`**(§六 P1);
      `news_label` / `news_run` 的落库在 P3(需要 Workflow 归一化后的 `actor_id`);
    - **`reuse`**:`{message_id: LabelItem}` —— 已标注(且未降级)的标签,本轮**直接复用**。
      整批命中 → 该批**零 LLM**;部分命中 → 只把剩下的送模型,跑完并回结果。
      实测动机:同一窗口重跑会把 1346 条**重新理解一遍**(54 批 × 73.8s = 141 min),
      周一早上再跑**还是** 141 min,重复 90%+。复用的标签仍计入覆盖率
      (它们确实"处理过"),故覆盖率不会因复用而虚高。
    - **`on_wave`**:每波跑完后,把这一波**已完成的批**交给它(在**主线程**调用,
      可安全使用 `conn`)。这是「**中断不丢已完成部分**」的接线点 —— 实测 4 次 run
      (含一次 54/54 跑满 141 min 的)在**全库 0 行落库**,因为此前持久化只在
      整轮结束后做一次,进程一没就全丢。回调抛异常不阻断本轮(只记 warning)。
    """
    t0 = datetime.now()
    run_id = run_id or _new_run_id(t0)
    a = agent_cfg(cfg)
    size = int(batch_size or a.get("batch_size", BATCH_SIZE) or BATCH_SIZE)
    msgs, skipped_no_id = to_messages(raw)
    batches = split_batches(msgs, size)
    budget = budget or budget_from_config(cfg, len(batches), size)
    chat = chat_fn or default_chat_fn(
        cfg, max_tokens=int(a.get("max_tokens", MAX_TOKENS_DECISION)),
        temperature=float(a.get("temperature", TEMPERATURE_DECISION)))
    action_fn = next_action or make_llm_action_fn(chat)
    critique = critique_fn or (lambda prompt: chat([{"role": "user", "content": prompt}]))
    # 复用表按**消息 id** 索引(不是批号):同一条消息无论落到哪一批都能命中。
    # 只保留真正会进本轮的 id(collect 的 id 稳定,但调用方可能给多了)。
    reuse: dict[int, LabelItem] = {
        int(k): v for k, v in (reuse or {}).items()
        if isinstance(v, LabelItem) and int(k) in {m.id for m in msgs}}

    if trace is not None:
        trace.start(run_id=run_id, input_count=len(msgs), skipped_no_id=skipped_no_id,
                    batches_total=len(batches), batch_size=size,
                    max_steps=budget.max_steps, max_calls=budget.max_calls,
                    max_batch_calls=budget.max_batch_calls)

    results: list[BatchResult] = []
    stop_reasons: dict[str, str] = {}
    critique_runs = 0
    critique_fixes = 0
    rejected_calls = 0
    consecutive_invalid = 0
    reused_count = 0        # 复用了几条标签(省掉的 LLM 理解量)
    reused_batches = 0      # 其中**整批零 LLM**的批次

    # ★ **批次并发**(默认 1 = 与旧行为逐位一致)。
    #
    # 为什么可以并发:批次之间**没有任何共享可写状态** ——
    #   - 每批 25 条消息互不重叠(`split_batches` 已切好);
    #   - 每批的单批预算走 `budget` 的**线程私有**计数(见 `NewsBudget.batch_calls`);
    #   - 每批的 items/groups/critique_records 都在自己的 `BatchAgent` 实例上。
    # 共享的只有三样,都已处理:
    #   - `budget` 的总量线 → `NewsBudget._lock` 保护;
    #   - `trace` 的追加写 → `NewsTrace._lock` 保护;
    #   - **sqlite 连接 → 一律留在主线程**(worker 只做 LLM,不碰 `conn`)。
    #
    # 为什么默认 1:并发会改变**批间时序**,而离线注入的 `next_action`
    # 往往是有状态的脚本(tests 里的 `Script` / `auto_driver`),并发会让多批
    # 交错取用同一份脚本 → 测试不确定。故并发**必须显式开启**。
    concurrency = max(1, int(a.get("batch_concurrency", 1) or 1))

    def _merge_reused(res: BatchResult, chunk: list, known: list[LabelItem]) -> BatchResult:
        """把**复用**的标签并回本批结果(见 `reuse` 参数说明)。"""
        if not known:
            return res
        res.items = list(known) + list(res.items)
        res.processed_ids = sorted(set(res.processed_ids) | {it.id for it in known})
        # ⚠️ 必须恢复成**整批原始切片**:`missing_ids()` 拿 `input_ids` 比,
        # 若只放"新送模型的那几条",复用的那些会被判成没处理 → 假阳性 + 覆盖率归因错。
        res.input_ids = sorted(m.id for m in chunk)
        return res

    def _run_one(idx: int, chunk: list) -> tuple[int, str, BatchResult, int, int, list]:
        """跑**一批**(纯 LLM 工作,**不碰 `conn`**)。返回值由主线程按 idx 归位。"""
        bid = f"b{idx:02d}"
        known = [reuse[m.id] for m in chunk if m.id in reuse]
        todo = [m for m in chunk if m.id not in reuse]
        if not todo:
            # ★ **整批复用:零 LLM**。这是把"重复 90%+"直接消掉的地方 ——
            # 复用的标签**已经过契约校验**(上一轮就是按同一份契约落库的),
            # 且这里如实把 `processed_ids` 记成整批 → 覆盖率照常算 100%。
            return (idx, bid,
                    BatchResult(batch_id=bid, processed_ids=sorted(m.id for m in chunk),
                                items=list(known), stop_reason=STOP_FINALIZED,
                                input_ids=sorted(m.id for m in chunk)),
                    0, 0, [])
        inp = BatchInput(run_id=run_id, batch_id=bid, messages=todo, pool=pool,
                         budget=budget.view(), cross_ref=cross_ref or {})
        agent = BatchAgent(inp=inp, budget=budget, next_action=action_fn,
                           critique_fn=critique, pool_lookup=pool_lookup, trace=trace)
        res = agent.run()
        return (idx, bid, _merge_reused(res, chunk, known), agent.critique_runs,
                agent.rejected_calls, agent.critique_records)

    def _absorb(idx: int, bid: str, res: BatchResult, c_runs: int,
                rejected: int, c_records: list) -> None:
        """把一批的结果并进总账(**只在主线程调用** → `results` 天然按批次序)。"""
        nonlocal critique_runs, critique_fixes, rejected_calls, consecutive_invalid
        nonlocal reused_count, reused_batches
        reused_count += sum(1 for it in res.items if it.id in reuse)
        if res.calls_used == 0 and res.processed_ids:
            reused_batches += 1
        results.append(res)
        stop_reasons[bid] = res.stop_reason
        critique_runs += c_runs
        critique_fixes += len(c_records)
        rejected_calls += rejected
        consecutive_invalid = (consecutive_invalid + 1
                               if res.stop_reason == STOP_OUTPUT_INVALID else 0)
        if conn is not None and c_records:
            save_critique_records(conn, run_id, c_records)

    def _skip(idx: int, chunk: list) -> None:
        """LLM 不可达:如实记为未处理,不把预算烧光(也没有 critique 记录)。"""
        bid = f"b{idx:02d}"
        _absorb(idx, bid,
                BatchResult(batch_id=bid, processed_ids=[], degraded=True,
                            stop_reason=STOP_SKIPPED,
                            input_ids=sorted(m.id for m in chunk)),
                0, 0, [])

    # ★ **按波落库**:已交出去的批不再重复交(`reported` 游标)。
    # 放在 `finally` 里刷最后一段 —— 异常/中断时已完成的部分**照样保住**,
    # 这正是「跑满 141 min 却 0 行落库」要防的场景。
    reported = 0

    def _flush() -> None:
        """把**尚未落库**的已完成批次交给 `on_wave`(仅主线程调用)。"""
        nonlocal reported
        if on_wave is None or reported >= len(results):
            return
        todo = results[reported:]
        reported = len(results)
        try:
            on_wave(list(todo))
        except Exception:                            # noqa: BLE001
            # 落库失败**不该毁掉整轮盘前**:标签已在内存里,终局还会再写一次。
            # 但绝不能静默 —— 否则又回到「丢了都不知道」的状态。
            logger.warning("按波落库失败(%d 批),终局会重试", len(todo),
                           exc_info=True)

    pool_ex = (ThreadPoolExecutor(max_workers=concurrency,
                                  thread_name_prefix="news-batch")
               if concurrency > 1 else None)
    try:
        # **按波推进**:一波最多 `concurrency` 批。熔断(连续无效批次)在**波边界**
        # 判定 —— 波内已启动的批次不中断(至多多跑 `concurrency-1` 批)。
        # 串行时(concurrency=1)每波一批,判定粒度与旧实现**完全相同**。
        nxt = 1
        while nxt <= len(batches):
            if consecutive_invalid >= stop_after_invalid_batches:
                while nxt <= len(batches):
                    # ⚠️ **熔断不该殃及"零 LLM"的批次**:熔断的目的是停止烧调用,
                    # 而整批已复用的批次根本不烧调用。若无条件 `_skip`,会把
                    # **已经标注好的消息**记成 `skipped`+降级 → 覆盖率假性下跌,
                    # 且下一轮还得重跑(复用白做)。故整批复用的仍走 `_run_one`。
                    chunk = batches[nxt - 1]
                    if all(m.id in reuse for m in chunk):
                        _absorb(*_run_one(nxt, chunk))
                    else:
                        _skip(nxt, chunk)
                    nxt += 1
                break
            wave = [(i, batches[i - 1])
                    for i in range(nxt, min(nxt + concurrency, len(batches) + 1))]
            nxt += len(wave)
            if pool_ex is None:
                for i, chunk in wave:
                    _absorb(*_run_one(i, chunk))
            else:
                # `map` 按入参顺序产出 → `results` 与 `batches` 同序
                # (账单/工作流/`normalize_batch` 都依赖这个顺序)。
                for got in pool_ex.map(lambda ic: _run_one(*ic), wave):
                    _absorb(*got)
            _flush()                     # ★ 一波一落库
    finally:
        # 熔断排空的批、以及异常/中断前跑完的批,都在这里补交。
        _flush()
        if pool_ex is not None:
            pool_ex.shutdown(wait=True)

    processed = {i for r in results for i in r.processed_ids}
    t1 = datetime.now()
    report = {
        "run_id": run_id,
        "started_at": t0.isoformat(timespec="seconds"),
        "finished_at": t1.isoformat(timespec="seconds"),
        "raw_count": len(raw),
        "input_count": len(msgs),
        "skipped_no_id": skipped_no_id,
        "batches_total": len(batches),
        "batches_finalized": sum(1 for r in results
                                 if r.stop_reason == STOP_FINALIZED),
        "steps_used": budget.max_steps - budget.steps_left,
        "max_steps_hit": budget.steps_left <= 0,
        # 调用账单:报**真实** LLM 调用数(含被拒的),与 calls_by_batch 同口径可对账;
        # 预算消耗单独报,便于判断"预算是否太紧"。
        "calls_total": sum(r.calls_used for r in results),
        "budget_calls_spent": budget.max_calls - budget.calls_left,
        "calls_by_batch": {r.batch_id: r.calls_used for r in results},
        "rejected_calls": rejected_calls,
        # ★ 增量复用读数:本轮省掉了多少"重新理解"。此前**完全不可见** ——
        # 于是"周五跑 3 小时、周一再跑还是 3 小时"这件事在账单上没有任何痕迹。
        "reused_count": reused_count,
        "reused_batches": reused_batches,
        "critique_runs": critique_runs,
        "critique_fixes": critique_fixes,
        "processed_count": len(processed),
        "stop_reasons": stop_reasons,
        "degraded": any(r.degraded for r in results),
    }
    if trace is not None:
        trace.event("run_end", **{k: v for k, v in report.items() if k != "stop_reasons"})
    logger.info("Agent run %s:%d 条 / %d 批,调用 %d 次,覆盖 %d 条,降级=%s",
                run_id, len(msgs), len(batches), report["calls_total"],
                report["processed_count"], report["degraded"])
    _log_provider_bill()
    return AgentRun(run_id=run_id, batches=results, report=report,
                    trace_path=str(trace.path) if trace is not None else "")


def _log_provider_bill() -> None:
    """把 `llm.provider_health()` 记成一行 run 账单。**绝不抛异常**。

    为什么必须打:实测一次 run 的**底层 HTTP 尝试数**(233)几乎是 `calls_total`(112)的**两倍**,
    而 `calls_total` 只数"成功的动作",看不见白耗。
    「52% 的 LLM 时间花在已知会失败的 provider 上」这件事此前**在日志里没有任何痕迹** ——
    这正是它长期没被发现的原因。

    `provider_health()` 是**进程级**计数(不随 run 重置),所以这行读数是**累计值**;
    要看单轮增量,用两次日志相减,或下一步把它落进 `news_run`(报告 §4①-C)。
    """
    try:
        from ..llm import provider_health

        rows = [r for r in provider_health() if r["key"].startswith("m:")]
        if not rows:
            return
        total = sum(r["seconds"] for r in rows) or 1.0
        waste = sum(r["seconds"] for r in rows if r["ok"] == 0)
        logger.info("LLM provider 账单(进程累计):%s | 无产出占比 %.1f%%",
                    " ".join(f"{r['key'][2:]}={r['ok']}/{r['attempts']}"
                             f"({r['seconds']:.0f}s)" for r in rows),
                    100.0 * waste / total)
    except Exception as exc:                             # noqa: BLE001
        logger.debug("provider 账单打印失败(不影响本轮): %s", exc)
