"""
自选监控的搜索与行情
====================

- `search(q)`：股票 + ETF 的代码/名称模糊匹配
- `quotes(codes)`：批量现价

**为什么单独一个模块**：这两个都要打网络/TQ，且各有缓存策略，
跟 `watchlist_store.py` 的纯逻辑分开放 —— 后者可以被冒烟测试直接 import
（硬约束：绝不能 import stock_dashboard / tdx_client）。
"""

import json
import logging
import os
import re
import threading
import time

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

_LOCK = threading.Lock()
_ETF_CACHE = {"items": None, "ts": 0.0}
_HK_CACHE = {"items": None, "ts": 0.0, "loading": False}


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
    return s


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


def search(q, limit=20):
    """模糊搜索。返回 ([{code, name, kind}], hk_ready)。

    ⚠️ 不要用 stock_dashboard._stock_name —— 它首次调用线性扫 5000+ 条且永不过期。
    """
    raw = (q or "").strip()
    if not raw:
        return [], True
    limit = max(1, min(int(limit or 20), 50))

    q_up = raw.upper()
    q_norm = _normalize_query(raw).upper()

    hits_code, hits_name = [], []

    pool = [{"code": it.get("Code"), "name": it.get("Name") or "", "kind": "stock"}
            for it in _a_share_list() if it.get("Code")]
    pool += _etf_list()
    hk_items, hk_ready = hk_list()
    pool += hk_items

    for it in pool:
        code = (it["code"] or "").upper()
        name = it["name"] or ""
        if not code:
            continue
        bare = code.split(".")[0]            # 600519 / 00700（不带市场后缀）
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

    out, seen = [], set()
    for it in hits_code + hits_name:
        if it["code"] in seen:
            continue
        seen.add(it["code"])
        out.append(it)
        if len(out) >= limit:
            break
    return out, hk_ready


def _sina_hk_quotes(codes):
    """港股现价走新浪（`hq.sinajs.cn/list=hkXXXXX,...`）。

    实测 5 只 0.11 秒。字段顺序（已校验「现价-昨收=涨跌额」）：
      [0]英文名 [1]中文名 [2]今开 [3]昨收 [4]最高 [5]最低 [6]现价 [7]涨跌额 [8]涨跌幅
    ⚠️ 必须带 Referer，否则新浪拒。
    """
    out = {}
    if not codes:
        return out
    syms = ["hk" + c.split(".")[0] for c in codes]
    try:
        import urllib.request
        url = "https://hq.sinajs.cn/list=" + ",".join(syms)
        req = urllib.request.Request(url, headers={"Referer": "https://finance.sina.com.cn"})
        raw = urllib.request.urlopen(req, timeout=20).read().decode("gbk", "replace")
    except Exception as e:
        logger.warning("新浪港股行情失败: %s", type(e).__name__)
        return out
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
    return out


def quotes(codes):
    """批量现价。返回 {code: {"price": float|None, "pre_close": float|None}}。

    A 股/ETF 用 `tdx_client.batch_snapshot` —— 实测 5 只 0.1 秒。
       `get_more_info` / `batch_get_more_info` 在本机全部返回空
       （TQ server 未下发资金流字段），别用。
    ⚠️ 返回的是 **list**（不是 dict），每项带 `code`；值是**字符串**要转 float。

    港股走新浪 —— TQ 的港股快照要求该票在通达信里打开过（按需单只下载），
    没打开过就是 `Now=0.000`，不能依赖。

    ⚠️ **不要碰 market_flow_cache_put** —— source 用错名字会被 fresh_other
       误判成"别人在拉"，把看板全市场补拉截断到 800 只、榜单排名错。
    """
    codes = [c for c in (codes or []) if c]
    out = {c: {"price": None, "pre_close": None} for c in codes}
    if not codes:
        return out
    hk_codes = [c for c in codes if c.upper().endswith(".HK")]
    a_codes = [c for c in codes if c not in hk_codes]

    if a_codes:
        try:
            import tdx_client
            rows = tdx_client.batch_snapshot(a_codes, max_workers=4, timeout=30) or []
            for r in rows:
                c = r.get("code")
                if not c or c not in out:
                    continue
                for src, dst in (("price", "price"), ("pre_close", "pre_close")):
                    v = r.get(src)
                    if v is None or v == "":
                        continue
                    try:
                        f = float(v)
                        if f == f and f > 0:      # 挡 NaN 和 0（港股没数据时是 0.000）
                            out[c][dst] = f
                    except (TypeError, ValueError):
                        pass
        except Exception as e:
            logger.warning("批量取现价失败: %s", type(e).__name__)

    if hk_codes:
        for c, v in _sina_hk_quotes(hk_codes).items():
            if c in out:
                out[c].update(v)
    return out
