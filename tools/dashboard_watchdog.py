#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
看板 keepalive —— Windows 计划任务每 5 分钟调用一次（登录时也调一次）

职责:
  1. 看板进程死了 -> 拉起（通达信不在则先拉通达信，通达信停在登录框则自动点登录）
  2. 看板活着但 TQ 断了 (tdx_health != ok) 连续 N 次 -> 重启看板进程
     （进程内 TQ 状态中毒后无法自愈，重启是唯一解）
  3. 拉起前滚动应急日志（dashboard.stdout.log / dashboard.stderr.log）；
     业务日志由看板自己的 RotatingFileHandler 写 logs/dashboard.log，这里不管

行为矩阵:
  +------------------+-----------------+------------------------------------------+
  | 看板(端口)       | 通达信(TdxW)    | 动作                                     |
  +------------------+-----------------+------------------------------------------+
  | 活 + tdx ok      | -               | 静默（只写 keepalive.log 心跳）          |
  | 活 + tdx fail    | 未登录          | 不重启看板（重启无用），提示手动登录      |
  | 活 + tdx fail    | 已登录          | 连续 N 次 -> 重启看板（进程内状态中毒）  |
  | 死               | 死              | 拉通达信 -> 自动登录 -> 拉看板            |
  | 死               | 活              | 自动登录(若需要) -> 拉看板               |
  +------------------+-----------------+------------------------------------------+

限流: 1 小时内最多重启 3 次，防止异常时反复重启打爆 CPU。
路径全部自定位: 本脚本位于 <项目>/tools/ 下, 主程序在上一级目录。

2026-09-05: 从 .hermes 两份硬编码旧路径的副本重写, 作为唯一权威版本;
             .hermes 下的副本已改为调用本脚本的 thin wrapper。
2026-11-22: 升级为计划任务用的 keepalive —— 新增通达信自动拉起+自动登录、
             TQ 假死自愈、端口残留清理、日志滚动、限流。
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tdx_login  # noqa: E402

# 控制台程序(git/tasklist/netstat/taskkill/powershell)在 pythonw 父进程下
# 会自己开一个黑色控制台窗口并抢焦点(2026-11-23 实测: auto_sync 每 30 秒
# 弹一次)。CREATE_NO_WINDOW 让子进程静默运行，不占焦点。
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# 用 abspath 而不是 resolve(): resolve() 会把映射盘 C:\Mac\Home 展开成 UNC
# (\psf\Home\...), 后续 CreateProcess 用 UNC 当 cwd 更容易出问题
PROJECT_DIR = Path(os.path.abspath(__file__)).parent.parent
DASHBOARD_SCRIPT = PROJECT_DIR / "stock_dashboard.py"
LOG_DIR = PROJECT_DIR / "logs"

# 仓库根目录的模块：.env 加载器 + 飞书推送。
# 用 PROJECT_DIR（abspath）而不是 resolve()，理由同上 —— resolve() 会把
# 映射盘展开成 UNC，后续 CreateProcess 用 UNC 当 cwd 更容易出问题。
sys.path.insert(0, str(PROJECT_DIR))
try:
    import env_loader
    env_loader.load_env()
except Exception:
    env_loader = None
try:
    import feishu_push
except Exception:
    feishu_push = None

DASHBOARD_PORT = int(os.environ.get("DASHBOARD_PORT", "8765"))
TDX_PROCESS = os.environ.get("TDX_EXE_NAME", "TdxW.exe")
TDX_HOME = Path(os.environ.get("TDX_HOME", r"C:\new_tdx64"))

KEEPALIVE_LOG = LOG_DIR / "keepalive.log"
STATE_FILE = LOG_DIR / "keepalive_state.json"
STATE_BACKUP_FILE = LOG_DIR / "keepalive_state.json.bak"
LOCK_FILE = LOG_DIR / "keepalive.lock"

# 日志滚动阈值
LOG_MAX_BYTES = int(os.environ.get("DASHBOARD_LOG_MAX_BYTES", 8 * 1024 * 1024))
LOG_KEEP = int(os.environ.get("DASHBOARD_LOG_KEEP", 3))

# TQ 假死连续几次才重启看板（每 5 分钟一次 -> 15 分钟容忍窗）
TDX_FAIL_THRESHOLD = int(os.environ.get("DASHBOARD_TDX_FAIL_THRESHOLD", 3))
# 「看板报 ok 但通达信进程不存在」要连续几次才动手（2026-12-10 新增）。
# ⚠️ 必须 >1：客户端重启的窗口里 tasklist 会短暂查不到它，
#    一次就动作会误判（尤其 tdx_afterhours 的 --gui 路径会重启客户端）。
TDX_PROC_MISSING_THRESHOLD = int(os.environ.get("DASHBOARD_TDX_PROC_MISSING_THRESHOLD", 2))
# 1 小时内最多重启几次（总量上限，防缓慢抖动）
MAX_RESTARTS_PER_HOUR = int(os.environ.get("DASHBOARD_MAX_RESTARTS_PER_HOUR", 10))
# 崩溃自愈的突发限制：真崩溃循环会在秒级~分钟级反复重启
MAX_RESTARTS_BURST = int(os.environ.get("DASHBOARD_MAX_RESTARTS_BURST", 3))
RESTART_BURST_WINDOW = int(os.environ.get("DASHBOARD_RESTART_BURST_WINDOW", 900))
# 拉起通达信后等 TQ 接口就绪的最长时间（秒）
# 2026-12-12：120 → 300。冷启动（机器刚重启）时 TQ 插件就绪要好几分钟，
# 120 秒会把"再等一会儿就好"误判成未就绪。
TDX_READY_TIMEOUT = int(os.environ.get("DASHBOARD_TDX_READY_TIMEOUT", 300))
# 自动登录最多等多久（秒）。冷启动从点登录到进行情界面实测 1~8 分钟。
TDX_LOGIN_TIMEOUT = int(os.environ.get("DASHBOARD_TDX_LOGIN_TIMEOUT", 480))
# 看板降级运行（TQ 未就绪就拉起来了）超过这么久仍没恢复 → 通知人工
TQ_DEGRADED_ALERT_SEC = int(os.environ.get("DASHBOARD_TQ_DEGRADED_ALERT_SEC", 600))
# 登录自启（--boot）先等桌面和网络就绪再动手
BOOT_DELAY = int(os.environ.get("DASHBOARD_BOOT_DELAY", 45))
# 看板"启动中"窗口（秒）：进程起来到 bind 端口要 ~20s（探 TQ + 首轮拉数更久）。
# 这个窗口内如果又来一次触发，不能判定"看板死了"去强杀 —— 那会烧掉一个 TQ 槽位
DASHBOARD_STARTING_WINDOW = int(os.environ.get("DASHBOARD_STARTING_WINDOW", 180))
# TQ 槽位耗尽时重启通达信客户端的限流（1 小时内最多几次）
MAX_TDX_RESTARTS_PER_HOUR = int(os.environ.get("DASHBOARD_MAX_TDX_RESTARTS_PER_HOUR", 1))

DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200


