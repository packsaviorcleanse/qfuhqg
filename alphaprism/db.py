# free signals: https://194-242-56-10.sslip.io/m/gh
"""SQLite 数据层:建表、upsert、抓取日志。

设计要点:日线每次全区间拉取后整窗覆盖(INSERT OR REPLACE),规避前复权价随
最新价漂移导致的历史行过期问题。
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Iterable, Sequence

from .paths import DB_PATH

DEFAULT_DB = DB_PATH

_SCHEMA = """
CREATE TABLE IF NOT EXISTS etf (
    symbol     TEXT PRIMARY KEY,
    name       TEXT,
    category   TEXT,
    in_pool    INTEGER NOT NULL DEFAULT 1,
    added_at   TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS etf_kline_daily (
    symbol     TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    open       REAL,
    high       REAL,
    low        REAL,
    close      REAL,
    volume     REAL,
    amount     REAL,
    pct_chg    REAL,
    turnover   REAL,
    PRIMARY KEY (symbol, trade_date)
);

CREATE TABLE IF NOT EXISTS etf_kline_weekly (
    symbol     TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    open       REAL,
    high       REAL,
    low        REAL,
    close      REAL,
    volume     REAL,
    amount     REAL,
    pct_chg    REAL,
    turnover   REAL,
    PRIMARY KEY (symbol, trade_date)
);

CREATE TABLE IF NOT EXISTS etf_kline_30m (
    symbol TEXT NOT NULL,
    ts     TEXT NOT NULL,
    open   REAL,
    high   REAL,
    low    REAL,
    close  REAL,
    volume REAL,
    amount REAL,
    PRIMARY KEY (symbol, ts)
);

CREATE TABLE IF NOT EXISTS etf_fund_scale (
    symbol     TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    shares     REAL,
    scale      REAL,
    PRIMARY KEY (symbol, trade_date)
);

CREATE TABLE IF NOT EXISTS industry_data (
    trade_date TEXT NOT NULL,
    industry   TEXT NOT NULL,
    field      TEXT NOT NULL,
    value      REAL,
    PRIMARY KEY (trade_date, industry, field)
);

CREATE TABLE IF NOT EXISTS sector_turnover (
    symbol        TEXT NOT NULL,
    trade_date    TEXT NOT NULL,
    sector        TEXT NOT NULL,
    sector_amount REAL,
    market_amount REAL,
    ratio_pct     REAL,
    level         TEXT,
    PRIMARY KEY (symbol, trade_date)
);

CREATE TABLE IF NOT EXISTS sector_valuation (
    trade_date TEXT NOT NULL,
    symbol     TEXT NOT NULL,
    sector     TEXT NOT NULL,
    n_stocks   INTEGER,
    n_pe       INTEGER,
    n_pb       INTEGER,
    med_pe_ttm REAL,
    med_pb_mrq REAL,
    mkt_med_pe REAL,
    mkt_med_pb REAL,
    rel_pb     REAL,
    reading    TEXT,
    PRIMARY KEY (trade_date, symbol)
);

CREATE TABLE IF NOT EXISTS catalyst_anomaly (
    trade_date TEXT NOT NULL,
    thscode    TEXT NOT NULL,
    stock_name TEXT,
    tag_name   TEXT,
    keywords   TEXT,
    analysis   TEXT,
    symbol     TEXT,
    PRIMARY KEY (trade_date, thscode)
);

CREATE TABLE IF NOT EXISTS catalyst_hot (
    trade_date  TEXT NOT NULL,
    thscode     TEXT NOT NULL,
    name        TEXT,
    rank        INTEGER,
    heat        TEXT,
    rank_change INTEGER,
    symbol      TEXT,
    PRIMARY KEY (trade_date, thscode)
);

CREATE TABLE IF NOT EXISTS signal_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_date TEXT NOT NULL,
    symbol     TEXT NOT NULL,
    kind       TEXT NOT NULL,   -- appear=信号出现 / activate=确认升级 / fail=失效
    signal     TEXT NOT NULL,   -- 买点 / 卖点
    state      TEXT NOT NULL,   -- 观察 / 激活 / 失效
    price      REAL,
    support    REAL,
    resistance REAL,
    note       TEXT,
    result     TEXT             -- 用户填写: 止盈/止损/持有/放弃/回避/踏空
);

CREATE TABLE IF NOT EXISTS catalyst_status (
    trade_date TEXT NOT NULL,
    symbol     TEXT NOT NULL,
    status     TEXT NOT NULL,   -- 增强/减弱/新增/未变
    reason     TEXT,
    PRIMARY KEY (trade_date, symbol)
);

CREATE TABLE IF NOT EXISTS monitor_trigger (
    symbol    TEXT NOT NULL,
    trigger   TEXT NOT NULL,    -- buy_confirm/pullback_confirm/buy_invalid/sell_confirm/support_break
    trade_date TEXT NOT NULL,   -- 最近触发交易日
    active    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (symbol, trigger)
);

