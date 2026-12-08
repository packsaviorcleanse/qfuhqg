# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""strategy_live:把用户自己的 NL2Strat 策略接进盘中做确定性执行判定。

方案:`docs/NL2Strat接入盘中-方案.md`。本模块是该方案 M1 的实现。

设计要点(每条都对应方案里的一节):

1. **不发明策略,只执行规则树**(§0/§3)。NL2Strat 的产物 `Draft.tree` 已是
   `strategy_v2` 引擎的配置;这里做的是「用同一台引擎在今天的盘面上跑一遍」,
   而不是把策略翻译成盘中规则。两边共用 `_series_table` + `_CONDS`,
   **一个条件处理器都不复制**(三值判定只加一层包装,不重写 27 个 handler)。

2. **无状态重放**(§4.3)。历史部分调用 `strategy_v2.evaluate_bar` **原样**
   ——必须与回测逐根同语义,否则重放出的 `fired_*`/`since_*`/`anchor_peak`
   会与用户回测时看到的对不上。账户相关量(`anchor_cost`/持仓股数)才用
   `holdings` 真实值注入。250 根 bar 的纯 Python 重放是毫秒级,故不建
   跨日状态表(方案 M4 可选)。

3. **三值判定 True/False/UNKNOWN**(§4.2)。`vol_ratio_*` 的分子在回测里是
   **全天量**、在盘中是**累计量**,直接沿用会系统性漏报买点。命中这类条件
   记 UNKNOWN,并按 Kleene 逻辑传播;**UNKNOWN 绝不降级为 False**
   (那会漏报卖出信号 = 真实亏损方向,方案 §4.2 铁律)。

4. **只注入事实,绝不注入判断**(§11 铁律)。系统读现价/真实成本/持仓股数/
   序列/用户自己的规则树,不评价策略好坏、不改参数、不替用户决定买卖。
   触发判定零 LLM;LLM 只在"为什么"层面扩写,输入里本段是"程序输出"。

5. **价位档位不由本模块产生**。`anchors`(突破/回踩/减仓/止损四档)全部沿用
   `param_anchors` 的结果,本模块只改 `state_word`/`scenario`/`category`/
   结论卡。这样 `param_anchors` 的七条不变量(校验 V7)天然成立,不需要
   重新校验——档位是"身份词+价位+位源+动词白名单"四元组,不该由执行层重建。
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field

import pandas as pd

from backtest_engine import main as _engine_main
from backtest_engine.core import strategy_v2 as _sv2
from backtest_engine.core.broker_v2 import PositionLayers

from ..nl2strat.contracts import Draft
from ..nl2strat.plain import (KIND_LABELS, action_plain, cond_list_of, cond_plain,
                             ref_cn)

logger = logging.getLogger(__name__)

#: 重放窗口。250 根覆盖 `low250_close`/`low250` 的 min_periods=60 与
#: `peak120`(min_periods=30),并让 `days_since{fired_*}` 有足够历史。
REPLAY_BARS = 250

#: 盘中判定不了的条件(全日量口径,§4.2)。命中即 UNKNOWN,不降级 False。
VOLUME_CONDS = frozenset({"vol_ratio_above", "vol_ratio_below"})

#: 建议来源(写入 advice_archive.source,方案 §7.2)
SOURCE_BUILTIN = "builtin"
SOURCE_USER = "user_strategy"

#: 用户策略下的状态词。**刻意不复用内置五级场景词表**——内置词表是
#: 《交易系统设计》C5' 的封闭白名单,复用会让"用户策略触发"被误读成
#: "系统判定为右侧初现",两者语义完全不同。
SW_TRIGGER_BUY = "你的规则:买入触发"
SW_TRIGGER_SELL = "你的规则:清仓触发"
SW_TRIGGER_BLOCKED = "你的规则:触发但无法成交"
SW_UNKNOWN = "你的规则:无法判定"
SW_IDLE = "你的规则:未触发"

SCENARIO_USER = "按你连接的策略"

#: 建议类别必须落在 intraday_engine.CATEGORY_DIRECTION 的白名单里
#: (replaysim.py:184 按它取方向做内置策略回测统计)。
CAT_BUY = "买入"
CAT_SELL = "清仓"
CAT_UNKNOWN = "等待确认"
CAT_IDLE = "观望"

#: signal id → fragment id。`Draft.from_entries` 强制生成 `sid_<fragment_id>`,
#: 重名时追加 `_2`(见 contracts.py 的 `_unique_signal_id`),故尾部数字要吃掉。
#: **建议文案必须回显用户原话而不是渲染后的条件白话**——「你的规则『跌破成本8%清仓』」
#: 比「你的规则『收盘≤持仓成本×0.92』」可辨认得多,这是纪律执行器唯一能拿出来的
#: 辨识度来源(用户扫一眼就知道系统读的是自己写的那句话)。
_SID_FRAG_RE = re.compile(r"^sid_(.+?)(?:_\d+)?$")


@dataclass
class Binding:
    """一条「标的 → 策略」绑定。"""

    symbol: str
    source: str = SOURCE_USER
    run_id: str = ""
    yaml_hash: str = ""
    label: str = ""
    rule_texts: list[str] = field(default_factory=list)
    metrics: dict = field(default_factory=dict)
    confirmed_at: str = ""
    status: str = "active"

    @property
    def active(self) -> bool:
        return self.status == "active"


@dataclass
class Verdict:
    """今日判定结果(纯数据,不含展示文案以外的东西)。"""

    tri: bool | None                 # True=触发 / False=未触发 / None=无法判定
    signal_id: str = ""              # 命中的 signal id(sid_<fragment_id>)
    action: dict = field(default_factory=dict)
    kind: str = "entry"              # FRAGMENT_KINDS,决定状态词/类别/白话标签
    plain: str = ""                  # 该信号的白话(条件 → 动作)
    text: str = ""                   # 用户原话片段(优先,取不到回落 plain)
    trigger_price: float | None = None   # 触发价位(可算则给,如成本×multiplier)
    price_src: str = ""              # 价位来源说明(如"按你的持仓成本")
    unknown_why: str = ""            # UNKNOWN 的原因(白话)
    #: 绑定指向的策略已被改过(§7.1 yaml_hash 失配)→ 拒绝执行并要求重新接入。
    stale: bool = False
    #: 交易状态受阻方向:''可成交 / 'buy' 买不进 / 'sell' 卖不掉 / 'both' 停牌
    blocked: str = ""
    blocked_why: str = ""
    #: 该策略**全部**信号的触发条件白话。未触发时 sig 为 None、拿不到具体规则,
    #: 若不给这个,建议就会退化成"（规则文本未取到）"这种占位串(实测漏到过前端),
    #: 而"没触发"对用户是个黑盒——列出在盯什么条件才有信息量。
    watched: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


