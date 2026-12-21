"""解禁（招股书）与指数调整的来源：真实原文截取的夹具 + httpx.MockTransport，不联网。"""

import json
from datetime import date, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path

import httpx
import pytest

from tickersentinel.events.hub import EventHub
from tickersentinel.market_calendar import MarketCalendar
from tickersentinel.models import Event, earnings_key
from tickersentinel.sources.base import EventSource, SourceError
from tickersentinel.sources.events_index import (
    IndexNewsEvents, SPDJIEvents, change_title, english_name, headline_action, parse_spdji_list, parse_spdji_release,
)
from tickersentinel.sources.events_lockup import (
    Batch, LockupEvents, Release, Releases, Row, amount_cn, listing_prospectus, parse_prospectus, parse_when, resolve,
)
from tickersentinel.sources.events_macro import parse_msci_dates, rebalance_events
from tickersentinel.sources.filings_sec_edgar import SecEdgarFilings
from tickersentinel.storage import Storage
from tickersentinel.timeutil import UTC

FIXTURES = Path(__file__).parent / "fixtures" / "lockup"
CAL = MarketCalendar()
NASDAQ100 = r"nasdaq[- ]?100"


def utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def parsed(name: str, filed: str):
    return parse_prospectus((FIXTURES / f"{name}.htm").read_text(), date.fromisoformat(filed))


# ───────────────────────── 招股书解析 ─────────────────────────

def test_ant_table_every_row():
    p = parsed("ant", "2026-11-19")
    assert p.dated == "2026-11-18" and not p.unparsed and len(p.batches) == 23  # 跨了一页，表头重复一次
    assert [b.day for b in p.batches[:5]] == ["2026-11-19", "2026-12-15", "2027-01-05", "2027-01-19", "2027-02-02"]
    assert [b.shares for b in p.batches[:6]] == [315e6, 303e6, 303e6, 353e6, 353e6, 1.7e9]  # 用 A、N 两类的合计列
    annual = p.batches[5]
    assert (annual.period_end, annual.n, annual.sessions) == ("2026-12-31", 2, True)
    assert [(b.n, b.sessions) for b in p.batches[6:11]] == [(13, False), (27, False), (41, False), (55, False), (69, False)]
    q1 = p.batches[11]
    assert (q1.period_end, q1.limit_op, q1.limit_days, q1.limit_after_close, q1.shares) == ("2027-03-31", "earlier", 180, True, 3e9)
    assert (p.batches[-1].period_end, p.batches[-1].limit_days) == ("2027-09-30", 365)
    assert not any(b.conditional for b in p.batches)
    assert len({b.signature for b in p.batches}) == 23


def test_spcx_table_continues_without_header_and_uses_defined_term():
    p = parsed("spcx", "2026-06-12")
    assert len(p.batches) == 17 and not p.unparsed
    first, conditional = p.batches[:2]
    assert (first.period_end, first.n, first.shares, first.conditional) == ("2026-06-30", 2, 911.5e6, False)  # 定义在表后面的正文里
    assert conditional.conditional and conditional.period_end == "2026-06-30" and conditional.shares == 455.8e6
    assert p.batches[9].shares == 797.6e6  # 一格里分两种情况：取大的
    same_day = [b for b in p.batches if b.day == "2027-06-12"]
    assert [b.shares for b in same_day] == [351.9e6, 6.4e9]


def test_cbrs_listing_days_and_split_footer_text():
    p = parsed("cbrs", "2026-05-14")
    assert len(p.batches) == 11  # 页脚被排版拆成 “Table o f Contents”，仍认得出是跨页
    assert (p.batches[0].kind, p.batches[0].n) == ("listing", 1)
    assert p.batches[1].conditional and p.batches[1].n == 2
    assert p.batches[2].period_end == "2026-03-31" and p.batches[2].shares == 30.2e6
    assert p.batches[-1].remaining and amount_cn(p.batches[-1]) == "其余全部锁定股份"


def test_alab_relative_quarters_and_later_of():
    p = parsed("alab", "2024-03-21")
    first, last = p.batches
    assert (first.nth, first.n, first.conditional) == (1, 2, True)
    assert (last.nth, last.limit_op, last.limit_days, last.conditional) == (2, "later", 180, False)


def test_rbrk_unanchorable_row_is_not_guessed():
    p = parsed("rbrk", "2024-04-26")
    assert len(p.unparsed) == 1 and "10-consecutive trading day" in p.unparsed[0]  # 只看股价、没有日期
    only = p.batches[0]
    assert (only.kind, only.n, only.maybe_earlier) == ("days", 180, True)
    assert resolve(only, date(2024, 4, 24), None, CAL) == (date(2024, 10, 21), "开盘", False)


def test_no_table_falls_back_to_length():
    p = parsed("crcl", "2025-06-05")
    assert p.dated == "2025-06-04" and not p.batches  # 封面只印了一个日期
    assert (p.fallback_days, p.fallback_early) == (180, True)
    rule_701 = "<p>entitled to resell such shares beginning 90 days after the date of this prospectus in reliance on Rule 144; lock-up</p>"
    assert parse_prospectus(rule_701).fallback_days is None
    assert parse_prospectus("<p>nothing here</p>", date(2026, 1, 5)).fallback_days is None


