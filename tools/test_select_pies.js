// 选股汇总「行业 / 概念占比饼图」的计数与切片逻辑。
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
// 三个阈值也取页面里的真实值
const topN = constNum("PIE_TOP_N");
const minShare = constNum("PIE_MIN_SHARE");
const maxNamed = constNum("PIE_MAX_NAMED");
const { countDesc, namedCount, pieSlices, restItems } = new Function(
  "SD", "PIE_TOP_N", "PIE_MIN_SHARE", "PIE_MAX_NAMED",
  grab("countDesc") + "\n" + grab("namedCount") + "\n" + grab("pieSlices") + "\n" + grab("restItems") +
  "\nreturn { countDesc: countDesc, namedCount: namedCount, pieSlices: pieSlices, restItems: restItems };"
)(SD, topN, minShare, maxNamed);

let failed = 0;
function ok(cond, msg) {
  if (!cond) { failed++; console.error("FAIL: " + msg); }
}
function eq(a, b, msg) {
  ok(JSON.stringify(a) === JSON.stringify(b),
     msg + "  期望 " + JSON.stringify(b) + " 实际 " + JSON.stringify(a));
}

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

// 3) 切片：前 5 名各一个分类色；第 6 名起占比 ≥ 1.5% 的也单独成片（色板用完 → 中性灰），最多 12 片
const vals = [10, 9, 8, 7, 6, 5, 4, 3, 2, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1];   // 20 个类别，合计 60
const many = { items: vals.map((v, i) => ({ name: "N" + (i + 1), value: v })), total: 60 };
const s1 = pieSlices(many, 0);
eq(namedCount(many), 12, "第 6 名起占比 ≥ 1.5% 的单独成片，最多 12 片");
eq(s1.map((d) => d.name),
   ["N1", "N2", "N3", "N4", "N5", "N6", "N7", "N8", "N9", "N10", "N11", "N12", "其他"],
   "切片顺序：单独成片的在前，其他在最后");
eq(s1.map((d) => d.value), [10, 9, 8, 7, 6, 5, 4, 3, 2, 1, 1, 1, 8], "其他 = 剩下 8 个之和");
eq(s1.map((d) => d.itemStyle.color), ["#c1", "#c2", "#c3", "#c4", "#c5"].concat(Array(8).fill("#other")),
   "颜色：5 色相按序，第 6 名起中性灰");
eq(s1[12].restCount, 8, "其他里折了几个类别");

// 4) 第 6 名起占比不到 1.5% 的不单独成片（再小就看不清扇形了）
const flat = {
  items: [5, 5, 5, 5, 5].concat(Array(175).fill(1)).map((v, i) => ({ name: "F" + (i + 1), value: v })),
  total: 200
};
const s2 = pieSlices(flat, 0);
eq(s2.map((d) => d.name), ["F1", "F2", "F3", "F4", "F5", "其他"], "占比 < 1.5% 的留在其他");
eq(s2[5].value, 175, "其他 = 剩下 175 个之和");
eq(s2[5].restCount, 175, "其他里折了几个类别");

// 5) 不超过 5 个类别：没有「其他」
const s3 = pieSlices({ items: [{ name: "A", value: 3 }, { name: "B", value: 1 }], total: 4 }, 0);
eq(s3.map((d) => d.name), ["A", "B"], "类别 ≤ 5 时不加其他");

// 6) 未匹配行业的标的折进「其他」
const s4 = pieSlices({ items: [{ name: "A", value: 3 }], total: 3 }, 2);
eq(s4.map((d) => [d.name, d.value]), [["A", 3], ["其他", 2]], "未匹配的只数计入其他");

// 7) 「其他」明细：与灰色切片的只数对得上，顺序与切片一致
const r1 = restItems(many, "", 0);
eq(r1, many.items.slice(12), "其他明细 = 没单独成片的那些（第 13 名起）");
eq(r1.reduce((s, it) => s + it.value, 0), s1[12].value, "其他明细合计 = 灰色切片");
const r2 = restItems({ items: [{ name: "A", value: 3 }], total: 3 }, "未匹配行业", 2);
eq(r2, [{ name: "未匹配行业", value: 2 }], "未匹配行业在明细里单列一项");
eq(r2.reduce((s, it) => s + it.value, 0), s4[1].value, "未匹配合计 = 灰色切片");
eq(restItems({ items: "ABCDE".split("").map((n, i) => ({ name: n, value: 5 - i })), total: 15 }, "", 0), [],
   "类别 ≤ 5 时没有其他明细");

// 8) 概念饼图：切片用概念自己的固定色（与汇总表标签同色）；查不到 / 格式不对才退回分类色板
const s5 = pieSlices(
  { items: [{ name: "A", value: 3 }, { name: "B", value: 2 }, { name: "C", value: 1 }], total: 6 }, 0,
  { A: "#aabbcc", B: "red", C: "#12345" });
eq(s5.map((d) => d.itemStyle.color), ["#aabbcc", "#c2", "#c3"],
   "概念色：命中用概念色，非法值退回分类色");
// 第 6 名起展开的切片同样用概念色；没有概念色的落到中性灰
const s6 = pieSlices(
  { items: [5, 4, 3, 2, 1.5, 1, 1].map((v, i) => ({ name: "M" + (i + 1), value: v })), total: 17.5 }, 0,
  { M6: "#00ff00" });
eq(s6.map((d) => d.itemStyle.color), ["#c1", "#c2", "#c3", "#c4", "#c5", "#00ff00", "#other"],
   "展开的切片：有概念色用概念色，没有就用中性灰");

// 9) 面板窄时上限收窄：maxNamed 传几就最多画几片，明细跟着收窄
eq(namedCount(many, 8), 8, "maxNamed 收窄单独成片的数量");
const s7 = pieSlices(many, 0, null, 8);
eq(s7.length, 9, "8 片 + 其他");
eq(s7[8].value, 13, "其他 = 剩下 12 个之和（2 + 11 个 1）");
eq(restItems(many, "", 0, 8).length, 12, "明细跟着收窄");
eq(namedCount(many, 2), topN, "上限再窄也至少画前 5 名");

if (failed) {
  console.error(failed + " 个用例失败");
  process.exit(1);
}
console.log("饼图计数 / 切片逻辑：全部通过");
