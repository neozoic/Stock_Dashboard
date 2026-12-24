"""
A 股资金流实时看板 - 后端 (通达信 TdxQuant 数据源)
启动: python stock_dashboard.py
访问: http://localhost:8765/

数据源策略:
- 个股资金流 / 撤单 / 封单：通达信 (tdx_client) — 实时、准确、不限流
- 行业资金流聚合：通达信 — 取板块成分股 → 各股 Zjl 求和（替代同花顺聚合接口）
- 概念资金流聚合：通达信 — 同上，8809xx 系列概念板块
- 个股价格/涨幅：通达信 — 实时盘口

优势:
- 不依赖外网（断网仍能跑）
- 不限流、不封 IP
- 数据精度高（撤单/封单是同花顺没有的）
- akshare 偶尔 mini_racer 崩溃 → 完全规避

降级策略:
- 通达信不可用 → 静默使用 akshare (sector_fund_flow_rank)

时区:
- 本机系统时区不是北京时间 (如 UTC-7 Mountain Time)
- 所有时间相关逻辑（in_trading_hours / timestamp / 趋势时间戳）统一用北京时间
- 通过 bj_now() 获取北京时间
"""
import os
import sys

# 加载 .env（必须在下面的代理清理块之前 —— 否则 .env 里的 DASHBOARD_KEEP_PROXY
# 不生效；也必须早于 DASHBOARD_TOKEN / alert_monitor 的模块级环境变量读取）。
# .env 已被 .gitignore 排除，是放密钥（飞书 app_secret 等）的正确位置。
try:
    import env_loader
    env_loader.load_env()
except Exception:
    pass

# 默认行为：强制清代理环境变量，避免公司/系统代理干扰 TDX 与 akshare 数据源。
# 若新机器需要保留代理（如企业代理访问 akshare），可在启动前设置：
#   set DASHBOARD_KEEP_PROXY=1
if os.environ.get("DASHBOARD_KEEP_PROXY") != "1":
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        os.environ.pop(k, None)
    os.environ["NO_PROXY"] = "*"
    os.environ["no_proxy"] = "*"

import json
import re
import time
import socket
import threading
import logging
import logging.handlers
import warnings
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from datetime import datetime, timezone, timedelta, time as dtime

warnings.filterwarnings("ignore")

# === 日志 ===
# 业务日志写 logs/dashboard.log，由 Python 的 RotatingFileHandler 自行轮转。
# 为什么不用 stderr：看板进程的 stdout/stderr 被外层(start_dashboard.bat /
# keepalive)以文件句柄方式重定向，Windows 下文件被占用时无法改名
# ("Device or resource busy")；退化成截断又会因写入方偏移量不回退，
# 在文件头留下一整段 NUL 空洞(实测 2.9MB 里 2.86MB 是空洞)。
# 交给 Python 自己管：轮转时先 close 再 rename，Windows 上可行且无空洞。


def _read_version() -> str:
    """版本号从 VERSION 文件读，不再和代码里各写一份。

    原来 `__version__` 硬编码、VERSION 文件纯装饰，两份手工同步必然漂移。
    """
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "VERSION"), encoding="utf-8") as f:
            v = f.read().strip()
        if v:
            return v
    except OSError:
        pass
    return "0.0.0"


__version__ = _read_version()

LOG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
LOG_MAX_BYTES = int(os.environ.get("DASHBOARD_LOG_MAX_BYTES", 8 * 1024 * 1024))
LOG_BACKUP_COUNT = int(os.environ.get("DASHBOARD_LOG_KEEP", 3))


def _setup_logging():
    """配置 root logger：只写 logs/dashboard.log，不再往 stderr 灌日志。

    stderr 只留给 print / 未捕获异常（看板外层重定向到 dashboard.stderr.log，
    体积很小，不需要轮转）。
    """
    fmt = "%(asctime)s [%(levelname)s] %(message)s"
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        root = logging.getLogger()
        for h in list(root.handlers):
            root.removeHandler(h)
        handler = logging.handlers.RotatingFileHandler(
            os.path.join(LOG_DIR, "dashboard.log"),
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter(fmt))
        root.addHandler(handler)
        root.setLevel(logging.INFO)
        return True
    except Exception:
        # 落盘失败就退回 stderr，至少别把日志丢了
        logging.basicConfig(level=logging.INFO, format=fmt)
        return False


_setup_logging()
logger = logging.getLogger("dashboard")

# === 北京时间工具 ===
# 本机时区不是 Asia/Shanghai（A 股必须用北京时间判断交易时段 + 打时间戳）
BJ_TZ = timezone(timedelta(hours=8))

# 优雅关停钩子（由 main() 注入）：POST /api/shutdown 时触发，
# 让 serve_forever 返回 → 走 finally 分支关线程 + tdx_client.close()。
_SHUTDOWN_HOOK = None


def _trigger_shutdown():
    hook = _SHUTDOWN_HOOK
    if hook is None:
        logger.warning("收到关停请求但没有可用的钩子")
        return
    try:
        hook()
    except Exception as e:
        logger.warning("优雅关停失败: %s", e)


def bj_now() -> datetime:
    """获取当前北京时间（aware datetime）"""
    return datetime.now(BJ_TZ)


def _call_with_timeout(func, *args, timeout=None, default=None, label=""):
    """在独立 daemon 线程中调用 func，超时返回 default。

    用途：
    - 阻塞的 TDX 调用 / akshare 同步请求 — 避免 handler 雪崩
    - /api/health 等小接口的内部同步依赖

    返回值：
    - 正常：函数返回值
    - 超时：default
    - 异常：default（同时记录 debug 日志）

    注意：超时线程仍在后台运行；若函数会改全局状态，需在调用方谨慎处理。
    """
    if timeout is None:
        timeout = 8.0
    box = {}

    def runner():
        try:
            box["value"] = func(*args)
        except Exception as e:
            box["error"] = e
        finally:
            box["done"] = True

    th = threading.Thread(target=runner, daemon=True)
    th.start()
    th.join(timeout)
    if not box.get("done"):
        logger.warning("%s 超时（%.1fs）", label or func.__name__, timeout)
        return default
    if "error" in box:
        logger.debug("%s 异常: %s", label or func.__name__, box["error"])
        return default
    return box.get("value")


def bj_now_naive() -> datetime:
    """获取当前北京时间（naive datetime，向下兼容旧代码）"""
    return bj_now().replace(tzinfo=None)

# === 通达信客户端 ===
try:
    import tdx_client
    TDX_OK = True
except Exception as e:
    logger.warning("tdx_client 加载失败: %s — 看板将使用 akshare 兜底", e)
    TDX_OK = False

# === 实时异动监测 ===
try:
    import alert_monitor
    ALERT_OK = True
except Exception as e:
    logger.warning("alert_monitor 加载失败: %s", e)
    ALERT_OK = False

# === 分钟数据外部源（新浪 / 腾讯）===
# 2026-12-10：通达信客户端的分钟数据下载停更（lc1 停在 2026-04-28、fzline 停在
# 2026-03-27），而 TQ 的分钟数据完全由本地文件支撑（实测：lc1 改名 → 立刻返回
# count=0，没有服务器兜底）⇒ 日内周期改走外部 API，日K及以上仍走通达信。
try:
    import minute_source
    MINUTE_SRC_OK = True
except Exception as e:
    logger.warning("minute_source 加载失败: %s", e)
    MINUTE_SRC_OK = False

# 2026-12-07：异动监控**总开关**。设 ALERT_MONITOR_ENABLED=0 时整个监控不启动
# —— 不订阅、不扫描、不推飞书告警卡、不回推通达信策略信号窗口。
# 恢复只需把 .env 里那行改成 1（或删掉），不用动代码。
_ALERT_MONITOR_ENABLED = os.environ.get("ALERT_MONITOR_ENABLED", "1").strip() != "0"

# === 0AMV 活跃市值定时推送（14:45 实时 / 15:01 收盘）===
try:
    import oamv_push
    OAMV_OK = True
except Exception as e:
    logger.warning("oamv_push 加载失败: %s", e)
    OAMV_OK = False

# === 自选提醒（盘中每 5 分钟 + 15:05 收盘确认）===
# ⚠️ `remind_engine` 顶层只 import 纯函数模块 `remind_calc`，
#    tdx_client / feishu_push / akshare 都在函数内延迟 import ——
#    这里 import 它**不会**烧 TQ 槽位。
try:
    import remind_engine
    REMIND_OK = True
except Exception as e:
    logger.warning("remind_engine 加载失败: %s", e)
    REMIND_OK = False

# 提醒总开关。设 REMIND_ENABLED=0 时不启线程（默认开）。
_REMIND_ENABLED = os.environ.get("REMIND_ENABLED", "1").strip() != "0"


def _notify_tdx_down(message: str):
    """通达信客户端不可用时的通知回调 — 写日志 + 飞书消息

    写日志是必须的（本地排查靠它）；飞书推送走 feishu_push 的队列，
    入队即返回，绝不在这里做网络 IO —— 这个回调跑在通达信守护的
    同步路径上，卡住会拖慢看板启动。

    2026-12-12：看门狗在 TQ 未就绪时"降级拉起"看板会设 DASHBOARD_TDX_DEGRADED=1，
    这种情况下**不推飞书**（看门狗会在确实需要人工时统一发一条），只写日志。
    """
    logger.error("[CRITICAL] %s", message)
    if os.environ.get("DASHBOARD_TDX_DEGRADED") == "1":
        logger.info("降级启动模式：跳过飞书推送（由看门狗统一判定是否需要人工）")
        return
    try:
        import feishu_push
        feishu_push.notify_system(
            "🚨 通达信客户端不可用",
            [message],
            level="error",
        )
    except Exception as e:
        logger.warning("通达信异常通知推送失败: %s", e)


def _precheck_tdx_client() -> None:
    """看板启动时做一次通达信守护（如果客户端未运行则尝试启动）。

    **必须由 main() 显式调用，不能放在模块级**：
    模块级的话，任何 `import stock_dashboard`（测试脚本、一次性排查工具）
    都会顺手 init 一条 TQ 连接 —— 通达信每个 run_mode 只有一个槽位，
    这种"import 一下就占一个槽位"的行为正是槽位耗尽的来源之一
    （2026-12-05 写隔离测试时实测：import 一次就打印了
    "初始化错误：返回ID小于0" → 抢到空闲槽 → 连接已关闭）。
    """
    if not TDX_OK:
        return
    logger.info("看板启动前置检查：通达信客户端进程")
    if not tdx_client.ensure_tdx_running(notify_callback=_notify_tdx_down):
        logger.error("[WARN] 通达信客户端启动失败，看板将持续报错直到客户端可用")
    else:
        logger.info("[OK] 通达信客户端就绪")

# akshare 仅作为兜底
try:
    import akshare as ak
    AK_OK = True
except Exception:
    AK_OK = False


# ============================================================
# HTTP 安全（均为**可选**，默认关闭以免打断现有调用与前端）
# ============================================================
# DASHBOARD_TOKEN：设置后，所有 /api/* 需要 `Authorization: Bearer <token>`。
# 不设置 = 完全不鉴权（保持现有行为）。用于把看板暴露到局域网/公网时兜底。
API_TOKEN = os.environ.get("DASHBOARD_TOKEN", "").strip()
# DASHBOARD_CORS_ORIGIN：默认**不发** CORS 头（同源即可）。
# 原来固定发 `Access-Control-Allow-Origin: *` —— 任意外部页面都能跨域读本机
# 看板数据（2026-11-22 巡检 P2-25）。确有跨域需求时显式指定来源。
CORS_ORIGIN = os.environ.get("DASHBOARD_CORS_ORIGIN", "").strip()
# 看板端口（提为模块级常量，好让 handler 里的诊断端点能引用）
DASHBOARD_PORT = int(os.environ.get("DASHBOARD_PORT", "8765"))

# ============================================================
# 大盘概览（综合选股页）
# ============================================================
# 指数K线：上证指数 / 创业板指。数据源是通达信本地已下载数据。
INDEX_CODES = {
    "000001.SH": "上证指数",
    "399006.SZ": "创业板指",
}
INDEX_PERIODS = ("day", "week", "month", "year")
# period -> (通达信 period, 取多少根)
#   year 没有原生周期，用日K聚合(2500 根日K ≈ 10 年)
_INDEX_PERIOD_SPEC = {
    "day": ("1d", 1500),
    "week": ("1w", 520),
    "month": ("1mon", 300),
    "year": ("1d", 2500),
}
# 指南针 0AMV 工具集（独立仓库，不公开）—— 用于读盘中分时(fde/cde)
# 路径可用环境变量 COMPASS_0AMV_DIR 覆盖；找不到时 /api/oamv/intraday 返回空
COMPASS_0AMV_DIR = os.environ.get(
    "COMPASS_0AMV_DIR",
    r"C:\Users\openclaw\Desktop\win_WorkSpace_ClaudeCode\compass_0amv")


def _load_compass_dds():
    """导入 compass_0amv 的读取器（失败返回 None）"""
    try:
        if COMPASS_0AMV_DIR not in sys.path:
            sys.path.insert(0, COMPASS_0AMV_DIR)
        import compass_dds
        return compass_dds
    except Exception as e:
        logger.warning("无法加载 compass_dds (%s): %s", COMPASS_0AMV_DIR, e)
        return None


# 0AMV 多/空头区间（由 tools/compass_0amv/daily_0amv.py 每日写出）
# 用 __file__ 相对定位 —— 写死绝对路径的话，仓库换个位置就断
# 0AMV 工具集已拆到独立目录(不公开)，这里按环境变量或默认路径找它写出的区间文件。
# 找不到时 /api/oamv/bands 返回空数组(前端会显示"区间未知")，不影响看板本体。
OAMV_BANDS_FILE = os.environ.get(
    "OAMV_BANDS_FILE",
    r"C:\Users\openclaw\Desktop\win_WorkSpace_ClaudeCode\compass_0amv\logs\0amv_bands.json")

DATA_LOCK = threading.Lock()
FETCH_LOCK = threading.Lock()

# 关停信号：置位后**不再开始新的 TDX 拉数**。
#
# 为什么需要（2026-12-09 实测的槽位泄漏根因）：
#   关停流程里 `tdx_client.close()` 要等"在途 TQ 调用归零"才敢关连接
#   （对活跃连接 CloseConnect 会让通达信客户端访问冲突崩溃）。
#   但主拉数 `batch_fund_flow(timeout=240)` 一轮要几分钟 —— 关停时它**必然还在跑**
#   → close 必然 drain 不净 → **跳过 close → mode 槽位永久泄漏**。
#   漏光 4 个槽位后 TQ 再也起不来（今天就是这么连不上的）。
#
#   置位后，**已经跑完的那一轮**仍是最后一轮；新的不会再开始。
#   配合关停流程里加长的 drain 等待（见 `_safe_close_tdx`），槽位就能干净归还。
_SHUTDOWN = threading.Event()

# TQ 连接状态缓存 —— /api/health 只读它，**不做实时 TQ 调用**。
# 原因（2026-11-22 巡检 P1-1，重启风暴根因）：原来的 health_check 是带 3s
# 超时的实时 TQ 调用，而全市场扫描期间 TQ 必然忙 → 3s 必然超时 → 把健康看板
# 误报成 tdx_health=fail → keepalive 连续 3 次后重启看板 → 再烧一个 TQ 槽位。
# 取值：ok / fail(真故障) / busy(正在扫描) / idle(非交易时段) / unknown(还没拉过)
TDX_HEALTH = {"state": "unknown", "updated": 0.0, "error": None, "ts": None}
# TQ 连续失败计数（单轮失败不判死，见 fetch_once 里的说明）
_TDX_FAIL_STREAK = {"n": 0}


def _set_tdx_health(state: str, error=None) -> None:
    """更新 TQ 状态缓存（只有后台拉数线程写，/api/health 只读）。"""
    TDX_HEALTH["state"] = state
    TDX_HEALTH["updated"] = time.time()
    TDX_HEALTH["error"] = error
    TDX_HEALTH["ts"] = bj_now_naive().strftime("%Y-%m-%d %H:%M:%S")


LATEST = {
    "timestamp": None,
    "stock_top": [],
    "stock_bottom": [],
    "industry_top": [],
    "industry_bottom": [],
    "concept_top": [],
    "concept_bottom": [],
    # 近 N 日累计资金流（akshare 3日/5日/10日排行），前端单独拉
    "period": {
        "3d": {"stock_top": [], "stock_bottom": [], "error": None, "updated": None},
        "5d": {"stock_top": [], "stock_bottom": [], "error": None, "updated": None},
        "10d": {"stock_top": [], "stock_bottom": [], "error": None, "updated": None},
    },
    # 每日收盘快照（按日期 key，环形缓冲近 10 天）。启动后约 6 个交易日才能填满 T-5..T 序列
    "daily_summaries": {},
    "market_net": 0.0,
    "history": {
        "timestamps": [],
        "industry": {},
        "stock": {},
        "concept": {},
        "market": [],
    },
    "is_trading": False,
    "error": None,
    "source": "tdx",  # "tdx" / "akshare" / "mixed"
}
_alert_monitor_inst = None  # 实时异动监测器实例（main 里赋值，_serve_alerts 用）
HISTORY_MAX = 240
IND_TOP_N = 10
STOCK_TOP_N = 10
CONCEPT_TOP_N = 10

# fetch_once 各数据源的采集 TOP N（与展示 N 区别：多拉一些给 fallback 用）
DEFAULT_FETCH_STOCK_TOP_N = 20
DEFAULT_FETCH_INDUSTRY_TOP_N = 20
DEFAULT_FETCH_CONCEPT_TOP_N = 15
DEFAULT_FETCH_INDUSTRY_BOTTOM_N = 10
DEFAULT_FETCH_CONCEPT_BOTTOM_N = 8

# 元 → 亿 换算
YI = 1e8

# TDX 资金流全 0 的粘性跳过：level-1 客户端 TQ 不下发资金流分类数据时，
# 每轮 ~90s+ 的全 A 股 TDX 拉取纯属浪费，还会顶爆 175s watchdog 导致
# 每轮强制重建连接。连续 TDX_NOFLOW_STREAK 轮全 0 后跳过 TDX 主拉
# （直接走 akshare，一轮 ~30s），每 TDX_NOFLOW_RETRY_SECONDS 再试一次，
# 以便 TQ 恢复下发后自动切回 mixed 模式。
TDX_NOFLOW_STREAK = 2
TDX_NOFLOW_RETRY_SECONDS = 900
_TDX_NOFLOW = {"streak": 0, "skip_until": 0.0}

# 概念板块代码前缀（通达信 8809xx 系列）
CONCEPT_PREFIXES = ("8809",)

# 申万行业代码前缀（通达信 881xxx 系列，6 位数字）
INDUSTRY_PREFIXES = ("881",)

# /api/minute 与 /api/indicator 的参数白名单/校验
MINUTE_PERIODS = ("1m", "5m", "15m", "30m", "1h", "1d", "1w", "1mon")
# 日内周期走外部 API（新浪/腾讯），日K及以上仍走通达信 —— 2026-12-10 改造。
# 依据：通达信客户端的分钟数据下载停更（lc1 停在 2026-04-28、fzline 停在 2026-03-27），
# 且 TQ 的分钟数据完全由本地文件支撑（lc1 改名 → /api/minute 立刻 count=0，无服务器兜底）。
MINUTE_EXTERNAL_PERIODS = ("1m", "5m", "15m", "30m", "1h")
INDICATOR_FORMULAS = ("MA", "KDJ", "MACD", "BOLL", "VOL", "RSI", "WR", "DMA", "ASI")
# 代码格式：A 股/ETF 6 位 + SH/SZ/BJ；港股 **5 位** + .HK；
#             场外基金 **6 位纯数字**（2026-12-07 新增，如 005561 创金红利低波A）
# （港股格式是实测确认的：TQ 认 00700.HK，而 00700.HKEX / 000700.HK 都不认）
_CODE_PATTERN = re.compile(r"^([0-9A-Za-z]{4,10}\.(SH|SZ|BJ)|\d{5}\.HK|\d{6}(\.OT)?)$")
_FORMULA_ARG_PATTERN = re.compile(r"^[0-9,.\-]{0,40}$")

# ============================================================
# 知行趋势线-ZG（通达信客户端里的自定义指标公式）
# ============================================================
# 走 tdx_client.get_custom_indicator → tq.formula_zb（按名字问客户端公式库）。
#
# 公式源码（用户 2026-12-06 提供的公式管理器截图）：
#     公式名称: 知行趋势线-ZG   公式描述: ZG原味-大哥检测线   画线方法: 主图叠加
#     知行短期趋势线:EMA(EMA(C,10),10),COLORFFFFFF,LINETHICK1;
#     知行多空线:(MA(CLOSE,M1)+MA(CLOSE,M2)+MA(CLOSE,M3)+MA(CLOSE,M4))/4;
#     （另有 DRAWTEXT_FIX 画板块文字 → 就是返回里的 OUTPUT2，不是线）
# M1~M4 缺省 14/28/57/114 —— **不传参数整条多空线是空的**（DLL 传 0 → MA(C,0) 无效）。
#
# 支持的周期（→ 通达信周期）：
#   day/week/month ✅
#   个股分时 ❌ —— 数据源是新浪分钟线（通达信本地 1 分钟缓存停在几个月前），
#                    公式算的是通达信自己的数据，两者对不上
#   指数年K ❌   —— 年K 是 Python 按自然年聚合的（TDX 没有年周期），公式没有年周期
_ZHIXING_FORMULA = "知行趋势线-ZG"
_ZHIXING_LINES = ("知行短期趋势线", "知行多空线")
_ZHIXING_DEFAULT_ARG = "14,28,57,114"
_ZHIXING_PERIOD = {"day": "1d", "week": "1w", "month": "1mon"}


def _zhixing_local(full_bars, window_bars, formula_arg=None):
    """本地算知行趋势线：全历史算 + **按日期对齐**到窗口。

    **为什么需要它**（2026-12-07）：
    通达信**支持**港股公式（`01810.HK` 实测算得出），但港股数据是
    **按需单只下载**的 —— 没在客户端打开过就是空，打开过也只有**当天 1 根**。
    K 线图用的是 akshare 的 250 根，指标线就只剩 1 个非空值，
    补齐后是 249 个 None + 1 个点，而线是 `symbol:"none"` 不画点 → **图上完全看不见**。

    **为什么必须用全历史 + 按日期对齐**（都是实测踩到的）：
    · 通达信的 EMA **没有预热期**（窗口第 0 根就有值），因为它是在**完整历史上**
      算的、窗口只是尾部。只用窗口内 250 根算，前 18 根会是 None，
      且第 18 根的值能差出 51（茅台实测）。
    · akshare 与 TDX 的**最后一根可能差一天**（TDX 盘后才下载），
      按位置对齐会整体错开一根 K 线 —— 必须按日期对齐。

    口径已用 A 股对拍验证：尾部差 ≤0.005（两位小数的舍入）。
    """
    if not full_bars or not window_bars:
        return None
    try:
        import zhixing_calc
    except Exception as e:
        logger.warning("本地算知行趋势线不可用: %s", type(e).__name__)
        return None
    # 公式参数：M1~M4
    m = (14, 28, 57, 114)
    if formula_arg:
        try:
            parts = [int(float(x)) for x in str(formula_arg).split(",") if x.strip()]
            if len(parts) == 4 and all(p > 0 for p in parts):
                m = tuple(parts)
        except (TypeError, ValueError):
            pass
    closes = [b.get("close") for b in full_bars]
    lines = zhixing_calc.calc_zhixing(closes, m=m)
    date_idx = {}
    for i, b in enumerate(full_bars):
        d = (b.get("date") or "")[:10]
        if d and d not in date_idx:      # 保留第一次出现（防重复日期）
            date_idx[d] = i
    out = {}
    for name, vals in lines.items():
        row = []
        for b in window_bars:
            i = date_idx.get((b.get("date") or "")[:10])
            row.append(vals[i] if i is not None else None)
        out[name] = row
    return out or None


def _fetch_zhixing(code, period, count, n_bars, formula_arg=None):
    """算知行趋势线，返回 {线名: 与 bars 等长的数值数组}（**末尾对齐**）。

    返回 None = 这个周期不支持 / 调用失败 —— 前端就不画，不报错、不弹提示。

    末尾对齐的根据：formula_set_data_info 绑定 (股票, 周期, count) 后，
    公式返回的是绑定窗口的**最后** N 个值，与图表那批K线一一对应
    （实测 250 根 K 线 ↔ 250 个值，末值对得上）。

    多空线前面会有 113 个 None —— 那是 MA(C,114) 的回溯期，不是缺数据。
    """
    tdx_period = _ZHIXING_PERIOD.get(period)
    if not tdx_period or not TDX_OK:
        return None
    try:
        res = tdx_client.get_custom_indicator(
            _ZHIXING_FORMULA, code, period=tdx_period, count=int(count),
            # ⚠️ **不复权(0)**：必须跟图表 K 线同口径。
            # 图表 K 线走 `get_minute_bars`（默认不复权），而公式默认是前复权
            # ⇒ 窗口里有除权日时整条线错位（2026-12-10 实测：茅台 250 根
            #    日线，前复权与不复权图表最大差 **44.85**，不复权只有 0.075）。
            dividend_type=0,
            formula_arg=formula_arg)
    except Exception as e:
        logger.warning("知行趋势线计算失败 %s %s: %s", code, period, type(e).__name__)
        return None
    if not res:
        return None
    out = {}
    for line in _ZHIXING_LINES:
        vals = res.get(line) or []
        if not vals:
            continue
        # 长度对齐到 bars：多了截尾（取最后 N 根），少了前面补 None
        if len(vals) > n_bars:
            vals = vals[-n_bars:]
        elif len(vals) < n_bars:
            vals = [None] * (n_bars - len(vals)) + list(vals)
        out[line] = vals
    return out or None


def _zhixing_indicator_payload(code, period, count, n_bars, formula_arg=None):
    """给图表接口用的 indicator 字段。拿不到就是 None。"""
    lines = _fetch_zhixing(code, period, count, n_bars, formula_arg=formula_arg)
    if not lines:
        return None
    return {
        "formula": _ZHIXING_FORMULA,
        "arg": formula_arg if formula_arg is not None else _ZHIXING_DEFAULT_ARG,
        "lines": [{"name": n, "values": v} for n, v in lines.items()],
    }


# ============================================================
# 「知砖型图短期」——通达信副图（2026-12-11 接入所有 K 线页面）
# ============================================================
# ⭐ **为什么必须本地算**：DLL 对这个公式**只返回 3 条 0/1 标记**
#   （OUTPUT1/2/3 = 源码里 3 条 STICKLINE 的条件），
#   **没有返回「砖型图」这条主线** —— 而砖的**几何**
#   （高度、从 砖型图 画到 REF(砖型图,1)）全靠主线 ⇒ 主线只能自己算。
#
# 本地实现 `brick_calc.calc_brick`（通达信源码逐行翻译）已用 DLL 的
# OUTPUT1/2/3 **逐根对拍验证**：6 只票 × 340 根 × 3 条 = **6120 处零不一致** ✅
#
# ⚠️ **三个标记不互斥**（实测 600519 400 根里有 35 根「空心红 + 绿」同时为 1）：
#   通达信里 STICKLINE 按声明顺序绘制，**后画的盖住先画的** ⇒ 绿(#3) 优先。
#
# ⚠️ **预热**：通达信的 SMA 在**完整历史**上算（窗口第 0 根就有值），
#   本地只有拿到的那些根 ⇒ 开头会有一段预热误差。
#   ⇒ 多取一段历史做种子，再截尾（`_BRICK_WARMUP`）。
_BRICK_FORMULA = "知砖型图短期"
_BRICK_WARMUP = 60      # SMA 链最长 6，60 根预热足够


def _brick_payload(code, period, bars, warm=None):
    """算「知砖型图短期」，对齐到 bars 长度。拿不到返回 None（前端就不画这个面板）。

    `warm` = 显式给的预热历史（**加密货币**用：币安完整历史，不问通达信）。
    给了就不再打 TQ —— 加密货币在 TDX 那边根本没有数据。
    """
    if not bars or period not in ("day", "week", "month"):
        return None
    try:
        import brick_calc
    except Exception as e:
        logger.warning("brick_calc 不可用: %s", type(e).__name__)
        return None
    # 预热：多取一段 TDX 历史做 SMA 种子。
    # ⚠️ **只取早于显示区第一根的部分** —— 否则日期会重叠 → SMA 序列错乱。
    if warm is None:
        warm = []
        if TDX_OK and not _is_hk(code) and not _is_fund_code(code) \
                and not _is_crypto(code):
            try:
                raw = tdx_client.get_minute_bars(
                    [code], period=_STOCK_CHART_TDX_PERIOD[period],
                    count=_BRICK_WARMUP)
                warm = _normalize_bars((raw or {}).get(code) or [])
            except Exception as e:
                logger.debug("砖型图预热取数失败 %s %s: %s", code, period,
                             type(e).__name__)
                warm = []
    else:
        warm = list(warm)
    first = (bars[0].get("date") or "") if bars else ""
    warm = [b for b in warm if (b.get("date") or "") < first]
    full = warm + list(bars)
    try:
        r = brick_calc.calc_brick(full)
    except Exception as e:
        logger.warning("砖型图计算失败 %s %s: %s", code, period, type(e).__name__)
        return None
    n = len(bars)

    def tail(key):
        seq = r.get(key) or []
        if not seq:
            return [None] * n
        return list(seq[-n:]) if len(seq) >= n else [None] * (n - len(seq)) + list(seq)

    brick_line = tail("砖型图")
    if not any(v is not None for v in brick_line):
        return None        # 场外基金（O=H=L=C → 分母为 0）等退化情况
    return {
        "formula": _BRICK_FORMULA,
        "source": "local",
        "lines": [
            {"name": "砖型图", "values": brick_line},
            {"name": "砖型图前值", "values": tail("砖型图前值")},
        ],
        # 每根的砖型：0=无砖 1=实心红 2=空心红 3=绿（绿优先）
        "kind": tail("砖型"),
    }


