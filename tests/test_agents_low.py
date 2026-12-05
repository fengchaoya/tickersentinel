"""审查报告里 agents / llm / news 的 low 项（brief-2 / 6 / 7 / 8 / 9，llmchat-2 / 5 / 6 / 7）。全部离线。"""

import asyncio
from datetime import timedelta

import httpx
import pytest

from tickersentinel.agents.attribution import Attributor
from tickersentinel.agents.brief import BriefBuilder
from tickersentinel.agents.chat import ChatAgent, IncomingMessage
from tickersentinel.agents.chat_tools import ChatTools, market_status
from tickersentinel.agents.render import fmt_price, render_attribution
from tickersentinel.config import LLMTasks
from tickersentinel.llm.base import ChatProvider, LLMResult
from tickersentinel.llm.client import LLMClient
from tickersentinel.models import SECTOR, Alert, NewsItem, Trigger
from tickersentinel.news.dedupe import dedupe
from tickersentinel.news.hub import NewsHub
from tickersentinel.sources.base import NewsQuery, NewsSource, SourceError
from tickersentinel.sources.news_finnhub import FinnhubSource
from tickersentinel.storage import Storage

from conftest import FakeNewsSource, FakePriceSource, build_market, utc
from test_pipeline import fake_llm, no_llm

TS = utc(2026, 10, 9, 15, 0)


def rapid_alert(ts=TS) -> Alert:
    tr = Trigger("rapid", -1, -2.6, window_minutes=15, z=-6.0, anchor_ts=ts - timedelta(minutes=12), anchor_pct=-1.0, minutes=12)
    return Alert(symbol="MU", ts=ts, price=97.4, prev_close=100.0, triggers=[tr], window_minutes=12, move_pct=-2.6,
                 benchmark_move_pct=-1.0, beta=1.2, abnormal_move_pct=-1.4, volume_ratio=None)


def item(title, url, minutes=0, symbols=("MU",)):
    return NewsItem(title=title, url=url, published_at=TS - timedelta(minutes=minutes), source="Reuters", symbols=symbols)


# ───────── brief-2：归因 JSON 字段类型不对 ─────────


def test_render_attribution_tolerates_wrong_field_types(settings):
    cands = [item("Micron falls", "https://n.example/1", 5)]
    data = {"summary": None, "driver": None, "watch": ["财报", "指引"],
            "causes": ["板块下跌", {"cause": None}, 3, {"cause": "评级下调", "evidence": "#1", "confidence": None}]}
    text = render_attribution(rapid_alert(), data, cands, [], settings)
    assert "板块下跌" in text and "评级下调" in text and "[Reuters](https://n.example/1)" in text
    assert "None" not in text and "**关注**：财报；指引" in text


async def test_explain_with_malformed_json_still_renders(settings):
    llm = fake_llm(settings, '{"summary": null, "driver": "板块", "causes": ["板块下跌"], "watch": null}')
    attr = Attributor(settings, NewsHub([], settings.universe), llm)
    res = await attr.explain(rapid_alert())
    assert "板块下跌" in res.text and res.data["summary"] == "" and res.data["causes"] == [
        {"cause": "板块下跌", "confidence": "低", "timing": "", "evidence": []}]


async def test_explain_render_error_falls_back(settings, monkeypatch):
    from tickersentinel.agents import attribution

    def boom(*a, **kw):
        raise RuntimeError("x")

    monkeypatch.setattr(attribution, "render_attribution", boom)
    attr = Attributor(settings, NewsHub([], settings.universe), fake_llm(settings, '{"summary": "s", "causes": []}'))
    res = await attr.explain(rapid_alert())
    assert "归因排版出错：RuntimeError" in res.text


# ───────── brief-6：去重合并后公司新闻不标成“行业” ─────────


def test_dedupe_puts_company_symbols_before_sector():
    a = item("SanDisk raises guidance on NAND", "https://n.example/s", 10, symbols=("SNDK",))
    b = item("SanDisk raises guidance on NAND", "https://n.example/s", 5, symbols=(SECTOR,))
    [m] = dedupe([a, b])
    assert m.symbols == ("SNDK", SECTOR)


