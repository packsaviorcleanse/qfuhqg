# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""盘前 golden 测试集:**确定性分层抽样** → Excel(供人工标注)。

为什么需要它(唯一能测"准确率"的东西):
    本轮所有读数都是**一致率**(两臂/两模型之间),不是准确率。要判断 L1 标的对不对,
    只能拿**人工标注**当基准 —— 见 docs/盘前方案-性能排查与整改建议.md §9.4 / §14.6。

设计要点(每条都是为了"事后能解释这个样本代表什么"):

  ① **抽样框固定且可复现**:默认取 L1 验收跑处理过的那个窗口
     (`.tmp/accept_l1.db`,run_id `20260927-2358-4ee4`,1,346 条);
     缺文件时回落到生产库 `data/alphaprism.db` 里"已有标签"的消息。
     ⚠️ 不用生产库 `news_raw` 的全表:它混了**两次采集**的并集(2,694 条),
        其中一半从未被任何一轮标注过,归因不了。

  ② **分层用的是"确定性信号",不是模型的输出** —— 用模型的预测分层会让
     准确率估计自带循环论证。信号来源:自选池名 / 关键词库(`planner.prestate`) /
     本地词表(宏观、公司事件、价格数字)。**一个消息只进一个层**(按优先级),
     但**所有命中的依据都记进 Excel**,可逐行审计。

  ③ **对安全关键层过采样**:`S1 价格数字`(price_echo 盲区,§13.4)与
     `S2 池内锚定`(驱动"池内锚定进灯")按 ≥40 条保底 —— 这两层直接决定灯色。

  ④ **固定随机种子**:`--seed`,默认 20260928;每层独立 `Random(f"{seed}:{层}")`,
     所以增删其它层不会改动本层的抽样结果。

  ⑤ 机器标签放**单独一张表**(`机器标签-先别看`):避免人工标注被锚定。
     填完再对比,否则测出来的不是"人 vs 机器",是"人抄机器"。

用法:
    python scripts/golden_sample.py                      # 200 条,默认种子
    python scripts/golden_sample.py --n 200 --seed 20260928
    python scripts/golden_sample.py --frame-db data/alphaprism.db

产出(默认 `data/golden/`,`data/` 已 gitignore):
    golden_200_<seed>.xlsx     —— 给人工标注
    golden_200_<seed>.meta.json —— 抽样方法/规模/分配表(自证材料)
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sqlite3
import sys
from collections import Counter, OrderedDict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DEFAULT_SEED = 20260928
DEFAULT_FRAME = ROOT / ".tmp" / "accept_l1.db"      # L1 验收跑的库副本
FALLBACK_FRAME = ROOT / "data" / "alphaprism.db"    # 生产库

# ---------------------------------------------------------------- 本地词表
#: 宏观 / 政策类(驱动"宏观利空进灯")
MACRO_WORDS = (
    "美联储", "鲍威尔", "联储", "央行", "人民银行", "国常会", "国务院", "发改委",
    "财政部", "证监会", "银保监", "金融监管", "商务部", "工信部", "统计局", "海关总署",
    "政治局", "两会", "白宫", "欧盟", "欧洲央行", "日本央行", "OPEC", "IMF", "世贸",
    "降息", "加息", "降准", "存款准备金", "利率", "LPR", "MLF", "逆回购", "流动性",
    "关税", "制裁", "出口管制", "实体清单", "反倾销", "汇率", "人民币", "美元指数",
    "非农", "CPI", "PPI", "GDP", "PMI", "社融", "信贷", "专项债", "国债", "财政政策",
    "货币政策", "刺激", "补贴", "监管",
)
#: 公司事件类
COMPANY_WORDS = (
    "业绩", "预告", "年报", "半年报", "季报", "净利", "营收", "利润", "亏损", "扭亏",
    "预增", "预减", "并购", "重组", "收购", "定增", "配股", "回购", "减持", "增持",
    "分红", "送转", "中标", "合同", "订单", "评级", "上调", "下调", "停牌", "复牌",
    "退市", "立案", "问询", "解禁", "股权激励", "量产", "投产", "新品", "获批",
    "专利", "供货", "扩产", "涨价", "提价", "调价",
)
#: 价格 / 行情播报特征(price_echo 高危区)
PRICE_WORDS = (
    "涨", "跌", "上涨", "下跌", "大涨", "大跌", "涨停", "跌停", "飙升", "跳水",
    "期货", "主力合约", "报价", "现货", "价格", "均价", "收盘", "开盘", "夜盘",
    "涨幅", "跌幅", "新高", "新低", "反弹", "回调",
)
#: 价格数字:必须"有数字"且"带单位/百分号",否则消息里的日期、序号会把所有消息都算进来
_NUM_UNIT = re.compile(r"\d+(?:\.\d+)?\s*(?:%|％|元|美元|点|个基点|bp|BP|吨|桶|盎司)")

