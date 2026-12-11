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
# 晚间净值窗口（2026-12-09）：场外基金的当日净值当晚才公布，
# 收盘窗口 15:40 结束后没人再跑 → 提醒永远不触发。
# 延到次日凌晨 05:00（跨零点），且**只在有场外基金标的时**启用。
EVENING_START = (15, 40)
EVENING_END = (5, 0)

CHUNK = 10                  # 每批持 TQ 锁处理多少只（批间释放让路）
QUOTE_SLEEP = 0.05          # 逐只之间喘口气
CHUNK_GAP = 0.3             # 批间让行，看板拉数有机会插进来

WEEK_COUNT = 120            # 周线根数（KDJ 预热只需 ~15 根，120 够用且不拖慢）
DAY_COUNT = 60              # 日线根数（ZAFYesterday 缺失时算昨日涨幅用）
# 自定义指标（5点检查 / 知砖型图短期）绑定的 K 线根数。
# ⚠️ **绝不能用 10**（2026-12-10 实测）：通达信指标在绑定窗口内计算，
#    窗口太短时依赖历史的指标会被窗口边界影响 —— 688836 用 count=10 算出
#    砖 OUTPUT3=0（不触发），用 count=30/60/120 算出 =1（**红变绿应触发**），
#    即 count=10 会漏报。取 120 与图表口径一致，指标已收敛。
CUSTOM_IND_COUNT = 120
# 加密货币：夜间静默窗口（北京时间），只影响**飞书推送**，网页 toast 照常
QUIET_START = (23, 0)
QUIET_END = (8, 0)
# 加密货币砖型图的预热根数（本地算，SMA 要有足够历史才收敛）
CRYPTO_WARMUP = 300


def _now():
    return datetime.now(BJ_TZ).replace(tzinfo=None)


def _is_hk(code):
    return (code or "").upper().endswith(".HK")


def _is_crypto(code):
    """是不是加密货币（目前只有 `BTCUSDT`）。"""
    return (code or "").strip().upper() == "BTCUSDT"


def _in_quiet_hours(t):
    """夜间静默窗口：北京时间 23:00 → 次日 08:00（2026-12-11 用户定的）。

    只影响**加密货币的飞书推送** —— 7×24 交易，凌晨也会触发提醒，
    但不该把人吵醒。网页 toast 照常记录。
    """
    return (t >= dtime(*QUIET_START)) or (t < dtime(*QUIET_END))


def _should_push_feishu(code, now):
    """这条提醒要不要推飞书。股票/港股/基金恒为 True；加密货币在静默时段不推。"""
    return not (_is_crypto(code) and _in_quiet_hours(now.time()))


def _supported_types(code, types):
    """本标的实际会评估的提醒类型。

    通用规则：只保留**有判定器**的类型。
    加密货币额外排除 **S1** —— 它依赖通达信公式「5点检查」，仓库里只有
    输出名、没有源码，本地算不了；砖型图则用 `brick_calc` 本地算（见 `_fetch_crypto`）。
    """
    out = [t for t in (types or []) if t in DETECTORS]
    if _is_crypto(code):
        out = [t for t in out if t != "s1"]
    return out


