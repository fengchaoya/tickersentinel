# CLAUDE.md — tickersentinel

> 写给 Claude Code 的项目说明：目标、架构、每条设计决策的结论、开发约定。和用户沟通用中文。
> 细节在 [docs/decisions.md](docs/decisions.md)：每条决策的实测数字、踩过的坑和取舍理由（编号和下面一致，代码注释里的“决策 N”就是它），
> 以及各文件的详细说明、数据源详表、联网核实结论、开发进度记录。改到哪个模块，先读对应的那一条。
> 还没做的功能、待核实的事项、已知问题在 [TODO.md](TODO.md)。改了设计：结论更新到这里，细节写进 docs/decisions.md。

## 项目目标

按持仓 / 关注列表定制的盯盘与投研小助理（2026-10-21 由 memory-stock-agent 改名），已公开到 GitHub；2026-12-12 起另有 macOS app（决策 25）。命令行 `tsen`
（= `tickersentinel`，也可 `python -m tickersentinel`），包名 `tickersentinel`。目标是通用：任何人换上自己的持仓配置就能用，
**代码和提示词里不要写死某个行业或某只股票**——持仓与警报标准在 `config/assets.yaml`，每个板块的领域描述、基准、同业、夜间信号、
相关公司、检索词、板块指标在 `config/themes/<主题>.yaml`（决策 19），与具体股票无关的设置（基础宏观变量、宏观日程……）在
`config/settings.yaml`。

- 开发和实测用一组存储芯片股：美光 **MU**、闪迪 **SNDK**、SK海力士 ADR **SKHY**（2026-07-10 在纳斯达克上市，10 份 ADR = 1 股
  首尔普通股 000660.KS，主上市仍在首尔）。docs/decisions.md 里的实测数据和核实结论大多基于这组股票（联动的实测另用了 LITE、AMD）。
  2026-11-07 起作者的持仓是 MU、SNDK、首尔正股 **000660.KS**（SKHY 改成只盯盘，决策 22）和光模块的 **LITE**；之前的记录里持有的是 SKHY。
- 仓库里的 `config/` 是通用示例（持仓 LITE + 光模块主题，存储芯片主题作备用模块）；作者自己的配置放在不进 git 的 `config.local/`，
  由 `.env` 的 `TICKERSENTINEL_SETTINGS=config.local/settings.yaml` 指过去（相对路径按数据目录算，`config_paths`）。
  测试读 `tests/fixtures/config/`（存储芯片这组的冻结副本，`conftest.TEST_CONFIG`），三者互不影响。
- **正式运行在 macOS app 的数据目录**（2026-12-12 起）：`~/Library/Application Support/TickerSentinel`（作者的 `.env`、`config.local/`、`data/`、`logs/`
  都在这里），`tsen run` 由 launchd 托管（决策 25）。项目文件夹（主检出，`dev` 分支）只放代码，它的 `data/` 停在 2026-12-12、只当备份。
  开发、看运行状况、导数据、上线的做法见「开发约定」的「正式运行与上线」。
- 功能：
  1. **定时简报**：盘前 / 收盘 / 周报，周末和长假另有新一周夜盘开盘前的周末简报（决策 27）。
  2. **全天候异动监控**（默认每 60 秒；美股最多盯到 24x5——示例配置打开了夜盘，代码默认 `extended`，决策 16）：**只在急涨急跌时推送**，
     随后检索新闻与讨论，给出最可能的原因，附宏观快照（含市场隐含的议息概率，决策 23）；每个资产的灵敏度不同（以后可能纳入黄金、白银），在 `assets.yaml` 里增删资产、调灵敏度。
  3. **事件日历**（用户要求“提前收集，总结起来推送”）：持仓及相关公司（云厂商、英伟达 / AMD / 台积电……）的财报、大股东 / 内部人
     减持、新股解禁与指数纳入，加上宏观日程（议息、关键通胀数据……），提前收集入库，每晚汇总推送，并写进简报。
  4. **推送到飞书，能回复提问**（双向对话）；Telegram 暂缓（TODO.md）。
  5. **大模型本机优先**（LM Studio + Qwen 27B），云端（Anthropic / OpenAI）留好接口，按任务切换。
  6. **本机网页**：总览（对话 / 消息流）、异动、简报、日历、宏观、持仓、灵敏度、设置；首次向导和配置修复页（决策 26）。
- **不做量化研究**（2026-12-06 作者定的边界）：回测、事件研究、模型训练在单独的项目（作者的是 `~/Documents/tickersentinel-research`）里做，
  tsen 只通过 `tsen export`（`jobs/export.py`）提供只读的数据接口，格式约定在 [docs/data-interface.md](docs/data-interface.md)：改导出的列要同步改文档、
  `SCHEMA_VERSION` 和 `tests/test_export.py`。研究项目不 import 本包。
- 读者（作者）：中文沟通，熟悉计量（事件研究、异常收益这类说法可以直接用）；本地时区 America/Chicago（settings.yaml 的 timezone）；
  开发机 Apple Silicon M5 Pro / 64 GB。

## 架构

```
src/tickersentinel/
├── cli.py / __main__.py   命令行（子命令见「常用命令」）
├── app.py                 组装所有模块；tsen run 的常驻入口；热更新、心跳、飞书同步的挂钩
├── config.py              settings.yaml + assets.yaml + themes/*.yaml + .env → pydantic 模型（字段名写错直接报错）；
│                          Settings.rules_for(symbol) 按资产的检测参数；Universe 从“持仓 × 主题”推出全部范围
├── models.py              NewsItem / Trigger / Alert / Message / Quote / Event
├── timeutil.py / textutil.py   时区换算与显示；URL 规范化、截断、去 Markdown
├── paths.py               数据目录（HOME）：TICKERSENTINEL_HOME > 源码检出 > 平台默认（macOS ~/Library/Application Support/TickerSentinel）；
│                          包里的示例配置（example_config/）；按文件身份比较路径（is_within / same_path）
├── home.py / appinfo.py   tsen init / tsen migrate --from；python -m tickersentinel.appinfo（给 macOS 外壳的一行 JSON，只 import 轻量模块）
├── settings_schema.py     设置字段表 FIELDS（哪些 settings.yaml 字段进界面、分组、说明、apply = hot / restart；纯数据）
├── settings_store.py      SettingsEditor：settings.yaml 的 plan / commit / undo（保留注释、指纹、data/settings_history/）；llm_patch
├── secrets_store.py       .env 读写（ENV_KEYS；只给填没填 + 末 4 位；原子写、600、不留备份）
├── checks.py              结构化体检 run_checks（tsen check / 设置页 / 向导共用）、“测试连接”的探针 probe_*
├── setup_server.py / setup_state.py   设置模式网页（tsen web --setup，外壳在没有盯盘网页时起它）；首次向导进度 data/setup.json
├── worktree.py            在 git worktree 里运行 tsen 时的保护（代码对得上、不碰项目文件夹 / 别的 worktree / 正式数据目录的数据和配置、默认不连飞书）；tsen sandbox
├── production_guard.py    在项目文件夹里启动 tsen run / web、app 的正式服务又在跑时：run 拒绝、web 提醒
├── latency_probe.py       行情延迟探针（tsen probe，开发用）：Yahoo 1 分钟线 / 推流、Alpaca IEX 最新成交 / 推流、Naver 首尔，按成交时间戳量延迟
├── market_calendar.py     NYSE 交易日历（exchange_calendars：节假日、提前收盘、夜盘窗口）
├── storage.py             主库 SQLite：已读新闻、alerts、attribution_runs（归因的输入）、简报、events、chat_messages、messages、飞书同步映射、kv
├── barstore.py            分钟线库（单独的 data/bars.sqlite3）：1 分钟线、5 分钟线、周末合约的 1 小时线（bars_1h）、财政部收益率曲线
├── weekend.py             美股休市（周末、节假日）的合约行情（决策 27）：休市时段、代码 → 周末合约的映射、合约折算的涨跌与实际跳空、平常一天的波动
├── fedwatch.py            议息概率的纯函数：ZQ 合约代码、按 CME FedWatch 的方法算每次会议的会前 / 会后利率（决策 23）
├── sources/               所有网络调用，失败抛 SourceError（base.py 接口、http.py 共享客户端）
│   ├── prices_yfinance.py     行情主源（零配置；海外代码默认走它）
│   ├── prices_legs.py         组合行情源部分失败的统一语义（merge_legs：一路没数据为空、一路出错记 failed、全失败才抛）
│   ├── prices_alpaca.py / prices_routing.py   Alpaca、按代码路由、主源 + 兜底、日线换官方收盘、
│   │                          SplitPriceSource（首尔走 Naver、其余海外走 yfinance）
│   ├── prices_naver_kr.py     首尔股票的 Naver 分钟线与报价（KRX 正规时段 + NXT 盘前盘后），默认关（决策 22）
│   ├── prices_overnight.py    美股夜盘（Hyperliquid 上 trade.xyz 的股票合约）
│   ├── macro.py               宏观快照：yfinance 分钟线 + 财政部收益率曲线
│   ├── fed_odds.py            议息概率：纽约联储 EFFR 与目标区间 + ZQ 期货 + Kalshi 议息市场（决策 23）
│   ├── peer_candidates.py     联动候选：Yahoo 相似股票 / 行业龙头 / 批量报价、Finnhub 同业
│   ├── news_finnhub.py / news_google_rss.py / filings_sec_edgar.py   公司新闻与财报日历、Google News（英韩中）、SEC 公告
│   ├── dart.py / filings_dart.py   韩国 DART：共享客户端（状态码、额度、corp_code 代码表缓存）与原文解析、首尔代码的公告（决策 24）
│   ├── events_earnings.py / events_sec.py / events_dart.py / events_macro.py   财报日（yfinance + JPX）、Form 144 与 6-K、
│   │                          DART 业绩说明会与内部人交易计划、宏观日程（含指数定期调仓日）
│   └── events_lockup.py / events_index.py   招股书里的解禁安排、持仓被纳入 / 移出指数（决策 13）
├── events/                hub.py 收集 → 归并到监控标的 → 取最可靠来源 → 入库；digest.py 每晚汇总
├── news/                  hub.py 并发聚合；dedupe.py 去重（URL + 标题相似度；公告只按 URL）
├── scope/                 监控范围：view 文字视图、discover 找候选打分、edit 写入 / 备份 / 撤销、health 联动体检、
│                          tune 调阈值、chat 飞书 /scope、details 网页上编辑每只的详细信息、yamltext 按位置改 yaml（注释不丢）
├── detect/                clock.py 切段（含首尔盘前盘后 EXTENDED_HOURS）、basket.py 同业篮子、baseline.py β / σ / 成交量画像、price.py 异动规则（纯函数）、
│                          cooldown.py 冷却与去重（有状态，可从库恢复）、splits.py 现取分钟线按拆股换算、options.py（占位）
├── llm/                   base.py 供应商接口与工具执行、client.py 按任务路由、openai_compat / anthropic_api / lmstudio、prompts.py
├── agents/                brief 简报、attribution 归因、render 排版、chat 对话、chat_tools 5 个只读查询工具
├── notify/                Notifier 接口；console、feishu 可用，telegram 占位；recording.py 把每条推送记进 messages 表
├── feishu/                飞书日历与多维表格同步（client、calendar_sync、bitable_sync、sync）
├── web/                   本机网页：factory / context / security / common / server / markdown；pages/ 各页路由（overview、alerts、
│                          briefs、calendar、macro、fed 议息卡片、tune、chat、settings、holdings、setup 向导与修复、feishu_bind）；
│                          *_data.py（含 settings / holdings / setup / repair_data）、alerts_chart.py、calendar_view.py、overview_*.py 页面数据；
│                          setup_gate.py 设置模式的路由闸门；tune_jobs.py 灵敏度页的后台回放；i18n.py / i18n_en.py 中英文界面，
│                          alert_text.py / event_text.py / check_text.py 触发说明、事件标题、体检说明的英文版；templates/、static/
└── jobs/                  monitor 全天候检测、scheduler 日程、collect 分钟线采集、replay 回放、calibrate（tsen assets）、merge 合并推送、
                           export 给外部研究项目导出数据（tsen export：分钟线库当行情源重跑检测、导出分钟线 / 日收盘 / 推送历史）
packaging/                 发布目标（README.md 写怎么打、怎么发布）；macos/：Swift 外壳（Sources/TickerSentinelCore 纯逻辑（含 SetupMode：窗口路由、JS 桥）
                           + Sources/TickerSentinel 界面（含 SetupServer：设置模式网页的子进程），
                           Tests/ 用 Swift Testing）、build.py（打 .app / DMG、冒烟）、requirements.lock、Resources/Info.plist、make_icon.swift（决策 25）
setup.py / MANIFEST.in     打 wheel 时把 config/ 和 .env.example 拷成包里的 example_config/
```