def test_later_of_with_unknown_other_half_is_unparsed():
    assert parse_when("The later of (i) the board's decision and (ii) the 180th day after the date of this prospectus", {}) is None


# ───────────────────────── 日期换算 ─────────────────────────

def test_resolve_release_anchors():
    dated = date(2026, 11, 18)
    two = Batch("release", n=2, sessions=True, period_end="2026-12-31")
    assert resolve(two, dated, None, CAL) is None
    assert resolve(two, dated, Release(date(2027, 2, 11)), CAL) == (date(2027, 2, 16), "开盘", True)  # 02-15 总统日休市
    assert resolve(two, dated, Release(date(2027, 2, 11), premarket=True), CAL)[0] == date(2027, 2, 12)
    assert resolve(two, dated, Release(date(2027, 2, 11), confirmed=False), CAL)[2] is False
    days = Batch("release", n=13, period_end="2026-12-31")
    assert resolve(days, dated, Release(date(2027, 2, 8)), CAL)[0] == date(2027, 2, 22)  # 02-21 周日顺延
    cap = Batch("release", n=2, sessions=True, period_end="2027-03-31", limit_op="earlier", limit_days=180, limit_after_close=True)
    assert resolve(cap, dated, None, CAL) == (date(2027, 5, 17), "盘后", False)  # 财报日不知道：记最晚的那天，标预计
    assert resolve(cap, dated, Release(date(2027, 4, 28)), CAL) == (date(2027, 4, 30), "开盘", True)
    assert resolve(cap, dated, Release(date(2027, 5, 20)), CAL)[:2] == (date(2027, 5, 17), "盘后")
    later = Batch("release", n=2, sessions=True, nth=2, limit_op="later", limit_days=180)
    assert resolve(later, dated, None, CAL) is None
    assert resolve(later, dated, Release(date(2027, 3, 1)), CAL)[0] == date(2027, 5, 17)


def row(form, filed, report=None, items="", doc="x.htm", acc=None):
    return Row(form, acc or f"acc-{form}-{filed}", date.fromisoformat(filed), date.fromisoformat(report) if report else None, doc, items)


def test_releases_prefer_8k_next_to_the_periodic_report():
    rows = [row("8-K", "2026-08-04", "2026-08-04", "2.02,9.01"), row("10-Q", "2026-08-05", "2026-06-30"),
            row("8-K", "2026-07-08", "2026-07-08", "2.02"), row("8-K", "2026-07-20", "2026-07-20", "5.02")]
    est = Event("earnings", "X", date(2026, 11, 3), "X 财报", "k", time_hint="盘前")
    r = Releases(rows, [est], date(2026, 6, 11), date(2026, 9, 1))
    assert r.for_period(date(2026, 6, 30)) == Release(date(2026, 8, 4))  # 07-08 是业绩预告，挨着 10-Q 的才是财报
    assert r.nth(1) == Release(date(2026, 8, 4))
    assert r.for_period(date(2026, 9, 30)) == r.nth(2) == Release(date(2026, 11, 3), confirmed=False, premarket=True)
    assert r.nth(3) is None and r.for_period(date(2026, 12, 31)) is None


def test_listing_prospectus_ignores_follow_ons_and_old_companies():
    today = date(2026, 12, 19)
    ipo = row("424B4", "2026-11-19", acc="ipo")
    assert listing_prospectus([row("424B4", "2026-12-10"), ipo, row("8-A12B", "2026-11-17")], today) == ipo
    assert listing_prospectus([row("424B4", "2026-11-19")], today) is None  # 老公司增发：旁边没有上市登记
    assert listing_prospectus([row("424B4", "2024-03-21"), row("8-A12B", "2024-03-20")], today) is None


# ───────────────────────── 解禁来源 + 入库 ─────────────────────────

