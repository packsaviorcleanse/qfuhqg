# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""P1 提示词层:15 类枚举 + 8 条消歧规则 + 输出 JSON schema。

**单一事实源**:枚举的中文对照表从 `contract.py` 的封闭枚举派生,由单测锁住
(键集合必须与枚举逐字相等)——提示词与契约不可能各自漂移。

**消歧规则是数据,不是散文**(`DISAMBIGUATION_RULES`):同一份规则
既渲染进提示词,又给 P2 的自洽性检查第 6 项当探针(§2.6)——一处定义两处用。

**提示词的职责边界**:只定义"目标与产出格式",不预设调用次数与流程
(目标形态 §2.3)。所以这里没有"请按 3 步做"这类编排,只有枚举、规则和 schema。
"""
from __future__ import annotations

from .contract import (
    ENTITY_ROLE, ENTITY_TYPE, EVENT_TYPE, GROUP_CONFIDENCE, POLARITY, SCOPE,
    SEVERITY, TRANSMISSION, BatchInput, LabelItem, Msg, PoolView,
)

# ---------------------------------------------------------------- 枚举中文对照
# ⚠️ 键集合必须与 contract 的封闭枚举**逐字相等**——由 tests/test_news_agent.py
#    的 test_glossary_covers_every_enum_value 锁住(提示词与契约不得漂移)。

SCOPE_CN = {
    "macro_policy": "宏观与政策(全市场敏感)",
    "industry": "行业与产业",
    "company": "公司基本面",
}

POLARITY_CN = {
    "bullish": "利好",
    "bearish": "利空",
    "neutral": "中性",
}

SEVERITY_CN = {
    "high": "高",
    "medium": "中",
    "low": "低",
}

TRANSMISSION_CN = {
    "liquidity": "流动性",
    "risk_appetite": "风险偏好",
    "supply_chain": "产业链",
    "sentiment": "情绪",
    "fx": "汇率",
    "policy": "政策",
    "commodity": "大宗商品",
    "other": "其他(逃生口)",
}

ENTITY_TYPE_CN = {
    "country": "国家",
    "central_bank": "央行",
    "government_agency": "政府机构(财政部/发改委/商务部等)",
    "regulator": "监管机构(证监会/SEC/交易所)",
    "international_org": "国际组织(IMF/世界银行/OPEC/WTO)",
    "index": "指数",
    "indicator": "统计指标",
    "industry": "行业/板块(**大宗商品的板块也用它**,如「能化板块」)",
    "company": "公司",
    "person": "政治人物",
    "other": "其他(逃生口:**单个大宗商品/期货品种**放这里,如「焦煤期货」)",
}

ENTITY_ROLE_CN = {
    "actor": "主体(做这件事的)",
    "target": "对象(被施加的)",
    "affected": "受影响方",
}

#: 事件类型的中文对照。**按性质分四组**,顺序即提示词里的呈现顺序。
EVENT_TYPE_CN = {
    # 政策类 5
    "monetary_policy": "货币政策(利率、准备金、公开市场操作)",
    "fiscal_policy": "财政政策(财政支出、税收、国债发行)",
    "regulatory_action": "监管处罚(立案、调查、处罚、退市、牌照)",
    "sanction": "制裁(出口管制、实体清单、禁令)",
    "tariff": "关税(加征、豁免、贸易协议、配额)",
    # 公司类 6
    "corporate_earnings": "公司财报(业绩、预告、指引)",
    "mna": "并购(收购、合并、重组)",
    "product_launch": "产品发布(新品、获批、上市)",
    "contract_order": "合同订单(中标、签约、大额订单)",
    "equity_change": "股权变动(增减持、回购、定增、股权转让)",
    "rating_change": "评级变动(评级、目标价调整)",
    # 外部类 3
    "geopolitics": "地缘政治(军事行动、外交、冲突)",
    "data_release": "数据发布(经济数据、统计指标)",
    "price_echo": "价格播报(仅播报价格已发生的变动,**没有事件**)",
    # 兜底 1
    "other": "其他(兜底)",
}

GROUP_CONFIDENCE_CN = {
    "high": "高(基本可判定为同一事件)",
    "medium": "中",
    "low": "低(拿不准 → 交给二次仲裁)",
}


# ---------------------------------------------------------------- 消歧规则
# 枚举的难点不是"列全",是**边界重叠**——8 条交界处均实测存在(目标形态 A.5.1)。
# `probe` 供 P2 自洽性检查第 6 项用:若某条标签的 event_type 命中 probe 条件,
# 说明它可能违反消歧优先级 → 标 inconsistent(告警,不硬拒)。

DISAMBIGUATION_RULES: tuple[dict, ...] = (
    {
        "left": "sanction", "right": "regulatory_action",
        "rule": "看主体:针对**国家/境外实体** → sanction;针对**境内市场主体** → regulatory_action",
        "probe": {"event_type": "sanction",
                  "pattern": r"证监会|交易所|立案调查|退市|行政处罚|罚款",
                  "expect": "regulatory_action"},
    },
    {
        "left": "tariff", "right": "sanction",
        "rule": "看手段:**税收/配额** → tariff;**禁令/清单** → sanction",
        "probe": {"event_type": "tariff",
                  "pattern": r"禁令|实体清单|出口管制|禁运|断供",
                  "expect": "sanction"},
    },
    {
        "left": "geopolitics", "right": "sanction",
        "rule": "看是否已有**具体经济手段**:纯军事/外交 → geopolitics;落到制裁措施 → sanction",
        "probe": {"event_type": "geopolitics",
                  "pattern": r"制裁|实体清单|出口管制|禁运",
                  "expect": "sanction"},
    },
    {
        "left": "price_echo", "right": "data_release",
        "rule": "看有无「事件」:只有**价格数字** → price_echo;有**统计口径发布** → data_release",
        # 实测口径(A.5.2):含期货/合约/现货/夜盘/期金/期银 **且** 含涨/跌 → 价格回声
        "probe": {"event_type": "data_release",
                  "pattern": r"(期货|合约|现货|夜盘|期金|期银)[^。]{0,24}(涨|跌)"
                             r"|(涨|跌)[^。]{0,24}(期货|合约|现货|夜盘|期金|期银)",
                  "expect": "price_echo"},
    },
    {
        "left": "corporate_earnings", "right": "rating_change",
        "rule": "看主语:**公司自己披露** → corporate_earnings;**第三方机构评价** → rating_change",
        "probe": {"event_type": "corporate_earnings",
                  "pattern": r"评级|目标价|上调至|下调至",
                  "expect": "rating_change"},
    },
    {
        "left": "mna", "right": "equity_change",
        "rule": "看是否**改变控制权**:控制权变更 → mna;仅股份增减 → equity_change",
        "probe": {"event_type": "equity_change",
                  "pattern": r"控制权|要约收购|借壳|吸收合并",
                  "expect": "mna"},
    },
    {
        "left": "monetary_policy", "right": "fiscal_policy",
        "rule": "看执行主体:**央行** → monetary_policy;**财政部/发改委** → fiscal_policy",
        "probe": {"event_type": "monetary_policy",
                  "pattern": r"财政部|发改委|专项债|减税|税收优惠",
                  "expect": "fiscal_policy"},
    },
    {
        "left": "product_launch", "right": "contract_order",
        "rule": "看是否有**对手方**:单方发布 → product_launch;有签约对象 → contract_order",
        "probe": {"event_type": "product_launch",
                  "pattern": r"中标|签约|订单|供货合同",
                  "expect": "contract_order"},
    },
    {
        # ★ 第 9 条(2026-09-27 新增)。依据:跨模型一致性测试里,三个模型**一致**把
        #   「Akamai涨21%,此前与Anthropic签署116亿美元协议」判成 price_echo ——
        #   而 §3.3 规定 price_echo **不进灯**,于是一条 116 亿美元的协议对灯完全不可见。
        #   根因:原文里"价格数字"与"事件"同时存在,而旧清单**只给了
        #   `price_echo vs data_release` 一条边界**,没给 price_echo vs 公司/政策事件。
        #
        # ⚠️ **实测结论(200 条消融,§13）:改这条规则**没有**改变判定(0 修好 / 1 反向)。**
        #    它留下的真正价值是 `probe` —— 把"价格播报里藏着事件"的判定变成
        #    **可见的 `inconsistent`**,进而在账单上暴露盲区。
        #    规则正文保留,是因为它把**边界定义**补完整了(price_echo 的本义就是"没有事件"),
        #    而不是因为实测它有效。
        "left": "price_echo", "right": "contract_order",
        "rule": "**先看有没有事件,价格只是修饰**:消息里有**主体动作**"
                "(签署/签约/中标/订单/合同/协议/许可/合作)→ contract_order;"
                "**凡有主体动作的事件类型都优先于 price_echo**"
                "(财报/并购/增减持/评级/获批/立案/降准/制裁/关税/地缘同理);"
                "只有「**纯价格数字 + 没有任何主体动作**」才是 price_echo",
        "probe": {"event_type": "price_echo",
                  "pattern": r"签署|签订|签约|中标|订单|供货合同|合同|协议|许可|"
                             r"收购|并购|合并|重组|控制权|要约收购|借壳|吸收合并|"
                             r"私有化|增持|减持|回购|定增|股权转让|"
                             r"财报|业绩|预告|指引|净利润|营收|"
                             r"评级|目标价|上调至|下调至|"
                             r"立案|调查|处罚|罚款|退市|问询|违规|"
                             r"降准|降息|加息|利率决议|关税|制裁|禁令|出口管制|实体清单",
                  "expect": "contract_order"},
    },
)

#: 通用优先级:重叠时按序取**先命中者**(目标形态 §2.1)。
PRIORITY_ORDER: tuple[tuple[str, ...], ...] = (
    ("sanction", "tariff", "geopolitics"),          # 经济手段优先于纯政治
    ("regulatory_action", "corporate_earnings"),    # 监管事件优先于公司披露
    ("mna", "equity_change"),                       # 控制权变更优先于股份变动
    ("price_echo", "data_release"),                 # 纯价格播报优先于数据发布
    # ★ 第 5 组(2026-09-27 新增):**有对手方动作的事件 > 纯价格播报**。
    #   只写实测过的那一条边界(规则 9),**不编造全序** ——
    #   曾写成 13 项的链(`contract_order > … > price_echo`),但链内前 12 项之间
    #   **没有**优先级,渲染出来会误导模型去推断一个不存在的次序。
    #   通用原则("凡有主体动作的事件都优先于 price_echo")写在规则 9 的正文里。
    ("contract_order", "price_echo"),
)


# ---------------------------------------------------------------- 提示词片段

DISCIPLINE = """你是 A 股盘前消息理解器。你**只做一件事:把每条消息翻译成结构化标签**。
筛选、判色、取舍都不归你——那些由下游的确定性规则完成。

