"""分钟线库的拆股换算（barstore.apply_split / split_factor、BarCollector.check_splits、prices_yfinance.split_events）。

2026-11-07：SOXX 11-05 一拆三，Yahoo 把历史全部换成了新价格，库里早先存下的还是旧价格，宏观页 1 个月窗口算出 −76%（实际 −29%）。
换算按 Yahoo 换算过拆股的日收盘逐根判断。全部离线（合成的分钟线、假的拆股来源）。"""

from __future__ import annotations

import asyncio
from datetime import date, datetime

import numpy as np
import pandas as pd
import pytest

from tickersentinel.barstore import BarStore
from tickersentinel.jobs.collect import BarCollector, may_split
from tickersentinel.sources.prices_yfinance import split_events
from tickersentinel.timeutil import UTC

SPLIT_DAY = date(2026, 11, 5)  # 除权日（美东），美股盘前 04:00 ET = 09:00 UTC 起就是新价格
D = lambda m, d, h=0: datetime(2026, m, d, h, tzinfo=UTC)  # noqa: E731


def bars(start: datetime, end: datetime, level: float, seed: int) -> pd.DataFrame:
    """新价格口径的合成 1 分钟线（只在美股白天 13:00–21:00 UTC 有，像个股）。"""
    idx = pd.date_range(start, end, freq="1min", tz=UTC, inclusive="left")
    idx = idx[(idx.hour >= 13) & (idx.hour < 21)]
    rng = np.random.default_rng(seed)
    close = level * np.exp(np.cumsum(rng.normal(0, 0.0005, len(idx))))
    return pd.DataFrame({"open": close, "high": close * 1.001, "low": close * 0.999, "close": close, "volume": 100.0},
                        index=idx)


def daily_closes(*frames: pd.DataFrame) -> dict[date, float]:
    """Yahoo 换算过拆股的日收盘（新价格口径）：每天最后一根。"""
    c = pd.concat(frames)["close"]
    return {d: float(v) for d, v in c.groupby(c.index.date).last().items()}


def old(df: pd.DataFrame, ratio: float) -> pd.DataFrame:
    """拆股前按旧价格存进库的样子（价 × ratio，量 ÷ ratio）。"""
    out = df.copy()
    for col in ("open", "high", "low", "close"):
        out[col] = out[col] * ratio
    out["volume"] = out["volume"] / ratio
    return out


def closes(st: BarStore, sym: str, a: datetime, b: datetime) -> pd.Series:
    return st.series([sym], a, b)[sym]["close"]


def test_apply_split_rescales_only_old_bars():
    pre = bars(D(11, 3), D(11, 5), 150.0, 1)
    post = bars(D(11, 5), D(11, 7), 148.0, 2)
    st = BarStore(":memory:")
    st.upsert("SOXX", old(pre, 3.0))
    st.upsert("SOXX", post)  # 除权日起是新价格
    ref = daily_closes(pre, post)
    assert closes(st, "SOXX", D(11, 4), D(11, 5)).iloc[-1] > 400  # 旧价格
    assert st.apply_split("SOXX", SPLIT_DAY, 3.0, ref) == len(pre)
    got = closes(st, "SOXX", D(11, 3), D(11, 7))
    assert got.to_numpy() == pytest.approx(pd.concat([pre, post])["close"].to_numpy())
    df = st.series(["SOXX"], D(11, 4, 13), D(11, 4, 14))["SOXX"]
    assert df["volume"].iloc[0] == pytest.approx(100.0)  # 量 × 3 回到新口径
    # 再调一次：已经是新价格的不会再除
    assert st.split_applied("SOXX", SPLIT_DAY) and st.apply_split("SOXX", SPLIT_DAY, 3.0, ref) == 0
    assert closes(st, "SOXX", D(11, 3), D(11, 7)).to_numpy() == pytest.approx(got.to_numpy())


