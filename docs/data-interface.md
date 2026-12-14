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
tsen export daily --symbols MU,000660.KS --days 250 --out DIR
tsen export alerts --out DIR            # 主库里实盘推过的异动（含当时的归因、事后标注）
tsen export messages --since 2026-12-01 --out DIR
```

- 默认输出到数据目录下的 `data/export/`；文件名固定（`events.csv`、`bars.csv.gz`、`daily.csv`、`alerts.csv`、`messages.csv`），同名覆盖。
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
| `schema_version` | 这份约定的版本（现在是 1） |
| `kind` | events / bars / daily / alerts / messages |
| `rows`、`columns` | 行数、列名 |
| `created_utc` | 导出时刻 |
| `tsen_version`、`tsen_commit` | 导出时 tsen 的版本和 git 提交（不是源码检出时——macOS app、`uv tool install`——`tsen_commit` 为空，看 `tsen_version`） |
| `params` | 导出参数（days、since、symbols） |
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
| `session` | day（交易所 / Yahoo / Naver / SIP）或 night（Hyperliquid 上的美股夜盘合约） |
| `source` | 数据来源：`alpaca_sip`（修补过的美股交易日）/ `yfinance` / `naver_krx` / `naver_nxt` / `hyperliquid` |

- 1 分钟线。默认不压缩；设了 `bars.keep_minute_days` 时，超过它的已经压成 5 分钟线（`ts_utc` 是 5 分钟的起点；2026-12-11 以前的默认是 120 天，但作者的库那时还没压过）。
- 只有有成交的分钟才有 K 线；盘前盘后、夜盘稀疏。
- 首尔股票开了 Naver 时：正规时段是 KRX、盘前盘后是 NXT（`session` 都是 day）。
- **美股的成交量**：收盘后 tsen 用 Alpaca SIP 把那一天 04:00–20:00 的 K 线整天替换（`source = alpaca_sip`，全市场合并的成交量，盘前盘后都有）。
  还没修过的日子（最近一天、没有 Alpaca key 时）是 Yahoo 的：盘前盘后成交量是 0，盘中会缺一段、再攒到后面某一分钟报出来（假的放量），
  研究成交量时只用 `alpaca_sip` 的行。SIP 的分钟线**不含开盘 / 收盘集合竞价**（Yahoo 记在 09:30、15:59 那两根里）。
- events 顺带导出的范围：事件用到的全部真实代码，从第一次事件的前一天起到现在。

## daily.csv：日收盘

| 列 | 含义 |
|---|---|
| `symbol`、`day` | 代码、交易日（当地日期） |
| `close` | 收盘价（美股优先 Alpaca SIP 的官方收盘；拆股换算过、不换算分红） |
| `volume` | 全天成交量（Yahoo 日线，含集合竞价；没有时为空） |
| `exchange` | 交易日历代码（XNYS / XKRX / XTKS / XSHG……；期货、加密货币、汇率为空） |
| `close_utc` | 这一天这个交易所的收盘时刻（含提前收盘）。研究项目判断“事件之后第 k 个收盘”时用它，不需要交易日历 |

## alerts.csv、messages.csv：实盘推过的

主库原样导出（`SELECT *`），列见 `storage.py` 的 `_SCHEMA`。要点：

- alerts：`created_at`（入库时刻）、`ts`（K 线时刻）、`triggers_json`、`attribution_text` / `attribution_json`（当时的归因）、
  `label` / `notes`（事后标注，决策 7）、`macro_json`（推送时的宏观快照）、`settled_json`。`--since` 按 `created_at` 过滤。
- messages：每条推送（简报、异动、归因、事件汇总……），`alert_ids` 逗号分隔地关联 alerts.id；`ok = 0` 是没发出去的。
  `--since` 按 `sent_at` 过滤。

## 直接读库（不推荐，但可以）

研究项目也可以只读打开 `data/bars.sqlite3`（Python：`sqlite3.connect(Path(...).as_uri() + "?mode=ro", uri=True)`——`as_uri()` 会把 app 数据目录
路径里的空格转义；WAL 模式下和 `tsen run` 同时读写没问题）。
表结构见 `barstore.py` 开头的说明。这样拿不到 events（要重跑检测）和日收盘，也不受这份约定保护（内部表随时可能改）。
