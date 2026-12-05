"""归因与简报的细节（审查 brief-1 / 3 / 4 / 5）：候选新闻按起点和检测时刻挑、缺参照价、当天还没发布的日程、
盘前简报里同业的口径。全部离线（假模型、假行情、假事件日历）。"""

from dataclasses import replace
from datetime import date, datetime, timedelta

import pytest

from tickersentinel.agents.attribution import Attributor
from tickersentinel.agents.brief import BriefBuilder
from tickersentinel.agents.render import render_attribution_fallback
from tickersentinel.llm.client import LLMClient
from tickersentinel.models import Alert, Event, NewsItem, Quote, Trigger, earnings_key
from tickersentinel.news.hub import NewsHub
from tickersentinel.sources.base import PriceSource
from tickersentinel.storage import Storage

from conftest import utc
from test_pipeline import fake_llm


def attributor(settings, *, events=None, llm=None) -> Attributor:
    return Attributor(settings, NewsHub([], settings.universe), llm or LLMClient(settings.llm, providers={}), events=events)


# ───────── brief-3：取不到参照价时，提示词照常构造；程序错误不说成“大模型调用失败” ─────────


def no_ref_alert(ts: datetime) -> Alert:
    """段开始时日线取数失败：没有 prev_close，急涨急跌照常触发，起点有时刻、没有“较昨收 x%”。"""
    tr = Trigger("rapid", -1, -2.6, window_minutes=15, z=-6.0, anchor_ts=ts - timedelta(minutes=12), anchor_pct=None, minutes=12)
    return Alert(symbol="MU", ts=ts, price=97.4, prev_close=None, triggers=[tr], window_minutes=12, move_pct=-2.6,
                 benchmark_move_pct=None, beta=None, abnormal_move_pct=None, volume_ratio=None)


async def test_prompt_without_prev_close_reaches_model(settings):
    ts = utc(2026, 10, 9, 15, 0)
    alert = no_ref_alert(ts)
    prompt = attributor(settings).build_prompt(alert, [])
    line = next(ln for ln in prompt.splitlines() if ln.startswith("- 这波涨跌的起点"))
    assert "日内高点" in line and "较昨收" not in line and "None" not in line
    llm = fake_llm(settings, '{"summary": "板块回落", "driver": "板块", "causes": []}')
    res = await attributor(settings, llm=llm).explain(alert)
    assert res.data is not None and "大模型调用失败" not in res.text
    assert llm.providers["fake"].calls  # 模型确实被调用了


async def test_prompt_bug_is_not_reported_as_model_failure(settings, monkeypatch, caplog):
    llm = fake_llm(settings, "{}")
    attr = attributor(settings, llm=llm)

    def boom(*a, **kw):
        raise TypeError("bad format")

    monkeypatch.setattr(attr, "build_prompt", boom)
    res = await attr.explain(no_ref_alert(utc(2026, 10, 9, 15, 0)))
    assert "归因程序出错：TypeError" in res.text and "大模型调用失败" not in res.text
    assert not llm.providers["fake"].calls
    assert any("构造归因提示词出错" in r.getMessage() for r in caplog.records)


# ───────── brief-4：当天还没到时段的日程不算“已发生” ─────────


class FixedEvents:
    def __init__(self, events):
        self.events = events

    def upcoming(self, start: date, end: date):
        return [e for e in self.events if start <= e.day <= end]


def earnings(symbol: str, day: date, hint: str) -> Event:
    return Event(kind="earnings", symbol=symbol, day=day, title=f"{symbol} 财报", key=earnings_key(symbol, day),
                 time_hint=hint, source="yfinance")


def rapid_alert(ts: datetime) -> Alert:
    tr = Trigger("rapid", -1, -2.4, window_minutes=5, z=-7.0)
    return Alert(symbol="MU", ts=ts, price=97.6, prev_close=100.0, triggers=[tr], window_minutes=5, move_pct=-2.4,
                 benchmark_move_pct=-1.5, beta=1.3, abnormal_move_pct=-0.45, volume_ratio=None)


