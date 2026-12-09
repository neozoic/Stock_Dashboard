#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
注册「通达信盘后数据同步」计划任务（每天 16:30）

为什么
----
通达信客户端的**本地日线**会停在旧日期（2026-12-09 实测：末根 20261208，
差当天一根）—— 看板当天能显示 12-09 靠的是 `_patch_stock_tail` 用**新浪**
补尾，而新浪是外部源、依赖网络（实测 DNS 挂过 343 次）。TDX 本地数据才是稳的底座。

下载入口（2026-12-09 查实）
----------------------------
V7.72 里**没有**可见的「盘后数据下载」菜单项 —— 数据页侧栏（翻到「宏观分析」
为止）、功能菜单、选项菜单都找过了。唯一入口是**客户端启动时**弹的
「是否要下载补全」对话框，点「是(&Y)」= "下载所有沪深京品种的日线数据"
（exe 字符串：`盘后数据下载` / `下载所有沪深京品种的日线数据`）。
⇒ **要触发就得让客户端重新起一次** ⇒ 动作里带 `--restart-client`。

实测（2026-12-09 23:43~23:56）：重启 → 自动登录 → 点「是(&Y)」→ 下载 →
本地日线末根 20261208 → **20261209**（抽样 400 个文件全部更新）。

副作用
------
重启客户端会断掉看板的 TQ 连接 —— 看门狗（`dashboard_watchdog`）会在
下一个 5 分钟节点把看板拉起来；而且客户端没起来时看门狗走的是
「通达信未登录」分支，**不会**误报「看板连不上通达信」。

时间选 **16:30**：
  - 15:00 A 股收盘，留 90 分钟给通达信/交易所把日线发下来
    （通达信自己的定时下载也在收盘后，15:50 偶尔会拿到不完整的日线）
  - 避开 0AMV 的每日任务（15:30 收盘 + 活跃市值推送）—— 见下方"错峰"说明

错峰
----
0AMV 的每日任务（`compass_0amv/daily_0amv.py`）也在盘后跑，
两边都要用指南针/通达信。**本任务用 schtasks 注册在 16:30**。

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
RUN_AT = "16:30"


def run(args):
    r = subprocess.run(args, capture_output=True, text=True)
    return r.returncode == 0, (r.stdout or "") + (r.stderr or "")


def install():
    if not os.path.exists(SCRIPT):
        print("[ERROR] 找不到 %s" % SCRIPT)
        return False
    pythonw = PYTHON if os.path.exists(PYTHON) else sys.executable
    action = '"%s" "%s" --run --restart-client --force' % (pythonw, SCRIPT)
    # 先删旧的（schtasks /create 同名会报错）
    run(["schtasks", "/delete", "/tn", TASK_NAME, "/f"])
    ok, out = run(["schtasks", "/create",
                    "/tn", TASK_NAME,
                    "/tr", action,
                    "/sc", "daily",
                    "/st", RUN_AT,
                    "/f"])
    if ok:
        print("[OK] 计划任务 '%s' 已注册（每天 %s）" % (TASK_NAME, RUN_AT))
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
