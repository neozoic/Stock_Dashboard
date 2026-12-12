#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
通达信客户端自动登录（Win32）。

通达信每次启动都会弹登录对话框，停在登录界面时 TQ 量化接口不可用
（表现为 "初始化错误：请确认是否打开通达信客户端"）。

对话框上的按钮是皮肤自绘的：真实的 Button 控件 vis=False，直接 BM_CLICK
不触发。用 WM_COMMAND(BN_CLICKED | ctrl_id) 让对话框走默认按钮处理才有效
（ctrl_id=1 即 IDOK，对应"登录"）。

已验证：PostMessage(dlg, WM_COMMAND, IDOK, hBtn) -> 窗口标题从
        "通达信金融终端 V7.72" 变为 "通达信金融终端 V7.72 - [行情-知识库]"
"""
import ctypes
import time
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)

EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

WM_COMMAND = 0x0111
BM_CLICK = 0x00F5
BN_CLICKED = 0x0000
IDOK = 1
IDCANCEL = 2

# 登录对话框上的默认按钮文字（"登录"）
BTN_LOGIN = "登录"
# 主窗口标题里出现这个片段，说明已经进到行情界面（而不是停在登录框）
LOGGED_IN_MARK = " - ["

user32.GetClassNameW.restype = wintypes.INT
user32.GetWindowTextW.restype = wintypes.INT
user32.GetDlgCtrlID.restype = ctypes.c_int
user32.PostMessageW.restype = wintypes.BOOL
user32.IsWindowVisible.restype = wintypes.BOOL


def _window_text(hwnd):
    buf = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, buf, 512)
    return buf.value


def _class_name(hwnd):
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def _pid_of(hwnd):
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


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


def main_window_title(pid):
    """通达信主窗口标题（取最长/最可见的那个）"""
    best = ""
    for hwnd in _top_windows(pid):
        if not user32.IsWindowVisible(hwnd):
            continue
        title = _window_text(hwnd)
        if len(title) > len(best):
            best = title
    return best


def is_logged_in(pid):
    """已经进到行情界面（不是停在登录框）"""
    return LOGGED_IN_MARK in main_window_title(pid)


def find_login_button(pid):
    """在通达信的对话框里找"登录"按钮 -> (dlg_hwnd, btn_hwnd, ctrl_id)"""
    for hwnd in _top_windows(pid):
        if _class_name(hwnd) != "#32770":
            continue
        for child in _children(hwnd):
            if _class_name(child) != "Button":
                continue
            if _window_text(child) == BTN_LOGIN:
                return hwnd, child, user32.GetDlgCtrlID(child)
    return None


def click_login(pid):
    """触发登录对话框的默认按钮。

    Returns:
        "clicked"  - 已触发
        "no_dialog"- 没找到登录对话框
        "failed"   - 找到但消息投递失败
    """
    found = find_login_button(pid)
    if not found:
        return "no_dialog"
    dlg, btn, ctrl_id = found
    if ctrl_id <= 0:
        ctrl_id = IDOK
    wparam = (BN_CLICKED << 16) | (ctrl_id & 0xFFFF)
    ok = user32.PostMessageW(dlg, WM_COMMAND, wparam, btn)
    if not ok:
        # 退路：直接 BM_CLICK
        ok = user32.PostMessageW(btn, BM_CLICK, 0, 0)
    return "clicked" if ok else "failed"


def ensure_login(pid, wait_seconds=60):
    """确保通达信登录到位（点一次、等一次）。

    ⚠️ 2026-12-12 起看门狗改用 `login_until_ready`：冷启动时通达信从点登录到
    进行情界面要 1~8 分钟，这个"点一次等 45 秒就判超时"的版本会误报。
    保留它只是因为 `__main__` 的手工排查还在用。

    Returns:
        "already" - 本来就已登录
        "clicked" - 已点登录，等待中
        "timeout" - 点击后等待超时仍未进入行情界面
        "no_dialog"- 没有登录对话框（可能正在加载）
    """
    if is_logged_in(pid):
        return "already"
    result = click_login(pid)
    if result != "clicked":
        return result
    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        time.sleep(3)
        if is_logged_in(pid):
            return "clicked"
    return "timeout"


def _visible_dialogs(pid):
    """该进程所有可见的 #32770 对话框 -> [(标题, [静态文本...], 是否含"登录"按钮)]"""
    out = []
    for hwnd in _top_windows(pid):
        if _class_name(hwnd) != "#32770" or not user32.IsWindowVisible(hwnd):
            continue
        texts = []
        has_login = False
        for child in _children(hwnd):
            cls = _class_name(child)
            if cls == "Static":
                t = _window_text(child).strip()
                if t:
                    texts.append(t)
            elif cls == "Button" and _window_text(child) == BTN_LOGIN:
                has_login = True
        out.append((_window_text(hwnd).strip(), texts, has_login))
    return out


def popup_texts(pid):
    """登录框之外的可见对话框文字（"请输入用户名和密码!" 这类提示）"""
    res = []
    for title, texts, has_login in _visible_dialogs(pid):
        if has_login:
            continue
        body = " / ".join(texts)[:120]
        if body or title:
            res.append("%s：%s" % (title or "(无标题)", body))
    return res


def login_until_ready(pid, max_wait=480, interval=15, reclick=45):
    """循环点登录直到进入行情界面。

    冷启动（机器刚重启）时通达信从点登录到进行情界面要 1~8 分钟
    （2026-12-09 / 12-12 实测），所以不能"点一次等 45 秒就判超时"。
    登录框还在就每隔 reclick 秒再点一次；点完之后如果弹出了登录框之外的
    对话框（要密码 / 验证码 / 公告），连续两次都在就判定"需要人工"，不再干等。

    Returns:
        (state, detail)
        state:  "already"    本来就已登录
                "logged_in"  点了若干次后进入行情界面
                "need_human" 弹出了需要人工处理的对话框
                "timeout"    到点仍未进入行情界面
        detail: 需要人工 / 超时时的现场描述（弹窗文字）；成功时为空串
    """
    deadline = time.time() + max_wait
    clicks = 0
    last_click = 0.0
    popup_seen = 0
    while time.time() < deadline:
        if is_logged_in(pid):
            return ("already" if clicks == 0 else "logged_in"), ""
        if find_login_button(pid) and time.time() - last_click >= reclick:
            click_login(pid)
            clicks += 1
            last_click = time.time()
        popups = popup_texts(pid) if clicks else []
        popup_seen = popup_seen + 1 if popups else 0
        if popup_seen >= 2:
            return "need_human", "；".join(popups)
        time.sleep(interval)
    if is_logged_in(pid):
        return "logged_in", ""
    return "timeout", "；".join(popup_texts(pid)) or "无可见对话框"


if __name__ == "__main__":
    import subprocess
    import sys

    out = subprocess.run(
        ["tasklist", "/FI", "IMAGENAME eq TdxW.exe", "/NH"],
        capture_output=True, text=True,
        # 不弹控制台窗口（tasklist 是控制台程序，见 _NO_WINDOW 注释）
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout
    pids = [int(x) for x in "".join(c if c.isdigit() else " " for c in out).split()]
    if not pids:
        print("NO_TDX_PROCESS")
        sys.exit(1)
    pid = pids[0]
    print("pid =", pid, "| title =", main_window_title(pid))
    print("ensure_login ->", ensure_login(pid))
    print("title =", main_window_title(pid))
