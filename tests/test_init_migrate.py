"""tsen init / tsen migrate（home.py，docs/macos-app.md §3.3、§3.4）：全部在临时目录里，示例配置用仓库自带的 config/。"""

from __future__ import annotations

import sqlite3
import stat
from pathlib import Path

import pytest

from tickersentinel import cli, paths
from tickersentinel.home import HomeError, init_home, migrate_home
from tickersentinel.runlock import lock_path, single_instance

EXAMPLE = paths.example_config_dir()
ENV_TEMPLATE = paths.example_env_file()


def _mode(p: Path) -> int:
    return stat.S_IMODE(p.stat().st_mode)


def _snapshot(root: Path) -> dict[str, tuple[bytes, int]]:
    """目录里每个文件的 (内容, 修改时间)：验证源目录只读。-shm 不算：WAL 模式下任何读者（含只读连接）都会在里面记读标记，
    它是 SQLite 的共享内存索引、不是数据。"""
    return {str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mtime_ns) for p in sorted(root.rglob("*"))
            if p.is_file() and not p.name.endswith("-shm")}


# ───────── init ─────────

def test_init_builds_home(tmp_path):
    home = tmp_path / "Application Support" / "TickerSentinel"
    lines = init_home(home)
    assert lines[0].endswith(str(home))
    assert (home / "config" / "settings.yaml").read_bytes() == (EXAMPLE / "settings.yaml").read_bytes()
    assert (home / "config" / "assets.yaml").is_file()
    assert {p.name for p in (home / "config" / "themes").glob("*.yaml")} == {p.name for p in (EXAMPLE / "themes").glob("*.yaml")}
    assert (home / ".env").read_bytes() == ENV_TEMPLATE.read_bytes()
    assert _mode(home / ".env") == 0o600
    assert (home / "data").is_dir() and (home / "logs").is_dir()


def test_init_never_overwrites(tmp_path):
    home = tmp_path / "h"
    init_home(home)
    (home / ".env").write_text("FINNHUB_API_KEY=mine\n", encoding="utf-8")
    (home / "config" / "settings.yaml").write_text("timezone: Asia/Seoul\n", encoding="utf-8")
    (home / "config" / "themes" / "optics.yaml").unlink()  # 用户删掉的主题不能被补回来
    lines = init_home(home)
    assert (home / ".env").read_text(encoding="utf-8") == "FINNHUB_API_KEY=mine\n"
    assert (home / "config" / "settings.yaml").read_text(encoding="utf-8") == "timezone: Asia/Seoul\n"
    assert not (home / "config" / "themes" / "optics.yaml").exists()
    assert any("已有，保留" in line for line in lines)


def test_init_fills_config_without_settings(tmp_path):
    """config/ 在、但没有 settings.yaml（读不通）：补齐缺的示例文件，已有的照旧不动。"""
    home = tmp_path / "h"
    (home / "config").mkdir(parents=True)
    (home / "config" / "assets.yaml").write_text("# mine\n", encoding="utf-8")
    init_home(home)
    assert (home / "config" / "settings.yaml").is_file()
    assert (home / "config" / "assets.yaml").read_text(encoding="utf-8") == "# mine\n"


def test_init_rejects_file_as_home(tmp_path):
    f = tmp_path / "f"
    f.write_text("x", encoding="utf-8")
    with pytest.raises(HomeError, match="不是目录"):
        init_home(f)


def test_cli_init_with_home(tmp_path, capsys):
    home = tmp_path / "h"
    cli.main(["init", "--home", str(home)])
    out = capsys.readouterr().out
    assert "数据目录" in out and (home / "config" / "settings.yaml").is_file() and _mode(home / ".env") == 0o600


# ───────── migrate ─────────

