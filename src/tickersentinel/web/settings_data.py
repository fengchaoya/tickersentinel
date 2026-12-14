"""设置页（/settings）的数据：GET /api/settings 的整份 JSON、改动项的名字、请求体（patch / secrets / llm）的整理与校验。

路由在 pages/settings.py；这里不碰 HTTP，只认 WebContext。所有给人看的文字都过 i18n.t（字段表、ENV_KEYS 的中文是词表的键）。

- value 取磁盘（SettingsEditor.effective），**不是**内存里套了运行时覆盖的值；running 只在嵌入模式给（本进程正在用的值）。
- 密钥只给 set / tail；非密钥（会话 id、联系邮箱、open_id）给 value。密钥的值只在保存请求里进来，这里从不放进返回值、错误说明或日志。
"""

from __future__ import annotations

import os
import re
from collections.abc import Collection
from pathlib import Path
from typing import Any

from tickersentinel import paths, settings_schema
from tickersentinel.secrets_store import (
    CONTACT_KEYS,
    CUSTOM_KEY_RE,
    ENV_KEYS,
    EnvError,
    EnvFile,
    api_key_env_for,
    contact_email,
    contact_email_of,
    default_env_path,
    env_key,
)
from tickersentinel.settings_store import (
    UNSET,
    SettingsEditor,
    SettingsError,
    _coerce,
    _jsonable,
    effective,
    is_lmstudio,
    is_private_host,
    llm_patch,
)
from tickersentinel.web import i18n
from tickersentinel.web.context import WebContext
from tickersentinel.web.i18n import t

# llm.tasks 的任务（界面上的四行 + 折叠里的 scope）
TASKS: tuple[tuple[str, str], ...] = (
    ("brief", "简报"), ("attribution", "异动归因"), ("events", "事件汇总"), ("chat", "对话"), ("scope", "联动候选"),
)
TASK_LABELS = dict(TASKS)
BUILTIN_PROVIDERS = ("claude_research",)  # LLMCfg.check_routes 自动补回的那一份：界面上标“内置”，不能删

# 体检分组（checks.GROUPS）的名字
CHECK_GROUP_LABELS = {"basics": "基本", "secrets": "密钥", "prices": "行情", "news": "新闻与公告", "events": "事件日历",
                      "fed": "议息概率", "llm": "大模型", "notify": "推送"}

# 大模型档案的类型（界面上的四种）
PROVIDER_TYPES = {"lmstudio": "本机 LM Studio", "claude": "Claude", "openai": "OpenAI", "compat": "其他兼容服务"}

# GET 给档案加的显示字段：前端原样回传时去掉（真正的配置只在 config 里）
_DISPLAY_ONLY = ("name", "key_set", "key_tail", "is_local", "builtin", "type", "type_label", "used_by", "needs_key",
                 "config", "key")


class BadRequest(Exception):
    """请求体不对：detail 是给人看的说明（已过 t），key 是出错的那一项（字段点路径、llm.providers.<名>、密钥名……）。"""

    def __init__(self, detail: str, key: str | None = None):
        super().__init__(detail)
        self.detail = detail
        self.key = key


# ───────────────────────── 公共 ─────────────────────────


def env_path_of(ctx: WebContext) -> Path:
    if ctx.env_path is not None:
        return Path(ctx.env_path)
    if ctx.app is not None and getattr(ctx.app, "env_path", None) is not None:
        return Path(ctx.app.env_path)
    return default_env_path()


def editor_of(ctx: WebContext) -> SettingsEditor:
    return SettingsEditor(ctx.settings, readonly=ctx.readonly)


def display_path(p: Path) -> str:
    """数据目录下的相对路径（显示用）；不在数据目录下时给绝对路径。"""
    try:
        if paths.is_within(p, paths.HOME):
            return os.path.relpath(Path(p).resolve(), Path(paths.HOME).resolve())
    except (OSError, ValueError):
        pass
    return str(p)


