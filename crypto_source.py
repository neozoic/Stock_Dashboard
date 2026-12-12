# -*- coding: utf-8 -*-
"""
加密货币取数 —— 币安行情镜像 `data-api.binance.vision`
=====================================================

**只支持 BTCUSDT 一个交易对**（2026-12-11 用户定的范围）。要加别的币：
往 `SUPPORTED` / `NAMES` 里各加一行即可，其余通路（搜索 / 现价 / K 线 /
提醒）都是按 `is_crypto()` 分流的，不用再改。

## 为什么是这个源（本机实测，2026-12-11）

| 源 | 结果 |
|---|---|
| `data-api.binance.vision` | ✅ 0.5s，实时（服务器时间与本机一致） |
| 币安主站 / OKX / Coinbase / Kraken / Bitstamp / 火币 | ❌ 全部超时 |
| 新浪 `btc_btcusd`、腾讯 `btc_usdt` | ❌ 返回空串 |
| akshare `crypto_js_spot` | ⚠️ 能调通，但数据冻结在 **2023-10-02**（静态快照） |

⚠️ `api.binance.com` 在本网络**连不上**，必须用 `data-api.binance.vision`
这个只读行情镜像（同样的 `/api/v3/*` 路径）。

## 口径

* 报价单位是 **USDT**（不是美元、不是人民币）。
* K 线是**币安 UTC 口径**：日线 00:00 UTC 切日（北京时间 08:00），周线周一
  00:00 UTC，月线 1 号 00:00 UTC。**没有休市**，末根永远是"正在进行的那根"。
* `pre_close` = `prevClosePrice` = 上一根 UTC 日线的收盘价
  ⇒ 自选清单里的「当日涨幅」= 当前 UTC 日的涨幅。

## 硬约束

* **只用标准库**（`urllib` + `json`），顶层不 import 任何项目模块，
  更不碰 `tdx_client` —— 冒烟测试可以直接 import 它。
* 拿不到就返回 `None` / `[]`，**绝不当 0**（上层靠 None 判断"不评估"）。
"""

import json
import logging
import math
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

logger = logging.getLogger("crypto_source")

__all__ = [
    "BASE_URL", "SUPPORTED", "NAMES", "QUOTE_TTL", "BARS_TTL", "MINUTE_TTL",
    "is_crypto", "name_of", "parse_ticker", "parse_klines",
    "quote", "klines", "klines_range", "daily_bars", "weekly_bars", "monthly_bars",
    "minute_bars",
]

BASE_URL = "https://data-api.binance.vision"
SUPPORTED = ("BTCUSDT",)
NAMES = {"BTCUSDT": "比特币"}

QUOTE_TTL = 10.0      # 现价缓存（自选页 15s 刷新一次）
BARS_TTL = 60.0       # 日/周/月线缓存
MINUTE_TTL = 30.0     # 分时缓存
TIMEOUT = 8.0
MAX_LIMIT = 1000      # 币安单次最多 1000 根
USER_AGENT = "Mozilla/5.0 (Stock_Dashboard crypto_source)"

_LOCK = threading.RLock()
_CACHE = {}


# ============================================================
# 判定 / 名称
# ============================================================

def _norm(code):
    return (code or "").strip().upper()


def is_crypto(code):
    """是不是本模块支持的加密货币代码（只认 `BTCUSDT`）。"""
    return _norm(code) in SUPPORTED


def name_of(code):
    """中文名；不支持的代码返回 ""。"""
    return NAMES.get(_norm(code), "")


# ============================================================
# 解析（纯函数）
# ============================================================

def _num(v):
    """转 float；转不了 / NaN / inf → None。"""
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def parse_ticker(d):
    """币安 `ticker/24hr` 响应 → `{"price", "pre_close", "change_pct", "high", "low"}`。

    缺 `lastPrice` / `prevClosePrice`（或非正数）→ **None**（绝不当 0）。
    """
    if not isinstance(d, dict):
        return None
    price = _num(d.get("lastPrice"))
    pre = _num(d.get("prevClosePrice"))
    if price is None or price <= 0 or pre is None or pre <= 0:
        return None
    return {
        "price": price,
        "pre_close": pre,
        "change_pct": _num(d.get("priceChangePercent")),
        "high": _num(d.get("highPrice")),
        "low": _num(d.get("lowPrice")),
    }


