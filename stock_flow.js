/* ============================================================
   自选标的的主力资金连续曲线（每日净额 / 累计净额）
   ============================================================
   自选监控页底部与标的详情侧栏共用（drawer.js 注入的侧栏里也有一份）。
   画法与资金流看板的板块曲线一致：每只一条线、两张图并排、共用图例、
   悬停时离鼠标最近的那条线加粗、其余压暗。
   配色参考「自选动态 · 当日分时涨跌幅」：红系 = Day0 净流入，绿系 = Day0 净流出，
   同一侧用色相 + 明度错开（见 palette / colorItems）。
   数据来自 GET /api/em/stock-daily?codes=...（东财日线资金流，按只取、带缓存）。

   用法：
     StockFlow.drawPair({ dailyId, cumId, legendId?, dates, items: [{name, values}] });
     StockFlow.clear(dailyId, cumId);                         // 换标的时先清掉上一只
     StockFlow.resize();                                      // 窗口尺寸变了
   ============================================================ */
(function () {
  "use strict";

  var UP = "#f6465d", DOWN = "#2ebd85", MUTED = "#8b94a7";
  var AXIS = "rgba(255,255,255,.10)", GRID = "rgba(255,255,255,.05)";
  var TOOLTIP_BG = "rgba(18,23,34,.94)";
  var charts = {};     // 容器 id -> ECharts 实例
  var colorMap = {};   // 代码 -> 颜色（自选页的颜色表，侧栏优先用它）
  var chartItems = {}; // 容器 id -> items（按 code / name 找系列）
  var hoverCodes = {}; // 容器 id -> 当前离鼠标最近的标的（code 或 name）
  var hoverSubs = [];  // 光标悬停回调 fn(code | null)（自选页表格行联动用）
  var lastHover = null;

  function itemCode(b) { return b.code || b.name; }
  function notifyHover(code) {
    if (code === lastHover) return;
    lastHover = code;
    hoverSubs.forEach(function (fn) { try { fn(code); } catch (e) {} });
  }
  // 当前"悬停中"的标的：哪张图有非空值就取哪个
  function refreshHover() {
    var code = null;
    Object.keys(hoverCodes).forEach(function (id) {
      if (code === null && hoverCodes[id]) code = hoverCodes[id];
    });
    notifyHover(code);
  }
  var hiIdx = {};   // 容器 id -> 当前高亮的系列下标（-1 / undefined = 无）
  // 换一张图的高亮：只 downplay 上一次高亮的那条、highlight 新的那条
  // （不能每次都 downplay 所有其余系列 —— 实测那样会把 ECharts 的 blur 压暗状态冲掉）
  function setChartHi(id, idx) {
    var ch = charts[id];
    if (!ch) return;
    var prev = hiIdx[id] === undefined ? -1 : hiIdx[id];
    if (prev === idx) return;
    if (prev >= 0) ch.dispatchAction({ type: "downplay", seriesIndex: prev });
    hiIdx[id] = idx;
    if (idx >= 0) ch.dispatchAction({ type: "highlight", seriesIndex: idx });
  }
  // 在若干净图里高亮 code 对应的那条线、其余压暗（code 为空 → 全部恢复）
  function highlightIn(chartIds, code) {
    chartIds.forEach(function (id) {
      var ch = charts[id];
      if (!ch) return;
      var items = chartItems[id] || [];
      var target = -1;
      for (var i = 0; i < items.length; i++) {
        if (code && (items[i].code === code || items[i].name === code)) { target = i; break; }
      }
      setChartHi(id, target);
    });
  }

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
      var color = b.color || MUTED;   // "#rrggbb" 或 palette 给的 "hsl(...)" 都直接可用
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
    chartItems[chartId] = items;
    var el = ch.getDom();
    if (!el._sfMouse) {
      // 鼠标的纵向位置（相对画布）—— ECharts 的 updateAxisPointer 事件**不带**鼠标坐标（实测过）
      el._sfMouse = { y: null };
      el.addEventListener("mousemove", function (e) { el._sfMouse.y = e.offsetY; });
      el.addEventListener("mouseleave", function () {
        el._sfMouse.y = null;
        setChartHi(chartId, -1);
        hoverCodes[chartId] = null;
        refreshHover();
      });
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
    // 悬停：把离鼠标最近的那条线加粗、其余压暗；同时通知外部（表格行联动）
    ch.off("updateAxisPointer");
    ch.off("globalout");
    ch.on("updateAxisPointer", function (ev) {
      var info = ev.axesInfo && ev.axesInfo[0];
      if (!info) return;
      // 鼠标不在这张图上（另一张图被 connect 带起来的事件）→ 不动这张图的高亮 / 联动状态
      if (mouse.y === null || mouse.y === undefined) return;
      var best = nearest(info.value);
      setChartHi(chartId, best);
      hoverCodes[chartId] = best >= 0 ? itemCode(items[best]) : null;
      refreshHover();
    });
    ch.on("globalout", function () {
      setChartHi(chartId, -1);
      if (mouse.y === null || mouse.y === undefined) {
        hoverCodes[chartId] = null;
        refreshHover();
      }
    });
  }

  // 图例：全部标的逐项列出（色点 + 名称）。两张图**共用一份**；
  // 悬停图例时两张图里的同一条线一起高亮，并通知外部（表格行联动）
  function renderLegend(legendId, items, chartIds) {
    var lg = document.getElementById(legendId);
    if (!lg) return;
    lg._sfCharts = chartIds;
    lg.innerHTML = items.map(function (b, i) {
      var c = b.color || MUTED;
      return '<span class="sf-chip" data-i="' + i + '" data-code="' + esc(itemCode(b)) +
        '"><i style="background:' + c + '"></i>' + esc(b.name) + "</span>";
    }).join("");
    if (!lg._sfBound) {
      lg._sfBound = true;
      var setHi = function (code) {
        highlightIn(lg._sfCharts || [], code);
        notifyHover(code || null);
      };
      lg.addEventListener("mouseover", function (e) {
        var t = e.target && e.target.closest ? e.target.closest(".sf-chip") : null;
        if (!t) return;
        setHi(t.getAttribute("data-code"));
      });
      lg.addEventListener("mouseleave", function () { setHi(null); });
    }
  }

  // 配色参考「自选动态 · 当日分时涨跌幅」的配色（watch_dyn.js 的 palette）：
  // 红系 = 最新一天（Day0）净流入，绿系 = 最新一天净流出；同一侧用色相 + 明度错开。
  // 同一只标的在每日 / 累计两张图、图例里同色（两张图共用一份配色）。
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
  // 这条线的"最新"值（Day0；末尾是空就往前找）
  function lastVal(b) {
    for (var i = b.values.length - 1; i >= 0; i--) {
      if (b.values[i] !== null && b.values[i] !== undefined) return b.values[i];
    }
    return 0;
  }
  // 按 Day0 净额正负分两侧上色（items 已按 Day0 从大到小排，与自选动态图的口径一致）
  function colorItems(items) {
    var up = items.filter(function (b) { return lastVal(b) >= 0; });
    var dn = items.filter(function (b) { return lastVal(b) < 0; });
    var cUp = palette("in", up.length), cDn = palette("out", dn.length);
    return items.map(function (b) {
      return { code: b.code, name: b.name, values: b.values,
               color: lastVal(b) >= 0 ? cUp[up.indexOf(b)] : cDn[dn.indexOf(b)] };
    });
  }

  var linked = {};   // 已建立联动的图对（同一对图只 connect 一次）

  // 两张图横轴相同（同一组交易日）→ 光标联动：悬停一张时另一张的指示线、提示框一起动
  // （ECharts 的 connect：同一 group 的图共享 axisPointer / tooltip 动作）
  function linkCharts(idA, idB) {
    var a = charts[idA], b = charts[idB];
    if (!a || !b || !window.echarts || !window.echarts.connect) return;
    var gid = "sf-" + idA + "--" + idB;
    a.group = gid;
    b.group = gid;
    if (!linked[gid]) {
      linked[gid] = true;
      window.echarts.connect(gid);
    }
  }

  // 画一对图：每日净额 + 累计净额（从窗口第一天起逐日累加），可选共用图例
  // cfg: { dailyId, cumId, legendId?, dates, items: [{name, values}] }
  function drawPair(cfg) {
    var dates = cfg.dates || [];
    var items = colorItems(cfg.items || []);
    var cums = items.map(function (b) {
      var acc = 0;
      return b.values.map(function (v) { acc += v || 0; return acc; });
    });
    drawOne(cfg.dailyId, items, dates, function (b) { return b.values; },
            ["当日流入最多", "当日流出最多"]);
    drawOne(cfg.cumId, items, dates, function (b, i) { return cums[i]; },
            ["累计流入最多", "累计流出最多"]);
    linkCharts(cfg.dailyId, cfg.cumId);   // 两张图光标联动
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
    // 外部（自选清单表格行）悬停时调用：高亮这只标的的线、其余压暗；传 null 恢复
    highlight: function (code) { highlightIn(Object.keys(chartItems), code || null); },
    // 光标悬停在曲线 / 图例 / 表格行时说一声：fn(code | null)
    onHover: function (fn) { if (typeof fn === "function") hoverSubs.push(fn); },
    setColors: function (m) { colorMap = m || {}; },
    colorOf: function (code) { return colorMap[code] || ""; }
  };
})();
