"""
0AMV（活跃市值）定时推送模块
=============================

每个 A 股交易日推两条到飞书：

* **14:45** —— 盘中实时活跃市值涨跌幅
* **15:01** —— 当日收盘时的活跃市值涨跌幅（2026-12-24 用户要求从 15:15 提前；
  此时取不到 cde，用 fde 分时快照兜底）

为什么需要单独一个模块
----------------------
0AMV 是指南针的专有指标，本地数据在 `C:\\Compass\\WavMain` 下，
由指南针客户端下载。而**客户端只有在打开对应指标的视图时才会写分时文件**
（`compass_0amv/README.md` 硬约束 3）—— 实测本地 fde 停在 2026-04-28，
因为平时没人开着 0AMV 视图。

所以本模块的活是：
  ① 到点把取数脚本拉起来（它负责启指南针、开视图、持续把分时落盘）
  ② 到点读那个落盘文件，算涨跌幅，推飞书

**分工**：`compass_0amv/intraday_0amv.py` 只管取数（不碰飞书），
本模块只管调度 + 计算 + 推送（不碰指南针内部细节）。

涨跌幅口径
----------
`(值 / 前收 - 1) * 100` —— 与 `compass_0amv/signal_0amv.py` 的 `build_rows()`
一致（也与 `0amv_signals.csv` 的 `chg_pct` 列同口径）。
**不是**"当日分时首尾之比" —— 那个是当日振幅，不是涨跌幅。

前收从哪来
----------
指南针运行时会**独占锁住** `day.vdat`（普通 open / copy 都读不到），
所以前收必须在**启动指南针之前**取好。取数顺序：
`resolve_prev_close()` → 再 `_start_fetch()`。

跨重启去重
----------
看板被 keepalive 反复重启（计划任务每 5 分钟一次），
内存里的"今天推过了"标记会丢 → 状态**落盘** `logs/oamv_push_state.json`。
先例：`logs/alert_dedupe.json`、`logs/keepalive_notify.json`。

导入无副作用
------------
不起线程、不发网络请求、不读文件 —— 所有动作都在函数里。
（`tools/smoke_test.py` 的硬约束：import 不能有副作用）
"""

import json
import logging
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone, timedelta

__all__ = [
    "loop", "status", "resolve_prev_close", "resolve_today_close",
    "compute_change_pct", "read_intraday_snapshot", "push_intraday", "push_close",
]

logger = logging.getLogger("oamv_push")

BJ_TZ = timezone(timedelta(hours=8))

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(PROJECT_DIR, "logs")
STATE_FILE = os.path.join(LOG_DIR, "oamv_push_state.json")
FETCH_STDERR_LOG = os.path.join(LOG_DIR, "oamv_fetch.stderr.log")
# 2026-12-24 实验：每日记录「采集时间 / 推送时间 / 数据时点 / 收盘核对」到 JSONL
EXPERIMENT_LOG = os.path.join(LOG_DIR, "oamv_push_experiment.jsonl")

# 指南针 0AMV 工具集所在目录（独立仓库，不公开）
COMPASS_0AMV_DIR = os.environ.get(
    "COMPASS_0AMV_DIR",
    r"C:\Users\openclaw\Desktop\win_WorkSpace_ClaudeCode\compass_0amv")

OAMV_CODE = "Z_SK0AMV"
OAMV_CN_NAME = "活跃市值"

# 取数脚本产出的分时快照
INTRADAY_SNAPSHOT = os.path.join(COMPASS_0AMV_DIR, "logs", "0amv_intraday_latest.json")
# 单次启动会话状态（intraday_0amv.py --hold-for-daily 写）
SESSION_FILE = os.path.join(COMPASS_0AMV_DIR, "logs", "0amv_session.json")
# 指南针每日任务落的日线快照（day.vdat 被锁时的兜底）
DAILY_SNAPSHOT = os.path.join(COMPASS_0AMV_DIR, "snapshots",
                              "snapshot_%s.json" % OAMV_CODE)
# 指南针每日任务导出的 CSV（最后的兜底）
DAILY_CSV = os.path.join(COMPASS_0AMV_DIR, "%s_%s.csv" % (OAMV_CODE, OAMV_CN_NAME))

