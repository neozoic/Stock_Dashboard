#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
各选股方法 —— 由 strategies.json 驱动，规则可配置。

**方法怎么加**
    1. 在 strategies.json 里加一条 methods（id / name / engine / formula）
    2. engine=tdx_formula → 直接跑通达信客户端里的选股公式，不用写代码
       engine=python      → 在本文件里写 run_<id>(ctx)，并登记到 PY_METHODS
    3. 前端「选股汇总」自动出现，不用改后端

**方法返回格式**
    [{"code": "600519.SH", "name": "贵州茅台",
      "reason": "一句话说明为什么选中", "extra": {...可选...}}]
    选不出来就返回 []；规则还没定就抛 NotImplementedError（前端显示"待实现"）。

**ctx 里有什么**
    ctx["trade_date"]  选股依据的交易日（YYYYMMDD）
    ctx["log"]         日志函数 ctx["log"](msg)
    ctx["deadline"]    time.time() 时刻，超过就该收手（方法级超时保护）
    ctx["cfg"]         该方法在 strategies.json 里的配置
    ctx["runner"]      TQFormulaRunner 实例（引擎=tdx_formula 时用）

**⚠️ 通达信 TQ 槽位**
    通达信每个 run_mode 只有一个槽位，看板常年占一个。
    runner 用独立 mode（默认 3），用完必须 close —— 上下文管理器已经兜住了。
    **绝对不要 import tdx_client**：那个模块 import 阶段就会 init+close 一个槽位。
"""

import os

from tq_formula import FormulaError

HERE = os.path.dirname(os.path.abspath(__file__))


# ============================================================
# 通用实现：跑通达信选股公式
# ============================================================
def _tdx_formula_method(ctx, method_id):
    """按 strategies.json 的配置跑通达信公式选股。

    步骤：① 探测公式存在 ② 分批全市场扫描 ③ 补股票名 → 返回标准结构
    """
    cfg = ctx["cfg"]
    formula = (cfg.get("formula") or "").strip()
    if not formula:
        raise NotImplementedError("strategies.json 里 %s 的 formula 留空（规则待补全）" % method_id)

    runner = ctx.get("runner")
    if runner is None:
        raise RuntimeError("TQ 未就绪（runner 为空）—— 通达信客户端没起来？")

    # ① 公式必须真的存在于客户端里。
    #    tqcenter 对"公式不存在"只 print 一行中文并返回 {}，不抛异常 ——
    #    不先探测的话会误判成"今日无标的"。
    exists, detail = runner.probe_formula(formula)
    if not exists:
        raise FormulaError("通达信公式「%s」不存在或不可用：%s" % (formula, detail))
    ctx["log"]("    公式「%s」可用，开始全市场扫描" % formula)

    # ② 扫描
    stocks = runner.stock_list()
    limit = ctx.get("limit")
    if limit:                      # 试跑用：只扫前 N 只
        stocks = stocks[:limit]
    hits = runner.run(
        formula,
        stock_list=stocks,
        end_time=ctx["trade_date"],
        count=cfg.get("count", 250),
        batch_size=ctx.get("batch_size", 100),
        deadline=ctx.get("deadline"),
        progress=lambda done, total: ctx["log"]("    扫描 %d/%d 只" % (done, total)),
    )

    # ③ 补名称
    names = runner.stock_names()
    out = []
    for code in hits:
        out.append({
            "code": code,
            "name": names.get(code, ""),
            "reason": "公式「%s」命中" % formula,
            "extra": {"formula": formula},
        })
    out.sort(key=lambda x: x["code"])

    # ④ 数据新鲜度：通达信日线是盘后才下载的，15:30 跑可能还停在 T-1。
    #    不校验就会静默拿旧数据选股 —— 这里显式点出来。
    last_bar = runner.last_bar_date(end_time=ctx["trade_date"])
    if last_bar and last_bar != ctx["trade_date"]:
        stale = "通达信日线只到 %s（本次选股基于该日数据）" % last_bar
        ctx["log"]("    [注意] %s" % stale)
        for item in out:
            item["reason"] = "%s；%s" % (item["reason"], stale)
            item.setdefault("extra", {})["data_last_bar"] = last_bar
    return out


# ============================================================
# 各方法入口
# ============================================================
def run_quant(ctx):
    """量化战法 —— 规则待补全。

    预留方向（用户后续确认）：多因子打分（资金流 / 量价 / 趋势）排序取前 N。
    因子、权重、过滤条件都定下来后在这里实现；配置里 engine 保持 "python"。
    """
    raise NotImplementedError("多因子打分的因子与权重待用户确认")


# 规则还没定的方法标一下（调度器据此显示"待实现"，不参与汇总）
run_quant.implemented = False


def run_b1(ctx):
    """B1 战法 —— 通达信公式「B1大叔版本」。

    另有纯 Python 版（KDJ(9,3,3) J<=13，见 b1_screen_daily.py），
    公式不可用时可以改成 engine=python 走那条路。
    """
    return _tdx_formula_method(ctx, "b1")


def run_b2(ctx):
    """B2 战法 —— 对应哪个通达信公式**待用户指定**。

    用户已明确纠正：B2 **不是**「砖型图选股」（那是搬砖战法 run_brick）。
    strategies.json 里 b2 的 formula 留空，_is_stub() 会先判成 stub，
    所以这个函数目前不会被调用；公式补上之前别在这里写死归属。
    """
    return _tdx_formula_method(ctx, "b2")


def run_single_needle(ctx):
    """单针战法 —— 通达信公式「单针下30」（原名「单针下」）。"""
    return _tdx_formula_method(ctx, "single_needle")


def run_brick(ctx):
    """搬砖战法 —— 通达信公式「砖型图选股-原」（砖型图=搬砖）。"""
    return _tdx_formula_method(ctx, "brick")


# engine=python 的方法在这里登记（id -> 函数）
PY_METHODS = {
    "quant": run_quant,
}