def _walk(obj: Any, key: str) -> Any:
    for name in key.split("."):
        if isinstance(obj, dict):
            if name not in obj:
                return UNSET
            obj = obj[name]
        else:
            return UNSET
    return obj


def default_of(key: str) -> Any:
    """字段的 pydantic 默认值（JSON 形式）：从 Settings 顶层字段的默认对象一路取下去；取不到为 None。"""
    from tickersentinel.config import Settings

    parts = key.split(".")
    fi = Settings.model_fields.get(parts[0])
    if fi is None:
        return None
    try:
        obj = fi.get_default(call_default_factory=True)
        for name in parts[1:]:
            obj = obj.get(name) if isinstance(obj, dict) else getattr(obj, name)
    except Exception:  # 必填字段（没有默认）、中间某层没有默认对象
        return None
    return _jsonable(obj)


def item_label(key: str) -> str:
    """改动项 / 待重启项的名字（按界面语言）：字段 → 字段名；llm.providers.<名>… → “大模型档案 <名>”；
    llm.tasks.<任务> → “「简报」用的模型”；env:<KEY> → 密钥的名字；不认识的给原样的点路径。"""
    if key.startswith("file:"):  # 配置修复页直接编辑的整个文件（repair_data.save）
        return t("直接编辑 {f}", f=key[5:])
    if key.startswith("env:"):
        name = key[4:]
        ek = env_key(name)
        return t(ek.label) if ek is not None else name
    parts = key.split(".")
    if key.startswith("llm.providers.") and len(parts) >= 3:
        return t("大模型档案 {name}", name=parts[2])
    if key.startswith("llm.tasks.") and len(parts) >= 3:
        return t("「{task}」用的模型", task=t(TASK_LABELS.get(parts[2], parts[2])))
    if key in ("llm.providers", "llm.tasks"):
        return t("大模型档案") if key == "llm.providers" else t("各任务用的模型")
    for i in range(len(parts), 0, -1):
        f = settings_schema.field(".".join(parts[:i]))
        if f is not None:
            return t(f.label)
    return key


def restart_labels(keys: list[str]) -> list[str]:
    return [item_label(k) for k in keys]


def pending_restart(ctx: WebContext) -> list[str]:
    """要重启 tsen run 才生效的项：嵌入模式读本进程的 App.pending_restart（最新）；否则读正在跑的服务的心跳。"""
    if ctx.mode == "embedded" and ctx.app is not None:
        return [str(k) for k in ctx.app.pending_restart]
    hb = ctx.heartbeat() or {}
    # 心跳过期（盯盘没在跑）时也照样给：外壳 / 横幅另看 running；下次启动时这些自然都生效
    return [str(k) for k in (hb.get("restart_required") or [])]


# ───────────────────────── GET /api/settings ─────────────────────────


def _provider_type(cfg: dict[str, Any]) -> str:
    if is_lmstudio(cfg):
        return "lmstudio"
    if cfg.get("kind") == "anthropic":
        return "claude"
    base = str(cfg.get("base_url") or "")
    if "api.openai.com" in base:
        return "openai"
    return "compat"


def _key_env(cfg: dict[str, Any]) -> str | None:
    if cfg.get("api_key_env"):
        return str(cfg["api_key_env"])
    return "ANTHROPIC_API_KEY" if cfg.get("kind") == "anthropic" else None


def _host(url: str | None) -> str:
    from urllib.parse import urlparse

    try:
        return (urlparse(url or "").hostname or "").lower()
    except ValueError:
        return ""


