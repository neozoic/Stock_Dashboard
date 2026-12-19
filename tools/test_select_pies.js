// 选股汇总「行业 / 概念占比饼图」的计数、切片与图例逻辑。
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
// 两个阈值也取页面里的真实值
const topN = constNum("PIE_TOP_N");
const maxLabels = constNum("PIE_MAX_LABELS");
const { countDesc, labelCount, pieSlices, legendItems } = new Function(
  "SD", "PIE_TOP_N", "PIE_MAX_LABELS",
  grab("countDesc") + "\n" + grab("labelCount") + "\n" + grab("pieSlices") + "\n" + grab("legendItems") +
  "\nreturn { countDesc: countDesc, labelCount: labelCount, pieSlices: pieSlices, legendItems: legendItems };"
)(SD, topN, maxLabels);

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

// 3) 每个类别单独一片，**没有「其他」**，**按只数从大到小排**；
//    前 maxLabels 片带标签；前 5 名各一个分类色，其余中性灰
const vals = [10, 9, 8, 7, 6, 5, 4, 3, 2, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1];   // 20 个类别
const many = { items: vals.map((v, i) => ({ name: "N" + (i + 1), value: v })),
               total: vals.reduce((a, b) => a + b, 0) };
const s1 = pieSlices(many, 0);
eq(s1.length, 20, "每个类别一片");
ok(!s1.some((d) => d.name === "其他"), "不出现「其他」");
eq(s1.map((d) => d.value), vals, "按只数从大到小依次排列");
eq(s1.map((d) => d.labeled), Array(12).fill(true).concat(Array(8).fill(false)), "前 12 片带标签");
eq(s1.map((d) => d.itemStyle.color), ["#c1", "#c2", "#c3", "#c4", "#c5"].concat(Array(15).fill("#other")),
   "颜色：前 5 名各一个分类色，第 6 名起中性灰");
eq(s1.reduce((s, d) => s + d.value, 0), many.total, "合计 = 总数");

// 4) 类别少时全部带标签
const s3 = pieSlices({ items: [{ name: "A", value: 3 }, { name: "B", value: 1 }], total: 4 }, 0);
eq(s3.map((d) => d.name), ["A", "B"], "类别少时没有多余切片");
ok(s3.every((d) => d.labeled), "类别少时全部带标签");

// 5) 未匹配行业的标的单列一片，排在最后
const s4 = pieSlices({ items: [{ name: "A", value: 3 }], total: 3 }, 2);
eq(s4.map((d) => [d.name, d.value, d.labeled]), [["A", 3, true], ["未匹配行业", 2, false]],
   "未匹配行业单独成片");

// 6) 图例：**全部**类别（不只是没标标签的），顺序与饼图一致；没匹配到行业的单列一项
const l1 = legendItems(many, "", 0);
eq(l1, many.items, "图例 = 全部类别，顺序与饼图一致");
eq(l1.reduce((s, it) => s + it.value, 0), many.total, "图例合计 = 总数");
const l2 = legendItems({ items: [{ name: "A", value: 3 }], total: 3 }, "未匹配行业", 2);
eq(l2, [{ name: "A", value: 3 }, { name: "未匹配行业", value: 2 }], "图例含未匹配行业");

// 7) 行业 / 概念饼图：切片用板块自己的固定色（与汇总表标签同色）；查不到 / 格式不对才退回分类色板
const s5 = pieSlices(
  { items: [{ name: "A", value: 3 }, { name: "B", value: 2 }, { name: "C", value: 1 }], total: 6 }, 0,
  { A: "#aabbcc", B: "red", C: "#12345" });
eq(s5.map((d) => d.itemStyle.color), ["#aabbcc", "#c2", "#c3"],
   "板块色：命中用板块色，非法值退回分类色");
// 第 6 名起同样用板块色；没有的落到中性灰
const s6 = pieSlices(
  { items: [5, 4, 3, 2, 1.5, 1, 1].map((v, i) => ({ name: "M" + (i + 1), value: v })), total: 17.5 }, 0,
  { M6: "#00ff00" });
eq(s6.map((d) => d.itemStyle.color), ["#c1", "#c2", "#c3", "#c4", "#c5", "#00ff00", "#other"],
   "第 6 名起：有板块色用板块色，没有就用中性灰");

// 8) 标签数按"两侧都排得下"收窄：perSide 是每侧容量（切片数与顺序不变）。
//    many 从 0° 起顺时针排：前 4 片的中心在右半边（< 180°），第 5 片起在左半边
eq(labelCount(many, 12), 12, "容量足够时标满 12 片");
eq(labelCount(many, 5), 9, "每侧只排得下 5 个时：右 4 + 左 5");
eq(labelCount(many, 1), 1, "再窄也至少标最大的那一片");
const s7 = pieSlices(many, 0, null, 5);
eq(s7.map((d) => d.value), vals, "切片数与顺序不变（仍然每类一片、按只数降序）");
eq(s7.filter((d) => d.labeled).length, 9, "只标前 9 片");
eq(legendItems(many, "", 0).length, 20, "图例不受标签数影响（始终全部）");

if (failed) {
  console.error(failed + " 个用例失败");
  process.exit(1);
}
console.log("饼图计数 / 切片 / 图例逻辑：全部通过");
