# 数据接口（给外部研究项目）

tsen 只管采集、检测、推送；量化回测、事件研究、模型训练放在单独的项目里（作者的是 `~/Documents/tickersentinel-research`），
通过 `tsen export` 导出的文件拿数据。研究项目**不 import tickersentinel**：两边的依赖版本互不牵制，tsen 改内部实现也不会碰坏研究。

这份文档就是两边的约定。改了导出的列（增删、改名、改含义）要：同步改这里、改 `jobs/export.py` 的 `SCHEMA_VERSION`、
补 `tests/test_export.py`。只加列不算破坏，可以不升版本，但要写进这里。

## 怎么导出

```bash
tsen export events --out DIR            # 重跑检测得到事件表，顺带导出这些事件用到的分钟线和日收盘（--no-prices 不带）
tsen export events --days 20 --symbols MU,SNDK --out DIR
tsen export bars --symbols MU,SOXX --since 2026-11-01 --out DIR
tsen export night --symbols MU,SNDK --out DIR   # 美股夜盘的正股成交（不带 --symbols 时取过的全部代码）
tsen export daily --symbols MU,000660.KS --days 250 --out DIR
tsen export alerts --out DIR            # 主库里实盘推过的异动（含当时的归因、事后标注）
tsen export messages --since 2026-12-01 --out DIR
tsen export briefs --out DIR            # 简报全文（盘前 / 收盘 / 周报）
tsen export attributions --out DIR      # 每次归因的输入和原始输出（当时取到的新闻、提示词、模型；2026-12-23 起）
```

- 默认输出到数据目录下的 `data/export/`；文件名固定（`events.csv`、`bars.csv.gz`、`night.csv.gz`、`daily.csv`、`alerts.csv`、`messages.csv`、
  `briefs.csv`、`attributions.csv`），同名覆盖。
- 全部只读：分钟线库、主库用 SQLite 的只读模式打开；不写库、不推送、不同步飞书。`tsen run` 开着也能导（盯盘停着时，只读打开 WAL 库会在库旁边
  留下 `-wal` / `-shm` 两个辅助文件，这是 SQLite 的行为，不改数据）。
- `events`、`daily` 要取日线（Yahoo + Alpaca 官方收盘），会联网；其余只读本地库。
- **对着正式运行的那个数据目录导**。作者的正式运行在 macOS app 的数据目录（`~/Library/Application Support/TickerSentinel`，2026-12-12 起；
  项目文件夹的 `data/` 停在那一天，只当备份），研究项目这样调用，一定带 `--out`（否则写进 app 数据目录的 `data/export/`）：
  ```bash
  tsen export events --out <研究项目的目录>
  TICKERSENTINEL_HOME="$HOME/Library/Application Support/TickerSentinel" .venv/bin/tsen export events --out <研究项目的目录>
  ```
  第一种是 app 菜单栏“安装命令行工具…”装的 `tsen`，固定用 app 的数据目录；第二种用开发中的代码，在 tsen 的项目文件夹里跑，不要在 git worktree 里跑（tsen 会拒绝读 app 的数据目录；worktree 里用 `tsen sandbox` 的副本导）。不用 app、直接从源码运行时，
  在 tsen 的项目目录里 `.venv/bin/tsen export ... --out <研究项目的目录>`。导出的 manifest 里 `tsen_version` / `tsen_commit` 记的是跑导出的那份代码。

每个文件旁边有一个 `<名字>.manifest.json`：

| 字段 | 含义 |
|---|---|
| `schema_version` | 这份约定的版本（现在是 2：2026-12-23 起 bars 的 `session` 多了 perp，新增 hourly） |
| `kind` | events / bars / night / daily / alerts / messages / briefs / attributions |
| `rows`、`columns` | 行数、列名 |
| `created_utc` | 导出时刻 |
| `tsen_version`、`tsen_commit` | 导出时 tsen 的版本和 git 提交（不是源码检出时——macOS app、`uv tool install`——`tsen_commit` 为空，看 `tsen_version`） |
| `params` | 导出参数（days、since、symbols） |
| `nights` | 只有 night：取过的每一晚（`symbol`、`session_day`、`rows`、`sip_rows`、`boats_rows`），含一根都没有的——分清“没成交”和“没取过” |
| `rules` | 只有 events：每个代码当时用的检测参数（`Settings.rules_for`），阈值改了以后对得上是哪一版 |

