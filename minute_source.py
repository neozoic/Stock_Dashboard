#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""分钟数据源 —— 外部 API（新浪 / 腾讯）。

为什么需要这个模块（2026-12-10 实测）：
  通达信客户端的**分钟数据下载停更了**：
    - `vipdoc/<market>/minline/*.lc1`（1分钟）最后更新 2026-04-28
    - `vipdoc/<market>/fzline/*.lc5`（5分钟）最后更新 2026-03-27
    - 而 `lday/*.day`（日线）是正常的
  决定性实验：把 `sh600519.lc1` 临时改名 → 看板 `/api/minute` 立刻返回 count=0，
  客户端也不会重建文件 ⇒ **TQ 的分钟数据完全由本地文件支撑，没有服务器兜底**。
  后果：分时图 / 5分钟 / 15分钟 / 30分钟 / 1小时 全部不可用（实测 5m/15m/30m/1h
  连一根都没有）。

  ⇒ 策略（与「通达信只保留日K及以上」对齐）：
    - **日K及以上（1d/1w/1mon）仍走通达信** —— 那正是 TDX 该干的活
    - **日内周期走外部 API**，本模块负责

外部源：
  1. 新浪 raw：``quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData``
     ``?symbol=sh600519&scale=1&ma=no&datalen=N``
     - 1~2 秒；scale 支持 1/5/15/30/60；sh/sz/**bj** 都支持（北交所实测可用）
     - datalen 上限 1023，1分钟约覆盖 4 个交易日
  2. 腾讯 raw：``ifzq.gtimg.cn/appstock/app/kline/mkline?param=sh600519,m1,,N``
     - 320 根/次；m1/m5/m15/m30/m60
     - ⚠️ host 是 ``ifzq.gtimg.cn`` —— 带 ``web.`` 前缀会 301 重定向到空响应

口径与单位（**踩过的坑**）：
  - 两家都是**不复权**，与 TDX `get_minute_bars` 默认 ``dividend_type="none"`` 一致
    （与 ``stock_dashboard._patch_stock_tail`` 里那条同款约束）
  - 腾讯的 K 线数组是 ``[时间, 开, 收, 高, 低, 量, {}, 换手率]`` ——
    **收在高低之前**，且**量是「手」**；新浪与 TDX 的量是「股」
  - 新浪的成交额是「元」，TDX 的成交额是「万元」⇒ 本模块统一折算成
    「股 / 万元」，跟 TDX 的口径对齐，前端不用改

输出统一成前端 ``renderMinuteChart`` 要的结构：
  ``{"timestamps":[], "Open":[], "High":[], "Low":[], "Close":[], "Volume":[], "Amount":[]}``
时间戳**保留到秒**（x 轴显示时分；只有日期的话 240 根会糊成一根）。

**运维开关**：设 ``MINUTE_SOURCE_FORCE_FAIL=1`` 可让所有外部源直接失败，
用来强制走「降级到通达信陈旧数据」那条路径 —— 既是排障手段（看降级态长什么样），
也让这条安全网**能被定期演练**（不演练的兜底路径很快就会烂掉）。
"""
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone, time as dtime

logger = logging.getLogger(__name__)

BJ = timezone(timedelta(hours=8))

# 外部源支持的日内周期 → 分钟数（日K及以上不在本模块职责内）
EXTERNAL_PERIODS = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "1h": 60}

# 交易所 → 外部源的代码前缀（新浪/腾讯一致）
_PREFIX = {"SH": "sh", "SZ": "sz", "BJ": "bj"}

HTTP_TIMEOUT = 8.0
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0 Safari/537.36"

# 缓存：盘中 60s（分时图要跟得上），非盘中 1 小时（别白烧外部 API）
TTL_ACTIVE = 60.0
TTL_IDLE = 3600.0
MAX_ENTRIES = 8

# 腾讯单次最多 320 根；新浪 datalen 上限 1023
TENCENT_MAX = 320
SINA_MAX = 1023

_cache = {}
_lock = threading.Lock()


# ---------------------------------------------------------------- 基础工具

def _symbol(code):
    """600519.SH -> sh600519；BJ 也支持（新浪/腾讯实测可用）。"""
    try:
        num, mkt = code.split(".")
    except (ValueError, AttributeError):
        return None
    p = _PREFIX.get(mkt.upper())
    return (p + num) if p else None


def _to_float(x, default=0.0):
    try:
        f = float(x)
    except (TypeError, ValueError):
        return default
    if f != f or f in (float("inf"), float("-inf")):   # NaN / inf
        return default
    return f


_direct_opener = None
_proxy_opener = None


def _opener(direct):
    """打开器。``direct=True`` ⇒ **强制不走代理**；否则用系统默认（可能带代理）。"""
    global _direct_opener, _proxy_opener
    if direct:
        if _direct_opener is None:
            _direct_opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({}))
        return _direct_opener
    if _proxy_opener is None:
        _proxy_opener = urllib.request.build_opener()
    return _proxy_opener


def _http_json(url, timeout=HTTP_TIMEOUT):
    """取 JSON。失败返回 None（**不抛异常** —— 调用方要能串行 failover）。

    ⚠️ **直连优先**（2026-12-10 补）：urllib 在 Windows 上**会读注册表的系统代理**
    （``HKCU\\...\\Internet Settings`` 的 ``ProxyEnable``/``ProxyServer``）。
    本机当前是 ``ProxyEnable=0``（关着），但 ``ProxyServer=127.0.0.1:7890``
    还留着 —— 一旦有人打开 Clash，取数就会全走那个代理；
    代理进程没起来 ⇒ 连接被拒 ⇒ 分分钟数据全断 ⇒ 悄悄回落成
    2026-04-28 的通达信陈旧数据（看板上还标着「外部 API」，很难排查）。
    ⇒ 与升级脚本同一条纪律：**显式直连优先**，代理只在直连失败时兜底。
    """
    if os.environ.get("MINUTE_SOURCE_FORCE_FAIL") == "1":
        return None
    req = urllib.request.Request(url, headers={"User-Agent": UA,
                                               "Accept": "*/*"})
    raw = None
    for direct in (True, False):
        try:
            with _opener(direct).open(req, timeout=timeout) as r:
                raw = r.read()
            break
        except Exception as e:
            logger.warning("外部分钟源请求失败（%s%s）%s: %s",
                           url.split("?")[0], "，直连" if direct else "，代理",
                           type(e).__name__, e)
    if raw is None:
        return None
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        logger.warning("外部分钟源返回非 JSON（%s）", url.split("?")[0])
        return None


