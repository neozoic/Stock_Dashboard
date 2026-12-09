#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
通达信盘后数据同步
====================

**为什么需要**（2026-12-08 实测）：
  通达信客户端的**本地日线**和**快照**都停在旧日期（12-07 收盘），
  12-08 收盘后一直没更新 —— 因为客户端停在「版面-知行合一」首页，
  **没人打开 K 线界面触发下载**。通达信的「盘后数据下载」是
  **经典界面的菜单项**（exe 里的字符串：`盘后数据下载` /
  `盘后数据下载中...` / `下载所有沪深京品种的日线数据`），
  没有配置开关、也没有命令行参数 —— 只能 GUI 自动化触发。

  后果：依赖 TDX 的数据全滞后 —— 知行趋势线（走 TQ 公式引擎读本地数据）、
  资金流排榜。本项目已经用**新浪/akshare 补齐**了 K 线和当日涨幅
  （`_patch_stock_tail` / `_sina_a_quotes`），但那些是外部源、
  依赖网络（实测 DNS 挂过 343 次），TDX 本地数据才是最稳的底座。

**安全约束**（这个脚本会动用户的通达信窗口）：
  1. 只在**北京时间 15:00 之后**执行（盘后）—— 盘中会打断看盘
  2. 只在**通达信停在首页/非 K 线界面**时执行（不在看你正在看的图）
  3. 失败/退出时**恢复原状**（关掉弹窗，不留半开的对话框）
  4. 全程有超时上限，不会挂死

用法：
    python tools/tdx_afterhours.py --status     # 只看状态，不动任何东西
    python tools/tdx_afterhours.py --probe      # 探测下载入口（探完就关）
    python tools/tdx_afterhours.py --run        # 真跑下载
"""
import argparse
import ctypes
import os
import subprocess
import sys
import time
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)

EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

WM_CLOSE = 0x0010
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_COMMAND = 0x0111
BM_CLICK = 0x00F5
IDCANCEL = 2
IDOK = 1
VK_CONTROL = 0x11
VK_MENU = 0x12
VK_F10 = 0x79
VK_F4 = 0x73
VK_ESCAPE = 0x1B
VK_RETURN = 0x0D
VK_DOWN = 0x28
VK_LEFT = 0x25
VK_RIGHT = 0x27

user32.GetClassNameW.restype = wintypes.INT
user32.GetWindowTextW.restype = wintypes.INT
user32.PostMessageW.restype = wintypes.BOOL
user32.SendMessageW.restype = wintypes.LPARAM
user32.IsWindowVisible.restype = wintypes.BOOL
user32.GetDlgCtrlID.restype = ctypes.c_int

TDX_MAIN_MARK = "通达信金融终端"
TDX_EXE = r"C:\new_tdx64\TdxW.exe"
TDX_HOME = r"C:\new_tdx64"


# ============================================================
# Win32 小工具
# ============================================================

def _text(hwnd):
    buf = ctypes.create_unicode_buffer(1024)
    user32.GetWindowTextW(hwnd, buf, 1024)
    return buf.value


def _cls(hwnd):
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def _pid_of(hwnd):
    p = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
    return p.value


def _top_windows(pid):
    found = []

    def cb(hwnd, _):
        if _pid_of(hwnd) == pid:
            found.append(hwnd)
        return True

    user32.EnumWindows(EnumWindowsProc(cb), 0)
    return found


def _children(hwnd):
    found = []

    def cb(child, _):
        found.append(child)
        return True

    user32.EnumChildWindows(hwnd, EnumWindowsProc(cb), 0)
    return found


def _descendants(hwnd, depth=4):
    out = []
    if depth <= 0:
        return out
    for c in _children(hwnd):
        out.append(c)
        out.extend(_descendants(c, depth - 1))
    return out


def find_tdx_pid():
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq TdxW.exe", "/FO", "CSV", "/NH"],
                         capture_output=True, text=True).stdout
    for line in out.strip().split("\n"):
        parts = [x.strip('"') for x in line.split('","')]
        if len(parts) >= 2 and parts[1].isdigit():
            return int(parts[1])
    return None


def key(hwnd, vk, ctrl=False, alt=False):
    if ctrl:
        user32.PostMessageW(hwnd, WM_KEYDOWN, VK_CONTROL, 0)
    if alt:
        user32.PostMessageW(hwnd, WM_KEYDOWN, VK_MENU, 0)
    user32.PostMessageW(hwnd, WM_KEYDOWN, vk, 0)
    user32.PostMessageW(hwnd, WM_KEYUP, vk, 0)
    if alt:
        user32.PostMessageW(hwnd, WM_KEYUP, VK_MENU, 0)
    if ctrl:
        user32.PostMessageW(hwnd, WM_KEYUP, VK_CONTROL, 0)


def bj_now():
    from datetime import datetime, timezone, timedelta
    return datetime.now(timezone(timedelta(hours=8)))


# ============================================================
# 状态
# ============================================================

def local_day_dates(limit=6):
    """本地 vipdoc 里最近几根日线的日期（按文件 mtime 排）—— 判断数据新不新"""
    import glob
    out = []
    for pat in ("sh/lday/*.day", "sz/lday/*.day"):
        for p in glob.glob(os.path.join(TDX_HOME, "vipdoc", pat)):
            try:
                out.append((os.path.getmtime(p), os.path.basename(p)))
            except OSError:
                pass
    out.sort(reverse=True)
    return out[:limit]


def data_status():
    """返回 (最新日线文件的 mtime, 文件名)"""
    files = local_day_dates(1)
    if not files:
        return None, None
    return files[0]


def describe(pid):
    print("=" * 66)
    print("通达信盘后数据同步")
    print("=" * 66)
    now = bj_now()
    print("  当前北京时间: %s" % now.strftime("%Y-%m-%d %H:%M:%S %A"))
    after_hours = now.hour >= 15
    print("  时段: %s" % ("盘后（可执行）" if after_hours else "非盘后（只读）"))

    if not pid:
        print("  通达信: **没在运行**")
        return
    print("  通达信 PID = %d" % pid)
    main_hwnd = None
    for h in _top_windows(pid):
        t = _text(h)
        if user32.IsWindowVisible(h) and TDX_MAIN_MARK in t:
            main_hwnd = h
            print("  主窗口: %r" % t[:80])
            break
    if not main_hwnd:
        print("  主窗口: **找不到**（可能停在登录框）")

    mt, name = data_status()
    if mt:
        import datetime
        print("  最新日线文件: %s  mtime=%s"
              % (name, datetime.datetime.fromtimestamp(mt).strftime("%Y-%m-%d %H:%M:%S")))
    else:
        print("  最新日线文件: 找不到")


def is_user_busy(pid):
    """用户是不是正在看盘（主窗口标题里有具体行情页而不是首页/版面）"""
    for h in _top_windows(pid):
        t = _text(h)
        if user32.IsWindowVisible(h) and TDX_MAIN_MARK in t:
            # 「[版面-知行合一]」= 首页；「[行情-xxx]」/「[K线-xxx]」= 在看盘
            for busy_mark in ("K线", "分时", "行情-", "分析"):
                if busy_mark in t:
                    return True, t
            return False, t
    return False, ""


def snapshot_windows(pid):
    return {h for h in _top_windows(pid)}


def find_dialog_with(pid, keyword, timeout=6.0, exclude=()):
    """在超时内找一个标题/子控件含 keyword 的新窗口"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        for h in _top_windows(pid):
            if h in exclude:
                continue
            if not user32.IsWindowVisible(h):
                continue
            blob = _text(h)
            for k in _descendants(h, 3):
                blob += " " + _text(k)
            if keyword in blob:
                return h
        time.sleep(0.4)
    return None