DEFAULT_FETCH_START_AT = "14:30"
DEFAULT_INTRADAY_AT = "14:45"
DEFAULT_CLOSE_AT = "15:01"
# 单次启动会话（--hold-for-daily）在 15:00:30 会先优雅退出写 cde（末点 15:00:00 =
# 精确收盘），15:01 收盘推送读到的就是 cde 精准收盘；随后会话热重启指南针继续
# 持有到日线同步完（~15:41）再退出。
# 这里等待截止与收盘时刻相同（15:01）= 推送到点就读（cde 已在 15:00:30 写好）；
# 若某天 cde 没写出就退回 fde 分时快照（末点 14:58:59，差 ~0.01–0.04pp）。
DEFAULT_CLOSE_WAIT_UNTIL = "15:01"
# 取数脚本的盘中轮询结束时刻（2026-12-24 起 = 15:00）：
# 到此后不再轮询 fde，等 15:00:30 优雅退出写 `.cde`（精确收盘，末点 15:00:00）
# 供 15:01 收盘推送读取；随后 15:01:40 会话会热重启指南针继续持有到当日日线就绪
# （~15:41）并原地同步。
DEFAULT_FETCH_END_AT = "15:00"


# ============================================================
# 配置（每次读 —— 改 .env 后重启看板即生效）
# ============================================================

def _cfg():
    def _t(name, default):
        v = (os.environ.get(name, "") or "").strip()
        return v or default

    try:
        grace = int(float(os.environ.get("OAMV_PUSH_GRACE_SEC", "300")))
    except (TypeError, ValueError):
        grace = 300
    try:
        retry = int(os.environ.get("OAMV_PUSH_RETRY", "2"))
    except (TypeError, ValueError):
        retry = 2
    return {
        "enabled": (os.environ.get("OAMV_PUSH_ENABLED", "1") or "1").strip() != "0",
        "fetch_start_at": _t("OAMV_FETCH_START_AT", DEFAULT_FETCH_START_AT),
        "intraday_at": _t("OAMV_PUSH_INTRADAY_AT", DEFAULT_INTRADAY_AT),
        "close_at": _t("OAMV_PUSH_CLOSE_AT", DEFAULT_CLOSE_AT),
        "fetch_end_at": _t("OAMV_FETCH_END_AT", DEFAULT_FETCH_END_AT),
        "close_wait_until": _t("OAMV_PUSH_CLOSE_WAIT_UNTIL", DEFAULT_CLOSE_WAIT_UNTIL),
        "grace_sec": max(0, grace),
        "retry": max(0, retry),
    }


def _at(hhmm, now=None):
    """'14:45' -> 今天的 datetime（北京时间）。格式不对返回 None"""
    try:
        hh, mm = str(hhmm).split(":")
        hh, mm = int(hh), int(mm)
    except Exception:
        return None
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return None
    now = now or _now()
    return now.replace(hour=hh, minute=mm, second=0, microsecond=0)


def _now():
    """当前北京时间（naive）"""
    return datetime.now(BJ_TZ).replace(tzinfo=None)


def _today_str():
    return _now().strftime("%Y-%m-%d")


def _today_int():
    return _now().strftime("%Y%m%d")


# ============================================================
# 交易日判断（复用 alert_monitor 的交易日历）
# ============================================================

def _is_trading_day(now=None):
    """今天是不是 A 股交易日。

    **懒加载 alert_monitor** —— 它 import 了 feishu_push 等一堆东西，
    本模块要保证"import 无副作用"，所以不在模块级拉进来。
    顺带一提：alert_monitor 自己不 import stock_dashboard，不会成环。
    """
    now = now or _now()
    try:
        import alert_monitor
        return alert_monitor.is_trading_day(now)
    except Exception as e:
        logger.warning("交易日历不可用，降级为只判 weekday: %s", e)
        return now.weekday() <= 4


# ============================================================
# 状态（跨重启去重）
# ============================================================

def _load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_state(data):
    """原子写（tmp + replace）：文件损坏 = 去重失效 = 会重推"""
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, STATE_FILE)
        return True
    except Exception as e:
        logger.warning("写 0AMV 推送状态失败: %s", e)
        return False


# ============================================================
# 指南针数据读取
# ============================================================

def _load_compass_dds():
    """导入 compass_dds（懒加载，失败返回 None）"""
    try:
        if COMPASS_0AMV_DIR not in sys.path:
            sys.path.insert(0, COMPASS_0AMV_DIR)
        import compass_dds
        return compass_dds
    except Exception as e:
        logger.warning("无法加载 compass_dds (%s): %s", COMPASS_0AMV_DIR, e)
        return None