@dataclass
class Override:
    """接管结果。`anchors` 原样透传(见模块 docstring 第 5 点)。"""

    source: str
    label: str
    run_id: str
    state: dict
    anchors: dict
    catalyst: dict
    card: dict
    verdict: Verdict
    rules_md: str = ""


# ====================================================================== 风控底座
#
# 方案 §10:个股风控里已验证的 R3/R4「破位」规则,下沉为 ETF 的风控底座。
# **它不是新机制**——R3/R4 本来就是 `_CONDS` 里的 `close_below_rolling`
# (stock_risk.py:170-174),而 `low20_close`/`low250_close` 本来就是
# `_series_table` 的两列(main.py:198-199)。所以底座 = 一棵内置 nl2strat 树,
# 与用户策略走同一个求值器、同一张序列表。

#: 底座规则集。**顺序即严重度**(R4 近250日低在前),与 `evaluate_bar`
#: 「首个成立者胜出」一致——两只都成立时要报更严重的那个。
#: ⚠️ 口径:`low20_close`/`low250_close` 是**最低收盘**且**不含当日**
#: (`cl.shift(1).rolling(...)`)。而 ETF 关键价位表里的「近20日低」是
#: `param_anchors` 的 `recent_low`(**最低价**、含当日)。两者数值本就不同,
#: 所以文案必须各自说清口径(见 FLOOR_RULES),不许混用同一个说法。
FLOOR_TREE: dict = {
    "name": "risk_floor",
    "accounts": {"full_cash": 100000, "full_allocation": 0.95},
    "layers": {"anchor": 100.0}, "series": {}, "indicators": [],
    "signals": [
        {"id": "rf_r4", "type": "and",
         "conds": [{"type": "close_below_rolling", "ref": "low250_close"}],
         "action": {"sell": "clear_anchor"}},
        {"id": "rf_r3", "type": "and",
         "conds": [{"type": "close_below_rolling", "ref": "low20_close"}],
         "action": {"sell": "clear_anchor"}},
    ],
}

#: signal id → (白话, 风险档, 序列名)。文案带口径,避免与内置档位表混淆。
FLOOR_RULES = {
    "rf_r4": ("跌破近250日最低收盘", "严重", "low250_close"),
    "rf_r3": ("跌破近20日最低收盘", "风险", "low20_close"),
}

#: 底座只对 ETF 生效。个股本来就有 R3/R4 风控状态机(todo_0928.md:11-14 的
#: 域划分:个股做保命风控、ETF 保留进攻性),再叠一层就是重复否决。
FLOOR_ETF_ONLY_NOTE = "风控底座只对 ETF 生效;个股已有独立的风险监控"


def floor_applies(code: str) -> bool:
    try:
        from ..fetchers.stock_qt import stock_type

        return stock_type(str(code).split(".")[0]) == "etf"
    except Exception:  # noqa: BLE001
        return False


@dataclass
class Floor:
    """风控底座判定结果。`fired=False` 表示一切正常,调用方直接忽略。"""

    fired: bool
    tri: bool | None = None
    signal_id: str = ""
    rule: str = ""
    level: str = ""              # 风险 / 严重
    ref: str = ""
    threshold: float | None = None
    reason: str = ""             # UNKNOWN 的原因
    threshold_note: str = ""     # 口径说明

    @property
    def label(self) -> str:
        return f"风控底座:{self.rule}" if self.fired else ""


def evaluate_risk_floor(code: str, facts: dict, now) -> Floor | None:
    """底座判定。**任何异常 → None**(静默不干预),与用户策略同一条纪律。"""
    if not floor_applies(code):
        return None
    try:
        return _floor_eval(code, facts, now)
    except Exception as exc:  # noqa: BLE001
        logger.warning("风控底座判定失败(%s),不干预: %s", code, exc)
        return None


def _floor_eval(code: str, facts: dict, now) -> Floor | None:
    spot = _spot(facts)
    price = spot.get("price")
    if price is None:
        return None
    today = now.strftime("%Y-%m-%d")
    df = _daily_with_today(code, float(price), spot.get("high"), spot.get("low"),
                           today)
    if df is None or len(df) < 30:
        return None
    table = _engine_main._series_table(df)
    layers = PositionLayers()          # 底座与用户持仓无关
    state: dict = {"halted": False, "break_level": None}
    i = len(df) - 1
    series = _series_at({n: table[n].tolist() for n in table.columns}, i,
                        state, layers)
    ctx = {"date": today, "open": float(df["open"].iloc[i]),
           "close": float(price), "volume": None,
           "series": series, "state": state, "layers": layers,
           "anchor_cost": 0.0}
    # 底座不需要 250 根重放:两个条件都是纯价格型,无 days_since/after_signal
    # /layers_held 这类跨日状态依赖(与用户策略的差别就在这里)。
    sig, tri = _eval_today(FLOOR_TREE, ctx)
    if sig is None:
        return Floor(fired=False, tri=bool(tri))
    sid = str(sig.get("id") or "")
    rule, level, ref = FLOOR_RULES.get(sid, (sid, "风险", ""))
    raw = series.get(ref)
    th = None if raw is None else round(float(raw), 3)
    note = ("底座用「最低收盘」口径且不含当日，与上方关键价位表的「近20日低」"
            "（最低价、含当日）不是同一个数")
    if tri is None:
        return Floor(fired=False, tri=None, signal_id=sid, rule=rule, level=level,
                     ref=ref, threshold=th,
                     reason="底座条件需要完整收盘数据", threshold_note=note)
    return Floor(fired=True, tri=bool(tri), signal_id=sid, rule=rule, level=level,
                 ref=ref, threshold=th, threshold_note=note)


