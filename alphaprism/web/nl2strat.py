# -*- coding: utf-8 -*-
"""NL2Strat Web 层:自然语言策略 → 可回测 YAML(策略工作台后端)。

零侵入 nl2strat 核心:
- 唯一入口 Session(chat, ask_fn=…).run(text, run_id=…),核心模块一行不改;
- 挂起/续答经 ask_fn 桥(阻塞 Event + HTTP 唤醒),understand 补答 / judge 可疑
  三分支 / 修复段扩权 / 语义歧义裁决全部复用同一条桥,答复原文交还 Session
  现成的续流路由,本层不做任何语义判断;
- 取消 = 向 ask_fn 注入 None → Session 按官方非交互语义挂起(状态落盘,NEEDS_ASK);
- 进度不加钩子:trace JSONL 按 run_id 直接增量读(TRACE_DIR 由核心模块定义);
- 历史与 YAML 读 nl2strat_run 索引表(CLI 端 run 天然同表可见)。
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid

from flask import Flask, Response, jsonify, request

#: 条件/动作白话渲染已抽到 nl2strat/plain.py(供 planner/strategy_live.py 共用,
#: 避免 planner 反向依赖 web)。此处保留私有名别名,既有调用点与测试零改动。
from ..nl2strat.contracts import ORIGIN_USER
from ..nl2strat.plain import (COND_CN as _COND_CN, KIND_LABELS,
                             action_plain as _action_plain,
                             cond_list_of as _cond_list_of,
                             cond_plain as _cond_plain, num_cn as _num_cn,
                             ref_cn as _ref_cn)

logger = logging.getLogger(__name__)

#: 免费档 LLM 配额有限,同一时刻只放行一个运行中作业(第二个请求 409)
MAX_CONCURRENT_RUNS = 1
#: ask_fn 等待用户答复上限;超时按"无答复"挂起(Session 官方非交互语义)
ASK_TIMEOUT_S = 30 * 60
#: 单次轮询最多回传的 trace 事件数(正常单 run 全程约 10~20 条,几乎触不到)
MAX_EVENTS_PER_POLL = 60
#: 内存作业注册表上限(超出淘汰最旧的已终局作业,运行中永不淘汰)
MAX_JOBS_KEPT = 50
#: R6① 多标的对比:原话识别到 ≥2 个 6 位代码 → 批量模式(同一策略并行跑 N 个标的)。
#: 上限取免费档配额现实约束——每个标的是一次完整单标的 run。
MAX_BATCH_SYMBOLS = 6
#: 批量账本上限(内存态;单 run 本体仍落历史运行,账本丢失只影响汇总视图)
MAX_BATCHES_KEPT = 30

#: Session ExitStatus → Web 终局态(NEEDS_ASK 终局 = 已挂起,跨进程恢复属 P2)
_TERMINAL_STATE = {
    "READY": "ready",
    "UNSUPPORTED": "unsupported",
    "NEEDS_ASK": "needs_ask",
    "FAILED": "failed",
    "EXHAUSTED": "exhausted",
}
_LIVE_STATES = ("running", "waiting_input")

_JOBS: dict[str, "_Job"] = {}
_JOBS_LOCK = threading.Lock()

#: R6① 批量账本:batch_id → {batch_id, text, symbols, run_ids, created_at}
_BATCHES: dict[str, dict] = {}


class _Job:
    """单个作业的内存态。state/questions/result 的读写均持自身 lock。"""

    def __init__(self, run_id: str, text: str, tier: str,
                 spec=None, origin: str = "",
                 batch_id: str = "", symbol: str = "") -> None:
        self.run_id = run_id
        self.text = text
        self.tier = tier
        self.spec = spec          # 非 None → 编辑续跑(R8-2):_worker 走 run_from_spec
        self.origin = origin      # 编辑续跑的父 run_id(血缘)
        self.batch_id = batch_id  # R6① 非空 = 多标的对比批量中的一员
        self.symbol = symbol      # R6① 批量行标的(单跑留空,标的自原话)
        self.state = "running"
        self.created_at = time.strftime("%Y-%m-%d %H:%M:%S")
        self.questions: list[dict] = []      # waiting_input 时的待答问题(AskQuestion dict)
        self._answer: str | None = ""        # ask 桥收到的答复(None = 取消/挂起)
        self._has_answer = False
        self.answer_event = threading.Event()
        self.cancel_requested = False        # running 态请求取消:下一个挂起点生效
        self.trace_offset = 0                # trace JSONL 增量读游标(字节)
        self.result: dict | None = None      # 终局结果(_serialize_outcome)
        self.error = ""
        self.lock = threading.Lock()


# ---------------------------------------------------------------- 注入缝(测试 monkeypatch 点)

def _default_chat():
    from ..llm import chat
    return chat


def _trace_dir():
    from ..nl2strat.trace import TRACE_DIR
    return TRACE_DIR


def _new_session(tier: str, ask_fn):
    """Session 构造缝:生产用默认落盘位;测试替换为 tmp_path 隔离版。"""
    from ..nl2strat.session import Session
    return Session(chat=_default_chat(), tier=tier, interactive=True, ask_fn=ask_fn)


def _db_conn():
    """run 索引库连接缝:与 `db.connect()` 走同一套路径解析。

    `trace.connect(None)` 默认落到 `paths.DB_PATH`,而 `db.connect()` 认
    `ALPHAPRISM_DB` 优先于 `DEFAULT_DB`(db.py 里明确写了这个重定向通道,
    用于临时脚本/冒烟验证/测试隔离)。两套解析不一致会导致:设了
    `ALPHAPRISM_DB` 时,策略绑定写进 A 库而 run 索引读的是 B 库 → 接入必然失败;
    pytest 里则直接摸到生产库。这里统一到 `db` 的解析口径。
    """
    from ..nl2strat.trace import connect
    return connect(_db_path())


def _db_path():
    """路径解析与 `db.connect()` 对齐:环境变量优先,其次 `db.DEFAULT_DB`。"""
    import os

    from .. import db
    return os.environ.get("ALPHAPRISM_DB") or db.DEFAULT_DB


# ---------------------------------------------------------------- 作业线程

def _worker(job: _Job) -> None:
    def ask(q):
        with job.lock:
            job.questions = [q.to_dict()]
            job.state = "waiting_input"
            job._answer = ""
            job._has_answer = False
            job.answer_event.clear()      # 每轮 ask 重新武装(上轮答复的 set 不能带入本轮)
        woke = job.answer_event.wait(ASK_TIMEOUT_S)
        with job.lock:
            ans = job._answer
            has = job._has_answer
            cancelled = job.cancel_requested or not woke
            job.questions = []
            job._has_answer = False
            job.cancel_requested = False
            job.state = "running"
        if cancelled or not has:
            return None      # Session 官方语义:None → 非交互挂起(状态落盘,可续)
        return ans

    try:
        sess = _new_session(job.tier, ask)
        if job.spec is not None:      # 解读卡编辑续跑(R8-2):跳过 understand,从 plan 起跑
            so = sess.run_from_spec(job.spec, run_id=job.run_id, origin=job.origin)
        else:
            so = sess.run(job.text, run_id=job.run_id)
        with job.lock:
            job.result = _serialize_outcome(so)
            job.state = _TERMINAL_STATE.get(so.exit_status, "failed")
        report = (so.outcome.report if so.outcome else "") or ""
        if job.state == "ready" and report.strip():
            _save_report_sidecar(job.run_id, report)
        if job.state == "needs_ask":
            # 挂起落一条最小 run 索引(understand 段核心不落库;repair 段核心亦不落),
            # 否则进程退出后该 run 在历史列表彻底隐形 → 用户视角的"静默失败"。
            _ensure_suspended_record(job, so)
    except Exception as exc:  # noqa: BLE001 —— 作业线程绝不带崩 Flask
        logger.exception("[nl2strat %s] 运行异常", job.run_id)
        with job.lock:
            job.error = f"{type(exc).__name__}: {exc}"
            job.state = "failed"


def _ensure_suspended_record(job: _Job, so) -> None:
    try:
        from ..nl2strat.contracts import RunRecord, sha1_of
        from ..nl2strat.trace import load_run, save_run
        conn = _db_conn()
        try:
            resume_from = ""
            if so.outcome is not None:
                resume_from = getattr(so.outcome.pending, "resume_from", "") or ""
            resume_from = resume_from or "understand"
            old = load_run(job.run_id, conn=conn)
            if old is not None:
                old.exit_status = "NEEDS_ASK"
                old.resume_from = resume_from
                old.error = (so.reason or "")[:900]
                save_run(old, conn)
            else:
                save_run(RunRecord(run_id=job.run_id, tier=job.tier,
                                   input_digest=sha1_of(job.text),
                                   exit_status="NEEDS_ASK",
                                   resume_from=resume_from,
                                   error=(so.reason or "")[:900]), conn)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 —— 补录失败不影响作业终态
        logger.warning("[nl2strat %s] 挂起补录失败: %s", job.run_id, exc)


def _intent_card(spec_like) -> dict:
    """策略解读卡数据(R2):IntentSpec 对象或其 to_dict() → 标的/区间/规则原话锚点。

    只取展示面(不外发 spec 全量);kind/origin 保留原值,白话标签由前端渲染层映射
    ——后端 trace 保持技术精确,用户语言只在渲染层(R1 原则)。"""
    if not spec_like:
        return {}
    if isinstance(spec_like, dict):
        raw = spec_like.get("fragments") or []
    else:
        raw = [f.to_dict() for f in (spec_like.fragments or [])]
    frags = [{"id": str(f.get("fragment_id") or ""), "text": str(f.get("text") or ""),
              "kind": str(f.get("kind") or "other"), "origin": str(f.get("origin") or "")}
             for f in raw if isinstance(f, dict)]
    return {"symbol": str(spec_like.get("symbol") or "") if isinstance(spec_like, dict)
            else str(spec_like.symbol or ""),
            "symbol_name": str(spec_like.get("symbol_name") or "") if isinstance(spec_like, dict)
            else str(spec_like.symbol_name or ""),
            "start": str(spec_like.get("start") or "") if isinstance(spec_like, dict)
            else str(spec_like.start or ""),
            "end": str(spec_like.get("end") or "") if isinstance(spec_like, dict)
            else str(spec_like.end or ""),
            "fragments": frags}


#: 历史回看:信号 id sid_<fragment_id>[_<n>] → 片段 id(仅验收于已知片段,防错标)
_SID_FRAG_RE = re.compile(r"^sid_(.+?)(?:_\d+)?$")


def _semantic_map_rows(frags: list[dict], signals: list[dict],
                       frag_of: dict[str, str]) -> list[dict]:
    """R3 翻译对照:片段↔实现条件 白话配对(确定性,实时/历史同构)。

    行序 = 信号序(执行优先级);fragment 无映射时补空行(READY 理论不出现,
    reconcile 兜底;防御性保留使"没写"对用户可见)。"""
    text_of = {str(f.get("id") or ""): f for f in frags if isinstance(f, dict)}
    memo: dict[str, str] = {}

    def sig_label(ref: str) -> str:
        """前置信号引用(sid/片段id)→ 「原话规则」;查不到如实显原 id。"""
        if ref not in memo:
            fid = frag_of.get(ref) or (ref if ref in text_of else "")
            txt = str((text_of.get(fid) or {}).get("text") or "")
            memo[ref] = f"「{txt[:14]}…」" if len(txt) > 14 else \
                (f"「{txt}」" if txt else ref)
        return memo[ref]

    rows: list[dict] = []
    paired: set[str] = set()
    for sig in signals:
        if not isinstance(sig, dict):
            continue
        sid = str(sig.get("id") or "")
        fid = str(frag_of.get(sid) or "")
        if fid:
            paired.add(fid)
        fr = text_of.get(fid) or {}
        conds = _cond_list_of(sig)
        logic = str(sig.get("type") or "and")
        joiner = " 或 " if logic == "or" else " 且 "
        impl = joiner.join(p for p in (_cond_plain(c, sig_label) for c in conds) if p)
        rows.append({"fragment_id": fid,
                     "text": str(fr.get("text") or ""),
                     "kind": str(fr.get("kind") or ""),
                     "inferred": str(fr.get("origin") or "") == "inferred_default",
                     "action": _action_plain(sig.get("action")),
                     "impl": impl})
    for f in frags:                      # 用户片段未被兑现:补可见空行
        if isinstance(f, dict) and str(f.get("id") or "") not in paired:
            rows.append({"fragment_id": str(f.get("id") or ""),
                         "text": str(f.get("text") or ""),
                         "kind": str(f.get("kind") or ""),
                         "inferred": str(f.get("origin") or "") == "inferred_default",
                         "action": "", "impl": ""})
    return rows


def _yaml_signals(yaml_text: str, known_ids: set[str]) -> tuple[list[dict], dict[str, str]]:
    """历史回看:落库 YAML 反解 signals 与 sid→fragment(坏 YAML 降级空,不炸回看)。"""
    try:
        import yaml as _yaml
        tree = _yaml.safe_load(yaml_text or "") or {}
    except Exception:  # noqa: BLE001 —— 回看面,解析失败降级为无对照
        return [], {}
    if not isinstance(tree, dict):
        return [], {}
    sigs = [s for s in (tree.get("signals") or []) if isinstance(s, dict)]
    frag_of = {}
    for s in sigs:
        sid = str(s.get("id") or "")
        m = _SID_FRAG_RE.match(sid)
        fid = m.group(1) if m else ""
        frag_of[sid] = fid if fid in known_ids else ""
    return sigs, frag_of


def _serialize_outcome(so) -> dict:
    """SessionOutcome → JSON 载荷(只取展示面,spec/draft 对象不外发)。"""
    out = so.outcome
    unsupported = list(so.unsupported or (out.unsupported if out else []) or [])
    card = _intent_card(out.spec if out else None)
    d = out.draft if out else None
    return {
        "exit_status": so.exit_status,
        "intent": card,
        "semantic_map": _semantic_map_rows(
            card.get("fragments") or [],
            (d.signals() if d is not None else []) or [],
            dict(d.fragment_of) if d is not None else {}),
        "yaml_text": (out.yaml_text if out else "") or "",
        "yaml_path": so.yaml_path or "",
        "metrics": (out.metrics if out else None) or {},
        "report": (out.report if out else "") or "",
        "llm_report": bool(out.llm_report) if out else False,
        "unsupported": [u.to_dict() for u in unsupported],
        "errors": [e.to_dict() for e in (out.errors if out else [])][:8],
        "questions": [_plain_question(q.to_dict()) for q in so.questions],
        "reason": (so.reason or (out.reason if out else "") or ""),
        "llm_calls": out.llm_calls if out else 0,
        "repair_rounds": out.repair_rounds if out else 0,
        "repair_steps": out.repair_steps if out else 0,
        "scope_denied": out.scope_denied if out else 0,
        "semantic_fail_count": out.semantic_fail_count if out else 0,
        "cost_versions": (out.cost_versions if out else None) or {},
    }


# ---------------------------------------------------------------- R5 写法引导
#: 维度 → 白话示例短语(渲染层人工策划;键必须 ⊆ vocabulary.DIMENSIONS 的维度名,
#: 词库删/改维度名而引导未同步 → 加载即 raise,漂移被测试抓住)。缺条目降级为
#: 只显维度名(note 里是条件英文名,属行话,不外发)。
_GUIDE_HINTS: dict[str, str] = {
    "价格 vs 均线/前高/滚动位": "突破前20日高点、跌破20日均线、跌破近20日最低价、站上/跌破某条均线",
    "涨跌幅/回撤": "单日跌幅超过3%、连续3天收跌、从近期高点回撤超过15%、恐慌急跌",
    "持仓门控/成本": "有持仓/空仓时才触发、跌破持仓成本8%止损",
    "时序串联/时间退出": "买入后持有满20个交易日退出、信号A触发后再等3天",
    "技术指标": "KDJ低位金叉、J值低于0、趋势强度(ADX)高于25、均线粘合",
    "量能(缩量/放量/量比)": "放量至5日均量的1.5倍、缩量到20日均量的八成",
}

_GUIDE_SNAKE_RE = re.compile(r"\b[a-z][a-z0-9]*_[a-z0-9_]+\b")   # 蛇形命名(行话泄漏探针)


def _guide_payload() -> dict:
    """R5 支持的表达白话清单(确定性,零 LLM;单一事实源=vocabulary.DIMENSIONS)。

    ✓ 维度 → {name, hint 白话示例};✗ 维度 → {name, why 边界说明(词库已用户语言)}。
    白话面不允许露条件蛇形名(行话泄漏即 bug,hint 人工策划面已控制)。"""
    from ..nl2strat.vocabulary import DIMENSIONS
    orphan = set(_GUIDE_HINTS) - {d.dim for d in DIMENSIONS}
    if orphan:  # 引导示例指向已不存在的维度 = 渲染层与词库漂移,加载即炸
        raise ValueError(f"引导示例含词库不存在的维度: {sorted(orphan)}")
    supported, unsupported = [], []
    for d in DIMENSIONS:
        if d.supported:
            supported.append({"name": d.dim, "hint": _GUIDE_HINTS.get(d.dim, "")})
        else:
            unsupported.append({"name": d.dim, "why": d.note})
    return {"supported": supported, "unsupported": unsupported}


#: 追问裁决白话映射(qid 前缀确定性判定;原文案保留为 detail,前端可展开)。
#: explain 的 {n} = 原文案中的真实连拒次数(正则提取,随轮次递增);
#: 原文案没有计数时(如首次 request_scope 扩权申请)用无计数版,不硬编码误导。
#: judge 可疑类:主视图给白话与中文选项(原始文案含具体原因,留在 detail 展开看)。
_ASK_PLAIN = {
    "scope": {
        "explain": "系统在自动修正时,想写入一处超出安全范围的新内容,"
                   "连续 {n} 次被安全检查拦下(不猜测、不擅自近似)。",
        "explain_nc": "系统在自动修正时,想写入一处超出安全范围的新内容,"
                      "被安全检查拦下(不猜测、不擅自近似)。",
        "text": "是否扩大授权让它继续?",
        "opt_labels": {"grant": "扩大授权,让它继续", "handoff": "交还人工重试", "deny": "不同意扩权"},
    },
    "judge": {
        "explain": "系统发现一处可能不符合你本意的特征——不是错误,决定权在你"
                   "(具体原因可在下方「技术详情」展开查看)。",
        "explain_nc": "系统发现一处可能不符合你本意的特征——不是错误,决定权在你"
                      "(具体原因可在下方「技术详情」展开查看)。",
        "text": "这处特征怎么处理?",
        "opt_labels": {"confirm": "确认继续(按现有规则交付)",
                       "adjust_param": "调整参数(直接输入新数值)",
                       "adjust_new": "补充/修改规则(输入新的说法)"},
    },
}

_SCOPE_N_RE = re.compile(r"连续 (\d+) 次")


def _plain_question(qd: dict) -> dict:
    """追问翻译缝:把专业裁决文案映射为白话(qid 前缀白名单;detail=原文案)。"""
    p = _ASK_PLAIN.get(str(qd.get("qid") or "").split("_")[0])
    if p is None:
        return qd
    m = _SCOPE_N_RE.search(str(qd.get("text") or ""))
    return {**qd, "plain": {
        "explain": p["explain"].format(n=m.group(1)) if m else p["explain_nc"],
        "text": p["text"],
        "options": [{"label": p["opt_labels"].get(o, o), "value": o}
                    for o in (qd.get("options") or [])],
        "detail": str(qd.get("text") or "")}}


# ---------------------------------------------------------------- 落盘辅助

def _sidecar_dir():
    """报告旁存目录缝:生产 = 用户数据目录;测试 monkeypatch 到 tmp_path。"""
    from ..paths import DATA_DIR
    return DATA_DIR / "nl2strat" / "strategies"


def _report_sidecar_path(run_id: str):
    return _sidecar_dir() / f"{run_id}.report.md"


def _save_report_sidecar(run_id: str, report: str) -> None:
    """交付报告旁存(核心契约不动;历史回看时补齐 report 正文)。"""
    try:
        p = _report_sidecar_path(run_id)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(report, encoding="utf-8")
    except OSError as exc:
        logger.warning("[nl2strat %s] 报告旁存失败: %s", run_id, exc)


def _load_report_sidecar(run_id: str) -> str:
    try:
        p = _report_sidecar_path(run_id)
        return p.read_text(encoding="utf-8") if p.exists() else ""
    except OSError:
        return ""


def _trace_input_text(run_id: str) -> str:
    """trace 首行 run_meta 的 input_text(全文只落在 trace,不进 run 表)。"""
    try:
        path = _trace_dir() / f"{run_id}.jsonl"
        if not path.exists():
            return ""
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    js = json.loads(line)
                except ValueError:
                    return ""
                if js.get("kind") == "run_meta":
                    return str(js.get("input_text") or "")
                return ""
        return ""
    except OSError:
        return ""


# ---------------------------------------------------------------- REST 端点

def _llm_ready() -> bool:
    """与 llm.chat 同口径:存在「模型+Key+端点」齐备的 profile 才放行。"""
    try:
        from ..config import Config
        from ..llm import _chat_url
        cfg = Config()
        for prof in (cfg.get("llm", "profiles", default=[]) or []):
            provider = str(prof.get("provider", "")).strip()
            model = str(prof.get("model", "")).strip()
            key = str(cfg.get("llm", f"{provider}_key", default="") or "").strip()
            if model and key and _chat_url(str(prof.get("base_url") or ""), provider):
                return True
    except Exception:  # noqa: BLE001 —— 配置读取异常不拦用户,放行交给运行期报错
        return True
    return False


def _prune_jobs_locked() -> None:
    if len(_JOBS) <= MAX_JOBS_KEPT:
        return
    done = sorted((j for j in _JOBS.values() if j.state not in _LIVE_STATES),
                  key=lambda j: j.created_at)
    for j in done[: len(_JOBS) - MAX_JOBS_KEPT]:
        _JOBS.pop(j.run_id, None)


# ---------------------------------------------------------------- R6① 多标的对比

#: 6 位标的代码(与 understand 同口径:独立数字段;去重保序在 _symbols_in)
_SIX_CODE_RE = re.compile(r"(?<!\d)(\d{6})(?!\d)")
#: 代码列表收缩时要一并吃掉的前导分隔符(全/半角逗号、顿号、分号、斜杠、空白)
_CODE_SEP = ",，、;；/ \t\r\n"


def _symbols_in(text: str) -> list[str]:
    """原话中的 6 位代码(去重保序);≥2 个 → 批量模式(R6①)。"""
    out: list[str] = []
    for m in _SIX_CODE_RE.finditer(text or ""):
        if m.group(1) not in out:
            out.append(m.group(1))
    return out


def _text_for_symbol(text: str, symbol: str) -> str:
    """原话中的代码列表收缩为单个代码(首个代码位替换为目标,其余连同前导分隔符删除)。

    每个单标的 run 看到的描述必须只含一个代码,与用户单标的输入完全同构——
    批量复用原管线,理解/规划/装配/修复零改动。"""
    ms = list(_SIX_CODE_RE.finditer(text or ""))
    if len(ms) <= 1:
        return text
    t = text
    for m in reversed(ms[1:]):        # 从后往前删,不影响更早的位置
        s = m.start()
        while s > 0 and t[s - 1] in _CODE_SEP:
            s -= 1
        t = t[:s] + t[m.end():]
    m0 = ms[0]
    return t[:m0.start()] + symbol + t[m0.end():]


def _prune_batches_locked() -> None:
    """账本上限淘汰:只淘汰所有 run 都已终局的旧批量(运行中的永不淘汰)。"""
    if len(_BATCHES) <= MAX_BATCHES_KEPT:
        return

    def _live(b: dict) -> bool:
        for rid in b["run_ids"]:
            j = _JOBS.get(rid)
            if j is not None and j.state in _LIVE_STATES:
                return True
        return False

    done = [b for b in sorted(_BATCHES.values(), key=lambda b: b["created_at"])
            if not _live(b)]
    for b in done[: len(_BATCHES) - MAX_BATCHES_KEPT]:
        _BATCHES.pop(b["batch_id"], None)


def _start_batch(text: str, tier: str, symbols: list[str]) -> tuple[Response, int]:
    """R6① 批量起点:同一策略 → N 个单标的 run 并行 202 {batch:{id,symbols,run_ids}}。

    批量内 N 个 run 全部落 _JOBS(与单跑同构的历史回看/取消/追问能力);
    外部单跑与再次批量被既有并发闸门挡住("一个批量或一个单跑")。"""
    if len(symbols) > MAX_BATCH_SYMBOLS:
        return jsonify({"ok": False,
                        "error": f"一次最多对比 {MAX_BATCH_SYMBOLS} 个标的"
                                 f"(识别到 {len(symbols)} 个代码)"}), 400
    with _JOBS_LOCK:
        if any(j.state in _LIVE_STATES for j in _JOBS.values()):
            return jsonify({"ok": False,
                            "error": "已有一个运行中(单标的或对比批量),"
                                     "请等待完成或先查看它"}), 409
        batch_id = uuid.uuid4().hex[:8]
        jobs: list[_Job] = []
        run_ids: list[str] = []
        for sym in symbols:
            rid = uuid.uuid4().hex[:10]
            job = _Job(rid, _text_for_symbol(text, sym), tier,
                       batch_id=batch_id, symbol=sym)
            _JOBS[rid] = job
            jobs.append(job)
            run_ids.append(rid)
        _BATCHES[batch_id] = {"batch_id": batch_id, "text": text,
                              "symbols": list(symbols), "run_ids": run_ids,
                              "created_at": time.strftime("%Y-%m-%d %H:%M:%S")}
        _prune_jobs_locked()
        _prune_batches_locked()
    for job in jobs:
        threading.Thread(target=_worker, args=(job,), daemon=True,
                         name=f"nl2strat-{job.run_id}").start()
    return jsonify({"ok": True,
                    "batch": {"id": batch_id, "symbols": list(symbols),
                              "run_ids": run_ids}}), 202


def api_run() -> tuple[Response, int]:
    """POST /api/nl2strat/run {text, tier?} → 202 {ok, run_id}。"""
    data = request.get_json(force=True, silent=True) or {}
    text = str(data.get("text") or "").strip()
    if not text:
        return jsonify({"ok": False, "error": "缺少策略描述"}), 400
    tier = str(data.get("tier") or "free").strip()
    if tier != "free":
        return jsonify({"ok": False, "error": "首版仅开放免费档(付费档将在后续版本提供)"}), 400
    if not _llm_ready():
        return jsonify({"ok": False,
                        "error": "未配置可用大模型——请先在「设置 → 模型」添加模型并填写访问密钥"}), 400
    symbols = _symbols_in(text)
    if len(symbols) >= 2:          # R6①:多个代码 → 多标的对比(同一策略并行)
        return _start_batch(text, tier, symbols)
    with _JOBS_LOCK:
        running = [j for j in _JOBS.values() if j.state in _LIVE_STATES]
        if len(running) >= MAX_CONCURRENT_RUNS:
            return jsonify({"ok": False,
                            "error": "已有一个策略运行中(免费档串行执行),请等待完成或先查看它",
                            "run_id": running[0].run_id}), 409
        run_id = uuid.uuid4().hex[:10]
        job = _Job(run_id, text, tier)
        _JOBS[run_id] = job
        _prune_jobs_locked()
    threading.Thread(target=_worker, args=(job,), daemon=True,
                     name=f"nl2strat-{run_id}").start()
    return jsonify({"ok": True, "run_id": run_id}), 202


def _read_trace_events(job: _Job) -> list[dict]:
    """trace JSONL 增量读(字节游标;尾行未写完时不消费,留到下次)。"""
    out: list[dict] = []
    try:
        path = _trace_dir() / f"{job.run_id}.jsonl"
        if not path.exists():
            return out
        with open(path, "rb") as f:
            f.seek(job.trace_offset)
            chunk = f.read()
        if not chunk:
            return out
        if not chunk.endswith(b"\n"):
            cut = chunk.rfind(b"\n")
            if cut < 0:
                return out
            chunk = chunk[:cut + 1]
        job.trace_offset += len(chunk)
        for raw in chunk.splitlines():
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
            if len(out) >= MAX_EVENTS_PER_POLL:
                break
    except OSError as exc:
        logger.warning("[nl2strat %s] trace 读取失败: %s", job.run_id, exc)
    return out


def api_run_status(run_id: str) -> Response:
    """GET /api/nl2strat/run/<run_id>:运行态(增量事件)/回看态(落库记录)。"""
    with _JOBS_LOCK:
        job = _JOBS.get(run_id)
    if job is None:
        return _status_from_db(run_id)
    with job.lock:
        if request.args.get("from0"):
            # 显式要求全量事件(前端接管运行中作业时回放完整 trace)
            job.trace_offset = 0
        events = _read_trace_events(job)
        payload = {
            "ok": True,
            "run_id": run_id,
            "state": job.state,
            "created_at": job.created_at,
            "input_text": job.text,
            "questions": [_plain_question(q) for q in job.questions],
            "events": events,
            "cancelling": job.cancel_requested,
        }
        if job.result is not None:
            payload["result"] = job.result
        if job.error:
            payload["error"] = job.error
    return jsonify(payload)


def _status_from_db(run_id: str) -> tuple[Response, int]:
    """不在内存注册表(已完成/服务重启):从 nl2strat_run 索引回看。"""
    try:
        from ..nl2strat.trace import load_run
        conn = _db_conn()
        try:
            rec = load_run(run_id, conn=conn)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": f"查询失败: {exc}"}), 500
    if rec is None:
        return jsonify({"ok": False, "error": "找不到这次运行"}), 404
    payload = _record_payload(rec)
    payload["ok"] = True
    payload["state"] = _TERMINAL_STATE.get(rec.exit_status, str(rec.exit_status).lower())
    return jsonify(payload), 200


def _record_payload(rec) -> dict:
    """nl2strat_run 行 → 回看载荷(指标/YAML/报告旁存文件;R3 对照从落库 YAML 反解)。"""
    try:
        metrics = json.loads(rec.metrics_json or "{}")
        if not isinstance(metrics, dict):
            metrics = {}
    except ValueError:
        metrics = {}
    try:
        intent = _intent_card(json.loads(rec.intent_json or "{}"))
    except ValueError:
        intent = {}
    frags = intent.get("fragments") or []
    sigs, frag_of = _yaml_signals(rec.yaml_text or "",
                                  {str(f.get("id") or "") for f in frags})
    return {
        "run_id": rec.run_id,
        "exit_status": rec.exit_status,
        "tier": rec.tier,
        "created_at": rec.created_at or "",
        "updated_at": rec.updated_at or "",
        "llm_calls": rec.llm_calls,
        "repair_rounds": rec.rounds,
        "repair_steps": rec.steps,
        "semantic_fail_count": rec.semantic_fail_count,
        "scope_denied": rec.scope_denied_count,
        "error": rec.error or "",
        "metrics": metrics,
        "intent": intent,
        "semantic_map": _semantic_map_rows(frags, sigs, frag_of),
        "yaml_text": rec.yaml_text or "",
        "input_text": _trace_input_text(rec.run_id),
        "report": _load_report_sidecar(rec.run_id),
        "questions": [],
        "events": [],
        "cancelling": False,
    }


def api_run_answer(run_id: str) -> tuple[Response, int]:
    """POST /api/nl2strat/run/<run_id>/answer {answer} | {cancel:true}。"""
    with _JOBS_LOCK:
        job = _JOBS.get(run_id)
    if job is None:
        return jsonify({"ok": False, "error": "找不到这次运行(可能服务已重启,请重新发起)"}), 404
    data = request.get_json(force=True, silent=True) or {}
    with job.lock:
        if data.get("cancel"):
            if job.state == "waiting_input":
                job._answer = None              # 官方语义:None → 挂起(状态落盘)
                job._has_answer = True
                job.answer_event.set()
                return jsonify({"ok": True, "suspended": True}), 200
            if job.state == "running":
                job.cancel_requested = True
                return jsonify({"ok": True,
                                "note": "已请求取消,将在下一个挂起点生效(当前 LLM 调用无法打断)"}), 200
            return jsonify({"ok": False, "error": "本次运行已结束,无需取消"}), 409
        if job.state != "waiting_input":
            return jsonify({"ok": False, "error": "当前没有待答复的问题"}), 409
        ans = str(data.get("answer") or "").strip()
        if not ans:
            return jsonify({"ok": False, "error": "答复不能为空"}), 400
        job._answer = ans
        job._has_answer = True
        job.answer_event.set()
    return jsonify({"ok": True}), 200


def api_runs() -> Response:
    """GET /api/nl2strat/runs?limit=20:历史列表(含 CLI 端 run + 运行中内存作业)。"""
    try:
        limit = max(1, min(int(request.args.get("limit", "20")), 100))
    except ValueError:
        limit = 20
    try:
        conn = _db_conn()
        try:
            rows = [dict(r) for r in conn.execute(
                "SELECT run_id, exit_status, tier, created_at, updated_at, llm_calls, "
                "rounds, steps, metrics_json, error FROM nl2strat_run "
                "ORDER BY created_at DESC LIMIT ?", (limit,))]
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": f"查询失败: {exc}"}), 500
    for r in rows:
        try:
            r["metrics"] = json.loads(r.pop("metrics_json") or "{}")
            if not isinstance(r["metrics"], dict):
                r["metrics"] = {}
        except ValueError:
            r["metrics"] = {}
        r["input_text"] = _trace_input_text(str(r["run_id"]))
        r["live_state"] = ""
        r["error"] = r["error"] or ""
    with _JOBS_LOCK:
        live = [{"run_id": j.run_id, "exit_status": "", "tier": j.tier,
                 "created_at": j.created_at, "updated_at": j.created_at,
                 "llm_calls": 0, "rounds": 0, "steps": 0, "metrics": {},
                 "error": "", "input_text": j.text, "live_state": j.state}
                for j in _JOBS.values() if j.state in _LIVE_STATES]
    return jsonify({"ok": True, "runs": live + rows})


def api_guide() -> Response:
    """GET /api/nl2strat/guide:支持的表达白话清单(R5;确定性,零 LLM)。

    数据源 = vocabulary.DIMENSIONS(单一事实源):✓ 维度带白话示例短语,
    ✗ 维度带边界说明;词库扩容自动同步,漂移在模块加载即炸(孤儿维度键)。"""
    try:
        return jsonify({"ok": True, "guide": _guide_payload()})
    except Exception as exc:  # noqa: BLE001 —— 引导是增强面,失败降级空由前端隐藏
        return jsonify({"ok": False, "error": str(exc),
                        "guide": {"supported": [], "unsupported": []}}), 500


def api_run_yaml(run_id: str) -> Response:
    """GET /api/nl2strat/run/<run_id>/yaml:策略 YAML 下载(内存优先,落库兜底)。"""
    yaml_text = ""
    with _JOBS_LOCK:
        job = _JOBS.get(run_id)
    if job is not None and job.result:
        yaml_text = job.result.get("yaml_text") or ""
    if not yaml_text.strip():
        try:
            from ..nl2strat.trace import load_run
            conn = _db_conn()
            try:
                rec = load_run(run_id, conn=conn)
            finally:
                conn.close()
            yaml_text = (rec.yaml_text if rec else "") or ""
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False, "error": f"查询失败: {exc}"}), 500
    if not yaml_text.strip():
        return jsonify({"ok": False, "error": "这次运行没有可下载的策略文件(尚未交付)"}), 404
    return Response(yaml_text, mimetype="text/plain; charset=utf-8",
                    headers={"Content-Disposition":
                             f"attachment; filename=nl2strat_{run_id}.yaml"})


def api_run_edit(run_id: str) -> tuple[Response, int]:
    """解读卡"点一下改"(R8-2):PATCH 片段文本/新增/删除 → 编辑续跑。

    Body: {fragments: [{id?, text, op: patch|add|delete}], tier?}
    patch 只改文本(分类由核心层四轴复核裁决);新增片段 origin=用户补充;
    新 run 与原 run 血缘绑定(parent_run_id),返回与 /run 同构的 202 载荷。
    """
    data = request.get_json(force=True, silent=True) or {}
    frags_in = data.get("fragments")
    if not isinstance(frags_in, list) or not frags_in:
        return jsonify({"ok": False, "error": "规则内容不能为空"}), 400
    tier = str(data.get("tier") or "free").strip()
    if tier != "free":
        return jsonify({"ok": False, "error": "首版仅开放免费档(付费档将在后续版本提供)"}), 400
    if not _llm_ready():
        return jsonify({"ok": False,
                        "error": "未配置可用大模型——请先在「设置 → 模型」添加模型并填写访问密钥"}), 400
    from ..nl2strat.contracts import FRAGMENT_KINDS, Fragment, IntentSpec
    from ..nl2strat.trace import load_run
    from ..nl2strat.understand import FRAG_ID_RE
    conn = _db_conn()
    try:
        rec = load_run(run_id, conn=conn)
    finally:
        conn.close()
    if rec is None or not (rec.intent_json or "").strip():
        return jsonify({"ok": False, "error": "找不到原运行记录或策略内容,无法编辑续跑"}), 404
    try:
        spec = IntentSpec.from_dict(json.loads(rec.intent_json))
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": f"原策略内容解析失败: {exc}"}), 400

    old_by_id = {f.fragment_id: f for f in spec.fragments}
    new_frags: list[Fragment] = []
    used: set[str] = set()
    for fr in frags_in:
        if not isinstance(fr, dict):
            continue
        text = str(fr.get("text") or "").strip()
        if not text:
            continue
        op = str(fr.get("op") or "patch").strip()
        fid = str(fr.get("id") or "").strip()
        if op == "delete":
            continue                              # 不出现在新列表即删除
        if fid and fid in old_by_id and fid not in used:
            used.add(fid)
            old_by_id[fid].text = text            # patch:只改文本
            new_frags.append(old_by_id[fid])
        else:                                     # add:用户补充的新规则原话
            new_frags.append(Fragment(
                fragment_id=(fid if FRAG_ID_RE.match(fid)
                             and fid not in old_by_id and fid not in
                             {x.fragment_id for x in new_frags}
                             else f"fx{uuid.uuid4().hex[:4]}"),
                text=text,
                kind=(str(fr.get("kind") or "").strip() or "entry"
                      ) if str(fr.get("kind") or "").strip() in FRAGMENT_KINDS
                else "entry",
                origin="user_explicit"))
    if not new_frags:
        return jsonify({"ok": False, "error": "没有可用的规则片段(至少保留一条规则)"}), 400
    spec.fragments = new_frags
    spec.notes.append(f"解读卡编辑:{len(frags_in)} 项提交")
    edit_text = ";".join(f.text for f in new_frags)

    with _JOBS_LOCK:
        running = [j for j in _JOBS.values() if j.state in _LIVE_STATES]
        if len(running) >= MAX_CONCURRENT_RUNS:
            return jsonify({"ok": False,
                            "error": "已有一个策略运行中(免费档串行执行),请等待完成或先查看它",
                            "run_id": running[0].run_id}), 409
        job_id = uuid.uuid4().hex[:10]
        job = _Job(job_id, edit_text, tier, spec=spec, origin=run_id)
        _JOBS[job_id] = job
        _prune_jobs_locked()
    threading.Thread(target=_worker, args=(job,), daemon=True,
                     name=f"nl2strat-{job_id}").start()
    return jsonify({"ok": True, "run_id": job_id}), 202


def _batch_run_entry(run_id: str, symbol: str) -> dict:
    """批量行状态:内存作业优先,落库兜底(服务重启后仍可看已完成行;R6①)。"""
    entry = {"run_id": run_id, "symbol": symbol, "symbol_name": "",
             "state": "", "exit_status": "", "metrics": {}, "error": ""}
    with _JOBS_LOCK:
        job = _JOBS.get(run_id)
    if job is not None:
        with job.lock:
            entry["state"] = job.state
            if job.result:
                entry["exit_status"] = str(job.result.get("exit_status") or "")
                entry["metrics"] = job.result.get("metrics") or {}
                entry["symbol_name"] = str((job.result.get("intent") or {})
                                           .get("symbol_name") or "")
            entry["error"] = job.error or ""
        return entry
    try:
        from ..nl2strat.trace import load_run
        conn = _db_conn()
        try:
            rec = load_run(run_id, conn=conn)
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 —— 汇总面数据,读取失败行留空态不挡批量视图
        rec = None
    if rec is not None:
        entry["state"] = _TERMINAL_STATE.get(rec.exit_status, str(rec.exit_status).lower())
        entry["exit_status"] = rec.exit_status or ""
        try:
            m = json.loads(rec.metrics_json or "{}")
            entry["metrics"] = m if isinstance(m, dict) else {}
        except ValueError:
            pass
        try:
            entry["symbol_name"] = str((json.loads(rec.intent_json or "{}") or {})
                                       .get("symbol_name") or "")
        except ValueError:
            pass
    return entry


def _batch_payload(batch: dict) -> dict:
    """批量汇总:逐标的行 + 排行(R6①)。

    排行口径(确定性):已交付的按总收益从高到低;未交付(失败/挂起/运行中)
    按输入顺序垫底——完成前不改动顺序,完成后一次成型。"""
    runs = [_batch_run_entry(rid, batch["symbols"][i])
            for i, rid in enumerate(batch["run_ids"])]

    def _ret(e: dict):
        v = (e.get("metrics") or {}).get("total_return_pct")
        return float(v) if isinstance(v, (int, float)) else None

    def _ranked(e: dict) -> bool:
        return e.get("exit_status") == "READY" and _ret(e) is not None

    ready = sorted((e for e in runs if _ranked(e)),
                   key=lambda e: _ret(e), reverse=True)
    others = [e for e in runs if not _ranked(e)]
    live = sum(1 for e in runs if e.get("state") in _LIVE_STATES)
    return {"ok": True,
            "batch": {"id": batch["batch_id"], "symbols": batch["symbols"],
                      "created_at": batch["created_at"], "done": live == 0},
            "runs": runs,
            "ranking": [e["run_id"] for e in ready + others]}


def api_batch_status(batch_id: str) -> tuple[Response, int]:
    """GET /api/nl2strat/batch/<batch_id>:多标的对比行 + 排行(R6①)。"""
    with _JOBS_LOCK:
        raw = _BATCHES.get(batch_id)
        batch = dict(raw) if raw is not None else None
    if batch is None:
        return jsonify({"ok": False, "error": "找不到这次对比运行"}), 404
    return jsonify(_batch_payload(batch))


# ================================================================ 接入盘中(方案 §8)

def _kind_cn(k: str) -> str:
    return KIND_LABELS.get(k, "规则")


def api_run_connect_info(run_id: str) -> tuple[Response, int]:
    """GET /api/nl2strat/run/<run_id>/connect-info:接入前的披露内容。

    方案 D5:**连接入口是披露入口,不是审批入口**。系统不评价策略好坏,
    只负责把「你写的规则 + 它回测成什么样 + 它没建模什么」如实摊开,
    让用户点确认。这里是**唯一**该出现回测指标的地方——确认层拿不到就等于
    「让你在没看过数字的情况下签字」。
    """
    from ..nl2strat.contracts import IntentSpec
    from ..nl2strat.trace import load_run
    from ..planner.strategy_live import _fragments_of, _label_of, load_strategy_tree

    conn = _db_conn()
    try:
        rec = load_run(run_id, conn=conn)
    finally:
        conn.close()
    if rec is None or not (rec.yaml_text or "").strip():
        return jsonify({"ok": False, "error": "这次运行还没有可接入的策略文件"}), 404

    symbol, rules, window = "", [], ""
    try:
        spec = IntentSpec.from_dict(json.loads(rec.intent_json or "{}"))
        symbol = str(spec.symbol or "")
        window = f"{spec.start} ~ {spec.end}" if (spec.start or spec.end) else ""
        rules = [{"kind": _kind_cn(f.kind), "kind_key": f.kind,
                  "text": f.text, "inferred": f.origin != ORIGIN_USER}
                 for f in spec.fragments if f.text]
    except Exception:  # noqa: BLE001 —— 披露面解析失败不阻断接入流程
        rules = []

    # 个股专属披露(方案 §13.1):单标的回测走 broker_v2,不建模涨跌停拒单/顺延,
    # 也不计卖出印花税(涨跌停与印花税只存在于多标的 portfolio_sim 路径)。
    # 突破日恰恰最常涨停 → 回测假设买到了,实际买不进。必须如实说明。
    is_stock = False
    if symbol:
        try:
            from ..fetchers.stock_qt import stock_type
            is_stock = stock_type(symbol) == "stock"
        except Exception:  # noqa: BLE001
            is_stock = False
    disclosures = ["回测结果基于历史数据，不代表未来表现"]
    if is_stock:
        disclosures.append("个股回测未考虑涨跌停：突破日可能涨停买不进、"
                           "跌停日卖不掉，也未计入卖出印花税")

    metrics = {}
    try:
        metrics = json.loads(rec.metrics_json or "{}")
    except ValueError:
        metrics = {}
    return jsonify({
        "ok": True, "run_id": run_id, "symbol": symbol, "window": window,
        "rules": rules, "metrics": metrics if isinstance(metrics, dict) else {},
        "disclosures": disclosures,
        "tier": rec.tier, "created_at": rec.created_at,
        "label": _label_of(_fragments_of(run_id),
                           load_strategy_tree(run_id) or {}),
    })


def api_strategy_binding_get() -> tuple[Response, int]:
    """GET /api/strategy/binding?code=<code>:该标的当前是否接着用户策略。"""
    from ..planner.strategy_live import binding_matches_current_yaml, load_binding

    code = str(request.args.get("code", "")).split(".")[0]
    if not code:
        return jsonify({"ok": False, "error": "缺少 code"}), 400
    b = load_binding(code)
    if b is None:
        return jsonify({"ok": True, "bound": False, "source": "builtin"})
    try:
        fresh = binding_matches_current_yaml(b)
    except Exception:  # noqa: BLE001
        fresh = False
    return jsonify({"ok": True, "bound": bool(b.active), "source": b.source,
                    "label": b.label, "run_id": b.run_id, "symbol": b.symbol,
                    "rule_texts": b.rule_texts, "metrics": b.metrics,
                    "confirmed_at": b.confirmed_at,
                    "stale": not fresh})


def api_strategy_binding_post() -> tuple[Response, int]:
    """POST /api/strategy/binding {code, run_id, confirmed} → 建立绑定。

    `confirmed` 必须为真(登记模式):D5 要求用户看过回测指标后显式确认,
    服务端不替前端判断"确认过没看过"。
    """
    from ..planner.strategy_live import save_binding

    data = request.get_json(force=True, silent=True) or {}
    code = str(data.get("code") or "").split(".")[0]
    run_id = str(data.get("run_id") or "")
    if not code or not run_id:
        return jsonify({"ok": False, "error": "缺少 code 或 run_id"}), 400
    b, err = save_binding(code, run_id, bool(data.get("confirmed")))
    if b is None:
        return jsonify({"ok": False, "error": err}), 400
    return jsonify({"ok": True, "symbol": b.symbol, "run_id": b.run_id,
                    "label": b.label, "source": b.source,
                    "rule_texts": b.rule_texts})


def api_strategy_binding_delete(code: str) -> tuple[Response, int]:
    """DELETE /api/strategy/binding/<code>:断开,回落内置规则。"""
    from ..planner.strategy_live import delete_binding

    ok = delete_binding(code)
    return jsonify({"ok": True, "removed": ok, "source": "builtin",
                    "symbol": str(code).split(".")[0]})


def register_nl2strat(app: Flask) -> None:
    """把 NL2Strat 端点挂到 Web 应用(create_app 内一次调用)。"""
    app.add_url_rule("/api/nl2strat/run", endpoint="api_nl2strat_run",
                     view_func=api_run, methods=["POST"])
    app.add_url_rule("/api/nl2strat/run/<run_id>", endpoint="api_nl2strat_run_status",
                     view_func=api_run_status)
    app.add_url_rule("/api/nl2strat/run/<run_id>/answer", endpoint="api_nl2strat_run_answer",
                     view_func=api_run_answer, methods=["POST"])
    app.add_url_rule("/api/nl2strat/runs", endpoint="api_nl2strat_runs",
                     view_func=api_runs)
    app.add_url_rule("/api/nl2strat/guide", endpoint="api_nl2strat_guide",
                     view_func=api_guide)
    app.add_url_rule("/api/nl2strat/batch/<batch_id>", endpoint="api_nl2strat_batch",
                     view_func=api_batch_status)
    app.add_url_rule("/api/nl2strat/run/<run_id>/yaml", endpoint="api_nl2strat_run_yaml",
                     view_func=api_run_yaml)
    app.add_url_rule("/api/nl2strat/run/<run_id>/edit", endpoint="api_nl2strat_run_edit",
                     view_func=api_run_edit, methods=["POST"])
    # 接入盘中(方案 §8):披露 + 绑定读写
    app.add_url_rule("/api/nl2strat/run/<run_id>/connect-info",
                     endpoint="api_nl2strat_run_connect_info",
                     view_func=api_run_connect_info)
    app.add_url_rule("/api/strategy/binding", endpoint="api_strategy_binding_get",
                     view_func=api_strategy_binding_get)
    app.add_url_rule("/api/strategy/binding", endpoint="api_strategy_binding_post",
                     view_func=api_strategy_binding_post, methods=["POST"])
    app.add_url_rule("/api/strategy/binding/<code>",
                     endpoint="api_strategy_binding_delete",
                     view_func=api_strategy_binding_delete, methods=["DELETE"])
