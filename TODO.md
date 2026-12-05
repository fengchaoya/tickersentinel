# TODO — 以后接着做的改动

> 这里集中记录还没做的功能、还没核实的事项、已知没修的问题，以及发布前审计里有意没改的项。
> 已经做完的设计：结论在 [CLAUDE.md](CLAUDE.md)，细节和理由在 [docs/decisions.md](docs/decisions.md)（「关键设计决策」「开发进度记录」）；
> 做完一项就从这里删掉，结论写进 CLAUDE.md，细节写进 docs/decisions.md。
> 原则（作者 2026-11-06）：现在的版本已经能稳定长期运行，改动以“不改现有功能”为前提。

## 下一步功能

1. **推送渠道：Telegram**（`notify/telegram.py`，文件开头有实现计划）。作者现在用飞书、一切正常，再加一个 IM 不是优先事项，暂缓。
   做的时候复用同一个 `ChatAgent`（双向对话），长轮询、不需要公网地址（决策 8）。
2. **飞书同步的收尾**（决策 14）：
   - `tsen check` 用只读 GET 探测日历 / 多维表格的权限（现在要用 `tsen feishu sync` 实测）；
   - `tsen feishu sync` 与 `tsen run` 同时写同一张表时，锁只在进程内：考虑加文件锁，或者至少给出警告。
3. **期权异动监控**（第 4 阶段，`detect/options.py`）：先做零成本的快照差分版（MU / SNDK / SKHY 的期权都已上市；SKHY 的流动性核实过——有周度到期、
   未平仓量和 MU 相当，见 docs/decisions.md「联网核实结论」第 3 条）。现在只有占位：`diff_snapshots` 抛 `NotImplementedError`，`sources/base.py` 的 `OptionsSource`
   没有实现，`monitor.options.enabled: false`。
4. **事件日历扩展**：
   - 韩国 DART 已接（公告进新闻流、业绩说明会 I003 → 确认的财报时间、内部人交易计划 D005 的卖出 → 拟减持），这次没做的：
     对方公司提交、提到持仓的公告（如供应商的 `단일판매ㆍ공급계약체결`，按 corp_code 拉不到）；相关公司（三星）的公告进新闻流
     （新闻只查持仓 + 别名，三星的业绩快报只靠 Google News；事件日历照收三星的 IR）；6-K 与 DART 的跨源去重（SK 海力士的 6-K 多是
     DART 公告的英文版、晚几个小时，两条都保留）；D002（高管持股变动）里的大额买卖；业绩快报以外类型的原文摘要（问询回复、传闻澄清的正文）；
     代码表第一次下载要等 `tsen run`（预览模式不下载，`tsen check` 只提示）；
   - 424B7 / S-3ASR 转售与锁定期条款自动提取；
   - SKHY 的 ADS 存托上限变化。
5. **检测**：
   - σ 的日内画像：开盘后半小时的波动是全天均值的两三倍（U 形），σ_1m 用全天的 MAD，开盘时 5 分钟档偏灵敏（决策 2「已知可以改进的」）。
     用户 10-24 说开盘照常报告，暂不做。
   - 铠侠（285A.T）阈值要不要放宽：东京时段起伏极大，10 天回放 26 条；用户 10-24 决定先维持现状。
   - 美股周末（周五 20:00–周日 20:00）：在 `UsEquityClock` 加 kind="weekend" 的段，`hours` 加 24x7（决策 16）。周末无法交易，暂不盯。
   - 首尔盘前段只有 50 分钟，σ 样本永远不够（前 5 段最多 45 个 5 分钟收益，要 150 个），急涨急跌在盘前只按百分比阈值（决策 22）；
     可以让盘前借用正规时段开头的 σ，或降低盘前的最少样本数。
   - 监控取首尔历史时只有 Naver 的约 6 天 + yfinance（缺 15:00 以后）；本地分钟线库已经在积累完整数据，可以让基线估计先读库。
   - 美股同组里 `hours: regular` 的资产也会带上盘前盘后的高低点（首尔这次改了，美股为了不改行为没动）。
   - SKHY 改成只盯盘之后，它的美股时段异动和首尔持仓不同时段，合并推送只在首尔盘后 / 美股夜盘重叠时发生；SKHY 要不要改成 `hours: extended`
     （不盯夜盘）由作者定（决策 22）。
   - 首尔持仓的夜间 / 周末参考：trade.xyz 上有韩股永续合约 xyz:SKHX、xyz:SMSN、xyz:KR200（2026-11-07 看到，没接），24 小时交易，
     可以在首尔休市时（美东白天、周末）给 000660.KS 当参考价。
