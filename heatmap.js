/* ============================================================
   全市场热力图（涨跌幅 × 市值）—— 资金流看板顶部
   ============================================================
   · 方块**面积** = 总市值（缺总市值时退到流通市值）
   · 方块**颜色** = 当日涨跌幅（红涨绿跌，A 股惯例；0% / 停牌 = 中性灰）
   · 按东方财富行业（f100）分组：外层 squarified treemap 分行业，内层再分个股；
     行业头带显示行业名 + 市值加权涨跌幅。
   · 纯 Canvas 绘制（约 5200 只股票），无第三方依赖；悬停提示、点击开侧栏 K 线。

   对外暴露 window.MarketHeatmap：
     render(data, onPick)    data = /api/em/heatmap 的 data；onPick(dash, name, code)
     resize()                容器尺寸变化后重排
     colorFor(pct)           涨跌幅 → 色档
     squarify(items, x,y,w,h) 纯函数（单测用）
     buildLayout(stocks, W, H) 纯函数（单测用）
   ============================================================ */
(function (global) {
  "use strict";

  // 涨跌幅色档（边界与参考图一致：±3% / ±7%）。0% 与停牌用中性灰。
  // 明度经过挑选：除最深一档绿（亮底配深字）外，浅色字与底色的对比度 ≥ 4.5:1。
  var BINS = [
    { lo: -Infinity, hi: -7, color: "#14a374", label: "≤-7%" },
    { lo: -7, hi: -3, color: "#1a7e60", label: "-7%~-3%" },
    { lo: -3, hi: 0, color: "#1c5546", label: "-3%~0%" },
    { lo: 0, hi: 0, color: "#48526a", label: "0% / 停牌" },
    { lo: 0, hi: 3, color: "#73313d", label: "0%~+3%" },
    { lo: 3, hi: 7, color: "#a83242", label: "+3%~+7%" },
    { lo: 7, hi: Infinity, color: "#d42c42", label: "≥+7%" }
  ];
  var FLAT_COLOR = BINS[3].color;
  var GAP_BG = "#0a0e15";
  var FONT = '-apple-system, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif';
  var TEXT_LIGHT = "#f2f5fa";
  var TEXT_DARK = "#0b1016";

  // ---------- 数值格式化 ----------
  function fmtPct(v) {
    if (v === null || v === undefined || !isFinite(v)) return "停牌";
    return (v > 0 ? "+" : "") + v.toFixed(2) + "%";
  }
  function fmtPrice(v) {
    return (v === null || v === undefined || !isFinite(v)) ? "--" : v.toFixed(2);
  }
  function fmtMv(v) {
    if (v === null || v === undefined || !isFinite(v)) return "--";
    if (Math.abs(v) >= 1e12) return (v / 1e12).toFixed(2) + " 万亿";
    if (Math.abs(v) >= 1e8) return (v / 1e8).toLocaleString("zh-CN", {
      minimumFractionDigits: 2, maximumFractionDigits: 2 }) + " 亿";
    return (v / 1e4).toFixed(0) + " 万";
  }
  function fmtMoney(v) {
    if (v === null || v === undefined || !isFinite(v)) return "--";
    if (Math.abs(v) >= 1e8) return (v / 1e8).toFixed(2) + " 亿";
    if (Math.abs(v) >= 1e4) return (v / 1e4).toFixed(0) + " 万";
    return v.toFixed(0);
  }
  function esc(s) {
    return String(s === null || s === undefined ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }
  function shortInd(name) {
    return String(name || "其他").replace(/[ⅡⅢ]$/, "");
  }

  // ---------- 颜色 ----------
  function colorFor(pct) {
    if (pct === null || pct === undefined || !isFinite(pct)) return FLAT_COLOR;
    if (pct <= -7) return BINS[0].color;
    if (pct < -3) return BINS[1].color;
    if (pct < 0) return BINS[2].color;
    if (pct === 0) return FLAT_COLOR;
    if (pct < 3) return BINS[4].color;
    if (pct < 7) return BINS[5].color;
    return BINS[6].color;
  }
  function lum(hex) {
    var r = parseInt(hex.slice(1, 3), 16) / 255;
    var g = parseInt(hex.slice(3, 5), 16) / 255;
    var b = parseInt(hex.slice(5, 7), 16) / 255;
    function f(c) { return c <= 0.04045 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4); }
    return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
  }
  function textColorFor(bg) {
    // 亮底（最深的绿色档）用深字，其余用浅字 —— 保证标签可读
    var l = lum(bg);
    var cw = (1.0 + 0.05) / (l + 0.05);
    return cw >= 4.5 ? TEXT_LIGHT : TEXT_DARK;
  }

  // ============================================================
  // Squarified treemap（Bruls et al.）
  // ============================================================
  function worstRatio(areas, sum, side) {
    if (!areas.length || sum <= 0 || side <= 0) return Infinity;
    var mx = 0, mn = Infinity;
    for (var i = 0; i < areas.length; i++) {
      if (areas[i] > mx) mx = areas[i];
      if (areas[i] < mn) mn = areas[i];
    }
    if (mn <= 0) return Infinity;
    var s2 = sum * sum, w2 = side * side;
    return Math.max((w2 * mx) / s2, s2 / (w2 * mn));
  }

  // items: [{value, ...}] → [{item, x, y, w, h}]（按 value 降序铺满 rect）
  function squarify(items, x, y, w, h) {
    var list = [];
    for (var i = 0; i < (items || []).length; i++) {
      var it = items[i];
      if (it && isFinite(it.value) && it.value > 0) list.push(it);
    }
    if (!list.length || !(w > 0) || !(h > 0)) return [];
    list.sort(function (a, b) { return b.value - a.value; });
    var total = 0;
    for (var j = 0; j < list.length; j++) total += list[j].value;
    var scale = (w * h) / total;
    var rest = list.map(function (it) { return { it: it, area: it.value * scale }; });

    var out = [], rx = x, ry = y, rw = w, rh = h;
    var idx = 0;
    while (idx < rest.length) {
      if (rw <= 0.001 || rh <= 0.001) break;
      var side = Math.min(rw, rh);
      var row = [], sum = 0, best = Infinity, areas = [];
      while (idx < rest.length) {
        var a = rest[idx].area;
        areas.push(a);
        var trialSum = sum + a;
        var wr = worstRatio(areas, trialSum, side);
        if (!row.length || wr <= best) {
          row.push(rest[idx]);
          sum = trialSum;
          best = wr;
          idx++;
        } else {
          areas.pop();
          break;
        }
      }
      if (!row.length) break;
      if (rw >= rh) {
        // 竖条：沿短边（高）铺开，条宽 = sum / rh
        var sw = Math.min(sum / rh, rw);
        var yy = ry;
        for (var k = 0; k < row.length; k++) {
          var hh = (k === row.length - 1) ? (ry + rh - yy) : (sw > 0 ? row[k].area / sw : 0);
          out.push({ item: row[k].it, x: rx, y: yy, w: sw, h: hh });
          yy += hh;
        }
        rx += sw;
        rw -= sw;
      } else {
        // 横条：沿短边（宽）铺开，条高 = sum / rw
        var sh = Math.min(sum / rw, rh);
        var xx = rx;
        for (var m = 0; m < row.length; m++) {
          var ww = (m === row.length - 1) ? (rx + rw - xx) : (sh > 0 ? row[m].area / sh : 0);
          out.push({ item: row[m].it, x: xx, y: ry, w: ww, h: sh });
          xx += ww;
        }
        ry += sh;
        rh -= sh;
      }
    }
    return out;
  }

  // ============================================================
  // 布局：行业分组 → 组内个股
  // ============================================================
  function buildLayout(stocks, W, H) {
    var groupsMap = {}, order = [];
    for (var i = 0; i < (stocks || []).length; i++) {
      var s = stocks[i];
      if (!s) continue;
      var mv = s.market_cap;
      if (!(mv > 0)) mv = s.total_mv;
      if (!(mv > 0)) mv = s.float_mv;
      if (!(mv > 0) || !isFinite(mv)) continue;
      var ind = s.industry || "其他";
      if (!groupsMap[ind]) {
        groupsMap[ind] = { name: ind, value: 0, pctW: 0, pctV: 0, stocks: [] };
        order.push(ind);
      }
      var g = groupsMap[ind];
      var item = {
        code: s.code, name: s.name || s.code, dash: s.dash || "",
        price: s.price, change_pct: s.change_pct, amount: s.amount,
        total_mv: s.total_mv, float_mv: s.float_mv,
        industry: ind, value: mv
      };
      g.value += mv;
      if (s.change_pct !== null && s.change_pct !== undefined && isFinite(s.change_pct)) {
        g.pctW += s.change_pct * mv;
        g.pctV += mv;
      }
      g.stocks.push(item);
    }
    var gList = order.map(function (k) {
      var g = groupsMap[k];
      g.pct = g.pctV > 0 ? g.pctW / g.pctV : null;
      g.stocks.sort(function (a, b) { return b.value - a.value; });
      return g;
    });
    var groupsOut = [], tilesOut = [];
    var pad = 1.5;
    var gRects = squarify(gList, pad, pad, Math.max(0, W - pad * 2), Math.max(0, H - pad * 2));
    gRects.forEach(function (gr) {
      var g = gr.item;
      var gx = gr.x + 0.5, gy = gr.y + 0.5;
      var gw = Math.max(0, gr.w - 1), gh = Math.max(0, gr.h - 1);
      if (gw < 1 || gh < 1) return;
      // 行业头带：够宽够高才画，太小的组只画色块。
      // ⚠️ 头带是**叠加**在方块区顶部的（不预留高度）—— 预留会把 9%~11% 的
      //    热力图面积白白吃掉（129 个行业实测），叠加后面积全部留给个股。
      var hh = (gw >= 52 && gh >= 26) ? 15 : 0;
      var outG = {
        name: g.name, label: shortInd(g.name), pct: g.pct,
        value: g.value, count: g.stocks.length,
        x: gx, y: gy, w: gw, h: gh, headerH: hh
      };
      groupsOut.push(outG);
      var tRects = squarify(g.stocks, gx, gy, gw, gh);
      tRects.forEach(function (tr) {
        if (tr.w < 0.6 || tr.h < 0.6) return;
        var bg = colorFor(tr.item.change_pct);
        tilesOut.push({
          x: tr.x, y: tr.y, w: tr.w, h: tr.h,
          headBottom: hh > 0 ? gy + hh : 0,
          stock: tr.item, color: bg, textColor: textColorFor(bg)
        });
      });
    });
    return { groups: groupsOut, tiles: tilesOut };
  }

  // ============================================================
  // 渲染
  // ============================================================
  var state = {
    data: null, onPick: null,
    canvas: null, ctx: null, base: null, bctx: null,
    stage: null, tip: null, empty: null, legend: null,
    tiles: [], groups: [], W: 0, H: 0, dpr: 1,
    hover: -1, bound: false, raf: 0
  };

  function getEls() {
    var stage = document.getElementById("hm-stage");
    if (!stage) return false;
    if (!state.bound || state.stage !== stage) {
      state.stage = stage;
      state.canvas = document.getElementById("hm-canvas");
      state.tip = document.getElementById("hm-tip");
      state.empty = document.getElementById("hm-empty");
      state.legend = document.getElementById("hm-legend");
      state.base = document.createElement("canvas");
      if (!state.canvas) return false;
      bindCanvas();
      state.bound = true;
    }
    return true;
  }

  function renderLegend() {
    var el = document.getElementById("hm-legend");
    if (!el) return;
    el.innerHTML = BINS.map(function (b) {
      return '<span class="hm-lg-item"><i style="background:' + b.color + '"></i>' +
        esc(b.label) + "</span>";
    }).join("");
  }

  function truncate(ctx, text, maxW) {
    if (maxW <= 0) return "";
    if (ctx.measureText(text).width <= maxW) return text;
    var s = text;
    while (s.length > 1 && ctx.measureText(s + "…").width > maxW) s = s.slice(0, -1);
    return s + "…";
  }

  function drawScene(ctx, W, H) {
    ctx.clearRect(0, 0, W, H);
    ctx.fillStyle = GAP_BG;
    ctx.fillRect(0, 0, W, H);

    // 1) 个股方块底色
    var tiles = state.tiles;
    for (var i = 0; i < tiles.length; i++) {
      var t = tiles[i];
      var g = (t.w > 2.4 && t.h > 2.4) ? 0.5 : 0;
      ctx.fillStyle = t.color;
      ctx.fillRect(t.x + g, t.y + g, Math.max(0.5, t.w - g * 2), Math.max(0.5, t.h - g * 2));
    }

    // 2) 方块标签（只给足够大的方块画，避免糊成一团）
    for (var k = 0; k < tiles.length; k++) {
      var tt = tiles[k];
      if (tt.w < 30 || tt.h < 16) continue;
      var s = tt.stock;
      var showPct = tt.h >= 30 && tt.w >= 46;
      var big = tt.w >= 86 && tt.h >= 48;
      var nameFont = (big ? 12 : 10.5);
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillStyle = tt.textColor;
      var cx = tt.x + tt.w / 2, cy = tt.y + tt.h / 2;
      // 文字会压到行业头带上的小方块（贴近组顶部）直接不画，避免半截字
      if (tt.headBottom && cy - (showPct ? 13 : 7) < tt.headBottom) continue;
      if (showPct) {
        ctx.font = "600 " + nameFont + "px " + FONT;
        var nm = truncate(ctx, s.name, tt.w - 8);
        ctx.fillText(nm, cx, cy - (big ? 7 : 6));
        ctx.font = "500 " + (big ? 11 : 9.5) + "px " + FONT;
        ctx.fillText(fmtPct(s.change_pct), cx, cy + (big ? 7 : 6));
      } else if (tt.h >= 20 && tt.w >= 44) {
        ctx.font = "500 10px " + FONT;
        ctx.fillText(truncate(ctx, s.name, tt.w - 6), cx, cy);
      }
    }

    // 3) 行业头带（**最后画**：叠加在每个组区域顶部，不占方块面积；
    //    放在方块标签之后，才能盖住顶沿那些会压到头带上的小方块文字）
    for (var j = 0; j < state.groups.length; j++) {
      var gr = state.groups[j];
      if (!(gr.headerH > 0)) continue;
      ctx.fillStyle = "#0b111c";
      ctx.fillRect(gr.x, gr.y, gr.w, gr.headerH);
      // 底部细线，和方块区隔开
      ctx.fillStyle = "rgba(255,255,255,.08)";
      ctx.fillRect(gr.x, gr.y + gr.headerH - 1, gr.w, 1);
      ctx.textBaseline = "middle";
      ctx.font = "600 11px " + FONT;
      var label = gr.label;
      var pctTxt = (gr.pct !== null && gr.pct !== undefined) ? fmtPct(gr.pct) : "";
      var fullNameW = ctx.measureText(label).width;
      ctx.font = "500 10px " + FONT;
      var pctW = pctTxt ? ctx.measureText(pctTxt).width : 0;
      // 只有「名称完整 + 涨跌幅」都放得下时才显示涨跌幅，否则只显示名称
      var showGrPct = pctTxt && (gr.w - 10 - pctW - 6) >= fullNameW;
      ctx.font = "600 11px " + FONT;
      var maxName = gr.w - 10 - (showGrPct ? pctW + 6 : 0);
      label = truncate(ctx, label, maxName);
      if (label.length >= 2) {
        ctx.textAlign = "left";
        ctx.fillStyle = "#dfe5f0";
        ctx.fillText(label, gr.x + 5, gr.y + gr.headerH / 2 + 0.5);
        if (showGrPct) {
          ctx.textAlign = "right";
          ctx.font = "500 10px " + FONT;
          ctx.fillStyle = "#9aa4b8";
          ctx.fillText(pctTxt, gr.x + gr.w - 5, gr.y + gr.headerH / 2 + 0.5);
        }
      }
    }
  }

  function paint() {
    var ctx = state.ctx, W = state.W, H = state.H;
    if (!ctx) return;
    ctx.clearRect(0, 0, W, H);
    if (state.base) ctx.drawImage(state.base, 0, 0, W, H);
    if (state.hover >= 0 && state.tiles[state.hover]) {
      var t = state.tiles[state.hover];
      ctx.save();
      ctx.fillStyle = "rgba(255,255,255,.10)";
      ctx.fillRect(t.x, t.y, t.w, t.h);
      ctx.strokeStyle = "rgba(255,255,255,.92)";
      ctx.lineWidth = 2;
      ctx.strokeRect(t.x + 1, t.y + 1, Math.max(0, t.w - 2), Math.max(0, t.h - 2));
      ctx.restore();
    }
  }

  function redraw() {
    if (!state.stage || !state.data) return;
    var W = Math.floor(state.stage.clientWidth);
    var H = Math.floor(state.stage.clientHeight);
    if (W < 10 || H < 10) return;
    var canvas = state.canvas, base = state.base;
    if (!canvas || !base) return;
    var dpr = Math.min(global.devicePixelRatio || 1, 2);
    state.W = W; state.H = H; state.dpr = dpr;

    var lay = buildLayout(state.data.stocks || [], W, H);
    state.tiles = lay.tiles;
    state.groups = lay.groups;
    state.hover = -1;

    base.width = Math.round(W * dpr);
    base.height = Math.round(H * dpr);
    state.bctx = base.getContext("2d");
    state.bctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    drawScene(state.bctx, W, H);

    canvas.width = Math.round(W * dpr);
    canvas.height = Math.round(H * dpr);
    canvas.style.width = W + "px";
    canvas.style.height = H + "px";
    state.ctx = canvas.getContext("2d");
    state.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    paint();
    hideTip();
  }

  function findTile(x, y) {
    var tiles = state.tiles;
    // 从大到小扫（布局顺序大致是由大到小）也无所谓，线性查找即可
    for (var i = 0; i < tiles.length; i++) {
      var t = tiles[i];
      if (x >= t.x && x <= t.x + t.w && y >= t.y && y <= t.y + t.h) return i;
    }
    return -1;
  }

  function evPos(e) {
    var r = state.canvas.getBoundingClientRect();
    return { x: e.clientX - r.left, y: e.clientY - r.top };
  }

  function hideTip() {
    if (state.tip) state.tip.hidden = true;
  }

  function showTip(idx, x, y) {
    var tip = state.tip;
    if (!tip) return;
    var s = state.tiles[idx].stock;
    var pct = s.change_pct;
    var pctCls = pct === null || pct === undefined ? "" : (pct > 0 ? "pos" : (pct < 0 ? "neg" : ""));
    var mv = s.total_mv > 0 ? s.total_mv : s.float_mv;
    var html = '<div class="hm-tip-head"><b>' + esc(s.name) + "</b>" +
      '<span class="hm-tip-code">' + esc(s.code) + "</span></div>" +
      '<div class="hm-tip-pct ' + pctCls + '">' + esc(fmtPct(pct)) + "</div>" +
      '<div class="hm-tip-grid">' +
      '<span>最新价</span><b>' + esc(fmtPrice(s.price)) + "</b>" +
      '<span>总市值</span><b>' + esc(fmtMv(mv)) + "</b>" +
      '<span>流通市值</span><b>' + esc(fmtMv(s.float_mv)) + "</b>" +
      '<span>成交额</span><b>' + esc(fmtMoney(s.amount)) + "</b>" +
      '<span>行业</span><b>' + esc(shortInd(s.industry)) + "</b>" +
      "</div>" +
      '<div class="hm-tip-foot">点击查看 K 线</div>';
    tip.innerHTML = html;
    tip.hidden = false;
    var tw = tip.offsetWidth, th = tip.offsetHeight;
    var W = state.W, H = state.H;
    var lx = x + 14, ly = y + 14;
    if (lx + tw > W - 4) lx = Math.max(4, x - tw - 14);
    if (ly + th > H - 4) ly = Math.max(4, y - th - 14);
    tip.style.left = lx + "px";
    tip.style.top = ly + "px";
  }

  function bindCanvas() {
    var canvas = state.canvas;
    if (!canvas) return;
    canvas.addEventListener("mousemove", function (e) {
      if (!state.tiles.length) return;
      var p = evPos(e);
      var idx = findTile(p.x, p.y);
      if (idx !== state.hover) {
        state.hover = idx;
        paint();
      }
      if (idx >= 0) {
        showTip(idx, p.x, p.y);
        canvas.style.cursor = "pointer";
      } else {
        hideTip();
        canvas.style.cursor = "default";
      }
    });
    canvas.addEventListener("mouseleave", function () {
      state.hover = -1;
      hideTip();
      canvas.style.cursor = "default";
      paint();
    });
    canvas.addEventListener("click", function (e) {
      if (!state.tiles.length) return;
      var p = evPos(e);
      var idx = findTile(p.x, p.y);
      if (idx < 0) return;
      var s = state.tiles[idx].stock;
      if (typeof state.onPick === "function") state.onPick(s.dash, s.name, s.code);
    });
  }

  function render(data, onPick) {
    if (!getEls()) return;
    state.data = data || { stocks: [] };
    state.onPick = onPick || null;
    state.tiles = [];
    state.groups = [];
    state.hover = -1;
    if (state.empty) {
      state.empty.hidden = true;
    }
    renderLegend();
    redraw();
  }

  function resize() {
    if (!state.data || !state.stage) return;
    var W = Math.floor(state.stage.clientWidth);
    var H = Math.floor(state.stage.clientHeight);
    if (W === state.W && H === state.H) return;
    redraw();
  }

  if (typeof window !== "undefined") {
    window.addEventListener("resize", function () {
      if (state.raf) cancelAnimationFrame(state.raf);
      state.raf = requestAnimationFrame(function () {
        state.raf = 0;
        resize();
      });
    });
  }

  global.MarketHeatmap = {
    render: render,
    resize: resize,
    colorFor: colorFor,
    textColorFor: textColorFor,
    squarify: squarify,
    buildLayout: buildLayout,
    fmtMv: fmtMv,
    fmtPct: fmtPct,
    BINS: BINS
  };
})(typeof window !== "undefined" ? window : globalThis);
