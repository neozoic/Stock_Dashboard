"""
自选提醒 —— 取数 + 循环 + 推送
================================

三层分工里的**最上层**（`remind_calc` 纯算 / `remind_state` 状态 / 本模块 IO）。

## 导入无副作用（硬约束）

顶层**只** import `logging` / `os` / `threading` / `time` / `datetime` / `remind_calc`。
`tdx_client` / `alert_monitor` / `feishu_push` / `watchlist_store` / `akshare`
**全部在函数内延迟 import** —— `tools/smoke_test.py` 硬禁止 import
`stock_dashboard` / `tdx_client`（模块导入会 init+close 一个通达信 TQ 槽位，
4 个烧光就再也起不来）。

## TQ 槽位纪律（最容易翻车的地方）

槽位现状：mode 0 = 用户手动（**绝不能碰**）/ 1 = 看板 / **2 已烧掉** / 3 = 选股。
看板回退链 `(1, 2)` 实际只剩 1。

所以本模块：
* **绝不自己 `tq.initialize`**、绝不 import `tools/selection/tq_formula.py`；
* 只调 `tdx_client.*`（复用看板那条 mode 1 连接）；
* 取数前后 `acquire_tq(priority=False)` / `release_tq()` ——
  `priority=False` 是**非阻塞**：拿不到立刻返回 False，本轮**整批跳过**，
  绝不硬等（`TQ_BUSY_LOCK` 注释里 2026-11-23 那次 keepalive 误判重启就是这么来的）。
* **绝不碰 `market_flow_cache_get/put`** —— 那是 alert_monitor 的全市场缓存，
  形状必须一致，混进自选的 3 字段数据会污染它。

## 两条规则要的数据

| 规则 | A 股/ETF | 港股 |
|---|---|---|
| `gain_sum` | `get_more_info(code, ["ZAF","ZAFYesterday","Now"])` | akshare 日线自己算两个涨幅 |
| `kdj_j` | `get_minute_bars(codes, "1w", 120, dividend_type="front")` | akshare 日线 → `aggregate_by_period("week")` |

⚠️ **周线必须显式传 `dividend_type="front"`** —— `/api/stock/chart` 没传，
默认 `"none"` 不复权，跨除权日 KDJ 会跳变。（注意 TQ 用字符串 `"front"`，
akshare 才是 `"qfq"` —— 两套 API 的复权参数名不一样。）

## 一轮的流程

```
交易日？      否 → 什么都不做（连状态文件都不碰）
该跑吗？      盘中(9:30-11:30/13:00-15:00) 或 收盘窗口(15:05-15:40)
读自选        损坏 → 什么都不做（不动状态）
取数          acquire_tq 拿不到 → 整轮跳过
逐个判定      ok is None → edge 保持原值（铁律）
save_state    **先落盘**
dispatch      再推飞书 + 写事件流（web toast 读它）
```

⚠️ **先落盘再推**：推送失败不回滚。`notify_*` 的返回值只代表**入队成功**，
队列满会静默丢弃 —— 根本无从判断「送达」，回滚只会让状态文件多一次无意义写。
"""

import logging
import os
import threading
import time
from datetime import datetime, timezone, timedelta
from datetime import time as dtime

import remind_calc

__all__ = ["loop", "tick", "DETECTORS", "INTERVAL_SEC",
           "CLOSE_START", "CLOSE_END", "CHUNK"]

logger = logging.getLogger("remind_engine")

# 本机时区是美东 —— A 股相关时间一律用北京时间
BJ_TZ = timezone(timedelta(hours=8))

INTERVAL_SEC = 300          # 盘中每 5 分钟一轮
# 收盘确认窗口。15:05 起（A股 15:00 收盘 + 5 分钟缓冲）到 15:40。
# ⚠️ 不能只跑一次 15:05：TDX 日线是**盘后才下载**的
#    （tools/selection/tq_formula.py 的 last_bar_date 注释：「15:30 跑选股很可能还停在 T-1」），
#    所以窗口拉宽到 15:40，让 15:30 之后的那几轮能用上真正定格的日线。
CLOSE_START = (15, 5)
CLOSE_END = (15, 40)

CHUNK = 10                  # 每批持 TQ 锁处理多少只（批间释放让路）
QUOTE_SLEEP = 0.05          # 逐只之间喘口气
CHUNK_GAP = 0.3             # 批间让行，看板拉数有机会插进来

WEEK_COUNT = 120            # 周线根数（KDJ 预热只需 ~15 根，120 够用且不拖慢）
DAY_COUNT = 60              # 日线根数（ZAFYesterday 缺失时算昨日涨幅用）


