# macOS app（Swift 原生外壳）设计

> 2026-12-12 作者选定方案 C：Swift 原生外壳 + app 里自带一份独立的 Python 运行时，内核（`src/tickersentinel/`）基本不动。
> 不买 Apple 开发者账号：只做免费的临时签名（ad-hoc），朋友第一次打开时在“系统设置 → 隐私与安全性”里点“仍要打开”。
> 这份文档是实现的规格（已和 2026-12-12 的实现对齐）；结论另写进 docs/decisions.md 决策 25 和 CLAUDE.md，打包与发布的操作步骤在 packaging/README.md，给使用者的安装和使用说明在 [docs/zh/macos-app.md](zh/macos-app.md)。

## 1. 仓库结构：一个内核、多个发布目标

```
tickersentinel/
├── src/tickersentinel/        内核：所有功能只在这里写一次
├── config/                    示例配置（仍是唯一的一份；打 wheel 时由 setup.py 拷进包里，见 §3.2）
├── packaging/
│   ├── README.md              各发布目标怎么打、怎么发布
│   └── macos/
│       ├── Package.swift      SwiftPM：只用命令行工具就能编译（不需要完整 Xcode）
│       ├── Sources/TickerSentinelCore/   纯逻辑，可单元测试：appinfo 解析、LaunchAgent plist、版本比较、窗口路由与 JS 桥、文案表……
│       ├── Sources/TickerSentinel/       SwiftUI 外壳：窗口（WKWebView）、菜单栏、设置、服务控制、状态轮询、设置模式网页的子进程
│       ├── Tests/TickerSentinelCoreTests/  Swift Testing（`import Testing`；命令行工具里没有 XCTest）
│       ├── Resources/         Info.plist 模板
│       ├── make_icon.swift    画 1024 的图标（CoreGraphics；build.py 再缩放成 AppIcon.icns，PNG 不进 git）
│       ├── build.py           打包：编译外壳 → 组装 .app → 放进 Python 运行时和内核 → 临时签名 →（--dmg）做 DMG →（--smoke）冒烟
│       └── requirements.lock  app 里那份 Python 环境的精确版本（和作者日常运行、测试的组合一致）
└── .github/workflows/
    ├── ci.yml                 每次推送：ruff + pytest（不受下面的路径过滤影响）
    ├── macos.yml              往分支推送或 PR 改了 packaging/macos/、src/、config/、pyproject.toml 等时（推标签不触发：GitHub 对标签推送不看路径过滤）：
    │                          macos-15 上 swift build + swift test（默认 Xcode 和 Xcode 16.0 各一遍），再 build.py --smoke（不出 DMG）
    └── release.yml            推 v* 标签（或手动触发）：在 GitHub 的 Mac 上打 DMG，挂到 Releases（§6）
```

原则：
- **外壳里不写业务逻辑**。外壳只管：初始化数据目录、启动 / 停止后台服务、显示状态、把网页装进窗口、几个打开文件夹的快捷操作；
  没有盯盘网页时把**设置模式网页**（`python -m tickersentinel.setup_server`）起出来装进窗口。设置、首次向导、配置修复全在网页里（§4.1、§4.2）。
- **版本号只有一个来源**：`src/tickersentinel/__init__.py` 的 `__version__`。`pyproject.toml` 声明 `dynamic = ["version"]`，由
  `[tool.setuptools.dynamic] version = {attr = "tickersentinel.__version__"}` 取它（setuptools 静态解析那一行，不 import 包）；
  build.py 也读这个文件，写进 Info.plist 和 DMG 的文件名，装好后核对 app 里的包元数据；app 运行时还会对一下内核报的版本（appinfo 的 `version`）。
  `tests/test_version.py` 守着这几处一致。
- **命令行版**：`uv tool install "tickersentinel[web,feishu] @ git+https://github.com/fengchaoya/tickersentinel"` + `tsen init`（或克隆仓库 + uv venv，和以前一样）。
- 只做 Apple Silicon（arm64）。Intel、Windows、公证签名都不做（记在 TODO.md）。

## 2. 运行时布局

### 2.1 app 包

```
TickerSentinel.app/Contents/
├── Info.plist                 CFBundleIdentifier = io.github.fengchaoya.tickersentinel；LSMinimumSystemVersion = 14.0；
│                              NSAppTransportSecurity.NSAllowsLocalNetworking = true（否则 WKWebView 不让加载 http://127.0.0.1）
├── MacOS/TickerSentinel       Swift 外壳
└── Resources/
    ├── AppIcon.icns
    └── python/                python-build-standalone 的 CPython 3.12（uv 管理的那种，可整体搬动），site-packages 里装好内核和依赖
        └── bin/python3
```

### 2.2 数据目录（HOME）

- app 一律显式传 `TICKERSENTINEL_HOME`。默认 `~/Library/Application Support/TickerSentinel`，可以在设置里换（存在 UserDefaults）。
- 里面的样子和现在的项目根目录一样，内核不用区分：
  ```
  <HOME>/
  ├── .env                     密钥（权限 600；tsen init 从 .env.example 生成）
  ├── config/                  settings.yaml、assets.yaml、themes/（tsen init 从示例拷来；以后就是用户自己的配置）
  ├── data/                    tickersentinel.sqlite3、bars.sqlite3、scope_history/……
  └── logs/                    tsen.log（内核滚动日志，5 MB × 5）、launchd.log（launchd 接住的 stdout / stderr：只有 WARNING 以上和崩溃回溯，崩溃时看）
  ```
- 作者从源码目录搬过来时，`.env` 里的 `TICKERSENTINEL_SETTINGS=config.local/settings.yaml` 和 `config.local/` 一起拷过来，照样能用。

### 2.3 内核怎么找 HOME（`src/tickersentinel/paths.py`）

优先级：
1. 环境变量 `TICKERSENTINEL_HOME`；
2. 代码在一份源码检出里（`<代码>/../../pyproject.toml` 和 `src/tickersentinel/` 都在）→ 那份检出（开发时的行为不变）；
3. 否则（wheel 安装：app 里、`uv tool install`）→ 平台默认：macOS `~/Library/Application Support/TickerSentinel`，
   Linux `$XDG_DATA_HOME/tickersentinel`（默认 `~/.local/share/tickersentinel`），Windows `%APPDATA%\TickerSentinel`。

