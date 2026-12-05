"""首尔主上市股票当持仓（000660.KS）、它的美国 ADR（SKHY）只盯盘：事件 / 公告 / 新闻归到持仓名下、夜间篮子不重复、
对话工具、简报、提示词。默认夹具（SKHY 持仓）的行为不变。全部离线。"""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from tickersentinel.agents.brief import BriefBuilder
from tickersentinel.agents.chat_tools import ChatTools
from tickersentinel.events.hub import EventHub
from tickersentinel.jobs.monitor import build_groups
from tickersentinel.llm.client import LLMClient
from tickersentinel.llm.prompts import holdings_text
from tickersentinel.models import Event, NewsItem, Quote, earnings_key
from tickersentinel.news.hub import NewsHub
from tickersentinel.sources.base import EventSource, PriceSource
from tickersentinel.storage import Storage
from tickersentinel.timeutil import UTC

from conftest import FakeNewsSource
from test_korea_segments import korea_holding

KST = ZoneInfo("Asia/Seoul")


def kst(d: date, hh: int, mm: int = 0) -> datetime:
    return datetime.combine(d, time(hh, mm), tzinfo=KST).astimezone(UTC)


def test_default_fixture_unchanged(settings):
    u = settings.universe
    assert u.underlying_map == {"000660.KS": "SKHY"}
    assert u.filing_symbols == ["MU", "SNDK", "SKHY"]
    assert "night:memory:XKRX" in u.night_baskets
    assert u.adr_of("SKHY") is None and u.aliases_of("SKHY") == ["000660.KS"]


def test_mapping_flips_when_primary_listing_is_held(settings):
    u = korea_holding(settings).universe
    assert u.symbols == ["MU", "SNDK", "000660.KS"]
    assert u.underlying_map == {"SKHY": "000660.KS"}  # ADR 的事件 / 公告归到首尔持仓
    assert u.adr_of("000660.KS").symbol == "SKHY"
    assert "SKHY" in u.filing_symbols and "SKHY" in u.event_symbols
    # 000660.KS 本身是持仓：不再当夜间信号进篮子；三星只剩一只，单独当夜间信号
    assert not any(k.endswith(":XKRX") for k in u.night_baskets)
    sam = u.find("005930.KS")
    assert sam is not None and not sam.holding and sam.monitor
    assert sam.related_to == ["MU", "SNDK"]  # 和首尔持仓同时交易，谈不上它的“夜间信号”
    assert u.benchmark_for("000660.KS") is None and "005930.KS" in u.peers_for("000660.KS")
    monitored = [i.symbol for i in u.monitored]
    assert monitored.count("000660.KS") == 1 and "SKHY" in monitored
    rules = settings.rules_for("005930.KS")
    assert rules.rules != ["idio"]  # 不是篮子成分：全部规则照跑


def test_groups_with_korean_holding(settings, calendar):
    korea_holding(settings)
    groups = {g.key: g for g in build_groups(settings, calendar)}
    assert set(groups["XKRX"].symbols) == {"000660.KS", "005930.KS"}
    assert "SKHY" in groups["us"].symbols
    assert groups["XKRX"].benchmarks["000660.KS"] is None
    assert groups["XKRX"].peers["000660.KS"] == ["005930.KS"]


class OneShot(EventSource):
    def __init__(self, name, events):
        self.name = name
        self.events = events

    async def collect(self, symbols, start, end):
        return [e for e in self.events if e.symbol in symbols]


async def test_adr_events_map_to_korean_holding(settings, tmp_path):
    korea_holding(settings)
    day = date(2026, 11, 20)
    skhy = Event(kind="earnings", symbol="SKHY", day=day, title="SK海力士 业绩", key=earnings_key("SKHY", day),
                 confirmed=True, source="sec_6k")
    krx = Event(kind="earnings", symbol="000660.KS", day=day, title="SK海力士 业绩", key=earnings_key("000660.KS", day),
                source="yfinance")
    form144 = Event(kind="insider_sale", symbol="SKHY", day=day, title="拟减持", key="insider_sale:SKHY:0001",
                    source="sec_144")
    hub = EventHub(settings, [OneShot("sec_6k", [skhy]), OneShot("yfinance", [krx]), OneShot("sec_144", [form144])],
                   Storage(":memory:"))
    res = await hub.refresh(now=kst(date(2026, 11, 7), 12))
    by_kind = {e.kind: e for e in res.events}
    assert by_kind["earnings"].symbol == "000660.KS" and by_kind["earnings"].source == "sec_6k"  # 两条并成一条，取更可靠的
    assert len([e for e in res.events if e.kind == "earnings"]) == 1
    assert by_kind["insider_sale"].symbol == "000660.KS" and by_kind["insider_sale"].key == "insider_sale:000660.KS:0001"
    assert hub.in_scope(by_kind["insider_sale"])