def _fetch_crypto(code):
    """加密货币的提醒上下文（币安镜像，**不占 TQ**）。

    返回 `{"live_bar": True, "quote", "day", "week", "brick_o3"}`：
      · `live_bar=True` —— 日线末根**已经是今天这根**（7×24 没有休市），
        判定器不要再按北京日期补"实时根"（见 `_det_gain_sum`）。
      · `brick_o3` —— 「知砖型图短期」OUTPUT3（1=绿 / 0=红），**本地算**：
        取 300 根日线做 SMA 预热，再截尾到 `CUSTOM_IND_COUNT`。
      · 没有 `s1_o3` —— S1 是通达信公式，本地算不了。
    """
    ctx = {"live_bar": True, "quote": None, "day": [], "week": [],
           "brick_o3": []}
    try:
        import crypto_source
    except Exception as e:
        logger.warning("[remind] crypto_source 不可用: %s", type(e).__name__)
        return ctx
    try:
        ctx["quote"] = crypto_source.quote(code)
    except Exception as e:
        logger.debug("[remind] %s 现价失败: %s", code, type(e).__name__)
    full = []
    try:
        full = crypto_source.daily_bars(code, CRYPTO_WARMUP) or []
    except Exception as e:
        logger.debug("[remind] %s 日线失败: %s", code, type(e).__name__)
    ctx["day"] = full[-DAY_COUNT:]
    try:
        ctx["week"] = crypto_source.weekly_bars(code, WEEK_COUNT) or []
    except Exception as e:
        logger.debug("[remind] %s 周线失败: %s", code, type(e).__name__)
    if full:
        try:
            import brick_calc
            r = brick_calc.calc_brick(full)
            ctx["brick_o3"] = list((r.get("绿砖") or []))[-CUSTOM_IND_COUNT:]
        except Exception as e:
            logger.debug("[remind] %s 砖型图失败: %s", code, type(e).__name__)
    return ctx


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
# ⚠️ **2026-12-09 大改：脱离通达信，走外部源。**
#
# 原来用 TQ 的 `get_more_info` + `get_market_data`，实测两个问题：
#   ① `get_more_info` 在本机 **level-1 客户端根本不下发**（返回空）
#      → 涨幅类规则**从来没生效过**；
#   ② `get_market_data` 要抢 TQ 锁，而 `acquire_tq(priority=False)` 是
#      **非阻塞**的 → 看板主拉数一忙就整轮跳过（日志里满屏「TQ 忙，本轮让路」）。
#
# 现在改成：
#   · **实时现价/昨收** → 腾讯 + 新浪多源快照（HTTP，无锁，0.25 秒）
#   · **日线/周线**     → akshare（HTTP，有 5 分钟缓存）
# 好处：提醒不再和看板抢 TQ、不受通达信客户端数据陈旧影响。

def _fetch_quotes(codes, stop_event):
    """实时现价 + 昨收（多源快照）。返回 `{code: {price, pre_close} | None}`。"""
    import watchlist_search as _ws
    out = {}
    for i in range(0, len(codes), CHUNK):
        if stop_event is not None and stop_event.is_set():
            break
        chunk = codes[i:i + CHUNK]
        try:
            res = _ws._tx_quotes(chunk) or {}
            if not res:
                res = _ws._sina_a_quotes(chunk) or {}
            if not res:
                res = _ws._sina_hk_quotes(chunk) or {}
        except Exception as e:
            logger.warning("[remind] 取快照失败: %s", type(e).__name__)
            res = {}
        for c in chunk:
            r = res.get(c)
            out[c] = {"price": (r or {}).get("price"),
                      "pre_close": (r or {}).get("pre_close")} if r else None
        time.sleep(QUOTE_SLEEP)
    return out, False


def _fetch_bars(codes, period, count):
    """批量取 K 线（akshare，**不占 TQ**）。返回 `{code: bars|None}`。"""
    if not codes:
        return {}
    import watchlist_search as _ws
    out = {}
    for c in codes:
        try:
            if period == "1w":
                b = _ws.weekly_bars(c, count)
            else:
                b = _ws.daily_bars(c, count)
            out[c] = b or None
        except Exception as e:
            logger.debug("[remind] %s 取 %s 线失败: %s", c, period, type(e).__name__)
            out[c] = None
    return out


def _fund_nav(code):
    """场外基金最新净值（走 watchlist_search 的缓存版本）。"""
    try:
        import watchlist_search as _ws
        return _ws.fund_nav(code)
    except Exception as e:
        logger.debug("[remind] 取场外基金 %s 净值失败: %s", code, type(e).__name__)
        return None


