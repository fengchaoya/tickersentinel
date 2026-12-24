# 命令行版 / 从源码运行

[English](../en/command-line.md) | 中文 · [← README](../../README.md)

## 安装

需要 Python ≥ 3.11（推荐 3.12）。从源码运行（想改代码、要跑测试的用这种）：

```bash
git clone https://github.com/fengchaoya/tickersentinel.git && cd tickersentinel
uv venv --python 3.12 && uv pip install -e ".[dev,web]"   # web：本机网页；要飞书再加 feishu
cp .env.example .env               # 先不填也能跑；建议填 SEC_EDGAR_USER_AGENT 和 BLS_USER_AGENT（一个联系邮箱）
.venv/bin/tsen check               # 检查配置、密钥和各数据源
.venv/bin/tsen replay --days 5     # 用最近 5 个交易日的真实分钟数据回放，看看会推送什么
.venv/bin/tsen run                 # 常驻运行；网页在 http://127.0.0.1:8765
```

仓库里的示例配置持有一只光模块股（Lumentum，LITE），推送渠道是 `console`（只打印到终端，同时写进 `data/outbox.log`）。
换成自己的持仓、接上飞书和本地大模型：在网页的“持仓”“设置”页里改（`tsen run` 的网页；不想先跑起来就用 `tsen web --setup`，
它不盯盘，只开设置、持仓、首次向导几页），或者照[配置](configuration.md)手改文件。

只想用、不改代码，也可以装成命令行工具（数据放在平台默认的数据文件夹，macOS 上和 app 同一个，见下）：

```bash
uv tool install "tickersentinel[web,feishu] @ git+https://github.com/fengchaoya/tickersentinel"
tsen init                          # 建数据文件夹：config/（示例配置）、.env（空白模板）、data/、logs/；已有的文件从不覆盖
tsen check
```

- [uv](https://docs.astral.sh/uv/) 会自动下载合适的 Python（`brew install uv`，或 `curl -LsSf https://astral.sh/uv/install.sh | sh`）。
  不用 uv：`python3 -m venv .venv && .venv/bin/pip install -e ".[dev,web]"`。
- 一共四组可选依赖：`web`（本机网页）、`feishu`（飞书推送、对话、日历 / 表格同步）、`dev`（测试）、`telegram`（还没实现）。
  没装 `web` 时 `tsen run` 照常运行，只是没有网页；没装 `feishu` 时飞书推送退回终端打印。
- **数据文件夹**（`config/`、`.env`、`data/`、`logs/` 所在的目录，下文也叫“项目目录”）按这个顺序找：环境变量 `TICKERSENTINEL_HOME`（要在 shell 里设置，
  不能写进 `.env`：`.env` 本身就在这个目录里）> 用 `-e` 在克隆下来的目录里装时就是那个目录（所以在任何目录下运行 `tsen` 都可以）>
  平台默认（macOS `~/Library/Application Support/TickerSentinel`，Linux `~/.local/share/tickersentinel`）。`tsen check` 第一行会写明用的是哪个。
  几种装法可以指向同一个数据文件夹，但同一时刻只能有一个 `tsen run` 在跑。

## 先让终端找得到 `tsen`

`tsen` 装在项目的 `.venv` 里，新开的终端默认找不到它。任选一种（用 macOS app 的不要建下面这个软链接，用 app 菜单里的“安装命令行工具…”，见 [macOS app](macos-app.md#命令行工具)）：

```bash
# 一次设置，以后任何终端都能用（在项目目录里执行）
mkdir -p ~/.local/bin && ln -sf "$PWD/.venv/bin/tsen" ~/.local/bin/tsen
echo $PATH | tr ':' '\n' | grep -x "$HOME/.local/bin" || echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.zshrc

# 或者每次先激活虚拟环境
source .venv/bin/activate

# 或者写全路径
.venv/bin/tsen check
```

`tsen` = `tickersentinel` = `python -m tickersentinel`。所有命令的输出和推送文案都是中文。
