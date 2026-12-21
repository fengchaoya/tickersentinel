"""交易日历到期：exchange_calendars 的日历有收录范围（多数交易所到“构造当天 + 1 年”，XSHG 4.13.2 只到 2026-12-31）。
越界时 MarketCalendar 先试着往后延，延不了抛 CalendarExpired；盯盘时只停那一组并提醒一次，其他组照常检测、推送。"""

import threading
import time
from datetime import date, timedelta

import pytest

from tickersentinel import market_calendar
from tickersentinel.jobs.monitor import MonitorGroup
from tickersentinel.market_calendar import CalendarExpired, MarketCalendar

from conftest import TARGET_DAY, at, build_market
from test_pipeline import make_monitor, no_llm

CRASH = {("MU", TARGET_DAY, 120 + i): -0.006 for i in range(5)}


class ExpiredClock:
    """模拟一个交易日历已到期的钟：切段就抛 CalendarExpired（和 XSHG 在 2027-01-01 之后一样）。"""

    def __init__(self, calendar: MarketCalendar):
        self.calendar = calendar

    def segment_at(self, ts):
        d = self.calendar.last_day + timedelta(days=4)
        raise CalendarExpired(self.calendar.exchange, d, self.calendar.first_day, self.calendar.last_day)


def test_out_of_range_date_raises_readable_error():
    cal = MarketCalendar("XSHG")
    cap = cal.max_day()
    if cap is None:
        pytest.skip("这个版本的 exchange_calendars 的 XSHG 日历能往后延")
    with pytest.raises(CalendarExpired) as e:
        cal.session(cap + timedelta(days=10))
    assert str(cap) in str(e.value) and "exchange_calendars" in str(e.value)


def test_rolling_calendar_extends_itself():
    """多数交易所的日历只排到构造当天 + 1 年：常驻进程跑过一年后越界时自动重建，不报错。"""
    cal = MarketCalendar("XNYS")
    assert cal.max_day() is None
    beyond = cal.last_day + timedelta(days=30)
    assert cal.next_session(beyond).day >= beyond
    assert cal.last_day >= beyond


async def test_expired_calendar_stops_only_that_group(calendar, settings):
    settings.monitor.price.day_pct = [8.0, 12.0]  # 只看急跌规则
    m = build_market(calendar, shocks=CRASH)
    mon, storage, notifier = make_monitor(settings, calendar, m, no_llm(settings))
    # 到期的组排在前面：原来异常飞出循环，排在后面的美股组整轮不检测
    mon.groups.insert(0, MonitorGroup(key="XSHG", clock=ExpiredClock(MarketCalendar("XSHG")), symbols=["300308.SZ"]))

    alerts = await mon.tick(now=at(m.target, 125))  # 不抛异常：到期不算检测失败
    await mon.drain()
    assert [a.symbol for a in alerts] == ["MU"]
    kinds = [msg.kind for _, msg in notifier.sent]
    assert kinds.count("error") == 1 and "alert" in kinds
    notice = next(msg for _, msg in notifier.sent if msg.kind == "error")
    assert "XSHG" in notice.body and "exchange-calendars" in notice.body
    assert "XSHG" in mon._expired

    await mon.tick(now=at(m.target, 126))  # 只提醒一次
    assert [msg.kind for _, msg in notifier.sent].count("error") == 1


async def test_other_group_error_does_not_block_push(calendar, settings):
    """切段出的其他错（不只是日历到期）也只算那一组的：别的组的异动照样当场推出去。"""

    class BrokenClock:
        def segment_at(self, ts):
            raise RuntimeError("boom")

    settings.monitor.price.day_pct = [8.0, 12.0]
    m = build_market(calendar, shocks=CRASH)
    mon, storage, notifier = make_monitor(settings, calendar, m, no_llm(settings))
    mon.groups.insert(0, MonitorGroup(key="broken", clock=BrokenClock(), symbols=["X"]))

    with pytest.raises(RuntimeError):  # 照旧报给 App 记连续失败
        await mon.tick(now=at(m.target, 125))
    await mon.drain()
    assert "alert" in [msg.kind for _, msg in notifier.sent]  # 但美股组的急跌已经推出去了


def test_calendar_warnings_before_expiry(calendar, settings):
    m = build_market(calendar)
    mon, _, _ = make_monitor(settings, calendar, m, no_llm(settings))
    xshg = MarketCalendar("XSHG")
    if xshg.max_day() is None:
        pytest.skip("这个版本的 exchange_calendars 的 XSHG 日历能往后延")
    mon.groups.append(MonitorGroup(key="XSHG", clock=ExpiredClock(xshg), symbols=["300308.SZ"]))
    assert mon.calendar_warnings(xshg.last_day - timedelta(days=100)) == []
    (w,) = mon.calendar_warnings(xshg.last_day - timedelta(days=20))
    assert "XSHG" in w and "还剩 20 天" in w and "300308.SZ" in w
    (w,) = mon.calendar_warnings(xshg.last_day + timedelta(days=1))
    assert "已经到期" in w
    assert all("XNYS" not in x for x in mon.calendar_warnings(date(2026, 11, 21)))  # 能往后延的日历不提醒


def test_calendars_are_built_one_at_a_time(monkeypatch):
    """exchange_calendars 算韩国节假日时改全局状态：网页的几个线程同时建日历会抛“Length of values…”，所以构造要排队。"""
    real, inside, most = market_calendar.xcals.get_calendar, [], []

    def slow(*a, **k):
        inside.append(1)
        most.append(len(inside))
        time.sleep(0.02)
        inside.pop()
        return real("XNYS")

    monkeypatch.setattr(market_calendar.xcals, "get_calendar", slow)
    threads = [threading.Thread(target=MarketCalendar, args=("XKRX",)) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(most) == 4 and max(most) == 1


def test_calendars_are_only_built_through_the_lock():
    from pathlib import Path

    root = Path(market_calendar.__file__).parent
    users = [p.name for p in root.rglob("*.py") if "xcals.get_calendar(" in p.read_text(encoding="utf-8")]
    assert users == ["market_calendar.py"]
