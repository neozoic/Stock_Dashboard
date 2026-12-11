"""
自选监控的搜索与行情
====================

- `search(q)`：股票 + ETF + 场外基金 + 港股 的代码/名称模糊匹配
- `quotes(codes)`：批量现价

**为什么单独一个模块**：这两个都要打网络/TQ，且各有缓存策略，
跟 `watchlist_store.py` 的纯逻辑分开放 —— 后者可以被冒烟测试直接 import
（硬约束：绝不能 import stock_dashboard / tdx_client）。

## 数据源一览

| 类别 | 来源 | 规模 | 耗时 | 缓存 |
|---|---|---|---|---|
| A 股 | `tdx_client.get_a_share_list()` | 5585 | 复用 tdx_client 的 1h 缓存 | — |
| 场内 ETF | `ak.fund_etf_category_sina('ETF基金')` | 1746 | 5.9s | 6h 内存 |
| **场外基金** | `ak.fund_name_em()` | 30725→7921 | **12.4s** | **24h 磁盘 + 后台预热** |
| 港股 | `ak.stock_hk_spot()` | 2807 | **49s** | **24h 磁盘 + 后台预热** |
| 加密货币 | `crypto_source`（币安镜像） | 1（BTCUSDT） | 0.5s | 10s 现价 / 60s K 线 |

⚠️ 东财 `fund_etf_spot_em()` 在本机**连不上**（ConnectionError），别用。
⚠️ 加密货币**绝不能落到 A 股兜底链路** —— 那会 `import tdx_client`、
   init+close 一个通达信 TQ 槽位。`quotes()` / `daily_bars()` / `weekly_bars()`
   都要先按 `_is_crypto()` 分流。
"""

import json
import logging
import os
import re
import threading
import time

# 只用标准库、不碰通达信（import 无副作用）
import crypto_source

logger = logging.getLogger("watchlist_search")

# A 股列表：直接用 tdx_client 的 1h 缓存（不额外打 TQ）
_A_SHARE_TTL = 3600.0
_ETF_TTL = 6 * 3600.0          # 新浪 ETF 列表要 5.9 秒，缓存 6 小时

# 港股列表：akshare `stock_hk_spot()` 要 **49 秒**（2807 只）——
# 所以走**磁盘缓存 + 后台预热**：看板启动时后台线程去拉，
# 用户搜港股时缓存已经好了；重启也不用重拉。
_HK_TTL = 24 * 3600.0
_HK_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "logs", "hk_list.json")

# 场外基金列表：`ak.fund_name_em()` 要 **12.4 秒**（30725 只全基金）——
# 同样走**磁盘缓存 + 后台预热**。只留「指数型-股票」+「股票型」
# （6582 + 1339 = 7921 只）：这两类最像"股票基金"（ETF 联接就在指数型-股票里），
# 债基/货基/FOF 跟看盘无关，排除掉能把列表砍到 1/4。
_FUND_TTL = 24 * 3600.0
_FUND_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "logs", "fund_list.json")
_FUND_KEEP_TYPES = ("指数型-股票", "股票型")

_LOCK = threading.Lock()
_ETF_CACHE = {"items": None, "ts": 0.0}
_HK_CACHE = {"items": None, "ts": 0.0, "loading": False}
_FUND_CACHE = {"items": None, "ts": 0.0, "loading": False}
# 港股现价的**兜底缓存** —— 新浪接口间歇性失败时用上次的值，
# 免得用户的港股涨幅突然变 "--"（比慢更糟）。5 分钟过期。
_HK_QUOTE_CACHE = {"items": {}, "ts": 0.0, "last_key": ""}
# A 股现价的兜底缓存（结构同港股那套）—— 新浪 A 股接口偶尔超时
_A_QUOTE_CACHE = {"items": {}, "ts": 0.0, "last_key": ""}
# 日线/周线缓存（akshare 日线要 1~3 秒，提醒引擎每 5 分钟一轮）
_BARS_CACHE = {}
_BARS_TTL = 300.0


def _normalize_query(q):
    """把 sh600519 / 600519.SH / 600519 统一成 600519.SH 这种形式用于匹配。

    用户输入有三种常见形态，都得能搜到。
    """
    s = (q or "").strip()
    if not s:
        return ""
    # sh600519 / sz159915（2 位市场 + 6 位代码）
    m = re.match(r"^(sh|sz|bj)\s*(\d{6})$", s, re.I)
    if m:
        return "%s.%s" % (m.group(2), m.group(1).upper())
    # 600519.sh（代码 + 市场）
    m = re.match(r"^(\d{6})\s*\.\s*(sh|sz|bj)$", s, re.I)
    if m:
        return "%s.%s" % (m.group(1), m.group(2).upper())
    # 005561.OT（场外基金，通达信格式）
    m = re.match(r"^(\d{6})\s*\.\s*ot$", s, re.I)
    if m:
        return "%s.OT" % m.group(1)
    return s


# ============================================================
# 名称模糊匹配（bigram 覆盖率）
# ============================================================
# 为什么需要：用户的口语简称和基金正式简称**经常不连续**。
#   用户搜「创金红利低波」→ 实际名称「创金合信中证红利低波动指数A」
#   中间插了「合信中证」，所以**子串匹配必然搜不到**。
#
# 做法：把查询串切成 2 字一组（bigram），看名称里包含多少个。
#   「创金红利低波」→ [创金, 金红, 红利, 利低, 低波]
#   「创金合信中证红利低波动指数A」含 创金✓ 红利✓ 低波✓ → 3/5 = 0.6 ≥ 阈值 ✓
#
# ⚠️ 只在**子串匹配没命中任何东西**时才启用（第二轮）——
#    否则「600519」这种精确查询也要扫 18000 条，拖慢搜索。

_BIGRAM_MIN_COVER = 0.5     # 覆盖率阈值
_BIGRAM_MIN_HITS = 2        # 至少命中几个 bigram（防止单字查询误匹配一片）


def _bigrams(s):
    """2 字一组。长度 < 2 返回空"""
    s = (s or "").strip()
    return [s[i:i + 2] for i in range(len(s) - 1)]


def _bigram_cover(q, name):
    """名称对查询串的 bigram 覆盖率。返回 (覆盖率, 命中数)"""
    gs = _bigrams(q)
    if not gs:
        return 0.0, 0
    hits = sum(1 for g in gs if g in name)
    return hits / float(len(gs)), hits


