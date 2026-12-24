# 宏观数据、事件日历与存储

[English](../en/data.md) | 中文 · [← README](../../README.md)

## 宏观数据

每条异动推送末尾附一段宏观快照，归因模型也会参考。随时查看：飞书或网页里发 `/macro`，终端里 `tsen macro`。变量在 `macro.indicators` 里增删：

| 变量 | 数据 | 涨跌口径 |
|---|---|---|
| 美债 10 年 / 30 年 | 收益率指数 `^TNX` / `^TYX`，约延迟 15 分钟 | 较昨收，bp |
| 美债 2 年、2s10s 利差 | 美国财政部每日收益率曲线（官方） | — |
| WTI 原油、黄金、白银 | CME 连续合约 `CL=F` / `GC=F` / `SI=F`，约延迟 10 分钟 | 较 24 小时前 |
| 标普 500、纳斯达克 | `^GSPC` / `^IXIC`；美股休市时换成期货 `ES=F` / `NQ=F` | 较昨收；期货较美股收盘 |
| VIX、美元指数、美元/日元、比特币 | `^VIX`、`DX-Y.NYB`、`JPY=X`、`BTC-USD`（比特币不附在异动推送上） | VIX 较昨收，其余较 24 小时前 |

- 每一项的字段：`key`、`name`、`symbol`、`group`、`kind`（`yield` | `price` | `level`）、`ref`（`close` 较上一个交易日收盘 | `24h`）、
  `off_hours_symbol` / `off_hours_name`（美股休市时换成的期货或 ETF，例如费城半导体 `^SOX` → `SOXX`）、`in_alert`（是否附在异动推送上）、
  `night_proxy`（收益率夜里用哪个国债期货补，默认 `auto`）、`exchange`（海外指数在哪个交易所交易，例如 `XKRX`：
  `ref: close` 时按当地的交易日取昨收；`.KS`、`.SZ` 这类后缀和 `^KS11`、`^N225`、`^HSI` 等常见指数会自动推断，不用写）。
- 开关：`macro.attach_to_alerts`、`timeout_seconds`（推送时最多等 10 秒，取不到就不附）、`cache_seconds`（60）、`treasury_curve`。
- 涨跌只用分钟线算，不用日线：期货换月时日线和分钟线是不同合约，用日线会算出假的大涨大跌。快照连同异动一起入库（`alerts.macro_json`）。
- 和某个板块有关的指标（例如光模块的美元/离岸人民币、创业板指）写在主题的 `indicators` 里，只附在这个板块的异动上，`/macro` 里单列“板块指标”。

**议息预期**（`macro.fed_odds`）：市场押下一次议息加 / 降多少。CME FedWatch 本身不让抓，所以用 Yahoo 的 30 天联邦基金期货（ZQ，约延迟 10 分钟）
按 CME 的方法自己算，当前目标区间取自纽约联储，Kalshi 的议息市场作对照，都不要 key。异动推送的宏观段落末尾一行（下一次会议），
`/macro` 和 `tsen macro` 里每次会议一行，网页宏观页有概率表和走势图。设置：`enabled`、`meetings`（算接下来几次，默认 4）、
`in_alert`（是否附在异动推送上）、`kalshi`（是否取 Kalshi）。

## 事件日历收集什么

都在 `settings.yaml` 的 `events` 里增删：

- **公司**：持仓、它们的海外主上市代码，以及生效主题里的 `peers` 和 `catalysts`（示例里就是光模块同业、英伟达、Arista、博通、云厂商……）。
  和主题无关、但也想收集的公司写在 `events.related`。来源：
  - 财报日：yfinance（全部代码，多为估计）、日本交易所集团「決算発表予定日」（东京上市，官方）、SEC 6-K（外国发行人公告的业绩发布 / 电话会时间）、韩国 DART 申报的业绩说明会时间（首尔代码，需要 `OPENDART_API_KEY`）、Finnhub（有 key 时）；
  - 内部人拟减持（只看持仓）：SEC Form 144（≥ 100 万美元，`insider_sale_min_usd`）；首尔持仓看韩国 DART 的内部人交易计划（需要 `OPENDART_API_KEY`）；
  - 新股解禁（`events.sources.sec_lockup`，只看持仓）：刚上市的股票，从 SEC 招股书的解禁表里读每一批的时间和股数上限；“财报后第 N 天”的批次
    跟着财报日自动重算。招股书没有这张表的只记一个到期日、标“预计”；解析不出来的不猜，提醒一次并附招股书链接；
  - 指数调整（`events.sources.index_changes`，只看持仓）：被纳入 / 移出标普 500 / 400 / 600（官方新闻稿，已确认）、纳斯达克 100 和罗素 1000
    （至少两家媒体的标题，标“预计”）。日期记的是被动资金换仓那天（生效日前一个交易日的收盘）；
  - 手工录入：`events.manual`（增发的锁定期到期、股东大会等）。