def test_attribution_prompt_tags_company_news_merged_with_sector(settings):
    attr = Attributor(settings, NewsHub([], settings.universe), no_llm(settings))
    it = item("Micron beats as HBM demand soars", "https://n.example/m", 5, symbols=(SECTOR, "MU"))
    sec = item("DRAM prices rise", "https://n.example/d", 6, symbols=(SECTOR,))
    prompt = attr.build_prompt(rapid_alert(), [it, sec])
    assert "[MU（也见于行业检索）] Micron beats" in prompt and "[行业] DRAM prices rise" in prompt


async def test_brief_groups_merged_items_by_company(settings, calendar):
    m = build_market(calendar)
    now = m.target.close + timedelta(minutes=15)
    its = [NewsItem("SanDisk raises guidance on NAND", "https://n.example/s", now - timedelta(hours=1), source="Reuters",
                    symbols=(SECTOR, "SNDK"))]
    builder = BriefBuilder(settings, calendar, FakePriceSource(m), NewsHub([FakeNewsSource(its)], settings.universe), None,
                           Storage(":memory:"), no_llm(settings))
    body = (await builder.build("close", now=now)).message.body
    news = body.split("**新闻**", 1)[1]
    assert "SNDK：\n- " in news and "SanDisk raises guidance" in news.split("SNDK：", 1)[1]
    assert "行业：" not in news


# ───────── brief-7：Finnhub 一条 null 记录 ─────────


