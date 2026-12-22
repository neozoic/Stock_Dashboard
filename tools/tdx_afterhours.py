#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
通达信盘后数据同步
====================

**为什么需要**（2026-12-08/09 实测）：
  通达信客户端的**本地日线**停在旧日期（12-09 实测：末根 **20261208**，
  也就是差今天一根），而看板当天能显示 12-09 —— 那是 `_patch_stock_tail`
  用**新浪**补的尾。新浪/akshare 是外部源、依赖网络（实测 DNS 挂过 343 次），
  TDX 本地数据才是最稳的底座。

**下载入口（2026-12-09 查实）**：
  V7.72 里**没有**可见的「盘后数据下载」菜单项 —— 数据页侧栏（翻到
  「宏观分析」为止）、功能菜单、选项菜单都找过了。唯一的入口是
  **客户端启动时**弹的「是否要下载补全」对话框，点「是(&Y)」=
  "下载所有沪深京品种的日线数据"（exe 字符串：`盘后数据下载` /
  `盘后数据下载中...` / `下载所有沪深京品种的日线数据`）。
  ⇒ 要触发就得**让客户端重新起一次**（`--restart-client`）。

**安全约束**（这个脚本会动用户的通达信窗口）：
  1. 只在**北京时间 15:00 之后**执行（盘后）—— 盘中会打断看盘
  2. 只在**通达信停在首页/非 K 线界面**时执行（不在看你正在看的图）
  3. 失败/退出时**恢复原状**（关掉弹窗，不留半开的对话框）
  4. 全程有超时上限，不会挂死
  5. `--restart-client` 会断掉看板的 TQ 连接 —— 看门狗会自己把看板拉回来
     （而且客户端没起来时看门狗走「通达信未登录」分支，**不会**误报
     "看板连不上通达信"）

用法：
    python tools/tdx_afterhours.py --status     # 只看状态，不动任何东西
    python tools/tdx_afterhours.py --probe      # 探测下载入口（探完就关）
    python tools/tdx_afterhours.py --run        # 真跑下载
    python tools/tdx_afterhours.py --run --restart-client
                                              # 客户端没弹提示时重启它

**运行日志（2026-12-13 加）**：
  `--run` 的全部输出追加到 `logs/tdx_afterhours.log`（超过 2MB 轮转一份 .1）。
  计划任务用 `pythonw.exe` 跑，stdout 会被丢弃 —— 不落盘的话失败原因无从查起。

**失败重试与通知（2026-12-13 加）**：
  首次失败后等 `--retry-wait` 分钟（默认 30）自动重试一次；两次都失败才推
  一条 error 级飞书。成功不推送（沿用项目「只推 error」的约定）。
  `--retry-wait 0` 关掉重试，`--no-notify` 关掉失败通知。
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
BN_CLICKED = 0x0000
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
# 运行日志（计划任务用 pythonw 跑，stdout 会丢 → 必须落盘）
# ============================================================

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG_DIR = os.path.join(PROJECT_DIR, "logs")
LOG_FILE = os.path.join(LOG_DIR, "tdx_afterhours.log")
LOG_MAX_BYTES = 2 * 1024 * 1024
DEFAULT_RETRY_WAIT_MIN = 30


class _Tee:
    """把 print 同时写到控制台（如果有）和日志文件。

    pythonw.exe 下 `sys.stdout` 是 None，`print()` 会静默丢弃 —— 计划任务
    正是这么跑的，所以日志必须有文件这一路。
    """

    def __init__(self, *streams):
        self._streams = [s for s in streams if s is not None]

    def write(self, text):
        for s in self._streams:
            try:
                s.write(text)
                s.flush()
            except Exception:
                pass
        return len(text)

    def flush(self):
        for s in self._streams:
            try:
                s.flush()
            except Exception:
                pass


def setup_run_log():
    """--run 时把 stdout/stderr 同时写到 logs/tdx_afterhours.log。"""
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > LOG_MAX_BYTES:
            try:
                os.replace(LOG_FILE, LOG_FILE + ".1")
            except OSError:
                pass
        fh = open(LOG_FILE, "a", encoding="utf-8")
    except Exception:
        return None
    sys.stdout = _Tee(sys.stdout, fh)
    sys.stderr = _Tee(sys.stderr, fh)
    return fh


def notify_failure(reason):
    """最终失败时推一条 error 级飞书。绝不抛异常。"""
    try:
        if PROJECT_DIR not in sys.path:
            sys.path.insert(0, PROJECT_DIR)
        import env_loader
        env_loader.load_env()
        import feishu_push
        if not feishu_push.is_configured():
            print("  [WARN] 飞书未配置，跳过失败通知")
            return False
        best, _, _ = data_freshness(sample=200)
        lines = [
            "目标 %s，本地末根 %s" % (fmt_date(int(target_date())), fmt_date(best)),
            (reason or "原因未知")[:200],
        ]
        ok = feishu_push.notify_system("⚠️ 通达信日线同步失败", lines, level="error")
        feishu_push.shutdown(15)
        print("  [%s] 失败通知%s" % ("OK" if ok else "WARN",
                                   "已发送" if ok else "未发出"))
        return ok
    except Exception as e:
        print("  [WARN] 失败通知异常: %s: %s" % (type(e).__name__, e))
        return False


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