数据流（完整版见 docs/decisions.md「模块与数据流」）：
- **异动**：常驻任务 `monitor:tick` 每分钟 → 每个钟（美股 / 海外交易所 / CME / UTC）取当前段，段变了就重估基线（`prepare_context`）
  → 分钟线对齐、盘前盘后去错价 → `PriceAnomalyDetector` → 冷却、入库（`_admit`）→ 同主题合并（`Merger`）→ 推送快讯（附宏观快照）
  → 后台归因，以回复推送。
- **简报**：定时 → 行情 + 新闻 / 公告（去重、过滤已读）+ 事件日历 + 当日异动 → 大模型撰写 → 推送 → 标记已读。
- **事件日历**：每天 06:40 / 18:30 刷新入库（识别新增 / 改期 / 确认）；20:00 汇总，有内容才推送。
- **对话**：飞书长连接，或网页 `/api/chat`（用飞书推送时和飞书同一个会话）→ `ChatAgent.handle`：`/new`、`/macro`、`/scope` 不经过大模型，
  其余带只读工具问大模型，`link_refs` 把新闻编号换成链接。
- **监控范围**：`tsen scope` / 对话里的 `/scope` 出方案 → 读者确认 → `ScopeEditor.commit`（`scope/edit.py`：预览模式拒绝、按磁盘上现在的配置重算、
  和预览的改前 / 改后比对、加锁核对出方案时的文件指纹，再 `apply`：备份、写回配置读取的那一处、验证、可撤销；对不上抛 `ScopeConflict`）。飞书 `/scope` 确认后在 `tsen run` 里直接 `App.apply_scope` 热更新；命令行 `tsen scope`、单独运行的 `tsen web` 里的 `/scope`、
  手工改 assets.yaml / themes/，由 `tsen run` 每次检测前的 `maybe_reload_scope`（比对文件 mtime / 大小）一分钟内读到，再走 `apply_scope`。
  网页灵敏度页（`/tune`）、持仓页（`/holdings`，含向导“我的股票”）确认写入也走同一个 `ScopeEditor.commit`，之后 `WebContext.apply_scope`（= `App.apply_scope`）；每个接口先 `WebContext.refresh_scope`
  重读别处改过的配置（单独运行的 `tsen web` 只记日志、不推送、不刷新事件日历）。
- **设置**（决策 26）：设置页 / 向导写 settings.yaml 走 `settings_store.SettingsEditor`（保留注释、指纹核对、历史可撤销），写 .env 走 `secrets_store.EnvFile`
  （原子写、600、不留备份、从不回显）；嵌入模式写完调 `App.after_settings_write`。手改、单独运行的网页写的，由 `maybe_reload_scope` 一分钟内读到。两条路都进
  `App.apply_settings`：`settings_schema.FIELDS` 标 hot 的（大模型、简报 / 汇总时间、归因开关……）原地生效，其余记进 `App.pending_restart`（心跳和 `/api/status` 的
  `restart_required` → 页面横幅“现在重启”），重启 `tsen run` 才生效（不再推“要重启”的提醒）；.env 也在监视范围里（大模型的 key 热应用，其余待重启）。
  体检是 `checks.run_checks`（`tsen check` 只负责打印）。
- **分钟线库**：`bars:collect` 每 2 分钟增量采集（`korea: naver` 时首尔股票用 Naver 采；顺带采本月起 9 个月的 ZQ 合约）；
  网页的宏观页、总览小走势线、异动走势图、议息概率读库。
- **周末合约**（决策 27）：`bars:collect` 每轮另起后台任务，在每段美股休市的采集时段取 Hyperliquid 周末合约（存在 `xyz:SP500` 这类自己的代码下，来源 `hyperliquid_perp`）、
  每天补一次 1 小时线 → 宏观页“周末”视图（接在原序列后面画点线）、周末简报（`weekend.weekend_moves`）、`tsen export hourly`；检测、回放不读。
- **议息概率**：`MacroSource.snapshot` → `FedOddsSource.snapshot`（60 秒缓存）→ 异动推送一行、`/macro`、`tsen macro`、对话工具 `get_macro`、
  归因提示词（`macro_prompt_lines`）、总览底部一行；宏观页卡片直接用 `WebContext.fed`。
- **macOS app**（决策 25）：外壳调 `appinfo` 看状态 → 首次设置（`tsen init` / `tsen migrate`）→ “启动盯盘”写 LaunchAgent plist、`launchctl bootstrap`
  → launchd 起 `[caffeinate -is] python3 -m tickersentinel run --log-file …` → 外壳轮询 `launchctl print` 和 `/api/status`，窗口里的 WKWebView 装本机网页。
  没有盯盘网页（向导没走完、配置有错、端口冲突、停着时点“盯盘设置…”）时外壳按 `WindowRoute` 起设置模式网页（`python -m tickersentinel.setup_server --parent-pid`）
  装进同一个窗口，网页经 JS 桥 `tsen.native` 请外壳启动 / 重启盯盘、打开文件夹。
- **飞书同步**（默认关）：事件刷新后同步日历；每次检测后同步最近的异动到多维表格；看门狗每 15 分钟对一遍账，并最多每小时把
  label / notes 拉回 alerts。

## 关键设计决策（结论；细节见 docs/decisions.md 同编号）

1. **只在异动时推送**（用户明确要求）：没有异动就没有消息。检测频率、冷却、合并在 settings.yaml，各资产阈值在 assets.yaml
   （主题自动生成的夜间信号，阈值在主题 overnight 那一项的 `alert`；夜间篮子在主题的 `overnight_alert`；都没写时用所属资产类别的默认。
   同一代码也写进了 assets.yaml 的，以 assets.yaml 为准，主题里的 `alert` 不再生效）。
2. **检测规则**（`detect/price.py`）：幅度一律按参照价的百分点算。A「急涨急跌」：最近 5 / 15 / 30 / 60 分钟里最高点（最低点）到现价的变化，
   同时满足百分比下限和 z 值（r / (σ_1m·√w)）；B「全天累计」：从参照价、同一 key 更早几段和这一段的最高点（涨的方向：最低点）里最远的那个
   算起，越过 `day_pct` 档位（默认 5 / 8 / 12%）推送；C「个股特异」：剔除板块后的 AR，默认关。每段开头 10 分钟不跑 A / C（盘后例外）；
   每个标的每次检测最多一条；视图止于最后一根真实 K 线（回放和实盘一致，`tests/test_replay_live_consistency.py`）。实盘每次检测先评估最新一根之前（已收完）的、
   再带上正在形成的那根（2026-12-05 作者选方案 a：回放推的实盘都有、不晚；正在形成的先越线照样早推），冷却记录换成同一根 K 线收完后的值（`AlertGate.settle`）。阈值按资产设置（`Settings.rules_for`），新资产按日波动等比例换算（`suggest_rapid` / `suggest_day`）。
3. **估计窗口**（`detect/baseline.py`、`jobs/monitor.py` 的 `prepare_context`）：β 用前 60 个交易日的日收益对主题基准回归；σ 用前 5 个同类段
   不重叠 5 分钟收益的 MAD（没有真实成交的格子不算，`session_frame` 的 `real` 列）；每段开始时估一次、段内不更新；回放不前视。
   段开始取数出错时记为降级（`SessionContext.degraded`，缺日线的参照价用上一交易日收盘前最后一分钟），5 分钟起翻倍重估、之后每小时一次直到段结束，
   降级状态进心跳。
4. **冷却**（`detect/cooldown.py`）：急涨急跌 / 个股特异按“段 key + 标的 + 规则 + 方向”，全天累计按“段 key + 标的 + 方向 + 起点”每档一次；
   幅度扩大 2 倍可突破冷却并标“扩大”；全天累计按“一波”认（推送之后创出的新高 / 新低才是新的一波，不按起点的时间字符串）；
   同一波急涨急跌已推过、推送后价格没有收复它一半的，全天档位不再单推（ABSORB）；冷却状态从 alerts 表恢复，重启不重推。
5. **两段式推送**：先发快讯，归因完成后作为回复挂在下面。同一次检测里同主题（默认主题除外）同方向的合成一条、只归因一次，10 分钟内
   跟着动的挂在第一条下面（`jobs/merge.py`）。推送失败的照常入库，30 分钟内补发（`RESEND_WINDOW`，按时间、不按段 key）；
   一段结束后接着补检它最后一截（`_tail_pass`，行情有延迟的市场）；错过的简报由看门狗补发
   （这两条的细节在 docs/decisions.md「开发进度记录」的“推送可靠性”和决策 13）。推过“⚠️ 出错”的故障（盘中检测、分钟线采集、配置读不通、
   飞书同步）恢复后跟一条“✅ 已恢复”挂在那条下面（`App._notify_incident / _notify_recovered`，只在内存里记，重启清空）。