# ============================================================== 强度阶梯与裁决
#
# 方案 §10.3/§10.4。三档:
#   L0 纯提示 —— 命中就展示风险行,**不改变建议**
#   L1 否决新增 —— 命中则禁止「买入/加仓」类建议;**卖出类一律照常**(D7)
#   L2 强制减仓 —— 命中则把建议改成减仓/清仓(后置,默认关)
# 裁决对象是**方向**(category/card),所以必须放在 category/card 定下来之后。

LEVEL_PROMPT = 0
LEVEL_BLOCK_ADD = 1
LEVEL_FORCE_SELL = 2

#: 会被 L1 否决的方向(只管"进",不管"出"——D7 的落点)
UP_CATEGORIES = frozenset({"买入", "加仓", "试多", "回补"})
DOWN_CATEGORIES = frozenset({"减仓", "砍仓", "清仓"})

SW_FLOOR_BLOCK = "风控底座:禁止新增"
SW_FLOOR_SELL = "风控底座:建议减仓"


@dataclass
class Gate:
    """裁决结果。字段与输入同形,调用方无条件接收即可。"""

    category: str
    card: dict
    state: dict
    active: bool = False          # 底座是否命中
    level: str = ""               # 命中的风险档(风险/严重)
    blocked_add: bool = False
    forced_sell: bool = False
    conflict: str = ""            # 与用户策略的冲突摊开文案
    note: str = ""                # L0/L1 展示用的风险行
    threshold_note: str = ""


def apply_floor_gate(category: str, card: dict, state: dict, floor: Floor | None,
                     user_label: str = "", level: int = LEVEL_BLOCK_ADD) -> Gate:
    """在 category/card 定下来之后,对**方向**做风控底座裁决。

    `user_label` 非空表示当前方向来自用户连接的策略——此时若被否决,必须
    **把冲突原样摊开**(方案 §10.4):系统不裁决"要不要听用户的",只陈述
    "你的规则想做什么 + 底座在报什么",由用户自己决定。
    """
    new_state = dict(state or {})
    new_card = dict(card or {})
    if floor is None or not floor.fired:
        return Gate(category=category, card=new_card, state=new_state,
                    threshold_note=(floor.threshold_note if floor else ""))

    conflict = ""          # 只有"用户策略与底座冲突"时才填;别在末尾引用未赋值
    note = (f"{floor.label}（{floor.threshold:.3f}）" if floor.threshold is not None
            else floor.label)

    # ---- L1:否决新增。卖出/观望/持有一律不动(D7)----
    if level >= LEVEL_BLOCK_ADD and category in UP_CATEGORIES:
        if user_label:
            conflict = (f"你的策略「{user_label}」想在当前方向上加仓，"
                        f"但{note}。这两条规则冲突了，由你决定要不要执行。")
            core = f"{note}，已暂停新增"
        else:
            conflict = ""
            core = f"{note}，已暂停新增"
        new_card["one_sentence"] = core
        new_card["signal_type"] = "等待确认"
        new_card["trigger"] = {}
        new_card["invalidation"] = {}
        new_state["state_word"] = SW_FLOOR_BLOCK
        return Gate(category="等待确认", card=new_card, state=new_state,
                    active=True, level=floor.level, blocked_add=True,
                    conflict=conflict, note=note,
                    threshold_note=floor.threshold_note)

    # ---- L2:强制减仓(默认关;开启即等于系统替用户做卖出决定)----
    if level >= LEVEL_FORCE_SELL and category not in DOWN_CATEGORIES:
        core = f"{note}，建议先减仓保住本金"
        new_card["one_sentence"] = core
        new_card["signal_type"] = "减仓"
        new_state["state_word"] = SW_FLOOR_SELL
        return Gate(category="减仓", card=new_card, state=new_state,
                    active=True, level=floor.level, forced_sell=True,
                    note=note, threshold_note=floor.threshold_note)

    # ---- L0 及其余情况:只展示,不改方向 ----
    new_state["state_word"] = new_state.get("state_word") or SW_FLOOR_BLOCK
    return Gate(category=category, card=new_card, state=new_state,
                active=True, level=floor.level, note=note,
                conflict=conflict if level >= LEVEL_BLOCK_ADD else "",
                threshold_note=floor.threshold_note)


def floor_level_of(cfg) -> int:
    """强度档位。缺省 L1;L2 必须用户在 settings.local.yaml 显式打开。"""
    try:
        v = cfg.get("intraday", "risk_floor_level", default=LEVEL_BLOCK_ADD)
        return max(LEVEL_PROMPT, min(LEVEL_FORCE_SELL, int(v)))
    except Exception:  # noqa: BLE001
        return LEVEL_BLOCK_ADD


def floor_enabled(cfg) -> bool:
    try:
        return bool(cfg.get("intraday", "risk_floor_enabled", default=True))
    except Exception:  # noqa: BLE001
        return True


def floor_note_md(gate: Gate) -> str:
    """底座风险行的 markdown(进 advice_md 与 rules 段;LLM 不得改写)。"""
    if not gate.active:
        return ""
    out = [f"> 风控底座生效：{gate.note}"
           + (f"（{gate.level}）" if gate.level else "")]
    if gate.blocked_add:
        out.append("> 已暂停新增买入/加仓；卖出类操作不受影响")
    if gate.forced_sell:
        out.append("> 建议已按底座改为减仓")
    if gate.conflict:
        out.append(f"> {gate.conflict}")
    if gate.threshold_note:
        out.append(f"> {gate.threshold_note}")
    return "\n".join(out) + "\n"


# ====================================================================== 绑定读写

def load_binding(code: str) -> Binding | None:
    """读某标的的生效绑定。无绑定 / 读取失败 → None(调用方走内置规则)。"""
    try:
        from ..db import connect

        conn = connect()
        try:
            row = conn.execute(
                "SELECT symbol, source, run_id, yaml_hash, label, rule_texts,"
                " metrics_json, confirmed_at, status FROM strategy_binding"
                " WHERE symbol = ?", (str(code),)).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        return Binding(
            symbol=str(row["symbol"]), source=str(row["source"] or SOURCE_USER),
            run_id=str(row["run_id"] or ""), yaml_hash=str(row["yaml_hash"] or ""),
            label=str(row["label"] or ""), rule_texts=_loads(row["rule_texts"]),
            metrics=_loads(row["metrics_json"]) or {},
            confirmed_at=str(row["confirmed_at"] or ""),
            status=str(row["status"] or "active"),
        )
    except Exception as exc:  # noqa: BLE001 —— 绑定读失败绝不能阻断盘中快照
        logger.warning("策略绑定读取失败(%s): %s", code, exc)
        return None


