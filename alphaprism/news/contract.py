# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""P0 契约层:Agent 与 Workflow 之间的唯一接口定义。

**这一层的纪律(实施方案 §2.1)**:Agent 只做理解,不做决定;Workflow 只做决定,不做理解。
本模块是两者的**共享词汇表**,不含任何 LLM 调用、不含任何判定逻辑。

三条接口纪律(§2.3):
  1. `event_key` **不在 Agent 输出里** —— 由 Workflow 从 (actor_id, direction, event_type) 派生;
  2. `actor_id` **不在 Agent 输出里** —— Agent 只给 canonical,归一化在 Workflow;
  3. `processed_ids` 是**声明**,不是报告 —— 它可被确定性比对(§4.3 覆盖率)。

**封闭枚举的 `other` 有无是契约的一部分,不是实现细节**(目标形态 §2.1):
  - 逻辑完备(空间已分完):`scope`/`polarity`/`severity`/`entity_role` → 加 `other` 是**逻辑错误**;
  - 经验枚举(现实必漏):`transmission`/`entity_type`/`event_type` → 不加 `other` 是**设计缺陷**。

依赖:仅标准库(实施方案 §2.1 明确"不引入 pydantic")。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# ---------------------------------------------------------------- 封闭枚举

# 逻辑完备 → 无 other
SCOPE = frozenset({"macro_policy", "industry", "company"})
POLARITY = frozenset({"bullish", "bearish", "neutral"})
SEVERITY = frozenset({"high", "medium", "low"})
ENTITY_ROLE = frozenset({"actor", "target", "affected"})

# 经验枚举 → 必须有 other
TRANSMISSION = frozenset({
    "liquidity", "risk_appetite", "supply_chain", "sentiment",
    "fx", "policy", "commodity",          # 7 类
    "other",                              # 逃生口
})
ENTITY_TYPE = frozenset({
    "country", "central_bank", "government_agency", "regulator",
    "international_org", "index", "indicator", "industry",
    "company", "person",                  # 10 类
    "other",                              # 逃生口
})
EVENT_TYPE = frozenset({
    # 政策类 5
    "monetary_policy", "fiscal_policy", "regulatory_action", "sanction", "tariff",
    # 公司类 6
    "corporate_earnings", "mna", "product_launch",
    "contract_order", "equity_change", "rating_change",
    # 外部类 3
    "geopolitics", "data_release", "price_echo",
    # 兜底 1
    "other",
})

#: 需要 `other` 逃生口的枚举(经验枚举)——校验器据此判断该不该有 `other`
EMPIRICAL_ENUMS = {"transmission": TRANSMISSION, "entity_type": ENTITY_TYPE,
                   "event_type": EVENT_TYPE}
#: 逻辑完备的枚举——出现 `other` 即为错误
COMPLETE_ENUMS = {"scope": SCOPE, "polarity": POLARITY, "severity": SEVERITY,
                  "entity_role": ENTITY_ROLE}

#: 倾向 → 事件键方向。**派生,不由 Agent 输出**(接口纪律 1)
DIRECTION_OF = {"bullish": "up", "bearish": "down", "neutral": "flat"}

#: 分组置信度(§2.2 GroupHint)。Agent 判断,Workflow 据此决定是否标待仲裁
GROUP_CONFIDENCE = frozenset({"high", "medium", "low"})

#: 覆盖率下限。**v1 占位值**,待 P4b 后账单校准(目标形态 §十 #7)。
#: 低于此值意味着过半消息未分析,"没发现利空"完全不可信 → 宁可灰灯。
COVERAGE_FLOOR = 0.5

#: 事件键的字段顺序(仅用于展示与日志;唯一性约束落在显式三元组上)
EVENT_KEY_FIELDS = ("actor_id", "direction", "event_type")

