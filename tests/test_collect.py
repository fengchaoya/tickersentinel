"""分钟线采集（jobs/collect.py）：要采哪些代码、增量起点、分批、休市不算失败、补历史、夜盘、热更新、收益率曲线。"""

from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from conftest import isolate
from tickersentinel.barstore import BarStore
from tickersentinel.config import AlertRules
from tickersentinel.jobs.collect import OVERLAP, BarCollector, collect_targets
from tickersentinel.sources.base import NoDataError, PriceSource, SourceError
from tickersentinel.sources.macro import TreasuryCurve
from tickersentinel.timeutil import UTC

NOW = datetime(2026, 10, 28, 15, 0, tzinfo=UTC)  # 周三 11:00 美东


def frame(start: datetime, end: datetime, base: float = 100.0) -> pd.DataFrame:
    idx = pd.date_range(start, end, freq="1min", tz=UTC, inclusive="left")
    close = base + np.arange(len(idx)) * 0.01
    return pd.DataFrame({"open": close, "high": close, "low": close, "close": close, "volume": 1.0}, index=idx)


class FakeDay(PriceSource):
    name = "fake-day"

    def __init__(self, *, empty: bool = False, fail: set[str] | None = None):
        self.calls: list[tuple[list[str], datetime, datetime, bool]] = []
        self.empty = empty
        self.fail = fail or set()

    async def intraday_bars(self, symbols, start, end=None, *, prepost=False):
        self.calls.append((list(symbols), start, end, prepost))
        if self.fail & set(symbols):
            raise SourceError("boom")
        if self.empty:
            raise NoDataError("休市")
        return {s: frame(start, end) for s in symbols}

    async def daily_bars(self, symbols, lookback_days):  # pragma: no cover
        return {}

    async def latest_quotes(self, symbols):  # pragma: no cover
        return {}


class FakeNight(FakeDay):
    def __init__(self):
        super().__init__()
        self.night_calls: list[tuple[list[str], datetime, datetime]] = []
        self.night_fail = False

    async def overnight_bars(self, symbols, start, end=None):
        self.night_calls.append((list(symbols), start, end))
        if self.night_fail:
            raise SourceError("[hyperliquid] HTTP 429")
        return {s: frame(start, start + timedelta(minutes=5), base=50.0) for s in symbols}


class FakeMacro:
    def __init__(self):
        self.years: list[int] = []

    async def treasury_year(self, year):
        self.years.append(year)
        return [TreasuryCurve(date(year, 10, 1), {"2Y": 3.5, "10Y": 4.0})]


def make(settings, calendar, **kw) -> tuple[BarCollector, BarStore, FakeDay]:
    store = BarStore(":memory:")
    day = kw.pop("day", None) or FakeDay()
    col = BarCollector(settings, calendar, store, day=day, clock=lambda: NOW, **kw)
    return col, store, day


def test_targets_cover_macro_and_monitor_groups(settings, calendar):
    t = collect_targets(settings, calendar)
    for sym in ("^TNX", "CL=F", "^GSPC", "ES=F", "MU", "SNDK", "SKHY", "SOXX", "000660.KS", "KRW=X"):
        assert sym in t, sym
    assert not any(s.startswith(("basket:", "night:")) for s in t)
    assert t["MU"].prepost and not t["MU"].night
    settings.macro.enabled = False
    assert "^TNX" not in collect_targets(settings, calendar)


def test_targets_mark_24x5_holdings_for_night(settings, calendar):
    isolate(settings, ("MU",))
    settings.universe.classes["us_equity"] = AlertRules(hours="24x5")
    t = collect_targets(settings, calendar)
    assert t["MU"].night and not t["^TNX"].night


async def test_new_symbols_are_backfilled_in_background(settings, calendar):
    isolate(settings, ("MU",))
    settings.macro.enabled = False
    col, store, day = make(settings, calendar)
    assert await col.collect() == 0  # 这一轮只把新代码交给后台
    await col.wait_backfill()
    assert day.calls and all(c[1] == NOW - timedelta(days=settings.bars.backfill_days) for c in day.calls)
    assert all(len(c[0]) == 1 for c in day.calls)  # 补历史逐个代码下载
    cov = store.coverage("MU")
    assert cov.first == NOW - timedelta(days=29) and cov.last == NOW
    # 下一轮是增量：从最后一根往前 OVERLAP，同类代码一次批量下载
    day.calls.clear()
    later = NOW + timedelta(minutes=2)
    col.clock = lambda: later
    await col.collect(later)
    assert len(day.calls) == 1
    syms, start, end, prepost = day.calls[0]
    assert set(syms) == set(col.targets()) and start == NOW - OVERLAP and prepost
    assert col.status.failures == 0 and col.status.last_ok == later