## 通用约定

- `*_utc` 列：ISO 8601 的 UTC 时刻（`2026-12-01T15:00:00+00:00`）。`day`、`session_day`：交易日日期（当地，`YYYY-MM-DD`）。
- 以 `_pct` 结尾的是百分数（−2.8 表示 −2.8%）；`move_pts` 是“参照价的百分点”（见 events）。
- 伪代码：`basket:<主题>`（同业篮子，`basket:<主题>:-<代码>` 是不含那只的留一法篮子）、`night:<主题>:<交易所>`（夜间信号篮子）。
  它们不能去数据源取，要用成分（`*_members` 列，分号分隔）等权算。

## events.csv：重跑检测得到的异动

用本地分钟线库（`data/bars.sqlite3`）当行情源，按**当前配置**的检测规则重跑（和实盘同一套代码、无前视；
`tests/test_export.py` 核对过和直接回放一条不差）。每次“会推送的异动”一行，**只有检测那一刻就知道的特征**，不含之后的走势。
默认回放库里能覆盖的全部交易日，扣掉开头 6 天（估基线要用前 5 个同类段）。

| 列 | 含义 |
|---|---|
| `symbol`、`name` | 代码、显示名 |
| `symbol_members` | 真实代码：普通代码就是它自己；夜间篮子是成分，分号分隔 |
| `session_day` | 所属交易日（夜盘属于它后面那个交易日） |
| `segment` | regular / pre / post / night / exchange / cme / utc |
| `segment_key` | 冷却和档位用的段标识（参照价相同的段共用） |
| `segment_open_utc`、`segment_close_utc` | 这一段的起止 |
| `ts_utc` | 检测时正在形成的那根 K 线的起点（检测发生在这一分钟里；这根 K 线收完是 `ts_utc` + 1 分钟） |
| `rule` | 标题触发：rapid（急涨急跌）/ day（全天累计）/ idio（个股特异） |
| `direction` | +1 涨 / −1 跌 |
| `window_minutes` | rapid：哪一档窗口（5 / 15 / 30 / 60）；idio：窗口 |
| `move_pts` | 这一波从起点（高点或低点）到现价走了几个点（参照价的百分点，跌为负） |
| `z` | rapid：r / (σ_1m·√w) |
| `level_pct` | day：越过的最高一档（正数） |
| `anchor_pct`、`anchor_kind`、`anchor_utc` | 起点较参照价的涨跌、起点在哪一段、起点时刻（day 从参照价算起时为空） |
| `move_minutes` | 从起点到现在用了几分钟 |
| `triggers` | 这次的全部触发，`规则:方向:幅度`，竖线分隔 |
| `day_change_pct` | 现价较参照价（昨收；盘后是当天收盘） |
| `price`、`prev_close` | 检测时的价、参照价 |
| `benchmark`、`benchmark_members` | 板块基准（ETF 或篮子）、它的真实成分 |
| `beta` | 前 60 个交易日日收益对基准的 β |
| `benchmark_move_pct`、`abnormal_move_pct` | 同一窗口基准的涨跌、扣掉 β × 基准后的部分 |
| `sector_share` | \|β × 基准涨跌\| / \|涨跌\|：板块带动的比例 |
| `volume_ratio` | 窗口成交量 / 历史同时段中位数（缺数据为空） |
| `escalation` | 幅度扩大一倍、突破了冷却 |
| `min_into_segment`、`min_to_close` | 距这一段开始、结束几分钟 |
| `nth_today` | 这个代码这个交易日的第几次异动（不分方向） |

注意：实盘推过的异动在 `alerts.csv`，和这里会有少量差别（实盘有取数失败、延迟、正在形成的 K 线后来又改了价……）。
研究规则用 events（覆盖更长、口径一致），核对实际推送用 alerts。

