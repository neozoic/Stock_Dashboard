# -*- coding: utf-8 -*-
"""
自选动态 —— 各自选标的的当日（或前一有效交易日）分时涨跌幅
==========================================================

每只标的**一条线**：`(该分钟收盘 / 昨收 - 1) × 100`，画在与「主力资金 Top20
实时动态」同一套样式里（横轴 09:30–16:00，11:30 标「午间休市」）。

## 各市场取数

| 标的 | 分时来源 | 昨收（基准） |
|---|---|---|
| A 股 / ETF | 新浪轻量接口 `quotes.sina.cn ... getKLineData?scale=1`（最近 300 根 1 分钟线，~0.1s） | 新浪日线（`scale=240`）里该日之前那根的收盘 |
| 港股 | 腾讯 `minute/query?code=hk00700`（东财 `kline/get` 对港股**时通时断**，只作兜底） | 腾讯日线里该日之前那根的收盘 |
| 北交所 | 东方财富 `kline/get?klt=1`（前两家都不支持） | 响应里的 `preKPrice` |
| 加密货币 | 币安 1 分钟线（`crypto_source`，UTC 日，必要时翻第二页） | `crypto_source.quote()` 的 `preKPrice` 等价物 `pre_close`（上一 UTC 日收盘） |
| 场外基金 | **没有分时**（只有每日净值）→ 进 `skipped`，写明原因 | — |

⚠️ **不走路况重的 `stock_zh_a_minute`**（akshare 那个接口一次拉 60 天 ≈ 29 万行、
单只 4 秒，且缓存 1 小时）—— 盘中要的是"此刻"，所以用只取最近 300 根的轻量接口。

## 时间轴口径

横轴统一是**北京时间 09:30–11:30 / 13:00–16:10**：
A 股 09:30–15:00、港股 09:30–16:08（收盘竞价）正好落在这段里；加密货币 7×24，
**只画北京 09:30–16:00 这一段**（它的一整天按 UTC 00:00 切日 = 北京 08:00）。

## 硬约束

* 顶层只用标准库；`em_flow` / `crypto_source` **按需在函数里 import** ——
  冒烟测试可以直接 import 本模块，绝不碰 `tdx_client`。
* 单只取数失败**不拖垮整张图**：进 `skipped` 并写明原因。
"""

import json
import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

logger = logging.getLogger("watch_dyn")

__all__ = [
    "DynError", "SESSION", "TTL",
    "in_session", "utc_to_bj", "pct_series",
    "sina_minute", "tx_minute", "em_minute", "crypto_minute", "build", "build_cached",
]

BJ = timezone(timedelta(hours=8))
# 港股收盘竞价（16:00–16:08）也要画进去：15:59 那根**不是收盘价**，
# 收盘价是竞价撮合出来的（实测 15:59 与收盘能差 0.5 个百分点）。
SESSION = (("09:30", "11:30"), ("13:00", "16:10"))
TTL = 60.0            # 整张图的服务端缓存（秒）
MAX_WORKERS = 8
TIMEOUT = 8.0
USER_AGENT = "Mozilla/5.0 (Stock_Dashboard watch_dyn)"
_SINA_KLINE = "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"

_LOCK = threading.RLock()
_CACHE = {}


class DynError(Exception):
    """单只标的取数失败（上层把这一只放进 skipped）。"""


# ============================================================
# 纯函数
# ============================================================

def in_session(hhmm):
    """`"09:31"` → True；`"12:00"` / `"16:01"` → False。"""
    t = str(hhmm or "")
    return any(a <= t <= b for a, b in SESSION)


def utc_to_bj(dt_str):
    """`"2026-12-11 01:30"`（UTC）→ `"2026-12-11 09:30"`（北京时间）。"""
    dt = datetime.strptime(str(dt_str)[:16], "%Y-%m-%d %H:%M")
    return (dt.replace(tzinfo=timezone.utc).astimezone(BJ)
            .strftime("%Y-%m-%d %H:%M"))


def _f(v):
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and abs(f) != float("inf") else None


