"""数据目录（HOME）在哪里：配置、密钥、数据库、日志都放在 HOME 下（docs/macos-app.md §2.2、§2.3）。

优先级：
1. 环境变量 TICKERSENTINEL_HOME（macOS app 一律显式传；测试、脚本也可以用）；
2. 加载的代码在一份源码检出里（<检出>/pyproject.toml 和 <检出>/src/tickersentinel/ 都在）→ 那份检出（开发时的行为不变）；
3. 否则（wheel 安装：app 里自带的 Python、uv tool install）→ 平台默认目录（`app_home_default`）。

HOME 下的样子和源码检出的根目录一样：.env、config/、data/、logs/，内核不用区分。
这个模块只用标准库：`python -m tickersentinel.appinfo` 要在 1 秒内答完，不能拖进 pandas 之类。
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from pathlib import Path

HOME_ENV = "TICKERSENTINEL_HOME"
LOG_FILE_ENV = "TICKERSENTINEL_LOG_FILE"
APP_DIR_NAME = "TickerSentinel"  # macOS / Windows 的目录名
XDG_DIR_NAME = "tickersentinel"  # Linux 的目录名（XDG 习惯小写）
EXAMPLE_DIR_NAME = "example_config"  # 打 wheel 时 setup.py 把根目录 config/ 和 .env.example 拷成包里的这个目录
EXAMPLE_ENV_NAME = "env.example"  # 包里的 .env 模板（点开头的文件名打包时容易被漏掉）
LOG_FILE_NAME = "tsen.log"
# macOS app 的正式 LaunchAgent label（和 packaging/macos 的 LaunchAgent.defaultLabel 一致）；内核只读它的 plist，从不启动 / 停止服务
LAUNCHD_LABEL = "io.github.fengchaoya.tickersentinel.monitor"
MAIN_DB = Path("data") / "tickersentinel.sqlite3"  # 数据目录下的主库（settings.yaml 的 storage.sqlite_path 默认值）

CODE_DIR = Path(__file__).resolve().parent  # 加载的代码：<检出>/src/tickersentinel/ 或 site-packages/tickersentinel/


def source_checkout(code_dir: Path = CODE_DIR) -> Path | None:
    """加载的代码在一份源码检出里时返回检出的根目录（src 布局：<检出>/src/tickersentinel/），否则 None。"""
    if code_dir.parent.name != "src":
        return None
    root = code_dir.parent.parent
    if (root / "pyproject.toml").is_file() and (root / "src" / "tickersentinel").is_dir():
        return root
    return None


def is_source_checkout(code_dir: Path = CODE_DIR) -> bool:
    return source_checkout(code_dir) is not None


def app_home_default(*, platform: str | None = None, env: Mapping[str, str] | None = None,
                     user_home: Path | None = None) -> Path:
    """平台默认的数据目录：macOS ~/Library/Application Support/TickerSentinel；Linux $XDG_DATA_HOME/tickersentinel
    （默认 ~/.local/share/tickersentinel）；Windows %APPDATA%\\TickerSentinel。参数只给测试用。"""
    platform = sys.platform if platform is None else platform
    env = os.environ if env is None else env
    user_home = Path.home() if user_home is None else user_home
    if platform == "darwin":
        return user_home / "Library" / "Application Support" / APP_DIR_NAME
    if platform.startswith("win"):
        appdata = env.get("APPDATA")
        return (Path(appdata) if appdata else user_home / "AppData" / "Roaming") / APP_DIR_NAME
    xdg = env.get("XDG_DATA_HOME")
    base = Path(xdg) if xdg and Path(xdg).is_absolute() else user_home / ".local" / "share"  # XDG 规定相对路径无效
    return base / XDG_DIR_NAME


def launchd_plist_path(label: str = LAUNCHD_LABEL, *, user_home: Path | None = None) -> Path:
    """macOS app 托管盯盘服务的 LaunchAgent plist：~/Library/LaunchAgents/<label>.plist（和 Swift 外壳的 LaunchAgent.plistURL 一致）。
    只算路径、不读。user_home 只给测试用。"""
    user_home = Path.home() if user_home is None else user_home
    return user_home / "Library" / "LaunchAgents" / f"{label}.plist"


def production_home(*, plist: Path | None = None, app_home: Path | None = None) -> Path:
    """正式运行的数据目录（只读判断，不写任何东西）：正式 LaunchAgent 的 plist 存在、EnvironmentVariables.TICKERSENTINEL_HOME
    是一个存在的目录（绝对路径）时用它——作者在 app 里换过数据文件夹也跟得上；否则（没装服务、plist 坏了、没有这个键、
    目录不存在）用 app_home（默认平台默认目录 `app_home_default`）。plist / app_home 给测试注入用。"""
    import plistlib  # 只在这里用到：appinfo 不调它，不拖慢 import

    plist = launchd_plist_path() if plist is None else Path(plist)
    fallback = app_home_default() if app_home is None else Path(app_home)
    try:
        with plist.open("rb") as f:
            data = plistlib.load(f)
    except Exception:  # 没有、读不了、格式坏了（plistlib 抛 InvalidFileException / ValueError / ExpatError……）
        return fallback
    envs = data.get("EnvironmentVariables") if isinstance(data, dict) else None
    value = envs.get(HOME_ENV) if isinstance(envs, dict) else None
    if not isinstance(value, str) or not value.strip():
        return fallback
    home = Path(value.strip()).expanduser()
    try:
        ok = home.is_absolute() and home.is_dir()
    except OSError:
        ok = False
    return home if ok else fallback


def resolve_home(*, env: Mapping[str, str] | None = None, code_dir: Path = CODE_DIR) -> Path:
    """按上面的优先级算 HOME。环境变量里的相对路径按当前目录算（和以前一样）。"""
    env = os.environ if env is None else env
    if value := env.get(HOME_ENV):
        return Path(value).expanduser().absolute()
    if (root := source_checkout(code_dir)) is not None:
        return root
    return app_home_default(env=env)


HOME = resolve_home()  # 进程启动时算一次；config.PROJECT_ROOT 就是它


def _existing_ancestor(path: Path) -> tuple[Path, tuple[str, ...]]:
    """path 自己或最近一个存在的上级目录，以及从它往下还不存在的那几级名字。"""
    tail: list[str] = []
    p = path
    while not p.exists() and p != p.parent:
        tail.append(p.name)
        p = p.parent
    return p, tuple(reversed(tail))


def is_within(path: Path | str, root: Path | str) -> bool:
    """path 是 root 本身或在 root 里面。按文件身份（st_dev, st_ino）比，不按路径字符串比：macOS 默认的 APFS 不区分大小写，
    `.../application support/tickersentinel`、`/System/Volumes/Data/Users/...`（firmlink）和原路径指向同一个目录，
    resolve() 不会把它们统一。path、root 都可以还不存在：从最近一个存在的上级比起，剩下的几级名字按不区分大小写比（宁可多拦）。"""
    p = Path(path).expanduser().resolve()
    anchor, root_tail = _existing_ancestor(Path(root).expanduser().resolve())
    for a in (p, *p.parents):
        try:
            same = a.exists() and os.path.samefile(a, anchor)
        except OSError:
            same = False
        if same:
            rest = p.relative_to(a).parts
            return len(rest) >= len(root_tail) and all(x.casefold() == y.casefold() for x, y in zip(rest, root_tail))
    return False


def same_path(a: Path | str, b: Path | str) -> bool:
    """a、b 指向同一个位置（同上，按文件身份比）。"""
    return is_within(a, b) and is_within(b, a)


def logs_dir(home: Path | None = None) -> Path:
    return (HOME if home is None else home) / "logs"


def log_file(home: Path | None = None) -> Path:
    """tsen run 的滚动日志的默认位置（macOS app 用 --log-file 显式传这个路径）。"""
    return logs_dir(home) / LOG_FILE_NAME


def example_config_dir(code_dir: Path = CODE_DIR) -> Path:
    """示例配置（settings.yaml、assets.yaml、themes/）：包里有（wheel 安装）就用包里的，否则用源码检出的 config/。"""
    packaged = code_dir / EXAMPLE_DIR_NAME
    if (packaged / "settings.yaml").is_file():
        return packaged
    if (root := source_checkout(code_dir)) is not None and (root / "config" / "settings.yaml").is_file():
        return root / "config"
    raise FileNotFoundError(f"找不到示例配置：包里没有 {packaged}，代码也不在源码检出里")


def example_env_file(code_dir: Path = CODE_DIR) -> Path:
    """.env 的模板：包里的 example_config/env.example，或源码检出的 .env.example。"""
    packaged = code_dir / EXAMPLE_DIR_NAME / EXAMPLE_ENV_NAME
    if packaged.is_file():
        return packaged
    if (root := source_checkout(code_dir)) is not None and (root / ".env.example").is_file():
        return root / ".env.example"
    raise FileNotFoundError(f"找不到 .env 模板：包里没有 {packaged}，代码也不在源码检出里")
