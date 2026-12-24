# Command line / from source

English | [中文](../zh/command-line.md) · [← README](../../README.en.md)

## Installation

Requires Python ≥ 3.11 (3.12 recommended). To run from source (the way to go if you want to change the code or run the tests):

```bash
git clone https://github.com/fengchaoya/tickersentinel.git && cd tickersentinel
uv venv --python 3.12 && uv pip install -e ".[dev,web]"   # web: local web UI; add feishu if you want Feishu
cp .env.example .env               # runs fine empty; filling SEC_EDGAR_USER_AGENT and BLS_USER_AGENT (a contact email) is recommended
.venv/bin/tsen check               # check config, keys and every data source
.venv/bin/tsen replay --days 5     # replay the last 5 trading days of real minute data to see what would be pushed
.venv/bin/tsen run                 # run continuously; the web UI is at http://127.0.0.1:8765
```

The example config in the repo holds one optical-module stock (Lumentum, LITE) and uses the `console` push channel (prints to the
terminal and also writes to `data/outbox.log`). To use your own holdings and connect Feishu and a local LLM, use the Holdings and Settings
pages of the web UI (the one `tsen run` serves; to do it before running anything, `tsen web --setup` opens only the settings, holdings and
first-run wizard pages without monitoring), or edit the files as described in [Configuration](configuration.md).

If you just want to use it without touching the code, you can also install it as a command-line tool (data goes in the platform's default
data folder, which on macOS is the same one the app uses; see below):

```bash
uv tool install "tickersentinel[web,feishu] @ git+https://github.com/fengchaoya/tickersentinel"
tsen init                          # create the data folder: config/ (example config), .env (blank template), data/, logs/; never overwrites existing files
tsen check
```

- [uv](https://docs.astral.sh/uv/) downloads a suitable Python automatically (`brew install uv`, or `curl -LsSf https://astral.sh/uv/install.sh | sh`).
  Without uv: `python3 -m venv .venv && .venv/bin/pip install -e ".[dev,web]"`.
- There are four optional dependency groups: `web` (local web UI), `feishu` (Feishu push, chat, calendar / Bitable sync), `dev` (tests),
  `telegram` (not implemented yet). Without `web`, `tsen run` works normally, just without the web UI; without `feishu`, Feishu push
  falls back to printing in the terminal.
- **The data folder** (where `config/`, `.env`, `data/` and `logs/` live; also called "the project directory" below) is resolved in this order:
  the environment variable `TICKERSENTINEL_HOME` (set it in the shell, not in `.env`, since `.env` itself lives in that folder) > the cloned
  directory when installed with `-e` from it (so you can run `tsen` from anywhere) > the platform default (`~/Library/Application Support/TickerSentinel`
  on macOS, `~/.local/share/tickersentinel` on Linux). The first line of `tsen check` shows which one is in use. Several installs can share one
  data folder, but only one `tsen run` can run on it at a time.

## Make `tsen` findable in your terminal

`tsen` is installed in the project's `.venv`, which a new terminal doesn't see by default. Pick one (if you use the macOS app, skip the
symlink below and use the app's **Install Command-Line Tool…** instead; see [macOS app](macos-app.md#command-line-tool)):

```bash
# one-time setup, works from any terminal afterwards (run inside the project directory)
mkdir -p ~/.local/bin && ln -sf "$PWD/.venv/bin/tsen" ~/.local/bin/tsen
echo $PATH | tr ':' '\n' | grep -x "$HOME/.local/bin" || echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.zshrc

# or activate the virtual environment each time
source .venv/bin/activate

# or use the full path
.venv/bin/tsen check
```

`tsen` = `tickersentinel` = `python -m tickersentinel`. All command output and push messages are in Chinese.
