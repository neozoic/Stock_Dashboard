/* ============================================================
   顶栏共享片段：CN / US 时钟组 + 时段色条

   为什么抽出来：
   这三段 HTML（CN 组 + US 组）原来在 index.html / dashboard.html /
   select.html 各抄一份，约 90 行重复内容。
   麻烦不只在"抄三遍"—— 2026-12-05 那次 23/5 交易制度改造，
   就得同时改三个文件里的长 title 属性，漏一个页面就出现
   "首页写 23/5、选股页还写旧时段"的不一致。

   页面里只留一个占位元素：
     <span class="clock-groups"></span>

   加载顺序：common.js 必须排在 clock.js **之前**
   （clock.js 启动时要按 id 取这些元素）。
   ============================================================ */
(function () {

  var CLOCK_GROUPS_HTML = [
    '<span class="clock-group has-tl" title="北京时间 (UTC+8)&#10;A 股休市日按沪深北交易所 2026/2027 节假日休市安排（工作日闭市；周末不开市）">',
    '  <span class="clock-row">',
    '    <span class="clock-state" id="cn-state"><span class="dot"></span><span class="state-text">CN 检测中</span></span>',
    '    <span class="clock-col">',
    '      <span class="clock-time">CN <span id="bj">--:--:--</span></span>',
    '      <span class="clock-countdown" id="cn-open">距开盘 --</span>',
    '    </span>',
    '  </span>',
    '  <span class="tl" id="cn-tl" title="时段色条（24 小时轴）· 三角 = 当前时点"></span>',
    '</span>',
    '<span class="clock-group has-tl" title="纽约时间 (美东, 自动处理夏令时)&#10;23/5 交易制度：2026-12-06(周日) 21:00 ET 起&#10;夜盘 21:00-04:00 · 盘前 04:00-09:30 · 盘中 09:30-16:00 · 盘后 16:00-20:00&#10;每日 20:00-21:00 休市；一个交易日 = 周日 21:00 → 周五 20:00&#10;休市日按 NYSE 2026/2027 节假日日历（含 13:00 ET 提前收盘日）">',
    '  <span class="clock-row">',
    '    <span class="clock-state" id="us-state"><span class="dot"></span><span class="state-text">US 检测中</span></span>',
    '    <span class="clock-col">',
    '      <span class="clock-time">US <span id="ny">--:--:--</span></span>',
    '      <span class="clock-countdown" id="us-open">距开盘 --</span>',
    '    </span>',
    '  </span>',
    '  <span class="tl" id="us-tl" title="时段色条（24 小时轴）· 三角 = 当前时点"></span>',
    '</span>'
  ].join('');

  function renderClockGroups() {
    var host = document.querySelector('.clock-groups');
    if (!host) return false;
    if (host.getAttribute('data-rendered') === '1') return true;
    host.innerHTML = CLOCK_GROUPS_HTML;
    host.setAttribute('data-rendered', '1');
    return true;
  }

  // 脚本放在 body 末尾时，占位元素已经解析出来了 —— 直接同步注入，
  // 这样紧随其后的 clock.js 启动时就能按 id 取到元素（不会出现 1 秒空窗）。
  // 万一被放到 head / 早期位置，兜底等 DOMContentLoaded。
  if (!renderClockGroups()) {
    document.addEventListener('DOMContentLoaded', renderClockGroups);
  }
})();


/* ============================================================
   提醒 toast（自选提醒，2026-12-07 新增）

   为什么放 common.js：提醒要在**所有页面**弹（index / dashboard /
   select / watch），四个页面都已经引了 common.js + common.css，
   追加一个 IIFE 就全覆盖，**零 HTML 改动**。

   ⚠️ 硬约束
   - **不能依赖 `window.StockDrawer`** —— index.html / dashboard.html
     不加载 drawer.js，拿不到 `SD.util.esc`。
   - **全程 `textContent`，零 `innerHTML`** —— 从结构上消除注入面，
     比"写了 esc 但忘了调"可靠。
   - 加载顺序不变：common.js 仍然排在 clock.js 之前。

   游标设计：后端事件 id 单调递增，前端用 localStorage 记 `last_seen`，
   **没有 POST ack** —— 少一个 POST 路由就少一个 CSRF 面。
   跨标签页用 `storage` 事件去重（只在别的标签页写入时触发，正好够用）。
   ============================================================ */