def log(msg: str, quiet: bool = False) -> None:
    """写 keepalive 自身日志（计划任务下 stdout 会丢，必须落盘）

    quiet=True 只落盘不输出 stdout —— 正常心跳走这条，保持 stdout 干净。
    """
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n"
    try:
        with open(KEEPALIVE_LOG, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass
    if quiet:
        return
    try:
        sys.stdout.write(line)
        sys.stdout.flush()
    except Exception:
        pass


# ============================================================
# 飞书通知
# ============================================================
# 看板/看门狗的异常事件推飞书 —— 用户不用守着 keepalive.log 看。
#
# 去重状态单独放 logs/keepalive_notify.json，**不碰 keepalive_state.json**：
# 后者管的是重启限流预算，那是安全-critical 的账本，
# 拿它记通知时间戳等于给限流逻辑埋雷。

NOTIFY_STATE_FILE = LOG_DIR / "keepalive_notify.json"
# 同类事件的冷却期（秒）。看板每 5 分钟醒一次，不冷却的话一次崩溃循环
# 就能刷出十几张一模一样的卡片。
NOTIFY_COOLDOWN_SEC = 1800


def _load_notified() -> dict:
    try:
        with open(NOTIFY_STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_notified(data: dict) -> None:
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        tmp = NOTIFY_STATE_FILE.parent / (NOTIFY_STATE_FILE.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(str(tmp), str(NOTIFY_STATE_FILE))
    except Exception:
        pass


def notify_event(key: str, title: str, lines: list, level: str = "warn",
                 cooldown: int = NOTIFY_COOLDOWN_SEC) -> bool:
    """发一条飞书通知；同 key 在冷却期内只发一次（防刷屏）。

    绝不抛异常 —— 通知失败不能影响看门狗的判定与自愈动作。

    2026-12-07 精简：只推 warn / error。
    2026-12-12 再精简（用户拍板）：**只推 error —— 也就是"需要人工"**。
    自愈过程中的 warn（掉线、拉起、登录超时、重启看板…）一律只写日志，
    恢复成功也不发通知。排查看 logs/keepalive.log。
    """
    if level != "error":
        log(f"[INFO] 跳过 {level} 级通知: {title}")
        return False
    if feishu_push is None or not feishu_push.is_configured():
        return False
    now = time.time()
    notified = _load_notified()
    try:
        last = float(notified.get(key) or 0)
    except (TypeError, ValueError):
        last = 0.0
    if now - last < cooldown:
        return False
    try:
        ok = feishu_push.notify_system(title, lines, level=level)
    except Exception as e:
        log(f"[WARN] 飞书通知失败({key}): {e}")
        return False
    if ok:
        notified[key] = now
        # 只留最近 50 条，别让文件无限长
        if len(notified) > 50:
            for k in sorted(notified, key=lambda k: notified[k])[:-50]:
                notified.pop(k, None)
        _save_notified(notified)
    return ok


def flush_notifications(timeout: float = 15.0) -> None:
    """进程退出前把队列里的通知发完。

    watchdog 是一次性进程（计划任务每 5 分钟起一个）—— 不显式 flush 的话，
    守护线程会随进程退出被干掉，通知就永远发不出去。
    """
    if feishu_push is None:
        return
    try:
        feishu_push.shutdown(timeout)
    except Exception:
        pass


# ============================================================
# 互斥锁（登录自启 + 定时任务可能撞在一起）
# ============================================================
_lock_fh = None


def acquire_lock() -> bool:
    """同一时刻只允许一个 watchdog 实例在跑。

    用 msvcrt 文件锁（进程退出自动释放），不再用"创建标志文件"：
      标志文件方案有两个坑 —— ① os.open(O_EXCL) 与 f.write() 之间有窗口
      （共享目录上是毫秒级），另一个实例读到空内容会走 except 分支判定
      "陈旧"，从而**删掉对方的锁**，两个实例并行跑（重复拉起 + 烧槽位）；
      ② 进程崩了锁文件残留，得靠时间戳兜底。
    OS 托管的文件锁没有这两个坑。
    """
    global _lock_fh
    import msvcrt
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    try:
        fh = open(LOCK_FILE, "a+b")
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        _lock_fh = fh
        return True
    except OSError:
        log("[SKIP] 另一个 watchdog 实例正在运行，本次跳过")
        try:
            fh.close()
        except Exception:
            pass
        return False


def release_lock() -> None:
    global _lock_fh
    if _lock_fh is not None:
        try:
            _lock_fh.close()
        except Exception:
            pass
        _lock_fh = None


# ============================================================
# 状态（限流 + 连续失败计数）
# ============================================================
def load_state() -> dict:
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            st = json.load(f)
        if isinstance(st, dict):
            return st
        log("[WARN] keepalive 状态文件格式异常，按空状态处理")
    except FileNotFoundError:
        pass
    except Exception as e:
        # JSON 损坏时**不能**静默归零 —— 归零等于清空限流预算，
        # 崩溃循环就能无限重启（巡检 P2-19）。先试备份，
        # 备份也读不到就按"预算已耗尽"处理，等人工 --reset-budget。
        log(f"[WARN] keepalive 状态文件损坏: {e}")
        try:
            with open(STATE_BACKUP_FILE, "r", encoding="utf-8") as f:
                st = json.load(f)
            if isinstance(st, dict):
                log("[WARN] 已从备份恢复 keepalive 状态")
                return st
        except Exception:
            pass
        log("[WARN] 状态文件与备份均不可用，暂按'限流已耗尽'处理"
            "（人工介入后用 --reset-budget 解锁）")
        return {"tdx_fail_count": 0, "restarts": [], "_state_broken": True}
    return {"tdx_fail_count": 0, "restarts": []}


def save_state(st: dict) -> None:
    """原子写：先写临时文件，再 os.replace 替换。

    直接 open("w") 写一半崩溃（共享目录上更容易）会让 JSON 损坏，
    而损坏被当成"空状态"= 限流归零（巡检 P2-19）。
    """
    tmp = STATE_FILE.parent / (STATE_FILE.name + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(str(tmp), str(STATE_FILE))
    except Exception as e:
        log(f"[WARN] 写 keepalive 状态失败: {e}")
        return
    try:
        with open(STATE_BACKUP_FILE, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False)
    except Exception:
        pass


def restart_budget_ok(st: dict) -> bool:
    """重启限流：挡住崩溃循环，但别让"早已恢复"的旧重启一直占着预算。

    只看 1 小时内的绝对次数会踩坑：早上恢复过 3 次后，即使看板随后稳定
    运行了半小时，一次正常杀进程（人工/系统更新/内存回收）也会被预算挡住，
    看板就这么一直停着（实测踩到）。改成两级：

      - 突发限制：RESTART_BURST_WINDOW(默认 15 分钟) 内最多 MAX_RESTARTS_BURST 次
        —— 真崩溃循环的形态就是短时间内反复重启
      - 总量限制：1 小时内最多 MAX_RESTARTS_PER_HOUR 次 —— 防缓慢抖动
    """
    now = time.time()
    if st.get("_state_broken"):
        # 状态文件损坏 → 无法判断重启预算，保守起见不自愈（防无限重启循环）
        return False
    restarts = [float(t) for t in st.get("restarts", [])]
    burst = [t for t in restarts if now - t < RESTART_BURST_WINDOW]
    hourly = [t for t in restarts if now - t < 3600]
    st["restarts"] = hourly
    if len(burst) >= MAX_RESTARTS_BURST:
        return False
    return len(hourly) < MAX_RESTARTS_PER_HOUR


def record_restart(st: dict) -> None:
    st.setdefault("restarts", []).append(time.time())


# ============================================================
# 探活
# ============================================================
def _auth_headers() -> dict:
    """看板设了 DASHBOARD_TOKEN 时的 Bearer 头。

    **探活也必须带**：/api/* 在设了 token 后一律要鉴权，不带就是 401。
    探活如果把 401 判成"看板死了"，会进入「停掉 → 拉起 → 探活仍 401」的
    死循环——而且 record_restart() 只在拉起成功时才记账，预算永远不增长，
    限流形同虚设，于是每 5 分钟重启一次、每次烧一个 TQ 槽位。
    """
    token = os.environ.get("DASHBOARD_TOKEN", "").strip()
    return {"Authorization": f"Bearer {token}"} if token else {}


def dashboard_alive(port: int, host: str = "127.0.0.1", timeout: float = 15.0) -> bool:
    """/api/health 可应答 = 看板活着（TCP connect 会漏判'进程僵死但 socket 残留'）

    超时给到 15s：/api/health 现在只读缓存（不再做实时 TQ 调用），
    正常响应是几十毫秒；但看板正在提交 history/做 GC 时可能慢几秒，
    原来 5s 太紧，容易把健康看板误判成"死了"（巡检 P2-22）。
    """
    import urllib.request
    try:
        req = urllib.request.Request(
            f"http://{host}:{port}/api/health", headers=_auth_headers())
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def dashboard_health(port: int = DASHBOARD_PORT, timeout: float = 15.0) -> dict:
    """拿 /api/health 的 JSON；拿不到返回 {}"""
    import urllib.request
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/health", headers=_auth_headers())
        with urllib.request.urlopen(req, timeout=timeout) as r:
            if r.status != 200:
                return {}
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        return {}


def tdx_pids() -> list:
    """通达信进程 PID 列表。

    按行解析固定列，只取 PID 列 —— 原来把整段输出按空白切分后取"数字"，
    可能把内存列的数值（如 "123456 K"）当成 PID，导致 taskkill 误杀无关进程
    （巡检 P2-23）。
    """
    try:
        r = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {TDX_PROCESS}", "/NH"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
            creationflags=_NO_WINDOW,
        )
    except Exception:
        return []
    pids = []
    for line in (r.stdout or "").replace("\r", "").splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        # 无表头输出格式: "TdxW.exe   10636 Console  1  100,000 K"
        # 带表头时第一列是 "Image Name"
        if parts[0].lower() in ("image", "image name", "映像名称", "进程名"):
            continue
        if parts[1].isdigit() and int(parts[1]) > 4:
            pids.append(int(parts[1]))
    return pids


def _process_cmdline(pid: int) -> str:
    """取进程命令行（用于校验进程身份，避免误杀无关进程）"""
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
            creationflags=_NO_WINDOW,
        )
        return (r.stdout or "").strip()
    except Exception:
        return ""


def tdx_alive() -> bool:
    """Windows tasklist 探测通达信进程"""
    return bool(tdx_pids())


def tdx_logged_in() -> bool:
    """通达信是否已进入行情界面（不是停在登录框）"""
    for pid in tdx_pids():
        try:
            if tdx_login.is_logged_in(pid):
                return True
        except Exception:
            continue
    return False


def kill_tdx_client(st: dict) -> int:
    """结束**自己拉起**的通达信客户端进程。

    用途：重置 TQ 的 mode 槽位。通达信每个 mode(0/1/2/3) 只有一个槽位，
    持有它的进程被强杀时槽位不会释放（实测：看板在 mode=2 被杀后，
    mode=2 的 init 直接返回"返回ID小于0"）——每重启一次看板就烧掉一个槽位，
    4 个烧光后 TQ 就再也起不来了。只有重启通达信客户端才能重置槽位。

    **只杀自己拉起的那个 PID**（巡检 P1-18）：通达信是用户在看盘/下单的软件，
    把用户正在用的会话强杀掉副作用很大。如果当前这个通达信不是本 watchdog
    拉起来的（例如用户自己开的），就不杀，改为提示人工重启。
    """
    pid = st.get("tdx_pid")
    if not pid:
        log("[WARN] 当前通达信不是本 watchdog 拉起的，不执行强杀"
            "（避免杀掉用户正在看盘/下单的会话）；"
            "如需重置 TQ 槽位请人工重启通达信")
        return 0
    try:
        subprocess.run(
            ["taskkill", "/PID", str(int(pid)), "/F"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
            creationflags=_NO_WINDOW,
        )
        log(f"已结束通达信进程 PID={pid}")
        st.pop("tdx_pid", None)
        return 1
    except Exception as e:
        log(f"结束通达信 PID={pid} 失败: {e}")
        return 0


def tdx_slot_reset_allowed(st: dict) -> bool:
    """重启通达信客户端的限流（1 小时内最多 N 次）"""
    now = time.time()
    recent = [float(t) for t in st.get("tdx_restarts", []) if now - float(t) < 3600]
    st["tdx_restarts"] = recent
    return len(recent) < MAX_TDX_RESTARTS_PER_HOUR


# ============================================================
# 端口残留清理
# ============================================================
def port_listener_pids(port: int) -> set:
    """返回占用该端口 LISTENING 的 PID 集合"""
    pids = set()
    try:
        r = subprocess.run(
            ["netstat", "-ano", "-p", "tcp"], capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=10,
            creationflags=_NO_WINDOW,
        )
    except Exception:
        return pids
    for line in (r.stdout or "").splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0].upper() != "TCP":
            continue
        if "LISTENING" not in parts[3].upper():
            continue
        if parts[1].rsplit(":", 1)[-1] != str(port):
            continue
        if parts[-1].isdigit():
            pids.add(int(parts[-1]))
    return pids


def kill_port_listeners(port: int) -> int:
    """干掉占用端口的残留进程（僵尸实例 / 不健康的旧实例）。

    杀之前**校验进程身份**：只杀命令行里确实是 stock_dashboard.py 的进程。
    否则 8765 被别的程序占用时会误杀无关程序（巡检 P2-21）。
    """
    killed = 0
    for pid in port_listener_pids(port):
        cmdline = _process_cmdline(pid)
        if "stock_dashboard.py" not in cmdline:
            log(f"[WARN] PID={pid} 占用端口 {port} 但不是看板进程，跳过"
                f"（命令行: {cmdline[:120]}）")
            continue
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=15, creationflags=_NO_WINDOW)
            log(f"已结束端口 {port} 的残留看板进程 PID={pid}")
            killed += 1
        except Exception as e:
            log(f"结束 PID={pid} 失败: {e}")
    return killed


def request_shutdown(port: int = DASHBOARD_PORT, timeout: float = 15.0) -> bool:
    """请求看板优雅退出（POST /api/shutdown，仅本机）。

    意义：通达信每个 TQ mode 只有一个槽位，持有它的进程被强杀时槽位不会
    释放（实测看板在 mode=2 被 taskkill 后，mode=2 的 init 直接返回
    "返回ID小于0"）——每重启一次看板就烧掉一个槽位，4 个烧光 TQ 就再也
    起不来。优雅退出会走 tdx_client.close()，槽位能正常归还。
    """
    import urllib.request
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/shutdown", data=b"", method="POST"
        )
        # 看板设了 DASHBOARD_TOKEN 的话，/api/* 要带 Bearer —— 不带就 401，
        # 优雅退出会失败 → 退化成强杀 → 漏掉一个 TQ 槽位。
        for k, v in _auth_headers().items():
            req.add_header(k, v)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def stop_dashboard(port: int = DASHBOARD_PORT, wait: int = 45) -> int:
    """停掉看板：先请求优雅退出（归还 TQ 槽位），超时再强杀残留。

    等的是"端口释放"而不是"健康检查失败"——优雅退出时服务循环先停、
    进程随后才真正退出，只看健康检查会以为已经退干净，结果新实例绑不上端口。

    返回被强杀的进程数（0 表示优雅退出成功或本来就没进程）。
    """
    if request_shutdown(port):
        log("[ACTION] 已请求看板优雅退出（归还 TQ 槽位）")
        for _ in range(max(1, wait // 2)):
            if not port_listener_pids(port):
                return 0
            time.sleep(2)
        log("[WARN] 看板优雅退出超时，改为强杀")
        notify_event("dashboard_kill", "⚠️ 看板被强杀",
                     ["优雅退出超时（等待 %ds 端口未释放），已改为强杀" % wait,
                      "强杀可能漏掉一个通达信 TQ 槽位"],
                     level="warn")
    return kill_port_listeners(port)


# ============================================================
# 日志滚动
# ============================================================
def rotate_logs(max_bytes: int = LOG_MAX_BYTES, keep: int = LOG_KEEP) -> list:
    """日志超过阈值就滚动一代：.1 <- .2 <- ...，保留 keep 代

    只处理 stdout/stderr 两个"应急输出"文件；业务日志由看板自己写
    logs/dashboard.log（Python 的 RotatingFileHandler 轮转，close 后再改名，
    Windows 上可行且无空洞）。

    Windows 上被写着的文件不能改名（"Device or resource busy"）。这里
    **不再退化成截断**：看板进程持有的文件句柄偏移量不会因截断回退，
    下一次写入会在文件头补出一整段 NUL 空洞（实测 2.9MB 的 stderr 里
    2.86MB 是空洞），既撑大文件又让 grep 认成二进制。改名失败就只告警，
    交给人工处理。
    """
    rotated = []
    blocked = []
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    for name in ("dashboard.stdout.log", "dashboard.stderr.log"):
        p = LOG_DIR / name
        try:
            if not p.exists() or p.stat().st_size < max_bytes:
                continue
        except Exception:
            continue
        for attempt in range(3):
            try:
                stale = LOG_DIR / f"{name}.{keep}"
                if stale.exists():
                    stale.unlink()
                for i in range(keep - 1, 0, -1):
                    src = LOG_DIR / f"{name}.{i}"
                    if src.exists():
                        src.replace(LOG_DIR / f"{name}.{i + 1}")
                p.replace(LOG_DIR / f"{name}.1")
                rotated.append(name)
                break
            except Exception as e:
                if attempt == 2:
                    blocked.append(f"{name}({e})")
                else:
                    time.sleep(0.5)
    if rotated:
        log(f"日志已滚动: {', '.join(rotated)} (阈值 {max_bytes // 1024 // 1024}MB)")
    if blocked:
        log(f"[WARN] 日志被占用无法改名(不截断, 避免产生空洞): {', '.join(blocked)}")
    return rotated


def check_log_sizes(max_bytes: int = LOG_MAX_BYTES) -> None:
    """看板存活期间也看一眼应急日志大小。

    业务日志由看板自己轮转（logs/dashboard.log），这里只管 stdout/stderr。
    被看板占用时无法改名，也不截断（截断会在文件头留 NUL 空洞），只告警。
    """
    for name in ("dashboard.stdout.log", "dashboard.stderr.log"):
        p = LOG_DIR / name
        try:
            if p.exists() and p.stat().st_size > max_bytes:
                log(f"[WARN] {name} 已达 {p.stat().st_size // 1024 // 1024}MB，"
                    f"被看板占用无法改名（不截断以免产生空洞）")
        except Exception:
            pass


# ============================================================
# 启动
# ============================================================
def start_tdx_client(wait: int = 40):
    """拉起通达信客户端（GUI，弹在当前会话桌面）。进程出现即算成功。

    返回 (ok, pid)：pid 是**新拉起**的那个进程。
    只有自己拉起的进程才允许之后被 kill_tdx_client() 杀掉 ——
    通达信是用户在看盘/下单的软件（巡检 P1-18）。
    """
    exe = TDX_HOME / TDX_PROCESS
    if not exe.exists():
        log(f"通达信不存在: {exe}")
        return False, None
    before = set(tdx_pids())
    try:
        subprocess.Popen(
            ["cmd", "/c", "start", "", str(exe)],
            shell=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd=str(TDX_HOME),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as e:
        log(f"启动通达信失败: {e}")
        return False, None
    for i in range(max(1, wait // 2)):
        time.sleep(2)
        now_pids = set(tdx_pids())
        if now_pids:
            new = now_pids - before
            pid = sorted(new)[0] if new else sorted(now_pids)[0]
            log(f"通达信已启动 (等待 {(i + 1) * 2}s) PID={pid}")
            return True, pid
    log(f"通达信启动超时 ({wait}s)")
    return False, None


def ensure_tdx_logged_in(wait: int = None):
    """通达信每次启动都停在登录框 —— 自动点"登录"并等它进行情界面。

    冷启动时从点登录到进行情界面要 1~8 分钟，所以循环点、循环等
    （tdx_login.login_until_ready），不再"点一次等 45 秒就判超时"。
    这里**不发通知**：是否"需要人工"由调用方在 TQ 探测也失败后统一判定。

    Returns:
        (ok, reason, detail)  reason: ok / timeout / need_human / no_process
    """
    max_wait = TDX_LOGIN_TIMEOUT if wait is None else wait
    deadline = time.time() + max_wait
    detail = ""
    while time.time() < deadline:
        pids = tdx_pids()
        if not pids:
            time.sleep(3)
            continue
        pid = pids[0]
        try:
            state, detail = tdx_login.login_until_ready(pid, max_wait=60)
        except Exception as e:
            log(f"通达信登录处理异常: {e}")
            state, detail = "timeout", "登录处理异常: %s" % e
        if state in ("already", "logged_in"):
            log("通达信已登录" if state == "already" else "已自动点通达信登录，进入行情界面")
            return True, "ok", ""
        if state == "need_human":
            log(f"[WARN] 通达信弹出需要人工处理的对话框：{detail}")
            return False, "need_human", detail
        if pid not in tdx_pids():
            log("[WARN] 通达信进程在登录过程中退出")
            return False, "no_process", "客户端进程在登录过程中退出"
        # timeout：这一分钟没进入行情界面，继续等（直到总时限）
    log(f"[WARN] 自动登录 {max_wait}s 内未进入行情界面。现场：{detail or '无可见对话框'}")
    return False, "timeout", detail or "无可见对话框"


def tdx_tq_ready(timeout: int = 45) -> bool:
    """探 TQ 接口是否就绪。

    必须在独立子进程里探：watchdog 进程不能自己占 TQ 槽位，
    否则会把看板正在用的槽位挤掉。

    mode 必须遍历 [1,2,3,0]（复用 tdx_client._test_tdx_init）：
    通达信每个 mode 只有一个槽位，被占用/耗尽后返回"初始化失败"，
    只试单个 mode 会误报"未就绪"（实测 mode 1/2/3 可被耗尽，
    只剩 mode 0 可用）。
    """
    code = (
        f"import sys; sys.path.insert(0, {str(PROJECT_DIR)!r});"
        "import tdx_client as t;"
        "sys.exit(0 if t._test_tdx_init() else 1)"
    )
    env = os.environ.copy()
    env.setdefault("TDX_HOME", str(TDX_HOME))
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    try:
        r = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(PROJECT_DIR), env=env,
            capture_output=True, text=True,
            encoding="utf-8", errors="replace",
            timeout=timeout,
            creationflags=_NO_WINDOW,
        )
        return r.returncode == 0
    except Exception:
        return False


def wait_for_tdx_ready(timeout: int = TDX_READY_TIMEOUT) -> bool:
    """等 TQ 接口真正就绪。

    重要：通达信登录后 TQ 插件还要几秒才可用。而且看板进程一旦在
    TQ 未就绪时 initialize 失败，进程内状态会被"毒化"，之后永远连不上
    （只能重启进程）。所以拉看板之前必须先探到 TQ 就绪。
    """
    deadline = time.time() + timeout
    attempt = 0
    while time.time() < deadline:
        attempt += 1
        if tdx_tq_ready(timeout=40):
            log(f"TQ 接口已就绪 (探测 {attempt} 次)")
            return True
        time.sleep(5)
    return False


def _dashboard_python() -> str:
    """拉看板用哪个解释器。

    优先 pythonw.exe（无控制台窗口）。计划任务下的 watchdog 自己就是 pythonw，
    sys.executable 已经是它；**人工用 python.exe 跑 --restart 时**，若直接用
    sys.executable 会拉起一个带黑框的看板实例，和 keepalive 拉起的那种不一致
    （而且 restart_dashboard.ps1 原来按 python.exe 找进程，恰恰因此找不到
    keepalive 拉起的实例）。找不到 pythonw 就退回 sys.executable。
    """
    exe = sys.executable or "python"
    if os.path.basename(exe).lower() == "pythonw.exe":
        return exe
    cand = os.path.join(os.path.dirname(exe), "pythonw.exe")
    return cand if os.path.exists(cand) else exe


def start_dashboard(degraded: bool = False) -> None:
    """detach 模式拉起看板 - Windows 必须用 DETACHED_PROCESS + CREATE_NEW_PROCESS_GROUP
    否则父进程退出子进程跟着死。env 对齐 start_dashboard.bat。

    degraded=True：TQ 还没就绪就先拉起来（akshare 兜底）。给看板打上
    DASHBOARD_TDX_DEGRADED=1，让它启动时的"通达信客户端不可用"只写日志、不推飞书
    —— 是否需要人工由看门狗统一判定。
    """
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    rotate_logs()
    env = os.environ.copy()
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("TDX_HOME", str(TDX_HOME))
    env["DASHBOARD_PORT"] = str(DASHBOARD_PORT)
    env.setdefault("DASHBOARD_BIND", "127.0.0.1")
    env.setdefault("TDX_CALL_TIMEOUT", "8")
    if degraded:
        env["DASHBOARD_TDX_DEGRADED"] = "1"
    else:
        env.pop("DASHBOARD_TDX_DEGRADED", None)

    out_fh = open(LOG_DIR / "dashboard.stdout.log", "ab", buffering=0)
    err_fh = open(LOG_DIR / "dashboard.stderr.log", "ab", buffering=0)
    subprocess.Popen(
        [_dashboard_python(), str(DASHBOARD_SCRIPT)],
        cwd=str(PROJECT_DIR),
        env=env,
        stdout=out_fh, stderr=err_fh, stdin=subprocess.DEVNULL,
        creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
        close_fds=True,
    )


def start_dashboard_and_wait(st: dict = None, timeout: int = 90,
                             degraded: bool = False) -> bool:
    """拉起看板并轮询健康检查。

    拉起前在 state 里写"启动中"标记：keepalive 的锁只覆盖自身执行窗口，
    不覆盖"锁释放 → 看板 bind 端口"这段空窗（进程起来要 ~20s）。
    没有这个标记，第二个触发源落进空窗就会误判"看板死了"，
    强杀刚拉起的实例 → 再烧一个 TQ 槽位（巡检 P0-7）。
    """
    if st is not None:
        st["dashboard_starting_at"] = time.time()
        save_state(st)
    start_dashboard(degraded)
    ok = False
    for _ in range(max(1, timeout // 3)):
        time.sleep(3)
        if dashboard_alive(DASHBOARD_PORT):
            health = dashboard_health()
            state = health.get("tdx_health", "?")
            log(f"[OK] 看板已拉起 (port {DASHBOARD_PORT}, tdx_health={state})")
            notify_event("dashboard_started", "✅ 看板已拉起",
                         [f"端口 {DASHBOARD_PORT}", f"TQ 健康状态: {state}",
                          "http://127.0.0.1:%d" % DASHBOARD_PORT],
                         level="ok")
            ok = True
            break
    if not ok:
        log(f"[WARN] 看板已拉起，但 {timeout}s 内健康检查仍未通过 - 查 logs/dashboard.stdout.log")
        notify_event("dashboard_start_unhealthy", "⚠️ 看板拉起后健康检查未通过",
                     [f"{timeout}s 内 /api/health 仍未就绪",
                      "查 logs/dashboard.stdout.log"],
                     level="warn")
    if st is not None and ok:
        # 只有**确认起来了**才清标记；起不来时保留标记 ——
        # 窗口内不重复拉起，避免第二个触发源把刚拉起、还没 bind 端口的实例杀掉
        st.pop("dashboard_starting_at", None)
        save_state(st)
    return ok


def manual_restart(health_wait: int = 150) -> int:
    """人工重启看板（改完代码后用），走和自愈完全相同的 stop/start 路径。

    为什么要做成 watchdog 的一个开关，而不是让外部脚本自己关停+启动：
      1. **锁**：__main__ 已经拿了 msvcrt 文件锁，5 分钟一次的 keepalive 落进来
         会直接 [SKIP]，不会和人工重启抢；
      2. **"启动中"标记**：start_dashboard_and_wait 会写 dashboard_starting_at，
         锁释放后 keepalive 落进启动窗口也不会误判"看板死了"去强杀刚拉起的实例
         （那会烧掉一个 TQ 槽位）；
      3. **停得干净**：stop_dashboard 先 POST /api/shutdown 走 tdx_client.close()
         归还 TQ 槽位，等端口释放，等不到才强杀；
      4. **启动方式一致**：pythonw + watchdog 的 env，和 keepalive 拉起的实例
         完全一样（restart_dashboard.ps1 原来用 start_dashboard.bat，是 python.exe）。

    与自愈的两点差别：
      - **不占重启限流预算**：人工操作不是崩溃循环，记进去会让自愈提前停手；
      - **不碰通达信客户端**：客户端掉了只告警，不顺手拉起/重登。
    """
    st = load_state()
    log("[ACTION] 人工重启看板（--restart，不计入重启限流预算）")

    killed = stop_dashboard()
    if killed:
        log(f"[WARN] 有 {killed} 个残留实例是强杀的，可能漏了 TQ 槽位"
            f"（恢复用: python tools/reset_tq_slot.py）")
        time.sleep(2)

    # 清掉上一轮遗留的"启动中"标记和失败计数，避免把人工重启误读成自愈上下文
    st.pop("dashboard_starting_at", None)
    st["tdx_fail_count"] = 0
    st.pop("needs_tdx_restart", None)
    save_state(st)

    if not tdx_alive():
        log("[WARN] 通达信进程不存在 —— 看板起来后只能走 akshare 兜底")

    if not start_dashboard_and_wait(st, timeout=90):
        log("[FAIL] 看板拉起后端口未就绪（查 logs/dashboard.stdout.log）")
        return 1

    # 端口起来 ≠ TQ 可用：进程起来到首轮拉数完成、tdx_health 变 ok 要 ~70s
    deadline = time.time() + health_wait
    while time.time() < deadline:
        state = dashboard_health().get("tdx_health")
        if state == "ok":
            log("[OK] 人工重启完成，tdx_health=ok")
            return 0
        if state == "fail":
            log(f"[FAIL] 看板已起但 tdx_health={state}（通达信未登录或 TQ 未就绪）")
            return 1
        time.sleep(3)
    log(f"[WARN] 端口已就绪，但 {health_wait}s 内 tdx_health 仍未到 ok")
    return 1


def _uptime_minutes() -> float:
    """系统已运行多少分钟（GetTickCount64，不依赖 psutil）"""
    try:
        import ctypes
        return ctypes.windll.kernel32.GetTickCount64() / 60000.0
    except Exception:
        return -1.0


def handle_degraded(st: dict, tdx_state: str) -> bool:
    """看板是"TQ 未就绪时拉起来的"（降级运行）。返回 True 表示本轮已处理完。

    降级运行期间看板只有 akshare 兜底数据。TQ 好了就重启它重建连接；
    一直不好就等，超过 TQ_DEGRADED_ALERT_SEC 才通知人工。

    2026-12-12 修：原来的实现在 tdx_health=unknown 分支直接把 needs_tdx_restart
    清掉，"TQ 就绪后下一轮会重启看板"从来没生效过。
    """
    if not st.get("needs_tdx_restart"):
        return False
    if not tdx_alive():
        log("[WARN] 看板降级运行中，通达信进程已不在 —— 等看板无响应分支或人工处理")
        return True
    if tdx_state == "busy":
        log("看板降级运行中（扫描中），本轮不探 TQ")
        return True
    if tdx_tq_ready(timeout=40):
        log("[ACTION] TQ 已就绪，重启降级运行的看板以重建 TQ 连接")
        if not restart_budget_ok(st):
            log("[WARN] 重启预算耗尽，本轮不重启，下一轮再试")
            return True
        stop_dashboard()
        time.sleep(2)
        if start_dashboard_and_wait(st):
            record_restart(st)
        st.pop("needs_tdx_restart", None)
        st.pop("tq_degraded_since", None)
        st["tdx_fail_count"] = 0
        save_state(st)
        return True
    since = float(st.get("tq_degraded_since") or 0)
    waited_min = (time.time() - since) / 60 if since else 0
    log(f"[WARN] 看板降级运行中，TQ 仍未就绪（已 {waited_min:.0f} 分钟）")
    if since and time.time() - since > TQ_DEGRADED_ALERT_SEC:
        notify_event("tdx_need_human", "❌ 通达信 TQ 仍未就绪，需要人工",
                     [f"看板已降级运行 {waited_min:.0f} 分钟（只有 akshare 兜底数据）",
                      "自动登录与 TQ 探测都没成功",
                      "请手动打开通达信并登录；登录后看板会自动重启恢复"],
                     level="error", cooldown=NOTIFY_COOLDOWN_SEC)
    return True


# ============================================================
# 主流程
# ============================================================
def sweep_popups() -> None:
    """清一遍通达信 / 指南针的开屏弹窗（tools/popup_guard.py）。

    常驻的 popup_guard（开机自启，每 30 秒一轮）本来就在做这件事；
    这里再调一次是兜底 —— 常驻进程被关掉/没起来时，看门狗每轮仍会清一次。
    失败绝不影响看门狗主流程。
    """
    try:
        import popup_guard
        s = popup_guard.Sweep()
        s.run_once()
    except Exception as e:
        log(f"[WARN] 弹窗清理失败（不影响主流程）: {type(e).__name__}: {e}")


def main() -> int:
    sweep_popups()
    st = load_state()

    # ---- 情况 1: 看板活着 ----
    if dashboard_alive(DASHBOARD_PORT):
        health = dashboard_health()
        tdx_state = health.get("tdx_health")
        if tdx_state == "ok":
            # ⚠️ **tdx_health 是缓存值** —— /api/health 刻意不做实时 TQ 调用
            # （巡检 P1-1：实时探测在扫描期间必然超时 → 误报 fail → 重启风暴）。
            # 代价是：**客户端崩溃后，看板会一直报 ok 直到下一轮刷新失败**。
            # 2026-12-10 实测：客户端死了 20+ 分钟，keepalive 全程以为正常
            # （graph: 11:50 客户端消失，12:00 仍报"看板正常"）。
            # 所以在 ok 分支里**必须单独确认客户端进程还在**。
            if not tdx_alive():
                n = int(st.get("tdx_proc_missing", 0)) + 1
                st["tdx_proc_missing"] = n
                save_state(st)
                log(f"[WARN] 看板报 tdx_health=ok 但通达信进程不存在 "
                    f"(连续 {n}/{TDX_PROC_MISSING_THRESHOLD})")
                notify_event("tdx_proc_gone", "⚠️ 通达信进程已退出",
                             ["看板仍报 tdx_health=ok —— 那是缓存值",
                              f"连续 {n}/{TDX_PROC_MISSING_THRESHOLD} 次检测到进程不存在",
                              "够数后自动拉起客户端并重启看板"],
                             level="warn", cooldown=NOTIFY_COOLDOWN_SEC)
                if n < TDX_PROC_MISSING_THRESHOLD:
                    return 0
                # 够数 —— 拉起客户端 + 重启看板（它的 TQ 连接已经死了）
                st["tdx_proc_missing"] = 0
                save_state(st)
                if not restart_budget_ok(st):
                    log("[WARN] 重启预算耗尽，通达信掉了但不再自动拉起，等人工介入")
                    return 0
                log("[ACTION] 通达信进程丢失，拉起客户端并重启看板")
                ok, pid = start_tdx_client()
                if ok and pid:
                    st["tdx_pid"] = pid
                    save_state(st)
                ensure_tdx_logged_in()
                if wait_for_tdx_ready():
                    log("[OK] 通达信已恢复，重启看板重建 TQ 连接")
                    stop_dashboard()
                    time.sleep(2)
                    if start_dashboard_and_wait(st):
                        record_restart(st)
                        save_state(st)
                else:
                    log("[WARN] 通达信起来但 TQ 未就绪 —— 下一轮 TQ 就绪后重启看板")
                    st["needs_tdx_restart"] = True
                    st["tq_degraded_since"] = time.time()
                    save_state(st)
                return 0
            # 进程正常 → 清掉历史计数
            if st.get("tdx_proc_missing"):
                st["tdx_proc_missing"] = 0
                save_state(st)
            if st.get("tdx_fail_count") or st.get("needs_tdx_restart"):
                st["tdx_fail_count"] = 0
                st.pop("needs_tdx_restart", None)
                st.pop("tq_degraded_since", None)
                save_state(st)
            check_log_sizes()
            log(f"看板正常 (port {DASHBOARD_PORT}, tdx_health=ok)", quiet=True)
            return 0  # 一切正常, 静默

        # busy=正在扫描(连接忙不是坏) / idle=非交易时段 / unknown=还没拉过第一轮
        # —— 这些都不是故障，**不重启**（巡检 P1-1 的配套修复：
        #   之前 /api/health 做实时 TQ 调用，扫描期间必然超时 → 误报 fail
        #   → 连续 3 次后重启看板，这就是重启风暴的根因）
        if tdx_state in ("busy", "idle", "unknown"):
            st["tdx_fail_count"] = 0
            if handle_degraded(st, tdx_state):
                return 0
            save_state(st)
            check_log_sizes()
            log(f"看板正常 (port {DASHBOARD_PORT}, tdx_health={tdx_state})", quiet=True)
            return 0

        if tdx_state is None:
            # 拿不到 tdx_health = tdx_client 模块不可用（TDX_OK=False）。
            # 这不是"进程内 TQ 状态中毒"，重启看板完全无效（巡检 P1-19）——
            # 原来会当成中毒一直重启到限流耗尽，看板全程拿不到 TQ 数据。
            log("[WARN] 看板存活但 /api/health 没有 tdx_health —— "
                "tdx_client 模块可能不可用；重启看板无效，等人工排查")
            return 0

        # 走到这里只剩 tdx_state == "fail"：TQ 真的连不上
        if handle_degraded(st, tdx_state):
            return 0
        if not tdx_logged_in():
            # 通达信没登录 —— 重启看板没用（进程内 TQ 不是问题所在）
            log(f"[WARN] 看板存活但 tdx_health={tdx_state}；通达信未登录，"
                f"请在客户端点一次登录（自动登录已尝试过）")
            return 0

        # 通达信已登录但看板连不上 TQ —— 进程内 TQ 状态中毒，连续 N 次才重启
        st["tdx_fail_count"] = int(st.get("tdx_fail_count", 0)) + 1
        save_state(st)
        log(f"[WARN] 看板存活但 tdx_health={tdx_state} "
            f"(连续 {st['tdx_fail_count']}/{TDX_FAIL_THRESHOLD})")
        notify_event("tdx_health_fail", "⚠️ 看板连不上通达信",
                     [f"TQ 状态: {tdx_state}",
                      f"连续失败 {st['tdx_fail_count']}/{TDX_FAIL_THRESHOLD} 次",
                      "通达信已登录但进程内 TQ 状态可能中毒，够数后自动重启看板"],
                     level="warn", cooldown=NOTIFY_COOLDOWN_SEC)

        if st["tdx_fail_count"] >= TDX_FAIL_THRESHOLD:
            if not restart_budget_ok(st):
                log(f"[WARN] 重启次数超限({RESTART_BURST_WINDOW}s 内 {MAX_RESTARTS_BURST} 次 / 1h 内 {MAX_RESTARTS_PER_HOUR} 次)，放弃自愈，等人工介入")
                notify_event("restart_budget_exhausted", "🛑 自愈已停手，等人工介入",
                             [f"重启次数超限（{RESTART_BURST_WINDOW}s 内 {MAX_RESTARTS_BURST} 次 / 1h 内 {MAX_RESTARTS_PER_HOUR} 次）",
                              "看板不会自动重启了，需要人工介入",
                              "处理完用 --reset-budget 清空预算"],
                             level="error")
                return 0
            # 重启看板前先确认 TQ 槽位还够用：槽位被烧光时重启看板只会
            # 再烧一个（还起不来），此时该做的是重启通达信重置槽位
            if not tdx_tq_ready(timeout=40) and tdx_slot_reset_allowed(st):
                log("[ACTION] TQ 探测失败（疑似 mode 槽位耗尽），先重启通达信重置槽位")
                notify_event("tq_slot_reset", "🔧 重启通达信以重置 TQ 槽位",
                             ["TQ 探测失败，疑似 mode 槽位耗尽",
                              "重启通达信客户端重置槽位（不动看板）"],
                             level="warn")
                kill_tdx_client(st)
                time.sleep(3)
                ok, pid = start_tdx_client()
                if ok and pid:
                    st["tdx_pid"] = pid
                ensure_tdx_logged_in()
                st.setdefault("tdx_restarts", []).append(time.time())
                save_state(st)
                wait_for_tdx_ready()
            log("[ACTION] TQ 连续异常，重启看板进程")
            notify_event("dashboard_restart_tq", "🔄 看板因 TQ 异常被重启",
                         [f"TQ 连续异常 {TDX_FAIL_THRESHOLD} 次",
                          "重启看板进程以恢复 TQ 连接（优雅退出，槽位能归还）"],
                         level="warn")
            stop_dashboard()
            record_restart(st)
            st["tdx_fail_count"] = 0
            save_state(st)
            time.sleep(2)
            start_dashboard_and_wait(st)
        return 0

    # ---- 情况 2: 看板没响应 ----
    # 但要排除"上一轮刚拉起、还在启动窗口内"的情况：
    # 看板进程起来到 bind 端口要 ~20s，这个窗口里第二次触发会误判"看板死了"
    # → 强杀刚拉起的实例 → **再烧一个 TQ 槽位**（巡检 P0-7）。
    # 启动窗口由 state 里的 dashboard_starting_at 记录。
    starting_at = float(st.get("dashboard_starting_at") or 0)
    if starting_at:
        elapsed = time.time() - starting_at
        if elapsed < DASHBOARD_STARTING_WINDOW:
            log(f"看板正在启动中（{int(DASHBOARD_STARTING_WINDOW - elapsed)}s 后再判定），"
                f"本次不重复拉起")
            return 0
        st.pop("dashboard_starting_at", None)
        save_state(st)

    log(f"看板({DASHBOARD_PORT}) 未响应")

    # **限流检查必须在所有破坏性动作之前**（巡检 P2-18）：
    # 原来它排在"杀通达信 + 自动重登 + 重拉通达信"之后，
    # 超限时通达信已经白重启一次，而看板反而再也不会被拉起。
    if not restart_budget_ok(st):
        log(f"[WARN] 重启次数超限({RESTART_BURST_WINDOW}s 内 {MAX_RESTARTS_BURST} 次 / 1h 内 {MAX_RESTARTS_PER_HOUR} 次)，放弃拉起，等人工介入")
        notify_event("budget_exhausted_no_start", "🛑 看板未被拉起，等人工介入",
                     [f"重启次数超限（{RESTART_BURST_WINDOW}s 内 {MAX_RESTARTS_BURST} 次 / 1h 内 {MAX_RESTARTS_PER_HOUR} 次）",
                      "看板已无响应且不会自动拉起，需要人工介入",
                      "处理完用 --reset-budget 清空预算"],
                     level="error")
        return 0

    # 端口上可能还挂着不健康的僵尸实例，先清掉（活着就优雅退，退不掉再强杀）
    if stop_dashboard():
        time.sleep(2)

    if not tdx_alive():
        log("通达信未运行，尝试拉起")
        ok, pid = start_tdx_client()
        if ok and pid:
            st["tdx_pid"] = pid
            save_state(st)

    # 通达信每次启动都停在登录框 —— 自动登录（循环点、循环等，冷启动要 1~8 分钟）
    login_ok, login_reason, login_detail = ensure_tdx_logged_in()

    # 拉看板之前先探 TQ 是否就绪 —— 否则看板第一次 init 失败会把进程内 TQ 状态毒化。
    # 登录已经确定要人工（弹了要密码/验证码的框）就不用再干等 5 分钟。
    tq_ok = wait_for_tdx_ready(
        timeout=60 if login_reason == "need_human" else TDX_READY_TIMEOUT)
    if not tq_ok and login_ok and tdx_slot_reset_allowed(st):
        # 通达信已登录但 TQ 探测失败 —— 大概率是 mode 槽位被烧光
        # （看板被强杀会漏掉槽位，每重启一次看板烧一个，4 个烧光 TQ 就再也起不来）
        # 只有重启通达信客户端才能重置槽位
        log("[ACTION] 通达信已登录但 TQ 探测失败，判定为 mode 槽位耗尽，"
            "重启通达信客户端重置槽位")
        kill_tdx_client(st)
        time.sleep(3)
        ok, pid = start_tdx_client()
        if ok and pid:
            st["tdx_pid"] = pid
        ensure_tdx_logged_in()
        st.setdefault("tdx_restarts", []).append(time.time())
        save_state(st)
        tq_ok = wait_for_tdx_ready()

    if tq_ok:
        st.pop("needs_tdx_restart", None)
        st.pop("tq_degraded_since", None)
        save_state(st)
    else:
        # 降级拉起：看板先走 akshare 兜底，不推"通达信不可用"（由看门狗统一判定）。
        # TQ 就绪后 handle_degraded() 会在下一轮重启看板重建连接。
        st["needs_tdx_restart"] = True
        st["tq_degraded_since"] = time.time()
        save_state(st)
        log("[WARN] TQ 未就绪 —— 看板降级运行（akshare 兜底）；"
            "TQ 就绪后下一轮会重启看板")
        reason_text = {
            "need_human": "客户端弹出了需要人工处理的对话框",
            "timeout": "点了登录但一直没能进入行情界面",
            "no_process": "客户端进程没起来",
        }.get(login_reason, login_reason)
        notify_event("tdx_need_human", "❌ 通达信未就绪，需要人工登录",
                     [f"自动登录：{reason_text}",
                      f"客户端弹窗：{login_detail or '无'}",
                      "TQ 探测也没成功",
                      "看板已降级运行（只有 akshare 兜底数据），通达信恢复后会自动重启恢复",
                      "请手动打开通达信并登录"],
                     level="error", cooldown=NOTIFY_COOLDOWN_SEC)

    started = start_dashboard_and_wait(st, degraded=not tq_ok)
    if started:
        record_restart(st)
        save_state(st)
    else:
        # 拉起失败（端口被占/启动异常）**不**占重启预算 ——
        # 失败的尝试不该把预算吃光，否则看板彻底无人拉起（巡检 P3）
        log("[WARN] 拉起未成功，不计入重启限流预算")
    return 0


if __name__ == "__main__":
    # 运维开关：--reset-budget 清空重启限流计数。
    # 人工重启（调试/升级）也会被记进崩溃自愈的预算里，连续几次之后
    # keepalive 就会以为在崩溃循环而拒绝拉起 —— 人工介入后用它解锁。
    #
    # 注意：必须**先拿锁再改状态**（巡检 P2-19/P3）—— 原来在拿锁之前写，
    # 会和正在运行的实例互相覆盖 state。
    if not acquire_lock():
        # 人工 --restart 时锁被占（keepalive 正在跑）必须让调用方知道 ——
        # 否则 restart_dashboard.ps1 会把"什么都没做"当成重启成功。
        if "--restart" in sys.argv:
            sys.stderr.write("[SKIP] 另一个 watchdog 实例正在运行（keepalive 正在跑），"
                             "本次人工重启未执行，稍后重试\n")
            sys.exit(3)
        sys.exit(0)
    try:
        if "--reset-budget" in sys.argv:
            st = load_state()
            # _state_broken 必须一起清：它是"状态文件与备份都损坏"时
            # load_state() 打下的标记，restart_budget_ok() 见到就一律拒绝。
            # 漏清的话 save_state() 会把这个标记原样写回一个**合法**的 JSON，
            # 下次 load_state() 读到合法 JSON 就直接返回它 —— 标记还在，
            # 预算永远锁死，人工逃生命令本身失效。
            was_broken = st.pop("_state_broken", False)
            st["restarts"] = []
            st["tdx_restarts"] = []
            st["tdx_fail_count"] = 0
            st.pop("needs_tdx_restart", None)
            st.pop("dashboard_starting_at", None)
            save_state(st)
            log("[ACTION] 重启限流计数已清空"
                + ("（含损坏状态标记 _state_broken）" if was_broken else ""))
        if "--restart" in sys.argv:
            # 人工重启：走自愈同款 stop/start，但锁 + 启动中标记都在手里，
            # 且不占重启预算、不碰通达信客户端（详见 manual_restart）。
            sys.exit(manual_restart())
        if "--boot" in sys.argv:
            # 登录自启：先等桌面和网络就绪，再走与 keepalive 完全相同的恢复流程。
            # 锁已经拿在手里 —— 这段等待期间 keepalive 落进来会直接 [SKIP]。
            log(f"[BOOT] 登录自启，{BOOT_DELAY}s 后开始恢复"
                f"（系统已运行 {_uptime_minutes():.0f} 分钟）")
            time.sleep(BOOT_DELAY)
        sys.exit(main())
    finally:
        # watchdog 是一次性进程 —— 不 flush 的话，队列里的飞书通知
        # 会随守护线程一起被干掉，永远发不出去
        flush_notifications(15.0)
        release_lock()