def save_binding(code: str, run_id: str, confirmed: bool) -> tuple[Binding | None, str]:
    """建立/覆盖绑定。`confirmed=False` 直接拒绝(登记模式:D5 强制显式确认)。

    返回 (binding, error)。error 非空即拒绝原因。
    """
    code = str(code).split(".")[0]
    if not confirmed:
        return None, "需要先确认回测指标再接入"
    tree = load_strategy_tree(run_id)
    if tree is None:
        return None, "找不到这次运行的策略文件,无法接入"
    draft = Draft(tree=tree)
    frags = _fragments_of(run_id)
    label = _label_of(frags, tree)
    binding = Binding(symbol=code, source=SOURCE_USER, run_id=str(run_id),
                      yaml_hash=draft.yaml_hash(), label=label,
                      rule_texts=[f.get("text", "") for f in frags if f.get("text")],
                      metrics=_metrics_of(run_id))
    try:
        from ..db import connect, init_db

        conn = connect()
        init_db(conn)
        try:
            conn.execute(
                "INSERT INTO strategy_binding (symbol, source, run_id, yaml_hash,"
                " label, rule_texts, metrics_json, confirmed_at, status,"
                " created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,datetime('now','localtime'),'active',"
                "          datetime('now','localtime'),datetime('now','localtime'))"
                " ON CONFLICT(symbol) DO UPDATE SET source=excluded.source,"
                " run_id=excluded.run_id, yaml_hash=excluded.yaml_hash,"
                " label=excluded.label, rule_texts=excluded.rule_texts,"
                " metrics_json=excluded.metrics_json,"
                " confirmed_at=excluded.confirmed_at, status='active',"
                " updated_at=datetime('now','localtime')",
                (code, binding.source, binding.run_id, binding.yaml_hash,
                 binding.label, json.dumps(binding.rule_texts, ensure_ascii=False),
                 json.dumps(binding.metrics, ensure_ascii=False)))
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        logger.warning("策略绑定写入失败(%s): %s", code, exc)
        return None, f"写入失败:{exc}"
    return binding, ""


def delete_binding(code: str) -> bool:
    """断开绑定(回落内置规则)。返回是否确实删掉了一条。"""
    try:
        from ..db import connect

        conn = connect()
        try:
            cur = conn.execute("DELETE FROM strategy_binding WHERE symbol = ?",
                               (str(code).split(".")[0],))
            conn.commit()
            return bool(cur.rowcount)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        logger.warning("策略绑定删除失败(%s): %s", code, exc)
        return False


def load_strategy_tree(run_id: str) -> dict | None:
    """从 nl2strat_run 读策略 YAML 并解析成树。"""
    if not run_id:
        return None
    try:
        import yaml

        from ..db import connect

        conn = connect()
        try:
            row = conn.execute(
                "SELECT yaml_text FROM nl2strat_run WHERE run_id = ?",
                (str(run_id),)).fetchone()
        finally:
            conn.close()
        if row is None or not (row["yaml_text"] or "").strip():
            return None
        tree = yaml.safe_load(row["yaml_text"])
        return tree if isinstance(tree, dict) and tree.get("signals") else None
    except Exception as exc:  # noqa: BLE001
        logger.warning("策略文件读取失败(%s): %s", run_id, exc)
        return None


def binding_matches_current_yaml(binding: Binding) -> bool:
    """绑定是否仍与 run 里的策略一致(方案 §7.1 `yaml_hash` 防张冠李戴)。

    用户在策略 tab「改一下」会产生新 run;若 binding 还指着旧 run,盘中就会
    拿旧理解执行新策略 —— 这是最危险的静默失配,必须挡住。
    """
    tree = load_strategy_tree(binding.run_id)
    if tree is None:
        return False
    return Draft(tree=tree).yaml_hash() == binding.yaml_hash


# ====================================================================== 取数与重放

def _daily_with_today(code: str, price: float, high: float | None,
                      low: float | None, today: str):
    """日线 DataFrame,把今日换成「现价合成 bar」。

    - 腾讯日线可能已含今日行(新浪补过),**必须先剥掉**再用合成行替换:
      否则会把未走完的 bar 当收盘价参与重放,污染 `prev_close`/`low20_close`
      等序列(同 stock_risk.py:383-385 的盘中口径)。
    - 今日 volume 置 NaN:`vol20`/`vol5` 都是 `shift(1)`,不受今日影响;
      而依赖今日量的条件在盘中一律 UNKNOWN(§4.2),本来就取不到这个值。
    """
    df = _daily_source(code)
    if df is None or len(df) == 0:
        return None
    df = df[df["trade_date"] < today].reset_index(drop=True)
    if len(df) == 0:
        return None
    row = {"symbol": code, "trade_date": today, "open": float(price),
           "high": float(high if high is not None else price),
           "low": float(low if low is not None else price),
           "close": float(price), "volume": float("nan")}
    return pd.concat([df, pd.DataFrame([row])], ignore_index=True)