def provider_rows(providers: dict[str, dict[str, Any]], tasks: dict[str, list[str]],
                  env_status: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for name, cfg in providers.items():
        key_env = _key_env(cfg)
        st = env_status.get(key_env or "", {})
        kind = _provider_type(cfg)
        local = is_lmstudio(cfg) or (cfg.get("kind") == "openai_compat" and is_private_host(_host(cfg.get("base_url"))))
        rows.append({
            "name": name, "kind": cfg.get("kind"), "type": kind, "type_label": t(PROVIDER_TYPES[kind]),
            "model": cfg.get("model"), "base_url": cfg.get("base_url"), "api_key_env": key_env,
            "needs_key": key_env is not None, "key_set": bool(st.get("set")), "key_tail": st.get("tail"),
            "is_local": local, "lmstudio": is_lmstudio(cfg), "effort": cfg.get("effort"),
            "builtin": name in BUILTIN_PROVIDERS,
            "used_by": [task for task, names in tasks.items() if name in (names or [])],
            "config": cfg,  # 编辑后原样回传的那份（真正的配置）
        })
    return rows


_PROFILE_ENV_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")


def profile_env_names(providers: Any) -> set[str]:
    """磁盘上的大模型档案读密钥的变量名里，不是 `*_API_KEY` 的那些（手写配置里的 DEEPSEEK_TOKEN 之类）：
    设置页也要能看到它们填了没有、能改它们的值（EnvFile 默认只认 ENV_KEYS 和 *_API_KEY）。
    只认磁盘上已经写着的（读者自己写进配置的）；界面上新建 / 改名的档案仍要求 *_API_KEY（llm_changes）。
    TICKERSENTINEL_* 不算（数据目录、配置路径这类开关，不能借档案的名义从设置页改）。"""
    out: set[str] = set()
    if not isinstance(providers, dict):
        return out
    for cfg in providers.values():
        env = _key_env(cfg) if isinstance(cfg, dict) else None
        if env and _PROFILE_ENV_RE.match(env) and not env.startswith("TICKERSENTINEL_") and not CUSTOM_KEY_RE.match(env):
            out.add(env)
    return out


def disk_profile_env_names(editor: SettingsEditor) -> set[str]:
    try:
        return profile_env_names(editor.effective().get("llm.providers"))
    except Exception:  # 配置读不通：只按默认规则
        return set()


def _env_status(ctx: WebContext, extra: Collection[str] = ()) -> dict[str, dict[str, Any]]:
    try:
        return EnvFile(env_path_of(ctx)).status(extra)
    except Exception:  # .env 读不通（编码、权限）：按全都没填显示，不让整页 500
        return {k.name: {"set": False, "tail": None, "value": None} for k in ENV_KEYS}


def secret_rows(status: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for name, st in status.items():
        ek = env_key(name)
        secret = ek.secret if ek is not None else True
        rows.append({
            "name": name, "group": ek.group if ek is not None else "llm",
            "label": t(ek.label) if ek is not None else name, "help": t(ek.help) if ek is not None else "",
            "link": ek.link if ek is not None else "", "secret": secret,
            "personal": ek.personal if ek is not None else False,
            "set": bool(st.get("set")), "tail": st.get("tail") if secret else None,
            "value": None if secret else st.get("value"),
        })
    return rows


def last_change_info(editor: SettingsEditor) -> dict[str, Any] | None:
    """最近一次（还没撤销的）settings.yaml 改动，以及能不能在这里撤销（blocked = 不能的原因）。"""
    from tickersentinel.settings_store import _file_digest

    last = editor.last_change()
    if last is None:
        return None
    blocked = None
    if editor.readonly:
        blocked = t("预览模式不写配置")
    elif not paths.same_path(last.get("path") or "", editor.path):
        blocked = (t("这次是在配置修复页直接编辑 {f}：到配置修复页撤销", f=Path(str(last.get("path"))).name)
                   if last.get("kind") == "repair" else t("这次改动改的不是现在这份配置，不能在这里撤销"))
    elif _file_digest(editor.path) != last.get("after"):
        blocked = t("这次改动之后配置文件又被改过，撤销会把之后的改动一起丢掉")
    elif not last.get("backup") or not (Path(last["dir"]) / str(last["backup"])).is_file():
        blocked = t("找不到这次改动的备份，没法撤销")
    items = []
    for it in last.get("items") or []:
        try:
            key, old, new = it
        except (TypeError, ValueError):
            continue
        items.append({"key": key, "label": item_label(str(key)), "old": old, "new": new})
    return {"id": last["id"], "at": last.get("at"), "items": items, "can_undo": blocked is None, "blocked": blocked}


def heartbeat_info(ctx: WebContext) -> dict[str, Any] | None:
    hb = ctx.heartbeat()
    if not hb:
        return None
    rt = ctx.runtime()
    return {"channel": hb.get("channel"), "price_source": hb.get("price_source"), "llm": hb.get("llm") or {},
            "at": hb.get("at"), "running": rt["running"], "age_seconds": rt["age_seconds"]}


def running_llm(ctx: WebContext) -> dict[str, str] | None:
    """各任务实际在用的模型链：嵌入模式问本进程的 LLMClient；否则取心跳（只有简报 / 归因 / 对话三项）；都没有为 None。"""
    if ctx.mode == "embedded" and ctx.app is not None:
        return {task: t(ctx.app.llm.describe(task)) for task, _ in TASKS}
    if ctx.mode == "standalone" and ctx.runtime()["running"]:
        hb = ctx.heartbeat() or {}
        return {k: t(v) for k, v in (hb.get("llm") or {}).items()}
    return None


def service_running(ctx: WebContext) -> bool:
    """同一个数据目录的盯盘（tsen run）在不在跑：嵌入模式当然在；设置模式看 run.lock（心跳可能读不到）；单独运行看心跳或 run.lock。
    界面据此说“重启后生效”还是“启动盯盘后生效”。"""
    if ctx.mode == "embedded":
        return True
    from tickersentinel.web.setup_data import run_lock_held

    if run_lock_held(ctx):
        return True
    if ctx.mode == "setup":
        return False
    try:
        return bool(ctx.runtime()["running"])
    except Exception:
        return False


def build_payload(ctx: WebContext, *, in_app: bool) -> dict[str, Any]:
    editor = editor_of(ctx)
    disk = editor.effective()
    try:
        raw = editor.current()
    except Exception:  # 磁盘上的 settings.yaml 读不通：in_file 一律 False
        raw = {}
    running = effective(ctx.settings) if ctx.mode == "embedded" else None
    overrides = set(getattr(ctx.settings, "_overrides", {}) or {})
    status = _env_status(ctx, profile_env_names(disk.get("llm.providers")))
    have = {name for name, st in status.items() if st.get("set")}
    fields = []
    for f in settings_schema.FIELDS:
        d = f.to_dict()
        d["label"], d["help"] = t(f.label), t(f.help)
        d["choices"] = [{"value": v, "label": t(lab)} for v, lab in f.choices]
        d["value"] = disk.get(f.key)
        d["default"] = default_of(f.key)
        d["in_file"] = _walk(raw, f.key) is not UNSET
        d["running"] = running.get(f.key) if running is not None else None
        # 运行时覆盖（worktree 沙盒把推送换成 console……）：running 和 value 不同不是“要重启”
        d["overridden"] = running is not None and f.key in overrides
        d["missing"] = [k for k in f.requires if k not in have]
        fields.append(d)
    providers = disk.get("llm.providers") or {}
    tasks = disk.get("llm.tasks") or {}
    pend = pending_restart(ctx)
    return {
        "mode": ctx.mode, "readonly": ctx.readonly, "in_app": in_app, "service_running": service_running(ctx),
        "base": editor.version(), "settings_path": display_path(editor.path),
        "groups": [{"key": g, "label": group_label(g, label)} for g, label in settings_schema.GROUPS],
        "fields": fields,
        "llm": {"providers": provider_rows(providers, tasks, status), "tasks": tasks,
                "task_labels": {k: t(v) for k, v in TASKS},
                "types": {k: t(v) for k, v in PROVIDER_TYPES.items()},
                "running": running_llm(ctx)},
        "secrets": secret_rows(status),
        "contact_email": contact_email_of(status),
        "pending_restart": pend, "pending_restart_labels": restart_labels(pend),
        "last_change": last_change_info(editor),
        "heartbeat": heartbeat_info(ctx),
        "has_korea": _has_korea(ctx),
    }


def group_label(key: str, label: str) -> str:
    """设置分组的名字（按界面语言）。“盯盘”在词表里已经是灵敏度 / 异动页的“只盯盘”（Watch only），作为设置分组要译成 Monitoring。"""
    if key == "monitor" and i18n.is_en():
        return "Monitoring"
    return t(label)


def _has_korea(ctx: WebContext) -> bool:
    """持仓里有没有首尔代码（.KS / .KQ）：设置页据此决定显不显示“首尔股票行情（Naver）”那一项。"""
    try:
        return any(str(i.symbol).upper().endswith((".KS", ".KQ")) for i in ctx.settings.universe.holdings)
    except Exception:  # 配置不完整（测试、首次设置）：不显示也不出错
        return False


# ───────────────────────── 请求体 → patch / .env 改动 ─────────────────────────


def _clean_provider(name: str, raw: Any) -> tuple[dict[str, Any], str | None]:
    """前端回传的一个档案 → (配置 dict, 新 key 或 None)。去掉 GET 加的显示字段；lmstudio 是布尔时换成配置段。"""
    if not isinstance(raw, dict):
        raise BadRequest(t("大模型档案 {name} 应该是一个字典", name=name), f"llm.providers.{name}")
    key = raw.get("key")
    if key is not None and not isinstance(key, str):
        raise BadRequest(t("大模型档案 {name} 的 key 应该是文字", name=name), f"llm.providers.{name}")
    cfg = dict(raw.get("config")) if isinstance(raw.get("config"), dict) else {}
    lm = raw.get("lmstudio")
    cfg.update({k: v for k, v in raw.items() if k not in _DISPLAY_ONLY and k != "lmstudio"})
    if isinstance(lm, bool):  # GET 给的显示字段（是不是 LM Studio）：True 时保留 config 里的那一段，没有才补一段默认的
        if not lm:
            cfg.pop("lmstudio", None)
        elif not isinstance(cfg.get("lmstudio"), dict):
            cfg["lmstudio"] = {}
    elif lm is not None or "lmstudio" in raw:
        cfg["lmstudio"] = lm
    if isinstance(cfg.get("lmstudio"), dict):
        # 补齐成完整的一段（等于默认、文件里又没写的项写入时会去掉）：空字典 {} 换掉文件里原来带注释的那一段时，
        # settings_store 生成的 YAML 读不通（第 1 段的已知问题，见 .work/settings-ui/stage2-backend.md）
        from tickersentinel.config import LMStudioCfg

        cfg["lmstudio"] = {**LMStudioCfg().model_dump(), **cfg["lmstudio"]}
    return cfg, (key.strip() or None) if isinstance(key, str) else None


def llm_changes(editor: SettingsEditor, llm: Any) -> tuple[dict[str, Any], dict[str, str]]:
    """body.llm = {"providers": {名: 档案}, "tasks": {任务: [名…]}}（两块都可以省）→ (patch 的两块, 档案带来的新 key {变量名: 值})。
    先在这里查“删掉还在被任务用的档案”“任务引用了不存在的档案”，给出指向那一项的说明。"""
    if llm is None:
        return {}, {}
    if not isinstance(llm, dict):
        raise BadRequest(t("llm 应该是一个字典（providers / tasks）"), "llm")
    from tickersentinel.config import LLMTasks

    disk = editor.effective()
    disk_providers: dict[str, Any] = disk.get("llm.providers") or {}
    disk_tasks: dict[str, list[str]] = disk.get("llm.tasks") or {}
    providers_in, tasks_in = llm.get("providers"), llm.get("tasks")
    keys: dict[str, str] = {}
    providers: dict[str, dict[str, Any]] | None = None
    new_keys: dict[str, str] = {}
    if providers_in is not None:
        if not isinstance(providers_in, dict):
            raise BadRequest(t("llm.providers 应该是一个字典（名字 → 档案）"), "llm.providers")
        providers = {}
        for name, raw in providers_in.items():
            name = str(name).strip()
            if not name:
                raise BadRequest(t("大模型档案名不能为空"), "llm.providers")
            cfg, key = _clean_provider(name, raw)
            providers[name] = cfg
            if key:
                keys[name] = key
        # 内置的 claude_research：前端没传时保留文件里原来那份（不传 = 不动，不是删掉）
        try:
            file_providers = ((editor.current().get("llm") or {}).get("providers") or {})
        except Exception:
            file_providers = {}
        for name in BUILTIN_PROVIDERS:
            if name not in providers and isinstance(file_providers, dict) and name in file_providers:
                providers[name] = disk_providers.get(name) or file_providers[name]
    tasks: dict[str, list[str]] | None = None
    if tasks_in is not None:
        if not isinstance(tasks_in, dict):
            raise BadRequest(t("llm.tasks 应该是一个字典（任务 → 档案名列表）"), "llm.tasks")
        tasks = {}
        for task, names in tasks_in.items():
            if task not in LLMTasks.model_fields:
                raise BadRequest(t("没有这个任务：{task}", task=str(task)), f"llm.tasks.{task}")
            if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
                raise BadRequest(t("「{task}」用的模型应该是档案名的列表", task=t(TASK_LABELS.get(task, task))),
                                 f"llm.tasks.{task}")
            tasks[task] = [n.strip() for n in names if n.strip()]
    names_after = set(providers if providers is not None else disk_providers) | set(BUILTIN_PROVIDERS)
    tasks_after = {**disk_tasks, **(tasks or {})}
    if providers is not None:
        for name in disk_providers:
            if name in names_after:
                continue
            users = [task for task, ns in tasks_after.items() if name in (ns or [])]
            if users:
                raise BadRequest(t("大模型档案 {name} 还在被「{tasks}」使用：先从任务里拿掉再删", name=name,
                                   tasks=t("、").join(t(TASK_LABELS.get(u, u)) for u in users)), f"llm.providers.{name}")
    for task, ns in (tasks or {}).items():
        unknown = [n for n in ns if n not in names_after]
        if unknown:
            raise BadRequest(t("「{task}」引用了不存在的大模型档案：{names}", task=t(TASK_LABELS.get(task, task)),
                               names=", ".join(unknown)), f"llm.tasks.{task}")
    try:
        # llm.tasks 在 plan 里是整块替换：只发了几个任务时先和磁盘上的合并，没发的任务保持原样（不回到默认的 ["local"]）
        patch = llm_patch(providers, tasks_after if tasks is not None else None)
    except SettingsError as exc:
        raise BadRequest(t(str(exc)), "llm.providers") from None
    # 档案带来的新 key：写进它的 api_key_env（llm_patch 补好了；Claude 没写时读 ANTHROPIC_API_KEY）
    built = patch.get("llm.providers") or {}
    # 档案的密钥变量名：界面上只能用 *_API_KEY（.env 里只放行这一类）；磁盘上手写的别的名字（DEEPSEEK_TOKEN）原样保留可用
    allowed = profile_env_names(disk_providers)
    for name in (providers or {}):
        env = _key_env(built.get(name, {}))
        if env and not CUSTOM_KEY_RE.match(env) and env not in allowed:
            raise BadRequest(t("大模型档案 {name} 的密钥变量名 {env} 要以 _API_KEY 结尾（比如 {example}）", name=name,
                               env=env, example=api_key_env_for(name)), f"llm.providers.{name}")
    for name, key in keys.items():
        env = _key_env(built.get(name, {}))
        if env is None:
            raise BadRequest(t("大模型档案 {name} 是本机 / 局域网服务，不需要 key", name=name), f"llm.providers.{name}")
        new_keys[env] = key
    return patch, new_keys


def field_patch(patch_in: Any) -> dict[str, Any]:
    """body.patch = {点路径: 新值}；null = 恢复默认（删掉这一项，UNSET）。逐项按字段类型整理，出错指出是哪一项。"""
    if patch_in is None:
        return {}
    if not isinstance(patch_in, dict):
        raise BadRequest(t("patch 应该是一个字典（点路径 → 值）"), "patch")
    out: dict[str, Any] = {}
    for key, value in patch_in.items():
        key = str(key)
        if key in settings_schema.LLM_BLOCK_KEYS:
            raise BadRequest(t("大模型档案和任务放在 llm 里传"), key)
        if settings_schema.field(key) is None:
            raise BadRequest(t("{key} 不是可以在设置界面改的项", key=key), key)
        v = UNSET if value is None else value
        try:
            _coerce(key, v)  # 只为提前指出是哪一项不对；真正写入时 plan 再整理一遍
        except SettingsError as exc:
            raise BadRequest(t(str(exc)), key) from None
        out[key] = v
    return out


def env_changes(ctx: WebContext, secrets_in: Any, contact: Any, extra: dict[str, str],
                allowed: Collection[str] = ()) -> dict[str, str | None]:
    """body.secrets = {变量名: 新值}（null 或空字符串 = 清空）；body.contact_email = 邮箱（null / 空 = 清空 SEC 和 BLS 两项）；
    extra = 档案带来的新 key；allowed = 另外放行的变量名（profile_env_names：磁盘上档案手写的密钥名）。
    按 EnvFile 的规则逐项校验（不认识的名字、换行、格式）。值从不出现在说明里。"""
    out: dict[str, str | None] = {}
    if secrets_in is not None:
        if not isinstance(secrets_in, dict):
            raise BadRequest(t("secrets 应该是一个字典（变量名 → 值）"), "secrets")
        for name, value in secrets_in.items():
            name = str(name)
            if value is not None and not isinstance(value, str):
                raise BadRequest(t("{name} 的值应该是文字", name=name), name)
            out[name] = value.strip() if isinstance(value, str) and value.strip() else None
    if contact is not None:
        if not isinstance(contact, str):
            raise BadRequest(t("联系邮箱应该是文字"), "contact_email")
        if contact.strip():
            try:
                out.update(contact_email(contact))
            except EnvError:
                raise BadRequest(t("邮箱格式不对"), "contact_email") from None
        else:
            out.update({k: None for k in CONTACT_KEYS})
    out.update(extra)
    env = EnvFile(env_path_of(ctx))
    for name, value in out.items():
        try:
            env._check(name, value, allowed)
        except EnvError as exc:
            raise BadRequest(t(str(exc)), name) from None
    return out


def env_plan(ctx: WebContext, changes: dict[str, str | None]) -> list[dict[str, Any]]:
    """.env 里真正会变的几项：[{name, label, action: set|clear, old?, new?}]（old / new 只给非密钥）。"""
    try:
        now = EnvFile(env_path_of(ctx)).values()
    except Exception:
        now = {}
    rows = []
    for name, value in changes.items():
        old = (now.get(name) or "").strip()
        if (value or "") == old:
            continue
        ek = env_key(name)
        row: dict[str, Any] = {"name": name, "label": t(ek.label) if ek is not None else name,
                               "action": "set" if value else "clear"}
        if ek is not None and not ek.secret:
            row["old"], row["new"] = old or None, value
        rows.append(row)
    return rows


def plan_items(change) -> list[dict[str, Any]]:
    return [{"key": k, "label": item_label(k), "old": old, "new": new, "apply": settings_schema.apply_mode(k)}
            for k, old, new in change.items]


_KEY_IN_TEXT = re.compile(r"[a-z_]+(?:\.[a-z_0-9]+)+")


def error_key(message: str, patch: dict[str, Any]) -> str | None:
    """plan 报的错（pydantic 的“loc：msg”、“X 写进 YAML 后读回来不一样”……）是哪一项：说明里出现的第一个 patch 键。"""
    for key in sorted(patch, key=len, reverse=True):
        if key in message:
            return key
    m = _KEY_IN_TEXT.search(message)
    return m.group(0) if m else None
