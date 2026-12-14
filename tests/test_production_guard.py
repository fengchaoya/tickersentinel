"""production_guard：项目文件夹里启动 tsen run / web、app 的正式服务又在跑时，run 拒绝、web 提醒。

正式服务“在跑”用同一进程里另开的 flock 模拟（runlock.single_instance：不同的打开文件描述之间 flock 照样互斥）；
正式数据目录、项目文件夹都是 tmp_path 下的假目录。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tickersentinel import cli, production_guard, runlock


def make_checkout(root: Path, *, worktree: bool = False) -> Path:
    """假的源码检出：返回 code_dir（<检出>/src/tickersentinel）。worktree 的 .git 是文件，主检出的是目录。"""
    code = root / "src" / "tickersentinel"
    code.mkdir(parents=True)
    (root / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
    if worktree:
        (root / ".git").write_text("gitdir: /elsewhere/.git/worktrees/x\n", encoding="utf-8")
    else:
        (root / ".git").mkdir()
    return code


@pytest.fixture()
def prod(tmp_path):
    home = tmp_path / "Application Support" / "TickerSentinel"
    (home / "data").mkdir(parents=True)
    return home


def held(prod: Path):
    return runlock.single_instance(runlock.lock_path(prod / "data" / "tickersentinel.sqlite3"))


def test_run_refused_when_production_service_runs(tmp_path, settings, prod):
    code = make_checkout(tmp_path / "repo")
    with held(prod):
        with pytest.raises(production_guard.DuplicateRunError, match="app 的盯盘服务正在运行") as exc:
            production_guard.check(settings, cmd="run", env={}, code_dir=code, production_home=prod)
    text = str(exc.value)
    assert str(prod) in text and production_guard.ALLOW_ENV in text and "tsen sandbox" in text


def test_allow_env_lets_run_start_with_warning(tmp_path, settings, prod):
    code = make_checkout(tmp_path / "repo")
    with held(prod):
        note = production_guard.check(settings, cmd="run", env={production_guard.ALLOW_ENV: "1"}, code_dir=code,
                                      production_home=prod)
    assert note and "照样启动" in note


def test_web_only_warns(tmp_path, settings, prod):
    code = make_checkout(tmp_path / "repo")
    with held(prod):
        note = production_guard.check(settings, cmd="web", env={}, code_dir=code, production_home=prod)
    assert note and "不是正式数据" in note


def test_nothing_when_service_not_running(tmp_path, settings, prod):
    code = make_checkout(tmp_path / "repo")
    with held(prod):
        pass  # 跑过、已经退出：锁文件还在，但没人持着
    assert (prod / "data" / "tickersentinel.sqlite3.run.lock").exists()
    assert production_guard.check(settings, cmd="run", env={}, code_dir=code, production_home=prod) is None


def test_probe_does_not_write_production_home(tmp_path, settings, prod):
    code = make_checkout(tmp_path / "repo")
    before = sorted(p.name for p in (prod / "data").iterdir())
    assert production_guard.check(settings, cmd="run", env={}, code_dir=code, production_home=prod) is None
    assert sorted(p.name for p in (prod / "data").iterdir()) == before == []
    assert production_guard.check(settings, cmd="run", env={}, code_dir=code, production_home=tmp_path / "nope") is None


@pytest.mark.parametrize("cmd", ["tick", "brief", "replay", "check", "ask", "export"])
def test_other_commands_not_guarded(tmp_path, settings, prod, cmd):
    code = make_checkout(tmp_path / "repo")
    with held(prod):
        assert production_guard.check(settings, cmd=cmd, env={}, code_dir=code, production_home=prod) is None


def test_worktree_and_installed_code_not_guarded(tmp_path, settings, prod):
    """worktree 有自己的保护（不连飞书）；wheel 安装（app 自带的 python、uv tool）用的就是正式数据目录，交给 runlock。"""
    wt = make_checkout(tmp_path / "wt", worktree=True)
    wheel = tmp_path / "site-packages" / "tickersentinel"
    wheel.mkdir(parents=True)
    with held(prod):
        for code in (wt, wheel):
            assert production_guard.check(settings, cmd="run", env={}, code_dir=code, production_home=prod) is None


def test_same_database_left_to_runlock(tmp_path, settings, prod):
    """这个进程用的就是正式库（例如 TICKERSENTINEL_HOME 指着 app 的数据目录）：同一个库由 runlock 报“已经在运行”。"""
    code = make_checkout(tmp_path / "repo")
    settings.storage.sqlite_path = str(prod / "data" / "tickersentinel.sqlite3")
    with held(prod):
        assert production_guard.check(settings, cmd="run", env={}, code_dir=code, production_home=prod) is None


def test_cli_main_refuses_run(tmp_path, settings, prod, monkeypatch):
    """接到 cli.main 里：拒绝时退出并打印说明，不进 dispatch。"""
    monkeypatch.setattr(cli, "load_settings", lambda *a, **k: settings)
    monkeypatch.setattr(production_guard, "_checkout_not_worktree", lambda code_dir: True)
    monkeypatch.setattr(production_guard.paths, "production_home", lambda **k: prod)
    monkeypatch.delenv(production_guard.ALLOW_ENV, raising=False)

    async def no_dispatch(*a, **k):
        pytest.fail("被拒绝时不该进 dispatch")

    monkeypatch.setattr(cli, "dispatch", no_dispatch)
    with held(prod):
        with pytest.raises(SystemExit) as exc:
            cli.main(["run"])
    assert "app 的盯盘服务正在运行" in str(exc.value.code)


def test_submodule_and_tarball_checkouts_guarded(tmp_path, settings, prod):
    """是不是 worktree 和 worktree.protect 同一个判断（worktree.main_checkout）：子模块的 .git 也是文件但指向 .git/modules/，
    worktree.protect 不管它，这里就得管；没有 .git 的源码包（GitHub 下载的 zip）同样算项目文件夹。"""
    sub = make_checkout(tmp_path / "sub")
    (tmp_path / "sub" / ".git").rmdir()
    (tmp_path / "sub" / ".git").write_text("gitdir: ../outer/.git/modules/tickersentinel\n", encoding="utf-8")
    tarball = make_checkout(tmp_path / "zip")
    (tmp_path / "zip" / ".git").rmdir()
    with held(prod):
        for code in (sub, tarball):
            with pytest.raises(production_guard.DuplicateRunError):
                production_guard.check(settings, cmd="run", env={}, code_dir=code, production_home=prod)


def test_worktree_detection_matches_worktree_protect(tmp_path, settings, prod):
    """真正的 worktree（.git 文件指向 <主目录>/.git/worktrees/<名字>）不查，交给 worktree.protect。"""
    main = tmp_path / "main"
    (main / ".git" / "worktrees" / "wt").mkdir(parents=True)
    code = make_checkout(tmp_path / "wt")
    (tmp_path / "wt" / ".git").rmdir()
    (tmp_path / "wt" / ".git").write_text(f"gitdir: {main / '.git' / 'worktrees' / 'wt'}\n", encoding="utf-8")
    assert production_guard.worktree.main_checkout(tmp_path / "wt") is not None
    with held(prod):
        assert production_guard.check(settings, cmd="run", env={}, code_dir=code, production_home=prod) is None


def test_configured_database_outside_data_dir(tmp_path, settings, prod, monkeypatch):
    """正式配置把库挪了位置（.env 的 TICKERSENTINEL_SETTINGS 指向 config.local/，storage.sqlite_path 不在 data/ 下）：照样认得出。"""
    monkeypatch.delenv("TICKERSENTINEL_SETTINGS", raising=False)
    code = make_checkout(tmp_path / "repo")
    (prod / ".env").write_text("TICKERSENTINEL_SETTINGS=config.local/settings.yaml\n", encoding="utf-8")
    (prod / "config.local").mkdir()
    (prod / "config.local" / "settings.yaml").write_text("storage:\n  sqlite_path: db/main.sqlite3\n", encoding="utf-8")
    lock = runlock.lock_path(prod / "db" / "main.sqlite3")
    assert production_guard.production_locks(prod) == [lock]
    with runlock.single_instance(lock):
        with pytest.raises(production_guard.DuplicateRunError) as exc:
            production_guard.check(settings, cmd="run", env={}, code_dir=code, production_home=prod)
    assert str(lock) in str(exc.value) and str(prod) in str(exc.value)
    assert "TICKERSENTINEL_SETTINGS" not in os.environ  # 只读 .env，不写进本进程的环境变量


def test_broken_production_config_still_checks_data_dir(tmp_path, settings, prod):
    code = make_checkout(tmp_path / "repo")
    (prod / "config").mkdir()
    (prod / "config" / "settings.yaml").write_text("storage: [unclosed\n", encoding="utf-8")
    with held(prod):
        with pytest.raises(production_guard.DuplicateRunError):
            production_guard.check(settings, cmd="run", env={}, code_dir=code, production_home=prod)


def test_defaults_isolated_from_real_app_home(settings, monkeypatch):
    """不注入 production_home 时走 paths.production_home()：conftest 把它指到临时目录，CI（主检出，.git 是目录）上
    走到 cli.main(["run" / "web"]) 的测试也不会被开发机上真在跑的 app 拦住。"""
    from tickersentinel import paths

    monkeypatch.setattr(production_guard, "_checkout_not_worktree", lambda code_dir: True)
    assert not paths.is_within(paths.production_home(), Path.home() / "Library")
    assert production_guard.check(settings, cmd="run", env={}) is None


def test_cli_main_web_warns_and_continues(tmp_path, settings, prod, monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_settings", lambda *a, **k: settings)
    monkeypatch.setattr(production_guard, "_checkout_not_worktree", lambda code_dir: True)
    monkeypatch.setattr(production_guard.paths, "production_home", lambda **k: prod)
    monkeypatch.setattr(cli.worktree, "protect", lambda *a, **k: None)
    seen = []

    async def fake_dispatch(args, s):
        seen.append(args.cmd)

    monkeypatch.setattr(cli, "dispatch", fake_dispatch)
    monkeypatch.setattr(cli, "setup_logging", lambda *a, **k: None)
    with held(prod):
        cli.main(["web", "--no-open"])
    assert seen == ["web"] and "不是正式数据" in capsys.readouterr().err