## bars.csv.gz：分钟线

| 列 | 含义 |
|---|---|
| `symbol` | 代码 |
| `ts_utc` | K 线起点；这根 K 线的收盘是 `ts_utc` + 1 分钟时的价 |
| `open`、`high`、`low`、`close`、`volume` | 价、量（拆股已换算成现在的价格口径） |
| `session` | day（交易所 / Yahoo / Naver / SIP）、night（Hyperliquid 上的美股夜盘合约，存在正股代码下）或 perp（美股休市时的合约，存在合约代码下，见下） |
| `source` | 数据来源：`alpaca_sip`（修补过的美股交易日）/ `yfinance` / `naver_krx` / `naver_nxt` / `hyperliquid` / `hyperliquid_5m` / `hyperliquid_perp` / `hyperliquid_perp_5m`（见下） |

- 1 分钟线。默认不压缩；设了 `bars.keep_minute_days` 时，超过它的已经压成 5 分钟线（`ts_utc` 是 5 分钟的起点；2026-12-11 以前的默认是 120 天，但作者的库那时还没压过）。
- 只有有成交的分钟才有 K 线；盘前盘后、夜盘稀疏。
- 首尔股票开了 Naver 时：正规时段是 KRX、盘前盘后是 NXT（`session` 都是 day）。
- **夜盘的 `hyperliquid_5m` 不是 1 分钟线**：Hyperliquid 的 1 分钟线只保留约 3.5 天，更早的只能取 5 分钟线，摊到每分钟——每 5 分钟一组，
  前 4 根是这 5 分钟的开盘价、第 5 根是收盘价，开高低收相等，量平均分（这样不会提前看到收盘价）。只能当 5 分钟精度用（例如只取 `ts_utc` 分钟数
  除以 5 余 4 的那一根当 5 分钟收盘）。作者的库里是库刚建时补的 10-14～10-28 和 ANT 加进来时补的 12-03～12-16。2026-12-23 以前它们也记成 `hyperliquid`，
  tsen 打开库时按这个样子认出来改了标记（只在可写打开时做，例如 `tsen run`、`tsen bars`；新版本还没写过的库——项目文件夹的旧备份之类——导出时会警告）。
- 夜盘没有成交的分钟没有 K 线（2026-12-23 以前 Hyperliquid 的“占位” K 线——量 0、价格沿用上一根——也存着，LITE 夜里约一半是它，已经删掉）。
- **美股的成交量**：收盘后 tsen 用 Alpaca SIP 把那一天 04:00–20:00 的 K 线整天替换（`source = alpaca_sip`，全市场合并的成交量，盘前盘后都有）。
  还没修过的日子（最近一天、没有 Alpaca key 时）是 Yahoo 的：盘前盘后成交量是 0，盘中会缺一段、再攒到后面某一分钟报出来（假的放量），
  研究成交量时只用 `alpaca_sip` 的行。SIP 的分钟线**不含开盘 / 收盘集合竞价**（Yahoo 记在 09:30、15:59 那两根里）。
- events 顺带导出的范围：事件用到的全部真实代码，从第一次事件的前一天起到现在。
- **`session = perp`：美股休市（周末、节假日）时的合约**（2026-12-23 起，决策 27）。代码是合约自己的（`xyz:SP500`、`xyz:XYZ100`、`xyz:CL`、
  `xyz:GOLD`、`xyz:MU`……，Hyperliquid 上 trade.xyz 的永续合约），只采每段休市前一天 00:00 到最后一天 22:00（美东）：周末 = 周五 00:00 → 周日 22:00。
  标的休市时它是平台自己撮合定价的（标记价限在一个区间里、每次最多动约 0.5%），**不是标的的成交**；量是合约张数。和标的拼接、算周末涨跌时
  按比例（标的休市前最后一根 × 合约从那一刻起的涨跌），不要比水平（有几个基点到几十个基点的基差）。`hyperliquid_perp_5m` 和夜盘的
  `hyperliquid_5m` 一样是摊开的 5 分钟线（1 分钟线只保留约 3.5 天，tsen 停机后补的那截）。用 `--symbols xyz:SP500,ES=F` 这样连同标的一起导出。

