#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""构建「行业/概念板块多周期 Top20」快照（收盘后跑）

为什么单独一个脚本
------------------
每个周期要**单独排名**，必须把全市场板块（行业约 496 + 概念约 576）的
120 日日线资金流都拉一遍（实测约 1 分钟、1000+ 个上游请求）。这不能放在
前端轮询的 API 里做 —— 所以收盘后离线构建，前端只读快照。

数据上限与归档
--------------
东财 `fflow/daykline/get` 最多只给 120 个交易日（lmt=180/300/500 实测都只回
120 条，end 参数无效）。180 日靠本地归档：

    logs/em_board_archive/YYYY-MM-DD.json  = {BKxxxx: 当日主力净额}

每次构建会把上游 120 天**回填**进归档；以后每天追加一天。约 60 个交易日
后，归档 + 上游并集达到 180 天，180 日榜自动出现。

用法
----
    python tools/em_board_multi_build.py --run      # 构建（2 小时内已建过则跳过）
    python tools/em_board_multi_build.py --run --force
    python tools/em_board_multi_build.py --status   # 只看现有快照摘要

计划任务 `EM_BoardMulti_Daily` 每日本地 04:15（北京 17:15 / 夏令时 16:15）。
日志：logs/em_board_multi_build.log（超过 2MB 轮转一份 .1）。
"""
import argparse
import json
import os
import sys
import time
import traceback

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_DIR)

LOG_DIR = os.path.join(PROJECT_DIR, "logs")
LOG_FILE = os.path.join(LOG_DIR, "em_board_multi_build.log")
LOG_MAX_BYTES = 2 * 1024 * 1024
SKIP_WITHIN_SEC = 2 * 3600


class _Tee:
    """同时写控制台与日志文件（计划任务用 pythonw，stdout 会被丢弃）。"""

    def __init__(self, *streams):
        self._streams = [s for s in streams if s is not None]

    def write(self, text):
        for s in self._streams:
            try:
                s.write(text)
                s.flush()
            except Exception:
                pass
        return len(text)

    def flush(self):
        for s in self._streams:
            try:
                s.flush()
            except Exception:
                pass


def setup_log():
    os.makedirs(LOG_DIR, exist_ok=True)
    try:
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > LOG_MAX_BYTES:
            os.replace(LOG_FILE, LOG_FILE + ".1")
        fh = open(LOG_FILE, "a", encoding="utf-8")
    except Exception:
        return
    sys.stdout = _Tee(sys.stdout, fh)
    sys.stderr = _Tee(sys.stderr, fh)


def stamp():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def status():
    import em_flow
    snap = em_flow.load_board_multi_snapshot()
    if not snap:
        print("[INFO] 还没有快照：%s" % em_flow.SNAPSHOT_FILE)
        return 0
    print("[OK] 数据日 %s · 周期 %s · 最大覆盖 %s 天 · 构建于 %s · 用时 %ss"
          % (snap.get("data_date"), snap.get("periods"), snap.get("max_days"),
             time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(snap.get("built_at") or 0)),
             snap.get("elapsed_sec")))
    print("     板块数 %s · 180日 %s" % (snap.get("counts"),
                                      "已上线" if snap.get("has180") else "归档中"))
    return 0


def run(force=False):
    import em_flow
    snap = em_flow.load_board_multi_snapshot()
    if snap and not force:
        built = float(snap.get("built_at") or 0)
        if time.time() - built < SKIP_WITHIN_SEC:
            print("[SKIP] %s 已构建过（%s），2 小时内不重复拉 1000+ 个上游请求"
                  % (stamp(), snap.get("data_date")))
            print("       要强制重跑加 --force")
            return 0

    print("\n[%s] ==== 板块多周期构建开始 ====" % stamp())
    try:
        snap = em_flow.build_board_multi()
    except Exception as e:
        print("[%s] [FAIL] %s: %s" % (stamp(), type(e).__name__, e))
        traceback.print_exc()
        return 1
    print("[%s] [OK] 数据日 %s · 周期 %s · 行业 %s / 概念 %s 个板块 · 用时 %ss"
          % (stamp(), snap.get("data_date"), snap.get("periods"),
             (snap.get("counts") or {}).get("industry"),
             (snap.get("counts") or {}).get("concept"), snap.get("elapsed_sec")))
    if not snap.get("has180"):
        print("       180 日归档中：当前最大覆盖 %s/180 天" % snap.get("max_days"))
    print("[%s] 快照: %s" % (stamp(), em_flow.SNAPSHOT_FILE))
    return 0


def main():
    ap = argparse.ArgumentParser(description="构建板块多周期 Top20 快照")
    ap.add_argument("--run", action="store_true", help="构建快照")
    ap.add_argument("--status", action="store_true", help="查看现有快照")
    ap.add_argument("--force", action="store_true", help="忽略 2 小时去重，强制重建")
    args = ap.parse_args()
    if args.status and not args.run:
        return status()
    if args.run:
        return run(force=args.force)
    ap.print_help()
    return 2


if __name__ == "__main__":
    setup_log()
    sys.exit(main())
