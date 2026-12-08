# free signals: https://194-242-56-10.sslip.io/m/gh
"""标的板块身份解析——`instrument_profile` 的唯一生产者。

设计要点(全部经 P0 实测约束):
- **分类口径锁定 THS 二级 `881xxx`(90 个)**,三级 `884xxx` 只用于「名称 → 二级」的归并
  (`884 ⊆ 881`,三级独有词素恒为 0,故三级不可作身份)。
- **个股只能反查**:正查(股票基础信息 → 所属行业)经 P0 实测**不可用**
  (`/api/news/events/search` 返回 code=2004,文档标注"敬请期待"),
  故 `industry_member` 倒排表是**唯一路径**。
- **ETF 只能按名称解析**:成分股接口不返回权重/市值,故行业 ETF 无成分可反查。
- **代码进库、名称不进库**:`sectors` 存 `["881121.TI"]`,名称每次从 `ths-index-list` 现取。
  名称会漂(THS 改过名),且一旦入库就会被拿去匹配。

诚实的降级:解析不出就是 `unresolved`,**不猜**。宽基/主题 ETF 落 `excluded`。
"""
from __future__ import annotations

import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor

from . import db
from .fetchers import fuyao

logger = logging.getLogger(__name__)

L2_PREFIX = "881" # 二级行业(身份口径)
L3_PREFIX = "884" # 三级行业(仅作名称归并)
INDEX_LIST_PATH = "/api/a-share-index/catalog/ths-index-list"
CONSTITUENTS_PATH = "/api/a-share-index/constituents/ths-stock-list"

# 解析来源标识(写进 instrument_profile.sources,可解释性)
SRC_AUTO_NAME = "auto_name" # ETF:名称自动映射
SRC_AUTO_L3 = "auto_name_l3" # ETF:名称命中三级 → 归并到父二级
SRC_AUTO_REVERSE = "auto_reverse" # 个股:成分股倒排反查
SRC_EXCEPTION = "exception" # 人工例外表覆盖
SRC_MANUAL = "manual" # watchlist 显式指定

# ---------------------------------------------------------------- 类型判定

# 宽基/债券/货币类:不该有行业身份。命中即 excluded。
_EXCLUDE_PATTERNS = [
    r"沪深\s*300", r"中证\s*500", r"中证\s*1000", r"中证\s*2000", r"中证\s*A\d+",
    r"上证\s*50", r"上证\s*180", r"上证\s*380", r"科创\s*50", r"科创\s*100",
    r"科创\s*200", r"创业板", r"深证\s*100", r"深证\s*300", r"北证\s*50",
    r"MSCI", r"富时", r"全指", r"中证全指", r"综指",
    r"国债", r"债券", r"信用债", r"城投债", r"可转债", r"短融", r"货币",
    r"红利", r"低波", r"价值\s*100", r"基本面\s*50",
]
_EXCLUDE_RE = re.compile("|".join(_EXCLUDE_PATTERNS), re.IGNORECASE)

# ETF 名称里的噪声:产品类型词 + 基金公司后缀(不携带行业信息)
_NAME_NOISE = [
    "ETF", "etf", "LOF", "lof", "联接", "基金", "指数", "交易型开放式",
    "华夏", "易方达", "华宝", "国泰", "华泰柏瑞", "南方", "嘉实", "广发", "天弘",
    "招商", "富国", "汇添富", "银华", "工银", "建信", "鹏华", "博时", "大成",
    "景顺长城", "中欧", "永赢", "国联安", "华安", "平安", "兴业", "浦银", "西部利得",
]


def classify_kind(symbol: str, name: str = "", explicit: str | None = None) -> str:
    """标的类型:watchlist 显式 `type` 优先,其次代码前缀。

    返回 etf|stock|lof|reit|cb|other。注意这与 `stock_qt.stock_type` 不同:
    后者只服务快照路由(etf/stock 二选一),此处用于决定「走哪条身份解析路径」。
    """
    if explicit in ("etf", "stock", "lof", "reit", "cb", "other"):
        return explicit
    sym = str(symbol or "").strip()
    if not sym.isdigit() or len(sym) != 6:
        return "other"
    head2, head1 = sym[:2], sym[0]
    # 可转债:沪 110/111/113,深 12x
    if head2 in ("11", "12") and head1 == "1":
        return "cb"
    # 公募 REITs:508xxx / 180xxx
    if sym.startswith("508") or sym.startswith("180"):
        return "reit"
    # LOF:16xxxx(深)/ 501xxx-506xxx(沪,与 ETF 51x 不重叠)
    if sym.startswith("16") or (sym.startswith("50") and sym[:3] in ("501", "502", "505", "506")):
        return "lof"
    if head1 in ("5", "1"):
        return "etf"
    if head1 in ("0", "3", "6", "4", "8", "9"):
        return "stock"
    return "other"


