"""事件的身份（key）与对账：同一日历季度里两次财报、宏观官方日程的对账删除、手工条目写被归并的代码。全部离线。"""

from datetime import date

from tickersentinel.config import ManualEvent
from tickersentinel.events.digest import EventDigest
from tickersentinel.events.hub import EventHub, assign_earnings_keys
from tickersentinel.llm.client import LLMClient
from tickersentinel.models import Event, earnings_key
from tickersentinel.sources.base import EventSource
from tickersentinel.sources.events_earnings import YahooEarningsRow, build_yahoo_events
from tickersentinel.storage import Storage

from conftest import utc


def ev(symbol, day, *, source="yfinance", confirmed=False, at=None, title=None, **details):
    return Event(kind="earnings", symbol=symbol, day=day, title=title or f"{symbol} 财报", key=earnings_key(symbol, day),
                 at=at, confirmed=confirmed, source=source, details=details)


def macro(key, day, *, source="fed", at=None, title=None, confirmed=True):
    return Event(kind="macro", symbol="FED", day=day, title=title or key, key=f"macro:{key}", at=at, confirmed=confirmed,
                 source=source)


class Fake(EventSource):
    def __init__(self, name, events=(), *, authoritative=False):
        self.name = name
        self.events = list(events)
        self.authoritative = authoritative
        self.ok = True

    def complete(self):
        return self.ok

    async def collect(self, symbols, start, end):
        return [e for e in self.events if start <= e.day <= end]


# ───────────────────────── evco-1：同一日历季度里两次财报 ─────────────────────────

def test_yahoo_keeps_two_earnings_in_one_calendar_quarter():
    # MU：10-01 发布 FQ4（已发布），12-18 发布 FQ1（预定）：同一日历季度，两次都要保留
    now = utc(2026, 10, 5, 12, 0)
    rows = [
        YahooEarningsRow("MU", utc(2026, 10, 1, 20, 1), timing="TAS", event_type="ERA", eps_actual=3.1,
                         event_name="Q4 2026 Earnings Announcement"),
        YahooEarningsRow("MU", utc(2026, 12, 18, 21, 0), timing="AMC", is_estimate=True, event_type="EAD",
                         event_name="Q1 2027 Earnings Announcement"),
    ]
    events = build_yahoo_events(["MU"], rows, {}, {}, now)
    assert [e.day for e in events] == [date(2026, 10, 1), date(2026, 12, 18)]


def test_assign_keys_separates_far_apart_earnings_and_keeps_close_ones_together():
    reported = ev("MU", date(2026, 10, 1), confirmed=True, at=utc(2026, 10, 1, 20, 1))
    nxt_yf = ev("MU", date(2026, 12, 18))
    nxt_fh = ev("MU", date(2026, 12, 17), source="finnhub")
    out = assign_earnings_keys([nxt_yf, reported, nxt_fh], [])
    keys = {(e.day, e.source): e.key for e in out}
    # 先发生的那次用日历季度的 key（和旧库一致），后一次换一个；两家来源对 12 月那次给出同一个 key
    assert keys[(date(2026, 10, 1), "yfinance")] == "earnings:MU:2026Q4"
    assert keys[(date(2026, 12, 18), "yfinance")] == keys[(date(2026, 12, 17), "finnhub")] != "earnings:MU:2026Q4"
    # 只有一次财报时 key 不变
    assert [e.key for e in assign_earnings_keys([ev("SNDK", date(2026, 10, 29))], [])] == ["earnings:SNDK:2026Q4"]


def test_assign_keys_follows_existing_rows_across_quarter_boundary():
    # 库里已有 12-30 的估计（2026Q4）：改到 01-02 仍是同一次财报，沿用原来的 key（不再新增一条、旧的过几天才清掉）
    known = [("earnings:WDC:2026Q4", "WDC", date(2026, 12, 30))]
    [e] = assign_earnings_keys([ev("WDC", date(2027, 1, 2))], known)
    assert e.key == "earnings:WDC:2026Q4"
    # 相距超过 45 天的已有记录不算同一次
    [e] = assign_earnings_keys([ev("WDC", date(2027, 3, 2))], known)
    assert e.key == "earnings:WDC:2027Q1"