def _a_share_list():
    """A 股代码+名称（复用 tdx_client 的 1h 缓存，不新打 TQ）"""
    try:
        import tdx_client
        return tdx_client.get_a_share_list() or []
    except Exception as e:
        logger.warning("取 A 股列表失败: %s", type(e).__name__)
        return []


def _etf_list():
    """ETF 代码+名称，6h 缓存。

    来源：akshare `fund_etf_category_sina(symbol='ETF基金')` —— 实测 1746 条、5.9 秒。
    ⚠️ 东财 `fund_etf_spot_em()` 在本机连不上（ConnectionError），别用。
    ⚠️ 失败时**保留旧缓存**（宁可搜到旧列表，也别让搜索整个不可用）。
    """
    with _LOCK:
        now = time.time()
        if _ETF_CACHE["items"] is not None and now - _ETF_CACHE["ts"] < _ETF_TTL:
            return _ETF_CACHE["items"]
        try:
            import akshare as ak
            df = ak.fund_etf_category_sina(symbol="ETF基金")
            items = []
            for _, row in df.iterrows():
                raw = str(row["代码"]).strip().lower()
                # sz159998 -> 159998.SZ（实测全部是 sh/sz + 6 位数字）
                if len(raw) == 8 and raw[:2] in ("sh", "sz", "bj") and raw[2:].isdigit():
                    items.append({"code": "%s.%s" % (raw[2:], raw[:2].upper()),
                                  "name": str(row["名称"]).strip(),
                                  "kind": "etf"})
            if items:
                _ETF_CACHE["items"] = items
                _ETF_CACHE["ts"] = now
                return items
        except Exception as e:
            logger.warning("取 ETF 列表失败: %s", type(e).__name__)
        # 失败：有旧缓存就用旧的
        return _ETF_CACHE["items"] or []


def _hk_load_disk():
    """读磁盘缓存。返回 (items, ts) 或 (None, 0)"""
    try:
        with open(_HK_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        items = d.get("items")
        if isinstance(items, list) and items:
            return items, float(d.get("ts") or 0)
    except (OSError, ValueError):
        pass
    return None, 0.0


def _hk_save_disk(items, ts):
    """原子写磁盘缓存"""
    try:
        os.makedirs(os.path.dirname(_HK_FILE), exist_ok=True)
        tmp = _HK_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"ts": ts, "count": len(items), "items": items},
                      f, ensure_ascii=False)
        os.replace(tmp, _HK_FILE)
    except OSError as e:
        logger.warning("写港股列表缓存失败: %s", type(e).__name__)


def _hk_fetch():
    """真去拉一次（49 秒）。返回 items 或 None"""
    try:
        import akshare as ak
        df = ak.stock_hk_spot()
        items = []
        for _, row in df.iterrows():
            code = str(row["代码"]).strip()
            if not (len(code) == 5 and code.isdigit()):
                continue
            items.append({"code": "%s.HK" % code,
                          "name": str(row["中文名称"]).strip(),
                          "kind": "hk"})
        return items or None
    except Exception as e:
        logger.warning("拉港股列表失败: %s", type(e).__name__)
        return None


# ============================================================
# 场外基金（2026-12-07 新增）
# ============================================================
# 为什么需要：用户要搜「创金红利低波 A/C」（005561 / 005562）搜不到。
# 根因：现有 ETF 源 `fund_etf_category_sina('ETF基金')` 是**场内** ETF 列表
# （1746 只），场外基金根本不在里面 —— 而 `fund_name_em()`（全基金 30725 只）
# 里有，只是之前没接。
#
# 代码格式：场外基金是 **6 位纯数字无后缀**（通达信里就是这样）。
# A 股/ETF 必须带 .SH/.SZ/.BJ 才唯一 —— 所以纯 6 位没有歧义。

def _fund_load_disk():
    """读磁盘缓存。返回 (items, ts) 或 (None, 0)"""
    try:
        with open(_FUND_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        items = d.get("items")
        if isinstance(items, list) and items:
            return items, float(d.get("ts") or 0)
    except (OSError, ValueError):
        pass
    return None, 0.0


def _fund_save_disk(items, ts):
    """原子写磁盘缓存"""
    try:
        os.makedirs(os.path.dirname(_FUND_FILE), exist_ok=True)
        tmp = _FUND_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"ts": ts, "count": len(items), "items": items},
                      f, ensure_ascii=False)
        os.replace(tmp, _FUND_FILE)
    except OSError as e:
        logger.warning("写场外基金列表缓存失败: %s", type(e).__name__)


def _fund_fetch():
    """真去拉一次（12.4 秒）。返回 items 或 None

    代码存成 **`005561.OT`** —— 通达信的场外基金代码格式（market 33 开放式基金）。
    实测 `tq.get_stock_list(market='开放式基金')` 返回的就是 `005561.OT`，
    且 `get_market_data(['005561.OT'])` 能被 TQ 认（裸 `005561` 直接不认）。
    将来本地下载了通达信的基金数据，就能直接喂 TQ。
    """
    try:
        import akshare as ak
        df = ak.fund_name_em()
        items = []
        for _, row in df.iterrows():
            code = str(row["基金代码"]).strip()
            if not (len(code) == 6 and code.isdigit()):
                continue
            ftype = str(row["基金类型"]).strip()
            if not any(t in ftype for t in _FUND_KEEP_TYPES):
                continue
            items.append({"code": code + ".OT",
                          "name": str(row["基金简称"]).strip(),
                          "kind": "fund"})
        return items or None
    except Exception as e:
        logger.warning("拉场外基金列表失败: %s", type(e).__name__)
        return None


def fund_list():
    """场外基金列表。返回 (items, ready)。

    `ready=False` 表示后台还在预热 —— 前端要提示"基金列表加载中"
    而不是"没有匹配结果"（否则用户会以为基金不支持）。
    """
    with _LOCK:
        now = time.time()
        if _FUND_CACHE["items"] is not None and now - _FUND_CACHE["ts"] < _FUND_TTL:
            return _FUND_CACHE["items"], True
    items, ts = _fund_load_disk()
    if items and now - ts < _FUND_TTL:
        with _LOCK:
            _FUND_CACHE["items"] = items
            _FUND_CACHE["ts"] = ts
        return items, True
    # 磁盘缓存过期 → 后台重拉，本轮先用旧缓存（宁可搜到旧的）
    warm_fund_list_async()
    return items or [], False