#: 分层(优先级从上到下,一条消息只进一层)
STRATA = OrderedDict([
    ("S1_价格数字", "含价格/涨跌数字或行情播报特征 —— price_echo 误判的**高危区**(§13.4)"),
    ("S2_池内锚定", "命中自选池的标的或行业名 —— 直接决定能否「池内锚定」进灯"),
    ("S3_宏观政策", "命中宏观/政策词表 —— 灯的主要驱动来源"),
    ("S4_公司事件", "命中公司事件词表 —— scope=company 的主战场"),
    ("S5_其他", "以上都没命中 —— 兜底层,用来测「漏判/多判」"),
])


def _load_frame(frame_db: Path, conn_ro: bool = True):
    """→ (messages, machine_labels, meta)。消息按 id 升序(抽样前的稳定顺序)。"""
    uri = f"file:{frame_db}?mode=ro" if conn_ro else str(frame_db)
    c = sqlite3.connect(uri, uri=conn_ro)
    c.row_factory = sqlite3.Row
    cols = {r["name"] for r in c.execute("PRAGMA table_info(news_label)")}
    has_actor = "actor" in cols
    has_run = "run_id" in cols
    rows = c.execute(
        "SELECT r.id, r.ts, r.source, r.cross, r.text, "
        "       l.scope, l.polarity, l.severity, l.event_type, l.actor_id, "
        "       l.entities, l.inconsistent, l.degraded "
        + (", l.actor AS l1_actor" if has_actor else ", '' AS l1_actor")
        + (", l.run_id AS label_run" if has_run else ", '' AS label_run")
        + " FROM news_raw r JOIN news_label l ON l.message_id = r.id "
          "WHERE r.text IS NOT NULL AND r.text <> '' ORDER BY r.id").fetchall()
    msgs = [dict(r) for r in rows]
    # 机器标签(单独一张表,避免锚定)
    labels = [{k: m.get(k) for k in
               ("id", "scope", "polarity", "severity", "event_type", "l1_actor",
                "actor_id", "inconsistent", "degraded", "label_run")}
              for m in msgs]
    meta = {"frame_db": str(frame_db.relative_to(ROOT)) if frame_db.is_relative_to(ROOT)
            else str(frame_db),
            "frame_size": len(msgs)}
    c.close()
    return msgs, labels, meta


def _signals(msgs, pool_symbols, pool_industries):
    """给每条消息算**确定性**信号 → `{id: {"hits": {...}, "stratum": ...}}`。"""
    try:
        from alphaprism.planner.prestate import match_text
    except Exception:                                        # noqa: BLE001
        match_text = None
    out = {}
    for m in msgs:
        text = str(m["text"])
        hit: dict[str, list[str]] = {}
        # 价格/行情
        price_hits = [w for w in PRICE_WORDS if w in text]
        num = _NUM_UNIT.search(text)
        if num:
            price_hits.append(f"数字:{num.group(0).strip()}")
        if price_hits:
            hit["价格数字"] = price_hits[:4]
        # 池内锚定
        pool_hits = [n for n in pool_symbols if n and n in text]
        pool_hits += [n for n in pool_industries if n and n in text]
        if pool_hits:
            hit["池内"] = pool_hits[:4]
        # 宏观 / 政策
        macro = [w for w in MACRO_WORDS if w in text]
        if match_text is not None:
            try:
                macro += [h["category"] for h in match_text(text)
                          if h.get("polarity") == "利空"]
            except Exception:                                # noqa: BLE001
                pass
        macro = list(dict.fromkeys(macro))
        if macro:
            hit["宏观政策"] = macro[:5]
        # 公司事件
        comp = [w for w in COMPANY_WORDS if w in text]
        if comp:
            hit["公司事件"] = comp[:5]
        # 按优先级定层
        if "价格数字" in hit:
            stratum = "S1_价格数字"
        elif "池内" in hit:
            stratum = "S2_池内锚定"
        elif "宏观政策" in hit:
            stratum = "S3_宏观政策"
        elif "公司事件" in hit:
            stratum = "S4_公司事件"
        else:
            stratum = "S5_其他"
        out[m["id"]] = {"hits": hit, "stratum": stratum}
    return out


