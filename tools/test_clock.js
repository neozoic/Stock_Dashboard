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
    const el = {
      id, textContent: "", _cls: own, _stateText: stateText,
      style: {}, className: "", title: "",
      classList: mkCls(own),
      parentElement: { classList: mkCls(new Set()), _cls: new Set() },
      querySelector: () => stateText,
      _children: [],
      set innerHTML(v) { if (v === "") this._children = []; },
      get innerHTML() { return ""; },
      appendChild(c) { this._children.push(c); return c; },
      _find(sel) {
        return this._children.find(c => sel === "." + c.className) || null;
      },
    };
    // querySelector 有两种用途：取 .state-text（时钟状态）/ 取 .tl-mark（色条指针）
    el.querySelector = function (sel) {
      if (sel === ".state-text") return stateText;
      return el._find(sel);
    };
    return el;
  }
  global.document = {
    getElementById: (id) => (els[id] = els[id] || mkEl(id)),
    createElement: (tag) => mkEl(tag),
    body: mkEl("body"),
  };
  global.setInterval = () => 0;
  global.window = {};

  // 还原真实层级：#us-state → .clock-row → .clock-group
  // （加了时段色条后内容被包在 .clock-row 里，
  //   "is-open" 必须加到 .clock-group 上，否则状态圆点不变色 —— 2026-12-03 踩过）
  function wire(prefix) {
    const row = mkEl(prefix + "-row");
    row.className = "clock-row";
    const grp = mkEl(prefix + "-grp");
    grp.className = "clock-group";
    grp.classList.add("clock-group");
    row.parentElement = grp;
    ["state", "open", "tl"].forEach(function (k) {
      const id = prefix + "-" + k;
      els[id] = els[id] || mkEl(id);
      els[id].parentElement = row;
    });
    return grp;
  }
  const cnGrp = wire("cn");
  const usGrp = wire("us");

  try {
    // eslint-disable-next-line no-eval
    eval(src);
  } finally {
    global.Date = realDate;
  }
  const wrap = els["us-open"] ? els["us-open"].parentElement : null;
  const tl = els["us-tl"];
  const mark = tl ? tl._find(".tl-mark") : null;
  const cnTl = els["cn-tl"];
  const cnMark = cnTl ? cnTl._find(".tl-mark") : null;
  return {
    text: els["us-open"] ? els["us-open"].textContent : "",
    state: els["us-state"] ? els["us-state"]._stateText.textContent.trim() : "",
    // 状态灯/高亮要看 .clock-group 上的 is-open（不是 .clock-row）
    lit: usGrp ? usGrp.classList.contains("is-open") : null,
    litCn: cnGrp ? cnGrp.classList.contains("is-open") : null,
    // 色条：段数 + 三角位置(%)
    title: els["us-open"] ? els["us-open"].title : "",
    stateTitle: els["us-state"] ? els["us-state"].title : "",
    tlSegs: tl ? tl._children.filter(c => c.className === "tl-seg").length : 0,
    tlMark: mark ? parseFloat(mark.style.left) : null,
    cnText: els["cn-open"] ? els["cn-open"].textContent : "",
    cnState: els["cn-state"] ? els["cn-state"]._stateText.textContent.trim() : "",
    cnTitle: els["cn-open"] ? els["cn-open"].title : "",
    cnSegs: cnTl ? cnTl._children.filter(c => c.className === "tl-seg").length : 0,
    cnMark: cnMark ? parseFloat(cnMark.style.left) : null,
  };
}