6. **议息概率**（决策 23）的可选扩展：
   - 近端会议的概率一天内变化 ≥ 15 个百分点时推送一次提示（阈值放 settings，默认关）——调研建议过，这次没做。
   - SOFR 期货（SR1 / SR3）做第二个期货口径的交叉核对；亚特兰大联储 MPT（期权隐含的尾部）——调研里能用，没接。
   - 回放 / 事件研究：`alerts.macro_json` 现在带 `fed_odds`，可以看“议息概率大幅变化”与板块异动的关系。
7. **灵敏度页**（决策 20）的局限：回放对比只看这一只，同主题一起动时合并推送的变化（别的持仓那一侧）不算进去；最多回放 20 天
   （yfinance 1 分钟线只有约 30 天，可以改成读本地分钟线库）；z 值、hours 不能在页面上改（`tsen scope tune` 也不改）。
8. **其他**：
   - 归因准确率评估（利用 alerts 表的 `label` / `notes`，决策 7）；
   - 简报里加入成交量和资金流指标；
   - 总览的宏观看板可以改成读分钟线库（现在每个打开的页面每 60 秒各自取一次 Yahoo，见下面「发布前审计未改的项」）。

## 待核实

- **Finnhub 修之前写进库的坏财报行**（决策 24）：主目录的库里如果已有 `source='finnhub'`、symbol 是海外代码（2330.TW、ASML.AS……）的
  earnings 行，要 3 天才被 yfinance 覆盖、覆盖时推一次假“改期”。上线后在主目录查一次
  `SELECT key, symbol FROM events WHERE source='finnhub' AND key NOT LIKE 'earnings:' || symbol || ':%'`，有的话删掉。
- **Claude / OpenAI**（缺 key）：`claude-sonnet-5-5` + `web_search_20260209` + `fallbacks: "default"`，以及 OpenAI `gpt-5-mini` 的实际调用
  （`tsen check` 会对 `llm.tasks` 用到的每个供应商做一次连通测试）。Claude 的工具循环只用假的 SDK 客户端（`tests/test_llm.py` 的
  `FakeAnthropic`）测过，请求形状没经过真实 API 校验；`claude_research`（`llm.tasks.scope` 的备用档）也还没真实调用过。
- **Alpaca / Yahoo 的日线在除权日、收盘前后的真实样子**（决策 18）：Alpaca 盘中 / 收盘刚过时会不会返回当天的在途日 K（现在不依赖：
  `closed_rows` 只认收盘 21 分钟以后的当天行）；Yahoo 除权日早上是不是“历史还没换算、也没有拆股记录”（`_unrecorded_split` 按这种情形设计，
  只用合成数据测过）。下一次持仓 / 同业拆股时看一眼日志里的“按拆股换算 / 差距超过 2%”警告。
- **宏观官方日程每次都返回完整清单吗**（决策 13 的对账依赖它）：财政部拍卖、日本央行、Census 没联网核实；BLS 的 ics 会不会滚动掉已发布的条目
  （决策 17）。首次上线后留意每晚汇总里的“已从官方日程移除”是不是真的取消。
- **飞书日历 / 多维表格**（不需要新 key，需要开通 `calendar:calendar`、`bitable:app`）：只用 `tests/test_feishu_sync.py` 的 FakeFeishu
  离线测过，请求字段、枚举、响应键已对照 lark-oapi 1.7.5 源码。上线步骤见 docs/decisions.md「开发进度记录」。重点看：全天日程的结束日期是否确实
  不含当天（目前依据 larksuite/cli 的处理推断）；订阅后日程详情是否可见；batch_create 之后马上检索能否检到新行（索引有延迟的话会被
  误判为已删除）；idempotency_key / client_token 的去重时效（文档没写），以及同一个键、不同请求体时飞书返回什么（2026-11-27 的“先读表收养 / 沿用
  未确认的幂等键”按“原样返回第一次的结果”建模）；群聊只回答主人（`FEISHU_OWNER_OPEN_ID`，决策 14）也只用 FakeChannel 测过。