# ============================================================
# 「知行MACD」——通达信副图公式（2026-12-10 接替页面上的 JS 版 MACD）
# ============================================================
# 源码（用户 2026-12-11 提供）：
#     DIFF:EMA(CLOSE,12) - EMA(CLOSE,26);
#     DEA:EMA(DIFF,9);
#     MACD:2*(DIFF-DEA),COLORSTICK;
#     STICKLINE(CROSS(DIFF,0) AND MACD>0,0,MACD,3,0),COLOR0000FF;
#     STICKLINE(CROSS(DIFF,0) AND MACD<0,0,MACD,3,0),COLOR0000FF;
#     STICKLINE(CROSS(0,DIFF) AND MACD>0,0,MACD,3,0),COLORLIGREEN;
#     STICKLINE(CROSS(0,DIFF) AND MACD<0,0,MACD,3,0),COLORLIGREEN;
#
# ⭐ **未命名的输出按「整体行号」编号** —— DIFF/DEA/MACD 占 1~3，
#   4 条 STICKLINE 就是 **OUTPUT4/5/6/7**（不是 OUTPUT1~4），
#   顺序就是源码里的声明顺序。已用 6 只票 × 250 根**逐根对拍**：
#   按源码重算的 4 个条件与 DLL 返回值 **24 组零不一致** ✅
#
#   OUTPUT4 = CROSS(DIFF,0) AND MACD>0  → **DIFF 上穿零轴**且在多头区（强上穿）
#   OUTPUT5 = CROSS(DIFF,0) AND MACD<0  → DIFF 上穿零轴但在空头区（弱上穿）
#   OUTPUT6 = CROSS(0,DIFF) AND MACD>0  → DIFF 下穿零轴但在多头区（弱下穿）
#   OUTPUT7 = CROSS(0,DIFF) AND MACD<0  → **DIFF 下穿零轴**且在空头区（强下穿）
#
# ⚠️ **TDX 的 CROSS(A,B) 语义**（对拍时踩到的边界）：
#   判定是 `REF(A,1) < B AND A >= B`（严格小于）。
#   所以 DIFF 恰好等于 0 的那根**不算上穿**（前一根 0.0 → 0.0678 不算），
#   用 `<= 0` 判会对不上。
#
# ⚠️ **TDX 里的配色**：COLOR0000FF=蓝（两条「上穿零轴」）、COLORLIGREEN=亮绿
#   （两条「下穿零轴」）⇒ **按穿越方向配色，不按多空区**。
#   且 STICKLINE 的宽度参数是 3（比普通 MACD 柱宽一档）——
#   前端照搬：**信号柱更宽 + 按穿越方向上色**。
#
# 另：DIFF/DEA/MACD 就是标准 MACD(12,26,9)（柱 = 2×(DIFF−DEA)），
#   与页面原来 JS 算的**数值完全一致**（逐根差 ≤0.0002）——
#   真正的差别就是这 4 条 STICKLINE 信号。
#
# 日K(1d)/周K(1w)/月K(1mon) 都算得出；**5m/30m 绑定会失败**
#   （"设置公式数据信息0个"）—— 但页面本来就没有分钟级 MACD，无影响。
#
# 口径：**不复权**（dividend_type=0），与图表 K 线一致，否则除权日后整条线错位。
_MACD_FORMULA = "知行MACD"
_MACD_LINES = ("DIFF", "DEA", "MACD")
# 4 条 STICKLINE → (输出名, 穿越方向, 是否"弱")
#   方向 up=零轴上穿 / down=零轴下穿；weak=True 表示穿越方向与 MACD 柱方向相反
_MACD_SIGNALS = (
    ("OUTPUT4", "up", False),
    ("OUTPUT5", "up", True),
    ("OUTPUT6", "down", True),
    ("OUTPUT7", "down", False),
)
# 公式不吃参数（传 ''/12,26,9/9,12,26 结果完全一样）
_MACD_DEFAULT_ARG = ""

# TQ 调用有几百毫秒，而抽屉是「点开就看」的高频操作 ⇒ 缓存。
# 盘中 TTL 短一点（30s），非盘中长一点（10 分钟）。
_MACD_CACHE = {}
_MACD_CACHE_LOCK = threading.Lock()
_MACD_TTL_ACTIVE = 30.0
_MACD_TTL_IDLE = 600.0


def _macd_cache_ttl():
    try:
        import alert_monitor
        if alert_monitor.is_trading_day(datetime.now(BJ_TZ)):
            return _MACD_TTL_ACTIVE
    except Exception:
        pass
    return _MACD_TTL_IDLE


def _align_to_bars(vals, n_bars):
    """把公式返回的序列对齐到 bars 长度（末尾对齐）。

    公式返回的是绑定窗口的**最后** N 个值；bars 也是同一窗口 ⇒ 一一对应。
    多了截尾，少了前面补 None（跟 `_fetch_zhixing` 同一套）。
    """
    vals = list(vals)
    if len(vals) > n_bars:
        vals = vals[-n_bars:]
    elif len(vals) < n_bars:
        vals = [None] * (n_bars - len(vals)) + vals
    return vals


def _fetch_zhixing_macd(code, period, count, n_bars):
    """算「知行MACD」，返回 {lines:{线名:数值}, signals:[{i,kind}]}，拿不到返回 None。

    返回 None = 这个周期不支持 / 公式不存在 / TQ 调用失败 —— 前端就回落到
    本地算的标准 MACD（数值与知行MACD 的三线等价，视觉零差异）。
    """
    tdx_period = _ZHIXING_PERIOD.get(period)      # day->1d / week->1w / month->1mon
    if not tdx_period or not TDX_OK:
        return None
    key = (code, tdx_period, int(count))
    now = time.time()
    with _MACD_CACHE_LOCK:
        hit = _MACD_CACHE.get(key)
        if hit and now - hit["ts"] < hit["ttl"]:
            cached = hit["val"]
            if cached is None:
                return None
            return _align_macd_payload(cached, n_bars)

    try:
        res = tdx_client.get_custom_indicator(
            _MACD_FORMULA, code, period=tdx_period, count=int(count),
            dividend_type=0,          # 与图表 K 线同口径（不复权）
            formula_arg=_MACD_DEFAULT_ARG)
    except Exception as e:
        logger.warning("知行MACD 计算失败 %s %s: %s", code, period, type(e).__name__)
        res = None
    if not res:
        with _MACD_CACHE_LOCK:
            _MACD_CACHE[key] = {"ts": now, "ttl": _macd_cache_ttl(), "val": None}
        return None

    lines = {}
    for name in _MACD_LINES:
        vals = res.get(name) or []
        if vals:
            lines[name] = list(vals)
    if "MACD" not in lines:
        with _MACD_CACHE_LOCK:
            _MACD_CACHE[key] = {"ts": now, "ttl": _macd_cache_ttl(), "val": None}
        return None

    # 信号：4 条 STICKLINE（OUTPUT4~7）—— 方向 = 零轴穿越方向
    signals = []
    for out_name, kind, weak in _MACD_SIGNALS:
        arr = res.get(out_name) or []
        for i, v in enumerate(arr):
            if v == 1.0:
                signals.append({"i": i, "kind": kind, "weak": weak})
    signals.sort(key=lambda s: s["i"])

    payload = {"lines": lines, "signals": signals}
    with _MACD_CACHE_LOCK:
        _MACD_CACHE[key] = {"ts": now, "ttl": _macd_cache_ttl(), "val": payload}
        if len(_MACD_CACHE) > 64:
            oldest = min(_MACD_CACHE.items(), key=lambda kv: kv[1]["ts"])[0]
            _MACD_CACHE.pop(oldest, None)
    return _align_macd_payload(payload, n_bars)


def _align_macd_payload(payload, n_bars):
    """把缓存里的原始 payload 对齐到 bars 长度。

    ⚠️ 缓存里存的是**未对齐**的原始值 —— 对齐要按 n_bars 裁/补，
    而 n_bars 每次可能不同（bars 的实际根数）。
    """
    lines = {}
    for name, vals in payload["lines"].items():
        lines[name] = _align_to_bars(vals, n_bars)
    signals = []
    for s in payload["signals"]:
        i = s["i"]
        # 原始索引 → 对齐后索引：截尾时整体左移
        shift = max(0, len(payload["lines"]["MACD"]) - n_bars)
        j = i - shift
        if 0 <= j < n_bars:
            signals.append({"i": j, "kind": s["kind"], "weak": s.get("weak", False)})
    return {"lines": lines, "signals": signals}


def _macd_indicator_payload(code, period, count, n_bars):
    """给图表接口用的 macd 字段。拿不到就是 None（前端回落本地算）。"""
    got = _fetch_zhixing_macd(code, period, count, n_bars)
    if not got:
        return None
    return {
        "formula": _MACD_FORMULA,
        "source": "tdx",
        "lines": [{"name": n, "values": v} for n, v in got["lines"].items()],
        "signals": got["signals"],
    }


def _normalize_bars(raw):
    """通达信 K 线 dict -> [{date, open, high, low, close, volume}]"""
    ts = raw.get("timestamps") or []
    o = raw.get("Open") or []
    h = raw.get("High") or []
    l = raw.get("Low") or []
    c = raw.get("Close") or []
    v = raw.get("Volume") or []
    out = []
    for i, t in enumerate(ts):
        d = str(t)[:10]
        out.append({
            "date": d,
            "open": _fnum(o[i] if i < len(o) else None),
            "high": _fnum(h[i] if i < len(h) else None),
            "low": _fnum(l[i] if i < len(l) else None),
            "close": _fnum(c[i] if i < len(c) else None),
            "volume": _fnum(v[i] if i < len(v) else None),
        })
    return out


def _fnum(x):
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    if f != f:
        return None
    return round(f, 4)


# ============================================================
# 指数 K 线尾部补数
# ============================================================
# 通达信的本地日线是**盘后下载**的 —— 客户端没下完就一直缺最新一根。
# 实测 2026-11-26：TDX 本地 sh000001.day 停在 11-25（写入时间 北京 01:29，
# 早于当天收盘），图上就没有 26 号，而页面上的 0AMV 日期已经是 11-26，
# 两个数据源不同步 → 用户看到"写着 26，图上却没有 26"。
#
# 补法：拿新浪源的指数日线，把 TDX 缺的尾部几根补上。
#   - 新浪源全量拉一次约 1.3s（腾讯源 74s，太慢；东财源经常断连）
#   - 结果缓存 10 分钟，避免每次刷新都打网络
#   - **volume 单位要换算**：新浪是"股"，TDX 是"手"，差 100 倍
_INDEX_TAIL_CACHE = {}
_INDEX_TAIL_TTL = 600.0
_INDEX_TAIL_LOCK = threading.Lock()

# akshare 的指数接口内部用 tqdm 往 stderr 打进度条。看板的 stderr 被重定向到
# logs/dashboard.stderr.log —— 盘中每分钟刷一次会把它撑大。调用期间临时吞掉。
_AKSHARE_STDERR_LOCK = threading.Lock()


def _call_akshare_silent(fn, *args, **kwargs):
    """调用 akshare 接口，屏蔽它内部的 tqdm 进度条输出"""
    import io as _io
    with _AKSHARE_STDERR_LOCK:
        old = sys.stderr
        sys.stderr = _io.StringIO()
        try:
            return fn(*args, **kwargs)
        finally:
            sys.stderr = old

# 看板代码 -> 新浪源代码
_INDEX_AKSHARE_SYMBOL = {
    "000001.SH": "sh000001",
    "399006.SZ": "sz399006",
}


def _fetch_index_full_sina(code, count=250):
    """取指数最近 N 根日线（新浪源，带缓存）。失败返回 []。

    通达信客户端没登录 / TQ 槽位耗尽时，指数 K 线要靠这个兜底 ——
    否则整个大盘概览会白屏（2026-12-02 实测：TDX 卡在登录框，
    /api/index/kline 直接 503，页面只剩一片空白）。
    """
    symbol = _INDEX_AKSHARE_SYMBOL.get(code)
    if not symbol or not AK_OK:
        return []
    now = time.time()
    with _INDEX_TAIL_LOCK:
        hit = _INDEX_FULL_CACHE.get(code)
        if hit and now - hit["ts"] < _INDEX_TAIL_TTL:
            return hit["bars"]
    bars = []
    try:
        df = _call_akshare_silent(ak.stock_zh_index_daily, symbol=symbol)
        if df is not None and len(df):
            tail = df.tail(int(count))
            for _, row in tail.iterrows():
                vol = _fnum(row.get("volume"))
                bars.append({
                    "date": str(row.get("date"))[:10],
                    "open": _fnum(row.get("open")),
                    "high": _fnum(row.get("high")),
                    "low": _fnum(row.get("low")),
                    "close": _fnum(row.get("close")),
                    # 指数的成交量：新浪是"股"、TDX 是"手" —— 统一换算成手
                    "volume": round(vol / 100.0, 4) if vol is not None else None,
                })
    except Exception as e:
        logger.warning("指数全量补数失败(%s): %s", code, type(e).__name__)
        return []
    if bars:
        with _INDEX_TAIL_LOCK:
            _INDEX_FULL_CACHE[code] = {"ts": now, "bars": bars}
    return bars


def _aggregate_by_period(bars, period):
    """日K -> 周K/月K/年K（开=首日开/高=期间最高/低=期间最低/收=末日收/量=合计）"""
    groups = {}
    order = []
    for b in bars:
        k = _period_key(b.get("date"), period)
        if k not in groups:
            groups[k] = []
            order.append(k)
        groups[k].append(b)
    out = []
    for k in order:
        g = groups[k]
        highs = [x["high"] for x in g if x.get("high") is not None]
        lows = [x["low"] for x in g if x.get("low") is not None]
        out.append({
            "date": g[-1]["date"],
            "open": g[0].get("open"),
            "high": max(highs) if highs else None,
            "low": min(lows) if lows else None,
            "close": g[-1].get("close"),
            "volume": round(sum((x.get("volume") or 0) for x in g), 4),
        })
    return out


def _fetch_index_tail_akshare(code):
    """取指数最近 10 根日线（新浪源，带缓存）。失败返回 []。"""
    symbol = _INDEX_AKSHARE_SYMBOL.get(code)
    if not symbol or not AK_OK:
        return []
    now = time.time()
    with _INDEX_TAIL_LOCK:
        hit = _INDEX_TAIL_CACHE.get(code)
        if hit and now - hit["ts"] < _INDEX_TAIL_TTL:
            return hit["bars"]
    bars = []
    try:
        df = _call_akshare_silent(ak.stock_zh_index_daily, symbol=symbol)
        if df is not None and len(df):
            tail = df.tail(10)
            for _, row in tail.iterrows():
                d = str(row.get("date"))[:10]
                vol = _fnum(row.get("volume"))
                bars.append({
                    "date": d,
                    "open": _fnum(row.get("open")),
                    "high": _fnum(row.get("high")),
                    "low": _fnum(row.get("low")),
                    "close": _fnum(row.get("close")),
                    # 新浪的 volume 是"股"，TDX 是"手" —— 换算成手才对得上量纲
                    "volume": round(vol / 100.0, 4) if vol is not None else None,
                })
    except Exception as e:
        logger.warning("指数尾部补数失败(%s): %s", code, type(e).__name__)
        return []
    if bars:
        with _INDEX_TAIL_LOCK:
            _INDEX_TAIL_CACHE[code] = {"ts": now, "bars": bars}
    return bars


_INDEX_SPOT_CACHE = {}
_INDEX_SPOT_TTL = 60.0
_INDEX_FULL_CACHE = {}      # 新浪全量日线（TDX 不可用时的兜底）


def _fetch_index_spot_today(code):
    """盘中取指数实时快照，拼成**当天**的动态 K 线。不适用时返回 None。

    为什么需要：通达信本地日线是盘后才下载的，新浪的**日线**接口盘中也不
    更新当天 —— 所以盘中图上永远看不到今天这根。但新浪的**实时快照**接口
    有今开/最高/最低/最新价/成交量，足够拼出当天的 bar。
    """
    symbol = _INDEX_AKSHARE_SYMBOL.get(code)
    if not symbol or not AK_OK:
        return None
    bj = datetime.now(BJ_TZ)
    hm = bj.hour * 60 + bj.minute
    # 09:15(集合竞价) 之后才认为"今天可能是交易日"。
    # 不设上限：收盘后到日线源更新前（通常 15:30~16:00）也得靠快照顶住，
    # 否则那段时间当天 K 线会先消失再出现。
    # 9:15 之前必须排除 —— 那时快照返回的是**上一交易日**的数据，
    # 直接标成今天会凭空造出一根假 K 线
    if bj.weekday() >= 5 or hm < 9 * 60 + 15:
        return None
    now_ts = time.time()
    with _INDEX_TAIL_LOCK:
        hit = _INDEX_SPOT_CACHE.get(code)
        if hit and now_ts - hit["ts"] < _INDEX_SPOT_TTL:
            return hit["bar"]

    bar = None
    try:
        df = _call_akshare_silent(ak.stock_zh_index_spot_sina)
        row = df[df["代码"] == symbol]
        if len(row):
            r = row.iloc[0]
            o = _fnum(r.get("今开"))
            hi = _fnum(r.get("最高"))
            lo = _fnum(r.get("最低"))
            last = _fnum(r.get("最新价"))
            prev = _fnum(r.get("昨收"))
            vol = _fnum(r.get("成交量"))
            if o and hi and lo and last:
                # 未开盘/节假日：快照返回的是上一交易日收盘（四价合一且等于昨收）
                # —— 那就不是"今天"的 K 线，不能加进去
                flat = (o == hi == lo == last)
                if not (flat and prev and abs(last - prev) < 1e-9):
                    bar = {
                        "date": bj.strftime("%Y-%m-%d"),
                        "open": o, "high": hi, "low": lo, "close": last,
                        # 新浪实时快照的成交量与 TDX 同为"手"，不用换算
                        "volume": vol,
                    }
    except Exception as e:
        logger.warning("指数实时快照失败(%s): %s", code, type(e).__name__)
        return None
    with _INDEX_TAIL_LOCK:
        _INDEX_SPOT_CACHE[code] = {"ts": now_ts, "bar": bar}
    return bar


def _period_key(date_str, period):
    """日期 -> 所属周期键（年K='2026' / 月K='2026-11' / 周K=(2026,47) ISO周）"""
    d = (date_str or "")[:10]
    if period == "year":
        return d[:4]
    if period == "month":
        return d[:7]
    if period == "week":
        try:
            from datetime import date as _date
            y, m, dd = (int(x) for x in d.split("-")[:3])
            iso = _date(y, m, dd).isocalendar()
            return (iso[0], iso[1])
        except Exception:
            return d
    return d


def _merge_last_period(bars, day_bars, period):
    """用补过的日线重算周期K线的最后一根（周/月），必要时追加新周期。

    TDX 的周期数据末根同样停在本地日线最后一天；补了日线之后，
    周期数据也得跟着更新，否则切到周K/月K还是会缺今天。
    """
    if not bars or not day_bars:
        return bars, False
    last_key = _period_key(bars[-1]["date"], period)
    groups = {}
    for b in day_bars:
        k = _period_key(b["date"], period)
        # 只关心最后一根所在周期及之后
        if isinstance(k, tuple) and isinstance(last_key, tuple):
            if k < last_key:
                continue
        elif k < last_key:
            continue
        groups.setdefault(k, []).append(b)
    if not groups:
        return bars, False
    # 只有补的日线**覆盖了**末根所在周期时才替换掉它；
    # 否则（日线里没有那一段）保留原末根，直接往后追加新周期
    out = bars[:-1] if last_key in groups else list(bars)
    changed = False
    for k in sorted(groups):
        g = groups[k]
        high = max((x["high"] for x in g if x.get("high") is not None), default=None)
        low = min((x["low"] for x in g if x.get("low") is not None), default=None)
        vol = sum((x.get("volume") or 0) for x in g)
        merged = {
            "date": g[-1]["date"],
            "open": g[0]["open"],
            "high": high,
            "low": low,
            "close": g[-1]["close"],
            "volume": round(vol, 4),
        }
        if merged["date"] != bars[-1]["date"] or len(g) > 1:
            changed = True
        out.append(merged)
    return out, changed


def _spot_bar_today(code):
    """**盘中**用实时快照拼出「当天」这根 K 线。拿不到返回 None。

    为什么需要（2026-12-09 实测）：
      TDX 的本地日线是**盘后才下载**的，新浪/akshare 的**日线**接口盘中也不更新
      当天 —— 所以盘中图上永远看不到今天这根（K 线末根停在昨天）。
      但**实时快照**接口有今开/最高/最低/最新价，足够拼出当天的 bar。
      指数接口早就是这么干的（`_fetch_index_spot_today`），个股这边补上。

    ⚠️ **9:15 之前必须排除** —— 那时快照返回的是**上一交易日**的数据，
      直接标成今天会凭空造出一根假 K 线。
    ⚠️ 收盘后到日线源更新前（通常 15:30~16:00）也得靠快照顶住 ——
      否则那段时间当天 K 线会先消失再出现。
    """
    bj = bj_now_naive()
    hm = bj.hour * 60 + bj.minute
    if bj.weekday() >= 5 or hm < 9 * 60 + 15:
        return None
    try:
        import watchlist_search as _ws
    except Exception:
        return None
    code_u = (code or "").strip().upper()
    vol_src = ""
    try:
        # 腾讯优先（含今开/最高/最低/成交量），新浪兜底
        spot = _ws._tx_quotes([code_u]) or {}
        rec = spot.get(code_u)
        if rec:
            vol_src = "tx"
        if not rec or not rec.get("open") and not rec.get("high"):
            spot = _ws._sina_a_quotes([code_u]) or {}
            rec = spot.get(code_u)
            vol_src = "sina"
    except Exception as e:
        logger.debug("拼当天K线取快照失败(%s): %s", code, type(e).__name__)
        return None
    if not rec:
        return None
    last = rec.get("price")
    op = rec.get("open")
    hi = rec.get("high")
    lo = rec.get("low")
    if last is None:
        return None
    # 开盘前/未成交时 open/high/low 都是 0 或缺 → 用昨收兜底（涨幅 0，正确）
    if not op:
        op = rec.get("pre_close") or last
    if not hi:
        hi = max(op, last)
    if not lo:
        lo = min(op, last)
    # ⚠️ 成交量单位必须与历史日线一致（=「股」）：
    #    腾讯 A 股字段 [6] 的**单位随板块不同**（2026-12-18 实测）：
    #      · 科创板（688/689）：已是「股」—— sh688981 额/量=120.7≈价
    #      · 其余（沪/深主板、创业板、北交所、ETF）：是「手」——
    #        sh603986 额/(量×100)=227≈价
    #    TDX / 新浪日线的 volume 是「股」—— 不 ×100 的话当天量柱只有
    #    历史柱的 1/100，图上几乎看不见（用户反馈"看不到今天的成交量"）。
    #    新浪 _sina_a_quotes 的 volume（字段 [8]）本来就是「股」，不换算。
    vol = rec.get("volume") or 0.0
    if vol_src == "tx":
        try:
            _num = code_u.split(".")[0]
            if not _num.startswith(("688", "689")):
                vol = float(vol) * 100.0
        except (TypeError, ValueError):
            vol = 0.0
    return {"date": bj.strftime("%Y-%m-%d"),
            "open": op, "high": hi, "low": lo, "close": last,
            "volume": vol}


def _hk_spot_bar_today(code):
    """**盘中**用实时快照拼出港股「当天」这根 K 线。拿不到返回 None。

    ⚠️ **港股的字段顺序和 A 股不一样**：
      新浪港股 `[3]`昨收 `[6]`现价；腾讯港股 `[3]`现价 `[4]`昨收。
      所以不能复用 A 股那个函数。
    """
    bj = bj_now_naive()
    hm = bj.hour * 60 + bj.minute
    if bj.weekday() >= 5 or hm < 9 * 60 + 15:
        return None
    try:
        import watchlist_search as _ws
    except Exception:
        return None
    code_u = (code or "").strip().upper()
    last = pre = op = hi = lo = None
    vol = None
    try:
        tx = _ws._tx_quotes([code_u]) or {}
        r = tx.get(code_u) or {}
        if r:
            last = r.get("price")
            pre = r.get("pre_close")
            op = r.get("open")
            hi = r.get("high")
            lo = r.get("low")
            vol = r.get("volume")
        if last is None:
            sk = _ws._sina_hk_quotes([code_u]) or {}
            r = sk.get(code_u) or {}
            if r:
                last = r.get("price")
                pre = r.get("pre_close")
    except Exception as e:
        logger.debug("拼港股当天K线失败(%s): %s", code, type(e).__name__)
        return None
    if last is None:
        return None
    if not op:
        op = pre or last
    if not hi:
        hi = max(op, last)
    if not lo:
        lo = min(op, last)
    return {"date": bj.strftime("%Y-%m-%d"),
            "open": op, "high": hi, "low": lo, "close": last,
            "volume": vol or 0.0}


def _patch_stock_tail(bars, code, period="day"):
    """**个股**的 TDX 日线陈旧时，用新浪补/重算 + 盘中拼当天这根。返回 (bars, 是否改过)。

    为什么需要（2026-12-08/09 实测）：
      通达信客户端从 12-07 12:32 一直跑着，本地日线只下到 **12-07 16:01**，
      12-08 收盘后一直没更新；而新浪/akshare 早就有 12-08 的收盘数据。
      原逻辑只在 TDX **完全没数据**时才回退新浪 ⇒ "数据陈旧"这一种完全漏掉，
      用户看到的就是"今天的K线没有"。

    **盘中（2026-12-09 加）**：日线源盘中也不更新当天 → 光靠日线补尾，
    盘中图上最后一根仍是**昨天**。所以额外用实时快照拼出「当天这根」
    （`_spot_bar_today`），这样日K最后一根就是正在形成的那根。

    补尾只在 **TDX 末根日期 < 今天** 时才做：
      * TDX 末根 == 今天 → 盘中实时数据，不陈旧，不补（也不该补 ——
        新浪日线要收盘后才更新，会把今天的实时价覆盖成昨收）
      * TDX 末根 < 今天 → 陈旧，补

    ⚠️ **复权口径必须一致**：TDX 的 `get_minute_bars` 没传 dividend_type
    ⇒ 默认 `"none"`（**不复权**）。所以补尾要用 `adjust=""`（新浪不复权），
    用 qfq 会让除权日之前的价格整体错位。

    ⚠️ **周/月 K 不能直接合并日线**（2026-12-08 实测踩到）：
      直接 merge 会把 49 根**日线**塞进周线里 —— 周期完全错乱。
      周/月的正确做法是：拿日线去**重算末根**（`_merge_last_period`），
      末根所在周期之后的日线则作为**新的一周/一月**追加。
    """
    if not bars:
        return bars, False
    last = bars[-1].get("date") or ""
    today = bj_now_naive().strftime("%Y-%m-%d")
    if not last or last >= today:
        return bars, False            # 已有今天（含盘中实时）→ 不陈旧

    # === 盘中：拼出「当天」这根（放在日线补尾之前，因为它最新）===
    spot = _spot_bar_today(code)
    day_bars = []
    if period in ("week", "month"):
        # 周/月：拉日线去**重算末根**，绝不把日线直接合进来
        day_bars = _fetch_stock_daily_sina(code, 40, adjust="")
    else:
        day_bars = _fetch_stock_daily_sina(code, 10, adjust="")
    if spot:
        day_bars = [b for b in day_bars if b.get("date") != spot["date"]] + [spot]

    if period in ("week", "month"):
        if not day_bars:
            return bars, False
        merged, changed = _merge_last_period(bars, day_bars, period)
        if changed:
            logger.info("个股 %s %s K线末根已用日线重算: %s → %s",
                        code, period, last,
                        merged[-1]["date"] if merged else "-")
        return merged, changed

    # 日线：直接补尾部几根（day_bars 里已经含盘中拼出的「当天」这根）
    tail = day_bars or _fetch_stock_daily_sina(code, 10, adjust="")
    if not tail:
        return bars, False
    have = {b.get("date") for b in bars}
    extra = [b for b in tail if b.get("date") and b["date"] not in have]
    if not extra:
        return bars, False
    merged = bars + extra
    # 去重 + 按日期排序（后面的视为更新）
    dedup = {}
    for b in merged:
        d = b.get("date")
        if d:
            dedup[d] = b
    merged = sorted(dedup.values(), key=lambda b: b.get("date") or "")
    logger.info("个股 %s %s K线补齐 %d 根(尾部): %s%s", code, period, len(extra),
                ", ".join(b["date"] for b in extra),
                "（含盘中实时根）" if spot else "")
    return merged, True


