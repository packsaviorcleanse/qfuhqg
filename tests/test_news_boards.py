# -*- coding: utf-8 -*-
"""P5 验收:数据看板(9 板块,零 LLM,只读)。

验收项(§六 P5):
  - 9 板块均可渲染(冷启动空库也必须能渲染,不报错);
  - 样本不足的组显示 `n < 20` 标注;
  - alpha 曲线**新旧分两条**(不合并);
  - 分层**单维**(不做多维交叉);
  - 新旧数据**分表读、分别标注**;
  - 单板块失败不拖垮全页。
"""
from __future__ import annotations

import json

import pytest

from alphaprism.news import boards as B


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def _no_index(*_a, **_kw):
        raise RuntimeError("测试不联网")
    monkeypatch.setattr("alphaprism.morning_verify.fetch_index_daily", _no_index,
                        raising=False)
    monkeypatch.setattr("alphaprism.fetchers.etf_kline.fetch_index_daily", _no_index,
                        raising=False)


@pytest.fixture()
def conn(tmp_path):
    from alphaprism import db as dbmod

    c = dbmod.connect(tmp_path / "t.db")
    dbmod.init_db(c)
    yield c
    c.close()


def _run(conn, run_id="r1", **over) -> None:
    cols = {"run_id": run_id, "trade_date": over.pop("trade_date", "2026-09-25"),
            "coverage": 1.0, "raw_count": 100, "dedup_count": 90,
            "batches_total": 4, "batches_done": 4, "calls_total": 20,
            "steps_used": 30, "max_steps_hit": 0, "degraded": 0, "fallback_used": 0,
            "data_unavailable": 0, "lamp_level": "green", "critique_runs": 3,
            "critique_fixes": 1}
    cols.update(over)
    conn.execute(f"INSERT OR REPLACE INTO news_run ({','.join(cols)}) "
                 f"VALUES ({','.join('?' * len(cols))})", tuple(cols.values()))
    conn.commit()


def _label(conn, mid, *, event_type="corporate_earnings", actor_id="688012",
           scope="company", severity="medium", polarity="bearish",
           transmission='["policy"]', pi=None) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO news_label (message_id, run_id, trade_date, scope,"
        " polarity, severity, transmission, event_type, actor_id, pool_impact, degraded)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,0)",
        (mid, "r1", "2026-09-01", scope, polarity, severity, transmission, event_type,
         actor_id, json.dumps(pi or {"industries": [], "symbols": []})))
    conn.commit()


# ================================================================ 冷启动

def test_all_nine_boards_render_on_empty_db(conn):
    """★ 冷启动空库也必须能渲染 9 板块(看板无数据是**已知且可接受**的)。

    每个板块都要有 title/desc,且**不报错** —— 空库返回 0/空数组,不是异常。
    """
    out = B.build_boards(conn)
    assert len(out) == 9
    assert set(out) == set(B.BOARDS)
    for k, v in out.items():
        assert v.get("title") and v.get("desc"), k
        assert "error" not in v, (k, v.get("error"))


def test_empty_boards_flag_small_sample(conn):
    """空库时所有样本量相关板块都标 `small_sample`(诚实标注,不画假曲线)。"""
    out = B.build_boards(conn)
    for k in ("verification", "critique", "fallback", "calls", "coverage", "enums",
              "actors", "price_echo"):
        assert out[k].get("small_sample") is True, k


# ================================================================ 应验率账单

def test_verification_board_is_single_dimension(conn):
    """★ 分层**单维**:by_scope / by_severity / by_event_type 各自独立,不交叉。"""
    _label(conn, 1, scope="macro_policy", severity="high", event_type="monetary_policy")
    _label(conn, 2, scope="company", severity="medium")
    conn.execute("INSERT INTO news_target (message_id, run_id, trade_date, target_kind,"
                 " target_code, variant, resolve_status) VALUES (1,'r1','2026-09-01',"
                 "'index','000001.SH','post_critique','ok')")
    conn.execute("INSERT INTO news_target (message_id, run_id, trade_date, target_kind,"
                 " target_code, variant, resolve_status) VALUES (2,'r1','2026-09-01',"
                 "'stock','688012','post_critique','ok')")
    conn.execute("INSERT INTO news_target_verification (target_id, n_day, outcome)"
                 " VALUES (1,20,'应验')")
    conn.execute("INSERT INTO news_target_verification (target_id, n_day, outcome)"
                 " VALUES (2,20,'未应验')")
    conn.commit()
    b = B.build_boards(conn, ["verification"])["verification"]
    assert b["new"]["dimensions"] == ["scope", "severity", "event_type"]
    for dim in ("by_scope", "by_severity", "by_event_type"):
        assert sum(c["n"] for c in b["new"][dim]) == b["new"]["total"]["n"] == 2
    assert b["dimensions"]["scope"] == ["company", "macro_policy"]


def test_verification_board_labels_legacy_separately(conn):
    """★ 新旧**分表读、分别标注**:旧口径单列,不与新版合并。"""
    b = B.build_boards(conn, ["verification"])["verification"]
    assert b["new"]["source"] == "new"
    assert b["legacy"]["source"] == "legacy" and b["legacy"]["label"] == "旧口径"