def warm_fund_list_async():
    """后台预热场外基金列表。返回 True=已起线程。"""
    with _LOCK:
        if _FUND_CACHE["loading"]:
            return False
        _FUND_CACHE["loading"] = True

    def _worker():
        t0 = time.time()
        items = _fund_fetch()
        with _LOCK:
            _FUND_CACHE["loading"] = False
            if items:
                _FUND_CACHE["items"] = items
                _FUND_CACHE["ts"] = time.time()
        if items:
            _fund_save_disk(items, time.time())
            logger.info("场外基金列表已就绪: %d 只（%.1fs）",
                        len(items), time.time() - t0)

    t = threading.Thread(target=_worker, name="fund-list-warm", daemon=True)
    t.start()
    return True


def hk_list():
    """港股代码+名称。返回 (items, ready)。

    ready=False 表示**还没就绪**（首次拉取进行中 / 失败）——
    调用方应提示"港股列表加载中"，而不是显示"无结果"。

    缓存三层：内存 → 磁盘（24h）→ 网络（49s，后台预热）
    """
    with _LOCK:
        now = time.time()
        # ① 内存
        if _HK_CACHE["items"] is not None and now - _HK_CACHE["ts"] < _HK_TTL:
            return _HK_CACHE["items"], True
        # ② 磁盘
        items, ts = _hk_load_disk()
        if items and now - ts < _HK_TTL:
            _HK_CACHE["items"], _HK_CACHE["ts"] = items, ts
            return items, True
        # ③ 要去网络拉 —— 但那要 49 秒，不能阻塞搜索请求
        if not _HK_CACHE["loading"]:
            _HK_CACHE["loading"] = True
            threading.Thread(target=_hk_warm_worker, daemon=True,
                             name="hk-list-warm").start()
        # 有过期的磁盘缓存就先返回它（宁可旧一点，也别让搜索整个不可用）
        return (items, False) if items else ([], False)


def _hk_warm_worker():
    """后台线程：拉港股列表并写内存 + 磁盘缓存"""
    try:
        items = _hk_fetch()
        if items:
            ts = time.time()
            with _LOCK:
                _HK_CACHE["items"], _HK_CACHE["ts"] = items, ts
            _hk_save_disk(items, ts)
            logger.info("港股列表就绪: %d 只", len(items))
    finally:
        with _LOCK:
            _HK_CACHE["loading"] = False


def warm_hk_list_async():
    """看板启动时调一次：后台预热港股列表（不阻塞）"""
    with _LOCK:
        now = time.time()
        if _HK_CACHE["items"] is not None and now - _HK_CACHE["ts"] < _HK_TTL:
            return False
        items, ts = _hk_load_disk()
        if items and now - ts < _HK_TTL:
            _HK_CACHE["items"], _HK_CACHE["ts"] = items, ts
            return False
        if _HK_CACHE["loading"]:
            return False
        _HK_CACHE["loading"] = True
    threading.Thread(target=_hk_warm_worker, daemon=True,
                     name="hk-list-warm").start()
    return True


def _crypto_items():
    """加密货币固定条目（目前只有 BTCUSDT）。纯本地，不碰任何外部源。"""
    return [{"code": c, "name": crypto_source.name_of(c), "kind": "crypto"}
            for c in crypto_source.SUPPORTED]


def search(q, limit=20):
    """模糊搜索。返回 ([{code, name, kind}], hk_ready, fund_ready)。

    ⚠️ 不要用 stock_dashboard._stock_name —— 它首次调用线性扫 5000+ 条且永不过期。
    """
    raw = (q or "").strip()
    if not raw:
        return [], True, True
    limit = max(1, min(int(limit or 20), 50))

    q_up = raw.upper()
    q_norm = _normalize_query(raw).upper()

    hits_code, hits_name = [], []
    hits_fuzzy = []               # bigram 模糊命中（第二轮才启用）

    # ⚠️ **加密货币命中就直接返回** —— 再往下走会调 `_a_share_list()` →
    #    `import tdx_client` → init+close 一个 TQ 槽位（槽位烧光就起不来）。
    #    只在查询确实指向加密货币时才短路：
    #      · 代码子串 ≥3 位（BTC / USDT / BTCUSDT）
    #      · 名称 ≥2 字（比特币 / 比特）
    #    单字「币」不短路 —— A 股名称里也有「币」，不能把股票结果吞掉。
    _c_hits = _crypto_items()
    _c_hits = [it for it in _c_hits
               if (len(q_up) >= 3 and q_up in it["code"])
               or (len(raw) >= 2 and raw in it["name"])]
    if _c_hits:
        return _c_hits[:limit], True, True

    # 加密货币：固定条目（只有 BTCUSDT），排在最前 —— 搜 "BTC" 时它必须是第一个
    pool = _crypto_items()
    pool += [{"code": it.get("Code"), "name": it.get("Name") or "", "kind": "stock"}
             for it in _a_share_list() if it.get("Code")]
    pool += _etf_list()
    fund_items, fund_ready = fund_list()
    pool += fund_items
    hk_items, hk_ready = hk_list()
    pool += hk_items

    for it in pool:
        code = (it["code"] or "").upper()
        name = it["name"] or ""
        if not code:
            continue
        bare = code.split(".")[0]            # 600519 / 00700 / 005561（不带市场后缀）
        if q_norm and code == q_norm:
            hits_code.insert(0, it)          # 完全匹配（600519.SH）排最前
        elif bare == q_up:
            # 精确命中代码本体 —— 用户输 00700 就是要 00700.HK，
            # 不能让它被一堆含 "00700" 的 A 股（000700/300700/600700…）埋在后面
            hits_code.insert(0, it)
        elif q_up in code:
            hits_code.append(it)
        elif raw in name:
            hits_name.append(it)

    # 第二轮：子串啥都没命中时，才启用 bigram 模糊匹配
    # （口语简称 vs 正式简称不连续，如「创金红利低波」→「创金合信中证红利低波动指数A」）
    if not hits_code and not hits_name and len(raw) >= 3:
        scored = []
        for it in pool:
            name = it["name"] or ""
            if not name:
                continue
            cover, hits = _bigram_cover(raw, name)
            if hits >= _BIGRAM_MIN_HITS and cover >= _BIGRAM_MIN_COVER:
                scored.append((cover, it))
        scored.sort(key=lambda x: -x[0])
        hits_fuzzy = [it for _, it in scored]

    out, seen = [], set()
    for it in hits_code + hits_name + hits_fuzzy:
        if it["code"] in seen:
            continue
        seen.add(it["code"])
        out.append(it)
        if len(out) >= limit:
            break
    return out, hk_ready, fund_ready


