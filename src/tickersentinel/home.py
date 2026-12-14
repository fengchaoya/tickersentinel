"""数据目录（HOME）的初始化和搬家：tsen init、tsen migrate（docs/macos-app.md §3.3、§3.4）。

- init：建 HOME 的目录结构；没有配置时从示例拷（paths.example_config_dir）；没有 .env 时从模板生成（权限 600）；data/、logs/。
  从不覆盖已有文件，可以重复运行。
- migrate：把一份旧的源码目录（或别的 HOME）的 .env、config.local/、config/、data/ 拷到 HOME。只读源目录；数据库用 SQLite 的 backup
  按快照拷（worktree.snapshot_sqlite：源库没开着时先拷到临时目录再快照，源目录只读也行、一个字节都不动），删掉心跳；
  不拷 data/scope_history/、settings_history/（记录里是旧目录的绝对路径，在新目录里撤销会去改旧目录）；
  目标已有主库时拒绝（--force 也不覆盖数据库）；源目录的 tsen run 还在跑（run.lock 被持着）时拒绝。
  目标本身是一份源码检出时，它的 config/ 是仓库自带的示例（受 git 跟踪、仓库是公开的）：源目录的配置放进 config.local/，
  并在目标 .env 里写 TICKERSENTINEL_SETTINGS=config.local/settings.yaml，从不改动目标的 config/。
"""

from __future__ import annotations

import filecmp
import os
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path

from tickersentinel import paths
from tickersentinel.runlock import is_locked
from tickersentinel.worktree import LOCAL_SETTINGS, SETTINGS_ENV, _copy_tree, _set_env_line, copy_file

ENV_FILE = ".env"
DB_NAME = "tickersentinel.sqlite3"
_IGNORE = ("__pycache__", ".DS_Store")


class HomeError(RuntimeError):
    """init / migrate 不能进行；cli 打印说明后以退出码 1 结束。"""


# ───────── tsen init ─────────

def init_home(home: Path, *, example_dir: Path | None = None, env_template: Path | None = None,
              mark_setup: bool = True) -> list[str]:
    """建好 HOME（可重复运行，从不覆盖已有文件），返回每一项做了什么。example_dir / env_template 只给测试用。
    mark_setup：这一次从示例拷出了 config/（settings.yaml）时写 data/setup.json（completed = false），外壳和网页据此进首次向导；
    tsen migrate 补齐目录结构时传 False（搬来的配置是现成的，即使目标的 config/ 从示例拷了一份没在用的）。"""
    home = Path(home).expanduser().absolute()
    example_dir = paths.example_config_dir() if example_dir is None else example_dir
    env_template = paths.example_env_file() if env_template is None else env_template
    if home.exists() and not home.is_dir():
        raise HomeError(f"{home} 已存在，但不是目录")
    lines = [f"数据目录：{home}"]
    home.mkdir(parents=True, exist_ok=True)

    config = home / "config"
    fresh_config = False
    if (config / "settings.yaml").is_file():
        lines.append("  config/：已有，保留")
    else:
        n = _copy_missing(example_dir, config)
        fresh_config = (config / "settings.yaml").is_file()
        lines.append(f"  config/：从示例配置拷了 {n} 个文件（{example_dir}）")

    env = home / ENV_FILE
    if env.exists():
        lines.append("  .env：已有，保留")
    else:
        _write_private(env, env_template.read_bytes())
        lines.append("  .env：从模板生成（权限 600；密钥填在这里）")

    for name in ("data", "logs"):
        d = home / name
        if d.is_dir():
            lines.append(f"  {name}/：已有")
        else:
            d.mkdir(parents=True, exist_ok=True)
            lines.append(f"  {name}/：已建")
    if fresh_config and mark_setup:
        from tickersentinel import setup_state

        if setup_state.mark_new(home):
            lines.append(f"  data/{setup_state.FILE_NAME}：记下“首次向导还没走完”（app 或 tsen web --setup 里走一遍）")
    return lines