def test_same_day_after_close_earnings_is_ahead_during_the_session(settings):
    day = date(2026, 11, 19)
    evs = [earnings("NVDA", day, "盘后"), earnings("AMD", day, "盘前"), earnings("AVGO", day - timedelta(days=1), "盘后"),
           earnings("TSM", day, "")]
    attr = attributor(settings, events=FixedEvents(evs))
    titles = lambda xs: sorted(e.title for e in xs)  # noqa: E731
    # 盘中 10:30 ET：当天盘后的英伟达还没发布；当天盘前的 AMD、前一天盘后的博通已经发布；没写时段的按已发生
    before, ahead = attr.nearby_events(rapid_alert(utc(2026, 11, 19, 15, 30)))
    assert titles(before) == ["AMD 财报", "AVGO 财报", "TSM 财报"] and titles(ahead) == ["NVDA 财报"]
    assert "[NVDA] NVDA 财报" in attr.build_prompt(rapid_alert(utc(2026, 11, 19, 15, 30)), []).split("【接下来 24 小时的日程】")[1]
    # 夜盘 01:00 ET：当天盘前的 AMD 也还没发布
    before, ahead = attr.nearby_events(rapid_alert(utc(2026, 11, 19, 6, 0)))
    assert titles(before) == ["AVGO 财报", "TSM 财报"] and titles(ahead) == ["AMD 财报", "NVDA 财报"]
    # 盘后 16:30 ET：当天盘后的也算已发生
    before, ahead = attr.nearby_events(rapid_alert(utc(2026, 11, 19, 21, 30)))
    assert titles(before) == ["AMD 财报", "AVGO 财报", "NVDA 财报", "TSM 财报"] and ahead == []


# ───────── brief-1：候选新闻也按这波涨跌的起点挑 ─────────


def gap_alert(ts: datetime) -> Alert:
    """开盘跳空、较昨收涨超 8%（从参照价算的全天累计，没有起点）。"""
    tr = Trigger("day", 1, 8.6, level_pct=8.0)
    return Alert(symbol="MU", ts=ts, price=108.6, prev_close=100.0, triggers=[tr], window_minutes=None, move_pct=8.6,
                 benchmark_move_pct=2.0, beta=1.3, abnormal_move_pct=6.0, volume_ratio=None)


def recaps(ts: datetime, n: int) -> list[NewsItem]:
    return [NewsItem(f"Micron stock soars premarket #{i}", f"https://news.example/{i}", ts - timedelta(minutes=10 * i),
                     source="Example", provider="fake", symbols=("MU",)) for i in range(n)]


def test_overnight_gap_keeps_the_after_close_filing(settings):
    ts = utc(2026, 10, 9, 13, 40)  # 08:40 CT = 09:40 ET 检测到
    filing = NewsItem("Micron 8-K: Results of Operations", "https://www.sec.gov/x", ts - timedelta(hours=17, minutes=35),
                      source="SEC EDGAR", provider="sec_edgar", symbols=("MU",), kind="filing")
    items = [filing, *recaps(ts, 30)]
    attr = attributor(settings)
    start, _ = attr.window(gap_alert(ts), now=ts)
    assert start <= filing.published_at  # 在新闻窗口里
    picked = attr.select_candidates(gap_alert(ts), items)
    assert len(picked) == settings.attribution.max_candidates and filing in picked
    assert picked == sorted(picked, key=lambda x: x.published_at)  # 仍按时间编号
    assert recaps(ts, 1)[0].url in {x.url for x in picked}  # 离检测最近的照样保留
    # 降级版只列 6 条，也要包含那份公告
    text = render_attribution_fallback(gap_alert(ts), picked, settings, "未配置大模型")
    assert "Micron 8-K" in text and "Micron stock soars premarket #0" in text