def _patch_index_tail(bars, code):
    """把 TDX 缺的尾部几根用实时源补上。返回 (bars, 是否补过)"""
    if not bars:
        return bars, False
    have = {b.get("date") for b in bars}
    extra = []
    # 日线源优先（收盘后它就是最终值）。
    # ⚠️ 每加一条都要同步更新 have —— 否则下面快照通道会把同一天再加一遍，
    # 图上出现两根 11-27（2026-11-27 实测踩到）
    for b in (_fetch_index_tail_akshare(code) or []):
        if b.get("date") not in have:
            extra.append(b)
            have.add(b["date"])
    # 盘中：日线源还没今天的，用实时快照把当天这根拼出来。
    # 注意不能因为日线源失败就跳过这里（两者是独立的数据通道）
    spot = _fetch_index_spot_today(code)
    if spot and spot["date"] not in have:
        extra.append(spot)
        have.add(spot["date"])
    if not extra:
        return bars, False
    merged = bars + extra
    # 兜底去重：同一日期只留一条（后面的视为更新）。
    # 不依赖上面的 have 逻辑 —— 万一 TDX 自身就带了重复日期，
    # 这里也能拦住，图上不会出现并排两根同日 K 线
    dedup = {}
    for b in merged:
        d = b.get("date")
        if d:
            dedup[d] = b
    merged = sorted(dedup.values(), key=lambda b: b.get("date") or "")
    logger.info("指数 K 线补齐 %d 根(尾部): %s", len(extra),
                ", ".join(b["date"] for b in extra))
    return merged, True


# ============================================================
# 个股图表（选股预览侧栏）
# ============================================================
# 数据源分工（2026-12-01 实测）：
#   日/周/月 K → 通达信本地缓存（get_market_data）。个股的日线本地是齐的
#                （实测 000635/002557/002714/300498/600519 都更新到当天），
#                本地没有的股票回退新浪 stock_zh_a_daily。
#   分时       → 新浪 stock_zh_a_minute。通达信的 1 分钟线是**本地缓存**，
#                实测停在 2026-04-28（7 个月前的旧数据），不能用来画分时。
#
# ⚠️ 量纲：**个股**成交量 TDX 与新浪都是"股"，不用换算（实测
#   000635 新浪分时合计 48,961,300 == TDX 日线 48,961,300）。
#   **指数**才是"手"（TDX 手 / 新浪 股），别把两边的换算搞混。
_STOCK_CHART_TDX_PERIOD = {"day": "1d", "week": "1w", "month": "1mon"}
_STOCK_CHART_COUNT = {"day": 250, "week": 120, "month": 60}
_STOCK_CHART_PERIODS = ("day", "week", "month", "minute")

_SINA_PREFIX = {"SH": "sh", "SZ": "sz", "BJ": "bj"}

# 新浪分钟线拉一次要 5 秒，缓存 1 小时（数据是日粒度的历史，60s TTL 只会
# 让每分钟白烧一次 5s 的全量请求）
_STOCK_MINUTE_CACHE = {}
_STOCK_MINUTE_LOCK = threading.Lock()
_STOCK_MINUTE_TTL = 3600.0
_STOCK_MINUTE_MAX_ENTRIES = 8
# akshare 这个接口返回的是**全历史**（5 年 × 244 天 × 240 分钟 ≈ 29 万根）。
# 全部转成 dict 缓存，单只股票就是 ~100MB，而且条目只在 TTL 过期时被覆盖、
# 永不淘汰 —— 浏览 30 只股票就是数 GB 常驻。侧栏的日期下拉只要最近 30 天，
# 这里留 60 天余量，在转 dict **之前**先按日期截断。
_STOCK_MINUTE_KEEP_DAYS = 60
# 新浪日线兜底缓存（TDX 没有本地数据时用）
_STOCK_DAILY_CACHE = {}
_STOCK_DAILY_TTL = 300.0


def _sina_symbol(code):
    """600519.SH -> sh600519；BJ 交易所新浪支持有限，返回 None。"""
    try:
        num, mkt = code.split(".")
    except Exception:
        return None
    p = _SINA_PREFIX.get(mkt.upper())
    return (p + num) if p else None


def _fetch_stock_minute_sina(code):
    """新浪 1 分钟线（只保留最近 60 个交易日）。

    返回 [{date, open, high, low, close, volume, amount}]，失败返回 []。

    ⚠️ akshare 这个接口回来的**所有列都是字符串**，直接 sum() 会得到天文数字
    （字符串拼接），必须逐列 astype(float)。
    """
    symbol = _sina_symbol(code)
    if not symbol or not AK_OK:
        return []
    now = time.time()
    with _STOCK_MINUTE_LOCK:
        hit = _STOCK_MINUTE_CACHE.get(code)
        if hit and now - hit["ts"] < _STOCK_MINUTE_TTL:
            return hit["bars"]
    bars = []
    try:
        df = _call_akshare_silent(ak.stock_zh_a_minute, symbol=symbol,
                                  period="1", adjust="")
        if df is not None and len(df):
            for c in ("day", "open", "high", "low", "close", "volume", "amount"):
                if c in df.columns:
                    df[c] = df[c].astype(str).astype(float) if c != "day" else df[c].astype(str)
            # 先在 DataFrame 上按日期截断，再转 dict —— 截断前转 dict 的话
            # 29 万行会先变成 29 万个字典，内存峰值和耗时都白付。
            if "day" in df.columns and len(df):
                keep = sorted({str(x)[:10] for x in df["day"]})[-_STOCK_MINUTE_KEEP_DAYS:]
                keep_set = set(keep)
                df = df[df["day"].astype(str).str[:10].isin(keep_set)]
            for _, row in df.iterrows():
                bars.append({
                    "date": str(row.get("day"))[:19],
                    "open": _fnum(row.get("open")),
                    "high": _fnum(row.get("high")),
                    "low": _fnum(row.get("low")),
                    "close": _fnum(row.get("close")),
                    "volume": _fnum(row.get("volume")),
                    "amount": _fnum(row.get("amount")),
                })
    except Exception as e:
        logger.warning("新浪分时拉取失败(%s): %s", code, type(e).__name__)
        return []
    if bars:
        with _STOCK_MINUTE_LOCK:
            _STOCK_MINUTE_CACHE[code] = {"ts": now, "bars": bars}
            # LRU 淘汰：条目数超上限就删最旧的一条
            if len(_STOCK_MINUTE_CACHE) > _STOCK_MINUTE_MAX_ENTRIES:
                oldest = min(_STOCK_MINUTE_CACHE.items(),
                             key=lambda kv: kv[1]["ts"])[0]
                _STOCK_MINUTE_CACHE.pop(oldest, None)
    return bars


_STOCK_NAME_MAP = {}
_STOCK_NAME_LOCK = threading.Lock()


def _stock_name(code):
    """股票名称（代码 -> 简称）。取不到返回 ""。

    用 tdx_client.get_a_share_list()（内部有 1 小时缓存），
    这里再缓存成 dict，避免每次请求都遍历 5000+ 条。
    """
    with _STOCK_NAME_LOCK:
        if code in _STOCK_NAME_MAP:
            return _STOCK_NAME_MAP[code]
    name = ""
    try:
        for it in (tdx_client.get_a_share_list() or []):
            c = it.get("Code")
            n = it.get("Name") or ""
            if c:
                with _STOCK_NAME_LOCK:
                    _STOCK_NAME_MAP[c] = n
                if c == code:
                    name = n
    except Exception as e:
        logger.debug("取股票名称失败(%s): %s", code, type(e).__name__)
        return ""
    return name


def _is_etf_code(code):
    """是不是场内 ETF（代码前缀 51/52/56/58/15/16/18）。

    ⚠️ **ETF 的日线必须走 `fund_etf_hist_sina`** ——
    `stock_zh_a_daily` 对 ETF 会抛 `JSONDecodeError`（接口只认股票），
    于是补尾对 ETF 静默失败（2026-12-09 实测：588170 末根停在 12-07）。
    """
    c = (code or "").strip().upper()
    if "." not in c:
        return False
    num = c.split(".")[0]
    return num.startswith(("51", "52", "56", "58", "15", "16", "18"))


def _fetch_etf_daily_sina(code, count=250):
    """**场内 ETF** 的新浪日线（`ak.fund_etf_hist_sina`）。返回 bars 列表。

    ⚠️ 为什么 ETF 要单独一套（2026-12-09 实测）：
      `ak.stock_zh_a_daily(symbol='sh588170')` → **JSONDecodeError**
      （这个接口只认股票，不认 ETF）。异常被 `_call_akshare_silent` 吞掉 →
      补尾拿不到数据 → ETF 的 K 线末根停在旧日期（588170 停在 12-07）。
      `ak.fund_etf_hist_sina` 是新浪的 ETF 历史，**不复权**（字段里没有 adjust
      参数），和 TDX 的 `dividend_type="none"` 口径正好一致。
    """
    symbol = _sina_symbol(code)
    if not symbol or not AK_OK:
        return []
    now = time.time()
    cache_key = (code, int(count), "etf")
    with _STOCK_MINUTE_LOCK:
        hit = _STOCK_DAILY_CACHE.get(cache_key)
        if hit and now - hit["ts"] < _STOCK_DAILY_TTL:
            return hit["bars"]
    bars = []
    try:
        df = _call_akshare_silent(ak.fund_etf_hist_sina, symbol=symbol)
        if df is not None and len(df):
            df = df.tail(int(count))
            for _, row in df.iterrows():
                bars.append({
                    "date": str(row.get("date"))[:10],
                    "open": _fnum(row.get("open")),
                    "high": _fnum(row.get("high")),
                    "low": _fnum(row.get("low")),
                    "close": _fnum(row.get("close")),
                    "volume": _fnum(row.get("volume")),
                    "amount": _fnum(row.get("amount")),
                })
    except Exception as e:
        logger.warning("新浪ETF日线拉取失败(%s): %s", code, type(e).__name__)
        return []
    if bars:
        with _STOCK_MINUTE_LOCK:
            _STOCK_DAILY_CACHE[cache_key] = {"ts": now, "bars": bars}
    return bars


def _fetch_stock_daily_sina(code, count=250, adjust="qfq"):
    """新浪日线（TDX 本地没有该股时兜底）。返回 bars 列表。

    adjust：日/周/月 K 用前复权（qfq）；分时的"昨收"基准线必须用**不复权**
    —— 分时 bar 本身是 adjust="" 拉的不复权价，拿前复权的昨收去画基准线，
    除权除息股的基准线会画在完全错误的价位上。

    ⚠️ **ETF 走 `_fetch_etf_daily_sina`** —— `stock_zh_a_daily` 不认 ETF。
    """
    if _is_etf_code(code):
        return _fetch_etf_daily_sina(code, count)
    symbol = _sina_symbol(code)
    if not symbol or not AK_OK:
        return []
    now = time.time()
    # 缓存键必须带上 count 和 adjust：只按 code 缓存的话，
    # 先开分时（count=30）再开日线（count=250）会命中同一条，
    # 日 K 被静默截断成一个月，页面上还看不出任何异常。
    cache_key = (code, int(count), adjust)
    with _STOCK_MINUTE_LOCK:
        hit = _STOCK_DAILY_CACHE.get(cache_key)
        if hit and now - hit["ts"] < _STOCK_DAILY_TTL:
            return hit["bars"]
    end = bj_now_naive()
    start = end - timedelta(days=int(count * 1.9) + 40)
    bars = []
    try:
        df = _call_akshare_silent(
            ak.stock_zh_a_daily, symbol=symbol,
            start_date=start.strftime("%Y%m%d"), end_date=end.strftime("%Y%m%d"),
            adjust=adjust)
        if df is not None and len(df):
            for _, row in df.iterrows():
                bars.append({
                    "date": str(row.get("date"))[:10],
                    "open": _fnum(row.get("open")),
                    "high": _fnum(row.get("high")),
                    "low": _fnum(row.get("low")),
                    "close": _fnum(row.get("close")),
                    # 个股成交量：新浪与 TDX 同为"股"，不换算
                    "volume": _fnum(row.get("volume")),
                    "amount": _fnum(row.get("amount")),
                })
    except Exception as e:
        logger.warning("新浪日线拉取失败(%s): %s", code, type(e).__name__)
        return []
    if bars:
        with _STOCK_MINUTE_LOCK:
            _STOCK_DAILY_CACHE[cache_key] = {"ts": now, "bars": bars}
    return bars


def _is_hk(code):
    return (code or "").strip().upper().endswith(".HK")


def _is_crypto(code):
    """是不是加密货币（目前只有 `BTCUSDT`）。

    ⚠️ 走 `crypto_source`（只用标准库），**绝不能落到通达信链路** ——
    BTCUSDT 在 TDX / 新浪 / 腾讯那边都查不到，一旦落进去就会白烧一个 TQ 槽位。
    """
    try:
        import crypto_source
        return crypto_source.is_crypto(code)
    except Exception:
        return False


def _is_fund_code(code):
    """是不是场外基金。

    认 `005561.OT`（通达信格式，market 33「开放式基金」）和裸 `005561`。

    ⚠️ **通达信认 .OT，但本地默认没有数据**（2026-12-07 实测）：
      * `get_stock_list(market='开放式基金')` → `{"Code":"005561.OT","Name":"创金红利低波A"}` ✓
      * `get_market_data(['005561.OT'],'1d')` → **不报错**（认格式）但 **0 根**
        —— `vipdoc/ot/` 是空目录，没在客户端打开过就没数据（和港股同一机制）
      * `refresh_kline(['005561.OT'],'1d')` → 触发不了下载
      * 裸代码 `005561` → TQ 直接不认（返回 None）
    ⇒ 现在净值走 akshare；用户若在通达信里打开过该基金，本地就有数据了。
    """
    c = (code or "").strip().upper()
    if c.endswith(".OT"):
        c = c[:-3]
    return len(c) == 6 and c.isdigit()


def _fetch_hk_daily(code, count=250):
    """港股日线（akshare `stock_hk_daily`）。

    为什么不用 TDX：通达信**支持**港股（代码 `00700.HK` 实测过格式校验、
    快照和知行趋势线都能算），但它是**按需单只下载**的 ——
    数据落在 `T0002/ds_cache/31#<代码>.~~~day`，整个目录只有用户在客户端里
    打开过的那几只。没打开过的票 TQ 返回 0 根 K 线。
    而且刚下载的票**只有当天 1 根**，不够画图。
    → K 线走 akshare（全历史，3-4 秒）；TQ 只用来算知行趋势线（有数据时）。

    返回 bars（date/open/high/low/close/volume/amount），失败返回 []。
    """
    if not AK_OK:
        return []
    sym = (code or "").split(".")[0].strip()
    if not (len(sym) == 5 and sym.isdigit()):
        return []
    now = time.time()
    cache_key = (code, int(count), "qfq")
    with _STOCK_MINUTE_LOCK:
        hit = _STOCK_DAILY_CACHE.get(cache_key)
        if hit and now - hit["ts"] < _STOCK_DAILY_TTL:
            return hit["bars"]
    bars = []
    try:
        df = _call_akshare_silent(ak.stock_hk_daily, symbol=sym, adjust="qfq")
        if df is not None and len(df):
            for _, row in df.iterrows():
                bars.append({
                    "date": str(row.get("date"))[:10],
                    "open": _fnum(row.get("open")),
                    "high": _fnum(row.get("high")),
                    "low": _fnum(row.get("low")),
                    "close": _fnum(row.get("close")),
                    "volume": _fnum(row.get("volume")),
                    "amount": _fnum(row.get("amount")),
                })
            bars = bars[-int(count):]
    except Exception as e:
        logger.warning("港股日线拉取失败(%s): %s", code, type(e).__name__)
        return []
    if bars:
        with _STOCK_MINUTE_LOCK:
            _STOCK_DAILY_CACHE[cache_key] = {"ts": now, "bars": bars}
    return bars


def _stock_prev_close(code, bars, period):
    """取"昨收"（分时图要拿它画基准线）。

    日/周/月：上一根 bar 的收盘。分时：目标日期之前那个交易日的收盘。
    """
    if period in ("day", "week", "month"):
        return bars[-2]["close"] if len(bars) >= 2 else None
    # 分时：目标日之前最近一个交易日的日线收盘。
    # 必须用不复权价，和分时 bar 的口径一致（分时是 adjust="" 拉的）。
    day_bars = _fetch_stock_daily_sina(code, 30, adjust="")
    if not day_bars:
        try:
            raw = tdx_client.get_minute_bars([code], period="1d", count=5)
            day_bars = _normalize_bars((raw or {}).get(code) or {})
        except Exception:
            day_bars = []
    if not day_bars:
        return None
    target = (bars[0]["date"] or "")[:10] if bars else ""
    prev = None
    for b in day_bars:
        if b.get("date") and target and b["date"] < target:
            prev = b.get("close")
    if prev is None:
        prev = day_bars[0].get("close")
    return prev


def _aggregate_by_year(bars):
    """日K -> 年K（开=首日开/高=期间最高/低=期间最低/收=末日收/量=合计）"""
    groups = {}
    order = []
    for b in bars:
        y = (b.get("date") or "")[:4]
        if not y:
            continue
        if y not in groups:
            groups[y] = []
            order.append(y)
        groups[y].append(b)
    out = []
    for y in order:
        g = groups[y]
        highs = [x["high"] for x in g if x["high"] is not None]
        lows = [x["low"] for x in g if x["low"] is not None]
        vols = [x["volume"] for x in g if x["volume"] is not None]
        out.append({
            # 用**实际最后一个交易日**做日期，不是 "%s-12-31" ——
            # 那会造出未来日期(2026-12-31)，前端区间对齐会找不到对应 K 线
            "date": g[-1]["date"],
            "open": g[0]["open"],
            "high": max(highs) if highs else None,
            "low": min(lows) if lows else None,
            "close": g[-1]["close"],
            "volume": round(sum(vols), 4) if vols else None,
        })
    return out


def in_trading_hours(now=None):
    now = now or bj_now_naive()
    if now.weekday() > 4:
        return False
    t = now.time()
    return (dtime(9, 30) <= t <= dtime(11, 30)) or (dtime(13, 0) <= t <= dtime(15, 0))


# ============================================================
# 通达信数据源
# ============================================================

def _format_stock_row(code, name, fund_flow_dict, snapshot_dict=None):
    """格式化成前端需要的 dict: {代码, 名称, 涨跌幅, 净额}"""
    zaf = fund_flow_dict.get("ZAF") or 0
    # 净额：主力净流入，单位元 → 转亿
    zjl = fund_flow_dict.get("Zjl") or 0
    zjl_yi = zjl / YI  # 元 → 亿
    return {
        "股票代码": code,
        "股票简称": name or "",
        "涨跌幅": round(zaf, 2),
        "净额": f"{zjl_yi:.2f}亿",  # 前端 fmt 函数能识别 "亿"
        # 扩展字段（前端暂时不显示，但 API 返回供将来用）
        "_主力净流入": zjl,
        "_主力净流入_亿": round(zjl_yi, 4),
        "_换手率": fund_flow_dict.get("Fzhsl"),
        "_买撤单": fund_flow_dict.get("BCancel"),
        "_卖撤单": fund_flow_dict.get("SCancel"),
        "_封单金额": fund_flow_dict.get("FCAmo"),
        "_封单笔数": fund_flow_dict.get("FCb"),
    }


# 行业 / 概念 / 个股行情共享的缓存（每个 fetch_once 周期内只算一次全 A 股）
_PERIOD_CACHE = {
    "ts": 0.0,
    "stock_flows": [],   # 全 A 股 fund_flow list
    "stock_snaps": [],   # 全 A 股 snapshot list
    "stock_names": {},   # code -> name
    "all_codes": [],     # 全 A 股 codes
}
_SECTOR_STOCKS_CACHE = {
    "data": {},          # block_code -> {"ts": float, "codes": [..]}
}
_CACHE_TTL = 240       # 行情缓存 4 分钟（通达信全 A 股拉一次 ~80s）

# 看板复用共享缓存时的可接受年龄（秒）。
# 看板的排榜/板块聚合本来就是 240s 粒度，用同一个值最自然；
# 告警侧要求更严（60s，见 tdx_client.MARKET_FLOW_TTL）。
_MARKET_FLOW_MAX_AGE = 240
# 单轮最多自己补拉多少只 —— 补拉发生在 TQ 优先锁里，
# 一次拉几千只会把锁占住 ~80s，告警扫描插不进来
# （2026-11-23 01:00 实测：告警被饿死 → 健康缓存 fail → 交易时段重启看板）。
# 宁可这一轮少几只，下一轮再补。
# ⚠️ 这个上限**只在告警扫描也在拉的时候**才生效 —— 否则（盘后/周末只有
# 看板在拉）榜单会按残缺市场算，排名是错的。判断见 _SHARED_PULLER_WINDOW。
_MARKET_FLOW_MAX_PULL = 800
# 用多宽的窗判断"**别人**（告警扫描）是不是也在拉共享缓存"。
# 取 180s：告警扫描盘中每 ~60s 刷一轮，180s 内一定有大批条目是新鲜的；
# 而非交易时段它根本不跑，缓存里不会有新鲜条目。
# 注意统计的是 `fresh_other`（**排除看板自己拉的**）——
# 否则会自指误判：自己拉完 → 看到自己写的条目 → 以为有别人在拉 → 截断补拉。
_SHARED_PULLER_WINDOW = 180

# 全市场拉数的单飞锁：个股排榜 / 行业聚合 / 概念聚合三条路径都会调
# _get_full_market_data，原来没有锁 → 并发时**各自都去拉一遍全市场**
# （2026-12-05 实测日志里 14:54:06 相隔 14ms 出现两次
#   "全市场缓存过期 2226 只" + "全 A 股数据缓存刷新 flows=3800"）。
_MARKET_FETCH_LOCK = threading.Lock()


def _get_full_market_data():
    """
    一次 fetch_once 周期内共享的全 A 股数据。
    TTL: 4 分钟（与 fetch_interval 一致 + 容错）。
    """
    global _PERIOD_CACHE
    now = time.time()
    if _PERIOD_CACHE["ts"] and (now - _PERIOD_CACHE["ts"]) < _CACHE_TTL:
        return _PERIOD_CACHE

    if not TDX_OK:
        return _PERIOD_CACHE

    # 单飞：并发调用排队，后来者直接用先到者拉出来的结果，不再拉第二遍
    with _MARKET_FETCH_LOCK:
        now = time.time()
        if _PERIOD_CACHE["ts"] and (now - _PERIOD_CACHE["ts"]) < _CACHE_TTL:
            return _PERIOD_CACHE
        return _fetch_full_market_data_locked()


def _fetch_full_market_data_locked():
    """真正拉全市场（调用方必须已持有 _MARKET_FETCH_LOCK）。"""
    global _PERIOD_CACHE
    now = time.time()
    try:
        if not tdx_client.health_check():
            tdx_client.init(force=True)
        sl = tdx_client.get_a_share_list()
        codes = [s["Code"] for s in sl if s["Code"].endswith((".SH", ".SZ"))]
        names = {s["Code"]: s["Name"] for s in sl}

        # 全 A 股资金流：**优先复用共享缓存**。
        # 告警监控为了做异动检测，拉的是同一批 get_more_info 结果
        # （同一只股票的 Zjl/ZAF/现价），两边各拉一遍就是白翻一倍 TQ 调用，
        # 还互相抢 TQ 锁（2026-12-05 长尾清理）。
        # 这里只对"缓存里没有 / 已经过期"的 code 发 TQ 调用。
        hits, stale = tdx_client.market_flow_cache_get(
            codes, max_age=_MARKET_FLOW_MAX_AGE)
        flows = list(hits.values())
        if stale:
            # 补拉上限只在**别人也在拉**时才生效 ——
            # 共享缓存里有 180s 内刷过的条目 = 告警扫描正在跑，它会把这批
            # 也刷掉，看板没必要自己抢 TQ 锁全拉一遍。
            # 反过来（缓存整体都过期 = 只有看板在拉）时必须一次拉全，
            # 否则榜单会按**残缺的市场**算，排名直接是错的
            # （2026-12-05 实测踩到：非交易时段告警扫描不跑，
            #   看板每轮只拉 800/5226，板块聚合接着报"缺 4426 只"）。
            stats = tdx_client.market_flow_cache_stats(fresh_age=_SHARED_PULLER_WINDOW)
            someone_else = stats.get("fresh_other", 0) > 0
            if someone_else and len(stale) > _MARKET_FLOW_MAX_PULL:
                logger.info("全市场缓存过期 %d 只，告警扫描正在刷新，本轮只补拉前 %d 只",
                            len(stale), _MARKET_FLOW_MAX_PULL)
                stale = stale[:_MARKET_FLOW_MAX_PULL]
            pulled = tdx_client.batch_fund_flow(stale, max_workers=4, timeout=240)
            tdx_client.market_flow_cache_put(pulled, source="dashboard")
            flows.extend(pulled)
        # 原来这里还批量拉一遍全市场 snapshot（5226 次 TQ 调用），
        # 但结果只写进 _PERIOD_CACHE["stock_snaps"]、**从来没有被读过**
        # （_format_stock_row 的 snapshot 参数也没人传）—— 纯浪费：
        # 每轮多花约 30s，还挤占 TQ 连接（2026-11-22 巡检 P2-1）。
        # 需要个股快照的地方走单只调用即可。
        snaps = []

        _PERIOD_CACHE.update({
            "ts": now,
            "stock_flows": flows,
            "stock_snaps": snaps,
            "stock_names": names,
            "all_codes": codes,
        })
        logger.info("全 A 股数据缓存刷新: flows=%d（复用 %d / 现拉 %d）",
                    len(flows), len(hits), len(flows) - len(hits))
    except Exception as e:
        logger.exception("_get_full_market_data 失败")
    return _PERIOD_CACHE


def fetch_individual_flows_tdx(top_n=30):
    """
    从通达信拿全 A 股资金流，按 Zjl 排序，取 TOP。
    使用共享缓存 _get_full_market_data。
    """
    if not TDX_OK:
        return [], [], "tdx_client 不可用"
    try:
        cache = _get_full_market_data()
        flows = cache["stock_flows"]
        names = cache["stock_names"]
        if not flows:
            # 空缓存 = 拉取失败/连接未就绪，返回明确 err，
            # 让调用方（_fetch_via_tdx）区别于"拉到数据但资金流全 0"
            return [], [], "tdx 全 A 股资金流为空（拉取失败或连接未就绪）"
        valid = [f for f in flows if f.get("Zjl") is not None]
        valid.sort(key=lambda x: x.get("Zjl", 0), reverse=True)
        top = [_format_stock_row(f["code"], names.get(f["code"], ""), f)
               for f in valid[:top_n]]
        bottom = [_format_stock_row(f["code"], names.get(f["code"], ""), f)
                  for f in valid[-top_n:][::-1]]
        return top, bottom, None
    except Exception as e:
        logger.exception("fetch_individual_flows_tdx 失败")
        return [], [], str(e)


def _get_sector_stocks_cached(block_code):
    """获取板块成分股，按 block_code 各自记 ts 的 4 分钟缓存"""
    now = time.time()
    entry = _SECTOR_STOCKS_CACHE["data"].get(block_code)
    if entry and (now - entry["ts"]) < _CACHE_TTL:
        return entry["codes"]
    stocks = tdx_client.get_sector_stocks(block_code)
    codes = [s["Code"] for s in stocks if isinstance(s, dict)
             and s.get("Code", "").endswith((".SH", ".SZ"))]
    _SECTOR_STOCKS_CACHE["data"][block_code] = {"ts": now, "codes": codes}
    time.sleep(0.02)
    return codes


