#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
验证「知行趋势线-ZG」指标值与图表 K 线的**对齐关系**。

要回答三个问题：
  ① formula_zb 返回几组线、每组多少个值？（是否 == 绑定的 count）
  ② 值是从窗口**末尾**对齐的，还是从开头？（趋势线有回溯期，开头应该是空值）
  ③ 通达信公式算出来的数据，跟图表用的 get_minute_bars 是同一份吗？

用法: python tools/probe_zhixing.py [count] [period] [code]
"""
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

FORMULA = "知行趋势线-ZG"


def _tail(vals, n=5):
    return vals[-n:]


def main() -> int:
    count = int(sys.argv[1]) if len(sys.argv) > 1 else 250
    period = sys.argv[2] if len(sys.argv) > 2 else "1d"
    code = sys.argv[3] if len(sys.argv) > 3 else "600519.SH"
    xsflag = int(sys.argv[4]) if len(sys.argv) > 4 else 0
    farg = sys.argv[5] if len(sys.argv) > 5 else ""

    import tdx_client
    # ⚠️ 槽位纪律：一次性进程只占 mode 2（空闲槽），不碰看板的 mode 1
    tdx_client._MODE_CHAIN = (tdx_client.MODE_SPARE,)
    if not tdx_client.init(auto_start=False):
        print("[FAIL] TQ 初始化失败")
        return 1
    print("连接: mode=%s run_id=%s" % (getattr(tdx_client.tq, "run_mode", "?"),
                                       getattr(tdx_client.tq, "run_id", "?")))
    try:
        tq = tdx_client.tq
        # ① 图表用的那批 K 线
        raw = tdx_client.get_minute_bars([code], period=period, count=count)
        bars = tdx_client._jsonable((raw or {}).get(code) or {})
        ts = bars.get("timestamps") or []
        cl = bars.get("Close") or []
        print("\n图表 K 线: %s %s 根=%d  首=%s  末=%s"
              % (code, period, len(ts), ts[0] if ts else "-", ts[-1] if ts else "-"))

        # ② 绑定同样的窗口去算公式
        tdx_client._call_with_timeout(
            tq.formula_set_data_info, stock_code=code, stock_period=period,
            count=count, dividend_type=1, timeout=25, default=None,
            label="set_data_info")
        res = tdx_client._call_with_timeout(
            tq.formula_zb, formula_name=FORMULA, formula_arg=farg, xsflag=xsflag,
            timeout=40, default=None, label="formula_zb")
        res = tdx_client._jsonable(res)
        print("\nformula_zb 顶层键: %s" % (list(res.keys()) if isinstance(res, dict) else type(res)))
        data = (res or {}).get("Data") or {}
        print("Data 的线: %s" % list(data.keys()))
        for k, v in data.items():
            if not isinstance(v, list):
                print("  %-16s 非列表: %s" % (k, v))
                continue
            n = len(v)
            nn = sum(1 for x in v if x is None)
            print("  %-16s 长度=%-4d 其中 None=%-4d" % (k, n, nn))
            print("      前5: %s" % str(v[:5]))
            print("      后5: %s" % str(v[-5:]))

        # ③ 对齐判断：长度 == count 说明按窗口末尾对齐
        for k, v in data.items():
            if isinstance(v, list) and len(v) == len(ts):
                print("\n>>> %s 长度(%d) == K线根数(%d) → 末尾对齐，前端直接用" % (k, len(v), len(ts)))
                # 末尾几根的值 vs K 线收盘，看量级是否同阶
                try:
                    vals = [x for x in v[-3:] if x is not None]
                    print("    指标末值: %s" % vals)
                    print("    K线末3根收盘: %s" % cl[-3:])
                except Exception:
                    pass
    finally:
        tdx_client.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