def _daily_source(code: str):
    """按标的类型分流日线源(方案 §12 M2)。

    - ETF: `fetchers.etf_kline.fetch_daily`(腾讯 qfq,自动补当日 bar)
    - 个股: `backtest_engine.stock_fetch.ensure_stock_cache`(腾讯 qfq,落
      `data/kline_cache/{code}_daily.csv`)。**必须走这条**,因为
      `stock_risk` 的全部规则基线都建立在这个缓存的口径上——用 ETF 的
      取数器取个股会得到另一套 qfq 因子,同一个"破20日低"算出来不是
      一个数(方案 §10.2 口径统一铁律)。

    两列集合(trade_date/open/high/low/close/volume)一致,故下游
    `_series_table` / 重放 / 判定三段代码完全共用。
    """
    code = str(code).split(".")[0]
    try:
        from ..fetchers.stock_qt import stock_type

        if stock_type(code) == "stock":
            from backtest_engine.stock_fetch import ensure_stock_cache

            df = ensure_stock_cache(code, start="2019-07-01")
            # ⚠️ 个股取不到就返回 None(回落内置),**绝不能退回 ETF 取数器**:
            # 两者的 qfq 因子不同,拿不到正确的个股序列时宁可不算,
            # 也不能用另一套口径算出"另一个破20日低"(方案 §10.2 口径统一铁律)。
            return df if df is not None and len(df) else None
    except Exception as exc:  # noqa: BLE001
        logger.warning("个股日线缓存补拉失败(%s): %s", code, exc)
        return None
    from ..fetchers.etf_kline import fetch_daily

    return fetch_daily(code, "2023-01-01", "2030-12-31")


def _spot(facts: dict) -> dict:
    """从 facts 抽出 (现价/日内高低) 与交易状态。

    两条路径的 facts 形状完全不同:
    - ETF: `facts["etf"]["minute"]["price"]` 等(见 intraday._asset_facts)
    - 个股: stock_risk 的 ctx **平铺在 facts 顶层**,且多出涨跌停/停牌字段

    这里归一成一份,让判定层对两条路径完全无感。
    """
    etf = facts.get("etf")
    if isinstance(etf, dict):
        mn = etf.get("minute") or {}
        return {"price": mn.get("price") or etf.get("price"),
                "high": mn.get("high"), "low": mn.get("low"),
                "name": str(etf.get("name") or ""), "kind": "etf",
                "suspended": False, "at_limit_up": False,
                "at_limit_down": False}
    price = facts.get("price")
    if price is None:
        return {}
    return {"price": price, "high": facts.get("high"), "low": facts.get("low"),
            "name": str(facts.get("name") or ""), "kind": "stock",
            "suspended": bool(facts.get("suspended")),
            "at_limit_up": bool(facts.get("at_limit_up")),
            "at_limit_down": bool(facts.get("at_limit_down"))}


#: 交易状态 → (受阻方向, 白话原因)。方向 ''=可成交, 'buy'/'sell'/'both'。
#: 这是回测看不见的那道约束(方案 §13.1):单标的回测走 broker_v2,买入永远成交、
#: 卖出永远成交(无涨跌停拒单/顺延),所以「突破前高买入」这类信号在回测里
#: 假设总能买到——而突破日恰恰最常涨停。**回测看不见约束,实盘看得见**,
#: 这正是纪律执行器比通用策略多出来的那一句话。
def _tradability(spot: dict) -> tuple[str, str]:
    if spot.get("suspended"):
        return "both", "今天停牌,无法成交"
    if spot.get("at_limit_up"):
        return "buy", "今天涨停,买不进"
    if spot.get("at_limit_down"):
        return "sell", "今天跌停,卖不掉,按你的策略顺延到下一个可交易日"
    return "", ""


def _layers_from_holding(holding: dict | None, code: str) -> PositionLayers:
    """按标的真实持仓造 anchor 层(P0 单层,方案 §4.4)。

    用真实的 `PositionLayers` 而不是自造 shim:条件处理器读的是
    `.anchor` / `.anchor_cost` / `.shares()`,复用真类可避免接口漂移。
    """
    layers = PositionLayers()
    for h in ((holding or {}).get("holdings") or []):
        if str(h.get("symbol", "")).split(".")[0] == str(code):
            layers.anchor = int(h.get("quantity") or 0)
            layers.anchor_cost = float(h.get("cost") or 0.0)
            break
    return layers


def _replay(tree: dict, df: pd.DataFrame, table: pd.DataFrame,
            layers: PositionLayers) -> dict:
    """逐根重放**今日之前**的 bar,产出 settled 状态。

    用 `strategy_v2.evaluate_bar` 原样求值(2 值)——历史 bar 是已收盘的,
    量能口径完整;必须与回测同语义,否则 `fired_*`/`since_*` 对不上用户
    回测时看到的结果。`halt_add` 也照实生效(卖出信号不受 halted 门控,
    见 strategy_v2.py:274-275),`halted` 为真时在 notes 里说明。
    """
    state: dict = {"halted": False, "break_level": None}
    cols = {name: table[name].tolist() for name in table.columns}
    n = len(df) - 1                      # 不含今日
    for i in range(max(0, n - REPLAY_BARS), n):
        series = _series_at(cols, i, state, layers)
        _advance_state(state, layers)
        ctx = {"date": str(df["trade_date"].iloc[i]),
               "open": float(df["open"].iloc[i]),
               "close": float(df["close"].iloc[i]),
               "volume": float(df["volume"].iloc[i]),
               "series": series, "state": state, "layers": layers,
               "anchor_cost": layers.anchor_cost}
        fired = _sv2.evaluate_bar(tree, ctx)
        if fired:
            _apply_fired_state(state, fired[0], float(ctx["close"]),
                               series.get("peak120"))
    return state


def _series_at(cols: dict, i: int, state: dict, layers: PositionLayers) -> dict:
    out: dict = {}
    for name, vals in cols.items():
        v = vals[i]
        out[name] = None if v is None or pd.isna(v) else float(v)
    out["entry_break_level"] = state.get("break_level")
    out["anchor_cost"] = layers.anchor_cost
    return out


def _advance_state(state: dict, layers: PositionLayers) -> None:
    """持仓天数与 since_* 递增(与 main.py:270-276 同序,须在组 ctx 之前)。"""
    state["anchor_hold"] = (state.get("anchor_hold", 0) + 1) \
        if layers.anchor > 0 else 0
    for k in list(state):
        if k.startswith("since_"):
            state[k] += 1


def _apply_fired_state(state: dict, sig: dict, close: float,
                       peak: float | None) -> None:
    sid = str(sig.get("id") or "")
    state[f"since_{sid}"] = 0
    state[f"fired_{sid}"] = True
    if sid == "right_initial":
        state["halted"] = False
        state["break_level"] = state.get("_prev20_high")
    elif sid == "anchor_entry":
        state["anchor_peak"] = peak
        state["anchor_entry_close"] = close
    elif sig.get("halt_add"):
        state["halted"] = True
    state.pop("_prev20_high", None)


