// 全市场热力图（heatmap.js）纯逻辑单测：色档、squarified treemap、行业分组布局。
// heatmap.js 顶层不碰 DOM（只在 render/resize 里访问 document），node 可直接 require。
// 用法: node tools/test_heatmap.js
"use strict";
require("../heatmap.js");
const HM = globalThis.MarketHeatmap;
if (!HM) { console.error("FAIL: heatmap.js 没有导出 MarketHeatmap"); process.exit(1); }

let failed = 0;
function ok(cond, msg) { if (!cond) { failed++; console.error("FAIL: " + msg); } }
function eq(a, b, msg) {
  ok(JSON.stringify(a) === JSON.stringify(b),
     msg + "  期望 " + JSON.stringify(b) + " 实际 " + JSON.stringify(a));
}
function near(a, b, tol) { return Math.abs(a - b) <= (tol || 1e-6); }

// ---------- 1) 色档边界 ----------
eq(HM.colorFor(-8), HM.BINS[0].color, "≤-7% 深绿");
eq(HM.colorFor(-7), HM.BINS[0].color, "-7% 落 ≤-7% 档");
eq(HM.colorFor(-3.01), HM.BINS[1].color, "-3.01% 落 -7~-3 档");
eq(HM.colorFor(-3), HM.BINS[2].color, "-3% 落 -3~0 档");
eq(HM.colorFor(-0.01), HM.BINS[2].color, "-0.01% 落 -3~0 档");
eq(HM.colorFor(0), HM.BINS[3].color, "0% 中性灰");
eq(HM.colorFor(null), HM.BINS[3].color, "停牌(null) 中性灰");
eq(HM.colorFor(undefined), HM.BINS[3].color, "缺失 中性灰");
eq(HM.colorFor(NaN), HM.BINS[3].color, "NaN 中性灰");
eq(HM.colorFor(0.01), HM.BINS[4].color, "0.01% 落 0~3 档");
eq(HM.colorFor(3), HM.BINS[5].color, "3% 落 3~7 档");
eq(HM.colorFor(7), HM.BINS[6].color, "7% 落 ≥7% 档");
eq(HM.colorFor(20), HM.BINS[6].color, "涨停仍是最红档");
ok(HM.BINS.length === 7, "7 个色档（含中性灰）");
ok(HM.colorFor(5) !== HM.colorFor(-5), "涨跌颜色不同");

// ---------- 2) 文本对比度：每档底色与选中的字色 ≥ 4.5 ----------
function lum(hex) {
  const f = (c) => { c /= 255; return c <= 0.04045 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4); };
  return 0.2126 * f(parseInt(hex.slice(1, 3), 16)) + 0.7152 * f(parseInt(hex.slice(3, 5), 16)) +
         0.0722 * f(parseInt(hex.slice(5, 7), 16));
}
function contrast(a, b) {
  const la = lum(a), lb = lum(b), hi = Math.max(la, lb), lo = Math.min(la, lb);
  return (hi + 0.05) / (lo + 0.05);
}
HM.BINS.forEach(function (b) {
  const tc = HM.textColorFor(b.color);
  ok(contrast(b.color, tc) >= 4.5, "色档 " + b.label + " 字色对比度 ≥4.5（实际 " +
     contrast(b.color, tc).toFixed(2) + "）");
});