def test_rapid_alert_keeps_news_near_the_start(settings):
    ts = utc(2026, 10, 9, 16, 0)
    start = ts - timedelta(minutes=50)
    tr = Trigger("rapid", -1, -4.0, window_minutes=60, z=-6.0, anchor_ts=start, anchor_pct=1.0, minutes=50)
    alert = Alert(symbol="MU", ts=ts, price=97.0, prev_close=100.0, triggers=[tr], window_minutes=50, move_pct=-4.0,
                  benchmark_move_pct=-1.0, beta=1.3, abnormal_move_pct=-2.7, volume_ratio=None)
    cause = NewsItem("Micron cuts guidance", "https://news.example/cause", start - timedelta(minutes=3),
                     source="Example", provider="fake", symbols=("MU",))
    # 检测前后挤满了 40 条复述（检测前 0–19 分钟、检测后 0–14 分钟）
    noise = [NewsItem(f"Micron shares drop #{i}", f"https://news.example/n{i}", ts + timedelta(minutes=(i % 34) - 19),
                      source="Example", provider="fake", symbols=("MU",)) for i in range(40)]
    picked = attributor(settings).select_candidates(alert, [*noise, cause])
    assert cause in picked


def test_merged_alerts_keep_each_ones_origin(settings):
    ts = utc(2026, 10, 9, 13, 40)
    lead = rapid_alert(ts)
    other = replace(gap_alert(ts), symbol="SNDK")
    old = NewsItem("SanDisk 8-K", "https://www.sec.gov/s", ts - timedelta(hours=17, minutes=50), source="SEC EDGAR",
                   provider="sec_edgar", symbols=("SNDK",), kind="filing")
    picked = attributor(settings).select_candidates(lead, [old, *recaps(ts, 30)], [other])
    assert old in picked


# ───────── brief-5：盘前简报里同业的盘前涨跌不写成“最近收盘” ─────────


class QuotesOnly(PriceSource):
    name = "quotes"

    def __init__(self, quotes):
        self.quotes = quotes

    async def intraday_bars(self, symbols, start, end=None, *, prepost=False):  # pragma: no cover
        return {}

    async def daily_bars(self, symbols, lookback_days):  # pragma: no cover
        return {}

    async def latest_quotes(self, symbols):
        out = {}
        for s in symbols:
            if s in self.quotes:
                out[s] = self.quotes[s]
            elif s.endswith((".KS", ".KQ", ".T")) or "=" in s:  # 海外：只有最近一个交易日的日线
                out[s] = Quote(s, 102.0, 100.0, session="closed", day=date(2026, 11, 19))
            else:  # 美股：有盘前成交，较昨收
                out[s] = Quote(s, 105.0, 100.0, session="pre")
        return out


async def test_premarket_snapshot_labels_peer_sessions(settings, calendar):
    builder = BriefBuilder(settings, calendar, QuotesOnly({}), NewsHub([], settings.universe), None, Storage(":memory:"),
                           LLMClient(settings.llm, providers={}))
    lines = await builder._premarket_snapshot(utc(2026, 11, 20, 13, 30))  # 07:30 CT = 08:30 ET
    text = "\n".join(lines)
    peer_lines = [ln for ln in lines if "同业" in ln]
    assert peer_lines, text
    pre = [ln for ln in peer_lines if "同业盘前（较昨收）" in ln]
    close = [ln for ln in peer_lines if "同业最近收盘" in ln]
    assert pre and all("+5.0%" in ln and "+2.0%" not in ln for ln in pre), text
    assert all("+5.0%" not in ln for ln in close), text  # 盘前的 +5% 不能写成最近收盘
    for ln in lines:
        if "成分" in ln:
            assert "最近一个交易日" not in ln or "+5.0%" not in ln, text


