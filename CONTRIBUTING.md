# 参与开发

[English](CONTRIBUTING.en.md) | 中文 · [← README](README.md)

```bash
uv pip install -e ".[dev,feishu,web]"   # 没装 feishu / web 时，相关的测试文件会被整个跳过
.venv/bin/pytest -q                     # 全部离线运行，不需要网络和 key
.venv/bin/ruff check src tests          # 静态检查（CI 在每次推送时跑这两步，Python 3.11 / 3.12）
```

测试用合成的行情和假数据源，读的是 `tests/fixtures/config/`（一份冻结的配置，和示例配置互不影响）。

## 在 git worktree 里开发

worktree 里的 tsen 不读写项目文件夹（主检出）、别的 worktree 和正式数据目录（macOS app 的数据文件夹）里的数据和配置，
默认也不连飞书（`worktree.py`）。要用真实数据，先在 worktree 里运行 `tsen sandbox` 拷一份 `.env`、配置、`data/` 的快照（数据库按快照拷贝，
正式运行时也一致）：默认从正式运行的数据目录拷——app 的盯盘服务用的那个数据文件夹，没装服务时是 app 的默认位置；那里没有主库时退回项目文件夹；
`--from DIR` 指定别处，`--refresh` 重拷最新的；输出开头写明从哪拷的。`data/scope_history/` 不拷（它记的是源目录的路径，在 worktree 里撤销会改到正式配置）。
借用项目文件夹的 `.venv` 时，tsen 命令前要加 `PYTHONPATH=src`（pytest 已在 pyproject 里配好）。

## macOS app：开发、打包与上线

用 macOS app 正式运行时，项目文件夹只放代码：看运行状况只读 app 数据文件夹里的 `logs/` 和库，`tsen export` 对着 app 的数据文件夹跑，
改完代码合回 `dev`，在项目文件夹里 `python3 packaging/macos/build.py --install`（打包、冒烟，再停止盯盘 → 替换“应用程序”里的 app → 启动盯盘，新版起不来就换回旧版）。命令见 [packaging/README.md](packaging/README.md)「正式运行在 app 时：开发与上线」。

macOS app 的外壳在 `packaging/macos/`（Swift，只要 Xcode 命令行工具）：`swift build`、`swift test` 在那个目录下跑；
`python3 packaging/macos/build.py --smoke` 打出 `dist/app.noindex/TickerSentinel.app` 并做冒烟检查（`--dmg` 另出 DMG）。怎么打包、怎么发布见
[packaging/README.md](packaging/README.md)，设计见 [docs/macos-app.md](docs/macos-app.md)。版本号只写在 `src/tickersentinel/__init__.py`。

## 依赖版本

作者日常运行、跑测试用的组合：Python 3.12、yfinance 1.7.0、pandas 3.0、numpy 2.5、FastAPI 0.162、lark-oapi 1.7.5（macOS）。
yfinance 限定在 1.x（`>=1.7,<2`）：程序用到它的几个内部接口来区分“取数失败”和“休市”。

## 代码结构

```
config/                 示例配置：settings.yaml、assets.yaml、themes/*.yaml
src/tickersentinel/
  cli.py                tsen 命令行
  app.py                组装所有模块；tsen run 的常驻入口（调度、监控、采集、网页、飞书）
  config.py             配置模型（settings / assets / themes / .env）；监控范围 = 持仓 × 主题
  storage.py, barstore.py   主库、分钟线库
  sources/              所有网络调用：行情、夜盘、新闻、公告、财报日、宏观日程、收益率曲线、议息概率
  detect/               交易时段切段、基线（β、σ）、检测规则、同业篮子、冷却
  jobs/                 全天候检测、日程规划、分钟线采集、回放、合并推送
  events/, news/        事件日历收集与每晚汇总；新闻聚合与去重
  agents/               简报、归因、对话（含只读查询工具）、排版
  llm/                  大模型路由：LM Studio / OpenAI 兼容 / Claude，工具循环
  notify/               推送渠道：console、feishu、telegram（占位）；推送记录
  feishu/               飞书日历与多维表格同步
  scope/                tsen scope：查看、找候选、写入 / 撤销、调阈值、联动体检、飞书 /scope
  web/                  本机网页：FastAPI + Jinja2 + htmx + Lightweight Charts / ECharts（随包附带，不需要 Node 构建）
  paths.py, home.py, appinfo.py   数据文件夹的位置、tsen init / migrate、给 macOS app 读的状态
packaging/macos/        macOS app：Swift 外壳（SwiftUI + WKWebView + 菜单栏）、build.py（打 .app / DMG）、依赖锁
tests/                  离线测试
docs/decisions.md       设计决策的细节与实测记录（开发笔记）
.claude/skills/add-holding/   Claude Code 项目技能：给新持仓准备联动候选
```

## 约定与设计笔记

开发约定和每条设计决策的结论见 [CLAUDE.md](CLAUDE.md)（写给 Claude Code 的项目说明），决策的细节和实测记录见 [docs/decisions.md](docs/decisions.md)；
还没做的功能、待核实的事项和已知问题集中在 [TODO.md](TODO.md)
（Telegram 推送、期权异动监控……）。