// ---------- 3) squarify：面积守恒、无重叠、铺满矩形 ----------
const items = [
  { id: 1, value: 500 }, { id: 2, value: 250 }, { id: 3, value: 120 },
  { id: 4, value: 80 }, { id: 5, value: 50 }, { id: 6, value: 20 }, { id: 7, value: 5 }
];
const rects = HM.squarify(items, 0, 0, 400, 300);
eq(rects.length, items.length, "squarify 每项都落位");
const totalV = items.reduce((a, x) => a + x.value, 0);
rects.forEach(function (r) {
  ok(r.x >= -1e-6 && r.y >= -1e-6 && r.x + r.w <= 400 + 1e-6 && r.y + r.h <= 300 + 1e-6,
     "方块不超出边界 " + r.item.id);
  ok(r.w > 0 && r.h > 0, "方块宽高为正 " + r.item.id);
  ok(near(r.w * r.h, r.item.value / totalV * 400 * 300, 1e-3),
     "面积 ∝ 市值（" + r.item.id + "）");
});
// 无重叠
function overlap(a, b) {
  const x = Math.min(a.x + a.w, b.x + b.w) - Math.max(a.x, b.x);
  const y = Math.min(a.y + a.h, b.y + b.h) - Math.max(a.y, b.y);
  return x > 1e-6 && y > 1e-6;
}
for (let i = 0; i < rects.length; i++) {
  for (let j = i + 1; j < rects.length; j++) {
    ok(!overlap(rects[i], rects[j]), "无重叠 " + rects[i].item.id + " / " + rects[j].item.id);
  }
}
const areaSum = rects.reduce((a, r) => a + r.w * r.h, 0);
ok(near(areaSum, 400 * 300, 1e-3), "总面积 = 矩形面积");
// 大市值块面积 ≥ 小市值块
const byVal = rects.slice().sort((a, b) => b.item.value - a.item.value);
ok(byVal[0].w * byVal[0].h > byVal[byVal.length - 1].w * byVal[byVal.length - 1].h,
   "大市值方块更大");

// 空 / 坏输入
eq(HM.squarify([], 0, 0, 100, 100), [], "空列表 → 空");
eq(HM.squarify([{ value: 0 }, { value: -5 }], 0, 0, 100, 100), [], "非正值被忽略");
eq(HM.squarify(items, 0, 0, 0, 100), [], "零宽度 → 空");

// ---------- 4) buildLayout：行业分组、市值、加权涨跌幅 ----------
const stocks = [
  { code: "600519", name: "贵州茅台", dash: "600519.SH", price: 1500, change_pct: 2.0,
    total_mv: 20000e8, float_mv: 20000e8, industry: "白酒Ⅱ", amount: 50e8 },
  { code: "000858", name: "五粮液", dash: "000858.SZ", price: 140, change_pct: -1.0,
    total_mv: 5000e8, float_mv: 4000e8, industry: "白酒Ⅱ", amount: 20e8 },
  { code: "601398", name: "工商银行", dash: "601398.SH", price: 8.8, change_pct: 0.0,
    total_mv: 30000e8, float_mv: 20000e8, industry: "银行Ⅱ", amount: 25e8 },
  { code: "600036", name: "招商银行", dash: "600036.SH", price: 40, change_pct: 8.5,
    total_mv: 10000e8, float_mv: 9000e8, industry: "银行Ⅱ", amount: 40e8 },
  { code: "300750", name: "宁德时代", dash: "300750.SZ", price: 200, change_pct: null,
    total_mv: 10000e8, float_mv: 8000e8, industry: "电池", amount: null },
  { code: "000001", name: "无市值", dash: "000001.SZ", price: 10, change_pct: 1.0,
    total_mv: null, float_mv: null, industry: "银行Ⅱ", amount: 1e8 },
  { code: "920001", name: "无行业", dash: "920001.BJ", price: 5, change_pct: -9.0,
    total_mv: 50e8, float_mv: 30e8, industry: "", amount: 1e8 },
];
const lay = HM.buildLayout(stocks, 1000, 600);
eq(lay.tiles.length, 6, "无市值标的被剔除（6 只有效）");
eq(lay.groups.length, 4, "4 个行业（含「其他」）");
const bank = lay.groups.find((g) => g.name === "银行Ⅱ");
ok(!!bank, "银行Ⅱ 分组存在");
ok(near(bank.pct, (0 * 30000 + 8.5 * 10000) / 40000, 1e-9), "行业涨跌幅按市值加权");
const wine = lay.groups.find((g) => g.name === "白酒Ⅱ");
ok(near(wine.pct, (2.0 * 20000 + -1.0 * 5000) / 25000, 1e-9), "白酒Ⅱ 加权涨跌幅");
const other = lay.groups.find((g) => g.name === "其他");
ok(!!other && other.count === 1, "行业缺失归到「其他」");
ok(bank.value > wine.value && wine.value > other.value, "行业按市值排序");
// 行业面积 ∝ 市值
const totalMv = stocks.reduce((a, s) => a + (s.total_mv || 0), 0);
const tileArea = lay.tiles.reduce((a, t) => a + t.w * t.h, 0);
const innerArea = (1000 - 3) * (600 - 3);
ok(Math.abs(tileArea / innerArea - 1) < 0.08, "个股方块覆盖组内区域（≥92%）实际 " +
   (tileArea / innerArea * 100).toFixed(1) + "%");