# ====================================================================== 三值判定

def _eval_cond_tri(ctx: dict, cond: dict) -> bool | None:
    """单条件三值求值。**不复制 27 个 handler**,只在两个量能条件上加拦截。"""
    t = str(cond.get("type") or "")
    if t in ("and", "or"):
        vals = [_eval_cond_tri(ctx, c) for c in (cond.get("conds") or [])
                if isinstance(c, dict)]
        if t == "and":
            if False in vals:
                return False          # 有一项明确不满足 → 确定不满足
            return True if vals and all(v is True for v in vals) else None
        if True in vals:
            return True
        return False if vals and all(v is False for v in vals) else None
    if t in VOLUME_CONDS:
        return None                 # §4.2:盘中定不了,且不得降级为 False
    fn = _sv2._CONDS.get(t)          # noqa: SLF001 —— 单一事实源就是要读它
    if fn is None:
        raise _sv2.StrategyError(f"未知条件类型: {t}")
    return bool(fn(ctx, cond))


def _eval_today(tree: dict, ctx: dict) -> tuple[dict | None, bool | None]:
    """按 YAML 顺序找第一个"条件成立"的信号;返回 (signal, tri)。

    与 `evaluate_bar` 同序同 halt 门控,区别只在值域是三值:
    - 条件明确不满足 → 继续看下一个信号(同引擎语义)
    - 条件成立或无法判定 → **停在这里**。无法判定不能当作不满足继续往下找,
      否则后面那条本来满足的规则会被前面的 UNKNOWN 吃掉。
    """
    halted = bool(ctx["state"].get("halted"))
    for sig in tree.get("signals") or []:
        if halted and "buy" in (sig.get("action") or {}) \
                and sig.get("id") not in ("right_initial", "anchor_entry"):
            continue
        tri = _eval_cond_tri(ctx, {"type": "and", "conds": cond_list_of(sig)})
        if tri is False:
            continue
        return sig, tri
    return None, False


# ====================================================================== 规则呈现

def _fragments_of(run_id: str) -> list[dict]:
    try:
        from ..db import connect

        conn = connect()
        try:
            row = conn.execute(
                "SELECT intent_json FROM nl2strat_run WHERE run_id = ?",
                (str(run_id),)).fetchone()
        finally:
            conn.close()
        if row is None or not (row["intent_json"] or "").strip():
            return []
        spec = json.loads(row["intent_json"])
        frs = spec.get("fragments") if isinstance(spec, dict) else None
        return [f for f in (frs or []) if isinstance(f, dict)]
    except Exception as exc:  # noqa: BLE001
        logger.warning("策略片段读取失败(%s): %s", run_id, exc)
        return []


def _metrics_of(run_id: str) -> dict:
    try:
        from ..db import connect

        conn = connect()
        try:
            row = conn.execute(
                "SELECT metrics_json FROM nl2strat_run WHERE run_id = ?",
                (str(run_id),)).fetchone()
        finally:
            conn.close()
        return (json.loads(row["metrics_json"]) if row and row["metrics_json"]
                else {}) or {}
    except Exception:  # noqa: BLE001
        return {}


def _label_of(fragments: list[dict], tree: dict) -> str:
    """用户可见名:优先第一条规则原话(那是用户自己的话,最有辨识度)。"""
    for f in fragments:
        t = str(f.get("text") or "").strip()
        if t:
            return t[:16] + ("…" if len(t) > 16 else "")
    for sig in (tree.get("signals") or [])[:1]:
        p = _signal_plain(sig, {})
        if p:
            return p[:16] + ("…" if len(p) > 16 else "")
    return "我的策略"


def _signal_plain(sig: dict, frag_of: dict, frags: list[dict] | None = None) -> str:
    """信号 → 白话「条件 → 动作」。全部来自规则树,零推断(§11 铁律)。"""
    by_id = {str(f.get("fragment_id")): str(f.get("text") or "")
             for f in (frags or [])}

    def sig_label(ref: str) -> str:
        txt = by_id.get(str(frag_of.get(ref) or ref), "")
        return f"「{txt}」" if txt else str(ref)

    conds = cond_list_of(sig)
    logic = str(sig.get("type") or "and")
    joiner = " 或 " if logic == "or" else " 且 "
    impl = joiner.join(p for p in (cond_plain(c, sig_label) for c in conds) if p)
    act = action_plain(sig.get("action"))
    return f"{impl} → {act}" if impl and act else (impl or act)


def _kind_label(kind: str) -> str:
    return KIND_LABELS.get(kind, "规则")


def _trigger_price(sig: dict, layers: PositionLayers) -> tuple[float | None, str]:
    """能算出触发价位就算出来(白话里的数字来自用户规则,不是模型编的)。

    只覆盖两种能精确算的:`close_below_cost`(成本×multiplier)与
    `close_below_ma`/`close_below_series`/`cross_above_series`(序列值)。
    其余(量能/结构类)算不出就返回 None —— 不猜。
    """
    for c in _iter_leaves(cond_list_of(sig)):
        t = str(c.get("type") or "")
        try:
            if t == "close_below_cost" and layers.anchor_cost > 0:
                return round(layers.anchor_cost * float(c.get("multiplier", 0.92)), 3), \
                    "按你的持仓成本"
            if t in ("close_below_ma", "close_below_series",
                     "cross_above_series", "close_above_series", "close_above_ma"):
                v = c.get("level")
                if v is not None:
                    return round(float(v), 3), f"{ref_cn(c.get('ref'))}"
        except (TypeError, ValueError):
            continue
    return None, ""


def _iter_leaves(conds: list[dict]):
    for c in conds:
        if not isinstance(c, dict):
            continue
        if str(c.get("type")) in ("and", "or"):
            yield from _iter_leaves(c.get("conds") or [])
        else:
            yield c


