# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""golden 报告汇总(r84 验收)。"""
import json
import sys

recs = []
for line in open(sys.argv[1], encoding="utf-8"):
    r = json.loads(line)
    if "exit_status" in r:
        recs.append(r)
    else:
        print("SUMMARY:", json.dumps(r, ensure_ascii=False)[:600])
n = len(recs)
ok = sum(1 for r in recs if r["verdict"]["pass"])
print(f"pass {ok}/{n} = {ok / n:.0%}")
for r in recs:
    mark = "PASS" if r["verdict"]["pass"] else "FAIL"
    jr = ";".join(r["verdict"].get("reasons") or [])[:80]
    print(f"{r['id']:5s} {r['exit_status']:10s} {mark}  {(r['reason'] or '')[:60]:60s} | {jr}")
