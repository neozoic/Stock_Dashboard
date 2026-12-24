# -*- coding: utf-8 -*-
"""
东方财富主力资金取数 —— Top20 实时动态 / 多周期 / 全市场排行
================================================================

**主力净流入 = 超大单 + 大单**（东财口径）。看板原有的「个股资金 TOP」是
**同花顺**的「净额」，两者不是同一个口径，数值与名次不同是正常的。

## 接口（都是东方财富公开接口，参考项目 neozoic/stock_current_flow 同源）

| 用途 | 路径 | 本机实测可用的主机（2026-12-11） |
|---|---|---|
| 全市场排行 | `/api/qt/clist/get` | `push2` / `push2delay2` / `push2delay` |
| 当日分时资金流 | `/api/qt/stock/fflow/kline/get` | `push2delay2`（`push2` 本机**不通**） |
| 日线资金流（多日） | `/api/qt/stock/fflow/daykline/get` | `push2his` / `push2test` |
| 全市场搜索 | `/api/suggest/get` | `searchapi` |

⚠️ **主机能力随网络/时段变化**（参考项目 README 记录过整段不可达）。
这里给每一类接口配一条**降级链**，并记住失败主机的冷却期（20s），
免得每轮都先白等一次不可达的主机；主机恢复后自动回到链首。

## 硬约束

* **只用标准库**（`urllib` + `json` + `concurrent.futures`），顶层不 import
  任何项目模块，**更不碰 `tdx_client`** —— 冒烟测试可以直接 import 它。
* 拿不到就抛 `EmFlowError`（上层转 502），**绝不当 0**。
* 批量取数（Top20 的 40 只）允许**部分失败**，但成功不足六成即判整体失败 ——
  否则会画出"只剩 1~3 根线"的残缺图（参考项目踩过）。
"""

import json
import logging
import math
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed

logger = logging.getLogger("em_flow")

__all__ = [
    "EmFlowError", "UT", "FS", "HOSTS", "SORT_FIELDS", "MAX_N", "TTL",
    "secid_of", "dash_code", "parse_ranking", "parse_boards", "parse_minute",
    "parse_day", "sum_last_days", "ranking", "board_ranking", "minute_flow",
    "day_flow", "top20_flow", "top20_board_flow", "top20_multi", "search",
    "parse_heatmap", "market_heatmap", "HEAT_FIELDS",
    "BOARD_MULTI_PERIODS", "board_universe", "rank_board_period",
    "build_board_multi", "load_board_multi_snapshot",
    "load_board_universe", "board_daily_series", "stock_daily_series",
]

UT = "b2884a393a59ad64002292a3e90d46a5"          # 东财页面同款 token
FS = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23"          # 沪深 A 股：深主板/创业板/沪主板/科创板
SEARCH_TOKEN = "D43BF722C8E33BDC906FB84D85E326E8"
SEARCH_HOST = "searchapi.eastmoney.com"

HOSTS = {
    # 行情类（排行）：实时主机排第一，不可达时退到延迟分片（数据落后约 15 分钟）
    "quote": ("push2.eastmoney.com", "push2delay2.eastmoney.com",
              "push2delay.eastmoney.com"),
    # 分时资金流：push2 本机不通（实测空响应），延迟分片排第一
    "minute": ("push2delay2.eastmoney.com", "push2delay.eastmoney.com",
               "push2.eastmoney.com"),
    # 日线资金流（多日）：只有 push2his / push2test 给多日，push2delay 只给最近 1 天
    "day": ("push2his.eastmoney.com", "push2test.eastmoney.com",
            "push2delay.eastmoney.com"),
    # K 线（港股/北交所分时用）：⚠️ **绝不能放 push2test** —— 它是测试分片，
    # 实测港股 1 分钟线返回**未来日期**的假数据（2026-12-12 09:31）。
    "kline": ("push2his.eastmoney.com", "push2delay.eastmoney.com"),
}

# 排序维度（clist 的 fid）
SORT_FIELDS = {
    "f62": "主力净流入", "f66": "超大单", "f72": "大单",
    "f184": "主力净占比", "f6": "成交额", "f3": "涨跌幅",
}
MAX_N = 200            # 排行单次最多取多少只（别把上游打爆）
TIMEOUT = 4.0          # 单次尝试超时
RETRIES_PER_HOST = 2   # 每台主机的尝试次数（东财随机断连，单次失败不等于主机坏了）
DEADLINE = 8.0         # 一轮取数（跨主机）的总预算
COOLDOWN = 20.0        # 失败主机的冷却期
MAX_WORKERS = 8        # 上游并发上限（参考项目实测：40 个并发会被上游限流）
TOP_N = 20
MIN_OK_RATIO = 0.6     # Top20 批量取数：成功不足六成即判整体失败

TTL = {
    "ranking": 5.0,    # 排行（前端最快 5s 轮询）
    "minute": 10.0,    # 单只分时
    "day": 60.0,       # 单只日线
    "top20": 20.0,     # Top20 分时（40 只上游抓取，前端下限 30s）
    "multi": 60.0,     # 多周期
    "heatmap": 60.0,   # 全市场热力图（约 56 页 clist，前端下限 60s）
}

USER_AGENT = "Mozilla/5.0 (Stock_Dashboard em_flow)"

_LOCK = threading.RLock()
_CACHE = {}
_HEALTH = {}           # (kind, host) -> 冷却截止时间戳


class EmFlowError(Exception):
    """上游取数失败（上层转 502）。"""


# ============================================================
# 代码转换
# ============================================================

def _bare(code):
    c = (code or "").strip().upper()
    if "." in c:
        c = c.split(".")[0]
    if not (len(c) == 6 and c.isdigit()):
        raise ValueError("代码需为 6 位数字: %r" % (code,))
    return c


def _is_bj(c):
    """北交所：920xxx（新号段）/ 43xxxx / 83xxxx / 87xxxx / 88xxxx。"""
    return c.startswith("92") or c[0] in "48"


def secid_of(code):
    """6 位代码 → 东财 secid（`1.600519` 沪 / `0.300750` 深 / `0.920001` 北交所）。

    ⚠️ 沪市：6xxxxx/9xxxxx 股票、**5xxxxx 场内基金/ETF**（如 588170 科创半导体ETF）
    都在上交所 → 前缀 1；深市：0/1/2/3 开头 → 前缀 0。
    北交所的 920xxx 首位是 9，但它的 secid 前缀是 **0**，不能按首位一刀切。
    """
    c = _bare(code)
    if _is_bj(c):
        return "0." + c
    return ("1." if c[0] in "569" else "0.") + c


