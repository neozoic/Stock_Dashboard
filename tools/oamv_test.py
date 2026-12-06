#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
0AMV 定时推送自检工具 —— 手动验证"这条推送到底算得对不对、通不通"

用法:
    python tools/oamv_test.py            # 算一遍并打印（不推送）
    python tools/oamv_test.py --status   # 只看调度状态，不算也不发
    python tools/oamv_test.py --push     # 真推一张行情卡片到飞书
    python tools/oamv_test.py --close    # 配合 --push，推"当日收盘"那张卡
    python tools/oamv_test.py --mock     # 用假数据验证涨跌幅计算（涨/跌/零/边界）

为什么需要它:
    0AMV 的推送一天只发生两次（14:45 / 15:15），平时没法验证。
    这个脚本走的是**同一套** oamv_push 模块（同一套涨跌幅口径、同一张卡、
    同一个飞书队列），所以它算得对 = 定时推送算得对，它能通 = 定时推送能通。

注意:
    - 一次性进程，退出前会 flush 队列（不 flush 的话守护线程随进程死，
      消息发不出去）
    - 日志里只出现通道名与脱敏 URL，密钥不会打印
"""
import argparse
import json
import os
import sys
from pathlib import Path

# 项目根目录（用 abspath 不用 resolve —— resolve 会把映射盘展开成 UNC）
PROJECT_DIR = Path(os.path.abspath(__file__)).parent.parent
sys.path.insert(0, str(PROJECT_DIR))

try:
    import env_loader
    env_loader.load_env()
except Exception:
    pass

import feishu_push  # noqa: E402
import oamv_push    # noqa: E402


def _mock_cases():
    """用假数据验证涨跌幅计算。返回 True=全过"""
    cases = [
        # (当前值, 前收, 期望涨跌幅%, 说明)
        (150961.1094, 147856.0, 2.1001, "涨"),
        (147871.796875, 150961.1094, -2.0464, "跌"),
        (100.0, 100.0, 0.0, "平盘"),
        (0.0, 100.0, -100.0, "归零"),
        (110.0, 100.0, 10.0, "涨 10%"),
    ]
    ok_all = True
    print("  %-14s %-14s %-12s %-12s %s" %
          ("当前值", "前收", "算出来的", "期望", "判定"))
    for value, prev, expect, desc in cases:
        got = oamv_push.compute_change_pct(value, prev)
        ok = got is not None and abs(got - expect) < 0.001
        ok_all = ok_all and ok
        print("  %-14s %-14s %-12s %-12s %s %s" % (
            value, prev,
            "%.4f%%" % got if got is not None else "None",
            "%.4f%%" % expect,
            "OK" if ok else "**FAIL**", desc))
    # 边界：前收无效
    for bad in (0, None, "x"):
        got = oamv_push.compute_change_pct(100.0, bad)
        ok = got is None
        ok_all = ok_all and ok
        print("  前收=%-8r -> %-8s %s" % (
            bad, str(got), "OK" if ok else "**FAIL**（应该返回 None）"))
    return ok_all


def main() -> int:
    ap = argparse.ArgumentParser(description="0AMV 定时推送自检")
    ap.add_argument("--push", action="store_true", help="真推一张行情卡片")
    ap.add_argument("--close", action="store_true",
                    help="配合 --push：推「当日收盘」那张卡（默认是「实时」那张）")
    ap.add_argument("--status", action="store_true", help="只看状态")
    ap.add_argument("--mock", action="store_true", help="用假数据验证涨跌幅计算")
    args = ap.parse_args()

    print("=" * 62)
    print("0AMV 活跃市值推送自检")
    print("=" * 62)

    st = oamv_push.status()
    print("  功能开关    : %s" % ("开" if st["enabled"] else "关"))
    print("  今日是否交易日: %s" % st["is_trading_day"])
    print("  调度时刻    : 取数 %s / 实时 %s / 收盘 %s / 收工 %s" % (
        st["schedule"]["fetch_start_at"], st["schedule"]["intraday_at"],
        st["schedule"]["close_at"], st["schedule"]["fetch_end_at"]))
    print("  今天已推    : 实时=%s 收盘=%s" % (
        st["pushed_intraday"], st["pushed_close"]))
    if st.get("last_error"):
        print("  最近错误    : %s" % st["last_error"])
    print("  飞书通道    : %s（已配置=%s）" % (
        feishu_push.channel_name(), feishu_push.is_configured()))

    if args.mock:
        print("\n  --- 涨跌幅计算自检 ---")
        ok = _mock_cases()
        print("\n  [%s] 涨跌幅计算" % ("OK" if ok else "FAIL"))
        return 0 if ok else 1

    if args.status:
        return 0

    # ---- 算一遍当前的值 ----
    prev = oamv_push.resolve_prev_close()
    snap = oamv_push.read_intraday_snapshot()
    print("\n  --- 当前算得出来的值 ---")
    print("  前收        : %s" % (
        "%s  @%s  (来源 %s)" % (oamv_push._fmt_num(prev["value"]),
                                oamv_push._date_text(prev["date"]), prev["source"])
        if prev else "**取不到**（day.vdat / 快照 / CSV 都没有）"))
    if snap:
        print("  分时快照    : 日期 %s  时点 %s  值 %s  (更新于 %s)" % (
            oamv_push._date_text(snap.get("date")),
            snap.get("last_time_text"),
            oamv_push._fmt_num(snap.get("last_value")),
            snap.get("updated_at")))
    else:
        print("  分时快照    : **还没有**（%s）" % st["snapshot_file"])
        print("                 取数脚本没跑过 —— 交易日的 14:38 会自动拉起它")

    value = (snap or {}).get("last_value")
    chg = oamv_push.compute_change_pct(value, (prev or {}).get("value")) \
        if (snap and prev) else None
    if chg is None:
        print("  涨跌幅      : **算不出来**（缺分时数据或缺前收）")
    else:
        print("  涨跌幅      : %s" % oamv_push._fmt_pct(chg))

    if not args.push:
        print("\n  （没加 --push，所以没有真的发消息）")
        return 0

    if not feishu_push.is_configured():
        print("\n  [FAIL] 没有可用飞书通道 —— 推送不会发生。")
        return 1

    kind = "close" if args.close else "intraday"
    state = {}
    if kind == "close":
        ok, msg = oamv_push.push_close(state)
    else:
        ok, msg = oamv_push.push_intraday(state)
    print("\n  入队结果    : %s（%s）" % (ok, msg))
    print("  正在发送（一次性进程，退出前会等它发完）…")

    # 一次性进程：不 flush 的话守护线程随进程退出被干掉，消息发不出去
    feishu_push.shutdown(20.0)

    after = feishu_push.status()
    sent_ok = after["sent"] > 0 and after["failed"] == 0
    print("  已发/失败   : %s / %s" % (after["sent"], after["failed"]))
    if after.get("last_error"):
        print("  最近错误    : %s" % after["last_error"])
    print()
    print("  [%s] %s" % ("OK" if sent_ok else "FAIL",
                        "推送成功，去飞书群里确认一下。" if sent_ok
                        else "推送失败 —— 看 logs/feishu.log"))
    return 0 if sent_ok else 1


if __name__ == "__main__":
    sys.exit(main())