// [说明, 美东时刻(ISO), 期望文案片段, 期望状态灯亮?, 期望色条段数]
const CASES = [
  // ---- 切换前：旧制度（色条 5 段）----
  ["切换前·周五盘中",      "2026-12-04T15:00:00-05:00", "盘中", true, 5],
  ["切换前·周五盘后",      "2026-12-04T19:00:00-05:00", "盘后", false, 5],
  // ---- 切换后：23/5（可交易口径）----
  // 交易所夜盘 21:00→04:00；但 20:00-21:00 交易所暂停、ATS(Blue Ocean)+清算已开，
  // 券商能接单 → 这一小时按"夜盘"算（灯亮）。
  // 隔夜只在**周日~周四晚上**开（ATS 只在周日到周四开），周五/周六晚上仍休市。
  ["切换后·周五20:30(周五无夜盘)", "2026-12-04T20:30:00-05:00", "距夜盘开盘", false, 6],
  ["切换后·周五21:30",     "2026-12-04T21:30:00-05:00", "距夜盘开盘", false, 6],
  ["切换后·周六02:00",     "2026-12-05T02:00:00-05:00", "距夜盘开盘", false, 6],
  ["切换后·周六20:30(周六无夜盘)", "2026-12-05T20:30:00-05:00", "距夜盘开盘", false, 6],
  ["切换后·周日20:00隔夜ATS开", "2026-12-06T20:00:00-05:00", "夜盘", true, 6],
  ["切换后·周日20:30隔夜ATS", "2026-12-06T20:30:00-05:00", "夜盘", true, 6],
  ["切换后·周日21:30夜盘开", "2026-12-06T21:30:00-05:00", "夜盘", true, 6],
  ["切换后·周一02:00夜盘续", "2026-12-07T02:00:00-05:00", "夜盘", true, 6],
  ["切换后·周一08:00盘前",  "2026-12-07T08:00:00-05:00", "盘前", false, 6],
  ["切换后·周一15:00盘中",  "2026-12-07T15:00:00-05:00", "盘中", true, 6],
  ["切换后·周一17:00盘后",  "2026-12-07T17:00:00-05:00", "盘后", false, 6],
  ["切换后·周一20:30隔夜ATS", "2026-12-07T20:30:00-05:00", "夜盘", true, 6],
  ["切换后·周二10:00盘中",  "2026-12-08T10:00:00-05:00", "盘中", true, 6],
  // ---- 夏令时（EDT, UTC-4）----
  // 时段表是"美东墙钟"，clock.js 用 IANA America/New_York 取偏移，DST 自动切换。
  // 但**上面的用例全是 12 月（冬令时）**，夏令时一个都没覆盖 ——
  // 如果 _etWallToUtc 的偏移算反了，只在夏令时才会差 1 小时（UTC-4 vs -5），
  // 冬令时的用例测不出来。
  //
  // ⚠️ 必须用 **2027 年**的夏令时：23/5 是 2026-12-06 才上线的，
  // 2026 年 7 月还走旧制度（`US_235_SWITCH_MS` 之前）—— 用 2026-07 测
  // 只会测到旧逻辑，看着像 FAIL 其实是正确行为（2026-12-06 踩过这个坑）。
  // ⚠️ 不能用 2027-07-05（周一）—— 独立日 7/4 是周日，7/5 是 NYSE 补休日，
  // 2026-12-25 加休市日历后这天是休市；改用同一周周三 07-07。
  ["夏令时·周三20:30隔夜ATS", "2027-07-07T20:30:00-04:00", "夜盘", true, 6],
  ["夏令时·周三21:30夜盘",   "2027-07-07T21:30:00-04:00", "夜盘", true, 6],
  ["夏令时·周三02:00夜盘续",  "2027-07-07T02:00:00-04:00", "夜盘", true, 6],
  ["夏令时·周三10:00盘中",   "2027-07-07T10:00:00-04:00", "盘中", true, 6],
  ["夏令时·周五20:30(无夜盘)", "2027-07-09T20:30:00-04:00", "距夜盘开盘", false, 6],
  // ---- 休市日历（2026-12-25 用户要求：中美休市都要识别）----
  ["圣诞·美股休市(中午)",    "2026-12-25T12:27:00-05:00", "距夜盘开盘", false, 1],
  ["圣诞·美股休市(凌晨)",    "2026-12-25T00:30:00-05:00", "距夜盘开盘", false, 1],
  ["圣诞·美股休市(夜盘时段)", "2026-12-25T22:00:00-05:00", "距夜盘开盘", false, 1],
  ["平安夜·提前收盘盘中",    "2026-12-24T10:00:00-05:00", "盘中", true, 5],
  ["平安夜·提前收盘盘后",    "2026-12-24T14:00:00-05:00", "盘后", false, 5],
  ["平安夜·17点后休市",      "2026-12-24T18:00:00-05:00", "距夜盘开盘", false, 5],
  ["平安夜·夜盘也无(次日休市)", "2026-12-24T21:30:00-05:00", "距夜盘开盘", false, 5],
  ["2027感恩节次日·提前收盘盘后", "2027-11-26T14:30:00-05:00", "盘后", false, 5],
  // 2026-12-06 之前走旧时段制度（16:00 收盘、无夜盘），休市仍识别，措辞是「距开盘」
  ["独立日补休·休市(旧制度)", "2026-07-03T10:00:00-05:00", "距开盘", false, 1],
  ["感恩节·休市(旧制度)",     "2026-11-26T10:00:00-05:00", "距开盘", false, 1],
  ["马丁路德金日·休市(旧制度)", "2026-01-19T10:00:00-05:00", "距开盘", false, 1],
  ["2027元旦·美股休市",      "2027-01-01T10:00:00-05:00", "距夜盘开盘", false, 1],
  ["2027独立日补休·休市",    "2027-07-05T10:00:00-04:00", "距夜盘开盘", false, 1],
  ["2027圣诞补休·休市",      "2027-12-24T10:00:00-05:00", "距夜盘开盘", false, 1],
  ["2027跨年·休市",          "2027-12-31T10:00:00-05:00", "距夜盘开盘", false, 1],
  // DST 切换当天（2027-03-14 春令时开始，凌晨 2 点跳到 3 点）
  ["DST切换日·周日21:30",    "2027-03-14T21:30:00-04:00", "夜盘", true, 6],
  ["DST切换日·周一20:30",    "2027-03-15T20:30:00-04:00", "夜盘", true, 6],
];

