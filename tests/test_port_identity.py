# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""端口身份守卫的回归测试(2026-09-26)。

## 为什么有这组测试

Windows 上 `SO_REUSEADDR` 允许**第二个** socket 绑同一地址,而 Werkzeug 的
`BaseWSGIServer.allow_reuse_address = True` → 两个 Flask 能**同时**绑同一端口
且**都不报错**,连接由**先绑的**那个接走。由此产生两个同类故障:

1. 双击 `启动行情页.bat` 却看到**另一个 worktree** 的页面;
2. `floatpanel._ensure_web()` 只看 HTTP 200 → **复用别人的服务**,
   悬浮面板里显示别人的数据且毫无提示。

修法:让服务暴露 `/api/identity`(含 `app` + 本安装的 `root`),
客户端据此把端口分为 `free` / `own` / `foreign` / `unknown`,
**只有 `own` 才复用**;`foreign` 与 `unknown` 一律不复用(安全默认)。

这组测试锁死:
  ① `/api/identity` 真的返回身份,且 `root` 指向本仓库;
  ② `classify()` 四态判定正确(含"占位但不认身份"→ `unknown`);
  ③ `_ensure_web()` 对**别人的**服务**绝不复用**,而是顺延;
  ④ `_ensure_web()` 对本目录的服务**会**复用(不重复起服务);
  ⑤ `main()` 认身份:自己的服务 → 直接开浏览器;别人的 → 拒绝/顺延。
"""
from __future__ import annotations

import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from alphaprism.web import portguard as PG


# ================================================================ 测试替身

def _free_port() -> int:
    """拿一个当前空闲的端口号(立刻释放,存在轻微竞态但可接受)。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _IdentityHandler(BaseHTTPRequestHandler):
    """极小 HTTP 服务:只应答身份端点,用来扮演"别人的服务"。"""

    payload: dict = {}
    status: int = 200
    raw_body: bytes | None = None
    content_type: str = "application/json"

    def do_GET(self):  # noqa: N802
        if self.path != PG.IDENTITY_PATH:
            self.send_response(404)
            self.end_headers()
            return
        body = self.raw_body
        if body is None:
            body = json.dumps(self.payload).encode("utf-8")
        self.send_response(self.status)
        self.send_header("Content-Type", self.content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):  # 静音
        pass


class _FakeServer:
    """在后台线程里跑一个极小的 HTTP 服务(带 SO_REUSEADDR,模拟真实 Flask)。"""

    def __init__(self, payload=None, status=200, raw_body=None, content_type="application/json"):
        handler = type("_H", (_IdentityHandler,), {
            "payload": payload or {}, "status": status,
            "raw_body": raw_body, "content_type": content_type,
        })
        self._srv = HTTPServer(("127.0.0.1", 0), handler)
        self.port = self._srv.server_address[1]
        self._t = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._t.start()

    def close(self):
        self._srv.shutdown()
        self._srv.server_close()
        self._t.join(timeout=3)


@pytest.fixture
def foreign_server():
    """扮演**另一个 worktree** 的服务:身份是别的根路径。"""
    srv = _FakeServer(payload={"ok": True, "app": PG.APP_ID,
                               "root": r"e:\agentprojects\alphaprism-web-nl2strat",
                               "root_display": r"E:\AgentProjects\AlphaPrism-web-nl2strat",
                               "pid": 4242})
    yield srv
    srv.close()


@pytest.fixture
def own_server():
    """扮演**本目录**的服务:root 与本仓库一致。"""
    srv = _FakeServer(payload=PG.identity_payload())
    yield srv
    srv.close()


@pytest.fixture
def silent_server():
    """占着端口但**不是**本项目服务(任何路径都 404)。"""
    srv = _FakeServer(payload={}, status=404)
    yield srv
    srv.close()


# ================================================================ ① 身份端点

def test_identity_payload_marks_this_repo():
    p = PG.identity_payload()
    assert p["app"] == PG.APP_ID
    assert p["root"] == PG.own_root_key()
    assert p["ok"] is True


def test_real_app_serves_identity():
    """真 Flask app 必须暴露 /api/identity(否则客户端认不出身份)。"""
    from alphaprism.web.app import create_app

    r = create_app().test_client().get(PG.IDENTITY_PATH)
    assert r.status_code == 200
    d = r.get_json()
    assert d["app"] == PG.APP_ID
    assert PG.is_own_identity(d) is True


def test_is_own_identity_rejects_other_root():
    assert PG.is_own_identity({"app": PG.APP_ID, "root": r"e:\other\repo"}) is False


def test_is_own_identity_rejects_wrong_app():
    assert PG.is_own_identity({"app": "someone-else", "root": PG.own_root_key()}) is False


