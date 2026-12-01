#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
注册选股任务的 Windows 计划任务（收盘后自动跑一次）。

任务: Stock_Dashboard_Selection
  · 默认 **北京时间 15:30**（与 0AMV 每日任务同一时间点），只在工作日运行
  · 执行 run_selection.py：跑所有选股方法 → 写 logs/selection/*.json
  · 综合选股页的「选股汇总」会自动读取这些文件

关于时区: 本机不是北京时间。北京时间 = 本机 + (北京 UTC 偏移 - 本机 UTC 偏移)。
  美东冬令时(EST, UTC-5) → 差 13 小时，北京 15:30 = 本机 02:30
  美东夏令时(EDT, UTC-4) → 差 12 小时，北京 15:30 = 本机 03:30
本脚本**按注册那一刻的时差换算**，所以夏令时切换后需要重跑一次。

用法:
    python tools/selection/install_task.py                  # 注册（北京 15:30）
    python tools/selection/install_task.py --bj-time 16:00
    python tools/selection/install_task.py --remove
"""
import argparse
import os
import subprocess
import sys
from datetime import datetime, timezone, timedelta

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

HERE = os.path.dirname(os.path.abspath(__file__))
TASK_NAME = "Stock_Dashboard_Selection"
BJ_TZ = timezone(timedelta(hours=8))


def find_pythonw():
    """优先用同目录 python 的 pythonw（计划任务下不弹控制台）"""
    cand = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    return cand if os.path.exists(cand) else sys.executable


def bj_to_local(hhmm):
    """北京时间 HH:MM -> 本机时间 HH:MM（按当前时差换算，处理跨天）"""
    h, m = (int(x) for x in hhmm.split(":"))
    now = datetime.now().astimezone()
    off = now.utcoffset() or timedelta(0)
    delta = BJ_TZ.utcoffset(None) - off      # 北京 - 本机
    local_minutes = (h * 60 + m - int(delta.total_seconds() // 60)) % (24 * 60)
    return "%02d:%02d" % (local_minutes // 60, local_minutes % 60)


def run_schtasks(args):
    r = subprocess.run(["schtasks"] + args, capture_output=True, text=True,
                       encoding="gbk", errors="replace",
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return r.returncode == 0, (r.stdout or r.stderr).strip()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bj-time", default="15:30", help="北京时间（默认 15:30）")
    ap.add_argument("--remove", action="store_true")
    ap.add_argument("--task-name", default=TASK_NAME,
                    help="任务名（默认 %s）" % TASK_NAME)
    ap.add_argument("--args", default="",
                    help="传给 run_selection.py 的额外参数，例如 --skip-if-done")
    args = ap.parse_args()

    task_name = args.task_name

    if args.remove:
        ok, out = run_schtasks(["/delete", "/tn", task_name, "/f"])
        print("[%s] 卸载 %s" % ("OK" if ok else "FAIL", task_name))
        return 0 if ok else 1

    script = os.path.join(HERE, "run_selection.py")
    if not os.path.exists(script):
        print("[FAIL] 找不到 %s" % script)
        return 1
    action = '"%s" "%s"' % (find_pythonw(), script)
    if args.args:
        action += " " + args.args
    local_time = bj_to_local(args.bj_time)

    ok, out = run_schtasks([
        "/create", "/tn", task_name, "/tr", action,
        "/sc", "weekly", "/d", "MON,TUE,WED,THU,FRI",
        "/st", local_time, "/f",
    ])
    print("[%s] 注册计划任务 %s" % ("OK" if ok else "FAIL", task_name))
    print("  执行时间: 北京时间 %s = 本机时间 %s（工作日）" % (args.bj_time, local_time))
    print("  动作    : %s" % action)
    if out:
        print("  " + out.replace("\n", "\n  "))
    if not ok:
        return 1

    ok2, out2 = run_schtasks(["/query", "/tn", task_name, "/fo", "LIST", "/v"])
    for line in (out2 or "").splitlines():
        if any(k in line for k in ("TaskName", "Status", "Next Run", "Task To Run", "Last Result")):
            print("  " + line.strip())
    print("\n立即试跑: schtasks /run /tn %s" % task_name)
    print("注意: 夏令时/冬令时切换后时差变 1 小时，需要重跑本脚本")
    return 0


if __name__ == "__main__":
    sys.exit(main())
