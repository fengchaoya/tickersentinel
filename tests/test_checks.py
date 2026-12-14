"""结构化体检（checks.run_checks）、tsen check 的渲染与退出码、设置界面的候选值探针（全部离线）。"""

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pandas as pd
import pytest
from pydantic import SecretStr

from tickersentinel import checks, cli
from tickersentinel.app import App
from tickersentinel.checks import Check, run_checks, scrub
from tickersentinel.llm.base import ChatProvider, LLMError, LLMResult
from tickersentinel.models import NewsItem
from tickersentinel.sources.base import NewsSource, PriceSource, SourceError
from tickersentinel.timeutil import utcnow

from conftest import isolate

SECRET = "sk-test-SECRET-value-123456"


# ───────── 假的组件 ─────────


class _Prices(PriceSource):
    """日线 / 分钟线 / 夜盘都给一点数据；bad 里的代码日线取不到（记进 failed）。"""

    name = "fake"

    def __init__(self, bad=()):
        self.bad = set(bad)

    @staticmethod
    def _frame(n=3):
        idx = pd.date_range(utcnow() - timedelta(minutes=n), periods=n, freq="1min", tz="UTC")
        return pd.DataFrame({"close": [100.0 + i for i in range(n)]}, index=idx)

    async def daily_bars(self, symbols, lookback_days):
        out = _Bars({s: self._frame() for s in symbols if s not in self.bad})
        out.failed = {s: f"HTTP 500 token={SECRET}" for s in symbols if s in self.bad}
        return out

    async def intraday_bars(self, symbols, start, end=None, *, prepost=False):
        return {s: self._frame(5) for s in symbols}

    async def overnight_bars(self, symbols, start, end=None):
        return {s: self._frame(2) for s in symbols}

    async def aclose(self):
        pass


class _Bars(dict):
    failed: dict


class _News(NewsSource):
    def __init__(self, name, *, error=None, items=()):
        self.name, self.error, self.items = name, error, list(items)

    async def fetch(self, q):
        if self.error is not None:
            raise self.error
        return self.items


class _Provider(ChatProvider):
    kind = "fake"

    def __init__(self, name, *, error=None, configured=True, delay=0.0):
        super().__init__(name, "m1")
        self.error, self._configured, self.delay, self.closed = error, configured, delay, False

    @property
    def configured(self):
        return self._configured

    async def complete(self, **kw):  # pragma: no cover - 体检只用 health
        return LLMResult(text="OK")

    async def health(self):
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return "m1：OK"

    async def aclose(self):
        self.closed = True


@asynccontextmanager
async def checked_app(settings, *, news=(), providers=None, prices=None):
    """真的 App（预览模式、内存库），把联网的部分换成假的；结束时换回原来的再关。"""
    isolate(settings, ["MU"])
    settings.secrets.finnhub_api_key = SecretStr(SECRET)
    settings.llm.tasks.brief = ["local"]
    settings.llm.tasks.attribution = ["local", "anthropic"]
    async with App(settings, dry_run=True) as app:
        saved = (app.prices, list(app.news.sources), list(app.events.sources), dict(app.llm.providers))
        app.prices = prices or _Prices()
        app.news.sources = list(news)
        app.events.sources = []
        app.llm.providers = providers if providers is not None else {"local": _Provider("local")}
        try:
            yield app
        finally:
            app.prices, app.news.sources, app.events.sources, app.llm.providers = saved


def by_id(rows):
    return {c.id: c for c in rows}


# ───────── run_checks ─────────