@pytest.mark.parametrize("bad", [None, {}, {"app": PG.APP_ID}, {"root": PG.own_root_key()},
                                 {"app": PG.APP_ID, "root": ""},
                                 {"app": PG.APP_ID, "root": 123}])
def test_is_own_identity_rejects_malformed(bad):
    """残缺/异型响应一律**不**认(安全默认:认不出就不信)。"""
    assert PG.is_own_identity(bad) is False


# ================================================================ ② classify 四态

def test_classify_free():
    assert PG.classify(_free_port()) == PG.STATE_FREE


def test_classify_own(own_server):
    assert PG.classify(own_server.port) == PG.STATE_OWN


def test_classify_foreign(foreign_server):
    """★ 核心:端口上是**别人**的服务 → foreign(不是"可用")。"""
    assert PG.classify(foreign_server.port) == PG.STATE_FOREIGN


def test_classify_unknown_when_not_our_app(silent_server):
    """★ 占着端口但不是本项目服务 → unknown(**绝不能被当成 free/own**)。"""
    assert PG.classify(silent_server.port) == PG.STATE_UNKNOWN


def test_classify_unknown_on_garbage_body():
    """返回 200 但内容不是 JSON → unknown(不能因为 200 就认亲)。"""
    srv = _FakeServer(raw_body=b"<html>not json</html>", content_type="text/html")
    try:
        assert PG.classify(srv.port) == PG.STATE_UNKNOWN
    finally:
        srv.close()


def test_classify_unknown_on_json_without_app_marker():
    """返回 JSON 但**没有身份标记** → unknown(认不出,别乱猜成 foreign)。"""
    srv = _FakeServer(payload={"hello": "world"})
    try:
        assert PG.classify(srv.port) == PG.STATE_UNKNOWN
    finally:
        srv.close()


def test_classify_foreign_on_different_app():
    """有身份标记但是**别的应用** → foreign(确证)。"""
    srv = _FakeServer(payload={"app": "some-other-tool", "root": "x"})
    try:
        assert PG.classify(srv.port) == PG.STATE_FOREIGN
    finally:
        srv.close()


@pytest.mark.parametrize("data,expect", [
    ({"app": PG.APP_ID, "root": r"e:\other"}, PG.STATE_FOREIGN),
    ({"app": "other-tool", "root": "x"}, PG.STATE_FOREIGN),
    ({"hello": "world"}, PG.STATE_UNKNOWN),
    ({"app": PG.APP_ID}, PG.STATE_UNKNOWN),
    ({"app": PG.APP_ID, "root": ""}, PG.STATE_UNKNOWN),
    ({"root": PG.own_root_key()}, PG.STATE_UNKNOWN),
    (None, PG.STATE_UNKNOWN),
    ("nope", PG.STATE_UNKNOWN),
])
def test_identify_matrix(data, expect):
    """identify() 的判定矩阵:foreign 必须**确证**,否则 unknown。"""
    assert PG.identify(data) == expect


def test_probe_identity_returns_none_when_nothing_listening():
    assert PG.probe_identity(_free_port()) is None


def test_describe_mentions_other_root(foreign_server):
    d = PG.describe(foreign_server.port, PG.STATE_FOREIGN,
                    PG.probe_identity(foreign_server.port))
    assert "别的" in d and "nl2strat" in d


# ================================================================ ③ _ensure_web 绝不复用别人的

def test_ensure_web_does_not_reuse_foreign(foreign_server, monkeypatch):
    """★ 最核心的回归:端口上是别人的服务时,**必须顺延**,不能复用。

    修复前 `_is_up(url)` 返回 True → 直接 return,**复用别人的服务** ——
    悬浮面板里显示的就是另一个 worktree 的数据。
    """
    from alphaprism.planner import floatpanel as FP

    started: list[int] = []

    class _FakeApp:
        def run(self, *a, **kw):
            started.append(kw["port"])
            # 立刻"就绪":让 _ensure_web 的等待循环能返回
            threading.Thread(target=lambda: None, daemon=True).start()

    monkeypatch.setattr("alphaprism.web.app.create_app", lambda: _FakeApp())

    # 让"就绪"判定在顺延端口上成立:模拟自己的服务起来后身份可辨
    def fake_classify(port, *a, **k):
        if port == foreign_server.port:
            return PG.STATE_FOREIGN
        return PG.STATE_OWN if port in started else PG.STATE_FREE

    monkeypatch.setattr(PG, "classify", fake_classify)
    monkeypatch.setattr(FP, "time", type("T", (), {"time": staticmethod(lambda: 0.0),
                                                   "sleep": staticmethod(lambda s: None)}))

    got = FP._ensure_web(foreign_server.port)
    assert got != foreign_server.port, "绝不能复用别人的服务"
    assert got > foreign_server.port
    assert started == [got], f"应在顺延端口起自己的服务,实际 {started}"


