# Monitoring rules and sensitivity

English | [中文](../zh/monitoring.md) · [← README](../../README.en.md)

## Which assets to watch: `config/assets.yaml`

```yaml
defaults:                       # default thresholds per asset class; any asset can override them in its own alert
  us_equity: {hours: 24x5, rapid_pct: {5: 1.5, 15: 2.5, 30: 3, 60: 3}, z: 4.0, day_pct: [5, 8, 12]}
  future:    {rapid_pct: {5: 0.6, 15: 1.0, 30: 1.4, 60: 1.4}, z: 4.0, day_pct: [1.5, 2.5, 4]}   # ±2% in a day is already a big move for gold
assets:
  - {symbol: LITE, name: Lumentum, class: us_equity, theme: optics, queries: {en: ["Lumentum"], zh: ["Lumentum 光模块"]}}
  # - {symbol: "GC=F", name: 黄金, class: future}
```

- Asset class `class`: `us_equity` (US stocks / ADRs), `foreign_equity` (foreign stocks), `future` (CME futures), `crypto`.
  ADRs can set `underlying` (the primary listing), `adr_ratio`, `fx_symbol`. `holding: false` marks a watch-only asset that isn't a holding.
- US stock hours `hours`: `24x5` (the example's default: adds the 20:00–04:00 ET overnight session, Sunday night through Friday) | `extended`
  (04:00–20:00: pre-market + regular + after-hours; the default if you delete that line from defaults) | `regular` (regular hours only).
  With `sources.night.provider: none`, 24x5 behaves like extended. Foreign stocks: for Seoul (.KS / .KQ), `hours: extended` adds pre-market
  08:00–08:50 and after-hours 15:30–20:00 KST (NXT; needs `sources.prices.korea: naver`).
- If you hold the primary listing of a company that also has an ADR (e.g. the Seoul shares): list the primary ticker as the holding and the
  ADR with `holding: false`, `underlying: <primary ticker>` and `related_to`; the ADR's filings, events and news are filed under the holding.

| Asset | Sessions | Reference price |
|---|---|---|
| US stocks | Overnight 20:00–04:00 (Hyperliquid), pre-market 04:00–open, regular, after-hours close–20:00 (ET); not watched from Friday 20:00 to Sunday 20:00 | After-hours = today's close; overnight, pre-market, regular = previous trading day's close |
| Futures | CME: 18:00 ET the previous day to 17:00 that day | Price at 17:00 at the end of the previous session |
| Crypto | UTC calendar day | UTC midnight |
| Foreign stocks | The local exchange's regular hours (including lunch breaks); Seoul with `hours: extended` adds NXT pre-market 08:00–08:50 and after-hours close–20:00 (local) | Local previous close; Seoul after-hours = today's close |

## Two rules

All magnitudes are in percentage points of the reference price ("+2% falling to -1%" is 3 points):

- **Rapid move** `rapid_pct`: {window minutes: minimum %}. The drop from the **high** of the last that-many minutes to the current price
  (or the rise from the low) reaches this size, and the z-score ≥ `z` (unusual relative to the stock's own last-5-day volatility, so it
  tightens automatically on volatile days). Using the high/low rather than the window start catches "spike up, then fall back below
  water". Smaller numbers are more sensitive.
- **Day cumulative** `day_pct`: measured from the higher of the reference price and today's high (including earlier sessions that share the
  same reference price), a drop of this size (symmetric for rises) pushes once per level, and resets after a new high / low. This covers
  opening gaps and slow multi-hour slides.

There is also a "stock-specific" rule (abnormal return after removing the sector), off by default.

- No rapid-move checks in the first 10 minutes of each session (the opening auction is noisy; gaps are left to the day-cumulative rule);
  after-hours is the exception, since earnings often come out at 16:05 and those first minutes matter most. The session after a lunch break also warms up first.
- Pre-market, after-hours and overnight trading is thin with stray bad prints, so the median of the last 3 actual trades is used: a single bad
  print can't trigger (even when the next trade comes minutes later), and real moves are only 1–2 trades late.
- After a session ends, its last stretch is still checked: on delayed feeds (Tokyo, futures…) a sharp move in the final minutes is pushed once
  those bars arrive.
