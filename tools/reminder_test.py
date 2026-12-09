#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
自选提醒 —— 纯逻辑自检 + 前后端 KDJ 黄金对拍

用法:
    python tools/reminder_test.py            # 全跑
    python tools/reminder_test.py --no-node  # 跳过 Node 对拍（没装 node 时）

为什么需要它
------------
提醒的两条规则都是「算错了不会报错、只会静默不触发或误触发」的典型：

* `kdj_j` 的 J 值必须和**侧栏图上画的那条 J** 一致。前端 `drawer.js:calcKDJ`
  是唯一权威实现（后端原本没有），所以这里**直接从 drawer.js 源码里抠出
  `r2` + `calcKDJ` 丢给 Node 跑**，用它的输出当 golden 值逐值对拍 ——
  比人肉核对可靠，也比"抄一份 JS 逻辑"更不容易漂移。
* `gain_sum` 的边界（5.00% 不触发 / 5.01% 触发）和「缺失不当 0」
  是最容易被改坏的地方。

硬约束
------
* **绝不 import `stock_dashboard` / `tdx_client`** —— 会烧 TQ 槽位。
  本脚本只 import `remind_calc`（零副作用），并**断言**它没把那两个模块拉进来。
* **绝不 enqueue 任何飞书卡片** —— `feishu_push` 配的是生产群。
"""
import argparse
import json
import math
import os
import re
import subprocess
import sys
import threading

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

_results = []


def check(name, ok, detail=""):
    _results.append((name, bool(ok), detail))
    print("  [%s] %s%s" % ("PASS" if ok else "FAIL", name,
                           ("  —— " + detail) if detail else ""))
    return ok


# ============================================================
# 1. 导入无副作用
# ============================================================

def test_import_clean():
    print("\n[1] 导入无副作用（不烧 TQ 槽位）")
    before_threads = threading.active_count()
    import remind_calc as R
    after_threads = threading.active_count()

    check("remind_calc 可导入", True)
    check("导入不起线程", before_threads == after_threads,
          "before=%d after=%d" % (before_threads, after_threads))
    check("没把 tdx_client 拉进来", "tdx_client" not in sys.modules)
    check("没把 stock_dashboard 拉进来", "stock_dashboard" not in sys.modules)
    check("没把 feishu_push 拉进来", "feishu_push" not in sys.modules)
    check("没把 akshare 拉进来", "akshare" not in sys.modules)
    return R


# ============================================================
# 2. 类型元数据
# ============================================================

def test_types(R):
    print("\n[2] 提醒类型元数据")
    check("共 7 个类型", len(R.REMIND_TYPES) == 7,
          str(R.REMIND_TYPE_IDS))
    check("7 个类型全部已实现（含 S1 / 砖）",
          R.REMIND_READY_IDS == ["gain_sum", "kdj_j",
                                "loss_to_profit", "profit_to_loss",
                                "s1", "brick_g2r", "brick_r2g"],
          str(R.REMIND_READY_IDS))
    check("s1 / 砖 ready=True",
          all(R.remind_meta(t)["ready"]
              for t in ("s1", "brick_g2r", "brick_r2g")))
    check("未知类型返回 None", R.remind_meta("nope") is None)
    check("每个类型都有 short（表格徽章用）",
          all(t.get("short") for t in R.REMIND_TYPES))


# ============================================================
# 3. 数值工具
# ============================================================

def test_num(R):
    print("\n[3] 数值工具")
    check("num_or_none('5.1') = 5.1", R.num_or_none("5.1") == 5.1)
    check("num_or_none(None) = None", R.num_or_none(None) is None)
    check("num_or_none('x') = None", R.num_or_none("x") is None)
    check("num_or_none(True) = None（bool 必须拒）", R.num_or_none(True) is None)
    check("num_or_none(nan) = None", R.num_or_none(float("nan")) is None)
    check("num_or_none(inf) = None", R.num_or_none(float("inf")) is None)
    check("num_or_none(0) = 0.0（0 是合法值）", R.num_or_none(0) == 0.0)

    # ⚠️ 关键：JS Math.round 是 round-half-up，Python round() 是银行家舍入。
    #    这两个值上 Python round() 会给出不同结果 —— 用它们钉住语义。
    check("js_round2(2.675) = 2.68（JS 语义，非 Python round 的 2.67）",
          R.js_round2(2.675) == 2.68, "got=%r" % R.js_round2(2.675))
    check("js_round2(0.125) = 0.13（Python round 给 0.12）",
          R.js_round2(0.125) == 0.13, "got=%r" % R.js_round2(0.125))
    check("js_round2(-2.675) = -2.67",
          R.js_round2(-2.675) == -2.67, "got=%r" % R.js_round2(-2.675))
    check("js_round2(None) = None", R.js_round2(None) is None)
    check("js_round2(nan) = None", R.js_round2(float("nan")) is None)


def test_sma(R):
    print("\n[4] tdx_sma（通达信 SMA(X,N,M)，不是算术平均）")
    # SMA(X,3,1) 展开就是 Y = (X + 2*Y') / 3，seed=50
    got = R.tdx_sma([100.0], 3, 1, seed=50.0)
    check("SMA([100],3,1,seed=50) = (100+2*50)/3 = 66.67",
          abs(got[0] - (100.0 + 2 * 50.0) / 3) < 1e-9, "got=%r" % got[0])
    got2 = R.tdx_sma([100.0, 100.0], 3, 1, seed=50.0)
    exp2 = (100.0 + 2 * ((100.0 + 2 * 50.0) / 3)) / 3
    check("SMA 递推正确", abs(got2[1] - exp2) < 1e-9, "got=%r exp=%r" % (got2[1], exp2))
    # 算术平均会给出 100 —— 证明我们不是算术平均
    check("不是算术平均（算术平均会得 100）", abs(got[0] - 100.0) > 1.0)


# ============================================================
# 5. gain_sum 规则
# ============================================================

def test_gain(R):
    print("\n[5] gain_sum（单日 >5% 或 连续两日加和 >5%）")
    ok, d = R.gain_hit(5.0, 0.0)
    check("ZAF=5.00 恰好不触发（严格大于）", ok is False, "detail=%s" % d)
    ok, d = R.gain_hit(5.01, 0.0)
    check("ZAF=5.01 单日触发", ok is True, "detail=%s" % d)
    ok, d = R.gain_hit(3.0, 2.1)
    check("3.0 + 2.1 = 5.1 两日加和触发", ok is True, "detail=%s" % d)
    ok, d = R.gain_hit(3.0, 2.0)
    check("3.0 + 2.0 = 5.0 两日加和恰好不触发", ok is False, "detail=%s" % d)
    ok, d = R.gain_hit(-6.0, 0.0)
    check("负涨幅不触发", ok is False, "detail=%s" % d)
    ok, d = R.gain_hit(8.0, -5.0)
    check("单日 8% 即使两日加和只有 3% 也触发（or 关系）",
          ok is True, "detail=%s" % d)
    # ⚠️ 最关键：缺失不能当成 0
    ok, d = R.gain_hit(None, 0.0)
    check("ZAF 缺失 → None（不评估），绝不当 0",
          ok is None and d is None, "ok=%r" % ok)
    ok, d = R.gain_hit(6.0, None)
    check("ZAFYesterday 缺失 → None（不评估）",
          ok is None and d is None, "ok=%r" % ok)
    ok, d = R.gain_hit("5.5", "0")
    check("字符串数值可解析（TQ 有时返回 str）", ok is True, "detail=%s" % d)
    ok, d = R.gain_hit(True, 0)
    check("bool 输入被拒（True 不能当 1）", ok is None, "ok=%r" % ok)


# ============================================================
# 6. kdj_j 规则
# ============================================================

def _mk_bars(n, start=10.0, step=0.1):
    """造 n 根单调上涨的 bar（够 KDJ 预热）"""
    out = []
    for i in range(n):
        c = start + step * i
        out.append({"date": "2026-01-%02d" % ((i % 28) + 1),
                    "open": c - 0.05, "high": c + 0.2, "low": c - 0.2,
                    "close": c, "volume": 1000})
    return out


def test_kdj_j(R):
    print("\n[6] kdj_j（周K线 J ≤ 13）")
    ok, d = R.kdj_j_hit([])
    check("空 bars → None（不评估）", ok is None)
    ok, d = R.kdj_j_hit(_mk_bars(10))
    check("bars < %d 根 → None（预热不足不评估）" % R.KDJ_MIN_BARS,
          ok is None, "bars=10")
    ok, d = R.kdj_j_hit(_mk_bars(R.KDJ_MIN_BARS))
    check("bars 刚好 %d 根可评估" % R.KDJ_MIN_BARS, ok in (True, False), "detail=%s" % d)

    # 单调上涨 → J 会顶到高位 → 不触发
    up = _mk_bars(60, start=10.0, step=0.5)
    ok, d = R.kdj_j_hit(up)
    check("单调上涨 J 高位 → 不触发", ok is False, "detail=%s" % d)

    # 单调下跌 → J 贴地 → 触发
    down = []
    for i in range(60):
        c = 40.0 - 0.5 * i
        down.append({"date": "2026-01-%02d" % ((i % 28) + 1),
                     "open": c + 0.05, "high": c + 0.2, "low": c - 0.2,
                     "close": c, "volume": 1000})
    ok, d = R.kdj_j_hit(down)
    check("单调下跌 J 贴地 → 触发", ok is True, "detail=%s" % d)

    # 阈值边界：直接构造 J 恰好等于/略高于阈值
    bars = _mk_bars(60)
    j = R.kdj(bars)["J"][-1]
    ok_eq, _ = R.kdj_j_hit(bars, thr=j)
    check("J == 阈值 → 触发（小于等于）", ok_eq is True, "J=%.2f" % j)
    ok_gt, _ = R.kdj_j_hit(bars, thr=j - 0.01)
    check("J > 阈值 0.01 → 不触发", ok_gt is False, "J=%.2f thr=%.2f" % (j, j - 0.01))

    # hi == lo 的退化 bar
    flat = [{"date": "2026-01-01", "open": 10.0, "high": 10.0, "low": 10.0,
             "close": 10.0, "volume": 1} for _ in range(40)]
    r = R.kdj(flat)
    check("hi==lo 退化时 RSV 取 50（J 稳定不炸）",
          r["J"][-1] is not None and abs(r["J"][-1]) < 200,
          "J=%r" % r["J"][-1])

    # low/high 缺失：kdj() 照 JS 语义跳过，不抛
    holes = _mk_bars(40)
    holes[5]["low"] = None
    holes[7]["high"] = None
    r2 = R.kdj(holes)
    check("low/high 为 None 的 bar 被跳过（kdj 不抛异常）",
          len(r2["J"]) == 40 and r2["J"][-1] is not None)

    # ⚠️ close 缺失：kdj() 忠实复刻 JS（null→0，会算出垃圾），
    #    但 kdj_j_hit() 必须拦住 —— 不让提醒基于垃圾值触发。
    bad = _mk_bars(40)
    bad[20]["close"] = None
    r3 = R.kdj(bad)
    check("kdj() 对 close=None 复刻 JS 语义（不保护，算出异常值）",
          r3["J"][20] is not None and r3["J"][20] < -100,
          "J[20]=%r" % r3["J"][20])
    ok, d = R.kdj_j_hit(bad)
    check("kdj_j_hit 对 close 缺失的 bars → None（不评估）",
          ok is None and d is None, "ok=%r" % ok)
    bad2 = _mk_bars(40)
    bad2[3]["low"] = None
    ok2, _ = R.kdj_j_hit(bad2)
    check("kdj_j_hit 对 low 缺失的 bars → None（不评估）", ok2 is None, "ok=%r" % ok2)


# ============================================================
# 7. KDJ 前后端黄金对拍
# ============================================================

def _extract_js(src, start_marker, end_marker):
    """从 drawer.js 抠出一段函数源码（start_marker 起，end_marker 止）"""
    i = src.find(start_marker)
    if i < 0:
        return None
    j = src.find(end_marker, i)
    if j < 0:
        return None
    return src[i:j]


def test_kdj_golden(R, use_node=True):
    print("\n[7] KDJ 前后端黄金对拍（drawer.js 的 calcKDJ vs remind_calc.kdj）")
    if not use_node:
        print("       (跳过：--no-node)")
        return
    drawer_path = os.path.join(PROJECT_DIR, "drawer.js")
    try:
        with open(drawer_path, "r", encoding="utf-8") as f:
            src = f.read()
    except OSError as e:
        check("读到 drawer.js", False, str(e)[:120])
        return

    r2_src = _extract_js(src, "function r2(", "function calcMACD(")
    kdj_src = _extract_js(src, "function calcKDJ(", "function periodOffset(")
    check("从 drawer.js 抠出 r2()", r2_src is not None)
    check("从 drawer.js 抠出 calcKDJ()", kdj_src is not None)
    if not r2_src or not kdj_src:
        return

    # 三组 fixture：单调涨 / 单调跌 / 带缺口与退化 bar
    fixtures = {
        "up": _mk_bars(60, start=10.0, step=0.5),
        "down": [{"date": "2026-01-%02d" % ((i % 28) + 1),
                  "open": 40.0 - 0.5 * i + 0.05, "high": 40.0 - 0.5 * i + 0.2,
                  "low": 40.0 - 0.5 * i - 0.2, "close": 40.0 - 0.5 * i,
                  "volume": 1000} for i in range(60)],
        "holes": None,
    }
    h = _mk_bars(45, start=20.0, step=-0.13)
    h[3]["low"] = None
    h[9]["high"] = None
    h[20]["close"] = None
    h[30]["high"] = h[30]["low"] = h[30]["close"]      # hi == lo 退化
    fixtures["holes"] = h

    script = (r2_src + "\n" + kdj_src + "\n"
              "const fixtures = %s;\n"
              "const out = {};\n"
              "for (const k of Object.keys(fixtures)) {\n"
              "  out[k] = calcKDJ(fixtures[k], 9, 3, 3);\n"
              "}\n"
              "console.log(JSON.stringify(out));\n") % json.dumps(fixtures)

    try:
        p = subprocess.run(["node", "-e", script], capture_output=True,
                           text=True, timeout=60)
    except FileNotFoundError:
        print("       (跳过：没装 node)")
        return
    except subprocess.TimeoutExpired:
        check("Node 跑 calcKDJ", False, "超时")
        return

    if p.returncode != 0:
        check("Node 跑 calcKDJ", False, (p.stderr or "")[:200])
        return
    check("Node 跑 calcKDJ", True)

    try:
        golden = json.loads(p.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError) as e:
        check("解析 Node 输出", False, str(e)[:120])
        return

    all_ok = True
    for name, bars in fixtures.items():
        mine = R.kdj(bars, 9, 3, 3)
        g = golden.get(name) or {}
        for key in ("K", "D", "J"):
            a = mine[key]
            b = g.get(key) or []
            if len(a) != len(b):
                check("KDJ[%s].%s 长度一致" % (name, key), False,
                      "py=%d js=%d" % (len(a), len(b)))
                all_ok = False
                continue
            for i, (x, y) in enumerate(zip(a, b)):
                # JS null ↔ Python None；数值按 1e-9 容差
                if x is None or y is None:
                    if x is not y:
                        check("KDJ[%s].%s[%d] 空值一致" % (name, key, i), False,
                              "py=%r js=%r" % (x, y))
                        all_ok = False
                        break
                    continue
                if abs(float(x) - float(y)) > 1e-9:
                    check("KDJ[%s].%s[%d] 逐值一致" % (name, key, i), False,
                          "py=%r js=%r" % (x, y))
                    all_ok = False
                    break
    check("KDJ 与 drawer.js calcKDJ 逐值一致（3 组 fixture × K/D/J）", all_ok,
          "全绿" if all_ok else "见上方失败项")


# ============================================================
# 8. 周期聚合（港股用）
# ============================================================

def test_aggregate(R):
    print("\n[8] 日线 -> 周线聚合")
    days = [
        {"date": "2026-12-01", "open": 10.0, "high": 11.0, "low": 9.5,
         "close": 10.5, "volume": 100},   # 2026-W49
        {"date": "2026-12-02", "open": 10.5, "high": 12.0, "low": 10.0,
         "close": 11.5, "volume": 200},
        {"date": "2026-12-07", "open": 11.5, "high": 12.5, "low": 11.0,
         "close": 12.0, "volume": 300},   # 2026-W50
    ]
    wk = R.aggregate_by_period(days, "week")
    check("聚合出 2 根周线", len(wk) == 2, "got=%d" % len(wk))
    if len(wk) == 2:
        check("周1 开=首日开 收=末日收 高=期间最高 低=期间最低",
              wk[0]["open"] == 10.0 and wk[0]["close"] == 11.5
              and wk[0]["high"] == 12.0 and wk[0]["low"] == 9.5,
              str(wk[0]))
        check("周1 量=合计", wk[0]["volume"] == 300, str(wk[0]["volume"]))
        check("周2 只含 12-07", wk[1]["close"] == 12.0 and wk[1]["volume"] == 300)
    check("period_key week 用 ISO 周", R.period_key("2026-12-07", "week") == (2026, 50),
          str(R.period_key("2026-12-07", "week")))
    check("period_key month", R.period_key("2026-12-07", "month") == "2026-12")
    check("period_key 非法日期不抛", R.period_key("bad", "week") == "bad")


# ============================================================
# 9. 边沿状态机 + 事件流（全程 tmpdir，绝不碰真 logs/）
# ============================================================

def test_state():
    print("\n[9] 边沿状态机")
    import tempfile
    import remind_state as S

    tmp = tempfile.mkdtemp(prefix="remind_state_")
    sp = os.path.join(tmp, "state.json")

    # ---- key ----
    k = S.edge_key("600519.SH", "gain_sum")
    check("edge_key 格式 code|type", k == "600519.SH|gain_sum", k)
    code_part, type_part = k.split("|", 1)
    check("edge_key 只含 code 和类型（无涨幅/阈值等会漂移的数值）",
          code_part == "600519.SH" and type_part == "gain_sum"
          and "%" not in k and "=" not in k,
          k)

    # ---- 读：坏文件一律当空，绝不抛 ----
    check("文件不存在 → 空状态（不抛）", S.load_state(sp)["edge"] == {})
    with open(sp, "w", encoding="utf-8") as f:
        f.write("{invalid json")
    got = S.load_state(sp)
    check("坏 JSON → 空状态（不抛）", got["edge"] == {})
    with open(sp, "w", encoding="utf-8") as f:
        f.write("[1,2,3]")
    check("非 dict → 空状态（不抛）", S.load_state(sp)["edge"] == {})
    with open(sp, "w", encoding="utf-8") as f:
        json.dump({"edge": {"a|b": True, "c|d": "yes", "e|f": 1, 7: True}}, f)
    got = S.load_state(sp)
    check("edge 里非 bool 的值被丢掉（只留 True/False）",
          got["edge"] == {"a|b": True}, str(got["edge"]))
    check("edge 里不含 | 的非法 key 被丢掉（JSON 会把 int 键转成 '7'）",
          "7" not in got["edge"], str(got["edge"]))

    # ---- 写 + 回读 ----
    st = S._empty_state()
    st["edge"]["600519.SH|gain_sum"] = True
    check("save_state 成功", S.save_state(st, sp) is True)
    check("回读一致", S.load_state(sp)["edge"] == {"600519.SH|gain_sum": True})

    # ---- 边沿判定（核心）----
    st = S._empty_state()
    kk = S.edge_key("600519.SH", "gain_sum")

    fired, ch = S.apply_edge(st, kk, False)
    check("首次评估为不满足 → 不触发", fired is False and st["edge"][kk] is False)

    fired, ch = S.apply_edge(st, kk, True)
    check("False → True → 触发", fired is True and ch is True)

    fired, ch = S.apply_edge(st, kk, True)
    check("True → True（一直满足）→ 不重复触发", fired is False and ch is False)

    fired, ch = S.apply_edge(st, kk, False)
    check("True → False（回落）→ 不触发", fired is False and ch is True)

    fired, ch = S.apply_edge(st, kk, True)
    check("False → True（再次满足）→ 再次触发", fired is True)

    # ⚠️ 铁律 2：取不到数据 ≠ 条件不满足
    st2 = S._empty_state()
    fired, ch = S.apply_edge(st2, kk, True)
    check("先置为 True", fired is True)
    before = dict(st2["edge"])
    fired, ch = S.apply_edge(st2, kk, None)
    check("ok=None → 不触发", fired is False)
    check("ok=None → edge 保持原值（不写成 False）",
          st2["edge"] == before and ch is False, str(st2["edge"]))
    # 关键：None 之后如果数据回来了且仍满足，不能造出假边沿
    fired, ch = S.apply_edge(st2, kk, True)
    check("ok=None 之后数据回来仍满足 → 不误报（无假边沿）", fired is False)

    # 反向：None 之后变成不满足，也不该被当成边沿
    st3 = S._empty_state()
    S.apply_edge(st3, kk, False)
    fired, _ = S.apply_edge(st3, kk, None)
    check("False 后 None → 不触发", fired is False)
    fired, _ = S.apply_edge(st3, kk, True)
    check("None 不影响后续真实边沿", fired is True)


def test_events():
    print("\n[10] 事件流（since 游标 / 环形 / reset）")
    import tempfile
    import remind_state as S

    tmp = tempfile.mkdtemp(prefix="remind_ev_")
    ep = os.path.join(tmp, "events.json")

    check("空文件 → last_id=0", S.event_cursor(ep) == 0)

    evs = S.append_events([
        {"code": "600519.SH", "name": "贵州茅台", "type": "gain_sum",
         "title": "涨幅加和 > 5%", "detail": "今日 +5.32%", "up": True, "feishu": True},
        {"code": "000001.SZ", "name": "平安银行", "type": "kdj_j",
         "title": "周 KDJ J ≤ 13", "detail": "J = 8.42", "up": False, "feishu": False},
    ], ep)
    check("追加 2 条", len(evs) == 2)
    check("id 单调递增从 1 开始", [e["id"] for e in evs] == [1, 2],
          str([e["id"] for e in evs]))
    check("ts 自动补北京时间", bool(evs[0]["ts"]) and len(evs[0]["ts"]) == 19,
          evs[0]["ts"])
    check("feishu 布尔化", evs[0]["feishu"] is True and evs[1]["feishu"] is False)

    # 追加后 id 跨调用连续
    evs2 = S.append_events([{"code": "X", "type": "gain_sum"}], ep)
    check("id 跨调用连续（不重置）", evs2[0]["id"] == 3, str(evs2[0]["id"]))
    check("event_cursor 反映最大 id", S.event_cursor(ep) == 3)

    # since 游标
    got, last, reset = S.read_events(None, None, ep)
    check("since 缺省 → 返回全部（不足 DEFAULT_LIMIT）", len(got) == 3 and reset is False)
    got, last, reset = S.read_events(1, None, ep)
    check("since=1 → 只返回 id>1", [e["id"] for e in got] == [2, 3])
    got, last, reset = S.read_events(3, None, ep)
    check("since=last_id → 空", got == [] and reset is False)

    # ⚠️ reset 分支：游标比 last_id 大（前端游标来自旧进程/被裁剪）
    got, last, reset = S.read_events(999, None, ep)
    check("since > last_id → 空 + reset=True（绝不回放历史）",
          got == [] and reset is True and last == 3,
          "got=%d reset=%r last=%r" % (len(got), reset, last))

    # since 非数字 → 交给调用方回 400
    got, last, reset = S.read_events("abc", None, ep)
    check("since 非数字 → events=None（调用方回 400）",
          got is None and reset is False)

    # 环形保留 —— ⚠️ `read_events` 的 limit 被夹到 MAX_LIMIT(100)，所以环形大小
    # 必须**直接读文件**验证，不能靠 read_events 的返回长度。
    for i in range(S.MAX_EVENTS + 30):
        S.append_events([{"code": "C%d" % i, "type": "gain_sum"}], ep)
    with open(ep, "r", encoding="utf-8") as f:
        raw = json.load(f)
    check("环形只保留最近 %d 条" % S.MAX_EVENTS,
          len(raw["events"]) == S.MAX_EVENTS, "got=%d" % len(raw["events"]))
    check("裁剪后 seq 仍是最大 id（id 不回退）",
          raw["seq"] == S.MAX_EVENTS + 30 + 3, "seq=%r" % raw["seq"])
    check("裁剪后最小 id 正确（老事件被丢掉）",
          raw["events"][0]["id"] == raw["seq"] - S.MAX_EVENTS + 1,
          "first=%r seq=%r" % (raw["events"][0]["id"], raw["seq"]))

    # limit 上限
    got, last, _ = S.read_events(None, 9999, ep)
    check("limit 被夹到 MAX_LIMIT", len(got) == S.MAX_LIMIT,
          "got=%d" % len(got))
    check("夹紧后返回的是最新的 MAX_LIMIT 条",
          got[-1]["id"] == raw["seq"],
          "last=%r seq=%r" % (got[-1]["id"], raw["seq"]))


# ============================================================
# 11. 引擎编排（假取数，绝不碰 TQ / 飞书）
# ============================================================

def test_engine():
    print("\n[11] 引擎编排（假取数，不碰 TQ / 飞书）")
    import tempfile
    import remind_calc as R
    import remind_engine as E
    import remind_state as S
    import watchlist_store as W

    # ---- 场外基金（.OT）必须被排除在 TQ 取数之外 ----
    # TQ 的 get_more_info 认不了 .OT（DLL 报 "codestr error:005561.OT"），
    # 且场外基金没有盘中价格 → 所有规则都不评估。
    check("_is_fund 认 .OT 后缀", E._is_fund("005561.OT") is True)
    check("_is_fund 认裸 6 位", E._is_fund("005561") is True)
    check("_is_fund 不误判 A股/港股",
          E._is_fund("600519.SH") is False and E._is_fund("00700.HK") is False)
    _fctx = {"quote": None, "day": None, "week": None}
    check("场外基金 gain_sum 不评估（None）",
          E._det_gain_sum(_fctx)[0] is None)
    check("场外基金 kdj_j 不评估（None）",
          E._det_kdj_j(_fctx)[0] is None)

    # ---- 浮盈浮亏（2026-12-09 新增）----
    # 判定返回"当前是否浮盈 / 是否浮亏"，边沿机制识别转换。
    check("_is_fund 不误判 A股/港股",
          E._is_fund("600519.SH") is False and E._is_fund("00700.HK") is False)
    _pctx = {"price": 110.0, "cost": 100.0}
    check("浮亏转盈判定：现价>成本 → 浮盈=True",
          E._det_loss_to_profit(_pctx)[0] is True)
    check("浮盈转亏判定：现价>成本 → 浮亏=False",
          E._det_profit_to_loss(_pctx)[0] is False)
    _pctx2 = {"price": 90.0, "cost": 100.0}
    check("浮亏转盈判定：现价<成本 → 浮盈=False",
          E._det_loss_to_profit(_pctx2)[0] is False)
    check("浮盈转亏判定：现价<成本 → 浮亏=True",
          E._det_profit_to_loss(_pctx2)[0] is True)
    _peq = {"price": 100.0, "cost": 100.0}
    check("现价==成本 算浮盈（不亏）",
          E._det_loss_to_profit(_peq)[0] is True
          and E._det_profit_to_loss(_peq)[0] is False)
    check("无持仓（cost=0）→ 不评估（防误报）",
          E._det_loss_to_profit({"price": 10.0, "cost": 0})[0] is None
          and E._det_profit_to_loss({"price": 10.0, "cost": 0})[0] is None)
    check("拿不到现价 → 不评估",
          E._det_loss_to_profit({"price": None, "cost": 100.0})[0] is None)
    check("默认提醒类型是浮盈浮亏两个",
          list(R.DEFAULT_REMIND_TYPES) == ["loss_to_profit", "profit_to_loss"])
    check("浮盈浮亏已注册进 DETECTORS",
          "loss_to_profit" in E.DETECTORS and "profit_to_loss" in E.DETECTORS)

    # ---- 场外基金：等当天净值更新后才评估（2026-12-09 用户要求）----
    from datetime import datetime as _dt, time as _t
    _today = _dt.now().strftime("%Y-%m-%d")
    _yest = _dt.now().strftime("%Y-%m-%d")
    _navctx = {"quote": None, "nav_date": _yest, "price": None,
               "day": [], "week": [], "cost": 2.20}
    check("场外基金净值不是今天 → 不评估",
          E._det_loss_to_profit(_navctx)[0] is None
          and E._det_profit_to_loss(_navctx)[0] is None
          and E._det_gain_sum(_navctx)[0] is None)
    _navctx2 = dict(_navctx, nav_date=_today, price=2.30)
    check("场外基金净值已是今天 → 正常评估",
          E._det_loss_to_profit(_navctx2)[0] is True
          and E._det_profit_to_loss(_navctx2)[0] is False)

    # ---- 晚间净值窗口（15:40 → 次日 05:00，跨零点）----
    check("晚间窗口：15:40 后 / 05:00 前",
          E._in_evening_window(_t(16, 0)) is True
          and E._in_evening_window(_t(20, 30)) is True
          and E._in_evening_window(_t(2, 0)) is True)
    check("晚间窗口：15:40 前 / 05:00 后不跑",
          E._in_evening_window(_t(15, 0)) is False
          and E._in_evening_window(_t(6, 0)) is False)
    # 有场外基金 → 晚间跑；纯 A 股 → 晚间不跑（没新数据，纯浪费）
    _n = _dt.now().replace(hour=20, minute=30, second=0, microsecond=0)
    check("_should_run：晚间有场外基金才跑",
          E._should_run(_n, has_fund=True) is True
          and E._should_run(_n, has_fund=False) is False)

    # ---- 边沿：浮亏↔浮盈 只在穿越那一刻触发 ----
    # ⚠️ k1 = loss_to_profit 的 edge 记「**是否浮盈**」；
    #    k2 = profit_to_loss 的 edge 记「**是否浮亏**」（两者互补）。
    #    两组各用干净的 state —— 混在一起测不出方向。
    st1 = S._empty_state()
    k1 = S.edge_key("600519.SH", "loss_to_profit")
    S.apply_edge(st1, k1, False)          # 浮亏
    fired1, _ = S.apply_edge(st1, k1, True)    # → 变浮盈 ⇒ 触发
    check("浮亏→浮盈 触发一次", fired1 is True)
    fired2, _ = S.apply_edge(st1, k1, True)    # 持续浮盈
    check("持续浮盈 不重复触发", fired2 is False)

    st2 = S._empty_state()
    k2 = S.edge_key("600519.SH", "profit_to_loss")
    S.apply_edge(st2, k2, False)          # 浮盈（不浮亏）
    fired3, _ = S.apply_edge(st2, k2, True)    # → 变浮亏 ⇒ 触发
    check("浮盈→浮亏 触发一次", fired3 is True)
    fired4, _ = S.apply_edge(st2, k2, True)    # 持续浮亏
    check("持续浮亏 不重复触发", fired4 is False)

    tmp = tempfile.mkdtemp(prefix="remind_engine_")
    wl = os.path.join(tmp, "watchlist.json")
    st_path = os.path.join(tmp, "state.json")
    ev_path = os.path.join(tmp, "events.json")

    # 隔离：自选文件 / 状态文件 / 事件文件全指到 tmpdir
    W.WATCHLIST_FILE = wl
    S.STATE_FILE = st_path
    S.EVENTS_FILE = ev_path

    # 造两只标的：A 勾两个类型，B 勾一个待定类型
    W.save({"version": 1, "updated_at": None, "items": [
        {"code": "600519.SH", "name": "贵州茅台", "kind": "stock",
         "added_at": "2026-12-07 09:00:00", "qty": 0, "cost": 0.0,
         "remind": ["gain_sum", "kdj_j"], "ops": []},
        {"code": "000001.SZ", "name": "平安银行", "kind": "stock",
         "added_at": "2026-12-07 09:00:00", "qty": 0, "cost": 0.0,
         "remind": ["s1"], "ops": []},
        {"code": "000002.SZ", "name": "万科A", "kind": "stock",
         "added_at": "2026-12-07 09:00:00", "qty": 0, "cost": 0.0,
         "remind": ["brick_g2r", "brick_r2g"], "ops": []},
    ]})

    # ---- 假取数 ----
    # ⚠️ 2026-12-09：`_det_gain_sum` 改成**用日线 close 序列算涨幅**
    #    （原来用 TQ 的 ZAF —— 本机 level-1 客户端根本不下发，那条规则
    #    从来没生效过）。所以假数据要给出**日线**，且最后两根要造出 >5% 涨幅。
    quotes = {"600519.SH": {"price": 100.0, "pre_close": 93.0}}
    week = {"600519.SH": _mk_bars(60, start=40.0, step=-0.5)}   # 单调跌 → J 贴地
    day = {"600519.SH": _mk_bars(60, start=80.0, step=0.0)}
    # 最后两根：93 → 100（+7.5% 单日涨幅 > 5%）
    day["600519.SH"][-1] = dict(day["600519.SH"][-1], close=100.0)
    day["600519.SH"][-2] = dict(day["600519.SH"][-2], close=93.0)
    _base_day = {"600519.SH": [dict(b) for b in day["600519.SH"]]}

    def _set_day_close(prev_close, last_close):
        """改日线最后三根的 close（gain_sum 判定读它们）。

        ⚠️ 前两根都设成 prev_close —— 否则「连续两日涨幅加和」会一直满足
        （昨日涨幅 16% + 今日 1% = 17% > 5%），edge 就永远不变、测不出转换。
        """
        bars = day.setdefault("600519.SH", [])
        if len(bars) < 3:
            return
        bars[-3] = dict(bars[-3], close=prev_close)
        bars[-2] = dict(bars[-2], close=prev_close)
        bars[-1] = dict(bars[-1], close=last_close)

    def fake_quotes(codes, stop_event=None):
        return {c: quotes.get(c) for c in codes}, False

    def fake_bars(codes, period, count):
        return week if period == "1w" else day

    # 自定义指标（S1/砖）打桩：默认「无巨量阴」成立(OUTPUT3=1)、砖稳定(1→1)
    # → s1 不触发、砖不触发，先保证原有断言不变。
    ind_state = {"s1": [1, 1, 1], "brick": [1, 1]}

    def fake_inds(codes, stop_event=None):
        s1 = ind_state["s1"]
        bk = ind_state["brick"]
        return {c: {"s1": list(s1) if s1 is not None else None,
                    "brick": list(bk) if bk is not None else None}
                for c in codes}

    pushed = []
    import feishu_push as F
    orig_notify = F.notify_reminder
    orig_run = E._should_run
    orig_q, orig_b = E._fetch_quotes, E._fetch_bars
    try:
        E._fetch_quotes = fake_quotes
        E._fetch_bars = fake_bars
        E._fetch_custom_indicators = fake_inds
        E._should_run = lambda now, has_fund=False: True
        F.notify_reminder = lambda name, label, detail: (
            pushed.append((name, label, detail)) or True)

        n = E.tick()
        check("首次 tick 触发 2 条（gain_sum + kdj_j）", n == 2, "n=%d" % n)
        check("s1 数据=无巨量阴(OUTPUT3=1) → 不触发",
              "平安银行" not in [p[0] for p in pushed])
        check("飞书收到 2 张卡", len(pushed) == 2, str(pushed))
        check("卡片带标的/类型/数值",
              all(p[0] and p[1] and p[2] for p in pushed), str(pushed))

        evs, last, reset = S.read_events(None, None, ev_path)
        check("事件流写入 2 条", len(evs) == 2 and last == 2, "n=%d last=%r" % (len(evs), last))
        check("事件带 feishu=true", all(e.get("feishu") is True for e in evs))
        check("gain_sum 事件带方向 up",
              any(e.get("type") == "gain_sum" and e.get("up") is True for e in evs),
              str([(e["type"], e.get("up")) for e in evs]))

        # ---- 边沿：条件仍满足 → 不重复 ----
        pushed.clear()
        n2 = E.tick()
        check("条件持续满足 → 不重复触发", n2 == 0 and not pushed, "n=%d" % n2)

        # ---- 回落 → 再满足 → 再次触发 ----
        # ⚠️ gain_sum 的判定**优先用实时价**拼「今天这根」（盘中也要能算），
        #    所以回落/再满足时**实时价和日线都要改**。
        _set_day_close(93.0, 94.0)               # 日线：涨幅 (94/93-1)=1.08%
        quotes["600519.SH"] = {"price": 94.0, "pre_close": 93.0}   # 实时价同步
        n3 = E.tick()
        check("条件回落后 → 不触发", n3 == 0, "n=%d" % n3)
        _set_day_close(93.0, 100.0)              # 日线：涨幅 (100/93-1)=7.5%
        quotes["600519.SH"] = {"price": 100.0, "pre_close": 93.0}  # 实时价同步
        n4 = E.tick()
        check("再次满足 → 再次触发", n4 == 1, "n=%d" % n4)

        # ---- 取不到数据 ≠ 不满足（铁律）----
        quotes.clear()
        day.clear()                        # 日线也拿不到
        pushed.clear()
        n5 = E.tick()
        check("取不到数据 → 不触发", n5 == 0 and not pushed, "n=%d" % n5)
        st = S.load_state(st_path)
        check("取不到数据 → edge 保持原值（没被写成 False）",
              st["edge"].get("600519.SH|gain_sum") is True,
              str(st["edge"]))

        # ---- 飞书入队失败 → 不影响状态 ----
        day.update(_base_day)
        quotes.update({"600519.SH": {"price": 94.0, "pre_close": 93.0}})
        _set_day_close(93.0, 94.0)         # 回落（实时价也要同步）
        E.tick()
        _set_day_close(93.0, 100.0)        # 再满足
        quotes["600519.SH"] = {"price": 100.0, "pre_close": 93.0}
        F.notify_reminder = lambda *a: False    # 模拟队列满/未配置
        pushed.clear()
        n6 = E.tick()
        check("飞书入队失败仍触发（状态与推送解耦）", n6 == 1, "n=%d" % n6)
        evs2, _, _ = S.read_events(None, None, ev_path)
        check("失败事件带 feishu=false",
              evs2 and evs2[-1].get("feishu") is False,
              str(evs2[-1].get("feishu") if evs2 else None))

        # ---- S1 / 砖（指标打桩）----
        F.notify_reminder = lambda name, label, detail: (
            pushed.append((name, label, detail)) or True)
        day.update(_base_day)
        _set_day_close(93.0, 100.0)
        quotes["600519.SH"] = {"price": 100.0, "pre_close": 93.0}
        E.tick()                                   # 同步 gain_sum 的 edge
        pushed.clear()
        ind_state["s1"] = [1, 1, 0]                # 无巨量阴不成立 → S1
        ind_state["brick"] = [1, 0]                # 绿→红
        n7 = E.tick()
        labels7 = [p[1] for p in pushed]
        check("S1 触发（无巨量阴 OUTPUT3=0）",
              "S1 信号" in labels7, str(labels7))
        check("绿砖变红砖触发（OUTPUT3 1→0）",
              "绿砖变红砖" in labels7, str(labels7))
        check("S1/砖 共触发 2 条", n7 == 2, "n=%d" % n7)

        # 砖再翻一次：1→0 之后变 0→1 = 红变绿
        pushed.clear()
        ind_state["brick"] = [0, 1]
        n8 = E.tick()
        labels8 = [p[1] for p in pushed]
        check("红砖变绿砖触发（OUTPUT3 0→1）",
              "红砖变绿砖" in labels8, str(labels8))
        check("砖再翻只触发红变绿 1 条", n8 == 1, "n=%d" % n8)

        # 取不到指标 ≠ 不满足
        ind_state["s1"] = None
        ind_state["brick"] = None
        pushed.clear()
        n9 = E.tick()
        st9 = S.load_state(st_path)
        check("指标取不到 → 不触发、edge 不变",
              n9 == 0 and st9["edge"].get("000001.SZ|s1") is True,
              "n=%d edge=%r" % (n9, st9["edge"].get("000001.SZ|s1")))
    finally:
        E._fetch_quotes = orig_q
        E._fetch_bars = orig_b
        E._should_run = orig_run
        F.notify_reminder = orig_notify


# ============================================================

def test_s1_brick(R):
    print("\n[11] S1 / 砖 纯判定")
    # s1_hit：OUTPUT3==0 → 触发
    check("s1: OUTPUT3=0 → 触发", R.s1_hit([1, 1, 0])[0] is True,
          str(R.s1_hit([1, 1, 0])))
    check("s1: OUTPUT3=1 → 不触发", R.s1_hit([1, 1, 1])[0] is False)
    check("s1: 空序列 → 不评估", R.s1_hit([]) == (None, None))
    check("s1: 末尾 None → 不评估", R.s1_hit([1, None]) == (None, None))
    # brick_hit
    check("g2r: 1→0 触发", R.brick_hit([1, 0], "g2r")[0] is True)
    check("g2r: 0→1 不触发", R.brick_hit([0, 1], "g2r")[0] is False)
    check("g2r: 1→1 不触发", R.brick_hit([1, 1], "g2r")[0] is False)
    check("r2g: 0→1 触发", R.brick_hit([0, 1], "r2g")[0] is True)
    check("r2g: 1→0 不触发", R.brick_hit([1, 0], "r2g")[0] is False)
    check("砖: 只有 1 根 → 不评估", R.brick_hit([1], "g2r") == (None, None))
    check("砖: 有 None → 不评估", R.brick_hit([None, 0], "g2r") == (None, None))
    check("砖: 未知方向 → 不评估", R.brick_hit([1, 0], "xxx") == (None, None))
    # DETECTORS 注册
    import remind_engine as E
    check("DETECTORS 注册了 s1/砖",
          all(k in E.DETECTORS for k in ("s1", "brick_g2r", "brick_r2g")))
    check("DETECTORS['s1'] 可调用",
          E.DETECTORS["s1"]({"s1_o3": [1, 0]})[0] is True)


def main():
    ap = argparse.ArgumentParser(description="自选提醒纯逻辑自检")
    ap.add_argument("--no-node", action="store_true",
                    help="跳过 Node 黄金对拍")
    args = ap.parse_args()

    print("=" * 64)
    print("自选提醒 · 纯逻辑自检")
    print("=" * 64)

    R = test_import_clean()
    test_types(R)
    test_num(R)
    test_sma(R)
    test_gain(R)
    test_kdj_j(R)
    test_kdj_golden(R, use_node=not args.no_node)
    test_aggregate(R)
    test_state()
    test_events()
    test_s1_brick(R)
    test_engine()

    passed = sum(1 for _, ok, _ in _results if ok)
    failed = len(_results) - passed
    print("\n" + "=" * 64)
    print("  结果: %d 通过 / %d 失败 / 共 %d" % (passed, failed, len(_results)))
    print("=" * 64)
    if failed:
        print("\n失败项:")
        for name, ok, detail in _results:
            if not ok:
                print("  - %s%s" % (name, ("  —— " + detail) if detail else ""))
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
