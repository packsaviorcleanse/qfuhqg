/* TickerView 行情页前端(里程碑6)· Vue 3 + ECharts */
const { createApp } = Vue;

// 浮窗模式(?float=1):pywebview 桌面分身加载时,只渲染悬浮面板、隐藏主界面壳
const FLOAT_MODE = new URLSearchParams(location.search).has("float");
// 不透明深色窗口:窗口=卡片尺寸(无透明边);卡片铺满窗口,圆角由宿主 DWM 裁
const FP_MARGIN = 0;

const api = (path) => fetch(path).then((r) => r.json());

// ECharts 实例的非响应式容器:实例绝不能进 Vue data(响应式 Proxy 会包装它,
// 干扰 echarts 内部状态机与 this 身份比较,是点击钉线后切标的僵死/残影的元凶)。
const _charts = {};

// ---- 跨窗口实时同步(网页看板 ↔ 托盘悬浮面板,同源 BroadcastChannel) ----
// 两窗口各持独立 Vue 状态,此前只能各自等 refreshSec 轮询:自选增删/持仓"持"标/快照标记
// 都会滞后一拍。现改为任一窗口数据更新即广播,另一窗口立即应用(不再二次广播,防回环)。
let _bc = null;
try { _bc = new BroadcastChannel("tickerview-sync"); } catch (e) { /* 旧 WebView 无此 API:静默退化为纯轮询 */ }
function bcSend(type, payload) {
  try { if (_bc) _bc.postMessage({ type, payload }); } catch (e) { /* 忽略 */ }
}

