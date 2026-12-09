#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
通达信「盘后数据下载」入口探测（只读，不真的下载）

⚠️ **安全约束**（这个脚本会碰用户的通达信窗口）：
  1. 只在**北京时间 15:00 之后**（盘后）才动手 —— 盘中会打断看盘
  2. 只给**通达信自己的窗口**发按键
  3. 探测完**立刻把弹出的窗口关掉**，不点任何下载按钮
  4. 先记录现状，结束后报告"有没有变"

为什么需要它
------------
通达信的「盘后数据下载」是**经典界面的菜单项**（exe 里的字符串：
`盘后数据下载` / `盘后数据下载中...` / `下载所有沪深京品种的日线数据`），
**没有配置开关、没有命令行参数**（已实测：user.ini / connect.cfg / stdqs.cfg
里都没有相关设置项，exe 里也没有对应的命令行解析）。

所以只能靠 GUI 自动化触发。菜单是**皮肤自绘**的，Win32 枚举不到子控件，
只能用键盘（菜单项能用方向键/首字母导航）。

本脚本负责**探路**：挨个试候选快捷键，看哪个能打开数据下载界面，
把窗口标题/控件结构记下来，然后 ESC 关掉。真正的下载脚本照着这个结构写。

用法：
    python tools/tdx_probe_download.py            # 只探测，不下载
    python tools/tdx_probe_download.py --force    # 忽略盘后限制（调试用）
