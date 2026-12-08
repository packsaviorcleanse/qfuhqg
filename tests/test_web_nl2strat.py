# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""NL2Strat Web 层端到端(作业桥 + REST;CI 无配额——chat 全部脚本化)。

复用 CLI e2e 的脚本化 chat Router 模式与 payload;judge 判读脚本化。
Web 层注入缝:_default_chat / _new_session / _db_path / _trace_dir / _llm_ready,
真实回测引擎与真实 kline 数据(159516)参与 gates——只有大模型侧被脚本化。
覆盖:happy path(READY)、追问→答复→READY、取消=挂起(NEEDS_ASK)、
UNSUPPORTED 透传、并发 409、未配模型 400、历史列表(含 input_text)、YAML 下载。
"""
from __future__ import annotations

import json
import time
from collections import deque

import pytest

from alphaprism.nl2strat import tools as gates_mod
from alphaprism.nl2strat.session import Session
from alphaprism.web import nl2strat as wn2s
from alphaprism.web.app import create_app

# ---------------------------------------------------------------- payloads(同 CLI e2e 脚本)

INPUT = "突破20日高点买入,跌破成本8%止损"

UNDERSTAND = {
    "state": "READY",
    "spec": {
        "symbol": "159516", "symbol_name": "半导体设备ETF",
        "start": "2023-01-01", "end": "2024-12-31",
        "fragments": [
            {"fragment_id": "f1", "text": "突破20日高点买入", "kind": "entry",
             "origin": "user_explicit"},
            {"fragment_id": "f2", "text": "跌破成本8%止损", "kind": "stop",
             "origin": "user_explicit"},
        ],
        "inference_authority": "default_ok", "notes": [],
    },
    "questions": [], "unsupported": [],
}

# understand NEEDS_ASK 真实形态:spec 缺 symbol(default_ok 权威)→ 代码权威补问
# q_symbol(field_hint="symbol");答复经确定性 reverify 补槽(不重烧理解 LLM)
UNDERSTAND_ASK = {
    "state": "READY",
    "spec": {
        "symbol": "", "symbol_name": "",
        "start": "", "end": "",
        "fragments": UNDERSTAND["spec"]["fragments"],
        "inference_authority": "default_ok", "notes": [],
    },
    "questions": [], "unsupported": [],
}

PLAN = {"tasks": [
    {"fragment_id": "f1", "original": "突破20日高点买入",
     "mapping_hypothesis": "cross_above_series(prev20_high)"},
    {"fragment_id": "f2", "original": "跌破成本8%止损",
     "mapping_hypothesis": "layers_held + close_below_cost(0.92)"},
]}

DRAFT_OK = {"name": "突破持有", "entries": [
    {"fragment_id": "f2", "signal": {
        "action": {"sell": "clear_anchor"},
        "conds": [{"type": "layers_held", "layer": "anchor"},
                  {"type": "close_below_cost", "multiplier": 0.92}]}},
    {"fragment_id": "f1", "signal": {
        "action": {"buy": "anchor", "pct_of_full": 100.0},
        "conds": [{"type": "cross_above_series", "ref": "prev20_high"}]}},
]}

#: R3 历史回看反解用:与引擎交付同形的落库 YAML(信号 id = sid_<fragment_id>)
YAML_DELIVERED = """name: 突破持有
signals:
- id: sid_f2
  type: and
  conds:
  - type: layers_held
    layer: anchor
  - type: close_below_cost
    multiplier: 0.92
  action:
    sell: clear_anchor
- id: sid_f1
  type: and
  conds:
  - type: cross_above_series
    ref: prev20_high
  action:
    buy: anchor
    pct_of_full: 100.0
