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
  const isWorkday = workdays.includes(wd);

  const inSess = (s) => curMin >= s[0] * 60 + s[1] && curMin < s[2] * 60 + s[3];

  if (!isWorkday) {
    return _calcNextOpen(now, tz, parts, wdMap, workdays, y, mo, d, curMin, s, openHour, openMinute);
  }

  // 盘前(早于当日首个 session 起点):统一显示"距开盘 N 分钟",
  // 不再 fall through 到 _calcNextOpen(否则会算下个工作日,显示 24h+)
  if (sessions.length > 0) {
    const sortedSess = [...sessions].sort((a, b) => (a[0] * 60 + a[1]) - (b[0] * 60 + b[1]));
    const firstStart = sortedSess[0][0] * 60 + sortedSess[0][1];
    if (curMin < firstStart) {
      // 用 nextOpenCountdown 自己的 firstStart 算今天开盘 ms
      const nextUtc = _composeNextUtc(parts, wdMap, workdays, now, firstStart, openHour, openMinute, tz);
      if (nextUtc === null) {
        return _calcNextOpen(now, tz, parts, wdMap, workdays, y, mo, d, curMin, s, openHour, openMinute);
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

  return _calcNextOpen(now, tz, parts, wdMap, workdays, y, mo, d, curMin, s, openHour, openMinute);
}

function _composeNextUtc(parts, wdMap, workdays, now, targetStartMin, openHour, openMinute, tz) {
  // 构造"目标工作日"的"年-月-日 在 tz 下的 09:30:00"对应的 UTC 毫秒。
  // 关键:不把 gSec 加进去,否则 nextUtc 会随 now 的秒数同步偏移,导致 remain 永远不变。
  const targetFmt = _getDtf(tz);
  const localParts = (date) => targetFmt.formatToParts(date).reduce((acc, p) => {
    if (p.type !== "literal") acc[p.type] = p.value;
    return acc;
  }, {});

  // 从 n=0（今天）开始：盘前场景需要"今天 09:30"；nextUtc > now 的判断会排除过去时刻
  for (let n = 0; n <= 8; n++) {
    const guess = new Date(now.getTime() + n * 24 * 3600 * 1000);
    const gp = localParts(guess);
    if (!workdays.includes(wdMap[gp.weekday])) continue;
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

function _calcNextOpen(now, tz, parts, wdMap, workdays, y, mo, d, curMin, s, openHour, openMinute) {
  // 默认找下个工作日 09:30 开市
  const nextUtc = _composeNextUtc(parts, wdMap, workdays, now, openHour * 60 + openMinute, openHour, openMinute, tz);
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

const CN_CFG = {
  tz: "Asia/Shanghai", openHour: 9, openMinute: 30,
  sessions: [[9, 30, 11, 30], [13, 0, 15, 0]],
  pre: [], after: [], overnight: [],
  workdays: [1, 2, 3, 4, 5],
};

// ---- 美股旧时段（23/5 之前）----
const US_CFG = {
  tz: "America/New_York", openHour: 9, openMinute: 30,
  sessions: [[9, 30, 16, 0]],
  pre:       [[4, 0, 9, 30]],
  after:     [[16, 0, 20, 0]],
  overnight: [[20, 0, 24, 0], [0, 0, 4, 0]],
  workdays: [1, 2, 3, 4, 5],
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

// 下一个夜盘开始时刻（夜盘属于**下一个交易日**，起点在交易日前一天 21:00）
function _usNextNightStart(nowMs, y, mo, d) {
  for (let n = 0; n <= 8; n++) {
    const [yy, mm, dd] = _addDays(y, mo, d, n);
    const w = _weekdayOf(yy, mm, dd);
    if (w >= 1 && w <= 5) {                 // 周一~周五才是交易日
      const [py, pm, pd] = _addDays(yy, mm, dd, -1);
      const t = _etWallToUtc(py, pm, pd, 21, 0);
      if (t > nowMs) return t;
    }
  }
  return null;
}

// 23/5 制度下的美股状态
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
  const isWeekday = wd >= 1 && wd <= 5;     // 周一~周五
  const nowMs = now.getTime();

  const closed = () => {
    const t = _usNextNightStart(nowMs, y, mo, d);
    if (t === null) return { state: "closed", text: "已收盘" };
    return { state: "closed", text: `距开盘 ${fmtDuration(t - nowMs)}` };
  };

  // 00:00-04:00：属于"今天"这个交易日的夜盘（今天必须是工作日）
  if (curMin < 240) {
    if (!isWeekday) return closed();
    return { state: "night",
      text: `夜盘 · 剩 ${fmtDuration(_etWallToUtc(y, mo, d, 4, 0) - nowMs)}` };
  }
  // 04:00-09:30 盘前
  if (curMin < 570) {
    if (!isWeekday) return closed();
    return { state: "pre",
      text: `盘前 · 剩 ${fmtDuration(_etWallToUtc(y, mo, d, 9, 30) - nowMs)}` };
  }
  // 09:30-16:00 盘中
  if (curMin < 960) {
    if (!isWeekday) return closed();
    return { state: "open",
      text: `盘中 · 剩 ${fmtDuration(_etWallToUtc(y, mo, d, 16, 0) - nowMs)}` };
  }
  // 16:00-20:00 盘后
  if (curMin < 1200) {
    if (!isWeekday) return closed();
    return { state: "after",
      text: `盘后 · 剩 ${fmtDuration(_etWallToUtc(y, mo, d, 20, 0) - nowMs)}` };
  }
  // 20:00-21:00 每日休市窗口 → 今晚 21:00 开夜盘
  if (curMin < 1260) {
    const t = _usNextNightStart(nowMs, y, mo, d);
    if (t === null) return { state: "closed", text: "已收盘" };
    return { state: "closed", text: `距夜盘开盘 ${fmtDuration(t - nowMs)}` };
  }
  // 21:00-24:00：夜盘，属于**明天**这个交易日（明天必须是工作日）
  const [ny2, nm2, nd2] = _addDays(y, mo, d, 1);
  const nwd = _weekdayOf(ny2, nm2, nd2);
  if (nwd >= 1 && nwd <= 5) {
    return { state: "night",
      text: `夜盘 · 剩 ${fmtDuration(_etWallToUtc(ny2, nm2, nd2, 4, 0) - nowMs)}` };
  }
  return closed();
}

// 统一的取状态入口：按切换时点选新旧制度
function usStatus(now) {
  if (now.getTime() >= US_235_SWITCH_MS) return _us235Status(now);
  return nextOpenCountdown(now, US_CFG.tz, US_CFG.openHour, US_CFG.openMinute,
    US_CFG.sessions, US_CFG);
}

function updateOpenCountdown() {
  const now = new Date();
  const cn = nextOpenCountdown(now, CN_CFG.tz, CN_CFG.openHour, CN_CFG.openMinute, CN_CFG.sessions, CN_CFG);
  const us = usStatus(now);

  const cnEl = document.getElementById("cn-open");
  const usEl = document.getElementById("us-open");
  if (cnEl) {
    cnEl.textContent = cn.text;
    cnEl.parentElement.classList.toggle("is-open", STATE_LABEL[cn.state]?.open ?? false);
  }
  if (usEl) {
    usEl.textContent = us.text;
    usEl.parentElement.classList.toggle("is-open", STATE_LABEL[us.state]?.open ?? false);
  }
}

function updateTradingStates() {
  const now = new Date();
  const cn = nextOpenCountdown(now, CN_CFG.tz, CN_CFG.openHour, CN_CFG.openMinute, CN_CFG.sessions, CN_CFG);
  const us = usStatus(now);

  const apply = (id, info) => {
    const wrap = document.getElementById(id);
    if (!wrap) return;
    const textEl = wrap.querySelector(".state-text");
    if (textEl) textEl.textContent = ` ${info.label}`;
    wrap.parentElement?.classList.toggle("is-open", STATE_LABEL[info.state]?.open ?? false);
  };

  apply("cn-state", { state: cn.state, label: STATE_LABEL[cn.state]?.cn || "CN 休市" });
  apply("us-state", { state: us.state, label: STATE_LABEL[us.state]?.us || "US 休市" });
}

  // ---- 自启动 ----
  updateClocks();
  updateOpenCountdown();
  updateTradingStates();
  setInterval(function () {
    updateClocks();
    updateOpenCountdown();
    updateTradingStates();
  }, 1000);
})();