def _allocate(sizes: dict[str, int], n: int) -> dict[str, int]:
    """分层配额:安全关键层保底,其余按规模比例,最大余数法凑满 n。

    ⚠️ 保底是**刻意的过采样** —— S1(价格数字)与 S2(池内锚定)直接决定灯色,
    按自然比例只有几条,测不出这两层的准确率。
    """
    floors = {"S1_价格数字": 40, "S2_池内锚定": 40, "S3_宏观政策": 25,
              "S4_公司事件": 25, "S5_其他": 20}
    quota = {k: min(floors.get(k, 10), sizes.get(k, 0)) for k in STRATA}
    if sum(quota.values()) >= n:
        # ⚠️ 保底之和超过 n 时要**缩回来**(小框或小 n 会撞上),否则会抽超。
        #    从最"富余"的层开始削,直到刚好 n。
        while sum(quota.values()) > n:
            k = max((k for k in STRATA if quota[k] > 0),
                    key=lambda k: quota[k])
            quota[k] -= 1
        return quota
    left = n - sum(quota.values())
    if left > 0:
        # 按"层内还剩多少"比例分配剩余的
        rest = {k: sizes.get(k, 0) - quota[k] for k in STRATA if sizes.get(k, 0) > quota[k]}
        total = sum(rest.values()) or 1
        rem = []
        for k, avail in rest.items():
            want = left * avail / total
            add = min(int(want), avail)
            quota[k] += add
            rem.append((want - int(want), k))
        left = n - sum(quota.values())
        for _, k in sorted(rem, reverse=True):                # 最大余数法补齐
            if left <= 0:
                break
            if sizes.get(k, 0) > quota[k]:
                quota[k] += 1
                left -= 1
    return quota


def _sample(msgs, signals, quota, seed):
    by_stratum: dict[str, list[dict]] = {k: [] for k in STRATA}
    for m in msgs:                                            # msgs 已按 id 升序
        by_stratum[signals[m["id"]]["stratum"]].append(m)
    picked = []
    for k in STRATA:
        pool = by_stratum[k]
        take = min(quota.get(k, 0), len(pool))
        rng = random.Random(f"{seed}:{k}")                    # 每层独立 → 互不影响
        picked += rng.sample(pool, take)
    picked.sort(key=lambda m: m["id"])
    return picked, by_stratum


