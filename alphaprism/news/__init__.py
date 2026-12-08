# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""新闻理解流水线(盘前改造 v4)。

**分层(实施方案 §一)**:
    collect.py   采集:时间窗 + 分页 + 字面去重        —— 无 LLM
    contract.py  契约:dataclass + 封闭枚举 + 校验器    —— 无 LLM
    prompts.py   提示词:15 类枚举 + 8 条消歧规则 + schema
    agent.py     理解:唯一 LLM 面,只做理解不做决定
    trace.py     观测:JSONL 过程面(Agent 原始输出/停法/修正)
    normalize.py 归一化:actor 别名表                  —— 无 LLM
    workflow.py  判定:跨批合并 + 灯 + 覆盖率           —— 无 LLM
    verify.py    验证:标的解析 + N 日应验              —— 无 LLM

**核心纪律**:Agent 只做理解,不做决定;Workflow 只做决定,不做理解。

批次进度:P0 落地 `contract` + `collect`;P1 落地 `prompts` + `agent` + `trace`
(唯一 LLM 面)。`normalize` / `workflow` / `verify` 分别在 P2/P4b。

**离线可测性**:`agent.run_agent()` 的 LLM 决策面经 `next_action` / `chat_fn` 注入,
故全链路可在**不联网、不花 token** 的前提下跑完整测试。
"""
