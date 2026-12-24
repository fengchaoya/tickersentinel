"""美股休市时的合约行情（决策 27）：休市时段、代码映射、采集（游标、只取休市时段、失败不推进、摊开的 5 分钟线）、1 小时线。"""

from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd

from conftest import isolate
from tickersentinel.barstore import PERP_COARSE_SOURCE, PERP_SOURCE, BarStore
from tickersentinel.jobs.collect import PERP_CATCHUP, BarCollector, collect_targets
from tickersentinel.jobs.monitor import build_groups
from tickersentinel.sources.base import SourceError
from tickersentinel.sources.prices_yfinance import Bars
from tickersentinel.timeutil import ET, UTC
from tickersentinel.weekend import (closed_windows, closures, current_closure, holding_proxy, last_closure,
                                    perp_codes, weekend_proxies)

SAT = datetime(2026, 12, 19, 12, 0, tzinfo=ET)  # 周六中午（美东）


def et(*a) -> datetime:
    return datetime(*a, tzinfo=ET)


# ───────── 休市时段 ─────────


def test_weekend_window_from_friday_to_sunday_night(calendar):
    (c,) = closures(calendar, et(2026, 12, 19), et(2026, 12, 20))
    assert c.days == (date(2026, 12, 19), date(2026, 12, 20))
    assert c.last_close == et(2026, 12, 18, 16)
    assert c.reopen == et(2026, 12, 20, 20)
    assert c.window == (et(2026, 12, 18, 0), et(2026, 12, 20, 22))


def test_christmas_joins_the_weekend_and_uses_early_close(calendar):
    cs = closures(calendar, et(2026, 12, 21), et(2026, 12, 30))
    (c,) = [c for c in cs if date(2026, 12, 25) in c.days]
    assert c.days == (date(2026, 12, 25), date(2026, 12, 26), date(2026, 12, 27))
    assert c.last_close == et(2026, 12, 24, 13)  # 平安夜提前收盘
    assert c.window[0] == et(2026, 12, 24, 0)


def test_closed_windows_clip_and_skip_weekdays(calendar):
    wins = closed_windows(calendar, et(2026, 12, 15, 12), et(2026, 12, 23, 12))
    assert wins == [(et(2026, 12, 18, 0), et(2026, 12, 20, 22))]
    assert closed_windows(calendar, et(2026, 12, 21, 9), et(2026, 12, 21, 15)) == []  # 平日白天：不采
    assert closed_windows(calendar, et(2026, 12, 19, 12), et(2026, 12, 19, 13)) == [(et(2026, 12, 19, 12), et(2026, 12, 19, 13))]


def test_current_and_last_closure(calendar):
    assert current_closure(calendar, SAT).first == date(2026, 12, 19)
    assert current_closure(calendar, et(2026, 12, 18, 17)).first == date(2026, 12, 19)  # 周五收盘以后就算
    assert current_closure(calendar, et(2026, 12, 18, 15)) is None
    assert current_closure(calendar, et(2026, 12, 20, 21)) is None  # 周日 20:00 美股夜盘开了
    assert last_closure(calendar, et(2026, 12, 22, 10)).first == date(2026, 12, 19)


# ───────── 代码映射 ─────────


def test_proxies_cover_indices_commodities_and_holdings(settings):
    m = weekend_proxies(settings)
    assert m["^GSPC"] == m["ES=F"] == "xyz:SP500"
    assert m["CL=F"] == "xyz:CL" and m["GC=F"] == "xyz:GOLD"
    assert m["MU"] == "xyz:MU" and m["SNDK"] == "xyz:SNDK"
    for sym in ("^VIX", "DX-Y.NYB", "^TNX", "BTC-USD", "KRW=X"):  # 没有周末替代（或本来就 24 小时）
        assert sym not in m
    assert "xyz:SP500" in perp_codes(settings) and len(perp_codes(settings)) == len(set(m.values()))


