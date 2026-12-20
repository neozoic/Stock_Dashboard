/* ============================================================
   标的预览侧栏（drawer）+ 共享图表内核
   ============================================================
   从 select.html 抽出（2026-12-07），供 select.html 与 watch.html 共用。

   **为什么抽出来**：侧栏原本全糊在 select.html 的一个 IIFE 里，零导出，
   新页面要复用只能拷一份 650 行 —— 拷两份的下场是改一处漏一处
   （common.js 头注释记着上次"三页各抄一份时钟"的教训）。

   **抽取手法**：select.html 里所有调用点**一行都不用改** ——
   被搬走的符号在 select.html 顶部用「别名块」接回来
   （`var esc = SD.util.esc;` 之类），回归面从 30+ 处调用点缩到一段声明。

   **归属划分**
   · 本文件拥有：共享纯函数 / 配色常量 / 0AMV 区间存储 / 方法标签渲染 / 抽屉本体
   · select.html 保留：大盘概览、选股汇总、fmtPct/clsFor/fmtNum/oamvChangeFor、
     `.sel-table` 样式
   · 0AMV 区间变量（bands/state/latest/stateDays/dailyMap/bandMap）**归本文件**，
     select.html 通过 `SD.bands` 只读 getter 同步拷回自己的同名变量
     （见 select.html 的 loadBands）

   **加载顺序**：common.js → clock.js → **drawer.js** → 页面脚本
   ============================================================ */