async def test_market_closed_is_not_a_failure_and_moves_checked_mark(settings, calendar):
    isolate(settings, ("MU",))
    settings.macro.enabled = False
    col, store, day = make(settings, calendar)
    store.upsert("MU", frame(NOW - timedelta(days=3), NOW - timedelta(days=3) + timedelta(minutes=10)))
    for s in col.targets():
        store.upsert(s, frame(NOW - timedelta(days=3), NOW - timedelta(days=3) + timedelta(minutes=10)))
    day.empty = True
    await col.collect()
    assert col.status.failures == 0
    first_start = day.calls[0][1]
    assert first_start < NOW - timedelta(days=2)  # 第一轮从库里最后一根补起（空档）
    day.calls.clear()
    later = NOW + timedelta(minutes=2)
    await col.collect(later)
    assert day.calls[0][1] == NOW - OVERLAP  # 之后不再每轮从三天前重查


async def test_source_error_counts_failures(settings, calendar):
    isolate(settings, ("MU",))
    settings.macro.enabled = False
    col, store, day = make(settings, calendar, day=FakeDay(fail={"MU"}))
    for s in col.targets():
        store.upsert(s, frame(NOW - timedelta(minutes=30), NOW - timedelta(minutes=20)))
    await col.collect()
    await col.collect(NOW + timedelta(minutes=2))
    assert col.status.failures == 2 and "boom" in col.status.last_error and col.status.last_ok is None
    js = col.status_json()
    assert js["failures"] == 2 and js["symbols"] == len(col.targets())


async def test_gap_and_recent_symbols_fetched_separately(settings, calendar):
    isolate(settings, ("MU",))
    settings.macro.enabled = False
    col, store, day = make(settings, calendar)
    syms = list(col.targets())
    assert len(syms) >= 2
    store.upsert(syms[0], frame(NOW - timedelta(minutes=30), NOW - timedelta(minutes=10)))
    for s in syms[1:]:
        store.upsert(s, frame(NOW - timedelta(days=2), NOW - timedelta(days=2) + timedelta(minutes=5)))
    await col.collect()
    starts = sorted(c[1] for c in day.calls)
    assert len(day.calls) == 2
    assert starts[1] == NOW - timedelta(minutes=11) - OVERLAP  # 最近一批不被空档拖到两天前
    assert starts[0] < NOW - timedelta(days=1)


async def test_night_bars_stored_with_own_source(settings, calendar):
    isolate(settings, ("MU",))
    settings.macro.enabled = False
    settings.universe.classes["us_equity"] = AlertRules(hours="24x5")
    night = FakeNight()
    col, store, day = make(settings, calendar, night=night)
    for s in col.targets():
        store.upsert(s, frame(NOW - timedelta(minutes=30), NOW - timedelta(minutes=10)))
    await col.collect()
    assert night.night_calls and night.night_calls[0][0] == ["MU"]
    src = store.conn.execute("SELECT DISTINCT source FROM bars WHERE symbol = 'MU'").fetchall()
    assert {r[0] for r in src} >= {"hyperliquid", "yfinance"}


async def test_night_failure_counts_and_does_not_skip_ahead(settings, calendar):
    """夜里 Hyperliquid 限流一个半小时（yfinance 夜里本来就没数据，照样推进“查到哪一刻”）：原来夜盘失败只记日志，
    恢复后夜盘起点跟着白天的游标走，只从 23:28 − 40 分钟取起，22:00 以后那段永久缺失，采集状态也不报失败。
    现在夜盘有自己的游标：失败不推进、计入失败；恢复后从断掉的地方补。"""
    isolate(settings, ("MU",))
    settings.macro.enabled = False
    settings.universe.classes["us_equity"] = AlertRules(hours="24x5")
    t0 = datetime(2026, 10, 28, 2, 0, tzinfo=UTC)  # 周二美东 22:00，夜盘
    night = FakeNight()
    col, store, day = make(settings, calendar, night=night, day=FakeDay(empty=True))
    for s in col.targets():
        store.upsert(s, frame(t0 - timedelta(minutes=30), t0))
    night.night_fail = True
    for k in (2, 30, 60):
        await col.collect(t0 + timedelta(minutes=k))
    assert col.status.failures == 3 and "夜盘" in col.status.last_error and col.status.last_ok is None
    night.night_fail = False
    await col.collect(t0 + timedelta(minutes=90))
    assert night.night_calls[-1][1] <= t0 - OVERLAP  # 从失败前最后一根往前 OVERLAP 补起
    assert col.status.failures == 0
    await col.collect(t0 + timedelta(minutes=92))
    assert night.night_calls[-1][1] == t0 + timedelta(minutes=90) - OVERLAP  # 成功以后照常增量