`config.PROJECT_ROOT` 保留这个名字（很多地方在用），值改成上面算出来的 HOME。

## 3. 内核要补的东西（Python）

1. `paths.py`：上面的 HOME 解析；`app_home_default()`（平台默认目录）；`logs_dir(home)`；`is_source_checkout()`。
2. **示例配置进包**：根目录 `config/` 和 `.env.example` 仍是唯一的一份；`setup.py` 里覆盖 `build_py`，打 wheel 时拷成
   `tickersentinel/example_config/`（settings.yaml、assets.yaml、themes/、env.example）。`paths.example_config_dir()`：包里有就用包里的，
   否则用源码检出的 `config/`。验证：`uv build --wheel` 后解开 wheel 看得到这些文件。
3. `tsen init`：建 HOME 的目录结构；`config/` 不存在时从示例拷；`.env` 不存在时从 env.example 生成（chmod 600）；`data/`、`logs/`。
   **从不覆盖已有文件**。`--home DIR` 可指定（等于设 TICKERSENTINEL_HOME）。打印做了什么。退出码 0。
4. `tsen migrate --from DIR`：把一份旧的源码目录（或别的 HOME）里的 `.env`、`config.local/`、`config/`（只在它不是仓库自带示例时——
   判断不了就也拷，但目标已有就跳过）、`data/` 拷到 HOME。数据库用 SQLite backup 按快照拷（复用 worktree.py 的 `snapshot_sqlite` / `_copy_tree`），
   删掉心跳；不拷 `data/scope_history/`（记录里是旧目录的绝对路径）；目标 HOME 里已经有 `data/tickersentinel.sqlite3` 时拒绝（`--force` 也不覆盖数据库，
   只能先手工挪走）。源目录里有进程持着 run.lock（tsen run 在跑）时拒绝。只读源目录，从不改它（库没开着时先把文件拷到临时目录再快照，
   源目录只读也能搬；拷库失败不在目标留下半截的库，报一行说明，修好后可重跑）。源码检出的 `config/`：和示例一模一样、或 `.env` 的
   TICKERSENTINEL_SETTINGS 指向别处（没在用）时才算“仓库自带示例”，不拷；改过、正在用的照样拷。目标本身是一份源码检出时，它的 `config/`
   是受 git 跟踪的示例，从不改它：源目录的配置放进 `config.local/`，并在目标 `.env` 写 `TICKERSENTINEL_SETTINGS=config.local/settings.yaml`。
   “是不是同一个目录”一律按文件身份（st_dev, st_ino）判断（`paths.is_within`）：APFS 不区分大小写、还有 /System/Volumes/Data 的 firmlink。
5. 日志：`tsen run --log-file PATH`（或环境变量 `TICKERSENTINEL_LOG_FILE`）另加 `RotatingFileHandler`（5 MB × 5，UTF-8），控制台输出照旧；
   但 stderr 不是终端时（launchd 把它接进不滚动的 `launchd.log`）控制台只留 WARNING 以上，免得 launchd.log 再存一份全量日志、无限增长
   （未捕获的异常回溯照样写进去）。app 的后台服务（`TICKERSENTINEL_LAUNCHED_BY=app` 且 stdout 不是终端）用 console 推送时，推送正文（含启动时“已启动”那一条）
   不 print 到 stdout、改记一条 INFO 进 tsen.log（`notify/console.py`），launchd.log 里就只剩警告以上和回溯；终端里运行时不变。
6. `python -m tickersentinel.appinfo`：**只 import 轻量模块**（paths、config；不 import cli / pandas / yfinance），打印一行 JSON 给外壳读：
   ```json
   {"schema": 1, "version": "0.2.0", "home": "...", "initialized": true, "settings_path": "...", "config_error": null,
    "web": {"enabled": true, "host": "127.0.0.1", "port": 8765}, "logs_dir": "...", "log_file": ".../logs/tsen.log",
    "running": false, "run_lock": ".../data/tickersentinel.sqlite3.run.lock", "setup": "done"}
   ```
   `initialized` = HOME 下有 settings.yaml 能找到；`config_error` = 读配置失败时的一行说明（不抛异常，退出码仍是 0；这时 `web`、`run_lock` 尽量照 settings.yaml 本身报——
   assets.yaml、themes/ 写错时服务多半还按旧配置在跑，外壳要用真正的端口和库）；`running` = run.lock 被别的进程持着。
   `initialized` 为假而 `config_error` 不为空：`.env` 的 TICKERSENTINEL_SETTINGS 指向不存在的文件，`tsen init` 修不好，外壳显示“配置有错”、不要再 init。
   `running` 的探测会短暂持有共享锁，`tsen run` 启动时拿不到锁会重试 1 秒再判定已在运行，外壳频繁调 appinfo 也不会把它挤掉。
   `setup` = 首次向导走完没有（`"pending"` / `"done"`，读 `HOME/data/setup.json`，`setup_state.py`）：只有 `tsen init` 这一次从示例拷出 config/ 时
   写 `{"completed": false}`，已有配置的、`tsen migrate` 搬来的、老用户都没有这个文件 = `"done"`；文件读不通也当 `"done"`。schema 没升，
   旧版内核没有这个字段，外壳把缺这个字段当 `"done"`。`pending` 时外壳起设置模式网页（`python -m tickersentinel.setup_server`）走向导。
   要快：目标 1 秒内（外壳启动和刷新时会调用）。
7. worktree 保护：worktree 里的代码也不许读写**正式数据目录**（正式 LaunchAgent plist 里的 `TICKERSENTINEL_HOME`，读不到时平台默认的 app HOME；
   和项目文件夹、别的 worktree 一样对待），防止开发分支动到 app 的正式数据。