def _copy_missing(src: Path, dst: Path) -> int:
    """把 src 下的 .yaml 拷到 dst（含 themes/ 子目录），目标已有的文件不动；返回拷了几个。"""
    dst.mkdir(parents=True, exist_ok=True)
    count = 0
    for item in sorted(src.iterdir()):
        if item.name in _IGNORE or item.is_symlink():
            continue
        target = dst / item.name
        if item.is_dir():
            count += _copy_missing(item, target)
        elif item.suffix in (".yaml", ".yml") and not target.exists():
            copy_file(item, target)  # app 包里的示例可能是只读的
            count += 1
    return count


def _write_private(path: Path, content: bytes) -> None:
    """新建一个只有自己能读写的文件（600）；已存在就报错（O_EXCL：不覆盖，也不和别的进程抢）。"""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, content)
    finally:
        os.close(fd)
    os.chmod(path, 0o600)  # umask 不会放宽 0o600，这里只是保险


# ───────── tsen migrate ─────────

def migrate_home(source: Path, home: Path, *, force: bool = False, example_dir: Path | None = None,
                 env_template: Path | None = None) -> list[str]:
    """把 source（旧的源码目录或别的 HOME）的 .env、config.local/、config/、data/ 拷到 home；最后补齐 home 的目录结构（init）。

    目标里已有、且和示例 / 模板不同（用户改过）的 .env、config/、config.local/ 默认跳过，force=True 时先改名成 <名字>.bak-<时刻> 再拷；
    和示例一模一样的（刚 tsen init 出来、没改过）直接换掉；和源目录的一模一样的（上次搬到一半）不用再拷。数据库任何时候都不覆盖。
    """
    source = Path(source).expanduser().resolve()
    home = Path(home).expanduser().absolute()
    example_dir = paths.example_config_dir() if example_dir is None else example_dir
    env_template = paths.example_env_file() if env_template is None else env_template
    if not source.is_dir():
        raise HomeError(f"源目录不存在：{source}")
    # 按文件身份比（paths.is_within）：同一个目录写成别的大小写、/System/Volumes/Data/... 也认得出来
    if paths.is_within(source, home):
        raise HomeError(f"源目录和数据目录是同一个（或源目录在数据目录里面）：{source} → {home}")
    if any(paths.is_within(home, source / name) for name in ("data", "config", "config.local")):
        raise HomeError(f"数据目录不能放在源目录的 data/、config/、config.local/ 里面：{home}")
    if (home / "data" / DB_NAME).exists():
        raise HomeError(f"数据目录里已经有主库 {home / 'data' / DB_NAME}：不覆盖（--force 也不覆盖）。"
                        f"确实要用源目录的数据替换，先手工把它挪走。")
    held = [p for p in sorted((source / "data").glob("*.run.lock")) if is_locked(p)] if (source / "data").is_dir() else []
    if held:
        raise HomeError(f"源目录的 tsen run 还在运行（{held[0]} 被持着）：先停掉它再搬，否则拷完之后它还会接着写旧目录。")

    target_checkout = _is_checkout(home)
    lines = [f"从 {source} 搬到 {home}（源目录只读，不改动）："]
    home.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")

    # .env
    placed: list[bool] = []  # 这次从源目录放进来的 .env / 配置（决定要不要把 init 留下的“向导没走完”标成已完成）
    src_env = source / ENV_FILE
    if src_env.is_file():
        msg, ok = _place(src_env, home / ENV_FILE, pristine=env_template, force=force, stamp=stamp)
        lines.append("  " + msg)
        placed.append(ok)
    else:
        lines.append("  .env：源目录没有，跳过")
    # config.local/（作者的私有配置，.env 的 TICKERSENTINEL_SETTINGS 指过去）
    if (source / "config.local").is_dir():
        msg, ok = _place(source / "config.local", home / "config.local", pristine=None, force=force, stamp=stamp)
        lines.append("  " + msg)
        placed.append(ok)
    # config/：和示例一模一样的不拷；源码检出里没在用的（.env 指向别处）是仓库自带的示例，不拷；其余（判断不了的）都拷
    src_cfg = source / "config"
    if src_cfg.is_dir():
        in_use = _settings_dir(source)
        if _same_tree(src_cfg, example_dir):
            lines.append("  config/：和示例配置一样，不拷")
        elif _is_checkout(source) and not paths.same_path(in_use, src_cfg):
            lines.append(f"  config/：源目录是源码检出，它的 config/ 是仓库自带的示例，不拷（用的配置在 {in_use}）")
        else:
            if _is_checkout(source):
                lines.append("  config/：源目录是源码检出，但它的 config/ 和示例不同（改过、正在用），照样拷")
            if target_checkout:  # 目标的 config/ 是仓库自带的示例：放进 config.local/，.env 指过去
                msg, ok = _place(src_cfg, home / "config.local", pristine=None, force=force, stamp=stamp)
                placed.append(ok)
                lines.append("  " + msg.replace("config.local/", "config.local/（来自 config/）", 1))
                if ok:
                    _set_env_line(home / ENV_FILE, SETTINGS_ENV, LOCAL_SETTINGS)
                    lines.append(f"  .env：写入 {SETTINGS_ENV}={LOCAL_SETTINGS}（数据目录是源码检出，它的 config/ 是仓库示例，不动）")
            else:
                msg, ok = _place(src_cfg, home / "config", pristine=example_dir, force=force, stamp=stamp)
                lines.append("  " + msg)
                placed.append(ok)
    # data/：数据库按快照拷（删心跳），scope_history/、settings_history/、日志、锁文件不拷；目标已有的文件不动
    if (source / "data").is_dir():
        skipped: list[Path] = []
        try:
            n = _copy_tree(source / "data", home / "data", skip_existing=True, skipped=skipped)
        except sqlite3.Error as e:  # 源库坏了、磁盘满……：snapshot_sqlite 不会在目标留下半截的库，修好后可以重跑
            raise HomeError(f"拷数据库失败（{e}）。目标里没有留下这个库，查明原因后可以重新运行 tsen migrate"
                            f"（已经拷过去的 .env、配置不会重复拷）。") from None
        lines.append(f"  data/：{n} 个文件（数据库按快照拷贝；scope_history/、settings_history/ 不拷）")
        if skipped:
            lines.append(f"    目标已有、没有覆盖：{'、'.join(str(p.relative_to(home)) for p in skipped)}")
    else:
        lines.append("  data/：源目录没有，跳过")

    if (home / ENV_FILE).exists():
        os.chmod(home / ENV_FILE, 0o600)
    lines.extend(_absolute_path_warnings(source, home))
    lines.append("补齐目录结构：")
    lines.extend("  " + line for line in init_home(home, example_dir=example_dir, env_template=env_template,
                                                         mark_setup=False)[1:])
    # 先 tsen init、再 migrate 到同一个目录：init 留下的 data/setup.json 还写着“向导没走完”，搬来的老用户不该再被推进首次向导
    from tickersentinel import setup_state

    # 只有现在生效的那份配置（目标 .env 的 TICKERSENTINEL_SETTINGS 指的那一处）确实是源目录在用的那份时才算：
    # .env 换过来了、config/ 却因为向导改过而跳过（或者反过来），生效的还是向导改了一半的示例，不能标成已完成（2026-12-13 复查）
    if any(placed) and setup_state.status(home) == "pending" and setup_state.status(source) == "done":
        in_use = _settings_dir(home)
        if _same_tree(in_use, _settings_dir(source)):
            setup_state.write(home, completed=True)
            lines.append(f"  data/{setup_state.FILE_NAME}：配置是搬来的，首次向导记为已完成")
        else:
            lines.append(f"  data/{setup_state.FILE_NAME}：现在生效的配置（{in_use}）不是源目录在用的那份"
                         f"（有的没搬进来），首次向导仍记为没走完；加 --force 重新搬，或在向导里接着设置")
    return lines


