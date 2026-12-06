#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
探测通达信客户端里**自定义公式**是否存在，以及能不能取到逐根K线的指标值。

用法:
    python tools/probe_formula.py                       # 探测默认候选名单
    python tools/probe_formula.py "公式名" "另一个名字"   # 探测指定名字
    python tools/probe_formula.py --list                # 列出客户端可用公式（如果能取到）

为什么需要它:
    通达信的自定义公式（比如「知行趋势线-ZG ZG原味-大哥检测线」）**没有公开文档**，
    公式文本存在客户端内部、磁盘上搜不到（不在 .tne/.tn6 里，也不在 T0002 的明文文件里）。
    唯一可靠的探针就是**问客户端**：公式不存在时 tqcenter 会在 stdout 打印一行
    「调用通达信公式失败」但不抛异常（见 tools/selection/tq_formula.py:probe_formula）。

    formula_zb  = 指标公式求值 → 返回 {股票: {指标名: [逐根值]}}，画图要的就是它
    formula_xg  = 选股公式求值 → 返回命中股票列表

注意:
    本脚本会**自己 init 一条 TQ 连接**（mode 1 被看板占着 → 回退到 mode 2 空闲槽），
    结束时调 tdx_client.close() 归还槽位（内部有在途调用 drain 纪律）。
"""
import argparse
import contextlib
import io
import os
import sys
from pathlib import Path

PROJECT_DIR = Path(os.path.abspath(__file__)).parent.parent
sys.path.insert(0, str(PROJECT_DIR))

os.environ.setdefault("TDX_HOME", r"C:\new_tdx64")

try:
    import env_loader
    env_loader.load_env()
except Exception:
    pass

DEFAULT_CANDIDATES = [
    "知行趋势线-ZG ZG原味-大哥检测线",
    "知行趋势线-ZG原味-大哥检测线",
    "知行趋势线-ZG ZG原味",
    "知行趋势线",
    "大哥检测线",
    "ZG原味",
    "知行趋势线-ZG",
]


def _probe(tq, name, stock="600519.SH", period="1d", count=60):
    """探测一个公式名。返回 (zb结果, xg结果, 诊断文本)"""
    import tdx_client
    diag = []
    zb = None
    xg = None

    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            tdx_client._call_with_timeout(
                tq.formula_set_data_info, stock_code=stock, stock_period=period,
                count=count, dividend_type=1, timeout=20, default=None,
                label="set_data_info(%s)" % stock)
            zb = tdx_client._call_with_timeout(
                tq.formula_zb, formula_name=name, formula_arg="", xsflag=0,
                timeout=25, default=None, label="formula_zb(%s)" % name)
    except Exception as e:
        diag.append("zb 调用异常: %s: %s" % (type(e).__name__, e))
    out = (buf.getvalue() or "").strip()
    if out:
        diag.append("zb stdout: " + out[:200])

    buf2 = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf2):
            tdx_client._call_with_timeout(
                tq.formula_set_data_info, stock_code=stock, stock_period=period,
                count=count, dividend_type=1, timeout=20, default=None,
                label="set_data_info(%s)" % stock)
            xg = tdx_client._call_with_timeout(
                tq.formula_xg, formula_name=name, formula_arg="",
                timeout=25, default=None, label="formula_xg(%s)" % name)
    except Exception as e:
        diag.append("xg 调用异常: %s: %s" % (type(e).__name__, e))
    out2 = (buf2.getvalue() or "").strip()
    if out2:
        diag.append("xg stdout: " + out2[:200])

    return zb, xg, diag


def _describe(res):
    """把 TQ 返回值压成一行能看的摘要"""
    if res is None:
        return "None"
    if isinstance(res, dict):
        keys = list(res.keys())[:6]
        parts = []
        for k in keys:
            v = res[k]
            if isinstance(v, dict):
                sub = list(v.keys())[:6]
                parts.append("%s{%s}" % (k, ",".join(str(s) for s in sub)))
            elif isinstance(v, (list, tuple)):
                parts.append("%s[%d项]" % (k, len(v)))
            else:
                parts.append("%s=%s" % (k, v))
        return "dict(%d键): %s" % (len(res), " | ".join(parts))
    if isinstance(res, (list, tuple)):
        return "list[%d]: %s" % (len(res), str(res[:5])[:160])
    return "%s: %s" % (type(res).__name__, str(res)[:160])


def main() -> int:
    ap = argparse.ArgumentParser(description="探测通达信自定义公式")
    ap.add_argument("names", nargs="*", help="要探测的公式名（不给则用候选名单）")
    args = ap.parse_args()
    names = args.names or DEFAULT_CANDIDATES

    import tdx_client
    # ⚠️ 槽位纪律：mode 1 是**看板常驻**的专属槽，本工具是一次性进程，
    #    只能占用 mode 2（空闲槽）。tdx_client 默认的回退链是 (1, 2)，
    #    这里先把它改成只用 mode 2 —— 否则会跟看板抢 mode 1。
    tdx_client._MODE_CHAIN = (tdx_client.MODE_SPARE,)
    print("初始化 TQ 连接（用 mode %d 空闲槽，不碰看板的 mode 1）..."
          % tdx_client.MODE_SPARE)
    if not tdx_client.init(auto_start=False):
        print("[FAIL] TQ 初始化失败 —— 通达信客户端是不是没登录？")
        return 1
    print("  已连接: mode=%s run_id=%s" % (getattr(tdx_client.tq, "run_mode", "?"),
                                          getattr(tdx_client.tq, "run_id", "?")))
    try:
        for name in names:
            print("\n=== %s ===" % name)
            zb, xg, diag = _probe(tdx_client.tq, name)
            print("  formula_zb -> %s" % _describe(zb))
            print("  formula_xg -> %s" % _describe(xg))
            for d in diag:
                print("  ! %s" % d)
            # 命中判定：zb 返回了非空结构 = 公式存在且能求值
            hit = bool(zb) and not (isinstance(zb, dict) and not zb)
            if hit and isinstance(zb, dict):
                for k, v in zb.items():
                    if isinstance(v, dict) and v:
                        print("  >> 命中！指标名 %s = %s" % (k, _describe(v)))
                        break
    finally:
        print("\n关闭连接（归还槽位）...")
        tdx_client.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