(function (global) {
  "use strict";

  // ============================================================
  // 配色常量
  // ============================================================
  // 空头=淡绿 / 多头=淡红（A股习惯：绿跌红涨）
  // 透明度要很低 —— 区间可能连续覆盖几百根K线，颜色一深整张图就糊了
  var COLOR_SHORT = "rgba(46, 189, 133, .11)";   // --down
  var COLOR_LONG = "rgba(246, 70, 93, .11)";     // --up
  // 当前区间用更深的色 + 边框，一眼定位
  var COLOR_SHORT_STRONG = "rgba(46, 189, 133, .26)";
  var COLOR_LONG_STRONG = "rgba(246, 70, 93, .26)";
  var COLOR_UP = "#f6465d";
  var COLOR_DOWN = "#2ebd85";
  var COLOR_MUTED = "#8b94a7";
  var COLOR_AXIS = "rgba(255,255,255,.08)";
  // 成本线（自选持仓的移动加权平均成本）—— 分类色板槽 0 蓝。
  // ⚠️ 不能用红绿（涨跌语义色，common.css 明写分类色不得借用）；
  //    不能用琥珀 #b8841c（已被均价/DIF 和知行多空线 #e8b33e 占用）。
  var COST_COLOR = "#4a90e2";

  // 知行趋势线两条线的配色 —— **跟通达信里的一致**（用户 2026-12-06 指出）。
  // 公式源码：
  //     知行短期趋势线:EMA(EMA(C,10),10),COLORFFFFFF,LINETHICK1;
  //     知行多空线:(MA(CLOSE,M1)+MA(CLOSE,M2)+MA(CLOSE,M3)+MA(CLOSE,M4))/4;
  // 短期趋势线显式写了 COLORFFFFFF → 白；多空线没写颜色 → 用通达信的**默认黄**
  //（作者特意覆盖成白，正说明默认不是白）。
  //
  // 取值用主题令牌而不是通达信的纯白/纯黄：通达信是黑底配 #FFFF00，
  // 这里是 #121722 深底，纯白会刺眼、纯黄太扎眼。
  //   白 → --ink-1 #e8ecf3；黄 → --warn #e8b33e
  // 宽度也照搬：短期趋势线是 LINETHICK1（粗一点），多空线是常规线宽。
  var ZXT_STYLE = {
    "知行短期趋势线": { color: "#e8ecf3", width: 1.6 },
    "知行多空线":     { color: "#e8b33e", width: 1.1 }
  };
  var ZXT_FALLBACK = [
    { color: "#e8ecf3", width: 1.6 }, { color: "#e8b33e", width: 1.1 },
    { color: "#4a90e2", width: 1.2 }, { color: "#c96a2e", width: 1.2 },
    { color: "#b8841c", width: 1.2 }
  ];
  function zxtStyle(name, i) {
    return ZXT_STYLE[name] || ZXT_FALLBACK[i % ZXT_FALLBACK.length];
  }

  // ============================================================
  // 共享纯函数（select.html 与抽屉都用）
  // ============================================================
  function esc(s) {
    return String(s === null || s === undefined ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function fmtDate(yyyymmdd) {
    var s = String(yyyymmdd || "");
    if (s.length !== 8) return "";
    return s.slice(0, 4) + "-" + s.slice(4, 6) + "-" + s.slice(6, 8);
  }

  // YYYYMMDD -> 下一天（纯字符串进位，避开 datetime）
  function nextDateStr(s) {
    var y = parseInt(s.slice(0, 4), 10);
    var m = parseInt(s.slice(4, 6), 10);
    var d = parseInt(s.slice(6, 8), 10);
    var days = [31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
    if ((y % 4 === 0 && y % 100 !== 0) || y % 400 === 0) days[1] = 29;
    d += 1;
    if (d > days[m - 1]) { d = 1; m += 1; }
    if (m > 12) { m = 1; y += 1; }
    var p2 = function (v) { return (v < 10 ? "0" : "") + v; };
    return String(y) + p2(m) + p2(d);
  }

  // ============ 技术指标（前端就地计算，不额外发请求） ============
  // EMA：遇到 null 跳过（MACD 的 DIF 序列开头是 null）
  function emaWithNull(arr, n) {
    var k = 2 / (n + 1), out = [], prev = null;
    for (var i = 0; i < arr.length; i++) {
      var v = arr[i];
      if (v === null || v === undefined || !isFinite(v)) { out.push(null); continue; }
      prev = (prev === null) ? v : (v * k + prev * (1 - k));
      out.push(prev);
    }
    return out;
  }

  function r2(v) { return (v === null || !isFinite(v)) ? null : Math.round(v * 100) / 100; }

  // MACD(12,26,9)：DIF = EMA12-EMA26，DEA = EMA9(DIF)，柱 = (DIF-DEA)*2
  function calcMACD(closes, fast, slow, signal) {
    fast = fast || 12; slow = slow || 26; signal = signal || 9;
    var ef = emaWithNull(closes, fast), es = emaWithNull(closes, slow);
    var dif = [], dea, hist = [], i;
    for (i = 0; i < closes.length; i++) {
      dif.push((ef[i] === null || es[i] === null) ? null : ef[i] - es[i]);
    }
    dea = emaWithNull(dif, signal);
    for (i = 0; i < closes.length; i++) {
      hist.push((dif[i] === null || dea[i] === null) ? null : (dif[i] - dea[i]) * 2);
    }
    return { dif: dif, dea: dea, hist: hist };
  }

  // 「知行MACD」（通达信副图公式）——优先用后端算的，拿不到就回落到本地算的标准 MACD。
  //
  // 为什么可以回落：源码里 DIFF/DEA/MACD 就是标准 MACD(12,26,9)（柱 = 2×(DIFF−DEA)），
  // 与页面原来 JS 算的**数值完全一致**（逐根绝对差 ≤0.0002）——
  // 两者唯一的差别是知行MACD 多了 4 条 STICKLINE 信号。
  // 所以回落之后视觉零差异，只是没有信号柱。
  //
  // 信号语义（**源码确证**，已用 6 只票 × 250 根逐根对拍，24 组零不一致）：
  //   OUTPUT4 = CROSS(DIFF,0) AND MACD>0  → DIFF **上穿零轴**且在多头区
  //   OUTPUT5 = CROSS(DIFF,0) AND MACD<0  → DIFF 上穿零轴但在空头区（弱上穿）
  //   OUTPUT6 = CROSS(0,DIFF) AND MACD>0  → DIFF **下穿零轴**但在多头区（弱下穿）
  //   OUTPUT7 = CROSS(0,DIFF) AND MACD<0  → DIFF 下穿零轴且在空头区
  //   ⇒ kind = "up"/"down"（**零轴穿越方向**），weak = 穿越方向与柱方向相反
  function pickMacd(payload, closes) {
    var macd = null;
    if (payload && payload.lines && payload.lines.length) {
      var m = { dif: null, dea: null, hist: null };
      payload.lines.forEach(function (ln) {
        var v = ln.values || [];
        if (ln.name === "DIFF") m.dif = v;
        else if (ln.name === "DEA") m.dea = v;
        else if (ln.name === "MACD") m.hist = v;
      });
      if (m.dif && m.dea && m.hist) {
        m.signals = payload.signals || [];
        m.source = "知行MACD";
        macd = m;
      }
    }
    if (!macd) {
      macd = calcMACD(closes, 12, 26, 9);
      macd.signals = [];
      macd.source = "本地 MACD";
    }
    // 信号柱的数据：非信号位置 null，信号位置用该根的 MACD 柱值
    // （通达信 STICKLINE(cond, 0, MACD, 3, 0) 画的就是从 0 到 MACD）
    macd.signalBars = macd.hist.map(function (v, i) {
      return macdSignalAt(macd.signals, i) ? v : null;
    });
    return macd;
  }

  // 知行信号的配色 —— **照搬源码**：COLOR0000FF（蓝）= 零轴上穿，
  // COLORLIGREEN（亮绿）= 零轴下穿。深底上取同色系的亮色版。
  var MACD_SIGNAL_UP_COLOR = "#38bdf8";
  var MACD_SIGNAL_DOWN_COLOR = "#7CFFB2";

  // dataIndex → 信号对象（没有就是 null）
  function macdSignalAt(signals, idx) {
    if (!signals) return null;
    for (var i = 0; i < signals.length; i++) {
      if (signals[i].i === idx) return signals[i];
    }
    return null;
  }

  // 「知砖型图短期」——通达信副图，**后端本地算**（DLL 只给 0/1 标记、不给主线）。
  // 砖体几何 = 从 砖型图 画到 REF(砖型图,1)，三种：
  //   kind 1=实心红  2=空心红  3=绿（绿优先：通达信里后画的 STICKLINE 盖住先画的）
  // 用「透明底 + 实体」两条堆叠柱实现（ECharts 的 bar 支持 stack）。
  function pickBrick(payload) {
    if (!payload || !payload.lines || !payload.lines.length) return null;
    var line = null, prev = null;
    payload.lines.forEach(function (ln) {
      if (ln.name === "砖型图") line = ln.values || [];
      else if (ln.name === "砖型图前值") prev = ln.values || [];
    });
    if (!line || !prev) return null;
    var kind = payload.kind || [];
    var base = [], solid = [], hollow = [];
    for (var i = 0; i < line.length; i++) {
      var a = line[i], b = prev[i], k = kind[i];
      if (a === null || a === undefined || b === null || b === undefined ||
          k === null || k === undefined || k === 0) {
        base.push(null); solid.push(null); hollow.push(null);
        continue;
      }
      var lo = Math.min(a, b), hi = Math.max(a, b);
      base.push(lo);
      if (k === 2) { solid.push(null); hollow.push(hi - lo); }
      else { solid.push(hi - lo); hollow.push(null); }
    }
    return { line: line, kind: kind, base: base, solid: solid, hollow: hollow };
  }

  // KDJ(9,3,3)：RSV=(C-Ln)/(Hn-Ln)*100，K=SMA(RSV,3,1)，D=SMA(K,3,1)，J=3K-2D
  function calcKDJ(bars, n, m1, m2) {
    n = n || 9; m1 = m1 || 3; m2 = m2 || 3;
    var K = [], D = [], J = [], pk = 50, pd = 50;
    for (var i = 0; i < bars.length; i++) {
      var lo = Infinity, hi = -Infinity;
      for (var j = Math.max(0, i - n + 1); j <= i; j++) {
        var bl = bars[j].low, bh = bars[j].high;
        if (bl !== null && bl !== undefined && bl < lo) lo = bl;
        if (bh !== null && bh !== undefined && bh > hi) hi = bh;
      }
      var rsv = (!isFinite(hi) || hi === lo) ? 50
              : (bars[i].close - lo) / (hi - lo) * 100;
      pk = (rsv + (m1 - 1) * pk) / m1;
      pd = (pk + (m2 - 1) * pd) / m2;
      K.push(r2(pk)); D.push(r2(pd)); J.push(r2(3 * pk - 2 * pd));
    }
    return { K: K, D: D, J: J };
  }

  function periodOffset(period) {
    if (period === "week") return 7;
    if (period === "month") return 32;
    if (period === "year") return 370;
    return 1;   // 日K
  }

  // 把 "2026-12-01" 转成 20261201（数字）。整个 dates 数组只转一次 ——
  // 原来是在 bands × dates 的双重循环里每次迭代都 replace 一次，
  // 660 段区间 × 2500 根 K 线 ≈ 165 万次字符串分配，大盘图和侧栏图各跑一遍，
  // 是选股页最明显的卡顿源。
  function toDateNums(dates) {
    var out = new Array(dates.length);
    for (var i = 0; i < dates.length; i++) {
      out[i] = Number(String(dates[i] || "").replace(/-/g, "")) || 0;
    }
    return out;
  }

  // 升序数组二分：第一个 >= x 的下标（全部小于则返回 length）
  function lowerBound(arr, x) {
    var lo = 0, hi = arr.length;
    while (lo < hi) {
      var mid = (lo + hi) >> 1;
      if (arr[mid] < x) lo = mid + 1; else hi = mid;
    }
    return lo;
  }

  // 升序数组二分：第一个 > x 的下标
  function upperBound(arr, x) {
    var lo = 0, hi = arr.length;
    while (lo < hi) {
      var mid = (lo + hi) >> 1;
      if (arr[mid] <= x) lo = mid + 1; else hi = mid;
    }
    return lo;
  }

  // 区间 [st, en] 覆盖到的 bar 下标范围。
  //   si = 第一个"周期结束日 >= 区间开始"的 bar（该 bar 覆盖区间开头）
  //   ei = 最后一个"周期起始日 <= 区间结束"的 bar（该 bar 与区间有重叠）
  // 区间末尾超出 K 线范围时 ei 退到 si，至少留一根。
  function bandRange(dnum, st, en, off) {
    var si = lowerBound(dnum, st);
    if (si >= dnum.length) return null;
    var ei = upperBound(dnum, en + off) - 1;
    if (ei < si) ei = si;
    return [si, ei];
  }

  // ============================================================
  // 0AMV 多/空头区间存储
  // ============================================================
  // ⚠️ 这些变量**归本文件**。buildMarkArea / currentBand 闭包捕获它们，
  //    select.html 的大盘概览通过 SD.bands 只读 getter 同步拷回自己的同名变量
  //    （见 select.html 的 loadBands）—— 两份必须保持一致，否则区间背景色会丢。
  var bands = [];       // 0AMV 多/空头区间
  var state = null;     // 当前区间状态
  var latest = null;    // 最新一天的 活跃/死筹/活跃占比
  var stateDays = null; // 当前区间已持续几个交易日
  var dailyMap = null;  // 日期 -> {close, chg}  0AMV 全量日线
  var bandMap = null;   // 日期 -> 区间类型（多头区间/空头波段）

  // 建立 日期->{close, chg} 与 日期->区间类型 两张查表
  function buildLookups(daily, bandList) {
    var dm = {};
    if (daily && daily.length) {
      for (var i = 0; i < daily.length; i++) {
        var d = daily[i];
        dm[String(d[0]).replace(/-/g, "")] = { close: d[1], chg: d[2] };
      }
    }
    var bm = {};
    if (bandList && bandList.length) {
      for (var j = 0; j < bandList.length; j++) {
        var b = bandList[j];
        var s = String(b.start).replace(/-/g, "");
        var e = String(b.end || b.start).replace(/-/g, "");
        // 区间可能很长，遍历写入；8250 天 × 650 段的最坏情况也不到百万次
        for (var dnum = s; dnum <= e; dnum = nextDateStr(dnum)) {
          bm[dnum] = b.type;
          if (dnum === e) break;
        }
      }
    }
    dailyMap = dm;
    bandMap = bm;
  }

  // 找出"当前"所处的区间在 K 线上的索引范围
  function currentBand(dnum, off) {
    if (!state || !state.type || !dnum.length) return null;
    var st = Number(fmtDate(state.start).replace(/-/g, ""));
    var en = Number(fmtDate(state.end || state.start).replace(/-/g, ""));
    if (!st) return null;
    return bandRange(dnum, st, en, off);
  }

  // 把区间起止日映射到 K 线的**类别索引**。
  //
  // 为什么不用 xAxis: "2026-11-06" 这种类别值定位 markArea：
  //   0AMV 数据与指数 K 线的日期常常对不上（651 段里有 586 段起止日不在 K 线类别值上），
  //   类别值匹配不上时 ECharts 会画到错误位置，整张图糊成一片。
  //   改用「类别索引」定位（xAxisIndex 数值），配合 xAxis type=category，
  //   区间块一定落在两根真实 K 线之间。
  // 每根 bar 的"周期起点回溯天数" —— 判断区间是否与该 bar 重叠时用。
  //   周K 的 bar 日期是该周**最后**交易日，月K/年K 同理；
  //   所以短区间（如只到周三）在周K 上直接用 bar 日期比较会整个丢掉，
  //   必须按"周期有重叠就算"来判定。
  function buildMarkArea(dates, period) {
    if (!dates.length) return [];
    var off = periodOffset(period);
    var dnum = toDateNums(dates);
    var first = dnum[0], last = dnum[dnum.length - 1];
    var curBand = currentBand(dnum, off);

    // 先把区间摊到**每根 bar**上，再合并成连续段。
    // 原来是一个区间一个 markArea 直接叠上去 —— 半透明色一层层叠，
    // 同一段颜色被叠 N 次就越叠越深（有效不透明度 1-(1-a)^N），
    // 整张图糊成"条码"，K 线反而看不清了。
    // 现在每根 bar 只上一次色。
    var perBar = new Array(dnum.length).fill(null);
    for (var i = 0; i < bands.length; i++) {
      var b = bands[i];
      var st = Number(fmtDate(b.start).replace(/-/g, ""));
      var en = Number(fmtDate(b.end).replace(/-/g, ""));
      if (!st || !en) continue;
      // 整个区间都在 K 线范围之外 -> 跳过
      //   早于范围：K线2020起，区间可能回溯到1993 —— 不跳过的话会被压成 [0,0]，
      //            650 个区间全堆在图的最左边，整张图糊掉（2026-11-25 踩过）
      if (en < first) continue;
      if (st > last) continue;
      var r = bandRange(dnum, st, en, off);
      if (!r) continue;
      // 后来的区间覆盖前面的（更新的波段优先）
      for (var k = r[0]; k <= r[1]; k++) perBar[k] = b;
    }

    var typeOf = function (x) { return x ? x.type : null; };
    var areas = [];
    var s = 0;
    while (s < perBar.length) {
      var cur = perBar[s];
      var e = s;
      // 相邻同类型的 bar 合并成一段（按类型比，不按对象 —— 免得接缝）
      while (e + 1 < perBar.length && typeOf(perBar[e + 1]) === typeOf(cur)) e++;
      if (cur) {
        var isCur = curBand && s === curBand[0] && e === curBand[1];
        // 当前区间用更深的填充色，但**不画边框**：区间很短时（比如只有 1~2 天）
        // 边框是一条贯穿整个 grid 高度的竖线，跟 K 线的长影线长得一模一样
        // —— 用户以为 K 线画错了（2026-11-26 实测踩到）
        var fill = cur.type === "空头波段"
          ? (isCur ? COLOR_SHORT_STRONG : COLOR_SHORT)
          : (isCur ? COLOR_LONG_STRONG : COLOR_LONG);
        // 用 ±0.5 覆盖整根 bar：类别轴下索引 i 表示第 i 根 bar 的**中心**，
        // 只画 [si, ei] 时单日区间宽度为 0 —— 完全看不见。
        // 当前多头区间只有 2026-11-27 一天，背景色带因此消失（实测踩到）
        areas.push([
          { xAxis: s - 0.5, itemStyle: { color: fill } },
          { xAxis: e + 0.5 }
        ]);
      }
      s = e + 1;
    }
    return areas;
  }

  // 灌入 /api/oamv/bands 的响应
  function setBands(payload) {
    if (!payload) return;
    bands = payload.bands || [];
    state = payload.state || null;
    latest = payload.latest || null;
    stateDays = payload.state_days === undefined ? null : payload.state_days;
    buildLookups(payload.daily || [], bands);
  }

  // 拉一次区间（失败**保留旧值**，避免背景色闪没）
  function fetchBands() {
    return fetch("/api/oamv/bands", { cache: "no-store" })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (d && d.ok !== false) setBands(d);
        return d;
      });
  }

  // ============================================================
  // 方法配色（命中标签 / 统计条 / 侧栏统一用）
  // ============================================================
  // 每个选股方法一个固定颜色，一眼能分清"哪几个方法同时命中了"。
  // 颜色按**注册顺序**分配（strategies.json 里的次序）——
  // 在末尾新增方法不会打乱已有方法的颜色。
  //
  // 色板是 5 个色相 + 1 个中性灰「其他」槽，经 dataviz 验证器核过：
  // 暗色明度带 OKLCH L∈[0.48,0.67]、彩度下限、与卡片表面对比度 ≥3:1 —— 全部 PASS；
  // 图例行里相邻两色的 CVD ΔE = 55.7（远高于 12 的门槛）；
  // 全部两两之间的最差 ΔE = 9.0（合格带 8–12，**以文字标签作二级编码** ——
  // 每个 chip 上都写着方法名，身份从不只靠颜色承载）。
  //
  // 为什么只有 5 个色相：红绿是 K 线的涨跌语义色，必须留给涨跌；
  // 扣掉红绿之后，这个色空间里能**两两**互相区分开的色相就只剩 5 个
  // （蓝/琥珀/青/橙/品红）。加紫就会和蓝在红绿色盲下撞成 ΔE 4.3，
  // 加靛会和紫撞 —— 与其硬凑，不如把第 6 个方法折进中性灰「其他」。
  //
  // ⚠️ 数组顺序本身就是 CVD 安全机制 —— 搬动时**一字不改**。
  var SERIES = ["#4a90e2", "#b8841c", "#2f9fb2", "#bf6528", "#d9629f"];
  var SERIES_OTHER = "#8a93a6";   // 中性灰：新增方法 / 未分类

  function _hexA(hex, a) {
    var n = parseInt(hex.replace("#", ""), 16);
    return "rgba(" + ((n >> 16) & 255) + ", " + ((n >> 8) & 255) + ", " + (n & 255) + ", " + a + ")";
  }
  // 往白里混 —— chip 的文字要比色点亮一档，12px 的字在深底上才读得清
  function _lighten(hex, amt) {
    var n = parseInt(hex.replace("#", ""), 16);
    var r = (n >> 16) & 255, g = (n >> 8) & 255, b = n & 255;
    r = Math.round(r + (255 - r) * amt);
    g = Math.round(g + (255 - g) * amt);
    b = Math.round(b + (255 - b) * amt);
    return "#" + ((1 << 24) + (r << 16) + (g << 8) + b).toString(16).slice(1);
  }
  var METHOD_COLORS = SERIES.map(function (c) {
    return { bg: _hexA(c, .16), fg: _lighten(c, .42), dot: c };
  });
  // 第 6 个及以后的方法：中性灰「其他」槽（不造新色相）
  METHOD_COLORS.push({ bg: _hexA(SERIES_OTHER, .16), fg: _lighten(SERIES_OTHER, .30), dot: SERIES_OTHER });

  // 方法 ID -> 颜色。idx 取该方法在汇总 methods 数组里的位置（= 注册顺序）
  function methodColor(mid, methodsArr) {
    var idx = -1;
    (methodsArr || []).forEach(function (m, i) {
      if (m.method === mid && idx < 0) idx = i;
    });
    if (idx < 0) return null;
    return METHOD_COLORS[idx % METHOD_COLORS.length];
  }

  // 标签的内联样式（背景+文字色）
  function methodTagStyle(mid, methodsArr) {
    var c = methodColor(mid, methodsArr);
    if (!c) return "";
    return ' style="background:' + c.bg + ';color:' + c.fg + '"';
  }

  // ============================================================
  // 抽屉本体
  // ============================================================
  var drChart = null;
  var dr = { code: "", name: "", period: "day", date: "", tags: [], reasons: [] };
  var drSummary = null;      // 最近一次汇总数据（按代码取名称/标签用）
  var drSeq = 0;             // 请求序号（丢弃过期响应）
  var drAbort = null;        // 当前 K 线请求的 AbortController（切标的/周期时取消旧请求）
  var DR_LOAD_TIMEOUT_MS = 30000;  // K 线请求超时：卡住也要退出占位符，不能一直挂着旧图
  var drPos = null;          // 自选持仓 {code,name,in_watchlist,qty,cost,ops,remind}
  var drPosSeq = 0;          // 持仓请求序号（与 K 线请求到达顺序不定，两边都要覆盖）
  var drRemindTypes = null;  // 提醒类型元数据（GET /api/remind/types 的缓存）
  var drRemindBusy = false;  // 提醒保存中（防连击）
  var drLastSource = "";      // 当前图表的数据源（场外基金=akshare-nav）

  // 参考 TradingView Lightweight Charts 的 `maxBarSpacing`：限制的是**每根
  // K 线的像素间距**，而不是可见根数。类目轴的带宽 = 绘图区宽 / 可见根数，
  // 所以把可见根数下限设为 ceil(绘图区宽 / 14)，最大间距就稳定在 ~14px。
  var K_MAX_BAR_SPACING = 14;
  function klineMinSpan() {
    var el = document.getElementById("dr-chart");
    var w = (drChart && drChart.getWidth ? drChart.getWidth() : (el ? el.clientWidth : 800));
    var plot = Math.max(160, w - 122);       // grid left 58 + right 64
    return Math.max(10, Math.ceil(plot / K_MAX_BAR_SPACING));
  }
  var _mounted = false;
  var _inited = false;
  var _opts = {};            // init(opts) 存下来：onOpsRegistered 回调等
  var _opsBusy = false;      // 登记提交中（防连击）

  function drMethodLabel(mid) {
    var label = mid;
    ((drSummary && drSummary.methods) || []).forEach(function (m) {
      if (m.method === mid) label = m.method_name;
    });
    return label;
  }

  // 侧栏/汇总里的方法标签 —— 每个方法一个固定颜色
  function renderMethodTags(tagList, methodsArr) {
    // tagList: [{id, label}] 或 [label]（没有 id 时按顺序兜底）
    return (tagList || []).map(function (t, i) {
      var id = (t && typeof t === "object") ? t.id : null;
      var label = (t && typeof t === "object") ? t.label : t;
      var style = id ? methodTagStyle(id, methodsArr) : "";
      return '<span class="sel-tag"' + style + ">" + esc(label) + "</span>";
    }).join("");
  }

  // 侧栏的标题/标签/理由 —— 数据来自汇总表
  function fillDrawerMeta() {
    if (!drSummary || !dr.code) return;
    var hit = null;
    (drSummary.by_stock || []).forEach(function (s) {
      if (s.code === dr.code) hit = s;
    });
    if (!hit) return;
    dr.name = hit.name || dr.name;
    dr.tags = (hit.methods || []).map(function (mid) {
      return { id: mid, label: drMethodLabel(mid) };
    });
    dr.reasons = hit.reasons || [];
    document.getElementById("dr-name").textContent = dr.name;
    document.getElementById("dr-tags").innerHTML = renderMethodTags(
      dr.tags, (drSummary && drSummary.methods) || []);
    document.getElementById("dr-foot").innerHTML = dr.reasons.map(esc).join("<br>");
  }

  // 交易分钟坐标：09:30→0 … 11:30→120，午休压缩，13:00→150 … 15:00→270
  // （与 dashboard.html 的 toTradingMin 同一套口径）
  var DR_AXIS_LABELS = {
    0: "09:30", 30: "10:00", 60: "10:30", 90: "11:00", 120: "11:30",
    150: "13:00", 180: "13:30", 210: "14:00", 240: "14:30", 270: "15:00"
  };

  function drTradingIndex(hhmm) {
    var h = parseInt(hhmm.slice(0, 2), 10);
    var mi = parseInt(hhmm.slice(3, 5), 10);
    if (!isFinite(h) || !isFinite(mi)) return null;
    var m = h * 60 + mi - (9 * 60 + 30);
    if (m < 0 || m > 330) return null;
    if (m <= 120) return m;
    if (m < 210) return 120;      // 午休没有数据，压到同一格
    return m - 60;
  }

  // 成交量柱着色 —— 通达信「量」副图（VOLSTICK）口径：
  //   收盘 ≥ 参照价（阳线 / 十字星）→ **红**；收盘 < 参照价（阴线）→ **绿**。
  //   K 线传「开盘价」；分时传「上一根的收盘价」（第一根用昨收）——
  //   分时没有"开高低收"的含义，看的是这一分钟比上一分钟涨了还是跌了。
  // 参照价拿不到（null/undefined）时按红处理，不拿去做无意义的比较。
  function drVolColor(close, ref) {
    return (ref === null || ref === undefined || close >= ref)
      ? COLOR_UP : COLOR_DOWN;
  }

  function drVolumeFmt(v) {
    if (v === null || v === undefined) return "";
    var a = Math.abs(v);
    if (a >= 1e8) return (v / 1e8).toFixed(1) + "亿";
    if (a >= 1e4) return (v / 1e4).toFixed(0) + "万";
    return v;
  }

  function drPanels(period) {
    // 按勾选顺序返回要画的指标面板
    // 分时只有一个交易日的序列，MACD/KDJ 没意义 —— 直接不画，
    // 但**保留勾选状态**（切回日K时用户的偏好还在）
    // period 由调用方传入（数据自带的周期），不读全局 dr.period ——
    // 勾选指标时重绘的是 dr.last，它可能还是上一个周期的数据。
    //
    // ⚠️ 场外基金（source=akshare-nav）**没有成交量** —— 净值序列的 volume 恒为 0，
    //    画出来是一排 0 的柱子，纯粹占地方还误导（看着像"当天没成交"）。
    //    所以成交量面板直接不画，**保留勾选状态**（切回 A 股时偏好还在）。
    var isMin = (period || dr.period) === "minute";
    var isFund = drLastSource === "akshare-nav";
    var p = [];
    if (!isFund && document.getElementById("dr-i-vol").checked) p.push("vol");
    if (!isMin && document.getElementById("dr-i-macd").checked) p.push("macd");
    if (!isMin && document.getElementById("dr-i-kdj").checked) p.push("kdj");
    // 「知砖型图短期」副图：**常驻、排在所有副图的最后一个**（用户 2026-12-10 要求），
    //   分时与场外基金除外 —— 分时只有一个交易日的序列，砖型图（4 根窗口的
    //   HHV/LLV）没意义；场外基金只有净值、没有开高低收（O=H=L=C）⇒ 分母为 0，算不出来。
    if (!isMin && !isFund) p.push("brick");
    return p;
  }

  // ---- 知行趋势线（通达信自定义指标公式「知行趋势线-ZG」）----
  // 分时不支持：分时图的数据源是新浪分钟线（通达信本地 1 分钟缓存停在几个月前），
  // 而公式算的是通达信自己的数据 —— 两份数据对不上，画了就是错的。
  //
  // 港股：通达信**支持**港股公式（实测 01810.HK 能算出知行趋势线），
  // 但它是**按需单只下载**的 —— 票没在客户端打开过，TQ 就返回空。
  // 所以港股这边开关保持可用，后端算不出来时不画线（不报错）。
  function drZxtEnabled() {
    var el = document.getElementById("dr-i-zxt");
    return !!(el && el.checked) && dr.period !== "minute";
  }

  // 切到分时时把开关置灰并自动取消勾选
  function syncDrZxt() {
    var el = document.getElementById("dr-i-zxt");
    var lbl = document.getElementById("dr-i-zxt-lbl");
    if (!el || !lbl) return;
    var ok = dr.period !== "minute";
    var isHk = /\.HK$/i.test(dr.code || "");
    el.disabled = !ok;
    lbl.classList.toggle("dr-dim", !ok);
    lbl.title = !ok
      ? "分时不支持 —— 分时是新浪分钟线，通达信公式没有分钟数据"
      : (isCryptoCode(dr.code)
          ? "知行趋势线（加密货币：通达信没有数据，按公式源码在币安完整历史上本地计算）"
          : (isHk
              ? "知行趋势线（港股需先在通达信客户端里打开过该股，行情下载后才有数据）"
              : "通达信自定义指标公式「知行趋势线-ZG」的短期趋势线"));
    if (!ok && el.checked) { el.checked = false; lbl.classList.remove("on"); }
  }

  // 主图（K 线）高度倍数 —— 用户 2026-12-10 要求 K 线面板高度 ×2。
  // 副图高度/间距不变，**图表整体随之变高**（侧栏面板可上下滚动）。
  var KLINE_H_SCALE = 2;
  // 容器的"原始"高度（还是 flex:1 时的值），**只量一次** ——
  // 容器改成固定高度后 clientHeight 就成了"放大后"的值，
  // 每次重绘都拿它当基准会让主图一轮比一轮高。
  var drBaseH = 0;

  function drGrids(n) {
    // ⚠️ **gap 不能太小**：每个副图的轴标题画在自己栅格**上沿之上**（nameGap:6
    //   + 字高 ≈ 16px），而上一格底部的轴标签还往下伸 ≈5px ⇒ 两格之间至少
    //   要留 21px（图表高 ~800px 时 ≈ 2.6%）。原来 gap=3（约 24px）勉强够，
    //   但加了砖型图这一格后主图被压矮，标题直接压到了主图的坐标轴上。
    //
    // 原来全部用百分比（占容器高度）。主图 ×2 之后总高会超过 100%，
    // 所以改成**按容器原始高度换算成像素**，再把容器撑到算出来的总高。
    var el = document.getElementById("dr-chart");
    if (!drBaseH && el && el.clientHeight > 200) drBaseH = el.clientHeight;
    var H = drBaseH || 760;                 // 原始容器高度（px）
    var indH = H * 0.125, gap = H * 0.045, top = H * 0.05;
    var mainH = (H * 0.90 - n * (indH + gap)) * KLINE_H_SCALE;
    // 底部留白：原布局 90% 之后那 10% —— dataZoom 滑块 + 最后一格的日期标签
    var total = top + mainH + n * (indH + gap) + H * 0.10;
    if (el) {
      el.style.flex = "none";
      el.style.height = Math.round(total) + "px";
    }
    if (drChart) drChart.resize({ silent: true });
    var g = [{ left: 58, right: 64, top: top, height: mainH }];
    for (var i = 0; i < n; i++) {
      g.push({ left: 58, right: 64,
               top: top + mainH + gap * (i + 1) + indH * i,
               height: indH });
    }
    return g;
  }

  // 抽屉的 HTML —— 原本写在 select.html:324-360，现在由 mount() 注入，
  // 两个页面共用同一份（watch.html 一行都不用写）。
  var DRAWER_HTML = [
    '<div id="drawer" class="drawer" aria-hidden="true">',
    '  <div class="drawer-mask" id="dr-mask"></div>',
    '  <aside class="drawer-panel" role="dialog" aria-label="标的预览">',
    '    <header class="drawer-head">',
    '      <div>',
    '        <div class="dh-name" id="dr-name">--</div>',
    '        <div class="dh-code" id="dr-code"></div>',
    '        <div class="dh-tags" id="dr-tags"></div>',
    '      </div>',
    // 市场标记（港股/ETF）—— 放在右上角、关闭按钮左侧，扫一眼就能分清标的类型
    '      <span class="dh-mkt" id="dr-mkt" hidden></span>',
    '      <button class="drawer-close" id="dr-close" title="关闭（Esc）">×</button>',
    '    </header>',
    '    <div class="drawer-controls">',
    '      <select id="dr-period" title="图表周期">',
    '        <option value="day" selected>日 K</option>',
    '        <option value="week">周 K</option>',
    '        <option value="month">月 K</option>',
    '        <option value="minute">分时</option>',
    '      </select>',
    '      <select id="dr-date" title="分时日期" style="display:none"></select>',
    '      <label class="dr-chk on"><input type="checkbox" id="dr-i-vol" checked>成交量</label>',
    '      <label class="dr-chk on"><input type="checkbox" id="dr-i-macd" checked>MACD</label>',
    '      <label class="dr-chk on"><input type="checkbox" id="dr-i-kdj" checked>KDJ</label>',
    '      <label class="dr-chk dr-dim" id="dr-i-k-lbl" title="KDJ 的 K 线（默认不画，勾上才显示）"><input type="checkbox" id="dr-i-k">K</label>',
    '      <label class="dr-chk dr-dim" id="dr-i-d-lbl" title="KDJ 的 D 线（默认不画，勾上才显示）"><input type="checkbox" id="dr-i-d">D</label>',
    '      <label class="dr-chk" id="dr-i-zxt-lbl" title="通达信自定义指标公式「知行趋势线-ZG」的短期趋势线"><input type="checkbox" id="dr-i-zxt">知行趋势线</label>',
    '      <span class="dr-legend" id="dr-zxt-legend" style="display:none">',
    '        <i class="lg lg-zxt1"></i>短期趋势线<i class="lg lg-zxt2"></i>多空线',
    '      </span>',
    '      <span class="dr-legend" title="背景色 = 0AMV 活跃市值的多/空头区间（大盘级信号）">',
    '        <i class="lg lg-long"></i>多头区间<i class="lg lg-short"></i>空头波段',
    '      </span>',
    '      <span class="dr-note" id="dr-note"></span>',
    '    </div>',
    '    <div class="drawer-chart" id="dr-chart">',
    // 加载占位符：切标的/周期时先把上一只的 K 线清掉并盖住，避免"新标题 + 旧图"
    '      <div class="dr-loading" id="dr-loading" hidden>',
    '        <div class="dr-loading-spin" id="dr-loading-spin"></div>',
    '        <div class="dr-loading-text" id="dr-loading-text">加载中…</div>',
    '      </div>',
    '    </div>',
    // ---- 主力资金连续曲线（每日 / 累计，2026-12-20 用户要求）----
    // 必须是 #dr-chart 的**兄弟节点**、放在它后面：#dr-chart 的高度由 JS 按像素定（会高过面板），
    // 这一块 flex: none，不抢它的高度。港股 / 加密货币 / 场外基金没有数据时整块隐藏。
    '    <div class="dr-flow" id="dr-flow" hidden>',
    '      <div class="dr-flow-h">主力资金 · 每日净额（左）与累计净额（右）',
    '        <span class="meta" id="dr-flow-meta">加载中…</span></div>',
    '      <div class="sf-pair">',
    '        <div class="sf-col"><div class="sf-cap">每日净额</div>',
    '          <div class="dr-flow-chart" id="dr-flow-daily"></div></div>',
    '        <div class="sf-col"><div class="sf-cap">累计净额（逐日累加）</div>',
    '          <div class="dr-flow-chart" id="dr-flow-cum"></div></div>',
    '      </div>',
    '    </div>',
    '    <div class="drawer-foot" id="dr-foot"></div>',
    // ---- 登记操作条 ----
    // ⚠️ 必须是 #dr-foot 的**兄弟节点** —— #dr-foot 的 innerHTML 会被 4 处
    //    整块覆盖（openDrawer / fillDrawerMeta / loadStockChart / renderStockChart），
    //    塞进去随时被清空。
    '    <div class="drawer-ops" id="dr-ops">',
    '      <div class="ops-add" id="ops-add">',
    '        <span class="hint">该标的还没加入自选</span>',
    '        <button class="btn" id="ops-add-btn" type="button">加入自选</button>',
    '      </div>',
    '      <div class="ops-form" id="ops-form">',
    '        <div class="ops-row">',
    '          <input type="date" id="ops-date" class="field" title="操作日期">',
    '          <select id="ops-side" class="field" title="操作方向">',
    '            <option value="buy">买入</option>',
    '            <option value="sell">卖出</option>',
    '          </select>',
    '          <input type="number" id="ops-qty" class="field" placeholder="数量" min="1" step="1" title="操作数量">',
    '          <input type="number" id="ops-price" class="field" placeholder="价格" min="0.0001" step="0.001" title="操作价格">',
    '          <button class="btn" id="ops-submit" type="button">登记</button>',
    '        </div>',
    '        <div class="ops-msg" id="ops-msg"></div>',
    '        <div class="ops-list" id="ops-list"></div>',
    '      </div>',
    '    </div>',
    // ---- 提醒设置 ----
    // ⚠️ 同样必须是 #dr-foot 的**兄弟节点**（理由见上面 #dr-ops 的注释）。
    '    <div class="drawer-remind" id="dr-remind">',
    '      <div class="remind-hd">提醒设置</div>',
    '      <div class="remind-grid" id="remind-grid"></div>',
    '      <div class="remind-msg" id="remind-msg"></div>',
    '    </div>',
    '  </aside>',
    '</div>'
  ].join("\n");

  // 幂等注入 #drawer DOM。已挂载返回 false。
  function mount() {
    if (_mounted || document.getElementById("drawer")) { _mounted = true; return false; }
    var wrap = document.createElement("div");
    wrap.innerHTML = DRAWER_HTML;
    var node = wrap.firstElementChild;
    document.body.appendChild(node);
    _mounted = true;
    return true;
  }

  // ============================================================
  // 自选持仓 + 登记操作
  // ============================================================

  function _el(id) { return document.getElementById(id); }

  function _opsMsg(text, kind) {
    var m = _el("ops-msg");
    if (!m) return;
    m.textContent = text || "";
    m.className = "ops-msg" + (kind ? " is-" + kind : "");
  }

  // 登记条的内容变了 → 它的高度会变 → .drawer-chart（flex:1）被挤压。
  // ⚠️ **必须跟着 resize**，否则 ECharts 的 canvas 还按旧尺寸画，
  //    会溢出盖住下面的登记条（按钮看得见但点不到，2026-12-07 实测踩到）。
  function _opsLayoutChanged() {
    if (drChart) drChart.resize({ silent: true });
  }

  // 不在自选里 → 显示「加入自选」；在 → 显示登记表单
  function _syncOpsUi() {
    var pos = drPos;
    var inWl = !!(pos && pos.in_watchlist);
    var addBox = _el("ops-add"), form = _el("ops-form");
    if (addBox) addBox.classList.toggle("is-shown", !inWl);
    if (form) form.classList.toggle("is-hidden", !inWl);
    if (!inWl) { _opsMsg("", ""); }
    _syncRemindUi();
    _opsLayoutChanged();
  }

  // ---------- 提醒设置（2026-12-07）----------
  // 类型元数据来自 GET /api/remind/types（单一真相源是 remind_calc.REMIND_TYPES），
  // 这里只缓存一份，不自己维护。

  function _remindMsg(text, kind) {
    var el = _el("remind-msg");
    if (!el) return;
    el.textContent = text || "";
    el.className = "remind-msg" + (kind ? " is-" + kind : "");
  }

  function loadRemindTypes() {
    if (drRemindTypes) return Promise.resolve(drRemindTypes);
    return fetch("/api/remind/types", { cache: "no-store" })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        drRemindTypes = (d && d.types) || [];
        _renderRemindTypes();
        return drRemindTypes;
      })
      .catch(function () { drRemindTypes = []; return drRemindTypes; });
  }

  function _renderRemindTypes() {
    var grid = _el("remind-grid");
    if (!grid) return;
    var types = drRemindTypes || [];
    if (!types.length) {
      grid.innerHTML = '<span class="remind-msg">提醒类型加载失败</span>';
      return;
    }
    grid.innerHTML = types.map(function (t) {
      var pend = t.ready ? "" : " is-pending";
      var tag = t.ready ? "" : '<span class="tag" title="触发条件待补充，勾选后暂不触发">待定</span>';
      return '<label class="remind-chk' + pend + '" title="' + esc(t.title || t.label || "") + '">' +
        '<input type="checkbox" data-rtype="' + esc(t.type) + '">' +
        esc(t.label || t.type) + tag + "</label>";
    }).join("");
    _syncRemindUi();
  }

  function _syncRemindUi() {
    var grid = _el("remind-grid");
    if (!grid) return;
    var pos = drPos;
    var inWl = !!(pos && pos.in_watchlist);
    var cur = (pos && pos.remind) || [];
    // 加密货币没有 S1 —— 那是通达信选股公式，币安数据算不出来（后端同样排除）
    var crypto = isCryptoCode(dr.code);
    Array.prototype.forEach.call(
      grid.querySelectorAll("input[data-rtype]"), function (box) {
        var rt = box.getAttribute("data-rtype");
        var noS1 = crypto && rt === "s1";
        box.checked = !noS1 && cur.indexOf(rt) >= 0;
        box.disabled = !inWl || noS1;
        var lbl = box.parentNode;
        if (lbl) {
          lbl.classList.toggle("is-disabled", !inWl || noS1);
          if (noS1) lbl.title = "S1 信号来自通达信公式，加密货币拿不到";
        }
      });
    // ⚠️ 提示文案要**双向**清：先打开一只不在自选的（显示"加入自选后才能设置提醒"），
    //    再打开在自选的 —— 这条提示必须消失，否则会一直挂着误导用户。
    if (!inWl) _remindMsg("加入自选后才能设置提醒", "");
    else if (_el("remind-msg") &&
             _el("remind-msg").textContent === "加入自选后才能设置提醒") {
      _remindMsg("", "");
    }
  }

  function submitRemind() {
    if (!dr.code || drRemindBusy) return Promise.resolve();
    var grid = _el("remind-grid");
    if (!grid) return Promise.resolve();
    var types = [];
    Array.prototype.forEach.call(
      grid.querySelectorAll("input[data-rtype]"), function (box) {
        if (box.checked) types.push(box.getAttribute("data-rtype"));
      });
    drRemindBusy = true;
    _remindMsg("保存中…", "");
    return fetch("/api/watchlist/remind", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      cache: "no-store",
      body: JSON.stringify({ code: dr.code, remind: types })
    })
      .then(function (r) { return r.json().then(function (d) { return { s: r.status, d: d }; }); })
      .then(function (o) {
        if (o.s !== 200 || o.d.ok === false) {
          // 失败：**不清表单**（保持用户勾的样子），只显示原因
          _remindMsg(o.d.message || o.d.error || "保存失败", "error");
          return;
        }
        _remindMsg("已保存（" + (o.d.item.remind || []).length + " 项）", "ok");
        if (drPos) { drPos.remind = o.d.item.remind || []; }
        _syncRemindUi();
        if (_opts.onRemindChanged) {
          try { _opts.onRemindChanged(o.d.item); } catch (e) {}
        }
      })
      .catch(function () { _remindMsg("网络错误，保存失败", "error"); })
      .then(function () { drRemindBusy = false; });
  }

  function _renderOpsList() {
    var box = _el("ops-list");
    if (!box) return;
    var ops = (drPos && drPos.ops) || [];
    if (!ops.length) {
      box.innerHTML = '<div class="ops-empty">还没有登记操作</div>';
      return;
    }
    // 倒序（最近的在上）
    var rows = ops.slice().sort(function (a, b) {
      var ka = (a.date || "") + "|" + (a.seq || 0);
      var kb = (b.date || "") + "|" + (b.seq || 0);
      return kb < ka ? -1 : (kb > ka ? 1 : 0);
    }).map(function (o) {
      var side = o.side === "buy" ? "买入" : "卖出";
      var cls = o.side === "buy" ? "buy" : "sell";
      var note = o.note ? " · " + esc(o.note) : "";
      return '<div class="op-item">' +
        '<span class="op-date">' + esc(o.date) + "</span>" +
        '<span class="op-side ' + cls + '">' + side + "</span>" +
        '<span class="op-num">' + esc(o.qty) + " @ " + Number(o.price).toFixed(3) + "</span>" +
        '<span class="op-note">' + note + "</span>" +
        '<button class="op-del" type="button" data-op-id="' + esc(o.id) +
        '" title="撤销这条操作（会重算成本）">撤销</button>' +
        "</div>";
    });
    box.innerHTML = rows.join("");
    _opsLayoutChanged();
  }

  // 拉持仓。两个方向都要覆盖：
  //   · position 先到、K 线后到 → renderStockChart 时读 dr.pos
  //   · K 线先到、position 后到 → 这里再调一次 redraw（不重新取数）
  function loadPosition() {
    if (!dr.code) return;
    var seq = ++drPosSeq;
    return fetch("/api/watchlist/position?code=" + encodeURIComponent(dr.code),
                 { cache: "no-store" })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (seq !== drPosSeq) return;
        if (!d || d.ok === false) return;
        if (d.code && dr.code &&
            String(d.code).toUpperCase() !== String(dr.code).toUpperCase()) return;
        drPos = d;
        _syncOpsUi();
        _renderOpsList();
        if (dr.last) renderStockChart(dr.last);   // 补画成本线
      })
      .catch(function () { /* 拿不到持仓就不画成本线，不影响看图 */ });
  }

  function setPosition(pos) {
    drPos = pos;
    _syncOpsUi();
    _renderOpsList();
    if (dr.last) renderStockChart(dr.last);
  }

  function _todayStr() {
    var d = new Date();
    var p = function (v) { return (v < 10 ? "0" : "") + v; };
    return d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate());
  }

  function submitOp(payload) {
    if (_opsBusy) return Promise.resolve(null);
    _opsBusy = true;
    var btn = _el("ops-submit");
    if (btn) btn.disabled = true;
    _opsMsg("登记中…", "");
    return fetch("/api/watchlist/ops", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    })
      .then(function (r) { return r.json().then(function (d) { return { status: r.status, d: d }; }); })
      .then(function (res) {
        var d = res.d || {};
        if (res.status !== 200 || d.ok === false) {
          // 失败：**不清表单**，让用户改
          _opsMsg(d.message || d.error || "登记失败", "error");
          return null;
        }
        _opsMsg("已登记", "ok");
        // 用返回的 item 更新 drPos —— 不必再拉一次
        if (d.item) {
          drPos = { code: d.item.code, name: d.item.name || drPos && drPos.name || "",
                    in_watchlist: true, qty: d.item.qty, cost: d.item.cost,
                    ops: d.item.ops || [] };
        } else {
          loadPosition();
        }
        _syncOpsUi();
        _renderOpsList();
        if (dr.last) renderStockChart(dr.last);     // 成本线跟着动
        if (typeof _opts.onOpsRegistered === "function") {
          try { _opts.onOpsRegistered(d.item); } catch (e) {}
        }
        return d;
      })
      .catch(function () { _opsMsg("网络错误，登记失败", "error"); return null; })
      .then(function (v) {
        _opsBusy = false;
        if (btn) btn.disabled = false;
        return v;
      });
  }

  function removeOp(opId) {
    if (_opsBusy) return Promise.resolve(null);
    _opsBusy = true;
    return fetch("/api/watchlist/ops/delete", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code: dr.code, op_id: opId })
    })
      .then(function (r) { return r.json().then(function (d) { return { status: r.status, d: d }; }); })
      .then(function (res) {
        var d = res.d || {};
        if (res.status !== 200 || d.ok === false) {
          _opsMsg(d.message || d.error || "撤销失败", "error");
          return null;
        }
        _opsMsg("已撤销，成本已重算", "ok");
        if (d.item) {
          drPos = { code: d.item.code, name: d.item.name || (drPos && drPos.name) || "",
                    in_watchlist: true, qty: d.item.qty, cost: d.item.cost,
                    ops: d.item.ops || [] };
        } else {
          loadPosition();
        }
        _syncOpsUi();
        _renderOpsList();
        if (dr.last) renderStockChart(dr.last);
        if (typeof _opts.onOpsRegistered === "function") {
          try { _opts.onOpsRegistered(d.item); } catch (e) {}
        }
        return d;
      })
      .catch(function () { _opsMsg("网络错误，撤销失败", "error"); return null; })
      .then(function (v) { _opsBusy = false; return v; });
  }

  function addToWatchlist() {
    if (_opsBusy) return Promise.resolve(null);
    _opsBusy = true;
    var btn = _el("ops-add-btn");
    if (btn) btn.disabled = true;
    return fetch("/api/watchlist/add", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code: dr.code, name: dr.name === "--" ? "" : dr.name })
    })
      .then(function (r) { return r.json().then(function (d) { return { status: r.status, d: d }; }); })
      .then(function (res) {
        var d = res.d || {};
        if (res.status !== 200 || d.ok === false) {
          _opsMsg(d.message || d.error || "加入失败", "error");
          return null;
        }
        return loadPosition();
      })
      .catch(function () { _opsMsg("网络错误，加入失败", "error"); return null; })
      .then(function (v) { _opsBusy = false; if (btn) btn.disabled = false; return v; });
  }

  // 幂等：重复 init 会把 keydown/resize 绑两遍
  function init(opts) {
    if (_inited) return;
    _inited = true;
    _opts = opts || {};

    drChart = echarts.init(document.getElementById("dr-chart"));
    var mask = document.getElementById("dr-mask");
    mask.addEventListener("click", closeDrawer);
    document.getElementById("dr-close").addEventListener("click", closeDrawer);
    document.getElementById("dr-period").addEventListener("change", function () {
      dr.period = this.value;
      syncDrZxt();
      loadStockChart();
    });
    document.getElementById("dr-date").addEventListener("change", function () {
      dr.date = this.value;
      loadStockChart();
    });
    ["dr-i-vol", "dr-i-macd", "dr-i-kdj"].forEach(function (id) {
      var el = document.getElementById(id);
      el.addEventListener("change", function () {
        el.parentNode.classList.toggle("on", el.checked);
        // 指标开关只改布局，不必重新取数
        renderStockChart(dr.last);
      });
    });
    // K / D：KDJ 面板里按需显示（默认只画 J）
    ["dr-i-k", "dr-i-d"].forEach(function (id) {
      var el = document.getElementById(id);
      el.addEventListener("change", function () {
        el.parentNode.classList.toggle("on", el.checked);
        renderStockChart(dr.last);
      });
    });
    // 知行趋势线：数据在后端算（通达信公式），所以开关变化要**重新取数**，
    // 不像 MACD/KDJ 那样只重画
    document.getElementById("dr-i-zxt").addEventListener("change", function () {
      this.parentNode.classList.toggle("on", this.checked);
      loadStockChart();
    });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape") closeDrawer();
    });
    window.addEventListener("resize", function () {
      if (!drChart) return;
      // 窗口高度变了 → 基准高度要**重新量**：先撤掉固定高度回到 flex:1，
      // 量完再由 drGrids 重新定（否则主图倍数会按旧基准算）
      var box = document.getElementById("dr-chart");
      if (box) { box.style.height = ""; box.style.flex = ""; }
      drBaseH = 0;
      var drw = document.getElementById("drawer");
      if (dr.last && drw && drw.classList.contains("open")) renderStockChart(dr.last);
      else drChart.resize({ silent: true });
      // 侧栏里的主力资金连续曲线（每日 / 累计）也跟着窗口尺寸走
      if (window.StockFlow) window.StockFlow.resize();
    });

    // ---- 登记操作条 ----
    var dateEl = _el("ops-date");
    if (dateEl && !dateEl.value) dateEl.value = _todayStr();
    var submitBtn = _el("ops-submit");
    if (submitBtn) {
      submitBtn.addEventListener("click", function () {
        var q = _el("ops-qty"), pr = _el("ops-price");
        var qv = q ? q.value.trim() : "";
        var pv = pr ? pr.value.trim() : "";
        if (!qv || !pv) { _opsMsg("数量和价格都要填", "error"); return; }
        submitOp({
          code: dr.code,
          date: dateEl ? dateEl.value : _todayStr(),
          side: _el("ops-side") ? _el("ops-side").value : "buy",
          qty: Number(qv),
          price: Number(pv)
        }).then(function (d) {
          if (d) { if (q) q.value = ""; if (pr) pr.value = ""; }
        });
      });
    }
    var addBtn = _el("ops-add-btn");
    if (addBtn) addBtn.addEventListener("click", addToWatchlist);
    // 提醒勾选框用事件委托（checkbox 是 _renderRemindTypes 动态渲染的）
    var rgrid = _el("remind-grid");
    if (rgrid) {
      rgrid.addEventListener("change", function (e) {
        var t = e.target;
        if (!t || !t.getAttribute || !t.getAttribute("data-rtype")) return;
        submitRemind();
      });
    }
    // 提醒类型元数据只拉一次（init 有 _inited 幂等守卫，不会重复绑事件/重复请求）
    loadRemindTypes();
    // 撤销按钮用事件委托（列表是动态渲染的）
    var listBox = _el("ops-list");
    if (listBox) {
      listBox.addEventListener("click", function (e) {
        var t = e.target;
        if (!t || !t.classList || !t.classList.contains("op-del")) return;
        var opId = t.getAttribute("data-op-id");
        if (opId) removeOp(opId);
      });
    }
    // 支持 ?code=600519.SH[&period=minute][&date=2026-12-01][&name=贵州茅台] 直达某只标的
    // （name 由 toast 点击跳转带入 —— 自选页没有 drSummary，不传 name 时侧栏标题会是 "--"）
    var qc = "", qp = "", qd = "", qn = "";
    try {
      var q = new URLSearchParams(location.search);
      qc = q.get("code") || "";
      qp = q.get("period") || "";
      qd = q.get("date") || "";
      qn = q.get("name") || "";
    } catch (e) {}
    if (qc) {
      var per = (qp && ["day", "week", "month", "minute"].indexOf(qp) >= 0) ? qp : "day";
      // 一次调用、一次请求 —— 分两次 openDrawer/loadStockChart 会让日K的响应
      // 后到并覆盖分时图
      openDrawer(qc.toUpperCase(), qn, [], [], per, qd);
      fillDrawerMeta();
    }
    // 知行趋势线的可用性要按**最终周期**同步 —— 放在深链接解析之后，
    // 否则 ?period=minute 直达时 dr.period 还是默认值，开关不会置灰
    syncDrZxt();
  }

  // 是不是加密货币（目前只有 BTCUSDT —— 与后端 crypto_source.SUPPORTED 一致）
  function isCryptoCode(c) {
    return (c || "").toUpperCase() === "BTCUSDT";
  }

  // 右上角市场标记：港股显示绿色「港」，ETF 显示琥珀「E」，加密货币蓝色「币」，A股不显示。
  // 判断只看代码后缀/前缀 —— 与自选清单里的 kind 徽章同一套规则。
  function syncDrMarketBadge() {
    var el = document.getElementById("dr-mkt");
    if (!el) return;
    var c = (dr.code || "").toUpperCase();
    // ⚠️ 顺序要紧：纯 6 位数字 = 场外基金（要先判，否则会被 ETF 前缀规则误判）
    var kind = isCryptoCode(c) ? "crypto"
             : c.endsWith(".HK") ? "hk"
             : (/\.OT$/.test(c) || /^\d{6}$/.test(c) ? "fund"
                : (/^(51|52|56|58|15|16|18)/.test(c.split(".")[0]) ? "etf" : ""));
    if (!kind) {
      el.hidden = true;
      el.textContent = "";
      el.className = "dh-mkt";
      return;
    }
    el.hidden = false;
    el.className = "dh-mkt is-" + kind;
    el.textContent = kind === "hk" ? "港"
                   : (kind === "fund" ? "基" : (kind === "crypto" ? "币" : "E"));
    el.title = kind === "hk" ? "港股"
             : (kind === "fund" ? "场外基金"
                : (kind === "crypto" ? "加密货币 · 报价单位 USDT · 7×24 无休市" : "ETF"));
    // 登记表单：加密货币的数量是**小数**（0.05 个 BTC），价格单位是 USDT。
    // 股票那边是 min=1/step=1 —— 不改的话浏览器会直接拦掉小数数量。
    var q = _el("ops-qty"), p = _el("ops-price");
    if (q) {
      q.min = kind === "crypto" ? "0.00000001" : "1";
      q.step = kind === "crypto" ? "any" : "1";
      q.placeholder = kind === "crypto" ? "数量（个）" : "数量";
      q.title = kind === "crypto" ? "操作数量（单位：个 BTC，最多 8 位小数）" : "操作数量";
    }
    if (p) {
      p.step = kind === "crypto" ? "any" : "0.001";
      p.placeholder = kind === "crypto" ? "价格(USDT)" : "价格";
      p.title = kind === "crypto" ? "操作价格（单位：USDT）" : "操作价格";
    }
  }

  function openDrawer(code, name, tags, reasons, period, date) {
    dr.code = code;
    dr.name = name || "--";
    dr.tags = tags || [];
    dr.reasons = reasons || [];
    dr.period = period || "day";
    dr.date = date || "";
    // 换了标的 → 上一只的 K 线数据立即作废（否则持仓/区间回来重绘时
    // 会拿 dr.last 把**上一只的图**重新画出来）
    dr.last = null;
    drLastSource = "";
    // 换了标的 → 旧持仓不能留着（否则成本线会画错标的）
    drPos = null;
    _remindMsg("", "");          // 上一只的保存提示不能残留
    _syncOpsUi();                // 内部会调 _syncRemindUi() 复位勾选
    _renderOpsList();
    // 周期变了，知行趋势线的可用性要跟着变
    // （从分时点表格行进来时 dr.period 变回 day，开关要重新可用）
    syncDrZxt();
    document.getElementById("dr-name").textContent = dr.name;
    document.getElementById("dr-code").textContent = code;
    syncDrMarketBadge();
    document.getElementById("dr-period").value = dr.period;
    document.getElementById("dr-date").style.display = "none";
    document.getElementById("dr-tags").innerHTML = renderMethodTags(
      dr.tags, (drSummary && drSummary.methods) || []);
    document.getElementById("dr-foot").innerHTML = dr.reasons.map(esc).join("<br>");
    var d = document.getElementById("drawer");
    d.classList.add("open");
    d.setAttribute("aria-hidden", "false");
    drChart.resize({ silent: true });
    loadStockChart();
    loadPosition();     // 与 K 线请求并行，到达顺序不定 —— 两边都覆盖
    loadDrFlow(code);   // 主力资金连续曲线（每日 / 累计）
    // 名称/标签可能要从汇总表补（?code= 直达时汇总还没到）
    fillDrawerMeta();
  }

  // ---------- 主力资金连续曲线（每日 / 累计，2026-12-20 用户要求）----------
  // 只画当前这一只；颜色优先用自选页算好的全表（StockFlow.colorOf），保证与页面底部那块同色。
  var drFlowSeq = 0;

  function loadDrFlow(code) {
    var box = document.getElementById("dr-flow");
    if (!box) return;
    var meta = document.getElementById("dr-flow-meta");
    var seq = ++drFlowSeq;
    if (!window.StockFlow) { box.hidden = true; return; }
    // 港股 / 加密货币 / 场外基金没有东财主力资金数据
    if (!/^\d{6}(\.(SH|SZ|BJ))?$/i.test(code || "")) { box.hidden = true; return; }
    box.hidden = false;
    // 换标的：先把上一只的曲线清掉，别让"新标题 + 旧图"停留
    window.StockFlow.clear("dr-flow-daily", "dr-flow-cum");
    meta.textContent = "加载中…";
    fetch("/api/em/stock-daily?codes=" + encodeURIComponent(code), { cache: "no-store" })
      .then(function (r) { return r.json(); })
      .then(function (o) {
        if (seq !== drFlowSeq) return;
        if (!o || o.ok !== true) throw new Error((o && o.message) || "取数失败");
        var d = o.data || {};
        var st = (d.stocks || [])[0];
        if (!st) { meta.textContent = "该标的无主力资金数据"; return; }
        window.StockFlow.drawPair({
          dailyId: "dr-flow-daily", cumId: "dr-flow-cum", dates: d.dates || [],
          items: [{ name: dr.name, color: window.StockFlow.colorOf(code) || st.color,
                    values: st.values }]
        });
        meta.textContent = (d.dates && d.dates.length ? d.dates[d.dates.length - 1] : "--") +
          " · " + (d.dates || []).length + " 个交易日";
      })
      .catch(function (e) {
        if (seq !== drFlowSeq) return;
        meta.textContent = "加载失败：" + ((e && e.message) || "网络错误");
      });
  }

  function closeDrawer() {
    var d = document.getElementById("drawer");
    d.classList.remove("open");
    d.setAttribute("aria-hidden", "true");
  }

  var DR_PERIOD_TEXT = { day: "日 K", week: "周 K", month: "月 K", minute: "分时" };

  // 图表区占位符：清掉旧 K 线并覆盖一层提示（加载中 / 失败 / 无数据）。
  // 目的：打开新标的后**绝不显示上一只的 K 线**；加载慢时看到的是目标标的的提示。
  function _showDrPlaceholder(text, isError) {
    if (drChart) drChart.clear();
    var box = document.getElementById("dr-loading");
    if (!box) return;
    var spin = document.getElementById("dr-loading-spin");
    var txt = document.getElementById("dr-loading-text");
    if (spin) spin.style.display = isError ? "none" : "";
    if (txt) txt.textContent = text;
    box.classList.toggle("is-error", !!isError);
    box.hidden = false;
  }

  function showDrLoading() {
    // 上一只的图可能把 #dr-chart 撑成了固定像素高度（drGrids）——
    // 先撤回 flex:1，占位符才能居中在可视区域，而不是旧图高度中间
    var el = document.getElementById("dr-chart");
    if (el) { el.style.height = ""; el.style.flex = ""; }
    drBaseH = 0;
    if (drChart) drChart.resize({ silent: true });
    var nm = (dr.name && dr.name !== "--") ? (dr.name + " ") : "";
    _showDrPlaceholder("正在加载 " + nm + dr.code + " · " +
                       (DR_PERIOD_TEXT[dr.period] || dr.period) + "…", false);
  }

  function hideDrLoading() {
    var box = document.getElementById("dr-loading");
    if (box) box.hidden = true;
  }

  function loadStockChart() {
    if (!dr.code) return;
    // 请求序号 —— 快速切换周期时，先发的请求可能后到，
    // 不加这道闸会把**日K的响应画成分时图**（实测踩到：图整个是空的）
    var seq = ++drSeq;
    // 记下这次请求的目标：回来时标的/周期必须都还对得上
    var code = dr.code, period = dr.period;
    // 切标的/周期时取消上一次还没回来的请求（省得它占着连接/后端资源）
    if (drAbort) { try { drAbort.abort(); } catch (e) {} drAbort = null; }
    // 旧数据立即作废 —— 持仓/区间数据随后到达时会调 renderStockChart(dr.last)，
    // 不清就会把**上一只的 K 线**重新画出来（这就是"先显示上一只"的直接原因）
    dr.last = null;
    drLastSource = "";
    showDrLoading();
    var url = "/api/stock/chart?code=" + encodeURIComponent(code) +
              "&period=" + encodeURIComponent(period);
    // 加密货币 7×24 没有"交易日"概念，分时固定给最近 1000 根 1 分钟线 → 不传 date
    if (period === "minute" && dr.date && !isCryptoCode(code)) {
      url += "&date=" + encodeURIComponent(dr.date);
    }
    // 知行趋势线：勾选了才让后端算（走通达信公式，多一次 TQ 调用）。
    // 分时不支持 —— 分时是新浪分钟线，通达信公式算的是通达信自己的数据。
    var inds = [];
    if (drZxtEnabled()) inds.push("zhixing");
    // 「知行MACD」：MACD 面板开着就要（分时除外 —— 单日序列算 MACD 没意义）
    if (period !== "minute" &&
        document.getElementById("dr-i-macd") &&
        document.getElementById("dr-i-macd").checked) inds.push("macd");
    // 「知砖型图短期」（本地算，不用通达信公式 → 不占 TQ 调用）
    if (period !== "minute") inds.push("brick");
    if (inds.length) url += "&ind=" + inds.join(",");
    document.getElementById("dr-note").textContent = "加载中…";
    var ctl = (typeof AbortController !== "undefined") ? new AbortController() : null;
    drAbort = ctl;
    var timedOut = false;
    var timer = setTimeout(function () {
      timedOut = true;
      if (ctl) { try { ctl.abort(); } catch (e) {} }
    }, DR_LOAD_TIMEOUT_MS);
    fetch(url, { cache: "no-store", signal: ctl ? ctl.signal : undefined })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        clearTimeout(timer);
        if (ctl && drAbort === ctl) drAbort = null;
        if (seq !== drSeq) return;              // 有更新的请求了，丢弃
        if (code !== dr.code || period !== dr.period) return;
        // 响应里的标的/周期也必须与当前目标一致（后端字段兜底）
        if (d && d.code && String(d.code).toUpperCase() !== code.toUpperCase()) return;
        if (d && d.period && d.period !== period) return;
        if (!d || !d.ok) {
          var msg = (d && (d.message || d.error)) || "未知错误";
          document.getElementById("dr-note").textContent = "";
          document.getElementById("dr-foot").innerHTML =
            '<span style="color:var(--down-soft)">加载失败：' +
            esc(msg) + "</span>";
          _showDrPlaceholder("加载失败：" + msg, true);
          return;
        }
        dr.last = d;
        // 后端带回来的名称（深链接打开时汇总里可能没有这只票）
        if (d.name) {
          dr.name = d.name;
          document.getElementById("dr-name").textContent = d.name;
        }
        // 分时日期下拉：后端给出有分时数据的日期列表
        var ds = document.getElementById("dr-date");
        if (period === "minute" && !isCryptoCode(code)) {
          ds.style.display = "";
          var opts = (d.available_dates || []).map(function (x) {
            return '<option value="' + esc(x) + '">' + esc(x) + "</option>";
          }).join("");
          ds.innerHTML = opts;
          if (d.data_date) ds.value = d.data_date;
          dr.date = d.data_date || "";
        } else {
          ds.style.display = "none";
        }
        renderStockChart(d);
      })
      .catch(function (e) {
        clearTimeout(timer);
        if (ctl && drAbort === ctl) drAbort = null;
        if (seq !== drSeq) return;
        // 被新请求取消的旧请求：静默丢弃，不画错误提示
        if (e && e.name === "AbortError" && !timedOut) return;
        // ⚠️ 别把异常吞了（详见 select.html 同处注释）
        if (window.console && console.error) console.error("[drawer] 加载失败", e);
        var msg = timedOut
          ? "加载超时（" + Math.round(DR_LOAD_TIMEOUT_MS / 1000) + " 秒）"
          : "加载失败";
        document.getElementById("dr-note").textContent = msg;
        document.getElementById("dr-foot").innerHTML =
          '<span style="color:var(--down-soft)">' + esc(msg) + "，请重试</span>";
        _showDrPlaceholder(msg + "，请重试", true);
      });
  }

  function renderStockChart(d) {
    if (!d || !drChart) return;
    // 只画当前标的/周期的数据 —— 防止旧响应或残留的 dr.last 画到新标题下面
    if (d.code && dr.code && String(d.code).toUpperCase() !== String(dr.code).toUpperCase()) return;
    if (d.period && dr.period && d.period !== dr.period) return;
    hideDrLoading();
    var bars = d.bars || [];
    // 数据源要**先记下来** —— drPanels() 在算面板时要判断是不是场外基金
    // （场外基金没有成交量面板）。它得读的是"当前这次渲染"的数据源，
    // 所以这里先更新，再调 drPanels()。
    drLastSource = d.source || "";
    // 知行趋势线的图例条：先藏起来，有指标时再显示
    var zlg0 = document.getElementById("dr-zxt-legend");
    if (zlg0) zlg0.style.display = "none";
    // 0AMV 区间图例：bands 为空（watch.html 没调 bands.fetch()，或接口失败）时
    // **必须藏起来** —— 否则图例说有色带、图上却没有，比没有图例更误导。
    var bandLegend = document.querySelector(".drawer-controls .dr-legend:not(#dr-zxt-legend)");
    if (bandLegend) bandLegend.style.display = bands.length ? "" : "none";
    // 周期以**数据自带的**为准，不读全局 dr.period：
    // 勾选/取消指标时重绘的是 dr.last，如果用户刚切过周期、响应还没回来，
    // dr.period 已经是新周期而 dr.last 还是旧数据 —— 拿日 K 数据按分时模式渲染，
    // bars[i].date.slice(11,16) 得到空串 → drTradingIndex("") → NaN → 整张图空白。
    var period = d.period || dr.period;
    var isMin = period === "minute";
    // 加密货币分时：7×24 连续，没有 A 股 09:30–15:00 那套"交易分钟坐标"
    // （0..270、午休压缩）⇒ 走**独立坐标**：category 轴，每根 1 分钟线一格。
    var isCrypto = drLastSource === "binance";
    var isCryptoMin = isMin && isCrypto;
    // value 轴（带 DR_AXIS_LABELS 的分时坐标）只有 A 股分时用
    var valueAxis = isMin && !isCryptoMin;
    var panels = drPanels(period);
    // 分时模式下 MACD/KDJ 画不了 —— 勾选框置灰（但保留用户的选择）
    ["dr-i-macd", "dr-i-kdj"].forEach(function (id) {
      var el = document.getElementById(id);
      el.parentNode.classList.toggle("dr-dim", isMin);
      el.parentNode.title = isMin ? "分时模式不适用（只有一个交易日的序列）" : "";
    });
    // K / D 开关：KDJ 面板没画的时候（KDJ 未勾选 / 分时）就不可用
    var kdjOn = panels.indexOf("kdj") >= 0;
    ["dr-i-k", "dr-i-d"].forEach(function (id) {
      var el = document.getElementById(id);
      el.parentNode.classList.toggle("dr-dim", !kdjOn);
      el.parentNode.title = kdjOn
        ? (id === "dr-i-k" ? "KDJ 的 K 线（默认不画，勾上才显示）"
                           : "KDJ 的 D 线（默认不画，勾上才显示）")
        : "KDJ 没打开，K / D 用不上";
    });
    // 成交量开关：场外基金没有成交量（净值序列 volume 恒为 0）→ 置灰
    var volEl = document.getElementById("dr-i-vol");
    if (volEl) {
      var isFund = drLastSource === "akshare-nav";
      volEl.parentNode.classList.toggle("dr-dim", isFund);
      volEl.parentNode.title = isFund
        ? "场外基金没有成交量（只有净值）" : "";
    }
    var note = [];
    if (d.source) {
      // ⚠️ akshare（港股走这个）以前会落到 else 分支被标成"通达信" —— 港股实际
      //    拿不到 TQ 数据（按需单只下载），标错会误导排查。
      var SRC_LABEL = { sina: "数据源：新浪", tdx: "数据源：通达信",
                        akshare: "数据源：akshare",
                        "akshare-nav": "数据源：akshare 单位净值",
                        binance: "数据源：币安行情镜像" };
      note.push(SRC_LABEL[d.source] || ("数据源：" + d.source));
    }
    if (d.data_date) note.push("截至 " + d.data_date);
    if (d.note) note.push(d.note);
    if (isMin) note.push("分时模式不含 MACD/KDJ");

    if (!bars.length) {
      document.getElementById("dr-note").textContent = note.join(" · ");
      document.getElementById("dr-foot").innerHTML =
        '<span style="color:var(--muted)">该标的暂无数据</span>';
      _showDrPlaceholder("该标的暂无数据", true);
      return;
    }
    document.getElementById("dr-note").textContent = note.join(" · ");

    var grids = drGrids(panels.length);
    var gridCount = panels.length + 1;

    var dates = [], kdata = [], vdata = [], closes = [], vols = [];
    var xIdx = [], priceLine = [], avgLine = [];
    var cumAmt = 0, cumVol = 0;

    if (isCryptoMin) {
      // 加密货币分时：category 轴，x = UTC 的 HH:MM（后端给的 date 带时分）。
      // 币安 klines 不带成交额 → 均价线用「收×量」近似（与 A 股的 额/量 同一用途）。
      var cPrev = d.prev_close;          // 量柱着色的参照：第一根用昨收
      for (var ci = 0; ci < bars.length; ci++) {
        var cb = bars[ci];
        var cv = cb.volume || 0;
        cumAmt += (cb.close || 0) * cv;
        cumVol += cv;
        dates.push((cb.date || "").slice(11, 16));
        priceLine.push(cb.close);
        avgLine.push(cumVol > 0 ? cumAmt / cumVol : null);
        vdata.push({
          value: cv,
          itemStyle: { color: drVolColor(cb.close, cPrev == null ? cb.open : cPrev) }
        });
        cPrev = cb.close;
      }
    } else if (isMin) {
      // 分时：x 用交易分钟坐标（0..270），午休压缩。
      // ⚠️ x 轴是 **value 类型**，series 数据必须是 [x, y] 对 —— 传纯 y 值会被当成 x=0，
      //    线全挤在左边缘（实测踩到）
      var slot = new Array(271);
      var avgSlot = new Array(271);
      var volSlot = new Array(271);
      var volColor = new Array(271);
      var mPrev = d.prev_close;          // 量柱着色的参照：第一根用昨收
      for (var i = 0; i < bars.length; i++) {
        var idx = drTradingIndex(bars[i].date.slice(11, 16));
        if (idx === null) continue;
        var v = bars[i].volume || 0;
        cumAmt += (bars[i].amount || 0);
        cumVol += v;
        slot[idx] = bars[i].close;
        avgSlot[idx] = cumVol > 0 ? cumAmt / cumVol : null;
        volSlot[idx] = v;
        volColor[idx] = drVolColor(bars[i].close,
                                   mPrev == null ? bars[i].open : mPrev);
        mPrev = bars[i].close;
      }
      for (var k = 0; k < 271; k++) {
        dates.push(k);
        priceLine.push(slot[k] === undefined ? null : [k, slot[k]]);
        avgLine.push(avgSlot[k] === undefined ? null : [k, avgSlot[k]]);
        vdata.push(volSlot[k] === undefined ? null : {
          value: [k, volSlot[k]],
          itemStyle: { color: volColor[k] }
        });
      }
    } else {
      bars.forEach(function (b) {
        dates.push(b.date);
        kdata.push([b.open, b.close, b.low, b.high]);
        closes.push(b.close);
        // 量柱按通达信口径逐根上色：阳线红 / 阴线绿
        vdata.push({
          value: b.volume,
          itemStyle: { color: drVolColor(b.close, b.open) }
        });
      });
    }

    // ---- 指标 ----
    var macd = null, kdj = null, brick = null;
    if (!isMin) {
      // 「知砖型图短期」（后端本地算，与通达信逐根一致）
      if (panels.indexOf("brick") >= 0) {
        brick = pickBrick(dr.last && dr.last.brick);
      }
      // MACD：后端给的「知行MACD」（通达信公式）优先，拿不到回落本地算
      if (panels.indexOf("macd") >= 0) {
        macd = pickMacd(dr.last && dr.last.macd, closes);
        var nsig = (macd.signals || []).length;
        note.push("MACD：" + macd.source +
                  (nsig ? "（知行信号 " + nsig + " 个：蓝=零轴上穿 / 亮绿=零轴下穿）"
                        : ""));
        document.getElementById("dr-note").textContent = note.join(" · ");
      }
      if (panels.indexOf("kdj") >= 0) kdj = calcKDJ(bars, 9, 3, 3);
    }

    // ---- 坐标轴 ----
    var xAxis = [], yAxis = [], series = [];
    var axisLabelFmt = valueAxis
      ? function (v) { return DR_AXIS_LABELS[v] || ""; }
      : null;

    xAxis.push({
      type: valueAxis ? "value" : "category",
      data: dates,
      gridIndex: 0,
      min: valueAxis ? 0 : undefined,
      max: valueAxis ? 270 : undefined,
      interval: valueAxis ? 30 : undefined,
      boundaryGap: !valueAxis,
      axisLabel: valueAxis
        ? { color: COLOR_MUTED, fontSize: 10, formatter: axisLabelFmt }
        : (isCryptoMin
            ? { color: COLOR_MUTED, fontSize: 10 }   // 1000 根自动抽稀，只显示 UTC 时分
            : { show: false }),
      axisLine: { lineStyle: { color: COLOR_AXIS } },
      axisTick: { show: false },
      splitLine: { show: false },
      axisPointer: { type: "line", label: { show: false } }
    });
    // 下面每个指标格一份 x 轴；日期标签放最后一格
    for (var g = 1; g < gridCount; g++) {
      xAxis.push({
        type: valueAxis ? "value" : "category",
        data: dates,
        gridIndex: g,
        min: valueAxis ? 0 : undefined,
        max: valueAxis ? 270 : undefined,
        interval: valueAxis ? 30 : undefined,
        boundaryGap: !valueAxis,
        axisLabel: (g === gridCount - 1 && !isMin)
          ? { color: COLOR_MUTED, fontSize: 10 }
          : { show: false },
        axisLine: { lineStyle: { color: COLOR_AXIS } },
        axisTick: { show: false },
        splitLine: { show: false },
        axisPointer: { label: { show: false } }
      });
    }

    yAxis.push({
      scale: true, gridIndex: 0,
      name: drLastSource === "akshare-nav" ? "净值" : (isCrypto ? "价格(USDT)" : "价格"),
      nameTextStyle: { color: COLOR_MUTED, fontSize: 10, align: "left", verticalAlign: "bottom" },
      nameGap: 6,
      axisLabel: { color: COLOR_MUTED, fontSize: 10 },
      splitLine: { lineStyle: { color: COLOR_AXIS } }
    });

    // ---- 主图 ----
    if (isMin) {
      series.push({
        name: "价格", type: "line", data: priceLine, xAxisIndex: 0, yAxisIndex: 0,
        symbol: "none", showSymbol: false, z: 3,
        lineStyle: { width: 1.3, color: COLOR_UP },
        itemStyle: { color: COLOR_UP }
      });
      series.push({
        name: "均价", type: "line", data: avgLine, xAxisIndex: 0, yAxisIndex: 0,
        symbol: "none", showSymbol: false, z: 4,
        lineStyle: { width: 1.1, color: "#b8841c" },
        itemStyle: { color: "#b8841c" }
      });
      // 昨收基准线
      if (d.prev_close) {
        // ⚠️ 昨收常常在自动范围之外（图上就看不到基准线）。
        //    不能用 yAxis.min/max 把它框进来 —— ECharts 在 scale:true 下用显式
        //    min/max 会退化出一条 999999999 的刻度（实测踩到）。
        //    改用一个**全透明**的 series 顶两个点，让自动范围把昨收算进去。
        series.push({
          name: "昨收基准", type: "line", xAxisIndex: 0, yAxisIndex: 0,
          data: isCryptoMin
            ? new Array(dates.length).fill(d.prev_close)
            : [[0, d.prev_close], [270, d.prev_close]],
          symbol: "none", showSymbol: false, silent: true,
          lineStyle: { opacity: 0 }, itemStyle: { opacity: 0 }, z: 1
        });
        series.push({
          name: "昨收", type: "line", data: [], xAxisIndex: 0, yAxisIndex: 0,
          z: 2, silent: true, symbol: "none", showSymbol: false,
          markLine: {
            silent: true, symbol: "none",
            lineStyle: { color: COLOR_MUTED, type: "dashed", width: 1 },
            label: { formatter: "昨收 " + d.prev_close, color: COLOR_MUTED, fontSize: 10 },
            data: [{ yAxis: d.prev_close }]
          }
        });
      }
    } else if (drLastSource === "akshare-nav") {
      // ---- 场外基金：画**净值折线**，不是蜡烛图 ----
      // 场外基金没有开/高/低/收，只有单位净值。蜡烛图会画成满屏十字星
      // （high==low==|open-close|），完全没法看 —— 折线才是净值走势该有的样子。
      series.push({
        name: dr.name || "净值", type: "line", data: closes,
        xAxisIndex: 0, yAxisIndex: 0, z: 3,
        symbol: "none", showSymbol: false,
        lineStyle: { width: 1.6, color: COLOR_UP },
        itemStyle: { color: COLOR_UP },
        areaStyle: { color: "rgba(246, 70, 93, .08)" }
      });
    } else {
      series.push({
        // K 线本体占格宽 70%：放大后约留 ~4px 缝隙（TradingView 的紧凑观感）
        name: dr.name, type: "candlestick", data: kdata, xAxisIndex: 0, yAxisIndex: 0, z: 3,
        barWidth: "70%",
        itemStyle: {
          color: COLOR_UP, color0: COLOR_DOWN,
          borderColor: COLOR_UP, borderColor0: COLOR_DOWN
        }
      });
      // ---- 知行趋势线（通达信自定义公式「知行趋势线-ZG」）----
      // 两根线：知行短期趋势线 / 知行多空线。叠加在主图 K 线上（价格刻度，
      // 同一个 y 轴），z:5 压在 K 线(z:3)之上。公式在通达信里标的是"主图叠加"。
      // 后端已把长度对齐到 bars（末尾对齐），这里直接用。
      if (d.indicator && d.indicator.lines) {
        // 侧栏没有 series 图例 —— 用图例条标出这两根线是什么颜色
        var zlg = document.getElementById("dr-zxt-legend");
        if (zlg) zlg.style.display = "";
        d.indicator.lines.forEach(function (ln, i) {
          if (!ln || !ln.values || !ln.values.length) return;
          var st = zxtStyle(ln.name, i);
          series.push({
            name: ln.name, type: "line", xAxisIndex: 0, yAxisIndex: 0,
            data: ln.values, symbol: "none", showSymbol: false, z: 5,
            lineStyle: { width: st.width, color: st.color },
            itemStyle: { color: st.color },
            // endLabel 只给第一条：两根线末端常常挨得很近，两个标签会叠成一团。
            // 侧栏没有 series 图例，靠下面的图例条区分（index 图有 legend）。
            endLabel: {
              show: i === 0, formatter: "{a}", color: st.color, fontSize: 10, distance: 2
            }
          });
        });
      }
      // ---- 0AMV 多/空区间背景色（与大盘概览同一套区间）----
      // 区间是**大盘级**信号，个股用同一套日期区间。
      // 独立成一个 series 且 z 压到 K 线下面（z:3）——
      // 挂在 candlestick 上会画在 K 线**之上**，窄区间会把最后一两根糊住。
      if (bands.length) {
        var areas = buildMarkArea(dates, period);
        if (areas.length) {
          series.push({
            name: "区间", type: "line", data: [], z: 1, silent: true,
            xAxisIndex: 0, yAxisIndex: 0, symbol: "none", showSymbol: false,
            markArea: { silent: true, data: areas }
          });
        }
      }
    }

    // ---- 成本线（自选持仓的移动加权平均成本）----
    // ⚠️ 主图 yAxis 是 scale:true 且**无 min/max** —— 用显式 min/max 会退化出
    //    999999999 的刻度（实测踩到，见上面「昨收基准」那段注释）。
    //    必须用「全透明 series 把值顶进自动范围」+「data:[] 的 markLine series」两条。
    //
    // ⚠️ x 轴类型分两种：分时是 **value 轴** → [[0,c],[270,c]]；
    //    K 线是 **category 轴**（dates）→ 与 dates 等长的纯值数组。
    //
    // ⚠️ sane 护栏：成本价远离现价（手滑填错）时，透明 series 会把整张 K 线
    //    压成一条线。只在合理范围内才拉伸坐标轴。
    if (drPos && drPos.in_watchlist && drPos.qty > 0 && drPos.cost > 0) {
      var cost = drPos.cost;
      var lo = Infinity, hi = -Infinity;
      bars.forEach(function (b) {
        if (b.low != null && b.low < lo) lo = b.low;
        if (b.high != null && b.high > hi) hi = b.high;
      });
      var sane = isFinite(lo) && isFinite(hi) && cost >= lo * 0.2 && cost <= hi * 5;
      if (sane) {
        series.push({
          name: "成本基准", type: "line", xAxisIndex: 0, yAxisIndex: 0,
          data: valueAxis ? [[0, cost], [270, cost]] : new Array(dates.length).fill(cost),
          symbol: "none", showSymbol: false, silent: true,
          lineStyle: { opacity: 0 }, itemStyle: { opacity: 0 }, z: 1
        });
      }
      series.push({
        name: "成本", type: "line", data: [], xAxisIndex: 0, yAxisIndex: 0,
        z: 2, silent: true, symbol: "none", showSymbol: false,
        markLine: {
          silent: true, symbol: "none",
          lineStyle: { color: COST_COLOR, type: "solid", width: 1.4 },
          label: { formatter: "成本 " + cost.toFixed(3), color: COST_COLOR, fontSize: 10 },
          data: [{ yAxis: cost }]
        }
      });
      if (!sane) {
        note.push("成本价 " + cost.toFixed(3) + " 远离当前价格区间，未拉伸坐标轴");
        document.getElementById("dr-note").textContent = note.join(" · ");
      }
    }

    // ---- 指标格 ----
    panels.forEach(function (p, idx) {
      var gi = idx + 1;
      if (p === "vol") {
        yAxis.push({
          scale: true, gridIndex: gi, name: "量", splitNumber: 2,
          nameTextStyle: { color: COLOR_MUTED, fontSize: 10, align: "left", verticalAlign: "bottom" },
          nameGap: 6,
          axisLabel: { color: COLOR_MUTED, fontSize: 10, formatter: drVolumeFmt },
          splitLine: { show: false }
        });
        series.push({
          name: "成交量", type: "bar", xAxisIndex: gi, yAxisIndex: gi, data: vdata
          // ⚠️ 不设 series 级 itemStyle —— 颜色在每根数据项上（阳线红 / 阴线绿），
          //    设了会被 ECharts 当成默认色盖住数据项自己的颜色。
        });
      } else if (p === "brick") {
        yAxis.push({
          scale: true, gridIndex: gi, name: "砖型图", splitNumber: 2,
          nameTextStyle: { color: COLOR_MUTED, fontSize: 10, align: "left", verticalAlign: "bottom" },
          nameGap: 6,
          axisLabel: { color: COLOR_MUTED, fontSize: 10 },
          splitLine: { show: false }
        });
        if (brick) {
          // 砖底（透明）：把柱子垫到 min(砖型图, 前值)
          series.push({
            name: "砖底", type: "bar", xAxisIndex: gi, yAxisIndex: gi,
            data: brick.base, stack: "brick", barMaxWidth: 8,
            itemStyle: { color: "transparent" }, silent: true, z: 2
          });
          // 实心砖：红（上升）/ 绿（下降）
          series.push({
            name: "砖", type: "bar", xAxisIndex: gi, yAxisIndex: gi,
            data: brick.solid, stack: "brick", barMaxWidth: 8, z: 3,
            itemStyle: {
              color: function (prm) {
                var k = (brick.kind || [])[prm.dataIndex];
                return k === 3 ? COLOR_DOWN : COLOR_UP;
              }
            }
          });
          // 空心砖：红色描边（通达信 STICKLINE 的 empty=1）
          series.push({
            name: "砖(空心)", type: "bar", xAxisIndex: gi, yAxisIndex: gi,
            data: brick.hollow, stack: "brick", barMaxWidth: 8, z: 4,
            itemStyle: { color: "transparent", borderColor: COLOR_UP, borderWidth: 1 }
          });
          // ⚠️ **不画「砖型图」主线**：通达信源码里 `砖型图:=IF(...)` 用的是 `:=`
          //    （赋值、不输出），副图上**只有三条 STICKLINE 的砖块**，没有线。
          //    之前多画了一条红色折线，与通达信不一致（用户 2026-12-10 要求去掉）。
        }
      } else if (p === "macd") {
        yAxis.push({
          scale: true, gridIndex: gi, name: "MACD", splitNumber: 2,
          nameTextStyle: { color: COLOR_MUTED, fontSize: 10, align: "left", verticalAlign: "bottom" },
          nameGap: 6,
          axisLabel: { color: COLOR_MUTED, fontSize: 10 },
          splitLine: { show: false }
        });
        series.push({
          name: "MACD", type: "bar", xAxisIndex: gi, yAxisIndex: gi, data: macd.hist,
          barMaxWidth: 6,
          itemStyle: {
            color: function (prm) {
              var v = prm.value;
              return (v === null || v === undefined || v >= 0) ? COLOR_UP : COLOR_DOWN;
            }
          }
        });
        // 知行信号：照搬通达信 STICKLINE(cond, 0, MACD, 3, 0) ——
        // **宽度 3（比普通 MACD 柱宽一档）** + 按**零轴穿越方向**上色
        // （源码：上穿=COLOR0000FF 蓝 / 下穿=COLORLIGREEN 亮绿）。
        // barGap:"-100%" 让它**叠在** MACD 柱上（不是并排成两根）。
        if (macd.signalBars && macd.signalBars.some(function (x) { return x !== null; })) {
          series.push({
            name: "知行信号", type: "bar", xAxisIndex: gi, yAxisIndex: gi,
            data: macd.signalBars, barMaxWidth: 13, barGap: "-100%", z: 3,
            itemStyle: {
              color: function (prm) {
                var s = macdSignalAt(macd.signals, prm.dataIndex);
                if (!s) return "transparent";
                return s.kind === "up" ? MACD_SIGNAL_UP_COLOR : MACD_SIGNAL_DOWN_COLOR;
              }
            }
          });
        }
        series.push({
          name: "DIF", type: "line", xAxisIndex: gi, yAxisIndex: gi, data: macd.dif,
          symbol: "none", showSymbol: false, lineStyle: { width: 1.2, color: "#b8841c" },
          itemStyle: { color: "#b8841c" },
          endLabel: { show: true, formatter: "{a}", color: "#b8841c", fontSize: 10, distance: 2 }
        });
        series.push({
          name: "DEA", type: "line", xAxisIndex: gi, yAxisIndex: gi, data: macd.dea,
          symbol: "none", showSymbol: false, lineStyle: { width: 1.2, color: "#4a90e2" },
          itemStyle: { color: "#4a90e2" },
          endLabel: { show: true, formatter: "{a}", color: "#4a90e2", fontSize: 10, distance: 2 }
        });
      } else if (p === "kdj") {
        yAxis.push({
          scale: true, gridIndex: gi, name: "KDJ", splitNumber: 3,
          nameTextStyle: { color: COLOR_MUTED, fontSize: 10, align: "left", verticalAlign: "bottom" },
          nameGap: 6,
          axisLabel: { color: COLOR_MUTED, fontSize: 10 },
          splitLine: { show: false }
        });
        // KDJ：**默认只画 J**，K / D 要勾上面的 K / D 开关才画
        // （大盘图那边等价的是点图例里的 K / D）
        if (document.getElementById("dr-i-k").checked) {
          series.push({
            name: "K", type: "line", xAxisIndex: gi, yAxisIndex: gi, data: kdj.K,
            symbol: "none", showSymbol: false, lineStyle: { width: 1.2, color: "#2f9fb2" },
            itemStyle: { color: "#2f9fb2" },
            endLabel: { show: true, formatter: "{a}", color: "#2f9fb2", fontSize: 10, distance: 2 }
          });
        }
        if (document.getElementById("dr-i-d").checked) {
          series.push({
            name: "D", type: "line", xAxisIndex: gi, yAxisIndex: gi, data: kdj.D,
            symbol: "none", showSymbol: false, lineStyle: { width: 1.2, color: "#d9629f" },
            itemStyle: { color: "#4a90e2" },
            endLabel: { show: true, formatter: "{a}", color: "#4a90e2", fontSize: 10, distance: 2 }
          });
        }
        series.push({
          name: "J", type: "line", xAxisIndex: gi, yAxisIndex: gi, data: kdj.J,
          symbol: "none", showSymbol: false, lineStyle: { width: 1.2, color: "#c96a2e" },
          itemStyle: { color: "#c96a2e" },
          endLabel: { show: true, formatter: "{a}", color: "#c96a2e", fontSize: 10, distance: 2 }
        });
      }
    });

    drChart.setOption({
      animation: false,
      backgroundColor: "transparent",
      grid: grids,
      xAxis: xAxis,
      yAxis: yAxis,
      axisPointer: { link: [{ xAxisIndex: "all" }], label: { backgroundColor: "#2b3245" } },
      tooltip: {
        trigger: "axis",
        axisPointer: { type: "cross" },
        backgroundColor: "rgba(20,24,35,.95)",
        borderColor: "rgba(255,255,255,.12)",
        textStyle: { color: "#e6e9f0", fontSize: 11 }
      },
      dataZoom: [],
      series: series
    }, true);

    // dataZoom 要等 option 设置完才知道有几个轴
    var zoomIdx = [];
    for (var z = 0; z < gridCount; z++) zoomIdx.push(z);
    // 日/周/月 K：按**像素间距**限制最大放大倍数（参考 lightweight-charts 的
    // maxBarSpacing）。否则拖到只剩几根时一根 K 线会占满一百多像素。
    // 分时 / 加密货币分时的 x 轴是 value 型，不能套这个限制。
    var canLimitZoom = !isMin && !isCryptoMin;
    var minSpan = Math.min(klineMinSpan(), Math.max(1, dates.length));
    var insideZoom = { type: "inside", xAxisIndex: zoomIdx,
                       start: isMin ? 0 : 60, end: 100 };
    var sliderZoom = { type: "slider", xAxisIndex: zoomIdx, bottom: 4, height: 16,
                       borderColor: COLOR_AXIS, backgroundColor: "transparent",
                       textStyle: { color: COLOR_MUTED, fontSize: 10 } };
    if (canLimitZoom) {
      insideZoom.minValueSpan = minSpan;
      sliderZoom.minValueSpan = minSpan;
    }
    drChart.setOption({ dataZoom: [insideZoom, sliderZoom] });
  }

  // ============================================================
  // 对外接口
  // ============================================================
  global.StockDrawer = {
    version: 1,

    // ---------- 生命周期 ----------
    mount: mount,              // 幂等注入 #drawer DOM
    init: init,                // 幂等：建图表 + 绑事件
    open: openDrawer,
    close: closeDrawer,
    reload: loadStockChart,    // 重新取数
    redraw: function () { renderStockChart(dr.last); },   // 只重画，不取数
    current: function () { return dr; },

    // ---------- 选股页专用注入 ----------
    // 灌入 /api/select/summary 的响应，供 fillDrawerMeta 补名称/标签/理由。
    // watch.html 不调 → drSummary 恒 null → fillDrawerMeta 首行直接 return（天然安全）。
    setSummary: function (d) { drSummary = d; },

    // ---------- 自选持仓 / 登记操作 ----------
    position: {
      get: function () { return drPos; },
      set: setPosition,
      load: loadPosition
    },
    ops: { submit: submitOp, remove: removeOp, add: addToWatchlist },

    // ---------- 0AMV 区间 ----------
    // 只读 getter：select.html 的 loadBands 同步拷回自己的同名变量
    bands: {
      fetch: fetchBands,
      set: setBands,
      buildMarkArea: buildMarkArea,
      get bands() { return bands; },
      get state() { return state; },
      get latest() { return latest; },
      get stateDays() { return stateDays; },
      get dailyMap() { return dailyMap; },
      get bandMap() { return bandMap; }
    },

    // ---------- 共享纯函数 / 常量（select.html 走别名块接回） ----------
    util: {
      esc: esc, fmtDate: fmtDate, nextDateStr: nextDateStr,
      emaWithNull: emaWithNull, r2: r2, calcMACD: calcMACD, calcKDJ: calcKDJ,
      // 「知行MACD」相关（select.html 复用）
      pickMacd: pickMacd, macdSignalAt: macdSignalAt,
      pickBrick: pickBrick,
      drVolColor: drVolColor,
      MACD_SIGNAL_UP_COLOR: MACD_SIGNAL_UP_COLOR,
      MACD_SIGNAL_DOWN_COLOR: MACD_SIGNAL_DOWN_COLOR,
      periodOffset: periodOffset, toDateNums: toDateNums,
      lowerBound: lowerBound, upperBound: upperBound, bandRange: bandRange,
      buildLookups: buildLookups, zxtStyle: zxtStyle,
      methodColor: methodColor, methodTagStyle: methodTagStyle,
      renderMethodTags: renderMethodTags, drMethodLabel: drMethodLabel
    },
    colors: {
      SHORT: COLOR_SHORT, LONG: COLOR_LONG,
      SHORT_STRONG: COLOR_SHORT_STRONG, LONG_STRONG: COLOR_LONG_STRONG,
      UP: COLOR_UP, DOWN: COLOR_DOWN, MUTED: COLOR_MUTED, AXIS: COLOR_AXIS,
      COST: COST_COLOR
    },
    series: { SERIES: SERIES, SERIES_OTHER: SERIES_OTHER, METHOD_COLORS: METHOD_COLORS }
  };
})(window);