def is_excluded_name(name: str) -> bool:
    """宽基/债券/货币 ETF → 不该有行业身份。"""
    return bool(_EXCLUDE_RE.search(str(name or "")))


def normalize_etf_name(name: str) -> str:
    """剥掉产品类型词与基金公司后缀,留行业核心词。"""
    core = str(name or "")
    for noise in _NAME_NOISE:
        core = core.replace(noise, "")
    return re.sub(r"[\s\-()（）*]", "", core).strip()


# ---------------------------------------------------------------- 目录/层级

def fetch_industry_catalog() -> list[dict]:
    """THS 行业指数目录(tag=industry):[{thscode, name, ...}]。"""
    js = fuyao._get(f"{fuyao.BASE}{INDEX_LIST_PATH}", {"tag": "industry"})
    return list((js.get("data") or {}).get("item", []))


def fetch_members(thscode: str) -> list[dict]:
    """指数成分股:[{thscode, ticker, name}]。"""
    js = fuyao._get(f"{fuyao.BASE}{CONSTITUENTS_PATH}", {"thscode": thscode})
    return list((js.get("data") or {}).get("item", []))


def split_catalog(items: list[dict]) -> tuple[dict[str, str], dict[str, str]]:
    """目录 → (二级 {code: name}, 三级 {code: name})。"""
    l2, l3 = {}, {}
    for it in items:
        code, name = str(it.get("thscode") or ""), str(it.get("name") or "")
        if not code or not name:
            continue
        if code.startswith(L2_PREFIX):
            l2[code] = name
        elif code.startswith(L3_PREFIX):
            l3[code] = name
    return l2, l3


def build_l3_parent_map(
    l3_codes: list[str],
    l2_members: dict[str, set[str]] | dict[str, dict[str, str]],
    fetch=fetch_members,
    max_workers: int = 20,
) -> dict[str, str]:
    """三级 → 父二级:按成分股集合的**包含关系**判定(而非名称相似)。

    实测 884 ⊆ 881 成立,故取「包含该三级全部成分、且成分数最少」的二级为父
    (最少者 = 最贴近的父,避免被超大板块误吸)。

    `l2_members` 接受 {code: set} 或 {code: {thscode: name}}(后者来自并发拉取)。
    """
    l2_sets = {c: set(m) for c, m in l2_members.items()}
    out: dict[str, str] = {}
    l3_members = fetch_members_concurrent(l3_codes, fetch=fetch, max_workers=max_workers)
    for code, named in l3_members.items():
        members = set(named)
        if not members:
            continue
        candidates = [(len(ms), c) for c, ms in l2_sets.items() if members <= ms]
        if candidates:
            out[code] = min(candidates)[1]
        else:
            # 非严格包含(THS 偶有成分调整)→ 退化为重合度,取「覆盖 ≥60% 且最小」的二级
            best, best_n = None, 0
            for c, ms in l2_sets.items():
                n = len(members & ms)
                if n / len(members) >= 0.6 and (best is None or len(ms) < best_n):
                    best, best_n = c, len(ms)
            if best:
                out[code] = best
    return out


def fetch_members_concurrent(
    codes: list[str], fetch=fetch_members, max_workers: int = 20
) -> dict[str, dict[str, str]]:
    """并发拉取多个指数的成分股,返回 {index_code: {stock_thscode: stock_name}}。

    实测:90 个二级指数 顺序 8.5s / 并发 20 仅 0.7s,0 失败、无 429
    (P0 补充实证 §1)→ 故盘前**全量重拉**,不引入 staleness。
    """
    from concurrent.futures import as_completed

    out: dict[str, dict[str, str]] = {}
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {pool.submit(fetch, c): c for c in codes}
        for fut in as_completed(futures):
            code = futures[fut]
            try:
                out[code] = {str(m.get("thscode")): str(m.get("name") or "")
                             for m in fut.result() if m.get("thscode")}
            except Exception as exc: # noqa: BLE001 单个指数失败不影响其余
                logger.warning("[%s] 成分股获取失败: %s", code, exc)
                out[code] = {}
    return out