def _augment_tree(tree: dict, df: pd.DataFrame, table: pd.DataFrame,
                  layers: PositionLayers, price: float) -> dict:
    """把序列值写回条件节点,让触发价位能被精确算出。

    只**内存拷贝**一份 tree 追加 `level` 字段(引擎 handler 不读它,
    `_validate_conds` 也不校验多余键),原 yaml 与 binding 的 hash 不受影响。
    """
    cols = {name: table[name].tolist() for name in table.columns}
    i = len(df) - 1
    out = json.loads(json.dumps(tree))          # 深拷贝
    for sig in out.get("signals") or []:
        for c in _iter_leaves(cond_list_of(sig)):
            ref = c.get("ref")
            if ref and ref in cols:
                v = cols[ref][i]
                c["level"] = None if v is None or pd.isna(v) else round(float(v), 3)
    return out


# ====================================================================== 主入口

def evaluate_bound_rules(code: str, facts: dict, state: dict, anchors: dict,
                         catalyst: dict | None, holding: dict | None,
                         now) -> Override | None:
    """绑定生效时接管建议;**无绑定 / 任何异常 → None**(走内置规则)。

    绝不抛异常阻断盘中快照:绑定是增强面,失败即回落内置(方案 §5 第 1 条)。
    """
    binding = load_binding(code)
    if binding is None or not binding.active:
        return None
    try:
        return _evaluate(code, facts, state, anchors, catalyst, holding, now, binding)
    except Exception as exc:  # noqa: BLE001 —— 见上,增强面失败必须静默回落
        logger.warning("用户策略求值失败(%s),回落内置规则: %s", code, exc)
        return None


def _evaluate(code: str, facts: dict, state: dict, anchors: dict,
              catalyst: dict | None, holding: dict | None, now,
              binding: Binding) -> Override | None:
    spot = _spot(facts)
    price = spot.get("price")
    if price is None:
        return None
    if not binding_matches_current_yaml(binding):
        # 策略被改过 → 拒绝执行并显式告知,绝不拿旧理解跑新规则
        return _stale_override(state, anchors, catalyst, binding)

    today = now.strftime("%Y-%m-%d")
    df = _daily_with_today(code, float(price), spot.get("high"), spot.get("low"),
                           today)
    if df is None or len(df) < 30:
        return None
    tree = load_strategy_tree(binding.run_id)
    if tree is None:
        return None
    table = _engine_main._series_table(df)   # noqa: SLF001 —— 与回测同一张表
    layers = _layers_from_holding(holding, code)
    live_state = _replay(tree, df, table, layers)
    tree = _augment_tree(tree, df, table, layers, float(price))

    # recovery_pct 依赖 anchor_peak/anchor_entry_close,两者只在引擎特判的
    # `anchor_entry` 信号触发时写入,而 nl2strat 的 id 是 sid_<fragment_id>,
    # 永不命中 → 不注入就永远不成立(静默与回测不符)。用重放窗口近似并标注。
    notes: list[str] = []
    if _uses_cond(tree, "recovery_pct"):
        closes = [float(x) for x in df["close"].tolist()]
        live_state.setdefault("anchor_peak", max(closes))
        live_state.setdefault("anchor_entry_close", layers.anchor_cost or closes[0])
        notes.append("「自入场后高点回撤修复」的入场点按持仓成本近似"
                     "(系统不知道你的真实买入日)")

    i = len(df) - 1
    cols = {name: table[name].tolist() for name in table.columns}
    series = _series_at(cols, i, live_state, layers)
    _advance_state(live_state, layers)
    ctx = {"date": today, "open": float(df["open"].iloc[i]),
           "close": float(price),   # 今日判定用现价(§4.1)
           "volume": None,          # 盘中量口径不可用(§4.2)
           "series": series, "state": live_state, "layers": layers,
           "anchor_cost": layers.anchor_cost}
    if live_state.get("halted"):
        notes.append("你的策略里有「停止加仓」规则,当前处于停止加仓状态;"
                     "卖出规则不受影响")

    sig, tri = _eval_today(tree, ctx)
    frag_of, frags = _frag_index(binding.run_id)
    verdict = _verdict(sig, tri, frag_of, frags, layers)
    # 未触发时 sig 为 None,建议文案没有具体规则可引——必须补上"在盯哪些条件",
    # 否则「没有触发」对用户是个黑盒(实测此处曾漏出占位串,见 _build_override)。
    verdict.watched = [_signal_plain(s, frag_of, frags)
                       for s in (tree.get("signals") or [])]
    verdict.watched = [w for w in verdict.watched if w]
    blocked, why = _tradability(spot)
    verdict.blocked = blocked
    verdict.blocked_why = why
    verdict.notes = (verdict.notes + notes)
    return _build_override(binding, verdict, state, anchors, catalyst,
                           price, anchors.get("anchor_price"))


def _uses_cond(tree: dict, cond_type: str) -> bool:
    for sig in tree.get("signals") or []:
        for c in _iter_leaves(cond_list_of(sig)):
            if str(c.get("type")) == cond_type:
                return True
    return False


def _frag_index(run_id: str) -> tuple[dict, list[dict]]:
    frags = _fragments_of(run_id)
    by_id = {str(f.get("fragment_id")): str(f.get("text") or "") for f in frags}
    return by_id, frags


def _verdict(sig: dict | None, tri: bool | None, frag_of: dict,
             frags: list[dict], layers: PositionLayers) -> Verdict:
    if sig is None:
        return Verdict(tri=bool(tri))
    sid = str(sig.get("id") or "")
    m = _SID_FRAG_RE.match(sid)
    fid = m.group(1) if m else sid
    fr = next((f for f in frags if str(f.get("fragment_id")) == fid), None)
    text = str((fr or {}).get("text") or "")
    kind = str((fr or {}).get("kind") or "entry")
    action = sig.get("action") or {}
    plain = _signal_plain(sig, frag_of, frags)
    price, src = _trigger_price(sig, layers)
    if tri is None:
        return Verdict(tri=None, signal_id=sid, action=action, kind=kind,
                       plain=plain, text=text or plain,
                       unknown_why="这条规则要看收盘后的完整数据,盘中定不了",
                       notes=[])
    return Verdict(tri=bool(tri), signal_id=sid, action=action, kind=kind,
                   plain=plain, text=text or plain, trigger_price=price,
                   price_src=src)


