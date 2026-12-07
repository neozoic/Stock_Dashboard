"""
自选提醒 —— 边沿状态机 + 事件流
=================================

**只做状态读写和纯判定**，不 import tdx_client / stock_dashboard / feishu_push。
顶层只依赖 `json` / `os` / `threading` / `datetime`，零网络、零线程启动。

## 边沿触发（用户 2026-12-07 定的口径）

提醒在**条件从「不满足」变成「满足」的那一刻**发一次；一直满足期间不重复。
状态文件只记「上一次评估时是否满足」，不记任何数值。

```
  10:05  涨幅 4.2%  → 不满足   edge=False
  10:10  涨幅 5.3%  → 变成满足  edge=False → True   ⇒ 提醒 ①
  10:15  涨幅 5.6%  → 仍满足    edge=True  → True   ⇒ 不提醒
  10:25  涨幅 4.8%  → 回落      edge=True  → False  ⇒ 不提醒
  10:30  涨幅 5.4%  → 再次满足  edge=False → True   ⇒ 提醒 ②
```

**跨天不清空** —— 「上次是否满足」本来就是跨天连续的状态（收盘后到次日开盘前不变）。
所以**没有 `day` 字段、没有 rollover**：第二天若仍满足，不会重复推。

### 三条铁律

1. **key 只含 `code|type`，绝不含数值。**
   `alert_monitor.py:281-283` 的血泪教训：带上会漂移的 price 之后，
   那个去重从上线起就没生效过，一只票一天被推了 22 遍。
2. **取不到数据 ≠ 条件不满足。**
   判定函数返回 `None` 时，`edge[key]` **保持原值不动**。
   误把「取不到」写成 `edge[key] = False`，下一轮取到数时会造出一个
   **假边沿**（False → True）→ 误报。这是整个状态机最容易写错的一行。
3. **状态落盘与推送解耦。**
   `edge` 是「条件状态」不是「已推送记录」，所以**推送失败不回滚** ——
   飞书没配好/队列满时 `notify_*` 返回 False，但那不代表条件不满足；
   而且 `notify_*` 的返回值只代表**入队成功**、队列满会静默丢弃，
   根本无从判断「送达」。宁可漏一条，不可刷屏。

## 文件

| 文件 | 内容 | 坏了怎么办 |
|---|---|---|
| `logs/remind_state.json` | `{"version":1,"updated_at":...,"edge":{key:bool}}` | **当空处理**，不抛 |
| `logs/remind_events.json` | `{"version":1,"seq":N,"events":[...]}` 环形留 200 条 | **当空处理**，不抛 |

⚠️ 两个文件**只能由看板进程写**（`logs/*.json` 只有进程内锁，没有跨进程锁，
`watchlist_store.py:51` 记过这一点）—— 别和独立进程的 `tools/dashboard_watchdog.py` 共用。

⚠️ 读失败**当空**而不是抛异常：提醒状态丢了的后果只是「今天可能重推一次」，
不是数据损失。`watchlist.json` 那套「改名保留 + 抛 `WatchlistCorrupted`」
是给**用户数据**用的，这里照搬会让整个提醒功能因为一个坏文件停摆。
"""

import json
import os
import threading
from datetime import datetime, timezone, timedelta

__all__ = [
    "STATE_FILE", "EVENTS_FILE", "MAX_EVENTS", "DEFAULT_LIMIT", "MAX_LIMIT",
    "edge_key", "load_state", "save_state", "apply_edge",
    "append_events", "read_events", "event_cursor",
]

BJ_TZ = timezone(timedelta(hours=8))

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(PROJECT_DIR, "logs")
STATE_FILE = os.path.join(LOG_DIR, "remind_state.json")
EVENTS_FILE = os.path.join(LOG_DIR, "remind_events.json")

MAX_EVENTS = 200        # 事件环形保留条数
DEFAULT_LIMIT = 20      # since 缺省时返回最近多少条
MAX_LIMIT = 100         # limit 上限

_LOCK = threading.RLock()


def _now_str():
    return datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")


# ============================================================
# 边沿状态
# ============================================================

def edge_key(code, remind_type):
    """边沿状态的 key。

    ⚠️ **只有 code 和类型**。绝不能把涨幅 / J 值 / 阈值拼进来 ——
    那些值每次轮询都在变，拼进 key 等于每次都是新 key，边沿检测永久失效。
    """
    return "%s|%s" % (code, remind_type)


def _empty_state():
    return {"version": 1, "updated_at": None, "edge": {}}


def load_state(path=None):
    """读边沿状态。**任何失败都当空**（不抛）。

    为什么不像 `watchlist_store.load()` 那样抛：
    提醒状态丢了 = 今天可能重推一次，不是用户数据损失。
    抛异常会让整个提醒功能因为一个坏 JSON 停摆，得不偿失。
    """
    path = path or STATE_FILE
    with _LOCK:
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return _empty_state()
        if not isinstance(data, dict):
            return _empty_state()
        edge = data.get("edge")
        if not isinstance(edge, dict):
            edge = {}
        # 只收 `code|type` 形状的 key + bool 值。
        # 混入 str/数字值会让边沿判定变成玄学；非法 key（手改文件、JSON 把 int 键
        # 转成 "7"）虽然永远匹配不上真 key，但会一直堆在文件里 —— 直接丢掉。
        clean = {}
        for k, v in edge.items():
            if isinstance(k, str) and "|" in k and isinstance(v, bool):
                clean[k] = v
        return {"version": 1, "updated_at": data.get("updated_at"), "edge": clean}