def _fetch_custom_indicators(codes, stop_event=None):
    """用 TQ 算自定义指标（S1 用「5点检查」、砖用「知砖型图短期」）。

    返回 `{code: {"s1": OUTPUT3序列|None, "brick": OUTPUT3序列|None}}`。

    ⚠️ **必须走 TQ** —— 这两个公式在通达信客户端公式库里，没有别的数据源。
    用 `acquire_tq(priority=False)` **非阻塞**拿锁：拿不到就返回空 dict，
    本轮跳过（决不硬等，否则看板主拉数一忙就整轮卡住）。
    ⚠️ 只对 A 股/ETF 调用（港股/场外基金拿不到这两个公式）。
    """
    if not codes:
        return {}
    try:
        import tdx_client
    except Exception:
        logger.debug("[remind] tdx_client 不可用，跳过自定义指标")
        return {}
    if not tdx_client.acquire_tq(priority=False):
        logger.info("[remind] TQ 忙，跳过 5点检查/知砖型图短期 取数")
        return {}
    out = {}
    try:
        for c in codes:
            if stop_event is not None and stop_event.is_set():
                break
            rec = {}
            try:
                five = tdx_client.get_custom_indicator(
                    "5点检查", c, period="1d", count=CUSTOM_IND_COUNT,
                    # ⚠️ **前复权(1)**：信号判定要看「收盘价升」这类**跨日比较**，
                    # 不复权在除权日会假跳空 → 把涨误判成跌。
                    # （画图类调用反过来要用 0，见 tdx_client.get_custom_indicator）
                    dividend_type=1)
                rec["s1"] = (five or {}).get("OUTPUT3")
            except Exception as e:
                logger.debug("[remind] %s 5点检查失败: %s", c, type(e).__name__)
            try:
                brick = tdx_client.get_custom_indicator(
                    "知砖型图短期", c, period="1d", count=CUSTOM_IND_COUNT,
                    dividend_type=1)   # 同上：信号判定用前复权
                rec["brick"] = (brick or {}).get("OUTPUT3")
            except Exception as e:
                logger.debug("[remind] %s 知砖型图短期失败: %s", c, type(e).__name__)
            out[c] = rec
            time.sleep(0.02)
    finally:
        tdx_client.release_tq()
    return out


def _fetch_hk(code):
    """港股日线（akshare，**不占 TQ**）。返回 `(day_bars, week_bars)` 或 `(None, None)。

    ⚠️ 2026-12-09：改成复用 `watchlist_search.daily_bars/weekly_bars`
    （那边已修好港股 symbol 是**裸 5 位**的坑）。
    """
    try:
        import watchlist_search as _ws
        day = _ws.daily_bars(code, DAY_COUNT) or None
        week = _ws.weekly_bars(code, WEEK_COUNT) or None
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
    """单日涨幅 > 5% 或连续两日涨幅加和 > 5%。

    ⚠️ **2026-12-09 改成用日线自己算**（原来用 TQ 的 `ZAF`/`ZAFYesterday`
    —— 但本机 level-1 客户端**根本不下发**这两个字段，实测返回空，
    所以这条规则**从来没生效过**）。

    计算：
      今日涨幅 = (最近收盘 / 前一收盘 - 1) * 100
      昨日涨幅 = (前一收盘 / 再前一收盘 - 1) * 100

    **盘中**日线末根是昨天 → 用**实时价**把「今天这根」拼上去再算，
    这样盘中也能算当日涨幅（不然要等收盘）。

    ⚠️ **场外基金**：当日净值当晚才公布，盘中拿到的还是昨天的。
    `nav_date != 今天` → 直接不评估（等净值更新）。
    """
    nav_date = ctx.get("nav_date")
    if nav_date:
        today = _now().strftime("%Y-%m-%d")
        if nav_date != today:
            return None, None

    day = list(ctx.get("day") or [])
    price = ctx.get("price")
    today = _now().strftime("%Y-%m-%d")
    # ⚠️ `live_bar`（加密货币）：日线末根**已经是今天这根**（UTC 日，
    #    7×24 没有休市），不能再按北京日期补一根 —— 00:00~08:00 北京时间
    #    UTC 日期还是"昨天"，补了会拿实时价跟今天这根的收盘比，涨幅失真。
    if price and not ctx.get("live_bar") \
            and (not day or day[-1].get("date") != today):
        # 盘中：日线末根还是昨天 → 用实时价拼出「今天这根」
        prev_close = _num(day[-1].get("close")) if day else None
        if prev_close:
            day = day + [{"date": today, "close": price,
                          "open": prev_close, "high": None, "low": None,
                          "volume": 0.0}]
    if len(day) < 3:
        return None, None
    c0 = _num(day[-1].get("close"))
    c1 = _num(day[-2].get("close"))
    c2 = _num(day[-3].get("close"))
    if not (c0 and c1 and c2):
        return None, None
    zaf = (c0 / c1 - 1.0) * 100.0
    yest = (c1 / c2 - 1.0) * 100.0
    return remind_calc.gain_hit(zaf, yest)