# ============================================================
# 数据新鲜度（2026-12-09 查实的 .day 格式）
# ============================================================
#
# 通达信个股日线 `vipdoc/<market>/lday/<code>.day`：
#   **每根 32 字节**，字段：
#     [0] u32  日期 **YYYYMMDD**（不是 (y-1900)*2048+m*100+d 那种编码！）
#     [1] u32  开盘×100   [2] u32 最高×100
#     [3] u32  最低×100   [4] u32 收盘×100
#     [5] f32  成交额(元) [6] u32 成交量(股)  [7] u32 保留
#   实测 sh600519.day 首根 20010827 开34.51/高37.78/低32.85/收35.55 ✓
#   ⚠️ **指数文件（sh000001.day）是另一套布局**，别拿来判新鲜度。
#
# 新鲜度的正确口径是「**末根的日期**」，不是文件 mtime ——
# mtime 只说明"上次什么时候下载过"，不说明数据覆盖到哪天。
# （2026-12-09 实测：.day 文件 mtime 停在 12-08 21:23 EST，末根日期 20261208，
#   而看板当天能显示 12-09 —— 那是 `_patch_stock_tail` 用新浪补的尾，
#   通达信本地数据本身是缺的。）

def _day_last_date(path):
    """读 .day 末根的 YYYYMMDD（int）。读不了返回 None。"""
    import struct
    try:
        size = os.path.getsize(path)
        if size < 32:
            return None
        with open(path, "rb") as fh:
            fh.seek(size - 32)
            raw = fh.read(32)
        if len(raw) < 32:
            return None
        d = struct.unpack("<I", raw[:4])[0]
        if not (19900101 <= d <= 21001231):    # YYYYMMDD 合理性检查
            return None
        return d
    except OSError:
        return None


def data_freshness(sample=400):
    """扫本地日线 → (最新末根日期int, 扫了几个文件, {日期: 个数})。

    只扫按 mtime 最新的前 `sample` 个文件 —— 9725 个全读太慢，
    而下载是**批量重写**的，抽 400 个足够判断。
    """
    import glob
    import collections
    files = []
    for pat in ("sh/lday/*.day", "sz/lday/*.day", "bj/lday/*.day"):
        files += glob.glob(os.path.join(TDX_HOME, "vipdoc", pat))
    if not files:
        return None, 0, {}
    files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    files = files[:sample]
    dist = collections.Counter()
    best = None
    for p in files:
        d = _day_last_date(p)
        if d is None:
            continue
        dist[d] += 1
        if best is None or d > best:
            best = d
    return best, len(files), dict(dist)


def freshness_complete(tgt=None, sample=400):
    """本地日线是否已**基本全部**更新到目标日。返回 (是否完成, best, n, dist)。

    ⚠️ 不能只看 best（最大日期）—— data_freshness 按 mtime 最新取样，
    通达信按市场顺序下载（深市 → 沪市 → 北交所）：只下完第一批时 best 就已经是
    目标日，但另外两个市场还是昨天（2026-12-18 实测 17:17 早退时就是这样）。
    所以要求样本里**目标日占 ≥60%**（容忍退市/长期停牌/新股旧文件；
    部分更新如 8/400=2% 不算完成）。
    """
    if tgt is None:
        tgt = int(target_date())
    best, n, dist = data_freshness(sample=sample)
    if not n:
        return False, best, n, dist
    cnt = dist.get(int(tgt), 0)
    ok = bool(best is not None and best >= int(tgt)
              and cnt >= max(1, int(n * 0.6)))
    return ok, best, n, dist