def fetch_sector_aggregate_tdx(prefix_filter=None, top_n=15, max_sectors=500):
    """
    对板块做资金流聚合：取板块 → 成分股 → 各股 Zjl 求和 → 排序。
    使用共享缓存避免重复拉全 A 股行情。
    """
    if not TDX_OK:
        return [], "tdx_client 不可用"
    try:
        sectors = tdx_client.get_sectors()

        if prefix_filter:
            sectors = [s for s in sectors if s["Code"].split(".")[0].startswith(prefix_filter)]

        total_sectors = len(sectors)
        sectors = sectors[:max_sectors]
        if total_sectors > max_sectors:
            logger.warning("板块聚合被截断: %d/%d 参与排行（max_sectors=%d）",
                           len(sectors), total_sectors, max_sectors)
        logger.info("聚合板块数: %d (前缀=%s)", len(sectors), prefix_filter)

        # 1) 拿所有板块的成分股（带缓存）
        all_codes = set()
        sec_to_codes = {}
        for sec in sectors:
            try:
                codes = _get_sector_stocks_cached(sec["Code"])
                sec_to_codes[sec["Code"]] = codes
                all_codes.update(codes)
            except Exception as e:
                logger.debug("板块 %s 成分股失败: %s", sec["Code"], e)
                sec_to_codes[sec["Code"]] = []

        logger.info("涉及唯一股票数: %d", len(all_codes))

        # 2) 共享缓存里取
        cache = _get_full_market_data()
        flow_by_code = {f["code"]: f for f in cache["stock_flows"]}
        cache_codes = set(flow_by_code.keys())
        missing = all_codes - cache_codes
        if missing:
            logger.info("板块 %s 缺 %d 只, 单独补拉", prefix_filter, len(missing))
            # 同样走共享缓存：先看告警扫描是不是已经拉过了
            hits, stale = tdx_client.market_flow_cache_get(
                list(missing), max_age=_MARKET_FLOW_MAX_AGE)
            for f in hits.values():
                flow_by_code[f["code"]] = f
            if stale:
                # 同上：上限只在告警扫描也在拉时才生效，
                # 否则（只有看板在拉）必须补齐，否则板块聚合按残缺数据算
                stats = tdx_client.market_flow_cache_stats(fresh_age=_SHARED_PULLER_WINDOW)
                if stats.get("fresh_other", 0) > 0 and len(stale) > _MARKET_FLOW_MAX_PULL:
                    stale = stale[:_MARKET_FLOW_MAX_PULL]
                extra = tdx_client.batch_fund_flow(stale, max_workers=4, timeout=90)
                tdx_client.market_flow_cache_put(extra, source="dashboard")
                for f in extra:
                    flow_by_code[f["code"]] = f

        # 3) 聚合
        rows = []
        for sec in sectors:
            codes = sec_to_codes.get(sec["Code"], [])
            if not codes:
                continue
            flows = [flow_by_code[c] for c in codes if c in flow_by_code]
            if not flows:
                continue
            total_zjl = sum(f.get("Zjl", 0) or 0 for f in flows)
            zafs = [f.get("ZAF") for f in flows if f.get("ZAF") is not None]
            avg_zaf = sum(zafs) / len(zafs) if zafs else 0
            rows.append({
                "行业": sec["Name"],
                "行业-涨跌幅": round(avg_zaf, 2),
                "净额": f"{total_zjl / YI:.2f}亿",
                "_主力净流入_亿": round(total_zjl / YI, 4),
                "_成分股数": len(codes),
            })

        rows.sort(key=lambda x: x["_主力净流入_亿"], reverse=True)
        return rows, None
    except Exception as e:
        logger.exception("fetch_sector_aggregate_tdx 失败")
        return [], str(e)


def fetch_industry_top_tdx(top_n=15):
    """行业资金流排行"""
    rows, err = fetch_sector_aggregate_tdx(prefix_filter=INDUSTRY_PREFIXES, top_n=top_n)
    bottom_n = DEFAULT_FETCH_INDUSTRY_BOTTOM_N
    return rows[:top_n], rows[-bottom_n:][::-1] if len(rows) >= bottom_n else [], err


def fetch_concept_top_tdx(top_n=15):
    """概念资金流排行"""
    rows, err = fetch_sector_aggregate_tdx(prefix_filter=CONCEPT_PREFIXES, top_n=top_n)
    bottom_n = DEFAULT_FETCH_CONCEPT_BOTTOM_N
    return rows[:top_n], rows[-bottom_n:][::-1] if len(rows) >= bottom_n else [], err


# ============================================================
# akshare 兜底（保留原有逻辑）
# ============================================================

def parse_money_to_yi(v):
    if v is None or v == "":
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(",", "")
    try:
        if "亿" in s:
            return float(s.replace("亿", ""))
        if "万" in s:
            return float(s.replace("万", "")) / 1e4
        return float(s)
    except (ValueError, TypeError):
        return 0.0


def sort_by_money(df, col, ascending=False):
    if df is None or df.empty or col not in df.columns:
        return df
    return df.assign(_sort=df[col].apply(parse_money_to_yi)).sort_values(
        "_sort", ascending=ascending
    ).drop(columns=["_sort"]).reset_index(drop=True)


# 同花顺个股资金流页面列名（按位置截取）。
# akshare 官方 stock_fund_flow_individual 对列数写死，10jqka 偶有脏页
# （列数不同的表）混进 concat 就会 ValueError: Length mismatch，
# 因此这里自己分页拉取，逐页校验列数、跳过脏页。
_THS_INDIVIDUAL_COLS = ["序号", "股票代码", "股票简称", "最新价", "涨跌幅",
                        "换手率", "流入资金", "流出资金", "净额", "成交额"]
_THS_PERIOD_COLS = ["序号", "股票代码", "股票简称", "最新价", "阶段涨跌幅",
                    "连续换手率", "资金流入净额"]


# 同花顺 hexin-v 签名用的 MiniRacer 引擎：模块级缓存一个实例，
# 避免每页请求都新建引擎（冷启动约百毫秒级）。MiniRacer 非线程安全，调用加锁。
_THS_JS_LOCK = threading.Lock()
_THS_JS_ENGINE = None


def _ths_signed_headers(referer=None):
    """生成同花顺 hexin-v 签名请求头（复用 akshare 内置 ths.js）。"""
    global _THS_JS_ENGINE
    from akshare.stock_feature.stock_fund_flow import _get_file_content_ths, py_mini_racer
    with _THS_JS_LOCK:
        if _THS_JS_ENGINE is None:
            _THS_JS_ENGINE = py_mini_racer.MiniRacer()
            _THS_JS_ENGINE.eval(_get_file_content_ths("ths.js"))
        hexin_v = _THS_JS_ENGINE.call("v")
    return {
        "Accept": "text/html, */*; q=0.01",
        "hexin-v": hexin_v,
        "Host": "data.10jqka.com.cn",
        "Referer": referer or "http://data.10jqka.com.cn/funds/hyzjl/",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "Chrome/90.0.4430.85 Safari/537.36",
        "X-Requested-With": "XMLHttpRequest",
    }


def _ths_page_num(session, url, referer=None, attempts=3):
    """请求同花顺列表页并解析「1/N」总页数。

    ⚠️ 被限流/反爬时同花顺返回的是验证页（没有 span.page_info），
    以前直接 `.text` 会抛 AttributeError: 'NoneType' object has no attribute 'text'
    （2026-12-16 实测：AKShare 的 stock_fund_flow_concept / industry 同款写法也会炸）。
    这里每次重试都重新签发 hexin-v，最终失败给出带 status/长度的明确错误。
    """
    from bs4 import BeautifulSoup
    last_status, last_len, last_exc = None, 0, None
    for attempt in range(attempts):
        try:
            r = session.get(url, headers=_ths_signed_headers(referer), timeout=15)
            last_status, last_len = r.status_code, len(r.text)
            soup = BeautifulSoup(r.text, features="lxml")
            span = soup.find(name="span", attrs={"class": "page_info"})
            if span is not None:
                parts = (span.text or "").strip().split("/")
                if len(parts) == 2:
                    try:
                        n = int(parts[1].strip())
                        if n > 0:
                            return n
                    except ValueError:
                        pass
            last_exc = None
        except Exception as e:  # 网络抖动也重试
            last_exc = e
        if attempt < attempts - 1:
            time.sleep(0.6 * (attempt + 1))
    if last_exc is not None:
        raise RuntimeError("同花顺页面请求失败: %s" % last_exc)
    raise RuntimeError(
        "同花顺页面未返回 page_info（可能被限流/反爬，status=%s, len=%s）"
        % (last_status, last_len))


def _ths_fetch_table(session, page_url, col_names, page_num, label,
                     referer=None, strip_pct_cols=None):
    """抓取同花顺分页表格：逐页校验列数、跳过脏页、单页失败重试一次。"""
    import pandas as pd
    from io import StringIO

    frames = []
    bad_pages = 0
    for page in range(1, page_num + 1):
        got = None
        for attempt in range(2):          # 单页失败重试一次（重签 hexin-v）
            try:
                r = session.get(page_url.format(page),
                                headers=_ths_signed_headers(referer), timeout=15)
                dfs = pd.read_html(StringIO(r.text))
                if dfs and not dfs[0].empty and dfs[0].shape[1] >= len(col_names):
                    got = dfs[0].iloc[:, :len(col_names)]
                    break
            except Exception:
                pass
            if attempt == 0:
                time.sleep(0.3)
        if got is None:
            bad_pages += 1
        else:
            frames.append(got)
    if bad_pages:
        logger.warning("%s：跳过 %d/%d 个脏页", label, bad_pages, page_num)
    if not frames:
        raise RuntimeError("%s：%d 个页面全部拉取失败" % (label, page_num))
    big_df = pd.concat(frames, ignore_index=True)
    big_df.columns = col_names
    if strip_pct_cols:
        for c in strip_pct_cols:
            if c in big_df.columns:
                big_df[c] = pd.to_numeric(
                    big_df[c].astype(str).str.strip().str.rstrip("%"), errors="coerce")
    if "序号" in big_df.columns:
        big_df = big_df.drop(columns=["序号"])
    return big_df


def fetch_ths_fund_flow_individual(symbol="即时"):
    """同花顺个股资金流排行（列数宽容版，替代 ak.stock_fund_flow_individual）。

    symbol: "即时" / "3日排行" / "5日排行" / "10日排行" / "20日排行"。
    返回 DataFrame；全部页面失败时抛异常（由调用方记入 *_error）。
    """
    import requests

    if symbol == "即时":
        first_url = "http://data.10jqka.com.cn/funds/ggzjl/field/code/order/desc/ajax/1/free/1/"
        page_url = "http://data.10jqka.com.cn/funds/ggzjl/field/zdf/order/desc/page/{}/ajax/1/free/1/"
        col_names = _THS_INDIVIDUAL_COLS
    else:
        board = {"3日排行": 3, "5日排行": 5, "10日排行": 10, "20日排行": 20}.get(symbol)
        if board is None:
            raise ValueError(f"未知 symbol: {symbol}")
        first_url = "http://data.10jqka.com.cn/funds/ggzjl/field/code/order/desc/ajax/1/free/1/"
        page_url = f"http://data.10jqka.com.cn/funds/ggzjl/board/{board}/field/zdf/order/desc/page/{{}}/ajax/1/free/1/"
        col_names = _THS_PERIOD_COLS

    session = requests.Session()  # 复用 TCP 连接，逐页重连太浪费
    referer = "http://data.10jqka.com.cn/funds/ggzjl/"
    page_num = _ths_page_num(session, first_url, referer=referer)
    return _ths_fetch_table(session, page_url, col_names, page_num,
                            "同花顺个股资金流(%s)" % symbol, referer=referer)


# 同花顺行业 / 概念资金流页面列名（与 AKShare 的输出列名对齐，前端按名取数）
_THS_BOARD_COLS = ["序号", "行业", "行业指数", "行业-涨跌幅", "流入资金", "流出资金",
                   "净额", "公司家数", "领涨股", "领涨股-涨跌幅", "当前价"]
_THS_BOARD_PERIOD_COLS = ["序号", "行业", "公司家数", "行业指数", "阶段涨跌幅",
                          "流入资金", "流出资金", "净额"]
_THS_BOARD_PATHS = {
    "industry": ("hyzjl", "http://data.10jqka.com.cn/funds/hyzjl/", "行业"),
    "concept": ("gnzjl", "http://data.10jqka.com.cn/funds/gnzjl/", "概念"),
}


def fetch_ths_fund_flow_board(kind="industry", symbol="即时"):
    """同花顺行业 / 概念资金流排行（替代 ak.stock_fund_flow_industry / concept）。

    AKShare 官方实现的问题（2026-12-16 报错 "akshare concept: 'NoneType' object
    has no attribute 'text'" 的根源）：
      1. 首页被限流时 `soup.find(..., class_="page_info")` 返回 None，紧接着
         取 `.text` 抛 AttributeError；
      2. 每翻一页都新建 MiniRacer 引擎重跑 ths.js，且请求没有 timeout。
    这里与 fetch_ths_fund_flow_individual 共用同一套签名 / 重试 / 脏页跳过逻辑，
    列名与 AKShare 保持一致（前端用「行业」「行业-涨跌幅」「净额」）。
    """
    import requests

    cfg = _THS_BOARD_PATHS.get(kind)
    if not cfg:
        raise ValueError(f"未知板块类型: {kind}")
    path, referer, label_cn = cfg
    if symbol == "即时":
        first_url = f"http://data.10jqka.com.cn/funds/{path}/field/tradezdf/order/desc/ajax/1/free/1/"
        page_url = f"http://data.10jqka.com.cn/funds/{path}/field/tradezdf/order/desc/page/{{}}/ajax/1/free/1/"
        col_names = _THS_BOARD_COLS
        strip_pct_cols = ["行业-涨跌幅", "领涨股-涨跌幅"]
    else:
        board = {"3日排行": 3, "5日排行": 5, "10日排行": 10, "20日排行": 20}.get(symbol)
        if board is None:
            raise ValueError(f"未知 symbol: {symbol}")
        first_url = f"http://data.10jqka.com.cn/funds/{path}/field/tradezdf/order/desc/ajax/1/free/1/"
        page_url = f"http://data.10jqka.com.cn/funds/{path}/board/{board}/field/tradezdf/order/desc/page/{{}}/ajax/1/free/1/"
        col_names = _THS_BOARD_PERIOD_COLS
        strip_pct_cols = None

    session = requests.Session()
    page_num = _ths_page_num(session, first_url, referer=referer)
    return _ths_fetch_table(session, page_url, col_names, page_num,
                            "同花顺%s资金流(%s)" % (label_cn, symbol),
                            referer=referer, strip_pct_cols=strip_pct_cols)


def fetch_akshare_fallback():
    """通达信失败时用 akshare 兜底"""
    if not AK_OK:
        return None
    snap = {
        "stock_top": [], "stock_bottom": [],
        "industry_top": [], "industry_bottom": [],
        "concept_top": [], "concept_bottom": [],
        "source": "akshare",
    }
    try:
        df = fetch_ths_fund_flow_individual("即时")
        if df is not None and not df.empty:
            df = df.drop_duplicates(subset=["股票代码"], keep="first")
            top = sort_by_money(df, "净额", ascending=False).head(20)
            bot = sort_by_money(df, "净额", ascending=True).head(10)
            snap["stock_top"] = top.fillna("").to_dict(orient="records")
            snap["stock_bottom"] = bot.fillna("").to_dict(orient="records")
    except Exception as e:
        snap["stock_error"] = str(e)

    try:
        df = fetch_ths_fund_flow_board("industry", "即时")
        if df is not None and not df.empty:
            df = df.drop_duplicates(subset=["行业"], keep="first")
            top = sort_by_money(df, "净额", ascending=False).head(20)
            bot = sort_by_money(df, "净额", ascending=True).head(8)
            snap["industry_top"] = top.fillna("").to_dict(orient="records")
            snap["industry_bottom"] = bot.fillna("").to_dict(orient="records")
    except Exception as e:
        snap["industry_error"] = str(e)

    try:
        df = fetch_ths_fund_flow_board("concept", "即时")
        if df is not None and not df.empty:
            df = df.drop_duplicates(subset=["行业"], keep="first")
            top = sort_by_money(df, "净额", ascending=False).head(15)
            bot = sort_by_money(df, "净额", ascending=True).head(5)
            snap["concept_top"] = top.fillna("").to_dict(orient="records")
            snap["concept_bottom"] = bot.fillna("").to_dict(orient="records")
    except Exception as e:
        snap["concept_error"] = str(e)

    return snap


# 近 N 日累计资金流排行（akshare 同花顺源）
_AKSHARE_PERIOD_MAP = {
    "3d": "3日排行",
    "5d": "5日排行",
    "10d": "10日排行",
}


def fetch_akshare_period(period: str):
    """拉取"近 N 日排行"快照（period ∈ {3d,5d,10d}）.

    返回 {stock_top, stock_bottom, source, period, error}
    """
    if not AK_OK:
        return None
    sym = _AKSHARE_PERIOD_MAP.get(period)
    if not sym:
        return None
    out = {"period": period, "source": "akshare", "stock_top": [], "stock_bottom": [], "error": None}
    try:
        df = fetch_ths_fund_flow_individual(sym)
        if df is not None and not df.empty:
            df = df.drop_duplicates(subset=["股票代码"], keep="first")
            top = sort_by_money(df, "资金流入净额", ascending=False).head(20)
            bot = sort_by_money(df, "资金流入净额", ascending=True).head(10)
            out["stock_top"] = top.fillna("").to_dict(orient="records")
            out["stock_bottom"] = bot.fillna("").to_dict(orient="records")
    except Exception as e:
        out["error"] = f"{period} stock: {e}"
        logger.warning("fetch_akshare_period(%s) 失败: %s", period, e)
    return out


def sum_period_amount(rows, key=None):
    """对快照中每行的净额列求和（亿元）。自动识别"净额"与"资金流入净额"两种字段名。"""
    total = 0.0
    for r in rows or []:
        # 优先 "资金流入净额"（3/5/10日排行），fallback "净额"（即时）
        v = r.get("资金流入净额") if key is None else r.get(key, 0)
        if v in (None, "", 0):
            v = r.get("净额", 0)
        try:
            s = str(v).strip().replace(",", "")
            if "亿" in s:
                total += float(s.replace("亿", ""))
            elif "万" in s:
                total += float(s.replace("万", "")) / 1e4
            else:
                total += float(s) if s else 0.0
        except (ValueError, TypeError):
            pass
    return round(total, 2)


def build_period_compare():
    """合并 1d/3d/5d/10d 四个时间分段的 TOP 流入/流出累计总额 + 近5日明细。"""
    # 1d = 即时（即"当日"）
    periods = ["1d", "3d", "5d", "10d"]
    x_labels = ["当日", "近3日", "近5日", "近10日"]
    inflow_totals = []
    outflow_totals = []
    errors = {}

    # 1d 来自 LATEST["stock_top/bottom"]（即 fetch_once 填的当日）
    with DATA_LOCK:
        top_1d = list(LATEST.get("stock_top", []))
        bot_1d = list(LATEST.get("stock_bottom", []))
        period_cache = {k: dict(v) for k, v in LATEST.get("period", {}).items()}

    inflow_totals.append(sum_period_amount(top_1d))
    outflow_totals.append(abs(sum_period_amount(bot_1d)))

    for p in ("3d", "5d", "10d"):
        snap = period_cache.get(p, {})
        inflow_totals.append(sum_period_amount(snap.get("stock_top", [])))
        outflow_totals.append(abs(sum_period_amount(snap.get("stock_bottom", []))))
        if snap.get("error"):
            errors[p] = snap["error"]

    return {
        "x_labels": x_labels,
        "inflow_totals": inflow_totals,  # 亿元
        "outflow_totals": outflow_totals,  # 亿元（取绝对值）
        "periods": periods,
        "errors": errors,
        "top_inflow_5d": period_cache.get("5d", {}).get("stock_top", [])[:10],
        "top_outflow_5d": period_cache.get("5d", {}).get("stock_bottom", [])[:10],
    }


# ============================================================
# 主拉数
# ============================================================

def _accumulate_error(snapshot, prefix, err):
    """统一错误字段拼接：'stock: ... | industry: ...' 风格。

    - err 为 None/空：不拼接
    - snapshot['error'] 已存在：在尾部追加 ' | prefix: err'
    - 不存在：以 'prefix: err' 开头

    异常会被 _classify_error 贴上简短标签（NETWORK/TIMEOUT/SCHEMA/UNKNOWN），
    便于 dashboard 顶部 errEl 显示具体类别。
    """
    if err is None or err == "":
        return
    s = str(err)
    if snapshot.get("error"):
        snapshot["error"] = f"{snapshot['error']} | {prefix}: {s}"
    else:
        snapshot["error"] = f"{prefix}: {s}"


# 异常分类 → 简短 code，方便日志与 dashboard 区分问题
_ERROR_CODE_MAP = [
    (ConnectionError, "NETWORK"),
    (TimeoutError, "TIMEOUT"),
    (PermissionError, "AUTH"),
    (KeyError, "SCHEMA"),
    (ValueError, "SCHEMA"),
    (TypeError, "SCHEMA"),
    (OSError, "NETWORK"),
]


def _classify_error(err) -> str:
    """把异常归到 NETWORK/TIMEOUT/AUTH/SCHEMA/UNKNOWN 之一。

    用于在快照 error 字段前加 [CODE] 前缀，便于 dashboard 与日志快速分类。
    """
    if err is None:
        return "UNKNOWN"
    for exc_type, code in _ERROR_CODE_MAP:
        if isinstance(err, exc_type):
            return code
    return "UNKNOWN"


def _has_real_money(rows):
    """检查 rows 中是否有任何一行的净额不是 0/None（用于探测 tdx 资金流全 0 的 fallback 触发）。"""
    if not rows:
        return False
    for r in rows:
        m = r.get("净额")
        if m is None:
            continue
        if isinstance(m, str):
            if "亿" in m:
                try:
                    v = float(m.replace("亿", "").strip())
                    if abs(v) > 0.001:
                        return True
                except ValueError:
                    pass
        elif isinstance(m, (int, float)) and abs(m) > 0.001:
            return True
    return False


# history series 上限：避免长期跑 series key 单调增长
MAX_SERIES_KEYS = 500
SERIES_ZERO_STREAK_THRESHOLD = 30  # 连续 N 个 None 视为可淘汰
# 各 series 连续 None 计数（模块级，随 history 生命周期；淘汰/新增 key 时同步清理）
_SERIES_ZERO_STREAK: dict = {}


def _push_series(target_dict, name, value, zero_streak_map):
    """单 series 追加 + 长度裁剪 + key 上限保护。

    zero_streak_map 跨轮累积每个 series 连续 None 的次数，用于淘汰掉榜 series。
    """
    if not isinstance(name, str) or not name:
        return
    if name not in target_dict:
        if len(target_dict) >= MAX_SERIES_KEYS:
            # 优先淘汰：连续 None 数 >= 阈值的 series
            drop_key = next((k for k, n in zero_streak_map.items()
                             if n >= SERIES_ZERO_STREAK_THRESHOLD), None)
            if not drop_key:
                # 否则踢最早的 key（dict 插入有序）
                drop_key = next(iter(target_dict), None)
            if drop_key:
                target_dict.pop(drop_key, None)
                zero_streak_map.pop(drop_key, None)
        # 新 series 的历史空位由调用方（_commit_snapshot_and_history）预填 None
        target_dict[name] = []
    target_dict[name].append(value)
    if value is None or value == 0:
        zero_streak_map[name] = zero_streak_map.get(name, 0) + 1
    else:
        zero_streak_map[name] = 0
    # 用 del 实现原地裁剪，避免 O(N) 拷贝
    if len(target_dict[name]) > HISTORY_MAX:
        del target_dict[name][:len(target_dict[name]) - HISTORY_MAX]


def _fetch_via_tdx(now):
    """阶段 1：通达信主路径拉数。

    返回 (snapshot_partial, tdx_used, tdx_no_fund_flow)：
    - snapshot_partial 含 stock_top/bottom, industry_top/bottom, concept_top/bottom
    - tdx_used=False 表示整个 tdx 失败（调用方应走 akshare fallback）
    - tdx_no_fund_flow=True 表示 tdx 跑通但资金流全 0（仍调用 akshare 但 source="mixed"）
    """
    snapshot = {}
    if not TDX_OK:
        return snapshot, False, False
    tdx_no_fund_flow = False
    # 抢占 TQ 优先权（最多等 30s）—— 告警兜底扫描每分钟打 ~5000 次 TQ 调用，
    # 会把看板自己的拉数饿死（2026-11-23 01:00 实测：拉数失败 → 健康缓存 fail
    # → keepalive 连续 3 次误判 → 交易时段重启看板）
    if not tdx_client.acquire_tq(priority=True, timeout=60):
        logger.warning("[bg] 等不到 TQ 优先锁（60s），本轮让位给告警扫描")
        return snapshot, False, False
    try:
        stock_top, stock_bot, stock_err = fetch_individual_flows_tdx(top_n=DEFAULT_FETCH_STOCK_TOP_N)
        snapshot["stock_top"] = stock_top
        snapshot["stock_bottom"] = stock_bot
        _accumulate_error(snapshot, "stock", stock_err)

        ind_top, ind_bot, err = fetch_industry_top_tdx(top_n=DEFAULT_FETCH_INDUSTRY_TOP_N)
        snapshot["industry_top"] = ind_top
        snapshot["industry_bottom"] = ind_bot
        _accumulate_error(snapshot, "industry", err)

        con_top, con_bot, err = fetch_concept_top_tdx(top_n=DEFAULT_FETCH_CONCEPT_TOP_N)
        snapshot["concept_top"] = con_top
        snapshot["concept_bottom"] = con_bot
        _accumulate_error(snapshot, "concept", err)

        # 探测：tdx 跑通但所有净额都是 0 → fallback 到 akshare。
        # 仅当个股拉取本身成功（stock_err 为空）时才判"全 0"——
        # 拉取失败不能计入 noflow 粘性跳过，否则真实连接故障会被错误归因。
        if stock_err is None and not (
            _has_real_money(stock_top) or _has_real_money(ind_top) or _has_real_money(con_top)
        ):
            logger.warning(
                "tdx 资金流全 0（TQ server 未下发资金流分类数据，level-1 客户端常见），fallback 到 akshare"
            )
            tdx_no_fund_flow = True
        return snapshot, True, tdx_no_fund_flow
    except Exception as e:
        logger.exception("通达信主路径失败，切换 akshare 兜底")
        _accumulate_error(snapshot, f"tdx[{_classify_error(e)}]", e)
        return snapshot, False, False
    finally:
        tdx_client.release_tq()


def _fetch_via_akshare_fallback(snapshot):
    """阶段 2：akshare 兜底拼接。

    仅覆写资金流相关 key，保留 tdx 的行情快照（如果有）。
    返回是否成功。
    """
    fb = fetch_akshare_fallback()
    if not fb:
        _accumulate_error(snapshot, "akshare", "也不可用")
        return False
    for k in ("stock_top", "stock_bottom", "industry_top", "industry_bottom",
              "concept_top", "concept_bottom"):
        if fb.get(k):
            snapshot[k] = fb[k]
    _accumulate_error(snapshot, "akshare stock", fb.get("stock_error"))
    _accumulate_error(snapshot, "akshare industry", fb.get("industry_error"))
    _accumulate_error(snapshot, "akshare concept", fb.get("concept_error"))
    return True


def _compose_snapshot(now):
    """阶段 1+2：组合 snapshot 顶层字段（timestamp/is_trading/error/source）。"""
    return {
        "timestamp": now.strftime("%Y-%m-%d %H:%M:%S"),
        "is_trading": in_trading_hours(now),
        "error": None,
        "source": "tdx",
    }


def _commit_snapshot_and_history(snapshot):
    """阶段 4：单 DATA_LOCK 内原子完成 history 追加 + LATEST 替换。

    P3-1：把 history 与 snapshot 写入合并到同一临界区，避免
    HTTP /api/trend 在中间窗口期看到「时间戳已跳但 series 未更新」的撕裂。
    """
    if not any(snapshot.get(k) for k in ("stock_top", "stock_bottom", "industry_top",
                                          "industry_bottom", "concept_top", "concept_bottom")):
        logger.debug("本次 fetch 数据全空，保留 LATEST 已有数据")
        return False

    now_ts = bj_now_naive().strftime("%H:%M:%S")
    # 非交易时段**不写 history**（前端审查 P1）：
    #   ① 休市时的墙钟时间（如 23:08）映射到 X 轴域外 → 曲线被裁掉，
    #      表现为"有坐标轴、无曲线"；
    #   ② history 的 timestamps 从不按日重置，周一的点和周二的点会落在同一批
    #      时钟刻度上，折线在 x=240→0 之间来回跳，看着像日内剧烈波动。
    # 榜单/KPI 仍然照常更新（休市时页面照常有数据），只是不污染分时曲线。
    in_session = in_trading_hours()
    if not in_session:
        logger.debug("[hist] 非交易时段，跳过 history 追加（避免跨日/出域采样点）")
    with DATA_LOCK:
        # market_net：top/bottom 在板块总数较少时可能重叠，按行业名去重后求和
        seen_ind = set()
        market_net = 0.0
        for r in snapshot.get("industry_top", []) + snapshot.get("industry_bottom", []):
            nm = str(r.get("行业", ""))
            if nm in seen_ind:
                continue
            seen_ind.add(nm)
            market_net += parse_money_to_yi(r.get("净额"))
        market_net = round(market_net, 2)
        LATEST["market_net"] = market_net

        if in_session:
            # ---- history 追加（一次性提交）----
            hist = LATEST["history"]
            hist["timestamps"].append(now_ts)
            if len(hist["timestamps"]) > HISTORY_MAX:
                del hist["timestamps"][:len(hist["timestamps"]) - HISTORY_MAX]
            n_ts = len(hist["timestamps"]) - 1

            def _push_group(group_key, rows, name_field, limit):
                """追加一组 series：在榜的写值，掉榜的旧 key 补 None 保持与 timestamps 对齐。"""
                target = hist[group_key]
                seen = set()
                for r in rows[:limit]:
                    name = str(r.get(name_field, ""))
                    if not name:
                        continue
                    if name not in target:
                        target[name] = [None] * n_ts  # 新 series 预填历史空位
                    _push_series(target, name, parse_money_to_yi(r.get("净额")), _SERIES_ZERO_STREAK)
                    seen.add(name)
                for name in list(target.keys()):
                    if name not in seen:
                        _push_series(target, name, None, _SERIES_ZERO_STREAK)

            _push_group("industry", snapshot.get("industry_top", []), "行业", IND_TOP_N)
            _push_group("stock", snapshot.get("stock_top", []), "股票代码", STOCK_TOP_N)
            _push_group("concept", snapshot.get("concept_top", []), "行业", CONCEPT_TOP_N)

            hist["market"].append(market_net)
            if len(hist["market"]) > HISTORY_MAX:
                del hist["market"][:len(hist["market"]) - HISTORY_MAX]

        # ---- LATEST 替换（同一锁内，紧跟 history）----
        for k in ("timestamp", "stock_top", "stock_bottom", "industry_top", "industry_bottom",
                 "concept_top", "concept_bottom", "is_trading", "error", "source"):
            LATEST[k] = snapshot.get(k)
    return True