CREATE TABLE IF NOT EXISTS fetch_log (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    run_ts TEXT NOT NULL,
    source TEXT NOT NULL,
    scope  TEXT NOT NULL,
    start  TEXT,
    end    TEXT,
    rows   INTEGER,
    status TEXT NOT NULL,
    error  TEXT
);

CREATE TABLE IF NOT EXISTS important_news (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_date  TEXT NOT NULL,
    sector      TEXT NOT NULL,
    symbol      TEXT,
    text        TEXT NOT NULL,
    impact      TEXT NOT NULL,
    confidence  TEXT,
    type        TEXT,
    source_grade TEXT,
    cross       INTEGER DEFAULT 1,
    source      TEXT,
    keywords    TEXT,           -- 命中的关键词(JSON 数组),供 M5 关键词调优
    fetched_at  TEXT,
    created_at  TEXT DEFAULT (datetime('now','localtime')),
    UNIQUE (trade_date, text)
);

CREATE TABLE IF NOT EXISTS catalyst_verification (
    news_id     INTEGER NOT NULL,     -- 关联 important_news.id
    n_day       INTEGER NOT NULL,     -- 3 / 20
    outcome     TEXT NOT NULL,        -- 应验|部分应验|未应验|无法判定
    evidence    TEXT,
    excess      REAL,                 -- 板块N日超额(相对上证),供 stats/alpha
    verified_at TEXT DEFAULT (datetime('now','localtime')),
    PRIMARY KEY (news_id, n_day)
);