const app = createApp({
  data() {
    return {
      tab: "pm",            // pm 盘前 | pz 盘中 | ph 盘后
      view: "",             // 保留字段(常规视图判断 v-if="!view";全宽视图已随 v3.3 下线移除)
      period: "day",        // day | m30 | min
      indices: [],
      watchlist: [],
      current: "",
      currentQuote: null,
      currentName: "",
      // chart 实例不放 data(响应式 Proxy 会包装 echarts 实例,干扰其内部状态机,
      // 引发点击钉线后切标的的僵死/残影系列问题)——统一走 _charts 非响应式容器。
      // 盘中技术快照(2026-08-22)
      techCode: "",           // 当前选中的快照标的
      // 盘后建议验证(增量4 MVP:懒验证 + 日历,零任务零推送)
      vcDays: [],            // [{trade_date, items:[{symbol,name,anchor_price,state_word,category,signal_type,summary,degraded,out3,move3,out5,move5}]}]
      vcError: "",
      vcLoading: false,
      vcOpenDay: "",         // 展开详情的日期
      vcLoaded: false,       // 已拉取过(切 tab 不再重复触发)
      verifiedNote: "",      // 本次补判条数提示(如"本次补判 N 条到期建议")
      // 盘前视图(市场状态灯 + 隔夜消息;剧本/纪律已随 v3.3 下线)
      mgNews: null,          // 旧链路载荷(仅兼容;新链路不再返回)
      mgHealth: null,        // {fetched_at, stale, latest_ts, all_failed, sources:[{source,ok,rows,error}]}
      mgState: null,         // 旧链路状态卡(T1,盘前方案 v3.3;仅兼容)
      // ---- 盘前改造 v4(新链路):灯 + 事件簇 + 覆盖率 + 运行账单 ----
      mgLamp: null,          // {level,name,hint,reasons,evidence,hits,per_symbol,coverage,hits_n}
      mgEvents: [],          // 事件簇(后端已按事件键归并;命中数按**事件**计)
      mgCoverage: null,      // {ratio,processed_count,total,uncovered_ids,uncovered_reason}
      mgUncoveredText: "",   // 未覆盖原因中文说明
      mgFold: {},            // 折叠区展开状态(按 event_key)
      mgWindow: null,        // {since,until,trade_date,hours,batches,data_*,future_hours,reachable_ratio}
      mgReport: null,        // 运行账单(batches/calls/coverage/降级)
      mgFallback: [],        // 兜底路径的疑似命中(Agent 失败时;只展示,不进灯)
      mgFallbackUsed: false,
      mgError: "",
      mgLoading: false,
      mgRunAt: "",           // 上次分析完成时刻(读库路径;时效显式区分,§4⑥)
      mgCurrent: true,       // 该轮是否覆盖"今日"(false = 尚未分析今日)
      mgRefreshing: false,   // 正在重跑全流水线(POST /api/morning/refresh)
      mgEmptyMsg: "",        // 诚实空态文案(库里还没有任何一轮)
      mgPicks: {},           // 精选载荷(后端 curate.build_picks;宏观/每标的 top)
      mgEvidenceOpen: false, // 市场状态卡的依据行折叠(默认收起)
      mgShowAll: false,      // false = 精选视图;true = 全量列表
      mgFilterSym: "",       // 按标的筛选命中的消息(点标的行小灯触发)
      mgCompact: true,       // 列表密度:紧凑(正文 1 行)| 舒适(2 行);默认紧凑
      // ---- 数据看板(P5,目标形态 §七)----
      dbBoards: {},          // {key: {...板块数据}}
      dbDetail: {},          // {key: {rows:[...]}} 下钻明细(按需拉)
      dbLoading: false,
      dbError: "",
      dbLoaded: false,       // 懒刷新:进过 tab 才拉
      // 排行面板显示条数(参考图 Show 10/20/50/All):纯前端截断,不动接口
      dbShow: { type: 10, reason: 10, actor: 10 },
      // 自选股管理(§5.6)
      newSym: "",
      sugOpen: false,        // 标的搜索联想下拉(同花顺式:名称/拼音/代码)
      sugItems: [],          // 候选 [{symbol,name,market,kind,pinyin}]
      sugActive: -1,         // 键盘高亮行
      sugTimer: null,        // 输入防抖
      sugSeq: 0,             // 响应竞态防护:只认最后一次击键的响应
      // 设置(重构为居中弹窗 Modal · 2026-08-29):左侧导航(模型/持仓/通用)+ 右侧内容区
      settingsOpen: false,    // 弹窗开关(右上角「设置」按钮;X/遮罩/Esc 关闭)
      settingsPane: "model",  // 当前面板键: model | holdings | general
      // 模型面板:LLM 配置可编辑表单(/api/llm 读写)
      llmProfiles: [],        // [{uid,provider,model,base_url,has_key,testState}] 编辑列表
      llmKeys: [],            // [{provider,set,masked,input,visible,plain}] API Key 卡片
      llmDefaultUrls: {},     // provider -> 默认 Base URL(/api/llm 返回)
      llmError: "",
      llmSavedAt: "",
      llmSaving: false,
      editingUid: "",         // 正在行内编辑的 uid
      editingRow: null,       // {provider,model,base_url,key,keyVisible,hasKey}
      llmListExpanded: false, // 模型列表折叠态:默认只显示前 5 条,「展开」看全部
      llmTesting: {},         // uid -> bool 测试中
      llmTestMsg: {},         // uid -> {ok,text}
      testMsg: null,          // 编辑表单内测试结果 {ok,text}
      testLoading: false,
      dragUid: "",            // 拖拽排序:被拖行的 uid
      dragOverUid: "",        // 拖拽排序:当前悬停目标行 uid
      advOpen: false,         // 高级配置说明卡片展开
      advMsg: "",
      _uidSeed: 0,
      // 数据源密钥(同花顺等行情数据源,/api/datasource 读写)
      dsKeys: [],             // [{source,set,masked,input,visible}]
      dsSaving: false,
      dsSavedAt: "",
      // 设置(MVP):持仓卡 + 账户(架构 §八)
      holdings: [],
      account: { total_capital: "", cash: "" },
      settingsMsg: "",
      acctSaved: "",
      acctSaving: false,
      holdForm: { symbol: "", cost: "", quantity: "", status: "持仓" },
      // 设置:刷新间隔(秒,顶部指数 + 候选股池轮询;存 config/web.yaml)
      refreshSec: 12,
      refreshSaved: "",
      refreshSaving: false,
      _pollTimer: null,
      _started: false,
      wlMsg: "",
      wlError: "",
      // 盘中技术快照两张卡(2026-08-22):数据快照(确定性)+ 深入分析(LLM),完全独立
      // 2026-09-04 盘中模式切换:ETF 模式 / 个股模式(风险解读),标签过滤 chips 与按钮
      snapMode: "etf",        // 'etf' | 'stock'(仅 UI 状态,类型判定以后端 _snapshot_kind 为准)
      snapFacts: "",          // 卡1 数据快照(程序计算,不经过 LLM)
      snapFactsError: "",
      snapFactsLoading: false,
      snapAt: "",             // 最近一次快照数据时点(HH:MM)
      snapAnalysis: "",       // 卡2 深入分析(LLM 多周期矛盾推演)
      snapAnalysisError: "",
      snapAnalysisLoading: false,
      snapAnalysisAt: "",     // 深入分析基于的数据时点(HH:MM,30s 缓存/自动刷新)
      snapSignal: null,       // 一句话信号(确定性,规则引擎,与盘后验证同源)
      // NL2Strat 接入盘中:本标的的建议来源。builtin=系统默认;user_strategy=用户接的策略
      snapSource: "builtin",
      snapStrategyLabel: "",
      snapVerdict: null,    // {fired, tri, rule} tri=null=此规则盘中无法判定
      snapFloor: null,     // 风控底座(独立于策略的强制层):{active,level,blocked_add,conflict,...}
      stUnbinding: false,   // 断开策略请求中
      stBindError: "",      // 断开失败提示(不占快照卡的错误位,免得把快照顶掉)
      cfMarkdown: "",         // 卡3 反事实推演(盘后·情景分支,手动触发,非建议)
      cfError: "",
      cfLoading: false,
      snapError: "",          // 推送错误
      snapPushing: false,
      dayRows: [],      // 当前标的日K rows(供量比/均量/叠线计算)
      // 悬浮面板(里程碑7):markers[code] = facts 接口返回的确定性 panel 段
      markers: {},          // { code: {status_word, scenario, risk, anchors, ok, updated_at} }
      markersTime: {},      // { code: "HH:MM" } 最近一次成功生成时间
      refreshCode: "",      // 正在单只生成快照的标的
      floatOnlyHeld: false, // 「仅持仓」过滤(显示层,存 localStorage)
      floatCols: { marker: true, chg: true, turn: false, vol: false, amt: false },
      floatMode: false,     // 浮窗模式(?float=1):仅渲染悬浮面板
      panelStartHidden: false, // 托盘:启动即藏入系统托盘(存 config/web.yaml)
      autoStart: false,       // 开机自启(Windows 启动项)
      // ===== 策略工作台(NL2Strat):一句话出回测 =====
      n2sText: "",
      n2sExamples: [
        "中微公司,2024年全年,收盘突破20日高点全仓买入,跌破成本8%止损清仓",
        "159516,2023-01-01到2024-12-31,收盘突破20日高点全仓买入,跌破成本8%止损清仓",
        "159516,2024年全年,价格回落到20日均线以下就清仓,重新站上20日均线再满仓",
        "515790,2024-06-01到2025-06-01,单日跌幅超过3%次日开盘买入一半,反弹10%止盈",
        "159516,159915,159928,2024年全年,收盘突破20日高点全仓买入,跌破成本8%止损清仓",
      ],
      n2sJob: null,           // 运行态聚合 {run_id,state,questions,result,error,cancelling}
      n2sEvents: [],          // 累积 trace 事件(步骤条 + 日志)
      n2sAnswer: "",          // 追问输入框
      n2sAskDetail: "",       // 追问原文展开的 qid(白话追问卡的技术详情)
      n2sBusy: false,         // 发起运行请求中
      n2sError: "",
      n2sMsg: "",             // 复制等轻提示
      n2sRuns: [],            // 历史运行列表
      n2sDetail: null,        // 历史回看详情(落库记录)
      n2sTechOpen: false,     // 失败态"技术日志"折叠(R1:默认只给白话)
      n2sYamlOpen: false,     // R3:策略 YAML 高级折叠(默认收起,展示面让给翻译对照)
      n2sEditRows: null,      // R8-2 解读卡编辑态:非 null = [{id,text,label}] 行内编辑中
      n2sGuide: null,         // R5 支持的表达清单(词库维度表驱动,setTab 懒加载一次)
      n2sGuideOpen: false,    // R5 引导折叠(默认收起:不要求学格式,三出口兜底)
      n2sBatch: null,         // R6① 多标的对比:{id,symbols,runs,ranking,done}
      n2sBatchPollTimer: null,
      n2sPollTimer: null,
      // 接到盘中 · 确认层状态(D5 登记模式:必须显式勾选确认,服务端也校验)
      n2sConnect: false,
      n2sConnectInfo: null,   // connect-info 载荷:{symbol,rules,metrics,disclosures,label}
      n2sConnectLoading: false,
      n2sConnectBusy: false,
      n2sConnectAck: false,
      n2sConnectError: "",
      n2sConnectMsg: "",
    };
  },

  computed: {
    // ===== 数据面板(全宽看板):9 板块按重要性落位 =====
    // 顺序 = 「这个数字错了会不会让我做错决策」:能不能信(应验/回声/覆盖)
    // → 会不会变好(alpha/critique)→ 异常时才看(兜底/调用/实体/枚举)。
    dbHas() { return Object.keys(this.dbBoards || {}).length > 0; },
    dbV() { return (this.dbBoards || {}).verification || null; },
    dbEcho() { return (this.dbBoards || {}).price_echo || null; },
    dbCov() { return (this.dbBoards || {}).coverage || null; },
    dbFb() { return (this.dbBoards || {}).fallback || null; },
    dbCalls() { return (this.dbBoards || {}).calls || null; },
    dbCrit() { return (this.dbBoards || {}).critique || null; },
    dbEnums() { return (this.dbBoards || {}).enums || null; },
    dbActors() { return (this.dbBoards || {}).actors || null; },
    dbAlpha() { return (this.dbBoards || {}).alpha || null; },
    // KPI 顶排:5 个决定"能不能信"的数,空值一律显示「—」并标灰(不画假数)
    dbKpis() {
      const v = this.dbV, e = this.dbEcho, c = this.dbCov;
      const tot = v && v.new && v.new.total ? v.new.total : null;
      const nV = tot ? tot.n : 0;
      const curve = this.dbAlpha && this.dbAlpha.new ? this.dbAlpha.new : [];
      const lastA = curve.length ? curve[curve.length - 1][1] : null;
      return [
        { t: "应验率", v: this.dbRate(nV ? tot.hit_rate : null), cls: this.dbKpiCls(nV ? tot.hit_rate : null, 0.6),
          s: nV ? `${nV} 条已回填验证` : "还没有回填验证,20 个交易日后才有",
          warn: !!(tot && tot.small_sample) },
        { t: "价格播报应验率", v: this.dbRate(e && e.verified ? e.hit_rate : null),
          cls: this.dbKpiCls(e && e.verified ? e.hit_rate : null, 0.6),
          s: e ? `占比 ${this.dbRate(e.rate)}(${e.count}/${e.total})` : "—",
          warn: !!(e && e.small_sample) },
        { t: "平均覆盖率", v: this.dbRate(c && c.avg_coverage), cls: this.dbKpiCls(c && c.avg_coverage, 0.8),
          s: c ? `已跑 ${c.runs} 轮` : "—",
          warn: !!(c && c.small_sample) },
        { t: "消息标签总量", v: (this.dbEnums && this.dbEnums.total_labels) || 0,
          s: `已回填验证 ${nV} 条 · 自检改正 ${(this.dbCrit && this.dbCrit.critique_fixes) || 0} 条`,
          cls: "" },
        { t: "信息层 alpha 累计", v: lastA == null ? "—" : this.pct(lastA * 100),
          cls: lastA == null ? "mute" : (lastA > 0 ? "hot" : "cold"),
          s: curve.length ? `${curve.length} 个点` : "还没有点数",
          warn: !!(this.dbAlpha && this.dbAlpha.small_sample) },
      ];
    },
    // 排行 ①:事件类型应验率(条长=应验率,按样本量降序——样本太少的类型不做结论)
    dbRankType() {
      const v = this.dbV;
      if (!v || !v.new || !v.new.by_event_type) return [];
      return v.new.by_event_type.slice().sort((a, b) => b.n - a.n);
    },
    // 排行 ②:未覆盖原因(条长=占比)
    dbRankReason() {
      const c = this.dbCov;
      return (c && c.reasons) || [];
    },
    // 排行 ③:高频实体(条长=条数)
    dbRankActor() {
      const a = this.dbActors;
      // ★ `unknown` 是库里的字面值(未归一化出主体),**原样显示**:同一列里
      //   US/FED/CN 全是字面值,把它口语化成"没认出主体"会让人误以为那是个
      //   叫"没认出主体"的主体,反而看不出它就是标识符本身。
      return ((a && a.top) || []).map((r) => Object.assign({}, r, {
        label: r.actor_id,
      }));
    },
    // ④ 六张低频小卡:异常时才看的读数(兜底/调用/修正/枚举/实体/价格回声)
    // 标题与提示语**前端自写**白话:后端 note/desc 是给文档和命令行看的活文档,
    // 带 §章节号与内部参数,渲染到用户界面等于泄露实现细节(且章节号会随文档变)。
    // 每格 {v:值, s:读数名, warn:是否异常色, w:可选条宽(0~1)}
    dbMinis() {
      const R = (v) => this.dbRate(v);
      const b = this.dbBoards || {};
      const c = this.dbCrit, k = this.dbCalls, f = this.dbFb;
      const e = this.dbEnums, a = this.dbActors, p = this.dbEcho;
      const ENUM_CN = { event_type: "事件类型", transmission: "传递方式", entity_type: "实体类型" };
      const card = (key, title, hint, cells) => ({
        key, t: title, hint: hint || "", cells: cells || [],
        small: !!(b[key] && b[key].small_sample),
        error: (b[key] && b[key].error) || "",
      });
      return [
        card("critique", "自检改正", "模型自己复查后改动的部分", c ? [
          { v: c.critique_runs, s: "自检次数" },
          { v: c.critique_fixes, s: "改动条数" },
          { v: R(c.fix_rate), s: "每轮改动率" },
          { v: R(c.correct_rate), s: "改对比例", warn: c.small_sample },
        ] : null),
        card("calls", "模型调用", "", k ? [
          { v: k.runs, s: "运行轮次" },
          { v: k.avg_calls, s: "每轮平均调用" },
          { v: k.avg_calls_per_batch, s: "每批平均调用" },
          { v: k.circuit_breaker_runs, s: "中断轮次", warn: k.circuit_breaker_runs > 0 },
        ] : null),
        card("fallback", "降级与兜底", "行情或模型出错时走的备用路径", f ? [
          { v: f.runs, s: "运行轮次" },
          { v: R(f.fallback_rate), s: "走关键词表", warn: f.fallback_rate > 0 },
          { v: R(f.degrade_rate), s: "结果降级", warn: f.degrade_rate > 0 },
          { v: R(f.unavailable_rate), s: "行情数据缺失", warn: f.unavailable_rate > 0 },
        ] : null),
        card("enums", "分类完整度", "other 占比，越低越好", e ? (e.dimensions || []).map((d) => ({
          v: R(d.other_rate), s: `${ENUM_CN[d.field] || d.field} ${d.other}/${d.n}`,
          w: d.other_rate, warn: d.other_rate > 0.2,
        })) : null),
        card("actors", "主体识别", "认出消息里说的是谁", a ? [
          { v: a.total, s: "标签总数" },
          { v: a.unknown, s: "unknown", warn: a.unknown_rate > 0.3 },
          { v: R(a.unknown_rate), s: "unknown 占比", warn: a.unknown_rate > 0.3 },
          { v: a.alias_entries, s: "别名条目" },
        ] : null),
        card("price_echo", "价格播报", "纯报价格的消息,另算", p ? [
          { v: R(p.rate), s: `占比 ${p.count}/${p.total}` },
          { v: p.verified ? R(p.hit_rate) : "—", s: "应验率", warn: p.small_sample },
          { v: (p.suspect && p.suspect.n) || 0, s: "其中藏着事件" },
        ] : null),
      ];
    },

    // ===== 策略工作台(NL2Strat)运行态推导 =====
    n2sActive() {
      // 运行中/待答复 = 活跃作业(轮询进行时)
      return !!(this.n2sJob && (this.n2sJob.state === "running" || this.n2sJob.state === "waiting_input"));
    },
    // 右侧结果视图优先级:活跃作业 > 历史回看;结果对象两者同构(metrics/yaml_text/report/exit_status)
    n2sResult() {
      if (this.n2sJob && this.n2sJob.result) return this.n2sJob.result;
      if (this.n2sDetail) return this.n2sDetail;
      return null;
    },
    n2sYamlText() {
      const r = this.n2sResult;
      return (r && r.yaml_text) || "";
    },
    // 「接到盘中」只在真的交付了策略文件时出现(交付态 + 有 YAML)。
    // UNSUPPORTED/FAILED 等终局没有可接入的东西,给了就是骗人的入口。
    n2sConnectable() {
      const r = this.n2sResult;
      return !!(r && r.exit_status === "READY" && (r.yaml_text || "").trim()
                && !(this.n2sActive));
    },
    stHasMetrics() {
      const m = this.n2sConnectInfo && this.n2sConnectInfo.metrics;
      return !!(m && Object.keys(m).length);
    },
    // R3 翻译对照行(semantic_map):片段原话 ↔ 执行条件白话,后端确定性配对
    n2sMapRows() {
      const r = this.n2sResult;
      return (r && r.semantic_map) || [];
    },
    // R4 基准对照(同期同标的买入持有):metrics.benchmark 后端确定性计算,
    // 随 metrics_json 落库 → 实时与历史回看同构;旧 run 无此字段 → 卡片整体隐藏
    n2sBench() {
      const b = this.n2sResult && this.n2sResult.metrics
        && this.n2sResult.metrics.benchmark;
      return b && b.kind === "buy_hold" ? b : null;
    },
    // R6① 多标的对比:活跃 = 批量存在且未全部终局
    n2sBatchActive() {
      return !!(this.n2sBatch && !this.n2sBatch.done);
    },
    // R6① 汇总表行序:有排行按排行(已交付按收益降序,其余按输入顺序垫底);
    // 完成前没有排行 → 输入顺序
    n2sBatchRows() {
      const b = this.n2sBatch;
      if (!b) return [];
      const byId = {};
      (b.runs || []).forEach((r) => { byId[r.run_id] = r; });
      const order = (b.ranking && b.ranking.length) ? b.ranking
        : (b.runs || []).map((r) => r.run_id);
      return order.map((id) => byId[id]).filter(Boolean);
    },
    // 策略解读卡(R2):标的/区间/规则原话锚点;数据源 = result.intent(后端只给
    // 展示面,白话标签在渲染层映射)。放在指标与报告之前——先回答"听懂了没"。
    // R8-2:卡上"改一下"按钮 → 行内编辑 → 保存即编辑续跑(跳过理解段)。
    n2sCard() {
      const it = this.n2sResult && this.n2sResult.intent;
      if (!it) return null;
      const rules = (it.fragments || []).map((f) => ({
        id: f.id || "",
        label: this.n2sKindLabel(f.kind),
        text: f.text || "",
        inferred: f.origin === "inferred_default",
      }));
      if (!it.symbol && !rules.length) return null;
      return {
        symbol: it.symbol + (it.symbol_name ? `（${it.symbol_name}）` : ""),
        window: (it.start && it.end) ? `${it.start} ~ ${it.end}` : (it.start || it.end || ""),
        rules,
      };
    },
    n2sEditing() {
      // 编辑态:数据源独立于 n2sCard(保存/取消互不污染;新增行 id 为空)
      return this.n2sEditRows;
    },
    n2sResultTitle() {
      const m = { READY: "策略已交付", UNSUPPORTED: "无法表达这句策略(不做猜测近似)",
                  NEEDS_ASK: "等待你的补充", FAILED: "运行失败",
                  EXHAUSTED: "自动修正未能完成" };
      const es = this.n2sResult && this.n2sResult.exit_status;
      return m[es] || "运行结束";
    },
    // 六段步骤条:由累积 trace 事件推导(理解段无事件,默认第一步)
    n2sSteps() {
      const order = ["解析你的描述", "翻译成策略规则", "生成策略草稿", "校验并回测", "核对原话一致性", "生成交付报告"];
      const idx = this._n2sStepIdxOf(this.n2sEvents);
      return order.map((label, i) => ({
        label,
        cls: i < idx ? "done" : (i === idx ? "on" : ""),
      }));
    },
    n2sStepText() {
      if (!this.n2sJob) return "";
      if (this.n2sJob.state === "waiting_input") return "等待你的裁决";
      if (this.n2sJob.cancelling) return "取消中…(等当前步骤结束)";
      const fine = ["解析你的描述", "翻译成策略规则", "生成策略草稿", "校验并回测", "核对原话一致性", "生成交付报告"];
      return fine[this._n2sStepIdxOf(this.n2sEvents)];
    },

    settingsNav() {
      // 设置弹窗左侧垂直导航(点击切换右侧内容区)
      return [
        { key: "model", label: "模型" },
        { key: "holdings", label: "持仓" },
        { key: "general", label: "通用" },
      ];
    },
    floatColDefs() {
      // 可选列定义+顺序(标记默认开;涨跌幅默认开;换手=换手率/量/额默认关)
      return [
        { key: "marker", label: "标记" },
        { key: "chg", label: "涨跌" },
        { key: "turn", label: "换手" },
        { key: "vol", label: "量" },
        { key: "amt", label: "额" },
      ];
    },
    // 模型列表折叠视图(默认前 5 条;新添加/编辑时自动展开到该行可见)
    llmListShown() {
      const LLM_LIST_FOLD = 5;
      if (this.llmListExpanded || this.llmProfiles.length <= LLM_LIST_FOLD) return this.llmProfiles;
      return this.llmProfiles.slice(0, LLM_LIST_FOLD);
    },
    llmListHiddenCount() {
      return Math.max(0, this.llmProfiles.length - this.llmListShown.length);
    },
    llmListFoldable() {
      // 只要列表超过折叠阈值,折叠行(含「收起」)就必须常驻——
      // 不能用 hiddenCount 判断(展开后=0,会把「收起」按钮一起藏掉)
      return this.llmProfiles.length > 5;
    },
    floatWidth() {
      // 自适应宽度:按展示指标列数缩放(仅2列→窄,3列→中,全开→宽)
      // 固定部分:持标签槽24 + 名称68 + 现价58(可容 1315.020 等高价8字符,粗体) + 左右内边距24 = 174
      // 可变部分:每开一列各加其列宽;标记列按 84 估算
      const w = { chg: 48, turn: 40, vol: 42, amt: 46 };
      let width = 174;
      ["chg", "turn", "vol", "amt"].forEach((k) => { if (this.floatCols[k]) width += w[k] + 4; });
      if (this.floatCols.marker) width += 84 + 4;
      return Math.min(Math.max(width, 250), 460);
    },
    floatRows() {
      // 面板展示行 = 自选股池(唯一真源);「仅持仓」过滤为显示层,不新增数据源
      const rows = this.floatOnlyHeld
        ? this.watchlist.filter((w) => this.holdingOf(w.symbol))
        : this.watchlist;
      return rows;
    },
    floatShown() {
      return this.floatRows.length;
    },
    floatUpdated() {
      // 面板整体最近更新时间 = 所有已生成标记的最新时间
      const times = Object.values(this.markersTime);
      return times.length ? "已更新 " + times.reduce((a, b) => (a > b ? a : b)) : "";
    },
    idxDanger() {
      return false; // 大盘破位判定后续里程碑接入
    },
    mgHealthText() {
      // 数据健康 · 标题行:正常态显示"HH:MM 更新 · 新浪N条/东财N条"(单源失败只剩可用源)
      const h = this.mgHealth;
      if (!h) return "";
      if (h.all_failed || h.stale) return "";   // 异常态交给空状态文案
      const ok = (h.sources || []).filter((s) => s.ok);
      const t = (h.fetched_at || "").slice(11, 16);
      const parts = ok.map((s) => `${s.source === "sina" ? "新浪" : "东财"}${s.rows}条`);
      return (t ? t + " 更新 · " : "") + (parts.join("/") || "无数据");
    },
    newsEmptyText() {
      // 空状态一行诚实文案:数据源不可用 / 数据陈旧 / 真无消息
      const h = this.mgHealth;
      if (h && h.all_failed) return "数据源不可用 · 暂无实时消息";
      if (h && h.stale) return `最新消息 ${(h.latest_ts || "").slice(0, 16)} · 数据未更新`;
      return "暂无重要消息";
    },
    mgNewsMerged() {
      // ⚠️ 已废弃(盘前改造 v4):前端不再按 (sector, impact) 合并。
      // 合并改由后端 `news_event` 事件簇下发(§3.1 事件键归并),
      // **命中数按事件计**——前端再合并一次会破坏该口径。保留仅为兼容旧载荷。
      const items = this.mgNews?.items || [];
      return items;
    },
    // ---- 事件簇(新链路:后端已按事件键归并,前端只渲染 + 折叠)----
    evClusters() {
      return this.mgLamp?.hits && this.mgEvents?.length ? this.mgEvents : (this.mgEvents || []);
    },
    windowText() {
      // ★ 窗口显示**必须区分"声称窗口"与"实际拿到"**。
      // 实测:周五 20:00 跑,窗口 [09-24 15:00 .. 09-28 09:15] = 90.25h,
      // 但实际数据只到 09-25 19:56(22.95h = 32%),其中 61.3h 是**未来**。
      // 只标"90.25h"会让人误以为拿到了完整隔夜数据 → 有实际数据时一律并列显示。
      const w = this.mgWindow;
      if (!w) return "";
      const claimed = w.hours || 0;
      const real = w.data_hours;
      if (real == null) return `隔夜窗 ${claimed}h`;
      const fut = w.future_hours || 0;
      const tail = fut >= 1 ? ` · 其中 ${fut.toFixed(1)}h 尚未发生` : "";
      return `隔夜窗 ${claimed}h · 实际拿到 ${real}h(${Math.round((w.reachable_ratio || 0) * 100)}%)${tail}`;
    },
    windowWarn() {
      // 实际跨度不足声称窗口的 60% → 标黄(与覆盖率不足同一套视觉语言)
      const w = this.mgWindow;
      return !!(w && w.data_hours != null && (w.reachable_ratio || 0) < 0.6);
    },
    windowDetail() {
      // 悬浮详情:给出两头边界与数据源回溯能力的差别,便于归因"为什么缺"
      const w = this.mgWindow;
      if (!w || w.data_hours == null) return "";
      const fmt = (s) => (s || "").replace("T", " ").slice(5);
      return `窗口 ${fmt(w.since)} → ${fmt(w.until)}\n`
           + `实际数据 ${fmt(w.data_since)} → ${fmt(w.data_until)}\n`
           + `(源回溯范围 + 窗口内未来时段共同决定可达上限)`;
    },
    reuseText() {
      // ★ 复用读数:本轮省掉了多少"重新理解"。此前完全不可见 ——
      // 于是"周五跑 3 小时、周一再跑还是 3 小时"在界面上没有任何痕迹。
      const r = this.mgReport;
      if (!r || !r.reused_count) return "";
      const b = r.reused_batches ? `/${r.reused_batches} 批零调用` : "";
      return `复用 ${r.reused_count} 条${b}`;
    },
    coverageText() {
      // "覆盖 96%" / "覆盖 72% · 部分批次未分析"(§5.2 覆盖率标注)
      const c = this.mgCoverage;
      if (!c || c.total == null) return "";
      const pct = Math.round((c.ratio || 0) * 100);
      const base = `覆盖 ${pct}%(${c.processed_count}/${c.total} 条)`;
      return c.uncovered_reason ? `${base} · ${this.mgUncoveredText}` : base;
    },
    coverageWarn() {
      const c = this.mgCoverage;
      return !!(c && c.uncovered_reason);
    },
    degradeText() {
      // 灰灯原因文案(灯自身带 reasons;此处兜底拼一句)
      const l = this.mgLamp;
      if (!l) return "";
      if ((l.reasons || []).length) return l.reasons.join(" · ");
      if (l.uncovered_reason_text) return l.uncovered_reason_text;
      return "";
    },
    // ---- 市场状态卡信息分层(2026-10-01):短版进卡片,长版进悬浮 ----
    mgRunAtShort() {
      return this.mgRunAt ? `更新于 ${String(this.mgRunAt).replace("T", " ").slice(5, 16)}` : "";
    },
    coverageShort() {
      const c = this.mgCoverage;
      if (!c || c.total == null) return "";
      return `覆盖 ${Math.round((c.ratio || 0) * 100)}%`;
    },
    reuseShort() {
      const r = this.mgReport;
      if (!r || !r.reused_count) return "";
      return `复用 ${r.reused_count}`;
    },
    degradeShort() {
      const t = this.degradeText;
      if (!t) return "";
      return String(t).split("(")[0].replace(/;$/, "");
    },
    // ⚠️ symHitsShort/symHitsFull 是**带参**函数 → 必须在 methods(同 evCls 的坑)
    // ---- 精选(§5.3)----
    pickMode() {
      // 精选可用 = 没有标的筛选且未展开全量
      return !this.mgFilterSym && !this.mgShowAll;
    },
    mgPicksSections() {
      return (this.mgPicks && this.mgPicks.sections) || [];
    },
    mgFilterName() {
      const s = (this.mgState && this.mgState.per_symbol || [])
        .find((x) => x.symbol === this.mgFilterSym);
      return (s && s.name) || this.mgFilterSym;
    },
    mgVisibleEvents() {
      // 全量视图的可见列表:有标的筛选 → 只看命中的;否则全量
      if (!this.mgFilterSym) return this.mgEvents;
      return (this.mgEvents || []).filter(
        (e) => (e.hits_symbols || []).includes(this.mgFilterSym));
    },
    // ⚠️ evImpactTag/evCls/evSevTag/uncertainText/toggleFold/foldOpen 已移入
    //    methods(2026-10-01):它们**带参数**,写成 computed 会在渲染时炸
    //    ("evCls is not a function")—— 以前没炸只是因为打开页面不拉事件,
    //    `mgEvents.length==0` 时 `v-else-if` 根本不进这段模板。
    todayStr() {
      return this.mgNews?.date || new Date().toISOString().slice(0, 10);
    },
    // 盘后验证:当前展开日期的建议明细
    vcDayItems() {
      const d = this.vcDays.find((x) => x.trade_date === this.vcOpenDay);
      return d ? d.items : [];
    },
    // 一句话信号两行拆分:第一句=现价·状态;其余=动作链(前端展示用,内容仍为确定性)
    l1Lines() {
      const s = this.snapSignal && this.snapSignal.one_sentence;
      return this.splitSentence(s);
    },
    quoteMetrics() {
      // 行情指标条:实时快照 + 日K 量能(量比/MA5量/MA10量)
      const q = this.currentQuote || {};
      const vol = this.dayRows.map((r) => r.v || 0);
      const n = vol.length;
      const avg = (arr) => (arr.length ? arr.reduce((a, b) => a + b, 0) / arr.length : null);
      const lastVol = n ? vol[n - 1] : null;
      const avg5prev = n >= 6 ? avg(vol.slice(-6, -1)) : n > 1 ? avg(vol.slice(0, -1)) : null;
      const volRatio = lastVol != null && avg5prev ? lastVol / avg5prev : null;
      return {
        price: q.last_price, chg: q.price_change_ratio_pct,
        open: q.open_price, high: q.high_price, low: q.low_price,
        volume: q.volume != null ? q.volume / 100 : null,   // 股→手
        amount: q.turnover,
        turnover: q.turnover_ratio_pct,
        volRatio,
        ma5v: n >= 5 ? avg(vol.slice(-5)) : null,
        ma10v: n >= 10 ? avg(vol.slice(-10)) : null,
      };
    },
    snapChips() {
      // 盘中快照 chips 按模式过滤:watchlist 显式 type 优先,否则代码前缀(5/1=ETF)
      const inMode = (w) => {
        const t = w.type || ((/^5|^1/.test(String(w.symbol)) && String(w.symbol).length === 6) ? "etf" : "stock");
        return t === this.snapMode;
      };
      return this.watchlist.filter(inMode);
    },
  },

  methods: {
    setTab(t) {
      this.tab = t; this.view = "";
      if (t === "ph") this.loadVerifyCalendar();
      // 盘前(§4⑥):读库路径毫秒级零成本 → 进 tab 自动拉,打开页面即见上次结果
      if (t === "pm") this.loadMorning();
      // 数据看板**懒刷新**:进入 tab 才拉(看板聚合有成本,不该跟着盘前一起跑)
      if (t === "data") {
        if (!this.dbLoaded) this.loadBoards();
        // 数据面板 DOM 是 v-if 卸载/重挂:回来时容器是新的,两张趋势图须重建
        this.$nextTick(() => this._renderDbCharts());
      } else this._disposeDbCharts();
      if (t === "n2s") {
        this.loadN2sRuns(); if (this.n2sActive) this.startN2sPoll();
        if (this.n2sBatchActive) this.startN2sBatchPoll();
        this.loadN2sGuide();
        // 策略 tab 的 DOM 是 v-if 卸载/重挂:回来时容器是新的,曲线实例须重建
        this.$nextTick(() => this._renderN2sCurve());
      }
      else this.stopN2sPoll();
    },

    // ---- 数据看板(P5)----
    async loadBoards(force) {
      if (this.dbLoading) return;
      if (this.dbLoaded && !force) return;
      this.dbError = ""; this.dbLoading = true;
      try {
        const r = await api("/api/data/boards");
        if (!r.ok) { this.dbError = r.error || "看板聚合失败"; return; }
        this.dbBoards = r.boards || {};
        this.dbLoaded = true;
        // 数据到达后画图(首次进入 tab 时容器已挂载;刷新时直接重画)
        this.$nextTick(() => this._renderDbCharts());
      } finally {
        this.dbLoading = false;
      }
    },
    async loadBoardDetail(key) {
      // 再点一次收起(避免反复拉)
      if (this.dbDetail[key]) {
        const d = { ...this.dbDetail }; delete d[key]; this.dbDetail = d; return;
      }
      try {
        const r = await api("/api/data/board/" + encodeURIComponent(key));
        if (!r.ok) { this.dbError = r.error || "下钻失败"; return; }
        this.dbDetail = { ...this.dbDetail, [key]: r };
      } catch (e) {
        this.dbError = "下钻失败";
      }
    },
    dbDimName(dim) {
      return { by_scope: "按范围", by_severity: "按严重级",
               by_event_type: "按事件类型" }[dim] || dim;
    },
    // ---- 数据面板:派生格式化 ----
    dbRate(v) {
      // 0~1 比率 → 百分比;空值(样本为 0)一律「—」,不显示 0% 冒充有数
      return (v == null || isNaN(v)) ? "—" : Math.round(Number(v) * 100) + "%";
    },
    dbKpiCls(v, good) {
      // good 是**比率**阈值(0~1),与 dbRate 同口径 —— 别传百分数
      if (v == null || isNaN(v)) return "mute";
      return Number(v) >= good ? "ok" : "bad";
    },
    dbDay(s) {
      // X 轴日期只留 MM-DD:整串 YYYY-MM-DD 在窄卡里会互相压叠/被裁
      return String(s || "").slice(5);
    },
    dbRows(list, panel) {
      const n = this.dbShow[panel];
      return (n === "all" || !list) ? (list || []) : list.slice(0, n);
    },
    dbSetShow(panel, n) {
      this.dbShow = { ...this.dbShow, [panel]: n };
    },
    // 排行条宽:按本面板最大值归一(满格=最长的那条)
    dbBarW(v, max) {
      if (v == null || !max) return "0%";
      return Math.max(2, Math.round((Number(v) / max) * 100)) + "%";
    },
    dbMax(list, field) {
      return (list || []).reduce((m, r) => Math.max(m, Number(r[field]) || 0), 0);
    },
    // 分类完整度:未识别占比的条宽(0~1)
    dbRateW(rate) {
      return (rate == null) ? "0%" : Math.max(2, Math.round(Number(rate) * 100)) + "%";
    },
    dbRowText(r) {
      // 下钻行:把关键字段拼成一行。字段随板块不同,做通用兜底。
      // ⚠️ 展示的是给用户看的白话标签(不是库的列名):列名带 n_day/outcome/event_type
      // 这类内部命名,直接显示等于把实现细节漏到界面上。
      const LABELS = {
        trade_date: "日期", message_id: "消息号", target_code: "标的", n_day: "第几日",
        outcome: "结果", excess: "超额", scope: "范围", severity: "严重级",
        event_type: "事件类型", polarity: "方向", actor_id: "主体",
        field: "字段", verdict: "判定", before_val: "改前", after_val: "改后",
        coverage: "覆盖率", uncovered_reason: "未覆盖原因", calls_total: "调用数", run_id: "运行号",
      };
      const parts = [];
      for (const k of Object.keys(LABELS)) {
        if (r[k] !== undefined && r[k] !== null && r[k] !== "") {
          let v = r[k];
          if (k === "excess" && typeof v === "number") v = (v * 100).toFixed(2) + "%";
          if (k === "coverage" && typeof v === "number") v = Math.round(v * 100) + "%";
          parts.push(LABELS[k] + " " + v);
        }
      }
      return parts.join(" · ");
    },

    // ---- 数据面板:两张 ECharts(覆盖率趋势 / alpha 曲线) ----
    // 规矩与 n2s 净值图一致:实例挂在非响应式的 _charts 上,进 tab 时 $nextTick 重建。
    _disposeDbCharts() {
      for (const k of ["dbTrend", "dbAlpha"]) {
        if (_charts[k]) {
          try { _charts[k].dispose(); } catch (e) { /* 忽略 */ }
          _charts[k] = null;
        }
      }
    },
    _dbAxis() {
      return {
        axisLine: { lineStyle: { color: "#232a2d" } },
        axisTick: { show: false },
        axisLabel: { color: "#8a9299", fontSize: 10 },
        splitLine: { lineStyle: { color: "#1a1f20" } },
      };
    },
    _renderDbCharts() {
      if (this.tab !== "data") { this._disposeDbCharts(); return; }
      this.$nextTick(() => { this._drawDbTrend(); this._drawDbAlpha(); });
    },
    // 覆盖率 & 兜底趋势:覆盖率面积(青绿)+ 降级/数据不可用日在曲线上打红点
    _drawDbTrend() {
      const el = this.$refs.dbTrendEl;
      const c = this.dbCov, f = this.dbFb;
      const ser = (c && c.series) || [];
      if (!el || !ser.length) {
        if (_charts.dbTrend) { try { _charts.dbTrend.dispose(); } catch (e) { /* 忽略 */ } _charts.dbTrend = null; }
        return;
      }
      if (!_charts.dbTrend) {
        _charts.dbTrend = echarts.init(el);
        window.addEventListener("resize", () => _charts.dbTrend && _charts.dbTrend.resize());
      }
      const fbByDate = {};
      ((f && f.series) || []).forEach((r) => { fbByDate[r.date] = r; });
      const pts = [];
      ser.forEach((r) => {
        const fb = fbByDate[r.date] || {};
        const tags = [];
        if (fb.degraded) tags.push("结果降级");
        if (fb.unavailable) tags.push("行情数据缺失");
        if (fb.fallback) tags.push("改用关键词表");
        if (tags.length) pts.push({ name: r.date, value: Number(r.coverage || 0) * 100, tags });
      });
      const ax = this._dbAxis();
      _charts.dbTrend.setOption({
        animation: false,
        grid: { left: 40, right: 16, top: 26, bottom: 24 },
        legend: { top: 0, right: 4, itemWidth: 12, textStyle: { color: "#8a9299", fontSize: 11 },
                  data: ["覆盖率"] },
        tooltip: {
          trigger: "axis", backgroundColor: "#11161a", borderColor: "#232a2d",
          textStyle: { color: "#d4d7da", fontSize: 12 },
          formatter: (ps) => {
            const p = ps[0];
            if (!p) return "";
            const r = ser.find((x) => x.date === p.name) || {};
            const hit = pts.find((x) => x.name === p.name);
            return `${p.name}<br/>覆盖率 <b>${Math.round((r.coverage || 0) * 100)}%</b>`
              + `<br/>漏掉 ${r.uncovered == null ? "-" : r.uncovered} 条`
              + (r.reason_text ? `<br/>原因:${r.reason_text}` : "")
              + (hit ? `<br/><span style="color:#f23645">${hit.tags.join(" / ")}</span>` : "");
          },
        },
        xAxis: Object.assign({ type: "category", data: ser.map((r) => r.date),
                               boundaryGap: false }, ax,
                             { splitLine: { show: false },
                               axisLabel: { color: "#8a9299", fontSize: 10,
                                            hideOverlap: true, formatter: (d) => this.dbDay(d) } }),
        yAxis: Object.assign({ type: "value", min: 0, max: 100,
                               axisLabel: { color: "#8a9299", fontSize: 10, formatter: "{value}%" } }, ax),
        series: [
          { name: "覆盖率", type: "line", data: ser.map((r) => Math.round((r.coverage || 0) * 1000) / 10),
            showSymbol: ser.length <= 20, symbolSize: 4, smooth: false,
            lineStyle: { width: 1.8, color: "#55a795" },
            itemStyle: { color: "#55a795" },
            areaStyle: { color: "rgba(85,167,149,.13)" },
            markPoint: pts.length ? {
              symbol: "circle", symbolSize: 9,
              itemStyle: { color: "#f23645", borderColor: "#0b0e0f", borderWidth: 1 },
              label: { show: false }, tooltip: { show: false },
              data: pts,
            } : undefined,
          },
        ],
      }, true);
    },
    // alpha 曲线:新链路面积(青绿)+ 旧口径虚线(灰)——两套口径不合并
    _drawDbAlpha() {
      const el = this.$refs.dbAlphaEl;
      const a = this.dbAlpha;
      const sv = (a && a.new) || [], lv = (a && a.legacy) || [];
      if (!el || sv.length < 2) {
        if (_charts.dbAlpha) { try { _charts.dbAlpha.dispose(); } catch (e) { /* 忽略 */ } _charts.dbAlpha = null; }
        return;
      }
      if (!_charts.dbAlpha) {
        _charts.dbAlpha = echarts.init(el);
        window.addEventListener("resize", () => _charts.dbAlpha && _charts.dbAlpha.resize());
      }
      const ax = this._dbAxis();
      _charts.dbAlpha.setOption({
        animation: false,
        grid: { left: 46, right: 12, top: 22, bottom: 22 },
        legend: { top: 0, right: 4, itemWidth: 12, textStyle: { color: "#8a9299", fontSize: 11 },
                  data: ["新链路", "旧口径"] },
        tooltip: { trigger: "axis", backgroundColor: "#11161a", borderColor: "#232a2d",
                   textStyle: { color: "#d4d7da", fontSize: 12 },
                   valueFormatter: (v) => (v == null ? "-" : (v * 100).toFixed(2) + "%") },
        xAxis: Object.assign({ type: "category", data: sv.map((p) => p[0]), boundaryGap: false }, ax,
                             { splitLine: { show: false },
                               axisLabel: { color: "#8a9299", fontSize: 9, hideOverlap: true,
                                            formatter: (d) => this.dbDay(d) } }),
        yAxis: Object.assign({ type: "value", scale: true,
                               axisLabel: { color: "#8a9299", fontSize: 10,
                                            formatter: (v) => (v * 100).toFixed(1) + "%" } }, ax),
        series: [
          { name: "新链路", type: "line", data: sv.map((p) => p[1]), showSymbol: false,
            lineStyle: { width: 1.8, color: "#55a795" }, itemStyle: { color: "#55a795" },
            areaStyle: { color: "rgba(85,167,149,.13)" } },
          { name: "旧口径", type: "line", data: lv.map((p) => p[1]), showSymbol: false,
            lineStyle: { width: 1.1, color: "#8a9299", type: "dashed" },
            itemStyle: { color: "#8a9299" } },
        ],
      }, true);
    },

    // R5 支持的表达清单:词库维度表白话面,懒加载一次(词库扩容即自动同步)
    async loadN2sGuide() {
      if (this.n2sGuide) return;
      try {
        const r = await api("/api/nl2strat/guide");
        if (r && r.ok && r.guide) this.n2sGuide = r.guide;
      } catch (e) { /* 引导是增强面,加载失败保持收起不提示 */ }
    },

    // ---- R4 基准对照:净值叠线图(实例与主图同规矩:进 _charts 非响应式容器) ----
    _disposeN2sCurve() {
      if (_charts.n2sCurve) {
        try { _charts.n2sCurve.dispose(); } catch (e) { /* 忽略 */ }
        _charts.n2sCurve = null;
      }
    },
    _renderN2sCurve() {
      const b = this.n2sBench;
      const el = this.$refs.n2sCurveEl;
      if (!b || !b.curve || !el) { this._disposeN2sCurve(); return; }
      const sv = b.curve.strategy || [], bv = b.curve.benchmark || [];
      if (sv.length < 2) { this._disposeN2sCurve(); return; }
      const n = sv.length;
      if (!_charts.n2sCurve) {
        _charts.n2sCurve = echarts.init(el);
        window.addEventListener("resize",
          () => _charts.n2sCurve && _charts.n2sCurve.resize());
      }
      // X 轴 = 交易日序号(区间文字在卡片头上,不伪造逐点日期)
      _charts.n2sCurve.setOption({
        animation: false,
        grid: { left: 46, right: 14, top: 30, bottom: 24 },
        legend: { top: 2, right: 6, itemWidth: 14, textStyle: { color: "#9aa5b1", fontSize: 11 },
                  data: ["策略", "买入持有"],
                  // R4.1:图例悬停说明基准口径(ECharts 5.3+ legend.tooltip;两条都给
                  // 文案,避免"策略"项悬停弹出空盒)
                  tooltip: { show: true, backgroundColor: "#11161a", borderColor: "#22303a",
                             textStyle: { color: "#d7dee6", fontSize: 12 },
                             formatter: (p) => p.name === "买入持有"
                               ? "基准策略:回测首日开盘价全仓买入,期末卖出,包含双边交易费用"
                               : "当前策略:按你设定的规则信号买卖(含佣金与滑点)" } },
        tooltip: { trigger: "axis", backgroundColor: "#11161a", borderColor: "#22303a",
                   textStyle: { color: "#d7dee6", fontSize: 12 },
                   valueFormatter: (v) => (v == null ? "-" : Number(v).toFixed(3)) },
        xAxis: { type: "category", data: Array.from({ length: n }, (_, i) => i),
                 axisLabel: { show: false }, axisLine: { lineStyle: { color: "#22303a" } },
                 axisTick: { show: false } },
        yAxis: { type: "value", scale: true,
                 axisLabel: { color: "#7b8794", fontSize: 10,
                              formatter: (v) => Number(v).toFixed(2) },
                 splitLine: { lineStyle: { color: "#182029" } } },
        series: [
          { name: "策略", type: "line", data: sv, showSymbol: false,
            lineStyle: { width: 1.6, color: "#4cc3a5" }, itemStyle: { color: "#4cc3a5" } },
          { name: "买入持有", type: "line", data: bv, showSymbol: false,
            lineStyle: { width: 1.2, color: "#8a9aa8", type: "dashed" },
            itemStyle: { color: "#8a9aa8" } },
        ],
      }, true);
    },

    // ---- 格式化 ----
    fmt(v, d = 3) {
      if (v == null || isNaN(v)) return "-";
      return Number(v).toFixed(d);
    },
    pct(v) {
      if (v == null || isNaN(v)) return "-";
      const n = Number(v);
      return (n > 0 ? "+" : "") + n.toFixed(2) + "%";
    },
    pxCls(v) {
      if (v == null || isNaN(v)) return "flat";
      return Number(v) > 0 ? "up" : Number(v) < 0 ? "down" : "flat";
    },
    shortName(name) {
      // 名称智能化简:去粒子(ETF/LOF/基金/指数/联接/公司名/交易通道),保留主题词原意。
      // 只在剥离粒子后仍超长时,用主题缩写对照表/去描述词进一步收窄;
      // 绝不补省略号——完整原名字段由 name 的 title 兜底。
      if (!name) return "";
      let s = String(name)
        // 1) 后缀/结尾粒子(顺序:先含代码的括号,再 ETF/LOF/基金/指数/联接)
        .replace(/[（(]?\d{6}[）)]?/g, "")
        .replace(/(?:ETF|LOF)/gi, "")
        .replace(/(?:基金|指数|联接|LOF)$/i, "")
        .replace(/(?:$|·)(?:精选|优选|龙头|增强|量化|平滑|主动)$/i, "")
        // 2) 交易通道域名合并:港股通→港股 / 深港通→深股 / 沪港通→沪股
        .replace(/港股通/g, "港股")
        .replace(/深港通/g, "深股")
        .replace(/沪港通/g, "沪股")
        // 3) 基金公司名(CN ETF 常作后缀;中外合资带 · )
        .replace(/(?:华泰柏瑞|国泰|华夏|嘉实|易方达|南方|广发|富国|华宝|天弘|汇添富|博时|招商|银华|鹏华|华安|平安|工银|建信|景顺长城|中欧|万家|前海开源|富国|大成)/g, "")
        .replace(/\s+/g, "");
      if (!s) return "";
      // 4) 已 ≤ 6 字符 → 直接返回(无省略号;6 字如"半导体设备"是完整主题词,保留)
      if (s.length <= 6) return s;
      // 5) 仍超长 → 主题缩写对照表(手维护,来源:常见行业/主题 ETF 简称)
      const abbr = {
        "港股创新药": "港股创新药",
        "中证港股通创新药": "港股创新药",
        "国证半导体芯片": "半导体芯片",
        "中华半导体芯片": "半导体芯片",
        "国证半导体设备": "半导体设备",
        "科创创业50": "科创创业",
        "人工智能": "人工智能",
        "中证人工智能": "人工智能",
        "中证医疗": "医疗",
        "证券公司": "证券",
        "中证军工": "军工",
        "中证白酒": "白酒",
        "中证消费": "消费",
        "中证新能源": "新能源",
        "上证50": "上证50",
        "沪深300": "沪深300",
      };
      for (const [k, v] of Object.entries(abbr)) {
        if (s.includes(k)) { s = v; break; }
      }
      if (s.length <= 6) return s;
      // 6) 极端兜底:按词切分取前 5 字符主题(不补省略号,原意由 title 保证)
      return s.slice(0, 5);
    },
    fmtQuote(snap) {
      return snap && snap.last_price != null ? this.fmt(snap.last_price, 3) : "-";
    },
    snapChg(snap) {
      // 同花顺基金快照涨跌幅字段为 price_change_ratio_pct(非 change_pct)
      return snap ? snap.price_change_ratio_pct : null;
    },
    volRatio(snap) {
      // 快照无直接量比,用换手率近似(列头为「换手」)
      if (snap && snap.turnover_ratio_pct != null) {
        return this.fmt(snap.turnover_ratio_pct, 2) + "%";
      }
      return "-";
    },

    // ---- 数据加载 ----
    async loadIndices() {
      const r = await api("/api/indices");
      if (r.ok) this.indices = r.indices;
    },
    async loadWatchlist(broadcast = true) {
      const r = await api("/api/watchlist");
      if (r.ok && r.items.length) {
        this.watchlist = r.items;
        if (!this.current) this.select(r.items[0].symbol);
        if (!this.techCode) {
          // 默认选中当前模式的首只(可能为空:该模式尚无自选标的)
          const first = this.snapChips[0];
          this.techCode = first ? first.symbol : "";
        }
        // 跨窗口同步:拉到新列表立即广播给另一窗口(悬浮面板/网页看板),消除轮询错拍的延迟
        if (broadcast) bcSend("wl", r.items);
      }
    },
    async select(sym) {
      this.current = sym;
      const w = this.watchlist.find((x) => x.symbol === sym);
      this.currentName = w ? w.name : sym;
      const r = await api("/api/quote?symbol=" + sym);
      if (r.ok) this.currentQuote = r.snapshot;
      this.loadKline();
    },

    // ---- 盘中快照模式切换(2026-09-04 个股模式):切模式清卡并选中该模式首只 ----
    setSnapMode(m) {
      if (this.snapMode === m) return;
      this.snapMode = m;
      // 清空三卡与一句话,防止上个模式的残留内容误导
      this.snapFacts = ""; this.snapFactsError = "";
      this.snapAnalysis = ""; this.snapAnalysisError = ""; this.snapAnalysisAt = "";
      this.snapSignal = null; this.snapAt = "";
      this.snapFloor = null; this.snapVerdict = null;
      this.snapSource = "builtin"; this.snapStrategyLabel = "";
      this.cfMarkdown = ""; this.cfError = "";
      const first = this.snapChips[0];
      // 空模式必须清空 techCode:否则「刷新快照」会对着上一模式的目标刷新
      this.techCode = first ? first.symbol : "";
    },
    selectTech(sym) {
      // 仅切换选中标的不自动拉取(与原 chips 行为一致);跨模式点击时跟随切模式
      const w = this.watchlist.find((x) => x.symbol === sym);
      const t = (w && w.type) || ((/^5|^1/.test(String(sym)) && String(sym).length === 6) ? "etf" : "stock");
      this.snapMode = t === "etf" ? "etf" : "stock";
      this.techCode = sym;
    },

    // ---- 自选股管理(§5.6) ----
    // 标的搜索联想(同花顺式):名称/拼音缩写/代码 → 候选下拉,点选/回车直接入池
    inPool(sym) {
      return this.watchlist.some((w) => w.symbol === sym);
    },
    onSymInput() {
      if (this.sugTimer) clearTimeout(this.sugTimer);
      const q = this.newSym.trim();
      if (!q) { this.sugClose(); return; }
      // 纯6位代码不联想(现状已是直接添加的快捷路径,回车/点按钮即入池)
      if (/^\d{6}$/.test(q)) { this.sugClose(); return; }
      this.sugTimer = setTimeout(() => this.fetchSug(q), 220);
    },
    async fetchSug(q) {
      const seq = ++this.sugSeq;
      try {
        const r = await api("/api/suggest?q=" + encodeURIComponent(q));
        if (seq !== this.sugSeq) return;          // 已有更新的击键,丢弃旧响应
        this.sugItems = (r && r.ok && Array.isArray(r.items)) ? r.items : [];
        this.sugActive = this.sugItems.length ? 0 : -1;
        this.sugOpen = true;
      } catch (e) { /* 联想失败静默,不干扰手动输入 */ }
    },
    sugMove(d) {
      if (!this.sugOpen || !this.sugItems.length) return;
      const n = this.sugItems.length;
      this.sugActive = (this.sugActive + d + n) % n;
    },
    async onSymEnter() {
      const q = this.newSym.trim();
      if (this.sugOpen && this.sugItems.length && this.sugActive >= 0
          && !/^\d{6}$/.test(q)) {
        await this.pickSug(this.sugItems[this.sugActive]);
      } else {
        await this.addSymbol();
      }
    },
    async pickSug(s) {
      this.sugClose();
      this.newSym = "";
      await this.addSymbol(s.symbol, s.name);
    },
    sugClose() {
      this.sugOpen = false;
      this.sugItems = [];
      this.sugActive = -1;
      if (this.sugTimer) { clearTimeout(this.sugTimer); this.sugTimer = null; }
    },
    onSymBlur() {
      // mousedown.prevent 已保证点击候选项先于 blur 生效;延迟兜底纯点击外部收起
      setTimeout(() => { this.sugOpen = false; }, 120);
    },
    async addSymbol(symArg, nameArg) {
      const sym = (symArg || this.newSym).trim();
      if (!sym) { this.wlError = "请输入代码"; return; }
      this.sugClose();
      this.wlError = "";
      this.wlMsg = "";
      try {
        const resp = await fetch("/api/watchlist", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          // 点选候选项时随带名称,后端免一次 fetch_name 兜底
          body: JSON.stringify(nameArg ? { symbol: sym, name: nameArg } : { symbol: sym }),
        });
        const r = await resp.json();
        if (!r.ok) { this.wlError = r.error || "添加失败"; return; }
        this.newSym = "";
        this.wlMsg = r.duplicated ? `${sym} 已在池中` : `已添加 ${r.item.name}(${sym})`;
        await this.loadWatchlist();
      } catch (e) { this.wlError = String(e); }
    },
    async removeSymbol(sym) {
      this.wlError = "";
      this.wlMsg = "";
      // 双向联动:持仓标的禁止从自选池删除(后端同样有 409 保护)
      if (this.holdingOf(sym)) {
        this.wlError = `${sym} 在持仓卡中——请先在「设置」清空该持仓,再删除自选股`;
        return;
      }
      try {
        const resp = await fetch("/api/watchlist?symbol=" + encodeURIComponent(sym), { method: "DELETE" });
        const r = await resp.json();
        if (!r.ok) { this.wlError = r.error || "删除失败"; return; }
        this.wlMsg = `已移除 ${sym}`;
        if (this.current === sym) this.current = "";
        await this.loadWatchlist();
      } catch (e) { this.wlError = String(e); }
    },

    // ---- 设置:持仓卡 / 账户 / key(架构 §八) ----
    holdingOf(sym) {
      return this.holdings.find((h) => h.symbol === sym);
    },
    holdPnL(sym) {
      const h = this.holdingOf(sym);
      if (!h || !h.cost) return null;
      const w = this.watchlist.find((x) => x.symbol === sym);
      const price = w && w.snapshot && w.snapshot.last_price;
      if (price == null) return null;
      return (price / h.cost - 1) * 100;
    },
    fmtPrice3(v) {
      return v == null || v === "" ? "-" : Number(v).toFixed(3);
    },
    // 设置弹窗:打开时刷新一遍数据(持仓/账户/key/LLM/刷新间隔,并收起全宽视图)
    openSettings() {
      this.view = "";
      this.settingsOpen = true;
      document.body.classList.add("modal-open");
      this.loadSettings();
    },
    closeSettings() {
      this.settingsOpen = false;
      document.body.classList.remove("modal-open");
    },
    async loadSettings(config = {}) {
      const [rh, ra] = await Promise.all([
        api("/api/holdings"), api("/api/account"),
      ]);
      if (rh.ok) this.holdings = rh.holdings || [];
      if (ra.ok) this.account = ra.account || { total_capital: "", cash: "" };
      await this.loadLlm();
      this.loadDatasourceKeys();
      this.loadRefreshConfig(config);
      this.loadAutoStart();
    },
    // 数据源密钥(同花顺等):读取脱敏状态
    async loadDatasourceKeys() {
      try {
        const r = await api("/api/datasource");
        if (r.ok) this.dsKeys = (r.sources || []).map((s) => ({ ...s, input: "", visible: false, plain: "" }));
      } catch (e) { /* 服务不可用则忽略 */ }
    },
    // 数据源密钥:查看明文 / 隐藏 / 删除(与模型密钥卡片同构)
    async peekDsKey(k) {
      if (!confirm("显示完整 API Key 可能被周围人看到,确认显示?")) return;
      try {
        const r = await this.postJson("/api/datasource/peek", { source: k.source });
        if (!r.ok) { this.settingsMsg = r.error || "获取失败"; return; }
        k.plain = r.key;
      } catch (e) { this.settingsMsg = String(e); }
    },
    hideDsKey(k) {
      k.plain = "";
    },
    async delDsKey(k) {
      if (!confirm(`删除 ${this.dsName(k.source)} 的密钥?`)) return;
      this.dsSaving = true;
      try {
        const r = await this.postJson("/api/datasource", { clear: [k.source] });
        if (r.ok) {
          this.dsSavedAt = new Date().toTimeString().slice(0, 5) + " 已删除";
          this.settingsMsg = "数据源密钥已删除并生效";
          this.loadDatasourceKeys();
        } else { this.settingsMsg = r.error || "删除失败"; }
      } catch (e) { this.settingsMsg = String(e); }
      finally { this.dsSaving = false; }
    },
    dsName(s) { return { fuyao: "同花顺(行情/异动/热榜)" }[s] || s; },
    // 数据源密钥:保存(留空不修改)
    async saveDatasourceKeys() {
      const body = {};
      let has = false;
      this.dsKeys.forEach((k) => { const v = (k.input || "").trim(); if (v) { body[k.source] = v; has = true; } });
      if (!has) { this.settingsMsg = "请先在输入框填写要更新的 Key"; return; }
      this.dsSaving = true;
      try {
        const r = await this.postJson("/api/datasource", body);
        if (r.ok) {
          this.dsSavedAt = new Date().toTimeString().slice(0, 5) + " 已保存";
          this.settingsMsg = "数据源密钥已保存并生效";
          this.loadDatasourceKeys();
        } else { this.settingsMsg = r.error || "保存失败"; }
      } catch (e) { this.settingsMsg = String(e); }
      finally { this.dsSaving = false; }
    },
    // 仅拉持仓列表(浮窗模式用:持仓标记的唯一数据源,不牵动账户/LLM 等设置项)
    async loadHoldings(broadcast = true) {
      try {
        const r = await api("/api/holdings");
        if (r.ok) {
          this.holdings = r.holdings || [];
          // 跨窗口同步:网页看板增删持仓,悬浮面板"持"标立即跟上(不必等重启/唤醒)
          if (broadcast) bcSend("hold", this.holdings);
        }
      } catch (e) { /* 服务不可用则忽略 */ }
    },
    async loadAutoStart() {
      try {
        const r = await api("/api/panel/autostart");
        if (r.ok) this.autoStart = !!r.enabled;
      } catch (e) { /* 非 Windows / 服务不可用则忽略 */ }
    },
    async loadLlm() {
      // 模型面板:读取生效的 LLM 配置(profiles = 尝试顺序) + 各服务商 key 掩码
      const r = await api("/api/llm");
      if (!r.ok) {
        this.llmError = r.error || "LLM 配置读取失败";
        this.cancelEdit();
        return;
      }
      this.llmProfiles = (r.profiles || []).map((p) => ({ ...p, uid: "p" + (++this._uidSeed), testState: null }));
      this.llmKeys = (r.keys || []).map((k) => ({ ...k, input: "", visible: false, plain: "" }));
      this.llmDefaultUrls = r.default_urls || {};
      this.llmError = "";
      this.cancelEdit();
    },
    // ---- 模型面板:行内编辑(添加/编辑/排序/删除/测试/保存) ----
    defaultUrlOf(provider) {
      return this.llmDefaultUrls[provider] || "";
    },
    addModel() {
      if (this.editingUid) return;                      // 已有编辑行时不允许再开
      const p = { uid: "p" + (++this._uidSeed), order: 1,
                  provider: "zhipu", model: "", base_url: "", has_key: false, isNew: true };
      this.llmProfiles.unshift(p);                      // 新模型放第一位(行业惯例:刚添加的最可能马上用)
      this.llmListExpanded = true;                      // 添加时展开,新行(首位)可见
      this.llmSavedAt = "";
      this.startEdit(p);
      this.$nextTick(() => { const el = this.$refs.editModelInput; if (el) el.focus(); });
    },
    startEdit(p) {
      this.editingUid = p.uid;
      // custom 且已有自定义名(如 deepseek)时回填名称,切回内置服务商则清空
      const known = ["zhipu", "siliconflow", "openrouter"];
      const isKnown = known.includes(p.provider);
      this.editingRow = {
        provider: isKnown ? p.provider : "custom",
        providerName: isKnown ? "" : p.provider,
        model: p.model || "",
        base_url: p.base_url || (this.llmDefaultUrls[isKnown ? p.provider : ""] || ""),
        key: "",
        keyVisible: false,
        hasKey: !!p.has_key,
      };
      this.testMsg = null;
    },
    editModel(p) {
      if (this.editingUid === p.uid) { this.cancelEdit(); return; }
      this.startEdit(p);
      this.llmTestMsg = { ...this.llmTestMsg, [p.uid]: null };
    },
    cancelEdit() {
      // 刚添加、尚未填内容的空行随取消一起移除
      if (this.editingUid) {
        const row = this.llmProfiles.find((x) => x.uid === this.editingUid);
        if (row && row.isNew) {
          this.llmProfiles = this.llmProfiles.filter((x) => x.uid !== row.uid);
        }
      }
      this.editingUid = "";
      this.editingRow = null;
      this.testMsg = null;
    },
    async saveRow() {
      const f = this.editingRow;
      // custom 服务商:以用户填的名称作为 provider 保存(列表展示/Key 归档均用它)
      const provider = f.provider === "custom" ? (f.providerName || "").trim() : f.provider;
      if (!provider || !f.model.trim()) {
        this.testMsg = { ok: false, text: f.provider === "custom" ? "请填写服务商名称与模型名称" : "服务商与模型名称必填" };
        return;
      }
      const baseUrl = (f.base_url || "").trim();
      if (f.provider === "custom" && !baseUrl) {
        this.testMsg = { ok: false, text: "自定义服务商必须填写 Base URL" };
        return;
      }
      const p = this.llmProfiles.find((x) => x.uid === this.editingUid);
      if (!p) return;
      p.provider = provider;
      p.model = f.model.trim();
      p.base_url = baseUrl;
      p.isNew = false;
      const newKey = (f.key || "").trim();
      if (newKey) {
        this.stageKey(provider, newKey);   // 新 Key 暂存,随行保存一起写盘
        p.has_key = true;
      }
      const uid = p.uid;
      this.cancelEdit();
      this.llmTestMsg = { ...this.llmTestMsg, [uid]: null };
      // 行保存即写盘(2026-09-07 用户反馈修复):此前需再点「保存配置」,中途关闭设置弹窗
      // 或重开即被后端配置覆盖,新添加的模型"短暂出现后消失"。现在保存行=保存配置,无两层概念。
      await this.saveLlmConfig();
    },
    stageKey(provider, key) {
      const k = this.llmKeys.find((x) => x.provider === provider);
      if (k) { k.input = key; k.set = true; }
      else { this.llmKeys.push({ provider, set: true, masked: "", input: key, visible: false }); }
    },
    // 拖拽排序(行业标准手柄):把 dragUid 行移动到 drop 目标行位置
    dragStart(p, e) {
      this.dragUid = p.uid;
      if (e.dataTransfer) {
        e.dataTransfer.effectAllowed = "move";
        e.dataTransfer.setData("text/plain", p.uid);
      }
    },
    dragOver(p) {
      if (this.dragUid && this.dragUid !== p.uid) this.dragOverUid = p.uid;
    },
    dragLeave(p) {
      if (this.dragOverUid === p.uid) this.dragOverUid = "";
    },
    dropOn(p) {
      const from = this.dragUid;
      if (!from || from === p.uid) { this.dragUid = ""; this.dragOverUid = ""; return; }
      const arr = this.llmProfiles.slice();
      const i = arr.findIndex((x) => x.uid === from);
      const j = arr.findIndex((x) => x.uid === p.uid);
      if (i < 0 || j < 0) { this.dragUid = ""; this.dragOverUid = ""; return; }
      const [moved] = arr.splice(i, 1);
      arr.splice(j, 0, moved);                 // 插入到目标行位置
      this.llmProfiles = arr;
      this.dragUid = "";
      this.dragOverUid = "";
      // 拖拽排序即写盘(尝试顺序立即生效)
      this.saveLlmConfig();
    },
    dragEnd() {
      this.dragUid = "";
      this.dragOverUid = "";
    },
    baseUrlTitle(p) {
      const url = p.base_url || this.defaultUrlOf(p.provider);
      return p.base_url ? p.base_url : (url ? "默认地址: " + url : "使用内置地址");
    },
    async delModel(p) {
      if (!confirm(`删除模型 ${p.provider} / ${p.model} ?`)) return;
      if (this.editingUid === p.uid) this.cancelEdit();
      this.llmProfiles = this.llmProfiles.filter((x) => x.uid !== p.uid);
      if (this.llmTestMsg[p.uid]) this.llmTestMsg = { ...this.llmTestMsg, [p.uid]: null };
      // 删除即写盘(与行保存一致的即时持久化,关闭弹窗不再丢改动)
      await this.saveLlmConfig();
    },
    // 测试连接:行内(已保存值)/ 编辑表单(当前输入值)
    async testModel(p) {
      const k = this.llmKeys.find((x) => x.provider === p.provider);
      const body = { provider: p.provider, model: p.model, base_url: p.base_url };
      const newKey = k && k.input ? k.input.trim() : "";
      if (newKey) body.key = newKey;
      this.llmTesting = { ...this.llmTesting, [p.uid]: true };
      this.llmTestMsg = { ...this.llmTestMsg, [p.uid]: null };
      try {
        const resp = await fetch("/api/llm/test", {
          method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
        });
        const r = await resp.json();
        this.llmTestMsg = { ...this.llmTestMsg, [p.uid]: { ok: !!r.ok, text: r.ok ? r.message : (r.error || r.message || "测试失败") } };
        // 测试结果驱动状态列:失败 → 已失效(红);成功 → 已配置(绿)
        this.setTestState(p, !!r.ok);
      } catch (e) {
        this.llmTestMsg = { ...this.llmTestMsg, [p.uid]: { ok: false, text: String(e) } };
        this.setTestState(p, false);
      } finally {
        this.llmTesting = { ...this.llmTesting, [p.uid]: false };
      }
    },
    setTestState(p, ok) {
      const row = this.llmProfiles.find((x) => x.uid === p.uid);
      if (row) row.testState = ok ? "" : "fail";
    },
    async testRowForm() {
      const f = this.editingRow;
      if (!f.model.trim()) { this.testMsg = { ok: false, text: "先填写模型名称" }; return; }
      const provider = f.provider === "custom" ? (f.providerName || "").trim() : f.provider;
      if (f.provider === "custom" && !provider) { this.testMsg = { ok: false, text: "请先填写服务商名称" }; return; }
      if (f.provider === "custom" && !(f.base_url || "").trim()) { this.testMsg = { ok: false, text: "自定义服务商必须填写 Base URL" }; return; }
      const body = { provider, model: f.model.trim(), base_url: (f.base_url || "").trim() };
      if ((f.key || "").trim()) body.key = f.key.trim();
      this.testLoading = true;
      this.testMsg = null;
      try {
        const resp = await fetch("/api/llm/test", {
          method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
        });
        const r = await resp.json();
        this.testMsg = { ok: !!r.ok, text: r.ok ? r.message : (r.error || r.message || "测试失败") };
      } catch (e) { this.testMsg = { ok: false, text: String(e) }; }
      finally { this.testLoading = false; }
    },
    // 保存(写 settings.local.yaml + reload 生效)
    async saveLlmConfig() {
      const profiles = this.llmProfiles.map((p) => ({ provider: p.provider, model: p.model, base_url: p.base_url }));
      const keys = {};
      this.llmKeys.forEach((k) => { const v = (k.input || "").trim(); if (v) keys[k.provider] = v; });
      this.llmSaving = true;
      this.llmError = "";
      this.llmSavedAt = "";
      try {
        const r = await this.postJson("/api/llm/save", { profiles, keys });
        if (!r.ok) { this.llmError = r.error || "保存失败"; return; }
        this.llmSavedAt = new Date().toTimeString().slice(0, 5) + " 已保存并立即生效";
        await this.loadLlm();
      } catch (e) { this.llmError = String(e); }
      finally { this.llmSaving = false; }
    },
    async saveKeys() {
      const keys = {};
      this.llmKeys.forEach((k) => { const v = (k.input || "").trim(); if (v) keys[k.provider] = v; });
      if (!Object.keys(keys).length) { this.llmError = "没有需要保存的 Key(输入框留空 = 不修改)"; return; }
      this.llmSaving = true;
      this.llmError = "";
      try {
        const r = await this.postJson("/api/llm/save", { keys });
        if (!r.ok) { this.llmError = r.error || "保存失败"; return; }
        this.llmSavedAt = new Date().toTimeString().slice(0, 5) + " Key 已保存并立即生效";
        await this.loadLlm();
      } catch (e) { this.llmError = String(e); }
      finally { this.llmSaving = false; }
    },
    // API Key 明文查看:先弹安全警告,确认后向后端取明文展示;再点眼睛即收起
    async peekKey(k) {
      if (!confirm("显示完整 API Key 可能被周围人看到,确认显示?")) return;
      try {
        const r = await this.postJson("/api/llm/peek", { provider: k.provider });
        if (!r.ok) { this.llmError = r.error || "获取失败"; return; }
        k.plain = r.key;
      } catch (e) { this.llmError = String(e); }
    },
    hideKey(k) {
      k.plain = "";
    },
    // 删除密钥:后端从 settings.local.yaml 彻底移除该 provider 的 key(不留空串残行)
    async delKey(k) {
      if (!confirm(`删除 ${k.provider} 的密钥?`)) return;
      this.llmSaving = true;
      this.llmError = "";
      try {
        const r = await this.postJson("/api/llm/save", { clear_keys: [k.provider] });
        if (!r.ok) { this.llmError = r.error || "删除失败"; return; }
        this.llmSavedAt = new Date().toTimeString().slice(0, 5) + " 已删除并生效";
        await this.loadLlm();
      } catch (e) { this.llmError = String(e); }
      finally { this.llmSaving = false; }
    },
    // 高级配置:复制配置文件路径(网页端不读取/修改文件内容)
    async copyPath(p) {
      const done = () => { this.advMsg = p + " 已复制到剪贴板"; };
      try {
        await navigator.clipboard.writeText(p);
        done();
      } catch (e) {
        // 降级:隐藏 textarea + execCommand(旧浏览器/非安全上下文)
        try {
          const ta = document.createElement("textarea");
          ta.value = p;
          ta.style.position = "fixed";
          ta.style.opacity = "0";
          document.body.appendChild(ta);
          ta.select();
          document.execCommand("copy");
          document.body.removeChild(ta);
          done();
        } catch (e2) { this.advMsg = "复制失败,请手动复制路径"; }
      }
    },
    postJson(url, body) {
      return fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      }).then((r) => r.json());
    },

    // ===== 策略工作台(NL2Strat):一句话出回测 =====
    // 步骤条游标:由累积事件推导(事件 kind/阶段序列见 nl2strat/trace.py 冻结面)
    _n2sStepIdxOf(evs) {
      let idx = 0;   // 默认:理解语义(understand 段不产 LLM_CALL 事件)
      for (const e of evs || []) {
        const k = e.kind || "";
        const s = String(e.stage || "");
        const to = String(e.to || "");
        if (k === "llm_call") {
          if (s.indexOf("plan") === 0) idx = Math.max(idx, 1);
          else if (s.indexOf("draft") === 0) idx = Math.max(idx, 2);
          else if (s === "repair" || s === "selfcheck") idx = Math.max(idx, 3);
          else if (s.indexOf("semantic") === 0) idx = Math.max(idx, 4);
          else if (s === "synthesize") idx = Math.max(idx, 5);
        } else if (k === "state_transition") {
          if (to === "plan_done") idx = Math.max(idx, 2);
          else if (to === "draft_done") idx = Math.max(idx, 3);
          else if (to === "synthesize_done") idx = Math.max(idx, 5);
        } else if (k === "writeback") {
          idx = Math.max(idx, 5);
        }
      }
      return Math.min(idx, 5);
    },
    async runN2s() {
      const text = this.n2sText.trim();
      if (!text || this.n2sActive || this.n2sBusy) return;
      this.n2sBusy = true; this.n2sError = ""; this.n2sDetail = null; this.n2sMsg = "";
      this.n2sTechOpen = false; this.n2sYamlOpen = false;
      try {
        const r = await this.postJson("/api/nl2strat/run", { text });
        if (!r.ok) {
          this.n2sError = r.error || "发起失败";
          if (r.run_id) this.adoptN2sRun(r.run_id);   // 409:已有运行中作业,直接接管显示
          return;
        }
        if (r.batch) {            // R6①:多个代码 → 多标的对比(同一策略同时跑)
          this.stopN2sPoll();
          this.n2sJob = null;
          this.n2sBatch = { id: r.batch.id, symbols: r.batch.symbols || [],
                            runs: [], ranking: [], done: false };
          this.n2sEvents = []; this.n2sAnswer = "";
          this.startN2sBatchPoll();
          return;
        }
        this.n2sBatch = null; this.stopN2sBatchPoll();
        this.n2sJob = { run_id: r.run_id, state: "running", questions: [],
                        result: null, error: "", cancelling: false };
        this.n2sEvents = []; this.n2sAnswer = "";
        this.startN2sPoll();
      } catch (e) { this.n2sError = "网络错误,请稍后重试"; }
      finally { this.n2sBusy = false; }
    },
    // 接管一个运行中的 run(409 附带 / 历史列表点开运行中条目)
    async adoptN2sRun(runId) {
      try {
        const r = await api("/api/nl2strat/run/" + runId + "?from0=1");
        if (!r.ok) { this.n2sError = r.error || "接管运行失败"; return; }
        this.n2sDetail = null;
        this.n2sJob = { run_id: runId, state: r.state, questions: r.questions || [],
                        result: r.result || null, error: r.error || "", cancelling: !!r.cancelling };
        this.n2sEvents = r.events || [];
        this.startN2sPoll();
      } catch (e) { this.n2sError = "网络错误,请稍后重试"; }
    },
    startN2sPoll() {
      if (this.n2sPollTimer) return;
      this._pollN2s();
      this.n2sPollTimer = setInterval(() => {
        if (!this.n2sActive) { this.stopN2sPoll(); return; }
        this._pollN2s();
      }, 1500);
    },
    // ===== R6① 多标的对比:批量轮询 / 行辅助 / 取消 =====
    startN2sBatchPoll() {
      this.stopN2sBatchPoll();
      const bid = this.n2sBatch && this.n2sBatch.id;
      if (!bid) return;
      let fails = 0;
      const tick = async () => {
        try {
          const r = await api("/api/nl2strat/batch/" + bid);
          if (!r.ok) throw new Error(r.error || "查询失败");
          fails = 0;
          this.n2sBatch = { id: bid, symbols: r.batch.symbols || [],
                            runs: r.runs || [], ranking: r.ranking || [],
                            done: !!r.batch.done };
          if (r.batch.done) { this.stopN2sBatchPoll(); this.loadN2sRuns(); }
        } catch (e) {
          fails += 1;
          if (fails >= 3) {
            this.stopN2sBatchPoll();
            this.n2sError = "对比状态查询连续失败:服务可能已退出(已保存的历史记录不受影响)";
          }
        }
      };
      tick();
      this.n2sBatchPollTimer = setInterval(tick, 2500);
    },
    stopN2sBatchPoll() {
      if (this.n2sBatchPollTimer) {
        clearInterval(this.n2sBatchPollTimer);
        this.n2sBatchPollTimer = null;
      }
    },
    n2sBatchCell(r, key) {
      const m = (r && r.metrics) || {};
      if (key === "bench") return (m.benchmark || {}).total_return_pct;
      if (key === "excess") return (m.benchmark || {}).excess_return_pct;
      return m[key];
    },
    n2sBatchBadge(r) {
      if (r.state === "running") return { text: "运行中", cls: "b-run" };
      if (r.state === "waiting_input") return { text: "待答复", cls: "b-run" };
      const m = { ready: "已交付", unsupported: "已拒绝", needs_ask: "已挂起",
                  failed: "失败", exhausted: "修正次数用尽" };
      const c = { ready: "b-ok", unsupported: "b-warn", needs_ask: "b-dim",
                  failed: "b-err", exhausted: "b-err" };
      return { text: m[r.state] || (r.exit_status || "未知"),
               cls: c[r.state] || "b-dim" };
    },
    openN2sBatchRow(runId) { this.openN2sRun(runId); },
    async cancelN2sBatch() {
      const b = this.n2sBatch;
      if (!b) return;
      try {
        for (const r of (b.runs || [])) {
          if (r.state === "running" || r.state === "waiting_input") {
            await this.postJson("/api/nl2strat/run/" + r.run_id + "/answer",
                                { cancel: true });
          }
        }
      } catch (e) { this.n2sError = "网络错误,请稍后重试"; }
    },
    // ===== R8-2 解读卡"点一下改":行内编辑 → 编辑续跑(跳过理解段,从规划重跑) =====
    n2sStartEdit() {
      const card = this.n2sCard;
      if (!card || this.n2sActive || this.n2sBusy) return;
      this.n2sEditRows = card.rules.map((r) => ({ id: r.id, text: r.text, label: r.label }));
    },
    n2sEditAdd() {
      if (!this.n2sEditRows) return;
      this.n2sEditRows.push({ id: "", text: "", label: "买入" });
    },
    n2sEditDel(i) {
      if (!this.n2sEditRows) return;
      this.n2sEditRows.splice(i, 1);
    },
    n2sCancelEdit() { this.n2sEditRows = null; },
    async n2sSaveEdit() {
      const rows = (this.n2sEditRows || []).map((r) => r.text.trim()).filter(Boolean);
      if (!rows.length) { this.n2sError = "至少保留一条规则"; return; }
      const runId = (this.n2sJob && this.n2sJob.run_id) || (this.n2sDetail && this.n2sDetail.run_id) || "";
      if (!runId) { this.n2sError = "找不到原运行,无法编辑续跑"; return; }
      this.n2sBusy = true; this.n2sError = ""; this.n2sMsg = "";
      try {
        const r = await this.postJson("/api/nl2strat/run/" + runId + "/edit", {
          fragments: (this.n2sEditRows || []).filter((x) => x.text.trim())
            .map((x) => ({ id: x.id, text: x.text.trim(), op: x.id ? "patch" : "add" })),
        });
        if (!r.ok) { this.n2sError = r.error || "编辑续跑发起失败"; return; }
        this.n2sEditRows = null;
        this.n2sDetail = null;
        this.n2sJob = { run_id: r.run_id, state: "running", questions: [],
                        result: null, error: "", cancelling: false };
        this.n2sEvents = []; this.n2sAnswer = "";
        this.startN2sPoll();
      } catch (e) { this.n2sError = "网络错误,请稍后重试"; }
      finally { this.n2sBusy = false; }
    },
    stopN2sPoll() {
      if (this.n2sPollTimer) { clearInterval(this.n2sPollTimer); this.n2sPollTimer = null; }
    },
    async _pollN2s() {
      const j = this.n2sJob; if (!j) return;
      let r;
      try {
        r = await api("/api/nl2strat/run/" + j.run_id);
        this._n2sPollMiss = 0;
      } catch (e) {
        // 网络不可达:连续多次失败才提示(瞬时抖动不吓人)
        this._n2sPollMiss = (this._n2sPollMiss || 0) + 1;
        if (this._n2sPollMiss >= 4 && !this.n2sError)
          this.n2sError = "状态查询连续失败:服务可能已退出,本次运行中断(已保存的历史记录不受影响)";
        return;
      }
      if (!r.ok) { j.error = r.error || "状态查询失败"; return; }
      if (r.state === "failed" && (r.error || j.error)) {
        this.n2sError = "运行失败:" + (r.error || j.error);
      }
      if (r.events && r.events.length) {
        this.n2sEvents = this.n2sEvents.concat(r.events).slice(-120);
      }
      j.state = r.state;
      j.questions = r.questions || [];
      j.cancelling = !!r.cancelling;
      if (r.result) j.result = r.result;
      if (r.error) j.error = r.error;
      if (!this.n2sActive) {          // 终局:停轮询 + 刷新历史列表
        this.stopN2sPoll();
        this.loadN2sRuns();
      }
    },
    // ===== 追问卡辅助:白话追问(qid 前缀白名单)下选项 {label,value};无白名单时原样 =====
    n2sAskOpts(q) {
      if (q.plain) return q.plain.options || [];
      return (q.options || []).map((o) => ({ label: String(o), value: String(o) }));
    },
    toggleN2sDetail(qid) {
      this.n2sAskDetail = this.n2sAskDetail === qid ? "" : qid;
    },
    async answerN2s(text) {
      const j = this.n2sJob; if (!j) return;
      const raw = text == null ? this.n2sAnswer : String(text);
      const ans = raw.trim();
      if (!ans) return;
      this.n2sAnswer = "";
      try {
        const r = await this.postJson("/api/nl2strat/run/" + j.run_id + "/answer", { answer: ans });
        if (!r.ok) this.n2sError = r.error || "答复失败";
      } catch (e) { this.n2sError = "网络错误,请稍后重试"; }
    },
    async cancelN2s() {
      const j = this.n2sJob; if (!j) return;
      try {
        const r = await this.postJson("/api/nl2strat/run/" + j.run_id + "/answer", { cancel: true });
        if (!r.ok) this.n2sError = r.error || "取消失败";
      } catch (e) { this.n2sError = "网络错误,请稍后重试"; }
    },
    async loadN2sRuns() {
      try {
        const r = await api("/api/nl2strat/runs?limit=100");
        if (r.ok) { this.n2sRuns = r.runs || []; }
      } catch (e) { /* 列表失败不打扰主流程 */ }
    },
    async openN2sRun(runId) {
      this.n2sError = "";
      const live = this.n2sRuns.find((x) => x.run_id === runId && x.live_state);
      if (live) { this.adoptN2sRun(runId); return; }
      try {
        const r = await api("/api/nl2strat/run/" + runId + "?from0=1");
        if (!r.ok) { this.n2sError = r.error || "回看失败"; return; }
        if (r.state === "running" || r.state === "waiting_input") { this.adoptN2sRun(runId); return; }
        this.n2sJob = null; this.stopN2sPoll();
        this.n2sTechOpen = false; this.n2sYamlOpen = false;
        // 仍在内存的已完成作业:状态载荷是轮询形态(结果嵌在 result、无顶层
        // exit_status);回看/详情要摊平形态(与落库回看 _record_payload 同形)——
        // 就地归一,否则详情卡降级为空白"运行结束"。
        this.n2sDetail = (r.result && !r.exit_status)
          ? { ...r.result, run_id: r.run_id, created_at: r.created_at,
              input_text: r.input_text }
          : r;
      } catch (e) { this.n2sError = "网络错误,请稍后重试"; }
    },
    closeN2sDetail() { this.n2sDetail = null; },
    newN2s() {
      this.n2sJob = null; this.n2sEvents = []; this.n2sDetail = null;
      this.n2sError = ""; this.n2sAnswer = ""; this.n2sMsg = "";
      this.n2sTechOpen = false; this.n2sYamlOpen = false;
      this.n2sBatch = null; this.stopN2sBatchPoll();
      this.stopN2sPoll();
    },
    // 片段 kind → 白话标签(R2 解读卡与 R3 翻译对照共用一张映射)
    n2sKindLabel(k) {
      return ({ entry: "买入", exit: "卖出/清仓", stop: "止损",
                take_profit: "止盈", time_exit: "时间退出" })[k] || "规则";
    },

    // ---- 接到盘中(NL2Strat 接入 · D5 登记模式:披露 + 显式确认) ----
    // 定位:系统不评价策略好坏、不改参数、不替用户决定买卖;这里只负责把
    // 「规则 + 回测成什么样 + 没建模什么」如实摊开,由用户自己签字。
    async openN2sConnect() {
      const r = this.n2sResult;
      if (!r || !r.run_id) return;
      this.n2sConnect = true;
      this.n2sConnectInfo = null;
      this.n2sConnectError = "";
      this.n2sConnectMsg = "";
      this.n2sConnectAck = false;
      this.n2sConnectLoading = true;
      try {
        const d = await api("/api/nl2strat/run/" + r.run_id + "/connect-info");
        if (!d.ok) { this.n2sConnectError = d.error || "读取失败"; return; }
        this.n2sConnectInfo = d;
      } catch (e) { this.n2sConnectError = String(e); }
      finally { this.n2sConnectLoading = false; }
    },
    closeN2sConnect() {
      if (this.n2sConnectBusy) return;
      this.n2sConnect = false;
      this.n2sConnectInfo = null;
      this.n2sConnectAck = false;
      this.n2sConnectMsg = "";
      this.n2sConnectError = "";
    },
    async confirmN2sConnect() {
      const d = this.n2sConnectInfo, r = this.n2sResult;
      if (!d || !r || !d.symbol) { this.n2sConnectMsg = "这次运行没有识别到标的"; return; }
      this.n2sConnectBusy = true;
      this.n2sConnectMsg = "";
      try {
        const res = await this.postJson("/api/strategy/binding",
          { code: d.symbol, run_id: r.run_id, confirmed: true });
        if (!res.ok) { this.n2sConnectMsg = res.error || "接入失败"; return; }
        this.n2sConnect = false;
        this.n2sMsg = "已接入盘中,这只标的按你的策略给建议";
        // 若正在看盘中 tab,立即刷新让来源徽标出现
        if (this.tab === "intra") this.loadTechFacts();
      } catch (e) { this.n2sConnectMsg = String(e); }
      finally { this.n2sConnectBusy = false; }
    },
    async unbindStrategy(code) {
      if (!code) return;
      this.stUnbinding = true;
      try {
        const r = await fetch("/api/strategy/binding/" + code,
                              { method: "DELETE" }).then((x) => x.json());
        if (!r.ok) { this.stBindError = r.error || "断开失败"; return; }
        this.stBindError = "";
        this.snapSource = "builtin";
        this.snapStrategyLabel = "";
        this.snapVerdict = null;
        this.loadTechFacts();      // 回落内置建议
      } catch (e) { this.stBindError = String(e); }
      finally { this.stUnbinding = false; }
    },
    async copyN2sYaml() {
      const t = this.n2sYamlText; if (!t) return;
      try {
        await navigator.clipboard.writeText(t);
        this.n2sMsg = "策略文件已复制";
      } catch (e) {
        const ta = document.createElement("textarea");
        ta.value = t; document.body.appendChild(ta); ta.select();
        try { document.execCommand("copy"); this.n2sMsg = "策略文件已复制"; }
        catch (e2) { this.n2sMsg = "复制失败,请手动复制"; }
        document.body.removeChild(ta);
      }
      setTimeout(() => { this.n2sMsg = ""; }, 2000);
    },
    downloadN2sYaml() {
      const runId = this.n2sJob ? this.n2sJob.run_id : (this.n2sDetail && this.n2sDetail.run_id);
      if (runId) window.open("/api/nl2strat/run/" + runId + "/yaml", "_blank");
    },
    n2sBadgeCls(r) {
      if (r.live_state) return "b-run";
      const m = { READY: "b-ok", UNSUPPORTED: "b-warn", NEEDS_ASK: "b-dim",
                  FAILED: "b-err", EXHAUSTED: "b-err" };
      return m[r.exit_status] || "b-dim";
    },
    n2sBadgeText(r) {
      if (r.live_state === "waiting_input") return "待答复";
      if (r.live_state) return "运行中";
      const m = { READY: "已交付", UNSUPPORTED: "已拒绝", NEEDS_ASK: "已挂起",
                  FAILED: "失败", EXHAUSTED: "修正次数用尽" };
      return m[r.exit_status] || (r.exit_status || "未知");
    },
    n2sRunTitle(r) {
      const t = (r.input_text || "").trim();
      return t ? (t.length > 44 ? t.slice(0, 44) + "…" : t) : r.run_id;
    },
    n2sMetric(v, suffix) {
      if (v == null || isNaN(v)) return "-";
      return Number(v).toFixed(2) + suffix;
    },
    n2sEventLine(e) {
      // R1 白话化:trace 事件 → 用户语言(技术细节仍完整落 trace 文件,可审计)
      const t = String(e.ts || "").slice(11, 19);
      const k = e.kind || "";
      if (k === "run_meta") return `${t} 开始解析你的描述`;
      if (k === "llm_call") {
        const names = { understand: "正在理解你的描述",
          plan: "正在把你的话翻译成策略规则", draft: "正在生成策略草稿",
          draft_retry: "正在重新生成策略草稿", repair: "正在自动修正细节",
          selfcheck: "正在自动复查策略草稿", semantic_verify: "正在核对策略与你的原话",
          synthesize: "正在生成交付报告" };
        return `${t} ${names[e.stage] || "正在处理"}`;
      }
      if (k === "state_transition") {
        const done = { plan_done: "策略要点已提取", draft_done: "策略草稿已生成",
                       semantic_verify_done: "与原话一致性核对通过",
                       synthesize_done: "交付报告已生成" };
        return `${t} ${done[e.to] || ""}`.trim() || `${t} 处理中…`;
      }
      if (k === "interrupt") return `${t} 暂停,等待你的裁决`;
      if (k === "resume") return `${t} 继续运行`;
      if (k === "semantic_verify") return `${t} 核对原话一致性:${(e.verdicts || []).length} 项`;
      if (k === "repair_step") {
        return String(e.action || "") === "gates_refresh"
          ? `${t} 自动复查一遍(不调用大模型)`
          : `${t} 自动修正策略细节`;
      }
      if (k === "draft_patch") return `${t} 已修正 ${(e.diffs || []).length} 处`;
      if (k === "writeback") {
        const m = { READY: "回测完成,策略已交付", EXHAUSTED: "本轮结束:自动修正未能完成",
                    FAILED: "本轮结束:运行失败", UNSUPPORTED: "本轮结束:该策略无法表达",
                    NEEDS_ASK: "暂停:等待你的裁决" };
        return `${t} ${m[e.exit_status] || "本轮结束"}`;
      }
      return `${t} 处理中…`;
    },
    // 失败错误码 → 一句白话(R1);where/msg 技术细节降级为副行
    n2sErrPlain(e) {
      const m = {
        PARAM_MISSING: "有一处条件缺少必要参数",
        UNKNOWN_COND: "有一处表述超出了系统能力范围",
        SIGNAL_ID_REF_UNDEFINED: "有一处条件引用了不存在的信号",
        EXIT_BEFORE_ENTRY: "卖出规则会在买入之前触发,顺序需要调整",
        ENTRY_GATED: "买入规则被\"必须已持仓\"锁死,永远无法完成首次买入",
        MISSING_FRAGMENT: "你描述的某条规则还没有写进策略",
        EXTRA_SIGNAL: "策略里多出了一条你没有描述过的规则",
        SEMANTIC_DRIFT: "某条规则与你的原话有偏差",
        SCOPE_DENIED: "一次修正超出了预先授权的范围",
        CONTRACT_INVALID: "一次修正动作不合规,已打回重试",
        NO_TRADES: "整个回测区间没有产生任何一次买卖(条件可能过严或互相冲突)",
      };
      return {
        text: m[e.code] || "有一处规则需要修正",
        detail: [e.where ? "位置:" + e.where : "", e.msg || ""].filter(Boolean).join(" · "),
      };
    },
    async addHolding() {
      const f = this.holdForm;
      if (!f.symbol || !f.cost || !f.quantity) {
        this.settingsMsg = "请填全 代码/成本/数量"; return;
      }
      const qty = Number(f.quantity);
      if (!Number.isInteger(qty) || qty <= 0 || qty % 100 !== 0) {
        this.settingsMsg = "股数需为 100 的整数倍(A股最小交易单位)"; return;
      }
      try {
        const resp = await fetch("/api/holdings", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ symbol: f.symbol, cost: f.cost,
                                 quantity: f.quantity, status: f.status }),
        });
        const r = await resp.json();
        if (!r.ok) { this.settingsMsg = r.error || "添加失败"; return; }
        this.settingsMsg = `已添加持仓 ${r.item.symbol}`;
        this.holdForm = { symbol: "", cost: "", quantity: "", status: "持仓" };
        // 联动:新增持仓自动加入自选股池(若不在)——双向约束的"入池"半边
        if (!this.watchlist.find((w) => w.symbol === r.item.symbol)) {
          await fetch("/api/watchlist", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ symbol: r.item.symbol }),
          });
        }
        this.loadSettings();
        this.loadWatchlist();
      } catch (e) { this.settingsMsg = String(e); }
    },
    async delHolding(sym) {
      await fetch("/api/holdings?symbol=" + encodeURIComponent(sym), { method: "DELETE" });
      this.settingsMsg = `已移除持仓 ${sym}`;
      this.loadSettings();
    },
    async saveAccount() {
      this.acctSaving = true;
      try {
        const resp = await fetch("/api/account", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ total_capital: this.account.total_capital,
                                 cash: this.account.cash }),
        });
        const r = await resp.json();
        if (r.ok) {
          this.acctSaved = new Date().toTimeString().slice(0, 5) + " 已保存";
          this.settingsMsg = "账户已保存";
        } else {
          this.settingsMsg = r.error || "保存失败";
        }
      } catch (e) { this.settingsMsg = String(e); }
      finally { this.acctSaving = false; }
    },

    // ---- 设置:刷新间隔(秒)。控制 顶部指数 + 候选股池 的轮询频率,存 config/web.yaml。
    async loadRefreshConfig(silent = false) {
      const r = await api("/api/refresh-config");
      if (r.ok && r.refresh_interval_sec != null) {
        this.refreshSec = Number(r.refresh_interval_sec);
        this.restartPolling();
      } else if (!silent) {
        this.settingsMsg = "刷新间隔读取失败";
      }
      if (r.ok && r.panel_start_hidden != null) {
        this.panelStartHidden = Boolean(r.panel_start_hidden);
      }
    },
    async saveRefreshConfig() {
      const sec = Number(this.refreshSec);
      if (!Number.isInteger(sec) || sec < 1 || sec > 3600) {
        this.settingsMsg = "刷新间隔需为 1-3600 的整数秒";
        return;
      }
      this.refreshSaving = true;
      try {
        const resp = await fetch("/api/refresh-config", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ refresh_interval_sec: sec }),
        });
        const r = await resp.json();
        if (!r.ok) { this.settingsMsg = r.error || "保存失败"; return; }
        this.refreshSec = Number(r.refresh_interval_sec);
        this.refreshSaved = new Date().toTimeString().slice(0, 5) + " 已保存(新间隔立即生效)";
        this.settingsMsg = "刷新间隔已保存";
        this.restartPolling();
      } catch (e) { this.settingsMsg = String(e); }
      finally { this.refreshSaving = false; }
    },
    // ---- 悬浮面板:隐藏到托盘(仅浮窗模式,pywebview 桥,浏览器下静默) ----
    floatHide() {
      if (window.pywebview && window.pywebview.api && window.pywebview.api.hide_to_tray) {
        try { window.pywebview.api.hide_to_tray(); } catch (e) { /* 忽略 */ }
      }
    },
    // ---- 桌面分身:把透明窗口贴合到"卡片 + 四周 FP_MARGIN 透明投影边"(仅 float 模式) ----
    fitFloatWindow() {
      if (!FLOAT_MODE) return;
      const el = document.getElementById("floatPanel");
      if (!el) return;
      const send = () => {
        const a = window.pywebview && window.pywebview.api;
        if (!(a && a.set_size)) return;
        try { a.set_size(Math.ceil(el.offsetWidth) + FP_MARGIN * 2, Math.ceil(el.offsetHeight) + FP_MARGIN * 2); } catch (e) { /* 忽略 */ }
      };
      if (this._floatRO) { try { this._floatRO.disconnect(); } catch (e) { /* 忽略 */ } }
      if (typeof ResizeObserver !== "undefined") {
        this._floatRO = new ResizeObserver(send);
        this._floatRO.observe(el);
      }
      send();
    },
    // ---- 设置:启动即藏托盘(存 config/web.yaml,重启面板后生效) ----
    async savePanelStartHidden() {
      try {
        const resp = await fetch("/api/refresh-config", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ panel_start_hidden: !!this.panelStartHidden }),
        });
        const text = await resp.text();
        let r = null; try { r = JSON.parse(text); } catch (e) { /* 非 JSON → 下面显式报错 */ }
        this.settingsMsg = (r && r.ok) ? "启动即藏托盘已保存(重启面板后生效)"
          : (r && r.error) ? r.error
          : `HTTP ${resp.status}: ${text.slice(0, 140)}`;
      } catch (e) { this.settingsMsg = String(e); }
    },
    // ---- 设置:开机自启(Windows 启动项,立即生效) ----
    async saveAutoStart() {
      try {
        const resp = await fetch("/api/panel/autostart", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ enabled: !!this.autoStart }),
        });
        const text = await resp.text();
        let r = null; try { r = JSON.parse(text); } catch (e) { /* 非 JSON → 下面显式报错 */ }
        this.settingsMsg = (r && r.ok) ? (this.autoStart ? "已开启开机自启" : "已关闭开机自启")
          : (r && r.error) ? r.error
          : `HTTP ${resp.status}: ${text.slice(0, 140)}`;
      } catch (e) { this.settingsMsg = String(e); }
    },
    // 轮询:顶部指数 + 候选股池 按 refreshSec 一起刷。暂停界面时也保持(盘中行情需一直最新)。
    startPolling() {
      this.stopPolling();
      const tick = () => {
        this.loadIndices();
        this.loadWatchlist();
        this.loadPanelMarkers();
      };
      tick();                                  // 立即刷一轮
      this._pollTimer = setInterval(tick, this.refreshSec * 1000);
    },
    // 悬浮面板标记:从后端拉最近一次刷新快照的标记缓存(跨窗口同步真源)。
    // BroadcastChannel 只覆盖同一浏览器上下文,浮窗(pywebview/WebView2)是独立实例,
    // 必须走后端;每次轮询顺带拉,网页端刷新 → 浮窗下一拍(≤refreshSec)即出现标记。
    async loadPanelMarkers() {
      try {
        const r = await api("/api/snapshot/panel");
        if (r.ok && r.markers) {
          // 只补缺失/后端更新的标记,不覆盖本地更新的时间(同刻两者一致,无感)
          for (const [sym, m] of Object.entries(r.markers)) {
            const local = this.markersTime[sym];
            if (!local || !m.time || m.time >= local) {
              this.markers = { ...this.markers, [sym]: m.panel };
              this.markersTime = { ...this.markersTime, [sym]: m.time || local || "" };
            }
          }
        }
      } catch (e) { /* 轮询失败静默 */ }
    },
    stopPolling() {
      if (this._pollTimer) { clearInterval(this._pollTimer); this._pollTimer = null; }
    },
    restartPolling() {
      if (!this._started) return;   // mounted 前不启动
      this.startPolling();
    },

    // ---- 盘中技术快照(数据快照 + 深入分析,两卡独立,2026-08-22 / 09-01 重构) ----
    // 2026-09 数据流重构:刷新快照(秒级零 LLM,后台归档确定性建议)与深入分析
    // (读取快照缓存 + LLM 扩展,30s 内不重复拉实时;无缓存自动先刷新)完全解耦。
    async loadTechFacts() {
      this.snapFacts = "";
      this.snapFactsError = "";
      this.snapFactsLoading = true;
      try {
        const r = await api("/api/snapshot/tech/facts?code=" + this.techCode);
        if (!r.ok) { this.snapFactsError = r.error || "数据快照失败"; return; }
        this.snapFacts = r.markdown;
        this.snapAt = r.data_at || "";
        this.snapSignal = r.signal || null;   // 一句话信号(更新即刷新,零 LLM)
        // 建议来源(NL2Strat 接入盘中):有绑定时显示来源徽标;无绑定回落 builtin
        this.snapSource = r.source || "builtin";
        this.snapStrategyLabel = r.strategy_label || "";
        this.snapVerdict = r.strategy_verdict || null;
        this.snapFloor = r.floor && r.floor.active ? r.floor : null;
        // 新快照 → 旧分析失效(避免"分析基于旧数据"的误解),清空待重新分析
        this.snapAnalysis = "";
        this.snapAnalysisError = "";
        this.snapAnalysisAt = "";
        this.applyFactsToPanel(this.techCode, r);   // 联动:侧栏按钮同时刷新面板标记
      } catch (e) { this.snapFactsError = String(e); }
      finally { this.snapFactsLoading = false; }
    },
    async loadTechAnalysis() {
      this.snapAnalysis = "";
      this.snapAnalysisError = "";
      this.snapAnalysisLoading = true;
      try {
        const r = await api("/api/snapshot/tech/analysis?code=" + this.techCode);
        if (!r.ok) { this.snapAnalysisError = r.error || "深入分析失败"; return; }
        this.snapAnalysis = r.markdown;   // degraded 时 markdown 内已含降级提示
        this.snapAnalysisAt = r.data_at || this.snapAt || "";
      } catch (e) { this.snapAnalysisError = String(e); }
      finally { this.snapAnalysisLoading = false; }
    },
    combinedSnapshotMd() {
      // 推送 = 数据快照(上) + 深入分析(下),中间分隔线;手机端先事实后推理
      if (!this.snapFacts) return this.snapAnalysis || "";
      if (!this.snapAnalysis) return this.snapFacts;
      return this.snapFacts + "\n\n---\n\n" + this.snapAnalysis;
    },
    async runCounterfactual() {
      // 反事实推演(盘后·情景分支,2026-08-26):收盘快照 + 确定性迁移表 → LLM 情景推演。
      // 手动触发;输出非投资建议(卡3 有显著标注);LLM 失败降级纯迁移表。
      if (!this.techCode) return;
      this.cfLoading = true;
      this.cfError = "";
      this.cfMarkdown = "";
      try {
        const r = await api("/api/snapshot/tech/counterfactual?code=" + this.techCode);
        if (!r.ok) { this.cfError = r.error || "反事实推演失败"; return; }
        this.cfMarkdown = r.markdown;
      } catch (e) { this.cfError = String(e); }
      finally { this.cfLoading = false; }
    },
    // ---- 悬浮面板(里程碑7) ----
    markerOf(sym) {
      return this.markers[sym] || null;
    },
    markerWord(sym) {
      // 核心词(行内只显示它):触发档×状态词,确定性字段驱动。
      // 触发档:现价≥突破加仓→突破;≤回踩加仓→回踩买区;≤砍仓→砍仓线;≤止损→破位·止损。
      // 未触发 → 沿用信号状态词(蓄势/区间震荡/超跌试多…)。
      const m = this.markers[sym];
      if (!m) return "";
      const w = this.watchlist.find((x) => x.symbol === sym);
      const price = w && w.snapshot && w.snapshot.last_price;
      let word = m.status_word || "数据不足";
      if (price != null && m.anchors) {
        if (m.anchors["突破加仓"] != null && price >= m.anchors["突破加仓"]) word = "突破";
        else if (m.anchors["回踩加仓"] != null && price <= m.anchors["回踩加仓"]) word = "回踩买区";
        else if (m.anchors["砍仓"] != null && price <= m.anchors["砍仓"]) word = "砍仓线";
        else if (m.anchors["止损"] != null && price <= m.anchors["止损"]) word = "破位·止损";
      }
      return word;
    },
    markerTitle(sym) {
      // 完整数据(鼠标悬停显示):核心词 + 距最近档 + 风险 + 更新时间
      const m = this.markers[sym];
      if (!m) return "";
      const w = this.watchlist.find((x) => x.symbol === sym);
      const price = w && w.snapshot && w.snapshot.last_price;
      const parts = [this.markerWord(sym)];
      const dist = this.floatSnapDistance(m, price);
      if (dist != null) parts.push("距" + dist);
      if (m.risk && m.risk !== "正常") parts.push("风险 " + m.risk);
      if (m.updated_at) parts.push("更新 " + m.updated_at);
      return parts.join(" · ");
    },
    markerCls(sym) {
      // 标记颜色:与核心词同源(含触发档翻转),状态词 → 色彩档;
      // 风险「关注/升级」叠闪烁;程序确定性字段驱动
      const m = this.markers[sym];
      if (!m) return "conc-normal";
      const word = this.markerWord(sym);
      const base = {
        "突破": "conc-near", "右侧初现": "conc-near",
        "回踩买区": "conc-wait", "回踩": "conc-wait",
        "蓄势": "conc-normal", "区间震荡": "conc-normal",
        "超跌试多": "conc-warn", "变盘前兆": "conc-warn",
        "左侧观望": "conc-normal", "破位退出": "conc-hit",
        "砍仓线": "conc-hit", "破位·止损": "conc-hit",
      };
      const cls = base[word] || "conc-normal";
      const rk = m.risk === "升级" ? " risk-down" : m.risk === "关注" ? " risk-warn" : "";
      return cls + rk;
    },
    floatSnapDistance(m, price) {
      // 距最近档:前端用现价 vs anchors 确定性重算(不覆盖 marker 文本)
      // anchor_price 是个股建议的记录基准价(验证日历用),不是操作价位档,
      // 不参与距离展示(v5.6.2 修复:"距0.0%anchor_price"键名溢出)。
      if (price == null || !m.anchors || !Object.keys(m.anchors).length) return null;
      let best = null, bestName = "";
      for (const [name, v] of Object.entries(m.anchors)) {
        if (v == null || name === "anchor_price") continue;
        const d = Math.abs(price - v) / price * 100;
        if (best == null || d < best) { best = d; bestName = name; }
      }
      return best != null ? `${best.toFixed(1)}%·${bestName}` : null;
    },
    async genFloatSnapshot(sym) {
      // 面板单只刷新:只刷该只,规避 fuyao 批量 429;与「数据快照」卡同源可复核。
      // 联动:同时刷新侧栏「数据快照」卡并切到该标的,两处保持一致。
      if (this.refreshCode) return;
      const prev = this.techCode;
      this.techCode = sym;
      this.refreshCode = sym;
      this.snapError = "";
      this.snapFacts = "";
      this.snapFactsError = "";
      this.snapFactsLoading = true;
      try {
        const r = await api("/api/snapshot/tech/facts?code=" + sym);
        if (r.ok) {
          this.snapFacts = r.markdown;                 // 侧栏数据快照卡
          this.snapAt = r.data_at || "";               // 快照时点(卡头展示)
          this.snapSignal = r.signal || null;          // 一句话信号
          this.applyFactsToPanel(sym, r);              // 面板标记
        } else {
          this.snapError = (r.error || "该标的快照失败") + " — 面板该行暂不更新";
        }
      } catch (e) {
        this.snapError = String(e);
        this.snapFactsError = String(e);
      } finally {
        this.snapFactsLoading = false;
        this.refreshCode = "";
        this.techCode = prev || sym;
      }
    },
    applyFactsToPanel(sym, r) {
      // 单一真源落点:把 facts 接口返回的确定性 panel 段写入悬浮面板标记
      if (r && r.panel) {
        this.markers = { ...this.markers, [sym]: r.panel };
        this.markersTime = { ...this.markersTime, [sym]: new Date().toTimeString().slice(0, 5) };
        // 跨窗口同步:网页看板刷新快照,悬浮面板的标记结论立即跟上(此前只在浮窗手动刷新才有)
        bcSend("marker", { sym, panel: r.panel, time: this.markersTime[sym] });
      }
    },
    toggleFloatCol(key) {
      this.floatCols = { ...this.floatCols, [key]: !this.floatCols[key] };
      this.persistFloatPrefs();
    },
    // 显示偏好存 localStorage:可选列 + 仅持仓过滤(纯显示层,不动数据源)
    defaultFloatPrefs() {
      try {
        const saved = JSON.parse(localStorage.getItem("alphaprism.float") || "{}");
        if (saved.floatCols) this.floatCols = { ...this.floatCols, ...saved.floatCols };
        if (typeof saved.floatOnlyHeld === "boolean") this.floatOnlyHeld = saved.floatOnlyHeld;
      } catch (e) { /* 忽略损坏缓存 */ }
    },
    persistFloatPrefs() {
      try {
        localStorage.setItem("alphaprism.float", JSON.stringify({
          floatCols: this.floatCols,
          floatOnlyHeld: this.floatOnlyHeld,
        }));
      } catch (e) { /* 忽略 */ }
    },
    fmtSnapVol(snap) {
      // 成交量:同花顺基金快照 volume 字段(股);列头「量」,亿/万缩写 手=股/100
      if (!snap || snap.volume == null) return "-";
      return this.fmtVol(snap.volume / 100);
    },
    fmtSnapAmt(snap) {
      // 成交额:快照 turnover(元) → 亿/万缩写
      if (!snap || snap.turnover == null) return "-";
      return this.fmtAmt(snap.turnover);
    },
    // 悬浮面板整体拖拽:面板任意区域按下鼠标即可拖动,尺寸不变。
    // 不用 setPointerCapture(会把随后的 click 重定向到面板,导致行点击失效);
    // 改为按下时在 document 临时挂 move/up,抬起后卸载——click 的 target 保持原样。
    // 点击与拖拽用 4px 阈值区分:未移动=正常点击(行选择/按钮),移动了=拖拽并抑制随后的 click。
    initFloatDrag() {
      const panel = document.getElementById("floatPanel");
      if (!panel) return;
      let dragging = false, moved = false;
      let startX = 0, startY = 0, origLeft = 0, origTop = 0;
      const isInteractive = (t) => !!(t && t.closest && t.closest("button, input, label, a"));
      const onDown = (e) => {
        // 交互控件(⟳/列toggle/仅持仓)不启动拖拽;非鼠标主键忽略
        if (isInteractive(e.target)) return;
        if (e.button != null && e.button !== 0) return;
        // 触屏在 .f-body 内让位给列表滚动;鼠标任意区域均可拖
        if (e.pointerType === "touch" && e.target.closest && e.target.closest(".f-body")) return;
        dragging = true;
        moved = false;
        const r = panel.getBoundingClientRect();
        startX = e.clientX; startY = e.clientY;
        origLeft = r.left; origTop = r.top;
        document.addEventListener("pointermove", onMove);
        document.addEventListener("pointerup", onUp);
        document.addEventListener("pointercancel", onUp);
      };
      const onMove = (e) => {
        if (!dragging) return;
        const dx = e.clientX - startX, dy = e.clientY - startY;
        if (!moved && Math.hypot(dx, dy) < 4) return;   // 阈值内视为点击,不拖
        moved = true;
        panel.classList.add("dragging");
        // 关键修复:清除 right/bottom 双锚,只留 left/top → 高度回到内容自适应,不再拉伸
        panel.style.right = "auto";
        panel.style.bottom = "auto";
        panel.style.left = Math.max(0, origLeft + dx) + "px";
        panel.style.top = Math.max(0, origTop + dy) + "px";
        if (e.cancelable) e.preventDefault();
      };
      const onUp = () => {
        document.removeEventListener("pointermove", onMove);
        document.removeEventListener("pointerup", onUp);
        document.removeEventListener("pointercancel", onUp);
        if (dragging && moved) {
          // 拖拽结束:抑制本次 click,避免误触行选择/按钮
          const suppress = (ev) => {
            ev.stopPropagation();
            ev.preventDefault();
            panel.removeEventListener("click", suppress, true);
          };
          panel.addEventListener("click", suppress, true);
        }
        dragging = false;
        panel.classList.remove("dragging");
      };
      panel.addEventListener("pointerdown", onDown);
    },
    // 推送到手机:当前版本已移除 UI 入口(index.html),本方法与 /api/snapshot/push
    // 保留待更高版本恢复;combinedSnapshotMd 供未来导出/推送复用。
    async pushSnapshot() {
      const md = this.combinedSnapshotMd();
      if (!md) return;
      this.snapPushing = true;
      this.snapError = "";
      try {
        const resp = await fetch("/api/snapshot/push", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ markdown: md }),
        });
        const r = await resp.json();
        if (!r.ok) { this.snapError = r.error || "推送失败"; return; }
        this.wlMsg = "已推送到手机";
      } finally {
        this.snapPushing = false;
      }
    },
    setPeriod(p) {
      this.period = p;
      this.loadKline();
    },
    async loadKline() {
      if (!this.current) return;
      // 先用最近一次的响应立即出图(切回刚看过的标的/周期不再白屏等网络),
      // 再拉最新数据覆盖——盘中最后一根 K 线仍会更新,只是首帧变快。
      const ck = this.current + "|" + this.period;
      // 切标的/周期 = 销毁旧实例重建:点击"钉住"的十字虚线存在实例内部状态里,
      // chart.clear() 对 axisPointer.link 组清不净(会叠多条幽灵虚线),dispose 重建才彻底。
      if (this._lastRenderKey && this._lastRenderKey !== ck) this.rebuildChart();
      this._lastRenderKey = ck;
      const cached = this._klineCache && this._klineCache.get(ck);
      if (cached) this.renderChart(cached);
      const r = await api(`/api/kline?symbol=${this.current}&period=${this.period}`);
      if (!r.ok) { this.msg = r.error || "K线加载失败"; return; }
      if (r.period === "day") this.dayRows = r.rows || [];
      if (!this._klineCache) this._klineCache = new Map();
      this._klineCache.set(ck, r);
      if (this._klineCache.size > 8) {          // 只留最近 8 个组合(标的×周期),防内存无界
        this._klineCache.delete(this._klineCache.keys().next().value);
      }
      // 网络响应回来时用户可能已切走:仅当仍停在发起请求的标的/周期才重渲,防竞态闪烁
      if (this.current + "|" + this.period === ck) this.renderChart(r);
    },

    // ---- 格式化 ----
    fmtVol(v) {
      if (v == null || isNaN(v)) return "-";
      if (v >= 1e8) return (v / 1e8).toFixed(2) + "亿";
      if (v >= 1e4) return (v / 1e4).toFixed(1) + "万";
      return String(Math.round(v));
    },
    fmtAmt(v) {
      if (v == null || isNaN(v)) return "-";
      if (v >= 1e8) return (v / 1e8).toFixed(2) + "亿";
      if (v >= 1e4) return (v / 1e4).toFixed(1) + "万";
      return String(Math.round(v));
    },
    ma(arr, n) {
      // 移动平均;前 n-1 位为 null
      return arr.map((_, i) => {
        if (i < n - 1) return null;
        let s = 0;
        for (let j = i - n + 1; j <= i; j++) s += arr[j];
        return +(s / n).toFixed(4);
      });
    },
    maColor(p) {
      return { 5: "#f0b90b", 10: "#4c8dff", 20: "#a56eff", 60: "#ff9800", 120: "#26c6da", 250: "#9e9e9e" }[p] || "#4c8dff";
    },
    plainClone(v, seen = new Map()) {
      // 深拷贝为普通对象:剥离 Vue 响应式 Proxy(Proxy 会让 ECharts 内部操作偶发报
      // "Cannot read properties of undefined (reading 'type')" 并卡死 dataZoom)。函数原样保留。
      if (v === null || typeof v !== "object") return v;
      if (seen.has(v)) return seen.get(v);
      const out = Array.isArray(v) ? [] : {};
      seen.set(v, out);
      for (const k of Object.keys(v)) out[k] = this.plainClone(v[k], seen);
      return out;
    },

    // ---- markdown 渲染(轻量:表/标题/粗斜体/列表/引用/链接,先转义防注入) ----
    mdToHtml(md) {
      if (!md) return "";
      const esc = (s) => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
      const inline = (s) => s
        .replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>")
        .replace(/\*([^*]+)\*/g, "<i>$1</i>")
        .replace(/`([^`]+)`/g, "<code>$1</code>")
        .replace(/\[([^\]]+)\]\(([^)]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');
      const lines = esc(md).split(/\r?\n/);
      let html = "";
      let inList = false, listType = "ul", tableRows = [];
      let blankPending = false;   // 2026-09-04:空行暂不断列表,下一个列表项续编号(修复"序号全是1")
      const flushTable = () => {
        if (!tableRows.length) return;
        html += "<table class='mk'>" + tableRows.map((r, i) => {
          const tag = i === 0 ? "th" : "td";
          return "<tr>" + r.map((c) => `<${tag}>${c}</${tag}>`).join("") + "</tr>";
        }).join("") + "</table>";
        tableRows = [];
      };
      const flushList = () => { if (inList) { html += `</${listType}>`; inList = false; } };
      for (const raw of lines) {
        const s = raw.trim();
        if (!s) { flushTable(); blankPending = true; continue; }
        if (/^```/.test(s)) { flushTable(); flushList(); blankPending = false; continue; }   // ```markdown 围栏行跳过,内容按正文渲染
        if (s.startsWith("|") && s.endsWith("|")) {
          const cells = s.replace(/^\||\|$/g, "").split("|").map((c) => inline(c.trim()));
          if (cells.every((c) => /^:?-+:?$/.test(c))) continue;   // 分隔行
          flushList(); blankPending = false;
          tableRows.push(cells);
          continue;
        } else if (tableRows.length) { flushTable(); }
        const um = s.match(/^[-*]\s+(.*)$/);
        const om = s.match(/^\d+[.)]\s+(.*)$/);
        if (um || om) {
          const type = om ? "ol" : "ul";
          // 空行后的同类型列表项续接编号;类型切换才断开重开
          if (!inList || listType !== type) { flushList(); html += `<${type}>`; inList = true; listType = type; }
          blankPending = false;
          html += `<li>${inline((um || om)[1])}</li>`;
          continue;
        }
        flushList(); blankPending = false;
        const hm = s.match(/^(#{1,6})\s+(.*)$/);
        if (hm) { html += `<h${hm[1].length}>${inline(hm[2])}</h${hm[1].length}>`; continue; }
        if (s.startsWith(">")) { html += `<blockquote>${inline(s.replace(/^>\s?/, ""))}</blockquote>`; continue; }
        if (/^[-*_]{3,}$/.test(s)) { html += "<hr>"; continue; }
        html += `<p>${inline(s)}</p>`;
      }
      flushTable(); flushList();
      return html;
    },

    // ---- 图表 ----
    // 点击 K 线图钉住的十字引导线存在 ECharts 实例内部(axisPointer.link 组状态),
    // chart.clear() 只清组件不清它——切标的后旧引导线的绘制指令仍挂在渲染层,
    // 每次光标查询再叠一条,呈"梳子状"残影,且光标事件从此僵死(必须刷新页面)。
    // 唯一彻底清法:dispose 整个实例重建——DOM、事件句柄、定时器、内部状态全释放。
    _renderSeq: 0,            // 渲染代次:dispose 后迟到的回调(如 _zoomFixed 的 setTimeout)不得再触旧实例
    rebuildChart() {
      this._renderSeq++;                       // 代次+1:作废所有在途的延迟回调
      if (_charts.main) {
        try { _charts.main.dispose(); } catch (e) { /* 忽略 */ }
        _charts.main = null;
      }
      this._zoomFixed = false;                 // 新实例需重跑首帧 dataZoom 修复(每实例一次)
      this.initChart();
    },
    // 主图容器 `chartEl` 在**全宽视图**(策略/数据 tab、下钻详情)下会被 v-if 卸载,
    // 此时 `this.$refs.chartEl` 是 undefined。两类坏情况都要挡:
    //   ① 没有容器 → 不建实例(echarts.init(undefined) 会抛 "Cannot read properties of
    //      null (reading 'getAttribute')");
    //   ② 旧实例挂在一个**已被 Vue 拆掉**的 DOM 上 → 画进去用户看不到(空图)。
    // 数据始终留在 `_klineCache` 里,回到该 tab 时重画即可,不必重拉网络。
    _chartMounted() {
      if (!this.$refs.chartEl) return false;
      const dom = _charts.main && _charts.main.getDom();
      if (_charts.main && (!dom || !document.body.contains(dom))) {
        try { _charts.main.dispose(); } catch (e) { /* 忽略 */ }
        _charts.main = null;
        this._zoomFixed = false;
      }
      return true;
    },
    initChart() {
      const el = this.$refs.chartEl;
      if (!el) return false;                 // 无容器(全宽视图):不建实例,也不挂 resize 监听
      _charts.main = echarts.init(el);
      window.addEventListener("resize", () => _charts.main && _charts.main.resize());
      return true;
    },
    renderChart(r) {
      if (!this._chartMounted()) return;     // 容器不在:静默跳过,不报错、不建实例
      if (!_charts.main && !this.initChart()) return;
      const rows = r.rows || [];
      if (r.period === "min") return this.renderMinute(r, rows);


      // ---- 日K / 30分K: 蜡烛图 + 均线 + 成交量(MVP:不画关键位线) ----
      const x = rows.map((x) => x.t);
      const kData = rows.map((x) => [x.o, x.c, x.l, x.h]);
      const vol = rows.map((x) => x.v || 0);
      const isDay = r.period === "day";
      const maPeriods = isDay ? [5, 10, 20, 60, 120, 250] : [5, 10, 20, 60];
      const closeArr = rows.map((x) => x.c);
      const n = rows.length;

      // 均线:数值并入顶部图例(右端 endLabel 已移除,保持图区干净)
      const maLast = {};
      const maSeries = maPeriods.map((p) => {
        const data = this.ma(closeArr, p);
        maLast[p] = data[n - 1];
        return {
          name: "MA" + p, type: "line", data: data, smooth: true,
          showSymbol: false, xAxisIndex: 0, yAxisIndex: 0,
          lineStyle: { width: 1, type: p >= 120 ? "dashed" : "solid", color: this.maColor(p) },
          itemStyle: { color: this.maColor(p) }, emphasis: { disabled: true }, z: 3,
        };
      });

      const legendSelected = {};
      maPeriods.forEach((p) => { legendSelected["MA" + p] = p < 250; });  // 默认隐藏 MA250 减噪
      const option = {
        backgroundColor: "transparent", animation: false,
        tooltip: { trigger: "axis", axisPointer: { type: "cross" } },
        // 图例一行:均线+数值
        legend: [
          { data: maPeriods.map((p) => "MA" + p), top: 0, left: 0, selectedMode: "multiple",
            textStyle: { color: "#787b86", fontSize: 10 }, itemWidth: 12, itemHeight: 8, itemGap: 6,
            selected: legendSelected,
            formatter: (name) => {
              const p = Number(name.slice(2));
              const v = maLast[p];
              return "MA" + p + ": " + (v == null ? "-" : v.toFixed(3));
            } },
        ],
        axisPointer: { link: [{ xAxisIndex: "all" }] },
        grid: [
          // 主图顶部留白:图例两行约占 0-32px,主图从 64px 起,拉开明显距离
          { left: 58, right: 18, top: 64, height: "52%" },
          { left: 58, right: 18, top: "78%", height: "15%" },
        ],
        xAxis: [
          { type: "category", data: x, gridIndex: 0, axisLine: { lineStyle: { color: "#232a38" } }, axisLabel: { color: "#787b86", fontSize: 10 } },
          { type: "category", data: x, gridIndex: 1, axisLine: { lineStyle: { color: "#232a38" } }, axisLabel: { show: false } },
        ],
        yAxis: [
          { scale: true, gridIndex: 0, axisLabel: { color: "#787b86", fontSize: 10 }, splitLine: { lineStyle: { color: "#1b2130" } } },
          { gridIndex: 1, axisLabel: { show: false }, axisLine: { show: false }, splitLine: { show: false } },
        ],
        dataZoom: [
          { type: "slider", xAxisIndex: [0, 1], start: 55, end: 100, bottom: 0, height: 14,
            borderColor: "#232a38", fillerColor: "rgba(76,141,255,0.1)",
            // 主副图 X 轴联动:xAxisIndex [0,1] 让 K线+成交量一起平移缩放,垂直光标对齐
            // 彻底清除滑块浅色残留:数据阴影(含选中区强调态)、中央拖动白线;两端手柄改深色
            dataBackground: { show: false, lineStyle: { color: "transparent" }, areaStyle: { color: "transparent" },
                              emphasis: { lineStyle: { color: "transparent" }, areaStyle: { color: "transparent" } } },
            moveHandleStyle: { color: "transparent" },
            emphasis: { moveHandleStyle: { color: "transparent" } },
            handleStyle: { color: "#232a38", borderColor: "#787b86" } },
        ],
        series: [
          { name: "K线", type: "candlestick", data: kData, xAxisIndex: 0, yAxisIndex: 0,
            itemStyle: { color: "#f23645", color0: "#089981", borderColor: "#f23645", borderColor0: "#089981" }, z: 3 },
          ...maSeries,
          { name: "成交量", type: "bar", data: vol, xAxisIndex: 1, yAxisIndex: 1,
            itemStyle: { color: (p) => (p.dataIndex > 0 && rows[p.dataIndex].c < rows[p.dataIndex - 1].c ? "#089981" : "#f23645") } },
          { name: "MA5量", type: "line", data: this.ma(vol, 5), xAxisIndex: 1, yAxisIndex: 1,
            showSymbol: false, lineStyle: { width: 1, color: "#f0b90b" }, z: 3 },
          { name: "MA10量", type: "line", data: this.ma(vol, 10), xAxisIndex: 1, yAxisIndex: 1,
            showSymbol: false, lineStyle: { width: 1, color: "#4c8dff" }, z: 3 },
        ],
      };
      try {
        // 先剥离 Vue 响应式 Proxy 再交给 ECharts(见 plainClone 注释)。
        // 钉住的十字虚线清理由 loadKline 切 key 时的 dispose 重建负责(见 rebuildChart 注释),
        // 这里不再 clear/dispatch——clear 会重置 dataZoom 位置,dispatch 会污染 tooltip 状态。
        _charts.main.setOption(this.plainClone(option), true);
        // ECharts5 首次 setOption 后 dataZoom 双轴联动偶发状态损坏(滑动条/缩放卡死,报
        // "Cannot read properties of undefined (reading 'type')")。等首帧渲染稳定后再补一次
        // commit 修复。该 bug 只出现在实例首次渲染后,故每个实例只跑一次——此前每次切标的
        // 都全量重渲一遍(getOption 全量 setOption 是最重路径),是切标的一卡一拍的元凶。
        if (!this._zoomFixed) {
          this._zoomFixed = true;
          const seq = this._renderSeq;
          setTimeout(() => {
            if (seq !== this._renderSeq) return;   // 期间已 dispose 重建:旧实例的修复不再执行
            try {
              const el = this.$refs.chartEl;
              const c = el && echarts.getInstanceByDom(el);
              if (c) c.setOption(c.getOption(), true);
            } catch (e) { /* 忽略 */ }
          }, 1500);
        }
      } catch (e) {
        this.msg = "图表渲染错误: " + e;
      }
    },
    renderMinute(r, rows) {
      const x = rows.map((x) => x.t);   // 修复:分时 x 轴此前未定义(切分时会抛 ReferenceError)
      const price = rows.map((x) => x.p);
      const vol = rows.map((x) => x.v);
      const option = {
        backgroundColor: "transparent", animation: false,
        tooltip: { trigger: "axis", axisPointer: { type: "cross" } },
        axisPointer: { link: [{ xAxisIndex: "all" }] },
        grid: [
          { left: 58, right: 18, top: 22, height: "58%" },
          { left: 58, right: 18, top: "82%", height: "14%" },
        ],
        xAxis: [
          { type: "category", data: x, gridIndex: 0, axisLine: { lineStyle: { color: "#232a38" } }, axisLabel: { color: "#787b86", fontSize: 10 } },
          { type: "category", data: x, gridIndex: 1, axisLine: { lineStyle: { color: "#232a38" } }, axisLabel: { show: false } },
        ],
        yAxis: [
          { scale: true, gridIndex: 0, axisLabel: { color: "#787b86", fontSize: 10 }, splitLine: { lineStyle: { color: "#1b2130" } } },
          { gridIndex: 1, axisLabel: { show: false }, axisLine: { show: false }, splitLine: { show: false } },
        ],
        dataZoom: [
          { type: "inside", xAxisIndex: [0, 1], start: 0, end: 100 },
          { type: "slider", xAxisIndex: [0, 1], bottom: 0, height: 14,
            borderColor: "#232a38", fillerColor: "rgba(85,167,149,0.12)",
            dataBackground: { show: false, lineStyle: { color: "transparent" }, areaStyle: { color: "transparent" },
                              emphasis: { lineStyle: { color: "transparent" }, areaStyle: { color: "transparent" } } },
            moveHandleStyle: { color: "transparent" },
            emphasis: { moveHandleStyle: { color: "transparent" } },
            handleStyle: { color: "#232a38", borderColor: "#232a38" } },
        ],
        series: [
          { name: "价格", type: "line", data: price, xAxisIndex: 0, yAxisIndex: 0,
            showSymbol: false, lineStyle: { width: 1.5, color: "#4c8dff" },
            itemStyle: { color: "#4c8dff" }, markLine: this.minAvgLine(r) },
          { name: "成交量", type: "bar", data: vol, xAxisIndex: 1, yAxisIndex: 1,
            itemStyle: { color: (p) => (p.dataIndex > 0 && price[p.dataIndex] < price[p.dataIndex - 1] ? "#089981" : "#f23645") } },
        ],
      };
      // 钉住的引导线清理由切 key 时的 dispose 重建负责;同 key 刷新不清场(保 dataZoom 位置)
      _charts.main.setOption(option, true);
    },
    minAvgLine(r) {
      if (r.period !== "min") return undefined;
      const rows = r.rows || [];
      const last = rows.length ? rows[rows.length - 1] : null;
      return {
        silent: true,
        symbol: "none",
        label: { show: false },   // 关闭均价线端点数值标签(此前挤出图表右侧被截断)
        data: [{ yAxis: last && last.avg != null ? last.avg : undefined, name: "均价" }],
        lineStyle: { color: "#e8b339", type: "dashed" },
      };
    },
    // ---- 盘后建议验证(增量4 MVP:懒验证 + 日历) ----
    async loadVerifyCalendar(force = false) {
      if (this.vcLoading) return;
      if (!force && this.vcLoaded) return;
      this.vcError = "";
      this.vcLoading = true;
      try {
        const r = await api("/api/verify/calendar");
        if (!r.ok) { this.vcError = r.error || "验证日历加载失败"; return; }
        this.vcDays = r.days || [];
        this.verifiedNote = r.verified > 0 ? `本次补判 ${r.verified} 条到期建议` : "";
        this.vcLoaded = true;
        this.vcOpenDay = "";
      } finally {
        this.vcLoading = false;
      }
    },
    // 色块:默认 5 日窗口为主(应验/部分应验=绿,未应验=红,其余=灰)
    // 色块二维编码(2026-09 用户拍板):观望=灰虚线(留痕不验证);有方向=彩色块
    // (待判=蓝框,应验=绿实心,未应验=红实心)。默认 5 日窗口为主。
    vcCls(it, win = "5") {
      if (!it.direction) return "vc-watch";
      const out = win === "3" ? it.out3 : it.out5;
      if (out === "应验" || out === "部分应验") return "vc-ok";
      if (out === "未应验") return "vc-bad";
      return "vc-pend";
    },
    vcOut(it) {
      if (!it.direction) return "观望";
      const o = it.out5;
      if (!o) return "待定";
      return o === "部分应验" ? "部分" : o;
    },
    vcTitle(it) {
      const mv = (v) => (v == null ? "" : ` 涨跌${v > 0 ? "+" : ""}${v}%`);
      const head = `${this.shortName(it.name) || it.symbol}${it.name ? `(${it.symbol})` : ""}`
        + ` · 建议:${it.category || "—"} · 状态:${it.state_word || "—"}`;
      if (!it.direction) return `${head}\n无方向(观望/持有) · 不参与验证,仅留痕`;
      const d3 = it.out3 == null ? "未到期" : `${it.out3}${mv(it.move3)}`;
      const d5 = it.out5 == null ? "未到期" : `${it.out5}${mv(it.move5)}`;
      return `${head}\n锚定价 ${it.anchor_price}\n3日 ${d3}\n5日 ${d5}`;
    },
    shortDay(dt) { return dt ? dt.slice(5).replace("-", "/") : ""; },
    weekdayCN(dt) {
      if (!dt) return "";
      return "周" + "日一二三四五六"[new Date(dt + "T00:00:00").getDay()];
    },
    fmtPx(v) { return v == null ? "-" : Number(v).toFixed(3); },
    fmtMove(v) { return v == null ? "" : ` 涨跌${v > 0 ? "+" : ""}${v}%`; },
    // 一句话拆分(方法,模板可带参数调用):第一句=现价·状态;其余=动作链
    splitSentence(s) {
      if (!s) return null;
      const i = s.indexOf("。");
      if (i <= 0) return { head: s, acts: "" };
      return { head: s.slice(0, i),
               acts: s.slice(i + 1).trim().replace(/。$/, "").trim() };
    },

    // ---- 盘前视图(市场状态灯 + 隔夜消息;剧本/纪律已随 v3.3 下线) ----
    // §4⑥:默认**读库秒开**(零 LLM);重新分析必须显式触发(refreshMorning)。
    async loadMorning() {
      this.mgError = "";
      this.mgLoading = true;
      try {
        const r = await api("/api/morning");
        if (!r.ok) { this.mgError = r.error || "盘前视图读取失败"; return; }
        this._absorbMorning(r);
      } finally {
        this.mgLoading = false;
      }
    },
    // 「重新分析」:显式重跑全流水线(真采集 + 真 LLM,需数分钟)。
    async refreshMorning() {
      if (this.mgRefreshing) return;
      this.mgError = "";
      this.mgRefreshing = true;
      try {
        const resp = await fetch("/api/morning/refresh", { method: "POST" });
        const r = await resp.json();
        if (!resp.ok) {
          this.mgError = r.error || (resp.status === 409 ? "正在分析中,请等待本轮完成" : "重新分析失败");
          return;
        }
        if (!r.ok) { this.mgError = r.error || "重新分析失败"; return; }
        this._absorbMorning(r);
      } catch (e) {
        this.mgError = "重新分析失败:" + e;
      } finally {
        this.mgRefreshing = false;
      }
    },
    // GET(读库)与 POST(重跑)共用同一套字段吸收逻辑。
    _absorbMorning(r) {
      if (r.empty) {
        // 诚实空态:库里还没有任何一轮 —— 不自动烧几十分钟,交给用户显式触发
        this.mgLamp = null;
        this.mgEvents = [];
        this.mgCoverage = null;
        this.mgReport = null;
        this.mgRunAt = "";
        this.mgCurrent = true;
        this.mgEmptyMsg = r.message || "还没有任何分析结果";
        this.mgNews = null;
        this.mgHealth = null;
        this.mgState = null;
        this.mgFallbackUsed = false;
        this.mgFallback = [];
        this.mgFold = {};
        this.mgPicks = {};
        this.mgShowAll = false;
        this.mgFilterSym = "";
        return;
      }
      this.mgEmptyMsg = "";
      // 新链路(盘前改造 v4):灯 + 事件簇 + 覆盖率
      this.mgLamp = r.lamp || null;
      this.mgEvents = r.events || [];
      this.mgCoverage = r.coverage || null;
      this.mgUncoveredText = (r.lamp && r.lamp.uncovered_reason_text) || "";
      this.mgWindow = r.window || null;
      this.mgReport = r.report || null;
      this.mgFallback = r.fallback_items || [];
      this.mgFallbackUsed = !!r.fallback_used;
      this.mgFold = {};
      // ★ 精选(§5.3):新数据进来重置视图状态
      this.mgPicks = r.picks || {};
      this.mgShowAll = false;
      this.mgFilterSym = "";
      // §4⑥ 时效:上次分析时刻 + 是否覆盖今日
      this.mgRunAt = r.run_at || "";
      this.mgCurrent = r.current !== false;
      // 旧字段保留兼容(回滚到 legacy 链路时前端仍能渲染)
      this.mgNews = r.news || null;
      this.mgHealth = r.news_health || null;
      this.mgState = r.state || this.mgLamp || null;
    },
    mgRunAtText() {
      // "上次分析 09/26 20:27"——用库存时间,不修饰
      if (!this.mgRunAt) return "";
      const s = String(this.mgRunAt).replace("T", " ");
      return `上次分析 ${s.slice(5, 16)}`;
    },
    // ---- 精选/筛选(§5.3,2026-10-01)----
    filterBySymbol(sym) {
      // 点标的行小灯 → 全量视图只看该标的命中的消息(数据源 = 每事件的 hits_symbols)
      if (this.mgFilterSym === sym) { this.clearFilter(); return; }
      this.mgFilterSym = sym;
      this.mgShowAll = true;           // 精选区可能不含该标的 → 进全量视图
    },
    clearFilter() {
      this.mgFilterSym = "";
      this.mgShowAll = !!this.mgPicksSections.length ? false : true;
    },
    toggleFold(e) {
      this.mgFold = { ...this.mgFold, [e.event_key]: !this.mgFold[e.event_key] };
    },
    foldOpen(e) {
      return !!this.mgFold[e.event_key];
    },
    symHitsShort(s) {
      const h = (s && s.hits) || [];
      if (!h.length) return "";
      return h.slice(0, 2).join("、") + (h.length > 2 ? ` +${h.length - 2}` : "");
    },
    symHitsFull(s) {
      const h = (s && s.hits) || [];
      return h.length ? `命中:${h.join("、")}` : "无消息命中(绿灯)";
    },
    newsCls(impact) {
      // 消息方向 = 通用语义(非价格):利好=绿(机会/绿灯行),利空=红(风险/红灯停)
      if (impact === "利好") return "nw up";
      if (impact === "利空") return "nw down";
      return "nw mid";
    },
    impactTag(impact) {
      return impact === "利好" ? "🟢" : impact === "利空" ? "🔴" : "⚪";
    },
    gradeTag(g) {
      return { 官方: "官", 媒体: "媒", 快讯: "快", 传闻: "闻" }[g] || g;
    },
    // 盘前状态灯点色(2026-09,交通灯语义,非涨跌语义)
    // 灰灯 = 数据不可用 / 分析降级 / 覆盖不足 —— **不知道就说不知道**(盘前改造 v4 §1.3)
    stClass(level) {
      if (level === "gray") return "st-gray";
      return level === "red" ? "st-red" : level === "yellow" ? "st-yellow" : "st-green";
    },
    // 消息关键词命中标签配色:通用语义(与状态灯一致)——利空=红系(风险),利好=绿系(机会),中度=琥珀
    pmTagCls(tag) {
      if (!tag) return "";
      if (tag.startsWith("利空·高危")) return "pm-bad";
      if (tag.startsWith("利空·中度")) return "pm-warn";
      if (tag.startsWith("利好")) return "pm-good";
      return "";
    },
  },

  watch: {
    // 悬浮面板显示偏好(可选列 + 仅持仓)变更即持久化到 localStorage
    floatCols: { deep: true, handler() { this.persistFloatPrefs(); } },
    floatOnlyHeld() { this.persistFloatPrefs(); },
    // R4:基准曲线数据变化(实时完成/回看切换/关闭)→ 重渲或销毁
    n2sBench() { this.$nextTick(() => this._renderN2sCurve()); },
  },

  async mounted() {
    // 跨窗口实时同步(网页看板 ↔ 悬浮面板):接收另一窗口广播的数据,直接应用(不再回播,防回环)
    if (_bc) {
      _bc.onmessage = (ev) => {
        const { type, payload } = ev.data || {};
        try {
          if (type === "wl" && Array.isArray(payload)) this.watchlist = payload;   // 空列表也同步(删光自选)
          if (type === "hold" && Array.isArray(payload)) this.holdings = payload;
          if (type === "marker" && payload && payload.sym) {
            this.markers = { ...this.markers, [payload.sym]: payload.panel };
            this.markersTime = { ...this.markersTime, [payload.sym]: payload.time || "" };
          }
        } catch (e) { /* 同步失败不影响本地状态 */ }
      };
    }
    // 浮窗模式:只加载悬浮面板所需数据(自选股 + 轮询),隐藏其余,供 pywebview 桌面分身加载
    if (FLOAT_MODE) {
      this.floatMode = true;
      document.body.classList.add("float-mode");
      this.loadWatchlist();
      this.loadHoldings();        // 持仓标记数据源(浮窗分支此前漏加载 → 桌面面板无"持"标记)
      this.loadPanelMarkers();   // 拉后端标记缓存(网页端此前刷新的快照,浮窗打开即有)
      this._started = true;       // 浮窗分支此前未置位 → restartPolling 守卫挡住 → 面板从不轮询(自选增删/行情不自动同步)
      this.loadRefreshConfig();   // 读 refresh_interval_sec 并启动轮询(自选股+指数)
      this.defaultFloatPrefs();
      // 供托盘唤醒时补刷一次(抵消 WebView 隐藏期对定时器的节流)
      window.__fpWake = () => { this.loadWatchlist(); this.loadHoldings(); this.loadPanelMarkers(); };
      // 把桌面窗口贴合到卡片实际尺寸(渲染后 + pywebview 桥就绪后各试一次)
      this.$nextTick(() => this.fitFloatWindow());
      window.addEventListener("pywebviewready", () => this.fitFloatWindow());
      return;
    }
    // 图表在 renderChart 里按需初始化(数据就绪、容器尺寸已定后再 echarts.init,避免
    // 提前 init 导致 dataZoom 状态损坏——见 renderChart 注释)
    this._started = true;
    this.loadIndices();
    this.loadWatchlist();
    this.loadMorning();        // 默认 tab 是盘前;读库路径毫秒级,直接拉(§4⑥)
    this.loadSettings();       // 内含 loadRefreshConfig → 按配置启动轮询(指数+候选池)
    this.defaultFloatPrefs();
    this.$nextTick(() => this.initFloatDrag());
    // 设置弹窗:按 Esc 关闭(与 X 按钮 / 点击遮罩 三路等效)
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && this.settingsOpen) this.closeSettings();
    });
    // 定时轮询由 loadSettings→loadRefreshConfig 依 web.yaml 的 refresh_interval_sec 启动
    // (默认 12s,顶部指数 + 候选股池一起刷;旧式固定 60s 仅刷指数的写法已移除)。
  },
});