def pct_series(bars, prev_close, day=None):
    """一天的分钟线 → `[["09:31", 涨跌幅%], ...]`（相对昨收）。

    * `day` 缺省取 `bars` 里**最近的那一天**（休市日自然就是前一有效交易日）。
    * 昨收拿不到（None / ≤0）时以**第一根的收盘**为基准 —— 首点是 0，
      不会整条线算错，也不会抛异常。
    """
    rows = []
    for b in bars or []:
        if not isinstance(b, dict):
            continue
        d = str(b.get("date") or "")
        c = _f(b.get("close"))
        if len(d) < 16 or c is None:
            continue
        rows.append((d, c))
    if not rows:
        return []
    if day is None:
        day = max(d[:10] for d, _c in rows)
    rows = sorted((d, c) for d, c in rows if d[:10] == day)
    if not rows:
        return []
    base = _f(prev_close)
    if not base or base <= 0:
        base = rows[0][1]
    return [[d[11:16], round((c / base - 1) * 100, 2)] for d, c in rows]


# ============================================================
# 取数
# ============================================================

def _http_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        raw = r.read()
    if not raw:
        raise DynError("空响应")
    return json.loads(raw.decode("utf-8", "replace"))


def _sina_symbol(code):
    try:
        num, mkt = str(code).split(".")
    except ValueError:
        return None
    p = {"SH": "sh", "SZ": "sz"}.get(mkt.upper())
    return (p + num) if p else None


def _sina_kline(symbol, scale, datalen):
    url = _SINA_KLINE + "?" + urllib.parse.urlencode(
        {"symbol": symbol, "scale": scale, "ma": "no", "datalen": datalen})
    rows = _http_json(url)
    return rows if isinstance(rows, list) else []


def sina_minute(code):
    """A 股 / ETF：最近一个交易日的 1 分钟线 + 昨收。

    返回 `{"bars": [{"date": "YYYY-MM-DD HH:MM", "close": float}], "prev_close": float|None}`。
    """
    sym = _sina_symbol(code)
    if not sym:
        raise DynError("新浪不支持该市场（%s）" % code)
    try:
        rows = _sina_kline(sym, 1, 300)
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise DynError("新浪分时取数失败: %s" % type(e).__name__)
    bars = []
    for x in rows:
        if not isinstance(x, dict):
            continue
        d = str(x.get("day") or "")[:16]
        c = _f(x.get("close"))
        if len(d) >= 16 and c is not None:
            bars.append({"date": d, "close": c})
    if not bars:
        raise DynError("新浪分时为空")
    day = max(b["date"][:10] for b in bars)
    bars = [b for b in bars if b["date"][:10] == day]
    prev = None
    try:
        for x in _sina_kline(sym, 240, 5):
            d = str(x.get("day") or "")[:10]
            if d and d < day:
                prev = _f(x.get("close"))        # 升序 → 最后一条 < day 的就是昨收
    except (urllib.error.URLError, OSError, ValueError) as e:
        logger.debug("新浪日线取数失败 %s: %s", code, type(e).__name__)
    return {"bars": bars, "prev_close": prev}


def _tx_symbol(code):
    try:
        num, mkt = str(code).split(".")
    except ValueError:
        return None, False
    m = mkt.upper()
    if m == "HK":
        return "hk" + num, True
    p = {"SH": "sh", "SZ": "sz"}.get(m)
    return (p + num, False) if p else (None, False)


def _tx_prev_close(sym, is_hk, day):
    """腾讯日线里 `day` 之前那一根的收盘。

    A 股用不复权日线（与分时同口径）。港股**只提供前复权**（不带 `qfq` 直接
    返回 `bad params`）—— 平时与不复权一致，只有除权日当天会有差别。
    """
    url = ("https://web.ifzq.gtimg.cn/appstock/app/hkfqkline/get?param=%s,day,,,5,qfq"
           if is_hk else
           "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=%s,day,,,5,") % sym
    node = (_http_json(url).get("data") or {}).get(sym) or {}
    rows = node.get("day") or node.get("qfqday") or []
    prev = None
    for r in rows:
        try:
            d = str(r[0])[:10]
        except (IndexError, TypeError):
            continue
        if d and d < day:
            prev = _f(r[2])        # [日期, 开, 收, 高, 低, 量, ...]
    return prev