8. `tsen sandbox`：默认从正式数据目录拷副本（那里没有主库时退回项目文件夹，2026-12-12 正式数据迁进 app 之后改的，决策 25）；`--from DIR` 从指定目录拷。
9. 不是 git 检出时（app 里）`jobs/export.py` 记录代码版本用包版本，不报错；`tsen check` 里“项目目录”改成“数据目录”。
10. `python -m tickersentinel.setup_server [--home DIR] [--port 0] [--parent-pid PID]`（也是 `tsen web --setup`）：**设置模式网页**，没有 `tsen run`
    也能用的那部分网页（设置、持仓、首次向导、配置修复），不建 App、不跑定时任务、不写主库，配置读不通也能起来（除修复页外都 307 到 `/setup/repair`）。
    只听 127.0.0.1，`--port 0` = 随机空闲端口；起来后 stdout **第一行** `{"event":"ready","port":…,"pid":…,"url":"http://127.0.0.1:<port>/setup"}`
    （之后不再写 stdout），起不来时一行 `{"event":"error","error":"…"}`、退出码 1；日志只写 stderr。SIGTERM / SIGINT 正常退出（0）；
    `--parent-pid` 给了时每 2 秒查一次父进程，没了就自己退出。`/api/status` 报 `{"mode":"setup","setup":"pending"|"done","config_error",…}`，
    页面 `<html data-mode="setup">`。同一套本机检查（Host 白名单 + 写请求的 token）。

## 4. 外壳（Swift）

### 4.1 和内核的约定

- Python：`Bundle.main.resourceURL/python/bin/python3`。开发时可用环境变量 `TSEN_PYTHON` 指向开发用的 python（`swift run` 不用打包），
  这时把外壳自己的 `PYTHONPATH` 原样传下去（在 worktree 里测试时设 `PYTHONPATH=<worktree>/src`）。
- 调用内核：`python3 -m tickersentinel.appinfo`、`python3 -m tickersentinel init`、`python3 -m tickersentinel migrate --from …`，
  环境里一律带 `TICKERSENTINEL_HOME=<HOME>`、`PYTHONIOENCODING=utf-8`、`PYTHONUNBUFFERED=1`、`PYTHONDONTWRITEBYTECODE=1`
  （app 里的模块已按 unchecked-hash 预编译，这是再保险一层：运行时往 app 包里写 .pyc 会破坏签名封条）、`PYTHONNOUSERSITE=1`
  （不加载用户 site-packages：`~/.local/lib/python3.12/site-packages` 排在 app 自己的 site-packages 前面，`pip install --user` 装的 pandas 之类会遮住
  requirements.lock 锁定的版本）、`PYTHONSAFEPATH=1`（`python -m` 不把当前目录放进 sys.path：plist 的工作目录是数据文件夹，命令行工具在读者的项目里跑，
  那里的 calendar.py 之类会遮住标准库）；外壳自己环境里的 `TICKERSENTINEL_*`、`PYTHONHOME`、`PYTHONSTARTUP`、`PYTHONUSERBASE`、`PYTHONEXECUTABLE`、`VIRTUAL_ENV`、
  （非开发模式的）`PYTHONPATH` 去掉（`KernelEnvironment`；LaunchAgent plist、外壳起的进程、命令行工具都用这一份）。都放后台线程，带超时。
- 后台服务 = 一个 LaunchAgent（不是外壳的子进程：关掉窗口、退出 app，盯盘照常；登录后自动起来）：
  - label `io.github.fengchaoya.tickersentinel.monitor`（测试用环境变量 `TSEN_LAUNCHD_LABEL` 换掉，别碰正式那个）；
  - plist 写到 `~/Library/LaunchAgents/<label>.plist`，每次启动服务前按当前的 app 位置、HOME、选项重写（app 挪了位置也不怕）；
  - `ProgramArguments`：（选项“盯盘时防止空闲睡眠”，默认开）`/usr/bin/caffeinate -is` + `<python3> -m tickersentinel run --log-file <HOME>/logs/tsen.log`；
  - `EnvironmentVariables`：上面那几个 + `TICKERSENTINEL_LAUNCHED_BY=app`；`WorkingDirectory` = HOME；
  - `RunAtLoad` true；`KeepAlive` = `{SuccessfulExit: false}`（崩溃自动拉起，正常退出不拉）；`ThrottleInterval` 30；
    `ExitTimeOut` 90（内核退出时最多等 60 秒后台归因）；`StandardOutPath` / `StandardErrorPath` = `<HOME>/logs/launchd.log`；`ProcessType` = `Interactive`
    （不让系统按后台任务降低定时器精度和 CPU 优先级）；
  - 启动：写 plist → `launchctl bootstrap gui/<uid> <plist>`（已加载就先 bootout）；停止：`launchctl bootout gui/<uid>/<label>` 并删 plist
    （“开机自动盯盘” = 在运行时就有 plist，登录自动加载；停了就不再自动起）；重启：`launchctl kickstart -k gui/<uid>/<label>`；
    查询：`launchctl print gui/<uid>/<label>`（解析 state、pid、last exit code）。
  - **bootout 是异步的**（实测：立刻返回，服务状态变成 `SIGTERMed`，内核还在收尾）：停止和“已加载时启动”都等到 `launchctl print`
    找不到这个服务（最多 ExitTimeOut + 15 秒）再往下走，否则紧接着的 bootstrap 会撞上还没卸载完的服务。
  - 重启只在磁盘上的 plist 和现在要写的一样时用 `kickstart -k`；不一样（app 挪了位置、改了“防止空闲睡眠”）就重写 plist、重新加载。
  - caffeinate 带命令运行时，launchd 记下的 pid 就是 python（caffeinate 自己是它的子进程，父进程退出它就退出），SIGTERM 直接到内核，正常收尾；
    `kill -9` 内核后约 15–30 秒（ThrottleInterval）被 KeepAlive 拉起（实测 17 秒），没有残留的 caffeinate。
