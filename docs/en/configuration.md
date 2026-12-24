# Configuration

English | [中文](../zh/configuration.md) · [← README](../../README.en.md)

With the macOS app, everyday configuration happens in the UI: LLMs, push (including Feishu binding), data-source keys, schedules and
advanced options under **Monitor Settings…** (the web UI's `/settings`), holdings and sector linkage on the Holdings page, alert thresholds on
the Sensitivity page, plus a first-run wizard. Running from source, the same pages are there (the web UI of `tsen run`, or `tsen web --setup`).
This page documents the config files themselves, for people who prefer to edit them or want to know where each setting lives.

## Three config locations

| File | What goes in it |
|---|---|
| `config/assets.yaml` | Holdings (plus watch-only assets that are not holdings), each one's news search terms and notes, alert sensitivity (defaults per asset class, overridable per asset) |
| `config/themes/<theme>.yaml` | Sector linkage, one file per sector: sector benchmark, peers, overnight signals, related companies, sector news queries, sector indicators. Shared by all holdings in that sector |
| `config/settings.yaml` | Settings not tied to any particular stock: time zone, brief times, detection frequency and cooldown, event calendar, base macro variables, data sources, LLMs, push channel, web UI, minute-bar store |

In the example, the active theme is "optical modules" (`optics.yaml`, referenced by LITE); "memory chips" (`memory.yaml`, with Seoul /
Tokyo overnight signals already set up) is a spare module that no holding references, so it is inactive. To try it, uncomment the MU
lines in `assets.yaml`. `tsen scope` shows the current monitoring scope on one screen.

Any misspelled field name is an immediate error (never silently ignored). Changes to `assets.yaml` and `themes/` are picked up by a
running `tsen run` within a minute, with a "监控范围已更新" (scope updated) push. `settings.yaml` and `.env` are also picked up within a
minute: LLMs, brief / digest times and the attribution and chat switches take effect immediately; the rest (time zone, push channel, data
sources, detection parameters, web port…) need a restart of `tsen run`, and the web UI shows a banner listing them. If an edit can't be
parsed, `tsen run` keeps running on the previous config and reminds you once; with monitoring stopped, the web UI's config repair page
(`/setup/repair`) can undo the last change or edit the raw file.

**Using your own holdings**: copy the whole `config/` to `config.local/` (already in `.gitignore`) and point the program at it. Your
holdings then never go public with git, pulls won't conflict with the example config, and `tsen scope add / tune` write there too.

```bash
cp .env.example .env                      # if you don't have a .env yet
cp -R config config.local
# then uncomment the TICKERSENTINEL_SETTINGS=config.local/settings.yaml line in .env
```

Which config is read: CLI `tsen --config path` > environment variable `TICKERSENTINEL_SETTINGS` (can be set in `.env`) > `config/settings.yaml`.
`assets.yaml` and `themes/` default to the same directory as settings.yaml; they can also be set separately with `TICKERSENTINEL_ASSETS` /
`TICKERSENTINEL_THEMES`. Relative paths in environment variables resolve against the data folder (where `.env` lives; see
[Command line / from source](command-line.md#installation) for how it is chosen); relative paths given to
`--config` resolve against the current directory.

## Secrets: `.env`

Secrets and personal information go only in `.env` at the project root (the data folder; not in git; `.env.example` is a blank template).
Put the value right after the equals sign, or fill them in on the web UI's settings page under "LLM", "Notifications" and "Data sources" (written back to
`.env` with permissions 600 and no backups; the page only shows whether a key is set and its last 4 characters, and each key has a "Test"
button). **Everything runs with none of them filled in**; the corresponding features are skipped or degraded:

| Variable | Purpose | If left empty |
|---|---|---|
| `SEC_EDGAR_USER_AGENT` | SEC requires contact info in the request header: "project name + your email" | A placeholder email is used; SEC may throttle or refuse |
| `BLS_USER_AGENT` | Request header for the US Bureau of Labor Statistics (BLS) release schedule, same format (can be identical to the SEC one) | No CPI, PPI, payrolls or JOLTS release times in the calendar; asked "is there a CPI next week?" the bot will say no. `tsen check` warns about this |
| `FEISHU_APP_ID` / `FEISHU_APP_SECRET` / `FEISHU_CHAT_ID` | Feishu push and chat (all three needed); calendar / Bitable sync needs only the first two | Pushes fall back to terminal printing; no asking from your phone |
| `FEISHU_OWNER_OPEN_ID` | Optional: when `FEISHU_CHAT_ID` is a group, the bot only answers this person (your open_id, starting with `ou_`, printed by `tsen feishu setup`; a value not starting with `ou_` is ignored with a warning); also who the calendar / Bitable is shared with | Not needed for a one-on-one chat; in a group the saved open_id is used (one given with `--open-id`, or recorded when `tsen feishu setup` / `tsen run` receives your message in a one-on-one chat), and with neither, group messages are ignored |
| `FINNHUB_API_KEY` | Company news, earnings calendar (finnhub.io, free sign-up; the free tier does not cover Seoul tickers, so those with a US ADR are queried through the ADR) | One fewer news source; earnings dates still come from yfinance |
| `ALPACA_API_KEY_ID` / `ALPACA_API_SECRET_KEY` | Price fallback (fills in when Yahoo fails or lacks a ticker) and official daily closes (alpaca.markets, free account) | Yahoo only, no fallback |
| `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` | Cloud LLMs; only called if selected in `llm.tasks` | Local model only |
| `OPENDART_API_KEY` | Korean DART filings (opendart.fss.or.kr, free): filings, earnings-call times and insider trading plans for Seoul tickers (.KS / .KQ) | No filings for Seoul stocks; their earnings dates are yfinance estimates only (those with a US ADR also get confirmed times from SEC 6-K filings). `tsen check` warns |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` | Not implemented yet; leave empty | — |
| `TICKERSENTINEL_SETTINGS` | Optional, points to your own config (see above) | Reads `config/settings.yaml` |

## Commonly changed in `settings.yaml`

| Section | Default |
|---|---|
| `timezone` | Your local time zone (IANA name). The example says `America/New_York`; change it to yours first (the first-run wizard pre-fills your computer's time zone). It affects when briefs, event refreshes and the nightly digest run, what "tomorrow" means, times shown in pushes and the web UI, and the Feishu Bitable time zone. Anomaly detection follows each exchange's own calendar and is unaffected |
| `briefs` | Pre-market 07:30 (trading days only), 15 minutes after the close (moves earlier on early-close days), weekly on Saturday 09:00 (with a "linkage check-up" appended when there are suggestions); weekend brief `weekend`: when US markets are closed for at least 2 days in a row (weekends, long holiday weekends), sent 150 minutes before the US overnight session reopens (17:30 ET on the last closed day) |
| `monitor` | Check every 60 seconds (`interval_seconds`); merge same-theme pushes for 10 minutes (`merge_minutes`, 0 = push each separately); 15-minute cooldown and other detection parameters under `monitor.price` |
| `events` | Refresh daily at 06:40 and 18:30, digest at 20:00; collect 100 days ahead (`lookahead_days`); macro calendar `events.macro`; manual entries `events.manual` |
| `macro` | Base macro variables `indicators`; rate-decision odds `fed_odds` (on by default; see [Macro data](data.md#macro-data)) |
| `sources` | Primary price source yfinance, fallback Alpaca (`sources.prices`); Seoul stocks `sources.prices.korea: yfinance \| naver` (see below); overnight `sources.night.provider: hyperliquid` (`none` to disable); news sources |
| `llm` | LLM providers `providers` and which one each task uses, `tasks` (see below) |
| `notify` | Push channel `provider: console \| feishu`; `feishu_domain: feishu \| lark`; Feishu sync `feishu_sync` |
| `web` | `enabled`, `port: 8765`, `up_color: red` (red = up, green = down; `green` reverses it); `host` must be a loopback address |
| `bars` | Minute-bar store: collect every 120 seconds, backfill 29 days for new tickers, keep 1-minute bars indefinitely by default (they are compressed into 5-minute bars only if `keep_minute_days` is set) |
| `storage` | Database paths (all under `data/` by default) |

`sources.prices.korea`: minute bars and quotes for Seoul stocks (.KS / .KQ). `yfinance` (default) is about 20 minutes delayed, has no bars
after 14:59 KST and no NXT pre-/after-market; `naver` uses **unofficial** Naver Securities endpoints: real-time, the full regular session
including the closing auction, NXT 08:00–20:00 KST. robots.txt disallows crawling and it may break at any time — it falls back to yfinance
when unavailable. Daily bars and official closes always come from yfinance. Restart `tsen run` after changing it.

Scheduled briefs are planned by local date and are currently designed for American time zones; in Asian / European time zones the
trading day a pre-market or close brief refers to may be shifted, so adjust the times yourself.

## Local LLM (LM Studio)

By default every LLM task (briefs, attribution, event digest, chat) uses `qwen/qwen3.8-27b` in LM Studio on your machine (4-bit, about 16 GB of memory).

1. Install [LM Studio](https://lmstudio.ai) and download this model from Discover (or `~/.lmstudio/bin/lms get qwen/qwen3.8-27b`).
2. **No need to start the server yourself**: before each call the program checks and, if needed, runs `lms server start` and `lms load`
   itself (context 32768, unloaded after 60 idle minutes). `lms` defaults to `~/.lmstudio/bin/lms` and need not be on PATH; if it lives
   elsewhere set `llm.providers.local.lmstudio.lms_path`, and if you don't want the program to manage LM Studio set `auto_start: false`.
3. "Thinking" mode is off (`reasoning_effort: none`): summarizing news needs no long reasoning, and this is several times faster.
   Measured on the author's machine (M5 Pro / 64 GB): about 15 seconds per attribution, about 40 seconds per brief, ten-odd to fifty
   seconds per chat answer.

- To change the model: the "LLM" group of the settings page lists the models downloaded in LM Studio (installed or not, running or not,
  which one is loaded); pick one and click "Test". By hand, edit `llm.providers.local.model`. For Ollama or another OpenAI-compatible
  service: change `base_url` and `model` and delete the `lmstudio` block (or add an "OpenAI-compatible" profile on the settings page).
- The local model cannot search the web; attribution relies only on the news and filings the program collects. To let Claude add web
  search: set `llm.tasks.attribution` to `[anthropic]` (Claude only) or `[local, anthropic]` (Claude only when local fails), and fill
  `ANTHROPIC_API_KEY` in `.env`.
- Each task can list several providers, tried in order; it degrades only when all fail.