6. **归因原则**（`llm/prompts.py`）：讲时间先后；先拆分板块与个股；找不到明确催化剂就直说；输出 JSON。候选新闻由程序编号，
   模型只引用编号，链接由程序替换（防编造网址）。
7. **alerts 表是一个事件研究数据集**：存每次异动的特征和当时的归因，`label` / `notes` 留给事后标注、评估归因、校准阈值。
   每次归因的输入和原始输出另存 `attribution_runs`（2026-12-23 起：当时取到的全部新闻带候选编号、新闻源报错、提示词、模型、原样输出；`alert_ids` 关联），
   `tsen export attributions` 导出。
8. **推送渠道开关** `notify.provider: console | telegram | feishu`：用户优先飞书（Telegram 暂缓），都不需要公网地址。缺密钥或没装 SDK 时
   警告并退回 console，不崩溃。飞书用 lark-oapi 的 `FeishuChannel`，不要直接用底层 `lark_oapi.ws.Client`（和运行中的事件循环冲突）。
   `FEISHU_CHAT_ID` 是群聊时只回答主人（`FEISHU_OWNER_OPEN_ID`，须 `ou_` 开头 > kv `feishu:user_open_id`，单聊自动记下）；不知道主人时群里的消息一律忽略（决策 14）。
9. **免费数据源优先**：网络调用全在 `sources/`，必须设超时，失败抛 `SourceError`，上层降级，单个数据源失败不影响整体。
10. **时间处理**：内部一律用带时区的 UTC，展示时才换本地。交易所的开收盘（含提前收盘、午休）来自 exchange_calendars，不写死 15:15
    这类时间（盘前 04:00、盘后 20:00、CME 18:00–17:00 这些惯例边界是 `detect/clock.py` 的常量）；网页图表换成本地时间后一律过
    `drop_repeated_hour`（冬令时那天重复的一小时）。
11. **没有大模型也能跑通**：简报降级为标题列表，归因降级为“按离检测时刻和起点的远近列新闻 + 板块拆分”，事件汇总只发列表。
12. **大模型本地优先、按任务路由**（`llm/`）：`llm.tasks` 为每个任务列一串供应商依次尝试，全失败才降级。LM Studio 必须
    `reasoning_effort: none`（开着思考时 json_schema 输出为空），调用前主动加载 32k 上下文；工具调用的执行、截断、出错统一在
    `run_tool_calls`；本地模型知识会过时，提示词写明持仓与推送信息以程序给的为准。
13. **事件日历**（`events/`）：`Event.key` 跨改期不变（财报 key 入库前按日期远近再分配：45 天内算同一次、两家来源对同一次未来财报差 45–60 天的也并成一次，同一季度两次财报不撞）；多来源按可靠程度合并（手工 > 已确认 > 精确时间 > 来源等级）；`Storage.upsert_event`
    有一套防误报规则；权威的宏观来源本轮完整成功时对账删掉消失的未来事件（key 带日期的改了日子配成“改期”）；收集 100 天；看门狗每 15 分钟防漏发；“明天”按用户本地时区判断。
    **解禁与指数调整（2026-12-19，只看持仓，纯代码、不调用模型）**：解禁从上市招股书（424B4，旁边有 8-A12B 的）的解禁表逐行解析，“财报后第 N 天”跟着财报重算
    （`EventSource.after_earnings`：第二批收集）；没有表的只记到期日标“预计”，认不出的不猜、提醒一次附链接；缓存 `data/sec_lockups.json`。指数：标普用官方新闻稿（已确认），
    纳斯达克 100 / 罗素 1000 用新闻标题（至少两家媒体，标“预计”）；**事件日期是被动资金换仓那天 = 生效日前一个交易日的收盘**。
14. **飞书日历与多维表格同步**（`feishu/`，默认关，只离线测过）：events → 应用自建的日历，alerts → 多维表格（也是手机上的标注界面）；
    映射表 + 内容哈希对账（插入结果不确定时先读表收养、日历沿用未确认的幂等键）；标注只往回拉、空值不覆盖；失败只提醒一次、30 分钟退避；
    SDK 用同步方法放进线程；预览从不同步；找 open_id 读不到成员列表时不猜。
15. **宏观快照**（`sources/macro.py`）：附在异动推送末尾并交给归因；**涨跌只用分钟线算、不用日线**（期货换月、外汇日期切法不同）；
    推送时最多等 10 秒（财政部曲线最多等一半、失败负缓存 10 分钟；刚收盘期货还没追上时改用现货收盘）。
16. **全天候切段**（`detect/clock.py`）：每个资产按自己的钟切段（美股夜盘 / 盘前 / 盘中 / 盘后、CME、海外交易所、UTC）；夜盘数据来自
    Hyperliquid；参照价相同的段共用一个 key（冷却和档位连续）；盘前盘后用最近 3 根真实 K 线的中位数去错价；美股同业篮子按美东 20:00 切交易日；美股周末（周五 20:00–周日 20:00）不盯
    （加密货币按 UTC 自然日照常盯）；不设免打扰。首尔写 `hours: extended` 再加 NXT 盘前盘后（决策 22）。
17. **宏观日程与相关公司**（`sources/events_macro.py`）：美联储 / BLS / BEA / Census / 财政部 / 日本央行的官方日程 + 按规则推算（期权到期、休市、指数定期调仓）+ MSCI 官网的调整日期；
    `kind = "macro"`，key 按数据所属期间（每条只按自己的发布日推算，JOLTS 20 日及以后发布的算前一个月），同一来源一轮里 key 唯一；
    BLS 要单独的联系邮箱 `BLS_USER_AGENT`。
18. **行情源**（`sources/prices_routing.py`、`prices_alpaca.py`）：yfinance 为主，Alpaca 兜底（主源报错或缺代码时），日线收盘价换成
    SIP 官方价（Alpaca 一律按拆股换算 `adjustment=split`，和 yfinance 同一口径；只换按交易日历已收盘 21 分钟的行、差 2% 以内的，成阶梯的超差按主源没记下的
    拆股换算）；兜底跨“15 分钟以前”这条线时 SIP + IEX 拆两截；组合行情源按 `merge_legs` 处理部分失败（一路没数据为空、一路出错其余照返并记进
    `Bars.failed`、全失败才抛；主源没数据兜底也没有仍是 NoDataError），`failed` 里的持仓算检测失败；**分钟线不混用两个来源**（成交量口径不同）。首尔股票可选 Naver（`sources.prices.korea`，决策 22），同样整段兜底。
19. **主题：板块联动做成可增删的模块**（`config/themes/`；代码在 `config.py` 的 `Universe` 和 `scope/`，`tsen scope tune` 调阈值的写入规则
    也在这一条）：监控范围 = 持仓 × 主题，其余都推出来（`Universe.*`）；每只股票用自己主题的基准和同业（持仓本身是同业时用不含它的 `basket:<主题>:-<代码>`）；篮子成分这一次没取到时这一轮不算这个篮子；
    同一交易所的夜间信号按篮子触发；
    `tsen scope` 发现 → 打分 → 确认 → 写入（只经 `ScopeEditor.commit`：预览模式拒绝、按磁盘重算并核对预览的改前 / 改后与文件指纹、flock；
    可撤销、热更新；撤销只认属于现在这份配置的文件，`foreign_paths`；只盯盘的资产加成持仓时改原来那一项，assets.yaml 同一代码写两项报错）；提名候选由 Claude Code
    写 `data/scope_candidates/`（项目技能 add-holding），程序不调 API。网页灵敏度页和 `tsen scope tune` 用同一套函数（`scope/tune.py`）。
    持仓页“编辑”改每只的名称、检索词、备注、主题和主题里的同业、夜间信号等（`scope/details.py`，commit kind `edit`）：只写变了的几行（`scope/yamltext.py`，改完核对，拿不准就拒绝），
    共用的主题写明会影响谁；新字段要能在页面上改就加进 `ASSET_FIELDS` / `THEME_FIELDS`。
20. **本机网页**（`web/`）：FastAPI + Jinja2 + htmx + Lightweight Charts（宏观页的趋势、对比图是 ECharts 6，断轴压掉没交易的时段），都在 `static/vendor/`，不需要 Node 构建。`tsen run` 内嵌；`tsen web` 可单独运行
    （不检测、不跑定时任务，但写同一个正式库；灵敏度页每个接口先重读别处改过的配置）。只限本机：回环地址、Host 校验、写请求带 token（重启后旧页面从 `/api/token` 换新的）。推送记进 messages 表，网页用 SSE 读；
    静态文件带版本号；用飞书推送时网页提问和飞书同一个会话（否则单独一个 web 会话）。导航八页：总览、异动、简报、日历、宏观、持仓、灵敏度、设置
    （持仓、设置和不进导航的 /setup、/setup/repair 见决策 26）；每个响应带 `X-Frame-Options: DENY`。
    简报存档（`/briefs`）合并 briefs 表和 messages 表（同一份按标题 + 2 小时内对上）；灵敏度页（`/tune`）在网页上做 `tsen scope tune`
    的事：总表、按日波动建议、后台回放对比（`tune_jobs.TuneJobs`，单独的线程和事件循环、一次一个）、确认写入、撤销（核对卡片上那一次）；预览模式不写。
    **总览与导航**（2026-12-19 改版，作者定“安静原生”样稿为主 + 图上批注）：全站左侧栏；总览左边持仓列表 + 一周日程，右边选中那只的 24 小时走势（`overview_holdings.py`：
    往回数一个完整交易日的可交易时间、休市压掉；昨收用日线、退回分钟价时标近似；大字是最新成交价：收盘后有盘外成交时是它、涨跌较最近收盘，那次收盘放小字）、图上批注、原因，底部宏观一条；对话 / 消息流在右侧抽屉。
    取交易日历一律走 `market_calendar.exchange_calendar`（exchange_calendars 不是线程安全的）。
    **异动详情、简报详情**（2026-12-20）同一个样子：共用部件在 `static/css/quiet.css`、`detail.css`；异动走势图是自画的 `static/js/alert-chart.js`（复用 ov-chart.js 的纯函数），从这一波的起点前画起；
    跟帖列出源头那条的原因（`alerts_data.attribution_source`，和总览共用）；简报正文由 `briefs_data.split_sections` 分成总览 + 各节，认不出就整篇显示。
    **异动列表、简报列表**（2026-12-20）按天分组，右栏是带条数的筛选项（`list.css`、`partials/facets.html`、`common.facet`；条数按其他几组筛选之后算，不管自己这一组）；
    整行可点但文字仍选得中；跟帖的源头是另一只时写出代码。**日历、宏观**（2026-12-20）同样去掉卡片：月历细线 + 色点（空心 = 预计），宏观页右栏吸顶的“谁动了”、
    小图按主栏宽度排列；弹出框用 `<details data-pop>`（点外面、Esc 收起在 app.js）。
    **灵敏度**（2026-12-23，作者选的“分组框”）：灰底，一个板块一个白框，标题和说明在框外，框内用缩进的细线分行；总表按持仓 / 只盯盘 / 夜间篮子 / 夜间信号分框，选中一只时左边列表、右边三个框。
    要逐项操作的设置类页面必须有看得见的分块边界（去掉卡片的版本作者退回过）；持仓、设置页保持旧样式，等作者定。
    **中英文界面**（2026-12-11）：侧栏“中 / EN”切换（cookie `tsen_lang`；`?lang=en` 也行；没选过按浏览器语言），只换网页上的文字，推送正文、简报、
    归因、对话回答是内容，照生成时的中文显示；异动触发说明、事件标题、篮子名在网页层另有英文版（不改底层文案）。
