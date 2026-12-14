"""python -m tickersentinel.appinfo（docs/macos-app.md §3.6）：给 macOS app 外壳的一行 JSON。

用子进程跑（和外壳调用的方式一样，TICKERSENTINEL_HOME 指向临时目录）：paths.HOME 在 import 时就算好了，进程内测不了别的 HOME。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

from tickersentinel import appinfo
from tickersentinel.config import WebCfg
from tickersentinel.home import init_home
from tickersentinel.runlock import lock_path, single_instance

KEYS = {"schema", "version", "home", "initialized", "settings_path", "config_error", "web", "logs_dir", "log_file",
        "running", "run_lock", "setup"}


def _env(home: Path, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("TICKERSENTINEL_")}
    env.update({"PYTHONPATH": os.pathsep.join(sys.path), "TICKERSENTINEL_HOME": str(home), **extra})
    return env


def run_appinfo(home: Path, cwd: Path, **extra: str) -> dict:
    r = subprocess.run([sys.executable, "-m", "tickersentinel.appinfo"], capture_output=True, text=True,
                       env=_env(home, **extra), cwd=cwd, timeout=60)
    assert r.returncode == 0, r.stderr
    lines = r.stdout.strip().splitlines()
    assert len(lines) == 1, r.stdout  # 一行 JSON，外壳按行读
    return json.loads(lines[0])


def test_uninitialized_home(tmp_path):
    home = tmp_path / "home"
    info = run_appinfo(home, tmp_path)
    assert set(info) == KEYS
    assert info["schema"] == 1 and info["version"]
    assert info["home"] == str(home)
    assert info["initialized"] is False and info["config_error"] is None
    assert info["settings_path"] == str(home / "config" / "settings.yaml")
    assert info["web"] == {"enabled": True, "host": "127.0.0.1", "port": 8765}
    assert info["logs_dir"] == str(home / "logs") and info["log_file"] == str(home / "logs" / "tsen.log")
    assert info["running"] is False
    assert info["run_lock"] == str(home / "data" / "tickersentinel.sqlite3.run.lock")
    assert info["setup"] == "done"  # 没有 setup.json = 已完成（外壳靠 initialized 判断要不要 init）
    assert not home.exists()  # 只看，不建目录


def test_initialized_home_reads_settings(tmp_path):
    home = tmp_path / "home"
    init_home(home)
    cfg = home / "config" / "settings.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8") + "\nweb:\n  port: 9123\n  enabled: false\n", encoding="utf-8")
    info = run_appinfo(home, tmp_path)
    assert info["initialized"] is True and info["config_error"] is None
    assert info["web"] == {"enabled": False, "host": "127.0.0.1", "port": 9123}


def test_settings_path_from_env_file(tmp_path):
    """作者从源码目录搬来的：.env 里 TICKERSENTINEL_SETTINGS=config.local/settings.yaml（相对数据目录）。"""
    home = tmp_path / "home"
    init_home(home)
    (home / "config.local").mkdir()
    (home / "config" / "settings.yaml").rename(home / "config.local" / "settings.yaml")
    (home / "config" / "assets.yaml").rename(home / "config.local" / "assets.yaml")
    (home / "config" / "themes").rename(home / "config.local" / "themes")
    with open(home / ".env", "a", encoding="utf-8") as f:
        f.write("\nTICKERSENTINEL_SETTINGS=config.local/settings.yaml\nTICKERSENTINEL_LOG_FILE=logs/custom.log\n")
    info = run_appinfo(home, tmp_path)
    assert info["settings_path"] == str(home / "config.local" / "settings.yaml")
    assert info["initialized"] is True and info["config_error"] is None
    assert info["log_file"] == str(home / "logs" / "custom.log")


def test_config_error_is_one_line_and_exit_0(tmp_path):
    home = tmp_path / "home"
    init_home(home)
    cfg = home / "config" / "settings.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8") + "\nno_such_field: 1\n", encoding="utf-8")
    info = run_appinfo(home, tmp_path)
    assert info["initialized"] is True
    assert info["config_error"] and "no_such_field" in info["config_error"] and "\n" not in info["config_error"]
    assert info["web"]["port"] == 8765  # 读不通时用默认值，其余字段照填
    assert set(info) == KEYS


def test_config_error_still_reports_web_and_lock_from_settings(tmp_path):
    """assets.yaml 写错（盯盘在跑时手改存盘少了个冒号）：settings.yaml 本身读得通，web 端口和库路径照它报——
    服务多半还按旧配置在跑，外壳要用真正的端口问网页、用真正的库判断 run.lock（否则判成“启动中”“心跳过期”）。"""
    home = tmp_path / "home"
    init_home(home)
    cfg = home / "config" / "settings.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8") + "\nweb:\n  port: 9123\n  enabled: true\nstorage:\n  sqlite_path: data/other.sqlite3\n",
                   encoding="utf-8")
    assets = home / "config" / "assets.yaml"
    assets.write_text(assets.read_text(encoding="utf-8") + "\nbroken: [unclosed\n", encoding="utf-8")
    info = run_appinfo(home, tmp_path)
    assert info["config_error"] and info["initialized"] is True
    assert info["web"] == {"enabled": True, "host": "127.0.0.1", "port": 9123}
    assert info["run_lock"] == str(lock_path(home / "data" / "other.sqlite3"))
    # 类型不对的值不用（照默认）
    cfg.write_text(cfg.read_text(encoding="utf-8").replace("port: 9123", "port: true"), encoding="utf-8")
    assert run_appinfo(home, tmp_path)["web"]["port"] == 8765


def test_yaml_syntax_error(tmp_path):
    home = tmp_path / "home"
    init_home(home)
    (home / "config" / "settings.yaml").write_text("timezone: [unclosed\n", encoding="utf-8")
    info = run_appinfo(home, tmp_path)
    assert info["config_error"]


def test_running_when_lock_held(tmp_path):
    home = tmp_path / "home"
    init_home(home)
    lock = lock_path(home / "data" / "tickersentinel.sqlite3")
    with single_instance(lock):
        assert run_appinfo(home, tmp_path)["running"] is True
    assert run_appinfo(home, tmp_path)["running"] is False


def test_only_light_modules_imported(tmp_path):
    """外壳启动、刷新时都会调用：不能拖进 cli / app / pandas / yfinance / httpx。"""
    home = tmp_path / "home"
    init_home(home)
    code = textwrap.dedent("""
        import sys
        from tickersentinel import appinfo
        info = appinfo.collect()
        assert info["config_error"] is None, info
        heavy = [m for m in ("pandas", "numpy", "yfinance", "httpx", "tickersentinel.cli", "tickersentinel.app")
                 if m in sys.modules]
        print(",".join(heavy))
    """)
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=_env(home), cwd=tmp_path, timeout=60)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == ""


def test_default_web_matches_config():
    w = WebCfg()
    assert appinfo.DEFAULT_WEB == {"enabled": w.enabled, "host": w.host, "port": w.port}


def test_one_line_truncates():
    text = appinfo._one_line(ValueError("a\n  b\n" + "x" * 2000))
    assert "\n" not in text and text.startswith("a b") and len(text) <= appinfo._MAX_ERROR


def test_settings_env_points_to_missing_file(tmp_path):
    """.env 的 TICKERSENTINEL_SETTINGS 指向不存在的文件（config.local/ 没搬过来）：tsen init 修不好，config_error 要说明，
    外壳显示“配置有错”而不是反复让用户 init（审查修复 2026-12-12）。"""
    home = tmp_path / "home"
    init_home(home)
    with open(home / ".env", "a", encoding="utf-8") as f:
        f.write("\nTICKERSENTINEL_SETTINGS=config.local/settings.yaml\n")
    info = run_appinfo(home, tmp_path)
    assert info["initialized"] is False
    assert info["config_error"] and "config.local" in info["config_error"] and "TICKERSENTINEL_SETTINGS" in info["config_error"]
    # 指向的就是 config/settings.yaml、只是还没 init：照旧算“未初始化”，没有错误（init 能修好）
    home2 = tmp_path / "home2"
    home2.mkdir()
    (home2 / ".env").write_text("TICKERSENTINEL_SETTINGS=config/settings.yaml\n", encoding="utf-8")
    info = run_appinfo(home2, tmp_path)
    assert info["initialized"] is False and info["config_error"] is None


def test_setup_field_follows_setup_json(tmp_path):
    """tsen init 从示例拷出配置时写 data/setup.json（completed = false）→ "pending"；走完 / 删掉文件 → "done"。"""
    from tickersentinel import setup_state

    home = tmp_path / "home"
    init_home(home)
    assert run_appinfo(home, tmp_path)["setup"] == "pending"
    setup_state.write(home, completed=True)
    assert run_appinfo(home, tmp_path)["setup"] == "done"
    (home / "data" / "setup.json").write_text("not json", encoding="utf-8")
    assert run_appinfo(home, tmp_path)["setup"] == "done"  # 读不通当作已完成，不挡住外壳
    (home / "data" / "setup.json").unlink()
    assert run_appinfo(home, tmp_path)["setup"] == "done"