def _now():
    return datetime.now(BJ_TZ).replace(tzinfo=None)


def _is_hk(code):
    return (code or "").upper().endswith(".HK")


def _is_fund(code):
    """是不是场外基金（6 位数字，可能带 .OT 后缀）。

    ⚠️ 场外基金**不参与 TQ 取数**：
      * `get_more_info` 认不了 .OT（DLL 报 "codestr error:005561.OT"）
      * 它们本来也没有盘中价格（只有每日净值），涨幅类提醒对它们不适用
    """
    c = (code or "").strip().upper()
    if c.endswith(".OT"):
        c = c[:-3]
    return len(c) == 6 and c.isdigit()


def _num(x):
    """转 float，失败返回 None（与 remind_calc.num_or_none 同语义）"""
    return remind_calc.num_or_none(x)


def _norm_bars(raw):
    """通达信 K 线 dict -> `[{date, open, high, low, close, volume}]`。

    ⚠️ 这是 `stock_dashboard._normalize_bars` 的**副本**（不能 import stock_dashboard）。
    两处逻辑必须保持一致，改动时同步。
    """
    if not raw:
        return []
    ts = raw.get("timestamps") or []
    o = raw.get("Open") or []
    h = raw.get("High") or []
    l = raw.get("Low") or []
    c = raw.get("Close") or []
    v = raw.get("Volume") or []
    out = []
    for i, t in enumerate(ts):
        out.append({
            "date": str(t)[:10],
            "open": _num(o[i] if i < len(o) else None),
            "high": _num(h[i] if i < len(h) else None),
            "low": _num(l[i] if i < len(l) else None),
            "close": _num(c[i] if i < len(c) else None),
            "volume": _num(v[i] if i < len(v) else None),
        })
    return out


# ============================================================
# 取数
# ============================================================

def _fetch_quotes(codes, stop_event):
    """A 股/ETF 逐只取 `ZAF` / `ZAFYesterday` / `Now`。返回 `{code: dict|None}`。

    **不用 `batch_get_more_info`** —— 它默认 `field_list=None`（拉全量 ~22 字段）
    而且会走 `_normalize_flow` 再写共享的 `market_flow_cache`；
    我们只要 3 个字段，也不该污染那个缓存。

    分批持锁（每批 CHUNK 只），批间释放让路。拿不到锁就**整轮到此为止**。
    """
    import tdx_client
    out = {}
    for i in range(0, len(codes), CHUNK):
        if stop_event is not None and stop_event.is_set():
            break
        if not tdx_client.acquire_tq(priority=False):
            logger.info("[remind] TQ 忙，本轮让路（已完成 %d/%d）", i, len(codes))
            return out, True          # True = 本轮未取全
        try:
            for code in codes[i:i + CHUNK]:
                # ⚠️ **场外基金（.OT）不能走 TQ 的 get_more_info** ——
                #    DLL 直接报 "codestr error:005561.OT"（2026-12-07 实测）。
                #    TQ 只认 get_market_data 的 .OT 格式，不认 get_more_info。
                #    场外基金本来也没有盘中价格（只有每日净值），
                #    涨幅规则对它们不适用 —— 直接跳过，不评估。
                if _is_fund(code):
                    out[code] = None
                    continue
                try:
                    out[code] = tdx_client.get_more_info(
                        code, remind_calc.QUOTE_FIELDS) or None
                except Exception as e:
                    logger.debug("[remind] get_more_info(%s) 失败: %s",
                                 code, type(e).__name__)
                    out[code] = None
                time.sleep(QUOTE_SLEEP)
        finally:
            tdx_client.release_tq()
            time.sleep(CHUNK_GAP)
    return out, False


def _fetch_bars(codes, period, count):
    """批量取 K 线。返回 `{code: bars|None}`；整批失败返回 `{}`。"""
    if not codes:
        return {}
    import tdx_client
    if not tdx_client.acquire_tq(priority=False):
        logger.info("[remind] TQ 忙，跳过 %s K 线取数", period)
        return {}
    try:
        raw = tdx_client.get_minute_bars(
            codes, period=period, count=count, dividend_type="front")
    except Exception as e:
        logger.warning("[remind] get_minute_bars(%s) 异常: %s", period, type(e).__name__)
        raw = None
    finally:
        tdx_client.release_tq()
        time.sleep(CHUNK_GAP)
    if not raw:
        return {}
    return {c: (_norm_bars(raw.get(c)) or None) for c in codes}