## hourly.csv：合约的 1 小时线

上面那些合约（tsen 配置里宏观变量的周末替代合约 + 持仓的同名合约）**全部时段**的 1 小时线（不只周末），从 Hyperliquid 能取到的最早一根
（约 208 天前）起，tsen run 每天补一次。研究“周末合约能不能预测周一跳空”用（分钟线只从 2026-12-23 起积累）。

| 列 | 含义 |
|---|---|
| `symbol` | 合约代码（`xyz:SP500`……） |
| `ts_utc` | 小时的开始 |
| `open`、`high`、`low`、`close`、`volume` | 价、量（合约张数）；没有成交的小时没有行 |
| `source` | `hyperliquid` |

- 不给 `--symbols` 时导出库里全部合约；`--since` 按 `ts_utc` 过滤。

## night.csv.gz：美股夜盘的正股成交

2026-12-06（周日 21:00）起纳斯达克等交易所 23 小时交易。这里是**真实股票**在夜里的成交（Alpaca 的 SIP 和 Blue Ocean ATS），
和 bars 里 `session = night` 的行（Hyperliquid 上的股票合约，实盘检测、网页、events 用的是它）是两套数据，**互不覆盖**；
同一分钟两边都有时价差 MU / SNDK 一般在 10 个基点以内，成交量单位不同（正股是股数，合约是张数）。只有像美股的代码。

| 列 | 含义 |
|---|---|
| `symbol` | 代码 |
| `session_day` | 这一晚属于的交易日（美东 20:00 以后算第二天；周一的夜盘从周日 20:00 起） |
| `ts_utc` | K 线起点（1 分钟） |
| `open`、`high`、`low`、`close` | 价（拆股已换算）；**碎股不算**（和交易所的分钟线规则一样） |
| `volume`、`trades` | 股数、笔数（含碎股） |
| `source` | `alpaca_boats`（美东 20:00–21:00，Blue Ocean ATS）/ `alpaca_sip_lit`（21:00–21:07，只有交易所的成交）/ `alpaca_sip`（21:07–04:00，全市场） |

- 一晚 = 美东 [前一天 20:00, 当天 04:00)。04:00 起属于盘前，在 bars 里。2026-12-07 以前的夜里没有交易所夜盘，不取。
- **21:00–21:07 是重建的**：FINRA 场外报告在 21:00:00–21:00:40（和 21:05 前后）把 20:00–21:00 这一小时所有场外成交一次补报出来，
  直接用 SIP 的分钟线，21:00 那根的高低点是上一小时的整个区间、收盘能差 1–2%。所以这 7 分钟用逐笔去掉场外报告重算：价格干净，
  成交量只有交易所的（偏小）。20:00–21:00 只有 Blue Ocean 的成交（别的 ATS 在这一小时的成交没有）。
- 不要把 `alpaca_boats` 和 `alpaca_sip` 的量相加：Blue Ocean 的成交本来就包含在 SIP 里（这里没有重叠的分钟，只是提醒）。
- 稀疏：只有有成交的分钟才有 K 线。MU / SNDK 21:00 以后几乎每分钟都有；夜里以碎股为主的（例如 LITE）只有 10–30% 的分钟有 K 线。
- 当天美东 08:30 以后才取（迟报的成交可以报到那天 08:15），所以最近一晚要第二天上午才有。`--since` 按 `ts_utc` 过滤（`--since D` 含 D 那一晚）。

## daily.csv：日收盘

| 列 | 含义 |
|---|---|
| `symbol`、`day` | 代码、交易日（当地日期） |
| `close` | 收盘价（美股优先 Alpaca SIP 的官方收盘；拆股换算过、不换算分红） |
| `volume` | 全天成交量（Yahoo 日线，含集合竞价；没有时为空） |
| `exchange` | 交易日历代码（XNYS / XKRX / XTKS / XSHG……；期货、加密货币、汇率为空） |
| `close_utc` | 这一天这个交易所的收盘时刻（含提前收盘）。研究项目判断“事件之后第 k 个收盘”时用它，不需要交易日历 |