def _sina_symbol(code):
    """600519.SH -> sh600519；BJ（北交所）新浪支持有限 → 返回 None。

    ⚠️ 这是 `stock_dashboard._sina_symbol` 的**副本** —— 不能 import
    stock_dashboard（冒烟硬约束：会烧 TQ 槽位）。两处要保持一致。
    """
    try:
        num, mkt = code.split(".")
    except (AttributeError, ValueError):
        return None
    p = {"SH": "sh", "SZ": "sz", "BJ": "bj"}.get(mkt.upper())
    return (p + num) if p else None


def _tx_symbol(code):
    """600519.SH -> sh600519；00700.HK -> hk00700（腾讯的港股格式实测就是 hk 前缀）。"""
    try:
        num, mkt = code.split(".")
    except (AttributeError, ValueError):
        return None
    p = {"SH": "sh", "SZ": "sz", "BJ": "bj", "HK": "hk"}.get(mkt.upper())
    return (p + num) if p else None


def _ak_daily(symbol, count, kind):
    """akshare 日线。kind: 'stock' | 'etf' | 'hk'。返回 bars 列表。

    ⚠️ **不复权** —— TDX 的 `get_minute_bars` 没传 dividend_type（默认 "none"），
    口径必须一致，否则除权日之前的价格整体错位。
    """
    try:
        import akshare as ak
    except Exception:
        return []
    try:
        if kind == "etf":
            df = ak.fund_etf_hist_sina(symbol=symbol)
        elif kind == "hk":
            df = ak.stock_hk_daily(symbol=symbol, adjust="qfq")
        else:
            df = ak.stock_zh_a_daily(symbol=symbol, adjust="")
        if df is None or not len(df):
            return []
        df = df.tail(int(count))
        out = []
        for _, row in df.iterrows():
            out.append({
                "date": str(row.get("date"))[:10],
                "open": _num_or_none(row.get("open")),
                "high": _num_or_none(row.get("high")),
                "low": _num_or_none(row.get("low")),
                "close": _num_or_none(row.get("close")),
                "volume": _num_or_none(row.get("volume")),
            })
        return out
    except Exception as e:
        logger.warning("akshare 日线失败(%s/%s): %s", kind, symbol, type(e).__name__)
        return []


def daily_bars(code, count=120):
    """日线（升序）。A股/ETF/港股/场外基金都支持。返回 bars 列表。

    ⚠️ **场外基金**走 `fund_open_fund_info_em`（单位净值）→ 与其它源的字段
    形状一致（**open=high=low=close=净值**，volume=0，见 `_ak_fund_nav_bars`）。
    """
    c = (code or "").strip().upper()
    cache_key = ("daily", c, int(count))
    now = time.time()
    with _LOCK:
        hit = _BARS_CACHE.get(cache_key)
        if hit and now - hit["ts"] < _BARS_TTL:
            return hit["bars"]
    if _is_crypto(c):
        # 加密货币：币安 UTC 日线（7×24，末根永远是今天）
        bars = crypto_source.daily_bars(c, count)
    elif _is_fund(c):
        bars = _ak_fund_nav_bars(c, count)
    else:
        if c.endswith(".HK"):
            # ⚠️ 港股 akshare 要**裸 5 位代码**（00700），不是 "hk00700"
            sym = c.split(".")[0].strip()
            bars = _ak_daily(sym, count, "hk") if sym.isdigit() else []
        else:
            sym = _sina_symbol(c)
            kind = "etf" if _is_etf_code(c) else "stock"
            bars = _ak_daily(sym, count, kind) if sym else []
    if bars:
        with _LOCK:
            _BARS_CACHE[cache_key] = {"ts": now, "bars": bars}
    return bars


def fund_nav(code):
    """场外基金的最新净值。返回 `{"price": 净值, "nav_date": "YYYY-MM-DD"}` 或 None。

    ⚠️ **净值日期是判断"能不能评估"的关键**：
      场外基金的当日净值要**当晚**（通常 20:00 后）才公布，
      盘中拿到的最新净值还是**上一交易日**的。
      ⇒ 用它算浮盈浮亏/涨幅等于拿昨天的价格跟成本比 → 误报。
      调用方要拿 `nav_date` 和今天比。

    缓存 5 分钟（`_BARS_TTL`）。
    """
    c = (code or "").strip().upper()
    if not _is_fund(c):
        return None
    cache_key = ("nav", c)
    now = time.time()
    with _LOCK:
        hit = _BARS_CACHE.get(cache_key)
        if hit and now - hit["ts"] < _BARS_TTL:
            return hit["bars"]
    try:
        import akshare as ak
        df = ak.fund_open_fund_info_em(symbol=_fund_bare(c),
                                       indicator="单位净值走势")
    except Exception as e:
        logger.warning("取场外基金 %s 净值失败: %s", c, type(e).__name__)
        return None
    if df is None or not len(df):
        return None
    last = df.iloc[-1]
    nav = _num_or_none(last.get("单位净值"))
    if not nav:
        return None
    rec = {"price": nav,
           "nav_date": str(last.get("净值日期"))[:10]}
    with _LOCK:
        _BARS_CACHE[cache_key] = {"ts": now, "bars": rec}
    return rec


def _ak_fund_nav_bars(code, count):
    """场外基金的净值序列 → bars（形状与日线一致）。

    ⚠️ **O = H = L = C = 净值**（2026-12-09 对齐通达信；原来是「带昨收」的口径）。
    场外基金**没有开盘价/最高价/最低价** —— 每个交易日只有一个净值，
    通达信画的日K 就是一条横线（O=H=L=C）。

    ❌ 原来的写法把「昨收」塞进 open（open=昨收, high/low=max/min(open,close)）——
       看着像根有实体的 K 线，但**周K 会因此算错**：周K 的 high/low 由该周
       各日 high/low 取极值，于是**上一周最后一个净值也被圈进本周的 HHV/LLV**，
       RSV 失真 → KDJ 偏。

    ✅ 实测（2026-12-09，005561 创金红利低波A，通达信 V7.72 周K 面板读数）：
       通达信    K=68.896  D=76.439  J=53.811
       本构造     K=68.8962 D=76.4387 J=53.8112  ← 逐位一致
       旧构造     K=68.97   D=76.68   J=53.56   ← 偏了
    """
    bare = _fund_bare(code)
    try:
        import akshare as ak
        df = ak.fund_open_fund_info_em(symbol=bare, indicator="单位净值走势")
    except Exception:
        return []
    if df is None or not len(df):
        return []
    out = []
    for _, row in df.tail(int(count)).iterrows():
        nav = _num_or_none(row.get("单位净值"))
        if not nav:
            continue
        out.append({"date": str(row.get("净值日期"))[:10],
                    "open": nav, "high": nav, "low": nav,
                    "close": nav, "volume": 0.0})
    return out


