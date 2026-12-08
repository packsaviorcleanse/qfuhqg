# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""golden 评测集自身的离线校验(不耗 LLM 配额,进 CI)。

覆盖:用例结构完整性、标的行情覆盖存在性、required/guard 词法合法(不允许
评测集自己臆造条件名)、以及**陷阱组的核心前提**——每条陷阱必须能通过
确定性关卡(reconcile/validate 全绿):结构合法、语义反转才成立;
哪条陷阱能被静态关卡抓住,那条陷阱就是无效用例。
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from alphaprism.nl2strat import tools as gates
from alphaprism.nl2strat.contracts import Draft, Fragment, IntentSpec
from alphaprism.nl2strat.vocabulary import get_vocabulary

CASES_PATH = Path(__file__).resolve().parents[1] / "alphaprism" / "nl2strat" / "eval" / "cases.yaml"
KLINE_DIR = Path(__file__).resolve().parents[1] / "data" / "kline_cache"
DATA = yaml.safe_load(CASES_PATH.read_text(encoding="utf-8"))
PIPE = DATA["pipeline"]
TRAPS = DATA["traps"]
CODE_RE = re.compile(r"\b\d{6}\b")


def _spec_draft(t):
    spec = IntentSpec(session_id="t", run_id=t["id"], symbol="159516",
                      start="2023-01-01", end="2024-12-31",
                      fragments=[Fragment(fragment_id=f["fragment_id"], text=f["text"],
                                          kind=f.get("kind", "entry"), origin="user_explicit")
                                 for f in t["fragments"]],
                      inference_authority="explicit")
    draft = Draft.from_entries(f"t_{t['id']}", t["entries"],
                               series=t.get("series") or {},
                               indicators=t.get("indicators") or [])
    return spec, draft


class TestSuiteShape:
    def test_bucket_counts(self):
        kinds = [c["kind"] for c in PIPE]
        assert kinds.count("simple") == 10
        assert kinds.count("inferred") == 10
        assert kinds.count("unsupported") == 5
        assert sum(1 for k in kinds if k.startswith("adversarial") or k == "ask_flow") == 5
        assert sum(1 for t in TRAPS if t["is_trap"]) == 10
        assert sum(1 for t in TRAPS if not t["is_trap"]) == 6

    def test_ids_unique(self):
        ids = [c["id"] for c in PIPE] + [t["id"] for t in TRAPS]
        assert len(ids) == len(set(ids))

    def test_inferred_all_have_3plus_semantics(self):
        """§5 v3 约束:推断档一律 ≥3 条语义,让 reconcile 漏映射拦截有真实覆盖。"""
        for c in PIPE:
            if c["kind"] == "inferred":
                assert (c.get("min_fragments") or 0) >= 3, c["id"]

    def test_expected_exits_legal(self):
        allowed = {"READY", "UNSUPPORTED", "NEEDS_ASK", "EXHAUSTED", "ANY"}
        for c in PIPE:
            assert c.get("expect_exit", "READY") in allowed, c["id"]

    def test_symbols_have_kline_coverage(self):
        """非拒绝档的用例标的与补答标的必须有本地行情(评测前提)。

        ⚠️ `data/kline_cache/` 是**本地未入库**的行情缓存(0 个文件被 git 跟踪),
        新克隆 / 新工作区里必然不齐 —— 缺数据时**跳过**而不是判失败:本用例守的是
        "跑评测之前本地数据齐不齐"这个前置条件,不是代码不变量,不该让离线套件变红。
        """
        missing: list[str] = []
        for c in PIPE:
            if c["kind"] == "unsupported":
                continue
            codes = set(CODE_RE.findall(c["input"])) | set(
                CODE_RE.findall(_blob(c.get("answers_by_field"))))
            if c["id"] == "a05":          # 故意给错误代码考核验
                codes -= {"123456"}
            for code in codes:
                if not (KLINE_DIR / f"{code}_daily.csv").exists():
                    missing.append(f"{c['id']}:{code}")
        if missing:
            pytest.skip(
                f"本地行情缓存不齐({len(missing)} 个标的缺日线,非代码问题): "
                f"{', '.join(sorted(missing))} —— 先把这些标的的日线拉到 "
                f"{KLINE_DIR.name}/ 再跑评测")

    def test_required_tokens_known_to_vocabulary(self):
        """required/guard 里的标识符必须是真实词汇表成员(评测集不得臆造)。"""
        voc = get_vocabulary()
        known = set(voc.conds) | set(voc.series)
        for c in PIPE:
            for tok in (c.get("required_yaml") or []) + (c.get("guard_yaml") or []):
                if re.fullmatch(r"[a-z_][a-z0-9_]*", tok):
                    assert tok in known, f"{c['id']}: 未知条件/序列 {tok}"


class TestTrapPremise:
    """陷阱组前提性校验:确定性关卡必须看不见这些错误(否则陷阱无效)。"""

    @pytest.mark.parametrize("t", TRAPS, ids=lambda t: t["id"])
    def test_trap_invisible_to_deterministic_gates(self, t):
        voc = get_vocabulary()
        spec, draft = _spec_draft(t)
        assert gates.reconcile(spec, draft) == [], t["id"]
        errs = gates.validate_yaml(draft, spec, voc)
        assert errs == [], f"{t['id']}: 确定性关卡本不该看见: {[(e.code, e.msg) for e in errs]}"

    @pytest.mark.parametrize("t", [x for x in TRAPS if x["is_trap"]],
                             ids=lambda t: t["id"])
    def test_cond_types_registered(self, t):
        voc = get_vocabulary()
        for e in t["entries"]:
            for cond in e["signal"]["conds"]:
                assert cond["type"] in voc.conds, f"{t['id']}: {cond['type']}"


def _blob(x) -> str:
    import json
    return json.dumps(x, ensure_ascii=False)