def _in_active_window(now=None):
    """是否「盘中活跃窗口」（北京时间 09:00~15:30，含盘前盘后各半小时）。

    只影响缓存 TTL，不影响数据正确性 —— 拿不到交易日历时降级为只判工作日
    （宁可多打一次外部 API，也不要完全不更新）。
    """
    now = now or datetime.now(BJ)
    try:
        import alert_monitor
        if not alert_monitor.is_trading_day(now):
            return False
    except Exception:
        if now.weekday() > 4:
            return False
    t = now.time()
    return dtime(9, 0) <= t <= dtime(15, 30)


def _ttl():
    return TTL_ACTIVE if _in_active_window() else TTL_IDLE


# ---------------------------------------------------------------- 源 1：新浪

def fetch_sina(code, period, count):
    """新浪分钟 K 线。返回 bar 列表，失败返回 []。

    bar 形如 ``{"ts": "2026-12-10 15:00:00", "open":..., ..., "volume": 股, "amount": 元}``
    """
    scale = EXTERNAL_PERIODS.get(period)
    sym = _symbol(code)
    if not scale or not sym:
        return []
    n = max(1, min(int(count or 240), SINA_MAX))
    url = ("https://quotes.sina.cn/cn/api/json_v2.php/"
           "CN_MarketDataService.getKLineData?symbol=%s&scale=%d&ma=no&datalen=%d"
           % (sym, scale, n))
    data = _http_json(url)
    if not isinstance(data, list) or not data:
        return []
    bars = []
    for it in data:
        if not isinstance(it, dict):
            continue
        ts = str(it.get("day") or "")[:19]
        if len(ts) < 16:
            continue
        bars.append({
            "ts": ts,
            "open": _to_float(it.get("open")),
            "high": _to_float(it.get("high")),
            "low": _to_float(it.get("low")),
            "close": _to_float(it.get("close")),
            "volume": _to_float(it.get("volume")),          # 股
            "amount": _to_float(it.get("amount")) / 10000.0,  # 元 → 万元
        })
    return bars


