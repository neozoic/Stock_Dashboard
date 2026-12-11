"""
自选监控的数据层
================

自选清单 + 买卖操作记录 + 移动加权平均成本。

**为什么独立成模块**：`tools/smoke_test.py` 的硬约束是「绝不能 import
stock_dashboard / tdx_client」（模块导入会 init+close 一个通达信 TQ 槽位，
烧光 4 个就再也起不来）。成本计算这类纯逻辑放这里，冒烟测试才能直接 import 验证。

数据文件：`logs/watchlist.json`（已 gitignore）

```json
{
  "version": 1,
  "updated_at": "2026-12-07 10:12:33",
  "items": [
    {"code": "600519.SH", "name": "贵州茅台", "kind": "stock",
     "added_at": "...", "qty": 1500, "cost": 11.0,
     "remind": ["gain_sum", "kdj_j"],
     "ops": [{"id": "op-...", "date": "2026-12-05", "side": "buy",
              "qty": 1000, "price": 10.0, "note": "",
              "created_at": "...", "seq": 1}]}
  ]
}
```

`qty` / `cost` 是**派生字段** —— 每次写入后由 `_recompute(ops)` 重算落盘，
唯一真相源是 `ops`。

`remind` 是**提醒类型 id 数组**（2026-12-07 新增）。老数据没有这个字段，
读取一律用 `.get("remind") or []` 兜底 —— **不做版本迁移**，
`load()` 只 `setdefault("version", 1)`，加字段不用动它。
"""

import json
import math
import os
import re
import threading
from datetime import datetime, timezone, timedelta

# 提醒类型清单来自 remind_calc（纯函数模块，零副作用 —— 不会连带拉进 tdx_client）
from remind_calc import REMIND_TYPE_IDS
import remind_calc

# 加密货币（只 BTCUSDT）：支持列表的单一真相源在 crypto_source。
# 它只用标准库、不碰通达信，import 无副作用。
import crypto_source

__all__ = [
    "WatchlistError", "WatchlistCorrupted",
    "recompute", "pnl_of", "validate_op", "make_op",
    "validate_remind", "set_remind",
    "load", "save", "find_item", "add_item", "remove_item",
    "append_op", "delete_op", "position_of",
]

BJ_TZ = timezone(timedelta(hours=8))
LOG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
WATCHLIST_FILE = os.path.join(LOG_DIR, "watchlist.json")

# 进程内锁：无跨进程文件锁（项目现状），所以这个文件**只能由看板进程写**。
# 锁住 read-modify-write 全过程，否则两个并发 POST 会互相覆盖（后写的丢掉先写的 op）。
_LOCK = threading.RLock()

