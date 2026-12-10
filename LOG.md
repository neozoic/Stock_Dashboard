---
title: "Stock_Dashboard 项目日志"
description: "A 股资金流实时看板："
type: reference
tags:
  - 记录
created: 2026-09-19
updated: 2026-10-05
related:
  []
---
# Stock_Dashboard 项目日志

> ⚠️ **本文是历史归档，不是现状。** 正文停在 2026-11-23，文件清单、接口数量、
> 环境变量数量等数字均已过时（§2 的文件大小、§4 的接口表、§8 的环境变量尤其）。
> **当前状态以 [README.md](README.md) 和 [CHANGELOG.md](CHANGELOG.md) 为准。**
> 本文只保留用于追溯"当初为什么这么改"。

> 最后更新：2026-09-07（正文里另有 2026-11-22 / 11-23 的追加记录）
> 接管来源：`C:\Users\openclaw\` 根目录散落的 Python 脚本 + 通达信数据源

---

## 1. 项目概述

A 股资金流实时看板：

- **数据源**：通达信 TdxQuant（主源 + run_id=槽位管理）+ akshare（同花顺接口兜底）
- **前端**：单文件 ECharts 5.4.3 单页应用 + 6 张对比表 + 5 张折线图
- **后端**：`http.server.HTTPServer` + 后台线程拉数 + 环形缓冲历史

### 三层架构

```
┌─────────────────┐    ┌────────────────────┐    ┌─────────────────────┐
│ 通达信 TdxQuant  │ →  │  看板后端 (8765)   │ →  │ 浏览器 dashboard.html│
│ akshare 兜底    │    │  LATEST 缓存         │    │ ECharts 折线图 + 表  │
└─────────────────┘    └────────────────────┘    └─────────────────────┘
                              │
                              ├── daily_snapshot_loop → daily_summaries (10 天环形)
                              ├── period_background_loop → 3/5/10 日排行 (10 分钟周期)
                              └── history 时序 (盘中/盘后累积)
