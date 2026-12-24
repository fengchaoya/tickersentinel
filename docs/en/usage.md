# Daily use

English | [中文](../zh/usage.md) · [← README](../../README.en.md)

## Running continuously

```bash
caffeinate -is tsen run     # keeps the Mac from sleeping (-s only works on AC power; doesn't prevent lid-close sleep)
```

A single `tsen run` process includes: scheduled briefs, round-the-clock anomaly monitoring, the event calendar, minute-bar collection, the
Feishu long connection (chat) and the local web UI. At startup it pushes a "started" message listing today's schedule, push channel, price
source, the LLM used by each task, Feishu sync status and the web address. Ctrl+C exits (after waiting up to 30 seconds for any in-flight
Feishu sync to finish writing).

## What gets pushed, and when

All times are local, per `timezone`.

| Push | When |
|---|---|
| Alert | Any time (checked every 60 seconds by default); only on sharp moves |
| Attribution | After the alert, as a reply under it |
| Pre-market brief | 07:30, trading days only |
| Close brief | 15 minutes after the US close |
| Weekly | Saturday 09:00 |
| Weekend brief | When US stocks are closed for at least 2 days in a row (weekends, long weekends): 150 minutes before the overnight session reopens (17:30 ET on the last closed day) |
| Event digest | 20:00; only if "there are events tomorrow" or "something was added / rescheduled / confirmed"; the first run pushes the full calendar |
| Reminders | 5 consecutive failed checks, minute-bar collection failing for about 30 minutes, a brief / event calendar failing to generate, Feishu sync failures, monitoring scope changed |

A watchdog checks every 15 minutes: if the calendar hasn't been refreshed for 12 hours it refreshes it; after the computer wakes or the
program restarts it catches up on missed briefs (pre-market only until the open, close within 6 hours after the close, weekly within 12
hours of its scheduled time, weekend only until the overnight session reopens) and that evening's digest. At most one brief of each kind per day.

## Commands

```bash
tsen check                  # check config, keys, data sources, LLMs, push channel, and whether Feishu sync is on
tsen run                    # run continuously (see above)
tsen tick                   # run one check now (print only; --send pushes and stores)
tsen replay --days 5        # replay the last 5 trading days with current thresholds; --symbols LITE,night:optics:XSHG for just a few tickers
tsen brief premarket        # generate a brief: premarket / close / weekly / weekend (print only; --send to push)
tsen events                 # refresh the event calendar and generate the digest (print only; --send to push)
tsen macro                  # macro snapshot
tsen assets                 # watched assets and alert thresholds, expressed in multiples of σ
tsen scope                  # monitoring scope: holdings × themes (= tsen scope show)
tsen scope add LITE         # find linkages for a new holding, propose, replay-preview, write after confirmation (--theme picks the theme; --drop A,B / --keep C adjust candidates)
tsen scope suggest LITE     # propose only, don't write
tsen scope remove LITE      # remove a holding (the theme file is kept for later)
tsen scope undo             # undo the latest change (refuses if files were edited since; --force to override)
tsen scope check            # linkage check-up
tsen scope tune LITE        # tune alert thresholds: suggested from daily volatility, or --day 5,8,12 --rapid 60:3; replay before/after, write after confirmation
tsen scope prompt LITE      # print the context for Claude Code to prepare linkage candidates (used by the add-holding project skill)
tsen ask "LITE 今天为什么跌？"  # ask a question in the terminal (read-only preview, nothing saved); --keep uses the real database and remembers context (--keep /new clears it)
tsen web                    # open the local web UI (see below)
tsen web --setup            # settings mode: no monitoring, only settings, holdings, first-run wizard and config repair (opens even when the config is broken)
tsen bars                   # minute-bar store: how far each ticker is stored
tsen bars --backfill        # backfill the last 29 days without tsen run (--days N, --symbols A,B); --compact compresses old data now (needs keep_minute_days)
tsen bars --night           # fetch actual US overnight stock trades (Alpaca SIP + Blue Ocean; needs Alpaca keys), stored separately, only for tsen export night; --days N limits it to the last nights
tsen bars --weekend         # fetch the weekend contracts (Hyperliquid) for hours when US stocks are closed (weekends, holidays), plus their 1-hour bars; tsen run does this every round
tsen feishu setup           # Feishu: open the long connection, print the chat_id and your open_id
tsen feishu test            # Feishu: send a test message and reply
tsen feishu calendar-setup  # Feishu: create the event calendar and share it with you (in group chats add --open-id ou_xxx)
tsen feishu bitable-setup   # Feishu: create the alert Bitable and share it with you
tsen feishu sync            # Feishu: sync the calendar, fill in the Bitable, pull back labels now
```