@pytest.mark.parametrize("session,tag", [("pre", "成分盘前（较昨收）平均 +5.0%"), ("closed", "成分最近收盘平均 +5.0%")])
async def test_premarket_snapshot_basket_label(settings, calendar, session, tag):
    from tickersentinel.config import BASKET_PREFIX

    u = settings.universe
    bench = next((b for _, b, _ in BriefBuilder(settings, calendar, QuotesOnly({}), NewsHub([], u), None,
                                                Storage(":memory:"), LLMClient(settings.llm, providers={}))._sector_rows()
                  if b and b.startswith(BASKET_PREFIX)), None)
    if bench is None:
        th = u.theme_of(u.symbols[0])
        th.benchmark = "basket"
        bench = u.benchmark_for(u.symbols[0])
    assert bench and bench.startswith(BASKET_PREFIX)
    q = {m: Quote(m, 105.0, 100.0, session=session, day=date(2026, 11, 19) if session == "closed" else None)
         for m in u.basket_members(bench)}
    builder = BriefBuilder(settings, calendar, QuotesOnly(q), NewsHub([], u), None, Storage(":memory:"),
                           LLMClient(settings.llm, providers={}))
    lines = await builder._premarket_snapshot(utc(2026, 11, 20, 13, 30))
    line = next(ln for ln in lines if ln.startswith("- 板块") and "成分" in ln)
    assert tag in line and "最近一个交易日" not in line


# ───────── 2026-11-22 第四轮审查 detect-2：留一法篮子要进简报 ─────────


@pytest.mark.parametrize("peers", [("SNDK", "WDC", "SKHY"), ("MU", "SNDK", "WDC", "SKHY")])
async def test_close_brief_uses_leave_one_out_baskets(settings, calendar, peers):
    """持仓本身也是同业时它的基准是 basket:<主题>:-<代码>：收盘简报要把这个篮子算出来（否则拆分消失），
    主题那一行用整个主题的篮子，不写成第一只持仓的“不含 X”。"""
    from conftest import FakePriceSource, build_market, isolate

    isolate(settings, ("MU", "SNDK"))
    u = settings.universe
    th = u.themes["memory"]
    th.benchmark, th.peers = "basket", {p: "" for p in peers}
    assert u.benchmark_for("SNDK") == "basket:memory:-SNDK"
    m = build_market(calendar)
    builder = BriefBuilder(settings, calendar, FakePriceSource(m), NewsHub([], u), None, Storage(":memory:"),
                           LLMClient(settings.llm, providers={}))
    assert [b for _, b, _ in builder._sector_rows()] == ["basket:memory"]
    lines = await builder._close_snapshot(m.target.close + timedelta(minutes=30))
    text = "\n".join(lines)
    for sym in ("MU", "SNDK"):
        line = next(ln for ln in lines if ln.startswith(f"- {sym}："))
        assert "板块贡献" in line and "个股特异" in line, text
    sector = next(ln for ln in lines if ln.startswith("- 板块"))
    assert "不含" not in sector and "存储芯片篮子" in sector, text
    weekly = "\n".join(await builder._weekly_snapshot())
    assert "不含" not in weekly and "存储芯片篮子：本周" in weekly, weekly


# ───────── 第四轮审查 agents-2：盘前简报里今天还没有成交的美股报价 ─────────