- 状态：轮询 `http://<host>:<port>/api/status`（窗口或菜单开着时 5 秒一次，否则 30 秒）。归纳成：
  未初始化 / 配置有错 / 已停止 / 启动中（launchd 在跑但网页还没响应，最多等 90 秒）/ 正在停止（launchd 的 state 是 SIGTERMed 之类）/ 运行中 /
  心跳过期（网页能连上但 `running` 为假）/ 反复崩溃（last exit code 非 0；被信号结束——停止、`kickstart -k`、`kill -9`——不算）/
  在别处运行（见下一条）/ 端口被占用 / 在别的数据文件夹运行 / 内核不可用（找不到 app 里的 python、appinfo 跑不起来）。
  - **先看运行状态、再看配置**：服务在跑时 appinfo 读配置失败（手改 assets.yaml 存盘时写错了）不算“配置有错”——tsen run 照旧用读进来的旧配置在盯，
    主窗口照常显示网页，顶部加一条“配置有错（改好之前重启会失败）”的提示，“重启”拒绝；服务没在跑时才整页显示“配置有错 / 未初始化”。
    配置读不通时 appinfo 只能给默认端口，外壳沿用这个数据文件夹上一次读通时的网页端口。
  - **服务实际在哪个端口**（`ServicePortMemory`，Core 有测试）：设置页改了 web.port、服务还没重启时，配置里是新端口、服务还在旧端口上回答。
    外壳记下“这个服务进程（launchd 的 pid）在哪个端口上回答过（网页确实是它的）”，同一个进程还在跑就沿用这个端口探测、装网页；pid 换了（重启过）、
    服务停了才用配置里的端口。换数据文件夹时清空。没有记录可沿用的情况（app 关着时改了端口、服务没重启，之后再打开 app）显示“没响应”，点“重启”后恢复。
  - **认出端口上的网页是谁的**：`/api/status` 另报 `pid`（网页进程）、`home`（它的数据文件夹）、`version`、`executable`（它启动时 python 可执行文件的
    “st_dev:st_ino”）。`home` 和 appinfo 的 home 按文件身份比，不是同一个文件夹就是“端口被占用”（别的数据文件夹的 tsen run、单独运行的 tsen web）：
    不嵌进窗口，改装设置模式网页的 `/settings#advanced`（能改网页端口，§4.2）。旧内核没报 home 时，服务在跑就比 pid。
    这个数据文件夹单独运行的 tsen web（没有 tsen run）算“已停止”，可以启动。
  - **服务在别的数据文件夹**：launchctl print 的 `environment` 块里 `TICKERSENTINEL_HOME` 和这里的不是同一个文件夹（设置里换过、用 `--home` 打开）时
    显示“在别的数据文件夹运行”，不显示它的网页；启动 / 重启拒绝（先停那边的）。
  - **服务还在跑旧版本**：网页确实是这个服务进程的（`pid` = launchd 的 pid）时，比 `executable` 和 app 包里现在那个 python3 的文件身份、
    `version` 和 appinfo 的版本；不一样（没停盯盘就把新版 app 拖进来替换了）时窗口顶部和菜单提示“盯盘还在跑旧版本”，给“重启盯盘”。
- **安装场景**（`TickerSentinelCore/InstallLocation.swift` 判断，`InstallProbe.swift` 探测，启动时算一次）：
  - **路径随机化**（App Translocation）：带隔离属性、没被 Finder 挪过的 app，系统放到 `/private/var/folders/…/AppTranslocation/<UUID>/d/` 下的只读随机路径里运行
    （`SecTranslocateIsTranslocatedURL` 按名字取，取不到只看路径）；**DMG 里**（卷的 DiskArbitration 设备型号是 “Disk Image”，或只读且在 `/Volumes/` 下）；别的**只读卷**。
    这三种情况写进 LaunchAgent plist 和命令行工具的 python 路径下次就失效，所以不许启动 / 重启服务、不装（也不改写已装的）命令行工具；主窗口只显示
    “请先把 TickerSentinel 拖到‘应用程序’文件夹再打开”和原因，给“在 Finder 中显示”（随机化时显示原来那份）、“打开‘应用程序’文件夹”、“退出”。停止照常可以。
    `--cli status` 多一个 `install_problem`，`--cli appinfo` 的 `shell` 段多 `install_location`。
  - **隔离属性**：浏览器下载的 DMG 里拷出来的每个文件都带 `com.apple.quarantine`，app 里的 python3 和几千个 .so 每次执行 / 加载都要再过 Gatekeeper
    （终端里直接跑带隔离属性的 python3 会卡在“无法验证开发者”的对话框）。外壳一启动（界面和 `--cli` 都算，在调用任何 python 之前）：在装好的位置、
    app 包可写、带隔离属性时递归 `removexattr`（先里面、最后包本身，中途失败下次再试）；不在装好的位置或不可写时不动，失败只记系统日志、不阻止运行。
    读者能看到这一步，说明 Gatekeeper 已经放行（点过“仍要打开”）。
- 同一个 HOME 已经有别的 `tsen run` 在跑（例如源码目录里手工启动的、指向同一 HOME）：内核的 run.lock 会让第二个退出；外壳从 appinfo 的 `running`
  看出来并提示，不去抢。
- **设置模式网页的进程**（`TickerSentinel/SetupServer.swift` 的 `SetupServerController`；判断在 `TickerSentinelCore/SetupMode.swift`）：
  外壳的子进程（不进 launchd，和 LaunchAgent label 无关；`--home` 照常传下去），同一时间最多一个。
  - 启动：`<python3> -m tickersentinel.setup_server --parent-pid <外壳 pid>`，环境 = `KernelEnvironment.forProcess`（和调 appinfo 同一套，含 `TICKERSENTINEL_HOME`），
    工作目录 HOME，stdin /dev/null；读 stdout 的**第一行**（`SetupReadyLine.parse`：ready 行的 url 必须是 `http://127.0.0.1:<同一个端口>/…`、端口 1–65535、
    pid 为正，否则当无效），20 秒没读到 = 失败（杀掉进程）；之后 stdout 照样读走丢掉（免得管道写满）；stderr 追加到 `HOME/logs/setup-server.log`。
  - 什么时候起、停：由主窗口的路由决定（§4.2 `WindowRoute`）。route 是 setupWeb 时 `ensureRunning`（同一 HOME 在跑就复用，换了 HOME 先停旧的），
    不是时停（SIGTERM，最多等 5 秒，不退就 SIGKILL；幂等）；app 退出（`applicationWillTerminate`）时同步停。外壳崩溃时靠 `--parent-pid` 收尾。
  - 起不来（error 行 / 超时 / 进程起不来）或意外退出：窗口显示原生的“设置页打不开”+ 原文 +［重试］［打开配置文件夹］［查看日志］（setup-server.log），
    不自动反复重试。
