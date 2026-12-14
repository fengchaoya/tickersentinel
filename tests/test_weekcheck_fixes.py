"""一周实盘核查（2026-12-05）发现的四个 bug：简报截掉公告、东京开盘误报连续失败、首尔收盘竞价延长时被丢、高考日的首尔时段。全部离线。"""

import json
from datetime import date, datetime, time, timedelta
from pathlib import Path

import httpx

from tickersentinel.agents.brief import BriefBuilder
from tickersentinel.detect.clock import ExchangeClock
from tickersentinel.jobs.monitor import NO_BARS_GRACE, MonitorGroup, no_bars_grace
from tickersentinel.market_calendar import MarketCalendar
from tickersentinel.models import SECTOR, NewsItem
from tickersentinel.news.hub import NewsHub
from tickersentinel.sources.prices_naver_kr import KST, NaverKrPriceSource, auction_close
from tickersentinel.storage import Storage
from tickersentinel.timeutil import UTC

from conftest import FakePriceSource, build_market
from test_pipeline import no_llm

NOW = datetime(2026, 12, 3, 13, 0, tzinfo=UTC)


# ───────── 简报：公告不参与截断，新闻按标的轮流取 ─────────

def news(sym, minutes, i, kind="news"):
    return NewsItem(f"{sym} {kind} {i}", f"https://n.example/{sym}/{kind}/{i}", NOW - timedelta(minutes=minutes),
                    source="X", symbols=(sym,), kind=kind)


def test_brief_keeps_filings_and_older_news_of_quiet_symbols(settings, calendar):
    m = build_market(calendar)
    builder = BriefBuilder(settings, calendar, FakePriceSource(m), NewsHub([], settings.universe), None,
                           Storage(":memory:"), no_llm(settings))
    limit = settings.llm.brief_max_items
    cap = settings.briefs.max_news_per_symbol
    # 最近 3 小时里一大堆关联公司 / 行业新闻；持仓 SNDK 的新闻和两条公告都在更早的时候
    busy = [news(f"R{k}", j, f"{k}-{j}") for k in range(8) for j in range(1, 30, 3)]
    busy += [news(SECTOR, j, j) for j in range(1, 60, 2)]
    quiet = [news("SNDK", 400 + j, j) for j in range(3)]
    filings = [news("MU", 900, 1, "filing"), news("SNDK", 950, 2, "filing")]
    out = builder._select([*busy, *quiet, *filings])
    assert all(f in out for f in filings)  # 原来按时间截到 40 条，比第 40 条新闻更早的公告全被截掉
    assert all(q in out for q in quiet)  # 持仓先轮
    got_news = [x for x in out if x.kind == "news"]
    assert len(got_news) == limit
    per = {}
    for x in got_news:
        per[x.symbols[0]] = per.get(x.symbols[0], 0) + 1
    assert max(per.values()) <= cap and len(per) == 10  # 8 家关联公司 + 行业 + SNDK 都有份
    assert out == sorted(out, key=lambda x: x.published_at, reverse=True)


def test_brief_select_without_overflow_keeps_everything(settings, calendar):
    m = build_market(calendar)
    builder = BriefBuilder(settings, calendar, FakePriceSource(m), NewsHub([], settings.universe), None,
                           Storage(":memory:"), no_llm(settings))
    items = [news("MU", 10 * j, j) for j in range(12)] + [news("MU", 5, 0, "filing")]
    out = builder._select(items)
    assert len(out) == settings.briefs.max_news_per_symbol + 1  # 每个标的的上限照旧，公告不占名额


# ───────── 段开始没有 K 线的宽限要加上行情延迟 ─────────

