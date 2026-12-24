"""飞书推送（双向）：基于官方 SDK lark-oapi 1.7+ 的 FeishuChannel。安装：uv pip install -e ".[feishu]"。

- 发送：机器人以应用身份把消息发到 FEISHU_CHAT_ID（和机器人的单聊或某个群，形如 oc_xxx）。
  消息用富文本 post（标题 + Markdown 正文）；SDK 负责把 Markdown 转成飞书格式、超长自动拆成多条、
  可重试的错误（限流、网络）自动重试。归因用 reply_to 挂在对应的异动消息下面。
  发送只走 HTTP 接口，不依赖长连接，所以一次性命令（tsen brief --send）也能推送。
- 接收：长连接（WebSocket，不需要公网地址）。只处理来自 FEISHU_CHAT_ID 的消息，其他会话一律忽略，
  避免别人把你的机器人拉进群后消耗你的大模型额度。FEISHU_CHAT_ID 是群时，群里只接受“主人”的消息
  （FEISHU_OWNER_OPEN_ID，没填时用日历 / 多维表格共享用的那个 open_id，kv feishu:user_open_id）：
  否则同群的其他人也能 /scope 改配置、确认别人提出的改动。单聊里只有你自己，照常接受，
  并且第一次收到时把发送人记成主人（日历 / 多维表格的共享也就不用再猜 open_id）。
- 线程：FeishuChannel 在自己的后台线程和事件循环里收消息；收到后把处理逻辑交回主程序的事件循环执行
  （主程序的大模型、数据库客户端都绑定在主循环上），回复再由 SDK 发出（它每次请求都新建 HTTP 客户端，跨循环安全）。

飞书后台的设置步骤见 docs/zh/feishu.md「推送：飞书」；`tsen feishu setup` 用来建立长连接并查出 chat_id，`tsen feishu test` 发测试消息。
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import Any

import httpx

from tickersentinel.agents.chat import IncomingMessage
from tickersentinel.models import Message
from tickersentinel.notify.base import InboundHandler, Notifier

log = logging.getLogger(__name__)

DOMAINS = {"feishu": "https://open.feishu.cn", "lark": "https://open.larksuite.com"}
OWNER_KEY = "feishu:user_open_id"  # 你的 open_id：对话的主人，也是日历成员、多维表格协作者（feishu/sync.py 共用）
def valid_owner_open_id(value: str | None) -> str | None:
    """FEISHU_OWNER_OPEN_ID 要的是 open_id（ou_ 开头）；填成 union_id（on_）、user_id 时比对永远对不上，群里主人的消息全被忽略、
    日历 / 表格也共享不出去（第五轮复查 feishu-1）：警告一次并忽略，退回 kv 里长连接记下的 open_id。"""
    v = (value or "").strip()
    if not v:
        return None
    if not v.startswith("ou_"):
        if v not in _BAD_OWNER_WARNED:
            _BAD_OWNER_WARNED.add(v)
            log.warning("FEISHU_OWNER_OPEN_ID 不是 open_id（应以 ou_ 开头，union_id / user_id 不行），已忽略：用 tsen feishu setup 查自己的 open_id")
        return None
    return v


_BAD_OWNER_WARNED: set[str] = set()

GROUP_NO_OWNER_HINT = ("这个会话是群聊，机器人只回答主人的提问，但还不知道主人是谁：请在本机网页的“设置 → 推送”里填“飞书主人 open_id”"
                       "（ou_ 开头），保存后重启盯盘。\n不知道自己的 open_id：在设置里用和机器人的单聊“绑定会话”一次（会记下你），"
                       "再把这个群绑回来；或者用命令 tsen feishu setup 查。不用 app 的：在 .env 填 FEISHU_OWNER_OPEN_ID=ou_...，再重启 tsen run。")


class ConnectTimeout(RuntimeError):
    """规定时间内没连上，但 SDK 的后台线程还在重连（它对网络错误无限重试）。"""


class LongConnectionBusy(RuntimeError):
    """这个进程里已经有一条飞书长连接在跑：SDK 的长连接模块只有一个模块级事件循环（lark_oapi.ws.client.loop），
    再开一条会把它换掉，原来那条收到的消息、重连、关闭都会跑到新连接的循环上（新连接关掉后原来那条就收不到消息了）。"""


# 现在占着 lark_oapi.ws.client.loop 的长连接：(channel 的弱引用, 它的专用循环)；见 start_long_connection
_OWNER: tuple[Any, asyncio.AbstractEventLoop] | None = None


def long_connection_busy() -> bool:
    """这个进程里是否已有一条飞书长连接在跑（专用线程还活着、模块级循环还是它的）。"""
    import sys

    if _OWNER is None:
        return False
    ref, loop = _OWNER
    channel = ref()
    thread = getattr(channel, "_tsen_ws_thread", None) if channel is not None else None
    if thread is None or not thread.is_alive() or loop.is_closed():
        return False
    ws_module = sys.modules.get("lark_oapi.ws.client")
    return ws_module is None or getattr(ws_module, "loop", None) is loop


def make_channel(app_id: str, app_secret: str, domain: str = "feishu") -> Any:
    """创建 FeishuChannel。SDK 是可选依赖，用到时才导入。"""
    try:
        from lark_oapi.channel import FeishuChannel
        from lark_oapi.core.enum import LogLevel
    except ImportError as exc:  # pragma: no cover - 取决于是否安装了可选依赖
        raise RuntimeError('使用飞书推送需要安装 SDK：uv pip install -e ".[feishu]"') from exc
    return FeishuChannel(app_id=app_id, app_secret=app_secret, domain=DOMAINS[domain], log_level=LogLevel.WARNING)


class FeishuAuthError(RuntimeError):
    """App ID / Secret 换不到 tenant token（凭证不对、应用停用）。消息里不含密钥。"""


async def fetch_bot_identity(app_id: str, app_secret: str, domain: str = "feishu", *,
                             client: httpx.AsyncClient | None = None, timeout: float = 15.0) -> dict[str, Any] | None:
    """用这对 App ID / Secret 现取一次 tenant token，再读 /open-apis/bot/v3/info，返回 {"open_id","name","app_id"}；
    读不到机器人信息（没开通机器人能力、没发布版本）返回 None；凭证不对抛 FeishuAuthError，网络错抛 httpx.HTTPError。

    **不经过 SDK**（2026-12-13 审查）：SDK 取 tenant token 用的是同步的 requests（每步 30 秒超时，在事件循环里会把整个
    tsen run 卡住，外面的 wait_for 打断不了），而且 token 按 app_id 存在进程级的缓存里——正在运行的推送渠道已经缓存了
    正确的 token 时，同一个 app_id 配一个填错的 secret 也会“测试通过”。这里全程异步、每次都用这对凭证现取。"""
    base = DOMAINS.get(domain, DOMAINS["feishu"])
    own = client is None
    client = client or httpx.AsyncClient(timeout=timeout)
    try:
        resp = await client.post(f"{base}/open-apis/auth/v3/tenant_access_token/internal",
                                 json={"app_id": app_id, "app_secret": app_secret})
        try:
            body = resp.json()
        except ValueError:
            raise FeishuAuthError(f"取 tenant token 失败（HTTP {resp.status_code}）") from None
        token = body.get("tenant_access_token") if isinstance(body, dict) else None
        if not isinstance(body, dict) or body.get("code") not in (0, None) or not token:
            code = body.get("code") if isinstance(body, dict) else None
            msg = str(body.get("msg") or "") if isinstance(body, dict) else ""
            raise FeishuAuthError(f"App ID / Secret 不对（code {code}{'：' + msg if msg else ''}）")
        resp = await client.get(f"{base}/open-apis/bot/v3/info", headers={"Authorization": f"Bearer {token}"})
        try:
            body = resp.json()
        except ValueError:
            return None
        if not isinstance(body, dict) or body.get("code") not in (0, None):
            return None
        data = body.get("data") if isinstance(body.get("data"), dict) else body
        bot = data.get("bot") if isinstance(data.get("bot"), dict) else data
        open_id = bot.get("open_id") or bot.get("openid") or ""
        if not open_id:
            return None
        return {"open_id": open_id, "name": bot.get("app_name") or bot.get("name") or "",
                "app_id": bot.get("app_id") or app_id}
    finally:
        if own:
            await client.aclose()


async def start_long_connection(channel: Any, timeout: float = 30.0) -> None:
    """在专用线程里建立长连接，连上后返回；失败（凭证错误、网络不通、超时）抛 RuntimeError。

    不用 SDK 自带的 start_background()：长连接模块 lark_oapi.ws.client 在**导入时**抓取了当时的事件循环，
    之后用它 run_until_complete。我们是在主循环运行中导入的，它抓到的就是正在运行的主循环，
    于是报 “This event loop is already running”（2026-10-21 实测，lark-oapi 1.7.5）。
    这里给它换上一个专用循环，并在同一个线程里把它设为当前循环（SDK 内部缓存也会用它）；
    SDK 的 stop() 关闭长连接时用的也是这个模块级变量，所以 channel.disconnect() 照常有效。
    正因为是模块级变量，**一个进程只能有一条长连接**：已有一条在跑时抛 LongConnectionBusy（2026-12-13 审查：网页上绑定飞书时
    在 tsen run 里另开临时连接，会把正在运行的那条的循环换掉，临时连接关掉后机器人就不再回答）。
    """
    import weakref

    import lark_oapi.ws.client as ws_module

    global _OWNER
    if long_connection_busy() and (_OWNER is None or _OWNER[0]() is not channel):
        raise LongConnectionBusy("这个进程里已经有一条飞书长连接（SDK 只支持一个进程一条）：先停掉它，或者重启程序")
    loop = asyncio.new_event_loop()
    ws_module.loop = loop
    try:
        _OWNER = (weakref.ref(channel), loop)
    except TypeError:  # 不能弱引用的对象（测试里的假 channel 一般可以）：不登记
        _OWNER = None
    errors: list[BaseException] = []

    def run() -> None:
        asyncio.set_event_loop(loop)
        try:
            channel.start()  # 阻塞：连上后一直收消息，直到 channel.disconnect() 把循环停掉
        except BaseException as exc:  # noqa: BLE001 - 包括停止时的 “Event loop stopped”
            if not getattr(channel, "_stop_requested", False):
                errors.append(exc)
        finally:
            _drain(loop)

    thread = threading.Thread(target=run, name="feishu-ws", daemon=True)
    thread.start()
    channel._tsen_ws_thread = thread  # 关闭时等它收尾，见 stop_long_connection
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        ws = getattr(channel, "ws_client", None)
        if ws is not None and getattr(ws, "_conn", None) is not None:  # 与 SDK 自己判断“已连接”的方式相同
            return
        if errors or not thread.is_alive():
            break
        await asyncio.sleep(0.1)
    if errors:
        raise RuntimeError(f"{type(errors[0]).__name__}: {errors[0]}") from errors[0]
    if thread.is_alive():  # SDK 遇到网络错误会在后台一直重连，处理函数也已注册：连上后照样能收消息
        raise ConnectTimeout(f"{timeout:.0f} 秒内没有连上飞书（后台继续重连）")
    raise RuntimeError(f"{timeout:.0f} 秒内没有连上飞书")


def _drain(loop: asyncio.AbstractEventLoop) -> None:
    """长连接停止后，取消 SDK 留在专用循环上的任务（心跳、收消息、缓存清理）再关闭循环，
    否则退出时会打印一串 “Task was destroyed but it is pending!”。"""
    try:
        pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
        for t in pending:
            t.cancel()
        if pending:
            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        loop.close()
    except Exception:  # pragma: no cover - 收尾失败不影响退出
        log.debug("清理飞书长连接的事件循环出错", exc_info=True)


async def stop_long_connection(channel: Any, timeout: float = 5.0) -> None:
    """关闭长连接并等专用线程收尾。SDK 会把正常关闭（1000 OK）也记成 ERROR，关闭期间把它的日志调到最高级别。"""
    logging.getLogger("Lark").setLevel(logging.CRITICAL)
    await channel.disconnect()
    thread = getattr(channel, "_tsen_ws_thread", None)
    if thread is not None:
        await asyncio.to_thread(thread.join, timeout)


def post(markdown: str, title: str = "") -> Any:
    from lark_oapi.channel.types import OutboundPost

    return OutboundPost(markdown=markdown, title=title or None)


BIND_ACK = "已收到。回到 TickerSentinel 点“确认”完成绑定。"  # 网页上绑定飞书会话时，机器人收到第一条消息后回的话


async def send_test_messages(notifier: "FeishuNotifier", tz: Any) -> str | None:
    """发一条测试消息（带列表和链接）和一条挂在它下面的回复（异动归因就这样显示）；返回第一条的 message_id。
    tsen feishu test 和网页上的“发测试消息”（/api/feishu/test）共用。发送失败抛 RuntimeError。"""
    from tickersentinel.timeutil import fmt_local, utcnow

    now = fmt_local(utcnow(), tz, "%m-%d %H:%M")
    mid = await notifier.send(Message(title="🧪 tickersentinel 测试消息", kind="info",
                                      body=f"**连接成功**（{now}）\n- 这是一条列表\n- 链接：[SEC EDGAR](https://www.sec.gov)"))
    await notifier.send(Message(title="", body="↳ 这是挂在上一条下面的回复（异动归因会这样显示）", reply_to=mid))
    return mid


class FeishuNotifier(Notifier):
    name = "feishu"

    def __init__(self, app_id: str | None, app_secret: str | None, chat_id: str | None, *,
                 domain: str = "feishu", channel: Any | None = None, ack: str = "", owner_open_id: str | None = None):
        if not app_id or not app_secret or not chat_id:
            raise ValueError("使用飞书推送需要在 .env 中填写 FEISHU_APP_ID、FEISHU_APP_SECRET 和 FEISHU_CHAT_ID"
                             "（chat_id 可以用 tsen feishu setup 查出来）")
        self.chat_id = chat_id
        self._creds = (app_id, app_secret, domain)  # bot_name 用：不走 SDK 的同步取 token（见 fetch_bot_identity）
        self.ack = ack  # 收到消息先回的一句话（大模型回答要几十秒）；空字符串表示不回
        self._channel = channel if channel is not None else make_channel(app_id, app_secret, domain)
        self._on_message: InboundHandler | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._listening = False
        self.owner_open_id = valid_owner_open_id(owner_open_id)  # FEISHU_OWNER_OPEN_ID
        self._store: Any | None = None  # 主库（kv 里的 feishu:user_open_id）；只在主循环里访问，见 _authorize
        self._hinted = False  # 群里还不知道主人是谁：只提示一次

    def bind_owner_store(self, storage: Any) -> None:
        """常驻运行时由 App 传入主库：群聊里按 kv 的 open_id 认主人，单聊里第一次收到消息时记下主人。"""
        self._store = storage

    async def send(self, msg: Message) -> str | None:
        opts = {"reply_to": msg.reply_to} if msg.reply_to else None
        res = await self._channel.send(self.chat_id, post(msg.body, msg.title), opts)
        if not res.success:
            raise RuntimeError(f"飞书发送失败：{res.error}")
        return res.message_id

    async def start(self, on_message: InboundHandler | None = None) -> None:
        """建立长连接接收消息（常驻运行时调用）。不需要接收时可以不调用，发送照样可用。"""
        if on_message is None:
            return
        self._on_message = on_message
        self._loop = asyncio.get_running_loop()
        self._channel.on("message", self._handle)
        try:
            await start_long_connection(self._channel)
        except ConnectTimeout as exc:
            # 不当作失败：后台线程连上后照样处理消息，退出时也要断开它（审查 feishu-6）
            self._listening = True
            log.warning("飞书长连接%s；连上之后就能接收会话 %s 的消息", exc, self.chat_id)
            return
        self._listening = True
        log.info("飞书长连接已建立，只接收会话 %s 的消息", self.chat_id)

    async def _authorize(self, chat_type: str, sender: str | None) -> bool | str:
        """在主循环里执行（要读写主库）。True 接受；False 忽略；字符串：忽略并把它作为提示回复。"""
        owner = self.owner_open_id or (self._store.kv_get(OWNER_KEY) if self._store is not None else None)
        if chat_type == "p2p":  # 和机器人的单聊里只有你自己
            if sender and not owner and self._store is not None:
                self._store.kv_set(OWNER_KEY, sender)
                log.info("记下飞书会话的主人 open_id：%s", sender)
            return True
        # 群聊 / 话题群（以及 SDK 没给出会话类型的）：只接受主人的消息
        if owner:
            if sender == owner:
                return True
            log.info("忽略群里其他成员的飞书消息（open_id=%s）", sender)
            return False
        if self._hinted:
            return False
        self._hinted = True
        log.warning("会话 %s 是群聊，但不知道主人的 open_id，群里的消息一律忽略：请在 .env 填 FEISHU_OWNER_OPEN_ID", self.chat_id)
        return GROUP_NO_OWNER_HINT

    async def _reply(self, text: str, message_id: str, what: str) -> None:
        """回复一条消息。SDK 的 send 对接口错误返回 success=False 而不抛异常：这里记日志（审查 feishu-7）。"""
        try:
            res = await self._channel.send(self.chat_id, post(text), {"reply_to": message_id})
        except Exception:
            log.warning("飞书%s发送失败", what, exc_info=True)
            return
        if not getattr(res, "success", False):
            log.warning("飞书%s发送失败：%s", what, getattr(res, "error", None))

    async def _handle(self, m: Any) -> None:
        """在 SDK 的后台线程里被调用。"""
        if m.chat_id != self.chat_id:
            log.info("忽略来自其他会话的飞书消息（chat_id=%s）", m.chat_id)
            return
        if self._on_message is None or self._loop is None:
            return
        sender = getattr(getattr(m, "sender", None), "open_id", None) or None
        chat_type = getattr(m, "chat_type", None) or "unknown"
        try:
            verdict = await asyncio.wrap_future(
                asyncio.run_coroutine_threadsafe(self._authorize(chat_type, sender), self._loop))
        except Exception:
            log.exception("核对飞书消息的发送人失败，忽略这条消息")
            return
        if verdict is not True:
            if isinstance(verdict, str):
                await self._reply(verdict, m.message_id, "提示")
            return
        incoming = IncomingMessage(text=m.content_text, chat_id=m.chat_id,
                                   reply_to_text=m.reply.text if m.reply else None, sender_id=sender)
        if self.ack and incoming.text.strip():
            await self._reply(self.ack, m.message_id, "先行提示")  # 发不出去不影响正式回答
        future = asyncio.run_coroutine_threadsafe(self._on_message(incoming), self._loop)
        try:
            answer = await asyncio.wrap_future(future)
        except Exception:
            log.exception("处理飞书消息失败")
            answer = "处理这条消息时出错了，详情见程序日志。"
        if answer:
            await self._reply(answer, m.message_id, "回答")

    async def bot_name(self) -> str | None:
        """机器人的名字（tsen check 用来确认 App ID / Secret 正确、机器人能力已开通）；拿不到机器人信息返回 None。
        凭证不对抛 FeishuAuthError。全程异步、不经过 SDK 的 token 缓存（见 fetch_bot_identity）。"""
        identity = await fetch_bot_identity(*self._creds)
        return identity["name"] if identity else None

    async def stop(self) -> None:
        thread = getattr(self._channel, "_tsen_ws_thread", None)
        if self._listening or (thread is not None and thread.is_alive()):
            self._listening = False
            await stop_long_connection(self._channel)
