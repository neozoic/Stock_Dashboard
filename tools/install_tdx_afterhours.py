#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
注册「通达信盘后数据同步」计划任务（每天北京时间 17:30）

为什么
----
通达信客户端的**本地日线**会停在旧日期（2026-12-09 实测：末根 20261208，
差当天一根）—— 看板当天能显示 12-09 靠的是 `_patch_stock_tail` 用**新浪**
补尾，而新浪是外部源、依赖网络（实测 DNS 挂过 343 次）。TDX 本地数据才是稳的底座。

下载方式（2026-12-10 更新：走命令，不走 GUI）
--------------------------------------------
**不需要重启客户端、不碰界面** —— `TPythClient.dll` 的
`ReFreshCacheKLine` 就是"按需下载日线"命令：客户端从服务器拉数据、
**写进 vipdoc/<market>/lday/<code>.day**。实测与 GUI 下载内容逐字节一致。

走看板的 `/api/tdx/refresh`（用看板现成的 TQ 连接，不占槽位）。
全量约 9500 只 → 约 100 批 → **40~50 秒**。

⚠️ 三个必须注意的点（实测踩出来的）：
  1. **按市场分组**：一次调用只处理一个市场的代码，混传会静默忽略后面的；
  2. **排除退市/长期停牌**：下载服务器上已不存在的代码会**把客户端搞崩**
     （实测 000003.SZ）；现在用「末根日期比最新早 30 天以上」过滤；
  3. **代码表要缓存在 logs/tdx_day_codes.json**：只靠本地 .day 文件反推的话，
     文件一旦被删它的代码就从表里消失，永远补不回来（ETF/板块指数/B股
     也不在 A 股列表里）。

GUI 兜底：`--gui` 仍保留（重启客户端 + 点「是(&Y)」），但默认不用。

⚠️ **时区**（2026-12-10 踩到）：schtasks 用的是**系统本地时间**，
   而这台机器是**美东（UTC-5）**，不是北京时间。
   要北京时间 17:30 = 本地 **04:30**（美东冬令时）。
   （夏令时 EDT=UTC-4 时本地 04:30 = 北京 16:30，偏早 1 小时；
    届时重跑本脚本 / 把任务改到本地 05:30。）

时间选**北京时间 17:30**（= 本地 04:30，2026-12-18 校准）：
  - 15:00 A 股收盘；服务端盘后日线实测到 ~16:47–17:16 才陆续可下载
    （16:30 跑太早：12-16 0 更新、12-17 批量 503、12-18 全批 success 但末根仍昨天）
  - 命令路径没拿到当日数据时 tdx_afterhours.py 会自动走 GUI 兜底
    （重启客户端 + 点启动时「是(&Y)」下载补全，实测 ~3 分钟下完三市场）
  - 避开 0AMV 的每日任务（15:30 收盘 + 活跃市值推送）

可靠性（2026-12-13 由 tdx_afterhours.py 自己负责，任务动作不用改）
----------------------------------------------------------------
  - 输出落 `logs/tdx_afterhours.log`（超过 2MB 轮转一份 .1）
  - 首次失败等 30 分钟自动重试一次；两次都失败才推 error 级飞书
  - `--retry-wait 0` 关重试，`--no-notify` 关通知（人工排查时用）

错峰
----
0AMV 的每日任务（`compass_0amv/daily_0amv.py`）也在盘后跑，
两边都要用指南针/通达信。

安装：
    python tools/install_tdx_afterhours.py            # 注册
    python tools/install_tdx_afterhours.py --uninstall # 卸载
    python tools/install_tdx_afterhours.py --status    # 查看
"""
import argparse
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone


def bj_now():
    return datetime.now(timezone(timedelta(hours=8)))

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(PROJECT_DIR, "tools", "tdx_afterhours.py")
TASK_NAME = "TDX_AfterHours_Sync"
PYTHON = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
# ⚠️ **本地时间**（这台机器是美东 UTC-5）—— 北京 17:30 = 本地 04:30
#    （2026-12-18 校准：16:30 太早，服务端盘后日线常到 16:50~17:15 才出）
RUN_AT = "04:30"


def run(args):
    r = subprocess.run(args, capture_output=True, text=True)
    return r.returncode == 0, (r.stdout or "") + (r.stderr or "")


def install():
    if not os.path.exists(SCRIPT):
        print("[ERROR] 找不到 %s" % SCRIPT)
        return False
    pythonw = PYTHON if os.path.exists(PYTHON) else sys.executable
    action = '"%s" "%s" --run --force' % (pythonw, SCRIPT)
    # 先删旧的（schtasks /create 同名会报错）
    run(["schtasks", "/delete", "/tn", TASK_NAME, "/f"])
    ok, out = run(["schtasks", "/create",
                    "/tn", TASK_NAME,
                    "/tr", action,
                    "/sc", "daily",
                    "/st", RUN_AT,
                    "/f"])
    if ok:
        print("[OK] 计划任务 '%s' 已注册（本地 %s，约合北京 %s）"
          % (TASK_NAME, RUN_AT,
             (bj_now().replace(hour=int(RUN_AT[:2]), minute=int(RUN_AT[3:]))
              + timedelta(hours=13)).strftime("%H:%M")))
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