@pytest.mark.parametrize("ratio,gap", [(2.0, 1.45), (1.5, 1.25), (1.25, 1.13), (3.0, 1.8)])
def test_apply_split_survives_big_gaps_between_old_days(ratio, gap):
    """审查发现：一根接一根往前推时，两根之间跳得比 √ratio 还多（财报跳空），再往前就全判反了。按每天的日收盘判断不会。"""
    d3 = bars(D(11, 3), D(11, 4), 100.0, 3)
    d4 = bars(D(11, 4), D(11, 5), 100.0 * gap, 4)
    post = bars(D(11, 6), D(11, 7), 100.0 * gap, 5)
    st = BarStore(":memory:")
    st.upsert("ABC", old(d3, ratio))
    st.upsert("ABC", old(d4, ratio))
    st.upsert("ABC", post)
    assert st.apply_split("ABC", SPLIT_DAY, ratio, daily_closes(d3, d4, post)) == len(d3) + len(d4)
    assert closes(st, "ABC", D(11, 3), D(11, 4)).median() == pytest.approx(d3["close"].median(), rel=1e-6)


def test_apply_split_leaves_already_adjusted_history_alone():
    """拆股以后才补的历史（Yahoo 给的已经是新价格）：不能再除一次。"""
    pre, post = bars(D(11, 3), D(11, 5), 150.0, 6), bars(D(11, 5), D(11, 7), 148.0, 7)
    st = BarStore(":memory:")
    st.upsert("SOXX", pre)
    st.upsert("SOXX", post)
    assert st.apply_split("SOXX", SPLIT_DAY, 3.0, daily_closes(pre, post)) == 0
    assert closes(st, "SOXX", D(11, 3), D(11, 5)).min() > 100


def test_apply_split_on_the_ex_date_and_mixed_tables():
    """除权日当天就能换（不必等到第二天有数据）；一部分旧价格已经压成 5 分钟线、一部分后来补成了新价格：两张表都换。"""
    a = bars(D(10, 1), D(10, 2), 150.0, 8)
    b = bars(D(10, 2), D(10, 3), 151.0, 9)
    c = bars(D(11, 4), D(11, 5), 149.0, 10)
    today = bars(D(11, 5, 13), D(11, 5, 15), 148.0, 11)
    st = BarStore(":memory:")
    st.upsert("SOXX", old(a, 3.0))
    st.compact(D(10, 2))  # 压成 5 分钟线
    st.upsert("SOXX", b)  # 已是新价
    st.upsert("SOXX", old(c, 3.0))
    st.upsert("SOXX", today)  # 除权日上午：库里还没有第二天的数据
    assert st.apply_split("SOXX", SPLIT_DAY, 3.0, daily_closes(a, b, c, today)) > 0
    got = closes(st, "SOXX", D(9, 30), D(11, 6))
    assert got.min() > 100 and got.max() < 200


def test_apply_split_refetched_old_bars_are_fixed_on_rescan():
    """换算以后，补历史又把旧价格写回来（夜盘的成交历史不会换算）：再扫一遍就换掉，累计行数。"""
    pre, post = bars(D(11, 3), D(11, 5), 150.0, 12), bars(D(11, 5), D(11, 7), 148.0, 13)
    ref = daily_closes(pre, post)
    st = BarStore(":memory:")
    st.upsert("MU", old(pre, 3.0))
    st.upsert("MU", post)
    assert st.apply_split("MU", SPLIT_DAY, 3.0, ref) == len(pre)
    st.upsert("MU", old(pre.iloc[:60], 3.0))  # 补历史写回 60 根旧价格
    assert st.apply_split("MU", SPLIT_DAY, 3.0, ref) == 60
    assert closes(st, "MU", D(11, 3), D(11, 5)).max() < 200
    assert st.conn.execute("SELECT rows FROM splits WHERE symbol = 'MU'").fetchone()[0] == len(pre) + 60