21. **本地分钟线库与宏观页**（`barstore.py`、`jobs/collect.py`、`web/macro_data.py`）：单独的 `data/bars.sqlite3`，每 2 分钟增量采集，
    新代码补 29 天，1 分钟线默认一直保留（`bars.keep_minute_days` 设了才压成 5 分钟线；2026-12-11 作者定：过后补不回来、研究要用）；**取数失败和休市分开**（yfinance 默认吞掉请求异常；夜盘有自己的游标，失败不推进，重启后从库里最后一根 hyperliquid 接上；Hyperliquid 没成交的占位 K 线不入库，1 分钟线已取不到时摊开的 5 分钟线记 `hyperliquid_5m`、
    不覆盖也不插进库里已有 K 线的 5 分钟桶，2026-12-23）；**拆股后换算库里的旧价格**
    （每 6 小时查 Yahoo 的拆股，`BarStore.apply_split` 按 Yahoo 换算过的日收盘逐根判断新旧，40 天内的拆股每次重扫）；回放、段开始估基线、走势图现取的分钟线也按日线的拆股换算（`detect/splits.py`，同一套判断；Yahoo 除权日那一行收盘为空时拆股记在 `attrs["splits"]`，官方日线补上主源缺的交易日，都没有时 `repair_daily` 用分钟价补）；宏观页的分组持仓在最上面、大宗商品第二
    （`TOP_GROUPS`），按较窗口起点的变化和 z 值排“谁动了”，收益率夜里用国债期货折算。“24 小时 / 5 天”按交易时间往回数（2026-12-20：除加密货币外都没有数据、超过 2 小时的空档算休市，跳过；`closed_spans` / `count_back`）。图上不画异动箭头（趋势小图和对比图都不画，异动看右侧列表）。对比视图默认双轴（左右各一个变量画实际值、可反转，图下是 5 分钟变化的相关与领先滞后，`/api/macro/pair`），原来的多变量较起点 % 是第二种方式；
    对比图的横轴只取图上变量的点（都不交易的周末、夜里省掉）。**美股的成交量用 Alpaca SIP 修补**（`jobs/sip_repair.py`）：Yahoo 盘前盘后没有成交量、
    盘中会缺了再攒到后面一分钟报；每个交易日盘后结束 20 分钟后用 SIP 整天替换 04:00–20:00 的 K 线（来源 alpaca_sip，upsert 不让别的来源覆盖），
    历史用 `tsen bars --repair-volume`；`bars.extra_symbols` 额外存研究用的代码（如 QQQ）。**夜盘的正股成交另存、不覆盖**（`jobs/night_sip.py`，2026-12-23）：
    2026-12-06 起 23 小时交易，SIP 有了 21:00–04:00；单独的 `night_bars` 表（20:00–21:00 Blue Ocean、21:00 起 SIP、21:00–21:06 用逐笔重建去掉 FINRA 场外补报批次），
    D 当天美东 08:30 后取；只给 `tsen export night`，网页、回放、检测照旧用 Hyperliquid 的夜盘。
22. **首尔股票当持仓 + Naver 实时行情**（`sources/prices_naver_kr.py`、`detect/clock.py` 的 `EXTENDED_HOURS`、`Universe.underlying_map`）：
    Yahoo 的首尔分钟线延迟 20 分钟、每天止于 14:59（缺连续竞价尾段和收盘竞价）、没有 NXT，所以 `sources.prices.korea: naver`（默认 yfinance；
    非官方接口）时首尔分钟线 / 报价走 Naver：正规时段只用 KRX（收盘竞价那根记到 15:29），以外只用 NXT；取不到时整段退回 yfinance，
    更早的几天按首尔日期整天切开补；**日线、参照价一律 yfinance**（Naver 日线 close 是 20:00 盘后最后一笔）。报价的时段按交易日历判断，
    不能只看 `marketStatus`（KRX 盘后市场开着时它也是 OPEN）。`hours: extended` 的首尔资产
    多切盘前 [08:00, 08:50)、盘后 [收盘, 20:00 KST)，和美股一样参照价相同的段共用 key；收盘后 10 分钟内的 KRX K 线都算收盘竞价（VI 延长时标在 15:32）；
    高考日 KRX 10:00–16:30、没有盘前段（`market_calendar.SPECIAL_HOURS`，每年补一行）。持仓可以是主上市、ADR 只盯盘
    （SKHY → 000660.KS：事件、公告、新闻归到持仓）；持仓不进夜间篮子，海外夜间信号只对美股持仓。
23. **议息概率（FedWatch 式）**（`fedwatch.py`、`sources/fed_odds.py`、`web/pages/fed.py`）：CME FedWatch 不能抓、API 收费，所以用 Yahoo 的
    30 天联邦基金期货 `ZQ{月码}{年}.CBT` 按 CME 的方法自己算（锚取放大倍数小的那一边；刚开完会时用期货反推实际变动，同样挑锚，月末会议放大太多时不推断），目标区间与 EFFR
    取自纽约联储，Kalshi 议息市场作对照（默认开，取不到只少一列）；会议日期取事件表、不够读美联储日程页。期货读库优先、库不新时现取。
    附在异动推送的宏观段落末尾、`/macro`、对话与归因、宏观页卡片和总览一行；取不到只少这一行。配置 `macro.fed_odds`。
24. **韩国 DART 公告 + Finnhub 用 ADR 代查**（`sources/dart.py`、`filings_dart.py`、`events_dart.py`）：首尔代码（.KS / .KQ）的作用和 SEC 之于美股一样，
    按需取、不推单条公告。新闻源 `dart`：**list.json 按受理日过滤（18:00 后提交的记到下一营业日），end_de 往后放 14 天**；API 没有提交时刻，公司 RSS
    补最近约一周的，其余 `NewsItem.time_precision = "day"`（归因不写“异动前 N 分钟”）；噪音黑名单（D002 持股变动等）；业绩快报写中文摘要。
    事件源 `dart_ir`（业绩说明会预告 → 确认的财报时间，day 取美东日期，和 yfinance / 6-K 同 key；路演、投资者大会、海外会议不算）、`dart_insider`
    （D005 内部人交易计划里的减持，只看持仓 `Universe.holding_listings`，韩元金额，撤回作为变化 `withdrawn` 提醒）。corp_code 代码表下载要 ~4 分钟：
    缓存在 `data/dart_corp_codes.json`、后台下载，预览模式不下载；代码里、配置里都不写 corp_code。dart4 原文里的个人字段不读不存。
    Finnhub：新闻早由 `NewsHub.with_aliases / relabel` 用 SKHY 代查（别名现在不限美股）；财报日历把 ADR 解析成海外主上市的行（2330.TW……）丢掉，
    否则台积电等的财报会被判为不在范围、从日历消失。开关 `sources.filings.dart.enabled`（总开关）、`events.sources.dart_ir / dart_insider`。
25. **macOS app（Swift 原生外壳）**（`packaging/macos/`、`paths.py`、`home.py`、`appinfo.py`；规格 docs/macos-app.md）：Swift 外壳（SwiftUI 窗口装 WKWebView、
    菜单栏、设置、首次设置）+ app 自带 python-build-standalone 的 CPython 3.12，内核按 wheel 装进去（不用 PyInstaller：要一个正常的 python 跑
    `-m tickersentinel` 各子命令、依赖按 `requirements.lock` 和开发环境同版本）。**外壳不写业务逻辑**。`tsen run` 由 LaunchAgent 托管（关窗口、退出 app 照常盯盘；
    KeepAlive 只在崩溃时拉起、ThrottleInterval 30、ExitTimeOut 90；可选 `caffeinate -is`，它转发 SIGTERM）；**bootout 是异步的**，停止 / 重载都等服务卸载完。
    数据目录：`TICKERSENTINEL_HOME` > 源码检出 > 平台默认（app 一律显式传）；示例配置随 wheel 打进包（`example_config/`）；`tsen init` 从不覆盖、`tsen migrate`
    只读源目录；`appinfo` 一行 JSON 给外壳读状态（1 秒内、退出码恒 0）。只 arm64、macOS 14+；临时签名、不公证：第一次打开到“隐私与安全性”点“仍要打开”；
    外壳启动时去掉自己包上的隔离属性；从 DMG 或随机路径（App Translocation）里运行时不启动服务、不装命令行工具。调内核的环境一律 `KernelEnvironment`
    （plist、子进程、`~/.local/bin/tsen` 共用：`PYTHONNOUSERSITE`、`PYTHONSAFEPATH`，去掉终端带来的 PYTHONPATH 之类）。状态先看运行再看配置（服务在跑时配置读不通只提示）；
    `/api/status` 报网页进程的 pid / home / version / executable，外壳据此认出端口上是不是这个数据文件夹的网页、服务是不是还在跑旧版本；`--home` + 正式 label 不许控制服务。
    外壳还按 `WindowRoute`（Core，有测试）决定窗口里装哪个网页：没有盯盘网页时起设置模式网页（子进程，不进 launchd）；JS 桥只开 start / restart / openDataFolder /
    chooseFolder 和窗口用的 showMenu / dragWindow / syncWindow，只收窗口里现在那个本机端口的主框架消息；菜单“盯盘设置…”（⌘⇧,）。设置、向导、修复的逻辑都在内核网页里（决策 26），外壳仍不写业务逻辑。
    窗口没有标题栏（2026-12-20）：外壳用 `WindowChrome` 把红黄绿按钮占的高、宽写给网页（`html[data-chrome=inline]` 的 `--titlebar-h / -w`），新页面的吸顶元素、最上面 38px 里的
    交互元素要考虑它；页头空白处能拖窗口（`.page-head`、`[data-drag]`）。
    app 约 248 MB、DMG 89 MB。CI：`macos.yml`（推分支 / PR：swift build / test、打包冒烟）、`release.yml`（`v*` 标签出 DMG）。