def test_indicator_override_and_null(settings):
    for ind in settings.macro.indicators:
        if ind.symbol == "^GSPC":
            ind.weekend_proxy = None
        if ind.symbol == "CL=F":
            ind.weekend_proxy = "BRENTOIL"
    m = weekend_proxies(settings)
    assert "^GSPC" not in m and m["CL=F"] == "xyz:BRENTOIL"


def test_holding_aliases_and_foreign_holding_uses_adr(settings):
    settings.bars.weekend.aliases = {"MU": "MUU"}
    assert holding_proxy(settings, "MU") == "xyz:MUU"
    settings.sources.night.aliases = {"SNDK": "SNDKX"}
    assert holding_proxy(settings, "SNDK") == "xyz:SNDKX"
    assert holding_proxy(settings, "000660.KS") is None  # 测试配置里 SKHY 是持仓、没有“持仓是首尔正股”的 ADR
    settings.sources.night.dex = "abc"
    assert holding_proxy(settings, "LITE") == "abc:LITE"


def test_off_switches(settings):
    settings.bars.weekend.enabled = False
    assert perp_codes(settings) == []
    settings.bars.weekend.enabled = True
    settings.sources.night.provider = "none"
    assert perp_codes(settings) == []


def test_contracts_never_reach_detection_or_yfinance_collection(settings, calendar):
    """检测不变：合约代码不进监控分组、不进 yfinance 那一路的采集清单。"""
    codes = set(perp_codes(settings))
    assert codes and not codes & set(collect_targets(settings, calendar))
    assert not codes & {s for g in build_groups(settings, calendar) for s in g.fetch}


# ───────── 采集 ─────────


def candles(start: datetime, end: datetime, base: float = 100.0) -> pd.DataFrame:
    idx = pd.date_range(start.astimezone(UTC), end.astimezone(UTC), freq="1min", inclusive="left")
    px = base + np.arange(len(idx)) * 0.01
    return pd.DataFrame({"open": px, "high": px, "low": px, "close": px, "volume": 1.0, "coarse": False}, index=idx)