def test_verification_board_counts_unresolved(conn):
    """`unresolved` 计数进看板(Agent 实体识别质量的指标)。"""
    _label(conn, 1, event_type="regulatory_action", scope="company")
    conn.execute("INSERT INTO news_target (message_id, run_id, trade_date, target_kind,"
                 " target_code, variant, resolve_status, reason) VALUES (1,'r1',"
                 "'2026-09-01','index','000001.SH','post_critique','unresolved','无法解析')")
    conn.commit()
    b = B.build_boards(conn, ["verification"])["verification"]
    assert b["unresolved"]["unresolved"] == 1
    assert b["unresolved"]["labeled_messages"] == 1


# ================================================================ alpha 曲线

def test_alpha_board_keeps_new_and_legacy_separate(conn):
    """★ alpha 曲线**新旧分两条,不合并**(两套分类口径不同)。"""
    _label(conn, 1)
    conn.execute("INSERT INTO news_target (message_id, run_id, trade_date, target_kind,"
                 " target_code, variant, resolve_status) VALUES (1,'r1','2026-09-01',"
                 "'stock','688012','post_critique','ok')")
    conn.execute("INSERT INTO news_target_verification (target_id, n_day, outcome, excess)"
                 " VALUES (1,20,'应验',-0.03)")
    conn.commit()
    b = B.build_boards(conn, ["alpha"])["alpha"]
    assert "new" in b and "legacy" in b            # 两条独立
    assert len(b["new"]) == 1 and b["legacy"] == []
    assert "不合并" in b["note"]


# ================================================================ 枚举完备性

def test_enum_board_breaks_down_by_dimension(conn):
    """★ `other` 占比**分维度看**:否则分类缺失会被误判成"枚举不够"。"""
    _label(conn, 1, event_type="other", transmission='["other"]')
    _label(conn, 2, event_type="mna", transmission='["policy"]')
    b = B.build_boards(conn, ["enums"])["enums"]
    fields = {d["field"]: d for d in b["dimensions"]}
    assert fields["event_type"]["other"] == 1 and fields["event_type"]["n"] == 2
    assert fields["transmission"]["other"] == 1
    # 阈值**先不定**(§十 #6)
    assert "阈值未定" in b["note"]


# ================================================================ 实体归一化

def test_actor_board_reports_unknown_and_alias_table(conn):
    _label(conn, 1, actor_id="688012")
    _label(conn, 2, actor_id="unknown")
    b = B.build_boards(conn, ["actors"])["actors"]
    assert b["unknown"] == 1 and b["total"] == 2 and b["unknown_rate"] == 0.5
    assert b["alias_entries"] > 0
    assert "正常结果" in b["note"]


# ================================================================ 覆盖率 / 调用 / 兜底

def test_coverage_board_lists_six_reasons(conn):
    _run(conn, coverage=0.4, uncovered_reason="partition_gap")
    b = B.build_boards(conn, ["coverage"])["coverage"]
    assert b["runs"] == 1 and b["avg_coverage"] == 0.4
    assert b["reasons"][0]["key"] == "partition_gap"
    assert "批次划分遗漏" in b["reasons"][0]["text"]


def test_calls_board_flags_circuit_breaker(conn):
    """熔断是**异常路径**:看板把它单独计数(频繁触发 = 参数失配的信号)。"""
    _run(conn, max_steps_hit=1, calls_total=999)
    b = B.build_boards(conn, ["calls"])["calls"]
    assert b["circuit_breaker_runs"] == 1


def test_fallback_board_rates(conn):
    _run(conn, run_id="r1", degraded=1, fallback_used=1, data_unavailable=0)
    _run(conn, run_id="r2", degraded=0, fallback_used=0, data_unavailable=1)
    b = B.build_boards(conn, ["fallback"])["fallback"]
    assert b["runs"] == 2
    assert b["degrade_rate"] == 0.5 and b["fallback_rate"] == 0.5
    assert b["unavailable_rate"] == 0.5


def test_critique_board_rates(conn):
    _run(conn, critique_runs=4, critique_fixes=2)
    conn.execute("INSERT INTO news_critique (run_id, message_id, field, verdict)"
                 " VALUES ('r1',1,'polarity','correct')")
    conn.execute("INSERT INTO news_critique (run_id, message_id, field, verdict)"
                 " VALUES ('r1',2,'polarity','wrong')")
    conn.commit()
    b = B.build_boards(conn, ["critique"])["critique"]
    assert b["critique_runs"] == 4 and b["critique_fixes"] == 2 and b["fix_rate"] == 0.5
    assert b["graded"] == 2 and b["correct_rate"] == 0.5
    # 观测窗口要写清楚(当天不可能验收)
    assert "交易日" in b["note"]


def test_price_echo_board(conn):
    _label(conn, 1, event_type="price_echo")
    _label(conn, 2, event_type="mna")
    b = B.build_boards(conn, ["price_echo"])["price_echo"]
    assert b["count"] == 1 and b["total"] == 2 and b["rate"] == 0.5
    assert "14%" in b["note"]                   # 引用 §11.6 的实测诊断