def make_source(root: Path, *, checkout: bool = True, wal_conn: bool = False) -> sqlite3.Connection | None:
    """旧目录：checkout=True 是源码检出（config/ 是仓库示例 + config.local/），否则是别的 HOME（自己的配置在 config/）。"""
    if checkout:
        (root / "src" / "tickersentinel").mkdir(parents=True)
        (root / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
        (root / "config" / "themes").mkdir(parents=True)
        (root / "config" / "settings.yaml").write_text("# repo example\n", encoding="utf-8")
        (root / "config.local" / "themes").mkdir(parents=True)
        (root / "config.local" / "settings.yaml").write_text("timezone: America/Chicago\n", encoding="utf-8")
        (root / "config.local" / "themes" / "memory.yaml").write_text("name: memory\n", encoding="utf-8")
        (root / ".env").write_text("TICKERSENTINEL_SETTINGS=config.local/settings.yaml\nFINNHUB_API_KEY=k\n", encoding="utf-8")
    else:
        (root / "config" / "themes").mkdir(parents=True)
        (root / "config" / "settings.yaml").write_text("timezone: Asia/Seoul\n", encoding="utf-8")
        (root / ".env").write_text("FINNHUB_API_KEY=k\n", encoding="utf-8")
    data = root / "data"
    (data / "scope_history").mkdir(parents=True)
    (data / "scope_history" / "1.json").write_text("{}", encoding="utf-8")
    (data / "settings_history" / "x-settings").mkdir(parents=True)
    (data / "settings_history" / "x-settings" / "manifest.json").write_text("{}", encoding="utf-8")
    (data / "outbox.log").write_text("log\n", encoding="utf-8")
    (data / "scope_candidates").mkdir()
    (data / "scope_candidates" / "LITE.json").write_text("{}", encoding="utf-8")
    lock_path(data / "tickersentinel.sqlite3").write_text("123\n", encoding="utf-8")  # 上次运行留下的锁文件（没被持着）
    conn = sqlite3.connect(data / "tickersentinel.sqlite3")
    if wal_conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)")
    conn.execute("CREATE TABLE alerts (id INTEGER PRIMARY KEY, symbol TEXT)")
    conn.execute("INSERT INTO kv VALUES ('runtime:heartbeat', '{}', ''), ('other', 'v', '')")
    conn.execute("INSERT INTO alerts (symbol) VALUES ('MU'), ('SNDK')")
    conn.commit()
    if wal_conn:
        return conn
    conn.close()
    sqlite3.connect(data / "bars.sqlite3").close()
    return None


def test_migrate_from_source_checkout(tmp_path):
    src, home = tmp_path / "repo", tmp_path / "home"
    live = make_source(src, wal_conn=True)  # tsen web 之类开着连接、还有数据在 -wal 里
    try:
        before = _snapshot(src)
        lines = migrate_home(src, home)
        assert _snapshot(src) == before  # 源目录只读
    finally:
        live.close()
    text = "\n".join(lines)
    assert "仓库自带的示例，不拷" in text
    assert (home / ".env").read_text(encoding="utf-8").startswith("TICKERSENTINEL_SETTINGS=config.local/")
    assert _mode(home / ".env") == 0o600
    assert (home / "config.local" / "themes" / "memory.yaml").is_file()
    assert (home / "config" / "settings.yaml").read_bytes() == (EXAMPLE / "settings.yaml").read_bytes()  # init 补的示例
    assert (home / "logs").is_dir()
    assert not (home / "data" / "scope_history").exists()
    assert not (home / "data" / "settings_history").exists()  # 设置页的备份记录同样指着源目录
    assert not (home / "data" / "outbox.log").exists()
    assert not lock_path(home / "data" / "tickersentinel.sqlite3").exists()
    assert (home / "data" / "scope_candidates" / "LITE.json").is_file()
    copy = sqlite3.connect(home / "data" / "tickersentinel.sqlite3")
    try:
        assert [r[0] for r in copy.execute("SELECT symbol FROM alerts ORDER BY id")] == ["MU", "SNDK"]  # 含 -wal 里的
        assert [r[0] for r in copy.execute("SELECT key FROM kv")] == ["other"]  # 心跳删掉了
    finally:
        copy.close()


def test_migrate_replaces_pristine_init_output(tmp_path):
    """app 第一次打开先 tsen init，再选“从旧目录搬过来”：刚生成的 .env / config/ 是示例，直接换成旧目录的。"""
    src, home = tmp_path / "old_home", tmp_path / "home"
    make_source(src, checkout=False)
    init_home(home)
    migrate_home(src, home)
    assert (home / ".env").read_text(encoding="utf-8") == "FINNHUB_API_KEY=k\n"
    assert _mode(home / ".env") == 0o600
    assert (home / "config" / "settings.yaml").read_text(encoding="utf-8") == "timezone: Asia/Seoul\n"
    assert not list(home.glob("*.bak-*"))


