#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""个股 → 所属行业 / 概念板块 映射。

**纯本地文件**：只读通达信客户端的本地缓存，不占 TQ 槽位、不联网、不 import tdx_client。
（看板最硬的约束是"通达信必须能用" —— 一份静态字典不该为它去碰 TQ。）

数据源（`<TDX_HOME>/T0002/hq_cache/`，随盘后下载刷新；mtime 变了才重读）：

| 文件 | 内容 | 格式 |
|---|---|---|
| `tdxhy.cfg` | 个股 → 行业 T 码 | `市场|代码|T码|||X码`（0=深 1=沪 2=京） |
| `tdxzs.cfg` | 板块表 | `名称|880xxx|类型|子类型|层级|T码`，类型 2 = 行业 |
| `infoharbor_block.dat` | 板块成分 | `#GN_名称,数量,880xxx,起始,截止,,` 段头 + `市场#代码,...` 成员行 |

**行业是两级树**：`tdxzs.cfg` 里类型 2 的行带层级（0=一级、1=二级）与 T 码，个股一律
挂在二级节点上（2026-12-19 实测 5673 只全部落在层级 1）。父节点 = T 码去掉末两位
（如 T010101 煤炭开采 → T0101 煤炭）；查不到就没有父节点（如 T1001 银行本身就是最细一级）。

**概念只取 `#GN_` 段**（269 个）。`#FG_`（风格/特征，如融资融券、高分红）与
`#ZS_`（指数）不是概念，不取。

一只票可以属于多个概念 —— **按成分股数量升序**返回：越小的板块越具体，排在前面的
信息量越大（"通达信88"这种大杂烩自然沉到后面）。前端只展示前几个，其余靠悬停看全。

用法：
    import sector_map
    sector_map.lookup("600519.SH")
    # {'industry': '白酒', 'industry_parent': '食品饮料', 'concepts': ['白酒概念', ...]}
    sector_map.stats()   # 数据是否可用 / 覆盖了多少 / 什么时候更新的