```

---

## 2. 文件清单

| 文件 | 大小 | 作用 |
|---|---|---|
| `stock_dashboard.py` | ~50 KB | 主后端：HTTP 路由 + 后台拉数线程 + LATEST 缓存 |
| `tdx_client.py` | ~26 KB | 通达信 TdxQuant 封装，含 8s 超时（`_call_with_timeout`）|
| `alert_monitor.py` | ~24 KB | 实时异动监测器（涨停/跌停/大单/异动），GBK emoji 已替换 |
| `dashboard.html` | ~49 KB | 前端单文件：CSS + JS + 6 张对比表 + 5 张折线图 |
| `echarts.min.js` | 1 MB | ECharts 5.4.3 本地副本（离线可用，规避 CDN 受限）|
| `start_dashboard.bat` | <2 KB | UTF-8 + Python 自检 + 设置 TDX_HOME 的启动脚本 |
| `README.md` | <6 KB | 项目说明（四件套、Python 版本、启动命令）|
| `.env.example` | <1 KB | 环境变量示例 |
| `logs/` | — | stdout/stderr 日志目录 |
| `archive/stock_dashboard_tdx.py` | — | 旧版主程序（已停用，仅作历史参考）|

---

## 3. 关键代码改造（迁移中修复的问题）

| # | 问题 | 文件:行 | 修复 |
|---|---|---|---|
| 1 | `C:\new_tdx64` 硬编码 6 处 | `tdx_client.py:41-47` + `alert_monitor.py:318-319` | 改用 `TDX_HOME` / `TDX_EXE_NAME` 环境变量（默认 `C:\new_tdx64`）|
| 2 | Python 3.12 强校验 | `tdx_client.py:69-72` | 放宽到 3.11–3.13 区间 |
| 3 | GBK 编码崩溃（✅/❌/🚀/⏰）| `stock_dashboard.py:96, 745, 747` + `alert_monitor.py:79-83, 99, 640` | 替换为 `[OK]` / `[FAIL]` / `[UP]` 等 ASCII 标签 |
| 4 | 启动时 emoji GBK 报错导致 main() 整体退出 | `stock_dashboard.py` 整体 | `start_dashboard.bat` 强制 `PYTHONIOENCODING=utf-8 PYTHONUTF8=1` |
| 5 | 代理环境强制清空 | `stock_dashboard.py:27-30` | `if DASHBOARD_KEEP_PROXY != "1"` 包一层，opt-in 退出 |
| 6 | 端口 8765 硬编码 | `stock_dashboard.py:725` | `DASHBOARD_PORT` 环境变量 |
| 7 | 绑定 `0.0.0.0` 硬编码 | `stock_dashboard.py:763` | `DASHBOARD_BIND` 环境变量 |
| 8 | TdxQuant 调用 hang | `tdx_client.py` | `_call_with_timeout()` 包装 5 个阻塞调用（get_stock_list / get_sector_list / get_stock_list_in_sector / get_market_snapshot / get_more_info），`TDX_CALL_TIMEOUT` 默认 8 秒 |
| 9 | 飞书 webhook 未配置静默 | `alert_monitor.py:33` | 启动期 WARNING 提示 |
| 10 | `alert_monitor.detect()` `zaf - prev['zaf']` TypeError（TDX 字段类型不稳定）| `alert_monitor.py:208-218` | `float()` 转换 + try/except |
| 11 | 趋势图 X 轴 `[nan, value]` | `dashboard.html` `hhmmssToMin` | `parts[0]\|\|0, parts[1]\|\|0, parts[2]\|\|0` 兼容 HH:MM 与 HH:MM:SS |
| 12 | 趋势图容器无高度 | `dashboard.html` | `<div style="width:100%;height:280px">` 显式 |
| 13 | `/echarts.min.js` 404 | `stock_dashboard.py` `do_GET` | 同目录白名单路由（`.js/.css/.html/.png/.ico`），路径穿越过滤 |
| 14 | 折线图左上角元素堆叠 | `dashboard.html` `renderDailyTopChart` | 删除 `graphic.elements` 绝对定位，改为 series `markPoint` |
| 15 | 图例堆在标题区 | `dashboard.html` | legend `orient:"vertical", right:10` 移右侧 + `type:"scroll"` |
| 16 | 行业/概念流出与流入行数不齐 | demo 数据 | 流出补到 10/15 |
| 17 | LATEST 被 fetch_once 拉到空 snapshot 时擦掉 | `stock_dashboard.py:991` | `has_data` 守卫：空 snapshot 不覆盖 |
| 18 | fetch_once 即使空 snapshot 也污染 history | `stock_dashboard.py:956` | history 追加也加 `has_data` 守卫 |
| 19 | 休市时段前端显示空表 | `dashboard.html` `fetchData()` | 实时数据空 → fetch `/api/data/latest` 取最近一日 |
| 20 | HTTPServer 单线程阻塞 | `stock_dashboard.py` `main()` | 改 `ThreadingHTTPServer`（socketserver.ThreadingMixIn + daemon_threads=True）|
| 21 | handler 同步锁 + json.dumps + wfile.write 三合一 | `stock_dashboard.py` `_serve_*` | 锁内只读快照，序列化 + 网络写出走统一 `_send_json_response()`，断连用 try/except |
| 22 | 后台线程 daemon=true 资源不清理 | `stock_dashboard.py` `main()` | 改 `daemon=False` + `stop_event` + 优雅退出 join |
| 23 | fetch_once 无总超时 watchdog | `stock_dashboard.py` `background_loop` | 用 `_call_with_timeout(fetch_once, timeout=interval-5)` 包整轮 |
| 24 | history series key 无上限 | `stock_dashboard.py` push_series | 加 `MAX_SERIES_KEYS=500` + 长期 None series 淘汰 + 用 `del` 裁剪避免 O(N) |
| 25 | path traversal 返 HTML 404 | `stock_dashboard.py` `do_GET` | 改 `_send_json_response(400, ...)` |
| 26 | window resize 无节流 | `dashboard.html` | rAF 节流 + `chart.resize({silent:true})` |
| 27 | handler 响应无 try/except | `stock_dashboard.py` `_send_json_response` | 包 BrokenPipeError / ConnectionResetError / OSError |
| 28 | `fetch_once` 函数过长、history 与 LATEST 双锁 | | 拆 `_fetch_via_tdx` / `_fetch_via_akshare_fallback` / `_compose_snapshot` / `_commit_snapshot_and_history` 四段，主函数 30 行内 |
| 29 | 错误拼接重复 `' | xxx: ...'` | `stock_dashboard.py` `_accumulate_error()` | 抽公共函数 + `_classify_error()` 给异常贴 NETWORK/TIMEOUT/AUTH/SCHEMA 标签 |
| 30 | ECharts 每 10s 全量重建 series | `dashboard.html` `_setChartOption()` |首次 notMerge=true 建模，后续 merge 模式只刷数据 |
| 31 | history series 与 LATEST 双锁更新可能撕裂 | `stock_dashboard.py` `_commit_snapshot_and_history()` | 单 DATA_LOCK 内一次性 history + LATEST 提交 |
| 32 | magic number 散落（20/15/8/5/600/240...）| `stock_dashboard.py` `DEFAULT_FETCH_*_TOP_N` 常量 | fetch_once 内显式使用常量名 |
| 33 | watchdog 仍指向旧路径 `C:\Users\openclaw\stock_dashboard_tdx.py`（已删除）| `.hermes/scripts/dashboard_watchdog.py:19` 与 `.hermes/skills/productivity/stock-dashboard-frontend/scripts/dashboard_watchdog.py` | ✅ 2026-09-05 已解决：权威版重写为 `tools/dashboard_watchdog.py`（路径自定位、env 对齐 start_dashboard.bat），两份 `.hermes` 副本改为 thin wrapper 转发调用，hermes cron 注册无需变更 |
| 34 | `stock_flow_push_tdx.py` 仍用 `datetime.now()` 本地时间 | `C:\Users\openclaw\stock_flow_push_tdx.py`（不在本看板范围）| ✅ 2026-09-05 已解决：已从 `stock_flow_push.py` 复制 `BJ_TZ` + `bj_now()`，3 处 `datetime.now()` 全部替换 |

---

## 16. 安全审查清单（公网部署前必做）

按 P3-4，部署到公网/共享网络前需逐项核验：

| # | 项目 | 现状 | 缓解 |
|---|---|---|---|
| 1 | 默认绑定 `0.0.0.0` 暴露公网 | ✅ 2026-11-22 已修：`stock_dashboard.py` 默认已是 `127.0.0.1`；watchdog 仍显式设 `0.0.0.0`（用户拍板：Parallels NAT 私有网络，需局域网访问） | 已配可选 Bearer token；如需收紧改 `DASHBOARD_BIND=127.0.0.1` |
| 2 | 无访问控制 / 鉴权 | ✅ 2026-11-22 已加**可选** Bearer token（`DASHBOARD_TOKEN`，默认关闭不打断现有调用）；同时把 `Access-Control-Allow-Origin: *` 收敛为默认不发（需跨域时配 `DASHBOARD_CORS_ORIGIN`） | 启用方式：设 `DASHBOARD_TOKEN` 环境变量 |
| 3 | 静态文件白名单路由 | ✅ 2026-11-22 已加 ETag/304（HTML 用 no-store，其余 no-cache + ETag）；并修掉"路由未剥离 query string"（`/api/data?t=1` 曾 404）与"缺失文件断连无响应"两个缺陷 | 已完成 |
| 4 | 路径穿越 | `do_GET` else 分支已检查 `.. / / / \\` | ✅ 已防御 |
| 5 | subprocess / eval / exec | 全代码无 `subprocess.Popen(shell=True)` 用户输入拼接、无 `eval/exec` | ✅ 已审计 |
| 6 | 日志泄漏敏感数据 | stderr 走 `logs/`；无 token/webhook URL 写日志 | ✅ 安全 |
| 7 | 飞书 webhook URL 泄漏 | `STOCK_FLOW_FEISHU_WEBHOOK` 仅在 `alert_monitor.py` 用，不写日志 | ✅ 安全 |
| 8 | akshare SSRF | 仅访问官方公开数据源；URL 不可被外部输入控制 | ✅ 安全 |
| 9 | HTTP 路径注入 | 路径仅在 `do_GET` 静态文件路由使用，无 shell 拼接 | ✅ 安全 |
| 10 | 端口冲突 | ~~启动时未检测占用~~ ✅ 2026-09-05 已解决 | `main()` 启动前 `_is_port_in_use()` 自检，占用时打印清理命令并 exit 2 |

> 本节仅为**自检清单**，未跑实际渗透测试。公网部署前建议用 `bandit` / `safety` 等工具扫一遍 `stock_dashboard.py / tdx_client.py / alert_monitor.py`。

---

## 4. HTTP 接口

| 路径 | 方法 | 返回 | 缓存 |
|---|---|---|---|
| `/` | GET | `index.html`（**一级导航页**）| no-store |
| `/fund` | GET | `dashboard.html`（**二级：A 股资金流实时看板**）| no-store |
| `/select` | GET | `select.html`（**二级：综合选股**，含开盘倒计时）| no-store |
| `/api/health` | GET | `{tdx_client_available, akshare_available, current_source, last_timestamp, last_error, tdx_health}` | no-store |
| `/api/data` | GET | `{timestamp, is_trading, stock_top/bottom, industry_top/bottom, concept_top/bottom, market_net, source}` | no-store |
| `/api/history` | GET | 全量 history 时序（开发用）| no-store |
| `/api/trend` | GET | `{timestamps, stock, industry, concept, market, names: {stock,industry,concept}, market_net}` | no-store |
| `/api/alerts` | GET | 异动监测状态 | no-store |
| `/api/data/period_compare` | GET | 1d/3d/5d/10d 累计流入流出（akshare 兜底）| no-store |
| `/api/data/daily_top?n=6` | GET | 最近 N 个交易日完整快照（含 industry/concept）| no-store |
| `/api/data/latest` | GET | 最近一日完整 snapshot（休市兜底）| no-store |
| `/api/minute?code=600519.SH&period=1m&count=N` | GET | 单股/板块 K线分时（tq.get_market_data，读本地已下载数据；TDX 不可用 503，无数据 200 空数组）| no-store |
| `/api/indicator?code=600519.SH&formula=KDJ&arg=9,3,3` | GET | 内置公式指标（tq.formula_zb；formula 白名单 MA/KDJ/MACD/BOLL/VOL/RSI/WR/DMA/ASI，白名单外 400，TDX 不可用 503）| no-store |
| `/<file>` | GET | 同目录白名单静态文件（`.js/.css/.html/.json/.png/.svg/.ico`）| no-store |
| `<其余路径>` | — | 404 | — |

---

## 5. 后台线程清单

| 线程 | 间隔 | 作用 | 启动 |
|---|---|---|---|
| `background_loop` | 180s | 主拉数：TDX 资金流 + akshare 兜底；写 LATEST + history | `main()` 中启动 |
| `period_background_loop` | 600s | 拉 akshare 3/5/10 日排行 | `main()` 中启动 |
| `daily_snapshot_loop` | 60s | 每日 15:30 后保存完整 snapshot 到 `LATEST["daily_summaries"]`（含 industry/concept）| `main()` 中启动 |
| `alert_monitor._scan_loop` | 60s | 全市场异动扫描（仅 alert_monitor 模块）| alert_monitor 内启动 |

---

## 6. 数据流时序

```
T+0 (启动)
  LATEST = {} （空）
  fetch_once 第一次跑
    → TDX 资金流（盘后全0）
    → akshare 兜底（通常失败）
    → snapshot 全空 → has_data=False → 不写 LATEST（保留空）
    → history 也不追加
  LATEST 仍为空，前端表格显示 "无数据"

T+30s 第二次 fetch_once
  → 继续空（盘后无数据）

第二日 9:30-11:30 / 13:00-15:00 (盘中)
  → fetch_once 拉到真实数据 → LATEST 填满
  → history 累积每日多个时间点
  → 前端表格实时更新

