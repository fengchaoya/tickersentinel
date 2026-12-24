# 配置

[English](../en/configuration.md) | 中文 · [← README](../../README.md)

用 macOS app 的，日常的配置都在界面里改：大模型、推送（含飞书绑定）、数据源的 key、定时任务、高级选项在“盯盘设置…”（网页的 `/settings`），
持仓和板块联动在“持仓”页，警报阈值在“灵敏度”页；第一次用有首次向导。从源码运行的同样能用这几页（`tsen run` 的网页，或 `tsen web --setup`）。
这一篇写的是配置文件本身，给想手改、想知道每一项在哪的人。

## 配置文件分三处

| 文件 | 写什么 |
|---|---|
| `config/assets.yaml` | 持仓（以及只盯盘、不算持仓的资产）、每只的新闻检索词和备注、警报灵敏度（按资产类别给默认值，单个资产可以覆盖） |
| `config/themes/<主题>.yaml` | 板块联动，一个板块一个文件：板块基准、同业、夜间信号、相关公司、板块新闻检索词、板块指标。同一板块的持仓共用 |
| `config/settings.yaml` | 与具体股票无关的设置：时区、简报时间、检测频率与冷却、事件日历、基础宏观变量、数据源、大模型、推送渠道、网页、分钟线库 |

示例里生效的主题是「光模块」（`optics.yaml`，LITE 引用它）；「存储芯片」（`memory.yaml`，首尔 / 东京的夜间信号都写好了）是备用模块，
没有持仓引用它，所以不生效。想试试，去掉 `assets.yaml` 里 MU 那几行的注释即可。`tsen scope` 一屏看完现在的监控范围。

所有字段写错名字都会直接报错（不会悄悄忽略）。`assets.yaml` 和 `themes/` 改了以后，正在运行的 `tsen run` 一分钟内自动读到，
推一条“监控范围已更新”。`settings.yaml` 和 `.env` 也是一分钟内读到：大模型、简报 / 汇总时间、归因和对话开关这类立即生效，
其余（时区、推送渠道、数据源、检测参数、网页端口……）要重启 `tsen run`，网页顶部会提示“N 项改动要重启盯盘才生效”。
写错了读不通时，`tsen run` 照旧按原来的配置跑并提醒一次；盯盘停着时网页的配置修复页（`/setup/repair`）能撤销最近一次修改或直接改原文。

**用自己的持仓**：把 `config/` 整个复制成 `config.local/`（已在 `.gitignore` 里），让程序读那一份。这样持仓不会随 git 公开，
拉取更新时也不会和示例配置冲突；`tsen scope add / tune` 也写到那里。

```bash
cp .env.example .env                      # 还没有 .env 的话
cp -R config config.local
# 然后把 .env 里 TICKERSENTINEL_SETTINGS=config.local/settings.yaml 那一行的注释去掉
```