def tx_minute(code):
    """港股（首选）/ A 股（新浪失败时兜底）：腾讯 1 分钟线 + 昨收。

    ⚠️ 港股不用东财 `kline/get` 作首选 —— 实测 `push2his` 对港股分钟线
    **时通时断**（RemoteDisconnected），腾讯这个接口更稳。
    """
    sym, is_hk = _tx_symbol(code)
    if not sym:
        raise DynError("腾讯不支持该市场（%s）" % code)
    try:
        resp = _http_json("https://web.ifzq.gtimg.cn/appstock/app/minute/query?code=" + sym)
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise DynError("腾讯分时取数失败: %s" % type(e).__name__)
    node = (((resp.get("data") or {}).get(sym) or {}).get("data")) or {}
    raw_day = str(node.get("date") or "")
    if len(raw_day) != 8 or not raw_day.isdigit():
        raise DynError("腾讯分时为空")
    day = "%s-%s-%s" % (raw_day[:4], raw_day[4:6], raw_day[6:8])
    bars = []
    for row in node.get("data") or []:
        parts = str(row).split()
        if len(parts) < 2 or len(parts[0]) < 4:
            continue
        c = _f(parts[1])
        if c is None:
            continue
        bars.append({"date": "%s %s:%s" % (day, parts[0][:2], parts[0][2:4]),
                     "close": c})
    if not bars:
        raise DynError("腾讯分时为空")
    try:
        prev = _tx_prev_close(sym, is_hk, day)
    except (urllib.error.URLError, OSError, ValueError) as e:
        logger.debug("腾讯日线取数失败 %s: %s", code, type(e).__name__)
        prev = None
    return {"bars": bars, "prev_close": prev}


def em_minute(code):
    """港股 / 北交所（也作 A 股的兜底）：东方财富 1 分钟线 + `preKPrice` 昨收。"""
    try:
        import em_flow
    except Exception as e:
        raise DynError("em_flow 不可用: %s" % type(e).__name__)
    num, _, mkt = str(code).partition(".")
    m = mkt.upper()
    secid = ("116." if m == "HK" else ("1." if m == "SH" else "0.")) + num
    try:
        data = em_flow.em_kline(secid, klt=1, lmt=1000)
    except Exception as e:
        raise DynError("东财分时取数失败: %s" % (e or type(e).__name__))
    bars = []
    for k in (data.get("klines") or []):
        parts = str(k).split(",")
        if len(parts) < 3:
            continue
        d = parts[0][:16]
        c = _f(parts[2])          # f51 时间, f52 开, f53 收
        if len(d) >= 16 and c is not None:
            bars.append({"date": d, "close": c})
    if not bars:
        raise DynError("东财分时为空")
    day = max(b["date"][:10] for b in bars)
    bars = [b for b in bars if b["date"][:10] == day]
    return {"bars": bars, "prev_close": _f(data.get("preKPrice"))}