第二日 15:30 后
  → daily_snapshot_loop 触发 → 保存当日 LATEST 到 daily_summaries["YYYY-MM-DD"]
  → 包含 stock_top/bottom + industry_top/bottom + concept_top/bottom

第三日起
  → 盘后 LATEST 实时为空（snapshot 已被覆盖）
  → 但 daily_summaries 已累积，可从 daily_top?n=1 取最近一日
```

---

## 7. 依赖

### 外部依赖

| 依赖 | 来源 | 用途 |
|---|---|---|
| Python | 3.11 / 3.12 / 3.13 | 运行时 |
| 通达信 TdxQuant | `C:\new_tdx64\`（可改 `TDX_HOME`）| TQ 行情接口 |
| `tqcenter` Python 绑定 | 通达信客户端自带的 Python 模块 | TdxQuant 调用入口 |
| `akshare` | pip | 同花顺数据接口兜底 |
| `psutil` | pip | 进程检查（可选）|
| ECharts 5.4.3 | jsdelivr CDN（已本地化为 `echarts.min.js`）| 前端图表 |
| Python 标准库 | — | `http.server`、`threading`、`json`、`datetime`、`urllib.parse` |

### 安装命令

```bash
pip install akshare psutil
# 通达信客户端自带 tqcenter，无需额外安装（但需安装到对应 Python 版本）
```

---

## 8. 环境变量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `TDX_HOME` | `C:\new_tdx64` | 通达信客户端安装路径 |
| `TDX_EXE_NAME` | `TdxW.exe` | 通达信客户端进程名 |
| `TDX_CALL_TIMEOUT` | `8` | TdxQuant 单次调用超时（秒）|
| `DASHBOARD_PORT` | `8765` | 看板 HTTP 端口 |
| `DASHBOARD_BIND` | `0.0.0.0` | 绑定地址（容器化可改 `127.0.0.1`）|
| `DASHBOARD_KEEP_PROXY` | `0` | `1`=保留系统代理；默认清掉 |
| `STOCK_FLOW_FEISHU_WEBHOOK` | （空）| 飞书机器人 webhook；不填则异动仅 stdout |
| `TDX_SEND_WARN` | `1` | 异动信号回推通达信 TQ 策略信号窗口（tq.send_warn）；`0`=关闭 |

---

## 9. 启动 / 重启 / 停止

### 启动（推荐）

```batch
cd C:\Mac\Home\Desktop\win_WorkSpace_ClaudeCode\Stock_Dashboard
start_dashboard.bat
```

### 直接启动

```batch
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1
python stock_dashboard.py
```

### 停止

```powershell
Get-NetTCPConnection -LocalPort 8765 -State Listen | ForEach-Object { Stop-Process -Id $_.OwningProcess -Force }
Get-Process | Where-Object { $_.ProcessName -eq 'python' } | Stop-Process -Force
```

### 查看实时日志

```powershell
Get-Content C:\Mac\Home\Desktop\win_WorkSpace_ClaudeCode\Stock_Dashboard\logs\dashboard.stdout.log -Wait
Get-Content C:\Mac\Home\Desktop\win_WorkSpace_ClaudeCode\Stock_Dashboard\logs\dashboard.stderr.log -Wait
```

---

## 10. 验证清单（启动后必跑）

```powershell
# 1. 进程在跑
Get-Process | Where-Object { $_.ProcessName -eq 'python' }

# 2. 端口在听
Get-NetTCPConnection -LocalPort 8765 -State Listen

