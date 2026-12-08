# free signals: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""测试隔离回归:防止 pytest 再次写进生产库。

**背景(2026-09-24 P0 实测)**:若干生产代码路径调用 `connect()` / `init_db(conn)`
时走默认库(`db.DEFAULT_DB` → `data/alphaprism.db`)。一轮全量 pytest 有 **21 处**
调用触碰生产库,并在生产库**建出了空表 `news_raw`**——数据未改动,但 schema 被改了。

根因是 `def connect(db_path=DEFAULT_DB)` 把默认值**在导入时绑定**,测试无法重定向。
已改为调用时解析,并在 `tests/conftest.py` 加 autouse 夹具把 `DEFAULT_DB` 指向临时库。

这组测试锁住这两点,避免回归。
"""
from alphaprism import db


def test_connect_default_is_resolved_at_call_time(monkeypatch, tmp_path):
    """★ `connect()` 的默认路径必须**在调用时**解析,不能在导入时绑定。

    若写成参数默认值,`monkeypatch.setattr(db, "DEFAULT_DB", ...)` 将无效,
    测试会静默写进真实库。
    """
    target = tmp_path / "redirected.db"
    monkeypatch.setattr(db, "DEFAULT_DB", target)
    conn = db.connect()                       # 无参调用
    try:
        conn.execute("CREATE TABLE probe(x)")
        conn.commit()
    finally:
        conn.close()
    assert target.exists(), "connect() 未使用被重定向的 DEFAULT_DB(默认值被导入时绑定了)"


def test_connect_explicit_path_still_wins(tmp_path):
    """显式传路径时不受 DEFAULT_DB 影响。"""
    p = tmp_path / "explicit.db"
    conn = db.connect(p)
    conn.close()
    assert p.exists()


def test_env_var_redirects_default_db(monkeypatch, tmp_path):
    """★ `ALPHAPRISM_DB` 必须能重定向默认库(给临时脚本/冒烟验证的安全通道)。

    **背景(2026-09-25 再次踩到同类坑)**:一次"只是想看看看板接口通不通"的脚本
    直接对生产库跑 `init_db()`,在生产库建出 **7 张空表** + `pre_state` 加 4 列
    (逐表核对:数据零改动,但 schema 被提前改)。pytest 有隔离夹具,临时脚本没有 ——
    故补这个开关,让"不碰生产库"对脚本也成立。
    """
    target = tmp_path / "env.db"
    monkeypatch.setenv("ALPHAPRISM_DB", str(target))
    conn = db.connect()
    try:
        conn.execute("CREATE TABLE probe(x)")
        conn.commit()
    finally:
        conn.close()
    assert target.exists(), "ALPHAPRISM_DB 未生效"


def test_env_var_loses_to_explicit_path(monkeypatch, tmp_path):
    """显式传路径 > 环境变量(调用方的意图最明确)。"""
    monkeypatch.setenv("ALPHAPRISM_DB", str(tmp_path / "env.db"))
    p = tmp_path / "explicit.db"
    db.connect(p).close()
    assert p.exists() and not (tmp_path / "env.db").exists()


def test_autouse_fixture_redirects_default_db():
    """★ conftest 的 autouse 夹具必须已生效:`DEFAULT_DB` 不在 repo 的 data/ 下。"""
    from alphaprism.paths import _REPO_ROOT
    prod = (_REPO_ROOT / "data" / "alphaprism.db").resolve()
    assert db.DEFAULT_DB.resolve() != prod, (
        "测试期 DEFAULT_DB 仍指向生产库 —— conftest 的隔离夹具失效")


def test_init_db_on_redirected_path_creates_news_raw(monkeypatch, tmp_path):
    """在重定向的库上 init_db → 新表建在临时库,不碰生产库。"""
    target = tmp_path / "t.db"
    monkeypatch.setattr(db, "DEFAULT_DB", target)
    conn = db.connect()
    try:
        db.init_db(conn)
        tables = {r["name"] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    assert "news_raw" in tables
    assert target.exists()