def test_migrate_keeps_modified_target_unless_force(tmp_path):
    src, home = tmp_path / "old_home", tmp_path / "home"
    make_source(src, checkout=False)
    init_home(home)
    (home / ".env").write_text("FINNHUB_API_KEY=new\n", encoding="utf-8")
    lines = migrate_home(src, home)
    assert (home / ".env").read_text(encoding="utf-8") == "FINNHUB_API_KEY=new\n"
    assert any(".env：数据目录里已有、而且改过，跳过" in line for line in lines)

    home2 = tmp_path / "home2"
    init_home(home2)
    (home2 / ".env").write_text("FINNHUB_API_KEY=new\n", encoding="utf-8")
    migrate_home(src, home2, force=True)
    assert (home2 / ".env").read_text(encoding="utf-8") == "FINNHUB_API_KEY=k\n"
    backups = list(home2.glob(".env.bak-*"))
    assert len(backups) == 1 and backups[0].read_text(encoding="utf-8") == "FINNHUB_API_KEY=new\n"


def test_migrate_skips_config_identical_to_example(tmp_path):
    src, home = tmp_path / "old_home", tmp_path / "home"
    init_home(src)  # 一个刚初始化、没改过的 HOME
    lines = migrate_home(src, home)
    assert any("和示例配置一样，不拷" in line for line in lines)


def test_migrate_refuses_when_target_has_database(tmp_path):
    src, home = tmp_path / "repo", tmp_path / "home"
    make_source(src)
    (home / "data").mkdir(parents=True)
    sqlite3.connect(home / "data" / "tickersentinel.sqlite3").close()
    for force in (False, True):  # --force 也不覆盖数据库
        with pytest.raises(HomeError, match="已经有主库"):
            migrate_home(src, home, force=force)


def test_migrate_refuses_while_source_is_running(tmp_path):
    src, home = tmp_path / "repo", tmp_path / "home"
    make_source(src)
    with single_instance(lock_path(src / "data" / "tickersentinel.sqlite3")):
        with pytest.raises(HomeError, match="还在运行"):
            migrate_home(src, home)
    assert not home.exists()
    migrate_home(src, home)  # 停掉之后可以搬


@pytest.mark.parametrize("case", ["same", "missing", "home_in_data", "source_in_home"])
def test_migrate_refuses_bad_directories(tmp_path, case):
    src = tmp_path / "repo"
    make_source(src)
    home = {"same": src, "missing": tmp_path / "h", "home_in_data": src / "data" / "h", "source_in_home": tmp_path}[case]
    source = tmp_path / "nope" if case == "missing" else src
    with pytest.raises(HomeError):
        migrate_home(source, home)


def test_migrate_does_not_overwrite_existing_data_files(tmp_path):
    src, home = tmp_path / "repo", tmp_path / "home"
    make_source(src)
    (home / "data" / "scope_candidates").mkdir(parents=True)
    (home / "data" / "scope_candidates" / "LITE.json").write_text('{"mine": 1}', encoding="utf-8")
    lines = migrate_home(src, home)
    assert (home / "data" / "scope_candidates" / "LITE.json").read_text(encoding="utf-8") == '{"mine": 1}'
    assert any("没有覆盖" in line for line in lines)
    assert (home / "data" / "tickersentinel.sqlite3").is_file()


def test_migrate_warns_about_absolute_paths(tmp_path):
    src, home = tmp_path / "repo", tmp_path / "home"
    make_source(src)
    (src / "config.local" / "settings.yaml").write_text(f"storage:\n  sqlite_path: {src}/data/x.sqlite3\n", encoding="utf-8")
    lines = migrate_home(src, home)
    assert any("绝对路径" in line and "config.local/settings.yaml" in line for line in lines)


def test_cli_migrate(tmp_path, capsys):
    src, home = tmp_path / "repo", tmp_path / "home"
    make_source(src)
    cli.main(["migrate", "--from", str(src), "--home", str(home)])
    assert "搬到" in capsys.readouterr().out
    assert (home / "data" / "tickersentinel.sqlite3").is_file()
    with pytest.raises(SystemExit, match="已经有主库"):  # 再搬一次：拒绝，退出码 1（SystemExit 带说明）
        cli.main(["migrate", "--from", str(src), "--home", str(home)])