#: 批次停止原因 —— §4.3 五个未覆盖入口的机器可读形式。
#: **`finalized` 是唯一的正常停法**(目标达成);其余都是异常路径,
#: 由 Workflow 的覆盖率检查折算成"未覆盖原因"(§2.8)。
#: ⚠️ 目标达成**假阳性**没有独立常量:它由覆盖率比对暴露
#: (finalized 但 processed_ids ⊊ 输入集),不是 Agent 自述的状态。
STOP_FINALIZED = "finalized"                  # 目标达成(最理想)
STOP_STEPS_EXHAUSTED = "steps_exhausted"      # 步数熔断(异常:参数失配的信号)
STOP_BATCH_CALLS = "batch_calls_exhausted"    # 单批调用上限耗尽
STOP_CALLS_TOTAL = "calls_exhausted"          # 全批次总调用上限耗尽
STOP_OUTPUT_INVALID = "output_invalid"        # 输出解析/契约校验连续失败
STOP_SKIPPED = "skipped"                      # 未处理(前序批次失败后提前终止)
STOP_REASONS = frozenset({
    STOP_FINALIZED, STOP_STEPS_EXHAUSTED, STOP_BATCH_CALLS,
    STOP_CALLS_TOTAL, STOP_OUTPUT_INVALID, STOP_SKIPPED,
})


# ---------------------------------------------------------------- 异常


class ContractError(ValueError):
    """契约违规。**必须抛出,不得静默降级**——静默会让脏数据流进灯与账单。"""


# ---------------------------------------------------------------- 实体


@dataclass
class Entity:
    """消息中提到的实体。

    `name` 与 `canonical` 的分工(§2.2 actor 归一化):
      - `name`      : 原文写法("美国国务院")——审计留痕;
      - `canonical` : Agent 认为的标准名——**Workflow 归一化的输入**,不是结果。
    `actor_id` 不在此处:归一化在 Workflow(接口纪律 2)。
    """
    name: str
    canonical: str
    type: str
    role: str

    def validate(self) -> None:
        if not self.name or not self.name.strip():
            raise ContractError("Entity.name 不可为空(原文写法是审计凭据)")
        if self.type not in ENTITY_TYPE:
            raise ContractError(
                f"Entity.type={self.type!r} 不在封闭枚举内(∈ {sorted(ENTITY_TYPE)})")
        if self.role not in ENTITY_ROLE:
            raise ContractError(
                f"Entity.role={self.role!r} 不在封闭枚举内(∈ {sorted(ENTITY_ROLE)})")


@dataclass
class PoolImpact:
    """波及自选池——**对池封闭**(§2.1)。

    只能从给定清单里选,不自由书写。故这里的 id 必须在 `PoolView` 内出现过,
    校验由 `LabelItem.validate(pool=...)` 完成(需要池视图才能判)。
    """
    industries: list[str] = field(default_factory=list)   # ⊆ PoolView.industries[].code
    symbols: list[str] = field(default_factory=list)      # ⊆ PoolView.symbols[].symbol

    def is_empty(self) -> bool:
        return not self.industries and not self.symbols


# ---------------------------------------------------------------- 输入契约


@dataclass(frozen=True)
class Msg:
    """喂给 Agent 的单条消息。

    `id` 是**覆盖率检查的锚**(§4.3 第 1 步)。没有它,覆盖率无法确定性比对。
    """
    id: int
    time: str          # "2026-09-08T02:30"
    source: str        # "sina" | "em"
    text: str


@dataclass(frozen=True)
class PoolView:
    """自选池视图——**对池封闭的唯一来源**。

    Agent 只能从这个清单里选 `PoolImpact`,不能自己造代码。
    """
    industries: list[dict] = field(default_factory=list)  # [{"code","name"}]
    symbols: list[dict] = field(default_factory=list)     # [{"symbol","name","sectors"}]

    def industry_codes(self) -> set[str]:
        return {str(i.get("code")) for i in self.industries}

    def symbol_codes(self) -> set[str]:
        return {str(s.get("symbol")) for s in self.symbols}


@dataclass(frozen=True)
class BudgetView:
    """剩余预算——Agent 据此**自行决策**(§2.3)。Workflow 只报数,不指挥。"""
    steps_left: int
    calls_left: int
    max_steps: int
    max_calls: int


@dataclass(frozen=True)
class BatchInput:
    """Workflow → Agent 的单批输入。"""
    run_id: str
    batch_id: str
    messages: list[Msg]                     # 20–30 条,时间倒序
    pool: PoolView
    budget: BudgetView
    cross_ref: dict = field(default_factory=dict)   # 板块最近交易日涨跌


# ---------------------------------------------------------------- 输出契约


