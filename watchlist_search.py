"""
自选监控的搜索与行情
====================

- `search(q)`：股票 + ETF 的代码/名称模糊匹配
- `quotes(codes)`：批量现价

**为什么单独一个模块**：这两个都要打网络/TQ，且各有缓存策略，
跟 `watchlist_store.py` 的纯逻辑分开放 —— 后者可以被冒烟测试直接 import
（硬约束：绝不能 import stock_dashboard / tdx_client）。
"""

import logging
import re
import threading
import time

logger = logging.getLogger("watchlist_search")

# A 股列表：直接用 tdx_client 的 1h 缓存（不额外打 TQ）
_A_SHARE_TTL = 3600.0
_ETF_TTL = 6 * 3600.0          # 新浪 ETF 列表要 5.9 秒，缓存 6 小时

_LOCK = threading.Lock()
_ETF_CACHE = {"items": None, "ts": 0.0}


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


def search(q, limit=20):
    """模糊搜索。返回 [{code, name, kind}]，代码匹配优先。

    ⚠️ 不要用 stock_dashboard._stock_name —— 它首次调用线性扫 5000+ 条且永不过期。
    """
    raw = (q or "").strip()
    if not raw:
        return []
    limit = max(1, min(int(limit or 20), 50))

    q_up = raw.upper()
    q_norm = _normalize_query(raw).upper()

    hits_code, hits_name = [], []

    pool = [{"code": it.get("Code"), "name": it.get("Name") or "", "kind": "stock"}
            for it in _a_share_list() if it.get("Code")]
    pool += _etf_list()

    for it in pool:
        code = (it["code"] or "").upper()
        name = it["name"] or ""
        if not code:
            continue
        if q_norm and code == q_norm:
            hits_code.insert(0, it)          # 完全匹配排最前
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
    return out


def quotes(codes):
    """批量现价。返回 {code: {"price": float|None, "pre_close": float|None}}。

    ⚠️ 用 `batch_snapshot` —— 实测 5 只 0.1 秒、股票 ETF 通用。
       `get_more_info` / `batch_get_more_info` 在本机全部返回空
       （TQ server 未下发资金流字段），别用。
    ⚠️ 返回的是 **list**（不是 dict），每项带 `code`；值是**字符串**要转 float。
    ⚠️ **不要碰 market_flow_cache_put** —— source 用错名字会被 fresh_other
       误判成"别人在拉"，把看板全市场补拉截断到 800 只、榜单排名错。
    """
    codes = [c for c in (codes or []) if c]
    out = {c: {"price": None, "pre_close": None} for c in codes}
    if not codes:
        return out
    try:
        import tdx_client
        rows = tdx_client.batch_snapshot(codes, max_workers=4, timeout=30) or []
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
                    if f == f:          # 挡 NaN
                        out[c][dst] = f
                except (TypeError, ValueError):
                    pass
    except Exception as e:
        logger.warning("批量取现价失败: %s", type(e).__name__)
    return out