def _records_from_daily_series():
    """实时 day.vdat 的日线序列（指南针锁着文件时返回 []）"""
    mod = _load_compass_dds()
    if mod is None:
        return []
    try:
        recs = mod.CompassDDS().series(OAMV_CODE)
    except Exception as e:
        logger.warning("读 0AMV 日线失败: %s", e)
        return []
    return [{"date": r["date"], "close": r["close"]} for r in recs]


def _records_from_snapshot():
    """指南针每日任务落的日线快照（compass_0amv/snapshots/snapshot_*.json）"""
    try:
        with open(DAILY_SNAPSHOT, "r", encoding="utf-8") as f:
            d = json.load(f)
        recs = d.get("records") or []
        return [{"date": r.get("date"), "close": r.get("close")} for r in recs]
    except Exception:
        return []


def _records_from_csv():
    """指南针每日任务导出的 CSV（最后的兜底）"""
    try:
        import csv
        out = []
        with open(DAILY_CSV, "r", encoding="utf-8", newline="") as f:
            for row in csv.DictReader(f):
                try:
                    out.append({"date": int(row["date"]),
                                "close": float(row["close"])})
                except (KeyError, TypeError, ValueError):
                    continue
        return out
    except Exception:
        return []


def resolve_prev_close(today_int=None):
    """取"上一个交易日的收盘价"（前收）。

    候选源（指南针锁住 day.vdat 时自动退到后面两个）：
      1. 实时 day.vdat
      2. snapshots/snapshot_Z_SK0AMV.json（每日 15:30 任务落的盘）
      3. Z_SK0AMV_活跃市值.csv

    取 **date < today 的最后一条** —— 不能简单取"最后一条"，
    因为 day.vdat 里可能已经有今天那根（服务端算得快）。

    返回 {"value": float, "date": int, "source": str}；取不到返回 None。
    """
    today_int = int(today_int or _today_int())
    sources = (
        ("day.vdat", _records_from_daily_series()),
        ("snapshot", _records_from_snapshot()),
        ("csv", _records_from_csv()),
    )
    best = None
    for name, recs in sources:
        if not recs:
            continue
        for r in recs:
            try:
                d = int(r["date"])
                c = float(r["close"])
            except (TypeError, ValueError):
                continue
            if d >= today_int or not c:
                continue
            if best is None or d > best["date"]:
                best = {"value": c, "date": d, "source": name}
    return best


def _close_from_cde():
    """指南针 `.cde` 里的**精确收盘价**（末点 = 15:00:00 那根）。

    为什么这个源最准（2026-12-10 实测，是收盘值对不上的根因）：
      `Temp\\Z_SK0AMV__.cde` 的末点就是**当天真实收盘**，与 day.vdat 的日线收盘
      **位位相同**：
        - 2026-08-27：cde 末点 191409.0 == day.vdat 20260827 收盘 191409.0
        - 2026-12-10：cde 末点(time=150000) 146196.2031 → 涨跌幅 **+1.19%**，
          与指南针界面显示完全一致
      而 fde 的分时**只到 14:58:59**（比真实收盘差 0.01pp），且指南针**不会
      自动刷新已打开视图的分时** —— 实测 14:38 打开视图后 fde 一直冻在
      14:37:59，直到 42 分钟后的收尾都没动过 ⇒ 收盘推送当时推的是 40 分钟前的值。

    ⚠️ 两个前提：
      ① cde **只在指南针客户端退出时写入** —— 取数脚本必须**优雅退出**
         （`refresh_0amv.stop_compass_graceful()`），`taskkill /F` 强杀写不出来。
         这也是 2026-12-10 之前 cde 一直停在 2026-08-27 的原因。
      ② 末点时间必须够晚（>= 14:59）—— 客户端若在盘中早退，cde 里的末点
         是当时的分时值，不是收盘值（而头部日期却是今天，很容易误认）。

    返回 {"value", "date", "source", "last_time_text"} 或 None。
    """
    mod = _load_compass_dds()
    if mod is None:
        return None
    try:
        info = mod.CompassDDS().intraday_cde(OAMV_CODE)
    except Exception as e:
        logger.warning("读 0AMV cde 失败: %s", e)
        return None
    if not info:
        return None
    pts = info.get("points") or []
    if not pts:
        return None
    last = pts[-1]
    try:
        value = float(last.get("value"))
        date = int(info.get("date"))
        t = int(last.get("t"))
    except (TypeError, ValueError):
        return None
    if not value or not date:
        return None
    # 末点必须够晚（>= 14:59），否则是盘中早退留下的半截数据
    if t < 145900:
        logger.warning("cde 末点时间过早(%s)，不当作收盘价", last.get("time"))
        return None
    return {"value": value, "date": date, "source": "cde",
            "last_time_text": last.get("time")}