【纪律】
1. 只处理本批列出的消息;**只能使用消息里真实出现的 id**,严禁编造 id 或消息。
2. 每条消息产出一个标签。**没把握的字段用 mark_uncertain 标记,不要猜。**
3. 取值必须从下面的封闭枚举里选,输出**英文取值**(不要输出中文,不要自造取值)。
4. 你可以分多次 classify(每次给一部分 id),也可以一次给全批——由你决定。
5. 全部处理完后,**必须用 finalize 显式列出处理过的 id**:
   说"做完了"不算数,列出 id 才算(下游用它算覆盖率)。
6. 每条消息都要有标签:即使没有事件,也要给出 neutral / other 的标签,不要漏。

【预算与粒度 —— 直接决定本批能不能做完】
- 每次调用都计入本批额度,**额度用完该批立刻停止**:已产出的标签作数,
  未处理的消息按"未覆盖"计入降级,灯会因此走灰。
- 所以 classify 要**一次给多条**:建议每次 5–10 条,整批一次给完最好。
  **逐条调用会很快耗光额度**,让后面的消息根本没被分析。
- `lookup_pool` 不占调用额度,需要核对自选池时放心用。
- `finalize` 本身也要占一次调用,别把额度全花在 classify 上。
"""

ACTION_PROTOCOL = """【动作(每步只输出**一个** JSON 对象,不要输出任何其他文字)】
  {"tool":"classify","args":{"items":[…],"groups":[…]}}
        给消息打结构化标签(可多次调用;同一 id 再分类会覆盖前一次)
  {"tool":"lookup_pool","args":{"query":"半导体"}}
        查自选池清单(只读;当你不确定某行业/标的在不在池内时用它)
  {"tool":"self_critique","args":{"message_ids":[12,15]}}
        对指定消息复查一遍(消耗一次调用;查出问题会直接修正并记账)
  {"tool":"mark_uncertain","args":{"id":12,"fields":["severity"]}}
        标记存疑字段(只标记,不改值)
  {"tool":"finalize","args":{"processed_ids":[12,15,…]}}
        声明本批处理完毕 —— **必须列出 id,且必须与已产出标签的 id 完全一致**
