#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
选股调度器：跑所有选股方法 → 各写一个 logs/selection/<id>.json

综合选股页的「选股汇总」会扫描那个目录，自动聚合展示。

用法:
    python tools/selection/run_selection.py            # 跑全部方法
    python tools/selection/run_selection.py --only b1  # 只跑某一个
    python tools/selection/run_selection.py --list     # 列出已注册的方法
    python tools/selection/run_selection.py --probe    # 只探测公式是否存在（不扫描全市场）

退出码: 0=全部正常（含"方法返回 0 只"）, 1=有方法抛异常

设计要点:
- **方法注册表在 strategies.json** —— 加方法、改规则、改公式名都不改代码
- **单个方法崩了不影响其他方法**：每个方法独立 try/except，失败写 status=error
- **方法返回 0 只也照样写文件**（带 status），前端才能显示"今日无标的"而不是"没跑过"
- **方法级超时保护**：每个方法有 deadline（默认 600s），扫描批次之间检查，
  超了就当失败收手，不让一个方法把整轮任务拖死
- **TQ 槽位纪律**：全程只开**一个**通达信连接（独立 mode），所有方法共用，
  结束时统一 close 归还槽位。绝不 import tdx_client（它 import 就有副作用）
- **写文件用原子替换**，避免前端读到半截 JSON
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

import methods as M       # noqa: E402
import tq_formula as TQ   # noqa: E402

BJ_TZ = timezone(timedelta(hours=8))
OUT_DIR = os.path.join(PROJECT_DIR, "logs", "selection")
LOG_FILE = os.path.join(PROJECT_DIR, "logs", "selection.log")
CONFIG_FILE = os.path.join(HERE, "strategies.json")

# pythonw（计划任务）下 sys.stdout 是 None —— print() 变成空操作，
# 日志必须自己写文件，否则跑完什么都没留下。
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w")
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def _bj_now():
    return datetime.now(BJ_TZ)


