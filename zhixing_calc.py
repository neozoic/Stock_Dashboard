"""
知行趋势线-ZG 的本地计算
========================

公式源码（用户 2026-12-06 提供的公式管理器截图）：
    知行短期趋势线:EMA(EMA(C,10),10),COLORFFFFFF,LINETHICK1;
    知行多空线:(MA(CLOSE,M1)+MA(CLOSE,M2)+MA(CLOSE,M3)+MA(CLOSE,M4))/4;
M1~M4 缺省 14/28/57/114。

**为什么要本地算**（2026-12-07）：
通达信**支持**港股公式（`01810.HK` 实测能算出值），但港股数据是
**按需单只下载**的 —— 票没在客户端打开过就是空，打开过也只有**当天 1 根**。
K 线图用的是 akshare 的 250 根，于是指标线只剩 1 个非空值，
补齐后是一条 249 个 None + 1 个点的数组，而线是 `symbol:"none"` 不画点
→ **图上完全看不见**。

所以：**TQ 数据不足时用本地算**，口径与通达信一致
（2026-12-06 用英力特 000635.SZ 对拍过，差 ≤0.005 —— 就是两位小数的舍入）。

EMA 口径（通达信）：
  种子 = 前 N 个有效值的**算术平均**（不是首值），之后 e = v*k + e*(1-k), k=2/(N+1)
  DRAWNULL 的 bar 不参与
"""

__all__ = ["calc_zhixing", "tdx_ema", "sma"]


def tdx_ema(arr, n):
    """通达信口径的 EMA。arr 里 None 的位置原样输出 None。"""
    out = [None] * len(arr)
    k = 2.0 / (n + 1)
    vals = []
    e = None
    for i, v in enumerate(arr):
        if v is None:
            continue
        try:
            v = float(v)
        except (TypeError, ValueError):
            continue
        vals.append(v)
        if e is None:
            if len(vals) >= n:
                e = sum(vals[-n:]) / n
                out[i] = e
        else:
            e = v * k + e * (1 - k)
            out[i] = e
    return out


def sma(arr, n):
    """简单移动平均（窗口内有 None 就整格 None）"""
    out = [None] * len(arr)
    for i in range(len(arr)):
        if i < n - 1:
            continue
        win = arr[i - n + 1:i + 1]
        if any(x is None for x in win):
            continue
        try:
            out[i] = sum(float(x) for x in win) / n
        except (TypeError, ValueError):
            continue
    return out


def calc_zhixing(closes, m=(14, 28, 57, 114)):
    """按公式算两条线。返回 {"知行短期趋势线": [...], "知行多空线": [...]}。

    closes 要**升序**（老 → 新），长度即 K 线根数。
    """
    short = tdx_ema(tdx_ema(closes, 10), 10)
    mas = [sma(closes, n) for n in m]
    multi = []
    for i in range(len(closes)):
        vals = [ma[i] for ma in mas]
        if any(v is None for v in vals):
            multi.append(None)
        else:
            multi.append(sum(vals) / len(vals))
    return {"知行短期趋势线": short, "知行多空线": multi}
