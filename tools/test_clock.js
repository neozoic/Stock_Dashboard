/* ============================================================
   开盘指示器（clock.js）时段逻辑回归测试
   —— 用固定时钟 + 桩 DOM 跑真实的 clock.js，验证各时刻的状态文案与倒计时

   跑法：node tools/test_clock.js
   退出码：0=全过，1=有不符合预期的用例

   为什么要有这个：23/5 制度下"夜盘属于下一个交易日"、
   "周五夜盘不存在"这些边界很容易改错，光看页面看不出来。
   ============================================================ */
const fs = require("fs");
const path = require("path");

const SRC = path.join(__dirname, "..", "clock.js");
const src = fs.readFileSync(SRC, "utf8");

function runAt(isoEt) {
  const FIXED = new Date(isoEt).getTime();
  class FakeDate extends Date {
    constructor(...a) { if (a.length === 0) super(FIXED); else super(...a); }
    static now() { return FIXED; }
  }
  const realDate = global.Date;
  global.Date = FakeDate;

  const els = {};
  function mkCls(store) {
    return {
      toggle: (c, on) => { on ? store.add(c) : store.delete(c); },
      add: c => store.add(c), remove: c => store.delete(c),
      contains: c => store.has(c),
    };
  }
  function mkEl(id) {
    const own = new Set();
    const stateText = { textContent: "" };
    return {
      id, textContent: "", _cls: own, _stateText: stateText,
      classList: mkCls(own),
      parentElement: { classList: mkCls(new Set()), _cls: new Set() },
      querySelector: () => stateText,
    };
  }
  global.document = { getElementById: (id) => (els[id] = els[id] || mkEl(id)) };
  global.setInterval = () => 0;
  global.window = {};

  try {
    // eslint-disable-next-line no-eval
    eval(src);
  } finally {
    global.Date = realDate;
  }
  const wrap = els["us-open"] ? els["us-open"].parentElement : null;
  return {
    text: els["us-open"] ? els["us-open"].textContent : "",
    state: els["us-state"] ? els["us-state"]._stateText.textContent.trim() : "",
    lit: wrap ? wrap.classList.contains("is-open") : null,
  };
}

// [说明, 美东时刻(ISO), 期望文案片段, 期望状态灯亮?]
const CASES = [
  // ---- 切换前：旧制度 ----
  ["切换前·周五盘中",      "2026-12-04T15:00:00-05:00", "盘中", true],
  ["切换前·周五盘后",      "2026-12-04T19:00:00-05:00", "盘后", false],
  // ---- 切换后：23/5 制度 ----
  ["切换后·周五20:30(周末前)", "2026-12-04T20:30:00-05:00", "距夜盘开盘", false],
  ["切换后·周五21:30",     "2026-12-04T21:30:00-05:00", "距开盘", false],
  ["切换后·周六02:00",     "2026-12-05T02:00:00-05:00", "距开盘", false],
  ["切换后·周日20:00",     "2026-12-06T20:00:00-05:00", "距夜盘开盘", false],
  ["切换后·周日21:30夜盘开", "2026-12-06T21:30:00-05:00", "夜盘", true],
  ["切换后·周一02:00夜盘续", "2026-12-07T02:00:00-05:00", "夜盘", true],
  ["切换后·周一08:00盘前",  "2026-12-07T08:00:00-05:00", "盘前", false],
  ["切换后·周一15:00盘中",  "2026-12-07T15:00:00-05:00", "盘中", true],
  ["切换后·周一17:00盘后",  "2026-12-07T17:00:00-05:00", "盘后", false],
  ["切换后·周一20:30休市窗口", "2026-12-07T20:30:00-05:00", "距夜盘开盘", false],
  ["切换后·周二10:00盘中",  "2026-12-08T10:00:00-05:00", "盘中", true],
];

let bad = 0;
for (const [desc, iso, want, wantLit] of CASES) {
  const r = runAt(iso);
  const okText = r.text.indexOf(want) >= 0;
  const okLit = r.lit === wantLit;
  const ok = okText && okLit;
  if (!ok) bad++;
  console.log(
    `${ok ? "PASS" : "FAIL"}  ${desc.padEnd(26)} ${r.text.padEnd(22)} ` +
    `状态:${(r.state || "--").padEnd(8)} 灯:${r.lit ? "亮" : "灭"}` +
    (ok ? "" : `  ← 期望 "${want}" 灯:${wantLit ? "亮" : "灭"}`)
  );
}
console.log(bad === 0 ? "\n全部通过" : `\n${bad} 项不符`);
process.exit(bad === 0 ? 0 : 1);
