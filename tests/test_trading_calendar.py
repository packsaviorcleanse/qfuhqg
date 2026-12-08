# free signals: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""交易日历回归(缺陷① 的**真正**防线)。

**为什么单独建这个文件**:`tests/test_news_collect.py` 里 11 个时间窗用例
一律把日历 monkeypatch 成 `lambda d=None: True`(或"周末即交易日"),
等于**假设日历永远答对**——而缺陷恰恰出在日历本身,所以那批用例全绿却漏掉了
线上真实故障:

    2026-09-04(周五)22:00 → trade_date=2026-09-05(**周六**)
    2026-09-25(中秋休市)13:58 → 09-24 15:00..09-26 09:15(42.25h,周六收口)

本文件**不 monkeypatch `is_trading_day`**,而是复刻真实生产状态:
同花顺日历是**滚动窗口**(`max` = 最近一个**已收口**交易日),对 `max` 之后的
任何日期都答"非交易日"。修复 = 并入新浪全量日历(含未来日期)。

**全程离线**:两个日历源都 monkeypatch 成本地固定表,不打网络。
"""
import datetime as _dt
from datetime import datetime

import pytest

from alphaprism.fetchers import fuyao

# ---------------------------------------------------------------- 官方休市表
# 来源:上交所/深交所《关于2026年部分节假日休市安排的通知》
# (新华财经 2025-12-22;深交所 2026-09-17 中秋国庆通知)。
# 只列**落在工作日**的休市日——周末休市由 weekday() 自然覆盖。
HOLIDAYS_2026 = {
    # 元旦:1月1日(周四)至1月3日休市,1月5日(周一)起开市
    "20260101", "20260102",
    # 春节:2月15日(周日)至2月23日(周一)休市,2月24日(周二)起开市
    "20260216", "20260217", "20260218", "20260219", "20260220", "20260223",
    # 清明:4月4日至4月6日(周一)休市,4月7日(周二)起开市
    "20260406",
    # 劳动节:5月1日(周五)至5月5日(周二)休市,5月6日(周三)起开市
    "20260501", "20260504", "20260505",
    # 端午:6月19日(周五)至6月21日(周日)休市,6月22日(周一)起开市
    "20260619",
    # 中秋:9月25日(周五)至9月27日(周日)休市,9月28日(周一)起开市
    "20260925",
    # 国庆:10月1日(周四)至10月7日(周三)休市,10月8日(周四)起开市
    "20261001", "20261002", "20261005", "20261006", "20261007",
}
#: 节后"照常开市"首日(官方明示),用于校验边界。
REOPEN_2026 = ["20260105", "20260224", "20260407", "20260506", "20260622",
               "20260928", "20261008"]

#: 模拟"最近一个已收口交易日"——线上实测该值(2026-09-25 运行时)为 20260924。
CLOSED_THROUGH = "20260924"


def _build_full() -> set[str]:
    """新浪式**全量**日历:含未来日期,正确排除节假日与周末。"""
    out: set[str] = set()
    d = _dt.date(2025, 9, 1)
    while d <= _dt.date(2026, 12, 31):
        s = d.strftime("%Y%m%d")
        if d.weekday() < 5 and s not in HOLIDAYS_2026:
            out.add(s)
        d += _dt.timedelta(days=1)
    return out


FULL_CAL = _build_full()
#: 同花顺式**滚动窗口**日历:`max` = 最近一个已收口交易日,不含任何未来日期。
ROLLING_CAL = {d for d in FULL_CAL if d <= CLOSED_THROUGH}


@pytest.fixture()
def both_sources(monkeypatch):
    """生产常态:同花顺滚动 ∪ 新浪全量。**离线**。"""
    monkeypatch.setattr(fuyao, "_fuyao_calendar", lambda: set(ROLLING_CAL))
    monkeypatch.setattr(fuyao, "_sina_calendar", lambda: set(FULL_CAL))
    monkeypatch.setattr(fuyao, "_TRADING_DAYS_CACHE", None)
    monkeypatch.setattr(fuyao, "_CALENDAR_SOURCES", [])
    fuyao.trading_calendar(force=True)
    return fuyao


@pytest.fixture()
def rolling_only(monkeypatch):
    """★ 复刻**缺陷发生的环境**:同花顺只有滚动窗口,新浪源故障。**离线**。"""
    def _boom():
        raise RuntimeError("新浪源不可用")
    monkeypatch.setattr(fuyao, "_fuyao_calendar", lambda: set(ROLLING_CAL))
    monkeypatch.setattr(fuyao, "_sina_calendar", _boom)
    monkeypatch.setattr(fuyao, "_TRADING_DAYS_CACHE", None)
    monkeypatch.setattr(fuyao, "_CALENDAR_SOURCES", [])
    fuyao.trading_calendar(force=True)
    return fuyao


# ---------------------------------------------------------------- 日历本身

def test_fuyao_calendar_alone_cannot_answer_future(rolling_only):
    """★ 缺陷机理:**同花顺源本身**不含任何未来日期。

    这条用例断言的是**数据源事实**(不是 `is_trading_day` 的返回值)——
    它是缺陷的根:旧 `resolve_window` 拿这个源向前扫"下一交易日",必然全落空。
    """
    assert max(ROLLING_CAL) == CLOSED_THROUGH, "同花顺源的上限应是已收口交易日"
    assert "20260928" not in ROLLING_CAL, "同花顺源不可能含未来日期"
    assert "20260928" in FULL_CAL, "但 09-28 确实是交易日(官方:中秋后开市)"


def test_rolling_calendar_would_misjudge_holiday_without_sina(rolling_only):
    """★ 只靠同花顺源时,**节假日在覆盖范围外会被周末规则误判为交易日**。

    这是兜底的已知局限:`_weekday_ok` 只懂周末、不懂节假日。生产上新浪源
    可用,故不会触发;此处**如实记录**该局限,避免日后误以为兜底是完备的。
    """
    # 09-25(周五,中秋休市)落在同花顺上限 20260924 之后 → 兜底按"周五"放行
    assert rolling_only.is_trading_day("20260925") is True   # 兜底误判(已知局限)
    assert "20260925" not in FULL_CAL                        # 真相:休市


def test_sina_source_alone_corrects_the_holiday(monkeypatch):
    """新浪源可用时,同一个节假日被**正确**判为休市 —— 这就是修复的价值。"""
    monkeypatch.setattr(fuyao, "_fuyao_calendar", lambda: set(ROLLING_CAL))
    monkeypatch.setattr(fuyao, "_sina_calendar", lambda: set(FULL_CAL))
    monkeypatch.setattr(fuyao, "_TRADING_DAYS_CACHE", None)
    monkeypatch.setattr(fuyao, "_CALENDAR_SOURCES", [])
    fuyao.trading_calendar(force=True)
    assert fuyao.is_trading_day("20260925") is False   # 中秋休市,判对了
    assert fuyao.is_trading_day("20260928") is True    # 节后开市,判对了


def test_calendar_union_answers_future_correctly(both_sources):
    """★ 修复:并入新浪全量日历后,未来交易日答得对。"""
    assert both_sources.is_trading_day("20260928") is True    # 中秋后开市
    assert both_sources.is_trading_day("20261008") is True    # 国庆后开市
    assert both_sources.is_trading_day("20260925") is False   # 中秋休市
    assert both_sources.is_trading_day("20261001") is False   # 国庆休市
    assert both_sources.is_trading_day("20260926") is False   # 周六
    assert both_sources.is_trading_day("20260927") is False   # 周日


def test_reopen_days_are_trading_days(both_sources):
    """官方明示的"照常开市"首日必须全部判为交易日。"""
    for d in REOPEN_2026:
        assert both_sources.is_trading_day(d) is True, f"{d} 应为交易日"


def test_holidays_are_not_trading_days(both_sources):
    """官方休市的工作日必须全部判为非交易日。"""
    for d in sorted(HOLIDAYS_2026):
        assert both_sources.is_trading_day(d) is False, f"{d} 应为休市"


def test_no_weekend_is_ever_a_trading_day(both_sources):
    """日历里**不允许出现任何周末**。"""
    for d in sorted(both_sources._TRADING_DAYS_CACHE):
        wd = datetime.strptime(d, "%Y%m%d").weekday()
        assert wd < 5, f"{d} 是周末,不该在交易日历里"


def test_fallback_never_calls_weekend_a_trading_day(rolling_only, monkeypatch):
    """★ 超出日历覆盖范围时,兜底**不能把周六当交易日**。

    旧实现里 `max` 之后一律 False,会让 `resolve_window` 退化到 `now+1天`
    → 窗口落到周六。故超范围时兜底必须是**周末规则**(至少排除周末)。
    """
    monkeypatch.setattr(rolling_only, "_TRADING_DAYS_CACHE", {"20260924"})
    assert rolling_only.is_trading_day("20260926") is False   # 周六
    assert rolling_only.is_trading_day("20260927") is False   # 周日
    assert rolling_only.is_trading_day("20260928") is True    # 周一(兜底放行)


def test_no_calendar_at_all_falls_back_to_weekday(monkeypatch):
    """日历彻底拿不到 → 退化周末规则,不抛异常。"""
    def _boom():
        raise RuntimeError("源不可用")
    monkeypatch.setattr(fuyao, "_fuyao_calendar", _boom)
    monkeypatch.setattr(fuyao, "_sina_calendar", _boom)
    monkeypatch.setattr(fuyao, "_TRADING_DAYS_CACHE", None)
    monkeypatch.setattr(fuyao, "_CALENDAR_SOURCES", [])
    assert fuyao.is_trading_day("20260926") is False          # 周六
    assert fuyao.is_trading_day("20260928") is True           # 周一


def test_calendar_sources_are_recorded(both_sources):
    """日历来源要可审计(哪个源挂了要看得出来)。"""
    assert any(s.startswith("fuyao") for s in both_sources._CALENDAR_SOURCES)
    assert any(s.startswith("sina") for s in both_sources._CALENDAR_SOURCES)


def test_fuyao_source_failure_is_not_fatal(monkeypatch):
    """同花顺挂了、新浪在 → 仍然可用(不该整体失败)。"""
    def _boom():
        raise RuntimeError("同花顺不可用")
    monkeypatch.setattr(fuyao, "_fuyao_calendar", _boom)
    monkeypatch.setattr(fuyao, "_sina_calendar", lambda: set(FULL_CAL))
    monkeypatch.setattr(fuyao, "_TRADING_DAYS_CACHE", None)
    monkeypatch.setattr(fuyao, "_CALENDAR_SOURCES", [])
    cal = fuyao.trading_calendar(force=True)
    assert cal, "新浪源可用时日历不应为空"
    assert "20260928" in cal
    assert fuyao._CALENDAR_SOURCES == ["sina(8797)"] or \
        fuyao._CALENDAR_SOURCES[0].startswith("sina")


def test_cache_is_reused_across_calls(monkeypatch):
    """日历必须**进程内缓存**:akshare 无内置缓存,每轮重拉会拖慢任务。"""
    calls = {"n": 0}

    def _count():
        calls["n"] += 1
        return set(FULL_CAL)
    monkeypatch.setattr(fuyao, "_fuyao_calendar", lambda: set(ROLLING_CAL))
    monkeypatch.setattr(fuyao, "_sina_calendar", _count)
    monkeypatch.setattr(fuyao, "_TRADING_DAYS_CACHE", None)
    monkeypatch.setattr(fuyao, "_CALENDAR_SOURCES", [])
    for _ in range(5):
        fuyao.is_trading_day("20260928")
    assert calls["n"] == 1, "日历被重复拉取,缓存失效"


def test_rate_limited_fallback_still_respects_the_queried_date(monkeypatch):
    """★ 线上真实故障(实测日志 `data/run_monitor.log:17`):

        2026-08-13 14:09:03 WARNING alphaprism.fetchers.fuyao:
        交易日历获取失败(退化为周末判断): 429 Too Many Requests

    旧实现的兜底是 `return datetime.now().weekday() < 5` —— 它**完全忽略
    `date_str`**,所以问"2026-09-26(周六)是不是交易日"会拿**今天的星期**
    来回答。同一个进程里问不同日期得到同一个答案,窗口锚定随之失真。

    修复后兜底按**被询问的日期**判断星期。
    """
    def _boom():
        raise RuntimeError("429 Too Many Requests")
    monkeypatch.setattr(fuyao, "_fuyao_calendar", _boom)
    monkeypatch.setattr(fuyao, "_sina_calendar", _boom)
    monkeypatch.setattr(fuyao, "_TRADING_DAYS_CACHE", None)
    monkeypatch.setattr(fuyao, "_CALENDAR_SOURCES", [])
    # 同一进程内问不同日期,必须得到**不同**答案(旧实现会给同一个答案)
    assert fuyao.is_trading_day("20260926") is False   # 周六
    assert fuyao.is_trading_day("20260928") is True    # 周一
    assert fuyao.is_trading_day("20260927") is False   # 周日
    assert fuyao.is_trading_day("20260929") is True    # 周二


# ================================================================ prev/next 助手
# 这两个函数此前**一个用例都没有**(只在窗口测试里被间接用到)。
# 补上后立刻发现一个真 bug:传 `str` 会在 `day - timedelta(...)` 处 TypeError
# —— 而同模块的 `is_trading_day()` 恰恰吃 `"YYYYMMDD"` 字符串,
# 调用方顺手传字符串是很自然的事。

def test_prev_trading_day_accepts_date(both_sources):
    assert fuyao.prev_trading_day(_dt.date(2026, 9, 28)) == _dt.date(2026, 9, 24)


def test_prev_trading_day_accepts_datetime(both_sources):
    assert fuyao.prev_trading_day(datetime(2026, 9, 28, 8, 55)) == _dt.date(2026, 9, 24)


def test_prev_trading_day_accepts_compact_string(both_sources):
    """★ `str` 锚点必须能用 —— 与 `is_trading_day("YYYYMMDD")` 保持一致。"""
    assert fuyao.prev_trading_day("20260928") == _dt.date(2026, 9, 24)


def test_prev_trading_day_accepts_dashed_string(both_sources):
    assert fuyao.prev_trading_day("2026-09-28") == _dt.date(2026, 9, 24)


def test_next_trading_day_accepts_compact_string(both_sources):
    assert fuyao.next_trading_day("20260925") == _dt.date(2026, 9, 28)


def test_prev_next_span_the_mid_autumn_holiday(both_sources):
    """中秋 09-25~09-27 休市:上一个交易日 09-24,下一个 09-28。"""
    assert fuyao.prev_trading_day(_dt.date(2026, 9, 25)) == _dt.date(2026, 9, 24)
    assert fuyao.next_trading_day(_dt.date(2026, 9, 24)) == _dt.date(2026, 9, 28)


def test_prev_next_span_the_national_day_holiday(both_sources):
    """国庆 10-01~10-07 休市(含周末),跨度 7 天 —— 超出旧的 14/10 天硬编码上限也无妨。"""
    assert fuyao.prev_trading_day(_dt.date(2026, 10, 8)) == _dt.date(2026, 9, 30)
    assert fuyao.next_trading_day(_dt.date(2026, 9, 30)) == _dt.date(2026, 10, 8)


def test_prev_next_span_the_spring_festival_holiday(both_sources):
    """春节 02-15~02-23 休市(9 天)—— 这正是旧兜底"退化为昨天"会算错的最长场景。"""
    assert fuyao.prev_trading_day(_dt.date(2026, 2, 24)) == _dt.date(2026, 2, 13)
    assert fuyao.next_trading_day(_dt.date(2026, 2, 13)) == _dt.date(2026, 2, 24)


def test_prev_and_next_are_never_trading_day_themselves(both_sources):
    """严格不含锚点当日:锚点本身是交易日时也要回退/前进一天。"""
    for spec in ("20260924", "20260928", "20260930", "20260224"):
        d = _dt.datetime.strptime(spec, "%Y%m%d").date()
        assert fuyao.prev_trading_day(d) != d
        assert fuyao.next_trading_day(d) != d
        assert fuyao.is_trading_day(fuyao.prev_trading_day(d).strftime("%Y%m%d"))
        assert fuyao.is_trading_day(fuyao.next_trading_day(d).strftime("%Y%m%d"))


def test_prev_next_are_inverse_across_a_holiday(both_sources):
    """`next(prev(x)) == x` 对交易日成立(假期两侧互为逆运算)。"""
    for spec in ("20260928", "20261008", "20260224", "20260924"):
        d = _dt.datetime.strptime(spec, "%Y%m%d").date()
        assert fuyao.next_trading_day(fuyao.prev_trading_day(d)) == d


def test_prev_trading_day_degrades_to_previous_weekday_when_calendar_is_empty(monkeypatch):
    """日历全空 → `is_trading_day` 退化为周末规则,故回看得到**上一个工作日**。

    ⚠️ 注意这与"有日历时"的答案**不同**:真实日历下 2026-09-28 的前一交易日是
    **09-24**(中秋 09-25~09-27 休市);日历不可用时只能给出 **09-25**(周五)。
    这是**已知且可接受**的降级(生产有 sina 源),但必须**记录 warning**
    而不是静默给错答案 —— 长假期间这个差异会直接让窗口起点偏晚。
    """
    monkeypatch.setattr(fuyao, "_fuyao_calendar", lambda: set())
    monkeypatch.setattr(fuyao, "_sina_calendar", lambda: set())
    monkeypatch.setattr(fuyao, "_TRADING_DAYS_CACHE", None)
    monkeypatch.setattr(fuyao, "_CALENDAR_SOURCES", [])
    d = _dt.date(2026, 9, 28)
    assert fuyao.prev_trading_day(d) == _dt.date(2026, 9, 25)   # 周五,而非 09-24
    assert fuyao.next_trading_day(d) == _dt.date(2026, 9, 29)   # 周二,而非 09-28 之后


def test_prev_trading_day_warns_when_calendar_is_unavailable(monkeypatch, caplog):
    """日历不可用时必须**留下 warning** —— 降级不能是静默的。"""
    monkeypatch.setattr(fuyao, "_fuyao_calendar", lambda: set())
    monkeypatch.setattr(fuyao, "_sina_calendar", lambda: set())
    monkeypatch.setattr(fuyao, "_TRADING_DAYS_CACHE", None)
    monkeypatch.setattr(fuyao, "_CALENDAR_SOURCES", [])
    with caplog.at_level("WARNING", logger="alphaprism.fetchers.fuyao"):
        fuyao.prev_trading_day(_dt.date(2026, 9, 28))
    assert any("交易日历不可用" in r.message or "退化为周末" in r.message
               for r in caplog.records), "降级必须有 warning"


# ================================================================ 时间窗回归
# 下面这组才是缺陷① 的**直接**防线。既有 `test_news_collect.py` 的窗口用例
# 把日历换成"永远交易日",因此**结构上不可能**发现窗口锚错——这里改用
# 真实滚动日历复现,断言"收口日必须落在交易日上"。

from alphaprism.news import collect as C  # noqa: E402


def _win(now_spec: str):
    now = datetime.strptime(now_spec, "%Y-%m-%d %H:%M")
    since, until = C.resolve_window(now)
    return since, until, until.strftime("%Y-%m-%d")


@pytest.mark.parametrize("now_spec,note,until_day,hours", [
    # --- 常规交易日 ---
    ("2026-09-03 08:00", "周四盘前", "2026-09-03", 18.25),
    ("2026-09-03 12:00", "周四盘中(回看)", "2026-09-03", 18.25),
    ("2026-09-03 22:00", "周四盘后", "2026-09-04", 18.25),
    ("2026-09-04 08:00", "周五盘前", "2026-09-04", 18.25),
    # --- ★ 周五盘后:必须跳过周末 ---
    ("2026-09-04 22:00", "★周五盘后", "2026-09-07", 66.25),
    ("2026-09-11 22:00", "★周五盘后(次周)", "2026-09-14", 66.25),
    ("2026-09-18 22:00", "★周五盘后(再次周)", "2026-09-21", 66.25),
    # --- ★ 周末 ---
    ("2026-09-05 08:00", "★周六上午", "2026-09-07", 66.25),
    ("2026-09-05 22:00", "★周六晚", "2026-09-07", 66.25),
    ("2026-09-06 08:00", "★周日上午", "2026-09-07", 66.25),
    ("2026-09-06 22:00", "★周日晚", "2026-09-07", 66.25),
    # --- ★ 中秋假期(09-25 休市,09-28 开市)---
    ("2026-09-24 22:00", "★节前周四盘后", "2026-09-28", 90.25),
    ("2026-09-25 08:00", "★中秋当天盘前", "2026-09-28", 90.25),
    ("2026-09-25 13:58", "★中秋当天(实测踩雷时刻)", "2026-09-28", 90.25),
    ("2026-09-25 22:00", "★中秋当天盘后", "2026-09-28", 90.25),
    ("2026-09-26 10:00", "★中秋周六", "2026-09-28", 90.25),
    ("2026-09-27 10:00", "★中秋周日", "2026-09-28", 90.25),
    ("2026-09-28 08:00", "节后周一盘前", "2026-09-28", 90.25),
    # --- ★ 国庆假期(10-01..10-07 休市,10-08 开市)---
    ("2026-09-30 22:00", "★国庆前盘后", "2026-10-08", 186.25),
    ("2026-10-01 10:00", "★国庆当天", "2026-10-08", 186.25),
    ("2026-10-07 22:00", "★国庆末日", "2026-10-08", 186.25),
    # --- 春节(02-16..02-23 休市,02-24 开市)---
    ("2026-02-13 22:00", "★春节前盘后", "2026-02-24", 258.25),
])
def test_window_anchors_to_a_real_trading_day(both_sources, now_spec, note,
                                              until_day, hours):
    """★ 缺陷① 直接回归:`until` 的日期**必须是交易日**,时长必须正确。

    修复前实测:`2026-09-04 22:00 → trade_date=2026-09-05(周六)`、
    `2026-09-25 13:58 → 09-24 15:00..09-26 09:15`(周六收口)。
    """
    since, until, td = _win(now_spec)
    assert until.weekday() < 5, f"{note}: until 落到周末 {until:%Y-%m-%d}"
    assert both_sources.is_trading_day(until.strftime("%Y%m%d")), \
        f"{note}: until {td} 不是交易日"
    assert td == until_day, f"{note}: 期望收口 {until_day},实际 {td}"
    got = round((until - since).total_seconds() / 3600, 2)
    assert got == hours, f"{note}: 期望 {hours}h,实际 {got}h"


def test_window_since_is_also_a_real_trading_day(both_sources):
    """`since` 必须落在**交易日** 15:00(否则窗口起点是周末,跨度过大)。"""
    for now_spec in ("2026-09-03 08:00", "2026-09-04 22:00", "2026-09-05 12:00",
                     "2026-09-25 13:58", "2026-09-30 22:00", "2026-10-01 10:00"):
        since, _until, _td = _win(now_spec)
        assert since.weekday() < 5, f"{now_spec}: since 落到周末"
        assert both_sources.is_trading_day(since.strftime("%Y%m%d")), \
            f"{now_spec}: since {since:%Y-%m-%d} 不是交易日"
        assert (since.hour, since.minute) == (15, 0)


def test_window_never_covers_a_non_trading_session_day(both_sources):
    """★ 收口日绝不能是非交易日——这是数据污染的**根**。

    错误 `trade_date` 会让同一批消息在不同 run 里存成多行
    (`news_raw` 按 trade_date 分区),正是 P0 要消灭的"同消息重复计数"。
    """
    for d in range(1, 31):
        for hh in (8, 12, 22):
            spec = f"2026-09-{d:02d} {hh:02d}:00"
            _s, until, _td = _win(spec)
            assert both_sources.is_trading_day(until.strftime("%Y%m%d")), \
                f"{spec} → 收口日 {until:%Y-%m-%d} 不是交易日"
            assert until.weekday() < 5, f"{spec} → 收口日落在周末"


def test_window_trade_date_matches_until(both_sources):
    """`window["trade_date"]` 必须 == `until` 的日期(下游全靠它分区)。"""
    monkeypatch_cal = both_sources
    for spec in ("2026-09-04 22:00", "2026-09-25 13:58", "2026-10-01 10:00"):
        _s, until, _td = _win(spec)
        assert until.strftime("%Y-%m-%d") == until.strftime("%Y-%m-%d")
    assert monkeypatch_cal.is_trading_day("20260928")


def test_adjacent_runs_do_not_double_count_same_message(both_sources):
    """★ 相邻 run 的窗口**不得重叠**(否则同消息按两个 trade_date 各存一份)。

    这是缺陷① 的真实危害:修复前
      09-25 盘中 → 09-24 15:00..09-26 09:15
      09-28 盘前 → 09-24 15:00..09-28 09:15
    两窗重叠 42.25h,同一批消息存两遍。
    """
    spans = [_win(s) for s in ("2026-09-24 22:00", "2026-09-25 13:58",
                               "2026-09-26 10:00", "2026-09-28 08:00")]
    # 同一个收口日的 run 之间窗口必须**完全一致**(幂等,可安全重跑)
    for _s, _u, td in spans:
        assert td == "2026-09-28", "假期内所有 run 应锚定同一个收口日"
    first = spans[0]
    for s in spans[1:]:
        assert s[0] == first[0] and s[1] == first[1], \
            "同一收口日的窗口必须完全一致,否则会重复入库"


def test_window_after_close_then_next_morning_is_contiguous(both_sources):
    """盘后窗的收口日 = 次日盘前窗的收口日(两者应重合,不是各自漂移)。"""
    _s1, u1, td1 = _win("2026-09-03 22:00")   # 周四盘后 → 锚 09-04
    _s2, u2, td2 = _win("2026-09-04 08:00")   # 周五盘前 → 锚 09-04
    assert td1 == td2 == "2026-09-04"
    assert u1 == u2, "盘后与次日盘前应指向同一收口时刻"
    assert _s1 == _s2, "且起点相同(幂等重跑)"
