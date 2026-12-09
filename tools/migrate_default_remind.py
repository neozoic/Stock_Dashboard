#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
给现有自选补上默认提醒类型（浮亏转盈 / 浮盈转亏）

背景（2026-12-09）：用户要求「默认所有自选标的都勾选」这两个新提醒。
新建的标的 `watchlist_store.add_item` 已经自动带上了，但**存量**自选
（之前加的）没有 —— 这个脚本做一次性迁移。

⚠️ **只加不删**：已经勾了别的类型的（如 gain_sum / kdj_j）保持不动，
只把缺的两个补上。用户之后可以自己取消（取消后不会被再补 ——
因为 item 已有 "remind" 键，`load()` 不会自动干预）。

用法：
    python tools/migrate_default_remind.py            # 执行迁移
    python tools/migrate_default_remind.py --dry-run  # 只看会改什么
"""
import argparse
import json
import os
import sys

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_DIR)

import remind_calc


def main():
    ap = argparse.ArgumentParser(description="补默认提醒类型")
    ap.add_argument("--dry-run", action="store_true", help="只看会改什么")
    args = ap.parse_args()

    import watchlist_store as ws

    defaults = list(remind_calc.DEFAULT_REMIND_TYPES)
    data = ws.load()
    items = data.get("items") or []
    changed = 0
    for it in items:
        cur = it.get("remind")
        if cur is None:
            cur = []
        missing = [t for t in defaults if t not in cur]
        if not missing:
            continue
        it["remind"] = cur + missing
        changed += 1
        print("  %-12s %-18s -> %s"
              % (it.get("code"), str(cur), it["remind"]))
    if not changed:
        print("  没有需要补的（都已包含默认类型）")
    if args.dry_run:
        print("\n  [dry-run] 未写入")
        return 0
    if changed:
        ws.save(data)
    print("\n  已更新 %d 只自选" % changed)
    return 0


if __name__ == "__main__":
    sys.exit(main())