def sec_for(rows: list[Row], doc: str, calls: list[str]) -> SecEdgarFilings:
    subs = {"filings": {"recent": {
        "form": [r.form for r in rows], "accessionNumber": [r.accession for r in rows],
        "filingDate": [r.filed.isoformat() for r in rows], "reportDate": [r.report.isoformat() if r.report else "" for r in rows],
        "primaryDocument": [r.doc for r in rows], "items": [r.items for r in rows]}}}

    def handler(request: httpx.Request):
        path = request.url.path
        calls.append(path)
        if path.endswith("company_tickers.json"):
            return httpx.Response(200, json={"0": {"cik_str": 1, "ticker": "MU", "title": "MU"}})
        if path.endswith("/CIK0000000001.json"):
            return httpx.Response(200, json=subs)
        return httpx.Response(200, text=doc) if path.endswith("/x.htm") else httpx.Response(404)

    return SecEdgarFilings("test me@example.org", [], min_interval=0,
                           client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


ANT_ROWS = [row("424B4", "2026-11-19", acc="0001-26-1"), row("8-A12B", "2026-11-17")]


class Fake(EventSource):
    name = "yfinance"

    def __init__(self, events):
        self.events = events

    async def collect(self, symbols, start, end):
        return self.events


async def test_lockups_follow_earnings_dates_through_the_hub(settings, tmp_path):
    calls: list[str] = []
    doc = (FIXTURES / "ant.htm").read_text()
    cache = tmp_path / "data" / "sec_lockups.json"
    today = [date(2026, 12, 19)]

    def lockups():
        src = LockupEvents(sec_for(ANT_ROWS, doc, calls), {"MU": "美光"}, cache_path=cache, calendar=CAL, today=lambda: today[0])
        src.scope = {"MU"}
        return src

    storage = Storage(":memory:")
    res = await EventHub(settings, [lockups(), Fake([])], storage).refresh(now=utc("2026-12-19 18:00"))
    assert not res.errors
    got = {e.key.split(":")[-1]: e for e in storage.events_for(["MU"], source="sec_424b")}
    assert set(got) == {"2026-12-15", "2027-01-05", "2027-01-19", "2027-02-02", "plan"}  # 财报日不知道的不出日期
    assert got["2027-01-05"].title == "美光 解禁：最多约 3.03 亿股" and got["2027-01-05"].confirmed
    plan = got["plan"]
    assert plan.kind == "custom" and plan.day == today[0] and plan.title == "美光 解禁安排：共 23 批，16 批要等财报日确定"
    assert len(plan.details["schedule"]) == 23
    assert "2027-05-17（预计）：最多约 30 亿股" in plan.details["schedule"]

    # 有了估计的财报日：跟着算出来，标预计；同一轮里就能用上（先收财报，再算解禁）
    def earnings(day, confirmed):
        return Fake([Event("earnings", "MU", day, "美光 财报", earnings_key("MU", day), confirmed=confirmed, source="yfinance")])

    today[0] = date(2026, 12, 21)
    hub = EventHub(settings, [lockups(), earnings(date(2027, 2, 9), False)], storage)
    await hub.refresh(now=utc("2026-12-21 18:00"))
    key = "lockup_expiry:MU:0001-26-1:2026-12-31+2t"
    e = next(x for x in storage.events_for(["MU"]) if x.key == key)
    assert (e.day, e.confirmed, e.title) == (date(2027, 2, 11), False, "美光 解禁：最多约 17 亿股")

    # 财报确认并改期：同一个 key 报改期
    hub = EventHub(settings, [lockups(), earnings(date(2027, 2, 11), True)], storage)
    res = await hub.refresh(now=utc("2026-12-22 18:00"))
    moved = {x.key: (c, x.day, x.confirmed) for x, c in res.changes}
    assert moved[key] == ("rescheduled", date(2027, 2, 16), True)
    assert next(x for x in storage.events_for(["MU"]) if x.key.endswith(":plan")).day == date(2026, 12, 19)  # 只在第一次读到那天提醒
    assert sum(c.endswith("/x.htm") for c in calls) == 1  # 招股书只下载一次，后面几次（新的实例）读缓存文件
    assert json.loads(cache.read_text())["0001-26-1"]["found"] == "2026-12-19"


async def test_lockup_fallback_unparsed_and_preview(tmp_path):
    cache = tmp_path / "c.json"

    async def run(doc):
        src = LockupEvents(sec_for(ANT_ROWS, doc, []), {"MU": "美光"}, cache_path=cache, read_only=True, calendar=CAL,
                           today=lambda: date(2026, 12, 19))
        return await src.collect(["MU", "000660.KS"], date(2026, 12, 12), date(2027, 12, 1))

    [e] = await run("<p>Prospectus dated November 18, 2026. Lock-up: for a period of 180 days after the date of this prospectus</p>")
    assert (e.day, e.confirmed, e.title) == (date(2027, 5, 17), False, "美光 锁定期到期（180 天）")
    [e] = await run("<p>Prospectus dated November 18, 2026</p>")
    assert e.kind == "custom" and "没有解析出来" in e.title and e.url.endswith("/x.htm")  # 不猜日期，给原文链接
    assert not cache.exists()  # 预览模式不写文件


async def test_lockup_all_failed_raises():
    def handler(request):
        if request.url.path.endswith("company_tickers.json"):
            return httpx.Response(200, json={"0": {"cik_str": 1, "ticker": "MU", "title": "MU"}})
        return httpx.Response(404)

    sec = SecEdgarFilings("t me@example.org", [], min_interval=0, client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with pytest.raises(SourceError):
        await LockupEvents(sec, {}, calendar=CAL).collect(["MU"], date(2026, 1, 1), date(2026, 12, 31))


# ───────────────────────── 标普新闻稿 ─────────────────────────

LIST = """<a href="https://press.spglobal.com/2026-12-04-A"><span>Micron and Others Set to Join S&amp;P 500</span></a>
<a href="https://press.spglobal.com/2026-12-08-B">Updated Effective Date: Micron Set to Join S&amp;P 500</a>
<a href="https://press.spglobal.com/2026-12-09-C">S&amp;P Dow Jones Indices Reports U.S. Common Indicated Dividend Payments</a>
<a href="https://press.spglobal.com/2026-06-04-D">Old Corp Set to Join S&amp;P 500</a>"""
HEAD = "<tr><td>Effective Date</td><td>Index Name</td><td>Action</td><td>Company Name</td><td>Ticker</td><td>GICS Sector</td></tr>"


def release_page(day: str) -> str:
    return (f"<table>{HEAD}<tr><td>{day}</td><td>S&amp;P 500</td><td>Addition</td><td>Micron</td><td>MU</td><td>IT</td></tr>"
            f"<tr><td>{day}</td><td>S&amp;P 500</td><td>Deletion</td><td>Foo</td><td>FOO</td><td>IT</td></tr>"
            f"<tr><td></td><td>S&amp;P MidCap 400</td><td>Deletion</td><td>Micron</td><td>MU</td><td>IT</td></tr></table>")


def test_spdji_parsers():
    assert [x[2][-1] for x in parse_spdji_list(LIST)] == ["B", "A", "D"]  # 讲别的事的新闻稿不要
    changes = parse_spdji_release(release_page("Dec 21, 2026"))
    assert [(c.ticker, c.index, c.added, c.effective.isoformat()) for c in changes] == [
        ("MU", "S&P 500", True, "2026-12-21"), ("FOO", "S&P 500", False, "2026-12-21"),
        ("MU", "S&P MidCap 400", False, "2026-12-21")]  # 空着的日期沿用上一行
    assert parse_spdji_release(release_page("December 4, 2026"))[0].effective == date(2026, 12, 4)


async def test_spdji_events_use_flow_day_and_latest_release():
    calls = []

    def handler(request):
        calls.append(str(request.url))
        if "index.php" in str(request.url):
            return httpx.Response(200, text=LIST)
        return httpx.Response(200, text=release_page("Dec 22, 2026" if request.url.path.endswith("B") else "Dec 21, 2026"))

    src = SPDJIEvents({"MU": "美光"}, client=httpx.AsyncClient(transport=httpx.MockTransport(handler)), calendar=CAL,
                      today=lambda: date(2026, 12, 10))
    for _ in range(2):
        [e] = await src.collect(["MU", "LITE"], date(2026, 12, 1), date(2027, 3, 1))
    assert (e.kind, e.day, e.time_hint, e.confirmed) == ("index_change", date(2026, 12, 21), "收盘", True)  # 生效日 12-22 的前一个交易日换仓
    assert e.title == "美光 从标普中盘 400 调入标普 500" and e.details["effective"] == "2026-12-22"
    assert len(calls) == 4  # 列表每次读，正文只读一次，35 天以前的不读
    empty = SPDJIEvents({}, client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, text="<html/>"))), calendar=CAL)
    with pytest.raises(SourceError):
        await empty.collect(["MU"], date(2026, 12, 1), date(2027, 3, 1))