- **网页 ↔ 外壳的桥**（`tsen.native`，网页一侧在 `web/static/js/app.js`）：
  - WKWebView 的 `applicationNameForUserAgent = "TickerSentinelApp/<外壳版本>"`（`customUserAgent` 不动），另写 cookie `tsen_shell=1`（和语言 cookie 一起写）：
    网页据此认出在 app 窗口里（`web/common.py` 的 in_app），才显示“启动盯盘”“现在重启”“打开配置文件夹”这类按钮。
  - `WKUserContentController.add(弱引用代理, name: "tsen")`；网页 `window.webkit.messageHandlers.tsen.postMessage({id, action, payload})`。
    **只接受**主框架、且页面来自窗口里现在装的那个本机网页（正式网页的 web.port，或这一次的设置模式端口：http + 回环地址 + 该端口）的消息，其余静默丢掉
    （`NativeBridge.accepts`）。`NativeBridge.parse`：id 是 1–64 个 `[A-Za-z0-9_-]`，action ∈ {start, restart, openDataFolder, chooseFolder, showMenu, dragWindow, syncWindow}（没有 stop：停止只能由用户在原生菜单里点），
    payload 为 null 或对象（只取字符串值）。
  - 回复一律在主线程 `evaluateJavaScript(window.tsenNativeReply(id, result))`（`NativeBridge.replyScript`：id 和 result 都经 JSONSerialization 编码，
    result 只放字符串 / 布尔 / 数字）；`result.error` 非空 = 失败，网页显示原文。同一个动作还没做完又来一次：回 `{error: "正在进行"}`。
  - 动作：`start`（向导最后一步、修复页）→ `ServiceManager.start()`（它自己会拒绝配置有错 / 未初始化）→ 回 `{ok:true}` 或 `{error}` → 刷新状态：
    状态变成“启动中”后 route 离开 setupWeb、设置模式进程停掉，“运行中”后窗口装正式网页的总览；失败时设置模式网页留着，网页上显示原因。
    `restart`（“有设置要重启才生效”横幅的“现在重启”）→ `ServiceManager.restart()`，成功 `{ok:true}`、失败 `{error}`（网页另外轮询 /api/status 等服务回来，
    回复早晚都行）。启动 / 重启的 busy 一直占到回复网页、刷新完状态（`AppModel.performFromWeb`），这期间原生的“启动”按钮不能点。
    `openDataFolder` → 在 Finder 里打开数据文件夹（`payload.sub == "config"` 时打开 settings.yaml 所在的文件夹：config/ 或 config.local/；修复页的按钮带它），回 `{ok:true}`。
    `chooseFolder` → NSOpenPanel，回 `{path}` 或 `{cancelled:true}`（页面暂不用）。都不弹原生的错误对话框（失败原因交回网页）。
    `showMenu` / `dragWindow` / `syncWindow`：没有标题栏的窗口用，见 4.2「没有标题栏」。
  - 导航白名单（`WebEndpoint.classify(url, allowedPorts:)`）同样只放行现在装的那个端口：设置模式进程换了端口，旧端口和别的端口一样交给默认浏览器。
- **`--home` 不动正式服务**：用 `--home` 临时指定数据文件夹、又没设 `TSEN_LAUNCHD_LABEL`（用的是正式 label）时，启动 / 停止 / 重启一律拒绝
  （`LaunchAgent.overrideRefusal`）：否则启动、重启会把常驻的 LaunchAgent 改成指向临时目录（RunAtLoad，以后每次登录都跑它），停止会停掉设置里那个数据文件夹的服务。

### 4.2 界面（中英双语）

- 文案写中文原文、配英文表，和网页的做法一样：`L("中文")`。语言设置：跟随系统（默认）/ 中文 / English。
  选定后同时写进 WKWebView 的 cookie `tsen_lang`，网页跟着变；网页里点了“中 / EN”，外壳也跟着变（观察 cookie）。
  欢迎页（`SetupView`）和“请先拖到应用程序”那一屏（`InstallProblemView`）右上角有同一个开关（`LanguageSwitch`）：第一次打开、还没进网页时就能换，
  语言名各用自己的文字写。跟随系统时选回系统那一种仍记成跟随系统（`LanguagePreference.choosing`，有测试）。
- **没有标题栏**（2026-12-20，作者定：和总览样稿 A 一样）：`.windowStyle(.hiddenTitleBar)`，没有应用标题、状态标签和工具栏，网页铺到窗口最上面，红黄绿按钮落在侧栏上。
  - 按钮搬到网页左下角运行状态旁的“⋯”：网页经 `showMenu`（payload 是按钮左上角的位置）请外壳弹**原生菜单**（`ServiceMenu`：状态、启动 / 停止 / 重启盯盘、刷新、
    在浏览器中打开——窗口里是设置模式网页时打开它的地址）。应用菜单另有“盯盘”（启动 / 停止 / 重启）和“显示 → 刷新（⌘R）/ 在浏览器中打开”，原生占位页上也够得着。
    能不能点只在 `AppModel.canStartService / canStopService / canRestartService` 里判断一次。
  - 让位：`WindowChrome`（Core，有测试）把红黄绿按钮占的高、宽写成 `<html data-chrome="inline">` 上的 `--titlebar-h` / `--titlebar-w`；全屏、上面有原生提示条时是 0。
    `ShellWebView` 的 `safeAreaInsets` 归零，不让 WebKit 自己把页面往下推。
  - 拖窗口：网页在侧栏空白处、页头（`.page-head`、`[data-drag]`）、最上面一条的非交互处按下鼠标时发 `dragWindow`，外壳用记下的那次 mouseDown 调 `performDrag`；
    连按两下照系统设置缩放 / 最小化。
  - `syncWindow`：每次 `pageshow`、切换深浅色时发。外壳把 `NSApp.appearance` 设成和网页一样（不然系统浅色、网页深色时滚动条是白的），并把尺寸重写一次
    （从后退缓存里拿出来的页面不重跑 WKUserScript：全屏时离开、退出全屏后返回，按钮会压住第一项）。
  - 窗口上挂了一条空的 `NSToolbar`，只为让红黄绿按钮往里收一点；全屏时它会留在屏幕顶上盖住页头，所以进全屏前摘掉、完全退出后再装（装早了不生效）。
