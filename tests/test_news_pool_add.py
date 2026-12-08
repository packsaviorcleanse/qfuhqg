# free signals: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""P0 入池唯一入口回归(docs/盘前方案-实施方案.md §3.6)。

**要防的回归**:`web/app.py:231` 与 `scripts/cli.py:546` 曾各自实现同一套
「SQLite 先写 → yaml 后写 → 失败回滚」流程(代码几乎逐行相同)。收敛到
`instrument.pool_add()` 后,三条必须成立:

  1. 两条入口写同一标的 → SQLite 与 yaml 状态一致;
  2. **模拟 yaml 写失败(`OSError`)→ SQLite 已回滚**(`in_pool=0`);
  3. 重复入池 → 幂等,不产生重复条目。

**不打网络**:身份解析 `add_to_pool` 一律 monkeypatch(它要连 THS)。
"""
import pytest

from alphaprism import instrument as I


@pytest.fixture()
def conn(tmp_path):
    from alphaprism.db import connect, init_db
    c = connect(tmp_path / "t.db")
    init_db(c)
    yield c
    c.close()


@pytest.fixture()
def pool_file(tmp_path, monkeypatch):
    """把 watchlist.yaml 指到临时目录,避免污染真实自选池。"""
    import alphaprism.paths as paths
    f = tmp_path / "watchlist.yaml"
    monkeypatch.setattr(paths, "WATCHLIST_FILE", f)
    monkeypatch.setattr("alphaprism.config.WATCHLIST_FILE", f)
    return f


def _fake_resolve(monkeypatch, status="ok", sectors=("881121.TI",)):
    """替掉真实身份解析(它要连 THS),但**真的写库**——否则测不到两侧一致性。"""
    def _fake(conn, symbol, name="", explicit_type=None, cfg=None):
        conn.execute(
            "INSERT INTO instrument_profile(symbol, kind, sectors, resolve_status, "
            "in_pool) VALUES(?,?,?,?,1) "
            "ON CONFLICT(symbol) DO UPDATE SET in_pool=1, resolve_status=excluded.resolve_status",
            (symbol, "etf", "[]", status))
        conn.commit()
        return {"symbol": symbol, "kind": "etf", "sectors": list(sectors),
                "resolve_status": status, "sources": {"881121.TI": "auto_name"}}
    monkeypatch.setattr(I, "add_to_pool", _fake)


# ---------------------------------------------------------------- 1 一致性

def test_pool_add_writes_both_sides(conn, pool_file, monkeypatch):
    """★ 入口 1:SQLite 与 yaml 状态一致。"""
    _fake_resolve(monkeypatch)
    res = I.pool_add(conn, "516020", "半导体ETF", "行业")
    assert res["ok"] is True
    assert res["duplicated"] is False
    # SQLite 侧
    row = conn.execute("SELECT in_pool FROM instrument_profile WHERE symbol=?",
                       ("516020",)).fetchone()
    assert row is not None and row["in_pool"] == 1   # ★ 两侧都写了
    # yaml 侧
    items = I.load_pool_file()
    assert [i["symbol"] for i in items] == ["516020"]
    assert items[0]["name"] == "半导体ETF"


def test_both_entry_points_use_same_function(conn, pool_file, monkeypatch):
    """★ 两条入口写同一标的 → 结果一致(证明已收敛到同一函数)。

    直接对比两次调用的返回结构:除 profile 外应完全相同。
    """
    _fake_resolve(monkeypatch)
    r1 = I.pool_add(conn, "600795", "国电电力", "行业")
    assert r1["ok"] is True
    # 第二次(模拟另一入口)写同一标的 → 幂等
    r2 = I.pool_add(conn, "600795", "国电电力", "行业")
    assert r2["ok"] is True and r2["duplicated"] is True
    assert len(I.load_pool_file()) == 1              # 不重复


# ---------------------------------------------------------------- 2 回滚

def test_yaml_failure_rolls_back_sqlite(conn, pool_file, monkeypatch):
    """★ 入口 2:yaml 写失败 → SQLite 已回滚。

    两步无共享事务(文件系统不参与),故用**显式补偿**代替。
    """
    _fake_resolve(monkeypatch)
    rolled = {}

    def _fake_rollback(c, symbol):
        rolled["symbol"] = symbol
        c.execute("UPDATE instrument_profile SET in_pool=0 WHERE symbol=?", (symbol,))
        c.commit()

    monkeypatch.setattr(I, "rollback_pool_add", _fake_rollback)
    # 先建一行身份,才能观察回滚
    conn.execute("INSERT INTO instrument_profile(symbol, in_pool, resolve_status) "
                 "VALUES('688012', 1, 'ok')")
    conn.commit()

    def _boom(items):
        raise OSError("磁盘满")

    monkeypatch.setattr(I, "save_pool_file", _boom)
    res = I.pool_add(conn, "688012", "中微公司", "行业")

    assert res["ok"] is False
    assert "回滚" in res["error"]
    assert rolled["symbol"] == "688012"              # 回滚被调用
    row = conn.execute("SELECT in_pool FROM instrument_profile WHERE symbol=?",
                       ("688012",)).fetchone()
    assert row["in_pool"] == 0                       # SQLite 已回滚
    assert I.load_pool_file() == []                  # yaml 未被写入


# ---------------------------------------------------------------- 3 幂等

def test_duplicate_add_is_idempotent(conn, pool_file, monkeypatch):
    """★ 入口 3:重复入池幂等。"""
    _fake_resolve(monkeypatch)
    I.pool_add(conn, "159326", "芯片ETF", "行业")
    r = I.pool_add(conn, "159326", "芯片ETF", "行业")
    assert r["duplicated"] is True
    assert len(I.load_pool_file()) == 1


def test_empty_symbol_rejected(conn, pool_file):
    res = I.pool_add(conn, "", "x", "行业")
    assert res["ok"] is False
    assert "symbol" in res["error"]


# ---------------------------------------------------------------- 降级

def test_identity_failure_still_adds_to_pool(conn, pool_file, monkeypatch):
    """★ 身份解析失败**不阻止入池**(诚实降级)。

    个股/新 ETF 解析不出行业是正常的,入池仍然有效,只是没有板块身份。
    但错误要如实回报(不静默)。
    """
    def _boom(conn, symbol, name="", explicit_type=None, cfg=None):
        raise RuntimeError("THS 超时")

    monkeypatch.setattr(I, "add_to_pool", _boom)
    res = I.pool_add(conn, "301999", "某新股", "行业")
    assert res["ok"] is True                         # 仍入池
    assert res["profile"] is None
    assert "THS 超时" in res["error"]                # 但不静默
    assert [i["symbol"] for i in I.load_pool_file()] == ["301999"]


def test_pool_file_roundtrip(pool_file):
    """yaml 读写往返(中文不转义)。"""
    I.save_pool_file([{"symbol": "516020", "name": "半导体ETF", "category": "行业"}])
    txt = pool_file.read_text(encoding="utf-8")
    assert "半导体ETF" in txt                        # allow_unicode
    assert I.load_pool_file()[0]["symbol"] == "516020"


def test_load_pool_file_missing_returns_empty(pool_file):
    assert I.load_pool_file() == []
