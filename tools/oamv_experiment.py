#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""0AMV 推送时序实验报告（2026-12-24 起）

背景：目标是
  · 14:45 推送「即时的盘中活跃市值」（数据时点尽量是 14:44:59）
  · 收盘后第一时间推送「精确收盘」的活跃市值（cde 末点 15:00:00）

oamv_push.py 每次推送会把「实际推送时间 / 数据时点 / 数据来源 / 前收 / 涨跌幅」
追加到 logs/oamv_push_experiment.jsonl。本脚本把这些记录和当日最终 CSV 收盘、
日线首次可用时间（day_update_probe.json）汇总成一张表，连续跑几天就能看出
采集时间与发送时间是否达标。

用法：
  python tools/oamv_experiment.py            # 最近 10 个交易日
  python tools/oamv_experiment.py -n 3       # 只看最近 3 天（含今天）
  python tools/oamv_experiment.py --all      # 全部
"""
import argparse
import csv
import json
import os
import sys
from collections import defaultdict

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_DIR)
try:
    import env_loader
    env_loader.load_env()
except Exception:
    pass
import oamv_push  # noqa: E402

EXP_LOG = oamv_push.EXPERIMENT_LOG
CSV_PATH = oamv_push.DAILY_CSV
PROBE_PATH = os.path.join(oamv_push.COMPASS_0AMV_DIR, "logs", "day_update_probe.json")


def _load_experiment():
    dates = set()
    by = defaultdict(dict)     # date -> {kind: rec}
    if not os.path.exists(EXP_LOG):
        return by, dates
    with open(EXP_LOG, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            d = r.get("date")
            k = r.get("kind")
            if not d or k not in ("intraday", "close"):
                continue
            by[d][k] = r           # 同一天同类型取最新一条
            dates.add(d)
    return by, dates


def _load_close_csv():
    out = {}
    if not os.path.exists(CSV_PATH):
        return out
    with open(CSV_PATH, encoding="utf-8", errors="replace") as f:
        for row in csv.DictReader(f):
            try:
                out[row["date"]] = float(row["close"])
            except Exception:
                pass
    return out


def _load_probe():
    first_hit = {}
    try:
        with open(PROBE_PATH, encoding="utf-8", errors="replace") as f:
            d = json.load(f)
        for h in (d.get("history") or []):
            if h.get("date") and h.get("first_hit"):
                first_hit[str(h["date"])] = h["first_hit"]
        if d.get("first_hit_date") and d.get("first_hit_bj"):
            first_hit[str(d["first_hit_date"])] = d["first_hit_bj"]
    except Exception:
        pass
    return first_hit


def main():
    ap = argparse.ArgumentParser(description="0AMV 推送时序实验报告")
    ap.add_argument("-n", type=int, default=10, help="显示最近 N 个交易日（默认 10）")
    ap.add_argument("--all", action="store_true", help="显示全部")
    args = ap.parse_args()

    by, dates = _load_experiment()
    closes = _load_close_csv()
    probe = _load_probe()
    days = sorted(by.keys())
    if not args.all:
        days = days[-max(1, args.n):]

    if not days:
        print("还没有实验记录（%s 不存在或为空）" % EXP_LOG)
        return 0

    print("0AMV 推送时序实验记录  log=%s" % EXP_LOG)
    print("=" * 110)
    print("%-8s | %-10s %-10s %8s %8s | %-10s %-8s %7s %-10s %-22s %s"
          % ("日期", "14:45推送", "数据时点", "落后秒", "延迟秒",
             "收盘推送", "距收盘", "来源", "数据时点", "收盘值/CSV收盘/差",
             "日线首次可用"))
    print("-" * 110)
    for d in days:
        rec_i = by[d].get("intraday") or {}
        rec_c = by[d].get("close") or {}

        def _t(s):
            return str(s or "--")[-8:]

        i_push = _t(rec_i.get("pushed_at"))
        i_data = str(rec_i.get("data_last_time") or "--")
        i_lag = rec_i.get("data_lag_sec")
        i_delay = rec_i.get("push_delay_sec")
        i_lag_s = "--" if i_lag is None else "%.0f" % i_lag
        i_delay_s = "--" if i_delay is None else "%.0f" % i_delay

        c_push = _t(rec_c.get("pushed_at"))
        c_after = rec_c.get("seconds_after_close")
        c_after_s = "--" if c_after is None else "%.0f" % c_after
        src = rec_c.get("source") or "--"
        if "cde" in src:
            src_short = "cde"
        elif "fde" in src:
            src_short = "fde"
        elif "day.vdat" in src:
            src_short = "day.vdat"
        elif "快照" in src:
            src_short = "snapshot"
        elif "CSV" in src or src == "csv":
            src_short = "csv"
        else:
            src_short = src[:8]
        c_data = str(rec_c.get("data_last_time") or "--")
        val = rec_c.get("value")
        csv_close = closes.get(d.replace("-", ""))
        if val is None:
            vs = "--"
            exact = ""
        else:
            try:
                if csv_close is None:
                    vs = "%.4f / --" % float(val)
                    exact = "（CSV 尚无当日收盘）"
                else:
                    diff = float(val) - float(csv_close)
                    vs = "%.4f / %.4f / %+.4f" % (float(val), float(csv_close), diff)
                    exact = "精确" if abs(diff) < 1e-6 else "差 %.4f" % diff
            except Exception:
                vs = "--"
                exact = ""
        fh = probe.get(d.replace("-", ""), "")
        if fh:
            fh = "就绪 " + fh[-8:]
        print("%-8s | %-10s %-10s %8s %8s | %-10s %-8s %7s %-10s %-22s %-12s %s"
              % (d, i_push, i_data, i_lag_s, i_delay_s,
                 c_push, c_after_s, src_short, c_data, vs, exact, fh))
    print("-" * 110)
    print("说明：落后秒 = 推送时刻 − 数据时点；延迟秒 = 实际推送 − 计划 14:45:00；")
    print("      距收盘 = 实际推送 − 15:00:00；差 = 推送用的收盘值 − CSV 最终收盘（0 即精确）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
