"""build.py --install（Installer）：用假的 launchctl / 外壳 / ditto / codesign 测替换 app 与停 / 启服务的顺序和失败时的回滚。

不碰真的 /Applications、LaunchAgents：app 是 tmp_path 下的假目录，外部命令全由 FakeSystem 模拟。
"""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "packaging" / "macos" / "build.py"


@pytest.fixture(scope="module")
def build():
    spec = importlib.util.spec_from_file_location("tsen_build_script_install", BUILD)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_app(path: Path, marker: str) -> Path:
    exe = path / "Contents" / "MacOS" / "TickerSentinel"
    exe.parent.mkdir(parents=True)
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    (path / "Contents" / "marker").write_text(marker, encoding="utf-8")
    return path


def marker(app: Path) -> str:
    return (app / "Contents" / "marker").read_text(encoding="utf-8")


class FakeSystem:
    """launchd 里有没有加载服务、服务是哪个 app 起的；外壳的 --cli 按 app 包里的 marker 认是新的还是旧的。"""

    def __init__(self, *, loaded=False, running="old", fail_start=(), fail_stop=(), bad_sig=(), fail_ditto=False, gui=()):
        self.loaded, self.running = loaded, running if loaded else None
        self.fail_start, self.fail_stop, self.bad_sig = set(fail_start), set(fail_stop), set(bad_sig)
        self.fail_ditto, self.gui = fail_ditto, list(gui)
        self.calls: list[tuple] = []
        self.envs: list[dict] = []

    def __call__(self, cmd, env=None):
        cmd = [str(c) for c in cmd]
        ok = subprocess.CompletedProcess(cmd, 0, "", "")
        bad = subprocess.CompletedProcess(cmd, 1, "", "失败")
        if cmd[0] == "launchctl":
            return ok if self.loaded else subprocess.CompletedProcess(cmd, 113, "", "")
        if cmd[0] == "ps":
            return subprocess.CompletedProcess(cmd, 0, "\n".join(self.gui), "")
        if cmd[0] == "codesign":
            app = Path(cmd[-1])
            self.calls.append(("codesign", marker(app)))
            return bad if marker(app) in self.bad_sig else ok
        if cmd[0] == "ditto":
            if self.fail_ditto:
                Path(cmd[2]).mkdir(parents=True)  # 拷到一半
                return bad
            shutil.copytree(cmd[1], cmd[2], symlinks=True)
            return ok
        if cmd[0] == "open":
            self.calls.append(("open", cmd[1]))
            return ok
        # 外壳：<app>/Contents/MacOS/TickerSentinel --cli <命令> [--home DIR]
        app = Path(cmd[0]).parents[2]
        which, command = marker(app), cmd[2]
        self.envs.append(dict(env or {}))
        self.calls.append((command, which))
        if command == "stop":
            if which in self.fail_stop:
                return bad
            self.loaded, self.running = False, None
            return ok
        if command == "start":
            self.loaded, self.running = True, which
            return ok
        if command == "status":
            return ok if self.loaded and self.running not in self.fail_start else subprocess.CompletedProcess(cmd, 3, "{}", "")
        raise AssertionError(cmd)


def installer(build, tmp_path, system, **kw):
    clock = iter(range(0, 10_000, 5))
    return build.Installer(tmp_path / "dist" / "TickerSentinel.app", tmp_path / "Applications" / "TickerSentinel.app",
                           runner=system, sleep=lambda s: None, clock=lambda: next(clock), start_timeout=30, **kw)


@pytest.fixture()
def apps(tmp_path):
    make_app(tmp_path / "dist" / "TickerSentinel.app", "new")
    (tmp_path / "Applications").mkdir()
    return tmp_path


def leftovers(tmp_path: Path) -> list[str]:
    return sorted(p.name for p in (tmp_path / "Applications").iterdir() if p.name.startswith("."))


def test_upgrade_restarts_running_service_with_new_app(build, apps):
    make_app(apps / "Applications" / "TickerSentinel.app", "old")
    system = FakeSystem(loaded=True)
    msg = installer(build, apps, system).install()
    assert "重新启动" in msg
    assert marker(apps / "Applications" / "TickerSentinel.app") == "new"
    shell = [c for c in system.calls if c[0] in ("stop", "start")]
    assert shell == [("stop", "old"), ("start", "new")]  # 用旧外壳停、新外壳启
    assert system.running == "new"
    assert leftovers(apps) == []  # 临时副本和备份都删了


def test_upgrade_without_running_service_only_swaps(build, apps):
    make_app(apps / "Applications" / "TickerSentinel.app", "old")
    system = FakeSystem(loaded=False)
    msg = installer(build, apps, system).install()
    assert "没有启动" in msg
    assert marker(apps / "Applications" / "TickerSentinel.app") == "new"
    assert not [c for c in system.calls if c[0] in ("stop", "start")]
    assert not system.loaded and leftovers(apps) == []


def test_fresh_install(build, apps):
    installer(build, apps, FakeSystem()).install()
    assert marker(apps / "Applications" / "TickerSentinel.app") == "new"
    assert leftovers(apps) == []


def test_new_version_fails_to_start_rolls_back(build, apps):
    make_app(apps / "Applications" / "TickerSentinel.app", "old")
    system = FakeSystem(loaded=True, fail_start={"new"})
    with pytest.raises(build.BuildError, match="换回旧版本"):
        installer(build, apps, system).install()
    assert marker(apps / "Applications" / "TickerSentinel.app") == "old"
    assert system.running == "old"  # 旧版本的服务又起来了
    assert [c for c in system.calls if c[0] in ("stop", "start")] == [
        ("stop", "old"), ("start", "new"), ("stop", "new"), ("start", "old")]
    assert leftovers(apps) == []