# ───────────────────────── 新闻标题 ─────────────────────────

@pytest.mark.parametrize("title, action", [
    ("Micron to join Nasdaq-100 index on Dec. 21", "add"),
    ("Micron, Foo and Bar Set to Join the Nasdaq 100", "add"),
    ("Nasdaq-100 adds Foo, Micron in annual reshuffle", "add"),
    ("Micron removed from Nasdaq-100", "remove"),
    ("Could Micron join the Nasdaq-100?", None),
    ("Micron expected to join Nasdaq-100", None),
    ("Micron falls as Foo joins Nasdaq-100", None),
    ("Foo joins Nasdaq-100, replacing Micron", None),
    ("Micronics to join Nasdaq-100", None),
    ("Micron to join Russell 1000", None),
])
def test_headline_action(title, action):
    assert headline_action(title, "Micron", NASDAQ100) == action


def test_english_name():
    assert english_name("美光 Micron") == "Micron" and english_name("SK海力士") is None and english_name("Lumentum") == "Lumentum"
    assert english_name("Anthropic, PBC") == "Anthropic" and english_name("Lumentum Holdings Inc.") == "Lumentum"
    assert english_name("SK海力士 ADR") is None and english_name("AMD") == "AMD"


def feed(*items: tuple[str, str, str]) -> str:
    body = "".join(f"<item><title>{t} - {s}</title><link>https://n/{i}</link><source url='https://x'>{s}</source>"
                   f"<pubDate>{format_datetime(utc(d))}</pubDate></item>" for i, (t, s, d) in enumerate(items))
    return f"<?xml version='1.0'?><rss version='2.0'><channel>{body}</channel></rss>"


async def test_index_news_needs_two_outlets_inside_the_window():
    xml = [feed(("Micron to join Nasdaq-100", "A", "2026-12-12 01:00"), ("Micron joins Nasdaq-100", "A", "2026-12-13 01:00"),
                ("Micron set to join Nasdaq-100", "B", "2026-12-01 01:00"))]
    queries = []

    def handler(request):
        queries.append(request.url.params["q"])
        return httpx.Response(200, text=xml[0])

    today = [date(2026, 12, 15)]
    src = IndexNewsEvents({"MU": "美光"}, {"MU": "美光 Micron", "000660.KS": "SK海力士"}, calendar=CAL, today=lambda: today[0],
                          client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))

    async def run():
        return await src.collect(["MU", "000660.KS"], today[0] - timedelta(days=7), today[0] + timedelta(days=100))

    assert await run() == []  # 同一家媒体两条只算一家；12-01 的在名单公布之前
    assert any('"Nasdaq-100"' in q for q in queries) and any('"Russell 1000"' in q for q in queries)
    xml[0] = feed(("Micron to join Nasdaq-100", "A", "2026-12-12 01:00"), ("Nasdaq-100 adds Micron", "B", "2026-12-13 01:00"))
    [e] = await run()
    assert (e.title, e.day, e.confirmed) == ("美光 纳入纳斯达克 100", date(2026, 12, 18), False)
    queries.clear()
    today[0] = date(2026, 10, 20)
    assert await run() == [] and not queries  # 离调仓日远：不查