def fetch_once():
    """拉一次完整数据，存到 LATEST（线程安全）。

    P3-1 原子化后流程：
      1. _fetch_via_tdx + _fetch_via_akshare_fallback → 组装 snapshot
      2. _commit_snapshot_and_history → 单 DATA_LOCK 内一次性 history + LATEST
    """
    with FETCH_LOCK:
        now = bj_now_naive()
        # 关停中 → 不再开始新一轮拉数（让正在跑的那轮成为最后一轮，
        # 这样 close() 的 drain 才有机会归零 → 槽位干净归还）
        if _SHUTDOWN.is_set():
            logger.info("[bg] 关停中，跳过本轮拉数")
            return
        snapshot = _compose_snapshot(now)

        # === 阶段 1：TDX 主路径（资金流持续全 0 时粘性跳过）===
        skip_left = _TDX_NOFLOW["skip_until"] - time.time()
        if TDX_OK and skip_left > 0:
            logger.info("[bg] TDX 资金流持续全 0，本轮跳过 TDX 主拉（%ds 后重试）", int(skip_left))
            # ⚠️ **tdx_used 必须是 True**（2026-12-09 修复误报）：
            #    「因为资金流全 0 而**主动跳过** TDX 主拉」说明 **TQ 连接是好的**，
            #    只是这轮没必要拉。之前这里写 False → 落到下面的失败分支 →
            #    连续 2 轮后 `_set_tdx_health("fail")` → keepalive 判定
            #    「看板连不上通达信」→ 飞书误报 + 连续 3 次后**重启看板**
            #    （又是一次 TQ 槽位泄漏风险）。
            #    tdx_no_fund_flow=True 仍会走 akshare 兜底、source 仍是 mixed ✓
            tdx_snap, tdx_used, tdx_no_fund_flow = {}, True, True
        else:
            tdx_snap, tdx_used, tdx_no_fund_flow = _fetch_via_tdx(now)
            if tdx_used and tdx_no_fund_flow:
                _TDX_NOFLOW["streak"] += 1
                if _TDX_NOFLOW["streak"] >= TDX_NOFLOW_STREAK:
                    _TDX_NOFLOW["skip_until"] = time.time() + TDX_NOFLOW_RETRY_SECONDS
                    logger.warning(
                        "[bg] TDX 资金流连续 %d 轮全 0，%ds 内跳过 TDX 主拉（akshare 兜底）",
                        _TDX_NOFLOW["streak"], TDX_NOFLOW_RETRY_SECONDS,
                    )
            elif tdx_used:
                _TDX_NOFLOW["streak"] = 0
                _TDX_NOFLOW["skip_until"] = 0.0
        snapshot.update(tdx_snap)
        # === 阶段 1.5：akshare 兜底（TDX 失败 / TDX 资金流全 0）===
        if not tdx_used or tdx_no_fund_flow:
            akshare_ok = _fetch_via_akshare_fallback(snapshot)
            if tdx_no_fund_flow:
                snapshot["source"] = "mixed(tdx+akshare)" if akshare_ok else "tdx"
            elif not tdx_used:
                snapshot["source"] = "akshare" if akshare_ok else "tdx"

        # === 更新 TQ 状态缓存（/api/health 只读它，不做实时 TQ 调用）===
        # tdx_used=True 即表示 TQ 连接可用 —— 资金流全 0 是 level-1 客户端的
        # 限制（不下发分类数据），不是连接故障，不能报 fail。
        if tdx_used:
            _TDX_FAIL_STREAK["n"] = 0
            _set_tdx_health("ok")
        else:
            # 单轮失败**不立即判死**：可能是 TQ 正忙（告警扫描占用）。
            # 连续 2 轮失败才报 fail；再叠加 keepalive 自己的 3 次容忍，
            # 真实故障要 6 轮拉数失败（约 18 分钟）才触发重启 —— 避免
            # 交易时段因为偶发忙碌把看板重启掉（2026-11-23 01:00 实测）。
            _TDX_FAIL_STREAK["n"] = int(_TDX_FAIL_STREAK.get("n", 0)) + 1
            if _TDX_FAIL_STREAK["n"] < 2:
                _set_tdx_health("busy", error="本轮 TQ 拉取失败（可能 TQ 正忙）")
            elif tdx_client.tq_busy():
                _set_tdx_health("busy", error="TQ 正被告警扫描占用")
            elif tdx_client.tq_connected():
                # ⚠️ **TQ 连接是活的**，只是这一轮没取到数据（不是连接故障）。
                #    之前这里直接报 fail → keepalive 判定「看板连不上通达信」
                #    → 飞书误报 + 连续 3 次后**重启看板**（又是槽位泄漏风险）。
                #    2026-12-09 实测：TDX 资金流全 0 时主动跳过主拉，
                #    被算成"失败"，连续两轮就误报一次。
                _TDX_FAIL_STREAK["n"] = 0
                _set_tdx_health("ok",
                                error="TDX 本轮未取到数据（连接正常），已走 akshare 兜底")
            else:
                _set_tdx_health("fail", error="TQ 连接不可用，已走 akshare 兜底")

        # === 阶段 2+3：history 累积 + LATEST 替换，单 DATA_LOCK 内原子提交 ===
        _commit_snapshot_and_history(snapshot)


def background_loop(interval=60, stop_event=None):
    """后台线程：每 interval 秒拉一次（通达信比 akshare 慢，间隔拉长到 60s）

    hang 恢复策略：fetch_once 整轮超时后，下一轮前强制 init(force=True)
    重建 TDX 连接——否则一次 hang 会让旧连接一直僵死到下次定时重连。
    """
    print(f"[bg] started, interval={interval}s, source={'tdx' if TDX_OK else 'akshare'}", flush=True)
    if stop_event is None:
        stop_event = threading.Event()
    # 超时可辨识哨兵：fetch_once 正常返回也是 None，
    # 用 default=None 会把每一轮都误判为超时（历史上"连续 N 轮超时"全为此假阳性）
    fetch_timeout = object()
    # 两个计数器必须分开（巡检 P1-7）：
    #   real_timeouts  = 本轮拉数**真的**超时了 → 才允许强制重建连接
    #   skipped_rounds = 只是因为上一轮的僵尸线程占着 FETCH_LOCK 而跳过本轮（不是超时）
    # 之前共用一个计数器，导致"仅因上一轮超时"就触发 init(force=True) 强断 TQ ——
    # 而旧线程还在用这条连接时重建连接，正是通达信客户端崩溃的诱因。
    real_timeouts = 0
    skipped_rounds = 0
    while not stop_event.is_set():
        # 非交易时段降频：收盘后仍每 180s 扫全市场 5000+ 只是白烧 TQ 带宽，
        # 还会拉长 hang 窗口（巡检 P1-6）。改成 1 小时一轮，页面数据照样有
        # （TDX 主拉只要 ~20s），但不再持续压 TQ。
        in_session = in_trading_hours()
        wait_s = interval if in_session else max(interval, OFFHOURS_FETCH_INTERVAL)
        if real_timeouts > 0 and TDX_OK:
            # 上一轮真的 hang 过：旧连接可能已僵死，强制重连（init 本身也包超时，防止卡在这里）
            logger.warning("[bg] 连续 %d 轮超时，强制重建 TDX 连接", real_timeouts)
            ok = _call_with_timeout(lambda: tdx_client.init(force=True), timeout=30, default=False,
                                    label="background_loop.init(force=True)")
            logger.warning("[bg] TDX 强制重连%s", "成功" if ok else "失败")
        # 上一轮若 watchdog 超时，僵尸 fetch 线程可能仍持有 FETCH_LOCK——
        # 此时再跑一轮必然再次超时（连锁超时死循环）。探测到占用则跳过本轮。
        if not FETCH_LOCK.acquire(blocking=False):
            skipped_rounds += 1
            _set_tdx_health("busy", error="上一轮拉数仍在进行中")
            logger.warning("[bg] FETCH_LOCK 仍被上一轮占用，跳过本轮（连续 %d 轮跳过）", skipped_rounds)
            if stop_event.wait(timeout=wait_s):
                break
            continue
        FETCH_LOCK.release()
        # 整轮 watchdog：fetch_once 在 daemon 线程里跑，超时则放弃本轮（保留 LATEST 旧值）
        watchdog = _call_with_timeout(fetch_once, timeout=interval - 5, default=fetch_timeout, label="background_loop.fetch_once")
        if watchdog is fetch_timeout:
            real_timeouts += 1
            _set_tdx_health("busy", error="本轮拉数超过 watchdog 时限")
            logger.warning("[bg] 本轮拉数超过 %ds watchdog 超时（连续 %d 轮）", interval - 5, real_timeouts)
        else:
            real_timeouts = 0
        # 间隔睡眠，但能被 stop_event 立即唤醒
        if stop_event.wait(timeout=wait_s):
            break
    print("[bg] stopped", flush=True)


# 后台线程：每 600s 拉一次近 N 日累计（akshare 接口，慢）
PERIOD_FETCH_INTERVAL = 600  # 10 分钟

# 非交易时段的全市场拉取间隔（秒）。收盘后没必要每 180s 扫 5000+ 只：
# 白烧 TQ 带宽，还拉长 hang 窗口（2026-11-22 巡检 P1-6）。
OFFHOURS_FETCH_INTERVAL = 3600  # 1 小时


def period_background_loop(interval=PERIOD_FETCH_INTERVAL, stop_event=None):
    print(f"[bg-period] started, interval={interval}s", flush=True)
    if stop_event is None:
        stop_event = threading.Event()
    time.sleep(8)  # 启动后稍等，避免与主拉数同时
    while not stop_event.is_set():
        for period in ("3d", "5d", "10d"):
            if stop_event.is_set():
                break
            try:
                t0 = time.time()
                snap = fetch_akshare_period(period)
                if snap and not snap.get("error"):
                    with DATA_LOCK:
                        LATEST["period"][period] = {
                            "stock_top": snap["stock_top"],
                            "stock_bottom": snap["stock_bottom"],
                            "error": snap.get("error"),
                            "updated": bj_now_naive().strftime("%Y-%m-%d %H:%M:%S"),
                        }
                    print(f"[bg-period] {period} done in {time.time()-t0:.1f}s "
                          f"(top={len(snap['stock_top'])}, bot={len(snap['stock_bottom'])})", flush=True)
                elif snap:
                    # 拉取失败：只更新 error/updated，保留上一轮数据，避免瞬时抖动清空榜单
                    with DATA_LOCK:
                        LATEST["period"][period]["error"] = snap.get("error")
                        LATEST["period"][period]["updated"] = bj_now_naive().strftime("%Y-%m-%d %H:%M:%S")
                    print(f"[bg-period] {period} failed, keep last data: {snap.get('error')}", flush=True)
                else:
                    print(f"[bg-period] {period} skipped (akshare unavailable)", flush=True)
            except Exception as e:
                print(f"[bg-period] {period} error: {e}", flush=True)
            if stop_event.wait(timeout=2):
                break  # 错峰间能被 stop_event 立即唤醒
        if stop_event.wait(timeout=interval):
            break
    print("[bg-period] stopped", flush=True)


# 每日收盘快照：每日 15:30 后保存当日 TOP10 流入/流出，环形缓冲近 10 天
DAILY_MAX_DAYS = 10
DAILY_SAVE_HOUR = 15  # 15:00 后（实际 15:30 后才会触发第一次）
DAILY_SAVE_MINUTE = 30