def dash_code(code):
    """6 位代码 → 看板侧栏用的带后缀代码（`600519.SH` / `300750.SZ` / `920001.BJ`）。"""
    c = _bare(code)
    if _is_bj(c):
        return c + ".BJ"
    if c[0] in "569":
        return c + ".SH"
    return c + ".SZ"


# ============================================================
# 解析（纯函数）
# ============================================================

def _num(v):
    """转 float；`"-"` / 空 / 非数字 / NaN / inf → None（绝不当 0）。"""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, str):
        v = v.strip()
        if not v or v == "-":
            return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


# 排行字段：东财 f 编号 → 我们的字段名
_RANK_FIELDS = {
    "price": "f2", "change_pct": "f3", "amount": "f6",
    "main_net": "f62", "main_ratio": "f184",
    "super_net": "f66", "super_ratio": "f69",
    "large_net": "f72", "large_ratio": "f75",
    "medium_net": "f78", "medium_ratio": "f81",
    "small_net": "f84", "small_ratio": "f87",
    "ts": "f124",
}
RANK_FIELDS = "f12,f14,f2,f3,f6,f62,f184,f66,f69,f72,f75,f78,f81,f84,f87,f124"
# 热力图字段：代码/名称/最新价/涨跌幅/成交额/换手率/市场/总市值/流通市值/行业/时间戳
HEAT_FIELDS = "f12,f14,f2,f3,f6,f8,f13,f20,f21,f100,f124"
HEAT_PAGE_SIZE = 100        # clist 实测每页最多 100 条（pz 再大也只回 100）
HEAT_MAX_PAGES = 80         # 防御：全市场约 56 页（5570 只），封顶 8000 只
HEAT_WORKERS = 10           # 分页并发（12 并发实测 ~4s，10 并发留余量）
MINUTE_FIELDS1 = "f1,f2,f3,f7"
MINUTE_FIELDS2 = "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63,f64,f65"


def parse_ranking(resp):
    """`clist/get` 响应 → 列表。每项带 12 列字段 + `secid` / `dash`。

    空 / 坏输入返回 `[]`；缺失值（东财给 `"-"`）是 `None`。
    """
    out = []
    data = resp.get("data") if isinstance(resp, dict) else None
    diff = data.get("diff") if isinstance(data, dict) else None
    if not isinstance(diff, (list, tuple)):
        return out
    for x in diff:
        if not isinstance(x, dict):
            continue
        code = str(x.get("f12") or "").strip()
        if not (len(code) == 6 and code.isdigit()):
            continue
        try:
            it = {"code": code, "name": str(x.get("f14") or "").strip(),
                  "secid": secid_of(code), "dash": dash_code(code)}
        except ValueError:
            continue
        for k, f in _RANK_FIELDS.items():
            it[k] = _num(x.get(f))
        out.append(it)
    return out


def parse_heatmap(resp):
    """`clist/get`（热力图字段）响应 → 列表。

    每项：`code/name/secid/dash/price/change_pct/amount/turnover/total_mv/float_mv/industry/ts`。
    缺失值（东财给 `"-"`）是 `None`；停牌/退市股的价格、涨跌幅、市值可能全是 `None`，
    由调用方按市值过滤。坏输入返回 `[]`。
    """
    out = []
    data = resp.get("data") if isinstance(resp, dict) else None
    diff = data.get("diff") if isinstance(data, dict) else None
    if not isinstance(diff, (list, tuple)):
        return out
    for x in diff:
        if not isinstance(x, dict):
            continue
        code = str(x.get("f12") or "").strip()
        if not (len(code) == 6 and code.isdigit()):
            continue
        try:
            it = {"code": code, "name": str(x.get("f14") or "").strip(),
                  "secid": secid_of(code), "dash": dash_code(code)}
        except ValueError:
            continue
        it["price"] = _num(x.get("f2"))
        it["change_pct"] = _num(x.get("f3"))
        it["amount"] = _num(x.get("f6"))
        it["turnover"] = _num(x.get("f8"))
        it["total_mv"] = _num(x.get("f20"))
        it["float_mv"] = _num(x.get("f21"))
        ind = str(x.get("f100") or "").strip()
        it["industry"] = "" if ind in ("-", "—") else ind
        it["ts"] = _num(x.get("f124"))
        out.append(it)
    return out


def parse_minute(resp):
    """`fflow/kline/get` 响应 → `{code, name, date, points}`。

    `points[i] = {time, main, small, medium, large, super}`，单位**元**。
    坏行跳过（不补 0）；整体不是 dict → 全空。
    """
    empty = {"code": "", "name": "", "date": None, "points": []}
    data = resp.get("data") if isinstance(resp, dict) else None
    if not isinstance(data, dict):
        return empty
    pts, date = [], None
    for row in data.get("klines") or []:
        parts = str(row).split(",")
        if len(parts) < 6:
            continue
        dt = parts[0].strip()                 # "2026-12-11 09:31"
        if len(dt) < 16:
            continue
        vals = [_num(p) for p in parts[1:6]]
        if any(v is None for v in vals):
            continue
        if date is None:
            date = dt[:10]
        pts.append({"time": dt[11:16], "main": vals[0], "small": vals[1],
                    "medium": vals[2], "large": vals[3], "super": vals[4]})
    return {"code": str(data.get("code") or ""), "name": str(data.get("name") or ""),
            "date": date, "points": pts}


def parse_day(resp):
    """`fflow/daykline/get` 响应 → 列表（升序）。

    每项 `{date, main, small, medium, large, super, main_ratio, small_ratio,
    medium_ratio, large_ratio, super_ratio, close, change_pct}`。
    """
    out = []
    data = resp.get("data") if isinstance(resp, dict) else None
    if not isinstance(data, dict):
        return out
    keys = ("main", "small", "medium", "large", "super", "main_ratio",
            "small_ratio", "medium_ratio", "large_ratio", "super_ratio",
            "close", "change_pct")
    for row in data.get("klines") or []:
        parts = str(row).split(",")
        if len(parts) < 6:
            continue
        d = parts[0].strip()
        if len(d) != 10:
            continue
        it = {"date": d}
        for i, k in enumerate(keys, start=1):
            it[k] = _num(parts[i]) if i < len(parts) else None
        out.append(it)
    return out


def sum_last_days(items, n):
    """取最后 n 天（按日期升序的尾部）求主力净额之和。

    返回 `(合计, 实际有数据的天数)` —— **天数如实给**，不足 n 天就是不足，
    不拿 0 充数（上层要显示「(8/10 天)」）。
    """
    sel = list(items or [])[-max(1, int(n)):]
    total = sum(x.get("main") or 0.0 for x in sel)
    return total, len(sel)


# ============================================================
# HTTP（带主机降级链 + 冷却）
# ============================================================