def fmt_date(d):
    if not d:
        return "无"
    d = int(d)
    return "%04d-%02d-%02d" % (d // 10000, (d // 100) % 100, d % 100)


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

    best, n, dist = data_freshness()
    if best:
        top = sorted(dist.items(), reverse=True)[:3]
        print("  **本地日线末根日期: %s**（抽样 %d 个文件；分布 %s）"
              % (fmt_date(best), n,
                 ", ".join("%s×%d" % (fmt_date(k), v) for k, v in top)))
    else:
        print("  **本地日线末根日期: 读不出来**")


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


# ============================================================
# 命令式下载（2026-12-10 挖出来的「真命令」，不走 GUI）
# ============================================================
#
# **发现**：TPythClient.dll 的 `ReFreshCacheKLine(run_id, codes, period)` 就是
# 通达信客户端的「按需下载日线」命令 —— 客户端会从服务器把该股票的日线拉下来
# **写进 `vipdoc/<market>/lday/<code>.day`**。实测：
#   * 删掉 sh600519.day → 40 秒不会自己回来（客户端不会自动补）
#   * 调 refresh_kline(['600519.SH'],'1d') → **5 秒内文件回来了**，内容逐字节一致
#   * 把末 3 根截掉 → 刷新 → 3 根补回，日期 20261207/08/09 ✅
#
# 对比：`ReFreshCacheAll(force=True)`（"刷新缓存行情"）**不会**动 .day 文件
#   （实测 9725 个文件 0 个被重写）—— 它刷的是行情快照。
#
# **批量上限 ≈ 1000 字节**（DLL 的 code_str 缓冲区）：100 只(999B) ✅ / 110 只(1099B) ❌。
# 全量 9725 只 → 约 100 批 × 约 10 秒 ≈ **17 分钟**。
#
# **为什么走看板的 HTTP 接口**：`ReFreshCacheKLine` 必须有 TQ 连接，
# 而独立进程 init 会**占一个 TQ 槽位**（4 个烧光就再也起不来，见
# [[stock-dashboard-tq-slots]]）。看板本来就持有一条 mode 1 的连接，
# 让它代跑 = 零槽位风险、零 GUI 交互、**也不会断 TQ**（不用重启客户端）。

# DLL 的 code_str 缓冲 ≈ 1000 字节 → 每批 90 只（990 字节）留点余量
BATCH_BYTES = 960
DASHBOARD_BASE = "http://127.0.0.1:%s" % os.environ.get("DASHBOARD_PORT", "8765")


def _market_code(day_path):
    """`vipdoc/sh/lday/sh600519.day` → `600519.SH`；认不出来返回 None。"""
    b = os.path.basename(day_path)
    if not b.endswith(".day"):
        return None
    b = b[:-4]
    for mkt, suf in (("sh", "SH"), ("sz", "SZ"), ("bj", "BJ")):
        if b.startswith(mkt) and b[2:].isdigit():
            return "%s.%s" % (b[2:], suf)
    return None


def local_day_codes():
    """本地 vipdoc 里所有日线品种的代码（按市场后缀）。"""
    import glob
    out = []
    for pat in ("sh/lday/*.day", "sz/lday/*.day", "bj/lday/*.day"):
        for p in glob.glob(os.path.join(TDX_HOME, "vipdoc", pat)):
            c = _market_code(p)
            if c:
                out.append(c)
    return out


def alive_day_codes(max_stale_days=30):
    """只返回**还活着**的品种（本地 .day 末根在「最新末根 - max_stale_days」之内）。

    ⚠️ **这个过滤是必须的**（2026-12-10 实测）：
    客户端去下载**服务器上已经不存在**的代码（退市股 / 长期停牌）时，
    拿到空响应会**直接把通达信客户端搞崩** —— 看板也跟着死
    （实测 000003.SZ / 000004.SZ 这类老代码，一调 ReFreshCacheKLine
      客户端就没了；可转债 / 板块指数 / 北交所 / ETF 都好好的）。
    末根日期停在很久以前的，就是这类"死代码"。

    ⚠️ 阈值是**相对最新末根**算的，不是相对今天 ——
    万一客户端关了很久、数据整体陈旧，"相对今天"会把活着的也全滤掉。
    """
    import glob
    best = 0
    dated = []
    for mkt in ("sh", "sz", "bj"):
        for p in glob.glob(os.path.join(TDX_HOME, "vipdoc", mkt, "lday", "*.day")):
            d = _day_last_date(p)
            if d is None:
                continue
            dated.append((d, p))
            if d > best:
                best = d
    if not best:
        return [], 0, 0
    thr = best - max_stale_days          # YYYYMMDD 是可以直接减的
    alive = [(d, p) for d, p in dated if d >= thr]
    codes = []
    for _d, p in alive:
        c = _market_code(p)
        if c:
            codes.append(c)
    return codes, len(alive), len(dated)


def code_cache_path():
    """代码表缓存的路径（项目 logs/ 下）。"""
    proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(proj, "logs", "tdx_day_codes.json")


def load_code_cache():
    """读上次记住的完整代码表。

    ⚠️ **必须有这个缓存**（2026-12-10 实测）：代码表如果只来自
    「当前存在的 .day 文件」+「A 股列表」，那么一旦某个文件被删
    （或本来就没下过），它的代码就**从表里消失了**，永远补不回来。
    实测：预删 300 个文件后跑命令，只回来 180 个 —— 少掉的全是
    ETF(159xxx/51xxx) / 板块指数(880/881) / B股(200xxx)，
    它们既不在 .day 里（被删了）也不在 A 股列表里。
    """
    import json
    try:
        with open(code_cache_path(), "r", encoding="utf-8") as fh:
            d = json.load(fh)
        return set(d.get("codes") or [])
    except Exception:
        return set()


def save_code_cache(codes):
    import json
    try:
        path = code_cache_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"updated_at": bj_now().strftime("%Y-%m-%d %H:%M:%S"),
                       "count": len(codes), "codes": sorted(codes)},
                      fh, ensure_ascii=False)
    except Exception as e:
        print("     ⚠️ 写代码表缓存失败: %s" % str(e)[:80])


