"""在项目文件夹（源码检出）里启动 tsen run / tsen web 时，app 的正式盯盘服务正在跑的保护（2026-12-12 正式运行迁进 app 之后）。

正式运行在 app 的数据目录（paths.production_home，由 launchd 托管）；项目文件夹只放代码，它的 data/ 停在迁移那天。在项目文件夹里
再跑一个 tsen run：用的是项目文件夹里的旧数据和配置（不是同一个库，runlock 拦不住），却连着同一个飞书会话——每条异动推两遍、
各归因一遍，网页端口也和 app 抢。所以：
- tsen run：拒绝（设 TICKERSENTINEL_ALLOW_SECOND_RUN=1 才放行，只给一行提醒）。
- tsen web：只提醒（不推送；端口上已经是 app 的网页时它只会打开那个网页，那是正式数据）。

只在“代码来自源码检出、又不是 git worktree”时检查（是不是 worktree 和 worktree.protect 用同一个判断 `worktree.main_checkout`：
子模块、没有 .git 的源码包都算项目文件夹）：worktree 有自己的保护（不连飞书、不碰正式数据，worktree.protect），
app 自带的 Python、uv tool（非 editable）安装的命令行版用的就是正式数据目录，同一个库由 runlock 管。判断“正式服务在跑”看正式数据目录
data/ 下的 *.run.lock，加上正式配置里 storage.sqlite_path 指的那个库的锁（改过库的位置时），有没有被持着（runlock.is_locked：
只读探测，不创建、不改写；正式服务正好同时启动时它的 single_instance 会重试 1 秒，撞不掉对方），不调 launchctl。
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

from tickersentinel import paths, runlock, worktree
from tickersentinel.config import Settings

ALLOW_ENV = "TICKERSENTINEL_ALLOW_SECOND_RUN"
GUARDED = ("run", "web")


class DuplicateRunError(RuntimeError):
    """app 的正式服务在跑，不在项目文件夹里再起一个 tsen run；cli.main 打印说明后退出。"""


def _configured_db(prod: Path) -> Path | None:
    """正式配置里写的主库位置（storage.sqlite_path；没写或读不出时 None）。只读：配置文件按正式数据目录 .env 里的
    TICKERSENTINEL_SETTINGS（不写进本进程的环境变量），没有时 config/settings.yaml；只解析 settings.yaml 本身（appinfo 的同一套），
    不做完整校验——正式配置写错了也不影响判断。"""
    try:
        from dotenv import dotenv_values

        from tickersentinel.appinfo import _raw_settings_fallback

        env_file = prod / ".env"
        value = (dotenv_values(env_file).get("TICKERSENTINEL_SETTINGS") or "").strip() if env_file.is_file() else ""
        cfg = Path(value).expanduser() if value else Path("config") / "settings.yaml"
        cfg = cfg if cfg.is_absolute() else prod / cfg
        return _raw_settings_fallback(cfg, prod)[1] if cfg.is_file() else None
    except Exception:  # 读不了 .env / 配置：只看 data/ 下的锁
        return None


def production_locks(prod: Path) -> list[Path]:
    """正式数据目录的 tsen run 可能持着的锁文件：data/*.run.lock，加上正式配置里的主库的锁（不在 data/ 下、或文件名改过时）。"""
    data = prod / "data"
    locks = sorted(data.glob("*.run.lock")) if data.is_dir() else []
    if (db := _configured_db(prod)) is not None:
        lock = runlock.lock_path(db)
        if not any(paths.same_path(lock, x) for x in locks):
            locks.append(lock)
    return locks


def running_production_lock(settings: Settings | None, *, production_home: Path | None = None,
                            db: Path | None = None) -> Path | None:
    """正式数据目录里被 tsen run 持着的锁文件；没有（服务没在跑）、或者那就是这个进程自己要用的库（同一个库交给 runlock）时 None。
    db：这个进程的主库（配置读不通的设置模式没有 Settings，按数据目录算）；不给时取 settings 的。"""
    prod = paths.production_home() if production_home is None else Path(production_home)
    if not prod.is_dir():
        return None
    own = runlock.lock_path(db if db is not None else settings.resolve_path(settings.storage.sqlite_path))  # type: ignore[union-attr]
    for lock in production_locks(prod):
        if paths.same_path(lock, own):
            continue
        if runlock.is_locked(lock):
            return lock
    return None


def _checkout_not_worktree(code_dir: Path) -> bool:
    """代码来自源码检出（src 布局），而且这份检出不是 git worktree（判断和 worktree.protect 一致）。"""
    root = paths.source_checkout(code_dir)
    return root is not None and worktree.main_checkout(root) is None


def check(settings: Settings, *, cmd: str, env: Mapping[str, str] | None = None, code_dir: Path = paths.CODE_DIR,
          production_home: Path | None = None) -> str | None:
    """tsen run 在项目文件夹里、正式服务在跑时抛 DuplicateRunError（ALLOW_ENV=1 时改成返回提醒）；tsen web 返回提醒；其余 None。"""
    if cmd not in GUARDED or not _checkout_not_worktree(code_dir):
        return None
    lock = running_production_lock(settings, production_home=production_home)
    if lock is None:
        return None
    env = os.environ if env is None else env
    prod = Path(production_home) if production_home is not None else paths.production_home()
    db = settings.resolve_path(settings.storage.sqlite_path)  # 这个进程要用的库
    if cmd == "web":
        return (f"⚠️ app 的盯盘服务正在运行（数据目录 {prod}）。这里的 tsen web 用的是 {db}，不是正式数据"
                f"（端口上已经是 app 的网页时只会打开它）。看正式数据请用 app 的窗口，或 app 装的命令行工具 tsen。")
    if env.get(ALLOW_ENV) == "1":
        return (f"⚠️ app 的盯盘服务正在运行（数据目录 {prod}），{ALLOW_ENV}=1：照样启动。"
                f"两个 tsen run 用不同的库，会各推一遍（飞书连着同一个会话时就是重复推送）、抢网页端口。")
    raise DuplicateRunError(
        f"app 的盯盘服务正在运行（数据目录 {prod}，锁文件 {lock} 被持着）。在项目文件夹里再跑 tsen run 用的是另一个库 {db}，"
        f"会往同一个飞书会话重复推送、抢网页端口，所以不启动。\n"
        f"  日常：用 app（窗口、菜单栏），终端里用 app 装的命令行工具 tsen。\n"
        f"  开发：在 git worktree 里用 tsen sandbox 拷一份快照再跑。\n"
        f"  确实要同时跑：设环境变量 {ALLOW_ENV}=1。")


def check_setup(db: Path, *, code_dir: Path = paths.CODE_DIR, production_home: Path | None = None) -> str | None:
    """tsen web --setup（设置模式）在项目文件夹里、正式服务又在跑时的提醒（同 tsen web：只提醒，不拒绝）；其余 None。"""
    if not _checkout_not_worktree(code_dir):
        return None
    if running_production_lock(None, production_home=production_home, db=db) is None:
        return None
    prod = Path(production_home) if production_home is not None else paths.production_home()
    return (f"⚠️ app 的盯盘服务正在运行（数据目录 {prod}）。这里的设置模式改的是 {db.parent.parent} 的配置，不是正式数据；"
            f"改正式设置请用 app 的窗口。")
