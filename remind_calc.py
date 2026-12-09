"""
自选提醒 —— 纯计算部分
========================

**只放纯函数**：不 import tdx_client / stock_dashboard / feishu_push / akshare，
不读文件、不起线程、不发请求。`tools/smoke_test.py` 的硬约束是
「绝不能 import stock_dashboard / tdx_client」（会烧 TQ 槽位），本模块必须能安全 import。

模块分工（三层，刻意拆开以便独立 revert）：

| 模块 | 职责 | 副作用 |
|---|---|---|
| `remind_calc.py`（本文件） | 类型元数据 + 指标算法 + 规则判定 | **零** |
| `remind_state.py` | 边沿状态机 + 事件流读写 | 只碰自己的 logs/*.json |
| `remind_engine.py` | 取数 + 循环 + 推送 | 函数内延迟 import tdx_client 等 |

提醒类型
--------
| type | 含义 | 状态 |
|---|---|---|
| `gain_sum` | 单日涨幅 > 5%，或连续两日涨幅加和 > 5% | ✅ 已实现 |
| `kdj_j` | 周K线 KDJ(9,3,3) 的 J ≤ 13 | ✅ 已实现 |
| `s1` | S1 信号 | ⏸ 条件待补充（永不触发） |
| `brick_g2r` | 绿砖变红砖 | ⏸ 条件待补充（永不触发） |
| `brick_r2g` | 红砖变绿砖 | ⏸ 条件待补充（永不触发） |

「待补充」的类型**故意不进 `remind_engine.DETECTORS`** —— 引擎查不到实现就当不满足，
所以勾了也不会触发；条件补上后只需注册一个判定函数，存储和 UI 都不用动。

口径约定
--------
* **涨幅用 TQ 的 `ZAF` / `ZAFYesterday`**，不用 K 线 close 算。
  TQ 自己按**除权参考价**算涨跌幅，天然免疫除权日跳变；而 `/api/stock/chart`
  走 `dividend_type="none"`（不复权）、新浪兜底走 `adjust="qfq"`，两种口径混用。
  另有一个更实际的理由：TDX 日线是**盘后才下载**的（`tools/selection/tq_formula.py`
  的 `last_bar_date` 注释：「15:30 跑选股很可能还停在 T-1」），
  15:05 的收盘轮若用 bars 算涨幅，会静默用到昨天的数据。
* **KDJ 必须与 `drawer.js:calcKDJ` 逐值一致** —— 种子 50、从 bars[0] 起不丢预热期、
  `hi === lo` 时 RSV 取 50、输出 `r2()` 两位小数。
  `tools/reminder_test.py` 用 Node 跑前端实现生成 golden 值做对拍。
* **取不到数据 ≠ 条件不满足** —— 判定函数返回 `None` 时，状态机的 `edge` 保持原值。
  误把「取不到」当成「不满足」会在下一轮造出假边沿 → 误报。
"""

import math
from datetime import date as _date

__all__ = [
    "REMIND_TYPES", "REMIND_TYPE_IDS", "REMIND_READY_IDS", "remind_meta",
    "GAIN_THRESHOLD_PCT", "KDJ_J_THRESHOLD", "KDJ_N", "KDJ_M1", "KDJ_M2",
    "KDJ_MIN_BARS", "QUOTE_FIELDS",
    "num_or_none", "js_round2", "tdx_sma", "kdj", "gain_hit", "kdj_j_hit",
    "s1_hit", "brick_hit",
    "period_key", "aggregate_by_period",
]

# ============================================================
# 提醒类型元数据（前后端共用同一份）
# ============================================================
# ready=False 的类型：UI 可勾选、存储支持，但引擎不注册判定函数 → 永不触发。