// Vue 级错误钩子(2026-10-01):渲染/生命周期里的异常也进页内错误横幅 ——
// 黑屏不再无声;没有横幅脚本时退回 console。
app.config.errorHandler = (err, _vm, info) => {
  const msg = "[vue] " + ((err && (err.stack || err.message)) || err)
    + "\n        触发点: " + info;
  if (window.__reportErr) window.__reportErr(msg);
  console.error(msg);
};

// 事件簇行组件(精选区与全量列表共用一份模板,见 index.html 的 #ev-row-tpl)。
// 渲染辅助是**组件自己的方法** —— 带参函数不能放 computed(踩过:
// "evCls is not a function" 的黑屏),也不能复制两份。
// 信息流化(2026-10-01):标题白/正文灰、正文默认截断、AI 信息收进徽标。
app.component("event-cluster", {
  props: { e: { type: Object, required: true }, open: Boolean, dense: Boolean },
  emits: ["fold"],
  data() {
    return { openBody: {}, openAi: {} };
  },
  // ⚠️ **template 键是承重的**(2026-10-01 踩过):重写组件时漏掉它 →
  //    组件渲染**空内容**(生产版 Vue 静默,页面上一条消息都不显示)。
  template: "#ev-row-tpl",
  methods: {
    evImpactTag(e) {
      return e.polarity === "bullish" ? "🟢" : e.polarity === "bearish" ? "🔴" : "⚪";
    },
    evSevTag(e) {
      // ★ 程度词=高/中/低(§2.1:severity 与 polarity **正交**)。
      //   "高危/中度/轻度"是**利空专用**的风险警示语(灯的依据行用它);
      //   消息列表三种倾向都有 → 无差别写"高危"会把重大利好标成红色警示(实测 bug)。
      return { high: "高", medium: "中", low: "低" }[e.severity] || e.severity || "";
    },
    evSevCls(e) {
      // 标签配色按**倾向**:利空=红系警示,利好=绿系,中性=灰。程度只改字,不改色系。
      if (e.polarity === "bearish") {
        return e.severity === "high" ? "pm-bad"
          : e.severity === "medium" ? "pm-warn" : "t-normal";
      }
      return e.polarity === "bullish" ? "pm-good" : "t-normal";
    },
    shortTime(t) {
      // "2026-10-01T22:05" → "10-01 22:05"
      const s = String(t || "").replace("T", " ");
      return s.length >= 16 ? s.slice(5, 16) : s;
    },
    actorText(e) {
      return e.actor_name
        || (e.actor_id && e.actor_id !== "unknown" ? e.actor_id : "");
    },
    // ---- 标题/正文拆分:原文带【标题】→ 以原文为准;AI 标题只在无【】时顶替 ----
    _split(e) {
      const t = String(e.text || "");
      const m = t.match(/^【[^】]{1,60}】/);
      if (m) return { title: m[0], body: t.slice(m[0].length).trim() };
      return { title: "", body: t };
    },
    titleText(e) {
      const s = this._split(e);
      if (s.title) return s.title;
      // 无【】标题 → AI 的一句话标题顶替(与事件类型重名时不重复展示)
      return (e.event_label_cn && e.event_label_cn !== e.event_type_cn)
        ? e.event_label_cn : "";
    },
    bodyText(e) {
      const s = this._split(e);
      if (s.title) return s.body || this._aiLabel(e);
      return s.body;
    },
    _aiLabel(e) {
      return (e.event_label_cn && e.event_label_cn !== e.event_type_cn)
        ? e.event_label_cn : "";
    },
    aiTitle(e) {
      // 原文有【标题】时,AI 标题只在 AI 详情块里出现(去重,不占版面)
      return this._split(e).title ? this._aiLabel(e) : "";
    },
    bodyLong(e) {
      return String(this.bodyText(e) || "").length > 100;
    },
    toggleBody(e) {
      const k = e.representative_id;
      this.openBody = { ...this.openBody, [k]: !this.openBody[k] };
    },
    toggleAi(e) {
      const k = e.representative_id;
      this.openAi = { ...this.openAi, [k]: !this.openAi[k] };
    },
    aiTip(e) {
      const parts = [];
      if (e.importance) {
        parts.push(`重要性 ${"★".repeat(e.importance)}${"☆".repeat(5 - e.importance)}`);
        if (e.importance_reason) parts.push(e.importance_reason);
      }
      // pick_reason 与打分理由重复时不再显示(踩过:两条一模一样,纯冗余)
      if (e.pick_reason && e.pick_reason !== e.importance_reason) {
        parts.push(`为什么进精选:${e.pick_reason}`);
      }
      if (e.reasoning) parts.push(`判定理由:${e.reasoning}`);
      return parts.join("\n") || "AI 标注";
    },
    uncertainText(e) {
      const fs = (e && e.uncertain_fields) || [];
      const parts = [];
      if (fs.length) parts.push(`Agent 对以下字段存疑:${fs.join("、")}`);
      if (e && e.reasoning) parts.push(`理由:${e.reasoning}`);
      return parts.join("\n") || "存疑";
    },
  },
});

app.mount("#app");
