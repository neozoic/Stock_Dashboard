#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""「知砖型图短期」副图公式的**本地实现**（通达信源码逐行翻译）。

为什么本地算而不问通达信
------------------------
DLL 对这个公式**只返回 3 条 0/1 标记**（OUTPUT1/2/3，对应源码里的 3 条
STICKLINE 的条件），**没有返回「砖型图」这条主线** ——
而砖的**几何**（高度、从 砖型图 画到 REF(砖型图,1)）全靠主线。
⇒ 主线只能自己算。

源码（用户 2026-12-11 提供）：
    VAR1A:=(HHV(HIGH,4)-CLOSE)/(HHV(HIGH,4)-LLV(LOW,4))*100-90;
    VAR2A:=SMA(VAR1A,4,1)+100;
    VAR3A:=(CLOSE-LLV(LOW,4))/(HHV(HIGH,4)-LLV(LOW,4))*100;
    VAR4A:=SMA(VAR3A,6,1);
    VAR5A:=SMA(VAR4A,6,1)+100;
    VAR6A:=VAR5A-VAR2A;
    砖型图:=IF(VAR6A>4,VAR6A-4,0),COLORRED;

    STICKLINE(REF(砖型图,1)<砖型图 AND REF(砖型图,1)<=3*砖型图-2*REF(砖型图,2)
              AND REF(砖型图,1)<REF(砖型图,2),砖型图,REF(砖型图,1),3,0),COLORRED;
    STICKLINE(REF(砖型图,1)<砖型图 AND REF(砖型图,1)>3*砖型图-2*REF(砖型图,2)
              OR REF(砖型图,1)>REF(砖型图,2),砖型图,REF(砖型图,1),3,1),COLORRED;
    STICKLINE(REF(砖型图,1)>砖型图,砖型图,REF(砖型图,1),3,0),COLOR00FF00;

    红持绿空:=0,COLORGREEN;
    AA:=(REF(砖型图,1)<砖型图);
    BB:=REF(砖型图,1)>砖型图;
    CC:=REF(AA,1)=0 &&(AA=1);
    XG:=CC>0;

**TDX 语义的三个坑**
1. `SMA(X,N,M) = (M*X + (N-M)*REF(X,1)) / N`（中国式平滑，M=1 时就是
   `(X + (N-1)*prev)/N`），**种子 = 第一个 X 值**。
2. `HHV(H,LIST) / LLV(L,LIST)`：LIST 这里是**常量 4**，表示「最近 4 根」，
   **含当前根**。
3. `REF(X,N)`：N 根**之前**的那根；N=0 就是当前根。
   ⇒ `REF(砖型图,1)` = 上一根，`REF(砖型图,2)` = 上上根。