async def test_news_for_korean_holding_includes_adr_filings(settings):
    korea_holding(settings)
    now = kst(date(2026, 11, 6), 12)
    items = [NewsItem("SK hynix 6-K", "https://sec.example/1", now - timedelta(hours=1), provider="sec_edgar",
                      symbols=("SKHY",), kind="filing"),
             NewsItem("SK하이닉스 급락", "https://news.example/2", now - timedelta(hours=2), symbols=("000660.KS",))]
    src = FakeNewsSource(items)
    hub = NewsHub([src], settings.universe)
    got = await hub.collect(["000660.KS"], now - timedelta(hours=6), now, include_sector=False)
    q = src.queries[0]
    assert q.symbols == ("000660.KS", "SKHY") and q.queries["SKHY"] == {}
    assert q.queries["000660.KS"]  # 持仓自己的检索词
    assert {it.symbols for it in got} == {("000660.KS",)}  # ADR 的公告记在持仓名下


async def test_adr_holding_query_carries_the_seoul_listing(settings):
    """持仓是 ADR（SKHY）、首尔主上市写在 underlying：带上 000660.KS（DART 公告只认首尔代码），它不另做关键词检索，
    条目归回 SKHY。"""
    now = kst(date(2026, 11, 6), 12)
    src = FakeNewsSource([NewsItem("SK하이닉스 공시", "https://dart.example/1", now - timedelta(minutes=30),
                                   symbols=("000660.KS",), kind="filing")])
    got = await NewsHub([src], settings.universe).collect(["SKHY"], now - timedelta(hours=1), now, include_sector=False)
    q = src.queries[0]
    assert q.symbols == ("SKHY", "000660.KS") and q.queries["000660.KS"] == {}
    assert [it.symbols for it in got] == [("SKHY",)]


class KrwPrices(PriceSource):
    name = "krw"

    def __init__(self, bars, daily, quotes=None):
        self.bars, self.daily, self.quotes = bars, daily, quotes or {}

    async def intraday_bars(self, symbols, start, end=None, *, prepost=False):
        return {s: df[(df.index >= start) & ((df.index < end) if end else True)] for s in symbols
                if (df := self.bars.get(s)) is not None}

    async def daily_bars(self, symbols, lookback_days):
        return {s: self.daily[s] for s in symbols if s in self.daily}

    async def latest_quotes(self, symbols):
        return {s: q for s, q in self.quotes.items() if s in symbols}


def seoul_day_bars(day: date, start_px: float, end_px: float) -> pd.DataFrame:
    idx = pd.date_range(kst(day, 9), kst(day, 15, 29), freq="1min")
    return pd.DataFrame({"close": np.linspace(start_px, end_px, len(idx)), "volume": 100.0}, index=idx)


async def test_chat_tools_resolve_intraday_and_news_for_korean_holding(settings, calendar):
    korea_holding(settings)
    day = date(2026, 11, 6)
    bars = {"000660.KS": seoul_day_bars(day, 1_150_000, 1_132_000), "005930.KS": seoul_day_bars(day, 100_000, 98_000)}
    daily = {s: pd.DataFrame({"close": [1_264_000.0 if s == "000660.KS" else 100_000.0, df["close"].iloc[-1]]},
                             index=pd.DatetimeIndex([pd.Timestamp(date(2026, 11, 5)), pd.Timestamp(day)]))
             for s, df in bars.items()}
    news_src = FakeNewsSource([])
    t = ChatTools(settings, Storage(":memory:"), prices=KrwPrices(bars, daily), calendar=calendar,
                  news=NewsHub([news_src], settings.universe), clock=lambda: kst(day, 18))
    assert t.resolve("海力士") == "000660.KS"  # 持仓优先，不是只盯盘的 ADR
    assert t.resolve("SKHY") == "SKHY"
    out = await t.session().execute("get_intraday", {"symbol": "000660.KS", "minutes": 30})
    assert not out.is_error, out.content
    assert '"exchange":"XKRX"' in out.content and '"prev_close":1264000' in out.content
    assert '"price":1132000' in out.content and '"vs_prev_close_pct":-10.44' in out.content
    assert "005930.KS" in out.content
    # 问 ADR 的新闻：归到持仓，走 NewsHub（带上 ADR 的公告）
    await t.session().execute("search_news", {"query": "SKHY"})
    assert news_src.queries[-1].symbols == ("000660.KS", "SKHY")


async def test_premarket_brief_line_for_korean_holding(settings, calendar):
    korea_holding(settings)
    q = {"000660.KS": Quote("000660.KS", 1_132_000, 1_264_000, session="closed", day=date(2026, 11, 6)),
         "SKHY": Quote("SKHY", 120.0, 125.0, session="closed", day=date(2026, 11, 5)),
         "KRW=X": Quote("KRW=X", 1450.0, 1440.0, session="closed", day=date(2026, 11, 6))}
    builder = BriefBuilder(settings, calendar, KrwPrices({}, {}, q), NewsHub([], settings.universe), None,
                           Storage(":memory:"), LLMClient(settings.llm, providers={}))
    lines = await builder._premarket_snapshot(datetime(2026, 11, 6, 12, 30, tzinfo=UTC))
    line = next(x for x in lines if x.startswith("- 000660.KS"))
    assert "首尔 11-06 收 ₩1,132,000（-10.4%）" in line
    assert "SKHY 昨收 $120.00" in line and "ADR 溢价" in line


def test_prompt_mentions_watch_only_adr(settings):
    korea_holding(settings)
    text = holdings_text(settings)
    assert "SK海力士（000660.KS，美国 ADR SKHY（10 份 = 1 股，只盯盘、不持有））" in text
