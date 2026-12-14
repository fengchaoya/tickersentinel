"""首次向导（/setup）的数据：GET /api/setup 的整份 JSON。

向导的进度（走到哪一步、走完没有）在 HOME/data/setup.json（setup_state.py）；**每一步完成到什么程度不另存**，
全部从磁盘上的配置和 .env 现推：时区是不是还是示例的、持仓是不是只剩示例、大模型用的什么、推送渠道、联系邮箱 / 各 key 填没填。
路由在 pages/setup.py。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from tickersentinel import setup_state
from tickersentinel.web import settings_data as sd
from tickersentinel.web.context import WebContext
from tickersentinel.web.i18n import t

# 向导里“大模型”那一步管的四个任务（scope 是联动候选，向导不动）
WIZARD_TASKS = ("brief", "attribution", "events", "chat")
STEP_LABELS = {"basics": "基本", "holdings": "我的股票", "llm": "大模型", "notify": "推送", "sources": "数据源", "finish": "检查并启动"}


def _raw_yaml(path: Path | None) -> dict[str, Any]:
    import yaml

    if path is None:
        return {}
    try:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return {}
    return data if isinstance(data, dict) else {}


def example_settings_raw() -> dict[str, Any]:
    from tickersentinel.web.holdings_data import example_config_dir

    d = example_config_dir()
    return _raw_yaml(d / "settings.yaml" if d is not None else None)


def run_lock_held(ctx: WebContext) -> bool:
    """同一个数据目录的 tsen run 在不在跑（它的 run.lock 被持着）。"""
    from tickersentinel.runlock import is_locked, lock_path

    try:
        if ctx.settings is not None:
            db = ctx.settings.resolve_path(ctx.settings.storage.sqlite_path)
        else:
            db = ctx.data_home / "data" / "tickersentinel.sqlite3"
        return is_locked(lock_path(db))
    except Exception:
        return False


def setup_status(ctx: WebContext) -> dict[str, Any]:
    """/api/status 在设置模式里多给的几项（外壳用）。"""
    try:
        status = setup_state.status(ctx.data_home)
    except Exception:
        status = "done"
    return {"setup": status, "config_error": ctx.config_error, "service_running": run_lock_held(ctx)}


def _llm_choice(providers: dict[str, dict[str, Any]], tasks: dict[str, list[str]]) -> str:
    """四个任务现在用什么：none（全空）/ lmstudio / claude / openai / compat（四个都是同一类的第一个档案）/ mixed。"""
    chains = [list(tasks.get(k) or []) for k in WIZARD_TASKS]
    if all(not c for c in chains):
        return "none"
    kinds = {sd._provider_type(providers.get(c[0]) or {}) if c else "none" for c in chains}
    return kinds.pop() if len(kinds) == 1 else "mixed"


def build_payload(ctx: WebContext, *, in_app: bool) -> dict[str, Any]:
    """GET /api/setup：向导状态 + 每一步的情况（从磁盘现推）。"""
    from tickersentinel.web.holdings_data import example_symbols

    st = setup_state.state(ctx.data_home)
    settings = ctx.settings
    example = example_settings_raw()
    steps: dict[str, Any] = {}
    if settings is not None:
        editor = sd.editor_of(ctx)
        disk = editor.current()  # 磁盘上的 settings.yaml 原样（丢注释）
        eff = editor.effective()
        status = sd._env_status(ctx, sd.profile_env_names(eff.get("llm.providers")))

        def is_set(name: str) -> bool:
            return bool((status.get(name) or {}).get("set"))

        tz = str(eff.get("timezone") or settings.timezone)
        ex_tz = example.get("timezone")
        # 时区碰巧就是示例的（在纽约的用户）：在这一步点过“保存，下一步”就算设置过，不再挂“示例时区”的提醒
        tz_confirmed = "basics" in setup_state.confirmed(ctx.data_home)
        is_example = ex_tz is not None and tz == ex_tz and not tz_confirmed
        steps["basics"] = {"timezone": tz, "example_timezone": ex_tz, "timezone_is_example": is_example,
                           "up_color": eff.get("web.up_color") or settings.web.up_color,
                           "configured": not is_example}

        u = settings.universe
        holdings = [i.symbol for i in u.holdings]
        examples = example_symbols(settings)
        only_example = bool(holdings) and all(s in examples for s in holdings)
        steps["holdings"] = {"symbols": holdings, "count": len(holdings), "examples": sorted(s for s in holdings if s in examples),
                             "only_example": only_example, "empty": not holdings,
                             "configured": bool(holdings) and not only_example,
                             "empty_note": t("一只都不加也能用：只剩宏观快照和宏观日程。")}

        providers = eff.get("llm.providers") or {}
        tasks = eff.get("llm.tasks") or {}
        choice = _llm_choice(providers, tasks)
        llm_default = (disk.get("llm") == example.get("llm")) if example else False
        steps["llm"] = {"choice": choice, "tasks": {k: list(tasks.get(k) or []) for k in WIZARD_TASKS},
                        "is_example": llm_default, "configured": not llm_default,
                        "running_text": {k: _chain_text(providers, tasks.get(k) or []) for k in WIZARD_TASKS},
                        "task_labels": {k: t(sd.TASK_LABELS[k]) for k in WIZARD_TASKS},
                        "web_search": bool(eff.get("attribution.use_web_search", False))}

        provider = str(eff.get("notify.provider") or settings.notify.provider)
        feishu_keys = {"app_id": is_set("FEISHU_APP_ID"), "app_secret": is_set("FEISHU_APP_SECRET"),
                       "chat_id": is_set("FEISHU_CHAT_ID"), "owner_open_id": is_set("FEISHU_OWNER_OPEN_ID")}
        steps["notify"] = {"provider": provider, "feishu": feishu_keys,
                           "feishu_ready": all(feishu_keys[k] for k in ("app_id", "app_secret", "chat_id")),
                           "feishu_domain": eff.get("notify.feishu_domain") or settings.notify.feishu_domain,
                           "feishu_blocked": t(ctx.feishu_blocked) if ctx.feishu_blocked else None,
                           "configured": provider != (example.get("notify") or {}).get("provider", "console")}

        email = sd.contact_email_of(status)
        has_korea = sd._has_korea(ctx)
        keys = {"finnhub": is_set("FINNHUB_API_KEY"),
                "alpaca": is_set("ALPACA_API_KEY_ID") and is_set("ALPACA_API_SECRET_KEY"),
                "dart": is_set("OPENDART_API_KEY")}
        steps["sources"] = {"contact_email": email, "contact_email_set": bool(email), "keys": keys, "has_korea": has_korea,
                            "configured": bool(email) or any(keys.values())}
        steps["finish"] = {"configured": st["completed"]}
    return {
        **st, "steps_order": list(setup_state.STEPS), "step_labels": {k: t(v) for k, v in STEP_LABELS.items()},
        "steps": steps, "mode": ctx.mode, "readonly": ctx.readonly, "in_app": in_app,
        "config_error": ctx.config_error, "service_running": run_lock_held(ctx),
        "home": str(ctx.data_home),
    }


def _chain_text(providers: dict[str, dict[str, Any]], chain: list[str]) -> str:
    """一个任务的供应商链 → “local（qwen…）→ claude（…）”；空链为“不用（降级）”。"""
    if not chain:
        return t("不用大模型")
    parts = []
    for name in chain:
        cfg = providers.get(name) or {}
        model = cfg.get("model")
        parts.append(f"{name}（{model}）" if model else name)
    return " → ".join(parts)