let bad = 0;
for (const [desc, iso, want, wantLit, wantSegs] of CASES) {
  const r = runAt(iso);
  const okText = r.text.indexOf(want) >= 0;
  const okLit = r.lit === wantLit;
  const okSegs = r.tlSegs === wantSegs;
  const ok = okText && okLit && okSegs;
  if (!ok) bad++;
  console.log(
    `${ok ? "PASS" : "FAIL"}  ${desc.padEnd(26)} ${r.text.padEnd(22)} ` +
    `状态:${(r.state || "--").padEnd(8)} 灯:${r.lit ? "亮" : "灭"} ` +
    `色条:${r.tlSegs}段 三角:${r.tlMark === null ? "--" : r.tlMark.toFixed(2) + "%"}` +
    (ok ? "" : `  ← 期望 "${want}" 灯:${wantLit ? "亮" : "灭"} 段:${wantSegs}`)
  );
}

// 色条三角位置：00:00→0%，12:00→50%，23:59→~100%
const TL_MARK = [
  ["2026-12-08T00:00:00-05:00", 0],
  ["2026-12-08T06:00:00-05:00", 25],
  ["2026-12-08T12:00:00-05:00", 50],
  ["2026-12-08T18:00:00-05:00", 75],
];
for (const [iso, wantPct] of TL_MARK) {
  const r = runAt(iso);
  const ok = r.tlMark !== null && Math.abs(r.tlMark - wantPct) < 0.2;
  if (!ok) bad++;
  console.log(
    `${ok ? "PASS" : "FAIL"}  三角位置 ${iso.slice(11, 16)}  ` +
    `期望 ${wantPct}% 实际 ${r.tlMark === null ? "--" : r.tlMark.toFixed(2) + "%"}`
  );
}

// CN 时钟的"交易中"也要点亮（北京 13:00 = 下午盘；北京 21:00 = 休市）
const CN_CASES = [
  ["CN 盘中（北京13:00）", "2026-12-07T13:00:00+08:00", true],
  ["CN 休市（北京21:00）", "2026-12-07T21:00:00+08:00", false],
];
for (const [desc, iso, wantLit] of CN_CASES) {
  const r = runAt(iso);
  const ok = r.litCn === wantLit;
  if (!ok) bad++;
  console.log(
    `${ok ? "PASS" : "FAIL"}  ${desc.padEnd(26)} CN 灯:${r.litCn ? "亮" : "灭"}` +
    (ok ? "" : `  ← 期望 ${wantLit ? "亮" : "灭"}`)
  );
}

// 悬停提示要写明"下一事件"（23/5 之后"距开盘"不再成立）
const NEXT_EV = [
  ["盘中 → 收盘",   "2026-12-07T15:00:00-05:00", "收盘 16:00"],
  ["盘前 → 盘中开盘", "2026-12-07T08:00:00-05:00", "盘中开盘 09:30"],
  ["夜盘 → 夜盘结束", "2026-12-06T22:00:00-05:00", "夜盘结束 04:00"],
  // 隔夜ATS窗口内 → 下一事件是交易所本部夜盘开市
  ["隔夜ATS → 交易所夜盘开市", "2026-12-07T20:30:00-05:00", "交易所夜盘开市 21:00"],
  // 真正休市时 → 下一事件是隔夜ATS 开市（20:00 ET）
  ["周末 → 夜盘开盘(ATS)", "2026-12-05T12:00:00-05:00", "夜盘开盘 20:00"],
];
for (const [desc, iso, want] of NEXT_EV) {
  const r = runAt(iso);
  const ok = (r.title || "").indexOf(want) >= 0;
  if (!ok) bad++;
  console.log(
    `${ok ? "PASS" : "FAIL"}  ${desc.padEnd(26)} 提示:"${r.title}"` +
    (ok ? "" : `  ← 期望包含 "${want}"`)
  );
}

