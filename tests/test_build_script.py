"""packaging/macos/build.py 里不用真的打包也能测的部分（只用标准库，CI 的 Linux 上也能跑）。"""

from __future__ import annotations

import importlib.util
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "packaging" / "macos" / "build.py"
LAUNCH_AGENT_SWIFT = ROOT / "packaging" / "macos" / "Sources" / "TickerSentinelCore" / "LaunchAgent.swift"


@pytest.fixture(scope="module")
def build():
    spec = importlib.util.spec_from_file_location("tsen_build_script", BUILD)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _swift_fixed_env() -> dict[str, str]:
    text = LAUNCH_AGENT_SWIFT.read_text(encoding="utf-8")
    body = re.search(r"public static func fixed\(home: String\) -> \[String: String\] \{(.*?)\n    \}", text, re.S)
    assert body, "LaunchAgent.swift 里找不到 KernelEnvironment.fixed"
    pairs = dict(re.findall(r'"([A-Z_]+)":\s*"([^"]*)"', body.group(1)))
    assert pairs.pop("TICKERSENTINEL_HOME", None) is None  # 值是变量 home，不是字面量
    return pairs


def test_smoke_env_matches_swift_kernel_environment(build):
    """冒烟按外壳调内核的环境跑（不另外清理），才测得出 app 自己的环境漏了哪一项。"""
    swift = _swift_fixed_env()
    assert swift == build.KERNEL_FIXED_ENV
    assert swift["PYTHONNOUSERSITE"] == "1" and swift["PYTHONSAFEPATH"] == "1"


