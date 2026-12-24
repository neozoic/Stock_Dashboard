# A 股资金流实时看板（Stock_Dashboard）

> 版本 **v0.6.0**　|　更新日志见 [CHANGELOG.md](CHANGELOG.md)

[![GitHub](https://img.shields.io/badge/GitHub-neozoic%2FStock__Dashboard-181717?logo=github)](https://github.com/neozoic/Stock_Dashboard)
[![Gitee](https://img.shields.io/badge/Gitee-neozoic%2Fstock__dashboard-c71d23?logo=gitee)](https://gitee.com/neozoic/stock_-dashboard)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue?logo=python)](https://www.python.org)
[![Status](https://img.shields.io/badge/status-active-brightgreen)]()

> **许可**：本仓库暂未附带 `LICENSE` 文件，默认保留所有权利。
> 需要使用、二次分发或二次开发，请先联系作者取得授权。

通达信 TdxQuant 主源 + akshare 兜底的实时 A 股资金流看板，提供：

- 个股 / 行业 / 概念板块的"流入 vs 流出"对比表
- 趋势图（个股 / 行业 / 概念 / 大盘）
- 行业 / 概念板块**每日 / 累计主力净额连续曲线**（`/fund`，每类板块每日与累计两张图并排、共用一份图例，
  图例按 Day0 每日净额从大到小排；全部板块各一条线、每个板块一个固定颜色；本地归档，最多近 160 个交易日）
- 自选标的的**主力资金连续曲线**（`/watch` 自选动态下面与标的详情侧栏，每日 / 累计净额，
  两张图光标联动；配色参考自选动态图：红系 = Day0 净流入、绿系 = Day0 净流出）
- **全市场热力图**（`/fund` 顶部、「主力资金」上方：方块面积 = 总市值，颜色 = 当日涨跌幅，
  按东财/申万二级 128 个行业分组——与下方主力资金「行业板块」同一套分类；
  悬停看明细，点击方块开侧栏 K 线；每 60 秒刷新）
- 实时异动监测（大单流入、涨停、跌停、量能异动）
- 所有表格表头可点击排序（降序 → 正序 → 默认顺序循环；看板双列表左右两侧各自独立排序）

## 目录结构

```text
Stock_Dashboard/
├── stock_dashboard.py          # 主后端（HTTP 服务，端口默认 8765）
├── tdx_client.py               # 通达信 TdxQuant 封装
├── alert_monitor.py            # 实时异动监测
├── feishu_push.py              # 飞书推送（异步队列 + 卡片）
├── env_loader.py               # .env 加载器
├── dashboard.html              # 前端（ECharts 5.4.4）
├── heatmap.js                  # 全市场热力图（Canvas squarified treemap，无第三方依赖）
├── echarts.min.js              # 本地 ECharts（已预下载，断网可用）
├── common.css / clock.js       # 三页共享的样式与开盘倒计时
├── common.js                   # 三页共享的顶栏片段（CN/US 时钟组 + 时段色条）
├── start_dashboard.bat         # Windows 启动脚本
├── .env.example                # 环境变量示例（复制成 .env 后填写）
├── README.md                   # 本文件
├── logs/                       # stdout/stderr 日志输出
├── tools/
│   ├── dashboard_watchdog.py   # 看板 watchdog（看门狗 + 重启预算）
│   ├── feishu_test.py          # 飞书推送自检 CLI
│   └── auto_sync.py 等          # 目录变动自动同步 GitHub/Gitee
└── archive/
    └── stock_dashboard_tdx.py  # 旧版主程序（已停用，仅作历史参考）
```

## 四件套同目录约束

`stock_dashboard.py` 通过 `os.path.dirname(__file__)` 拼出 `dashboard.html` 路径，
**`stock_dashboard.py`、`tdx_client.py`、`alert_monitor.py`、`dashboard.html` 必须放在同一目录**。
本项目已经把它们统一在 `Stock_Dashboard/` 下。

## 环境要求

| 项 | 要求 | 备注 |
|---|---|---|
| Python | 3.11–3.13 | 历史要求 3.12，本项目放宽到 3.11–3.13 区间 |
| 通达信客户端 | TdxQuant（含 `TdxW.exe` + `PYPlugins\TPythClient.dll` + `tdxrpc64.dll`） | 由 `TDX_HOME` 环境变量指定，默认 `C:\new_tdx64` |
| akshare | `pip install akshare` | 兜底数据源，需外网访问 |
| 端口 | 8765（可改） | 由 `DASHBOARD_PORT` 环境变量覆盖 |
| 时区 | 不要求系统时区为北京时间 | 所有时间逻辑内部 `BJ_TZ = timezone(+8)` |

## 启动

### Windows（推荐）

```bat
cd C:\Mac\Home\Desktop\win_WorkSpace_ClaudeCode\Stock_Dashboard
start_oneclick.bat
```

一键启动脚本：后台拉起后端 → 等待 `/api/health` 就绪（最长约 90 秒）→ 自动打开浏览器。
已运行时会直接打开浏览器，不会重复启动。停止看板用 `stop_dashboard.bat`（按端口找到进程并结束）。

也可以用旧的 `start_dashboard.bat`（前台运行，日志写入 `logs\`，窗口不能关）。

启动成功后：

- 业务日志写入 `logs\dashboard.log`(由 Python 自己轮转,保留 3 代);
  `logs\dashboard.stdout.log` / `logs\dashboard.stderr.log` 只收启动横幅与未捕获异常
- 浏览器打开 `http://localhost:8765/`（一级导航页）
  - `/fund` —— 二级：A 股资金流实时看板
  - `/select` —— 二级：综合选股（含开盘时间指示器、标的预览侧栏、按日期查看历史选股）

#### 开盘时间指示器（美股 23/5）

`clock.js` 里的美股时段表会在 **2026-12-04 20:00 ET（本周五交易日结束后）**
自动切到 Nasdaq/NYSE Arca 的 **23/5 交易制度**：

| 时段 | 美东时间 |
|---|---|
| 夜盘（新增） | 21:00 → 次日 04:00 |
| 盘前 | 04:00 → 09:30 |
| 盘中 | 09:30 → 16:00 |
| 盘后 | 16:00 → 20:00 |
| 每日休市 | 20:00 → 21:00 |

一个交易日 = **周日 21:00 → 周五 20:00**（周五夜盘不存在，周六周日白天不开盘）。
夜盘是正式交易时段，指示器状态灯会亮。
切换时点写在 `clock.js` 的 `US_235_SWITCH_MS`，时段逻辑有回归测试：
`node tools/test_clock.js`。

> 手动启动只保证"这一次在跑"。想让看板在崩溃/重启后自动回来,见下面的
> [自动守护(keepalive)](#自动守护keepalive)—— 装好后登录即自启,
> 之后每 5 分钟体检一次。

### 直接命令行

```bat
cd C:\Mac\Home\Desktop\win_WorkSpace_ClaudeCode\Stock_Dashboard
python stock_dashboard.py
```

## 配置（环境变量）

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `TDX_HOME` | `C:\new_tdx64` | 通达信客户端安装目录 |
| `TDX_EXE_NAME` | `TdxW.exe` | 通达信客户端进程名 |
| `TDX_CALL_TIMEOUT` | `8` | TdxQuant 单次调用超时（秒）。盘中可调小（5），盘后建议放大（12） |
| `DASHBOARD_PORT` | `8765` | 看板 HTTP 端口 |
| `DASHBOARD_BIND` | `127.0.0.1` | 绑定地址。**默认只监听本机回环**；要局域网访问需显式 `set DASHBOARD_BIND=0.0.0.0`，并**同时**配置 `DASHBOARD_TOKEN`。注意两个 .bat 启动脚本会 `set` 这个变量，`.env` 里的同名项不会生效（`env_loader` 不覆盖已存在的环境变量） |
| `DASHBOARD_TOKEN` | （空） | 留空=不鉴权。设置后所有 `/api/*` 要求 `Authorization: Bearer <token>`（看门狗会自动带上）。**绑定到 `0.0.0.0` 时强烈建议设置** |
| `DASHBOARD_CORS_ORIGIN` | （空） | 允许的跨域来源；留空=不发 CORS 头（同源访问不需要）|
| `DASHBOARD_KEEP_PROXY` | `0` | `1`=保留系统代理；默认会清掉代理环境变量 |
| `FEISHU_MODE` | `auto` | 飞书通道：`auto`（优先 app，缺 app 凭据则退 webhook）/ `app` / `webhook` / `both` / `off` |
| `FEISHU_APP_ID` / `FEISHU_APP_SECRET` / `FEISHU_CHAT_ID` | （空） | 飞书自建应用通道（支持卡片消息，推荐）|
| `STOCK_FLOW_FEISHU_WEBHOOK` | （空） | 飞书群机器人 webhook；不填则该通道不可用 |
| `FEISHU_RATE_PER_SEC` | `1.5` | 飞书推送限速（条/秒）。飞书群的 5 QPS 是群内共享的，别占满 |
| `FEISHU_QUEUE_MAX` | `1000` | 推送队列上限；满了丢弃新消息（告警可丢，看板不卡）|
| `FEISHU_ALERT_TYPES` | `big_inflow,big_outflow,limit_up,limit_down` | 只推这几类异动到飞书；留空=全推。默认排除 `price_jump`（量最大但信息密度最低）|
| `TDX_SEND_WARN` | `1` | 异动信号回推通达信 TQ 策略信号窗口（tq.send_warn）；`0`=关闭 |

配置方式：把 `.env.example` 复制成 `.env` 后填写（**看板启动时会自动加载**，
`.env` 已被 gitignore 排除，不会入库）。真正的环境变量优先级高于 `.env`。
也可以直接改 `start_dashboard.bat` 里的默认值。

### 选股汇总（综合选股页）

页面结构：**选股汇总**（顶部）→ **大盘概览**（中部）→ **选股方法**（底部，后续方法放这里）。

新增一个选股方法时，只要把结果写成 `logs/selection/<方法ID>.json`，
就会自动出现在汇总里（接口扫描目录，无需改代码）：

```json
{
  "method": "0amv_long",
  "method_name": "0AMV 多头区间",
  "generated_at": "2026-11-29 15:35:00",
  "trade_date": 20261128,
  "stocks": [
    {"code": "600519.SH", "name": "贵州茅台",
     "reason": "0AMV 多头区间 + 主力净流入 12.3 亿",
     "extra": {}}
  ]
}
```

汇总规则：同一只股票被多个方法选中时合并成一行，**命中方法越多越靠前**（共振）。
每个方法有**固定颜色**（汇总表标签、统计条色点、预览侧栏标签三处统一），
颜色按注册顺序分配，一眼能分清是哪几个方法命中了。
共振的行首有一条红色竖条。

**按日期查看**：标题旁的日期下拉可以切换到历史某天的选股结果
（选股任务每次跑完会把当天结果归档到 `logs/selection/archive/<YYYYMMDD>/`，
默认保留 60 天）。也可以直接访问 `/select?date=20261202`。

**行业 / 概念板块两列**（2026-12-19）：汇总表在「名称」后面多了「行业」和「概念板块」。
数据来自 `sector_map.py` —— 只读通达信本地缓存 `T0002/hq_cache/`（`tdxhy.cfg` 个股→行业 T 码、
`tdxzs.cfg` 行业树、`infoharbor_block.dat` 的 `#GN_` 概念成分），**不占 TQ 槽位、不联网**，
按文件 mtime 自动重读。行业显示二级行业名（悬停看「一级 › 二级」）；概念**全部展开**、自动换行，
按**成分股数量升序**排列（越小的板块越具体）。

**行业 / 概念配色**（2026-12-19）：同一行业 / 概念同色，不同行业 / 概念不同色。
颜色由 `sector_map.industry_colors()`（110 个行业）与 `sector_map.concept_colors()`（269 个概念）
按**全量板块表**统一分配（名字排序 → 哈希落槽 → 槽号映射到 OKLCH 颜色，避开红绿两个涨跌语义色），
两张表共用一个色值池、互不撞色值；随 `/api/select/summary` 的 `industry_colors` / `concept_colors` 返回，
前端只查表。所以同一个行业 / 概念在所有标的、所有日期、所有页面上都是同一个颜色，
表格标签与饼图切片也是同一套颜色；板块表增删时只影响个别板块。
⚠️ 行业 110 个、概念 269 个，远超人眼能一眼分辨的颜色数：**色值保证各不相同，
但必然有"色值不同、肉眼几乎同色"的标签** —— 文字才是准的，颜色只帮眼睛快速归拢。
历史归档日期也用**当前**的板块归属；查不到就显示 `--`，不影响汇总页。

**行业 / 概念占比饼图**（2026-12-19）：战法统计条之后、汇总表之前**左右并排**两张饼图
（窗口宽度 ≥ 700px 时并排，更窄才上下排）。

- 行业：每只标的只属于一个二级行业（与「行业」列同口径），各行业只数之和 = 标的总数；
  没匹配到行业的标的单列一片「未匹配行业」。
- 概念：一只标的会同时属于多个概念，按**标签出现次数**计，各概念次数之和 = 标签总数
  （所以会大于标的数，不是严格互斥的占比）。
- 切片：**每个类别都是单独一片，不用「其他」；最大的一片从 0°（12 点钟）开始，顺时针按只数从大到小排**。
  只数最多的几片带文字标签（最多 12 片；标签要 12 点钟两侧都排得下，所以面板越窄越少，
  概念饼图的前几名全在右侧、标得比行业饼图少），其余小切片不标标签。
  身份靠文字（标签 / 图例 / 悬停提示），颜色只是辅助。
  - 行业饼图：用**行业自己的固定色**（`industry_colors`），与汇总表「行业」列的标签同色。
  - 概念饼图：用**概念自己的固定色**（`concept_colors`），与汇总表里的概念标签同色。
  - ⚠️ 颜色数远超人眼能分辨的色相，必然有"撞脸"的；按只数排下来，颜色相近的两片**可能正好挨着**
    （实测最差相邻色差：行业 4.4、概念 0.5）—— 以标签、图例和悬停提示为准。
- **图例**：每张饼图下方列出**全部**类别（色点 + 名称 + 只数，按只数从大到小、自动换行），
  色点与切片、汇总表标签是同一套颜色；没匹配到行业的标的单列「未匹配行业」。
- ⚠️ 概念有 200 多个，最小的切片不到 0.1%（不到 1px 宽）：饼图里只能看出一片"细碎的色带"，
  逐个是谁要看图例 —— 饼图表达"有多分散"，图例表达"具体是哪些"。
  太窄的切片画不下 2px 缝（外缘弧长 ≥ 6px 才画 2px，≥ 3px 画 1px，再窄不画缝）。
- 计数 / 切片 / 图例逻辑的单测：`node tools/test_select_pies.js`（从 `select.html` 抽出函数原文来跑）。

**已注册的方法**（注册表在 `tools/selection/strategies.json`）：

| ID | 名称 | 引擎 | 通达信公式 | 状态 |
|---|---|---|---|---|
| `quant` | 量化战法 | python | — | 待实现（多因子打分的因子与权重待定） |
| `b1` | B1 战法 | tdx_formula | `B1大叔版本` | ✅ 已跑通 |
| `b2` | B2 战法 | tdx_formula | — | ⏸ 待指定（**已确认不是「砖型图选股」**） |
| `single_needle` | 单针战法 | tdx_formula | `单针下30` | ⚠️ 客户端里它是**指标**不是选股公式 |
| `brick` | 搬砖战法 | tdx_formula | `砖型图选股-原` | ✅ 已跑通（待确认） |

**改规则不用改代码** —— 公式名、方法启停都在 `tools/selection/strategies.json`：

```json
{
  "id": "b1", "name": "B1 战法",
  "engine": "tdx_formula",        // tdx_formula=跑通达信公式；python=走 methods.py 自己算
  "formula": "B1大叔版本",         // 留空 → 该方法视为「待实现」，不参与汇总
  "count": 250
}
```

公式不存在时**不会**误报成"今日无标的" —— 跑之前先探测，探不到就记 `status=error`
并把原因写进 `note`（tqcenter 对"公式不存在"只 print 一行中文并返回空，不抛异常，
不探测就会静默当成"今天没信号"）。

自己写方法：在 `tools/selection/methods.py` 里实现 `run_<id>(ctx)`，
登记到文件末尾的 `PY_METHODS`，配置里把 `engine` 改成 `"python"`。

**TQ 槽位纪律**：每个 run_mode 只有**一个**槽位，归属是固定的 ——
`0`=用户手动策略（任何代码路径都不碰）、`1`=看板、`2`=空闲备用、`3`=选股任务。
回退只允许在「自己的槽 + 空闲槽」之间；烧光 4 个槽位后通达信就再也起不来。
**绝不要 import `tdx_client`**：它会 monkeypatch 掉 tqcenter 的 `close`，
同进程里 import 会让选股任务的 `close()` 变成空操作 → 槽位永久不归还。

**数据新鲜度**：通达信日线是盘后才下载的，15:30 跑选股可能还停在 T-1。
选完会校验日线最后一天，不一致时在每条 `reason` 里显式标出来，不静默用旧数据。

**自动运行**：计划任务 `Stock_Dashboard_Selection`，工作日北京时间 15:30
（与 0AMV 每日任务同一时间点）。

```bash
python tools/selection/run_selection.py            # 手动跑全部
python tools/selection/run_selection.py --only b1  # 只跑一个
python tools/selection/run_selection.py --list     # 列出方法
python tools/selection/run_selection.py --probe    # 只探测公式在不在（不扫全市场）
python tools/selection/run_selection.py --limit 300  # 试跑：只扫前 300 只
python tools/selection/install_task.py --bj-time 15:30   # 注册/改时间
python tools/selection/install_task.py --remove    # 卸载
```

### 标的预览（综合选股页）

点「选股汇总」里的**任意一行** → 右侧弹出预览侧栏：

- **图表**：默认日 K，可切周 K / 月 K / 某日分时
- **背景色**：K 线上套 **0AMV 活跃市值的多/空头区间**（淡红=多头区间，淡绿=空头波段），
  区间是**大盘级信号**，个股用同一套日期区间，与「大盘概览」完全一致
- **指标**：默认成交量 + MACD + KDJ（各自可勾选开关）
- 分时图额外画**均价线**（黄）和**昨收基准线**（虚线）
- 侧栏头部显示名称、代码、命中方法标签；底部显示命中理由
- 支持深链接：`/select?code=600519.SH[&period=minute][&date=2026-12-01]`

后端：`GET /api/stock/chart?code=600519.SH&period=day|week|month|minute&date=YYYY-MM-DD`

| 周期 | 数据源 | 说明 |
|---|---|---|
| 日/周/月 K | 通达信本地缓存 | 本地没有该股则回退新浪日线（响应里 `source` 会标明）|
| 分时 | 新浪 `stock_zh_a_minute` | **通达信的 1 分钟线是本地缓存，实测停在几个月前，不能用来画分时** |

⚠️ 量纲：**个股**成交量 TDX 与新浪都是"股"，不换算（实测两只票的
"新浪分时合计"与"TDX 日线"完全相等）；**指数**才是"手"（TDX 手 / 新浪 股）。

### 飞书推送

异动告警与看板/看门狗的系统事件会推成**飞书卡片**。

- **通道**：自建应用（`FEISHU_APP_ID`/`FEISHU_APP_SECRET`/`FEISHU_CHAT_ID`）
  或群机器人 webhook（`STOCK_FLOW_FEISHU_WEBHOOK`），由 `FEISHU_MODE` 决定。
- **异步**：入队即返回，后台线程限速发送。推送再慢也不会拖垮告警扫描线程
  （以前是同步 `requests.post`，外网不通时每条阻塞 10 秒 —— 巡检 P1-13）。
- **容错**：网络异常/429/5xx 自动退避重试；重试失败只记日志，绝不影响监测主流程。
- **自检**：`python tools/feishu_test.py`（发一条测试卡片）、`--status`（只看状态）。
- **诊断端点**：`POST /api/feishu/test`（仅本机）、`GET /api/feishu/status`。
- 推送日志：`logs/feishu.log`。

## HTTP 接口

| 路径 | 方法 | 说明 |
|---|---|---|
| `/` / `/index.html` | GET | 看板前端页面 |
| `/api/health` | GET | 健康检查：`tdx_client_available`、`akshare_available`、`current_source`、`last_timestamp` |
| `/api/data` | GET | 最新快照：`stock_top/bottom`、`industry_top/bottom`、`concept_top/bottom` |
| `/api/trend` | GET | 趋势数据：`timestamps`、`stock`、`industry`、`concept`、`market` |
| `/api/history` | GET | 全部历史（仅开发用） |
| `/api/alerts` | GET | 实时异动监测状态（含 `feishu` 推送通道与计数）|
| `/api/select/summary` | GET | 选股汇总：扫描 `logs/selection/*.json`，按股票去重并标出被几个方法选中 |
| `/api/feishu/status` | GET | 飞书推送通道、队列深度、已发/失败/丢弃计数 |
| `/api/feishu/test` | POST | 发一条飞书测试卡片（仅本机 loopback）|
| `/api/shutdown` | POST | 优雅关停（仅本机 loopback）。**必须走它而不是 taskkill** —— 强杀会漏掉通达信 TQ 槽位，4 个烧光 TQ 就再也起不来 |
| `/api/index/kline?code=000001.SH&period=day\|week\|month\|year` | GET | 指数 K 线。返回 `data_date`（K 线自己的最后日期）与 `tail_patched`（尾部是否用实时源补齐）。TDX 不可用时自动改用新浪源，响应里 `source` 标明 `tdx` / `sina` |
| `/api/minute?code=600519.SH&period=1m&count=N` | GET | 单股/板块 K线分时（TDX 本地数据；无数据返回空数组，TDX 不可用 503）|
| `/api/indicator?code=600519.SH&formula=KDJ&arg=9,3,3` | GET | 内置公式指标（MA/KDJ/MACD/BOLL/VOL/RSI/WR/DMA/ASI；白名单外 400，TDX 不可用 503）|
| `/fund` / `/select` | GET | 资金流看板页 / 综合选股页（静态页面）|
| `/api/version` | GET | 版本号 |
| `/api/data/latest` | GET | 最近一个交易日的收盘快照（盘中 `/api/data` 为空时前端回退用）|
| `/api/data/period`、`/api/data/period_compare`、`/api/data/daily_top` | GET | 近 N 日周期对比与每日 TOP 数据（看板"近 6 日"图表）|
| `/api/stock/chart?code=&period=day\|week\|month\|minute&date=YYYYMMDD` | GET | 选股预览侧栏用。返回 `bars`、`prev_close`、`source`、`note`、`available_dates`（分时可选的日期）。分时走新浪 1 分钟线（只保留最近 60 个交易日）|
| `/api/oamv/bands` | GET | 活跃市值（0AMV）多/空头区间色带。**依赖外部仓库 `compass_0amv`（不在本仓库内）**，缺失时返回空数组 |
| `/api/oamv/intraday` | GET | 0AMV 当日分时。同上，依赖外部仓库 |

> `/api/select/summary` 支持 `?date=YYYYMMDD` 查看历史归档（必须是 8 位数字，
> 否则 400）；不带参数读最新的 `logs/selection/*.json`。响应里的 `dates`
> 给出所有可选日期。

## 数据源策略

- **盘中（9:30-11:30, 13:00-15:00 北京时间）**：优先用通达信 TdxQuant；
  当资金流全 0 时自动 fallback 到 akshare（同花顺源）。
- **盘后 / 通达信不可用**：自动走 akshare 兜底。
- 监控 `GET /api/health` 看 `current_source` 字段（`tdx` / `akshare` / `mixed(tdx+akshare)`）。

## 浏览器打开后常见情况

- **绿点 + "交易中"**：通达信在工作，资金流正常。
- **红点 + "非交易时段"**：当前北京时间不在交易时段（盘前/午休/收盘后），
  看板表格仍会显示最近一次快照，但趋势图只有历史点。
- **"❌ 数据获取失败"**：`fetch('/api/data')` 失败，通常是后端未启动或端口冲突；
  先看 `logs\dashboard.log`(业务日志)与 `logs\dashboard.stderr.log`(未捕获异常)。

## 详细变更与维护日志

见 [`LOG.md`](LOG.md)，包含：

- 完整文件清单
- 19 + 13 + 5 项代码改造清单（含行号 + 修复）
- 11 个 HTTP 接口、4 个后台线程、数据流时序
- 7 个环境变量、3 种集成方案
- 8 个常见问题排查指南
- 安全审查清单（公网部署前必做）
- 已知遗留问题 + 技术债登记

## 自动同步到 GitHub + Gitee

`tools/auto_sync.py` 监控目录变动,debounce 5 分钟后自动 commit + push 到双 remote。

### 触发阈值(可在 `tools/auto_sync.py` 顶部修改)
- `MIN_FILES = 1`  (至少 1 个文件变动)
- `MIN_LINES = 10` (或至少 10 行 diff)
- `DEBOUNCE_SECONDS = 300` (变动后 5 分钟无新变动才提交)

### 三种使用方式

**1. 一次性手动同步**
```bash
tools\sync_once.bat
```

**2. 后台服务(本次会话内)**
```bash
tools\start_sync.bat
```
日志:`logs\auto_sync.log`

**3. Task Scheduler 开机自启(推荐)**
普通用户直接跑(不需要管理员权限):
```bash
tools\install_task.bat
```
等价于 `tools\install_keepalive.bat`,会注册下面两张表里的全部任务。
卸载：`python tools\install_keepalive.py --uninstall`

---

## 自动守护(keepalive)

看板是长驻服务,进程会被重启/崩溃/断网带走。`tools/dashboard_watchdog.py`
是一个幂等的"体检 + 修复"脚本,由计划任务定时调用。

| 任务/自启项 | 触发 | 作用 |
|---|---|---|
| `Stock_Dashboard_KeepAlive` | 每 5 分钟 | 体检 + 修复(见下) |
| `Stock_Dashboard_Startup` (HKCU Run) | 用户登录时 | 拉起通达信 + 看板 |
| `Stock_Dashboard_AutoSync` | 每 5 分钟 | 自动 commit/push(自带单实例锁) |
| `Stock_Dashboard_AutoSync` (HKCU Run) | 用户登录时 | 同上 |

keepalive 的行为矩阵:

| 看板(8765) | 通达信 | 动作 |
|---|---|---|
| 活 + `tdx_health=ok` | — | 静默,只在 `logs\keepalive.log` 写心跳 |
| 活 + `tdx_health=fail` | 未登录 | 不重启(重启无用),日志提示手动点登录 |
| 活 + `tdx_health=fail` | 已登录 | 连续 3 次(15 分钟)→ 重启看板进程 |
| 死 | 死 | 拉起通达信 → 自动点登录 → 等 TQ 就绪 → 拉起看板 |
| 死 | 活 | 自动点登录(若需要) → 等 TQ 就绪 → 拉起看板 |

几个关键点:

- **通达信每次启动都停在登录框**,keepalive 会用 `WM_COMMAND` 触发登录对话框的
  默认按钮(`tools/tdx_login.py`),无需人工点击。
- **看板进程在 TQ 未就绪时启动会被"毒化"** —— 进程内 `tq.initialize` 一旦失败就
  再也连不上,只能重启进程。所以 keepalive 会先用独立子进程探测 TQ 就绪,
  再拉看板。
- **限流**:15 分钟内最多重启 3 次(挡住崩溃循环的秒级重启)+ 1 小时内最多 10 次(防缓慢抖动)。
  旧版只看"1 小时内绝对次数",早上的重启记录会一直占着预算,导致看板稳定运行后
  一次正常杀进程也拉不起来。
- **TQ 槽位会被"烧掉"**:通达信每个 mode(0/1/2/3) 只有一个槽位,持有它的进程被
  强杀时槽位不释放(下次 `init` 直接返回"返回ID小于0")——每强杀一次看板就烧一个,
  4 个烧光 TQ 就再也起不来。所以重启看板走 `POST /api/shutdown`(仅本机 loopback)
  优雅退出:走 finally 分支 `tdx_client.close()` 正常归还槽位;退不掉才强杀。
  万一槽位真的耗尽(探测失败但通达信已登录),keepalive 会重启通达信客户端重置槽位。
- **人工调试也占预算**:自己手动重启看板几次后,keepalive 会判定为崩溃循环而拒绝拉起。
  用 `python tools\dashboard_watchdog.py --reset-budget` 清空限流计数并立即恢复服务。
- **日志滚动**:业务日志 `logs\dashboard.log` 由看板自己的 RotatingFileHandler 轮转
  (8MB 一代,保留 3 代)。`dashboard.stdout.log` / `dashboard.stderr.log` 是外层重定向的
  应急输出,被看板占用时 Windows 改不了名 —— 此时只告警、**不截断**:截断会让写入方
  偏移量不回退,在文件头留下一整段 NUL 空洞。

常用环境变量(改 `tools\install_keepalive.bat` 或系统环境变量):

| 变量 | 默认 | 说明 |
|---|---|---|
| `DASHBOARD_LOG_MAX_BYTES` | `8388608` | 日志滚动阈值(看板 `dashboard.log` 与 keepalive 共用) |
| `DASHBOARD_LOG_KEEP` | `3` | 保留几代日志 |
| `DASHBOARD_TDX_FAIL_THRESHOLD` | `3` | TQ 连续异常几次才重启看板 |
| `DASHBOARD_MAX_RESTARTS_BURST` | `3` | 突发窗口内最多重启次数(崩溃循环保护) |
| `DASHBOARD_RESTART_BURST_WINDOW` | `900` | 突发窗口秒数(默认 15 分钟) |
| `DASHBOARD_MAX_RESTARTS_PER_HOUR` | `10` | 每小时最多重启次数(防缓慢抖动) |
| `DASHBOARD_MAX_TDX_RESTARTS_PER_HOUR` | `1` | 槽位耗尽时重启通达信客户端的次数上限 |

### 手动控制已注册任务
```cmd
schtasks /run  /tn "Stock_Dashboard_KeepAlive"   :: 立即体检一次
schtasks /end  /tn "Stock_Dashboard_KeepAlive"   :: 停止当前实例
schtasks /delete /tn "Stock_Dashboard_KeepAlive"  :: 取消注册
python tools\install_keepalive.py --uninstall      :: 卸载全部任务与自启项
```

## 已知风险

| 风险 | 触发 | 缓解 |
|---|---|---|
| 通达信客户端不可用 | 没装 TdxW.exe | 设置 `TDX_HOME` 指向现有安装；否则看板走 akshare 兜底 |
| 通达信停在登录框 | 客户端每次启动都要点一次登录 | keepalive 会自动点(`tools/tdx_login.py`)；没装 keepalive 就手动点一下 |
| 看板进程活着但 TQ 连不上 | 进程在 TQ 未就绪时启动，状态被"毒化" | keepalive 检测到连续 3 次异常会重启看板；手动可 `stop_dashboard.bat` 后重启 |
| 8765 端口冲突 | 旧实例未清 | `Get-NetTCPConnection -LocalPort 8765 -State Listen` 查 PID 后 `Stop-Process` |
| ECharts 渲染失败 | `echarts.min.js` 缺失 | 已预下载到同目录；如需恢复 CDN 引用，编辑 `dashboard.html` 头部 `<script>` |
| 0.0.0.0 暴露公网 | 共享/容器网络 | `DASHBOARD_BIND=127.0.0.1` 或经反向代理 |
| 公司代理 | 默认清代理导致外网拉取失败 | 启动前 `set DASHBOARD_KEEP_PROXY=1` |
| 飞书推送未生效 | `.env` 没配通道凭据 | `python tools/feishu_test.py --status` 看通道；日志在 `logs/feishu.log` |
| 飞书发不出去（本机网络） | `open.feishu.cn` 间歇性不通 | 推送是异步的，不通也**不影响**看板与告警监测；恢复后自动重试 |

## 迁移历史

- 2026-08-08：从 `C:\Users\openclaw\` 根目录接管，迁入当前目录。
- 2026-09-05：watchdog 已重写解决路径漂移——权威版为 `tools/dashboard_watchdog.py`
  （路径自定位，env 对齐 `start_dashboard.bat`），`.hermes` 下两份旧副本改为
  thin wrapper 转发调用，hermes cron 注册无需变更。

## 不在本项目内

- 飞书的**汇总/排行**脚本（`stock_flow_summary.py`、`stock_flow_rank.py`）——
  本仓库自己带的是**逐条异动 + 系统事件**推送（`feishu_push.py`）
- 通达信客户端二进制（仍装在 `C:\new_tdx64`）
- Hermes 框架（`.hermes\`）