def dashboard_stocklist(timeout=90):
    """看板给的**客户端沪深京A股列表**（走看板的 TQ 连接，不占槽位）。

    ⚠️ 代码表**必须**把这份并进来 —— 只用本地 `.day` 文件反推的话，
    「本地还没有文件」的品种（新股等）永远拉不到数据
    （2026-12-10 实测：删掉 300 个 .day 后跑命令路径，99 批全成功，
      但那 300 个没回来 —— 它们根本不在代码表里）。
    """
    import json
    import urllib.request
    try:
        with urllib.request.urlopen(DASHBOARD_BASE + "/api/tdx/stocklist",
                                     timeout=timeout) as r:
            d = json.loads(r.read().decode("utf-8"))
        return d.get("codes") or []
    except Exception as e:
        print("     ⚠️ 取股票列表失败（%s）—— 只用本地 .day 列表" % str(e)[:80])
        return []


def _split_batches(codes, budget=BATCH_BYTES):
    """切批：**先按市场分组**，再各自按字节切（DLL 的 code_str 缓冲 ≈1000B）。

    ⚠️ **必须按市场分组**（2026-12-10 实测踩到）：
    `ReFreshCacheKLine` 一次只处理**一个市场**的代码。混着传（如 `.SH` + `.SZ` + `.BJ`）
    时，客户端只下第一个市场、后面的**静默忽略** —— 不报错、不崩溃，就是没数据。
    实测：混批 300 个文件只回来 180（正好是"每个市场里第一组"的数量）。
    """
    by_market = {}
    for c in codes:
        sfx = c.rsplit(".", 1)[-1] if "." in c else ""
        by_market.setdefault(sfx, []).append(c)
    batches = []
    for sfx in sorted(by_market):
        cur, size = [], 0
        for c in by_market[sfx]:
            n = len(c) + 1                  # 含分隔符
            if cur and size + n > budget:
                batches.append(cur)
                cur, size = [], 0
            cur.append(c)
            size += n
        if cur:
            batches.append(cur)
    return batches


def _dashboard_refresh(codes, period="1d", timeout=180):
    """让看板代跑 ReFreshCacheKLine（用看板现有的 TQ 连接）。

    返回 (ok, 说明)。看板不在 / 调用失败 → (False, 原因)。
    """
    import json
    import urllib.parse
    import urllib.request
    qs = urllib.parse.urlencode({"codes": ",".join(codes), "period": period})
    url = "%s/api/tdx/refresh?%s" % (DASHBOARD_BASE, qs)
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
        if data.get("ok"):
            return True, (data.get("result") or "")[:120]
        return False, str(data.get("message") or data.get("error"))[:120]
    except Exception as e:
        return False, "%s: %s" % (type(e).__name__, str(e)[:100])


def _tdx_alive():
    """通达信客户端进程还在吗。"""
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq TdxW.exe", "/FO", "CSV", "/NH"],
                             capture_output=True, text=True,
                             creationflags=_NO_WINDOW).stdout
        return "TdxW.exe" in out
    except Exception:
        return True          # 查不到就当它活着（宁可多打也不要误杀）


def run_command_download(period="1d", dry_run=False):
    """**命令式**下载全市场日线。返回 (成功?, 说明)。

    走看板的 `/api/tdx/refresh` → TQ 的 `ReFreshCacheKLine` → 客户端写 .day。
    不碰 GUI、不重启客户端、不断 TQ 连接、不占槽位。
    """
    alive, n_alive, n_total = alive_day_codes()
    codes = set(alive)
    print("  本地日线 %d 个，其中末根还新鲜的 %d 个（其余是退市/长期停牌，"
          "下载它们会**崩客户端**，跳过）" % (n_total, n_alive))
    extra = dashboard_stocklist()
    if extra:
        print("  客户端沪深京A股列表 %d 只（并入代码表）" % len(extra))
        codes |= set(extra)
    cached = load_code_cache()
    if cached:
        missing = cached - codes
        print("  历史代码表缓存 %d 只（其中 %d 只当前没有 .day，一并补拉）"
              % (len(cached), len(missing)))
        codes |= cached
    codes = sorted(codes)
    save_code_cache(codes)
    if not codes:
        return False, "拿不到任何品种代码（本地 .day 为空 + 看板列表取不到）"
    batches = _split_batches(codes)
    print("  本地日线品种 %d 只，切成 %d 批（每批 ≤%d 字节）"
          % (len(codes), len(batches), BATCH_BYTES))
    if dry_run:
        print("  [dry-run] 第一批: %s ..." % ",".join(batches[0][:5]))
        return True, "dry-run"

    before, _, _ = data_freshness(sample=200)
    print("  下载前末根日期: %s" % fmt_date(before))
    ok_batches = fail = 0
    t0 = time.time()
    for i, batch in enumerate(batches, 1):
        ok, msg = _dashboard_refresh(batch, period=period)
        if ok:
            ok_batches += 1
        else:
            fail += 1
            print("     [批 %d/%d] 失败: %s" % (i, len(batches), msg))
            # ⚠️ **熔断**：客户端崩了就没意义了，继续打只会连环崩
            if not _tdx_alive():
                print("     ⚠️ 通达信客户端已退出 —— 熔断，停止下载")
                return False, "客户端在第 %d 批崩溃" % i
        if i % 10 == 0 or i == len(batches):
            print("     进度 %d/%d 批（%d 成功 / %d 失败），已用 %.0fs"
                  % (i, len(batches), ok_batches, fail, time.time() - t0))
    after, n, dist = data_freshness(sample=400)
    print("  下载后末根日期: %s（抽样 %d 个文件；分布 %s）"
          % (fmt_date(after), n,
             ", ".join("%s×%d" % (fmt_date(k), v)
                       for k, v in sorted(dist.items(), reverse=True)[:3])))
    if fail:
        print("  ⚠️ %d 批失败" % fail)
        return False, "%d/%d 批成功" % (ok_batches, len(batches))
    # ⚠️ 批次 HTTP 成功 != 拿到当日数据（2026-12-18 实测）：
    #    16:30 跑时 101 批全返回 success，但服务端当日日线还没出 →
    #    .day 末根仍停在昨天。原来只看批次成功就报「成功」，导致计划任务
    #    **不重试**、当天数据一直缺（看板只能靠新浪补尾）。必须按末根日期判定。
    tgt = int(target_date())
    complete = bool(after and after >= tgt
                    and dist.get(tgt, 0) >= max(1, int(n * 0.6)))
    if not complete:
        print("  ⚠️ 末根 %s 仍早于目标 %s（目标日覆盖 %d/%d）—— 服务端当日日线可能"
              "还没出/没下下来，按失败处理（触发重试）"
              % (fmt_date(after), fmt_date(tgt), dist.get(tgt, 0), n))
        return False, "末根停在 %s（目标 %s）" % (fmt_date(after), fmt_date(tgt))
    return True, "全部 %d 批完成，末根 %s" % (ok_batches, fmt_date(after))