def test_apply_split_reverse_tiny_and_no_reference():
    pre, post = bars(D(11, 3), D(11, 5), 100.0, 14), bars(D(11, 5), D(11, 7), 100.0, 15)
    st = BarStore(":memory:")
    st.upsert("ABC", old(pre, 0.1))  # 十股合一：旧价格是新价格的 1/10
    st.upsert("ABC", post)
    assert st.apply_split("ABC", SPLIT_DAY, 0.1, {}) == 0 and not st.split_applied("ABC", SPLIT_DAY)  # 没参照：不记，下次再试
    assert st.apply_split("ABC", SPLIT_DAY, 0.1, daily_closes(pre, post)) == len(pre)
    assert closes(st, "ABC", D(11, 3), D(11, 5)).min() > 50
    assert st.apply_split("ABC", date(2026, 11, 6), 1.02, daily_closes(pre, post)) == 0  # 太小：只记不换
    assert st.split_applied("ABC", date(2026, 11, 6))


def test_split_factor_for_prices_recorded_before_the_split():
    st = BarStore(":memory:")
    st.conn.execute("INSERT INTO splits VALUES ('MU', '2026-11-05', 3.0, 10, 'x'), ('MU', '2026-11-20', 2.0, 0, 'x'), "
                    "('MU', '2026-11-25', 1.02, 0, 'x')")
    assert st.split_factor("MU", D(11, 4, 20)) == pytest.approx(6.0)  # 之后拆了两次（1.02 太小不算）
    assert st.split_factor("MU", D(11, 6)) == pytest.approx(2.0)
    assert st.split_factor("MU", D(11, 21)) == 1.0 and st.split_factor("SNDK", D(11, 1)) == 1.0


def test_split_events_parses_download_and_may_split():
    idx = pd.DatetimeIndex([pd.Timestamp("2026-11-04"), pd.Timestamp("2026-11-05")])
    cols = pd.MultiIndex.from_product([["SOXX", "MU"], ["Close", "Stock Splits"]])
    df = pd.DataFrame([[150.14, 0.0, 100.0, 0.0], [131.9, 3.0, 101.0, 0.0]], index=idx, columns=cols)
    assert split_events(df, ["SOXX", "MU"]) == {
        "SOXX": ([(date(2026, 11, 5), 3.0)], {date(2026, 11, 4): 150.14, date(2026, 11, 5): 131.9})}
    assert split_events(None, ["SOXX"]) == {}
    assert may_split("SOXX") and may_split("000660.KS") and may_split("285A.T")
    assert not any(may_split(s) for s in ("ES=F", "JPY=X", "^VIX", "BTC-USD", "ZQZ26.CBT", "night:memory:XKRX"))


class FakeSplits:
    def __init__(self, events):
        self.events = events
        self.asked: list[str] = []

    async def splits(self, symbols, since):
        self.asked = list(symbols)
        return {s: e for s, e in self.events.items() if s in symbols}


def test_check_splits_rescans_recent_and_skips_non_equities(settings):
    from tickersentinel.market_calendar import MarketCalendar

    pre, post = bars(D(11, 3), D(11, 5), 150.0, 16), bars(D(11, 5), D(11, 7), 148.0, 17)
    st = BarStore(":memory:")
    st.upsert("SOXX", old(pre, 3.0))
    st.upsert("SOXX", post)
    st.upsert("ES=F", bars(D(11, 3), D(11, 4), 6800.0, 18))
    src = FakeSplits({"SOXX": ([(SPLIT_DAY, 3.0)], daily_closes(pre, post))})
    now = [D(11, 7)]
    c = BarCollector(settings, MarketCalendar("XNYS"), st, day=src, clock=lambda: now[0])
    assert asyncio.run(c.check_splits()) == {"SOXX": len(pre)}
    assert src.asked == ["SOXX"]  # 期货不去查
    st.upsert("SOXX", old(pre.iloc[:30], 3.0))  # 补历史写回旧价格
    assert asyncio.run(c.check_splits()) == {"SOXX": 30}  # 近期的拆股每次都重扫
    st.upsert("SOXX", old(pre.iloc[:30], 3.0))
    now[0] = D(12, 30)  # 早就过了 RESCAN_DAYS：换算过一次就不再扫
    assert asyncio.run(c.check_splits()) == {}


