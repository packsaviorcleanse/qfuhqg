# -*- coding: utf-8 -*-
"""端口预检的回归测试(2026-09-25 实测驱动)。

## 为什么有这组测试

用户双击 `启动行情页.bat` 却看到了**另一个 worktree** 的页面(策略 tab 而非数据 tab)。

根因(已实测证明):Windows 上 `SO_REUSEADDR` 允许第二个 socket 绑同一地址,
而 Werkzeug 的 `BaseWSGIServer.allow_reuse_address = True`
→ 两个 Flask 能**同时**绑 8765、**都不报错**,连接由**先绑的**接走。
于是 A 的 bat "启动成功"、浏览器却打开了 B 的页面。

这组测试锁死:
  ① `_port_free` 用**不设 SO_REUSEADDR** 的 bind 探测 —— 能可靠报出占用;
  ② 端口被占时 `main()` **拒绝启动**(非零退出)且**不打开浏览器**;
  ③ `ALPHAPRISM_WEB_PORT_STRICT=0` 时顺延到下一个空闲端口。
"""
from __future__ import annotations

import socket

import pytest

from alphaprism.web import app as W


@pytest.fixture
def held_port():
    """占住一个端口(带 SO_REUSEADDR —— 与真实 Werkzeug 一致),用完释放。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.listen(5)
    yield port
    s.close()


@pytest.fixture
def free_port():
    """拿一个当前空闲的端口号(立刻释放,存在轻微竞态但可接受)。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# ================================================================ ① 探测可靠性

def test_port_free_true_when_nothing_bound(free_port):
    assert W._port_free(free_port) is True


def test_port_free_false_when_holder_uses_reuseaddr(held_port):
    """★ 核心:占位者**带 SO_REUSEADDR**(真实 Flask 的样子)也必须探出来。

    这正是原 bug 的要害 —— 若探测自己也设 `SO_REUSEADDR`,
    Windows 会允许重复绑定,探测**永远返回"空闲"**,完全失效。
    """
    assert W._port_free(held_port) is False


def test_port_free_does_not_set_reuseaddr(monkeypatch):
    """锁死实现细节:探测 socket **不得**设 SO_REUSEADDR。

    用 spy 记录 setsockopt 调用 —— 这是防止有人"顺手优化"成
    `SO_REUSEADDR` 从而让整个预检静默失效。
    """
    calls: list = []
    real_setsockopt = socket.socket.setsockopt

    def spy(self, level, optname, value):
        calls.append((level, optname))
        return real_setsockopt(self, level, optname, value)

    monkeypatch.setattr(socket.socket, "setsockopt", spy)
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()

    W._port_free(port)
    assert (socket.SOL_SOCKET, socket.SO_REUSEADDR) not in calls, \
        "探测 socket 设了 SO_REUSEADDR → 在 Windows 上会永远探测成功"