# ============================================================
# 下载触发（2026-12-09 查实）
# ============================================================
#
# V7.72 里**没有**可见的「盘后数据下载」菜单项 —— 数据页侧栏（翻到
# 「宏观分析」为止）、功能菜单、选项菜单都找过了。唯一的下载入口是
# **客户端启动时**弹的对话框：
#
#   「按您设置的定时下载和使用模式经检测本地沪深日线数据可能不全。
#     现在是否要下载补全？」              [是(&Y)] [否(&N)]
#   —— 点「是」= "下载所有沪深京品种的日线数据"
#      （TdxW.exe 里的字符串：盘后数据下载 / 盘后数据下载中...
#        / 下载所有沪深京品种的日线数据）
#
# 启动时还有另一个弹窗也得处理：
#   「扩展市场行情」免责声明    [连接主站] [取消] [通讯设置]
#   —— 场外基金属于**扩展市场 market 33**，不连主站就下载不到基金数据
#      （T0002\ds_cache\ 会是空的）
#
# 重启客户端会断掉看板的 TQ 连接，但**看门狗不会误报**：
# dashboard_watchdog 只在「通达信已登录、但看板连不上 TQ」时才发
# "看板连不上通达信"；客户端没起来时走的是「通达信未登录」分支，不发通知。

