"""夜盘数据的三处质量问题（2026-12-23，离线）：
1. Hyperliquid 没有成交的占位 K 线（量 0、开高低收 = 上一根收盘）不再当成真实成交：取数时丢掉，库里已有的清掉；
2. 白天那一路（Yahoo 出错时 Alpaca SIP 兜底）带出来的美股夜盘 K 线不进检测，夜盘只认 Hyperliquid；
3. 5 分钟线摊到每分钟的行记成 hyperliquid_5m，不覆盖库里已有的真 1 分钟线；库里以前混进 hyperliquid 的按样子找出来改标记。"""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from tickersentinel.barstore import NIGHT_COARSE_SOURCE, NIGHT_SOURCE, BarStore, find_coarse_runs
from tickersentinel.detect.baseline import five_min_returns, robust_std, session_frame
from tickersentinel.jobs.collect import BarCollector
from tickersentinel.jobs.monitor import drop_us_night, fetch_bars
from tickersentinel.market_calendar import Session
from tickersentinel.sources.base import PriceSource
from tickersentinel.sources.prices_overnight import to_frame
from tickersentinel.timeutil import ET

NIGHT = datetime(2026, 12, 14, 20, 0, tzinfo=ET)  # 周一晚（属于 12-15）


def candle(t: datetime, o: float, c: float, v: float, minutes: int = 1) -> dict:
    ms = int(t.timestamp() * 1000)
    return {"t": ms, "T": ms + minutes * 60_000 - 1, "o": str(o), "h": str(max(o, c)), "l": str(min(o, c)), "c": str(c), "v": str(v)}


# ───────── 1. 占位 K 线 ─────────


def test_to_frame_drops_placeholders_and_marks_spread_rows():
    one = to_frame([candle(NIGHT, 100, 101, 5), candle(NIGHT + timedelta(minutes=1), 101, 101, 0),  # 占位
                    candle(NIGHT + timedelta(minutes=2), 101, 102, 3)])
    assert list(one["close"]) == [101.0, 102.0] and not one["coarse"].any()
    five = to_frame([candle(NIGHT, 50, 51, 10, 5), candle(NIGHT + timedelta(minutes=5), 51, 51, 0, 5)], minutes=5)
    assert len(five) == 5 and five["coarse"].all() and list(five["close"]) == [50.0] * 4 + [51.0]  # 没成交的 5 分钟桶也丢
    assert to_frame([candle(NIGHT, 1, 1, 0)]).empty


