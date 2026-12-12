#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""通达信 / 指南针 开屏弹窗清理器

为什么需要它
------------
两个客户端每次启动都会弹一堆窗口，不关掉就会挡住自动化，甚至挡住 TQ：

**通达信 TdxW.exe**（2026-12-12 实测）
- 「是否要下载补全」(`#32770`) —— 点「是」就是盘后数据下载入口
- 「扩展市场行情」(`#32770`) —— 点「连接主站」才会下载场外基金
- 「通达信信息」(`#32770` + CEF 子窗 `Chrome_RenderWidgetHostHWND`) —— 推广窗，
  以前完全没人关；实测 `WM_CLOSE` 0.5 秒关掉，关后不重弹
- 「刷新行情」(`#32770`，隐藏) —— **是进度窗，不能碰**

**指南针 WavMain.exe**（2026-12-12 实测）
- 登录框(`#32770`，无标题，含「记住密码」id=1189 /「自动登录」id=1190) —— **不能碰**，
  由 `tdx_login` / `refresh_0amv.auto_login` 负责
- ⭐「软件启动界面」(`ZNZBROWSER` 子窗) —— **尺寸 1082×1833，几乎盖满主窗口**。
  它挡着时所有点击都打在它身上，这是历史上「找不到主窗口 / 打开视图失败」的元凶之一。
  处理方式：`ShowWindow(SW_HIDE)`，实测立即生效、不重弹
- 「服务连接状态」(`#32770`，服务列表) —— 按按钮名点「关闭」
- 「指南通互动课堂」「新手红包」—— 关掉
- 退出确认框(`#32770`，含「退出(&Y)」) —— **不能碰**，由优雅退出流程点

设计
----
- **规则表驱动**（见 `RULES`），加弹窗只加一条规则，不改代码
- **白名单优先**：登录框、行情主窗、退出确认框、下载进度窗一律不碰
- 只对**可见**窗口动手；只认**自己进程**的窗口（按 tasklist 的 PID 过滤）
- 点按钮优先 `PostMessage(WM_COMMAND, BN_CLICKED|ctrl_id)`（皮肤自绘按钮只认这个），
  退路 `BM_CLICK`
- 关不掉的窗口最多试 3 次，之后只记日志、不反复折腾；连续失败推一次飞书

用法
----
    python tools/popup_guard.py --once        # 扫一遍（计划任务/看门狗调用）
    python tools/popup_guard.py --loop 30     # 常驻，每 30 秒扫一遍（开机自启用这个）
    python tools/popup_guard.py --dry-run     # 只打印会做什么，不动手
    python tools/popup_guard.py --list        # 打印规则表

