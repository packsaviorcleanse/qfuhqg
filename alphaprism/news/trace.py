# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""P1 观测:JSONL trace(过程面)——复用 `nl2strat/trace.py` 的模式。

落 `data/news/traces/{run_id}.jsonl`,首行 `run_meta` 记录输入规模与预算,
之后每步动作、每次 critique 修正、每批结束、run 结束各写一行。

**为什么必须有**(目标形态 §八「全程可审计」):主表只保"一次判定"的结果,
两次 run 的标签差异(Agent 是概率性的)不落主表——那会污染计数口径。
**过程面落 trace**:Agent 原始输出、停法、修正前后值都在这里,可回放、可归因。

⚠️ `DATA_DIR` 在模块导入时绑定(与 `nl2strat/trace.py` 一致);测试一律
显式传 `base_dir`,避免写进 repo 的 `data/`(P0 已踩过"测试写生产库"的坑)。
"""
from __future__ import annotations

import json
import threading
from datetime import datetime
from pathlib import Path

from ..paths import DATA_DIR, ensure_user_dirs

TRACE_DIR = DATA_DIR / "news" / "traces"


class NewsTrace:
    """单 run 的事件流写入器(逐行 JSON)。"""

    def __init__(self, run_id: str, base_dir: Path | None = None) -> None:
        ensure_user_dirs()
        self.run_id = run_id
        self.dir = Path(base_dir) if base_dir else TRACE_DIR
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / f"{run_id}.jsonl"
        # ⚠️ **并发批次共用一个 trace**:`batch_concurrency > 1` 时多个线程同时
        # `event()`。`open(...,"a")` 的单次 `write()` 在多数平台上足够接近原子,
        # 但**不足以作为保证**——两个线程可能交错出半行 JSON,整个 trace 就废了
        # (trace 是"过程面"的唯一凭据,废了就无法回放归因)。故显式加锁。
        # 注意:加锁只保证**行不撕裂**,不保证跨线程的时间顺序
        # (并发下 `ts` 本来就不反映批次顺序)。
        self._lock = threading.Lock()

    def event(self, kind: str, **payload) -> dict:
        """写一行。`ts`/`run_id` 缺省补齐,调用方显式给的值优先。"""
        rec = dict(payload)
        rec.setdefault("ts", datetime.now().isoformat(timespec="milliseconds"))
        rec.setdefault("run_id", self.run_id)
        rec = {"kind": kind, **rec}
        line = json.dumps(rec, ensure_ascii=False, default=str) + "\n"
        with self._lock:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(line)
        return rec

    def start(self, **meta) -> None:
        """首行 run_meta:输入规模、批次数、预算。"""
        self.event("run_meta", **meta)

    def read_all(self) -> list[dict]:
        if not self.path.exists():
            return []
        with open(self.path, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]