async def test_premarket_snapshot_stale_quotes_are_not_labelled_today(settings, calendar):
    """08:30 ET 还没有盘前成交的同业：最新一根是昨天的盘后（较前天收盘），不能写成“盘后（较昨收）”；
    昨天连盘后都没有的（最后一根是昨天的盘中），那一笔约等于昨收。"""
    yesterday_post = utc(2026, 11, 20, 0, 55)  # 11-19 19:55 ET
    yesterday_regular = utc(2026, 11, 19, 20, 59)  # 11-19 15:59 ET
    q = {"WDC": Quote("WDC", 105.2, 100.0, ts=yesterday_post, session="post"),
         "MU": Quote("MU", 110.0, 100.0, ts=yesterday_post, session="post"),
         "SOXX": Quote("SOXX", 101.0, 100.0, ts=yesterday_regular, session="regular")}
    builder = BriefBuilder(settings, calendar, QuotesOnly(q), NewsHub([], settings.universe), None, Storage(":memory:"),
                           LLMClient(settings.llm, providers={}))
    lines = await builder._premarket_snapshot(utc(2026, 11, 20, 13, 30))  # 11-20 08:30 ET
    text = "\n".join(lines)
    assert "盘后（较昨收）" not in text and "盘中（较昨收）" not in text, text
    peer = next(ln for ln in lines if "西部数据" in ln)
    assert "上一交易日盘后（较前一日收盘）" in peer and "+5.2%" in peer, text
    mu = next(ln for ln in lines if ln.startswith("- MU："))
    assert "$100.00" not in mu.split("，")[0], text  # 前天的收盘不是“昨收”
    assert "上一交易日盘后 $110.00（较前一日收盘 +10.0%）" in mu, text
    soxx = next(ln for ln in lines if ln.startswith("- 板块"))
    assert "昨收 $101.00" in soxx and "盘前" not in soxx, text  # 昨天最后一笔盘中成交 ≈ 昨收


async def test_premarket_basket_line_with_stale_member(settings, calendar):
    u = settings.universe
    u.theme_of(u.symbols[0]).benchmark = "basket"
    bench = u.benchmark_for(u.symbols[0])
    members = u.basket_members(bench)
    assert members
    stale = utc(2026, 11, 20, 0, 55)
    q = {m: Quote(m, 105.0, 100.0, ts=stale, session="post") for m in members}
    builder = BriefBuilder(settings, calendar, QuotesOnly(q), NewsHub([], u), None, Storage(":memory:"),
                           LLMClient(settings.llm, providers={}))
    lines = await builder._premarket_snapshot(utc(2026, 11, 20, 13, 30))
    line = next(ln for ln in lines if ln.startswith("- 板块") and "成分" in ln)
    assert "成分上一交易日盘后（较前一日收盘）平均 +5.0%" in line and "（较昨收）" not in line, line


# ───────── 第四轮审查 agents-1：海外代码的时段按当地交易所判断 ─────────


def test_foreign_event_hint_uses_exchange_local_time(settings):
    """铠侠（东京）10-30 盘后（东京收盘之后 = 10-30 02:30 ET 前后）：10:30 ET 的异动时已经发布，算“已发生”；
    10-29 22:00 ET（= 10-30 11:00 JST）时东京还没收盘，算“接下来”。首尔 10-30 盘前：首尔当地 10-30 当天就算已发生。"""
    day = date(2026, 10, 30)
    evs = [earnings("285A.T", day, "盘后"), earnings("000660.KS", day, "盘前"), earnings("NVDA", day, "盘后")]
    attr = attributor(settings, events=FixedEvents(evs))
    titles = lambda xs: sorted(e.title for e in xs)  # noqa: E731
    before, ahead = attr.nearby_events(rapid_alert(utc(2026, 10, 30, 14, 30)))  # 10:30 ET
    assert titles(before) == ["000660.KS 财报", "285A.T 财报"] and titles(ahead) == ["NVDA 财报"]
    before, ahead = attr.nearby_events(rapid_alert(utc(2026, 10, 30, 2, 0)))  # 10-29 22:00 ET = 10-30 11:00 JST / KST
    assert titles(before) == ["000660.KS 财报"] and titles(ahead) == ["285A.T 财报", "NVDA 财报"]
    before, ahead = attr.nearby_events(rapid_alert(utc(2026, 10, 29, 14, 0)))  # 10-29 10:00 ET = 10-29 23:00 KST
    assert before == [] and titles(ahead) == ["000660.KS 财报", "285A.T 财报", "NVDA 财报"]