def _get_json(host, path, params, timeout):
    url = "https://%s%s?%s" % (host, path, urllib.parse.urlencode(params))
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    if not raw:
        # 「能连通但返回空壳」—— 实测 push2 的分时资金流就是这样，必须当失败
        raise EmFlowError("空响应")
    return json.loads(raw.decode("utf-8", "replace"))


def _host_order(kind):
    """健康的主机在前，冷却中的在后（都冷却时仍会兜底试一遍）。"""
    now = time.time()
    with _LOCK:
        good = [h for h in HOSTS[kind] if _HEALTH.get((kind, h), 0) <= now]
        bad = [h for h in HOSTS[kind] if _HEALTH.get((kind, h), 0) > now]
    return good + bad, bool(bad)


def _mark(kind, host, ok):
    with _LOCK:
        if ok:
            _HEALTH.pop((kind, host), None)
        else:
            _HEALTH[(kind, host)] = time.time() + COOLDOWN


def _fetch(kind, path, params, accept=None):
    """按降级链取一次数。返回 `(resp, host)`；全部失败抛 `EmFlowError`。

    `accept(resp)` 返回 False 时视为「这台主机此刻没数据」，继续试下一台
    （实测盘中延迟分片会返回空 klines，而同一时刻另一台有数据）。
    """
    order, _all_bad = _host_order(kind)
    deadline = time.time() + DEADLINE
    last = None
    for host in order:
        # 每台主机最多试 2 次 —— 东财会**随机主动断连**（并发时尤其明显），
        # 单次失败就换主机会把本来可用的主机冤枉进冷却期。
        for attempt in range(RETRIES_PER_HOST):
            left = deadline - time.time()
            if left <= 0:
                break
            try:
                resp = _get_json(host, path, params, min(TIMEOUT, left))
                if accept is not None and not accept(resp):
                    raise EmFlowError("该主机此刻无数据")
                _mark(kind, host, True)
                return resp, host
            except (urllib.error.URLError, OSError, ValueError, EmFlowError) as e:
                last = "%s: %s" % (host, type(e).__name__)
                # 「该主机此刻无数据」是确定性结果，重试同一台没意义
                if isinstance(e, EmFlowError) and "无数据" in str(e):
                    break
                # 单台主机失败是**常态**（push2 随机断连、push2his 并发下掉线），
                # 降级链会接着试下一台 —— 只记 debug，全部失败才由上层记 warning。
                logger.debug("东财取数失败 %s %s (第 %d 次)", kind, last, attempt + 1)
        _mark(kind, host, False)
    raise EmFlowError("东方财富接口不可达（%s）" % (last or kind))


def _cached(key, ttl, loader):
    """带 TTL 的缓存。`loader` 抛异常时**不缓存**、原样抛出。"""
    now = time.time()
    with _LOCK:
        hit = _CACHE.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
    val = loader()
    with _LOCK:
        _CACHE[key] = (time.time(), val)
    return val


# ============================================================
# 取数
# ============================================================

def ranking(order="desc", n=50, sort="f62"):
    """全市场主力资金排行。返回 `{items, total, ts, host}`。

    `order="desc"` 流入榜、`"asc"` 流出榜；`sort` 见 `SORT_FIELDS`。
    `n` 会被夹到 `1..MAX_N`。
    """
    if sort not in SORT_FIELDS:
        raise ValueError("sort 仅支持 %s" % sorted(SORT_FIELDS))
    n = max(1, min(int(n or 50), MAX_N))
    po = 0 if order == "asc" else 1

    def _load():
        resp, host = _fetch(
            "quote", "/api/qt/clist/get",
            {"pn": 1, "pz": n, "po": po, "np": 1, "fltt": 2, "invt": 2,
             "fid": sort, "fs": FS, "fields": RANK_FIELDS, "ut": UT},
            accept=lambda r: bool(parse_ranking(r)))
        items = parse_ranking(resp)
        total = int((resp.get("data") or {}).get("total") or 0)
        ts = max([(it.get("ts") or 0) for it in items] or [0])
        return {"items": items, "total": total, "ts": ts, "host": host}

    return _cached(("ranking", order, n, sort), TTL["ranking"], _load)