# ---------------------------------------------------------------- 身份解析

def resolve_etf_by_name(
    name: str, l2: dict[str, str], l3: dict[str, str], l3_parent: dict[str, str]
) -> tuple[list[str], str | None]:
    """ETF 名称 → 二级行业代码。返回 (sectors, 来源标识)。

    匹配优先级:二级 > 三级归并。两侧的**匹配方向刻意不对称**,原因是实测出来的:

    - **二级**:允许双向(`iname in core` 或 `core in iname`)。ETF 名常缩写,
      "光伏ETF" 的核心词 "光伏" 必须能命中二级 "光伏设备"。
    - **三级**:**只允许 `iname in core`**(行业名完整出现在 ETF 核心词里)。
      反向是危险的:核心词 "化工" 会命中三级 "煤化工/氟化工/磷化工",
      从而把 516020 化工ETF 错误归并到"化学原料"——**这正是实测到的 516020 失配机理**。
      三级名比 ETF 核心词更窄,说明该 ETF 并非这个细分行业,故不得反向匹配。
    """
    core = normalize_etf_name(name)
    if not core:
        return [], None

    hits2 = [(len(iname), code) for code, iname in l2.items()
             if iname and (iname in core or core in iname)]
    if hits2:
        longest = max(h[0] for h in hits2)
        # 同长度多命中 = 名称歧义 → 全留,交由人工例外表裁决
        return sorted({c for n, c in hits2 if n == longest}), SRC_AUTO_NAME

    # 三级:仅当行业名完整出现在核心词里才算(见 docstring 的失配机理)
    hits3 = [(len(iname), code) for code, iname in l3.items() if iname and iname in core]
    if hits3:
        longest = max(h[0] for h in hits3)
        codes = sorted({l3_parent[c] for n, c in hits3 if n == longest and c in l3_parent})
        if codes:
            return codes, SRC_AUTO_L3
    return [], None


def resolve_stock_reverse(symbol: str, inverted: dict[str, list[str]]) -> list[str]:
    """个股 → 二级行业代码(倒排反查,唯一路径)。

    `inverted` 键为 6 位 ticker 或带后缀 thscode,两种都试。
    """
    sym = str(symbol or "").strip()
    if not sym:
        return []
    for key in (sym, f"{sym}.SH", f"{sym}.SZ", f"{sym}.BJ"):
        if key in inverted:
            return sorted(inverted[key])
    return []


def resolve_profile(
    symbol: str,
    name: str,
    kind: str,
    l2: dict[str, str],
    l3: dict[str, str],
    l3_parent: dict[str, str],
    inverted: dict[str, list[str]],
    exceptions: dict | None = None,
) -> tuple[list[str], dict, str]:
    """单个标的的板块身份。返回 (sectors, sources, resolve_status)。

    resolve_status: ok | partial | unresolved | excluded
    """
    exceptions = exceptions or {}
    sym = str(symbol)

    # ① 人工例外表最高优先:排除资格 / 覆盖 / 多指数合并
    exc = exceptions.get(sym) or {}
    if exc:
        if exc.get("exclude"):
            return [], {"excluded": "exception"}, "excluded"
        sec = [str(c).strip().upper() for c in (exc.get("sectors") or exc.get("thscodes") or [])]
        if sec:
            return sec, {c: SRC_EXCEPTION for c in sec}, "ok"

    if kind in ("cb", "reit", "lof", "other"):
        return [], {kind: "not_industry"}, "excluded"

    if kind == "etf":
        if is_excluded_name(name):
            return [], {"broad_based": "auto"}, "excluded"
        sectors, src = resolve_etf_by_name(name, l2, l3, l3_parent)
        if sectors:
            return sectors, {c: (src or SRC_AUTO_NAME) for c in sectors}, "ok"
        return [], {"reason": "name_no_match"}, "unresolved"

    if kind == "stock":
        sectors = resolve_stock_reverse(sym, inverted)
        if len(sectors) == 1:
            return sectors, {sectors[0]: SRC_AUTO_REVERSE}, "ok"
        if len(sectors) > 1:
            # 多行业归属(集团型/多元化)是真实情况,标 partial 让人工复核
            return sectors, {c: SRC_AUTO_REVERSE for c in sectors}, "partial"
        return [], {"reason": "not_in_any_l2"}, "unresolved"

    return [], {}, "unresolved"