Global options: `--config path` (which settings.yaml to use), `-v` (debug logging). See every option with `tsen <command> --help`.
`scope add / tune` only preview and don't write when not run in an interactive terminal; add `--yes` to write; `--replay-days N` changes
the replay length (0 = no replay).

**Manual events** (lock-up expiries, shareholder meetings, etc.): add them under `events.manual` in `settings.yaml`, for example
`- {symbol: LITE, day: 2027-01-05, kind: lockup_expiry, title: "某次增发的锁定期到期"}`.

## Local web UI

`tsen run` also starts a localhost-only web UI, by default at http://127.0.0.1:8765. It needs the `web` dependency group (see [Installation](command-line.md#installation); the macOS app includes it); if it isn't
installed, the port is taken, or `web.enabled: false`, the startup message says why and monitoring continues as usual.

The UI is available in English and Chinese: use the **中 / EN** button at the bottom of the left navigation bar (remembered in a cookie), or add `?lang=en` to any
URL; until you choose, it follows your browser's language. Labels, charts, trigger descriptions and event titles switch language; content generated in Chinese (push text, briefs, attributions,
chat answers) is shown as written.

| Page | What's there |
|---|---|
| Overview `/` | On the left: your holdings (price, change, pre-market / after-hours / overnight quote, 24-hour sparkline), other monitored assets that moved, and the week ahead. On the right: the last 24 hours of the selected holding (overnight, pre-market, regular and after-hours drawn as one line, closed hours squeezed out; assets without round-the-clock data show the last trading day), with alerts marked on the line; click one to see its cause. At the bottom: a macro strip and rate-decision odds. You can ask a question right in the title row; **Chat** (see [Chat](#chat)) and **Feed** live in a drawer on the right (every push appears live, with attributions under their alerts; while the drawer is closed its button shows an unread count; every push has an "ask about this" button that asks with that push's full text) |
| Alerts `/alerts` | Filter by time range, ticker, session, rule, labelled or not; export CSV (opens directly in Excel) |
| Alert detail `/alerts/<id>` | Minute chart (3 hours before to 90 minutes after, within the session; if the move started earlier, from 15 minutes before its start; the stock, its sector benchmark and a few peers all drawn as "% vs. reference price", trigger point marked), sector / stock-specific split, macro co-movement (from the start of this move to the alert, which variables moved most unusually), the macro snapshot at the time, attribution, nearby events, earlier/later alerts in the same wave; fill in the "true cause" and notes here |
| Calendar `/calendar` | Month view and list view (14 / 30 / 60 / 100 days); filter all / macro / company / holdings; macro and company in different colors, holdings in bold, "estimated" dates marked with a hollow dot; click for details |
| Briefs `/briefs` | Past pre-market / close briefs, weekly reports and weekend briefs, newest first; filter by kind, month, date range, keyword; open one for the full text with previous / next (← / →), copy, and "ask about this" (opens the overview chat with that brief as context). Undelivered ones are listed too and marked "未送达" (undelivered) |
| Macro `/macro` | Trend charts for every macro variable and holding, a "who moved" ranking, a comparison view, the yield curve, rate-decision odds (see below) |
| Holdings `/holdings` | Current holdings, watch-only assets and themes; type a ticker to look up its name and exchange → "Find linkages" (same as `tsen scope add`: peers, benchmark, overnight signals, with a replay preview) or "Add directly" → confirm to write; "Edit" changes each asset's name, search terms, note and trading hours, and its theme's benchmark, peers, overnight signals, related companies, sector news terms and sector indicators (you can also create a new theme), no YAML editing needed; remove, undo |
| Settings `/settings` | Seven groups: general, LLM, notifications, data sources, scheduled jobs, monitoring, advanced; before saving it lists before → after and which changes need a restart, with undo of the last save; keys only show whether they are set and their last 4 characters; every key and LLM profile has a "Test"; health checks (same as `tsen check`) run group by group |
| First-run wizard `/setup` | Basics → My stocks → LLM → Notifications → Data sources → Check and start; every step can be skipped and changed later in Settings (not in the nav bar; open it any time to go through it again) |
| Config repair `/setup/repair` | When the config can't be read: the full error and the broken file, undo of the last change, direct editing of the raw file (only written once the whole config validates) |
| Sensitivity `/tune` | Every asset's alert thresholds (and where each value comes from), as multiples of daily volatility, and how many alerts it pushed in the last 7 / 30 days; open a row for a suggestion based on daily volatility (or type your own, same syntax as `tsen scope tune`), a background replay comparing "before / after" (same wave, only the push time shifted, listed separately), then confirm to write the config, with undo. Read-only under `tsen web --preview` |

**Macro page** (all data comes from the local minute-bar store, nothing is fetched live):

- **Window**: today / 24 hours / 5 days / 1 month / weekend / custom; "在宏观页查看" (view on macro page) on an alert detail opens the window around that alert.
  "24 hours" and "5 days" count back in trading time, skipping closed periods. "Weekend" is the latest US market closure: variables with a Hyperliquid weekend contract continue as contract-implied values (dotted, indicative only); it opens by default while the market is closed and that data exists.
  When markets are closed (weekends, holidays) the other preset windows end at the latest close; the page lets you switch to "up to now".
- **Trend charts**: the y-axis shows actual values (crude 104, VIX 19.4, yield 4.93%), a dashed line marks the window start, and the title
  shows the latest value and the change since the start (bp for rates, % for everything else). The crosshair is linked
  by time across charts. Periods without trading (nights, weekends, lunch breaks) are squeezed into a narrow gap, separately for each chart, so variables that only
  trade in sessions, like VIX and KOSPI, don't line up exactly with the others. Alerts aren't drawn on the charts — see the list of alerts in the window below the trend charts. Equity indices switch to futures or an
  ETF when US stocks are closed (`off_hours_symbol`). The 10- and 30-year Treasury yields only have US daytime data on Yahoo; overnight they
  are filled in from Treasury-futures moves, drawn dashed (`night_proxy: null` turns this off).
- **Who moved**: each variable's change divided by its usual volatility (a z-score), ranked, so rates, crude and VIX are comparable;
  drag-select a stretch of a chart to score just that stretch.
- **Compare**: by default "dual axis" ("双轴 · 实际值"): one variable on the left axis and one on the right, each plotted as its actual
  value in its own units (VIX in points, yields in %); either axis can be inverted (so inverse pairs like VIX vs the S&P move together).
  Below the chart: the correlation of their 5-minute changes and the lead/lag (±60 minutes; drag-select a stretch to score just that).
  The second mode ("多变量 · 较起点") puts up to 8 variables in one chart, plotted as change since the start. Its y-axis can be "% / bp" (prices on the right axis,
  yields on the left, zeros aligned) or "multiples of daily volatility". Your selection is remembered and also written to the URL
  (dual axis `?dual=vix,hold.LITE&inv=l`, multi `?cmode=multi&cmp=wti,gold,hold.LITE`), so you can bookmark it.
- **Holdings**: holdings from `assets.yaml` form the first group (commodities come second) and are ranked together in "who moved".
- **Rate-decision odds** ("议息预期"): a table of odds for the next few FOMC meetings (futures and Kalshi side by side) and a small chart of
  how the odds for the next meeting have moved (futures solid, Kalshi dashed).
- **Fetch now** ("现在补抓"): run one round of minute-bar collection immediately.

**Other**:

- **Localhost only**: listens only on the loopback address, no login. Requests are accepted only when the Host is a local address; write
  operations must carry a random token from the page, so other websites can't call it through your browser. Setting `web.host` to any other
  address is an error. If it runs on another machine, use `ssh -L 8765:127.0.0.1:8765 that-machine` and open it locally.
- **Open on its own**: `tsen web [--port N] [--no-open]`. If `tsen run` is already running it just opens the browser; otherwise it starts a
  web-only instance: no checks, no scheduled jobs and no scheduled pushes, but questions, labels and "fetch now" from the web UI are still
  written to the real database (and `/scope` changes confirmed in the web chat are still written to the config). If another program holds the port, it tells you to pick another one.
  `tsen web --preview` uses an in-memory copy of the real database and saves nothing (questions still get answers; "fetch now" is unavailable) — click around freely.
  `tsen web --setup` is settings mode: no monitoring and no writes to the real database, only the settings, holdings, first-run wizard and
  config repair pages; it opens even when the config is broken (random port). The macOS app uses it whenever monitoring isn't running.
- **Status badge** at the bottom of the navigation bar: running · last check time / check errors / collection errors / tsen run not running (no check for over
  3 minutes); hover to see the start time, last check and minute-bar collection.
- **Install as an app**: Chrome menu "Cast, save, and share → Install page as app" (or the install icon at the right of the address bar);
  Safari menu "File → Add to Dock".
- Up/down colors default to red = up, green = down (`web.up_color: green` reverses it, also under General in the settings page), and can be toggled temporarily in the navigation bar;
  light / dark follows the system and can also be toggled manually.
- Alert charts read the local minute-bar store first and only fetch from Yahoo what isn't there; Yahoo keeps 1-minute bars for only about
  30 days, so older alerts not in the store show numbers only, without a chart.
- The feed records every push (including undelivered ones); pushes from before this table existed are filled in from the alert and brief
  records and marked "历史记录" (history).

## Chat

Two entry points, same bot and same tools behind them:

- **Feishu**: with `tsen run` running and Feishu as the push channel, message the bot in the `FEISHU_CHAT_ID` chat (@ it in a group).
  It first replies "收到，思考中…" (got it, thinking…) and then answers.
- **Local web UI**: the ask box at the top of the overview page (answers open in the "Chat" side drawer); works whenever `tsen run` or `tsen web` is running, no Feishu needed. When pushing
  via Feishu, the web UI and Feishu share **the same conversation** (shared context; Feishu Q&A also appears in the web UI), but Q&A in the
  web UI is not sent to Feishu. Without Feishu, the web UI has its own conversation.

For anything about the current state of things, the model first calls the 5 read-only tools below, uses only the numbers and dates they
return, and says so when it can't find something:

| Tool | Looks up | Example questions |
|---|---|---|
| `get_macro` | Macro snapshot (rates, crude, gold/silver, indices, VIX, dollar, bitcoin…) | "How are long-end yields and oil right now?" |
| `get_intraday` | Today's move (the latest trading day when closed) vs. the previous close and over the last N minutes, split into a sector part (β × benchmark) and a stock-specific part, with peers | "Why is LITE down?" "Is it the sector?" |
| `search_news` | Recent news and SEC filings (up to 10 items, 4 slots reserved for filings); holdings use preset search terms, other keywords query Google News in the language of the question | "Any recent news?" "Any new Form 4 this week?" |
| `recent_alerts` | Recently pushed alerts, their splits and the attributions at the time | "What caused that last sharp drop?" |
| `upcoming_events` | Event calendar: earnings dates (estimated / confirmed), proposed insider sales, lock-up expiries (all tranches when you ask about a single stock), index changes and the macro calendar | "When is the next earnings?" "What's on in the next two weeks?" |

- It knows your holdings (including each one's `note` in `assets.yaml`, where you can add recent context the model doesn't know), the push
  you "replied" to, and the last 5 turns of conversation (`chat.history_turns`).
- It understands both tickers and names: Chinese / Korean names can be partial, English names match whole words, so short tickers like ON
  or AD are looked up as tickers.
- News citations are replaced with real links by the program, and URLs the model writes itself are stripped, so no fabricated links. Chat does not search the web.
- It only answers questions: it can't set reminders or place orders; on buy/sell questions it gives an analytical framework, not instructions.

**Commands that skip the LLM** (answered in seconds):

- `/new` (or `/reset`, "新对话"): start a new conversation.
- `/macro` (or `/m`, "宏观", "宏观数据"): a macro snapshot.
- `/scope` (or "监控范围"): show the current monitoring scope.
- `/scope add <ticker> [theme]`, `/scope suggest <ticker>` (propose only), `/scope remove <ticker>`, `/scope undo`, `/scope check`,
  `/scope tune <ticker> [全天 5 8 12] [急涨 60:3]`: the same as `tsen scope` on the command line. For anything that changes config it first
  replies with a proposal; answer "确认" (or 确定 / 是 / 好 / yes) to write it, "取消" (or 算了 / 不 / no) to drop it, or "去掉 X" / "加上 X"
  (remove / add X) to adjust candidates first; valid for 30 minutes. Takes effect immediately after confirmation, no restart.

To test the same logic in a terminal: `tsen ask "question"` copies the real database into memory, refreshes the event calendar once and
answers, saving nothing; `tsen ask --keep "question"` uses the real database and records into a "terminal" conversation, so you can keep
asking follow-ups.