def _fetch_hk(code):
    """港股日线（akshare，**不占 TQ**）。返回 `(day_bars, week_bars)` 或 `(None, None)`。"""
    try:
        import akshare as ak
    except Exception:
        return None, None
    try:
        sym = (code or "").split(".")[0]
        df = ak.stock_hk_daily(symbol=sym, adjust="qfq")
        if df is None or not len(df):
            return None, None
        tail = df.tail(DAY_COUNT * 3)
        bars = []
        for _, row in tail.iterrows():
            bars.append({
                "date": str(row.get("date"))[:10],
                "open": _num(row.get("open")),
                "high": _num(row.get("high")),
                "low": _num(row.get("low")),
                "close": _num(row.get("close")),
                "volume": _num(row.get("volume")),
            })
        if not bars:
            return None, None
        day = bars[-DAY_COUNT:]
        week = remind_calc.aggregate_by_period(bars, "week")[-WEEK_COUNT:]
        return day, week
    except Exception as e:
        logger.debug("[remind] 港股 %s 取数失败: %s", code, type(e).__name__)
        return None, None


def _hk_quote_from_bars(day):
    """港股没有 TQ 的 ZAF → 用复权日线算当日/昨日涨幅（百分数）。"""
    if not day or len(day) < 3:
        return None
    try:
        c0 = _num(day[-1].get("close"))
        c1 = _num(day[-2].get("close"))
        c2 = _num(day[-3].get("close"))
    except (AttributeError, TypeError):
        return None
    if not c0 or not c1 or not c2:
        return None
    return {"ZAF": (c0 / c1 - 1.0) * 100.0,
            "ZAFYesterday": (c1 / c2 - 1.0) * 100.0,
            "Now": c0}


# ============================================================
# 判定器
# ============================================================
# ⚠️ **只有已实现的类型注册在这里**。`s1` / `brick_g2r` / `brick_r2g`
#    故意不注册 → 引擎查不到就当不评估（ok=None），永不触发。
#    条件补上后只需在这里加一行，存储和 UI 都不用动。

def _det_gain_sum(ctx):
    q = ctx.get("quote") or {}
    zaf = q.get("ZAF")
    yest = q.get("ZAFYesterday")
    if yest is None:
        # ZAFYesterday 可能没被 TQ 下发 → 用复权日线算昨日涨幅
        day = ctx.get("day") or []
        if len(day) >= 3:
            c1 = _num(day[-2].get("close"))
            c2 = _num(day[-3].get("close"))
            if c1 and c2:
                yest = (c1 / c2 - 1.0) * 100.0
    return remind_calc.gain_hit(zaf, yest)


def _det_kdj_j(ctx):
    return remind_calc.kdj_j_hit(ctx.get("week") or [])


DETECTORS = {
    "gain_sum": _det_gain_sum,
    "kdj_j": _det_kdj_j,
}


def _up_for(remind_type, ctx):
    """toast / 卡片的方向（红涨绿跌）。KDJ 没有方向 → None。"""
    if remind_type != "gain_sum":
        return None
    z = _num((ctx.get("quote") or {}).get("ZAF"))
    return None if z is None else (z >= 0)


# ============================================================
# 一轮
# ============================================================

def _should_run(now):
    """盘中每 5 分钟 + 收盘确认窗口。"""
    try:
        import alert_monitor
        if not alert_monitor.is_trading_day(now):
            return False
        if alert_monitor.in_trading_hours(now):
            return True
    except Exception as e:
        logger.warning("[remind] 交易时段判断不可用: %s", type(e).__name__)
        return False
    t = now.time()
    return dtime(*CLOSE_START) <= t < dtime(*CLOSE_END)


def _dispatch(fired):
    """推飞书 + 写事件流（web toast 读它）。**不抛** —— 推送失败不影响状态。"""
    if not fired:
        return
    try:
        import feishu_push
    except Exception:
        feishu_push = None
    events = []
    for it in fired:
        meta = remind_calc.remind_meta(it["type"]) or {}
        pushed = False
        if feishu_push is not None:
            try:
                pushed = bool(feishu_push.notify_reminder(
                    it["name"], meta.get("label") or it["type"], it["detail"]))
            except Exception as e:
                logger.warning("[remind] 飞书推送异常: %s", type(e).__name__)
        if not pushed:
            logger.info("[remind] 提醒未入队飞书: %s %s", it["code"], it["type"])
        events.append({
            "code": it["code"], "name": it["name"], "type": it["type"],
            "title": meta.get("label") or it["type"],
            "detail": it["detail"] or "", "up": it.get("up"),
            "feishu": pushed,
        })
    try:
        import remind_state
        remind_state.append_events(events)
    except Exception as e:
        logger.warning("[remind] 写事件流失败: %s", type(e).__name__)