async def test_night_partial_failure_keeps_that_symbols_cursor(settings, calendar):
    """夜盘行情源只报了 MU 这一个合约取数失败（Bars.failed，其余照常返回，审查 prices-6）：MU 的夜盘游标不推进、计入失败，
    恢复后从断掉的地方补；补历史时同样记为失败。"""
    from tickersentinel.sources.prices_yfinance import Bars

    isolate(settings, ("MU",))
    settings.macro.enabled = False
    settings.universe.classes["us_equity"] = AlertRules(hours="24x5")
    t0 = datetime(2026, 10, 28, 2, 0, tzinfo=UTC)

    class PartialNight(FakeNight):
        partial = True

        async def overnight_bars(self, symbols, start, end=None):
            got = await super().overnight_bars(symbols, start, end)
            if self.partial:
                return Bars({}, failed={"MU": "[hyperliquid] HTTP 500"})
            return got

    night = PartialNight()
    col, store, day = make(settings, calendar, night=night, day=FakeDay(empty=True))
    for s in col.targets():
        store.upsert(s, frame(t0 - timedelta(minutes=30), t0))
    for k in (2, 30):
        await col.collect(t0 + timedelta(minutes=k))
    assert col.status.failures == 2 and "夜盘" in col.status.last_error
    night.partial = False
    await col.collect(t0 + timedelta(minutes=60))
    assert night.night_calls[-1][1] <= t0 - OVERLAP and col.status.failures == 0
    night.partial = True
    out = await col.backfill(["MU"])
    assert out["MU"] == -1 and "MU" in col._failed


async def test_backfill_night_failure_is_retried(settings, calendar):
    """补历史时夜盘失败：原来照样当成功（_failed 清掉），29 天的夜盘历史全缺、之后不会再补。现在记为失败，过 RETRY_FAILED 重补。"""
    isolate(settings, ("MU",))
    settings.macro.enabled = False
    settings.universe.classes["us_equity"] = AlertRules(hours="24x5")
    night = FakeNight()
    night.night_fail = True
    col, store, day = make(settings, calendar, night=night)
    out = await col.backfill(["MU"])
    assert out["MU"] == -1 and "MU" in col._failed
    assert store.coverage("MU").last is not None  # 白天取到的照样留着

async def test_reload_picks_up_new_scope(settings, calendar):
    col, store, day = make(settings, calendar)
    before = set(col.targets())
    assert "SNDK" in before
    isolate(settings, ("MU",))
    assert set(col.targets()) == before  # 缓存着
    col.reload()
    assert "SNDK" not in col.targets() and "MU" in col.targets()


async def test_no_compaction_by_default(settings, calendar):
    """keep_minute_days 默认 null：再旧的 1 分钟线也不压（研究要用，过后补不回来）。"""
    isolate(settings, ("MU",))
    assert settings.bars.keep_minute_days is None
    col, store, day = make(settings, calendar, macro=FakeMacro())
    old = NOW - timedelta(days=400)
    store.upsert("MU", frame(old, old + timedelta(minutes=10)))
    await col.collect()
    await col.wait_backfill()
    assert store.coverage("MU").rows_5m == 0
    assert store.series(["MU"], old, old + timedelta(minutes=10))["MU"].shape[0] == 10