def test_no_bars_grace_includes_feed_delay(settings):
    def g(key):
        return MonitorGroup(key, None, [])  # type: ignore[arg-type]

    assert no_bars_grace(settings, g("us")) == NO_BARS_GRACE
    assert no_bars_grace(settings, g("utc")) == NO_BARS_GRACE
    # Yahoo 的东京第一根 K 线开盘后约 20 分钟才有：原来 15 分钟宽限一过就算失败，每天开盘推一条“连续失败 5 次”
    assert no_bars_grace(settings, g("XTKS")) > timedelta(minutes=20)
    assert no_bars_grace(settings, g("cme")) > NO_BARS_GRACE
    settings.sources.prices.korea = "yfinance"
    assert no_bars_grace(settings, g("XKRX")) > timedelta(minutes=20)
    settings.sources.prices.korea = "naver"  # Naver 是实时的
    assert no_bars_grace(settings, g("XKRX")) == NO_BARS_GRACE


# ───────── 首尔收盘竞价延长（2026-11-30 标在 15:32） ─────────

FIX = Path(__file__).parent / "fixtures" / "naver"


def kst(day: str, hm: str) -> datetime:
    return datetime.fromisoformat(f"{day}T{hm}").replace(tzinfo=KST).astimezone(UTC)


def windowed_source(seen: list) -> NaverKrPriceSource:
    """按请求的 [startDateTime, endDateTime] 截取 11-30 的真实 KRX 响应（15:00–15:59：15:32 的竞价、15:40 起 KRX 自己的盘后）。"""
    payload = json.loads((FIX / "minute_krx_000660_20261130.json").read_text(encoding="utf-8"))

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        lo, hi = req.url.params["startDateTime"], req.url.params["endDateTime"]
        rows = [r for r in payload["result"]["priceInfos"] if lo <= r["localDateTime"] <= hi]
        return httpx.Response(200, json={**payload, "result": {**payload["result"], "priceInfos": rows}})

    return NaverKrPriceSource(client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


async def test_late_closing_auction_is_kept():
    seen: list = []
    src = windowed_source(seen)
    close = kst("2026-11-30", "15:30")
    # 实盘等竞价结果的请求只到收盘后 1 分钟（_tail_pass / _settle_refs / prepare_context）：KRX 要多取到 15:40
    bars = await src.intraday_bars(["000660.KS"], kst("2026-11-30", "15:00"), close + timedelta(minutes=1))
    df = bars["000660.KS"]
    assert seen[0].url.params["endDateTime"] == "20261130154000"
    last = close - timedelta(minutes=1)
    assert df.index[-1] == last and df.loc[last, "close"] == 1237000 and df.loc[last, "volume"] == 2288528
    assert auction_close(df, close) == 1237000  # 原来只认 15:30 那根：这天竞价那根丢了，盘后参照价错了 3%
    # 15:40 起是 KRX 自己的盘后，不算正规时段
    bars = await src.intraday_bars(["000660.KS"], kst("2026-11-30", "15:00"), kst("2026-11-30", "16:00"))
    assert bars["000660.KS"].index[-1] == last


# ───────── 首尔高考日（수능）：KRX 10:00–16:30，NXT 盘前不开 ─────────

def test_suneung_day_session_and_segments():
    cal = MarketCalendar("XKRX")
    s = cal.session(date(2026, 11, 19))
    assert s.open == datetime.combine(s.day, time(10, 0), tzinfo=KST).astimezone(UTC)
    assert s.close == datetime.combine(s.day, time(16, 30), tzinfo=KST).astimezone(UTC)
    assert cal.special_hours(date(2026, 11, 19)) and not cal.special_hours(date(2026, 11, 20))
    clock = ExchangeClock("XKRX", extended=True)
    segs = clock.segments_on(date(2026, 11, 19))
    assert [g.kind for g in segs] == ["exchange", "post"]  # 没有盘前段
    assert segs[1].open == s.close and segs[1].close == datetime.combine(s.day, time(20, 0), tzinfo=KST).astimezone(UTC)
    assert clock.segment_at(s.open - timedelta(minutes=30)) is None
    # 第二天照常
    nxt = clock.segments_on(date(2026, 11, 20))
    assert [g.kind for g in nxt] == ["pre", "exchange", "post"]
    assert nxt[1].open == datetime.combine(date(2026, 11, 20), time(9, 0), tzinfo=KST).astimezone(UTC)
    assert ExchangeClock("XKRX").segment_at(s.close - timedelta(minutes=5)).close == s.close  # 16:25 仍在正规时段