def test_app_env_does_not_hide_missing_settings(build, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", "/evil")
    monkeypatch.setenv("TICKERSENTINEL_SETTINGS", "x.yaml")
    monkeypatch.setenv("PYTHONNOUSERSITE", "")  # 外壳不替用户设的值兜底：只靠 KERNEL_FIXED_ENV
    env = build.app_env(HOME="/fake")
    assert "PYTHONPATH" not in env and "TICKERSENTINEL_SETTINGS" not in env
    assert env["HOME"] == "/fake"
    for k, v in build.KERNEL_FIXED_ENV.items():
        assert env[k] == v


def test_hdiutil_create_retries_then_succeeds(build, tmp_path, monkeypatch):
    out = tmp_path / "x.dmg"
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        if len(calls) < 3:
            out.write_bytes(b"half")  # 失败时留下半截的镜像
            return subprocess.CompletedProcess(cmd, 1, "", "hdiutil: create failed - Resource busy")
        out.write_bytes(b"ok")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(build, "run", fake_run)
    monkeypatch.setattr(build.time, "sleep", lambda s: None)
    build.hdiutil_create(["hdiutil", "create", str(out)], out, attempts=5, delay=0)
    assert len(calls) == 3 and out.read_bytes() == b"ok"


def test_hdiutil_create_gives_up(build, tmp_path, monkeypatch):
    out = tmp_path / "x.dmg"

    def fake_run(cmd, **kw):
        out.write_bytes(b"half")
        return subprocess.CompletedProcess(cmd, 1, "", "Resource busy")

    monkeypatch.setattr(build, "run", fake_run)
    monkeypatch.setattr(build.time, "sleep", lambda s: None)
    with pytest.raises(build.BuildError, match="3 次"):
        build.hdiutil_create(["hdiutil", "create", str(out)], out, attempts=3, delay=0)
    assert not out.exists()  # 不留半截的镜像


def test_failed_dmg_leaves_no_stale_dmg(build, tmp_path, monkeypatch):
    """dist/ 里的 app 已经换成新的：DMG 失败时同名的旧 DMG 和它对不上，删掉；成功时才换到正式文件名。"""
    dist, work = tmp_path / "dist", tmp_path / "work"
    dist.mkdir()
    monkeypatch.setattr(build, "DIST", dist)
    monkeypatch.setattr(build, "WORK", work)
    monkeypatch.setattr(build, "need", lambda tool: tool)
    app = dist / "TickerSentinel.app"
    app.mkdir()
    old = build.dmg_path("9.9.9")
    old.write_bytes(b"old dmg")

    def failing_run(cmd, **kw):
        if cmd[0] == "ditto":
            Path(cmd[2]).mkdir(parents=True)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        raise build.BuildError("hdiutil verify 失败")

    monkeypatch.setattr(build, "run", failing_run)
    monkeypatch.setattr(build, "hdiutil_create", lambda cmd, out, **kw: out.write_bytes(b"new"))
    with pytest.raises(build.BuildError):
        build.make_dmg("9.9.9", app)
    assert not old.exists() and not list(work.glob("*.partial.dmg")) and not (work / "dmg").exists()

    def ok_run(cmd, **kw):
        if cmd[0] == "ditto":
            Path(cmd[2]).mkdir(parents=True)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(build, "run", ok_run)
    assert build.make_dmg("9.9.9", app) == old and old.read_bytes() == b"new"


def test_publish_app_replaces_dist_copy(build, tmp_path):
    staged = tmp_path / "stage" / "TickerSentinel.app"
    (staged / "Contents").mkdir(parents=True)
    (staged / "Contents" / "new").write_text("n")
    final = tmp_path / "dist" / "TickerSentinel.app"
    (final / "Contents").mkdir(parents=True)
    (final / "Contents" / "old").write_text("o")
    build.publish_app(staged, final)
    assert (final / "Contents" / "new").is_file() and not (final / "Contents" / "old").exists() and not staged.exists()


def test_build_assembles_in_stage_not_dist(build):
    """组装、签名、冒烟都在 .build-app/stage/ 里：中途失败不在 dist/ 留半成品；DMG 在冒烟之后。"""
    assert build.STAGE_APP.parent.parent == build.WORK and build.STAGE_APP.name == build.APP.name
    src = BUILD.read_text(encoding="utf-8")
    main = src[src.index("def main("):]
    assert main.index("smoke(STAGE_APP") < main.index("publish_app(") < main.index("make_dmg(")
    assert "assemble(binary, version, STAGE_APP)" in main and "sign(STAGE_APP)" in main


def test_dev_python_resolution(build, tmp_path):
    """--update-lock 的开发环境：环境变量 > 仓库根目录的 .venv > worktree 时主检出的 .venv；代码里不写作者的绝对路径。"""
    assert "/Users/" not in BUILD.read_text(encoding="utf-8")
    assert build.dev_python(tmp_path, env={"TSEN_DEV_PYTHON": "~/x/python"}) == Path("~/x/python").expanduser()
    own = tmp_path / ".venv" / "bin" / "python"
    own.parent.mkdir(parents=True)
    own.write_text("", encoding="utf-8")
    assert build.dev_python(tmp_path, env={}) == own


def test_dev_python_borrows_main_checkout_venv_in_worktree(build, tmp_path):
    main, wt = tmp_path / "main", tmp_path / "wt"
    main.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(main)], check=True)
    subprocess.run(["git", "-C", str(main), "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q",
                    "--allow-empty", "-m", "init"], check=True)
    subprocess.run(["git", "-C", str(main), "worktree", "add", "-q", str(wt)], check=True)
    py = main / ".venv" / "bin" / "python"
    py.parent.mkdir(parents=True)
    py.write_text("", encoding="utf-8")
    assert build.dev_python(wt, env={}).resolve() == py.resolve()
    assert build.dev_python(tmp_path / "nowhere", env={}) == tmp_path / "nowhere" / ".venv" / "bin" / "python"


def test_built_app_is_hidden_from_spotlight(build):
    """构建产物放在 .noindex 结尾的文件夹里：Spotlight 只搜得到 /Applications 里那个，不会误开构建产物去控制正式服务。"""
    assert build.APP.parent.name.endswith(".noindex") and build.APP.parent.parent == build.DIST
    assert build.LEGACY_APP == build.DIST / build.APP.name


def test_legacy_dist_app_is_removed(build, tmp_path, monkeypatch):
    legacy = tmp_path / "dist" / "TickerSentinel.app"
    (legacy / "Contents").mkdir(parents=True)
    build.remove_legacy_app(legacy)
    assert not legacy.exists()
    build.remove_legacy_app(legacy)  # 没有时什么都不做

    work, app = tmp_path / "work", tmp_path / "dist" / "app.noindex" / "TickerSentinel.app"
    for p in (work, app, legacy):
        p.mkdir(parents=True)
    monkeypatch.setattr(build, "WORK", work)
    monkeypatch.setattr(build, "APP", app)
    monkeypatch.setattr(build, "LEGACY_APP", legacy)
    monkeypatch.setattr(build, "DIST", tmp_path / "dist")
    build.clean()
    assert not work.exists() and not app.exists() and not legacy.exists()
