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


if __name__ == "__main__":
    import json
    print(json.dumps(stats(), ensure_ascii=False, indent=2))
    for demo in ("600519.SH", "000001.SZ", "300750.SZ", "920961.BJ", "999999.SH"):
        print(demo, json.dumps(lookup(demo), ensure_ascii=False))
