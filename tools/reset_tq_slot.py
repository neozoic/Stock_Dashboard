#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
重置 TQ 槽位（重启通达信客户端）并恢复看板
============================================

**什么时候用**：看板报 `tdx_health=fail`、日志出现
「close() 仍有 N 个在途 TQ 调用，**跳过连接关闭**」——
说明 mode 槽位泄漏了（进程被强杀，或优雅退出时 drain 不净）。
槽位只有 4 个（0=用户 / 1=看板 / 2=空闲 / 3=选股），漏光后 TQ 再也起不来。

**唯一可靠的复位手段是重启通达信客户端**（它自己管槽位表）。

⚠️ **会打断用户**：通达信是你看盘/下单的软件。但本脚本**只杀 watchdog
自己拉起的那个 PID**（`kill_tdx_client` 的逻辑）—— 你自己开的不动。

用法：
    python tools/reset_tq_slot.py            # 重置槽位 + 拉起看板
    python tools/reset_tq_slot.py --status   # 只看状态
"""
import argparse
import json
import os
import subprocess
import sys
import time

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(PROJECT_DIR, "tools"))

BASE = "http://127.0.0.1:8765"


def log(msg):
    print("[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg), flush=True)


def health():
    import urllib.request
    try:
        with urllib.request.urlopen(BASE + "/api/health", timeout=8) as r:
            return json.loads(r.read().decode())
    except Exception:
        return {}


def dashboard_pids():
    """看板进程 PID 列表。

    ⚠️ **不能用 wmic** —— 新版 Windows 已经不带 wmic.exe 了（WinError 2）。
    用 PowerShell 的 Get-CimInstance（watchdog 里也是这个思路）。
    """
    ps = ("Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
          "Where-Object { $_.CommandLine -like '*stock_dashboard*' } | "
          "ForEach-Object { $_.ProcessId }")
    r = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                       capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=30)
    pids = []
    for line in (r.stdout or "").splitlines():
        line = line.strip()
        if line.isdigit():
            pids.append(int(line))
    return pids


def graceful_stop():
    """优雅关停看板（让 TQ 槽位正常归还）"""
    import urllib.request
    try:
        req = urllib.request.Request(BASE + "/api/shutdown", method="POST")
        with urllib.request.urlopen(req, timeout=15) as r:
            r.read()
        log("已请求看板优雅退出")
    except Exception as e:
        log("优雅关停请求失败（可能没在跑）: %s" % e)
    # ⚠️ **等 90 秒**（原 60）：关停要 drain 在途 TQ 调用（30s）+ join（25s）
    #    + close 线程（40s）。等不够就强杀 → TQ mode 槽位永久泄漏
    #    （进程被强杀时 close() 跑不到，槽位不归还）。
    for _ in range(90):
        if not dashboard_pids():
            log("看板已退出")
            return True
        time.sleep(1)
    log("看板 90s 内没退出，强杀（⚠️ 会漏一个 TQ 槽位 —— "
        "但本脚本接下来本来就要重启通达信重置槽位，所以无所谓）")
    for p in dashboard_pids():
        subprocess.run(["taskkill", "/PID", str(p), "/F"], capture_output=True)
    time.sleep(2)
    return False


def main():
    ap = argparse.ArgumentParser(description="重置 TQ 槽位并恢复看板")
    ap.add_argument("--status", action="store_true")
    args = ap.parse_args()

    log("当前健康: %s" % json.dumps(
        {k: health().get(k) for k in ("tdx_health", "tdx_client_available")},
        ensure_ascii=False))
    if args.status:
        return 0

    import dashboard_watchdog as W

    # ① 优雅关看板
    graceful_stop()

    # ② 重置槽位：杀 watchdog 自己拉起的通达信 → 重新拉起 + 自动登录
    st = {}
    try:
        with open(W.STATE_FILE, "r", encoding="utf-8") as f:
            st = json.load(f)
    except Exception:
        pass
    old_pid = st.get("tdx_pid")
    if not old_pid or not W.tdx_pids():
        log("当前通达信不是 watchdog 拉起的（或没在跑）—— "
            "为重置槽位需要重启它，会打断你看盘")
    killed = W.kill_tdx_client(st)
    if killed:
        log("已结束通达信 PID=%s（槽位已重置）" % killed)
        time.sleep(3)
        ok, pid = W.start_tdx_client()
        if ok:
            log("通达信已重新拉起 PID=%s，等自动登录…" % pid)
            st["tdx_pid"] = pid
            try:
                with open(W.STATE_FILE, "w", encoding="utf-8") as f:
                    json.dump(st, f, ensure_ascii=False)
            except Exception:
                pass
            # ⚠️ **必须等登录成功**（2026-12-09 修）：
            #    原来只等 60 秒就启动看板 —— 通达信重启后要 30~60 秒才加载完，
            #    登录框没点掉的话 TQ 一定连不上（"TQ数据接口初始化失败"），
            #    看板起来就是个空壳（实测踩到：00:04 起来的看板连不上 TQ）。
            #    主动点一次登录（tdx_login.ensure_login），再等它进行情界面。
            logged_in = False
            for _ in range(45):                 # 最多 90 秒
                if W.tdx_logged_in():
                    logged_in = True
                    break
                try:
                    import tdx_login
                    pids = W.tdx_pids()
                    if pids:
                        tdx_login.ensure_login(pids[0], wait_seconds=1)
                except Exception:
                    pass
                time.sleep(2)
            if logged_in:
                log("通达信已登录")
            else:
                log("⚠️ 通达信登录超时 —— 仍继续启动看板，"
                    "但 TQ 可能连不上（需要人工在客户端点一次登录）")
        else:
            log("通达信拉起失败")
    else:
        log("未重启通达信（没杀）—— 槽位可能仍是漏的")

    # ③ 拉起看板
    log("拉起看板…")
    subprocess.Popen(["cmd", "/c", "start", "", "start_dashboard.bat"],
                     cwd=PROJECT_DIR, shell=False,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    for _ in range(50):
        time.sleep(3)
        h = health()
        if h.get("tdx_health") == "ok":
            log("✅ 看板已恢复，tdx_health=ok")
            return 0
    log("⚠️ 起来了吗？当前: %s" % json.dumps(
        {k: health().get(k) for k in ("tdx_health",)}, ensure_ascii=False))
    return 1


if __name__ == "__main__":
    sys.exit(main())