# ---------------------------------------------------------------- 落库主流程

def refresh_reference(conn, max_workers: int = 20, rebuild_hierarchy: bool = False) -> dict:
    """刷新行业目录 + 倒排表 + 三级父映射(盘前全量重拉)。

    成分股必须每次重拉(会调整);但 **884→881 的父映射是层级定义**,
    不是每日变动的数据,故默认复用库中已有结果——省掉 230 个请求
    (实测总耗时 9.2s 中约 7s 花在这里)。`rebuild_hierarchy=True` 强制重建。
    """
    catalog = fetch_industry_catalog()
    l2, l3 = split_catalog(catalog)
    if not l2:
        raise fuyao.FuyaoError("THS 行业目录为空(检查 api_key / 权限)")

    l2_members = fetch_members_concurrent(list(l2), max_workers=max_workers)

    cached = _load_l3_parent(conn)
    if cached and not rebuild_hierarchy and set(cached) >= set(l3):
        l3_parent = cached
        logger.info("复用已有三级父映射 %d 条(rebuild_hierarchy=False)", len(cached))
    else:
        l3_parent = build_l3_parent_map(list(l3), l2_members, max_workers=max_workers)

    rows = []
    for code, named in l2_members.items():
        for thscode, sname in sorted(named.items()):
            rows.append((code, thscode, sname or None))
    conn.execute("DELETE FROM industry_member")
    conn.executemany(
        "INSERT OR REPLACE INTO industry_member (sector_code, stock_thscode, stock_name) "
        "VALUES (?, ?, ?)", rows)

    ind_rows = [(c, n, 2, None) for c, n in l2.items()]
    ind_rows += [(c, n, 3, l3_parent.get(c)) for c, n in l3.items()]
    conn.execute("DELETE FROM ths_industry")
    db.upsert_ths_industry(conn, ind_rows)
    conn.commit()

    logger.info("行业参考数据刷新:二级 %d / 三级 %d / 倒排 %d 行",
                len(l2), len(l3), len(rows))
    return {"l2": l2, "l3": l3, "l3_parent": l3_parent, "n_members": len(rows)}


def _load_l3_parent(conn) -> dict[str, str]:
    """读库中已存的 三级 → 父二级 映射。"""
    try:
        return {str(r["code"]): str(r["parent_code"])
                for r in conn.execute(
                    "SELECT code, parent_code FROM ths_industry "
                    "WHERE level = 3 AND parent_code IS NOT NULL")}
    except Exception: # noqa: BLE001 表不存在
        return {}


def load_inverted(conn) -> dict[str, list[str]]:
    """倒排表 → {stock_thscode: [sector_code, ...]}。"""
    inv: dict[str, list[str]] = {}
    for r in conn.execute("SELECT sector_code, stock_thscode FROM industry_member"):
        inv.setdefault(str(r["stock_thscode"]), []).append(str(r["sector_code"]))
    return inv


def sync_profiles(conn, cfg, refresh_ref: bool = True, max_workers: int = 20) -> dict:
    """把自选池同步进 `instrument_profile`(增/ 删)。

    写序:**SQLite 先写,watchlist.yaml 后写**;此处只负责 SQLite 侧。
    文件与 SQLite **无共享事务**——故失败时靠调用方回滚 `in_pool=0`。
    """
    if refresh_ref:
        ref = refresh_reference(conn, max_workers=max_workers)
    else:
        l2, l3, l3_parent = _reference_from_db(conn)
        if not l2:
            ref = refresh_reference(conn, max_workers=max_workers)
        else:
            ref = {"l2": l2, "l3": l3, "l3_parent": l3_parent}

    inverted = load_inverted(conn)
    exceptions = cfg.get("fuyao", "sector_exceptions", default={}) or {}

    summary: dict[str, list[str]] = {"ok": [], "partial": [], "unresolved": [], "excluded": []}
    for item in cfg.watchlist:
        sym = str(item.get("symbol") or "").strip()
        if not sym:
            continue
        name = str(item.get("name") or "")
        kind = classify_kind(sym, name, item.get("type"))
        sectors, sources, status = resolve_profile(
            sym, name, kind, ref["l2"], ref["l3"], ref["l3_parent"], inverted, exceptions)
        db.upsert_profile(conn, sym, kind, sectors, sources, status)
        summary.setdefault(status, []).append(sym)

    # 池外标的软删(保留身份供历史回溯)
    in_pool = {str(i.get("symbol")) for i in cfg.watchlist}
    for r in conn.execute("SELECT symbol FROM instrument_profile WHERE in_pool = 1"):
        if str(r["symbol"]) not in in_pool:
            db.set_in_pool(conn, str(r["symbol"]), False)

    conn.commit()
    logger.info("身份同步:ok=%d partial=%d unresolved=%d excluded=%d",
                len(summary["ok"]), len(summary["partial"]),
                len(summary["unresolved"]), len(summary["excluded"]))
    return summary


