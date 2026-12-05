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
    '<span class="clock-group has-tl" title="北京时间 (UTC+8)">',
    '  <span class="clock-row">',
    '    <span class="clock-state" id="cn-state"><span class="dot"></span><span class="state-text">CN 检测中</span></span>',
    '    <span class="clock-col">',
    '      <span class="clock-time">CN <span id="bj">--:--:--</span></span>',
    '      <span class="clock-countdown" id="cn-open">距开盘 --</span>',
    '    </span>',
    '  </span>',
    '  <span class="tl" id="cn-tl" title="时段色条（24 小时轴）· 三角 = 当前时点"></span>',
    '</span>',
    '<span class="clock-group has-tl" title="纽约时间 (美东, 自动处理夏令时)&#10;23/5 交易制度：2026-12-06(周日) 21:00 ET 起&#10;夜盘 21:00-04:00 · 盘前 04:00-09:30 · 盘中 09:30-16:00 · 盘后 16:00-20:00&#10;每日 20:00-21:00 休市；一个交易日 = 周日 21:00 → 周五 20:00">',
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
