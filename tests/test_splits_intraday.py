"""现取的分钟线按拆股换算（2026-11-21：SNDK 11-20 一拆八之后，回放里拆股前的每一段都成了“较昨收 +690%”）。
Yahoo 的历史 1 分钟线、Hyperliquid 的夜盘不按拆股换算，日线和参照价换算过：detect/splits.adjust_splits 把旧价格换成新价格。"""

from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from tickersentinel.detect.splits import adjust_frame, adjust_splits, split_events
from tickersentinel.jobs.replay import run_replay
from tickersentinel.timeutil import ET, UTC

from conftest import isolate
from test_segments import SegPrices, et, make_bars, us_segments

SPLIT = date(2026, 10, 9)  # 除权日（周五）
RATIO = 8.0


def with_splits(daily: pd.DataFrame, day: date = SPLIT, ratio: float = RATIO) -> pd.DataFrame:
    d = daily.copy()
    d["splits"] = 0.0
    d.loc[pd.Timestamp(day), "splits"] = ratio
    return d


def unadjusted(bars: pd.DataFrame, switch: datetime, ratio: float = RATIO) -> pd.DataFrame:
    """switch 以前的 K 线还是旧价格（Yahoo 历史分钟线不换算拆股）。"""
    out = bars.copy()
    old = out.index < switch
    for col in ("open", "high", "low", "close"):
        if col in out:
            out.loc[old, col] *= ratio
    if "volume" in out:
        out.loc[old, "volume"] /= ratio
    return out


def test_split_events_ignore_tiny_and_missing():
    idx = pd.DatetimeIndex([pd.Timestamp("2026-10-07"), pd.Timestamp("2026-10-08"), pd.Timestamp("2026-10-09")])
    d = pd.DataFrame({"close": [1.0, 1.0, 1.0], "splits": [0.0, 1.02, 8.0]}, index=idx)
    assert split_events(d) == [(date(2026, 10, 9), 8.0)]
    assert split_events(d.drop(columns="splits")) == []


def test_old_bars_rescaled_new_bars_untouched(calendar):
    segs = us_segments(calendar, SPLIT)
    mu, mu_d = make_bars(segs)
    mu["volume"] = 1000.0
    dirty = unadjusted(mu, et(SPLIT, 4))  # 除权日盘前起是新价格（实测 SOXX 11-05 04:00 起就是新价）
    fixed = adjust_frame(dirty, with_splits(mu_d), symbol="MU")
    np.testing.assert_allclose(fixed["close"].to_numpy(), mu["close"].to_numpy(), rtol=1e-12)
    old = mu.index < et(SPLIT, 4)
    np.testing.assert_allclose(fixed.loc[old, "volume"].to_numpy(), 1000.0)  # 量 × 比例
    again = adjust_frame(fixed, with_splits(mu_d))  # 已经是新价格：不会再除
    np.testing.assert_allclose(again["close"].to_numpy(), mu["close"].to_numpy(), rtol=1e-12)


def test_night_contract_switches_the_evening_before():
    """夜盘合约在除权日前一晚 20:08 就换了口径（SNDK 11-19 实测），Yahoo 记的拆股时刻是除权日 09:30：按价格判断，不按时刻切。"""
    eve = date(2026, 10, 8)
    idx = pd.date_range(datetime(2026, 10, 8, 16, 0, tzinfo=ET), datetime(2026, 10, 9, 10, 0, tzinfo=ET),
                        freq="1min").tz_convert(UTC)
    rng = np.random.default_rng(5)
    px = 100.0 * np.exp(np.cumsum(rng.normal(0, 0.0005, len(idx))))
    clean = pd.DataFrame({"close": px, "volume": 0.0}, index=idx)
    dirty = unadjusted(clean, datetime(2026, 10, 8, 20, 8, tzinfo=ET))
    daily = with_splits(pd.DataFrame({"close": [px[0] * 0.99, px[0], px[-1]]},
                                     index=pd.DatetimeIndex([pd.Timestamp(eve - timedelta(days=1)), pd.Timestamp(eve),
                                                             pd.Timestamp(SPLIT)])))
    fixed = adjust_frame(dirty, daily)
    np.testing.assert_allclose(fixed["close"].to_numpy(), px, rtol=1e-12)


