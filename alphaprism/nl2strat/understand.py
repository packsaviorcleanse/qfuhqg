# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""understand:NL → IntentSpec(§4.1)。模型输出 JSON 契约,代码做确定性核验。

三态出口:READY(进流水线)/ NEEDS_ASK(追问可续)/ UNSUPPORTED(显式拒绝)。
"不臆测"的可执行形式:
- symbol 不信任模型:代码对 kline_cache 与 etf 表核验(查不到→NEEDS_ASK);
- 时间窗缺失按 inference_authority 处理(default_ok 才补默认并注记;
  explicit 一律追问);
- 每 fragment 必须逐字回显用户原话(semantic_verify 的对照基准在这里诞生);
- 不可表达项命中 unsupported → 显式拒绝(给 nearest_alternative,绝不静默近似)。
"""
from __future__ import annotations

import json
import re
from datetime import date, timedelta

from .contracts import (
    AUTHORITY_LEVELS, ORIGIN_DEFAULT, ORIGIN_USER, AskQuestion, Fragment,
    IntentSpec, STATE_NEEDS_ASK, STATE_READY, STATE_UNSUPPORTED,
    UnderstandResult, UnsupportedItem,
)
from .prompts import understand_prompt
from .vocabulary import Vocabulary, get_vocabulary

FRAG_ID_RE = re.compile(r"^f\w*$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
KINDS = {"entry", "exit", "stop", "take_profit", "time_exit", "other"}
_DEFAULT_WINDOW_DAYS = 3 * 365          # default_ok 时回看三年

_SYMBOL_IN_TEXT_RE = re.compile(r"(?<!\d)(\d{6})(?!\d)")
# 绝对价格条件(国电电力实测:'低于5元''高于5元'不可表达,却进了修复段被模型
# 造 close_below{value:5} 硬凑到预算耗尽)。确定性预扫描:数字+元 即拦,
# 零 LLM 成本,不受模型自查遗漏影响。百分比(5%)与年份(2024年)不命中。
_ABS_PRICE_RE = re.compile(
    r"(?:低于|高于|跌破|突破|涨到|跌到|涨破|回落到|升破|回踩)\s*[0-9]+(?:\.[0-9]+)?\s*元")
#: 方向词(判定树:同 Phrase 方向决定澄清卡候选组;策划表 R8-3)
_ABS_DOWN_VERBS = ("低于", "跌破", "跌到", "回落到", "回踩")
_ABS_UP_VERBS = ("高于", "突破", "涨到", "涨破", "升破")
_DATE_RANGE_RE = re.compile(
    r"(\d{4}-\d{2}-\d{2})\s*(?:到|至|~|～|—|–|-|,|，|\s)\s*(\d{4}-\d{2}-\d{2})")
_YEAR_RANGE_RE = re.compile(r"(\d{4})\s*年?\s*(?:到|至|~|～|—|–)\s*(\d{4})\s*年?")
_YEAR_FULL_RE = re.compile(r"(\d{4})\s*年(?:全年)?")


def _extract_symbol(text: str) -> str:
    """原话中第一个独立 6 位数字(模型漏提取时的代码兜底,带注记)。"""
    m = _SYMBOL_IN_TEXT_RE.search(text or "")
    return m.group(1) if m else ""


def _extract_window(text: str) -> tuple[str, str]:
    """从原话确定性提取时间窗(模型未归一化时的代码兜底)。

    认得的写法:2024-01-01到2024-12-31 / 2023到2024年 / 2024年全年 / 2024年。
    提取结果带注记落 spec.notes,语义可追溯;提取不到返回空对(交回追问)。
    """
    t = text or ""
    m = _DATE_RANGE_RE.search(t)
    if m:
        return m.group(1), m.group(2)
    m = _YEAR_RANGE_RE.search(t)
    if m:
        return f"{m.group(1)}-01-01", f"{m.group(2)}-12-31"
    m = _YEAR_FULL_RE.search(t)
    if m:
        return f"{m.group(1)}-01-01", f"{m.group(1)}-12-31"
    return "", ""


def parse_json_object(text: str) -> dict | None:
    """模型 JSON 容错截取(与 verifier._parse_scores 同套路)。"""
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return None
    try:
        js = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    return js if isinstance(js, dict) else None


def _fmt_n(n: float) -> str:
    return str(int(n)) if n == int(n) else str(n)


#: 标的名称/简称/拼音/代码 → 候选(注入缝:测试替换为零网络假实现)。
#: 代码只能来自"用户原话"或本解析接口,绝不允许模型编造——"不臆测"的可执行形式。
def _resolve_symbols(keyword: str) -> list[dict]:
    """关键词 → 候选标的(腾讯联想,已过滤到 A股/ETF/LOF;失败返回 [])。"""
    try:
        from ..fetchers.suggest import search_suggestions
        return search_suggestions(keyword, limit=8)
    except Exception:  # noqa: BLE001 —— 解析是增强面,失败退回追问
        return []


def _cand_label(c: dict) -> str:
    """候选项标签:「代码 名称」(点选后答复里的代码由 merge_answers 确定性取出)。"""
    return f"{c.get('symbol')} {c.get('name') or ''}".strip()


def contracts_unsupported(u) -> UnsupportedItem:
    """vocabulary.UnsupportedItem(term/reason/nearest) → contracts 型
    (text/reason/nearest_alternative)。两类同名 dataclass 字段不同,曾直接透传
    导致 web 序列化面字段错位——统一在此转换。"""
    return UnsupportedItem(text=u.term, reason=u.reason,
                           nearest_alternative=getattr(u, "nearest", ""))


class UnderstandService:
    """LLM 端口注入(chat: messages->str|None);核验与状态机纯代码。"""

    def __init__(self, chat, cfg=None, voc: Vocabulary | None = None) -> None:
        self.chat = chat
        self.cfg = cfg
        self.voc = voc or get_vocabulary()

    # ---------- 主入口 ----------
    def run(self, text: str, *, session_id: str = "", run_id: str = "",
            authority_hint: str = "default_ok") -> UnderstandResult:
        hit = _ABS_PRICE_RE.search(text or "")
        if hit:
            # R8-3 判定树:绝对价格是"可澄清"而非"真不可表达"——预扫描仍零 LLM
            # 先拦,但出口从硬拒改为澄清卡(选项=策划表,全可执行;最多一问)。
            return UnderstandResult(state=STATE_NEEDS_ASK,
                                    questions=[self._abs_price_clarify_card(hit, text)])
        raw = self.chat([{"role": "user",
                          "content": understand_prompt(text, self.voc, authority_hint)}],
                        cfg=self.cfg, temperature=0.1, max_tokens=1600, timeout=120) \
            if self._chat_wants_kwargs() else \
            self.chat([{"role": "user",
                        "content": understand_prompt(text, self.voc, authority_hint)}])
        js = parse_json_object(raw or "")
        if js is None:
            return UnderstandResult(
                state=STATE_NEEDS_ASK,
                questions=[AskQuestion("q_parse", "没能读懂你的描述,请换个说法,"
                                                  "或补充:标的代码、时间范围、买卖条件?")])
        return self.verify(js, text, session_id=session_id, run_id=run_id)

    def _chat_wants_kwargs(self) -> bool:
        import inspect
        try:
            sig = inspect.signature(self.chat)
            return "cfg" in sig.parameters or "temperature" in sig.parameters
        except (TypeError, ValueError):
            return False

    # ---------- 补答后确定性重核验(不再过 LLM:understand 的重跑=合入答复再核验) ----------
    def reverify(self, spec: IntentSpec) -> UnderstandResult:
        import copy
        return self._finalize(copy.deepcopy(spec), [])

    # ---------- R8-3 澄清卡(绝对价格→参考位改写;选项=策划表,全可执行) ----------
    def _abs_price_clarify_card(self, hit: re.Match, text: str) -> AskQuestion:
        from .vocabulary import ABS_PRICE_CLARIFY
        phrase = hit.group(0)
        n = float(re.search(r"([0-9]+(?:\.[0-9]+)?)", phrase).group(1))
        pct = str(int(n)) if n == int(n) else str(n)
        direction = ("down" if any(v in phrase for v in _ABS_DOWN_VERBS) else "up")
        opts = ABS_PRICE_CLARIFY.get(direction) or ABS_PRICE_CLARIFY["down"]
        options: list[str] = []
        rewrites: list[str] = []
        for o in opts:
            rw = o.rewrite.replace("{n}", pct)
            rewrites.append(rw)
            options.append(f"{rw}({o.note.replace('{n}', pct).replace('{N}', _fmt_n(n))})")
        return AskQuestion(
            "q_clarify_abs_price",
            f"「{phrase}」是按具体价格写的条件——行情会因除权除息变化,"
            "写死价格不可靠,系统不按具体价格回测(不做猜测近似)。你的意思更接近哪种?"
            "选一个,或在输入框里直接写出你要的写法:",
            options=options,
            default_hint="都不合适?直接写你的说法,如:跌破60日均线",
            payload={"kind": "clarify_absprice", "phrase": phrase,
                     "original_text": text or "", "rewrites": rewrites})

    @staticmethod
    def _map_clarify_answer(ans: str, rewrites: list[str]) -> str:
        """答复 → 改写(确定性):序号/选项原文(含差异标注)/自由输入三形态。"""
        a = (ans or "").strip()
        if not a:
            return ""
        m = re.match(r"^(\d+)\s*[.、)）:：,，]?\s*(.*)$", a)
        if m:
            i = int(m.group(1))
            rest = m.group(2).strip()
            if 1 <= i <= len(rewrites) and (not rest or rest in rewrites[i - 1]):
                return rewrites[i - 1]
            if i == len(rewrites) + 1 and not rest:
                return ""                      # 选了"都不是"但没给自由输入
        for rw in rewrites:
            if a == rw or a.startswith(rw + "(") or rw in a:
                return rw
        if "都不是" in a:
            return ""
        return a                               # 自由输入原样作为改写

    def clarify_reapply(self, q: AskQuestion, ans: str, *, session_id: str = "",
                        run_id: str = "") -> UnderstandResult:
        """澄清裁决续跑:原话替换命中短语 → 重过预扫描+重抽取(选定后带裁决续跑)。

        自由输入仍命中绝对价格 → UNSUPPORTED 终局(最多一问,不再回澄清卡)。"""
        p = q.payload or {}
        phrase = str(p.get("phrase") or "")
        original = str(p.get("original_text") or "")
        rewrites = [str(r) for r in (p.get("rewrites") or [])]
        rw = self._map_clarify_answer(ans, rewrites)
        if not rw or _ABS_PRICE_RE.search(rw):
            unsup = [contracts_unsupported(u) for u in self.voc.unsupported
                     if "绝对价格" in u.term] or \
                [contracts_unsupported(u) for u in self.voc.unsupported[:1]]
            return UnderstandResult(state=STATE_UNSUPPORTED, unsupported=unsup)
        new_text = original.replace(phrase, rw, 1)
        res = self.run(new_text, session_id=session_id, run_id=run_id)
        if res.spec is not None:
            res.spec.notes.append(f"澄清裁决:「{phrase}」→「{rw}」(用户选定)")
        return res

    # ---------- NEEDS_ASK 问题归一(补 field_hint + 防重复问) ----------
    _HINT_WORDS = (("symbol", ("标的", "代码")), ("start", ("开始", "起始")),
                   ("end", ("结束", "截止")), ("语义", ("规则", "条件", "买卖")))

    @classmethod
    def _normalize_questions(cls, questions: list[AskQuestion]) -> None:
        for q in questions:
            if not q.field_hint:
                for hint, words in cls._HINT_WORDS:
                    if any(w in q.text for w in words):
                        q.field_hint = hint
                        break

    @staticmethod
    def _already_asked(questions: list[AskQuestion], field: str) -> bool:
        return any(q.field_hint == field for q in questions)

    # ---------- 确定性核验(契约准入) ----------
    def verify(self, js: dict, original_text: str, *, session_id: str = "",
               run_id: str = "") -> UnderstandResult:
        spec_d = js.get("spec") or {}
        questions = [AskQuestion.from_dict(q) for q in (js.get("questions") or [])]
        unsupported = [UnsupportedItem.from_dict(u) for u in (js.get("unsupported") or [])]

        if unsupported:
            return UnderstandResult(state=STATE_UNSUPPORTED, unsupported=unsupported,
                                    questions=questions)

        frags: list[Fragment] = []
        seen: set[str] = set()
        for f in spec_d.get("fragments") or []:
            fid = str(f.get("fragment_id") or "").strip()
            ftext = str(f.get("text") or "").strip()
            kind = str(f.get("kind") or "entry")
            origin = str(f.get("origin") or ORIGIN_USER)
            if not FRAG_ID_RE.match(fid) or fid in seen:
                continue
            seen.add(fid)
            frags.append(Fragment(fragment_id=fid, text=ftext,
                                  kind=kind if kind in KINDS else "other",
                                  origin=origin if origin in (ORIGIN_USER, ORIGIN_DEFAULT)
                                  else ORIGIN_USER))
        # 逐字基准的降级/注记统一交给 review_understand(R8-1 加轴;空格归一后
        # 子串判定,防模型回显多空格被误杀)。
        authority = str(spec_d.get("inference_authority") or "default_ok")
        if authority not in AUTHORITY_LEVELS:
            authority = "default_ok"
        spec = IntentSpec(
            session_id=session_id, run_id=run_id,
            symbol=re.sub(r"\D", "", str(spec_d.get("symbol") or ""))[:6],
            symbol_name=str(spec_d.get("symbol_name") or "").strip(),
            start=str(spec_d.get("start") or "").strip(),
            end=str(spec_d.get("end") or "").strip(),
            fragments=frags, inference_authority=authority,
            notes=[str(n) for n in (spec_d.get("notes") or [])],
        )
        # —— 槽位代码兜底(核验哲学"不信任模型"的双向加强):原话里明明有、
        # 模型却没提取到(弱模型常见),代码直接从原话取,不再反问用户
        # (生产实测:"159516,2024年全年,…"被反问标的与区间,而两者都在原话里)。
        if not spec.symbol or len(spec.symbol) != 6:
            sym = _extract_symbol(original_text)
            if sym:
                spec.symbol = sym
                spec.notes.append(f"标的代码由代码从原话提取:{sym}")
        if not (DATE_RE.match(spec.start or "") and DATE_RE.match(spec.end or "")):
            s, e = _extract_window(original_text)
            if s and e:
                spec.start, spec.end = s, e
                spec.notes.append(f"时间窗由代码从原话提取:{s}~{e}")
        # —— R8-1 四轴确定性复核(零 LLM):加轴降级/kind 交叉修正/漏轴预筛
        from .review import review_understand
        review_notes, unused = review_understand(spec, original_text)
        spec.notes.extend(review_notes)
        return self._finalize(spec, questions, unused_blocks=unused)

    def _finalize(self, spec: IntentSpec, questions: list[AskQuestion],
                  unused_blocks: list[str] | None = None) -> UnderstandResult:
        # slot 类问题由代码权威发起(带可路由的 field_hint);模型对这些槽位的
        # 重复提问一律抑制(否则同一答案被两次消耗 → 续流错位)。
        self._normalize_questions(questions)
        slot_hints = {"symbol", "start", "end", "语义"}
        ask: list[AskQuestion] = [q for q in questions if q.field_hint not in slot_hints]
        # —— symbol 解析(不信任模型):名称→候选(不臆测) → 本地核验 → 三态兜底
        if not spec.symbol or len(spec.symbol) != 6:
            cands = _resolve_symbols(spec.symbol_name) if spec.symbol_name else []
            if len(cands) == 1:                      # 名称唯一命中:直接采用解析结果
                c = cands[0]
                spec.symbol = str(c.get("symbol") or "")
                spec.symbol_name = str(c.get("name") or "") or spec.symbol_name
                spec.notes.append(f"标的由名称解析:{spec.symbol_name}→{spec.symbol}")
            elif cands:                              # 多候选:选项卡点选(不自动猜)
                ask.append(AskQuestion(
                    "q_symbol_pick",
                    f"「{spec.symbol_name}」对应多个标的,选一个?或直接输入 6 位代码:",
                    options=[_cand_label(c) for c in cands[:8]],
                    field_hint="symbol"))
            else:                                    # 没线索/解析不到:追问(名称也可以)
                ask.append(AskQuestion(
                    "q_symbol",
                    "请给出标的:6 位代码,或直接写名称/简称(如「中微公司」「半导体ETF」)?",
                    field_hint="symbol"))
        else:
            fact = self._symbol_fact(spec.symbol)
            if fact is None:
                # 本地无缓存 ≠ 不可回测:在线确认是有效 A股/ETF/LOF 就放行,
                # 回测关卡的自动抓取会补行情(首跑多几秒);确认不了才追问。
                cands = _resolve_symbols(spec.symbol)
                exact = next((c for c in cands
                              if str(c.get("symbol") or "") == spec.symbol), None)
                if exact is not None:
                    spec.symbol_name = spec.symbol_name or str(exact.get("name") or "")
                    spec.notes.append(f"本地暂无行情缓存,回测时自动抓取:{spec.symbol}")
                elif cands:
                    ask.append(AskQuestion(
                        "q_symbol_pick",
                        f"没找到 {spec.symbol},你是不是想找这几个标的?",
                        options=[_cand_label(c) for c in cands[:8]],
                        field_hint="symbol"))
                else:
                    ask.append(AskQuestion(
                        "q_symbol_unknown",
                        f"暂时确认不了 {spec.symbol} 这个标的(代码可能有误,或网络不可用):"
                        "请检查代码,或改用名称再试?",
                        field_hint="symbol"))
            elif not spec.symbol_name:
                spec.symbol_name = fact
        # —— 时间窗:显式 > 默认注入(带注记)> 追问
        if not (DATE_RE.match(spec.start or "") and DATE_RE.match(spec.end or "")):
            if spec.inference_authority == "explicit":
                ask.append(AskQuestion(
                    "q_window",
                    "请给出回测起止日期(填一次即可,如:2024-01-01 到 2024-12-31)?",
                    field_hint="start"))
            else:
                today = date.today()
                spec.end = today.isoformat()
                spec.start = (today - timedelta(days=_DEFAULT_WINDOW_DAYS)).isoformat()
                spec.notes.append(f"时间窗缺省注入:{spec.start}~{spec.end}(default_ok)")
        # —— 语义片段底线
        if not spec.semantic_fragments():
            ask.append(AskQuestion("q_semantics",
                                   "没识别出任何买卖规则(入场/离场条件),能补一句吗?",
                                   field_hint="语义"))
        if ask:
            return UnderstandResult(state=STATE_NEEDS_ASK, spec=spec, questions=ask,
                                    unused_blocks=list(unused_blocks or []))
        return UnderstandResult(state=STATE_READY, spec=spec,
                                unused_blocks=list(unused_blocks or []))

    # ---------- 事实源(行情缓存 + etf 表,只读) ----------
    def _symbol_fact(self, symbol: str) -> str | None:
        from . import tools
        if tools.check_data(symbol).get("ok"):
            try:
                from alphaprism.db import connect
                from alphaprism.paths import DB_PATH
                if DB_PATH.exists():
                    conn = connect()
                    try:
                        row = conn.execute(
                            "SELECT name FROM etf WHERE symbol=?", (symbol,)).fetchone()
                        if row:
                            return str(row["name"] or "")
                    finally:
                        conn.close()
            except Exception:  # noqa: BLE001 - 名称回填失败不影响代码核验结论
                pass
            return ""
        return None


# ---------- NEEDS_ASK 补答续流(§4.2 v3:understand 未定稿,重跑是对的) ----------

def merge_answers(spec: IntentSpec, answers: dict[str, str]) -> IntentSpec:
    """把追答复答合入半成品 spec(qid 或 field_hint → 值);symbol 类答复重新核验在重跑里。"""
    for key, val in (answers or {}).items():
        val = str(val or "").strip()
        if not val:
            continue
        if key in ("symbol", "q_symbol", "q_symbol_unknown", "q_symbol_pick"):
            # 答复可能是 6 位代码,也可能是名称/简称/「代码 名称」选项卡文本:
            # 抠到 6 位数字 → 直接用;否则存为 symbol_name,重核验时走名称解析
            # (否则答名称会被抠成空 → 反复追问,死循环)。
            digits = re.sub(r"\D", "", val)
            if len(digits) >= 6:
                spec.symbol = digits[:6]
            else:
                spec.symbol_name = val
        elif key in ("start", "q_start", "q_window"):
            s, e = _extract_window(val)
            if s and e:
                # 用户把起止一并答进一格("2024-01-01,2024-12-31")→ 拆开双填
                spec.start, spec.end = s, e
            else:
                spec.start = val
        elif key in ("end", "q_end"):
            spec.end = val
        elif key == "inference_authority" and val in AUTHORITY_LEVELS:
            spec.inference_authority = val
        else:
            spec.notes.append(f"用户补答 {key}: {val}")
    spec.revision += 1
    return spec
