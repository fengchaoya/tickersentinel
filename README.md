# tickersentinel

[English](README.en.md) | 中文

按你自己的持仓定制的盯盘与投研小助理，在自己的电脑上常驻运行。平时不出声，只在需要你知道的时候推送：
股价急涨急跌时马上推一条，接着自动检索新闻、公告和日程，给出最可能的原因；每天定时发简报，每晚汇总接下来的财报和宏观日程。
推送发到飞书，也可以直接在飞书或本机网页里提问。持仓和板块联动全部写在配置文件里，代码里没有写死任何行业或股票。

## 功能

- **全天候异动监控**：默认每 60 秒检测一次，**只有急涨急跌才推送**。美股按 24x5 盯（含盘前、盘后、夜盘），海外股票、期货、加密货币按各自的时段；
  同一板块一起动时合成一条，末尾附宏观快照和市场隐含的议息概率。
- **自动归因**：大模型根据异动前后的新闻、公告和日程判断原因，先分清是板块带的还是个股自己的，作为回复挂在那条异动下面；找不到明确原因就直说。
- **定时简报与事件日历**：盘前、收盘后、每周各一份简报，周末在美股夜盘重开前另有一份；提前 100 天收集财报、内部人减持、新股解禁、指数调整和宏观日程，每晚汇总。
- **对话**：在飞书或网页里提问，它会自己查宏观数据、走势、新闻、异动记录和日历再回答。
- **本机网页**：走势与异动原因、简报存档、日历、宏观趋势、持仓、灵敏度和设置都在这里，中英文界面，只给本机用。
- **macOS app**：下载 DMG 就能用，不用装 Python；盯盘由系统在后台托管。也可以从源码 / 命令行运行（Linux 也行）。
- **大模型默认用本机**：LM Studio 里的 Qwen 27B，不花钱，数据不出本机；可以按任务切到 Claude 或 OpenAI。没有大模型时照常运行，简报和归因降级成新闻列表。

> **免责声明 / Disclaimer**：本项目仅供个人学习与研究，**不构成任何投资建议**。行情来自免费或非官方的数据源（如 Yahoo Finance），
> 可能延迟、缺失或出错；异动归因由大模型根据检索到的新闻生成，可能不准确。据此做出的任何交易决定由使用者自行负责。
> 使用时请遵守各数据源（Yahoo、SEC EDGAR、Hyperliquid、飞书开放平台等）的服务条款和访问频率要求。

## 快速开始

两种装法功能一样，都不需要任何 key：行情、新闻、公告、宏观日程都有免费来源。

### macOS app

需要 Apple Silicon（M 系列芯片）的 Mac、macOS 14 及以上。

1. 到 [Releases](https://github.com/fengchaoya/tickersentinel/releases) 下载 `TickerSentinel-<版本>-arm64.dmg`，把 **TickerSentinel** 拖进“应用程序”，
   **再从“应用程序”里打开**（不要直接在 DMG 里打开）。
2. app 没有经过苹果公证，第一次打开会被拦下：到“系统设置 → 隐私与安全性”，找到 TickerSentinel 那一行，点 **仍要打开**。
3. 点“初始化”，跟着首次向导填时区、持仓、大模型、推送和数据源。每一步都能跳过，以后再改。
4. 最后一步点“启动盯盘”。之后关掉窗口、退出 app 都照常运行。

数据放在哪、怎么更新和卸载、从源码目录迁移：见 [macOS app](docs/zh/macos-app.md)。

### 命令行 / 从源码运行

需要 Python ≥ 3.11（推荐 3.12）和 [uv](https://docs.astral.sh/uv/)：

```bash
git clone https://github.com/fengchaoya/tickersentinel.git && cd tickersentinel
uv venv --python 3.12 && uv pip install -e ".[dev,web]"   # web：本机网页；要飞书再加 feishu
cp .env.example .env               # 先不填也能跑；建议填 SEC_EDGAR_USER_AGENT 和 BLS_USER_AGENT（一个联系邮箱）
.venv/bin/tsen check               # 检查配置、密钥和各数据源
.venv/bin/tsen replay --days 5     # 用最近 5 个交易日的真实分钟数据回放，看看会推送什么
.venv/bin/tsen run                 # 常驻运行；网页在 http://127.0.0.1:8765
```

示例配置持有一只光模块股（Lumentum，LITE），推送只打印到终端。换成自己的持仓、接上飞书和大模型，在网页的“持仓”“设置”页里改就行。
不想克隆源码、只装命令行工具：见[命令行版 / 从源码运行](docs/zh/command-line.md)。

## 文档

| 想做什么 | 看这里 |
|---|---|
| 安装、更新、迁移 macOS app | [macOS app](docs/zh/macos-app.md) |
| 用命令行安装，让终端找得到 `tsen` | [命令行版 / 从源码运行](docs/zh/command-line.md) |
| 改配置文件、填密钥、接本地大模型 | [配置](docs/zh/configuration.md) |
| 把推送和对话接到飞书，同步飞书日历和多维表格 | [飞书](docs/zh/feishu.md) |
| 看会推送什么、有哪些命令、网页和对话怎么用 | [日常使用](docs/zh/usage.md) |
| 增删资产和板块联动，调警报灵敏度 | [监控规则与灵敏度](docs/zh/monitoring.md) |
| 了解宏观数据、事件日历、数据来源和存储 | [宏观数据、事件日历与存储](docs/zh/data.md) |
| 长期运行、开机自启、部署到别的机器 | [长期运行与部署](docs/zh/deployment.md) |

参与开发先看 [CONTRIBUTING.md](CONTRIBUTING.md)。另有几份开发者文档：设计决策的理由和实测数字在 [docs/decisions.md](docs/decisions.md)（开发笔记，很长），
打包与发布在 [packaging/README.md](packaging/README.md)，给外部研究项目导出数据的格式在 [docs/data-interface.md](docs/data-interface.md)，
还没做的功能和已知问题在 [TODO.md](TODO.md)。

## 许可

[MIT](LICENSE)。网页里附带的 htmx（0BSD）、TradingView Lightweight Charts（Apache-2.0）和 Apache ECharts（Apache-2.0）各自的许可证在 `src/tickersentinel/web/static/vendor/`。