- No repeats for the same wave: one push per direction within 15 minutes (or the window length), with another "扩大" (widened) push only if
  the move doubles; a day-cumulative level isn't pushed separately if a rapid-move alert for the same wave went out and the price hasn't recovered half of it since. Sessions with the same
  reference price form one chain (Monday after-hours, Tuesday overnight, pre-market and regular all refer to Monday's close), so after a
  "down more than 5%" push after hours, it won't be pushed again overnight or the next morning.
- Several names in the same theme moving the same way: merged into one push with one attribution; names that follow within 10 minutes are
  threaded under the first as replies. Assets without a theme are not merged.
- Failed pushes are retried for 30 minutes (title marked "补发", resent), also after the session has changed. After a restart the cooldown state is restored from the database, so nothing is pushed twice.

## Sector linkage: `config/themes/`

"Adding a stock" is easy; the hard part is the circle of things that move with it. These are written per sector as "themes", one file each
(the file name is the theme name), and a holding points to one with `theme:`. **A theme no holding references is inactive** (no data
fetched, no events collected, no pushes), so you can keep spares around; sell the last holding and the whole circle stops automatically.

```yaml
# config/themes/optics.yaml (referenced by LITE in the example)
name: 光模块
focus: 数据中心光模块与光器件（800G / 1.6T、CPO、硅光）     # goes into prompts
benchmark: basket                 # sector benchmark: an ETF / index ticker, or basket (equal-weight basket of the US names in peers)
peers: {COHR: Coherent, AAOI: Applied Optoelectronics, CIEN: Ciena, FN: Fabrinet, GLW: 康宁, VIAV: Viavi}   # move together
overnight: {"300308.SZ": 中际旭创, "300502.SZ": 新易盛, "300394.SZ": 天孚通信}   # overnight signals: automatically become watch-only assets
overnight_alert: {rapid_pct: {5: 2.5, 15: 4, 30: 5, 60: 5}, day_pct: [5, 8, 12]}  # thresholds for the overnight basket
catalysts: {NVDA: 英伟达, ANET: Arista, AVGO: 博通, MSFT: 微软}  # big customers / suppliers: event calendar and attribution only
news: {en: ["optical transceiver"], zh: ["光模块"]}          # sector news queries
indicators:                       # sector indicators: attached only to this sector's alerts
  - {key: cnh, name: 美元/离岸人民币, symbol: "CNH=X", kind: level, ref: 24h}   # offshore yuan: Yahoo's onshore CNY=X minute bars contain bad prints
```

The four kinds of linkage are kept separate: names that move together go in `peers`, used for the sector / stock-specific split and the
co-movement list; big customers that move the sector but don't usually move with it go in `catalysts` (after removing the market, NVIDIA's
daily return correlation with LITE is only 0.29, and putting it in peers would skew the split). When an exchange has two or more overnight
signals, they are combined into an equal-weight basket that triggers once per wave; a single name is pushed on its own only if it moves
≥ 3% itself and deviates from the basket by as much (`overnight_single_pct`; `overnight_basket: false` pushes each separately).

**If you'd rather not write it by hand**: the web UI's Holdings page, `tsen scope add <ticker>` (Feishu `/scope add <ticker>`) find candidates for you (Yahoo similar
stocks and industry leaders, Finnhub, existing themes), scores each on daily data (peers and benchmark over the last 120 trading days,
overnight signals over the last 160; peers: residual correlation after removing SPY ≥ 0.5; benchmark: the higher R² of the industry ETF and
the peer basket; overnight signals: partial correlation of the foreign stock's same-day move with the holding's next-day opening gap ≥ 0.3),
scales alert thresholds to its daily volatility, and merges it into an existing theme if the linkage is strong enough. Before writing it
replays a few days with the suggested thresholds to tell you roughly how many pushes to expect; it backs up to `data/scope_history/` first,
and `tsen scope undo` reverts.

"Nominating" peers, foreign counterparts and big customers relies on the model's own knowledge, which the local model isn't up to, so by
default it's handed to **Claude Code** (using your subscription, no API calls): open Claude Code in this project and say "add a holding LITE";
the `add-holding` project skill (`.claude/skills/`) verifies tickers online, writes `data/scope_candidates/LITE.json`, then runs
`tsen scope add` to build a proposal, which is only written after you confirm. Without prepared candidates, only the other sources are used.
To let the program call Claude online itself, set `llm.tasks.scope` to `[claude_research]` and fill `ANTHROPIC_API_KEY`.

## Tuning sensitivity

1. `tsen assets`: each asset's thresholds expressed as "this many times its recent volatility (σ)". The same 1.5% in 5 minutes is a normal
   threshold for a single stock and practically never fires for gold.
2. `tsen replay --days 10`: replay the last 10 trading days (including pre-market, after-hours, overnight and foreign sessions) with the
   current thresholds to see how many pushes you'd get and when.
3. `tsen scope tune <ticker>`: suggests thresholds from the last 120 trading days of daily volatility (the defaults are set for a stock with
   5% daily volatility, futures for 2%), or give numbers directly (`--day 5,8,12 --rapid 60:3`; in Feishu, "全天 5 8 12 急涨 60:3"; only the
   windows you write are changed, `60:0` removes that window). It replays "before / after", and after confirmation writes to the right place
   (holdings into `assets.yaml`, overnight baskets into the theme's `overnight_alert`). Pure computation, no LLM.
   The web UI's sensitivity page (`/tune`) does the same, with all assets in one table.
4. Linkages shift with market regimes: the "linkage check-up" at the end of the weekly brief appears only when peers / overnight signals have
   clearly weakened or a strong new candidate shows up; `tsen scope check` any time. Suggestions only; nothing is changed automatically.

The full detection design (why it's computed this way, measured numbers) is under "关键设计决策" (key design decisions) in
[docs/decisions.md](../decisions.md): items 2–4 cover the detection rules, estimation windows and cooldown; item 16 covers session segmentation.