@dataclass
class LabelItem:
    """Agent 对**一条消息**的理解结果。

    ⚠️ **不含 `confidence`**(§2.1 明确删除,依据 A.3);
    ⚠️ **不含 `event_key`/`actor_id`**(接口纪律 1、2,由 Workflow 派生)。

    ★ **两级理解的字段分工(2026-09-27,L1/L2 拆分)**:

    | 字段 | 层 | 为什么 |
    |---|---|---|
    | `scope`/`polarity`/`severity`/`event_type`/`transmission` | **L1** | 准入表 + 事件键 + 分层统计都要 |
    | **`actor`**(单个字符串) | **L1** | 事件键的**主语** → 跨批合并、按事件计数(A.10.1) |
    | `pool_impact` | **L1** | §3.3 第 2/3 行准入的唯一依据 |
    | `uncertain_fields` | **L1** | 便宜,且是自洽性/存疑标注的载体 |
    | `entities`(完整 4 字段) | **L2** | 只有看板的 `entity_type` 维度与自洽性检查①③用 |
    | `event_label`/`reasoning`/`secondary_events` | **L2** | **仅展示** |

    **为什么 `actor` 是单字符串而 `entities` 下沉**:实测 `entities`
    占单条输出 **54.4%**(平均 118 字符),而其中 **61.6% 是 `role=actor`**;
    事件键 `(actor_id, direction, event_type)` **只需要 actor**,
    `type` 在 Workflow 侧本来就由**别名表**给(`normalize.py`)。
    **压掉的是展示字段,不是判定字段。**

    ⚠️ **L1 产出 `entities` 为空是正常的**,不是缺失 —— 所以自洽性检查
    对"无 entities"的条目走 `actor` 分支(见 `check_self_consistency`)。
    """
    id: int                                    # 必填,回指 Msg.id
    scope: str                                 # ∈ SCOPE
    polarity: str                              # ∈ POLARITY
    severity: str                              # ∈ SEVERITY(与 polarity 正交)
    event_type: str                            # ∈ EVENT_TYPE
    #: ★ L1 字段:事件主体(执行动作的一方)的标准名。**说不清就留空**,不要猜。
    #: 归一化到 `actor_id` 在 Workflow 侧做(接口纪律 2)。
    actor: str = ""
    entities: list[Entity] = field(default_factory=list)     # L2 增强
    transmission: list[str] = field(default_factory=list)   # ⊆ TRANSMISSION,可多值
    pool_impact: PoolImpact = field(default_factory=PoolImpact)
    event_label: str = ""                      # 自由文本,仅展示(L2)
    uncertain_fields: list[str] = field(default_factory=list)
    secondary_events: str | None = None        # 逃生口:不进事件键/灯,仅展示
    reasoning: str = ""                        # 审计留痕(L2)
    # ★ L2 展示打分(2026-10-01):重要性 1-5 + 一句话理由。**只用于列表的
    #   精选排序,不进灯、不进判定、不进验证账单** —— 跨模型容忍度远高于
    #   severity(判定字段);缺省 None = 未打分(L1 产出/未跑 L2 都正常)。
    importance: int | None = None
    importance_reason: str = ""

    def validate(self, pool: PoolView | None = None) -> None:
        """校验字段合法性。`pool` 给出时**同时校验对池封闭**。"""
        if not isinstance(self.id, int) or self.id <= 0:
            raise ContractError(f"LabelItem.id={self.id!r} 必须是正整数(覆盖率凭据)")
        for fname, enum in (("scope", SCOPE), ("polarity", POLARITY),
                            ("severity", SEVERITY), ("event_type", EVENT_TYPE)):
            val = getattr(self, fname)
            if val not in enum:
                raise ContractError(
                    f"LabelItem.{fname}={val!r} 不在封闭枚举内(∈ {sorted(enum)})")
        for ch in self.transmission:
            if ch not in TRANSMISSION:
                raise ContractError(
                    f"LabelItem.transmission 含 {ch!r},不在封闭枚举内"
                    f"(∈ {sorted(TRANSMISSION)})")
        if not isinstance(self.actor, str):
            raise ContractError(f"LabelItem.actor={self.actor!r} 必须是字符串")
        for e in self.entities:
            e.validate()
        # 对池封闭:选出来的代码必须在给定清单里
        if pool is not None:
            bad_ind = set(self.pool_impact.industries) - pool.industry_codes()
            if bad_ind:
                raise ContractError(
                    f"PoolImpact.industries 含池外代码 {sorted(bad_ind)} —— "
                    f"对池封闭要求只能从给定清单里选")
            bad_sym = set(self.pool_impact.symbols) - pool.symbol_codes()
            if bad_sym:
                raise ContractError(
                    f"PoolImpact.symbols 含池外代码 {sorted(bad_sym)} —— "
                    f"对池封闭要求只能从给定清单里选")

    def actor_names(self) -> list[str]:
        """→ 参与归一化的主体名(**按重要性排序,去重**)。

        **优先用 L1 的 `actor`;只有它为空时才回落到 L2 的 `role=actor` 实体。**
        (旧实现是"两处合并、最长匹配优先" —— 已按实测改掉,理由如下。)

        ⚠️ **为什么不能合并**(2026-09-28 实测):
        L2 落在 `entities` 里的是**展示层**产物,而它会**跨轮回流** ——
        下一轮复用要读回同一行。合并时:
          - 首轮(全新):`actor=美国` → `US`;
          - 次轮(复用):`actor` + L2 的 `美国国务院` 同时存在
            → 最长匹配优先 → **`US_STATE`**。
        同一批消息、同一份标签、**灯却漂了**(实测 `l2_targets` 727 → 882)。
        所以:**判定层的归一化只能读判定层的字段**。回落到 `entities` 只为兼容
        老库/旧 Agent 路径写的行(那时 `actor` 列还不存在,`entities` 是唯一来源)。
        """
        act = str(self.actor or "").strip()
        if act:
            return [act]
        out: list[str] = []
        for e in self.entities:
            if e.role != "actor":
                continue
            nm = str(e.canonical or e.name).strip()
            if nm and nm not in out:
                out.append(nm)
        return out

    def direction(self) -> str:
        """→ 事件键方向。**派生**,不由 Agent 输出(接口纪律 1)。"""
        return DIRECTION_OF[self.polarity]