def resolve_today_close(today_int=None):
    """取**今天**的收盘价。取不到返回 None。

    候选源（按准确度排序）：
      1. **cde** —— 客户端退出时写的完整分时，末点就是精确收盘价
         （与 day.vdat 日线收盘位位相同；15:15 时 day.vdat 还没有今天那根）
      2. day.vdat —— 日线里的今天那根
      3. snapshot —— 每日任务落的日线快照
      4. csv —— 每日任务导出的 CSV

    与 `resolve_prev_close()` 的区别：这里要 `date == today`，那里要 `date < today`。

    ⚠️ 调用方必须自己保证"现在已收盘"（见 `_after_close()`）——
    day.vdat 里的今天那根在**盘中是实时值**，盘中拿它当"收盘价"是错的。
    """
    today_int = int(today_int or _today_int())

    cde = _close_from_cde()
    if cde and int(cde["date"]) == today_int:
        return cde

    for name, recs in (
        ("day.vdat", _records_from_daily_series()),
        ("snapshot", _records_from_snapshot()),
        ("csv", _records_from_csv()),
    ):
        for r in recs:
            try:
                d = int(r["date"])
                c = float(r["close"])
            except (KeyError, TypeError, ValueError):
                continue
            if d == today_int and c:
                return {"value": c, "date": d, "source": name}
    return None


def _cde_today_ready():
    """今天（北京）的精确收盘 `.cde` 是否已经写出（客户端优雅退出后才有）。"""
    cde = _close_from_cde()
    if not cde:
        return False
    try:
        return int(cde.get("date")) == int(_today_int())
    except (TypeError, ValueError):
        return False


def _session_holding(now=None):
    """指南针单次启动会话（intraday --hold-for-daily）是否还在持有客户端。

    会话在盘中取数后不退出，继续持有指南针等当日日线就绪并同步（~15:45），
    期间客户端不写 cde。会话每 ~15s 刷新 updated_at；文件过期（进程崩了）
    就当作不再持有，让收盘推送按普通逻辑兜底。
    """
    now = now or _now()
    try:
        with open(SESSION_FILE, "r", encoding="utf-8") as f:
            s = json.load(f)
    except Exception:
        return False
    if not isinstance(s, dict) or not s.get("holding"):
        return False
    if str(s.get("date") or "") != now.strftime("%Y%m%d"):
        return False
    try:
        upd = datetime.strptime(s.get("updated_at") or "",
                                "%Y-%m-%d %H:%M:%S")
    except Exception:
        return False
    age = (now - upd).total_seconds()
    lim = 960 if s.get("phase") == "syncing" else 120  # 同步阶段 ~3 分钟不刷 updated_at
    return -5 <= age <= lim


def _after_close(now=None):
    """现在是否已过 A 股收盘（北京时间 15:00）"""
    now = now or _now()
    close_at = _at("15:00", now)
    return bool(close_at) and now >= close_at