"""


def _enum_block(title: str, mapping: dict, values: set | frozenset) -> str:
    lines = [f"{title}:"]
    for k, cn in mapping.items():
        if k in values:
            lines.append(f"  - {k:<20} {cn}")
    return "\n".join(lines)


def _disambiguation_block() -> str:
    lines = ["【消歧规则(边界重叠时按此判定)】"]
    for i, r in enumerate(DISAMBIGUATION_RULES, start=1):
        lines.append(f"  {i}. {r['left']} vs {r['right']} —— {r['rule']}")
    lines.append("")
    lines.append("【通用优先级(重叠时按序取先命中者)】")
    for group in PRIORITY_ORDER:
        lines.append("  " + " > ".join(group))
    return "\n".join(lines)


OUTPUT_SCHEMA = """【classify 的 items 元素 schema(字段缺省即视为空)】
{"id": 1234,                       ← 必填,必须是本批消息里出现过的 id
 "scope": "macro_policy|industry|company",
 "polarity": "bullish|bearish|neutral",
 "severity": "high|medium|low",           ← 程度,与倾向**正交**(利空也可以只是低程度)
 "event_type": "<15 类之一,见上>",
 "entities": [{"name":"原文里的写法","canonical":"标准名",
               "type":"<10 类之一>","role":"actor|target|affected"}],
 "transmission": ["<7 类之一>", …],        ← 可多值;polarity≠neutral 时必须非空
 "pool_impact": {"industries":["<池内行业代码>"],"symbols":["<池内标的代码>"]},
 "event_label": "一句话事件名(自由文本,仅展示)",
 "uncertain_fields": ["<存疑的字段名>"],
 "secondary_events": "次要事件(自由文本,仅展示,可空)",
 "reasoning": "为什么这么判(审计留痕)"}

