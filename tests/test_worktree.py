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