# ───────────────────────── 定期调仓日 ─────────────────────────

def test_rebalance_days():
    got = {e.key: (e.day.isoformat(), e.title) for e in rebalance_events(CAL, date(2026, 11, 1), date(2027, 7, 31))}
    assert got["macro:index:quarterly:2026-12"] == ("2026-12-18", "标普指数季度调仓、纳斯达克 100 年度调整")
    assert got["macro:index:russell:2026-12"][0] == "2026-12-11"
    assert got["macro:index:quarterly:2027-03"] == ("2027-03-19", "标普指数季度调仓、纳斯达克 100 季度调仓")
    assert got["macro:index:russell:2027-06"][0] == "2027-06-25"
    assert got["macro:index:quarterly:2027-06"][0] == "2027-06-17"  # 06-18 六月节补休：提前一天


def test_msci_dates():
    text = 'Quarter|Event|Announcement Date|Effective Date\n"Feb, 2027|""Index Review""|02-09-2027|03-01-2027",,,\n' \
           '"Aug, 2027|""Index Review""|08-12-2027|09-01-2027"'
    assert [(e.key, e.day.isoformat(), e.details["effective"]) for e in parse_msci_dates(text, CAL)] == [
        ("macro:index:msci:2027-02", "2027-02-26", "2027-03-01"), ("macro:index:msci:2027-08", "2027-08-31", "2027-09-01")]


def test_change_title():
    assert change_title("X", ["A"], []) == "X 纳入A" and change_title("X", [], ["B"]) == "X 被移出B"


# ───────────────────────── 用到的地方 ─────────────────────────

def test_registered_and_switchable(settings):
    from tickersentinel.feishu.calendar_sync import KIND_TAGS, SOURCE_NAMES
    from tickersentinel.models import EVENT_SOURCE_RANK
    from tickersentinel.sources import build_event_sources

    sec = SecEdgarFilings("t me@example.org", [])
    settings.events.sources.sec_lockup = settings.events.sources.index_changes = True
    new = {"sec_424b", "spdji", "index_news"}
    built = {s.name: s for s in build_event_sources(settings, sec)}
    assert new <= set(built) and all(built[n].scope == set(settings.universe.filing_symbols) for n in new)
    assert built["index_news"].full_names["MU"] == "美光 Micron"
    for n in [*new, "msci"]:
        assert n in SOURCE_NAMES and n in EVENT_SOURCE_RANK
    assert "index_change" in KIND_TAGS
    settings.events.sources.sec_lockup = settings.events.sources.index_changes = False
    assert not new & {s.name for s in build_event_sources(settings, sec)}


async def test_chat_lists_whole_schedule_beyond_the_calendar(settings):
    from tickersentinel.agents.chat_tools import ChatTools

    storage = Storage(":memory:")
    storage.upsert_event(Event("custom", "MU", date(2026, 12, 1), "美光 解禁安排：共 1 批", "k", source="sec_424b",
                               details={"schedule": ["2027-11-18（预计）：最多约 19 亿股"]}), utc("2026-12-01 12:00"))
    tools = ChatTools(settings, storage=storage, clock=lambda: utc("2026-12-19 18:00"))
    out = await tools.session().execute("upcoming_events", {"symbol": "MU"})
    assert "2027-11-18" in str(out)


def test_finished_schedule_is_silent_and_conditional_is_not_estimated():
    p = parsed("cbrs", "2026-05-14")
    rows = [row("8-K", "2026-06-23", "2026-06-23", "2.02"), row("8-K", "2026-08-12", "2026-08-12", "2.02")]

    def events(found):
        src = LockupEvents(None, {"MU": "美光"}, calendar=CAL, today=lambda: found)
        return src.events("MU", p, rows, row("424B4", "2026-05-14"), "u", found)

    plan = next(e for e in events(date(2026, 9, 1)) if e.kind == "custom")
    assert plan.details["schedule"][1] == "2026-05-15：最多约 250 万股（有条件）"
    assert [e.title for e in events(date(2026, 9, 1)) if "有条件" in e.title] and not events(date(2026, 9, 1))[1].confirmed
    assert not [e for e in events(date(2027, 12, 1)) if e.kind == "custom"]  # 早就走完了：不再提醒