@dataclass
class GroupHint:
    """Agent 对"批内哪几条是同一事件"的判断。

    ⚠️ **事件键不在此**——由 Workflow 从结构化标签派生(§2.2)。
    Agent 无法自相矛盾,因为它根本没机会输出事件键。
    """
    message_ids: list[int]
    representative_id: int
    group_confidence: str        # ∈ GROUP_CONFIDENCE

    def validate(self) -> None:
        if not self.message_ids:
            raise ContractError("GroupHint.message_ids 不可为空")
        if self.representative_id not in self.message_ids:
            raise ContractError(
                f"GroupHint.representative_id={self.representative_id} "
                f"不在 message_ids 内 —— 代表消息必须是成员之一")
        if self.group_confidence not in GROUP_CONFIDENCE:
            raise ContractError(
                f"GroupHint.group_confidence={self.group_confidence!r} "
                f"不在 {sorted(GROUP_CONFIDENCE)} 内")


@dataclass
class BatchResult:
    """Agent 对**一批**的产出。

    `processed_ids` 是**声明,不是报告**(接口纪律 3):它说"全处理完了"不算数,
    **列出 ID 才算**。Workflow 拿它与输入集做确定性比对 → 覆盖率(§4.3)。

    `stop_reason` 是 Agent 侧的**机器可读停法**(∈ `STOP_REASONS`),不是自评:
    它回答"这批为什么停了",由 Workflow 折算成未覆盖原因(§2.8)。

    `input_ids` 是**本批的输入切片**。有了它,Workflow 才能区分两种缺口:

    | 情形 | 含义 |
    |---|---|
    | 本批 `input_ids` ⊄ `processed_ids` 且停法是 `finalized` | **目标达成假阳性**——模型自称做完,实际漏了本批的消息(最理想也最不可信) |
    | 本批处理完整,但**其它批**没跑完 | 覆盖缺口来自别处(熔断/前序失败),**不是本批的假阳性** |

    没有 `input_ids` 就只能拿"全局输入集"比每一批,会把"别的批没跑完"
    误判成本批的假阳性 → **归因错误、看板失真**。
    """
    batch_id: str
    processed_ids: list[int]              # ★ 覆盖率凭据
    items: list[LabelItem] = field(default_factory=list)
    groups: list[GroupHint] = field(default_factory=list)
    steps_used: int = 0
    calls_used: int = 0
    degraded: bool = False                # Agent 自述降级
    stop_reason: str = ""                 # ∈ STOP_REASONS(空=未标注,兼容旧构造)
    input_ids: list[int] = field(default_factory=list)   # 本批输入切片(归因用)

    def missing_ids(self) -> list[int]:
        """本批**自己**没处理完的 id(空 = 本批完整)。"""
        if not self.input_ids:
            return []
        return sorted(set(self.input_ids) - set(self.processed_ids))

    @property
    def false_positive(self) -> bool:
        """目标达成**假阳性**:自称 `finalized`,本批却仍有缺口。"""
        return self.stop_reason == STOP_FINALIZED and bool(self.missing_ids())

    def validate(self, input_ids: set[int] | None = None,
                 pool: PoolView | None = None) -> None:
        """校验。`input_ids` 给出时校验**幻觉**(processed_ids ⊆ 输入 id 集)。

        这比现行 `morning.py:251-261` 的 5-gram 子串启发式**更强**:
        从"文本像不像原文"升级为"ID 在不在输入集",**确定性且无阈值**(§3.2)。
        """
        if self.stop_reason and self.stop_reason not in STOP_REASONS:
            raise ContractError(
                f"BatchResult.stop_reason={self.stop_reason!r} 不在 {sorted(STOP_REASONS)} 内")
        for it in self.items:
            it.validate(pool=pool)
        for g in self.groups:
            g.validate()
        # 一条消息只能产出一个 LabelItem → 结构上不可能重复输出
        seen: set[int] = set()
        for it in self.items:
            if it.id in seen:
                raise ContractError(
                    f"LabelItem.id={it.id} 重复出现 —— 一条消息只能产出一个标签")
            seen.add(it.id)
        if input_ids is not None:
            ghost = seen - input_ids
            if ghost:
                raise ContractError(
                    f"processed 了不存在的 id {sorted(ghost)} —— "
                    f"这属于幻觉,输入集共 {len(input_ids)} 条")
            ghost_proc = set(self.processed_ids) - input_ids
            if ghost_proc:
                raise ContractError(
                    f"processed_ids 含输入集外的 id {sorted(ghost_proc)} —— 幻觉")


