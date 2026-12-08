# free signals: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""L2:**增量、可失败**的增强层 —— 只补展示与看板字段。

**职责边界(这是整个两级架构的关键不变量)**:

| | L1 | **L2** |
|---|---|---|
| 输入 | **全部**消息 | **事件簇代表**(= §3.4 列表准入的那批) |
| 产出 | `scope/polarity/severity/event_type/transmission/actor/pool_impact` | `entities`(4 字段)/ `event_label` / `reasoning` |
| 灯是否依赖 | ✅ **只依赖它** | ❌ **不依赖** |

**"L2 失败不影响灯色"是构造上的,不是靠自觉**:
  - L2 在 `run_workflow` **之后**才跑 —— 灯与事件簇已经算完了;
  - L2 只**就地补字段**,不碰 `scope/polarity/severity/event_type`;
  - L2 的 `entities` 即使让归一化更精确,**也不回写** `actor_id`
    (灯用的是 `run_workflow` 带出来的那份 `actor_map`,见 `workflow.run_workflow`)。

⚠️ 为什么 L2 只给**代表消息**:实测一次 run 里 `news_event` 只有 **152 条**代表,
而窗口有 1,346 条消息 —— 给前者补 3 个字段 ≈ **2–3 次调用**,给后者要 20+ 次。