def close_window(h):
    if not h:
        return
    user32.PostMessageW(h, WM_COMMAND, IDCANCEL, 0)
    time.sleep(0.4)
    if user32.IsWindowVisible(h):
        user32.PostMessageW(h, WM_CLOSE, 0, 0)
        time.sleep(0.3)


def probe(pid, main_hwnd):
    """挨个试候选触发方式，看哪个能打开下载界面。探完立刻关掉。"""
    base = snapshot_windows(pid)
    candidates = [
        ("Ctrl+D", dict(vk=ord("D"), ctrl=True)),
        ("F10", dict(vk=VK_F10)),
        ("Alt+D", dict(vk=ord("D"), alt=True)),
    ]
    for label, kw in candidates:
        before = snapshot_windows(pid)
        print("  --- 试 %s ---" % label)
        key(main_hwnd, **kw)
        time.sleep(1.2)
        news = [h for h in _top_windows(pid)
                if h not in before and user32.IsWindowVisible(h)]
        hit = None
        for h in news:
            blob = _text(h)
            for k in _descendants(h, 3):
                blob += " " + _text(k)
            print("      弹窗 %r" % _text(h)[:50])
            if "下载" in blob:
                hit = h
        if hit:
            print("      ✅ 命中下载界面")
            dump_dialog(hit)
            close_window(hit)
            return label
        for h in news:
            close_window(h)
        print("      （没有下载界面）")
    return None


def dump_dialog(h):
    print("      --- 弹窗结构 ---")
    print("      标题: %r" % _text(h))
    print("      class: %r" % _cls(h))
    kids = [k for k in _descendants(h, 3) if user32.IsWindowVisible(k)]
    for k in kids[:30]:
        print("        hwnd=%-10s class=%-20s id=%-6s text=%r"
              % (k, _cls(k)[:20], user32.GetDlgCtrlID(k), _text(k)[:40]))


def main():
    ap = argparse.ArgumentParser(description="通达信盘后数据同步")
    ap.add_argument("--status", action="store_true", help="只看状态")
    ap.add_argument("--probe", action="store_true", help="探测下载入口（不下载）")
    ap.add_argument("--run", action="store_true", help="执行盘后下载")
    ap.add_argument("--force", action="store_true", help="忽略盘后限制")
    args = ap.parse_args()

    pid = find_tdx_pid()
    describe(pid)
    if not pid:
        return 0
    if args.status and not (args.probe or args.run):
        return 0

    now = bj_now()
    if now.hour < 15 and not args.force:
        print("\n  [SKIP] 非盘后时段，不碰通达信窗口（避免打断看盘）。")
        print("         确需执行请加 --force")
        return 0

    busy, title = is_user_busy(pid)
    if busy and not args.force:
        print("\n  [SKIP] 主窗口在行情页（%r）—— 你可能正在看盘，不打扰。" % title[:60])
        return 0
    print("  主窗口状态: %s" % ("在行情页（可能正在看盘）" if busy else "不在行情页，可以动"))

    main_hwnd = None
    for h in _top_windows(pid):
        t = _text(h)
        if user32.IsWindowVisible(h) and TDX_MAIN_MARK in t:
            main_hwnd = h
            break
    if not main_hwnd:
        print("\n  [FAIL] 找不到主窗口")
        return 1

    if args.probe:
        print("\n  探测下载入口（探完会关掉弹窗，不下载）…")
        r = probe(pid, main_hwnd)
        print("\n  结论: %s" % (("触发方式是 %s" % r) if r else "候选快捷键都不行"))
        if not r:
            print("  备选: ① 重启客户端 ② 菜单导航（F4 进经典界面 + 方向键）")
        return 0

    if args.run:
        print("\n  [TODO] 真正的下载流程要等 --probe 找到入口后填。")
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