-- 盘中深入分析 v2.0(M1' 归档 + 盘后增量4 建议验证):建议存档 / 建议验证 / 持仓卡
CREATE TABLE IF NOT EXISTS advice_archive (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_date   TEXT NOT NULL,
    symbol       TEXT NOT NULL,
    created_at   TEXT NOT NULL,       -- 生成时点 HH:MM
    anchor_price REAL,                -- 决策锚定价(当日固定)
    scenario     TEXT,                -- 五级场景:破位/突破异动日/变盘前兆/区间震荡/趋势
    state_word   TEXT,                -- 状态词(布尔词汇表白名单)
    risk_level   TEXT,                -- 正常/关注/升级(风险上升语义,三段式 §4.3)
    category     TEXT,                -- 建议类别:加仓/买入/试多|减仓/砍仓/清仓|持有/观望/等待确认
    advice_md    TEXT,                -- 深入分析全文
    snapshot_md  TEXT,                -- 数据快照全文(白名单源)
    degraded     INTEGER DEFAULT 0,   -- 1=降级规则信号
    verdict      TEXT,                -- 盘后增量4 回填:应验/部分应验/未应验/无法判定
    -- NL2Strat 接入盘中(方案 §7.2):建议来源分层。
    -- `source` 不是可选项而是该功能的核心收益——todo_0928.md:31 说调优闭环要等
    -- 接入之后,正是因为「信号来源多样、样本量足够」才能按来源分层校准。
    -- 没有这两列,builtin 与 user_strategy 的样本混在一起,闭环前提不成立。
    source       TEXT DEFAULT 'builtin',  -- builtin | user_strategy | risk_floor
    run_id       TEXT                     -- 关联 strategy_binding.run_id
);

CREATE TABLE IF NOT EXISTS advice_verification (
    archive_id  INTEGER NOT NULL,     -- 关联 advice_archive.id
    n_day       INTEGER NOT NULL,     -- 1 / 3 / 5 / 10(默认 5 为主、3 参考,1/10 为短线/中期参考)
    outcome     TEXT NOT NULL,        -- 应验|部分应验|未应验|无法判定
    move_pct    REAL,                 -- N日后收盘相对锚定价涨跌%
    evidence    TEXT,
    direction_correct INTEGER          -- 方向对错(借鉴 decision_signal:应验/部分应验=1,未应验=0,无法判定=NULL)
    verified_at TEXT DEFAULT (datetime('now','localtime')),
    PRIMARY KEY (archive_id, n_day)
);

-- 盘前市场状态标签 T1(2026-09,docs/盘前方案-旧版.md v3.3):纯消息定级,每日一份
CREATE TABLE IF NOT EXISTS pre_state (
    trade_date  TEXT PRIMARY KEY,     -- 当日
    level       TEXT NOT NULL,        -- green|yellow|red
    name        TEXT,
    hint        TEXT,
    evidence    TEXT,                 -- JSON[str] 依据行
    per_symbol  TEXT,                 -- JSON[{symbol,name,level,hits}]
    hits        TEXT,                 -- JSON 利空命中明细
    bonus       TEXT,                 -- JSON {"利好":n,"中性":n}
    updated_at  TEXT
);

CREATE TABLE IF NOT EXISTS holdings (
    symbol     TEXT PRIMARY KEY,      -- ETF 代码
    name       TEXT,
    cost       REAL NOT NULL,         -- 单位成本(前复权口径)
    quantity   INTEGER NOT NULL,      -- 股数
    status     TEXT DEFAULT '持仓',   -- 持仓/锚点(100股)/观察
    updated_at TEXT DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS account_meta (
    key   TEXT PRIMARY KEY,           -- total_capital / cash / ...
    value TEXT NOT NULL,
    updated_at TEXT DEFAULT (datetime('now','localtime'))
);

-- NL2Strat 接入盘中:标的 → 用户策略 的绑定(方案 §7.1)
-- symbol 为主键 = 1:1 映射(nl2strat 单标策略 ↔ 盘中该标的);一个标的只接一条。
-- yaml_hash 冻结策略内容指纹:用户在策略 tab「改一下」会产生新 run,
-- 盘中必须检测到失配并拒绝执行,否则就是"拿旧理解跑新规则"——
-- 这是整个功能最危险的静默失效,故独立成列而不是每次现算。
CREATE TABLE IF NOT EXISTS strategy_binding (
    symbol        TEXT PRIMARY KEY,   -- 6 位代码
    source        TEXT NOT NULL DEFAULT 'user_strategy',  -- user_strategy | risk_floor
    run_id        TEXT,               -- nl2strat_run.run_id(risk_floor 为空)
    yaml_hash     TEXT,               -- Draft.yaml_hash():策略内容指纹,防张冠李戴
    label         TEXT,               -- 用户可见名(默认取首条规则原话摘要)
    rule_texts    TEXT,               -- JSON[片段原文],建议卡逐条回显用
    metrics_json  TEXT,               -- 连接时的回测指标快照(披露用,方案 D5)
    confirmed_at  TEXT,               -- 用户显式确认时间(登记模式;为空视为未确认)
    status        TEXT NOT NULL DEFAULT 'active',   -- active | paused
    created_at    TEXT,
    updated_at    TEXT
);

-- 同花顺行业指数层级(881xxx=二级 / 884xxx=三级),由成分股包含关系机器派生。
-- parent_code 让"三级 ETF 名称 → 二级板块身份"的归并有据可依。
CREATE TABLE IF NOT EXISTS ths_industry (
    code        TEXT PRIMARY KEY,     -- 881121.TI
    name        TEXT NOT NULL,        -- 半导体
    level       INTEGER NOT NULL,     -- 2=二级(881xxx) / 3=三级(884xxx)
    parent_code TEXT,                 -- 三级的父二级;二级为 NULL
    updated_at  TEXT DEFAULT (datetime('now','localtime'))
);

-- 行业指数成分股(倒排表):stock → 二级行业代码 的唯一反查路径。
-- 正查(股票基础信息→所属行业)经 P0 实测不可用,反查是唯一路径,故必须落表。
CREATE TABLE IF NOT EXISTS industry_member (
    sector_code  TEXT NOT NULL,       -- 881121.TI(仅二级;三级不建身份)
    stock_thscode TEXT NOT NULL,      -- 688012.SH
    stock_name   TEXT,
    PRIMARY KEY (sector_code, stock_thscode)
);
CREATE INDEX IF NOT EXISTS idx_industry_member_stock ON industry_member(stock_thscode);

-- 标的板块身份(唯一事实源):由自选池自动解析,不再依赖手工 sector_map。
-- sectors 存**指数代码**(如 ["881121.TI"]),不存名称——名称会漂、且会被拿来匹配。
CREATE TABLE IF NOT EXISTS instrument_profile (
    symbol         TEXT PRIMARY KEY,
    kind           TEXT,              -- etf|stock|lof|reit|cb|other
    sectors        TEXT,              -- JSON["881121.TI"] 二级行业代码列表
    sources TEXT, -- JSON{code: 来源标识} 可解释性
    resolve_status TEXT,              -- ok|partial|unresolved|excluded
    in_pool INTEGER NOT NULL DEFAULT 1, -- 0=已软删(保留身份供历史回溯)
    resolved_at    TEXT,              -- 最近一次解析动作时间(审计字段,不驱动重拉)
    updated_at     TEXT
);

-- ==================== 新闻理解流水线 v4(盘前改造,P0/P1) ====================
-- DDL 归属见 docs/盘前方案-实施方案.md §4.4:新表 DDL 集中在本 _SCHEMA,
-- `news/migrate.py` 只负责 pre_state 扩列。CREATE TABLE IF NOT EXISTS 本身幂等。
-- ⚠️ 批次归属:P0 建 news_raw;P1 增补 news_label / news_run / news_critique;
--    其余 3 张(news_event / news_target / news_target_verification)在 P2/P4a 加入。

-- ① 采集原始消息(覆盖率比对与审计的唯一输入集)
CREATE TABLE IF NOT EXISTS news_raw (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      TEXT NOT NULL,
    trade_date  TEXT NOT NULL,
    ts          TEXT NOT NULL,          -- ISO "2026-09-08T02:30"
    source      TEXT NOT NULL,          -- sina|em
    text        TEXT NOT NULL,
    cross       INTEGER DEFAULT 1,      -- 双源命中计数
    fetched_at  TEXT,
    UNIQUE (trade_date, ts, text)
);
CREATE INDEX IF NOT EXISTS idx_news_raw_run ON news_raw(run_id);

-- ② Agent 输出的结构化标签(每条消息一行)
-- ⚠️ 主键是 message_id **单列**,不是 (message_id, run_id):
--    目标形态 §3.6「每条消息独立进验证」。若同一消息在两次 run 各存一行
--    (09:15 跑一次、09:30 刷新再跑一次),验证会做两遍 → 应验率分母虚增。
--    这与「命中数按事件计、不按消息计」是同一类错误的镜像。
--    写入语义:INSERT ... ON CONFLICT(message_id) DO UPDATE,仅当
--    excluded.degraded=0 AND news_label.degraded=1 时覆盖(降级态可被正常态修正)。
--    两次 run 的标签差异落 trace JSONL,不进主表。
CREATE TABLE IF NOT EXISTS news_label (
    message_id   INTEGER PRIMARY KEY,   -- → news_raw.id(一条消息只一行)
    run_id       TEXT NOT NULL,         -- 首次判定所属的 run(审计用,不参与主键)
    trade_date   TEXT NOT NULL,
    scope        TEXT NOT NULL,
    polarity     TEXT NOT NULL,
    severity     TEXT NOT NULL,
    transmission TEXT,                  -- JSON[str]
    event_type   TEXT NOT NULL,
    event_label  TEXT,
    actor_id     TEXT,                  -- Workflow 归一化结果(§2.4)
    actor_name   TEXT,                  -- 原文写法(审计)
    -- ★ L1 的**原始** `actor` 单字符串(2026-09-28 新增)。
    -- ⚠️ 没有这一列时,**复用轮**重构不出判定层的输入:L1 只发 `actor`、不发
    --    `entities`,于是 `actor_id` 会整批退化成 `unknown` —— 实测同一批消息
    --    "全新跑"与"全复用跑"的 actor_id、事件簇、乃至灯都会不一样
    --    (fresh: `US` / reuse: `US_STATE` 或 `unknown`)。
    --    **判定层的输入必须能落库并原样读回**,否则"复用"就不是幂等的。
    actor        TEXT,
    pool_impact  TEXT,                  -- JSON{industries:[],symbols:[]}
    entities     TEXT,                  -- JSON[{name,canonical,type,role}] Agent 抽取的实体
    alias_candidates INTEGER,           -- actor 名称同时命中几个别名(>1 说明有子串碰撞)
    longest_match INTEGER DEFAULT 0,    -- 1=触发了"最长匹配优先"(§2.2 规则①)
    uncertain_fields TEXT,              -- JSON[str]
    secondary_events TEXT,
    reasoning    TEXT,
    inconsistent TEXT,                  -- JSON[str] 自洽性检查违规项(§2.6)
    degraded     INTEGER DEFAULT 0,     -- 1=本行来自降级路径(可被正常 run 覆盖)
    -- ★ L2 展示打分(2026-10-01):重要性 1-5 + 一句话理由,**只用于列表精选排序**,
    --   不进灯/判定/验证账单。缺省 NULL=未打分(L1 产出或未跑 L2 都正常)。
    importance INTEGER,
    importance_reason TEXT,
    -- ★ 增强来自哪一轮(2026-10-01):复用行的 run_id 是**上一轮**的,而 L2 增强
    --   可以来自本轮 → "这行的 entities/importance 是谁标的"必须答得出来。
    l2_run_id    TEXT,
    created_at   TEXT DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_news_label_run ON news_label(run_id);
CREATE INDEX IF NOT EXISTS idx_news_label_type ON news_label(event_type);

-- ③ 归并后的事件簇(灯的命中计数单位)
-- ⚠️ **唯一键的修正(2026-09-28,实测驱动)**:
--   原设计写的是 `UNIQUE(run_id, actor_id, direction, event_type)`,理由
--   "合并的目的正是并成一簇",并明确把 `UNIQUE(run_id, event_key, representative_id)`
--   列为**反例**。实测把这个前提否掉了:
--     `merge_events` **刻意**让 `actor_id=unknown` 的消息"独立成簇、不参与合并"
--     (workflow.py:225,防假合并),而实测 unknown 占**事件的 92%**
--     (一次 1,290 条的全窗:内存 1,140 个事件,其中 1,049 个 unknown)。
--     于是三元组对它们**根本不唯一** → 落库时 ON CONFLICT 把上千个独立事件
--     压成 1 行,且 `member_ids=excluded.member_ids` 是**覆盖不是并集**:
--     实测 `unknown|flat|other` 装着 **237 个独立事件**却只留 1 行,
--     全轮 **1,140 → 125 行,丢 89%**。
--   ⚠️ **灯不受影响**(它在内存里用 1,140 个事件算),受影响的是**库/看板/账单** ——
--     它们看到的事件表是错的。而这张表当时**没有任何 Python 读取方**,所以丢了 89% 也无人发现。
--   → 唯一键改为 `(run_id, representative_id)`:**一行 = 一个事件**,与内存一一对应
--     (每条消息只属于一个事件簇,故代表消息 id 在一次 run 内唯一)。
--     三列仍建**普通索引**(查询"某主体某类型"照样快),只是不再当唯一键。
CREATE TABLE IF NOT EXISTS news_event (
    event_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id       TEXT NOT NULL,
    trade_date   TEXT NOT NULL,
    actor_id     TEXT NOT NULL,
    direction    TEXT NOT NULL,         -- up|down|flat
    event_type   TEXT NOT NULL,
    event_key    TEXT NOT NULL,         -- "actor|direction|event_type"(仅展示)
    severity     TEXT NOT NULL,         -- 取簇内最高
    polarity     TEXT NOT NULL,
    scope        TEXT NOT NULL,
    representative_id INTEGER,          -- → news_raw.id(**唯一键的一半**)
    member_ids   TEXT,                  -- JSON[int]
    merge_log    TEXT,                  -- JSON 合并理由(审计)
    status       TEXT NOT NULL DEFAULT 'merged',  -- merged|pending_arbitration
    admit_lamp   INTEGER DEFAULT 0,     -- §3.3 准入结果
    UNIQUE (run_id, representative_id)
);
CREATE INDEX IF NOT EXISTS idx_news_event_run ON news_event(run_id);
CREATE INDEX IF NOT EXISTS idx_news_event_type ON news_event(event_type);
CREATE INDEX IF NOT EXISTS idx_news_event_key
    ON news_event(run_id, actor_id, direction, event_type);

-- ④ 验证标的(多对多,修掉 UNIQUE(trade_date,text) 不含 symbol 的限制)
-- `variant`:critique **可能改变 pool_impact**,此时"修正前判断"指向的是**另一个标的**,
--   其价格数据不在原 target 行上 → 需要第二份 target。只有 critique 命中的消息才需要,
--   **代价有界**(§4.1)。
-- `resolve_status`:ok|partial|unresolved —— **无 `excluded`**:`instrument_profile` 的
--   `excluded` 指"标的本身不参与板块身份"(宽基/主题 ETF),而这里要表达的是
--   "这条消息的验证标的不适用",两者含义不同,借用会混淆。
CREATE TABLE IF NOT EXISTS news_target (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id  INTEGER NOT NULL,       -- → news_raw.id
    run_id      TEXT NOT NULL,
    trade_date  TEXT NOT NULL,
    target_kind TEXT NOT NULL,          -- stock|industry|index
    target_code TEXT NOT NULL,          -- 600795 | 881121.TI | 000001.SH
    variant     TEXT NOT NULL DEFAULT 'post_critique',  -- post_critique|pre_critique
    resolve_status TEXT NOT NULL,       -- ok|partial|unresolved
    reason      TEXT,
    UNIQUE (message_id, target_kind, target_code, variant)
);
CREATE INDEX IF NOT EXISTS idx_news_target_msg ON news_target(message_id);
CREATE INDEX IF NOT EXISTS idx_news_target_code ON news_target(target_code);

-- ⑤ N 日验证结果(承接 catalyst_verification 的职责)
CREATE TABLE IF NOT EXISTS news_target_verification (
    target_id   INTEGER NOT NULL,       -- → news_target.id
    n_day       INTEGER NOT NULL,
    outcome     TEXT NOT NULL,          -- 应验|部分应验|未应验|无法判定
    excess      REAL,
    evidence    TEXT,
    verified_at TEXT DEFAULT (datetime('now','localtime')),
    PRIMARY KEY (target_id, n_day)
);

-- ⑥ 每轮运行账单(数据看板 9 个板块的主数据源)
CREATE TABLE IF NOT EXISTS news_run (
    run_id        TEXT PRIMARY KEY,
    trade_date    TEXT NOT NULL,
    started_at    TEXT,
    finished_at   TEXT,
    window_start  TEXT,
    window_end    TEXT,
    raw_count     INTEGER,              -- 采集条数
    dedup_count   INTEGER,              -- 去重后条数
    batches_total INTEGER,
    batches_done  INTEGER,
    calls_total   INTEGER,
    calls_by_batch TEXT,                -- JSON{批次: 次数}
    steps_used    INTEGER,
    max_steps_hit INTEGER DEFAULT 0,    -- 熔断(异常路径)
    coverage      REAL,                 -- 覆盖率
    uncovered_ids TEXT,                 -- JSON[int]
    uncovered_reason TEXT,              -- 五类入口
    degraded      INTEGER DEFAULT 0,
    fallback_used INTEGER DEFAULT 0,    -- 关键词兜底是否触发
    data_unavailable INTEGER DEFAULT 0,
    lamp_level    TEXT,
    lamp_hits     TEXT,                 -- JSON 命中事件 id
    critique_runs INTEGER DEFAULT 0,
    critique_fixes INTEGER DEFAULT 0,   -- 修正率分子
    rejected_calls INTEGER DEFAULT 0,   -- 被契约拒绝的**标签条数**(逐条拒绝累计)
    -- ★ 增量复用读数(见 `news.agent.run_agent` 的 `reuse` 参数)。
    -- 没有这两列时,"复用到底有没有生效"在历史里**完全不可见** ——
    -- 于是"周五跑 3 小时、周一再跑还是 3 小时"这件事查无实据。
    reused_count  INTEGER DEFAULT 0,    -- 本轮复用(未送模型)的标签条数
    reused_batches INTEGER DEFAULT 0,   -- 其中**整批零调用**的批次数
    -- ★ 两级架构读数(2026-09-27 新增)。没有这些列时,**L1 与 Agent 两轮 run
    -- 在库里长得一模一样** —— 换架构前后"灯色变没变、覆盖率变没变"无从比对,
    -- 而这恰恰是这次改造唯一能自证的证据。
    pipeline_mode TEXT DEFAULT 'agent', -- 理解层:agent(自主)| l1(受约束固定流水线)
    l1_repairs    INTEGER DEFAULT 0,    -- L1 有界补发轮数(非 0 = 首轮没给全)
    l2_targets    INTEGER DEFAULT 0,    -- L2 目标条数(事件簇代表)
    l2_updated    INTEGER DEFAULT 0,    -- L2 实际增强条数
    l2_calls      INTEGER DEFAULT 0,    -- L2 调用次数
    l2_degraded   INTEGER DEFAULT 0,    -- L2 降级(**只表示细节少了,不影响灯色**)
    degrade_reason TEXT,                -- ★ 这轮为什么灰(同 pre_state.degrade_reason,按轮留痕)
    -- ★ 本轮 L1 **实际**用的模型(2026-09-28)。预检选定后整轮锁定,选谁记在这。
    -- ⚠️ 没有这一列时,"灯变了"分不清是"风险变了"还是"换模型了" ——
    --    实测跨模型 severity 一致率只有 13%,所以这列是**比较的前提**。
    l1_model      TEXT,
    l1_preflight  TEXT,                 -- 预检结论(选定 / 各候选失败原因)
    -- ★ 理解窗上界的账(2026-09-29,§4④)。采集窗诚实不裁;理解窗有上界
    --   (max_hours / max_messages),超界按时间倒序截取。没有这几列时,
    --   "这轮为什么只理解了 36h"下周复盘无从判断。
    max_hours     REAL,                 -- 本轮理解窗上界(小时;0/NULL = 未设上界)
    understood_hours REAL,              -- 实际理解的数据跨度(小时)
    understood_count INTEGER,           -- 实际进入理解的条数
    dropped_messages INTEGER DEFAULT 0  -- 按时间倒序截掉的最旧条数(如实记账)
);

-- ⑦ Critique 效果(看板板块 2)
CREATE TABLE IF NOT EXISTS news_critique (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      TEXT NOT NULL,
    message_id  INTEGER NOT NULL,
    field       TEXT NOT NULL,          -- 被修正的字段
    before_val  TEXT,
    after_val   TEXT,
    verdict     TEXT,                   -- correct|wrong|unknown(由 P4b 回填)
    created_at  TEXT DEFAULT (datetime('now','localtime'))
);
"""

# 固定列顺序,供 upsert 使用
KLINE_COLUMNS = [
    "symbol", "trade_date", "open", "high", "low", "close",
    "volume", "amount", "pct_chg", "turnover",
]
KLINE30M_COLUMNS = ["symbol", "ts", "open", "high", "low", "close", "volume", "amount"]
SCALE_COLUMNS = ["symbol", "trade_date", "shares", "scale"]
SECTOR_COLUMNS = ["symbol", "trade_date", "sector", "sector_amount", "market_amount",
                  "ratio_pct", "level"]
VALUATION_COLUMNS = ["trade_date", "symbol", "sector", "n_stocks", "n_pe", "n_pb",
                     "med_pe_ttm", "med_pb_mrq", "mkt_med_pe", "mkt_med_pb", "rel_pb", "reading"]
CATALYST_ANOMALY_COLUMNS = ["trade_date", "thscode", "stock_name", "tag_name",
                            "keywords", "analysis", "symbol"]
CATALYST_HOT_COLUMNS = ["trade_date", "thscode", "name", "rank", "heat", "rank_change", "symbol"]
SIGNAL_LOG_COLUMNS = ["trade_date", "symbol", "kind", "signal", "state", "price",
                      "support", "resistance", "note", "result"]
CATALYST_STATUS_COLUMNS = ["trade_date", "symbol", "status", "reason",
                           "impact", "confidence", "type", "source_grade", "cross", "fetched_at"]

_CATALYST_STATUS_EXTRA = {
    "impact": "TEXT",
    "confidence": "TEXT",
    "type": "TEXT",
    "source_grade": "TEXT",
    "cross": "INTEGER",
    "fetched_at": "TEXT",
}

#: advice_archive 扩列(方案 §7.2)。已有库 ALTER 补列;新库由 _SCHEMA 建表时带出。
_ADVICE_ARCHIVE_EXTRA = {
    "source": "TEXT DEFAULT 'builtin'",
    "run_id": "TEXT",
}


def connect(db_path: str | Path | None = None) -> sqlite3.Connection:
    """打开数据库连接。`db_path=None` 时按 `ALPHAPRISM_DB` → `DEFAULT_DB` 解析。

    ⚠️ **默认值在调用时解析,不写成参数默认值**。写成
    `def connect(db_path=DEFAULT_DB)` 会在**导入时**绑定,导致:
      - 测试无法用 `monkeypatch.setattr(db, "DEFAULT_DB", tmp)` 重定向;
      - 实测后果:pytest 里调用 `connect()` 的生产代码路径会**直接读写真实库**
        (已确认 21 处调用触碰生产库,并因此在生产库建出空表)。
    改成调用时解析后,测试可安全重定向(见 tests/conftest.py 的隔离夹具)。

    ⚠️ **环境变量 `ALPHAPRISM_DB` 优先于 `DEFAULT_DB`**(2026-09 补):
    它给**临时脚本 / 冒烟验证 / 手工排查**一条安全的重定向通道 ——
    实测已再次踩到同类坑:一次"只是想看看看板接口通不通"的脚本直接对生产库
    跑 `init_db()`,在生产库建出了 7 张空表(数据零改动,但 schema 被提前改)。
    有了这个开关,这类脚本只需 `set ALPHAPRISM_DB=<tmp>` 即可完全隔离。
    """
    if db_path is not None:
        path = Path(db_path)
    else:
        path = Path(os.environ.get("ALPHAPRISM_DB") or DEFAULT_DB)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(_SCHEMA)
    _migrate_catalyst_status(conn)
    _migrate_advice_archive(conn)
    _migrate_news(conn)
    conn.commit()


def _migrate_news(conn: sqlite3.Connection) -> None:
    """新闻流水线 v4 的列级迁移(`pre_state` 扩列)。幂等。

    DDL 归属见 docs/盘前方案-实施方案.md §4.4:新表 DDL 在上面的 `_SCHEMA`,
    列级迁移在 `news/migrate.py`。此处**只接线,不实现**——避免两处真相源。
    失败不阻断 `init_db`(旧库缺列时盘前应能降级运行,而不是整个起不来)。
    """
    try:
        from .news.migrate import migrate as _news_migrate

        _news_migrate(conn)
    except Exception:                                    # noqa: BLE001
        logging.getLogger(__name__).warning("news 迁移跳过(不阻断建库)", exc_info=True)


def _migrate_catalyst_status(conn: sqlite3.Connection) -> None:
    """catalyst_status 扩列(方案 M4):已有库 ALTER 补列(impact/confidence/type 等)。"""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(catalyst_status)").fetchall()}
    for name, decl in _CATALYST_STATUS_EXTRA.items():
        if name not in cols:
            conn.execute(f"ALTER TABLE catalyst_status ADD COLUMN {name} {decl}")


def _migrate_advice_archive(conn: sqlite3.Connection) -> None:
    """advice_archive 扩列(方案 §7.2):补 source/run_id,供按建议来源分层统计。

    幂等。缺列时补 DEFAULT 'builtin'——历史归档行天然是内置规则来源,
    补 builtin 才是**如实**标注(而不是留空让下游误判为"未知来源")。
    """
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(advice_archive)").fetchall()}
    for name, decl in _ADVICE_ARCHIVE_EXTRA.items():
        if name not in cols:
            conn.execute(f"ALTER TABLE advice_archive ADD COLUMN {name} {decl}")


# --------------------------------------------------------------- 标的板块身份

PROFILE_COLUMNS = ["symbol", "kind", "sectors", "sources", "resolve_status",
                   "in_pool", "resolved_at", "updated_at"]


def upsert_profile(
    conn: sqlite3.Connection,
    symbol: str,
    kind: str | None,
    sectors: list[str],
    sources: dict | None = None,
    resolve_status: str = "ok",
    touch_resolved: bool = True,
) -> None:
    """写入/更新一条标的身份。

    本函数只在「该标的确在池内」时被调用(resolve_one / sync_profiles 的池内成员),
    故冲突时**显式把 in_pool 置回 1**——否则「删除后再加回来」的标的会残留
    in_pool=0,身份看似存在却在所有查询里被过滤掉(静默失效)。

    touch_resolved=False 用于「只翻转 in_pool」的场景:软删不应把
    resolved_at 刷新成现在——那会让审计字段谎称"刚解析过"。
    """
    import json

    now = "datetime('now','localtime')"
    resolved_expr = now if touch_resolved else "resolved_at"
    conn.execute(
        f"""
        INSERT INTO instrument_profile
            (symbol, kind, sectors, sources, resolve_status, in_pool, resolved_at, updated_at)
        VALUES (?, ?, ?, ?, ?, 1, {now}, {now})
        ON CONFLICT(symbol) DO UPDATE SET
            kind           = excluded.kind,
            sectors        = excluded.sectors,
            sources        = excluded.sources,
            resolve_status = excluded.resolve_status,
            in_pool        = 1,
            resolved_at    = {resolved_expr},
            updated_at     = {now}
        """,
        (symbol, kind,
         json.dumps(sectors or [], ensure_ascii=False),
         json.dumps(sources or {}, ensure_ascii=False),
         resolve_status),
    )


def set_in_pool(conn: sqlite3.Connection, symbol: str, in_pool: bool) -> None:
    """软删/恢复:只翻 in_pool,不刷新 resolved_at。"""
    conn.execute(
        "UPDATE instrument_profile SET in_pool = ?, "
        "updated_at = datetime('now','localtime') WHERE symbol = ?",
        (1 if in_pool else 0, symbol),
    )


def load_profiles(conn: sqlite3.Connection, in_pool_only: bool = True) -> dict[str, dict]:
    """读回身份表,JSON 字段解码;供反查/关键词派生使用。"""
    import json

    sql = "SELECT * FROM instrument_profile"
    if in_pool_only:
        sql += " WHERE in_pool = 1"
    out: dict[str, dict] = {}
    for r in conn.execute(sql).fetchall():
        d = dict(r)
        for k in ("sectors", "sources"):
            try:
                d[k] = json.loads(d.get(k) or "null") or ([] if k == "sectors" else {})
            except (ValueError, TypeError):
                d[k] = [] if k == "sectors" else {}
        out[d["symbol"]] = d
    return out


def upsert_ths_industry(conn: sqlite3.Connection, rows: Iterable[Sequence]) -> int:
    """整表覆盖行业指数层级(rows: (code, name, level, parent_code))。"""
    now = conn.execute("SELECT datetime('now','localtime')").fetchone()[0]
    filled = [(r[0], r[1], r[2], r[3], now) for r in rows]
    return upsert_rows(conn, "ths_industry",
                       ["code", "name", "level", "parent_code", "updated_at"], filled)



def upsert_rows(
    conn: sqlite3.Connection,
    table: str,
    columns: Sequence[str],
    rows: Iterable[Sequence],
) -> int:
    """整窗覆盖式 upsert(INSERT OR REPLACE),返回写入行数。"""
    rows = list(rows)
    if not rows:
        return 0
    placeholders = ",".join("?" * len(columns))
    sql = f"INSERT OR REPLACE INTO {table} ({','.join(columns)}) VALUES ({placeholders})"
    conn.executemany(sql, rows)
    return len(rows)


def upsert_etf(conn: sqlite3.Connection, symbol: str, name: str, category: str) -> None:
    conn.execute(
        """
        INSERT INTO etf (symbol, name, category, in_pool, added_at, updated_at)
        VALUES (?, ?, ?, 1, datetime('now','localtime'), datetime('now','localtime'))
        ON CONFLICT(symbol) DO UPDATE SET
            name = excluded.name,
            category = excluded.category,
            updated_at = datetime('now','localtime')
        """,
        (symbol, name, category),
    )


def sync_watchlist(conn: sqlite3.Connection, symbols: list[str]) -> None:
    """etf.in_pool 与配置跟踪池对齐:池内=1,池外=0。"""
    conn.execute("UPDATE etf SET in_pool = 0")
    if symbols:
        placeholders = ",".join("?" * len(symbols))
        conn.execute(f"UPDATE etf SET in_pool = 1 WHERE symbol IN ({placeholders})", symbols)


def log_fetch(
    conn: sqlite3.Connection,
    source: str,
    scope: str,
    start: str | None,
    end: str | None,
    rows: int | None,
    status: str,
    error: str | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO fetch_log (run_ts, source, scope, start, end, rows, status, error)
        VALUES (datetime('now','localtime'), ?, ?, ?, ?, ?, ?, ?)
        """,
        (source, scope, start, end, rows, status, error),
    )