【groups 元素 schema】
{"message_ids":[1,2],"representative_id":1,"group_confidence":"high|medium|low"}
  只登记**你确信属于同一事件**的消息;拿不准就不要登记(或标 low)。

【硬约束】
- pool_impact 只能从自选池清单里选代码,**池外代码一律不得写入**(会被拒绝);
- polarity 为 bullish/bearish 时,transmission 必须非空(说不出传导渠道 = 判断不成立);
- scope=company 时,entities 里必须有 type=company 的实体;
- event_type=price_echo 时,scope 不得标成 company(它没有公司事件);
- **transmission 只能取上面列出的 8 个渠道值** —— 不要把 event_type 的取值填进去:
  geopolitics / sanction / tariff / monetary_policy / mna 等**都不是**渠道。
  制裁 / 地缘 / 关税类消息的渠道通常填 policy / risk_appetite / supply_chain
  / commodity / sentiment / other 之一;
- **取值必须是上面列出的英文取值,不要自造**。特别注意 `entity.type` 里
  **没有 commodity**:大宗商品/期货品种用 `industry`(板块)或 `other`(单个品种)。
- 单条消息被拒**不会影响同批其他消息**;被拒的原因会回给你,只需重发那一条。
"""


def system_prompt() -> str:
    """系统提示词(单次 run 内静态不变):纪律 + 动作 + 枚举 + 消歧 + schema。"""
    return "\n".join([
        DISCIPLINE,
        ACTION_PROTOCOL,
        _enum_block("【范围 scope(3,逻辑完备)", SCOPE_CN, SCOPE),
        _enum_block("【倾向 polarity(3,逻辑完备)", POLARITY_CN, POLARITY),
        _enum_block("【程度 severity(3,逻辑完备,与倾向正交)", SEVERITY_CN, SEVERITY),
        _enum_block("【传导渠道 transmission(7+other,可多值)", TRANSMISSION_CN, TRANSMISSION),
        _enum_block("【事件类型 event_type(14+other)", EVENT_TYPE_CN, EVENT_TYPE),
        _enum_block("【实体类型 entity.type(10+other)", ENTITY_TYPE_CN, ENTITY_TYPE),
        _enum_block("【实体角色 entity.role(3,逻辑完备)", ENTITY_ROLE_CN, ENTITY_ROLE),
        _enum_block("【分组置信度 group_confidence(3)", GROUP_CONFIDENCE_CN, GROUP_CONFIDENCE),
        _disambiguation_block(),
        OUTPUT_SCHEMA,
    ])


def _pool_block(pool: PoolView) -> str:
    if not pool.industries and not pool.symbols:
        return ("【自选池】\n  (空)—— pool_impact 一律留空,不要填任何代码。")
    lines = ["【自选池(pool_impact 只能从这里选代码,池外代码会被拒绝)】"]
    if pool.industries:
        lines.append("  行业:" + " | ".join(
            f"{i.get('code')} {i.get('name')}" for i in pool.industries))
    else:
        lines.append("  行业:(无)")
    if pool.symbols:
        lines.append("  标的:" + " | ".join(
            f"{s.get('symbol')} {s.get('name')}"
            + (f" [{','.join(s.get('sectors') or [])}]" if s.get("sectors") else "")
            for s in pool.symbols))
    else:
        lines.append("  标的:(无)")
    return "\n".join(lines)


def _cross_ref_block(cross_ref: dict) -> str:
    if not cross_ref:
        return ""
    return ("【跟踪板块最近交易日涨跌(交叉验证用)】\n  "
            + " | ".join(f"{k} {v}" for k, v in cross_ref.items()))


def batch_prompt(inp: BatchInput) -> str:
    """单批的静态上下文:自选池 + 交叉验证参考 + 本批消息。

    与 `system_prompt()` 一起构成每次调用的**静态前缀**;动态部分
    (已产出标签 / 预算 / 观察)由 agent 每步追加(见 `agent.BatchAgent._render`)。
    """
    parts = [_pool_block(inp.pool)]
    cr = _cross_ref_block(inp.cross_ref)
    if cr:
        parts.append(cr)
    parts.append(f"【本批消息(时间倒序,共 {len(inp.messages)} 条)】")
    for m in inp.messages:
        parts.append(f"- id={m.id} [{m.source}] {m.time} {m.text}")
    parts.append("")
    parts.append(f"请处理这 {len(inp.messages)} 条消息,处理完用 finalize 列出处理过的 id。")
    return "\n".join(parts)


# ================================================================ L1(固定流水线)
#
# L1 = **全量、受约束、一次一进一出**的理解层(2026-09-27 两级架构)。
# 与 L0(自主 Agent)的区别只在**调用形状**:
#   - 没有动作空间(不选 classify/lookup_pool/self_critique/mark_uncertain/finalize);
#   - 没有 finalize 往返(覆盖率凭据 = **返回的 id 集合**,由 Workflow 确定性比对);
#   - 输出**只有 7 个字段**(`entities`/`event_label`/`reasoning` 下沉 L2)。
#
# **为什么**:实测那套动作空间在 609 个动作里**只用过 classify 与 finalize**
# (lookup_pool / self_critique / mark_uncertain **各 0 次**),而"调用几次"这一项
# 产出的批大小**不可控**(同一 run 内 36% 的批一次给满 25 条、22% 的批从 1 条开始)。

L1_DISCIPLINE = """你是 A 股盘前消息理解器。把每条消息翻译成结构化标签,**不做筛选、不做取舍**。