def test_placeholders_no_longer_shrink_sigma():
    """LITE 式的稀疏夜盘：一半分钟没成交。占位 K 线当成真实成交时，没成交的 5 分钟桶贡献 0 收益，MAD σ 被压低。"""
    rng = np.random.default_rng(7)
    session = Session(day=date(2026, 12, 15), open=NIGHT.astimezone(UTC), close=(NIGHT + timedelta(hours=8)).astimezone(UTC))
    px, rows = 500.0, []
    for k in range(480):
        t = NIGHT + timedelta(minutes=k)
        if k and ((k - 1) // 5) % 3 == 0:  # 三个 5 分钟收益里有一个整段没成交（five_min_returns 看的是 (pos, pos+5]）
            rows.append(candle(t, px, px, 0))
            continue
        nxt = px * float(np.exp(rng.normal(0, 0.0008)))
        rows.append(candle(t, px, nxt, 4))
        px = nxt
    old = pd.DataFrame([(pd.Timestamp(r["t"], unit="ms", tz=UTC), float(r["c"]), float(r["v"])) for r in rows],
                       columns=["t", "close", "volume"]).set_index("t")
    sig_old = robust_std(five_min_returns(session_frame(old, session)).to_numpy())
    sig_new = robust_std(five_min_returns(session_frame(to_frame(rows), session)).to_numpy())
    assert sig_new > sig_old * 1.1  # 占位行算进去时 σ 明显偏小


# ───────── 3. 摊开的 5 分钟线 ─────────


class FakeNight(PriceSource):
    name = "fake-night"

    def __init__(self, frames):
        self.frames = frames

    async def intraday_bars(self, symbols, start, end=None, *, prepost=False):
        return {}

    async def daily_bars(self, symbols, lookback_days):
        return {}

    async def overnight_bars(self, symbols, start, end=None):
        return {s: df for s, df in self.frames.items() if s in symbols}


async def test_collector_stores_spread_rows_separately_and_never_over_real_minutes(tmp_path, settings, calendar):
    store = BarStore(tmp_path / "b.sqlite3")
    real = to_frame([candle(NIGHT + timedelta(minutes=k), 100 + k, 100.5 + k, 7) for k in range(10)])
    store.upsert("MU", real, NIGHT_SOURCE)  # 当时采下来的真 1 分钟线
    # 一个小时后重启、补 29 天：最早那一截 1 分钟线已经取不到，接口只给 5 分钟线（摊开）
    spread = to_frame([candle(NIGHT + timedelta(minutes=5 * k), 90, 91, 10, 5) for k in range(4)], minutes=5)
    fresh = to_frame([candle(NIGHT + timedelta(minutes=20 + k), 120, 121, 2) for k in range(3)])
    col = BarCollector(settings, calendar, store, night=FakeNight({"MU": pd.concat([spread, fresh])}))
    await col._fetch_night(["MU"], NIGHT.astimezone(UTC), (NIGHT + timedelta(hours=1)).astimezone(UTC))
    got = store.series(["MU"], NIGHT.astimezone(UTC), with_source=True)["MU"]
    first10 = got.iloc[:10]
    assert (first10["source"] == NIGHT_SOURCE).all() and list(first10["close"]) == list(real["close"])  # 真 1 分钟线没被换掉
    assert set(got["source"].iloc[10:20]) == {NIGHT_COARSE_SOURCE}  # 原来没有的分钟：摊开的补上，单独记来源
    assert set(got["source"].iloc[20:]) == {NIGHT_SOURCE} and len(got) == 23
    # 之后又采到这几分钟的真 1 分钟线（例如重叠重取）：可以覆盖摊开的
    store.upsert("MU", to_frame([candle(NIGHT + timedelta(minutes=12), 95, 96, 1)]), NIGHT_SOURCE)
    assert store.series(["MU"], NIGHT.astimezone(UTC), with_source=True)["MU"]["source"].iloc[12] == NIGHT_SOURCE
    assert store.last_ts("MU", source=NIGHT_SOURCE) == (NIGHT + timedelta(minutes=22)).astimezone(UTC)


def _old_db(path, rows):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE bars (symbol TEXT NOT NULL, ts INTEGER NOT NULL, open REAL, high REAL, low REAL, close REAL NOT NULL, "
                 "volume REAL, source TEXT, PRIMARY KEY (symbol, ts)) WITHOUT ROWID")
    conn.executemany("INSERT INTO bars VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
    conn.commit()
    conn.close()


def _spread_rows(sym: str, start: datetime, buckets: int, price: float = 50.0) -> list[tuple]:
    out = []
    t0 = int(start.timestamp())
    for b in range(buckets):
        o, c = price + b, price + b + 0.5
        for k in range(5):
            px = c if k == 4 else o
            out.append((sym, t0 + b * 300 + k * 60, px, px, px, px, 2.0, "hyperliquid"))
    return out


def test_old_database_is_cleaned_once(tmp_path):
    path = tmp_path / "old.sqlite3"
    t0 = int(NIGHT.timestamp())
    spread = _spread_rows("ANT", NIGHT, 12)  # 一个小时：摊开的
    lookalike = _spread_rows("ANT", NIGHT - timedelta(days=1), 2)  # 只有两个桶像摊开的：不改
    real = [("LITE", t0 + k * 60, 600 + k, 601 + k, 599 + k, 600.5 + k, 3.0, "hyperliquid") for k in range(20)]
    placeholders = [("LITE", t0 + (20 + k) * 60, 619.5, 619.5, 619.5, 619.5, 0.0, "hyperliquid") for k in range(5)]
    day = [("LITE", t0 + 9 * 3600 + k * 60, 610.0, 610.0, 610.0, 610.0, 0.0, "yfinance") for k in range(5)]  # Yahoo 盘前量 0：不是占位
    _old_db(path, [*spread, *lookalike, *real, *placeholders, *day])
    store = BarStore(path)
    src = dict(((s, t), src) for s, t, *_, src in store.conn.execute("SELECT symbol, ts, open, high, low, close, volume, source FROM bars"))
    assert all(src[(s, t)] == NIGHT_COARSE_SOURCE for s, t, *_ in spread)
    assert all(src[(s, t)] == NIGHT_SOURCE for s, t, *_ in [*lookalike, *real])
    assert not any((s, t) in src for s, t, *_ in placeholders) and all((s, t) in src for s, t, *_ in day)
    done = dict(store.conn.execute("SELECT name, detail FROM maintenance"))
    assert done == {"hl_placeholders": "5 rows deleted", "hl_coarse": "60 rows relabelled"}
    store.close()
    store = BarStore(path)  # 只做一次
    assert dict(store.conn.execute("SELECT name, detail FROM maintenance")) == done


def test_find_coarse_runs_respects_nights_and_gaps():
    a = _spread_rows("MU", NIGHT, 4)
    b = _spread_rows("MU", NIGHT + timedelta(minutes=25), 3)  # 中间缺一个桶（那 5 分钟没成交）不打断
    other_night = _spread_rows("MU", NIGHT + timedelta(days=1), 3)  # 下一晚只有 3 个：不够
    assert len(find_coarse_runs(sorted([*a, *b, *other_night]))) == 35


# ───────── 2. 兜底带出来的夜盘正股 ─────────


class DayWithSipNight(PriceSource):
    """Yahoo 出错、Alpaca SIP 兜底时的白天那一路：夜里也有 K 线（正股）。夜盘那一路是 Hyperliquid。"""

    name = "fallback"

    def __init__(self, day, night):
        self.day, self.night = day, night

    async def intraday_bars(self, symbols, start, end=None, *, prepost=False):
        return {s: df for s, df in self.day.items() if s in symbols}

    async def daily_bars(self, symbols, lookback_days):
        return {}

    async def overnight_bars(self, symbols, start, end=None):
        return {s: df for s, df in self.night.items() if s in symbols}


def _minutes(start: datetime, n: int, px: float) -> pd.DataFrame:
    idx = pd.date_range(start.astimezone(UTC), periods=n, freq="1min")
    return pd.DataFrame({"open": px, "high": px, "low": px, "close": px, "volume": 100.0}, index=idx)


async def test_fallback_night_rows_do_not_replace_hyperliquid():
    sip = pd.concat([_minutes(NIGHT - timedelta(hours=1), 60, 100.0),  # 盘后（白天那一路照用）
                     _minutes(NIGHT, 60, 101.0),  # SIP 的夜盘：不该进检测
                     _minutes(NIGHT + timedelta(hours=8), 30, 102.0)])  # 次日 04:00 起的盘前
    hl = _minutes(NIGHT, 60, 99.0)
    seoul = _minutes(NIGHT, 30, 7.0)  # 别的市场的代码不受影响
    prices = DayWithSipNight({"MU": sip, "000660.KS": seoul}, {"MU": hl})
    got = await fetch_bars(prices, ["MU", "000660.KS"], NIGHT - timedelta(hours=2), NIGHT + timedelta(hours=9),
                           prepost=True, night=True)
    mu = got["MU"]
    night = mu[(mu.index >= NIGHT) & (mu.index < NIGHT + timedelta(hours=8))]
    assert len(night) == 60 and (night["close"] == 99.0).all()  # 夜盘全是 Hyperliquid
    assert (mu["close"] == 100.0).sum() == 60 and (mu["close"] == 102.0).sum() == 30
    assert len(got["000660.KS"]) == 30
    # 不并夜盘的组不动（CME 的 ZQ*.CBT 这类 is_us_symbol 也认的代码，夜里是它自己的交易时段；美股 extended 的段本来就切不到夜里）
    zq = _minutes(NIGHT, 60, 96.3)
    day_only = await fetch_bars(DayWithSipNight({"ZQH27.CBT": zq}, {}), ["ZQH27.CBT"], NIGHT, NIGHT + timedelta(hours=2),
                                prepost=True, night=False)
    assert len(day_only["ZQH27.CBT"]) == 60


def test_drop_us_night_keeps_failed_and_handles_dst():
    from tickersentinel.sources.prices_yfinance import Bars

    bars = Bars(failed={"SNDK": "boom"})
    summer = datetime(2026, 7, 14, 19, 59, tzinfo=ET)  # 夏令时：美东 20:00 = 00:00 UTC
    bars["MU"] = _minutes(summer, 3, 1.0)
    out = drop_us_night(bars)
    assert out is bars and out.failed == {"SNDK": "boom"} and len(out["MU"]) == 1


async def test_spread_rows_do_not_fill_gaps_in_buckets_with_real_minutes(tmp_path, settings, calendar):
    """真 1 分钟线里没成交的分钟没有 K 线；之后补历史拿到的摊开 5 分钟线不能插进这些空位（同一个桶里混两种）。"""
    store = BarStore(tmp_path / "b.sqlite3")
    store.upsert("LITE", to_frame([candle(NIGHT + timedelta(minutes=k), 600, 601, 1) for k in (0, 2, 3)]), NIGHT_SOURCE)
    spread = to_frame([candle(NIGHT + timedelta(minutes=5 * k), 600, 602, 10, 5) for k in range(3)], minutes=5)
    col = BarCollector(settings, calendar, store, night=FakeNight({"LITE": spread}))
    await col._fetch_night(["LITE"], NIGHT.astimezone(UTC), (NIGHT + timedelta(hours=1)).astimezone(UTC))
    got = store.series(["LITE"], NIGHT.astimezone(UTC), with_source=True)["LITE"]
    first = got[got.index < (NIGHT + timedelta(minutes=5)).astimezone(UTC)]
    assert len(first) == 3 and set(first["source"]) == {NIGHT_SOURCE}  # 第一个桶有真 1 分钟线：整桶不补
    assert (got["source"] == NIGHT_COARSE_SOURCE).sum() == 10  # 后两个桶原来是空的：补上



async def test_leading_placeholders_do_not_trigger_5m_fallback():
    """冷门合约开头几分钟没成交（只有占位）：1 分钟线其实覆盖了整段，不能当成取不到、再要 5 分钟线（审查 2026-12-23）。"""
    from tickersentinel.sources.prices_overnight import HyperliquidPriceSource

    calls = []

    class Src(HyperliquidPriceSource):
        async def markets(self):
            return {"xyz:LITE"}

        async def candles(self, coin, interval, start, end):
            calls.append(interval)
            if interval == "5m":
                return [candle(NIGHT, 600, 601, 10, 5)]
            return [candle(NIGHT + timedelta(minutes=k), 600, 600, 0 if k < 7 else 2) for k in range(10)]

    src = Src()
    bars = await src.intraday_bars(["LITE"], NIGHT.astimezone(UTC), (NIGHT + timedelta(minutes=10)).astimezone(UTC))
    assert calls == ["1m"] and len(bars["LITE"]) == 3 and not bars["LITE"]["coarse"].any()
    await src.aclose()


async def test_spread_rows_skip_buckets_with_real_minutes_later_in_the_bucket(tmp_path, settings, calendar):
    """真 1 分钟线在桶的后半（同一次取到的、或库里已有的），起点也不对齐：摊开的行照样整桶不补（审查 2026-12-23）。"""
    store = BarStore(tmp_path / "b.sqlite3")
    store.upsert("LITE", to_frame([candle(NIGHT + timedelta(minutes=3), 600, 601, 1)]), NIGHT_SOURCE)  # 库里已有：桶 0 的第 4 分钟
    spread = to_frame([candle(NIGHT + timedelta(minutes=5 * k), 600, 602, 10, 5) for k in range(3)], minutes=5)
    spread = spread[spread.index >= (NIGHT + timedelta(minutes=1)).astimezone(UTC)]  # 起点不对齐
    real = to_frame([candle(NIGHT + timedelta(minutes=8), 602, 603, 2)])  # 同一次取到的：桶 1 的第 4 分钟
    data = pd.concat([spread[spread.index < real.index[0]], real, spread[spread.index >= (NIGHT + timedelta(minutes=10)).astimezone(UTC)]])
    col = BarCollector(settings, calendar, store, night=FakeNight({"LITE": data}))
    await col._fetch_night(["LITE"], (NIGHT + timedelta(minutes=1)).astimezone(UTC), (NIGHT + timedelta(hours=1)).astimezone(UTC))
    got = store.series(["LITE"], NIGHT.astimezone(UTC), with_source=True)["LITE"]
    coarse = got[got["source"] == NIGHT_COARSE_SOURCE]
    assert list(got[got["source"] == NIGHT_SOURCE].index) == [(NIGHT + timedelta(minutes=m)).astimezone(UTC) for m in (3, 8)]
    assert len(coarse) == 5 and coarse.index[0] == (NIGHT + timedelta(minutes=10)).astimezone(UTC)  # 只有第三个桶补了


def test_night_basket_seeds_members_that_have_not_traded_yet():
    """夜里成分稀疏：还没成交的成分用换日前最后一笔价格补起点，不在它第一笔成交时让篮子跳一下（审查 2026-12-23）。"""
    from tickersentinel.detect.basket import basket_intraday
    from tickersentinel.detect.clock import POST_CLOSE

    day = lambda px: pd.DataFrame({"close": [px]}, index=pd.DatetimeIndex([pd.Timestamp("2026-12-14")]))  # noqa: E731
    daily = {"A": day(100.0), "B": day(100.0)}
    post = NIGHT - timedelta(minutes=1)
    a = pd.concat([_minutes(post, 1, 100.0), _minutes(NIGHT, 120, 101.0)])
    b = pd.concat([_minutes(post, 1, 104.0), _minutes(NIGHT + timedelta(minutes=90), 30, 104.0)])  # B 夜里 21:30 才第一次成交
    level = basket_intraday({"A": a, "B": b}, daily, ["A", "B"], roll=POST_CLOSE)["close"]
    night = level[level.index >= NIGHT.astimezone(UTC)]
    assert night.round(6).nunique() == 1 and night.iloc[0] == pytest.approx(102.5)  # 从 20:00 起就是两只的平均，没有台阶
    # 上一个交易日一笔都没有的成分（停牌）不补
    stale = pd.concat([_minutes(post - timedelta(days=3), 1, 90.0), _minutes(NIGHT + timedelta(minutes=90), 30, 104.0)])
    level2 = basket_intraday({"A": a, "B": stale}, daily, ["A", "B"], roll=POST_CLOSE)["close"]
    assert level2[level2.index >= NIGHT.astimezone(UTC)].iloc[0] == pytest.approx(101.0)


def test_readonly_open_warns_when_store_was_not_maintained(tmp_path, caplog):
    path = tmp_path / "old.sqlite3"
    _old_db(path, _spread_rows("ANT", NIGHT, 6))
    with caplog.at_level("WARNING"):
        BarStore.open_readonly(path).close()
    assert "一次性维护" in caplog.text
    BarStore(path).close()
    caplog.clear()
    with caplog.at_level("WARNING"):
        BarStore.open_readonly(path).close()
    assert "一次性维护" not in caplog.text