async def test_curve_and_compaction_housekeeping(settings, calendar):
    isolate(settings, ("MU",))
    settings.bars.treasury_years = 2
    settings.bars.keep_minute_days = 120
    macro = FakeMacro()
    col, store, day = make(settings, calendar, macro=macro)
    old = NOW - timedelta(days=settings.bars.keep_minute_days + 1)
    store.upsert("MU", frame(old, old + timedelta(minutes=10)))
    await col.collect()
    await col.wait_backfill()
    assert macro.years == [2025, 2026]
    assert store.coverage("MU").rows_5m == 2
    assert not store.curve(date(2025, 1, 1)).empty
    # 12 小时内不再取；之后只取今年（去年库里已经有了）
    await col.collect(NOW + timedelta(hours=1))
    assert macro.years == [2025, 2026]
    await col.collect(NOW + timedelta(hours=13))
    assert macro.years == [2025, 2026, 2026]


async def test_previous_year_curve_refetched_when_it_stops_before_year_end(settings, calendar):
    """12-20 停机、01-03 才开：去年库里只到 12-19，原来“去年有任何一天就不再取”，年末那几天永久缺失（bars-7）。
    去年最后一天早于该年最后一个工作日时再取一次；取过（且已过 1 月 2 日）这个进程里不再重复取。"""
    isolate(settings, ("MU",))
    settings.bars.treasury_years = 2
    jan = datetime(2027, 1, 3, 15, 0, tzinfo=UTC)
    macro = FakeMacro()
    col, store, day = make(settings, calendar, macro=macro)
    store.upsert_curve([(date(2026, 12, 18), {"10Y": 4.0})])
    assert await col.collect_curve(jan) > 0
    assert macro.years == [2026, 2027]
    await col.collect_curve(jan + timedelta(hours=13))  # FakeMacro 只给 10-01：去年仍不完整，但已经取过了
    assert macro.years == [2026, 2027, 2027]
    # 库里去年到了最后一个工作日（2026-12-31 周四）：重启后也不再取
    store.upsert_curve([(date(2026, 12, 31), {"10Y": 4.1})])
    col2, _, _ = make(settings, calendar, macro=macro)
    col2.store = store
    await col2.collect_curve(jan)
    assert macro.years == [2026, 2027, 2027, 2027]


@pytest.mark.parametrize("dry_run", [True, False])
async def test_app_wires_store_and_collector(settings, dry_run):
    from tickersentinel.app import App

    async with App(settings, dry_run=dry_run) as app:
        assert app.bars is not None
        assert (app.collector is None) == dry_run
        ctx = app.web_context()
        assert ctx.bars is app.bars
        if not dry_run:
            app.write_heartbeat()
            import json
            hb = json.loads(app.storage.kv_get("runtime:heartbeat"))
            assert hb["bars"]["symbols"] >= 0


def test_planner_installs_round_the_clock_collect_job(settings, calendar):
    from types import SimpleNamespace

    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    from tickersentinel.jobs.scheduler import Planner

    col, store, day = make(settings, calendar)

    async def collect_bars():  # pragma: no cover
        return 0

    app = SimpleNamespace(settings=settings, collector=col, collect_bars=collect_bars)
    sched = AsyncIOScheduler(timezone=settings.tz)
    lines = Planner(app, sched)._install_bars()
    job = {j.id: j for j in sched.get_jobs()}["bars:collect"]
    assert job.misfire_grace_time is None and job.coalesce and job.max_instances == 1
    assert job.trigger.interval == timedelta(seconds=settings.bars.collect_seconds)
    assert lines and lines[0].startswith("分钟线库：每 2 分钟")
    app.collector = None
    assert Planner(app, AsyncIOScheduler(timezone=settings.tz))._install_bars() == []


class PartlyLimited(FakeDay):
    """一部分代码取数失败（限流），其余正常——像 YFinancePriceSource 那样在结果的 failed 里列出。"""

    def __init__(self, bad: set[str]):
        super().__init__()
        self.bad = set(bad)

    async def intraday_bars(self, symbols, start, end=None, *, prepost=False):
        from tickersentinel.sources.prices_yfinance import Bars

        self.calls.append((list(symbols), start, end, prepost))
        return Bars({s: frame(start, end) for s in symbols if s not in self.bad},
                    failed={s: "YFRateLimitError('Too Many Requests')" for s in symbols if s in self.bad})


