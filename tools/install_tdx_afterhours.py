#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
注册「通达信盘后数据同步」计划任务（每天 15:30）

为什么
----
通达信客户端的本地日线/快照会停在旧日期（2026-12-08 实测：停在 12-07），
因为客户端停在首页**没人触发下载**。通达信的「盘后数据下载」是经典界面的
菜单项，没有配置开关也没有命令行参数 —— 只能 GUI 自动化，
而 GUI 自动化必须避开盘中（会打断看盘）。

所以：**每天收盘后自动跑一次**。

时间选 **15:30**：
  - 15:00 A 股收盘，留 30 分钟给通达信/交易所把日线发下来
  - 早于 0AMV 的每日任务（15:30 前后）会撞车 —— 见下方"错峰"说明

错峰
----
0AMV 的每日任务（`compass_0amv/daily_0amv.py`）也在盘后跑，
两边都要用指南针/通达信。**本任务用 schtasks 注册在 15:30**，
如果发现与 0AMV 冲突，把分钟数往后挪（`/st 15:40`）。

安装：
    python tools/install_tdx_afterhours.py            # 注册
    python tools/install_tdx_afterhours.py --uninstall # 卸载
    python tools/install_tdx_afterhours.py --status    # 查看
"""
import argparse
import os
import subprocess
import sys

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(PROJECT_DIR, "tools", "tdx_afterhours.py")
TASK_NAME = "TDX_AfterHours_Sync"
PYTHON = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")


def run(args):
    r = subprocess.run(args, capture_output=True, text=True)
    return r.returncode == 0, (r.stdout or "") + (r.stderr or "")


def install():
    if not os.path.exists(SCRIPT):
        print("[ERROR] 找不到 %s" % SCRIPT)
        return False
    pythonw = PYTHON if os.path.exists(PYTHON) else sys.executable
    action = '"%s" "%s" --run' % (pythonw, SCRIPT)
    # 先删旧的（schtasks /create 同名会报错）
    run(["schtasks", "/delete", "/tn", TASK_NAME, "/f"])
    ok, out = run(["schtasks", "/create",
                    "/tn", TASK_NAME,
                    "/tr", action,
                    "/sc", "daily",
                    "/st", "15:30",
                    "/f"])
    if ok:
        print("[OK] 计划任务 '%s' 已注册（每天 15:30）" % TASK_NAME)
        print("     动作: %s" % action)
    else:
        print("[ERROR] 注册失败: %s" % out.strip())
        return False
    print()
    print("查看 : schtasks /query /tn \"%s\" /v /fo list" % TASK_NAME)
    print("立即跑: schtasks /run  /tn \"%s\"" % TASK_NAME)
    print("卸载 : python tools/install_tdx_afterhours.py --uninstall")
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
    ap = argparse.ArgumentParser(description="注册通达信盘后数据同步任务")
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