def test_apply_split_volatile_day_small_ratio():
    """第二轮审查的例子：5:4 拆股，前一天开盘 −13%（87）、收盘拉回 100，一根一根比时早上那一截判不出来。按段的中位数判。"""
    idx = pd.date_range(D(11, 3, 13), D(11, 3, 20), freq="1min", tz=UTC, inclusive="left")
    day = pd.DataFrame({"close": np.linspace(87.0, 100.0, len(idx))}, index=idx)
    for col in ("open", "high", "low"):
        day[col] = day["close"]
    day["volume"] = 100.0
    nxt = bars(D(11, 4), D(11, 5), 101.0, 19)
    post = bars(D(11, 5), D(11, 7), 101.0, 20)
    st = BarStore(":memory:")
    st.upsert("SNDK", old(day, 1.25))
    st.upsert("SNDK", old(nxt, 1.25))
    st.upsert("SNDK", post)
    assert st.apply_split("SNDK", SPLIT_DAY, 1.25, daily_closes(day, nxt, post)) == len(day) + len(nxt)
    got = closes(st, "SNDK", D(11, 3), D(11, 4))
    assert got.to_numpy() == pytest.approx(day["close"].to_numpy())


def test_apply_split_scale_change_inside_one_run():
    """同一来源连续的一段里换了口径（夜盘合约在半夜按拆股换算）：段内跟中位数差一个比例的那几根单独判。"""
    night = bars(D(11, 4, 13), D(11, 4, 17), 150.0, 21)  # 4 小时一段
    mixed = old(night, 3.0)
    mixed.iloc[-30:] = night.iloc[-30:]  # 最后半小时已经是新价格
    post = bars(D(11, 5), D(11, 6), 149.0, 22)
    st = BarStore(":memory:")
    st.upsert("MU", mixed, "hyperliquid")
    st.upsert("MU", post)
    assert st.apply_split("MU", SPLIT_DAY, 3.0, daily_closes(night, post)) == len(night) - 30
    assert closes(st, "MU", D(11, 4), D(11, 5)).to_numpy() == pytest.approx(night["close"].to_numpy())


def test_daily_split_column_and_carry_fit():
    from datetime import datetime as dt

    from tickersentinel.detect.baseline import Extremes, _fit_scale, split_ratio
    from tickersentinel.sources.prices_yfinance import split_by_symbol

    idx = pd.DatetimeIndex([pd.Timestamp("2026-11-04"), pd.Timestamp("2026-11-05")])
    cols = pd.MultiIndex.from_product([["SOXX"], ["Open", "Close", "Stock Splits"]])
    df = split_by_symbol(pd.DataFrame([[152.0, 150.14, 0.0], [143.0, 131.9, 3.0]], index=idx, columns=cols), ["SOXX"])["SOXX"]
    assert "splits" in df.columns  # 日线带上拆股列（actions=True）
    assert split_ratio(df, date(2026, 11, 5)) == 3.0 and split_ratio(df, date(2026, 11, 4)) is None
    bare = df.drop(columns="splits")
    bare.attrs = {}
    assert split_ratio(bare, date(2026, 11, 5)) is None  # 没有拆股信息（Alpaca 兜底的日线）
    t = dt(2026, 11, 5, 3, tzinfo=UTC)
    old_night = Extremes(456.0, t, 441.0, t, "night", "night")  # 除权日前一晚的夜盘还是旧价格
    fit = _fit_scale(old_night, 150.14, 3.0)
    assert fit.hi == pytest.approx(152.0) and fit.lo == pytest.approx(147.0)
    assert _fit_scale(old_night, 150.14, None) is None  # 不知道拆股：差太多就不带
    normal = Extremes(155.0, t, 146.0, t, "pre", "pre")
    assert _fit_scale(normal, 150.14, 3.0) == normal and _fit_scale(normal, 150.14, None) == normal