def crypto_minute(code):
    """加密货币：**当日（UTC）**的 1 分钟线（转成北京时间）+ 上一 UTC 日收盘。

    币安单次最多 1000 根，UTC 日有 1440 根 → 超过时翻第二页。
    """
    try:
        import crypto_source
    except Exception as e:
        raise DynError("crypto_source 不可用: %s" % type(e).__name__)
    if not crypto_source.is_crypto(code):
        raise DynError("不支持的加密货币: %s" % code)
    q = crypto_source.quote(code)
    prev = q.get("pre_close") if q else None
    day_start = (int(time.time() * 1000) // 86400000) * 86400000
    bars = crypto_source.klines_range(code, "1m", start_ms=day_start, limit=1000,
                                      with_time=True)
    if len(bars) >= 1000:
        last = datetime.strptime(bars[-1]["date"], "%Y-%m-%d %H:%M").replace(
            tzinfo=timezone.utc)
        more = crypto_source.klines_range(
            code, "1m", start_ms=int(last.timestamp() * 1000) + 60000, limit=1000,
            with_time=True)
        bars = bars + [b for b in more if b["date"] > bars[-1]["date"]]
    if not bars:
        raise DynError("币安分时为空")
    return {"bars": [{"date": b["date"], "close": b["close"]} for b in bars],
            "prev_close": prev}


def _fetch_a(code):
    """A 股 / ETF：新浪优先；失败退腾讯，再退东财（北交所前两家都不支持）。"""
    try:
        return sina_minute(code)
    except DynError as e:
        for fn in (tx_minute, em_minute):
            try:
                return fn(code)
            except Exception:
                continue
        raise e


def _fetch_hk(code):
    """港股：腾讯优先（东财对港股分钟线时通时断）。"""
    try:
        return tx_minute(code)
    except DynError as e:
        try:
            return em_minute(code)
        except Exception:
            raise e


def _kind_of(it):
    kind = (it.get("kind") or "").strip().lower()
    code = str(it.get("code") or "").strip().upper()
    if kind in ("stock", "etf", "hk", "fund", "crypto"):
        return kind
    if code.endswith(".HK"):
        return "hk"
    if code.endswith(".OT") or ("." not in code and len(code) == 6 and code.isdigit()):
        return "fund"
    try:
        import crypto_source
        if crypto_source.is_crypto(code):
            return "crypto"
    except Exception:
        pass
    return "stock"


# ============================================================
# 汇总
# ============================================================

def build(items, fetchers=None):
    """自选清单 → `{date, fetched_at, items: [...], skipped: [...]}`。

    `items[i] = {code, name, kind, date, prev_close, last_pct, points}`，
    `points = [[时间, 涨跌幅%], ...]`（只保留交易时段内的）。
    `fetchers` 可注入（测试用）：`{kind: fn(code) -> {bars, prev_close}}`。
    """
    if fetchers is None:
        fetchers = {"stock": _fetch_a, "etf": _fetch_a, "hk": _fetch_hk,
                    "crypto": crypto_minute}
    rows = [it for it in (items or []) if it.get("code")]
    out_items, skipped = [], []
    work = []
    for it in rows:
        kind = _kind_of(it)
        if kind == "fund":
            skipped.append({"code": it.get("code"), "name": it.get("name") or "",
                            "reason": "场外基金只有每日净值，没有分时数据"})
            continue
        fn = fetchers.get(kind) or fetchers.get("stock")
        if fn is None:
            skipped.append({"code": it.get("code"), "name": it.get("name") or "",
                            "reason": "没有该类型的取数器（%s）" % kind})
            continue
        work.append((it, kind, fn))

    def _one(job):
        it, kind, fn = job
        try:
            r = fn(it.get("code"))
            bars = list(r.get("bars") or [])
            prev = r.get("prev_close")
            if kind == "crypto":
                # 币安按 UTC 日切日：日期键用 **UTC 日期**，时间换成北京时间
                # （北京 09:30–16:00 整段都落在同一个 UTC 日里）。
                day = max((str(b.get("date") or "")[:10] for b in bars), default=None)
                bars = [{"date": (str(b["date"])[:10] + " " +
                                  utc_to_bj(b["date"])[11:16]),
                         "close": b.get("close")}
                        for b in bars if str(b.get("date") or "")[:10] == day]
            else:
                day = None
            pts = [p for p in pct_series(bars, prev, day=day) if in_session(p[0])]
            if not pts:
                return ("skip", it, "没有落在交易时段内的分时数据")
            if day is None:
                day = max((str(b.get("date") or "")[:10] for b in bars), default=None)
            return ("ok", it, {"code": it.get("code"), "name": it.get("name") or "",
                               "kind": kind, "date": day,
                               "prev_close": _f(prev),
                               "last_pct": pts[-1][1], "points": pts})
        except Exception as e:      # 单只失败不拖垮整张图
            logger.warning("自选动态取数失败 %s: %s", it.get("code"),
                           type(e).__name__)
            return ("skip", it, "取数失败：%s" % type(e).__name__)

    if work:
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
            for status, it, payload in ex.map(_one, work):
                if status == "ok":
                    out_items.append(payload)
                else:
                    skipped.append({"code": it.get("code"),
                                    "name": it.get("name") or "", "reason": payload})
    dates = [x["date"] for x in out_items if x.get("date")]
    date = max(dates, key=lambda d: (dates.count(d), d)) if dates else None
    return {"date": date, "fetched_at": int(time.time()),
            "items": out_items, "skipped": skipped}


def build_cached(items):
    """带 TTL 的 `build`（HTTP 接口用）。清单变了（加/删自选）缓存自然失效。"""
    key = tuple(sorted(str(it.get("code") or "") for it in (items or [])))
    now = time.time()
    with _LOCK:
        hit = _CACHE.get(key)
        if hit and now - hit[0] < TTL:
            return hit[1]
    val = build(items)
    with _LOCK:
        _CACHE[key] = (time.time(), val)
    return val