【纪律】
1. **只输出一个 JSON 对象**,不要任何其他文字、不要解释、不要 markdown 代码块。
2. 每条输入消息**必须**有且只有一个 item,`id` 原样返回 —— 漏一条就等于那条没被分析。
3. 取值必须从下面的封闭枚举里选,输出**英文取值**,不要自造。
4. 拿不准的字段,把它写进该条的 `uncertain_fields`,**不要猜、也不要漏**。
"""

L1_OUTPUT_SCHEMA = """【输出 schema(紧凑单行;字段缺省即视为空)】
{"items":[
 {"id": 1234,                          ← 必填,原样返回
  "scope": "macro_policy|industry|company",
  "polarity": "bullish|bearish|neutral",
  "severity": "high|medium|low",       ← 程度,与倾向**正交**
  "event_type": "<15 类之一,见上>",
  "transmission": ["<8 类之一>", …],    ← 可多值;polarity≠neutral 时必须非空
  "actor": "事件主体(执行动作的一方)的标准中文名,单个字符串;说不清写空字符串",
  "pool_impact": {"industries":["<池内行业代码>"],"symbols":["<池内标的代码>"]},
  "uncertain_fields": ["<存疑的字段名>"]}
]}

【硬约束】
- `pool_impact` 只能从自选池清单里选代码,**池外代码一律不得写入**;
- `polarity` 为 bullish/bearish 时,`transmission` 必须非空(说不出传导渠道 = 判断不成立);
- `scope=company` 时,`actor` 必须是那家公司(不是行业、不是监管机构);
- `event_type=price_echo` 时,`scope` 不得标成 company(它没有公司事件);
- **`scope` 只能取 macro_policy / industry / company 三者之一** ——
  不要把 geopolitics / price_echo / commodity 之类的值填进 `scope`(那是 event_type 的取值);