def _det_kdj_j(ctx):
    """周K 的 KDJ(9,3,3) 的 J ≤ 13。

    ⚠️ **场外基金**：净值当晚才公布，盘中算出来的 J 是**昨天的净值**算的，
    等净值更新后 J 会变 → 可能误触发。所以同样要 **nav_date == 今天** 才评估。

    ⚠️ **场外基金的 K 线是我们自己构造的**（通达信不给 —— 2026-12-09 复测：
    `get_market_data` 7 种代码格式全 0 根、`formula_zb` 无输出、
    `refresh_kline` 也不落盘；客户端把基金数据写到 `T0002\ds_cache\*.dfz`，
    TQ 压根不认那个目录）。构造口径见 `watchlist_search._ak_fund_nav_bars`：
      **open = high = low = close = 当日净值**，volume = 0
    —— 场外基金没有开/高/低，通达信画的日K 就是一条横线。

    ⚠️ **口径必须与通达信一致，否则 J 对不上**（2026-12-09 实测，005561）：
       通达信周K 面板   K=68.896  D=76.439  J=53.811
       净值直聚周(现在)  K=68.8962 D=76.4387 J=53.8112  ✅ 逐位一致
       带昨收的老口径    K=68.97   D=76.68   J=53.56     ❌ 偏了
    老口径把「昨收」塞进 open，周K 的 HHV/LLV 会把**上一周的净值**也圈进来 → RSV 失真。
    """
    nav_date = ctx.get("nav_date")
    if nav_date:
        if nav_date != _now().strftime("%Y-%m-%d"):
            return None, None
    return remind_calc.kdj_j_hit(ctx.get("week") or [])


def _det_loss_to_profit(ctx):
    """**浮亏转盈**：现价从低于持仓成本涨到高于成本。

    判定返回「当前是否处于浮盈状态」（现价 ≥ 成本）——
    边沿机制（False→True）自动识别出"从亏变盈"的那一刻。
    和 `profit_to_loss` 互补，各自独立的 edge key，互不干扰。

    ⚠️ **没有持仓（qty=0）或成本=0 → 不评估**（返回 None）：
       cost=0 时 `price >= 0` 恒成立 → 会误报"浮亏转盈"。
    """
    price = ctx.get("price")
    cost = ctx.get("cost")
    if price is None or not cost or cost <= 0:
        return None, None
    return (price >= cost), "现价 %.3f / 成本 %.3f" % (price, cost)


def _det_profit_to_loss(ctx):
    """**浮盈转亏**：现价从高于持仓成本跌到低于成本。

    判定返回「当前是否处于浮亏状态」（现价 < 成本）。
    边界：现价**等于**成本算浮盈（不亏），所以这里的 `<` 是严格的。
    """
    price = ctx.get("price")
    cost = ctx.get("cost")
    if price is None or not cost or cost <= 0:
        return None, None
    return (price < cost), "现价 %.3f / 成本 %.3f" % (price, cost)


def _det_s1(ctx):
    """S1（第一卖点）= 「5点检查」的无巨量阴(OUTPUT3) == 0。

    ⚠️ 命名键「无巨量阴」恒为 0（DRAWTEXT 锚点），**不能用** —— 必须用 OUTPUT3。
    """
    return remind_calc.s1_hit(ctx.get("s1_o3") or [])


def _det_brick_g2r(ctx):
    """绿砖变红砖：知砖型图短期 OUTPUT3 前=1(绿) → 本=0(红)。"""
    return remind_calc.brick_hit(ctx.get("brick_o3") or [], "g2r")


def _det_brick_r2g(ctx):
    """红砖变绿砖：知砖型图短期 OUTPUT3 前=0(红) → 本=1(绿)。"""
    return remind_calc.brick_hit(ctx.get("brick_o3") or [], "r2g")


DETECTORS = {
    "gain_sum": _det_gain_sum,
    "kdj_j": _det_kdj_j,
    "loss_to_profit": _det_loss_to_profit,
    "profit_to_loss": _det_profit_to_loss,
    "s1": _det_s1,
    "brick_g2r": _det_brick_g2r,
    "brick_r2g": _det_brick_r2g,
}


def _up_for(remind_type, ctx):
    """toast / 卡片的方向（红涨绿跌）。KDJ 没有方向 → None。

    ⚠️ `gain_sum` 的方向要从**日线**算（判定器已改成用日线，
    quote 里没有 ZAF 了 —— 那是 TQ 的字段，本机 level-1 客户端不下发）。
    """
    if remind_type == "gain_sum":
        day = ctx.get("day") or []
        if len(day) >= 2:
            c0 = _num(day[-1].get("close"))
            c1 = _num(day[-2].get("close"))
            if c0 and c1:
                return c0 >= c1
        return None
    if remind_type == "loss_to_profit":
        return True          # 变盈利 = 红
    if remind_type == "profit_to_loss":
        return False         # 变亏损 = 绿
    if remind_type == "brick_g2r":
        return True          # 绿砖变红砖 = 红
    if remind_type in ("brick_r2g", "s1"):
        return False         # 红变绿 / 卖点 = 绿
    return None


