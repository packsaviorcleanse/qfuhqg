# free signals: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""外层确定性关卡(§3 模块布局 / §4.2 外层步骤 4~7 / §8 冻结项②授权集消费面)。

- reconcile:fragment↔signal 集合相等对账(零 LLM;缺→MISSING_FRAGMENT,多→EXTRA_SIGNAL);
- validate_yaml:schema+语义校验,错误对象带 candidates 与 related_paths(引用图预计算)
  ——"把工具设计成能喂修复"是硬要求(§3 决策 2);
- run_backtest:真跑引擎(临时 YAML → run_backtest_layered);
- judge:判读分级(硬伤→打回修复 / 可疑→ASK_USER,§4.2 JUDGE 表);
- check_data / dsl_card:修复 agent 的两个只读观察工具。

依赖方向:本模块只 import contracts/vocabulary 与 backtest_engine(只读),
绝不 import llm.py(所有 LLM 调用面在 loop/understand/repair)。
"""
from __future__ import annotations

import difflib
import re
from pathlib import Path

from .contracts import (
    P0_LAYER, Draft, ErrCode, Fragment, IntentSpec, StratError,
    normalize_path, path_join,
)
from .vocabulary import MAX_COND_DEPTH, Vocabulary, get_vocabulary

# 引擎在运行期注入 ctx.series 的名字(strategy_runner 语义,非 YAML 声明):
RUNTIME_SERIES = {"anchor_cost", "entry_break_level"}
CUSTOM_SERIES_TYPES = {"rolling_max", "rolling_min", "rolling_mean", "shift"}
SERIES_SOURCES = {"open", "high", "low", "close", "volume"}
#: P0 语义键:卖出必须被持仓门控条件保护(否则空仓时吞信号,evaluate_bar 单动作/bar)
HOLDING_GATES = {"layers_held", "layers_any"}

_SIGNAL_KEYS = {"id", "type", "conds", "action", "halt_add", "record_break_level", "layers",
                "after_signal"}


def _e(code: str, where: str, msg: str, candidates: list[str] | None = None,
       related: list[str] | None = None) -> StratError:
    return StratError(code=code, where=where, msg=msg,
                      candidates=candidates or [], related_paths=related or [])


# ================================================================ reconcile(存在性对账)

def reconcile(spec: IntentSpec, draft: Draft) -> list[StratError]:
    """集合相等而非计数相等(§4.2 外层步骤 4;缺省注入的 inferred_default 片段
    同样入基准——相等才有得对)。"""
    errors: list[StratError] = []
    want = {f.fragment_id for f in spec.semantic_fragments()}
    got = draft.fragments_mapped()
    for fid in sorted(want - got):
        errors.append(_e(ErrCode.MISSING_FRAGMENT, f"fragment:{fid}",
                         f"用户语义片段 {fid} 无任何 signal 映射(该写的没写)"))
    for sid, fid in sorted(draft.fragment_of.items(), key=lambda kv: str(kv[1])):
        if fid not in want:
            try:
                i = draft.signal_index(sid)
                where = f"signals[{i}]"
            except KeyError:
                where = ""
            errors.append(_e(ErrCode.EXTRA_SIGNAL, where,
                             f"signal {sid} 回链 {fid} 不在用户语义清单(多了没来头的)",
                             related=[f"fragment:{fid}"] if fid else []))
    return errors


# ================================================================ validate(schema+语义)

def _walk_nested(conds: list, prefix: str, out: list[tuple[str, dict]]) -> None:
    for j, c in enumerate(conds or []):
        p = f"{prefix}.conds[{j}]"
        if not isinstance(c, dict):
            continue
        out.append((p, c))
        if c.get("type") in ("and", "or"):
            _walk_nested(c.get("conds") or [], p, out)


class _RefGraph:
    """引用图预计算:cond→series/indicator/signal 的正反向边(§4.2 kimi #3 授权扩权)。"""

    def __init__(self, draft: Draft):
        self.draft = draft
        self.users: dict[str, list[str]] = {}       # ref 名 → cond 路径列表
        self._scan()

    def _scan(self) -> None:
        for i, sig in enumerate(self.draft.signals()):
            leaves: list[tuple[str, dict]] = []
            conds = sig.get("conds")
            base = f"signals[{i}]"
            if isinstance(conds, list):
                self.users.setdefault("__sig__", [])
                _walk_nested(conds, base, leaves)
            elif sig.get("type"):
                leaves.append((base, sig))
            for path, cond in leaves:
                r = cond.get("ref") if isinstance(cond, dict) else None
                if isinstance(r, str) and r:
                    self.users.setdefault(r, []).append(path)
                s = cond.get("since") if isinstance(cond, dict) else None
                if isinstance(s, str) and s:
                    self.users.setdefault(f"sid:{s}", []).append(path)

    def ref_uses(self, ref: str) -> list[str]:
        return self.users.get(ref, [])

    def sid_uses(self, sid: str) -> list[str]:
        return self.users.get(f"sid:{sid}", [])


def _legal_refs(voc: Vocabulary, draft: Draft) -> dict[str, str]:
    """ref 合法集 = 内建序列 ∪ 运行期注入。**自定义 series 声明不在其中**:
    引擎 `_series_table` 全量预计算内建列,YAML series/indicators 块不被计算
    ——引用自定义名是永不成立的死条件(NO_TRADES 陷阱),必须在校验层拆穿。"""
    legal: dict[str, str] = {}
    for n in voc.series:
        legal[n] = "builtin"
    for n in RUNTIME_SERIES:
        legal[n] = "builtin"
    return legal


def validate_yaml(draft: Draft, spec: IntentSpec | None = None,
                  voc: Vocabulary | None = None) -> list[StratError]:
    """确定性校验(不含 schema 库依赖——手写 ~校验器,requirements 极简纪律)。"""
    voc = voc or get_vocabulary()
    errors: list[StratError] = []
    tree = draft.tree
    graph = _RefGraph(draft)

    # ---- 顶层结构
    top = set(tree)
    allowed_top = {"name", "accounts", "layers", "indicators", "series", "signals"}
    for k in sorted(top - allowed_top):
        errors.append(_e(ErrCode.SCHEMA_VIOLATION, str(k), f"未知顶层键 {k!r}"))
    if not isinstance(tree.get("name"), str) or not tree.get("name"):
        errors.append(_e(ErrCode.SCHEMA_VIOLATION, "name", "name 必须是非空字符串"))

    # ---- accounts/layers 锁 P0 规范形(引擎参数开放度:§7#3,只开放区间与标的)
    accounts = tree.get("accounts") or {}
    if not isinstance(accounts, dict):
        errors.append(_e(ErrCode.SCHEMA_VIOLATION, "accounts", "accounts 必须是对象"))
    else:
        for k in accounts:
            if k not in ("full_cash", "full_allocation"):
                errors.append(_e(ErrCode.P0_SUBSET_VIOLATION, f"accounts.{k}",
                                 f"当前版本锁定资金参数,accounts.{k} 不允许"))
        fa = accounts.get("full_allocation")
        if fa is None or isinstance(fa, bool) or not isinstance(fa, (int, float)) or \
                not (0 < float(fa) <= 0.95):
            errors.append(_e(ErrCode.PARAM_INVALID, "accounts.full_allocation",
                             f"满仓比例须在 (0,0.95] 之间(留出佣金与整手取整缓冲,"
                             f"标准值取 0.95),当前 {fa!r}", candidates=["0.95"]))
    layers = tree.get("layers") or {}
    if not isinstance(layers, dict):
        errors.append(_e(ErrCode.SCHEMA_VIOLATION, "layers", "layers 必须是对象"))
    elif set(layers) - {P0_LAYER}:
        errors.append(_e(ErrCode.P0_SUBSET_VIOLATION, "layers",
                         f"当前版本只支持单层持仓(仅允许 {{anchor: 100.0}}),得到 {layers}"))

    # ---- series 声明
    series_node = tree.get("series") or {}
    if not isinstance(series_node, dict):
        errors.append(_e(ErrCode.SCHEMA_VIOLATION, "series", "series 必须是对象"))
        series_node = {}
    for name, decl in series_node.items():
        p = f"series.{name}"
        users = sorted(set(graph.ref_uses(str(name))))
        if str(name) in voc.series:
            errors.append(_e(ErrCode.SERIES_SHADOW, p,
                             f"自定义 series {name!r} 与内置序列重名(不允许覆盖)",
                             related=users))
            continue
        # 引擎事实(main._series_table 全量预计算内建列,声明块不被计算):
        # 任何自定义条目都是死引用源——引用它的 cond 永不成立(NO_TRADES 陷阱)。
        errors.append(_e(
            ErrCode.SERIES_DEF_INVALID, p,
            f"自定义 series {name!r}:系统只计算内置序列(自定义声明不会被计算),"
            "引用它的条件永远不会成立——请删除该声明,条件改引用内置序列",
            candidates=difflib.get_close_matches(str(name), sorted(voc.series), 3),
            related=users))

    # ---- indicators 声明(P0 同上:块不被计算)
    for idx, ind in enumerate(tree.get("indicators") or []):
        p = f"indicators[{idx}]"
        if not isinstance(ind, dict):
            errors.append(_e(ErrCode.SERIES_DEF_INVALID, p, "indicator 必须是对象"))
            continue
        iid = str(ind.get("id", ""))
        if iid in voc.series:
            errors.append(_e(ErrCode.SERIES_SHADOW, path_join(p, "id"),
                             f"indicator id {iid!r} 与内置序列名重复(系统已提供该序列,"
                             "无需声明,可删除)"))
        else:
            errors.append(_e(ErrCode.SERIES_DEF_INVALID, p,
                             f"indicator {iid!r}:系统不计算自定义指标声明,"
                             "请删除(需要的数值若为内置序列,直接在条件里引用)"))

    # ---- signals
    legal = _legal_refs(voc, draft)
    sigs = tree.get("signals")
    if not isinstance(sigs, list) or not sigs:
        errors.append(_e(ErrCode.EMPTY_SIGNALS, "signals", "策略至少需要一条规则"))
        return errors
    seen_ids: dict[str, int] = {}
    buy_idx: list[int] = []
    sell_idx: list[int] = []
    cond_index: dict[int, list[tuple[str, dict]]] = {}

    for i, sig in enumerate(sigs):
        sp = f"signals[{i}]"
        if not isinstance(sig, dict):
            errors.append(_e(ErrCode.SCHEMA_VIOLATION, sp, "signal 必须是对象"))
            continue
        sid = str(sig.get("id") or "")
        if not sid:
            errors.append(_e(ErrCode.SCHEMA_VIOLATION, path_join(sp, "id"), "缺 id"))
        elif sid in seen_ids:
            errors.append(_e(ErrCode.DUPLICATE_SIGNAL_ID, sp,
                             f"信号 id {sid!r} 重复(首现于 signals[{seen_ids[sid]}])"))
        else:
            seen_ids[sid] = i
        for k in sorted(set(sig) - _SIGNAL_KEYS):
            errors.append(_e(ErrCode.SCHEMA_VIOLATION, path_join(sp, k), f"未知信号键 {k!r}"))
        for k in sorted(set(sig) & set(voc.closed_signal_keys)):
            errors.append(_e(ErrCode.P0_SUBSET_VIOLATION, path_join(sp, k),
                             f"信号键 {k!r} 属于当前版本不支持的用法(多层/状态语义)"))
        act = sig.get("action")
        gated = False
        leaves: list[tuple[str, dict]] = []
        conds = sig.get("conds")
        if isinstance(conds, list):
            _walk_nested(conds, sp, leaves)
        elif sig.get("type"):
            leaves.append((sp, sig))
        cond_index[i] = leaves
        for cp, cond in leaves:
            if isinstance(cond, dict) and cond.get("type") in HOLDING_GATES:
                gated = True
        # 动作
        if not isinstance(act, dict) or not act:
            errors.append(_e(ErrCode.SCHEMA_VIOLATION, path_join(sp, "action"),
                             "action 必须是对象({buy:…} 或 {sell:…})"))
        else:
            has_buy, has_sell = "buy" in act, "sell" in act
            if has_buy and has_sell:
                errors.append(_e(ErrCode.UNKNOWN_ACTION, path_join(sp, "action"),
                                 "buy/sell 不能同信号共存"))
            for k in sorted(set(act) & set(voc.closed_action_keys)):
                errors.append(_e(ErrCode.P0_SUBSET_VIOLATION, path_join(sp, "action", k),
                                 f"动作键 {k!r} 属于当前版本不支持的用法"))
            if has_buy:
                if act["buy"] not in voc.buy_layers:
                    errors.append(_e(ErrCode.UNKNOWN_ACTION, path_join(sp, "action", "buy"),
                                     f"当前版本只支持单层持仓:入场层只能 {list(voc.buy_layers)},"
                                     f"得到 {act['buy']!r}(持仓归 anchor 层)",
                                     candidates=list(voc.buy_layers)))
                pct = act.get("pct_of_full")
                if isinstance(pct, bool) or not isinstance(pct, (int, float)) or \
                        not (0 < float(pct) <= 100):
                    errors.append(_e(ErrCode.PARAM_INVALID, path_join(sp, "action", "pct_of_full"),
                                     "pct_of_full 须大于 0、最多 100"))
                buy_idx.append(i)
                if gated:
                    # 镜像死锁检查:买入信号被持仓门控 → 首笔买入时必然未持仓,
                    # 永不成交(生产 trace 1d6432e3d3:草稿把买入也套上 layers_held,
                    # 静态关卡漏检 → 烧 6 步修复 + NO_TRADES 无定位报错)。
                    errors.append(_e(
                        ErrCode.ENTRY_GATED, sp,
                        f"买入信号 {sid!r} 带持仓门控条件({sorted(HOLDING_GATES)}),"
                        "首笔买入时尚未持仓 → 条件永不成立、零成交",
                        candidates=["从买入信号 conds 中删除持仓门控;"
                                    "layers_held/layers_any 只应出现在卖出信号上"]))
            elif has_sell:
                if act["sell"] not in voc.sell_actions:
                    errors.append(_e(ErrCode.UNKNOWN_ACTION, path_join(sp, "action", "sell"),
                                     f"卖出动词白名单 {list(voc.sell_actions)},得到 {act['sell']!r}",
                                     candidates=list(voc.sell_actions)))
                if not gated:
                    errors.append(_e(
                        ErrCode.EXIT_BEFORE_ENTRY, sp,
                        f"卖出信号 {sid!r} 无持仓门控条件({sorted(HOLDING_GATES)}),"
                        "空仓 bar 上会吞掉其后所有信号(evaluate_bar 单动作/bar)——"
                        "退出先于持仓成立",
                        candidates=[f"conds=[{{type: layers_held, layer: {P0_LAYER}}}, "
                                    "原触发条件](门控在前,原触发条件保留)"]))
                sell_idx.append(i)
            else:
                errors.append(_e(ErrCode.UNKNOWN_ACTION, path_join(sp, "action"),
                                 "action 必须含 buy 或 sell",
                                 candidates=[f"buy: {P0_LAYER}", "sell: clear_anchor"]))

        # 条件递归
        _validate_conds(voc, legal, leaves, graph, errors)
        # 信号互引(days_since.since / after_signal.ref)先收集,后统一查
    # ---- 引用 id 存在性(需全表 id 集)
    for i, leaves in cond_index.items():
        for cp, cond in leaves:
            t = cond.get("type")
            if t == "days_since":
                s = str(cond.get("since") or "")
                if s and s not in seen_ids:
                    cands = difflib.get_close_matches(s, list(seen_ids), 3) \
                        or sorted(seen_ids)[:5]
                    errors.append(_e(ErrCode.SIGNAL_ID_REF_UNDEFINED, cp,
                                     f"days_since.since={s!r} 不是任何信号 id(现有 {sorted(seen_ids)})"
                                     ";若因想表达「次日执行」而引入:引擎收盘判定+次日开盘,"
                                     "次日执行是默认行为,直接删除整个 days_since 条件",
                                     candidates=cands))
            elif t == "after_signal":
                r = str(cond.get("ref") or "")
                if r and r not in seen_ids:
                    cands = difflib.get_close_matches(r, list(seen_ids), 3) \
                        or sorted(seen_ids)[:5]
                    errors.append(_e(ErrCode.SIGNAL_ID_REF_UNDEFINED, cp,
                                     f"after_signal.ref={r!r} 不是任何信号 id(现有 {sorted(seen_ids)})"
                                     ";若因想表达「次日执行」而引入:引擎收盘判定+次日开盘,"
                                     "次日执行是默认行为,直接删除整个 after_signal 条件",
                                     candidates=cands))

    # ---- 无入场
    if not buy_idx:
        errors.append(_e(ErrCode.SCHEMA_VIOLATION, "signals",
                         "策略没有任何入场信号(buy)"))
    if errors:
        return errors

    # ---- 顺序语义:入场信号不得排在未门控退出之后?P0 规范:退出在前合法,
    #      但买入信号出现在任一"未持仓门控"卖出之前无意义——已由 EXIT_BEFORE_ENTRY 拦截。
    return errors


def _validate_conds(voc: Vocabulary, legal: dict[str, str],
                    leaves: list[tuple[str, dict]], graph: _RefGraph,
                    errors: list[StratError]) -> None:
    for cp, cond in leaves:
        t = str(cond.get("type") or "")
        card = voc.conds.get(t)
        if card is None:
            cands = difflib.get_close_matches(t, voc.cond_names(), 3)
            hint = ""
            if not cands:
                # 空候选 = 模型只能凭空猜(生产 trace 87d3d77789:发明 signal_id_ref
                # 去表达"次日"→ 修不了 → 连环乱改烧预算)。给出全部可用类型 +
                # 时序幻觉专项指路:次日/隔日是引擎默认行为,不需要任何条件。
                hint = (f"(可用类型: {', '.join(sorted(voc.cond_names()))})")
            if re.search(r"ref|signal|after|since|next|delay|次日|隔日|tomorrow",
                         t, re.IGNORECASE):
                hint += ("——若该类型是想表达「次日/隔日执行」:引擎为收盘判定+次日开盘,"
                         "次日执行是默认行为,直接删除本条件即可,不要新造时序类型")
            if "value" in cond:
                # 绝对价格幻觉(国电电力实测:close_below{value:5} 连环硬凑到耗尽):
                # 注册表任何类型都没有 value 参数——它就是"具体元数"的标志性残留;
                # 此语义不可表达,给改写指引而非放任继续发明(候选里虽有 close_below_ma
                # 等拼写近似,但换汤不换药,照样烧预算)。
                hint += ("——若该类型带 value 是想表达「收盘高于/低于某具体元数」:"
                         "系统只支持'收盘价 vs 参考线(均线/前高/成本)'的比较,"
                         "具体价格不可表达;请删除本条件并改用参考位置(如跌破20日均线/"
                         "跌破成本8%),不要发明新类型")
            errors.append(_e(ErrCode.UNKNOWN_COND, cp,
                             f"条件类型 {t!r} 不在支持清单里{hint}",
                             candidates=cands))
            continue
        if not card.p0_open:
            errors.append(_e(ErrCode.P0_SUBSET_VIOLATION, cp, f"条件 {t} 属于当前版本不支持的用法"))
        if t in ("and", "or"):
            sub = cond.get("conds")
            if not isinstance(sub, list) or not sub:
                errors.append(_e(ErrCode.EMPTY_CONDS, cp, f"{t} 需要非空 conds 列表"))
            # 路径里每多一层 `.conds[` 深一层嵌套(signals[i].conds[j]=1)
            if cp.count(".conds[") >= MAX_COND_DEPTH:
                errors.append(_e(ErrCode.SCHEMA_VIOLATION, cp,
                                 f"and/or 嵌套超上限 {MAX_COND_DEPTH}"))
            continue   # 嵌套子条件已展平进 leaves
        for key in card.required:
            v = cond.get(key)
            if v is None or (isinstance(v, str) and not v.strip()):
                # 串联类条件的 ref/since 语义 = 前置信号 id,给序列名候选是误导
                # (生产 trace 149196a46c:after_signal 缺 ref,候选全是序列名,
                # 模型在黑暗中连试 3 种写法烧光预算)
                if (key == "ref" and t == "after_signal") or \
                        (key == "since" and t == "days_since"):
                    cand = ["前置信号的 id(如 sid_f1);仅当用户明确要求"
                            "'在前一信号触发之后/等N日'串联时才需要本条件"]
                else:
                    cand = sorted(legal)[:8]
                errors.append(_e(ErrCode.PARAM_MISSING, cp,
                                 f"条件 {t} 缺必填参数 {key!r}(参数集 {card.required})",
                                 candidates=cand))
        # ref 合法性 + related_paths(正向边:未定义 ref → 指向 series 声明处;
        # 引擎只算内建序列,引用声明块自定义名等同引用不存在)
        r = cond.get("ref")
        if isinstance(r, str) and r:
            if r not in legal:
                related = [f"series.{r}"] + [p for p in graph.ref_uses(r) if p != cp]
                errors.append(_e(ErrCode.REF_UNDEFINED, cp,
                                 f"引用的序列 {r!r} 不是内置序列(自定义名称不会被计算;"
                                 f"若为拼写错误请改用内置序列名)",
                                 candidates=difflib.get_close_matches(
                                     r, sorted(legal), 4) or sorted(voc.series)[:6],
                                 related=sorted(set(related))))
        # 参数类型
        for key in card.required + list(card.optional):
            v = cond.get(key)
            if v is None:
                continue
            if key in ("threshold", "multiplier", "ge", "le", "days", "pct", "j_max", "n"):
                if isinstance(v, bool) or not isinstance(v, (int, float)):
                    errors.append(_e(ErrCode.PARAM_INVALID, path_join(cp, key),
                                     f"{t}.{key} 须为数字,得到 {v!r}"))
        # layers 参数:仅 P0_LAYER
        for lk in ("layer", "layers"):
            if t.startswith("layers_") and lk in cond:
                val = cond[lk]
                names = val if isinstance(val, list) else [val]
                for n in names:
                    if n != P0_LAYER:
                        errors.append(_e(ErrCode.P0_SUBSET_VIOLATION, path_join(cp, lk),
                                         f"当前版本只支持单层:layer 只能 {P0_LAYER!r},得到 {n!r}"))


# ================================================================ 回测真跑 + JUDGE

def _years_from_equity(equity: list[dict]) -> float:
    dates = [str(e.get("date", ""))[:10] for e in equity if e.get("date")]
    if len(dates) < 2:
        return 0.0
    from datetime import date
    def _d(s: str) -> date:
        y, m, dd = (int(x) for x in s.split("-"))
        return date(y, m, dd)
    try:
        days = abs((_d(dates[-1]) - _d(dates[0])).days)
    except Exception:  # noqa: BLE001
        return 0.0
    return days / 365.25


_HIGH_FREQ_WORDS = ("高频", "日内", "短线", "每天", "频繁", "快进快出", "T+0")
_LONG_WORDS = ("拿住", "长期", "长线", "波段", "不动", "趋势", "慢慢")


def judge(result: dict, spec: IntentSpec, draft: "Draft | None" = None) -> list[StratError]:
    """判读分级(§4.2):硬伤→打回修复;可疑→ASK_USER(判断权在用户)。"""
    errors: list[StratError] = []
    trades = result.get("trades") or []
    equity = result.get("equity") or []
    if not trades:
        msg = "回测零成交:条件可能永不同时成立或门控死锁"
        candidates: list[str] = []
        if draft is not None:
            profile = []
            for i, sig in enumerate(draft.signals()):
                act = sig.get("action") or {}
                types = [c.get("type") for c in (sig.get("conds") or [])
                         if isinstance(c, dict)]
                side = "buy" if "buy" in act else ("sell" if "sell" in act else "?")
                profile.append(f"signals[{i}]({side}) conds={types}")
                if side == "buy" and HOLDING_GATES & set(types):
                    candidates.append(
                        f"删除 signals[{i}] 买入信号中的持仓门控"
                        "(layers_held/layers_any 只用于卖出信号)")
            if profile:
                msg += f"(信号侧写:{';'.join(profile[:4])})"
        if not candidates:
            candidates = ["核对入场条件 ref 与原话对象(如'突破N日高点'=prevN_high,"
                          "不是均线 m_N);检查买入信号是否被持仓门控"]
        errors.append(_e(ErrCode.NO_TRADES, "signals", msg, candidates=candidates))
        return errors
    eq = [float(e["equity"]) for e in equity if "equity" in e]
    if eq and max(eq) - min(eq) < 1e-9:
        errors.append(_e(ErrCode.FLAT_EQUITY, "signals", "净值全程无波动(持仓从未发生?)"))
    years = max(_years_from_equity(equity), 1 / 365.25)
    tpy = len(trades) / years
    user_text = " ".join([f.text for f in spec.fragments] + list(spec.notes))
    hf = any(w in user_text for w in _HIGH_FREQ_WORDS)
    lg = any(w in user_text for w in _LONG_WORDS)
    if tpy > 250 and not hf:
        errors.append(_e(ErrCode.SUSPECT_TURNOVER, "signals",
                         f"年成交 {tpy:.0f} 笔,与用户描述无高频含义可能不符"))
    elif lg and tpy > 52 and not hf:
        errors.append(_e(ErrCode.SUSPECT_FREQ_MISMATCH, "signals",
                         f"年成交 {tpy:.0f} 笔,与'长期/波段'类描述时间尺度不符"))
    return errors


_CURVE_MAX_PTS = 50          # 下采样净值曲线单序列点数上限(DB metrics_json 容量预算内)
_BH_HEADER_DATE = ("trade_date", "date")


def _window_prices(csv: Path, spec: IntentSpec) -> tuple[float | None, list[float]]:
    """回测窗口首日开盘价 + 区间内全部收盘价(与回测同一份缓存,同源同口径)。

    返回 (open0, closes);open 列缺失(旧缓存)→ open0=None,由调用方降级。"""
    opens: list[float] = []
    closes: list[float] = []
    with open(csv, encoding="utf-8", errors="replace") as f:
        header = f.readline().strip().split(",")
        low = [h.lower() for h in header]
        try:
            di = next(i for i, h in enumerate(low) if h in _BH_HEADER_DATE)
            ci = next(i for i, h in enumerate(low) if h == "close")
        except StopIteration:
            return None, []
        oi = low.index("open") if "open" in low else -1
        for line in f:
            parts = line.strip().split(",")
            need = max(di, ci, oi if oi >= 0 else 0)
            if len(parts) <= need:
                continue
            d = parts[di][:10]
            if (spec.start and d < spec.start) or (spec.end and d > spec.end):
                continue
            try:
                closes.append(float(parts[ci]))
                if oi >= 0:
                    opens.append(float(parts[oi]))
            except ValueError:
                continue
    return (opens[0] if opens else None), closes


def _benchmark_vs_buyhold(result: dict, spec: IntentSpec,
                          cache_dir: Path | None) -> dict:
    """同期同标的买入持有基准(R4 v1,§4.3 基准对比落地):收益/最大回撤/超额
    + 下采样净值曲线(策略与基准均归一期初)。

    口径(2026-09-30 校准):**回测首日开盘价全仓买入,期末(末日收盘)卖出,
    含双边交易费用**——费用与引擎同源(`_engine_defaults`:佣金 commission_rate
    双边 + 滑点 slippage_rate 单边买抬卖压);买入端因子全程计入(持有成本),
    卖出端因子只乘终值(曲线末点=净收益口径)。回撤按价格序列算(费用是常数
    因子,不影响回撤率)。
    纯展示面数据:任何异常静默返回 {} 不挡管线;数字全部确定性可复算。"""
    try:
        eq = result.get("equity") or []
        if len(eq) < 2:
            return {}
        csv = _cache_dir(cache_dir) / f"{spec.symbol}_daily.csv"
        if not csv.exists():
            return {}
        open0, closes = _window_prices(csv, spec)
        if open0 is None or open0 <= 0 or len(closes) < 2:
            return {}
        from backtest_engine.main import _engine_defaults
        d = _engine_defaults()
        comm = float(d.get("commission_rate", 0.0005))
        slip = float(d.get("slippage_rate", 0.0002))
        buy_f = 1.0 / ((1 + slip) * (1 + comm))
        sell_f = (1 - slip) * (1 - comm)
        bh = [open0] + closes            # 首日开盘入场,此后逐日按收盘标记
        peak, bh_dd = bh[0], 0.0
        for v in bh:
            peak = max(peak, v)
            if peak > 0:
                bh_dd = max(bh_dd, (peak - v) / peak * 100)
        bh_ret = (bh[-1] / bh[0]) * buy_f * sell_f - 1
        bench: dict = {"kind": "buy_hold",
                       "total_return_pct": round(bh_ret * 100, 2),
                       "max_drawdown_pct": round(bh_dd, 2)}
        strat = (result.get("metrics") or {}).get("total_return_pct")
        if isinstance(strat, (int, float)):
            bench["excess_return_pct"] = round(strat - bh_ret * 100, 2)
        eqv = [float(e["equity"]) for e in eq if e.get("equity")]
        if len(eqv) >= 2 and eqv[0] > 0 and min(eqv) > 0:
            n = len(eqv)
            last = len(bh) - 1
            stride = max(1, n // _CURVE_MAX_PTS)
            idx = list(range(0, n, stride))
            if idx[-1] != n - 1:
                idx.append(n - 1)
            bench["curve"] = {
                "strategy": [round(eqv[i] / eqv[0], 4) for i in idx],
                "benchmark": [round(bh[min(round(i * last / (n - 1)), last)]
                                    / bh[0] * buy_f
                                    * (sell_f if j == len(idx) - 1 else 1.0), 4)
                              for j, i in enumerate(idx)],
            }
        return bench
    except Exception:  # noqa: BLE001 —— 展示面数据,失败不挡回测管线
        return {}


def run_backtest_gate(draft: Draft, spec: IntentSpec, *,
                      cache_dir: Path | None = None) -> tuple[dict | None, list[StratError]]:
    """确定性回测关卡:行情覆盖 → 真跑 → judge。返回 (结果或 None, errors)。

    ENGINE_ERROR 的 where 尽量解析到 signals[i](StrategyError 消息含信号 id/类型时)。
    """
    errors = check_data_gate(spec, cache_dir=cache_dir)
    if errors:
        return None, errors
    from backtest_engine.main import run_backtest_layered
    tmp = _write_tmp_yaml(draft, spec)
    try:
        result = run_backtest_layered(spec.symbol, str(tmp), spec.start, spec.end)
    except Exception as exc:  # noqa: BLE001 —— 引擎显式失败也要喂修复,不崩外层
        return None, [_e(ErrCode.ENGINE_ERROR, _where_from_engine_msg(str(exc), draft),
                         f"回测执行出错:{type(exc).__name__}: {str(exc)[:300]}")]
    errs = judge(result, spec, draft)
    bench = _benchmark_vs_buyhold(result, spec, cache_dir)
    if bench:
        result.setdefault("metrics", {})["benchmark"] = bench   # §4.3 基准对比
    return result, errs


def _autofetch(symbol: str, start: str = "") -> bool:
    """行情缓存缺失时自动抓取(复用 backtest_engine.stock_fetch:腾讯日K,
    A股股票/ETF 通吃,前复权,分页补全)。失败静默返回 False——由 DATA_MISSING
    的行动建议文案接管,绝不在关卡里反复问用户"是否已抓取"。"""
    code = str(symbol or "").strip()
    if "." in code:                      # 模型常带 Wind 后缀回显(600795.SH)
        code = code.split(".")[0]
    if not re.fullmatch(r"\d{6}", code):
        return False
    try:
        from backtest_engine.stock_fetch import ensure_stock_cache
        ensure_stock_cache(code, start or "2019-07-01")
        return (_cache_dir(None) / f"{code}_daily.csv").exists()
    except Exception:  # noqa: BLE001   网络/非A股代码 → 走缺失文案
        return False


def check_data_gate(spec: IntentSpec, *, cache_dir: Path | None = None) -> list[StratError]:
    csv = _cache_dir(cache_dir) / f"{spec.symbol}_daily.csv"
    if not csv.exists():
        # cache_dir 缺省(生产)才允许自动抓取;测试显式传 tmp 目录 → 零网络。
        if cache_dir is None and _autofetch(spec.symbol, spec.start):
            csv = _cache_dir(cache_dir) / f"{spec.symbol}_daily.csv"
        if not csv.exists():
            return [_e(ErrCode.DATA_MISSING, "",
                       f"行情缓存缺失:{csv.name};自动抓取失败(可能非 A 股代码或"
                       "网络不可用)——直接向用户说明该标的暂不可回测,勿反复追问"
                       "\"是否已抓取\"")]
    dates = _csv_dates(csv)
    if not dates:
        return [_e(ErrCode.DATA_MISSING, "", f"{csv.name} 无有效行")]
    lo, hi = dates[0], dates[-1]
    if spec.start and spec.end and spec.start > spec.end:
        return [_e(ErrCode.WINDOW_INVALID, "", f"start({spec.start})>end({spec.end})")]
    if spec.start and spec.start > hi:
        return [_e(ErrCode.WINDOW_INVALID, "",
                   f"区间起点 {spec.start} 超出数据覆盖({lo}~{hi})")]
    if spec.end and spec.end < lo:
        return [_e(ErrCode.WINDOW_INVALID, "",
                   f"区间终点 {spec.end} 早于数据起点({lo}~{hi})")]
    return []


def check_data(symbol: str, start: str = "", end: str = "") -> dict:
    """修复 agent 只读工具(§4.2 动作表):行情覆盖核验。"""
    csv = _cache_dir(None) / f"{symbol}_daily.csv"
    if not csv.exists():
        return {"ok": False, "error": ErrCode.DATA_MISSING,
                "msg": f"缓存缺失 {symbol}_daily.csv"}
    dates = _csv_dates(csv)
    if not dates:
        return {"ok": False, "error": ErrCode.DATA_MISSING, "msg": "CSV 无有效行"}
    lo, hi = dates[0], dates[-1]
    in_window = [d for d in dates if (not start or d >= start) and (not end or d <= end)]
    return {"ok": True, "symbol": symbol, "first": lo, "last": hi, "bars": len(dates),
            "window_bars": len(in_window),
            "coverage_pct": round(len(in_window) / max(len(dates), 1) * 100, 1)}


def dsl_card(query: str) -> str:
    """修复 agent 只读工具:词汇卡检索(唯一事实源 = 注册表 AST 派生)。"""
    return get_vocabulary().search(query)


def _cache_dir(cache_dir: Path | None) -> Path:
    if cache_dir is not None:
        return Path(cache_dir)
    from backtest_engine.main import CACHE_DIR
    return Path(CACHE_DIR)


def _csv_dates(csv: Path) -> list[str]:
    dates: list[str] = []
    with open(csv, encoding="utf-8", errors="replace") as f:
        header = f.readline().strip().split(",")
        try:
            di = next(i for i, h in enumerate(header)
                      if h.lower() in ("trade_date", "date"))
        except StopIteration:
            return []
        for line in f:
            parts = line.strip().split(",")
            if len(parts) > di and re.match(r"^\d{4}-\d{2}-\d{2}", parts[di]):
                dates.append(parts[di][:10])
    return sorted(dates)


def _write_tmp_yaml(draft: Draft, spec: IntentSpec) -> Path:
    from alphaprism.paths import DATA_DIR
    tmp_dir = DATA_DIR / "nl2strat" / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    p = tmp_dir / f"_run_{spec.run_id or 'x'}.yaml"
    p.write_text(draft.to_yaml_text(), encoding="utf-8")
    return p


_ENGINE_SIG_RE = re.compile(r"signals?\s*[\[(](\d+)[\])]")


def _where_from_engine_msg(msg: str, draft: Draft) -> str:
    m = _ENGINE_SIG_RE.search(msg)
    if m and int(m.group(1)) < len(draft.signals()):
        return f"signals[{m.group(1)}]"
    for kw in ("未知条件类型", "策略缺少 signals"):
        if kw in msg:
            return "signals"
    return ""


# ================================================================ 片段工具(供 plan/draft 装配)

def fragment_index(spec: IntentSpec) -> dict[str, Fragment]:
    return {f.fragment_id: f for f in spec.semantic_fragments()}


def assert_path_valid(path: str) -> None:
    """供工具入口做路径卫生(非法即 ValueError——由 repair 转为工具错误观察)。"""
    normalize_path(path)
