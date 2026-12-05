"""在 git worktree（开发分支）里运行 tsen 时的保护。

主目录 = 正式运行的那一份：tsen run 常驻、data/ 里是一直在积累的正式库（alerts 是决策 7 的数据集）、飞书连着真实的会话、日历和表格。
worktree 是开发用的沙盒，规则：
1. 运行的代码必须是当前目录这份检出自己的（`check_code_location`）。借用主仓库的 .venv 时，editable 安装指向主仓库的 src/，
   忘了加 PYTHONPATH=src 就会悄悄跑主目录的旧代码。
2. 不读写主目录（以及别的 worktree）的数据和配置（`protect`）：要用真实数据，先 `tsen sandbox` 把主目录的 .env、config.local/、
   data/ 拷一份进 worktree（数据库按快照拷贝），之后只动这份副本。
3. 默认不连飞书（`protect`）：推送改成只打印，日历 / 多维表格同步关掉，`tsen feishu …` 拒绝运行——否则开发分支会往真实的会话、
   日历和表格里写东西。确实要测飞书时加环境变量 TICKERSENTINEL_ALLOW_FEISHU=1。
只在 cli.main 里检查：测试、直接 import 包的脚本不受影响。在主目录运行时这里什么都不做。
"""

from __future__ import annotations

import os
import shutil
import sqlite3
from collections.abc import Mapping
from pathlib import Path

from tickersentinel.config import Settings

CODE_ROOT = Path(__file__).resolve().parents[2]  # 加载的代码所在的检出（src 布局：<检出>/src/tickersentinel/）
ALLOW_FEISHU_ENV = "TICKERSENTINEL_ALLOW_FEISHU"
SANDBOX_ITEMS = (".env", "config.local", "data")  # tsen sandbox 从主目录拷过来的东西（都不进 git）
# data/ 里不拷的子目录：scope_history 的备份记录写的是主目录里配置文件的绝对路径，拷过来后在 worktree 里
# tsen scope undo（或网页、飞书的撤销）会去还原主目录的 config.local/（2026-11-07 发现；ScopeEditor.undo 另有一道检查）
_SKIP_DIRS = ("scope_history",)
HEARTBEAT_KEY = "runtime:heartbeat"  # 和 web/context.py 一致；副本里留着它，worktree 里的 tsen web 会以为 tsen run 在运行
_SKIP_SUFFIXES = ("-wal", "-shm", "-journal", ".log")  # 数据库的日志文件由快照代替；推送日志不拷


class WorktreeGuardError(RuntimeError):
    """worktree 里不允许这样运行；cli.main 打印说明后退出。"""


def checkout_root(path: Path) -> Path | None:
    """path 所在的 git 检出的根目录（最近一个含 .git 的上级目录；worktree 的 .git 是文件）。"""
    path = path.resolve()
    for p in (path, *path.parents):
        if (p / ".git").exists():
            return p
    return None


def main_checkout(root: Path) -> Path | None:
    """root 是 git worktree 时返回主目录（主检出的根目录），否则 None。

    worktree 的 .git 是一个文件：`gitdir: <主目录>/.git/worktrees/<名字>`；子模块的 .git 也是文件，但指向 .git/modules/，不算。
    """
    marker = root / ".git"
    if not marker.is_file():
        return None
    try:
        text = marker.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not text.startswith("gitdir:"):
        return None
    gitdir = Path(text[len("gitdir:"):].strip())
    if not gitdir.is_absolute():
        gitdir = root / gitdir
    gitdir = gitdir.resolve()
    common = gitdir / "commondir"  # git 写的：指向主仓库的 .git（相对 gitdir）
    if common.is_file():
        try:
            git_dir = (gitdir / common.read_text(encoding="utf-8").strip()).resolve()
        except OSError:
            git_dir = None
        if git_dir is not None and git_dir.name == ".git":
            return git_dir.parent
    if gitdir.parent.name == "worktrees" and gitdir.parent.parent.name == ".git":
        return gitdir.parent.parent.parent
    return None


def _inside(path: Path, root: Path) -> bool:
    return Path(path).resolve().is_relative_to(root.resolve())


def check_code_location(cwd: Path, code_root: Path = CODE_ROOT) -> None:
    """当前目录在 tickersentinel 的某个检出里，加载的却是另一个检出的代码时拒绝运行。"""
    root = checkout_root(cwd)
    if root is None or not (root / "src" / "tickersentinel").is_dir():
        return  # 不在本项目的检出里运行（例如在别的目录调用 tsen）：不管
    if root.resolve() != code_root.resolve():
        raise WorktreeGuardError(
            f"当前目录属于 {root}，加载的却是 {code_root} 的代码。\n"
            f"在 worktree 里借用主仓库的 .venv 时，命令前要加 PYTHONPATH=src（或者给这个 worktree 建它自己的虚拟环境）；"
            f"要运行主目录的代码，请到主目录下运行。")