# 代码格式：
#   A 股/ETF  600519.SH / 510300.SH / 159915.SZ（6 位数字 + 市场）
#   港股      00700.HK / 01810.HK（**5 位数字** + .HK）
#   场外基金  005561.OT / 161725.OT（**6 位数字 + .OT**，2026-12-07 新增）
# ⚠️ 港股是 5 位不是 6 位 —— TQ 的格式校验也认 00700.HK（实测通过）。
# ⚠️ 场外基金的后缀 **.OT** 来自通达信：dsmarket.dat 里
#    `GUIMarketSet04=33,34,56,57,58` / `GUIMarketName04=开放式基金,货币型基金,...`
#    实测 `tq.get_stock_list(market='开放式基金', list_type=1)` 返回
#    `{"Code": "005561.OT", "Name": "创金红利低波A"}` —— **通达信认 .OT**，
#    而裸代码 `005561` 在 `get_market_data` 里直接不认（返回 None）。
#    所以**存 .OT 形式**，将来本地下载了数据就能直接喂 TQ。
#    搜索时用户输裸代码 005561 也要能命中（`bare` 匹配已覆盖）。
#   加密货币  BTCUSDT（币安交易对原样，**无后缀**；只认这一个 —— 2026-12-11 新增）
# ⚠️ 加密货币的数量是**小数**（0.05 个 BTC），股票的整数校验对它们不适用 ——
#    见 `validate_op(fractional=...)` / `recompute`。
_CODE_RE = re.compile(
    r"^([0-9A-Za-z]{4,10}\.(SH|SZ|BJ)|\d{5}\.HK|\d{6}(\.OT)?|BTCUSDT)$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_VALID_SIDES = ("buy", "sell")
_VALID_KINDS = ("stock", "etf", "hk", "fund", "crypto")
_QTY_DECIMALS = 8          # 加密货币数量最多 8 位小数（聪）

# ETF 代码前缀（用于 kind 缺省时猜）
_ETF_PREFIXES = ("51", "52", "56", "58", "15", "16", "18")


class WatchlistError(Exception):
    """业务错误 —— 带 HTTP 状态码与 snake_case error slug"""
    def __init__(self, status, error, message):
        super().__init__(message)
        self.status = status
        self.error = error
        self.message = message


class WatchlistCorrupted(WatchlistError):
    """数据文件损坏 —— 必须让上层明确报出来，绝不能静默当空处理"""
    def __init__(self, message):
        super().__init__(500, "watchlist_corrupted", message)


def _now_str():
    return datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")


def guess_kind(code):
    """按代码猜 stock / etf / hk / fund / crypto（仅用于 UI 徽章，不参与计算）

    ⚠️ **纯 6 位数字或 .OT 后缀 = 场外基金**（2026-12-07）。理由见 `_CODE_RE`
    的注释：通达信里场外基金就是 6 位 + `.OT`。
    """
    c = (code or "").upper()
    if crypto_source.is_crypto(c):
        return "crypto"
    if c.endswith(".HK"):
        return "hk"
    if c.endswith(".OT"):
        return "fund"
    if "." not in c and len(c) == 6 and c.isdigit():
        return "fund"
    c = c.split(".")[0]
    return "etf" if c.startswith(_ETF_PREFIXES) else "stock"


# ============================================================
# 成本计算（移动加权平均）
# ============================================================

def _op_sort_key(op):
    """排序：操作日期 → 登记序号 → 登记时刻"""
    return (op.get("date") or "", op.get("seq") or 0, op.get("created_at") or "")


def recompute(ops):
    """按 ops 重算 (数量, 成本价)。

    **移动加权平均**：买入按加权平均摊薄成本价；**卖出只减数量、不改成本价**。

    `cost` 是权威累加量（不是 total_cost）—— 卖出时**完全不碰 cost**，
    这样「卖出不改成本价」在浮点层面精确成立。若维护 total_cost 再除，
    末位会漂移 1e-12，同一标的多次操作累积后可能差 1 分钱。
    """
    qty = 0
    cost = 0.0
    for op in sorted(ops or [], key=_op_sort_key):
        # ⚠️ **不能用 int()** —— 加密货币的数量是小数（0.05 个 BTC），
        #    int() 会把它截成 0。股票的数量本来就是整数，float 运算在
        #    2^53 以内精确，行为不变。
        q = float(op["qty"])
        p = float(op["price"])
        if op["side"] == "buy":
            new_qty = round(qty + q, _QTY_DECIMALS)
            cost = round((cost * qty + p * q) / new_qty, 4)
            qty = new_qty
        else:  # sell —— 成本价一字不改
            qty = round(qty - q, _QTY_DECIMALS)
            if qty <= 0:
                qty, cost = 0, 0.0     # 清仓归零
    # 股票保持 int（JSON 里还是 1500 而不是 1500.0）；小数数量原样返回
    if float(qty).is_integer():
        qty = int(qty)
    return qty, cost


def _fmt_qty(q):
    """数量写进错误信息用：整数不带小数点，小数去掉尾随 0。"""
    try:
        f = float(q)
    except (TypeError, ValueError):
        return str(q)
    if f.is_integer():
        return "%d" % int(f)
    return ("%.*f" % (_QTY_DECIMALS, f)).rstrip("0").rstrip(".")


def pnl_of(price, cost, qty):
    """(盈亏, 盈亏比%)；算不出来返回 (None, None) —— **不能当 0**。

    盈亏比 = 浮盈或浮亏部分 / 成本 = (现价-成本)×数量 / (成本×数量) = (现价-成本)/成本
    """
    if price is None or qty <= 0 or cost <= 0:
        return None, None
    try:
        p = float(price)
    except (TypeError, ValueError):
        return None, None
    if not math.isfinite(p):
        return None, None
    return round((p - cost) * qty, 2), round((p - cost) / cost * 100, 4)


# ============================================================
# 校验
# ============================================================

def validate_code(code):
    c = (code or "").strip().upper()
    if not _CODE_RE.match(c):
        raise WatchlistError(400, "invalid_code",
                             "code 需形如 600519.SH / 510300.SH / 159915.SZ / 00700.HK / 005561 / BTCUSDT")
    return c


def validate_remind(types):
    """校验提醒类型数组，返回**去重且按声明顺序排好**的 list。

    `None` 视为清空（返回 `[]`）。空数组是合法的（= 不设任何提醒）。

    允许「待定」类型（`s1` / `brick_*`）—— 勾选状态要存下来，
    条件补上后直接生效；引擎那边查不到判定函数就当不满足，永不触发。

    ⚠️ 显式拒 `bool`（`isinstance(True, int)` 是 True）和非 str 元素 ——
    与 `validate_op` 同一套防御风格。
    """
    if types is None:
        return []
    if not isinstance(types, list):
        raise WatchlistError(400, "invalid_remind",
                             "remind 必须是数组（收到 %s）" % type(types).__name__)
    if len(types) > len(REMIND_TYPE_IDS):
        raise WatchlistError(400, "invalid_remind",
                             "提醒类型最多 %d 个" % len(REMIND_TYPE_IDS))
    for t in types:
        if not isinstance(t, str):
            raise WatchlistError(400, "invalid_remind",
                                 "提醒类型必须是字符串（收到 %s）" % type(t).__name__)
        if t not in REMIND_TYPE_IDS:
            raise WatchlistError(400, "invalid_remind", "未知的提醒类型：%s" % t)
    # 按 REMIND_TYPES 的声明顺序输出 —— 存盘稳定，前端渲染顺序也稳定
    want = set(types)
    return [t for t in REMIND_TYPE_IDS if t in want]


def validate_op(date, side, qty, price, note=None, fractional=False):
    """逐项校验，抛 WatchlistError。返回规范化后的值。

    `fractional=True`（加密货币）：数量允许小数，最多 `_QTY_DECIMALS` 位；
    股票/ETF/港股/基金仍**必须是整数**。
    """
    d = (date or "").strip()
    if not _DATE_RE.match(d):
        raise WatchlistError(400, "invalid_date", "date 需为 YYYY-MM-DD")
    try:
        datetime.strptime(d, "%Y-%m-%d")
    except ValueError:
        raise WatchlistError(400, "invalid_date", "date 不是有效日期：%s" % d)

    s = (side or "").strip().lower()
    if s not in _VALID_SIDES:
        raise WatchlistError(400, "invalid_side",
                             "side 仅支持 buy / sell（收到 %r）" % side)

    # ⚠️ isinstance(True, int) 是 True —— bool 必须显式拒
    if isinstance(qty, bool) or not isinstance(qty, (int, float)):
        raise WatchlistError(400, "invalid_qty", "qty 必须是数字")
    if not math.isfinite(qty) or qty <= 0:
        raise WatchlistError(400, "invalid_qty", "qty 必须大于 0")
    if fractional:
        q = round(float(qty), _QTY_DECIMALS)
        # 超过 8 位小数（如 0.123456789）→ 拒，别静默截断（少买/少卖）
        if abs(float(qty) - q) > 1e-12:
            raise WatchlistError(400, "invalid_qty",
                                 "qty 最多 %d 位小数（收到 %r）"
                                 % (_QTY_DECIMALS, qty))
    else:
        if float(qty) != int(qty):
            raise WatchlistError(400, "invalid_qty", "qty 必须是整数")
        q = int(qty)

    if isinstance(price, bool) or not isinstance(price, (int, float)):
        raise WatchlistError(400, "invalid_price", "price 必须是数字")
    # ⚠️ json.loads 认 NaN / Infinity，必须 math.isfinite 挡住
    if not math.isfinite(price) or price <= 0:
        raise WatchlistError(400, "invalid_price", "price 必须大于 0")
    p = round(float(price), 6)

    n = (note or "").strip()[:200]
    return d, s, q, p, n


def make_op(code, date, side, qty, price, note=None, seq=None):
    # 加密货币的数量是小数（0.05 个 BTC）→ 按代码放宽整数校验
    d, s, q, p, n = validate_op(date, side, qty, price, note,
                                fractional=crypto_source.is_crypto(code))
    ts = datetime.now(BJ_TZ)
    return {
        "id": "op-%s-%04x" % (ts.strftime("%Y%m%d%H%M%S"), (seq or 0) & 0xFFFF),
        "date": d, "side": s, "qty": q, "price": p, "note": n,
        "created_at": ts.strftime("%Y-%m-%d %H:%M:%S"),
        "seq": seq if seq is not None else 1,
    }


# ============================================================
# 持久化
# ============================================================

def _empty():
    return {"version": 1, "updated_at": None, "items": []}


def load():
    """读整个文件。

    ⚠️ **绝不能** `except: return {}` —— 那会让下一次写入把用户全部自选
    和操作记录清空。损坏时改名保留现场并抛 WatchlistCorrupted。
    """
    with _LOCK:
        try:
            with open(WATCHLIST_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return _empty()
        except (ValueError, OSError) as e:
            ts = datetime.now(BJ_TZ).strftime("%Y%m%d%H%M%S")
            try:
                os.replace(WATCHLIST_FILE, "%s.corrupt-%s" % (WATCHLIST_FILE, ts))
            except OSError:
                pass
            raise WatchlistCorrupted("watchlist.json 解析失败（已备份为 .corrupt-%s）：%s"
                                     % (ts, type(e).__name__))
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise WatchlistCorrupted("watchlist.json 结构不对（items 不是数组）")
        data.setdefault("version", 1)
        data.setdefault("updated_at", None)
        return data


def save(data):
    """原子写（tmp + os.replace）。失败**抛**，不吞掉 —— 静默失败 = UI 说成功但数据丢。"""
    with _LOCK:
        os.makedirs(LOG_DIR, exist_ok=True)
        data["updated_at"] = _now_str()
        tmp = WATCHLIST_FILE + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=1)
            os.replace(tmp, WATCHLIST_FILE)
        except OSError as e:
            raise WatchlistError(500, "write_failed", "写入失败：%s" % type(e).__name__)
        return data


def _refresh_item(item):
    qty, cost = recompute(item.get("ops") or [])
    item["qty"] = qty
    item["cost"] = cost
    return item


def find_item(data, code):
    for it in data.get("items") or []:
        if it.get("code") == code:
            return it
    return None


def position_of(code):
    """给抽屉用：不在清单里返回 in_watchlist=False（**不是 404**）—— 抽屉要能无成本线地画图"""
    c = validate_code(code)
    data = load()
    it = find_item(data, c)
    if not it:
        return {"code": c, "name": "", "in_watchlist": False,
                "qty": 0, "cost": 0.0, "ops": [], "remind": []}
    _refresh_item(it)
    return {"code": c, "name": it.get("name") or "", "in_watchlist": True,
            "qty": it["qty"], "cost": it["cost"], "ops": list(it.get("ops") or []),
            "remind": list(it.get("remind") or [])}


def add_item(code, name=None, kind=None):
    """幂等：已存在返回 (item, existed=True)"""
    c = validate_code(code)
    k = (kind or "").strip().lower()
    if k and k not in _VALID_KINDS:
        raise WatchlistError(400, "invalid_kind",
                             "kind 仅支持 stock / etf / hk / fund / crypto")
    with _LOCK:
        data = load()
        it = find_item(data, c)
        if it:
            # 允许补名称（之前 ETF 名称可能是空的）
            if name and not it.get("name"):
                it["name"] = name
                save(data)
            return it, True
        it = {"code": c, "name": (name or "").strip(),
              "kind": k or guess_kind(c), "added_at": _now_str(),
              "qty": 0, "cost": 0.0,
              # ⚠️ **默认勾上浮盈浮亏**（2026-12-09 用户要求）。
              #    「浮亏转盈 / 浮盈转亏」是所有自选都该有的基础提醒，
              #    新加的标的直接带上，不用用户手动勾。
              "remind": list(remind_calc.DEFAULT_REMIND_TYPES),
              "ops": []}
        data["items"].append(it)
        save(data)
        return it, False


def remove_item(code):
    c = validate_code(code)
    with _LOCK:
        data = load()
        before = len(data["items"])
        data["items"] = [it for it in data["items"] if it.get("code") != c]
        if len(data["items"]) == before:
            raise WatchlistError(404, "not_in_watchlist", "%s 不在自选清单里" % c)
        save(data)
        return True


def append_op(code, date, side, qty, price, note=None):
    """登记一笔操作。返回 (op, item)。"""
    c = validate_code(code)
    with _LOCK:
        data = load()
        it = find_item(data, c)
        if not it:
            raise WatchlistError(404, "not_in_watchlist",
                                 "%s 不在自选清单里 —— 先加入自选再登记操作" % c)
        ops = it.setdefault("ops", [])
        seq = max([o.get("seq") or 0 for o in ops] or [0]) + 1
        op = make_op(c, date, side, qty, price, note, seq=seq)

        # 卖出不得超过持仓 —— **按时间重放校验**，不是比"当前总持仓"。
        #
        # ⚠️ 为什么不能只比当前总数（2026-12-07 实测踩到）：
        #    回填一笔**更早日期**的卖出时，它在时间线上排在买入之前，
        #    那一刻持仓可能是 0 —— 数量被压成负数再 clamp 到 0，
        #    之后重放买入，结果"卖了却没卖掉"（qty 反而变多）。
        #    只比总数的话这种操作会被放过去。
        if op["side"] == "sell":
            run = 0
            for o in sorted(ops + [op], key=_op_sort_key):
                q = float(o["qty"])      # ⚠️ 不能 int()：加密货币数量是小数
                run = run + q if o["side"] == "buy" else run - q
                if run < -1e-9:
                    # 定位到出问题的那一笔
                    when = o.get("date")
                    if o is op:
                        raise WatchlistError(
                            400, "insufficient_position",
                            "%s 当日持仓不足（按时间重放，该日之前累计 %s，欲卖 %s）"
                            % (when, _fmt_qty(run + q), _fmt_qty(q)))
                    raise WatchlistError(
                        400, "insufficient_position",
                        "已登记的操作在 %s 卖出 %s，但按时间重放时该日持仓不足 —— "
                        "请先撤销或修正该笔操作" % (when, _fmt_qty(q)))

        ops.append(op)
        _refresh_item(it)
        save(data)
        return op, it


def delete_op(code, op_id):
    c = validate_code(code)
    with _LOCK:
        data = load()
        it = find_item(data, c)
        if not it:
            raise WatchlistError(404, "not_in_watchlist", "%s 不在自选清单里" % c)
        ops = it.get("ops") or []
        keep = [o for o in ops if o.get("id") != op_id]
        if len(keep) == len(ops):
            raise WatchlistError(404, "op_not_found", "找不到操作记录 %s" % op_id)
        it["ops"] = keep
        _refresh_item(it)
        save(data)
        return it


def set_remind(code, types):
    """整数组覆盖设置提醒类型（幂等）。返回更新后的 item。

    **不做 diff** —— 前端把当前勾选状态整份发过来，后端整份覆盖。
    比"增量增删"简单得多，也不会因为前端漏发某个类型而留下脏状态。

    不在自选清单里 → 404 `not_in_watchlist`（不隐式创建 —— 提醒是自选的属性）。

    ⚠️ 「待定」类型（`s1` / `brick_*`）**允许存** —— 勾选状态要留住，
    条件补上后直接生效；引擎查不到判定函数就当不满足，永不触发。
    """
    c = validate_code(code)
    want = validate_remind(types)
    with _LOCK:
        data = load()
        it = find_item(data, c)
        if not it:
            raise WatchlistError(404, "not_in_watchlist", "%s 不在自选清单里" % c)
        it["remind"] = want
        save(data)
        return it
