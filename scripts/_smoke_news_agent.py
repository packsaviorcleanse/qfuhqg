"""实盘冒烟:news Agent 单批跑通 + 契约校验(P1,2026-09)。

花 token(真实 LLM),**只在需要验证提示词可用性时跑**,不是单测。
覆盖设计关心的四类边界:价格播报 / 制裁(actor 子串碰撞源) / 监管立案 / 政策 + 公司财报。

用法:
    python scripts/_smoke_news_agent.py
"""
import io
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

from alphaprism.news.agent import run_agent
from alphaprism.news.contract import PoolView
from alphaprism.news.trace import NewsTrace

POOL = PoolView(
    industries=[{"code": "881121.TI", "name": "半导体"},
                {"code": "881101.TI", "name": "贵金属"}],
    symbols=[{"symbol": "688012", "name": "中微公司", "sectors": ["881121.TI"]},
             {"symbol": "600547", "name": "山东黄金", "sectors": ["881101.TI"]}],
)

RAW = [
    {"id": 101, "time": "2026-09-24T16:05", "source": "sina",
     "text": "焦煤、焦炭、纯碱期货大幅上涨,化工行业成本端压力缓解。"},
    {"id": 102, "time": "2026-09-24T18:20", "source": "em",
     "text": "美国国务院宣布对伊朗石油行业实施新一轮制裁,将多家实体列入实体清单。"},
    {"id": 103, "time": "2026-09-24T20:10", "source": "sina",
     "text": "证监会对某公司立案调查,因其涉嫌信息披露违法违规。"},
    {"id": 104, "time": "2026-09-25T02:30", "source": "em",
     "text": "美联储主席鲍威尔表示,若通胀数据持续回落,年内可能进一步降息。"},
    {"id": 105, "time": "2026-09-25T07:40", "source": "sina",
     "text": "中微公司发布业绩预告,预计前三季度净利润同比下降30%至40%。"},
]


def main() -> int:
    t0 = time.time()
    tr = NewsTrace("smoke-p1", base_dir=".tmp/traces")
    run = run_agent(RAW, POOL, run_id="smoke-p1", batch_size=25, trace=tr)
    print(f"\n=== 耗时 {time.time() - t0:.1f}s ===")
    print(json.dumps({k: v for k, v in run.report.items() if k != "stop_reasons"},
                     ensure_ascii=False, indent=2))
    print("stop_reasons:", run.report["stop_reasons"])
    for b in run.batches:
        print(f"\n--- {b.batch_id} stop={b.stop_reason} items={len(b.items)} "
              f"groups={len(b.groups)} calls={b.calls_used} degraded={b.degraded}")
        for it in b.items:
            print(json.dumps({
                "id": it.id, "scope": it.scope, "polarity": it.polarity,
                "severity": it.severity, "event_type": it.event_type,
                "transmission": it.transmission,
                "pool_impact": {"i": it.pool_impact.industries,
                                "s": it.pool_impact.symbols},
                "entities": [(e.name, e.type, e.role) for e in it.entities],
                "uncertain": it.uncertain_fields,
            }, ensure_ascii=False))
    missing = {m["id"] for m in RAW} - run.processed_ids()
    print("\n未覆盖 id:", sorted(missing) if missing else "无(全覆盖)")
    print("trace:", tr.path)
    return 0 if not missing and not run.report["degraded"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