## alerts.csv、messages.csv、briefs.csv、attributions.csv：实盘推过的

主库原样导出（`SELECT *`），列见 `storage.py` 的 `_SCHEMA`。要点：

- alerts：`created_at`（入库时刻）、`ts`（K 线时刻）、`triggers_json`、`attribution_text` / `attribution_json`（当时的归因）、
  `label` / `notes`（事后标注，决策 7）、`macro_json`（推送时的宏观快照）、`settled_json`。`--since` 按 `created_at` 过滤。
- messages：每条推送（简报、异动、归因、事件汇总……），`alert_ids` 逗号分隔地关联 alerts.id；`ok = 0` 是没发出去的。
  `--since` 按 `sent_at` 过滤。
- briefs：每份简报（`kind` = premarket / close / weekly / weekend）的标题和全文，`--since` 按 `created_at` 过滤。
- attributions（`attribution_runs` 表，2026-12-23 起才有；之前的归因只有 alerts 里排版后的结果）：每次归因一行。
  - `alert_ids`：JSON 数组，关联 alerts.id。同一主题同时异动、合成一条推送的几只共用一次归因，第一个是为主的那条，其余几只写在提示词的“同一主题同时异动”里。
  - `created_at` / `finished_at`：开始取新闻的时刻 / 归因结束的时刻；`news_start` / `news_end`：取新闻的时间窗口。
  - `news_json`：**当时取到的新闻和公告**（JSON 数组）：落在取新闻窗口里、去重（URL + 标题相似度）之后的全部，不只是交给模型的候选。
    `symbols` 是按别名归到持仓之后的值（例如用 SKHY 代查到的条目记成 000660.KS），不是来源原始的标注。每条有 `n`（提示词里的候选编号，归因证据里的 `#n` 就是它；没进候选的为 null）、
    `key`、`title`、`url`、`published_utc`、`time_precision`（`day` 时 `published_utc` 只是占位，看日期）、`source`、`provider`、`kind`、`lang`、`symbols`、`summary`。
    这一刻取得到，就说明它在这一刻已经能看到（新闻源的发布时间可能晚报或事后改）。
  - `news_errors`：这次哪些新闻源失败了（JSON，`{来源: 错误}`），没有失败为空。
  - `status`：`ok`；`not_json`（模型没按格式答，推送的是原文）；`no_llm`（没配大模型，推送的是按时间列的新闻）；`llm_failed`；`prompt_error`；`render_error`。
    `error` 是出错的说明。没有大模型时也记一行，新闻照样有。
  - `provider`（settings.yaml 里的档案名）、`model`、`system_prompt`、`prompt`、`output`（模型原样输出）、`citations_json`（联网检索的引用）、
    `searches`、`usage_json`、`stop_reason`、`app_version`（当时 tsen 的版本）。
  - **不是每条 alerts 都有对应的行**：跟帖里板块联动的异动（推送挂在同一波第一条下面、以板块因素为主的）不另外归因，
    它的 `attribution_json` 里 `same_wave_as` 是为主那条的 alert id，用那条去找；关掉归因（`attribution.enabled: false`）时、快讯没送达时也没有行。
    这张表 2026-12-23 才有，之前的异动都没有行。
  - 预览（`tsen ask`、`tsen web --preview`）用的主库内存副本里没有这张表的数据：只为省内存，不影响导出。

## 直接读库（不推荐，但可以）

研究项目也可以只读打开 `data/bars.sqlite3`（Python：`sqlite3.connect(Path(...).as_uri() + "?mode=ro", uri=True)`——`as_uri()` 会把 app 数据目录
路径里的空格转义；WAL 模式下和 `tsen run` 同时读写没问题）。
表结构见 `barstore.py` 开头的说明。这样拿不到 events（要重跑检测）和日收盘，也不受这份约定保护（内部表随时可能改）。