# ---------------------------------------------------------------- Excel
def _write_xlsx(path: Path, picked, signals, labels_by_id, quota, sizes, seed,
                meta, args, machine: dict | None = None) -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation
    from alphaprism.news.contract import (ENTITY_TYPE, EVENT_TYPE, POLARITY,
                                          SCOPE, SEVERITY)

    wb = Workbook()
    head_fill = PatternFill("solid", fgColor="DDEBF7")
    wrap = Alignment(wrap_text=True, vertical="top")
    head = Font(bold=True)

    # ---------- ① 待标注 ----------
    ws = wb.active
    ws.title = "待标注"
    cols = ["编号", "消息ID", "时间", "来源", "分层", "命中依据(自动)", "正文",
            "scope(待填)", "polarity(待填)", "severity(待填)", "event_type(待填)",
            "actor(待填,主体标准名)", "是否价格播报?(待填 y/n)", "备注(可选)"]
    ws.append(cols)
    for i, m in enumerate(picked, 1):
        sig = signals[m["id"]]
        # ⚠️ S5(兜底层)本来"什么也没命中" —— 但它的来源必须**可审计**,
        #    不能留空(留空看起来像"漏填")。占 62% 的层尤其需要写清。
        basis = ("; ".join(f"{k}:{'/'.join(v)}" for k, v in sig["hits"].items())
                 or "无命中(未命中池名/宏观词/公司事件词/价格数字)")
        ws.append([i, m["id"], str(m["ts"]), m["source"], sig["stratum"], basis,
                   str(m["text"]), "", "", "", "", "", "", ""])
    for c in ws[1]:
        c.font = head
        c.fill = head_fill
        c.alignment = Alignment(wrap_text=True, vertical="center")
    widths = [6, 9, 17, 8, 14, 34, 70, 14, 14, 12, 20, 22, 12, 20]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[chr(64 + i)].width = w
    for row in ws.iter_rows(min_row=2, max_row=ws.max_row):
        for c in row:
            c.alignment = wrap
    ws.freeze_panes = "A2"

    # ---------- ② 枚举(供下拉;放最后并隐藏) ----------
    we = wb.create_sheet("枚举")
    enum_cols = [("scope", sorted(SCOPE)), ("polarity", sorted(POLARITY)),
                 ("severity", sorted(SEVERITY)), ("event_type", sorted(EVENT_TYPE)),
                 ("实体类型(仅参考)", sorted(ENTITY_TYPE)),
                 ("是否价格播报", ["y", "n"])]
    for j, (name, vals) in enumerate(enum_cols, 1):
        we.cell(row=1, column=j, value=name).font = head
        for i, v in enumerate(vals, 2):
            we.cell(row=i, column=j, value=v)
        we.column_dimensions[chr(64 + j)].width = 20

    # ---------- 下拉校验(减少非法值,标注口径与契约一致) ----------
    last = ws.max_row
    for col_letter, enum_idx, nm in (("H", 1, "scope"), ("I", 2, "polarity"),
                                     ("J", 3, "severity"), ("K", 4, "event_type"),
                                     ("M", 6, "是否价格播报")):
        n_vals = len(enum_cols[enum_idx - 1][1])
        dv = DataValidation(
            type="list",
            formula1=f"=枚举!${chr(64 + enum_idx)}$2:${chr(64 + enum_idx)}${n_vals + 1}",
            allow_blank=True)
        dv.prompt = f"请从 {nm} 的封闭枚举里选(口径见『说明』)"
        ws.add_data_validation(dv)
        dv.add(f"{col_letter}2:{col_letter}{last}")

    # ---------- ③ 机器标签(先别看) ----------
    wm = wb.create_sheet("机器标签-先别看")
    wm.append(["⚠️ 先标完『待标注』再回来看这张表 —— 否则测的是「人抄机器」,不是准确率"])
    wm["A1"].font = Font(bold=True, color="C00000")
    _msrc = (machine or {}).get("model") or "(抽样框里的历史标签)"
    wm.append([f"机器标签来源: {_msrc}"])
    wm.append(["消息ID", "分层", "scope", "polarity", "severity", "event_type",
               "actor(机器给的原始串)", "actor_id(归一化)", "inconsistent", "degraded",
               "标签来自哪个 run"])
    for c in wm[3]:
        c.font = head
        c.fill = head_fill
    for m in picked:
        if machine:
            L = (machine.get("labels") or {}).get(str(m["id"]), {})
            L = {**L, "l1_actor": L.get("actor"), "label_run": machine.get("run_id")}
        else:
            L = labels_by_id.get(m["id"], {})
        wm.append([m["id"], signals[m["id"]]["stratum"], L.get("scope"),
                   L.get("polarity"), L.get("severity"), L.get("event_type"),
                   L.get("l1_actor") or "(该 run 未落库)", L.get("actor_id") or "",
                   L.get("inconsistent"), L.get("degraded"), L.get("label_run")])
    for i, w in enumerate([9, 14, 14, 12, 12, 20, 22, 16, 26, 10, 20], 1):
        wm.column_dimensions[chr(64 + i)].width = w
    wm.freeze_panes = "A4"

    # ---------- ④ 说明 ----------
    wd = wb.create_sheet("说明")
    alloc_rows = [[k, STRATA[k], sizes.get(k, 0), quota.get(k, 0),
                   f"{quota.get(k, 0) / max(1, sizes.get(k, 0)) * 100:.1f}%"]
                  for k in STRATA]
    lines = [
        ["盘前 golden 测试集 —— 抽样与标注说明"],
        [""],
        ["① 目的", "测 L1 的**准确率**(而不是一致率)。本轮所有读数都是一致率;"
                   "要判断标得对不对,只能拿人工标注当基准。"],
        ["② 抽样框", f"{meta.get('frame_db')}(run_id "
                     f"{labels_by_id.get(picked[0]['id'], {}).get('label_run') if picked else ''})"],
        ["", f"框内消息数 = {meta.get('frame_size')};本次抽 {args.n} 条"],
        ["", "⚠️ 这是**单窗口便利样本**(一晚的隔夜窗),结论只能推广到同类窗口;"
             "不覆盖「从未被标注过」的消息(那是覆盖率问题,不是准确率问题)。"],
        ["", f"**机器标签来源**:{(machine or {}).get('model') or '抽样框里的历史标签'}"
             f"{(chr(10) + '⚠️ 换模型会改标定(实测两个合格模型间 severity 一致率仅 69%),所以机器对照必须与**生产在用的模型**同源。') if machine else ''}"],
        ["③ 抽样方法", f"确定性分层 + 固定种子 {seed}(每层独立 RNG;最大余数法凑满)"],
        ["", "分层用**确定性信号**(池名/关键词库/词表/数字正则),**不用模型输出** —— "
             "否则准确率估计自带循环论证。一条消息只进一层(按优先级),"
             "但所有命中依据都写进『命中依据』列,可逐行审计。"],
        [""],
        ["分层", "含义 / 为什么这么分", "框内条数", "抽样条数", "抽样率"],
    ] + alloc_rows + [
        [""],
        ["④ 标注口径", "*** 请只用下面这几张封闭枚举,值必须从枚举里选(Excel 有下拉) ***"],
        ["scope", "macro_policy=宏观与政策 / industry=行业与产业 / company=公司基本面"],
        ["polarity", "bullish=利好 / bearish=利空 / neutral=中性"],
        ["severity", "high / medium / low。**与 polarity 正交** —— 中性消息也可能 high"],
        ["event_type", "15 类之一(见『枚举』表)。**有一条消歧规则最容易错**:"
                       "先看有没有**事件**,价格只是修饰 —— 「焦煤期货大涨」若没有事件主体"
                       "就是 price_echo;若有公司/政策动作,按那个事件标。"],
        ["actor", "事件的**主体**(执行动作的一方)的标准中文名;说不清就留空,**不要猜**"],
        ["是否价格播报", "y/n。这条**独立**于 event_type:用来交叉验证 price_echo 的判定"],
        ["备注", "拿不准的地方写一句(比如「像是在说涨价,但没主体」)"],
        [""],
        ["⑤ 已知偏差", "1) 机器标签来自**某一次** L1 跑(模型有非确定性),重跑会略有差异;"
                       "2) 抽样框只含「已有标签」的消息;3) 单窗口、且偏长假前(窗口 90h)。"],
        ["⑥ 怎么用", "填完发回,我按(a)各层字段准确率 (b)**危险错误率**(把高危标成低危/"
                      "把真事件标成 price_echo) (c)与机器标签的混淆矩阵 三张表出结果。"],
    ]
    for r in lines:
        wd.append(r)
    wd["A1"].font = Font(bold=True, size=13)
    wd.column_dimensions["A"].width = 16
    wd.column_dimensions["B"].width = 96
    for c in ("C", "D", "E"):
        wd.column_dimensions[c].width = 11
    for row in wd.iter_rows(min_row=1, max_row=wd.max_row):
        for c in row:
            c.alignment = Alignment(wrap_text=True, vertical="top")

    we.sheet_state = "hidden"
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)