- **飞书 `/scope add`**：还没在真实飞书里点过（`tsen ask "/scope add LITE"` 走的是同一套逻辑）。
- **BLS 发布日程**：只用占位邮箱测过解析（`.env` 的 `BLS_USER_AGENT`）。
- **Naver 首尔分钟线的实际延迟**（周一 11-09 KST 开盘时，决策 22）：09:05 KST 左右连续请求，最后一根和 `localDateTimeNow` 差多少，
  正在走的那一分钟会不会出现、会不会被改；报价接口开盘时的 `marketStatus` / `overMarketPriceInfo.overMarketStatus` 取值
  （代码按 OPEN 判断，只用收盘后的响应测过）。
- **2026-11-19 是否高考日**（수능；往年 KRX 10:00–16:30、NXT 不开盘前）：exchange_calendars 4.13.2 的 XKRX 没有这个特例；
  要么等 exchange_calendars 更新，要么加一个“特殊交易日”覆盖（Naver 的 `openTime / closeTime` 可以参考）。
- **11-06 首尔停牌半小时**：两只股票 09:03–09:33 都没成交（像熔断 / 停牌），没查到新闻证实；停牌在分钟网格里是前向填充，
  检测上不会当成急涨急跌，但没专门测过。
- **DART 的延迟**：开盘日实测 list.json / 公司 RSS 相对提交时刻的延迟（官方说原文提交后约 15 分钟才能下载）；RSS 的窗口是 7 个日历日
  还是 5 个营业日；D005 更正报告（`[기재정정]`）的 `<CORRECTION>` 块格式还没有真实样本（测试用的是人工插入的）。
- **ZQ 期货的盘中更新**（决策 23）：周六上线，只看了 `exchangeDataDelayedBy: 10`；交易时段核实一次 Yahoo 上的实际延迟，
  以及盘中概率随分钟线更新的情况。

## 已知问题（没修）

- **工程（审查报告第五节，2026-11-28 做了 CI、ruff、测试联网拦截、exchange-calendars 限定 <5）**：还没做的——
  （回放与实盘的一致性测试 2026-11-28 加了，`tests/test_replay_live_consistency.py`；它发现的稀疏段不一致已修）
- 回放与实盘的一致性测试（同一份合成行情逐分钟跑 `IntradayMonitor.tick` 和 `run_replay`，断言推送集合相同）；CI 还没在 GitHub 上真正跑过；
  新装的环境会装到 yfinance 1.8.0（作者本机 1.7.0）：测试和一次 `tsen check` 都过了，常驻运行没在 1.8 上跑过。

- **上海 / 深圳的交易日历只到 2026-12-31**：exchange_calendars 4.13.3（2026-11-14）仍没有 XSHG 2027 年的节假日（上交所一般在 12 月下旬公布）。2027-01-01 起监控范围里的 .SS / .SZ（示例配置光模块主题的 A 股夜间信号）停止检测，推一条“交易日历到期”的提醒，其他市场照常；新版本收录 2027 年后 `uv pip install -U exchange-calendars` 并重启。
- 报价的时段标签不认提前收盘日（11-27 半日市 13:00–16:00 ET 的分钟线仍标为 regular）。
- 海外代码（.KS）在首尔交易时段也显示 closed（只有日线）。
- 飞书日历 `invite_user` 从 true 改成 false 不会移除已加的参与人（决策 14）。
- Yahoo 的首尔、东京分钟线标明延迟 20 分钟，这两个市场的异动推送天然晚约 20 分钟（首尔可以开 `sources.prices.korea: naver`，决策 22；
  东京还没有替代来源）。
- 简报正文里相邻的两个来源链接之间没有分隔（排版成“ad-hoc-news.deSEC EDGAR”，网页和飞书都一样）；对话回答由 `ToolSession.link_refs`
  加了顿号，简报没有。可以在简报那边做同样的处理，或在 `md_to_html` 里给相邻链接加分隔。
- `.env` 没填 `BLS_USER_AGENT` 时日历里没有 CPI / 非农 / PPI，对话会据此答“下周没有 CPI”（2026-11-01 实测）：要提醒用户填上。
- 降级简报（没有大模型时）只显示前 5 条，却把选中的条目全部标记为已读。
- Yahoo 连续合约（CL=F、GC=F、ZN=F）换月时分钟线会跳一下，宏观页的图上不调整（ZN=F 换月那一晚的折算收益率也会跳，决策 21）。
- 只开 `tsen web`、没开 `tsen run` 时分钟线不自动更新（宏观页能“现在补抓”）。