async def test_hub_two_earnings_same_quarter_old_database(settings):
    """旧库（修复前写入）：2026Q4 这个 key 已经是 10-01 已发布的那次。12 月那次要作为新事件入库，不能被忽略，
    公司确认日期后也不能报成“改期 10-01 → 12-18”、覆盖掉已发布的那次。"""
    st = Storage(":memory:")
    old = ev("MU", date(2026, 10, 1), confirmed=True, at=utc(2026, 10, 1, 20, 1), eps_actual=3.1)
    assert st.upsert_event(old, utc(2026, 10, 2)) is None  # 已经过去：静默写入
    src = Fake("yfinance", [ev("MU", date(2026, 12, 18))])
    hub = EventHub(settings, [src], st)
    res = await hub.refresh(utc(2026, 10, 20, 23, 0))
    [(e, change)] = [(e, c) for e, c in res.changes if e.symbol == "MU"]
    assert change == "new" and e.day == date(2026, 12, 18) and e.key != "earnings:MU:2026Q4"
    # 公司确认日期：是“确认”，不是“改期”；10-01 那次原样留着
    src.events = [ev("MU", date(2026, 12, 17), confirmed=True)]
    res = await hub.refresh(utc(2026, 10, 27, 23, 0))
    # 估计 12-18 → 确认 12-17：报的是 12 月这次自己的改期（原 12-18），不是“原 10-01”
    [(e, change)] = [(e, c) for e, c in res.changes if e.symbol == "MU"]
    assert (e.day, change) == (date(2026, 12, 17), "rescheduled")
    [(_, _, prev)] = [x for x in st.events_changed_since(utc(2026, 10, 27, 22, 0)) if x[0].symbol == "MU"]
    assert prev == date(2026, 12, 18)
    mu = sorted((e.day, e.key) for e in st.events_between(date(2026, 9, 1), date(2027, 3, 1)) if e.symbol == "MU")
    assert mu == [(date(2026, 10, 1), "earnings:MU:2026Q4"), (date(2026, 12, 17), e.key)]


# ───────────────────────── evts-5：两家来源对同一次财报差了 45 天以上 ─────────────────────────

def test_assign_keys_folds_far_apart_estimates_from_different_sources():
    today = date(2026, 11, 20)
    fh, yf = ev("MU", date(2027, 2, 20), source="finnhub"), ev("MU", date(2027, 1, 4))  # 相距 47 天
    assert len({e.key for e in assign_earnings_keys([fh, yf], [], today)}) == 1
    # 已确认的日期胜出：并进去的估计和它同一个 key（merge 只留确认的那条）
    sec = ev("MU", date(2027, 2, 20), source="sec_6k", confirmed=True)
    assert len({e.key for e in assign_earnings_keys([sec, yf], [], today)}) == 1
    # 不并的情况：同一家来源两头都报（就是两次财报）、两头都已确认、有一头已经过去、相距超过 60 天、没给 today
    two_fh = [ev("MU", date(2027, 1, 4), source="finnhub"), fh, yf]
    assert len({e.key for e in assign_earnings_keys(two_fh, [], today)}) == 2
    both = [ev("MU", date(2027, 1, 4), source="jpx", confirmed=True), sec]
    assert len({e.key for e in assign_earnings_keys(both, [], today)}) == 2
    reported = ev("MU", date(2026, 11, 10), confirmed=True)  # 已发布（过去）；下一次的估计在 50 天后
    assert len({e.key for e in assign_earnings_keys([reported, ev("MU", date(2026, 12, 30), source="finnhub")], [],
                                                    today)}) == 2
    assert len({e.key for e in assign_earnings_keys([fh, ev("MU", date(2026, 12, 20))], [], today)}) == 2  # 62 天
    assert len({e.key for e in assign_earnings_keys([fh, yf], [])}) == 2


async def test_hub_far_apart_sources_do_not_churn_a_second_row(settings):
    """两家来源的日期相距在 45 天上下来回变（01-06 / 01-04 对 02-20）：原来跨过 45 天时多出一条 MU 并推一次“新增”，
    之后两条一直留着。"""
    from datetime import timedelta

    st = Storage(":memory:")
    yf, fh = Fake("yfinance"), Fake("finnhub", [ev("MU", date(2027, 2, 20), source="finnhub")])
    hub = EventHub(settings, [yf, fh], st)
    news = 0
    for i in range(8):
        yf.events = [ev("MU", date(2027, 1, 6) if i % 4 < 2 else date(2027, 1, 4))]
        res = await hub.refresh(utc(2026, 11, 20, 23, 0) + timedelta(days=i))
        news += sum(1 for e, c in res.changes if e.symbol == "MU" and c == "new")
        rows = [e for e in st.events_between(date(2026, 12, 1), date(2027, 3, 31)) if e.symbol == "MU"]
        assert len(rows) == 1, (i, rows)
    assert news == 1