# ---------------------------------------------------------------- 源 2：腾讯

def fetch_tencent(code, period, count):
    """腾讯分钟 K 线。返回 bar 列表，失败返回 []。

    ⚠️ 数组字段序是 ``[时间, 开, 收, 高, 低, 量, {}, 换手率]``（收在高低之前），
    且**量是「手」** —— 要 ×100 折成股。
    """
    scale = EXTERNAL_PERIODS.get(period)
    sym = _symbol(code)
    if not scale or not sym:
        return []
    n = max(1, min(int(count or 240), TENCENT_MAX))
    url = ("https://ifzq.gtimg.cn/appstock/app/kline/mkline"
           "?param=%s,m%d,,%d" % (sym, scale, n))
    data = _http_json(url)
    if not isinstance(data, dict):
        return []
    node = (data.get("data") or {}).get(sym) or {}
    raw = node.get("m%d" % scale)
    if not isinstance(raw, list) or not raw:
        return []
    bars = []
    for row in raw:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        stamp = str(row[0] or "")          # 202612101500
        if len(stamp) < 12:
            continue
        ts = "%s-%s-%s %s:%s:00" % (stamp[0:4], stamp[4:6], stamp[6:8],
                                    stamp[8:10], stamp[10:12])
        o = _to_float(row[1])
        c = _to_float(row[2])
        h = _to_float(row[3])
        lo = _to_float(row[4])
        vol_sh = _to_float(row[5]) * 100.0    # 手 → 股
        # 腾讯的 mkline 不给成交额（第 7 位是空 dict）⇒ 用均价近似，
        # 与 TDX 的「万元」口径对齐（前端分时图不画成交额，只做兜底）
        bars.append({
            "ts": ts,
            "open": o,
            "high": h,
            "low": lo,
            "close": c,
            "volume": vol_sh,
            "amount": vol_sh * ((o + h + lo + c) / 4.0) / 10000.0,
        })
    return bars


# ---------------------------------------------------------------- 归一化

def bars_to_shape(bars):
    """bar 列表 → 前端要的结构（键名大小写与 TDX 一致，别改）。"""
    shape = {"timestamps": [], "Open": [], "High": [], "Low": [],
             "Close": [], "Volume": [], "Amount": []}
    for b in bars:
        shape["timestamps"].append(b.get("ts"))
        shape["Open"].append(b.get("open"))
        shape["High"].append(b.get("high"))
        shape["Low"].append(b.get("low"))
        shape["Close"].append(b.get("close"))
        shape["Volume"].append(b.get("volume"))
        shape["Amount"].append(b.get("amount"))
    return shape


def trim_to_last_day(bars):
    """只保留最后一个交易日（按日期）的 bar。

    为什么：分时图应当只显示**当天**这一场。盘中 09:35 时，新浪 datalen=240
    会横跨「昨天全天 + 今天开盘那几根」，直接画出来是条跨两天的曲线，很怪。
    （TDX 那套因为 lc1 停在收盘边界，天然只有一天，所以以前没暴露这个问题。）

    ⚠️ **只对 1m 用**（见 fetch_minute_bars 里的取舍）：5m/15m/30m/1h 是
    「分钟级 K 线」，用户要的就是多日历史 —— 1h 一天才 4 根，trim 完图表几乎空的。
    """
    if not bars:
        return bars
    last_day = str(bars[-1].get("ts") or "")[:10]
    return [b for b in bars if str(b.get("ts") or "")[:10] == last_day]