def test_attribution_sees_index_flow_before_and_after_the_close(settings):
    from test_attribution import rapid_alert

    from tickersentinel.agents.attribution import Attributor
    from tickersentinel.llm.client import LLMClient
    from tickersentinel.news.hub import NewsHub

    storage = Storage(":memory:")
    storage.upsert_event(Event("index_change", "MU", date(2026, 12, 18), "美光 纳入纳斯达克 100", "k", time_hint="收盘",
                               source="index_news"), utc("2026-12-14 12:00"))
    attr = Attributor(settings, NewsHub([], settings.universe), LLMClient(settings.llm, providers={}),
                      events=EventHub(settings, [], storage))
    before, ahead = attr.nearby_events(rapid_alert(utc("2026-12-18 18:00")))  # 13:00 ET：还没到收盘
    assert not before and [e.title for e in ahead] == ["美光 纳入纳斯达克 100"]
    before, ahead = attr.nearby_events(rapid_alert(utc("2026-12-18 21:30")))  # 盘后
    assert len(before) == 1 and not ahead


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_calendar_details(settings, lang):
    import re

    pytest.importorskip("fastapi")
    from tickersentinel.web import calendar_view as cv
    from tickersentinel.web import i18n

    e = Event("lockup_expiry", "MU", date(2027, 1, 5), "美光 解禁：最多约 3.03 亿股", "k", time_hint="开盘", confirmed=True, source="sec_424b",
              details={"rule": "招股书写明的日期", "original": "48th day", "schedule": ["2027-01-05：最多约 3.03 亿股"]})
    tok = i18n.set_lang(lang)
    try:
        rows = cv.detail_rows(cv.classify(e, settings, settings.tz), settings)
    finally:
        i18n.reset_lang(tok)
    text = " ".join(f"{a} {b}" for a, b in rows)
    assert "48th day" in text and ("303M" in text if lang == "en" else "最多约 3.03 亿股" in text)
    assert lang == "zh" or not re.search(r"[\u4e00-\u9fff]", text), text


# ───────────────────────── 复查（2026-12-19）发现的 ─────────────────────────

def est(day: str, confirmed=False, hint=""):
    return Event("earnings", "X", date.fromisoformat(day), "X 财报", f"k{day}", time_hint=hint, confirmed=confirmed)


def test_preliminary_results_do_not_count_as_the_release():
    fy, dated, today = date(2026, 12, 31), date(2026, 11, 18), date(2027, 1, 9)
    pre = [row("8-K", "2027-01-08", "2027-01-08", "2.02")]
    real = Release(date(2027, 2, 10))
    assert Releases(pre, [est("2027-02-10", True)], dated, today).for_period(fy) == real
    assert Releases(pre, [est("2027-02-10", True)], dated, today).nth(1) == real
    assert Releases(pre, [est("2027-02-10")], dated, today).for_period(fy) == Release(date(2027, 2, 10), confirmed=False)
    # 真的发布了：日历上同一天也有财报；下一季的估计不会把它顶掉
    out = [row("8-K", "2027-02-10", "2027-02-10", "2.02")]
    for later in ("2027-03-20", "2027-05-11"):
        assert Releases(out, [est("2027-02-10", True), est(later)], dated, date(2027, 2, 11)).for_period(fy) == real
        assert Releases(out, [est("2027-02-10", True), est(later)], dated, date(2027, 2, 11)).nth(1) == real
    # 日历上没有：先标预计，10-K 提交了才确定
    assert Releases(out, [], dated, date(2027, 2, 11)).for_period(fy) == Release(date(2027, 2, 10), confirmed=False)
    assert Releases([*out, row("10-K", "2027-03-20", "2026-12-31")], [], dated, date(2027, 3, 21)).for_period(fy) == real
    # 预告之后估计日过了一天、还没改报新日子：仍按估计，不退回去把预告当成财报
    lapsed = Releases(pre, [est("2027-02-10")], dated, date(2027, 2, 12))
    assert lapsed.for_period(fy) == lapsed.nth(1) == Release(date(2027, 2, 10), confirmed=False)
    moved = Releases(pre, [est("2027-02-10"), est("2027-02-18")], dated, date(2027, 2, 13))
    assert moved.for_period(fy) == moved.nth(1) == Release(date(2027, 2, 18), confirmed=False)


def test_refurnished_results_before_a_late_10k_are_ignored():
    fy, dated = date(2026, 12, 31), date(2026, 11, 18)
    rows = [row("8-K", "2027-02-10", "2027-02-10", "2.02"), row("8-K", "2027-03-04", "2027-03-04", "2.02", acc="b")]
    for filed in ([], [row("10-K", "2027-03-25", "2026-12-31")]):
        r = Releases(rows + filed, [est("2027-02-10", True)], dated, date(2027, 3, 26))
        assert r.for_period(fy) == r.nth(1) == Release(date(2027, 2, 10))


def test_nth_skips_the_report_just_published():
    rows = [row("8-K", "2026-11-04", "2026-11-04", "2.02"), row("10-Q", "2026-11-04", "2026-09-30")]
    r = Releases(rows, [est("2026-11-05", True), est("2027-02-10")], date(2026, 10, 1), date(2026, 11, 6))
    assert r.nth(1) == Release(date(2026, 11, 4)) and r.nth(2) == Release(date(2027, 2, 10), confirmed=False)  # 日历把上一次记晚了一天


def test_nth_for_foreign_issuers_does_not_count_the_annual_report():
    events = [est("2026-08-05", True), est("2026-11-04", True), est("2027-02-10", True)]
    for rows in ([row("6-K", "2026-08-05")], [row("6-K", "2026-08-05"), row("20-F", "2027-04-20", "2026-12-31")]):
        r = Releases(rows, events, date(2026, 5, 20), date(2027, 5, 1))
        assert r.nth(1) == Release(date(2026, 8, 5)) and r.nth(2) is None