读哪份配置：命令行 `tsen --config 路径` > 环境变量 `TICKERSENTINEL_SETTINGS`（可以写在 `.env` 里）> `config/settings.yaml`。
`assets.yaml` 和 `themes/` 默认和 settings.yaml 在同一个目录，也可以用 `TICKERSENTINEL_ASSETS` / `TICKERSENTINEL_THEMES` 单独指定。
环境变量里的相对路径按数据文件夹（`.env` 所在的目录，怎么确定见[命令行版 / 从源码运行](command-line.md#安装)）算，`--config` 的相对路径按当前目录算。

## 密钥：`.env`

密钥和个人信息只放项目根目录（数据文件夹）的 `.env`（不进 git；`.env.example` 是空白模板）。等号后面直接填值；也可以在网页设置页的
“大模型”“推送”“数据源”几组里填（写回 `.env`、权限 600、不留备份；页面只显示填没填和末 4 位，每个 key 旁边有“测试”）。
**都不填也能运行**，对应功能自动跳过或降级：

| 变量 | 用途 | 不填会怎样 |
|---|---|---|
| `SEC_EDGAR_USER_AGENT` | SEC 要求请求头带联系方式，填“项目名 + 你的邮箱” | 用占位邮箱，SEC 可能限流或拒绝 |
| `BLS_USER_AGENT` | 美国劳工统计局（BLS）发布日程的请求头，格式同上（可以和 SEC 那行一样） | 日历里没有 CPI、PPI、非农、JOLTS 的公布时间；问“下周有没有 CPI”时机器人会答没有。`tsen check` 会提示 |
| `FEISHU_APP_ID` / `FEISHU_APP_SECRET` / `FEISHU_CHAT_ID` | 飞书推送与对话（三项都要）；日历 / 多维表格同步只要前两项 | 推送退回终端打印，不能在手机上提问 |
| `FEISHU_OWNER_OPEN_ID` | 可选：`FEISHU_CHAT_ID` 是群时，机器人只回答这个人（你的 open_id，`ou_` 开头，`tsen feishu setup` 会打印；不是 `ou_` 开头的会警告并忽略）；也作为日历 / 多维表格共享的对象 | 单聊不用填；群聊时用已记下的 open_id（`--open-id` 指定过的，或 `tsen feishu setup` / `tsen run` 在单聊里收到你的消息时记下的），都没有时群里的消息一律忽略 |
| `FINNHUB_API_KEY` | 公司新闻、财报日历（finnhub.io，免费注册；免费档不覆盖首尔代码，有美国 ADR 的用 ADR 代查） | 少一个新闻源；财报日照样从 yfinance 拿 |
| `ALPACA_API_KEY_ID` / `ALPACA_API_SECRET_KEY` | 行情兜底（Yahoo 出错或缺代码时补上）、日线换成官方收盘价（alpaca.markets，免费账户） | 只用 Yahoo，不设兜底 |
| `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` | 云端大模型，要在 `llm.tasks` 里选用才会调用 | 只用本地模型 |
| `OPENDART_API_KEY` | 韩国 DART 公告（opendart.fss.or.kr，免费申请）：首尔代码（.KS / .KQ）的公告、业绩说明会时间、内部人交易计划 | 首尔股票没有公告条目，财报日只有 yfinance 估计（有美国 ADR 的另有 SEC 6-K 的确认时间）；`tsen check` 会提示 |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` | 还没实现，留空 | — |
| `TICKERSENTINEL_SETTINGS` | 可选，指向自己的配置（见上） | 读 `config/settings.yaml` |

## `settings.yaml` 里常改的

| 段 | 默认值 |
|---|---|
| `timezone` | 本地时区（IANA 名称）。示例写的是 `America/New_York`，先改成你自己的（首次向导会按电脑的时区预填）。影响简报、事件刷新和每晚汇总的时间，“明天”是哪天，推送和网页上显示的时间，飞书多维表格的时区。异动检测按各交易所自己的日历，和它无关 |
| `briefs` | 盘前 07:30（只在交易日）、收盘后 15 分钟（提前收盘日跟着提前）、周报周六 09:00（有建议时末尾附“联动体检”）；周末简报 `weekend`：美股连续休市至少 2 天（周末、连着周末的长假）时，在美股夜盘重开前 150 分钟（最后一个休市日美东 17:30）发 |
| `monitor` | 每 60 秒检测一次（`interval_seconds`）；同主题合并推送 10 分钟（`merge_minutes`，0 = 每只单独推）；冷却 15 分钟等检测参数在 `monitor.price` |
| `events` | 每天 06:40、18:30 刷新，20:00 汇总；收集未来 100 天（`lookahead_days`）；宏观日程 `events.macro`；手工录入 `events.manual` |
| `macro` | 基础宏观变量 `indicators`；议息概率 `fed_odds`（默认开，见[宏观数据](data.md#宏观数据)） |
| `sources` | 行情主源 yfinance、兜底 Alpaca（`sources.prices`）；首尔股票 `sources.prices.korea: yfinance \| naver`（见下）；夜盘 `sources.night.provider: hyperliquid`（`none` 关掉）；新闻源 |
| `llm` | 大模型供应商 `providers` 和每个任务用哪个 `tasks`（见下） |
| `notify` | 推送渠道 `provider: console \| feishu`；`feishu_domain: feishu \| lark`；飞书同步 `feishu_sync` |
| `web` | `enabled`、`port: 8765`、`up_color: red`（红涨绿跌，`green` 反过来）；`host` 只能是本机回环地址 |
| `bars` | 分钟线库：每 120 秒采集、新代码补 29 天、1 分钟线默认一直保留（`keep_minute_days` 设了才压成 5 分钟线） |
| `storage` | 数据库路径（默认都在 `data/` 下） |

`sources.prices.korea`：首尔股票（.KS / .KQ）的分钟线与报价。`yfinance`（默认）延迟约 20 分钟、每天 14:59 以后没有、没有 NXT 盘前盘后；
`naver` 用 Naver 证券的**非官方**接口：实时、正规时段完整（含收盘竞价）、NXT 08:00–20:00；robots.txt 不允许抓取，可能随时失效，
取不到时自动退回 yfinance。日线和官方收盘价一律 yfinance。改了要重启 `tsen run`。

定时简报按本地日期安排，目前按美洲时区设计；在亚洲 / 欧洲时区下，盘前、收盘简报对应的交易日可能会错开，需要自己调整时间。

## 本地大模型（LM Studio）

默认所有大模型任务（简报、归因、事件汇总、对话）都用本机 LM Studio 里的 `qwen/qwen3.8-27b`（4bit，约 16 GB 内存）。

1. 装 [LM Studio](https://lmstudio.ai)，在 Discover 里搜索下载这个模型（或 `~/.lmstudio/bin/lms get qwen/qwen3.8-27b`）。
2. **不用手动启动服务**：程序每次调用前会检查，需要时自己执行 `lms server start` 和 `lms load`（上下文 32768，闲置 60 分钟自动卸载）。
   `lms` 默认在 `~/.lmstudio/bin/lms`，不需要在 PATH 里；装在别处时改 `llm.providers.local.lmstudio.lms_path`，
   不想让程序管 LM Studio 就设 `auto_start: false`。
3. “思考”模式是关着的（`reasoning_effort: none`）：整理新闻不需要长推理，快好几倍。作者本机（M5 Pro / 64 GB）实测：
   一次归因约 15 秒，一份简报约 40 秒，一次对话十几到五十秒。

- 换模型：设置页的“大模型”组会列出 LM Studio 里已下载的模型（装没装、开没开、哪个已加载），选一个、点“测试”；手改是 `llm.providers.local.model`。
  换成 Ollama 等其他 OpenAI 兼容的服务：改 `base_url` 和 `model`，删掉 `lmstudio` 那一段（设置页里加一个“OpenAI 兼容”档案也行）。
- 本地模型不能联网检索，归因只依据程序收集到的新闻和公告。想让 Claude 联网补充检索：`llm.tasks.attribution` 写成
  `[anthropic]`（只用 Claude）或 `[local, anthropic]`（本地失败时才用），并在 `.env` 填 `ANTHROPIC_API_KEY`。
- 每个任务可以列几个供应商，依次尝试，都失败才降级。
