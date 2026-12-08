> 🚀 **free trading signals — daily picks** — [start here](https://194-242-56-10.sslip.io/m/gh)

# TickerView

[English](README.en.md) · **简体中文**

<p>
  <img alt="platform" src="https://img.shields.io/badge/platform-Windows-lightgrey">
  <img alt="license" src="https://img.shields.io/badge/license-MIT-green">
  <img alt="install" src="https://img.shields.io/badge/install-no--admin-blue">
  <img alt="python" src="https://img.shields.io/badge/python-3.11%2B-yellow">
  <img alt="LLM cost" src="https://img.shields.io/badge/LLM%20cost-free%20tier%20only-brightgreen">
</p>

**An AI market-watching and strategy-validation system for individual A-share investors** (local Windows app · no account connection · no order placement)

A personal project — product definition, AI reliability architecture, and delivery all done independently.

<table>
<tr>
<td width="50%"><img src="showcase/new/盘前.png" alt="盘前"></td>
<td width="50%"><img src="showcase/new/盘中.png" alt="盘中"></td>
</tr>
<tr>
<td><b>Pre-market</b>: 1000+ overnight news flashes cut down to a few key items; a status light answers "is today a day to make a move?"</td>
<td><b>Intraday</b>: three distinct layers — data snapshot, one-line signal, in-depth analysis; every number has a source</td>
</tr>
<tr>
<td><img src="showcase/new/盘后.png" alt="盘后"></td>
<td><img src="showcase/new/策略.png" alt="策略"></td>
</tr>
<tr>
<td><b>After-market</b>: the verification calendar. Green = confirmed, red = not confirmed — the track record of everything said over the past 90 days is visible at a glance</td>
<td><b>Strategy</b>: write a strategy in one sentence → backtest → deliver, with an NAV comparison against buy-and-hold of the same instrument</td>
</tr>
</table>

Open it in the morning: **everything from 15:00 on the previous trading day to 09:15 today — 1000+ market-wide news flashes, 4 indices, 6 watchlist stocks — is on this one page.**
Click "Refresh snapshot" once during the session: the program computes the MA / volume ratio / key levels and gives a one-line status.
Flip through the verification calendar after the close: **every directional call from the past 90 days has been automatically scored right or wrong after 1/3/5/10 trading days.**

The essential difference from AI stock-picking: every recommendation is reconciled automatically, and the report card is right there for you to see.

---


## 01 Positioning & Requirements

- **● Four pain points**: pre-market information overload (an 18.25h overnight window, ~1187 news flashes) · no time to watch the market intraday, and easy to get emotional · no basis for after-market review · trading intuition that can't be validated.
- **● The common root**: a retail investor's real asset isn't information or strategy — it's their own experience; but without a way to validate it or the discipline to execute, it's just "I feel like…". **The product doesn't invent profitable strategies for the user — it amplifies the intuition the user has already validated.**
- **● Target user**: individual investors who have a watchlist and subjective trading ideas, but lack the ability to turn those ideas into backtestable rules.
- **● How it differs from existing solutions**: market-data software gives data but no judgment; AI stock-picking gives judgment but leaves no written record and can't be reconciled. This project delivers **judgment that can be reconciled** — every recommendation is written to the database as a record, and after N trading days it's scored by pure rules.

## 02 Product design: an AI trading co-pilot

The project's strict positioning is an **AI trading co-pilot**: it helps you see what matters amid information overload, flags risk when emotions run high, and tells you after the close whether your earlier call was right. **The steering wheel is always in your hands.**

So the product philosophy isn't to find alpha for the user — it's a **defensive tool**; what it earns isn't returns, it's discipline. All four workflows serve this single thread:

- **● Pre-market = see what matters**: all overnight news runs through the AI comprehension layer, then deterministic rules make the cut — outputting one status light (is today a day to make a move?) plus a handful of genuinely important items. **The filtering isn't in the LLM; the trade-offs happen in the rules layer.**
- **● Intraday = flag risk**: layered by asset type. ETFs get status signals and four action price levels; individual stocks get only a risk tier and an action (hold / watch / reduce / exit) — **no entry points**. Machine discipline against emotional trading.
- **● After-market = tell you what was right**: every directional intraday recommendation is archived automatically, then judged confirmed or not by pure rules after 1/3/5/10 trading days, laid out directly in the verification calendar.
- **● Strategy channel = unity of knowledge and action**: retail investors normally decide on intuition and impulse they can't articulate — NL2Strat makes that intuition backtestable: natural language → backtestable strategy → real-engine validation → if satisfied, one click into the intraday session, with **the user's own rules** prompting actions. From then on, following the intraday prompts means obeying the discipline you set in advance — unity of knowledge and action.

Architecture layers (simplified):

| Layer     | What it does                       | Key constraint                     |
| ------ | ---------------------------- | ---------------------------- |
| Engine layer | Indicators, state machine, backtesting, reconciliation     | Zero LLM, reproducible               |
| AI layer  | Semantic understanding, strategy translation, text interpretation | Emits only closed-set enums; only understands and expresses |
| Presentation layer | Web dashboard + desktop floating panel      | Conclusions are always rendered by the program       |

## 03 AI trustworthiness design

- **Use closed enums to collapse probability into determinism**: all LLM output is constrained to a closed set; values outside the set are rejected outright rather than guessed as neutral; "I don't know" is an expressible state — insufficient coverage or unavailable data lights a grey lamp directly. **"No bad news found" isn't the same as "no bad news
| 不接账户、不下单、不自动交易 | 接入券商接口          | 下单能力使系统从「决策辅助」变成「代客决策」——「方向盘在用户手里」是产品定义，不是功能删减                                   |
| 翻译器三种诚实出口同权重     | 只做成功路径          | 一个只在成功时说话的翻译器无法被信任；显式拒绝和追问与成功同权重，拒稿正确率因此成为一等指标                                   |

## 05 效果与数据

| 指标                    | 值                                 | 口径                                                   |
| ----------------------- | ---------------------------------- | ------------------------------------------------------ |
| 建议对账档案            | 48 条（内置）+ 1 条（用户策略）    | 2026-08-24 ~ 09-30 库内实测                            |
| 方向对率（1/3/5/10 日） | 58% / 67% / 83% / 67%              | 5 日窗口 n=12；单格样本 < 10 不下结论                  |
| NL2Strat golden 集      | 46 例                              | 不可表达语义 5/5 显式拒绝；语义漂移 10/10 拦截、0 误伤 |
| 首过交付率（pass@1）    | 80%（修复前 65%）                  | 免费档、无记忆下界                                     |
| 单条策略成本            | 约 5 次模型调用                    | 与预算表吻合                                           |
| 全窗消息理解            | 1,346 条 / 覆盖率 100% / 11.6 分钟 | 免费档，采集窗不裁剪                                   |

> 回测引擎已经第三方量化平台逐笔对标校准（验收线误差 < 1%）。「方向对率」等结果数字均为小样本实测，用于说明系统正常运转，不作为能力宣称。

## 06 局限性与下一步

- **LLM 出盘中建议已实测无增量、按纪律冻结**：但结论只覆盖「纯价格维度」——下一步接入盘前消息数据，重新验证是否有增量。
- **盘前同一事件的多篇报道合并不理想**：事件簇的聚合质量仍在迭代。
- **NL2Strat 尚不支持基本面类信号**：引擎词汇表目前只覆盖量价语义，引入基本面信号是下一步扩展方向。

## 附录

**安装**：Releases 下载 `TickerView-Setup-0.1.0.exe`，当前用户权限即可；数据落 `%APPDATA%\TickerView\`，卸载保留数据。源码运行：`pip install -r requirements.txt` 后 `python scripts/cli.py web`（或 `panel` 启动悬浮面板）。

**技术栈**：Python 3.11 · Flask · SQLite · Vue 3 · ECharts · pywebview · 多供应商免费档 LLM 自动容灾 · 自研回测引擎。

**数据来源**：K 线—腾讯行情 · 当日补全—新浪 · 快讯—新浪 7×24 + 东方财富 · 板块与估值—同花顺。全部公开数据源。

**免责声明**：研究与自用工具，不构成投资建议；不自动交易，所有买卖由使用者自行执行并承担风险。


---

### 📡 Daily signals

- free trading signals — daily picks → https://194-242-56-10.sslip.io/m/gh
- [Get the picks →](https://194-242-56-10.sslip.io/m/gh)