def _is_checkout(root: Path) -> bool:
    """root 是一份 tickersentinel 的源码检出（根目录有 pyproject.toml 和 src/tickersentinel/）。"""
    return paths.source_checkout(root / "src" / "tickersentinel") is not None


def _settings_dir(root: Path) -> Path:
    """root 用的是哪一处配置：.env 里 TICKERSENTINEL_SETTINGS 所在的目录（相对路径按 root 算），没写就是 root/config。"""
    from dotenv import dotenv_values

    value = None
    if (root / ENV_FILE).is_file():
        try:
            value = dotenv_values(root / ENV_FILE).get(SETTINGS_ENV)
        except (OSError, UnicodeDecodeError):
            value = None
    if not value:
        return root / "config"
    p = Path(value).expanduser()
    return (p if p.is_absolute() else root / p).parent


def _place(src: Path, dst: Path, *, pristine: Path | None, force: bool, stamp: str) -> tuple[str, bool]:
    """把文件 / 目录 src 拷成 dst，返回 (说明, 拷了没有)。dst 已有时：和 src 一样就不用再拷；和 pristine（示例 / 模板）一样就直接换掉；
    否则 force 时改名备份再拷，不 force 就跳过。dst 就是 pristine 本身（数据目录是源码检出、示例就在它的 config/）时从不动它。"""
    name = dst.name + ("/" if src.is_dir() else "")
    note = ""
    if dst.exists() or dst.is_symlink():
        if pristine is not None and pristine.exists() and paths.same_path(dst, pristine):
            return f"{name}：就是示例配置本身（受 git 跟踪），不动", False
        if _same_tree(src, dst) if src.is_dir() else _same_file(src, dst):
            return f"{name}：数据目录里已有、和源目录的一样，不用再拷", True
        same = pristine is not None and (_same_tree(dst, pristine) if dst.is_dir() else _same_file(dst, pristine))
        if same:
            _remove(dst)
            note = "（替换了刚初始化的示例）"
        elif force:
            backup = dst.with_name(f"{dst.name}.bak-{stamp}")
            dst.rename(backup)
            note = f"（原有的改名为 {backup.name}）"
        else:
            return f"{name}：数据目录里已有、而且改过，跳过（加 --force 会把它改名备份后再拷）", False
    if src.is_dir():
        n = _copy_tree(src, dst)
        return f"{name}：{n} 个文件{note}", True
    copy_file(src, dst)
    return f"{name}：已拷贝{note}", True


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