async def test_confirmed_date_drops_far_stale_estimate_but_keeps_reported_and_failed(settings):
    st = Storage(":memory:")
    # 旧库（修复前写入）：同一次财报被拆成两条——Finnhub 02-20（2027Q1）和 yfinance 01-04（换了 alt key）
    st.upsert_event(ev("MU", date(2027, 2, 20), source="finnhub"), utc(2026, 11, 19))
    st.upsert_event(Event(kind="earnings", symbol="MU", day=date(2027, 1, 4), title="MU 财报",
                          key="earnings:MU:2027-01-04", source="yfinance"), utc(2026, 11, 19))
    sec = Fake("sec_6k", [ev("MU", date(2027, 2, 20), source="sec_6k", confirmed=True)])
    yf = Fake("yfinance", [ev("MU", date(2027, 1, 4))])
    fh = Fake("finnhub", [ev("MU", date(2027, 2, 20), source="finnhub")])
    hub = EventHub(settings, [sec, yf, fh], st)
    res = await hub.refresh(utc(2026, 11, 20, 23, 0))
    rows = [(e.day, e.key, e.source) for e in st.events_between(date(2026, 12, 1), date(2027, 3, 31)) if e.symbol == "MU"]
    assert rows == [(date(2027, 2, 20), "earnings:MU:2027Q1", "sec_6k")]  # 47 天外的过时估计也删了
    assert [c for e, c in res.changes if e.symbol == "MU"] == ["confirmed"]

    # 这一轮失败的来源的记录不删：它这一轮没机会被报告，删了恢复后又推一次“新增”（恢复后报 02-20 时再并掉）
    class Broken(Fake):
        async def collect(self, symbols, start, end):
            raise RuntimeError("timeout")

    st2 = Storage(":memory:")
    st2.upsert_event(Event(kind="earnings", symbol="SNDK", day=date(2027, 1, 2), title="SNDK 财报",
                           key="earnings:SNDK:2027-01-02", source="finnhub"), utc(2026, 11, 19))
    sec2 = Fake("sec_6k", [ev("SNDK", date(2027, 2, 20), source="sec_6k", confirmed=True)])
    yf2 = Fake("yfinance", [ev("SNDK", date(2027, 2, 19))])
    hub2 = EventHub(settings, [sec2, yf2, Broken("finnhub")], st2)
    await hub2.refresh(utc(2026, 11, 20, 23, 0))
    days = sorted(e.day for e in st2.events_between(date(2026, 12, 1), date(2027, 3, 31)) if e.symbol == "SNDK")
    assert days == [date(2027, 1, 2), date(2027, 2, 20)]
    hub2.sources[2] = Fake("finnhub", [ev("SNDK", date(2027, 2, 20), source="finnhub")])
    await hub2.refresh(utc(2026, 11, 21, 23, 0))
    days = sorted(e.day for e in st2.events_between(date(2026, 12, 1), date(2027, 3, 31)) if e.symbol == "SNDK")
    assert days == [date(2027, 2, 20)]

    # 这一轮报告过的另一次财报（同一家来源两头都报，54 天，在 60 天的删除窗口里）不删
    st3 = Storage(":memory:")
    yf3 = Fake("yfinance", [ev("SNDK", date(2026, 12, 28)), ev("SNDK", date(2027, 2, 19))])
    await EventHub(settings, [sec2, yf3], st3).refresh(utc(2026, 11, 20, 23, 0))
    days = sorted(e.day for e in st3.events_between(date(2026, 12, 1), date(2027, 3, 31)) if e.symbol == "SNDK")
    assert days == [date(2026, 12, 28), date(2027, 2, 20)]