def market_heatmap():
    """全市场热力图快照（总市值 / 当日涨跌幅 / 行业）。

    走 `clist/get` 按总市值降序分页（每页 100，全市场约 56 页，并发 10）。
    返回 `{stocks, count, total, industry_count, ts, fetched_at, host, partial}`：
      * `stocks` 只保留有市值（总市值，缺失时退到流通市值）的标的，按市值降序；
        `market_cap` 是实际用于面积的市值，`total_mv` / `float_mv` 原样保留；
      * `change_pct` 缺失（停牌 / 无行情）保持 None，由前端画中性灰；
      * `industry` 缺失归到「其他」；
      * 分页失败超过约 1/10 抛 `EmFlowError`（不把残缺图当完整图），
        少量失败页丢弃并用 `partial=True` 标出来。
    """
    def _load():
        base = {"pn": 1, "pz": HEAT_PAGE_SIZE, "po": 1, "np": 1,
                "fltt": 2, "invt": 2, "fid": "f20", "fs": FS,
                "fields": HEAT_FIELDS, "ut": UT}
        resp, host = _fetch("quote", "/api/qt/clist/get", base,
                            accept=lambda r: bool(parse_heatmap(r)))
        rows = list(parse_heatmap(resp))
        total = int((resp.get("data") or {}).get("total") or 0)
        pages = max(1, min(int(math.ceil(total / float(HEAT_PAGE_SIZE))),
                           HEAT_MAX_PAGES))
        failed = []
        if pages > 1:
            def _page(pn):
                p = dict(base)
                p["pn"] = pn
                r, _h = _fetch("quote", "/api/qt/clist/get", p,
                               accept=lambda x: bool(parse_heatmap(x)))
                return parse_heatmap(r)

            def _run(nums):
                got, bad = {}, []
                with ThreadPoolExecutor(max_workers=HEAT_WORKERS) as ex:
                    futs = {ex.submit(_page, pn): pn for pn in nums}
                    for f in as_completed(futs):
                        pn = futs[f]
                        try:
                            got[pn] = f.result()
                        except Exception:
                            bad.append(pn)
                return got, bad

            got, failed = _run(range(2, pages + 1))
            for pn in sorted(got):
                rows.extend(got[pn])
            if failed:
                # 失败页重试一轮（东财偶发断连；主机冷却期也已过去）
                retry, failed = _run(failed)
                for pn in sorted(retry):
                    rows.extend(retry[pn])
            if failed and len(failed) > max(1, pages // 10):
                raise EmFlowError("热力图分页失败 %d/%d 页" % (len(failed), pages))

        seen, stocks, industries = set(), [], set()
        ts = 0
        for it in rows:
            code = it["code"]
            if code in seen:
                continue
            seen.add(code)
            mv = it["total_mv"]
            if mv is None or mv <= 0:
                mv = it["float_mv"]
            if mv is None or mv <= 0:
                continue
            ind = it["industry"] or "其他"
            if ind != "其他":          # industry_count 只数 128 个二级行业；「其他」是无行业兜底
                industries.add(ind)
            if it["ts"] and it["ts"] > ts:
                ts = int(it["ts"])
            stocks.append({
                "code": code, "name": it["name"], "secid": it["secid"],
                "dash": it["dash"], "price": it["price"],
                "change_pct": it["change_pct"], "amount": it["amount"],
                "turnover": it["turnover"],
                "total_mv": it["total_mv"], "float_mv": it["float_mv"],
                "market_cap": mv, "industry": ind, "ts": it["ts"],
            })
        stocks.sort(key=lambda x: (-x["market_cap"], x["code"]))
        return {"stocks": stocks, "count": len(stocks), "total": total,
                "industry_count": len(industries), "ts": ts,
                "fetched_at": int(time.time()), "host": host,
                "partial": bool(failed)}

    return _cached(("heatmap",), TTL["heatmap"], _load)


def minute_flow(secid):
    """单只当日分时资金流（每分钟累计）。返回 `parse_minute()` 的形状。"""
    def _load():
        resp, _host = _fetch(
            "minute", "/api/qt/stock/fflow/kline/get",
            {"lmt": 0, "klt": 1, "secid": secid, "fields1": MINUTE_FIELDS1,
             "fields2": MINUTE_FIELDS2, "ut": UT},
            accept=lambda r: bool(parse_minute(r)["points"]))
        m = parse_minute(resp)
        if not m["points"]:
            raise EmFlowError("分时资金流为空: %s" % secid)
        return m

    return _cached(("minute", secid), TTL["minute"], _load)


def day_flow(secid, days=10):
    """单只近 N 日日线资金流（升序）。"""
    n = max(1, min(int(days or 10), 120))

    def _load():
        resp, _host = _fetch(
            "day", "/api/qt/stock/fflow/daykline/get",
            {"lmt": n, "klt": 101, "secid": secid, "fields1": MINUTE_FIELDS1,
             "fields2": MINUTE_FIELDS2, "ut": UT},
            accept=lambda r: bool(parse_day(r)))
        d = parse_day(resp)
        if not d:
            raise EmFlowError("日线资金流为空: %s" % secid)
        return d

    return _cached(("day", secid, n), TTL["day"], _load)


def em_kline(secid, klt=1, lmt=1000):
    """东方财富 K 线（`kline/get`，不复权）。返回响应的 `data` 字典。

    `klines` 每行是 `"时间,开,收,高,低,量,额,..."`；`preKPrice` 是最后一根的昨收。
    `klt=1` 分钟线缓存 30s（盘中那几根会动），日线以上 60s。
    """
    klt, lmt = int(klt), int(lmt)

    def _load():
        resp, _host = _fetch(
            "kline", "/api/qt/stock/kline/get",
            {"secid": secid, "klt": klt, "fqt": 0, "lmt": lmt, "end": "20500101",
             "fields1": "f1,f2,f3,f4,f5,f6",
             "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61", "ut": UT},
            accept=lambda r: bool(((r.get("data") or {}).get("klines"))))
        return resp.get("data") or {}

    return _cached(("kline", secid, klt, lmt), 30.0 if klt == 1 else 60.0, _load)


def _batch(fn, secids):
    """并发取一批，单只失败记 None（**不抛**）。"""
    res = {}
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        futs = {ex.submit(fn, s): s for s in secids}
        for f, s in futs.items():
            try:
                res[s] = f.result()
            except Exception as e:      # 单只失败可容忍，整体够六成就行
                logger.debug("批量取数单只失败 %s: %s", s, type(e).__name__)
                res[s] = None
    return res


def _top20_lists():
    """今日主力净流入 Top20 / 流出 Top20（两边都按**主力净流入**排）。"""
    with ThreadPoolExecutor(max_workers=2) as ex:
        fi = ex.submit(ranking, "desc", TOP_N, "f62")
        fo = ex.submit(ranking, "asc", TOP_N, "f62")
        return fi.result()["items"], fo.result()["items"]


def _pack_top20(ins, outs, res):
    """把「流入榜 + 流出榜 + 各自的分时」打成一个响应（个股与板块共用）。

    ⚠️ 开盘前后各标的的分钟数据是**陆续**滚到新交易日的：只保留
    **覆盖标的最多**的那一天（并列取较晚），否则会出现"20 只里只画出 3 根"
    （参考项目踩过）。成功不足六成即判整体失败。
    """
    items = ins + outs
    dates = Counter(m["date"] for m in res.values() if m and m["points"])
    if not dates:
        raise EmFlowError("Top20 分时全部取数失败")
    best = max(dates, key=lambda d: (dates[d], d))
    ok = sum(1 for m in res.values() if m and m["points"] and m["date"] == best)
    if ok < MIN_OK_RATIO * len(items):
        raise EmFlowError("Top20 分时取数不足六成（%d/%d）" % (ok, len(items)))

    def pack(rows):
        out = []
        for x in rows:
            m = res.get(x["secid"])
            if not m or not m["points"] or m["date"] != best:
                continue
            out.append({"code": x["code"], "name": x["name"], "dash": x["dash"],
                        "date": best, "net": x["main_net"],
                        "points": [[p["time"], p["main"]] for p in m["points"]]})
        return out

    return {"date": best, "inflow": pack(ins), "outflow": pack(outs),
            "ok_count": ok, "expected": len(items), "fetched_at": int(time.time())}


def top20_flow():
    """Top20 流入/流出个股的**当日分时主力净流入曲线**。

    返回 `{date, inflow, outflow, ok_count, expected, fetched_at}`，
    `inflow[i] = {code, name, dash, date, net, points: [[时间, 累计主力净额], ...]}`。
    """
    def _load():
        ins, outs = _top20_lists()
        res = _batch(minute_flow, [x["secid"] for x in ins + outs])
        return _pack_top20(ins, outs, res)

    return _cached("top20", TTL["top20"], _load)


# ============================================================
# 行业 / 概念板块（2026-12-12）
# ============================================================
# 东财板块：行业 `m:90+t:2`、概念 `m:90+t:3`；板块的 secid 是 `90.BKxxxx`。
BOARD_FS = {"industry": "m:90+t:2", "concept": "m:90+t:3"}

# 行业板块收敛到**东财/申万二级**（与全市场热力图 f100 完全同一套，128 个）。
# `m:90+t:2` 全量 495 个板块混了申万一/二/三级（例如「银行」与「银行Ⅱ」成分完全相同，
# 同属一/二级），Top20 会同时出现重复项，而且和热力图分组对不上。
# 名单 = 2026-12-24 热力图 f100 出现的 128 个二级行业（不含缺失行业的「其他」）。
# 名称匹配不足八成（东财改名）时自动放开过滤，避免整块空白。
INDUSTRY_L2_NAMES = frozenset([
    "IT服务Ⅱ", "一般零售", "专业工程", "专业服务", "专业连锁Ⅱ", "专用设备",
    "个护用品", "中药Ⅱ", "乘用车", "互联网电商", "休闲食品", "体育Ⅱ",
    "保险Ⅱ", "元件", "光伏设备", "光学光电子", "其他家电Ⅱ", "其他电子Ⅱ",
    "其他电源设备Ⅱ", "养殖业", "军工电子Ⅱ", "农业综合Ⅱ", "农产品加工", "农化制品",
    "冶钢原料", "出版", "动物保健Ⅱ", "包装印刷", "化妆品", "化学制品",
    "化学制药", "化学原料", "化学纤维", "医疗器械", "医疗服务", "医疗美容",
    "医药商业", "半导体", "厨卫电器", "商用车", "地面兵装Ⅱ", "基础建设",
    "塑料", "多元金融", "家居用品", "家电零部件Ⅱ", "小家电", "小金属",
    "工业金属", "工程咨询服务Ⅱ", "工程机械", "广告营销", "影视院线", "房地产开发",
    "房地产服务", "房屋建设Ⅱ", "摩托车及其他", "教育", "数字媒体", "文娱用品",
    "旅游及景区", "旅游零售Ⅱ", "普钢", "服装家纺", "林业Ⅱ", "橡胶",
    "水泥", "汽车服务", "汽车零部件", "油服工程", "油气开采Ⅱ", "消费电子",
    "渔业", "游戏Ⅱ", "炼化及贸易", "焦炭Ⅱ", "煤炭开采", "照明设备Ⅱ",
    "燃气Ⅱ", "物流", "特钢Ⅱ", "环保设备Ⅱ", "环境治理", "玻璃玻纤",
    "生物制品", "电力", "电子化学品Ⅱ", "电机Ⅱ", "电池", "电网设备",
    "电视广播Ⅱ", "白色家电", "白酒Ⅱ", "种植业", "纺织制造", "综合Ⅱ",
    "能源金属", "自动化设备", "航天装备Ⅱ", "航海装备Ⅱ", "航空机场", "航空装备Ⅱ",
    "航运港口", "装修建材", "装修装饰Ⅱ", "计算机设备", "证券Ⅱ", "调味发酵品Ⅱ",
    "贵金属", "贸易Ⅱ", "轨交设备Ⅱ", "软件开发", "通信服务", "通信设备",
    "通用设备", "造纸", "酒店餐饮", "金属新材料", "铁路公路", "银行Ⅱ",
    "非白酒", "非金属材料Ⅱ", "风电设备", "食品加工", "饮料乳品", "饰品",
    "饲料", "黑色家电",
])


def _l2_industry_filter(items):
    """行业板块只留申万二级；匹配不足八成时整体放开（兜底，不返回空）。"""
    items = list(items or [])
    if not items or not INDUSTRY_L2_NAMES:
        return items
    hit = [x for x in items if (x.get("name") or "") in INDUSTRY_L2_NAMES]
    if len(hit) < max(10, int(len(INDUSTRY_L2_NAMES) * 0.8)):
        logger.warning("行业二级名单匹配不足（%d/%d），暂不按二级过滤",
                       len(hit), len(INDUSTRY_L2_NAMES))
        return items
    return hit


def parse_boards(resp):
    """板块排行（`clist/get`）响应 → 列表。字段与 `parse_ranking` 相同，
    但代码是 `BKxxxx`、secid 是 `90.BKxxxx`。空 / 坏输入返回 `[]`。"""
    out = []
    data = resp.get("data") if isinstance(resp, dict) else None
    diff = data.get("diff") if isinstance(data, dict) else None
    if not isinstance(diff, (list, tuple)):
        return out
    for x in diff:
        if not isinstance(x, dict):
            continue
        code = str(x.get("f12") or "").strip().upper()
        if not (len(code) == 6 and code.startswith("BK")):
            continue
        it = {"code": code, "name": str(x.get("f14") or "").strip(),
              "secid": "90." + code, "dash": code}
        for k, f in _RANK_FIELDS.items():
            it[k] = _num(x.get(f))
        out.append(it)
    return out


def board_ranking(kind, order="desc", n=20, sort="f62"):
    """行业 / 概念板块主力资金排行。返回 `{items, total, ts, host}`。

    `kind` = `industry`（行业）/ `concept`（概念）；其余语义同 `ranking()`。
    """
    if kind not in BOARD_FS:
        raise ValueError("kind 仅支持 %s" % sorted(BOARD_FS))
    if sort not in SORT_FIELDS:
        raise ValueError("sort 仅支持 %s" % sorted(SORT_FIELDS))
    n = max(1, min(int(n or 20), MAX_N))
    po = 0 if order == "asc" else 1

    def _load():
        if kind == "industry":
            # 行业：先取全量二级行业（128 个，分页按代码稳定排序），再本地按 sort 排序。
            all_items = _cached(("board_universe", kind), TTL["ranking"],
                                lambda: board_universe(kind))
            items = list(all_items)
            key = {f: k for k, f in _RANK_FIELDS.items()}.get(sort, sort)
            have = [x for x in items if x.get(key) is not None]
            miss = [x for x in items if x.get(key) is None]
            have.sort(key=lambda x: x[key], reverse=(order == "desc"))
            items = have + miss
            ts = max([(it.get("ts") or 0) for it in items] or [0])
            return {"items": items[:n], "total": len(items), "ts": ts,
                    "host": "universe"}
        resp, host = _fetch(
            "quote", "/api/qt/clist/get",
            {"pn": 1, "pz": n, "po": po, "np": 1, "fltt": 2, "invt": 2,
             "fid": sort, "fs": BOARD_FS[kind], "fields": RANK_FIELDS, "ut": UT},
            accept=lambda r: bool(parse_boards(r)))
        items = parse_boards(resp)
        total = int((resp.get("data") or {}).get("total") or 0)
        ts = max([(it.get("ts") or 0) for it in items] or [0])
        return {"items": items, "total": total, "ts": ts, "host": host}

    return _cached(("board", kind, order, n, sort), TTL["ranking"], _load)


def top20_board_flow(kind):
    """行业 / 概念板块 Top20 流入/流出的**当日分时主力净流入曲线**。

    形状与 `top20_flow()` 相同（`dash` 字段对板块无意义，等于代码）。
    """
    if kind not in BOARD_FS:
        raise ValueError("kind 仅支持 %s" % sorted(BOARD_FS))

    def _load():
        with ThreadPoolExecutor(max_workers=2) as ex:
            fi = ex.submit(board_ranking, kind, "desc", TOP_N, "f62")
            fo = ex.submit(board_ranking, kind, "asc", TOP_N, "f62")
            ins, outs = fi.result()["items"], fo.result()["items"]
        res = _batch(minute_flow, [x["secid"] for x in ins + outs])
        return _pack_top20(ins, outs, res)

    return _cached(("top20_board", kind), TTL["top20"], _load)


def top20_multi():
    """今日 Top20 的近 3 / 5 / 10 日**累计**主力净流入。

    返回 `{day3: {inflow, outflow}, day5: ..., day10: ..., fetched_at}`，
    每只 `{code, name, dash, net, today, days}` —— `days` 是**实际有数据的天数**
    （某天没进榜就没记录，不会被当成 0 充数）。
    """
    def _load():
        ins, outs = _top20_lists()
        items = ins + outs
        res = _batch(lambda s: day_flow(s, 10), [x["secid"] for x in items])
        out = {"fetched_at": int(time.time())}
        for n, key in ((3, "day3"), (5, "day5"), (10, "day10")):
            def pack(rows, n=n):
                lst = []
                for x in rows:
                    days = res.get(x["secid"]) or []
                    tot, cnt = sum_last_days(days, n)
                    lst.append({"code": x["code"], "name": x["name"], "dash": x["dash"],
                                "net": tot, "today": x["main_net"], "days": cnt})
                return lst
            out[key] = {"inflow": pack(ins), "outflow": pack(outs)}
        return out

    return _cached("multi", TTL["multi"], _load)


# 搜索结果里**不**是 A 股的类型（secid 前缀 + 名称双重把关）
_NOT_A_SHARE = ("港", "基金", "债", "指数", "期货", "期权", "B股", "回购", "权证")


def search(q, count=10):
    """全市场搜索（代码 / 拼音；中文名由上层用本地榜单兜底）。

    返回 `[{code, name, secid, dash}]`，**只保留 A 股**。
    """
    q = (q or "").strip()
    if not q:
        return []

    def _load():
        url = "https://%s/api/suggest/get?%s" % (
            SEARCH_HOST, urllib.parse.urlencode(
                {"input": q, "type": 14, "token": SEARCH_TOKEN,
                 "count": max(1, min(int(count or 10), 20))}))
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            resp = json.loads(r.read().decode("utf-8", "replace"))
        rows = ((resp.get("QuotationCodeTable") or {}).get("Data")) or []
        out, seen = [], set()
        for x in rows:
            if not isinstance(x, dict):
                continue
            code = str(x.get("Code") or "").strip()
            secid = str(x.get("QuoteID") or "").strip()
            kind = str(x.get("SecurityTypeName") or "")
            if not (len(code) == 6 and code.isdigit()):
                continue
            if secid not in ("0." + code, "1." + code):
                continue          # 港股/基金的 QuoteID 前缀不是 0/1
            if any(t in kind for t in _NOT_A_SHARE):
                continue
            if code in seen:
                continue
            seen.add(code)
            out.append({"code": code, "name": str(x.get("Name") or "").strip(),
                        "secid": secid_of(code), "dash": dash_code(code)})
        return out

    try:
        return _cached(("search", q, int(count or 10)), 30.0, _load)
    except (urllib.error.URLError, OSError, ValueError) as e:
        logger.warning("东财搜索失败: %s", type(e).__name__)
        return []


# ============================================================
# 行业 / 概念板块多周期（2026-12-13）
# ============================================================
# 与个股多周期的区别：这里**每个周期单独排名**（按该周期累计净流入），
# 而不是拿今日 Top20 去算 N 日累计。因此需要全市场板块的日线资金流。
#
# 上游 `fflow/daykline/get` 最多只给 **120 个交易日**（lmt=180/300/500 实测
# 都只回 120 条，end 参数也无效）。180 日用本地归档补：
#   logs/em_board_archive/YYYY-MM-DD.json = {BKxxxx: 当日主力净额}
# 每天收盘后构建时追加一篇，并把上游 120 天一起回填；约 60 个交易日后
# 归档 + 上游并集达到 180 天，180 日榜自动出现。
#
# 快照只读：前端 `GET /api/em/board-multi` 不触发全量重建（约 1072 个板块、
# 1 分钟上游请求），由计划任务 / 手动构建脚本在收盘后生成。

BOARD_MULTI_PERIODS = (3, 5, 10, 30, 60, 120, 180)
BOARD_MULTI_TOP_N = 20
BOARD_MULTI_MIN_RATIO = 0.9      # 板块日线取数成功不足九成 → 整体失败，保留旧快照
ARCHIVE_KEEP_DAYS = 260          # 归档保留的交易日文件数（180 + 余量）
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ARCHIVE_DIR = os.path.join(BASE_DIR, "logs", "em_board_archive")
SNAPSHOT_FILE = os.path.join(BASE_DIR, "logs", "em_board_multi.json")
# 板块名单（代码 → 名称，行业 / 概念分开）：归档里只有代码，分不出行业和概念，
# 所以每次构建快照时顺手落盘一份，给「每日净额连续曲线」用
BOARD_UNIVERSE_FILE = os.path.join(BASE_DIR, "logs", "em_board_universe.json")


def board_universe(kind):
    """某类板块的**全量**列表（行业 / 概念）。

    `clist/get` 每页最多 100 条（实测 pz=500 也只回 100），必须按 total 分页。
    返回 `parse_boards()` 的条目，按代码去重。分页按板块代码（fid=f12）排序：
    盘中资金变动不会让板块跨页漂移，分页不重不漏。
    行业（`kind="industry"`）只保留**东财/申万二级 128 个行业**（与热力图 f100 同一套）。
    """
    if kind not in BOARD_FS:
        raise ValueError("kind 仅支持 %s" % sorted(BOARD_FS))
    out = {}
    total = None
    page = 1
    while page <= 20:
        try:
            resp, _host = _fetch(
                "quote", "/api/qt/clist/get",
                {"pn": page, "pz": 100, "po": 1, "np": 1, "fltt": 2, "invt": 2,
                 "fid": "f12", "fs": BOARD_FS[kind], "fields": RANK_FIELDS, "ut": UT},
                accept=lambda r: bool(parse_boards(r)))
        except EmFlowError:
            if out:
                break
            raise
        data = resp.get("data") or {}
        if total is None:
            total = int(data.get("total") or 0)
        items = parse_boards(resp)
        for it in items:
            out[it["code"]] = it
        if not items or len(out) >= total:
            break
        page += 1
    out = list(out.values())
    if kind == "industry":
        out = _l2_industry_filter(out)
    return out


def _load_board_archive(keep_days=ARCHIVE_KEEP_DAYS):
    """读本地归档 → `{code: {YYYY-MM-DD: 主力净额}}`。

    坏文件 / 坏值跳过，**绝不抛异常**（归档只是补历史，坏了不能拖垮构建）。
    """
    out = {}
    if not os.path.isdir(ARCHIVE_DIR):
        return out
    names = sorted(n for n in os.listdir(ARCHIVE_DIR)
                   if len(n) == 15 and n.endswith(".json"))
    for name in names[-max(1, int(keep_days)):]:
        try:
            with open(os.path.join(ARCHIVE_DIR, name), encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        day = name[:10]
        for code, v in data.items():
            try:
                out.setdefault(str(code), {})[day] = float(v)
            except (TypeError, ValueError):
                pass
    return out


def _write_json_atomic(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _prune_board_archive():
    try:
        names = sorted(n for n in os.listdir(ARCHIVE_DIR)
                       if len(n) == 15 and n.endswith(".json"))
        for name in names[:-ARCHIVE_KEEP_DAYS]:
            try:
                os.remove(os.path.join(ARCHIVE_DIR, name))
            except OSError:
                pass
    except OSError:
        pass


def _save_board_archive(data_date, rows, prune=True):
    """把某交易日的主力净额并入归档（同一天重跑以本次为准）。"""
    if not rows:
        return
    path = os.path.join(ARCHIVE_DIR, data_date + ".json")
    data = {}
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                old = json.load(f)
            if isinstance(old, dict):
                data.update(old)
        except (OSError, ValueError):
            pass
    for code, v in rows.items():
        if v is not None:
            data[code] = float(v)
    _write_json_atomic(path, data)
    if prune:
        _prune_board_archive()


def _board_series(days, archived):
    """上游 120 天 + 归档并集 → 按日期升序的 `[(date, main), ...]`。

    同一天以上游为准（归档是历史兜底，上游是权威源）。
    """
    merged = dict(archived or {})
    for it in days or []:
        d, v = it.get("date"), it.get("main")
        if d and v is not None:
            merged[d] = v
    return [(d, merged[d]) for d in sorted(merged)][-ARCHIVE_KEEP_DAYS:]


def rank_board_period(boards, n, top_n=BOARD_MULTI_TOP_N):
    """某周期内按「近 N 日累计主力净流入」排名。

    `boards` 每项 `{code, name, dash, series: [(date, main), ...]}`。
    **只让覆盖满 N 天的板块参与**——否则新板块用 30 天数据去跟 120 天比，
    长周期榜会失真。返回 `{inflow, outflow, qualified}`；两个榜单各取前 top_n。
    """
    n = int(n)
    qualified = []
    for b in boards:
        ser = b.get("series") or []
        if len(ser) < n:
            continue
        sel = ser[-n:]
        qualified.append({
            "code": b["code"], "name": b["name"], "dash": b.get("dash") or b["code"],
            "net": sum(v for _d, v in sel), "today": ser[-1][1], "days": len(sel),
        })
    inflow = sorted(qualified, key=lambda x: x["net"], reverse=True)[:top_n]
    outflow = sorted(qualified, key=lambda x: x["net"])[:top_n]
    return {"inflow": inflow, "outflow": outflow, "qualified": len(qualified)}


def build_board_multi():
    """构建并落盘板块多周期快照（收盘后跑，约 1~3 分钟）。

    返回快照 dict。上游失败 / 成功率不足 → 抛 `EmFlowError`，**旧快照不动**。
    """
    started = time.time()
    archive = _load_board_archive()
    kind_data = {}
    kind_dates = {}
    counts = {}
    max_days = 0
    # 本次拉到的**全部 120 天**都要回填归档（不是只写今天）——
    # 只有这样，60 个交易日后归档里最老的 60 天才会滚出上游窗口，
    # 与上游 120 天拼成完整的 180 天。只写当天的话要等 180 个交易日。
    daily_rows = {}
    uni_map = {}

    for kind in ("industry", "concept"):
        universe = board_universe(kind)
        if not universe:
            raise EmFlowError("板块列表为空: %s" % kind)
        uni_map[kind] = {x["code"]: x["name"] for x in universe}
        res = _batch(lambda s: day_flow(s, 120), [x["secid"] for x in universe])
        boards = []
        date_counter = Counter()
        for x in universe:
            days = res.get(x["secid"])
            if not days:
                continue
            date_counter[days[-1]["date"]] += 1
            for it in days:
                d, v = it.get("date"), it.get("main")
                if d and v is not None:
                    daily_rows.setdefault(d, {})[x["code"]] = v
            boards.append({
                "code": x["code"], "name": x["name"], "dash": x["code"],
                "series": _board_series(days, archive.get(x["code"])),
            })
        if len(boards) < BOARD_MULTI_MIN_RATIO * len(universe):
            raise EmFlowError("板块日线取数不足九成（%s: %d/%d）"
                              % (kind, len(boards), len(universe)))
        data_date = date_counter.most_common(1)[0][0]
        periods = {n: rank_board_period(boards, n) for n in BOARD_MULTI_PERIODS}
        kind_data[kind] = periods
        kind_dates[kind] = data_date
        counts[kind] = len(universe)
        for b in boards:
            max_days = max(max_days, len(b["series"]))

    for d, rows in daily_rows.items():
        _save_board_archive(d, rows, prune=False)
    _prune_board_archive()

    # 180 日门槛：两类板块都必须有至少 2×Top20 个完整覆盖的板块才上线，
    # 否则宁可不出这一栏（数字不可比）。
    need = 2 * BOARD_MULTI_TOP_N
    has180 = all(kind_data[k][180]["qualified"] >= need for k in kind_data)
    periods = [n for n in BOARD_MULTI_PERIODS if n != 180 or has180]

    snapshot = {
        "data_date": max(kind_dates.values()),
        "dates": kind_dates,
        "built_at": int(time.time()),
        "periods": periods,
        "max_days": max_days,
        "has180": has180,
        "counts": counts,
        "elapsed_sec": round(time.time() - started, 1),
    }
    for kind, periods_data in kind_data.items():
        snapshot[kind] = {"d%d" % n: periods_data[n] for n in periods}
    _write_json_atomic(SNAPSHOT_FILE, snapshot)
    # 板块名单：归档（logs/em_board_archive）里只有代码，名称与行业/概念归类靠这份名单
    _write_json_atomic(BOARD_UNIVERSE_FILE, {
        "updated": int(time.time()),
        "data_date": snapshot["data_date"],
        "industry": uni_map.get("industry", {}),
        "concept": uni_map.get("concept", {}),
    })
    logger.info("板块多周期快照完成: %s，周期 %s，用时 %.1fs",
                snapshot["data_date"], periods, snapshot["elapsed_sec"])
    return snapshot


def load_board_multi_snapshot():
    """读已生成的快照；没有 / 损坏 → None。"""
    try:
        with open(SNAPSHOT_FILE, encoding="utf-8") as f:
            snap = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(snap, dict) or not snap.get("periods"):
        return None
    return snap


def load_board_universe():
    """读板块名单（代码 → 名称，行业 / 概念分开）；没有 / 损坏 → None。"""
    try:
        with open(BOARD_UNIVERSE_FILE, encoding="utf-8") as f:
            uni = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(uni, dict) or not uni.get("industry") or not uni.get("concept"):
        return None
    return uni


_daily_cache = {"sig": None, "data": None}


def board_daily_series(days=160):
    """最近 `days` 个交易日的板块**当日**主力净额（本地归档，只读，不走上游）。

    返回 `{"dates": [...], "industry": [{code, name, values}], "concept": [...], "updated": ...}`。
    `values[i]` 是该板块在 `dates[i]` 当日的主力净额（元，取整）；当天没有数据就是 `None`（前端断线）。
    按文件 mtime 缓存 —— 归档每天只追加一篇，重算只在收盘后发生一次。
    """
    global _daily_cache
    uni = load_board_universe()
    if not uni:
        raise EmFlowError("板块名单尚未生成（收盘后构建快照时自动落盘）")
    try:
        names = sorted(n for n in os.listdir(ARCHIVE_DIR)
                       if len(n) == 15 and n.endswith(".json"))
    except OSError:
        raise EmFlowError("板块日线归档目录不存在")
    if not names:
        raise EmFlowError("板块日线归档为空")
    sig = tuple((n, os.path.getmtime(os.path.join(ARCHIVE_DIR, n))) for n in names) + \
          (os.path.getmtime(BOARD_UNIVERSE_FILE),)
    if _daily_cache["sig"] == sig and _daily_cache["data"]:
        return _daily_cache["data"]
    # 名单总数：用来剔除"几乎没板块"的无效日（归档里 2026-03 ~ 04 有 31 天每天只有 1 个板块，
    # 是早先留下的残缺文件；上游只给 120 天，补不回来）
    uni_total = sum(len(uni.get(k) or {}) for k in ("industry", "concept"))
    floor = max(50, int(uni_total * 0.3))
    daily, dates = [], []
    for n in names:
        try:
            with open(os.path.join(ARCHIVE_DIR, n), encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, ValueError):
            d = {}
        if not isinstance(d, dict) or len(d) < floor:
            continue
        daily.append(d)
        dates.append(n[:10])
    daily, dates = daily[-max(1, int(days)):], dates[-max(1, int(days)):]
    if not dates:
        raise EmFlowError("板块日线归档里没有有效的交易日")
    out = {"dates": dates, "updated": uni.get("updated") or 0,
           "industry": [], "concept": []}
    for kind in ("industry", "concept"):
        for code, name in (uni.get(kind) or {}).items():
            if kind == "industry" and INDUSTRY_L2_NAMES and (name or "") not in INDUSTRY_L2_NAMES:
                continue
            vals = []
            for d in daily:
                v = d.get(code)
                try:
                    vals.append(None if v is None else int(round(float(v))))
                except (TypeError, ValueError):
                    vals.append(None)
            if any(v is not None for v in vals):
                out[kind].append({"code": code, "name": name or code, "values": vals})
        # 按 Day0（最新一天）的每日净额从大到小排 —— 图例与曲线的顺序都跟着它（2026-12-19 用户要求）；
        # Day0 没有数据的排最后，同数按名称
        out[kind].sort(key=lambda b: (b["values"][-1] is None, -(b["values"][-1] or 0), b["name"]))
    # 每个板块一个固定颜色（按名字分配：同名永远同色、换日期不变；行业与概念共用色值池、互不撞色值）。
    # 分配算法在 sector_map（纯函数、不读文件、不碰 TQ）；色相避开红绿两个涨跌语义色。
    import sector_map
    used = {}
    for kind in ("industry", "concept"):
        cmap = sector_map.assign_colors([b["name"] for b in out[kind]], used)
        for b in out[kind]:
            b["color"] = cmap.get(b["name"], "")
    _daily_cache = {"sig": sig, "data": out}
    return out


def stock_daily_series(codes, days=120):
    """多只 A 股近 N 个交易日的**当日**主力净额（东方财富日线资金流，按只取、带 TTL 缓存）。

    返回 `{"dates": [...], "stocks": [{code, values, color}], "skipped": [code, ...]}`：
    - `dates` 是所有标的日期的并集（升序）；`values[i]` 是该标的在 `dates[i]` 当日的主力净额
      （元，取整），当天没有数据就是 `None`
    - 颜色按**代码**分配（`sector_map.assign_colors`，同一组代码永远同一张颜色表）
    - 港股 / 加密货币等非 6 位 A 股代码没有主力资金数据，进 `skipped`；单只取数失败也进 `skipped`
    - 按 Day0（最新一天）的每日净额从大到小排
    """
    want, seen, skipped = [], set(), []
    for c in codes or []:
        s = str(c or "").strip()
        if not s or s in seen:
            continue
        seen.add(s)
        try:
            want.append((s, secid_of(s)))
        except ValueError:
            skipped.append(s)
    if not want:
        raise EmFlowError("没有可取数的 A 股代码")
    res = _batch(lambda sid: day_flow(sid, days), [sid for _c, sid in want])
    series, dates = {}, set()
    for code, sid in want:
        d = res.get(sid)
        if not d:
            skipped.append(code)
            continue
        m = {}
        for it in d:
            dt, v = it.get("date"), it.get("main")
            if dt and v is not None:
                m[dt] = v
        if not m:
            skipped.append(code)
            continue
        series[code] = m
        dates.update(m.keys())
    dates = sorted(dates)
    import sector_map
    cmap = sector_map.assign_colors(sorted(series.keys()))
    stocks = []
    for code, m in series.items():
        vals = []
        for dt in dates:
            v = m.get(dt)
            try:
                vals.append(None if v is None else int(round(float(v))))
            except (TypeError, ValueError):
                vals.append(None)
        stocks.append({"code": code, "values": vals, "color": cmap.get(code, "")})
    stocks.sort(key=lambda b: (b["values"][-1] is None, -(b["values"][-1] or 0), b["code"]))
    return {"dates": dates, "stocks": stocks, "skipped": skipped}