> ⚠️ **上面这段估计已被实测推翻(2026-09-27 全窗验收,保留原文以便追溯)**:
> `select_targets` 取的是 **§3.4 列表准入**(不是 §3.3 灯准入),一次真实 run 的目标是
> **727 条**,不是 152 条。每批 30 条 = **25 次调用、串行 17.5 min** ——
> **比 L1 本身(11.6 min)还贵**。故 L2 现在**默认并发 2**(见 `DEFAULT_L2_CONCURRENCY`)。
> "给全量消息补要 20+ 次"这句仍然成立,但"727 条只要 2–3 次"是错的。
"""
from __future__ import annotations

import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable

from . import prompts
from .contract import ENTITY_TYPE, ContractError, Entity, LabelItem, Msg, PoolView

logger = logging.getLogger(__name__)

#: L2 单批条数。只补 3 个字段、且对象是代表消息,批次可以小一点换取稳定。
DEFAULT_L2_BATCH_SIZE = 30
#: L2 输出上限。
DEFAULT_L2_MAX_TOKENS = 6000
#: L2 并发。**与 L1 不同,这里默认就开 2** —— 理由是实测出来的:
#: 一次真实 run 的 L2 目标是 **727 条**(不是设计时估的 ~152),每批 30 条 = 25 次调用,
#: **串行要 17.5 min,比 L1 本身(11.6 min)还贵**,而它只产出展示字段。
#: 与 L1 共用同一条 provider 额度,故上限也照着 L1 的实测结论压住(4 会 429,见 §十四)。
DEFAULT_L2_CONCURRENCY = 2
L2_TEMPERATURE = 0.1


def l2_batch_size(cfg=None) -> int:
    from .agent import agent_cfg
    return max(1, int(agent_cfg(cfg).get("l2_batch_size", DEFAULT_L2_BATCH_SIZE) or
                      DEFAULT_L2_BATCH_SIZE))


def l2_concurrency(cfg=None) -> int:
    from .agent import agent_cfg
    a = agent_cfg(cfg)
    return max(1, int(a.get("l2_concurrency", DEFAULT_L2_CONCURRENCY)
                      or DEFAULT_L2_CONCURRENCY))


def l2_enabled(cfg=None) -> bool:
    """`news.agent.l2_enabled`,**默认开**。

    默认开的理由:L2 只写展示字段、失败不影响灯(§8.8),关掉它只是让列表少
    几行细节 —— 没有"必须默认关"的风险。要省调用就显式设 `false`。
    """
    from .agent import agent_cfg
    return bool(agent_cfg(cfg).get("l2_enabled", True))


def l2_max_targets(cfg=None) -> int:
    """`news.agent.l2_max_targets`:L2 目标条数上限。**0 = 不设上限**。

    为什么需要(2026-10-01 实测):L2 的对象是 §3.4 **列表**准入的代表消息,
    长假窗实测一次 661 条 → 23 次调用 ≈ 10.8 min —— **展示层占了整轮 1/3 的墙钟**
    (§14.5 的"L2 比 L1 还贵"同款问题)。超限时按**时间倒序**(id 大 = 新)截取,
    截掉多少记进 `l2_dropped`。
    """
    from .agent import agent_cfg
    return max(0, int(agent_cfg(cfg).get("l2_max_targets", 0) or 0))


def l2_pinned_models(cfg=None) -> list[tuple[str, str]]:
    """→ L2 的候选 `[(provider, model)]`;**默认继承 L1 的候选**。

    ⚠️ **调用方只该取第一个**(见 `run_l2(model=...)`):L2 与 L1 一样是
    **一轮一个模型**。把整张表塞进 `restrict_to` 等于"哪个先答上算哪个" ——
    同一轮里 `entities` 会被不同模型标过,而它是看板「实体类型 / 实体归一化」
    两个板块的唯一数据源,"这行是谁标的"必须答得出来(实测真发生过:
    一次 L2 调用落到了 `groq/openai/gpt-oss-20b`,403 之后才换走)。

    要单独给 L2 配更便宜的模型,就显式写 `news.agent.l2_models`(格式同 `l1_models`)。
    """
    from .agent import agent_cfg
    from .l1 import l1_pinned_models, parse_pinned_models
    raw = agent_cfg(cfg).get("l2_models")
    if raw is None:
        return l1_pinned_models(cfg)
    return parse_pinned_models(raw)


@dataclass
class L2Run:
    """L2 的读数。`degraded=True` **只表示"细节少了"**,不表示灯不可信。"""
    targets: int = 0
    updated: int = 0
    calls: int = 0
    rejected: int = 0
    degraded: bool = False
    error: str = ""

    def to_report(self) -> dict:
        return {"l2_targets": self.targets, "l2_updated": self.updated,
                "l2_calls": self.calls, "l2_rejected": self.rejected,
                "l2_degraded": self.degraded, "l2_error": self.error}


def select_targets(list_events: list[dict],
                   items_by_id: dict[int, LabelItem]) -> list[int]:
    """→ L2 要补的 message_id 列表(**事件簇代表**,去重、保序)。

    取 `list_events`(§3.4 列表准入)的代表消息:
      - §3.3 的灯候选是它的**子集**(`admit_to_lamp ⊆ admit_to_list`,
        因为两者都要求"宏观 或 池内锚定",灯只是多了 bearish + 非 price_echo),
        所以这一份就覆盖了灯候选,不需要并第二遍;
      - 非代表消息只在折叠区展示,补它们收益很低。

    ⚠️ **实测规模:一次全窗 run(1,346 条消息)有 727 个目标**,不是设计时估的 152。
    差的这 5 倍直接决定 L2 要不要并发 —— 见 `run_l2` 的说明。
    """
    out: list[int] = []
    seen: set[int] = set()
    for e in list_events:
        rid = e.get("representative_id")
        if isinstance(rid, int) and rid not in seen and rid in items_by_id:
            seen.add(rid)
            out.append(rid)
    return out


def parse_l2_items(text: str, input_ids: set[int]
                   ) -> tuple[dict[int, dict], list[str]]:
    """L2 输出 → `({id: {entities, event_label, reasoning}}, 被拒原因)`。

    **逐条接纳**:单条非法只丢该条 —— L2 是增强,不该因为一条坏数据丢掉整批细节。
    """
    if not text:
        return {}, ["空输出"]
    dec = json.JSONDecoder()
    obj = None
    # ★ 与 `l1.parse_l1_items` 同一加固(2026-10-01):整体解析优先,容忍裸数组
    #   (§9.3 小批量格式退化是各家通病);逐条契约校验不变。
    s = text.strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z]*\n?", "", s)
        s = re.sub(r"\n?```\s*$", "", s).strip()
    try:
        got = json.loads(s)
        if isinstance(got, (dict, list)):
            obj = got
    except ValueError:
        pass
    if obj is None:
        idx = text.find("{")
        while idx >= 0:
            try:
                got, _ = dec.raw_decode(text[idx:])
            except ValueError:
                idx = text.find("{", idx + 1)
                continue
            if isinstance(got, dict):
                obj = got
                break
            idx = text.find("{", idx + 1)
    if obj is None:
        return {}, ["无 JSON 对象"]
    raw_items = obj if isinstance(obj, list) else obj.get("items")
    if not isinstance(raw_items, list):
        return {}, ["缺 items 数组"]

    from .agent import _parse_entity, _as_id, _as_importance, _as_list

    out: dict[int, dict] = {}
    failures: list[str] = []
    for r in raw_items:
        mid = r.get("id") if isinstance(r, dict) else None
        try:
            if not isinstance(r, dict):
                raise ContractError("items 元素必须是 JSON 对象")
            mid = _as_id(r.get("id"))
            if mid not in input_ids:
                raise ContractError(f"id={mid} 不在本批输入集内 —— 幻觉")
            entities = [_parse_entity(e) for e in _as_list(r.get("entities"), "entities")]
            out[mid] = {
                "entities": entities,
                "event_label": str(r.get("event_label") or ""),
                # ★ 重要性打分(展示排序用):宽容解析,越界→None(不杀行)
                "importance": _as_importance(r.get("importance")),
                "importance_reason": str(r.get("importance_reason") or ""),
                "reasoning": str(r.get("reasoning") or ""),
            }
        except ContractError as exc:
            failures.append(f"id={mid}: {exc}")
    return out, failures


def apply_enrichment(item: LabelItem, got: dict) -> bool:
    """把 L2 结果**就地**写回 `LabelItem`。→ 是否真的改了东西。

    ⚠️ **只写展示字段**:`entities` / `event_label` / `reasoning` /
    `importance` / `importance_reason`。
    任何判定字段(`scope` 等)都不在这里 —— 那是"L2 不影响灯"的落点。
    """
    changed = False
    ents = list(got.get("entities") or [])
    if ents and ents != item.entities:
        item.entities = ents
        changed = True
    label = str(got.get("event_label") or "")
    if label and label != item.event_label:
        item.event_label = label
        changed = True
    reason = str(got.get("reasoning") or "")
    if reason and reason != item.reasoning:
        item.reasoning = reason
        changed = True
    imp = got.get("importance")
    if imp is not None and imp != item.importance:
        item.importance = int(imp)
        changed = True
    imp_reason = str(got.get("importance_reason") or "")
    if imp_reason and imp_reason != item.importance_reason:
        item.importance_reason = imp_reason
        changed = True
    return changed


def run_l2(raw: list[dict], pool: PoolView, items_by_id: dict[int, LabelItem],
           targets: list[int], *, cfg=None,
           chat_fn: Callable[[list[dict]], str | None] | None = None,
           batch_size: int | None = None,
           concurrency: int | None = None,
           model: tuple[str, str] | None = None) -> L2Run:
    """给 `targets` 补 `entities`/`event_label`/`reasoning`。**绝不抛异常。**

    失败语义:L2 挂了 → `degraded=True` + `error`,**灯与事件簇完全不受影响**
    (它们的输入是 L1 的产出,已经算完了)。

    ⚠️ **L2 的目标数远比设计时估的多**:设计notes写"~152 条代表",而**实测一次 run
    的目标是 727 条**(`select_targets` 取的是 §3.4 **列表**准入,不是 §3.3 灯准入)。
    727 条 / 每批 30 = **25 次调用串行** ≈ 17.5 min —— **比 L1 本身(11.6 min)还贵**。
    故这里与 L1 一样支持并发,默认值见 `l2_concurrency()`。

    `model` 给出时**锁定这一个模型**;正常由 pipeline 传**本轮 L1 选中的那个**
    (两层同源:"这行的 `entities` 是谁标的"只有一个答案)。
    """
    run = L2Run(targets=len(targets))
    if not targets:
        return run

    by_id = {}
    for it in raw:
        mid = it.get("id")
        if isinstance(mid, int) and mid in set(targets):
            by_id[mid] = Msg(id=mid, time=str(it.get("time") or ""),
                             source=str(it.get("source") or ""),
                             text=str(it.get("text") or ""))
    todo = [i for i in targets if i in by_id and i in items_by_id]
    if not todo:
        return run

    if chat_fn is None:
        from ..llm import chat as _chat
        from .agent import agent_cfg, layer_thinking
        a = agent_cfg(cfg)
        max_tok = int(a.get("l2_max_tokens", DEFAULT_L2_MAX_TOKENS))
        temp = float(a.get("l2_temperature", L2_TEMPERATURE))
        want_thinking = layer_thinking(cfg, "l2")
        # ★ **一个模型**:优先用调用方指定的(正常是 L1 本轮选中的那个),
        #   否则取候选的**第一个**。绝不把整张候选表塞进 `restrict_to`。
        lock = model or ((l2_pinned_models(cfg) or [None])[0])
        if not lock:
            logger.warning("L2 未钉死模型(`news.agent.l2_models` 与 `l1_models` 都为空)"
                           "—— L2 会沿 provider 链换模型,`entities` 的口径与来源"
                           "将不可追溯(实测真的落到过别的模型上)")

        def chat_fn(messages: list[dict]) -> str | None:      # type: ignore[misc]
            return _chat(messages, cfg=cfg, temperature=temp, max_tokens=max_tok,
                         timeout=150, thinking=want_thinking,
                         restrict_to=[lock] if lock else None)
    assert chat_fn is not None

    size = int(batch_size or l2_batch_size(cfg))
    conc = max(1, int(concurrency if concurrency is not None
                      else (l2_concurrency(cfg) or 1)))
    system = prompts.l2_system_prompt()

    def _one(chunk_ids: list[int]) -> dict:
        """跑一批 → **只返回读数与结果**,不在 worker 里碰 `run` 的计数器。

        每条消息只属于一个 chunk,故就地写 `items_by_id[mid]` 不会互相踩。
        """
        chunk = [by_id[i] for i in chunk_ids]
        items = [items_by_id[i] for i in chunk_ids]
        prompt = f"{system}\n\n{prompts.l2_batch_prompt(pool, chunk, items)}"
        try:
            text = chat_fn([{"role": "user", "content": prompt}])   # type: ignore[misc]
        except Exception as exc:                              # noqa: BLE001
            logger.warning("L2 调用失败(不影响灯): %s", str(exc)[:160])
            return {"calls": 0, "rejected": 0, "updated": 0, "empty": True,
                    "error": str(exc)[:160]}
        got, failures = parse_l2_items(text or "", set(chunk_ids))
        updated = sum(1 for mid, payload in got.items()
                      if apply_enrichment(items_by_id[mid], payload))
        return {"calls": 1, "rejected": len(failures), "updated": updated,
                "empty": not got, "error": "" if got else "本批无可用增强结果"}

    chunks = [todo[i:i + size] for i in range(0, len(todo), size)]
    pool_ex = (ThreadPoolExecutor(max_workers=conc, thread_name_prefix="news-l2")
               if conc > 1 and len(chunks) > 1 else None)
    try:
        results = (list(pool_ex.map(_one, chunks)) if pool_ex is not None
                   else [_one(c) for c in chunks])
    finally:
        if pool_ex is not None:
            pool_ex.shutdown(wait=True)

    for res in results:
        run.calls += res["calls"]
        run.rejected += res["rejected"]
        run.updated += res["updated"]
        if res["empty"]:
            run.degraded = True
            run.error = run.error or res["error"]
    logger.info("L2 run:目标 %d 条,增强 %d 条,调用 %d 次,并发 %d,降级=%s",
                run.targets, run.updated, run.calls, conc, run.degraded)
    return run