(function () {
  "use strict";

  var MAX_VISIBLE = 4;            // 同时最多显示几条
  var LIFE_MS = 6000;             // 自动消失
  var SAME_KEY_GAP_MS = 5000;     // 同 key 二次防抖（防后端 bug 重复推）
  var POLL_MS = 30000;
  var SEEN_KEY = "remind_last_seen";
  // 首次打开（本地没游标）时只补最近这么多分钟内的事件、最多这么多个 ——
  // 全量回放历史会把屏幕刷满，而"刚错过一条"仍然要能看到。
  var FIRST_WINDOW_MS = 10 * 60 * 1000;
  var FIRST_MAX = 3;

  var host = null;
  var recent = {};                // key -> 上次弹出时刻
  var reqSeq = 0;
  var timer = null;

  function ensureHost() {
    if (host && document.body.contains(host)) return host;
    host = document.createElement("div");
    host.id = "toast-host";
    host.className = "toast-host";
    host.setAttribute("role", "status");
    host.setAttribute("aria-live", "polite");   // 不用 assertive：不打断读屏当前朗读
    host.setAttribute("aria-atomic", "false");
    document.body.appendChild(host);
    return host;
  }

  function dismiss(node) {
    if (!node || node.__gone) return;
    node.__gone = true;
    clearTimeout(node.__timer);
    node.classList.add("is-out");
    setTimeout(function () {
      if (node.parentNode) node.parentNode.removeChild(node);
    }, 220);
  }

  /** 点击 toast 进入「自选监控」对应标的的详情侧栏页（2026-12-17）。
   *
   *  - 已经在自选监控页（且侧栏已挂载）→ 直接 StockDrawer.open() 打开侧栏；
   *  - 其它页面（index / dashboard / select / backtest）→ 跳到
   *    watch.html?code=<code>&name=<name>，由 drawer.js 的深链接直接打开侧栏。
   *  ⚠️ 只对带 code 的提醒事件生效（直接 show() 的操作提示没有 code → 不可点）。
   */
  function openSymbolDetail(code, name) {
    if (!code) return;
    var path = (location.pathname || "").toLowerCase();
    var onWatch = /\/watch(\.html)?$/.test(path);
    if (onWatch && window.StockDrawer && document.getElementById("drawer")) {
      try {
        window.StockDrawer.open(code, name || "", [], [], "day", "");
        return;
      } catch (e) { /* 侧栏未就绪 → 退回整页跳转 */ }
    }
    location.href = "watch.html?code=" + encodeURIComponent(code)
      + (name ? "&name=" + encodeURIComponent(name) : "");
  }

  /** 弹一条。o = {title, detail, up, key, id, code, name}；up=true 红边 / false 绿边 / 省略 橙边
   *  带 code 的 toast 可点击 → 进入自选监控对应标的详情侧栏（见 openSymbolDetail）。 */
  function show(o) {
    o = o || {};
    var key = o.key || "";
    var now = Date.now();
    if (key && recent[key] && now - recent[key] < SAME_KEY_GAP_MS) return null;
    if (key) recent[key] = now;

    var h = ensureHost();
    var t = document.createElement("div");
    // 三态：up=true 红（涨）/ up=false 绿（跌）/ kind='warn' 橙（注意，不是涨跌）
    var cls = o.kind === "warn" ? " is-warn"
            : (o.up === true ? " is-up" : (o.up === false ? " is-down" : ""));
    var linkCode = o.code ? String(o.code) : "";
    if (linkCode) cls += " is-clickable";
    t.className = "toast" + cls;
    if (o.id != null) t.setAttribute("data-id", String(o.id));

    var body = document.createElement("div");
    body.className = "toast-body";
    var title = document.createElement("div");
    title.className = "toast-title";
    title.textContent = o.title || "提醒";
    body.appendChild(title);
    if (o.detail) {
      var detail = document.createElement("div");
      detail.className = "toast-detail";
      detail.textContent = o.detail;
      body.appendChild(detail);
    }

    var x = document.createElement("button");
    x.type = "button";
    x.className = "toast-x";
    x.setAttribute("aria-label", "关闭提醒");
    x.textContent = "×";
    x.addEventListener("click", function () { dismiss(t); });

    t.appendChild(body);
    t.appendChild(x);

    if (linkCode) {
      // 可点击 → 进入自选监控该标的的详情侧栏。键盘也可操作（role=button + Enter/Space）。
      t.setAttribute("role", "button");
      t.setAttribute("tabindex", "0");
      t.title = "点击查看 " + (o.name || linkCode) + " 详情";
      var activate = function () {
        openSymbolDetail(linkCode, o.name || "");
        dismiss(t);
      };
      t.addEventListener("click", function (e) {
        // 点右上角 × 只关闭，不跳转
        if (e.target && e.target.closest && e.target.closest(".toast-x")) return;
        activate();
      });
      t.addEventListener("keydown", function (e) {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          activate();
        }
      });
    }

    // hover 暂停计时 —— 提醒内容值得读完再消失
    t.addEventListener("mouseenter", function () { clearTimeout(t.__timer); });
    t.addEventListener("mouseleave", function () {
      t.__timer = setTimeout(function () { dismiss(t); }, LIFE_MS);
    });

    h.insertBefore(t, h.firstChild);          // 新的在顶部
    t.__timer = setTimeout(function () { dismiss(t); }, LIFE_MS);

    // ⚠️ 超出的从最老的开始挤掉。**不能**写 `while (h.children.length > MAX)` ——
    // `dismiss()` 只加 `is-out` 类、延迟 220ms 才真正移除节点，`children.length`
    // 不会立刻变小 → 死循环，浏览器直接卡死（2026-12-07 实测踩到）。
    // 所以只数「还没被 dismiss 过」的节点。
    var live = [];
    for (var i = 0; i < h.children.length; i++) {
      if (!h.children[i].__gone) live.push(h.children[i]);
    }
    while (live.length > MAX_VISIBLE) dismiss(live.pop());
    return t;
  }

  // ---------- 游标 ----------
  function seenId() {
    try { return parseInt(localStorage.getItem(SEEN_KEY) || "0", 10) || 0; }
    catch (e) { return 0; }
  }
  function setSeen(id) {
    try { localStorage.setItem(SEEN_KEY, String(id)); } catch (e) { /* 无痕模式等 */ }
  }

  // 后端 ts 是北京时间且不带时区（"YYYY-MM-DD HH:MM:SS"）—— 必须显式补 +08:00，
  // 否则浏览器会按本地时区解析（本机是美东），差 13 小时。
  function parseTs(s) {
    if (!s) return 0;
    var t = Date.parse(String(s).replace(" ", "T") + "+08:00");
    return isNaN(t) ? 0 : t;
  }

  function toToast(ev) {
    return {
      id: ev.id,
      key: (ev.code || "") + "|" + (ev.type || ""),
      // code/name 给点击跳转用：进入自选监控对应标的的详情侧栏
      code: ev.code || "",
      name: ev.name || "",
      title: (ev.name || ev.code || "") + " · " + (ev.title || ev.type || ""),
      detail: ev.detail || "",
      up: ev.up
    };
  }

  function poll() {
    if (document.hidden) return;
    var since = seenId();
    var url = since > 0 ? "/api/reminders?since=" + since : "/api/reminders";
    var seq = ++reqSeq;
    fetch(url, { cache: "no-store" })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (seq !== reqSeq) return;              // 序号守卫：丢弃过期响应
        if (!d || d.ok === false) return;
        var evs = Array.isArray(d.events) ? d.events : [];
        var lastId = d.last_id || 0;

        // 游标比 last_id 大（来自旧进程 / 事件被环形裁剪）→ 只对齐，绝不回放
        if (d.reset) { setSeen(lastId); return; }

        var cur = seenId();
        var fresh;
        if (since === 0) {
          // 首次打开：只补最近 FIRST_WINDOW_MS 内、且不超过 FIRST_MAX 条
          var cutoff = Date.now() - FIRST_WINDOW_MS;
          fresh = evs.filter(function (e) {
            return (e.id || 0) > 0 && parseTs(e.ts) >= cutoff;
          }).slice(-FIRST_MAX);
        } else {
          fresh = evs.filter(function (e) { return (e.id || 0) > cur; });
        }

        if (fresh.length) {
          fresh.forEach(function (e) { show(toToast(e)); });
          var top = fresh.reduce(function (m, e) { return Math.max(m, e.id || 0); }, 0);
          setSeen(Math.max(top, lastId));
        } else if (lastId > cur) {
          setSeen(lastId);
        }
      })
      .catch(function () { /* 拉不到不影响页面；下一轮再试 */ });
  }

  // 别的标签页推进了游标 → 本页已排队但还没弹的同 id 事件就别弹了
  window.addEventListener("storage", function (e) {
    if (e.key !== SEEN_KEY || !e.newValue) return;
    var other = parseInt(e.newValue, 10) || 0;
    var h = document.getElementById("toast-host");
    if (!h) return;
    Array.prototype.slice.call(h.children).forEach(function (node) {
      var id = parseInt(node.getAttribute("data-id") || "0", 10) || 0;
      if (id && id <= other) dismiss(node);
    });
  });

  function start() {
    if (timer) return;
    // 宿主**必须先于内容存在**：`aria-live` 区域如果在注入内容的同时才创建，
    // 读屏器不会播报（它只播报"已存在区域"里的变化）。
    ensureHost();
    poll();
    timer = setInterval(poll, POLL_MS);
    // 后台标签的 setInterval 会被浏览器节流到 ~1/min，计时会漂移；
    // 切回来立刻补一次（抄 dashboard.html 的 visibilitychange 范式）
    document.addEventListener("visibilitychange", function () {
      if (document.visibilityState === "visible") poll();
    });
  }

  window.StockToast = { show: show, dismiss: dismiss, start: start, poll: poll,
                        openSymbol: openSymbolDetail };

  if (document.body) start();
  else document.addEventListener("DOMContentLoaded", start);
})();


