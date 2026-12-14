"""飞书推送：用假的 FeishuChannel 验证发送格式、回复挂接、只处理指定会话、消息交回主循环处理。不联网。"""

import asyncio
import threading
from types import SimpleNamespace as NS

import pytest

pytest.importorskip("lark_oapi.channel")

from tickersentinel.agents.chat import IncomingMessage  # noqa: E402
from tickersentinel.models import Message  # noqa: E402
from tickersentinel.notify.feishu import FeishuNotifier  # noqa: E402


class FakeChannel:
    def __init__(self, ok=True):
        self.ok = ok
        self.sent = []
        self.handlers = {}
        self.started = False

    async def send(self, to, message, opts=None):
        self.sent.append((to, message, opts))
        if not self.ok:
            return NS(success=False, message_id=None, error="230001 invalid message content")
        return NS(success=True, message_id=f"om_{len(self.sent)}", error=None)

    def on(self, name, handler):
        self.handlers[name] = handler

    async def start_background(self, timeout=30):  # 不应再被调用（见 start_long_connection）
        raise AssertionError("start_background 会撞上 SDK 的事件循环缺陷")

    @property
    def ws_client(self):
        return NS(_conn=object()) if self.started else None

    def start(self):  # 由 start_long_connection 在专用线程里调用；真实 SDK 会阻塞，这里立即返回
        self.started = True

    async def disconnect(self):
        self.started = False


def notifier(channel):
    return FeishuNotifier("cli_x", "secret", "oc_me", channel=channel)


async def test_send_post_with_title_and_reply():
    ch = FakeChannel()
    n = notifier(ch)
    mid = await n.send(Message(title="☀️ 盘前简报", body="**总览**\n- 要点 [Reuters](https://r.example)"))
    await n.send(Message(title="🧭 归因", body="原因", reply_to=mid))
    (to1, m1, o1), (to2, m2, o2) = ch.sent
    assert to1 == to2 == "oc_me" and mid == "om_1"
    assert m1.kind == "post" and m1.title == "☀️ 盘前简报" and m1.markdown.startswith("**总览**") and o1 is None
    assert o2 == {"reply_to": "om_1"}


async def test_send_failure_raises():
    with pytest.raises(RuntimeError, match="飞书发送失败"):
        await notifier(FakeChannel(ok=False)).send(Message(title="t", body="b"))
    with pytest.raises(ValueError, match="FEISHU_CHAT_ID"):
        FeishuNotifier("cli_x", "secret", None, channel=FakeChannel())


async def test_inbound_only_from_own_chat_and_handled_on_main_loop():
    ch = FakeChannel()
    n = notifier(ch)
    seen = []
    main_thread = threading.get_ident()

    async def on_message(msg: IncomingMessage):
        seen.append((msg.text, msg.chat_id, msg.reply_to_text, threading.get_ident() == main_thread))
        return "收到"

    await n.start(on_message)
    assert ch.started and "message" in ch.handlers
    handle = ch.handlers["message"]

    def inbound(chat_id, text, reply=None):
        return NS(chat_id=chat_id, content_text=text, message_id="om_in", reply=reply, chat_type="p2p",
                  sender=NS(open_id="ou_me"))

    # SDK 在自己的后台线程 / 事件循环里调用回调：模拟这一点
    def run_in_sdk_thread(m):
        asyncio.run(handle(m))

    await asyncio.to_thread(run_in_sdk_thread, inbound("oc_stranger", "帮我查一下"))
    assert seen == [] and ch.sent == []  # 别的会话一律忽略
    await asyncio.to_thread(run_in_sdk_thread, inbound("oc_me", "MU 为什么跌", NS(text="MU 急跌 -3%")))
    assert seen == [("MU 为什么跌", "oc_me", "MU 急跌 -3%", True)]  # 在主循环里处理
    to, msg, opts = ch.sent[-1]
    assert to == "oc_me" and msg.markdown == "收到" and opts == {"reply_to": "om_in"}
    await n.stop()
    assert not ch.started


class _FakeWS:
    """假的 WebSocket 连接：recv 一直等，直到被关闭。"""

    def __init__(self):
        self.closed = asyncio.Event()

    async def recv(self):
        await self.closed.wait()
        raise ConnectionError("closed")

    async def close(self):
        self.closed.set()


