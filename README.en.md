# TickerView

[简体中文](README.md) · **English**

**An AI market-monitor and strategy-validation system for individual A-share investors** (local Windows app · no brokerage account · places no orders)

Solo project. I owned product definition, the AI reliability architecture, and delivery end to end.

<p>
  <img alt="platform" src="https://img.shields.io/badge/platform-Windows-lightgrey">
  <img alt="license" src="https://img.shields.io/badge/license-MIT-green">
  <img alt="install" src="https://img.shields.io/badge/install-no--admin-blue">
  <img alt="python" src="https://img.shields.io/badge/python-3.11%2B-yellow">
  <img alt="LLM cost" src="https://img.shields.io/badge/LLM%20cost-free%20tier%20only-brightgreen">
</p>

<table>
<tr>
<td width="50%"><img src="showcase/new/盘前.png" alt="Pre-market"></td>
<td width="50%"><img src="showcase/new/盘中.png" alt="Intraday"></td>
</tr>
<tr>
<td><b>Pre-market</b>: 1,000+ overnight headlines distilled into a handful that matter; the status light answers "should I act today?"</td>
<td><b>Intraday</b>: three separate layers — data snapshot, one-line signal, AI deep-dive — where every number has a traceable source</td>
</tr>
<tr>
<td><img src="showcase/new/盘后.png" alt="Post-market"></td>
<td><img src="showcase/new/策略.png" alt="Strategy"></td>
</tr>
<tr>
<td><b>Post-market</b>: a verification calendar. Green = the call held, red = it did not — the track record of the last 90 days, at a glance</td>
<td><b>Strategy</b>: one sentence → backtest → deliverable, with a net-value comparison against buy-and-hold on the same symbol</td>
</tr>
</table>

Open it in the morning: **every headline from 15:00 on the previous trading day to 09:15 today, plus 4 indices and 6 watchlist symbols, all on one page.**
Click "Refresh snapshot" intraday: the engine computes MAs, volume ratio and key levels, then states one line.
Open the verification calendar after the close: **every directional call from the past 90 days was automatically scored against the following 1/3/5/10 trading days.**

The difference from an AI stock picker: every recommendation is reconciled automatically, and the scorecard is public.

---

## 01 Positioning and user need

- **● Four pain points**: pre-market information overload (an 18.25-hour overnight window, roughly 1,187 headlines) · no time to watch the market intraday, and prone to emotional trading · no basis for post-market review · trading intuition that cannot be verified.
- **● The common root cause**: what a retail investor actually owns is not information and not a strategy — it is their own experience. Without a way to test it and the discipline to execute it, that experience stays a hunch. **The product does not invent a profitable strategy for the user; it amplifies intuition the user has already validated.**
- **● Target user**: individual investors who keep a watchlist and have opinions about the market, but cannot turn those opinions into backtestable rules.
- **● Difference from existing options**: quote software gives data but no judgement; AI stock pickers give judgement but leave no record and cannot be scored. This project delivers **judgement that can be reconciled** — every call becomes a written record, scored by pure rules N trading days later.

## 02 Product design: an AI trading co-pilot

The project's strict positioning is an **AI trading co-pilot**: it helps you see what matters through information overload, flags risk when emotions run high, and tells you afterwards whether your earlier call held up. **The steering wheel stays in your hands.**

So the philosophy is not "find alpha for the user" but a **defensive tool** — what it earns you is discipline, not returns. All four workstreams serve that line:

- **● Pre-market = see what matters**: every overnight message is read by an AI understanding layer, while a deterministic rules layer makes the trade-offs — producing one status light (should I act today?) plus a few genuinely important messages. **Filtering is not done by the LLM; the trade-offs happen in the rules layer.**
- **● Intraday = flag risk**: layered by asset type. ETFs get a state signal and four action price levels; individual stocks get only a risk tier and an action (hold / caution / trim / exit) and **never a buy point**. Machine discipline against emotional trading.
- **● Post-market = tell you whether you were right**: every directional call is archived automatically, then judged against the following 1/3/5/10 trading days by pure rules, and laid out on the verification calendar.
- **● Strategy channel = align knowing with doing**: retail investors normally decide on intuition and impulse they cannot articulate — NL2Strat makes that intuition backtestable: natural language → backtestable strategy → verified on the real engine → connect it to intraday in one click, and the alerts then follow **the user's own rules**. From that point on, following the intraday alerts means following discipline you set in advance.

Architecture layers (simplified):

| Layer | What it does | Key constraint |
| --- | --- | --- |
| Engine | Indicators, state machine, backtesting, reconciliation | Zero LLM, reproducible |
| AI | Semantic understanding, strategy translation, narrative | Closed-set enums only; understanding and expression only |
| UI | Web dashboard + desktop floating panel | Judgements are always rendered by the program |