26. **app 内设置与首次向导**（`settings_schema.py`、`settings_store.py`、`secrets_store.py`、`checks.py`、`setup_server.py`、`web/pages/{settings,holdings,setup,feishu_bind}.py`；
    2026-12-12 作者定）：设置、持仓、首次向导、配置修复都做在内核网页里（**API 优先**：页面只渲染 JSON 接口），外壳只留欢迎页的新建 / 导入；盯盘没跑时用
    **设置模式网页**（`tsen web --setup`：不建 App、内存库、随机端口、配置读不通也能起来、只开设置 / 持仓 / 向导和修复页）。能热应用的立即生效，其余横幅 + 一键重启。
    向导：基本 → 我的股票（可选找联动）→ 大模型 → 推送（网页上绑定飞书，自动记 chat_id）→ 数据源 → 检查并启动（最后一步才启动盯盘）；进度在 `data/setup.json`，
    appinfo 的 `setup` 字段只有 `tsen init` 拷出示例时是 pending。持仓页复用 ScopeEditor（决策 19），
    加、改、删都不用手改 yaml（2026-12-23）。
    刚上市、日线不到 60 天的美股打不了分：查代码时就说明并改选“直接添加”，`propose`（命令行、飞书也用它）退成归入默认主题的方案，不报错。
    **密钥留在 `.env`、不进钥匙串**（临时签名每次更新 cdhash 都变，
    launchd 的服务读钥匙串会反复弹框、无人值守时失败；命令行、export 也读 .env），页面只显示填没填 + 末 4 位。修复页直接编辑原文（整套验证、指纹、备份进 settings_history）。

27. **美股休市的合约行情**（`weekend.py`、`jobs/collect.py` 的 `collect_perps` / `collect_hourly`、`web/macro_data.py`、`agents/brief.py` 的 weekend；2026-12-23 作者定）：
    分钟线随时能从免费源补，有积累价值的是周末。周末唯一像样的来源是 Hyperliquid 上 trade.xyz 的传统资产永续合约（周末涨跌和实际重开跳空的相关：ES / NQ 0.71、原油 0.90、
    美股持仓对周一盘前 0.96–0.99；Upbit 的 USDT/韩元、币安都不能用）。**合约存在自己的代码下**（`xyz:MU`，来源 `hyperliquid_perp` / `_5m`），原代码一根不变，显示时按
    “原序列休市前最后一根 × 合约从那一刻起的涨跌”接上；映射 `weekend_proxies`（宏观变量 `weekend_proxy`、持仓 `bars.weekend.aliases` > 夜盘别名 > 同名 > ADR），没有替代的
    （VIX、美元指数、美债、韩元……）不补。采集时段 = 每段休市前一天 00:00 到最后一天 22:00 ET；游标只在成功时推进、追补最多 16 天（周一美东 11:00 以前开过一次，整段都是 1 分钟线）；
    失败不推提醒。**周末不推送、检测和回放不读合约**。锚点 / 重开按每个标的自己的成交找（`weekend.pivot`：周六中午所有市场都休，美国休、首尔开的周五首尔照常算）；美股持仓的“实际跳空”是周一 04:00 的盘前正股（周日 20:00 起的夜盘就是同一个合约，接在合约后面）；
    “几倍日常波动”用 20 个日收益、按交易所当地日期切（`weekend.sigmas`）。宏观页加“周末”视图（休市中默认：点线 = 合约折算，没有替代的标“周末无交易”，“24 小时 / 5 天”跨过
    已重开的休市时附“周末合约 x% · 实际跳空 y%”）；周末简报在重开前 150 分钟（美东 17:30）发，只在至少休市 2 天时（`briefs.weekend`）。

## 数据源

yfinance（行情主源、财报日、宏观快照、ZQ 期货）、Alpaca 免费账户（兜底、官方收盘）、Hyperliquid（美股夜盘）、Google News RSS、SEC EDGAR、
JPX、标普新闻稿、MSCI 调整日期、美联储 / BEA / Census / 财政部 / 日本央行官方日程、纽约联储 Markets API、Kalshi 公开行情、Finnhub、OpenDART、本机 LM Studio：都已联网验证
（Finnhub、OpenDART 2026-11-21 拿到 key 后，周六测的；DART 的上线延迟待开盘日测）。
Naver 证券（首尔分钟线，非官方、robots.txt 不允许抓取，默认关）只在周末核实过，开盘时的延迟待测。BLS 日程只用占位邮箱测过解析
（要在 `.env` 填 `BLS_USER_AGENT`，没填就没有 CPI / PPI / 非农 / JOLTS）；Claude / OpenAI 缺 key 没验证；期权、Reddit / X 还没做；
CME FedWatch 本身不能用（对脚本 403、条款禁止抓取）。每个来源的限制（延迟、覆盖、口径）见 docs/decisions.md「数据源」和「联网核实结论」
——例如 SEC 公告的受理时间不能用 submissions JSON。

## 当前状态

- 2026-11-06 发布到 GitHub（公开仓库的第一个提交）。上面的功能都已实现并有离线测试；作者用飞书推送 + 本机网页常驻运行。
- 只离线测过：飞书日历 / 多维表格同步（作者配置里 `notify.feishu_sync` 一直关着）。还没在真实飞书里点过：`/scope add`（同一套逻辑用 `tsen ask "/scope add LITE"` 实测过）。
  占位：Telegram、期权监控。
- 2026-11-07：首尔持仓 + Naver（决策 22）、议息概率（决策 23）、网页的简报存档和灵敏度页（决策 20）上线，都在沙盒里用作者的真实配置试跑过
  （周六休市）；Naver 的延迟（首尔异动 37–146 秒推出）和 ZQ 的盘中更新（延迟最少约 10 分钟）12-05 用一周实盘数据核过。
- 2026-11-21：拆股后现取分钟线换算（决策 21）、检测核心的审查修复；DART 公告与 Finnhub 代查（决策 24），沙盒里用作者的真实配置和 key 试跑过（周六）。
- 2026-11-21～22：11-20 全项目审查里检测、行情、归因 / 简报、宏观、事件日历剩下的 medium 条目，和对这批修复的复查，都已修（降级基线、留一法篮子、篮子缺成分、热更新落在一轮中间、行情兜底与官方收盘、
  归因 / 简报、财政部曲线与期货收盘、夜盘游标、议息推断、财报 key、宏观对账与 JOLTS、Census 完整性；监控范围、网页、飞书那一节 11-27 修，见下一条），829 个离线测试；只有离线测试和沙盒回放，
  没在开盘时跑过。各条细节和残留：docs/decisions.md 的“审查修复（2026-11-22）”、TODO.md。
- 2026-11-27：审查报告第四节（监控范围写入统一走 `ScopeEditor.commit`、单独运行的网页重读配置、撤销核对、网页对话入库、token 过期换新、飞书群聊只认主人、
  多维表格 / 日历的幂等收养……）和对它的复查都已修，862 个离线测试；没在真实飞书、浏览器里点过。细节：docs/decisions.md 决策 14、19、20 的“审查修复（2026-11-27）”；
  第四节剩下的 low 项和残留见 TODO.md。
- 2026-11-28：审查报告的 low 项、行情部分失败（`merge_legs`）、CI（GitHub Actions + ruff）、测试联网拦截、回放与实盘的一致性测试，1028 个离线测试。
- 2026-12-05：v0.2.0 发布到 main（GitHub 上的第二个提交）。用一周实盘数据（`tsen sandbox` 拷来的正式库 + `pmset -g log`）核查：推送链路正常、
  按实盘真实检测时刻重跑的回放和实盘一致；发现简报截掉公告、首尔收盘竞价延后被丢、高考日、东京开盘误报连续失败、合盖睡眠让检测断续等，记在 TODO.md
  「一周实盘核查（2026-12-05）发现的」。同日修了其中四个 bug（简报、东京宽限、竞价延长、高考日），并按作者选的方案 a 处理“正在形成的那一分钟”（决策 2），还没在开盘时跑过。
- 2026-12-11：第二周实盘核查（12-07～12-11，TODO.md「第二周实盘核查」）：方案 (a)、东京宽限、简报公告、SIP 成交量修补、ZQ 盘中更新在实盘里通过；
  合盖睡眠比上周更重（美股盘中 12-08～12-11 只醒 4–6%），能当连续实盘证据的美股盘中只有 12-07 一天；`tsen probe` 还没在开盘时跑过。
- 2026-12-12：macOS app（决策 25）：内核适配、Swift 外壳、build.py 打包、端到端集成（打好的 app 在临时数据目录 + 测试 label 下走完初始化 → 启动 → 重启 → 崩溃拉起
  → 停止、导入旧目录）、真实安装场景的加固（隔离属性、路径随机化 / DMG）、CI 与发布 workflow；1265 个离线测试、82 个 Swift 测试。界面只做了冒烟，没有人工逐项点过；
  真实的“下载 → 仍要打开”流程没走过；GitHub 上的 macOS 任务、发布流程随 v1.0.0（12-14）第一次跑通
  （TODO.md「macOS app」）。
- 2026-12-12：正式数据迁进 app（`tsen migrate`，逐表核对一致），之后正式运行只在 app 的数据目录、由 launchd 托管；项目文件夹的 `data/` 停在这一天、只当备份。
  开发流程跟着改：`tsen sandbox` 默认从正式运行的数据目录拷快照（决策 25「正式运行迁进 app」；开发约定「正式运行与上线」）。
- 2026-12-13：app 内设置与首次向导（决策 26）：/settings、/holdings、设置模式网页 + 首次向导 + 飞书绑定 + 配置修复页、外壳的窗口路由与 JS 桥；
  四路审查和测试 app 上的人工端到端（init → 端口冲突 → 改端口 → 向导 → 加 MU → 启动 → 总览、重启、停止、写坏配置 → 修复页）发现的 20 条都已修；
  1602 个离线测试、116 个 Swift 测试。真实飞书绑定、飞书后台直达链接、Xcode 16.0 编译和几处界面没人工点过（TODO.md「设置界面与首次向导」）。
- 2026-12-17：本机 DNS 对 `api.hyperliquid.xyz` 卡住，夜盘取数每个请求等满超时，盘中检测整轮超时、首尔 / 东京 / 沪深跟着停检。修了：连接超时上限、
  Hyperliquid 熔断、盘中检测每组单独限时（docs/decisions.md「常驻运行的资源」「开发进度记录」）；1613 个离线测试，没在实盘里跑过。