async def test_real_sdk_long_connection_survives_import_inside_running_loop(monkeypatch):
    # 复现 2026-10-21 的实际报错：lark_oapi.ws.client 在主循环运行中被导入，模块级 loop 指向正在运行的主循环
    import lark_oapi.ws.client as ws_module
    from lark_oapi.channel import FeishuChannel

    from tickersentinel.notify.feishu import start_long_connection, stop_long_connection

    async def fake_connect(url, **kw):
        return _FakeWS()

    monkeypatch.setattr(ws_module.Client, "_get_conn_url", lambda self: "wss://x.example/ws?device_id=1&service_id=2")
    monkeypatch.setattr(ws_module.websockets, "connect", fake_connect)
    monkeypatch.setattr(FeishuChannel, "_fetch_bot_identity_sync", lambda self: None)
    # SDK 自带的 start_background() 在这种状态下会报 “This event loop is already running”（用户实测）；
    # 这里不再演示它：它失败后的清理会把正在运行的主循环也停掉
    monkeypatch.setattr(ws_module, "loop", asyncio.get_running_loop())
    ch = FeishuChannel(app_id="cli_x", app_secret="s")
    await start_long_connection(ch, timeout=5)  # 我们的方式：专用循环 + 专用线程
    assert ch.ws_client._conn is not None and ws_module.loop is not asyncio.get_running_loop()
    ws_loop = ws_module.loop
    await stop_long_connection(ch)
    assert not ch._tsen_ws_thread.is_alive() and ws_loop.is_closed()  # 线程收尾、循环关闭，退出时不再报错


async def test_ack_is_sent_before_the_answer():
    ch = FakeChannel()
    n = FeishuNotifier("cli_x", "secret", "oc_me", channel=ch, ack="收到，思考中…")
    order = []

    async def on_message(msg):
        order.append(("answer-start", len(ch.sent)))
        return "答案"

    await n.start(on_message)
    m = NS(chat_id="oc_me", content_text="MU 怎么样", message_id="om_in", reply=None, chat_type="p2p",
           sender=NS(open_id="ou_me"))
    await asyncio.to_thread(lambda: asyncio.run(ch.handlers["message"](m)))
    assert [x[1].markdown for x in ch.sent] == ["收到，思考中…", "答案"]
    assert order == [("answer-start", 1)] and all(x[2] == {"reply_to": "om_in"} for x in ch.sent)


def msg(text, sender, chat_type="group", chat_id="oc_me"):
    return NS(chat_id=chat_id, content_text=text, message_id=f"om_{text}", reply=None, chat_type=chat_type,
              sender=NS(open_id=sender))


class KV:
    """主库 kv 的替身（feishu:user_open_id）；记下在哪个线程被访问。"""

    def __init__(self, **values):
        self.values = dict(values)
        self.threads = set()

    def kv_get(self, key):
        self.threads.add(threading.get_ident())
        return self.values.get(key)

    def kv_set(self, key, value):
        self.threads.add(threading.get_ident())
        self.values[key] = value


async def _inbound(ch, m):
    await asyncio.to_thread(lambda: asyncio.run(ch.handlers["message"](m)))


async def test_group_chat_only_accepts_the_owner():
    """审查 feishu-1：FEISHU_CHAT_ID 是群时，同群的其他人不能提问、不能 /scope 改配置（也不能确认别人提出的改动）。"""
    seen = []

    async def on_message(m: IncomingMessage):
        seen.append((m.text, m.sender_id))
        return "答"

    # 1) 群聊、还不知道主人：一律忽略，只提示一次怎么设置
    ch = FakeChannel()
    n = notifier(ch)
    await n.start(on_message)
    await _inbound(ch, msg("/scope remove MU", "ou_colleague"))
    await _inbound(ch, msg("好", "ou_colleague"))
    assert seen == [] and len(ch.sent) == 1 and "FEISHU_OWNER_OPEN_ID" in ch.sent[0][1].markdown
    assert "“设置 → 推送”" in ch.sent[0][1].markdown  # 先指向界面里的“飞书主人 open_id”
    await n.stop()

    # 2) .env 的 FEISHU_OWNER_OPEN_ID：只接受主人
    ch = FakeChannel()
    n = FeishuNotifier("cli_x", "secret", "oc_me", channel=ch, owner_open_id="ou_me")
    await n.start(on_message)
    await _inbound(ch, msg("/scope remove MU", "ou_colleague"))
    await _inbound(ch, msg("MU 为什么跌", "ou_me"))
    await _inbound(ch, msg("话题群", "ou_colleague", chat_type="topic"))
    await _inbound(ch, msg("没有会话类型", "ou_colleague", chat_type=None))
    assert seen == [("MU 为什么跌", "ou_me")] and [x[1].markdown for x in ch.sent] == ["答"]
    await n.stop()

    # 3) 没填时用日历 / 表格共享用的 open_id（主库 kv），在主循环里读
    seen.clear()
    ch = FakeChannel()
    n = notifier(ch)
    kv = KV(**{"feishu:user_open_id": "ou_me"})
    n.bind_owner_store(kv)
    await n.start(on_message)
    await _inbound(ch, msg("问题 1", "ou_colleague"))
    await _inbound(ch, msg("问题 2", "ou_me"))
    assert seen == [("问题 2", "ou_me")] and kv.threads == {threading.get_ident()}
    await n.stop()


