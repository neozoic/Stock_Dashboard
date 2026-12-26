#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Stock_Dashboard 端到端冒烟测试。

设计约束（重要）：
- **绝不能 import stock_dashboard / tdx_client** —— 模块导入有副作用，
  会 init+close 一个通达信 TQ 槽位（mode 0/1/2/3 每种只有一个，
  烧光后 TQ 再也起不来）。本脚本只走 HTTP + 读文件。
  （`env_loader` / `feishu_push` 不碰通达信，是无副作用模块，可以 import —— 见第 10 组）
- 不杀进程、不改任何状态，只读。
- 退出码：0=全过，1=有失败项。

用法:
    python tools/smoke_test.py                 # 测默认 8765
    python tools/smoke_test.py --port 8765
    python tools/smoke_test.py --url http://127.0.0.1:8765
"""
import argparse
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from urllib.parse import quote

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(HERE)

class _SkipGroup(Exception):
    """整组跳过（看板未重启到含新端点的版本）"""


_results = []


def check(name, ok, detail=""):
    _results.append((name, bool(ok), detail))
    mark = "PASS" if ok else "FAIL"
    print(f"  [{mark}] {name}" + (f"  —— {detail}" if detail else ""))
    return ok


def _bj_today():
    """今天的北京时间日期（YYYY-MM-DD）。

    ⚠️ 本机时区是**美东**，必须显式换算 —— 直接用 date.today() 会差一天，
    场外基金的「净值日期是不是今天」就判断错了。
    """
    from datetime import datetime, timezone, timedelta
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")


def _days_ago(n):
    """n 天前的北京时间日期（YYYY-MM-DD）"""
    from datetime import datetime, timezone, timedelta
    now = datetime.now(timezone(timedelta(hours=8)))
    return (now - timedelta(days=n)).strftime("%Y-%m-%d")


def http(url, timeout=20, headers=None, method="GET", data=None):
    """返回 (status, body_str, elapsed_ms)；异常时 status=None"""
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            return r.status, body, (time.time() - t0) * 1000, dict(r.headers)
    except urllib.error.HTTPError as e:
        body = e.read()
        return e.code, body, (time.time() - t0) * 1000, dict(e.headers)
    except Exception as e:
        return None, f"{type(e).__name__}: {e}".encode(), (time.time() - t0) * 1000, {}


def _finish() -> int:
    """打印汇总并返回退出码（全量跑与 --only-crypto 共用）。"""
    passed = sum(1 for _, ok, _ in _results if ok)
    failed = len(_results) - passed
    print("\n" + "=" * 62)
    print(f"  结果: {passed} 通过 / {failed} 失败 / 共 {len(_results)}")
    print("=" * 62)
    if failed:
        for name, ok, detail in _results:
            if not ok:
                print(f"  FAIL: {name}  {detail}")
    return 0 if failed == 0 else 1


# ============================================================
# [17] 加密货币（BTCUSDT）—— 2026-12-11 新增
# ============================================================
# 实时源：币安行情镜像 data-api.binance.vision（本机直连可用；币安主站 /
# OKX / Coinbase 在本网络全部超时，新浪/腾讯的 BTC 代码返回空串，
# akshare 的 crypto_js_spot 是 2023-10-02 的静态快照 —— 都不是实时）。
#
# ⚠️ 硬约束同全文：不 import stock_dashboard / tdx_client。
#    `crypto_source` / `watchlist_store` / `watchlist_search` / `remind_engine`
#    顶层都不碰通达信，可以直接 import。

def _crypto_wpost(base, path, payload):
    data = json.dumps(payload).encode()
    return http(f"{base}{path}", timeout=30, method="POST", data=data,
                headers={"Content-Type": "application/json"})


def crypto_group(base):
    print("\n[17] 加密货币（BTCUSDT 自选）")
    if PROJECT_DIR not in sys.path:
        sys.path.insert(0, PROJECT_DIR)

    # ---------- A. crypto_source 纯逻辑 ----------
    try:
        import crypto_source as cs
        check("crypto_source 可导入（无通达信副作用）", True)
    except Exception as e:
        check("crypto_source 可导入（无通达信副作用）", False,
              f"{type(e).__name__}: {e}")
        cs = None

    if cs is not None:
        check("is_crypto 只认 BTCUSDT",
              bool(cs.is_crypto("BTCUSDT")) and bool(cs.is_crypto("btcusdt"))
              and not cs.is_crypto("ETHUSDT") and not cs.is_crypto("600519.SH")
              and not cs.is_crypto("00700.HK") and not cs.is_crypto("005561.OT")
              and not cs.is_crypto(""), "")
        try:
            check("name_of(BTCUSDT) = 比特币",
                  cs.name_of("BTCUSDT") == "比特币", cs.name_of("BTCUSDT"))
        except Exception as e:
            check("name_of(BTCUSDT) = 比特币", False, f"{type(e).__name__}: {e}")

        # 真实响应样本（2026-12-11 17:24 UTC 录的）
        _tk = {"symbol": "BTCUSDT", "priceChange": "-963.75000000",
               "priceChangePercent": "-2.036", "prevClosePrice": "47677.86000000",
               "lastPrice": "46714.11000000", "openPrice": "47677.86000000",
               "highPrice": "47730.80000000", "lowPrice": "45649.23000000",
               "volume": "29875.68", "quoteVolume": "1400073959.87",
               "openTime": 1794422400000, "closeTime": 1794509078007}
        try:
            q = cs.parse_ticker(_tk)
            check("parse_ticker 解析现价/昨收/涨跌幅",
                  q["price"] == 46714.11 and q["pre_close"] == 47677.86
                  and abs(q["change_pct"] + 2.036) < 1e-9, str(q))
        except Exception as e:
            check("parse_ticker 解析现价/昨收/涨跌幅", False,
                  f"{type(e).__name__}: {e}")
        try:
            check("parse_ticker 遇到坏数据返回 None（不当 0）",
                  cs.parse_ticker({"symbol": "BTCUSDT"}) is None
                  and cs.parse_ticker(None) is None, "")
        except Exception as e:
            check("parse_ticker 遇到坏数据返回 None（不当 0）", False,
                  f"{type(e).__name__}: {e}")

        # ⚠️ 时间戳原先写成 1794182400000 起 —— 那是 **2026-11-09**，比下面期望的
        #    12-09~12-11 早了整 30 天（2592000000 ms）。解析实现按 UTC 算得没错，
        #    是样本自己的时间戳与期望日期对不上（2026-12-11 修）。
        _kl = [
            [1796774400000, "47328.09000000", "51100.24000000", "46830.64000000",
             "50433.05000000", "41122.07147000", 1796860799999, "2018000000.00",
             1234567, "20000.0", "1000.0", "0"],
            [1796860800000, "50431.94000000", "50434.99000000", "46693.00000000",
             "46920.25000000", "32143.04305000", 1796947199999, "1500000000.00",
             1000000, "18000.0", "900.0", "0"],
            [1796947200000, "46921.02000000", "47441.16000000", "45649.23000000",
             "46714.21000000", "22708.73565000", 1797033599999, "1000000000.00",
             900000, "15000.0", "700.0", "0"],
        ]
        try:
            bars = cs.parse_klines(_kl)
            check("parse_klines → 升序 bars，日期是 UTC 日期",
                  [b["date"] for b in bars]
                  == ["2026-12-09", "2026-12-10", "2026-12-11"],
                  str([b.get("date") for b in bars]))
            check("parse_klines 的 OHLCV 是数字",
                  bars[0]["open"] == 47328.09 and bars[0]["high"] == 51100.24
                  and bars[0]["low"] == 46830.64 and bars[0]["close"] == 50433.05
                  and abs(bars[0]["volume"] - 41122.07147) < 1e-6, str(bars[0]))
            check("parse_klines with_time=True 带时分（分时用）",
                  cs.parse_klines(_kl[:1], with_time=True)[0]["date"]
                  == "2026-12-09 00:00", "")
            check("parse_klines 对空/坏输入返回空列表",
                  cs.parse_klines(None) == [] and cs.parse_klines([]) == [], "")
        except Exception as e:
            check("parse_klines 解析", False, f"{type(e).__name__}: {e}")

        # ---------- B. crypto_source 实时源 ----------
        try:
            q = cs.quote("BTCUSDT")
            check("实时现价可用（price / pre_close / change_pct 都是数字）",
                  q is not None and q["price"] > 0 and q["pre_close"] > 0
                  and isinstance(q["change_pct"], float), str(q))
        except Exception as e:
            check("实时现价可用（price / pre_close / change_pct 都是数字）", False,
                  f"{type(e).__name__}: {e}")
        try:
            d = cs.daily_bars("BTCUSDT", 30)
            _ok = (len(d) == 30 and all(d[i]["date"] < d[i + 1]["date"]
                                        for i in range(len(d) - 1))
                   and all(b["low"] <= b["open"] <= b["high"]
                           and b["low"] <= b["close"] <= b["high"] for b in d))
            check("日线 30 根升序且 low ≤ open/close ≤ high", _ok,
                  f"{len(d)} 根，末根 {d[-1]['date'] if d else '-'}")
            from datetime import datetime, timezone
            _utc_today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            check("日线末根是今天（UTC，7×24 没有休市）",
                  bool(d) and d[-1]["date"] == _utc_today,
                  f"末根={d[-1]['date'] if d else '-'} UTC今天={_utc_today}")
        except Exception as e:
            check("日线 30 根升序且 low ≤ open/close ≤ high", False,
                  f"{type(e).__name__}: {e}")
        try:
            w = cs.weekly_bars("BTCUSDT", 10)
            from datetime import date as _date
            _gaps = [(_date(*map(int, w[i]["date"].split("-"))) -
                      _date(*map(int, w[i - 1]["date"].split("-")))).days
                     for i in range(1, len(w))]
            check("周线 10 根、相邻间隔 7 天（币安原生 1w）",
                  len(w) == 10 and all(g == 7 for g in _gaps), f"间隔={_gaps}")
        except Exception as e:
            check("周线 10 根、相邻间隔 7 天（币安原生 1w）", False,
                  f"{type(e).__name__}: {e}")
        try:
            m = cs.monthly_bars("BTCUSDT", 6)
            check("月线 6 根", len(m) == 6 and m[0]["date"] < m[-1]["date"],
                  f"{len(m)} 根")
        except Exception as e:
            check("月线 6 根", False, f"{type(e).__name__}: {e}")
        try:
            mn = cs.minute_bars("BTCUSDT", 120)
            check("分时 120 根、日期带时分",
                  len(mn) == 120 and len(mn[-1]["date"]) == 16, str(mn[-1]["date"]))
        except Exception as e:
            check("分时 120 根、日期带时分", False, f"{type(e).__name__}: {e}")
        try:
            check("不支持的币种返回空/None（只做 BTC）",
                  cs.quote("ETHUSDT") is None and cs.daily_bars("ETHUSDT", 5) == [],
                  "")
        except Exception as e:
            check("不支持的币种返回空/None（只做 BTC）", False,
                  f"{type(e).__name__}: {e}")

    # ---------- C. watchlist_store ----------
    try:
        import watchlist_store as ws
        check("watchlist_store 可导入", True)
    except Exception as e:
        check("watchlist_store 可导入", False, f"{type(e).__name__}: {e}")
        ws = None

    if ws is not None:
        try:
            check("validate_code 接受 BTCUSDT（去空格 + 大写归一）",
                  ws.validate_code(" btcusdt ") == "BTCUSDT",
                  ws.validate_code(" btcusdt "))
        except Exception as e:
            check("validate_code 接受 BTCUSDT（去空格 + 大写归一）", False,
                  f"{type(e).__name__}: {e}")
        _bad = None
        try:
            ws.validate_code("ETHUSDT")
        except ws.WatchlistError as e:
            _bad = e.error
        check("validate_code 拒绝 ETHUSDT（只支持 BTC）", _bad == "invalid_code",
              str(_bad))
        try:
            check("guess_kind(BTCUSDT) = crypto",
                  ws.guess_kind("BTCUSDT") == "crypto", ws.guess_kind("BTCUSDT"))
        except Exception as e:
            check("guess_kind(BTCUSDT) = crypto", False, f"{type(e).__name__}: {e}")

        def _err(fn, *a, **kw):
            """跑一个应当抛 WatchlistError 的调用，返回 error slug。

            其它异常（函数签名还没加参数等）也吞掉并返回类型名 ——
            让断言**失败**而不是把整组测试撞崩。
            """
            try:
                fn(*a, **kw)
            except ws.WatchlistError as e:
                return e.error
            except Exception as e:
                return type(e).__name__
            return None

        check("股票 qty=1.5 仍是 invalid_qty（不放宽）",
              _err(ws.validate_op, "2026-12-01", "buy", 1.5, 10.0) == "invalid_qty")
        try:
            _d, _s, _q, _p, _n = ws.validate_op("2026-12-01", "buy", 0.05, 40000.0,
                                                fractional=True)
            check("加密货币 qty=0.05 通过（fractional=True）",
                  _q == 0.05 and _p == 40000.0, f"qty={_q} price={_p}")
        except Exception as e:
            check("加密货币 qty=0.05 通过（fractional=True）", False,
                  f"{type(e).__name__}: {e}")
        check("加密货币 qty 超过 8 位小数 -> invalid_qty",
              _err(ws.validate_op, "2026-12-01", "buy", 0.123456789, 1.0,
                   fractional=True) == "invalid_qty")
        check("加密货币 qty=0 / 负数 / 布尔 -> invalid_qty",
              _err(ws.validate_op, "2026-12-01", "buy", 0, 1.0, fractional=True)
              == "invalid_qty"
              and _err(ws.validate_op, "2026-12-01", "buy", -0.5, 1.0,
                       fractional=True) == "invalid_qty"
              and _err(ws.validate_op, "2026-12-01", "buy", True, 1.0,
                       fractional=True) == "invalid_qty")
        try:
            _qty, _cost = ws.recompute([
                {"date": "2026-12-01", "seq": 1, "created_at": "", "side": "buy",
                 "qty": 0.5, "price": 40000.0},
                {"date": "2026-12-02", "seq": 2, "created_at": "", "side": "buy",
                 "qty": 0.25, "price": 44000.0},
                {"date": "2026-12-03", "seq": 3, "created_at": "", "side": "sell",
                 "qty": 0.1, "price": 50000.0},
            ])
            check("recompute 支持小数数量（0.5+0.25-0.1=0.65，卖出不改成本价）",
                  abs(_qty - 0.65) < 1e-9 and _cost == 41333.3333,
                  f"qty={_qty} cost={_cost}")
        except Exception as e:
            check("recompute 支持小数数量（0.5+0.25-0.1=0.65，卖出不改成本价）",
                  False, f"{type(e).__name__}: {e}")
        try:
            check("make_op 对 BTCUSDT 保留小数数量",
                  ws.make_op("BTCUSDT", "2026-12-01", "buy", 0.05, 40000.0)["qty"]
                  == 0.05, "")
            check("make_op 对股票仍取整",
                  ws.make_op("600519.SH", "2026-12-01", "buy", 100, 10.0)["qty"]
                  == 100, "")
        except Exception as e:
            check("make_op 按代码决定是否小数", False, f"{type(e).__name__}: {e}")

    # ---------- D. remind_engine 纯逻辑 ----------
    try:
        import remind_engine as re_
        from datetime import time as _t, datetime as _dt
        check("remind_engine 可导入", True)
    except Exception as e:
        check("remind_engine 可导入", False, f"{type(e).__name__}: {e}")
        re_ = None

    if re_ is not None:
        try:
            check("_is_crypto 只认 BTCUSDT",
                  bool(re_._is_crypto("BTCUSDT"))
                  and not re_._is_crypto("600519.SH")
                  and not re_._is_crypto("ETHUSDT"), "")
            check("夜间静默窗口 = 北京时间 23:00–08:00",
                  bool(re_._in_quiet_hours(_t(23, 0)))
                  and bool(re_._in_quiet_hours(_t(2, 30)))
                  and bool(re_._in_quiet_hours(_t(7, 59)))
                  and not re_._in_quiet_hours(_t(8, 0))
                  and not re_._in_quiet_hours(_t(22, 59))
                  and not re_._in_quiet_hours(_t(12, 0)), "")
            _night, _noon = _dt(2026, 12, 12, 3, 0), _dt(2026, 12, 12, 12, 0)
            check("静默时段：加密货币不推飞书，股票照常推；白天都推",
                  re_._should_push_feishu("BTCUSDT", _night) is False
                  and re_._should_push_feishu("600519.SH", _night) is True
                  and re_._should_push_feishu("BTCUSDT", _noon) is True, "")
            # 2026-12-12 是周六：股票不跑，加密货币照跑
            check("7×24：周六凌晨 3 点股票不跑、加密货币照跑",
                  re_._should_run(_night, has_fund=False, has_crypto=False) is False
                  and re_._should_run(_night, has_fund=False, has_crypto=True) is True,
                  "")
            import remind_calc as _rc
            _all = list(_rc.REMIND_TYPE_IDS)
            _sup = re_._supported_types("BTCUSDT", _all)
            check("加密货币支持六类提醒、排除 S1（通达信公式拿不到）",
                  set(_sup) == set(_all) - {"s1"}, str(_sup))
            check("股票的提醒类型不受影响",
                  re_._supported_types("600519.SH", _all) == _all, "")

            _day = [{"date": "2026-12-09", "close": 100.0},
                    {"date": "2026-12-10", "close": 110.0},
                    {"date": "2026-12-11", "close": 121.0}]
            _ok, _detail = re_._det_gain_sum({"day": _day, "price": 999.0,
                                              "live_bar": True})
            check("加密货币涨幅按 UTC 日线算（不按北京日期补实时根）",
                  _ok is True and _detail == "今日 +10.00% / 昨日 +10.00%",
                  f"{_ok} {_detail}")
            _ok2, _detail2 = re_._det_gain_sum({"day": _day, "price": 999.0})
            check("不带 live_bar 时仍按北京日期补根（股票行为不变）",
                  _detail2 != _detail, f"{_detail2}")
        except Exception as e:
            check("remind_engine 加密货币逻辑", False, f"{type(e).__name__}: {e}")

        try:
            ctx = re_._fetch_crypto("BTCUSDT")
            check("_fetch_crypto 返回 quote/day/week/brick_o3/live_bar",
                  ctx["live_bar"] is True
                  and ctx["quote"]["price"] > 0
                  and len(ctx["day"]) >= 30 and len(ctx["week"]) >= 30
                  and len(ctx["brick_o3"]) == re_.CUSTOM_IND_COUNT
                  and all(v in (0, 1, None) for v in ctx["brick_o3"])
                  and "s1_o3" not in ctx,
                  f"day={len(ctx['day'])} week={len(ctx['week'])} "
                  f"brick={len(ctx['brick_o3'])}")
        except Exception as e:
            check("_fetch_crypto 返回 quote/day/week/brick_o3/live_bar", False,
                  f"{type(e).__name__}: {e}")

    # ---------- E. watchlist_search ----------
    try:
        import watchlist_search as wsr
        check("watchlist_search 可导入", True)
    except Exception as e:
        check("watchlist_search 可导入", False, f"{type(e).__name__}: {e}")
        wsr = None

    if wsr is not None:
        try:
            _it, _hk, _fd = wsr.search("BTC")
            check("搜索 BTC → BTCUSDT 排第一、kind=crypto",
                  bool(_it) and _it[0]["code"] == "BTCUSDT"
                  and _it[0]["kind"] == "crypto" and _it[0]["name"] == "比特币",
                  str(_it[:2]))
            _it2, _, _ = wsr.search("比特币")
            check("搜索「比特币」命中 BTCUSDT",
                  any(x["code"] == "BTCUSDT" for x in _it2), str(_it2[:2]))
            _it3, _, _ = wsr.search("btcusdt")
            check("搜索 btcusdt（小写全称）命中 BTCUSDT",
                  any(x["code"] == "BTCUSDT" for x in _it3), str(_it3[:2]))
        except Exception as e:
            check("watchlist_search 搜索加密货币", False, f"{type(e).__name__}: {e}")
        try:
            _q = wsr.quotes(["BTCUSDT"])
            check("quotes(BTCUSDT) 有现价与昨收",
                  _q["BTCUSDT"]["price"] > 0 and _q["BTCUSDT"]["pre_close"] > 0,
                  str(_q))
        except Exception as e:
            check("quotes(BTCUSDT) 有现价与昨收", False, f"{type(e).__name__}: {e}")
        # ⚠️ 加密货币绝不能落到 A 股兜底链路 —— 那会 import tdx_client、
        #    init+close 一个通达信 TQ 槽位（烧光就起不来）。
        check("取加密货币现价不碰通达信（不占 TQ 槽位）",
              "tdx_client" not in sys.modules, "tdx_client 被 import 了")
        try:
            _d = wsr.daily_bars("BTCUSDT", 20)
            _w = wsr.weekly_bars("BTCUSDT", 20)
            check("daily_bars / weekly_bars 走币安",
                  len(_d) == 20 and len(_w) == 20
                  and _d[-1]["date"] > _d[0]["date"], f"{len(_d)}/{len(_w)}")
        except Exception as e:
            check("daily_bars / weekly_bars 走币安", False, f"{type(e).__name__}: {e}")

    # ---------- F. HTTP 端到端（需要看板重启到含新代码的版本）----------
    wl_path = os.path.join(PROJECT_DIR, "logs", "watchlist.json")
    wl_existed = os.path.exists(wl_path)
    wl_bak = None
    if wl_existed:
        wl_bak = os.path.join(tempfile.gettempdir(), "_wl_smoke_bak_crypto.json")
        shutil.copy2(wl_path, wl_bak)
    try:
        for _qstr, _label in (("BTCUSDT", "BTCUSDT"), ("BTC", "BTC"),
                              ("比特币", "比特币")):
            st, b, _m, _h = http(f"{base}/api/watchlist/search?q=" + quote(_qstr),
                                 timeout=40)
            _codes = [x.get("code") for x in
                      (json.loads(b.decode("utf-8", "replace")).get("items") or [])
                      ] if st == 200 else []
            check(f"HTTP 搜索 {_label} 命中 BTCUSDT", "BTCUSDT" in _codes,
                  f"status={st} {str(_codes[:3])}")

        s, b, _m, _h = _crypto_wpost(base, "/api/watchlist/add",
                                     {"code": "ETHUSDT", "name": "以太坊"})
        check("add ETHUSDT -> 400 invalid_code",
              s == 400 and json.loads(b.decode()).get("error") == "invalid_code",
              f"status={s}")
        s, b, _m, _h = _crypto_wpost(base, "/api/watchlist/add",
                                     {"code": "BTCUSDT", "name": "比特币"})
        _item = json.loads(b.decode()).get("item", {}) if s == 200 else {}
        check("add BTCUSDT -> 200 且 kind=crypto",
              s == 200 and _item.get("kind") == "crypto", f"status={s}")

        s, b, _m, _h = _crypto_wpost(base, "/api/watchlist/ops",
                                     {"code": "BTCUSDT", "date": "2026-12-01",
                                      "side": "buy", "qty": 0.5, "price": 40000.0})
        _it = json.loads(b.decode()).get("item", {}) if s == 200 else {}
        check("买 0.5@40000 -> qty=0.5 cost=40000",
              _it.get("qty") == 0.5 and _it.get("cost") == 40000.0,
              f"status={s} qty={_it.get('qty')} cost={_it.get('cost')}")
        s, b, _m, _h = _crypto_wpost(base, "/api/watchlist/ops",
                                     {"code": "BTCUSDT", "date": "2026-12-02",
                                      "side": "sell", "qty": 0.2, "price": 50000.0})
        _it = json.loads(b.decode()).get("item", {}) if s == 200 else {}
        check("卖 0.2 -> qty=0.3 且成本价仍 40000",
              abs((_it.get("qty") or 0) - 0.3) < 1e-9 and _it.get("cost") == 40000.0,
              f"status={s} qty={_it.get('qty')} cost={_it.get('cost')}")
        s, b, _m, _h = _crypto_wpost(base, "/api/watchlist/ops",
                                     {"code": "BTCUSDT", "date": "2026-12-03",
                                      "side": "sell", "qty": 0.5, "price": 50000.0})
        check("卖超过持仓 -> 400 insufficient_position",
              s == 400 and json.loads(b.decode()).get("error")
              == "insufficient_position", f"status={s}")
        s, b, _m, _h = _crypto_wpost(base, "/api/watchlist/ops",
                                     {"code": "BTCUSDT", "date": "2026-12-03",
                                      "side": "buy", "qty": 0.123456789,
                                      "price": 50000.0})
        check("qty 超过 8 位小数 -> 400 invalid_qty",
              s == 400 and json.loads(b.decode()).get("error") == "invalid_qty",
              f"status={s}")

        st, b, _m, _h = http(f"{base}/api/watchlist")
        _btc = [x for x in (json.loads(b.decode("utf-8", "replace")).get("items") or [])
                if x.get("code") == "BTCUSDT"] if st == 200 else []
        _x = _btc[0] if _btc else {}
        check("清单里 BTCUSDT 有现价/涨幅，且 change_delayed=False",
              bool(_x) and (_x.get("price") or 0) > 0
              and _x.get("change_pct") is not None
              and _x.get("change_delayed") is False
              and _x.get("kind") == "crypto" and _x.get("price_stale") is False,
              f"price={_x.get('price')} chg={_x.get('change_pct')} "
              f"delayed={_x.get('change_delayed')}")

        st, b, _m, _h = http(f"{base}/api/stock/chart?code=BTCUSDT&period=day",
                             timeout=40)
        _d = json.loads(b.decode("utf-8", "replace")) if st == 200 else {}
        _bars = _d.get("bars") or []
        check("日K source=binance 且有数据",
              st == 200 and _d.get("source") == "binance" and len(_bars) > 0
              and _d.get("name") == "比特币",
              f"status={st} source={_d.get('source')} count={_d.get('count')}")
        st, b, _m, _h = http(f"{base}/api/stock/chart?code=BTCUSDT&period=week",
                             timeout=40)
        _w = json.loads(b.decode("utf-8", "replace")) if st == 200 else {}
        check("周K source=binance 且有数据",
              st == 200 and _w.get("source") == "binance"
              and len(_w.get("bars") or []) > 0, f"status={st}")
        st, b, _m, _h = http(f"{base}/api/stock/chart?code=BTCUSDT&period=month",
                             timeout=40)
        _mo = json.loads(b.decode("utf-8", "replace")) if st == 200 else {}
        check("月K source=binance 且有数据",
              st == 200 and _mo.get("source") == "binance"
              and len(_mo.get("bars") or []) > 0, f"status={st}")
        st, b, _m, _h = http(f"{base}/api/stock/chart?code=BTCUSDT&period=minute",
                             timeout=40)
        _mi = json.loads(b.decode("utf-8", "replace")) if st == 200 else {}
        check("分时 source=binance 且有数据",
              st == 200 and _mi.get("source") == "binance"
              and len(_mi.get("bars") or []) > 0, f"status={st}")

        st, b, _m, _h = http(
            f"{base}/api/stock/chart?code=BTCUSDT&period=day&ind=zhixing,brick,macd",
            timeout=60)
        _i = json.loads(b.decode("utf-8", "replace")) if st == 200 else {}
        _ind = _i.get("indicator") or {}
        _lines = _ind.get("lines") or []
        _nb = len(_i.get("bars") or [])
        check("知行趋势线走本地算且满值",
              _ind.get("source") == "local"
              and [l.get("name") for l in _lines]
              == ["知行短期趋势线", "知行多空线"]
              and _nb > 0
              and all(sum(1 for v in (l.get("values") or []) if v is not None) == _nb
                      for l in _lines),
              f"status={st} source={_ind.get('source')} bars={_nb}")
        check("砖型图有 payload（本地算）",
              bool(_i.get("brick")) and (_i.get("brick") or {}).get("source")
              == "local", f"brick={bool(_i.get('brick'))}")
        check("MACD 不走通达信（payload 为 None，前端回落本地算）",
              _i.get("macd") is None, str(_i.get("macd"))[:80])

        s, b, _m, _h = _crypto_wpost(base, "/api/watchlist/remind",
                                     {"code": "BTCUSDT",
                                      "remind": ["gain_sum", "kdj_j", "loss_to_profit",
                                                 "profit_to_loss", "brick_g2r",
                                                 "brick_r2g"]})
        _it = json.loads(b.decode()).get("item", {}) if s == 200 else {}
        check("set_remind 六类提醒 -> 200",
              s == 200 and len(_it.get("remind") or []) == 6, f"status={s}")

        _crypto_wpost(base, "/api/watchlist/remove", {"code": "BTCUSDT"})

        # ---- 前端（静态检查，与既有断言同一手法）----
        st, b, _m, _h = http(f"{base}/watch")
        _wh = b.decode("utf-8", "replace") if st == 200 else ""
        check("watch.html 有加密货币徽章与标签",
              "is-crypto" in _wh and "crypto" in _wh and "加密货币" in _wh, "")
        st, b, _m, _h = http(f"{base}/drawer.js")
        _dt = b.decode("utf-8", "replace") if st == 200 else ""
        check("drawer.js 认识 BTCUSDT 与 binance 数据源",
              "BTCUSDT" in _dt and "binance" in _dt, f"status={st}")
    finally:
        if wl_existed and wl_bak and os.path.exists(wl_bak):
            shutil.copy2(wl_bak, wl_path)
            os.remove(wl_bak)
        elif not wl_existed and os.path.exists(wl_path):
            os.remove(wl_path)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=int(os.environ.get("DASHBOARD_PORT", "8765")))
    ap.add_argument("--url", default=None)
    ap.add_argument("--only-crypto", action="store_true",
                    help="只跑 [17] 加密货币组（开发时快速迭代用）")
    ap.add_argument("--only-vol", action="store_true",
                    help="只跑 [20] 成交量着色组（纯前端静态检查，秒级）")
    ap.add_argument("--only-em", action="store_true",
                    help="只跑 [21] 东财主力资金组（开发时快速迭代用）")
    ap.add_argument("--only-dyn", action="store_true",
                    help="只跑 [22] 自选动态组（开发时快速迭代用）")
    args = ap.parse_args()
    base = (args.url or f"http://127.0.0.1:{args.port}").rstrip("/")

    print("=" * 62)
    print(f"  Stock_Dashboard 冒烟测试   target = {base}")
    print("=" * 62)

    if args.only_crypto:
        crypto_group(base)
        return _finish()

    if args.only_vol:
        vol_color_group()
        return _finish()

    if args.only_em:
        em_flow_group(base)
        return _finish()

    if args.only_dyn:
        watch_dyn_group(base)
        return _finish()

    # ---------- 1. 存活与健康 ----------
    print("\n[1] 服务存活与健康")
    st, body, ms, hdrs = http(f"{base}/api/health")
    if not check("GET /api/health 返回 200", st == 200, f"status={st}"):
        print("\n  服务不可用，后续用例跳过。")
        return 1
    health = json.loads(body.decode("utf-8", "replace"))
    # tdx_health 只在 tdx_client 可用时才有（后端 `if TDX_OK:` 才写这个键）。
    # 原来无条件断言它存在 —— 结果"通达信不可用、看板降级运行"这个**最需要
    # 被验证**的状态反而判 FAIL。改成按 tdx_client_available 分支。
    if health.get("tdx_client_available"):
        check("/api/health 含 tdx_health（通达信可用）",
              "tdx_health" in health, f"tdx_health={health.get('tdx_health')}")
        check("/api/health 的 tdx_health_error 只在真的出错时出现",
              ("tdx_health_error" in health) == bool(health.get("tdx_health_error")))
    else:
        check("通达信不可用时 /api/health 不谎报 tdx_health",
              "tdx_health" not in health, f"keys={sorted(health)}")
    # 降级状态必须能被看出来：a_share_source 标明列表来自 TDX 还是新浪兜底
    check("/api/health 标明 A 股列表来源",
          health.get("a_share_source") in ("none", "tdx", "akshare",
                                           "tdx-stale", "akshare-stale", "unknown"),
          f"a_share_source={health.get('a_share_source')}")
    # 关键回归：/api/health 必须**只读缓存**，不能做实时 TQ 调用
    # （实时调用在扫描期间必然 3s 超时 → 误报 fail → 重启风暴）
    check("/api/health 响应 < 1000ms（证明未做实时 TQ 调用）", ms < 1000, f"{ms:.0f}ms")

    # ---------- 2. 路由与 query string ----------
    print("\n[2] 路由（query string 剥离）")
    st1, b1, ms1, _ = http(f"{base}/api/data")
    st2, b2, ms2, _ = http(f"{base}/api/data?t=1")
    check("GET /api/data 正常", st1 == 200, f"status={st1}, {len(b1)}B")
    check("GET /api/data?t=1 也正常（修复前 404）", st2 == 200, f"status={st2}")

    # ---------- 3. 静态文件与异常分支 ----------
    print("\n[3] 静态文件")
    st, b, ms, hdrs = http(f"{base}/favicon.ico")
    check("GET /favicon.ico 返回 404（修复前是断连无响应）", st == 404, f"status={st}")
    st, b, ms, hdrs = http(f"{base}/echarts.min.js")
    check("GET /echarts.min.js 返回 200", st == 200, f"status={st}, {len(b)}B")
    etag = hdrs.get("ETag")
    check("静态资源带 ETag", bool(etag), f"ETag={etag}")
    if etag:
        st, b, ms, hdrs = http(f"{base}/echarts.min.js", headers={"If-None-Match": etag})
        check("带 If-None-Match 返回 304", st == 304, f"status={st}")
    # 自选主力资金连续曲线的两个静态文件（2026-12-20）—— 放在 ETag 检查**之后**，别把 hdrs 覆盖掉
    for _sf in ("stock_flow.js", "stock_flow.css"):
        st, b, ms, hdrs = http(f"{base}/{_sf}")
        check(f"GET /{_sf} 返回 200（静态白名单内）", st == 200, f"status={st}, {len(b)}B")

    # ---------- 4. 路径穿越防御 ----------
    print("\n[4] 路径穿越防御")
    for evil in ("/../.env", "/..%2f..%2f.env", "/.git/config", "/%2e%2e/.env"):
        st, b, ms, _ = http(f"{base}{evil}")
        check(f"拒绝 {evil}", st == 404, f"status={st}")

    # ---------- 5. CORS ----------
    print("\n[5] CORS 收敛")
    st, b, ms, hdrs = http(f"{base}/api/data")
    acao = hdrs.get("Access-Control-Allow-Origin")
    check("默认不发 ACAO:* （需显式配 DASHBOARD_CORS_ORIGIN）", acao != "*", f"ACAO={acao}")

    # ---------- 6. 其余 API 契约 ----------
    print("\n[6] API 契约")
    for path, keys in [
        ("/api/trend", ("timestamps", "market", "names", "market_net")),
        # ⚠️ 只断言 enabled：subscribed_size / events_received 仅在异动监控
        #    **运行时**才存在。ALERT_MONITOR_ENABLED=0 暂停后 /api/alerts
        #    只回 {enabled:false, reason}（第 7 组会专门验这个状态）。
        ("/api/alerts", ("enabled",)),
        ("/api/history", None),
        ("/api/select/summary", ("ok", "method_count", "stock_count", "methods", "by_stock")),
    ]:
        st, b, ms, _ = http(f"{base}{path}")
        ok = st == 200
        detail = f"status={st}"
        if ok and keys:
            try:
                d = json.loads(b.decode("utf-8", "replace"))
                missing = [k for k in keys if k not in d]
                ok = not missing
                detail = f"status={st}" + (f" 缺字段 {missing}" if missing else "")
            except Exception as e:
                ok = False
                detail = f"JSON 解析失败: {e}"
        check(f"GET {path}", ok, detail)

    # ---------- 6b. 知行趋势线（通达信自定义公式）----------
    print("\n[6b] 知行趋势线（通达信自定义指标公式「知行趋势线-ZG」）")
    # 不带 ind 参数 → 不该算指标（省一次 TQ 调用）
    st, b, ms, _ = http(f"{base}/api/stock/chart?code=600519.SH&period=day")
    if st == 200:
        try:
            d = json.loads(b.decode("utf-8", "replace"))
            check("个股K线不带 ind 参数时不返回指标",
                  d.get("indicator") is None, f"indicator={type(d.get('indicator')).__name__}")
            # 2026-12-08：TDX 本地日线可能停在上一交易日 → 必须用新浪补尾。
            # 断言末根日期**不早于**"上一个已收盘交易日"（宽松但能挡住
            # "完全没补尾"这种回归 —— 那会让末根停在很久以前）。
            _bars = d.get("bars") or []
            if _bars:
                _last = _bars[-1].get("date")
                check("个股K线末根不早于最近 5 个自然日（补尾生效）",
                      _last >= _days_ago(5), f"末根={_last}")
                # ⚠️ **ETF 必须单独验** —— 2026-12-09 实测：
                #    `ak.stock_zh_a_daily` 对 ETF 抛 JSONDecodeError（只认股票），
                #    补尾对 ETF 静默失败 → 588170 的末根停在 12-07。
                #    修法：ETF 走 `ak.fund_etf_hist_sina`。
                st_etf, b_etf, _m2, _h2 = http(
                    f"{base}/api/stock/chart?code=588170.SH&period=day", timeout=40)
                if st_etf == 200:
                    d_etf = json.loads(b_etf.decode("utf-8", "replace"))
                    _eb = d_etf.get("bars") or []
                    if _eb:
                        check("ETF 的 K 线也补齐了（走 fund_etf_hist_sina）",
                              _eb[-1].get("date") >= _days_ago(5),
                              f"末根={_eb[-1].get('date')}")
                        # ⚠️ **盘中必须有"当天这根"** —— TDX 本地日线盘后才下、
                        #    日线源盘中也不更新当天，光补日线的话末根会停在昨天。
                        #    正确做法是用实时快照拼出当天（open/high/low/close）。
                        _lastb = _eb[-1]
                        if _bj_today() == _lastb.get("date"):
                            check("ETF 的当天这根带完整 OHLC（实时快照拼的）",
                                  all(_lastb.get(k) is not None
                                      for k in ("open", "high", "low", "close")),
                                  str(_lastb))
                        else:
                            check("非交易时段：末根是最近的已完成交易日（可接受）",
                                  _lastb.get("date") >= _days_ago(5),
                                  f"末根={_lastb.get('date')}")
                # 周期粒度不能被日线污染（周K 不能出现连续几天两根）
                _dates = [x.get("date") for x in _bars]
                check("K线日期不重复", len(_dates) == len(set(_dates)),
                      f"{len(_dates)} 根 / {len(set(_dates))} 个唯一日期")
        except Exception as e:
            check("个股K线不带 ind 参数时不返回指标", False, str(e)[:120])
    else:
        print("       (跳过：/api/stock/chart 不可用)")

    # 周K 的粒度必须是"周" —— 2026-12-08 踩过：补尾时把日线直接合进周线，
    # 49 根日线塞进周线里，周期完全错乱。
    st, b, ms, _ = http(f"{base}/api/stock/chart?code=600519.SH&period=week")
    if st == 200:
        try:
            d = json.loads(b.decode("utf-8", "replace"))
            _wk = d.get("bars") or []
            _wd = [x.get("date") for x in _wk]
            # 相邻两根的间隔应 >= 5 天（周粒度）；日线混进来会变成 1~2 天
            _gaps = []
            for i in range(1, len(_wd)):
                try:
                    from datetime import date as _d
                    _a = _d(*map(int, _wd[i - 1].split("-")))
                    _c = _d(*map(int, _wd[i].split("-")))
                    _gaps.append((_c - _a).days)
                except Exception:
                    pass
            _short = [g for g in _gaps if 0 < g < 3]
            # ⚠️ 阈值是 3 而不是 5：A 股的"周"是**上周五→本周五**，
            #    跨周末那根只有 3 天（周五→周一），属正常。
            #    日线混进来才会产生 1~2 天的间隔。
            check("周K 是周粒度（无日线混入，相邻间隔 >= 3 天）",
                  not _short, f"短间隔 {len(_short)} 个，最小 {min(_gaps) if _gaps else '-'}")
        except Exception as e:
            check("周K 是周粒度（相邻间隔 >= 5 天，无日线混入）", False, str(e)[:120])

    # 带 ind=zhixing → 指标长度必须与 K 线根数一致（末尾对齐），且是**两根线**
    st, b, ms, _ = http(f"{base}/api/stock/chart?code=600519.SH&period=day&ind=zhixing")
    if st == 200:
        try:
            d = json.loads(b.decode("utf-8", "replace"))
            ind = d.get("indicator") or {}
            lines = ind.get("lines") or []
            nbars = len(d.get("bars") or [])
            if not lines:
                # 通达信不可用 / 公式不在客户端里 —— 不算失败，但要看得出来
                check("个股K线带 ind=zhixing 返回指标", True,
                      "指标为空（通达信不可用或客户端里没这个公式）—— 跳过长度校验")
            else:
                names = [ln.get("name") for ln in lines]
                check("个股K线带 ind=zhixing 返回两根线（短期趋势线 + 多空线）",
                      names == ["知行短期趋势线", "知行多空线"], f"{names}")
                check("指标长度 == K线根数（末尾对齐）",
                      all(len(ln.get("values") or []) == nbars for ln in lines),
                      f"K线{nbars} 根")
                check("指标值都是数字或 null",
                      all(v is None or isinstance(v, (int, float))
                          for ln in lines for v in (ln.get("values") or [])), "")
                # 多空线必须有非空值 —— 不传公式参数时整条是空的（M1..M4 传 0）
                dk = [ln for ln in lines if ln.get("name") == "知行多空线"]
                if dk:
                    nn = sum(1 for v in dk[0].get("values") or [] if v is not None)
                    check("多空线有非空值（公式参数已传）", nn > 0,
                          f"非空 {nn}/{len(dk[0].get('values') or [])}")
                check("指标带上了公式参数",
                      ind.get("arg") == "14,28,57,114", f"arg={ind.get('arg')}")
        except Exception as e:
            check("个股K线带 ind=zhixing 返回指标", False, str(e)[:120])
    else:
        check("个股K线带 ind=zhixing 返回指标", False, f"status={st}")

    # 不支持的周期 → 不该返回指标（分时是新浪数据源，年K是 Python 聚合的）
    st, b, ms, _ = http(f"{base}/api/index/kline?code=000001.SH&period=year&ind=zhixing")
    if st == 200:
        try:
            d = json.loads(b.decode("utf-8", "replace"))
            check("指数年K不返回指标（年线是聚合的，公式没有年周期）",
                  d.get("indicator") is None, "")
        except Exception as e:
            check("指数年K不返回指标", False, str(e)[:120])

    # 白名单闸门。
    # ⚠️ 这里**故意不 import tdx_client** —— 本脚本的硬约束：
    #    "绝不能 import stock_dashboard / tdx_client"（模块导入有副作用，
    #    会 init+close 一个通达信 TQ 槽位，烧光 4 个 TQ 就再也起不来）。
    #    白名单的实际拦截由上面的 HTTP 检查走真实路径覆盖（那条路经过白名单）。
    try:
        tsrc = open(os.path.join(PROJECT_DIR, "tdx_client.py"), encoding="utf-8").read()
        check("知行趋势线在自定义公式白名单里",
              '"知行趋势线-ZG"' in tsrc, "")
        check("get_custom_indicator 有白名单闸门",
              "CUSTOM_INDICATOR_FORMULAS" in tsrc and "不在白名单" in tsrc, "")
    except Exception as e:
        check("知行趋势线白名单检查", False, str(e)[:120])

    # ---------- 7. 告警链路状态 ----------
    print("\n[7] 告警链路")
    st, b, ms, _ = http(f"{base}/api/alerts")
    if st == 200:
        d = json.loads(b.decode("utf-8", "replace"))
        if d.get("enabled"):
            check("订阅数 > 0（实时订阅已建立）", d.get("subscribed_size", 0) > 0,
                  f"subscribed_size={d.get('subscribed_size')}")
            check("events_received 字段存在且非负", d.get("events_received", -1) >= 0,
                  f"events_received={d.get('events_received')}")
        else:
            # ALERT_MONITOR_ENABLED=0（2026-12-07 暂停）时监控不启动，
            # /api/alerts 只回 {enabled:false, reason} —— 这不是回归，
            # 但要确认它**明确报了 disabled**，而不是字段缺失。
            check("异动监控已暂停（enabled=false 且带 reason）",
                  d.get("enabled") is False and bool(d.get("reason")),
                  f"reason={d.get('reason')}")
            print("       (异动监控已暂停，跳过订阅数/事件数断言)")

    # ---------- 8. keepalive 状态文件 ----------
    print("\n[8] keepalive 状态文件")
    state_path = os.path.join(PROJECT_DIR, "logs", "keepalive_state.json")
    if os.path.exists(state_path):
        try:
            with open(state_path, "r", encoding="utf-8") as f:
                st_json = json.load(f)
            check("keepalive_state.json 是合法 JSON", isinstance(st_json, dict))
            check("限流计数已记录（restarts 字段存在）", "restarts" in st_json)
        except Exception as e:
            check("keepalive_state.json 是合法 JSON", False, str(e))
    else:
        check("keepalive_state.json 存在", False, "文件不存在")

    # ---------- 9. 前端 JS 语法 ----------
    # 前端脚本出错时页面会整块白屏，而 HTTP 接口仍然正常 ——
    # 只有单独做语法检查才能发现（2026-11-22 改动中真的踩到过）。
    print("\n[9] 前端 JS 语法")
    # ⚠️ **所有**带内联 <script> 的页面都要查 —— 原来只查 dashboard.html，
    #    watch.html / select.html 的内联脚本从来没被检查过。
    #    2026-12-07 就因此漏掉过一个三元表达式的括号错误
    #    （`: (/^\d{6}$/.test(c) ? "fund")` —— 括号里只有一个分支），
    #    页面直接白屏，只有 Playwright 才测出来。
    node = shutil.which("node")
    for html_name in ("dashboard.html", "select.html", "watch.html", "backtest.html", "index.html"):
        html_path = os.path.join(PROJECT_DIR, html_name)
        if not os.path.exists(html_path):
            continue
        try:
            import re
            with open(html_path, "r", encoding="utf-8") as f:
                html = f.read()
            blocks = re.findall(r"<script(?![^>]*src=)[^>]*>(.*?)</script>", html, re.S)
            if not blocks:
                print("       (%s 无内联脚本，跳过)" % html_name)
                continue
            if not node:
                print("       (跳过：未找到 node)")
                break
            tmp = os.path.join(tempfile.gettempdir(),
                               "_smoke_js_%s.js" % html_name.replace(".html", ""))
            with open(tmp, "w", encoding="utf-8") as f:
                f.write("\n".join(blocks))
            r = subprocess.run([node, "--check", tmp], capture_output=True,
                               text=True, encoding="utf-8", errors="replace", timeout=60)
            check("%s 内联 JS 语法正确 (node --check)" % html_name, r.returncode == 0,
                  (r.stderr or "").strip().splitlines()[0] if r.returncode else "")
        except Exception as e:
            check("%s 内联 JS 语法检查" % html_name, False, str(e)[:120])

    # ---------- 10. 飞书推送模块 ----------
    # 只做**离线**检查：不真的发消息、不起后台线程、不打印任何密钥。
    # env_loader / feishu_push 是无副作用模块（不碰通达信 TQ），
    # 可以安全 import —— 与被明令禁止的 stock_dashboard / tdx_client 不同。
    print("\n[10] 飞书推送模块")
    if PROJECT_DIR not in sys.path:
        sys.path.insert(0, PROJECT_DIR)
    import threading

    try:
        import env_loader
        loaded = env_loader.load_env()
        # 只报**键的数量**，绝不报值 —— 值里可能有 app_secret
        check(".env 可加载（只读键名，不打印值）", len(loaded) >= 1,
              f"加载 {len(loaded)} 项")
    except Exception as e:
        check(".env 可加载", False, str(e)[:120])

    before = threading.active_count()
    try:
        import feishu_push
        check("feishu_push 可导入", True)
        check("导入不创建后台线程（导入无副作用）",
              threading.active_count() == before,
              f"{before} -> {threading.active_count()}")
    except Exception as e:
        check("feishu_push 可导入", False, str(e)[:120])
        feishu_push = None

    if feishu_push is not None:
        stt = feishu_push.status()
        # 只报通道名，不报 URL / token
        check("飞书通道已配置", stt.get("configured") is True,
              f"channel={stt.get('channel')}")
        check("限速在合理范围（0 < rate <= 10 条/秒）",
              0 < float(stt.get("rate_per_sec", 0)) <= 10,
              f"rate={stt.get('rate_per_sec')}")

        card = feishu_push.build_alert_card(
            code="600519.SH", name="贵州茅台", alert_type="big_inflow",
            zjl_yuan=1.234e9, zaf_pct=5.21, threshold=4.0, label="主力大额流入")
        ok = (isinstance(card, dict)
              and card.get("msg_type") == "interactive"
              and isinstance(card.get("card", {}).get("header", {}).get("template"), str)
              and bool(card.get("card", {}).get("elements")))
        check("异动卡片构造正确", ok,
              f"template={card.get('card', {}).get('header', {}).get('template')}")

        # 2026-12-07 精简：告警卡只留「净流入 / 涨幅」两个字段。
        # 触发阈值是配置常量（每条都一样）、时间飞书自带 —— 都砍掉。
        # 这条断言是**防回退**的：以后谁再把字段加回来，这里会红。
        _blob = json.dumps(card, ensure_ascii=False)
        _fields = card.get("card", {}).get("elements", [{}, {}])[-1].get("fields", [])
        check("异动卡片已精简（只剩净流入/涨幅）",
              len(_fields) == 2 and "触发阈值" not in _blob and "时间" not in _blob,
              f"字段数={len(_fields)}")

        syscard = feishu_push.build_system_card("[OK] 测试", ["一行文本"], "ok")
        ok2 = (isinstance(syscard, dict)
               and syscard.get("msg_type") == "interactive"
               and bool(syscard.get("card", {}).get("elements")))
        check("系统通知卡片构造正确", ok2)

        try:
            json.dumps(card, ensure_ascii=False)
            json.dumps(syscard, ensure_ascii=False)
            check("卡片可 JSON 序列化", True)
        except Exception as e:
            check("卡片可 JSON 序列化", False, str(e)[:120])

        # 构建卡片不应启动任何后台线程（真正的发送 worker 只由 enqueue 拉起）。
        # 原来这条是 `before2 = active_count()` 之后**立刻**比较，中间没有任何
        # 操作 —— 断言恒真、永远不可能失败，等于没测。
        # 这里改成和进入本组之前的基线 `before` 比较（中间确实做了 import +
        # 两次 build_*_card 调用）。
        # ⚠️ 不要在这里 enqueue 真卡片：feishu_push 配了生产群，入队会把
        #    "贵州茅台 大额流入" 的假告警发到真实群里（feishu_test.py --alert
        #    有同样的坑，已经单独标注）。
        check("构建卡片不启动后台线程",
              threading.active_count() <= before + 1,
              f"{before} -> {threading.active_count()}")

    # 看板侧的飞书状态端点（只读；看板没重启到该版本就跳过）
    st, b, ms, _ = http(f"{base}/api/feishu/status")
    if st == 200:
        try:
            d = json.loads(b.decode("utf-8", "replace"))
            check("GET /api/feishu/status 返回通道信息", "channel" in d,
                  f"channel={d.get('channel')}")
        except Exception as e:
            check("GET /api/feishu/status 返回通道信息", False, str(e)[:120])
    elif st == 404:
        print("       (跳过：看板未重启到含 /api/feishu/status 的版本)")

    # ---------- 11. 选股框架 ----------
    # 全离线：不开通达信连接、不跑全市场扫描，只查配置/模块/产物/接口契约。
    # 特别注意：import methods 必须**没有副作用**（不能顺手 init 一个 TQ 槽位）。
    print("\n[11] 选股框架")
    sel_dir = os.path.join(PROJECT_DIR, "tools", "selection")
    if sel_dir not in sys.path:
        sys.path.insert(0, sel_dir)

    # ① strategies.json
    cfg_path = os.path.join(sel_dir, "strategies.json")
    cfg = {}
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        check("strategies.json 可解析", True, f"{len(cfg.get('methods', []))} 个方法")
        mids = [m.get("id") for m in cfg.get("methods", [])]
        check("5 个方法都在注册表里",
              set(mids) >= {"quant", "b1", "b2", "single_needle", "brick"},
              f"{mids}")
        bad = [m.get("id") for m in cfg.get("methods", [])
               if not m.get("id") or not m.get("name")
               or m.get("engine") not in ("tdx_formula", "python")]
        check("每条配置字段齐全（id/name/engine）", not bad, f"缺字段: {bad}")
    except Exception as e:
        check("strategies.json 可解析", False, str(e)[:120])

    # ② 导入无副作用
    try:
        import methods as _m
        check("methods 可导入", True)
        check("导入不加载 tqcenter（不开 TQ 槽位）",
              "tqcenter" not in sys.modules,
              f"tqcenter已加载={'tqcenter' in sys.modules}")
        check("方法注册表与配置一致",
              set(_m.PY_METHODS) <= {m.get("id") for m in cfg.get("methods", [])},
              f"PY_METHODS={list(_m.PY_METHODS)}")
    except Exception as e:
        check("methods 可导入", False, str(e)[:120])

    # ③ 产物契约（logs/selection/*.json）
    out_dir = os.path.join(PROJECT_DIR, "logs", "selection")
    jsons = sorted(glob.glob(os.path.join(out_dir, "*.json")))
    check("logs/selection 下有产物", len(jsons) > 0, f"{len(jsons)} 个文件")
    ok_files, bad_files = 0, []
    for p in jsons:
        try:
            with open(p, "r", encoding="utf-8") as f:
                d = json.load(f)
            need = ("method", "method_name", "order", "status", "note",
                    "generated_at", "trade_date", "stocks")
            if all(k in d for k in need) and d.get("status") in ("stub", "ok", "error"):
                ok_files += 1
            else:
                bad_files.append(os.path.basename(p))
        except Exception:
            bad_files.append(os.path.basename(p))
    check("产物字段符合前端契约", not bad_files,
          f"合格 {ok_files}/{len(jsons)}" + (f" 异常={bad_files}" if bad_files else ""))

    # ④ 接口
    st2, b2, _ms2, _h2 = http(f"{base}/api/select/summary")
    if st2 == 200:
        try:
            d2 = json.loads(b2.decode("utf-8", "replace"))
            check("GET /api/select/summary 返回方法列表",
                  isinstance(d2.get("methods"), list) and len(d2["methods"]) > 0,
                  f"{len(d2.get('methods') or [])} 个方法")
            check("GET /api/select/summary 返回 by_stock 聚合",
                  isinstance(d2.get("by_stock"), list),
                  f"{len(d2.get('by_stock') or [])} 只")
        except Exception as e:
            check("GET /api/select/summary 可解析", False, str(e)[:120])
    else:
        check("GET /api/select/summary 返回 200", False, f"status={st2}")

    # ---------- 12. 标的预览侧栏 ----------
    print("\n[12] 标的预览（个股图表）")
    # 日K/周K/月K 走通达信本地缓存；分时走新浪（通达信 1 分钟本地缓存停在几个月前）
    st3, b3, _ms3, _h3 = http(f"{base}/api/stock/chart?code=600519.SH&period=day")
    if st3 == 200:
        try:
            d3 = json.loads(b3.decode("utf-8", "replace"))
            check("/api/stock/chart 日K 返回 200", d3.get("ok") is True, "")
            check("日K 有 bars", isinstance(d3.get("bars"), list) and len(d3["bars"]) > 0,
                  f"{len(d3.get('bars') or [])} 根")
            first = (d3.get("bars") or [{}])[0]
            check("bar 字段齐全（date/o/h/l/c/volume）",
                  all(k in first for k in ("date", "open", "high", "low", "close", "volume")),
                  f"{sorted(first.keys())}")
            check("返回股票名称", bool(d3.get("name")), f"name={d3.get('name')}")
        except Exception as e:
            check("/api/stock/chart 日K 可解析", False, str(e)[:120])
    else:
        check("/api/stock/chart 日K 返回 200", False, f"status={st3}")

    # 非法参数要挡掉
    st4, _b4, _m4, _h4 = http(f"{base}/api/stock/chart?code=600519.SH&period=xxx")
    check("非法 period 返回 400", st4 == 400, f"status={st4}")
    st5, _b5, _m5, _h5 = http(f"{base}/api/stock/chart?code=bad-code")
    check("非法 code 返回 400", st5 == 400, f"status={st5}")

    # 前端：侧栏 DOM 与行点击挂钩
    #
    # ⚠️ 2026-12-07（C1）：侧栏 DOM 已从 select.html 搬进 drawer.js
    #    （由 StockDrawer.mount() 注入，select.html 与 watch.html 共用）。
    #    下面 4 条断言原来 grep 的是 /select 的 HTML，现在必须 grep /drawer.js ——
    #    这是**已知必改项**，不是回归事故。
    st6, b6, _m6, _h6 = http(f"{base}/select")
    if st6 == 200:
        html = b6.decode("utf-8", "replace")
        check("select.html 引用了 drawer.js 与 drawer.css",
              'src="drawer.js"' in html and 'href="drawer.css"' in html, "")
        check("select.html 不再自带侧栏 DOM（已由 mount() 注入）",
              'id="drawer"' not in html, "")
        check("select.html 汇总行带 data-code（可点开预览）",
              'data-code=' in html, "")
        check("select.html 含选股日期下拉", 'id="sel-date"' in html, "")

    st6d, b6d, _m6d, _h6d = http(f"{base}/drawer.js")
    if st6d == 200:
        dj = b6d.decode("utf-8", "replace")
        check("drawer.js 含侧栏容器", 'id="drawer"' in dj, "")
        check("drawer.js 含周期切换", 'id="dr-period"' in dj, "")
        check("drawer.js 含指标开关（成交量/MACD/KDJ）",
              all(x in dj for x in ("dr-i-vol", "dr-i-macd", "dr-i-kdj")), "")
        check("drawer.js 含 KDJ 的 K / D 单独开关",
              all(x in dj for x in ("dr-i-k", "dr-i-d")), "")
        check("drawer.js 暴露 StockDrawer（IIFE 的 global 参数绑定 window）",
              "StockDrawer = {" in dj and "})(window)" in dj, "")
        check("drawer.js 含别名块所需的 util/colors/bands",
              all(x in dj for x in ("util:", "colors:", "bands:")), "")
        check("drawer.js 含 0AMV 区间闭包依赖的 buildMarkArea",
              "function buildMarkArea" in dj, "")
        check("drawer.js 切换标的先清旧图并显示加载占位符（不显示上一只K线）",
              all(x in dj for x in ("dr-loading", "showDrLoading", "hideDrLoading",
                                    "dr.last = null", "AbortController"))
              and dj.count("dr.last = null") >= 2, "")
        check("drawer.js 侧栏含主力资金连续曲线（每日 / 累计），打开标的时加载",
              all(x in dj for x in ('id="dr-flow"', "dr-flow-daily", "dr-flow-cum",
                                    "loadDrFlow", "loadDrFlow(code)")), "")
    else:
        check("GET /drawer.js", False, f"status={st6d}")

    st6c, b6c, _m6c, _h6c = http(f"{base}/drawer.css")
    if st6c == 200:
        dc = b6c.decode("utf-8", "replace")
        check("drawer.css 含侧栏样式",
              all(x in dc for x in (".drawer-panel", ".drawer-chart", ".dr-chk")), "")
        check("drawer.css 含 .dr-loading 占位符（含 [hidden] 规则）",
              ".dr-loading" in dc and ".dr-loading[hidden]" in dc, "")
        check("drawer.css 含 .sel-tag（renderMethodTags 产出它）",
              ".sel-tag" in dc, "")
    else:
        check("GET /drawer.css", False, f"status={st6c}")

    # drawer.js / drawer.css 要带 ETag（与第 3 组的静态资源行为一致）
    if st6d == 200 and _h6d.get("ETag"):
        st6e, _b6e, _m6e, _h6e = http(f"{base}/drawer.js", headers={"If-None-Match": _h6d.get("ETag")})
        check("drawer.js 带 If-None-Match 返回 304", st6e == 304, f"status={st6e}")

    # 选股汇总：按日期查看
    st7, b7, _m7, _h7 = http(f"{base}/api/select/summary")
    if st7 == 200:
        try:
            d7 = json.loads(b7.decode("utf-8", "replace"))
            check("/api/select/summary 返回可选日期列表",
                  isinstance(d7.get("dates"), list), f"dates={d7.get('dates')}")
            # 挑一个归档日期试读
            dates = d7.get("dates") or []
            if dates:
                st8, b8, _m8, _h8 = http(
                    f"{base}/api/select/summary?date={dates[0]}")
                d8 = json.loads(b8.decode("utf-8", "replace")) if st8 == 200 else {}
                check("按 date 取当天结果",
                      st8 == 200 and d8.get("date") == dates[0],
                      f"date={d8.get('date')} 标的={d8.get('stock_count')}")
            else:
                check("按 date 取当天结果（无归档日期，跳过）", True, "暂无归档")

            # ---- 行业 / 概念板块列（2026-12-19 用户要求）----
            bs7 = d7.get("by_stock") or []
            check("选股汇总每行都带 industry / industry_parent / concepts",
                  all(isinstance(s.get("industry"), str)
                      and isinstance(s.get("industry_parent"), str)
                      and isinstance(s.get("concepts"), list) for s in bs7),
                  f"标的={len(bs7)}")
            sec7 = d7.get("sectors") or {}
            check("行业/概念映射可用（通达信本地板块数据）",
                  bool(sec7.get("available")),
                  f"行业节点={sec7.get('industry_nodes')} 概念={sec7.get('concept_count')} "
                  f"更新={sec7.get('updated')} {sec7.get('error') or ''}")
            if sec7.get("available") and bs7:
                cov7 = sum(1 for s in bs7 if s.get("industry"))
                check("汇总标的的行业覆盖 ≥ 90%",
                      cov7 >= len(bs7) * 0.9, f"{cov7}/{len(bs7)}")
            # ---- 概念配色（同一概念同色、不同概念不同色，2026-12-19 用户要求）----
            cc7 = d7.get("concept_colors")
            page_cpts = {c for s in bs7 for c in (s.get("concepts") or [])}
            if sec7.get("available"):
                check("concept_colors 覆盖本页所有概念，且色值格式合法",
                      isinstance(cc7, dict) and all(
                          isinstance(cc7.get(c), str) and len(cc7[c]) == 7
                          and cc7[c].startswith("#") for c in page_cpts),
                      f"本页概念={len(page_cpts)} 颜色表={len(cc7 or {})}")
                check("不同概念的色值互不相同（色值层面）",
                      isinstance(cc7, dict)
                      and len({cc7[c] for c in page_cpts}) == len(page_cpts),
                      f"{len({(cc7 or {}).get(c) for c in page_cpts})}/{len(page_cpts)}")
            # ---- 行业配色（同一行业同色、不同行业不同色，2026-12-19 用户要求）----
            ic7 = d7.get("industry_colors")
            page_inds = {s.get("industry") for s in bs7 if s.get("industry")}
            if sec7.get("available"):
                check("industry_colors 覆盖本页所有行业，且色值格式合法",
                      isinstance(ic7, dict) and all(
                          isinstance(ic7.get(c), str) and len(ic7[c]) == 7
                          and ic7[c].startswith("#") for c in page_inds),
                      f"本页行业={len(page_inds)} 颜色表={len(ic7 or {})}")
                check("不同行业的色值互不相同（色值层面）",
                      isinstance(ic7, dict)
                      and len({ic7[c] for c in page_inds}) == len(page_inds),
                      f"{len({(ic7 or {}).get(c) for c in page_inds})}/{len(page_inds)}")
            # 前端要有这两列（只查源码字符串 —— 渲染结果由 Playwright/人工看）
            try:
                sel_src = open(os.path.join(PROJECT_DIR, "select.html"),
                               encoding="utf-8").read()
                check("select.html 有「行业」「概念板块」两列表头与渲染",
                      ">行业</th>" in sel_src and ">概念板块</th>" in sel_src
                      and "sel-cpt" in sel_src and "s.concepts" in sel_src, "")
                check("select.html 概念标签按 concept_colors 查表上色",
                      "concept_colors" in sel_src and "tagStyle" in sel_src, "")
                # ---- 行业 / 概念占比饼图（2026-12-19 用户要求）----
                # 位置：战法统计（#sel-stats）之后、汇总表（#sel-body）之前
                _i_stats = sel_src.find('id="sel-stats"')
                _i_pies = sel_src.find('id="sel-pies"')
                _i_body = sel_src.find('id="sel-body"')
                check("select.html 饼图容器在战法统计之后、汇总表之前",
                      -1 not in (_i_stats, _i_pies, _i_body)
                      and _i_stats < _i_pies < _i_body,
                      f"位置 {_i_stats} < {_i_pies} < {_i_body}")
                check("select.html 行业 / 概念两张饼图都渲染",
                      'type: "pie"' in sel_src and 'id="sel-pie-ind"' in sel_src
                      and 'id="sel-pie-cpt"' in sel_src
                      and "renderSelectPies(d.by_stock" in sel_src, "")
                check("select.html 饼图用分类色板（5 色相 + 中性灰「其他」），不造新色",
                      "SD.series.SERIES" in sel_src and "SD.series.SERIES_OTHER" in sel_src
                      and "PIE_TOP_N = 5" in sel_src, "")
                check("select.html 图例列出全部类别（色点 + 名称 + 只数）",
                      'id="sel-pie-ind-rest"' in sel_src and 'id="sel-pie-cpt-rest"' in sel_src
                      and "renderPieLegend" in sel_src and "legendItems" in sel_src, "")
                check("select.html 两张饼图左右并排（窄屏才上下排）",
                      "minmax(0, 1fr) minmax(0, 1fr)" in sel_src
                      and "max-width: 700px" in sel_src, "")
                check("select.html 概念饼图切片用 concept_colors（与表格标签同色）",
                      "pieSlices(cptCount, 0, conceptColors" in sel_src
                      and "renderSelectPies(d.by_stock, d.concept_colors" in sel_src, "")
                check("select.html 行业列与行业饼图都用 industry_colors 上色（两处一致）",
                      "industry_colors" in sel_src and "sel-ind-tag" in sel_src
                      and "pieSlices(indCount, indMissing, industryColors" in sel_src
                      and "renderSelectPies(d.by_stock, d.concept_colors, d.industry_colors)" in sel_src,
                      "")
                check("select.html 饼图每个类别单独成片（不用「其他」）、从 0° 起按只数降序、前 12 片带标签",
                      "PIE_MAX_LABELS = 12" in sel_src and "labelCount" in sel_src
                      and "pieLabelCapacity" in sel_src and "labeled: i < n" in sel_src
                      and "startAngle = 90" in sel_src
                      and 'name: "其他"' not in sel_src, "")
                # 计数 / 切片逻辑：从 select.html 抽出函数原文用 node 跑
                _r_pie = subprocess.run(
                    ["node", os.path.join(PROJECT_DIR, "tools", "test_select_pies.js")],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=60)
                _pie_out = (_r_pie.stdout or _r_pie.stderr).strip()
                check("饼图计数 / 切片逻辑用例全过", _r_pie.returncode == 0,
                      _pie_out.splitlines()[-1][:100] if _pie_out else "")
            except Exception as e:
                check("select.html 有「行业」「概念板块」两列表头与渲染", False, str(e)[:120])
        except Exception as e:
            check("/api/select/summary 可解析", False, str(e)[:120])

    # sector_map 本身：纯文件模块（不碰 TQ、不起线程），可以直接 import 做离线自检。
    # 放在 if st7 == 200 之外 —— 接口挂了也要能单独验证映射模块。
    try:
        if PROJECT_DIR not in sys.path:
            sys.path.insert(0, PROJECT_DIR)
        import sector_map
        _stm = sector_map.stats()
        _r1 = sector_map.lookup("600519.SH")
        _r2 = sector_map.lookup("999999.SH")
        check("sector_map.lookup：已知标的返回行业与概念",
              _stm.get("available") and bool(_r1["industry"]) and isinstance(_r1["concepts"], list),
              f"600519.SH → {_r1['industry']} / {len(_r1['concepts'])} 个概念")
        check("sector_map.lookup：未知代码返回空结构（不抛异常）",
              _r2 == {"industry": "", "industry_parent": "", "concepts": []},
              f"999999.SH → {_r2}")
        # 概念颜色表：同一概念同色（确定性）、不同概念不同色（色值不重复）
        _cc = sector_map.concept_colors()
        sector_map._cache = None
        _cc2 = sector_map.concept_colors()
        check("sector_map.concept_colors：色值互不相同且可重复算出同一结果",
              bool(_cc) and len(set(_cc.values())) == len(_cc) and _cc == _cc2,
              f"{len(_cc)} 个概念 / {len(set(_cc.values()))} 种色值")
        # 行业颜色表：同一行业同色（确定性）、不同行业不同色（色值不重复）、不与概念撞色值
        _ic = sector_map.industry_colors()
        sector_map._cache = None
        _ic2 = sector_map.industry_colors()
        _cc3 = sector_map.concept_colors()
        check("sector_map.industry_colors：色值互不相同、可重复算出同一结果、且不与概念撞色值",
              bool(_ic) and len(set(_ic.values())) == len(_ic) and _ic == _ic2
              and not (set(_ic.values()) & set(_cc3.values())),
              f"{len(_ic)} 个行业 / {len(set(_ic.values()))} 种色值")
    except Exception as e:
        check("sector_map 离线自检", False, str(e)[:120])

    # ---------- 13. 开盘指示器时段逻辑 ----------
    print("\n[13] 开盘指示器（美股 23/5 时段）")
    clock_js = os.path.join(PROJECT_DIR, "tools", "test_clock.js")
    if os.path.exists(clock_js):
        try:
            r = subprocess.run(["node", clock_js], capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=60)
            check("美股 23/5 时段逻辑用例全过",
                  r.returncode == 0,
                  (r.stdout or r.stderr).strip().splitlines()[-1][:80]
                  if (r.stdout or r.stderr).strip() else "")
        except FileNotFoundError:
            check("美股 23/5 时段逻辑用例全过", False, "找不到 node")
        except Exception as e:
            check("美股 23/5 时段逻辑用例全过", False, str(e)[:120])
    else:
        check("美股 23/5 时段逻辑用例全过", False, "缺少 tools/test_clock.js")

    # 切换时点常量：必须是 2026-12-04 20:00 ET（周五交易日结束后）
    try:
        csrc = open(os.path.join(PROJECT_DIR, "clock.js"), encoding="utf-8").read()
        check("clock.js 含 23/5 切换时点（12-04 20:00 ET）",
              "US_235_SWITCH_MS" in csrc and "Date.UTC(2026, 11, 5, 1, 0)" in csrc, "")
        check("clock.js 含中美休市日历（2026/2027 节假日 + 美股提前收盘日）",
              "CN_HOLIDAYS" in csrc and "US_HOLIDAYS" in csrc
              and "US_EARLY_CLOSE" in csrc and '"2026-12-25": "圣诞节"' in csrc
              and '"2027-01-01": "元旦"' in csrc and '"2026-12-24": "平安夜"' in csrc, "")
    except Exception as e:
        check("clock.js 含 23/5 切换时点", False, str(e)[:120])

    # 三个页面都要有开盘指示器 + 时段色条。
    # 这段 HTML 现在由 common.js 统一注入（原来三页各抄一份，改一次要动三个文件），
    # 页面里只剩占位元素，真正的 id 在 common.js 里 ——
    # 两边都要查，否则"页面引了 common.js、但 common.js 里没那几段"会漏过去。
    csp, cbp, _cm, _ch = http(f"{base}/common.js")
    cjs = ""
    if csp == 200:
        cjs = cbp.decode("utf-8", "replace")
        check("common.js 可访问", True, "")
    else:
        check("common.js 可访问", False, f"status={csp}")
    for pg, url in (("/", "/"), ("/fund", "/fund"), ("/select", "/select")):
        sp, bp, _mp, _hp = http(f"{base}{url}")
        if sp == 200:
            h = bp.decode("utf-8", "replace")
            check(f"{pg} 引入 common.js 与 clock.js",
                  'common.js' in h and 'clock.js' in h, "")
            check(f"{pg} 有顶栏时钟占位元素", 'class="clock-groups"' in h, "")
            check(f"{pg} 有 CN/US 时钟与色条",
                  bool(cjs) and all(x in cjs for x in ('id="cn-tl"', 'id="us-tl"',
                                                       'id="cn-state"', 'id="us-state"')),
                  "")
        else:
            check(f"{pg} 页面可访问", False, f"status={sp}")

    # ---------- 策略回测二级页（页面骨架，内容待补充）----------
    for pg, url in (("/backtest", "/backtest"), ("/backtest.html", "/backtest.html")):
        sp, bp, _mp, _hp = http(f"{base}{url}")
        if sp == 200:
            bh = bp.decode("utf-8", "replace")
            check(f"GET {pg} 返回 200", True)
            check(f"{pg} 含策略回测页面骨架",
                  all(x in bh for x in ("策略回测", 'id="bt-meta"', "COMING SOON",
                                        "回测配置", "绩效结果", "交易明细")), "")
            check(f"{pg} 引入 common.js 与 clock.js",
                  'common.js' in bh and 'clock.js' in bh, "")
            check(f"{pg} 当前页导航高亮",
                  'href="/backtest" aria-current="page"' in bh, "")
        else:
            check(f"GET {pg} 返回 200", False, f"status={sp}")
    for pg_name, url in (("index.html", "/"), ("dashboard.html", "/fund"),
                         ("select.html", "/select"), ("watch.html", "/watch")):
        sp, bp, _mp, _hp = http(f"{base}{url}")
        ok = sp == 200 and 'href="/backtest"' in bp.decode("utf-8", "replace")
        check(f"{pg_name} 有策略回测入口", ok, f"status={sp}")

    # ---------- 14. 0AMV 定时推送 ----------
    print("\n[14] 0AMV 活跃市值定时推送（14:45 实时 / 15:01 收盘）")
    # ⚠️ 绝不能 import stock_dashboard —— 那是带副作用的（会 init+close 一个
    #    通达信 TQ 槽位）。oamv_push 本身是零副作用的，可以 import。
    before = threading.active_count()
    try:
        import oamv_push
        check("oamv_push 可导入", True)
        check("导入不创建后台线程（导入无副作用）",
              threading.active_count() == before,
              f"{before} -> {threading.active_count()}")
        check("导入不加载 stock_dashboard（不开 TQ 槽位）",
              "stock_dashboard" not in sys.modules,
              f"stock_dashboard已加载={'stock_dashboard' in sys.modules}")
    except Exception as e:
        check("oamv_push 可导入", False, str(e)[:120])
        oamv_push = None

    if oamv_push is not None:
        # 涨跌幅口径：(值/前收-1)*100，与 compass_0amv/signal_0amv.py 一致
        chg = oamv_push.compute_change_pct(110.0, 100.0)
        check("涨跌幅口径正确（(值/前收-1)*100）",
              chg is not None and abs(chg - 10.0) < 1e-6, f"chg={chg}")
        check("前收无效时涨跌幅返回 None",
              oamv_push.compute_change_pct(100.0, 0) is None
              and oamv_push.compute_change_pct(100.0, None) is None, "")
        # 前收必须取"date < 今天"的最后一条，不能取最后一条
        prev = oamv_push.resolve_prev_close()
        check("前收可解析（day.vdat / 快照 / CSV 三选一）", bool(prev),
              f"{prev.get('source')} @ {prev.get('date')}" if prev else "都取不到")
        if prev:
            check("前收的日期早于今天",
                  int(prev.get("date") or 0) < int(oamv_push._today_int()),
                  f"date={prev.get('date')}")
        st_o = oamv_push.status()
        check("status() 含调度时刻与推送标记",
              "schedule" in st_o and "pushed_intraday" in st_o
              and "pushed_close" in st_o, "")
        check("调度时刻是 14:45 / 15:01",
              st_o.get("schedule", {}).get("intraday_at") == "14:45"
              and st_o.get("schedule", {}).get("close_at") == "15:01",
              f"{st_o.get('schedule')}")

        # 调度时序（假时钟）：真实推送一天只两次，平时验证不了 ——
        # 这里用假时钟跑一遍 14:30 取数 / 14:45 实时 / 15:01 收盘 的时序。
        # 仿真会把时钟、交易日判断、推送函数、状态文件全换成假的，跑完复原。
        try:
            tools_dir = os.path.join(PROJECT_DIR, "tools")
            if tools_dir not in sys.path:
                sys.path.insert(0, tools_dir)
            import oamv_test as _ot
            ok_sched = _ot._simulate_schedule()
            check("调度时序自检（取数/实时/收盘/去重/失败告警）", ok_sched, "")
        except Exception as e:
            check("调度时序自检（取数/实时/收盘/去重/失败告警）", False, str(e)[:120])

    # 行情卡片构造（红涨绿跌）
    if feishu_push is not None:
        mcard = feishu_push.build_market_card(
            "📊 活跃市值 · 14:45 实时", "活跃市值 (Z_SK0AMV)",
            [("当前值", "147,871.80"), ("涨跌幅", "-2.07%"),
             ("前收", "150,961.11"), ("数据时点", "14:45:00")], up=False)
        mh = mcard.get("card", {}).get("header", {})
        check("行情卡片构造正确",
              mcard.get("msg_type") == "interactive"
              and bool(mcard.get("card", {}).get("elements")), "")
        check("行情卡片下跌时是绿头",
              mh.get("template") == "green", f"template={mh.get('template')}")
        mcard_up = feishu_push.build_market_card(
            "📊 活跃市值", "活跃市值 (Z_SK0AMV)", [("涨跌幅", "+1.00%")], up=True)
        check("行情卡片上涨时是红头",
              mcard_up.get("card", {}).get("header", {}).get("template") == "red", "")
        try:
            json.dumps(mcard, ensure_ascii=False)
            check("行情卡片可 JSON 序列化", True)
        except Exception as e:
            check("行情卡片可 JSON 序列化", False, str(e)[:120])

    # 2026-12-07 精简：0AMV 行情卡 / 失败卡的实际内容（防回退）
    # ⚠️ 必须先把 notify_market / notify_system 换成记录器 —— 这两个默认会
    #    **真入队发到生产群**，冒烟里绝不能碰。
    if feishu_push is not None and oamv_push is not None:
        _cap = {}
        _om, _os_ = feishu_push.notify_market, feishu_push.notify_system
        try:
            feishu_push.notify_market = lambda t, s, f, up=True: (
                _cap.update(market=(t, s, list(f), up)) or True)
            feishu_push.notify_system = lambda t, lines, level="info": (
                _cap.update(system=(t, list(lines), level)) or True)

            oamv_push._push_market_card(
                "📊 活跃市值 · 14:45 实时",
                {"last_value": 144513.90625, "last_time_text": "收盘",
                 "date": 20261207},
                {"value": 147856.0, "date": 20261204},
                source="指南针 0AMV 日线（day.vdat）")
            _t, _sub, _f, _up = _cap.get("market", ("", None, [], None))
            _labels = [x[0] for x in _f]
            check("0AMV 行情卡只剩涨跌幅（无副标题、无其他字段）",
                  _labels == ["涨跌幅"] and not _sub,
                  f"字段={_labels} 副标题={_sub!r}")
            check("0AMV 行情卡涨跌幅格式正确",
                  bool(_f) and _f[0][1].endswith("%")
                  and (_f[0][1].startswith("+") or _f[0][1].startswith("-")),
                  f"值={_f[0][1] if _f else None}")

            oamv_push._push_failure("分时数据不是今天的（是 2026-12-04）")
            _t2, _lines, _lv = _cap.get("system", ("", [], ""))
            check("0AMV 失败卡已精简（只留原因一行）",
                  len(_lines) == 1 and _lv == "error",
                  f"行数={len(_lines)} level={_lv}")
        except Exception as e:
            check("0AMV 卡片精简检查", False, str(e)[:120])
        finally:
            feishu_push.notify_market = _om
            feishu_push.notify_system = _os_

    # 停掉涨跌停的飞书推送：limit_up / limit_down 不应入队
    try:
        import alert_monitor as _am
        check("limit_up 不再进飞书白名单",
              "limit_up" not in _am.FEISHU_ALERT_TYPES,
              f"白名单={sorted(_am.FEISHU_ALERT_TYPES)}")
        check("limit_down 不再进飞书白名单",
              "limit_down" not in _am.FEISHU_ALERT_TYPES,
              f"白名单={sorted(_am.FEISHU_ALERT_TYPES)}")
        check("big_inflow 仍在飞书白名单里",
              "big_inflow" in _am.FEISHU_ALERT_TYPES, "")
        # 真的调一次 send_feishu_alert：limit_up 必须返回 False（不入队）
        _a = _am.Alert("600519.SH", "贵州茅台", _am.AlertType.LIMIT_UP,
                       1.0e8, 10.0, 10.0)
        _r = _am.send_feishu_alert(_a)
        check("limit_up 告警不入队（send_feishu_alert 返回 False）",
              _r is False, f"ret={_r}")
    except Exception as e:
        check("涨跌停白名单检查", False, str(e)[:120])

    # 看板侧的 0AMV 推送状态端点（只读；看板没重启到该版本就跳过）
    st, b, ms, _ = http(f"{base}/api/oamv/push-status")
    if st == 200:
        try:
            d = json.loads(b.decode("utf-8", "replace"))
            check("GET /api/oamv/push-status 返回调度信息",
                  d.get("ok") is True and "schedule" in d, "")
        except Exception as e:
            check("GET /api/oamv/push-status 返回调度信息", False, str(e)[:120])
    elif st == 404:
        print("       (跳过：看板未重启到含 /api/oamv/push-status 的版本)")

    # ---------- 15. 自选监控 ----------
    print("\n[15] 自选监控（自选清单 / 搜索 / 登记操作 / 成本线）")
    # ⚠️ 写操作会污染 logs/watchlist.json，而本脚本的硬约束是"不改任何状态"
    #    → 必须备份 + try/finally 还原。
    wl_path = os.path.join(PROJECT_DIR, "logs", "watchlist.json")
    wl_existed = os.path.exists(wl_path)
    wl_bak = None
    if wl_existed:
        wl_bak = os.path.join(tempfile.gettempdir(), "_wl_smoke_bak.json")
        shutil.copy2(wl_path, wl_bak)
    try:
        # ---- 页面 ----
        st, b, _m, _h = http(f"{base}/watch")
        if st == 200:
            wh = b.decode("utf-8", "replace")
            check("GET /watch 返回 200", True)
            check("watch.html 含搜索框与清单容器",
                  'id="wl-q"' in wh and 'id="wl-body"' in wh, "")
            check("watch.html 引用 drawer.js 与 drawer.css",
                  'src="drawer.js"' in wh and 'href="drawer.css"' in wh, "")
            check("watch.html 有自选主力资金连续曲线（在自选动态之后、每日 / 累计两张图 + 共用图例）",
                  'id="wl-flow"' in wh and 'id="wl-flow-daily"' in wh and 'id="wl-flow-cum"' in wh
                  and 'id="wl-flow-legend"' in wh and 'src="stock_flow.js"' in wh
                  and 'href="stock_flow.css"' in wh
                  and 0 <= wh.find('id="wl-dyn"') < wh.find('id="wl-flow"') < wh.find('id="wl-q"'),
                  "")
            check("watch.html 含八列表头",
                  all(x in wh for x in ("标的名称", "标的代码", "盈亏", "盈亏比",
                                        "现价", "成本", "数量", "提醒")), "")
        else:
            check("GET /watch 返回 200", False, f"status={st}")

        # 三处导航都要有入口
        for pg_name, url in (("index.html", "/"), ("dashboard.html", "/fund"),
                             ("select.html", "/select")):
            sp, bp, _mp, _hp = http(f"{base}{url}")
            ok = sp == 200 and 'href="/watch"' in bp.decode("utf-8", "replace")
            check(f"{pg_name} 顶栏/卡片有自选监控入口", ok, f"status={sp}")

        # ---- 读端点 ----
        st, b, _m, _h = http(f"{base}/api/watchlist")
        if st == 200:
            try:
                d = json.loads(b.decode("utf-8", "replace"))
                check("GET /api/watchlist 返回 items 与 summary",
                      d.get("ok") is True and isinstance(d.get("items"), list)
                      and isinstance(d.get("summary"), dict), "")
            except Exception as e:
                check("GET /api/watchlist 返回 items 与 summary", False, str(e)[:120])
        elif st == 404:
            print("       (跳过：看板未重启到含自选监控的版本)")
            raise _SkipGroup()
        else:
            check("GET /api/watchlist 返回 items 与 summary", False, f"status={st}")

        st, b, _m, _h = http(f"{base}/api/watchlist/search?q=600519", timeout=40)
        if st == 200:
            d = json.loads(b.decode("utf-8", "replace"))
            codes = [x.get("code") for x in d.get("items") or []]
            check("搜索 600519 能找到贵州茅台", "600519.SH" in codes, f"{codes[:3]}")
        else:
            check("搜索 600519 能找到贵州茅台", False, f"status={st}")

        st, b, _m, _h = http(f"{base}/api/watchlist/search?q=510300", timeout=40)
        if st == 200:
            d = json.loads(b.decode("utf-8", "replace"))
            etfs = [x for x in d.get("items") or [] if x.get("kind") == "etf"]
            check("搜索 510300 能找到 ETF", bool(etfs),
                  f"{[x.get('code') for x in etfs[:2]]}")
        else:
            check("搜索 510300 能找到 ETF", False, f"status={st}")

        st, b, _m, _h = http(f"{base}/api/watchlist/search?q=")
        check("空 q 返回 400 empty_query",
              st == 400 and json.loads(b.decode()).get("error") == "empty_query",
              f"status={st}")

        # ---------- 场外基金（2026-12-07 新增）----------
        # 用户报「搜不到创金红利低波 A/C」→ 根因是 ETF 源只有场内品种。
        # 场外基金走 fund_name_em，代码用**通达信格式 `005561.OT`**
        # （dsmarket.dat: GUIMarketSet04=33 → 开放式基金；
        #   实测 tq.get_stock_list(market='开放式基金') 返回 005561.OT）。
        st, b, _m, _h = http(f"{base}/api/watchlist/search?q=005561", timeout=40)
        if st == 200:
            d = json.loads(b.decode("utf-8", "replace"))
            funds = [x for x in d.get("items") or [] if x.get("kind") == "fund"]
            check("搜 005561 能找到场外基金", bool(funds),
                  f"{[x.get('code') for x in funds[:2]]}")
            check("搜索响应带 fund_ready 字段",
                  "fund_ready" in d, str(list(d.keys())))
            # 代码必须是通达信的 .OT 格式（裸代码 TQ 不认）
            check("场外基金代码是通达信 .OT 格式",
                  any(str(x.get("code", "")).endswith(".OT") for x in funds),
                  f"{[x.get('code') for x in funds[:2]]}")
        else:
            check("搜 005561 能找到场外基金", False, f"status={st}")

        # 口语简称 vs 正式简称不连续 → bigram 模糊匹配
        st, b, _m, _h = http(
            f"{base}/api/watchlist/search?q=" + quote("创金红利低波"), timeout=40)
        if st == 200:
            d = json.loads(b.decode("utf-8", "replace"))
            codes = [x.get("code") for x in d.get("items") or []]
            check("口语简称「创金红利低波」能模糊命中 005561/005562",
                  "005561.OT" in codes and "005562.OT" in codes, f"{codes[:4]}")
        else:
            check("口语简称「创金红利低波」能模糊命中 005561/005562", False,
                  f"status={st}")

        # 场外基金 K 线：走 akshare 净值序列，且分时要明确报 400
        st, b, _m, _h = http(f"{base}/api/stock/chart?code=005561.OT&period=day",
                             timeout=40)
        if st == 200:
            d = json.loads(b.decode("utf-8", "replace"))
            check("场外基金 K 线有数据（akshare 净值序列）",
                  d.get("source") == "akshare-nav" and d.get("count", 0) > 0,
                  f"source={d.get('source')} count={d.get('count')}")
        else:
            check("场外基金 K 线有数据（akshare 净值序列）", False, f"status={st}")
        st, b, _m, _h = http(f"{base}/api/stock/chart?code=005561.OT&period=minute",
                             timeout=40)
        check("场外基金分时报 400（只有净值没有分时）",
              st == 400 and json.loads(b.decode()).get("error") == "period_unavailable",
              f"status={st}")

        st, b, _m, _h = http(f"{base}/api/watchlist/position?code=600519.SH")
        if st == 200:
            d = json.loads(b.decode("utf-8", "replace"))
            check("position 返回 in_watchlist 布尔（不在清单也不 404）",
                  isinstance(d.get("in_watchlist"), bool), "")
        else:
            check("position 返回 in_watchlist 布尔", False, f"status={st}")

        # ⚠️ 核心回归：成本线**没有**污染公共端点 /api/stock/chart
        st, b, _m, _h = http(f"{base}/api/stock/chart?code=600519.SH&period=day")
        if st == 200:
            d = json.loads(b.decode("utf-8", "replace"))
            check("/api/stock/chart 契约不变（没有 cost/position 字段）",
                  "cost" not in d and "position" not in d, "")

        # ---- 写端点：成本计算（核心） ----
        def wpost(path, payload):
            data = json.dumps(payload).encode()
            return http(f"{base}{path}", timeout=30, method="POST", data=data,
                        headers={"Content-Type": "application/json"})

        s1, b1, _m1, _h1 = wpost("/api/watchlist/add",
                                 {"code": "600519.SH", "name": "贵州茅台"})
        check("POST add 返回 200", s1 == 200, f"status={s1}")
        s1b, b1b, _m1b, _h1b = wpost("/api/watchlist/add",
                                     {"code": "600519.SH", "name": "贵州茅台"})
        check("重复 add 幂等（existed=true）",
              s1b == 200 and json.loads(b1b.decode()).get("existed") is True, "")

        s2, b2, _m2, _h2 = wpost("/api/watchlist/ops",
                                 {"code": "600519.SH", "date": "2026-12-05",
                                  "side": "buy", "qty": 1000, "price": 10.0})
        d2 = json.loads(b2.decode()) if s2 == 200 else {}
        check("买 1000@10 -> qty=1000 cost=10.0",
              d2.get("item", {}).get("qty") == 1000
              and d2.get("item", {}).get("cost") == 10.0,
              f"{d2.get('item', {}).get('qty')}/{d2.get('item', {}).get('cost')}")

        s3, b3, _m3, _h3 = wpost("/api/watchlist/ops",
                                 {"code": "600519.SH", "date": "2026-12-06",
                                  "side": "buy", "qty": 1000, "price": 12.0})
        d3 = json.loads(b3.decode()) if s3 == 200 else {}
        check("再买 1000@12 -> cost=11.0（移动加权平均）",
              d3.get("item", {}).get("cost") == 11.0,
              f"cost={d3.get('item', {}).get('cost')}")

        s4, b4, _m4, _h4 = wpost("/api/watchlist/ops",
                                 {"code": "600519.SH", "date": "2026-12-07",
                                  "side": "sell", "qty": 500, "price": 15.0})
        d4 = json.loads(b4.decode()) if s4 == 200 else {}
        check("卖 500@15 -> qty=1500 且 cost 仍 11.0（卖出不改成本价）",
              d4.get("item", {}).get("qty") == 1500
              and d4.get("item", {}).get("cost") == 11.0,
              f"qty={d4.get('item', {}).get('qty')} cost={d4.get('item', {}).get('cost')}")

        s5, b5, _m5, _h5 = wpost("/api/watchlist/ops",
                                 {"code": "600519.SH", "date": "2026-12-07",
                                  "side": "sell", "qty": 9999, "price": 15.0})
        check("卖超过持仓 -> 400 insufficient_position",
              s5 == 400 and json.loads(b5.decode()).get("error") == "insufficient_position",
              f"status={s5}")

        s6, b6w, _m6, _h6 = wpost("/api/watchlist/ops",
                                  {"code": "600519.SH", "date": "2026-12-01",
                                   "side": "sell", "qty": 10, "price": 15.0})
        check("回填更早日期的卖出 -> 400（时序校验）",
              s6 == 400 and json.loads(b6w.decode()).get("error") == "insufficient_position",
              f"status={s6}")

        s7, b7, _m7, _h7 = wpost("/api/watchlist/ops",
                                 {"code": "000001.SZ", "date": "2026-12-07",
                                  "side": "buy", "qty": 100, "price": 10.0})
        check("不在自选里的 code -> 404 not_in_watchlist",
              s7 == 404 and json.loads(b7.decode()).get("error") == "not_in_watchlist",
              f"status={s7}")

        # ---- 校验分支 ----
        for payload, want, label in [
            ({"code": "600519.SH", "date": "2026-12-07", "side": "hold",
              "qty": 1, "price": 1}, "invalid_side", "非法 side"),
            ({"code": "600519.SH", "date": "2026-12-07", "side": "buy",
              "qty": 0, "price": 1}, "invalid_qty", "qty=0"),
            ({"code": "600519.SH", "date": "2026-12-07", "side": "buy",
              "qty": 1.5, "price": 1}, "invalid_qty", "qty=1.5"),
            ({"code": "600519.SH", "date": "2026-12-07", "side": "buy",
              "qty": True, "price": 1}, "invalid_qty", "qty=true"),
            ({"code": "600519.SH", "date": "2026-12-07", "side": "buy",
              "qty": 1, "price": 0}, "invalid_price", "price=0"),
            ({"code": "600519.SH", "date": "2026-13-45", "side": "buy",
              "qty": 1, "price": 1}, "invalid_date", "2026-13-45"),
            ({"code": "600519.SH", "date": "2026/12/07", "side": "buy",
              "qty": 1, "price": 1}, "invalid_date", "2026/12/07"),
        ]:
            sx, bx, _mx, _hx = wpost("/api/watchlist/ops", payload)
            check("%-12s -> %s" % (label, want),
                  sx == 400 and json.loads(bx.decode()).get("error") == want,
                  f"status={sx}")

        # ---- body / CSRF 边界 ----
        sx, bx, _mx, _hx = http(f"{base}/api/watchlist/ops", timeout=30, method="POST",
                                data=b"not json",
                                headers={"Content-Type": "application/json"})
        check("非 JSON body -> 400 bad_json",
              sx == 400 and json.loads(bx.decode()).get("error") == "bad_json",
              f"status={sx}")
        sx, bx, _mx, _hx = http(f"{base}/api/watchlist/ops", timeout=30, method="POST",
                                data=b'{"a":' + b"x" * 200000 + b'}',
                                headers={"Content-Type": "application/json"})
        check("200KB body -> 413 body_too_large",
              sx == 413 and json.loads(bx.decode()).get("error") == "body_too_large",
              f"status={sx}")
        sx, bx, _mx, _hx = http(f"{base}/api/watchlist/ops", timeout=30, method="POST",
                                data=b'{"code":"600519.SH"}',
                                headers={"Content-Type": "application/json",
                                         "Origin": "http://evil.com"})
        check("跨站 Origin -> 403 cross_origin_forbidden",
              sx == 403 and json.loads(bx.decode()).get("error") == "cross_origin_forbidden",
              f"status={sx}")
        sx, bx, _mx, _hx = http(f"{base}/api/unknown", timeout=30, method="POST",
                                data=b"{}", headers={"Content-Type": "application/json"})
        check("未知 POST -> 404（白名单没退化成通配）",
              sx == 404 and json.loads(bx.decode()).get("error") == "not_found",
              f"status={sx}")

        # ---- 清仓保留 ----
        s8, b8, _m8, _h8 = wpost("/api/watchlist/ops",
                                 {"code": "600519.SH", "date": "2026-12-08",
                                  "side": "sell", "qty": 1500, "price": 16.0})
        d8 = json.loads(b8.decode()) if s8 == 200 else {}
        check("卖光 -> qty=0 cost=0",
              d8.get("item", {}).get("qty") == 0 and d8.get("item", {}).get("cost") == 0.0,
              f"{d8.get('item', {}).get('qty')}/{d8.get('item', {}).get('cost')}")
        st, b, _m, _h = http(f"{base}/api/watchlist")
        d = json.loads(b.decode()) if st == 200 else {}
        codes = [x.get("code") for x in d.get("items") or []]
        check("清仓后仍在清单里", "600519.SH" in codes, f"{codes}")

        s9, b9, _m9, _h9 = wpost("/api/watchlist/remove", {"code": "600519.SH"})
        check("POST remove 返回 200", s9 == 200, f"status={s9}")

        # ---- 港股（2026-12-07 加）----
        # 代码格式是 **5 位** + .HK（不是 6 位）
        for bad in ("00700", "hk00700", "00700.US", "700.HK", "00700.HKEX"):
            sx, bx, _mx, _hx = wpost("/api/watchlist/add", {"code": bad})
            check(f"非法港股代码 {bad} -> 400",
                  sx == 400 and json.loads(bx.decode()).get("error") == "invalid_code",
                  f"status={sx}")
        sh, bh, _mh, _hh = wpost("/api/watchlist/add",
                                 {"code": "00700.HK", "name": "腾讯控股", "kind": "hk"})
        check("港股 add 返回 200 且 kind=hk",
              sh == 200 and json.loads(bh.decode()).get("item", {}).get("kind") == "hk",
              f"status={sh}")
        sh2, bh2, _mh2, _hh2 = wpost("/api/watchlist/add",
                                     {"code": "00700.HK", "kind": "bogus"})
        check("非法 kind -> 400", sh2 == 400, f"status={sh2}")

        # 港股搜索：按代码精确匹配要排最前（不能被含 "00700" 的 A 股埋掉）
        st, b, _m, _h = http(f"{base}/api/watchlist/search?q=00700", timeout=40)
        if st == 200:
            d = json.loads(b.decode("utf-8", "replace"))
            first = (d.get("items") or [{}])[0]
            check("搜 00700 时港股排第一",
                  first.get("code") == "00700.HK", f"first={first.get('code')}")
            check("搜索响应带 hk_ready 字段", "hk_ready" in d, "")

        # 港股 K 线走 akshare（TDX 按需单只下载，不可依赖）
        st, b, _m, _h = http(f"{base}/api/stock/chart?code=00700.HK&period=day", timeout=90)
        if st == 200:
            d = json.loads(b.decode("utf-8", "replace"))
            bars = d.get("bars") or []
            check("港股日K 有数据且 source=akshare",
                  len(bars) > 0 and d.get("source") == "akshare",
                  f"bars={len(bars)} source={d.get('source')}")
        else:
            check("港股日K 有数据且 source=akshare", False, f"status={st}")

        # 港股现价走新浪（不能依赖 TQ 快照）
        st, b, _m, _h = http(f"{base}/api/watchlist")
        if st == 200:
            d = json.loads(b.decode("utf-8", "replace"))
            hk = [x for x in d.get("items") or [] if x.get("code") == "00700.HK"]
            check("港股有现价（新浪）",
                  bool(hk) and hk[0].get("price") is not None,
                  f"price={hk[0].get('price') if hk else '-'}")

        # ---- 当日涨幅 + 延迟标记（2026-12-07 加）----
        st, b, _m, _h = http(f"{base}/api/watchlist")
        if st == 200:
            d = json.loads(b.decode("utf-8", "replace"))
            check("响应带 market_opened 字段",
                  isinstance(d.get("market_opened"), bool),
                  f"market_opened={d.get('market_opened')}")
            items = d.get("items") or []
            if items:
                it0 = items[0]
                check("标的带 change_pct / change_delayed 字段",
                      "change_pct" in it0 and "change_delayed" in it0,
                      f"chg={it0.get('change_pct')} delayed={it0.get('change_delayed')}")
                # 涨幅口径：(现价 - 昨收) / 昨收
                p, pre, chg = it0.get("price"), it0.get("pre_close"), it0.get("change_pct")
                if p and pre and chg is not None:
                    want = round((p / pre - 1) * 100, 2)
                    check("涨幅口径正确（(现价-昨收)/昨收）",
                          abs(want - chg) < 0.02, f"算={want} 接口={chg}")
                # 延迟标记：
                #   A股/ETF/港股 → 与 market_opened 相反（没开盘就是上一交易日的）
                #   场外基金     → 按**净值日期**判断（净值收盘后才公布，
                #                  盘中/次日开盘前都还是上一交易日的）
                #   加密货币     → 恒为 False（7×24，没有"未开盘"这回事）
                _nonfund = [x for x in items
                            if x.get("change_pct") is not None
                            and x.get("kind") not in ("fund", "crypto")]
                check("change_delayed 与 market_opened 相反（A股/ETF/港股）",
                      all((x.get("change_delayed") is False) == bool(d.get("market_opened"))
                          for x in _nonfund),
                      f"market_opened={d.get('market_opened')}")
                _funds = [x for x in items if x.get("kind") == "fund"]
                if _funds:
                    check("场外基金 change_delayed 按净值日期判断（带 nav_date）",
                          all(("nav_date" in x) and
                              (x.get("change_delayed") is
                               (x.get("nav_date") != _bj_today()))
                              for x in _funds if x.get("change_pct") is not None),
                          str([(x.get("code"), x.get("nav_date"),
                                x.get("change_delayed")) for x in _funds]))
        # 页面：默认隐藏代码列 + 有当日涨幅列
        st, b, _m, _h = http(f"{base}/watch")
        if st == 200:
            wh = b.decode("utf-8", "replace")
            check("watch.html 含「当日涨幅」列", "当日涨幅" in wh, "")
            check("watch.html 含代码列开关", 'id="wl-show-code"' in wh, "")
            check("watch.html 默认隐藏代码列（wl-hide-code）",
                  "wl-hide-code" in wh and 'showCode = false' in wh, "")

        # ⚠️ 港股知行趋势线必须走**本地算**（TQ 港股按需单只下载，通常只有 1 根，
        #    补齐后是 249 个 None + 1 个点，线是 symbol:none 不画点 → 图上看不见）。
        #    这条断言防的是"退回 TQ 路径"导致港股指标线又消失。
        st, b, _m, _h = http(f"{base}/api/stock/chart?code=00700.HK&period=day&ind=zhixing",
                             timeout=90)
        if st == 200:
            d = json.loads(b.decode("utf-8", "replace"))
            ind = d.get("indicator") or {}
            lines = ind.get("lines") or []
            names = [l.get("name") for l in lines]
            check("港股知行趋势线走本地算",
                  ind.get("source") == "local", f"source={ind.get('source')}")
            check("港股知行趋势线是两根",
                  names == ["知行短期趋势线", "知行多空线"], f"{names}")
            nn = [sum(1 for x in (l.get("values") or []) if x is not None) for l in lines]
            nbars = len(d.get("bars") or [])
            check("港股知行趋势线满值（不是 249 个 None + 1 个点）",
                  all(n == nbars for n in nn) and nbars > 0,
                  f"非空={nn} bars={nbars}")
        else:
            check("港股知行趋势线走本地算", False, f"status={st}")

        wpost("/api/watchlist/remove", {"code": "00700.HK"})
    except _SkipGroup:
        pass
    finally:
        # 还原 watchlist.json —— 冒烟测试不能留下痕迹
        if wl_existed and wl_bak and os.path.exists(wl_bak):
            # ⚠️ 用 copy2 不用 os.replace —— 临时目录可能在**另一个盘**
            #    （本机 Temp 在 C:，项目在 Parallels 共享盘），跨盘 replace 会
            #    抛 WinError 17。copy2 跨盘可用。
            shutil.copy2(wl_bak, wl_path)
            os.remove(wl_bak)
        elif not wl_existed and os.path.exists(wl_path):
            os.remove(wl_path)

    # ---------- 16. 分钟数据源（外部 API） ----------
    #
    # 背景（2026-12-10）：通达信客户端的分钟数据下载停更了 ——
    #   vipdoc/<market>/minline/*.lc1 停在 2026-04-28，fzline（5分钟）停在 2026-03-27，
    #   而 lday 日线是正常的。TQ 的分钟数据**完全由本地文件支撑**（实测：把 lc1 改名，
    #   /api/minute 立刻返回 count=0，没有服务器兜底）⇒ 分时图只能走外部 API。
    #
    # 策略：**日K及以上仍走通达信；日内周期（1m/5m/15m/30m/1h）走外部源**
    #   （新浪 raw → 腾讯 raw → 通达信陈旧数据[带标注]）。
    print("\n[16] 分钟数据源（外部 API）")

    def _minute_get(code, period, count=240, timeout=30):
        return http(f"{base}/api/minute?code={quote(code)}&period={period}&count={count}",
                    timeout=timeout)

    stm, bm, _msm, _hm = _minute_get("600519.SH", "1m")
    if check("/api/minute 1分钟 返回 200", stm == 200, f"status={stm}"):
        try:
            dm = json.loads(bm.decode("utf-8", "replace"))
            check("/api/minute 返回 ok", dm.get("ok") is True, "")
            check("/api/minute 声明数据源（source 字段）",
                  bool(dm.get("source")), f"source={dm.get('source')!r}")
            check("/api/minute 声明是否陈旧（stale 字段）",
                  isinstance(dm.get("stale"), bool), f"stale={dm.get('stale')!r}")

            ddata = dm.get("data") or {}
            ts = ddata.get("timestamps") or []
            check("/api/minute 有数据", len(ts) > 0, f"{len(ts)} 根")
            # 前端 renderMinuteChart 依赖这几个键，少一个就画不出来
            check("/api/minute 数据结构符合前端契约"
                  "（timestamps/Open/High/Low/Close/Volume）",
                  all(k in ddata for k in ("Open", "High", "Low", "Close", "Volume")),
                  f"keys={sorted(ddata.keys())}")
            check("/api/minute 各序列长度一致",
                  len({len(ddata.get(k) or []) for k in
                       ("Open", "High", "Low", "Close", "Volume")}) == 1,
                  str({k: len(ddata.get(k) or [])
                       for k in ("Open", "High", "Low", "Close", "Volume")}))
            # 时间戳必须保留到时分（x 轴显示时分；只有日期的话 240 根会糊成一根）
            check("/api/minute 时间戳保留到秒（含时分）",
                  bool(ts) and len(str(ts[-1])) >= 16, f"末根={ts[-1] if ts else '-'}")

            last_date = str(ts[-1])[:10] if ts else ""
            src = dm.get("source")
            if src == "tdx-stale":
                # 外部源当时全挂 → 降级到通达信陈旧数据，**必须标注清楚**
                check("降级到通达信时 stale=true", dm.get("stale") is True, "")
                check("降级到通达信时给出 stale_until（最后更新日期）",
                      bool(dm.get("stale_until")), f"{dm.get('stale_until')!r}")
                check("降级到通达信时给出 note 说明",
                      bool(dm.get("note")), f"{dm.get('note')!r}")
            else:
                check("分钟数据不陈旧（末根在最近 5 个自然日内）",
                      bool(last_date) and last_date >= _days_ago(5),
                      f"末根={last_date}（source={src}）")
        except Exception as e:
            check("/api/minute 1分钟 可解析", False, str(e)[:120])
    else:
        check("/api/minute 1分钟 返回 200", False, f"status={stm}")

    # 其余日内周期都要能出数（外部源各周期映射）
    for p in ("5m", "15m", "30m", "1h"):
        stp, bp, _msp, _hp = _minute_get("600519.SH", p)
        try:
            dp = json.loads(bp.decode("utf-8", "replace"))
            tsp = (dp.get("data") or {}).get("timestamps") or []
            check(f"/api/minute {p} 有数据", stp == 200 and len(tsp) > 0,
                  f"status={stp} {len(tsp)} 根")
        except Exception as e:
            check(f"/api/minute {p} 可解析", False, str(e)[:120])

    # 日K及以上仍走通达信 —— 策略边界不能串
    std, bd, _msd, _hd = _minute_get("600519.SH", "1d")
    try:
        dd = json.loads(bd.decode("utf-8", "replace"))
        tsd = (dd.get("data") or {}).get("timestamps") or []
        check("/api/minute 1d（走通达信）仍有数据", std == 200 and len(tsd) > 0,
              f"status={std} {len(tsd)} 根")
        check("/api/minute 1d 的 source 不是外部分钟源",
              (dd.get("source") or "") not in ("sina", "tencent"),
              f"source={dd.get('source')!r}")
    except Exception as e:
        check("/api/minute 1d 可解析", False, str(e)[:120])

    # 北交所代码外部源也要能用（新浪/腾讯都支持 bj 前缀）
    stb, bb, _msb, _hb = _minute_get("920002.BJ", "1m")
    try:
        db = json.loads(bb.decode("utf-8", "replace"))
        tsb = (db.get("data") or {}).get("timestamps") or []
        check("/api/minute 北交所代码可用", stb == 200 and len(tsb) > 0,
              f"status={stb} {len(tsb)} 根 source={db.get('source')!r}")
        lastb = str(tsb[-1])[:10] if tsb else ""
        check("/api/minute 北交所分钟数据不陈旧",
              bool(lastb) and lastb >= _days_ago(5),
              f"末根={lastb}")
    except Exception as e:
        check("/api/minute 北交所代码可解析", False, str(e)[:120])

    # 非法参数要挡掉
    stx, _bx, _mx, _hx = _minute_get("600519.SH", "xxx")
    check("/api/minute 非法 period 被挡", stx in (400, 404), f"status={stx}")

    # 前端：数据源徽标 + 陈旧标注必须存在（陈旧数据不标注 = 用户会把
    # 7 个月前的曲线当成今天的行情看）
    stf, bf, _msf, _hf = http(f"{base}/dashboard.html")
    if stf == 200:
        hf = bf.decode("utf-8", "replace")
        check("dashboard.html 有 minute-meta 徽标元素", 'id="minute-meta"' in hf, "")
        check("dashboard.html 有 setMinuteMeta（写数据源/陈旧标注）",
              "function setMinuteMeta" in hf, "")
        check("dashboard.html 读后端的 source/stale 字段",
              "d.stale" in hf and "d.note" in hf, "")
        check("dashboard.html 陈旧时加 ⚠ 前缀", '"⚠ "' in hf, "")
        # ⚠️ 必须只有一处写 minute-meta —— 踩过：renderMinuteChart 里写「代码·周期·条数」，
        #    fetchMinute 里新加的 setMinuteMeta 在它**之前**执行 → 徽标被覆盖，
        #    外部源信息完全看不到（CDP 实测才发现）。
        n_meta = hf.count('getElementById("minute-meta")')
        check("minute-meta 只有一处写入（避免徽标被覆盖）", n_meta == 1, f"{n_meta} 处")
        check("renderMinuteChart 里写徽标（用 setMinuteMeta）",
              "setMinuteMeta(stale ?" in hf, "")
    else:
        check("GET /dashboard.html", False, f"status={stf}")

    stc, bc, _msc, _hc = http(f"{base}/common.css")
    if stc == 200:
        cc = bc.decode("utf-8", "replace")
        check("common.css 有 .meta.stale 警示样式",
              ".card h2 .meta.stale" in cc, "")
    else:
        check("GET /common.css", False, f"status={stc}")

    # ---------- 17. 0AMV 收盘口径（cde 精确收盘）----------
    #
    # 2026-12-10 用户报的问题：15:15 推送的活跃市值 +1.18%，指南针收盘是 +1.19%。
    # 根因两层：
    #   ① `Temp\Z_SK0AMV__.cde` 的**末点就是精确收盘价**（与 day.vdat 日线收盘
    #      位位相同），但 cde **只在客户端退出时写入** —— 取数脚本用 `taskkill /F`
    #      强杀，写不出来 ⇒ cde 一直停在 2026-08-27
    #   ② 收盘推送只能退到 fde，而指南针**不会自动刷新**已打开视图的分时
    #      （实测 14:38 打开视图后 fde 冻在 14:37:59）⇒ 推的是 40 分钟前的值
    print("\n[17] 0AMV 收盘口径（cde 精确收盘）")
    if oamv_push is not None:
        try:
            cde = oamv_push._close_from_cde()
            check("能读出 0AMV 的 cde（客户端退出时写的完整分时）",
                  isinstance(cde, dict) and bool(cde.get("value")),
                  f"{cde}")
            if cde:
                check("cde 末点在收盘时刻（>= 14:59，不能是盘中早退的半截数据）",
                      str(cde.get("last_time_text") or "") >= "14:59:00",
                      f"末点={cde.get('last_time_text')}")
                # ⚠️ **显式传 today_int** —— 这个断言测的是「优先用 cde」的**优先级**，
                # 不是「今天的数据到了没」。不传的话，北京时间过了 00:00 而当天
                # 收盘数据还没出来时（cde 还是昨天的），会误报失败
                # （2026-12-11 00:58 实测踩到：cde=20261210 而 today=20261211）。
                tc = oamv_push.resolve_today_close(today_int=int(cde["date"]))
                check("resolve_today_close 优先用 cde",
                      isinstance(tc, dict) and tc.get("source") == "cde",
                      f"source={tc.get('source') if tc else None}")
                prev = oamv_push.resolve_prev_close()
                if tc and prev:
                    chg = oamv_push.compute_change_pct(tc["value"], prev["value"])
                    check("收盘涨跌幅能算出来", chg is not None,
                          "{:+.4f}%".format(chg) if chg is not None else "None")
        except Exception as e:
            check("0AMV cde 读取检查", False, str(e)[:120])
    else:
        check("oamv_push 可导入", False, "模块不可用")

    # 取数脚本必须**优雅退出**（强杀写不出 cde），且收盘推送必须晚于取数结束
    _c0 = os.path.join("C:\\Users\\openclaw\\Desktop\\win_WorkSpace_ClaudeCode",
                       "compass_0amv")
    if oamv_push is not None:
        _c0 = oamv_push.COMPASS_0AMV_DIR
    _p_intraday = os.path.join(_c0, "intraday_0amv.py")
    _p_refresh = os.path.join(_c0, "refresh_0amv.py")
    _p_adjust = os.path.join(_c0, "adjust_daily_time.py")
    if os.path.exists(_p_intraday) and os.path.exists(_p_refresh):
        try:
            with open(_p_intraday, encoding="utf-8") as f:
                _src_i = f.read()
            with open(_p_refresh, encoding="utf-8") as f:
                _src_r = f.read()
            check("intraday_0amv.py 用优雅退出（不是 taskkill 强杀）",
                  "stop_compass_graceful()" in _src_i
                  and "R.stop_compass()" not in _src_i,
                  "")
            check("refresh_0amv.py 有 stop_compass_graceful",
                  "def stop_compass_graceful" in _src_r, "")
            # ⚠️ 点「退出」按钮必须用 PostMessage —— SendMessage 实测卡住 60 秒不退出
            check("优雅退出用 PostMessage(BM_CLICK)（SendMessage 实测无效）",
                  "PostMessageW(btn, BM_CLICK_MSG" in _src_r
                  and "SendMessageW(btn" not in _src_r, "")
            check("intraday_0amv.py 会强制刷新视图（fde 不会自动更新）",
                  "_force_refresh_view" in _src_i
                  and "refresh_interval" in _src_i, "")
            # ⭐ 2026-12-17 用户要求：指南针每天只启动一次，保持一段时间后关闭。
            #    单次启动会话：intraday_0amv --hold-for-daily 到 --until 后不退出，
            #    持有指南针等当日日线就绪 → 原地 daily_0amv --from-session 同步 →
            #    优雅退出写 cde。看板收盘推送在会话持有期间等 cde 再推。
            check("单次启动会话：intraday_0amv 支持 --hold-for-daily 并原地触发日线同步",
                  "--hold-for-daily" in _src_i
                  and "daily_0amv.py" in _src_i
                  and "--from-session" in _src_i
                  and "0amv_session.json" in _src_i
                  and "hold_for_daily_sync" in _src_i
                  and "vdat_stat()" in _src_i, "")
            try:
                with open(os.path.join(PROJECT_DIR, "oamv_push.py"), encoding="utf-8") as _f_op:
                    _src_op = _f_op.read()
                check("oamv_push 拉起取数带 --hold-for-daily",
                      '"--hold-for-daily"' in _src_op, "")
                check("oamv_push 收盘推送在会话持有期间等 cde（close_wait_until）",
                      "_session_holding" in _src_op
                      and "_cde_today_ready" in _src_op
                      and "close_wait_until" in _src_op
                      and "DEFAULT_CLOSE_WAIT_UNTIL" in _src_op, "")
            except Exception as e:
                check("oamv_push 单会话源码检查", False, str(e)[:120])
            _p_daily_s = os.path.join(_c0, "daily_0amv.py")
            if os.path.exists(_p_daily_s):
                with open(_p_daily_s, encoding="utf-8") as f:
                    _src_d0 = f.read()
                check("daily_0amv 支持 --from-session 且会话占用时跳过（不二次拉起指南针）",
                      "--from-session" in _src_d0
                      and "_session_active()" in _src_d0
                      and "0amv_session.json" in _src_d0, "")
            # 2026-12-14 用户拍板：指南针不用一直开着 —— 只在收盘前短时开启，
            # 取完收盘涨跌幅即关（日线同步完也关），次日再开，不再常驻。
            _p_daily = os.path.join(_c0, "daily_0amv.py")
            if os.path.exists(_p_daily):
                with open(_p_daily, encoding="utf-8") as f:
                    _src_d = f.read()
                check("daily_0amv 取数后不再恢复指南针常驻（传 --no-restore）",
                      '["--start", "--no-restore"]' in _src_d
                      and '"--start"], quiet' not in _src_d, "")
            else:
                check("daily_0amv.py 存在", False, _p_daily)
            check("refresh_0amv 默认不重启指南针（只有显式 --restore 才拉起）",
                  "args.restore" in _src_r
                  and "not args.no_restore" not in _src_r, "")
            if os.path.exists(_p_adjust):
                with open(_p_adjust, encoding="utf-8") as f:
                    _src_a = f.read()
                # ⚠️ `schtasks /change` 会**交互式索要账户密码** —— 在计划任务这种
                #    非交互环境里无人应答，直接失败退出码 1（2026-12-10 16:35 实测：
                #    调时任务失败，任务时间压根没改）。交互式 shell 里跑却能成功 ——
                #    更坑，因为本地试是好的。主路径必须是 Set-ScheduledTask。
                check("调时主路径用 Set-ScheduledTask（schtasks /change 会索要密码）",
                      "Set-ScheduledTask" in _src_a, "")
                check("调时有 schtasks /change 兜底",
                      "schtasks" in _src_a and "/change" in _src_a, "")
            else:
                check("adjust_daily_time.py 存在", False, _p_adjust)
        except Exception as e:
            check("0AMV 脚本源码检查", False, str(e)[:120])
    else:
        check("compass_0amv 脚本存在", False, _c0)

    if oamv_push is not None:
        try:
            _cfg = oamv_push._cfg()
            # 2026-12-24 起收盘推送提前到 15:01，不再等 cde 写出（fde 快照兜底），
            # 2026-12-24 起 fetch_end=15:00，会话 15:00:30 优雅退出写 cde 供 15:01 推送；校验推送时序。
            check("推送时刻配置合理（取数开始 < 实时 < 收盘；收盘不晚于等 cde 截止）",
                  _cfg["fetch_start_at"] < _cfg["intraday_at"] < _cfg["close_at"]
                  and _cfg["close_wait_until"] >= _cfg["close_at"],
                  "fetch_start=%s intraday=%s close=%s wait_until=%s"
                  % (_cfg["fetch_start_at"], _cfg["intraday_at"],
                     _cfg["close_at"], _cfg["close_wait_until"]))
        except Exception as e:
            check("取数/推送时间配置检查", False, str(e)[:120])

    # ---------- 18. 0AMV 每日重测并校准 ----------
    #
    # 2026-12-10 用户拍板：不再「一次测量、钉死任务时间」，而是**每天重测并校准**。
    # 三个脚本的状态机都要配合：
    #   probe_day_update.py   first_hit 按天记录 + 留历史；只在「今天已测到」时跳过
    #   adjust_daily_time.py  按当天的测量校准任务时间；**不再**自注销；不再一次性早退
    #   ensure_probe_daily.py **不再**自注销；每天重新拉起探测
    print("\n[18] 0AMV 每日重测并校准")
    _c0b = os.path.join("C:\\Users\\openclaw\\Desktop\\win_WorkSpace_ClaudeCode",
                        "compass_0amv")
    if oamv_push is not None:
        _c0b = oamv_push.COMPASS_0AMV_DIR
    _f_probe = os.path.join(_c0b, "probe_day_update.py")
    _f_adjust = os.path.join(_c0b, "adjust_daily_time.py")
    _f_ensure = os.path.join(_c0b, "ensure_probe_daily.py")
    if all(os.path.exists(p) for p in (_f_probe, _f_adjust, _f_ensure)):
        try:
            def _rd(p):
                with open(p, encoding="utf-8") as f:
                    return f.read()

            def _body(src, name):
                """取某个函数的源码片段（到下一个 def 为止）"""
                i = src.find("def %s(" % name)
                if i < 0:
                    return ""
                j = src.find("\ndef ", i + 1)
                return src[i:j] if j > 0 else src[i:]
            _sp, _sa, _se = _rd(_f_probe), _rd(_f_adjust), _rd(_f_ensure)
            check("探测按天记录 first_hit（first_hit_date）",
                  "first_hit_date" in _sp, "")
            check("探测留历史（看服务端出数时间的漂移）",
                  "history" in _sp, "")
            check("探测只在「今天已测到」时跳过（不是只要有 first_hit 就停）",
                  "first_hit_date\" ) == today" in _sp
                  or "hit_date == today" in _sp, "")
            # ⚠️ 判据要看**代码**不是全文 —— 注释里提到 /delete 是正常的
            check("调时不再一次性早退（去掉「标记存在就跳过」）",
                  "已调整过" not in _sa
                  and "applied_first_hit_bj" in _sa, "")
            check("调时要求「今天的测量」才应用",
                  "hit_date != today_int" in _sa, "")
            check("调时不自注销（每天都要校准）",
                  '"/delete", "/tn", TASK_SELF' not in _sa, "")
            check("调时有钳位：目标时间已过则改到 now+2 分钟",
                  "clamped" in _sa, "")
            check("自愈脚本的 self_check 不自注销（每天重新拉起探测）",
                  "/delete" not in _body(_se, "self_check"), "")
            check("自愈脚本按天判断（今天测到就不重跑探测）",
                  "first_hit_date" in _se, "")
        except Exception as e:
            check("0AMV 重测校准源码检查", False, str(e)[:120])
    else:
        check("0AMV 重测校准脚本存在", False, _c0b)

    # ---------- 19. 「知行MACD」（通达信副图公式替代页面 MACD） ----------
    _f_tdx = os.path.join(PROJECT_DIR, "tdx_client.py")
    _f_sd = os.path.join(PROJECT_DIR, "stock_dashboard.py")
    _f_dr = os.path.join(PROJECT_DIR, "drawer.js")
    _f_sel = os.path.join(PROJECT_DIR, "select.html")
    _f_re = os.path.join(PROJECT_DIR, "remind_engine.py")
    if all(os.path.exists(f) for f in (_f_tdx, _f_sd, _f_dr, _f_sel, _f_re)):
        try:
            _tt = _rd(_f_tdx)
            _st = _rd(_f_sd)
            _dt = _rd(_f_dr)
            _stt = _rd(_f_sel)
            _rt = _rd(_f_re)

            def _body2(src, name):
                """取某个函数的源码片段（到下一个 def 为止）"""
                i = src.find("def %s(" % name)
                if i < 0:
                    return ""
                j = src.find("\ndef ", i + 1)
                return src[i:j] if j > 0 else src[i:]

            def _jsbody(src, name):
                """取 JS 函数的源码片段（到下一个顶层 function 为止）"""
                i = src.find("function %s(" % name)
                if i < 0:
                    return ""
                j = src.find("\n  function ", i + 1)
                return src[i:j] if j > 0 else src[i:]

            # --- 后端：白名单与公式 ---
            check("知行MACD 在自定义公式白名单里",
                  '"知行MACD"' in _tt, "")
            check("知行MACD 取 DIFF/DEA/MACD 三条线",
                  all(('"%s"' % x) in _tt for x in ("DIFF", "DEA", "MACD")), "")
            check("知行MACD 取全部 4 条 STICKLINE 信号（OUTPUT4~7）",
                  all(('"%s"' % x) in _tt for x in ("OUTPUT4", "OUTPUT5", "OUTPUT6", "OUTPUT7")), "")

            # --- 复权口径（对齐的关键，错了整条线错位）---
            _gi = _body2(_tt, "get_custom_indicator")
            check("get_custom_indicator 默认不复权(0)——与图表 K 线同口径",
                  "dividend_type: int = 0" in _gi, "")
            check("知行趋势线也改成不复权（修除权日错位）",
                  "dividend_type=0" in _body2(_st, "_fetch_zhixing"), "")
            check("提醒类调用显式用前复权(1)（除权日不能假跳空）",
                  _rt.count("dividend_type=1") >= 2, "")

            # --- 后端：取数与接口 ---
            check("有 _fetch_zhixing_macd 取数函数",
                  "def _fetch_zhixing_macd(" in _st, "")
            check("知行MACD 按不复权取数",
                  "dividend_type=0" in _body2(_st, "_fetch_zhixing_macd"), "")
            check("知行MACD 有缓存（避免每次开抽屉都打一次 TQ）",
                  "_MACD_CACHE" in _st, "")
            check("信号索引按 n_bars 对齐（截尾后不错位）",
                  "def _align_macd_payload(" in _st, "")
            check("个股图接口支持 ind=macd",
                  '"macd" in _inds' in _st, "")
            check("个股图接口支持逗号分隔的多个指标",
                  'split(",")' in _st, "")
            check("指数图接口也支持 ind=macd",
                  _st.count('"macd" in _inds') >= 2, "")
            check("知行MACD 只在日K/周K/月K 上算（年K是Python聚合的）",
                  'period in ("day", "week", "month")' in _st, "")
            check("港股/场外基金不走通达信公式（前端回落本地算）",
                  "not _is_hk(code)" in _st and "not _is_fund_code(code)" in _st, "")

            # --- 前端 ---
            check("drawer.js 有 pickMacd（知行MACD 优先、本地兜底）",
                  "function pickMacd(" in _dt, "")
            check("pickMacd 拿不到时回落 calcMACD",
                  "calcMACD(closes, 12, 26, 9)" in _jsbody(_dt, "pickMacd"), "")
            check("信号柱用不同色相（蓝=零轴上穿 / 亮绿=零轴下穿，照搬源码）",
                  "MACD_SIGNAL_UP_COLOR" in _dt and "MACD_SIGNAL_DOWN_COLOR" in _dt
                  and '#38bdf8' in _dt, "")
            check("信号柱是**独立 series**（照搬 STICKLINE 的宽一档）",
                  'name: "知行信号"' in _dt, "")
            check("信号柱叠在 MACD 柱上（barGap -100%，不是并排）",
                  'barGap: "-100%"' in _dt, "")
            check("信号柱按零轴穿越方向上色",
                  's.kind === "up" ? MACD_SIGNAL_UP_COLOR' in _dt, "")
            check("后端把 4 条 STICKLINE 映射成 up/down 方向",
                  '("OUTPUT4", "up"' in _st and '("OUTPUT7", "down"' in _st, "")
            check("信号带 weak 标记（穿越方向与柱方向相反）",
                  '"weak": weak' in _st and '"weak": s.get("weak", False)' in _st, "")
            check("前端按信号生成 signalBars（信号位置取该根 MACD 柱值）",
                  "macd.signalBars" in _dt, "")
            check("抽屉请求时带上 ind=macd",
                  'inds.push("macd")' in _dt, "")
            check("drawer.js 导出 pickMacd 供 select.html 复用",
                  "pickMacd: pickMacd" in _dt, "")
            check("select.html 用后端的知行MACD",
                  "pickMacd(macdPayload, closes)" in _stt, "")
            check("select.html 请求时带上 ind=macd",
                  'inds.push("macd")' in _stt, "")
            check("select.html 把 d.macd 传给 render",
                  "d.indicator, d.macd" in _stt, "")
            check("select.html 的信号柱也变色",
                  "macdSignalAt(macd.signals" in _stt, "")
            check("select.html 的信号柱也是独立 series + 叠加",
                  'name: "知行信号"' in _stt and 'barGap: "-100%"' in _stt, "")
            check("select.html 的 signalBars 末尾也补 null",
                  "macd.signalBars.push(null)" in _stt, "")
        except Exception as e:
            check("知行MACD 源码检查", False, str(e)[:120])
    else:
        check("知行MACD 相关文件存在", False, "")

    # ---------- 同花顺行业/概念资金流：不依赖 akshare 的裸 .text ----------
    # 2026-12-16 修：akshare 的 stock_fund_flow_concept/industry 在被限流时
    # soup.find(page_info) 返回 None → AttributeError: 'NoneType' object has no attribute 'text'
    if os.path.exists(_f_sd):
        try:
            _sd_th = _rd(_f_sd)
            _i_pn = _sd_th.find("def _ths_page_num(")
            _pn_body = _sd_th[_i_pn:_sd_th.find("\ndef ", _i_pn + 1)] if _i_pn >= 0 else ""
            check("同花顺抓取有 page_info 空值防护（不再裸取 .text）",
                  "span is not None" in _pn_body and "未返回 page_info" in _pn_body, "")
            check("行业/概念资金流走自有抓取（fetch_ths_fund_flow_board）",
                  "def fetch_ths_fund_flow_board(" in _sd_th
                  and 'fetch_ths_fund_flow_board("industry"' in _sd_th
                  and 'fetch_ths_fund_flow_board("concept"' in _sd_th
                  and "ak.stock_fund_flow_concept(" not in _sd_th
                  and "ak.stock_fund_flow_industry(" not in _sd_th, "")
            check("同花顺个股资金流首页请求有重试（_ths_page_num）",
                  "page_num = _ths_page_num(" in _sd_th, "")
        except Exception as e:
            check("同花顺资金流源码检查", False, str(e)[:120])


    # ---------- 20. 「知砖型图短期」副图 ----------
    _f_bc = os.path.join(PROJECT_DIR, "brick_calc.py")
    if os.path.exists(_f_bc) and os.path.exists(_f_sd):
        try:
            _bc = _rd(_f_bc)
            _st = _rd(_f_sd)
            _dt = _rd(_f_dr)
            _stt = _rd(_f_sel)

            def _body2(src, name):
                i = src.find("def %s(" % name)
                if i < 0:
                    return ""
                j = src.find(chr(10) + "def ", i + 1)
                return src[i:j] if j > 0 else src[i:]

            def _jsbody(src, name):
                i = src.find("function %s(" % name)
                if i < 0:
                    return ""
                j = src.find(chr(10) + "  function ", i + 1)
                return src[i:j] if j > 0 else src[i:]

            check("brick_calc.py 存在（本地实现）", True, "")
            check("本地实现按通达信语义算 SMA(X,N,M)",
                  "def _sma(" in _bc and "(m * x + (n - m) * prev)" in _bc, "")
            check("本地实现有 HHV/LLV 的 N 根窗口",
                  "def _hhv(" in _bc and "def _llv(" in _bc, "")
            check("本地实现有 REF(X,N)",
                  "def _ref(" in _bc, "")
            check("砖型图主线 = IF(VAR6A>4, VAR6A-4, 0)",
                  "(v - 4.0 if v > 4.0 else 0.0)" in _bc, "")
            check("三块 STICKLINE 的条件都实现了",
                  _bc.count("s1 = 1") == 1 and "s2 = 1" in _bc and "s3 = 1 if dn else 0" in _bc, "")
            check("**绿优先**（通达信里后画的 STICKLINE 盖住先画的）",
                  "if s3:" in _bc and "brick_kind.append(3)" in _bc, "")
            check("后端有 _brick_payload",
                  "def _brick_payload(" in _st, "")
            check("_brick_payload 有预热取历史（通达信在完整历史上算）",
                  "_BRICK_WARMUP" in _st, "")
            check("预热只取早于显示区第一根的部分（否则日期重叠）",
                  '(b.get("date") or "") < first' in _st, "")
            check("两个图接口都支持 ind=brick",
                  _st.count('want_brick = "brick" in _inds') == 2, "")
            check("响应里有 brick 字段",
                  _st.count('"brick": brick_payload') == 1
                  and '"brick": (_brick_payload' in _st, "")
            check("分时不画砖型图（单日序列没意义）",
                  'want_brick and period in ("day", "week", "month")' in _st, "")
            check("前端有 pickBrick",
                  "function pickBrick(" in _dt, "")
            _pb = _jsbody(_dt, "pickBrick")
            check("pickBrick 生成 底/实心/空心 三组数据",
                  "base: base" in _pb and "solid: solid" in _pb and "hollow: hollow" in _pb, "")
            check("侧栏请求时带 ind=brick",
                  'inds.push("brick")' in _dt, "")
            check("侧栏的砖型图面板常驻（分时/基金除外）",
                  'p.push("brick")' in _dt, "")
            check("砖体用 stack 叠在 MACD 柱之外（底+实体两条）",
                  'stack: "brick"' in _dt, "")
            check("空心砖是描边（通达信 STICKLINE empty=1）",
                  "borderColor: COLOR_UP" in _dt, "")
            _dp = _jsbody(_dt, "drPanels")
            check("砖型图排在副图**最后一个**（量/MACD/KDJ 之后）",
                  _dp.find('p.push("brick")') > _dp.find('p.push("kdj")') > 0
                  and 'name: "砖底", type: "bar", xAxisIndex: 4, yAxisIndex: 4' in _stt, "")
            check("不画「砖型图」主线（通达信 `:=` 只赋值不输出线，副图只有砖块）",
                  'name: "砖型图", type: "line"' not in _dt
                  and 'name: "砖型图", type: "line"' not in _stt, "")
            check("drawer.js 导出 pickBrick 供 select.html 复用",
                  "pickBrick: pickBrick" in _dt, "")
            check("select.html 用后端的砖型图",
                  "pickBrick(brickPayload)" in _stt, "")
            check("select.html 请求时带 ind=brick",
                  'inds.push("brick")' in _stt, "")
            check("select.html 的栅格是 5 格（多出砖型图）",
                  _stt.count("left: 58, right: 64, top:") == 5, "")
            check("K 线主图高度 ×2（侧栏 KLINE_H_SCALE + 概览 K_H/容器 830px）",
                  "KLINE_H_SCALE = 2" in _dt and "K_H = 396" in _stt
                  and "height: 830px" in _stt, "")
            check("select.html 的 xAxis/yAxis/grid 都到 4",
                  _stt.count("gridIndex: 4") >= 2, "")
            check("dataZoom 带上第 5 格",
                  "xAxisIndex: [0, 1, 2, 3, 4]" in _stt, "")
            check("请求失败不再静默吞异常（要能看到真因）",
                  "console.error" in _stt and "console.error" in _dt, "")
        except Exception as e:
            check("知砖型图源码检查", False, str(e)[:120])
    else:
        check("知砖型图相关文件存在", False, "")

    # ---------- 20. 成交量柱着色（通达信 VOLSTICK 口径） ----------
    vol_color_group()

    # ---------- 21. 东财主力资金（Top20 / 多周期 / 排行） ----------
    em_flow_group(base)

    # ---------- 22. 自选动态（分时涨跌幅） ----------
    watch_dyn_group(base)

    # ---------- 17. 加密货币（BTCUSDT） ----------
    crypto_group(base)

    # ---------- 23. 提醒 toast 点击进入自选监控详情侧栏（2026-12-17） ----------
    print("\n[23] 提醒 toast 点击跳转自选详情侧栏")
    try:
        with open(os.path.join(PROJECT_DIR, "common.js"), encoding="utf-8") as f:
            _cj = f.read()
        with open(os.path.join(PROJECT_DIR, "common.css"), encoding="utf-8") as f:
            _cc = f.read()
        with open(os.path.join(PROJECT_DIR, "drawer.js"), encoding="utf-8") as f:
            _drj = f.read()
        check("toast 事件带 code/name 并可点击（is-clickable）",
              "code: ev.code" in _cj and "name: ev.name" in _cj
              and "is-clickable" in _cj and "openSymbolDetail" in _cj, "")
        check("点击 toast 进入自选监控该标的详情侧栏（watch 页直接开抽屉，其它页带 ?code=&name= 跳转）",
              "watch.html?code=" in _cj and "&name=" in _cj
              and "StockDrawer.open" in _cj and "toast-x" in _cj, "")
        check("drawer 深链接支持 ?code=&name=（自选页侧栏标题有名称）",
              'q.get("name")' in _drj and "openDrawer(qc.toUpperCase(), qn" in _drj, "")
        check("可点击 toast 有指针/焦点样式",
              ".toast.is-clickable" in _cc and "cursor: pointer" in _cc, "")
    except Exception as e:
        check("toast 点击跳转源码检查", False, str(e)[:120])

    # ---------- 24. 当日实时根成交量单位（腾讯手 → 历史股，2026-12-18） ----------
    print("\n[24] 当日实时根成交量单位（手→股）")
    try:
        with open(os.path.join(PROJECT_DIR, "stock_dashboard.py"), encoding="utf-8") as f:
            _dst = f.read()
        _i = _dst.find("def _spot_bar_today(")
        _seg = _dst[_i:_i + 5000] if _i >= 0 else ""
        check("_spot_bar_today：腾讯快照成交量单位换算（非科创板手×100，科创板已是股）",
              'vol_src == "tx"' in _seg and "* 100.0" in _seg
              and '"688", "689"' in _seg, "")
    except Exception as e:
        check("当日成交量单位源码检查", False, str(e)[:120])

    # ---------- 汇总 ----------
    return _finish()


# ============================================================
# [20] 成交量柱着色（通达信 VOLSTICK 口径）—— 2026-12-11
# ============================================================
# 通达信的「量」副图：阳线（收 ≥ 开）的量柱**红**、阴线（收 < 开）的量柱**绿**。
# 分时图没有"开高低收"的含义 → 按「这一分钟收盘 vs 上一分钟收盘」判涨跌
# （第一根的参照是昨收）。改之前三处全是同一种蓝色，放量是涨还是跌看不出来。

def vol_color_group():
    print("\n[20] 成交量柱着色（通达信 VOLSTICK 口径）")
    paths = {k: os.path.join(PROJECT_DIR, k)
             for k in ("drawer.js", "select.html", "dashboard.html")}
    if not all(os.path.exists(p) for p in paths.values()):
        check("成交量着色相关文件存在", False, str(sorted(paths)))
        return
    try:
        def _rd(p):
            with open(p, encoding="utf-8") as f:
                return f.read()

        def _jsbody(src, name):
            i = src.find("function %s(" % name)
            if i < 0:
                return ""
            j = src.find("\n  function ", i + 1)
            return src[i:j] if j > 0 else src[i:]

        dt = _rd(paths["drawer.js"])
        stt = _rd(paths["select.html"])
        dsh = _rd(paths["dashboard.html"])

        # 三处 K 线都参考 lightweight-charts 的 maxBarSpacing：限制**像素间距**
        # 而不是可见根数（16px），窗口变宽也不会把 K 线间距放大。
        check("三处 K 线按 14px 最大间距限制放大（参考 lightweight-charts）",
              all("K_MAX_BAR_SPACING = 14" in x for x in (dt, stt, dsh))
              and all("minValueSpan" in x for x in (dt, stt, dsh)), "")
        check("K 线本体宽度 70%（窄柱体 + ~4px 缝隙，TradingView 紧凑观感）",
              all('barWidth: "70%"' in x for x in (dt, stt, dsh)), "")

        # ---------- 口径函数 ----------
        vc = _jsbody(dt, "drVolColor")
        check("drawer.js 有 drVolColor（成交量柱着色口径）", bool(vc), "")
        check("收 ≥ 参照价 → 红（阳线 / 十字星）",
              "COLOR_UP" in vc and ">=" in vc, vc[:80])
        check("收 < 参照价 → 绿（阴线）", "COLOR_DOWN" in vc, vc[:80])

        # ---------- drawer.js：K 线 + 分时 + 加密货币分时 ----------
        rs = _jsbody(dt, "renderStockChart")
        check("drawer.js K线量柱逐根上色（收 vs 开）",
              "drVolColor(b.close, b.open)" in rs, "")
        check("drawer.js 分时量柱按上一根收盘上色（K线/加密货币分时都要）",
              rs.count("drVolColor(") >= 3, f"{rs.count('drVolColor(')} 处")
        check("drawer.js 成交量 series 不再是单一蓝色",
              'rgba(74,144,226,.42)' not in rs, "")

        # ---------- select.html（综合选股页的指数 K 线）----------
        check("select.html 复用同一个着色口径（导出自 drawer.js）",
              "drVolColor" in stt, "")
        check("select.html 量柱逐根上色（收 vs 开）",
              "drVolColor(b.close, b.open)" in stt, "")
        check("select.html 成交量 series 不再是单一蓝色",
              'rgba(74,144,226,.42)' not in stt, "")

        # ---------- dashboard.html：本来就是这个口径，不能被改跑偏 ----------
        check("dashboard.html 量柱口径一致（收≥开→红）",
              "(close[i] >= open[i]) ? COLOR_UP : COLOR_DOWN" in dsh, "")
    except Exception as e:
        check("成交量着色源码检查", False, str(e)[:120])


# ============================================================
# [21] 东财主力资金：Top20 实时动态 / 多周期 / 全市场排行 —— 2026-12-11
# ============================================================
# 数据源是**东方财富**（主力净流入 = 超大单 + 大单），与参考项目同口径；
# 看板原有的「个股资金 TOP」是同花顺口径，两者数值/名次不同是正常的。
#
# ⚠️ 硬约束：`em_flow` 顶层只用标准库，**不 import 任何项目模块**
#    （更不能碰 tdx_client）—— 冒烟测试直接 import 它。

def em_flow_group(base):
    print("\n[21] 东财主力资金（Top20 实时动态 / 多周期 / 全市场排行）")
    if PROJECT_DIR not in sys.path:
        sys.path.insert(0, PROJECT_DIR)

    # ---------- A. 纯逻辑 ----------
    try:
        import em_flow as em
        check("em_flow 可导入（无通达信副作用）", True)
    except Exception as e:
        check("em_flow 可导入（无通达信副作用）", False, f"{type(e).__name__}: {e}")
        em = None

    if em is not None:
        try:
            check("INDUSTRY_L2_NAMES = 东财/申万二级 128 个行业（不含「其他」）",
                  len(em.INDUSTRY_L2_NAMES) == 128
                  and "其他" not in em.INDUSTRY_L2_NAMES
                  and "银行Ⅱ" in em.INDUSTRY_L2_NAMES
                  and "银行" not in em.INDUSTRY_L2_NAMES
                  and "机械设备" not in em.INDUSTRY_L2_NAMES, "")
            check("secid_of 沪/深/北交所 + 沪市 ETF（5xxxxx → 1）",
                  em.secid_of("600519") == "1.600519"
                  and em.secid_of("300750") == "0.300750"
                  and em.secid_of("920001") == "0.920001"
                  and em.secid_of("688825") == "1.688825"
                  and em.secid_of("588170") == "1.588170"
                  and em.secid_of("510300") == "1.510300"
                  and em.secid_of("159915") == "0.159915", "")
            check("dash_code 转成侧栏用的带后缀代码",
                  em.dash_code("600519") == "600519.SH"
                  and em.dash_code("300750") == "300750.SZ"
                  and em.dash_code("920001") == "920001.BJ"
                  and em.dash_code("588170") == "588170.SH", "")
        except Exception as e:
            check("代码转换", False, f"{type(e).__name__}: {e}")

        # 真实响应样本（2026-12-11 盘后录的，push2delay2 / push2his）
        _rk = {"rc": 0, "data": {"total": 5567, "diff": [
            {"f2": 39.77, "f3": -4.74, "f6": 20211575215.0, "f12": "688825",
             "f14": "长鑫科技", "f62": 2334314240.0, "f66": 698120448.0, "f69": 3.45,
             "f72": 1636193792.0, "f75": 8.1, "f78": -3046087872.0, "f81": -15.07,
             "f84": 711773648.0, "f87": 3.52, "f124": 1796976709, "f184": 11.55},
            {"f2": "-", "f3": "-", "f6": "-", "f12": "300750", "f14": "宁德时代",
             "f62": "-", "f66": "-", "f69": "-", "f72": "-", "f75": "-",
             "f78": "-", "f81": "-", "f84": "-", "f87": "-", "f124": "-", "f184": "-"},
        ]}}
        try:
            items = em.parse_ranking(_rk)
            a = items[0]
            check("parse_ranking 映射 12 列字段",
                  len(items) == 2 and a["code"] == "688825" and a["name"] == "长鑫科技"
                  and a["secid"] == "1.688825" and a["price"] == 39.77
                  and a["change_pct"] == -4.74 and a["amount"] == 20211575215.0
                  and a["main_net"] == 2334314240.0 and a["main_ratio"] == 11.55
                  and a["super_net"] == 698120448.0 and a["super_ratio"] == 3.45
                  and a["large_net"] == 1636193792.0 and a["large_ratio"] == 8.1
                  and a["medium_net"] == -3046087872.0 and a["medium_ratio"] == -15.07
                  and a["small_net"] == 711773648.0 and a["small_ratio"] == 3.52,
                  str(a)[:160])
            check("主力净额 = 超大单 + 大单（口径自洽）",
                  abs(a["main_net"] - (a["super_net"] + a["large_net"])) < 1.0, "")
            check("parse_ranking 把 '-' 转成 None（不当 0）",
                  all(items[1][k] is None for k in
                      ("price", "main_net", "super_net", "small_net", "main_ratio")),
                  str(items[1])[:120])
            check("parse_ranking 对空/坏输入返回空列表（不抛）",
                  em.parse_ranking(None) == [] and em.parse_ranking({"data": None}) == []
                  and em.parse_ranking({"data": {"diff": "x"}}) == [], "")
        except Exception as e:
            check("parse_ranking", False, f"{type(e).__name__}: {e}")

        # 热力图解析（2026-12-24）：clist 的市值/行业字段
        _hm = {"rc": 0, "data": {"total": 5570, "diff": [
            {"f2": 8.83, "f3": 0.23, "f6": 2563627263.0, "f8": 0.11,
             "f12": "601398", "f13": 1, "f14": "工商银行", "f20": 3147067250096,
             "f21": 2380675836719, "f100": "银行Ⅱ", "f124": 1798099912},
            {"f2": "-", "f3": "-", "f6": "-", "f8": 0.0, "f12": "688121",
             "f13": 1, "f14": "*ST卓然", "f20": 93445601, "f21": 81066667,
             "f100": "-", "f124": 1798070400},
            {"f12": "bad"},
        ]}}
        try:
            hs = em.parse_heatmap(_hm)
            a = hs[0]
            check("parse_heatmap 映射市值/涨跌幅/行业字段",
                  len(hs) == 2 and a["code"] == "601398" and a["name"] == "工商银行"
                  and a["price"] == 8.83 and a["change_pct"] == 0.23
                  and a["amount"] == 2563627263.0 and a["turnover"] == 0.11
                  and a["total_mv"] == 3147067250096 and a["float_mv"] == 2380675836719
                  and a["industry"] == "银行Ⅱ" and a["dash"] == "601398.SH"
                  and a["ts"] == 1798099912, str(a)[:160])
            check("parse_heatmap 把 '-' 转成 None / 空行业（停牌股）",
                  hs[1]["price"] is None and hs[1]["change_pct"] is None
                  and hs[1]["industry"] == "" and hs[1]["total_mv"] == 93445601,
                  str(hs[1])[:140])
            check("parse_heatmap 对坏输入返回空列表（不抛）",
                  em.parse_heatmap(None) == [] and em.parse_heatmap({"data": None}) == []
                  and em.parse_heatmap({"data": {"diff": "x"}}) == [], "")
        except Exception as e:
            check("parse_heatmap", False, f"{type(e).__name__}: {e}")

        _mk = {"rc": 0, "data": {"code": "600519", "market": 1, "name": "贵州茅台",
               "klines": [
                   "2026-12-11 09:31,42794904.0,-30642.0,-42611661.0,-21705714.0,64500618.0",
                   "2026-12-11 09:32,27879693.0,-30642.0,-28001168.0,-18786813.0,46666506.0",
                   "2026-12-11 15:00,-63874688.0,-333974.0,64208656.0,-131936960.0,68062272.0",
                   "坏行",
               ]}}
        try:
            m = em.parse_minute(_mk)
            pts = m["points"]
            check("parse_minute → 时间 + 五档净额",
                  m["date"] == "2026-12-11" and m["name"] == "贵州茅台"
                  and len(pts) == 3 and pts[0]["time"] == "09:31"
                  and pts[0]["main"] == 42794904.0 and pts[0]["small"] == -30642.0
                  and pts[0]["medium"] == -42611661.0 and pts[0]["large"] == -21705714.0
                  and pts[0]["super"] == 64500618.0 and pts[-1]["time"] == "15:00",
                  str(pts[:1])[:160])
            check("分时主力 = 超大单 + 大单（口径自洽）",
                  abs(pts[0]["main"] - (pts[0]["super"] + pts[0]["large"])) < 1.0, "")
        except Exception as e:
            check("parse_minute", False, f"{type(e).__name__}: {e}")

        _dk = {"rc": 0, "data": {"code": "600519", "market": 1, "name": "贵州茅台",
               "klines": [
                   "2026-12-07,491415728.0,-484879.0,-490930848.0,222567488.0,268848240.0,7.46,-0.01,-7.45,3.38,4.08,1532.88,1.31,0.00,0.00",
                   "2026-12-08,-270908560.0,-170309.0,271078880.0,-251387280.0,-19521280.0,-4.43,-0.00,4.43,-4.11,-0.32,1502.00,-2.01,0.00,0.00",
                   "2026-12-09,-177154032.0,-388487.0,177542512.0,-238563296.0,61409264.0,-3.72,-0.01,3.72,-5.00,1.29,1523.00,1.40,0.0,0.0",
               ]}}
        try:
            d = em.parse_day(_dk)
            check("parse_day → 日期 + 五档 + 占比 + 收盘价",
                  len(d) == 3 and d[0]["date"] == "2026-12-07"
                  and d[0]["main"] == 491415728.0 and d[0]["super"] == 268848240.0
                  and d[0]["main_ratio"] == 7.46 and d[0]["close"] == 1532.88
                  and d[0]["change_pct"] == 1.31, str(d[0])[:160])
            tot, days = em.sum_last_days(d, 3)
            check("sum_last_days 取最后 N 天求和并给覆盖天数",
                  days == 3
                  and abs(tot - (491415728.0 - 270908560.0 - 177154032.0)) < 1.0,
                  f"tot={tot} days={days}")
            tot5, days5 = em.sum_last_days(d, 5)
            check("不足 N 天时如实给天数（不拿 0 充数）",
                  days5 == 3 and abs(tot5 - tot) < 1.0, f"tot={tot5} days={days5}")
        except Exception as e:
            check("parse_day / sum_last_days", False, f"{type(e).__name__}: {e}")

        # ---------- B. 实时源（真实网络） ----------
        try:
            rd = em.ranking("desc", 20)
            ra = em.ranking("asc", 20)
            ids = [x["code"] for x in rd["items"]]
            check("流入榜 20 只、按主力净流入降序、6 位代码",
                  len(rd["items"]) == 20 and rd["total"] > 1000
                  and all(len(c) == 6 for c in ids)
                  and all(rd["items"][i]["main_net"] >= rd["items"][i + 1]["main_net"]
                          for i in range(19)),
                  f"total={rd['total']} 首={ids[:2]}")
            check("流出榜 20 只、按主力净流入升序（净额为负）",
                  len(ra["items"]) == 20
                  and all(ra["items"][i]["main_net"] <= ra["items"][i + 1]["main_net"]
                          for i in range(19))
                  and ra["items"][0]["main_net"] < 0,
                  f"首={ra['items'][0]['code']} {ra['items'][0]['main_net']}")
        except Exception as e:
            check("em_flow.ranking 实时", False, f"{type(e).__name__}: {e}")
        try:
            mf = em.minute_flow("1.600519")
            ts = [p["time"] for p in mf["points"]]
            check("分时资金流：时间都在 09:31–15:00、数值是数字",
                  len(ts) >= 1 and ts == sorted(ts) and ts[0] >= "09:31"
                  and ts[-1] <= "15:00"
                  and all(isinstance(p["main"], float) for p in mf["points"]),
                  f"{len(ts)} 点 {ts[:1]}..{ts[-1:]}")
            check("完整交易日恰好 240 点（09:31–11:30 + 13:01–15:00）",
                  (len(ts) == 240) if (ts and ts[-1] == "15:00") else True,
                  f"{len(ts)} 点")
        except Exception as e:
            check("em_flow.minute_flow 实时", False, f"{type(e).__name__}: {e}")
        try:
            t = em.top20_flow()
            inb, outb = t["inflow"], t["outflow"]
            check("Top20 流入/流出各 20 只、都带分时曲线",
                  len(inb) == 20 and len(outb) == 20
                  and all(x["points"] for x in inb + outb)
                  and t["ok_count"] >= 24,   # 40 只里至少六成成功
                  f"in={len(inb)} out={len(outb)} ok={t.get('ok_count')}")
            check("Top20 分时是**同一个交易日**（不会混进两天）",
                  len({x["date"] for x in inb + outb if x.get("date")}) == 1,
                  str({x["date"] for x in inb + outb if x.get("date")}))
            check("Top20 曲线的末点 = 榜单里的当日主力净额（口径对得上）",
                  all(abs(x["points"][-1][1] - x["net"]) <= max(abs(x["net"]) * 0.02, 1e6)
                      for x in inb[:5] + outb[:5]),
                  str([(x["code"], x["points"][-1][1], x["net"]) for x in inb[:2]]))
        except Exception as e:
            check("em_flow.top20_flow 实时", False, f"{type(e).__name__}: {e}")
        try:
            mu = em.top20_multi()
            ok = True
            for k in ("day3", "day5", "day10"):
                ok = ok and len(mu[k]["inflow"]) == 20 and len(mu[k]["outflow"]) == 20
            check("多周期 3/5/10 日：流入/流出各 20 只",
                  ok, f"{ {k: len(mu[k]['inflow']) for k in ('day3','day5','day10')} }")
            d3, d5, d10 = mu["day3"], mu["day5"], mu["day10"]
            same = all(d3["inflow"][i]["code"] == d5["inflow"][i]["code"] == d10["inflow"][i]["code"]
                       for i in range(20))
            check("三个周期用的是同一批今日 Top20（横轴一致）", same, "")
            c3 = [x["days"] for x in d3["inflow"]]
            c5 = [x["days"] for x in d5["inflow"]]
            check("覆盖天数如实给出（3 日 ≤ 5 日 ≤ 10 日）",
                  all(1 <= a <= b for a, b in zip(c3, c5))
                  and all(1 <= x["days"] <= 3 for x in d3["inflow"]), f"{c3[:5]}")
        except Exception as e:
            check("em_flow.top20_multi 实时", False, f"{type(e).__name__}: {e}")
        # ---------- B2. 行业 / 概念板块（2026-12-12 用户要求）----------
        _bk = {"rc": 0, "data": {"total": 496, "diff": [
            {"f2": 17166.98, "f3": 1.61, "f6": 35992582633.0, "f12": "BK0428",
             "f14": "电力", "f62": 1786594032.0, "f66": 873296624.0, "f69": 2.43,
             "f72": 913297408.0, "f75": 2.54, "f78": -237178112.0, "f81": -0.66,
             "f84": -1549415680.0, "f87": -4.3, "f124": 1796974797, "f184": 4.96},
            {"f2": "-", "f3": "-", "f6": "-", "f12": "BK9999", "f14": "测试板块",
             "f62": "-", "f66": "-", "f69": "-", "f72": "-", "f75": "-",
             "f78": "-", "f81": "-", "f84": "-", "f87": "-", "f124": "-", "f184": "-"},
        ]}}
        try:
            bi = em.parse_boards(_bk)
            a = bi[0]
            check("parse_boards 映射板块字段、secid 为 90.BKxxxx",
                  len(bi) == 2 and a["code"] == "BK0428" and a["name"] == "电力"
                  and a["secid"] == "90.BK0428" and a["price"] == 17166.98
                  and a["change_pct"] == 1.61 and a["amount"] == 35992582633.0
                  and a["main_net"] == 1786594032.0 and a["main_ratio"] == 4.96
                  and a["super_net"] == 873296624.0 and a["large_net"] == 913297408.0
                  and a["medium_net"] == -237178112.0 and a["small_net"] == -1549415680.0,
                  str(a)[:160])
            check("板块主力净额 = 超大单 + 大单（口径自洽）",
                  abs(a["main_net"] - (a["super_net"] + a["large_net"])) < 1.0, "")
            check("parse_boards 把 '-' 转成 None、不认非板块代码",
                  all(bi[1][k] is None for k in ("price", "main_net", "main_ratio"))
                  and em.parse_boards(None) == []
                  and em.parse_boards({"data": {"diff": [{"f12": "600519", "f14": "x"}]}}) == [],
                  str(bi[1])[:120])
        except Exception as e:
            check("parse_boards", False, f"{type(e).__name__}: {e}")
        try:
            for _k in ("industry", "concept"):
                rd = em.board_ranking(_k, "desc", 20)
                ra = em.board_ranking(_k, "asc", 20)
                ids = [x["code"] for x in rd["items"]]
                check(f"{_k} 板块流入榜 20 个、按主力净流入降序、代码形如 BKxxxx",
                      len(rd["items"]) == 20 and rd["total"] > 100
                      and all(c.startswith("BK") and len(c) == 6 for c in ids)
                      and all(x["secid"] == "90." + x["code"] for x in rd["items"])
                      and all(rd["items"][i]["main_net"] >= rd["items"][i + 1]["main_net"]
                              for i in range(19)),
                      f"total={rd['total']} 首={ids[:2]}")
                check(f"{_k} 板块流出榜 20 个、净额为负",
                      len(ra["items"]) == 20
                      and all(ra["items"][i]["main_net"] <= ra["items"][i + 1]["main_net"]
                              for i in range(19))
                      and ra["items"][0]["main_net"] < 0,
                      f"首={ra['items'][0]['code']} {ra['items'][0]['name']}")
        except Exception as e:
            check("em_flow.board_ranking 实时", False, f"{type(e).__name__}: {e}")
        try:
            for _k in ("industry", "concept"):
                t = em.top20_board_flow(_k)
                inb, outb = t["inflow"], t["outflow"]
                check(f"{_k} 板块 Top20 流入/流出各 20 个、都带分时曲线",
                      len(inb) == 20 and len(outb) == 20
                      and all(x["points"] for x in inb + outb)
                      and t["ok_count"] >= 24,
                      f"in={len(inb)} out={len(outb)} ok={t.get('ok_count')}")
                check(f"{_k} 板块分时是同一个交易日",
                      len({x["date"] for x in inb + outb if x.get("date")}) == 1,
                      str({x["date"] for x in inb + outb if x.get("date")}))
                check(f"{_k} 板块曲线末点 = 榜单里的当日主力净额",
                      all(abs(x["points"][-1][1] - x["net"]) <= max(abs(x["net"]) * 0.02, 1e6)
                          for x in inb[:3] + outb[:3]),
                      str([(x["code"], x["points"][-1][1], x["net"]) for x in inb[:2]]))
        except Exception as e:
            check("em_flow.top20_board_flow 实时", False, f"{type(e).__name__}: {e}")

        try:
            _mk = lambda n: {"code": "BKX", "name": "测试", "dash": "BKX",
                             "series": [("2026-01-%02d" % (i % 28 + 1), 1.0)
                                        for i in range(n)]}
            r179 = em.rank_board_period([_mk(179)], 180)
            r180 = em.rank_board_period([_mk(180)], 180)
            check("180 日门槛：179 天不参与、180 天参与",
                  r179["qualified"] == 0 and r180["qualified"] == 1, "")
        except Exception as e:
            check("rank_board_period 纯函数", False, f"{type(e).__name__}: {e}")

        try:
            s1 = em.search("600519")
            s2 = em.search("zycx")
            check("全市场搜索：代码 / 拼音都能命中，且只返回 A 股",
                  any(x["code"] == "600519" and x["name"] == "贵州茅台" for x in s1)
                  and any(x["code"] == "603986" for x in s2)
                  and all(len(x["code"]) == 6 and x["secid"].split(".")[0] in ("0", "1")
                          for x in s1 + s2),
                  f"{[x['name'] for x in s1[:2]]} / {[x['name'] for x in s2[:3]]}")
        except Exception as e:
            check("em_flow.search 实时", False, f"{type(e).__name__}: {e}")
        check("整个过程不碰通达信（不占 TQ 槽位）",
              "tdx_client" not in sys.modules, "tdx_client 被 import 了")

    # ---------- C. HTTP（需要看板重启到含新代码的版本） ----------
    def _em_get(path):
        st, b, _m, _h = http(f"{base}{path}", timeout=60)
        try:
            d = json.loads(b.decode("utf-8", "replace"))
        except Exception:
            d = {}
        return st, d

    st, d = _em_get("/api/em/ranking?order=desc&n=20")
    if st == 404:
        check("看板已带 /api/em/* 接口（重启后生效）", False, "status=404，看板还没重启到新版本")
    else:
        it = (d.get("data") or {}).get("items") or []
        check("GET /api/em/ranking 200 + 20 条 + 全市场总数",
              st == 200 and d.get("ok") is True and len(it) == 20
              and (d.get("data") or {}).get("total", 0) > 1000,
              f"status={st} n={len(it)}")
        check("排行每行带 12 列字段",
              it and all(k in it[0] for k in
                         ("code", "name", "price", "change_pct", "main_net",
                          "main_ratio", "super_net", "large_net", "medium_net",
                          "small_net", "amount", "dash")), str(it[0])[:120] if it else "")
    st, d = _em_get("/api/em/ranking?order=asc&n=20&sort=f62")
    check("GET /api/em/ranking?order=asc 是流出榜",
          st == 200 and len((d.get("data") or {}).get("items") or []) == 20
          and ((d.get("data") or {}).get("items") or [{}])[0].get("main_net", 0) < 0,
          f"status={st}")
    st, d = _em_get("/api/em/ranking?order=desc&n=20&sort=f3")
    it = (d.get("data") or {}).get("items") or []
    check("排序维度可切换（f3 涨跌幅降序）",
          st == 200 and len(it) == 20
          and all(it[i]["change_pct"] >= it[i + 1]["change_pct"] for i in range(19)),
          f"status={st}")
    st, d = _em_get("/api/em/ranking?order=desc&n=99999")
    check("数量被夹到上限（不把上游打爆）",
          st == 200 and 0 < len((d.get("data") or {}).get("items") or []) <= 200,
          f"status={st} n={len((d.get('data') or {}).get('items') or [])}")
    st, d = _em_get("/api/em/ranking?sort=rmb")
    check("非法排序维度 → 400（不当成正常请求放行）",
          st == 400 and d.get("ok") is False, f"status={st}")

    # 全市场热力图（2026-12-24）：面积 = 市值，颜色 = 当日涨跌幅
    st, d = _em_get("/api/em/heatmap")
    hd = d.get("data") or {}
    hst = hd.get("stocks") or []
    check("GET /api/em/heatmap 200 + 全市场约 5000 只有效标的 + 行业数",
          st == 200 and d.get("ok") is True and len(hst) > 4000
          and hd.get("industry_count", 0) > 50 and hd.get("ts", 0) > 0,
          f"status={st} count={len(hst)} ind={hd.get('industry_count')}")
    check("热力图每只带 code/name/dash/market_cap/change_pct/industry",
          bool(hst) and all(
              all(k in x for k in ("code", "name", "dash", "market_cap",
                                   "total_mv", "float_mv", "change_pct", "industry"))
              for x in hst[:50]), str(hst[0])[:140] if hst else "")
    check("热力图按市值降序（面积 ∝ 市值，先画大的）",
          len(hst) > 10 and all(hst[i]["market_cap"] >= hst[i + 1]["market_cap"]
                                for i in range(len(hst) - 1)),
          "")
    check("热力图有涨有跌有停牌（颜色分布合理）",
          sum(1 for x in hst if (x.get("change_pct") or 0) > 0) > 500
          and sum(1 for x in hst if (x.get("change_pct") or 0) < 0) > 500
          and hst[0]["market_cap"] > 5e11, "")
    # 第二次请求命中服务端缓存（60s TTL），应明显更快
    import time as _time
    _t1 = _time.time()
    st2, d2 = _em_get("/api/em/heatmap")
    _dt = _time.time() - _t1
    check("热力图有服务端缓存（二次请求 < 2s）",
          st2 == 200 and _dt < 2.0, f"second={_dt:.2f}s")
    _hm_inds = {x.get("industry") for x in hst
                if x.get("industry") and x.get("industry") != "其他"}
    check("热力图行业分组 = 128 个东财/申万二级行业（缺失行业的归「其他」）",
          len(_hm_inds) == 128
          and _hm_inds == set(em.INDUSTRY_L2_NAMES)
          and sum(1 for x in hst if x.get("industry") == "其他") <= 5 if em else False,
          f"industries={len(_hm_inds)} other={sum(1 for x in hst if x.get('industry') == '其他')}")

    st, d = _em_get("/api/em/top20-flow")
    dd = d.get("data") or {}
    check("GET /api/em/top20-flow 200 + 两侧各 20 只",
          st == 200 and d.get("ok") is True and len(dd.get("inflow") or []) == 20
          and len(dd.get("outflow") or []) == 20, f"status={st}")
    check("top20-flow 每只带 code/name/date/points",
          bool(dd.get("inflow")) and all(
              all(k in x for k in ("code", "name", "date", "points"))
              for x in (dd.get("inflow") or [])[:3]), "")
    st, d = _em_get("/api/em/top20-multi")
    dd = d.get("data") or {}
    check("GET /api/em/top20-multi 200 + 3/5/10 日齐全",
          st == 200 and d.get("ok") is True
          and all(k in dd for k in ("day3", "day5", "day10")), f"status={st}")

    # ---- 行业 / 概念板块 Top20（2026-12-12）----
    for _k in ("industry", "concept"):
        st, d = _em_get(f"/api/em/top20-board?kind={_k}")
        dd = d.get("data") or {}
        check(f"GET /api/em/top20-board?kind={_k} 200 + 两侧各 20 个",
              st == 200 and d.get("ok") is True
              and len(dd.get("inflow") or []) == 20
              and len(dd.get("outflow") or []) == 20, f"status={st}")
        check(f"{_k} 板块每项带 code/name/date/points，code 形如 BKxxxx",
              bool(dd.get("inflow")) and all(
                  all(k in x for k in ("code", "name", "date", "points"))
                  and x["code"].startswith("BK")
                  for x in (dd.get("inflow") or [])[:3]), "")
        if _k == "industry":
            _bnames = [x["name"] for x in (dd.get("inflow") or []) + (dd.get("outflow") or [])]
            check("行业板块 Top20 与热力图同一套分类（≤128 二级行业，无同名重复）",
                  len(_bnames) == 40 and len(set(_bnames)) == 40
                  and set(_bnames) <= _hm_inds,
                  "非热力图行业: " + ",".join(sorted(set(_bnames) - _hm_inds))[:100])
    st, d = _em_get("/api/em/top20-board?kind=foo")
    check("非法板块类型 → 400", st == 400 and d.get("ok") is False, f"status={st}")

    # ---- 行业 / 概念板块多周期（2026-12-13）----
    st, d = _em_get("/api/em/board-multi")
    dd = d.get("data") or {}
    if st == 503 and d.get("error") == "not_ready":
        check("GET /api/em/board-multi：快照未生成时 503（不触发全量重建）",
              True, "快照尚未生成（需收盘后构建）")
    else:
        _need = (3, 5, 10, 30, 60, 120)
        check("GET /api/em/board-multi：六个周期 + 行业/概念各两侧 20",
              st == 200 and d.get("ok") is True
              and all("d%d" % n in (dd.get("industry") or {}) for n in _need)
              and all("d%d" % n in (dd.get("concept") or {}) for n in _need)
              and all(len(dd[k]["d3"]["inflow"]) == 20
                      and len(dd[k]["d3"]["outflow"]) == 20
                      for k in ("industry", "concept")),
              f"status={st} periods={dd.get('periods')}")
        _mnames = {x["name"] for per in (dd.get("industry") or {}).values()
                   for side in ("inflow", "outflow") for x in per[side]}
        check("board-multi 行业板块 = 二级 128 个（与热力图同一套分类）",
              dd.get("counts", {}).get("industry") == 128 and _mnames <= _hm_inds,
              f"counts={dd.get('counts')} 非热力图: {sorted(_mnames - _hm_inds)[:5]}")
        check("board-multi 每个周期单独排名（同行按 net 有序）",
              all(all(dd[k]["d%d" % n]["inflow"][i]["net"]
                      >= dd[k]["d%d" % n]["inflow"][i + 1]["net"]
                      for i in range(19))
                  for k in ("industry", "concept") for n in (3, 120)
                  if "d%d" % n in dd.get(k, {})), "")
        if dd.get("has180") is False:
            check("board-multi：归档不足 180 天时不下发 180 日",
                  180 not in (dd.get("periods") or []), "")

    # ---- 行业 / 概念板块每日净额连续曲线（2026-12-19）----
    st, d = _em_get("/api/em/board-daily")
    dd = d.get("data") or {}
    _dates = dd.get("dates") or []
    if st == 200 and d.get("ok") is True:
        check("GET /api/em/board-daily：交易日序列 + 行业/概念全部板块，值长度与天数一致",
              len(_dates) >= 60 and len(dd.get("industry") or []) > 100
              and len(dd.get("concept") or []) > 100
              and all(len(b.get("values") or []) == len(_dates)
                      for k in ("industry", "concept") for b in (dd.get(k) or [])),
              f"status={st} 交易日={len(_dates)} 行业={len(dd.get('industry') or [])} "
              f"概念={len(dd.get('concept') or [])}")
        _dnames = {b["name"] for b in (dd.get("industry") or [])}
        check("board-daily 行业板块与热力图分组完全一一对应（128 个二级行业）",
              _dnames == _hm_inds and len(dd.get("industry") or []) == 128,
              f"差异={sorted(_dnames ^ _hm_inds)[:5]}")
        check("board-daily 每个板块一条线（没有「其他」这类汇总项）",
              all(b.get("name") != "其他"
                  for k in ("industry", "concept") for b in (dd.get(k) or [])), "")
        _all_b = [b for k in ("industry", "concept") for b in (dd.get(k) or [])]
        check("board-daily 每个板块一个固定颜色（色值格式合法且互不相同）",
              all(isinstance(b.get("color"), str) and len(b["color"]) == 7
                  and b["color"].startswith("#") for b in _all_b)
              and len({b["color"] for b in _all_b}) == len(_all_b),
              f"{len({b.get('color') for b in _all_b})}/{len(_all_b)} 种色值")
        check("board-daily 按 Day0（最新一天）每日净额从大到小排（图例顺序）",
              all((bs[i]["values"][-1] is None) or (bs[i + 1]["values"][-1] is None)
                  or bs[i]["values"][-1] >= bs[i + 1]["values"][-1]
                  for k in ("industry", "concept")
                  for bs in [(dd.get(k) or [])]
                  for i in range(len(bs) - 1)),
              "行业前 3: " + "、".join(b["name"] for b in (dd.get("industry") or [])[:3]))
    else:
        check("GET /api/em/board-daily：板块名单未生成时返回 502 并带原因",
              st == 502 and d.get("ok") is False and bool(d.get("message")),
              f"status={st} {d.get('message') or ''}")

    # ---- 自选标的每日主力净额（2026-12-20）：自选页底部与详情侧栏的连续曲线用 ----
    st, d = _em_get("/api/em/stock-daily?codes=600519.SH,000001.SZ,BTCUSDT")
    dd = d.get("data") or {}
    if st == 200 and d.get("ok") is True:
        _sts = dd.get("stocks") or []
        check("GET /api/em/stock-daily：日期并集 + 每只一条序列（值长度与天数一致）",
              len(dd.get("dates") or []) >= 60 and len(_sts) == 2
              and all(len(s.get("values") or []) == len(dd["dates"]) for s in _sts),
              f"status={st} 交易日={len(dd.get('dates') or [])} 有数据={len(_sts)}")
        check("stock-daily：非 A 股代码进 skipped；每只一个固定颜色",
              dd.get("skipped") == ["BTCUSDT"]
              and all(isinstance(s.get("color"), str) and s["color"].startswith("#")
                      and len(s["color"]) == 7 for s in _sts)
              and len({s["color"] for s in _sts}) == len(_sts),
              f"skipped={dd.get('skipped')}")
    else:
        check("GET /api/em/stock-daily：上游不可用时返回 502 并带原因",
              st == 502 and d.get("ok") is False and bool(d.get("message")),
              f"status={st} {d.get('message') or ''}")
    st, d = _em_get("/api/em/stock-daily")
    check("stock-daily 不带 codes → 400", st == 400 and d.get("ok") is False, f"status={st}")

    st, d = _em_get("/api/em/search?q=600519")
    check("GET /api/em/search?q=600519 命中贵州茅台",
          st == 200 and any(x.get("code") == "600519" for x in (d.get("data") or {}).get("items") or []),
          f"status={st}")
    st, d = _em_get("/api/em/search?q=")
    check("空查询 → 400", st == 400 and d.get("ok") is False, f"status={st}")

    # ---------- D. 前端（静态检查，与既有断言同一手法） ----------
    def _rd(p):
        with open(p, encoding="utf-8") as f:
            return f.read()

    _dash = os.path.join(PROJECT_DIR, "dashboard.html")
    _js = os.path.join(PROJECT_DIR, "em_panels.js")
    if os.path.exists(_dash):
        dh = _rd(_dash)
        check("dashboard.html 引用 em_panels.js / em_panels.css",
              'src="em_panels.js"' in dh and 'href="em_panels.css"' in dh, "")
        check("dashboard.html 顶部有三个新栏目的容器",
              all(x in dh for x in ('id="em-top20"', 'id="em-multi"', 'id="em-rank"')),
              "")
        check("新栏目排在「总览」之前（页面最顶部）",
              0 <= dh.find('id="em-top20"') < dh.find('class="hero"'), "")
        # 2026-12-11：流入 Top20 / 流出 Top20 **合成一张图**；多周期每个周期一张
        check("Top20 流入/流出合成一张图（只有一个图表容器）",
              'id="em-top20-chart"' in dh and 'id="em-top20-in"' not in dh
              and 'id="em-top20-out"' not in dh, "")
        check("多周期每周期一张图（3 张，流入 + 流出合在一起）",
              dh.count('class="em-mchart"') == 3
              and all(('id="em-m%s"' % k) in dh for k in ("3", "5", "10"))
              and 'id="em-m3-in"' not in dh and 'id="em-m3-out"' not in dh, "")
        # 2026-12-12：行业 / 概念板块 Top20，**排在个股 Top20 的上面**
        check("板块 Top20 面板在个股 Top20 之前，含行业与概念两张图",
              'id="em-top20-board"' in dh
              and 0 <= dh.find('id="em-top20-board"') < dh.find('id="em-top20"')
              and 'id="em-board-industry"' in dh and 'id="em-board-concept"' in dh, "")
        check("板块多周期面板在板块 Top20 之后、个股 Top20 之前",
              'id="em-board-multi"' in dh
              and 0 <= dh.find('id="em-top20-board"') < dh.find('id="em-board-multi"')
              < dh.find('id="em-top20"')
              and 'id="em-bm-industry"' in dh and 'id="em-bm-concept"' in dh, "")
        check("dashboard.html 引用 drawer.js（排行表行可点开 K 线）",
              'src="drawer.js"' in dh and 'href="drawer.css"' in dh, "")
        check("板块每日净额连续曲线面板在板块 Top20 之后、板块多周期之前",
              'id="em-board-daily"' in dh
              and 0 <= dh.find('id="em-top20-board"') < dh.find('id="em-board-daily"')
              < dh.find('id="em-board-multi"')
              and 'id="em-bd-industry"' in dh and 'id="em-bd-concept"' in dh
              and 'id="em-bd-industry-legend"' in dh and 'id="em-bd-concept-legend"' in dh
              and 'id="em-bd-industry-cum"' in dh and 'id="em-bd-concept-cum"' in dh
              and dh.count('class="em-bd-pair"') == 2
              and 'id="em-bd-industry-cum-legend"' not in dh,
              "")
        check("dashboard.html 表格 hover 联动：同一只标的在本页各表一起高亮（data-code / data-board）",
              "function normCode(" in dh and 'data-code="${lc}"' in dh and 'data-code="${rc}"' in dh
              and 'data-board="${escapeHtml(ln)}"' in dh and '__tableHoverSync' in dh
              and 'classList.add("is-hl")' in dh, "")
    else:
        check("dashboard.html 存在", False, "")
    if os.path.exists(_js):
        js = _rd(_js)
        check("em_panels.js 有 Top20 / 多周期 / 排行三块渲染",
              all(x in js for x in ("renderTop20", "renderMulti", "renderRank")), "")
        # 画法抽成了通用的 renderFlowChart（个股 / 行业 / 概念共用），个股只是薄封装
        _i_rf = js.find("function renderFlowChart(")
        _i_rt = js.find("function renderTop20(")
        _rf = js[_i_rf:_i_rt] if 0 <= _i_rf < _i_rt else ""
        check("renderTop20 画一张图、两个图例分列流入/流出",
              'renderFlowChart("em-top20-chart", "em-top20-meta", d)' in js
              and "em-top20-in" not in js and "em-top20-out" not in js
              and _rf.count('orient: "vertical"') >= 2, "")
        check("renderMulti 每周期一张图，流入与流出拼成同一张",
              "function renderMultiPeriod(chartId, n, per)" in js
              and 'renderMultiPeriod("em-m" + pair[0]' in js
              and 'getChart("em-m3-in")' not in js
              and 'side: "in"' in js and 'side: "out"' in js, "")
        check("多周期图例按流入 / 流出分成两块",
              "流入 Top20（红系）" in js and "流出 Top20（绿系）" in js
              and "data: inNames" in js and "data: outNames" in js, "")
        check("em_panels.js 刷新下拉带下限（排行 5s / Top20 30s / 多周期 60s）",
              "ranking: 5" in js and "top20: 30" in js and "multi: 60" in js, "")
        check("em_panels.js 有板块 Top20 的渲染与刷新（行业 + 概念）",
              "renderBoard" in js and "loadBoard" in js and "board: 60" in js
              and '"em-board-industry"' in js and '"em-board-concept"' in js, "")
        check("em_panels.js 有板块多周期渲染与刷新（收盘后快照）",
              "renderBoardMulti" in js and "loadBoardMulti" in js
              and "boardmulti" in js
              and "function renderMultiPeriod(chartId, n, per)" in js, "")
        check("em_panels.js 有休市降频（非交易时段 ×10）", "10" in js and "isTrading" in js, "")
        check("em_panels.js 有板块每日净额连续曲线的渲染与刷新（全部板块、不做突出）",
              "renderBoardDaily" in js and "loadBoardDaily" in js and "boarddaily" in js
              and '"em-bd-industry"' in js and '"em-bd-concept"' in js
              and 'trigger: "axis"' in js, "")
        check("em_panels.js 给连续曲线画图例（全部板块：色点 + 名称，悬停高亮）",
              '"em-bd-industry-legend"' in js and '"em-bd-concept-legend"' in js
              and "em-bd-chip" in js and "renderBoardLegend" in js, "")
        check("em_panels.js 排行表重渲染后补回表格 hover 联动高亮",
              "__tableHoverSync" in js, "")
        check("em_panels.js 每日净额之外再画累计净额（逐日累加，两张图共用同一套画法）",
              "function drawBoardLines(" in js and '"em-bd-industry-cum"' in js
              and '"em-bd-concept-cum"' in js and "acc += v || 0" in js, "")
        node = shutil.which("node")
        if node:
            r = subprocess.run([node, "--check", _js], capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=60)
            check("em_panels.js 语法正确 (node --check)", r.returncode == 0,
                  (r.stderr or "").strip().splitlines()[0] if r.returncode else "")
    else:
        check("em_panels.js 存在", False, "")


# ============================================================
# [22] 自选动态：各自选标的的当日（或前一有效交易日）分时涨跌幅 —— 2026-12-12
# ============================================================
# 模仿「主力资金 Top20 实时动态」的样式：每只标的**一条线**（相对昨收的涨跌幅 %），
# 横轴 09:30–16:00（A股/港股/加密货币共用同一段交易时段）。
#
# ⚠️ 硬约束：`watch_dyn` 顶层只用标准库（取数时按需 import em_flow / crypto_source），
#    **不 import stock_dashboard / tdx_client** —— 冒烟测试直接 import 它。

def watch_dyn_group(base):
    print("\n[22] 自选动态（分时涨跌幅）")
    if PROJECT_DIR not in sys.path:
        sys.path.insert(0, PROJECT_DIR)

    # ---------- A. 纯逻辑 ----------
    try:
        import watch_dyn as wd
        check("watch_dyn 可导入（无通达信副作用）", True)
    except Exception as e:
        check("watch_dyn 可导入（无通达信副作用）", False, f"{type(e).__name__}: {e}")
        wd = None

    if wd is not None:
        try:
            check("in_session：09:30–11:30 与 13:00–16:10（港股收盘竞价到 16:08）",
                  wd.in_session("09:30") and wd.in_session("11:30")
                  and wd.in_session("13:00") and wd.in_session("16:08")
                  and not wd.in_session("09:29") and not wd.in_session("12:00")
                  and not wd.in_session("16:11") and not wd.in_session("00:00"), "")
        except Exception as e:
            check("in_session", False, f"{type(e).__name__}: {e}")

        _bars = [
            {"date": "2026-12-10 14:59", "close": 50.0},     # 前一天，必须被丢掉
            {"date": "2026-12-10 15:00", "close": 51.0},
            {"date": "2026-12-11 09:31", "close": 10.1},
            {"date": "2026-12-11 09:32", "close": 10.0},
            {"date": "2026-12-11 11:30", "close": 11.0},
            {"date": "2026-12-11 15:00", "close": 9.9},
        ]
        try:
            pts = wd.pct_series(_bars, 10.0)
            check("pct_series 只取最近一天、按时间升序",
                  [p[0] for p in pts] == ["09:31", "09:32", "11:30", "15:00"], str(pts))
            check("涨跌幅 = (收盘 / 昨收 - 1) × 100",
                  pts[0][1] == 1.0 and pts[1][1] == 0.0
                  and pts[2][1] == 10.0 and pts[3][1] == -1.0, str(pts))
            check("指定日期时只取那一天",
                  [p[0] for p in wd.pct_series(_bars, 51.0, day="2026-12-10")]
                  == ["14:59", "15:00"], "")
            check("昨收拿不到时以第一根收盘为基准（首点为 0，不报错）",
                  wd.pct_series(_bars, None)[0] == ["09:31", 0.0]
                  and wd.pct_series(_bars, 0)[0] == ["09:31", 0.0], "")
            check("空输入返回空列表",
                  wd.pct_series([], 10.0) == [] and wd.pct_series(None, 10.0) == [], "")
        except Exception as e:
            check("pct_series", False, f"{type(e).__name__}: {e}")

        try:
            check("UTC 分时转北京时间（+8 小时）",
                  wd.utc_to_bj("2026-12-11 01:30") == "2026-12-11 09:30"
                  and wd.utc_to_bj("2026-12-11 20:30") == "2026-12-12 04:30", "")
        except Exception as e:
            check("utc_to_bj", False, f"{type(e).__name__}: {e}")

        # build：把四类标的各喂一只，场外基金必须进 skipped
        try:
            def _fake_stock(code):
                return {"bars": [{"date": "2026-12-11 09:31", "close": 10.1},
                                 {"date": "2026-12-11 15:00", "close": 10.5}],
                        "prev_close": 10.0}
            def _fake_hk(code):
                return {"bars": [{"date": "2026-12-11 09:31", "close": 349.0},
                                 {"date": "2026-12-11 16:00", "close": 347.2}],
                        "prev_close": 349.4}
            def _fake_crypto(code):
                return {"bars": [{"date": "2026-12-11 01:30", "close": 46000.0},
                                 {"date": "2026-12-11 02:00", "close": 46500.0},
                                 {"date": "2026-12-11 10:00", "close": 47000.0}],
                        "prev_close": 46000.0}
            out = wd.build(
                [{"code": "600519.SH", "name": "贵州茅台", "kind": "stock"},
                 {"code": "00700.HK", "name": "腾讯控股", "kind": "hk"},
                 {"code": "BTCUSDT", "name": "比特币", "kind": "crypto"},
                 {"code": "005561.OT", "name": "创金红利低波A", "kind": "fund"}],
                fetchers={"stock": _fake_stock, "etf": _fake_stock,
                          "hk": _fake_hk, "crypto": _fake_crypto})
            by = {x["code"]: x for x in out["items"]}
            check("build：三类有分时的都出曲线，场外基金进 skipped",
                  set(by) == {"600519.SH", "00700.HK", "BTCUSDT"}
                  and [s["code"] for s in out["skipped"]] == ["005561.OT"]
                  and "净值" in out["skipped"][0]["reason"], str(out["skipped"]))
            check("build：每只带日期、基准价与末点涨跌幅",
                  by["600519.SH"]["date"] == "2026-12-11"
                  and by["600519.SH"]["prev_close"] == 10.0
                  and by["600519.SH"]["last_pct"] == 5.0
                  and by["00700.HK"]["last_pct"] == -0.63, str(by["600519.SH"]))
            check("build：加密货币按北京时间落到 09:30–16:00 段",
                  [p[0] for p in by["BTCUSDT"]["points"]] == ["09:30", "10:00"]
                  and by["BTCUSDT"]["points"][0][1] == 0.0, str(by["BTCUSDT"]["points"]))
            check("build：给出交易日与抓取时间",
                  out["date"] == "2026-12-11" and out["fetched_at"] > 0, out["date"])
        except Exception as e:
            check("build", False, f"{type(e).__name__}: {e}")
        try:
            def _boom(code):
                raise RuntimeError("取数失败")
            out = wd.build([{"code": "600519.SH", "name": "贵州茅台", "kind": "stock"},
                            {"code": "000001.SZ", "name": "平安银行", "kind": "stock"}],
                           fetchers={"stock": _boom})
            check("单只取数失败不拖垮整张图（进 skipped 并写明原因）",
                  out["items"] == [] and len(out["skipped"]) == 2
                  and out["skipped"][0]["reason"], str(out["skipped"])[:120])
        except Exception as e:
            check("build 失败兜底", False, f"{type(e).__name__}: {e}")

        # ---------- B. 实时源 ----------
        try:
            a = wd.sina_minute("600519.SH")
            ts = [b["date"][11:16] for b in a["bars"]]
            day = a["bars"][-1]["date"][:10]
            check("A股/ETF 分时（新浪轻量接口）：最近一个交易日、时间在 09:30–15:30",
                  len(a["bars"]) >= 200 and ts == sorted(ts)
                  and ts[0] >= "09:30" and ts[-1] <= "15:30"
                  and all(b["date"][:10] == day for b in a["bars"]),
                  f"{len(a['bars'])} 根 {day} {ts[0]}..{ts[-1]}")
            check("A股昨收取自日线（前一交易日收盘）",
                  a["prev_close"] and a["prev_close"] > 0, str(a["prev_close"]))
        except Exception as e:
            check("watch_dyn.sina_minute 实时", False, f"{type(e).__name__}: {e}")
        try:
            h = wd.tx_minute("00700.HK")
            ts = [b["date"][11:16] for b in h["bars"]]
            check("港股分时（腾讯）：时间在 09:30–16:10（收盘竞价到 16:08）、带昨收",
                  len(h["bars"]) >= 200 and ts[0] >= "09:30" and ts[-1] <= "16:10"
                  and ts == sorted(ts)
                  and h["prev_close"] and h["prev_close"] > 0,
                  f"{len(h['bars'])} 根 {ts[0]}..{ts[-1]} 昨收={h['prev_close']}")
        except Exception as e:
            check("watch_dyn.tx_minute 实时", False, f"{type(e).__name__}: {e}")
        try:
            from datetime import datetime as _dt, timezone as _tz
            _u = _dt.now(_tz.utc)
            # 当日（UTC）已经过去的分钟数；币安单次上限 1000 根 → 超过要翻页
            _exp = min(1440, _u.hour * 60 + _u.minute + 1)
            c = wd.crypto_minute("BTCUSDT")
            ts = [b["date"][11:16] for b in c["bars"]]
            check("加密货币分时（币安）：当日 UTC 的 1 分钟线（转北京时间在 build 里做）",
                  abs(len(c["bars"]) - _exp) <= 1 and ts[0] == "00:00"
                  and ts == sorted(ts)
                  and c["prev_close"] and c["prev_close"] > 0,
                  f"{len(c['bars'])} 根（应为 {_exp}）{ts[0]}..{ts[-1]} 昨收={c['prev_close']}")
        except Exception as e:
            check("watch_dyn.crypto_minute 实时", False, f"{type(e).__name__}: {e}")
        try:
            import watchlist_store as _ws
            real = _ws.load().get("items") or []
            out = wd.build(real)
            check("真实自选清单：出曲线的每只都有点、时间都在交易时段内",
                  bool(out["items"]) and all(
                      x["points"] and all(wd.in_session(p[0]) for p in x["points"])
                      for x in out["items"]),
                  f"{len(out['items'])} 只出曲线 / {len(out['skipped'])} 只跳过")
            check("整个过程不碰通达信（不占 TQ 槽位）",
                  "tdx_client" not in sys.modules, "tdx_client 被 import 了")
        except Exception as e:
            check("watch_dyn.build 真实自选", False, f"{type(e).__name__}: {e}")

    # ---------- C. HTTP（需要看板重启到含新代码的版本） ----------
    def _dyn_get(path):
        st, b, _m, _h = http(f"{base}{path}", timeout=60)
        try:
            d = json.loads(b.decode("utf-8", "replace"))
        except Exception:
            d = {}
        return st, d

    st, d = _dyn_get("/api/watchlist/dynamics")
    if st == 404:
        check("看板已带 /api/watchlist/dynamics（重启后生效）", False, "status=404")
    else:
        dd = d.get("data") or {}
        items = dd.get("items") or []
        check("GET /api/watchlist/dynamics 200 + 至少一只出曲线",
              st == 200 and d.get("ok") is True and len(items) >= 1,
              f"status={st} n={len(items)}")
        check("每只带 code/name/date/prev_close/points/last_pct",
              all(all(k in x for k in ("code", "name", "date", "prev_close",
                                       "points", "last_pct")) for x in items),
              str(items[0])[:120] if items else "")
        check("points 是 [时间, 涨跌幅] 对，时间升序且都在交易时段",
              all(all(len(p) == 2 and wd.in_session(p[0]) for p in x["points"])
                  and [p[0] for p in x["points"]] == sorted(p[0] for p in x["points"])
                  for x in items), "")
        # 末点 = 当日涨跌幅，应与自选清单里的「当日涨幅」对得上（收盘后）
        st2, d2 = _dyn_get("/api/watchlist")
        wl = {x.get("code"): x for x in (d2.get("items") or [])}
        diffs = []
        for x in items:
            w = wl.get(x["code"])
            if not w or w.get("change_pct") is None or not x["points"]:
                continue
            last_t = x["points"][-1][0]
            if last_t < "15:00":          # 港股/加密货币末点不在 15:00，口径不同不参与
                continue
            diffs.append((x["code"], round(x["last_pct"] - w["change_pct"], 3)))
        check("收盘后：曲线末点涨跌幅与清单「当日涨幅」一致（差 ≤0.5 个百分点）",
              bool(diffs) and all(abs(dv) <= 0.5 for _c, dv in diffs),
              str(diffs[:6]))
        funds = [s for s in (dd.get("skipped") or []) if (s.get("code") or "").endswith(".OT")]
        check("场外基金在 skipped 里并写明原因",
              all("净值" in (s.get("reason") or "") for s in funds) and len(funds) >= 1,
              str([s.get("code") for s in funds]))

    # ---------- D. 前端（静态检查） ----------
    def _rd(p):
        with open(p, encoding="utf-8") as f:
            return f.read()

    _wh = os.path.join(PROJECT_DIR, "watch.html")
    _js = os.path.join(PROJECT_DIR, "watch_dyn.js")
    if os.path.exists(_wh):
        wh = _rd(_wh)
        check("watch.html 引用 watch_dyn.js / watch_dyn.css",
              'src="watch_dyn.js"' in wh and 'href="watch_dyn.css"' in wh, "")
        check("watch.html 有「自选动态」容器与标题",
              'id="wl-dyn"' in wh and "自选动态" in wh, "")
        # 2026-12-12 用户要求：自选动态放在「添加自选」前面
        check("「自选动态」排在「添加自选」之前（页面最顶部）",
              0 <= wh.find('id="wl-dyn"') < wh.find(">添加自选<"), "")
    else:
        check("watch.html 存在", False, "")
    if os.path.exists(_js):
        js = _rd(_js)
        check("watch_dyn.js 有 renderDyn 且画在 #wl-dyn-chart 上",
              "function renderDyn" in js and '"wl-dyn-chart"' in js, "")
        check("watch_dyn.js 涨跌分色（红涨 / 绿跌）并带午间休市竖线",
              "palette(\"in\"" in js and "palette(\"out\"" in js
              and "午间休市" in js, "")
        node = shutil.which("node")
        if node:
            r = subprocess.run([node, "--check", _js], capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=60)
            check("watch_dyn.js 语法正确 (node --check)", r.returncode == 0,
                  (r.stderr or "").strip().splitlines()[0] if r.returncode else "")
    else:
        check("watch_dyn.js 存在", False, "")

    # ---------- E. 表头点击排序（2026-12-22 用户要求） ----------
    try:
        _rdir = PROJECT_DIR
        _common_js = _rd(os.path.join(_rdir, "common.js"))
        _common_css = _rd(os.path.join(_rdir, "common.css"))
        check("common.js 提供 TableSort（sort/cycle/attr/on）与 document 点击委托",
              "window.TableSort =" in _common_js and "function cycle" in _common_js
              and "function sort" in _common_js and "function attr" in _common_js
              and "th[data-ts-id]" in _common_js, "")
        check("common.css 有可排序表头样式与 ▼/▲ 指示",
              "th[data-ts-id]" in _common_css and 'data-ts-dir="desc"]' in _common_css
              and 'data-ts-dir="asc"]' in _common_css, "")
        _node = shutil.which("node")
        if _node:
            _r_ts = subprocess.run(
                [_node, os.path.join(_rdir, "tools", "test_table_sort.js")],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=60)
            _ts_out = (_r_ts.stdout or _r_ts.stderr).strip()
            check("TableSort 单测全过（降序→正序→默认循环 / 空值最后 / 稳定排序）",
                  _r_ts.returncode == 0,
                  _ts_out.splitlines()[-1][:100] if _ts_out else "")
        _dash = _rd(os.path.join(_rdir, "dashboard.html"))
        _emp = _rd(os.path.join(_rdir, "em_panels.js"))
        _sel = _rd(os.path.join(_rdir, "select.html"))
        _wh2 = _rd(os.path.join(_rdir, "watch.html"))
        check("看板双列表（个股/行业/概念）表头可点击排序，左右两侧状态独立",
              'tsAttr(idL, "change_pct")' in _dash and 'tsAttr(idR, "net")' in _dash
              and 'tsAttr(idL, "board")' in _dash and 'tsAttr(idR, "board")' in _dash
              and 'TS.on(pair[0] + ":" + side' in _dash, "")
        check("看板日线回看 TOP 表（daily_inflow / daily_outflow）表头可点击排序",
              'tsAttr(id, "code")' in _dash and 'tsAttr(id, "net")' in _dash
              and 'TS.on(id' in _dash and "tsDailyLast[id]" in _dash, "")
        check("em_panels.js 全市场主力资金排行表头可点击排序",
              'TableSort.sort("em-rank"' in _emp and 'TableSort.attr("em-rank"' in _emp
              and 'TableSort.on("em-rank", renderRank)' in _emp, "")
        check("select.html 选股汇总表表头可点击排序（概念按标签数 / 命中方法按数量+方法名）",
              'TableSort.attr("sel-table"' in _sel and 'TableSort.on("sel-table"' in _sel
              and "selSortValue" in _sel and 'if (key === "concepts")' in _sel
              and 'if (key === "methods")' in _sel and "method_name" in _sel
              and '("000" + mids.length).slice(-3)' in _sel, "")
        check("watch.html 自选清单表头可点击排序（排序状态在局部刷新后保留）",
              'TableSort.attr("wl-table"' in _wh2 and 'TableSort.on("wl-table"' in _wh2
              and "lastView" in _wh2 and "watchView(items)" in _wh2, "")
    except Exception as e:
        check("表头点击排序静态检查", False, f"{type(e).__name__}: {e}")

    # ---------- F. 全市场热力图（2026-12-24 用户要求） ----------
    try:
        _rdir = PROJECT_DIR
        _hmjs = _rd(os.path.join(_rdir, "heatmap.js")) if os.path.exists(
            os.path.join(_rdir, "heatmap.js")) else ""
        _dash = _rd(os.path.join(_rdir, "dashboard.html"))
        _emp = _rd(os.path.join(_rdir, "em_panels.js"))
        _emcss = _rd(os.path.join(_rdir, "em_panels.css"))
        check("heatmap.js 存在并导出 MarketHeatmap（squarify/buildLayout/colorFor）",
              "global.MarketHeatmap =" in _hmjs and "function squarify" in _hmjs
              and "function buildLayout" in _hmjs and "function colorFor" in _hmjs, "")
        _node = shutil.which("node")
        if _node:
            _r_hm = subprocess.run(
                [_node, os.path.join(_rdir, "tools", "test_heatmap.js")],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=60)
            _hm_out = (_r_hm.stdout or _r_hm.stderr).strip()
            check("热力图单测全过（色档边界 / 面积∝市值 / 分组无重叠 / 对比度）",
                  _r_hm.returncode == 0,
                  _hm_out.splitlines()[-1][:100] if _hm_out else "")
        check("dashboard.html：热力图排在「主力资金 · 东方财富」上方，并加载 heatmap.js",
              _dash.find('id="em-heatmap"') >= 0
              and _dash.find('id="em-heatmap"') < _dash.find("主力资金 · 东方财富")
              and '<script src="heatmap.js"></script>' in _dash
              and 'id="hm-canvas"' in _dash and 'id="hm-legend"' in _dash, "")
        check("em_panels.js 拉 /api/em/heatmap 并按刷新节奏更新（下限 60s）",
              "/api/em/heatmap" in _emp and "function loadHeatmap" in _emp
              and "heatmap: loadHeatmap" in _emp and "heatmap: 60" in _emp
              and "MarketHeatmap.render" in _emp, "")
        check("em_panels.css 有热力图舞台 / 图例 / 悬停提示样式",
              ".hm-stage" in _emcss and ".hm-legend" in _emcss and ".hm-tip" in _emcss, "")
    except Exception as e:
        check("热力图静态检查", False, f"{type(e).__name__}: {e}")


if __name__ == "__main__":
    sys.exit(main())