def protect(settings: Settings, *, cmd: str, code_root: Path = CODE_ROOT,
            env: Mapping[str, str] | None = None) -> str | None:
    """代码来自 worktree 时：拒绝读写主目录的数据和配置，并默认关掉飞书。返回一行说明（在主目录运行时返回 None）。"""
    main = main_checkout(code_root)
    if main is None:
        return None
    env = os.environ if env is None else env
    bad = [p for p in _settings_paths(settings) if _inside(p, main) and not _inside(p, code_root)]
    if bad:
        listed = "\n".join(f"  {p}" for p in bad)
        raise WorktreeGuardError(
            f"开发分支（worktree {code_root}）不能读写主目录或别的 worktree 的数据和配置：\n{listed}\n"
            f"要用真实数据，先在 worktree 里运行 `tsen sandbox`，把主目录的 .env、config.local/、data/ 拷一份过来，"
            f"然后去掉 TICKERSENTINEL_HOME（以及指向主目录的 --config / TICKERSENTINEL_SETTINGS、配置里的绝对路径）。")
    if env.get(ALLOW_FEISHU_ENV) == "1":
        return (f"开发沙盒（worktree）：数据和配置都在 {code_root} 里；{ALLOW_FEISHU_ENV}=1，"
                f"飞书照常使用（会推送到真实的会话、写真实的日历和表格）")
    if cmd == "feishu":
        raise WorktreeGuardError(
            f"开发分支（worktree）里默认不连飞书：tsen feishu 会改动真实的会话、日历和表格。"
            f"确实要测，在命令前加 {ALLOW_FEISHU_ENV}=1。")
    # 记成覆盖（Settings.override）：tsen run 热更新重读配置时套上同样的覆盖，不会误报“settings.yaml 改了、要重启”
    settings.override("notify.provider", "console")
    settings.override("notify.feishu_sync.calendar", False)
    settings.override("notify.feishu_sync.bitable", False)
    return (f"开发沙盒（worktree）：数据和配置都在 {code_root} 里；推送只打印到终端，飞书同步已关闭"
            f"（{ALLOW_FEISHU_ENV}=1 可打开）")


def _settings_paths(settings: Settings) -> list[Path]:
    """这次运行会读写的文件：主库、分钟线库、推送日志（scope 的备份、候选在主库同一目录下），以及三处配置。"""
    st = settings.storage
    paths = [settings.resolve_path(st.sqlite_path), settings.resolve_path(st.bars_path)]
    if settings.notify.console_log_path:
        paths.append(settings.resolve_path(settings.notify.console_log_path))
    paths.extend(Path(p) for p in getattr(settings, "_paths", None) or ())
    return paths


# ───────── tsen sandbox：把主目录的数据拷一份进 worktree ─────────

def make_sandbox(worktree: Path = CODE_ROOT, *, refresh: bool = False) -> list[str]:
    """把主目录的 .env、config.local/、data/ 拷进 worktree，返回每一项的说明。

    数据库用 SQLite 的 backup 接口按快照拷贝（tsen run 正在写也能拿到一致的副本），只读打开主目录的库；
    -wal / -shm、推送日志、data/scope_history/（记的是主目录的路径）不拷；副本里删掉 tsen run 的心跳。worktree 里已经有这些东西时，要 refresh=True 才覆盖。
    """
    main = main_checkout(worktree)
    if main is None:
        raise WorktreeGuardError(f"{worktree} 不是 git worktree：tsen sandbox 只在开发分支的 worktree 里用（主目录本身就是正式数据）。")
    existing = [name for name in SANDBOX_ITEMS if (worktree / name).exists()]
    if existing and not refresh:
        raise WorktreeGuardError(
            f"worktree 里已经有 {'、'.join(existing)}。要用主目录的最新数据重新拷一份（副本里的改动会丢掉），加 --refresh。")
    lines = [f"从 {main} 拷到 {worktree}："]
    for name in SANDBOX_ITEMS:
        src, dst = main / name, worktree / name
        if not src.exists():
            lines.append(f"  {name}：主目录没有，跳过")
            continue
        _remove(dst)
        if src.is_dir():
            n = _copy_tree(src, dst)
            lines.append(f"  {name}/：{n} 个文件（数据库按快照拷贝）" if name == "data" else f"  {name}/：{n} 个文件")
        else:
            shutil.copy2(src, dst)
            lines.append(f"  {name}：已拷贝")
    lines.append("之后在这个 worktree 里运行 tsen 只会用这份副本（命令前加 PYTHONPATH=src，不要加 TICKERSENTINEL_HOME）；"
                 "推送只打印，飞书同步关闭。副本是一次性的，不会、也不要合并回主目录。")
    return lines


def _remove(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def _copy_tree(src: Path, dst: Path) -> int:
    dst.mkdir(parents=True, exist_ok=True)
    count = 0
    for item in sorted(src.iterdir()):
        target = dst / item.name
        if item.is_symlink():
            continue  # 不跟着链接走出主目录
        if item.is_dir():
            if item.name in _SKIP_DIRS:
                continue
            count += _copy_tree(item, target)
        elif item.name.endswith(_SKIP_SUFFIXES):
            continue
        elif item.suffix == ".sqlite3":
            snapshot_sqlite(item, target)
            count += 1
        else:
            shutil.copy2(item, target)
            count += 1
    return count


def snapshot_sqlite(src: Path, dst: Path) -> None:
    """只读打开 src，用 backup 接口拷成 dst（包含还在 -wal 里、没写回主文件的内容），再删掉副本里 tsen run 的心跳。"""
    source = sqlite3.connect(f"{src.resolve().as_uri()}?mode=ro", uri=True)
    try:
        target = sqlite3.connect(dst)
        try:
            source.backup(target)
            if _has_table(target, "kv"):
                target.execute("DELETE FROM kv WHERE key = ?", (HEARTBEAT_KEY,))
                target.commit()
        finally:
            target.close()
    finally:
        source.close()


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None