def weekly_bars(code, count=120):
    """周线（由日线聚合）。返回 bars 列表。

    ⚠️ 加密货币走**币安原生 `1w`**（周一 00:00 UTC 切周），不由日线聚合 ——
    币安日线单次最多 1000 根（约 2.7 年），聚不出 120 周。
    """
    c = (code or "").strip().upper()
    if _is_crypto(c):
        return crypto_source.weekly_bars(c, count)
    days = daily_bars(code, max(count * 6, 200))
    if not days:
        return []
    from remind_calc import aggregate_by_period
    return aggregate_by_period(days, "week")[-int(count):]


def _is_etf_code(code):
    """场内 ETF（代码前缀 51/52/56/58/15/16/18）"""
    c = (code or "").strip().upper()
    if "." not in c:
        return False
    return c.split(".")[0].startswith(("51", "52", "56", "58", "15", "16", "18"))


def _tx_quotes(codes):
    """腾讯行情（`qt.gtimg.cn/q=sh600519,hk00700,...`）—— **一次请求拿全部**。

    字段位置（2026-12-09 实测，A股 88 个 / 港股 78 个，位置**完全一致**）：
      [1] 名称  [2] 代码  [3] 现价  [4] 昨收  [5] 今开
      [31] 涨跌额  [32] 涨跌幅%  [33] 最高  [34] 最低

    ⚠️ **为什么加这个源**（2026-12-09）：
      新浪是**间歇性**挂的 —— 实测 2026-12-08 13:56~16:01 有 **343 次**
      `getaddrinfo failed`（DNS 解析挂），期间所有 A 股涨幅都退回了
      通达信快照（而快照停在 12-07 → 显示两天前的涨幅）。
      多一个源 = 一个挂了另一个顶上。
    ⚠️ 腾讯对**场外基金**不支持（只有场内 ETF 和股票）。
    """
    out = {}
    syms = []
    code_by_sym = {}
    for c in codes:
        sym = _tx_symbol(c)
        if not sym:
            continue
        syms.append(sym)
        code_by_sym[sym] = c
    if not syms:
        return out
    try:
        import urllib.request
        url = "https://qt.gtimg.cn/q=" + ",".join(syms)
        req = urllib.request.Request(url, headers={"Referer": "https://gu.qq.com/"})
        raw = urllib.request.urlopen(req, timeout=6).read().decode("gbk", "replace")
    except Exception as e:
        logger.warning("腾讯行情失败: %s: %s", type(e).__name__, str(e)[:100])
        return out
    for line in raw.strip().split("\n"):
        if '="' not in line:
            continue
        key = line.split("=")[0].replace("v_", "").strip()
        code = code_by_sym.get(key)
        if not code:
            continue
        f = line.split('="', 1)[1].rstrip('";').split("~")
        if len(f) < 5:
            continue
        try:
            now_p = float(f[3])
            pre = float(f[4])
        except (TypeError, ValueError):
            continue
        if now_p <= 0:
            # 开盘前腾讯的现价也是 0 → 用昨收当现价（涨幅 0，正确）
            if pre > 0:
                now_p = pre
            else:
                continue
        rec = {"price": now_p, "pre_close": pre if pre > 0 else None}
        # ⚠️ 额外带出**日内**字段（2026-12-09 加）：盘中拼"当天这根 K 线"要用
        #    open=今开 high=最高 low=最低 close=现价。
        #    TDX 的日线是盘后才下的 —— 盘中图上永远看不到今天这根，
        #    指数接口早就用快照拼过（_fetch_index_spot_today），个股这边补上。
        _o = _num_or_none(f[5] if len(f) > 5 else None)
        _h = _num_or_none(f[33] if len(f) > 33 else None)
        _l = _num_or_none(f[34] if len(f) > 34 else None)
        _v = _num_or_none(f[6] if len(f) > 6 else None)
        if _o or _h or _l:
            rec["open"] = _o
            rec["high"] = _h
            rec["low"] = _l
            rec["volume"] = _v
        out[code] = rec
    return out


def _num_or_none(v):
    """转 float；None / 非数字 / NaN 一律 None（与 remind_calc.num_or_none 同语义）"""
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return f