async def test_rate_limited_symbols_are_counted_and_refetched_from_the_gap(settings, calendar):
    """限流的代码不推进“查到哪一刻”、计入失败；恢复后从库里最后一根往前重取，断掉的那段补上（以前当成休市，永久缺）。"""
    isolate(settings, ("MU",))
    settings.macro.enabled = False
    col, store, day = make(settings, calendar, day=PartlyLimited({"MU"}))
    for s in col.targets():
        store.upsert(s, frame(NOW - timedelta(minutes=30), NOW - timedelta(minutes=20)))
    await col.collect()
    assert col.status.failures == 1 and "MU" in col.status.last_error and "Too Many" in col.status.last_error
    assert "MU" not in col._checked and all(col._checked[s] == NOW for s in col.targets() if s != "MU")
    assert store.last_ts("MU") == NOW - timedelta(minutes=21)  # MU 没写进新数据
    day.bad.clear()
    day.calls.clear()
    later = NOW + timedelta(minutes=2)
    await col.collect(later)
    assert col.status.failures == 0 and col._checked["MU"] == later
    assert min(c[1] for c in day.calls if "MU" in c[0]) <= NOW - timedelta(minutes=21) - OVERLAP
    assert store.last_ts("MU") >= NOW  # 断掉的那段补上了


async def test_failed_backfill_is_retried_even_when_the_store_has_data(settings, calendar):
    """补历史只补到一部分（库里已经有这个代码的数据，不再算“新代码”）：过 RETRY_FAILED 走 retry 整段重补，把中间的空档填上。"""
    isolate(settings, ("MU",))
    settings.macro.enabled = False
    col, store, day = make(settings, calendar, day=PartlyLimited({"MU"}))
    for s in col.targets():
        store.upsert(s, frame(NOW - timedelta(days=2), NOW - timedelta(days=2) + timedelta(minutes=10)))
    out = await col.backfill(["MU"])
    assert out["MU"] == -1 and "MU" in col._failed and store.last_ts("MU") is not None
    day.bad.clear()
    await col.collect(NOW + timedelta(minutes=10))  # 还没到 RETRY_FAILED：不重补
    await col.wait_backfill()
    assert "MU" in col._failed and store.coverage("MU").first > NOW - timedelta(days=28)
    later = NOW + timedelta(minutes=31)
    col.clock = lambda: later
    await col.collect(later)
    await col.wait_backfill()
    assert "MU" not in col._failed and store.coverage("MU").first <= NOW - timedelta(days=28)


async def test_app_alerts_once_per_failure_streak_and_times_out_hung_rounds(settings, monkeypatch):
    import asyncio

    from tickersentinel.app import App

    settings.bars.alert_after_failures = 3
    async with App(settings, dry_run=False) as app:
        sent: list[str] = []

        async def notify(text):
            sent.append(text)

        app._notify_error = notify

        async def boom():
            raise SourceError("[yfinance] 分钟线取数失败：Too Many Requests")

        clock = iter(NOW + timedelta(minutes=2 * i) for i in range(1000))

        async def ok():  # 真正的 collect 成功一轮：清零、记下成功的时刻
            app.collector.status.failures = 0
            app.collector.status.last_ok = next(clock)
            return 7

        app.collector.collect = boom
        for _ in range(5):
            assert await app.collect_bars() == 0
        assert app.collector.status.failures == 5 and len(sent) == 1
        assert "连续失败 3 轮" in sent[0] and "Too Many Requests" in sent[0]
        app.collector.collect = ok
        assert await app.collect_bars() == 7
        app.collector.collect = boom
        for _ in range(3):
            await app.collect_bars()
        assert len(sent) == 2  # 新的一段连续失败，再提醒一次
        await ok()  # 网页上点“现在补抓”成功了一轮（直接调 collect，不经过 collect_bars）
        app.collector.collect = boom
        for _ in range(3):
            await app.collect_bars()
        assert len(sent) == 3  # 照样算新的一段

        # 某个请求挂住：放弃这一轮（记为失败），不会让 max_instances=1 的任务从此停摆
        monkeypatch.setattr(app, "job_timeout", lambda job: 0.05)

        async def hang(*a, **kw):
            await asyncio.sleep(30)

        app.collector.collect = hang
        app.collector.status.failures = 0
        assert await app.collect_bars() == 0
        assert app.collector.status.failures == 1 and "放弃了这一轮" in app.collector.status.last_error
        app.monitor.tick = hang
        await app.monitor_tick()
        assert app._tick_failures == 1 and app.last_tick_ok is False


