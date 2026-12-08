# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""P2 actor 归一化:**零 LLM**。

**为什么必须在 Workflow 侧做**(目标形态 §2.2):Agent 是概率性的,同一个主体在两批里
可能给出不同写法。**确定性来自 Workflow 侧的别名表**,不是来自 Agent 的自觉。

**两条防护规则**(缺一不可,实测依据见目标形态 A.6.1):

| 规则 | 防的错误 |
|---|---|
| **最长匹配优先** | `美国国务院` 被 `美国` 抢先匹配 → **假合并** |
| **前缀别名须显式登记** | `美国能源部` 塌缩为 `美国` → **假合并** |

**假合并比假分裂更危险**:假分裂只是多几条消息(用户能看到);假合并会把**两条无关消息
当成一个事件**,直接污染灯色和验证账单。所以 `actor_id = "unknown"` 是**正常结果,不是错误**
——不猜。`unknown` 占比进看板(目标形态 §七)。

> **同款先例**:`nl2strat/vocabulary.py` 的 `symbol_correct_here()` 处理 `"20日高点" ⊂ "120日高点"`,
> 那里策略是"碰撞则弃权"(避免错杀);此处需**相反策略**——**取最长匹配**(弃权会导致假分裂)。
"""
from __future__ import annotations

import re

from .contract import ENTITY_TYPE, ContractError, Entity

#: 未命中别名表的归一化结果。**不是错误** —— 强行猜测会产生错误归并。
UNKNOWN = "unknown"

#: 机构后缀:`country` 类别名**默认不匹配** "别名 + 机构后缀" 的形式。
#: 这些复合主体名在生产数据中真实出现(美国国务院 4 条、美国国防部/美国能源部/伊朗海军各 1 条),
#: 且**恰是"制裁"类消息的主语**——错误集中在最需要准确的地缘政治类。
INST_SUFFIXES: tuple[str, ...] = (
    "国务院", "国防部", "能源部", "财政部", "商务部", "司法部", "内政部",
    "外交部", "农业部", "劳工部", "国土安全部",
    "海军", "空军", "陆军", "军方", "军队", "卫队", "革命卫队",
    "中央银行", "议会", "国会",
)

#: 国家/地区类实体的**弱化后缀**:出现这些词说明后面还跟着一个机构,
#: 不能把整个短语归给国家本身。与 `INST_SUFFIXES` 分开,便于单独扩展。
_COUNTRY_WEAK_TAIL = re.compile(
    r"(?:国务院|国防部|能源部|财政部|商务部|司法部|内政部|外交部|农业部|劳工部|"
    r"国土安全部|海军|空军|陆军|军方|议会|国会|政府|总统|央行|中央银行|"
    r"监管|交易所|委员会|协会|组织|银行)$")


def _is_org_phrase(name: str, alias: str) -> bool:
    """`name` 是否形如 "国家别名 + 机构" —— 是则该国家别名**不得**吞掉它。"""
    if not name.startswith(alias) or name == alias:
        return False
    tail = name[len(alias):]
    if not tail:
        return False
    return any(s in tail for s in INST_SUFFIXES) or bool(_COUNTRY_WEAK_TAIL.search(name))


def _sorted_aliases(alias_table: dict) -> list[str]:
    """别名按**长度降序** —— 最长匹配优先的实现前提。"""
    return sorted(alias_table, key=lambda a: (-len(a), a))


def _match(names: list[str], alias_table: dict) -> tuple[str, dict]:
    """一组候选主体名 → `(actor_id, meta)`;全不中 `(UNKNOWN, {})`。

    ★ **在全部候选名之间取"最长别名"那一个**,不是"第一个名字的第一个命中"。

    为什么必须是前者(2026-09-27,L1/L2 拆分后发现的隐患):
      L1 只给粗粒度 `actor`(如 `美国`),L2 的 `entities` 给细粒度 canonical
      (如 `美国国务院`)。按名字顺序取首个命中 → **粗的赢**,`美国国务院` 被并进 `美国`
      —— 正是 `A.6.1` 点名的**假合并**。
      更糟的是它**让结果依赖调用顺序**:`run_workflow` 在合并前归一一次、
      `pipeline` 落库前再归一一次;L2 加进 entities 之后两次结果会**不一致**,
      于是"灯里的 actor"与"库里的 actor_id"对不上。
      改成"跨名字取最长别名"后,两次归一**恒定一致**,且与规则①的本意一致。

    返回的 meta 含 `{"id","type","alias","matched_name","candidates","longest_match"}`,
    供看板统计**别名命中分布**与**最长匹配触发次数**(目标形态 §七):

    - `candidates`: 该名称**同时命中几个别名**(>1 说明存在子串碰撞,规则①在起作用);
    - `longest_match`: `candidates > 1` —— 即"最长匹配"这一步真的被触发过。
    """
    if not isinstance(alias_table, dict):
        raise ContractError("别名表必须是 dict")
    ordered = _sorted_aliases(alias_table)          # 长 → 短
    best: tuple[int, str, str, dict, int] | None = None
    for nm in names:
        if not nm:
            continue
        for alias in ordered:                       # 长→短 → 首个命中即该名字的最长别名
            if alias not in nm:
                continue
            meta = alias_table[alias] or {}
            # ★ 规则二:country 类别名不得吞掉机构(如 `美国能源部` → `美国`)
            if meta.get("type") == "country" and _is_org_phrase(nm, alias):
                continue                            # 弃权 → 继续找**更长**的别名
            n_cand = sum(1 for a in alias_table if a in nm)
            if best is None or len(alias) > best[0]:
                best = (len(alias), nm, alias, meta, n_cand)
            break                                   # 该名字已取到最长别名
    if best is None:
        return UNKNOWN, {}
    _ln, nm, alias, meta, n_cand = best
    return str(meta.get("id") or UNKNOWN), {
        "id": str(meta.get("id") or UNKNOWN),
        "type": meta.get("type"),
        "alias": alias,
        "matched_name": nm,
        "candidates": n_cand,
        "longest_match": n_cand > 1,
    }


def normalize_actor(entities: list[Entity], alias_table: dict) -> tuple[str, dict]:
    """实体列表 → `(actor_id, meta)`。映射不到返回 `(UNKNOWN, {})`——**不猜**。

    只取 `role == "actor"` 的实体(事件键的主语)。多个 actor 时取**第一个命中**的,
    与 `entities` 顺序一致(Agent 输出的顺序即重要性顺序)。

    > ⚠️ L1/L2 拆分后 **L1 只给 `actor` 单字符串、没有 `entities`** ——
    > 那条路径走 `normalize_label()`。本函数保留给"只有 entities"的调用方
    > (L2 之后的重算、以及既有测试)。
    """
    names = [str(e.canonical or e.name).strip()
             for e in entities if e.role == "actor"]
    return _match([n for n in names if n], alias_table)


def normalize_label(item, alias_table: dict) -> tuple[str, dict]:
    """`LabelItem` → `(actor_id, meta)`。**L1 的 `actor` 与 L2 的 `entities` 合并使用**。

    为什么不二选一:L2 只在**部分**消息上跑,同一个 run 里两种形态并存。
    二选一会让归一化结果取决于"L2 跑没跑到这条" —— 那正是要避免的"混尺子"
    (见 `contract.LabelItem.actor_names`)。
    """
    return _match(item.actor_names(), alias_table)


def normalize_batch(items, alias_table: dict) -> dict:
    """一批 `LabelItem` → `{message_id: (actor_id, meta)}`。

    `actor_id == unknown` 的条目**不参与跨批合并**(见 `workflow.merge_events`)——
    否则所有 unknown 会并成一个事件(假合并)。
    """
    out: dict[int, tuple[str, dict]] = {}
    for it in items:
        out[it.id] = normalize_label(it, alias_table)
    return out


# ---------------------------------------------------------------- 别名表校验


def validate_alias_table(alias_table: dict) -> list[str]:
    """别名表**硬错误**体检 → 问题列表(空 = 健康)。供单测与看板用。

    只报**真错**:
      ① 缺 `id` —— 无法归一化;
      ② `type` 不在封闭枚举 —— 规则二会失效(它按 `type == "country"` 判);
      ③ **同一 alias 指向不同 id** —— 表内部矛盾。

    ⚠️ 前缀风险**不在**这里报(见 `alias_collision_notes`):显式登记机构/公司全名
    正是规则二的**正确用法**,不是错误。
    """
    problems: list[str] = []
    for alias, meta in (alias_table or {}).items():
        if not isinstance(meta, dict):
            problems.append(f"别名 {alias!r} 的值不是 dict")
            continue
        if not meta.get("id"):
            problems.append(f"别名 {alias!r} 缺 id")
        if meta.get("type") not in ENTITY_TYPE:
            problems.append(f"别名 {alias!r} 的 type={meta.get('type')!r} 不在封闭枚举内")
    ids: dict[str, set] = {}
    for alias, meta in (alias_table or {}).items():
        if isinstance(meta, dict) and meta.get("id"):
            ids.setdefault(alias, set()).add(meta["id"])
    for alias, s in ids.items():
        if len(s) > 1:
            problems.append(f"别名 {alias!r} 指向多个 id: {sorted(s)}")
    return problems


def alias_collision_notes(alias_table: dict) -> list[str]:
    """**复核提示**(不是错误):短 `country` 别名是长别名的前缀。

    这类前缀**必须**有对应的显式登记(规则二会保护),否则会假合并。
    本函数把"哪些前缀组合需要复核"列出来,进看板 —— 扩展别名表时对照它加全名。
    """
    notes: list[str] = []
    for a in sorted(alias_table or {}, key=len):
        for b in sorted(alias_table or {}, key=len):
            if a == b or not a or a not in b:
                continue
            if (alias_table[a] or {}).get("type") != "country":
                continue
            tb = (alias_table[b] or {}).get("type")
            if tb == "country":
                continue
            notes.append(f"{a!r}(country) ⊂ {b!r}({tb}) —— 已登记全名,规则②保护中")
    return notes


def pool_aliases(pool) -> dict:
    """自选池 → 别名条目(`{名称: {id, type}}`)。**零 LLM,确定性。**

    **为什么必须有这一层**:池内标的与行业是**我们最需要正确归并的主体**,
    而且它们的名称是**已知的**(来自 `instrument.load_identity`)。若靠人工别名表,
    池内公司会大量落到 `unknown` → **既不参与跨批合并,近重复也并不掉**
    → 同一事件的重复报道会虚增出假黄灯(A.10.1 要防的正是这个)。

    优先级:**人工别名表覆盖池派生**(`{**pool_aliases(pool), **alias_table}`)
    —— 池是自动派生,人工表是审阅过的。
    """
    out: dict[str, dict] = {}
    for s in getattr(pool, "symbols", None) or []:
        name = str(s.get("name") or "").strip()
        sym = str(s.get("symbol") or "").strip()
        if name and sym:
            out[name] = {"id": sym, "type": "company"}
    for ind in getattr(pool, "industries", None) or []:
        name = str(ind.get("name") or "").strip()
        code = str(ind.get("code") or "").strip()
        if name and code:
            out.setdefault(name, {"id": code, "type": "industry"})
    return out


def effective_alias_table(cfg=None, pool=None) -> dict:
    """人工别名表 + 池派生条目(**人工优先** —— 池是自动派生,人工表是审阅过的)。"""
    base = pool_aliases(pool) if pool is not None else {}
    return {**base, **default_alias_table(cfg)}


def default_alias_table(cfg=None) -> dict:
    """从 `settings.yaml` 的 `news.actor_aliases` 读别名表。

    **与 `news.keywords` 同级、可人工审阅**;扩展方式为"机器提议 + 人工确认"
    (目标形态 §2.2),与事件类型的扩展机制一致。
    """
    if cfg is None:
        from ..config import Config
        cfg = Config()
    if isinstance(cfg, dict):
        return ((cfg.get("news") or {}).get("actor_aliases") or {})
    return cfg.get("news", "actor_aliases", default={}) or {}
