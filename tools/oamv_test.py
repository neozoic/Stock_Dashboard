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
    0AMV 的推送一天只发生两次（14:45 / 15:01），平时没法验证。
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
import tempfile
from datetime import datetime, timedelta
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


def _simulate_schedule():
    """用假时钟跑一遍调度，验证时序与去重。

    为什么要有这个：真实推送一天只发生两次，平时根本验证不了调度逻辑。
    这里把 oamv_push 的时钟换成假的、交易日判断改成 True、
    推送函数换成记录器，然后按时间点跑一遍 _tick()，断言该发生的事发生了。

    返回 True=全过
    """
    import oamv_push as O
    import feishu_push as F

    tmpdir = tempfile.mkdtemp(prefix="oamv_sim_")
    state_file = os.path.join(tmpdir, "state.json")
    snap_file = os.path.join(tmpdir, "snap.json")

    exp_file = os.path.join(tmpdir, "experiment.jsonl")
    orig = {
        "now": O._now, "trading": O._is_trading_day, "fetch": O._start_fetch,
        "state": O.STATE_FILE, "snap": O.INTRADAY_SNAPSHOT,
        "session": O.SESSION_FILE, "cde": O._close_from_cde,
        "exp": O.EXPERIMENT_LOG,
        "market": F.notify_market, "system": F.notify_system,
    }

    events = []
    clock = {"t": datetime(2026, 12, 8, 14, 29, 0)}
    # 假分时快照：日期 = 假"今天"，值取真实量级
    def _write_snap(date_int):
        with open(snap_file, "w", encoding="utf-8") as f:
            json.dump({"code": "Z_SK0AMV", "date": date_int,
                       "last_time": 144500, "last_point_time": 144500,
                       "last_time_text": "14:45:00", "last_value": 143500.0,
                       "point_count": 100, "updated_at": "2026-12-08 14:45:00"},
                      f, ensure_ascii=False)

    O._now = lambda: clock["t"]
    O._is_trading_day = lambda now=None: True
    O._start_fetch = lambda cfg: events.append("fetch") or True
    O.STATE_FILE = state_file
    O.INTRADAY_SNAPSHOT = snap_file
    O.EXPERIMENT_LOG = exp_file       # 仿真记录写临时目录，别污染真实实验日志
    F.notify_market = lambda *a, **k: events.append("push_market:%s" % a[0]) or True
    F.notify_system = lambda *a, **k: events.append("push_system:%s" % a[0]) or True

    ok_all = True
    try:
        def tick_at(hh, mm, label=""):
            clock["t"] = datetime(2026, 12, 8, hh, mm, 0)
            before = len(events)
            O._tick()
            new = events[before:]
            print("  %02d:%02d  %s" % (hh, mm, ("→ " + " , ".join(new)) if new else "（无动作）"))
            return new

        print("  --- 场景 A：数据按时就位 ---")
        _write_snap(20261208)
        tick_at(14, 29)
        tick_at(14, 30)
        tick_at(14, 45)
        tick_at(14, 46)
        tick_at(15, 0)
        tick_at(15, 1)
        tick_at(15, 2)

        seq = list(events)
        print("  事件序列:", seq)
        checks = [
            ("取数只发生一次", seq.count("fetch") == 1),
            ("总共推了两张卡",
             len([x for x in seq if x.startswith("push_market")]) == 2),
            ("两次都是行情卡（没有误报失败）",
             not any(x.startswith("push_system") for x in seq)),
            ("实时卡在收盘卡之前",
             seq.index("push_market:📊 活跃市值 · 14:45 实时")
             < seq.index("push_market:📊 活跃市值 · 当日收盘")),
        ]
        for name, cond in checks:
            print("  [%s] %s" % ("OK" if cond else "**FAIL**", name))
            ok_all = ok_all and cond

        print()
        print("  --- 场景 B：数据没到（应推失败告警卡，且不无限重试）---")
        events.clear()
        os.remove(state_file) if os.path.exists(state_file) else None
        _write_snap(20261204)          # 故意写成不是今天的日期
        tick_at(14, 30)
        tick_at(14, 45)
        # 宽限期 300s → 14:50 才推
        tick_at(14, 49)
        tick_at(14, 51)
        tick_at(14, 55)
        seq2 = list(events)
        print("  事件序列:", seq2)
        pushes2 = [x for x in seq2 if x.startswith("push_")]
        checks2 = [
            ("宽限期内（14:45 / 14:49）不推", len(pushes2) == 1),
            ("宽限期过了（14:51）推了一张失败告警卡",
             len(pushes2) == 1 and pushes2[0].startswith("push_system")),
            ("失败后不再重复推（14:55 无动作）", len(pushes2) == 1),
        ]
        for name, cond in checks2:
            print("  [%s] %s" % ("OK" if cond else "**FAIL**", name))
            ok_all = ok_all and cond

        print()
        print("  --- 场景 C：单次启动会话持有期间，15:01 不再等 cde（fde 兜底）---")
        events.clear()
        if os.path.exists(state_file):
            os.remove(state_file)
        _write_snap(20261208)
        session_file = os.path.join(tmpdir, "session.json")
        O.SESSION_FILE = session_file
        cde_state = {"ready": False}
        O._close_from_cde = lambda: (
            {"value": 143600.0, "date": 20261208, "source": "cde",
             "last_time_text": "15:00:00"} if cde_state["ready"] else None)

        def _write_session(hh, mm, holding=True, phase="waiting_daily"):
            with open(session_file, "w", encoding="utf-8") as f:
                json.dump({"date": "20261208", "phase": phase,
                           "holding": holding,
                           "updated_at": "2026-12-08 %02d:%02d:00" % (hh, mm)},
                          f, ensure_ascii=False)

        # 2026-12-24：收盘推送提前到 15:01，close_wait_until 也是 15:01 → 不再等 cde；
        # 会话还持有指南针时也按时用 fde 快照推收盘卡（cde 之后写出也不重复推）。
        # 预置状态：今天已开始取数、14:45 实时卡已推过，只剩收盘卡待推
        with open(state_file, "w", encoding="utf-8") as f:
            json.dump({"day": "2026-12-08", "fetch_started": True,
                       "fetch_started_ok": True, "pushed_intraday": True},
                      f, ensure_ascii=False)
        _write_session(15, 0)
        tick_at(15, 0)
        mid = list(events)          # 15:00 还没到点 → 不应推
        _write_session(15, 1)
        tick_at(15, 1)
        _write_session(15, 2)
        tick_at(15, 2)
        pushed = list(events)
        # 会话同步完成、优雅退出写出 cde（holding=false）→ 已推过，不应重复推
        cde_state["ready"] = True
        _write_session(15, 46, holding=False, phase="synced")
        tick_at(15, 46)
        seq3 = list(events)
        print("  事件序列:", seq3)
        checks3 = [
            ("15:00 未到点不推", len(mid) == 0),
            ("会话仍持有指南针时，15:01 用 fde 兜底推收盘卡",
             len(pushed) == 1
             and pushed[0].startswith("push_market:📊 活跃市值 · 当日收盘")),
            ("15:02 与 cde 写出后（15:46）都不重复推，也没有误报失败卡",
             len(seq3) == 1
             and not any(x.startswith("push_system") for x in seq3)),
        ]
        for name, cond in checks3:
            print("  [%s] %s" % ("OK" if cond else "**FAIL**", name))
            ok_all = ok_all and cond
    finally:
        O._now = orig["now"]
        O._is_trading_day = orig["trading"]
        O._start_fetch = orig["fetch"]
        O.STATE_FILE = orig["state"]
        O.INTRADAY_SNAPSHOT = orig["snap"]
        O.SESSION_FILE = orig["session"]
        O._close_from_cde = orig["cde"]
        O.EXPERIMENT_LOG = orig["exp"]
        F.notify_market = orig["market"]
        F.notify_system = orig["system"]
        try:
            import shutil
            shutil.rmtree(tmpdir, ignore_errors=True)
        except Exception:
            pass
    return ok_all