def test_fed_odds_contracts_roll_with_month(settings, calendar, tmp_path):
    """议息概率开着时采本月起 9 个月的 ZQ 合约；跨月后自动换一组。"""
    from tickersentinel.barstore import BarStore

    settings.macro.fed_odds.enabled = True
    t = collect_targets(settings, calendar, datetime(2026, 11, 7, 16, tzinfo=UTC))
    zq = sorted(s for s in t if s.startswith("ZQ"))
    assert len(zq) == 9 and "ZQX26.CBT" in zq and "ZQG27.CBT" in zq and "ZQJ27.CBT" in zq and "ZQN27.CBT" in zq and "ZQQ27.CBT" not in zq
    now = [datetime(2026, 11, 30, 23, tzinfo=UTC)]
    col = BarCollector(settings, calendar, BarStore(tmp_path / "b.sqlite3"), clock=lambda: now[0])
    assert "ZQX26.CBT" in col.targets()
    now[0] = datetime(2026, 12, 1, 15, tzinfo=UTC)
    assert "ZQX26.CBT" not in col.targets() and "ZQQ27.CBT" in col.targets()
    settings.macro.fed_odds.enabled = False
    assert not [s for s in collect_targets(settings, calendar) if s.startswith("ZQ")]


# ───────── 首尔股票走 Naver（sources.prices.korea: naver）─────────


class FakeKorea(FakeDay):
    """Naver 源的替身：只有最近几天（keep_from 之后）的数据，带 venue 列。"""

    name = "naver"

    def __init__(self, keep_from: datetime, **kw):
        super().__init__(**kw)
        self.keep_from = keep_from

    async def intraday_bars(self, symbols, start, end=None, *, prepost=False):
        self.calls.append((list(symbols), start, end, prepost))
        if self.fail & set(symbols):
            raise SourceError("naver down")
        lo = max(start, self.keep_from)
        if lo >= end:
            raise NoDataError("超出保留范围")
        out = {}
        for s in symbols:
            df = frame(lo, end, base=200.0)
            df["venue"] = ["krx" if i % 2 else "nxt" for i in range(len(df))]
            out[s] = df
        return out


def korea_only(settings):
    from test_korea_segments import korea_holding

    isolate(settings, ("000660.KS",))
    korea_holding(settings)
    settings.universe.watchlist = [i for i in settings.universe.watchlist if i.symbol == "000660.KS"]
    settings.macro.enabled = False
    return settings


async def test_korean_codes_collected_from_naver_with_venue_sources(settings, calendar):
    korea_only(settings)
    kr = FakeKorea(NOW - timedelta(days=6))
    col, store, day = make(settings, calendar, korea=kr)
    assert "000660.KS" in col.targets()
    store.upsert("000660.KS", frame(NOW - timedelta(minutes=30), NOW - timedelta(minutes=10)), "naver_krx")
    await col.collect()
    assert kr.calls and kr.calls[0][0] == ["000660.KS"]
    assert all("000660.KS" not in c[0] for c in day.calls)  # 增量不碰 yfinance
    src = {r[0] for r in store.conn.execute("SELECT DISTINCT source FROM bars WHERE symbol = '000660.KS'")}
    assert src == {"naver_krx", "naver_nxt"}


async def test_korean_naver_failure_is_not_replaced_by_yfinance(settings, calendar):
    korea_only(settings)
    kr = FakeKorea(NOW - timedelta(days=6), fail={"000660.KS"})
    col, store, day = make(settings, calendar, korea=kr)
    store.upsert("000660.KS", frame(NOW - timedelta(minutes=30), NOW - timedelta(minutes=10)), "naver_krx")
    await col.collect()
    assert col.status.failures == 1 and all("000660.KS" not in c[0] for c in day.calls)
    assert "000660.KS" not in col._checked  # 不推进：恢复后从断掉的地方补


async def test_korean_naver_still_collected_when_yfinance_batch_fails(settings, calendar):
    """同一批里 yfinance 整批出错（限流、Yahoo 宕机）：首尔股票的 Naver 照样采，失败的只记美股那几个（bars-8）。"""
    korea_only(settings)
    kr = FakeKorea(NOW - timedelta(days=6))
    col, store, day = make(settings, calendar, korea=kr, day=FakeDay(fail={"MU"}))
    start = NOW - timedelta(minutes=30)
    rows, failed = await col._fetch_day(["MU", "000660.KS"], start, NOW, prepost=True)
    assert set(failed) == {"MU"} and "boom" in failed["MU"]
    assert rows > 0 and kr.calls and kr.calls[0][0] == ["000660.KS"]
    assert "000660.KS" in col._checked and "MU" not in col._checked
    assert store.last_ts("000660.KS") is not None