### 审查修复（2026-11-22）后的残留

细节和理由在 docs/decisions.md 对应决策的“审查修复（2026-11-22）”。

- **行情**（决策 18）：prices-1 / prices-4 2026-11-28 已修（`merge_legs`）；残留：`FallbackPriceSource` 和 `_HistoryThenLive` 没改写成 `merge_legs`
  （只修了语义）；美股这一路内部（Fallback / OfficialClose）的日线失败不带 `failed`、报价没有 `failed`；主源没数据、兜底真的报错时仍算取数失败
  （04:00 头几分钟 Alpaca 恰好出错会记一次检测失败）；单一数据源内部某只持仓没取到现在也算检测失败（可能比原来多几次失败提醒）。
  反向的拆股推断：Alpaca 没换算、Yahoo 已换算历史却没有拆股记录时，会被当成 Yahoo 滞后、换成旧价格（不太可能的组合）。兜底拆成 SIP + IEX 两截时，
  volume_ratio 的窗口跨两种成交量口径。
- **降级基线**（决策 3）：网页总览还没显示心跳里的 `degraded`，推送正文也不注明“基线降级”；降级期间参照价是收盘前最后一分钟（差收盘竞价）；
  一个代码一直没数据（退市、写错）时每段都处于降级、每小时多一次整段历史取数。
- **篮子**（决策 19）：主题只有 2 只美股同业、其中一只是持仓时留一法篮子只剩 1 只，`scope/health` 算不出篮子 R²；旧 alerts 行的 benchmark 还是
  `basket:<主题>`（不迁移）；`scope/discover.py` 并入已有主题时 `join_scores` 的残差相关会把自己算进去。`tsen check` 的主题标签改了写法，没有单独的测试（要联网）。
- **简报 / 归因 / 对话**（决策 6、12）：盘前简报里昨收显示“—”时没有用日线补上昨天的官方收盘；没有起点的全天累计，候选新闻用窗口开头（默认 18 小时）
  近似上一段收盘，周一跳空回看不到周五收盘；没做“公告 / 持仓公司新闻优先”的配额。`link_refs`：中文顶级域后面直接跟中文时（“打开https://例子.中国后文”）
  会删到下一个空白或标点；单标签 IDN 主机、不带协议的“www.evil.com”不删。
- **事件日历**（决策 13、17）：财报“同一次”按 45 天 / 60 天的经验阈值认——相距不到 45 天的两次真实财报会并成一次、改期超过 45 天会换 key、两家来源
  一家只报下一次另一家只报下下一次且相距 45–60 天时会错并。宏观对账是立即删除、没有 STALE_DAYS 宽限；`pair_moves` 把“一场取消、31 天内同标题新排一场”
  当成改期，标题改了的改期仍报移除。Census 的 `_years_seen` 只在进程内（重启后第一轮下一年页 404 仍按“未公布”），部分失败的错误不进 `RefreshResult.errors`。
  BEA 的 GDP 阶段 / PCE 月份仍按发布月推算（停摆补发时撞 key：现在记警告、丢后一条）；JOLTS 的 `late_from_day = 20` 是经验值。6-K：反例只有合成句子；
  发布句里同时提到 dividend 的业绩预告会漏掉；“before the market opens / after the market close” 不填 time_hint；要不要把 6-K 限定在 `filing_symbols`
  由作者定（会改变相关公司的覆盖面）。
- **宏观快照 / 议息**（决策 15、23）：分钟线采集的 `collect_curve` 不走财政部曲线的缓存，快照也没改成优先读库；期货延迟超过 30 分钟时收盘后半小时起
  “较美股收盘”显示 —；`prev_day_end` 让 ^TNX 早上 08:20 前把“昨天较前天”标成“较昨收”。刚开完会、下个月也有会议且 w > 0.8 时显示会前区间，
  没有“纽约联储还没更新”的标注。