def tick(stop_event=None):
    """跑一轮。返回本次触发的提醒条数。"""
    now = _now()
    if not _should_run(now):
        return 0

    try:
        import watchlist_store
        items = (watchlist_store.load().get("items") or [])
    except Exception as e:
        # 自选读不了（损坏等）→ **本轮完全不动状态**，避免把 edge 清成假值
        logger.error("[remind] 自选读取失败，本轮不动状态: %s", type(e).__name__)
        return 0

    active = []
    for it in items:
        code = it.get("code")
        types = [t for t in (it.get("remind") or []) if t]
        if not code or not types:
            continue
        # 只保留**有判定器**的类型 —— 待定类型直接跳过，连 edge 都不碰
        types = [t for t in types if t in DETECTORS]
        if types:
            active.append((code, it.get("name") or code, types))
    if not active:
        return 0

    # ⚠️ **场外基金（.OT）整类排除在 TQ 取数之外**：
    #   - `get_more_info` 认不了 .OT（DLL 报 "codestr error:005561.OT"）
    #   - 它们没有盘中价格（只有每日净值），涨幅类提醒对它们天然不适用
    #   混进去只会每次都报错，还白占一个 TQ 批次。
    a_codes = [c for c, _, _ in active if not _is_hk(c) and not _is_fund(c)]
    need_week = any("kdj_j" in ts for _, _, ts in active
                    if not _is_hk(_) and not _is_fund(_))

    ctx = {}
    if a_codes:
        quotes, partial = _fetch_quotes(a_codes, stop_event)
        for c in a_codes:
            ctx.setdefault(c, {})["quote"] = quotes.get(c)
        # 周线 / 日线各一次批量调用（拿不到锁就整类跳过）
        week = _fetch_bars(a_codes, "1w", WEEK_COUNT) if need_week else {}
        day = _fetch_bars(a_codes, "1d", DAY_COUNT)
        for c in a_codes:
            ctx[c]["week"] = week.get(c)
            ctx[c]["day"] = day.get(c)
        if partial:
            logger.info("[remind] 本轮取数被让路中断，已取 %d/%d",
                        len(quotes), len(a_codes))

    for code, name, types in active:
        if _is_hk(code):
            day_bars, week_bars = _fetch_hk(code)
            ctx[code] = {"quote": _hk_quote_from_bars(day_bars),
                         "day": day_bars, "week": week_bars}
        elif _is_fund(code):
            # 场外基金：只有净值，没有盘中价格 → 所有规则都不评估（ok=None）
            ctx[code] = {"quote": None, "day": None, "week": None}

    import remind_state
    state = remind_state.load_state()
    fired = []
    changed = False

    for code, name, types in active:
        c = ctx.get(code) or {}
        for rtype in types:
            try:
                ok, detail = DETECTORS[rtype](c)
            except Exception as e:
                logger.warning("[remind] %s %s 判定异常: %s", code, rtype,
                               type(e).__name__)
                ok, detail = None, None
            key = remind_state.edge_key(code, rtype)
            hit, ch = remind_state.apply_edge(state, key, ok)
            changed = changed or ch
            if hit:
                fired.append({"code": code, "name": name, "type": rtype,
                              "detail": detail, "up": _up_for(rtype, c)})

    if changed or fired:
        remind_state.save_state(state)     # ⚠️ 先落盘，再推

    _dispatch(fired)
    if fired:
        print("[remind] %s 触发 %d 条: %s" % (
            now.strftime("%H:%M:%S"), len(fired),
            ", ".join("%s/%s" % (f["code"], f["type"]) for f in fired)), flush=True)
    return len(fired)


def loop(interval=INTERVAL_SEC, stop_event=None):
    """定时线程。与 `oamv_push.loop` / `daily_snapshot_loop` 同一套写法：
    用 `stop_event.wait` 而不是 `sleep`，这样 `stop_event.set()` 能立刻唤醒它。
    """
    print("[remind] started, interval=%ds" % interval, flush=True)
    if stop_event is None:
        stop_event = threading.Event()
    if stop_event.wait(timeout=30):          # 启动延迟，可被立即唤醒
        return
    while not stop_event.is_set():
        try:
            tick(stop_event)
        except Exception as e:
            logger.warning("[remind] error: %s", e)
            print("[remind] error: %s" % e, flush=True)
        if stop_event.wait(timeout=interval):
            break
    print("[remind] stopped", flush=True)