def test_ensure_web_reuses_own(own_server, monkeypatch):
    """端口上是**本目录**的服务 → 复用(不重复起服务)。"""
    from alphaprism.planner import floatpanel as FP

    monkeypatch.setattr("alphaprism.web.app.create_app",
                        lambda: pytest.fail("本目录服务已在跑,不该再建 app"))
    assert FP._ensure_web(own_server.port) == own_server.port


def test_ensure_web_starts_when_free(monkeypatch):
    """端口空闲 → 起自己的服务,并返回该端口。"""
    from alphaprism.planner import floatpanel as FP

    port = _free_port()
    started: list[int] = []

    class _FakeApp:
        def run(self, *a, **kw):
            started.append(kw["port"])

    monkeypatch.setattr("alphaprism.web.app.create_app", lambda: _FakeApp())
    monkeypatch.setattr(PG, "classify",
                        lambda p, *a, **k: PG.STATE_OWN if p in started else PG.STATE_FREE)

    assert FP._ensure_web(port) == port
    assert started == [port]


def test_ensure_web_raises_when_no_port_available(foreign_server, monkeypatch):
    """端口被别人的服务占着,且整个顺延范围也满 → 明确报错(不静默乱来)。"""
    from alphaprism.planner import floatpanel as FP

    monkeypatch.setattr(PG, "pick_port", lambda *a, **k: None)
    with pytest.raises(RuntimeError) as ei:
        FP._ensure_web(foreign_server.port)
    assert "无法启动" in str(ei.value)


# ================================================================ ④ main() 认身份

class _Boom(Exception):
    pass


class _FakeAppRun:
    def run(self, *a, **kw):
        raise _Boom(kw.get("port"))


def _no_browser(monkeypatch) -> list:
    """拦掉 `webbrowser.open`,返回记录列表。

    ⚠️ `main()` 用 `threading.Timer(1.2, ...)` **延迟**打开浏览器 ——
    必须把 `Timer` 换成立即执行的替身,否则断言时定时器还没触发
    (`opened == []` 的假失败)。顺带锁住"延迟值应很短"这个契约。
    """
    import threading
    import webbrowser

    opened: list = []
    monkeypatch.setattr(webbrowser, "open", lambda url, *a, **k: opened.append(url))

    class _NowTimer:
        def __init__(self, interval, fn, *a, **k):
            assert 0 < interval <= 5, f"延迟应短(等服务就绪),实际 {interval}"
            self._fn = fn

        def start(self):
            self._fn()

    monkeypatch.setattr(threading, "Timer", _NowTimer)
    return opened


def test_main_reuses_own_service_without_restarting(own_server, monkeypatch):
    """端口上是**本目录**的服务 → 直接开浏览器,**不再起一个**(重复绑定无意义)。"""
    from alphaprism.web import app as W

    monkeypatch.setenv("ALPHAPRISM_WEB_PORT", str(own_server.port))
    monkeypatch.delenv("ALPHAPRISM_WEB_PORT_STRICT", raising=False)
    monkeypatch.setattr(W, "create_app", lambda: pytest.fail("不该重复建 app"))
    opened = _no_browser(monkeypatch)

    W.main()                       # 正常返回(不 raise SystemExit)
    assert opened == [f"http://127.0.0.1:{own_server.port}"]


def test_main_refuses_foreign_service(foreign_server, monkeypatch):
    """★ 端口上是**别人**的服务 → 非零退出,不建 app,不开浏览器。"""
    from alphaprism.web import app as W

    monkeypatch.setenv("ALPHAPRISM_WEB_PORT", str(foreign_server.port))
    monkeypatch.delenv("ALPHAPRISM_WEB_PORT_STRICT", raising=False)
    monkeypatch.setattr(W, "create_app", lambda: pytest.fail("不该建 app"))
    opened = _no_browser(monkeypatch)

    with pytest.raises(SystemExit) as ei:
        W.main()
    assert ei.value.code not in (0, None)
    assert opened == []


def test_main_advances_past_foreign_when_not_strict(foreign_server, monkeypatch):
    """`STRICT=0` → 绕过别人的服务,顺延到空闲端口并把浏览器指向**实际**端口。"""
    from alphaprism.web import app as W

    monkeypatch.setenv("ALPHAPRISM_WEB_PORT", str(foreign_server.port))
    monkeypatch.setenv("ALPHAPRISM_WEB_PORT_STRICT", "0")
    monkeypatch.setattr(W, "create_app", _FakeAppRun)
    opened = _no_browser(monkeypatch)

    with pytest.raises(_Boom) as ei:
        W.main()
    got = ei.value.args[0]
    assert got != foreign_server.port and got > foreign_server.port
    assert PG.port_free(got)
    assert opened == [f"http://127.0.0.1:{got}"]
