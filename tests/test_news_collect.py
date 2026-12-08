# free signals: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""P0 采集层回归(docs/盘前方案-实施方案.md §3.1)。

覆盖:
  - 时间窗解析(含周末/长假往前跳);
  - 时间窗裁剪(现行实现**没有**裁剪,是"只看 37 分钟"的根因);
  - 时间不可解析的条目**必须保留**(丢弃会静默缩小输入集 → 覆盖率虚高);
  - 落库幂等 + id 稳定(重复 run 不产生新 id,否则跨 run 覆盖率比对失效)。

**不打网络**:`fetch_feeds` 一律 monkeypatch。
"""
from datetime import datetime

import pytest

from alphaprism.news import collect as C


# ---------------------------------------------------------------- 时间窗

def test_window_is_prev_trading_day_1500_to_today_0915(monkeypatch):
    """目标形态 §1.1:上一交易日 15:00 → 当日 09:15。"""
    monkeypatch.setattr("alphaprism.fetchers.fuyao.is_trading_day",
                        lambda d=None: True)          # 每天都当交易日
    now = datetime(2026, 9, 8, 9, 30)                 # 周二
    since, until = C.resolve_window(now)
    assert since == datetime(2026, 9, 7, 15, 0)       # 周一 15:00
    assert until == datetime(2026, 9, 8, 9, 15)       # 周二 09:15
    assert round((until - since).total_seconds() / 3600, 2) == 18.25


def test_window_skips_weekend(monkeypatch):
    """周一盘前:上一交易日是**上周五**,不是周日。"""
    def _td(d=None):
        return datetime.strptime(d, "%Y%m%d").weekday() < 5
    monkeypatch.setattr("alphaprism.fetchers.fuyao.is_trading_day", _td)
    now = datetime(2026, 9, 7, 9, 30)                 # 周一
    since, until = C.resolve_window(now)
    assert since == datetime(2026, 9, 4, 15, 0)       # 周五
    assert until == datetime(2026, 9, 7, 9, 15)


def test_window_falls_back_when_calendar_broken(monkeypatch):
    """日历全 False(异常)→ 退化为昨天,不抛异常、不死循环。"""
    monkeypatch.setattr("alphaprism.fetchers.fuyao.is_trading_day",
                        lambda d=None: False)
    now = datetime(2026, 9, 8, 9, 30)
    since, _ = C.resolve_window(now)
    assert since == datetime(2026, 9, 7, 15, 0)


def test_window_after_close_anchors_to_next_session(monkeypatch):
    """★ 盘后(≥15:00)必须锚定**下一交易日**,不能锚定"今日 09:15"。

    实测踩过的坑:22:47 运行时若锚定今日 09:15,`until` 已过去,
    当前抓到的消息全被当作"太晚"裁掉 → **0 条**。
    """
    monkeypatch.setattr("alphaprism.fetchers.fuyao.is_trading_day",
                        lambda d=None: True)
    now = datetime(2026, 9, 8, 22, 47)                # 周二盘后
    since, until = C.resolve_window(now)
    assert until == datetime(2026, 9, 9, 9, 15)       # 周三 09:15
    assert since == datetime(2026, 9, 8, 15, 0)       # 周二 15:00
    assert until > now                                # ★ 窗口必须"朝向未来"


def test_window_after_close_skips_weekend(monkeypatch):
    """周五盘后 → 下一交易日是**下周一**。"""
    def _td(d=None):
        return datetime.strptime(d, "%Y%m%d").weekday() < 5
    monkeypatch.setattr("alphaprism.fetchers.fuyao.is_trading_day", _td)
    now = datetime(2026, 9, 4, 22, 0)                 # 周五盘后
    since, until = C.resolve_window(now)
    assert until == datetime(2026, 9, 7, 9, 15)       # 下周一
    assert since == datetime(2026, 9, 4, 15, 0)       # 周五


def test_window_during_trading_hours_falls_back(monkeypatch):
    """★ 盘中(09:15–15:00):下一窗口起点还没到 → 退回最近已收口的窗口。

    若不退回,`since`(=今日 15:00)会晚于 `now` → 得到空集。
    """
    monkeypatch.setattr("alphaprism.fetchers.fuyao.is_trading_day",
                        lambda d=None: True)
    now = datetime(2026, 9, 8, 11, 0)                 # 周二盘中
    since, until = C.resolve_window(now)
    assert until == datetime(2026, 9, 8, 9, 15)       # 今日 09:15(已收口)
    assert since == datetime(2026, 9, 7, 15, 0)
    assert since < now                                # ★ 窗口起点必须早于现在


def test_window_is_always_well_formed(monkeypatch):
    """任意时刻:since < until,且跨度恰为 18.25h(跨周末亦然)。"""
    monkeypatch.setattr("alphaprism.fetchers.fuyao.is_trading_day",
                        lambda d=None: True)
    for hh in (0, 8, 9, 12, 14, 15, 18, 23):
        since, until = C.resolve_window(datetime(2026, 9, 8, hh, 30))
        assert since < until, f"{hh}:30 窗口倒挂"
        assert round((until - since).total_seconds() / 3600, 2) == 18.25


# ---------------------------------------------------------------- 裁剪

def _feed(items, **kw):
    base = {"sources": [], "items": items, "fetched_at": "2026-09-08T09:15:00",
            "any_ok": True, "all_failed": False, "stale": False,
            "latest_ts": "", "window": {}}
    base.update(kw)
    return base


def test_window_clipping_drops_out_of_range():
    """★ 这是"只看 37 分钟"的根因修复:现行 `fetch_feeds` 无裁剪。"""
    items = [
        {"time": "2026-09-07 14:00:00", "text": "太早", "cross": 1},   # 窗外
        {"time": "2026-09-07 16:00:00", "text": "窗内", "cross": 1},
        {"time": "2026-09-08 08:00:00", "text": "窗内", "cross": 1},
        {"time": "2026-09-08 10:00:00", "text": "太晚", "cross": 1},   # 窗外
    ]
    kept, dropped, unparsed = C.news_mod._in_window(
        items, datetime(2026, 9, 7, 15, 0), datetime(2026, 9, 8, 9, 15))
    assert [k["text"] for k in kept] == ["窗内", "窗内"]
    assert dropped == 2
    assert unparsed == 0


def test_unparsable_time_is_kept_not_dropped():
    """★ 时间不可解析的条目**保留**。

    丢弃它们会静默缩小输入集,让覆盖率虚高(§4.3 失效场景)。
    宁可留下待 Agent 处理——这属于"诚实降级"。
    """
    items = [
        {"time": "", "text": "无时间", "cross": 1},
        {"time": "garbage", "text": "坏时间", "cross": 1},
        {"time": "2026-09-07 16:00:00", "text": "正常", "cross": 1},
    ]
    kept, dropped, unparsed = C.news_mod._in_window(
        items, datetime(2026, 9, 7, 15, 0), datetime(2026, 9, 8, 9, 15))
    assert len(kept) == 3            # 全部保留
    assert dropped == 0
    assert unparsed == 2             # 但如实计数


def test_no_window_means_no_clipping():
    """`since`/`until` 均为 None 时不裁剪——兼容旧调用。"""
    items = [{"time": "2020-01-01 00:00:00", "text": "远古", "cross": 1}]
    kept, dropped, unparsed = C.news_mod._in_window(items, None, None)
    assert len(kept) == 1 and dropped == 0 and unparsed == 0


# ---------------------------------------------------------------- 落库

@pytest.fixture()
def conn(tmp_path):
    from alphaprism.db import connect, init_db
    c = connect(tmp_path / "t.db")
    init_db(c)
    yield c
    c.close()


def test_news_raw_table_exists(conn):
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(news_raw)")}
    assert cols == {"id", "run_id", "trade_date", "ts", "source", "text",
                    "cross", "fetched_at"}


def test_persist_is_idempotent_and_ids_are_stable(conn):
    """★ 重复 run 不产生新行,**且同一消息拿到同一个 id**。

    id 漂移会让跨 run 的覆盖率比对与验证关联全部失效。
    """
    raw1 = [{"id": None, "time": "2026-09-08T02:30", "source": "sina",
             "text": "美联储主席讲话", "cross": 2}]
    C._persist(conn, "run1", "2026-09-08", raw1, "2026-09-08T09:15:00")
    first_id = raw1[0]["id"]
    assert first_id is not None

    raw2 = [{"id": None, "time": "2026-09-08T02:30", "source": "sina",
             "text": "美联储主席讲话", "cross": 2}]
    C._persist(conn, "run2", "2026-09-08", raw2, "2026-09-08T09:20:00")
    assert raw2[0]["id"] == first_id                 # id 稳定
    n = conn.execute("SELECT COUNT(*) c FROM news_raw").fetchone()["c"]
    assert n == 1                                    # 不重复插入


def test_persist_same_text_different_time_are_distinct(conn):
    """同一文本不同时刻 = 两条(快讯会被重复播报,时间不同)。"""
    a = [{"id": None, "time": "2026-09-08T02:30", "source": "sina",
          "text": "同一句话", "cross": 1}]
    b = [{"id": None, "time": "2026-09-08T03:30", "source": "sina",
          "text": "同一句话", "cross": 1}]
    C._persist(conn, "r1", "2026-09-08", a, "x")
    C._persist(conn, "r1", "2026-09-08", b, "x")
    assert a[0]["id"] != b[0]["id"]
    assert conn.execute("SELECT COUNT(*) c FROM news_raw").fetchone()["c"] == 2


def test_trade_date_is_session_day_not_run_day(conn, monkeypatch):
    """★ trade_date 取**窗口收口的交易日**,不是 run 的日历日。

    这是实测踩到的 bug:若取 `now.date()`,盘后 22:47 与次日盘前 08:00
    跑同一窗口会得到不同 trade_date → 同一消息因 `UNIQUE(trade_date,ts,text)`
    被存成 2–3 行 → **正是 `news_label` 主键设计里要避免的"同消息重复计数"**,
    会在 news_raw 上复活。

    断言:跨"日界"的三次 run 得到同一个 trade_date,且只落 1 行。
    """
    monkeypatch.setattr("alphaprism.fetchers.fuyao.is_trading_day",
                        lambda d=None: True)
    item = {"time": "2026-09-24 20:00:00", "text": "隔夜消息", "source": "sina",
            "cross": 1}
    monkeypatch.setattr(C.news_mod, "fetch_feeds",
                        lambda **kw: _feed([dict(item)]))

    for run_at in (datetime(2026, 9, 24, 22, 47),      # 盘后
                   datetime(2026, 9, 25, 8, 0),        # 次日盘前
                   datetime(2026, 9, 25, 9, 10)):      # 次日临近开盘
        out = C.collect_window(conn=conn, now=run_at)
        # 三次 run 的窗口都收口于 09-25
        assert out["window"]["until"].startswith("2026-09-25")
        assert out["raw"][0]["id"] is not None

    n = conn.execute("SELECT COUNT(*) c FROM news_raw").fetchone()["c"]
    assert n == 1, f"同一窗口跨日界重复落库了 {n} 行 —— trade_date 取错了"
    tds = {r["trade_date"] for r in conn.execute("SELECT trade_date FROM news_raw")}
    assert tds == {"2026-09-25"}                     # 全部锚到 session day


# ---------------------------------------------------------------- 端到端(离线)

def test_collect_window_end_to_end_offline(conn, monkeypatch):
    """全链路离线:抓取 → 裁剪 → 落库 → 回填 id → 统计批次。"""
    monkeypatch.setattr("alphaprism.fetchers.fuyao.is_trading_day",
                        lambda d=None: True)
    monkeypatch.setattr(C.news_mod, "fetch_feeds",
                        lambda **kw: _feed([
                            {"time": "2026-09-07 16:00:00", "text": "隔夜消息A",
                             "source": "sina", "cross": 2},
                            {"time": "2026-09-08 08:00:00", "text": "隔夜消息B",
                             "source": "em", "cross": 1},
                        ], window={"dropped": 0, "unparsed": 0,
                                   "fetched": 2, "kept": 2}))
    out = C.collect_window(conn=conn, now=datetime(2026, 9, 8, 9, 30))
    assert len(out["raw"]) == 2
    assert all(r["id"] for r in out["raw"])              # id 已回填
    assert out["window"]["hours"] == 18.25
    assert out["window"]["since"] == "2026-09-07T15:00"
    assert out["window"]["until"] == "2026-09-08T09:15"
    assert out["window"]["batches"] == 1                 # 2 条 → 1 批
    assert out["health"]["any_ok"] is True
    assert out["raw"][0]["time"] == "2026-09-07T16:00"   # 时间已归一为 ISO


def test_actual_span_reports_future_and_reachable():
    """★ 窗口"声称跨度"与"实际可达"必须分开报。

    实测:周五 20:00 跑,`resolve_window` 锚到**下一交易日** → hours=90.25,
    但其中 61.3h 是**未来**(不可能有消息),实际数据只有 22.95h。
    只标"90.25h"会让人以为拿到了完整隔夜数据。
    """
    from datetime import datetime, timedelta

    from alphaprism.news.collect import _actual_span

    now = datetime.now()
    # 窗口:10 小时前 → 10 小时后(其中一半是未来)
    since, until = now - timedelta(hours=10), now + timedelta(hours=10)
    raw = [{"time": (now - timedelta(hours=10)).strftime("%Y-%m-%dT%H:%M")},
           {"time": (now - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M")}]
    span = _actual_span(raw, since, until)
    assert span["data_hours"] == 8.0, span          # 10h 前 → 2h 前 = 8h
    assert 9.5 <= span["future_hours"] <= 10.5, span  # 未来约 10h
    assert 0.35 <= span["reachable_ratio"] <= 0.45, span  # 8/20
    assert span["data_since"] and span["data_until"]


def test_actual_span_handles_empty_and_bad_times():
    """无数据 / 时间不可解析 → 不得抛异常,给 0 并如实报未来时长。"""
    from datetime import datetime, timedelta

    from alphaprism.news.collect import _actual_span

    now = datetime.now()
    since, until = now - timedelta(hours=5), now + timedelta(hours=5)
    span = _actual_span([], since, until)
    assert span["data_hours"] == 0.0 and span["reachable_ratio"] == 0.0
    assert span["future_hours"] > 0
    span2 = _actual_span([{"time": "不是时间"}, {"time": None}], since, until)
    assert span2["data_hours"] == 0.0


def test_collect_window_reports_batches_by_batch_size(conn, monkeypatch):
    """批次数由条数推导(§4.2 `max_steps` 的输入)。"""
    monkeypatch.setattr("alphaprism.fetchers.fuyao.is_trading_day",
                        lambda d=None: True)
    n = C.BATCH_SIZE * 3 + 1                             # 76 条 → 4 批
    monkeypatch.setattr(C.news_mod, "fetch_feeds",
                        lambda **kw: _feed([
                            {"time": "2026-09-08 08:00:00", "text": f"消息{i}",
                             "source": "sina", "cross": 1} for i in range(n)]))
    out = C.collect_window(conn=conn, now=datetime(2026, 9, 8, 9, 30))
    assert len(out["raw"]) == n
    assert out["window"]["batches"] == 4


def test_collect_window_marks_data_unavailable(conn, monkeypatch):
    """★ 数据全失败必须如实上报(供灰灯判定)——不得静默变成"没消息"。

    现行实现在这一点上是反的:`compose_state([])` 返回 green「今日正常」。
    """
    monkeypatch.setattr("alphaprism.fetchers.fuyao.is_trading_day",
                        lambda d=None: True)
    monkeypatch.setattr(C.news_mod, "fetch_feeds",
                        lambda **kw: _feed([], any_ok=False, all_failed=True))
    out = C.collect_window(conn=conn, now=datetime(2026, 9, 8, 9, 30))
    assert out["raw"] == []
    assert out["health"]["all_failed"] is True
    assert out["health"]["any_ok"] is False