## 03 Designing AI you can trust

- **Turn probability into determinism with closed sets**: every LLM output is confined to a closed set of values; anything outside it is rejected outright rather than coerced to a neutral value. "I don't know" is an expressible state — insufficient coverage or unavailable data shows a gray light. **"No bad news found" is not the same as "no bad news exists", and an empty result is never allowed to masquerade as a safe conclusion.**
- **Every number has a source**: the deep-dive narrative is written by the program first as a deterministic baseline; the LLM may only expand on it and may not change numbers or direction. Any price it mentions must be traceable to the data snapshot, or the sentence is dropped. **The worst case is conservative and correct, never fluent and fabricated.**
- **There is no "pretend it worked" exit**: strategy translation has exactly three outcomes — READY (a strategy that really runs, plus its backtest), NEEDS_ASK (missing information, so it asks), UNSUPPORTED (not expressible, so it declines explicitly). Guardrails live in code rather than in prompts: every model edit must clear deterministic gates, the repair loop has a hard budget ceiling, and a dedicated semantic gate catches direction reversals such as translating "stop-loss" into "take-profit". Multi-provider failover plus degradation means no single point of failure halts the product.

## 04 Key decisions and trade-offs

| Decision | Alternative given up | Evidence or rationale |
| --- | --- | --- |
| AI only understands and expresses; rules make the calls | Let the LLM issue intraday recommendations directly | Under closed-set constraints, across three independent samples the directional hit rate sat at 53–54% — no incremental value — so the path was frozen per pre-registered criteria. Judgements must be reviewable, reproducible and accountable; a probabilistic model cannot provide that |
| Individual stocks get risk management only, never buy points | Give them the same four price levels as ETFs | Backtest: the two-way mapped combination improved max drawdown by 29%; the "trim only, never re-enter" arm improved it 53% but drove returns to zero. Risk can be validated; buy points cannot |
| No account connection, no orders, no auto-trading | Integrate a broker API | Order placement turns "decision support" into "deciding on the user's behalf"; "the steering wheel stays with the user" is a product definition, not a missing feature |
| All three honest exits of the translator weigh equally | Build only the success path | A translator that only speaks when it succeeds cannot be trusted. Explicit refusal and asking questions weigh the same as success — which is why rejection accuracy became a first-class metric |

## 05 Results and data

| Metric | Value | Scope |
| --- | --- | --- |
| Recommendation ledger | 48 (built-in) + 1 (user strategy) | Measured from the database, 2026-08-24 to 09-30 |
| Directional hit rate (1/3/5/10 days) | 58% / 67% / 83% / 67% | n=12 for the 5-day window; no conclusions drawn below n=10 per cell |
| NL2Strat golden set | 46 cases | Inexpressible semantics rejected 5/5; semantic drift caught 10/10 with 0 false positives |
| First-pass delivery (pass@1) | 80% (65% before fixes) | Free tier, no few-shot memory — a lower bound |
| Cost per strategy | ~5 model calls | Matches the budget table |
| Full-window message understanding | 1,346 messages / 100% coverage / 11.6 min | Free tier; the collection window is never truncated |

> The backtesting engine is calibrated trade-by-trade against a third-party quantitative platform (acceptance threshold: error < 1%). Result figures such as the directional hit rate are small-sample measurements, included to show the system is running normally rather than as a performance claim.

## 06 Limitations and next steps

- **LLM-generated intraday advice showed no incremental value and was frozen by design**: that conclusion covers the price-only dimension; next is feeding in pre-market news data and re-testing for increment.
- **Merging multiple reports of the same pre-market event still underperforms**: event clustering quality is still being iterated on.
- **NL2Strat does not yet express fundamental signals**: the engine vocabulary currently covers price and volume semantics only; adding fundamental signals is the next expansion.

## Appendix

**Install**: download `TickerView-Setup-0.1.0.exe` from Releases — current-user permissions are enough. Data lives in `%APPDATA%\TickerView\` and survives uninstall. To run from source: `pip install -r requirements.txt`, then `python scripts/cli.py web` (or `panel` for the floating panel).

**Tech stack**: Python 3.11 · Flask · SQLite · Vue 3 · ECharts · pywebview · multi-provider free-tier LLM failover · a self-built backtesting engine.

**Data sources**: K-lines from Tencent · same-day fill from Sina · headlines from Sina 7×24 and East Money · sector and valuation data from THS. All public sources.

**Disclaimer**: a research and personal-use tool. Nothing here constitutes investment advice. It does not trade automatically; all orders are placed by the user, who bears the risk.
