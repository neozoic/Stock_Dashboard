"""
TdxQuant 客户端包装模块
=======================

统一封装通达信 TdxQuant 的常用数据接口，解决以下问题：
  1. DLL 路径非默认位置（必须显式传 dll_path）
  2. 需要把 C:\\new_tdx64 加入 PATH（兄弟 DLL 依赖）
  3. Python 3.13 因版本号检测失败，必须使用 3.12
  4. tqcenter 没有自动重连，连接断了调用会卡死
  5. 资金流字段（Zjl/ZAFPre*）需要格式化成我们看板能直接用的形态

提供的方法：
  - init()                    初始化（幂等）
  - health_check()            健康检查（拿一只股票快照验证）
  - get_a_share_list()        拿沪深 A 股全量列表
  - get_sectors()             拿所有板块列表
  - get_sector_stocks(code)   拿板块成分股
  - get_snapshot(code)        单股快照（标准化字段名）
  - get_fund_flow(code)       单股资金流（主力净流入、撤单、封单、多周期涨幅）
  - get_minute_bars(codes, period='1m')
                             K线/分时数据（get_market_data 封装，读本地已下载数据）
  - get_formula_indicator(formula, arg, stock_code=...)
                             内置公式指标（formula_zb 封装，白名单 MA/KDJ/MACD/...）
  - send_warn_signals(...)    推送预警信号到 TQ 策略信号窗口（send_warn 封装）
  - batch_snapshot(codes, callback, max_workers=8)
                             批量快照（线程池并发，断线自动重试）

使用方式：
    from tdx_client import init, get_snapshot, batch_snapshot, get_fund_flow
    init()
    snap = get_snapshot('600519.SH')
    flows = batch_snapshot(['600519.SH', '000001.SZ', ...])
"""

from __future__ import annotations

import os
import re
import sys
import time
import logging
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List, Optional

# === 必须在 import tqcenter 之前设置 PATH，否则 LoadLibrary 失败 ===
# 路径可通过 TDX_HOME / TDX_EXE_NAME 环境变量覆盖，便于迁移主机。
TDX_HOME = os.environ.get("TDX_HOME", r"C:\new_tdx64")
TDX_PYPLUGINS = os.path.join(TDX_HOME, "PYPlugins")
TDX_EXE_NAME = os.environ.get("TDX_EXE_NAME", "TdxW.exe")
# 白名单校验：TDX_EXE_NAME 会被拼进 PowerShell 命令串，只允许字母/数字/_/.
if not re.fullmatch(r"[\w.]+", TDX_EXE_NAME):
    raise ValueError(f"TDX_EXE_NAME 含非法字符（仅允许 [\\w.]+）: {TDX_EXE_NAME!r}")
_TDX_EXE = os.path.join(TDX_HOME, TDX_EXE_NAME)
_TDX_DLL = os.path.join(TDX_PYPLUGINS, "TPythClient.dll")

# 通达信客户端进程名（用于 ensure_tdx_running 检查）
_TDX_PROCESS_NAMES = (TDX_EXE_NAME,)

# run_mode: 0=本地策略(默认), 1=远程/同进程多策略。通达信客户端默认 mode=0 槽位有限，
# 多次初始化后会被拒（"返回ID小于0"）。mode=1 槽位更宽松，init() 里会强制设 mode=1。

# ============================================================
# run_mode 槽位归属 —— 全项目唯一的分配表
# ============================================================
# 通达信每个 run_mode 只有**一个**槽位；持有它的进程被强杀时槽位不归还，
# 4 个槽位烧光后 TQ 再也起不来（2026-11-22 巡检 P0-1）。
#
#   mode 0 —— 用户自己的手动策略。**任何代码路径都不得尝试。**
#   mode 1 —— 看板主进程（tdx_client）
#   mode 2 —— 空闲槽，仅作为各方共同的备用
#   mode 3 —— 选股计划任务（tools/selection/tq_formula.py）
#
# 历史上三方的回退链互相包含了对方的专属槽位
# （tdx_client [1,2,3,0] / alert_monitor [2,3,1,0] / tq_formula (2,3,1)），
# 而看板是常驻、选股任务 15:30 跑，两者时间上必然重叠 → 谁先跑谁抢对方的槽，
# 把"槽位纪律"从约定降级成了运气。回退现在只允许在**自己的槽 + 空闲槽**之间。
MODE_USER_MANUAL = 0
MODE_DASHBOARD = 1
MODE_SPARE = 2
MODE_SELECTION = 3

# 看板的回退链：绝不碰 mode 0（用户）和 mode 3（选股任务）
_MODE_CHAIN = (MODE_DASHBOARD, MODE_SPARE)

if sys.platform == "win32":
    # 让 Windows 能找到兄弟 DLL（tdxrpc64.dll 等）
    for d in (TDX_HOME, TDX_PYPLUGINS):
        # split 后精确比较，避免子串误判（如 C:\new_tdx64 匹配 C:\new_tdx64_bak）
        if d not in os.environ.get("PATH", "").split(os.pathsep):
            os.environ["PATH"] = d + ";" + os.environ.get("PATH", "")
    try:
        # Python 3.8+ 推荐方式
        os.add_dll_directory(TDX_HOME)
        os.add_dll_directory(TDX_PYPLUGINS)
    except (AttributeError, OSError):
        pass

# === 加载 tqcenter ===
# 历史要求 Python 3.12；3.13 因 tqcenter 版本号检测会触发问题。
# 这里放宽到 3.11–3.13 区间，向后兼容 3.13+；若有问题会在 health_check 中体现。
try:
    import tqcenter
    from tqcenter import tq
except ImportError as e:
    py_major_minor = sys.version_info[:2]
    raise ImportError(
        f"tqcenter 未安装。当前 Python {py_major_minor[0]}.{py_major_minor[1]}；"
        f"请确认 pip install tqcenter 已安装且 PATH 含 {TDX_HOME}。原始错误: {e}"
    )

# Monkey patch: tqcenter 在很多地方会调 cls.close() 把连接关掉，
# 这会导致 _initialized 翻成 False、下次调用又触发重连循环。
# 我们包装一个"安全的 close"：tqcenter 内部被动触发的 close 一律吞掉；
# 真正需要关闭的地方（init / close / _test_tdx_init）直接调 _original_close() 显式绕过。
_original_close = tq.close

def _safe_close():
    """安全的 close — 吞掉 tqcenter 内部被动触发的 close，保持连接复用。

    主动关闭不要走这里，直接调 _original_close()。
    """
    logger.debug("swallow tqcenter internal close()")

tq.close = _safe_close

logger = logging.getLogger("tdx_client")

# === 初始化状态 ===
_init_lock = threading.Lock()
_initialized = False
_last_init_time = 0.0
_REINIT_INTERVAL = 300  # 5 分钟无活动自动重连一次，避免长期挂载导致句柄僵死

# 在途 TQ 调用计数。
# 通达信客户端与 Python 侧通过共享内存通信：对**活跃连接**调 CloseConnect 时，
# 客户端写回缓冲区会命中已失效的句柄 → TdxW.exe 访问冲突崩溃
# （2026-11-22 实测 Windows 事件 ID 1000，异常码 0xc0000005，10:00:57）。
# 因此重建连接前必须确认没有在途调用。
_inflight = 0
_inflight_lock = threading.Lock()

# 连接世代号：每次成功建立 TQ 连接 +1。
# 用途：告警模块据此判断"DLL 侧的订阅是不是随连接重建丢了"——
# 通达信的实时订阅绑在连接上，连接一重建订阅就没了，
# 而 tq.run_id 在重连前后不变（实测都是 1），没法用它判断（巡检 P0-8）。
_conn_generation = 0


def get_connection_generation() -> int:
    """当前 TQ 连接世代号（连接重建后 +1）"""
    return _conn_generation


def _inflight_enter() -> None:
    global _inflight
    with _inflight_lock:
        _inflight += 1


def _inflight_exit() -> None:
    global _inflight
    with _inflight_lock:
        if _inflight > 0:
            _inflight -= 1


def _inflight_count() -> int:
    with _inflight_lock:
        return _inflight