ok(bank.w * bank.h > other.w * other.h, "大行业分到更大方块");
// 无重叠
for (let i = 0; i < lay.tiles.length; i++) {
  for (let j = i + 1; j < lay.tiles.length; j++) {
    ok(!overlap(lay.tiles[i], lay.tiles[j]), "个股方块无重叠 " + lay.tiles[i].stock.code +
       " / " + lay.tiles[j].stock.code);
  }
  ok(lay.tiles[i].x >= 0 && lay.tiles[i].y >= 0 && lay.tiles[i].x + lay.tiles[i].w <= 1000 + 1e-6
     && lay.tiles[i].y + lay.tiles[i].h <= 600 + 1e-6, "个股方块在画布内 " + lay.tiles[i].stock.code);
  ok(!!lay.tiles[i].color, "每个方块有颜色");
}
// 行业头带只给足够大的组
lay.groups.forEach((g) => {
  if (g.w >= 46 && g.h >= 26) ok(g.headerH === 15, "够大的行业带头带: " + g.name);
  else ok(g.headerH === 0, "小行业不带头带: " + g.name);
});
// 全市场缩量测试：5000 只随机股票不崩、覆盖大部分面积
const big = [];
let seed = 7;
function rnd() { seed = (seed * 1103515245 + 12345) & 0x7fffffff; return seed / 0x7fffffff; }
for (let i = 0; i < 5000; i++) {
  big.push({
    code: String(600000 + i), name: "股" + i, dash: (600000 + i) + ".SH",
    price: 10, change_pct: (rnd() - 0.5) * 20,
    total_mv: Math.pow(10, 8.5 + rnd() * 4), float_mv: 1e9,
    industry: "行业" + (i % 120), amount: 1e7
  });
}
const t0 = Date.now();
const bigLay = HM.buildLayout(big, 1400, 680);
const elapsed = Date.now() - t0;
// 合成数据是均匀随机市值（比真实市场更极端，几千只 <1px 的极小方块按阈值丢弃）
ok(bigLay.tiles.length > 4300, "全市场 5000 只大部分落位（实际 " + bigLay.tiles.length + "）");
ok(elapsed < 1500, "布局耗时 < 1.5s（实际 " + elapsed + "ms）");
const bigArea = bigLay.tiles.reduce((a, t) => a + t.w * t.h, 0);
ok(bigArea / (1397 * 677) > 0.9, "全市场方块覆盖 >90%（" +
   (bigArea / (1397 * 677) * 100).toFixed(1) + "%）");

// ---------- 5) 格式化 ----------
ok(HM.fmtPct(1.234) === "+1.23%", "fmtPct 正值带 +");
ok(HM.fmtPct(-1.2) === "-1.20%", "fmtPct 负值");
ok(HM.fmtPct(null) === "停牌", "fmtPct null → 停牌");
ok(HM.fmtMv(3147067250096).indexOf("万亿") > 0, "fmtMv 万亿");
ok(HM.fmtMv(93445601).indexOf("万") > 0, "fmtMv 万");

if (failed) {
  console.error("FAILED: " + failed + " 项");
  process.exit(1);
}
console.log("OK: 热力图逻辑单测全过");
