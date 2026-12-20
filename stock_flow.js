/* ============================================================
   自选标的的主力资金连续曲线（每日净额 / 累计净额）
   ============================================================
   自选监控页底部与标的详情侧栏共用（drawer.js 注入的侧栏里也有一份）。
   画法与资金流看板的板块曲线一致：每只一条线、固定颜色、两张图并排、
   共用图例、悬停时离鼠标最近的那条线加粗、其余压暗。
   数据来自 GET /api/em/stock-daily?codes=...（东财日线资金流，按只取、带缓存）。

   用法：
     StockFlow.drawPair({ dailyId, cumId, legendId?, dates, items: [{name, color, values}] });
     StockFlow.setColors({ "600519.SH": "#xxxxxx", ... });   // 自选页算好的全表
     StockFlow.colorOf("600519.SH");                          // 侧栏优先用它，保证两处同色
     StockFlow.clear(dailyId, cumId);                         // 换标的时先清掉上一只
     StockFlow.resize();                                      // 窗口尺寸变了
   ============================================================ */
(function () {
  "use strict";

  var UP = "#f6465d", DOWN = "#2ebd85", MUTED = "#8b94a7";
  var AXIS = "rgba(255,255,255,.10)", GRID = "rgba(255,255,255,.05)";
  var TOOLTIP_BG = "rgba(18,23,34,.94)";
  var charts = {};     // 容器 id -> ECharts 实例
  var colorMap = {};   // 代码 -> 颜色（自选页算好的全表）

  function esc(s) {
    return String(s === null || s === undefined ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }
  function fmtMoney(v) {
    if (v === null || v === undefined || !isFinite(v)) return "--";
    var a = Math.abs(v);
    if (a >= 1e8) return (v / 1e8).toFixed(2) + "亿";
    if (a >= 1e4) return (v / 1e4).toFixed(0) + "万";
    return v.toFixed(0);
  }
  function getChart(id) {
    if (charts[id]) return charts[id];
    var el = document.getElementById(id);
    if (!el || !window.echarts) return null;
    charts[id] = window.echarts.init(el);
    return charts[id];
  }

  // 画一张图：items 每只一条线；valuesOf(item, i) 返回这条线的数据
  function drawOne(chartId, items, dates, valuesOf, tipLabels) {
    var ch = getChart(chartId);
    if (!ch) return;
    var n = dates.length;
    var single = items.length < 2;      // 侧栏里只有一只：线粗一点、不透明
    var series = items.map(function (b, i) {
      var color = /^#[0-9a-f]{6}$/i.test(b.color || "") ? b.color : MUTED;
      return {
        name: b.name, type: "line", data: valuesOf(b, i), connectNulls: true,
        showSymbol: false, smooth: false, animation: false,
        lineStyle: { width: single ? 2 : 1, color: color, opacity: single ? 1 : 0.45 },
        itemStyle: { color: color },
        // 悬停时把这一条加粗、其余压暗 —— 多条线里靠这个认出是谁
        emphasis: { focus: "series", lineStyle: { width: 2, opacity: 1 } },
        blur: { lineStyle: { opacity: 0.05 } }
      };
    });
    var hoverIdx = -1;   // 当前高亮的那条线
    var el = ch.getDom();
    if (!el._sfMouse) {
      // 鼠标的纵向位置（相对画布）—— ECharts 的 updateAxisPointer 事件**不带**鼠标坐标（实测过）
      el._sfMouse = { y: null };
      el.addEventListener("mousemove", function (e) { el._sfMouse.y = e.offsetY; });
      el.addEventListener("mouseleave", function () { el._sfMouse.y = null; });
    }
    var mouse = el._sfMouse;
    // 第 x 天里，离鼠标最近的那条线（没有鼠标位置时返回 -1）
    function nearest(x) {
      if (mouse.y === null || mouse.y === undefined) return -1;
      var best = -1, bestD = Infinity;
      for (var q = 0; q < series.length; q++) {
        var v = series[q].data[x];
        if (v === null || v === undefined) continue;
        var dist = Math.abs(ch.convertToPixel({ yAxisIndex: 0 }, v) - mouse.y);
        if (dist < bestD) { bestD = dist; best = q; }
      }
      return best;
    }
    ch.setOption({
      animation: false,
      backgroundColor: "transparent",
      grid: { left: 62, right: 16, top: 14, bottom: 26 },
      tooltip: {
        // 类目轴触发：一次拿到当天**全部**标的的值，再在 formatter 里挑
        // 「离鼠标最近的那条」+ 流入 / 流出各前 3（item 触发在没有 symbol 的线上不工作，实测过）
        trigger: "axis", confine: true,
        axisPointer: { type: "line", lineStyle: { color: "rgba(255,255,255,.35)", width: 1 } },
        backgroundColor: TOOLTIP_BG, borderColor: AXIS,
        textStyle: { color: "#e8ecf3", fontSize: 12 },
        formatter: function (ps) {
          if (!ps || !ps.length) return "";
          var i = ps[0].dataIndex;
          var rows = [];
          ps.forEach(function (p) {
            if (p.value !== null && p.value !== undefined) {
              rows.push({ name: p.seriesName, v: p.value, idx: p.seriesIndex });
            }
          });
          var html = '<div style="font-size:11px;color:' + MUTED + ';margin-bottom:4px">' +
            esc(dates[i] || "") + " · Day " + (n - 1 - i) + " · " + rows.length +
            " 只标的有数据</div>";
          var near = null, best = nearest(i);
          rows.forEach(function (r) { if (r.idx === best) near = r; });
          if (near) {
            html += '<div style="font-weight:600;margin-bottom:5px">' + esc(near.name) +
              "　" + fmtMoney(near.v) + "</div>";
          }
          if (rows.length < 2) return html;      // 只有一只时不列榜
          var ins = rows.filter(function (r) { return r.v > 0; })
            .sort(function (a, b) { return b.v - a.v; }).slice(0, 3);
          var outs = rows.filter(function (r) { return r.v < 0; })
            .sort(function (a, b) { return a.v - b.v; }).slice(0, 3);
          html += '<div style="font-size:11px;color:' + UP + '">' + tipLabels[0] + "</div>";
          ins.forEach(function (r) {
            html += '<div style="font-size:11px">' + esc(r.name) + "　" + fmtMoney(r.v) + "</div>";
          });
          html += '<div style="font-size:11px;color:' + DOWN + ';margin-top:3px">' +
            tipLabels[1] + "</div>";
          outs.forEach(function (r) {
            html += '<div style="font-size:11px">' + esc(r.name) + "　" + fmtMoney(r.v) + "</div>";
          });
          return html;
        }
      },
      xAxis: {
        type: "category", data: dates, boundaryGap: false,
        axisLine: { lineStyle: { color: AXIS } },
        axisTick: { show: false },
        axisLabel: {
          color: MUTED, fontSize: 10,
          interval: Math.max(0, Math.floor(n / 8) - 1),
          formatter: function (v) { return v.slice(5); }
        }
      },
      yAxis: {
        type: "value",
        axisLabel: { color: MUTED, fontSize: 10, formatter: fmtMoney },
        splitLine: { lineStyle: { color: GRID } }
      },
      series: series
    }, true);
    // 悬停：把离鼠标最近的那条线加粗、其余压暗
    ch.off("updateAxisPointer");
    ch.off("globalout");
    ch.on("updateAxisPointer", function (ev) {
      var info = ev.axesInfo && ev.axesInfo[0];
      if (!info) return;
      var best = nearest(info.value);
      if (best === hoverIdx) return;
      if (hoverIdx >= 0) ch.dispatchAction({ type: "downplay", seriesIndex: hoverIdx });
      hoverIdx = best;
      if (hoverIdx >= 0) ch.dispatchAction({ type: "highlight", seriesIndex: hoverIdx });
    });
    ch.on("globalout", function () {
      if (hoverIdx >= 0) ch.dispatchAction({ type: "downplay", seriesIndex: hoverIdx });
      hoverIdx = -1;
    });
  }

  // 图例：全部标的逐项列出（色点 + 名称）。两张图**共用一份**；
  // 悬停图例时两张图里的同一条线一起高亮
  function renderLegend(legendId, items, chartIds) {
    var lg = document.getElementById(legendId);
    if (!lg) return;
    var chs = chartIds.map(function (id) { return getChart(id); }).filter(Boolean);
    lg.innerHTML = items.map(function (b, i) {
      var c = /^#[0-9a-f]{6}$/i.test(b.color || "") ? b.color : MUTED;
      return '<span class="sf-chip" data-i="' + i + '"><i style="background:' + c +
        '"></i>' + esc(b.name) + "</span>";
    }).join("");
    if (!lg._sfBound) {
      lg._sfBound = true;
      var lgIdx = -1;
      var setHi = function (i) {
        if (i === lgIdx) return;
        if (lgIdx >= 0) {
          chs.forEach(function (ch) { ch.dispatchAction({ type: "downplay", seriesIndex: lgIdx }); });
        }
        lgIdx = i;
        if (i >= 0) {
          chs.forEach(function (ch) { ch.dispatchAction({ type: "highlight", seriesIndex: i }); });
        }
      };
      lg.addEventListener("mouseover", function (e) {
        var t = e.target && e.target.closest ? e.target.closest(".sf-chip") : null;
        if (!t) return;
        var i = parseInt(t.getAttribute("data-i"), 10);
        if (!isNaN(i)) setHi(i);
      });
      lg.addEventListener("mouseleave", function () { setHi(-1); });
    }
  }

  // 画一对图：每日净额 + 累计净额（从窗口第一天起逐日累加），可选共用图例
  // cfg: { dailyId, cumId, legendId?, dates, items: [{name, color, values}] }
  function drawPair(cfg) {
    var dates = cfg.dates || [];
    var items = cfg.items || [];
    var cums = items.map(function (b) {
      var acc = 0;
      return b.values.map(function (v) { acc += v || 0; return acc; });
    });
    drawOne(cfg.dailyId, items, dates, function (b) { return b.values; },
            ["当日流入最多", "当日流出最多"]);
    drawOne(cfg.cumId, items, dates, function (b, i) { return cums[i]; },
            ["累计流入最多", "累计流出最多"]);
    if (cfg.legendId) renderLegend(cfg.legendId, items, [cfg.dailyId, cfg.cumId]);
  }

  function clear() {
    for (var i = 0; i < arguments.length; i++) {
      if (charts[arguments[i]]) charts[arguments[i]].clear();
    }
  }

  function resize() {
    Object.keys(charts).forEach(function (id) { charts[id].resize({ silent: true }); });
  }

  window.StockFlow = {
    drawPair: drawPair,
    clear: clear,
    resize: resize,
    setColors: function (m) { colorMap = m || {}; },
    colorOf: function (code) { return colorMap[code] || ""; }
  };
})();