- **主窗口**：内容由
  `WindowRoute.decide(state, setup, wantsSettings, wantsRepair, installProblem, pendingSetupPath, configBroken, holdServiceWeb)`（`TickerSentinelCore/SetupMode.swift`，有测试）决定：
  | 状态 | 窗口里 |
  |---|---|
  | 不在装好的位置 | 原生“请先拖进应用程序” |
  | 内核不可用、未初始化 | 原生页（欢迎页 / 内核不可用） |
  | 运行中、心跳过期、在别处运行 | 正式网页（`http://127.0.0.1:<web.port>/`；点了“盯盘设置…”时 `/settings`）；点了配置提示条的“修复…”时临时换成设置模式网页的 `/setup/repair` |
  | 配置有错（服务没跑） | 设置模式网页的 `/setup/repair` |
  | 端口被占用 | 设置模式网页的 `/settings#advanced`（能改网页端口），上方原生提示条“端口 N 被另一个 tickersentinel 占用：在下面的‘网页端口’改一个，再启动盯盘。”；这个数据文件夹的服务其实在跑（只是没起网页）时，提示条改成“……盯盘在跑但没有网页：在下面的‘网页端口’改一个、保存，再重启盯盘。”并配［重启盯盘］（设置模式网页这时保存也说“重启盯盘后生效”） |
  | 已停止、向导没走完（appinfo `setup: "pending"`） | 设置模式网页的 `/setup`（首次向导） |
  | 已停止、向导已走完 | 原生“盯盘已停止”［启动盯盘］［盯盘设置…］；点了“盯盘设置…”时设置模式网页的 `/settings` |
  | 启动中、反复崩溃，且磁盘配置读不通（appinfo 有 config_error） | 设置模式网页的 `/setup/repair`：服务加载着、配置坏了时 KeepAlive 反复拉起，状态在“配置有错”和“反复崩溃 / 启动中”之间来回切，都落到修复页，窗口不来回换 |
  | 网页刚通过 JS 桥要求重启（`ServiceWebHold`：动作进行中，成功后到服务回来（网页进程号换了）或 2 分钟） | 正在停止、已停止、启动中、反复崩溃也继续装着正式网页（不换成原生页），网页自己的遮罩等服务回来、提示“盯盘已重启” |
  | 启动中、正在停止、反复崩溃、在别的数据文件夹运行 | 原生页（照旧） |
  - 同一个 WKWebView 先后装设置模式网页（随机端口）和正式网页；只在换了网页（端口 / 进程）或用户点了“盯盘设置…”时重新导航，同一个网页里只是路径不同时不跳
    （用户在网页里自己点到别处了）。已经在设置模式网页里、服务停着时，向导点了完成 / 跳过、端口改好了、配置修好了，窗口留在设置模式网页（不跳回原生的“已停止”页）；
    用户点原生的“启动盯盘”、网页的“启动盯盘”时清掉“盯盘设置…”的请求，服务起来后显示总览（网页发起的启动进行中、状态还没跟上时，
    轮询看到的“已停止”不触发上面的“留在设置模式网页”，`WindowRoute.stick` 的 keepCurrent；成功后才清请求，这期间被置上的一并清掉）。
  - “盯盘设置…”：服务在跑时窗口导航到正式网页的 `/settings`（导航后清掉这个请求）；服务停着时起设置模式网页的 `/settings`；启动中之类的状态下先记着，运行后再跳。
  - 正式网页加载失败（重启中、换端口的那一下先加载了还没起来的网页）之后状态变成运行中：自动再加载一次，不用手点“重试”。
  - 修复页修好之后外壳不导航（`WindowRoute.shouldNavigate` 只在从向导以外的页面变成还没走完的向导时跳），由页面自己跟上：修复页每 3 秒重新诊断一次
    （有没保存的输入、页面不可见时不查），读得通后换上磁盘上的新文本，给下一步（向导没走完自动回 `/setup`；在 app 里给“启动盯盘”“打开设置”）。
    外壳也跳的话，刚修好的页面会被换掉、向导重复加载一次。
  - 设置模式网页里（盯盘没在跑）保存设置时，确认框和结果说“启动盯盘时生效”，不列“要重启”；服务在跑（端口冲突那种）时照常说要重启。
  网页里指向外站的链接（新闻、公告、`target=_blank`）一律用默认浏览器打开，窗口里只留本机页面。
  网页内容进程崩溃时：1 分钟内前两次等 1 秒再自动重载，第三次起不再重载，显示“网页打不开”的占位页（重试、在浏览器中打开、查看日志）；用户点了重试才重新计数
  （`CrashLoopGuard`，免得一加载就崩的页面无限循环）。顶部的提示条：服务在跑但配置读不通、服务还在跑旧版本（见 §4.1）。
  - 提示条：服务还在跑旧版本（“重启盯盘”）；服务在跑（运行中、心跳过期、在别处运行）但磁盘配置读不通（“修复…”→ 设置模式网页的配置修复页，服务照跑；修好后 configWarning 消失，自动回到正式网页；
    改的是要重启才生效的项时用户在页面上点“现在重启”）；端口被占用（见上表）。
  - 文案里不再让用户“去改 settings.yaml / .env”：模型、推送、密钥、持仓都在“盯盘设置”（网页）里改；只有设置页（含修复页）打不开时，原生兜底页才提示去配置文件夹手改。
