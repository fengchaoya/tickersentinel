"""python -m tickersentinel.appinfo：打印一行 JSON，给 macOS app 的外壳读（docs/macos-app.md §3.6、§4.1）。

外壳启动和刷新状态时都会调用，要快（目标 1 秒内）：只 import 轻量模块（paths、runlock、config——config 只拖进 pydantic / yaml / dotenv），
不 import cli、app、pandas、yfinance。读配置失败时把一行说明写进 config_error，不抛异常，退出码仍是 0；这时 web、run_lock
尽量照 settings.yaml 本身报（_raw_settings_fallback）。
initialized 为假而 config_error 不为空：HOME 里的 .env 用 TICKERSENTINEL_SETTINGS 指向了一个不存在的文件，tsen init 修不好，
外壳应当显示“配置有错”而不是再去 init。

{"schema": 1, "version": "0.2.0", "home": "...", "initialized": true, "settings_path": "...", "config_error": null,
 "web": {"enabled": true, "host": "127.0.0.1", "port": 8765}, "logs_dir": "...", "log_file": ".../logs/tsen.log",
 "running": false, "run_lock": ".../data/tickersentinel.sqlite3.run.lock", "setup": "done"}

setup：首次向导走完没有（"pending" / "done"；HOME/data/setup.json，setup_state.py）。只有 tsen init 这次从示例拷出配置时才是 pending；
schema 没升，旧的外壳读不到这个字段时当作 done。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

SCHEMA = 1
DEFAULT_WEB = {"enabled": True, "host": "127.0.0.1", "port": 8765}  # 和 config.WebCfg 的默认一致（tests/test_appinfo.py 核对）
DEFAULT_DB = Path("data") / "tickersentinel.sqlite3"
SETTINGS_ENV = "TICKERSENTINEL_SETTINGS"
_MAX_ERROR = 600  # config_error 最长多少字：外壳只显示一行


def _one_line(e: BaseException) -> str:
    text = " ".join(str(e).split()) or type(e).__name__
    return text if len(text) <= _MAX_ERROR else text[:_MAX_ERROR - 1] + "…"


def _raw_settings_fallback(cfg_path: Path, home: Path) -> tuple[dict[str, Any] | None, Path | None]:
    """完整读配置失败时（assets.yaml / themes/ 写错、settings.yaml 里多了个不认识的字段……），尽量从 settings.yaml 本身读出
    web 和 storage.sqlite_path：服务多半还按读进来的旧配置在跑，外壳要用它真正的端口问网页、用它真正的库判断 run.lock。
    读不出或类型不对时那一项给 None（调用方用默认值）。只用 yaml，不 import 别的。"""
    try:
        import yaml

        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    except Exception:  # settings.yaml 本身就坏了：都用默认值
        return None, None
    if not isinstance(raw, dict):
        return None, None
    web: dict[str, Any] | None = None
    if isinstance(w := raw.get("web"), dict):
        web = dict(DEFAULT_WEB)
        if isinstance(w.get("enabled"), bool):
            web["enabled"] = w["enabled"]
        if isinstance(w.get("host"), str) and w["host"].strip():
            web["host"] = w["host"].strip()
        if isinstance(w.get("port"), int) and not isinstance(w.get("port"), bool) and 1024 <= w["port"] <= 65535:
            web["port"] = w["port"]
    db: Path | None = None
    if isinstance(st := raw.get("storage"), dict) and isinstance(st.get("sqlite_path"), str) and st["sqlite_path"].strip():
        p = Path(st["sqlite_path"].strip()).expanduser()
        db = p if p.is_absolute() else home / p
    return web, db


def collect() -> dict[str, Any]:
    """算出给外壳的状态。任何一步出错都只记进 config_error，其余字段照填。"""
    from tickersentinel import __version__, paths
    from tickersentinel.runlock import is_locked, lock_path

    home = paths.HOME
    info: dict[str, Any] = {
        "schema": SCHEMA, "version": __version__, "home": str(home), "initialized": False, "settings_path": None,
        "config_error": None, "web": dict(DEFAULT_WEB), "logs_dir": str(paths.logs_dir(home)),
        "log_file": str(paths.log_file(home)), "running": False, "run_lock": str(lock_path(home / DEFAULT_DB)),
        "setup": "done",
    }
    try:
        from tickersentinel import setup_state

        info["setup"] = setup_state.status(home)
    except Exception:  # 读不了就当作已完成（不挡住外壳）
        pass
    try:
        from dotenv import load_dotenv

        from tickersentinel import config

        load_dotenv(home / ".env", override=False)  # .env 里可能写了 TICKERSENTINEL_SETTINGS（作者从源码目录搬来的 config.local/）
        cfg_path = config.config_paths()[0]
        info["settings_path"] = str(cfg_path)
        info["initialized"] = cfg_path.is_file()
        if not info["initialized"] and os.getenv(SETTINGS_ENV) and cfg_path != home / "config" / "settings.yaml":
            # TICKERSENTINEL_SETTINGS（多半写在 .env 里）指向一个不存在的文件：tsen init 只会建 config/settings.yaml，修不好它，
            # 外壳看到 config_error 就显示“配置有错”，不会反复让用户 init
            info["config_error"] = (f"找不到配置文件 {cfg_path}（{SETTINGS_ENV} 指过去的，多半写在 {home / '.env'} 里）："
                                    f"把那个文件放回去，或者删掉 .env 里的这一行改用 config/settings.yaml")
        if env_log := os.getenv(paths.LOG_FILE_ENV):
            p = Path(env_log).expanduser()
            info["log_file"] = str(p if p.is_absolute() else home / p)
        if info["initialized"]:
            settings = config.load_settings(load_env=False)  # .env 上面已经读过
            info["web"] = {"enabled": settings.web.enabled, "host": settings.web.host, "port": settings.web.port}
            info["run_lock"] = str(lock_path(settings.resolve_path(settings.storage.sqlite_path)))
    except Exception as e:  # 外壳只要一行说明；配置写错（pydantic）、YAML 语法错、读不了文件都在这里
        info["config_error"] = _one_line(e)
        if info["initialized"] and info["settings_path"]:
            web, db = _raw_settings_fallback(Path(info["settings_path"]), home)
            if web is not None:
                info["web"] = web
            if db is not None:
                info["run_lock"] = str(lock_path(db))
    try:
        info["running"] = is_locked(Path(info["run_lock"]))
    except Exception as e:  # 同上：只记一行
        info["config_error"] = info["config_error"] or _one_line(e)
    return info


def main() -> int:
    try:
        info = collect()
    except Exception as e:  # 连 paths 都出错时也要给外壳一行合法的 JSON
        info = {"schema": SCHEMA, "config_error": _one_line(e)}
    print(json.dumps(info, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