- **分钟线库**（决策 21）：停机超过 3 天再重启，3 天以前的那段夜盘不补（Hyperliquid 只剩 5 分钟线）。
- **审查报告的 low 项（2026-11-28 逐条复核并修了，细节在各组笔记、docs/decisions.md「开发进度记录」11-28）**，没修 / 残留的：
  海外只有日期的事件按当地日期算“明天”（evmacro-6，不修：韩股多在盘前、东京多在盘后，任何默认时刻都会弄错一边；要修得给 Event 加“day 的时区 / 时刻估计”）；
  宏观日程没有逐来源的期望检查（字段改名只剩一部分条目时仍会静默变少，evmacro-5 只防了“全空”）；纽约联储 EFFR / 日程页 / ZQ 现取一直失败时仍无限期沿用旧值
  （bars-6 只给 Kalshi 等标了时间）；心跳仍挂在 monitor_tick 上、一轮检测接近超时时心跳会过期一会儿（app 那半条，影响小）；同业篮子成分一分钟 0 价没过滤
  （rules-5 的残留，session_frame / close_before 早已过滤）；新主题的篮子夜间阈值按出方案那一刻的成分算、读者在方案里增删成分时不重算（scope-9 的残留）；
  欧洲后缀（.AS / .PA / .L……）不支持：提名时明确只给亚洲后缀（scope-10，没改 `FOREIGN_SUFFIXES`：改了会让这些代码变成海外股票，但没有交易日历和行情路由）；
  `link_refs` 不删不带协议、也不以 www. 开头的裸域名（正文里的 Amazon.com 会被误删）；ChatAgent 的“还没答完的问题”只在同一进程内（单独运行的 tsen web 和
  tsen run 不共享）；evco-6 多依赖了一处 yfinance 内部接口（`Ticker._quote._fetch`，取不到时退回 Ticker.calendar）；宏观页 JS 只做了 `node --check`
  和字符串级核对，没有浏览器测试。

### 审查修复（2026-11-27）后的残留

报告第四节（监控范围、网页、飞书）的 medium 条目、feishu-1～7，以及 low 的 scope-3、-4、-7，webcore-2（= frontother-4），frontother-3，webdata-1 都修了，细节和理由在 docs/decisions.md 决策 14、19、20 的“审查修复（2026-11-27）”。

- **监控范围**（决策 19）：`ScopeChat`（飞书 / 网页对话的 `/scope`）出方案时仍用内存里的 settings：别处刚改过配置时确认会被“改前”核对拒绝、要重新出方案
  （不会写错，但多一步）；也可以让它出方案前先 `ScopeEditor.reload()`。`commit` 跨进程靠 flock，手工编辑不拿锁（核对与写入之间极小的窗口）。
  没处理的 low：`parse_numbers` 的数字边界用 `\w`，紧贴中文的数字被静默丢掉（“全天5 8 12”解析成 [8, 12]，scope-2）；新主题文件里催化剂的 why、主题名
  原样拼进 YAML 注释，带换行能注入顶层键或让写入失败（scope-6）；新主题的夜间阈值按所有入选信号的平均 σ 换算、跨交易所混算（scope-9）；提名提示词以 .AS 为例，
  但欧洲后缀不在 `FOREIGN_SUFFIXES`，这类候选被当成美股、在海外候选里静默丢掉（scope-10）。
- **网页**（决策 20）：只有灵敏度页重读配置，单独运行的 `tsen web` 里其他页面的 universe 仍可能过期（只影响显示名等）；htmx 表单换 token 后要再点一次；
  网页对话的 /macro、/scope 回答也进了之后提问的大模型上下文，飞书里的 /scope、/macro 仍不入库；`jobs/collect.py` 仍在事件循环里直接调 BarStore 的
  `last_ts` / `upsert`；没有浏览器测试（JS 只核对关键写法）。没处理的 low：灵敏度页的日线缓存把没取到的代码记成 None 缓存半小时、并发请求各自联网（webcore-3）；
  `tsen web` 探测端口走环境代理，设了 http_proxy 时可能误判端口被占（webcore-4）；降采样把桶内最后一根画在桶的开头（webdata-2）；“谁动了”的 z 值分母漏掉休市跳空的方差，
  只在交易时段有数据的变量 z 偏大（webdata-3）；宏观页前端 frontmacro-1～5（双轴“清空”后刷新变多变量、双轴读数小数位、收益率曲线旧实例不释放、趋势小图十字线只有时分、
  趋势取不到时对比视图被永久改回“分开”）；总览时钟的时区缩写定死在加载那一刻（frontother-5）、几处小字对比度不到 WCAG AA（frontother-6）、网页服务停掉后顶栏一直显示“运行中”（frontother-7）。