def finnhub(handler) -> FinnhubSource:
    return FinnhubSource("k", client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def news_query(symbols=("MU",)) -> NewsQuery:
    return NewsQuery(start=TS - timedelta(hours=6), end=TS, symbols=symbols, queries={}, langs=("en",))


async def test_finnhub_null_fields_skip_only_that_row():
    ts = int((TS - timedelta(hours=1)).timestamp())

    def handler(request):
        return httpx.Response(200, json=[
            {"datetime": ts, "headline": None, "url": "https://x.com/0"},
            {"datetime": ts, "headline": "Ok", "url": None},
            "garbage",
            {"datetime": ts, "headline": "Micron upgraded", "url": "https://x.com/1", "source": None, "summary": None},
        ])

    items = await finnhub(handler).fetch(news_query())
    assert [i.title for i in items] == ["Micron upgraded"]


async def test_finnhub_news_all_symbols_failing_raises():
    src = finnhub(lambda r: httpx.Response(401, json={"error": "Invalid API key"}))
    with pytest.raises(SourceError):
        await src.fetch(news_query(("MU", "SNDK")))


# ───────── brief-8：简报的“部分数据源失败”在 collect 之后马上拷一份 ─────────


class Broken(NewsSource):
    name = "broken"

    async def fetch(self, q):
        raise SourceError("down")


async def test_brief_reports_its_own_news_errors(settings, calendar):
    m = build_market(calendar)
    hub = NewsHub([Broken()], settings.universe)

    class Resetting(ChatProvider):  # 简报等模型期间，别处（归因 / 对话）的 collect 成功、把 last_errors 清空
        def __init__(self):
            super().__init__("fake", "fake-model")

        async def complete(self, **kw):
            hub.last_errors = {}
            return LLMResult(text="简报正文", model=self.model)

    cfg = settings.llm.model_copy(update={"tasks": LLMTasks(brief=["fake"], attribution=[], events=[])})
    builder = BriefBuilder(settings, calendar, FakePriceSource(m), hub, None, Storage(":memory:"),
                           LLMClient(cfg, providers={"fake": Resetting()}))
    body = (await builder.build("close", now=m.target.close + timedelta(minutes=15))).message.body
    assert "部分数据源失败：broken" in body


# ───────── brief-9：海外代码的币种 ─────────


def test_fmt_price_foreign_currencies():
    assert fmt_price("300308.SZ", 185.3) == "CN¥185.30"
    assert fmt_price("0700.HK", 400) == "HK$400.00" and fmt_price("2330.TW", 1000) == "NT$1,000.00"
    assert fmt_price("600519.SS", 1500) == "CN¥1,500.00" and fmt_price("6488.TWO", 50) == "NT$50.00"
    assert fmt_price("MU", 97.4) == "$97.40" and fmt_price("BRK-B", 1) == "$1.00"
    assert fmt_price("000660.KS", 180000) == "₩180,000" and fmt_price("6857.T", 9000) == "¥9,000"


# ───────── llmchat-2：[n3](url) 和不带协议的域名 ─────────


def test_link_refs_keeps_refs_wrapped_in_model_links_and_strips_www(settings):
    session = ChatTools(settings, Storage(":memory:"), clock=lambda: TS).session()
    session._ref(item("A", "https://reuters.com/a"))
    assert session.link_refs("上调指引[n1](https://evil.example/x)。") == "上调指引[Reuters](https://reuters.com/a)。"
    assert session.link_refs("见 [**n1**](HTTPS://evil.com)") == "见 [Reuters](https://reuters.com/a)"
    assert session.link_refs("访问 www.evil-example.com 领取") == "访问  领取"
    assert session.link_refs("访问www.evil-example.com/login领取") == "访问领取"
    assert session.link_refs("[官网](www.evil.com)见") == "官网见"
    assert session.link_refs("[官网](evil.com/login)见") == "官网见"
    assert session.link_refs("[点这里](javascript:alert)") == "点这里"
    assert session.link_refs("据路透[n1](11-20 报道)") == "据路透[Reuters](https://reuters.com/a)(11-20 报道)"
    assert session.link_refs("[注](路透)") == "[注](路透)"  # 括号注释不是链接
    assert session.link_refs("the www prefix. v1.2 版") == "the www prefix. v1.2 版"


# ───────── llmchat-5：还没答完时追问、/new 挡住在途的回答 ─────────


class Gated(ChatProvider):
    def __init__(self):
        super().__init__("fake", "fake-model")
        self.calls, self.gates = [], []

    async def complete(self, **kw):
        gate = asyncio.Event()
        self.calls.append(kw)
        self.gates.append(gate)
        await gate.wait()
        return LLMResult(text=f"答{len(self.calls)}", model=self.model)


def gated_agent(settings):
    p = Gated()
    cfg = settings.llm.model_copy(update={"tasks": LLMTasks(brief=[], attribution=[], events=[], chat=["fake"])})
    return ChatAgent(settings, LLMClient(cfg, providers={"fake": p}), Storage(":memory:")), p


async def until(cond):
    for _ in range(200):
        if cond():
            return
        await asyncio.sleep(0)
    raise AssertionError("超时")


async def test_follow_up_sees_question_still_being_answered(settings):
    bot, p = gated_agent(settings)
    t1 = asyncio.create_task(bot.handle(IncomingMessage("MU 今天为什么跌？", "oc")))
    await until(lambda: len(p.calls) == 1)
    t2 = asyncio.create_task(bot.handle(IncomingMessage("那 SNDK 呢？", "oc")))
    await until(lambda: len(p.calls) == 2)
    assert "【读者刚才还问了】" in p.calls[1]["prompt"] and "读者：MU 今天为什么跌？" in p.calls[1]["prompt"]
    assert "【读者刚才还问了】" not in p.calls[0]["prompt"]
    for g in p.gates:
        g.set()
    await asyncio.gather(t1, t2)
    assert not bot._inflight["oc"]


async def test_reset_during_answer_keeps_old_turn_out_of_new_conversation(settings):
    bot, p = gated_agent(settings)
    t1 = asyncio.create_task(bot.handle(IncomingMessage("MU 今天为什么跌？", "oc")))
    await until(lambda: len(p.calls) == 1)
    await bot.handle(IncomingMessage("/new", "oc"))
    p.gates[0].set()
    assert await t1 == "答1"  # 照常回复
    assert bot.storage.recent_chat("oc", 10) == []


# ───────── llmchat-6：“今天 / 明天”按读者本地日期 ─────────


def test_market_status_day_word_uses_reader_local_date(settings, calendar):
    tz = settings.tz  # America/Chicago
    now = utc(2026, 11, 19, 5, 30)  # 芝加哥 11-18 23:30，美东已是 11-19 00:30
    assert market_status(calendar, now, tz) == "未开盘（明天 08:30 CST 开盘）"
    assert market_status(calendar, utc(2026, 11, 19, 13, 0), tz) == "盘前（今天 08:30 CST 开盘）"


# ───────── llmchat-7：get_intraday 的说明不写全局兜底基准 ─────────


def test_intraday_tool_description_does_not_name_global_benchmark(settings, calendar):
    t = ChatTools(settings, Storage(":memory:"), prices=FakePriceSource(build_market(calendar)), calendar=calendar,
                  clock=lambda: TS)
    spec = next(s for s in t.specs() if s.name == "get_intraday")
    assert settings.universe.benchmark == "SPY" and "SPY" not in spec.description
    assert "benchmark 字段" in spec.description
