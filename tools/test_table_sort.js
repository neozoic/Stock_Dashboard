// 表格表头点击排序（common.js 的 TableSort）逻辑单测。
// TableSort 写在 common.js 末尾的 IIFE 里，node 不能直接 require（还依赖 document 事件），
// 所以从源码里抽出那一段，用 vm 在最小的 window/document 桩里跑。
// 用法: node tools/test_table_sort.js
"use strict";
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const src = fs.readFileSync(path.join(__dirname, "..", "common.js"), "utf8");
const marker = "表格表头点击排序（2026-12-22 用户要求）";
const idx = src.indexOf(marker);
if (idx < 0) { console.error("FAIL: common.js 里找不到 TableSort 段落"); process.exit(1); }
// 从注释块开头一直取到文件末尾（TableSort 是最后一个 IIFE）
const code = src.slice(src.lastIndexOf("/* =", idx));

const listeners = {};
const sandbox = {
  window: {},
  document: { addEventListener: function () {} },
  console: console
};
vm.createContext(sandbox);
vm.runInContext(code, sandbox);
const TS = sandbox.window.TableSort;
if (!TS) { console.error("FAIL: common.js 没有导出 window.TableSort"); process.exit(1); }

let failed = 0;
function ok(cond, msg) { if (!cond) { failed++; console.error("FAIL: " + msg); } }
function eq(a, b, msg) {
  ok(JSON.stringify(a) === JSON.stringify(b),
     msg + "  期望 " + JSON.stringify(b) + " 实际 " + JSON.stringify(a));
}

// 测试数据：含空值、同值、字符串、负数
const rows = [
  { id: "a", n: 3,   s: "B",  name: "c" },
  { id: "b", n: null, s: "A", name: "a" },
  { id: "c", n: 3,   s: "C",  name: "b" },
  { id: "d", n: -1,  s: "",   name: "d" },
  { id: "e", n: 10,  s: "A",  name: "e" }
];
const getter = (it, key) => it[key];
const ids = (arr) => arr.map(x => x.id);

// 1) 默认（未排序）= 原始顺序
eq(ids(TS.sort("t1", rows, getter)), ["a", "b", "c", "d", "e"], "默认排序=原始顺序");

// 2) 第一次点击某列 = 降序；空值（null/""）排最后；同值保持原顺序
let st = TS.cycle("t1", "n");
eq(st.dir, "desc", "第一次点击 → 降序");
eq(ids(TS.sort("t1", rows, getter)), ["e", "a", "c", "d", "b"], "数值降序（空值最后，同值稳定）");

// 3) 再点同列 = 正序；空值仍在最后
st = TS.cycle("t1", "n");
eq(st.dir, "asc", "第二次点击 → 正序");
eq(ids(TS.sort("t1", rows, getter)), ["d", "a", "c", "e", "b"], "数值正序（空值最后，同值稳定）");

// 4) 第三次点同列 = 回到默认
st = TS.cycle("t1", "n");
ok(st.key === null && st.dir === null, "第三次点击 → 默认（清空状态）");
eq(ids(TS.sort("t1", rows, getter)), ["a", "b", "c", "d", "e"], "默认恢复原顺序");

// 5) 换列直接降到降序
TS.cycle("t1", "s");
eq(ids(TS.sort("t1", rows, getter)), ["c", "a", "b", "e", "d"], "换列从降序开始（空串最后，同值稳定）");

// 6) 正序 / 降序字符串（A→Z / Z→A）
TS.cycle("t1", "s");
eq(ids(TS.sort("t1", rows, getter)), ["b", "e", "a", "c", "d"], "字符串正序（空串最后）");

// 7) 不同 id 的状态互相独立
TS.cycle("t2", "n");
eq(ids(TS.sort("t2", rows, getter)), ["e", "a", "c", "d", "b"], "不同表格 id 状态独立");
ok(TS.state("t1").key === "s", "t1 的状态不受 t2 影响");

// 8) attr()：生效列带 data-ts-dir，其它列只有 data-ts-id/key
const a1 = TS.attr("t1", "s");
ok(a1.indexOf('data-ts-id="t1"') >= 0 && a1.indexOf('data-ts-key="s"') >= 0, "attr 含 id/key");
ok(a1.indexOf('data-ts-dir="asc"') >= 0, "当前排序列 attr 带 dir");
ok(TS.attr("t1", "n").indexOf("data-ts-dir") < 0, "非当前排序列不带 dir");

// 9) 空数组 / null 不崩
eq(TS.sort("t3", [], getter), [], "空数组");
eq(TS.sort("t3", null, getter), [], "null 行数组");

if (failed) {
  console.error("FAILED: " + failed + " 项");
  process.exit(1);
}
console.log("OK: TableSort 单测全过");