async def test_author_db_earnings_layout_is_stable(settings):
    """作者库（2026-11-21）里的财报布局：已发布（yfinance 标成已确认）的那次 + 83–112 天后的下一次估计，
    以及只有一条的未来已确认日期。按原样再报一遍：没有任何变化、一条都不删、key 不变。"""
    rows = [("285A.T", date(2026, 11, 6), True), ("285A.T", date(2027, 1, 28), False),
            ("AAPL", date(2026, 11, 2), True), ("AAPL", date(2027, 1, 28), False),
            ("NVDA", date(2026, 11, 17), True), ("NVDA", date(2027, 2, 24), False),
            ("SNDK", date(2026, 10, 29), True), ("SNDK", date(2027, 2, 15), False),
            ("MU", date(2026, 12, 17), True), ("AVGO", date(2026, 12, 9), True), ("ASML", date(2027, 1, 27), True),
            ("TSM", date(2027, 1, 14), False)]
    evs = [ev(sym, d, confirmed=c) for sym, d, c in rows]
    st = Storage(":memory:")
    for e in evs:
        st.upsert_event(e, utc(2026, 11, 1))
    before = sorted((e.key, e.day) for e in st.events_between(date(2026, 10, 1), date(2027, 3, 31)))
    hub = EventHub(settings, [Fake("yfinance", evs)], st)
    res = await hub.refresh(utc(2026, 11, 21, 12, 40))
    assert res.changes == []
    assert sorted((e.key, e.day) for e in st.events_between(date(2026, 10, 1), date(2027, 3, 31))) == before


# ───────────────────────── evmacro-4：手工条目写被归并的代码 ─────────────────────────

async def test_manual_event_with_aliased_symbol_survives(settings):
    alias, holder = next(iter(settings.universe.underlying_map.items()))
    settings.events.manual = [
        ManualEvent(symbol=alias, day=date(2026, 12, 3), kind="custom", id="egm", title="临时股东大会"),
        ManualEvent(symbol=alias, day=date(2026, 11, 20), kind="lockup_expiry", title="锁定期到期"),
    ]
    st = Storage(":memory:")
    hub = EventHub(settings, [], st)
    first = await hub.refresh(utc(2026, 10, 26, 23, 0))
    assert sorted(c for _, c in first.changes) == ["new", "new"]
    second = await hub.refresh(utc(2026, 10, 27, 23, 0))
    assert second.changes == []  # 没被删掉：第二轮不再是“新增”
    stored = st.events_between(date(2026, 11, 1), date(2026, 12, 31))
    assert {(e.symbol, e.key) for e in stored} == {(holder, f"custom:{holder}:egm"),
                                                   (holder, f"lockup_expiry:{holder}:2026-11-20")}


# ───────────────────────── evmacro-3：宏观官方日程的对账 ─────────────────────────

async def test_authoritative_macro_source_reconciles_vanished_events(settings):
    st = Storage(":memory:")
    speech = macro("fed_chair:2026-11-12:abc", date(2026, 11, 12), title="美联储主席讲话")
    testimony = macro("fed_chair:2026-11-19:def", date(2026, 11, 19), title="美联储主席国会证词")
    meeting = macro("fomc:2026-8", date(2026, 12, 9))
    src = Fake("fed", [speech, testimony, meeting], authoritative=True)
    estimates = Fake("finnhub", [ev("MU", date(2026, 12, 18), source="finnhub")])
    hub = EventHub(settings, [src, estimates], st)
    await hub.refresh(utc(2026, 11, 1, 23, 0))
    digest = EventDigest(settings, hub, st, LLMClient(settings.llm, providers={}))
    digest.mark_sent(utc(2026, 11, 2, 2, 0))
    # 证词取消了：从库里删掉，汇总里报一句“已从官方日程移除”
    src.events = [speech, meeting]
    estimates.events = []  # 非权威来源（公司估计）不参与对账：照旧只按 STALE_DAYS 清估计
    res = await hub.refresh(utc(2026, 11, 2, 23, 0))
    assert [(e.key, c) for e, c in res.changes if c == "removed"] == [("macro:fed_chair:2026-11-19:def", "removed")]
    keys = {e.key for e in st.events_between(date(2026, 11, 1), date(2026, 12, 31))}
    assert "macro:fed_chair:2026-11-19:def" not in keys and "earnings:MU:2026Q4" in keys
    msg = await digest.build(utc(2026, 11, 3, 2, 0))
    assert msg is not None and "已从官方日程移除：11-19" in msg.body
    digest.mark_sent(utc(2026, 11, 3, 2, 0))
    # evts-3：讲话挪到 11-13（key 带日期，换了 key）：报“改期（原 11-12）”，不是“移除”加一条不报的宏观“新增”
    moved = macro("fed_chair:2026-11-13:abc", date(2026, 11, 13), title="美联储主席讲话")
    src.events = [moved, meeting]
    res = await hub.refresh(utc(2026, 11, 3, 23, 0))
    assert [(e.key, c) for e, c in res.changes] == [("macro:fed_chair:2026-11-13:abc", "rescheduled")]
    keys = {e.key for e in st.events_between(date(2026, 11, 1), date(2026, 12, 31))}
    assert "macro:fed_chair:2026-11-12:abc" not in keys and "macro:fed_chair:2026-11-13:abc" in keys
    msg = await digest.build(utc(2026, 11, 4, 2, 0))
    assert msg is not None and "改期（原 11-12）：11-13" in msg.body and "已从官方日程移除" not in msg.body


