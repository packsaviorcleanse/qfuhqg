# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""golden 评测前置:补齐用例标的的日线缓存(评测环境 fixture,不是产品改动)。"""
import sys

sys.path.insert(0, r"E:\AgentProjects\AlphaPrism-web-nl2strat")

from backtest_engine.stock_fetch import ensure_stock_cache

for code in ("159915", "159928", "159995", "159516"):   # 裸 6 位(check_data_gate 口径)
    try:
        p = ensure_stock_cache(code, "2019-07-01")
        print(code, "OK", p)
    except Exception as exc:  # noqa: BLE001
        print(code, "FAIL", type(exc).__name__, exc)
