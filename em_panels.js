/* ============================================================
   东方财富主力资金三栏目（dashboard.html 顶部）
   ============================================================
   · 主力资金 Top20 个股流入 / 流出明细 · 实时动态（左右双折线图）
   · 多周期 Top20 资金流向（3 / 5 / 10 日，柱状图）
   · 全市场主力资金排行（12 列，可搜索，行点击开侧栏 K 线）

   口径：**主力净流入 = 超大单 + 大单**（东方财富）。页面上原有的
   「个股资金 TOP」是同花顺口径，两张表数值/名次不同是正常的。

   刷新：顶栏「自动刷新」下拉控制这三块。各面板有**下限**（= 服务端缓存 TTL，
   低于它只会重复拿到同一份缓存）；非交易时段整体降频 10 倍。
   取数失败时**保留上一版画面**并标「刷新失败」，不清空。
   ============================================================ */
(function () {
  "use strict";

  var UP = "#f6465d", DOWN = "#2ebd85", MUTED = "#8b94a7";
  var AXIS = "rgba(255,255,255,.10)", GRID = "rgba(255,255,255,.05)";
  var TOOLTIP_BG = "rgba(18,23,34,.94)";

  // 各面板的刷新下限（秒）= 服务端缓存 TTL
  var FLOOR = { heatmap: 60, ranking: 5, top20: 30, board: 60, multi: 60, boardmulti: 900, boarddaily: 900 };
  var OFF_HOURS_SLOWDOWN = 10;      // 非交易时段降频倍数
  var DEFAULT_REFRESH = 10;
  // 排行数据比现在旧多少秒以内算「盘中」。延迟分片的数据落后约 15 分钟，
  // 阈值给到 20 分钟，免得盘中用延迟源时被误判成休市而降频。
  var TRADING_MAX_AGE = 20 * 60;

  var state = {
    heatmap: null,                  // 全市场热力图（涨跌幅 × 总市值）
    ranking: null, top20: null, multi: null,
    board: { industry: null, concept: null },   // 板块 Top20（行业 / 概念）
    boardmulti: null,               // 板块多周期（收盘后快照）
    boarddaily: null,               // 板块每日净额连续曲线（本地归档）
    selected: null,                 // 选中的 6 位代码
    isTrading: false,
    filter: "",
    lastOk: {},                     // key -> 最近一次成功的北京时间 HH:MM:SS
    lastErr: {}                     // key -> 最近一次失败原因
  };
  var charts = {};
  var due = { heatmap: 0, ranking: 0, top20: 0, board: 0, multi: 0, boardmulti: 0, boarddaily: 0 };
  var busy = { heatmap: false, ranking: false, top20: false, board: false, multi: false,
               boardmulti: false, boarddaily: false };
  var rankQuery = { order: "desc", n: 50, sort: "f62" };

  function $(id) { return document.getElementById(id); }
  function esc(s) {
    return String(s === null || s === undefined ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  // ---------- 数值格式化 ----------
  function fmtMoney(v) {
    if (v === null || v === undefined || !isFinite(v)) return "--";
    var a = Math.abs(v);
    if (a >= 1e8) return (v / 1e8).toFixed(2) + "亿";
    if (a >= 1e4) return (v / 1e4).toFixed(0) + "万";
    return v.toFixed(0);
  }
  function fmtPct(v) {
    if (v === null || v === undefined || !isFinite(v)) return "--";
    return (v > 0 ? "+" : "") + v.toFixed(2) + "%";
  }
  function fmtPrice(v) {
    return (v === null || v === undefined || !isFinite(v)) ? "--" : v.toFixed(2);
  }
  function cls(v) { return v > 0 ? "pos" : (v < 0 ? "neg" : ""); }

  // 时间一律显示**北京时间**（看板整体口径），不跟本机时区走
  function bj(epochSec) { return new Date((epochSec + 8 * 3600) * 1000); }
  function fmtClock(epochSec) {
    if (!epochSec) return "--";
    return bj(epochSec).toISOString().slice(11, 19);
  }
  function fmtDay(epochSec) { return bj(epochSec).toISOString().slice(0, 10); }
  function bjWeekday() { return bj(Math.floor(Date.now() / 1000)).getUTCDay(); }

  // ---------- 色板 ----------
  // 20 条线要互相分得开：流入榜走红系（玫红→红→橙→黄），流出榜走绿→青→蓝→紫。
  // 相邻两条同时错开**色相**与**明度**，图例文字（名称 + 代码）是二级编码。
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

  // ---------- 分时横轴：09:30–11:30 + 13:00–15:00（242 个刻度） ----------
  // 09:15–09:30（集合竞价）与 15:00–15:30（盘后固定价格交易）上游本来就没数据，
  // 不占宽度；11:30 与 13:00 相邻，折线直接相连。
  var TICKS = [], TICK_INDEX = {};
  (function () {
    function hhmm(m) {
      var h = Math.floor(m / 60), mi = m % 60;
      return (h < 10 ? "0" : "") + h + ":" + (mi < 10 ? "0" : "") + mi;
    }
    for (var m = 570; m <= 690; m++) TICKS.push(hhmm(m));   // 09:30..11:30
    for (var n = 780; n <= 900; n++) TICKS.push(hhmm(n));   // 13:00..15:00
    TICKS.forEach(function (t, i) { TICK_INDEX[t] = i; });
  })();
  var LUNCH_INDEX = 120;   // 11:30

  function getChart(id) {
    if (!charts[id]) {
      var el = $(id);
      if (!el || !window.echarts) return null;
      charts[id] = window.echarts.init(el);
    }
    return charts[id];
  }

  function setMeta(id, text, isErr) {
    var el = $(id);
    if (!el) return;
    el.textContent = text;
    el.classList.toggle("is-err", !!isErr);
  }

  // ============================================================
  // 1) Top20 实时动态
  // ============================================================
  // 个股 / 行业板块 / 概念板块 **共用**同一个画法：流入红系 + 流出绿系合成一张图。
  function renderFlowChart(chartId, metaId, d, unit) {
    unit = unit || "只";
    var ch = getChart(chartId);
    if (!ch) return;
    var inflow = d.inflow || [], outflow = d.outflow || [];
    // 流入红系 / 流出绿系各 20 色，**画在同一张图里**；右侧两个图例分列
    var groups = [
      { side: "in", items: inflow, colors: palette("in", inflow.length) },
      { side: "out", items: outflow, colors: palette("out", outflow.length) }
    ];
    var series = [], inNames = [], outNames = [];
    groups.forEach(function (g) {
      g.items.forEach(function (it, i) {
        var name = it.name + " " + it.code;
        (g.side === "in" ? inNames : outNames).push(name);
        var arr = new Array(TICKS.length);
        for (var k = 0; k < arr.length; k++) arr[k] = null;
        (it.points || []).forEach(function (p) {
          var idx = TICK_INDEX[p[0]];
          if (idx !== undefined) arr[idx] = p[1] / 1e8;
        });
        series.push({
          name: name, type: "line", data: arr,
          showSymbol: false, symbol: "none", connectNulls: true,
          lineStyle: { width: 1.3, color: g.colors[i] },
          itemStyle: { color: g.colors[i] },
          emphasis: { focus: "series", lineStyle: { width: 2.6 } },
          blur: { lineStyle: { opacity: 0.1 } }
        });
      });
    });
    // 午间休市的竖线放在一条**空 series** 上：挂在某只股票身上会随它被图例关掉
    series.push({
      name: "__mark", type: "line", data: [], silent: true,
      markLine: {
        silent: true, symbol: "none",
        lineStyle: { type: "dashed", color: MUTED, width: 1 },
        label: { formatter: "午间休市", color: MUTED, fontSize: 10, position: "end" },
        data: [{ xAxis: LUNCH_INDEX }]
      }
    });
    // 右侧放两列图例（流入 / 流出），各占 ~130px。
    ch.setOption({
      animation: false,
      backgroundColor: "transparent",
      textStyle: { color: "#e8ecf3", fontSize: 11 },
      grid: { left: 58, right: 276, top: 16, bottom: 44, containLabel: false },
      legend: [
        { type: "plain", orient: "vertical", right: 140, top: 30, bottom: 12,
          itemWidth: 14, itemHeight: 8, itemGap: 3,
          textStyle: { color: MUTED, fontSize: 10 }, data: inNames },
        { type: "plain", orient: "vertical", right: 6, top: 30, bottom: 12,
          itemWidth: 14, itemHeight: 8, itemGap: 3,
          textStyle: { color: MUTED, fontSize: 10 }, data: outNames }
      ],
      // 两个图例的"表头"（ECharts 图例没有分组标题，用 graphic 文字补）
      graphic: [
        { type: "text", right: 140, top: 10,
          style: { text: "流入 Top20（红系）", fill: UP, font: "600 11px sans-serif" } },
        { type: "text", right: 6, top: 10,
          style: { text: "流出 Top20（绿系）", fill: DOWN, font: "600 11px sans-serif" } }
      ],
      tooltip: {
        trigger: "axis", confine: true,
        backgroundColor: TOOLTIP_BG, borderColor: AXIS,
        textStyle: { color: "#e8ecf3", fontSize: 11 },
        axisPointer: { type: "line", lineStyle: { color: AXIS } },
        formatter: function (ps) {
          if (!ps || !ps.length) return "";
          var rows = ps.filter(function (p) { return p.value !== null && p.value !== undefined; })
            .sort(function (a, b) { return b.value - a.value; });
          var head = '<div style="color:' + MUTED + '">' + esc(ps[0].axisValue) +
            " · 累计主力净流入</div>";
          var body = rows.slice(0, 14).map(function (p) {
            return '<div><span style="display:inline-block;width:8px;height:8px;' +
              'border-radius:50%;margin-right:6px;background:' + p.color + '"></span>' +
              esc(p.seriesName) + '<b style="float:right;margin-left:14px">' +
              (p.value > 0 ? "+" : "") + p.value.toFixed(2) + "亿</b></div>";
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
          interval: function (i) { return i === 0 || i === LUNCH_INDEX || i === TICKS.length - 1; },
          formatter: function (v, i) {
            if (i === 0) return "09:30\n开盘";
            if (i === LUNCH_INDEX) return "11:30\n午休";
            if (i === TICKS.length - 1) return "15:00\n收盘";
            return "";
          }
        }
      },
      yAxis: {
        type: "value", scale: true, name: "亿元",
        nameTextStyle: { color: MUTED, fontSize: 10, align: "left" },
        axisLabel: { color: MUTED, fontSize: 10, formatter: function (v) { return v.toFixed(1) + "亿"; } },
        splitLine: { lineStyle: { color: GRID } }
      },
      series: series
    }, true);
    var inPts = inflow.reduce(function (a, x) { return a + x.points.length; }, 0);
    var outPts = outflow.reduce(function (a, x) { return a + x.points.length; }, 0);
    var last = "";
    inflow.concat(outflow).forEach(function (x) {
      var p = x.points[x.points.length - 1];
      if (p && p[0] > last) last = p[0];
    });
    setMeta(metaId,
      "共 " + (inflow.length + outflow.length) + " " + unit + " · " + (inPts + outPts) +
      " 点（流入 " + inflow.length + " " + unit + " / 流出 " + outflow.length + " " + unit + "）" +
      "　交易日 " + (d.date || "--") + "　数据至 " + (last || "--") +
      " · 抓取 " + fmtClock(d.fetched_at), false);
  }

  function renderTop20(d) {
    renderFlowChart("em-top20-chart", "em-top20-meta", d);
  }

  // 行业 / 概念板块 Top20（2026-12-12）：画法与个股完全一致，各一张图。
  // 容器与 meta 的 id **写死成表**（不拼字符串）—— 少一个 id 就是整块空白。
  var BOARD_CHART = { industry: "em-board-industry", concept: "em-board-concept" };
  var BOARD_META = { industry: "em-board-industry-meta", concept: "em-board-concept-meta" };
  function renderBoard(kind, d) {
    renderFlowChart(BOARD_CHART[kind], BOARD_META[kind], d, "个");
  }

  // ============================================================
  // 2) 多周期 Top20（3 / 5 / 10 日）
  // ============================================================
  // 一个周期一张图：左半流入 Top20（红系）、右半流出 Top20（绿系）。
  // 个股多周期与板块多周期**共用**这段；参数只有 chartId / n / per。
  function renderMultiPeriod(chartId, n, per) {
    per = per || {};
    var ch = getChart(chartId);   // 每个周期**一张**图
    if (!ch) return;
    var items = (per.inflow || []).map(function (x) { return { x: x, side: "in" }; })
      .concat((per.outflow || []).map(function (x) { return { x: x, side: "out" }; }));
    var nIn = (per.inflow || []).length, nOut = (per.outflow || []).length;
    var cIn = palette("in", nIn), cOut = palette("out", nOut);
    var colors = items.map(function (it, i) {
      return it.side === "in" ? cIn[i] : cOut[i - nIn];
    });
    var names = items.map(function (it) { return it.x.name + " " + it.x.code; });
    // 图例按流入 / 流出**左右两块**分布（各占一半宽度，各自一个图例 + 标题）——
    // 40 条混排一股脑堆在顶部太密，分组后一眼能分清红系与绿系。
    // 图例文字只显示名称（代码在 tooltip 里）：否则 20 条 × 两块在小图里
    // 会换行到很高，把绘图区挤没了。左右各占一半宽度，各自换行（不滚动）。
    var w = ($(chartId) && $(chartId).clientWidth) || 300;
    var inNames = names.slice(0, nIn), outNames = names.slice(nIn);
    var half = Math.max(100, (w - 12) / 2);
    var perRow = Math.max(1, Math.floor((half - 10) / 60));
    var rows = Math.max(
      Math.ceil(Math.max(1, nIn) / perRow),
      Math.ceil(Math.max(1, nOut) / perRow));
    var labelH = 16, rowH = 16;
    var legendTop = 2 + labelH + 2;
    // 末尾多留 30px：y 轴「亿元」标签画在绘图区上沿往上约 15px，
    // 不留够会压在最后一行图例上。
    var top = legendTop + rows * rowH + 30;
    var legendText = function (name) {
      return String(name).replace(/ (BK\d{4}|\d{6})$/, "");
    };
    // 每个标的**一条单柱 series**（只在自己那一格有值）——
    // 这样图例的色块与柱子同色，点图例能单独关掉某一个。
    // barGap -100%：所有 series 叠在同一格上，不会并排把柱子挤窄。
    var series = items.map(function (it, i) {
      return {
        name: names[i], type: "bar", barMaxWidth: 12, barGap: "-100%",
        data: items.map(function (_y, j) {
          return j === i ? (it.x.net || 0) / 1e8 : null;
        }),
        // 覆盖不足一半的（如新股只有 1~3 天）画淡：柱高与标签不符时以覆盖天数为准
        itemStyle: { color: colors[i], opacity: it.x.days < n / 2 ? 0.5 : 1 }
      };
    });
    // 分组底纹：左半流入 / 右半流出，"哪半是哪边"一眼可辨。
    // ⚠️ 类别轴上 markArea 的右端给到最后一根的**中心**（n-0.5 再往外会被
    //    ECharts 整个丢弃 —— 本项目 2026-11-27 踩过），左端可以从 -0.5 起。
    var areas = [];
    if (nIn) {
      areas.push([{ xAxis: -0.5, name: "流入 Top20",
                    itemStyle: { color: "rgba(246,70,93,.05)" },
                    label: { color: UP } }, { xAxis: nIn - 0.5 }]);
    }
    if (nOut) {
      areas.push([{ xAxis: nIn - 0.5, name: "流出 Top20",
                    itemStyle: { color: "rgba(46,189,133,.05)" },
                    label: { color: DOWN } }, { xAxis: nIn + nOut - 1 }]);
    }
    if (areas.length) {
      series.push({
        name: "__group", type: "bar", data: [], silent: true,
        markArea: {
          silent: true, data: areas,
          label: { show: true, position: "insideTop", fontSize: 10,
                   fontWeight: 600, distance: 4 }
        }
      });
    }
    ch.setOption({
      animation: false,
      backgroundColor: "transparent",
      textStyle: { color: "#e8ecf3", fontSize: 10 },
      grid: { left: 44, right: 8, top: top, bottom: 18 },
      legend: [
        { type: "plain", top: legendTop,
          left: 4, width: half - 6,
          itemWidth: 10, itemHeight: 7, itemGap: 3,
          textStyle: { color: MUTED, fontSize: 9 }, data: inNames,
          formatter: legendText },
        { type: "plain", top: legendTop,
          left: half + 8, width: half - 6,
          itemWidth: 10, itemHeight: 7, itemGap: 3,
          textStyle: { color: MUTED, fontSize: 9 }, data: outNames,
          formatter: legendText }
      ],
      graphic: [
        { type: "text", left: 4, top: 2,
          style: { text: "流入 Top20（红系）", fill: UP, font: "600 10px sans-serif" } },
        { type: "text", left: half + 8, top: 2,
          style: { text: "流出 Top20（绿系）", fill: DOWN, font: "600 10px sans-serif" } }
      ],
      tooltip: {
        trigger: "axis", confine: true,
        backgroundColor: TOOLTIP_BG, borderColor: AXIS,
        textStyle: { color: "#e8ecf3", fontSize: 11 },
        axisPointer: { type: "shadow" },
        formatter: function (ps) {
          // 40 条单柱 series：这一格只有一条有值，取有值的那条
          var hit = null;
          (ps || []).forEach(function (p) {
            if (!hit && p.value !== null && p.value !== undefined) hit = p;
          });
          var wrap = items[(hit || (ps && ps[0]) || {}).dataIndex];
          if (!wrap) return "";
          var it = wrap.x;
          var low = it.days < n / 2;
          return esc(it.name) + " " + esc(it.code) +
            '<span style="color:' + MUTED + '"> · ' +
            (wrap.side === "in" ? "流入榜" : "流出榜") + "</span>" +
            "<br>近 " + n + " 日累计主力净流入：<b>" + fmtMoney(it.net) + "</b>" +
            "<br>今日：" + fmtMoney(it.today) +
            '<br><span style="color:' + (low ? "#f0c96a" : MUTED) + '">覆盖 ' +
            it.days + "/" + n + " 天" + (low ? "（覆盖不足一半）" : "") + "</span>";
        }
      },
      xAxis: {
        type: "category", data: items.map(function (it) { return it.x.code; }),
        axisLabel: { show: false }, axisTick: { show: false },
        axisLine: { lineStyle: { color: AXIS } }
      },
      yAxis: {
        type: "value", name: "亿元",
        nameTextStyle: { color: MUTED, fontSize: 9, align: "left" },
        axisLabel: { color: MUTED, fontSize: 9, formatter: function (v) { return v.toFixed(0) + "亿"; } },
        splitLine: { lineStyle: { color: GRID } }
      },
      series: series
    }, true);
  }

  function renderMulti(d) {
    [["3", d.day3], ["5", d.day5], ["10", d.day10]].forEach(function (pair) {
      renderMultiPeriod("em-m" + pair[0], parseInt(pair[0], 10), pair[1] || {});
    });
    setMeta("em-multi-meta", "3日/5日/10日 Top20 资金流向 · 更新于 " +
      fmtClock(d.fetched_at), false);
  }

  // ---------- 板块多周期（2026-12-13，收盘后快照） ----------
  // 接口已按每个周期单独排名；行业 / 概念各 6 张图（180 日攒够后变 7 张）。
  var BM_GRID = { industry: "em-bm-industry", concept: "em-bm-concept" };
  var BM_META = { industry: "em-bm-industry-meta", concept: "em-bm-concept-meta" };

  function ensureBoardMultiCharts(kind, periods) {
    var grid = $(BM_GRID[kind]);
    if (!grid) return [];
    var sig = periods.join(",");
    if (grid.dataset.sig !== sig) {
      // 周期集合变了（180 日上线）：先销毁这一类旧图，再重建 DOM
      Object.keys(charts).forEach(function (id) {
        if (id.indexOf("em-bm-" + kind + "-") === 0) {
          try { charts[id].dispose(); } catch (e) {}
          delete charts[id];
        }
      });
      grid.innerHTML = "";
      periods.forEach(function (n) {
        var box = document.createElement("div");
        box.className = "em-period";
        var h = document.createElement("h3");
        h.textContent = n + " 日 Top20（流入 + 流出）";
        var c = document.createElement("div");
        c.className = "em-mchart";
        c.id = "em-bm-" + kind + "-" + n;
        box.appendChild(h);
        box.appendChild(c);
        grid.appendChild(box);
      });
      grid.dataset.sig = sig;
    }
    return periods.map(function (n) { return "em-bm-" + kind + "-" + n; });
  }

  function renderBoardMulti(d) {
    var periods = d.periods || [3, 5, 10, 30, 60, 120];
    ["industry", "concept"].forEach(function (kind) {
      var set = d[kind] || {};
      ensureBoardMultiCharts(kind, periods).forEach(function (id, i) {
        renderMultiPeriod(id, periods[i], set["d" + periods[i]] || {});
      });
      setMeta(BM_META[kind],
        "数据日 " + ((d.dates && d.dates[kind]) || d.data_date || "--") +
        " · 参与排名 " + ((d.counts && d.counts[kind]) || 0) + " 个板块");
    });
    var label = periods.map(function (n) { return n + "日"; }).join("/");
    var titleEl = $("em-bm-title");
    if (titleEl) {
      titleEl.textContent = "行业 / 概念板块多周期 Top20 资金流向（" + label + "）";
    }
    var maxDays = d.max_days || 0;
    setMeta("em-bm-meta",
      (d.data_date || "--") + " · " + fmtClock(d.built_at) + " 生成" +
      " · 180日 " + Math.min(maxDays, 180) + "/180" +
      (periods.indexOf(180) >= 0 ? "（已上线）" : "（积累中）"), false);
  }

  // ---------- 板块每日净额 / 累计净额连续曲线（2026-12-19 用户要求）----------
  // 每个板块一条线，**全部画、不做突出**；**每个板块一个固定颜色**（后端按名字分配，同名永远同色；
  // 色相避开红绿两个涨跌语义色）；悬停时最近的一条线加粗、其余压暗，提示里点名它。
  // 每类板块两张图**并排放在一起**：每日净额、累计净额（从窗口第一天起逐日累加），下面共用一份图例。
  // 数据是本地归档（收盘后更新），所以按 boardmulti 的节奏轮询。
  var BD_CHART = {
    industry: { daily: "em-bd-industry", cum: "em-bd-industry-cum" },
    concept: { daily: "em-bd-concept", cum: "em-bd-concept-cum" }
  };
  var BD_META = { industry: "em-bd-industry-meta", concept: "em-bd-concept-meta" };
  var BD_LEGEND = { industry: "em-bd-industry-legend", concept: "em-bd-concept-legend" };

  // 画一张"全部板块各一条线"的图。valuesOf(board, i) 返回这条线的数据；
  // tipLabels = [流入榜标题, 流出榜标题]（每日图与累计图用词不同）。图例由 renderBoardLegend 单独画。
  function drawBoardLines(chartId, boards, dates, valuesOf, tipLabels) {
    var ch = getChart(chartId);
    if (!ch) return;
    var n = dates.length;
    var series = boards.map(function (b, i) {
        // 每个板块一个固定颜色（后端按名字分配，同名永远同色）；查不到就用中性灰
        var color = /^#[0-9a-f]{6}$/i.test(b.color || "") ? b.color : MUTED;
        return {
          name: b.name, type: "line", data: valuesOf(b, i), connectNulls: true,
          showSymbol: false, smooth: false, animation: false,
          lineStyle: { width: 1, color: color, opacity: 0.3 },
          itemStyle: { color: color },
          // 悬停时把这一条加粗、其余压暗 —— 500 多条线里靠这个认出是谁
          emphasis: { focus: "series", lineStyle: { width: 2, opacity: 1 } },
          blur: { lineStyle: { opacity: 0.05 } }
        };
      });
      var hoverIdx = -1;   // 当前高亮的那条线
      var el = ch.getDom();
      if (!el._bdMouse) {
        // 鼠标的纵向位置（相对画布）—— ECharts 的 updateAxisPointer 事件**不带**鼠标坐标（实测过）
        el._bdMouse = { y: null };
        el.addEventListener("mousemove", function (e) { el._bdMouse.y = e.offsetY; });
        el.addEventListener("mouseleave", function () { el._bdMouse.y = null; });
      }
      var mouse = el._bdMouse;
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
          // 类目轴触发：一次拿到当天**全部**板块的值，再在 formatter 里挑
          // 「离鼠标最近的那条」+ 当日流入 / 流出各前 3
          //（item 触发在没有 symbol 的线上不工作，实测过）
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
              " 个板块有数据</div>";
            var near = null, best = nearest(i);
            rows.forEach(function (r) { if (r.idx === best) near = r; });
            if (near) {
              html += '<div style="font-weight:600;margin-bottom:5px">' + esc(near.name) +
                "　" + fmtMoney(near.v) + "</div>";
            }
            var ins = rows.filter(function (r) { return r.v > 0; })
              .sort(function (a, b) { return b.v - a.v; }).slice(0, 3);
            var outs = rows.filter(function (r) { return r.v < 0; })
              .sort(function (a, b) { return a.v - b.v; }).slice(0, 3);
            html += '<div style="font-size:11px;color:' + UP + '">' + tipLabels[0] + "</div>";
            ins.forEach(function (r) {
              html += '<div style="font-size:11px">' + esc(r.name) + "　" + fmtMoney(r.v) + "</div>";
            });
            html += '<div style="font-size:11px;color:' + DOWN + ';margin-top:3px">' + tipLabels[1] + "</div>";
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
      // 悬停：把离鼠标最近的那条线加粗、其余压暗 —— 500 多条线里靠这个认出是谁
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

  // 图例：全部板块逐项列出（色点 + 名称）。每日 / 累计两张图**共用一份**；
  // 悬停图例时两张图里的同一条线一起高亮（2026-12-19 用户要求）
  function renderBoardLegend(legendId, boards, chartIds) {
    var lg = $(legendId);
    if (!lg) return;
    var chs = chartIds.map(function (id) { return getChart(id); }).filter(Boolean);
    lg.innerHTML = boards.map(function (b, i) {
      var c = /^#[0-9a-f]{6}$/i.test(b.color || "") ? b.color : MUTED;
      return '<span class="em-bd-chip" data-i="' + i + '"><i style="background:' + c +
        '"></i>' + esc(b.name) + "</span>";
    }).join("");
    if (!lg._bdBound) {
      lg._bdBound = true;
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
        var t = e.target && e.target.closest ? e.target.closest(".em-bd-chip") : null;
        if (!t) return;
        var i = parseInt(t.getAttribute("data-i"), 10);
        if (!isNaN(i)) setHi(i);
      });
      lg.addEventListener("mouseleave", function () { setHi(-1); });
    }
  }

  var bdLinked = {};   // 已建立光标联动的图对（同一对图只 connect 一次）

  // 每日净额与累计净额横轴相同（同一组交易日）→ 光标联动：
  // 悬停一张时另一张的指示线、提示框同步到同一天（2026-12-20 用户要求；ECharts 的 connect，同 group 共享动作）
  function linkBdPair(kind) {
    var a = getChart(BD_CHART[kind].daily), b = getChart(BD_CHART[kind].cum);
    if (!a || !b || !window.echarts || !window.echarts.connect) return;
    var gid = "em-bd-" + kind;
    a.group = gid;
    b.group = gid;
    if (!bdLinked[gid]) {
      bdLinked[gid] = true;
      window.echarts.connect(gid);
    }
  }

  function renderBoardDaily(d) {
    var dates = d.dates || [];
    var n = dates.length;
    var totalBoards = 0;
    ["industry", "concept"].forEach(function (kind) {
      var boards = d[kind] || [];
      totalBoards += boards.length;
      // 每日净额
      drawBoardLines(BD_CHART[kind].daily, boards, dates,
                     function (b) { return b.values; }, ["当日流入最多", "当日流出最多"]);
      // 累计净额：从窗口第一天起逐日累加（缺数据的日子按 0 计入，线不断）
      var cums = boards.map(function (b) {
        var acc = 0;
        return b.values.map(function (v) { acc += v || 0; return acc; });
      });
      drawBoardLines(BD_CHART[kind].cum, boards, dates,
                     function (b, i) { return cums[i]; }, ["累计流入最多", "累计流出最多"]);
      linkBdPair(kind);   // 每日 ↔ 累计 两张图光标联动
      // 两张图共用一份图例（同一个板块在两张图里是同一个颜色）
      renderBoardLegend(BD_LEGEND[kind], boards, [BD_CHART[kind].daily, BD_CHART[kind].cum]);
      var inN = 0, outN = 0;
      cums.forEach(function (c) {
        var last = c.length ? c[c.length - 1] : 0;
        if (last > 0) inN++; else if (last < 0) outN++;
      });
      setMeta(BD_META[kind], boards.length + " 个板块 · 每个板块一个固定颜色 · 期末累计净流入 " +
        inN + " / 净流出 " + outN);
    });
    setMeta("em-bd-meta",
      (dates.length ? dates[dates.length - 1] : "--") + " · " + n + " 个交易日（Day0 ~ Day" +
      Math.max(0, n - 1) + "）· 共 " + totalBoards + " 个板块", false);
  }

  // ============================================================
  // 3) 全市场主力资金排行
  // ============================================================
  function rankRows() {
    var items = (state.ranking && state.ranking.items) || [];
    var f = state.filter;
    if (!f) return items;
    return items.filter(function (it) {
      return it.code.indexOf(f) >= 0 || (it.name || "").indexOf(f) >= 0;
    });
  }

  // 表头点击排序（2026-12-22 用户要求）：点击循环 降序 → 正序 → 默认（接口原始顺序）
  function rankNum(v) {
    if (v === null || v === undefined || v === "") return null;
    var n = Number(v);
    return isNaN(n) ? null : n;
  }
  function rankGetter(it, key) {
    if (!it) return null;
    if (key === "code") return it.code || "";
    if (key === "name") return it.name || "";
    return rankNum(it[key]);
  }

  function renderRank() {
    var tb = $("em-rank-table");
    if (!tb) return;
    var rows = rankRows();
    if (window.TableSort) rows = window.TableSort.sort("em-rank", rows, rankGetter);
    function thAttr(key) {
      return window.TableSort ? window.TableSort.attr("em-rank", key) : "";
    }
    var head = '<thead><tr>' +
      '<th class="l"' + thAttr("code") + '>代码</th>' +
      '<th class="l"' + thAttr("name") + '>名称</th>' +
      "<th" + thAttr("price") + ">最新价</th>" +
      "<th" + thAttr("change_pct") + ">涨跌幅</th>" +
      "<th" + thAttr("main_net") + ">主力净流入</th>" +
      "<th" + thAttr("main_ratio") + ">主力占比</th>" +
      "<th" + thAttr("super_net") + ">超大单</th>" +
      "<th" + thAttr("large_net") + ">大单</th>" +
      "<th" + thAttr("medium_net") + ">中单</th>" +
      "<th" + thAttr("small_net") + ">小单</th>" +
      "<th" + thAttr("amount") + ">成交额</th></tr></thead>";
    var body = rows.map(function (it) {
      var sel = state.selected === it.code ? " is-sel" : "";
      return '<tr data-code="' + esc(it.code) + '" data-dash="' + esc(it.dash) +
        '" data-name="' + esc(it.name) + '" class="' + sel.trim() + '">' +
        '<td class="l code">' + esc(it.code) + "</td>" +
        '<td class="l name">' + esc(it.name) + "</td>" +
        "<td>" + fmtPrice(it.price) + "</td>" +
        '<td class="' + cls(it.change_pct) + '">' + fmtPct(it.change_pct) + "</td>" +
        '<td class="main ' + cls(it.main_net) + '">' + fmtMoney(it.main_net) + "</td>" +
        '<td class="dim">' + fmtPct(it.main_ratio) + "</td>" +
        '<td class="' + cls(it.super_net) + '">' + fmtMoney(it.super_net) + "</td>" +
        '<td class="' + cls(it.large_net) + '">' + fmtMoney(it.large_net) + "</td>" +
        '<td class="' + cls(it.medium_net) + '">' + fmtMoney(it.medium_net) + "</td>" +
        '<td class="' + cls(it.small_net) + '">' + fmtMoney(it.small_net) + "</td>" +
        '<td class="dim">' + fmtMoney(it.amount) + "</td></tr>";
    }).join("");
    tb.innerHTML = head + "<tbody>" +
      (body || '<tr><td class="l dim" colspan="11">没有匹配的标的</td></tr>') + "</tbody>";
    // 表格重渲染后把"表格 hover 联动"的高亮补回来（dashboard.html 里的 __tableHoverSync）
    if (window.__tableHoverSync) window.__tableHoverSync();
    var r = state.ranking || {};
    setMeta("em-rank-meta",
      "显示前 " + rows.length + " 只 · 全市场 " + (r.total || "--") + " 只 · 数据来自东方财富" +
      (r.ts ? " · 行情 " + fmtClock(r.ts) : ""), false);
  }

  function openStock(dash, name, code) {
    state.selected = code || null;
    renderRank();
    var SD = window.StockDrawer;
    if (SD && SD.open) SD.open(dash, name || "", [], [], "day", "");
  }

  function bindRank() {
    var tb = $("em-rank-table");
    if (tb) {
      tb.addEventListener("click", function (e) {
        var tr = e.target && e.target.closest ? e.target.closest("tr[data-code]") : null;
        if (!tr) return;
        openStock(tr.getAttribute("data-dash"), tr.getAttribute("data-name"),
                  tr.getAttribute("data-code"));
      });
    }
    var sort = $("em-sort"), order = $("em-order"), num = $("em-n");
    function reload() {
      if (sort) rankQuery.sort = sort.value;
      if (order) rankQuery.order = order.value;
      if (num) rankQuery.n = parseInt(num.value, 10) || 50;
      due.ranking = 0;
      loadRanking();
    }
    [sort, order, num].forEach(function (el) { if (el) el.addEventListener("change", reload); });

    // ---- 搜索：本地过滤已加载的行 + 全市场建议（代码 / 拼音 / 中文名）----
    var box = $("em-q"), sug = $("em-suggest");
    if (!box || !sug) return;
    var timer = null, active = -1;
    function items() { return sug.querySelectorAll(".it"); }
    function close() { sug.hidden = true; active = -1; }
    function pick(el) {
      if (!el) return;
      close();
      box.value = "";
      state.filter = "";
      openStock(el.getAttribute("data-dash"), el.getAttribute("data-name"),
                el.getAttribute("data-code"));
    }
    function show(list) {
      if (!list.length) { close(); return; }
      sug.innerHTML = list.map(function (x) {
        return '<div class="it" data-code="' + esc(x.code) + '" data-dash="' + esc(x.dash) +
          '" data-name="' + esc(x.name) + '"><span class="c">' + esc(x.code) +
          '</span><span class="n">' + esc(x.name) + '</span>' +
          '<span class="hint">打开 K 线</span></div>';
      }).join("");
      sug.hidden = false;
      active = -1;
    }
    box.addEventListener("input", function () {
      var q = box.value.trim();
      state.filter = q;
      renderRank();
      clearTimeout(timer);
      if (!q) { close(); return; }
      timer = setTimeout(function () {
        fetch("/api/em/search?q=" + encodeURIComponent(q), { cache: "no-store" })
          .then(function (r) { return r.json(); })
          .then(function (d) { show((d && d.data && d.data.items) || []); })
          .catch(function () { close(); });
      }, 250);
    });
    box.addEventListener("keydown", function (e) {
      var list = items();
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        if (!list.length) return;
        e.preventDefault();
        active = e.key === "ArrowDown"
          ? (active + 1) % list.length
          : (active - 1 + list.length) % list.length;
        Array.prototype.forEach.call(list, function (el, i) {
          el.classList.toggle("is-active", i === active);
        });
      } else if (e.key === "Enter") {
        e.preventDefault();
        pick(list[active >= 0 ? active : 0]);
      } else if (e.key === "Escape") {
        close();
      }
    });
    sug.addEventListener("click", function (e) {
      var el = e.target && e.target.closest ? e.target.closest(".it") : null;
      pick(el);
    });
    document.addEventListener("click", function (e) {
      if (!sug.contains(e.target) && e.target !== box) close();
    });
  }

  // ============================================================
  // 取数与刷新
  // ============================================================
  function fetchJson(path) {
    return fetch(path, { cache: "no-store" }).then(function (r) {
      return r.json().then(function (d) { return { s: r.status, d: d }; });
    });
  }
  function reject(o) {
    return new Error((o.d && (o.d.message || o.d.error)) || ("HTTP " + o.s));
  }

  function cadence() {
    var el = $("em-refresh");
    var v = el ? parseInt(el.value, 10) : DEFAULT_REFRESH;
    return isNaN(v) ? DEFAULT_REFRESH : v;
  }
  function intervalFor(key) {
    var c = cadence();
    if (!c) return 0;
    // 板块多周期 / 每日净额读的是收盘后生成的静态文件：休市降频反而会错过当天新快照，
    // 所以它们不乘 OFF_HOURS_SLOWDOWN（15 分钟轮询一次文件，成本可忽略）。
    if (key === "boardmulti" || key === "boarddaily") return Math.max(c, FLOOR[key]);
    return Math.max(c, FLOOR[key]) * (state.isTrading ? 1 : OFF_HOURS_SLOWDOWN);
  }
  function schedule(key) {
    var iv = intervalFor(key);
    due[key] = iv ? Date.now() + iv * 1000 : 0;
  }

  // 盘中判定：交易日（北京时间）且行情时间戳够新
  function detectTrading(ts) {
    var wd = bjWeekday();
    if (wd === 0 || wd === 6) return false;
    if (!ts) return false;
    return (Date.now() / 1000 - ts) < TRADING_MAX_AGE;
  }

  function markOk(key) {
    state.lastOk[key] = fmtClock(Math.floor(Date.now() / 1000));
    delete state.lastErr[key];
    updateStatus();
  }
  function markErr(key, e) {
    state.lastErr[key] = (e && e.message) || "网络错误";
    updateStatus();
  }

  function updateStatus() {
    var el = $("em-status");
    if (!el) return;
    var c = cadence();
    var errs = Object.keys(state.lastErr);
    var txt;
    if (!c) {
      txt = "自动刷新已关闭";
    } else {
      var iv = Math.max(c, FLOOR.ranking) * (state.isTrading ? 1 : OFF_HOURS_SLOWDOWN);
      txt = (state.isTrading ? "盘中" : "休市 · 降频 ×" + OFF_HOURS_SLOWDOWN) +
        " · 每 " + iv + "s";
      var ok = state.lastOk.ranking || state.lastOk.top20 || state.lastOk.multi;
      if (ok) txt += " · 刷新成功 " + ok;
    }
    if (errs.length) txt += " · 刷新失败（图为上次成功数据）";
    el.textContent = txt;
    el.classList.toggle("is-err", errs.length > 0);
  }

  function loadRanking() {
    if (busy.ranking) return;
    busy.ranking = true;
    var q = "/api/em/ranking?order=" + rankQuery.order + "&n=" + rankQuery.n +
            "&sort=" + rankQuery.sort;
    fetchJson(q).then(function (o) {
      if (o.s !== 200 || !o.d || o.d.ok !== true) throw reject(o);
      state.ranking = o.d.data;
      state.isTrading = detectTrading(o.d.data.ts);
      renderRank();
      markOk("ranking");
    }).catch(function (e) {
      markErr("ranking", e);
      setMeta("em-rank-meta", "刷新失败：" + state.lastErr.ranking + "（保留上一版）", true);
    }).then(function () {
      busy.ranking = false;
      schedule("ranking");
    });
  }

  function loadTop20() {
    if (busy.top20) return;
    busy.top20 = true;
    fetchJson("/api/em/top20-flow").then(function (o) {
      if (o.s !== 200 || !o.d || o.d.ok !== true) throw reject(o);
      state.top20 = o.d.data;
      renderTop20(o.d.data);
      markOk("top20");
    }).catch(function (e) {
      markErr("top20", e);
      setMeta("em-top20-meta", "刷新失败：" + state.lastErr.top20 + "（图为上次成功数据）", true);
    }).then(function () {
      busy.top20 = false;
      schedule("top20");
    });
  }

  // 行业 + 概念各 40 个板块，两路并行取；**各自独立降级**（一路挂了不连累另一路）
  function loadBoard() {
    if (busy.board) return;
    busy.board = true;
    var kinds = ["industry", "concept"];
    Promise.all(kinds.map(function (k) {
      return fetchJson("/api/em/top20-board?kind=" + k);
    })).then(function (rs) {
      var firstErr = null, okN = 0, total = 0;
      rs.forEach(function (o, i) {
        var kind = kinds[i];
        if (o.s !== 200 || !o.d || o.d.ok !== true) {
          var e = reject(o);
          firstErr = firstErr || e;
          setMeta(BOARD_META[kind],
            "刷新失败：" + e.message + "（图为上次成功数据）", true);
          return;
        }
        state.board[kind] = o.d.data;
        renderBoard(kind, o.d.data);
        okN++;
        total += ((o.d.data.inflow || []).length + (o.d.data.outflow || []).length);
      });
      setMeta("em-board-meta",
        okN === kinds.length
          ? "行业 + 概念共 " + total + " 个板块 · 抓取 " + fmtClock(Math.floor(Date.now() / 1000))
          : "刷新失败（部分图为上次成功数据）", okN !== kinds.length);
      if (firstErr) markErr("board", firstErr); else markOk("board");
    }).catch(function (e) {
      markErr("board", e);
    }).then(function () {
      busy.board = false;
      schedule("board");
    });
  }

  function loadMulti() {
    if (busy.multi) return;
    busy.multi = true;
    fetchJson("/api/em/top20-multi").then(function (o) {
      if (o.s !== 200 || !o.d || o.d.ok !== true) throw reject(o);
      state.multi = o.d.data;
      renderMulti(o.d.data);
      markOk("multi");
    }).catch(function (e) {
      markErr("multi", e);
      setMeta("em-multi-meta", "刷新失败：" + state.lastErr.multi + "（图为上次成功数据）", true);
    }).then(function () {
      busy.multi = false;
      schedule("multi");
    });
  }

  function loadBoardMulti() {
    if (busy.boardmulti) return;
    busy.boardmulti = true;
    fetchJson("/api/em/board-multi").then(function (o) {
      if (o.s !== 200 || !o.d || o.d.ok !== true) throw reject(o);
      state.boardmulti = o.d.data;
      renderBoardMulti(o.d.data);
      markOk("boardmulti");
    }).catch(function (e) {
      markErr("boardmulti", e);
      setMeta("em-bm-meta",
        "刷新失败：" + state.lastErr.boardmulti + "（图为上次成功数据）", true);
    }).then(function () {
      busy.boardmulti = false;
      schedule("boardmulti");
    });
  }

  function loadBoardDaily() {
    if (busy.boarddaily) return;
    busy.boarddaily = true;
    fetchJson("/api/em/board-daily").then(function (o) {
      if (o.s !== 200 || !o.d || o.d.ok !== true) throw reject(o);
      state.boarddaily = o.d.data;
      renderBoardDaily(o.d.data);
      markOk("boarddaily");
    }).catch(function (e) {
      markErr("boarddaily", e);
      setMeta("em-bd-meta",
        "刷新失败：" + state.lastErr.boarddaily + "（图为上次成功数据）", true);
    }).then(function () {
      busy.boarddaily = false;
      schedule("boarddaily");
    });
  }

  // 全市场热力图（2026-12-24 用户要求）：面积 = 总市值，颜色 = 当日涨跌幅。
  // 数据来自 /api/em/heatmap（东财 clist 全量分页，服务端缓存 60s）。
  function loadHeatmap() {
    if (busy.heatmap) return;
    busy.heatmap = true;
    fetchJson("/api/em/heatmap").then(function (o) {
      if (o.s !== 200 || !o.d || o.d.ok !== true) throw reject(o);
      var d = o.d.data;
      state.heatmap = d;
      if (d.ts) state.isTrading = detectTrading(d.ts);
      if (window.MarketHeatmap) {
        window.MarketHeatmap.render(d, function (dash, name, code) {
          openStock(dash, name, code);
        });
      }
      var up = 0, down = 0, flat = 0, noPx = 0;
      (d.stocks || []).forEach(function (s) {
        var v = s.change_pct;
        if (v === null || v === undefined || !isFinite(v)) { noPx++; return; }
        if (v > 0) up++; else if (v < 0) down++; else flat++;
      });
      setMeta("hm-meta",
        (d.count || 0) + " 只 · " + (d.industry_count || 0) + " 个行业 · 上涨 " +
        up + " / 下跌 " + down + " / 平盘 " + flat +
        (noPx ? " / 停牌 " + noPx : "") +
        " · 行情 " + (d.ts ? fmtDay(d.ts) + " " + fmtClock(d.ts) : "--") +
        " · 抓取 " + fmtClock(d.fetched_at) +
        (d.partial ? " · 部分分页失败" : ""), false);
      markOk("heatmap");
    }).catch(function (e) {
      markErr("heatmap", e);
      if (!state.heatmap) {
        var em = $("hm-empty");
        if (em) {
          em.hidden = false;
          em.textContent = "热力图加载失败：" + state.lastErr.heatmap;
        }
      }
      setMeta("hm-meta", "刷新失败：" + state.lastErr.heatmap +
        (state.heatmap ? "（保留上一版）" : ""), true);
    }).then(function () {
      busy.heatmap = false;
      schedule("heatmap");
    });
  }

  var LOADER = { heatmap: loadHeatmap, ranking: loadRanking, top20: loadTop20,
                 board: loadBoard, multi: loadMulti, boardmulti: loadBoardMulti,
                 boarddaily: loadBoardDaily };

  function tick() {
    if (!cadence()) return;
    var now = Date.now();
    Object.keys(LOADER).forEach(function (k) {
      if (due[k] && now >= due[k] && !busy[k]) LOADER[k]();
    });
  }

  function refreshAll() {
    due = { heatmap: 0, ranking: 0, top20: 0, board: 0, multi: 0, boardmulti: 0, boarddaily: 0 };
    loadHeatmap();
    loadRanking();
    loadTop20();
    loadBoard();
    loadMulti();
    loadBoardMulti();
    loadBoardDaily();
  }

  // ============================================================
  // 启动
  // ============================================================
  function start() {
    if (!$("em-top20")) return;        // 不是看板页
    var SD = window.StockDrawer;
    if (SD && SD.mount) { SD.mount(); SD.init({}); }
    bindRank();
    if (window.TableSort) window.TableSort.on("em-rank", renderRank);
    var sel = $("em-refresh");
    if (sel) {
      sel.value = String(DEFAULT_REFRESH);
      sel.addEventListener("change", function () {
        // 换了节奏 → 立刻按新节奏重排（关掉就停掉全部三块）
        due = { heatmap: 0, ranking: 0, top20: 0, board: 0, multi: 0, boardmulti: 0, boarddaily: 0 };
        updateStatus();
        if (cadence()) refreshAll();
      });
    }
    Object.keys(charts).forEach(function (id) { charts[id].dispose(); delete charts[id]; });
    refreshAll();
    setInterval(tick, 1000);
    // 后台标签的定时器会被浏览器节流；切回来立刻补一次
    document.addEventListener("visibilitychange", function () {
      if (document.visibilityState === "visible" && cadence()) refreshAll();
    });
    var raf = null;
    window.addEventListener("resize", function () {
      if (raf) return;
      raf = requestAnimationFrame(function () {
        raf = null;
        Object.keys(charts).forEach(function (id) { charts[id].resize({ silent: true }); });
        // 多周期的图例换行数依赖宽度 → 重画一次
        if (state.multi) renderMulti(state.multi);
        if (state.boardmulti) renderBoardMulti(state.boardmulti);
      });
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();