def save_state(state, path=None):
    """原子写（tmp + os.replace）。失败返回 False，**不抛**。

    写失败的后果是「下一轮可能重推」，所以只记日志、不中断循环。
    """
    path = path or STATE_FILE
    with _LOCK:
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            out = {
                "version": 1,
                "updated_at": _now_str(),
                "edge": dict(state.get("edge") or {}),
            }
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(out, f, ensure_ascii=False, indent=1)
            os.replace(tmp, path)
            return True
        except OSError:
            return False


def apply_edge(state, key, ok):
    """把一次评估结果并进状态，返回**本次是否触发提醒**。

    `ok` 语义（由 `remind_calc` 的判定函数给出）：
      * `True` / `False` —— 条件确实被评估了
      * `None`          —— **取不到数据 / 待定类型 / 预热不足**，不评估

    `ok is None` 时**什么都不改**（铁律 2）：既不更新 `edge` 也不触发。
    返回 `(fired, changed)`：
      * `fired`   —— 本次是否应该发提醒（边沿 False→True）
      * `changed` —— `edge` 是否被写过（用于决定要不要落盘）
    """
    if ok is None:
        return False, False
    prev = bool(state["edge"].get(key))
    now = bool(ok)
    state["edge"][key] = now
    return (now and not prev), (now != prev)


# ============================================================
# 事件流（给 web toast 用）
# ============================================================

def _empty_events():
    return {"version": 1, "seq": 0, "events": []}


def _load_events(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return _empty_events()
    if not isinstance(data, dict) or not isinstance(data.get("events"), list):
        return _empty_events()
    try:
        seq = int(data.get("seq") or 0)
    except (TypeError, ValueError):
        seq = 0
    return {"version": 1, "seq": seq, "events": data["events"]}


def append_events(items, path=None):
    """追加提醒事件（id 单调递增、跨重启连续）。返回新事件列表（含 id）。

    `items` 每项：`{code, name, type, title, detail, up, feishu}`，
    缺 `ts` 自动补北京时间。

    环形保留最近 `MAX_EVENTS` 条 —— 200 条 × ~200B ≈ 40KB，不会无限长。
    """
    path = path or EVENTS_FILE
    if not items:
        return []
    with _LOCK:
        data = _load_events(path)
        seq = data["seq"]
        out = []
        ts = _now_str()
        for it in items:
            if not isinstance(it, dict):
                continue
            seq += 1
            ev = {
                "id": seq,
                "ts": it.get("ts") or ts,
                "code": it.get("code") or "",
                "name": it.get("name") or "",
                "type": it.get("type") or "",
                "title": it.get("title") or "",
                "detail": it.get("detail") or "",
                "up": it.get("up"),
                "feishu": bool(it.get("feishu")),
            }
            data["events"].append(ev)
            out.append(ev)
        if len(data["events"]) > MAX_EVENTS:
            data["events"] = data["events"][-MAX_EVENTS:]
        data["seq"] = seq
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=1)
            os.replace(tmp, path)
        except OSError:
            # 写失败不影响「已经触发过」这个事实 —— 调用方拿到的 out 仍然有效
            pass
        return out


def event_cursor(path=None):
    """当前最大事件 id（前端首次打开时用来对齐游标）"""
    return _load_events(path or EVENTS_FILE)["seq"]


def read_events(since=None, limit=None, path=None):
    """读 `id > since` 的事件。返回 `(events, last_id, reset)`。

    | since | 行为 |
    |---|---|
    | `None` | 返回最近 `DEFAULT_LIMIT` 条（前端首次打开） |
    | 正常数字 | 返回 `id > since`，最多 `limit` 条 |
    | **大于 `last_id`** | 返回空 + **`reset=True`** + `last_id` |

    ⚠️ `reset` 分支是必须的：前端游标可能来自旧进程、或事件被环形裁剪掉了。
    这时**绝不能回放全部历史**（会一次弹 200 条把屏幕刷满），
    只让前端把游标对齐到 `last_id`。

    `since` 非数字时返回 `(None, last_id, False)`，由调用方回 400。
    """
    path = path or EVENTS_FILE
    data = _load_events(path)
    last_id = data["seq"]
    events = data["events"]

    if limit is None:
        limit = DEFAULT_LIMIT
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = DEFAULT_LIMIT
    limit = max(1, min(limit, MAX_LIMIT))

    if since is None:
        return events[-limit:], last_id, False

    try:
        since_i = int(since)
    except (TypeError, ValueError):
        return None, last_id, False

    if since_i > last_id:
        return [], last_id, True
    picked = [e for e in events if isinstance(e, dict)
              and isinstance(e.get("id"), int) and e["id"] > since_i]
    return picked[:limit], last_id, False
