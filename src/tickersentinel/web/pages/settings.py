"""设置页（/settings）：网页上改 settings.yaml 和 .env（设置界面第 2 段，.work/settings-ui/stage2-spec.md）。

**API 优先**：页面上的一切都来自下面的 JSON 接口，页面脚本只负责渲染和收集输入（以后换外观 / 原生界面，接口原样复用）。
数据的整理在 web/settings_data.py。写接口照常要 token（security.py）；预览模式（tsen web --preview）下 save / undo 一律 409。

- GET  /settings                     页面骨架（templates/settings/index.html；内容全由 static/js/settings.js 从接口渲染）
- GET  /api/settings                 整份设置：字段（磁盘生效值 / 默认 / 运行中的值）、大模型档案与任务、密钥状态（只给填没填、末 4 位）、
                                     待重启项、最近一次修改、心跳
- POST /api/settings/plan            {patch, secrets, contact_email, llm} → 改前 → 改后（不写）
- POST /api/settings/save            {patch, secrets, contact_email, llm, expect_base} → 先 .env、再 settings.yaml；嵌入模式随即热应用
- POST /api/settings/undo            {expect_id} → 撤销最近一次 settings.yaml 的修改（密钥没有历史）
- GET  /api/settings/lmstudio        ?base_url= → LM Studio 装了没有、开着没有、有哪些模型（不加载、不启动）
- POST /api/settings/test            {target: llm|feishu|finnhub|alpaca|dart, …} → 用候选值测一次连接（不写任何东西）；
                                     llm 放后台任务（可能要加载模型、几分钟），返回 {job}，再轮询 GET /api/settings/test/{id}
- GET  /api/settings/checks/groups   体检的分组
- POST /api/settings/checks/{group}  跑这一组体检（checks.run_checks；前端逐组请求、逐组显示；设置模式里用按需建的 dry-run App）

请求体的约定（settings_data.py）：patch 的值 null = 恢复默认（删掉这一项）；secrets 的值 null 或空字符串 = 清空；
llm.providers 是整块替换（{名字: 档案}，档案可以带一次性的 "key"：写进它的 api_key_env），llm.tasks 是 {任务: [档案名…]}。
密钥的值只出现在请求体里：不进日志、错误说明和任何响应。
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from tickersentinel import checks, settings_schema
from tickersentinel.secrets_store import EnvError, EnvFile
from tickersentinel.settings_store import SettingsConflict, SettingsError, is_private_host
from tickersentinel.web import settings_data as sd
from tickersentinel.web.common import in_app, render
from tickersentinel.web.context import WebContext
from tickersentinel.web.i18n import t

router = APIRouter()
log = logging.getLogger(__name__)

TEST_TIMEOUT = checks.PROBE_TIMEOUT + 15  # 秒：快的探针（飞书 / Finnhub / Alpaca / DART / LM Studio 列模型）外面再包一层
LLM_JOB_TIMEOUT = checks.LLM_TIMEOUT + 30  # 秒：大模型测试（LM Studio 可能先加载模型）
CHECK_GROUP_TIMEOUT = 900.0  # 秒：一组体检（各项自己有时限；这是兜底）
KEEP_JOBS = 8
LMSTUDIO_DOWNLOAD = "https://lmstudio.ai"
MIN_CONTEXT = 32768  # 建议的上下文长度（决策 12：调用前主动加载 32k）
TEST_TARGETS = ("llm", "feishu", "finnhub", "alpaca", "dart")


def _ctx(request: Request) -> WebContext:
    return request.app.state.ctx


def _bad(exc: sd.BadRequest) -> JSONResponse:
    return JSONResponse({"detail": exc.detail, "key": exc.key}, status_code=400)


def _readonly_guard(ctx: WebContext) -> None:
    if ctx.readonly:
        raise HTTPException(409, t("预览模式（tsen web --preview）不写配置：要写入请用 tsen web 或 tsen run 打开的网页"))


async def _json(request: Request) -> dict[str, Any]:
    try:
        data = await request.json()
    except ValueError as exc:
        raise HTTPException(400, t("请求体要是 JSON")) from exc
    if not isinstance(data, dict):
        raise HTTPException(400, t("请求体要是 JSON"))
    return data


# ───────── 页面 ─────────


@router.get("/settings")
async def page(request: Request):
    return render(request, "settings/index.html", nav="settings")


@router.get("/api/settings")
async def api_get(request: Request):
    return JSONResponse(sd.build_payload(_ctx(request), in_app=in_app(request)), headers={"Cache-Control": "no-store"})


# ───────── 出方案 / 保存 / 撤销 ─────────


def _collect(ctx: WebContext, editor, data: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str | None]]:
    """请求体 → (settings.yaml 的 patch, .env 的改动)。不对抛 BadRequest。"""
    patch = sd.field_patch(data.get("patch"))
    llm_patch, llm_keys = sd.llm_changes(editor, data.get("llm"))
    patch.update(llm_patch)
    env = sd.env_changes(ctx, data.get("secrets"), data.get("contact_email"), llm_keys,
                         sd.disk_profile_env_names(editor))
    return patch, env


def _plan(editor, patch: dict[str, Any]):
    """editor.plan，出错转成 BadRequest（指出是哪一项）。"""
    try:
        return editor.plan(patch)
    except SettingsError as exc:
        raise sd.BadRequest(t(str(exc)), sd.error_key(str(exc), patch)) from None


@router.post("/api/settings/plan")
async def api_plan(request: Request):
    ctx = _ctx(request)
    data = await _json(request)
    editor = sd.editor_of(ctx)
    try:
        patch, env = _collect(ctx, editor, data)
        change = _plan(editor, patch) if patch else None
    except sd.BadRequest as exc:
        return _bad(exc)
    return {"items": sd.plan_items(change) if change is not None else [], "secrets": sd.env_plan(ctx, env),
            "base": editor.version(), "error": None}


def _llm_env_names(settings) -> set[str]:
    from tickersentinel.llm.client import provider_key_env

    return {k for p in settings.llm.providers.values() if (k := provider_key_env(p))}


async def _after_write(ctx: WebContext, new_settings, setting_keys: list[str], env_names: list[str],
                       ) -> tuple[list[str], list[str], str]:
    """写完之后：嵌入模式热应用（App.after_settings_write、reload_env），单独运行时让本进程也读到（refresh_scope），
    再把这次的改动分成“已生效”和“要重启”。返回 (applied, restart, note)；元素是点路径或 env:<KEY>。"""
    keys = [*setting_keys, *(f"env:{n}" for n in env_names)]
    if not keys:
        return [], [], t("没有改动。")
    app = ctx.app
    if ctx.mode == "setup":
        # 设置模式：只写文件，启动盯盘时整份读进去。本进程按磁盘重读（.env 也写进进程环境：体检要用）。
        # 一般是盯盘没在跑（没有“待重启”）；端口被占、服务照常在跑却没起网页时（外壳打开设置模式改端口）要重启才生效
        if ctx.refresh_scope is not None:
            try:
                await ctx.refresh_scope()
            except Exception:
                log.exception("设置模式写入后重读配置失败")
        if sd.service_running(ctx):
            return [], keys, t("已写入：重启盯盘后生效。")
        return keys, [], t("已写入：启动盯盘后生效。")
    if ctx.mode == "embedded" and app is not None:
        if new_settings is not None:
            await app.after_settings_write(new_settings)
        if env_names:
            try:
                app.reload_env()
            except Exception:  # .env 已经写好；进程里读不到就等下一分钟的 maybe_reload_scope
                log.exception("设置页写完 .env 后重新读取失败")
        pend = [str(p) for p in app.pending_restart]

        def needs_restart(k: str) -> bool:
            if k.startswith("env:"):
                return k in pend
            return any(p == k or p.startswith(k + ".") or k.startswith(p + ".") for p in pend if not p.startswith("env:"))

        applied = [k for k in keys if not needs_restart(k)]
        restart = [k for k in keys if needs_restart(k)]
        note = (t("已生效 {a} 项；{r} 项要重启盯盘才生效", a=len(applied), r=len(restart)) if restart
                else t("已全部生效，不用重启。"))
        return applied, restart, note
    # 单独运行（或测试里没有 App）：只写文件。本进程（tsen web）自己的设置也跟上（涨跌颜色这类网页用的）
    if ctx.refresh_scope is not None:
        try:
            await ctx.refresh_scope()
        except Exception:
            log.exception("设置页写入后重读配置失败")
    llm_envs = _llm_env_names(new_settings if new_settings is not None else ctx.settings)
    applied = [k for k in keys if (k[4:] in llm_envs if k.startswith("env:") else settings_schema.apply_mode(k) == "hot")]
    restart = [k for k in keys if k not in applied]
    if ctx.runtime()["running"]:
        note = t("已写入。正在运行的盯盘一分钟内读到；标着“重启后生效”的要重启盯盘。")
    else:
        note = t("已写入。盯盘没在运行：下次启动时生效。")
    return applied, restart, note


def _named(keys: list[str]) -> list[dict[str, str]]:
    return [{"key": k, "label": sd.item_label(k)} for k in keys]


def _result(ctx: WebContext, editor, applied: list[str], restart: list[str], note: str, **extra: Any) -> dict[str, Any]:
    pend = sd.pending_restart(ctx)
    return {"ok": True, "applied": _named(applied), "restart": _named(restart), "base": editor.version(), "note": note,
            "last_change": sd.last_change_info(editor), "pending_restart": pend,
            "pending_restart_labels": sd.restart_labels(pend), **extra}


@router.post("/api/settings/save")
async def api_save(request: Request):
    ctx = _ctx(request)
    _readonly_guard(ctx)
    data = await _json(request)
    editor = sd.editor_of(ctx)
    expect = data.get("expect_base")
    try:
        patch, env = _collect(ctx, editor, data)
        if patch and editor.version() != expect:  # 写 .env 之前先核对：别处改过 settings.yaml 就什么都不写
            return JSONResponse({"detail": t("配置文件在别处被改过，请重新载入"), "reload": True}, status_code=409)
        change = _plan(editor, patch) if patch else None
    except sd.BadRequest as exc:
        return _bad(exc)
    env_rows = sd.env_plan(ctx, env)
    env_saved: list[str] = []
    if env_rows:
        try:
            env_saved = EnvFile(sd.env_path_of(ctx)).update({r["name"]: env[r["name"]] for r in env_rows},
                                                            extra_keys=sd.disk_profile_env_names(editor))
        except EnvError as exc:  # 说明里只有变量名，没有值
            return JSONResponse({"detail": t(str(exc)), "key": None}, status_code=400)
    result = None
    if change is not None and change.items:
        try:
            result = editor.commit(change, expect_base=expect)
        except SettingsError as exc:
            conflict = isinstance(exc, SettingsConflict)
            body: dict[str, Any] = {"detail": t(str(exc)), "reload": conflict, "key": sd.error_key(str(exc), patch)}
            if env_saved:  # 不回滚密钥：.env 已经写好，照常让它生效
                await _after_write(ctx, None, [], env_saved)
                body["detail"] = t("密钥已保存，其余没保存：{e}", e=t(str(exc)))
                body["secrets_saved"] = env_saved
            return JSONResponse(body, status_code=409 if conflict else 400)
    keys = [k for k, _, _ in result.items] if result is not None else []
    applied, restart, note = await _after_write(ctx, result.settings if result is not None else None, keys, env_saved)
    return _result(ctx, editor, applied, restart, note, secrets_saved=env_saved)


@router.post("/api/settings/undo")
async def api_undo(request: Request):
    ctx = _ctx(request)
    _readonly_guard(ctx)
    data = await _json(request)
    expect = data.get("expect_id")
    if not expect:
        raise HTTPException(400, t("缺少 expect_id"))
    editor = sd.editor_of(ctx)
    try:
        result = editor.undo(str(expect))
    except SettingsConflict as exc:
        return JSONResponse({"detail": t(str(exc)), "reload": True}, status_code=409)
    except SettingsError as exc:
        return JSONResponse({"detail": t(str(exc)), "reload": False}, status_code=400)
    keys = [k for k, _, _ in result.items]
    applied, restart, note = await _after_write(ctx, result.settings, keys, [])
    return _result(ctx, editor, applied, restart, note, undone=result.history_id)


# ───────── 探针（都不写任何东西） ─────────


def _secret_values(ctx: WebContext) -> list[str]:
    """.env 里所有密钥的值（清洗探针 / 体检的说明用：探针自己清洗过，这里再兜一层）。"""
    from tickersentinel.secrets_store import env_key

    try:
        vals = EnvFile(sd.env_path_of(ctx)).values()
    except Exception:
        return []
    out = []
    for name, v in vals.items():
        ek = env_key(name)
        if v and (ek.secret if ek is not None else not name.startswith("TICKERSENTINEL_")):
            out.append(v)
    return out


def _check_json(check: checks.Check, secrets: list[str | None] = ()) -> dict[str, Any]:
    d = check.to_dict()
    for k in ("title", "detail", "hint"):
        d[k] = t(checks.scrub(str(d.get(k) or ""), secrets))
    return d


def _lmstudio_origin(url: str) -> str | None:
    """LM Studio 地址只留 scheme://host[:port]（去掉路径、查询、片段、用户名密码）；不是 http(s) 或没有主机名为 None。
    探针只会去读 {origin}/api/v0/models 和 {origin}/v1/models，调用方塞不进别的路径和参数。"""
    from urllib.parse import urlsplit

    try:
        u = urlsplit(url.strip())
        port = u.port
    except ValueError:
        return None
    if u.scheme not in ("http", "https") or not u.hostname:
        return None
    host = f"[{u.hostname}]" if ":" in u.hostname else u.hostname
    return f"{u.scheme}://{host}" + (f":{port}" if port else "")


@router.get("/api/settings/lmstudio")
async def api_lmstudio(request: Request, base_url: str | None = None):
    """LM Studio 的状态（装了没有、开着没有、有哪些模型）。

    这是个不要 token 的 GET，别的网站也能让浏览器发（<img src=…>），而 tsen 进程不受浏览器的本地网络访问限制：
    浏览器标明是跨站发来的（Sec-Fetch-Site 不是 same-origin / none）一律 403；地址只认本机 / 局域网，
    并且只留 scheme://host:port（2026-12-13 审查：原样保留路径和查询时，能借 tsen 向局域网设备发任意路径的 GET）。"""
    site = request.headers.get("sec-fetch-site")
    if site is not None and site not in ("same-origin", "none"):
        return JSONResponse({"detail": t("只接受本页发起的请求")}, status_code=403)
    ctx = _ctx(request)
    lms_path = None
    for p in ctx.settings.llm.providers.values():
        if p.lmstudio is not None:
            base_url = base_url or p.base_url
            lms_path = p.lmstudio.lms_path
            break
    origin = _lmstudio_origin(base_url or checks.LMSTUDIO_DEFAULT_URL)
    if origin is None or not is_private_host(sd._host(origin)):
        return JSONResponse({"detail": t("LM Studio 的地址只能是本机或局域网"), "key": "base_url"}, status_code=400)
    base_url = origin
    try:
        got = await asyncio.wait_for(checks.probe_lmstudio(base_url, lms_path=lms_path), TEST_TIMEOUT)
    except TimeoutError:
        got = {"installed": None, "running": False, "models": [], "error": "超时"}
    got = dict(got)
    got["error"] = t(got.get("error")) if got.get("error") else None
    return {**got, "base_url": base_url, "download_url": LMSTUDIO_DOWNLOAD, "min_context": MIN_CONTEXT}


