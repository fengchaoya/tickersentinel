"""paths.py：数据目录（HOME）的解析、平台默认目录、示例配置的位置（docs/macos-app.md §2.3、§3.1、§3.2）。全部用临时目录搭的假检出。"""

from __future__ import annotations

from pathlib import Path

import pytest

from tickersentinel import config, paths


def fake_checkout(root: Path) -> Path:
    """<root>/pyproject.toml + <root>/src/tickersentinel/ + config/ + .env.example；返回代码目录。"""
    code = root / "src" / "tickersentinel"
    code.mkdir(parents=True)
    (root / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
    (root / "config" / "themes").mkdir(parents=True)
    (root / "config" / "settings.yaml").write_text("timezone: UTC\n", encoding="utf-8")
    (root / ".env.example").write_text("FINNHUB_API_KEY=\n", encoding="utf-8")
    return code


def fake_site_packages(root: Path, *, packaged: bool) -> Path:
    """wheel 安装后的样子：site-packages/tickersentinel/（packaged=True 时带 example_config/）。"""
    code = root / "lib" / "python3.12" / "site-packages" / "tickersentinel"
    code.mkdir(parents=True)
    if packaged:
        ex = code / paths.EXAMPLE_DIR_NAME
        (ex / "themes").mkdir(parents=True)
        (ex / "settings.yaml").write_text("timezone: UTC\n", encoding="utf-8")
        (ex / paths.EXAMPLE_ENV_NAME).write_text("FINNHUB_API_KEY=\n", encoding="utf-8")
    return code


# ───────── HOME 的优先级 ─────────

def test_env_var_wins_over_checkout(tmp_path):
    code = fake_checkout(tmp_path / "repo")
    home = tmp_path / "elsewhere"
    assert paths.resolve_home(env={paths.HOME_ENV: str(home)}, code_dir=code) == home


def test_env_var_relative_and_tilde(tmp_path, monkeypatch):
    code = fake_checkout(tmp_path / "repo")
    monkeypatch.chdir(tmp_path)
    assert paths.resolve_home(env={paths.HOME_ENV: "rel/home"}, code_dir=code) == tmp_path / "rel" / "home"
    monkeypatch.setenv("HOME", str(tmp_path / "u"))
    assert paths.resolve_home(env={paths.HOME_ENV: "~/h"}, code_dir=code) == tmp_path / "u" / "h"


def test_source_checkout_is_home_when_no_env(tmp_path):
    root = tmp_path / "repo"
    code = fake_checkout(root)
    assert paths.source_checkout(code) == root
    assert paths.is_source_checkout(code)
    assert paths.resolve_home(env={}, code_dir=code) == root
    assert paths.resolve_home(env={paths.HOME_ENV: ""}, code_dir=code) == root  # 空值等于没设


def test_wheel_install_uses_platform_default(tmp_path, monkeypatch):
    code = fake_site_packages(tmp_path / "venv", packaged=True)
    monkeypatch.setenv("HOME", str(tmp_path / "u"))
    assert not paths.is_source_checkout(code)
    assert paths.resolve_home(env={}, code_dir=code) == paths.app_home_default(env={})


def test_src_dir_without_pyproject_is_not_a_checkout(tmp_path):
    code = tmp_path / "x" / "src" / "tickersentinel"
    code.mkdir(parents=True)
    assert paths.source_checkout(code) is None


@pytest.mark.parametrize(("platform", "env", "expected"), [
    ("darwin", {}, "u/Library/Application Support/TickerSentinel"),
    ("linux", {}, "u/.local/share/tickersentinel"),
    ("linux", {"XDG_DATA_HOME": "/xdg"}, "/xdg/tickersentinel"),
    ("linux", {"XDG_DATA_HOME": "relative/xdg"}, "u/.local/share/tickersentinel"),  # XDG：相对路径无效
    ("win32", {"APPDATA": "/appdata"}, "/appdata/TickerSentinel"),
    ("win32", {}, "u/AppData/Roaming/TickerSentinel"),
])
def test_app_home_default(tmp_path, platform, env, expected):
    got = paths.app_home_default(platform=platform, env=env, user_home=tmp_path / "u")
    want = Path(expected) if expected.startswith("/") else tmp_path / expected
    assert got == want


def test_logs_dir_and_log_file(tmp_path):
    assert paths.logs_dir(tmp_path) == tmp_path / "logs"
    assert paths.log_file(tmp_path) == tmp_path / "logs" / "tsen.log"


def test_project_root_is_resolved_home():
    """config.PROJECT_ROOT 沿用名字，值是 paths.HOME；测试在源码检出里跑（没设 TICKERSENTINEL_HOME 时就是这份检出，开发时行为不变）。"""
    assert config.PROJECT_ROOT == paths.HOME
    assert config.DEFAULT_SETTINGS == paths.HOME / "config" / "settings.yaml"
    checkout = paths.source_checkout()
    assert checkout is not None and Path(__file__).resolve().is_relative_to(checkout)


# ───────── 示例配置的位置 ─────────

def test_example_config_prefers_package(tmp_path):
    code = fake_site_packages(tmp_path / "venv", packaged=True)
    assert paths.example_config_dir(code) == code / "example_config"
    assert paths.example_env_file(code) == code / "example_config" / "env.example"


def test_example_config_falls_back_to_checkout(tmp_path):
    root = tmp_path / "repo"
    code = fake_checkout(root)
    assert paths.example_config_dir(code) == root / "config"
    assert paths.example_env_file(code) == root / ".env.example"


def test_example_config_missing_raises(tmp_path):
    code = fake_site_packages(tmp_path / "venv", packaged=False)
    with pytest.raises(FileNotFoundError, match="示例配置"):
        paths.example_config_dir(code)
    with pytest.raises(FileNotFoundError, match=".env 模板"):
        paths.example_env_file(code)


def test_real_example_config_is_the_repo_config():
    """开发时（editable / PYTHONPATH=src）用的就是仓库根目录的 config/ 和 .env.example：唯一的一份。"""
    root = paths.source_checkout()
    assert paths.example_config_dir() == root / "config"
    assert paths.example_env_file() == root / ".env.example"
    assert (paths.example_config_dir() / "themes").is_dir()


def test_repo_config_has_only_files_setup_py_packs():
    """setup.py 打 wheel 时只拷 config/ 的 settings.yaml、assets.yaml、themes/*.yaml 和 .env.example：
    config/ 里出现别的文件（子目录、别的扩展名）时，wheel 里会少掉它，这里提醒同时改 setup.py。"""
    root = paths.source_checkout()
    files = {str(p.relative_to(root / "config")) for p in (root / "config").rglob("*")
             if p.is_file() and "__pycache__" not in p.parts and p.name != ".DS_Store"}
    allowed = {"settings.yaml", "assets.yaml"}
    extra = {f for f in files if f not in allowed and not (f.startswith("themes/") and f.count("/") == 1 and f.endswith(".yaml"))}
    assert not extra, f"setup.py 不会把这些文件拷进 wheel：{extra}"
    assert allowed <= files and any(f.startswith("themes/") for f in files)
    assert (root / ".env.example").is_file() and (root / "MANIFEST.in").is_file()


# ───────── is_within：按文件身份比（审查修复：大小写、firmlink 绕过 worktree 保护）─────────

def _case_insensitive(tmp_path: Path) -> bool:
    probe = tmp_path / "CaseProbe"
    probe.mkdir()
    return (tmp_path / "caseprobe").exists()


def test_is_within_basic(tmp_path):
    root = tmp_path / "Application Support" / "TickerSentinel"
    (root / "data").mkdir(parents=True)
    assert paths.is_within(root, root) and paths.is_within(root / "data" / "x.sqlite3", root)
    assert paths.is_within(root / "new" / "deeper", root)  # 还不存在的下级
    assert not paths.is_within(root.parent, root)
    assert not paths.is_within(tmp_path / "Application Support" / "TickerSentinel2", root)
    assert paths.same_path(root, root / "data" / "..")
    assert not paths.same_path(root, root / "data")


def test_is_within_root_not_existing(tmp_path):
    """app 数据目录还没建出来时，按最近一个存在的上级 + 剩下几级名字（不区分大小写）比。"""
    root = tmp_path / "Library" / "Application Support" / "TickerSentinel"
    root.parent.mkdir(parents=True)
    assert paths.is_within(root / "data" / "tickersentinel.sqlite3", root)
    assert paths.is_within(root.parent / "tickersentinel" / "data", root)  # 小写写法：宁可多拦
    assert not paths.is_within(root.parent / "Other", root)
    assert not paths.is_within(root.parent, root)


def test_is_within_ignores_case_on_case_insensitive_fs(tmp_path):
    """macOS 默认的 APFS 不区分大小写：换个大小写写的是同一个目录。CI 的 Linux 区分大小写，那里只核对不同的写法是不同的目录
    （CI 有跳过就算失败，所以不用 skip）。"""
    root = tmp_path / "Application Support" / "TickerSentinel"
    (root / "data").mkdir(parents=True)
    lower = Path(str(root).lower())
    if not _case_insensitive(tmp_path):
        assert not lower.exists() and not paths.is_within(lower / "data", root.parent / "Other")
        return
    assert lower.exists() and str(lower) != str(root)
    assert paths.is_within(lower / "data" / "x.sqlite3", root)
    assert paths.is_within(root / "data", lower)
    assert paths.same_path(lower, root)


def test_is_within_firmlink(tmp_path):
    data_volume = Path("/System/Volumes/Data")
    alias = data_volume / str(tmp_path.resolve()).lstrip("/")
    root = tmp_path / "home"
    root.mkdir()
    if not alias.exists():  # 不是 macOS：没有这层 firmlink（CI 有跳过就算失败，所以不用 skip）
        assert not paths.is_within(alias / "home", root)
        return
    assert paths.is_within(alias / "home" / "data", root)
    assert paths.same_path(alias / "home", root)
