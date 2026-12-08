# -*- coding: utf-8 -*-
"""重放单个 eval 用例并 tee 全部 LLM 响应(诊断 s03 语义裁决)。"""
import json
import sys

sys.path.insert(0, r"E:\AgentProjects\AlphaPrism-web-nl2strat")

from alphaprism.llm import chat as llm_chat
from alphaprism.nl2strat.session import Session
from alphaprism.config import Config
import yaml

case_id = sys.argv[1]
cases = yaml.safe_load(open(r"alphaprism\nl2strat\eval\cases.yaml", encoding="utf-8"))
case = next(c for c in cases["pipeline"] + cases["traps"] if c["id"] == case_id)

_cfg = Config()
if len(sys.argv) > 2 and sys.argv[2] == "zhipu_only":
    _cfg._data.setdefault("llm", {})["profiles"] = [
        p for p in _cfg.get("llm", "profiles", default=[])
        if p.get("provider") != "sensenova"]

_tee = open(rf"data\_replay_{case_id}.log", "a", encoding="utf-8")


def chat_port(messages, **kw):
    kw["cfg"] = _cfg
    out = llm_chat(messages, **kw)
    _tee.write("=== PROMPT tail ===\n" + str(messages[-1]["content"])[-400:] + "\n")
    _tee.write("=== RESP ===\n" + str(out) + "\n\n")
    _tee.flush()
    return out


def ask(q):
    return {"symbol": "159928"}.get(q.field_hint, "159928,2023-01-01,2024-12-31")


sess = Session(chat=chat_port, ask_fn=ask, out_dir=r"data\nl2strat\out",
               db_path=r"data\nl2strat\eval\_replay.db",
               trace_dir=r"data\nl2strat\eval\traces")
so = sess.run(case["input"])
_tee.write(f"=== RESULT {so.exit_status} ===\n{so.reason}\n")
print(case_id, so.exit_status, "|", (so.reason or "")[:300])