def test_stop_failure_leaves_everything_untouched(build, apps):
    make_app(apps / "Applications" / "TickerSentinel.app", "old")
    system = FakeSystem(loaded=True, fail_stop={"old"})
    with pytest.raises(build.BuildError, match="停止盯盘失败"):
        installer(build, apps, system).install()
    assert marker(apps / "Applications" / "TickerSentinel.app") == "old"
    assert system.loaded and system.running == "old"
    assert not [c for c in system.calls if c[0] == "start"]
    assert leftovers(apps) == []


@pytest.mark.parametrize("failure", ["bad_sig", "ditto"])
def test_copy_failure_changes_nothing(build, apps, failure):
    make_app(apps / "Applications" / "TickerSentinel.app", "old")
    kw = {"bad_sig": {"new"}} if failure == "bad_sig" else {"fail_ditto": True}
    system = FakeSystem(loaded=True, **kw)
    with pytest.raises(build.BuildError):
        installer(build, apps, system).install()
    assert marker(apps / "Applications" / "TickerSentinel.app") == "old"
    assert system.loaded and not [c for c in system.calls if c[0] in ("stop", "start")]
    assert leftovers(apps) == []


def test_swap_failure_restarts_old_service(build, apps, monkeypatch):
    make_app(apps / "Applications" / "TickerSentinel.app", "old")
    system = FakeSystem(loaded=True)
    real_rename = build.os.rename

    def rename(src, dst):
        if ".installing-" in str(src):
            raise OSError("模拟 rename 失败")
        return real_rename(src, dst)

    monkeypatch.setattr(build.os, "rename", rename)
    with pytest.raises(OSError):
        installer(build, apps, system).install()
    assert marker(apps / "Applications" / "TickerSentinel.app") == "old"
    assert system.running == "old"
    assert leftovers(apps) == []


def test_leftovers_from_interrupted_install_are_cleaned(build, apps):
    make_app(apps / "Applications" / "TickerSentinel.app", "old")
    make_app(apps / "Applications" / ".TickerSentinel.app.installing-1", "junk")
    make_app(apps / "Applications" / ".TickerSentinel.app.previous-1", "junk")
    installer(build, apps, FakeSystem()).install()
    assert leftovers(apps) == []


def test_missing_app_with_backup_is_refused(build, apps):
    make_app(apps / "Applications" / ".TickerSentinel.app.previous-1", "old")
    with pytest.raises(build.BuildError, match="备份"):
        installer(build, apps, FakeSystem()).install()
    assert leftovers(apps) == [".TickerSentinel.app.previous-1"]  # 不猜，原样留着


def test_production_label_strips_shell_overrides(build, apps, monkeypatch):
    make_app(apps / "Applications" / "TickerSentinel.app", "old")
    for key in ("TSEN_LAUNCHD_LABEL", "TSEN_PYTHON", "TSEN_CLI_DIR"):
        monkeypatch.setenv(key, "x")
    system = FakeSystem(loaded=True)
    installer(build, apps, system).install()
    assert system.envs and all(not ({"TSEN_LAUNCHD_LABEL", "TSEN_PYTHON", "TSEN_CLI_DIR"} & set(e)) for e in system.envs)
    assert build.PRODUCTION_LABEL == "io.github.fengchaoya.tickersentinel.monitor"


def test_test_label_and_home_are_passed(build, apps):
    make_app(apps / "Applications" / "TickerSentinel.app", "old")
    seen = []
    system = FakeSystem(loaded=True)

    def runner(cmd, env=None):
        seen.append([str(c) for c in cmd])
        return system(cmd, env)

    installer(build, apps, runner, label="io.example.test", home="/tmp/h").install()
    assert all(e.get("TSEN_LAUNCHD_LABEL") == "io.example.test" for e in system.envs)
    shell_cmds = [c for c in seen if "--cli" in c]
    assert shell_cmds and all(c[-2:] == ["--home", "/tmp/h"] for c in shell_cmds)
    assert any(c[:2] == ["launchctl", "print"] and c[2].endswith("/io.example.test") for c in seen)


def test_open_gui_is_closed_and_reopened(build, apps, monkeypatch):
    dest = make_app(apps / "Applications" / "TickerSentinel.app", "old")
    exe = dest / "Contents" / "MacOS" / "TickerSentinel"
    system = FakeSystem(loaded=True, gui=[f"4242 {exe}", f"4243 {exe} --cli status", "1 /sbin/launchd"])
    killed = []

    def kill(pid, sig):
        killed.append(pid)
        system.gui = []

    monkeypatch.setattr(build.os, "kill", kill)
    installer(build, apps, system).install()
    assert killed == [4242]  # 只关窗口，不碰 --cli 进程
    assert ("open", str(dest)) in system.calls


def test_install_refused_in_worktree(build, tmp_path, monkeypatch):
    (tmp_path / ".git").write_text("gitdir: /x/.git/worktrees/y\n", encoding="utf-8")
    monkeypatch.setattr(build, "ROOT", tmp_path)
    monkeypatch.setattr(build.sys, "platform", "darwin")
    monkeypatch.setattr(build, "read_version", lambda *a: pytest.fail("worktree 里不该开始构建"))
    assert build.main(["--install"]) == 2