**与通达信的一致性怎么保证**
通达信的 SMA 在**完整历史**上算（没有预热期，窗口第 0 根就有值）；
本地算只有拿到的那些根 ⇒ **开头会有预热误差**。
⇒ 调用方要**多取一段历史**再截尾（本模块的 `calc_brick` 只做纯计算，
截尾由调用方负责）。
本实现已用通达信 DLL 的 OUTPUT1/2/3 **逐根对拍验证**（见 tools 里的验证脚本）。
"""
from typing import Dict, List, Optional, Sequence


def _sma(xs: Sequence[Optional[float]], n: int, m: int = 1) -> List[Optional[float]]:
    """通达信 SMA(X,N,M)。种子 = X[0]；None 透传。"""
    out: List[Optional[float]] = []
    prev = None
    for x in xs:
        if x is None:
            out.append(None)
            continue
        if prev is None:
            prev = x
        else:
            prev = (m * x + (n - m) * prev) / float(n)
        out.append(prev)
    return out


def _hhv(xs: Sequence[Optional[float]], n: int) -> List[Optional[float]]:
    """HHV(X,N)：最近 N 根（含当前）的最大值。"""
    out: List[Optional[float]] = []
    for i in range(len(xs)):
        win = [v for v in xs[max(0, i - n + 1):i + 1] if v is not None]
        out.append(max(win) if win else None)
    return out


def _llv(xs: Sequence[Optional[float]], n: int) -> List[Optional[float]]:
    """LLV(X,N)：最近 N 根（含当前）的最小值。"""
    out: List[Optional[float]] = []
    for i in range(len(xs)):
        win = [v for v in xs[max(0, i - n + 1):i + 1] if v is not None]
        out.append(min(win) if win else None)
    return out


def _ref(xs: Sequence[Optional[float]], n: int) -> List[Optional[float]]:
    """REF(X,N)：N 根之前的值（不足则为 None）。"""
    out: List[Optional[float]] = []
    for i in range(len(xs)):
        j = i - n
        out.append(xs[j] if j >= 0 else None)
    return out


def calc_brick(bars: Sequence[Dict]) -> Dict[str, List[Optional[float]]]:
    """算「知砖型图短期」。

    Args:
        bars: [{"high":…, "low":…, "close":…}, …]（按时间正序）
              ⚠️ 必须是**不复权**口径 —— 与通达信公式的 dividend_type=0 一致。

    Returns:
        {
          "砖型图":     [值…],            # 主线（砖的高度）
          "砖型图前值": [值…],            # REF(砖型图,1)（柱子另一端）
          "实心红":     [0/1…],           # STICKLINE #1 的条件
          "空心红":     [0/1…],           # STICKLINE #2 的条件
          "绿砖":       [0/1…],           # STICKLINE #3 的条件
          "砖色":       [0/1…],           # 1=绿 / 0=红（红=实心红+空心红）
          "砖型":       [0/1/2/3…],       # 0=无砖 1=实心红 2=空心红 3=绿（绿优先）           # 1=绿 / 0=红（含红实心与红空心）
          "转红":       [0/1…],           # CC：AA 由 0 变 1 的那根（XG 的触发）
        }
        长度 == len(bars)；预热期（开头若干根）的值可能与通达信有偏差，
        调用方应用**多取历史再截尾**的方式规避。
    """
    n = len(bars)
    highs = [b.get("high") for b in bars]
    lows = [b.get("low") for b in bars]
    closes = [b.get("close") for b in bars]

    hh4 = _hhv(highs, 4)
    ll4 = _llv(lows, 4)

    var1a, var3a = [], []
    for i in range(n):
        h, l, c = hh4[i], ll4[i], closes[i]
        if h is None or l is None or c is None or (h - l) == 0:
            var1a.append(None)
            var3a.append(None)
            continue
        var1a.append((h - c) / (h - l) * 100.0 - 90.0)
        var3a.append((c - l) / (h - l) * 100.0)

    var2a = _sma(var1a, 4, 1)
    var4a = _sma(var3a, 6, 1)
    var5a = _sma(var4a, 6, 1)
    var2a_p, var5a_p = [], []
    for i in range(n):
        a, b = var2a[i], var5a[i]
        var2a_p.append(None if a is None else a + 100.0)
        var5a_p.append(None if b is None else b + 100.0)

    var6a = []
    for i in range(n):
        a, b = var2a_p[i], var5a_p[i]
        var6a.append(None if (a is None or b is None) else b - a)

    brick: List[Optional[float]] = []
    for i in range(n):
        v = var6a[i]
        brick.append(None if v is None else (v - 4.0 if v > 4.0 else 0.0))

    b1 = _ref(brick, 1)
    b2 = _ref(brick, 2)

    def num(x):
        return x is not None

    solid_red: List[Optional[int]] = []   # STICKLINE #1 (empty=0 实心红)
    hollow_red: List[Optional[int]] = []  # STICKLINE #2 (empty=1 空心红)
    green: List[Optional[int]] = []       # STICKLINE #3 (COLOR00FF00 绿)
    brick_color: List[Optional[int]] = []  # 1=绿 / 0=红
    brick_kind: List[Optional[int]] = []   # 0=无砖 1=实心红 2=空心红 3=绿
    for i in range(n):
        cur, p1, p2 = brick[i], b1[i], b2[i]
        if cur is None or p1 is None:
            solid_red.append(None)
            hollow_red.append(None)
            green.append(None)
            brick_color.append(None)
            brick_kind.append(None)
            continue
        up = p1 < cur
        dn = p1 > cur
        # STICKLINE #1: up AND p1 <= 3*cur-2*p2 AND p1 < p2
        s1 = 0
        if up and p2 is not None and p1 <= 3 * cur - 2 * p2 and p1 < p2:
            s1 = 1
        # STICKLINE #2: (up AND p1 > 3*cur-2*p2) OR (p1 > p2)
        s2 = 0
        if (up and (p2 is None or p1 > 3 * cur - 2 * p2)) or (p2 is not None and p1 > p2):
            s2 = 1
        # STICKLINE #3: dn
        s3 = 1 if dn else 0
        solid_red.append(s1)
        hollow_red.append(s2)
        green.append(s3)
        # ⚠️ **三个标记不互斥**（实测 600519 400 根里有 35 根「空心红 + 绿」同时为 1）：
        #   通达信里 STICKLINE 按声明顺序绘制，**后画的盖住先画的** ——
        #   绿(#3) 在最后 ⇒ 绿色优先。
        #   与用户 2026-12-10 的确认一致：「OUTPUT3=1 → 绿砖；OUTPUT3=0 → 红砖
        #   （包括红色空心方块）」。
        if s3:
            brick_color.append(1)
            brick_kind.append(3)      # 绿
        elif s1:
            brick_color.append(0)
            brick_kind.append(1)      # 实心红
        elif s2:
            brick_color.append(0)
            brick_kind.append(2)      # 空心红
        else:
            brick_color.append(0)
            brick_kind.append(0)      # 无砖

    # CC := REF(AA,1)=0 AND (AA=1)；AA := REF(砖型图,1)<砖型图
    aa = []
    for i in range(n):
        cur, p1 = brick[i], b1[i]
        aa.append(None if (cur is None or p1 is None) else (1 if p1 < cur else 0))
    aa1 = _ref(aa, 1)
    cc = []
    for i in range(n):
        if aa[i] is None or aa1[i] is None:
            cc.append(None)
        else:
            cc.append(1 if (aa1[i] == 0 and aa[i] == 1) else 0)

    return {
        "砖型图": brick,
        "砖型图前值": b1,
        "实心红": solid_red,
        "空心红": hollow_red,
        "绿砖": green,
        "砖色": brick_color,
        "砖型": brick_kind,
        "转红": cc,
    }