- **菜单栏图标**（MenuBarExtra）：状态、最后一次心跳；打开主窗口（⌘0）、盯盘设置…（⌘⇧,）、在浏览器中打开；启动 / 停止 / 重启盯盘；打开数据文件夹、配置文件夹、日志；
  安装命令行工具；检查更新；设置…（⌘,，app 自己的设置窗口）；退出（只退出界面，盯盘照常）/ 停止盯盘并退出。应用菜单里另有“检查更新…”“盯盘设置…”（⌘⇧,）。
- **首次设置**（HOME 未初始化时自动出现的欢迎页，原生）：说明数据放在哪、可以换位置；两张卡：
  “新建”调用 `tsen init`（生成示例配置），之后 appinfo 的 `setup` 是 `pending`，窗口自动进设置模式网页的首次向导（股票、大模型、推送……，最后一步“检查并启动”）；
  “从已有的 tickersentinel 文件夹导入”调用 `tsen migrate --from`（`setup` 是 `done`），之后窗口装一次设置模式网页的 `/setup#finish`（直接到“检查并启动”，跳过前面几步）。
- **设置窗口**（app 自己的设置，⌘,）：“通用”页顶部一行说明“模型、推送、密钥、持仓都在‘盯盘设置’里改”+［打开盯盘设置…］；语言（另写 app 自己的 `AppleLanguages`，系统提供的菜单、系统对话框的按钮、网页右键菜单在下次打开 app 时跟着换；跟随系统时删掉这个键，
  “跟随系统”读全局的首选语言）；数据文件夹（显示、更换、在 Finder 中显示；更换要先停服务；选到“文稿”“桌面”“下载”、iCloud 云盘、`~/Library/CloudStorage`、
  `/Volumes/` 下时提醒：launchd 拉起的服务读写这些受 TCC 保护的位置要单独授权，临时签名每次更新都要重新授权，建议用默认位置；换了文件夹，装过的命令行工具跟着重写）；盯盘时防止空闲睡眠；登录时打开窗口（`SMAppService.mainApp`，
  临时签名下可能失败，失败就说明原因、不崩）；高级：Python 路径、内核版本 / 外壳版本、LaunchAgent label。
- **安装命令行工具**：在 `~/.local/bin/tsen` 写一个小脚本（不是软链接：app 挪了位置每次启动重写），里面先 unset 终端带来的 `PYTHONPATH`、`PYTHONHOME`、
  `PYTHONSTARTUP`、`PYTHONUSERBASE`、`VIRTUAL_ENV` 和除 HOME 外的 `TICKERSENTINEL_*`，`export TICKERSENTINEL_HOME=…` 和 §4.1 那几个固定变量
  （含 `PYTHONNOUSERSITE`、`PYTHONSAFEPATH`），再 `exec <app 里的 python3> -m tickersentinel "$@"`；研究项目照样用 `tsen export`。已有同名文件且不是我们写的就不覆盖。
- **检查更新**：查 GitHub `repos/fengchaoya/tickersentinel/releases/latest`，比版本号，有新版就提示（先“停止盯盘并退出”，再用新 DMG 里的 app 替换、打开、启动盯盘）
  并打开 Releases 页面。不自动下载。
  外壳的版本取 Info.plist 的 `TSKernelVersion`（build.py 写的完整版本；`CFBundleShortVersionString` 只能是点分数字，0.3.0rc1 会被截成 0.3.0），
  PEP 440 的 a / b / rc 后缀按预发布比较（0.3.0rc1 < 0.3.0）。
- 外壳的无界面子命令（给测试和脚本用）：`TickerSentinel --cli <status|start|stop|restart|init|appinfo|service-plist|install-cli> [--home DIR]`，
  appinfo / status 输出 JSON（appinfo 另加 `shell` 段：外壳版本、python、label、plist 路径），service-plist 输出要写的 plist，其余一行说明。
  退出码：status 0 = 运行中、3 = 没在运行（含未初始化、配置有错、启动中）、1 = 查不出来（内核不可用）；其余命令 0 成功、1 失败；参数错、
  `TSEN_LAUNCHD_LABEL` 不合法 = 2（设了但不合法就拒绝运行，绝不悄悄退回正式 label）。`install-cli` 的目录可用环境变量 `TSEN_CLI_DIR` 换掉（测试用）。
  `--home` 只管这一次，不写进设置；带 `--home` 打开界面时也不重写已装的命令行工具；用正式 label 时不许启动 / 停止 / 重启服务（§4.1）。
  status 的 JSON 另有 `service_home`（服务在别的数据文件夹时）、`config_warning`（服务在跑但配置读不通时）、`service_outdated`（服务还在跑旧版本时），`web` 段另有 `home`、`pid`、`version`。

### 4.3 工程约束

- `swift-tools-version:5.9`、Swift 语言模式 5；`platforms: [.macOS(.v14)]`。不依赖任何第三方 Swift 包。下限是 Swift 6.0（Xcode 16.0）：
  GitHub 的 macos-15 runner 默认 Xcode 16.4（Swift 6.1），镜像里还有 16.0–16.3 和 26.x（2026-11 的镜像说明）；本机是命令行工具 Swift 6.4。
  所以不用 6.1 起才有的写法（参数列表 / 元组末尾的逗号、`nonisolated` 用在类型上、隔离的协议一致性……），macOS 15+ 的 API 一律 `if #available`；
  CI（macos.yml）在默认 Xcode 和 16.0 上各编、测一遍。
- 测试用 Swift Testing（`import Testing`），本机命令行工具里没有 XCTest。
- 纯逻辑放 `TickerSentinelCore`（不 import AppKit / SwiftUI），外壳 target 只做界面和系统调用。

## 5. 打包（`packaging/macos/build.py`，只用标准库，`python3 packaging/macos/build.py [--clean] [--dmg] [--smoke]`；全部选项见 packaging/README.md）

