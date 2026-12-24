# Contributing

English | [中文](CONTRIBUTING.md) · [← README](README.en.md)

```bash
uv pip install -e ".[dev,feishu,web]"   # without feishu / web installed, the related test files are skipped entirely
.venv/bin/pytest -q                     # runs fully offline, no network or keys needed
.venv/bin/ruff check src tests          # static checks (CI runs both steps on every push, Python 3.11 / 3.12)
```

Tests use synthetic market data and fake data sources and read `tests/fixtures/config/` (a frozen config, independent of the example config).

## Developing in a git worktree

In a git worktree, tsen never reads or writes the data or config of the main checkout, of other worktrees,
or of the live data folder (the macOS app's), and it does not connect to Feishu by default (`worktree.py`). To work with real data, first run
`tsen sandbox` in the worktree to copy a snapshot of `.env`, the config and `data/` (databases are copied as consistent snapshots even while
monitoring is running). By default it copies from the live data folder: the one the app's monitoring service uses, or the app's default
location if no service is installed; if that folder has no main database, it falls back to the main checkout. `--from DIR` picks another
source, `--refresh` re-copies the latest data, and the first lines of the output say where the copy came from. `data/scope_history/` is
skipped: its records point at the source folder's config, and undoing them in the worktree would change the live config. If you borrow the
main checkout's `.venv`, prefix tsen commands with `PYTHONPATH=src` (pytest is already configured in pyproject).

## macOS app: developing, packaging, deploying

When the macOS app does the live monitoring, the main checkout only holds code: check on the live run by reading (only reading) the app data
folder's `logs/` and databases, run `tsen export` against the app's data folder, and ship a change by merging it into `dev` and running
`python3 packaging/macos/build.py --install` in the main checkout (it builds and smoke-tests the app, then stops monitoring, swaps in the new
app in Applications and starts monitoring again, rolling back to the old app if the new one fails to start). Details are in
"正式运行在 app 时：开发与上线" in [packaging/README.md](packaging/README.md) (in Chinese).

The macOS app's shell lives in `packaging/macos/` (Swift; the Xcode Command Line Tools are enough): run `swift build` and `swift test` in that
directory, and `python3 packaging/macos/build.py --smoke` to build `dist/app.noindex/TickerSentinel.app` and smoke-test it (`--dmg` also produces the DMG).
See [packaging/README.md](packaging/README.md) for building and releasing, and [docs/macos-app.md](docs/macos-app.md) for the design (both in Chinese).
The version number lives only in `src/tickersentinel/__init__.py`.

## Dependency versions

The combination the author runs daily and tests with: Python 3.12, yfinance 1.7.0, pandas 3.0, numpy 2.5, FastAPI 0.162, lark-oapi 1.7.5
(macOS). yfinance is pinned to 1.x (`>=1.7,<2`) because the program uses a few of its internal APIs to tell "fetch failed" apart from
"market closed".

## Code layout

```
config/                 example config: settings.yaml, assets.yaml, themes/*.yaml
src/tickersentinel/
  cli.py                tsen command line
  app.py                wires all modules together; the long-running entry point of tsen run (scheduling, monitoring, collection, web, Feishu)
  config.py             config models (settings / assets / themes / .env); monitoring scope = holdings × themes
  storage.py, barstore.py   main database, minute-bar store
  sources/              all network calls: prices, overnight, news, filings, earnings dates, macro calendar, yield curve, rate-decision odds
  detect/               session segmentation, baselines (β, σ), detection rules, peer baskets, cooldown
  jobs/                 round-the-clock checks, schedule planning, minute-bar collection, replay, merged pushes
  events/, news/        event calendar collection and nightly digest; news aggregation and de-duplication
  agents/               briefs, attribution, chat (with read-only lookup tools), formatting
  llm/                  LLM routing: LM Studio / OpenAI-compatible / Claude, tool loop
  notify/               push channels: console, feishu, telegram (placeholder); push records
  feishu/               Feishu calendar and Bitable sync
  scope/                tsen scope: view, find candidates, write / undo, tune thresholds, linkage check-up, Feishu /scope
  web/                  local web UI: FastAPI + Jinja2 + htmx + Lightweight Charts / ECharts (bundled, no Node build needed)
  paths.py, home.py, appinfo.py   data folder location, tsen init / migrate, status for the macOS app to read
packaging/macos/        macOS app: Swift shell (SwiftUI + WKWebView + menu bar), build.py (builds the .app / DMG), dependency lock
tests/                  offline tests
docs/decisions.md       design decision notes and measurement records (in Chinese)
.claude/skills/add-holding/   Claude Code project skill: prepares linkage candidates for a new holding
```

## Conventions and design notes

Development conventions and a short summary of each design decision are in [CLAUDE.md](CLAUDE.md) (the project brief for
Claude Code); the full decision notes and measurement records are in [docs/decisions.md](docs/decisions.md). Both are in Chinese.
Features not built yet, things still to verify and known issues are collected in [TODO.md](TODO.md) (in Chinese): Telegram push, options anomaly monitoring, and more.
