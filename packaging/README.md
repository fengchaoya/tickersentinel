# 打包与发布

一个内核（`src/tickersentinel/`，所有功能只写一次）、几个发布目标。设计见 [docs/macos-app.md](../docs/macos-app.md)。

| 发布目标 | 给谁 | 怎么得到 | 数据目录（HOME） |
|---|---|---|---|
| 源码检出 | 开发、想改代码的人 | 克隆 + `uv venv` + editable 安装 | 检出本身（`config/`、`.env`、`data/` 都在仓库根目录） |
| 命令行版 | 只用命令行的人 | `uv tool install git+https://github.com/fengchaoya/tickersentinel` | 平台默认（macOS `~/Library/Application Support/TickerSentinel`） |
| macOS app | 朋友、不想碰命令行的人 | GitHub Releases 下载 `TickerSentinel-<版本>-arm64.dmg`（`packaging/macos/build.py` 打出来） | 同上（app 的设置里可以换） |

数据目录的规则（`paths.py`）：环境变量 `TICKERSENTINEL_HOME` > 代码在源码检出里时用检出 > 平台默认。
三种装法可以指向同一个数据目录，但同一时刻只能有一个 `tsen run`（run.lock 会让第二个退出）。

## 版本号

只有一个来源：`src/tickersentinel/__init__.py` 的 `__version__`。`pyproject.toml` 是 `dynamic = ["version"]`
（`[tool.setuptools.dynamic]` 取那一行）；build.py 读同一行写进 Info.plist（`CFBundleShortVersionString` / `CFBundleVersion`
只能是点分数字，`0.3.0rc1` 会写成 `0.3.0`，完整版本另存 `TSKernelVersion`）和 DMG 的文件名。`tests/test_version.py` 守着。

## 源码检出（开发）

```bash
git clone https://github.com/fengchaoya/tickersentinel && cd tickersentinel
uv venv --python 3.12 && uv pip install -e ".[dev,web,feishu]"
.venv/bin/tsen check
```

更新：`git pull`，依赖变了再跑一遍 `uv pip install -e ...`。editable 安装的包元数据（`importlib.metadata.version`）只在安装时写一次，
改了 `__version__` 之后重装一次才会跟上（代码里一律用 `tickersentinel.__version__`，不读元数据）。

## 命令行版（uv tool）

```bash
uv tool install "tickersentinel[web,feishu] @ git+https://github.com/fengchaoya/tickersentinel"   # 指定版本：...tickersentinel@v0.3.0
tsen init                      # 在平台默认的数据目录建 config/、.env、data/、logs/（已有的文件从不覆盖）
tsen migrate --from ~/old/tickersentinel   # 可选：把旧的源码目录里的 .env、config.local/、data/ 搬过来
tsen check
uv tool upgrade tickersentinel # 更新（装的是 git 地址时用 uv tool install --reinstall ...）
```

这种装法的依赖版本由 uv 按 pyproject.toml 的范围解析，不读 requirements.lock（锁只给 app 用）。

## macOS app（`packaging/macos/`）

