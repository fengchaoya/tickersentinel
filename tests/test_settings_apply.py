"""设置的热应用与“待重启”（第 1 段 C 节）：App.apply_settings / after_settings_write / pending_restart、
maybe_reload_scope 盯 settings.yaml 和 .env、LLMClient.reconfigure、Planner.reschedule、心跳与 /api/status 的 restart_required。

settings_schema 里每个 apply="hot" 的字段都在这里证明：真正的使用方（监控、归因、简报、对话、网页、调度器、大模型路由）
改完马上读到新值。全部离线。"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from tickersentinel import settings_schema
from tickersentinel.app import App, SettingsApplied, set_in_place
from tickersentinel.config import load_settings
from tickersentinel.llm.base import ChatProvider, LLMResult
from tickersentinel.llm.client import LLMClient
from tickersentinel.secrets_store import EnvFile
from tickersentinel.settings_store import SettingsEditor, llm_patch

from conftest import TEST_CONFIG

CT = ZoneInfo("America/Chicago")
NOW = datetime(2026, 10, 9, 6, 0, tzinfo=CT)  # 周五，交易日；盘前简报 07:30 还没到


# ───────── 公共：tmp 里的配置副本、离线的 App ─────────

@pytest.fixture
def cfg_copy(tmp_path, monkeypatch):
    dst = tmp_path / "config"
    shutil.copytree(TEST_CONFIG.parent, dst)
    text = (dst / "settings.yaml").read_text(encoding="utf-8")
    text = text.replace("sqlite_path: data/tickersentinel.sqlite3", f"sqlite_path: {tmp_path / 'data' / 'db.sqlite3'}")
    text = text.replace("bars_path: data/bars.sqlite3", f"bars_path: {tmp_path / 'data' / 'bars.sqlite3'}")
    if "bars_path:" not in text:
        text = re.sub(r"^(\s*)sqlite_path: (.*)$", lambda m: f"{m.group(0)}\n{m.group(1)}bars_path: {tmp_path / 'data' / 'bars.sqlite3'}",
                      text, count=1, flags=re.M)
    text = text.replace("console_log_path: data/outbox.log", f"console_log_path: {tmp_path / 'data' / 'outbox.log'}")
    values = "\n".join(line.split("#", 1)[0] for line in text.splitlines())
    assert not re.search(r"(?<![/\w])data/", values)
    (dst / "settings.yaml").write_text(text, encoding="utf-8")
    for var in ("TICKERSENTINEL_SETTINGS", "TICKERSENTINEL_ASSETS", "TICKERSENTINEL_THEMES"):
        monkeypatch.delenv(var, raising=False)
    return load_settings(dst / "settings.yaml", load_env=False), dst


def offline(s):
    """运行时覆盖（磁盘上不变）：热更新比较时套上同样的值，不算改动。"""
    for path, value in (("events.macro.enabled", False), ("sources.news.google_news_rss.enabled", False),
                        ("sources.filings.sec_edgar.enabled", False), ("notify.provider", "console"),
                        ("bars.enabled", False), ("sources.filings.dart.enabled", False)):
        s.override(path, value)
    return s


@pytest.fixture
async def make_app(cfg_copy, tmp_path):
    apps = []

    def make(*, dry_run=True, env_text: str | None = None):
        s, _ = cfg_copy
        env = tmp_path / ".env"
        if env_text is not None:
            env.write_text(env_text, encoding="utf-8")
        app = App(offline(s), dry_run=dry_run, env_path=env)
        apps.append(app)
        return app

    yield make
    for app in apps:  # 测试中途失败时也关掉（aclose 重复调用无害）
        try:
            await app.aclose()
        except Exception:
            pass


async def write(app: App, patch: dict) -> SettingsApplied:
    """和设置页一样：SettingsEditor 写 settings.yaml → after_settings_write。"""
    editor = SettingsEditor(app.settings)
    change = editor.plan(patch)
    res = editor.commit(change, expect_base=change.base)
    return await app.after_settings_write(res.settings)


@pytest.fixture
def frozen(monkeypatch):
    """App、调度器里的“现在”固定在 NOW。"""
    import tickersentinel.app as app_mod
    import tickersentinel.jobs.scheduler as sched_mod

    now = NOW.astimezone(UTC)
    monkeypatch.setattr(app_mod, "utcnow", lambda: now)
    monkeypatch.setattr(sched_mod, "utcnow", lambda: now)
    return now


# ───────── 字段表：每个 hot 字段都有热应用的实现与测试 ─────────

HOT_TESTED = {
    "web.up_color", "llm.reader_profile", "llm.brief_max_chars", "attribution.enabled", "attribution.use_web_search",
    "chat.enabled", "macro.attach_to_alerts",
    "briefs.premarket.enabled", "briefs.premarket.time", "briefs.close.enabled", "briefs.close.minutes_after_close",
    "briefs.weekly.enabled", "briefs.weekly.day_of_week", "briefs.weekly.time", "briefs.weekend.enabled",
    "briefs.weekend.minutes_before_reopen", "briefs.weekend.min_days", "events.digest.enabled", "events.digest.time",
}


def test_every_hot_field_is_covered_here():
    hot = {f.key for f in settings_schema.FIELDS if f.apply == "hot"}
    assert hot == HOT_TESTED  # 新标 hot 的字段：先在这里补一条“使用方读到了新值”的测试


def test_set_in_place_keeps_sub_objects():
    s = load_settings(TEST_CONFIG, load_env=False)
    new = s.model_copy(deep=True)
    new.attribution.enabled = not s.attribution.enabled
    held = s.attribution  # 构造时存了子对象的模块
    assert set_in_place(s, new, "attribution.enabled") == "attribution.enabled"
    assert held.enabled is new.attribution.enabled
    new.llm.providers["x"] = new.llm.providers["local"]
    assert set_in_place(s, new, "llm.providers.x.model") == "llm.providers"  # 字典那一层整个换


# ───────── hot：使用方读到新值 ─────────

async def test_attribution_enabled_off_stops_spawning_attribution(make_app):
    app = make_app()
    from test_attribution import no_ref_alert

    from conftest import utc

    assert app.settings.attribution.enabled
    res = await write(app, {"attribution.enabled": False})
    assert res.applied == ["attribution.enabled"] and res.restart == []
    assert app.monitor.settings.attribution.enabled is False
    alert = no_ref_alert(utc(2026, 10, 9, 15, 0))
    mid = await app.monitor._deliver(alert)
    assert mid is not None and not app.monitor._tasks  # 推了快讯，没起归因
    assert "正在检索可能原因" not in app.notifier.sent[-1][1].body  # 快讯也不再说“正在检索”
    await app.aclose()


async def test_use_web_search_and_reader_profile_reach_the_attributor(make_app, monkeypatch):
    app = make_app()
    from test_attribution import no_ref_alert

    from conftest import utc

    seen = {}

    async def fake_complete(task, **kw):
        seen.update(kw, task=task)
        raise RuntimeError("不真的调用")

    monkeypatch.setattr(app.llm, "complete", fake_complete)
    monkeypatch.setattr(app.llm, "available", lambda task: True)

    async def no_news(*a, **k):
        return []

    monkeypatch.setattr(app.attributor.news, "collect", no_news)
    res = await write(app, {"attribution.use_web_search": False, "llm.reader_profile": "测试画像：只看结论"})
    assert sorted(res.applied) == ["attribution.use_web_search", "llm.reader_profile"]
    await app.attributor.explain(no_ref_alert(utc(2026, 10, 9, 15, 0)))
    assert seen["task"] == "attribution" and seen["web_search"] is False
    assert "测试画像：只看结论" in seen["system"]
    await app.aclose()


async def test_brief_prompt_uses_new_length_and_profile(make_app):
    from tickersentinel.llm.prompts import brief_system

    app = make_app()
    await write(app, {"llm.brief_max_chars": 1234, "llm.reader_profile": "新画像"})
    text = brief_system(app.briefs.settings)
    assert "1234 字以内" in text and "新画像" in text
    assert app.llm.cfg is app.settings.llm  # 大模型路由看的就是同一份 llm 配置
    await app.aclose()


async def test_chat_enabled_off_answers_closed_and_drops_the_ack(make_app):
    from tickersentinel.agents.chat import IncomingMessage

    app = make_app()
    app.notifier.inner.ack = app.settings.chat.ack  # 当成飞书：收到提问先回一句
    res = await write(app, {"chat.enabled": False})
    assert res.applied == ["chat.enabled"]
    reply = await app.chat.handle(IncomingMessage(text="MU 今天怎么了", chat_id="c"))
    assert "对话功能已关闭" in reply
    assert app.notifier.inner.ack == ""
    await write(app, {"chat.enabled": True})
    assert app.notifier.inner.ack == app.settings.chat.ack
    await app.aclose()


async def test_attach_to_alerts_off_skips_the_macro_snapshot(make_app):
    app = make_app()

    class FakeMacro:
        async def snapshot(self):
            return "快照"

    app.monitor.macro = FakeMacro()
    assert await app.monitor._macro_snapshot() == "快照"
    res = await write(app, {"macro.attach_to_alerts": False})
    assert res.applied == ["macro.attach_to_alerts"]
    assert await app.monitor._macro_snapshot() is None
    await app.aclose()


async def test_up_color_is_used_by_the_next_page(make_app):
    pytest.importorskip("fastapi")
    from web_support import client

    app = make_app()
    ctx = app.web_context("standalone")
    async with client(ctx) as c:
        r = await c.get("/no-such-page")
        assert 'data-up="red"' in r.text
        await write(app, {"web.up_color": "green"})
        r = await c.get("/no-such-page")
        assert 'data-up="green"' in r.text
    await app.aclose()


# ───────── hot：定时任务重排 ─────────

@pytest.fixture
async def sched_app(make_app, frozen):
    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    from tickersentinel.jobs.scheduler import Planner

    app = make_app()
    sched = AsyncIOScheduler(timezone=app.settings.tz)
    planner = Planner(app, sched)
    planner.install()
    sched.start(paused=True)  # 任务进 jobstore，但不会真的触发
    app.scheduler, app.planner = sched, planner
    yield app
    sched.shutdown(wait=False)
    await app.aclose()


def jobs(app) -> dict:
    return {j.id: j for j in app.scheduler.get_jobs()}


async def test_premarket_and_close_one_off_jobs_follow_new_times(sched_app):
    app, day = sched_app, NOW.date()
    app.planner.plan(day, now=NOW)  # install 按真实的今天规划；这里按冻结的“今天”再排一次
    j = jobs(app)
    assert j[f"brief:premarket:{day}"].trigger.run_date == datetime(2026, 10, 9, 7, 30, tzinfo=CT)
    assert j[f"brief:close:{day}"].trigger.run_date == datetime(2026, 10, 9, 15, 15, tzinfo=CT)
    res = await write(app, {"briefs.premarket.time": "08:15", "briefs.close.minutes_after_close": 45})
    assert sorted(res.applied) == ["briefs.close.minutes_after_close", "briefs.premarket.time"] and not res.restart
    j = jobs(app)
    assert j[f"brief:premarket:{day}"].trigger.run_date == datetime(2026, 10, 9, 8, 15, tzinfo=CT)
    assert j[f"brief:close:{day}"].trigger.run_date == datetime(2026, 10, 9, 15, 45, tzinfo=CT)
    assert app.brief_windows(NOW.astimezone(UTC))[0][1] == datetime(2026, 10, 9, 8, 15, tzinfo=CT)  # 看门狗也按新时间
    await write(app, {"briefs.premarket.enabled": False, "briefs.close.enabled": False})
    assert not any(k.startswith("brief:premarket:") or k.startswith("brief:close:") for k in jobs(app))
    assert app.brief_windows(NOW.astimezone(UTC)) == []


async def test_weekly_and_digest_cron_jobs_are_replaced_or_removed(sched_app):
    app = sched_app
    assert str(jobs(app)["brief:weekly"].trigger.fields[4]) == "sat"
    await write(app, {"briefs.weekly.day_of_week": "sun", "briefs.weekly.time": "10:45", "events.digest.time": "21:30"})
    j = jobs(app)
    weekly = {f.name: str(f) for f in j["brief:weekly"].trigger.fields}
    assert (weekly["day_of_week"], weekly["hour"], weekly["minute"]) == ("sun", "10", "45")
    digest = {f.name: str(f) for f in j["events:digest"].trigger.fields}
    assert (digest["hour"], digest["minute"]) == ("21", "30")
    assert j["events:digest"].trigger.start_date is None  # 今天还没汇总过：今天就按新时间
    await write(app, {"briefs.weekly.enabled": False, "events.digest.enabled": False})
    j = jobs(app)
    assert "brief:weekly" not in j and "events:digest" not in j
    await write(app, {"briefs.weekly.enabled": True, "events.digest.enabled": True})
    assert {"brief:weekly", "events:digest"} <= set(jobs(app))


async def test_moving_a_brief_later_after_it_went_out_does_not_send_a_second_one(sched_app, monkeypatch):
    import tickersentinel.app as app_mod
    import tickersentinel.jobs.scheduler as sched_mod

    app, day = sched_app, NOW.date()
    later = datetime(2026, 10, 9, 8, 0, tzinfo=CT).astimezone(UTC)
    monkeypatch.setattr(app_mod, "utcnow", lambda: later)
    monkeypatch.setattr(sched_mod, "utcnow", lambda: later)
    app.storage.record_brief("premarket", "盘前", "正文", "m1", at=datetime(2026, 10, 9, 7, 31, tzinfo=CT))
    assert app.brief_sent_today("premarket")
    await write(app, {"briefs.premarket.time": "09:00"})
    assert f"brief:premarket:{day}" not in jobs(app)  # 今天发过了：不再排 09:00 那一次
    assert app.brief_sent_today("premarket")  # 看门狗也认它发过了
    sent = []

    async def run_brief(kind, **kw):
        sent.append(kind)

    monkeypatch.setattr(app, "run_brief", run_brief)
    await app.catch_up_briefs(datetime(2026, 10, 9, 9, 30, tzinfo=CT).astimezone(UTC))
    assert "premarket" not in sent


async def test_digest_sent_today_moved_later_starts_tomorrow(sched_app, monkeypatch):
    app = sched_app
    app.digest.mark_sent(NOW.astimezone(UTC))
    await write(app, {"events.digest.time": "21:30"})
    assert jobs(app)["events:digest"].trigger.start_date == datetime(2026, 10, 10, 0, 0, tzinfo=CT)  # 明天起


async def test_weekend_brief_job_follows_new_settings(sched_app):
    app = sched_app  # NOW = 周五 10-09：下一段休市 10-10..10-11，夜盘周日美东 20:00（芝加哥 19:00）重开
    assert jobs(app)["brief:weekend"].trigger.run_date == datetime(2026, 10, 11, 16, 30, tzinfo=CT)
    res = await write(app, {"briefs.weekend.minutes_before_reopen": 60})
    assert res.applied == ["briefs.weekend.minutes_before_reopen"] and not res.restart
    assert jobs(app)["brief:weekend"].trigger.run_date == datetime(2026, 10, 11, 18, 0, tzinfo=CT)
    await write(app, {"briefs.weekend.min_days": 3, "briefs.weekend.minutes_before_reopen": 150})  # 普通周末只有两天：排到下一个三天的长假
    assert jobs(app)["brief:weekend"].trigger.run_date == datetime(2026, 12, 27, 16, 30, tzinfo=CT)  # 圣诞三天
    await write(app, {"briefs.weekend.enabled": False})
    assert "brief:weekend" not in jobs(app)
    assert all(k != "weekend" for k, _, _ in app.brief_windows(datetime(2026, 10, 11, 17, tzinfo=CT).astimezone(UTC)))


async def test_weekend_brief_sent_then_moved_later_skips_to_next_weekend(sched_app, monkeypatch):
    import tickersentinel.app as app_mod
    import tickersentinel.jobs.scheduler as sched_mod

    app = sched_app
    sunday = datetime(2026, 10, 11, 17, 0, tzinfo=CT).astimezone(UTC)
    monkeypatch.setattr(app_mod, "utcnow", lambda: sunday)
    monkeypatch.setattr(sched_mod, "utcnow", lambda: sunday)
    app.storage.record_brief("weekend", "周末简报", "正文", "m1", at=datetime(2026, 10, 11, 16, 31, tzinfo=CT))
    assert app.brief_sent_today("weekend")
    await write(app, {"briefs.weekend.minutes_before_reopen": 30})  # 改到 18:30：这一段发过了，不再发第二份
    assert jobs(app)["brief:weekend"].trigger.run_date == datetime(2026, 10, 18, 18, 30, tzinfo=CT)
    assert app.brief_sent_today("weekend")


async def test_watchdog_catches_up_a_missed_weekend_brief(sched_app, monkeypatch):
    app, sent = sched_app, []

    async def run_brief(kind, **kw):
        sent.append(kind)

    monkeypatch.setattr(app, "run_brief", run_brief)
    late = datetime(2026, 10, 11, 17, 0, tzinfo=CT).astimezone(UTC)  # 定时点 16:30 过了 30 分钟，夜盘 19:00 才重开
    assert ("weekend", datetime(2026, 10, 11, 16, 30, tzinfo=CT), datetime(2026, 10, 11, 19, 0, tzinfo=CT)) \
        in app.brief_windows(late)
    await app.catch_up_briefs(late)
    assert sent == ["weekend"]
    sent.clear()
    await app.catch_up_briefs(datetime(2026, 10, 11, 19, 5, tzinfo=CT).astimezone(UTC))  # 夜盘开了：不再补
    assert sent == []


# ───────── restart：记进 pending_restart、心跳、/api/status ─────────

async def test_restart_fields_are_pending_and_reported(make_app, frozen):
    pytest.importorskip("fastapi")
    from web_support import client, make_ctx

    app = make_app(dry_run=False)
    app.scheduler = object()  # 当成正在常驻运行：改完马上写心跳（write_heartbeat 取任务列表出错时只当没有）
    res = await write(app, {"monitor.interval_seconds": 30, "attribution.enabled": False})
    assert res.applied == ["attribution.enabled"] and res.restart == ["monitor.interval_seconds"]
    assert app.settings.monitor.interval_seconds == 60  # 要重启的不动运行中的值
    assert app.pending_restart == ["monitor.interval_seconds"]
    hb = json.loads(app.storage.kv_get("runtime:heartbeat"))
    assert hb["restart_required"] == ["monitor.interval_seconds"]
    ctx = make_ctx(app.settings, storage=app.storage, mode="standalone")
    async with client(ctx) as c:
        body = (await c.get("/api/status")).json()
    assert body["restart_required"] == ["monitor.interval_seconds"]
    res = await write(app, {"monitor.interval_seconds": 60})  # 改回原值：不再要重启
    assert res.restart == [] and app.pending_restart == []
    assert json.loads(app.storage.kv_get("runtime:heartbeat"))["restart_required"] == []
    await app.aclose()


async def test_status_without_heartbeat_reports_empty_restart_list(make_app):
    pytest.importorskip("fastapi")
    from web_support import client, make_ctx

    from tickersentinel.config import load_settings as ls

    ctx = make_ctx(ls(TEST_CONFIG, load_env=False))
    async with client(ctx) as c:
        assert (await c.get("/api/status")).json()["restart_required"] == []


async def test_hand_edited_settings_hot_apply_without_pushing(make_app, cfg_copy):
    _, dst = cfg_copy
    app = make_app()
    cfg = dst / "settings.yaml"
    text = cfg.read_text(encoding="utf-8")
    cfg.write_text(text.replace('time: "07:30"', 'time: "08:05"').replace("interval_seconds: 60", "interval_seconds: 90"),
                   encoding="utf-8")
    await app.maybe_reload_scope()
    assert app.settings.briefs.premarket.time == "08:05"  # hot：读到了
    assert app.settings.monitor.interval_seconds == 60 and app.pending_restart == ["monitor.interval_seconds"]
    assert app.notifier.sent == []  # 不再当“出错”推送
    await app.aclose()


async def test_after_settings_write_is_not_processed_again_by_the_reload(make_app, monkeypatch):
    app = make_app()
    await write(app, {"attribution.enabled": False})
    calls = []
    monkeypatch.setattr(app, "apply_settings", lambda new, **kw: calls.append(kw) or SettingsApplied())
    await app.maybe_reload_scope()
    assert calls == []  # 签名已经是写后的：下一分钟不再处理一遍
    await app.aclose()


async def test_scope_change_with_settings_change_reports_restart_in_the_info_message(make_app, cfg_copy):
    from tickersentinel.scope.edit import add_asset_text

    _, dst = cfg_copy
    app = make_app()
    assets = dst / "assets.yaml"
    assets.write_text(add_asset_text(assets.read_text(encoding="utf-8"),
                                     {"symbol": "LITE", "name": "Lumentum", "theme": "optics"}, "测试加入"), encoding="utf-8")
    cfg = dst / "settings.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8").replace("merge_minutes: 10", "merge_minutes: 5"), encoding="utf-8")
    await app.maybe_reload_scope()
    assert "LITE" in app.settings.universe.symbols
    [(_, msg)] = app.notifier.sent
    assert msg.kind == "info" and "monitor.merge_minutes" in msg.body and "要重启" in msg.body
    await app.aclose()


# ───────── 大模型：档案 / 任务链整块换、LLMClient.reconfigure ─────────

class FakeProvider(ChatProvider):
    def __init__(self, name):
        super().__init__(name, "fake")
        self.closed = False

    async def complete(self, **kw):
        return LLMResult(text="ok")

    async def aclose(self):
        self.closed = True


async def test_reconfigure_reuses_unchanged_providers_and_retires_the_rest():
    s = load_settings(TEST_CONFIG, load_env=False)
    local = FakeProvider("local")
    research = FakeProvider("claude_research")
    client = LLMClient(s.llm, providers={"local": local, "claude_research": research}, env={})
    new = s.llm.model_copy(deep=True)
    new.providers["claude_research"] = new.providers["claude_research"].model_copy(update={"model": "claude-other"})
    rebuilt = client.reconfigure(new)
    assert "claude_research" in rebuilt and "local" not in rebuilt
    assert client.providers["local"] is local and client.providers["claude_research"] is not research
    assert client.cfg is new and research not in client._retired  # 没有调用在用它：在后台关掉（正在用的见下一条测试）
    assert client.reconfigure(new) == []  # 再来一次：什么都没变
    await client.aclose()
    assert research.closed and local.closed


async def test_reconfigure_rebuilds_when_the_key_changes():
    s = load_settings(TEST_CONFIG, load_env=False)
    client = LLMClient(s.llm, env={})
    old = client.providers["claude_research"]
    assert not old.configured
    assert "claude_research" in client.reconfigure(s.llm, env={"ANTHROPIC_API_KEY": "sk-test-0000000000"})
    assert client.providers["local"] is not old and "local" not in client.reconfigure(s.llm)  # 本机档案不看密钥
    assert client.providers["claude_research"].configured
    await client.aclose()


async def test_retired_provider_closes_only_after_its_calls_finish():
    """换下来的档案：正在进行的调用（多轮工具调用、LM Studio 先加载模型，可能远超一次请求的超时）结束后才关，
    不按新配置（或旧配置）的 timeout_seconds 定时关；没人在用的马上在后台关掉。"""
    import asyncio

    s = load_settings(TEST_CONFIG, load_env=False)
    s.llm.tasks.brief = ["local"]
    gate = asyncio.Event()

    class Slow(FakeProvider):
        async def complete(self, **kw):
            await gate.wait()
            return LLMResult(text="ok")

    old, idle = Slow("local"), FakeProvider("claude_research")
    client = LLMClient(s.llm, providers={"local": old, "claude_research": idle}, env={})
    call = asyncio.create_task(client.complete("brief", system="s", prompt="p"))
    await asyncio.sleep(0)
    new = s.llm.model_copy(deep=True)
    new.providers["local"].model = "other"
    new.providers["local"].timeout_seconds = 0.001  # 新配置的超时很短：不能拿它当旧档案的关闭时限
    new.providers["claude_research"].model = "claude-other"
    client.reconfigure(new)
    await asyncio.sleep(0.05)
    assert idle.closed and idle not in client._retired  # 没人在用：马上关
    assert not old.closed and old in client._retired  # 正在用：等这次调用结束
    gate.set()
    assert (await call).text == "ok"
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert old.closed and old not in client._retired
    await client.aclose()


async def test_health_check_holds_the_provider_until_it_finishes():
    """设置页体检调 health()（LM Studio 先加载模型，最长几分钟）期间改了档案：旧对象等体检结束才关（LLMClient.health 计入在用）。"""
    s = load_settings(TEST_CONFIG, load_env=False)
    gate = asyncio.Event()

    class SlowHealth(FakeProvider):
        async def health(self):
            await gate.wait()
            assert not self.closed, "体检还没结束就被关了"
            return "ok"

    old = SlowHealth("local")
    client = LLMClient(s.llm, providers={"local": old, "claude_research": FakeProvider("claude_research")}, env={})
    check = asyncio.create_task(client.health(old))
    await asyncio.sleep(0)
    new = s.llm.model_copy(deep=True)
    new.providers["local"].model = "other"
    client.reconfigure(new)
    await asyncio.sleep(0.02)
    assert not old.closed and old in client._retired
    gate.set()
    assert await check == "ok"
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert old.closed
    await client.aclose()


def with_deepseek(app) -> dict:
    providers = {n: p.model_dump(exclude_none=True) for n, p in app.settings.llm.providers.items()}
    providers["deepseek"] = {"kind": "openai_compat", "base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat"}
    tasks = {**app.settings.llm.tasks.model_dump(), "chat": ["deepseek", "local"]}
    return llm_patch(providers, tasks)


async def test_llm_blocks_from_the_settings_page_reach_every_task(make_app):
    app = make_app()
    patch = with_deepseek(app)
    local = app.llm.providers["local"]
    res = await write(app, patch)
    assert res.applied and all(k.startswith("llm.") for k in res.applied) and not res.restart
    assert app.settings.llm.tasks.chat == ["deepseek", "local"]
    assert app.chat.llm is app.llm and app.llm.cfg is app.settings.llm
    assert "deepseek" in app.llm.providers and app.llm.providers["local"] is local  # 本机档案没变：沿用（LM Studio 管理器有状态）
    assert [p.name for p in app.llm.route("chat")] == ["local"]  # 还没有 DEEPSEEK_API_KEY：云端档案不算可用
    await app.aclose()


# ───────── .env：密钥热应用 / 要重启 ─────────

async def test_env_llm_key_is_hot_and_other_keys_need_a_restart(make_app, monkeypatch):
    import os

    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("FINNHUB_API_KEY", raising=False)
    app = make_app(env_text="# 测试\n")
    await write(app, with_deepseek(app))
    assert app.settings.llm.providers["deepseek"].api_key_env == "DEEPSEEK_API_KEY"
    EnvFile(app.env_path).update({"DEEPSEEK_API_KEY": "sk-deepseek-000000000000", "FINNHUB_API_KEY": "fh-000000000000"})
    await app.maybe_reload_scope()
    assert [p.name for p in app.llm.route("chat")] == ["deepseek", "local"]  # 大模型的密钥：立即可用
    assert os.environ["FINNHUB_API_KEY"] == "fh-000000000000"
    assert app.settings.secrets.get("finnhub_api_key") == "fh-000000000000"
    assert app.pending_restart == ["env:FINNHUB_API_KEY"]  # 数据源构造时拿了密钥：要重启
    EnvFile(app.env_path).update({"FINNHUB_API_KEY": None})  # 改回启动时的样子（没有）：不再要重启
    await app.maybe_reload_scope()
    assert app.pending_restart == [] and "FINNHUB_API_KEY" not in os.environ
    await app.aclose()


async def test_env_tickersentinel_keys_are_restart_only(make_app, monkeypatch):
    import os

    app = make_app(env_text="TICKERSENTINEL_SETTINGS=config.local/settings.yaml\n")
    before = os.environ.get("TICKERSENTINEL_SETTINGS")
    EnvFile(app.env_path).update({"TICKERSENTINEL_SETTINGS": "elsewhere/settings.yaml"},
                                 extra_keys=("TICKERSENTINEL_SETTINGS",))
    assert app.reload_env() == ["TICKERSENTINEL_SETTINGS"]
    assert os.environ.get("TICKERSENTINEL_SETTINGS") == before  # 不碰进程里的路径设置
    assert app.pending_restart == ["env:TICKERSENTINEL_SETTINGS"]
    assert app.reload_env() == []  # 没再变：不重复处理
    await app.aclose()


async def test_unreadable_env_keeps_process_secrets(make_app, monkeypatch):
    """.env 一时读不通（编辑器存成了 GBK、文件暂时不在）：不当成“所有键都删了”，进程里的密钥、大模型档案都不动；修好后照常读到。"""
    import os

    from tickersentinel.config import Secrets

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-abcdefghijkl")
    monkeypatch.setenv("FINNHUB_API_KEY", "fh-abcdefghijkl")
    good = "ANTHROPIC_API_KEY=sk-ant-abcdefghijkl\nFINNHUB_API_KEY=fh-abcdefghijkl\n"
    app = make_app(env_text=good)
    app.settings.secrets.__dict__.update(Secrets.from_env().__dict__)
    providers = dict(app.llm.providers)
    app.env_path.write_bytes(good.encode() + b"# \xd6\xd0\xce\xc4\n")  # GBK 的“中文”：不是 UTF-8
    assert app.reload_env() == [] and app.reload_env() == []
    assert os.environ["ANTHROPIC_API_KEY"] == "sk-ant-abcdefghijkl"
    assert app.settings.secrets.get("finnhub_api_key") == "fh-abcdefghijkl"
    assert app.pending_restart == [] and app.llm.providers == providers
    app.env_path.unlink()  # 保存时文件暂时不在
    assert app.reload_env() == [] and os.environ["FINNHUB_API_KEY"] == "fh-abcdefghijkl"
    app.env_path.write_text(good.replace("fh-abcdefghijkl", "fh-newnewnewnew"), encoding="utf-8")  # 修好了
    assert app.reload_env() == ["FINNHUB_API_KEY"]
    assert os.environ["FINNHUB_API_KEY"] == "fh-newnewnewnew" and app.pending_restart == ["env:FINNHUB_API_KEY"]
    await app.aclose()


async def test_scope_apply_does_not_swallow_a_pending_settings_edit(make_app, cfg_copy, frozen):
    """手改了 settings.yaml、还没处理，同一分钟里又确认了一次范围改动（飞书 /scope、网页 /tune → apply_scope）：
    settings.yaml 的改动下一次 maybe_reload_scope 照样读到。"""
    import os
    import time

    app = make_app()
    _, dst = cfg_copy
    p = dst / "settings.yaml"
    p.write_text(p.read_text(encoding="utf-8").replace('time: "07:30"', 'time: "08:15"')
                 .replace("interval_seconds: 60", "interval_seconds: 90"), encoding="utf-8")
    later = time.time_ns() + 10**9
    os.utime(p, ns=(later, later))
    new = load_settings(p, load_env=False)
    await app.apply_scope(new, refresh_events=False)
    await app.maybe_reload_scope()
    assert app.settings.briefs.premarket.time == "08:15"
    assert app.pending_restart == ["monitor.interval_seconds"]
    await app.aclose()


async def test_moving_a_brief_while_it_is_generating_sends_only_one(sched_app, monkeypatch):
    """07:31 盘前简报还在生成（本地模型要一两分钟），这时把时间改到 09:00：这一份发出去后，09:00 那一次不再发第二份。"""
    import tickersentinel.app as app_mod
    import tickersentinel.jobs.scheduler as sched_mod

    app = sched_app
    at = datetime(2026, 10, 9, 7, 31, tzinfo=CT).astimezone(UTC)
    monkeypatch.setattr(app_mod, "utcnow", lambda: at)
    monkeypatch.setattr(sched_mod, "utcnow", lambda: at)
    gate = asyncio.Event()

    class SlowBriefs:
        async def build(self, kind, now=None):
            await gate.wait()
            from tickersentinel.agents.brief import BriefResult
            from tickersentinel.models import Message

            return BriefResult(message=Message(title="盘前", body="正文", kind="brief"), items=[], used_llm=False)

    monkeypatch.setattr(app, "briefs", SlowBriefs())
    task = asyncio.create_task(app.run_brief("premarket", now=at))
    await asyncio.sleep(0)
    assert "premarket" in app._briefs_running
    await write(app, {"briefs.premarket.time": "09:00"})
    gate.set()
    await task
    nine = datetime(2026, 10, 9, 9, 0, tzinfo=CT).astimezone(UTC)
    assert app.brief_sent_today("premarket", nine)
    sent = len(app.notifier.sent)
    await app.run_brief("premarket", now=nine)  # 09:00 的定时任务
    assert len(app.notifier.sent) == sent


async def test_brief_moved_while_generating_that_fails_still_goes_out_later(sched_app, monkeypatch):
    import tickersentinel.app as app_mod
    import tickersentinel.jobs.scheduler as sched_mod

    app = sched_app
    at = datetime(2026, 10, 9, 7, 31, tzinfo=CT).astimezone(UTC)
    monkeypatch.setattr(app_mod, "utcnow", lambda: at)
    monkeypatch.setattr(sched_mod, "utcnow", lambda: at)
    app._briefs_running.add("premarket")
    await write(app, {"briefs.premarket.time": "09:00"})
    assert f"brief:premarket:{NOW.date()}" in jobs(app)  # 正在生成的那份还没发出去：新时间照排
    app._briefs_running.discard("premarket")
    app._briefs_moved.discard("premarket")  # 那一份失败了（run_brief 的 finally）
    assert not app.brief_sent_today("premarket", datetime(2026, 10, 9, 9, 0, tzinfo=CT).astimezone(UTC))


async def test_moving_the_digest_while_it_is_generating_sends_only_one(sched_app, monkeypatch):
    """20:00 事件汇总还在生成，这时把时间改到 21:00：新排的 cron 今天照样触发，但这一份发出后 21:00 那一次不再发第二份。"""
    import tickersentinel.app as app_mod
    import tickersentinel.jobs.scheduler as sched_mod
    from tickersentinel.models import Message

    app = sched_app
    at = datetime(2026, 10, 9, 20, 0, 30, tzinfo=CT).astimezone(UTC)
    monkeypatch.setattr(app_mod, "utcnow", lambda: at)
    monkeypatch.setattr(sched_mod, "utcnow", lambda: at)
    gate = asyncio.Event()

    async def build(now=None):
        await gate.wait()
        app.digest._built_at = now  # 真的 build 会记下生成时刻（mark_sent 用它）
        return Message(title="事件汇总", body="明天：MU 财报", kind="info")

    async def refresh(now=None):
        return None

    monkeypatch.setattr(app.digest, "build", build)
    monkeypatch.setattr(app.events, "refresh", refresh)
    task = asyncio.create_task(app.send_event_digest(at))
    await asyncio.sleep(0)
    assert app._digest_running
    await write(app, {"events.digest.time": "21:00"})
    gate.set()
    await task
    sent = len(app.notifier.sent)
    assert sent == 1
    nine = datetime(2026, 10, 9, 21, 0, tzinfo=CT).astimezone(UTC)
    await app.send_event_digest(nine)  # 21:00 的 cron
    assert len(app.notifier.sent) == sent
    tomorrow = datetime(2026, 10, 10, 21, 0, tzinfo=CT).astimezone(UTC)
    await app.send_event_digest(tomorrow)  # 第二天照常
    assert len(app.notifier.sent) == sent + 1


async def test_hand_written_key_name_added_to_env_before_the_profile(make_app, cfg_copy, monkeypatch):
    """手写的、不以 _API_KEY 结尾的密钥名（DEEPSEEK_TOKEN）先出现在 .env、后出现在 settings.yaml 的档案里：
    热应用后档案拿得到密钥（补进进程环境），也不报要重启。"""
    import os

    monkeypatch.delenv("DEEPSEEK_TOKEN", raising=False)
    app = make_app(env_text="FOO=1\n")
    EnvFile(app.env_path).update({"DEEPSEEK_TOKEN": "sk-deepseek-token-000011112222"}, extra_keys=("DEEPSEEK_TOKEN",))
    await app.maybe_reload_scope(notify=False)
    assert "DEEPSEEK_TOKEN" not in os.environ  # 还没有档案用它：不碰进程
    providers = {n: p.model_dump(exclude_none=True) for n, p in app.settings.llm.providers.items()}
    providers["deepseek"] = {"kind": "openai_compat", "base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat",
                             "api_key_env": "DEEPSEEK_TOKEN"}
    tasks = {**app.settings.llm.tasks.model_dump(), "chat": ["deepseek", "local"]}
    editor = SettingsEditor(app.settings)
    change = editor.plan(llm_patch(providers, tasks))
    editor.commit(change, expect_base=change.base)  # 像手改文件一样：交给下一分钟的 maybe_reload_scope
    await app.maybe_reload_scope(notify=False)
    try:
        assert app.llm.providers["deepseek"].configured
        assert os.environ.get("DEEPSEEK_TOKEN") == "sk-deepseek-token-000011112222"
        assert [p.name for p in app.llm.route("chat")] == ["deepseek", "local"]
        assert app.pending_restart == []
    finally:
        os.environ.pop("DEEPSEEK_TOKEN", None)
    await app.aclose()
