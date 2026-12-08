// 静态卫生检查(2026-10-01):防止"带参函数放进 computed"的黑屏 bug 第三次复发。
// 规则:① computed 区不得有带参函数;② index.html 里以 fn(x) 形式调用的
// 标识符必须能在 methods/computed 中找到(computed 仅限无参使用)。
const fs = require("fs");
const js = fs.readFileSync(
  "E:/AgentProjects/AlphaPrism-premarket/alphaprism/web/static/app.js", "utf8");
const html = fs.readFileSync(
  "E:/AgentProjects/AlphaPrism-premarket/alphaprism/web/static/index.html", "utf8");

const lines = js.split("\n");
function block(startMarker) {
  const s = lines.findIndex((l) => l.startsWith(startMarker));
  if (s < 0) return null;
  let depth = 0, out = [];
  for (let i = s; i < lines.length; i++) {
    depth += (lines[i].match(/\{/g) || []).length - (lines[i].match(/\}/g) || []).length;
    out.push(lines[i]);
    if (i > s && depth <= 0) break;
  }
  return out;
}
const computed = block("  computed: {");
const methods = block("  methods: {");
const linesAll = lines;
const mStart = linesAll.findIndex((l) => l.trim() === "methods: {");
const wStart = linesAll.findIndex((l) => l.trim() === "watch: {");
const methodsBlock = linesAll.slice(mStart, wStart > mStart ? wStart : linesAll.length);
const getNames = (blk) => (blk || [])
  .map((l) => (l.match(/^    (?:async )?(\w+)\(/) || [])[1]).filter(Boolean);
const cNames = new Set(getNames(computed));
const mNames = new Set(getNames(methodsBlock));

// ① computed 里的带参定义
const bad = [];
(computed || []).forEach((l, i) => {
  const m = l.match(/^    (\w+)\((\w+)[,)]/);
  if (m) bad.push(`computed.${m[1]}(${m[2]}) —— 带参函数必须放 methods`);
});

// ② 模板中 fn(arg) 调用的解析
const tpl = html.replace(/<script[\s\S]*?<\/script>/g, ""); // 去掉 x-template/内联
const calls = new Set();
for (const m of tpl.matchAll(/([\w$]+)\(\s*[\w.'"[\]]+\s*\)/g)) calls.add(m[1]);
const known = new Set([
  "api", "fetch", "repeat", "slice", "join", "includes", "find", "filter",
  "indexOf", "Math", "Date", "String", "Number", "JSON", "split", "push",
  "toLocaleString", "toFixed", "encodeURIComponent", "hasOwnProperty",
]);
const missing = [...calls].filter((n) => !known.has(n)
  && !cNames.has(n) && !mNames.has(n)
  && !(js.includes(n + "(") && /\bmethods\b/.test("")));
// 组件内部的方法(evCls 等)在组件里,不算缺
const compNames = new Set();
const compBlock = js.substring(js.indexOf('app.component("event-cluster"'));
for (const m of compBlock.matchAll(/^    (\w+)\(/gm)) compNames.add(m[1]);
const reallyMissing = missing.filter((n) => !compNames.has(n));

console.log("computed 带参定义:", bad.length ? bad : "无 ✔");
console.log("模板调用但 app.js 未定义:", reallyMissing.length ? reallyMissing : "无 ✔");
console.log(`统计: computed ${cNames.size} 个 / methods ${mNames.size} 个 / 模板调用 ${calls.size} 个`);