// 提前收盘 / 休市倒计时的精确时长
const EXACT = [
  ["平安夜盘中到 13:00", "2026-12-24T10:00:00-05:00", "盘中 · 剩 03:00:00"],
  ["平安夜盘后到 17:00", "2026-12-24T14:00:00-05:00", "盘后 · 剩 03:00:00"],
  ["圣诞休市→周日夜盘(56h)", "2026-12-25T12:00:00-05:00", "距夜盘开盘 56:00:00"],
  ["平安夜18点→周日夜盘(74h)", "2026-12-24T18:00:00-05:00", "距夜盘开盘 74:00:00"],
  ["圣诞前夜21:30→周日夜盘(70.5h)", "2026-12-24T21:30:00-05:00", "距夜盘开盘 70:30:00"],
  ["2027感恩节次日盘后到 17:00", "2027-11-26T14:30:00-05:00", "盘后 · 剩 02:30:00"],
];
for (const [desc, iso, want] of EXACT) {
  const r = runAt(iso);
  const ok = r.text === want;
  if (!ok) bad++;
  console.log(`${ok ? "PASS" : "FAIL"}  ${desc.padEnd(24)} ${r.text.padEnd(24)}` +
    (ok ? "" : `  ← 期望 "${want}"`));
}

// 休市 / 提前收盘的悬停提示
const HOL_TITLE = [
  ["圣诞休市提示含节日名", "2026-12-25T12:27:00-05:00", "圣诞节", true],
  ["圣诞休市状态含节日名", "2026-12-25T12:27:00-05:00", "圣诞节", false],
  ["平安夜提示含提前收盘", "2026-12-24T10:00:00-05:00", "提前收盘", true],
];
for (const [desc, iso, want, isCountdown] of HOL_TITLE) {
  const r = runAt(iso);
  const tip = isCountdown ? r.title : r.stateTitle;
  const ok = (tip || "").indexOf(want) >= 0;
  if (!ok) bad++;
  console.log(`${ok ? "PASS" : "FAIL"}  ${desc.padEnd(24)} 提示:"${tip}"` +
    (ok ? "" : `  ← 期望包含 "${want}"`));
}

// CN 休市日历：元旦 / 春节 / 国庆，以及节前节后的开盘倒计时
const CN_HOL = [
  ["CN 元旦休市(2027-01-01 10:00)", "2027-01-01T10:00:00+08:00", false, "距开盘", 1, "元旦"],
  ["CN 元旦凌晨(2027-01-01 00:30)", "2027-01-01T00:30:00+08:00", false, "距开盘", 1, "元旦"],
  ["CN 春节休市(2027-02-08 10:00)", "2027-02-08T10:00:00+08:00", false, "距开盘", 1, "春节"],
  ["CN 节前最后交易日(2027-02-04 10:00)", "2027-02-04T10:00:00+08:00", true, "盘中", 5, ""],
  ["CN 国庆后首日(2026-10-08 10:00)", "2026-10-08T10:00:00+08:00", true, "盘中", 5, ""],
];
for (const [desc, iso, wantLit, wantText, wantSegs, wantTitle] of CN_HOL) {
  const r = runAt(iso);
  const ok = r.litCn === wantLit && r.cnText.indexOf(wantText) >= 0 &&
    r.cnSegs === wantSegs && (!wantTitle || (r.cnTitle || "").indexOf(wantTitle) >= 0);
  if (!ok) bad++;
  console.log(`${ok ? "PASS" : "FAIL"}  ${desc.padEnd(30)} ${r.cnText.padEnd(16)} ` +
    `状态:${(r.cnState || "--").padEnd(8)} CN 灯:${r.litCn ? "亮" : "灭"} 色条:${r.cnSegs}段` +
    (ok ? "" : `  ← 期望 "${wantText}" 灯:${wantLit ? "亮" : "灭"} 段:${wantSegs}` +
      (wantTitle ? ` 提示含 "${wantTitle}"` : "")));
}

// CN 休市倒计时跳过节假日：2027-01-01 10:00 BJ → 2027-01-04 09:30 BJ = 71:30:00
const CN_EXACT = [
  ["CN 元旦 10:00 → 01-04 09:30", "2027-01-01T10:00:00+08:00", "距开盘 71:30:00"],
  ["CN 国庆前夜 09-30 20:00 → 10-08 09:30", "2026-09-30T20:00:00+08:00", "距开盘 181:30:00"],
];
for (const [desc, iso, want] of CN_EXACT) {
  const r = runAt(iso);
  const ok = r.cnText === want;
  if (!ok) bad++;
  console.log(`${ok ? "PASS" : "FAIL"}  ${desc.padEnd(34)} ${r.cnText.padEnd(20)}` +
    (ok ? "" : `  ← 期望 "${want}"`));
}

console.log(bad === 0 ? "\n全部通过" : `\n${bad} 项不符`);
process.exit(bad === 0 ? 0 : 1);