def test_no_splits_column_or_old_split_leaves_bars_alone(calendar):
    segs = us_segments(calendar, SPLIT)
    mu, mu_d = make_bars(segs)
    assert adjust_splits({"MU": mu}, {"MU": mu_d})["MU"] is mu  # 日线没有 splits 列（Alpaca 兜底）：不动
    long_ago = with_splits(mu_d, day=mu_d.index[0].date() - timedelta(days=30))
    assert adjust_frame(mu, long_ago) is mu  # 分钟线开始以前的拆股：都已经是新价格


@pytest.mark.parametrize("switch", [(SPLIT, 4), (date(2026, 10, 8), 18)])
async def test_replay_after_a_split_matches_clean_data(settings, calendar, switch):
    """拆股以后回放：拆股前的历史分钟线是旧价格、日线是新价格。换算以后和拿干净数据回放完全一样（原来每段都是“+700%”）。"""
    segs = us_segments(calendar, SPLIT, n_prior=8)
    mu, mu_d = make_bars(segs, shocks={(("pre", SPLIT), 30): 0.06, (("regular", date(2026, 10, 8)), 120): -0.06})
    daily = with_splits(mu_d)
    isolate(settings, ("MU",))
    now = et(SPLIT, 21)
    clean = await run_replay(settings, calendar, SegPrices({"MU": mu}, {"MU": daily}), days=2, now=now)
    dirty_bars = unadjusted(mu, et(*switch))  # 除权日盘前起是新价；或者前一天盘后中途就换了
    dirty = await run_replay(settings, calendar, SegPrices({"MU": dirty_bars}, {"MU": daily}), days=2, now=now)
    sig = lambda r: [(a.ts, a.segment, tuple((t.rule, t.direction, t.level_pct) for t in a.triggers))  # noqa: E731
                     for _, a in r.alerts]
    assert clean.alerts and sig(dirty) == sig(clean)
    assert all(abs(t.move_pct) < 20 for _, a in dirty.alerts for t in a.triggers)


def yahoo_raw(rows, symbol="SNDK"):
    """yf.download(actions=True) 的样子：(代码, 字段) 两层列。rows = [(日期, 收盘, 拆股)]。"""
    idx = pd.DatetimeIndex([pd.Timestamp(d) for d, _, _ in rows])
    cols = pd.MultiIndex.from_product([[symbol], ["Open", "Close", "Stock Splits"]])
    return pd.DataFrame([[c if c == c else 89.9, c, s] for _, c, s in rows], index=idx, columns=cols)


def test_split_on_a_row_without_close_is_kept():
    """Yahoo 把 SNDK 除权日（11-20）的 Close 记成 NaN、Stock Splits 8.0：那一行照旧丢掉，拆股要留下来。"""
    from tickersentinel.detect.baseline import split_ratio
    from tickersentinel.sources.prices_yfinance import _to_date_index, split_by_symbol

    raw = yahoo_raw([("2026-11-18", 97.03, 0.0), ("2026-11-19", 94.39, 0.0), ("2026-11-20", float("nan"), 8.0)])
    df = _to_date_index(split_by_symbol(raw, ["SNDK"])["SNDK"])
    assert df.index[-1] == pd.Timestamp("2026-11-19")  # 没有收盘的那一行不进日线
    assert split_events(df) == [(date(2026, 11, 20), 8.0)]
    assert split_ratio(df, date(2026, 11, 20)) == 8.0


def test_official_daily_fills_a_missing_completed_day():
    """主源缺了已经收盘的 11-20：用官方日线补上（否则周一的“昨收”退回 11-19）；今天那一行不补；attrs 里的拆股保留。"""
    from tickersentinel.detect.baseline import prev_close_from_daily
    from tickersentinel.sources.prices_routing import apply_official_closes
    from tickersentinel.sources.prices_yfinance import _to_date_index, split_by_symbol

    raw = yahoo_raw([("2026-11-18", 97.03, 0.0), ("2026-11-19", 94.39, 0.0), ("2026-11-20", float("nan"), 8.0)])
    prim = {"SNDK": _to_date_index(split_by_symbol(raw, ["SNDK"])["SNDK"])}
    days = pd.DatetimeIndex([pd.Timestamp(d) for d in ("2026-11-18", "2026-11-19", "2026-11-20", "2026-11-23")])
    off = {"SNDK": pd.DataFrame({"open": [1.0] * 4, "close": [97.0, 94.4, 79.3, 80.0], "volume": [1.0] * 4}, index=days)}
    out = apply_official_closes(prim, off, today=date(2026, 11, 23))["SNDK"]
    assert list(out.index) == list(days[:3])  # 补上 11-20；11-23（今天，可能还没收盘）不补
    assert prev_close_from_daily(out, date(2026, 11, 23)) == pytest.approx(79.3)
    assert out.loc[pd.Timestamp("2026-11-20"), "splits"] == 8.0 and split_events(out) == [(date(2026, 11, 20), 8.0)]


