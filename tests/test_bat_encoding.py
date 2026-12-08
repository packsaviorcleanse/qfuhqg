# -*- coding: utf-8 -*-
"""启动 bat 的编码门禁:必须**纯 ASCII + CRLF**,否则 cmd.exe 会解析漂移。

## 为什么需要这个测试
用户双击 `启动行情页.bat` 看到:
    '鏈嶅姟銆?REM' 不是内部或外部命令
    '銆?chcp' 不是内部或外部命令
    'cho' 不是内部或外部命令          ← echo 少了首字节
    '垨鎹㈢鍙?' 不是内部或外部命令
    '3.' 不是内部或外部命令

**根因(实测,不是推测)**:cmd.exe 用**控制台代码页**(本机 CP936/GBK)解码
批处理文件。UTF-8 的中文是 3 字节/字,被当成 GBK(2 字节/字)读时会剩下**多余
字节**,它会把后面的 `0D`(CR)吃掉 → **两行合并** → 字节偏移整体漂移 →
某行的 `REM ` 前缀被啃掉(于是 `REM ... SO_REUSEADDR ...` 只剩 `SO_REUSEADDR`
被当命令执行)。

中文注释的字节数是奇是偶,决定漂移是否发生 —— 极其脆弱,**不能靠它**。
实测矩阵(`.tmp/probe_bat_variants.py`):

| 编码 | 行尾 | 解析错误 |
|---|---|---|
| UTF-8 | LF   | 5 处 |
| UTF-8 | CRLF | 0 处(但真实文件仍报 `'SO_REUSEADDR'`) |
| **ASCII** | **CRLF** | **0 处 ✔** |

**修法**:bat 保持纯 ASCII;中文提示由 Python 输出(端口预检自己就会打印完整
中文),所以信息一点没少 —— 反而更可靠。
"""
from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

BATS = [
    "启动行情页.bat",
    "TickerView.bat",
    "alphaprism.bat",
    "bin/alphaprism.bat",
    "bin/tickerview.bat",
]


def _existing() -> list[Path]:
    return [ROOT / rel for rel in BATS if (ROOT / rel).is_file()]


@pytest.mark.parametrize("rel", BATS)
def test_bat_is_ascii_only(rel: str) -> None:
    """bat 里不得出现非 ASCII 字节(中文注释会让 cmd 解析漂移)。"""
    p = ROOT / rel
    if not p.is_file():
        pytest.skip(f"{rel} 不存在")
    raw = p.read_bytes()
    bad = [(i, b) for i, b in enumerate(raw) if b > 127]
    assert not bad, (
        f"{rel} 含 {len(bad)} 个非 ASCII 字节(首个在偏移 {bad[0][0]})。\n"
        f"cmd.exe 用控制台代码页(CP936)解码 bat,UTF-8 中文会导致"
        f"字节偏移漂移、两行合并、命令报错。\n"
        f"请保持纯 ASCII,中文提示交给 Python 输出。"
    )


@pytest.mark.parametrize("rel", BATS)
def test_bat_uses_crlf(rel: str) -> None:
    """bat 必须全 CRLF —— 裸 LF 会加剧解析问题。"""
    p = ROOT / rel
    if not p.is_file():
        pytest.skip(f"{rel} 不存在")
    raw = p.read_bytes()
    bare_lf = raw.count(b"\n") - raw.count(b"\r\n")
    assert bare_lf == 0, (
        f"{rel} 有 {bare_lf} 处裸 LF。批处理文件应为 CRLF。"
    )


@pytest.mark.parametrize("rel", BATS)
def test_bat_has_no_bom(rel: str) -> None:
    """BOM 会让首行 `@echo off` 变成 `\\ufeff@echo off` 而报错。"""
    p = ROOT / rel
    if not p.is_file():
        pytest.skip(f"{rel} 不存在")
    assert not p.read_bytes().startswith(b"\xef\xbb\xbf"), f"{rel} 含 UTF-8 BOM"


def test_web_bat_calls_cli_web() -> None:
    """启动行情页.bat 必须调 `cli.py web`。"""
    text = (ROOT / "启动行情页.bat").read_text(encoding="ascii")
    assert "cli.py" in text
    assert " web" in text


def test_ticker_bat_calls_cli_panel() -> None:
    """TickerView.bat 必须调 `cli.py panel`(悬浮面板,不是完整行情页)。"""
    text = (ROOT / "TickerView.bat").read_text(encoding="ascii")
    assert "panel" in text


def test_cli_bats_forward_args() -> None:
    """通用 CLI 包装必须把参数透传(`%*`),否则 `alphaprism status` 无效。"""
    for rel in ("alphaprism.bat", "bin/alphaprism.bat", "bin/tickerview.bat"):
        p = ROOT / rel
        if not p.is_file():
            continue
        assert "%*" in p.read_text(encoding="ascii"), f"{rel} 未透传参数(%*)"


def test_web_bat_guards_nonzero_exit() -> None:
    """端口被占时 cli.py 返回 2,bat 应给出提示而不是静默关窗。"""
    text = (ROOT / "启动行情页.bat").read_text(encoding="ascii")
    assert "errorlevel" in text, "缺少 errorlevel 判断"
    assert "pause" in text, "缺少 pause(双击时窗口会一闪而过)"


def test_bats_exist() -> None:
    """五个 bat 都应存在(防止误删)。"""
    missing = [rel for rel in BATS if not (ROOT / rel).is_file()]
    assert not missing, f"缺少 bat: {missing}"
