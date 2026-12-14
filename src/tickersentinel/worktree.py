"""在 git worktree（开发分支）里运行 tsen 时的保护。

正式运行在 macOS app 的数据目录（2026-12-12 起；默认 ~/Library/Application Support/TickerSentinel，app 里换过数据文件夹时以
正式 LaunchAgent plist 里的 TICKERSENTINEL_HOME 为准，`paths.production_home`）：launchd 托管的 tsen run 常驻、data/ 里是一直在积累的
正式库（alerts 是决策 7 的数据集）、飞书连着真实的会话、日历和表格。项目文件夹（主检出，“主目录”）只放代码，它的 data/ 停在
2026-12-12，只当备份。worktree 是开发用的沙盒，规则：
1. 运行的代码必须是当前目录这份检出自己的（`check_code_location`）。借用主仓库的 .venv 时，editable 安装指向主仓库的 src/，
   忘了加 PYTHONPATH=src 就会悄悄跑主目录的旧代码。
2. 不读写 app 的正式数据目录（平台默认目录和 plist 指出的那个都算，`protected_homes`），也不读写项目文件夹（以及别的 worktree）
   的数据和配置（`protect`、`check_target`）：要用真实数据，先 `tsen sandbox`（默认从 app 的数据目录拷，`sandbox_source`）把 .env、
   配置、data/ 拷一份进 worktree（数据库按快照拷贝），之后只动这份副本。
3. 默认不连飞书（`protect`）：推送改成只打印，日历 / 多维表格同步关掉，`tsen feishu …` 拒绝运行——否则开发分支会往真实的会话、
   日历和表格里写东西。确实要测飞书时加环境变量 TICKERSENTINEL_ALLOW_FEISHU=1。
只在 cli.main 里检查：测试、直接 import 包的脚本不受影响。在主目录运行时这里什么都不做。
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from tickersentinel import paths
from tickersentinel.config import Settings

CODE_ROOT = Path(__file__).resolve().parents[2]  # 加载的代码所在的检出（src 布局：<检出>/src/tickersentinel/）
ALLOW_FEISHU_ENV = "TICKERSENTINEL_ALLOW_FEISHU"
SANDBOX_ITEMS = (".env", "config.local", "data")  # tsen sandbox 从来源（app 的数据目录 / 项目文件夹 / --from）拷过来的东西（都不进 git）
# data/ 里不拷的子目录：scope_history / settings_history 的备份记录写的是来源目录里配置文件的绝对路径，拷过来后在 worktree 里
# tsen scope undo（或网页、飞书的撤销）会去还原来源目录的配置（2026-11-07 发现；ScopeEditor.undo 另有一道检查），
# 设置页会把来源目录的那次改动当成“最近一次”（SettingsEditor.undo 同样拒绝改别处的文件）
_SKIP_DIRS = ("scope_history", "settings_history")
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
    """按文件身份比（paths.is_within）：路径换个大小写、写成 /System/Volumes/Data/... 也认得出是同一个目录。"""
    return paths.is_within(path, root)


def check_code_location(cwd: Path, code_root: Path = CODE_ROOT) -> None:
    """当前目录在 tickersentinel 的某个检出里，加载的却是另一个检出的代码时拒绝运行。

    只管加载的代码本身在源码检出里（src 布局）的情况：wheel 安装的内核（app 自带的 Python、uv tool install）没有“忘了
    PYTHONPATH=src”这回事，app 把数据目录设成一份源码检出、在里面运行时也不该被拦。"""
    if not (code_root / "src" / "tickersentinel").is_dir():
        return  # 代码不在源码检出里（site-packages）
    root = checkout_root(cwd)
    if root is None or not (root / "src" / "tickersentinel").is_dir():
        return  # 不在本项目的检出里运行（例如在别的目录调用 tsen）：不管
    if not paths.same_path(root, code_root):
        raise WorktreeGuardError(
            f"当前目录属于 {root}，加载的却是 {code_root} 的代码。\n"
            f"在 worktree 里借用主仓库的 .venv 时，命令前要加 PYTHONPATH=src（或者给这个 worktree 建它自己的虚拟环境）；"
            f"要运行项目文件夹（主检出）的代码，请到项目文件夹下运行。")


def protected_homes(app_home: Path | None = None, *, plist: Path | None = None) -> list[Path]:
    """worktree 里不许读写的 app 数据目录：平台默认目录（app_home 给了就是它），加上正式 LaunchAgent plist 指出的正式数据目录
    （`paths.production_home`；和前者是同一个时只列一次）。参数给测试注入用。"""
    base = paths.app_home_default() if app_home is None else Path(app_home)
    prod = paths.production_home(plist=plist, app_home=base)
    return [base] if paths.same_path(prod, base) else [base, prod]


def _forbidden(items: list[Path], main: Path, code_root: Path,
               app_homes: list[Path]) -> tuple[list[Path], list[tuple[Path, Path]]]:
    """(在项目文件夹 / 别的 worktree 里的, [(在 app 数据目录里的, 是哪个数据目录)])。worktree 自己的目录不算
    （app 的数据文件夹设成项目文件夹时，worktree 也在它下面）。"""
    mine = [p for p in items if _inside(p, code_root)]
    in_main = [p for p in items if p not in mine and _inside(p, main)]
    in_app = []
    for p in items:
        if p in mine or p in in_main:
            continue
        home = next((h for h in app_homes if _inside(p, h)), None)
        if home is not None:
            in_app.append((p, home))
    return in_main, in_app


def _guard_message(code_root: Path, in_main: list[Path], in_app: list[tuple[Path, Path]], prod: Path | None) -> str:
    parts = []
    if in_main:
        parts.append("不能读写项目文件夹（主目录）或别的 worktree 的数据和配置：\n" + "\n".join(f"  {p}" for p in in_main) + "\n"
                     "要用真实数据，先在 worktree 里运行 `tsen sandbox`（默认从 app 的数据目录拷一份快照），"
                     "然后去掉 TICKERSENTINEL_HOME（以及指向主目录的 --config / TICKERSENTINEL_SETTINGS、配置里的绝对路径）。")
    for home in dict.fromkeys(h for _, h in in_app):  # 平台默认目录和 plist 指出的目录都撞上时各说一段
        how = ("`tsen sandbox`（默认就从这个目录拷）" if prod is not None and paths.same_path(home, prod)
               else f"`tsen sandbox --from \"{home}\"`")
        parts.append(f"不能读写 app 的正式数据目录（{home}）：\n" + "\n".join(f"  {p}" for p, h in in_app if h == home)
                     + f"\n要用 app 的数据，先在 worktree 里运行 {how} 拷一份副本，"
                     "然后去掉指向它的 TICKERSENTINEL_HOME / --home / --config。")
    return f"开发分支（worktree {code_root}）" + "\n".join(parts)


def check_target(target: Path, *, code_root: Path = CODE_ROOT, app_home: Path | None = None,
                 plist: Path | None = None) -> None:
    """代码来自 worktree 时，tsen init / migrate 要写入的数据目录不能是项目文件夹（别的 worktree）或 app 的正式数据目录。"""
    main = main_checkout(code_root)
    if main is None:
        return
    homes = protected_homes(app_home, plist=plist)
    in_main, in_app = _forbidden([Path(target)], main, code_root, homes)
    if in_main or in_app:
        raise WorktreeGuardError(_guard_message(code_root, in_main, in_app, homes[-1]))


def protect_paths(items: list[Path], *, code_root: Path = CODE_ROOT, app_home: Path | None = None,
                  plist: Path | None = None) -> None:
    """代码来自 worktree 时，这些路径（这次要读写的配置、数据）不能在项目文件夹 / 别的 worktree / app 的正式数据目录里。
    给配置读不通也要能起来的设置模式用（setup_server.py：还没有 Settings，按 config_paths() 和数据目录算路径）。"""
    main = main_checkout(code_root)
    if main is None:
        return
    homes = protected_homes(app_home, plist=plist)
    in_main, in_app = _forbidden([Path(p) for p in items], main, code_root, homes)
    if in_main or in_app:
        raise WorktreeGuardError(_guard_message(code_root, in_main, in_app, homes[-1]))


def feishu_block_reason(*, code_root: Path = CODE_ROOT, env: Mapping[str, str] | None = None) -> str | None:
    """网页上的飞书绑定 / 测试消息能不能连真实的飞书：代码来自 worktree、又没设 TICKERSENTINEL_ALLOW_FEISHU=1 时不能（返回原因）。"""
    if main_checkout(code_root) is None:
        return None
    env = os.environ if env is None else env
    if env.get(ALLOW_FEISHU_ENV) == "1":
        return None
    return f"开发分支（git worktree）里默认不连飞书：确实要测，设环境变量 {ALLOW_FEISHU_ENV}=1 再启动"


def protect(settings: Settings, *, cmd: str, code_root: Path = CODE_ROOT,
            env: Mapping[str, str] | None = None, app_home: Path | None = None,
            extra_paths: list[Path] | None = None, plist: Path | None = None) -> str | None:
    """代码来自 worktree 时：拒绝读写项目文件夹和 app 的正式数据目录（`protected_homes`）的数据和配置，并默认关掉飞书。
    extra_paths：配置以外这次还会写的文件（tsen run 的滚动日志：--log-file / TICKERSENTINEL_LOG_FILE）。
    返回一行说明（在主目录运行时返回 None）。"""
    main = main_checkout(code_root)
    if main is None:
        return None
    env = os.environ if env is None else env
    homes = protected_homes(app_home, plist=plist)
    in_main, in_app = _forbidden([*_settings_paths(settings), *(extra_paths or ())], main, code_root, homes)
    if in_main or in_app:
        raise WorktreeGuardError(_guard_message(code_root, in_main, in_app, homes[-1]))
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
    out = [settings.resolve_path(st.sqlite_path), settings.resolve_path(st.bars_path)]
    if settings.notify.console_log_path:
        out.append(settings.resolve_path(settings.notify.console_log_path))
    out.extend(Path(p) for p in getattr(settings, "_paths", None) or ())
    return out


# ───────── tsen sandbox：把正式数据（app 的数据目录；或项目文件夹、--from 指定的目录）拷一份进 worktree ─────────

SETTINGS_ENV = "TICKERSENTINEL_SETTINGS"
LOCAL_SETTINGS = "config.local/settings.yaml"
SOURCE_APP, SOURCE_CHECKOUT, SOURCE_FROM = "app", "checkout", "from"
_SOURCE_LABELS = {  # 来源种类 → (输出第一行的说明, 句子里怎么称呼它)
    SOURCE_APP: ("app 的数据目录（正式运行的那一份）", "app 的数据目录"),
    SOURCE_CHECKOUT: ("项目文件夹（主检出）", "项目文件夹"),
    SOURCE_FROM: ("--from 指定的目录", "源目录"),
}


@dataclass(frozen=True)
class SandboxSource:
    """tsen sandbox 这次从哪拷：kind 是 SOURCE_APP / SOURCE_CHECKOUT / SOURCE_FROM，notes 是要提示读者的话（每条一行）。"""

    kind: str
    path: Path
    notes: tuple[str, ...] = ()


def _mtime_text(db: Path) -> str:
    """主库（连同 -wal）最后修改的时间，本地时区。"""
    from datetime import datetime

    stamps = [f.stat().st_mtime for f in (db, db.with_name(db.name + "-wal")) if f.exists()]
    return datetime.fromtimestamp(max(stamps)).astimezone().strftime("%Y-%m-%d %H:%M %Z")


def sandbox_source(worktree: Path = CODE_ROOT, *, source: Path | None = None, main: Path | None = None,
                   app_home: Path | None = None, plist: Path | None = None) -> SandboxSource:
    """决定 tsen sandbox 从哪拷（只读判断）：
    1. source（--from）给了就是它；
    2. 否则正式运行的数据目录（`paths.production_home`：正式 LaunchAgent plist 的 TICKERSENTINEL_HOME，没有就是平台默认目录）
       里有主库 data/tickersentinel.sqlite3 时从它拷；项目文件夹里也有主库时提示那份已经不再更新、只当备份；
    3. 都不是时退回项目文件夹（main，默认 worktree 的主检出；以前的行为），并说明 app 的数据目录没有主库。
    main / app_home / plist 给测试注入用。"""
    if source is not None:
        return SandboxSource(SOURCE_FROM, Path(source).expanduser().resolve())
    main = main_checkout(worktree) if main is None else Path(main)
    if main is None:
        raise WorktreeGuardError(f"{worktree} 不是 git worktree：tsen sandbox 只在开发分支的 worktree 里用。")
    prod = paths.production_home(plist=plist, app_home=app_home)
    main_db = main / paths.MAIN_DB
    if (prod / paths.MAIN_DB).is_file():
        notes = []
        if main_db.is_file() and not paths.same_path(prod, main):
            notes.append(f"提示：项目文件夹 {main} 里的数据已经不再更新（主库最后修改于 {_mtime_text(main_db)}），只当备份；"
                         "这次以 app 的数据目录为准。")
        return SandboxSource(SOURCE_APP, prod.resolve(), tuple(notes))
    return SandboxSource(SOURCE_CHECKOUT, main.resolve(),
                         (f"app 的数据目录 {prod} 里没有主库（{paths.MAIN_DB}），从项目文件夹拷。",))


def make_sandbox(worktree: Path = CODE_ROOT, *, refresh: bool = False, source: Path | None = None,
                 app_home: Path | None = None, plist: Path | None = None) -> list[str]:
    """把来源（`sandbox_source`：--from 指定的目录 > 有主库的 app 数据目录 > 项目文件夹）的 .env、config.local/、data/ 拷进 worktree，
    返回每一项的说明（第一部分写明来源是哪一种、路径）。正式运行在 app 的数据目录（launchd 托管）；项目文件夹只放代码，
    它的 data/ 是 2026-12-12 以前的备份。

    数据库用 SQLite 的 backup 接口按快照拷贝（tsen run 正在写也能拿到一致的副本；源库开着时只读打开它，会更新源目录的 -shm，
    没开着时先拷到临时目录再快照，见 snapshot_sqlite）；
    -wal / -shm、推送日志、data/scope_history/ 和 settings_history/（记的是源目录的路径）不拷；副本里删掉 tsen run 的心跳。
    worktree 里已经有这些东西时，要 refresh=True 才覆盖。
    源目录不是源码检出（app 的数据目录：自己的配置就在 config/）且没有 config.local/ 时，把它的 config/ 拷成 worktree 的 config.local/
    （worktree 的 config/ 是仓库自带的示例，不能覆盖），并在副本 .env 里写 TICKERSENTINEL_SETTINGS=config.local/settings.yaml 指过去。
    app_home / plist 给测试注入用（见 sandbox_source）。
    """
    main = main_checkout(worktree)
    if main is None:
        raise WorktreeGuardError(f"{worktree} 不是 git worktree：tsen sandbox 只在开发分支的 worktree 里用"
                                 "（正式数据在 app 的数据目录，项目文件夹只放代码）。")
    picked = sandbox_source(worktree, source=source, main=main, app_home=app_home, plist=plist)
    src_root = picked.path
    if not src_root.is_dir():
        raise WorktreeGuardError(f"源目录不存在：{src_root}")
    if paths.same_path(src_root, worktree):
        raise WorktreeGuardError("源目录就是这个 worktree 自己。")
    config_as_local = (not (src_root / "config.local").exists() and (src_root / "config" / "settings.yaml").is_file()
                       and paths.source_checkout(src_root / "src" / "tickersentinel") is None)
    existing = [name for name in SANDBOX_ITEMS if (worktree / name).exists()]
    if existing and not refresh:
        raise WorktreeGuardError(
            f"worktree 里已经有 {'、'.join(existing)}。要用源目录（{src_root}）的最新数据重新拷一份（副本里的改动会丢掉），加 --refresh。")
    title, where = _SOURCE_LABELS[picked.kind]
    lines = [f"来源：{title} {src_root}", *(f"  {n}" for n in picked.notes), f"拷到 {worktree}："]
    for name in SANDBOX_ITEMS:
        src, dst = src_root / name, worktree / name
        if name == "config.local" and config_as_local:
            src = src_root / "config"
        if not src.exists():
            lines.append(f"  {name}：{where}没有，跳过")
            continue
        _remove(dst)
        if src.is_dir():
            n = _copy_tree(src, dst)
            label = f"{name}/（来自 config/）" if src.name == "config" else f"{name}/"
            lines.append(f"  {label}：{n} 个文件（数据库按快照拷贝）" if name == "data" else f"  {label}：{n} 个文件")
        else:
            copy_file(src, dst)
            lines.append(f"  {name}：已拷贝")
    if config_as_local:
        _set_env_line(worktree / ".env", SETTINGS_ENV, LOCAL_SETTINGS)
        lines.append(f"  .env：写入 {SETTINGS_ENV}={LOCAL_SETTINGS}（源目录的配置在 config/，副本放在 config.local/）")
    lines.append("之后在这个 worktree 里运行 tsen 只会用这份副本（命令前加 PYTHONPATH=src，不要加 TICKERSENTINEL_HOME）；"
                 f"推送只打印，飞书同步关闭。副本是一次性的，不会、也不要合并回{' ' if where[0].isascii() else ''}{where}"
                 + ("（正式数据由 launchd 托管的 tsen run 自己采集）。" if picked.kind == SOURCE_APP else "。")
                 + "要用最新数据时加 --refresh 重拷。")
    return lines


def _set_env_line(env_file: Path, key: str, value: str) -> None:
    """在 .env 里把 key 设成 value：已有这一行就替换，没有就加在末尾（文件不存在就新建）。
    走 secrets_store 的写入：原子写、权限 600、保留其余行；key 不在设置界面认的键里，用 extra_keys 放行。"""
    from tickersentinel.secrets_store import EnvFile

    EnvFile(env_file).update({key: value}, extra_keys=(key,))


def _remove(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def copy_file(src: Path, dst: Path) -> None:
    """shutil.copy2，并保证副本自己可写：源目录只读（备份盘、chmod a-w 过）时 copy2 连权限一起拷，
    搬过来的配置就成了只读的，之后 /scope、网页灵敏度页写不回去。"""
    shutil.copy2(src, dst)
    mode = dst.stat().st_mode
    if not mode & stat.S_IWUSR:
        dst.chmod(stat.S_IMODE(mode) | stat.S_IWUSR)


def _copy_tree(src: Path, dst: Path, *, skip_existing: bool = False, skipped: list[Path] | None = None) -> int:
    """把 src 拷成 dst，返回拷了几个文件。skip_existing=True 时目标已有的文件不动（记进 skipped），tsen migrate 用。"""
    dst.mkdir(parents=True, exist_ok=True)
    count = 0
    for item in sorted(src.iterdir()):
        target = dst / item.name
        if item.is_symlink():
            continue  # 不跟着链接走出源目录
        if item.is_dir():
            if item.name in _SKIP_DIRS or item.name == "__pycache__":
                continue
            count += _copy_tree(item, target, skip_existing=skip_existing, skipped=skipped)
        elif (item.name.endswith(_SKIP_SUFFIXES) or item.name.endswith(".run.lock") or item.name == ".DS_Store"
              or ".sqlite3.tmp-" in item.name):  # snapshot_sqlite 没来得及删的临时文件
            continue
        elif skip_existing and (target.exists() or target.is_symlink()):
            if skipped is not None:
                skipped.append(target)
        elif item.suffix == ".sqlite3":
            snapshot_sqlite(item, target)
            count += 1
        else:
            copy_file(item, target)
            count += 1
    return count


def snapshot_sqlite(src: Path, dst: Path) -> None:
    """把库 src 按快照拷成 dst（包含还在 -wal 里、没写回主文件的内容），再删掉副本里 tsen run 的心跳。

    - 先写到同目录的临时文件，成功后才改名成 dst：中途出错（源库读不了、磁盘满）不会留下半截或 0 字节的 dst。
    - 源库旁边没有 -wal（没有进程开着它，例如 tsen run 已经停了）：把主文件拷到临时目录，在那里做快照，源目录一个字节都不动，
      源目录只读（Time Machine 快照、挂载的备份盘）也能拷。
    - 有 -wal（有进程开着它，或上次没正常关）：只读（mode=ro）直接打开源库做快照，SQLite 的锁保证快照一致（会更新源目录的 -shm）；
      打不开（源目录只读时 WAL 库要写 -shm）就把主文件和 -wal 一起拷到临时目录，在那里恢复后再做快照。
    """
    import tempfile

    dst = Path(dst)
    tmp = dst.with_name(f"{dst.name}.tmp-{os.getpid()}")
    _remove(tmp)
    try:
        wal = src.with_name(src.name + "-wal")
        if wal.exists():
            try:
                _backup(sqlite3.connect(f"{src.resolve().as_uri()}?mode=ro", uri=True), tmp)
            except sqlite3.Error:
                _remove(tmp)
                with tempfile.TemporaryDirectory(prefix="tsen-snapshot-") as d:
                    _backup_from_copy(src, Path(d), with_wal=True, out=tmp)
        else:
            with tempfile.TemporaryDirectory(prefix="tsen-snapshot-") as d:
                _backup_from_copy(src, Path(d), with_wal=False, out=tmp)
        os.replace(tmp, dst)
    except BaseException:
        _remove(tmp)
        raise


def _backup_from_copy(src: Path, workdir: Path, *, with_wal: bool, out: Path) -> None:
    """把 src（和它的 -wal）拷进 workdir，在拷贝上做快照写到 out。-shm 不拷：SQLite 会按 -wal 重建。"""
    copy = workdir / src.name
    shutil.copyfile(src, copy)
    if with_wal and (wal := src.with_name(src.name + "-wal")).exists():
        shutil.copyfile(wal, copy.with_name(copy.name + "-wal"))
    _backup(sqlite3.connect(copy), out)


def _backup(source: sqlite3.Connection, out: Path) -> None:
    """source 整库备份到 out（并删心跳），最后关掉两个连接。"""
    try:
        target = sqlite3.connect(out)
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