@dataclass
class ProbeJob:
    id: int
    target: str
    label: str
    status: str = "running"  # running / done / error
    check: dict[str, Any] | None = None  # 原始的 Check.to_dict()（读的时候再按界面语言翻）
    started: float = field(default_factory=time.monotonic)
    finished: float | None = None
    task: asyncio.Task | None = None

    def to_json(self) -> dict[str, Any]:
        check = None
        if self.check is not None:
            check = {**self.check, "title": t(self.check.get("title")), "detail": t(self.check.get("detail")),
                     "hint": t(self.check.get("hint"))}
        return {"id": self.id, "target": self.target, "label": self.label, "status": self.status, "check": check,
                "elapsed": round((self.finished or time.monotonic()) - self.started, 1)}


class ProbeJobs:
    """慢的连接测试（大模型：LM Studio 可能先加载模型）放后台任务，页面轮询。同一时间只跑一个；结果只留在内存里（最近几个）。"""

    def __init__(self, timeout: float = LLM_JOB_TIMEOUT):
        self.timeout = timeout
        self._ids = itertools.count(1)
        self._jobs: dict[int, ProbeJob] = {}

    def get(self, job_id: int) -> ProbeJob | None:
        return self._jobs.get(job_id)

    def running(self) -> ProbeJob | None:
        return next((j for j in self._jobs.values() if j.status == "running"), None)

    def start(self, target: str, label: str, make: Callable[[], Awaitable[checks.Check]], *,
              secrets: list[str | None] = ()) -> ProbeJob:
        if self.running() is not None:
            raise RuntimeError("busy")
        job = ProbeJob(next(self._ids), target, label)
        self._jobs[job.id] = job
        for old in sorted(self._jobs)[:-KEEP_JOBS]:
            self._jobs.pop(old, None)
        job.task = asyncio.create_task(self._run(job, make, list(secrets)))
        return job

    async def _run(self, job: ProbeJob, make: Callable[[], Awaitable[checks.Check]], secrets: list[str | None]) -> None:
        try:
            got = await asyncio.wait_for(make(), self.timeout)
            job.check, job.status = checks._scrubbed(got, secrets).to_dict(), "done"
        except TimeoutError:
            job.check = checks.Check(f"{job.target}.probe", job.target, "bad", job.label, "超时").to_dict()
            job.status = "error"
        except Exception as exc:  # noqa: BLE001 - 探针本身已兜错；这里防万一（说明里不带请求体）
            log.warning("设置页的连接测试出错：%s", type(exc).__name__)
            job.check = checks.Check(f"{job.target}.probe", job.target, "bad", job.label, type(exc).__name__).to_dict()
            job.status = "error"
        finally:
            job.finished = time.monotonic()