- 2026-12-18：第三周实盘测试（TODO.md「第三周实盘核查」）：插电时不再睡眠、简报准点；冷却跨重启和换段连续；`tsen probe` 第一次在开盘时跑（Yahoo 1 分钟线只晚几秒、
  Alpaca IEX 推流 0.03 秒）；DART list.json 延迟 < 1 分钟；Naver NXT 盘后 K 线约 40 秒定稿。发现 Naver 报价把首尔盘后当成正规时段、probe 漏记 yahoo_rest，
  12-19 已修（决策 22；1626 个离线测试），没在首尔盘后实测过。
- 2026-12-19：刚上市的股票（作者加 ANT，只有 21 个交易日）能从持仓页、`tsen scope add`、`/scope add` 加进来（决策 26）；1635 个离线测试，沙盒网页里用 ANT 真实数据从查代码走到写入、撤销。
- 2026-12-19：新股解禁（招股书解析）、指数纳入与定期调仓进事件日历（决策 13、17）；两轮复查找到的问题都已修；1725 个离线测试，沙盒里联网实测过刷新流程，没在正式运行里跑过。
- 2026-12-19：作者用“直接添加”把 ANT 加进正式持仓，只读检查运行正常；宏观页分组改成持仓在最上面、大宗商品第二；指数新闻检索去掉公司名后缀。
- 2026-12-19：首次设置补上两处英文（作者问“不会中文的人能不能切英文”）：app 欢迎页和“请先拖到应用程序”那一屏右上角有“中文 / English”切换，
  体检与“测试连接”的说明有英文版（决策 20、25）。推送、简报、归因、对话回答仍只有中文。
- 2026-12-19：以上改动（到提交 `94201cd`，含异动拆分色条换色）已打包装进 app，正式运行正常；解禁与指数事件从 12-20 06:40 的刷新起进正式日历。
- 2026-12-19：总览页改版 + 全站左侧栏（决策 20）：24 小时走势、图上批注、原因、对话抽屉；三路审查的 29 条修了 26 条；1819 个离线测试，沙盒网页里用真实数据看过，
  没在开盘时跑过。
- 2026-12-20：app 窗口去掉标题栏和工具栏（决策 25、docs/macos-app.md 4.2）：网页铺到窗口顶，启动 / 停止 / 重启、刷新、在浏览器中打开收进侧栏左下角的“⋯”（原生菜单）；
  测试 app 里实测过拖动、全屏、深浅色、各宽度和提示条；1820 个离线测试、118 个 Swift 测试。
- 2026-12-20：异动详情、简报详情按总览的样子重排（决策 20）；两路审查 16 条都已修；1830 个离线测试，沙盒网页里用真实数据看过，没在 app 窗口里看过。
- 2026-12-20：异动列表、简报列表重排（决策 20）；两路审查 11 处都已修；1840 个离线测试，沙盒网页里用真实数据看过，没在 app 窗口里看过。
- 2026-12-20：日历页、宏观页重排（决策 20）；两路审查 12 处都已修；1842 个离线测试，沙盒网页里用真实数据看过，没在 app 窗口里看过。持仓、灵敏度、设置还没重排（TODO.md「界面打磨」）。
- 2026-12-20 晚：总览大字改成最新成交价（决策 20）、宏观页“24 小时 / 5 天”按交易时间往回数（决策 21），作者在周日晚开盘后发现；两路审查 9 处都已修；
  沙盒网页里用当晚的实盘快照看过。
- 2026-12-20：版本号改为 1.1.0，准备发布（v1.0.0 以来：总览等五个页面重排、app 去标题栏、解禁与指数事件、夜盘熔断、新股加持仓）。
- 2026-12-23：灵敏度页按“分组框”重排（决策 20）；两路审查 7 处都已修；1851 个离线测试，沙盒网页里用真实数据看过、写入和撤销各走过一次，没在 app 窗口里看过。持仓、设置页不动。
- 2026-12-23：持仓页能直接编辑每只的详细信息和它的主题（决策 19、26），布局没动；两路审查 26 条修了 25 条；
  1925 个离线测试，沙盒网页里写入、撤销各走过两次，没在 app 窗口里看过。
- 2026-12-23：归因的输入另存 `attribution_runs`（决策 7）、`tsen export attributions / briefs`；沙盒里用真实异动跑过一次，没在 app 里跑过。
- 2026-12-23：夜盘数据的三处质量修复（决策 16、21）：Hyperliquid 占位 K 线不算成交（LITE 夜盘 σ 原来低估约 11–14%）、兜底的 Alpaca SIP 夜盘 K 线不进检测、
  摊开的 5 分钟线记 `hyperliquid_5m`；库里已有的打开时清理一次。回放推送数量不变，没在 app 里跑过。
- 2026-12-23：夜盘正股另存（决策 21）：`night_bars` + `tsen bars --night` + `tsen export night`，沙盒里取了 12-07 起全部 13 晚；没在 app 里跑过。
- 2026-12-23～24：美股休市的合约行情（决策 27）：周末合约采集与 1 小时线、宏观页“周末”视图、周末简报、`tsen export hourly`；沙盒里采了两个周末、
  网页用真实数据看过、简报预览过；三路审查 20 条都已修，2000 多个离线测试。没在 app 里跑过，周末简报第一次正式发是 12-27。
- 2026-12-24：README 拆分（细节在 docs/zh、docs/en）；版本号改为 1.2.0，发布（v1.1.0 以来：周末合约与周末简报、持仓页编辑、灵敏度页重排、夜盘质量修复、归因输入与新导出）。
  上面 12-23～24 几条写的“没在 app 里跑过”是当时的情况：app 12-23 晚起已在跑这批代码，周末合约、夜盘正股都有数据，正式的周末简报还没发过。
- 各模块验证到什么程度见 docs/decisions.md「开发进度记录」；下一步做什么从 TODO.md 里挑。

## 开发约定

- Python ≥ 3.11（用到 `datetime.UTC`），src 布局。作者日常运行和跑测试的组合：Python 3.12、yfinance 1.7.0、pandas 3.0、numpy 2.5、
  FastAPI 0.162、lark-oapi 1.7.5；yfinance 限定 `>=1.7,<2`（用到 1.x 的内部接口，决策 21）。环境用 uv：
  `uv venv --python 3.12 && uv pip install -e ".[dev,web,feishu]"`（虚拟环境在 `.venv/`，命令前加 `.venv/bin/` 或先 `source .venv/bin/activate`）。
- 在 git worktree 里开发时（Claude Code 常开在 `.claude/worktrees/<名字>`）：正式运行在 app 的数据目录（launchd 托管的 `tsen run`、正式库、真实的飞书），
  项目文件夹（主检出）只放代码；worktree 是沙盒，**不读写项目文件夹、别的 worktree 和正式数据目录的数据和配置**（`worktree.py`，在 `cli.main` 里检查，
  在项目文件夹里运行时什么都不做）。
  - worktree 里没有 `.venv`、`.env`、`config.local/`、`data/`（都不进 git）。借用项目文件夹的 `.venv` 时，它的 editable 安装指向项目文件夹的 `src/`：
    pytest 不用管（pyproject 里配了 `pythonpath = ["src"]`）；`tsen` / `python -m tickersentinel` 前一定加 `PYTHONPATH=src`（忘了加时 tsen
    拒绝运行：当前目录和加载的代码不是同一份检出）。别的直接 import 包的脚本没有这层保护，用
    `python -c "import tickersentinel; print(tickersentinel.__file__)"` 确认。
  - 要用真实数据：先在 worktree 里运行 `tsen sandbox`，拷一份 `.env`、配置、`data/` 的快照。默认从正式运行的数据目录拷（正式 LaunchAgent plist 里的
    `TICKERSENTINEL_HOME`，读不到时 app 的默认位置，`paths.production_home`）；那里没有主库时退回项目文件夹；`--from DIR` 指定别处；`--refresh` 重拷。
    输出开头写明从哪拷的；两边都有主库时以 app 的为准，并提示项目文件夹的数据已不再更新。数据库用 SQLite 的 backup 按快照拷（`tsen run` 正在写也一致；只读打开源库，SQLite 会更新库旁边的 `-shm` 索引，不改数据），
    删掉心跳；源目录不是源码检出、又没有 `config.local/` 时（app 的数据目录），把它的 `config/` 拷成副本的 `config.local/`；`data/scope_history/` 不拷：备份记录写的是源目录的绝对路径，
    在 worktree 里撤销会还原正式配置——`ScopeEditor.undo` 另外拒绝撤销不属于现在这份配置的记录。之后只动这份副本。**不要**加
    `TICKERSENTINEL_HOME=<app 数据目录或项目文件夹>`，配置里也不要写指向它们的路径：tsen 会拒绝运行。副本是一次性的，不合并回正式数据目录；
    新数据源要的历史数据，上线后由 app 的 `tsen run` 自己采集。
  - worktree 里默认不连飞书：推送只打印、日历 / 多维表格同步关闭、`tsen feishu …` 拒绝运行；确实要测飞书时加
    `TICKERSENTINEL_ALLOW_FEISHU=1`（会写真实的会话、日历和表格）。在 worktree 里跑 `tsen run` 时，app 的 `tsen run` 一直在跑：
    网页端口要换（副本 settings 的 `web.port`），行情请求也会翻倍。
  - 多步骤的工作把进度记在 `.work/PROGRESS.md`、中间结论放 `.work/`（已在 .gitignore 里，不进 git）。