def parse_klines(rows, with_time=False):
    """币安 `klines` 响应（list of list）→ bars 列表（升序）。

    bar 形状与项目其它源一致：`{date, open, high, low, close, volume}`。
    `date` 是 **UTC**：`YYYY-MM-DD`；`with_time=True` 时带时分（分时用）。
    坏行跳过；整体不是 list → `[]`。
    """
    out = []
    if not isinstance(rows, (list, tuple)):
        return out
    for r in rows:
        if not isinstance(r, (list, tuple)) or len(r) < 6:
            continue
        try:
            ts = int(r[0])
        except (TypeError, ValueError):
            continue
        o, h, l, c = (_num(r[1]), _num(r[2]), _num(r[3]), _num(r[4]))
        if o is None or h is None or l is None or c is None:
            continue
        v = _num(r[5])
        dt = datetime.fromtimestamp(ts / 1000.0, timezone.utc)
        out.append({
            "date": dt.strftime("%Y-%m-%d %H:%M") if with_time
                    else dt.strftime("%Y-%m-%d"),
            "open": o, "high": h, "low": l, "close": c,
            "volume": v if v is not None else 0.0,
        })
    return out


# ============================================================
# HTTP
# ============================================================

def _get(path, params):
    url = BASE_URL + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _cached(key, ttl, loader):
    """带 TTL 的缓存；`loader` 抛异常时返回 `None`（调用方自己转成 None/[]）。"""
    now = time.time()
    with _LOCK:
        hit = _CACHE.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
    try:
        val = loader()
    except (urllib.error.URLError, OSError, ValueError, KeyError) as e:
        logger.warning("币安取数失败 %s: %s", key, type(e).__name__)
        return None
    if val is not None:
        with _LOCK:
            _CACHE[key] = (now, val)
    return val


# ============================================================
# 取数
# ============================================================

def quote(code):
    """实时现价。返回 `parse_ticker()` 的结果；不支持的代码 / 取不到 → None。"""
    c = _norm(code)
    if c not in SUPPORTED:
        return None

    def _load():
        return parse_ticker(_get("/api/v3/ticker/24hr", {"symbol": c}))

    return _cached(("quote", c), QUOTE_TTL, _load)


def klines(code, interval, limit=250, with_time=False):
    """K 线（升序）。`interval` 用币安写法：`1m` / `1d` / `1w` / `1M`。

    不支持的代码 / 取不到 → `[]`。`limit` 超过 1000 会被夹到 1000
    （币安单次上限；需要更长历史就分页取，本项目用不到）。
    """
    c = _norm(code)
    if c not in SUPPORTED:
        return []
    n = max(1, min(int(limit or 1), MAX_LIMIT))

    def _load():
        rows = _get("/api/v3/klines",
                    {"symbol": c, "interval": interval, "limit": n})
        bars = parse_klines(rows, with_time=with_time)
        return bars or None

    ttl = MINUTE_TTL if with_time else BARS_TTL
    return _cached(("klines", c, interval, n, bool(with_time)), ttl, _load) or []


def klines_range(code, interval, start_ms=None, end_ms=None, limit=1000,
                 with_time=False):
    """按时间窗取 K 线（币安原生 `startTime` / `endTime`，毫秒）。

    `klines()` 只能取「最近 N 根」；要拿"某个 UTC 日的一整天"（1440 根 1 分钟线）
    必须按时间窗取 —— 单次上限 1000 根，超出时由调用方用
    `start_ms = 上一页最后一根 + 60000` 翻第二页。
    """
    c = _norm(code)
    if c not in SUPPORTED:
        return []
    params = {"symbol": c, "interval": interval,
              "limit": max(1, min(int(limit or 1000), MAX_LIMIT))}
    if start_ms is not None:
        params["startTime"] = int(start_ms)
    if end_ms is not None:
        params["endTime"] = int(end_ms)

    def _load():
        rows = _get("/api/v3/klines", params)
        bars = parse_klines(rows, with_time=with_time)
        return bars or None

    ttl = MINUTE_TTL if with_time else BARS_TTL
    key = ("klines_range", c, interval, start_ms, end_ms, params["limit"],
           bool(with_time))
    return _cached(key, ttl, _load) or []


def daily_bars(code, count=250):
    """UTC 日线。"""
    return klines(code, "1d", count)


def weekly_bars(code, count=120):
    """UTC 周线（币安原生 `1w`，周一 00:00 UTC 切周）—— 不由日线聚合。"""
    return klines(code, "1w", count)


def monthly_bars(code, count=60):
    """UTC 月线（币安原生 `1M`）。"""
    return klines(code, "1M", count)


def minute_bars(code, limit=1000):
    """最近 N 根 1 分钟线（UTC，`date` 带时分）。币安单次最多 1000 根 ≈ 16.7 小时。"""
    return klines(code, "1m", limit, with_time=True)
