# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""L1:受约束的**固定流水线** —— 全量消息,一次一进一出,无动作空间。

**为什么不是 L0 的自主 Agent**(实测驱动,见 `docs/盘前方案-性能排查与整改建议.md` §八 / §十一):

| 实测 | 读数 |
|---|---|
| 封闭动作集 5 项,6 次 run、609 个动作里用过几个 | **只有 `classify` 与 `finalize`**;`lookup_pool` / `self_critique` / `mark_uncertain` **各 0 次** |
| "调用几次"这项自主权产出的批大小 | **不可控** —— 同一 run 内 36% 的批一次给满 25 条、22% 的批从 1 条开始 |
| 代价 | **4.56 次调用/批**(对比"一进一出"的 1 次),换来 87.5% 覆盖率 |

**L1 与目标形态的关系**(见 §8.7):
  - `§2`「全部消息交给 Agent」→ **仍然成立**:全部消息都进 L1,一条不落;
  - `§九`「筛选发生在 Workflow」→ **仍然成立**:L1 不做任何取舍;
  - `§2.3`「Agent 自主决定调用几次」→ **被收窄**:L1 不选流程。这是**条款修订**,
    不是实现细节 —— 见 §8.7 的对照表。

**覆盖率凭据**:`§4.3` 要求"Agent 产出里必须带它处理过的消息 ID"。
L1 没有 `finalize`(那只是把同一份 id 再说一遍),凭据就是**返回的 id 集合**,
由 `workflow.coverage_check` 与**本批输入集**做确定性比对 —— 与 §4.3 完全一致。
"""
from __future__ import annotations

import json
import logging
import re
import secrets
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

from . import prompts
from .agent import split_batches, to_messages
from .contract import (
    STOP_FINALIZED, STOP_OUTPUT_INVALID, STOP_SKIPPED, BatchResult, ContractError,
    LabelItem, PoolView,
)
from .trace import NewsTrace

logger = logging.getLogger(__name__)

#: L1 单批消息数。**真实提示词实测**(200 条真实消息,`.tmp/probe_l1_tokens.py`):
#:
#: | 批量 | completion token | 墙钟 | finish |
#: |---|---|---|---|
#: | 25 | 1,499 | 23.7s | stop |
#: | 40 | 2,404 | 34.0s | stop |
#: | **50** | **2,916** | **38.8s** | **stop** |
#: | 60 | 3,505 | 40.6s | stop |
#:
#: 即 **~58–60 token/条**(不是估算里的 146 —— 那个数来自含 `entities`/`reasoning`
#: 的**胖** schema,瘦 schema 只有它的 40%)。50 条离 `l1_max_tokens` 还有 2.7 倍余量。
#: ⚠️ 与 L0 的 `BATCH_SIZE=25` 刻意不同:L1 一次必须装下一整批(没有 finalize/多轮兜底)。
DEFAULT_L1_BATCH_SIZE = 50
#: L1 并发默认值。**1 是保守的出厂默认**;`settings.yaml` 按实测钉到 2。
#:
#: 实测(同 200 条真实消息、批量 50,只改并发):
#:   并发 1 → 180.0s、覆盖 **100%**;并发 2 → 84.1s、覆盖 **100%**;
#:   并发 4 → 45.9s、覆盖 **25%**(provider 级 429,3 个批 `output_invalid`)。
#: **限流卡在 2 与 4 之间**,而 429 的代价不是"慢"、是**灯被烧成灰** ——
#: 所以这里默认 1(最保守),要提速请按上面的对照自己量一遍再改。
DEFAULT_L1_CONCURRENCY = 1
#: 每批的补发轮数上限。**有界**是刻意的:补发是修"漏几条",不是重跑整批。
DEFAULT_MAX_REPAIRS = 2
#: 单次 L1 调用的输出上限。**实测**(50 条真实消息)completion 只用了 **2,916 token**,
#: 即留了 2.7 倍余量 —— 刻意留宽是因为 `finish=length` 会让整批 JSON 截断、
#: 而截断的代价是**整批 50 条全部重发**(补发轮次有界,用光就丢覆盖)。
#: ⚠️ 别按"每条约 100 字符"去估:实测是 **~218 字符 / ~58 token 每条**。
DEFAULT_L1_MAX_TOKENS = 8000
#: L1 决策温度:闭集分类要的是稳定,不是创意。
L1_TEMPERATURE = 0.1


def l1_batch_size(cfg=None) -> int:
    from .agent import agent_cfg
    a = agent_cfg(cfg)
    return max(1, int(a.get("l1_batch_size", DEFAULT_L1_BATCH_SIZE) or
                      DEFAULT_L1_BATCH_SIZE))


def l1_max_repairs(cfg=None) -> int:
    from .agent import agent_cfg
    return max(0, int(agent_cfg(cfg).get("l1_max_repairs", DEFAULT_MAX_REPAIRS) or 0))


def parse_pinned_models(raw) -> list[tuple[str, str]]:
    """`[{provider, model}]` 或 `["provider/model"]` → `[(provider, model)]`。

    L1 与 L2 共用(见 `l2.l2_pinned_models`)—— 两处各写一份解析就会各自漂移。
    """
    if not isinstance(raw, list):
        return []
    out: list[tuple[str, str]] = []
    for it in raw:
        if isinstance(it, dict) and it.get("provider") and it.get("model"):
            out.append((str(it["provider"]).strip(), str(it["model"]).strip()))
        elif isinstance(it, str) and "/" in it:
            prov, _, model = it.partition("/")
            out.append((prov.strip(), model.strip()))
    return out


def l1_pinned_models(cfg=None) -> list[tuple[str, str]]:
    """→ L1 **允许使用**的 `[(provider, model)]`。空列表 = 不限制(但会告警)。

    ⚠️ **"钉死"是 §11.7 的硬结论**:实测同一批消息换模型,
    `severity` 三方一致率只有 **13%**(低于随机),`polarity` 28% ——
    换模型 = 换标定 = **换灯色**。所以 L1 **不允许跨模型降级**:
    模型全挂了就走灰灯(诚实),而不是换一个模型顶上(看起来可信但不可比)。
    """
    from .agent import agent_cfg
    return parse_pinned_models(agent_cfg(cfg).get("l1_models"))


def parse_l1_items(text: str, input_ids: set[int],
                   pool: PoolView | None = None
                   ) -> tuple[list[LabelItem], list[str], str]:
    """L1 输出 → `(接纳的标签, 被拒原因, 解析说明)`。**逐条接纳**(单条非法只丢该条)。

    与 `agent._act_classify` 同一策略:整动作原子会把同一次调用里的合法标签一起废掉,
    而"逐条接纳 + 把原因回给模型"才能只重发坏的那一条。

    ★ **外层包壳容忍裸数组**(2026-10-01):`[...]` 与 `{"items":[...]}` 都收。
      依据:文档 §9.3 实测"批量越小格式越不稳",小批量退化为**裸数组**是各家
      通病(GLM/Groq 都出现过);逐条契约校验(`label_from_dict`)**不变**,
      放宽的只是外层形状 —— 该拒的还是逐条拒。
    """
    if not text:
        return [], [], "空输出"
    dec = json.JSONDecoder()
    obj: dict | list | None = None

    # ★ 先试**整体**解析(去掉 markdown 包壳):这是最干净的路径,同时命中
    #   `{"items":[...]}` 与裸数组两种形状;失败再退回增量扫描(文本有杂质时)。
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
        # 增量扫描:先找 `{`(信封),找不到再找 `[`(裸数组)
        for opener, want_obj in (("{", True), ("[", False)):
            idx = text.find(opener)
            while idx >= 0:
                try:
                    got, _ = dec.raw_decode(text[idx:])
                except ValueError:
                    idx = text.find(opener, idx + 1)
                    continue
                if want_obj and isinstance(got, dict):
                    obj = got
                    break
                if not want_obj and isinstance(got, list):
                    obj = got                  # 裸数组:直接当 items 用
                    break
                idx = text.find(opener, idx + 1)
            if obj is not None:
                break
    if obj is None:
        return [], [], "无 JSON 对象"

    raw_items = obj if isinstance(obj, list) else obj.get("items")
    if not isinstance(raw_items, list):
        return [], [], "缺 items 数组"
    from .agent import label_from_dict

    accepted: list[LabelItem] = []
    failures: list[str] = []
    seen: set[int] = set()
    for r in raw_items:
        try:
            it = label_from_dict(r, pool=pool, input_ids=input_ids)
        except ContractError as exc:
            mid = r.get("id") if isinstance(r, dict) else None
            failures.append(f"id={mid}: {exc}")
            continue
        if it.id in seen:
            failures.append(f"id={it.id}: 重复")
            continue
        seen.add(it.id)
        accepted.append(it)
    return accepted, failures, "ok"


@dataclass
class L1Run:
    """一次 L1 的产出。**形状与 `AgentRun` 一致**,故下游(workflow/store/pipeline)无感。"""
    run_id: str
    batches: list[BatchResult]
    report: dict
    trace_path: str = ""
    #: L2 增强的记录(由 pipeline 填;L1 本身不碰)
    l2: dict = field(default_factory=dict)


def _new_run_id(now: datetime) -> str:
    return f"{now:%Y%m%d-%H%M}-{secrets.token_hex(2)}"


#: 预检的单次超时。**比正式调用短得多**:预检只是"能不能答一条",不该等 150s。
DEFAULT_PREFLIGHT_TIMEOUT = 60


def l1_preflight(cfg=None) -> bool:
    """是否在跑之前做"选模型 + 验契约"的预检(`news.agent.l1_preflight`,默认开)。"""
    from .agent import agent_cfg
    return bool(agent_cfg(cfg).get("l1_preflight", True))


def _preflight_one(cfg, pin: tuple[str, str], msg, *, want_thinking, max_tokens,
                   temperature) -> str:
    """给**单个**候选发一条最小但完整的请求 → `""` 表示通过,否则返回失败原因。

    ⚠️ **为什么不是"ping 一下"**:L1 要的是"能按瘦 schema 产出**合法** item"。
    只测连通性会放过"连得上但填错字段"的模型 —— 实测 `zhipu/glm-4-flash-250414`
    连通性完全正常(HTTP 200、不思考、不报错),但**覆盖率只有 28.5%、236 条被拒**
    (它把 `event_type` 的值填进 `scope`)。所以预检必须**解析 + 走契约校验**。

    ⚠️ 用**本轮第一条真实消息**而不是造一条假消息:假消息上过得了、真消息上过不了,
    预检就白做了。
    """
    from ..llm import chat as _chat

    prompt = (f"{prompts.l1_system_prompt()}\n\n"
              f"{prompts.l1_batch_prompt(PoolView(), [msg])}")
    try:
        text = _chat([{"role": "user", "content": prompt}], cfg=cfg,
                     temperature=temperature, max_tokens=max_tokens,
                     timeout=DEFAULT_PREFLIGHT_TIMEOUT, thinking=want_thinking,
                     restrict_to=[pin])
    except Exception as exc:                                  # noqa: BLE001
        return f"{pin[0]}/{pin[1]} 调用异常({str(exc)[:50]})"
    if not text:
        return f"{pin[0]}/{pin[1]} 空返回/限流"
    # `pool=None`:预检只看"能不能产出合法 item",不拿池子判死(池外代码那类错误
    # 由正式跑的校验兜住,不该让预检误杀一个本来可用的模型)。
    accepted, failures, how = parse_l1_items(text, {msg.id}, None)
    if not accepted:
        why = failures[0] if failures else how
        return f"{pin[0]}/{pin[1]} 产出不合法({str(why)[:70]})"
    return ""


def preflight_l1_models(cfg, candidates: list[tuple[str, str]], msgs, *,
                        want_thinking, max_tokens: int, temperature: float
                        ) -> tuple[tuple[str, str] | None, str]:
    """→ `((provider, model) | None, 说明)`。**第一个通过预检的即本轮模型。**

    ★ 这就是"整轮锁一个模型"的落点:预检**只在这里**选一次,之后全部调用
    `restrict_to=[chosen]`。所以"换模型"只能发生在**轮与轮之间**(显式、留痕),
    **永远不会发生在同一轮内部** —— 同一轮内混模型会让灯由两种标定拼成。

    一个候选都没通过时:**锁定首选并继续**(而不是直接放弃)。
    理由是预检可能误杀(单次瞬时抖动);继续跑的话,坏批会各自失败 →
    覆盖率不足 → 灯走灰,而且 `l1_preflight` 里留着"预检全灭"的证据。
    """
    if not candidates:
        return None, "候选为空(`l1_models`)"
    if not msgs:
        return candidates[0], "无消息可预检 → 直接用首选"
    # ★ 每个候选**最多试 2 次**(2026-10-01 实测驱动):预检是**单条**最小请求,
    #   而"小批量格式不稳"是各家通病(§9.3),偶发抖动会把合格模型误杀 ——
    #   当晚实测:Qwen3.5-27B 被一次"缺 items 数组"杀掉,整轮落到更慢的
    #   Qwen3.8-27B(64s/次 vs 45s/次),多付 ~9 min。第 2 次通过即选定;
    #   两次都不过才轮到下一个候选。
    notes: list[str] = []
    for pin in candidates:
        why = ""
        for attempt in (1, 2):
            why = _preflight_one(cfg, pin, msgs[0], want_thinking=want_thinking,
                                 max_tokens=max_tokens, temperature=temperature)
            if not why:
                break
            why = f"{why}(第{attempt}次)"
        if not why:
            notes.append(f"{pin[0]}/{pin[1]} 通过")
            logger.info("L1 预检:选定本轮模型 %s/%s(%s)", pin[0], pin[1],
                        "; ".join(notes))
            return pin, "; ".join(notes)
        notes.append(why)      # `_preflight_one` 的返回已带 pin 前缀,不重复
    logger.warning("L1 预检:候选**全部**不可用(%s)→ 锁定首选继续;"
                   "本轮大概率覆盖率不足、灯走灰(归因见 `l1_preflight`/`degrade_reason`)",
                   "; ".join(notes))
    return candidates[0], "; ".join(notes)


def run_l1(raw: list[dict], pool: PoolView, *, run_id: str | None = None,
           cfg=None, chat_fn: Callable[[list[dict]], str | None] | None = None,
           batch_size: int | None = None, cross_ref: dict | None = None,
           trace: NewsTrace | None = None, reuse: dict[int, LabelItem] | None = None,
           on_wave: Callable[[list[BatchResult]], None] | None = None,
           concurrency: int | None = None) -> L1Run:
    """跑一轮 L1:切批 → 每批**一次调用** → 逐条接纳 → 有界补发 → 汇总。

    `chat_fn` 可注入 → **离线可测、不联网、不花 token**。
    `reuse` / `on_wave` 的语义与 `run_agent` 逐字一致(整批复用 = 零 LLM)。

    ★ **本轮只用一个模型**(2026-09-28):真实路径下先做一次预检,选定的模型
      **锁定整轮**;选谁记在 `report["l1_model"]` / `news_run.l1_model`。
    """
    from .agent import agent_cfg

    t0 = datetime.now()
    run_id = run_id or _new_run_id(t0)
    a = agent_cfg(cfg)
    size = int(batch_size or l1_batch_size(cfg))
    max_repairs = l1_max_repairs(cfg)
    pinned = l1_pinned_models(cfg)
    # ⚠️ `msgs` 要提前算:预检要用**第一条真实消息**(见 `_preflight_one`)。
    msgs, skipped_no_id = to_messages(raw)
    reuse_map: dict[int, LabelItem] = {
        int(k): v for k, v in (reuse or {}).items()
        if isinstance(v, LabelItem) and int(k) in {m.id for m in msgs}}
    all_reused = bool(msgs) and all(m.id in reuse_map for m in msgs)

    chosen: tuple[str, str] | None = None
    pre_note = "chat_fn 注入(离线,不做预检)"
    if chat_fn is None:
        from ..llm import chat as _chat
        from .agent import layer_thinking
        max_tok = int(a.get("l1_max_tokens", DEFAULT_L1_MAX_TOKENS))
        temp = float(a.get("l1_temperature", L1_TEMPERATURE))
        # L1 的思考声明取 `l1_thinking`(回落 `thinking`)—— 见 `agent.layer_thinking`。
        want_thinking = layer_thinking(cfg, "l1")
        chosen = pinned[0] if pinned else None
        # ★ 预检:**选模型 + 验契约**,只做一次;整批复用时跳过(没必要花这一次调用)
        if not pinned:
            pre_note = "未配置候选(`l1_models` 为空)"
        elif all_reused:
            pre_note = "整批复用 → 跳过预检"
        elif l1_preflight(cfg):
            chosen, pre_note = preflight_l1_models(
                cfg, pinned, msgs, want_thinking=want_thinking,
                max_tokens=max_tok, temperature=temp)
        else:
            pre_note = "预检已关闭(`l1_preflight: false`)→ 直接用首选"

        def chat(messages: list[dict]) -> str | None:
            """L1 的**唯一** LLM 出口:`thinking` 声明 + `restrict_to` **锁定本轮模型**。

            ⚠️ 这里传的是**单元素**列表。若传整个 `pinned`,同一次 run 里不同批
            就可能落到不同模型上(谁先答上算谁)→ **灯由两种标定拼成**。
            """
            locked = [chosen] if chosen else (pinned or None)
            return _chat(messages, cfg=cfg, temperature=temp, max_tokens=max_tok,
                         timeout=150, thinking=want_thinking, restrict_to=locked)
    else:
        chat = chat_fn
    if not pinned:
        logger.warning("L1 未钉死模型(`news.agent.l1_models` 为空)—— "
                       "实测换模型会改灯色(severity 三方一致率仅 13%%),建议按 §11.7 钉死")

    batches = split_batches(msgs, size)

    if trace is not None:
        trace.start(run_id=run_id, input_count=len(msgs),
                    skipped_no_id=skipped_no_id, batches_total=len(batches),
                    batch_size=size, mode="l1_fixed", pinned=pinned,
                    chosen=[chosen] if chosen else None, preflight=pre_note,
                    max_repairs=max_repairs)

    results: list[BatchResult] = []
    calls_by_batch: dict[str, int] = {}
    report_lock = threading.Lock()
    stats = {"calls": 0, "repairs": 0, "rejected": 0, "reused": 0,
             "reused_batches": 0}

    def _one(idx: int, chunk: list) -> tuple[BatchResult, int]:
        bid = f"L{idx:02d}"
        input_ids = {m.id for m in chunk}
        known = [reuse_map[m.id] for m in chunk if m.id in reuse_map]
        todo = [m for m in chunk if m.id not in reuse_map]
        if not todo:
            # ★ 整批复用:零 LLM(与 `run_agent` 同一语义)
            with report_lock:
                stats["reused"] += len(known)
                stats["reused_batches"] += 1
            return (BatchResult(batch_id=bid, processed_ids=sorted(input_ids),
                                items=list(known), stop_reason=STOP_FINALIZED,
                                input_ids=sorted(input_ids)), 0)
        calls = 0
        rejected = 0
        items: dict[int, LabelItem] = {}
        system = prompts.l1_system_prompt()
        pending = list(todo)
        #: 上一轮的**逐条被拒原因** —— 必须回给模型(2026-10-02 修):
        #:  补发提示词此前只写"原因见下"却没有原因,模型无从改起,实测原样再错。
        last_failures: list[str] = []
        for round_no in range(max_repairs + 1):
            if not pending:
                break
            body = (prompts.l1_batch_prompt(pool, pending, cross_ref)
                    if round_no == 0
                    else prompts.l1_repair_prompt(pending, last_failures))
            prompt = f"{system}\n\n{body}"
            try:
                text = chat([{"role": "user", "content": prompt}])
            except Exception as exc:                      # noqa: BLE001
                logger.warning("L1[%s] 第 %d 轮调用失败: %s", bid, round_no + 1,
                               str(exc)[:120])
                break
            calls += 1
            accepted, failures, _how = parse_l1_items(
                text or "", {m.id for m in pending}, pool)
            rejected += len(failures)
            for it in accepted:
                items[it.id] = it                      # 同一 id 重发 → 覆盖
            missing = [m for m in pending if m.id not in items]
            # 下一轮照本轮的被拒原因改(没给原因的条目也照旧重发,只是没有原因可依)
            last_failures = failures
            if not missing:
                break
            pending = missing                           # 下一轮**只补缺的**
            if round_no == max_repairs:
                break
            with report_lock:
                stats["repairs"] += 1
        # ★★ **部分复用的批必须把 `known` 一起带出去**(2026-09-28 修,实测抓到的真 bug)。
        #    此前这里只返回新标的 `items`,于是**这一批里已复用的条目凭空消失**:
        #    全窗实测(1,346 条,库里已有 1,344 行标签)复用轮因此
        #    **丢掉 48 条** → 覆盖率 0.9985 → **0.9643**、事件簇 768→736、
        #    灯命中 229→**223** —— 也就是"复用"会改灯,正是它最不该改的东西。
        #    ⚠️ 触发条件是"**部分**复用"(整批复用走上面的早返回,没有这个问题),
        #    而这恰恰是最常见的形态:库里大部分有、少数几条要重标。
        merged: dict[int, LabelItem] = {it.id: it for it in known}
        merged.update(items)              # 同 id 以新标的为准(重发语义)
        with report_lock:
            stats["calls"] += calls
            stats["rejected"] += rejected
            # ⚠️ 复用计数要在**这里**加 `known`:上面的 `items` 只含新标的条目,
            #    用它去数复用会恒为 0(实测少了 48,与丢条数是同一个 bug 的两面)。
            stats["reused"] += len(known)
        # 停法:调用成功过 → `finalized`(覆盖率检查再把"漏条"归因成
        # `finalized_but_incomplete`);一次都没成 → `output_invalid`。
        if not items:
            stop = STOP_OUTPUT_INVALID if calls else STOP_SKIPPED
        else:
            stop = STOP_FINALIZED
        return (BatchResult(batch_id=bid, processed_ids=sorted(merged),
                            items=list(merged.values()), stop_reason=stop,
                            degraded=stop != STOP_FINALIZED,
                            input_ids=sorted(input_ids)), calls)

    conc = max(1, int(concurrency if concurrency is not None
                      else (a.get("l1_concurrency", DEFAULT_L1_CONCURRENCY)
                            or DEFAULT_L1_CONCURRENCY)))
    reported = 0

    def _flush() -> None:
        nonlocal reported
        if on_wave is None or reported >= len(results):
            return
        todo = results[reported:]
        reported = len(results)
        try:
            on_wave(list(todo))
        except Exception:                                 # noqa: BLE001
            logger.warning("L1 按波落库失败(%d 批),终局会重试", len(todo),
                           exc_info=True)

    pool_ex = (ThreadPoolExecutor(max_workers=conc, thread_name_prefix="news-l1")
               if conc > 1 else None)
    try:
        nxt = 1
        while nxt <= len(batches):
            wave = [(i, batches[i - 1])
                    for i in range(nxt, min(nxt + conc, len(batches) + 1))]
            nxt += len(wave)
            if pool_ex is None:
                got = [_one(i, chunk) for i, chunk in wave]
            else:
                got = list(pool_ex.map(lambda ic: _one(*ic), wave))
            for res, n_calls in got:
                results.append(res)
                calls_by_batch[res.batch_id] = n_calls
            _flush()
    finally:
        _flush()
        if pool_ex is not None:
            pool_ex.shutdown(wait=True)

    processed = {i for r in results for i in r.processed_ids}
    t1 = datetime.now()
    report = {
        "run_id": run_id,
        "mode": "l1_fixed",
        "started_at": t0.isoformat(timespec="seconds"),
        "finished_at": t1.isoformat(timespec="seconds"),
        "raw_count": len(raw),
        "input_count": len(msgs),
        "skipped_no_id": skipped_no_id,
        "batches_total": len(batches),
        "batches_finalized": sum(1 for r in results
                                 if r.stop_reason == STOP_FINALIZED),
        "steps_used": stats["calls"],          # L1 无"步"概念:步 == 调用
        "max_steps_hit": False,
        "calls_total": stats["calls"],
        "calls_by_batch": calls_by_batch,
        "rejected_calls": stats["rejected"],
        "l1_repairs": stats["repairs"],
        "reused_count": stats["reused"],
        "reused_batches": stats["reused_batches"],
        "critique_runs": 0,
        "critique_fixes": 0,
        "processed_count": len(processed),
        "stop_reasons": {r.batch_id: r.stop_reason for r in results},
        "degraded": any(r.degraded for r in results),
        "pinned_models": [f"{p}/{m}" for p, m in pinned],
        # ★ **本轮实际用的是哪个模型**(2026-09-28)。跨轮比较必须能按它分组 ——
        #   否则"灯变了"分不清是"风险变了"还是"换模型了"(实测 severity 一致率仅 13%)。
        "l1_model": f"{chosen[0]}/{chosen[1]}" if chosen else "",
        # 预检结论(选定/失败原因)。灰灯时这句话就是"为什么没标成"的第一现场。
        "l1_preflight": pre_note,
    }
    if trace is not None:
        trace.event("run_end", **{k: v for k, v in report.items()
                                  if k != "stop_reasons"})
    logger.info("L1 run %s:%d 条 / %d 批,调用 %d 次(补发 %d),覆盖 %d 条,降级=%s",
                run_id, len(msgs), len(batches), report["calls_total"],
                report["l1_repairs"], report["processed_count"], report["degraded"])
    return L1Run(run_id=run_id, batches=results, report=report,
                 trace_path=str(trace.path) if trace is not None else "")
