/* ============================================================
   自选动态 —— 各自选标的的当日（或前一有效交易日）分时涨跌幅
   ============================================================
   样式模仿「主力资金 Top20 实时动态」：每只标的**一条线**（相对昨收的涨跌幅 %），
   右侧竖排图例（名称 + 代码），横轴 09:30–16:00，11:30 标「午间休市」。

   配色：**红 = 当前上涨 / 绿 = 当前下跌**（红绿在本项目里归涨跌语义），
   同一侧用色相 + 明度错开；图例文字是二级编码，悬停会单独高亮一条线。

   数据：`GET /api/watchlist/dynamics`（服务端 60s 缓存）；本页最多每 60s 拉一次，
   自选清单结构变了（加/删标的）立刻重拉。取数失败时保留上一版画面并标红。
   ============================================================ */
(function () {
  "use strict";

  var UP = "#f6465d", DOWN = "#2ebd85", MUTED = "#8b94a7";
  var AXIS = "rgba(255,255,255,.10)", GRID = "rgba(255,255,255,.05)";
  var TOOLTIP_BG = "rgba(18,23,34,.94)";
  var REFRESH_MS = 60000;

  // 横轴：09:30–11:30 + 13:00–16:10（A股 15:00 收工；港股收盘竞价到 16:08）
  var TICKS = [], TICK_INDEX = {};
  (function () {
    function hhmm(m) {
      var h = Math.floor(m / 60), mi = m % 60;
      return (h < 10 ? "0" : "") + h + ":" + (mi < 10 ? "0" : "") + mi;
    }
    for (var m = 570; m <= 690; m++) TICKS.push(hhmm(m));
    for (var n = 780; n <= 970; n++) TICKS.push(hhmm(n));   // 到 16:10（港股收盘竞价）
    TICKS.forEach(function (t, i) { TICK_INDEX[t] = i; });
  })();
  var LUNCH_INDEX = 120;   // 11:30

  var chart = null, lastFetch = 0, busy = false;

  function $(id) { return document.getElementById(id); }
  function esc(s) {
    return String(s === null || s === undefined ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }
  // 时间一律显示北京时间（看板整体口径）
  function fmtClock(epochSec) {
    if (!epochSec) return "--";
    return new Date((epochSec + 8 * 3600) * 1000).toISOString().slice(11, 19);
  }

  // 同一侧多条线要互相分得开：色相铺开 + 相邻明度错开
  function palette(side, n) {
    var out = [];
    for (var i = 0; i < n; i++) {
      var t = n > 1 ? i / (n - 1) : 0;
      var h = side === "in" ? (330 + t * 90) % 360 : 125 + t * 145;
      var l = 62 - (i % 2) * 15 - (i % 3 === 2 ? 7 : 0);
      out.push("hsl(" + Math.round(h) + ",80%," + l + "%)");
    }
    return out;
  }

  function setMeta(text, isErr) {
    var el = $("wl-dyn-meta");
    if (!el) return;
    el.textContent = text;
    el.classList.toggle("is-err", !!isErr);
  }

  function renderDyn(d) {
    var el = $("wl-dyn-chart");
    if (!el || !window.echarts) return;
    if (!chart) chart = window.echarts.init(el);
    var items = (d.items || []).slice().sort(function (a, b) {
      return (b.last_pct || 0) - (a.last_pct || 0);     // 图例按当前涨跌幅从高到低
    });
    if (!items.length) {
      chart.clear();
      setMeta("自选清单里还没有可画分时的标的", false);
      return;
    }
    var up = items.filter(function (x) { return (x.last_pct || 0) >= 0; });
    var dn = items.filter(function (x) { return (x.last_pct || 0) < 0; });
    var cUp = palette("in", up.length), cDn = palette("out", dn.length);
    var series = [], names = [], total = 0, last = "";
    items.forEach(function (it) {
      var isUp = (it.last_pct || 0) >= 0;
      var color = isUp ? cUp[up.indexOf(it)] : cDn[dn.indexOf(it)];
      var arr = new Array(TICKS.length);
      for (var k = 0; k < arr.length; k++) arr[k] = null;
      (it.points || []).forEach(function (p) {
        var idx = TICK_INDEX[p[0]];
        if (idx !== undefined) arr[idx] = p[1];
        total++;
        if (p[0] > last) last = p[0];
      });
      var name = it.name + " " + it.code;
      names.push(name);
      series.push({
        name: name, type: "line", data: arr,
        showSymbol: false, symbol: "none", connectNulls: true,
        lineStyle: { width: 1.5, color: color },
        itemStyle: { color: color },
        emphasis: { focus: "series", lineStyle: { width: 2.6 } },
        blur: { lineStyle: { opacity: 0.12 } }
      });
    });
    // 午间休市竖线 + 0 轴基准线放在一条**空 series** 上（挂在某只股票身上会随它被图例关掉）
    series.push({
      name: "__mark", type: "line", data: [], silent: true,
      markLine: {
        silent: true, symbol: "none",
        lineStyle: { type: "dashed", color: MUTED, width: 1 },
        label: { color: MUTED, fontSize: 10, position: "end" },
        data: [{ xAxis: LUNCH_INDEX, label: { formatter: "午间休市" } },
               { yAxis: 0, label: { formatter: "0%" } }]
      }
    });
    chart.setOption({
      animation: false,
      backgroundColor: "transparent",
      textStyle: { color: "#e8ecf3", fontSize: 11 },
      grid: { left: 52, right: 150, top: 14, bottom: 44, containLabel: false },
      legend: {
        type: "plain", orient: "vertical", right: 6, top: 10, bottom: 12,
        itemWidth: 14, itemHeight: 8, itemGap: 3,
        textStyle: { color: MUTED, fontSize: 10 },
        data: names
      },
      tooltip: {
        trigger: "axis", confine: true,
        backgroundColor: TOOLTIP_BG, borderColor: AXIS,
        textStyle: { color: "#e8ecf3", fontSize: 11 },
        axisPointer: { type: "line", lineStyle: { color: AXIS } },
        formatter: function (ps) {
          if (!ps || !ps.length) return "";
          var rows = ps.filter(function (p) {
            return p.value !== null && p.value !== undefined;
          }).sort(function (a, b) { return b.value - a.value; });
          var head = '<div style="color:' + MUTED + '">' + esc(ps[0].axisValue) +
            " · 相对昨收涨跌幅</div>";
          var body = rows.slice(0, 14).map(function (p) {
            return '<div><span style="display:inline-block;width:8px;height:8px;' +
              'border-radius:50%;margin-right:6px;background:' + p.color + '"></span>' +
              esc(p.seriesName) + '<b style="float:right;margin-left:14px">' +
              (p.value > 0 ? "+" : "") + p.value.toFixed(2) + "%</b></div>";
          }).join("");
          if (rows.length > 14) {
            body += '<div style="color:' + MUTED + '">…其余 ' + (rows.length - 14) + " 只</div>";
          }
          return head + body;
        }
      },
      xAxis: {
        type: "category", data: TICKS, boundaryGap: false,
        axisLine: { lineStyle: { color: AXIS } },
        axisTick: { show: false }, splitLine: { show: false },
        axisLabel: {
          color: MUTED, fontSize: 10,
          interval: function (i) {
            return i === 0 || i === LUNCH_INDEX || i === 180 || i === TICKS.length - 1;
          },
          formatter: function (v, i) {
            if (i === 0) return "09:30\n开盘";
            if (i === LUNCH_INDEX) return "11:30\n午休";
            if (i === 180) return "15:00\nA股收盘";
            if (i === TICKS.length - 1) return "16:10\n港股收盘";
            return "";
          }
        }
      },
      yAxis: {
        type: "value", scale: true, name: "涨跌幅 %",
        nameTextStyle: { color: MUTED, fontSize: 10, align: "left" },
        axisLabel: {
          color: MUTED, fontSize: 10,
          formatter: function (v) { return (v > 0 ? "+" : "") + v.toFixed(1) + "%"; }
        },
        splitLine: { lineStyle: { color: GRID } }
      },
      series: series
    }, true);
    var skipped = (d.skipped || []).length;
    setMeta("共 " + items.length + " 只 · " + total + " 点　交易日 " + (d.date || "--") +
      "　数据至 " + (last || "--") + " · 抓取 " + fmtClock(d.fetched_at) +
      (skipped ? "　（另有 " + skipped + " 只无分时，未画）" : ""), false);
  }

  function loadDyn(force) {
    if (busy) return;
    if (!force && Date.now() - lastFetch < REFRESH_MS) return;
    if (!$("wl-dyn")) return;
    busy = true;
    fetch("/api/watchlist/dynamics", { cache: "no-store" })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (!d || d.ok !== true) {
          throw new Error((d && (d.message || d.error)) || "接口异常");
        }
        renderDyn(d.data);
      })
      .catch(function (e) {
        // 失败不清空：保留上一版曲线，只把 meta 标红说清楚
        setMeta("刷新失败：" + (e && e.message ? e.message : "网络错误") +
          "（图为上次成功数据）", true);
      })
      .then(function () { busy = false; lastFetch = Date.now(); });
  }

  window.WatchDyn = { refresh: function (force) { loadDyn(!!force); } };

  function start() {
    if (!$("wl-dyn")) return;
    loadDyn(true);
    setInterval(function () { if (!document.hidden) loadDyn(false); }, REFRESH_MS);
    document.addEventListener("visibilitychange", function () {
      if (document.visibilityState === "visible") loadDyn(true);
    });
    var raf = null;
    window.addEventListener("resize", function () {
      if (raf) return;
      raf = requestAnimationFrame(function () {
        raf = null;
        if (chart) chart.resize({ silent: true });
      });
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();