- **宏观**（`events.macro`，都来自官方日程，不需要 key）：

  | 配置项 | 内容 | 来源 |
  |---|---|---|
  | `fed` | `fomc` 议息决议 + 记者会（标注带点阵图的会议）、`minutes` 纪要、`chair` 主席讲话与国会证词；可加 `beige_book` | 美联储 |
  | `us_data` | `cpi` `ppi` `jobs`（非农）`jolts`：BLS，需要 `BLS_USER_AGENT`；`pce` `gdp`：BEA；`retail_sales`：人口普查局；可加 `eci`、`durable_goods` | 各机构的发布日程 |
  | `treasury_auctions` | 长端国债拍卖，默认 `[10Y, 20Y, 30Y]` | 美国财政部 |
  | `boj` | 日本央行议息 | 日本央行 |
  | `korea_exports` | 韩国月度出口与前 20 天出口 | 按惯例推算，标为“预计” |
  | `opex` | 美股月度期权到期 | 按交易所日历推算 |
  | `us_market` | 美股休市与提前收盘 | 交易所日历 |
  | `index_rebalance` | 标普 / 纳斯达克 100 季度调仓、罗素半年度重组、MSCI 季度调整 | 按规则推算；MSCI 用官网公布的日期 |

- 每晚汇总：明天的事件 + 上次以来的新增 / 改期 / 确认 + 未来 14 天（宏观、公司分开列）。估计日期只报 45 天以内的变化（远期估计改得勤，不打扰）；
  宏观日程提前很久就排好了，所以“新增”不单独提醒，只提醒改期。
- 异动归因时，模型会看到异动前 24 小时内发生的日程（例如盘前刚公布 CPI、昨晚同业发了财报）和接下来 24 小时的日程。
- 收集未来 100 天（`events.lookahead_days`），季度财报间隔约 91 天，所以每家的下一次财报都在库里。

## 数据与存储

| 内容 | 来源 | 费用 |
|---|---|---|
| 分钟线、日线（主源、海外） | Yahoo Finance（yfinance） | 免费，非官方接口；1 分钟线只保留约 30 天 |
| 行情兜底、日线官方收盘价 | Alpaca（实时 IEX / 15 分钟以前的 SIP） | 免费账户（可选） |
| 美股夜盘（美东 20:00–04:00） | Hyperliquid 上 trade.xyz 的股票永续合约 | 免费公开接口，不要 key；只读行情，本项目不交易 |
| 首尔分钟线、报价（可选，`sources.prices.korea: naver`） | Naver 证券 | 免费，**非官方**接口，可能随时失效 |
| 议息概率 | Yahoo 的 30 天联邦基金期货、纽约联储 Markets API、Kalshi 公开行情接口 | 免费，不要 key |
| 美国国债收益率曲线 | 美国财政部 | 免费，官方 |
| 公司新闻、财报日历 | Finnhub | 免费 key（可选） |
| 英 / 韩 / 中新闻 | Google News RSS | 免费 |
| 美股公告、Form 144、6-K、招股书里的解禁安排 | SEC EDGAR | 免费，需要联系邮箱 |
| 财报日 | yfinance、日本交易所集团 | 免费 |
| 指数成分调整 | 标普道琼斯指数公司新闻稿、Google News 标题（纳斯达克 100、罗素 1000）、MSCI 调整日期 | 免费 |
| 宏观日程 | 美联储、BLS、BEA、人口普查局、美国财政部、日本央行；期权到期、休市按交易所日历推算 | 免费 |
| 简报、归因、事件汇总、对话 | 本机 LM Studio（默认）/ Claude / OpenAI | 本地免费；云端按用量计费 |

**`data/` 里有什么**（整个目录不进 git）：

- `tickersentinel.sqlite3`：主库。异动与归因（`alerts`，也是一份事件研究数据集，`label` / `notes` 两列留给事后标注）、事件日历、简报、
  推送记录（`messages`）、对话、飞书同步的映射。
- `bars.sqlite3`：分钟线库（见下）。两个库旁边的 `-wal` / `-shm` 是 SQLite 的工作文件。
- `outbox.log`：推送渠道实际是终端时的推送内容。
- `scope_history/`：`tsen scope` 改动前的备份；`scope_candidates/`：Claude Code 准备的联动候选。

**本地分钟线库**（`storage.bars_path`）：

- 存什么：基础宏观变量和生效主题的板块指标，加上持仓、基准、同业、夜间信号。改了监控范围，新代码自动开始存。
- 怎么存：`tsen run` 每 120 秒（`bars.collect_seconds`）增量采集一次；新代码在后台补最近 29 天（`bars.backfill_days`）。
  白天用 Yahoo，美股夜盘用 Hyperliquid；美股休市（周末、节假日）时另采 Hyperliquid 合约（`bars.weekend`）。财政部收益率曲线每 12 小时取一次，保留 2 年（`bars.treasury_years`）。
  1 分钟线默认一直保留（免费来源大多只给最近几十天，过后补不回来）；设了 `bars.keep_minute_days` 时，超过它的每天压成 5 分钟线（省约 3/4 的空间）。纯程序，不用大模型，也不需要开着网页。
- 占多大：作者的库在补了 29 天、又运行一周后约 41 MB。
- `bars.enabled: false` 关掉采集。

**断网、限流、电脑睡眠时**：单个数据源失败不会让整体停下，上层自动降级（行情换兜底、宏观快照取不到就不附、日历沿用上次的结果）。
分钟线采集里失败的代码下一轮从断掉的地方重取，恢复后自动补上；`tsen run` 停了一阵也一样，下次运行时补上空档（最多 29 天）。
休眠期间的异动无法补测，醒来后检测接着跑；错过的简报和汇总由看门狗补发。没开 `tsen run` 时数据不会自动更新，
用 `tsen bars --backfill` 或网页上的“现在补抓”。