# 3. 健康检查
(Invoke-WebRequest -Uri http://127.0.0.1:8765/api/health -UseBasicParsing).Content
# {"tdx_client_available": true, "akshare_available": true, "current_source": "tdx", "tdx_health": "ok"}

# 4. 数据接口
(Invoke-WebRequest -Uri http://127.0.0.1:8765/api/data -UseBasicParsing).Content
# 盘中应有非空 stock_top；盘后/未拉数时空

# 5. 趋势接口
(Invoke-WebRequest -Uri http://127.0.0.1:8765/api/trend -UseBasicParsing).Content

# 6. 浏览器
Start-Process 'http://localhost:8765/'
```

---

## 11. 问题排查指南

### Q1: 看板打开表格全部 "无数据"

**A:** 拉数周期未跑过，或 fetch_once 拉到全空。
- 检查 `logs/dashboard.stderr.log` 最后 20 行，看 `[bg] fetching` / `[bg-period] 3d done in` / `[bg-snapshot]` 等日志
- 盘中：TDX 资金流应非空；非盘中：可能只有 `current_source=mixed(tdx+akshare)` 部分有数据
- 盘后且历史未保存：浏览器顶部应显示 `⏸ 当前为非交易时段，显示最近 1 日数据`；若无此提示且仍空，检查 `/api/data/latest` 是否返回

### Q2: 启动失败 / 端口已被占用

**A:** 残留进程占用 8765。
```powershell
Get-NetTCPConnection -LocalPort 8765 -State Listen | ForEach-Object { Stop-Process -Id $_.OwningProcess -Force }
```
再重启 `start_dashboard.bat`。

### Q3: TdxQuant 初始化失败（`return ID 小于 0`）

**A:** 通达信客户端未启用 TQ 量化模块。
1. 打开通达信客户端，登录行情账号
2. 顶部菜单「设置」→「量化」勾选启用
3. 重启客户端后再启动看板

### Q4: 趋势图无折线

**A:**
- 数据问题：`/api/trend` 应返回 `timestamps` 数组 + `industry/stock/concept/market` 字典
- 容器问题：检查 `trend-stock` 等 div 是否有显式高度
- NaN 问题：检查 timestamps 是否都是 HH:MM 或 HH:MM:SS 格式（不能混用）
- ECharts 版本：本地 `echarts.min.js` 是 5.4.3；若被替换为旧版可能不支持新 API

### Q5: 折线图"近 6 个交易日"折线全 0 或显示"尚无数据"

**A:** `LATEST["daily_summaries"]` 为空（首次启动 6 个交易日内）。
- 项目刚迁移：等 6 天自动累积；或调用 `daily_snapshot_loop` 立即保存一次（手动触发）
- 检查 stderr：`[daily-snapshot] 已保存 YYYY-MM-DD` 日志是否存在

### Q6: 飞书推送没收到

**A:** `STOCK_FLOW_FEISHU_WEBHOOK` 环境变量未设或 webhook URL 失效。
- stderr 启动期会 WARNING："飞书 Webhook 未配置..."
- 设环境变量后重启：异动会立即通过 webhook 推送

### Q7: ECharts CDN 加载失败（出现 `echarts is not defined`）

**A:** 检查 `<script src="./echarts.min.js">` 是否能被服务：访问 `http://localhost:8765/echarts.min.js` 应返回 1024 KB 文件。若 404，说明 `do_GET` 静态文件白名单未启用。

### Q8: 字符乱码

**A:** 中文显示是 `???` 或 `锟斤拷`：
- 检查 stdout/stderr：PowerShell 默认 GBK
- 启动时已设 `PYTHONIOENCODING=utf-8 PYTHONUTF8=1`
- HTML 头部 `<meta charset="UTF-8">` 已设

---

## 12. 与更大项目集成的指引

### 嵌入到主项目的方案

#### 方案 A：作为独立 HTTP 服务（推荐）

主项目通过 HTTP 调用本看板接口，纳入自己的网关：

```python
# 主项目调用示例
import httpx
async def get_a_stock_fund_flow():
    async with httpx.AsyncClient() as c:
        r = await c.get("http://localhost:8765/api/data")
        return r.json()
```

#### 方案 B：作为子进程

主项目启动本看板作为子进程，通过端口暴露数据：

```python
subprocess.Popen(["start_dashboard.bat"], cwd=stock_dashboard_dir)
```

#### 方案 C：内联嵌入

直接把 `stock_dashboard.py` 中的 `LATEST` 数据结构、后台线程、HTTP handler 抽成独立模块，import 到主项目。

### 集成时需注意

1. **端口冲突**：主项目若占用 8765 需改 `DASHBOARD_PORT`
2. **时区**：所有时间戳用 `bj_now_naive()`（北京时间），不要用 `datetime.now()`
3. **线程安全**：读写 `LATEST` 必须持 `DATA_LOCK` 或 `FETCH_LOCK`
4. **依赖安装**：主项目 environment 需装 `akshare`；通达信 tqcenter 仅在 Windows + 通达信客户端环境可用
5. **dogpile effect**：如果主项目自身频繁调用 `/api/data`，建议前端缓存 30s（看板前端已设 `cache: "no-store"`，按需调整）

### 提取核心数据模块的最小代码骨架

```python
# 仅取 LATEST 缓存 + 后台拉数（去掉 HTTP 层）：
from stock_dashboard import LATEST, background_loop, DATA_LOCK

# 在自己的线程里跑
threading.Thread(target=background_loop, args=(180,), daemon=True).start()

# 读 LATEST
with DATA_LOCK:
    data = dict(LATEST)
```

### 提取静态前端

`dashboard.html` + `echarts.min.js` 可独立部署到任何静态服务器（nginx / GitHub Pages），只要配置 API 反向代理到 `localhost:8765`。

---

## 13. 已知遗留问题

| 问题 | 影响 | 解决方案 |
|---|---|---|
| ~~watchdog 路径漂移~~ ✅ 2026-09-05 已解决 | 旧副本守护已归档脚本 | 权威版重写为 `tools/dashboard_watchdog.py`（路径自定位）；`.hermes` 两份副本改为 thin wrapper 转发调用 |
| 实时拉数 BASEHTTPR equestHandler 同步阻塞 | 慢请求会阻塞其他请求 30s+ | 已改 ThreadingHTTPServer（2026-08-09）；如需更高并发可再切 aiohttp / FastAPI |
| ~~`industry/concept` 历史只有累计值~~ ✅ 前端已接入 | 趋势图是当日累积曲线，不能看盘中分时占比 | 已提供 `GET /api/minute`（tq.get_market_data 分钟线封装，tdx_client.get_minute_bars），dashboard.html 分钟线查询面板已接入 |
| 日内累积曲线 vs 当日截面对比 | T-5..T 折线图是每只股的净额，趋势图是行业/概念累计（不同语义）| 在前端 UI 区分命名 + hover 说明 |
| ~~`fetch_once` 仍可能 hang~~ ✅ 2026-09-05 已解决 | 单次 hang 会持续到下次 init | `background_loop` 已加连续超时计数：超时后下一轮前 `init(force=True)` 强制重连（init 本身包 30s 超时）|
| ~~看板挂了没人拉起~~ ✅ 2026-11-22 已解决 | 进程被杀/崩溃后服务一直停着 | `tools/dashboard_watchdog.py` 升级为 keepalive，由计划任务每 5 分钟调用；自动拉通达信+自动登录+拉看板 |
| ~~通达信每次启动都要人工点登录~~ ✅ 2026-11-22 已解决 | 客户端停在登录框 → TQ 不可用 → 看板只能走 akshare 兜底 | 新增 `tools/tdx_login.py`，用 `WM_COMMAND` 触发登录对话框默认按钮（`BM_CLICK` 对皮肤自绘的隐藏按钮无效） |
| ~~看板进程内 TQ 状态"毒化"~~ ✅ 2026-11-22 已缓解 | 进程在 TQ 未就绪时启动后，`tq.initialize` 永远失败，只能重启进程 | keepalive 拉看板前先用独立子进程探 TQ 就绪；仍失败则打标记，下一轮 TQ 就绪时重启看板 |
| ~~日志轮转在 Windows 上把文件撑成巨大空洞~~ ✅ 2026-11-22 已解决 | `os.truncate` 截断被看板持有的文件后，写入方偏移量不回退，下次写入在文件头补出 2.86MB 的 NUL 空洞（stderr 2.9MB 里 2.86MB 是空洞，grep 认成二进制） | 业务日志改由看板自己的 `RotatingFileHandler` 写 `logs/dashboard.log`（先 close 再 rename，Windows 上可行且无空洞）；keepalive 的 `rotate_logs` 不再退化成截断，改名失败只告警 |
| ~~非交易时段仍在全市场扫描~~ ✅ 2026-11-22 已解决 | 周末/收盘后兜底线程每 60 秒扫 5000+ 只，把收盘时的同一批涨跌停反复推一遍（单日近 900 条重复异动），每轮约 5000 次 TQ 调用 | `alert_monitor.in_trading_hours()`（北京时间，与看板一致）作为闸门：非交易时段跳过兜底扫描与推送线程处理，开盘后自动恢复 |
| ~~重启限流会把看板永久挡在门外~~ ✅ 2026-11-22 已解决 | 限流只看"1 小时内重启次数"，早上恢复过的 3 次一直占着预算；看板稳定运行半小时后被正常杀进程，keepalive 拒绝拉起 → 看板停机 | 改为两级限流：15 分钟窗口内最多 3 次（挡住崩溃循环）+ 1 小时内最多 10 次（防缓慢抖动） |
| ~~TQ 连接每 300s 强制重连把通达信客户端搞崩~~ ✅ 2026-11-22 已解决 | `init(force=True)` 对活跃连接连续 CloseConnect → 通达信客户端写回共享内存时命中失效句柄 → TdxW.exe 访问冲突崩溃（实测 Event ID 1000 / 0xc0000005） | 取消周期性强制重连（改为按需重建）、重建前等在途调用归零、每个连接只 CloseConnect 一次；客户端崩溃归零 | 
| ~~`/api/health` 实时调 TQ 造成重启风暴~~ ✅ 2026-11-22 已解决 | 健康检查带 3s 超时调 TQ，全市场扫描期间必然超时 → 误报 `tdx_health=fail` → keepalive 连续 3 次后重启看板 | 改为只读 `TDX_HEALTH` 缓存（ok/fail/busy/idle/unknown），keepalive 只把 `fail` 当故障 | 
| ~~`close()` 被 `_initialized` 门控导致 TQ 槽位永不归还~~ ✅ 2026-11-22 已解决 | 超时路径把 `_initialized` 置 False 后，`close()` 空转 → 真实连接一直占着 mode 槽位，4 个烧光 TQ 再也起不来 | `close()` 无条件真实关闭 + 拿锁带超时；`os._exit` 前先 close | 
| ~~两个 5 分钟调度器同时驱动 keepalive~~ ✅ 2026-11-22 已解决 | Windows 计划任务 + hermes cron 各跑一份，双倍消耗限流预算、共同落进看板启动空窗 | 停用 hermes cron（保留计划任务）+ 新增看板"启动中"标记 + 文件锁互斥 | 
| ~~休市时趋势图"有坐标轴无曲线"~~ ✅ 2026-11-22 已解决 | X 轴是固定交易分钟刻度 [0,270]，而时间戳是拉数时刻墙钟时间（休市时 23:08 → 728），点全在轴域外被裁掉；另外下午段映射用 m-90 整体错 30 分钟 | `toTradingMin` 出域返回 null 并修正下午偏移（13:00→150、15:00→270）；后端非交易时段不写 history；前端显示"休市 / 非交易时段"空状态 | 
| ~~告警链路大面积静默失效~~ ✅ 2026-11-22 已解决 | `send_warn` 缺 `volum_list` 每次必失败；`get_more_info_batch` 根本不存在；扫描游标不轮转导致后一半代码永远扫不到；TQ 重连后订阅丢失不重建；不判法定节假日 | 补 volum_list、改用 `batch_get_more_info`、扫描游标轮转、按连接世代自动重订阅、接 akshare 交易日历 | 
| ~~查询串导致 API 404 / 缺失文件断连~~ ✅ 2026-11-22 已解决 | `/api/data?t=1` → 404；`/favicon.ico` → 一个响应都不发直接断连 | 路由前 `urlsplit(self.path).path`；`FileNotFoundError` 排在 `OSError` 之前 | 
| ~~分时图画的是 7 个月前的老曲线~~ ✅ 2026-12-10 已解决 | 通达信客户端的分钟数据下载停更：`minline/*.lc1`（1分钟）停在 2026-04-28、`fzline/*.lc5`（5分钟）停在 2026-03-27，而 `lday/*.day` 正常 ⇒ 分时图曲线陈旧，且 5m/15m/30m/1h 连一根都没有（实测全 0 根）。根因在通达信本地文件，不在看板代码 —— TQ 的分钟数据完全由本地 lc1 支撑（实测：lc1 改名 → `/api/minute` 立刻 count=0，无服务器兜底） | 新增 `minute_source.py`：日内周期（1m/5m/15m/30m/1h）改走外部 API（新浪 raw → 腾讯 raw → 通达信陈旧兜底），**日K及以上仍走通达信**；响应新增 `source`/`stale`/`stale_until`/`note`，前端加数据源徽标，降级到陈旧数据时打琥珀色 ⚠ 标注。详见 CHANGELOG 0.7.0 | 
| ~~0AMV 收盘涨跌幅与指南针对不上~~ ✅ 2026-12-10 已解决 | 15:15 推送 +1.18%，指南针收盘 +1.19%。三层根因：① 精确收盘在 `Temp\Z_SK0AMV__.cde` 的末点（与 day.vdat 日线收盘位位相同，2026-08-27 实测都是 191409.0），而 fde 只到 14:58:59（差 0.01pp）；② cde **只在客户端退出时写入**，而取数脚本用 `taskkill /F` 强杀 → cde 停在 2026-08-27；③ **指南针不会自动刷新已打开视图的分时** —— 实测 fde 末点冻在 14:37:59 达 42 分钟 ⇒ 收盘推送推的是 40 分钟前的值（14:45 的盘中推送同样陈旧） | `refresh_0amv.py` 新增 `stop_compass_graceful()`（WM_CLOSE → 点「退出(&Y)」，⚠️ 必须用 `PostMessage(BM_CLICK)`，`SendMessage` 实测卡住 60 秒）；`intraday_0amv.py` 收尾改优雅退出 + 每 5 分钟强制重开视图刷新 fde；`oamv_push.py` 的 `resolve_today_close()` 把 cde 提到最优先级（并要求末点 >= 14:59）；`.env` 的 `OAMV_FETCH_END_AT` 15:20 → 15:08（必须早于 15:15 推送）。详见 CHANGELOG 0.7.1 | 
| ~~0AMV 每日任务时间只测一次、钉死~~ ✅ 2026-12-10 已解决 | 服务端当日日线实际在**北京 16:00~16:30** 才算出（2026-12-10 实测首次可用 16:22:21），而任务定在 15:30 ⇒ 每天流程全跑成功但拿的是**昨天**的数据（白跑一轮）。原设计是「一次测量 → 调时一次 → 标记存在就跳过 + 调整任务自注销」，出数时间漂移了也不跟 | 改成**每天重测并校准**（用户拍板）：探测的 `first_hit` 按天记录（+60 天历史看漂移）、只在「今天已测到」时跳过；调时要求「今天的测量」才应用、同一份测量不重复应用、**不再自注销**、目标时间已过则**钳位到 now+2 分钟**；自愈脚本不再自注销，每天 14:30 重新拉起探测。任务时间由 15:30 校准到 **16:55**（+30 分钟缓冲），兜底 21:30。详见 compass_0amv CHANGELOG | 
| ~~外部分钟源可能被系统代理悄悄接管~~ ✅ 2026-12-10 已解决 | `urllib.request.getproxies()` 在 Windows 上不只读环境变量，还读注册表 `HKCU\...\Internet Settings` 的 `ProxyEnable`/`ProxyServer`。本机 `ProxyEnable=0`（关着）但 `ProxyServer=127.0.0.1:7890` **还留着** ⇒ 一旦打开 Clash 且代理进程没起，新浪/腾讯取数全被拒 ⇒ 分分钟数据全断 ⇒ **悄悄回落成 2026-04-28 的通达信陈旧数据**，而看板上仍标着「外部 API」，几乎排查不出来 | `minute_source._http_json` 改为**直连优先、代理兜底**：先 `build_opener(ProxyHandler({}))`，失败才回退默认 opener。与自动升级脚本同一条纪律：**显式直连优先**，不让系统代理开关悄悄接管取数路径。验证：设 `HTTPS_PROXY=http://127.0.0.1:9` 再跑仍取到数据 ⇒ 确认绕过代理。详见 CHANGELOG 0.7.2 | 

| ~~通达信自定义公式与图表 K 线复权口径不一致~~ ✅ 2026-12-11 已解决 | `get_custom_indicator` 默认 `dividend_type=1`（前复权），而图表 K 线走 `get_minute_bars`（**不复权**）⇒ 窗口里有除权日时，公式算出的线与图上 K 线**对不上**。实测 600519 日线 250 根：前复权与不复权图表最大差 **7.79**（知行趋势线 **44.85**），不复权只有 0.0003 | `get_custom_indicator` 默认改成 **0（不复权）**；**提醒类调用显式传 1**（`remind_engine` 的「5点检查」判「收盘价升」，不复权在除权日会假跳空把涨误判成跌）。详见 CHANGELOG 0.8.0 | 
| ~~页面上的 MACD 是 JS 本地算的，与通达信口径不一致~~ ✅ 2026-12-11 已解决 | MACD 由 `drawer.js` 的 `calcMACD(closes)` 在浏览器里算，与用户自己在通达信里看到的指标不是一回事 | 改用通达信副图公式 **「知行MACD」**（`tq.formula_zb` 按名字问客户端公式库）：`/api/stock/chart` 与 `/api/index/kline` 支持 `ind=macd`，`drawer.js`/`select.html` 用 `pickMacd()` 优先取后端值、拿不到回落本地算。⚠️ 实测该公式的 DIFF/DEA/MACD 与标准 MACD(12,26,9) **数值完全一致**（逐根差 ≤0.0002），真正价值在多出的 4 个信号标记（OUTPUT4 只在多头区、OUTPUT7 只在空头区）⇒ 渲染成**信号柱变色**（金黄/天蓝）。详见 CHANGELOG 0.8.0 | 
| ~~页面没有「知砖型图短期」副图~~ ✅ 2026-12-11 已解决 | 通达信客户端里有这个副图公式，页面只画了 K线/量/MACD/KDJ | 新增 `brick_calc.py`（通达信源码逐行翻译）+ 后端 `_brick_payload` + 前端 `pickBrick`（底/实心/空心三组柱用 stack 叠加）。⭐ **DLL 只返回 3 条 0/1 标记、不返回「砖型图」主线** ⇒ 主线必须本地算；已用 DLL 的 OUTPUT1/2/3 **逐根对拍 6120 处零不一致**。三个标记**不互斥**（35 根同时是「空心红+绿」）⇒ 通达信里后画的 STICKLINE 盖住先画的 ⇒ **绿优先**。顺带修了：静默 catch 吞异常、select.html 的 xAxis 重复 gridIndex（导致概览白屏）、栅格间距不够导致轴标题互相压。详见 CHANGELOG 0.9.0 | 

---

## 14. 变更历史

| 日期 | 变更 |
|---|---|
| 2026-08-08 | 从 `C:\Users\openclaw\` 根目录接管，建立 `Stock_Dashboard/` |
| 2026-08-08 | 修复 GBK emoji 崩溃、TDX 路径硬编码、静态资源 404、趋势图 NaN、折线图元素堆叠 |
| 2026-08-08 | 增加 `daily_snapshot_loop` + `period_background_loop` 后台线程 |
| 2026-08-08 | 增加 `/api/data/latest` 休市兜底 |
| 2026-08-08 | 清除所有 `_DEMO_*` 临时数据，文件清爽就绪 |
| 2026-08-08 | 编写本 LOG.md |
| 2026-08-09 | 全项目 review + P0/P1 修复：HTTPServer → ThreadingHTTPServer；handler 内统一 `_send_json_response`（锁外序列化 + 断连 try/except）；后台线程 daemon → stop_event + join；fetch_once watchdog；history series LRU 500 + `del` 裁剪；window resize rAF 节流；path traversal 返 JSON 400。|
| 2026-09-05 | 接入未用 TQ 能力：tdx_client 新增 `get_minute_bars` / `send_warn_signals` / `get_formula_indicator`（均走 `_call_with_timeout`）；看板新增 `/api/minute` 与 `/api/indicator`（400/503 语义明确）；alert_monitor 异动经 `tq.send_warn` 回推 TQ 信号窗口（`TDX_SEND_WARN` 开关，bs_flag：涨停/大单流入=0、跌停=1、其他=2）。|
| 2026-09-05 | watchdog 重写：`tools/dashboard_watchdog.py` 为权威版（路径自定位、env 对齐 start_dashboard.bat），`.hermes` 两份旧副本改 thin wrapper；`stock_flow_push_tdx.py` 时区修复（bj_now）；`main()` 启动前端口占用自检（占用时打印清理命令并 exit 2）；`background_loop` 连续超时后 `init(force=True)` 强制重连；根目录散脚本归档 `archive/tq_experiments/`；`tdx_quant.pdf` 全文提取至 `../tdx_quant.txt` 并向 `../通达信TQ策略接口列表.md` 补录 6 个遗漏接口（get_bkjy_value/get_scjy_value 等）。|
| 2026-09-07 | 盘中修复"看板内容显示不全"：① `fetch_akshare_fallback` 缺失 `return snap`（概念板块抓取代码错位成 `build_period_compare` return 后的死代码），导致 akshare 兜底恒返回 None、报错"akshare: 也不可用"——已把概念抓取 + return 移回；② akshare 1.18.x `stock_fund_flow_individual` 写死列数，10jqka 脏页混入即 ValueError——新增列数宽容版 `fetch_ths_fund_flow_individual`（复用 akshare hexin-v 签名，逐页校验列数、跳过脏页），即时 + 3/5/10/20 日排行统一走它，N 日排行改按"资金流入净额"排序；③ TDX 资金流全 0（level-1 客户端 TQ 不下发分类数据）时新增粘性跳过：连续 2 轮全 0 后 15 分钟内跳过 ~90s 的全 A 股 TDX 主拉，直接 akshare 兜底（一轮 ~30s）；④ `background_loop` watchdog 假阳性修复：`fetch_once` 正常返回也是 None，与原 `default=None` 的超时返回值不可区分，导致每轮都被误判超时、每轮强制重建 TDX 连接（此前"连续 241 轮超时"全为假阳性）——改用 `object()` 哨兵区分。akshare 顺带升级 1.18.55 → 1.18.94。|
| 2026-09-12 | 审美优化迭代（不改运行时行为）。**前端 dashboard.html 重设计**：页面重组为 5 个分区（总览/榜单/日线回看/盘中趋势/工具）并加分隔标题；大盘净流入趋势从页底提升至首屏，与 KPI×4 组成 hero 区（宽屏 400px+1fr）；行业/概念趋势宽屏并排两列；图表高度与滚动区收敛为 CSS 类（`h-trend`/`h-daily`/`scroll-h250/380`），消灭内联样式；表格加极淡斑马纹；设计令牌补 `--up-bg`/`--down-bg`；JS 清理：`toNumber`/`parseAmountToYi` 合并为 `parseYi`（无效输入 null）+ `toNumber`（兜底 0）；修复 `setMeta` 忽略形参、`renderDualIndustryTable` 死三元（恒为"行业"键）；3 个 1s setInterval 合并为单一心跳；趋势图 X/Y 轴配置抽 `TRADING_X_AXIS`/`netYAxis` 共享。**后端低风险清理 ×16**：修复 alert_monitor 独立 init 隐性 bug（`from tdx_client import TDX_EXE` → `_TDX_EXE`，原 ImportError 被内层 except 吞掉导致四种 run_mode 静默全败）；`default_watchlist` 复制循环抽 `_collect`；`detect()` 复用 `_to_float`；AlertType label 映射收敛为 `_ALERT_REASON_LABEL` 单一来源；订阅上限 `MAX_HOT_SUBSCRIBE=100`、涨跌停阈值 `LIMIT_TRIGGER_PCT/LIMIT_FULL_PCT` 具名化；tdx_client `batch_snapshot`/`batch_fund_flow` 抽 `_batch_run`、`_check_tdx_process_alive` 改用 `TDX_EXE_NAME` 常量、`_TDX_HOME` 冗余别名收敛；stock_dashboard 删 `_commit_snapshot` 死包装器与不可达 return、清陈旧注释、`YI=1e8` 常量化、`TDX_NOFLOW_*` 常量归位、`dtime` 导入上移、删三处未使用 typing/sys import。高风险区（monkey-patch、sys.argv run_mode、并发时序、print/logger）按方案不动。验证：py_compile ×3 通过、前端 JS 语法检查通过、元素 ID 完整性通过。 |
| 2026-11-22 | **自动守护(keepalive)落地**。起因：当天 07:35 看板与通达信同时哑火，此后 50 分钟无人拉起（机器 08:19 重启，两者都没自启）。**新 `tools/tdx_login.py`**：通达信每次启动都停在登录框，用 `WM_COMMAND(dlg, BN_CLICKED|IDOK, hBtn)` 触发默认按钮即可自动登录——`BM_CLICK` 对皮肤自绘的隐藏按钮无效，这是实测踩到的坑。**重写 `tools/dashboard_watchdog.py` 为 keepalive**：① 看板死了→拉通达信→自动登录→探测 TQ 就绪→拉看板；② 看板活着但 `tdx_health!=ok` 且通达信已登录→连续 3 次（15 分钟）才重启看板（进程内 TQ 状态中毒后只有重启能解）；③ 通达信未登录时不重启看板（重启无用），只提示手动登录；④ 拉看板前用独立子进程探 TQ（只试 mode=1、不显式 close，避免烧掉通达信的 mode 槽位）；⑤ 端口残留僵尸实例清理（netstat 找 PID → taskkill）；⑥ 日志滚动（>8MB 滚一代，保留 3 代）；⑦ 1 小时内最多重启 3 次的限流；⑧ 文件锁互斥（登录自启与定时任务可能撞车）；⑨ 路径用 `os.path.abspath` 而非 `Path.resolve()`——后者会把映射盘 C:\Mac\Home 展开成 UNC `\psf\Home\...`。**新增 `tools/install_keepalive.py`**：用 `schtasks.exe`（`Register-ScheduledTask` 走 WMI，普通用户会 Access denied；且 `/sc onlogon` 也需提权）注册 `Stock_Dashboard_KeepAlive`（每 5 分钟）+ `Stock_Dashboard_AutoSync`（每 5 分钟），登录自启改走 HKCU Run 注册项（无需提权）。`tools/install_task.bat` / `tools/install_keepalive.bat` 改为薄封装。README 补 keepalive 章节与行为矩阵。**后续三处修正**：① TQ 探测必须遍历所有 mode——实测通达信每个 mode(0/1/2/3) 只有一个槽位，反复 init/close 会烧掉槽位（当日 mode 1/2/3 全部耗尽只剩 mode 0），只试单个 mode 会把"可用"误判成"未就绪"并白等满 120s 超时；② 日志轮转在 Windows 上遇到文件被占用无法改名（"Device or resource busy"），原实现会静默失效——改为重试 3 次后退化成截断（顺带清掉 9 月积压的 2.8MB 旧 stderr 报错）；③ auto_sync 只在有未提交改动时才推送，手工 commit 的 commit 会被漏掉——新增 push_unpushed() 补推（空闲时每 5 分钟一次）。验证：全量故障演练（同时杀通达信+看板）→ keepalive 单次调用完成「拉起通达信→自动点登录→TQ 就绪→拉看板」，`/api/health` 恢复 `tdx_health=ok`；计划任务触发确认写入心跳日志。 |
| 2026-11-22 | **keepalive 上线后的第二轮加固**（巡检中发现三个真实缺陷）。① **日志轮转制造巨大空洞**：Windows 上被看板进程持有的文件无法改名（rename 报 Device or resource busy），旧实现退化成 `os.truncate`——但写入方句柄的偏移量不会因截断回退，下次写入就在文件头补出 NUL 空洞（实测 dashboard.stderr.log 2.9MB 里 2.86MB 是空洞，grep 直接认成二进制）。改法：业务日志改由看板自己的 `RotatingFileHandler` 写 `logs/dashboard.log`（轮转时先 close 再 rename，Windows 可行且无空洞），root logger 不再往 stderr 灌日志；keepalive 的 `rotate_logs` 取消截断兜底，改名失败只告警，并新增 `check_log_sizes()` 在看板存活期间也检查应急日志体积。② **非交易时段仍在全市场扫描**：`alert_monitor` 兜底线程无时段闸门，周日/收盘后仍每 60 秒扫 5000+ 只，把收盘时的同一批涨跌停反复推一遍（单日近 900 条重复异动），每轮约 5000 次 TQ 调用。新增 `alert_monitor.in_trading_hours()`（北京时间，与 `stock_dashboard.in_trading_hours` 一致；因反向 import 会循环依赖，故单独实现一份），非交易时段跳过兜底扫描并让推送线程忽略收盘前快照，开盘后自动恢复。③ **重启限流把看板挡在门外**：原限流只看「1 小时内重启次数」，早上恢复过的 3 次一直占着预算；看板随后稳定运行半小时，一次正常杀进程也让 keepalive 拒绝拉起 → 看板停机（本次实测踩到）。改为两级限流：15 分钟窗口内最多 3 次（挡住崩溃循环的秒级重启形态）+ 1 小时内最多 10 次（防缓慢抖动）。验证：改动后手动杀看板 → keepalive 成功拉起并恢复 `tdx_health=ok`；非交易时段兜底线程不再触发扫描，`dashboard.log` 无异动记录；日志不再产生空洞。 |
| 2026-11-22 | **TQ 槽位管理与优雅关停**（第三轮）。起因：探测发现通达信的 TQ mode 槽位只剩 mode 0 可用（mode 1/2 已烧、mode 3 被看板占用）——**每个 mode(0/1/2/3) 只有一个槽位，看板被强杀时槽位不会释放**（`init` 直接返回"返回ID小于0"），每重启一次看板就烧掉一个槽位，4 个烧光后 TQ 就再也起不来，只能重启通达信。实测澄清了两个关键事实：① 显式 `close` 会正常归还槽位（探测进程 init+close 后槽位仍可用）；② 只有进程被强杀才漏槽位（看板在 mode=2 被 taskkill 后，mode=2 的 init 立刻返回"返回ID小于0"）。**新增 `POST /api/shutdown`（仅限本机 loopback，其他来源 403）**：触发 `serve_forever` 返回 → 走 finally 分支关线程 + `tdx_client.close()` → 进程正常退出并归还槽位。**keepalive 新增 `stop_dashboard()`**：重启看板前先请求优雅退出（等端口释放，最多 45s），退不掉才强杀；原来直接 `taskkill /F` 是槽位泄漏的根源。**新增槽位耗尽的兜底**：TQ 探测失败但通达信已登录时，判定为槽位耗尽 → 重启通达信客户端重置槽位（限流 1 小时 1 次），避免看板永远起不来。**修掉优雅退出后的僵尸进程**：后台线程是非守护线程，卡在 TQ 调用里退不出来时，进程打印了"[stop] 退出完成"却永远不退出、端口也不释放（实测复现）——现在 TQ 资源清理后若仍有线程存活就 `os._exit(0)` 强制结束，并补 `srv.server_close()` 真正释放端口。**新增 `--reset-budget` 运维开关**：人工调试重启也会记进崩溃自愈预算，连续几次后 keepalive 会拒绝拉起（实测被自己的测试触发），该开关清空计数并立即恢复服务。验证：`stop_dashboard()` 2.2 秒完成优雅停机（无需强杀）、端口正常释放、**探测确认槽位已归还（mode 0 重新可用）**；重启后 `/api/health` 恢复 `tdx_health=ok`。 |

---

| 2026-11-22 | **全面巡检 + 四轮修复**（自主巡检，非用户驱动）。起因：07:35 看板与通达信同时哑火、08:19 重启后都没自启（同日第一轮加固的起因）。本轮做了三件事。**① 全面巡检**：3 个只读子代理分域审查（后端 / TQ 与告警 / 运维与安全）+ 主控侧运行期实测复核，产出 `AUDIT_2026-11-22.md`（已 gitignore，不进公开仓库）。**② 定位到一条自激故障链**：`tdx_client` 每 300s 强制重连 → 对活跃连接连续 CloseConnect → 通达信客户端写回共享内存时命中失效句柄 → **TdxW.exe 访问冲突崩溃**（实测 Event ID 1000 / 0xc0000005 / 10:00:57）→ 看板 TQ 调用挂死 → `/api/health` 的 3s 超时误报 `tdx_health=fail` → keepalive 连续 3 次后重启看板 → `close()` 被 `_initialized` 门控跳过 → **TQ 槽位不归还** → 下次 init 顺延 mode → 4 个烧光后 TQ 再也起不来。雪上加霜的是**两个 5 分钟调度器同时驱动同一份 keepalive**（Windows 计划任务 `Stock_Dashboard_KeepAlive` + hermes cron `看板 watchdog`，实测 10:10:01 / 10:10:36），把每次误判放大一倍。**③ 四批修复**。**B1 稳定性根因**：`close()` 改无条件真实关闭 + 拿锁带超时；取消 300s 强制重连，改为按需重建；`init()` 重建前等在途 TQ 调用归零（新增 `_inflight` 计数）、每个连接只 CloseConnect 一次；探针 `_test_tdx_init` 的 close 移进 `finally` 且不再关看板正在用的共享连接；`health_check` 加超时且超时不污染连接状态；`/api/health` 改读 `TDX_HEALTH` 缓存；关停路径 close 放独立线程限时等待 + `os._exit` 兜底前置；`ThreadingHTTPServer` 移进 try（原来 bind 失败会让 3 个非守护线程把进程挂死、槽位永不休）；非交易时段拉数降频到 1 小时；watchdog 超时与"跳过本轮"拆成两个计数器。**B2 keepalive 状态机**：新增看板"启动中"标记（防第二个触发源强杀刚拉起的实例）；健康语义区分 ok/fail/busy/idle/unknown（只把 fail 当故障）；限流检查前置到所有破坏性动作之前；只杀自己拉起的通达信 PID；状态文件原子写 + 备份；锁改 `msvcrt` 文件锁；端口清理校验进程身份；拉起失败不占重启预算；`--reset-budget` 改到拿锁之后再改状态。**B3 告警链路**：`send_warn` 补 `volum_list`（原来每次必失败）；新增 `batch_get_more_info` 替掉不存在的 `get_more_info_batch`；扫描游标轮转（原来后一半代码永远扫不到）；按 `tdx_client` 连接世代自动重订阅；接 akshare 交易日历排除法定节假日；Throttler 加日级去重；订阅返回值校验；`stop_event` 复位。**B4 前端**：各图加"口径"说明；`toTradingMin` 出域返回 null 并修正下午盘 30 分钟错位；休市显示"休市 / 非交易时段：暂无当日分时数据"空状态（原来是有坐标轴无曲线）；修分钟线"价格"轴被永久隐藏；`fetchData`/`fetchTrend` 加请求序号守卫；加 `visibilitychange` 补刷；标签"每 30s 一个点"改"每 3 分钟一点"。**B5 安全**：可选 Bearer token（`DASHBOARD_TOKEN`，默认关闭）；CORS 从 `*` 收敛为默认不发；静态资源 ETag/304；`.gitignore` 补 `.env`（防飞书 webhook 密钥被 auto_sync 推到公开仓库）。**验证**：`tools/smoke_test.py`（新增，24 项全过，含 `node --check` 前端语法检查）；强杀看板演练 → keepalive **15.7 秒**自愈且"TQ 接口已就绪 探测 1 次"；两道防线实测生效（`[SKIP] 另一个 watchdog 实例正在运行` / `看板正在启动中（177s 后再判定）`）；告警 `events_received` 从 **0 → 34**（订阅重建修复生效）；交易日历实测 2026-10-01/10-02/01-01 均判为非交易日。 |
| 2026-11-23 | **多页重构**：原「A 股资金流实时看板」**降级为二级页面**，新增二级页「综合选股」，并新增一级导航页。**开盘时间指示器（距 A 股/美股开盘倒计时组件）搬到新的二级页「综合选股」**。页面结构：`/` → index.html（一级导航）；`/fund` → dashboard.html（二级·资金流）；`/select` → select.html（二级·综合选股，布局稍后设计）。**倒计时组件抽成共享文件**（`common.css` 设计令牌+顶栏+倒计时样式、`clock.js` 倒计时逻辑并自启动），三个页面共用不复制粘贴；dashboard.html 内联的倒计时代码已全部移除（其函数对缺失 DOM 本就 null-safe）。「下次刷新 10s」属数据刷新不是开盘倒计时，**留在资金流看板**。后端路由与静态白名单同步更新（新增 select.html / common.css / clock.js）。综合选股页目前只放倒计时组件 + 占位区，等布局设计。 |
| 2026-12-10 | **分钟数据源改造 + 0AMV 口径修正 + 每日重测校准 + 升级通道重建**（详见第 13 节对应四条）。**① 分钟数据源**（CHANGELOG 0.7.0）：新增 `minute_source.py`，日内周期（1m/5m/15m/30m/1h）改走外部 API（新浪 raw → 腾讯 raw → 通达信陈旧兜底），**日K及以上仍走通达信**；响应加 `source`/`stale`/`stale_until`/`note`，前端加数据源徽标（⚠ 琥珀色标陈旧）。单位归一：腾讯量是「手」×100、新浪成交额「元」÷10000。**② 0AMV 收盘口径**（0.7.1）：精确收盘在 `Temp\Z_SK0AMV__.cde` 末点，且**只在客户端优雅退出时写入** ⇒ 新增 `stop_compass_graceful()`（WM_CLOSE → PostMessage(BM_CLICK) 点「退出(&Y)」，⚠️ SendMessage 会卡 60 秒）；`resolve_today_close()` 把 cde 提到最优先级；盘中每 5 分钟强制重开视图刷新 fde（指南针不自动刷新，实测末点会冻 42 分钟）；`.env` 的 `OAMV_FETCH_END_AT` 15:20 → **15:08**（必须早于 15:15 推送）。**③ 每日重测并校准**：`probe_day_update.py` 的 `first_hit` 按天记录 + 60 天历史；`adjust_daily_time.py` 要求「今天的测量」才应用、**不再自注销**、目标时间已过则钳位到 now+2 分钟；任务时间由 15:30 校准到 **16:55**（实测首次可用 16:22:21）。**④ 外部分钟源直连优先**（0.7.2）：`urllib` 在 Windows 上会读**注册表**系统代理（`ProxyEnable`/`ProxyServer`）—— 本机 `ProxyServer=127.0.0.1:7890` 还留着，一旦打开 Clash 且代理没起，分分钟数据会全断并悄悄回落成 2026-04-28 的陈旧数据 ⇒ `_http_json` 改为 `ProxyHandler({})` 直连优先、代理兜底（与自动升级脚本同一条纪律）。冒烟从 190 项增到 **225 项全过**。|
| 2026-12-11 | **页面 MACD 换成通达信副图公式「知行MACD」**（CHANGELOG 0.8.0）。用户要求用通达信的「知行MACD」替代页面所有 MACD。**实测摸清该公式**：公式名就是四个字；输出 7 条线（DIFF/DEA/MACD + OUTPUT4~7）；⚠️ **三条主线与标准 MACD(12,26,9) 数值完全一致**（逐根差 ≤0.0002）——真正的差别是 4 个信号标记（OUTPUT4 只在 MACD 柱为正时出现、OUTPUT7 只在柱为负时出现、OUTPUT5/6 恒 0）；公式源码读不到，标记语义是**实测反推**的。**改动**：`tdx_client` 白名单加「知行MACD」；`stock_dashboard` 加 `_fetch_zhixing_macd`（带 `(code,周期,count)` 缓存，首次 1~3.5s、命中 0.07s）；两个图接口支持 `ind=macd`（`ind` 改为逗号分隔多值）；`drawer.js`/`select.html` 用 `pickMacd()` 优先后端值、拿不到回落本地算（两者三线等价⇒回落视觉零差异）。**信号柱用金黄/天蓝**而非红绿（红绿已经表示多空，再用红绿根本认不出来）。港股/场外基金通达信无数据⇒回落本地算。**用户随后提供源码，交叉验证**：按源码重算 4 条 STICKLINE 条件，与 DLL 返回的 OUTPUT4~7 **逐根对拍 24 组零不一致** ✅ —— 由此确认了三件事：① 未命名输出按「整体行号」编号（DIFF/DEA/MACD 占 1~3 ⇒ STICKLINE 是 OUTPUT4~7）；② 信号的真正触发条件是 **DIFF 零轴穿越**（此前「多头区/空头区」只是结果不是原因）；③ OUTPUT5/OUTPUT6 **不是恒为 0**（此前 4 只票样本不足，实为稀有但存在）⇒ 已全部接上。信号柱按源码重画：独立 bar series + `barGap:-100%` 叠在 MACD 柱上（STICKLINE 宽度 3 = 宽一档），上穿=蓝 `#38bdf8`、下穿=亮绿 `#7CFFB2`。**顺带修的 bug**：`get_custom_indicator` 默认前复权、与不复权图表 K 线错位（前复权最大差 7.79 / 知行趋势线 44.85）⇒ 默认改不复权，提醒类调用显式传前复权。**另修**冒烟里 `resolve_today_close 优先用 cde` 的时钟依赖（北京时间过 00:00 误报失败）。冒烟 225 → **250 项全过**。|
| 2026-12-11 | **新增「知砖型图短期」副图**（CHANGELOG 0.9.0）：用户要求把通达信的「知砖型图短期」加到 web 上**所有 K 线页面**（个股侧栏 drawer.js + 综合选股页概览 select.html；分时/场外基金除外）。⭐ **DLL 对这个公式只返回 3 条 0/1 标记（OUTPUT1/2/3 = 3 条 STICKLINE 的条件），不返回「砖型图」主线** —— 而砖的几何全靠主线 ⇒ 主线必须本地算：新增 `brick_calc.py`（通达信源码逐行翻译，`SMA(X,N,M)` 中国式平滑 / `HHV/LLV` N 根窗口 / `REF(X,N)`），**用 DLL 的 OUTPUT1/2/3 逐根对拍验证：6 只票 × 340 根 × 3 条 = 6120 处零不一致** ✅。三个标记**不互斥**（实测 35 根「空心红+绿」同时为 1）—— 通达信里 STICKLINE 后画的盖住先画的 ⇒ **绿优先**（与用户 2026-12-10 的确认一致）。渲染：底（透明）/ 实心 / 空心（描边）三组柱用 `stack` 叠加 + 砖型图主线。**顺带修三个坑**：① 请求失败被静默 catch 吞掉真因（加 console.error）；② select.html 加第 5 栅格时插了重复的 `gridIndex:2` xAxis ⇒ ECharts reset 抛 `Cannot read properties of undefined (reading 'type')`、**整个概览白屏**；③ 栅格间距不够（轴标题在自己上沿之上 16px、上一格轴标签还往下伸 5px ⇒ 至少留 21px）⇒ 「砖型图」标题压在主图坐标轴上。冒烟 257 → **283 项全过**。|

## 15. 联系与维护

- 看板作者：openclaw
- 数据源版权：通达信 TdxQuant、akshare 同花顺接口
- 项目路径：`C:\Mac\Home\Desktop\win_WorkSpace_ClaudeCode\Stock_Dashboard\`
- 旧位置（已迁移）：`C:\Users\openclaw\stock_dashboard.py` 等

如需重构或与更大项目集成，请先阅读本 LOG.md 第 11/12 章。