def _sina_a_quotes(codes):
    """A 股/ETF 现价走新浪（`hq.sinajs.cn/list=sh600519,sz000001,...`）。

    字段（实测 34 个，前 8 个有用）：
      [0] 名称  [1] 今开  [2] 昨收  [3] 现价  [4] 最高  [5] 最低
      [6] 竞买  [7] 竞卖  [8] 成交量(股)  [9] 成交额(元)

    ⚠️ **为什么不用 TDX 快照当主源**（2026-12-08 实测）：
      通达信客户端从 12-07 12:32 一直跑着，它的本地日线**和快照**
      都停在 12-07 —— 当天（12-08）收盘后 TDX 给的仍是昨天收盘价。
      实测同一时刻：新浪 兆易创新 现价 225.68（= 当日收盘），
                    TDX 快照 现价 218.50（= 12-07 收盘）。
      TDX 客户端的日线/快照下载不刷新时，只有外部源能给对数。
      ⇒ 新浪为主源，TDX 只兜底**新浪覆盖不到的**（BJ 北交所新浪返回 0）。

    ⚠️ 必须带 Referer，否则新浪拒。
    ⚠️ 失败时用上次的值兜底（同港股那套 `_HK_QUOTE_CACHE`）。
    """
    out = {}
    syms = []
    code_by_sym = {}
    for c in codes:
        sym = _sina_symbol(c)
        if not sym:
            continue                      # BJ（新浪不支持）
        syms.append(sym)
        code_by_sym[sym] = c
    if not syms:
        return out
    now = time.time()
    key = ",".join(sorted(syms))
    with _LOCK:
        if _A_QUOTE_CACHE["last_key"] == key and \
                now - _A_QUOTE_CACHE["ts"] < 5.0 and _A_QUOTE_CACHE["items"]:
            return {c: dict(v) for c, v in _A_QUOTE_CACHE["items"].items()
                    if c in codes}
    try:
        import urllib.request
        url = "https://hq.sinajs.cn/list=" + ",".join(syms)
        req = urllib.request.Request(url,
                                     headers={"Referer": "https://finance.sina.com.cn"})
        raw = urllib.request.urlopen(req, timeout=6).read().decode("gbk", "replace")
    except Exception as e:
        logger.warning("新浪A股行情失败（用上次的值兜底）: %s: %s",
                       type(e).__name__, str(e)[:120])
        with _LOCK:
            cached = {c: dict(v) for c, v in _A_QUOTE_CACHE["items"].items()
                      if c in codes}
        return cached
    for line in raw.strip().split("\n"):
        if "=" not in line:
            continue
        k, val = line.split("=", 1)
        f = val.strip().strip(";").strip('"').split(",")
        sym = k.split("_")[-1].strip()
        code = code_by_sym.get(sym)
        if not code or len(f) < 4:
            continue
        try:
            now_p = float(f[3])
            pre = float(f[2])
        except (TypeError, ValueError):
            continue
        # ⚠️ **开盘前（和集合竞价刚开始的几分钟）现价字段是 0** ——
        #    实测 2026-12-09 09:22（开盘前 8 分钟）：
        #      f[1]今开=0.000  f[2]昨收=225.680  f[3]现价=0.000
        #    这时"现价 = 昨收"才是对的（还没成交，涨幅就是 0）。
        #    之前在这里 `continue` 掉 → 整只没取到 → 退回 TDX 快照 ——
        #    而 TDX 快照停在 12-07，用户看到的涨幅是**两天前的**（-5.77%），
        #    比显示 0% 糟糕得多。
        if now_p <= 0:
            if pre > 0:
                now_p = pre
            else:
                continue                  # 新浪对不支持的品种返回全 0
        rec = {"price": now_p, "pre_close": pre if pre > 0 else None}
        # ⚠️ 额外带出**日内**字段（2026-12-09 加）：盘中拼"当天这根 K 线"要用
        #    open=今开 high=最高 low=最低 close=现价。
        #    新浪 A 股字段：[1]今开 [2]昨收 [3]现价 [4]最高 [5]最低 [8]成交量(股)
        _o = _num_or_none(f[1] if len(f) > 1 else None)
        _h = _num_or_none(f[4] if len(f) > 4 else None)
        _l = _num_or_none(f[5] if len(f) > 5 else None)
        _v = _num_or_none(f[8] if len(f) > 8 else None)
        if _o or _h or _l:
            rec["open"] = _o
            rec["high"] = _h
            rec["low"] = _l
            rec["volume"] = _v
        out[code] = rec
    if out:
        with _LOCK:
            _A_QUOTE_CACHE["items"].update(out)
            _A_QUOTE_CACHE["ts"] = now
            _A_QUOTE_CACHE["last_key"] = key
    return out


def _sina_hk_quotes(codes):
    """港股现价走新浪（`hq.sinajs.cn/list=hkXXXXX,...`）。

    实测 5 只 0.11 秒。字段顺序（已校验「现价-昨收=涨跌额」）：
      [0]英文名 [1]中文名 [2]今开 [3]昨收 [4]最高 [5]最低 [6]现价 [7]涨跌额 [8]涨跌幅
    ⚠️ 必须带 Referer，否则新浪拒。
    ⚠️ **超时收紧到 6 秒** —— 实测新浪这个接口偶尔 RemoteDisconnected，
    20 秒超时会拖住整个 /api/watchlist（自选表刷新要等十几秒）。
    ⚠️ **失败时保留上次的值**（见 `_HK_QUOTE_CACHE`）—— 新浪是**间歇性**失败
    （实测接口本身正常，0.11 秒就返回），但失败一次如果直接把值清空，
    用户的港股涨幅就变成 "--"，比慢更糟。缓存 5 分钟兜底。
    """
    out = {}
    if not codes:
        return out
    # ⚠️ **短缓存 5 秒** —— 新浪对高频请求会间歇性丢包（实测 SSL 握手超时）。
    #    多个标签页 / 多个页面同时开着时，15 秒一次 × N 个页面 = 请求翻倍，
    #    失败率跟着上去。5 秒内同一批代码直接复用上次的结果。
    now = time.time()
    key = ",".join(sorted(codes))
    with _LOCK:
        if _HK_QUOTE_CACHE["last_key"] == key and \
                now - _HK_QUOTE_CACHE["ts"] < 5.0 and _HK_QUOTE_CACHE["items"]:
            return {c: dict(v) for c, v in _HK_QUOTE_CACHE["items"].items()
                    if c in codes}
    syms = ["hk" + c.split(".")[0] for c in codes]
    try:
        import urllib.request
        url = "https://hq.sinajs.cn/list=" + ",".join(syms)
        req = urllib.request.Request(url, headers={"Referer": "https://finance.sina.com.cn"})
        raw = urllib.request.urlopen(req, timeout=6).read().decode("gbk", "replace")
    except Exception as e:
        # ⚠️ 新浪是**间歇性**失败（接口本身正常，0.11 秒就返回）。
        #    失败时**返回上次的值**而不是空 —— 否则用户的港股涨幅会突然变 "--"，
        #    比慢更糟（旧值最多过期 5 分钟，港股盘中 5 分钟的涨幅差个位���）。
        logger.warning("新浪港股行情失败（用上次的值兜底）: %s: %s",
                       type(e).__name__, str(e)[:120])
        with _LOCK:
            cached = {c: dict(v) for c, v in _HK_QUOTE_CACHE["items"].items()
                      if c in codes}
        return cached
    for line in raw.strip().split("\n"):
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        f = val.strip().strip(";").strip('"').split(",")
        if len(f) < 9:
            continue
        sym = key.split("_")[-1].strip()          # hk00700
        code = "%s.HK" % sym[2:].upper() if sym.lower().startswith("hk") else None
        if not code or code not in codes:
            continue
        try:
            now = float(f[6])
            pre = float(f[3])
        except (TypeError, ValueError):
            continue
        out[code] = {"price": now if now > 0 else None,
                     "pre_close": pre if pre > 0 else None}
    if out:
        with _LOCK:
            _HK_QUOTE_CACHE["items"].update(out)
            _HK_QUOTE_CACHE["ts"] = time.time()
            _HK_QUOTE_CACHE["last_key"] = key
    return out