- **正式运行与上线**（2026-12-12 起；命令和细节在 packaging/README.md「正式运行在 app 时：开发与上线」）：
  - **看运行状况只读**：app 数据目录下的 `logs/tsen.log`、`logs/launchd.log`，库用
    `sqlite3 -readonly "$HOME/Library/Application Support/TickerSentinel/data/tickersentinel.sqlite3"`（分钟线库 `bars.sqlite3` 同样；WAL 库在盯盘停着时 `-readonly` 打不开，拷出来再看），服务状态用
    `/Applications/TickerSentinel.app/Contents/MacOS/TickerSentinel --cli status`（JSON；退出码 0 = 运行中，3 = 没在运行）。**绝不往 app 数据目录写**：
    不在那里跑会写库、写配置的命令，不手改配置（作者要求的 `/scope`、add-holding 例外）；要试就用 sandbox 副本。
  - **导数据**（`tsen export`）对着 app 数据目录跑：app 装的命令行工具 `tsen export … --out <研究项目里的目录>`（一定带 `--out`：默认写进数据目录的
    `data/export/`），或在项目文件夹里 `TICKERSENTINEL_HOME="$HOME/Library/Application Support/TickerSentinel" .venv/bin/tsen export …`（worktree 里会被拒绝，用 sandbox 副本）。
    export 只读打开两个库，不写库、不推送。
  - **上线**：worktree 里开发、用 sandbox 快照测 → 合回 `dev` → 在项目文件夹（dev）跑 ruff、pytest、`python3 packaging/macos/build.py --install`
    （隐含 `--smoke`；冒烟通过后：ditto 到 /Applications 下的临时名、校验签名 → 服务在跑就用旧 app 的 `--cli stop` → 两次 rename 对换 → 新 app 的 `--cli start`、等到运行中；
    新版起不来就换回旧版并重启；只动正式 label；worktree 里拒绝）。动的是正式服务：由作者执行，Claude 只在作者明确要求时做。
  - **命令行工具**：日常在终端里用 app 菜单栏“安装命令行工具…”写的 `~/.local/bin/tsen`（脚本，指向 app 数据目录）；原来指向项目文件夹 `.venv` 的软链接
    读写的是项目文件夹里的旧数据，先 `rm ~/.local/bin/tsen` 再装。开发时用 `.venv/bin/tsen` 或 `python -m tickersentinel`（worktree 里加 `PYTHONPATH=src`）。
    **不要在项目文件夹里跑 `tsen run` / `tsen web`**：会和 app 重复推送、抢 8765 端口。代码里有保护（`production_guard.py`，在 `cli.main` 里查）：代码来自源码检出、
    又不是 worktree（`worktree.main_checkout`），且正式数据目录 data/ 下（或正式配置的 storage.sqlite_path 旁边）的 `*.run.lock` 被持着（app 的服务在跑）时，`tsen run` 拒绝（`TICKERSENTINEL_ALLOW_SECOND_RUN=1` 放行）、`tsen web` 提醒。
- 测试：`pytest`（asyncio_mode=auto），**全部离线**：`tests/conftest.py` 拦截联网（连接和 DNS 解析只放行本机；不是本机的抛 `NetworkBlocked`，
  并且这个测试判失败，被 except 吞掉的也算——漏换数据源立刻暴露），提供合成的单因子市场（r_i = β·r_m + ε，可注入冲击）和假数据源；
  `settings` 夹具关掉了 `events.macro`（会联网），宏观日程的测试用 `tests/fixtures/macro/` 里截取的真实文件。会静默跳过整个文件的
  （只显示 s）：`tests/test_feishu.py`、`tests/test_feishu_sync.py` 要装 `.[feishu]`（`importorskip("lark_oapi…")`——改了 `notify/feishu.py`
  或 `feishu/` 却以为测试通过了），`tests/test_web_*.py` 要装 `.[web]`（`importorskip("fastapi")`）。
- 修改检测逻辑必须补测试；调整阈值前先用 `tsen replay` 看推送数量的变化。
- 提交前跑 `ruff check src tests` 和 `pytest -q`（CI 在每次推送时跑同样两步）；ruff 只开 E / F / W / B，确有理由时用 `# noqa: 规则 - 原因`。
- 配置：资产清单与警报标准只在 `assets.yaml`（夜间信号的阈值见决策 1；`settings.yaml` 里不要再写 `universe.watchlist`，两处都写会报错），
  板块联动只在 `themes/`（`config.local/` 同样分三处）。测试的 `settings` 夹具读冻结的 `tests/fixtures/config/`（要改测试用的配置就改那一份）；
  只想留几个资产时用 `conftest.isolate(settings, symbols)`（同时清掉主题同业、只留 symbols 里的夜间信号）。新增资产类别：`AssetClass`
  + `ASSET_CLASS_NAMES` + `default_class_rules` + `detect/clock.py` 的 `clock_key` / `build_clock`
  （要让主题里的夜间信号自动归到新类别，再改 `_infer_class`）。海外交易所要切盘前盘后：在 `detect/clock.EXTENDED_HOURS` 加
  （盘前开始、盘前结束、盘后结束，当地时间），并要有能取到那段数据的行情源（首尔是 Naver 的 NXT）。
- 要“这只股票的基准 / 同业 / 板块新闻 / 领域”时，一律用 `Universe.benchmark_for / peers_for / sector_news / focus_text`，不要用全局的
  `universe.benchmark`（那只是没写 theme 的资产的兜底）。伪代码永远不去数据源取，一共两种：同业篮子 `basket:<主题>`（持仓本身也是这个主题的同业时，
  它的基准是不含它自己的 `basket:<主题>:-<代码>`，留一法）和夜间篮子 `night:<主题>:<交易所>`（night: 是 `Universe.instruments` 里的只盯盘资产，会作为 alerts.symbol 入库；两种都会出现在 alerts.benchmark 列）。
  取行情前用 `Universe.basket_members` 换成成分（两种都认），
  只需跳过时用 `config.is_pseudo`；显示用 `Universe.display`（没有配置时用 `config.pseudo_label`）。
- 预览模式（`App(dry_run=True)`：`tsen brief / events / tick` 不加 `--send`、`tsen check`、`tsen ask` 不加 `--keep`、`tsen web --preview`）用内存数据库
  （`tsen ask` 和 `tsen web --preview` 另带 `copy_db=True`，是主库的内存副本，其余是空库），分钟线库只读：推送只打印到终端，不同步飞书、
  不采集、`/scope` 不写配置文件。新功能也要遵守。
- 改库表结构：主库是作者长期运行、一直在积累的（alerts 是决策 7 的数据集），`CREATE TABLE IF NOT EXISTS` 不会改已有的表。给已有的表加列，
  除了改 `storage._SCHEMA`，还要在 `Storage._migrate` 里补（现在只给 alerts 补了 macro_json / segment / benchmark / settled_json；分钟线库还没有这一步）；
  只用新建库的测试测不出漏写的 `_migrate`：加列时照 `tests/test_macro.py` 的 `test_old_database_gets_macro_column` 补一条
  （手工建缺列的旧表 → 打开 Storage → 查 `PRAGMA table_info`），加表照 `tests/test_web_core.py` 的 `test_messages_table_added_to_old_database`。
  新列上的索引要放进 `_migrate`、排在加列之后（`_SCHEMA` 先执行，旧库上那一列还不存在）。新表直接写进 `_SCHEMA` 就行。
- 常驻运行（细节见 docs/decisions.md「常驻运行的资源」，取数失败和休市分开、pandas 3 时间戳见决策 21，misfire 设置的原因见决策 13「防漏发」）：
  - 用 yfinance 下载一律走 `YFinancePriceSource._download`：下载后释放线程和时区缓存库连接（否则句柄、内存一直涨），并把“取数失败”
    和“没数据 / 休市”分开。`tsen` 启动时把句柄软上限调到 10240。
  - 常驻任务（盘中检测、分钟线采集、看门狗）用 `max_instances=1` + coalesce + `misfire_grace_time=None`（macOS 休眠时调度器的时钟不走，
    默认 1 秒宽限会丢掉醒来后的第一次触发），外面再包超时（`App.job_timeout`、`scheduler.WATCHDOG_TIMEOUT`）：请求挂住不返回时，
    任务会永远停摆且没有提示。各数据源自己也要有超时（`make_client` 的连接超时最多 5 秒）。盘中检测每组另有限时（`monitor.GROUP_TIMEOUT`）：
    一个市场的数据源慢不能拖住别的市场；连不上的数据源抛 `SourceUnavailable`，共用的源可以照 Hyperliquid 那样熔断（2026-12-17）。
  - pandas 3 的时间戳默认是微秒、单位随来源而变：换算 UTC 秒用 `(idx.tz_convert(UTC) - pd.Timestamp(0, tz=UTC)) // pd.Timedelta(seconds=1)`
    （barstore.py），或先 `.as_unit("ns")` 再取 `asi8`；不要直接 `asi8 // 1e9`。
- 新增数据源：实现 `sources/base.py` 的接口 → 在 `sources/__init__.py` 注册 → 用 `httpx.MockTransport` 写解析测试。
- 新增事件来源：实现 `EventSource.collect` → 在 `sources/__init__.py` 的 `build_event_sources` 注册；财报事件的 key 必须用 `models.earnings_key`。
  来源名（`Event.source`）一律加进 `models.EVENT_SOURCE_RANK` 和 `feishu/calendar_sync.py` 的 `SOURCE_NAMES`：没登记的可靠程度按 9 算
  （比 yfinance 的 4 还低）——同一轮刷新里同 key 的几条按“手工 > 已确认 > 有精确时间 > 来源等级”只留一条，它排在最后；库里同 key
  已有更可靠来源的记录时，`upsert_event` 忽略它的未确认更新（除非那条已经 `STALE_DAYS` = 3 天没被原来源报告）。`SOURCE_NAMES` 是
  飞书日历和网页日历页共用的显示名。
  宏观日程放 `sources/events_macro.py`：继承 `_CachedSource`（下载失败沿用上次结果），用 `macro_event()` 生成事件（kind = macro，
  symbol = 分组代码），key 跨改期保持不变（按数据所属期间 / 当年第几次会议，不按发布日期）。
- 新增推送渠道：实现 `notify/base.py` 的 `Notifier` → 在 `notify/__init__.py` 注册。构造时缺密钥 / 没装 SDK 抛 `ValueError` / `RuntimeError`，
  `build_notifier` 会警告并退回 console，不要让它崩溃。
- 新增大模型供应商：实现 `llm/base.py` 的 `ChatProvider` → 在 `llm/client.py` 的 `build_provider` 注册；OpenAI 兼容的服务只需在
  settings.yaml 加一个 `openai_compat` 档案。
- 新增对话工具：在 `ChatTools.specs` 加一个 `ToolSpec`（JSON Schema；依赖缺失时不提供）→ 实现方法（放 `ChatTools` 或 `ToolSession`；
  要给新闻编号的必须放 `ToolSession`）→ 在 `ToolSession.execute` 的 handlers 里登记。必须只读；参数错抛 `ValueError`、数据源错抛 `SourceError`，
  由 `execute` 统一转成 `ToolOutput(is_error=True)`，不能让异常打断对话；结果用紧凑 JSON 或短文本，时间换成读者本地时区；代码用 `resolve`
  解析，标的、名称都来自 `settings.universe`，不写死。需要模型遵守的用法写进 `agents/chat.py` 的 `chat_system`。测试放 `tests/test_chat_tools.py`。
- 网页：页面路由放 `web/pages/<页面>.py`（`render(request, "<页面>/x.html", nav=...)`，在 `factory.py` 里 include_router），模板继承
  `base.html`，样式和脚本放 `static/css|js/<页面>.*`，模板里一律用 `{{ static('css/<页面>.css') }}` 引用（带版本号；写死 `/static/...`
  时浏览器会一直用缓存里的旧文件），颜色只用 app.css 的变量。写接口靠中间件校验 token，后端不用另外处理；前端的写请求用 htmx 或
  app.js 的 `tsen.fetch` / `tsen.json`（自动带 `X-Tsen-Token`），裸 `fetch` 会被 403。测试用 `tests/web_support.py`
  （`make_ctx` / `client` / `write_headers`，httpx ASGITransport，离线；`write_headers` 自己带了 token，测不出前端漏带）。