def _stale_override(state: dict, anchors: dict, catalyst: dict | None,
                    binding: Binding) -> Override:
    """绑定与当前策略文件不一致(用户改过规则重跑)→ 明确提示,不执行。"""
    v = Verdict(tri=None, stale=True,
                unknown_why="你在策略页改过规则,这次接入的还是旧版本")
    return _build_override(binding, v, state, anchors, catalyst, None, None)


def _is_blocked(v: Verdict) -> bool:
    """规则触发了,但该方向今天成交不了(涨停/跌停/停牌)。

    **判定结果只从 Verdict 推导**,不在多个函数里各算一遍——两处各算一次
    就会出现"卡片说买不进、结论卡说买"的自相矛盾。
    """
    if not v.tri or not v.blocked:
        return False
    act = v.action or {}
    if "buy" in act:
        return v.blocked in ("buy", "both")
    if "sell" in act:
        return v.blocked in ("sell", "both")
    return False


def _build_override(binding: Binding, v: Verdict, state: dict, anchors: dict,
                    catalyst: dict | None, price: float | None,
                    anchor_price: float | None) -> Override:
    """把判定结果翻译成盘中链路认识的 state / category / 结论卡。"""
    cat = catalyst if isinstance(catalyst, dict) else {}
    # 触发但方向被交易状态挡住(涨停买不进 / 跌停卖不掉 / 停牌)→ **不给方向**:
    # 类别落「等待确认」(CATEGORY_DIRECTION 映射 None),盘后验证不会把它当
    # 一次真实的加减仓去统计方向对错——因为它压根没成交。
    blocked = _is_blocked(v)
    if blocked:
        sw, category = SW_TRIGGER_BLOCKED, CAT_UNKNOWN
    elif v.tri is None:
        sw, category = SW_UNKNOWN, CAT_UNKNOWN
    elif v.tri and "sell" in v.action:
        sw, category = SW_TRIGGER_SELL, CAT_SELL
    elif v.tri:
        sw, category = SW_TRIGGER_BUY, CAT_BUY
    else:
        sw, category = SW_IDLE, CAT_IDLE

    new_state = dict(state or {})
    new_state.update({"scenario": SCENARIO_USER, "state_word": sw,
                      "sub_state": _kind_label(v.kind),
                      "strategy_fired": bool(v.tri),
                      "strategy_tri": v.tri})
    new_anchors = anchors            # 原样透传:档位不变量天然成立(模块 docstring 5)

# 触发/未触发都按"具体规则"措辞;只有在 sig 为 None(整条策略都没触发)时才
    # 按策略整体措辞。**任何情况下都不得出现占位串**——它是开发期兜底,漏到
    # 用户界面上就是"系统在讲黑话"(实测已发生:159516 未触发时显示
    # 「（规则文本未取到）」)。宁可只说"你写的规则现在没有触发"。
    rule = (v.text or v.plain or "").strip()
    if v.stale:
        # 策略在策略页被改过 → binding 指向的内容已不是当前策略,拒绝执行
        core = "这个策略已经改动过了,请到策略页重新接入"
    elif v.tri is None:
        core = (f"你的规则「{rule}」无法判定：{v.unknown_why or '盘中数据不全'}"
                if rule else "规则所需数据盘中不全,无法判定")
    elif v.tri:
        act = action_plain(v.action)
        core = (f"你的规则「{rule}」已触发 → {act}" if rule
                else f"你的策略已触发 → {act}")
        if blocked:
            core += f",但{v.blocked_why}"      # 触发 ≠ 能成交,必须说清
    else:
        core = (f"你的规则「{rule}」现在没有触发" if rule
                else "规则尚未触发")

    if v.trigger_price is not None:
        core += f"（{v.price_src} {v.trigger_price:.3f}）"

    card = {
        "one_sentence": core,
        "signal_type": category,
        "time_sensitivity": "按你的策略:明日开盘执行",
        "priority": f"按你连接的策略「{binding.label}」,参数未在盘中调整",
        "trigger": ({"verb": "你的规则触发", "price_level":
                     (f"{v.trigger_price:.3f}" if v.trigger_price is not None else "见规则"),
                     "confirm": _kind_label(v.kind), "action": category}
                    if v.tri else {}),
        "invalidation": ({"verb": "跌破", "price_level":
                          (f"{anchors.get('cut_loss'):.3f}"
                           if anchors.get("cut_loss") is not None else "见档位表"),
                          "source": anchors.get("cut_src") or "减仓档", "action": "减仓"}
                         if v.tri else {}),
    }
    return Override(source=binding.source, label=binding.label,
                    run_id=binding.run_id, state=new_state, anchors=new_anchors,
                    catalyst=cat, card=card, verdict=v,
                    rules_md=rules_markdown(binding, v))


def rules_markdown(binding: Binding, v: Verdict) -> str:
    """「你的规则」程序输出段。**同时是 LLM 价位白名单的来源**。

    盘中建议里出现的触发价位必须在这段里出现,否则 `sanitize_v2` 的
    价位白名单会把正确结论当违规删掉(intraday_engine.py:633-646)。
    """
    tri_txt = {None: "无法判定（盘中定不了）", True: "已触发",
               False: "未触发"}[v.tri]
    if v.stale:
        tri_txt = "策略已改动,需重新接入"
    elif _is_blocked(v):
        tri_txt = f"已触发，但{v.blocked_why}"
    lines = ["", "## 你的规则（程序输出，LLM 不得修改）", "",
             f"- 来源：{binding.label}",
             f"- 标的：{binding.symbol}",
             f"- 当前判定：{tri_txt}"]
    if v.trigger_price is not None:
        lines.append(f"- 触发价位：{v.trigger_price:.3f}（{v.price_src}）")
    if v.plain:
        lines.append(f"- 规则展开：{v.plain}")
    for t in binding.rule_texts:
        if t:
            lines.append(f"- {t}")
    # 「没触发」必须说清在盯什么,否则对用户是黑盒(逐条来自规则树,零推断)
    if v.watched:
        lines.append("- 触发条件：")
        for w in v.watched:
            lines.append(f"  · {w}")
    for n in v.notes:
        lines.append(f"- 说明：{n}")
    return "\n".join(lines)


# ====================================================================== 小工具

def _loads(s) -> object:
    try:
        return json.loads(s) if s else None
    except (TypeError, ValueError):
        return None