def quotes(codes):
    """批量现价。返回 {code: {"price": float|None, "pre_close": float|None}}。

    A 股/ETF 用 `tdx_client.batch_snapshot` —— 实测 5 只 0.1 秒。
       `get_more_info` / `batch_get_more_info` 在本机全部返回空
       （TQ server 未下发资金流字段），别用。
    ⚠️ 返回的是 **list**（不是 dict），每项带 `code`；值是**字符串**要转 float。

    港股走新浪 —— TQ 的港股快照要求该票在通达信里打开过（按需单只下载），
    没打开过就是 `Now=0.000`，不能依赖。

    **场外基金走 `ak.fund_open_fund_info_em`**（2026-12-07 新增）：
    场外基金没有盘中价格，只有**每日净值**。取最近两条：
    最新一条 = 现价（单位净值），前一条 = 昨收 → 涨跌幅就能照常算。
    ⚠️ 单只 1.1 秒，**必须并行**（4 只并行总耗时 1.3 秒）。
    ⚠️ 净值在**收盘后才更新**，所以盘中看到的最新净值其实是昨天的。

    ⚠️ **不要碰 market_flow_cache_put** —— source 用错名字会被 fresh_other
       误判成"别人在拉"，把看板全市场补拉截断到 800 只、榜单排名错。
    """
    codes = [c for c in (codes or []) if c]
    out = {c: {"price": None, "pre_close": None} for c in codes}
    if not codes:
        return out
    fund_codes = [c for c in codes if _is_fund(c)]
    hk_codes = [c for c in codes if c.upper().endswith(".HK")]
    crypto_codes = [c for c in codes if _is_crypto(c)]
    # ⚠️ 加密货币必须在这里就被分流出去 —— 落到 a_codes 会走腾讯/新浪
    #    （都不认这个代码）→ 通达信快照兜底 → **import tdx_client 烧 TQ 槽位**。
    a_codes = [c for c in codes
               if c not in hk_codes and c not in fund_codes
               and c not in crypto_codes]

    # ⚠️ **多路必须并行** —— 串行时总耗时 = 各路之和。
    #    实测（2026-12-07）：新浪港股接口偶尔 RemoteDisconnected，
    #    串行下整个 /api/watchlist 要等 **12 秒**才返回，前端 15 秒的刷新
    #    几乎变成"一直转"。并行后慢的那路不再拖累其他两路。
    from concurrent.futures import ThreadPoolExecutor

    def _market_quotes():
        """A 股/ETF/港股现价：**腾讯 + 新浪双源并发**，谁先成功用谁。

        ⚠️ **为什么要两个源**（2026-12-09）：
          新浪是**间歇性**挂的 —— 实测 2026-12-08 13:56~16:01 有 **343 次**
          `getaddrinfo failed`（DNS 解析挂），期间所有 A 股涨幅都退回了
          通达信快照 —— 而快照停在 12-07，用户看到的是**两天前**的涨幅。
          多一个源 = 一个挂了另一个顶上。
          腾讯（qt.gtimg.cn）实测 0.25 秒可用，且**一次请求覆盖 A股+港股+ETF**。

        ⚠️ **通达信快照只做最后的兜底**：
          它读的是客户端本地数据，客户端不更新时就停在旧日期
          （2026-12-08 实测停在 12-07）—— 兜底值要标 `stale`。
        """
        need = a_codes + hk_codes
        if not need:
            return {}
        res = {}

        # ① 双源并发：腾讯一次拿全部，新浪分 A/港两路
        from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
        with ThreadPoolExecutor(max_workers=3) as ex:
            futs = [ex.submit(_tx_quotes, need),
                    ex.submit(_sina_a_quotes, a_codes),
                    ex.submit(_sina_hk_quotes, hk_codes)]
            done, pending = wait(futs, timeout=8,
                                 return_when=FIRST_COMPLETED)
            # 谁先成功用谁；不等的那些直接放弃（它们的结果没意义了）
            for fut in done:
                try:
                    r = fut.result(timeout=1)
                except Exception:
                    continue
                if r:
                    res.update(r)
            if pending:
                # 都还没回 → 再等等（最多 5 秒）
                done2, _ = wait(pending, timeout=5,
                                return_when=FIRST_COMPLETED)
                for fut in done2:
                    try:
                        r = fut.result(timeout=1)
                    except Exception:
                        continue
                    if r:
                        res.update(r)
        if res:
            return res

        # ② 两个外部源都挂了 → 通达信快照兜底（可能滞后，标 stale）
        try:
            import tdx_client
            rows = (tdx_client.batch_snapshot(need, max_workers=4,
                                             timeout=15) or [])
            for r in rows:
                c = r.get("code")
                if not c:
                    continue
                d = {}
                for src in ("price", "pre_close"):
                    v = r.get(src)
                    if v is None or v == "":
                        continue
                    try:
                        f = float(v)
                        if f == f and f > 0:   # 挡 NaN 和 0（港股没数据时是 0.000）
                            d[src] = f
                    except (TypeError, ValueError):
                        pass
                if d:
                    # ⚠️ **标 stale**：TDX 兜底意味着外部源都挂了。
                    #    而 TDX 客户端的数据可能**停在几天前**（2026-12-08 实测：
                    #    快照停在 12-07），前端要能提示"这个数可能滞后"，
                    #    否则用户会把两天前的涨幅当成今天的。
                    d["stale"] = True
                    res[c] = d
        except Exception as e:
            logger.warning("批量取现价失败: %s", type(e).__name__)
        return res

    def _f_quotes():
        if not fund_codes:
            return {}
        try:
            return _fund_quotes(fund_codes)
        except Exception as e:
            logger.warning("场外基金行情失败: %s", type(e).__name__)
            return {}

    def _c_quotes():
        """加密货币现价（币安镜像，不占 TQ）。`pre_close` = 上一根 UTC 日线收盘。"""
        if not crypto_codes:
            return {}
        res = {}
        try:
            for c in crypto_codes:
                q = crypto_source.quote(c)
                if q:
                    res[c] = {"price": q["price"], "pre_close": q["pre_close"]}
        except Exception as e:
            logger.warning("加密货币行情失败: %s", type(e).__name__)
        return res

    with ThreadPoolExecutor(max_workers=3) as ex:
        futs = [ex.submit(_market_quotes), ex.submit(_f_quotes),
                ex.submit(_c_quotes)]
        for fut in futs:
            try:
                for c, v in fut.result().items():
                    if c in out:
                        out[c].update(v)
            except Exception as e:
                logger.warning("取行情失败: %s", type(e).__name__)
    return out


