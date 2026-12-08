# -*- coding: utf-8 -*-
"""从 Agent trace 抢救**已被理解但没落库**的标签。

## 为什么需要

2026-09-25 实测:4 次 run(含一次 54/54 跑满 141 min 的)在**全库 32 张表里
0 行落库** —— 落库此前只在整轮结束后做一次,进程一没就全丢。
(该根因已由 `run_agent(on_wave=...)` + `pipeline._persist_wave` 修掉,
本脚本是**一次性抢救**历史损失。)

标签在 trace 的 `kind=action` 且 `action.tool=classify` 记录里:
`action.args.items` 就是当时送给模型的原文标签。**这是花过 token 的真实资产。**

## 关键限制(不夸大)

标签要挂到 `news_raw.id` 上。而 `news_raw` 的唯一键是
`(trade_date, ts, text)`,`id` 由 AUTOINCREMENT 分配 ——
**后续 run 重新插入同一批消息时会拿到新的 id**。故本脚本**只抢救 id 仍能在
`news_raw` 里找到的行**,其余如实报为"不可挽回",绝不猜、不硬塞。

实测:19:56 那轮 461 条标签 **99.6%** 可挂;15:26 那轮 1179 条只有 1 条可挂。

⚠️ `trade_date` **取自 `news_raw` 行本身**,不是从 `run_id` 推 ——
实测两者**不一致**:`run_id=20260925-1956` 的行 `trade_date=2026-09-28`
(窗口锚定到下一交易日,见 P0 缺陷 ①)。从 run_id 推会写错日期。

## 用法

    python scripts/recover_labels.py                     # 列出可抢救的(默认 dry-run)
    python scripts/recover_labels.py --apply             # 真写库
    python scripts/recover_labels.py --trace <文件>       # 指定 trace
    python scripts/recover_labels.py --db <库>            # 指定库(默认生产库)

⚠️ 默认 **dry-run**。写库前请先备份 `data/alphaprism.db`。
"""
from __future__ import annotations

import argparse
import io
import json
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from alphaprism.db import DEFAULT_DB, connect, init_db      # noqa: E402

#: trace 默认目录
TRACE_DIR = Path(__file__).resolve().parent.parent / "data" / "news" / "traces"