# ============================================================
# 一轮
# ============================================================

def _should_run(now, has_fund=False, has_crypto=False):
    """该跑这一轮吗？

    三个窗口：
      ① **盘中**（9:30-11:30 / 13:00-15:00）—— 每 5 分钟
      ② **收盘确认**（15:05-15:40）—— 用收盘数据定案
      ③ **晚间净值窗口**（15:40-次日 05:00）—— **仅当有场外基金标的时**

    ③ 是为什么（2026-12-09 用户要求「场外基金等当天净值更新后再触发」）：
      场外基金的**当日净值当晚才公布**（实测 akshare 18:20 已有当日净值，
      但 15:00 收盘时还是昨天的）。收盘窗口 15:40 就结束了，
      净值 20:00 出来后没人再跑 → 提醒永远不触发。
      ⇒ 有场外基金时把窗口延到次日凌晨。

      纯 A 股/港股的自选**不跑**晚间窗口（没有新数据，纯浪费）。

    ⚠️ `has_crypto=True` → **恒为 True**（7×24 交易，没有休市）。
      但这只说明"本轮有东西要评估"：`tick()` 里股票类仍然单独按
      `_should_run(now, has_fund)` 的窗口走，非交易时段**不碰 TQ**。
    """
    if has_crypto:
        return True
    try:
        import alert_monitor
        if not alert_monitor.is_trading_day(now):
            # ⚠️ 晚间窗口**不要求是交易日** —— 净值可能凌晨才更新，
            #    而且周五晚间的净值是周五的（周五是交易日 ✓）
            #    但周六凌晨跑也没意义（净值不会变）。这里放宽：只要有场外基金就跑。
            if not (has_fund and _in_evening_window(now.time())):
                return False
        else:
            if alert_monitor.in_trading_hours(now):
                return True
    except Exception as e:
        logger.warning("[remind] 交易时段判断不可用: %s", type(e).__name__)
        return False
    t = now.time()
    if dtime(*CLOSE_START) <= t < dtime(*CLOSE_END):
        return True
    if has_fund and _in_evening_window(t):
        return True
    return False