DLG_DOWNLOAD = "下载补全"
DLG_EXTEND = "扩展市场行情"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def find_dialog(pid, keywords, timeout=6.0, exclude=()):
    """在超时内找一个标题/子控件含任一 keyword 的**可见顶层**窗口"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        for h in _top_windows(pid):
            if h in exclude or not user32.IsWindowVisible(h):
                continue
            blob = _text(h)
            for k in _descendants(h, 3):
                blob += " " + _text(k)
            if any(kw in blob for kw in keywords):
                return h
        time.sleep(0.4)
    return None


def _click_control(dlg, btn, ctrl_id):
    """点击对话框里的按钮控件。返回是否投递成功。

    ⚠️ 必须**优先 PostMessage(dlg, WM_COMMAND, BN_CLICKED|ctrl_id, btn)**：
    通达信的按钮是皮肤自绘的，真实 Button 控件 vis=False，直接 BM_CLICK
    对它不触发（2026-12-22 实测：登录框连点 46 次毫无反应）。
    `WM_COMMAND` 才能让对话框走默认按钮处理（与 tools/tdx_login.py、
    tools/popup_guard.py 同一招）；且用 PostMessage 而不是 SendMessage ——
    不发阻塞消息（同指南针退出框的教训：SendMessage 会卡住调用方）。
    BM_CLICK 只作退路。
    """
    ok = False
    if ctrl_id and ctrl_id > 0:
        wparam = (BN_CLICKED << 16) | (ctrl_id & 0xFFFF)
        ok = bool(user32.PostMessageW(dlg, WM_COMMAND, wparam, btn))
    if not ok:
        ok = bool(user32.PostMessageW(btn, BM_CLICK, 0, 0))
    return ok


def click_button(dlg, keyword):
    """在对话框里按文本点按钮（不动鼠标、不抢用户光标）"""
    for k in _descendants(dlg, 3):
        if _cls(k) == "Button" and keyword in _text(k):
            if _click_control(dlg, k, user32.GetDlgCtrlID(k)):
                return k
    return None


def tdx_pids():
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq TdxW.exe", "/FO", "CSV", "/NH"],
                         capture_output=True, text=True,
                         creationflags=_NO_WINDOW).stdout
    pids = []
    for line in out.strip().split("\n"):
        parts = [x.strip('"') for x in line.split('","')]
        if len(parts) >= 2 and parts[1].isdigit():
            pids.append(int(parts[1]))
    return pids


def restart_client(wait=90):
    """重启通达信客户端（为了把启动时的「下载补全」提示逼出来）。

    返回 (ok, 新pid)。会断掉看板的 TQ 连接 —— 看门狗会自己拉回来。
    """
    old = find_tdx_pid()
    if old:
        for h in _top_windows(old):
            if user32.IsWindowVisible(h) and TDX_MAIN_MARK in _text(h):
                user32.PostMessageW(h, WM_CLOSE, 0, 0)
        for _ in range(30):
            time.sleep(1)
            if old not in tdx_pids():
                break
        if old in tdx_pids():
            subprocess.run(["taskkill", "/F", "/PID", str(old)],
                           capture_output=True, creationflags=_NO_WINDOW)
            time.sleep(2)
    before = set(tdx_pids())
    try:
        subprocess.Popen(["cmd", "/c", "start", "", TDX_EXE], cwd=TDX_HOME,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=_NO_WINDOW)
    except Exception as e:
        print("     启动失败: %s" % e)
        return False, None
    for _ in range(max(1, wait // 2)):
        time.sleep(2)
        now = set(tdx_pids())
        if now and now != before:
            pid = sorted(now)[0]
            print("     通达信已重启 (PID=%d)" % pid)
            return True, pid
    print("     通达信启动超时")
    return False, None


def wait_client_ready(pid, timeout=480, reclick=45):
    """等客户端起好。返回 (ok, 说明)。

    ⚠️ **别用 `tdx_login.is_logged_in()` 判断** —— 它查的是标题里的
    `" - ["`（`LOGGED_IN_MARK`），而客户端刚登录完、版面还没加载时
    标题只有「通达信金融终端V7.72」→ 会**误判成没登录**（2026-12-09 踩到）。
    正确判据是**主窗口 class 出现了**：`TdxW_MainFrame_Class`。

    ⚠️ 登录按钮必须走 `_click_control`（WM_COMMAND），不能 BM_CLICK ——
    2026-12-22 实测 BM_CLICK 连点 46 次、每次标题都不变，最终超时失败。
    另外点一次后至少隔 `reclick` 秒再重点：点完登录客户端要等几秒到
    几分钟才出主窗口，原来每 2 秒就再点一次只会刷屏。冷启动最长 8 分钟
    （见 tdx_login.login_until_ready）。
    """
    deadline = time.time() + timeout
    clicked = False
    last_click = 0.0
    while time.time() < deadline:
        has_main = any(
            user32.IsWindowVisible(h) and _cls(h) == "TdxW_MainFrame_Class"
            for h in _top_windows(pid)
        )
        if has_main:
            return True, ("已登录并出主窗口" if clicked else "已就绪")
        if time.time() - last_click >= reclick:
            did_click = False
            for h in _top_windows(pid):
                if did_click:
                    break
                if not user32.IsWindowVisible(h) or _cls(h) != "#32770":
                    continue
                for b in _descendants(h, 2):
                    if _cls(b) == "Button" and _text(b) == "登录":
                        if _click_control(h, b, user32.GetDlgCtrlID(b)):
                            clicked = True
                            did_click = True
                            last_click = time.time()
                            print("     已点「登录」（WM_COMMAND）")
                        break
        time.sleep(2)
    return False, "等主窗口超时"


def handle_startup_dialogs(pid, click_yes=True, timeout=90):
    """处理启动弹窗：扩展市场行情(连接主站) + 是否要下载补全(是)。

    返回 (点了下载, 点了连主站)。
    """
    clicked_dl = clicked_ext = False
    deadline = time.time() + timeout
    while time.time() < deadline:
        d = find_dialog(pid, (DLG_EXTEND,), timeout=1.0)
        if d:
            if click_button(d, "连接主站"):
                clicked_ext = True
                print("     已点「连接主站」（扩展市场 —— 场外基金数据靠它）")
            else:
                user32.PostMessageW(d, WM_CLOSE, 0, 0)
            time.sleep(0.6)
            continue
        d = find_dialog(pid, (DLG_DOWNLOAD,), timeout=1.0)
        if d:
            if click_yes and click_button(d, "是"):
                clicked_dl = True
                print("     已点「是(&Y)」→ 开始下载沪深京日线")
            else:
                user32.PostMessageW(d, WM_CLOSE, 0, 0)
            time.sleep(0.8)
            continue
        if clicked_dl:
            break
        time.sleep(0.5)
    return clicked_dl, clicked_ext


def wait_download(pid, before_date, timeout=2400):
    """等下载完成。返回 (成功?, 现在的末根日期)。

    完成判据：所有市场基本都到 target_date（freshness_complete）。
    ⚠️ 不能只看"任意文件变新" —— 通达信按市场顺序下载（深市 → 沪市 → 北交所），
    第一批下完时 sample 里就已经出现新日期了，提前返回会导致沪市/北交所还没下完
    就被判定完成（2026-12-18 实测：17:17 返回成功时深市已更新、沪市/北交所还是昨天）。
    进度窗出现并关闭是辅助信号：关闭后再确认一次新鲜度。
    """
    tgt = int(target_date())
    seen = set(_top_windows(pid))
    progress = None
    deadline = time.time() + timeout
    last_report = 0
    while time.time() < deadline:
        now = set(_top_windows(pid))
        for h in now:
            if h in seen or not user32.IsWindowVisible(h):
                continue
            blob = _text(h)
            for k in _descendants(h, 2):
                blob += " " + _text(k)
            if "下载" in blob:
                progress = h
                break
        if progress is not None and not user32.IsWindowVisible(progress):
            break            # 进度窗关掉了 → 下完了
        complete, best, n, dist = freshness_complete(tgt, sample=400)
        if complete:
            return True, best
        if time.time() - last_report > 60:
            print("     ...下载中（当前末根日期 %s，目标日覆盖 %d/%d）"
                  % (fmt_date(best), dist.get(tgt, 0), n))
            last_report = time.time()
        time.sleep(10)
    # 进度窗关闭/超时后再轮询最多 30 秒等最后几笔写盘落定
    deadline2 = time.time() + 30
    while True:
        complete, best, n, dist = freshness_complete(tgt, sample=400)
        if complete or time.time() >= deadline2:
            return complete, best
        time.sleep(3)


def target_date():
    """今天该有的日线日期（YYYYMMDD）。

    周末/法定节假日往前推到最近一个交易日：优先用 alert_monitor 的交易日历，
    拿不到（导入失败/日历不可用）就降级为只跳过周末。
    """
    import datetime
    d = bj_now().date()
    try:
        if PROJECT_DIR not in sys.path:
            sys.path.insert(0, PROJECT_DIR)
        import alert_monitor as _am
        for _ in range(20):
            dt = datetime.datetime(d.year, d.month, d.day, 12, 0,
                                   tzinfo=bj_now().tzinfo)
            if _am.is_trading_day(dt):
                return d.strftime("%Y%m%d")
            d -= datetime.timedelta(days=1)
        return d.strftime("%Y%m%d")
    except Exception:
        while d.weekday() >= 5:
            d -= datetime.timedelta(days=1)
        return d.strftime("%Y%m%d")


def do_download(pid, allow_restart=False, timeout=2400):
    """触发通达信下载日线并等它下完。返回 (成功?, 说明)"""
    complete, before, n0, dist0 = freshness_complete()
    tgt = int(target_date())
    print("  [1/4] 当前本地日线末根: %s（目标 %s，目标日覆盖 %d/%d）"
          % (fmt_date(before), fmt_date(tgt), dist0.get(tgt, 0), n0))
    if complete:
        print("  [OK] 已经是 %s 的数据，无需下载" % fmt_date(before))
        return True, "已是最新"

    d = find_dialog(pid, (DLG_DOWNLOAD,), timeout=2.0)
    if d:
        print("  [2/4] 客户端弹着「是否要下载补全」→ 点「是(&Y)」")
        click_button(d, "是")
    elif allow_restart:
        print("  [2/4] 没有下载提示（V7.72 只在启动时弹）→ 重启客户端")
        ok, new_pid = restart_client()
        if not ok:
            return False, "客户端重启失败"
        pid = new_pid
        # 客户端每次启动都停在登录框 —— 等它出主窗口（必要时点「登录」）
        ok_ready, why = wait_client_ready(pid, timeout=480)
        print("     客户端: %s" % why)
        if not ok_ready:
            return False, "客户端没起来"
        clicked, _ext = handle_startup_dialogs(pid, click_yes=True, timeout=180)
        if not clicked:
            return False, "没找到下载提示"
    else:
        print("  [2/4] 没有下载提示（V7.72 只在客户端启动时弹）")
        print("        → 加 --restart-client 可重启客户端把提示逼出来")
        return False, "提示未出现"

    print("  [3/4] 等下载完成…")
    ok, best = wait_download(pid, before, timeout=timeout)
    print("  [4/4] 下载后本地日线末根: %s" % fmt_date(best))
    if ok:
        print("  [OK] 下载完成")
        return True, fmt_date(best)
    print("  [WARN] 等了 %d 秒仍未见新数据（末根 %s）" % (timeout // 60, fmt_date(best)))
    return False, fmt_date(best)


def run_once(args):
    """执行一遍。返回 (退出码, 失败原因)。"""
    pid = find_tdx_pid()
    describe(pid)
    if not pid:
        # 计划任务 --run 时通达信没起来 = 这次没同步，不能算成功
        return (1 if args.run else 0), "通达信未运行"
    if args.status and not (args.probe or args.run):
        return 0, ""

    now = bj_now()
    if now.hour < 15 and not args.force:
        print("\n  [SKIP] 非盘后时段，不碰通达信窗口（避免打断看盘）。")
        print("         确需执行请加 --force")
        return 0, "非盘后时段，跳过"

    # ⚠️ **只有 GUI 路径才需要"不在行情页"这条守卫** ——
    #    命令路径（ReFreshCacheKLine）完全不碰通达信窗口。
    busy, title = is_user_busy(pid)
    if busy and not args.force and args.gui:
        print("\n  [SKIP] 主窗口在行情页（%r）—— 你可能正在看盘，不打扰。" % title[:60])
        return 0, "主窗口在行情页，跳过"
    print("  主窗口状态: %s" % ("在行情页（可能正在看盘）" if busy else "不在行情页，可以动"))

    main_hwnd = None
    for h in _top_windows(pid):
        t = _text(h)
        if user32.IsWindowVisible(h) and TDX_MAIN_MARK in t:
            main_hwnd = h
            break
    if not main_hwnd:
        print("\n  [FAIL] 找不到主窗口")
        return 1, "找不到通达信主窗口（可能停在登录框）"

    if args.probe:
        print("\n  探测下载入口（探完会关掉弹窗，不下载）…")
        r = probe(pid, main_hwnd)
        print("\n  结论: %s" % (("触发方式是 %s" % r) if r else "候选快捷键都不行"))
        if not r:
            print("  备选: ① 重启客户端 ② 菜单导航（F4 进经典界面 + 方向键）")
        return 0, ""

    if args.run:
        print()
        if args.gui:
            print("  [GUI 路径] 重启客户端 + 点「是(&Y)」")
            ok, msg = do_download(pid, allow_restart=args.restart_client)
        else:
            print("  [命令路径] TQ ReFreshCacheKLine（不碰 GUI、不重启客户端、不断 TQ）")
            ok, msg = run_command_download(period="1d", dry_run=args.dry_run)
            # ⚠️ 命令路径可能返回 success 却没真正拿到当日数据（2026-12-18 实测：
            #    客户端长时间运行后 ReFreshCacheKLine 全批 success 但 .day 不更新；
            #    重启客户端后同一命令 2 秒就把文件补回来了）。
            #    所以命令路径没拿到当日数据时 → 自动走 GUI 兜底（重启客户端 +
            #    点启动时的「是(&Y)」下载补全），不用等下一次人工介入。
            if not ok and not args.dry_run:
                print("\n  [命令路径未拿到当日数据] → 自动兜底：GUI 路径"
                      "（重启客户端 + 点「是(&Y)」）")
                ok, msg = do_download(pid, allow_restart=True,
                                      timeout=getattr(args, "gui_timeout", 600))
        print()
        print("  结果: %s（%s）" % ("成功" if ok else "未完成", msg))
        return (0 if ok else 1), ("" if ok else str(msg))
    return 0, ""


def main():
    ap = argparse.ArgumentParser(description="通达信盘后数据同步")
    ap.add_argument("--status", action="store_true", help="只看状态")
    ap.add_argument("--probe", action="store_true", help="探测下载入口（不下载）")
    ap.add_argument("--run", action="store_true", help="执行盘后下载")
    ap.add_argument("--force", action="store_true", help="忽略盘后限制")
    ap.add_argument("--gui", action="store_true",
                    help="走 GUI 路径（重启客户端+点「是(&Y)」）；默认走命令路径")
    ap.add_argument("--dry-run", action="store_true", help="只算批次，不真的下")
    ap.add_argument("--restart-client", action="store_true",
                    help="客户端没弹下载提示时，重启通达信把它逼出来")
    ap.add_argument("--retry-wait", type=int, default=DEFAULT_RETRY_WAIT_MIN,
                    metavar="MIN", help="首次失败后等待多少分钟重试一次；0=不重试"
                                         "（默认 %d）" % DEFAULT_RETRY_WAIT_MIN)
    ap.add_argument("--gui-timeout", type=int, default=600,
                    metavar="SEC", help="命令路径失败后自动走 GUI 兜底时，"
                                        "等下载完成的最长秒数（默认 600）")
    ap.add_argument("--no-notify", action="store_true",
                    help="最终失败时不推飞书")
    args = ap.parse_args()

    if args.run:
        setup_run_log()
        print("\n[%s] ==== 第 1 次执行（pid=%d，参数: %s）===="
              % (bj_now().strftime("%Y-%m-%d %H:%M:%S"), os.getpid(),
                 " ".join(sys.argv[1:])))

    rc, reason = run_once(args)

    # 失败自动重试一次（只对真正的 --run；dry-run 不重试）
    retry_sec = max(0, args.retry_wait) * 60
    if rc != 0 and args.run and not args.dry_run and retry_sec:
        print("\n[%s] 第 1 次失败（%s），%d 分钟后自动重试…"
              % (bj_now().strftime("%Y-%m-%d %H:%M:%S"), reason or "原因未知",
                 retry_sec // 60))
        time.sleep(retry_sec)
        print("\n[%s] ==== 第 2 次执行（重试）===="
              % bj_now().strftime("%Y-%m-%d %H:%M:%S"))
        rc, reason = run_once(args)

    if args.run:
        print("\n[%s] ==== 结束：%s%s ===="
              % (bj_now().strftime("%Y-%m-%d %H:%M:%S"),
                 "成功" if rc == 0 else "失败",
                 "" if rc == 0 else "（%s）" % (reason or "原因未知")))
        if rc != 0 and not args.no_notify and not args.dry_run:
            notify_failure(reason)
    return rc


if __name__ == "__main__":
    sys.exit(main())