def main() -> int:
    ap = argparse.ArgumentParser(description="盘前 golden 测试集分层抽样")
    ap.add_argument("--n", type=int, default=200)
    ap.add_argument("--seed", type=int, default=DEFAULT_SEED)
    ap.add_argument("--frame-db", default=None)
    ap.add_argument("--out", default=str(ROOT / "data" / "golden"))
    #: 机器标签的**现标**文件(由 `.tmp/label_golden_inkstone.py` 之类产出)。
    #: 不给就用抽样框里的历史标签 —— 但**跨模型比不得**:实测两个合格模型之间
    #: severity 一致率只有 69%,拿旧模型的标签当基准,量出来的不是"生产会错多少"。
    ap.add_argument("--machine-labels", default=None)
    #: 抽样漂移保护:同名产物已存在且**样本 id 不同**时,默认**拒绝覆盖**。
    #: ⚠️ 这条是踩出来的:抽样框默认指向 `.tmp/accept_l1.db`,而每一次验收跑都会
    #: **覆盖那个副本** —— 于是"重生成一次"会静默换成另一批消息,直接作废
    #: 人工已经标了一半的 golden 集。要么显式 `--force`,要么换 `--frame-db`。
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    machine = None
    if args.machine_labels:
        mp = Path(args.machine_labels)
        if mp.exists():
            machine = json.loads(mp.read_text(encoding="utf-8"))
            print(f"机器标签用现标文件:{mp.name}  模型={machine.get('model')!r} "
                  f"run={machine.get('run_id')!r}")
        else:
            print(f"⚠️ 找不到 {mp} → 回落到抽样框里的历史标签")

    frame = Path(args.frame_db) if args.frame_db else (
        DEFAULT_FRAME if DEFAULT_FRAME.exists() else FALLBACK_FRAME)
    if not frame.exists():
        print(f"✘ 抽样框不存在: {frame}", file=sys.stderr)
        return 2
    msgs, labels, meta = _load_frame(frame)
    labels_by_id = {L["id"]: L for L in labels}
    print(f"抽样框 {frame.name}:{len(msgs)} 条消息")

    # 自选池名(池内锚定信号)
    pool_symbols, pool_industries = set(), set()
    try:
        conn = sqlite3.connect(str(frame))
        conn.row_factory = sqlite3.Row
        from alphaprism.news.store import load_pool_view
        pv = load_pool_view(conn)
        pool_symbols = {s.get("name") for s in pv.symbols} | {s.get("symbol")
                                                              for s in pv.symbols}
        pool_industries = {i.get("name") for i in pv.industries}
        conn.close()
    except Exception as exc:                                 # noqa: BLE001
        print(f"⚠️ 自选池读取失败({str(exc)[:60]}) → S2 层可能偏小")
    print(f"池内名(标的 {len(pool_symbols)} / 行业 {len(pool_industries)})")

    signals = _signals(msgs, pool_symbols, pool_industries)
    sizes = Counter(s["stratum"] for s in signals.values())
    print("框内分层规模:", {k: sizes.get(k, 0) for k in STRATA})
    quota = _allocate(dict(sizes), args.n)
    picked, by_stratum = _sample(msgs, signals, quota, args.seed)
    got = Counter(signals[m["id"]]["stratum"] for m in picked)
    print(f"实抽 {len(picked)} 条:", dict(got))

    out = Path(args.out)
    xlsx = out / f"golden_{args.n}_{args.seed}.xlsx"
    meta_path = out / f"golden_{args.n}_{args.seed}.meta.json"
    picked_ids = [m["id"] for m in picked]
    # ★ 抽样漂移保护:产物已存在且样本 id 不同 → 默认**不覆盖**(人工标注很贵)
    if meta_path.exists() and not args.force:
        old = json.loads(meta_path.read_text(encoding="utf-8"))
        old_ids = old.get("sample_ids") or []
        if old_ids and old_ids != picked_ids:
            same = len(set(old_ids) & set(picked_ids))
            print(f"\n✘ **抽样结果变了,拒绝覆盖**(旧 {len(old_ids)} 条,新 {len(picked_ids)} 条,"
                  f"重合 {same} 条)。\n"
                  f"  多半是**抽样框被换掉了**(默认的 `.tmp/accept_l1.db` 会被每次验收跑覆盖)。\n"
                  f"  要么用 `--frame-db <原框>` 还原,要么确认要换样本再加 `--force`。\n"
                  f"  (旧框记录:{old.get('frame', {}).get('frame_db')} "
                  f"框内 {old.get('frame', {}).get('frame_size')} 条)", file=sys.stderr)
            return 3
    _write_xlsx(xlsx, picked, signals, labels_by_id, quota, dict(sizes), args.seed,
                meta, args, machine=machine)
    meta_out = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "seed": args.seed, "n_requested": args.n, "n_drawn": len(picked),
        "frame": meta, "strata_definition": STRATA,
        "frame_sizes": {k: sizes.get(k, 0) for k in STRATA},
        "quota": quota, "drawn": {k: got.get(k, 0) for k in STRATA},
        "machine_label_run": sorted({L.get("label_run") for L in labels
                                     if L.get("label_run")})[:3],
        "machine_label_model": (machine or {}).get("model") or "",
        "sample_ids": picked_ids,
    }
    meta_path.write_text(json.dumps(meta_out, ensure_ascii=False, indent=2),
                         encoding="utf-8")
    print(f"✔ 已写 {xlsx}")
    print(f"✔ 已写 {meta_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