async def test_one_failing_item_does_not_break_the_others(settings):
    item = NewsItem(title="MU 新闻", url="https://example.com/a", published_at=utcnow() - timedelta(hours=1),
                    source="x", provider="ok_news", symbols=("MU",))
    news = [_News("broken", error=SourceError(f"[broken] HTTP 401 token={SECRET}")), _News("ok_news", items=[item])]
    providers = {"local": _Provider("local", error=LLMError(f"鉴权失败：{SECRET}")),
                 "anthropic": _Provider("anthropic", configured=False)}
    async with checked_app(settings, news=news, providers=providers, prices=_Prices(bad={"MU"})) as app:
        rows = await run_checks(app)
    got = by_id(rows)
    assert [g for g in checks.GROUPS if any(c.group == g for c in rows)][:3] == ["basics", "secrets", "prices"]
    # 日线 MU 失败，其余照常
    assert got["prices.daily.MU"].status == "bad"
    assert got["prices.intraday.MU"].status == "ok"
    # 一个新闻源挂了，另一个照样有结果
    assert got["news.broken"].status == "bad" and got["news.ok_news"].status == "ok"
    assert "48 小时内 1 条" in got["news.ok_news"].detail
    # 大模型：local 报错、anthropic 缺密钥只是提醒
    assert got["llm.local"].status == "bad" and "换下一个供应商" in got["llm.local"].hint
    assert got["llm.anthropic"].status == "warn"
    assert got["events.none"].status == "warn"
    assert got["notify.channel"].status == "ok"
    assert got["secrets.finnhub_api_key"].status == "ok" and got["secrets.anthropic_api_key"].status == "skip"
    # 密钥从不出现在任何一项里
    for c in rows:
        assert SECRET not in c.title + c.detail + c.hint, c
    assert "***" in got["news.broken"].detail and "***" in got["llm.local"].detail


async def test_groups_filter_and_unknown_group(settings):
    async with checked_app(settings) as app:
        rows = await run_checks(app, ["notify", "secrets"])
        assert {c.group for c in rows} == {"notify", "secrets"}
        assert [c.group for c in rows][0] == "secrets"  # 按 GROUPS 的顺序，不按传入的顺序
        with pytest.raises(ValueError, match="未知的体检分组"):
            await run_checks(app, ["nope"])


async def test_a_crashing_group_becomes_one_bad_item(settings, monkeypatch):
    async def boom(_app):
        raise RuntimeError("整组崩了")

    monkeypatch.setitem(checks.CHECKS, "news", boom)
    async with checked_app(settings) as app:
        rows = await run_checks(app, ["news", "notify"])
    got = by_id(rows)
    assert got["news.error"].status == "bad" and "整组崩了" in got["news.error"].detail
    assert got["notify.channel"].status == "ok"


async def test_item_timeout_only_fails_that_item(settings, monkeypatch):
    monkeypatch.setattr(checks, "LLM_TIMEOUT", 0.05)
    providers = {"local": _Provider("local", delay=5), "anthropic": _Provider("anthropic")}
    async with checked_app(settings, providers=providers) as app:
        rows = await run_checks(app, ["llm"])
    got = by_id(rows)
    assert got["llm.local"].status == "bad" and "超时" in got["llm.local"].detail
    assert got["llm.anthropic"].status == "ok"


async def test_events_refresh_error_is_one_item(settings):
    async with checked_app(settings) as app:
        app.events.sources = [SimpleNamespace(name="fake_ev")]

        async def refresh():
            raise SourceError("事件挂了")

        saved = app.events.refresh
        app.events.refresh = refresh
        try:
            rows = await run_checks(app, ["events"])
        finally:
            app.events.refresh = saved
            app.events.sources = []
    assert by_id(rows)["events.refresh"].status == "bad"


def test_scrub():
    assert scrub(f"a {SECRET} b {SECRET}", [SECRET, None, ""]) == "a *** b ***"
    assert scrub("short abc", ["abc"]) == "short abc"  # 太短的不当密钥
    assert scrub("xyz-long-secret-abc", ["xyz-long-secret", "xyz-long-secret-abc"]) == "***"


# ───────── tsen check 的渲染与退出码 ─────────


