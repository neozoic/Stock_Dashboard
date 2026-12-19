// 选股汇总「行业 / 概念占比饼图」的计数、切片与排序逻辑。
// 这几个函数写在 select.html 的内联脚本里（IIFE 内，node 没法直接 require），
// 所以这里从页面源码里把函数原文抽出来跑 —— 改了页面逻辑，这个测试看到的就是真实代码。
// 用法: node tools/test_select_pies.js
"use strict";
const fs = require("fs");
const path = require("path");

const src = fs.readFileSync(path.join(__dirname, "..", "select.html"), "utf8");

function grab(name) {
  const m = src.match(new RegExp("function " + name + "\\s*\\([\\s\\S]*?\\n  \\}"));
  if (!m) throw new Error("select.html 里找不到函数 " + name);
  return m[0];
}
function constNum(name) {
  const m = src.match(new RegExp("var " + name + "\\s*=\\s*([0-9.]+)\\s*;"));
  if (!m) throw new Error("select.html 里找不到常量 " + name);
  return Number(m[1]);
}

// 页面里的 SD.series（drawer.js 导出）—— 这里只桩掉饼图用到的那一项
const SD = { series: { SERIES: ["#c1", "#c2", "#c3", "#c4", "#c5"], SERIES_OTHER: "#other" } };
// 阈值与色盲模拟矩阵也取页面里的真实值
const topN = constNum("PIE_TOP_N");
const maxLabels = constNum("PIE_MAX_LABELS");
const machado = (src.match(/var MACHADO = \{[\s\S]*?\n  \};/g) || []).join("\n");
if (!machado) throw new Error("select.html 里找不到 MACHADO");
const { countDesc, labelCount, pieSlices, restItems, colorLab, colorDist, orderSlices } = new Function(
  "SD", "PIE_TOP_N", "PIE_MAX_LABELS",
  machado + "\n" + grab("countDesc") + "\n" + grab("labelCount") + "\n" + grab("colorLab") + "\n" +
  grab("colorDist") + "\n" + grab("findOrder") + "\n" + grab("orderSlices") + "\n" +
  grab("pieSlices") + "\n" + grab("restItems") +
  "\nreturn { countDesc: countDesc, labelCount: labelCount, pieSlices: pieSlices, restItems: restItems," +
  " colorLab: colorLab, colorDist: colorDist, orderSlices: orderSlices };"
)(SD, topN, maxLabels);

let failed = 0;
function ok(cond, msg) {
  if (!cond) { failed++; console.error("FAIL: " + msg); }
}
function eq(a, b, msg) {
  ok(JSON.stringify(a) === JSON.stringify(b),
     msg + "  期望 " + JSON.stringify(b) + " 实际 " + JSON.stringify(a));
}
// 切片绕圆的先后由 orderSlices 决定（见用例 9），按名字核对颜色时不能依赖对象键序
const byName = (arr) => arr.map((d) => [d.name, d.itemStyle.color]).sort((a, b) => (a[0] < b[0] ? -1 : 1));

// 0) 前 N 名不能超过分类色板的数量 —— 超了就说明有切片没颜色可用
ok(topN === SD.series.SERIES.length,
   "PIE_TOP_N 应等于分类色数量  期望 " + SD.series.SERIES.length + " 实际 " + topN);

// 1) 行业计数：降序；同数按名称排（换日期不会因为排序抖动）
const rows = [
  { industry: "B", concepts: ["x", "y"] },
  { industry: "A", concepts: ["x"] },
  { industry: "C", concepts: [] },
  { industry: "A", concepts: ["y", "z"] },
  { industry: "", concepts: ["z"] }           // 没匹配到行业
];
const ind = countDesc(rows, (r) => (r.industry ? [r.industry] : []));
eq(ind.items, [{ name: "A", value: 2 }, { name: "B", value: 1 }, { name: "C", value: 1 }],
   "行业计数降序 + 同数按名称");
eq(ind.total, 4, "行业计数总数 = 有行业的标的数（未匹配的不计）");

// 2) 概念计数：一只标的的多个概念各计 1 次
const cpt = countDesc(rows, (r) => r.concepts || []);
eq(cpt.items, [{ name: "x", value: 2 }, { name: "y", value: 2 }, { name: "z", value: 2 }],
   "概念计数：同数按名称");
eq(cpt.total, 6, "概念计数总数 = 标签总数");

// 3) 每个类别单独一片，**没有「其他」**；前 maxLabels 片带标签；
//    前 5 名各一个分类色，其余中性灰。绕圆顺序由 orderSlices 决定（见用例 9），这里只核对集合。
const vals = [10, 9, 8, 7, 6, 5, 4, 3, 2, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1];   // 20 个类别
const many = { items: vals.map((v, i) => ({ name: "N" + (i + 1), value: v })),
               total: vals.reduce((a, b) => a + b, 0) };
const s1 = pieSlices(many, 0);
eq(s1.length, 20, "每个类别一片");
ok(!s1.some((d) => d.name === "其他"), "不出现「其他」");
eq(s1.map((d) => d.value).sort((a, b) => b - a), vals, "切片集合 = 全部类别");
eq(s1.filter((d) => d.labeled).length, 12, "前 12 片带标签");
eq(s1.filter((d) => d.labeled).map((d) => d.value).sort((a, b) => b - a), vals.slice(0, 12),
   "带标签的仍是只数最多的前 12 片（标签跟着切片走，不受排序影响）");