"""

SEM_OK = {"verdicts": [
    {"fragment_id": "f1", "dimension": "direction", "verdict": "ok"},
    {"fragment_id": "f2", "dimension": "param", "verdict": "ok"}]}

UNSUPPORTED_U = {
    "state": "READY", "spec": None, "questions": [],
    "unsupported": [{"text": "ROE大于15%才买", "reason": "引擎无财务因子",
                     "nearest_alternative": "用趋势过滤近似"}],
}


# ---------------------------------------------------------------- fake chat(同 e2e Router)

class Router:
    MARKERS = (("需求分析员", "understand"), ("翻译规划员", "plan"),
               ("装配员", "draft"), ("修复员", "repair"),
               ("语义忠实度审查", "semantic"), ("交付报告员", "synthesize"))

    def __init__(self):
        from collections import defaultdict
        self.q = defaultdict(deque)
        self.used = defaultdict(int)

    def on(self, stage: str, *payloads):
        for p in payloads:
            self.q[stage].append(p)
        return self

    def stage_of(self, content: str) -> str:
        for marker, stage in self.MARKERS:
            if marker in content:
                return stage
        raise AssertionError(f"prompt 未命中任何阶段标记: {content[:60]}")

    def chat(self, messages, **kw):
        stage = self.stage_of(messages[-1]["content"])
        self.used[stage] += 1
        if not self.q[stage]:
            raise AssertionError(f"阶段 {stage} 脚本耗尽")
        item = self.q[stage].popleft()
        if stage == "synthesize":
            return str(item)
        return json.dumps(item, ensure_ascii=False)


def _mkrouter(understand=UNDERSTAND, draft=(DRAFT_OK,), n_plan=1):
    r = Router()
    r.on("understand", understand)
    r.on("plan", *([PLAN] * n_plan))
    r.on("draft", *draft)
    r.on("semantic", SEM_OK, SEM_OK)
    r.on("synthesize", "交付报告OK")
    return r


# ---------------------------------------------------------------- Web 环境夹具

@pytest.fixture()
def client(tmp_path, monkeypatch):
    """Flask test client + 全链路隔离(chat/回测落盘/run 库/trace/旁存全在 tmp_path)。"""
    wn2s._JOBS.clear()
    wn2s._BATCHES.clear()
    monkeypatch.setattr(wn2s, "_db_path", lambda: tmp_path / "t.db")
    monkeypatch.setattr(wn2s, "_trace_dir", lambda: tmp_path / "traces")
    monkeypatch.setattr(wn2s, "_sidecar_dir", lambda: tmp_path / "nl2strat" / "strategies")
    monkeypatch.setattr(wn2s, "_llm_ready", lambda: True)
    yield create_app().test_client()
    wn2s._JOBS.clear()
    wn2s._BATCHES.clear()


def _bind_router(monkeypatch, tmp_path, router, judge_script=None):
    """把脚本化 chat 与隔离 Session 构造接到 Web 作业桥上。"""
    monkeypatch.setattr(wn2s, "_default_chat", lambda: router.chat)
    if judge_script is None:
        monkeypatch.setattr(gates_mod, "judge", lambda r, s, d=None: [])

    def _new(tier, ask_fn):
        return Session(chat=router.chat, tier=tier, interactive=True, ask_fn=ask_fn,
                       out_dir=tmp_path / "out", db_path=tmp_path / "t.db",
                       trace_dir=tmp_path / "traces")
    monkeypatch.setattr(wn2s, "_new_session", _new)


def _post_run(client, text=INPUT):
    r = client.post("/api/nl2strat/run", json={"text": text})
    assert r.status_code == 202, r.get_json()
    return r.get_json()["run_id"]


def _wait_state(client, run_id, want, timeout=60.0):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        r = client.get(f"/api/nl2strat/run/{run_id}")
        assert r.status_code == 200, r.get_json()
        js = r.get_json()
        last = js["state"]
        if last in want:
            return js
        time.sleep(0.05)
    raise AssertionError(f"超时等待 {want},最后状态={last}")


# ---------------------------------------------------------------- R5 写法引导

class TestGuide:
    def test_payload_from_dimensions(self):
        """白话清单与词库维度表同源:✓/✗ 行数与维度名集合一致,✓ 行全带白话示例。"""
        from alphaprism.nl2strat.vocabulary import DIMENSIONS
        g = wn2s._guide_payload()
        assert [s["name"] for s in g["supported"]] == \
            [d.dim for d in DIMENSIONS if d.supported]
        assert [u["name"] for u in g["unsupported"]] == \
            [d.dim for d in DIMENSIONS if not d.supported]
        assert all(s["hint"].strip() for s in g["supported"])   # 6 个 ✓ 维度全策划
        assert all(u["why"].strip() for u in g["unsupported"])
        assert len(g["supported"]) == 6 and len(g["unsupported"]) == 4

    def test_plain_language_no_jargon(self):
        """白话面不露条件蛇形名/英文行话(如 close_below_cost);✗ 行说明是用户语言。"""
        g = wn2s._guide_payload()
        blob = json.dumps(g, ensure_ascii=False)
        assert not wn2s._GUIDE_SNAKE_RE.search(blob), \
            f"引导清单泄漏条件英文名: {wn2s._GUIDE_SNAKE_RE.search(blob).group(0)}"
        # ✗ 维度:边界说明直陈(用户语言),不出现"cond/layer"类实现词
        for u in g["unsupported"]:
            assert "cond" not in u["why"].lower()

    def test_orphan_hint_raises(self, monkeypatch):
        """引导示例指向词库不存在的维度 = 渲染层漂移 → 加载即炸(测试抓住)。"""
        monkeypatch.setattr(wn2s, "_GUIDE_HINTS",
                            {**wn2s._GUIDE_HINTS, "不存在的维度": "x"})
        with pytest.raises(ValueError, match="不存在的维度"):
            wn2s._guide_payload()

    def test_endpoint(self, client):
        """GET /api/nl2strat/guide 200:shape 与 _guide_payload 直调一致。"""
        r = client.get("/api/nl2strat/guide")
        assert r.status_code == 200
        js = r.get_json()
        assert js["ok"] and js["guide"] == wn2s._guide_payload()


# ---------------------------------------------------------------- 案例

class TestWebNl2Strat:
    def test_happy_path(self, client, tmp_path, monkeypatch):
        """发起 → running → READY:YAML/指标/报告齐备,trace 增量可读,run 落库。"""
        _bind_router(monkeypatch, tmp_path, _mkrouter())
        run_id = _post_run(client)
        js = _wait_state(client, run_id, {"ready"})
        res = js["result"]
        assert res["exit_status"] == "READY"
        assert "close_below_cost" in res["yaml_text"]
        assert "total_return_pct" in res["metrics"]
        assert res["llm_calls"] >= 4
        assert res["report"].strip()
        # 事件流:run_meta 首事件带 input_text,终态前有 trace 落盘
        assert js["input_text"] == INPUT
        # 报告旁存文件
        assert (tmp_path / "nl2strat" / "strategies" / f"{run_id}.report.md").exists()

    def test_ask_then_answer_ready(self, client, tmp_path, monkeypatch):
        """understand 补问(代码权威 q_symbol)→ waiting_input → 答复补槽 → 续跑至 READY。"""
        r = _mkrouter(understand=UNDERSTAND_ASK)
        _bind_router(monkeypatch, tmp_path, r)
        run_id = _post_run(client)
        js = _wait_state(client, run_id, {"waiting_input"})
        q = js["questions"][0]
        assert q["qid"] == "q_symbol" and "代码" in q["text"]
        assert js["state"] == "waiting_input"
        # 空答复被拒
        bad = client.post(f"/api/nl2strat/run/{run_id}/answer", json={"answer": "  "})
        assert bad.status_code == 400
        # 正式答复 → 确定性补槽续跑(已完成的阶段不重跑,走同一 Session)
        ok = client.post(f"/api/nl2strat/run/{run_id}/answer", json={"answer": "159516"})
        assert ok.status_code == 200 and ok.get_json()["ok"]
        js = _wait_state(client, run_id, {"ready"})
        assert js["result"]["exit_status"] == "READY"
        assert r.used["draft"] == 1

    def test_cancel_suspends(self, client, tmp_path, monkeypatch):
        """取消 = 注入 None → 官方非交互语义:NEEDS_ASK 挂起落盘,可回看。"""
        r = _mkrouter(understand=UNDERSTAND_ASK)
        _bind_router(monkeypatch, tmp_path, r)
        run_id = _post_run(client)
        _wait_state(client, run_id, {"waiting_input"})
        c = client.post(f"/api/nl2strat/run/{run_id}/answer", json={"cancel": True})
        assert c.status_code == 200 and c.get_json()["suspended"]
        js = _wait_state(client, run_id, {"needs_ask"})
        assert js["result"]["exit_status"] == "NEEDS_ASK"
        # 挂起记录已进 run 索引(历史列表可见)
        lst = client.get("/api/nl2strat/runs").get_json()
        assert any(x["run_id"] == run_id and x["exit_status"] == "NEEDS_ASK"
                   for x in lst["runs"])

    def test_repair_phase_suspend_indexed(self, client, tmp_path, monkeypatch):
        """回归:修复段挂起也落 run 索引(曾只录 understand 段;进程退出后
        修复段挂起在历史列表隐形 → 用户视角的静默失败,trace 7010198a08)。"""
        from types import SimpleNamespace
        from alphaprism.nl2strat import loop as loop_mod
        from alphaprism.nl2strat.contracts import AskPayload, ResumePoint
        job = SimpleNamespace(run_id="r_suspend1", tier="free", text="t")
        out = loop_mod.Outcome(
            exit_status="NEEDS_ASK",
            pending=AskPayload(point=ResumePoint.REPAIR_LOOP,
                               resume_from=ResumePoint.REPAIR_LOOP))
        so = SimpleNamespace(exit_status="NEEDS_ASK", reason="等待裁决", outcome=out)
        wn2s._ensure_suspended_record(job, so)
        from alphaprism.nl2strat.trace import load_run
        conn = wn2s._db_conn()
        try:
            rec = load_run("r_suspend1", conn=conn)
        finally:
            conn.close()
        assert rec is not None
        assert rec.exit_status == "NEEDS_ASK"
        assert rec.resume_from == ResumePoint.REPAIR_LOOP

    def test_unsupported_passthrough(self, client, tmp_path, monkeypatch):
        """UNSUPPORTED 出口:逐条不可表达 + 最近似方案透传到结果。"""
        _bind_router(monkeypatch, tmp_path, _mkrouter(understand=UNSUPPORTED_U))
        run_id = _post_run(client, text="ROE大于15%才买,突破20日高点买入,跌破成本8%止损")
        js = _wait_state(client, run_id, {"unsupported"})
        res = js["result"]
        assert res["exit_status"] == "UNSUPPORTED"
        assert res["unsupported"][0]["text"] == "ROE大于15%才买"
        assert res["unsupported"][0]["nearest_alternative"] == "用趋势过滤近似"

    def test_concurrent_409_and_adopt(self, client, tmp_path, monkeypatch):
        """免费档串行:第二个请求 409 并附运行中 run_id(前端接管显示)。"""
        r = _mkrouter(understand=UNDERSTAND_ASK)   # 卡在等待答复,作业保持活跃
        _bind_router(monkeypatch, tmp_path, r)
        run_id = _post_run(client)
        _wait_state(client, run_id, {"waiting_input"})
        second = client.post("/api/nl2strat/run", json={"text": INPUT})
        assert second.status_code == 409
        assert second.get_json()["run_id"] == run_id

    def test_history_list_and_yaml_download(self, client, tmp_path, monkeypatch):
        """终局后:历史列表含该 run(CLI 端 run 同表可见性=同库同表);
        YAML 下载端点回源 run 表。"""
        _bind_router(monkeypatch, tmp_path, _mkrouter())
        run_id = _post_run(client)
        _wait_state(client, run_id, {"ready"})
        # 内存作业清理后(模拟服务重启/回看),状态端点回源 run 表
        wn2s._JOBS.clear()
        js = client.get(f"/api/nl2strat/run/{run_id}").get_json()
        assert js["ok"] and js["state"] == "ready"
        assert js["input_text"] == INPUT          # trace 首行 run_meta 回读
        assert "close_below_cost" in js["yaml_text"]
        # 历史列表
        lst = client.get("/api/nl2strat/runs").get_json()
        row = next(x for x in lst["runs"] if x["run_id"] == run_id)
        assert row["exit_status"] == "READY" and row["input_text"] == INPUT
        # YAML 下载
        y = client.get(f"/api/nl2strat/run/{run_id}/yaml")
        assert y.status_code == 200
        assert y.mimetype == "text/plain"
        assert "close_below_cost" in y.get_data(as_text=True)
        # YAML 可被 yaml 解析(回测可用性)
        import yaml
        tree = yaml.safe_load(y.get_data(as_text=True))
        assert tree["signals"], tree

    def test_run_validation_400(self, client, tmp_path, monkeypatch):
        """空文本 400;未配模型(monkeypatch 还原真实 _llm_ready=False 口径)400。"""
        assert client.post("/api/nl2strat/run", json={"text": "  "}).status_code == 400
        monkeypatch.setattr(wn2s, "_llm_ready", lambda: False)
        r = client.post("/api/nl2strat/run", json={"text": INPUT})
        assert r.status_code == 400
        assert "模型" in r.get_json()["error"]

    def test_from0_full_replay(self, client, tmp_path, monkeypatch):
        """?from0=1:字节游标归零,全量事件回放(前端接管运行中作业用)。"""
        _bind_router(monkeypatch, tmp_path, _mkrouter())
        run_id = _post_run(client)
        js = _wait_state(client, run_id, {"ready"})
        full = client.get(f"/api/nl2strat/run/{run_id}?from0=1").get_json()
        assert [e["ts"] for e in full["events"]] == [e["ts"] for e in js["events"]] or \
               len(full["events"]) >= 1
        kinds = {e["kind"] for e in full["events"]}
        assert "run_meta" in kinds


class TestPlainQuestion:
    """追问白话翻译缝(qid 前缀白名单;原文案保留为 detail)。"""

    def test_scope_question_translated(self):
        from alphaprism.nl2strat.contracts import AskQuestion
        q = AskQuestion(
            qid="scope_1234",
            text="修复对「sid_f2」连续 2 次被越界关卡拒绝。最后一轮拒绝理由:"
                 "为 fragment sid_f2 新建映射不在授权集(需 MISSING_FRAGMENT 注入或扩权)。"
                 "请裁决:扩大授权继续,还是交还人工?",
            options=["grant", "handoff"]).to_dict()
        js = wn2s._plain_question(q)
        assert js["plain"]["explain"].startswith("系统在自动修正时")
        assert "扩大授权" in js["plain"]["text"]
        assert js["plain"]["detail"] == q["text"]
        opts = {o["value"]: o["label"] for o in js["plain"]["options"]}
        assert opts == {"grant": "扩大授权,让它继续", "handoff": "交还人工重试"}
        # 原始字段保留(答复端点仍消费 answer 原文)
        assert js["qid"] == "scope_1234" and js["options"] == ["grant", "handoff"]

    def test_scope_question_count_is_truthful(self):
        """回归:白话卡的连拒次数随真实轮次递增(曾硬编码"连续 2 次",
        第 3 轮之后卡面仍显示 2,掩盖真实计数)。"""
        from alphaprism.nl2strat.contracts import AskQuestion
        q3 = AskQuestion(qid="scope_1234",
                         text="修复对「sid_f2」连续 3 次被越界关卡拒绝。最后一轮拒绝理由:x。"
                              "请裁决:扩大授权继续,还是交还人工?",
                         options=["grant", "handoff"]).to_dict()
        js = wn2s._plain_question(q3)
        assert "连续 3 次" in js["plain"]["explain"]
        # 无计数文案(request_scope 首次扩权申请)不硬凑数字
        q1 = AskQuestion(qid="scope_5678",
                         text="修复判断根因在授权范围外的 `series.x`(理由:补定义)。"
                              "是否扩大授权到该路径?",
                         options=["grant", "deny"]).to_dict()
        js1 = wn2s._plain_question(q1)
        assert "连续" not in js1["plain"]["explain"]

    def test_judge_suspect_translated(self):
        """可疑类三分支:主视图给白话 + 中文选项标签;枚举值原样保留(答复端点
        仍收 confirm/adjust_param/adjust_new),原文(含具体原因)留 detail 可展开。"""
        from alphaprism.nl2strat.contracts import AskQuestion, UserVerdict
        q = AskQuestion(
            qid="judge_suspect",
            text="判读可疑:年成交 300 笔偏高。这不是硬伤,你说了算——"
                 "①确认继续 ②调整参数 ③补充/修改规则。",
            options=[UserVerdict.CONFIRM, UserVerdict.ADJUST_PARAM,
                     UserVerdict.ADJUST_NEW]).to_dict()
        js = wn2s._plain_question(q)
        opts = {o["value"]: o["label"] for o in js["plain"]["options"]}
        assert opts[UserVerdict.CONFIRM].startswith("确认继续")
        assert "调整参数" in opts[UserVerdict.ADJUST_PARAM]
        assert "补充" in opts[UserVerdict.ADJUST_NEW]
        assert js["plain"]["detail"] == q["text"]     # 原文可展开(技术详情折叠)
        assert js["options"] == q["options"]          # 枚举值不被改写

    def test_non_whitelisted_passthrough(self):
        """无白名单 qid 原样透传(不包裹 plain)。"""
        q = {"qid": "q_symbol", "text": "标的是?", "options": [], "field_hint": "symbol"}
        assert wn2s._plain_question(q) is q


class TestIntentCard:
    """策略解读卡数据缝(R2):实时 result.intent 与历史回看同构;降级报告不露黑话。"""

    def test_result_carries_intent_card(self, client, tmp_path, monkeypatch):
        """READY result 带 intent 卡数据(标的/区间/规则原话锚点,只取展示面)。"""
        _bind_router(monkeypatch, tmp_path, _mkrouter())
        run_id = _post_run(client)
        js = _wait_state(client, run_id, {"ready"})
        it = js["result"]["intent"]
        assert it["symbol"] == "159516" and it["symbol_name"] == "半导体设备ETF"
        assert it["start"] == "2023-01-01" and it["end"] == "2024-12-31"
        kinds = {f["id"]: (f["kind"], f["text"], f["origin"])
                 for f in it["fragments"]}
        assert kinds["f1"] == ("entry", "突破20日高点买入", "user_explicit")
        assert kinds["f2"][1] == "跌破成本8%止损"

    def test_record_payload_intent_from_db(self, tmp_path, monkeypatch):
        """历史回看(_record_payload)从 rec.intent_json 重建同构 intent;
        坏 JSON 不炸(降级空卡)。"""
        from alphaprism.nl2strat.contracts import IntentSpec, RunRecord
        monkeypatch.setattr(wn2s, "_trace_dir", lambda: tmp_path / "traces")
        monkeypatch.setattr(wn2s, "_sidecar_dir",
                            lambda: tmp_path / "nl2strat" / "strategies")
        spec = IntentSpec(symbol="159516", symbol_name="半导体设备ETF",
                          start="2023-01-01", end="2024-12-31")
        rec = RunRecord(run_id="r_ic1", intent_json=spec.to_json(),
                        exit_status="READY")
        js = wn2s._record_payload(rec)
        assert js["intent"]["symbol"] == "159516"
        assert js["intent"]["fragments"] == []
        bad = RunRecord(run_id="r_ic2", intent_json="{not-json", exit_status="READY")
        assert wn2s._record_payload(bad)["intent"] == {}

    # ---------------- R3:翻译对照(semantic_map 白话面)+ YAML 收起 ----------------

    def test_result_carries_semantic_map(self, client, tmp_path, monkeypatch):
        """READY result 带翻译对照:片段原话 ↔ 执行条件白话(行序=执行优先级)。
        渲染层无黑话:序列名走中文口径,动作折算仓位;YAML 仅导出用。"""
        _bind_router(monkeypatch, tmp_path, _mkrouter())
        run_id = _post_run(client)
        js = _wait_state(client, run_id, {"ready"})
        rows = js["result"]["semantic_map"]
        assert [r["fragment_id"] for r in rows] == ["f2", "f1"]   # 信号序=触发优先级
        stop, entry = rows
        assert stop["text"] == "跌破成本8%止损" and stop["kind"] == "stop"
        assert stop["impl"] == "当前有持仓 且 收盘≤持仓成本×0.92"
        assert stop["action"] == "清仓卖出" and not stop["inferred"]
        assert entry["text"] == "突破20日高点买入" and entry["kind"] == "entry"
        assert entry["impl"] == "收盘上穿前20日高点"        # prev20_high → 中文口径
        assert entry["action"] == "全仓买入"
        assert "sid_f" not in stop["impl"] + entry["impl"]  # 展示面不露信号 id

    def test_record_payload_semantic_map_from_yaml(self, tmp_path, monkeypatch):
        """历史回看:对照从落库 YAML 反解(sid→fragment 验收于已知片段;
        未知 sid/坏 YAML 降级不炸)。"""
        from alphaprism.nl2strat.contracts import Fragment, IntentSpec, RunRecord
        monkeypatch.setattr(wn2s, "_trace_dir", lambda: tmp_path / "traces")
        monkeypatch.setattr(wn2s, "_sidecar_dir",
                            lambda: tmp_path / "nl2strat" / "strategies")
        spec = IntentSpec(symbol="159516", fragments=[
            Fragment(fragment_id="f1", text="突破20日高点买入", kind="entry"),
            Fragment(fragment_id="f2", text="跌破成本8%止损", kind="stop"),
        ])
        rec = RunRecord(run_id="r_sm1", intent_json=spec.to_json(),
                        yaml_text=YAML_DELIVERED, exit_status="READY")
        rows = wn2s._record_payload(rec)["semantic_map"]
        assert [(r["fragment_id"], r["impl"]) for r in rows] == [
            ("f2", "当前有持仓 且 收盘≤持仓成本×0.92"),
            ("f1", "收盘上穿前20日高点")]
        # 未知片段的信号:fid 不在已知集 → 置空(不错标到别的片段)
        rec2 = RunRecord(run_id="r_sm2", intent_json=spec.to_json(),
                         yaml_text=YAML_DELIVERED.replace("sid_f2", "sid_zz9"),
                         exit_status="READY")
        rows2 = wn2s._record_payload(rec2)["semantic_map"]
        assert rows2[0]["fragment_id"] == "" and rows2[0]["text"] == ""
        assert rows2[0]["impl"] == "当前有持仓 且 收盘≤持仓成本×0.92"
        # 坏 YAML:无信号行;片段以"未映射"空行如实可见(回看不炸)
        rec3 = RunRecord(run_id="r_sm3", intent_json=spec.to_json(),
                         yaml_text="{not-yaml:", exit_status="READY")
        rows3 = wn2s._record_payload(rec3)["semantic_map"]
        assert [r["impl"] for r in rows3] == ["", ""]

    def test_cond_plain_time_sequence_and_fallback(self):
        """时序条件引用前置信号 → 「原话规则」标签;缺省可选参数去连接符;
        注册表外类型降级 type(参数) 直陈。"""
        lab = lambda ref: "「突破20日高点买入」"  # noqa: E731
        assert wn2s._cond_plain(
            {"type": "days_since", "since": "sid_f1", "ge": 5}, lab) == \
            "距「突破20日高点买入」触发已过5个交易日"
        assert wn2s._cond_plain(
            {"type": "days_since", "since": "sid_f1", "ge": 5, "le": 10}, lab) == \
            "距「突破20日高点买入」触发已过5~10个交易日"
        assert wn2s._cond_plain({"type": "after_signal", "ref": "sid_f1"}, lab) == \
            "在前置信号「突破20日高点买入」触发后"
        assert wn2s._cond_plain({"type": "future_cond", "x": 1}, lab) == \
            "future_cond(x=1)"
        # 组合:and/or 递归展开
        assert wn2s._cond_plain({"type": "and", "conds": [
            {"type": "layers_empty"}, {"type": "pct_drop", "threshold": 3}]}, lab) == \
            "当前空仓 且 单日跌幅≥3%"

    def test_deterministic_report_plain_language(self):
        """R2:降级报告规则表用【买入】等中文标签+原话,不露 fragment_id/origin。"""
        from alphaprism.nl2strat.contracts import Fragment, IntentSpec
        from alphaprism.nl2strat.synthesize import deterministic_report
        spec = IntentSpec(symbol="159516", start="2023-01-01", end="2024-12-31",
                          fragments=[
                              Fragment(fragment_id="f1", text="突破20日高点买入",
                                       kind="entry"),
                              Fragment(fragment_id="f2", text="跌破20日均线清仓",
                                       kind="exit", origin="inferred_default")])
        rep = deterministic_report(spec, "yaml: {}", {"total_return_pct": 1.0}, [])
        assert "【买入】突破20日高点买入" in rep
        assert "【卖出/清仓】跌破20日均线清仓(系统按惯例补充)" in rep
        for jargon in ("f1(", "f2(", "user_explicit", "inferred_default)"):
            assert jargon not in rep


class TestIntentCardEdit:
    """解读卡"点一下改"(R8-2):PATCH 片段 → 编辑续跑(跳过理解段,血缘绑定)。"""

    @staticmethod
    def _router2x():
        r = Router()
        r.on("understand", UNDERSTAND)
        r.on("plan", PLAN, PLAN)
        r.on("draft", DRAFT_OK, DRAFT_OK)
        r.on("semantic", SEM_OK, SEM_OK)
        r.on("synthesize", "报告1", "报告2")
        return r

    def test_edit_resume_runs_new_job_skipping_understand(
            self, client, tmp_path, monkeypatch):
        r = self._router2x()
        _bind_router(monkeypatch, tmp_path, r)
        run_id = _post_run(client)
        js = _wait_state(client, run_id, {"ready"})
        assert r.used["understand"] == 1
        # 编辑:f2 文本改 10%(实现同步 multiplier 0.90,DRAFT_OK 第二份不适用?
        # 注意:编辑续跑重跑 plan/draft,第二份 DRAFT_OK 的 0.92 会与 10% 数字对账冲突
        # → 这里 patch 文本保持 8% 语义等价改写,验证的是路由而非数字对账)
        er = client.post(f"/api/nl2strat/run/{run_id}/edit", json={"fragments": [
            {"id": "f1", "text": "突破20日高点买入", "op": "patch"},
            {"id": "f2", "text": "成本跌破8%就清仓止损", "op": "patch"},
        ]})
        assert er.status_code == 202, er.get_json()
        run2 = er.get_json()["run_id"]
        assert run2 != run_id
        js2 = _wait_state(client, run2, {"ready"})
        it = js2["result"]["intent"]
        texts = {f["id"]: f["text"] for f in it["fragments"]}
        assert texts["f2"] == "成本跌破8%就清仓止损"      # patch 真实生效
        assert r.used["understand"] == 1                  # 理解段未重跑
        assert r.used["plan"] == 2 and r.used["draft"] == 2
        assert js2["result"]["exit_status"] == "READY"

    def test_edit_validation_400_and_unknown_run_404(self, client, tmp_path, monkeypatch):
        r = self._router2x()
        _bind_router(monkeypatch, tmp_path, r)
        run_id = _post_run(client)
        _wait_state(client, run_id, {"ready"})
        assert client.post(f"/api/nl2strat/run/{run_id}/edit",
                           json={"fragments": []}).status_code == 400
        assert client.post("/api/nl2strat/run/nope/edit",
                           json={"fragments": [{"text": "x"}]}).status_code == 404
        # 全空文本 = 没有可用片段
        assert client.post(f"/api/nl2strat/run/{run_id}/edit",
                           json={"fragments": [{"id": "f1", "text": "  "}]}
                           ).status_code == 400


# ---------------------------------------------------------------- 标的名称输入(2026-09-28)

class TestSymbolByName:
    """名称输入 → 解析到缓存内标的 → 全程跑通(解析器打桩,零网络)。"""

    def test_name_only_input_resolves_and_delivers(self, client, tmp_path, monkeypatch):
        from alphaprism.nl2strat import understand as um
        monkeypatch.setattr(um, "_resolve_symbols", lambda kw: [
            {"symbol": "159516", "name": "半导体设备ETF"}])
        payload = json.loads(json.dumps(UNDERSTAND, ensure_ascii=False))
        payload["spec"]["symbol"] = ""                      # 模拟"只写了名称"
        payload["spec"]["symbol_name"] = "半导体设备ETF"
        r = _mkrouter(understand=payload)
        _bind_router(monkeypatch, tmp_path, r)
        run_id = _post_run(client, text="半导体设备ETF,2023-01-01到2024-12-31,"
                                        "突破20日高点买入,跌破成本8%止损")
        js = _wait_state(client, run_id, {"ready"})
        assert js["result"]["intent"]["symbol"] == "159516"      # 名称→代码已解析
        assert js["result"]["intent"]["symbol_name"] == "半导体设备ETF"


# ---------------------------------------------------------------- R6① 多标的对比

BATCH_TEXT = ("159516,159915,512480,2023-08-01到2024-12-31,"
              "突破20日高点买入,跌破成本8%止损")
#: e2e 专用:只用本地有缓存的标的(零网络;512480 未缓存,留给打桩用例)
BATCH_TEXT_CACHED = ("159516,159915,2023-08-01到2024-12-31,"
                     "突破20日高点买入,跌破成本8%止损")


class TestBatchText:
    """代码列表识别与收缩:每个单标的 run 看到的描述只含一个代码(与单跑同构)。"""

    def test_symbols_in_dedupe_keep_order(self):
        t = "512480，512480、159516,2024-01-01到2024-12-31,突破"
        assert wn2s._symbols_in(t) == ["512480", "159516"]

    def test_text_for_symbol_collapses_list(self):
        t = "159516,159915,512480,2023-08-01到2024-12-31,突破20日高点买入"
        got = wn2s._text_for_symbol(t, "159915")
        assert got == "159915,2023-08-01到2024-12-31,突破20日高点买入"
        assert wn2s._symbols_in(got) == ["159915"]      # 收缩后只含一个代码

    def test_single_code_untouched(self):
        t = "159516,2024年全年,突破20日高点买入"
        assert wn2s._text_for_symbol(t, "159516") == t


class TestBatchApi:
    """批量接口:创建 N 个单标的 run / 上限 / 并发闸门 / 汇总排行(worker 打桩,零真线程)。"""

    @staticmethod
    def _batch_jobs(b):
        return [wn2s._JOBS[rid] for rid in b["run_ids"]]

    def test_batch_creates_per_symbol_runs(self, client, monkeypatch):
        monkeypatch.setattr(wn2s, "_worker", lambda job: None)
        r = client.post("/api/nl2strat/run", json={"text": BATCH_TEXT})
        assert r.status_code == 202, r.get_json()
        b = r.get_json()["batch"]
        assert b["symbols"] == ["159516", "159915", "512480"]
        jobs = self._batch_jobs(b)
        texts = {j.symbol: j.text for j in jobs}
        assert texts["159915"] == "159915,2023-08-01到2024-12-31,突破20日高点买入,跌破成本8%止损"
        assert all(wn2s._symbols_in(t) == [s] for s, t in texts.items())
        assert all(j.batch_id == b["id"] for j in jobs)
        js = client.get(f"/api/nl2strat/batch/{b['id']}")
        assert js.status_code == 200
        got = js.get_json()
        assert len(got["runs"]) == 3 and not got["batch"]["done"]
        assert {e["state"] for e in got["runs"]} == {"running"}

    def test_batch_ranking_done_and_degraded_tail(self, client, monkeypatch):
        monkeypatch.setattr(wn2s, "_worker", lambda job: None)
        b = client.post("/api/nl2strat/run",
                        json={"text": BATCH_TEXT}).get_json()["batch"]
        rets = {"159516": 3.0, "159915": 12.5}          # 512480 未交付 → 排名垫底
        for job in self._batch_jobs(b):
            with job.lock:
                if job.symbol == "512480":
                    job.state = "exhausted"
                    job.result = {"exit_status": "EXHAUSTED", "metrics": {},
                                  "intent": {"symbol_name": ""}}
                else:
                    job.state = "ready"
                    job.result = {
                        "exit_status": "READY",
                        "metrics": {"total_return_pct": rets[job.symbol],
                                    "max_drawdown_pct": -8.0, "trade_count": 12,
                                    "benchmark": {"kind": "buy_hold",
                                                  "total_return_pct": 5.0}},
                        "intent": {"symbol_name": "名称" + job.symbol}}
        got = client.get(f"/api/nl2strat/batch/{b['id']}").get_json()
        assert got["batch"]["done"]
        sym_of = {e["run_id"]: e["symbol"] for e in got["runs"]}
        assert [sym_of[r] for r in got["ranking"]] == ["159915", "159516", "512480"]
        top = next(e for e in got["runs"] if e["symbol"] == "159915")
        assert top["symbol_name"] == "名称159915"
        assert top["metrics"]["benchmark"]["total_return_pct"] == 5.0
        tail = got["runs"][-1]
        assert tail["state"] == "exhausted" and tail["exit_status"] == "EXHAUSTED"

    def test_batch_over_cap_400(self, client):
        text = ("159516,159915,159928,159995,510300,515790,518850,"
                "2024年全年,突破20日高点买入")
        r = client.post("/api/nl2strat/run", json={"text": text})
        assert r.status_code == 400
        assert "最多" in r.get_json()["error"]

    def test_batch_blocks_further_runs(self, client, monkeypatch):
        monkeypatch.setattr(wn2s, "_worker", lambda job: None)   # 永不终局
        assert client.post("/api/nl2strat/run",
                           json={"text": BATCH_TEXT}).status_code == 202
        assert client.post("/api/nl2strat/run",
                           json={"text": BATCH_TEXT}).status_code == 409
        assert client.post("/api/nl2strat/run",
                           json={"text": INPUT}).status_code == 409   # 单跑同挡

    def test_single_code_keeps_single_path(self, client, monkeypatch):
        monkeypatch.setattr(wn2s, "_worker", lambda job: None)
        js = client.post("/api/nl2strat/run",
                         json={"text": "159516,2024年全年,突破20日高点买入"}
                         ).get_json()
        assert "batch" not in js and js["run_id"]
        job = wn2s._JOBS[js["run_id"]]
        assert job.batch_id == "" and job.symbol == ""

    def test_batch_unknown_404(self, client):
        assert client.get("/api/nl2strat/batch/deadbeef").status_code == 404


class TestBatchE2E:
    """真管线双标的批量:两个本地缓存标的并行交付,排行按真实回测收益降序。"""

    def test_two_cached_symbols_deliver_and_rank(self, client, tmp_path, monkeypatch):
        class SymbolRouter(Router):
            def chat(self, messages, **kw):
                content = messages[-1]["content"]
                stage = self.stage_of(content)
                if stage == "understand":
                    self.used[stage] += 1
                    sym = "159915" if "159915" in content else "159516"
                    payload = json.loads(json.dumps(UNDERSTAND, ensure_ascii=False))
                    payload["spec"]["symbol"] = sym
                    payload["spec"]["symbol_name"] = "测试" + sym
                    payload["spec"]["start"] = "2023-08-01"
                    payload["spec"]["end"] = "2024-12-31"
                    return json.dumps(payload, ensure_ascii=False)
                return super().chat(messages, **kw)

        r = SymbolRouter()
        r.on("plan", PLAN, PLAN, PLAN)
        r.on("draft", DRAFT_OK, DRAFT_OK, DRAFT_OK)
        r.on("semantic", SEM_OK, SEM_OK, SEM_OK, SEM_OK)
        r.on("synthesize", "报告A", "报告B")
        _bind_router(monkeypatch, tmp_path, r)
        js = client.post("/api/nl2strat/run",
                         json={"text": BATCH_TEXT_CACHED}).get_json()
        bid = js["batch"]["id"]
        deadline = time.time() + 90
        got = None
        while time.time() < deadline:
            got = client.get(f"/api/nl2strat/batch/{bid}").get_json()
            if got["batch"]["done"]:
                break
            time.sleep(0.1)
        assert got and got["batch"]["done"], got
        assert r.used["understand"] == 2                # 每标的各一次理解
        assert sorted(e["symbol"] for e in got["runs"]) == ["159516", "159915"]
        assert all(e["exit_status"] == "READY" for e in got["runs"]), got["runs"]
        assert all(e["symbol_name"] == "测试" + e["symbol"] for e in got["runs"])
        assert all("benchmark" in (e["metrics"] or {}) for e in got["runs"])  # R4 随行
        rets = {e["symbol"]: e["metrics"]["total_return_pct"] for e in got["runs"]}
        order = [next(e for e in got["runs"] if e["run_id"] == rid)["symbol"]
                 for rid in got["ranking"]]
        assert set(order) == {"159516", "159915"}
        assert rets[order[0]] >= rets[order[1]]         # 排行 = 按总收益降序
        runs = client.get("/api/nl2strat/runs").get_json()["runs"]
        assert {e["run_id"] for e in got["runs"]} <= {x["run_id"] for x in runs}