def _sample():
    return [
        Check("basics.home", "basics", "ok", "数据目录", "/tmp/home"),
        Check("basics.scope", "basics", "ok", "时区", "America/Chicago｜标的：MU"),
        Check("basics.calendar.0", "basics", "warn", "XKRX 的交易日历快到期"),
        Check("secrets.finnhub_api_key", "secrets", "ok", "FINNHUB_API_KEY"),
        Check("secrets.openai_api_key", "secrets", "skip", "OPENAI_API_KEY"),
        Check("prices.daily.MU", "prices", "ok", "日线 MU", "最新收盘 1.00"),
        Check("news.x", "news", "bad", "新闻源 x", "挂了"),
        Check("events.upcoming", "events", "ok", "未来 14 天", "- a\n- b"),
        Check("llm.routes", "llm", "ok", "大模型路由", "brief local"),
        Check("llm.local", "llm", "bad", "大模型 local", "LLMError: x", "用到它的任务会换下一个供应商或降级"),
        Check("notify.channel", "notify", "ok", "推送", "console"),
    ]


def test_render_matches_the_old_layout():
    lines = cli._render_checks(_sample())
    assert lines[:4] == ["数据目录：/tmp/home", "时区：America/Chicago｜标的：MU",
                         "密钥：FINNHUB_API_KEY✅  OPENAI_API_KEY—", ""]
    assert lines[4:6] == ["⚠️ XKRX 的交易日历快到期", ""]
    text = "\n".join(lines)
    assert "✅ 日线 MU：最新收盘 1.00" in text
    assert "❌ 新闻源 x：挂了" in text
    assert "  未来 14 天：\n  - a\n  - b" in text
    assert "大模型路由：brief local" in text
    assert "❌ 大模型 local：LLMError: x（用到它的任务会换下一个供应商或降级）" in text


async def test_cmd_check_exit_code_counts_bad_items(settings, monkeypatch, capsys):
    async def fake_run(app, groups=None, **kw):
        return _sample()

    monkeypatch.setattr(checks, "run_checks", fake_run)
    with pytest.raises(SystemExit, match="2 项失败"):
        await cli.cmd_check(settings)
    assert "❌ 新闻源 x：挂了" in capsys.readouterr().out

    async def all_good(app, groups=None, **kw):
        return [c for c in _sample() if c.status != "bad"]

    monkeypatch.setattr(checks, "run_checks", all_good)
    await cli.cmd_check(settings)  # 只有 ⚠️ / —：不退 1


async def test_cmd_check_prints_each_group_as_it_finishes(settings, monkeypatch, capsys):
    """大模型、事件刷新可能要几分钟：每跑完一组就打出来（中途 Ctrl-C 时已出的结果还在），版式和一次打出来一样。"""
    rows = _sample()
    seen_before_llm = []

    async def streaming(app, groups=None, *, on_group=None):
        for g in checks.GROUPS:
            if g == "llm":  # 跑到大模型这一组时，前面几组已经在屏幕上了
                seen_before_llm.append(capsys.readouterr().out)
            got = [c for c in rows if c.group == g]
            if got and on_group is not None:
                on_group(g, got)
        return rows

    monkeypatch.setattr(checks, "run_checks", streaming)
    with pytest.raises(SystemExit):
        await cli.cmd_check(settings)
    rest = capsys.readouterr().out
    early = seen_before_llm[0]
    assert "密钥：FINNHUB_API_KEY✅" in early and "❌ 新闻源 x：挂了" in early and "大模型 local" not in early
    assert early + rest == "".join(f"{line}\n" for line in cli._render_checks(rows))


async def test_run_checks_reports_groups_and_keeps_non_secret_values(settings):
    """on_group 每组回调一次（已清洗）；FEISHU_CHAT_ID 这类不是密钥的值不清洗（“发往 oc_xxx”要照原样显示）。"""
    chat = "oc_abcdefghijklmnop1234"
    settings.secrets.feishu_chat_id = SecretStr(chat)
    calls = []
    async with checked_app(settings) as app:
        assert chat not in checks._app_secrets(app) and SECRET in checks._app_secrets(app)
        rows = await run_checks(app, ["secrets", "notify"], on_group=lambda g, r: calls.append((g, len(r))))
    assert [g for g, _ in calls] == ["secrets", "notify"] and sum(n for _, n in calls) == len(rows)
    assert checks.scrub(f"发往 {chat}", checks._app_secrets(app)) == f"发往 {chat}"


# ───────── 探针 ─────────