/* ============================================================
   表格表头点击排序（2026-12-22 用户要求）

   「凡是表格类，点击表头循环切换：降序 → 正序 → 默认排序」
   - 状态按表（或双表的一侧）id 存在内存里，表格定时重渲染不会丢；
   - 各页渲染函数调用 TableSort.sort(id, rows, getter) 取排序后的副本，
     用 TableSort.attr(id, key) 给 <th> 加 data-ts-* 属性；
   - 点击由 document 事件委托处理（th 每次重渲染都是新的，不能绑在 th 上），
     循环状态后调用 TableSort.on(id, fn) 注册的重绘回调。
   - 空值（null / undefined / NaN / 空串）无论降序正序都排在最后；
     同值保持原顺序（稳定排序）；数字按数值比，字符串按中文 localeCompare。
   - 表头指示箭头由 common.css 的 th[data-ts-dir]::after 画（▼ 降序 / ▲ 正序）。
   ============================================================ */
(function () {
  "use strict";

  var states = {};     // id -> { key: string|null, dir: "desc"|"asc"|null }
  var listeners = {};  // id -> fn(state)

  function getState(id) {
    if (!states[id]) states[id] = { key: null, dir: null };
    return states[id];
  }

  function isMissing(v) {
    return v === null || v === undefined ||
      (typeof v === "number" && isNaN(v)) ||
      (typeof v === "string" && v.trim() === "");
  }

  function cmp(a, b) {
    if (typeof a === "number" && typeof b === "number") return a - b;
    var sa = String(a).trim(), sb = String(b).trim();
    var na = Number(sa), nb = Number(sb);
    if (sa !== "" && sb !== "" && isFinite(na) && isFinite(nb)) return na - nb;
    return sa.localeCompare(sb, "zh-Hans-CN", { numeric: true });
  }

  // 用当前排序状态返回 rows 的新数组；未排序（默认）时就是原顺序副本
  function sort(id, rows, getter) {
    var list = (rows || []).slice();
    var s = getState(id);
    if (!s.key || !s.dir || typeof getter !== "function") return list;
    var key = s.key, dir = s.dir === "asc" ? 1 : -1;
    var wrapped = list.map(function (it, i) {
      var v;
      try { v = getter(it, key); } catch (e) { v = null; }
      return { it: it, i: i, v: v };
    });
    wrapped.sort(function (a, b) {
      var am = isMissing(a.v), bm = isMissing(b.v);
      if (am || bm) return am && bm ? a.i - b.i : (am ? 1 : -1);   // 空值永远在最后
      var c = cmp(a.v, b.v);
      if (c === 0) return a.i - b.i;                                // 同值保持原顺序
      return c * dir;
    });
    return wrapped.map(function (x) { return x.it; });
  }

  // 循环：换列 → 降序；同列 降序 → 正序 → 默认
  function cycle(id, key) {
    var s = getState(id);
    if (s.key !== key) { s.key = key; s.dir = "desc"; }
    else if (s.dir === "desc") s.dir = "asc";
    else { s.key = null; s.dir = null; }
    return s;
  }

  // 生成 th 需要的数据属性（当前生效的表头带 data-ts-dir，CSS 画 ▼/▲）
  function attr(id, key) {
    var s = getState(id);
    var on = s.key === key && s.dir;
    return ' data-ts-id="' + id + '" data-ts-key="' + key + '"' +
      (on ? ' data-ts-dir="' + s.dir + '"' : "");
  }

  function on(id, fn) { listeners[id] = fn; }
  function stateOf(id) { return getState(id); }

  // 点击表头：循环状态 → 同步刷新本表所有表头的指示属性 → 通知页面重绘
  document.addEventListener("click", function (e) {
    var th = e.target && e.target.closest ? e.target.closest("th[data-ts-id]") : null;
    if (!th) return;
    var id = th.getAttribute("data-ts-id");
    var key = th.getAttribute("data-ts-key");
    if (!id || !key) return;
    cycle(id, key);
    var s = getState(id);
    var all = document.querySelectorAll('th[data-ts-id="' + id + '"]');
    for (var i = 0; i < all.length; i++) {
      if (all[i].getAttribute("data-ts-key") === s.key && s.dir) {
        all[i].setAttribute("data-ts-dir", s.dir);
      } else {
        all[i].removeAttribute("data-ts-dir");
      }
    }
    var fn = listeners[id];
    if (fn) fn(s);
  });

  // 悬停可排序表头时补一个提示（已有 title 的列保留原说明，不覆盖）
  document.addEventListener("mouseover", function (e) {
    var th = e.target && e.target.closest ? e.target.closest("th[data-ts-id]") : null;
    if (th && !th.title) th.title = "点击表头切换排序：降序 → 正序 → 默认";
  });

  window.TableSort = {
    sort: sort,
    cycle: cycle,
    attr: attr,
    on: on,
    state: stateOf
  };
})();
