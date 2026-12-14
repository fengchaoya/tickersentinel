"""worktree.py：在开发分支的 git worktree 里运行 tsen 时的保护（全部用临时目录搭的假检出，不调用 git）。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from tickersentinel import worktree
from tickersentinel.worktree import WorktreeGuardError


def make_checkouts(tmp_path: Path) -> tuple[Path, Path]:
    """主目录 M（.git 是目录）和它下面的 worktree R（.git 是指向 M/.git/worktrees/dev 的文件），两边都有 src/tickersentinel/。"""
    main = tmp_path / "repo"
    (main / ".git" / "worktrees" / "dev").mkdir(parents=True)
    (main / "src" / "tickersentinel").mkdir(parents=True)
    wt = main / ".claude" / "worktrees" / "dev"
    (wt / "src" / "tickersentinel").mkdir(parents=True)
    (wt / ".git").write_text(f"gitdir: {main / '.git' / 'worktrees' / 'dev'}\n", encoding="utf-8")
    return main, wt


def test_main_checkout_found_from_worktree(tmp_path):
    main, wt = make_checkouts(tmp_path)
    assert worktree.main_checkout(wt) == main.resolve()
    assert worktree.main_checkout(main) is None  # 主目录自己不是 worktree


def test_main_checkout_uses_commondir(tmp_path):
    """worktree 的元数据不在 <主目录>/.git/worktrees/ 下时，按 git 写的 commondir 找主仓库。"""
    main = tmp_path / "repo"
    (main / ".git").mkdir(parents=True)
    meta = tmp_path / "elsewhere" / "dev"
    meta.mkdir(parents=True)
    (meta / "commondir").write_text(f"{main / '.git'}\n", encoding="utf-8")
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {meta}\n", encoding="utf-8")
    assert worktree.main_checkout(wt) == main.resolve()


def test_submodule_is_not_a_worktree(tmp_path):
    sub = tmp_path / "sub"
    sub.mkdir()
    (tmp_path / ".git" / "modules" / "sub").mkdir(parents=True)
    (sub / ".git").write_text("gitdir: ../.git/modules/sub\n", encoding="utf-8")
    assert worktree.main_checkout(sub) is None


def test_code_from_main_rejected_in_worktree(tmp_path):
    """在 worktree 里忘了 PYTHONPATH=src：加载的是主目录的代码 → 拒绝。"""
    main, wt = make_checkouts(tmp_path)
    with pytest.raises(WorktreeGuardError, match="PYTHONPATH=src"):
        worktree.check_code_location(wt, code_root=main)
    with pytest.raises(WorktreeGuardError):  # 在 worktree 的子目录里运行也一样
        worktree.check_code_location(wt / "src", code_root=main)


def test_matching_code_allowed(tmp_path):
    main, wt = make_checkouts(tmp_path)
    worktree.check_code_location(wt, code_root=wt)
    worktree.check_code_location(main, code_root=main)
    worktree.check_code_location(main / "src", code_root=main)
    outside = tmp_path / "home"
    outside.mkdir()
    worktree.check_code_location(outside, code_root=main)  # 不在本项目的检出里：不管


def test_worktree_code_rejected_in_main_checkout(tmp_path):
    main, wt = make_checkouts(tmp_path)
    with pytest.raises(WorktreeGuardError):
        worktree.check_code_location(main, code_root=wt)


def _point_storage(settings, root: Path) -> None:
    settings.storage.sqlite_path = str(root / "data" / "tickersentinel.sqlite3")
    settings.storage.bars_path = str(root / "data" / "bars.sqlite3")
    settings.notify.console_log_path = str(root / "data" / "outbox.log")
    settings._paths = (root / "config.local" / "settings.yaml", root / "config.local" / "assets.yaml",
                       root / "config.local" / "themes")


@pytest.mark.parametrize("target", ["main", "other_worktree"])
def test_protect_rejects_data_outside_worktree(tmp_path, settings, target):
    """TICKERSENTINEL_HOME 指向主目录（或别的 worktree）时，worktree 的代码不能读写那里的库和配置。"""
    main, wt = make_checkouts(tmp_path)
    root = main if target == "main" else main / ".claude" / "worktrees" / "other"
    _point_storage(settings, root)
    with pytest.raises(WorktreeGuardError, match="tsen sandbox"):
        worktree.protect(settings, cmd="replay", code_root=wt, env={})


def test_protect_rejects_single_path(tmp_path, settings):
    """只有一处（例如配置里写了主库的绝对路径）指向主目录也不行。"""
    main, wt = make_checkouts(tmp_path)
    _point_storage(settings, wt)
    settings.storage.bars_path = str(main / "data" / "bars.sqlite3")
    with pytest.raises(WorktreeGuardError, match="bars.sqlite3"):
        worktree.protect(settings, cmd="bars", code_root=wt, env={})


def test_protect_turns_feishu_off_in_worktree(tmp_path, settings):
    main, wt = make_checkouts(tmp_path)
    _point_storage(settings, wt)
    settings.notify.provider = "feishu"
    settings.notify.feishu_sync.calendar = True
    settings.notify.feishu_sync.bitable = True
    note = worktree.protect(settings, cmd="run", code_root=wt, env={})
    assert note and "开发沙盒" in note
    assert settings.notify.provider == "console"
    assert not settings.notify.feishu_sync.calendar and not settings.notify.feishu_sync.bitable
    with pytest.raises(WorktreeGuardError, match=worktree.ALLOW_FEISHU_ENV):
        worktree.protect(settings, cmd="feishu", code_root=wt, env={})


def test_protect_allow_feishu(tmp_path, settings):
    main, wt = make_checkouts(tmp_path)
    _point_storage(settings, wt)
    settings.notify.provider = "feishu"
    settings.notify.feishu_sync.bitable = True
    env = {worktree.ALLOW_FEISHU_ENV: "1"}
    assert worktree.protect(settings, cmd="feishu", code_root=wt, env=env)
    assert settings.notify.provider == "feishu" and settings.notify.feishu_sync.bitable


def test_protect_does_nothing_in_main_checkout(tmp_path, settings):
    main, _ = make_checkouts(tmp_path)
    _point_storage(settings, main)
    settings.notify.provider = "feishu"
    settings.notify.feishu_sync.bitable = True
    assert worktree.protect(settings, cmd="feishu", code_root=main, env={}) is None
    assert settings.notify.provider == "feishu" and settings.notify.feishu_sync.bitable


def _fill_main(main: Path) -> sqlite3.Connection:
    """主目录的 .env、config.local/、data/；主库开 WAL 且连接不关，最后一行还在 -wal 里。返回这个连接（模拟正在运行的 tsen run）。"""
    (main / ".env").write_text("SOME_KEY=placeholder\n", encoding="utf-8")
    (main / "config.local" / "themes").mkdir(parents=True)
    (main / "config.local" / "settings.yaml").write_text("timezone: America/Chicago\n", encoding="utf-8")
    (main / "config.local" / "themes" / "memory.yaml").write_text("name: x\n", encoding="utf-8")
    data = main / "data"
    (data / "scope_history").mkdir(parents=True)
    (data / "scope_history" / "1.json").write_text("{}", encoding="utf-8")
    (data / "settings_history" / "x-settings").mkdir(parents=True)
    (data / "settings_history" / "x-settings" / "manifest.json").write_text("{}", encoding="utf-8")
    (data / "outbox.log").write_text("log\n", encoding="utf-8")
    conn = sqlite3.connect(data / "tickersentinel.sqlite3")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")  # 不自动写回主文件：数据留在 -wal 里
    conn.execute("CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)")
    conn.execute("CREATE TABLE alerts (id INTEGER PRIMARY KEY, symbol TEXT)")
    conn.execute("INSERT INTO kv VALUES ('runtime:heartbeat', '{}', ''), ('other', 'v', '')")
    conn.execute("INSERT INTO alerts (symbol) VALUES ('MU'), ('SNDK')")
    conn.commit()
    return conn


def test_make_sandbox_copies_snapshot(tmp_path):
    main, wt = make_checkouts(tmp_path)
    live = _fill_main(main)
    try:
        assert (main / "data" / "tickersentinel.sqlite3-wal").exists()
        src_before = (main / "data" / "tickersentinel.sqlite3").read_bytes()
        lines = worktree.make_sandbox(wt)
        assert any("data/" in line for line in lines)

        assert (wt / ".env").read_text(encoding="utf-8") == "SOME_KEY=placeholder\n"
        assert (wt / "config.local" / "themes" / "memory.yaml").exists()
        assert not (wt / "data" / "scope_history").exists()  # 备份记录指向主目录的配置，不拷
        assert not (wt / "data" / "settings_history").exists()
        assert not (wt / "data" / "outbox.log").exists()

        copy = sqlite3.connect(wt / "data" / "tickersentinel.sqlite3")
        try:
            assert [r[0] for r in copy.execute("SELECT symbol FROM alerts ORDER BY id")] == ["MU", "SNDK"]  # 含 -wal 里的
            assert [r[0] for r in copy.execute("SELECT key FROM kv")] == ["other"]  # 心跳删掉了
        finally:
            copy.close()
        # 主目录的库没被改动
        assert (main / "data" / "tickersentinel.sqlite3").read_bytes() == src_before
        assert live.execute("SELECT count(*) FROM kv").fetchone()[0] == 2
    finally:
        live.close()


def test_make_sandbox_needs_refresh_to_overwrite(tmp_path):
    main, wt = make_checkouts(tmp_path)
    _fill_main(main).close()
    worktree.make_sandbox(wt)
    (wt / "config.local" / "settings.yaml").write_text("changed\n", encoding="utf-8")
    with pytest.raises(WorktreeGuardError, match="--refresh"):
        worktree.make_sandbox(wt)
    assert (wt / "config.local" / "settings.yaml").read_text(encoding="utf-8") == "changed\n"
    worktree.make_sandbox(wt, refresh=True)
    assert (wt / "config.local" / "settings.yaml").read_text(encoding="utf-8") == "timezone: America/Chicago\n"


def test_make_sandbox_only_in_worktree(tmp_path):
    main, _ = make_checkouts(tmp_path)
    with pytest.raises(WorktreeGuardError, match="不是 git worktree"):
        worktree.make_sandbox(main)


def test_code_root_is_this_checkout():
    """CODE_ROOT 就是测试正在用的这份代码所在的检出（pyproject 的 pythonpath = ["src"]）。"""
    assert (worktree.CODE_ROOT / "src" / "tickersentinel" / "worktree.py").is_file()
    assert Path(__file__).resolve().is_relative_to(worktree.CODE_ROOT)


# ───────── app 的正式数据目录（docs/macos-app.md §3.7、§3.8）─────────

def test_protect_rejects_app_home(tmp_path, settings):
    """worktree 的代码也不许读写平台默认的 app 数据目录（和主目录一样对待）。"""
    main, wt = make_checkouts(tmp_path)
    app_home = tmp_path / "Library" / "Application Support" / "TickerSentinel"
    _point_storage(settings, app_home)
    with pytest.raises(WorktreeGuardError, match="默认就从这个目录拷"):  # 它就是正式数据目录：tsen sandbox 不用 --from
        worktree.protect(settings, cmd="run", code_root=wt, env={}, app_home=app_home)
    _point_storage(settings, wt)
    assert worktree.protect(settings, cmd="run", code_root=wt, env={}, app_home=app_home)  # 自己的副本照常
    _point_storage(settings, app_home)  # 在主目录运行（不是 worktree）时不管
    assert worktree.protect(settings, cmd="run", code_root=main, env={}, app_home=app_home) is None


def test_protect_uses_platform_default_app_home(tmp_path, settings, monkeypatch):
    main, wt = make_checkouts(tmp_path)
    app_home = tmp_path / "apphome"
    monkeypatch.setattr(worktree.paths, "app_home_default", lambda: app_home)
    _point_storage(settings, app_home)
    with pytest.raises(WorktreeGuardError, match="app 的正式数据目录"):
        worktree.protect(settings, cmd="tick", code_root=wt, env={})


def test_check_target_for_init_and_migrate(tmp_path):
    main, wt = make_checkouts(tmp_path)
    app_home = tmp_path / "apphome"
    with pytest.raises(WorktreeGuardError, match="主目录"):
        worktree.check_target(main, code_root=wt, app_home=app_home)
    with pytest.raises(WorktreeGuardError, match="app 的正式数据目录"):
        worktree.check_target(app_home, code_root=wt, app_home=app_home)
    worktree.check_target(tmp_path / "scratch_home", code_root=wt, app_home=app_home)  # 临时目录可以
    worktree.check_target(wt, code_root=wt, app_home=app_home)
    worktree.check_target(app_home, code_root=main, app_home=app_home)  # 主目录的代码不管


def _fill_app_home(home: Path) -> None:
    """app 的数据目录：自己的配置在 config/，没有 config.local/。"""
    (home / "config" / "themes").mkdir(parents=True)
    (home / "config" / "settings.yaml").write_text("timezone: Asia/Seoul\n", encoding="utf-8")
    (home / "config" / "themes" / "optics.yaml").write_text("name: optics\n", encoding="utf-8")
    (home / ".env").write_text("FINNHUB_API_KEY=k\nTICKERSENTINEL_SETTINGS=config/settings.yaml\n", encoding="utf-8")
    (home / "data" / "scope_history").mkdir(parents=True)
    (home / "data" / "scope_history" / "1.json").write_text("{}", encoding="utf-8")
    conn = sqlite3.connect(home / "data" / "tickersentinel.sqlite3")
    conn.execute("CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)")
    conn.execute("INSERT INTO kv VALUES ('runtime:heartbeat', '{}', ''), ('other', 'v', '')")
    conn.commit()
    conn.close()


def test_sandbox_from_app_home(tmp_path):
    """tsen sandbox --from <app 数据目录>：它的 config/ 拷成 worktree 的 config.local/（worktree 的 config/ 是仓库示例，不动），
    副本 .env 里的 TICKERSENTINEL_SETTINGS 改指 config.local/。"""
    main, wt = make_checkouts(tmp_path)
    (wt / "config").mkdir()
    (wt / "config" / "settings.yaml").write_text("# repo example\n", encoding="utf-8")
    app_home = tmp_path / "apphome"
    _fill_app_home(app_home)
    lines = worktree.make_sandbox(wt, source=app_home)
    assert str(app_home) in lines[0]
    assert (wt / "config" / "settings.yaml").read_text(encoding="utf-8") == "# repo example\n"
    assert (wt / "config.local" / "settings.yaml").read_text(encoding="utf-8") == "timezone: Asia/Seoul\n"
    assert (wt / "config.local" / "themes" / "optics.yaml").is_file()
    env_lines = (wt / ".env").read_text(encoding="utf-8").splitlines()
    assert env_lines.count("TICKERSENTINEL_SETTINGS=config.local/settings.yaml") == 1
    assert "TICKERSENTINEL_SETTINGS=config/settings.yaml" not in env_lines and "FINNHUB_API_KEY=k" in env_lines
    assert not (wt / "data" / "scope_history").exists()
    copy = sqlite3.connect(wt / "data" / "tickersentinel.sqlite3")
    try:
        assert [r[0] for r in copy.execute("SELECT key FROM kv")] == ["other"]
    finally:
        copy.close()
    # 源目录没被改
    assert (app_home / ".env").read_text(encoding="utf-8").endswith("TICKERSENTINEL_SETTINGS=config/settings.yaml\n")
    assert (app_home / "data" / "scope_history" / "1.json").is_file()


def test_sandbox_from_dir_with_config_local(tmp_path):
    """源目录有 config.local/（作者从源码目录搬进 app 的）：照常拷 config.local/，不动 .env。"""
    main, wt = make_checkouts(tmp_path)
    src = tmp_path / "apphome"
    _fill_app_home(src)
    (src / "config.local").mkdir()
    (src / "config.local" / "settings.yaml").write_text("timezone: America/Chicago\n", encoding="utf-8")
    worktree.make_sandbox(wt, source=src)
    assert (wt / "config.local" / "settings.yaml").read_text(encoding="utf-8") == "timezone: America/Chicago\n"
    assert (wt / ".env").read_text(encoding="utf-8") == (src / ".env").read_text(encoding="utf-8")


def test_sandbox_from_bad_source(tmp_path):
    main, wt = make_checkouts(tmp_path)
    with pytest.raises(WorktreeGuardError, match="不存在"):
        worktree.make_sandbox(wt, source=tmp_path / "nope")
    with pytest.raises(WorktreeGuardError, match="worktree 自己"):
        worktree.make_sandbox(wt, source=wt)


def test_cli_init_refuses_app_home_in_worktree(tmp_path, monkeypatch):
    """worktree 里 tsen init --home <app 数据目录> 拒绝（这份测试就跑在 worktree 里时才有意义；主目录 / CI 里 check_target 不管）。"""
    from tickersentinel import cli

    app_home = tmp_path / "apphome"
    monkeypatch.setattr(worktree.paths, "app_home_default", lambda: app_home)
    if worktree.main_checkout(worktree.CODE_ROOT) is None:
        cli.main(["init", "--home", str(app_home)])
        assert (app_home / "config").is_dir()
    else:
        with pytest.raises(SystemExit, match="app 的正式数据目录"):
            cli.main(["init", "--home", str(app_home)])
        assert not app_home.exists()


# ───────── 审查修复（2026-12-12）─────────

def test_check_code_location_skips_wheel_install(tmp_path):
    """wheel 安装的内核（site-packages，没有 src/ 布局）在一份源码检出里运行时不拦：app 可以把数据目录设成源码检出。"""
    main, wt = make_checkouts(tmp_path)
    site = tmp_path / "venv" / "lib" / "python3.12"  # CODE_ROOT 在 wheel 安装时是 site-packages 的上一级
    (site / "site-packages" / "tickersentinel").mkdir(parents=True)
    worktree.check_code_location(main, code_root=site)
    worktree.check_code_location(wt, code_root=site)


def test_check_code_location_skips_real_wheel_layouts(tmp_path):
    """按 CODE_ROOT 的算法（worktree.py 往上两级）模拟几种 wheel 安装的位置：app 自带的 Python、uv tool install、
    装进主目录 .venv 的非 editable 安装。在主目录、worktree 里运行都不拦（防的只是借用 editable 环境跑错检出）。"""
    main, wt = make_checkouts(tmp_path)
    layouts = [
        tmp_path / "TickerSentinel.app" / "Contents" / "Resources" / "python" / "lib" / "python3.12" / "site-packages",
        tmp_path / ".local" / "share" / "uv" / "tools" / "tickersentinel" / "lib" / "python3.12" / "site-packages",
        main / ".venv" / "lib" / "python3.12" / "site-packages",
    ]
    for site in layouts:
        module = site / "tickersentinel" / "worktree.py"
        module.parent.mkdir(parents=True)
        module.write_text("", encoding="utf-8")
        code_root = module.resolve().parents[2]
        for cwd in (main, wt, wt / "src"):
            worktree.check_code_location(cwd, code_root=code_root)
    # editable 安装（代码就在检出的 src/ 里）照旧要核对
    with pytest.raises(WorktreeGuardError):
        worktree.check_code_location(wt, code_root=(main / "src" / "tickersentinel" / "worktree.py").parents[2])


def _case_insensitive(tmp_path: Path) -> bool:
    (tmp_path / "CaseProbe").mkdir()
    return (tmp_path / "caseprobe").exists()


def test_check_target_by_file_identity(tmp_path):
    """路径换个大小写（APFS 默认不区分）或写成 /System/Volumes/Data/...（firmlink）也认得出是主目录 / app 数据目录。"""
    main, wt = make_checkouts(tmp_path)
    app_home = tmp_path / "Application Support" / "TickerSentinel"
    app_home.mkdir(parents=True)
    variants = []
    if _case_insensitive(tmp_path):
        variants += [Path(str(app_home).lower()), Path(str(app_home).upper()), Path(str(main).upper()) / "data"]
    alias = Path("/System/Volumes/Data") / str(tmp_path.resolve()).lstrip("/")
    if alias.exists():
        variants += [alias / "Application Support" / "TickerSentinel", alias / "repo" / "data"]
    variants.append(app_home.parent / "tickersentinel")  # 区分大小写的系统上是另一个目录，照样拦（宁可多拦）
    for v in variants:
        with pytest.raises(WorktreeGuardError):
            worktree.check_target(v, code_root=wt, app_home=app_home)
    worktree.check_target(tmp_path / "scratch", code_root=wt, app_home=app_home)


def test_protect_checks_extra_paths(tmp_path, settings):
    """tsen run 的滚动日志（--log-file / TICKERSENTINEL_LOG_FILE）指向主目录或 app 数据目录时也拒绝。"""
    main, wt = make_checkouts(tmp_path)
    app_home = tmp_path / "apphome"
    _point_storage(settings, wt)
    for bad in (main / "logs" / "tsen.log", app_home / "logs" / "tsen.log"):
        with pytest.raises(WorktreeGuardError, match="tsen.log"):
            worktree.protect(settings, cmd="run", code_root=wt, env={}, app_home=app_home, extra_paths=[bad])
    assert worktree.protect(settings, cmd="run", code_root=wt, env={}, app_home=app_home,
                            extra_paths=[wt / "logs" / "tsen.log"])


def test_cli_run_refuses_log_file_outside_worktree(tmp_path, monkeypatch):
    """cli.main 把滚动日志交给 protect：worktree 里 `tsen run --log-file <app 数据目录>/logs/tsen.log` 拒绝，什么都不写。"""
    from conftest import TEST_CONFIG

    from tickersentinel import cli

    app_home = tmp_path / "apphome"
    monkeypatch.setattr(worktree.paths, "app_home_default", lambda: app_home)
    seen = []

    async def fake_dispatch(args, settings):
        seen.append(args.cmd)

    monkeypatch.setattr(cli, "dispatch", fake_dispatch)
    monkeypatch.setattr(cli, "setup_logging", lambda *a, **k: None)
    monkeypatch.setattr(worktree, "protect", _protect_stub(worktree.protect))
    log_file = app_home / "logs" / "tsen.log"
    if worktree.main_checkout(worktree.CODE_ROOT) is None:  # 在主目录 / CI 里跑：protect 不管，只核对 log_file 交过去了
        cli.main(["--config", str(TEST_CONFIG), "run", "--log-file", str(log_file)])
        assert seen == ["run"] and _protect_stub.last == [log_file]
    else:
        with pytest.raises(SystemExit, match="tsen.log"):
            cli.main(["--config", str(TEST_CONFIG), "run", "--log-file", str(log_file)])
        assert seen == [] and not app_home.exists()


def _protect_stub(real):
    def wrapper(settings, **kw):
        _protect_stub.last = list(kw.get("extra_paths") or [])
        return real(settings, **kw)
    return wrapper


def _wal_db(path: Path, *, keep_open: bool) -> sqlite3.Connection | None:
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)")
    conn.execute("CREATE TABLE alerts (id INTEGER PRIMARY KEY, symbol TEXT)")
    conn.execute("INSERT INTO kv VALUES ('runtime:heartbeat', '{}', ''), ('other', 'v', '')")
    conn.execute("INSERT INTO alerts (symbol) VALUES ('MU'), ('SNDK')")
    conn.commit()
    if keep_open:
        return conn
    conn.close()
    return None


def _check_copy(path: Path) -> None:
    copy = sqlite3.connect(path)
    try:
        assert [r[0] for r in copy.execute("SELECT symbol FROM alerts ORDER BY id")] == ["MU", "SNDK"]
        assert [r[0] for r in copy.execute("SELECT key FROM kv")] == ["other"]
    finally:
        copy.close()


def test_snapshot_closed_db_leaves_source_untouched(tmp_path):
    """库没开着（tsen run 停了，-wal 已删）：拷到临时目录再快照，源目录不多出 -wal / -shm；源目录只读也能拷。"""
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    _wal_db(src_dir / "db.sqlite3", keep_open=False)
    assert sorted(p.name for p in src_dir.iterdir()) == ["db.sqlite3"]
    before = (src_dir / "db.sqlite3").read_bytes()
    src_dir.chmod(0o555)
    try:
        worktree.snapshot_sqlite(src_dir / "db.sqlite3", tmp_path / "copy.sqlite3")
    finally:
        src_dir.chmod(0o755)
    assert sorted(p.name for p in src_dir.iterdir()) == ["db.sqlite3"]
    assert (src_dir / "db.sqlite3").read_bytes() == before
    _check_copy(tmp_path / "copy.sqlite3")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["copy.sqlite3", "src"]  # 没留下临时文件


def test_snapshot_readonly_source_with_wal(tmp_path):
    """源目录只读、里面有没写回主文件的 -wal（上次没正常关，或备份盘上的快照）：只读打开要建 -shm 会失败，
    改为把主文件和 -wal 拷到临时目录恢复后再快照，-wal 里的数据也在。"""
    live_dir, src_dir = tmp_path / "live", tmp_path / "src"
    live_dir.mkdir()
    src_dir.mkdir()
    live = _wal_db(live_dir / "db.sqlite3", keep_open=True)
    try:
        for name in ("db.sqlite3", "db.sqlite3-wal"):  # 不拷 -shm：模拟拷走的备份
            (src_dir / name).write_bytes((live_dir / name).read_bytes())
    finally:
        live.close()
    src_dir.chmod(0o555)
    try:
        worktree.snapshot_sqlite(src_dir / "db.sqlite3", tmp_path / "copy.sqlite3")
    finally:
        src_dir.chmod(0o755)
    assert sorted(p.name for p in src_dir.iterdir()) == ["db.sqlite3", "db.sqlite3-wal"]
    _check_copy(tmp_path / "copy.sqlite3")


def test_snapshot_failure_leaves_no_target(tmp_path):
    """源库坏了：抛 sqlite3.Error，目标既没有 0 字节的库，也没有临时文件。"""
    bad = tmp_path / "bad.sqlite3"
    bad.write_bytes(b"this is not a database" * 100)
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(sqlite3.Error):
        worktree.snapshot_sqlite(bad, out / "copy.sqlite3")
    assert list(out.iterdir()) == []


# ───────── 正式运行搬进 app 的数据目录（2026-12-12）：tsen sandbox 默认从它拷 ─────────

def _plist(path: Path, home: Path | None = None, *, env: dict | None = None, raw: bytes | None = None) -> Path:
    """假的正式 LaunchAgent plist（和外壳写的一样：EnvironmentVariables 里带 TICKERSENTINEL_HOME）。"""
    import plistlib

    path.parent.mkdir(parents=True, exist_ok=True)
    if raw is not None:
        path.write_bytes(raw)
        return path
    envs = {"TICKERSENTINEL_HOME": str(home)} if env is None else env
    path.write_bytes(plistlib.dumps({"Label": "io.github.fengchaoya.tickersentinel.monitor",
                                     "ProgramArguments": ["/x/python3", "-m", "tickersentinel", "run"],
                                     "EnvironmentVariables": envs}))
    return path


def _alerts(db: Path) -> list[str]:
    conn = sqlite3.connect(db)
    try:
        return [r[0] for r in conn.execute("SELECT symbol FROM alerts ORDER BY id")]
    finally:
        conn.close()


def _app_with_alert(home: Path, symbol: str) -> Path:
    _fill_app_home(home)
    conn = sqlite3.connect(home / "data" / "tickersentinel.sqlite3")
    conn.execute("CREATE TABLE alerts (id INTEGER PRIMARY KEY, symbol TEXT)")
    conn.execute("INSERT INTO alerts (symbol) VALUES (?)", (symbol,))
    conn.commit()
    conn.close()
    return home


def test_tests_never_see_real_app_home(tmp_path):
    """conftest 的 autouse 夹具：没注入时解析出的 app 数据目录、plist 都在临时目录里，测试绝不碰真实的 ~/Library。"""
    real = Path.home() / "Library"
    for p in (worktree.paths.app_home_default(), worktree.paths.launchd_plist_path(),
              worktree.paths.production_home(), *worktree.protected_homes()):
        assert not worktree.paths.is_within(p, real), p
    # 显式给了 user_home 的照旧（tests/test_paths.py 靠它）
    assert worktree.paths.launchd_plist_path(user_home=tmp_path) == (
        tmp_path / "Library" / "LaunchAgents" / "io.github.fengchaoya.tickersentinel.monitor.plist")


def test_sandbox_defaults_to_app_home(tmp_path):
    """不带 --from：app 的数据目录有主库就从它拷（项目文件夹没有主库时不提示备份）。"""
    main, wt = make_checkouts(tmp_path)
    app_home = _app_with_alert(tmp_path / "apphome", "LITE")
    lines = worktree.make_sandbox(wt, app_home=app_home, plist=tmp_path / "none.plist")
    assert lines[0] == f"来源：app 的数据目录（正式运行的那一份） {app_home.resolve()}"
    assert not any("不再更新" in line for line in lines)
    assert _alerts(wt / "data" / "tickersentinel.sqlite3") == ["LITE"]
    assert (wt / "config.local" / "settings.yaml").read_text(encoding="utf-8") == "timezone: Asia/Seoul\n"
    assert "不要合并回 app 的数据目录（正式数据由 launchd 托管的 tsen run 自己采集）" in lines[-1] and "--refresh" in lines[-1]


def test_sandbox_falls_back_to_checkout_without_app_db(tmp_path):
    """app 的数据目录没有主库（不存在、或只有配置）：退回项目文件夹，并说明原因。"""
    main, wt = make_checkouts(tmp_path)
    _fill_main(main).close()
    app_home = tmp_path / "apphome"
    (app_home / "config").mkdir(parents=True)  # 只跑过 tsen init、还没有主库
    lines = worktree.make_sandbox(wt, app_home=app_home, plist=tmp_path / "none.plist")
    assert lines[0] == f"来源：项目文件夹（主检出） {main.resolve()}"
    assert lines[1] == f"  app 的数据目录 {app_home} 里没有主库（data/tickersentinel.sqlite3），从项目文件夹拷。"
    assert _alerts(wt / "data" / "tickersentinel.sqlite3") == ["MU", "SNDK"]
    assert "不要合并回项目文件夹" in lines[-1]
    # app 数据目录不存在也一样
    lines = worktree.make_sandbox(wt, refresh=True, app_home=tmp_path / "missing", plist=tmp_path / "none.plist")
    assert lines[0].startswith("来源：项目文件夹") and "没有主库" in lines[1]


def test_sandbox_prefers_app_home_over_checkout_backup(tmp_path):
    """两边都有主库：以 app 的数据目录为准，提示项目文件夹里的数据已经不再更新（带主库的最后修改时间）。"""
    import os

    main, wt = make_checkouts(tmp_path)
    _fill_main(main).close()
    main_db = main / "data" / "tickersentinel.sqlite3"
    for f in (main_db, main_db.with_name(main_db.name + "-wal")):
        if f.exists():
            os.utime(f, (1765540800, 1765540800))  # 2025-12-12 12:00 UTC
    app_home = _app_with_alert(tmp_path / "apphome", "LITE")
    lines = worktree.make_sandbox(wt, app_home=app_home, plist=tmp_path / "none.plist")
    assert lines[0].startswith("来源：app 的数据目录")
    note = lines[1]
    assert note.startswith(f"  提示：项目文件夹 {main.resolve()} 里的数据已经不再更新（主库最后修改于 2025-12-1")
    assert "只当备份" in note and "以 app 的数据目录为准" in note
    assert _alerts(wt / "data" / "tickersentinel.sqlite3") == ["LITE"]


def test_sandbox_plist_home_beats_platform_default(tmp_path):
    """正式 LaunchAgent plist 里的 TICKERSENTINEL_HOME（作者在 app 里换过数据文件夹）优先于平台默认目录。"""
    main, wt = make_checkouts(tmp_path)
    default = _app_with_alert(tmp_path / "default_home", "MU")
    moved = _app_with_alert(tmp_path / "moved_home", "LITE")
    plist = _plist(tmp_path / "LaunchAgents" / "x.plist", moved)
    assert worktree.paths.production_home(plist=plist, app_home=default) == moved
    lines = worktree.make_sandbox(wt, app_home=default, plist=plist)
    assert lines[0] == f"来源：app 的数据目录（正式运行的那一份） {moved.resolve()}"
    assert _alerts(wt / "data" / "tickersentinel.sqlite3") == ["LITE"]


@pytest.mark.parametrize("case", ["missing", "garbage", "no_env", "no_key", "not_dir", "relative", "not_str"])
def test_production_home_falls_back_to_default(tmp_path, case):
    """plist 没有 / 坏了 / 没有那个键 / 指向不存在的目录（或相对路径、不是字符串）：退回平台默认目录。"""
    default = tmp_path / "default_home"
    plist = tmp_path / "LaunchAgents" / "x.plist"
    if case == "garbage":
        _plist(plist, raw=b"\x00not a plist")
    elif case == "no_env":
        _plist(plist, env={})
        import plistlib
        plist.write_bytes(plistlib.dumps({"Label": "x"}))
    elif case == "no_key":
        _plist(plist, env={"PATH": "/usr/bin"})
    elif case == "not_dir":
        _plist(plist, tmp_path / "gone")
    elif case == "relative":
        (tmp_path / "rel").mkdir()
        _plist(plist, env={"TICKERSENTINEL_HOME": "rel"})
    elif case == "not_str":
        _plist(plist, env={"TICKERSENTINEL_HOME": 42})
    assert worktree.paths.production_home(plist=plist, app_home=default) == default
    assert worktree.protected_homes(default, plist=plist) == [default]


def test_sandbox_from_beats_app_home(tmp_path):
    """--from 优先：即使 app 的数据目录有主库。"""
    main, wt = make_checkouts(tmp_path)
    app_home = _app_with_alert(tmp_path / "apphome", "LITE")
    other = _app_with_alert(tmp_path / "backup", "AMD")
    lines = worktree.make_sandbox(wt, source=other, app_home=app_home,
                                  plist=_plist(tmp_path / "p.plist", app_home))
    assert lines[0] == f"来源：--from 指定的目录 {other.resolve()}"
    assert _alerts(wt / "data" / "tickersentinel.sqlite3") == ["AMD"]
    assert "不要合并回源目录" in lines[-1]


def test_sandbox_refresh_recopies_from_app_home(tmp_path):
    main, wt = make_checkouts(tmp_path)
    app_home = _app_with_alert(tmp_path / "apphome", "LITE")
    kw = {"app_home": app_home, "plist": tmp_path / "none.plist"}
    worktree.make_sandbox(wt, **kw)
    conn = sqlite3.connect(app_home / "data" / "tickersentinel.sqlite3")
    conn.execute("INSERT INTO alerts (symbol) VALUES ('MU')")
    conn.commit()
    conn.close()
    with pytest.raises(WorktreeGuardError, match="--refresh"):
        worktree.make_sandbox(wt, **kw)
    worktree.make_sandbox(wt, refresh=True, **kw)
    assert _alerts(wt / "data" / "tickersentinel.sqlite3") == ["LITE", "MU"]


def test_protect_and_check_target_know_plist_home(tmp_path, settings):
    """plist 指出的正式数据目录（不在平台默认位置）同样不许 worktree 读写；平台默认目录照样拦。"""
    main, wt = make_checkouts(tmp_path)
    default = tmp_path / "default_home"
    moved = tmp_path / "moved_home"
    moved.mkdir()
    plist = _plist(tmp_path / "LaunchAgents" / "x.plist", moved)
    assert worktree.protected_homes(default, plist=plist) == [default, moved]
    with pytest.raises(WorktreeGuardError, match="app 的正式数据目录") as e:
        worktree.check_target(moved / "sub", code_root=wt, app_home=default, plist=plist)
    assert "默认就从这个目录拷" in str(e.value)
    with pytest.raises(WorktreeGuardError, match="tsen sandbox --from"):  # 平台默认目录不是正式运行的那个：要 --from
        worktree.check_target(default, code_root=wt, app_home=default, plist=plist)
    _point_storage(settings, moved)
    with pytest.raises(WorktreeGuardError, match="app 的正式数据目录"):
        worktree.protect(settings, cmd="run", code_root=wt, env={}, app_home=default, plist=plist)
    _point_storage(settings, wt)
    assert worktree.protect(settings, cmd="run", code_root=wt, env={}, app_home=default, plist=plist)


def test_app_home_set_to_checkout_does_not_block_worktree(tmp_path, settings):
    """app 的数据文件夹设成项目文件夹本身时，worktree（在它下面）自己的副本照常能用。"""
    main, wt = make_checkouts(tmp_path)
    plist = _plist(tmp_path / "LaunchAgents" / "x.plist", main)
    _point_storage(settings, wt)
    assert worktree.protect(settings, cmd="run", code_root=wt, env={}, app_home=tmp_path / "d", plist=plist)
    worktree.check_target(wt, code_root=wt, app_home=tmp_path / "d", plist=plist)
    with pytest.raises(WorktreeGuardError, match="主目录"):
        worktree.check_target(main / "data", code_root=wt, app_home=tmp_path / "d", plist=plist)


def test_cli_sandbox_help_mentions_app_home(capsys, monkeypatch):
    from tickersentinel import cli

    monkeypatch.setenv("COLUMNS", "500")  # argparse 按终端宽度折行，中文会被从中间折开
    with pytest.raises(SystemExit):
        cli.main(["sandbox", "--help"])
    out = capsys.readouterr().out
    # tsen sandbox --help 本身就说明默认来源（description），不只是 tsen --help 的列表里
    assert "默认从 app 的数据目录拷" in out and "退回项目文件夹" in out
    assert "--refresh" in out and "--from DIR" in out


def test_production_home_expands_tilde(tmp_path, monkeypatch):
    """plist 里写成 ~/…：和 resolve_home 读 TICKERSENTINEL_HOME 一样展开用户目录（这里把 HOME 指到临时目录，不碰真实的家目录）。"""
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "moved").mkdir()
    plist = _plist(tmp_path / "LaunchAgents" / "x.plist", env={"TICKERSENTINEL_HOME": "~/moved"})
    assert worktree.paths.production_home(plist=plist, app_home=tmp_path / "default") == tmp_path / "moved"


def test_guard_message_names_each_app_home(tmp_path, settings):
    """配置撞上 plist 指出的正式数据目录、日志又写进平台默认目录：两个目录各说一段，各自给出对的 tsen sandbox 用法。"""
    main, wt = make_checkouts(tmp_path)
    default = tmp_path / "default_home"
    moved = tmp_path / "moved_home"
    moved.mkdir()
    plist = _plist(tmp_path / "LaunchAgents" / "x.plist", moved)
    _point_storage(settings, moved)
    with pytest.raises(WorktreeGuardError) as e:
        worktree.protect(settings, cmd="run", code_root=wt, env={}, app_home=default, plist=plist,
                         extra_paths=[default / "logs" / "tsen.log"])
    msg = str(e.value)
    assert f"app 的正式数据目录（{moved}）" in msg and f"app 的正式数据目录（{default}）" in msg
    assert "默认就从这个目录拷" in msg and f'tsen sandbox --from "{default}"' in msg