REMIND_TYPES = [
    {"type": "gain_sum", "label": "涨幅加和 > 5%", "short": "涨",
     "title": "单日涨幅 > 5%，或连续两日涨幅加和 > 5%", "ready": True},
    {"type": "kdj_j", "label": "周 KDJ J ≤ 13", "short": "K",
     "title": "周K线 KDJ(9,3,3) 的 J 值 ≤ 13", "ready": True},
    # 浮盈/浮亏（2026-12-09 新增）：靠**边沿机制**实现 ——
    # 「浮亏转盈」判定返回"当前是否浮盈"，「浮盈转亏」返回"当前是否浮亏"，
    # 两者互补且各自独立的 edge key，于是 False→True 的那一瞬间就是转换点。
    {"type": "loss_to_profit", "label": "浮亏转盈", "short": "亏→盈",
     "title": "现价从低于持仓成本涨到高于成本", "ready": True},
    {"type": "profit_to_loss", "label": "浮盈转亏", "short": "盈→亏",
     "title": "现价从高于持仓成本跌到低于成本", "ready": True},
    # S1 = 第一卖点（高位放天量大阴线）。判定依据：通达信附图指标
    # 「5点检查」的 OUTPUT3（无巨量阴）== 0 —— 用户指定用它的反面。
    # ⚠️ 命名键「无巨量阴」恒为 0（DRAWTEXT 锚点），必须用 OUTPUT3，见 tdx_client 注释。
    {"type": "s1", "label": "S1 信号", "short": "S1",
     "title": "第一卖点：高位放天量大阴线（5点检查·无巨量阴 不成立）", "ready": True},
    # 砖 = 通达信附图指标「知砖型图短期」的色块。OUTPUT3=1 绿砖 / =0 红砖。
    {"type": "brick_g2r", "label": "绿砖变红砖", "short": "砖红",
     "title": "知砖型图短期：绿砖变红砖", "ready": True},
    {"type": "brick_r2g", "label": "红砖变绿砖", "short": "砖绿",
     "title": "知砖型图短期：红砖变绿砖", "ready": True},
]

# **默认勾选**的类型（2026-12-09 用户要求：所有自选标的都默认勾上这两个）
DEFAULT_REMIND_TYPES = ("loss_to_profit", "profit_to_loss")

REMIND_TYPE_IDS = [t["type"] for t in REMIND_TYPES]
REMIND_READY_IDS = [t["type"] for t in REMIND_TYPES if t["ready"]]


def remind_meta(type_id):
    """按 type 取元数据；未知类型返回 None"""
    for t in REMIND_TYPES:
        if t["type"] == type_id:
            return t
    return None


# ============================================================
# 阈值与参数
# ============================================================

GAIN_THRESHOLD_PCT = 5.0     # 涨幅阈值（百分数，5.0 = 5%），严格大于
KDJ_J_THRESHOLD = 13.0       # J 值阈值，小于等于
KDJ_N, KDJ_M1, KDJ_M2 = 9, 3, 3

# KDJ 从 seed=50 起收敛需要一段预热。bars 太少时 J 值不可靠，
# 直接判「不评估」（返回 None），别用没收敛的 J 误报。
KDJ_MIN_BARS = 30

# 取涨幅只要这三个字段（get_more_info 支持 field_list，省得拉全量 ~22 个）
QUOTE_FIELDS = ["ZAF", "ZAFYesterday", "Now"]


# ============================================================
# 数值工具
# ============================================================

def num_or_none(v):
    """转 float；None / 非数字 / NaN / Inf 一律返回 **None**。

    ⚠️ **不要复用 `alert_monitor._to_float(v, default=0.0)`** —— 它失败返回 0.0，
    正好是提醒里要避免的「缺失当 0」：一只没数据的票会被算成「涨幅 0%」，
    永远不触发但也不报错，问题被静默吞掉。
    """
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    return f


def js_round2(v):
    """复刻 JS 的 `r2()`：`Math.round(v * 100) / 100`，非有限值返回 None。

    ⚠️ **不能用 Python 的 `round()`** —— 那是银行家舍入（round-half-even），
    JS 的 `Math.round` 是 round-half-up（朝 +∞）。例：2.675 → JS 2.68 / Python 2.67。
    `math.floor(x + 0.5)` 才是 JS 的语义（2.5→3、-2.5→-2）。
    """
    if v is None or not math.isfinite(v):
        return None
    return math.floor(v * 100.0 + 0.5) / 100.0


# ============================================================
# KDJ
# ============================================================