def test_port_free_returns_true_after_holder_releases():
    """占位者一释放,同一个端口应立刻可再绑(无 TIME_WAIT 干扰)。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.listen(5)
    assert W._port_free(port) is False
    s.close()
    assert W._port_free(port) is True


# ================================================================ ② 顺延

def test_pick_port_returns_start_when_free(free_port):
    assert W._pick_port(free_port) == free_port


def test_pick_port_skips_held_port(held_port):
    """被占则顺延 —— 且顺延到的端口**确实空闲**。"""
    got = W._pick_port(held_port)
    assert got is not None and got != held_port
    assert W._port_free(got)


def test_pick_port_returns_none_when_all_held():
    """整个探测范围都被占 → 返回 None(让调用方明确失败,不静默乱选)。"""
    socks = []
    try:
        base = None
        for _ in range(W.PORT_SCAN_SPAN):
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("127.0.0.1", 0))
            p = s.getsockname()[1]
            s.listen(5)
            socks.append((s, p))
        socks.sort(key=lambda x: x[1])
        # 找一个连续段
        for i in range(len(socks) - W.PORT_SCAN_SPAN + 1):
            seg = [p for _, p in socks[i:i + W.PORT_SCAN_SPAN]]
            if seg == list(range(seg[0], seg[0] + W.PORT_SCAN_SPAN)):
                base = seg[0]
                break
        if base is None:
            pytest.skip("没占到连续端口段(环境限制),跳过")
        assert W._pick_port(base) is None
    finally:
        for s, _ in socks:
            s.close()


# ================================================================ ③ main() 行为

class _Boom(Exception):
    """用来在 `app.run` 处截断,避免测试真的起服务。"""


class _FakeApp:
    """替身:记录 `run` 收到的端口后抛 `_Boom` 截断。"""

    def run(self, *a, **kw):
        raise _Boom(kw.get("port"))


def _no_browser(monkeypatch) -> list:
    """拦掉 `webbrowser.open`,返回记录列表。

    ⚠️ `main()` 是 `threading.Timer(1.2, ...)` **延迟**打开的 —— 直接把
    `Timer` 换成立即执行的替身,否则断言时定时器还没触发(`opened == []`)。
    顺带断言延迟值,把"等服务就绪再开"这个契约也锁住。
    """
    opened: list = []
    import threading
    import webbrowser

    monkeypatch.setattr(webbrowser, "open", lambda url, *a, **k: opened.append(url))

    class _NowTimer:
        def __init__(self, interval, fn, *a, **k):
            assert 0 < interval <= 5, f"延迟应短(等服务就绪),实际 {interval}"
            self._fn = fn

        def start(self):
            self._fn()

    monkeypatch.setattr(threading, "Timer", _NowTimer)
    return opened


def test_main_refuses_to_start_when_port_taken(held_port, monkeypatch):
    """★ 端口被占 → 非零退出,**绝不打开浏览器**,**且不建 app**。

    修复前:`app.run` 不报错(Werkzeug 允许重复绑定),浏览器照开 →
    用户被送到**别人的**页面。这是本次 bug 的核心可观测行为。
    """
    monkeypatch.setenv("ALPHAPRISM_WEB_PORT", str(held_port))
    monkeypatch.delenv("ALPHAPRISM_WEB_PORT_STRICT", raising=False)
    monkeypatch.setattr(W, "create_app",
                        lambda: pytest.fail("端口不满足就不该建 app"))
    opened = _no_browser(monkeypatch)

    with pytest.raises(SystemExit) as ei:
        W.main()
    assert ei.value.code not in (0, None), "必须非零退出"
    assert opened == [], "端口冲突时不该打开浏览器"


def test_main_auto_advances_when_strict_disabled(held_port, monkeypatch):
    """`STRICT=0` → 顺延到下一个空闲端口,并把浏览器指向**实际**端口。"""
    monkeypatch.setenv("ALPHAPRISM_WEB_PORT", str(held_port))
    monkeypatch.setenv("ALPHAPRISM_WEB_PORT_STRICT", "0")
    monkeypatch.setattr(W, "create_app", _FakeApp)
    opened = _no_browser(monkeypatch)

    with pytest.raises(_Boom) as ei:
        W.main()
    got = ei.value.args[0]
    assert got != held_port, "不该还用被占的端口"
    assert got > held_port
    assert W._port_free(got)
    assert opened == [f"http://127.0.0.1:{got}"], \
        f"浏览器应指向实际端口,实际 {opened}"


def test_main_uses_requested_port_when_free(free_port, monkeypatch):
    """端口空闲时行为不变(向后兼容)。"""
    monkeypatch.setenv("ALPHAPRISM_WEB_PORT", str(free_port))
    monkeypatch.delenv("ALPHAPRISM_WEB_PORT_STRICT", raising=False)
    monkeypatch.setattr(W, "create_app", _FakeApp)
    _no_browser(monkeypatch)

    with pytest.raises(_Boom) as ei:
        W.main()
    assert ei.value.args[0] == free_port