def test_premarket_flag_only_from_the_same_day_and_also_for_nth():
    dated, today = date(2026, 10, 1), date(2026, 11, 11)
    rows = [row("8-K", "2026-11-10", "2026-11-10", "2.02")]
    same, next_day = est("2026-11-10", True, "盘前"), est("2026-11-11", True, "盘前")
    assert Releases(rows, [same], dated, today).nth(1).premarket and Releases(rows, [same], dated, today).for_period(date(2026, 9, 30)).premarket
    assert not Releases(rows, [next_day], dated, today).for_period(date(2026, 9, 30)).premarket


def test_lapsed_estimate_gives_way_to_the_next_one():
    both = [est("2027-01-07"), est("2027-02-25")]
    r = Releases([], both, date(2026, 11, 18), date(2027, 1, 20))
    assert r.for_period(date(2026, 12, 31)).day == r.nth(1).day == date(2027, 2, 25)
    far = Releases([], [est("2027-02-11"), est("2027-05-12")], date(2026, 11, 18), date(2027, 2, 13))
    assert far.nth(1) == Release(date(2027, 2, 11), confirmed=False)  # 8-K 只是晚了一两天：不跳到下一季


def test_either_or_with_one_unknown_arm_is_not_guessed():
    for text in ("The later of (i) the second trading day following our public release of earnings for the quarter ending September 30, 2026 "
                 "and (ii) December 15, 2026",
                 "The earlier of (i) the second trading day following our public release of earnings for the quarter ending September 30, 2026 "
                 "and (ii) November 2, 2026"):
        assert parse_when(text, {}) is None


def test_share_cells_with_two_parts():
    from tickersentinel.sources.events_lockup import parse_shares

    assert parse_shares(["Up to (i) 10.0 million shares held by employees and (ii) 20.0 million shares held by directors"], []) == (30e6, False)
    assert parse_shares(["(i) 10 million shares if the price condition is met and (ii) 20 million shares if the condition is not met"], [])[0] == 20e6
    for text in ("Up to 15.0 million shares, consisting of (i) 5.0 million shares held by employees and (ii) 10.0 million shares held by directors",
                 "15,000,000 shares, of which (i) 5,000,000 shares are held by our directors and (ii) 10,000,000 shares are held by others"):
        assert parse_shares([text], [])[0] == 15e6  # 已经给了总数
    assert parse_shares(["6.4 billion shares, which includes 350 million shares held by X"], [])[0] == 6.4e9


async def test_maintenance_page_is_not_cached(tmp_path):
    cache = tmp_path / "c.json"

    def src(doc):
        return LockupEvents(sec_for(ANT_ROWS, doc, []), {}, cache_path=cache, calendar=CAL, today=lambda: date(2026, 12, 19))

    with pytest.raises(SourceError):
        await src("<html>SEC.gov is undergoing maintenance</html>").collect(["MU"], date(2026, 12, 12), date(2027, 3, 1))
    assert not cache.exists()
    assert len(await src((FIXTURES / "ant.htm").read_text()).collect(["MU"], date(2026, 12, 12), date(2027, 3, 1))) == 5


def test_table_without_any_parsed_row_says_so():
    from tickersentinel.sources.events_lockup import Prospectus

    p = Prospectus("2026-11-18", fallback_days=180, unparsed=["The tenth trading day after the Early Release Trigger", "The expiration"])
    src = LockupEvents(None, {"MU": "美光"}, calendar=CAL, today=lambda: date(2026, 12, 19))
    expiry, plan = src.events("MU", p, [], row("424B4", "2026-11-19"), "u", date(2026, 12, 19))
    assert "一行日期都没认出来" in expiry.details["note"] and not expiry.confirmed
    assert plan.title == "美光 解禁安排：共 2 批，2 批没解析出日期" and len(plan.details["schedule"]) == 2


async def test_plan_keeps_updating_and_leaves_with_the_holding(settings, tmp_path):
    from tickersentinel.agents.chat_tools import ChatTools

    storage, today, doc = Storage(":memory:"), [date(2026, 12, 19)], (FIXTURES / "ant.htm").read_text()

    async def refresh(now, earnings):
        src = LockupEvents(sec_for(ANT_ROWS, doc, []), {"MU": "美光"}, cache_path=tmp_path / "c.json", calendar=CAL, today=lambda: today[0])
        src.scope = {"MU"}
        return await EventHub(settings, [src, Fake(earnings)], storage).refresh(now=now)

    await refresh(utc("2026-12-19 18:00"), [])
    today[0] = date(2027, 1, 25)
    day = date(2027, 2, 9)
    res = await refresh(utc("2027-01-25 18:00"), [Event("earnings", "MU", day, "美光 财报", earnings_key("MU", day), confirmed=True, source="yfinance")])
    plan = next(e for e in storage.events_for(["MU"], kind="custom"))
    assert plan.day == date(2026, 12, 19) and plan.title.endswith("10 批要等财报日确定")
    assert "2027-02-11：最多约 17 亿股" in plan.details["schedule"]
    assert not [e for e, _ in res.changes if e.key == plan.key]  # 静默更新，不再提醒

    async def ask():
        tools = ChatTools(settings, storage=storage, clock=lambda: utc("2027-01-25 18:00"))
        return str(await tools.session().execute("upcoming_events", {"symbol": "MU"}))

    assert "全部解禁批次" in await ask()
    from tickersentinel.events.hub import event_in_scope

    assert event_in_scope(settings, plan)
    peers = settings.universe.filing_symbols
    settings.universe.watchlist = [i for i in settings.universe.watchlist if i.symbol != "MU"]
    assert "MU" in peers and "MU" not in settings.universe.filing_symbols
    settings.events.related["MU"] = "美光"  # 还在收集范围里（同业 / 相关公司），但不是持仓了
    assert not event_in_scope(settings, plan) and "全部解禁批次" not in await ask()


