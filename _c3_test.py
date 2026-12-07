"""C3 验证：登记操作条 + 成本线。"""
import json
import urllib.request
import urllib.error
from playwright.sync_api import sync_playwright

B = "http://127.0.0.1:8765"
CODE = "600519.SH"


def post(path, body):
    req = urllib.request.Request(B + path, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def get(path):
    with urllib.request.urlopen(B + path, timeout=30) as r:
        return json.loads(r.read().decode())


# 干净起点
post("/api/watchlist/remove", {"code": CODE})
print("=== 准备：加自选 + 登记 ===")
post("/api/watchlist/add", {"code": CODE, "name": "贵州茅台"})
s, d = post("/api/watchlist/ops", {"code": CODE, "date": "2026-12-04",
                                   "side": "buy", "qty": 100, "price": 1450.0})
print("  登记 100@1450 -> qty=%s cost=%s" % (d.get("item", {}).get("qty"),
                                             d.get("item", {}).get("cost")))

SERIES_JS = """() => {
  var ch = echarts.getInstanceByDom(document.getElementById('dr-chart'));
  return ch ? ch.getOption().series.map(function(s){ return s.name; }) : null;
}"""

with sync_playwright() as p:
    b = p.chromium.launch()
    pg = b.new_page(viewport={"width": 1600, "height": 1000})
    errs = []
    pg.on("pageerror", lambda e: errs.append(str(e)))

    print()
    print("=== ① 侧栏：登记条 + 成本线 ===")
    pg.goto(B + "/select?code=" + CODE, wait_until="networkidle", timeout=60000)
    pg.wait_for_timeout(6000)
    print("  登记条可见:", pg.is_visible("#ops-form"), "| 加入自选可见:", pg.is_visible("#ops-add"))
    print("  操作列表:", pg.evaluate("() => document.getElementById('ops-list').textContent.trim()")[:80])
    ser = pg.evaluate(SERIES_JS)
    print("  series:", ser)
    print("  成本线存在:", "成本" in (ser or []), "| 透明基准:", "成本基准" in (ser or []))
    pg.locator("#drawer").screenshot(path="logs/_c3_costline.png")

    print()
    print("=== ② 界面登记一笔（走真实按钮）===")
    pg.fill("#ops-qty", "100")
    pg.fill("#ops-price", "1500")
    pg.click("#ops-submit")
    pg.wait_for_timeout(4000)
    print("  提示:", pg.evaluate("() => document.getElementById('ops-msg').textContent.trim()"))
    print("  操作列表:", pg.evaluate("() => document.getElementById('ops-list').textContent.trim()")[:120])
    pos = get("/api/watchlist/position?code=" + CODE)
    print("  持仓: qty=%s cost=%s（期望 200 / 1475.0）" % (pos.get("qty"), pos.get("cost")))
    print("  成本线 series 仍在:", "成本" in (pg.evaluate(SERIES_JS) or []))

    print()
    print("=== ③ 卖出不改成本价 ===")
    pg.fill("#ops-qty", "50")
    pg.fill("#ops-price", "1600")
    pg.select_option("#ops-side", "sell")
    pg.click("#ops-submit")
    pg.wait_for_timeout(4000)
    pos = get("/api/watchlist/position?code=" + CODE)
    print("  卖 50@1600 -> qty=%s cost=%s（期望 150 / 1475.0 不变）"
          % (pos.get("qty"), pos.get("cost")))

    print()
    print("=== ④ 卖出超过持仓 → 内联报错、表单不清空 ===")
    pg.fill("#ops-qty", "99999")
    pg.fill("#ops-price", "1600")
    pg.click("#ops-submit")
    pg.wait_for_timeout(3500)
    print("  提示:", pg.evaluate("() => document.getElementById('ops-msg').textContent.trim()"))
    print("  数量框还在:", pg.input_value("#ops-qty"))

    print()
    print("=== ⑤ 撤销一条操作 ===")
    ops = get("/api/watchlist/position?code=" + CODE).get("ops") or []
    if ops:
        first_id = ops[0]["id"]
        pg.evaluate("(id) => { var b = document.querySelector('.op-del[data-op-id=\"' + id + '\"]'); if (b) b.click(); }", first_id)
        pg.wait_for_timeout(4000)
        pos = get("/api/watchlist/position?code=" + CODE)
        print("  撤销第一条后: qty=%s cost=%s ops=%d"
              % (pos.get("qty"), pos.get("cost"), len(pos.get("ops") or [])))

    print()
    print("=== ⑥ 清仓 → 成本线消失 ===")
    pos = get("/api/watchlist/position?code=" + CODE)
    cur = pos.get("qty") or 0
    if cur > 0:
        post("/api/watchlist/ops", {"code": CODE, "date": "2026-12-05",
                                    "side": "sell", "qty": cur, "price": 1600.0})
    pg.reload(wait_until="networkidle", timeout=60000)
    pg.wait_for_timeout(6000)
    ser = pg.evaluate(SERIES_JS) or []
    print("  清仓后 series:", ser)
    print("  成本线已消失:", "成本" not in ser)

    print()
    print("=== ⑦ 不在自选里 → 显示「加入自选」===")
    post("/api/watchlist/remove", {"code": CODE})
    pg.reload(wait_until="networkidle", timeout=60000)
    pg.wait_for_timeout(6000)
    print("  加入自选可见:", pg.is_visible("#ops-add"), "| 登记表单可见:", pg.is_visible("#ops-form"))
    pg.click("#ops-add-btn")
    pg.wait_for_timeout(4000)
    print("  点加入后 登记表单可见:", pg.is_visible("#ops-form"))

    print()
    print("=== 错误 ===")
    print("  ", errs if errs else "无")
    b.close()

# 清理
post("/api/watchlist/remove", {"code": CODE})
print()
print("已清理测试数据")