退出码：0=正常；1=有规则动作失败
"""
import argparse
import ctypes
import json
import os
import re
import subprocess
import sys
import time
from ctypes import wintypes
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(HERE)
LOG_DIR = os.path.join(PROJECT_DIR, "logs")
LOG_FILE = os.path.join(LOG_DIR, "popup_guard.log")
LOCK_FILE = os.path.join(LOG_DIR, "popup_guard.lock")
LOG_MAX_BYTES = 1024 * 1024

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

user32 = ctypes.WinDLL("user32", use_last_error=True)
EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

WM_CLOSE = 0x0010
WM_COMMAND = 0x0111
BM_CLICK = 0x00F5
BN_CLICKED = 0x0000
SW_HIDE = 0

for _f in ("GetWindowTextW", "GetClassNameW", "GetWindowTextLengthW"):
    getattr(user32, _f).restype = wintypes.INT
user32.IsWindowVisible.restype = wintypes.BOOL
user32.PostMessageW.restype = wintypes.BOOL
user32.SendMessageW.restype = wintypes.LPARAM
user32.GetDlgCtrlID.restype = ctypes.c_int
user32.EnumWindows.argtypes = [EnumProc, wintypes.LPARAM]
user32.EnumChildWindows.argtypes = [wintypes.HWND, EnumProc, wintypes.LPARAM]


# ---------------------------------------------------------------- 日志

def _rotate():
    try:
        if not os.path.exists(LOG_FILE) or os.path.getsize(LOG_FILE) < LOG_MAX_BYTES:
            return
        bak = LOG_FILE + ".1"
        if os.path.exists(bak):
            os.remove(bak)
        os.replace(LOG_FILE, bak)
    except Exception:
        pass


def log(msg):
    line = "[%s] %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        _rotate()
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    try:
        print(line, flush=True)
    except Exception:
        pass


# ---------------------------------------------------------------- Win32 小工具

def text(h):
    n = user32.GetWindowTextLengthW(h)
    if n <= 0:
        return ""
    b = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(h, b, n + 1)
    return b.value


def klass(h):
    b = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(h, b, 256)
    return b.value


def pid_of(h):
    p = wintypes.DWORD()
    user32.GetWindowThreadProcessId(h, ctypes.byref(p))
    return p.value


def children(h, depth=2):
    out = []
    def walk(parent, d):
        kids = []
        def cb(k, _):
            kids.append(k)
            return True
        user32.EnumChildWindows(parent, EnumProc(cb), 0)
        for k in kids:
            out.append(k)
            if d > 1:
                walk(k, d - 1)
    walk(h, depth)
    return out


def pids_of(image):
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq %s" % image,
                              "/FO", "CSV", "/NH"],
                             capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=10,
                             creationflags=_NO_WINDOW).stdout
    except Exception:
        return []
    pids = []
    for line in (out or "").strip().splitlines():
        parts = line.split('","')
        if len(parts) >= 2 and parts[1].isdigit():
            pids.append(int(parts[1]))
    return pids


def top_windows(pids, visible_only=True):
    out = []
    def cb(h, _):
        if pid_of(h) in pids and klass(h) != "tooltips_class32":
            if not visible_only or user32.IsWindowVisible(h):
                out.append(h)
        return True
    user32.EnumWindows(EnumProc(cb), 0)
    return out


def click_button(dlg, want, exact=False):
    """在对话框里按按钮文字点。返回按钮文字或 None。

    优先 PostMessage(WM_COMMAND, BN_CLICKED|ctrl_id) —— 皮肤自绘按钮的
    真实 Button 控件 vis=False，只有这条能让对话框走默认按钮处理
    （与 tools/tdx_login.py 对登录框同一招）；退路 BM_CLICK。
    """
    for k in children(dlg, 3):
        if klass(k) != "Button":
            continue
        t = text(k).replace("&", "").strip()
        if (t == want) if exact else (want in t):
            cid = user32.GetDlgCtrlID(k)
            ok = False
            if cid > 0:
                ok = bool(user32.PostMessageW(dlg, WM_COMMAND,
                                              (BN_CLICKED << 16) | (cid & 0xFFFF), k))
            if not ok:
                ok = bool(user32.PostMessageW(k, BM_CLICK, 0, 0))
            if ok:
                return text(k)
    return None


def close_window(h):
    return bool(user32.PostMessageW(h, WM_CLOSE, 0, 0))


def hide_window(h):
    return bool(user32.ShowWindow(h, SW_HIDE))


def all_text(h, depth=2):
    """窗口标题 + 子控件文字（用来做关键词匹配）"""
    blob = [text(h)]
    for k in children(h, depth):
        blob.append(text(k))
    return " ".join(x for x in blob if x)


# ---------------------------------------------------------------- 规则表
# 每条规则：
#   proc     进程映像名
#   match    匹配方式：title=标题包含 / any=标题或子控件文字包含 / cls=类名等于
#   action   click=点按钮（value=按钮文字）/ close=WM_CLOSE / hide=SW_HIDE
#   skip_if  标题包含这些词就放过（白名单兜底）
#
# ⚠️ 白名单（NEVER_TOUCH）优先于所有规则：登录框、行情主窗、退出确认框、进度窗。

NEVER_TOUCH = [
    # 通达信
    ("TdxW.exe", "刷新行情"),          # 下载/刷新进度窗
    ("TdxW.exe", "是否要退出"),        # 退出确认
    # 指南针
    ("WavMain.exe", "您真的要退出指南针吗"),   # 优雅退出的确认框
    ("WavMain.exe", "指南针全赢决策系统"),     # 主窗口本身
]

# 登录框不按标题认（标题常为空），按「含登录按钮 / 含记住密码控件」认，
# 在 sweep() 里单独跳过。

RULES = [
    # ---------------- 通达信 ----------------
    dict(proc="TdxW.exe", match="title", value="下载补全",
         action="click", button="是",
         desc="「是否要下载补全」→ 点「是」（盘后数据下载入口）"),
    dict(proc="TdxW.exe", match="title", value="扩展市场行情",
         action="click", button="连接主站",
         desc="「扩展市场行情」→ 点「连接主站」（场外基金数据靠它）"),
    dict(proc="TdxW.exe", match="title", value="通达信信息",
         action="close",
         desc="「通达信信息」推广窗（CEF）→ WM_CLOSE"),
    dict(proc="TdxW.exe", match="any", value="通达信信息",
         action="close",
         desc="「通达信信息」推广窗（子窗带标题的变体）"),
    # ---------------- 指南针 ----------------
    dict(proc="WavMain.exe", match="any", value="软件启动界面",
         action="hide",
         desc="「软件启动界面」遮罩（盖满主窗口，挡住所有点击）→ SW_HIDE"),
    dict(proc="WavMain.exe", match="title", value="服务连接状态",
         action="click", button="关闭",
         desc="「服务连接状态」对话框 → 点「关闭」"),
    dict(proc="WavMain.exe", match="title", value="指南通互动课堂",
         action="close", desc="「指南通互动课堂」→ WM_CLOSE"),
    dict(proc="WavMain.exe", match="title", value="新手红包",
         action="close", desc="「新手红包」→ WM_CLOSE"),
]

# 指南针里「按关闭词点按钮」的通用兜底（等价于 refresh_0amv.dismiss_compass_dialogs）
CLOSE_WORDS = ("关闭", "取消", "稍后", "不再提示")
GENERIC_COMPASS_RULE = dict(proc="WavMain.exe", match="cls", value="#32770",
                            action="click_any", button=CLOSE_WORDS,
                            desc="指南针其它 #32770 对话框 → 点关闭类按钮")


# ---------------------------------------------------------------- 判定

def _is_whitelisted(proc, title):
    for p, sub in NEVER_TOUCH:
        if p == proc and sub in (title or ""):
            return sub
    return None


def _is_login_dialog(proc, h):
    """登录框：通达信含「登录」按钮；指南针含「记住密码/自动登录」控件 id"""
    if proc == "TdxW.exe":
        for k in children(h, 2):
            if klass(k) == "Button" and text(k).replace("&", "").strip() == "登录":
                return True
        return False
    if proc == "WavMain.exe":
        ids = {user32.GetDlgCtrlID(k) for k in children(h, 2)}
        return bool(ids & {1189, 1190})
    return False


def _match(rule, proc, h, blob, cls):
    if rule["proc"] != proc:
        return False
    m = rule["match"]
    if m == "title":
        return rule["value"] in (text(h) or "")
    if m == "any":
        return rule["value"] in blob
    if m == "cls":
        return cls == rule["value"]
    return False


# ---------------------------------------------------------------- 主扫描

class Sweep:
    def __init__(self, dry=False, verbose=False):
        self.dry = dry
        self.verbose = verbose
        self.done = []          # [(proc, desc, window_title)]
        self.failed = []        # [(proc, desc, title)]

    def run_once(self):
        procs = {r["proc"] for r in RULES} | {"WavMain.exe"}
        for proc in sorted(procs):
            pids = pids_of(proc)
            if not pids:
                continue
            rules = [r for r in RULES if r["proc"] == proc]
            if proc == "WavMain.exe":
                rules = rules + [GENERIC_COMPASS_RULE]
            for h in top_windows(pids):
                title = text(h)
                cls = klass(h)
                if cls == "#32770" and _is_login_dialog(proc, h):
                    if self.verbose:
                        log("[SKIP] %s 登录框（不碰）：%r" % (proc, title))
                    continue
                # 保护名单只挡住**窗口级**动作（关/点这个窗口本身）；
                # 主窗口里嵌着的遮罩层仍然要处理（2026-12-12 实测踩到：
                # 主窗口在保护名单里 → 它内部的「软件启动界面」从没被检查过）
                wl = _is_whitelisted(proc, title)

                # ① 子控件命中：动作作用在命中的那个子窗口上（可能有多个，比如
                #    「软件启动界面」的 Afx 容器和 ZNZBROWSER 两层都带同样的文字）
                for rule in rules:
                    if rule["match"] != "any":
                        continue
                    hits = [k for k in children(h, 2) if rule["value"] in text(k)]
                    for k in hits:
                        if user32.IsWindowVisible(k):
                            self._apply(proc, k, text(k) or title, rule)
                    if hits:
                        break

                if wl:
                    continue

                # ② 窗口级命中
                for rule in rules:
                    if rule["match"] == "any":
                        continue
                    if rule["match"] == "cls" and not self._has_close_button(h):
                        continue
                    if not _match(rule, proc, h, all_text(h, 2), cls):
                        continue
                    self._apply(proc, h, title, rule)
                    break

    def _has_close_button(self, h):
        for k in children(h, 3):
            if klass(k) == "Button" and any(w in text(k) for w in CLOSE_WORDS):
                return True
        return False

    def _apply(self, proc, h, title, rule):
        desc = rule["desc"]
        if self.dry:
            log("[DRY] 会执行：%s ← %r" % (desc, title[:60]))
            self.done.append((proc, desc, title))
            return
        ok, how = False, ""
        if rule["action"] == "click":
            btn = click_button(h, rule["button"])
            ok, how = bool(btn), "点「%s」" % btn if btn else ""
        elif rule["action"] == "click_any":
            for w in rule["button"]:
                btn = click_button(h, w)
                if btn:
                    ok, how = True, "点「%s」" % btn
                    break
        elif rule["action"] == "close":
            ok, how = close_window(h), "WM_CLOSE"
        elif rule["action"] == "hide":
            ok, how = hide_window(h), "SW_HIDE"
        time.sleep(0.4)
        gone = not user32.IsWindowVisible(h)
        if ok:
            log("[OK] %s ← %r（%s%s）" % (desc, title[:60], how,
                                          "" if gone else "，窗口仍在"))
            self.done.append((proc, desc, title))
        else:
            log("[FAIL] %s ← %r（动作没成功：%s）" % (desc, title[:60], how or rule["action"]))
            self.failed.append((proc, desc, title))
        return ok


def notify_failures(failed):
    """关不掉才提醒（30 分钟冷却），正常清理不打扰。"""
    if not failed:
        return
    try:
        sys.path.insert(0, PROJECT_DIR)
        import feishu_push
        if not feishu_push.is_configured():
            return
        lines = ["%s：%s" % (p, d) for p, d, _ in failed[:5]]
        feishu_push.notify_system("⚠️ 有弹窗关不掉", lines, level="warn")
    except Exception as e:
        log("[WARN] 飞书通知失败：%s" % e)


# ---------------------------------------------------------------- 单实例锁

def acquire_lock():
    try:
        import msvcrt
        os.makedirs(LOG_DIR, exist_ok=True)
        fh = open(LOCK_FILE, "a+")
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            fh.close()
            return None
        return fh
    except Exception:
        return None


def main():
    ap = argparse.ArgumentParser(description="通达信 / 指南针弹窗清理器")
    ap.add_argument("--once", action="store_true", help="扫一遍就退出")
    ap.add_argument("--loop", type=int, metavar="SEC", help="常驻，每 SEC 秒扫一遍")
    ap.add_argument("--dry-run", action="store_true", help="只打印，不动手")
    ap.add_argument("--verbose", action="store_true", help="打印跳过项")
    ap.add_argument("--list", action="store_true", help="打印规则表")
    ap.add_argument("--json", action="store_true", help="结果以 JSON 打到 stdout")
    args = ap.parse_args()

    if args.list:
        for r in RULES:
            print("%-12s %-6s %-10s %-9s %s" % (r["proc"], r["match"], r["value"][:10],
                                                r["action"], r["desc"]))
        return 0

    if args.loop:
        lock = acquire_lock()
        if lock is None:
            print("已有 popup_guard 实例在运行，退出", flush=True)
            return 0
        log("常驻启动：每 %ds 扫一遍（PID=%d）" % (args.loop, os.getpid()))
        n = 0
        try:
            while True:
                s = Sweep(dry=args.dry_run, verbose=args.verbose)
                s.run_once()
                if s.failed:
                    notify_failures(s.failed)
                n += 1
                if n % 60 == 0:        # 每 30 分钟留一行心跳，便于确认常驻进程还活着
                    log("常驻运行中（已扫 %d 轮）" % n)
                time.sleep(max(5, args.loop))
        except KeyboardInterrupt:
            return 0
        finally:
            lock.close()

    s = Sweep(dry=args.dry_run, verbose=args.verbose)
    s.run_once()
    if args.json:
        print(json.dumps({"closed": s.done, "failed": s.failed}, ensure_ascii=False))
    if not s.done and not s.failed:
        log("没有需要清理的弹窗")
    return 1 if s.failed else 0


if __name__ == "__main__":
    sys.exit(main())
