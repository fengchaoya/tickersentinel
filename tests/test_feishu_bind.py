"""网页上的飞书绑定（web/pages/feishu_bind.py；设置界面第 4 段 §4）：假的 channel，不联网、不装 lark-oapi 也能跑（测试消息那一条除外）。

覆盖：start → 收到消息（got）→ confirm 写 .env 和 notify.provider；群聊不覆盖已有主人；5 分钟（这里改成很短）没收到消息自动关；
cancel；长连接失败 / 凭证不对；嵌入模式下复用正在运行的飞书渠道（不开第二条长连接，只挂一次性监听）；worktree 里不连飞书；后台清单的链接。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest

pytest.importorskip("fastapi")

from tickersentinel.secrets_store import EnvFile  # noqa: E402
from tickersentinel.web.factory import create_app  # noqa: E402
from tickersentinel.web.pages.feishu_bind import NO_MESSAGE, FeishuBinder  # noqa: E402
from test_web_setup import make_home, setup_ctx  # noqa: E402
from web_support import BASE_URL, write_headers  # noqa: E402


class FakeChannel:
    def __init__(self):
        self.handlers: list = []
        self.sent: list = []
        self.started = self.stopped = False

    def on(self, name, handler):
        assert name == "message"
        self.handlers.append(handler)

        def unsubscribe():
            if handler in self.handlers:
                self.handlers.remove(handler)

        return unsubscribe

    async def send(self, chat_id, msg, opts=None):
        self.sent.append((chat_id, msg, opts))
        return SimpleNamespace(success=True, message_id=f"om_{len(self.sent)}", error=None)

    async def deliver(self, **kw):
        m = SimpleNamespace(**{"chat_id": "oc_test1", "chat_type": "p2p", "sender_id": "ou_me", "message_id": "om_in",
                               "content_text": "hi", **kw})
        for h in list(self.handlers):
            res = h(m)
            if asyncio.iscoroutine(res):
                await res


def fake_binder(channel: FakeChannel, *, timeout: float = 60, start_exc: Exception | None = None, identity=None):
    made = []

    def make(app_id, secret, domain):
        made.append((app_id, domain))
        return channel

    async def start(ch):
        if start_exc is not None:
            raise start_exc
        ch.started = True

    async def stop(ch):
        ch.stopped = True

    async def ident(app_id, secret, domain):
        if identity is not None:
            return await identity(app_id, secret, domain)
        return {"name": "盯盘机器人", "open_id": "ou_bot", "app_id": app_id}

    b = FeishuBinder(make_channel=make, start=start, stop=stop, identity=ident, post=lambda text, title="": text, timeout=timeout)
    b.made = made
    return b


async def settle():
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.fixture
def env(tmp_path, monkeypatch):
    for var in ("TICKERSENTINEL_SETTINGS", "TICKERSENTINEL_ASSETS", "TICKERSENTINEL_THEMES"):
        monkeypatch.delenv(var, raising=False)
    home = make_home(tmp_path)
    ctx, rt = setup_ctx(home)
    return home, ctx


def _client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)


async def test_bind_start_got_confirm_writes_env_and_provider(env):
    home, ctx = env
    ch = FakeChannel()
    app = create_app(ctx)
    app.state.feishu_binder = binder = fake_binder(ch)
    async with _client(app) as c:
        r = await c.post("/api/feishu/bind/start", headers=write_headers(ctx),
                         json={"app_id": "cli_test", "app_secret": "sec_test_123456", "domain": "feishu"})
        assert r.status_code == 200, r.text
        job = r.json()
        assert set(job["secrets_saved"]) == {"FEISHU_APP_ID", "FEISHU_APP_SECRET"}
        await settle()
        job = (await c.get(f"/api/feishu/bind/{job['id']}")).json()
        assert job["state"] == "waiting" and job["bot_name"] == "盯盘机器人" and job["reused"] is False
        assert ch.started and binder.made == [("cli_test", "feishu")]

        r = await c.post(f"/api/feishu/bind/{job['id']}/confirm", headers=write_headers(ctx), json={})
        assert r.status_code == 409  # 还没收到消息

        await ch.deliver()
        job = (await c.get(f"/api/feishu/bind/{job['id']}")).json()
        assert job["state"] == "got"
        assert job["chat"] == {"chat_id": "oc_test1", "chat_type": "p2p", "sender_open_id": "ou_me"}
        assert ch.sent and ch.sent[0][0] == "oc_test1" and ch.sent[0][2] == {"reply_to": "om_in"}  # 机器人回了一句
        await ch.deliver(chat_id="oc_other")  # 之后的消息不改结果
        assert (await c.get(f"/api/feishu/bind/{job['id']}")).json()["chat"]["chat_id"] == "oc_test1"

        r = await c.post(f"/api/feishu/bind/{job['id']}/confirm", headers=write_headers(ctx), json={})
        assert r.status_code == 200, r.text
        res = r.json()
        assert res["ok"] and res["owner_recorded"] is True and res["provider_set"] is True
        assert res["chat_type_label"] == "单聊" and res["restart"] == []
        assert (await c.get(f"/api/feishu/bind/{job['id']}")).status_code == 404
    vals = EnvFile(home / ".env").values()
    assert vals["FEISHU_CHAT_ID"] == "oc_test1" and vals["FEISHU_OWNER_OPEN_ID"] == "ou_me"
    assert vals["FEISHU_APP_ID"] == "cli_test"
    assert ctx.settings.notify.provider == "feishu"
    assert ch.stopped and ch.handlers == []


async def test_group_chat_keeps_existing_owner(env):
    home, ctx = env
    with (home / ".env").open("a", encoding="utf-8") as f:
        f.write("\nFEISHU_APP_ID=cli_x\nFEISHU_APP_SECRET=sec_x_123456\nFEISHU_OWNER_OPEN_ID=ou_owner\n")
    ch = FakeChannel()
    app = create_app(ctx)
    app.state.feishu_binder = fake_binder(ch)
    async with _client(app) as c:
        job = (await c.post("/api/feishu/bind/start", headers=write_headers(ctx), json={})).json()  # 用 .env 里的
        await settle()
        await ch.deliver(chat_id="oc_group", chat_type="group", sender_id="ou_someone")
        res = (await c.post(f"/api/feishu/bind/{job['id']}/confirm", headers=write_headers(ctx),
                            json={"provider": False})).json()
    assert res["owner_recorded"] is False and res["provider_set"] is False and "只回答你" in res["owner_note"]
    vals = EnvFile(home / ".env").values()
    assert vals["FEISHU_CHAT_ID"] == "oc_group" and vals["FEISHU_OWNER_OPEN_ID"] == "ou_owner"
    assert ctx.settings.notify.provider == "console"


async def test_timeout_cancel_and_failures(env):
    home, ctx = env
    with (home / ".env").open("a", encoding="utf-8") as f:
        f.write("\nFEISHU_APP_ID=cli_x\nFEISHU_APP_SECRET=sec_x_123456\n")
    app = create_app(ctx)
    async with _client(app) as c:
        ch = FakeChannel()  # 超时：没收到消息就关
        app.state.feishu_binder = fake_binder(ch, timeout=0.05)
        job = (await c.post("/api/feishu/bind/start", headers=write_headers(ctx), json={})).json()
        await asyncio.sleep(0.15)
        job = (await c.get(f"/api/feishu/bind/{job['id']}")).json()
        assert job["state"] == "error" and job["error"] == NO_MESSAGE and ch.stopped and ch.handlers == []

        ch = FakeChannel()  # 取消
        app.state.feishu_binder = fake_binder(ch)
        job = (await c.post("/api/feishu/bind/start", headers=write_headers(ctx), json={})).json()
        await settle()
        assert (await c.post(f"/api/feishu/bind/{job['id']}/cancel", headers=write_headers(ctx))).json()["ok"]
        assert ch.stopped and (await c.get(f"/api/feishu/bind/{job['id']}")).status_code == 404

        ch = FakeChannel()  # 长连接建立失败：说明里不带密钥
        app.state.feishu_binder = fake_binder(ch, start_exc=RuntimeError("auth failed for sec_x_123456"))
        job = (await c.post("/api/feishu/bind/start", headers=write_headers(ctx), json={})).json()
        await settle()
        job = (await c.get(f"/api/feishu/bind/{job['id']}")).json()
        assert job["state"] == "error" and job["error"] == "长连接建立失败" and "sec_x_123456" not in job["detail"]

        from tickersentinel.notify.feishu import FeishuAuthError

        async def bad(*a):
            raise FeishuAuthError("x")

        ch = FakeChannel()  # 凭证不对
        app.state.feishu_binder = fake_binder(ch, identity=bad)
        job = (await c.post("/api/feishu/bind/start", headers=write_headers(ctx), json={})).json()
        await settle()
        job = (await c.get(f"/api/feishu/bind/{job['id']}")).json()
        assert job["state"] == "error" and job["error"] == "App ID / Secret 不对" and ch.stopped


async def test_start_needs_credentials_and_one_job_at_a_time(env):
    home, ctx = env
    app = create_app(ctx)
    ch1, ch2 = FakeChannel(), FakeChannel()
    async with _client(app) as c:
        app.state.feishu_binder = b = fake_binder(ch1)
        r = await c.post("/api/feishu/bind/start", headers=write_headers(ctx), json={})
        assert r.status_code == 400  # .env 里也没有
        r = await c.post("/api/feishu/bind/start", headers=write_headers(ctx), json={"domain": "nope"})
        assert r.status_code == 400
        j1 = (await c.post("/api/feishu/bind/start", headers=write_headers(ctx),
                           json={"app_id": "cli_a", "app_secret": "sec_a_123456"})).json()
        b._fns["make_channel"] = lambda *a: ch2
        j2 = (await c.post("/api/feishu/bind/start", headers=write_headers(ctx), json={})).json()
        await settle()
        assert ch1.stopped and not ch2.stopped  # 再开一个会先关掉上一个
        assert (await c.get(f"/api/feishu/bind/{j1['id']}")).status_code == 404
        assert (await c.get(f"/api/feishu/bind/{j2['id']}")).json()["state"] == "waiting"
        await b.aclose()
        assert ch2.stopped


async def test_embedded_reuses_running_channel(env):
    """嵌入模式、推送渠道就是飞书、同一个 App ID、长连接在线：不开第二条长连接，在现有渠道上挂一次性监听，确认后摘掉、不关连接。"""
    home, ctx = env
    with (home / ".env").open("a", encoding="utf-8") as f:
        f.write("\nFEISHU_APP_ID=cli_run\nFEISHU_APP_SECRET=sec_run_123456\n")
    running = FakeChannel()
    running.on("message", lambda m: None)  # 正在运行的渠道自己的处理函数
    inner = SimpleNamespace(name="feishu", _listening=True, _creds=("cli_run", "sec_run_123456", "feishu"), _channel=running)

    async def after_settings_write(new):
        return None

    ctx.mode = "embedded"
    ctx.app = SimpleNamespace(notifier=SimpleNamespace(inner=inner), reload_env=lambda: [], pending_restart=["env:FEISHU_CHAT_ID"],
                              after_settings_write=after_settings_write)
    app = create_app(ctx)
    app.state.feishu_binder = b = fake_binder(FakeChannel())
    async with _client(app) as c:
        job = (await c.post("/api/feishu/bind/start", headers=write_headers(ctx), json={})).json()
        assert job["reused"] is True and job["state"] == "waiting" and b.made == []
        assert len(running.handlers) == 2
        await settle()
        await running.deliver(chat_id="oc_new")
        res = (await c.post(f"/api/feishu/bind/{job['id']}/confirm", headers=write_headers(ctx), json={"provider": False})).json()
        assert res["ok"] and [x["key"] for x in res["restart"]] == ["env:FEISHU_CHAT_ID"]
    assert len(running.handlers) == 1 and not running.stopped  # 只摘掉自己的监听


async def test_feishu_blocked_in_worktree_and_preview(env):
    home, ctx = env
    app = create_app(ctx)
    app.state.feishu_binder = fake_binder(FakeChannel())
    async with _client(app) as c:
        ctx.feishu_blocked = "开发分支（git worktree）里默认不连飞书：确实要测，设环境变量 TICKERSENTINEL_ALLOW_FEISHU=1 再启动"
        assert (await c.post("/api/feishu/bind/start", headers=write_headers(ctx), json={})).status_code == 409
        assert (await c.post("/api/feishu/test", headers=write_headers(ctx), json={})).status_code == 409
        g = (await c.get("/api/feishu/guide")).json()
        assert g["blocked"]
        ctx.feishu_blocked = None
        ctx.mode = "preview"
        assert (await c.post("/api/feishu/bind/start", headers=write_headers(ctx), json={})).status_code == 409


async def test_guide_links(env):
    home, ctx = env
    app = create_app(ctx)
    async with _client(app) as c:
        g = (await c.get("/api/feishu/guide")).json()
        assert g["app_id"] is None and all(s["url"] in (None, "https://open.feishu.cn/app") for s in g["steps"])
        g = (await c.get("/api/feishu/guide", params={"app_id": "cli_abc", "domain": "lark"})).json()
        urls = {s["key"]: s["url"] for s in g["steps"]}
        assert urls["events"] == "https://open.larksuite.com/app/cli_abc/event"
        assert g["event"] == "im.message.receive_v1" and len(g["permissions"]) == 4
        g = (await c.get("/api/feishu/guide", params={"app_id": "../evil"})).json()
        assert g["app_id"] is None


async def test_send_test_message(env):
    pytest.importorskip("lark_oapi")
    home, ctx = env
    with (home / ".env").open("a", encoding="utf-8") as f:
        f.write("\nFEISHU_APP_ID=cli_x\nFEISHU_APP_SECRET=sec_x_123456\nFEISHU_CHAT_ID=oc_saved\n")
    ch = FakeChannel()
    app = create_app(ctx)
    app.state.feishu_binder = fake_binder(ch)
    async with _client(app) as c:
        r = await c.post("/api/feishu/test", headers=write_headers(ctx), json={})
        assert r.status_code == 200, r.text
        assert r.json()["chat_id"] == "oc_saved"
        r = await c.post("/api/feishu/test", headers=write_headers(ctx), json={"chat_id": "oc_other"})
    assert [x[0] for x in ch.sent] == ["oc_saved", "oc_saved", "oc_other", "oc_other"]
    assert ch.sent[1][2] == {"reply_to": "om_1"}  # 第二条挂在第一条下面


# ───────── 2026-12-13 复查 ─────────


async def test_group_chat_never_records_owner_and_kv_owner_counts(env):
    """群里第一条消息可能是别人 @ 机器人：只在单聊里记主人；kv 里已有主人（单聊里长连接记下的）时单聊也不写 .env。"""
    from tickersentinel.notify.feishu import OWNER_KEY

    home, ctx = env
    with (home / ".env").open("a", encoding="utf-8") as f:
        f.write("\nFEISHU_APP_ID=cli_x\nFEISHU_APP_SECRET=sec_x_123456\n")
    app = create_app(ctx)
    async with _client(app) as c:
        ch = FakeChannel()
        app.state.feishu_binder = fake_binder(ch)
        job = (await c.post("/api/feishu/bind/start", headers=write_headers(ctx), json={})).json()
        await settle()
        await ch.deliver(chat_id="oc_group", chat_type="group", sender_id="ou_colleague")
        res = (await c.post(f"/api/feishu/bind/{job['id']}/confirm", headers=write_headers(ctx), json={"provider": False})).json()
        assert res["owner_recorded"] is False and "一律忽略" in res["owner_note"]
        assert not EnvFile(home / ".env").values().get("FEISHU_OWNER_OPEN_ID")

        ctx.storage.kv_set(OWNER_KEY, "ou_me")  # 单聊里记下的主人
        ch = FakeChannel()
        app.state.feishu_binder = fake_binder(ch)
        job = (await c.post("/api/feishu/bind/start", headers=write_headers(ctx), json={})).json()
        await settle()
        await ch.deliver(chat_id="oc_group2", chat_type="group", sender_id="ou_colleague")
        res = (await c.post(f"/api/feishu/bind/{job['id']}/confirm", headers=write_headers(ctx), json={"provider": False})).json()
        assert res["owner_recorded"] is False and "只回答你" in res["owner_note"]

        ch = FakeChannel()
        app.state.feishu_binder = fake_binder(ch)
        job = (await c.post("/api/feishu/bind/start", headers=write_headers(ctx), json={})).json()
        await settle()
        await ch.deliver(chat_id="oc_p2p", chat_type="p2p", sender_id="ou_other")
        res = (await c.post(f"/api/feishu/bind/{job['id']}/confirm", headers=write_headers(ctx), json={"provider": False})).json()
        assert res["owner_recorded"] is False
    vals = EnvFile(home / ".env").values()
    assert vals["FEISHU_CHAT_ID"] == "oc_p2p" and not vals.get("FEISHU_OWNER_OPEN_ID")


async def test_embedded_other_app_running_refuses_second_connection(env):
    """嵌入模式下正在运行的飞书渠道是另一个 App ID（或还在后台重连）：不开临时连接（SDK 一个进程只能有一条长连接）。"""
    home, ctx = env
    running = FakeChannel()
    inner = SimpleNamespace(name="feishu", _listening=True, _creds=("cli_old", "sec_old_123456", "feishu"), _channel=running)

    async def after_settings_write(new):
        return None

    ctx.mode = "embedded"
    ctx.app = SimpleNamespace(notifier=SimpleNamespace(inner=inner), reload_env=lambda: [], pending_restart=[],
                              after_settings_write=after_settings_write)
    app = create_app(ctx)
    app.state.feishu_binder = b = fake_binder(FakeChannel())
    async with _client(app) as c:
        r = await c.post("/api/feishu/bind/start", headers=write_headers(ctx),
                         json={"app_id": "cli_new", "app_secret": "sec_new_123456"})
        assert r.status_code == 409 and r.json()["busy"] is True and "重启盯盘" in r.json()["detail"]
        assert b.made == [] and b.jobs == {}
        inner._listening = False  # 没在监听、也没有后台线程：可以开临时连接
        r = await c.post("/api/feishu/bind/start", headers=write_headers(ctx), json={})
        assert r.status_code == 200 and r.json()["reused"] is False
        await b.aclose()


async def test_concurrent_starts_leave_no_orphan_connection(env):
    home, ctx = env
    channels: list[FakeChannel] = []

    def make(app_id, secret, domain):
        channels.append(FakeChannel())
        return channels[-1]

    async def start(ch):
        ch.started = True

    async def stop(ch):
        await asyncio.sleep(0.01)  # 关连接要一会儿：两个 start 在这里交错
        ch.stopped = True

    async def ident(*a):
        return None

    b = FeishuBinder(make_channel=make, start=start, stop=stop, identity=ident, post=lambda text, title="": text, timeout=60)
    await b.start(ctx, "cli_a", "sec", "feishu")
    await asyncio.gather(b.start(ctx, "cli_a", "sec", "feishu"), b.start(ctx, "cli_a", "sec", "feishu"))
    await settle()
    assert len(b.jobs) == 1 and len(channels) == 3
    live = [ch for ch in channels if not ch.stopped]
    assert len(live) == 1 and live[0] is next(iter(b.jobs.values())).channel
    await b.aclose()
    assert all(ch.stopped for ch in channels)


async def test_got_but_never_confirmed_closes_connection_and_still_confirms(env):
    """收到消息后读者关了标签页：再过一个超时就关掉临时连接；任务还在，确认照样能写。"""
    home, ctx = env
    with (home / ".env").open("a", encoding="utf-8") as f:
        f.write("\nFEISHU_APP_ID=cli_x\nFEISHU_APP_SECRET=sec_x_123456\n")
    ch = FakeChannel()
    app = create_app(ctx)
    app.state.feishu_binder = fake_binder(ch, timeout=0.1)
    async with _client(app) as c:
        job = (await c.post("/api/feishu/bind/start", headers=write_headers(ctx), json={})).json()
        await settle()
        await asyncio.sleep(0.06)
        await ch.deliver()
        await asyncio.sleep(0.07)  # 超过 start 起算的超时、没超过收到消息起算的
        assert not ch.stopped and (await c.get(f"/api/feishu/bind/{job['id']}")).json()["state"] == "got"
        await asyncio.sleep(0.1)
        assert ch.stopped and ch.handlers == []
        assert (await c.get(f"/api/feishu/bind/{job['id']}")).json()["state"] == "got"
        r = await c.post(f"/api/feishu/bind/{job['id']}/confirm", headers=write_headers(ctx), json={"provider": False})
        assert r.status_code == 200 and r.json()["ok"]
    assert EnvFile(home / ".env").values()["FEISHU_CHAT_ID"] == "oc_test1"


async def test_setup_mode_refuses_while_the_service_uses_the_same_app(env):
    """设置模式（或单独运行的 tsen web）里，同一个数据目录的 tsen run 在跑、推送是飞书、App ID 相同：不另开一条长连接
    （飞书只投给其中一条）。App ID 不同、或者盯盘没在跑时照常开临时连接。"""
    import json

    from tickersentinel.runlock import lock_path, single_instance
    from tickersentinel.web.context import HEARTBEAT_KEY

    home, ctx = env
    EnvFile(home / ".env").update({"FEISHU_APP_ID": "cli_same", "FEISHU_APP_SECRET": "sec_same_123456"})
    db = ctx.settings.resolve_path(ctx.settings.storage.sqlite_path)
    app = create_app(ctx)
    app.state.feishu_binder = b = fake_binder(FakeChannel())
    with single_instance(lock_path(db)):
        ctx.storage.kv_set(HEARTBEAT_KEY, json.dumps({"at": ctx.clock().isoformat(), "channel": "feishu",
                                                      "restart_required": []}))
        async with _client(app) as c:
            r = await c.post("/api/feishu/bind/start", headers=write_headers(ctx), json={})
            assert r.status_code == 409 and r.json()["busy"] is True and "主窗口" in r.json()["detail"]
            assert b.made == [] and b.jobs == {}
            # 绑另一个应用：不冲突
            r = await c.post("/api/feishu/bind/start", headers=write_headers(ctx),
                             json={"app_id": "cli_other", "app_secret": "sec_other_123456"})
            assert r.status_code == 200 and b.made == [("cli_other", "feishu")]
            await b.aclose()
            # 运行中的服务推送不是飞书：不冲突
            EnvFile(home / ".env").update({"FEISHU_APP_ID": "cli_same"})
            ctx.storage.kv_set(HEARTBEAT_KEY, json.dumps({"at": ctx.clock().isoformat(), "channel": "console"}))
            r = await c.post("/api/feishu/bind/start", headers=write_headers(ctx), json={})
            assert r.status_code == 200
            await b.aclose()
    # 盯盘停了：照常
    ctx.storage.kv_set(HEARTBEAT_KEY, json.dumps({"at": "2000-01-01T00:00:00+00:00", "channel": "feishu"}))
    async with _client(app) as c:
        r = await c.post("/api/feishu/bind/start", headers=write_headers(ctx), json={})
        assert r.status_code == 200
        await b.aclose()
