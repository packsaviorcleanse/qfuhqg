# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""同花顺金融数据 API 直连(fuyao.aicubes.cn,REST)。

背景(2026-08-12):东财 push2* 被 WAF 拦、baostock ETF 仅近 7 个月,行业/板块数据缺口
用同花顺补。当前只用于「板块成交占比」(量价规则表留待项):
- 行业指数快照取成交额(thscode 形如 881109.TI,2026-08-12 从 ths-index-list 核实)
- 全市场成交额 = 上证综指(000001.SH)+ 深证综指(399106.SZ),不含北交所

鉴权:X-api-key 头;key 在 config/settings.local.yaml fuyao.api_key(已 gitignore)。
信封:{code, message, request_id, data:{item}};错误码 2001=未认证 / 2003=权限不足 / 4001=限频。
"""
from __future__ import annotations

import logging
from datetime import datetime

import requests

from ..config import Config
from ..net import apply_network_policy

logger = logging.getLogger(__name__)

BASE = "https://fuyao.aicubes.cn"
MARKET_INDEXES = ["000001.SH", "399106.SZ"] # 上证综指 + 深证综指 = 全市场成交额
MARKET_BENCH = "000300.SH" # 估值基准:沪深300 成分股中位数
SECTOR_COLUMNS = ["symbol", "trade_date", "sector", "sector_amount", "market_amount",
                  "ratio_pct", "level"]
VALUATION_COLUMNS = ["trade_date", "symbol", "sector", "n_stocks", "n_pe", "n_pb",
                     "med_pe_ttm", "med_pb_mrq", "mkt_med_pe", "mkt_med_pb", "rel_pb", "reading"]
CATALYST_ANOMALY_COLUMNS = ["trade_date", "thscode", "stock_name", "tag_name",
                            "keywords", "analysis", "symbol"]
CATALYST_HOT_COLUMNS = ["trade_date", "thscode", "name", "rank", "heat", "rank_change", "symbol"]

CROWD_WARN_PCT = 15.0 # 板块成交占比 ≥15% 警戒
CROWD_DANGER_PCT = 20.0 # ≥20% 强警示(书中"强制退出";系统不自动交易,故为强提示)

VALUATION_BATCH = 100 # 估值快照单次最多 100 个 token(服务端上限)
CHEAP_RATIO = 0.85 # 板块PB/市场PB < 0.85 → 相对便宜
RICH_RATIO = 1.2 # > 1.2 → 相对偏贵


class FuyaoError(RuntimeError):
    pass


_SESSION: requests.Session | None = None
_KEY_CACHE: str | None = None


def _api_key() -> str:
    """缓存 API key:每次 `_get` 都构造 Config() 读盘,90 次请求累计 0.5s。"""
    global _KEY_CACHE
    if _KEY_CACHE is None:
        _KEY_CACHE = str(Config().get("fuyao", "api_key", default="") or "").strip()
    return _KEY_CACHE


def reset_session() -> None:
    """清掉缓存的 Session/key(设置面板改 key 后调用,使新 key 立即生效)。"""
    global _SESSION, _KEY_CACHE
    _SESSION, _KEY_CACHE = None, None


def _session() -> requests.Session:
    """进程内复用连接池的 Session。

    2026-09 实测:改用 Session 后 90 个成分股请求从 4.2s → 0.7s(6×)。
    此前每次 `requests.get` 都新建 TCP+TLS,而盘前要拉 90 个板块成分股,
    握手开销成了主要成本。Session 非线程安全但连接池是,故并发调用安全
    (实测并发 20 无异常)。
    """
    global _SESSION
    if _SESSION is None:
        s = requests.Session()
        s.headers.update({"User-Agent": "Mozilla/5.0"})
        _SESSION = s
    return _SESSION


def _get(url: str, params: dict) -> dict:
    apply_network_policy(True) # 强制直连(本机有指向死代理的环境变量)
    key = _api_key()
    if not key:
        raise FuyaoError("缺少同花顺 API Key(在 设置-模型-数据源密钥 中配置)")
    resp = _session().get(url, params=params,
                          headers={"X-api-key": key}, timeout=15)
    resp.raise_for_status()
    js = resp.json()
    if js.get("code") != 0:
        raise FuyaoError(f"{js.get('code')}: {js.get('message')}")
    return js


def _index_tx_symbol(thscode: str) -> str:
    """同花顺指数码 → 腾讯符号:000001.SH → sh000001;399001.SZ → sz399001。"""
    num, _, mkt = thscode.partition(".")
    return ("sh" if mkt.upper() == "SH" else "sz") + num


def _tencent_index_snapshot(thscodes: list[str]) -> dict[str, dict]:
    """腾讯 qt.gtimg.cn 指数实时快照(免 key)→ 与同花顺同形状 {thscode:{last_price,...}}。"""
    from .etf_kline import HEADERS

    out: dict[str, dict] = {}
    for code in thscodes:
        try:
            resp = requests.get(f"https://qt.gtimg.cn/q={_index_tx_symbol(code)}",
                                headers=HEADERS, timeout=10)
            resp.encoding = "gbk"
            line = resp.text.strip().split(";")[0]
            if "=" not in line:
                continue
            f = line.split("=")[1].strip('"').split("~")
            if len(f) < 33:
                continue

            def _fl(i):
                try:
                    return float(f[i]) if f[i] not in ("", "-") else None
                except (ValueError, TypeError):
                    return None

            price, prev = _fl(3), _fl(4)
            if price is None or prev is None or prev <= 0:
                continue
            # 指数 qt 字段 31 是"涨跌额"(与 ETF 布局不同),故百分比一律由 现价/昨收 现算
            chg = round((price / prev - 1) * 100, 3)
            out[code] = {"thscode": code, "last_price": price,
                         "price_change_ratio_pct": round(chg, 3), "pre_close": prev,
                         "source": "tencent"}
        except Exception as exc: # noqa: BLE001 单只指数失败不影响其余
            logger.warning("[%s] 腾讯指数快照失败: %s", code, exc)
    return out


def fetch_index_snapshot(thscodes: list[str]) -> dict[str, dict]:
    """批量取指数行情快照,返回 {thscode: {turnover, last_price, ...}}。
    同花顺失败(缺 key / 网络 / 鉴权)一律降级腾讯 qt(免 key),绝不让指数条整块空掉。
    """
    if not thscodes:
        return {}
    try:
        js = _get(f"{BASE}/api/a-share-index/prices/snapshot", {"thscodes": ",".join(thscodes)})
        return {it["thscode"]: it for it in (js.get("data") or {}).get("item", [])}
    except FuyaoError as exc:
        logger.warning("同花顺指数快照失败(%s),降级腾讯", exc)
    except requests.RequestException as exc:
        logger.warning("同花顺指数快照网络错误(%s),降级腾讯", exc)
    return _tencent_index_snapshot(thscodes)


_TRADING_DAYS_CACHE: set[str] | None = None
#: 审计:日历由哪些源拼成(形如 ["fuyao(242)", "sina(8797)"])。
_CALENDAR_SOURCES: list[str] = []


def _weekday_ok(date_str: str) -> bool:
    """周末规则兜底(**不含节假日**)——仅在两源日历全不可用时使用。"""
    try:
        return datetime.strptime(date_str, "%Y%m%d").weekday() < 5
    except ValueError:
        return False


def _fuyao_calendar() -> set[str]:
    """同花顺交易日历。

    ⚠️ 这是**滚动窗口**:`max` = 最近一个**已收口**交易日(实测 2026-09-25 时
    为 20260924,共 242 天)。它对 `max` 之后的任何日期都答"不是交易日"——
    因此**不能**用来回答"下一交易日"。见 `_sina_calendar`。
    """
    js = _get(f"{BASE}/api/a-share/calendar/trading-days", {})
    return {it["date"] for it in (js.get("data") or {}).get("item", [])}


def _sina_calendar() -> set[str]:
    """新浪全量交易日历(1990 → 当年年末),**含未来日期**。

    存在的唯一理由:补同花顺滚动窗口答不了"未来"的缺口。实测(2026-09-25)
    两源在重叠区间 242 天**完全一致**;新浪侧含 2026-09-28(中秋后开市)、
    不含 09-25/09-26 与 10-01..10-07,与交易所公告逐条吻合。
    """
    apply_network_policy(True)
    import akshare as ak # 延迟导入:akshare 冷导入约 0.7s

    df = ak.tool_trade_date_hist_sina()
    return {str(d).replace("-", "") for d in df["trade_date"]}


def trading_calendar(force: bool = False) -> set[str]:
    """合并交易日历(进程内缓存;`force=True` 重新拉取)。

    同花顺是权威源但**只有过去**,新浪补未来。任一源失败都不致命——
    能拿到哪部分就用哪部分,来源记进 `_CALENDAR_SOURCES` 供审计。
    """
    global _TRADING_DAYS_CACHE, _CALENDAR_SOURCES
    if _TRADING_DAYS_CACHE is not None and not force:
        return _TRADING_DAYS_CACHE
    cal: set[str] = set()
    sources: list[str] = []
    for name, loader in (("fuyao", _fuyao_calendar), ("sina", _sina_calendar)):
        try:
            got = loader()
        except Exception as exc: # noqa: BLE001
            logger.warning("交易日历源 %s 不可用: %s", name, exc)
            continue
        if got:
            cal |= got
            sources.append(f"{name}({len(got)})")
    _TRADING_DAYS_CACHE = cal or None
    _CALENDAR_SOURCES = sources
    if cal:
        logger.info("交易日历就绪:%s,覆盖 %s..%s",
                    "+".join(sources), min(cal), max(cal))
    return _TRADING_DAYS_CACHE or set()


def is_trading_day(date_str: str | None = None) -> bool:
    """指定日(yyyyMMdd,默认今天)是否 A股交易日。

    ⚠️ **必须能回答未来日期**。`news.collect.resolve_window` 盘后要锚定
    "下一交易日";若本函数对未来恒 False,前向扫描必然失败并退化为
    `now + 1 天` → **窗口落到周六**(实测 2026-09-04 22:00 得到
    `trade_date=2026-09-05` 周六,每个周五盘后与整个周末都会中招)。
    故日历 = 同花顺(过去,权威)∪ 新浪(含未来)。

    超出日历覆盖范围时退化为**周末规则**:至少不会把周六当交易日。
    这比原先"未覆盖一律 False"更安全(后者会让窗口滑到周末)。
    """
    global _TRADING_DAYS_CACHE
    target = date_str or datetime.now().strftime("%Y%m%d")
    if _TRADING_DAYS_CACHE is None:
        trading_calendar()
    cal = _TRADING_DAYS_CACHE
    if not cal:
        logger.warning("交易日历不可用,退化为周末判断")
        return _weekday_ok(target)
    if target in cal:
        return True
    if target <= max(cal):
        return False # 已覆盖区间内是权威的(含节假日)
    return _weekday_ok(target) # 超出覆盖范围 → 周末规则兜底


#: 回看/前瞻的最大天数。春节最长休市约 9 个自然日,取 31 天留足余量。
_MAX_SCAN_DAYS = 31


def _as_date(anchor) -> "date":
    """把 `None` / `str` / `date` / `datetime` 统一成 `date`。

    ⚠️ 必须接受 `str`:同模块的 `is_trading_day()` 就吃 `"YYYYMMDD"` 字符串,
    调用方很容易顺手把同样的字符串传给 `prev/next_trading_day`
    —— 不统一就会在 `day - timedelta(...)` 处抛 `TypeError`。
    """
    from datetime import date as _date, datetime as _dt

    if anchor is None:
        return _dt.now().date()
    if isinstance(anchor, _dt):
        return anchor.date()
    if isinstance(anchor, _date):
        return anchor
    s = str(anchor).strip().replace("-", "").replace("/", "")
    return _dt.strptime(s[:8], "%Y%m%d").date()


def prev_trading_day(anchor: "date | datetime | str | None" = None) -> "date":
    """`anchor` **之前**(不含当日)最近一个交易日。

    统一入口:此前 `news/collect.py` 与 `fetchers/news.py` 各写了一份
    回看循环(天数上限 14 / 10 不同),且都带一个"退化为昨天"的兜底——
    长假(春节 9 天)时兜底会把窗口起点算错。这里集中实现一次。
    """
    from datetime import timedelta as _td

    day = _as_date(anchor)
    for back in range(1, _MAX_SCAN_DAYS):
        d = day - _td(days=back)
        if is_trading_day(d.strftime("%Y%m%d")):
            return d
    logger.warning("回看 %d 天未找到交易日,退化为前一天", _MAX_SCAN_DAYS)
    return day - _td(days=1)


def next_trading_day(anchor: "date | datetime | str | None" = None) -> "date":
    """`anchor` **之后**(不含当日)最近一个交易日。

    ⚠️ 依赖日历能回答**未来**日期 —— 故 `trading_calendar()` 必须并入
    新浪全量日历。只靠同花顺滚动窗口时,本函数会一路扫到上限并退化为
    "跳过周末",长假时给出错误结果(见 `news/collect.resolve_window` 注释)。
    """
    from datetime import timedelta as _td

    day = _as_date(anchor)
    for fwd in range(1, _MAX_SCAN_DAYS):
        d = day + _td(days=fwd)
        if is_trading_day(d.strftime("%Y%m%d")):
            return d
    logger.warning("前瞻 %d 天未找到交易日,退化为跳过周末", _MAX_SCAN_DAYS)
    d = day + _td(days=1)
    while d.weekday() >= 5:
        d += _td(days=1)
    return d


def etf_thscode(symbol: str) -> str:
    """ETF 代码 → 同花顺 thscode(5 开头沪市,其余深市)。"""
    return f"{symbol}.SH" if symbol.startswith("5") else f"{symbol}.SZ"


def fetch_fund_snapshot(symbol: str) -> dict | None:
    """场内 ETF 实时快照:优先同花顺,失败自动降级腾讯 qt(字段形状保持一致)。

    同花顺 /api/fund/market/snapshot 对部分 ETF 返回 "3004: This fund does not
    support market data"(2026-08-25 实测池内多只均如此);腾讯 qt.gtimg.cn 实测
    ETF 全字段可用(价格/量/额/换手/量比)。统一输出前端消费的字段形状:
    {last_price, price_change_ratio_pct, volume(股), turnover(元), turnover_ratio_pct, ...}。
    """
    try:
        js = _get(f"{BASE}/api/fund/market/snapshot", {"thscode": etf_thscode(symbol)})
        items = (js.get("data") or {}).get("item", [])
        snap = items[0] if items else None
        if snap:
            return snap
        logger.warning("[%s] 同花顺快照无数据,降级腾讯", symbol)
    except FuyaoError as exc:
        # 同花顺任何失败(缺 key / 3004 / 2003 / 4001 / 鉴权等)一律降级腾讯 qt(免 key),
        # 绝不让单只标的的取数失败拖垮整个自选池渲染。
        logger.warning("[%s] 同花顺快照失败(%s),降级腾讯", symbol, exc)
    except requests.RequestException as exc:
        logger.warning("[%s] 同花顺快照网络错误(%s),降级腾讯", symbol, exc)
    return _tencent_fund_snapshot(symbol)


def _tencent_fund_snapshot(symbol: str) -> dict | None:
    """腾讯 qt.gtimg.cn 场内 ETF 快照 → 统一字段形状(字段布局 2026-08-25 实测)。

    88 字段关键位:3 现价 / 4 昨收 / 6 总量(手) / 31 涨跌幅% / 32 涨跌额 /
    33 最高 / 34 最低 / 36 成交量(手) / 37 成交额(万元) / 38 换手率% / 49 量比。
    返回 None 表示腾讯侧也拿不到(彻底失败,上层按无数据处理)。
    """
    from .etf_kline import _tx_symbol, HEADERS

    tsym = _tx_symbol(symbol)
    try:
        resp = requests.get(f"https://qt.gtimg.cn/q={tsym}", headers=HEADERS, timeout=10)
        resp.encoding = "gbk"
        line = resp.text.strip().split(";")[0]
        if "=" not in line:
            return None
        f = line.split("=")[1].strip('"').split("~")
        if len(f) < 50:
            return None

        def _fl(i):
            try:
                return float(f[i]) if f[i] not in ("", "-") else None
            except (ValueError, TypeError):
                return None

        price = _fl(3)
        prev = _fl(4)
        vol_hands = _fl(36)
        amount_wan = _fl(37)
        chg = _fl(31)
        if price is None or prev is None or prev <= 0:
            return None
        chg = chg if chg is not None else round((price / prev - 1) * 100, 3)
        return {
            "thscode": etf_thscode(symbol),
            "symbol": symbol,
            "last_price": price,
            "price_change_ratio_pct": round(chg, 3),
            "open_price": _fl(5),
            "high_price": _fl(33),
            "low_price": _fl(34),
            "pre_close": prev,
            "volume": round(vol_hands * 100, 0) if vol_hands is not None else None, # 手→股(与 fuyao 一致)
            "turnover": round(amount_wan * 10000, 0) if amount_wan is not None else None, # 万元→元
            "turnover_ratio_pct": _fl(38), # 换手率%
            "vol_ratio": _fl(49), # 量比(腾讯直接给,优于换手近似)
            "source": "tencent",
        }
    except Exception as exc: # noqa: BLE001
        logger.warning("[%s] 腾讯 ETF 快照失败: %s", symbol, exc)
        return None


def _legacy_identity(cfg) -> dict[str, dict]:
    """无 DB 时的降级身份:只用 `fuyao.sector_exceptions`(自动解析需 instrument_profile)。

    仅为保持这些函数在「未建库/纯 fetcher 单测」下仍可调用;正常路径应传 identity
    (由 `instrument.load_identity` 从 `instrument_profile` 读出)。
    """
    exc = cfg.get("fuyao", "sector_exceptions", default={}) or {}
    out: dict[str, dict] = {}
    for sym, e in exc.items():
        sec = [str(c).strip().upper() for c in ((e or {}).get("sectors")
                                                or (e or {}).get("thscodes") or [])]
        if sec:
            out[str(sym)] = {"name": str((e or {}).get("name") or ""), "sectors": sec}
    return out


def sector_crowding(cfg, identity: dict[str, dict] | None = None,
                    names: dict[str, str] | None = None) -> list[dict]:
    """每只 ETF 的板块成交占比(板块成交额 / 全市场成交额 ×100)。

    板块身份来自 `instrument_profile`(由 identity 传入);`sector` 列写**行业名**
    仅为报告可读,匹配一律用代码。未解析出身份的标的跳过。
    两次快照调用:一次取全部板块指数、一次取市场指数。
    """
    ident = identity if identity is not None else _legacy_identity(cfg)
    if not ident:
        return []
    names = names or {}
    all_idx = sorted({t for e in ident.values() for t in e.get("sectors", []) if t})
    snaps = fetch_index_snapshot(all_idx) if all_idx else {}
    market = fetch_index_snapshot(MARKET_INDEXES)
    market_amount = sum((market.get(t) or {}).get("turnover") or 0 for t in MARKET_INDEXES)

    out = []
    for item in cfg.watchlist:
        sym = str(item["symbol"])
        entry = ident.get(sym)
        if not entry:
            continue
        idxs = [t for t in entry.get("sectors", []) if t]
        if not idxs:
            continue
        sector_amount = sum((snaps.get(t) or {}).get("turnover") or 0 for t in idxs)
        ratio = sector_amount / market_amount * 100 if market_amount else None
        level = "正常"
        if ratio is not None and ratio >= CROWD_DANGER_PCT:
            level = "强警示"
        elif ratio is not None and ratio >= CROWD_WARN_PCT:
            level = "警戒"
        out.append({
            "symbol": sym,
            "name": str(item.get("name", "")),
            "sector": "、".join(names.get(t, t) for t in idxs),
            "sector_amount": sector_amount,
            "market_amount": market_amount,
            "ratio_pct": round(ratio, 2) if ratio is not None else None,
            "level": level,
        })
    return out


# --------------------------------------------------------------------------- 估值(板块估值体检)

def fetch_constituents(thscode: str) -> list[dict]:
    """同花顺指数成分股(thscode → [{thscode, ticker, name}])。"""
    js = _get(f"{BASE}/api/a-share-index/constituents/ths-stock-list", {"thscode": thscode})
    return list((js.get("data") or {}).get("item", []))


def fetch_valuations(thscodes: list[str]) -> dict[str, dict]:
    """批量取 A 股估值快照,返回 {thscode: {pe_ttm, pe_mrq, pb_mrq, ps_ttm, pcf_ttm}}。

    单次最多 100 个,超出分批;上游无该股数据时该股不返回。
    """
    out: dict[str, dict] = {}
    codes = [c.strip().upper() for c in thscodes if c.strip()]
    for i in range(0, len(codes), VALUATION_BATCH):
        chunk = codes[i:i + VALUATION_BATCH]
        js = _get(f"{BASE}/api/a-share/valuations/snapshot", {"thscodes": ",".join(chunk)})
        for it in (js.get("data") or {}).get("item", []):
            out[it["thscode"]] = it
    return out


def _median_pos(values: list[float | None]) -> tuple[float | None, int]:
    """正数集合的中位数 + 有效数(排除 None 与 <=0)。"""
    vals = sorted(v for v in values if v is not None and v > 0)
    if not vals:
        return None, 0
    n = len(vals)
    mid = n // 2
    return (float(vals[mid]) if n % 2 else float((vals[mid - 1] + vals[mid]) / 2)), n


def sector_valuation(cfg, identity: dict[str, dict] | None = None,
                     names: dict[str, str] | None = None) -> list[dict]:
    """板块估值体检:行业指数成分股的中位数 PE/PB vs 沪深300 基准。

    - 板块 = 各标的 `instrument_profile` 的行业指数成分股并集
    - 中位数:PE_TTM 与 PB_MRQ,排除负值/空值
    - 相对读数按 PB:板块PB/市场PB <0.85 便宜 / >1.2 偏贵 / 否则中性
    - 每日快照入库(sector_valuation),持续累计后可用作估值分位
    """
    ident = identity if identity is not None else _legacy_identity(cfg)
    if not ident:
        return []
    names = names or {}
    # 市场基准(沪深300)一次
    bench_stocks = [c["thscode"] for c in fetch_constituents(MARKET_BENCH)]
    bench_val = fetch_valuations(bench_stocks)
    mkt_pe, _ = _median_pos([v.get("pe_ttm") for v in bench_val.values()])
    mkt_pb, _ = _median_pos([v.get("pb_mrq") for v in bench_val.values()])

    out = []
    for item in cfg.watchlist:
        sym = str(item["symbol"])
        entry = ident.get(sym)
        if not entry:
            continue
        idxs = [t for t in entry.get("sectors", []) if t]
        if not idxs:
            continue
        stocks: list[str] = []
        for t in idxs:
            try:
                stocks.extend(c["thscode"] for c in fetch_constituents(t))
            except Exception: # noqa: BLE001
                logger.warning("[%s] 成分股获取失败: %s", sym, t)
        stocks = list(dict.fromkeys(stocks)) # 去重保序
        vals = fetch_valuations(stocks)
        med_pe, n_pe = _median_pos([v.get("pe_ttm") for v in vals.values()])
        med_pb, n_pb = _median_pos([v.get("pb_mrq") for v in vals.values()])

        rel_pb = round(med_pb / mkt_pb, 3) if (med_pb and mkt_pb) else None
        reading = "NA"
        if rel_pb is not None and n_pb >= 10:
            if rel_pb < CHEAP_RATIO:
                reading = "便宜"
            elif rel_pb > RICH_RATIO:
                reading = "偏贵"
            else:
                reading = "中性"
        out.append({
            "symbol": sym,
            "sector": "、".join(names.get(t, t) for t in idxs),
            "n_stocks": len(stocks),
            "n_pe": n_pe,
            "n_pb": n_pb,
            "med_pe_ttm": round(med_pe, 1) if med_pe else None,
            "med_pb_mrq": round(med_pb, 2) if med_pb else None,
            "mkt_med_pe": round(mkt_pe, 1) if mkt_pe else None,
            "mkt_med_pb": round(mkt_pb, 2) if mkt_pb else None,
            "rel_pb": rel_pb,
            "reading": reading,
        })
    return out


# --------------------------------------------------------------------------- 催化剂(异动+热榜)

def fetch_anomalies(tag_codes: list[str] | None = None) -> list[dict]:
    """当日全市场个股异动原因列表(可选按标签过滤)。

    返回 [{thscode, stock_name, tag_name, keyword_list, analysis_content}]。
    """
    params = {}
    if tag_codes:
        params["tag_codes"] = ",".join(tag_codes)
    js = _get(f"{BASE}/api/a-share/special-data/anomaly-analysis-list", params)
    return list((js.get("data") or {}).get("item", []))


def fetch_hot_list(period: str = "day") -> list[dict]:
    """A股热股榜单 Top30(period: day=24小时 / hour=小时级)。"""
    js = _get(f"{BASE}/api/a-share/special-data/hot-stock-list", {"period": period})
    return list((js.get("data") or {}).get("item", []))


def catalyst_context(cfg, identity: dict[str, dict] | None = None,
                     names: dict[str, str] | None = None) -> dict:
    """催化剂上下文(确定性):当日全市场异动 + 热榜,按板块成分股归属到各 ETF。

    返回 {"anomalies": [全市场异动], "hot": [Top30], "matched": {thscode: symbol},
          "sectors": [{symbol, name, sector, anomalies:[...], hot:[...]}]}。
    异动/热榜中属于本池板块的股票标记 symbol;其余 symbol=None(报告里可忽略)。
    """
    ident = identity if identity is not None else _legacy_identity(cfg)
    names = names or {}
    anomalies = fetch_anomalies()
    hot = fetch_hot_list()

    # 各板块成分股 → 归属映射(thscode → symbol)
    matched: dict[str, str] = {}
    for item in cfg.watchlist:
        sym = str(item["symbol"])
        entry = ident.get(sym)
        if not entry:
            continue
        for t in entry.get("sectors", []):
            try:
                for c in fetch_constituents(t):
                    matched[c["thscode"]] = sym
            except Exception: # noqa: BLE001
                logger.warning("[%s] 成分股获取失败(催化剂): %s", sym, t)

    sectors = []
    for item in cfg.watchlist:
        sym = str(item["symbol"])
        entry = ident.get(sym)
        if not entry:
            continue
        idxs = [t for t in entry.get("sectors", []) if t]
        sa = [a for a in anomalies if matched.get(a.get("thscode")) == sym]
        sh = [h for h in hot if matched.get(h.get("thscode")) == sym]
        sectors.append({
            "symbol": sym,
            "name": str(item.get("name", "")),
            "sector": "、".join(names.get(t, t) for t in idxs),
            "anomalies": sa,
            "hot": sh,
        })
    return {"anomalies": anomalies, "hot": hot, "matched": matched, "sectors": sectors}
