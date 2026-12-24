# Macro data, event calendar and storage

English | [中文](../zh/data.md) · [← README](../../README.en.md)

## Macro data

Every alert push ends with a macro snapshot, which the attribution model also sees. View it any time: send `/macro` in Feishu or the web UI,
or run `tsen macro` in a terminal. Add or remove variables in `macro.indicators`:

| Variable | Data | Change measured as |
|---|---|---|
| US 10-year / 30-year | Yield indices `^TNX` / `^TYX`, about 15 minutes delayed | vs. previous close, bp |
| US 2-year, 2s10s spread | US Treasury daily yield curve (official) | — |
| WTI crude, gold, silver | CME continuous contracts `CL=F` / `GC=F` / `SI=F`, about 10 minutes delayed | vs. 24 hours ago |
| S&P 500, Nasdaq | `^GSPC` / `^IXIC`; futures `ES=F` / `NQ=F` when US stocks are closed | vs. previous close; futures vs. the US close |
| VIX, dollar index, USD/JPY, bitcoin | `^VIX`, `DX-Y.NYB`, `JPY=X`, `BTC-USD` (bitcoin isn't attached to alert pushes) | VIX vs. previous close, the rest vs. 24 hours ago |

- Fields per item: `key`, `name`, `symbol`, `group`, `kind` (`yield` | `price` | `level`), `ref` (`close` vs. the previous session's close | `24h`),
  `off_hours_symbol` / `off_hours_name` (the future or ETF used when US stocks are closed, e.g. Philadelphia Semiconductor `^SOX` → `SOXX`),
  `in_alert` (whether it's attached to alert pushes), `night_proxy` (which Treasury future fills yields overnight, default `auto`),
  `exchange` (where a foreign index trades, e.g. `XKRX`: with `ref: close` the previous close follows that exchange's sessions;
  inferred automatically for suffixes such as `.KS` / `.SZ` and common indices such as `^KS11`, `^N225`, `^HSI`).
- Switches: `macro.attach_to_alerts`, `timeout_seconds` (waits at most 10 seconds when pushing; omitted if unavailable), `cache_seconds` (60), `treasury_curve`.
- Changes are computed from minute bars only, never daily bars: around futures rolls the daily and minute series are different contracts,
  and daily bars would show fake big moves. The snapshot is stored with the alert (`alerts.macro_json`).
- Indicators tied to a particular sector (e.g. USD/CNH and the ChiNext index for optical modules) go in the theme's `indicators`; they're
  attached only to that sector's alerts and listed separately as "板块指标" (sector indicators) in `/macro`.

**Rate-decision odds** (`macro.fed_odds`): what the market is pricing for the next FOMC decisions. CME FedWatch itself can't be scraped, so the
program computes the same thing from Yahoo's 30-day fed funds futures (ZQ, about 10 minutes delayed) using CME's method, takes the current
target range from the New York Fed, and shows Kalshi's FOMC markets as a cross-check — no keys needed. Alert pushes get one line at the end of
the macro section (next meeting); `/macro` and `tsen macro` show one line per meeting; the macro page has a table and a chart. Settings:
`enabled`, `meetings` (how many upcoming meetings, default 4), `in_alert` (attach to alert pushes), `kalshi` (fetch Kalshi).

## What the event calendar collects

Add or remove items under `events` in `settings.yaml`:

- **Companies**: holdings, their foreign primary listings, and the `peers` and `catalysts` of active themes (in the example: optical-module
  peers, NVIDIA, Arista, Broadcom, cloud providers…). Companies unrelated to any theme that you still want go in `events.related`. Sources:
  - Earnings dates: yfinance (all tickers, mostly estimates), Japan Exchange Group's "決算発表予定日" (earnings announcement schedule; Tokyo
    listings, official), SEC 6-K (results release / call times announced by foreign issuers), earnings-call times filed with Korea's DART
    (Seoul tickers, needs `OPENDART_API_KEY`), Finnhub (with a key);
  - Insider proposed sales (holdings only): SEC Form 144 (≥ $1 million, `insider_sale_min_usd`); for Seoul holdings, insider trading plans filed with Korea's DART (needs `OPENDART_API_KEY`);
  - IPO lock-up releases (`events.sources.sec_lockup`, holdings only): for recently listed stocks, the date and maximum share count of each tranche are
    read from the lock-up table in the SEC prospectus; tranches defined as "N days after earnings" are recomputed when the earnings date changes. If the
    prospectus has no such table, only a single expiry date is recorded, marked "estimated"; if it can't be parsed, nothing is guessed: you get one reminder with a link to the prospectus;
  - Index changes (`events.sources.index_changes`, holdings only): additions to / removals from the S&P 500 / 400 / 600 (official press releases, confirmed),
    and the Nasdaq-100 and Russell 1000 (headlines from at least two outlets, marked "estimated"). The date recorded is the day passive funds rebalance (the close of the trading day before the effective date);
  - Manual entries: `events.manual` (lock-up expiries from follow-on offerings, shareholder meetings, etc.).
- **Macro** (`events.macro`, all from official schedules, no keys needed):

  | Key | Contents | Source |
  |---|---|---|
  | `fed` | `fomc` rate decision + press conference (meetings with a dot plot are marked), `minutes`, `chair` speeches and congressional testimony; optionally `beige_book` | Federal Reserve |
  | `us_data` | `cpi` `ppi` `jobs` (payrolls) `jolts`: BLS, needs `BLS_USER_AGENT`; `pce` `gdp`: BEA; `retail_sales`: Census Bureau; optionally `eci`, `durable_goods` | Each agency's release schedule |
  | `treasury_auctions` | Long-end Treasury auctions, default `[10Y, 20Y, 30Y]` | US Treasury |
  | `boj` | Bank of Japan policy meetings | Bank of Japan |
  | `korea_exports` | Korea monthly exports and first-20-days exports | Derived from convention, marked "estimated" |
  | `opex` | US monthly options expiration | Derived from the exchange calendar |
  | `us_market` | US market holidays and early closes | Exchange calendar |
  | `index_rebalance` | S&P / Nasdaq-100 quarterly rebalances, Russell semi-annual reconstitution, MSCI quarterly reviews | Derived from rules; MSCI uses the dates published on its website |

- Nightly digest: tomorrow's events + what was added / rescheduled / confirmed since last time + the next 14 days (macro and company listed
  separately). For estimated dates only changes within 45 days are reported (far-out estimates change often and would be noise); macro events
  are scheduled far in advance, so "new" ones aren't announced individually, only reschedules.
- For attribution, the model sees events in the 24 hours before the move (e.g. CPI released pre-market, a peer reporting last night) and in the next 24 hours.
- It collects 100 days ahead (`events.lookahead_days`); quarterly earnings are about 91 days apart, so every company's next report is in the database.

## Data and storage

| Content | Source | Cost |
|---|---|---|
| Minute and daily bars (primary, foreign) | Yahoo Finance (yfinance) | Free, unofficial API; 1-minute bars kept for only about 30 days |
| Price fallback, official daily closes | Alpaca (real-time IEX / SIP older than 15 minutes) | Free account (optional) |
| US overnight session (20:00–04:00 ET) | trade.xyz stock perpetuals on Hyperliquid | Free public API, no key; read-only market data, this project doesn't trade |
| Seoul minute bars and quotes (optional, `sources.prices.korea: naver`) | Naver Securities | Free, **unofficial** endpoints that may break at any time |
| Rate-decision odds | Yahoo 30-day fed funds futures, New York Fed Markets API, Kalshi public market data | Free, no key |
| US Treasury yield curve | US Treasury | Free, official |
| Company news, earnings calendar | Finnhub | Free key (optional) |
| English / Korean / Chinese news | Google News RSS | Free |
| US filings, Form 144, 6-K, lock-up schedules in prospectuses | SEC EDGAR | Free, requires a contact email |
| Earnings dates | yfinance, Japan Exchange Group | Free |
| Index changes | S&P Dow Jones Indices press releases, Google News headlines (Nasdaq-100, Russell 1000), MSCI review dates | Free |
| Macro calendar | Federal Reserve, BLS, BEA, Census Bureau, US Treasury, Bank of Japan; options expiration and holidays derived from exchange calendars | Free |
| Briefs, attribution, event digest, chat | Local LM Studio (default) / Claude / OpenAI | Local is free; cloud is billed by usage |

**What's in `data/`** (the whole directory is excluded from git):

- `tickersentinel.sqlite3`: the main database. Alerts and attributions (`alerts`, also an event-study dataset, with `label` / `notes` columns
  for labelling afterwards), the event calendar, briefs, push records (`messages`), chats, Feishu sync mappings.
- `bars.sqlite3`: the minute-bar store (see below). The `-wal` / `-shm` files next to both databases are SQLite working files.
- `outbox.log`: push contents when the channel actually in use is the terminal.
- `scope_history/`: backups taken before `tsen scope` changes; `scope_candidates/`: linkage candidates prepared by Claude Code.

**Local minute-bar store** (`storage.bars_path`):

- What's stored: base macro variables and the sector indicators of active themes, plus holdings, benchmarks, peers and overnight signals.
  When the monitoring scope changes, new tickers start being stored automatically.
- How: `tsen run` collects incrementally every 120 seconds (`bars.collect_seconds`); new tickers are backfilled for the last 29 days in the
  background (`bars.backfill_days`). Yahoo during the day, Hyperliquid for the US overnight session; when US markets are closed (weekends, holidays) Hyperliquid contracts are collected as well (`bars.weekend`). The Treasury yield curve is fetched every
  12 hours and kept for 2 years (`bars.treasury_years`). 1-minute bars are kept indefinitely by default (free sources mostly serve only the last
  few weeks, so they can't be re-fetched later); if you set `bars.keep_minute_days`, older ones are compressed daily into 5-minute bars (about 3/4 smaller). Pure code, no LLM, and the web UI need not be open.
- Size: the author's store was about 41 MB after a 29-day backfill plus a week of running.
- `bars.enabled: false` turns collection off.

**When offline, rate-limited, or the computer sleeps**: a single data source failing never stops the whole thing; higher layers degrade
automatically (prices switch to the fallback, the macro snapshot is omitted if unavailable, the calendar keeps its last result). Tickers that
fail during minute-bar collection are re-fetched from where they broke off in the next round and catch up once the source recovers; the same
goes for a stopped `tsen run`, which fills the gap on its next run (up to 29 days). Moves during sleep can't be detected after the fact;
checks resume on wake, and the watchdog catches up on missed briefs and digests. Without `tsen run`, data isn't updated automatically —
use `tsen bars --backfill` or "fetch now" in the web UI.