def read_intraday_snapshot():
    """读取数脚本落的分时快照。返回 dict 或 None"""
    try:
        with open(INTRADAY_SNAPSHOT, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except Exception:
        return None


# ============================================================
# 涨跌幅
# ============================================================

def compute_change_pct(value, prev_close):
    """涨跌幅 % = (值 / 前收 - 1) * 100。前收无效返回 None"""
    try:
        v = float(value)
        p = float(prev_close)
    except (TypeError, ValueError):
        return None
    if not p:
        return None
    return (v / p - 1.0) * 100.0


def _fmt_num(v):
    try:
        return "{:,.2f}".format(float(v))
    except (TypeError, ValueError):
        return "-"


def _fmt_pct(v):
    try:
        return "{:+.2f}%".format(float(v))
    except (TypeError, ValueError):
        return "-"


def _date_text(d):
    """int YYYYMMDD -> 'YYYY-MM-DD'"""
    try:
        s = str(int(d))
        return "%s-%s-%s" % (s[:4], s[4:6], s[6:8])
    except (TypeError, ValueError):
        return "-"


# ============================================================
# 推送
# ============================================================

def _push_market_card(title, snap, prev, level_ok=True, source=None):
    """推一张行情卡片。返回 True=推送成功入队

    2026-12-07 精简（第二次）：**只留涨跌幅**。
    当前值 / 前收 / 数据时点 / 数据日期 / 数据来源 / 副标题全部不上卡 ——
    涨跌幅是这条推送唯一要人看的东西，其余都能在看板和
    `/api/oamv/push-status` 查到。

    ⚠️ 别为了"信息完整"把字段加回来：这条一天只推两次，
    用户要的是一眼扫到涨跌，不是读一张表。
    """
    import feishu_push

    value = snap.get("last_value")
    prev_value = (prev or {}).get("value")
    chg = compute_change_pct(value, prev_value)
    if chg is None:
        return False
    fields = [("涨跌幅", _fmt_pct(chg))]
    return bool(feishu_push.notify_market(
        title, "", fields, up=(chg >= 0)))


def _push_failure(reason):
    """取数失败 → 推一张告警卡（level=error）

    2026-12-07 精简：只留**原因**一行。前收/数据时点/排查路径都进日志和
    `state["last_error"]`，卡片上不铺开 —— 失败要看的是"为什么"，其余都是噪音。
    """
    import feishu_push
    return bool(feishu_push.notify_system(
        "⚠️ 活跃市值取数失败", ["原因：%s" % reason], level="error"))


def _gather_for_push(kind):
    """取一次数据用于推送。

    返回 (ok, snap, prev, reason)
      ok=True  → snap/prev 都有，可以算涨跌幅
      ok=False → reason 说明为什么不行
    """
    prev = resolve_prev_close()
    if not prev:
        return False, None, None, "取不到前收盘价（day.vdat / 快照 / CSV 都没有可用数据）"

    snap = read_intraday_snapshot()
    if not snap:
        return False, None, prev, "取数脚本还没产出分时快照（指南针可能没起来或视图没打开）"

    try:
        snap_date = int(snap.get("date") or 0)
    except (TypeError, ValueError):
        snap_date = 0
    if snap_date != int(_today_int()):
        return False, snap, prev, ("分时数据不是今天的（是 %s）—— 取数没成功"
                                   % _date_text(snap_date))
    if not snap.get("last_value"):
        return False, snap, prev, "分时快照里没有有效值"
    return True, snap, prev, ""


def _gather_for_close():
    """收盘推送取数。返回 (ok, snap, prev, reason, source)

    数据源优先级（**日线优先**）：

      ① 日线里的今天那根 → **真实收盘价**
      ② 分时快照（fde）  → 兜底

    为什么日线优先：fde 的分时**只到 14:58:59，不是真实收盘**
    （`compass_dds.py:264` 实测：fde 末值与 day.vdat 收盘差 0.019%）。
    推"当日收盘"却用 14:58:59 的值，涨跌幅会差一点点。

    为什么需要兜底：15:15 时取数脚本还开着指南针（跑到 15:20），
    **day.vdat 被独占锁住读不到** —— 这时只能退到 fde。反过来，
    GUI 自动化失手（登录竞态、视图没开起来）会让 fde 停在昨天，
    那时只要锁已释放就能从日线拿到真收盘。两条路互相兜底，
    不会再因为其中一条断了就推失败卡。
    """
    prev = resolve_prev_close()
    if not prev:
        return (False, None, None,
                "取不到前收盘价（day.vdat / 快照 / CSV 都没有可用数据）", "")

    # 只有已收盘才敢用日线的"今天那根" —— 盘中它是实时值，不是收盘价
    if _after_close():
        today = resolve_today_close()
        if today:
            snap = {"last_value": today["value"],
                    "last_time_text": today.get("last_time_text") or "收盘",
                    "date": today["date"]}
            src = today["source"]
            label = {
                "cde": "指南针 0AMV cde（客户端退出时写出，末点即精确收盘）",
                "day.vdat": "指南针 0AMV 日线（day.vdat）",
                "snapshot": "指南针 0AMV 日线快照",
                "csv": "指南针 0AMV CSV",
            }.get(src, src)
            return (True, snap, prev, "", label)

    ok, snap, _prev2, reason = _gather_for_push("close")
    if ok:
        return (True, snap, prev, "",
                "指南针 0AMV 分时（fde，止于 14:58:59）")
    return False, snap, prev, reason, ""


def _intraday_ready():
    """分时快照是否已是今天的有效数据"""
    snap = read_intraday_snapshot()
    if not snap:
        return False
    try:
        return int(snap.get("date") or 0) == int(_today_int()) \
            and bool(snap.get("last_value"))
    except (TypeError, ValueError):
        return False


def _intraday_fresh(now=None, max_age_sec=95):
    """分时快照的数据时点是否足够新（默认 95 秒内）。

    2026-12-24 实验：fde 不会自动更新，原来 5 分钟才强制刷新一次，14:45 推送
    可能拿到 14:39:59 的旧值。取数脚本现在在 14:45:00 专门刷新一次（拿到
    14:44:59），这里再要求快照时点够新才推，保证 14:45 推的是即时值。
    """
    snap = read_intraday_snapshot()
    if not snap:
        return False
    try:
        dt = datetime.strptime(
            str(int(snap.get("date") or 0)) + " " + str(snap.get("last_time_text") or ""),
            "%Y%m%d %H:%M:%S")
    except Exception:
        return False
    age = ((now or _now()) - dt).total_seconds()
    return -5 <= age <= max_age_sec


def _close_ready():
    """收盘推送的数据是否就绪 —— 日线或分时**任一**可用即可"""
    if _after_close() and resolve_today_close():
        return True
    return _intraday_ready()


def _data_lag_sec(now, date_int, time_text):
    """数据时点相对 now 落后多少秒（解析失败返回 None）"""
    try:
        dt = datetime.strptime(
            str(int(date_int)) + " " + str(time_text), "%Y%m%d %H:%M:%S")
        return round((now - dt).total_seconds(), 1)
    except Exception:
        return None


def _secs_after(now, hhmm):
    at = _at(hhmm, now)
    return round((now - at).total_seconds(), 1) if at else None


def _record_experiment(rec):
    """实验记录 JSONL（写失败绝不影响推送）"""
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(EXPERIMENT_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _cde_file_info():
    p = os.path.join(r"C:\Compass\WavMain\Temp", "%s__.cde" % OAMV_CODE)
    try:
        st = os.stat(p)
        return {"cde_mtime": datetime.fromtimestamp(st.st_mtime, BJ_TZ).strftime(
            "%Y-%m-%d %H:%M:%S"), "cde_size": st.st_size}
    except Exception:
        return {}


def push_intraday(state=None):
    """推 14:45 的盘中实时涨跌幅。返回 (是否成功, 说明)"""
    cfg = _cfg()
    ok, snap, prev, reason = _gather_for_push("intraday")
    now = _now()
    if not ok:
        pushed = _push_failure(reason)
        _record_experiment({"date": _today_str(), "kind": "intraday",
                            "scheduled": cfg["intraday_at"],
                            "pushed_at": now.strftime("%Y-%m-%d %H:%M:%S"),
                            "ok": False, "reason": reason})
        if state is not None:
            state["last_error"] = reason
        return False, reason
    title = "📊 活跃市值 · %s 实时" % cfg["intraday_at"]
    pushed = _push_market_card(title, snap, prev)
    _record_experiment({
        "date": _today_str(), "kind": "intraday",
        "scheduled": cfg["intraday_at"],
        "pushed_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "push_delay_sec": _secs_after(now, cfg["intraday_at"]),
        "ok": bool(pushed),
        "source": snap.get("source") or "fde",
        "data_last_time": snap.get("last_time_text") or "",
        "data_date": snap.get("date"),
        "data_lag_sec": _data_lag_sec(now, snap.get("date"), snap.get("last_time_text")),
        "value": snap.get("last_value"),
        "snapshot_updated_at": snap.get("updated_at") or "",
        "prev_close": (prev or {}).get("value"),
        "change_pct": compute_change_pct(snap.get("last_value"), (prev or {}).get("value")),
    })
    if state is not None:
        state["last_error"] = "" if pushed else "推送入队失败"
        if pushed:
            state["last_pushed"] = {"kind": "intraday",
                                    "at": now.strftime("%Y-%m-%d %H:%M:%S")}
    return pushed, ("已推送 %s" % title) if pushed else "推送入队失败"


def push_close(state=None):
    """推 15:01 的当日收盘涨跌幅。返回 (是否成功, 说明)

    数据源：**日线真实收盘优先，fde 分时兜底**（见 `_gather_for_close()`）。
    """
    cfg = _cfg()
    ok, snap, prev, reason, source = _gather_for_close()
    now = _now()
    if not ok:
        pushed = _push_failure(reason)
        _record_experiment({"date": _today_str(), "kind": "close",
                            "scheduled": cfg["close_at"],
                            "pushed_at": now.strftime("%Y-%m-%d %H:%M:%S"),
                            "ok": False, "reason": reason})
        if state is not None:
            state["last_error"] = reason
        return False, reason
    title = "📊 活跃市值 · 当日收盘"
    pushed = _push_market_card(title, snap, prev, source=source)
    rec = {
        "date": _today_str(), "kind": "close",
        "scheduled": cfg["close_at"],
        "pushed_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "push_delay_sec": _secs_after(now, cfg["close_at"]),
        "seconds_after_close": _secs_after(now, "15:00"),
        "ok": bool(pushed),
        "source": source,
        "data_last_time": snap.get("last_time_text") or "",
        "data_date": snap.get("date"),
        "value": snap.get("last_value"),
        "prev_close": (prev or {}).get("value"),
        "change_pct": compute_change_pct(snap.get("last_value"), (prev or {}).get("value")),
    }
    rec.update(_cde_file_info())
    _record_experiment(rec)
    if state is not None:
        state["last_error"] = "" if pushed else "推送入队失败"
        if pushed:
            state["last_pushed"] = {"kind": "close",
                                    "at": now.strftime("%Y-%m-%d %H:%M:%S"),
                                    "source": source}
    return pushed, ("已推送 %s（%s）" % (title, source)) if pushed else "推送入队失败"


# ============================================================
# 取数进程
# ============================================================

def _start_fetch(cfg):
    """拉起 compass_0amv/intraday_0amv.py（后台，detached）"""
    script = os.path.join(COMPASS_0AMV_DIR, "intraday_0amv.py")
    if not os.path.exists(script):
        logger.warning("取数脚本不存在: %s", script)
        return False
    cmd = [sys.executable, script,
           "--until", cfg["fetch_end_at"],
           "--interval", "15",
           # ⭐ 单次启动会话（2026-12-17）：14:30 启动后一直持有指南针，
           #    盘中取数到 fetch_end_at 后不退出，等当日日线就绪 → 原地完成
           #    日线同步 → 优雅退出（写 cde）。一天只启动指南针一次。
           "--hold-for-daily"]
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        err = open(FETCH_STDERR_LOG, "ab")
        kwargs = {"cwd": COMPASS_0AMV_DIR, "stdout": subprocess.DEVNULL,
                  "stderr": err, "stdin": subprocess.DEVNULL}
        if os.name == "nt":
            # 不要弹黑框
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.Popen(cmd, **kwargs)
        logger.info("已拉起 0AMV 取数: %s", " ".join(cmd))
        return True
    except Exception as e:
        logger.warning("拉起 0AMV 取数失败: %s", e)
        return False


# ============================================================
# 调度
# ============================================================

def _tick():
    """跑一次调度检查。返回 True=状态有变化（需要落盘）"""
    cfg = _cfg()
    if not cfg["enabled"]:
        return False
    now = _now()
    if not _is_trading_day(now):
        return False

    day = _today_str()
    st = _load_state()
    if st.get("day") != day:
        st = {"day": day}
    changed = False

    # ① 到点起取数（**先取前收再启指南针** —— 指南针一开 day.vdat 就被锁）
    fetch_at = _at(cfg["fetch_start_at"], now)
    fetch_end = _at(cfg["fetch_end_at"], now)
    if fetch_at and now >= fetch_at and not st.get("fetch_started"):
        prev = resolve_prev_close()
        st["prev_close"] = prev or {}
        st["fetch_started"] = True
        changed = True
        if fetch_end and now >= fetch_end:
            # 取数窗口已经关了（机器关机/休眠错过，醒来时已过 fetch_end_at）
            # → 别再启指南针：那时候开视图也拿不到当天的盘中数据，纯浪费。
            # 但**推送照常补**（下面的 ② ③ 照跑）—— 宁可推一张失败告警卡，
            # 也别让用户以为今天这条推送被静默吞了。
            st["fetch_started_ok"] = False
            st["last_error"] = ("错过取数窗口（%s 已过，机器可能关机/休眠过）"
                                % cfg["fetch_end_at"])
            print("[oamv-push] %s 已过取数窗口 %s，跳过取数"
                  % (now.strftime("%H:%M:%S"), cfg["fetch_end_at"]), flush=True)
        else:
            st["fetch_started_at"] = now.strftime("%Y-%m-%d %H:%M:%S")
            ok = _start_fetch(cfg)
            st["fetch_started_ok"] = bool(ok)
            if not ok:
                st["last_error"] = "取数脚本拉起失败"
            print("[oamv-push] %s 起取数（前收 %s）" % (
                now.strftime("%H:%M:%S"),
                "%s @%s" % (_fmt_num(prev["value"]), _date_text(prev["date"]))
                if prev else "未取到"), flush=True)

    # ② 14:45 盘中实时
    changed |= _maybe_push(now, cfg, st, "intraday")

    # ③ 15:01 当日收盘
    changed |= _maybe_push(now, cfg, st, "close")

    if changed:
        _save_state(st)
    return changed


def _maybe_push(now, cfg, st, kind):
    """到点就推。给一段宽限期让取数脚本赶上，宽限期内数据没到就再等等。"""
    at = _at(cfg["intraday_at" if kind == "intraday" else "close_at"], now)
    if not at or now < at:
        return False
    if st.get("pushed_%s" % kind):
        return False

    # 宽限期：取数要启指南针 + 开视图 + 下数据，2-4 分钟很正常
    deadline = at + timedelta(seconds=cfg["grace_sec"])
    if now < deadline:
        # 盘中：快照必须是今天且够新（14:44:59 那根）；
        # 收盘：日线或分时任一就绪即可（两条路互相兜底）
        if kind == "intraday":
            ready = _intraday_ready() and _intraday_fresh(now)
        else:
            ready = _close_ready()
        if not ready:
            return False   # 还没到点交付 —— 下一轮再试

    # ⭐ 单次启动会话（2026-12-17）：指南针从 14:30 一直持有到日线同步完（~15:45）
    # 才优雅退出，只有那时客户端才写出当天的 .cde（精确收盘）。会话还持有客户端、
    # cde 尚未写出时，收盘推送**等**它退出（最多等到 close_wait_until=17:15），
    # 避免退回到只到 14:58:59 的 fde 口径。拿不到 cde 或会话已结束/过期则照常推。
    if kind == "close" and not _cde_today_ready():
        wait_until = _at(cfg["close_wait_until"], now)
        if _session_holding(now) and wait_until and now < wait_until:
            return False

    fn = push_intraday if kind == "intraday" else push_close
    ok, msg = fn(st)
    st["pushed_%s" % kind] = True
    print("[oamv-push] %s %s: %s" % (now.strftime("%H:%M:%S"), kind, msg), flush=True)
    return True


def loop(interval=20, stop_event=None):
    """定时线程：每 interval 秒检查一次是否到点。

    与 daily_snapshot_loop 同一套写法：用 stop_event.wait 而不是 sleep，
    这样 stop_event.set() 能立刻唤醒它（关停时 join 不用等满一个周期）。
    """
    print("[oamv-push] started, interval=%ds" % interval, flush=True)
    if stop_event is None:
        stop_event = threading.Event()
    if stop_event.wait(timeout=30):
        return
    while not stop_event.is_set():
        try:
            _tick()
        except Exception as e:
            logger.warning("[oamv-push] error: %s", e)
            print("[oamv-push] error: %s" % e, flush=True)
        if stop_event.wait(timeout=interval):
            break
    print("[oamv-push] stopped", flush=True)


# ============================================================
# 状态查询（给 /api/oamv/push-status 用）
# ============================================================

def status():
    """今天推没推、用的什么数据、前收多少 —— 供 API 端点展示"""
    cfg = _cfg()
    st = _load_state()
    snap = read_intraday_snapshot()
    prev = st.get("prev_close") or {}
    out = {
        "ok": True,
        "enabled": cfg["enabled"],
        "schedule": {
            "fetch_start_at": cfg["fetch_start_at"],
            "intraday_at": cfg["intraday_at"],
            "close_at": cfg["close_at"],
            "fetch_end_at": cfg["fetch_end_at"],
            "close_wait_until": cfg["close_wait_until"],
            "grace_sec": cfg["grace_sec"],
        },
        "day": st.get("day"),
        "is_trading_day": _is_trading_day(),
        "fetch_started": bool(st.get("fetch_started")),
        "fetch_started_ok": st.get("fetch_started_ok"),
        "pushed_intraday": bool(st.get("pushed_intraday")),
        "pushed_close": bool(st.get("pushed_close")),
        "last_pushed": st.get("last_pushed"),
        "last_error": st.get("last_error") or "",
        "prev_close": prev or None,
        "today_close": (resolve_today_close() if _after_close() else None),
        "intraday_snapshot": {
            "date": (snap or {}).get("date"),
            "last_time_text": (snap or {}).get("last_time_text"),
            "last_value": (snap or {}).get("last_value"),
            "updated_at": (snap or {}).get("updated_at"),
        } if snap else None,
        "session_holding": _session_holding(),
        "cde_today_ready": _cde_today_ready(),
        "snapshot_file": INTRADAY_SNAPSHOT,
        "state_file": STATE_FILE,
    }
    return out