async def test_korean_backfill_older_days_from_yfinance(settings, calendar):
    korea_only(settings)
    keep = datetime(2026, 10, 21, 15, 0, tzinfo=UTC)  # Naver 最早一根：首尔 10-22 00:00 之前
    kr = FakeKorea(keep)
    col, store, day = make(settings, calendar, korea=kr)
    out = await col.backfill(["000660.KS"], days=20)
    assert out["000660.KS"] > 0
    cut = datetime(2026, 10, 21, 15, 0, tzinfo=UTC)  # 首尔 10-22 00:00
    yrows = store.conn.execute("SELECT max(ts) FROM bars WHERE symbol = '000660.KS' AND source = 'yfinance'").fetchone()[0]
    nrows = store.conn.execute("SELECT min(ts) FROM bars WHERE symbol = '000660.KS' AND source LIKE 'naver_%'").fetchone()[0]
    assert yrows < cut.timestamp() <= nrows  # 按首尔日期整天切开
    assert day.calls and day.calls[0][2] == cut


class PartlyFailedDay(FakeDay):
    """yfinance 的替身：返回一部分、结果的 failed 里列着这个代码（跨多段的下载中间一段失败）。"""

    async def intraday_bars(self, symbols, start, end=None, *, prepost=False):
        from tickersentinel.sources.prices_yfinance import Bars

        self.calls.append((list(symbols), start, end, prepost))
        out = Bars({s: frame(start, start + timedelta(hours=1)) for s in symbols})
        out.failed.update({s: "curl timeout" for s in symbols})
        return out


@pytest.mark.parametrize("day_cls", [lambda: FakeDay(fail={"000660.KS"}), PartlyFailedDay])
async def test_korean_backfill_counts_failed_yfinance_fill_as_failure(settings, calendar, day_cls):
    """补首尔更早的部分时 yfinance 出错（整次出错或结果的 failed 里有它）：记为失败、过 RETRY_FAILED 整段重补；
    Naver 取到的照样入库。"""
    korea_only(settings)
    keep = datetime(2026, 10, 21, 15, 0, tzinfo=UTC)
    kr = FakeKorea(keep)
    col, store, day = make(settings, calendar, korea=kr, day=day_cls())
    out = await col.backfill(["000660.KS"], days=20)
    assert out["000660.KS"] == -1 and "000660.KS" in col._failed
    naver_rows = store.conn.execute(
        "SELECT count(*) FROM bars WHERE symbol = '000660.KS' AND source LIKE 'naver_%'").fetchone()[0]
    assert naver_rows > 0


async def test_korean_gap_fill_uses_whole_seoul_days_only(settings, calendar):
    """停机后的空档：起点在某个首尔日期中间时，yfinance 从第二天 00:00 补起（那天已有的 Naver K 线不被覆盖）；
    Naver 一根都没给时，最近 NAVER_DAYS 那几天不拿 yfinance 顶。"""
    from tickersentinel.jobs.collect import NAVER_DAYS
    from tickersentinel.sources.prices_naver_kr import KST, day_start

    korea_only(settings)
    kr = FakeKorea(NOW + timedelta(days=1))  # Naver 什么都没有
    col, store, day = make(settings, calendar, korea=kr)
    start = datetime(2026, 10, 15, 3, 0, tzinfo=UTC)  # 首尔 10-15 12:00（盘中）
    await col._fetch_korea(["000660.KS"], start, NOW, prepost=True)
    syms, s0, s1, _ = day.calls[0]
    assert s0 == datetime(2026, 10, 15, 15, 0, tzinfo=UTC)  # 首尔 10-16 00:00
    assert s1 == day_start((NOW - NAVER_DAYS).astimezone(KST).date())
    lo, hi = store.conn.execute("SELECT min(ts), max(ts) FROM bars WHERE symbol = '000660.KS'").fetchone()
    assert lo >= s0.timestamp() and hi < s1.timestamp()
    # 起点正好是首尔日期的 00:00：照常从起点补
    day.calls.clear()
    await col._fetch_korea(["000660.KS"], s0, NOW, prepost=True)
    assert day.calls[0][1] == s0


