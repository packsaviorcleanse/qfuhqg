# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""instrument.py 单测:身份解析全部走注入的假目录/假成分股,不发网络请求。

覆盖方案 (个股反查唯一路径)/(ETF 排除与例外)/(口径锁定二级)
/(代码进库)/(诚实降级)。
"""
from __future__ import annotations

import json

import pytest

from alphaprism import db, instrument


# ------------------------------------------------------------------ 假数据

# 二级(881xxx):身份口径
L2 = {
    "881121.TI": "半导体",
    "881278.TI": "电网设备",
    "881279.TI": "光伏设备",
    "881108.TI": "化学原料",
    "881109.TI": "化学制品",
    "881145.TI": "电力",
    "881129.TI": "通信设备",
}
# 三级(884xxx):只用于名称归并
L3 = {
    "884229.TI": "半导体设备",
    "884201.TI": "煤化工",
}
L3_PARENT = {"884229.TI": "881121.TI", "884201.TI": "881108.TI"}

# 倒排表:个股 → 二级
INVERTED = {
    "688012.SH": ["881121.TI"],
    "002371.SZ": ["881121.TI"],
    "600795.SH": ["881145.TI"],
    "600999.SH": ["881108.TI", "881109.TI"], # 多元化 → partial
}


# ------------------------------------------------------------------ 类型判定

@pytest.mark.parametrize("sym,expect", [
    ("159326", "etf"), ("516020", "etf"), ("515790", "etf"),
    ("600795", "stock"), ("688012", "stock"), ("002371", "stock"),
    ("300750", "stock"), ("430047", "stock"), ("830799", "stock"),
    ("110043", "cb"), ("123456", "cb"),
    ("508000", "reit"), ("180101", "reit"),
    ("160123", "lof"), ("501050", "lof"),
])
def test_classify_kind(sym, expect):
    assert instrument.classify_kind(sym) == expect


def test_classify_kind_explicit_wins():
    """watchlist 显式 type 覆盖前缀判定(与 _snapshot_kind 语义一致)。"""
    assert instrument.classify_kind("159326", explicit="stock") == "stock"


def test_classify_kind_rejects_garbage():
    assert instrument.classify_kind("") == "other"
    assert instrument.classify_kind("ABC") == "other"
    assert instrument.classify_kind("12345") == "other"


# ------------------------------------------------------------------ 宽基排除

@pytest.mark.parametrize("name", [
    "沪深300ETF", "中证500ETF华夏", "科创50ETF", "创业板ETF",
    "国债ETF", "可转债ETF", "货币ETF", "红利ETF",
])
def test_is_excluded_name(name):
    assert instrument.is_excluded_name(name) is True


@pytest.mark.parametrize("name", ["半导体设备ETF易方达", "电网设备ETF华夏", "化工ETF华宝"])
def test_is_not_excluded_for_industry(name):
    assert instrument.is_excluded_name(name) is False


# ------------------------------------------------------------------ 名称归一

def test_normalize_etf_name_strips_noise():
    assert instrument.normalize_etf_name("半导体设备ETF易方达") == "半导体设备"
    assert instrument.normalize_etf_name("电网设备ETF华夏") == "电网设备"
    assert instrument.normalize_etf_name("化工ETF华宝") == "化工"


# ------------------------------------------------------------------ ETF 解析

def test_resolve_etf_l2_direct():
    """二级名直接命中。"""
    sec, src = instrument.resolve_etf_by_name("电网设备ETF华夏", L2, L3, L3_PARENT)
    assert sec == ["881278.TI"]
    assert src == instrument.SRC_AUTO_NAME


def test_resolve_etf_prefers_l2_over_l3():
    """'半导体设备' 同时像二级'半导体'与三级'半导体设备' → 必须取二级。"""
    sec, src = instrument.resolve_etf_by_name("半导体设备ETF易方达", L2, L3, L3_PARENT)
    assert sec == ["881121.TI"], "二级口径优先(锁定二级)"
    assert src == instrument.SRC_AUTO_NAME


def test_resolve_etf_l3_falls_back_to_parent():
    """只命中三级时,归并到父二级(三级不作身份)。"""
    l2 = {k: v for k, v in L2.items() if k != "881121.TI"} # 拿掉二级"半导体"
    l3 = {"884229.TI": "半导体设备"}
    sec, src = instrument.resolve_etf_by_name("半导体设备ETF", l2, l3, L3_PARENT)
    assert sec == ["881121.TI"]
    assert src == instrument.SRC_AUTO_L3


def test_resolve_etf_516020_fails_honestly():
    """实测案例:516020 核心词'化工'匹配不到任何二级行业名 → 必须 unresolved,不猜。"""
    sec, src = instrument.resolve_etf_by_name("化工ETF华宝", L2, L3, L3_PARENT)
    assert sec == [], "自动映射给不出答案时不得臆造"
    assert src is None


def test_resolve_etf_longest_match_wins():
    """同前缀词取最长匹配,避免被短词抢走。"""
    l2 = {"881001.TI": "化学", "881108.TI": "化学原料"}
    sec, _ = instrument.resolve_etf_by_name("化学原料ETF", l2, {}, {})
    assert sec == ["881108.TI"]


# ------------------------------------------------------------------ 个股反查

def test_resolve_stock_reverse_single():
    assert instrument.resolve_stock_reverse("688012", INVERTED) == ["881121.TI"]


def test_resolve_stock_reverse_tries_suffixes():
    """倒排表键带后缀,输入裸代码也要能查到。"""
    assert instrument.resolve_stock_reverse("600795", INVERTED) == ["881145.TI"]


def test_resolve_stock_reverse_missing():
    """查不到就空——正查不可用,反查是唯一路径,不得猜行业。"""
    assert instrument.resolve_stock_reverse("999999", INVERTED) == []


# ------------------------------------------------------------------ 完整身份

def _resolve(sym, name, kind="etf", exc=None):
    return instrument.resolve_profile(
        sym, name, kind, L2, L3, L3_PARENT, INVERTED, exc or {})


def test_profile_stock_ok():
    sec, src, st = _resolve("688012", "中微公司", "stock")
    assert sec == ["881121.TI"] and st == "ok"
    assert src["881121.TI"] == instrument.SRC_AUTO_REVERSE


def test_profile_stock_multi_is_partial():
    """多行业归属是真实情况 → partial 供人工复核,不假装 ok。"""
    sec, _, st = _resolve("600999", "招商证券", "stock")
    assert st == "partial" and len(sec) == 2


def test_profile_stock_unresolved():
    _, _, st = _resolve("999999", "查无此股", "stock")
    assert st == "unresolved"


def test_profile_exception_exclude():
    sec, _, st = _resolve("159326", "电网设备ETF华夏", "etf",
                          {"159326": {"exclude": True}})
    assert sec == [] and st == "excluded"


def test_profile_exception_override_516020():
    """516020 靠例外表拿到正确答案(自动映射失配)。"""
    exc = {"516020": {"sectors": ["881108.TI", "881109.TI"]}}
    sec, src, st = _resolve("516020", "化工ETF华宝", "etf", exc)
    assert sec == ["881108.TI", "881109.TI"] and st == "ok"
    assert all(v == instrument.SRC_EXCEPTION for v in src.values())


def test_profile_exception_beats_auto():
    """例外表优先于自动解析(人工判断高于机器)。"""
    exc = {"159326": {"sectors": ["881121.TI"]}}
    sec, _, _ = _resolve("159326", "电网设备ETF华夏", "etf", exc)
    assert sec == ["881121.TI"]


def test_profile_broad_based_excluded():
    _, _, st = _resolve("510300", "沪深300ETF", "etf")
    assert st == "excluded"


def test_profile_cb_reit_excluded():
    assert _resolve("110043", "转债", "cb")[2] == "excluded"
    assert _resolve("508000", "REIT", "reit")[2] == "excluded"


# ------------------------------------------------------------------ 落库(代码非名称)

def _conn(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    db.init_db(conn)
    return conn


def test_upsert_profile_stores_codes_not_names(tmp_path):
    """sectors 存代码;名称绝不进库。"""
    conn = _conn(tmp_path)
    db.upsert_profile(conn, "688012", "stock", ["881121.TI"],
                      {"881121.TI": instrument.SRC_AUTO_REVERSE}, "ok")
    raw = conn.execute("SELECT sectors FROM instrument_profile WHERE symbol='688012'").fetchone()
    assert json.loads(raw["sectors"]) == ["881121.TI"]
    assert "半导体" not in raw["sectors"], "名称不得落库"
    prof = db.load_profiles(conn)["688012"]
    assert prof["sectors"] == ["881121.TI"]


def test_soft_delete_does_not_touch_resolved_at(tmp_path):
    """软删不得刷新 resolved_at(否则审计字段谎称'刚解析过')。"""
    conn = _conn(tmp_path)
    db.upsert_profile(conn, "688012", "stock", ["881121.TI"], {}, "ok")
    first = conn.execute(
        "SELECT resolved_at FROM instrument_profile WHERE symbol='688012'").fetchone()[0]
    conn.execute("UPDATE instrument_profile SET resolved_at='2020-01-01 00:00:00' "
                 "WHERE symbol='688012'")
    db.set_in_pool(conn, "688012", False)
    row = conn.execute("SELECT in_pool, resolved_at FROM instrument_profile "
                       "WHERE symbol='688012'").fetchone()
    assert row["in_pool"] == 0
    assert row["resolved_at"] == "2020-01-01 00:00:00", "resolved_at 必须原样保留"
    assert first # 占位:首次写入确实设了值


def test_upsert_profile_idempotent(tmp_path):
    conn = _conn(tmp_path)
    for _ in range(3):
        db.upsert_profile(conn, "688012", "stock", ["881121.TI"], {}, "ok")
    n = conn.execute("SELECT COUNT(*) FROM instrument_profile").fetchone()[0]
    assert n == 1


def test_readd_after_soft_delete_restores_in_pool(tmp_path):
    """回归:删除后再加回来,in_pool 必须回到 1。

    否则身份看似存在,却被所有 in_pool_only 查询静默过滤掉——
    表现为"加进池子了但板块归属一直为空"。
    """
    conn = _conn(tmp_path)
    db.upsert_profile(conn, "688012", "stock", ["881121.TI"], {}, "ok")
    db.set_in_pool(conn, "688012", False)
    assert db.load_profiles(conn, in_pool_only=True) == {}

    db.upsert_profile(conn, "688012", "stock", ["881121.TI"], {}, "ok")
    assert "688012" in db.load_profiles(conn, in_pool_only=True)


# ------------------------------------------------------------------ 三级父映射

def test_build_l3_parent_map_by_inclusion():
    """父判定按成分股包含关系(非名称相似),取最小超集。"""
    l2_members = {
        "881121.TI": {"688012.SH", "002371.SZ", "600584.SH"}, # 半导体
        "881001.TI": {"688012.SH", "002371.SZ", "600584.SH", "000001.SZ"}, # 更大
    }
    fake = {"884229.TI": [{"thscode": "688012.SH"}, {"thscode": "002371.SZ"}]}
    got = instrument.build_l3_parent_map(
        ["884229.TI"], l2_members, fetch=lambda c: fake[c], max_workers=2)
    assert got["884229.TI"] == "881121.TI", "取最小超集,不被超大板块误吸"


def test_build_l3_parent_map_degrades_on_partial_overlap():
    """非严格包含(THS 成分调整)→ 退化为最大重合度,重合 ≥60% 才认。"""
    l2_members = {"881121.TI": {"a", "b", "c"}}
    fake = {"884229.TI": [{"thscode": "a"}, {"thscode": "b"}, {"thscode": "z"}]}
    got = instrument.build_l3_parent_map(
        ["884229.TI"], l2_members, fetch=lambda c: fake[c], max_workers=2)
    assert got["884229.TI"] == "881121.TI"


def test_build_l3_parent_map_rejects_weak_overlap():
    """重叠 <60% → 不认父(宁可无父,不硬塞)。"""
    l2_members = {"881121.TI": {"a", "b", "c", "d", "e"}}
    fake = {"884229.TI": [{"thscode": "a"}, {"thscode": "z"}]} # 2 个中仅 1 个重合 = 50%
    got = instrument.build_l3_parent_map(
        ["884229.TI"], l2_members, fetch=lambda c: fake[c], max_workers=2)
    assert "884229.TI" not in got, "重合太低宁可无父,不硬塞"


def test_split_catalog():
    items = [
        {"thscode": "881121.TI", "name": "半导体"},
        {"thscode": "884229.TI", "name": "半导体设备"},
        {"thscode": "000001.SH", "name": "上证指数"},
    ]
    l2, l3 = instrument.split_catalog(items)
    assert l2 == {"881121.TI": "半导体"}
    assert l3 == {"884229.TI": "半导体设备"}


# ------------------------------------------------ 关键词桶 → symbol 桥接(回归)

class _Cfg:
    """最小 cfg 替身:只需 get() 与 watchlist。"""

    def __init__(self, keywords, watchlist):
        self._kw = keywords
        self.watchlist = watchlist

    def get(self, *keys, default=None):
        if keys[:2] == ("news", "keywords"):
            return self._kw
        return default


NAMES = {"881121.TI": "半导体", "881108.TI": "化学原料", "881109.TI": "化学制品",
         "881278.TI": "电网设备", "881145.TI": "电力"}


def test_bucket_bridge_matches_ths_name_to_handwritten_bucket():
    """回归:THS 官方名"半导体" 必须能对上人写的桶"半导体设备"。

    改造后 catalyst_context 返回 THS 名,而 news.keywords 的键是人写的板块名。
    若直接相等比较,morning.py 的 news 归属会**静默失配**——
    表现为"消息列表里看不到该股所在板块的消息"。
    """
    cfg = _Cfg({"半导体设备": ["半导体", "光刻"]},
               [{"symbol": "159558", "name": "半导体设备ETF易方达"}])
    profiles = {"159558": {"sectors": ["881121.TI"], "resolve_status": "ok"}}
    got = instrument.bucket_symbols(cfg, profiles, NAMES)
    assert got["半导体设备"] == ["159558"]


def test_bucket_bridge_handles_bucket_with_no_ths_equivalent():
    """回归:"化工"在 THS 二级里不存在(只有化学原料/化学制品)。

    此时必须靠**标的自身名称核心词**兜底,否则 516020 永远拿不到化工消息。
    """
    cfg = _Cfg({"化工": ["化工", "纯碱"]},
               [{"symbol": "516020", "name": "化工ETF华宝"}])
    profiles = {"516020": {"sectors": ["881108.TI", "881109.TI"], "resolve_status": "ok"}}
    got = instrument.bucket_symbols(cfg, profiles, NAMES)
    assert got["化工"] == ["516020"]


def test_bucket_bridge_multi_sector_symbol():
    """跨行业标的(516020)在任一行业名下都应被挂上。"""
    cfg = _Cfg({"化学制品": ["纯碱"]}, [{"symbol": "516020", "name": "化工ETF华宝"}])
    profiles = {"516020": {"sectors": ["881108.TI", "881109.TI"], "resolve_status": "ok"}}
    got = instrument.bucket_symbols(cfg, profiles, NAMES)
    assert got["化学制品"] == ["516020"]


def test_bucket_bridge_empty_bucket_is_zombie():
    """无池内标的的桶 → 空列表(僵尸桶判据)。"""
    cfg = _Cfg({"贵金属": ["黄金"]}, [{"symbol": "159558", "name": "半导体设备ETF易方达"}])
    profiles = {"159558": {"sectors": ["881121.TI"], "resolve_status": "ok"}}
    got = instrument.bucket_symbols(cfg, profiles, NAMES)
    assert got["贵金属"] == []


def test_bucket_bridge_skips_excluded():
    """宽基 excluded 标的不得被任何桶挂上。"""
    cfg = _Cfg({"半导体设备": ["半导体"]}, [{"symbol": "510300", "name": "沪深300ETF"}])
    profiles = {"510300": {"sectors": [], "resolve_status": "excluded"}}
    assert instrument.bucket_symbols(cfg, profiles, NAMES)["半导体设备"] == []


def test_news_hits_by_symbol_attaches_to_stock():
    """个股必须能拿到其板块的桶内快讯(这是"个股盘前可用"的关键一环)。"""
    cfg = _Cfg({"半导体设备": ["半导体"]},
               [{"symbol": "688012", "name": "中微公司"}])
    profiles = {"688012": {"sectors": ["881121.TI"], "resolve_status": "ok"}}
    items = [{"text": "半导体设备国产替代加速"}]
    got = instrument.news_hits_by_symbol(cfg, profiles, NAMES, {"半导体设备": items})
    assert got["688012"] == items


def test_news_hits_by_symbol_dedupes_across_buckets():
    """同一快讯命中多个桶时,同一 symbol 只挂一次。"""
    cfg = _Cfg({"半导体设备": ["半导体"], "半导体": ["半导体"]},
               [{"symbol": "688012", "name": "中微公司"}])
    profiles = {"688012": {"sectors": ["881121.TI"], "resolve_status": "ok"}}
    items = [{"text": "半导体设备国产替代加速"}]
    got = instrument.news_hits_by_symbol(
        cfg, profiles, NAMES, {"半导体设备": items, "半导体": items})
    assert len(got["688012"]) == 1, "跨桶去重失败"


def test_news_hits_by_symbol_empty_hits():
    cfg = _Cfg({"半导体设备": ["半导体"]}, [{"symbol": "688012", "name": "中微公司"}])
    profiles = {"688012": {"sectors": ["881121.TI"], "resolve_status": "ok"}}
    assert instrument.news_hits_by_symbol(cfg, profiles, NAMES, {}) == {}


def test_sector_labels_prefers_handwritten_bucket():
    """标签优先取用户手写桶名(保证 important_news.sector 历史连续性)。"""
    cfg = _Cfg({"化工": ["化工"]}, [{"symbol": "516020", "name": "化工ETF华宝"}])
    profiles = {"516020": {"sectors": ["881108.TI", "881109.TI"], "resolve_status": "ok"}}
    labels = instrument.sector_labels(cfg, profiles, NAMES)
    assert labels["516020"] == "化工", "应优先用手写桶名,而非 THS 官方名"


def test_sector_labels_falls_back_to_ths_name():
    """无桶命中 → 用 THS 官方行业名(如 600795 电力无手写桶)。"""
    cfg = _Cfg({"化工": ["化工"]}, [{"symbol": "600795", "name": "国电电力"}])
    profiles = {"600795": {"sectors": ["881145.TI"], "resolve_status": "ok"}}
    labels = instrument.sector_labels(cfg, profiles, NAMES)
    assert labels["600795"] == "电力"


def test_sector_labels_skips_excluded():
    cfg = _Cfg({"半导体设备": ["半导体"]}, [{"symbol": "510300", "name": "沪深300ETF"}])
    profiles = {"510300": {"sectors": [], "resolve_status": "excluded"}}
    assert "510300" not in instrument.sector_labels(cfg, profiles, NAMES)


# ------------------------------------------------ LLM 板块键唯一化(回归)

def test_judge_keys_unique_when_labels_collide():
    """回归:池内 3 只同属"半导体设备" → 不得塌缩成一对一。

    改造前个股不在 sectors 里,故不会暴露;个股接入后
    `{s['sector']: s['symbol']}` 会让后写的覆盖先写的,
    **被覆盖的标的拿不到 LLM 判定**(催化状态恒为"未变")。
    """
    from alphaprism.morning import _judge_keys

    sectors = [{"symbol": "159558", "sector": "半导体设备"},
               {"symbol": "688012", "sector": "半导体设备"},
               {"symbol": "002371", "sector": "半导体设备"},
               {"symbol": "516020", "sector": "化工"}]
    keys = _judge_keys(sectors)
    assert len(keys) == 4, f"标签冲突导致丢标的: {keys}"
    assert len(set(keys.values())) == 4
    assert "化工" in keys, "唯一标签应保持原样(prompt 干净)"
    assert any(k.startswith("半导体设备(") for k in keys), "冲突标签应追加代码消歧"


def test_judge_keys_clean_when_unique():
    from alphaprism.morning import _judge_keys

    sectors = [{"symbol": "159326", "sector": "电网设备"},
               {"symbol": "516020", "sector": "化工"}]
    keys = _judge_keys(sectors)
    assert set(keys) == {"电网设备", "化工"}, "无冲突时不应加后缀"