"""
import math
import os
import threading
import time

TDX_HOME = os.environ.get("TDX_HOME", r"C:\new_tdx64")
HQ_CACHE = os.path.join(TDX_HOME, "T0002", "hq_cache")
HY_FILE = os.path.join(HQ_CACHE, "tdxhy.cfg")            # 个股 → 行业 T 码
ZS_FILE = os.path.join(HQ_CACHE, "tdxzs.cfg")            # 板块表（类型 2 = 行业）
BLOCK_FILE = os.path.join(HQ_CACHE, "infoharbor_block.dat")  # 板块成分

_MKT_BY_SUFFIX = {"SZ": "0", "SH": "1", "BJ": "2"}

_lock = threading.Lock()
_cache = None   # {"sig": (mtime...), "industry": {...}, "stock_ind": {...}, "concepts": {...}, ...}


# ============================================================
# 代码归一
# ============================================================
def _market_of(code: str) -> str:
    """把各种写法的代码归一成通达信的 (市场数字, 6 位代码)。

    接受 `600519.SH` / `SH600519` / `600519` / `sz000001`。
    认不出来返回 ("", "")，调用方按"查不到"处理。
    """
    s = (code or "").strip().upper()
    if not s:
        return "", ""
    mkt = ""
    if "." in s:
        s, suf = s.rsplit(".", 1)
        mkt = _MKT_BY_SUFFIX.get(suf, "")
    elif len(s) == 8 and s[:2] in _MKT_BY_SUFFIX:
        mkt, s = _MKT_BY_SUFFIX[s[:2]], s[2:]
    if not (len(s) == 6 and s.isdigit()):
        return "", ""
    if not mkt:
        # 没带后缀就按代码段猜：6/5/9 沪、0/3/2 深、其余（4/8/92）京
        if s[0] in "659":
            mkt = "1"
        elif s[0] in "032":
            mkt = "0"
        else:
            mkt = "2"
    return mkt, s


# ============================================================
# 解析
# ============================================================
def _read_lines(path):
    with open(path, encoding="gbk", errors="replace") as f:
        return f.read().splitlines()


def _parse_industry():
    """返回 (行业树 {T码: (名称, 880xxx, 层级)}, 个股→T码 {(市场, 代码): T码})。"""
    tree = {}
    for line in _read_lines(ZS_FILE):
        p = line.split("|")
        if len(p) >= 6 and p[2] == "2" and p[5]:
            tree[p[5]] = (p[0], p[1], p[4])
    stock = {}
    for line in _read_lines(HY_FILE):
        p = line.split("|")
        if len(p) >= 3 and p[1] and p[2]:
            stock[(p[0], p[1])] = p[2]
    return tree, stock


def _parse_concepts():
    """返回 ({(市场, 代码): [概念名]}, {概念名: 成分股数})。只取 `#GN_` 段。"""
    members = {}
    sizes = {}
    cur = None
    for line in _read_lines(BLOCK_FILE):
        if line.startswith("#"):
            cur = None
            head = line[1:].split(",")
            tag = head[0]
            kind, _, name = tag.partition("_")
            if kind == "GN" and name:
                cur = name
                sizes.setdefault(cur, 0)
            continue
        if not cur:
            continue
        for tok in line.split(","):
            tok = tok.strip()
            if "#" not in tok:
                continue
            mkt, _, code = tok.partition("#")
            if not (mkt and code):
                continue
            lst = members.setdefault((mkt, code), [])
            if cur not in lst:
                lst.append(cur)
                sizes[cur] = sizes.get(cur, 0) + 1
    # 越小的板块越具体 → 排前面；同大小按名称（保证顺序稳定）
    for lst in members.values():
        lst.sort(key=lambda n: (sizes.get(n, 0), n))
    return members, sizes


def _sig():
    return tuple(os.path.getmtime(p) if os.path.exists(p) else None
                 for p in (ZS_FILE, HY_FILE, BLOCK_FILE))


def _load():
    """按 mtime 缓存地加载三份文件。任何一份读不到都**不抛异常** ——

    汇总页不能因为通达信缓存缺文件而整个打不开，查不到就留空。
    """
    global _cache
    try:
        sig = _sig()
    except OSError:
        sig = None
    c = _cache
    if c is not None and c["sig"] == sig:
        return c
    with _lock:
        c = _cache
        if c is not None and c["sig"] == sig:
            return c
        t0 = time.time()
        entry = {"sig": sig, "ok": False, "error": "", "tree": {}, "stock": {},
                 "concepts": {}, "sizes": {}, "updated": ""}
        try:
            tree, stock = _parse_industry()
            concepts, sizes = _parse_concepts()
            entry.update(ok=True, tree=tree, stock=stock, concepts=concepts, sizes=sizes)
            mts = [m for m in sig if m]
            if mts:
                entry["updated"] = time.strftime("%Y-%m-%d %H:%M", time.localtime(max(mts)))
        except Exception as e:   # 文件缺失 / 格式变了：降级成"查不到"，不炸页面
            entry["error"] = "%s: %s" % (type(e).__name__, e)
        entry["load_ms"] = int((time.time() - t0) * 1000)
        _cache = entry
        return entry


# ============================================================
# 对外接口
# ============================================================
def lookup(code: str) -> dict:
    """查一只票的行业与概念。

    返回 `{"industry", "industry_parent", "concepts"}`；查不到时行业为空串、概念为空列表
    （**永远返回这三个键**，调用方不用判 None）。
    """
    c = _load()
    mkt, num = _market_of(code)
    out = {"industry": "", "industry_parent": "", "concepts": []}
    if not num or not c["ok"]:
        return out
    tcode = c["stock"].get((mkt, num))
    if tcode:
        node = c["tree"].get(tcode)
        if node:
            out["industry"] = node[0]
            parent = c["tree"].get(tcode[:-2])
            if parent and parent[0] != node[0]:
                out["industry_parent"] = parent[0]
    out["concepts"] = list(c["concepts"].get((mkt, num), ()))
    return out


def lookup_many(codes) -> dict:
    """批量查：{原始代码: lookup 结果}。"""
    return {code: lookup(code) for code in codes}


def stats() -> dict:
    """数据可用性与覆盖情况（给 /api/select/summary 与冒烟测试看）。"""
    c = _load()
    return {
        "available": bool(c["ok"]),
        "error": c["error"],
        "industry_nodes": len(c["tree"]),
        "stock_count": len(c["stock"]),
        "concept_count": len(c["sizes"]),
        "concept_stocks": len(c["concepts"]),
        "updated": c["updated"],
        "source": HQ_CACHE,
    }


# ============================================================
# 概念 / 行业配色：同一名字同色、不同名字不同色
# ============================================================
# 为什么不让前端按名字哈希取色：8 位色值在"暗色明度带 + 避开红绿"的可用色域里只有几千个
# 格子，269 个概念按生日悖论必然撞色（实测纯哈希取色 269 个里撞 13 个）。
# 所以颜色由**全量板块表**统一分配：名字排序后按哈希落槽（线性探测，槽号互不相同），
# 槽号 → 颜色（黄金角等低差异序列铺开，相邻槽号的颜色差得远）。
# 同一张板块表下，同一个概念 / 行业永远是同一个颜色 —— 换日期、换排序、换页面都不变；
# 表增删时只影响探测链上的少数几个。
#
# 色相只走两段弧，**避开红与绿**（A 股红涨绿跌的语义色不参与分类色）。
# 明度/彩度按 dataviz 校验器的暗色模式口径：L∈[0.48,0.70]、C≥0.10、与卡片表面对比度 ≥3:1。
# ⚠️ 269 个概念 + 110 个行业 vs 人眼只能分辨二十来个色相：**色值保证各不相同，肉眼相近的必然有**。
#    文字才是准的，颜色只帮眼睛快速归拢。

_HUE_ARCS = ((40.0, 105.0), (170.0, 350.0))      # 暖（橙→琥珀→黄）与冷（青→蓝→紫→品红）
_HUE_SPAN = sum(b - a for a, b in _HUE_ARCS)      # 245°
# 明度顶格取 0.68（不是 0.70）：8 位取整后 0.70 会变成 0.700~0.701，被校验器判出明度带
_L_LEVELS = (0.54, 0.57, 0.60, 0.63, 0.66, 0.68)
_C_LEVELS = (0.11, 0.15, 0.19)        # 彩度拉得越开，肉眼能分辨的色值越多
_CHROMA_FLOOR = 0.10
_CONTRAST_FLOOR = 3.05               # 与卡片表面 #121722 的对比度（WCAG），留一点取整余量
_SURFACE_RGB = (0x12, 0x17, 0x22)
_SLOTS = 4096


def _contrast(rgb) -> float:
    """sRGB(0~1 float) 与卡片表面的 WCAG 对比度。"""
    def lum(c):
        c = min(1.0, max(0.0, c))
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
    y1 = 0.2126 * lum(rgb[0]) + 0.7152 * lum(rgb[1]) + 0.0722 * lum(rgb[2])
    y2 = 0.2126 * lum(_SURFACE_RGB[0] / 255.0) + 0.7152 * lum(_SURFACE_RGB[1] / 255.0) \
        + 0.0722 * lum(_SURFACE_RGB[2] / 255.0)
    return (y1 + 0.05) / (y2 + 0.05)


def _fnv1a(s: str) -> int:
    h = 2166136261
    for b in s.encode("utf-8"):
        h = ((h ^ b) * 16777619) & 0xFFFFFFFF
    return h


def _oklch_to_srgb(L: float, C: float, h_deg: float):
    """OKLCH → sRGB（0~1 的 float）。落出色域就**降彩度**（色相、明度不动）。

    返回 (r, g, b, 实际彩度)。
    """
    h = h_deg * math.pi / 180.0
    a, b = C * math.cos(h), C * math.sin(h)
    r = g = bl = 0.0
    for _ in range(80):
        l_ = L + 0.3963377774 * a + 0.2158037573 * b
        m_ = L - 0.1055613458 * a - 0.0638541728 * b
        s_ = L - 0.0894841775 * a - 1.2914855480 * b
        l, m, s = l_ ** 3, m_ ** 3, s_ ** 3
        r = 4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s
        g = -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s
        bl = -0.0041960863 * l - 0.7034186147 * m + 1.7076147010 * s
        if min(r, g, bl) >= -0.0005 and max(r, g, bl) <= 1.0005:
            break
        a *= 0.95
        b *= 0.95
    clamp = lambda v: min(1.0, max(0.0, v))
    enc = lambda c: 12.92 * c if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055
    return enc(clamp(r)), enc(clamp(g)), enc(clamp(bl)), (a * a + b * b) ** 0.5


def _slot_color(slot: int, shift: float = 0.0):
    """槽号 → (r, g, b)（0~1 float）。三个低差异序列分别铺色相 / 明度 / 彩度。"""
    pos = (slot * 0.6180339887498949 % 1.0) * _HUE_SPAN + shift
    pos %= _HUE_SPAN
    hue = 0.0
    for lo, hi in _HUE_ARCS:
        if pos < hi - lo:
            hue = lo + pos
            break
        pos -= hi - lo
    li = int((slot * 0.7548776662466927 % 1.0) * len(_L_LEVELS))
    ci = int((slot * 0.5698402909980532 % 1.0) * len(_C_LEVELS))
    r = g = b = 0.0
    for _ in range(len(_L_LEVELS)):
        r, g, b, c_eff = _oklch_to_srgb(_L_LEVELS[li], _C_LEVELS[ci], hue)
        if (c_eff >= _CHROMA_FLOOR and _contrast((r, g, b)) >= _CONTRAST_FLOOR) \
                or li >= len(_L_LEVELS) - 1:
            break
        li += 1          # 这个明度下彩度不够 / 对比度不够 → 提一档明度再试
    return r, g, b


def _assign_colors(names, used: dict) -> dict:
    """给一批名字各分配一个颜色：{名字: "#rrggbb"}，色值互不相同。

    `used` 是**共用**的已占用色值表（{色值: 名字}）—— 概念先分配、行业后分配，
    两张表之间也不会撞同一个色值。
    """
    colors, taken = {}, set()
    for name in sorted(set(names)):
        slot = _fnv1a(name) % _SLOTS
        while slot in taken:
            slot = (slot + 1) % _SLOTS
        taken.add(slot)
        k = 0
        while True:
            r, g, b = _slot_color(slot, shift=k * 0.6)   # 撞了色值就沿色相弧挪 0.6° 再试
            hx = "#%02x%02x%02x" % (round(r * 255), round(g * 255), round(b * 255))
            if hx not in used:
                break
            k += 1
        used[hx] = name
        colors[name] = hx
    return colors


def assign_colors(names, used=None) -> dict:
    """给一批名字各分配一个固定颜色：{名字: "#rrggbb"}，色值互不相同。

    同一组名字（不管顺序）永远得到同一张表 —— 同名同色、换日期不变。
    `used` 传入时与里面已占用的色值不重复（概念先分配、行业后分配就是这么用的）；
    不传就只在这批名字内部互不相同。**不读任何文件**，可以给任意名字用
    （资金流看板的东财板块也用它）。
    """
    return _assign_colors(names, used if used is not None else {})


def _ensure_colors(c):
    """概念 + 行业的颜色表，缓存在加载条目里（板块文件变了才重算）。

    固定顺序：先概念、后行业 —— 两张表共用一个色值池，互不撞色值；
    行业表变动不影响概念的颜色。
    """
    if "colors" in c:
        return
    used = {}
    c["colors"] = _assign_colors(c["sizes"].keys(), used)
    # 行业取**个股实际挂靠**的节点名（tdxhy.cfg 里出现过的 T 码）——
    # 含"本身就没有子节点"的行业（层级是 0 但个股直接挂在它上面）
    names = {c["tree"][t][0] for t in c["stock"].values() if t in c["tree"]}
    c["ind_colors"] = _assign_colors(names, used)


def concept_colors() -> dict:
    """{概念名: "#rrggbb"} —— 全量概念的颜色表。

    同一概念同色、不同概念不同色（色值保证不重复）。表随概念表缓存，
    概念表（`infoharbor_block.dat`）变了才重算。
    """
    c = _load()
    if not c["ok"]:
        return {}
    _ensure_colors(c)
    return c["colors"]


def industry_colors() -> dict:
    """{行业名: "#rrggbb"} —— 全量行业的颜色表（口径同 concept_colors）。

    同一行业同色、不同行业不同色，且与概念的颜色不撞同一个色值。
    表随行业树缓存（`tdxzs.cfg` / `tdxhy.cfg` 变了才重算）。
    """
    c = _load()
    if not c["ok"]:
        return {}
    _ensure_colors(c)
    return c["ind_colors"]


if __name__ == "__main__":
    import json
    print(json.dumps(stats(), ensure_ascii=False, indent=2))
    for demo in ("600519.SH", "000001.SZ", "300750.SZ", "920961.BJ", "999999.SH"):
        print(demo, json.dumps(lookup(demo), ensure_ascii=False))
    _colors = concept_colors()
    print("概念颜色: %d 个，%d 种不同色值" % (len(_colors), len(set(_colors.values()))))
    print("样例:", {k: _colors[k] for k in list(_colors)[:8]})
    _icolors = industry_colors()
    print("行业颜色: %d 个，%d 种不同色值，与概念撞色值 %d 个" % (
        len(_icolors), len(set(_icolors.values())),
        len(set(_icolors.values()) & set(_colors.values()))))
    print("样例:", {k: _icolors[k] for k in list(_icolors)[:8]})