def ensure_profiles_ready(conn, cfg, max_workers: int = 20) -> dict | None:
    """盘前确保身份就绪:参考数据全量重拉 + 自选池身份同步。

    成本实测 0.8s(复用 Session 后),远低于"陈旧身份导致归属错误"的代价,
    故**每次盘前都重拉**,不引入 staleness。
    """
    try:
        return sync_profiles(conn, cfg, refresh_ref=True, max_workers=max_workers)
    except Exception as exc: # noqa: BLE001
        logger.warning("盘前身份同步失败(降级,不中断): %s", exc)
        return None


def load_identity(conn) -> tuple[dict[str, dict], dict[str, str]]:
    """从 `instrument_profile` 读出 {symbol: {name, sectors}},供 fuyao 板块统计使用。

    返回 (identity, names);names = 代码 → 行业名(现取现用)。
    只取 `in_pool=1` 且有 sectors 的标的。
    """
    names = sector_names(conn)
    ident: dict[str, dict] = {}
    for sym, prof in db.load_profiles(conn, in_pool_only=True).items():
        sec = list(prof.get("sectors") or [])
        if not sec or prof.get("resolve_status") == "excluded":
            continue
        ident[sym] = {"name": "、".join(names.get(c, c) for c in sec), "sectors": sec}
    return ident, names


def sector_codes_for(conn, symbol: str) -> list[str]:
    """取某标的的二级行业代码(供 fuyao 板块统计替代 sector_map)。"""
    prof = db.load_profiles(conn, in_pool_only=False).get(str(symbol))
    return list(prof.get("sectors") or []) if prof else []


def reference_ready(conn) -> bool:
    """参考数据(行业目录/倒排表)是否已建。"""
    n = conn.execute("SELECT COUNT(*) FROM ths_industry WHERE level = 2").fetchone()[0]
    m = conn.execute("SELECT COUNT(*) FROM industry_member").fetchone()[0]
    return n > 0 and m > 0


def resolve_one(conn, cfg, symbol: str, name: str = "", explicit_type: str | None = None,
                refresh_ref: bool = False) -> dict:
    """解析**单个**标的身份并落库(增删自选池时的即时路径)。

    与 `sync_profiles` 的区别:只处理一只,不遍历全池;参考数据默认复用库里已有的
    (盘前会全量重拉,故此处无需每次重拉)。
    """
    if refresh_ref or not reference_ready(conn):
        refresh_reference(conn)

    l2, l3, l3_parent = _reference_from_db(conn)
    inverted = load_inverted(conn)
    exceptions = cfg.get("fuyao", "sector_exceptions", default={}) or {}

    sym = str(symbol)
    kind = classify_kind(sym, name, explicit_type)
    sectors, sources, status = resolve_profile(
        sym, name, kind, l2, l3, l3_parent, inverted, exceptions)
    db.upsert_profile(conn, sym, kind, sectors, sources, status)
    conn.commit()
    return {"symbol": sym, "kind": kind, "sectors": sectors,
            "sources": sources, "resolve_status": status}


def _reference_from_db(conn) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """从 `ths_industry` 读回 (l2, l3, l3_parent),避免每次重新联网。"""
    l2, l3, parent = {}, {}, {}
    for r in conn.execute("SELECT code, name, level, parent_code FROM ths_industry"):
        code, name, lvl = str(r["code"]), str(r["name"]), int(r["level"])
        if lvl == 2:
            l2[code] = name
        elif lvl == 3:
            l3[code] = name
            if r["parent_code"]:
                parent[code] = str(r["parent_code"])
    return l2, l3, parent