- **`transmission` 只能取上面列出的 8 个**渠道值 —— 不要把 event_type 的取值填进去:
  `geopolitics` / `sanction` / `tariff` / `monetary_policy` / `mna` 等**都不是**渠道。
  制裁 / 地缘 / 关税类消息的渠道通常填 `policy` / `risk_appetite` / `supply_chain`
  / `commodity` / `sentiment` / `other` 之一;
- 单条消息被拒**不影响同批其他消息**;被拒的原因会回给你,只需重发那一条。
"""


def l1_system_prompt() -> str:
    """L1 系统提示词。**与 L0 同源**:枚举块与消歧规则都从同一份数据渲染出来。"""
    return "\n".join([
        L1_DISCIPLINE,
        _enum_block("【范围 scope(3,逻辑完备)", SCOPE_CN, SCOPE),
        _enum_block("【倾向 polarity(3,逻辑完备)", POLARITY_CN, POLARITY),
        _enum_block("【程度 severity(3,逻辑完备,与倾向正交)", SEVERITY_CN, SEVERITY),
        _enum_block("【事件类型 event_type(14+other)", EVENT_TYPE_CN, EVENT_TYPE),
        _enum_block("【传导渠道 transmission(7+other,可多值)", TRANSMISSION_CN, TRANSMISSION),
        _disambiguation_block(),
        L1_OUTPUT_SCHEMA,
    ])


def l1_batch_prompt(pool: PoolView, messages: list[Msg],
                    cross_ref: dict | None = None) -> str:
    """L1 单批的静态上下文:自选池 + 本批消息。"""
    parts = [_pool_block(pool)]
    cr = _cross_ref_block(cross_ref or {})
    if cr:
        parts.append(cr)
    parts.append(f"【本批消息(共 {len(messages)} 条)】")
    for m in messages:
        parts.append(f"- id={m.id} [{m.source}] {m.time} {m.text}")
    parts.append("")
    parts.append(f"请标注这 {len(messages)} 条消息,**一条不漏**,只输出一个 JSON 对象。")
    return "\n".join(parts)


def l1_repair_prompt(msgs: list[Msg], reasons: list[str] | None = None) -> str:
    """补发提示词:**只**给被拒/漏掉的几条,要求重发 + **逐条给出上次被拒的原因**。

    ⚠️ **原因必须真的写进来**(2026-10-02 实测修):此前第一行写着"原因见下",
    但下面**什么都没有** —— 模型无从知道自己错在哪,于是补发轮**原样再错一遍**。
    实测:消息 11720(俄粮食出口/制裁)的 `transmission` 填了 `geopolitics`
    (event_type 的取值),补发 2 轮返回**逐字相同**的非法值 → 该批
    `output_invalid` → 整轮 `degraded`,覆盖率 99.93%。

    硬约束里那句"被拒的原因会回给你"由此才成立 —— 否则是**空头承诺**。
    """
    lines = ["下面几条消息的上一次输出**未被接受**,请**只重发这几条**,"
             "仍然只输出一个 JSON 对象。", ""]
    #: 原因条数上限(极长批次的失败原因可能几十条,截断避免把提示词撑爆)
    if reasons:
        lines.append("【上一次被拒的原因(逐条,照它改)】")
        lines += [f"- {r}" for r in reasons[:20]]
        if len(reasons) > 20:
            lines.append(f"- …(另有 {len(reasons) - 20} 条同类原因,一并按上面规则改)")
        lines.append("")
    for m in msgs:
        lines.append(f"- id={m.id} [{m.source}] {m.time} {m.text}")
    return "\n".join(lines)


# ================================================================ L2(增强)
#
# L2 = **增量、可失败**的增强层:只给"会进列表的事件簇代表 + 灯候选"补
# `entities` / `event_label` / `reasoning`。
#
# ⚠️ **灯不依赖 L2** —— L2 挂了只是少一点细节,不会少一次判定。

L2_DISCIPLINE = """你是同一条流水线上的**补充标注员**。下面每条消息**已经有了**粗标签,
你只需要补三样更细的东西,**不要改**已有字段。"""

L2_OUTPUT_SCHEMA = """【输出 schema(紧凑单行)】
{"items":[
 {"id": 1234,
  "entities": [{"name":"原文里的写法","canonical":"标准名",
                "type":"<10 类之一>","role":"actor|target|affected"}],
  "event_label": "一句话事件名(自由文本,仅展示)",
  "importance": <1-5 的整数>,
  "importance_reason": "为什么是这个分(一句话,展示用)",
  "reasoning": "为什么这么判(审计留痕,一句话)"}
]}