def test_pair_moves_needs_one_to_one_same_title_and_near_dates():
    from tickersentinel.events.hub import pair_moves
    old = macro("beige:2026-11-25", date(2026, 11, 25), title="美联储褐皮书")
    assert pair_moves([old], [macro("beige:2026-11-26", date(2026, 11, 26), title="美联储褐皮书")]).keys() == {old.key}
    # 标题不同、相距太远、新增的有两条、key 里没有日期：都不认作改期
    assert pair_moves([old], [macro("beige:2026-11-26", date(2026, 11, 26), title="美联储主席讲话")]) == {}
    assert pair_moves([old], [macro("beige:2027-01-13", date(2027, 1, 13), title="美联储褐皮书")]) == {}
    two = [macro("beige:2026-11-26", date(2026, 11, 26), title="美联储褐皮书"),
           macro("beige:2026-12-02", date(2026, 12, 2), title="美联储褐皮书")]
    assert pair_moves([old], two) == {}
    assert pair_moves([macro("fomc:2026-8", date(2026, 12, 9))], [macro("fomc:2026-9", date(2026, 12, 10))]) == {}


async def test_reconcile_skips_failed_partial_empty_and_past(settings):
    st = Storage(":memory:")
    past = macro("beige:2026-11-02", date(2026, 11, 2), at=utc(2026, 11, 2, 19, 0))  # 当天已经过去
    future = macro("fomc:2026-8", date(2026, 12, 9))
    src = Fake("fed", [past, future], authoritative=True)
    hub = EventHub(settings, [src], st)
    await hub.refresh(utc(2026, 11, 2, 12, 0))
    # 部分失败（calendar.json 没取到）：不对账
    src.events, src.ok = [past], False
    res = await hub.refresh(utc(2026, 11, 2, 23, 0))
    assert not [c for _, c in res.changes if c == "removed"]
    # 一条都没返回：当作可疑，不对账
    src.events, src.ok = [], True
    res = await hub.refresh(utc(2026, 11, 2, 23, 30))
    assert not [c for _, c in res.changes if c == "removed"]
    # 完整成功：只删未来的，已经过去的保留
    src.events = [macro("fomc:2027-1", date(2027, 1, 27))]
    res = await hub.refresh(utc(2026, 11, 3, 0, 0))
    assert [e.key for e, c in res.changes if c == "removed"] == ["macro:fomc:2026-8"]
    keys = {e.key for e in st.events_between(date(2026, 11, 1), date(2027, 2, 1))}
    assert keys == {"macro:beige:2026-11-02", "macro:fomc:2027-1"}


def test_removed_log_on_old_database(tmp_path):
    """旧库（没有 events_removed 表）：打开后补上表，对账删除照常记录。"""
    path = tmp_path / "old.sqlite3"
    st = Storage(path)
    st.conn.execute("DROP TABLE IF EXISTS events_removed")
    st.conn.commit()
    st.close()
    st = Storage(path)
    tables = {r[0] for r in st.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "events_removed" in tables
    st.upsert_event(macro("fomc:2026-8", date(2026, 12, 9)), utc(2026, 11, 1))
    removed = st.reconcile_events("fed", set(), utc(2026, 11, 2), date(2026, 11, 2), date(2027, 2, 1))
    assert [e.key for e in removed] == ["macro:fomc:2026-8"]
    assert [(e.key, c) for e, c, _ in st.events_changed_since(utc(2026, 11, 1, 12, 0))] == [("macro:fomc:2026-8", "removed")]
