/* ============================================================
   开盘时间指示器：显示距离 A 股 / 美股 开盘的倒计时 + 交易状态
   （原 dashboard.html 内联，2026-11-22 抽成共享文件，
     随"综合选股"二级页一起提供）
   ============================================================ */
(function () {
function updateClocks() {
  const now = new Date();
  const bj = now.toLocaleString("zh-CN", {
    timeZone: "Asia/Shanghai",
    hour12: false,
    hour: "2-digit", minute: "2-digit", second: "2-digit",
  });
  const ny = now.toLocaleString("en-US", {
    timeZone: "America/New_York",
    hour12: false,
    hour: "2-digit", minute: "2-digit", second: "2-digit",
  });
  const bjEl = document.getElementById("bj");
  const nyEl = document.getElementById("ny");
  if (bjEl) bjEl.textContent = bj;
  if (nyEl) nyEl.textContent = ny;
}

// Intl.DateTimeFormat 构造昂贵，按时区模块级缓存（心跳每秒调用多次）
const _dtfCache = {};
function _getDtf(tz) {
  if (!_dtfCache[tz]) {
    _dtfCache[tz] = new Intl.DateTimeFormat("en-CA", {
      timeZone: tz, hour12: false,
      year: "numeric", month: "2-digit", day: "2-digit",
      hour: "2-digit", minute: "2-digit", second: "2-digit",
      weekday: "short",
    });
  }
  return _dtfCache[tz];
}

function nextOpenCountdown(now, tz, openHour, openMinute, sessions, extra) {
  extra = extra || {};
  const pre = extra.pre || [];
  const after = extra.after || [];
  const overnight = extra.overnight || [];
  const workdays = extra.workdays || [1, 2, 3, 4, 5];
  const holidays = extra.holidays || null;

  const localFmt = _getDtf(tz);
  const parts = localFmt.formatToParts(now).reduce((acc, p) => {
    if (p.type !== "literal") acc[p.type] = p.value;
    return acc;
  }, {});
  const y = parseInt(parts.year, 10);
  const mo = parseInt(parts.month, 10) - 1;
  const d = parseInt(parts.day, 10);
  const h = parseInt(parts.hour === "24" ? "0" : parts.hour, 10);
  const mi = parseInt(parts.minute, 10);
  const s = parseInt(parts.second, 10);
  const wdMap = { Sun: 0, Mon: 1, Tue: 2, Wed: 3, Thu: 4, Fri: 5, Sat: 6 };
  const wd = wdMap[parts.weekday];
  const curMin = h * 60 + mi;
  const isWorkday = workdays.includes(wd) &&
    !(holidays && Object.prototype.hasOwnProperty.call(holidays, _ymd(y, mo, d)));

  const inSess = (s) => curMin >= s[0] * 60 + s[1] && curMin < s[2] * 60 + s[3];

  if (!isWorkday) {
    return _calcNextOpen(now, tz, parts, wdMap, workdays, y, mo, d, curMin, s, openHour, openMinute, holidays);
  }

  // 盘前(早于当日首个 session 起点):统一显示"距开盘 N 分钟",
  // 不再 fall through 到 _calcNextOpen(否则会算下个工作日,显示 24h+)
  if (sessions.length > 0) {
    const sortedSess = [...sessions].sort((a, b) => (a[0] * 60 + a[1]) - (b[0] * 60 + b[1]));
    const firstStart = sortedSess[0][0] * 60 + sortedSess[0][1];
    if (curMin < firstStart) {
      // 用 nextOpenCountdown 自己的 firstStart 算今天开盘 ms
      const nextUtc = _composeNextUtc(parts, wdMap, workdays, now, firstStart, openHour, openMinute, tz, holidays);
      if (nextUtc === null) {
        return _calcNextOpen(now, tz, parts, wdMap, workdays, y, mo, d, curMin, s, openHour, openMinute, holidays);
      }
      const remainMs = nextUtc - now.getTime();
      return { state: "closed", text: `距开盘 ${fmtDuration(remainMs)}` };
    }
  }

  if (overnight.length > 0) {
    const o1 = overnight[0];
    if (curMin >= o1[0] * 60 + o1[1] && curMin < o1[2] * 60 + o1[3]) {
      const remain = (o1[2] * 60 + o1[3] - curMin) * 60 - s;
      return { state: "overnight", text: `夜盘 · 剩 ${fmtDuration(remain * 1000)}` };
    }
    if (overnight.length > 1) {
      const o2 = overnight[1];
      if (curMin >= o2[0] * 60 + o2[1] && curMin < o2[2] * 60 + o2[3]) {
        const remain = (o2[2] * 60 + o2[3] - curMin) * 60 - s;
        return { state: "overnight", text: `夜盘 · 剩 ${fmtDuration(remain * 1000)}` };
      }
    }
  }

  if (pre.length > 0 && pre.some(inSess)) {
    const sess = pre.find(inSess);
    const remain = (sess[2] * 60 + sess[3] - curMin) * 60 - s;
    return { state: "pre", text: `盘前 · 剩 ${fmtDuration(remain * 1000)}` };
  }

  for (const sess of sessions) {
    if (inSess(sess)) {
      const remain = (sess[2] * 60 + sess[3] - curMin) * 60 - s;
      return { state: "open", text: `盘中 · 剩 ${fmtDuration(remain * 1000)}` };
    }
  }

  if (after.length > 0 && after.some(inSess)) {
    const sess = after.find(inSess);
    const remain = (sess[2] * 60 + sess[3] - curMin) * 60 - s;
    return { state: "after", text: `盘后 · 剩 ${fmtDuration(remain * 1000)}` };
  }

  const sortedSessions = [...sessions].sort((a, b) => (a[0] * 60 + a[1]) - (b[0] * 60 + b[1]));
  for (let i = 0; i < sortedSessions.length - 1; i++) {
    const endEnd = sortedSessions[i][2] * 60 + sortedSessions[i][3];
    const nextStart = sortedSessions[i + 1][0] * 60 + sortedSessions[i + 1][1];
    if (curMin >= endEnd && curMin < nextStart) {
      const remain = (nextStart - curMin) * 60 - s;
      return { state: "between", text: `午休 · 距开盘 ${fmtDuration(remain * 1000)}` };
    }
  }

  return _calcNextOpen(now, tz, parts, wdMap, workdays, y, mo, d, curMin, s, openHour, openMinute, holidays);
}

function _composeNextUtc(parts, wdMap, workdays, now, targetStartMin, openHour, openMinute, tz, holidays) {
  // 构造"目标工作日"的"年-月-日 在 tz 下的 09:30:00"对应的 UTC 毫秒。
  // 关键:不把 gSec 加进去,否则 nextUtc 会随 now 的秒数同步偏移,导致 remain 永远不变。
  const targetFmt = _getDtf(tz);
  const localParts = (date) => targetFmt.formatToParts(date).reduce((acc, p) => {
    if (p.type !== "literal") acc[p.type] = p.value;
    return acc;
  }, {});

  // 从 n=0（今天）开始：盘前场景需要"今天 09:30"；nextUtc > now 的判断会排除过去时刻
  for (let n = 0; n <= 30; n++) {
    const guess = new Date(now.getTime() + n * 24 * 3600 * 1000);
    const gp = localParts(guess);
    if (!workdays.includes(wdMap[gp.weekday])) continue;
    if (holidays && Object.prototype.hasOwnProperty.call(
        holidays, _ymd(parseInt(gp.year, 10), parseInt(gp.month, 10) - 1, parseInt(gp.day, 10)))) continue;
    // 构造 guess 在 tz 下的"年-月-日"对应的 00:00:00 UTC 时刻
    const localDayStartUtc = Date.UTC(
      parseInt(gp.year), parseInt(gp.month) - 1, parseInt(gp.day),
      0, 0, 0
    );
    // 推算 tz 偏移:guess 在 tz 下显示为某天某时某分某秒,反推 tz 偏移
    const tzOffset = guess.getTime() - Date.UTC(
      parseInt(gp.year), parseInt(gp.month) - 1, parseInt(gp.day),
      parseInt(gp.hour === "24" ? "0" : gp.hour, 10),
      parseInt(gp.minute, 10),
      parseInt(gp.second, 10)
    );
    // tz 下"目标日 targetStartMin:00"对应的 UTC 时刻
    const targetH = Math.floor(targetStartMin / 60);
    const targetM = targetStartMin % 60;
    const nextUtc = localDayStartUtc + tzOffset + targetH * 3600 * 1000 + targetM * 60 * 1000;
    if (nextUtc > now.getTime()) {
      return nextUtc;
    }
  }
  return null;
}

function _calcNextOpen(now, tz, parts, wdMap, workdays, y, mo, d, curMin, s, openHour, openMinute, holidays) {
  // 默认找下个工作日 09:30 开市（跳过周末与休市日）
  const nextUtc = _composeNextUtc(parts, wdMap, workdays, now, openHour * 60 + openMinute, openHour, openMinute, tz, holidays);
  if (nextUtc === null) {
    return { state: "closed", text: "已收盘" };
  }
  const remain = nextUtc - now.getTime();
  return { state: "closed", text: `距开盘 ${fmtDuration(remain)}` };
}

function fmtDuration(ms) {
  if (ms <= 0) return "00:00:00";
  const total = Math.floor(ms / 1000);
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  return [h, m, s].map(v => String(v).padStart(2, "0")).join(":");
}

const STATE_LABEL = {
  closed:    { cn: "CN 休市", us: "US 休市", open: false },
  pre:       { cn: "CN 盘前", us: "US 盘前", open: false },
  open:      { cn: "CN 交易中", us: "US 交易中", open: true },
  after:     { cn: "CN 盘后", us: "US 盘后", open: false },
  overnight: { cn: "CN 已收盘", us: "US 夜盘", open: false },
  // 23/5 制度下的夜盘是**正式交易时段**（与旧制度的盘后 ATS 区分）
  night:     { cn: "CN 已收盘", us: "US 夜盘", open: true },
  between:   { cn: "CN 午休", us: "US 午休", open: false },
};

// ============================================================
// 中美股市休市日历（2026 / 2027；只列工作日 —— 周末本来就不交易）
//   · A 股：上交所/深交所/北交所休市安排（2026-12-22 / 2026-12-23 公告）
//   · 美股：NYSE/Nasdaq 节假日 + 提前收盘日（13:00 ET；NYSE 官方日历
//     2026-12-24 平安夜、2026-11-27 感恩节次日、2027-11-26 感恩节次日）
// 日历跨年后需要补下一年（匹配不到就当普通工作日）。
// ============================================================
const CN_HOLIDAYS = {
  // 2026
  "2026-01-01": "元旦", "2026-01-02": "元旦",
  "2026-02-16": "春节", "2026-02-17": "春节", "2026-02-18": "春节",
  "2026-02-19": "春节", "2026-02-20": "春节", "2026-02-23": "春节",
  "2026-04-06": "清明节",
  "2026-05-01": "劳动节", "2026-05-04": "劳动节", "2026-05-05": "劳动节",
  "2026-06-19": "端午节",
  "2026-09-25": "中秋节",
  "2026-10-01": "国庆节", "2026-10-02": "国庆节", "2026-10-05": "国庆节",
  "2026-10-06": "国庆节", "2026-10-07": "国庆节",
  // 2027
  "2027-01-01": "元旦",
  "2027-02-05": "春节", "2027-02-08": "春节", "2027-02-09": "春节",
  "2027-02-10": "春节", "2027-02-11": "春节", "2027-02-12": "春节",
  "2027-04-05": "清明节",
  "2027-05-03": "劳动节", "2027-05-04": "劳动节", "2027-05-05": "劳动节",
  "2027-06-09": "端午节",
  "2027-09-15": "中秋节",
  "2027-10-01": "国庆节", "2027-10-04": "国庆节", "2027-10-05": "国庆节",
  "2027-10-06": "国庆节", "2027-10-07": "国庆节",
};

const US_HOLIDAYS = {
  // 2026
  "2026-01-01": "元旦", "2026-01-19": "马丁·路德·金日", "2026-02-16": "总统日",
  "2026-04-03": "耶稣受难日", "2026-06-19": "六月节", "2026-05-25": "阵亡将士纪念日",
  "2026-07-03": "独立日（补休）", "2026-09-07": "劳动节",
  "2026-11-26": "感恩节", "2026-12-25": "圣诞节",
  // 2027
  "2027-01-01": "元旦", "2027-01-18": "马丁·路德·金日", "2027-02-15": "总统日",
  "2027-03-26": "耶稣受难日", "2027-05-31": "阵亡将士纪念日",
  "2027-06-18": "六月节（补休）", "2027-07-05": "独立日（补休）",
  "2027-09-06": "劳动节", "2027-11-25": "感恩节",
  "2027-12-24": "圣诞节（补休）", "2027-12-31": "元旦（2028 补休）",
};

// 美股提前收盘日（13:00 ET 收盘；盘后到 17:00 ET）
const US_EARLY_CLOSE = {
  "2026-11-27": "感恩节次日",
  "2026-12-24": "平安夜",
  "2027-11-26": "感恩节次日",
};

const CN_CFG = {
  tz: "Asia/Shanghai", openHour: 9, openMinute: 30,
  sessions: [[9, 30, 11, 30], [13, 0, 15, 0]],
  pre: [], after: [], overnight: [],
  workdays: [1, 2, 3, 4, 5],
  holidays: CN_HOLIDAYS,
};

// ---- 美股旧时段（23/5 之前）----
const US_CFG = {
  tz: "America/New_York", openHour: 9, openMinute: 30,
  sessions: [[9, 30, 16, 0]],
  pre:       [[4, 0, 9, 30]],
  after:     [[16, 0, 20, 0]],
  overnight: [[20, 0, 24, 0], [0, 0, 4, 0]],
  workdays: [1, 2, 3, 4, 5],
  holidays: US_HOLIDAYS,
};

// ============================================================
// 美股 23/5 交易时段（2026-12-06 周日 21:00 ET 起，Nasdaq/NYSE Arca）
//
//   夜盘（新增） 21:00 → 次日 04:00
//   盘前        04:00 → 09:30
//   盘中        09:30 → 16:00
//   盘后        16:00 → 20:00
//   每日休市    20:00 → 21:00（清算/维护窗口）
//   一个交易日 = 周日 21:00 → 周五 20:00（周六周日白天不开盘）
//
// 切换时点：**本周五（12-04）交易日结束后** = 美东 12-04 20:00
//            = UTC 2026-12-05 01:00（EST = UTC-5）
// ============================================================
const US_235_SWITCH_MS = Date.UTC(2026, 11, 5, 1, 0);

function _weekdayOf(y, mo, d) {
  return new Date(Date.UTC(y, mo, d)).getUTCDay();   // 0=周日
}

function _addDays(y, mo, d, n) {
  const t = new Date(Date.UTC(y, mo, d));
  t.setUTCDate(t.getUTCDate() + n);
  return [t.getUTCFullYear(), t.getUTCMonth(), t.getUTCDate()];
}

// "YYYY-MM-DD"（月份 0 基，与 Date.UTC 一致）
function _ymd(y, mo, d) {
  return y + "-" + String(mo + 1).padStart(2, "0") + "-" + String(d).padStart(2, "0");
}

// 美股交易日 = 周一~周五 且 不在 NYSE 休市日历里
function _usIsTradingDay(y, mo, d) {
  const w = _weekdayOf(y, mo, d);
  if (w < 1 || w > 5) return false;
  return !Object.prototype.hasOwnProperty.call(US_HOLIDAYS, _ymd(y, mo, d));
}

// 该时刻在目标时区的 UTC 偏移（ms）
function _tzOffsetMs(date, tz) {
  const p = _getDtf(tz).formatToParts(date).reduce((a, x) => {
    if (x.type !== "literal") a[x.type] = x.value;
    return a;
  }, {});
  const asUTC = Date.UTC(+p.year, +p.month - 1, +p.day,
    p.hour === "24" ? 0 : +p.hour, +p.minute, +p.second);
  return date.getTime() - asUTC;
}

// 美东"某年某月某日 某时:某分" → UTC 毫秒
function _etWallToUtc(y, mo, d, hour, minute) {
  const wall = Date.UTC(y, mo, d, hour, minute);
  // _tzOffsetMs 返回"本地时间比 UTC 快多少"（纽约冬令时 = +5h），
  // 所以 UTC 时刻 = 本地墙钟 + 偏移（符号别搞反，否则差 5~6 小时）
  const off = _tzOffsetMs(new Date(wall), "America/New_York");
  return wall + off;
}

// 下一个夜盘开始时刻（夜盘属于**下一个交易日**，起点在交易日前一天 20:00）
//
// ⚠️ 为什么是 20:00 而不是交易所的 21:00（2026-12-06 用户指出）：
//   交易所（Nasdaq/NYSE Arca/24X）在 **20:00-21:00 ET 每日暂停**（清算/维护/公司行为），
//   夜盘 21:00 才开始。但 **ATS（Blue Ocean）20:00 ET 就开市**，而且
//   **NSCC 的 24×5 清算也是周日晚 20:00 ET 起** —— 所以"能不能下单"从 20:00 就成立。
//   指示器按**可交易口径**：20:00 起算夜盘，色条上 20:00-21:00 单独标成"隔夜ATS"。
function _usNextNightStart(nowMs, y, mo, d) {
  for (let n = 0; n <= 20; n++) {          // 跨长假（如圣诞/感恩节）也够用
    const [yy, mm, dd] = _addDays(y, mo, d, n);
    if (_usIsTradingDay(yy, mm, dd)) {      // 周一~周五且非交易所休市日
      const [py, pm, pd] = _addDays(yy, mm, dd, -1);
      const t = _etWallToUtc(py, pm, pd, 20, 0);
      if (t > nowMs) return t;
    }
  }
  return null;
}

// 23/5 制度下的美股状态
//
// 23/5 之后"距开盘"这个说法就不成立了 —— 市场一天开 23 小时，
// 开盘不再是唯一入口。有意义的是**下一个时段节点**，所以：
//   · 在某一时段里  → "盘中 · 剩 01:00:00"（到该时段结束）+ 悬停显示下一事件
//   · 休市窗口/周末 → "距夜盘开盘 43:00:00"（明确指出下一个交易时段从哪开始）
function _us235Status(now) {
  const TZ = "America/New_York";
  const p = _getDtf(TZ).formatToParts(now).reduce((a, x) => {
    if (x.type !== "literal") a[x.type] = x.value;
    return a;
  }, {});
  const y = +p.year, mo = +p.month - 1, d = +p.day;
  const h = p.hour === "24" ? 0 : +p.hour;
  const mi = +p.minute;
  const curMin = h * 60 + mi;
  const wd = _weekdayOf(y, mo, d);
  const dateKey = _ymd(y, mo, d);
  const isHoliday = Object.prototype.hasOwnProperty.call(US_HOLIDAYS, dateKey);
  // 交易日 = 周一~周五 且 不是 NYSE 休市日（2026/2027 节假日日历）
  const isTradingDay = wd >= 1 && wd <= 5 && !isHoliday;
  // 提前收盘日（感恩节次日 / 平安夜）：13:00 ET 收盘、盘后到 17:00 ET
  const earlyName = US_EARLY_CLOSE[dateKey] || "";
  const earlyClose = !!earlyName;
  const closeMin = earlyClose ? 780 : 960;        // 13:00 / 16:00 ET
  const afterEndMin = earlyClose ? 1020 : 1200;   // 17:00 / 20:00 ET
  const nowMs = now.getTime();
  const hhmm = (m) => String(Math.floor(m / 60)).padStart(2, "0") + ":" + String(m % 60).padStart(2, "0");

  // 下一个事件的名字（悬停提示用）
  const EV = {
    nightEnd: "夜盘结束 04:00 ET",
    dayOpen: "盘中开盘 09:30 ET",
    dayClose: "收盘 16:00 ET",
    afterEnd: "盘后结束 20:00 ET",
    // 休市时 → 下一个可交易时刻（隔夜 ATS 20:00 ET 开）
    nightOpen: "夜盘开盘 20:00 ET（隔夜ATS）",
    // ATS 窗口内 → 交易所本部的夜盘开市
    exchOpen: "交易所夜盘开市 21:00 ET",
  };

  const closed = () => {
    const t = _usNextNightStart(nowMs, y, mo, d);
    if (t === null) return { state: "closed", text: "已收盘" };
    return { state: "closed", text: `距夜盘开盘 ${fmtDuration(t - nowMs)}`,
             next: EV.nightOpen };
  };

  // 00:00-04:00：属于"今天"这个交易日的夜盘（今天必须是交易日）
  if (curMin < 240) {
    if (!isTradingDay) return closed();
    return { state: "night",
      text: `夜盘 · 剩 ${fmtDuration(_etWallToUtc(y, mo, d, 4, 0) - nowMs)}`,
      next: EV.nightEnd };
  }
  // 04:00-09:30 盘前
  if (curMin < 570) {
    if (!isTradingDay) return closed();
    return { state: "pre",
      text: `盘前 · 剩 ${fmtDuration(_etWallToUtc(y, mo, d, 9, 30) - nowMs)}`,
      next: EV.dayOpen };
  }
  // 盘中：正常日 09:30-16:00；提前收盘日 09:30-13:00
  if (curMin < closeMin) {
    if (!isTradingDay) return closed();
    const ch = Math.floor(closeMin / 60), cm = closeMin % 60;
    return { state: "open",
      text: `盘中 · 剩 ${fmtDuration(_etWallToUtc(y, mo, d, ch, cm) - nowMs)}`,
      next: earlyClose ? `提前收盘 ${hhmm(closeMin)} ET` : EV.dayClose };
  }
  // 盘后：正常日 16:00-20:00；提前收盘日 13:00-17:00
  if (curMin < afterEndMin) {
    if (!isTradingDay) return closed();
    const ah = Math.floor(afterEndMin / 60), am = afterEndMin % 60;
    return { state: "after",
      text: `盘后 · 剩 ${fmtDuration(_etWallToUtc(y, mo, d, ah, am) - nowMs)}`,
      next: earlyClose ? `盘后结束 ${hhmm(afterEndMin)} ET` : EV.afterEnd };
  }
  // 提前收盘日的 17:00-20:00：盘后结束、夜盘未开（正常日盘后到 20:00 不会走到这里）
  if (curMin < 1200) return closed();

  // 20:00-21:00：交易所的"每日暂停"窗口，但**隔夜 ATS(Blue Ocean) + NSCC 清算
  // 已经开了**，券商能接单 —— 按可交易口径，这一段算夜盘（灯亮）。
  // 只有在"下一个交易日"是真正交易日时才开：周五/周六、节假日前夜都没有夜盘。
  if (curMin < 1260) {
    const [ny2, nm2, nd2] = _addDays(y, mo, d, 1);
    if (_usIsTradingDay(ny2, nm2, nd2)) {
      return { state: "night",
        text: `夜盘 · 剩 ${fmtDuration(_etWallToUtc(ny2, nm2, nd2, 4, 0) - nowMs)}`,
        next: EV.exchOpen };
    }
    const t = _usNextNightStart(nowMs, y, mo, d);
    if (t === null) return { state: "closed", text: "已收盘" };
    return { state: "closed", text: `距夜盘开盘 ${fmtDuration(t - nowMs)}`,
             next: EV.nightOpen };
  }
  // 21:00-24:00：夜盘，属于**明天**这个交易日（明天必须是交易日）
  const [ny2, nm2, nd2] = _addDays(y, mo, d, 1);
  if (_usIsTradingDay(ny2, nm2, nd2)) {
    return { state: "night",
      text: `夜盘 · 剩 ${fmtDuration(_etWallToUtc(ny2, nm2, nd2, 4, 0) - nowMs)}`,
      next: EV.nightEnd };
  }
  return closed();
}

// 统一的取状态入口：按切换时点选新旧制度
function usStatus(now) {
  if (now.getTime() >= US_235_SWITCH_MS) return _us235Status(now);
  return nextOpenCountdown(now, US_CFG.tz, US_CFG.openHour, US_CFG.openMinute,
    US_CFG.sessions, US_CFG);
}

// ============================================================
// 时段色条（挂在时钟下方）
//   一条 24 小时轴，按时段切成不同颜色的段；小三角指出"现在"的位置。
//   跨午夜的段（夜盘 21:00→04:00）拆成两段：00:00-04:00 与 21:00-24:00。
// ============================================================
const TL_KINDS = {
  night:  { c: "rgba(64,201,196,.42)",  s: "#40c9c4", t: "夜盘" },
  // 隔夜ATS：20:00-21:00 交易所暂停，但 ATS + 清算已开、券商能接单。
  // 用夜盘同一个色相但更淡 —— 视觉上是"夜盘的一段"，语义上也确实是。
  ats:    { c: "rgba(64,201,196,.24)",  s: "#40c9c4", t: "隔夜ATS（交易所未开）" },
  pre:    { c: "rgba(124,140,248,.42)", s: "#7c8cf8", t: "盘前" },
  open:   { c: "rgba(246,70,93,.5)",    s: "#f6465d", t: "盘中" },
  after:  { c: "rgba(255,159,67,.4)",   s: "#ff9f43", t: "盘后" },
  lunch:  { c: "rgba(139,148,167,.22)", s: "#8b94a7", t: "午休" },
  closed: { c: "rgba(255,255,255,.055)",s: "#5b6373", t: "休市" },
};

// 分段（分钟，24 小时轴；跨午夜已切分好）
const CN_TL = [
  { s: 0,    e: 570,  kind: "closed" },   // 00:00-09:30
  { s: 570,  e: 690,  kind: "open"   },   // 09:30-11:30
  { s: 690,  e: 780,  kind: "lunch"  },   // 11:30-13:00
  { s: 780,  e: 900,  kind: "open"   },   // 13:00-15:00
  { s: 900,  e: 1440, kind: "closed" },   // 15:00-24:00
];

// 美股旧制度：夜盘 20:00→04:00（ATS）
const US_TL_OLD = [
  { s: 0,    e: 240,  kind: "night"  },
  { s: 240,  e: 570,  kind: "pre"    },
  { s: 570,  e: 960,  kind: "open"   },
  { s: 960,  e: 1200, kind: "after"  },
  { s: 1200, e: 1440, kind: "night"  },
];

// 美股 23/5（可交易口径）：
//   交易所夜盘 21:00→04:00；20:00-21:00 交易所暂停，但隔夜 ATS + 清算已开、
//   券商能接单，所以单独标成 "ats"（同一色相、更淡），算作夜盘。
const US_TL_NEW = [
  { s: 0,    e: 240,  kind: "night"  },
  { s: 240,  e: 570,  kind: "pre"    },
  { s: 570,  e: 960,  kind: "open"   },
  { s: 960,  e: 1200, kind: "after"  },
  { s: 1200, e: 1260, kind: "ats"    },
  { s: 1260, e: 1440, kind: "night"  },
];

// 美股提前收盘日：13:00 收盘、盘后到 17:00，之后休市（这些日子都在周五或节假日前夜）
const US_TL_EARLY = [
  { s: 0,    e: 240,  kind: "night"  },
  { s: 240,  e: 570,  kind: "pre"    },
  { s: 570,  e: 780,  kind: "open"   },
  { s: 780,  e: 1020, kind: "after"  },
  { s: 1020, e: 1440, kind: "closed" },
];

// 休市日（中美节假日）：整条色条都是灰色「休市」
const TL_HOLIDAY = [{ s: 0, e: 1440, kind: "closed" }];

function _fmtHM(min) {
  const h = Math.floor(min / 60) % 24;
  const m = min % 60;
  return String(h).padStart(2, "0") + ":" + String(m).padStart(2, "0");
}

function _localMinutes(tz, now) {
  const p = _getDtf(tz).formatToParts(now).reduce((a, x) => {
    if (x.type !== "literal") a[x.type] = x.value;
    return a;
  }, {});
  const h = p.hour === "24" ? 0 : parseInt(p.hour, 10);
  return h * 60 + parseInt(p.minute, 10);
}

function _kindAt(segs, curMin) {
  for (const sg of segs) {
    if (curMin >= sg.s && curMin < sg.e) return sg.kind;
  }
  return "closed";
}

function buildTimeline(el, segs) {
  if (!el) return;
  el.innerHTML = "";
  segs.forEach(function (sg) {
    const d = document.createElement("span");
    d.className = "tl-seg";
    d.style.left = (sg.s / 1440 * 100) + "%";
    d.style.width = ((sg.e - sg.s) / 1440 * 100) + "%";
    const k = TL_KINDS[sg.kind] || TL_KINDS.closed;
    d.style.background = k.c;
    d.title = k.t + " " + _fmtHM(sg.s) + "-" + _fmtHM(sg.e);
    el.appendChild(d);
  });
  const mk = document.createElement("span");
  mk.className = "tl-mark";
  el.appendChild(mk);
  el._segs = segs;
}

function updateTimeline(el, segs, curMin, closed) {
  if (!el) return;
  if (el._segs !== segs) buildTimeline(el, segs);
  const mk = el.querySelector(".tl-mark");
  if (!mk) return;
  mk.style.left = (curMin / 1440 * 100) + "%";
  const kind = _kindAt(segs, curMin);
  const k = TL_KINDS[kind] || TL_KINDS.closed;
  // 休市时三角用灰色 —— 周末时三角会落在"夜盘"色段上，
  // 用时段色容易被误读成"正在交易"
  mk.style.borderTopColor = closed ? TL_KINDS.closed.s : k.s;
  mk.title = "现在：" + (closed ? "休市" : k.t) + " " + _fmtHM(curMin);
}

// 一次算出 CN/US 的时段状态，供三个 update 函数共用。
// 原来 updateTimelines / updateOpenCountdown / updateTradingStates 各自
// new Date() + 各自调 nextOpenCountdown()/usStatus()，同一秒里把同一份
// 日期计算跑了 3 遍（每次内部还有多次 Intl.formatToParts）。
// 某时刻在目标时区的本地日期 "YYYY-MM-DD"（查休市日历用）
function _dateKeyInTz(tz, now) {
  const p = _getDtf(tz).formatToParts(now).reduce((a, x) => {
    if (x.type !== "literal") a[x.type] = x.value;
    return a;
  }, {});
  return _ymd(parseInt(p.year, 10), parseInt(p.month, 10) - 1, parseInt(p.day, 10));
}

function _status(now) {
  const cn = nextOpenCountdown(now, CN_CFG.tz, CN_CFG.openHour, CN_CFG.openMinute,
    CN_CFG.sessions, CN_CFG);
  const us = usStatus(now);
  const cnKey = _dateKeyInTz(CN_CFG.tz, now);
  const usKey = _dateKeyInTz(US_CFG.tz, now);
  cn.holiday = CN_HOLIDAYS[cnKey] || "";
  us.holiday = US_HOLIDAYS[usKey] || "";
  us.earlyClose = US_EARLY_CLOSE[usKey] || "";
  return { now: now, cn: cn, us: us };
}

function updateTimelines(st) {
  st = st || _status(new Date());
  const now = st.now;
  const cnSegs = st.cn.holiday ? TL_HOLIDAY : CN_TL;
  updateTimeline(document.getElementById("cn-tl"), cnSegs,
    _localMinutes(CN_CFG.tz, now), st.cn.state === "closed");
  let usSegs;
  if (st.us.holiday) usSegs = TL_HOLIDAY;
  else if (now.getTime() < US_235_SWITCH_MS) usSegs = US_TL_OLD;
  else if (st.us.earlyClose) usSegs = US_TL_EARLY;
  else usSegs = US_TL_NEW;
  updateTimeline(document.getElementById("us-tl"), usSegs,
    _localMinutes(US_CFG.tz, now), st.us.state === "closed");
}

// 往上找真正的时钟组（.clock-group）。
// ⚠️ 不能直接用 element.parentElement —— 2026-12-03 加时段色条时给时钟内容
//    包了一层 .clock-row，父元素变成了 .clock-row，
//    "is-open" 加错地方 → 状态圆点不变色、倒计时不高亮。
function _clockGroupOf(el) {
  let n = el;
  while (n && n !== document.body) {
    if (n.classList && n.classList.contains("clock-group")) return n;
    n = n.parentElement;
  }
  return null;
}

function updateOpenCountdown(st) {
  st = st || _status(new Date());
  const cn = st.cn, us = st.us;

  const cnEl = document.getElementById("cn-open");
  const usEl = document.getElementById("us-open");
  if (cnEl) {
    cnEl.textContent = cn.text;
    let ct = cn.next ? `下一事件：${cn.next}` : "";
    if (cn.holiday) ct = `休市：${cn.holiday}（A 股全天休市）` + (ct ? " · " + ct : "");
    cnEl.title = ct;
    _clockGroupOf(cnEl)?.classList.toggle("is-open", STATE_LABEL[cn.state]?.open ?? false);
  }
  if (usEl) {
    usEl.textContent = us.text;
    // 23/5 之后"距开盘"不再成立，悬停告诉用户下一个具体节点；
    // 休市日 / 提前收盘日把原因也写进提示
    let ut = us.next ? `下一事件：${us.next}` : "";
    if (us.holiday) ut = `休市：${us.holiday}（美股全天休市）` + (ut ? " · " + ut : "");
    else if (us.earlyClose) ut = `美股提前收盘：${us.earlyClose}（13:00 ET 收盘）` + (ut ? " · " + ut : "");
    usEl.title = ut;
    _clockGroupOf(usEl)?.classList.toggle("is-open", STATE_LABEL[us.state]?.open ?? false);
  }
}

function updateTradingStates(st) {
  st = st || _status(new Date());
  const cn = st.cn, us = st.us;

  const apply = (id, info) => {
    const wrap = document.getElementById(id);
    if (!wrap) return;
    const textEl = wrap.querySelector(".state-text");
    if (textEl) textEl.textContent = ` ${info.label}`;
    if (info.holiday) wrap.title = `休市：${info.holiday}（全天休市）`;
    else if (info.earlyClose) wrap.title = `提前收盘：${info.earlyClose}（13:00 ET 收盘）`;
    else wrap.title = "";
    _clockGroupOf(wrap)?.classList.toggle("is-open", STATE_LABEL[info.state]?.open ?? false);
  };

  apply("cn-state", { state: cn.state, label: STATE_LABEL[cn.state]?.cn || "CN 休市",
                      holiday: cn.holiday });
  apply("us-state", { state: us.state, label: STATE_LABEL[us.state]?.us || "US 休市",
                      holiday: us.holiday, earlyClose: us.earlyClose });
}

  // ---- 自启动 ----
  updateClocks();
  const st0 = _status(new Date());
  updateOpenCountdown(st0);
  updateTradingStates(st0);
  updateTimelines(st0);
  setInterval(function () {
    const st = _status(new Date());
    updateClocks();
    updateOpenCountdown(st);
    updateTradingStates(st);
    updateTimelines(st);
  }, 1000);
})();
