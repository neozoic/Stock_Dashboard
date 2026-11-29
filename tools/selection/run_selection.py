#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
选股调度器：跑所有选股方法 → 各写一个 logs/selection/<id>.json

综合选股页的「选股汇总」会扫描那个目录，自动聚合展示。

用法:
    python tools/selection/run_selection.py            # 跑全部方法
    python tools/selection/run_selection.py --only b1  # 只跑某一个
    python tools/selection/run_selection.py --list     # 列出已注册的方法

退出码: 0=全部正常（含"方法返回 0 只"）, 1=有方法抛异常

设计要点:
- **单个方法崩了不影响其他方法**：每个方法独立 try/except，失败写 status=error
- 方法返回 0 只也照样写文件（带 status），前端才能显示"今日无标的"而不是"没跑过"
- 写文件用原子替换，避免前端读到半截 JSON
"""
import argparse
import io
import json
import os
import sys
import time
import traceback
from datetime import datetime, timezone, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(os.path.dirname(HERE))   # tools/selection -> 项目根
sys.path.insert(0, HERE)

import methods as M  # noqa: E402

BJ_TZ = timezone(timedelta(hours=8))
OUT_DIR = os.path.join(PROJECT_DIR, "logs", "selection")

# 方法注册表 —— 新增方法在这里加一行即可
METHODS = [
    # (id, 显示名, 函数, 当前状态)
    ("quant",          "量化战法",  M.run_quant,          "stub"),
    ("b1",             "B1 战法",   M.run_b1,             "stub"),
    ("b2",             "B2 战法",   M.run_b2,             "stub"),
    ("single_needle",  "单针战法",  M.run_single_needle,  "stub"),
    ("brick",          "搬砖战法",  M.run_brick,          "stub"),
]


def _bj_now():
    return datetime.now(BJ_TZ)


def _trade_date_str():
    """选股依据的交易日。收盘后跑就是今天；周末/节假日跑则回退到最近工作日。

    这里只做"粗粒度"：周一~周五取今天，周末回退到周五。
    **节假日**需要精确交易日历时再接入 akshare 交易日历（与 alert_monitor 一致）。
    """
    d = _bj_now()
    while d.weekday() >= 5:          # 5=周六 6=周日
        d -= timedelta(days=1)
    return d.strftime("%Y%m%d")


def _atomic_write(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with io.open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def run_one(mid, name, fn, base_status, trade_date, log, order=0):
    ctx = {
        "trade_date": trade_date,
        "log": log,
    }
    started = time.time()
    status = base_status
    note = ""
    stocks = []
    try:
        result = fn(ctx) or []
        if not isinstance(result, list):
            raise TypeError("方法返回类型应为 list，实际 %s" % type(result).__name__)
        stocks = result
        if base_status == "stub":
            note = "规则待补全"
        elif stocks:
            status = "ok"
        else:
            status = "ok"
            note = "今日无标的"
    except Exception as e:
        status = "error"
        note = "%s: %s" % (type(e).__name__, e)
        log("  [ERROR] %s 抛异常: %s" % (name, e))
        log("  " + traceback.format_exc().replace("\n", "\n  ")[:1500])

    payload = {
        "method": mid,
        "method_name": name,
        # 注册顺序 —— 前端按它排（否则按文件名排会变成 b1/b2/brick/quant/...）
        "order": order,
        "status": status,                 # stub / ok / error
        "note": note,
        "generated_at": _bj_now().strftime("%Y-%m-%d %H:%M:%S"),
        "trade_date": trade_date,
        "elapsed_sec": round(time.time() - started, 2),
        "stocks": stocks,
    }
    path = os.path.join(OUT_DIR, mid + ".json")
    try:
        _atomic_write(path, payload)
    except Exception as e:
        log("  [ERROR] 写 %s 失败: %s" % (path, e))
        return False

    log("  %-8s %-6s %3d 只  %s" % (mid, status, len(stocks), note))
    return status != "error"


def main():
    ap = argparse.ArgumentParser(description="选股调度器")
    ap.add_argument("--only", default=None, help="只跑指定方法 id")
    ap.add_argument("--list", action="store_true", help="列出已注册方法")
    args = ap.parse_args()

    if args.list:
        for mid, name, _fn, st in METHODS:
            print("%-16s %-8s %s" % (mid, st, name))
        return 0

    def log(msg):
        print(msg, flush=True)

    trade_date = _trade_date_str()
    log("=" * 56)
    log("选股任务开始  交易日=%s  方法数=%d" % (trade_date, len(METHODS)))
    log("输出目录: %s" % OUT_DIR)

    targets = METHODS
    if args.only:
        targets = [m for m in METHODS if m[0] == args.only]
        if not targets:
            log("[FAIL] 没有 id=%s 的方法（用 --list 查看）" % args.only)
            return 1

    all_ok = True
    for idx, (mid, name, fn, st) in enumerate(targets):
        ok = run_one(mid, name, fn, st, trade_date, log, order=idx)
        all_ok = all_ok and ok

    log("选股任务结束")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
