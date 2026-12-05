#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
通达信「条件选股公式」执行器 —— 选股方法层的底座。

为什么要单独一个模块
--------------------
1. **TQ 槽位**：通达信每个 run_mode 只有一个槽位（0/1/2/3）。
   看板进程常年占住 mode=1，这里用**独立 mode**（默认 3），失败只回退到
   空闲槽 mode=2。mode=0 是"用户手动策略"的槽位，任何路径都不碰。
2. **绝不能漏槽位**：只有进程被强杀（taskkill / 断电）才漏；4 个槽位烧光后
   通达信再也起不来（见 keepalive 记忆）。所以 close 走 finally + atexit
   双保险，正常路径一定归还槽位。
3. **不要 import tdx_client**：那个模块会 monkeypatch 掉 tqcenter 的 close，
   同进程里 import 会让这里的 close() 变成空操作 → 槽位永久不归还。
   这里自己实现最小 init，不引入看板的任何代码。

用法（一般由 methods.py 调用，别直接用）
--------------------------------------
    from tq_formula import TQFormulaRunner
    with TQFormulaRunner(mode=3) as r:
        hits = r.run("砖型图选股", end_time="20261201")
"""
import atexit
import contextlib
import io
import os
import re
import sys
import threading
import time

# === 通达信路径（与 tdx_client 保持一致，可用环境变量覆盖） ===
TDX_HOME = os.environ.get("TDX_HOME", r"C:\new_tdx64")
TDX_PYPLUGINS = os.path.join(TDX_HOME, "PYPlugins")
TDX_EXE_NAME = os.environ.get("TDX_EXE_NAME", "TdxW.exe")
if not re.fullmatch(r"[\w.]+", TDX_EXE_NAME):
    raise ValueError("TDX_EXE_NAME 含非法字符（仅允许 [\\w.]+）: %r" % TDX_EXE_NAME)
_TDX_EXE = os.path.join(TDX_HOME, TDX_EXE_NAME)
_TDX_DLL = os.path.join(TDX_PYPLUGINS, "TPythClient.dll")

# 选股任务专用 run_mode —— 与看板(1)、用户手动策略(0)分开
DEFAULT_MODE = int(os.environ.get("SELECTION_TQ_MODE", "3"))
# init 失败时的备用槽位。
# **只能回退到空闲槽 mode=2**：mode=1 是看板的常驻槽，mode=0 是用户手动策略的槽。
# 原来这里是 (2, 3, 1) —— 选股任务 15:30 跑的时候看板正开着，
# 一旦回退到 1 就会把看板的连接顶掉，看板再回头去抢选股的槽，两边互相踩。
_FALLBACK_MODES = (2,)

# A股代码前缀白名单（过滤掉指数、基金等非个股）
_A_PREFIX = ("000", "001", "002", "003", "600", "601", "603", "605",
             "688", "689", "300", "301", "430", "830", "831", "832",
             "833", "834", "835", "836", "837", "838", "839", "870",
             "871", "872", "873", "874", "920")


class FormulaError(RuntimeError):
    """公式相关错误（公式不存在 / 调用失败 / 客户端没起来）"""


def _call_with_timeout(func, timeout, *args, **kwargs):
    """在守护线程里跑一次 TQ 调用，超时抛 TimeoutError。

    故意不 join 到死：tqcenter 内部超时是 600s，而且它失败时只 print 不抛异常。
    用线程包一层，才能把"单批卡住"变成一个上层能接住的异常。
    """
    box = {}

    def _runner():
        try:
            box["value"] = func(*args, **kwargs)
        except BaseException as e:   # noqa: BLE001 —— 要原样转交给调用方
            box["error"] = e

    t = threading.Thread(target=_runner, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        raise TimeoutError("TQ 调用超过 %.0fs 未返回" % timeout)
    if "error" in box:
        raise box["error"]
    return box.get("value")


def _setup_dll_path():
    """必须在 import tqcenter 之前设置 PATH，否则 LoadLibrary 失败。"""
    if sys.platform != "win32":
        return
    for d in (TDX_HOME, TDX_PYPLUGINS):
        if d not in os.environ.get("PATH", "").split(os.pathsep):
            os.environ["PATH"] = d + ";" + os.environ.get("PATH", "")
    try:
        os.add_dll_directory(TDX_HOME)
        os.add_dll_directory(TDX_PYPLUGINS)
    except (AttributeError, OSError):
        pass


def _import_tq():
    _setup_dll_path()
    try:
        import tqcenter
        from tqcenter import tq
    except ImportError:
        # 退化到 PYPlugins 目录下的副本
        if TDX_PYPLUGINS not in sys.path:
            sys.path.insert(0, TDX_PYPLUGINS)
        from tqcenter import tq
    return tq


def _is_hit(val):
    """公式返回值的输出列 == '1' 即命中。

    tqcenter 的返回值有两种形态：
        {'600519.SH': {'选股': ['1']}}      # dict（多列输出）
        {'600519.SH': ['1']}                # list（单列）
    """
    if isinstance(val, dict):
        # 优先用"选股"列 —— 通达信条件选股公式的标准输出列名
        for key in ("选股", "XG", "选股结果"):
            vals = val.get(key)
            if isinstance(vals, list) and vals:
                return str(vals[-1]) == "1"
        for vals in val.values():
            if isinstance(vals, list) and vals and str(vals[-1]) == "1":
                return True
        return False
    if isinstance(val, list):
        return bool(val) and str(val[-1]) == "1"
    return False


class TQFormulaRunner(object):
    """通达信公式选股执行器 —— 一次 init、多次调用、最后 close。

    用作上下文管理器，退出时保证归还槽位：

        with TQFormulaRunner() as r:
            hits = r.run("B1大叔版本")
    """

    def __init__(self, mode=DEFAULT_MODE, log=None):
        self.mode = mode
        self.log = log or (lambda m: None)
        self.tq = None
        self._closed = False
        self._stocks = None
        self._names = None
        self._probe_cache = {}

    # ---------- 生命周期 ----------
    def __enter__(self):
        self.open()
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def open(self):
        """建立 TQ 连接（占用一个 run_mode 槽位）。"""
        if self.tq is not None:
            return
        tq = _import_tq()
        orig_argv = list(sys.argv)
        last_err = None
        for mode in [self.mode] + [m for m in _FALLBACK_MODES if m != self.mode]:
            try:
                sys.argv = [orig_argv[0]] + ["--run_tdx", str(mode)]
                tq.initialize(_TDX_EXE, dll_path=_TDX_DLL)
                self.mode = mode
                self.tq = tq
                self.log("[TQ] 初始化成功 mode=%s run_id=%s"
                         % (getattr(tq, "run_mode", "?"), getattr(tq, "run_id", "?")))
                atexit.register(self.close)
                return
            except Exception as e:
                # init 失败的 mode **不能 close** —— 那种失败是"槽位被别人占着"，
                # 关它等于关掉别人的连接。
                last_err = e
                self.log("[TQ] mode=%s 初始化失败: %s" % (mode, e))
            finally:
                sys.argv = orig_argv
        raise FormulaError("TQ 初始化失败（通达信客户端是否在运行？）：%s" % last_err)

    def close(self):
        """关闭连接，把槽位还给通达信。幂等。"""
        if self.tq is None or self._closed:
            return
        self._closed = True
        try:
            self.tq.close()
            self.log("[TQ] 已关闭（槽位已归还）")
        except Exception as e:
            self.log("[TQ] 关闭异常: %s" % e)
        finally:
            self.tq = None

    # ---------- 基础数据 ----------
    def stock_list(self):
        """全市场沪深 A 股代码列表（带缓存）。"""
        if self._stocks is None:
            lst = self.tq.get_stock_list(market="沪深A股", list_type=0)
            if isinstance(lst, dict):
                lst = lst.get("List", [])
            out = []
            for s in lst:
                if not isinstance(s, str) or "." not in s:
                    continue
                if s.split(".")[0].startswith(_A_PREFIX):
                    out.append(s)
            self._stocks = out
        return self._stocks

    def stock_names(self):
        """代码 -> 名称（带缓存）。

        ⚠️ 实测：这版客户端里 `get_stock_list(market="SH", list_type=1)` 只回 1 条
        （上证指数），market 参数对 list_type=1 不起作用；
        要拿全量名称得用 market="沪深A股"。
        """
        if self._names is None:
            names = {}
            for market in ("沪深A股", "SH", "SZ", "BJ"):
                try:
                    lst = self.tq.get_stock_list(market=market, list_type=1)
                except Exception:
                    continue
                if isinstance(lst, dict):
                    lst = lst.get("List", [])
                if not isinstance(lst, list):
                    continue
                for item in lst:
                    if not isinstance(item, dict):
                        continue
                    code = item.get("Code") or item.get("code") or ""
                    name = item.get("Name") or item.get("name") or ""
                    if code:
                        names[code] = name
                if len(names) > 100:      # 已经拿到全量，不用再按市场试
                    break
            self._names = names
        return self._names

    def last_bar_date(self, sample_code="600519.SH", end_time=""):
        """取样本股日线的最后一根 K 线日期（YYYYMMDD），拿不到返回 ""。

        用来判断**通达信的日线更新到哪天了** —— 收盘后客户端是盘后才下日线的，
        15:30 跑选股很可能还停在 T-1。不校验的话会静默用旧数据选股。
        """
        try:
            data = self.tq.get_market_data(
                field_list=["Close"], stock_list=[sample_code], period="1d",
                end_time=end_time, count=3, dividend_type="front")
        except Exception:
            return ""
        if not data:
            return ""
        df = data.get("Close")
        if df is None or len(df) == 0:
            return ""
        try:
            return str(df.index[-1]).replace("-", "")[:8]
        except Exception:
            return ""

    # ---------- 公式 ----------
    def probe_formula(self, name, probe_stock="600519.SH"):
        """检查公式在客户端里是否存在。

        返回 (exists: bool, detail: str)。结果按公式名缓存（探测一次就够）。
        tqcenter 对"公式不存在"只 print 一行中文并返回 {}，不抛异常 ——
        所以这里捕获 stdout 来区分「公式不存在」和「公式存在但没信号」。
        """
        if name in self._probe_cache:
            return self._probe_cache[name]
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                self.tq.formula_set_data_info(
                    stock_code=probe_stock, stock_period="1d",
                    count=60, dividend_type=1)
                self.tq.formula_xg(formula_name=name, formula_arg="")
        except Exception as e:
            return False, "调用异常: %s" % e
        out = (buf.getvalue() or "").strip()
        if "调用通达信公式失败" in out:
            res = (False, out[:200])
        elif "设置通达信公式股票参数失败" in out:
            # 参数设置失败与公式名无关，不据此判定公式不存在
            res = (True, out[:200])
        else:
            res = (True, "")
        self._probe_cache[name] = res
        return res

    def run(self, formula_name, stock_list=None, end_time="", count=250,
            batch_size=100, deadline=None, progress=None, formula_arg="",
            batch_timeout=180.0):
        """跑选股公式，返回命中的股票代码列表。

        deadline      —— time.time() 时刻；超过就抛 TimeoutError（批与批之间检查）
        batch_timeout —— 单批 TQ 调用的硬超时（秒）
        progress      —— progress(done, total) 回调
        end_time      —— 公式的数据截止日（YYYYMMDD），留空表示客户端当前最新

        **调用失败 ≠ 今日无标的**：tqcenter 的 formula_process_mul_xg 在失败时
        只 print 一行「批量执行失败」然后 `return {}`，不抛异常。原来的实现
        对 `{}` 无感 → hits=[] → methods.py 返回 [] → run_selection 写成
        status="ok" note="今日无标的"。通达信没登录 / 客户端掉线 / 槽位被抢
        都会被伪装成"今天没有选股结果"，而且没有任何日志。现在空返回一律
        视为该批失败并抛 FormulaError，让上层走 status="error" + 回退上次成功结果。
        """
        if self.tq is None:
            raise FormulaError("TQ 未初始化")
        stocks = list(stock_list) if stock_list is not None else self.stock_list()
        if not stocks:
            raise FormulaError("取不到股票列表（通达信客户端异常？）")
        hits = []
        total = len(stocks)
        n_batches = (total + batch_size - 1) // batch_size
        failed_batches = 0
        for i in range(0, total, batch_size):
            if deadline and time.time() > deadline:
                raise TimeoutError("公式选股超时（已处理 %d/%d 只）" % (i, total))
            batch_no = i // batch_size + 1
            batch = stocks[i:i + batch_size]
            # 单批硬超时：tqcenter 内部是 600s，方法级 deadline 只在批与批之间
            # 检查，不包一层的话一批卡住能把整个计划任务拖到几小时。
            try:
                res = _call_with_timeout(
                    self.tq.formula_process_mul_xg, batch_timeout,
                    formula_name=formula_name,
                    formula_arg=formula_arg,
                    return_count=1,
                    return_date=False,
                    stock_list=batch,
                    stock_period="1d",
                    end_time=end_time,
                    count=count,
                    dividend_type=1,
                )
            except TimeoutError:
                raise FormulaError(
                    "第 %d/%d 批 TQ 调用超时（>%.0fs），中止 —— "
                    "不能把部分结果当成完整选股" % (batch_no, n_batches, batch_timeout))
            except FormulaError:
                raise
            except Exception as e:
                raise FormulaError(
                    "第 %d/%d 批 TQ 调用异常：%s" % (batch_no, n_batches, e))

            if not res:
                failed_batches += 1
                if progress:
                    progress(min(i + batch_size, total), total)
                continue
            err_id = res.get("ErrorId")
            if err_id not in (None, "", "0", 0):
                raise FormulaError(
                    "第 %d/%d 批 TQ 返回错误 ErrorId=%s" % (batch_no, n_batches, err_id))
            for code, val in res.items():
                if code == "ErrorId":
                    continue
                if _is_hit(val):
                    hits.append(code)
            if progress:
                progress(min(i + batch_size, total), total)

        if failed_batches:
            raise FormulaError(
                "%d/%d 批 TQ 调用返回空 —— 这是**调用失败**（客户端没登录 / 掉线 / "
                "槽位被占），不是「今日无标的」；本次结果已丢弃"
                % (failed_batches, n_batches))
        return hits