需要：macOS 14+、Apple Silicon、Xcode 命令行工具（`xcode-select --install`：swift、codesign、sips、iconutil、hdiutil、plutil）、
[uv](https://docs.astral.sh/uv/)。build.py 只用标准库，系统自带的 `python3`（3.9）就能跑。不需要完整的 Xcode。

```bash
python3 packaging/macos/build.py                 # 编译外壳、组装 dist/app.noindex/TickerSentinel.app、临时签名
python3 packaging/macos/build.py --dmg --smoke   # 发布用：另做 DMG、跑冒烟检查
python3 packaging/macos/build.py --install       # 上线：构建、冒烟，再换进 /Applications 并重启正式盯盘（见「改完代码怎么上线」）
```

| 选项 | 作用 |
|---|---|
| `--dmg` | 另做 `dist/TickerSentinel-<版本>-arm64.dmg`（UDZO；里面是 app 和指向 /Applications 的链接），`hdiutil verify`。在冒烟之后做；`hdiutil create` 偶发 “Resource busy”（GitHub 的 runner 上常见）时最多重试 5 次；先写到 `.build-app/` 里、校验通过才换成正式文件名，失败时同名的旧 DMG 也删掉（它和刚换进 dist/ 的 app 对不上） |
| `--install` | 隐含 `--smoke`；全部通过后换进 `/Applications/TickerSentinel.app`，正式盯盘在跑就先停、换完再启动，新版起不来就换回旧版（见「改完代码怎么上线」）。只在项目文件夹里用，worktree 里拒绝 |
| `--smoke` | 构建后在临时 HOME 下用 app 里的 python 跑 appinfo → init → appinfo → `tsen scope`、导入 fastapi / uvicorn / lark_oapi / yfinance / pandas / exchange_calendars / 网页 / App，核对包元数据版本；再把 app 挪到带空格的路径下跑一次；最后确认签名仍完好（运行时没往 app 里写东西）。环境和外壳调内核时一样（`KERNEL_FIXED_ENV` = Swift 的 `KernelEnvironment.fixed`，`tests/test_build_script.py` 核对），不另外清理；假 HOME 的用户 site-packages 和工作目录里各放一个一导入就抛错的假包（`yaml`、`calendar.py`），app 漏了 `PYTHONNOUSERSITE` / `PYTHONSAFEPATH` 就会失败。任何一步失败都非零退出 |
| `--smoke-only` | 不构建，只对已有的 `dist/app.noindex/TickerSentinel.app` 跑冒烟 |
| `--skip-swift` | 不编译外壳：用 `.build/` 里已有的二进制，没有就放一个占位的 Mach-O（只为测试其余步骤，不能发布） |
| `--update-lock` | 只重新生成 `requirements.lock`，然后退出 |
| `--clean` / `--clean-only` | 先删 `packaging/macos/.build-app/`、`dist/app.noindex/TickerSentinel.app`、`dist/TickerSentinel-*.dmg` 再构建 / 删完就退出（SwiftPM 的 `.build/` 不动） |

步骤（每步打印耗时，最后打印 .app 和 DMG 的体积）：

1. 读版本；`swift build -c release --arch arm64 --package-path packaging/macos`，二进制取自 `--show-bin-path`。
2. 组装：`Contents/MacOS/TickerSentinel`、`Contents/Info.plist`（模板 `Resources/Info.plist` 填上版本，`plutil -lint`）、
   `Contents/Resources/AppIcon.icns`（`make_icon.swift` 画 1024 图 → `sips` 缩放 16…1024 含 @2x → `iconutil`；按脚本内容的哈希缓存在 `.build-app/icon/`，PNG 不进 git）。
3. 内核 wheel：把 pyproject.toml、setup.py、MANIFEST.in、README.md、LICENSE、.env.example、src/、config/ 拷到 `.build-app/wheel-src/` 再
   `uv build --wheel`（不在工作区留下 build/、*.egg-info），核对 wheel 版本、`example_config/` 和网页模板都在。
4. Python 运行时：`uv python install 3.12`，`uv python find --managed-python 3.12` 找到 python-build-standalone 的安装根目录，
   整个拷进 `Contents/Resources/python`（保留符号链接）；删 `EXTERNALLY-MANAGED`；`uv pip install --python <它> --link-mode copy -r requirements.lock`，
   再 `--no-deps` 装内核 wheel，`uv pip check`；入口脚本（bin/tsen 等）改成按自身位置找 python3 的跳板。
5. 精简：头文件、man、tcl/tk、tkinter / idlelib / turtledemo / ensurepip / lib2to3、stdlib 的 test/、pip、嵌入用的 libpython3.12.dylib
   （python3.12 是静态链接的）、第三方包里的 tests/ 目录（pandas/tests 一项 12 MB）。清单在 build.py 的 `PRUNE_*`。
6. `compileall --invalidation-mode unchecked-hash`：运行时不按 mtime 校验、不往 app 里写新的 .pyc（否则会破坏签名封条）。
7. 临时签名：所有内层 Mach-O（按文件头的魔数判断：.so、.dylib、可执行文件）`codesign --force --sign -`，最后签整个 .app，
   `codesign --verify --deep --strict` 通过。没有开发者账号，不做公证。
8. `--smoke`（见上表）→ 换进 `dist/` → `--dmg`。第 2–8 步都在 `.build-app/stage/TickerSentinel.app` 里做，组装、签名、冒烟全部通过才换进
   `dist/`（先删旧的再 rename）：中途失败（断网装不上依赖、签名失败、冒烟失败）时 `dist/` 里还是上一次成功构建的 app 和 DMG，不留半成品。

中间文件在 `packaging/macos/.build-app/`，产物在 `dist/`，SwiftPM 的编译目录是 `packaging/macos/.build/`，都在 .gitignore 里。
app 放在 `dist/app.noindex/` 里：文件夹名以 `.noindex` 结尾，Spotlight 不收录，搜索 “TickerSentinel” 时只出现 `/Applications` 里那个
（2026-12-18 以前放在 `dist/` 下，搜得到两个；误开构建产物点“启动盯盘”会让正式服务指向它，下次构建一换就起不来）。构建、`--clean` 时顺手删掉旧位置的那份。
本机实测（2026-12-12，图标、wheel、外壳的编译都有缓存）：不带选项约 20 秒，`--smoke` 另加约 10 秒，`--dmg` 另加 40 多秒（`--dmg --smoke` 合计约 75 秒）；
首次 release 编译外壳另加约 30 秒。app 约 247 MB，DMG 约 89 MB（0.2.0 的数字，见 docs/decisions.md 决策 25）。

第一次打开（临时签名的 app 没有公证）：先拖进“应用程序”再打开（从 DMG 里、或没挪过的下载位置直接打开时，外壳只提示先拖进去，不启动服务）；
双击会被拦下，到“系统设置 → 隐私与安全性”里点“仍要打开”。放行之后外壳启动时自己去掉包上的隔离属性（docs/decisions.md 决策 25）。
更新：先在菜单里点“停止盯盘并退出”，再用新 DMG 里的 app 替换“应用程序”里的旧版、打开、启动盯盘（后台服务还在跑旧版时窗口顶部会提示重启）。
从源码改完、自己打的 app 怎么换上去（命令行、不留半个 app）见下面「改完代码怎么上线」。

CI：`.github/workflows/macos.yml` 在往分支推送（推标签不触发：GitHub 对标签推送不看路径过滤，发布由 release.yml 打包）或 PR 改了
`packaging/macos/`、`src/`、`config/`、`pyproject.toml` 等时，在 GitHub 的 macos-15 上
`swift build` + `swift test`（runner 默认的 Xcode 16.4 和下限 Xcode 16.0 各一遍），默认 Xcode 那一路再跑 `build.py --smoke`。

### 依赖锁 `packaging/macos/requirements.lock`

app 里那份 Python 环境的精确版本，和作者日常运行、跑测试的组合一致（yfinance 1.7.0、pandas 3.0、numpy 2.5、FastAPI 0.162、lark-oapi 1.7.5……），
带 `[web,feishu]`。生成办法（`build.py --update-lock` 做的事，文件头也写着）：

1. `uv pip freeze --python .venv/bin/python`（开发环境：仓库根目录的 `.venv`；在 git worktree 里用主检出的 `.venv`；环境变量 `TSEN_DEV_PYTHON` 可指定别的 python。build.py 的 `dev_python()`），
   去掉 tickersentinel 自己和 editable 行，作约束文件；
2. `uv pip compile pyproject.toml --extra web --extra feishu --python-version 3.12 --python-platform aarch64-apple-darwin --constraint <约束>`；
3. 打印锁里和开发环境版本不一致的包（应当没有）。

升级依赖 = 先在开发环境里升级、跑 `pytest -q`，再 `build.py --update-lock`，再 `build.py --smoke`，提交 lock。
`tests/test_requirements_lock.py` 核对锁满足 pyproject 的主依赖和 `web`、`feishu` 两个 extra（`uv pip check` 只按不带 extra 的环境求值，
extra 里新增或提高下限的依赖忘了 `--update-lock` 时它测不出来）：改了 pyproject 的依赖却没更新锁，`pytest` 就失败。

## 正式运行在 app 时：开发与上线

作者的做法（2026-12-12 起，docs/decisions.md 决策 25「正式运行迁进 app」）：正式运行只在 app 的数据目录
`~/Library/Application Support/TickerSentinel`（`tsen run` 由 launchd 托管，正式 label `io.github.fengchaoya.tickersentinel.monitor`）；
项目文件夹（主检出，`dev` 分支）只放代码，它的 `data/` 停在 2026-12-12，只当备份。

**开发**：在 git worktree 里改代码，用 `tsen sandbox` 拷来的快照测（命令前加 `PYTHONPATH=src`）。`tsen sandbox` 默认从正式运行的数据目录拷
（正式 LaunchAgent plist 里的 `TICKERSENTINEL_HOME`，读不到时 app 的默认位置；那里没有主库时退回项目文件夹），输出开头写明从哪拷的；
`--refresh` 重拷最新的，`--from DIR` 指定别处。副本是一次性的，不合并回去。

**看运行状况：只读**。绝不往 app 的数据目录里写（要试什么就用 sandbox 副本）：

```bash
H="$HOME/Library/Application Support/TickerSentinel"
tail -f "$H/logs/tsen.log"
tail -50 "$H/logs/launchd.log"
sqlite3 -readonly "$H/data/tickersentinel.sqlite3" "SELECT ts, symbol, rule, move_pct FROM alerts ORDER BY ts DESC LIMIT 10"
sqlite3 -readonly "$H/data/bars.sqlite3" "SELECT symbol, datetime(MAX(ts), 'unixepoch') FROM bars GROUP BY symbol"
/Applications/TickerSentinel.app/Contents/MacOS/TickerSentinel --cli status
```

（这一节的命令块里都不放 `#` 注释：macOS 默认的 zsh 在交互输入里不认 `#` 注释，连注释一起粘贴会把它当成命令或参数。）
依次是：运行日志 `tsen.log`（5 MB × 5 滚动）；`launchd.log`（只有警告、错误和崩溃回溯）；最近 10 条异动；分钟线库里每个代码存到了哪一分钟（UTC）；
服务状态（JSON；退出码 0 = 运行中，3 = 没在运行，1 = 查不出来）。
`-readonly` 下任何写语句都会报 “attempt to write a readonly database”；路径带空格，整个用双引号括起来（Python 里用 `Path(...).as_uri() + "?mode=ro"`）。
两个库都是 WAL 模式：盯盘在跑时库旁边有 `-wal` / `-shm`，`-readonly` 直接能读；盯盘停着时（那两个文件已随最后一个连接删掉）系统自带的 sqlite3 用 `-readonly`
打不开（“unable to open database file”），这时没人在写，先把库文件拷到别处再看（`cp "$H/data/tickersentinel.sqlite3" /tmp/ts.sqlite3`）。
`--cli status` 只查不改（`launchctl print`、appinfo、网页的 `/api/status`）。

**给研究项目导数据**（`tsen export`，格式见 [docs/data-interface.md](../docs/data-interface.md)）对着 app 的数据目录跑。export 只读打开主库和分钟线库，
不写库、不推送，`tsen run` 开着也能导；但默认输出目录是数据目录下的 `data/export/`，所以一定带 `--out`：

```bash
tsen export events --out <研究项目里的目录>
TICKERSENTINEL_HOME="$HOME/Library/Application Support/TickerSentinel" .venv/bin/tsen export events --out <研究项目里的目录>
```

第一种用 app 装的命令行工具（固定用 app 的数据目录），在哪都能跑；第二种在项目文件夹里用开发环境的代码，只能在项目文件夹里跑：在 worktree 里，指向 app 数据目录的 `TICKERSENTINEL_HOME` 会被拒绝（用 sandbox 副本导）。

**命令行工具**：终端里敲的 `tsen` 应该是 app 菜单栏“安装命令行工具…”写的 `~/.local/bin/tsen`（一个脚本，固定用 app 的 Python 和数据目录）。
以前照 [docs/zh/command-line.md](../docs/zh/command-line.md)「先让终端找得到 `tsen`」建的软链接指向项目文件夹的 `.venv`，读写的是项目文件夹里停掉的旧数据；app 不覆盖别人的文件，要先删掉它：

```bash
ls -l ~/.local/bin/tsen
rm ~/.local/bin/tsen
```

`ls -l` 显示 `-> …/.venv/bin/tsen`（软链接）时才 `rm`，然后在菜单栏图标里点“安装命令行工具…”。装好后 `grep TICKERSENTINEL_HOME ~/.local/bin/tsen` 应该看到 app 的数据目录。

开发时用项目文件夹的 `.venv/bin/tsen` 或 `python -m tickersentinel`（worktree 里加 `PYTHONPATH=src`）。**不要在项目文件夹里跑 `tsen run` 或 `tsen web`**：
它们用项目文件夹里的旧数据和配置，会和 app 重复推送（飞书连着同一个会话）、抢 8765 端口。app 的服务在跑时，在项目文件夹里启动 `tsen run` 会被拒绝（确实要同时跑：设 `TICKERSENTINEL_ALLOW_SECOND_RUN=1`），`tsen web` 会提醒用的不是正式数据；worktree 里不查（那里不连飞书，用 sandbox 副本）。

### 改完代码怎么上线

1. 在 worktree 里开发，用 sandbox 快照测（`ruff check src tests`、`pytest -q`，需要时 `tsen replay` / `tsen tick`）。
2. 合回 `dev`。
3. 在项目文件夹（`dev`）里 `ruff check src tests`、`pytest -q`，然后：

```bash
python3 packaging/macos/build.py --install
```

`--install` 隐含 `--smoke`：构建、冒烟都通过、换进 `dist/` 之后，才去动 `/Applications/TickerSentinel.app`（这之前失败，正式服务照常在跑）：

- 先 `ditto` 到同目录的临时名 `.TickerSentinel.app.installing-<pid>`，`codesign --verify --deep --strict` 通过后才动正在跑的东西；
- 开着的 app 窗口先关掉（只关窗口，盯盘不受影响），装完再打开；
- 正式服务在跑（`launchctl print gui/<uid>/io.github.fengchaoya.tickersentinel.monitor`）就用**旧** app 的 `--cli stop`（等内核收尾、launchd 卸掉服务）→
  旧 app 改名成 `.TickerSentinel.app.previous-<pid>`、临时副本改名成 `TickerSentinel.app`（同一个卷上的两次 rename）→ 用**新** app 的 `--cli start`，
  等 `--cli status` 报“运行中”（最多 120 秒）→ 删掉旧版。实测整个替换约 13 秒；
- 服务原来没在跑：只换 app、不启动；
- 新版没起来：停掉新版、换回旧版、用旧版重新启动，退出码 1；停服务失败、签名校验失败、对换失败时 `/Applications` 里还是完整的旧版（停了服务又没换成时，把旧版的服务起回来）；
  上次中途被打断留下的临时副本 / 备份，下次 `--install` 先清掉（`TickerSentinel.app` 不在、只剩备份时不猜，停下来让你手工改回）；
- 只动正式 label：终端里的 `TSEN_LAUNCHD_LABEL` / `TSEN_PYTHON` / `TSEN_CLI_DIR` 一律去掉，`--cli` 不带 `--home`；
- 只在项目文件夹里用：在 worktree 里运行直接拒绝（退出码 2）；不在 `dev` 分支或有没提交的改动时提醒一句（不拦）。

`--smoke-only --install` 不重新构建，把已有的 `dist/app.noindex/TickerSentinel.app` 冒烟后装上。本地打的 app 没有隔离属性，不用到“隐私与安全性”里点“仍要打开”。
不要直接 `ditto dist/app.noindex/TickerSentinel.app /Applications/TickerSentinel.app`：ditto 是合并拷贝，旧版里有、新版里删掉的文件会留下来，签名封条也就坏了。
这一步动的是正式服务：由作者执行，Claude 只在作者明确要求时做。

## 发布流程

只由作者操作（Claude 不推送、不打标签、不写 main）：

1. 在 `dev` 上改 `src/tickersentinel/__init__.py` 的 `__version__`，跑 `ruff check src tests`、`pytest -q`、
   `python3 packaging/macos/build.py --dmg --smoke`（本机先过一遍）。
2. 按惯例把 dev 的树压成 main 上的一个提交（`git commit-tree "dev^{tree}" -p main -F msg.txt` → `git branch -f main <新提交>`），推 main。
3. 在 main 的这个提交上打标签并推送：`git tag v0.3.0 main && git push origin v0.3.0`。
4. `.github/workflows/release.yml`（推 `v*` 标签时）在 GitHub 的 macOS arm64 机器上跑 `python3 packaging/macos/build.py --clean --dmg --smoke`，
   上传 DMG 和 `.sha256` 构件，用 `gh release create --generate-notes` 建 Release 并挂上两者（正文写了安装要点；a / b / rc 版本标成预发布）。
   手动触发（workflow_dispatch）时只打包、上传构件，不建 Release。
5. 标签的版本号要和 `__version__` 一致（release.yml 里核对）；不一致就删标签、改好重来。
6. 回到 dev：`git merge -s ours main` 记下这次快照。
