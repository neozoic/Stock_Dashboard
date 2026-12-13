#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""注册「板块多周期快照」计划任务（每日本地 04:15 = 北京 17:15 / 夏令时 16:15）

为什么是收盘后
--------------
每个周期单独排名要拉全市场约 1072 个板块的 120 日日线资金流，约 1 分钟、
1000+ 个上游请求。前端只读构建好的快照，不参与取数。

时区
----
`schtasks` 用**系统本地时间**，这台机器是美东（UTC-5 / 夏令时 UTC-4）。
本地 04:15 → 北京 17:15（冬令时）/ 16:15（夏令时），两次都在 15:00 收盘后，
也避开了 TDX 盘后同步（本地 03:30）与 0AMV 任务。

用法：
    python tools/install_em_board_multi.py             # 注册
    python tools/install_em_board_multi.py --uninstall # 卸载
    python tools/install_em_board_multi.py --status    # 查看
"""
import argparse
import os
import subprocess
import sys

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(PROJECT_DIR, "tools", "em_board_multi_build.py")
TASK_NAME = "EM_BoardMulti_Daily"
PYTHON = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
RUN_AT = "04:15"


def run(args):
    r = subprocess.run(args, capture_output=True, text=True)
    return r.returncode == 0, (r.stdout or "") + (r.stderr or "")


def install():
    if not os.path.exists(SCRIPT):
        print("[ERROR] 找不到 %s" % SCRIPT)
        return False
    pythonw = PYTHON if os.path.exists(PYTHON) else sys.executable
    action = '"%s" "%s" --run' % (pythonw, SCRIPT)
    run(["schtasks", "/delete", "/tn", TASK_NAME, "/f"])
    ok, out = run(["schtasks", "/create", "/tn", TASK_NAME, "/tr", action,
                   "/sc", "daily", "/st", RUN_AT, "/f"])
    if not ok:
        print("[ERROR] 注册失败: %s" % out.strip())
        return False
    print("[OK] 计划任务 '%s' 已注册（本地 %s）" % (TASK_NAME, RUN_AT))
    print("     动作: %s" % action)
    print("     日志: %s" % os.path.join(PROJECT_DIR, "logs", "em_board_multi_build.log"))
    return True


def uninstall():
    ok, out = run(["schtasks", "/delete", "/tn", TASK_NAME, "/f"])
    print("[OK] 已卸载" if ok else "[WARN] 卸载失败: %s" % out.strip())
    return ok


def status():
    ok, out = run(["schtasks", "/query", "/tn", TASK_NAME, "/v", "/fo", "list"])
    print(out.strip() if ok else "[INFO] 任务未注册")
    return ok


def main():
    ap = argparse.ArgumentParser(description="注册板块多周期快照任务")
    ap.add_argument("--uninstall", action="store_true")
    ap.add_argument("--status", action="store_true")
    args = ap.parse_args()
    if args.uninstall:
        return 0 if uninstall() else 1
    if args.status:
        return 0 if status() else 1
    return 0 if install() else 1


if __name__ == "__main__":
    sys.exit(main())