def save_daily_summary_if_due():
    """检查今日是否已收盘且未保存过，是则保存一次。"""
    now = bj_now_naive()
    # 周末不保存
    if now.weekday() > 4:
        return False
    if now.hour < DAILY_SAVE_HOUR or (now.hour == DAILY_SAVE_HOUR and now.minute < DAILY_SAVE_MINUTE):
        return False
    date_key = now.strftime("%Y-%m-%d")
    with DATA_LOCK:
        if date_key in LATEST["daily_summaries"]:
            return False
        top = list(LATEST.get("stock_top", []))[:10]
        bot = list(LATEST.get("stock_bottom", []))[:10]
        ind_top = list(LATEST.get("industry_top", []))[:10]
        ind_bot = list(LATEST.get("industry_bottom", []))[:10]
        con_top = list(LATEST.get("concept_top", []))[:15]
        con_bot = list(LATEST.get("concept_bottom", []))[:15]
    if not top and not bot:
        return False
    inflow_total = sum_period_amount(top)
    outflow_total = abs(sum_period_amount(bot))
    with DATA_LOCK:
        LATEST["daily_summaries"][date_key] = {
            "stock_top": top,
            "stock_bottom": bot,
            "industry_top": ind_top,
            "industry_bottom": ind_bot,
            "concept_top": con_top,
            "concept_bottom": con_bot,
            "inflow_total": inflow_total,
            "outflow_total": outflow_total,
            "saved_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        }
        # 环形缓冲：保留最近 N 天
        keys = sorted(LATEST["daily_summaries"].keys())
        if len(keys) > DAILY_MAX_DAYS:
            for k in keys[:-DAILY_MAX_DAYS]:
                LATEST["daily_summaries"].pop(k, None)
    print(f"[daily-snapshot] 已保存 {date_key} inflow={inflow_total}亿 outflow={outflow_total}亿", flush=True)
    return True


def daily_snapshot_loop(interval=60, stop_event=None):
    """每分钟检查一次是否需要保存当日快照。"""
    print(f"[daily-snapshot] started, interval={interval}s", flush=True)
    if stop_event is None:
        stop_event = threading.Event()
    if stop_event.wait(timeout=30):
        return
    while not stop_event.is_set():
        try:
            save_daily_summary_if_due()
        except Exception as e:
            print(f"[daily-snapshot] error: {e}", flush=True)
        if stop_event.wait(timeout=interval):
            break
    print("[daily-snapshot] stopped", flush=True)


# ====== HTTP 服务 ======
class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    """线程化 HTTP 服务：每个请求一个 daemon 线程。

    适合 I/O 密集型的看板场景（dashboard.html + 多个 /api/* JSON）。
    与父类 HTTPServer 不同：Handler.do_GET 不再阻塞其它连接。
    daemon_threads=True 让 Ctrl+C 时不必 join 每个线程。
    """
    daemon_threads = True


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        # 屏蔽 BaseHTTPRequestHandler 默认的 stderr access log（刷屏且无级别）
        pass

    def _is_loopback(self) -> bool:
        """判断请求是否来自本机回环。

        用真实 TCP 对端地址判断，**不读** X-Forwarded-For / Host ——
        那两个头是客户端可以伪造的，伪造了就能从外网调本机接口。
        """
        client_ip = self.client_address[0] if self.client_address else ""
        return client_ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

    def _same_origin_ok(self) -> bool:
        """CSRF 防护：POST 的来源必须是本机页面。

        为什么只判 loopback 不够：浏览器发起的跨站请求，TCP 对端**就是**本机
        （受害者自己开着看板）。任何网页只要
        `fetch('http://127.0.0.1:8765/api/shutdown', {method:'POST'})`
        就能让看板重启 —— 每重启一次烧一个 TQ 槽位，4 个烧光通达信就废了。

        浏览器在跨站 POST 上一定会带 Origin，所以：
        - 有 Origin → 必须是本机回环来源，否则拒绝；
        - 只有 Referer → 同样必须是本机来源；
        - 两个都没有 → 放行（非浏览器调用方：watchdog / curl / 计划任务
          用 urllib 发请求，本来就不带这两个头）。
        """
        allowed = {
            f"http://127.0.0.1:{DASHBOARD_PORT}",
            f"http://localhost:{DASHBOARD_PORT}",
            f"http://[::1]:{DASHBOARD_PORT}",
        }
        origin = (self.headers.get("Origin") or "").strip().rstrip("/")
        if origin:
            return origin in allowed
        referer = (self.headers.get("Referer") or "").strip()
        if referer:
            from urllib.parse import urlsplit
            try:
                parts = urlsplit(referer)
            except ValueError:
                return False
            if not parts.netloc:
                return False
            return f"{parts.scheme}://{parts.netloc}" in allowed
        return True

    # POST 路由白名单 —— ⚠️ 必须显式列举，不能退化成"任何 /api/* 都放行"
    _POST_ROUTES = {
        "/api/shutdown": "_serve_shutdown",
        "/api/feishu/test": "_serve_feishu_test",
        "/api/watchlist/add": "_serve_watchlist_add",
        "/api/watchlist/remove": "_serve_watchlist_remove",
        "/api/watchlist/ops": "_serve_watchlist_ops",
        "/api/watchlist/ops/delete": "_serve_watchlist_ops_delete",
        "/api/watchlist/remind": "_serve_watchlist_remind",
    }

    def do_POST(self):
        """POST 接口：优雅关停 + 飞书推送自检 + 自选监控写操作（都仅限本机 loopback）。

        /api/shutdown 为什么需要它：通达信每个 TQ mode 只有一个槽位，持有它的
        进程被强杀时槽位不会释放（init 直接返回"返回ID小于0"）——每重启一次看板
        就烧掉一个槽位，4 个烧光后 TQ 就再也起不来。走优雅退出（关线程 +
        tdx_client.close()）才会正常归还槽位。keepalive 重启看板前先调这里。
        """
        from urllib.parse import urlsplit
        route = urlsplit(self.path).path
        if not self._same_origin_ok():
            logger.warning("拒绝跨站 POST: %s Origin=%r", route, self.headers.get("Origin"))
            self._send_json_response(
                403, {"ok": False, "code": 403, "error": "cross_origin_forbidden"})
            return
        if route.startswith("/api/") and not self._auth_ok():
            self._send_json_response(
                401,
                {"ok": False, "code": 401, "error": "unauthorized",
                 "message": "需要 Authorization: Bearer <token>"},
                extra_headers={"WWW-Authenticate": "Bearer"},
            )
            return

        handler = self._POST_ROUTES.get(route)
        if not handler:
            self._send_json_response(404, {"ok": False, "code": 404, "error": "not_found"})
            return
        # ⚠️ loopback 检查放在各 handler 内部（照 /api/shutdown 的做法）——
        #    提到公共位置会改变 /api/feishu/test 的既有行为。
        getattr(self, handler)()

    def _serve_shutdown(self):
        if not self._is_loopback():
            logger.warning("拒绝非本机的关停请求: %s", self.client_address)
            self._send_json_response(403, {"ok": False, "code": 403, "error": "forbidden"})
            return
        self._send_json_response(200, {"ok": True, "action": "shutdown"})
        threading.Thread(target=_trigger_shutdown, daemon=True).start()

    # ---------- POST body 读取（全仓原先零先例） ----------
    _MAX_BODY = 64 * 1024

    def _read_json_body(self):
        """读并解析 JSON 请求体。返回 (obj, None) 或 (None, (status, error, message))。

        ⚠️ 必须读满 Content-Length（read 可能短读）—— 就算当前 protocol_version
        是 HTTP/1.0（响应后关连接、不存在请求串扰），读满也是唯一正确做法；
        将来升 HTTP/1.1 时不读满会立刻变成真漏洞。
        ⚠️ 上限 64KB + 超限置 close_connection —— 不读超限 body 就直接响应，
        对端会以为发送成功。
        """
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            return None, (411, "length_required", "缺少 Content-Length")
        try:
            n = int(raw_len)
        except (TypeError, ValueError):
            return None, (400, "bad_content_length", "Content-Length 非法")
        if n < 0 or n > self._MAX_BODY:
            self.close_connection = True
            return None, (413, "body_too_large",
                          "请求体超过 %d 字节" % self._MAX_BODY)
        buf = bytearray()
        while len(buf) < n:
            chunk = self.rfile.read(min(65536, n - len(buf)))
            if not chunk:
                return None, (400, "body_truncated", "请求体不完整")
            buf += chunk
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype and ctype != "application/json":
            return None, (415, "unsupported_media_type",
                          "Content-Type 必须是 application/json")
        try:
            obj = json.loads(buf.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None, (400, "bad_json", "请求体不是合法 JSON")
        if not isinstance(obj, dict):
            return None, (400, "bad_json", "请求体必须是 JSON 对象")
        return obj, None

    def _serve_feishu_test(self):
        """POST /api/feishu/test — 发一条测试卡片到飞书，验证推送链路

        仅限本机 loopback + 走可选 Bearer 鉴权。用途：随时确认"飞书到底通没通"，
        不用等交易时段产生真实异动。
        """
        if not self._is_loopback():
            logger.warning("拒绝非本机的飞书测试请求: %s", self.client_address)
            self._send_json_response(403, {"ok": False, "code": 403, "error": "forbidden"})
            return
        try:
            import feishu_push
        except Exception as e:
            self._send_json_response(500, {"ok": False, "code": 500,
                                           "error": "feishu_push_unavailable",
                                           "message": str(e)})
            return
        if not feishu_push.is_configured():
            self._send_json_response(200, {
                "ok": False, "code": 200, "error": "not_configured",
                "message": "未配置飞书通道（.env 里填 FEISHU_APP_ID/FEISHU_APP_SECRET/"
                           "FEISHU_CHAT_ID，或设 STOCK_FLOW_FEISHU_WEBHOOK）",
            })
            return
        try:
            # 2026-12-07 精简：自检是**手动触发**的，收到就说明通了 ——
            # 压成一行，别铺三行。
            queued = feishu_push.notify_system(
                "✅ 飞书推送自检",
                ["%s · 通道 %s" % (
                    datetime.now(BJ_TZ).strftime("%H:%M:%S"),
                    feishu_push.channel_name())],
                level="ok",
            )
        except Exception as e:
            logger.error("飞书自检推送失败: %s", e)
            self._send_json_response(500, {"ok": False, "code": 500,
                                           "error": "push_failed"})
            return
        self._send_json_response(200, {"ok": bool(queued), "queued": bool(queued),
                                       "channel": feishu_push.channel_name()})

    def _send_json_response(self, status, payload, extra_headers=None):
        """统一 JSON 响应出口（含错误响应）。

        - 锁外序列化：调用方在持锁时仅构造 dict，序列化放到此方法内
        - 错误统一形态 `{ok: False, code, error}`，前端可按 code 判断
        - wfile.write 包 try/except，断连时不抛 stacktrace
        """
        try:
            data = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        except (TypeError, ValueError) as e:
            logger.warning("_send_json_response 序列化失败: %s", e)
            data = b'{"ok":false,"code":500,"error":"serialization_failed"}'
            status = 500
        self._send_json_data(status, data, extra_headers)

    def _send_json_data(self, status, data: bytes, extra_headers=None):
        """发送已序列化的 JSON 字节（供锁内完成序列化的调用方使用）。"""
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            # CORS 默认不发（同源即可）。原来固定 "*" —— 任意外部页面都能跨域
            # 读本机看板数据（巡检 P2-25）。确有跨域需求时用
            # DASHBOARD_CORS_ORIGIN 显式指定来源。
            if CORS_ORIGIN:
                self.send_header("Access-Control-Allow-Origin", CORS_ORIGIN)
                self.send_header("Vary", "Origin")
            self.send_header("Cache-Control", "no-store")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            # 客户端断开（页面刷新 / fetch abort）属于正常路径
            logger.debug("client disconnected during response: %s", self.path)
        except OSError as e:
            logger.warning("send failed (%s): %s", self.path, e)

    def _send_not_found(self):
        """统一 404 响应：API 路径返 JSON，文件路径返 HTML。"""
        if self.path.startswith("/api/"):
            self._send_json_response(404, {"ok": False, "code": 404, "error": "not_found", "path": self.path})
        else:
            self.send_error(404)

    def _auth_ok(self) -> bool:
        """可选的 Bearer token 鉴权。

        DASHBOARD_TOKEN 未设置（默认）→ 完全不鉴权，不打断现有调用与前端；
        设置后 → /api/* 必须带 `Authorization: Bearer <token>`。
        用 hmac.compare_digest 做常数时间比较，避免时序侧信道。
        """
        if not API_TOKEN:
            return True
        hdr = self.headers.get("Authorization", "") or ""
        if not hdr.startswith("Bearer "):
            return False
        import hmac
        # 两边都先编码：compare_digest 传 str 时要求纯 ASCII，
        # token 里带中文就直接 TypeError → 客户端收到空连接而不是 401。
        return hmac.compare_digest(hdr[7:].strip().encode("utf-8"),
                                   API_TOKEN.encode("utf-8"))

    def do_GET(self):
        # 路由匹配前先剥掉 query string —— 否则 "/api/data?t=1" 会被当成
        # 未知路径（非白名单静态文件）直接 404，前端加个 cache-buster
        # 就整页取不到数据（2026-11-22 巡检 P1-3，实测 /api/data?t=1 → 404）
        from urllib.parse import urlsplit
        route = urlsplit(self.path).path
        # 可选鉴权：只保护 /api/*（静态页面本身不含数据）
        if route.startswith("/api/") and not self._auth_ok():
            self._send_json_response(
                401,
                {"ok": False, "code": 401, "error": "unauthorized",
                 "message": "需要 Authorization: Bearer <token>"},
                extra_headers={"WWW-Authenticate": "Bearer"},
            )
            return
        # ---- 页面路由（一级导航 + 四个二级页）----
        #   /          index.html      一级导航页
        #   /fund      dashboard.html  二级：A 股资金流实时看板（降级）
        #   /select    select.html     二级：综合选股（开盘倒计时组件在这里）
        #   /watch     watch.html      二级：自选监控
        #   /backtest  backtest.html   二级：策略回测（页面骨架，内容待补充）
        if route == "/" or route == "/index.html":
            self._serve_file("index.html", "text/html; charset=utf-8")
        elif route == "/fund" or route == "/dashboard.html":
            self._serve_file("dashboard.html", "text/html; charset=utf-8")
        elif route == "/select" or route == "/select.html":
            self._serve_file("select.html", "text/html; charset=utf-8")
        elif route == "/watch" or route == "/watch.html":
            self._serve_file("watch.html", "text/html; charset=utf-8")
        elif route == "/backtest" or route == "/backtest.html":
            self._serve_file("backtest.html", "text/html; charset=utf-8")
        elif route == "/api/data":
            self._serve_json()
        elif route == "/api/history":
            self._serve_history()
        elif route == "/api/trend":
            self._serve_trend()
        elif route == "/api/version":
            self._send_json_response(200, {"ok": True, "version": __version__})
        elif route == "/api/health":
            self._serve_health()
        elif route == "/api/alerts":
            self._serve_alerts()
        elif route == "/api/feishu/status":
            self._serve_feishu_status()
        elif route == "/api/select/summary":
            self._serve_select_summary()
        elif route.startswith("/api/minute"):
            self._serve_minute()
        elif route.startswith("/api/index/kline"):
            self._serve_index_kline()
        elif route.startswith("/api/stock/chart"):
            self._serve_stock_chart()
        elif route.startswith("/api/oamv/intraday"):
            self._serve_oamv_intraday()
        elif route.startswith("/api/oamv/bands"):
            self._serve_oamv_bands()
        elif route.startswith("/api/oamv/push-status"):
            self._serve_oamv_push_status()
        elif route.startswith("/api/indicator"):
            self._serve_indicator()
        # 通达信客户端的「刷新数据」命令（TPythClient.dll 的 ReFreshCacheAll）
        elif route == "/api/tdx/refresh":
            self._serve_tdx_refresh()
        elif route == "/api/tdx/stocklist":
            self._serve_tdx_stocklist()
        elif route.startswith("/api/data/period_compare"):
            self._serve_period_compare()
        elif route.startswith("/api/data/daily_top"):
            self._serve_daily_top()
        elif route.startswith("/api/data/latest"):
            self._serve_latest_snapshot()
        elif route.startswith("/api/data/period"):
            self._serve_period()
        # ⚠️ 自选监控：用**精确等号**（不是 startswith）——
        #    /api/watchlist 与 /api/watchlist/search 前缀冲突，靠顺序保证太脆
        elif route == "/api/watchlist":
            self._serve_watchlist()
        elif route == "/api/watchlist/search":
            self._serve_watchlist_search()
        elif route == "/api/watchlist/position":
            self._serve_watchlist_position()
        # 自选动态：各自选标的的当日（或前一有效交易日）分时涨跌幅
        elif route == "/api/watchlist/dynamics":
            self._serve_watchlist_dynamics()
        # 提醒事件（给 web toast 拉未读）—— 同样用精确等号
        elif route == "/api/reminders":
            self._serve_reminders()
        # 提醒类型元数据（前端渲染勾选框/徽章用）—— 单一真相源是 remind_calc
        elif route == "/api/remind/types":
            self._serve_remind_types()
        # ---- 东方财富主力资金（Top20 实时动态 / 多周期 / 全市场排行）----
        # ⚠️ 全部走 em_flow（只用标准库），**不碰通达信、不占 TQ 槽位**。
        elif route in ("/api/em/ranking", "/api/em/top20-flow",
                       "/api/em/top20-multi", "/api/em/top20-board",
                       "/api/em/board-multi", "/api/em/board-daily", "/api/em/stock-daily",
                       "/api/em/heatmap", "/api/em/search"):
            self._serve_em(route)
        else:
            # 兜底：仅放行显式白名单内的静态文件（前端实际需要的资源）。
            # 任何 dotfile（.env/.git/...）、源码、未列名文件一律 404，
            # 防止 0.0.0.0 绑定时被局域网任意文件读。
            from urllib.parse import unquote
            name = unquote(route.lstrip("/"))
            _STATIC_WHITELIST = {
                "dashboard.html": "text/html; charset=utf-8",
                "index.html": "text/html; charset=utf-8",
                "select.html": "text/html; charset=utf-8",
                "watch.html": "text/html; charset=utf-8",
                "backtest.html": "text/html; charset=utf-8",
                "common.css": "text/css; charset=utf-8",
                "common.js": "application/javascript; charset=utf-8",
                "clock.js": "application/javascript; charset=utf-8",
                "drawer.js": "application/javascript; charset=utf-8",
                "drawer.css": "text/css; charset=utf-8",
                "em_panels.js": "application/javascript; charset=utf-8",
                "em_panels.css": "text/css; charset=utf-8",
                "heatmap.js": "application/javascript; charset=utf-8",
                "watch_dyn.js": "application/javascript; charset=utf-8",
                "watch_dyn.css": "text/css; charset=utf-8",
                "stock_flow.js": "application/javascript; charset=utf-8",
                "stock_flow.css": "text/css; charset=utf-8",
                "echarts.min.js": "application/javascript; charset=utf-8",
                "mock_data.js": "application/javascript; charset=utf-8",
                "favicon.ico": "image/x-icon",
            }
            if (".." in name or "\\" in name or "/" in name
                    or name.startswith(".") or name not in _STATIC_WHITELIST):
                logger.warning("拒绝非白名单静态文件请求: %s", self.path)
                self._send_not_found()
                return
            self._serve_file(name, _STATIC_WHITELIST[name])

    def _serve_period(self):
        """GET /api/data/period?p=3d|5d|10d — 近 N 日累计资金流排行"""
        from urllib.parse import urlparse, parse_qs
        qs = parse_qs(urlparse(self.path).query)
        period = (qs.get("p", ["3d"])[0] or "3d").strip()
        if period not in ("3d", "5d", "10d"):
            period = "3d"
        with DATA_LOCK:
            payload = dict(LATEST["period"].get(period, {}))
        self._send_json_response(200, {"period": period, **payload})

    def _serve_minute(self):
        """GET /api/minute?code=600519.SH&period=1m&count=240 — 单股/板块 K线/分时数据。

        数据源（2026-12-10 改造）：
        - **日内周期（1m/5m/15m/30m/1h）→ 外部 API**（新浪 → 腾讯 → 通达信陈旧兜底）
          原因：通达信客户端的分钟数据下载停更了（lc1 停在 2026-04-28、fzline 停在
          2026-03-27），且 TQ 的分钟数据**完全由本地文件支撑** —— 实测把 lc1 改名后
          立刻返回 count=0，客户端也不重建文件，没有服务器兜底。
        - **日K及以上（1d/1w/1mon）→ 通达信**（TDX 只保留日K及以上，那正是它的活）

        响应新增 source / stale / stale_until / note 四个字段（不破坏原有字段）：
          source       sina | tencent | tdx-stale | tdx
          stale        是不是降级来的陈旧数据
          stale_until  陈旧数据的最后更新日期
          note         人类可读说明（前端显示）
        """
        from urllib.parse import urlparse, parse_qs
        qs = parse_qs(urlparse(self.path).query)
        code = (qs.get("code", [""])[0] or "").strip().upper()
        period = (qs.get("period", ["1m"])[0] or "1m").strip().lower()
        if not code or not _CODE_PATTERN.match(code):
            self._send_json_response(400, {"ok": False, "code": 400, "error": "invalid_code",
                                           "message": "code 需形如 600519.SH / 000001.SZ / 880952.SH"})
            return
        if period not in MINUTE_PERIODS:
            self._send_json_response(400, {"ok": False, "code": 400, "error": "invalid_period",
                                           "message": f"period 仅支持 {list(MINUTE_PERIODS)}"})
            return
        count = None
        raw_count = (qs.get("count", [""])[0] or "").strip()
        if raw_count:
            try:
                count = max(1, min(int(raw_count), 2000))
            except (ValueError, TypeError):
                self._send_json_response(400, {"ok": False, "code": 400, "error": "invalid_count",
                                               "message": "count 需为正整数"})
                return

        # ---------- 日内周期：外部 API ----------
        if period in MINUTE_EXTERNAL_PERIODS:
            if not MINUTE_SRC_OK:
                self._send_json_response(503, {"ok": False, "code": 503,
                                               "error": "minute_source_unavailable",
                                               "message": "分钟数据源模块不可用"})
                return

            def _tdx_fallback():
                """外部源全挂时的兜底：通达信本地缓存（陈旧，但比空图强）。"""
                if not TDX_OK:
                    return None
                try:
                    raw = tdx_client.get_minute_bars([code], period=period, count=count)
                except Exception as e:
                    logger.warning("分钟降级取数异常(%s/%s): %s", code, period, type(e).__name__)
                    return None
                if not raw:
                    return None
                return raw.get(code) or None

            try:
                shape, source, stale, stale_until, note = minute_source.fetch_minute_bars(
                    code, period, count or 240, tdx_fallback=_tdx_fallback)
            except Exception as e:
                logger.warning("外部分钟源异常(%s/%s): %s", code, period, type(e).__name__)
                shape, source, stale, stale_until, note = None, "", False, None, "分钟数据获取失败"
            if not shape:
                self._send_json_response(503, {"ok": False, "code": 503,
                                               "error": "minute_unavailable",
                                               "message": note or "分钟数据源均不可用"})
                return
            self._send_json_response(200, {
                "ok": True,
                "stock": code,
                "period": period,
                "count": len(shape.get("timestamps") or []),
                "data": shape,
                "source": source,
                "stale": bool(stale),
                "stale_until": stale_until,
                "note": note,
            })
            return

        # ---------- 日K及以上：通达信 ----------
        if not TDX_OK:
            self._send_json_response(503, {"ok": False, "code": 503, "error": "tdx_unavailable",
                                           "message": "tdx_client 不可用"})
            return
        try:
            bars = tdx_client.get_minute_bars([code], period=period, count=count)
        except Exception as e:
            # 细节只写日志，不回显给客户端 —— 异常原文里含本机路径/DLL 细节
            # （巡检 P2-5）
            logger.warning("get_minute_bars 异常: %s", e)
            self._send_json_response(503, {"ok": False, "code": 503, "error": "tdx_error",
                                           "message": "分时数据获取失败"})
            return
        if bars is None:
            self._send_json_response(503, {"ok": False, "code": 503, "error": "tdx_unavailable",
                                           "message": "通达信 TQ 调用失败或超时"})
            return
        data = bars.get(code) or {"timestamps": []}
        self._send_json_response(200, {
            "ok": True,
            "stock": code,
            "period": period,
            "count": len(data.get("timestamps", [])),
            "data": data,
            "source": "tdx",
            "stale": False,
            "stale_until": None,
            "note": "数据源 通达信",
        })

    def _serve_index_kline(self):
        """GET /api/index/kline?code=000001.SH&period=day|week|month|year

        大盘概览用的指数K线。数据源：通达信本地已下载数据(tq.get_market_data)。
        year 没有原生周期 —— 取日K按自然年聚合(开=首日开/高=期间最高/低=期间最低/收=末日收)。
        """
        from urllib.parse import urlparse, parse_qs
        qs = parse_qs(urlparse(self.path).query)
        code = (qs.get("code", [""])[0] or "").strip().upper()
        period = (qs.get("period", ["day"])[0] or "day").strip().lower()
        # ind 可以是逗号分隔的多个：zhixing / macd
        _inds = set(x.strip() for x in
                    (qs.get("ind", [""])[0] or "").split(",") if x.strip())
        want_zhixing = "zhixing" in _inds
        want_macd = "macd" in _inds
        want_brick = "brick" in _inds
        # 公式参数（M1~M4），不给就用公式的缺省值 14,28,57,114
        zxt_arg = (qs.get("arg", [""])[0] or "").strip()
        if zxt_arg and not _FORMULA_ARG_PATTERN.match(zxt_arg):
            zxt_arg = ""
        if code not in INDEX_CODES:
            self._send_json_response(400, {"ok": False, "code": 400, "error": "invalid_code",
                                           "message": "code 仅支持 %s"
                                                      % " / ".join(INDEX_CODES)})
            return
        if period not in INDEX_PERIODS:
            self._send_json_response(400, {"ok": False, "code": 400, "error": "invalid_period",
                                           "message": "period 仅支持 %s" % list(INDEX_PERIODS)})
            return
        tdx_period, count = _INDEX_PERIOD_SPEC[period]
        source = "tdx"
        out = []
        patched = False
        if TDX_OK:
            try:
                bars = tdx_client.get_minute_bars([code], period=tdx_period, count=count)
            except Exception as e:
                logger.warning("指数K线获取异常: %s", e)
                bars = None
            if bars is None:
                logger.warning("指数K线 TQ 调用失败(%s/%s)，改用新浪兜底", code, period)
            else:
                raw = bars.get(code) or {}
                out = _normalize_bars(raw)
        if not out:
            # TDX 没登录 / 槽位耗尽 / 客户端崩了 —— 用新浪全量日线兜底，
            # 页面不至于整个空白（2026-12-02 实测踩到）
            source = "sina"
            day_bars = _fetch_index_full_sina(code, 400)
            if not day_bars:
                self._send_json_response(503, {"ok": False, "code": 503,
                                               "error": "tdx_unavailable",
                                               "message": "通达信 TQ 不可用，且新浪兜底也失败"})
                return
            if period == "day":
                out = day_bars
            else:
                out = _aggregate_by_period(day_bars, period)
        else:
            # y/n 都要补：year 本身就是按日线聚合的，先把日线尾部补齐再聚合；
            # week/month 走 TDX 的原生周期数据，末根同样停在本地日线最后一天，
            # 需要用补过的日线重算末根
            if period in ("day", "year"):
                out, patched = _patch_index_tail(out, code)
            elif period in ("week", "month"):
                try:
                    day_raw = tdx_client.get_minute_bars([code], period="1d", count=400)
                    day_bars = _normalize_bars((day_raw or {}).get(code) or {})
                    day_bars, patched = _patch_index_tail(day_bars, code)
                    if patched:
                        out, _ = _merge_last_period(out, day_bars, period)
                except Exception as e:
                    logger.warning("周期K线末根重算失败(%s/%s): %s", code, period, e)
            if period == "year":
                out = _aggregate_by_year(out)
        self._send_json_response(200, {
            "ok": True,
            "code": code,
            "name": INDEX_CODES[code],
            "period": period,
            "count": len(out),
            # 数据源（tdx / sina）—— 前端提示用
            "source": source,
            # K 线自己的最后日期 —— 前端要单独显示，不能跟 0AMV 的日期混用
            "data_date": out[-1]["date"] if out else None,
            # True = 尾部几根是用实时源补的（TDX 本地日线还没下完）
            "tail_patched": patched,
            "bars": out,
            # 知行短期趋势线（通达信自定义公式）。
            # 年K 不支持 —— 它是 Python 按自然年聚合的（TDX 没有年周期）。
            # 注意：末根可能被 _patch_index_tail 用实时源补过，
            # 而公式算的是 TDX 自己那份数据 → 末根可能有极小偏差。
            "indicator": (_zhixing_indicator_payload(
                code, period, _INDEX_PERIOD_SPEC[period][1], len(out),
                formula_arg=zxt_arg or None)
                if want_zhixing else None),
            # 「知行MACD」（通达信副图公式）—— 年K 不支持（Python 聚合的，
            # 通达信公式没有年周期）。指数没有复权问题，dividend_type=0 即可。
            "macd": (_macd_indicator_payload(
                code, period, _INDEX_PERIOD_SPEC[period][1], len(out))
                if want_macd and period in ("day", "week", "month") else None),
            # 「知砖型图短期」副图（本地算）
            "brick": (_brick_payload(code, period, out)
                      if want_brick and period in ("day", "week", "month") else None),
        })

    def _serve_stock_chart(self):
        """GET /api/stock/chart?code=000635.SZ&period=day|week|month|minute&date=2026-12-01

        选股预览侧栏用。period=minute 时 date 指定某一天（留空=最近有数据的一天）。

        数据源：
        - day/week/month → 通达信本地日线/周线/月线；本地没有该股则回退新浪日线
        - minute         → 新浪 1 分钟线（通达信的 1 分钟本地缓存停在几个月前，不能用）
        """
        from urllib.parse import urlparse, parse_qs
        qs = parse_qs(urlparse(self.path).query)
        code = (qs.get("code", [""])[0] or "").strip().upper()
        period = (qs.get("period", ["day"])[0] or "day").strip().lower()
        raw_date = (qs.get("date", [""])[0] or "").strip()
        # ind 可以是逗号分隔的多个：zhixing / macd
        #   macd = 通达信副图公式「知行MACD」（替代页面里 JS 算的标准 MACD）
        _inds = set(x.strip() for x in
                    (qs.get("ind", [""])[0] or "").split(",") if x.strip())
        want_zhixing = "zhixing" in _inds
        want_macd = "macd" in _inds
        want_brick = "brick" in _inds
        # 公式参数（M1~M4），不给就用公式的缺省值 14,28,57,114
        zxt_arg = (qs.get("arg", [""])[0] or "").strip()
        if zxt_arg and not _FORMULA_ARG_PATTERN.match(zxt_arg):
            zxt_arg = ""
        if not code or (not _CODE_PATTERN.match(code) and not _is_crypto(code)):
            self._send_json_response(400, {"ok": False, "code": 400, "error": "invalid_code",
                                           "message": "code 需形如 600519.SH / 000001.SZ"})
            return
        if period not in _STOCK_CHART_PERIODS:
            self._send_json_response(400, {"ok": False, "code": 400, "error": "invalid_period",
                                           "message": "period 仅支持 %s" % list(_STOCK_CHART_PERIODS)})
            return

        is_crypto = _is_crypto(code)
        bars = []
        source = "tdx"
        note = ""
        avail_dates = []
        prev_close = None
        hk_full_bars = None      # 港股完整历史（本地算知行趋势线要用）
        crypto_full_bars = None  # 加密货币完整历史（同上，且给砖型图做预热）

        if is_crypto:
            # ---- 加密货币：币安行情镜像，7×24 无休市，绝不碰通达信 ----
            import crypto_source
            if period == "minute":
                # 最近 1000 根 1 分钟线（≈16.7 小时）。币安没有"选某一天"的概念，
                # 所以 available_dates 留空，前端不显示日期下拉。
                bars = crypto_source.minute_bars(code, 1000)
                _q = crypto_source.quote(code)
                prev_close = _q.get("pre_close") if _q else None
            else:
                # 完整历史（币安单次上限 1000 根）—— 知行趋势线/砖型图都要在
                # **完整历史**上算才有预热（通达信的 EMA/SMA 没有预热期）。
                _fn = {"day": crypto_source.daily_bars,
                       "week": crypto_source.weekly_bars,
                       "month": crypto_source.monthly_bars}[period]
                crypto_full_bars = _fn(code, crypto_source.MAX_LIMIT)
                bars = crypto_full_bars[-_STOCK_CHART_COUNT[period]:]
                prev_close = bars[-2]["close"] if len(bars) >= 2 else None
            source = "binance"
            note = ("币安行情镜像 · UTC 口径（北京时间 08:00 切日）"
                    "· 报价单位 USDT · 7×24 无休市")
            if not bars:
                note = "币安行情镜像取数失败（网络不通）"
        elif period in ("day", "week", "month"):
            count = _STOCK_CHART_COUNT[period]
            if _is_hk(code):
                # 港股：TDX 是按需单只下载的（见 _fetch_hk_daily 的注释），
                # 没在客户端打开过就是 0 根、打开过也只有当天 1 根 → 直接走 akshare
                hk_full_bars = _fetch_hk_daily(code, 100000)
                day_bars = hk_full_bars[-_STOCK_CHART_COUNT["day"]:]
                # ⚠️ **盘中** akshare 的港股日线也不更新当天 → 用实时快照拼出
                #    「今天这根」（与 A 股同一个做法），否则盘中末根停在昨天。
                hk_spot = _hk_spot_bar_today(code)
                if hk_spot:
                    day_bars = [b for b in day_bars
                                if b.get("date") != hk_spot["date"]] + [hk_spot]
                    # ⚠️ **完整历史也要加上这根** —— 知行趋势线按**日期对齐**
                    #    （`_zhixing_local(full_bars, window_bars)`），
                    #    full 里缺了今天这根 → 对齐后少一个值 → 指标线短一根。
                    hk_full_bars = [b for b in hk_full_bars
                                    if b.get("date") != hk_spot["date"]] + [hk_spot]
                if period == "day":
                    bars = day_bars
                elif day_bars:
                    bars = _aggregate_by_period(day_bars, period)
                source = "akshare"
                if bars:
                    note = "港股数据源：akshare" + ("（含盘中实时根）" if hk_spot else "")
                else:
                    note = "港股日线获取失败（akshare 接口不通或该股无数据）"
            elif _is_fund_code(code):
                # 场外基金（6 位纯数字）：**通达信这版拿不到**（见 _is_fund_code
                # 的实测记录），只能走 akshare 的**单位净值走势**序列。
                # 净值没有开高低收 → **O=H=L=C=净值**、volume=0（口径与通达信一致，
                # 见 watchlist_search._ak_fund_nav_bars 的注释），
                # 前端据此画**净值折线**而不是蜡烛图（蜡烛图会满屏十字星）。
                import watchlist_search as _ws
                fund_bars = _ws.fund_nav_bars(code)
                if period == "day":
                    bars = fund_bars[-count:]
                elif fund_bars:
                    bars = _aggregate_by_period(fund_bars, period)[-count:]
                source = "akshare-nav"
                if bars:
                    note = ("场外基金数据源：akshare 单位净值"
                            "（无成交量；通达信客户端不支持场外基金）")
                else:
                    note = "场外基金净值获取失败（akshare 接口不通或该基金无数据）"
            else:
                if TDX_OK:
                    try:
                        raw = tdx_client.get_minute_bars(
                            [code], period=_STOCK_CHART_TDX_PERIOD[period], count=count)
                    except Exception as e:
                        logger.warning("个股 %s %s K线异常: %s", code, period, type(e).__name__)
                        raw = None
                    if raw:
                        bars = _normalize_bars((raw or {}).get(code) or {})
                if not bars:
                    # 通达信本地没有这只票（从没被客户端下载过）→ 新浪日线兜底
                    bars = _fetch_stock_daily_sina(code, count)
                    source = "sina"
                    if bars:
                        note = "通达信本地无该股数据，已改用新浪日线"
                elif period in ("day", "week", "month"):
                    # ⚠️ **TDX 有数据但陈旧** → 用新浪补尾部几根。
                    #    实测（2026-12-08）：通达信客户端跑了 19 小时，
                    #    本地日线停在 12-07，当日（12-08）收盘后一直没下 ——
                    #    而新浪/akshare 早就有 12-08 的收盘数据。
                    #    原来的逻辑只在 TDX **完全没数据**时才兜底，
                    #    所以"数据陈旧"这一种情况完全漏掉了。
                    bars, patched = _patch_stock_tail(bars, code, period)
                    if patched:
                        # ⚠️ 两种补法要分开说（2026-12-09）：
                        #   · 补的是**已收盘**的日线 → 新浪日线
                        #   · 补的是**当天正在形成**的这根 → 实时快照拼的
                        _has_today = bool(bars) and \
                            bars[-1].get("date") == bj_now_naive().strftime("%Y-%m-%d")
                        note = ("通达信本地日线未更新到最新，已用新浪日线补齐"
                                + ("（末根为盘中实时快照拼出）" if _has_today else ""))
            prev_close = bars[-2]["close"] if len(bars) >= 2 else None
        else:
            # 场外基金没有分时（只有每日净值）→ 明确报 400，
            # 别返回空图让人以为"今天没数据"。
            if _is_fund_code(code):
                self._send_json_response(400, {
                    "ok": False, "code": 400, "error": "period_unavailable",
                    "message": "场外基金只有每日净值，没有分时数据"})
                return
            all_min = _fetch_stock_minute_sina(code)
            if not all_min:
                self._send_json_response(503, {"ok": False, "code": 503,
                                               "error": "minute_unavailable",
                                               "message": "分时数据获取失败（新浪接口不通或该股无数据）"})
                return
            source = "sina"
            avail = sorted({b["date"][:10] for b in all_min})
            avail_dates = list(reversed(avail))[:30]
            # 日期统一成 YYYY-MM-DD 再比对（前端可能传 2026-12-01 或 20261201）
            target = (raw_date or "").strip()
            if target:
                t = target.replace("-", "")
                target = ("%s-%s-%s" % (t[:4], t[4:6], t[6:8])) if len(t) == 8 else ""
            if not target and avail:
                target = avail[-1]
            bars = [b for b in all_min if b["date"][:10] == target] if target else []
            if not bars and avail:
                # 所选日期没有分时（周末/节假日/还没开盘）→ 显示最近有数据的一天
                target = avail[-1]
                bars = [b for b in all_min if b["date"][:10] == target]
                note = "所选日期 %s 无分时数据，显示最近有数据的一天 %s" % (
                    (raw_date or "（未指定）"), target)
            prev_close = _stock_prev_close(code, bars, period)

        # 知行趋势线：港股优先本地算（TQ 按需单只下载，港股通常只有 1 根，
        # 补齐后是一条 249 个 None + 1 个点的线，图上完全看不见）。
        # A 股仍走 TQ（口径与图上的 TDX K 线严格一致）。
        indicator = None
        if want_zhixing:
            if _is_hk(code) and hk_full_bars:
                lines = _zhixing_local(hk_full_bars, bars, formula_arg=zxt_arg or None)
                if lines:
                    indicator = {
                        "formula": _ZHIXING_FORMULA,
                        "arg": zxt_arg or _ZHIXING_DEFAULT_ARG,
                        "lines": [{"name": n, "values": v} for n, v in lines.items()],
                        "source": "local",
                    }
            if indicator is None and is_crypto and crypto_full_bars:
                # 加密货币：通达信没有数据 ⇒ 本地算（公式源码已知，与 A 股对拍过）
                lines = _zhixing_local(crypto_full_bars, bars,
                                       formula_arg=zxt_arg or None)
                if lines:
                    indicator = {
                        "formula": _ZHIXING_FORMULA,
                        "arg": zxt_arg or _ZHIXING_DEFAULT_ARG,
                        "lines": [{"name": n, "values": v} for n, v in lines.items()],
                        "source": "local",
                    }
            if indicator is None and not is_crypto:
                # ⚠️ 加密货币**不进这里** —— 它在通达信那边没有数据，
                #    白打一次 TQ 还会烧槽位。
                indicator = _zhixing_indicator_payload(
                    code, period, _STOCK_CHART_COUNT.get(period, 250), len(bars),
                    formula_arg=zxt_arg or None)

        # 「知行MACD」（通达信副图公式）—— 只有日K/周K/月K 有意义，
        # 分时不算（一个交易日的序列，MACD 没意义）。
        # 港股/场外基金通达信没数据 ⇒ 这里给 None，前端回落到本地算的标准 MACD。
        macd_payload = None
        if want_macd and period in ("day", "week", "month") and not _is_hk(code) \
                and not _is_fund_code(code) and not is_crypto:
            macd_payload = _macd_indicator_payload(
                code, period, _STOCK_CHART_COUNT.get(period, 250), len(bars))

        # 「知砖型图短期」副图（本地算，已与通达信逐根对拍验证）
        brick_payload = None
        if want_brick and period in ("day", "week", "month"):
            # 加密货币：预热直接用币安完整历史里**早于显示区**的那段（不问通达信）
            _warm = None
            if is_crypto and crypto_full_bars:
                _warm = crypto_full_bars[:-len(bars)] if len(bars) else crypto_full_bars
            brick_payload = _brick_payload(code, period, bars, warm=_warm)

        if is_crypto:
            import crypto_source as _cs_name
            _name = _cs_name.name_of(code)
        else:
            _name = _stock_name(code)
        self._send_json_response(200, {
            "ok": True,
            "code": code,
            "name": _name,
            "period": period,
            "count": len(bars),
            "data_date": bars[-1]["date"][:10] if bars else None,
            "prev_close": prev_close,
            "source": source,
            "note": note,
            "macd": macd_payload,
            "brick": brick_payload,
            "available_dates": avail_dates,
            "bars": bars,
            "indicator": indicator,
        })

    def _serve_select_summary(self):
        """GET /api/select/summary — 汇总各选股方法选出的标的

        **约定**（新增选股方法时照此输出即可自动出现在汇总里）：
        每个方法把自己的结果写成一个 JSON 文件到 `logs/selection/<方法ID>.json`：
            {
              "method": "0amv_long",                  # 方法 ID（缺省取文件名）
              "method_name": "0AMV 多头区间",           # 给人看的方法名
              "generated_at": "2026-11-29 15:35:00",   # 本次运行时间
              "trade_date": 20261128,                  # 选股依据的交易日
              "stocks": [
                {"code": "600519.SH", "name": "贵州茅台",
                 "reason": "0AMV 多头区间 + 主力净流入 12.3 亿",
                 "extra": {...}}                     # 可选，方法自有字段
              ]
            }
        汇总接口自动扫描该目录，按股票去重后给出"哪些方法选中了同一只"。

        **按日期查看**：?date=YYYYMMDD 读 logs/selection/archive/<日期>/ 下的归档；
        不带 date 则读最新的 logs/selection/*.json。
        响应里的 dates 字段给出所有可选日期（倒序）。
        """
        from urllib.parse import urlparse, parse_qs
        qs = parse_qs(urlparse(self.path).query)
        want_date = (qs.get("date", [""])[0] or "").strip()

        sel_root = os.path.join(LOG_DIR, "selection")
        arch_root = os.path.join(sel_root, "archive")

        # date 必须是 8 位数字：它会被直接拼进文件路径，
        # 不校验的话 `?date=../../../..` 能跳出归档目录读任意 .json，
        # 传绝对路径（`?date=C:\Users`）在 Windows 上更会让 os.path.join
        # 直接丢弃 arch_root —— 相当于一个未授权的任意文件读取接口。
        if want_date and not (len(want_date) == 8 and want_date.isdigit()):
            self._send_json_response(
                400, {"ok": False, "code": 400, "error": "bad_date",
                      "message": "date 必须是 YYYYMMDD"})
            return

        # 可选日期（有归档的交易日，倒序）
        avail_dates = []
        try:
            for d in os.listdir(arch_root):
                if len(d) == 8 and d.isdigit():
                    avail_dates.append(d)
        except OSError:
            pass
        avail_dates.sort(reverse=True)

        if want_date:
            sel_dir = os.path.join(arch_root, want_date)
        else:
            sel_dir = sel_root
        methods = []
        by_stock = {}
        try:
            names = sorted(n for n in os.listdir(sel_dir)
                           if n.endswith(".json") and not n.endswith(".last_ok.json"))
        except FileNotFoundError:
            names = []
        except OSError as e:
            logger.warning("读取选股目录失败: %s", e)
            names = []

        for fname in names:
            path = os.path.join(sel_dir, fname)
            try:
                with open(path, encoding="utf-8") as f:
                    d = json.load(f)
            except Exception as e:
                logger.warning("读取选股结果失败 %s: %s", fname, e)
                continue
            if not isinstance(d, dict):
                continue
            mid = str(d.get("method") or os.path.splitext(fname)[0])
            stocks = d.get("stocks") or []
            if not isinstance(stocks, list):
                stocks = []
            status = d.get("status") or ("ok" if stocks else "empty")
            note = d.get("note") or ""
            # 降级：本次运行失败时，退回显示**上次成功**的结果，
            # 别让页面因为一次失败就空空如也（2026-12-02 实测：
            # 通达信卡在登录框 → 选股全失败 → 页面"暂无结果"）
            if status == "error" and not stocks:
                prev_path = os.path.join(sel_dir, mid + ".last_ok.json")
                try:
                    with open(prev_path, encoding="utf-8") as f:
                        prev = json.load(f)
                    prev_stocks = prev.get("stocks") or []
                    if prev_stocks:
                        stocks = prev_stocks
                        note = (note + "；" if note else "") + \
                            "显示上次成功结果（%s）" % (prev.get("trade_date") or "?")
                except Exception:
                    pass
            methods.append({
                "method": mid,
                "method_name": d.get("method_name") or mid,
                "order": d.get("order", 999),
                "status": status,
                "note": note,
                "generated_at": d.get("generated_at"),
                "trade_date": d.get("trade_date"),
                "count": len(stocks),
                "stocks": stocks,
            })
            for s in stocks:
                if not isinstance(s, dict):
                    continue
                code = str(s.get("code") or "").strip()
                if not code:
                    continue
                hit = by_stock.setdefault(code, {
                    "code": code,
                    "name": s.get("name") or "",
                    "methods": [],
                    "reasons": [],
                    # 行业 / 概念板块（2026-12-19 用户要求）：下面统一用 sector_map 补，
                    # 这里先占位，保证字段形状稳定 —— 映射不可用时也是空值而不是缺键。
                    "industry": "",
                    "industry_parent": "",
                    "concepts": [],
                })
                if not hit["name"] and s.get("name"):
                    hit["name"] = s["name"]
                if mid not in hit["methods"]:
                    hit["methods"].append(mid)
                reason = s.get("reason")
                if reason and reason not in hit["reasons"]:
                    hit["reasons"].append(reason)

        # 方法按注册顺序排（前端卡片用这个顺序）
        methods.sort(key=lambda m: (m.get("order", 999), m["method"]))

        # 被越多方法选中越靠前（"共振"标的），同数按代码排
        merged = sorted(by_stock.values(),
                        key=lambda x: (-len(x["methods"]), x["code"]))

        # 行业 / 概念板块：读通达信本地缓存（sector_map，纯文件、不占 TQ 槽位）。
        # 查不到只留空，绝不让汇总页因此打不开；归档的历史日期也用**当前**的板块归属。
        sector_info = {"available": False}
        concept_colors = {}
        industry_colors = {}
        try:
            import sector_map
            for item in merged:
                sec = sector_map.lookup(item["code"])
                item["industry"] = sec["industry"]
                item["industry_parent"] = sec["industry_parent"]
                item["concepts"] = sec["concepts"]
            sector_info = sector_map.stats()
            # 概念配色表（全量概念，269 个）：同一概念同色、不同概念不同色。
            # 在后端按**全量概念表**统一分配 —— 前端按名字哈希取色会撞色值
            # （8 位色值在可用色域里只有几千个格子，269 个概念按生日悖论必撞）。
            concept_colors = sector_map.concept_colors()
            # 行业配色表（全量行业）：口径同概念 —— 同一行业同色、不同行业不同色，
            # 且与概念的颜色不撞同一个色值。前端给「行业」列和行业饼图上色用。
            industry_colors = sector_map.industry_colors()
        except Exception as e:
            logger.warning("加载行业/概念映射失败: %s", e)

        self._send_json_response(200, {
            "ok": True,
            "method_count": len(methods),
            "stock_count": len(merged),
            "methods": methods,
            "by_stock": merged,
            # 行业 / 概念映射的可用性与覆盖情况（前端不用，排查与冒烟测试看）
            "sectors": sector_info,
            # {概念名: "#rrggbb"} —— 前端给概念标签上色用
            "concept_colors": concept_colors,
            # {行业名: "#rrggbb"} —— 前端给「行业」列与行业饼图上色用
            "industry_colors": industry_colors,
            "source_dir": sel_dir,
            # 当前查看的日期（空 = 最新）
            "date": want_date,
            # 所有可选日期（倒序，最新在前）
            "dates": avail_dates,
        })

    def _serve_oamv_bands(self):
        """GET /api/oamv/bands — 0AMV 多/空头区间(给大盘概览标背景色用)

        数据来自 compass_0amv 的每日任务(compass_0amv/daily_0amv.py)写出的
        0amv_bands.json。文件还没生成时返回空数组，不报错。
        """
        try:
            with open(OAMV_BANDS_FILE, encoding="utf-8") as f:
                payload = json.load(f)
        except FileNotFoundError:
            self._send_json_response(200, {"ok": True, "bands": [], "signals": [],
                                           "state": None, "source": None,
                                           "message": "尚未生成（每日任务 compass_0amv/daily_0amv.py 会写）"})
            return
        except Exception as e:
            logger.warning("读取 0AMV 区间文件失败: %s", e)
            self._send_json_response(200, {"ok": True, "bands": [], "signals": [],
                                           "state": None, "source": None,
                                           "message": "区间文件读取失败"})
            return
        payload.setdefault("ok", True)
        payload["source"] = OAMV_BANDS_FILE
        self._send_json_response(200, payload)

    def _serve_oamv_push_status(self):
        """GET /api/oamv/push-status — 0AMV 定时推送的运行状态

        看今天推没推、用的什么数据、前收取自哪个源。
        模块不可用时返回 ok=False，不抛异常。
        """
        if not OAMV_OK:
            self._send_json_response(200, {
                "ok": False, "code": 200, "error": "oamv_push_unavailable",
                "message": "oamv_push 模块加载失败"})
            return
        try:
            payload = oamv_push.status()
        except Exception as e:
            logger.warning("读取 0AMV 推送状态失败: %s", e)
            self._send_json_response(200, {
                "ok": False, "code": 200, "error": "oamv_push_error",
                "message": str(e)[:200]})
            return
        self._send_json_response(200, payload)

    def _serve_oamv_intraday(self):
        """GET /api/oamv/intraday — 活跃市值/死筹指数的盘中分时

        数据源: 指南针 Temp/Z_SK0AMV__.fde (16B/条, 打开指标视图时更新)
        只含**当天**的分时。工具集不可用或没有缓存时返回空 points(不报错)。
        """
        mod = _load_compass_dds()
        if mod is None:
            self._send_json_response(200, {
                "ok": True, "date": None, "points": [], "fields": {},
                "message": "未找到 compass_0amv 工具集(设置 COMPASS_0AMV_DIR)"})
            return
        try:
            dds = mod.CompassDDS()
        except Exception as e:
            logger.warning("CompassDDS 初始化失败: %s", e)
            self._send_json_response(200, {
                "ok": True, "date": None, "points": [], "fields": {},
                "message": "CompassDDS 初始化失败"})
            return

        out = {"ok": True, "date": None, "points": [], "fields": {}}
        for code, key in (("Z_SK0AMV", "active"), ("Z_SK0DMV", "dead")):
            try:
                fde = dds.intraday_fde(code)
            except Exception as e:
                logger.warning("读 fde 失败 %s: %s", code, e)
                continue
            if not fde or not fde.get("points"):
                continue
            pts = fde["points"]
            if out["date"] is None:
                out["date"] = fde["date"]
            vals = [p["value"] for p in pts]
            out["fields"][key] = {
                "code": code,
                "count": len(pts),
                "first_time": pts[0]["time"],
                "last_time": pts[-1]["time"],
                "open": vals[0],
                "last": vals[-1],
                "high": max(vals),
                "low": min(vals),
                "change_pct": round((vals[-1] / vals[0] - 1) * 100, 4) if vals[0] else None,
                "points": [{"t": p["t"], "v": p["value"]} for p in pts],
            }
        # 当日收盘（day.vdat）—— fde 末值只到 14:58:59，真实收盘在这里
        try:
            recs = dds.series("Z_SK0AMV")
            if recs and out["date"]:
                hit = [r for r in recs if r["date"] == out["date"]]
                if hit:
                    r = hit[0]
                    out["close"] = r["close"]
                    out["prev_close"] = None
                    idx = [i for i, x in enumerate(recs) if x["date"] == out["date"]]
                    if idx and idx[0] > 0:
                        out["prev_close"] = recs[idx[0] - 1]["close"]
                    out["open"] = r["open"]
                    out["high"] = r["high"]
                    out["low"] = r["low"]
                    if out["prev_close"]:
                        out["change_pct"] = round(
                            (r["close"] / out["prev_close"] - 1) * 100, 4)
        except Exception as e:
            logger.warning("读日线失败: %s", e)
        self._send_json_response(200, out)

    # ============================================================
    # 自选监控（watchlist）
    # ============================================================

    def _wl_error(self, e):
        """把 watchlist_store 的异常转成统一 JSON 响应"""
        status = getattr(e, "status", 500)
        self._send_json_response(status, {
            "ok": False, "code": status,
            "error": getattr(e, "error", "internal"),
            "message": getattr(e, "message", str(e))[:200],
        })

    def _wl_market_opened(self):
        """今天开盘了吗 —— 决定「当日涨幅」是不是**延迟**的。

        False → 行情还是上一交易日的收盘，涨幅其实是**上一交易日**的，
        前端要在涨幅右上角标「延」。
        """
        try:
            import alert_monitor
            now = bj_now_naive()
            if not alert_monitor.is_trading_day(now):
                return False
        except Exception:
            now = bj_now_naive()
            if now.weekday() > 4:          # 日历不可用时降级为只判周末
                return False
        # A 股 9:30 开盘；港股也是 9:30（北京时间）。开盘前行情仍是昨收。
        # ⚠️ **9:15 就开始集合竞价**（沪市 9:15-9:25，深市 9:15-9:20），
        #    那时已经有"当日价格"了 —— 用 9:30 判断会把集合竞价的实时价
        #    误标成"上一交易日的"（前端打「延」）。
        #    实测 2026-12-09 09:25：新浪已返回当日竞价价（兆易创新 221.00，
        #    昨收 225.68 → -2.07%），这时标「延」是错的。
        return (now.hour, now.minute) >= (9, 15)

    def _serve_watchlist(self):
        """GET /api/watchlist — 自选清单 + 现价 + 盈亏 + 当日涨幅"""
        try:
            import watchlist_store as ws
            import watchlist_search as wsearch
            data = ws.load()
        except Exception as e:
            self._wl_error(e)
            return
        items = data.get("items") or []
        codes = [it.get("code") for it in items if it.get("code")]
        q = wsearch.quotes(codes)
        opened = self._wl_market_opened()
        out = []
        total_pnl = 0.0
        holding = 0
        for it in items:
            ws.recompute(it.get("ops") or [])       # 不落盘，只为保险
            qty = it.get("qty") or 0
            cost = it.get("cost") or 0.0
            quote = q.get(it.get("code")) or {}
            price = quote.get("price")
            pre = quote.get("pre_close")
            pnl, pnl_pct = ws.pnl_of(price, cost, qty)
            if pnl is not None:
                total_pnl += pnl
            if qty > 0:
                holding += 1
            # 当日涨幅 = (现价 - 昨收) / 昨收
            chg = None
            if price is not None and pre:
                try:
                    chg = round((float(price) / float(pre) - 1) * 100, 2)
                except (TypeError, ValueError, ZeroDivisionError):
                    chg = None
            # 「延」= 这个涨幅其实是**上一交易日**的。
            #   A股/ETF/港股 → 看今天开盘了没（没开盘则行情还是昨收的）
            #   场外基金     → 看**净值日期**是不是今天。场外基金盘中净值还没定
            #                 （基金公司收盘后才公布），所以盘中它的"当日涨幅"
            #                 其实是昨天的 —— 用"今天开盘了吗"判断会漏标。
            if chg is None:
                delayed = None
            elif quote.get("nav_date"):
                delayed = quote["nav_date"] != bj_now_naive().strftime("%Y-%m-%d")
            elif _is_crypto(it.get("code")):
                # 加密货币 7×24 没有休市 —— 涨幅永远是"当前这个 UTC 日"的，
                # 不能拿 A 股的"今天开盘了吗"去判（周末/夜里会全被标成「延」）。
                delayed = False
            else:
                delayed = not opened
            out.append({
                "code": it.get("code"), "name": it.get("name") or "",
                "kind": it.get("kind") or "stock",
                "added_at": it.get("added_at"),
                "qty": qty, "cost": cost,
                "price": price,
                "pre_close": pre,
                "change_pct": chg,
                # 未开盘 → 行情还是上一交易日的，涨幅是上一交易日的（前端标「延」）
                "change_delayed": delayed,
                # True = 现价来自通达信快照（可能**滞后几天**，
                # 因为通达信客户端的数据下载不刷新）—— 前端要提示
                "price_stale": bool(quote.get("stale")),
                # 场外基金的净值日期（前端可显示"净值截至 X"）
                "nav_date": quote.get("nav_date"),
                "pnl": pnl, "pnl_pct": pnl_pct,
                "ops_count": len(it.get("ops") or []),
                # 提醒类型 id 数组（2026-12-07 上线）。老数据没这个字段 → 空数组。
                "remind": list(it.get("remind") or []),
            })
        self._send_json_response(200, {
            "ok": True,
            "updated_at": data.get("updated_at"),
            "market_opened": opened,
            "items": out,
            "summary": {"count": len(out), "holding": holding,
                        "total_pnl": round(total_pnl, 2)},
        })

    def _serve_watchlist_dynamics(self):
        """GET /api/watchlist/dynamics — 各自选标的的当日（或前一有效交易日）分时涨跌幅

        返回 `{ok, data: {date, fetched_at, items: [...], skipped: [...]}}`。
        取数在 `watch_dyn`（标准库 + 东财/新浪/币安，**不碰通达信**），
        整张图带 60s 缓存。场外基金没有分时 → 进 `skipped` 并写明原因。
        """
        try:
            import watchlist_store as ws
            import watch_dyn
            items = ws.load().get("items") or []
        except Exception as e:
            self._wl_error(e)
            return
        try:
            data = watch_dyn.build_cached(items)
        except Exception as e:
            logger.warning("自选动态失败: %s", type(e).__name__)
            self._send_json_response(500, {"ok": False, "code": 500,
                                           "error": "dynamics_failed"})
            return
        self._send_json_response(200, {"ok": True, "data": data})

    def _serve_watchlist_search(self):
        """GET /api/watchlist/search?q=&limit= — 股票 + ETF 模糊搜索"""
        from urllib.parse import urlparse, parse_qs
        qs = parse_qs(urlparse(self.path).query)
        q = (qs.get("q", [""])[0] or "").strip()
        if not q:
            self._send_json_response(400, {
                "ok": False, "code": 400, "error": "empty_query",
                "message": "q 不能为空"})
            return
        if len(q) > 40:
            self._send_json_response(400, {
                "ok": False, "code": 400, "error": "query_too_long",
                "message": "q 最多 40 个字符"})
            return
        try:
            limit = int(qs.get("limit", ["20"])[0] or "20")
        except (TypeError, ValueError):
            limit = 20
        try:
            import watchlist_search as wsearch
            items, hk_ready, fund_ready = wsearch.search(q, limit=limit)
        except Exception as e:
            logger.warning("自选搜索失败: %s", type(e).__name__)
            self._send_json_response(500, {
                "ok": False, "code": 500, "error": "search_failed",
                "message": "搜索失败"})
            return
        # 标出已在自选里的
        try:
            import watchlist_store as ws
            have = {it.get("code") for it in (ws.load().get("items") or [])}
        except Exception:
            have = set()
        for it in items:
            it["added"] = it["code"] in have
        # hk_ready=False → 港股全量列表还在后台拉（49 秒），前端要提示"加载中"
        # 而不是显示"无结果"
        # fund_ready=False → 场外基金列表还在后台拉（18 秒），同理
        #   ⚠️ 2026-12-07 用户报「搜不到创金红利低波」时就是这个状态：
        #   没有提示 = 用户以为不支持场外基金
        self._send_json_response(200, {"ok": True, "q": q, "items": items,
                                       "hk_ready": hk_ready,
                                       "fund_ready": fund_ready})

    def _serve_watchlist_position(self):
        """GET /api/watchlist/position?code= — 单只标的的持仓与操作记录

        ⚠️ 不在清单里返回 **200 + in_watchlist:false**（不是 404）——
        抽屉要能无成本线地画图。
        """
        from urllib.parse import urlparse, parse_qs
        qs = parse_qs(urlparse(self.path).query)
        code = (qs.get("code", [""])[0] or "").strip()
        try:
            import watchlist_store as ws
            pos = ws.position_of(code)
        except Exception as e:
            self._wl_error(e)
            return
        pos["ok"] = True
        self._send_json_response(200, pos)

    def _serve_watchlist_add(self):
        """POST /api/watchlist/add — 加入自选（幂等）"""
        if not self._is_loopback():
            self._send_json_response(403, {"ok": False, "code": 403,
                                           "error": "forbidden"})
            return
        body, err = self._read_json_body()
        if err:
            self._send_json_response(err[0], {"ok": False, "code": err[0],
                                              "error": err[1], "message": err[2]})
            return
        try:
            import watchlist_store as ws
            item, existed = ws.add_item(body.get("code"), body.get("name"),
                                        body.get("kind"))
        except Exception as e:
            self._wl_error(e)
            return
        self._send_json_response(200, {"ok": True, "item": item, "existed": existed})

    def _serve_watchlist_remove(self):
        """POST /api/watchlist/remove — 移出自选（连操作记录一起删，破坏性）"""
        if not self._is_loopback():
            self._send_json_response(403, {"ok": False, "code": 403,
                                           "error": "forbidden"})
            return
        body, err = self._read_json_body()
        if err:
            self._send_json_response(err[0], {"ok": False, "code": err[0],
                                              "error": err[1], "message": err[2]})
            return
        try:
            import watchlist_store as ws
            ws.remove_item(body.get("code"))
        except Exception as e:
            self._wl_error(e)
            return
        self._send_json_response(200, {"ok": True, "removed": True})

    def _serve_watchlist_ops(self):
        """POST /api/watchlist/ops — 登记一笔买入/卖出"""
        if not self._is_loopback():
            self._send_json_response(403, {"ok": False, "code": 403,
                                           "error": "forbidden"})
            return
        body, err = self._read_json_body()
        if err:
            self._send_json_response(err[0], {"ok": False, "code": err[0],
                                              "error": err[1], "message": err[2]})
            return
        try:
            import watchlist_store as ws
            op, item = ws.append_op(body.get("code"), body.get("date"),
                                    body.get("side"), body.get("qty"),
                                    body.get("price"), body.get("note"))
        except Exception as e:
            self._wl_error(e)
            return
        self._send_json_response(200, {"ok": True, "op": op, "item": item})

    def _serve_watchlist_ops_delete(self):
        """POST /api/watchlist/ops/delete — 撤销一条操作记录（会重算成本）"""
        if not self._is_loopback():
            self._send_json_response(403, {"ok": False, "code": 403,
                                           "error": "forbidden"})
            return
        body, err = self._read_json_body()
        if err:
            self._send_json_response(err[0], {"ok": False, "code": err[0],
                                              "error": err[1], "message": err[2]})
            return
        try:
            import watchlist_store as ws
            item = ws.delete_op(body.get("code"), body.get("op_id"))
        except Exception as e:
            self._wl_error(e)
            return
        self._send_json_response(200, {"ok": True, "item": item})

    def _serve_watchlist_remind(self):
        """POST /api/watchlist/remind — 整数组覆盖设置某标的的提醒类型

        body: `{"code": "600519.SH", "remind": ["gain_sum", "kdj_j"]}`
        `remind` 传 `[]` 或省略 = 清空。不在自选清单 → 404。

        「待定」类型（`s1` / `brick_*`）**允许存** —— 勾选状态要留住，
        条件补上后直接生效；引擎查不到判定函数就当不满足，永不触发。
        """
        if not self._is_loopback():
            self._send_json_response(403, {"ok": False, "code": 403,
                                           "error": "forbidden"})
            return
        body, err = self._read_json_body()
        if err:
            self._send_json_response(err[0], {"ok": False, "code": err[0],
                                              "error": err[1], "message": err[2]})
            return
        try:
            import watchlist_store as ws
            item = ws.set_remind(body.get("code"), body.get("remind"))
        except Exception as e:
            self._wl_error(e)
            return
        self._send_json_response(200, {"ok": True, "item": item})

    def _serve_em(self, route):
        """GET /api/em/ranking | top20-flow | top20-multi | top20-board | board-multi | board-daily | heatmap | search

        数据源是**东方财富**（主力净流入 = 超大单 + 大单），与页面上原有的
        同花顺「个股资金 TOP」不是同一个口径 —— 两张表的数值/名次不同是正常的。

        统一返回 `{"ok": True, "data": {...}}`；上游不可达 → 502（前端保留上一版
        画面并标「刷新失败」，不清空）。参数错 → 400。
        """
        from urllib.parse import urlparse, parse_qs
        qs = parse_qs(urlparse(self.path).query)
        try:
            import em_flow
        except Exception as e:
            logger.warning("em_flow 不可用: %s", type(e).__name__)
            self._send_json_response(503, {"ok": False, "code": 503,
                                           "error": "em_flow_unavailable"})
            return
        try:
            if route == "/api/em/ranking":
                sort = (qs.get("sort", ["f62"])[0] or "f62").strip()
                order = (qs.get("order", ["desc"])[0] or "desc").strip()
                if sort not in em_flow.SORT_FIELDS:
                    self._send_json_response(400, {
                        "ok": False, "code": 400, "error": "invalid_sort",
                        "message": "sort 仅支持 %s" % sorted(em_flow.SORT_FIELDS)})
                    return
                if order not in ("desc", "asc"):
                    self._send_json_response(400, {
                        "ok": False, "code": 400, "error": "invalid_order",
                        "message": "order 仅支持 desc / asc"})
                    return
                try:
                    n = int(qs.get("n", ["50"])[0] or 50)
                except ValueError:
                    n = 50
                data = em_flow.ranking(order, n, sort)
            elif route == "/api/em/top20-flow":
                data = em_flow.top20_flow()
            elif route == "/api/em/top20-multi":
                data = em_flow.top20_multi()
            elif route == "/api/em/top20-board":
                # 行业 / 概念板块 Top20（2026-12-12）
                kind = (qs.get("kind", ["industry"])[0] or "industry").strip()
                if kind not in em_flow.BOARD_FS:
                    self._send_json_response(400, {
                        "ok": False, "code": 400, "error": "invalid_kind",
                        "message": "kind 仅支持 %s" % sorted(em_flow.BOARD_FS)})
                    return
                data = em_flow.top20_board_flow(kind)
            elif route == "/api/em/board-multi":
                # 板块多周期：只读收盘后构建的本地快照，**不触发全量重建**
                data = em_flow.load_board_multi_snapshot()
                if not data:
                    self._send_json_response(503, {
                        "ok": False, "code": 503, "error": "not_ready",
                        "message": "板块多周期快照尚未生成（收盘后自动构建）"})
                    return
            elif route == "/api/em/board-daily":
                # 板块每日主力净额（本地归档，只读、不走上游）：给首页的连续曲线用
                data = em_flow.board_daily_series(160)
            elif route == "/api/em/stock-daily":
                # 自选标的的每日主力净额（东财日线资金流，按只取、带缓存）：自选页与侧栏的连续曲线用
                raw = (qs.get("codes", [""])[0] or "")
                codes = [c.strip() for c in raw.split(",") if c.strip()][:200]
                if not codes:
                    self._send_json_response(400, {
                        "ok": False, "code": 400, "error": "bad_request",
                        "message": "codes 不能为空（逗号分隔的 6 位 A 股代码）"})
                    return
                data = em_flow.stock_daily_series(codes, 120)
            elif route == "/api/em/heatmap":
                # 全市场热力图（总市值 + 当日涨跌幅 + 行业）：clist 分页全量，服务端缓存 60s
                data = em_flow.market_heatmap()
            else:
                q = (qs.get("q", [""])[0] or "").strip()
                if not q:
                    self._send_json_response(400, {
                        "ok": False, "code": 400, "error": "empty_query",
                        "message": "q 不能为空"})
                    return
                items = em_flow.search(q, 10)
                # 中文名东财建议接口查不到（实测「兆易创新」返回 0 条，
                # 代码/拼音能查到）→ 用看板自己的 A 股列表兜底。
                if not items and any(ord(ch) > 127 for ch in q):
                    try:
                        import watchlist_search as _ws
                        hits, _hk, _fd = _ws.search(q, 10)
                        for h in hits:
                            code = (h.get("code") or "").split(".")[0]
                            if len(code) == 6 and code.isdigit():
                                items.append({"code": code, "name": h.get("name") or "",
                                              "secid": em_flow.secid_of(code),
                                              "dash": h.get("code")})
                    except Exception as e:
                        logger.warning("本地名称搜索兜底失败: %s", type(e).__name__)
                data = {"items": items}
        except ValueError as e:
            self._send_json_response(400, {"ok": False, "code": 400,
                                           "error": "bad_request", "message": str(e)})
            return
        except em_flow.EmFlowError as e:
            logger.warning("东财取数失败 %s: %s", route, e)
            self._send_json_response(502, {"ok": False, "code": 502,
                                           "error": "upstream_unavailable",
                                           "message": str(e)})
            return
        except Exception as e:
            logger.warning("东财接口异常 %s: %s", route, type(e).__name__)
            self._send_json_response(500, {"ok": False, "code": 500,
                                           "error": "internal_error"})
            return
        self._send_json_response(200, {"ok": True, "data": data})

    def _serve_remind_types(self):
        """GET /api/remind/types — 提醒类型元数据

        **单一真相源是 `remind_calc.REMIND_TYPES`** —— 前端（watch.html 的徽章 +
        drawer.js 的勾选框）都从这里取，不各自抄一份。
        `ready=false` 的类型是「条件待补充」：UI 可勾选、存储支持，但引擎不注册
        判定函数，永不触发。
        """
        try:
            import remind_calc
            types = remind_calc.REMIND_TYPES
        except Exception as e:
            logger.warning("读提醒类型失败: %s", type(e).__name__)
            self._send_json_response(200, {"ok": True, "types": []})
            return
        self._send_json_response(200, {"ok": True, "types": types})

    def _serve_reminders(self):
        """GET /api/reminders?since=<id>&limit=<n> — 给 web toast 拉未读提醒

        返回 `{ok, events, last_id, reset}`。

        * `since` 缺省 → 最近 20 条（前端首次打开）
        * `since` 正常 → `id > since` 的事件
        * `since` 大于 `last_id`（游标来自旧进程 / 事件被环形裁剪）
          → `events: []` + **`reset: true`** —— **绝不回放全部历史**，
          否则一次弹 200 条把屏幕刷满；前端只需把游标对齐到 `last_id`。
        * `since` 非数字 → 400 `invalid_since`

        ⚠️ 故意**不加** `_is_loopback()`：这是只读 GET、不返回敏感数据，
        和 `/api/watchlist` 保持一致（加了反而改变 GET 的既有语义）。
        ⚠️ 也**没有** POST ack —— 游标在客户端（localStorage），
        少一个 POST 路由就少一个 CSRF 面。
        """
        from urllib.parse import urlparse, parse_qs
        qs = parse_qs(urlparse(self.path).query)
        since = qs.get("since", [None])[0]
        limit = qs.get("limit", [None])[0]
        try:
            import remind_state
            events, last_id, reset = remind_state.read_events(since, limit)
        except Exception as e:
            logger.warning("读提醒事件失败: %s", type(e).__name__)
            self._send_json_response(200, {"ok": True, "events": [],
                                           "last_id": 0, "reset": False})
            return
        if events is None:
            self._send_json_response(400, {"ok": False, "code": 400,
                                           "error": "invalid_since",
                                           "message": "since 必须是整数"})
            return
        self._send_json_response(200, {"ok": True, "events": events,
                                       "last_id": last_id, "reset": reset})

    def _serve_indicator(self):
        """GET /api/indicator?code=600519.SH&formula=KDJ&arg=9,3,3&period=1d&count=120 — 内置公式指标。

        formula 白名单见 INDICATOR_FORMULAS（接口文档内置公式）；不在白名单返回 400。
        TDX 不可用/超时返回 503（不会 hang，tdx_client 内部已包超时）。
        """
        from urllib.parse import urlparse, parse_qs
        qs = parse_qs(urlparse(self.path).query)
        code = (qs.get("code", [""])[0] or "").strip().upper()
        formula = (qs.get("formula", [""])[0] or "").strip().upper()
        arg = (qs.get("arg", [""])[0] or "").strip()
        period = (qs.get("period", ["1d"])[0] or "1d").strip().lower()
        if not code or not _CODE_PATTERN.match(code):
            self._send_json_response(400, {"ok": False, "code": 400, "error": "invalid_code",
                                           "message": "code 需形如 600519.SH / 000001.SZ"})
            return
        if formula not in INDICATOR_FORMULAS:
            self._send_json_response(400, {"ok": False, "code": 400, "error": "invalid_formula",
                                           "message": f"formula 仅支持 {list(INDICATOR_FORMULAS)}"})
            return
        if arg and not _FORMULA_ARG_PATTERN.match(arg):
            self._send_json_response(400, {"ok": False, "code": 400, "error": "invalid_arg",
                                           "message": "arg 仅允许数字、逗号、小数点、负号"})
            return
        if period not in MINUTE_PERIODS:
            self._send_json_response(400, {"ok": False, "code": 400, "error": "invalid_period",
                                           "message": f"period 仅支持 {list(MINUTE_PERIODS)}"})
            return
        try:
            count = max(1, min(int((qs.get("count", ["120"])[0] or "120")), 1000))
        except (ValueError, TypeError):
            count = 120
        if not TDX_OK:
            self._send_json_response(503, {"ok": False, "code": 503, "error": "tdx_unavailable",
                                           "message": "tdx_client 不可用"})
            return
        try:
            result = tdx_client.get_formula_indicator(formula, arg, stock_code=code,
                                                      period=period, count=count)
        except ValueError as e:
            self._send_json_response(400, {"ok": False, "code": 400, "error": "invalid_formula",
                                           "message": str(e)})
            return
        except Exception as e:
            # 细节只写日志，不回显给客户端（巡检 P2-5）
            logger.warning("get_formula_indicator 异常: %s", e)
            self._send_json_response(503, {"ok": False, "code": 503, "error": "tdx_error",
                                           "message": "指标计算失败"})
            return
        if result is None:
            self._send_json_response(503, {"ok": False, "code": 503, "error": "tdx_unavailable",
                                           "message": "通达信 TQ 调用失败或超时"})
            return
        self._send_json_response(200, {
            "ok": True,
            "stock": code,
            "formula": formula,
            "arg": arg,
            "period": period,
            "data": result,
        })

    def _serve_tdx_refresh(self):
        """GET /api/tdx/refresh?market=AG&force=1[&codes=600519.SH,000001.SZ&period=1d]

        让**通达信客户端**去刷新自己的缓存 —— 走 TPythClient.dll 的
        `ReFreshCacheAll` / `ReFreshCacheKLine`，**不是 GUI 交互**。

        - `market=AG`（默认）/ HK / US …
        - `force=1` 强制重新拉
        - 给了 `codes` 就走 `ReFreshCacheKLine`（单只按需补数据），`period` 只支持 1m/5m/1d

        ⚠️ **实测（2026-12-10）：这两个命令都不会批量下沪深京日线文件** ——
           `refresh_cache` 刷的是行情快照，`refresh_kline` 只对"按需单只"生效。
           批量下日线仍然只有客户端自己的「盘后数据下载」
           （见 tools/tdx_afterhours.py）。这里暴露出来是为了能脚本化地
           触发**单只**补数据 / 刷快照（不用点界面）。
        """
        from urllib.parse import urlparse, parse_qs
        qs = parse_qs(urlparse(self.path).query)
        market = (qs.get("market", ["AG"])[0] or "AG").strip().upper()
        force = (qs.get("force", ["0"])[0] or "0").strip() in ("1", "true", "yes")
        period = (qs.get("period", ["1d"])[0] or "1d").strip().lower()
        codes = [c.strip().upper() for c in
                 (qs.get("codes", [""])[0] or "").split(",") if c.strip()]
        if not TDX_OK:
            self._send_json_response(503, {"ok": False, "code": 503,
                                           "error": "tdx_unavailable",
                                           "message": "tdx_client 不可用"})
            return
        try:
            if codes:
                if period not in ("1m", "5m", "1d"):
                    self._send_json_response(400, {"ok": False, "code": 400,
                                                   "error": "invalid_period",
                                                   "message": "period 仅支持 1m / 5m / 1d"})
                    return
                result = tdx_client.refresh_kline(codes, period=period)
            else:
                result = tdx_client.refresh_cache(market=market, force=force)
        except Exception as e:
            logger.warning("tdx refresh 异常: %s", e)
            self._send_json_response(503, {"ok": False, "code": 503,
                                           "error": "tdx_error",
                                           "message": "刷新失败"})
            return
        if result is None:
            self._send_json_response(503, {"ok": False, "code": 503,
                                           "error": "tdx_unavailable",
                                           "message": "通达信 TQ 调用失败或超时"})
            return
        self._send_json_response(200, {
            "ok": True,
            "mode": "refresh_kline" if codes else "refresh_cache",
            "market": market, "force": force, "period": period,
            "codes": codes, "result": result,
        })

    def _serve_tdx_stocklist(self):
        """GET /api/tdx/stocklist — 客户端的沪深京 A 股代码列表。

        给 `tools/tdx_afterhours.py` 用：命令式下载的代码表必须来自
        **客户端自己的股票列表**，不能只来自本地 `.day` 文件 ——
        后者漏掉「本地还没有文件」的品种（新股、刚退市再上市…），
        那些品种就永远拉不到数据。
        """
        if not TDX_OK:
            self._send_json_response(503, {"ok": False, "code": 503,
                                           "error": "tdx_unavailable",
                                           "message": "tdx_client 不可用"})
            return
        try:
            sl = tdx_client.get_a_share_list()
        except Exception as e:
            logger.warning("get_a_share_list 异常: %s", e)
            self._send_json_response(503, {"ok": False, "code": 503,
                                           "error": "tdx_error",
                                           "message": "取股票列表失败"})
            return
        codes = sorted({(x.get("Code") or "").strip().upper()
                        for x in (sl or []) if x.get("Code")})
        self._send_json_response(200, {"ok": True, "count": len(codes),
                                       "codes": codes})

    def _serve_period_compare(self):
        """GET /api/data/period_compare — 1d/3d/5d/10d 累计流入流出总额 + 近5日明细。"""
        payload = build_period_compare()
        self._send_json_response(200, payload)

    def _serve_daily_top(self):
        """GET /api/data/daily_top?n=6 — 最近 N 个交易日的 TOP 流入/流出快照（含每日明细）。"""
        from urllib.parse import urlparse, parse_qs
        qs = parse_qs(urlparse(self.path).query)
        try:
            n = int(qs.get("n", ["6"])[0])
        except (ValueError, TypeError):
            n = 6
        n = max(1, min(n, DAILY_MAX_DAYS))
        with DATA_LOCK:
            summaries = {k: dict(v) for k, v in LATEST["daily_summaries"].items()}
        sorted_dates = sorted(summaries.keys())
        last_n_dates = sorted_dates[-n:]  # 升序：早 → 晚
        daily = []
        for date in last_n_dates:
            entry = summaries[date]
            top = entry.get("stock_top", [])
            bot = entry.get("stock_bottom", [])
            # 若 summary 里没显式存 inflow/outflow_total，从明细实时算（兼容 demo 数据）
            inflow_total = entry.get("inflow_total")
            if inflow_total is None:
                inflow_total = sum_period_amount(top)
            outflow_total = entry.get("outflow_total")
            if outflow_total is None:
                outflow_total = abs(sum_period_amount(bot))
            daily.append({
                "date": date,
                "inflow_total": inflow_total,
                "outflow_total": outflow_total,
                "stock_top": top,
                "stock_bottom": bot,
                "industry_top": entry.get("industry_top", []),
                "industry_bottom": entry.get("industry_bottom", []),
                "concept_top": entry.get("concept_top", []),
                "concept_bottom": entry.get("concept_bottom", []),
                "saved_at": entry.get("saved_at"),
            })
        payload = {
            "daily": daily,
            "have_count": len(daily),
            "requested": n,
        }
        self._send_json_response(200, payload)

    def _serve_latest_snapshot(self):
        """GET /api/data/latest — 返回最近 1 日的完整 TOP 快照（休市时给前端兜底渲染）。

        优先返回 daily_summaries 中最近一日（升序排序最后一项）；
        若 daily_summaries 为空（首次启动且未保存），fallback 到 LATEST 实时数据。
        """
        with DATA_LOCK:
            summaries = {k: dict(v) for k, v in LATEST["daily_summaries"].items()}
            live_stock_top = list(LATEST.get("stock_top", []))
            live_industry_top = list(LATEST.get("industry_top", []))
            live_concept_top = list(LATEST.get("concept_top", []))
            live_stock_bottom = list(LATEST.get("stock_bottom", []))
            live_industry_bottom = list(LATEST.get("industry_bottom", []))
            live_concept_bottom = list(LATEST.get("concept_bottom", []))
        sorted_dates = sorted(summaries.keys())
        if sorted_dates:
            latest_date = sorted_dates[-1]
            entry = summaries[latest_date]
            payload = {
                "source": "daily_snapshot",
                "date": latest_date,
                "saved_at": entry.get("saved_at"),
                "stock_top": entry.get("stock_top", []),
                "stock_bottom": entry.get("stock_bottom", []),
                "industry_top": entry.get("industry_top", []),
                "industry_bottom": entry.get("industry_bottom", []),
                "concept_top": entry.get("concept_top", []),
                "concept_bottom": entry.get("concept_bottom", []),
            }
        elif live_stock_top or live_industry_top or live_concept_top:
            payload = {
                "source": "live",
                "date": None,
                "saved_at": None,
                "stock_top": live_stock_top,
                "stock_bottom": live_stock_bottom,
                "industry_top": live_industry_top,
                "industry_bottom": live_industry_bottom,
                "concept_top": live_concept_top,
                "concept_bottom": live_concept_bottom,
            }
        else:
            payload = {
                "source": "empty",
                "date": None,
                "saved_at": None,
                "stock_top": [],
                "stock_bottom": [],
                "industry_top": [],
                "industry_bottom": [],
                "concept_top": [],
                "concept_bottom": [],
            }
        self._send_json_response(200, payload)

    def _serve_file(self, name, ctype):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), name)
        try:
            st = os.stat(path)
        except FileNotFoundError:
            # 白名单里有但磁盘上没有（例如 favicon.ico）—— 回 404。
            # 注意 FileNotFoundError 是 OSError 的子类，必须排在 OSError 之前：
            # 原来顺序反了，异常被 OSError 吞掉后**一个响应都不发**就断连
            # （2026-11-22 巡检 P1-4，实测 /favicon.ico → RemoteDisconnected）
            self._send_not_found()
            return
        except OSError as e:
            logger.warning("stat file failed (%s): %s", name, e)
            self._send_not_found()
            return

        # ETag/304：静态资源（echarts.min.js 有 1MB）每次全量重传太浪费。
        # HTML 用 no-store（改了必须立刻生效），其余用 no-cache + ETag
        # （浏览器每次带 If-None-Match 来问，未变就回 304）。
        etag = '"%x-%x"' % (int(st.st_mtime), st.st_size)
        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            return

        try:
            with open(path, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("ETag", etag)
            self.send_header("Cache-Control",
                             "no-store" if ctype.startswith("text/html") else "no-cache")
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            logger.debug("client disconnected during file response: %s", name)
        except FileNotFoundError:
            self._send_not_found()
        except OSError as e:
            logger.warning("send file failed (%s): %s", name, e)

    def _serve_json(self):
        # 锁内只读拷贝 dict（list 是共享引用可接受，因为只读不写）
        with DATA_LOCK:
            payload = {
                "timestamp": LATEST["timestamp"],
                "is_trading": LATEST["is_trading"],
                "error": LATEST["error"],
                "source": LATEST.get("source"),
                "stock_top": LATEST["stock_top"],
                "stock_bottom": LATEST["stock_bottom"],
                "industry_top": LATEST["industry_top"],
                "industry_bottom": LATEST["industry_bottom"],
                "concept_top": LATEST["concept_top"],
                "concept_bottom": LATEST["concept_bottom"],
            }
        # 序列化 + 网络写出放锁外，避免慢 IO 阻塞其它请求
        self._send_json_response(200, payload)

    def _serve_history(self):
        # 锁内完成序列化：history 是可变结构，锁外 dumps 会与后台追加并发
        with DATA_LOCK:
            body = json.dumps({"history": LATEST["history"]}, ensure_ascii=False, default=str)
        self._send_json_data(200, body.encode("utf-8"))

    def _serve_trend(self):
        # 锁内完成序列化（同上，防止 RuntimeError: dictionary changed size / 截断 JSON）
        with DATA_LOCK:
            hist = LATEST["history"]
            # names 从 LATEST["stock_top/industry_top/concept_top"] + history 字典 key 合并获取
            # 这样 history 里有但 TOP 列表里没有的 key（流出股、流出行业/概念）也能正确显示名字
            # 这些字段在纯 TDX 数据源下可能是 None（行业/概念榜要 akshare 才有）——
            # 直接下标会抛 TypeError，前端每次拉趋势图都会断连（实测 107 次）
            stock_top = (LATEST["stock_top"] or [])[:STOCK_TOP_N]
            stock_bot = (LATEST["stock_bottom"] or [])[:STOCK_TOP_N]
            stock_nm = {str(r.get("股票代码", "")): str(r.get("股票简称", "")) for r in stock_top + stock_bot}
            for code in hist["stock"].keys():
                if code not in stock_nm:
                    # history key 是股票代码本身，名字就用代码（兜底）
                    stock_nm[code] = code
            industry_top = (LATEST["industry_top"] or [])[:IND_TOP_N]
            industry_bot = (LATEST["industry_bottom"] or [])[:IND_TOP_N]
            ind_nm = {str(r.get("行业", "")): str(r.get("行业", "")) for r in industry_top + industry_bot}
            for k in hist["industry"].keys():
                if k not in ind_nm:
                    ind_nm[k] = k
            concept_top = (LATEST["concept_top"] or [])[:CONCEPT_TOP_N]
            concept_bot = (LATEST["concept_bottom"] or [])[:CONCEPT_TOP_N]
            con_nm = {str(r.get("行业", "")): str(r.get("行业", "")) for r in concept_top + concept_bot}
            for k in hist["concept"].keys():
                if k not in con_nm:
                    con_nm[k] = k
            payload = {
                "timestamps": hist["timestamps"],
                "industry": hist["industry"],
                "stock": hist["stock"],
                "concept": hist["concept"],
                "market": hist["market"],
                "names": {
                    "stock": stock_nm,
                    "industry": ind_nm,
                    "concept": con_nm,
                },
                "market_net": LATEST["market_net"],
            }
            body = json.dumps(payload, ensure_ascii=False, default=str)
        self._send_json_data(200, body.encode("utf-8"))

    def _serve_health(self):
        health = {
            "tdx_client_available": TDX_OK,
            "akshare_available": AK_OK,
            "current_source": LATEST.get("source"),
            "last_timestamp": LATEST["timestamp"],
            "last_error": LATEST["error"],
        }
        if TDX_OK:
            # 只读缓存，**不做实时 TQ 调用**。
            # 原来的实时 health_check 带 3s 超时，而全市场扫描期间 TQ 必然忙
            # → 必然超时 → 把健康看板误报成 fail → keepalive 连续 3 次后重启
            # → 再烧一个 TQ 槽位。这是 2026-11-22 重启风暴的根因（巡检 P1-1）。
            health["tdx_health"] = TDX_HEALTH.get("state", "unknown")
            if TDX_HEALTH.get("error"):
                health["tdx_health_error"] = str(TDX_HEALTH["error"])[:200]
        # A 股列表的真实来源：通达信没登录时走的是新浪兜底，
        # 页面上数据"看起来正常"但口径不同 —— 这里显式暴露出来，
        # 免得"通达信登录失败"被当成一切正常。
        try:
            health["a_share_source"] = tdx_client.get_a_share_source()
        except Exception:
            health["a_share_source"] = "unknown"
        # 全市场资金流共享缓存的状态（看板与告警监控共用同一份）
        try:
            health["market_flow_cache"] = tdx_client.market_flow_cache_stats()
        except Exception:
            health["market_flow_cache"] = {"error": "unavailable"}
        self._send_json_response(200, health)

    def _serve_alerts(self):
        """实时异动监测状态"""
        global _alert_monitor_inst
        if not _alert_monitor_inst:
            payload = {"enabled": False, "reason": "alert_monitor 未启动"}
        else:
            m = _alert_monitor_inst
            payload = {
                "enabled": True,
                "full_watchlist_size": len(m._full_watchlist),
                "hot_watchlist_size": len(m._hot_watchlist),
                "subscribed_size": len(m._subscribed),
                # 一律用 .get()：stats 由后台线程并发改，硬索引遇到键缺失会抛
                # KeyError 冒泡到 handle_one_request —— 客户端收到空连接（巡检 P2-4）
                "alerts_sent": m.stats.get("alerts_sent", 0),
                "warn_sent": m.stats.get("warn_sent", 0),
                "events_received": m.stats.get("events_received", 0),
                "events_coalesced": m.stats.get("events_coalesced", 0),
                "events_dropped": m.stats.get("events_dropped", 0),
                "event_queue_size": m._event_queue.qsize(),
                "scans_done": m.stats.get("scans_done", 0),
                "started_at": m.stats.get("started_at"),
                "scan_interval_sec": getattr(m, "scan_interval_sec", None),
                "hot_watchlist_sample": sorted(m._hot_watchlist)[:10],
            }
        # 飞书推送状态也挂在这儿 —— 推送失败要能在看板上看到，
        # 而不是只埋在 logs/feishu.log 里
        try:
            import feishu_push
            payload["feishu"] = feishu_push.status()
        except Exception as e:
            payload["feishu"] = {"error": str(e)[:200]}
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        # 走统一出口（CORS 收敛 + no-store + 断连保护）
        self._send_json_data(200, data)

    def _serve_feishu_status(self):
        """GET /api/feishu/status — 飞书推送通道与队列状态"""
        try:
            import feishu_push
            payload = feishu_push.status()
        except Exception as e:
            payload = {"ok": False, "error": str(e)[:200]}
        self._send_json_response(200, payload)


def _safe_close_tdx() -> None:
    """关闭 TDX 连接（关停线程调用；自己吞掉所有异常）。

    单独抽出来是为了能在独立线程里跑 —— close() 可能卡在 tdx_client._init_lock 上
    （后台线程正卡在 TQ 调用里时），而关停流程不能被无限期挂住（巡检 P0-4）。

    ⚠️ **drain 等待从 8 秒加到 30 秒**（2026-12-09）：
      close() 要等"在途 TQ 调用归零"才敢关连接（防通达信客户端崩溃）。
      8 秒太短 —— 主拉数 `batch_fund_flow(timeout=240)` 一轮要几分钟，
      关停时它必然还在跑 → drain 必然不净 → **跳过 close → mode 槽位泄漏**
      → 漏光 4 个后 TQ 再也起不来（2026-12-09 实测到的故障）。
      配合 `_SHUTDOWN`（不再开始新拉数）+ 加长的 join，这一轮能 drain 干净。
    """
    try:
        tdx_client.close(timeout=30)
    except Exception as e:
        logger.warning("[stop] TDX 关闭异常: %s", e)


def _is_port_in_use(port, host="127.0.0.1", timeout=1.5):
    """端口已有监听则返回 True（用于启动前自检，避免 bind 报一串 traceback）"""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except (ConnectionRefusedError, socket.timeout, OSError):
        return False


def main(port=None, fetch_interval=180):
    # 端口 / 绑定可通过环境变量覆盖
    if port is None:
        port = DASHBOARD_PORT
    bind_host = os.environ.get("DASHBOARD_BIND", "127.0.0.1")  # 默认仅本机；局域网访问需显式设 0.0.0.0

    # 启动前端口占用自检：占用时直接报错退出，提示如何清理残留进程
    if _is_port_in_use(port):
        print(f"[FAIL] 端口 {port} 已被占用，看板未启动。", flush=True)
        print("  清理残留进程（PowerShell）:", flush=True)
        print(f"  Get-NetTCPConnection -LocalPort {port} -State Listen | "
              "ForEach-Object { Stop-Process -Id $_.OwningProcess -Force }", flush=True)
        sys.exit(2)

    print(f"[{bj_now_naive():%H:%M:%S}] 启动 A 股资金流看板")
    print(f"  数据源: {'通达信 TdxQuant' if TDX_OK else 'akshare 兜底'}")
    print(f"  访问地址: http://localhost:{port}/")
    print(f"  后台拉数间隔: {fetch_interval}s")
    print(f"  Ctrl+C 停止")

    # 通达信客户端守护（原来放在模块级 —— import 这个文件就会抢一个 TQ 槽位）
    _precheck_tdx_client()

    # 启动实时异动监测（如果有 alert_monitor）
    global _alert_monitor_inst
    if ALERT_OK and TDX_OK and not _ALERT_MONITOR_ENABLED:
        print("  实时异动监测: [SKIP] ALERT_MONITOR_ENABLED=0，已暂停"
              "（不检测 / 不推飞书 / 不回推通达信）", flush=True)
    elif ALERT_OK and TDX_OK:
        try:
            # 复用看板的 tqcenter 实例，避免重复 init 占槽位
            # 注意：如果 tdx_client 还没 init，alert_monitor 也会失败 — 后台会持续报错
            _alert_monitor_inst = alert_monitor.RealtimeAlertMonitor()
            # 直接复用 tdx_client.tq（即使未 init 也无妨，alert_monitor 内部会报错但不影响启动）
            _alert_monitor_inst.init_tq(existing_tq=tdx_client.tq)
            alert_monitor.default_watchlist(_alert_monitor_inst)
            _alert_monitor_inst.start()
            print(f"  实时异动监测: [OK] 已启动（候选池 {len(_alert_monitor_inst._full_watchlist)} 只，实时订阅 {len(_alert_monitor_inst._hot_watchlist)} 只）", flush=True)
        except Exception as e:
            print(f"  实时异动监测: [FAIL] 启动失败: {e}", flush=True)
            _alert_monitor_inst = None

    # 优雅退出：后台线程用 stop_event 控制，非 daemon；Ctrl+C 时 join
    stop_event = threading.Event()

    def make_thread(target, *args):
        th = threading.Thread(target=target, args=args, daemon=False)
        th.start()
        return th

    bg_thread = make_thread(background_loop, fetch_interval, stop_event)
    period_thread = make_thread(period_background_loop, PERIOD_FETCH_INTERVAL, stop_event)
    daily_thread = make_thread(daily_snapshot_loop, 60, stop_event)
    # 0AMV 定时推送（14:45 实时 / 15:01 收盘）。模块不可用时不启线程 ——
    # 宁可没这个功能，也别让看板因为它起不来。
    oamv_thread = None
    if OAMV_OK:
        oamv_thread = make_thread(oamv_push.loop, 20, stop_event)

    # 自选提醒循环（盘中每 5 分钟 + 15:05 收盘确认）。同样"模块不可用就不启线程"。
    remind_thread = None
    if REMIND_OK and _REMIND_ENABLED:
        try:
            remind_thread = make_thread(remind_engine.loop,
                                        remind_engine.INTERVAL_SEC, stop_event)
        except Exception as e:
            logger.warning("提醒线程启动失败: %s", e)
            remind_thread = None
    elif REMIND_OK:
        print("  自选提醒: [SKIP] REMIND_ENABLED=0，已暂停", flush=True)

    # 港股全量列表（2807 只）拉一次要 **49 秒** —— 放后台线程预热，
    # 缓存落盘到 logs/hk_list.json（TTL 24h）。这样用户搜港股时已经就绪，
    # 看板重启也不用重拉。失败只记日志，不影响启动。
    try:
        import watchlist_search as _wsearch
        if _wsearch.warm_hk_list_async():
            print("  港股列表: [..] 后台预热中（约 50 秒，落盘 logs/hk_list.json）", flush=True)
        else:
            print("  港股列表: [OK] 已有缓存", flush=True)
        # 场外基金列表（2026-12-07）：ak.fund_name_em() 要 12.4 秒，
        # 同样后台预热 + 落盘 logs/fund_list.json。
        if _wsearch.warm_fund_list_async():
            print("  场外基金列表: [..] 后台预热中（约 12 秒，落盘 logs/fund_list.json）", flush=True)
        else:
            print("  场外基金列表: [OK] 已有缓存", flush=True)
    except Exception as e:
        logger.warning("港股/场外基金列表预热启动失败: %s", type(e).__name__)

    # 立即拉一次（独立线程）
    def initial_fetch():
        try:
            fetch_once()
        except Exception as e:
            print(f"[init] error: {e}", flush=True)
    threading.Thread(target=initial_fetch, daemon=True).start()

    # 优雅关停：keepalive 重启看板前 POST /api/shutdown（仅本机），
    # 让这里走 finally 分支正常退出 —— 归还通达信的 TQ 槽位，别被强杀烧掉
    global _SHUTDOWN_HOOK

    srv = None
    try:
        # 注意：srv 的创建必须在 try 之内（巡检 P0-5）。
        # 原来它建在 try 外面，bind 失败时异常直接抛出 main()，
        # 而下面 3 个后台线程是**非守护**线程 —— 解释器会一直等它们，
        # 进程既不退出也不调 tdx_client.close()，TQ 槽位永久占死。
        srv = ThreadingHTTPServer((bind_host, port), Handler)
        print(f"  [OK] HTTP 服务启动: {bind_host}:{port}（线程化）", flush=True)

        def _shutdown_hook():
            try:
                srv.shutdown()
            except Exception:
                pass

        _SHUTDOWN_HOOK = _shutdown_hook
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n[stop] Ctrl+C 收到，开始优雅退出", flush=True)
    except OSError as e:
        print(f"[FAIL] HTTP 服务启动失败（{bind_host}:{port}）: {e}", flush=True)
        print("  清理残留进程（PowerShell）:", flush=True)
        print(f"  Get-NetTCPConnection -LocalPort {port} -State Listen | "
              "ForEach-Object { Stop-Process -Id $_.OwningProcess -Force }", flush=True)
    finally:
        # 通知后台线程停
        stop_event.set()
        # ⚠️ **同时禁止开始新的 TDX 拉数**（2026-12-09 槽位泄漏修复）。
        #    没有这个，主拉数（batch_fund_flow timeout=240）会在关停过程中
        #    又开始一轮新的几分钟拉数 → close() 的 drain 永远等不到归零
        #    → 跳过 close → mode 槽位泄漏。
        _SHUTDOWN.set()
        # 关 HTTP（shutdown 停服务循环，server_close 才真正释放端口）
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass
        # 等后台线程（最多 25s）
        # ⚠️ **10 秒不够**（2026-12-09 槽位泄漏修复）：主拉数一轮要几分钟，
        #    join 超时就放弃 → 它还在跑 → close() drain 不净 → 跳过 close
        #    → mode 槽位泄漏 → 漏光后 TQ 再也起不来。
        #    25 秒配合 `_SHUTDOWN`（不再开新拉数）能让绝大多数情况 drain 干净。
        stuck = []
        join_list = [("background_loop", bg_thread),
                     ("period_background_loop", period_thread),
                     ("daily_snapshot_loop", daily_thread)]
        if oamv_thread is not None:
            # 0AMV 线程也会往飞书队列入队 —— 必须排在 feishu_push.shutdown()
            # 之前 join 掉，否则它 shutdown 之后又入队的消息就永远发不出去了
            join_list.append(("oamv_push_loop", oamv_thread))
        if remind_thread is not None:
            # 提醒线程同理：它也往飞书入队 + 写事件流
            join_list.append(("remind_loop", remind_thread))
        for name, th in join_list:
            th.join(timeout=25)
            if th.is_alive():
                logger.warning("[stop] %s 未能在 25s 内退出，强制离开", name)
                stuck.append(name)
        # 停告警监控（它的线程还在用 TQ；不停就关连接 = 在活跃调用上 CloseConnect，
        # 那是通达信客户端崩溃的诱因，巡检 P2-6）
        if _alert_monitor_inst is not None:
            try:
                _alert_monitor_inst.stop()
            except Exception:
                pass
        # 关 TDX 资源（如果有）—— 这一步会归还通达信的 TQ 槽位，必须在强退前做。
        # close() 可能卡在 _init_lock 上（后台线程正卡在 TQ 调用里），
        # 所以放独立线程并限时等待：卡住就直接走 os._exit 兜底，
        # 绝不能让 finally 永远结束不了（巡检 P0-4）。
        #
        # ⚠️ **join 40 秒**（原 10）：close 内部要 drain 到 30 秒，
        #    这里必须比它更久，否则 close 线程还在跑就被 os._exit 砍掉
        #    —— 那就等于又漏一个槽位。
        if TDX_OK:
            closer = threading.Thread(target=_safe_close_tdx, daemon=True)
            closer.start()
            closer.join(timeout=40)
            if closer.is_alive():
                logger.warning("[stop] TDX 关闭超时（40s），槽位可能泄漏")
                stuck.append("tdx_client.close")
            else:
                logger.info("[stop] TDX 关闭完成（槽位应已归还）")
        # 把飞书队列里没发完的消息补发掉。
        # 必须放在 os._exit(0) 之前 —— os._exit 不跑 atexit，队列里的消息会全丢。
        try:
            import feishu_push
            feishu_push.shutdown(5.0)
        except Exception as e:
            logger.warning("[stop] 飞书推送收尾异常: %s", e)
        print("[stop] 退出完成", flush=True)
        if stuck:
            # 后台线程卡在 TQ 调用里退不出来时，它们是非守护线程 —— 解释器会
            # 一直等它们，进程就永远不退出（端口也不释放，看着像"关了没关"）。
            # 资源已经清理干净，这里直接结束进程。
            print(f"[stop] {', '.join(stuck)} 未退出，强制结束进程", flush=True)
            try:
                sys.stdout.flush()
                sys.stderr.flush()
            except Exception:
                pass
            os._exit(0)


if __name__ == "__main__":
    main()