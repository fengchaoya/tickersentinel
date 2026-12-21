"""飞书绑定（向导第 4 步和设置页推送组的“绑定会话”共用；设置界面第 4 段 §4）。

把 `tsen feishu setup` 的那一套搬到网页上：建长连接 → 等读者在飞书里给机器人发一句话 → 记下这个会话的 chat_id
（发送人的 open_id 一并记下，已有的不覆盖）→ 读者在网页上点确认才写 .env。**不直接用 lark_oapi.ws.Client**（决策 8）：
长连接一律走 notify/feishu.py 的 make_channel / start_long_connection / stop_long_connection。

- 嵌入模式（tsen run 的网页）里正在运行的推送渠道就是飞书、App ID 相同、长连接在线时：不再开第二条长连接（飞书只把事件投给
  其中一条），在现有渠道上挂一个一次性的监听（channel.on 返回的 unsubscribe，用完摘掉）。其余情况开临时连接。
- 设置模式 / 单独运行的 tsen web 里，同一个数据目录的 tsen run 正在用**同一个** App ID 的飞书长连接时也拒绝（409）：再开一条会和它抢消息，
  要在 app 的主窗口（嵌入网页、复用正在运行的连接）里绑定，或先停掉盯盘。
- 嵌入模式里正在运行的飞书渠道是**别的** App ID / 版本（或者这个进程里已有别的长连接）时拒绝（409）：SDK 一个进程只能有一条长连接
  （notify/feishu.py 的 LongConnectionBusy），另开一条会把正在运行的那条搞坏。要先重启盯盘，或停掉盯盘在设置模式里绑定。
- 临时连接 5 分钟没收到消息自动关（state = error）；收到第一条后机器人回一句“已收到……”，连接留到确认 / 取消 / 超时
  （收到消息后再过 5 分钟没确认也关掉连接，任务留着、照样能确认）。
- 同一时间只有一个绑定任务：再开一个会先关掉上一个（start 串行执行）。worktree 沙盒里默认不连飞书（ctx.feishu_blocked）。

接口（写接口要 token；预览模式 start / confirm 409）：
- GET  /api/feishu/guide?app_id=&domain=  飞书后台要做的事（每步带直达链接）
- POST /api/feishu/bind/start {app_id?, app_secret?, domain?}  → BindJob + secrets_saved / settings_saved（给了 key 先写进 .env；
  domain 写 notify.feishu_domain）；嵌入模式里有别的飞书长连接时 409 {busy: true}
- GET  /api/feishu/bind/{job}                                   → BindJob
- POST /api/feishu/bind/{job}/confirm {provider?: bool = true}  → 写 FEISHU_CHAT_ID（和 FEISHU_OWNER_OPEN_ID）+ notify.provider: feishu
- POST /api/feishu/bind/{job}/cancel
- POST /api/feishu/test {chat_id?}                              → 发一条测试消息（tsen feishu test 同一段逻辑）

BindJob JSON：{id, state: connecting|waiting|got|error, bot_name, chat: {chat_id, chat_type, sender_open_id}|null, error, hint,
reused, elapsed, timeout}
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from tickersentinel.secrets_store import EnvError, EnvFile
from tickersentinel.settings_store import SettingsError
from tickersentinel.web import check_text
from tickersentinel.web import settings_data as sd
from tickersentinel.web.context import WebContext
from tickersentinel.web.i18n import t

router = APIRouter()
log = logging.getLogger(__name__)

BIND_TIMEOUT = 300.0  # 秒：临时连接多久没收到消息就关
TEST_TIMEOUT = 45.0
DOMAINS = ("feishu", "lark")
CONSOLE = {"feishu": "https://open.feishu.cn", "lark": "https://open.larksuite.com"}
PERMISSIONS = ("im:message", "im:message:send_as_bot", "im:message.p2p_msg:readonly", "im:message.group_at_msg:readonly")
NO_MESSAGE = "没收到消息：检查事件订阅是否选了长连接、是否发布了版本"
BUSY = ("盯盘正在用另一个飞书应用（或另一个版本）的长连接，同一个程序里不能再开第二条。"
        "先重启盯盘让新的 App ID 生效再回来绑定；或者停掉盯盘，在设置模式（app 的设置窗口、tsen web --setup）里绑定。")

SERVICE_BUSY = ("盯盘正在运行，用的是同一个飞书应用的长连接：飞书只把消息投给其中一条，这里再开一条会和它抢消息"
                "（绑定的那句话可能收不到，发给机器人的提问也可能被吃掉）。请在 app 的主窗口（盯盘设置）里绑定，或者先停掉盯盘再绑定。")


class BindBusy(RuntimeError):
    """这个进程里已有一条别的飞书长连接（SDK 一个进程只能有一条）：不开临时连接。"""
CHAT_TYPES = {"p2p": "单聊", "group": "群聊", "topic_group": "话题群"}


# ───────── 绑定任务 ─────────


@dataclass
class BindJob:
    id: str
    app_id: str
    domain: str
    state: str = "connecting"  # connecting / waiting / got / error
    bot_name: str | None = None
    chat: dict[str, Any] | None = None
    error: str | None = None  # 中文原文（输出时过 t）
    detail: str | None = None  # 原始的出错说明（异常类型和消息，已去掉密钥；输出时过 check_text）
    hint: str | None = None
    reused: bool = False  # 挂在正在运行的推送渠道上（没有开第二条长连接）
    secret: str | None = field(default=None, repr=False)  # 只用来从出错说明里去掉它
    started: float = field(default_factory=time.monotonic)
    got_at: float | None = None  # 收到消息的时刻（monotonic）
    channel: Any = None
    unsubscribe: Callable[[], None] | None = None
    tasks: set[asyncio.Task] = field(default_factory=set)
    closed: bool = False

    def to_json(self, timeout: float) -> dict[str, Any]:
        return {"id": self.id, "state": self.state, "bot_name": self.bot_name, "chat": self.chat,
                "error": t(self.error) if self.error else None, "detail": check_text.text(self.detail),
                "hint": t(self.hint) if self.hint else None,
                "reused": self.reused, "elapsed": round(time.monotonic() - self.started, 1), "timeout": timeout}


def _defaults() -> dict[str, Any]:
    from tickersentinel.notify import feishu as fs

    return {"make_channel": fs.make_channel, "start": fs.start_long_connection, "stop": fs.stop_long_connection,
            "identity": fs.fetch_bot_identity, "post": fs.post}


class FeishuBinder:
    """绑定任务的管理（每个网页进程一个，放在 app.state.feishu_binder）。连接、取机器人名、发消息的几个函数可以换掉（测试用假的）。"""

    def __init__(self, *, make_channel: Callable | None = None, start: Callable | None = None, stop: Callable | None = None,
                 identity: Callable | None = None, post: Callable | None = None, timeout: float = BIND_TIMEOUT):
        self._fns = {"make_channel": make_channel, "start": start, "stop": stop, "identity": identity, "post": post}
        self.timeout = timeout
        self.jobs: dict[str, BindJob] = {}
        self._start_lock = asyncio.Lock()

    def fn(self, name: str) -> Callable:
        f = self._fns.get(name)
        if f is None:
            f = _defaults()[name]
        return f

    def get(self, job_id: str) -> BindJob | None:
        return self.jobs.get(job_id)

    def _spawn(self, job: BindJob, coro) -> None:
        task = asyncio.create_task(coro)
        job.tasks.add(task)
        task.add_done_callback(job.tasks.discard)

    async def start(self, ctx: WebContext, app_id: str, app_secret: str, domain: str) -> BindJob:
        # 串行：两个并发的 start 各自关掉旧任务再登记新任务时，先登记的那个会被后一个的清理漏掉（连接没人关、飞书的事件被它分走）
        async with self._start_lock:
            while self.jobs:  # 同一时间只有一个：逐个摘下、关掉
                _, old = self.jobs.popitem()
                await self.close(old)
            running = _running_feishu(ctx, app_id, domain)
            if running is None and (_other_feishu_live(ctx) or (self._fns["start"] is None and _process_busy())):
                raise BindBusy(BUSY)
            job = BindJob(secrets.token_hex(6), app_id, domain, secret=app_secret)
            self.jobs[job.id] = job
            handler = self._handler(job)
            if running is not None:  # 嵌入模式：挂在正在运行的渠道上，不开第二条长连接
                job.reused, job.channel = True, running._channel
                job.unsubscribe = job.channel.on("message", handler)
                job.state = "waiting"
            else:
                job.channel = self.fn("make_channel")(app_id, app_secret, domain)
                job.unsubscribe = job.channel.on("message", handler)
                self._spawn(job, self._connect(job))
            self._spawn(job, self._identity(job, app_secret))
            self._spawn(job, self._expire(job))
            return job

    def _handler(self, job: BindJob):
        async def on_message(m: Any) -> None:  # 在 SDK 的后台线程（它自己的事件循环）里被调用
            if job.closed or job.state in ("got", "error"):
                return
            sender = getattr(m, "sender_id", None) or getattr(getattr(m, "sender", None), "open_id", None) or None
            job.chat = {"chat_id": getattr(m, "chat_id", None), "chat_type": getattr(m, "chat_type", None) or "unknown",
                        "sender_open_id": sender}
            job.state, job.got_at = "got", time.monotonic()
            try:
                from tickersentinel.notify.feishu import BIND_ACK

                res = await job.channel.send(job.chat["chat_id"], self.fn("post")(BIND_ACK),
                                             {"reply_to": getattr(m, "message_id", None)})
                if res is not None and getattr(res, "success", True) is False:
                    log.warning("飞书绑定：回复发送失败：%s", getattr(res, "error", None))
            except Exception:  # 回不了话不影响绑定
                log.warning("飞书绑定：回复发送失败", exc_info=True)

        return on_message

    async def _connect(self, job: BindJob) -> None:
        from tickersentinel.notify.feishu import ConnectTimeout

        try:
            await self.fn("start")(job.channel)
        except ConnectTimeout:  # SDK 在后台继续重连，监听已经挂上：连上后照样能收到
            job.hint = "还在连接飞书（网络慢？），连上后照样能收到消息"
            if job.state == "connecting":
                job.state = "waiting"
            return
        except Exception as exc:  # noqa: BLE001 - 凭证错、没开机器人能力、网络不通
            if job.state in ("connecting", "waiting"):
                from tickersentinel.checks import scrub

                job.state, job.error = "error", "长连接建立失败"
                job.detail = scrub(f"{type(exc).__name__}: {exc}", [job.secret])[:300]
                job.hint = "检查 App ID / Secret 是否正确、应用是否已开通机器人能力"
            await self.close(job)
            return
        if job.state == "connecting":
            job.state = "waiting"

    async def _identity(self, job: BindJob, app_secret: str) -> None:
        from tickersentinel.notify.feishu import FeishuAuthError

        try:
            got = await asyncio.wait_for(self.fn("identity")(job.app_id, app_secret, job.domain), 20)
        except FeishuAuthError:
            if job.state in ("connecting", "waiting"):
                job.state, job.error = "error", "App ID / Secret 不对"
                job.hint = "到飞书开发者后台的“凭证与基础信息”页重新复制"
                await self.close(job)
            return
        except Exception:  # noqa: BLE001 - 取不到名字不影响绑定
            log.debug("飞书绑定：取机器人信息失败", exc_info=True)
            return
        if got:
            job.bot_name = got.get("name") or None
        elif job.hint is None:
            job.hint = "读不到机器人信息：确认已添加“机器人”能力并发布了版本"

    async def _expire(self, job: BindJob) -> None:
        await asyncio.sleep(self.timeout)
        if job.state in ("connecting", "waiting"):
            job.state, job.error = "error", NO_MESSAGE
            await self.close(job)
            return
        # 收到了消息、一直没确认也没取消（关了标签页）：再等一个超时就关掉连接；任务留着，确认照样能写（只用记下的会话）
        while not job.closed:
            got_at = job.got_at or time.monotonic()
            left = got_at + self.timeout - time.monotonic()
            if left <= 0:
                await self.close(job)
                return
            await asyncio.sleep(left)

    async def close(self, job: BindJob) -> None:
        """摘掉监听 / 关掉临时连接（可重复调用）。挂在正在运行的渠道上时只摘监听，绝不关那条连接。"""
        if job.closed:
            return
        job.closed = True
        current = asyncio.current_task()
        for task in list(job.tasks):
            if task is not current:
                task.cancel()
        if job.unsubscribe is not None:
            try:
                job.unsubscribe()
            except Exception:  # pragma: no cover
                pass
        if not job.reused and job.channel is not None:
            try:
                await self.fn("stop")(job.channel)
            except Exception:  # noqa: BLE001 - 没连上时 disconnect 也可能出错
                log.debug("飞书绑定：关闭临时连接出错", exc_info=True)

    async def cancel(self, job_id: str) -> bool:
        job = self.jobs.pop(job_id, None)
        if job is None:
            return False
        await self.close(job)
        return True

    async def aclose(self) -> None:
        for job in list(self.jobs.values()):
            await self.close(job)


def _running_feishu(ctx: WebContext, app_id: str, domain: str) -> Any | None:
    """嵌入模式下正在运行、长连接在线、同一个 App ID 和版本的飞书推送渠道（FeishuNotifier）；没有时 None。"""
    if ctx.mode != "embedded" or ctx.app is None:
        return None
    notifier = getattr(ctx.app, "notifier", None)
    inner = getattr(notifier, "inner", notifier)
    if getattr(inner, "name", None) != "feishu" or not getattr(inner, "_listening", False):
        return None
    creds = getattr(inner, "_creds", None) or (None, None, None)
    if creds[0] != app_id or creds[2] != domain or getattr(inner, "_channel", None) is None:
        return None
    return inner


def _other_feishu_live(ctx: WebContext) -> bool:
    """嵌入模式下正在运行的推送渠道是飞书、长连接在线或还在后台重连（但不能复用：App ID / 版本不同）。"""
    if ctx.mode != "embedded" or ctx.app is None:
        return False
    notifier = getattr(ctx.app, "notifier", None)
    inner = getattr(notifier, "inner", notifier)
    if getattr(inner, "name", None) != "feishu":
        return False
    thread = getattr(getattr(inner, "_channel", None), "_tsen_ws_thread", None)
    return bool(getattr(inner, "_listening", False)) or (thread is not None and thread.is_alive())


def _service_holds_app(ctx: WebContext, saved: dict[str, str], app_id: str) -> bool:
    """不是嵌入模式（设置模式、单独运行的 tsen web）：同一个数据目录的 tsen run 在跑、推送渠道是飞书、用的是同一个 App ID。
    这时另开一条同 App ID 的临时长连接，飞书只把事件投给其中一条（_running_feishu 只看得到本进程的渠道）。
    正在运行的 App ID 按 .env 里改之前的值算；心跳说 FEISHU_APP_ID 改过、要重启时，运行中的是别的应用，不算冲突。"""
    if ctx.mode == "embedded":
        return False
    from tickersentinel.web.setup_data import run_lock_held

    hb: dict[str, Any] | None = None
    running = False
    try:
        if ctx.storage is not None:
            rt = ctx.runtime()
            hb, running = rt.get("heartbeat"), bool(rt.get("running"))
    except Exception:
        hb = None
    running = running or run_lock_held(ctx)
    if not running:
        return False
    if hb and hb.get("channel"):
        channel = hb.get("channel")
    else:
        channel = getattr(getattr(ctx.settings, "notify", None), "provider", None) if ctx.settings is not None else None
    if channel != "feishu":
        return False
    if hb and "env:FEISHU_APP_ID" in (hb.get("restart_required") or []):
        return False
    return (saved.get("FEISHU_APP_ID") or None) == app_id


def _process_busy() -> bool:
    from tickersentinel.notify.feishu import long_connection_busy

    return long_connection_busy()


def binder_of(request: Request) -> FeishuBinder:
    st = request.app.state
    if getattr(st, "feishu_binder", None) is None:
        st.feishu_binder = FeishuBinder()
    return st.feishu_binder


async def shutdown(app: Any) -> None:
    """网页进程退出时关掉还开着的临时连接（setup_server、WebHandle.stop 调用）。"""
    binder = getattr(getattr(app, "state", None), "feishu_binder", None)
    if binder is not None:
        await binder.aclose()


# ───────── 路由 ─────────


def _ctx(request: Request) -> WebContext:
    return request.app.state.ctx


async def _json(request: Request) -> dict[str, Any]:
    try:
        data = await request.json()
    except ValueError:
        data = {}
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise HTTPException(400, t("请求体要是 JSON"))
    return data


def _str(data: dict[str, Any], name: str) -> str | None:
    v = data.get(name)
    if v is None:
        return None
    if not isinstance(v, str):
        raise HTTPException(400, t("{name} 应该是文字", name=name))
    return v.strip() or None


def _blocked(ctx: WebContext) -> None:
    if ctx.feishu_blocked:
        raise HTTPException(409, t(ctx.feishu_blocked))


def _readonly(ctx: WebContext) -> None:
    if ctx.readonly:
        raise HTTPException(409, t("预览模式（tsen web --preview）不写配置：要写入请用 tsen web 或 tsen run 打开的网页"))


def _env_values(ctx: WebContext) -> dict[str, str]:
    try:
        return EnvFile(sd.env_path_of(ctx)).values()
    except Exception:
        return {}


def _disk_domain(ctx: WebContext) -> str:
    try:
        return str(sd.editor_of(ctx).effective().get("notify.feishu_domain") or "feishu")
    except Exception:
        return ctx.settings.notify.feishu_domain if ctx.settings is not None else "feishu"


def guide(app_id: str | None, domain: str) -> dict[str, Any]:
    """飞书后台要做的事（每步一条直达链接；有 App ID 时直接到这个应用的那一页）。"""
    base = CONSOLE.get(domain, CONSOLE["feishu"])
    app = f"{base}/app/{app_id}" if app_id else None
    steps = [
        ("create", "创建企业自建应用", "在开发者后台点“创建企业自建应用”，名字随意（例如 TickerSentinel）。", f"{base}/app"),
        ("bot", "添加“机器人”能力", "应用详情 → 添加应用能力 → 机器人。", f"{app}/bot" if app else f"{base}/app"),
        ("credentials", "复制 App ID 和 App Secret", "“凭证与基础信息”页，填到左边的输入框。", f"{app}/baseinfo" if app else f"{base}/app"),
        ("permissions", "开通 4 个权限", "“权限管理”里搜索并开通：" + "、".join(PERMISSIONS), f"{app}/auth" if app else f"{base}/app"),
        ("events", "事件订阅选长连接", "“事件与回调” → 订阅方式选“使用长连接接收事件”并保存（要先点这里的“连接”），"
                               "再添加事件 im.message.receive_v1。", f"{app}/event" if app else f"{base}/app"),
        ("publish", "发布版本", "“版本管理与发布” → 创建版本 → 可用范围选你自己 → 申请发布。以后改权限都要重新发布。",
         f"{app}/version" if app else f"{base}/app"),
        ("message", "给机器人发一句话", "在飞书里找到这个机器人发一句话；想推送到群里就把它拉进群并 @ 它。", None),
    ]
    return {"domain": domain, "app_id": app_id, "console": f"{base}/app", "permissions": list(PERMISSIONS),
            "event": "im.message.receive_v1",
            "steps": [{"key": k, "title": t(a), "detail": t(b), "url": u} for k, a, b, u in steps]}


@router.get("/api/feishu/guide")
async def api_guide(request: Request, app_id: str | None = None, domain: str | None = None):
    ctx = _ctx(request)
    dom = domain if domain in DOMAINS else _disk_domain(ctx)
    aid = (app_id or "").strip() or _env_values(ctx).get("FEISHU_APP_ID") or None
    if aid is not None and not all(c.isalnum() or c in "_-" for c in aid):
        aid = None
    return {**guide(aid, dom), "blocked": t(ctx.feishu_blocked) if ctx.feishu_blocked else None}


async def _after_env(ctx: WebContext, new_settings, keys: list[str], env_names: list[str]) -> tuple[list[str], list[str], str]:
    from tickersentinel.web.pages.settings import _after_write

    return await _after_write(ctx, new_settings, keys, env_names)


def _write_setting(ctx: WebContext, key: str, value: Any):
    """改 settings.yaml 的一项（值已经是这样就不写）。返回 CommitResult 或 None。"""
    editor = sd.editor_of(ctx)
    change = editor.plan({key: value})
    if not change.items:
        return None
    return editor.commit(change, expect_base=change.base)


@router.post("/api/feishu/bind/start")
async def api_bind_start(request: Request):
    ctx = _ctx(request)
    _blocked(ctx)
    _readonly(ctx)
    data = await _json(request)
    app_id, app_secret, domain = _str(data, "app_id"), _str(data, "app_secret"), _str(data, "domain")
    if domain is not None and domain not in DOMAINS:
        raise HTTPException(400, t("domain 只能是 feishu 或 lark"))
    saved = _env_values(ctx)
    changes = {k: v for k, v in (("FEISHU_APP_ID", app_id), ("FEISHU_APP_SECRET", app_secret))
               if v is not None and saved.get(k) != v}
    env_saved: list[str] = []
    if changes:
        try:
            env_saved = EnvFile(sd.env_path_of(ctx)).update(changes)
        except EnvError as exc:
            return JSONResponse({"detail": t(str(exc)), "key": None}, status_code=400)
    setting_keys: list[str] = []
    new_settings = None
    if domain is not None and domain != _disk_domain(ctx):
        try:
            res = _write_setting(ctx, "notify.feishu_domain", domain)
        except SettingsError as exc:
            return JSONResponse({"detail": t(str(exc)), "key": "notify.feishu_domain"}, status_code=409)
        if res is not None:
            new_settings, setting_keys = res.settings, [k for k, _, _ in res.items]
    if env_saved or setting_keys:
        await _after_env(ctx, new_settings, setting_keys, env_saved)
    app_id = app_id or saved.get("FEISHU_APP_ID") or None
    app_secret = app_secret or saved.get("FEISHU_APP_SECRET") or None
    if not app_id or not app_secret:
        raise HTTPException(400, t("先填 App ID 和 App Secret（飞书开发者后台 → 凭证与基础信息）"))
    if _service_holds_app(ctx, saved, app_id):
        return JSONResponse({"detail": t(SERVICE_BUSY), "busy": True, "secrets_saved": env_saved, "settings_saved": setting_keys},
                            status_code=409)
    binder = binder_of(request)
    try:
        job = await binder.start(ctx, app_id, app_secret, domain or _disk_domain(ctx))
    except BindBusy as exc:
        return JSONResponse({"detail": t(str(exc)), "busy": True, "secrets_saved": env_saved, "settings_saved": setting_keys},
                            status_code=409)
    except RuntimeError as exc:  # 没装 SDK（make_channel）
        raise HTTPException(503, t(str(exc))) from exc
    return {**job.to_json(binder.timeout), "secrets_saved": env_saved, "settings_saved": setting_keys}


def _job_or_404(request: Request, job_id: str) -> BindJob:
    job = binder_of(request).get(job_id)
    if job is None:
        raise HTTPException(404, t("没有这个绑定任务（网页重启过？或者已经取消），重新开始"))
    return job


@router.get("/api/feishu/bind/{job_id}")
async def api_bind_get(request: Request, job_id: str):
    job = _job_or_404(request, job_id)
    return JSONResponse(job.to_json(binder_of(request).timeout), headers={"Cache-Control": "no-store"})


def _known_owner(ctx: WebContext, saved: dict[str, str]) -> str | None:
    """已知的主人 open_id：.env 的 FEISHU_OWNER_OPEN_ID（ou_ 开头才算），否则主库 kv 的 feishu:user_open_id
    （单聊里长连接记下的；嵌入模式和单独运行的 tsen web 是正式库，设置模式是内存库、读不到）。"""
    from tickersentinel.notify.feishu import OWNER_KEY, valid_owner_open_id

    env_owner = valid_owner_open_id(saved.get("FEISHU_OWNER_OPEN_ID"))
    if env_owner:
        return env_owner
    stores = [getattr(ctx.app, "storage", None) if ctx.app is not None else None, ctx.storage]
    for store in stores:
        if store is None:
            continue
        try:
            value = store.kv_get(OWNER_KEY)
        except Exception:  # noqa: BLE001 - 读不到就当不知道
            continue
        if value:
            return str(value)
    return None


def owner_note(chat_type: str, owner_known: bool) -> str:
    if chat_type == "p2p":
        return "单聊：机器人只和你对话。"
    if owner_known:
        return "群聊里只回答你：已记下你的 open_id。"
    return "不知道你是谁时群消息一律忽略（决策 14）：在设置里填“飞书主人 open_id”。"


@router.post("/api/feishu/bind/{job_id}/confirm")
async def api_bind_confirm(request: Request, job_id: str):
    ctx = _ctx(request)
    _readonly(ctx)
    binder = binder_of(request)
    job = _job_or_404(request, job_id)
    data = await _json(request)
    set_provider = data.get("provider", True)
    if not isinstance(set_provider, bool):
        raise HTTPException(400, t("provider 应该是 true 或 false"))
    if job.state != "got" or not job.chat or not job.chat.get("chat_id"):
        return JSONResponse({"detail": t("还没收到消息：先在飞书里给机器人发一句话"), "state": job.state}, status_code=409)
    chat = dict(job.chat)
    saved = _env_values(ctx)
    changes = {"FEISHU_CHAT_ID": chat["chat_id"]}
    sender = str(chat.get("sender_open_id") or "")
    ctype = str(chat.get("chat_type") or "unknown")
    known_owner = _known_owner(ctx, saved)
    owner_recorded = False
    # 只在单聊里记主人（群里第一条消息可能是别人 @ 机器人）；.env 或 kv 里已经有主人时不覆盖（.env 的优先，写了就等于换掉 kv 里的）
    if ctype == "p2p" and sender.startswith("ou_") and not known_owner:
        changes["FEISHU_OWNER_OPEN_ID"] = sender
        owner_recorded = True
    changes = {k: v for k, v in changes.items() if saved.get(k) != v}
    try:
        env_saved = EnvFile(sd.env_path_of(ctx)).update(changes) if changes else []
    except EnvError as exc:
        return JSONResponse({"detail": t(str(exc)), "key": None}, status_code=400)
    setting_keys: list[str] = []
    new_settings = None
    if set_provider:
        try:
            res = _write_setting(ctx, "notify.provider", "feishu")
        except SettingsError as exc:
            body = {"detail": t("会话已保存，推送渠道没改：{e}", e=t(str(exc))), "secrets_saved": env_saved}
            if env_saved:
                await _after_env(ctx, None, [], env_saved)
            return JSONResponse(body, status_code=409)
        if res is not None:
            new_settings, setting_keys = res.settings, [k for k, _, _ in res.items]
    applied, restart, note = await _after_env(ctx, new_settings, setting_keys, env_saved)
    await binder.close(job)
    binder.jobs.pop(job.id, None)
    owner_known = bool(known_owner) or owner_recorded
    return {"ok": True, "chat": chat, "chat_type_label": t(CHAT_TYPES.get(ctype, "会话")),
            "owner_recorded": owner_recorded, "owner_note": t(owner_note(ctype, owner_known)),
            "provider_set": bool(setting_keys), "secrets_saved": env_saved,
            "applied": [{"key": k, "label": sd.item_label(k)} for k in applied],
            "restart": [{"key": k, "label": sd.item_label(k)} for k in restart], "note": note}


@router.post("/api/feishu/bind/{job_id}/cancel")
async def api_bind_cancel(request: Request, job_id: str):
    if not await binder_of(request).cancel(job_id):
        raise HTTPException(404, t("没有这个绑定任务（网页重启过？或者已经取消），重新开始"))
    return {"ok": True}


@router.post("/api/feishu/test")
async def api_test(request: Request):
    """向会话发一条测试消息和一条回复（tsen feishu test 同一段逻辑）。chat_id 不给就用 .env 里的 FEISHU_CHAT_ID。"""
    from tickersentinel.notify.feishu import FeishuNotifier, send_test_messages
    from tickersentinel.timeutil import UTC

    ctx = _ctx(request)
    _blocked(ctx)
    data = await _json(request)
    saved = _env_values(ctx)
    chat_id = _str(data, "chat_id") or saved.get("FEISHU_CHAT_ID") or None
    app_id, app_secret = saved.get("FEISHU_APP_ID") or None, saved.get("FEISHU_APP_SECRET") or None
    if not app_id or not app_secret:
        raise HTTPException(400, t("先填 App ID 和 App Secret（飞书开发者后台 → 凭证与基础信息）"))
    if not chat_id:
        raise HTTPException(400, t("还没有会话：先完成“绑定会话”"))
    domain = _disk_domain(ctx)
    binder = binder_of(request)
    try:
        channel = binder.fn("make_channel")(app_id, app_secret, domain)
        notifier = FeishuNotifier(app_id, app_secret, chat_id, domain=domain, channel=channel)
        tz = ctx.settings.tz if ctx.settings is not None else UTC
        mid = await asyncio.wait_for(send_test_messages(notifier, tz), TEST_TIMEOUT)
    except TimeoutError:
        return JSONResponse({"ok": False, "detail": t("超时（{n} 秒）", n=f"{TEST_TIMEOUT:g}")}, status_code=502)
    except Exception as exc:  # noqa: BLE001 - SDK / 网络 / 权限：说明里不带密钥
        from tickersentinel.checks import scrub

        msg = scrub(f"{type(exc).__name__}: {exc}", [app_secret, app_id])
        return JSONResponse({"ok": False, "detail": t("发送失败：{e}", e=check_text.text(msg))}, status_code=502)
    return {"ok": True, "message_id": mid, "chat_id": chat_id, "note": t("已发送测试消息，请在飞书里查看。")}