def _jobs(request: Request) -> ProbeJobs:
    st = request.app.state
    if getattr(st, "settings_jobs", None) is None:
        st.settings_jobs = ProbeJobs()
    return st.settings_jobs


async def _quick(target: str, coro: Awaitable[checks.Check], secrets: list[str | None]) -> dict[str, Any]:
    try:
        got = await asyncio.wait_for(coro, TEST_TIMEOUT)
    except TimeoutError:
        got = checks.Check(f"{target}.probe", target, "bad", target, t("超时（{n} 秒）", n=f"{TEST_TIMEOUT:g}"))
    return _check_json(got, secrets)


def _str(data: dict[str, Any], name: str) -> str | None:
    v = data.get(name)
    if v is None:
        return None
    if not isinstance(v, str):
        raise sd.BadRequest(t("{name} 应该是文字", name=name), name)
    return v.strip() or None


@router.post("/api/settings/test")
async def api_test(request: Request):
    """用候选值测一次连接。没给的 key 用 .env 里已有的。快的直接返回 Check；大模型返回 {job}（轮询 /api/settings/test/{id}）。"""
    ctx = _ctx(request)
    data = await _json(request)
    target = data.get("target")
    if target not in TEST_TARGETS:
        return JSONResponse({"detail": t("不认识的测试对象"), "key": "target"}, status_code=400)
    try:
        saved = EnvFile(sd.env_path_of(ctx)).values()
    except Exception:
        saved = {}
    secrets = _secret_values(ctx)

    def pick(field_name: str, env_name: str) -> str | None:
        v = _str(data, field_name) or saved.get(env_name) or None
        secrets.append(v)
        return v

    try:
        if target == "feishu":
            domain = _str(data, "domain") or ctx.settings.notify.feishu_domain
            return await _quick("notify", checks.probe_feishu(pick("app_id", "FEISHU_APP_ID"),
                                                              pick("app_secret", "FEISHU_APP_SECRET"), domain), secrets)
        if target == "finnhub":
            return await _quick("news", checks.probe_finnhub(pick("key", "FINNHUB_API_KEY")), secrets)
        if target == "alpaca":
            return await _quick("prices", checks.probe_alpaca(pick("key_id", "ALPACA_API_KEY_ID"),
                                                              pick("secret", "ALPACA_API_SECRET_KEY")), secrets)
        if target == "dart":
            return await _quick("news", checks.probe_dart(pick("key", "OPENDART_API_KEY")), secrets)
        # 大模型：档案按保存时一样补齐（LM Studio 关思考、api_key_env……），再在后台测
        name = _str(data, "name") or "probe"
        cfg, key = sd._clean_provider(name, data.get("provider"))
        key = _str(data, "key") or key
        try:
            built = sd.llm_patch({name: cfg}, None)["llm.providers"][name]
        except SettingsError as exc:
            raise sd.BadRequest(t(str(exc)), "provider") from None
        if not key and (env_name := sd._key_env(built)):
            key = saved.get(env_name) or None  # 没给新 key：用 .env 里已有的（为 None 时 probe_llm 读进程环境）
    except sd.BadRequest as exc:
        return _bad(exc)
    jobs = _jobs(request)
    label = t("大模型 {name}", name=name)
    try:
        job = jobs.start("llm", label, lambda: checks.probe_llm(built, key, name=name, timeout=checks.LLM_TIMEOUT),
                         secrets=[*secrets, key])
    except RuntimeError:
        cur = jobs.running()
        return JSONResponse({"detail": t("已经有一个测试在跑，等它跑完再试"), "job": cur.to_json() if cur else None},
                            status_code=409)
    return {"job": job.to_json()}