def _in_evening_window(t):
    """晚间净值窗口：15:40 → 次日 05:00（跨零点）"""
    return (t >= dtime(*EVENING_START)) or (t < dtime(*EVENING_END))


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
        # 加密货币夜间静默（北京时间 23:00–08:00）：不推飞书，事件照常写
        _quiet = not _should_push_feishu(it["code"], _now())
        if feishu_push is not None and not _quiet:
            try:
                pushed = bool(feishu_push.notify_reminder(
                    it["name"], meta.get("label") or it["type"], it["detail"]))
            except Exception as e:
                logger.warning("[remind] 飞书推送异常: %s", type(e).__name__)
        if not pushed:
            logger.info("[remind] 提醒未入队飞书%s: %s %s",
                        "（夜间静默）" if _quiet else "", it["code"], it["type"])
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
    try:
        import watchlist_store
        items = (watchlist_store.load().get("items") or [])
    except Exception as e:
        # 自选读不了（损坏等）→ **本轮完全不动状态**，避免把 edge 清成假值
        logger.error("[remind] 自选读取失败，本轮不动状态: %s", type(e).__name__)
        return 0

    active = []
    cost_by_code = {}
    has_fund = False
    has_crypto = False
    for it in items:
        code = it.get("code")
        types = [t for t in (it.get("remind") or []) if t]
        if not code or not types:
            continue
        # 只保留**有判定器**的类型 —— 待定类型直接跳过，连 edge 都不碰。
        # 加密货币额外排除 S1（通达信公式，本地算不了）。
        types = _supported_types(code, types)
        if types:
            active.append((code, it.get("name") or code, types))
            # 持仓成本（移动加权平均）—— 浮盈浮亏判定要用
            cost_by_code[code] = it.get("cost")
            if _is_fund(code):
                has_fund = True
            if _is_crypto(code):
                has_crypto = True
    if not active:
        return 0

    # ⚠️ 必须在**读自选之后**判：晚间净值窗口依赖"有没有场外基金标的"。
    #    股票类照旧按窗口走；加密货币 7×24 —— 非交易时段也评估它
    #    （但那时**不碰 TQ**：A 股/港股/基金整批跳过）。
    market_active = _should_run(now, has_fund=has_fund)
    if not market_active and not has_crypto:
        return 0

    # 场外基金（.OT）走净值单独一支（见下面的 ctx 组装）——
    # 它们没有盘中价格，浮盈浮亏要等**当天净值更新**后才评估。
    a_codes = [c for c, _, _ in active
               if not _is_hk(c) and not _is_fund(c) and not _is_crypto(c)]
    need_week = any("kdj_j" in ts for c, _, ts in active
                    if not _is_hk(c) and not _is_fund(c) and not _is_crypto(c))
    # S1 / 砖 需要通达信自定义指标（「5点检查」/「知砖型图短期」）——走 TQ
    need_custom = any(
        t in ("s1", "brick_g2r", "brick_r2g")
        for c, _, ts in active
        if not _is_hk(c) and not _is_fund(c) and not _is_crypto(c)
        for t in ts)

    ctx = {}
    if a_codes and market_active:
        quotes, partial = _fetch_quotes(a_codes, stop_event)
        for c in a_codes:
            ctx.setdefault(c, {})["quote"] = quotes.get(c)
        # 周线 / 日线各一次（akshare，HTTP，无 TQ 锁）
        week = _fetch_bars(a_codes, "1w", WEEK_COUNT) if need_week else {}
        day = _fetch_bars(a_codes, "1d", DAY_COUNT)
        for c in a_codes:
            ctx[c]["week"] = week.get(c)
            ctx[c]["day"] = day.get(c)
        if partial:
            logger.info("[remind] 本轮取数被让路中断，已取 %d/%d",
                        len(quotes), len(a_codes))
        # S1 / 砖：TQ 自定义指标（只在有标的勾了这三类时才取）
        if need_custom:
            inds = _fetch_custom_indicators(a_codes, stop_event)
            for c in a_codes:
                r = inds.get(c) or {}
                ctx[c]["s1_o3"] = r.get("s1")
                ctx[c]["brick_o3"] = r.get("brick")

    for code, name, types in active:
        if _is_crypto(code):
            # 加密货币：币安镜像，7×24，不占 TQ
            ctx[code] = _fetch_crypto(code)
        elif not market_active:
            continue            # 非交易时段：股票类本轮不评估
        elif _is_hk(code):
            day_bars, week_bars = _fetch_hk(code)
            ctx[code] = {"quote": _hk_quote_from_bars(day_bars),
                         "day": day_bars, "week": week_bars}
        elif _is_fund(code):
            # 场外基金（2026-12-09 用户要求「等当天净值更新后再触发」）：
            #   · 用**净值**当现价
            #   · **只有净值日期 == 今天才评估** —— 当日净值当晚（20:00 后）
            #     才公布，盘中拿到的还是上一交易日的，用它跟成本比会误报。
            # 所以这里 price 只在「净值是今天的」时才给，否则留 None →
            # 判定器返回 None（不评估）→ edge 保持原值，等净值更新后再判。
            nav = _fund_nav(code)
            day_bars = _fetch_bars([code], "1d", DAY_COUNT).get(code) or []
            week_bars = _fetch_bars([code], "1w", WEEK_COUNT).get(code) or []
            today = _now().strftime("%Y-%m-%d")
            is_today = bool(nav) and nav.get("nav_date") == today
            ctx[code] = {"quote": None,
                         "day": day_bars, "week": week_bars,
                         "nav_date": (nav or {}).get("nav_date"),
                         "price": (nav or {}).get("price") if is_today else None}

    # **现价 + 成本**（2026-12-09）：浮盈浮亏判定要用
    #   · 现价 → 实时快照（腾讯/新浪），盘中能捕捉"穿越成本"的时刻
    #   · 成本 → watchlist_store 的移动加权平均成本
    for code, name, types in active:
        c = ctx.get(code) or {}
        q = c.get("quote") or {}
        price = q.get("price")
        if price is None:
            # 快照没拿到 → 用日线末根收盘价兜底（收盘后就是收盘价）
            day = c.get("day") or []
            if day:
                price = _num(day[-1].get("close"))
        c["price"] = price
        c["cost"] = _num(cost_by_code.get(code))
        ctx[code] = c

    import remind_state
    state = remind_state.load_state()
    fired = []
    changed = False

    for code, name, types in active:
        if code not in ctx:
            continue            # 本轮没取数（非交易时段的股票类）→ 连 edge 都不碰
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