def tdx_sma(arr, n, m=1, seed=50.0):
    """通达信口径的 `SMA(X, N, M)`：`Y = (M*X + (N-M)*Y') / N`。

    ⚠️ **不是**简单移动平均 —— `zhixing_calc.sma()` 是算术平均，不能拿来算 KDJ。
    通达信的 `SMA(X,3,1)` 展开就是 `Y = (X + 2*Y') / 3`，即前端
    `drawer.js:142` 的 `pk = (rsv + (m1 - 1) * pk) / m1`。
    """
    out = []
    y = float(seed)
    for x in arr:
        y = (m * x + (n - m) * y) / n
        out.append(y)
    return out


def kdj(bars, n=None, m1=None, m2=None):
    """KDJ(n,m1,m2)。返回 `{"K": [...], "D": [...], "J": [...]}`。

    **逐行对齐 `drawer.js:130-147` 的 `calcKDJ`**，包括：
      * 窗口 `[max(0, i-n+1), i]`，**不丢预热期**（从 bars[0] 开始）
      * 窗口内 low/high 为 null 的 bar 跳过
      * `hi` 非有限 或 `hi == lo` 时 RSV 取 50
      * K/D 种子 50
      * 输出经 `js_round2()`（= JS 的 `r2()`）

    bars 每根要有 `low` / `high` / `close`（小写，即 `_normalize_bars` 的形状）。

    ⚠️ **`close` 为 None 时按 JS 的 `null → 0` 语义处理**（不做保护）。
    这不是疏忽 —— 前端就是 `null - lo`，会算出一个巨大的负 RSV；
    `kdj()` 忠实复刻它，是为了让「提醒的 J」永远等于「图上的 J」。
    「数据无效就别评估」的判断放在 `kdj_j_hit()` 里做（返回 `None`），
    两者各司其职：`kdj()` 是端口，`kdj_j_hit()` 是闸门。
    """
    n = n or KDJ_N
    m1 = m1 or KDJ_M1
    m2 = m2 or KDJ_M2
    K, D, J = [], [], []
    pk = 50.0
    pd = 50.0
    for i in range(len(bars)):
        lo = math.inf
        hi = -math.inf
        for j in range(max(0, i - n + 1), i + 1):
            b = bars[j]
            bl = b.get("low")
            bh = b.get("high")
            if bl is not None and bl < lo:
                lo = bl
            if bh is not None and bh > hi:
                hi = bh
        # JS 的 `null - lo` 会把 null 当 0；Python 必须显式模拟
        close = bars[i].get("close")
        c = 0.0 if close is None else close
        if not math.isfinite(hi) or hi == lo:
            rsv = 50.0
        else:
            rsv = (c - lo) / (hi - lo) * 100.0
        pk = (rsv + (m1 - 1) * pk) / m1
        pd = (pk + (m2 - 1) * pd) / m2
        K.append(js_round2(pk))
        D.append(js_round2(pd))
        J.append(js_round2(3 * pk - 2 * pd))
    return {"K": K, "D": D, "J": J}


def kdj_j_hit(bars, thr=None):
    """周K线最后一根的 J ≤ thr → (bool|None, 详情文本|None)。

    返回 `None` 表示**不评估**，调用方必须把 `None` 当成「保持原状」而不是「不满足」。

    两种情况返回 `None`：
      1. bars 少于 `KDJ_MIN_BARS` —— KDJ 从 seed=50 起收敛需要预热，
         根数太少时 J 值不可靠。
      2. **任何一根 bar 缺 `close`/`low`/`high`** —— `kdj()` 忠实复刻前端，
         会把 `null` 当 0 算出垃圾值（实测 -388.72）。这里拦住，不让提醒基于垃圾触发。
         正常 TDX 数据不会缺字段，这只是防御。
    """
    thr = KDJ_J_THRESHOLD if thr is None else thr
    if not bars or len(bars) < KDJ_MIN_BARS:
        return None, None
    for b in bars:
        if not isinstance(b, dict):
            return None, None
        if b.get("close") is None or b.get("low") is None or b.get("high") is None:
            return None, None
    try:
        j = kdj(bars)["J"][-1]
    except (KeyError, IndexError, TypeError):
        return None, None
    if j is None:
        return None, None
    return (j <= thr), "周 KDJ J = %.2f" % j