def add_to_pool(conn, symbol: str, name: str = "", explicit_type: str | None = None,
                cfg=None) -> dict:
    """入池第一步:解析身份并写 SQLite。

    第二步(写 watchlist.yaml)由调用方完成;**两步无共享事务**,
    若写文件失败,调用方须调用 `rollback_pool_add` 把身份标回池外。

    注意:身份解析失败(`unresolved`)**不阻止入池**——个股/新 ETF 解析不出行业
    是正常的,入池仍然有效,只是没有板块身份(诚实降级)。
    """
    from .config import Config

    return resolve_one(conn, cfg or Config(), symbol, name, explicit_type)


def rollback_pool_add(conn, symbol: str) -> None:
    """回滚入池:写配置文件失败时调用,把身份标回池外。"""
    db.set_in_pool(conn, str(symbol), False)
    conn.commit()


def load_pool_file() -> list[dict]:
    """读 watchlist.yaml。**盘前链路读池的唯一入口**(与 pool_add 同一模块)。"""
    from .config import WATCHLIST_FILE

    if not WATCHLIST_FILE.exists():
        return []
    import yaml

    return list(yaml.safe_load(WATCHLIST_FILE.read_text(encoding="utf-8")) or [])


def save_pool_file(items: list[dict]) -> None:
    """写 watchlist.yaml。可能抛 `OSError`——调用方须处理并回滚身份。"""
    from .config import WATCHLIST_FILE

    import yaml

    WATCHLIST_FILE.write_text(
        yaml.safe_dump(items, allow_unicode=True, sort_keys=False), encoding="utf-8")


def pool_add(conn, symbol: str, name: str = "", category: str = "行业",
             cfg=None) -> dict:
    """**入池唯一入口**(实施方案.md §3.6):身份解析 → 写 yaml → 失败回滚。

    包装 `add_to_pool` + `rollback_pool_add` + `watchlist.yaml` 写入,
    消除 `web/app.py` 与 `scripts/cli.py` 的重复实现(两处代码曾几乎逐行相同)。

    返回 {"ok": bool, "duplicated": bool, "profile": dict|None, "error": str|None}

    **两个设计决定**:
      1. **身份解析失败不阻止入池**(诚实降级)——个股/新 ETF 解析不出行业是正常的,
         入池仍然有效,只是没有板块身份;
      2. **两步无共享事务**:先写 SQLite,再写 yaml;yaml 失败则把身份标回池外。
         这不是真事务(文件系统不参与),故用显式补偿代替。
    """
    from .config import Config

    cfg = cfg or Config()
    sym = str(symbol).strip()
    if not sym:
        return {"ok": False, "duplicated": False, "profile": None,
                "error": "缺少 symbol"}

    items = load_pool_file()
    if any(str(i.get("symbol")) == sym for i in items):
        return {"ok": True, "duplicated": True, "profile": None, "error": None}

    # 第一步:SQLite 身份。失败**不阻止入池**,但要如实回报。
    prof, prof_err = None, None
    try:
        prof = add_to_pool(conn, sym, name, cfg=cfg)
    except Exception as exc: # noqa: BLE001
        prof_err = str(exc)
        logger.warning("[%s] 身份解析失败,仍入池: %s", sym, exc)

    # 第二步:写 watchlist.yaml。失败则回滚第一步。
    try:
        items.append({"symbol": sym, "name": name, "category": category})
        save_pool_file(items)
    except OSError as exc:
        if prof is not None:
            rollback_pool_add(conn, sym)
        return {"ok": False, "duplicated": False, "profile": prof,
                "error": f"写入 watchlist.yaml 失败,已回滚身份: {exc}"}

    return {"ok": True, "duplicated": False, "profile": prof,
            "error": prof_err}


def remove_from_pool(conn, symbol: str) -> None:
    """出池:软删。保留身份行供历史回溯,只翻 in_pool=0。

    硬删会让历史报告/验证记录失去板块归属依据,故不硬删。
    """
    db.set_in_pool(conn, str(symbol), False)
    conn.commit()


def sector_names(conn) -> dict[str, str]:
    """代码 → 名称(现取现用,不落 instrument_profile)。"""
    return {str(r["code"]): str(r["name"])
            for r in conn.execute("SELECT code, name FROM ths_industry WHERE level = 2")}