def main() -> int:
    ap = argparse.ArgumentParser(description="0AMV 定时推送自检")
    ap.add_argument("--push", action="store_true", help="真推一张行情卡片")
    ap.add_argument("--close", action="store_true",
                    help="配合 --push：推「当日收盘」那张卡（默认是「实时」那张）")
    ap.add_argument("--status", action="store_true", help="只看状态")
    ap.add_argument("--mock", action="store_true", help="用假数据验证涨跌幅计算")
    ap.add_argument("--schedule", action="store_true",
                    help="用假时钟跑一遍调度（验证 14:30/14:45/15:01 的时序）")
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

    if args.schedule:
        print("\n  --- 调度时序自检（假时钟）---")
        ok = _simulate_schedule()
        print("\n  [%s] 调度时序" % ("OK" if ok else "FAIL"))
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
        print("                 取数脚本没跑过 —— 交易日的 14:30 会自动拉起它")

    value = (snap or {}).get("last_value")
    chg = oamv_push.compute_change_pct(value, (prev or {}).get("value")) \
        if (snap and prev) else None
    if chg is None:
        print("  涨跌幅      : **算不出来**（缺分时数据或缺前收）")
    else:
        print("  涨跌幅      : %s" % oamv_push._fmt_pct(chg))

    # 收盘推送实际优先用**日线**（fde 只到 14:58:59，不是真实收盘），
    # 所以这里必须把日线口径也打出来 —— 否则上面的分时涨跌幅会被误当成
    # "收盘推送会发的那个数"。
    today = oamv_push.resolve_today_close() if oamv_push._after_close() else None
    if today and prev:
        dchg = oamv_push.compute_change_pct(today["value"], prev["value"])
        print("  今日收盘    : %s  @%s  (来源 %s)  涨跌幅 %s" % (
            oamv_push._fmt_num(today["value"]),
            oamv_push._date_text(today["date"]), today["source"],
            oamv_push._fmt_pct(dchg)))
        print("                 ↑ 收盘推送优先用这个（真实收盘）")
    elif oamv_push._after_close():
        print("  今日收盘    : **日线里还没有今天那根** —— 收盘推送会退到分时")
    else:
        print("  今日收盘    : （未收盘，日线的今天那根是实时值，不当作收盘价）")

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