def _same_file(a: Path, b: Path) -> bool:
    return a.is_file() and b.is_file() and filecmp.cmp(a, b, shallow=False)


def _files(root: Path) -> dict[str, Path]:
    return {str(p.relative_to(root)): p for p in root.rglob("*")
            if p.is_file() and not any(part in _IGNORE for part in p.relative_to(root).parts)}


def _same_tree(a: Path, b: Path) -> bool:
    """两个目录里的文件（不看 __pycache__、.DS_Store）一一相同。b 是包里的示例时，它多出来的 env.example 不算。"""
    if not (a.is_dir() and b.is_dir()):
        return False
    fa, fb = _files(a), _files(b)
    fb.pop(paths.EXAMPLE_ENV_NAME, None)
    fa.pop(paths.EXAMPLE_ENV_NAME, None)
    return fa.keys() == fb.keys() and all(filecmp.cmp(fa[k], fb[k], shallow=False) for k in fa)


def _absolute_path_warnings(source: Path, home: Path) -> list[str]:
    """拷过来的 .env 和配置里还写着源目录的绝对路径时提醒（例如 storage.sqlite_path 写死了旧目录：会接着读写旧目录）。"""
    needle = str(source)
    hits = []
    for p in [home / ENV_FILE, *sorted((home / "config.local").rglob("*.yaml")), *sorted((home / "config").rglob("*.yaml"))]:
        try:
            if p.is_file() and needle in p.read_text(encoding="utf-8", errors="replace"):
                hits.append(str(p.relative_to(home)))
        except OSError:
            continue
    if not hits:
        return []
    return [f"  ⚠️ 这些文件里还写着源目录的绝对路径，搬完后会接着读写旧目录，请改成相对路径：{'、'.join(hits)}"]