@pytest.mark.parametrize("title, action", [
    ("Nasdaq 100 adds 1.2% as Micron surges on earnings", None),
    ("Nasdaq 100 adds 1%, Micron jumps after earnings", None),
    ("Nasdaq-100 adds Foo as Micron falls", None),
    ("Micron added, Lululemon removed from Nasdaq-100", None),
    ("Micron joins, Biogen exits Nasdaq-100", None),
    ("Micron Joins Nasdaq-100, Biogen Leaves Nasdaq-100", "add"),
    ("Nasdaq-100 adds Foo, Bar; Micron, Baz exit", None),
    ("Nasdaq-100 adds Foo, kicks out Micron", None),
    ("Micron joins $1 trillion club, Nasdaq 100 hits record", None),
    ("Micron enters correction, Nasdaq 100 slides", None),
    ("Micron joins Nasdaq 100 rally", None),
    ("Micron exits consumer business, Nasdaq 100 slips", None),
    ("Micron added to the S&P 500 and Nasdaq-100", "add"),
    ("Micron joins S&P 500, Nasdaq 100 slides", None),
    ("Micron falls, Anthropic joins Nasdaq-100", None),
    ("Micron supplier Entegris to join Nasdaq 100", None),
    ("Micron earnings on deck, Anthropic to join Nasdaq-100: week ahead", None),
    ("Nasdaq 100 adds to gains, led by Micron and Nvidia", None),
    ("Nasdaq 100 adds nearly 2%, Micron soars on earnings", None),
    ("Nasdaq-100 adds CoreWeave, Micron shares fall", None),
    ("Micron joins Nasdaq 100's trillion-dollar club", None),
    ("Micron joins Nasdaq 100 top gainers on AI memory demand", None),
    ("Micron Stock to be Removed from Nasdaq 100 Index This Month", "remove"),
    ("Micron to Be Added to Nasdaq 100; Zoom to Be Removed", "add"),
])
def test_headline_market_moves_and_two_sided_lists(title, action):
    assert headline_action(title, "Micron", NASDAQ100) == action


async def test_spdji_corrections_retries_and_total_failure():
    def page(*slugs):
        return "".join(f'<a href="https://press.spglobal.com/{s}">{t} Set to Join S&amp;P 500</a>' for s, t in slugs)

    async def run(listing, bodies, today, times=1):
        def handler(request):
            url = str(request.url)
            if "index.php" in url:
                return httpx.Response(200, text=listing)
            body = bodies[url.rsplit("-", 1)[-1]]
            body = body.pop(0) if isinstance(body, list) else body
            return httpx.Response(403) if body is None else httpx.Response(200, text=body)

        src = SPDJIEvents({}, client=httpx.AsyncClient(transport=httpx.MockTransport(handler)), calendar=CAL, today=lambda: today)
        for _ in range(times):
            got = await src.collect(["MU"], date(2026, 12, 1), date(2027, 3, 1))
        return [(e.key, e.day) for e in got]

    # 跨年的更正：同一个 key，只留新日期
    assert await run(page(("2027-01-04-B", "Updated: Micron"), ("2026-12-30-A", "Micron")),
                     {"A": release_page("Jan 6, 2027"), "B": release_page("Jan 8, 2027")}, date(2027, 1, 5)) == [
        ("index_change:MU:sp500:add:2027", date(2027, 1, 7))]
    # 同一天的更正：按页面先后（新的在前），不按标题字母
    assert await run(page(("2026-12-04-B", "CORRECTION: Micron"), ("2026-12-04-A", "Micron")),
                     {"A": release_page("Dec 21, 2026"), "B": release_page("Dec 22, 2026")}, date(2026, 12, 5)) == [
        ("index_change:MU:sp500:add:2026", date(2026, 12, 21))]
    # 第一次读到的不是正文：下次再读
    assert len(await run(page(("2026-12-04-A", "Micron")), {"A": ["<html>try again</html>", release_page("Dec 21, 2026")]},
                         date(2026, 12, 5), times=2)) == 1
    with pytest.raises(SourceError):
        await run(page(("2026-12-04-A", "Micron")), {"A": None}, date(2026, 12, 5))


@pytest.mark.parametrize("title", [
    "Micron to Join the U.S. Large-Cap Russell 1000 Index", "Micron Set to Join Large-Cap Russell 1000® Index and Broad-Market Russell 3000® Index",
    "Micron Added to Russell 3000® and Russell 1000® Indexes", "Micron Joins FTSE Russell 1000", "Micron Set to Join Large-Cap Russell 1000",
])
def test_russell_press_release_wording(title):
    assert headline_action(title, "Micron", r"russell[- ]?1000") == "add"
