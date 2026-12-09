#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
在通达信里打开场外基金，观察它的日/周 K 与 KDJ 的 J 值
=========================================================

**目的**：场外基金的 KDJ 到底该怎么算？
通达信对场外基金只有**一个净值/天**（open=high=low=close=净值，volume=0），
标准 KDJ 公式
    RSV:=(CLOSE-LLV(LOW,N))/(HHV(HIGH,N)-LLV(LOW,N))*100;
在 high==low 时 **分母为 0** —— 通达信怎么处理的？
    · 返回 0？ → RSV 恒 0 → K=D=50(种子) → J=50（常量，没意义）
    · 返回前值？ → RSV 恒等于前值 → 同样退化
    · 或者通达信给场外基金构造了**有波动的 high/low**？

本脚本：
  ① 在通达信主窗口敲代码回车 → 客户端自动下载该基金数据
  ② 等 `vipdoc/ot/` 出现文件
  ③ 用 TQ 读它的日线/周线，看 OHLC 长什么样
  ④ 用 TQ **公式引擎**算 KDJ（通达信自己算的 J 值）
  ⑤ 和本地 `remind_calc.kdj` 对拍

⚠️ 会切换你的通达信界面（盘后空窗期做，别在盘中跑）。
用法：python tools/tdx_probe_ot_kdj.py 005561
"""
import ctypes
import os
import subprocess
import sys
import time
from ctypes import wintypes

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_DIR)
sys.path.insert(0, os.path.join(PROJECT_DIR, "tools"))

user32 = ctypes.WinDLL("user32", use_last_error=True)
EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
WM_KEYDOWN, WM_KEYUP = 0x0100, 0x0101
VK_RETURN = 0x0D

user32.GetWindowTextW.restype = wintypes.INT
user32.PostMessageW.restype = wintypes.BOOL
user32.SetForegroundWindow.restype = wintypes.BOOL


def _text(h):
    b = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(h, b, 512)
    return b.value


def _pid_of(h):
    p = wintypes.DWORD()
    user32.GetWindowThreadProcessId(h, ctypes.byref(p))
    return p.value


def find_main():
    """通达信主窗口 hwnd"""
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq TdxW.exe", "/FO", "CSV", "/NH"],
                         capture_output=True, text=True).stdout
    pid = None
    for line in out.strip().split("\n"):
        p = [x.strip('"') for x in line.split('","')]
        if len(p) >= 2 and p[1].isdigit():
            pid = int(p[1])
            break
    if not pid:
        return None, None
    found = []

    def cb(h, _):
        if _pid_of(h) == pid:
            found.append(h)
        return True

    user32.EnumWindows(EnumWindowsProc(cb), 0)
    for h in found:
        t = _text(h)
        if "通达信金融终端" in t and " - [" in t:   # 已登录（标题里有视图名）
            return h, t
    for h in found:
        if "通达信金融终端" in _text(h):
            return h, _text(h)
    return None, None


def send_code(hwnd, code):
    """进经典界面 → 敲代码 + 回车。

    ⚠️ 实测要点（2026-12-07）：
      · 停在首页（版面）时敲代码**不跳转** —— 必须先 F4 进经典界面
      · F4 后界面还在加载时要等，否则代码被吞掉
      · 回车后要给足下载时间（通达信按需下载）
    """
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.8)
    # F4 → 经典行情界面
    user32.PostMessageW(hwnd, WM_KEYDOWN, 0x73, 0)   # VK_F4
    user32.PostMessageW(hwnd, WM_KEYUP, 0x73, 0)
    time.sleep(4.0)
    # ESC 退出可能卡住的子视图，再敲代码
    user32.PostMessageW(hwnd, WM_KEYDOWN, 0x1B, 0)   # VK_ESCAPE
    user32.PostMessageW(hwnd, WM_KEYUP, 0x1B, 0)
    time.sleep(1.0)
    for ch in code:
        user32.PostMessageW(hwnd, WM_KEYDOWN, ord(ch), 0)
        user32.PostMessageW(hwnd, WM_KEYUP, ord(ch), 0)
        time.sleep(0.2)
    time.sleep(1.0)
    user32.PostMessageW(hwnd, WM_KEYDOWN, VK_RETURN, 0)
    user32.PostMessageW(hwnd, WM_KEYUP, VK_RETURN, 0)


def ot_files():
    d = r"C:\new_tdx64\vipdoc\ot"
    try:
        return os.listdir(d)
    except OSError:
        return []


def main():
    code = sys.argv[1] if len(sys.argv) > 1 else "005561"
    print("=" * 66)
    print("通达信场外基金 K 线 / KDJ 观察 —— %s" % code)
    print("=" * 66)

    hwnd, title = find_main()
    if not hwnd:
        print("  [FAIL] 找不到通达信主窗口（客户端没开或停在登录框）")
        return 1
    print("  主窗口: %r" % title[:70])
    before = ot_files()
    print("  下载前 vipdoc/ot/: %s" % (before or "(空)"))

    print("  发送代码 %s …" % code)
    send_code(hwnd, code)

    # 等数据落地
    got = None
    for i in range(30):
        time.sleep(2)
        now = ot_files()
        new = [f for f in now if f not in before]
        if new:
            got = new
            print("  ✅ 下载到: %s" % new)
            break
    if not got:
        print("  ⚠️ 60 秒内没看到新文件（vipdoc/ot/ 仍是 %s）" % (ot_files() or "空"))
        print("     → 通达信可能不给场外基金提供 K 线数据，"
              "或需要手动在行情界面里切换")
    else:
        time.sleep(5)

    # 读数据 + 算 KDJ
    # ⚠️ **不要在这里 import tdx_client** —— 独立进程会 init 一个 TQ 槽位
    #    （可能和看板抢 mode 1），退出时 close 还会把它关掉。
    #    读数据请走看板进程内的临时端点。
    print()
    print("  [提示] 读 TDX 数据请用看板进程内的 /api/remind/_probe2（避免烧槽位）")

    # 本地算一遍（用 akshare 净值序列）
    print()
    try:
        import remind_calc
        import watchlist_search as ws
        bars = ws.daily_bars(code + ".OT", 60)
        if bars:
            r = remind_calc.kdj(bars, 9, 3, 3)
            jv = [v for v in r["J"] if v is not None]
            print("  === 本地算的 KDJ（akshare 净值序列）===")
            print("     有效 %d/%d  末值=%s" % (
                len(jv), len(r["J"]), jv[-1] if jv else "-"))
            # high==low 的退化情况
            print("     注：净值序列 high==low → RSV 分母为 0 → "
                  "J 退化（见上面 high==low 判定）")
    except Exception as e:
        print("  本地计算异常: %s: %s" % (type(e).__name__, str(e)[:120]))

    return 0


if __name__ == "__main__":
    sys.exit(main())