【重要性 importance(1-5,只影响列表精选排序,**不影响判定/灯**)】
  5 = 全市场级、方向明确、马上有影响(重大政策落地/突发制裁/军事冲突升级)
  4 = 宏观或行业级、方向明确(加息预期强化/行业级涨价/龙头业绩暴雷)
  3 = 行业级但传导间接 / 公司重大事件但影响偏局部
  2 = 单一公司的一般事件 / 数据与预期基本一致
  1 = 例行播报、价格回声、无明确增量信息

【实体角色(3 类,逻辑完备、无 other)】
  - actor    主体:**执行动作的一方**(一条消息只保留 1 个 actor)
  - target   对象:**把动作改成被动句后能当主语**的那个
             「美国制裁伊朗」→「伊朗被制裁」✓ → target=伊朗
             「美国制裁伊朗,油价上涨」→「油价被制裁」✗ → 油价不是 target
  - affected 受影响方:既非执行者、也非被动句主语,但消息**明说**其处境因此变化的一方
  **拿不准就标 `affected`**(它不参与判定,误标代价最低);确实没有就**不输出**它,不要凑数。
"""


def l2_system_prompt() -> str:
    """L2 提示词。中文对照表与枚举同样从 `contract` 派生(不可能各自漂移)。"""
    return "\n".join([
        L2_DISCIPLINE,
        _enum_block("【实体类型 entity.type(10+other)", ENTITY_TYPE_CN, ENTITY_TYPE),
        L2_OUTPUT_SCHEMA,
    ])


def l2_batch_prompt(pool: PoolView, messages: list[Msg],
                    items: list[LabelItem]) -> str:
    """L2 单批上下文:消息 + **已有的粗标签**(让模型知道不用改什么)。"""
    by_id = {m.id: m for m in messages}
    lines = [_pool_block(pool), "", "【本批消息与其已有标签】"]
    for it in items:
        m = by_id.get(it.id)
        lines.append(f"- id={it.id} [{(m.source if m else '')}] "
                     f"{(m.text if m else '')}")
        lines.append(f"    已有标签: scope={it.scope} polarity={it.polarity} "
                     f"severity={it.severity} event_type={it.event_type} "
                     f"actor={it.actor or '(空)'}")
    lines += ["", f"请给这 {len(items)} 条补 entities / event_label / importance / "
                  "importance_reason / reasoning,一条不漏,只输出一个 JSON 对象。"]
    return "\n".join(lines)


def critique_prompt(messages: list[Msg], items: list[LabelItem]) -> str:
    """self_critique 的提示词:只给被抽查的消息与它们当前的标签,要求**只报修正**。"""
    lines = ["你是同一条流水线上的**复查员**。下面是若干消息与当前的标签判断,请逐条复查。",
             "只输出**需要修正**的项;没有问题的不要输出。修正必须给出理由。",
             ""]
    by_id = {m.id: m for m in messages}
    for it in items:
        m = by_id.get(it.id)
        lines.append(f"【id={it.id}】{(m.text if m else '')}")
        lines.append(f"  当前标签: scope={it.scope} polarity={it.polarity} "
                     f"severity={it.severity} event_type={it.event_type} "
                     f"transmission={it.transmission} "
                     f"pool_impact={{'industries':{it.pool_impact.industries},"
                     f"'symbols':{it.pool_impact.symbols}}}")
        lines.append(f"  当时的理由: {it.reasoning or '(空)'}")
    lines += [
        "",
        "只输出 JSON:",
        '{"verdicts":[{"id":12,"field":"severity","after":"medium","reason":"…"}]}',
        "field 只能是: scope / polarity / severity / event_type / transmission / "
        "pool_impact / entities。取值规则与分类时相同(封闭枚举、池内代码)。",
        "若全部无误,输出 {\"verdicts\":[]}。",
    ]
    return "\n".join(lines)