@router.get("/api/settings/test/{job_id}")
async def api_test_job(request: Request, job_id: int):
    job = _jobs(request).get(job_id)
    if job is None:
        raise HTTPException(404, t("没有这个测试（网页重启过？）"))
    return job.to_json()


# ───────── 体检 ─────────


@router.get("/api/settings/checks/groups")
async def api_check_groups(request: Request):
    ctx = _ctx(request)
    return {"groups": [{"key": g, "label": t(sd.CHECK_GROUP_LABELS.get(g, g))} for g in checks.GROUPS],
            "available": ctx.app is not None or ctx.checks_app is not None}


@router.post("/api/settings/checks/{group}")
async def api_check_group(request: Request, group: str):
    """跑一组体检（不写配置；嵌入模式用正在跑的 App，单独运行 / 预览用 tsen web 建的那一个）。事件日历那组会真的刷新一次事件。"""
    ctx = _ctx(request)
    if group not in checks.GROUPS:
        raise HTTPException(404, t("没有这一组体检"))
    if ctx.app is None and ctx.checks_app is None:
        raise HTTPException(503, t("这个网页没有内核可以体检"))
    try:
        if ctx.app is not None:
            rows = await asyncio.wait_for(checks.run_checks(ctx.app, [group]), CHECK_GROUP_TIMEOUT)
        else:  # 设置模式：按需建的 dry-run App（内存库，和 tsen check 一样），几组共用、闲置后关掉
            async with ctx.checks_app() as app:
                rows = await asyncio.wait_for(checks.run_checks(app, [group]), CHECK_GROUP_TIMEOUT)
    except TimeoutError:
        rows = [checks.Check(f"{group}.error", group, "bad", t(sd.CHECK_GROUP_LABELS.get(group, group)),
                             t("超时（{n} 秒）", n=f"{CHECK_GROUP_TIMEOUT:g}"))]
    secrets = _secret_values(ctx)
    return {"group": group, "label": t(sd.CHECK_GROUP_LABELS.get(group, group)),
            "checks": [_check_json(c, secrets) for c in rows]}