1. 从 `src/tickersentinel/__init__.py` 读版本（§1）；`swift build -c release --arch arm64`（在 packaging/macos 下）。
2. 组装 `dist/app.noindex/TickerSentinel.app`：二进制、Info.plist（填版本）、图标（图标由脚本画出来：`make_icon.swift` 画 1024 图 → `sips` 缩放 → `iconutil`）。
3. 内核 wheel：把源码拷到 `.build-app/wheel-src/` 再 `uv build --wheel`（工作区不留 build/、egg-info），核对版本、`example_config/`、网页模板都在。
4. Python 运行时：`uv python install 3.12` 拿到 uv 管理的 python-build-standalone（`uv python find --managed-python --no-project 3.12`，不加时会返回开发 .venv 的 python），
   整个目录拷进 `Resources/python`；去掉 `EXTERNALLY-MANAGED`；`uv pip install --python <它> --link-mode copy -r requirements.lock`，再 `--no-deps` 装内核 wheel、
   `uv pip check`；入口脚本（bin/tsen 等）改成按自身位置找 python3（uv 写的是构建机的绝对路径）。删掉用不到的（libpython 动态库、测试目录、tkinter / idle、
   头文件、pip 等，60.7 MB），再 `compileall --invalidation-mode unchecked-hash`（运行时不按 mtime 校验、不往 app 里写 .pyc）。
5. 临时签名：每个 Mach-O（.so / .dylib / 可执行文件）`codesign --force --sign -`，最后整个 .app 再签一次；`codesign --verify --deep --strict` 通过。
6. 冒烟检查（build.py 自带 `--smoke`）：用临时 HOME 跑 app 里的 python：`-m tickersentinel.appinfo`、`-m tickersentinel init`、`-m tickersentinel scope`
   （不用 `check`：它要联网），导入网页和常驻运行要的模块、核对包元数据的版本；再把 app 挪到带空格的路径跑一遍，最后确认运行时没往 app 里写东西（签名仍完好）。
   环境和外壳调内核时一样（不另外清理），假 HOME 的用户 site-packages 和工作目录里各放一个一导入就抛错的假包。
7. 第 2–6 步都在 `.build-app/stage/` 里做，全部通过才换进 `dist/`（中途失败不留半成品）；之后 `--dmg`：`hdiutil create`（偶发 “Resource busy” 时重试，最多 5 次），
   里面是 app 和一个指向 /Applications 的快捷方式，校验通过后才换成 `dist/TickerSentinel-<版本>-arm64.dmg`（失败时同名的旧 DMG 也删掉）。

`requirements.lock` 用 `uv pip compile` 生成，并用作者开发环境的版本作约束（yfinance 1.7.0、pandas 3.0、numpy 2.5、FastAPI 0.162、lark-oapi 1.7.5……），
带 `[web,feishu]`（`build.py --update-lock`）。升级依赖 = 重新生成 lock，跑一遍测试和 `--smoke`。
实测（0.2.0，2026-12-12）：app 约 247 MB、DMG 约 89 MB；有缓存时不带选项约 20 秒，`--smoke` 另加约 10 秒，`--dmg` 另加 40 多秒（`--dmg --smoke` 合计约 75 秒），
首次 release 编译外壳另加约 30 秒。`tests/test_requirements_lock.py` 核对 requirements.lock 满足 pyproject 的主依赖和 web、feishu 两个 extra。

## 6. 发布（release.yml）

推 `v*` 标签或手动触发 → `macos-15`（arm64）→ 核对标签去掉 `v` 后 == `__version__`（用 build.py 的 `read_version`，不等就失败）→ setup-uv
→ `python3 packaging/macos/build.py --clean --dmg --smoke` → 算 `.sha256` → 上传 DMG 和校验和作构件 → 是标签时 `gh release create --verify-tag --generate-notes`
（标题 `TickerSentinel <版本>`，正文是中英文的安装要点：拖进“应用程序”、首次打开被拦时到“隐私与安全性”点“仍要打开”；a / b / rc 版本标成预发布；
同一标签重跑时只换附件）。`permissions: contents: write`。手动触发只打包、上传构件，不建 Release。发布由作者自己推 main 和标签（Claude 不推、不打标签）。

## 7. 测试与安全

- 内核的新功能都有离线测试（tests/test_paths.py、test_init_migrate.py……）。
- Swift：`swift test`（Core 的纯逻辑：appinfo 解析、plist 内容、版本比较、状态归纳、安装位置与隔离属性的判断、文案表完整）。本机的命令沙盒会间歇性挡住
  Swift Testing 的宏插件（“plugin for module 'TestingMacros' not found”），不是代码问题，关掉沙盒重跑。CI 见 §1 的 macos.yml。
- 端到端（本机手工 / 脚本，不进 CI）：用临时 HOME、测试 label、换一个网页端口，`--cli init` → `--cli start` → 等 `/api/status` → `--cli restart` → `--cli stop`，
  每次都清理 LaunchAgent。用打好的 app 时不设 `TSEN_PYTHON` / `PYTHONPATH`（只用 app 里的 python）；`open` 打开界面时环境变量要用
  `open -n --env TSEN_LAUNCHD_LABEL=… <app> --args --home <临时 HOME>` 传（LaunchServices 不继承终端的环境）。界面按 bundle id 在 `~/Library`
  下建 Preferences、WebKit、Caches、HTTPStorages，测完删掉（原来就有的不删）；结束时 `launchctl list | grep -i tickersentinel` 应为空。**测试用的 HOME 只放示例配置、空白 .env**（不连飞书、不推送）；绝不碰正式 label 和作者的数据。
- 网页仍只听回环地址、带 token；每个响应（含被拒的 400 / 403）带 `X-Frame-Options: DENY` 和 `Content-Security-Policy: frame-ancestors 'none'`
  （不能被别的网站用 iframe 嵌入）；外壳不放宽任何一条，JS 桥只收窗口里现在那个本机端口的主框架消息（§4.1）。
- 设置界面（决策 26）在测试 app 上人工走过一遍（2026-12-13，临时数据目录 + 测试 label，正式服务全程在跑、没碰）：init → 端口 8765 被占 → `/settings#advanced` 改端口
  → 自动进向导 → 加 MU → 启动盯盘 → 总览；菜单“盯盘设置…”；页面横幅“现在重启”；停止；配置写坏 → 修复页。退出测试 app 用 `kill -TERM <测试 app 的 pid>`，
  不要用 `osascript … tell application id … to quit`：测试 app 和正式 app 是同一个 bundle id，会把正式 app 的界面也退掉（盯盘不受影响）。