- 网页上的文字（决策 20「中英文界面切换」）：模板里写 `{{ _("中文") }}`（带变量 `_("{n} 条", n=x)`；带 `<code>` 这类标签的固定文案用 `_h`），
  Python 里 `i18n.t("中文")`（别 `from … import t` 到有局部变量 `t` 的函数里，会被遮住），脚本里 `tsen.t("中文", {变量})` / 页面脚本的 `L()`；
  再把英文加进 `web/i18n_en.py` 或 `static/js/i18n.en.js`（同一句中文只收一次，ruff F601 报重复）。`tests/test_web_i18n.py` 会抓出没包、没收、
  英文页面上还剩中文的地方。体检、“测试连接”的文案（`checks.py`，和会冒到体检里的异常说明：`sources/ llm/ notify/`）
  底层只写中文，英文加进 `web/check_text.py` 的短语表，漏了时 `tests/test_web_check_text.py` 失败。数据里的中文（配置名、段名、分组名）显示时也过一下 `_()`；要缓存的页面数据，缓存 key 带上语言。
- 以 `_pct` 结尾的字段都是百分数（-2.8 表示 -2.8%）。
- 密钥只放项目根目录的 `.env`（不进 git；提交的是空白模板 `.env.example`，仓库是公开的，模板里绝不能出现真实值）；不要把用户邮箱等
  个人信息写进代码或提交到 git（SEC 的联系邮箱也放 `.env`：`SEC_EDGAR_USER_AGENT`）。新增密钥：在 `Secrets` 加字段，并在 `.env`、
  `.env.example` 和 `docs/zh/configuration.md`、`docs/en/configuration.md` 的密钥表格里各补一行；要在设置界面里填的，再加进 `secrets_store.ENV_KEYS`（`EnvFile` 只认这里列的键）。
- 设置界面（决策 26）：新字段进界面就加进 `settings_schema.FIELDS`（key 必须是 Settings 里真实的路径）；标 `hot` 之前要确认 `App.apply_settings` 真能让
  使用方读到新值并补测试（`tests/test_settings_apply.py`），拿不准标 `restart`。设置界面的新页面也遵守 API 优先（逻辑在 JSON 接口和 `*_data.py`，脚本只渲染），
  组件用 `static/css/ui.css`；只在 app 里能做的动作（启动 / 重启盯盘、打开文件夹）走 JS 桥 `tsen.native`，普通浏览器里退化成文字提示。
- 注释和推送文案用中文，标识符用英文。
- 用户文档（2026-12-24 从 README 拆出）：README 只放简介、功能要点、免责声明、快速开始和文档目录，**细节一律写进 `docs/zh/`、`docs/en/`**
  （两边文件名、小节一一对应：macos-app、command-line、configuration、feishu、usage、monitoring、data、deployment），开发说明在 `CONTRIBUTING.md` / `CONTRIBUTING.en.md`。
  改了命令、配置项、网页、推送行为，中英文同一篇一起改；每件事只在一篇里写全，别处用链接。`docs/` 根目录下的是开发者文档，不要混进去
  （`docs/macos-app.md` 是外壳的设计规格，`docs/zh/macos-app.md` 是使用说明）。改小节标题前先 `git grep` 一下：代码注释、配置注释、体检提示里按标题引用。
- 发布与 macOS app（决策 25、docs/macos-app.md、packaging/README.md）：
  - **版本号只在 `src/tickersentinel/__init__.py` 的 `__version__`**（pyproject 是 dynamic；build.py、Info.plist、DMG 名、release.yml 的标签核对都读它，
    `tests/test_version.py` 守着）。发布由作者推 main 和 `v*` 标签，Claude 不推、不打标签。
  - 一个内核、多个发布目标（源码检出、`uv tool install`、macOS app）：功能只写在 `src/tickersentinel/`，**外壳不写业务逻辑**（要什么状态就让内核在 appinfo / 网页里给）。
    外壳的纯逻辑放 `TickerSentinelCore`（不 import AppKit / SwiftUI，要有测试），界面和系统调用放 `TickerSentinel`；最低 macOS 14、要在 Swift 6.0（Xcode 16.0）上能编：
    macOS 15+ 的 API 用 `if #available`，不用 6.1 起才有的写法（参数列表末尾的逗号之类），CI 在 16.0 上另编一遍。
  - **改了内核要能在 wheel 里跑**：数据文件放包里（pyproject 的 `[tool.setuptools.package-data]`）、路径一律走 `paths` / `settings.resolve_path`，不假设源码检出；不往包目录里写东西
    （app 里预编译了 .pyc、带签名）；用到新依赖就 `build.py --update-lock`（忘了时 `tests/test_requirements_lock.py` 失败）。改完跑 `python3 packaging/macos/build.py --smoke`（不出 DMG，有缓存时半分钟左右）。
  - Swift：在 `packaging/macos` 下 `swift build`、`swift test`（Swift Testing，命令行工具里没有 XCTest）。本机命令沙盒会间歇性挡住 Swift Testing 的宏插件
    （“plugin for module 'TestingMacros' not found”）：不是代码问题，关掉沙盒重跑那一条 swift 命令。
  - **测试 app 的安全红线**：绝不碰正式 LaunchAgent label（`io.github.fengchaoya.tickersentinel.monitor`）和正式数据目录（`~/Library/Application Support/TickerSentinel`）。
    一律用临时数据目录（只放 `tsen init` 出来的示例配置和空白 .env）+ `TSEN_LAUNCHD_LABEL=io.github.fengchaoya.tickersentinel.test` + 另一个网页端口；
    外壳的 `--cli` 子命令都带 `--home`；`open` 打开界面时环境变量不会从终端继承，测试 label 要用 `open -n --env TSEN_LAUNCHD_LABEL=… <app> --args --home <临时目录>` 传。
    结束时 `--cli stop`（bootout）、删测试 plist，`launchctl list | grep -i tickersentinel` 应为空；界面在 `~/Library` 下按 bundle id 建的 Preferences / WebKit / Caches /
    HTTPStorages 测完删掉（原来就有的不删）。

## 常用命令

```bash
tsen check                 # 检查配置、密钥与各数据源
tsen replay --days 5       # 回放最近 5 个交易日，评估阈值
tsen brief premarket       # 生成一份盘前简报，只打印（加 --send 才推送）；tsen brief weekend 是周末简报
tsen events                # 刷新事件日历并生成汇总，只打印（加 --send 才推送）
tsen tick                  # 立即检测一次（各资产按自己的交易时段）
tsen assets                # 盯盘资产与警报标准，换算成几倍 σ
tsen scope                 # 监控范围：持仓 × 主题（基准、同业、夜间信号、相关公司、检索词、板块指标）
tsen scope add LITE        # 给新持仓找联动、出方案、回放预览，确认后写入（suggest 只出方案；remove；undo；check 联动体检）
tsen scope prompt LITE     # 给 Claude Code 准备联动候选的上下文（项目技能 add-holding；写到 data/scope_candidates/LITE.json）
tsen scope tune MU         # 调警报阈值：按日波动建议或 --day 5,8,12 --rapid 60:3，回放对比改前改后，确认后写入
tsen macro                 # 宏观快照
tsen ask "MU 今天为什么跌？"  # 在终端里测试对话（带工具）；加 --keep 用正式库并记住上下文（/new 清空）
tsen feishu setup          # 飞书：建立长连接，打印发消息会话的 chat_id
tsen feishu test           # 飞书：向 FEISHU_CHAT_ID 发测试消息与回复
tsen feishu calendar-setup # 建飞书日历、共享给用户并同步已有事件（可重复运行）；找不到 open_id 时加 --open-id ou_xxx
tsen feishu bitable-setup  # 建异动多维表格、共享给用户，并写入已有异动
tsen feishu sync           # 立即同步日历 / 表格，并拉回 label / notes
tsen web                   # 本机网页（tsen run 已在运行就打开浏览器；--preview 用正式库的内存副本）
tsen web --setup           # 设置模式网页：不盯盘，只有设置 / 持仓 / 首次向导 / 配置修复（配置读不通也能开；随机端口）
tsen bars                  # 本地分钟线库：每个代码存到了哪天；--backfill 补最近 29 天（不开 tsen run 也行）
tsen bars --night          # 取美股夜盘的正股成交（Alpaca SIP + Blue Ocean），另存 night_bars、不动 Hyperliquid 夜盘（tsen run 每天自动取最近几晚）
tsen bars --weekend        # 取美股休市时段的周末合约（Hyperliquid）和合约的 1 小时线（tsen run 每轮自动取）
tsen bars --repair-volume  # 用 Alpaca SIP 整天替换美股分钟线，补上 Yahoo 缺的成交量（默认全部历史；tsen run 每天收盘后自动修最近几天）
tsen sandbox               # 开发用：在 git worktree 里拷一份正式数据目录（app 的；没有主库时项目文件夹）的 .env、配置、data/（--refresh 重拷；--from DIR 从别处拷）
tsen init                  # 建数据目录：config/（示例）、.env（权限 600）、data/、logs/，从不覆盖（--home DIR 指定）
tsen migrate --from DIR    # 把旧的源码目录（或别的数据目录）的 .env、config.local/、data/ 搬到数据目录（只读源目录；目标已有主库时拒绝）
python3 packaging/macos/build.py --smoke   # 打 dist/app.noindex/TickerSentinel.app 并冒烟（--dmg 另出 DMG；--clean 先清；--update-lock 重新生成依赖锁）
python3 packaging/macos/build.py --install # 上线：打包、冒烟，再停正式盯盘 → 替换 /Applications 里的 app → 启动（失败换回旧版；只在项目文件夹里用）
tsen probe --minutes 30    # 开发用：量各路行情的延迟（开盘时跑；明细和汇总写到 data/latency_probe/）
tsen export events --out DIR  # 给研究项目导出：重跑检测的事件表 + 用到的分钟线和日收盘（bars / night / hourly / daily / alerts / messages / briefs / attributions 也可单独导；格式见 docs/data-interface.md；对着 app 数据目录跑，见开发约定「正式运行与上线」）
tsen run                   # 常驻运行（作者的正式运行由 app 的 launchd 服务托管：不要在项目文件夹里另跑）
pytest -q                  # 跑测试（CI：.github/workflows/ci.yml，3.11 / 3.12、TZ=UTC、有跳过就算失败；macos.yml 另跑 swift build / test 和打包冒烟）
ruff check src tests       # 静态检查（配置在 pyproject 的 [tool.ruff]；没装时 uvx ruff@0.17.6 check src tests）
```
