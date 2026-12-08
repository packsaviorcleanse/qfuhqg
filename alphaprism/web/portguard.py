# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
# -*- coding: utf-8 -*-
"""端口守卫:区分「本目录的服务」与「别人的服务」。

## 为什么需要这个模块

Windows 上 `SO_REUSEADDR` 允许**第二个** socket 绑同一地址,而 Werkzeug 的
`BaseWSGIServer.allow_reuse_address = True` → **两个 Flask 能同时绑同一端口且
都不报错**,连接由**先绑的**那个接走。

这带来两个同类故障:

1. **双击 `启动行情页.bat` 却看到别人的页面** —— 本服务"启动成功"、浏览器打开
   的却是先绑那个 worktree 的页面(实测:策略 tab 而非数据 tab)。
2. **悬浮面板复用了别人的服务** —— `floatpanel._ensure_web()` 原来只用
   `_is_up(url)`(HTTP 200)判断"服务在不在"。只要端口上**任何**返回 200 的
   服务存在,它就**直接复用**,于是面板窗口里显示的是**别的 worktree** 的页面。
   更糟的是它连"这不是我的服务"都不会察觉。

## 修法:认身份,而不是"看有没有 200"

本模块给 Web 应用一个身份端点 `/api/identity`,返回:

    {"ok": true, "app": "alphaprism-web", "root": "<仓库根路径规范化>", ...}

客户端据此把端口分成四态:

| 状态 | 含义 | 该怎么办 |
|---|---|---|
| `free`    | 没人绑 | 可以自己起服务 |
| `own`     | 是**本目录**的服务 | 复用(这正是想要的结果) |
| `foreign` | 是**别人**的服务(身份不符) | **绝不复用**,顺延或拒绝 |
| `unknown` | 被占但认不出身份(非 HTTP / 无该端点 / 超时) | 同样**绝不复用**(安全默认) |

`foreign` 与 `unknown` 都不复用 —— 宁可多起一个服务,也不显示别人的页面。

> 注意 `unknown` 这一态是**安全默认**的关键:别的 worktree 若没有这个端点
> (返回 404),会被判为 `unknown` 而非误判成"可用"。

## 为什么不复用 `web/app.py` 里的 `_port_free`

`web/app.py` 会拉起 Config / fetchers 等重依赖;本模块**只依赖标准库**,
让 `floatpanel` 能轻量导入(且便于单测)。
"""
from __future__ import annotations

import json
import os
import socket
import urllib.error
import urllib.request
from pathlib import Path

#: 默认端口(冷门端口,避开 5000 等常用默认端口)
DEFAULT_PORT = 8765

#: 端口被占时自动顺延的探测范围
PORT_SCAN_SPAN = 20

#: 身份端点路径
IDENTITY_PATH = "/api/identity"

#: 应用标识(用于识别"这是不是本项目的服务")
APP_ID = "alphaprism-web"

#: 端口状态
STATE_FREE = "free"
STATE_OWN = "own"
STATE_FOREIGN = "foreign"
STATE_UNKNOWN = "unknown"


def repo_root() -> Path:
    """本安装的仓库根(= `alphaprism/` 的上一级)。

    这是身份的**判别依据**:不同 worktree 的根路径不同,
    所以 A(`AlphaPrism`)与 B(`AlphaPrism-web-nl2strat`)天然区分开。
    """
    return Path(__file__).resolve().parents[2]


def own_root_key() -> str:
    """本安装的根路径规范化串(Windows 大小写不敏感,统一小写)。"""
    return os.path.normcase(str(repo_root()))


def identity_payload() -> dict:
    """`/api/identity` 的响应体。"""
    return {
        "ok": True,
        "app": APP_ID,
        "root": own_root_key(),
        "root_display": str(repo_root()),
        "pid": os.getpid(),
    }


def port_free(port: int, host: str = "127.0.0.1") -> bool:
    """端口是否可独占绑定。

    ⚠️ **刻意不设 `SO_REUSEADDR`**:Windows 上它允许第二个 socket 绑同一地址,
    而 Werkzeug 的 `BaseWSGIServer.allow_reuse_address = True`
    → 两个 Flask 能**同时**绑同一端口且**都不报错**,连接归**先绑的**那个。
    实测:那样探测"永远成功",完全探不出占用。
    不设时第二个绑定会抛 `OSError(10048)`,才能可靠判定。
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind((host, port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def pick_port(start: int, span: int = PORT_SCAN_SPAN,
              host: str = "127.0.0.1") -> int | None:
    """从 `start` 起找第一个空闲端口;都占则返回 None。"""
    for p in range(start, start + span):
        if port_free(p, host):
            return p
    return None


def probe_identity(port: int, timeout: float = 0.6,
                   host: str = "127.0.0.1") -> dict | None:
    """向端口上的服务询问身份;认不出则返回 None。

    返回 None 的情形:连不上 / 非 HTTP / 无该端点(404) / 响应非 JSON / 超时。
    这些都是"**不知道是谁**",调用方应一律按不可复用处理。
    """
    url = f"http://{host}:{port}{IDENTITY_PATH}"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            raw = resp.read(4096)
    except (urllib.error.URLError, OSError, ValueError):
        return None
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def identify(data: dict | None) -> str:
    """把身份响应归类为 `own` / `foreign` / `unknown`。

    **`foreign` 要求确证**,不能"JSON 解得出但不是我的"就算:
      · 有 `app` 且 != 本应用            → foreign(确证是别的应用)
      · 有 `app` == 本应用但 `root` 不同  → foreign(确证是别的 worktree)
      · **没有 `app` 字段**               → unknown(认不出,别乱猜)
      · `app` 对但 `root` 缺失/异型       → unknown(无法确认是本目录)

    `foreign` 与 `unknown` 在**行为上都不复用**,区别只在给用户的提示是否准确
    (说"别人的服务"却其实只是认不出,会误导排查方向)。
    """
    if not isinstance(data, dict):
        return STATE_UNKNOWN
    app = data.get("app")
    if not isinstance(app, str) or not app:
        return STATE_UNKNOWN            # 无身份标记 → 认不出
    if app != APP_ID:
        return STATE_FOREIGN            # 确证:是别的应用
    root = data.get("root")
    if not isinstance(root, str) or not root:
        return STATE_UNKNOWN            # 是本应用却没给根 → 无法确认
    return STATE_OWN if os.path.normcase(root) == own_root_key() else STATE_FOREIGN


def is_own_identity(data: dict | None) -> bool:
    """身份响应是否**确实来自本目录**的服务。"""
    return identify(data) == STATE_OWN


def classify(port: int, timeout: float = 0.6,
             host: str = "127.0.0.1") -> str:
    """判定端口状态:`free` / `own` / `foreign` / `unknown`。

    先做无 `SO_REUSEADDR` 的绑定探测(可靠判定"有没有人"),再问身份。
    """
    if port_free(port, host):
        return STATE_FREE
    data = probe_identity(port, timeout, host)
    if data is None:
        return STATE_UNKNOWN
    return identify(data)


def describe(port: int, state: str, data: dict | None = None) -> str:
    """给用户看的简短说明(中文)。"""
    if state == STATE_OWN:
        return f"端口 {port} 上是**本目录**的行情页"
    if state == STATE_FOREIGN:
        who = ""
        if data:
            who = data.get("root_display") or data.get("root") or ""
        return (f"端口 {port} 上是**别的**服务"
                + (f"({who})" if who else "") + " —— 不是本目录的行情页")
    if state == STATE_UNKNOWN:
        return f"端口 {port} 被占用,但认不出身份(非本项目服务或旧版本)"
    return f"端口 {port} 空闲"