def load_trace_labels(path: Path) -> tuple[dict, dict[str, dict[int, dict]]]:
    """trace JSONL → `(run_meta, {batch_id: {message_id: label_dict}})`。

    只读 `kind=action` / `action.tool=classify` —— 那是**模型当时真正输出**的标签。
    `kind=classify` 记录只有 `ids`(没有标签内容),不能用来重建。
    """
    meta: dict = {}
    out: dict[str, dict[int, dict]] = {}
    with io.open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            kind = rec.get("kind")
            if kind == "run_meta":
                meta = rec
            elif kind == "action" and rec.get("tool") == "classify":
                items = ((rec.get("action") or {}).get("args") or {}).get("items") or []
                bucket = out.setdefault(rec.get("batch_id") or "?", {})
                for it in items:
                    if isinstance(it, dict) and isinstance(it.get("id"), int):
                        bucket[it["id"]] = it
    return meta, out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="从 trace 抢救未落库的标签")
    ap.add_argument("--trace", default="", help="trace 文件(默认:扫整个 trace 目录)")
    ap.add_argument("--db", default=str(DEFAULT_DB), help="目标库(默认生产库)")
    ap.add_argument("--apply", action="store_true",
                    help="真写库(默认 dry-run,只报告)")
    ap.add_argument("--run-id", default="", help="覆盖写入时用的 run_id(默认取 trace 的)")
    args = ap.parse_args(argv)

    if args.trace:
        traces = [Path(args.trace)]
    else:
        traces = sorted(TRACE_DIR.glob("*.jsonl"))
    if not traces:
        print(f"没找到 trace:{TRACE_DIR}")
        return 2

    print(f"目标库:{args.db}")
    print(f"模式:{'★ 真写库' if args.apply else 'dry-run(只报告,不写)'}\n")

    conn = connect(args.db)
    conn.row_factory = sqlite3.Row
    if args.apply:
        init_db(conn)          # 保证新列(reused_count 等)已迁移

    from alphaprism.news.agent import label_from_dict
    from alphaprism.news.contract import BatchResult
    from alphaprism.news.normalize import normalize_batch, effective_alias_table
    from alphaprism.news.store import persist_labels
    from alphaprism.news.workflow import check_self_consistency

    try:
        alias = effective_alias_table()
    except Exception:                                    # noqa: BLE001
        alias = {}

    # ⚠️ trade_date 权威来源是 news_raw 行本身(不是 run_id)
    rowmap = {int(r["id"]): (str(r["trade_date"]), str(r["text"] or ""))
              for r in conn.execute("SELECT id, trade_date, text FROM news_raw")}
    print(f"库内 news_raw:{len(rowmap)} 行\n")

    grand_written = 0
    for tp in traces:
        meta, batches = load_trace_labels(tp)
        total = sum(len(v) for v in batches.values())
        if not total:
            print(f"--- {tp.name}:无标签记录")
            continue
        rid = args.run_id or meta.get("run_id") or tp.stem
        print(f"--- {tp.name}")
        print(f"    run_id={rid}")
        print(f"    trace 里 {total} 条标签 / {len(batches)} 批")

        # 按 **trade_date** 分桶 —— 一次 persist_labels 只能写一个日期
        per_date: dict[str, dict[str, list]] = defaultdict(
            lambda: {"items": [], "ids": []})
        reject = Counter()
        missing = 0
        for bid, idmap in sorted(batches.items()):
            for mid, d in idmap.items():
                hit = rowmap.get(mid)
                if hit is None:
                    missing += 1      # ⚠️ 原文已不在库里 → 挂不上,不硬塞
                    continue
                try:
                    lab = label_from_dict(d)
                except Exception as exc:                    # noqa: BLE001
                    reject[f"{type(exc).__name__}: {str(exc)[:70]}"] += 1
                    continue
                b = per_date[hit[0]]
                b["items"].append((bid, lab))
                b["ids"].append(mid)

        n_ok = sum(len(b["items"]) for b in per_date.values())
        print(f"    可挂到现存 news_raw:{n_ok} 条({n_ok / total:.1%})")
        if missing:
            print(f"    原文已不在库(挂不上,如实丢弃):{missing} 条")
        for k, v in reject.most_common(5):
            print(f"    过不了当前契约(丢弃 {v} 条):{k}")
        for d, b in sorted(per_date.items()):
            print(f"    trade_date={d}:{len(b['items'])} 条")

        if not n_ok:
            print("    ⇒ 无可抢救内容\n")
            continue

        if not args.apply:
            print(f"    ⇒ dry-run:将会写 {n_ok} 行(加 --apply 才真写)\n")
            continue

        for d, b in sorted(per_date.items()):
            by_batch: dict[str, list] = defaultdict(list)
            for bid, lab in b["items"]:
                by_batch[bid].append(lab)
            results, flat = [], []
            for bid, labs in sorted(by_batch.items()):
                ids = sorted(x.id for x in labs)
                results.append(BatchResult(batch_id=bid, items=labs,
                                           processed_ids=ids, input_ids=ids,
                                           stop_reason="finalized", calls_used=0))
                flat.extend(labs)
            amap = normalize_batch(flat, alias)
            texts = {i: rowmap[i][1] for i in (x.id for x in flat)}
            inc = {it.id: check_self_consistency(it, texts.get(it.id, ""))
                   for it in flat}
            inc = {k: v for k, v in inc.items() if v}
            n = persist_labels(conn, rid, d, results, amap, inc,
                               overwrite_own_run=True)
            grand_written += n
            print(f"    ✔ trade_date={d} 已写 {n} 行")
        print()

    if args.apply:
        total_rows = conn.execute("SELECT COUNT(*) FROM news_label").fetchone()[0]
        print(f"完成:本次写 {grand_written} 行;news_label 现有 {total_rows} 行")
        print("提示:下一轮盘前会自动复用这些标签(零 LLM 调用)。")
    else:
        print("dry-run 结束。确认无误后加 --apply 真写。")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