async def test_probe_lmstudio_not_installed_not_running(tmp_path):
    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        got = await checks.probe_lmstudio(lms_path=str(tmp_path / "nope" / "lms"), client=client)
    assert got["installed"] is False and got["running"] is False and got["models"] == []
    assert "连不上" in got["error"]


async def test_probe_lmstudio_lists_llm_models_only(tmp_path):
    lms = tmp_path / "lms"
    lms.write_text("")
    seen = []

    def handler(request):
        seen.append(request.url.path)
        assert request.method == "GET"  # 只读：不加载模型、不启动服务
        return httpx.Response(200, json={"data": [
            {"id": "qwen/qwen3.8-27b", "type": "llm", "state": "loaded", "loaded_context_length": 32768,
             "max_context_length": 131072, "quantization": "Q4_K_M", "arch": "qwen3", "publisher": "x"},
            {"id": "gemma-vl", "type": "vlm", "state": "not-loaded", "max_context_length": 8192},
            {"id": "nomic-embed", "type": "embeddings", "state": "not-loaded"},
        ]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        got = await checks.probe_lmstudio("http://127.0.0.1:1234/v1", lms_path=str(lms), client=client)
    assert seen == ["/api/v0/models"]
    assert got["installed"] and got["running"] and got["error"] is None
    assert [m["id"] for m in got["models"]] == ["qwen/qwen3.8-27b", "gemma-vl"]
    assert got["models"][0] == {"id": "qwen/qwen3.8-27b", "type": "llm", "state": "loaded",
                                "loaded_context_length": 32768, "max_context_length": 131072,
                                "quantization": "Q4_K_M", "arch": "qwen3"}
    assert got["models"][1]["loaded_context_length"] is None


async def test_probe_lmstudio_falls_back_to_v1_models(tmp_path):
    def handler(request):
        if request.url.path == "/api/v0/models":
            return httpx.Response(404, text="not found")
        return httpx.Response(200, json={"data": [{"id": "llama-3"}, {"id": "text-embedding-x"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        got = await checks.probe_lmstudio(lms_path=str(tmp_path / "lms"), client=client)
    assert got["running"] is True and got["error"] is None
    assert [m["id"] for m in got["models"]] == ["llama-3"] and got["models"][0]["type"] is None


async def test_probe_llm_uses_given_key_and_scrubs_it(monkeypatch):
    built = {}

    def fake_build(name, cfg, env=None):
        built.update(name=name, env=env, cfg=cfg)
        return _Provider(name, error=LLMError(f"401 invalid x-api-key {SECRET}"))

    from tickersentinel.llm import client as llm_client

    monkeypatch.setattr(llm_client, "build_provider", fake_build)
    got = await checks.probe_llm({"kind": "anthropic", "model": "claude-x"}, SECRET, name="anthropic")
    assert built["env"] == {"ANTHROPIC_API_KEY": SECRET}
    assert got.status == "bad" and SECRET not in got.detail and "***" in got.detail

    monkeypatch.setattr(llm_client, "build_provider", lambda name, cfg, env=None: _Provider(name))
    ok = await checks.probe_llm({"kind": "openai_compat", "model": "m", "base_url": "http://127.0.0.1:1234/v1"}, None)
    assert ok.status == "ok" and ok.detail == "m1：OK"


async def test_probe_llm_scrubs_the_key_read_from_the_environment(monkeypatch):
    """api_key=None（测试已保存的密钥）：密钥从进程环境读，服务端在错误里回显它时也要换成 ***。"""
    from tickersentinel.llm import client as llm_client

    monkeypatch.setenv("MYSVC_API_KEY", SECRET)
    monkeypatch.setattr(llm_client, "build_provider",
                        lambda name, cfg, env=None: _Provider(name, error=LLMError(f"HTTP 401：invalid key Bearer {SECRET}")))
    got = await checks.probe_llm({"kind": "openai_compat", "model": "m", "base_url": "https://api.example.com/v1",
                                  "api_key_env": "MYSVC_API_KEY"}, None)
    assert got.status == "bad" and SECRET not in got.detail and "Bearer ***" in got.detail
    monkeypatch.setenv("ANTHROPIC_API_KEY", SECRET)  # anthropic 没写 api_key_env：按 SDK 惯例读 ANTHROPIC_API_KEY
    got = await checks.probe_llm({"kind": "anthropic", "model": "claude-x"}, None)
    assert SECRET not in got.detail


async def test_probe_llm_bad_profile_and_missing_key():
    bad = await checks.probe_llm({"kind": "openai_compat", "model": "m"}, None)  # 缺 base_url
    assert bad.status == "bad" and "档案不对" in bad.detail
    missing = await checks.probe_llm({"kind": "openai_compat", "model": "m", "base_url": "https://api.example.com/v1",
                                      "api_key_env": "TSEN_TEST_NO_SUCH_KEY"}, None)
    assert missing.status == "warn" and "TSEN_TEST_NO_SUCH_KEY" in missing.detail


def _feishu_handler(*, secret=SECRET, bot=None, token_code=0, calls=None):
    """假的飞书开放平台：token 接口按 app_secret 判断对错；bot/v3/info 只认这把 token。"""
    def handler(request):
        if calls is not None:
            calls.append(request.url.path)
        if request.url.path == "/open-apis/auth/v3/tenant_access_token/internal":
            import json
            body = json.loads(request.content)
            if body.get("app_secret") != secret or token_code:
                return httpx.Response(400, json={"code": token_code or 10014, "msg": "app secret invalid"})
            return httpx.Response(200, json={"code": 0, "msg": "ok", "tenant_access_token": "t-fresh", "expire": 7200})
        if request.url.path == "/open-apis/bot/v3/info":
            if request.headers.get("authorization") != "Bearer t-fresh":
                return httpx.Response(400, json={"code": 99991663, "msg": "invalid token"})
            if bot is None:
                return httpx.Response(200, json={"code": 0, "msg": "ok", "bot": {}})
            return httpx.Response(200, json={"code": 0, "msg": "ok", "bot": bot})
        return httpx.Response(404)
    return handler


async def test_probe_feishu():
    calls: list[str] = []
    good = _feishu_handler(bot={"open_id": "ou_bot", "app_name": "盯盘助手"}, calls=calls)
    async with httpx.AsyncClient(transport=httpx.MockTransport(good)) as client:
        ok = await checks.probe_feishu("cli_x", SECRET, client=client)
        assert ok.status == "ok" and "盯盘助手" in ok.detail
        wrong = await checks.probe_feishu("cli_x", "typo-secret", client=client)
        assert wrong.status == "bad" and "10014" in wrong.detail and "typo-secret" not in wrong.detail
    assert calls[:2] == ["/open-apis/auth/v3/tenant_access_token/internal", "/open-apis/bot/v3/info"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(_feishu_handler(bot=None))) as client:
        assert (await checks.probe_feishu("cli_x", SECRET, client=client)).status == "bad"  # 没开通机器人能力

    def leaky(request):
        raise httpx.ConnectError(f"boom {SECRET}")
    async with httpx.AsyncClient(transport=httpx.MockTransport(leaky)) as client:
        err = await checks.probe_feishu("cli_x", SECRET, client=client)
    assert err.status == "bad" and SECRET not in err.detail
    assert (await checks.probe_feishu("", None)).status == "bad"


async def test_probe_feishu_ignores_sdk_token_cache():
    """正在运行的推送渠道已经让 SDK 按 app_id 缓存了正确的 tenant token：填错的 secret 不能借这把 token 测试通过。"""
    manager = pytest.importorskip("lark_oapi.core.token.manager")
    import time

    key = "self_tenant_token:cli_prod"
    manager.TokenManager.cache.set(key, "t-fresh", int(time.time() + 3600))
    try:
        handler = _feishu_handler(bot={"open_id": "ou_bot", "app_name": "盯盘助手"})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            got = await checks.probe_feishu("cli_prod", "TYPO-wrong-secret", client=client)
        assert got.status == "bad"
    finally:
        manager.TokenManager.cache.set(key, "", 0)


async def test_probe_feishu_does_not_block_event_loop(monkeypatch):
    """飞书很慢 / 连不上时，探针按自己的超时返回，事件循环不被卡住（SDK 的同步 requests 曾把整个 tsen run 卡住）。"""
    import time

    requests = pytest.importorskip("requests")

    def sync_blocker(*a, **k):  # 万一又走回同步的 requests，这里会把循环卡 3 秒
        time.sleep(3)
        raise requests.ConnectionError("blackhole")
    monkeypatch.setattr(requests, "request", sync_blocker)
    monkeypatch.setattr(requests.Session, "request", sync_blocker)

    async def slow(request):
        await asyncio.sleep(5)
        return httpx.Response(504)

    stalls: list[float] = []

    async def ticker():
        while True:
            t0 = time.monotonic()
            await asyncio.sleep(0.02)
            stalls.append(time.monotonic() - t0)

    tk = asyncio.create_task(ticker())
    t0 = time.monotonic()
    async with httpx.AsyncClient(transport=httpx.MockTransport(slow)) as client:
        got = await checks.probe_feishu("cli_x", SECRET, timeout=0.3, client=client)
    took = time.monotonic() - t0
    tk.cancel()
    assert got.status == "bad" and "超时" in got.detail
    assert took < 1.5 and max(stalls) < 0.5


async def test_feishu_notifier_bot_name_uses_fresh_token(monkeypatch):
    from tickersentinel.notify import feishu

    seen = []

    async def fake_fetch(app_id, app_secret, domain="feishu", **kw):
        seen.append((app_id, app_secret, domain))
        return {"open_id": "ou_bot", "name": "盯盘助手", "app_id": app_id}
    monkeypatch.setattr(feishu, "fetch_bot_identity", fake_fetch)
    notifier = feishu.FeishuNotifier("cli_x", SECRET, "oc_x", domain="lark", channel=object())
    assert await notifier.bot_name() == "盯盘助手" and seen == [("cli_x", SECRET, "lark")]


async def test_probe_finnhub():
    def ok_handler(request):
        assert request.url.params["token"] == SECRET
        return httpx.Response(200, json=[{"datetime": int(utcnow().timestamp()) - 60, "headline": "h", "url": "https://x/1"}])

    async with httpx.AsyncClient(transport=httpx.MockTransport(ok_handler)) as client:
        got = await checks.probe_finnhub(SECRET, client=client)
    assert got.status == "ok" and "1 条" in got.detail

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(401, text="Invalid API key"))) as client:
        bad = await checks.probe_finnhub(SECRET, client=client)
    assert bad.status == "bad" and SECRET not in bad.detail and "key 无效" in bad.hint
    assert (await checks.probe_finnhub(None)).status == "bad"


async def test_probe_alpaca():
    def handler(request):
        assert request.headers["APCA-API-SECRET-KEY"] == SECRET
        t = (utcnow() - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        return httpx.Response(200, json={"bars": {"SPY": [{"t": t, "o": 1, "h": 1, "l": 1, "c": 1, "v": 1}]}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        got = await checks.probe_alpaca("AKID", SECRET, client=client)
    assert got.status == "ok" and "1 根" in got.detail

    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda r: httpx.Response(403, json={"message": f"forbidden {SECRET}"}))) as client:
        bad = await checks.probe_alpaca("AKID", SECRET, client=client)
    assert bad.status == "bad" and SECRET not in bad.detail + bad.hint
    assert (await checks.probe_alpaca("AKID", None)).status == "bad"


async def test_probe_dart():
    def ok_handler(request):
        assert request.url.path.endswith("/list.json") and "corp_code" not in request.url.params
        return httpx.Response(200, json={"status": "000", "message": "정상", "total_count": 42, "list": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(ok_handler)) as client:
        got = await checks.probe_dart(SECRET, client=client)
    assert got.status == "ok" and "42" in got.detail

    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json={"status": "013", "message": "no data"}))) as client:
        assert (await checks.probe_dart(SECRET, client=client)).status == "ok"  # 今天还没有公告：key 照样可用

    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json={"status": "010", "message": f"unregistered {SECRET}"}))) as client:
        bad = await checks.probe_dart(SECRET, client=client)
    assert bad.status == "bad" and "key 不能用" in bad.detail and SECRET not in bad.detail