# ================================================================ 下钻与容错

def test_board_detail_returns_rows(conn):
    _label(conn, 1, actor_id="unknown")
    d = B.board_detail(conn, "actors")
    assert d["key"] == "actors" and len(d["rows"]) == 1


def test_board_detail_unknown_key_is_empty_not_error(conn):
    assert B.board_detail(conn, "nope")["rows"] == []


def test_one_broken_board_does_not_break_the_rest(conn, monkeypatch):
    """★ 单板块失败**不拖垮全页**:该板块记 error,其余照常返回。"""
    def _boom(_conn):
        raise RuntimeError("故意炸")
    monkeypatch.setitem(B._BUILDERS, "critique", _boom)
    out = B.build_boards(conn)
    assert "故意炸" in out["critique"]["error"]
    assert "error" not in out["coverage"]
    assert out["critique"]["title"]                 # 标题仍在,前端可渲染错误态


def test_boards_are_read_only(conn):
    """看板**只读**:跑一遍不得改动任何表。"""
    _run(conn)
    _label(conn, 1)
    before = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
              for t in ("news_label", "news_run", "news_target", "news_critique")}
    B.build_boards(conn)
    after = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in before}
    assert before == after


# ================================================================ 价格回声探针
#
# 第 9 条消歧规则(2026-09-27)的**观测口**。
#
# **要观测的盲区**:`price_echo` 按 §3.3 **不进灯** —— 于是"价格播报里藏着事件"
# = 该事件**对灯完全不可见**。第 9 条规则本身实测**没能修复**这个误判
# (200 条配对消融:0 修好 / 1 反向),所以真正的产出是**探针**:
# 把静默漏掉变成账单上可见的数字。

SUSPECT_FLAG = "disambiguation_suspect:price_echo->contract_order"


def _echo(conn, mid, *, inconsistent=None, text="") -> None:
    conn.execute(
        "INSERT OR REPLACE INTO news_label (message_id, run_id, trade_date, scope,"
        " polarity, severity, transmission, event_type, actor_id, pool_impact,"
        " inconsistent, degraded) VALUES (?,?,?,?,?,?,?,?,?,?,?,0)",
        (mid, "r1", "2026-09-27", "industry", "bearish", "low", "[]", "price_echo",
         "X", "{}", json.dumps(inconsistent or [], ensure_ascii=False)))
    if text:
        conn.execute(
            "INSERT OR IGNORE INTO news_raw(id, run_id, trade_date, ts, source, text,"
            " cross, fetched_at) VALUES (?,?,?,?,?,?,1,?)",
            (mid, "r1", "2026-09-27", "2026-09-27T09:00", "sina", text, "t"))
    conn.commit()


def test_price_echo_board_reports_probe_suspects(conn):
    """★ 必须给出"price_echo 里有多少条藏着事件" —— 这是该盲区**唯一**的观测口。"""
    _echo(conn, 1)                                     # 干净的价格播报
    _echo(conn, 2, inconsistent=[SUSPECT_FLAG])
    _echo(conn, 3, inconsistent=[SUSPECT_FLAG, "polarity_without_transmission"])
    _label(conn, 4, event_type="monetary_policy")      # 非回声 → 不计入分母

    b = B.build_boards(conn, ["price_echo"])["price_echo"]
    assert b["count"] == 3, "price_echo 共 3 条"
    s = b["suspect"]
    assert (s["n"], s["of"]) == (2, 3), f"应 2/3;实际 {s['n']}/{s['of']}"
    assert s["rate"] == pytest.approx(2 / 3, abs=1e-3)
    assert "不进灯" in s["note"], "必须写明该盲区的性质"


def test_suspect_prefix_match_is_not_brittle_on_expect(conn):
    """只认前缀,不认整串 —— 探针的 `expect` 将来改了,看板不该跟着算不出来。"""
    _echo(conn, 1, inconsistent=["disambiguation_suspect:price_echo->别的类型"])
    b = B.build_boards(conn, ["price_echo"])["price_echo"]
    assert b["suspect"]["n"] == 1


def test_price_echo_board_survives_empty_table(conn):
    """空表不得炸(看板懒刷新,首日就是空的)。"""
    b = B.build_boards(conn, ["price_echo"])["price_echo"]
    assert b["count"] == 0 and b["suspect"]["n"] == 0
    assert b["suspect"]["rate"] == 0.0


def test_price_echo_drilldown_puts_suspects_first(conn):
    """下钻要把**命中的排最前** —— 那才是最该先看的一批。"""
    _echo(conn, 1, text="纽约期金突破4690美元/盎司，日内涨2.60%")
    _echo(conn, 2, inconsistent=[SUSPECT_FLAG],
          text="Akamai美股盘前涨21%，此前公司与Anthropic签署了116亿美元云计算协议。")
    d = B.board_detail(conn, "price_echo")
    assert d["rows"], "应有明细"
    assert d["rows"][0]["message_id"] == 2, "命中的必须排最前"
    assert "签" in (d["rows"][0].get("text") or "")
    assert "sorted_by" in d