def _is_fund(code):
    """是不是场外基金。

    认两种形态：
      * `005561.OT` —— 存储/展示用的正式形态（通达信的格式）
      * `005561`    —— 用户直接输的裸代码（akshare 接口要这个）
    """
    c = (code or "").strip().upper()
    if c.endswith(".OT"):
        c = c[:-3]
    return len(c) == 6 and c.isdigit()


def _is_crypto(code):
    """是不是加密货币（目前只有 `BTCUSDT`）。"""
    return crypto_source.is_crypto(code)


def _fund_bare(code):
    """剥掉 .OT 后缀 → akshare 要的裸 6 位代码"""
    c = (code or "").strip().upper()
    if c.endswith(".OT"):
        c = c[:-3]
    return c


# ============================================================
# 场外基金净值序列（画 K 线用）
# ============================================================
# ⚠️ **通达信这版拿不到场外基金**（2026-12-07 实测）：
#    - `tq.get_market_data(['005561'], '1d')` → None
#    - `tq.get_more_info('005561')` → 空
#    - 不在 `get_stock_list()` 的 5226 只里（全是 A 股/ETF）
#   通达信 GUI 里那条净值曲线走的是它自己的另一条通路，不经 TQ。
#   ⇒ 场外基金只能走 akshare 的净值序列。
#
# 净值序列 → bars 的映射（场外基金没有开/高/低/收，只有净值）：
#   close = 当日单位净值
#   open  = 前一日单位净值
#   high  = max(open, close)   low = min(open, close)
#   volume = 0（没有成交量）
# 前端据此画成**净值折线**而不是蜡烛图（蜡烛图会是满屏十字星）。

_NAV_CACHE = {"ts": 0.0, "items": {}}     # code -> bars（K 线用的净值序列）
_QUOTE_CACHE = {"ts": 0.0, "items": {}}   # code -> {price, pre_close, nav_date}
_NAV_TTL = 3600.0                          # 净值每天只更新一次，缓存 1 小时


def fund_nav_bars(code):
    """场外基金的净值序列（升序，最新在后）。返回 bars 列表或 []。

    数据源：`ak.fund_open_fund_info_em(symbol, indicator='单位净值走势')`
    —— 实测 005561 有 **2089 根**（2018-04 至今），`日增长率` 无 NaN。

    ⚠️ 单只 0.8~1.1 秒 → 缓存 1 小时。
    """
    c = (code or "").strip()
    if not _is_fund(c):
        return []
    bare = _fund_bare(c)
    now = time.time()
    with _LOCK:
        hit = _NAV_CACHE["items"].get(c)
        if hit is not None and now - _NAV_CACHE["ts"] < _NAV_TTL:
            return hit
    try:
        import akshare as ak
        df = ak.fund_open_fund_info_em(symbol=bare, indicator="单位净值走势")
    except Exception as e:
        logger.warning("取场外基金 %s 净值失败: %s", c, type(e).__name__)
        with _LOCK:
            old = _NAV_CACHE["items"].get(c)
        return old or []
    if df is None or not len(df):
        return []
    bars = []
    for _, row in df.iterrows():
        try:
            nav = float(row["单位净值"])
        except (TypeError, ValueError, KeyError):
            continue
        d = str(row["净值日期"])[:10]
        if not d or nav <= 0:
            continue
        # ⚠️ **O = H = L = C = 净值**（2026-12-09 对齐通达信）。
        # 场外基金没有开/高/低，通达信画的日K 就是一条横线。
        # 前端对场外基金画**净值折线**（不是蜡烛图），但 **KDJ 副图照常算**，
        # 吃的就是这些 high/low → 口径必须和通达信一致，
        # 否则前端周K 的 KDJ 跟通达信对不上（实测偏 K+0.07/D+0.24/J-0.25）。
        # 详见 `_ak_fund_nav_bars` 的注释。
        bars.append({
            "date": d,
            "open": nav, "high": nav, "low": nav, "close": nav,
            "volume": 0.0,
        })
    if bars:
        with _LOCK:
            _NAV_CACHE["items"][c] = bars
            _NAV_CACHE["ts"] = now
    return bars


def _fund_quotes(codes):
    """场外基金净值。返回 {code: {"price": 单位净值, "pre_close": 前一日净值,
                                  "nav_date": "YYYY-MM-DD"}}。

    `ak.fund_open_fund_info_em(symbol, indicator='单位净值走势')` 返回
    `净值日期 / 单位净值 / 日增长率` 三列，取最后两行。

    ⚠️ 单只 1.1 秒 → **必须并行**（实测 4 只并行总耗时 1.3 秒）。
    ⚠️ **净值一天只更新一次**（收盘后基金公司公布），所以**必须缓存**
       —— 否则自选表每 15 秒刷新一次就要重拉一次净值，纯浪费网络还拖慢刷新。
       缓存 1 小时（`_NAV_CACHE` 同一套 TTL）。
    """
    if not codes:
        return {}
    now = time.time()
    todo = []
    out = {}
    with _LOCK:
        for c in codes:
            hit = _QUOTE_CACHE["items"].get(c)
            if hit is not None and now - _QUOTE_CACHE["ts"] < _NAV_TTL:
                out[c] = hit
            else:
                todo.append(c)
    if not todo:
        return out
    try:
        import akshare as ak
        from concurrent.futures import ThreadPoolExecutor
    except Exception as e:
        logger.warning("场外基金行情不可用: %s", type(e).__name__)
        return out

    def _one(code):
        try:
            df = ak.fund_open_fund_info_em(symbol=_fund_bare(code),
                                           indicator="单位净值走势")
            if df is None or not len(df) or len(df) < 2:
                return code, None
            last = df.iloc[-1]
            prev = df.iloc[-2]
            return code, (float(last["单位净值"]), float(prev["单位净值"]),
                          str(last["净值日期"])[:10])
        except Exception:
            return code, None

    try:
        with ThreadPoolExecutor(max_workers=min(8, len(todo))) as ex:
            for code, val in ex.map(_one, todo):
                if not val:
                    continue
                price, pre, nav_date = val
                if price and price > 0:
                    rec = {"price": price,
                           "pre_close": pre if pre and pre > 0 else None,
                           "nav_date": nav_date}
                    out[code] = rec
                    with _LOCK:
                        _QUOTE_CACHE["items"][code] = rec
                        _QUOTE_CACHE["ts"] = now
    except Exception as e:
        logger.warning("批量取场外基金净值失败: %s", type(e).__name__)
    return out