class FakePerp:
    """HyperliquidPriceSource 的替身：上架的合约、K 线（可以注入失败、指定哪段是摊开的 5 分钟线）。"""

    def __init__(self, listed=("xyz:SP500", "xyz:MU")):
        self.listed = set(listed)
        self.calls: list[tuple[str, datetime, datetime]] = []
        self.fail: set[str] = set()
        self.coarse_before: datetime | None = None
        self.hourly_calls: list[tuple[str, str, datetime, datetime]] = []

    async def coin(self, symbol):
        return symbol if symbol in self.listed else None

    async def intraday_bars(self, symbols, start, end=None, *, prepost=False):
        out = Bars()
        for s in symbols:
            if s not in self.listed:
                continue
            self.calls.append((s, start, end))
            if s in self.fail:
                out.failed[s] = "[hyperliquid] HTTP 429"
                continue
            df = candles(start, end)
            if self.coarse_before is not None:
                df.loc[df.index < self.coarse_before, "coarse"] = True
            out[s] = df
        if out.failed and not len(out):
            raise SourceError("[hyperliquid] 全部取数失败")
        return out

    async def candles(self, coin, interval, start, end):
        self.hourly_calls.append((coin, interval, start, end))
        t = int(start.timestamp() // 3600 * 3600)
        out = []
        while t < end.timestamp():
            out.append({"t": t * 1000, "o": "1", "h": "1", "l": "1", "c": "1", "v": "0" if t % 7200 else "2"})
            t += 3600
        return out


def make(settings, calendar, now, perp=None):
    isolate(settings, ("MU",))
    store = BarStore(":memory:")
    perp = perp or FakePerp()
    col = BarCollector(settings, calendar, store, perp=perp, clock=lambda: now)
    return col, store, perp


async def test_collects_only_closed_windows_with_catchup_limit(settings, calendar):
    now = et(2026, 12, 23, 12)  # 周三：上一段休市是 12-18 00:00 → 12-20 22:00
    col, store, perp = make(settings, calendar, now)
    res = await col.collect_perps(now, pace=0)
    assert res["xyz:SP500"] > 0 and res["xyz:MU"] > 0
    starts = sorted({(a, b) for s, a, b in perp.calls if s == "xyz:SP500"})
    assert starts[-1] == (et(2026, 12, 18, 0), et(2026, 12, 20, 22))
    assert all(a >= now - PERP_CATCHUP - timedelta(minutes=10) for a, _ in starts)  # 最多往前 16 天
    assert len(starts) == 2  # 16 天里有两个周末（12-11 那个从 12-07 起算的追补窗口里）
    df = store.series(["xyz:SP500"], et(2026, 12, 18), et(2026, 12, 21), with_source=True)["xyz:SP500"]
    assert set(df["source"]) == {PERP_SOURCE}
    assert store.series(["xyz:SP500"], et(2026, 12, 21), now) == {}  # 平日不存
    perp.calls.clear()
    await col.collect_perps(now + timedelta(minutes=2), pace=0)
    assert perp.calls == []  # 游标已追上、现在也不在休市：不发请求


async def test_incremental_during_weekend(settings, calendar):
    col, store, perp = make(settings, calendar, SAT)
    await col.collect_perps(SAT, pace=0)
    perp.calls.clear()
    later = SAT + timedelta(minutes=2)
    await col.collect_perps(later, pace=0)
    (call,) = [c for c in perp.calls if c[0] == "xyz:SP500"]
    assert call[1] == SAT - timedelta(minutes=10) and call[2] == later


async def test_failure_keeps_cursor_and_restart_resumes_from_store(settings, calendar):
    col, store, perp = make(settings, calendar, SAT)
    await col.collect_perps(SAT, pace=0)
    perp.fail = {"xyz:SP500"}
    res = await col.collect_perps(SAT + timedelta(hours=3), pace=0)
    assert res["xyz:SP500"] == -1 and res["xyz:MU"] > 0
    assert "xyz:SP500" in col.perp_status.last_error
    assert col.status.failures == 0  # 不计入采集的失败轮数
    perp.fail, perp.calls = set(), []
    await col.collect_perps(SAT + timedelta(hours=4), pace=0)
    (call,) = [c for c in perp.calls if c[0] == "xyz:SP500"]
    assert call[1] == SAT - timedelta(minutes=10)  # 从失败前的游标接着补
    # 重启（新的采集器）：从库里最后一根接上
    col2 = BarCollector(settings, calendar, store, perp=perp, clock=lambda: SAT + timedelta(hours=5))
    perp.calls = []
    await col2.collect_perps(SAT + timedelta(hours=5), pace=0)
    (call,) = [c for c in perp.calls if c[0] == "xyz:SP500"]
    assert call[1] == SAT + timedelta(hours=4, minutes=-1) - timedelta(minutes=10)  # 库里最后一根往前 10 分钟


async def test_coarse_rows_labelled_and_do_not_replace_fine(settings, calendar):
    col, store, perp = make(settings, calendar, SAT)
    await col.collect_perps(SAT, pace=0)  # 先有真 1 分钟线
    perp.coarse_before = SAT
    col._perp_checked.clear()
    fine = store.series(["xyz:MU"], et(2026, 12, 18), SAT, with_source=True)["xyz:MU"]
    assert set(fine["source"]) == {PERP_SOURCE}
    await col.collect_perps(SAT + timedelta(minutes=2), pace=0)
    df = store.series(["xyz:MU"], et(2026, 12, 18), SAT, with_source=True)["xyz:MU"]
    assert set(df["source"]) == {PERP_SOURCE}  # 摊开的不覆盖当时采下来的真 1 分钟线
    fresh = BarStore(":memory:")
    col3 = BarCollector(settings, calendar, fresh, perp=perp, clock=lambda: SAT)
    await col3.collect_perps(SAT, pace=0)
    df = fresh.series(["xyz:MU"], et(2026, 12, 18), SAT, with_source=True)["xyz:MU"]
    assert set(df["source"]) == {PERP_COARSE_SOURCE}


async def test_unlisted_contract_is_skipped(settings, calendar):
    col, store, perp = make(settings, calendar, SAT, FakePerp(listed=("xyz:MU",)))
    res = await col.collect_perps(SAT, pace=0)
    assert res.get("xyz:SP500", 0) == 0 and "xyz:SP500" not in store.symbols()
    assert col.perp_status.last_error is None


async def test_collect_spawns_perps_in_background(settings, calendar, monkeypatch):
    from test_collect import FakeDay

    monkeypatch.setattr("tickersentinel.jobs.collect.PERP_PACE", 0.0)
    monkeypatch.setattr("tickersentinel.jobs.collect.HOURLY_PACE", 0.0)
    isolate(settings, ("MU",))
    store, perp = BarStore(":memory:"), FakePerp()
    col = BarCollector(settings, calendar, store, day=FakeDay(empty=True), perp=perp, clock=lambda: SAT)
    await col.collect(SAT)
    await col.wait_backfill()
    assert {c[0] for c in perp.calls} == {"xyz:SP500", "xyz:MU"}
    assert col.status_json()["weekend"]["contracts"] == len(perp_codes(settings))
    assert store.hourly_symbols() == ["xyz:MU", "xyz:SP500"]  # 第一次顺带取 1 小时线
    await col.aclose()


async def test_hourly_history_and_incremental(settings, calendar):
    now = et(2026, 12, 23, 12)
    col, store, perp = make(settings, calendar, now)
    res = await col.collect_hourly(now, days=3, pace=0)
    assert res["xyz:SP500"] > 0
    df = store.hourly(["xyz:SP500"], now - timedelta(days=4), now)["xyz:SP500"]
    assert (df["volume"] > 0).all()  # 没成交的小时（占位）不存
    assert col.perp_status.hourly_at == now
    last = store.last_hourly("xyz:SP500")
    perp.hourly_calls.clear()
    await col.collect_hourly(now + timedelta(hours=5), days=3, pace=0)
    (c,) = [c for c in perp.hourly_calls if c[0] == "xyz:SP500"]
    assert c[1] == "1h" and c[2] == last - timedelta(hours=2)


def test_old_readonly_store_without_hourly_table(tmp_path):
    import sqlite3

    path = tmp_path / "bars.sqlite3"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE bars (symbol TEXT, ts INTEGER, open REAL, high REAL, low REAL, close REAL, volume REAL, "
                "source TEXT, PRIMARY KEY (symbol, ts)) WITHOUT ROWID")
    con.commit()
    con.close()
    ro = BarStore(path, readonly=True)
    assert ro.hourly(["xyz:SP500"], et(2026, 1, 1)) == {} and ro.last_hourly("xyz:SP500") is None
    ro.close()
    rw = BarStore(path)  # 正常打开时建表
    assert rw.hourly_symbols() == []
    rw.close()


# ───────── 周末走了多少 ─────────


def flat(start: datetime, end: datetime, px: float, vol: float = 1.0) -> pd.DataFrame:
    idx = pd.date_range(start.astimezone(UTC), end.astimezone(UTC), freq="1min", inclusive="left")
    return pd.DataFrame({"open": px, "high": px, "low": px, "close": px, "volume": vol}, index=idx)


def test_weekend_moves_anchor_perp_ratio_and_reopen(calendar):
    from tickersentinel.weekend import weekend_moves

    store = BarStore(":memory:")
    store.upsert("ES=F", flat(et(2026, 12, 18, 12), et(2026, 12, 18, 17), 100.0), "yfinance")
    store.upsert("ES=F", flat(et(2026, 12, 20, 18, 9), et(2026, 12, 20, 18, 10), 100.0, vol=0.0), "yfinance")  # 重开时的占位
    store.upsert("ES=F", flat(et(2026, 12, 20, 18, 10), et(2026, 12, 20, 19), 101.5), "yfinance")
    store.upsert("xyz:SP500", flat(et(2026, 12, 18, 0), et(2026, 12, 19, 0), 200.0), PERP_SOURCE)
    store.upsert("xyz:SP500", flat(et(2026, 12, 19, 0), et(2026, 12, 20, 22), 202.0), PERP_SOURCE)
    store.upsert("MU", flat(et(2026, 12, 18, 12), et(2026, 12, 18, 20), 50.0), "yfinance")  # 合约在锚点附近没有成交：不算
    store.upsert("xyz:MU", flat(et(2026, 12, 19, 6), et(2026, 12, 19, 7), 51.0), PERP_SOURCE)
    (c,) = closures(calendar, SAT, SAT + timedelta(hours=1))
    m = weekend_moves(store, c, SAT, {"ES=F": "xyz:SP500", "MU": "xyz:MU", "CL=F": "xyz:CL"})
    assert set(m) == {"ES=F"}
    es = m["ES=F"]
    assert es.anchor_ts == et(2026, 12, 18, 16, 59) and es.anchor == 100.0 and es.perp_anchor == 200.0
    assert round(es.pct, 6) == 1.0 and round(es.implied, 6) == 101.0 and es.reopen_pct is None
    later = weekend_moves(store, c, et(2026, 12, 21, 9), {"ES=F": "xyz:SP500"})["ES=F"]
    assert later.reopen_ts == et(2026, 12, 20, 18, 10)  # 跳过开高低收都等于周五收盘的占位
    assert round(later.reopen_pct, 6) == 1.5 and later.perp_ts < later.reopen_ts and round(later.pct, 6) == 1.0


def test_us_holding_reopen_is_premarket_and_contract_runs_through_the_night(calendar):
    """美股持仓：周日 20:00 起存在正股代码下的夜盘就是同一个合约——不算“实际跳空”，而是接在合约后面，
    合约算到周一 04:00 前一刻，和盘前正股的开盘同一时刻比。"""
    from tickersentinel.weekend import weekend_moves

    store = BarStore(":memory:")
    store.upsert("MU", flat(et(2026, 12, 18, 16), et(2026, 12, 18, 20), 100.0), "yfinance")
    store.upsert("xyz:MU", flat(et(2026, 12, 18, 12), et(2026, 12, 20, 22), 100.0), PERP_SOURCE)
    store.upsert("MU", flat(et(2026, 12, 20, 20), et(2026, 12, 20, 22), 100.0), "hyperliquid")  # 和合约重叠、价位一致
    store.upsert("MU", flat(et(2026, 12, 20, 22), et(2026, 12, 21, 4), 103.0), "hyperliquid")
    store.upsert("MU", flat(et(2026, 12, 21, 4), et(2026, 12, 21, 5), 102.5), "yfinance")
    (c,) = closures(calendar, SAT, SAT + timedelta(hours=1))
    m = weekend_moves(store, c, et(2026, 12, 21, 9), {"MU": "xyz:MU"})["MU"]
    assert m.reopen_ts == et(2026, 12, 21, 4) and round(m.reopen_pct, 6) == 2.5
    assert m.perp_ts == et(2026, 12, 21, 3, 59) and round(m.pct, 6) == 3.0
    # 夜盘用的是另一个合约（价位对不上）：不接，合约停在周日 22:00
    store.upsert("MU", flat(et(2026, 12, 20, 20), et(2026, 12, 20, 22), 140.0), "hyperliquid")
    m = weekend_moves(store, c, et(2026, 12, 21, 9), {"MU": "xyz:MU"})["MU"]
    assert m.perp_ts == et(2026, 12, 20, 21, 59) and round(m.pct, 6) == 0.0


def test_daily_sigma_cuts_days_in_the_exchange_timezone():
    """KOSPI 的交易时段跨美东午夜：按首尔日期切才是一天一个收盘。"""
    from tickersentinel.weekend import daily_sigma, local_tz

    assert str(local_tz("^KS11")) == "Asia/Seoul" and str(local_tz("000660.KS")) == "Asia/Seoul"
    assert local_tz("MU") is ET and local_tz("ES=F") is ET
    kst = local_tz("^KS11")
    rows = []
    for i in range(30):  # 首尔每天 09:00–15:30（= 美东前一天 19:00–次日 01:30）开盘一根、收盘一根；收盘交替 ±1%，开盘都在 100
        day = datetime(2026, 11, 2, tzinfo=kst) + timedelta(days=i)
        rows.append((day.replace(hour=9), 100.0))
        rows.append((day.replace(hour=15, minute=29), 100.0 * (1.01 if i % 2 else 0.99)))
    s = pd.Series([v for _, v in rows], index=pd.DatetimeIndex([t for t, _ in rows]).tz_convert(UTC))
    right = daily_sigma(s, tz=kst)
    wrong = daily_sigma(s, tz=ET)  # 按美东切：每天的“最后一根”几乎都是开盘那根（100），σ 被压到十分之一
    assert right is not None and 1.5 < right < 2.5 and (wrong is None or wrong < right / 5)




def test_seoul_anchor_on_a_us_only_friday_holiday_is_the_seoul_friday_close(calendar):
    """六月节（2026-06-19 周五）美国休、首尔开：首尔周五的盘是真实成交，锚点在首尔周五收盘、重开在首尔周一开盘，
    合约周末的涨跌照样算出来（原来按美东周五 00:00 一刀切，锚点落在首尔盘中，涨跌全是 0）。"""
    from zoneinfo import ZoneInfo

    from tickersentinel.weekend import pivot, weekend_moves

    kst = ZoneInfo("Asia/Seoul")
    (c,) = [c for c in closures(calendar, et(2026, 6, 18), et(2026, 6, 22)) if date(2026, 6, 19) in c.days]
    assert pivot(c) == et(2026, 6, 20, 12)
    store = BarStore(":memory:")
    for day in (18, 19, 22):  # 首尔周四、周五、周一 09:00–15:00
        store.upsert("^KS11", flat(datetime(2026, 6, day, 9, tzinfo=kst), datetime(2026, 6, day, 15, tzinfo=kst),
                                    {18: 2600.0, 19: 2610.0, 22: 2700.0}[day]), "yfinance")
    store.upsert("xyz:KR200", flat(et(2026, 6, 18, 0), et(2026, 6, 20, 0), 400.0), PERP_SOURCE)
    store.upsert("xyz:KR200", flat(et(2026, 6, 20, 0), et(2026, 6, 21, 22), 412.0), PERP_SOURCE)
    m = weekend_moves(store, c, et(2026, 6, 22, 9), {"^KS11": "xyz:KR200"})["^KS11"]
    assert m.anchor_ts == datetime(2026, 6, 19, 14, 59, tzinfo=kst) and m.anchor == 2610.0
    assert m.reopen_ts == datetime(2026, 6, 22, 9, tzinfo=kst) and round(m.pct, 6) == 3.0
    assert round(m.reopen_pct, 4) == round((2700 / 2610 - 1) * 100, 4)


def test_monday_holiday_keeps_the_latest_real_price_after_reopen(calendar):
    """马丁路德金日（2027-01-18 周一）：周一 17:30 发简报时首尔已经交易了一整天——除了开盘跳空，还给出到现在为止的最后一价。"""
    from zoneinfo import ZoneInfo

    from tickersentinel.weekend import weekend_moves

    kst = ZoneInfo("Asia/Seoul")
    (c,) = [c for c in closures(calendar, et(2027, 1, 16), et(2027, 1, 19)) if date(2027, 1, 18) in c.days]
    store = BarStore(":memory:")
    store.upsert("^KS11", flat(datetime(2027, 1, 15, 9, tzinfo=kst), datetime(2027, 1, 15, 15, tzinfo=kst), 2600.0), "yfinance")
    mon = flat(datetime(2027, 1, 18, 9, tzinfo=kst), datetime(2027, 1, 18, 15, tzinfo=kst), 2613.0)
    mon.iloc[-1, mon.columns.get_loc("close")] = 2522.0  # 开盘 +0.5%，收盘 -3%
    store.upsert("^KS11", mon, "yfinance")
    store.upsert("xyz:KR200", flat(et(2027, 1, 14, 0), et(2027, 1, 18, 22), 400.0), PERP_SOURCE)
    m = weekend_moves(store, c, et(2027, 1, 18, 17, 30), {"^KS11": "xyz:KR200"})["^KS11"]
    assert round(m.reopen_pct, 6) == 0.5 and round(m.last_pct, 6) == -3.0
    assert m.last_ts == datetime(2027, 1, 18, 14, 59, tzinfo=kst)


def test_symbol_that_kept_trading_through_a_weekday_holiday_is_left_out(calendar):
    """感恩节 CME 照常有盘：ES=F 自己没有超过 MIN_GAP 的空档，不算“周末涨跌”。"""
    from tickersentinel.weekend import weekend_moves

    (c,) = [c for c in closures(calendar, et(2026, 11, 25), et(2026, 11, 27)) if date(2026, 11, 26) in c.days]
    store = BarStore(":memory:")
    store.upsert("ES=F", flat(et(2026, 11, 25, 9), et(2026, 11, 26, 13), 6000.0), "yfinance")
    store.upsert("xyz:SP500", flat(et(2026, 11, 25, 0), et(2026, 11, 26, 22), 200.0), PERP_SOURCE)
    assert weekend_moves(store, c, et(2026, 11, 26, 18), {"ES=F": "xyz:SP500"}) == {}


def test_futures_day_starts_at_the_evening_reopen():
    """期货、外汇的一天是美东 18:00 到次日 17:00：挪 7 小时再切，周日晚上那一截归到周一，不会多出一个“周日”把 σ 压小。"""
    from tickersentinel.weekend import daily_sigma, day_shift

    assert day_shift("ES=F") == timedelta(hours=7) and day_shift("JPY=X") == timedelta(hours=7)
    assert day_shift("MU") == timedelta(0) and day_shift("^KS11") == timedelta(0)
    rows = []
    d = et(2026, 9, 6, 18)  # 周日 18:00 开盘
    px = 100.0
    for i in range(40):
        start = d + timedelta(days=i)
        if start.weekday() in (4, 5):  # 周五、周六晚上不开
            continue
        rows.append((start, px))
        px *= 1.01 if i % 2 else 0.99
        rows.append((start + timedelta(hours=22, minutes=59), px))  # 次日 16:59 收
    s = pd.Series([v for _, v in rows], index=pd.DatetimeIndex([t for t, _ in rows]).tz_convert(UTC))
    right = daily_sigma(s, shift=day_shift("ES=F"))
    wrong = daily_sigma(s)
    assert right is not None and wrong is not None and right > wrong * 1.05


def test_contract_on_another_dex_is_dropped(settings):
    """sources.night.dex 以外的合约（para:10Y）行情源取不到：不列进要采的合约，免得永远“没数据”又不知道为什么。"""
    from tickersentinel.weekend import contract_code

    assert contract_code("SP500", "xyz") == "xyz:SP500" and contract_code("xyz:MU", "xyz") == "xyz:MU"
    assert contract_code("para:10Y", "xyz") is None
    settings.bars.weekend.aliases = {"MU": "para:MU"}
    assert "MU" not in weekend_proxies(settings)


def test_export_keeps_contract_codes_as_typed():
    """tsen export --symbols xyz:SP500：带 dex 的代码不能被转成大写（库里的前缀是小写）。"""
    from tickersentinel.cli import export_symbols

    assert export_symbols("xyz:SP500, es=f ,mu,basket:memory") == ["xyz:SP500", "ES=F", "MU", "basket:memory"]
    assert export_symbols(None) is None and export_symbols("") is None