- **飞书**（决策 14）：群聊当 `FEISHU_CHAT_ID`、又没填 `FEISHU_OWNER_OPEN_ID`、库里也没有 open_id 时，群里的提问全部被忽略（以前都回答；第一次回一句设置提示）；
  没开 `im:chat:readonly`、也没在单聊里给机器人发过消息时，`calendar-setup` / `bitable-setup` 不再自动找到 open_id（要 `--open-id` 或先发一句话）；多维表格里已经存在的
  重复行只记日志、不自动删。

## 发布前审计未改的项（2026-11-06）

这次审计按“维持功能、只改陈述”处理：文档、注释、帮助文字、元数据和死代码已经改了；下面这些会改变行为或需要另外决定，先记在这里。

- **Telegram 可以选，但选了推送时才报错**：`notify.provider: telegram` 且填了 `TELEGRAM_*` 时，`TelegramNotifier` 能构造出来，
  `start` / `send` 抛 `NotImplementedError`，每条推送都失败、进补发循环（没填密钥时才退回 console）。`pyproject.toml` 的 `telegram`
  extra 和 `.env.example` 的 `TELEGRAM_*` 都是占位。可以让 `__init__` 直接抛 `RuntimeError`（`build_notifier` 会警告并退回 console），
  等真正实现时再改回来；作者说飞书可用、另一个 IM 不是优先事项，先不动。
- **`detect/options.py` 是占位**：没有任何模块导入它（见上面第 3 条）；README 写了“还没做”。
- **网页图标只有 SVG**：`manifest.webmanifest` 和 `apple-touch-icon` 都指向 `icon.svg`。Safari 不认 SVG 的 apple-touch-icon，“添加到程序坞”
  可能显示一个字母方块；有的 Chrome 版本要 192 / 512 的 PNG 才弹完整的安装提示（“将页面作为应用安装”照样能用）。没在浏览器里核实过。
  可以从 icon.svg 生成 180 / 192 / 512 的 PNG。
- **总览宏观看板每个页面各自取 Yahoo**：`/partials/overview/macro` 每 60 秒刷新、调 `ctx.macro.snapshot()`（yfinance，60 秒缓存），
  和分钟线采集是分开的；开几个页面，再加一个单独运行的 `tsen web`（自己的缓存），请求就成倍增加。现在的规模无害，考虑过去遇到过的
  Yahoo 限流，记一笔（可以改成 `tsen run` 在采集时从分钟线库取）。
- **`--config` 和 `TICKERSENTINEL_SETTINGS` 的相对路径基准不同**：`--config` 按当前目录解析，环境变量按项目根目录解析（`config_paths`）。
  在别的目录下执行 `tsen --config config.local/settings.yaml` 会找不到文件。README 已经写明了；要统一的话可以让 `--config` 先按当前目录
  找、找不到再按项目根目录。
- **非 editable 安装**：`PROJECT_ROOT` 是包所在位置的上两级目录（或 `TICKERSENTINEL_HOME`），普通 `pip install .` 后会指进 Python 的库目录，
  报“找不到配置文件”，`data/` 也会建在那里。README 已写明“在克隆的目录里用 -e 安装”和 `TICKERSENTINEL_HOME`；可以在 PROJECT_ROOT 下面
  没有 `config/` 时给一句更明确的提示。
- **开发笔记全是中文**：CLAUDE.md（约 29 KB，写给 Claude Code 的项目说明）和 docs/decisions.md（约 100 KB 的决策细节与实测记录，
  2026-11-06 从 CLAUDE.md 拆出来）。对用 Claude Code 的贡献者有用，第一次来的访客可能把它们当主文档——README 里已注明是开发笔记。
  开发机配置（M5 Pro / 64 GB）写在 CLAUDE.md「项目目标」、docs/decisions.md 决策 12 的本机实测、README.md / README.en.md 的本地大模型一节
  和 `src/tickersentinel/llm/openai_compat.py` 的文件头注释，要不要留由作者决定。
- **pytest 一律忽略 DeprecationWarning**（`pyproject.toml` 的 `filterwarnings`）：依赖升级前的弃用提示看不到。可以只忽略已知的几条。
- **心跳里的 `next_jobs`**（`App.write_heartbeat`，`app.job_label`）原来只给总览的运行状态方块用；方块删掉后没人读它，
  为了不改心跳格式先留着，以后可以去掉。
- **网页里没有免责声明**：去掉页脚后，“不构成投资建议”只在 README 里。公开发布时可以在不显眼的地方（启动消息、宏观页的数据来源行）加一句。