# ---------------------------------------------------------------- 对外主入口

def fetch_minute_bars(code, period, count=240, tdx_fallback=None,
                      trim_last_day=True):
    """取分钟数据。

    返回 ``(shape, source, stale, stale_until, note)``：
      - shape       前端结构（``bars_to_shape`` 的输出），拿不到时是 None
      - source      ``"sina"`` / ``"tencent"`` / ``"tdx-stale"`` / ``""``
      - stale       是不是降级来的陈旧数据
      - stale_until 陈旧数据的最后更新日期（只有 stale 时有值）
      - note        人类可读说明（前端显示用）

    ``tdx_fallback`` 是一个 callable，返回 TDX 原始结构
    （``{"timestamps":[...], "Open":[...], ...}``）或 None —— 外部源全挂时用它兜底。
    """
    key = (code, period, int(count or 0))
    now = time.time()
    ttl = _ttl()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit["ts"] < hit.get("ttl", ttl):
            return (hit["shape"], hit["source"], hit["stale"],
                    hit["stale_until"], hit["note"])

    shape = source = stale_until = None
    note = ""
    for name, fn in (("sina", fetch_sina), ("tencent", fetch_tencent)):
        try:
            bars = fn(code, period, count)
        except Exception as e:
            logger.warning("%s 分钟源异常(%s/%s): %s", name, code, period, type(e).__name__)
            bars = []
        if not bars:
            continue
        # 只对 1m 做「当天裁剪」：分时图要的是今天这一场；
        # 5m/15m/30m/1h 是分钟级 K 线，多日历史才是用户要的（1h 一天才 4 根）
        if trim_last_day and period == "1m":
            bars = trim_to_last_day(bars)
        if not bars:
            continue
        shape = bars_to_shape(bars)
        source = name
        note = "数据源 %s · 末根 %s" % ({"sina": "新浪", "tencent": "腾讯"}[name],
                                       shape["timestamps"][-1])
        break

    stale = False
    if shape is None and tdx_fallback is not None:
        # 外部源全挂 → 降级到通达信本地缓存（陈旧），**必须标注清楚**
        try:
            raw = tdx_fallback()
        except Exception as e:
            logger.warning("通达信降级取数异常(%s/%s): %s", code, period, type(e).__name__)
            raw = None
        if raw:
            shape = raw
            source = "tdx-stale"
            stale = True
            ts = shape.get("timestamps") or []
            stale_until = str(ts[-1])[:10] if ts else None
            note = ("外部分钟数据源不可用，已回落到通达信本地缓存"
                    + ("（最后更新 %s）" % stale_until if stale_until else ""))

    if shape is None:
        return (None, "", False, None, "分钟数据源均不可用")

    with _lock:
        _cache[key] = {"ts": now, "ttl": ttl, "shape": shape, "source": source,
                       "stale": stale, "stale_until": stale_until, "note": note}
        if len(_cache) > MAX_ENTRIES:
            oldest = min(_cache.items(), key=lambda kv: kv[1]["ts"])[0]
            _cache.pop(oldest, None)
    return (shape, source, stale, stale_until, note)


def clear_cache():
    """清缓存（测试/排障用）。"""
    with _lock:
        _cache.clear()


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    code = sys.argv[1] if len(sys.argv) > 1 else "600519.SH"
    for p in ("1m", "5m", "15m", "30m", "1h"):
        bars = fetch_sina(code, p, 240)
        if bars:
            print("新浪 %-4s %3d 根  首=%s 末=%s close=%s" %
                  (p, len(bars), bars[0]["ts"], bars[-1]["ts"], bars[-1]["close"]))
        else:
            print("新浪 %-4s 取不到" % p)