# ---------------------------------------------------------------- 校验器


def validate_enum_design() -> None:
    """校验枚举设计本身的自洽性(不是校验数据,是校验契约)。

    **这是把"`other` 的有无是契约的一部分"变成可执行断言的地方。**
    经验枚举缺 `other` → 设计缺陷;逻辑完备枚举有 `other` → 逻辑错误。
    """
    for name, enum in EMPIRICAL_ENUMS.items():
        if "other" not in enum:
            raise ContractError(
                f"{name} 是经验枚举,必须有 `other` 逃生口 —— 现实类型永远可能漏")
    for name, enum in COMPLETE_ENUMS.items():
        if "other" in enum:
            raise ContractError(
                f"{name} 是逻辑完备枚举,取值已把空间分完,加 `other` 是逻辑错误")


def derive_event_key(actor_id: str, direction: str, event_type: str) -> tuple:
    """派生事件键。**返回元组,不是拼接字符串**——避免分隔符歧义(§4.1)。

    `event_key` 文本形式仅供展示与日志;数据库唯一性约束落在显式三元组上,
    故分隔符正确性不是承重项。
    """
    if direction not in ("up", "down", "flat"):
        raise ContractError(f"direction={direction!r} 必须是 up|down|flat")
    if event_type not in EVENT_TYPE:
        raise ContractError(f"event_type={event_type!r} 不在封闭枚举内")
    return (actor_id, direction, event_type)


def event_key_text(key: tuple) -> str:
    """事件键 → 可读文本(仅展示/日志;不用于唯一性判定)。"""
    return "|".join(str(k) for k in key)


def to_jsonable(obj: Any) -> Any:
    """dataclass → 可 JSON 序列化的结构(落库与 trace 用)。"""
    if hasattr(obj, "__dataclass_fields__"):
        return {f: to_jsonable(getattr(obj, f)) for f in obj.__dataclass_fields__}
    if isinstance(obj, (list, tuple)):
        return [to_jsonable(x) for x in obj]
    if isinstance(obj, dict):
        return {k: to_jsonable(v) for k, v in obj.items()}
    return obj