def _wait_inflight_drain(timeout: float = 5.0) -> bool:
    """等在途 TQ 调用归零。返回 True=已归零，可以安全重建连接。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _inflight_count() == 0:
            return True
        time.sleep(0.1)
    return _inflight_count() == 0


# ============================================================
# TQ 优先锁
# ============================================================
# 看板主拉数 和 告警兜底扫描 用的是同一条 TQ 连接。告警扫描每分钟打 ~5000 次
# TQ 调用, 会把看板自己的拉数饿死 → 拉数失败 → 健康缓存变 fail →
# keepalive 连续 3 次误判 → 重启看板（2026-11-23 01:00 实测发生，交易时段）。
# 这里给"看板主拉数"优先权: 扫描拿不到锁就跳过本轮, 不跟看板抢连接。
TQ_BUSY_LOCK = threading.Lock()


def acquire_tq(priority: bool = True, timeout: float = 0.0) -> bool:
    """占用 TQ。

    priority=True  → 等最多 timeout 秒（看板主拉数用）
    priority=False → 拿不到就立刻返回 False（告警扫描用，让路给看板）
    """
    if priority:
        return TQ_BUSY_LOCK.acquire(timeout=timeout) if timeout > 0 else TQ_BUSY_LOCK.acquire()
    return TQ_BUSY_LOCK.acquire(blocking=False)


def release_tq() -> None:
    try:
        TQ_BUSY_LOCK.release()
    except RuntimeError:
        pass


def tq_busy() -> bool:
    """TQ 当前是否被占用（用于区分"连接忙"与"连接坏"）"""
    locked = TQ_BUSY_LOCK.locked()
    return locked or _inflight_count() > 0


def tq_connected() -> bool:
    """TQ 连接**是否真的活着**（读 tqcenter 的真实标志）。

    ⚠️ 不用本模块的 `_initialized`：超时路径会把它置 False，
    而真实连接还活着（这正是槽位泄漏的来源，见 `init()` 里的注释）。

    用途：区分「连不上通达信」（真故障，要重启/重置槽位）和
    「连着但这一轮没取到数据」（**不是故障**，akshare 兜底即可）。
    2026-12-09 的飞书误报「看板连不上通达信」就是后者被当成了前者。
    """
    try:
        from tqcenter import tq
        return bool(getattr(tq, "_initialized", False))
    except Exception:
        return False


def _check_tdx_process_alive() -> Optional[bool]:
    """
    检查通达信客户端进程是否在运行。
    用 PowerShell 查询（兼容中文系统 + Windows 编码问题）。

    Returns:
        True=至少有一个 TdxW.exe 进程在跑
        False=确认没在跑
        None=检查失败（未知），调用处应跳过启动、只做 deep_check
    """
    try:
        import subprocess
        # 用 PowerShell 查，避免 tasklist 的 stdout 编码问题
        # Get-Process -Name <进程名> 抛异常=没找到；返回数组=找到
        proc_name = os.path.splitext(TDX_EXE_NAME)[0]
        ps_cmd = (
            f"$p = Get-Process -Name {proc_name} -ErrorAction SilentlyContinue; "
            "if ($p) { 'FOUND:' + $p.Count } else { 'NONE' }"
        )
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True, text=True, timeout=10,
            encoding="utf-8", errors="ignore",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        result = (out.stdout or "").strip()
        return result.startswith("FOUND:")
    except Exception as e:
        logger.warning("检查通达信进程失败（按未知处理，不触发启动）: %s", e)
        return None


def _start_tdx_client() -> bool:
    """
    启动通达信客户端（如果未运行）。
    通过 cmd start 异步启动 TdxW.exe，不阻塞。

    Returns:
        True=启动成功（或已在运行），False=启动失败
    """
    import subprocess
    import time
    alive = _check_tdx_process_alive()
    if alive is True:
        return True
    if alive is None:
        # 检查失败（PowerShell 超时等）：不贸然再起一个实例，交给调用方的 deep_check 判断
        logger.warning("进程检查失败（未知），跳过启动，由后续健康检查确认")
        return True

    logger.info("通达信客户端未运行，尝试启动: %s", _TDX_EXE)
    try:
        # 用 cmd start 启动（不阻塞）
        subprocess.Popen(
            ["cmd", "/c", "start", "", _TDX_EXE],
            shell=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as e:
        logger.error("启动通达信失败: %s", e)
        return False

    # 等客户端起来（最长 30 秒）
    for i in range(30):
        time.sleep(1)
        if _check_tdx_process_alive():
            logger.info("通达信客户端已启动 (等待 %ds)", i + 1)
            # 再多等几秒让它完成登录/TQ 模块初始化
            time.sleep(5)
            return True

    logger.error("通达信客户端启动超时 (30s)")
    return False


def _test_tdx_init() -> bool:
    """
    深层健康检查：tqcenter 能成功初始化 + 拿到快照。
    解决"客户端进程在但 TQ 模块没启用/没登录"的盲区。

    Returns:
        True=TQ 模块可用
    """
    try:
        import tqcenter
        # 动态试 mode（不能用 mode=5，通达信没那么多 slot）
        import sys as _sys
        _sys_argv_orig = list(_sys.argv)
        try:
            ok = False
            for try_mode in _MODE_CHAIN:
                _sys.argv = [_sys_argv_orig[0]] + ['--run_tdx', str(try_mode)]
                # tqcenter.tq.initialize 在已初始化时是 no-op —— 如果看板已经连着，
                # 这里复用的就是看板那条连接，此时**绝不能** close，
                # 否则会把看板正在用的连接关掉（之后 5 分钟所有 TQ 调用抛 RuntimeError）。
                # 只有"自己新建的连接"才允许在探针结束时归还槽位。
                self_opened = False
                try:
                    was_connected = bool(getattr(tqcenter.tq, "_initialized", False))
                    tqcenter.tq.initialize(_TDX_EXE, dll_path=_TDX_DLL)
                    self_opened = not was_connected
                    snap = tqcenter.tq.get_market_snapshot("600519.SH")
                    ok = bool(snap and "Now" in snap)
                    if ok:
                        break
                except Exception:
                    time.sleep(0.2)
                    ok = False
                    continue
                finally:
                    # 归还槽位必须放在 finally：异常路径跳过 close 会永久烧掉一个
                    # mode 槽位（一次探针最多能连烧 4 个，槽位耗尽后 TQ 再也起不来）
                    if self_opened:
                        try:
                            _original_close()  # 显式绕过 _safe_close 的吞掉逻辑
                        except Exception:
                            pass
            return ok
        finally:
            _sys.argv = _sys_argv_orig
    except Exception as e:
        logger.debug("_test_tdx_init 失败: %s", e)
        return False


def ensure_tdx_running(notify_callback=None, deep_check: bool = True) -> bool:
    """
    确保通达信客户端在运行 + TQ 模块可用，未运行则尝试启动。

    Args:
        notify_callback: 可选回调，签名 fn(message: str) -> None
                         当通达信不可用时调用，用于发飞书预警等
        deep_check: True=做深层健康检查（init + 拿快照）；False=只查进程

    Returns:
        True=通达信客户端可用（已在跑或刚启动 + TQ 模块 OK）
        False=通达信客户端不可用（启动失败或路径错 或 TQ 未启）
    """
    # 第一关：进程在不在
    if not _check_tdx_process_alive():
        if not _start_tdx_client():
            _fire_notify(notify_callback, "客户端启动失败")
            return False

    # 第二关（默认启用）：TQ 模块能不能正常用
    if deep_check and not _test_tdx_init():
        _fire_notify(
            notify_callback,
            "客户端进程在但 TQ 量化模块不可用\n"
            "  请在通达信客户端里：\n"
            "  1. 登录（行情账号）\n"
            "  2. 启用「量化」模块（通常在顶部菜单或设置里）\n"
            "  3. 重启客户端后再试",
        )
        return False

    return True


def _fire_notify(notify_callback, reason: str):
    """统一的预警触发逻辑"""
    msg = (
        "⚠️ 通达信客户端不可用\n"
        f"  原因: {reason}\n"
        f"  路径: {_TDX_EXE}\n"
        "  请手动启动客户端（带 TQ 量化功能），否则数据源将不可用\n"
        "  启动成功后会通过 cron 通知恢复"
    )
    logger.error(msg)
    if notify_callback:
        try:
            notify_callback(msg)
        except Exception as e:
            logger.error("通知回调失败: %s", e)


def init(force: bool = False, auto_start: bool = True) -> bool:
    """
    初始化/重新初始化 TdxQuant 连接。

    Args:
        force: True=强制重连（即使已初始化）
        auto_start: True=自动启动通达信客户端（如果未运行）

    Returns:
        True=成功，False=失败
    """
    global _initialized, _last_init_time

    with _init_lock:
        now = time.time()

        # 已初始化且在窗口内，不重连
        if _initialized and not force and (now - _last_init_time) < _REINIT_INTERVAL:
            return True

        # 前置守卫：确保通达信客户端在跑（None=检查失败，跳过启动，交给后续初始化报错）
        if auto_start and _check_tdx_process_alive() is False:
            if not _start_tdx_client():
                logger.error("通达信客户端启动失败，初始化中止")
                _initialized = False
                return False

        # 先释放旧连接（显式绕过 _safe_close 的吞掉逻辑）。
        # 判据用 tqcenter 自己的"真实连接"标志，而不是本模块的 _initialized ——
        # 超时路径会把 _initialized 置 False，但真实连接还活着（这正是槽位泄漏的来源）。
        real_open = bool(getattr(tq, "_initialized", False))
        if real_open and not force:
            # **已有可用连接就复用，不要关掉重开**：
            #   ① 关掉重开白烧一个 TQ mode 槽位；
            #   ② 更要命的是会把**已经注册在这条连接上的实时订阅**作废 ——
            #      告警线程刚订阅完，主拉数这边再 init 一次，订阅就掉了
            #      （2026-11-23 01:18 实测：订阅成功后立刻"连接已重建"→ 重订阅失败）
            _initialized = True
            _last_init_time = now
            logger.info("复用已有 TdxQuant 连接 (mode=%s, run_id=%s)",
                        getattr(tq, "run_mode", "?"), getattr(tq, "run_id", "?"))
            return True
        if real_open or _initialized:
            # 只有在没有在途 TQ 调用时才能关：对活跃连接 CloseConnect 会让通达信
            # 客户端写回共享内存时命中失效句柄 → TdxW.exe 访问冲突崩溃
            # （2026-11-22 实测 Event ID 1000 / 0xc0000005），也会打断告警订阅。
            if not _wait_inflight_drain(timeout=5.0):
                logger.warning(
                    "仍有 %d 个在途 TQ 调用，跳过本次连接重建"
                    "（对活跃连接 CloseConnect 会让通达信客户端崩溃）",
                    _inflight_count(),
                )
                return True  # 旧连接还活着，继续用
            try:
                _original_close()  # 显式绕过 _safe_close 的吞掉逻辑
            except Exception:
                pass
        _initialized = False

        # 强制 run_mode=1 或更高（mode=0 在反复初始化后会被通达信拒绝，
        # 通达信对每个 mode 槽位有限制，多次断开后需要切换 mode）
        # 尝试一组 run_mode 找可用槽位
        import sys as _sys
        _sys_argv_orig = list(_sys.argv)

        try:
            last_err = None
            for try_mode in _MODE_CHAIN:  # 只在自己的槽和空闲槽之间回退
                try:
                    _sys.argv = [_sys_argv_orig[0]] + ['--run_tdx', str(try_mode)]
                    # 这里不再 CloseConnect：旧连接已在循环前统一释放过一次。
                    # 重复关闭同一个句柄正是客户端崩溃的直接原因；
                    # 而 initialize 失败的 mode 也不能关 —— 那种失败是"槽位被别人占着"
                    # （返回ID小于0），关它等于关掉别人的连接。
                    time.sleep(0.3)
                    tq.initialize(_TDX_EXE, dll_path=_TDX_DLL)
                    _initialized = True
                    global _conn_generation
                    _conn_generation += 1
                    _last_init_time = now
                    logger.info("TdxQuant 初始化成功 (mode=%s, run_id=%s)", tq.run_mode, tq.run_id)
                    return True
                except Exception as e:
                    last_err = e
                    logger.debug("run_mode=%s 失败: %s", try_mode, e)
                    continue
            raise last_err or RuntimeError("所有 run_mode 都不可用")
        except Exception as e:
            logger.error("TdxQuant 初始化失败: %s", e)
            _initialized = False
            return False
        finally:
            _sys.argv = _sys_argv_orig


def health_check(timeout: float = 6.0) -> bool:
    """
    健康检查：拿一只股票快照，能成功返回 Now 字段说明连接可用。

    必须是**有超时**的：TQ 半死时裸调用会永久卡住调用线程，
    而后台拉数线程正持有 FETCH_LOCK —— 看板数据会永久停更
    （2026-11-22 巡检 P1-5）。

    超时**不**把连接标记为失效：全市场扫描期间 TQ 只是忙，不是坏了。
    只有真正抛异常才标记失效（连接确实坏了，需要重建）。
    """
    global _initialized
    if not _initialized and not init():
        return False
    box = {}

    def runner():
        _inflight_enter()
        try:
            box["v"] = tq.get_market_snapshot("600519.SH")
        except Exception as e:
            box["e"] = e
        finally:
            _inflight_exit()

    th = threading.Thread(target=runner, daemon=True)
    th.start()
    th.join(timeout)
    if th.is_alive():
        # 超时线程还在 DLL 里跑，连接处于"忙"而非"坏"状态 —— 不污染连接标志
        logger.warning("健康检查超时（%.1fs），连接可能正忙（不改变连接状态）", timeout)
        return False
    if "e" in box:
        logger.warning("健康检查失败: %s", box["e"])
        _initialized = False
        return False
    return bool(box.get("v") and "Now" in box["v"])


def _ensure_ready() -> None:
    """调用前确保连接可用，失败自动重连一次。"""
    if not _initialized:
        init()
        return
    # 这里**不再**做周期性强制重连。
    # 原来的 "每 300s init(force=True)" 会：
    #   ① 对活跃连接 CloseConnect → 通达信客户端崩溃（实测 0xc0000005）；
    #   ② 重建连接 → DLL 侧订阅随之消失 → 实时异动静默失效。
    # 现在改成"按需重建"：连接真出问题时由 health_check 捕获异常把
    # _initialized 置 False，下一次调用走 init() 重建（init 内部会先等在途调用归零）。
    return


# ============================================================
# 调用超时：tqcenter 阻塞时不能让 fetch_once 卡死
# ============================================================
TDX_CALL_TIMEOUT = float(os.environ.get("TDX_CALL_TIMEOUT", "8"))  # 秒


def _call_with_timeout(func, *args, timeout=None, default=None, label="", **kwargs):
    """在独立线程中调用 func，超时返回 default。

    *args/**kwargs 透传给 func:支持像 get_stock_list(market="5", list_type=1) 这类
    带关键字参数的 TdxQuant 调用。
    """
    if timeout is None:
        timeout = TDX_CALL_TIMEOUT
    box = {}

    def runner():
        # 计入"在途调用"：超时后线程仍在 DLL 里跑，重建连接时必须避开它
        _inflight_enter()
        try:
            box["value"] = func(*args, **kwargs)
        except Exception as e:
            box["error"] = e
        finally:
            box["done"] = True
            _inflight_exit()

    th = threading.Thread(target=runner, daemon=True)
    th.start()
    th.join(timeout)
    if not box.get("done"):
        logger.warning("%s 超时（%.1fs），返回默认 %s", label or func.__name__, timeout, default)
        # 注意：这里**不**把 _initialized 置 False。
        #   ① 超时通常意味着"TQ 忙"（全市场扫描期间），不是连接坏了；
        #   ② 置 False 会触发 init(force=True) 重建连接 —— 而超时线程还没退，
        #      重建正是让通达信客户端崩溃的动作。
        # 真正坏掉的连接由 health_check() 捕获异常后标记失效。
        # 已知限制：超时的 daemon 线程无法强杀，会泄漏到进程结束。
        return default
    if "error" in box:
        logger.debug("%s 异常: %s", label or func.__name__, box["error"])
        return default
    return box.get("value")


# ============================================================
# 股票 / 板块列表
# ============================================================

_A_SHARE_CACHE: Optional[List[Dict]] = None        # 只有 TDX 的结果
_A_SHARE_CACHE_TS = 0.0
_A_SHARE_CACHE_TTL = 3600  # 1 小时
# akshare 兜底单独一份缓存，TTL 很短 —— 兜底结果**绝不能**写进 TDX 缓存。
# 写进同一个缓存的话，接下来 1 小时都直接命中兜底数据，
# 通达信就算已经恢复也不会被感知，「登录失败」被伪装成「一切正常」。
_A_SHARE_FALLBACK: Optional[List[Dict]] = None
_A_SHARE_FALLBACK_TS = 0.0
_A_SHARE_FALLBACK_TTL = 300  # 5 分钟后就重试 TDX
_A_SHARE_SOURCE = "none"     # none / tdx / akshare —— 给 /api/health 展示用
_A_SHARE_LOCK = threading.Lock()   # 缓存读写（TDX 与 akshare 两条路都可能写）


def get_a_share_source() -> str:
    """当前 A 股列表的数据来源：none / tdx / akshare。

    通达信没登录时列表来自新浪兜底，页面数据"看起来正常"但来源不同 ——
    调用方（/api/health、前端降级提示）需要能分辨。
    """
    return _A_SHARE_SOURCE


def get_a_share_list(refresh: bool = False) -> List[Dict]:
    """
    获取沪深 A 股全量列表。
    返回: [{'Code': '000001.SZ', 'Name': '平安银行'}, ...]
    TDX 结果缓存 1 小时；TDX 不可用时回退 akshare 新浪快照（单独缓存 5 分钟，
    之后会重新尝试 TDX）。
    """
    global _A_SHARE_CACHE, _A_SHARE_CACHE_TS
    global _A_SHARE_FALLBACK, _A_SHARE_FALLBACK_TS, _A_SHARE_SOURCE

    now = time.time()
    with _A_SHARE_LOCK:
        if not refresh and _A_SHARE_CACHE and (now - _A_SHARE_CACHE_TS) < _A_SHARE_CACHE_TTL:
            return _A_SHARE_CACHE

    _ensure_ready()
    try:
        # market='5' 是沪深京 A 股（实测 5533 只）
        sl = _call_with_timeout(tq.get_stock_list, market="5", list_type=1, default=[], label="get_stock_list") or []
        if sl:
            with _A_SHARE_LOCK:
                _A_SHARE_CACHE = sl
                _A_SHARE_CACHE_TS = now
                _A_SHARE_SOURCE = "tdx"
            logger.info("加载 A 股列表: %d 只", len(sl))
            return sl
        logger.warning("TDX 返回的 A 股列表为空（客户端未登录 / 槽位不可用）")
    except Exception as e:
        logger.error("get_a_share_list 失败: %s", e)

    # ---- 兜底：akshare 新浪全市场快照 ----
    # 通达信客户端没登录 / TQ 槽位耗尽时 TDX 这条路是空的，
    # 候选池、股票名称、板块聚合全靠它撑着
    # （2026-12-02 实测：TDX 卡在登录框 → 全市场列表 0 只 → 页面全空）
    with _A_SHARE_LOCK:
        if _A_SHARE_FALLBACK and (now - _A_SHARE_FALLBACK_TS) < _A_SHARE_FALLBACK_TTL:
            _A_SHARE_SOURCE = "akshare"
            return _A_SHARE_FALLBACK
    try:
        import contextlib
        import io as _io
        import akshare as ak
        with contextlib.redirect_stderr(_io.StringIO()):   # akshare 的 tqdm 会刷 stderr
            df = ak.stock_zh_a_spot()
        sl = []
        for _, row in df.iterrows():
            raw = str(row.get("代码") or "").strip().lower()
            if len(raw) != 8:
                continue
            mkt = raw[:2].upper()
            if mkt not in ("SH", "SZ", "BJ"):
                continue
            sl.append({"Code": "%s.%s" % (raw[2:], mkt),
                       "Name": str(row.get("名称") or "").strip()})
        if sl:
            with _A_SHARE_LOCK:
                _A_SHARE_FALLBACK = sl
                _A_SHARE_FALLBACK_TS = now
                _A_SHARE_SOURCE = "akshare"
            logger.info("加载 A 股列表(akshare 新浪快照，TDX 不可用): %d 只", len(sl))
            return sl
    except Exception as e:
        logger.warning("akshare 全市场快照失败: %s", e)
    with _A_SHARE_LOCK:
        # 两条路都空：优先给陈旧的 TDX 数据，其次兜底数据
        if _A_SHARE_CACHE:
            _A_SHARE_SOURCE = "tdx-stale"
            return _A_SHARE_CACHE
        if _A_SHARE_FALLBACK:
            _A_SHARE_SOURCE = "akshare-stale"
            return _A_SHARE_FALLBACK
        _A_SHARE_SOURCE = "none"
        return []


_SECTOR_CACHE: Optional[List[Dict]] = None
_SECTOR_CACHE_TS = 0.0


def get_sectors(refresh: bool = False) -> List[Dict]:
    """
    获取所有板块列表。
    返回: [{'Code': '880952.SH', 'Name': '芯片'}, ...]
    带 1 小时缓存。
    板块代号前缀规律：
      8802xx = 地域板块
      8803xx = 申万行业
      8804xx = ?
      8805xx-8809xx = 概念/主题板块（部分老旧）
    """
    global _SECTOR_CACHE, _SECTOR_CACHE_TS

    now = time.time()
    if not refresh and _SECTOR_CACHE and (now - _SECTOR_CACHE_TS) < _A_SHARE_CACHE_TTL:
        return _SECTOR_CACHE

    _ensure_ready()
    try:
        sl = _call_with_timeout(tq.get_sector_list, list_type=1, default=[], label="get_sector_list") or []
        if sl:
            # 仅非空才更新缓存：失败空结果不应污染 1h TTL
            _SECTOR_CACHE = sl
            _SECTOR_CACHE_TS = now
        logger.info("加载板块列表: %d 个", len(sl))
        return sl or _SECTOR_CACHE or []
    except Exception as e:
        logger.error("get_sectors 失败: %s", e)
        return _SECTOR_CACHE or []


def get_sector_stocks(block_code: str) -> List[Dict]:
    """
    获取板块成分股。
    block_code 形如 '880952.SH'。
    返回: [{'Code': '...', 'Name': '...'}, ...]
    """
    _ensure_ready()
    try:
        return _call_with_timeout(tq.get_stock_list_in_sector, block_code, block_type=0, list_type=1, default=[], label=f"get_stock_list_in_sector({block_code})") or []
    except Exception as e:
        logger.error("get_sector_stocks(%s) 失败: %s", block_code, e)
        return []


# ============================================================
# 单股数据
# ============================================================

# 字段名映射（tqcenter 原生英文 -> 我们看板/推送用的中文 camelCase）
_SNAPSHOT_FIELD_MAP = {
    "Now": "price",
    "Open": "open",
    "Max": "high",
    "Min": "low",
    "LastClose": "pre_close",
    "Volume": "volume",
    "Amount": "amount",
    "Buyp": "bid1_price",
    "Buyv": "bid1_vol",
    "Sellp": "ask1_price",
    "Sellv": "ask1_vol",
    "Average": "avg_price",
    "Zangsu": "turnover_rate",
    "Inside": "inner_vol",
    "Outside": "outer_vol",
    "TickDiff": "tick_diff",
}


def _normalize_snapshot(raw: Dict, code: str) -> Dict:
    """把原始 snapshot 字典转成扁平 + 中文键的 dict。"""
    out = {"code": code}
    for k_raw, k_cn in _SNAPSHOT_FIELD_MAP.items():
        if k_raw in raw:
            v = raw[k_raw]
            # Buyp/Buyv/Sellp/Sellv 是 5 档列表（'[价1, 价2, ...]'），只取第 1 档
            if isinstance(v, list) and v:
                v = v[0]
            if isinstance(v, float) and v.is_integer():
                v = int(v)
            out[k_cn] = v
    return out


def get_snapshot(code: str) -> Dict:
    """
    获取单股快照（精简字段）。

    Args:
        code: '600519.SH' / '000001.SZ' 形式

    Returns:
        dict，含 price/open/high/low/volume/amount 等字段；失败返回空 dict
    """
    _ensure_ready()
    try:
        raw = _call_with_timeout(tq.get_market_snapshot, code, default={}, label=f"get_snapshot({code})")
        if not raw:
            return {}
        return _normalize_snapshot(raw, code)
    except Exception as e:
        logger.debug("get_snapshot(%s) 失败: %s", code, e)
        return {}


# 资金流关键字段（来自 get_more_info）
# "Now"（现价）也要在里面 —— 告警的 send_warn 回推 TQ 信号窗口要用它，
# 而看板与告警现在共用同一份全市场缓存，字段集必须一致。
_FUND_FLOW_FIELDS = [
    "Zjl",          # 主力净流入
    "Zjl_HB",       # 主力净流入（后比）
    "TotalBVol",    # 总买量
    "TotalSVol",    # 总卖量
    "BCancel",      # 买撤单
    "SCancel",      # 卖撤单
    "FCAmo",        # 封单金额
    "FCb",          # 封单笔数
    "Fzhsl",        # 换手率
    "FzAmo",        # 成交额
    "Now",          # 现价
    "ZAF",          # 当日涨跌幅
    "ZAFYesterday", # 昨日涨幅
    "ZAFPre2D",     # 2日涨幅
    "ZAFPre5",      # 5日涨幅
    "ZAFPre10",     # 10日涨幅
    "ZAFPre20",     # 20日涨幅
    "ZAFPre60",     # 60日涨幅
    "ZAFYear",      # 年涨幅
    "fLianB",       # 连板数
    "ZTPrice",      # 涨停价
    "DTPrice",      # 跌停价
]


def _normalize_flow(code: str, raw: Dict) -> Dict:
    """把 get_more_info 的原始返回归一成统一字段集。

    看板（排榜/板块聚合）与告警监控（异动检测）现在共用同一份全市场缓存，
    两边写进去的必须是**同一种形状** —— 否则缓存里会混着
    "看板的过滤版"和"告警的原始版"，字段时有时无。
    """
    out = {"code": code}
    if not raw:
        return out
    for f in _FUND_FLOW_FIELDS:
        if f not in raw:
            continue
        v = raw[f]
        # 通达信返回的数值有时是 str (如 '0.00'), 转 float
        if isinstance(v, str):
            try:
                v = float(v)
            except (ValueError, TypeError):
                pass
        if isinstance(v, float) and v.is_integer():
            v = int(v)
        out[f] = v
    return out


def get_fund_flow(code: str) -> Dict:
    """
    获取单股资金流（含主力、撤单、封单、多周期涨幅）。

    Args:
        code: '600519.SH' 形式

    Returns:
        dict，包含主力净流入、撤单金额、封单金额、各周期涨幅等
    """
    _ensure_ready()
    try:
        more = _call_with_timeout(tq.get_more_info, code, default=None, label=f"get_more_info({code})")
        if not more:
            return {"code": code}
        return _normalize_flow(code, more)
    except Exception as e:
        logger.debug("get_fund_flow(%s) 失败: %s", code, e)
        return {"code": code}


# ============================================================
# K线 / 分时数据（get_market_data）
# ============================================================

# get_market_data 读的是本地已下载数据，盘后/未下载时可能为空 —— 空数据是正常返回，不是错误
_MARKET_DATA_FIELDS = ["Open", "High", "Low", "Close", "Volume", "Amount"]


def _fmt_bar_time(t) -> str:
    """把时间轴元素（pandas Timestamp / int yyyymmddHHMMSS / str）格式化成 'YYYY-MM-DD HH:MM:SS'。"""
    s = str(t)
    if s.isdigit():
        if len(s) >= 14:
            return f"{s[0:4]}-{s[4:6]}-{s[6:8]} {s[8:10]}:{s[10:12]}:{s[12:14]}"
        if len(s) == 8:
            return f"{s[0:4]}-{s[4:6]}-{s[6:8]}"
    return s


def _to_py_number(v):
    """numpy/pandas 标量 -> python int/float/str/None（NaN/NaT 归一为 None），保证 json.dumps 可用。"""
    if v is None:
        return None
    try:
        if v != v:  # NaN / NaT
            return None
    except Exception:
        return str(v)
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    return int(f) if f.is_integer() else f


def get_minute_bars(stock_list, period: str = "1m", count: Optional[int] = None,
                    start_time: str = "", end_time: str = "",
                    dividend_type: str = "none") -> Optional[Dict[str, Dict]]:
    """
    获取 K 线/分时数据（tq.get_market_data 封装，走 _call_with_timeout）。

    Args:
        stock_list: 股票/板块代码列表（或单个 code 字符串）
        period: '1m','5m','15m','30m','1h','1d','1w','1mon'
        count: 条数（None/-1 = 全部）
        start_time/end_time: 'YYYYMMDD'，空串表示不限制

    Returns:
        None: 调用失败/超时/TDX 未就绪（调用方应视为 503）
        dict: {code: {"timestamps": [...], "Open": [...], "High": [...], "Low": [...],
                      "Close": [...], "Volume": [...], "Amount": [...]}}
              盘后/本地未下载时返回空 dict —— 属正常情况，调用方返回空数组即可
    """
    if isinstance(stock_list, str):
        stock_list = [stock_list]
    if not stock_list:
        return {}
    if not _ensure_ready_silent():
        return None
    raw = _call_with_timeout(
        tq.get_market_data,
        field_list=list(_MARKET_DATA_FIELDS),
        stock_list=list(stock_list),
        period=period,
        start_time=start_time,
        end_time=end_time,
        count=count if count else -1,
        dividend_type=dividend_type,
        fill_data=True,
        default=None,
        label=f"get_market_data({period},{len(stock_list)} codes)",
    )
    if raw is None:
        return None
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, Dict] = {c: {"timestamps": []} for c in stock_list}
    ts_filled = False
    for field in _MARKET_DATA_FIELDS:
        df = raw.get(field)
        if df is None:
            continue
        try:
            cols = set(df.columns)
        except AttributeError:
            continue
        if not ts_filled:
            try:
                idx = [_fmt_bar_time(t) for t in list(df.index)]
            except Exception:
                idx = []
            for c in stock_list:
                out[c]["timestamps"] = idx
            ts_filled = True
        for c in stock_list:
            if c not in cols:
                continue
            try:
                out[c][field] = [_to_py_number(v) for v in list(df[c])]
            except Exception:
                continue
    # 丢弃完全无数据的 code（timestamps 为空且没有任何字段）
    return {c: d for c, d in out.items() if d.get("timestamps") or len(d) > 1}


# ============================================================
# 刷新缓存 / 刷新K线（客户端自己的「刷新数据」命令）
# ============================================================
#
# 这两个是 **TPythClient.dll** 的导出，是真正的"命令"（不是 GUI 交互）：
#   ReFreshCacheAll (run_id, {"market": N, "force": bool}, timeout)
#   ReFreshCacheKLine(run_id, codes, period, timeout)
#
# ⚠️ **实测结论（2026-12-10）**：这两个都**不会**批量下日线文件 ——
#    `refresh_cache` 刷的是行情快照，`refresh_kline` 只对"按需单只"生效。
#    批量下沪深京日线仍然只有客户端自己的「盘后数据下载」
#    （见 tools/tdx_afterhours.py）。留这两个封装是因为它们对
#    **单只**股票的按需补数据有用（没在客户端打开过的票，TQ 返回空）。

def refresh_cache(market: str = "AG", force: bool = False, timeout: int = 180):
    """让客户端刷新某个市场的行情缓存（`ReFreshCacheAll`）。

    `market` 用 TQ 的写法（'AG'=A股 / 'HK'=港股 / 'US'=美股）。
    返回客户端的原始回执（JSON 字符串 → dict）或 None。
    """
    if not _ensure_ready_silent():
        return None
    raw = _call_with_timeout(
        tq.refresh_cache, market=market, force=bool(force),
        default=None, timeout=timeout,
        label="refresh_cache(%s,force=%s)" % (market, force),
    )
    return _jsonable(raw) if raw is not None else None


def refresh_kline(stock_list, period: str = "1d", timeout: int = 600):
    """让客户端刷新指定股票的K线缓存（`ReFreshCacheKLine`）。

    period 只支持 '1m' / '5m' / '1d'（客户端侧的限制）。
    """
    if isinstance(stock_list, str):
        stock_list = [stock_list]
    stock_list = list(stock_list or [])
    if not stock_list:
        return None
    if not _ensure_ready_silent():
        return None
    raw = _call_with_timeout(
        tq.refresh_kline, stock_list=stock_list, period=period,
        default=None, timeout=timeout,
        label="refresh_kline(%s,%d只)" % (period, len(stock_list)),
    )
    return _jsonable(raw) if raw is not None else None


# ============================================================
# 预警信号回推（send_warn）
# ============================================================

_SEND_FAIL = object()  # 哨兵：区分"调用成功但返回 None"与"超时/异常"


def _warn_num(v, fmt="%.2f") -> str:
    """tqcenter 的 send_warn 各列表要求**字符串**。

    get_warn_struct_str 里是 `",".join(price_list[:count])` —— 传 float/int 会直接
    TypeError: expected str instance, float found（2026-11-23 实测）。
    """
    try:
        f = float(v)
    except (TypeError, ValueError):
        return "0"
    if f != f:
        return "0"
    return fmt % f


def send_warn_signals(stock_list, time_list, price_list, bs_flag_list,
                      close_list, reason_list, volum_list=None) -> bool:
    """
    推送预警信号到通达信 TQ 策略信号窗口（tq.send_warn 封装）。

    Args:
        bs_flag_list: 0=买(红B), 1=卖(绿S), 2=未知(黄双叠三角)
        time_list: 'YYYYMMDDHHMMSS' 格式
        volum_list:  成交量列表；不传则补 0。

    Returns:
        True=调用成功（send_warn 成功时返回 None，用哨兵区分）；False=未就绪/超时/异常。
        任何失败都不抛异常。
    """
    n = len(stock_list or [])
    if n == 0:
        return False
    if not _ensure_ready_silent():
        return False
    # volum_list 是 tqcenter 的**必填**列表（get_warn_struct_str 里
    # required_lists 含 volum_list，len < count 直接 raise ValueError
    # "volum_list元素数量不足"）—— 原来没传，导致**每次推送必然失败**，
    # TQ 信号窗口永远收不到异动（2026-11-22 巡检 P1-8）。
    if volum_list is None:
        volum_list = ["0"] * n
    else:
        volum_list = [_warn_num(v, "%.0f") for v in volum_list]
        if len(volum_list) < n:
            volum_list = volum_list + ["0"] * (n - len(volum_list))
    # 自己起线程而不是走 _call_with_timeout —— 为了把**真实异常**记进日志
    # (原来只记 "失败" 两字，根因完全不可见，2026-11-23 才抓到 TypeError)
    box = {}

    def _runner():
        _inflight_enter()
        try:
            box["v"] = tq.send_warn(
                stock_list=[str(c) for c in stock_list],
                time_list=[str(t) for t in time_list],
                # 下面几个必须是字符串：tqcenter 用 ",".join(...) 拼装
                price_list=[_warn_num(p) for p in price_list],
                bs_flag_list=[str(int(b)) for b in bs_flag_list],
                close_list=[_warn_num(c) for c in close_list],
                volum_list=volum_list[:n],
                reason_list=[str(r) for r in reason_list],
                count=n,
            )
        except Exception as e:
            box["e"] = e
        finally:
            _inflight_exit()

    th = threading.Thread(target=_runner, daemon=True)
    th.start()
    th.join(TDX_CALL_TIMEOUT)
    if th.is_alive():
        logger.warning("send_warn 超时（%.1fs），%d 条信号未送达 TQ 信号窗口",
                       TDX_CALL_TIMEOUT, n)
        return False
    if "e" in box:
        logger.warning("send_warn 异常（%d 条信号未送达）: %s: %s",
                       n, type(box["e"]).__name__, box["e"])
        return False
    return True


# ============================================================
# 内置公式指标（formula_zb）
# ============================================================

# tq.formula_zb 支持的内置公式白名单（见 通达信TQ策略接口列表.md）
BUILTIN_FORMULAS = ("MA", "KDJ", "MACD", "BOLL", "VOL", "RSI", "WR", "DMA", "ASI")


def _jsonable(obj):
    """递归转 JSON 友好类型（dict/list/numpy 标量/NaN->None）。"""
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if hasattr(obj, "tolist"):  # numpy array / pandas Series
        try:
            return _jsonable(obj.tolist())
        except Exception:
            return str(obj)
    if isinstance(obj, bool) or obj is None or isinstance(obj, (int, str)):
        return obj
    try:
        f = float(obj)
        if f != f:  # NaN
            return None
        return f
    except (TypeError, ValueError):
        return str(obj)


def get_formula_indicator(formula_name: str, formula_arg: str = "",
                          stock_code: Optional[str] = None,
                          period: str = "1d", count: int = 120,
                          xsflag: int = 2) -> Optional[Dict]:
    """
    计算内置公式指标（tq.formula_zb 封装，走 _call_with_timeout）。

    Args:
        formula_name: 必须在 BUILTIN_FORMULAS 白名单内，否则抛 ValueError
        formula_arg: 公式参数，如 '9,3,3'
        stock_code: 非空时先调 formula_set_data_info 绑定数据上下文（best-effort）
        period/count: 绑定数据上下文用的周期与条数
        xsflag: **输出小数位数**（0/1/2/3，-1=客户端默认）。
            ⚠️ 原来默认是 0 → 值被取整，低价股的指标会变成台阶。
            跟 get_custom_indicator 一样改成 2（通达信客户端默认数据精度）。

    Returns:
        None: 失败/超时/TDX 未就绪
        dict: {stock_code: {indicator: [values]}}（已转 JSON 友好类型）
    """
    name = (formula_name or "").strip().upper()
    if name not in BUILTIN_FORMULAS:
        raise ValueError(f"公式不在白名单: {formula_name}")
    if not _ensure_ready_silent():
        return None
    if stock_code:
        _call_with_timeout(
            tq.formula_set_data_info, stock_code, period, int(count), "none",
            default=None, label=f"formula_set_data_info({stock_code})",
        )
    raw = _call_with_timeout(
        tq.formula_zb,
        formula_name=name, formula_arg=formula_arg, xsflag=int(xsflag),
        default=None, label=f"formula_zb({name})",
    )
    if raw is None:
        return None
    return _jsonable(raw)


# ============================================================
# 自定义指标公式（通达信客户端公式库里注册的）
# ============================================================
# 内置公式（MA/KDJ/...）走 BUILTIN_FORMULAS；自定义公式是**另一套** ——
# 用户自己导入通达信客户端的公式，没有公开文档，公式文本在磁盘上也搜不到，
# 唯一能用的办法就是**按名字问客户端**（DLL 去客户端的公式库里查）。
#
# 白名单是**代码层的闸门**：公式名会原样发给 DLL，前端只能请求这里列出的名字。
#
# 「知行趋势线-ZG」实测输出三条（2026-12-06 探针）：
#   知行短期趋势线 —— 数值序列，价格刻度，长度 == 绑定的K线根数，**末尾对齐** ✅ 能画
#   知行多空线     —— 数值序列，**必须传参数**才有值（见下）
#   OUTPUT2        —— 1 个元素，股票的板块/概念标签文本（公式里的 DRAWTEXT_FIX），不是线
#
# ⚠️ **公式要传参数**（2026-12-06 踩坑）：
# 公式源码是
#     知行短期趋势线:EMA(EMA(C,10),10),COLORFFFFFF,LINETHICK1;
#     知行多空线:(MA(CLOSE,M1)+MA(CLOSE,M2)+MA(CLOSE,M3)+MA(CLOSE,M4))/4;
# M1~M4 的缺省值是 14/28/57/114。**不传 formula_arg 时 DLL 传的是 0**，
# MA(C,0) 无效 → 多空线整条返回 None（只画得出短期趋势线一根）。
# 传参后多空线前面的 113 个值是 None —— 那是 MA(C,114) 的回溯期，正常。
#
# ⚠️ **公式名的坑**（2026-12-06 查实，详见 tools/probe_formula.py）：
# 通达信「公式管理器」树里这一行的完整文本是
#     知行趋势线-ZG␠␠ZG原味-大哥检测线(用户)
# 但 **DLL 的 formula_name 认的是"␠␠之前"那段** —— 也就是上面的
# 「知行趋势线-ZG」。后面那截「ZG原味-大哥检测线」是公式的**描述**
# （公式管理器显示"名称 + 描述 + 来源标记"；同组的「知砖型图短期␠␠(用户)」
# 「单针下30␠␠(用户)」描述这处是空的），「(用户)」是来源标记。
# 旁证：条件选股里的「砖型图选股-原␠␠(用户)」，选股任务正是用
# formula_xg(formula_name='砖型图选股-原') 调通的 —— 同样只取前段。
# 用完整字符串（含描述）去调 → "调用通达信公式失败: 获取公式失败或公式不存在"。
#
# 每项 = (要取的线名, 默认参数)
CUSTOM_INDICATOR_FORMULAS = {
    "知行趋势线-ZG": (("知行短期趋势线", "知行多空线"), "14,28,57,114"),
    # 「5点检查」——5 个检查项按键顺序：
    #   OUTPUT1=收盘价升  OUTPUT2=BBI上  **OUTPUT3=无巨量阴**
    #   OUTPUT4=趋势向上  OUTPUT5=J未死叉
    # ⚠️ **命名键（无巨量阴/趋势向上/...）恒为 0** —— 它们是 DRAWTEXT 的
    #    文字锚点（不满足时不画字，返回 0），**不是状态值**。状态在 OUTPUT1~5。
    #    2026-12-10 用 OHLC 数据反推确认：OUTPUT1 与 close>前收 14/14 吻合，
    #    OUTPUT2 与 close>BBI 29/30 吻合；OUTPUT3=0 的日期全是阴线（多伴随放量）。
    "5点检查": (("OUTPUT1", "OUTPUT2", "OUTPUT3", "OUTPUT4", "OUTPUT5"), ""),
    # 「知砖型图短期」——**OUTPUT3 是砖色**：
    #   OUTPUT3=1 → 绿砖；OUTPUT3=0 → 红砖（**包括红色空心方块**，2026-12-10 用户确认）
    #   所以跳变只看 OUTPUT3 的 1→0（绿变红）/ 0→1（红变绿）。
    #   OUTPUT1 是过渡标记（=1 的根是颜色即将变化的过渡日），OUTPUT2 是"实心红"，
    #   做颜色判定用不上。
    "知砖型图短期": (("OUTPUT1", "OUTPUT2", "OUTPUT3"), ""),
    # 「知行MACD」——通达信**副图**指标（2026-12-10 实测，公式名就这 4 个字）
    #   三条线 DIFF / DEA / MACD **与标准 MACD(12,26,9) 数值完全一致**
    #   （600519 日线 60 根逐根对比，最大绝对差 0.0002；柱 = 2×(DIFF−DEA)）
    #   ⇒ 它的价值在**多出来的 4 个信号标记**上（公式里未命名的输出，
    #      DLL 记成 OUTPUT4~7）：
    #        OUTPUT4 —— 0/1，实测**只出现在 MACD 柱为正（多头区）**
    #                    （4 只票 × 250 根：命中 4~6 次，无一例外）
    #        OUTPUT7 —— 0/1，实测**只出现在 MACD 柱为负（空头区）**（3~7 次）
    #        OUTPUT5 / OUTPUT6 —— 实测**恒为 0**（4 只票 × 250 根全 0）
    #   ⚠️ 公式源码在客户端内部、磁盘上搜不到 ⇒ 标记的**确切触发条件未知**。
    #      「多头区/空头区」是实测反推出来的规律，**不等于公式的定义**，
    #      前端只按位置标注，不宣称语义。
    #   ⚠️ 该公式**不吃 formula_arg**（传 ''/12,26,9/9,12,26 结果一模一样）。
    "知行MACD": (("DIFF", "DEA", "MACD", "OUTPUT4", "OUTPUT5", "OUTPUT6", "OUTPUT7"), ""),
}


def _to_float_or_none(v):
    """公式返回的值是**字符串**（'1459'）或 None；转 float，非法给 None"""
    if v is None or v == "":
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f:          # NaN
        return None
    return f


def get_custom_indicator(formula_name: str, stock_code: str, period: str = "1d",
                         count: int = 250, dividend_type: int = 0,
                         formula_arg: str = None, xsflag: int = 2,
                         timeout: float = 30.0) -> Optional[Dict]:
    """计算客户端里的自定义指标公式。

    Args:
        formula_name:   必须在 CUSTOM_INDICATOR_FORMULAS 内，否则抛 ValueError
        stock_code:     600519.SH 这种带交易所后缀的代码
        period:         通达信周期（1d / 1w / 1mon ...）
        count:          绑定的K线根数 —— **决定指标序列的长度**：
                        公式返回的是绑定窗口的**最后** N 根，与图上的K线末尾对齐
        dividend_type:  复权方式（**0=不复权 / 1=前复权 / 2=后复权**）。
                        ⚠️ **必须跟图表口径一致，否则除权日之后整条线错位**：
                        2026-12-10 实测（600519 日线 250 根，窗口内有除权日）——
                          不复权(0) 与图表 K 线（不复权）逐根最大差 **0.0003** ✅
                          前复权(1) / 后复权(2) 与图表 **最大差 7.79** ❌
                        图表 K 线走的是 `get_minute_bars`（默认不复权）⇒
                        **画图类调用一律用 0**。
                        ⚠️ 但**信号判定类**调用（如「5点检查」的「收盘价升」）
                        要用 **1=前复权** —— 不复权在除权日会出现假跳空，
                        把「收盘价升」误判成跌。remind_engine 里显式传 1。
        formula_arg:    公式参数（如 '14,28,57,114'）；None = 用白名单里的缺省值。
                        **不传参数公式可能整条输出空**（见 CUSTOM_INDICATOR_FORMULAS 注释）
        xsflag:         **输出小数位数**（0/1/2/3，-1=客户端默认）。
                        ⚠️ **必须给 2**：xsflag=0 会把值取整 —— 低价股（如 8 元的英力特）
                        的 EMA 每天只变 0.0x，取整后连续多根同值，线画出来是台阶，
                        看着像"平行折线"（2026-12-06 用户报出来的）。
                        通达信客户端默认数据精度也是 2 位。
        timeout:        单次 TQ 调用超时（秒）

    Returns:
        {线名: [float|None, ...]}；失败/公式不存在返回 None
    """
    name = (formula_name or "").strip()
    if name not in CUSTOM_INDICATOR_FORMULAS:
        raise ValueError(f"自定义公式不在白名单: {formula_name}")
    want, default_arg = CUSTOM_INDICATOR_FORMULAS[name]
    arg = default_arg if formula_arg is None else str(formula_arg).strip()
    if not _ensure_ready_silent():
        return None
    # 绑定数据上下文（best-effort）：
    # set_data_info 失败时公式照样能算，只是用的可能是上一次的上下文，
    # 所以这里**不**拿它的返回值当成败判据 —— 判据是最终有没有拿到线。
    _call_with_timeout(
        tq.formula_set_data_info,
        stock_code=stock_code, stock_period=period,
        count=int(count), dividend_type=int(dividend_type),
        timeout=timeout, default=None,
        label=f"formula_set_data_info({stock_code})",
    )
    raw = _call_with_timeout(
        tq.formula_zb,
        formula_name=name, formula_arg=arg, xsflag=int(xsflag),
        timeout=timeout, default=None, label=f"formula_zb({name})",
    )
    if raw is None:
        return None
    raw = _jsonable(raw)
    data = (raw or {}).get("Data")
    if not isinstance(data, dict):
        return None
    out = {}
    for line in want:
        vals = data.get(line)
        if isinstance(vals, list):
            out[line] = [_to_float_or_none(v) for v in vals]
    return out or None


# ============================================================
# 批量并发
# ============================================================

def _batch_run(func, codes, max_workers, timeout, result_timeout, label, require_code=False):
    """批量并发的公共骨架：submit func → as_completed 收集 → 跳过失败。

    **超时是真的**：到点立刻返回已收集到的部分结果，排队中还没开始的任务
    直接 cancel（它们一次 TQ 调用都不会发出去）。
    已经在跑的任务不强杀（Python 杀不掉卡在 DLL 里的线程），但它们各自
    有 8s 级别的内部超时（见 `_call_with_timeout`），会很快自己退出。
    """
    if not codes:
        return []
    if not _ensure_ready_silent():
        return []

    results: List[Dict] = []
    ex = ThreadPoolExecutor(max_workers=max_workers)
    try:
        future_to_code = {ex.submit(func, c): c for c in codes}
        deadline = time.time() + timeout
        try:
            for fut in as_completed(future_to_code, timeout=timeout):
                if time.time() > deadline:
                    break
                code = future_to_code[fut]
                try:
                    item = fut.result(timeout=result_timeout)
                    if item and (not require_code or item.get("code")):
                        results.append(item)
                except Exception as e:
                    logger.debug("%s %s 失败: %s", label, code, e)
        except TimeoutError:
            # as_completed 整体超时会抛异常；返回已收集的部分结果，不穿透
            logger.warning("%s 整体超时（%.1fs），返回 %d/%d 条部分结果",
                           label, timeout, len(results), len(codes))
    finally:
        # 关键：**不能**写成 `with ThreadPoolExecutor(...) as ex:`。
        # with 块退出时调 shutdown(wait=True)，会把排队里的任务一个不落地跑完
        # —— as_completed 的 timeout 形同虚设（2026-12-05 长尾清理）。
        # 全 A 股 5200+ 只、单个任务最坏 8s 时，"假超时"意味着这一轮要等 3 小时，
        # 而看板上层传的是 timeout=240s。
        # wait=False + cancel_futures=True：排队中的直接取消，
        # 已在跑的最多再占 max_workers 个线程，各自内部超时后自己退出。
        ex.shutdown(wait=False, cancel_futures=True)
    return results


def get_more_info(stock_code: str, field_list=None) -> Dict:
    """单只股票的更多信息（涨幅/换手等）。

    TQ 不下发资金流分类数据（level-1 客户端限制）时，告警扫描靠这个接口
    拿 Zjl/ZAF/Now 等字段。
    """
    if not _ensure_ready_silent():
        return {}
    kwargs = {}
    if field_list:
        kwargs["field_list"] = list(field_list)
    raw = _call_with_timeout(
        tq.get_more_info, stock_code, default=None,
        label=f"get_more_info({stock_code})", **kwargs
    )
    if not isinstance(raw, dict):
        return {}
    return raw


def batch_get_more_info(codes: List[str], field_list=None,
                        max_workers: int = 6, timeout: float = 60.0) -> List[Dict]:
    """批量取"更多信息"。

    alert_monitor 原来调的是 `tq.get_more_info_batch(...)` —— tqcenter 里
    **没有这个方法**，每轮都 AttributeError 然后回退成逐只**串行**调用
    （巡检 P1-9）。这里走既有的并发骨架。

    **field_list 默认 None** —— 不指定字段过滤，让 TQ 把整份返回给回来，
    再用 `_normalize_flow` 归一成与看板那条路径**完全一致**的字段集。
    两边共用同一份全市场缓存，形状必须一样（否则缓存里会混着两种版本）。
    """
    def _one(code: str) -> Dict:
        info = get_more_info(code, field_list)
        if not info:
            return {}
        return _normalize_flow(code, info)

    return _batch_run(_one, list(codes), max_workers, timeout,
                      result_timeout=10, label="batch_get_more_info")


# ============================================================
# 全市场资金流共享缓存
# ============================================================
# 看板（个股排榜 + 板块聚合）和告警监控（异动检测）都要"全 A 股的主力净流入 /
# 涨跌幅 / 现价"。原来两边**各拉一遍**：
#   看板    每 240s 一次，整轮持有 TQ 优先锁（约 80s）
#   告警    每 60s 一次，200 只一批，批间让锁
# 同一批 get_more_info 被 TQ 拉了两遍，两边还互相抢锁 ——
# 2026-11-23 01:00 交易时段实测：告警扫描把看板饿死 → 健康缓存 fail
# → keepalive 连续 3 次误判 → 交易时段重启看板。
#
# 现在只有一份缓存，谁发现数据过期谁拉，拉完共享：
#   - 告警侧 max_age 60s（异动要跟得上盘面）
#   - 看板侧 max_age 240s（排榜本来就是这个粒度）
# 结果：告警先刷新 → 看板下次检查时数据还新鲜 → 看板不再重复拉，
# 看板持有 TQ 优先锁的时间从 ~80s 降到接近 0，抢锁事故的根因被拆掉。

MARKET_FLOW_TTL = 60.0        # 告警侧新鲜期（秒）

_MARKET_FLOW_LOCK = threading.Lock()
_MARKET_FLOW_DATA: Dict[str, Dict] = {}    # code -> 归一后的 flow dict
_MARKET_FLOW_TS: Dict[str, float] = {}     # code -> 拉取时刻
_MARKET_FLOW_SRC: Dict[str, str] = {}      # code -> 谁拉的（dashboard / alert）


def market_flow_cache_get(codes: List[str],
                          max_age: float = MARKET_FLOW_TTL
                          ) -> tuple:
    """从共享缓存取数据。

    Returns:
        (hits, stale) —— hits 是 {code: flow}（年龄在 max_age 内），
        stale 是需要重新拉的 code 列表。

    ⚠️ hits 里的 dict 是**缓存本体**（不是副本），调用方只读，不得修改 ——
    多个消费方拿到的是同一个对象。
    """
    now = time.time()
    hits: Dict[str, Dict] = {}
    stale: List[str] = []
    with _MARKET_FLOW_LOCK:
        for c in codes:
            ts = _MARKET_FLOW_TS.get(c)
            if ts is not None and (now - ts) < max_age:
                d = _MARKET_FLOW_DATA.get(c)
                if d is not None:
                    hits[c] = d
                    continue
            stale.append(c)
    return hits, stale


def market_flow_cache_put(flows, source: str = "") -> int:
    """把一批 flow 结果写进共享缓存。返回写入条数。

    `source` 标记这批数据是谁拉的（"dashboard" / "alert"）——
    看板要据此判断"**别人**是不是也在拉"，不能把自��刚拉的算进去。
    """
    now = time.time()
    n = 0
    with _MARKET_FLOW_LOCK:
        for f in flows or ():
            if not f:
                continue
            code = f.get("code")
            if not code:
                continue
            _MARKET_FLOW_DATA[code] = f
            _MARKET_FLOW_TS[code] = now
            if source:
                _MARKET_FLOW_SRC[code] = source
            n += 1
    return n


def market_flow_cache_stats(fresh_age: float = MARKET_FLOW_TTL) -> Dict:
    """共享缓存状态（给 /api/health 看）。

    `fresh_age` 是判定"新鲜"的时间窗，默认 60s（告警侧的新鲜期）。
    调用方可以用更宽的窗判断"**别人**是不是也在拉"——
    例如看板用 180s 的窗：只要告警扫描在跑，缓存里就会有大量 180s 内刷过的条目，
    看板据此判断自己不必抢 TQ 锁全拉一遍。

    `fresh_other` 只数**非看板自己**刷新的条目 —— 看板自拉的不能算"别人在拉"，
    否则会出现自指误判（自己拉完 → 看到自己写的条目 → 以为有别人在拉 → 截断补拉）。
    """
    with _MARKET_FLOW_LOCK:
        now = time.time()
        total = len(_MARKET_FLOW_TS)
        ages = [now - t for t in _MARKET_FLOW_TS.values()]
        fresh_codes = [c for c, t in _MARKET_FLOW_TS.items() if (now - t) < fresh_age]
    fresh = len(fresh_codes)
    fresh_other = sum(1 for c in fresh_codes
                      if _MARKET_FLOW_SRC.get(c) not in ("", "dashboard"))
    return {
        "total": total,
        "fresh": fresh,
        "fresh_other": fresh_other,
        "stale": total - fresh,
        "fresh_age": fresh_age,
        "oldest_sec": round(max(ages), 1) if ages else None,
    }


def batch_snapshot(
    codes: List[str],
    max_workers: int = 8,
    timeout: float = 30.0,
) -> List[Dict]:
    """
    批量获取快照。

    Args:
        codes: 代码列表
        max_workers: 并发线程数（建议 4-12，过高触发 DLL 限流）
        timeout: 总超时（秒）

    Returns:
        成功获取的快照列表（失败的代码会跳过，不抛异常）
    """
    return _batch_run(get_snapshot, codes, max_workers, timeout,
                      result_timeout=5, label="batch_snapshot")


def batch_fund_flow(
    codes: List[str],
    max_workers: int = 6,
    timeout: float = 60.0,
) -> List[Dict]:
    """批量获取资金流（更慢，建议并发略低）。"""
    return _batch_run(get_fund_flow, codes, max_workers, timeout,
                      result_timeout=10, label="batch_fund_flow", require_code=True)


def _ensure_ready_silent() -> bool:
    """静默版 ensure，不抛日志。"""
    if not _initialized:
        return init()
    return True


# ============================================================
# 便捷：板块资金流排行
# ============================================================

def rank_by_fund_flow(
    codes: List[str],
    field: str = "Zjl",
    top_n: int = 20,
    ascending: bool = False,
) -> List[Dict]:
    """
    给定代码列表，按指定字段排序得到排行。

    Args:
        codes: 股票代码列表
        field: 排序字段（默认 'Zjl' 主力净流入）
        top_n: 取前 N
        ascending: True=升序（流出榜），False=降序（流入榜）

    Returns:
        排序后的资金流字典列表
    """
    flows = batch_fund_flow(codes, max_workers=4)
    flows = [f for f in flows if field in f]
    flows.sort(key=lambda x: x.get(field, 0), reverse=not ascending)
    return flows[:top_n]


def close(timeout: float = 5.0) -> None:
    """关闭连接，归还通达信 TQ 槽位。

    **不能用 self._initialized 门控**：超时路径会把 _initialized 置 False，
    而此时真实连接还活着 —— 门控会让槽位永远不归还
    （2026-11-22 巡检 P0-1：mode 槽位只有 4 个，烧光后 TQ 再也起不来）。

    拿锁带超时：初始化线程持锁时（例如卡在 PowerShell 探测里），
    关停流程不能被无限期挂住（巡检 P0-4）。

    **关之前必须等在途调用归零**（与 init() 里的重建路径同一判据）：
    对活跃连接 CloseConnect 会让通达信客户端写回共享内存时命中失效句柄
    → TdxW.exe 访问冲突崩溃（2026-11-22 实测 Event ID 1000 / 0xc0000005）。
    关停流程里这一步尤其容易踩到 —— alert_monitor 只 join 5s，
    扫描线程很可能还卡在 DLL 调用里。
    drain 不干净就**宁可不关**：漏一个槽位只是下次 init 少一个 mode 可用，
    把用户正在看盘的通达信客户端搞崩则要人工重启客户端。
    """
    global _initialized
    if not _init_lock.acquire(timeout=timeout):
        logger.warning("close() 拿不到 _init_lock（超时 %.1fs），跳过连接关闭", timeout)
        return
    try:
        if not _wait_inflight_drain(timeout=timeout):
            logger.error(
                "close() 仍有 %d 个在途 TQ 调用，**跳过连接关闭**以免通达信客户端崩溃"
                "（该 mode 槽位可能不归还）",
                _inflight_count(),
            )
            return
        # 无条件调用：真实连接状态可能与 _initialized 标志不一致
        try:
            _original_close()  # 显式绕过 _safe_close 的吞掉逻辑
        except Exception as e:
            logger.debug("close 失败: %s", e)
        finally:
            _initialized = False
    finally:
        _init_lock.release()


# 注册 atexit 自动关闭
import atexit
atexit.register(close)


# ============================================================
# 自检入口
# ============================================================

if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )

    print("=" * 60)
    print("TdxQuant 客户端自检")
    print("=" * 60)

    print("\n[1] 初始化")
    ok = init()
    print(f"    初始化: {'OK' if ok else 'FAIL'}")

    if not ok:
        sys.exit(1)

    print("\n[2] 健康检查")
    print(f"    health_check: {'OK' if health_check() else 'FAIL'}")

    print("\n[3] A 股列表")
    sl = get_a_share_list()
    print(f"    数量: {len(sl)}, 前 3: {sl[:3]}")

    print("\n[4] 板块列表")
    secs = get_sectors()
    print(f"    数量: {len(secs)}")
    print(f"    前 5: {[s['Name'] for s in secs[:5]]}")

    print("\n[5] 单股快照 (600519)")
    snap = get_snapshot("600519.SH")
    for k, v in list(snap.items())[:10]:
        print(f"    {k}: {v}")

    print("\n[6] 单股资金流 (600519)")
    flow = get_fund_flow("600519.SH")
    for k, v in list(flow.items())[:10]:
        print(f"    {k}: {v}")

    print("\n[7] 批量快照 (10 只)")
    sample = [s["Code"] for s in sl[:10]]
    snaps = batch_snapshot(sample, max_workers=4)
    print(f"    成功: {len(snaps)}/{len(sample)}")

    print("\n[8] 资金流排行 (前 20 主力净流入)")
    sample = [s["Code"] for s in sl[:100]]
    ranked = rank_by_fund_flow(sample, field="Zjl", top_n=5)
    for i, r in enumerate(ranked, 1):
        print(f"    {i}. {r['code']}: Zjl={r.get('Zjl', 0):,.0f}")

    print("\n✅ 自检完成")