# ============================================================
# 涨幅
# ============================================================

def gain_hit(zaf, zaf_yest, thr=None):
    """单日涨幅 > thr **或** 连续两日涨幅加和 > thr → (bool|None, 详情|None)。

    `zaf` / `zaf_yest` 是 TQ `get_more_info` 的 `ZAF` / `ZAFYesterday`，
    **单位是百分数**（5 = 5%，不是 0.05）—— 与 `stock_dashboard._format_stock_row`
    里直接当百分数用一致。

    任一输入拿不到 → 返回 `None`（不评估），**绝不当成 0**。
    """
    thr = GAIN_THRESHOLD_PCT if thr is None else thr
    z = num_or_none(zaf)
    y = num_or_none(zaf_yest)
    if z is None or y is None:
        return None, None
    hit = z > thr or (z + y) > thr
    return hit, "今日 %+.2f%% / 昨日 %+.2f%%" % (z, y)


# ============================================================
# S1 / 砖（通达信自定义指标）
# ============================================================
# 数据来自 `tdx_client.get_custom_indicator`：
#   5点检查      -> OUTPUT3 = 无巨量阴（1=无巨量阴，0=有巨量阴）
#   知砖型图短期 -> OUTPUT3 = 1 绿砖 / 0 红砖（含红色空心砖）
# 这两个函数只吃**序列**（纯计算），不 import tdx_client。

def s1_hit(o3_seq):
    """S1（第一卖点）= 「无巨量阴」不成立，即 5点检查·OUTPUT3 == 0。

    `o3_seq` 是 OUTPUT3 的升序序列（最新在末尾）。
    返回 (bool|None, 详情|None)；拿不到/为空 → None（不评估）。
    """
    if not o3_seq:
        return None, None
    last = o3_seq[-1]
    if last is None:
        return None, None
    v = int(round(float(last)))
    return (v == 0), "5点检查·无巨量阴=%d" % v


def brick_hit(o3_seq, want):
    """砖跳变。`o3_seq` 是「知砖型图短期」OUTPUT3 升序序列。

    want='g2r'（绿变红）：前一根=1（绿）且本根=0（红）
    want='r2g'（红变绿）：前一根=0（红）且本根=1（绿）

    返回 (bool|None, 详情|None)；序列不足 2 根 / 有 None → None（不评估）。
    """
    if not o3_seq or len(o3_seq) < 2:
        return None, None
    prev, cur = o3_seq[-2], o3_seq[-1]
    if prev is None or cur is None:
        return None, None
    p = int(round(float(prev)))
    c = int(round(float(cur)))
    if want == "g2r":
        hit = (p == 1 and c == 0)
        detail = "砖 绿→红"
    elif want == "r2g":
        hit = (p == 0 and c == 1)
        detail = "砖 红→绿"
    else:
        return None, None
    return hit, detail


# ============================================================
# 日线 -> 周/月/年（港股用）
# ============================================================
# ⚠️ 这是 `stock_dashboard._aggregate_by_period` / `_period_key` 的**副本**。
#    不能 import stock_dashboard（冒烟硬约束），所以复制一份；两处 docstring
#    互相引用，改动时必须同步。

def period_key(date_str, period):
    """日期 -> 所属周期键（年K='2026' / 月K='2026-11' / 周K=(2026,47) ISO周）"""
    d = (date_str or "")[:10]
    if period == "year":
        return d[:4]
    if period == "month":
        return d[:7]
    if period == "week":
        try:
            y, m, dd = (int(x) for x in d.split("-")[:3])
            iso = _date(y, m, dd).isocalendar()
            return (iso[0], iso[1])
        except Exception:
            return d
    return d


def aggregate_by_period(bars, period):
    """日K -> 周K/月K/年K（开=首日开 / 高=期间最高 / 低=期间最低 / 收=末日收 / 量=合计）"""
    groups = {}
    order = []
    for b in bars:
        k = period_key(b.get("date"), period)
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
