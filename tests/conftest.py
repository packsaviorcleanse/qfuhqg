# free signals: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""pytest 全局 conftest。

DSH 沙箱兼容补丁(2026-09-05):pytest 的 session-finish 钩子
cleanup_dead_symlinks(basetemp) 在沙箱下对 basetemp 的 iterdir 报
PermissionError(WinError 5),导致整个 session 崩在收尾阶段、
测试汇总输出丢失(用例本身全部正常跑完)。该钩子只做"清理失效
symlink"的目录卫生,与测试语义无关——置空之。
"""
import _pytest.pathlib as _pp
import _pytest.tmpdir as _td
import pathlib as _pl

_pp.cleanup_dead_symlinks = lambda _root: None
# tmpdir.py 是 from-import 绑定,必须同时补丁其命名空间
_td.cleanup_dead_symlinks = lambda _root: None

# DSH Windows 沙箱把 mkdir(mode=0o700) 映射成限制性 DACL,随后连属主都
# 无法 iterdir 该目录(pytest 自建 basetemp 正是 0o700)。测试进程内统一
# 按默认 0o777 创建,绕开该映射;与测试语义无关。
_orig_mkdir = _pl.Path.mkdir


def _mkdir_777(self, mode=0o777, parents=False, exist_ok=False):
    return _orig_mkdir(self, mode=0o777, parents=parents, exist_ok=exist_ok)


_pl.Path.mkdir = _mkdir_777


# ---------------------------------------------------------------- 生产库隔离
# 2026-09-24(P0 实测):pytest 会**直接读写真实生产库**。原因是若干生产代码路径
# 调用 `connect()` / `init_db(conn)` 时走默认库(db.DEFAULT_DB → data/alphaprism.db)。
# 实测:一轮全量 pytest 有 21 处调用触碰生产库,并在生产库建出了空表 news_raw
# (数据未被改动,但 schema 被改了——这是真实副作用)。
#
# 修法:autouse 夹具把 `db.DEFAULT_DB` 指到临时目录。
# ⚠️ 前提:`db.connect()` 的默认值必须**在调用时解析**(已改);
#    若写成参数默认值 `def connect(db_path=DEFAULT_DB)`,导入时就绑定了,夹具无效。
import pytest as _pytest


@_pytest.fixture(autouse=True)
def _isolate_production_db(tmp_path_factory, monkeypatch):
    """把所有「默认库」访问重定向到临时库,防止测试污染生产数据。"""
    from alphaprism import db as _db

    tmp_db = tmp_path_factory.mktemp("prod_isolated") / "alphaprism.db"
    monkeypatch.setattr(_db, "DEFAULT_DB", tmp_db, raising=False)
    yield tmp_db