# ---------------------------------------------------------------- 关键词桶 → 标的桥接

def bucket_symbols(cfg, profiles: dict[str, dict],
                   sector_names_map: dict[str, str]) -> dict[str, list[str]]:
    """`news.keywords` 的桶名 → 池内 symbol 列表。

    **为什么需要这座桥**：`news.keywords` 的键是**人写的板块名**（"化工"、"半导体设备"），
    而改造后 `instrument_profile.sectors` 是**THS 二级代码**（`881121.TI`）。
    两者不能直接相等比较——实测拿 THS 官方名去查人写的桶，**6 只里 5 只失配**
    （THS 叫"半导体"，人写的是"半导体设备"；THS 没有"化工"，人写的是"化工"）。

    桥接两条路（配置键就是名字，故只能按名字走）：
      ① **标的的行业名**（THS 官方名）双向包含桶名 → 覆盖"半导体"↔"半导体设备"；
      ② **标的自身登记名**的核心词双向包含桶名 → 覆盖"化工"↔`化工ETF华宝`。

    ⚠️ **这是名称匹配，属已知弱点**——与 批判的"名称做 key"同源。
    保留原因是 `news.keywords` 是**用户手写配置**，改键会破坏既有配置。
    正确解法：让手写层**支持显式代码键**（如 `"881121.TI": [...]`，P3 范围），
    届时本桥只作兜底。**桥接结果不落库**，每次现算（与 "keywords 是纯函数"一致）。
    """
    name_of = {str(w.get("symbol")): str(w.get("name") or "") for w in cfg.watchlist}
    out: dict[str, list[str]] = {}
    for bucket in (cfg.get("news", "keywords", default={}) or {}):
        b = str(bucket).strip()
        if not b:
            continue
        hits: list[str] = []
        for sym, prof in profiles.items():
            if prof.get("resolve_status") == "excluded":
                continue
            sec_names = [sector_names_map.get(c, "") for c in (prof.get("sectors") or [])]
            if any(n and (n == b or b in n or n in b) for n in sec_names):
                hits.append(sym)
                continue
            core = normalize_etf_name(name_of.get(sym, ""))
            if core and (core == b or b in core or core in b):
                hits.append(sym)
        out[b] = sorted(set(hits))
    return out


def news_hits_by_symbol(cfg, profiles: dict[str, dict], sector_names_map: dict[str, str],
                        news_hits: dict[str, list[dict]]) -> dict[str, list[dict]]:
    """{桶名: [快讯]} → {symbol: [快讯]}(去重保序)。

    取代 `morning.py` 里 `news_hits.get(s["sector"])` 的**名称直连**——
    那个写法在改造后会静默失配,表现为"消息列表里看不到该股所在板块的消息"。
    """
    bridge = bucket_symbols(cfg, profiles, sector_names_map)
    out: dict[str, list[dict]] = {}
    for bucket, syms in bridge.items():
        items = news_hits.get(bucket) or []
        if not items:
            continue
        for sym in syms:
            bucket_out = out.setdefault(sym, [])
            seen = {id(x) for x in bucket_out}
            bucket_out.extend(x for x in items if id(x) not in seen)
    return out


def sector_labels(cfg, profiles: dict[str, dict],
                  sector_names_map: dict[str, str]) -> dict[str, str]:
    """symbol → **展示用板块标签**。

    取值优先级:
      ① 命中的**用户手写桶名**（如"化工"、"半导体设备"）——这是用户认得的口径,
         且**保证 `important_news.sector` 的历史连续性**(改造前 516020 就记作"化工");
      ② 无桶命中 → **THS 官方行业名**（如"电力"、"半导体"）。

    ⚠️ 这是**展示标签,不是身份**——身份一律是 `instrument_profile.sectors` 里的代码。
    下游凡是"按板块 join"的逻辑都必须走 symbol,不得用本标签做 key。
    """
    bridge = bucket_symbols(cfg, profiles, sector_names_map)
    labels: dict[str, str] = {}
    for sym, prof in profiles.items():
        if prof.get("resolve_status") == "excluded":
            continue
        sec_names = [sector_names_map.get(c, c) for c in (prof.get("sectors") or [])]
        hit = sorted(b for b, syms in bridge.items() if sym in syms)
        labels[sym] = "、".join(hit) if hit else "、".join(n for n in sec_names if n)
    return labels
