"""交易日历：基于 exchange_calendars，自动处理节假日与提前收盘（如感恩节次日 13:00 ET 收盘）。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import pandas as pd
from exchange_calendars.errors import DateOutOfBounds

from tickersentinel.timeutil import ET, UTC

NIGHT_OPEN, NIGHT_CLOSE = time(20, 0), time(4, 0)  # 美股夜盘（美东）：前一天 20:00 到当天 04:00


@dataclass(frozen=True)
class Session:
    day: date
    open: datetime  # UTC
    close: datetime  # UTC
    break_start: datetime | None = None  # 午休（东京 11:30–12:30、上海深圳 11:30–13:00、香港 12:00–13:00）；没有午休为 None
    break_end: datetime | None = None

    @property
    def minutes(self) -> int:
        return int((self.close - self.open).total_seconds() // 60)

    @property
    def break_offsets(self) -> tuple[int, int] | None:
        """午休在分钟网格里的位置：(午休开始, 午休结束) 距开盘的分钟数；没有午休为 None。"""
        if self.break_start is None or self.break_end is None:
            return None
        return (int((self.break_start - self.open).total_seconds() // 60),
                int((self.break_end - self.open).total_seconds() // 60))

    @property
    def early_close(self) -> bool:
        return self.minutes < 390

    def contains(self, ts: datetime) -> bool:
        return self.open <= ts < self.close


EXPIRY_WARN_DAYS = 60  # 交易日历离到期不到这么多天时，启动消息和 tsen check 提醒升级 exchange_calendars


class CalendarExpired(Exception):
    """日期超出了 exchange_calendars 收录的范围。多数交易所的日历只排到“构造当天 + 1 年”（MarketCalendar 会自动重建），
    有的交易所节假日只录到某一年（XSHG 4.13.2 只到 2026-12-31），要升级 exchange_calendars 才能往后排。"""

    def __init__(self, exchange: str, day: date, first: date, last: date):
        self.exchange, self.day, self.first, self.last = exchange, day, first, last
        super().__init__(f"{exchange} 交易日历只收录到 {first}～{last}，查不了 {day}："
                         f"请升级 exchange_calendars（uv pip install -U exchange-calendars）后重启")


class MarketCalendar:
    def __init__(self, exchange: str = "XNYS"):
        self.exchange = exchange
        self._cal = xcals.get_calendar(exchange)
        self.tz = ZoneInfo(str(self._cal.tz))

    @property
    def first_day(self) -> date:
        return self._cal.first_session.date()

    @property
    def last_day(self) -> date:
        """日历收录的最后一个交易日。"""
        return self._cal.last_session.date()

    def max_day(self) -> date | None:
        """这个交易所的日历最远能排到哪天（节假日只录到某一年的交易所）；能随时间往后延的（多数交易所）为 None。"""
        bound = type(self._cal).bound_max()
        return None if bound is None else pd.Timestamp(bound).date()

    def _extend(self, day: date) -> bool:
        """day 晚于日历的最后一天时，按 exchange_calendars 允许的最远范围重建（常驻进程跑过一年后用得上）。"""
        if day <= self.last_day:
            return False
        end = pd.Timestamp(day) + pd.Timedelta(days=365)
        if (cap := self.max_day()) is not None:
            end = min(end, pd.Timestamp(cap))
        if end.date() <= self.last_day:
            return False
        try:
            self._cal = xcals.get_calendar(self.exchange, start=self._cal.first_session, end=end)
        except ValueError:
            return False
        return day <= self.last_day

    def _call(self, day: date, fn):
        """调 exchange_calendars；日期越界时先试着把日历往后延，仍然越界就抛 CalendarExpired（带升级提示）。"""
        try:
            return fn()
        except DateOutOfBounds:
            if self._extend(day):
                return fn()
            raise CalendarExpired(self.exchange, day, self.first_day, self.last_day) from None

    def is_session(self, day: date) -> bool:
        return bool(self._call(day, lambda: self._cal.is_session(pd.Timestamp(day))))

    def session(self, day: date) -> Session | None:
        ts = pd.Timestamp(day)
        if not self.is_session(day):
            return None
        bs, be = self._cal.session_break_start(ts), self._cal.session_break_end(ts)
        return Session(
            day=day,
            open=self._cal.session_open(ts).to_pydatetime().astimezone(UTC),
            close=self._cal.session_close(ts).to_pydatetime().astimezone(UTC),
            break_start=None if pd.isna(bs) else bs.to_pydatetime().astimezone(UTC),
            break_end=None if pd.isna(be) else be.to_pydatetime().astimezone(UTC),
        )

    def holiday_names(self, start: date, end: date) -> dict[date, str]:
        """[start, end] 内的例行休市日 → 英文名称（exchange_calendars 的 regular_holidays；临时休市不在内）。"""
        try:
            hol = self._cal.regular_holidays
            if hol is None:
                return {}
            names = hol.holidays(pd.Timestamp(start), pd.Timestamp(end), return_name=True)
        except Exception:
            return {}
        return {ts.date(): str(name) for ts, name in names.items()}

    def exchange_date(self, ts: datetime) -> date:
        return ts.astimezone(self.tz).date()

    def session_at(self, ts: datetime) -> Session | None:
        """ts 位于某个交易时段内（开盘 ≤ ts < 收盘）时返回该时段，否则 None。"""
        s = self.session(self.exchange_date(ts))
        return s if s and s.contains(ts) else None

    def previous_session(self, day: date) -> Session:
        """严格早于 day 的最近一个交易日。"""
        ts = pd.Timestamp(day)
        if self.is_session(day):
            prev = self._call(day, lambda: self._cal.previous_session(ts))
        else:
            prev = self._call(day, lambda: self._cal.date_to_session(ts, direction="previous"))
        return self.session(prev.date())  # type: ignore[return-value]

    def next_session(self, day: date) -> Session:
        """不早于 day 的最近一个交易日。"""
        ts = self._call(day, lambda: self._cal.date_to_session(pd.Timestamp(day), direction="next"))
        return self.session(ts.date())  # type: ignore[return-value]

    def sessions_before(self, day: date, n: int) -> list[Session]:
        """严格早于 day 的 n 个交易日（按时间升序）。"""
        last = self.previous_session(day)
        days = self._call(last.day, lambda: self._cal.sessions_window(pd.Timestamp(last.day), -n))
        return [self.session(d.date()) for d in days]  # type: ignore[misc]

    def sessions_between(self, start: date, end: date) -> list[Session]:
        days = self._call(end, lambda: self._cal.sessions_in_range(pd.Timestamp(start), pd.Timestamp(end)))
        return [self.session(d.date()) for d in days]  # type: ignore[misc]

    def last_completed_sessions(self, now: datetime, n: int) -> list[Session]:
        """截至 now 已经收盘的最近 n 个交易日。"""
        today = self.exchange_date(now)
        s = self.session(today)
        if s and now >= s.close:
            return [*self.sessions_before(today, n - 1), s] if n > 1 else [s]
        return self.sessions_before(today, n)


def night_window(calendar: MarketCalendar, day: date) -> tuple[datetime, datetime] | None:
    """交易日 day 的夜盘（UTC）：美东 day 前一天 20:00 到 day 04:00，和 Blue Ocean 等夜盘交易所、券商的 24 小时交易一致——
    周日晚上的算周一的；周五 20:00 到周日 20:00 是周末，没有夜盘；节假日的前一晚也没有（day 不是交易日）。"""
    if not calendar.is_session(day):
        return None
    start = datetime.combine(day - timedelta(days=1), NIGHT_OPEN, tzinfo=ET).astimezone(UTC)
    return start, datetime.combine(day, NIGHT_CLOSE, tzinfo=ET).astimezone(UTC)


def night_windows(calendar: MarketCalendar, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    """和 [start, end) 有重叠的夜盘时段（时间升序）。"""
    out = []
    d = start.astimezone(ET).date()
    last = end.astimezone(ET).date() + timedelta(days=1)
    while d <= last:
        w = night_window(calendar, d)
        if w is not None and w[0] < end and w[1] > start:
            out.append(w)
        d += timedelta(days=1)
    return out


def session_grid(session: Session) -> pd.DatetimeIndex:
    """交易时段内每分钟 K 线的起始时刻（UTC）。"""
    return pd.date_range(session.open, session.close - timedelta(minutes=1), freq="1min")