eq(s1.filter((d) => d.value >= 6).map((d) => d.itemStyle.color).sort(),
   ["#c1", "#c2", "#c3", "#c4", "#c5"].sort(), "前 5 名各一个分类色");
ok(s1.filter((d) => d.value < 6).every((d) => d.itemStyle.color === "#other"), "第 6 名起中性灰");
eq(s1.reduce((s, d) => s + d.value, 0), many.total, "合计 = 总数");

// 4) 类别少时全部带标签
const s3 = pieSlices({ items: [{ name: "A", value: 3 }, { name: "B", value: 1 }], total: 4 }, 0);
eq(s3.map((d) => d.name), ["A", "B"], "类别少时没有多余切片");
ok(s3.every((d) => d.labeled), "类别少时全部带标签");

// 5) 未匹配行业的标的单列一片
const s4 = pieSlices({ items: [{ name: "A", value: 3 }], total: 3 }, 2);
eq(s4.map((d) => [d.name, d.value, d.labeled]), [["A", 3, true], ["未匹配行业", 2, false]],
   "未匹配行业单独成片");

// 6) 明细 = 没标标签的那些（按只数降序，与饼图里的先后无关）
const r1 = restItems(many, "", 0);
eq(r1, many.items.slice(12), "明细 = 没标标签的那些（第 13 名起）");
const r2 = restItems({ items: [{ name: "A", value: 3 }], total: 3 }, "未匹配行业", 2);
eq(r2, [{ name: "未匹配行业", value: 2 }], "未匹配行业在明细里单列一项");
eq(restItems({ items: "ABCDE".split("").map((n, i) => ({ name: n, value: 5 - i })), total: 15 }, "", 0), [],
   "全部带标签时没有明细");

// 7) 概念饼图：切片用概念自己的固定色（与汇总表标签同色）；查不到 / 格式不对才退回分类色板
const s5 = pieSlices(
  { items: [{ name: "A", value: 3 }, { name: "B", value: 2 }, { name: "C", value: 1 }], total: 6 }, 0,
  { A: "#aabbcc", B: "red", C: "#12345" });
eq(byName(s5), [["A", "#aabbcc"], ["B", "#c2"], ["C", "#c3"]],
   "概念色：命中用概念色，非法值退回分类色");
// 第 6 名起同样用概念色；没有概念色的落到中性灰
const s6 = pieSlices(
  { items: [5, 4, 3, 2, 1.5, 1, 1].map((v, i) => ({ name: "M" + (i + 1), value: v })), total: 17.5 }, 0,
  { M6: "#00ff00" });
eq(byName(s6), [["M1", "#c1"], ["M2", "#c2"], ["M3", "#c3"], ["M4", "#c4"], ["M5", "#c5"],
                 ["M6", "#00ff00"], ["M7", "#other"]],
   "第 6 名起：有概念色用概念色，没有就用中性灰");

// 8) 面板窄时标签数收窄：maxLabels 传几就最多标几片（切片数不变）
eq(labelCount(many, 8), 8, "maxLabels 收窄标签数");
const s7 = pieSlices(many, 0, null, 8);
eq(s7.length, 20, "切片数不变（仍然每类一片）");
eq(s7.filter((d) => d.labeled).length, 8, "只标前 8 片");
eq(restItems(many, "", 0, 8).length, 12, "明细跟着变宽");
eq(labelCount(many, 2), topN, "再窄也至少标前 5 名");

// 9) 绕圆顺序：颜色相近的切片不挨着（含首尾相接）；颜色差得远的不被拆散
ok(colorDist(colorLab("#c0392b"), colorLab("#c13a2c")) < 5, "色差口径：相近的两色 ΔE 很小");
ok(colorDist(colorLab("#c0392b"), colorLab("#2980b9")) > 15, "色差口径：红与蓝 ΔE 很大");
const s8 = orderSlices([
  { name: "R1", labeled: true, itemStyle: { color: "#c0392b" } },
  { name: "R2", labeled: true, itemStyle: { color: "#c13a2c" } },
  { name: "G", labeled: true, itemStyle: { color: "#27ae60" } },
  { name: "B", labeled: true, itemStyle: { color: "#2980b9" } }
]);
const idx = (nm) => s8.findIndex((d) => d.name === nm);
const adjacent = (a, b) => Math.abs(idx(a) - idx(b)) === 1 ||
  (idx(a) === 0 && idx(b) === s8.length - 1) || (idx(b) === 0 && idx(a) === s8.length - 1);
ok(!adjacent("R1", "R2"), "颜色相近的两片不挨着（含首尾相接）");
eq(s8.length, 4, "排序不丢切片");
// 带标签的切片可以排到任何位置（不强制连续成扇），但标签跟着切片走
const s9 = orderSlices([
  { name: "L1", labeled: true, itemStyle: { color: "#c0392b" } },
  { name: "U1", labeled: false, itemStyle: { color: "#27ae60" } },
  { name: "L2", labeled: true, itemStyle: { color: "#2980b9" } },
  { name: "U2", labeled: false, itemStyle: { color: "#f1c40f" } }
]);
eq(s9.map((d) => [d.name, d.labeled]).sort(), [["L1", true], ["L2", true], ["U1", false], ["U2", false]],
   "排序不改变切片集合与标签归属");

if (failed) {
  console.error(failed + " 个用例失败");
  process.exit(1);
}
console.log("饼图计数 / 切片 / 排序逻辑：全部通过");