class _PremarketOnlyDay(FakeDay):
    """yfinance：只有 pre（美东 04:00）以后的盘前 K 线，夜里 = 休市。"""

    def __init__(self, pre: datetime):
        super().__init__()
        self.pre = pre

    async def intraday_bars(self, symbols, start, end=None, *, prepost=False):
        self.calls.append((list(symbols), start, end, prepost))
        lo = max(start, self.pre)
        if end <= lo:
            raise NoDataError("休市")
        return {s: frame(lo, end) for s in symbols}


def _night_settings(settings):
    isolate(settings, ("MU",))
    settings.macro.enabled = False
    settings.universe.classes["us_equity"] = AlertRules(hours="24x5")


async def test_night_gap_is_refilled_after_restart(settings, calendar):
    """Hyperliquid 美东 22:00 起断到 05:00，04:00 起 yfinance 的盘前 K 线照常入库；05:00 重启 tsen run（Hyperliquid 已恢复）：
    原来夜盘游标只在内存里，新进程的夜盘起点 = 库里最后一根（盘前 yfinance 的）− OVERLAP ≈ 04:20，22:00–04:00 的夜盘永久缺失。
    现在新进程从库里最后一根 hyperliquid K 线往前 OVERLAP 补起。"""
    _night_settings(settings)
    t0 = datetime(2026, 10, 28, 2, 0, tzinfo=UTC)  # 周二美东 22:00
    pre = t0 + timedelta(hours=6)  # 周三美东 04:00
    store = BarStore(":memory:")
    clock = {"t": t0}
    night = FakeNight()
    night.night_fail = True
    col = BarCollector(settings, calendar, store, day=_PremarketOnlyDay(pre), night=night, clock=lambda: clock["t"])
    for s in col.targets():
        store.upsert(s, frame(t0 - timedelta(minutes=30), t0), "hyperliquid")  # 断开前的夜盘
    t = t0
    while t < pre + timedelta(minutes=60):
        t += timedelta(minutes=2)
        clock["t"] = t
        await col.collect(t)
    assert store.last_ts("MU") > pre  # 盘前 yfinance 已经写进库
    night2 = FakeNight()  # 重启：新进程、同一个库，Hyperliquid 已恢复
    col2 = BarCollector(settings, calendar, store, day=_PremarketOnlyDay(pre), night=night2, clock=lambda: clock["t"])
    t += timedelta(minutes=2)
    clock["t"] = t
    await col2.collect(t)
    assert night2.night_calls and night2.night_calls[-1][1] <= t0 - OVERLAP
    await col2.collect(t + timedelta(minutes=2))
    assert night2.night_calls[-1][1] == t - OVERLAP  # 成功以后照常增量


async def test_night_restart_catchup_is_bounded(settings, calendar):
    """库里最后一根 hyperliquid K 线是很久以前的（合约下架过、长时间断开）：重启后最多往前补 NIGHT_CATCHUP，不一口气重取几周。"""
    from tickersentinel.jobs.collect import NIGHT_CATCHUP

    _night_settings(settings)
    night = FakeNight()
    col, store, day = make(settings, calendar, night=night)
    old = NOW - timedelta(days=20)
    store.upsert("MU", frame(old - timedelta(minutes=30), old), "hyperliquid")
    store.upsert("MU", frame(NOW - timedelta(minutes=30), NOW - timedelta(minutes=10)), "yfinance")
    await col.collect()
    assert night.night_calls[-1][1] == NOW - NIGHT_CATCHUP - OVERLAP


async def test_night_start_without_hyperliquid_bars_follows_day(settings, calendar):
    """库里一根 hyperliquid K 线都没有（Hyperliquid 没上架这个代码）：和原来一样，从库里最后一根往前 OVERLAP。"""
    _night_settings(settings)
    night = FakeNight()
    col, store, day = make(settings, calendar, night=night)
    store.upsert("MU", frame(NOW - timedelta(minutes=30), NOW - timedelta(minutes=10)), "yfinance")
    await col.collect()
    assert night.night_calls[-1][1] == NOW - timedelta(minutes=11) - OVERLAP