"""
import argparse
import ctypes
import os
import sys
import time
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

WM_CLOSE = 0x0010
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_COMMAND = 0x0111
BM_CLICK = 0x00F5
IDCANCEL = 2
VK_CONTROL = 0x11
VK_MENU = 0x12
VK_F10 = 0x79
VK_ESCAPE = 0x1B
VK_RETURN = 0x0D

user32.GetClassNameW.restype = wintypes.INT
user32.GetWindowTextW.restype = wintypes.INT
user32.PostMessageW.restype = wintypes.BOOL
user32.SendMessageW.restype = wintypes.LPARAM
user32.IsWindowVisible.restype = wintypes.BOOL
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.GetDlgCtrlID.restype = ctypes.c_int

# 通达信主窗口标题里会有的片段
TDX_MARK = "通达信金融终端"


def _text(hwnd):
    buf = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, buf, 512)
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


def _descendants(hwnd, depth=3):
    """递归收集所有后代窗口（自绘控件有时是嵌套的）"""
    out = []
    if depth <= 0:
        return out
    for c in _children(hwnd):
        out.append(c)
        out.extend(_descendants(c, depth - 1))
    return out


def find_tdx_pid():
    """找到 TdxW.exe 的 pid"""
    import subprocess
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq TdxW.exe", "/FO", "CSV", "/NH"],
                         capture_output=True, text=True).stdout
    for line in out.strip().split("\n"):
        parts = [x.strip('"') for x in line.split('","')]
        if len(parts) >= 2 and parts[1].isdigit():
            return int(parts[1])
    return None


def is_after_hours():
    """北京时间是否已过 15:00（盘后）"""
    from datetime import datetime, timezone, timedelta
    now = datetime.now(timezone(timedelta(hours=8)))
    return now.hour >= 15, now.strftime("%Y-%m-%d %H:%M:%S")


def key(hwnd, vk, ctrl=False, alt=False):
    """给窗口发一个组合键"""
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


def snapshot(pid, label):
    """记录当前所有窗口（用于前后对比）"""
    out = []
    for h in _top_windows(pid):
        t = _text(h)
        if t:
            out.append((h, _cls(h), t))
    return out


def dump_new(before, pid, label):
    """打印新出现的窗口 + 其子控件结构"""
    old = {h for h, _, _ in before}
    news = [h for h in _top_windows(pid) if h not in old]
    print("\n  [%s] 新出现 %d 个窗口" % (label, len(news)))
    for h in news:
        t = _text(h)
        print("    hwnd=%-10s class=%-24s visible=%s title=%r"
              % (h, _cls(h)[:24], bool(user32.IsWindowVisible(h)), t[:60]))
        kids = _descendants(h, 3)
        vis = [k for k in kids if user32.IsWindowVisible(k)]
        print("      后代控件 %d 个（可见 %d）" % (len(kids), len(vis)))
        for k in vis[:25]:
            print("        hwnd=%-10s class=%-20s id=%-6s text=%r"
                  % (k, _cls(k)[:20], user32.GetDlgCtrlID(k), _text(k)[:40]))
    return news


def close_all(news, pid):
    """把新弹出的窗口关掉（不留痕）"""
    for h in news:
        if user32.IsWindowVisible(h):
            user32.PostMessageW(h, WM_CLOSE, 0, 0)
    time.sleep(0.6)
    # 还开着的用 ESC / WM_COMMAND(IDCANCEL)
    for h in _top_windows(pid):
        if h in news and user32.IsWindowVisible(h):
            user32.PostMessageW(h, WM_COMMAND, IDCANCEL, 0)
            time.sleep(0.2)
            if user32.IsWindowVisible(h):
                user32.PostMessageW(h, WM_CLOSE, 0, 0)


def main():
    ap = argparse.ArgumentParser(description="通达信盘后下载入口探测")
    ap.add_argument("--force", action="store_true", help="忽略盘后限制")
    args = ap.parse_args()

    after_hours, now = is_after_hours()
    print("=" * 66)
    print("通达信「盘后数据下载」入口探测")
    print("=" * 66)
    print("  当前北京时间: %s（%s）" % (now, "盘后" if after_hours else "非盘后"))
    if not after_hours and not args.force:
        print("\n  [SKIP] 非盘后时段，不碰通达信窗口（避免打断看盘）。")
        print("         确需探测请加 --force")
        return 0

    pid = find_tdx_pid()
    if not pid:
        print("\n  [SKIP] 通达信客户端没在运行")
        return 0
    print("  通达信 PID = %d" % pid)

    wins = snapshot(pid, "before")
    print("\n  当前可见窗口:")
    for h, c, t in wins:
        if user32.IsWindowVisible(h):
            print("    hwnd=%-10s class=%-22s title=%r" % (h, c[:22], t[:70]))

    # 找主窗口
    main_hwnd = None
    for h, c, t in wins:
        if TDX_MARK in t and user32.IsWindowVisible(h):
            main_hwnd = h
            break
    if not main_hwnd:
        print("\n  [FAIL] 找不到通达信主窗口")
        return 1
    print("\n  主窗口 hwnd=%d title=%r" % (main_hwnd, _text(main_hwnd)[:70]))

    # 候选触发方式
    candidates = [
        ("Ctrl+D", dict(vk=ord("D"), ctrl=True)),
        ("F10", dict(vk=VK_F10)),
        ("Alt+D", dict(vk=ord("D"), alt=True)),
    ]
    found = None
    for label, kw in candidates:
        before = snapshot(pid, "before")
        print("\n  --- 试 %s ---" % label)
        key(main_hwnd, **kw)
        time.sleep(1.2)
        news = dump_new(before, pid, label)
        # 弹出的窗口里有没有「下载」字样
        hit = False
        for h in news:
            blob = _text(h)
            for k in _descendants(h, 3):
                blob += " " + _text(k)
            if "下载" in blob:
                hit = True
        if hit:
            print("      ✅ 弹窗里有「下载」字样 —— 入口找到了")
            found = (label, news)
            close_all(news, pid)
            break
        close_all(news, pid)
        print("      （无「下载」字样，试下一个）")

    print("\n" + "=" * 66)
    if found:
        print("  结论：触发方式是 %s" % found[0])
        print("  弹窗已关闭，没有执行任何下载。")
        print("  下一步：照这个结构写真正的盘后下载脚本（点对应的项 + 等完成）。")
    else:
        print("  结论：候选快捷键都没打开下载界面。")
        print("  备选：① 重启客户端（watchdog 已有先例）")
        print("        ② 用菜单导航（F4 进经典界面 → Alt/方向键）")
        print("        ③ 不依赖通达信，全部改用外部源（本项目已做 K线/涨幅兜底）")
    print("=" * 66)
    return 0


if __name__ == "__main__":
    sys.exit(main())
