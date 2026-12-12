#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""统一运维入口（把散在文档里的手工命令收成一条）

背景：以前排查/恢复要靠人（或大模型）翻 LOG.md、TASKS.md 找命令，
再一条条敲。常用动作固定下来之后就不该再需要判断力 —— 收进这里。

用法
----
    python tools/ops.py status              # 全景状态：看板 / 通达信 / 指南针 / 计划任务 / 弹窗
    python tools/ops.py popups [--dry-run]  # 清一遍弹窗
    python tools/ops.py restart-dashboard   # 重启看板（走 watchdog --restart，不占预算、不碰通达信）
    python tools/ops.py reset-budget        # 清空重启限流预算（自愈停手后用）
    python tools/ops.py reset-tq-slots      # 重置 TQ 槽位（重启通达信）+ 拉起看板
    python tools/ops.py compass             # 指南针 0AMV 状态（数据日期 / 今天推没推）
    python tools/ops.py jobs                # 只看计划任务

设计：只做编排，不重复实现 —— 每个动作都调用现有脚本来做，
保证「手工跑」和「计划任务跑」是同一条路径。
"""
import argparse
import json
import os
import subprocess
import sys
import urllib.request
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(HERE)
PY = sys.executable
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

OPS_TASKS = [
    "Stock_Dashboard_KeepAlive", "Stock_Dashboard_AutoSync",
    "Stock_Dashboard_Selection", "Stock_Dashboard_Selection_Backup",
    "TDX_AfterHours_Sync",
    "Compass_0AMV_Daily", "Compass_0AMV_Daily_Backup", "Compass_0AMV_Verify",
    "Compass_0AMV_EnsureProbe", "Compass_0AMV_AdjustDailyTime",
    "Compass_0AMV_AutoSync",
    "ClaudeCode_Heartbeat", "ClaudeCode_HeartbeatReport", "ClaudeCode_AutoUpgrade",
]


def run(cmd, timeout=180):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout, creationflags=NO_WINDOW)
        return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()
    except Exception as e:
        return -1, "%s: %s" % (type(e).__name__, e)


def http_json(url, timeout=8):
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception as e:
        return {"_error": "%s: %s" % (type(e).__name__, e)}


def procs():
    code, out = run(["tasklist", "/FO", "CSV", "/NH"], timeout=30)
    want = {"tdxw.exe": "通达信", "wavmain.exe": "指南针", "immainv2.exe": "指南针(H5)",
            "pythonw.exe": "看板/脚本(pythonw)", "cc-connect-v1.3.2-windows-amd64.exe": "cc-connect"}
    found = {}
    for line in out.splitlines():
        parts = line.split('","')
        if len(parts) < 2:
            continue
        name = parts[0].strip('"').lower()
        if name in want:
            found.setdefault(want[name], []).append(parts[1])
    return found


def task_states():
    names = ",".join("'%s'" % n for n in OPS_TASKS)
    ps = ("$ErrorActionPreference='SilentlyContinue';"
          "Get-ScheduledTask | Where-Object { @(%s) -contains $_.TaskName } | ForEach-Object {"
          " $i=$_|Get-ScheduledTaskInfo;"
          " '{0}|{1}|{2}|{3}|{4}' -f $_.TaskName,$_.State,$i.LastTaskResult,"
          " ($i.LastRunTime.ToString('MM-dd HH:mm')),($i.NextRunTime.ToString('MM-dd HH:mm')) }"
          % names)
    code, out = run(["powershell", "-NoProfile", "-Command", ps], timeout=90)
    rows = []
    for line in out.splitlines():
        p = line.strip().split("|")
        if len(p) == 5:
            rows.append(p)
    return rows


def cmd_status():
    print("=== 看板 ===")
    h = http_json("http://127.0.0.1:8765/api/health")
    if "_error" in h:
        print("  ❌ 无响应：%s" % h["_error"])
    else:
        print("  tdx_health=%s  source=%s  akshare=%s  最后数据=%s"
              % (h.get("tdx_health"), h.get("current_source"),
                 h.get("a_share_source"), h.get("last_timestamp")))
        if h.get("last_error"):
            print("  last_error: %s" % str(h["last_error"])[:160])

    print("=== 进程 ===")
    for k, v in procs().items():
        print("  %-16s %s" % (k, ",".join(v)))

    print("=== 指南针 0AMV ===")
    sys.path.insert(0, PROJECT_DIR)
    try:
        import oamv_push
        st = oamv_push.status()
        sch = st.get("schedule", {})
        print("  交易日=%s  今天=%s  实时已推=%s  收盘已推=%s"
              % (st.get("is_trading_day"), st.get("day"),
                 st.get("pushed_intraday"), st.get("pushed_close")))
        print("  时刻：取数 %s / 实时 %s / 收盘 %s / 收尾 %s"
              % (sch.get("fetch_start_at"), sch.get("intraday_at"),
                 sch.get("close_at"), sch.get("fetch_end_at")))
        snap = st.get("intraday") or {}
        if snap:
            print("  最新分时：%s @ %s" % (snap.get("value"), snap.get("last_time_text")))
    except Exception as e:
        print("  读取失败：%s: %s" % (type(e).__name__, e))

    print("=== 弹窗清理（最近 5 条） ===")
    logf = os.path.join(PROJECT_DIR, "logs", "popup_guard.log")
    try:
        with open(logf, "r", encoding="utf-8", errors="replace") as f:
            lines = [x.rstrip() for x in f.readlines() if "[OK]" in x or "[FAIL]" in x]
        for x in lines[-5:]:
            print("  " + x)
        if not lines:
            print("  （还没有清理记录）")
    except Exception:
        print("  （无日志）")

    print("=== 计划任务 ===")
    for name, state, res, last, nxt in task_states():
        flag = "✅" if res == "0" else ("…" if res in ("267009", "267011") else "⚠️")
        print("  %s %-32s %-8s 上次=%s(%s) 下次=%s" % (flag, name, state, last, res, nxt))


def cmd_popups(dry):
    argv = [PY, os.path.join(HERE, "popup_guard.py"), "--once", "--verbose"]
    if dry:
        argv.append("--dry-run")
    code, out = run(argv, timeout=180)
    print(out)
    return code


def cmd_restart_dashboard():
    code, out = run([PY, os.path.join(HERE, "dashboard_watchdog.py"), "--restart"], timeout=400)
    print(out)
    return code


def cmd_reset_budget():
    code, out = run([PY, os.path.join(HERE, "dashboard_watchdog.py"), "--reset-budget"], timeout=120)
    print(out)
    return code


def cmd_reset_slots():
    code, out = run([PY, os.path.join(HERE, "reset_tq_slot.py")], timeout=600)
    print(out)
    return code


def cmd_compass():
    sys.path.insert(0, PROJECT_DIR)
    import oamv_push
    st = oamv_push.status()
    print(json.dumps(st, ensure_ascii=False, indent=2)[:2000])
    return 0


def cmd_jobs():
    for name, state, res, last, nxt in task_states():
        flag = "✅" if res == "0" else ("…" if res in ("267009", "267011") else "⚠️")
        print("%s %-32s %-8s 上次=%s(%s) 下次=%s" % (flag, name, state, last, res, nxt))
    return 0


def main():
    ap = argparse.ArgumentParser(description="Stock_Dashboard 运维入口")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("status", help="全景状态")
    p = sub.add_parser("popups", help="清一遍弹窗")
    p.add_argument("--dry-run", action="store_true")
    sub.add_parser("restart-dashboard", help="重启看板")
    sub.add_parser("reset-budget", help="清空重启限流预算")
    sub.add_parser("reset-tq-slots", help="重置 TQ 槽位（重启通达信）")
    sub.add_parser("compass", help="指南针 0AMV 状态")
    sub.add_parser("jobs", help="计划任务状态")
    args = ap.parse_args()

    print("[ops] %s" % datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    if args.cmd == "status" or args.cmd is None:
        cmd_status()
        return 0
    if args.cmd == "popups":
        return cmd_popups(args.dry_run)
    if args.cmd == "restart-dashboard":
        return cmd_restart_dashboard()
    if args.cmd == "reset-budget":
        return cmd_reset_budget()
    if args.cmd == "reset-tq-slots":
        return cmd_reset_slots()
    if args.cmd == "compass":
        return cmd_compass()
    if args.cmd == "jobs":
        return cmd_jobs()
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
