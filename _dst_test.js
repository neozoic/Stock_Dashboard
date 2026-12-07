// 临时：验证夏令时（EDT）下 clock.js 的时段判断是否正确
const fs = require('fs');
const src = fs.readFileSync('clock.js', 'utf8');
const els = {};
function mk(id) {
  const e = {
    id, textContent: '', title: '', className: '', style: {}, _children: [],
    querySelector: (s) => e._find(s),
    _find: (s) => (s === '.state-text' ? (e._st || (e._st = mk(id + ':st'))) :
                   s === '.tl-mark' ? (e._mk || (e._mk = mk(id + ':mk'))) : null),
    classList: { toggle(){}, add(){}, contains(){ return false; } },
    appendChild(c){ e._children.push(c); },
    get parentElement(){ return e; },
  };
  return e;
}
['us-open','us-state','us-tl','ny','bj','cn-open','cn-state','cn-tl'].forEach(i => els[i] = mk(i));
els['us-state']._st = els['us-state']._find('.state-text');
global.document = { getElementById: (id) => els[id] || null,
  querySelector: () => null, querySelectorAll: () => [] };
global.window = { addEventListener(){} };
global.navigator = { language: 'zh-CN' };
global.localStorage = { getItem: () => null, setItem(){} };

function runAt(iso) {
  const realDate = Date;
  const fixed = new realDate(iso).getTime();
  function FakeDate(...a) { if (a.length === 0) return new realDate(fixed); return new realDate(...a); }
  FakeDate.prototype = realDate.prototype; FakeDate.now = () => fixed;
  FakeDate.parse = realDate.parse; FakeDate.UTC = realDate.UTC;
  global.Date = FakeDate;
  try { eval(src); } finally { global.Date = realDate; }
  return {
    ny: els['ny'].textContent.trim(),
    state: els['us-state']._st.textContent.trim(),
    open: els['us-open'].textContent.trim(),
  };
}

const CASES = [
  ['夏令时·周一 20:30 ET (ATS窗口)', '2026-07-06T20:30:00-04:00'],
  ['夏令时·周一 21:30 ET (夜盘)',    '2026-07-06T21:30:00-04:00'],
  ['夏令时·周一 10:00 ET (盘中)',    '2026-07-06T10:00:00-04:00'],
  ['冬令时·周一 20:30 ET (对照)',    '2026-12-07T20:30:00-05:00'],
];
for (const [d, iso] of CASES) {
  const r = runAt(iso);
  console.log(`${d.padEnd(34)} NY=${r.ny}  ${r.state.padEnd(10)} ${r.open}`);
}