async def test_reference_falls_back_to_intraday_when_daily_misses_the_last_session(settings, calendar):
    """没有官方日线、日线缺了上一个交易日：参照价用那天收盘时刻的分钟价，不退回更早一天的收盘。"""
    from tickersentinel.jobs.monitor import build_groups, prepare_context

    day = date(2026, 10, 9)
    segs = us_segments(calendar, day)
    mu, mu_d = make_bars(segs)
    isolate(settings, ("MU",))
    group = next(g for g in build_groups(settings, calendar) if g.key == "us")
    pre = next(g for g in segs if g.kind == "pre" and g.day == day)
    full = await prepare_context(settings, group, pre, SegPrices({"MU": mu}, {"MU": mu_d}))
    gap = mu_d.drop(index=pd.Timestamp("2026-10-08"))
    ctx = await prepare_context(settings, group, pre, SegPrices({"MU": mu}, {"MU": gap}))
    last = mu[mu.index < et(date(2026, 10, 8), 16)]["close"].iloc[-1]
    assert ctx.prev_close["MU"] == pytest.approx(float(last)) == pytest.approx(full.prev_close["MU"])


def test_ex_date_bars_are_never_divided_even_with_a_big_move():
    """5:4 拆股、除权日那一行日线缺了（拆股只在 attrs 里）、除权日又大涨 16%：除权日 04:00 起的 K 线不交给按价位的判断，
    不会被当成旧价格再除一次（审查 S-2 的反向情形）。"""
    ex = date(2026, 11, 13)
    idx = pd.date_range(datetime(2026, 11, 12, 4, 0, tzinfo=ET), datetime(2026, 11, 13, 19, 59, tzinfo=ET),
                        freq="1min").tz_convert(UTC)
    new = np.where(idx < datetime(2026, 11, 13, 4, 0, tzinfo=ET), 80.0, 92.8)  # 前一天 80（新口径），除权日 +16%
    raw = np.where(idx < datetime(2026, 11, 13, 4, 0, tzinfo=ET), new * 1.25, new)
    daily = pd.DataFrame({"close": [80.0, 80.0]}, index=pd.DatetimeIndex([pd.Timestamp("2026-11-11"), pd.Timestamp("2026-11-12")]))
    daily.attrs["splits"] = {ex: 1.25}
    fixed = adjust_frame(pd.DataFrame({"close": raw, "volume": 0.0}, index=idx), daily, symbol="MU")
    np.testing.assert_allclose(fixed["close"].to_numpy(), new, rtol=1e-12)


def test_missing_previous_day_is_repaired_in_daily_for_baskets(settings, calendar):
    """日线缺了上一个交易日：补在日线里（不只改参照价），同业篮子的分钟线、参照价也跟着对（审查 S-3）。"""
    from tickersentinel.detect.basket import add_baskets
    from tickersentinel.jobs.monitor import build_groups, repair_daily

    day = date(2026, 10, 9)
    segs = us_segments(calendar, day)
    a, a_d = make_bars(segs, seed=3)
    b, b_d = make_bars(segs, seed=4)
    group = next(g for g in build_groups(settings, calendar) if g.key == "us")
    pre = next(g for g in segs if g.kind == "pre" and g.day == day)
    gap = {"A": a_d.drop(index=pd.Timestamp("2026-10-08")), "B": b_d}
    fixed = repair_daily(group, pre, {"A": a, "B": b}, gap)
    assert pd.Timestamp("2026-10-08") in fixed["A"].index and "A" in gap and pd.Timestamp("2026-10-08") not in gap["A"].index
    last = float(a[a.index < et(date(2026, 10, 8), 16)]["close"].iloc[-1])
    assert fixed["A"].loc[pd.Timestamp("2026-10-08"), "close"] == pytest.approx(last)
    bars = {"A": a[a.index >= pre.open], "B": b[b.index >= pre.open]}
    good, _ = add_baskets({"basket:t": ["A", "B"]}, intraday=bars, daily={"A": a_d, "B": b_d})
    repaired, _ = add_baskets({"basket:t": ["A", "B"]}, intraday=bars, daily=fixed)
    first = good["basket:t"]["close"].iloc[0]
    assert repaired["basket:t"]["close"].iloc[0] == pytest.approx(first, rel=1e-3)