def log(msg):
    line = "[%s] %s" % (_bj_now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        print(line, flush=True)
    except Exception:
        pass
    try:
        os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
        with io.open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def load_config():
    """读 strategies.json。文件缺失/坏掉时返回一份默认配置（不崩）。"""
    try:
        with io.open(CONFIG_FILE, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception as e:
        log("[WARN] 读 %s 失败(%s)，用默认配置" % (CONFIG_FILE, e))
        cfg = {}
    cfg.setdefault("tdx_mode", TQ.DEFAULT_MODE)
    cfg.setdefault("method_timeout_sec", 600)
    cfg.setdefault("batch_size", 100)
    cfg.setdefault("methods", [])
    return cfg


def _trade_date_str():
    """选股依据的交易日。收盘后跑就是今天；周末回退到最近工作日。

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


def _is_stub(cfg):
    """这个方法是不是「规则待补全」。

    engine=tdx_formula 且 formula 留空 → stub
    engine=python 且没登记实现      → stub
    """
    engine = cfg.get("engine", "tdx_formula")
    if engine == "tdx_formula":
        return not (cfg.get("formula") or "").strip()
    fn = M.PY_METHODS.get(cfg.get("id"))
    return fn is None or not getattr(fn, "implemented", True)


def _dispatch(mid, cfg, ctx):
    """按 engine 分派到具体实现。"""
    engine = cfg.get("engine", "tdx_formula")
    if engine == "tdx_formula":
        fn = getattr(M, "run_" + mid, None)
        if fn is None:
            raise NotImplementedError("methods.py 里没有 run_%s" % mid)
        return fn(ctx)
    fn = M.PY_METHODS.get(mid)
    if fn is None:
        raise NotImplementedError("PY_METHODS 里没有登记 %s" % mid)
    return fn(ctx)


def run_one(mid, cfg, order, trade_date, log, runner_box, timeout_sec, limit=0,
            skip_if_done=False):
    """跑一个方法并落盘。返回 True=没抛异常。"""
    name = cfg.get("name", mid)
    started = time.time()
    status = "ok"
    note = ""
    stocks = []

    if skip_if_done and _already_done(mid, trade_date):
        # 已经有今天的结果了 —— **不动那个文件**（保住原来的 generated_at 和标的）
        log("  %-14s skip    今日已跑过，跳过" % mid)
        return True

    if _is_stub(cfg):
        status = "stub"
        note = "规则待补全"
        _write_result(mid, name, order, status, note, trade_date, started, stocks, cfg)
        log("  %-14s %-6s %3d 只  %s" % (mid, status, 0, note))
        return True

    deadline = time.time() + timeout_sec
    ctx = {
        "trade_date": trade_date,
        "log": log,
        "deadline": deadline,
        "cfg": cfg,
        "runner": None,
        "limit": limit,
    }
    try:
        # TQ 连接**懒加载**：全部方法都跳过时（晚间兜底任务）根本不需要开，
        # 也就不会因为"通达信没启动"而误报失败
        if cfg.get("engine", "tdx_formula") == "tdx_formula":
            ctx["runner"] = runner_box["ensure"]()
        result = _dispatch(mid, cfg, ctx) or []
        if not isinstance(result, list):
            raise TypeError("方法返回类型应为 list，实际 %s" % type(result).__name__)
        stocks = result
        if not stocks:
            note = "今日无标的"
    except NotImplementedError as e:
        status = "stub"
        note = str(e) or "规则待补全"
    except TimeoutError as e:
        status = "error"
        note = "超时（超过 %ds）：%s" % (timeout_sec, e)
        log("  [ERROR] %s 超时" % name)
        _backup_last_ok(mid)
    except Exception as e:
        status = "error"
        note = "%s: %s" % (type(e).__name__, e)
        log("  [ERROR] %s 抛异常: %s" % (name, e))
        log("  " + traceback.format_exc().replace("\n", "\n  ")[:1500])
        _backup_last_ok(mid)

    _write_result(mid, name, order, status, note, trade_date, started, stocks, cfg)
    log("  %-14s %-6s %3d 只  %s" % (mid, status, len(stocks), note))
    return status != "error"


def _already_done(mid, trade_date):
    """今天这个方法已经有成功结果了吗（--skip-if-done 用）。

    判据是「跑成功过」而不是「选出了票」：一个正常返回 0 只的方法会被写成
    status="ok" + note="今日无标的"，它**就是**今天的结果。原来的判据多加了
    `bool(d.get("stocks"))`，于是每个无命中的方法都被判成"没跑过"，
    21:30 兜底任务会对它们逐个重跑一遍全市场扫描（每方法 600s 超时窗口）。
    """
    path = os.path.join(OUT_DIR, mid + ".json")
    try:
        with io.open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return False
    return (d.get("status") == "ok"
            and str(d.get("trade_date")) == trade_date)


def _backup_last_ok(mid):
    """出错覆盖之前，把**上次成功**的结果另存一份。

    页面在本次运行失败时退回显示它（后端读 <id>.last_ok.json），
    而不是让"选股汇总"整个空掉。
    """
    src = os.path.join(OUT_DIR, mid + ".json")
    try:
        with io.open(src, "r", encoding="utf-8") as f:
            old = json.load(f)
        if old.get("status") == "ok" and old.get("stocks"):
            dst = os.path.join(OUT_DIR, mid + ".last_ok.json")
            _atomic_write(dst, old)
    except Exception:
        pass


def _archive_results(trade_date, keep_days=60):
    """把当天的各方法结果归档到 logs/selection/archive/<trade_date>/。

    归档目录是「按日期查看历史选股结果」的数据源 ——
    logs/selection/<id>.json 只留最新一份（每天被覆盖）。
    """
    dst_dir = os.path.join(OUT_DIR, "archive", trade_date)
    try:
        os.makedirs(dst_dir, exist_ok=True)
    except Exception as e:
        log("  [ERROR] 建归档目录失败: %s" % e)
        return
    n = 0
    for fname in os.listdir(OUT_DIR):
        if not fname.endswith(".json"):
            continue
        src = os.path.join(OUT_DIR, fname)
        try:
            with io.open(src, "r", encoding="utf-8") as f:
                d = json.load(f)
        except Exception:
            continue
        # 只归档属于这一天的结果（最新的那份文件可能是昨天的）
        if str(d.get("trade_date")) != trade_date:
            continue
        try:
            _atomic_write(os.path.join(dst_dir, fname), d)
            n += 1
        except Exception as e:
            log("  [ERROR] 归档 %s 失败: %s" % (fname, e))
    log("  已归档 %d 个方法结果 -> %s" % (n, os.path.join("archive", trade_date)))

    # 只保留最近 keep_days 天
    arch_root = os.path.join(OUT_DIR, "archive")
    try:
        days = sorted(d for d in os.listdir(arch_root)
                      if len(d) == 8 and d.isdigit())
        for old in days[:-keep_days] if len(days) > keep_days else []:
            import shutil
            shutil.rmtree(os.path.join(arch_root, old), ignore_errors=True)
            log("  清理旧归档: %s" % old)
    except Exception:
        pass


def _write_result(mid, name, order, status, note, trade_date, started, stocks, cfg):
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
        "formula": cfg.get("formula", ""),
        "stocks": stocks,
    }
    path = os.path.join(OUT_DIR, mid + ".json")
    try:
        _atomic_write(path, payload)
    except Exception as e:
        log("  [ERROR] 写 %s 失败: %s" % (path, e))


def main():
    ap = argparse.ArgumentParser(description="选股调度器")
    ap.add_argument("--only", default=None, help="只跑指定方法 id")
    ap.add_argument("--list", action="store_true", help="列出已注册方法")
    ap.add_argument("--probe", action="store_true",
                    help="只探测通达信公式是否存在（不扫描全市场）")
    ap.add_argument("--limit", type=int, default=0,
                    help="只扫前 N 只股票（试跑用；0=全市场）")
    ap.add_argument("--skip-if-done", action="store_true",
                    help="今天已经有成功结果的方法就跳过（晚间兜底任务用）")
    args = ap.parse_args()

    cfg = load_config()
    methods = cfg["methods"]

    if args.list:
        for m in methods:
            st = "stub" if _is_stub(m) else "ok"
            print("%-16s %-8s %-12s %s" % (m.get("id"), st,
                                           m.get("engine", "tdx_formula"),
                                           m.get("formula") or m.get("note", "")))
        return 0

    targets = methods
    if args.only:
        targets = [m for m in methods if m.get("id") == args.only]
        if not targets:
            log("[FAIL] 没有 id=%s 的方法（用 --list 查看）" % args.only)
            return 1

    trade_date = _trade_date_str()
    log("=" * 56)
    log("选股任务开始  交易日=%s  方法数=%d" % (trade_date, len(targets)))
    log("输出目录: %s" % OUT_DIR)

    runner_box = {"runner": None}

    def _ensure_runner():
        """懒加载通达信连接：只有真的要跑公式才开，全部跳过时不开。

        失败直接抛异常 —— 由方法的 try/except 记成 status=error，
        不会把整轮任务打成"FATAL"（比如通达信没启动，但今天的结果已经在了）。
        """
        if runner_box["runner"] is None:
            mode = cfg.get("tdx_mode", TQ.DEFAULT_MODE)
            log("打开通达信连接（mode=%d，独立槽位，结束时归还）" % mode)
            runner = TQ.TQFormulaRunner(mode=mode, log=log)
            runner.open()
            runner_box["runner"] = runner
        return runner_box["runner"]

    runner_box["ensure"] = _ensure_runner

    all_ok = True
    try:
        if args.probe:
            try:
                runner = _ensure_runner()
            except Exception as e:
                log("[FAIL] 通达信连接打不开: %s" % e)
                return 1
            for m in targets:
                formula = (m.get("formula") or "").strip()
                if not formula:
                    log("  %-14s (未配置公式)" % m.get("id"))
                    continue
                exists, detail = runner.probe_formula(formula)
                log("  %-14s 公式「%s」 %s %s" % (
                    m.get("id"), formula, "存在" if exists else "不存在", detail))
            return 0

        for idx, m in enumerate(targets):
            ok = run_one(m.get("id"), m, idx, trade_date, log, runner_box,
                         cfg.get("method_timeout_sec", 600), limit=args.limit,
                         skip_if_done=args.skip_if_done)
            all_ok = all_ok and ok
        # 归档当天的结果（供「按日期查看历史选股」用）
        if not args.probe:
            _archive_results(trade_date)
    finally:
        # 槽位必须归还 —— 只有进程被强杀才会漏，4 个烧光后通达信再也起不来
        runner = runner_box.get("runner")
        if runner is not None:
            runner.close()
            runner_box["runner"] = None

    log("选股任务结束")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