# ───────── 审查修复（2026-12-12）─────────

def _fake_checkout(root: Path) -> None:
    """一份源码检出（目标）：config/ 是受 git 跟踪的仓库示例，.env.example 是模板。"""
    (root / "src" / "tickersentinel").mkdir(parents=True)
    (root / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (root / "config" / "themes").mkdir(parents=True)
    (root / "config" / "settings.yaml").write_text("# repo example\n", encoding="utf-8")
    (root / "config" / "assets.yaml").write_text("# repo assets\n", encoding="utf-8")
    (root / "config" / "themes" / "optics.yaml").write_text("name: optics\n", encoding="utf-8")
    (root / ".env.example").write_text("FINNHUB_API_KEY=\n", encoding="utf-8")


def test_migrate_into_source_checkout_never_touches_repo_config(tmp_path):
    """目标是源码检出（没设 TICKERSENTINEL_HOME、在检出里运行时 HOME 就是它；示例配置就是它的 config/）：
    源目录的配置放进 config.local/，.env 指过去；仓库的 config/ 一个字节都不动。"""
    repo, app_home = tmp_path / "repo", tmp_path / "apphome"
    _fake_checkout(repo)
    make_source(app_home, checkout=False)
    before = _snapshot(repo / "config")
    lines = migrate_home(app_home, repo, example_dir=repo / "config", env_template=repo / ".env.example")
    assert _snapshot(repo / "config") == before
    assert (repo / "config.local" / "settings.yaml").read_text(encoding="utf-8") == "timezone: Asia/Seoul\n"
    env = (repo / ".env").read_text(encoding="utf-8").splitlines()
    assert "TICKERSENTINEL_SETTINGS=config.local/settings.yaml" in env and "FINNHUB_API_KEY=k" in env
    assert _mode(repo / ".env") == 0o600
    assert any("config.local/（来自 config/）" in line for line in lines)
    assert (repo / "data" / "tickersentinel.sqlite3").is_file()
    # --force 也不动仓库的 config/
    (repo / "data" / "tickersentinel.sqlite3").unlink()
    migrate_home(app_home, repo, force=True, example_dir=repo / "config", env_template=repo / ".env.example")
    assert _snapshot(repo / "config") == before


def test_place_never_removes_the_example_itself(tmp_path):
    from tickersentinel.home import _place

    repo = tmp_path / "repo"
    _fake_checkout(repo)
    src = tmp_path / "mine"
    (src / "themes").mkdir(parents=True)
    (src / "settings.yaml").write_text("timezone: Asia/Seoul\n", encoding="utf-8")
    for force in (False, True):
        msg, placed = _place(src, repo / "config", pristine=repo / "config", force=force, stamp="x")
        assert not placed and "示例配置本身" in msg
    assert (repo / "config" / "settings.yaml").read_text(encoding="utf-8") == "# repo example\n"


def test_migrate_copies_edited_config_of_source_checkout(tmp_path):
    """普通用户克隆仓库后直接改了 config/（.env 没写 TICKERSENTINEL_SETTINGS）：照样拷，不能换成示例持仓。"""
    src, home = tmp_path / "clone", tmp_path / "home"
    _fake_checkout(src)
    (src / "config" / "assets.yaml").write_text("holdings: [MU]\n", encoding="utf-8")
    (src / ".env").write_text("FINNHUB_API_KEY=k\n", encoding="utf-8")
    lines = migrate_home(src, home)
    assert (home / "config" / "assets.yaml").read_text(encoding="utf-8") == "holdings: [MU]\n"
    assert any("改过、正在用" in line for line in lines)


def test_migrate_skips_unmodified_config_of_source_checkout(tmp_path):
    """源码检出的 config/ 和示例一模一样：不拷（数据目录用 init 补的示例）。"""
    src, home = tmp_path / "clone", tmp_path / "home"
    (src / "src" / "tickersentinel").mkdir(parents=True)
    (src / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    init_home(src)  # config/ 就是示例
    lines = migrate_home(src, home)
    assert any("和示例配置一样，不拷" in line for line in lines)


def test_migrate_from_readonly_source(tmp_path):
    """源目录只读（备份盘、Time Machine 快照），里面是 WAL 库、上次正常关闭（没有 -wal / -shm）：照常搬，源目录不多出任何文件。"""
    src, home = tmp_path / "old_home", tmp_path / "home"
    make_source(src, checkout=False)
    conn = sqlite3.connect(src / "data" / "tickersentinel.sqlite3")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.close()
    assert not list((src / "data").glob("*-wal"))
    before = {str(p.relative_to(src)) for p in src.rglob("*")}
    dirs = [src, *[p for p in src.rglob("*") if p.is_dir()]]
    for d in dirs:
        d.chmod(0o555)
    try:
        migrate_home(src, home)
    finally:
        for d in dirs:
            d.chmod(0o755)
    assert {str(p.relative_to(src)) for p in src.rglob("*")} == before
    copy = sqlite3.connect(home / "data" / "tickersentinel.sqlite3")
    try:
        assert [r[0] for r in copy.execute("SELECT symbol FROM alerts ORDER BY id")] == ["MU", "SNDK"]
    finally:
        copy.close()


def test_migrated_and_initialized_files_stay_writable(tmp_path):
    """源目录里的文件是只读的（备份盘、chmod a-w 过；app 包里的示例配置）：拷过来的副本照样可写，
    否则之后 /scope、网页灵敏度页写不回配置。"""
    src, home = tmp_path / "old_home", tmp_path / "home"
    make_source(src)
    files = [p for p in src.rglob("*") if p.is_file()]
    for f in files:
        f.chmod(0o444)
    try:
        migrate_home(src, home)
    finally:
        for f in files:
            f.chmod(0o644)
    for rel in ("config.local/settings.yaml", "config.local/themes/memory.yaml", "data/scope_candidates/LITE.json"):
        assert (home / rel).stat().st_mode & stat.S_IWUSR, rel
    assert stat.S_IMODE((home / ".env").stat().st_mode) == 0o600

    example, home2 = tmp_path / "example", tmp_path / "home2"
    (example / "themes").mkdir(parents=True)
    for rel in ("settings.yaml", "assets.yaml", "themes/optics.yaml"):
        (example / rel).write_text("x: 1\n", encoding="utf-8")
        (example / rel).chmod(0o444)
    init_home(home2, example_dir=example)
    for rel in ("settings.yaml", "assets.yaml", "themes/optics.yaml"):
        assert (home2 / "config" / rel).stat().st_mode & stat.S_IWUSR, rel


def test_migrate_database_failure_is_clean_and_retryable(tmp_path, capsys):
    """拷库失败（源库坏了）：一行说明（HomeError / 退出码 1），目标里不留 0 字节的主库；修好后重跑能搬完。"""
    src, home = tmp_path / "old_home", tmp_path / "home"
    make_source(src, checkout=False)
    good = (src / "data" / "tickersentinel.sqlite3").read_bytes()
    (src / "data" / "tickersentinel.sqlite3").write_bytes(b"not a database" * 200)
    with pytest.raises(HomeError, match="拷数据库失败"):
        migrate_home(src, home)
    assert not (home / "data" / "tickersentinel.sqlite3").exists()
    assert not [p for p in (home / "data").rglob("*") if ".tmp-" in p.name]
    with pytest.raises(SystemExit, match="拷数据库失败"):  # 命令行：一行说明，不是回溯
        cli.main(["migrate", "--from", str(src), "--home", str(home)])
    (src / "data" / "tickersentinel.sqlite3").write_bytes(good)
    lines = migrate_home(src, home)
    assert (home / "data" / "tickersentinel.sqlite3").is_file()
    assert any(".env：数据目录里已有、和源目录的一样" in line for line in lines)


def test_migrate_same_directory_spelled_differently(tmp_path):
    """同一个目录换个大小写（APFS 默认不区分）：认得出是同一个，拒绝；--force 也不会去改源目录的 .env。"""
    src = tmp_path / "Old_Home"
    make_source(src, checkout=False)
    other = Path(str(src).lower())
    if not other.exists():  # 区分大小写的文件系统（CI 的 Linux）：本来就是两个目录，这条不适用
        return
    env_before = (src / ".env").read_bytes()
    for force in (False, True):
        with pytest.raises(HomeError, match="同一个"):
            migrate_home(src, other, force=force)
    assert (src / ".env").read_bytes() == env_before and not list(src.glob(".env.bak-*"))