async def test_owner_id_that_is_not_an_open_id_is_ignored(caplog):
    """FEISHU_OWNER_OPEN_ID 填成 union_id（on_）、user_id：原来比对永远对不上、群里主人的消息全被忽略，还盖过 kv 里正确的 open_id
    （第五轮复查 feishu-1）。现在警告并忽略，退回 kv。"""
    import logging

    from tickersentinel.notify.feishu import valid_owner_open_id

    with caplog.at_level(logging.WARNING):
        assert valid_owner_open_id("on_me") is None and valid_owner_open_id("12345") is None
    assert any("ou_" in r.getMessage() for r in caplog.records)
    assert valid_owner_open_id(" ou_me ") == "ou_me" and valid_owner_open_id("") is None
    seen = []

    async def on_message(m: IncomingMessage):
        seen.append(m.sender_id)
        return "答"

    ch = FakeChannel()
    n = FeishuNotifier("cli_x", "secret", "oc_me", channel=ch, owner_open_id="on_me")
    n.bind_owner_store(KV(**{"feishu:user_open_id": "ou_me"}))
    await n.start(on_message)
    await _inbound(ch, msg("MU 为什么跌", "ou_me"))
    assert seen == ["ou_me"]
    await n.stop()


async def test_single_chat_keeps_working_and_remembers_the_owner():
    """默认的单聊设置不用新配置：照常回答，并把发送人记成主人（之后日历 / 表格共享也用它）。"""
    ch = FakeChannel()
    n = notifier(ch)
    kv = KV()
    n.bind_owner_store(kv)
    seen = []

    async def on_message(m):
        seen.append(m.sender_id)
        return "答"

    await n.start(on_message)
    await _inbound(ch, msg("你好", "ou_me", chat_type="p2p"))
    assert seen == ["ou_me"] and kv.values == {"feishu:user_open_id": "ou_me"}
    kv.values["feishu:user_open_id"] = "ou_set_by_override"  # 已有的不覆盖；单聊里只有你自己，照常回答
    await _inbound(ch, msg("再问", "ou_me", chat_type="p2p"))
    assert seen == ["ou_me", "ou_me"] and kv.values["feishu:user_open_id"] == "ou_set_by_override"
    await n.stop()


async def test_answer_send_failure_is_logged(caplog):
    """审查 feishu-7：SDK 的 send 对接口错误返回 success=False、不抛异常，回答发不出去时要留日志。"""
    ch = FakeChannel(ok=False)
    n = FeishuNotifier("cli_x", "secret", "oc_me", channel=ch, ack="收到")

    async def on_message(m):
        return "答案"

    await n.start(on_message)
    with caplog.at_level("WARNING", logger="tickersentinel.notify.feishu"):
        await _inbound(ch, msg("问", "ou_me", chat_type="p2p"))
    texts = [r.getMessage() for r in caplog.records]
    assert any("先行提示发送失败" in t and "230001" in t for t in texts)
    assert any("回答发送失败" in t and "230001" in t for t in texts)
    await n.stop()


class SlowChannel(FakeChannel):
    """长连接一直连不上：start 阻塞（SDK 在后台无限重连），直到 disconnect。"""

    def __init__(self):
        super().__init__()
        self.release = threading.Event()
        self.disconnected = False

    @property
    def ws_client(self):
        return None

    def start(self):
        self.release.wait(10)

    async def disconnect(self):
        self.disconnected = True
        self._stop_requested = True
        self.release.set()


async def test_connect_timeout_still_listens_and_disconnects_on_stop(monkeypatch):
    """审查 feishu-6：没在时限内连上时 SDK 仍在后台重连、处理函数已注册——不当作失败，退出时要断开。"""
    import tickersentinel.notify.feishu as mod

    real = mod.start_long_connection
    monkeypatch.setattr(mod, "start_long_connection", lambda ch: real(ch, timeout=0.3))
    ch = SlowChannel()
    n = notifier(ch)

    async def on_message(m):
        return "答"

    await n.start(on_message)  # 不抛异常
    assert "message" in ch.handlers and ch._tsen_ws_thread.is_alive()
    await n.stop()
    assert ch.disconnected and not ch._tsen_ws_thread.is_alive()


class BlockingChannel(FakeChannel):
    """连上以后一直收消息（start 阻塞到 disconnect），像真实的 SDK。"""

    def __init__(self):
        super().__init__()
        self.release = threading.Event()

    @property
    def ws_client(self):
        return NS(_conn=object())

    def start(self):
        self.release.wait(10)

    async def disconnect(self):
        self._stop_requested = True
        self.release.set()


async def test_one_long_connection_per_process():
    """SDK 的长连接模块只有一个模块级事件循环：已有一条在跑时不许再开第二条（会把正在运行的那条的循环换掉）。"""
    import lark_oapi.ws.client as ws_module

    from tickersentinel.notify.feishu import (
        LongConnectionBusy, long_connection_busy, start_long_connection, stop_long_connection,
    )

    first, second = BlockingChannel(), BlockingChannel()
    await start_long_connection(first, timeout=5)
    try:
        loop = ws_module.loop
        assert long_connection_busy()
        with pytest.raises(LongConnectionBusy):
            await start_long_connection(second, timeout=5)
        assert ws_module.loop is loop and not hasattr(second, "_tsen_ws_thread")  # 没碰正在运行的那条
    finally:
        await stop_long_connection(first)
    assert not long_connection_busy()
    await start_long_connection(second, timeout=5)  # 前一条关掉以后可以开
    await stop_long_connection(second)
