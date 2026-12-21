"""盯盘主循环的稳健性（2026-11-21 第四轮审查）：段开始那一次取数出错时的降级与重估（monitor-1）、热更新落在一轮检测中间
（monitor-2）、篮子成分这一次没取到（monitor-9）、持仓本身是自己主题的同业时的留一法篮子（config-3）。全部离线。"""

import asyncio
from datetime import date, datetime, timedelta

import pandas as pd
import pytest

from tickersentinel.config import AlertRules, Instrument, LLMTasks, pseudo_label
from tickersentinel.detect.clock import CmeClock, ExchangeClock
from tickersentinel.jobs.monitor import DEGRADED_TRIES, IntradayMonitor, build_groups, skipped_baskets
from tickersentinel.sources.base import SourceError
from tickersentinel.sources.prices_yfinance import Bars
from tickersentinel.timeutil import UTC

from conftest import TARGET_DAY, FakePriceSource, at, build_market, isolate
from test_segments import SegPrices, et, make_bars, monitor_for, us_segments


class FlakyPrices(SegPrices):
    """SegPrices 加上几个开关：日线整体失败、分钟线这一次不给某些代码、第一次取到某个代码时调用 hook（模拟热更新）。"""

    def __init__(self, bars, daily=None):
        super().__init__(bars, daily)
        self.daily_fail = False
        self.daily_calls = 0
        self.drop: set[str] = set()
        self.failed: set[str] = set()
        self.hook = None

    async def intraday_bars(self, symbols, start, end=None, *, prepost=False):
        if self.hook is not None and "MU" in symbols:
            hook, self.hook = self.hook, None
            hook()
        out = await super().intraday_bars([s for s in symbols if s not in self.drop | self.failed], start, end,
                                          prepost=prepost)
        return Bars(out, failed={s: "timeout" for s in self.failed if s in symbols})

    async def daily_bars(self, symbols, lookback_days):
        self.daily_calls += 1
        if self.daily_fail:
            raise SourceError("[fake] 日线超时")
        return await super().daily_bars(symbols, lookback_days)


# ───────── monitor-1：降级的上下文 ─────────


def _premarket_after_a_drop(calendar):
    """前一个交易日盘中 MU 跌了 7%，今天盘前风平浪静。"""
    day = date(2026, 10, 9)
    prev = calendar.previous_session(day).day
    segs = us_segments(calendar, day)
    mu, mu_d = make_bars(segs, shocks={(("regular", prev), 100): -0.07})
    soxx, soxx_d = make_bars(segs, price=250, seed=4)
    return day, prev, FlakyPrices({"MU": mu, "SOXX": soxx}, {"MU": mu_d, "SOXX": soxx_d})


async def test_premarket_reference_falls_back_to_the_last_close_when_daily_fails(settings, calendar):
    """段开始那一次日线取不到：盘前参照价退回“上一个交易日收盘前最后一分钟”，不是昨天盘前的最后一根（那会推出假的跌超 5%）；
    记为降级、过 5 分钟重估，日线恢复后换成正常的上下文。"""
    day, prev, prices = _premarket_after_a_drop(calendar)
    prices.daily_fail = True
    mon, _, _ = monitor_for(settings, calendar, prices)
    assert await mon.tick(now=et(day, 4, 15)) == []  # 原来：参照价是昨天 09:29 的盘前价，推“【盘前】较昨收跌超 5%”
    ctx = mon.ctx["us"]
    true_close = float(prices.daily["MU"]["close"].loc[pd.Timestamp(prev)])
    assert ctx.prev_close["MU"] == pytest.approx(true_close)
    assert "日线取不到" in ctx.degraded
    assert mon.degraded_status()["us"]["retries"] == 0 and mon.degraded_status()["us"]["kind"] == "pre"

    prices.daily_fail = False
    await mon.tick(now=et(day, 4, 18))  # 还不到 5 分钟：不重估
    assert mon.ctx["us"] is ctx
    await mon.tick(now=et(day, 4, 21))
    new = mon.ctx["us"]
    assert new is not ctx and new.degraded == [] and new.retries == 1
    assert new.prev_close["MU"] == pytest.approx(true_close)
    assert new.last_bar is not None  # 看到过的 K 线带过来（段尾补检要用）
    assert mon.degraded_status() == {}


async def test_degraded_context_is_reestimated_with_backoff_then_hourly(settings, calendar):
    """重估间隔翻倍（5、10、20、40、60、60 分钟），用完 DEGRADED_TRIES 次以后每小时一次，直到这一段结束（审查 detect-3：
    原来 6 次以后不再重估，CME / UTC 一段 23 个小时，取数恢复了全天累计也一直关着）。"""
    day, _, prices = _premarket_after_a_drop(calendar)
    prices.daily_fail = True
    mon, _, _ = monitor_for(settings, calendar, prices)
    t = et(day, 4, 15)
    while t < et(day, 9, 25):  # 盘前 5 个多小时一直取不到日线
        await mon.tick(now=t)
        t += timedelta(minutes=5)
    # 04:20、04:30、04:50、05:30、06:30、07:30（6 次），之后 08:30 再一次；不是每分钟一次
    assert mon.ctx["us"].retries == DEGRADED_TRIES + 1 and mon.ctx["us"].degraded
    assert prices.daily_calls == 2 + DEGRADED_TRIES


def test_retry_delay_is_capped_for_any_number_of_retries():
    from tickersentinel.jobs.monitor import DEGRADED_RETRY_MAX, retry_delay

    assert retry_delay(0) == timedelta(minutes=5) and retry_delay(DEGRADED_TRIES) == DEGRADED_RETRY_MAX
    assert retry_delay(10_000) == DEGRADED_RETRY_MAX  # 一段 20 多个小时、每小时一次：间隔不会溢出


async def test_cme_reference_recovers_after_a_long_outage(settings, calendar):
    """CME 段开始时黄金的历史分钟线取数失败 4 个小时（参照价只能从段开始以前的分钟线来，全天累计关着）；恢复以后的重估
    补上参照价，之后慢慢涨 5% 照常推全天累计（审查 detect-3：原来重估 6 次、约 3 小时 15 分以后就停了，这一段剩下的都不推）。"""
    day = date(2026, 10, 9)
    segs = us_segments(calendar, day)
    mu, mu_d = make_bars(segs)
    soxx, soxx_d = make_bars(segs, price=250, seed=4)
    cme = CmeClock()
    target = cme.segment_for(day)
    csegs = [*cme.previous(target, 6), target]
    shocks = {(("cme", day), 600 + k): 0.001 for k in range(50)}  # 每分钟 0.1%：不触发急涨急跌
    gold, _ = make_bars(csegs, price=4000, sigma=0.00002, seed=5, shocks=shocks)
    prices = FlakyPrices({"MU": mu, "SOXX": soxx, "GC=F": gold}, {"MU": mu_d, "SOXX": soxx_d})
    settings.universe.watchlist.append(Instrument(symbol="GC=F", name="黄金", asset_class="future",
                                                  alert=AlertRules(day_pct=[1.5, 2.5])))
    mon, _, _ = monitor_for(settings, calendar, prices, symbols=("MU", "GC=F"))
    prices.failed = {"GC=F"}
    t, out, failures = target.open + timedelta(minutes=2), [], []
    while t < target.open + timedelta(minutes=720):
        if t >= target.open + timedelta(minutes=240):
            prices.failed = set()
        try:
            out += await mon.tick(now=t)
        except SourceError:  # 取不到黄金的那 4 个小时：每次都算检测失败（审查 round6 R1），恢复后不再报
            failures.append(t)
        t += timedelta(minutes=1)
    assert failures and max(failures) < target.open + timedelta(minutes=240)
    ctx = mon.ctx["cme"]
    assert ctx.retries > DEGRADED_TRIES and not ctx.degraded and "GC=F" in ctx.prev_close
    assert any(a.symbol == "GC=F" and any(x.rule == "day" for x in a.triggers) for a in out)


async def test_reestimate_failure_keeps_the_old_context(settings, calendar):
    day, _, prices = _premarket_after_a_drop(calendar)
    prices.daily_fail = True
    mon, _, _ = monitor_for(settings, calendar, prices)
    await mon.tick(now=et(day, 4, 15))
    ctx = mon.ctx["us"]
    real = prices.intraday_bars
    calls = {"n": 0}

    async def broken(symbols, start, end=None, *, prepost=False):
        calls["n"] += 1
        if calls["n"] == 1:  # 重估时取历史分钟线出错；这一次检测本身照常
            raise SourceError("[fake] 历史分钟线超时")
        return await real(symbols, start, end, prepost=prepost)

    prices.intraday_bars = broken
    await mon.tick(now=et(day, 4, 21))  # 不抛异常：重估失败不算这一组检测失败
    assert mon.ctx["us"] is ctx and ctx.retries == 1


async def test_degraded_status_goes_into_the_heartbeat(settings, calendar):
    import json

    from tickersentinel.app import App

    async with App(settings) as app:
        app.write_heartbeat()
        assert json.loads(app.storage.kv_get("runtime:heartbeat"))["degraded"] == {}
        day, _, prices = _premarket_after_a_drop(calendar)
        prices.daily_fail = True
        mon, _, _ = monitor_for(settings, calendar, prices)
        await mon.tick(now=et(day, 4, 15))
        app.monitor = mon
        app.write_heartbeat()
        hb = json.loads(app.storage.kv_get("runtime:heartbeat"))["degraded"]
        assert hb["us"]["kind"] == "pre" and "日线取不到" in hb["us"]["reasons"]


# ───────── monitor-2：热更新落在一轮检测中间 ─────────


async def test_hot_reload_mid_tick_does_not_freeze_later_groups_on_the_old_scope(settings, calendar):
    """us 组取数的时候确认了 /scope（加白银）：排在后面的 cme 组不能按旧分组估了写回——否则白银这一整段（23 小时）都不检测。"""
    day = date(2026, 10, 9)
    segs = us_segments(calendar, day)
    mu, mu_d = make_bars(segs)
    soxx, soxx_d = make_bars(segs, price=250, seed=4)
    cme = CmeClock()
    target = cme.segment_for(day)
    csegs = [*cme.previous(target, 6), target]
    gold, _ = make_bars(csegs, price=4000, sigma=0.0001, seed=5)
    silver, _ = make_bars(csegs, price=50, sigma=0.0001, seed=6, shocks={(("cme", day), 900): 0.05})  # 美东 09:00 涨 5%
    prices = FlakyPrices({"MU": mu, "SOXX": soxx, "GC=F": gold, "SI=F": silver}, {"MU": mu_d, "SOXX": soxx_d})
    settings.universe.watchlist.append(Instrument(symbol="GC=F", name="黄金", asset_class="future"))
    mon, _, _ = monitor_for(settings, calendar, prices, symbols=("MU", "GC=F"))
    assert [g.key for g in mon.groups] == ["us", "cme"]

    def add_silver():
        settings.universe.watchlist.append(Instrument(symbol="SI=F", name="白银", asset_class="future",
                                                      alert=AlertRules(day_pct=[1.5, 2.5])))
        mon.reload()

    prices.hook = add_silver  # us 组估基线取分钟线的时候，热更新发生
    await mon.tick(now=et(day, 10, 0))
    assert "cme" not in mon.ctx  # 原来：按旧分组（只有黄金）估的上下文写回，下一轮直接复用到段结束
    alerts = await mon.tick(now=et(day, 10, 1))
    assert set(mon.ctx["cme"].baselines) == {"GC=F", "SI=F"}
    assert "SI=F" in {a.symbol for a in alerts}


# ───────── monitor-9：篮子成分这一次没取到 ─────────


def _krx_drift(drift: dict[str, float], minutes: int = 240):
    """首尔两只：目标段从第 30 分钟起 minutes 分钟里慢慢跌 drift（不触发急涨急跌）。"""
    krx = ExchangeClock("XKRX")
    target = krx.segment_at(datetime(2026, 10, 20, 1, 0, tzinfo=UTC))  # 10-20 首尔 10:00
    segs = [*krx.previous(target, 6), target]
    bars, daily = {}, {}
    for i, sym in enumerate(("000660.KS", "005930.KS")):
        shocks = {(("exchange", target.day), 30 + k): drift[sym] / minutes for k in range(minutes)}
        df, _ = make_bars(segs, price=300000 - 100000 * i, sigma=0.0002, seed=11 + i, shocks=shocks)
        bars[sym] = df
        daily[sym] = pd.DataFrame({"close": [float(df[df.index < g.close]["close"].iloc[-1]) for g in segs]},
                                  index=pd.DatetimeIndex([pd.Timestamp(g.day) for g in segs]))
    return target, bars, daily


async def test_basket_is_skipped_when_a_member_is_missing_this_round(settings, calendar):
    """海力士 -7.2%、三星 -2%（慢慢跌）：篮子约 -4.6%，没到 5% 的档位。某一次三星没取到：原来篮子 = 海力士一只 = -7.2%，
    推出数字错误的“首尔篮子较昨收跌超 5%”，冷却还把这一档记为已推。"""
    target, bars, daily = _krx_drift({"000660.KS": -0.075, "005930.KS": -0.02})
    prices = FlakyPrices(bars, daily)
    mon, storage, _ = monitor_for(settings, calendar, prices, symbols=("000660.KS", "005930.KS", "SKHY"))
    assert await mon.tick(now=target.open + timedelta(minutes=275)) == []
    prices.drop = {"005930.KS"}
    assert [a.symbol for a in await mon.tick(now=target.open + timedelta(minutes=276))] == []
    assert mon.ctx["XKRX"].basket_skipped == {"night:memory:XKRX"}
    prices.drop = set()
    assert await mon.tick(now=target.open + timedelta(minutes=277)) == []
    assert mon.ctx["XKRX"].basket_skipped == set() and storage.alerts_for_day(target.key) == []
    prices.failed = {"005930.KS"}  # 行情源报了取数失败（Bars.failed）：同样不算
    assert await mon.tick(now=target.open + timedelta(minutes=278)) == []
    assert mon.ctx["XKRX"].basket_skipped == {"night:memory:XKRX"}


def test_skipped_baskets_uses_failures_and_members_seen_earlier(calendar):
    seg = CmeClock().segment_for(TARGET_DAY)
    idx = pd.date_range(seg.open, periods=3, freq="1min")
    df = pd.DataFrame({"close": [1.0, 1.0, 1.0]}, index=idx)
    baskets = {"night:t:XKRX": ["A", "B"], "basket:u": ["C", "D"]}
    seen: set[str] = set()
    # 第一次：B 还没成交（不在结果里，也没报失败）：照旧算；D 报了取数失败：它的篮子不算
    assert skipped_baskets(baskets, Bars({"A": df, "C": df}, failed={"D": "timeout"}), seg, seen) == {"basket:u"}
    assert seen == {"A", "C"}
    # A 出现过、这一次又没有：是没取到，不是没成交
    assert skipped_baskets(baskets, {"C": df, "D": df}, seg, seen) == {"night:t:XKRX"}
    assert skipped_baskets(baskets, {"A": df, "C": df, "D": df}, seg, seen) == set()
    # 只有段开始以前的 K 线（取数的 start 没卡住）：不算这一段出现过
    old = df.set_axis(idx - timedelta(days=1))
    assert skipped_baskets({"x": ["E"]}, {"E": old}, seg, seen) == set() and "E" not in seen


async def test_us_basket_member_missing_drops_the_split_not_the_alert(settings, calendar):
    """美股基准篮子少了一只：这一次没有板块拆分（不按剩下的成分算一个错的），异动本身照常推。"""
    isolate(settings, ("MU",))
    th = settings.universe.themes["memory"]
    th.benchmark, th.peers = "basket", {"SNDK": "", "WDC": ""}
    settings.attribution.enabled = False
    settings.macro.enabled = False
    settings.llm.tasks = LLMTasks(brief=[], attribution=[], events=[], chat=[])
    shocks = {("MU", TARGET_DAY, 120 + i): -0.006 for i in range(5)}
    market = build_market(calendar, shocks=shocks)

    class Dropping(FakePriceSource):
        drop: set[str] = set()

        async def intraday_bars(self, symbols, start, end=None, *, prepost=False):
            return await super().intraday_bars([s for s in symbols if s not in self.drop], start, end, prepost=prepost)

    from tickersentinel.agents.attribution import Attributor
    from tickersentinel.llm.client import LLMClient
    from tickersentinel.news.hub import NewsHub
    from tickersentinel.notify.console import ConsoleNotifier
    from tickersentinel.storage import Storage

    prices = Dropping(market)
    mon = IntradayMonitor(settings, calendar, prices, Storage(":memory:"), ConsoleNotifier(echo=False),
                          Attributor(settings, NewsHub([], settings.universe), LLMClient(settings.llm)))
    await mon.tick(now=at(market.target, 100))  # WDC 在这一段出现过
    prices.drop = {"WDC"}
    alerts = await mon.tick(now=at(market.target, 125))
    a = next(a for a in alerts if a.symbol == "MU")
    assert a.benchmark_move_pct is None and a.abnormal_move_pct is None and "basket:memory" not in a.peers_move_pct


# ───────── config-3：持仓本身是自己主题的同业 ─────────


def test_holding_that_is_also_a_peer_gets_a_leave_one_out_basket(settings, calendar):
    isolate(settings, ("MU", "SNDK"))
    u = settings.universe
    th = u.themes["memory"]
    th.benchmark, th.peers = "basket", {"SNDK": "", "WDC": "", "SKHY": ""}
    assert u.benchmark_for("MU") == "basket:memory" and u.basket_members("basket:memory") == ["SNDK", "WDC", "SKHY"]
    code = u.benchmark_for("SNDK")
    assert code == "basket:memory:-SNDK" and u.basket_members(code) == ["WDC", "SKHY"]
    assert u.label(code) == "存储芯片篮子（不含 SNDK）" and pseudo_label(code) == "memory 同业篮子（不含 SNDK）"
    assert u.theme_keys_of(code) == ["memory"] and u.display(code) == "存储芯片篮子（不含 SNDK）"
    assert set(u.benchmarks) == {"basket:memory", code} and set(u.intraday_symbols) == {"MU", "SNDK", "WDC", "SKHY"}
    g = next(g for g in build_groups(settings, calendar) if g.key == "us")
    assert g.benchmarks == {"MU": "basket:memory", "SNDK": code}
    assert g.baskets == {"basket:memory": ["SNDK", "WDC", "SKHY"], code: ["WDC", "SKHY"]}
    assert set(g.fetch) == {"MU", "SNDK", "WDC", "SKHY"}  # 篮子本身不去数据源取


async def test_holdings_own_move_is_not_counted_as_its_sector(settings, calendar):
    """SNDK 自己的消息跌了 3%：它的板块（篮子）不能把它自己的 1/3 算进去。"""
    isolate(settings, ("MU", "SNDK"))
    th = settings.universe.themes["memory"]
    th.benchmark, th.peers = "basket", {"SNDK": "", "WDC": "", "SKHY": ""}
    settings.attribution.enabled = False
    settings.macro.enabled = False
    settings.llm.tasks = LLMTasks(brief=[], attribution=[], events=[], chat=[])
    market = build_market(calendar, shocks={("SNDK", TARGET_DAY, 120 + i): -0.006 for i in range(5)})
    from tickersentinel.agents.attribution import Attributor
    from tickersentinel.llm.client import LLMClient
    from tickersentinel.news.hub import NewsHub
    from tickersentinel.notify.console import ConsoleNotifier
    from tickersentinel.storage import Storage

    mon = IntradayMonitor(settings, calendar, FakePriceSource(market), Storage(":memory:"), ConsoleNotifier(echo=False),
                          Attributor(settings, NewsHub([], settings.universe), LLMClient(settings.llm)))
    alerts = await mon.tick(now=at(market.target, 125))
    a = next(a for a in alerts if a.symbol == "SNDK")
    assert a.benchmark == "basket:memory:-SNDK"
    others = (a.peers_move_pct["WDC"] + a.peers_move_pct["SKHY"]) / 2
    assert a.benchmark_move_pct == pytest.approx(others, abs=0.02)
    assert abs(a.benchmark_move_pct - a.move_pct) > 2.0  # 自己的 -3% 没混进“板块”
    assert mon.ctx["us"].baselines["SNDK"].beta < 1.5


# ───────── detect-1：组合行情源把 Bars.failed 传上来；段中途第一次估计就记下见过的成分 ─────────


async def test_first_tick_with_failed_member_through_routed_source(settings, calendar):
    """作者的配置：RoutedPriceSource（美股 ≠ 海外）。段已经开了 276 分钟、tsen run 刚启动，第一次检测三星就取数失败：
    原来 Routed 把 Bars.failed 丢了、basket_seen 又是空的，篮子 = 海力士一只 = -7.35%，推出假的“首尔篮子跌超 5%”。"""
    from tickersentinel.sources.prices_alpaca import RoutedPriceSource

    target, bars, daily = _krx_drift({"000660.KS": -0.075, "005930.KS": -0.02})
    kr = FlakyPrices(bars, daily)
    routed = RoutedPriceSource(us=FlakyPrices({}, {}), foreign=kr)
    mon, storage, _ = monitor_for(settings, calendar, routed, symbols=("000660.KS", "005930.KS", "SKHY"))
    kr.failed = {"005930.KS"}
    alerts = await mon.tick(now=target.open + timedelta(minutes=276))
    assert not any(a.symbol == "night:memory:XKRX" for a in alerts)
    ctx = mon.ctx["XKRX"]
    assert ctx.basket_skipped == {"night:memory:XKRX"}
    assert any("分钟线取数失败" in r for r in ctx.degraded)  # 基线估计也知道这一次缺了三星，过几分钟重估


async def test_restart_mid_segment_seeds_seen_members(settings, calendar):
    """段中途重启（或热更新、换段后第一次）：估基线时把这一段已经有 K 线的成分记进 basket_seen。之后检测时三星悄悄缺了
    （没报取数失败）也能认出来；原来 basket_seen 空着，第一次检测就按海力士一只算篮子。"""

    class DropLive(FlakyPrices):
        async def intraday_bars(self, symbols, start, end=None, *, prepost=False):
            if start >= target.open:  # 检测时的取数（从段开始取）：三星没有；估基线的历史请求照常
                symbols = [s for s in symbols if s != "005930.KS"]
            return await super().intraday_bars(symbols, start, end, prepost=prepost)

    target, bars, daily = _krx_drift({"000660.KS": -0.075, "005930.KS": -0.02})
    prices = DropLive(bars, daily)
    mon, storage, _ = monitor_for(settings, calendar, prices, symbols=("000660.KS", "005930.KS", "SKHY"))
    alerts = await mon.tick(now=target.open + timedelta(minutes=276))
    assert not any(a.symbol == "night:memory:XKRX" for a in alerts)
    ctx = mon.ctx["XKRX"]
    assert "005930.KS" in ctx.basket_seen and ctx.basket_skipped == {"night:memory:XKRX"}
    assert ctx.degraded == []  # 估计本身没有降级：这一段的 K 线只用来记“见过”，基线照旧只用段开始以前的


# ───────── 审查 round6 R1：组合行情源一路出错（merge_legs 返回另一路的部分结果 + failed） ─────────


def _two_legs(calendar, shocks=None):
    """同一个美股组跨两路（例如主题基准写成指数 ^SOX、又配了 Alpaca）：SOXX 走正常的一路，MU、SNDK 走另一路。"""
    from tickersentinel.sources.prices_routing import SplitPriceSource

    day = date(2026, 10, 9)
    segs = us_segments(calendar, day)
    mu, mu_d = make_bars(segs)
    sndk, sndk_d = make_bars(segs, price=80, seed=5, shocks=shocks)
    soxx, soxx_d = make_bars(segs, price=250, seed=4)
    data = ({"MU": mu, "SNDK": sndk, "SOXX": soxx}, {"MU": mu_d, "SNDK": sndk_d, "SOXX": soxx_d})
    ok, other = FlakyPrices(*data), FlakyPrices(*data)
    return day, ok, other, SplitPriceSource(lambda s: s == "SOXX", ok, other)


async def test_partial_daily_failure_is_degraded_in_the_post_segment(settings, calendar):
    """盘后段：MU 那一路日线取数失败（另一路照常返回）。原来只有整次 daily_bars 抛错才记“日线取不到”，部分结果时
    β 退回默认值、参照价改用分钟线，ctx.degraded 却是空的，整个盘后段不重估。"""
    day, ok, other, prices = _two_legs(calendar)
    other.daily_fail = True
    mon, _, _ = monitor_for(settings, calendar, prices)
    await mon.tick(now=et(day, 16, 15))
    ctx = mon.ctx["us"]
    assert any(r.startswith("日线取数失败：") and "MU" in r for r in ctx.degraded)
    other.daily_fail = False  # 恢复以后按退避重估，降级消失
    await mon.tick(now=et(day, 16, 25))
    assert not mon.ctx["us"].degraded


async def test_intraday_leg_failure_of_a_holding_still_counts_as_a_failed_tick(settings, calendar):
    """盘中：持仓那一路分钟线每分钟都取数失败。原来 merge_legs 只记一条 info、tick 返回 []，那一路的持仓一直不检测、
    心跳也没有错误；现在别的照常检测、推送，tick 最后仍抛 SourceError（“us 组检测失败”、连续失败提醒看得到）。"""
    day, ok, other, prices = _two_legs(calendar, shocks={(("regular", date(2026, 10, 9)), 85): 0.06})
    mon, _, notifier = monitor_for(settings, calendar, prices, symbols=("MU", "SNDK"))
    await mon.tick(now=et(day, 10, 0))
    other.failed = {"MU"}  # MU 这一次取数失败，SNDK 照样取到（10:55 急涨 6%）
    with pytest.raises(SourceError, match="MU"):
        await mon.tick(now=et(day, 11, 0))
    assert [m.title for _, m in notifier.sent if "SNDK" in m.title]  # 失败不耽误别的持仓推送
    assert mon._partial_errors and "SNDK" not in str(mon._partial_errors[0])
    other.failed = set()
    await mon.tick(now=et(day, 11, 1))  # 恢复后不再报错


async def test_failed_symbol_outside_the_active_set_is_not_a_failed_tick(settings, calendar):
    """只是基准 / 同业（不是这一段要检测的持仓）取数失败：照旧只进 Bars.failed（篮子跳过、基线降级），不算检测失败。"""
    day, ok, other, prices = _two_legs(calendar)
    mon, _, _ = monitor_for(settings, calendar, prices)
    await mon.tick(now=et(day, 10, 0))
    ok.failed = {"SOXX"}
    assert await mon.tick(now=et(day, 10, 30)) == []


# ───────── monitor-7：日历说开市、整段没有 K 线 ─────────


class _HolidayPrices(FlakyPrices):
    """目标段（cutoff 以后）一根 K 线都没有：照 yfinance 的行为抛 NoDataError（请求没出错，只是没数据）。"""

    cutoff = None

    async def intraday_bars(self, symbols, start, end=None, *, prepost=False):
        from tickersentinel.sources.base import NoDataError

        out = await super().intraday_bars(symbols, start, end, prepost=prepost)
        out = Bars({s: df[df.index < self.cutoff] for s, df in out.items()}, failed=dict(out.failed))
        if not any(len(df) for df in out.values()):
            raise NoDataError("[fake] 没有 K 线")
        return out


async def test_whole_segment_without_bars_is_not_a_failed_tick(settings, calendar):
    """CME 圣诞节那样日历照样切出一段、全程没有 K 线：原来过了 NO_BARS_GRACE 每分钟记一次检测失败（第 5 次推“连续失败”，
    这一整段别的组真坏了也不再提醒）；现在只记一条日志、不算失败。段里已经有过 K 线、之后又一根都取不到的，照旧算失败。"""
    from tickersentinel.sources.base import NoDataError

    day = date(2026, 10, 9)
    segs = us_segments(calendar, day)
    mu, mu_d = make_bars(segs)
    soxx, soxx_d = make_bars(segs, price=250, seed=4)
    cme = CmeClock()
    target = cme.segment_for(day)
    gold, _ = make_bars([*cme.previous(target, 6), target], price=4000, sigma=0.0001, seed=5)
    prices = _HolidayPrices({"MU": mu, "SOXX": soxx, "GC=F": gold}, {"MU": mu_d, "SOXX": soxx_d})
    prices.cutoff = target.open
    settings.universe.watchlist.append(Instrument(symbol="GC=F", name="黄金", asset_class="future"))
    mon, _, _ = monitor_for(settings, calendar, prices, symbols=("GC=F",))
    for k in range(35, 45):  # 过了宽限（CME 的宽限另加 15 分钟行情延迟）
        assert await mon.tick(now=target.open + timedelta(minutes=k)) == []
    # 另一种：这一段已经取到过 K 线，之后行情源又一根都不给（不是休市）：照旧算失败
    mon, _, _ = monitor_for(settings, calendar, prices, symbols=("GC=F",))
    prices.cutoff = target.open + timedelta(minutes=30)
    assert await mon.tick(now=target.open + timedelta(minutes=25)) == []
    prices.cutoff = target.open
    with pytest.raises(NoDataError):
        await mon.tick(now=target.open + timedelta(minutes=40))



async def test_exchange_segment_without_any_bars_still_fails(settings, calendar):
    """交易所的段（日历判断过开市）整段没有 K 线不是休市，是行情源坏了：照旧算检测失败。只走 yfinance 一路的东京 / 沪深组没有兜底，
    静默的话整段不盯、心跳里也看不到（low 复查：monitor-7 的静默只给 CME / UTC 这类不收录节假日的钟）。"""
    from tickersentinel.sources.base import NoDataError

    day = date(2026, 10, 9)
    segs = us_segments(calendar, day)
    mu, mu_d = make_bars(segs)
    soxx, soxx_d = make_bars(segs, price=250, seed=4)
    regular = next(g for g in segs if g.kind == "regular" and g.day == day)
    prices = _HolidayPrices({"MU": mu, "SOXX": soxx}, {"MU": mu_d, "SOXX": soxx_d})
    prices.cutoff = regular.open
    settings.universe.classes["us_equity"] = AlertRules(hours="regular")
    mon, _, _ = monitor_for(settings, calendar, prices, symbols=("MU",))
    with pytest.raises(NoDataError):
        await mon.tick(now=regular.open + timedelta(minutes=30))

# ───────── monitor-8：回放里 UTC 段的参照价 ─────────


async def test_utc_reference_in_replay_matches_live(settings, calendar):
    """BTC 在 UTC 00:00 那一分钟跌 5.5%：实盘取数不含 ref_at，参照价是 23:59 那根的收盘；回放把整段分钟线传进来，
    原来 asof_close 用 <= 选中 00:00 那一根（已经属于本段、是跌完以后的价），第一分钟的跳空回放看不到（审查 monitor-8）。"""
    from tickersentinel.detect.clock import UtcClock
    from tickersentinel.jobs.monitor import prepare_context

    clock = UtcClock()
    target = clock.segment_for(date(2026, 10, 9))
    segs = [*clock.previous(target, 6), target]
    btc, _ = make_bars(segs, price=100000, sigma=0.0002, seed=7, shocks={(("utc", target.day), 0): -0.055})
    settings.universe.watchlist.append(Instrument(symbol="BTC-USD", name="比特币", asset_class="crypto"))
    isolate(settings, ("BTC-USD",))
    group = next(g for g in build_groups(settings, calendar) if g.key == "utc")
    prices = SegPrices({"BTC-USD": btc})
    expected = float(btc[btc.index < target.open]["close"].iloc[-1])
    live = await prepare_context(settings, group, target, prices, now=target.open + timedelta(minutes=1))
    replay = await prepare_context(settings, group, target, prices, intraday={"BTC-USD": btc}, daily={})
    assert live.prev_close["BTC-USD"] == pytest.approx(expected)
    assert replay.prev_close["BTC-USD"] == pytest.approx(expected)


# ───────── 一组的数据源挂住：只放弃这一组（2026-12-17） ─────────


class HangingPrices(FlakyPrices):
    """hang 打开时，取含 MU 的分钟线永远不返回（模拟夜盘 Hyperliquid 连不上、每个请求都等满超时）；boom 打开时数据源自己抛 TimeoutError。"""

    def __init__(self, bars, daily=None):
        super().__init__(bars, daily)
        self.hang = False
        self.boom = False

    async def intraday_bars(self, symbols, start, end=None, *, prepost=False):
        if "MU" in symbols and self.hang:
            await asyncio.Event().wait()
        if "MU" in symbols and self.boom:
            raise TimeoutError("数据源自己的超时")
        return await super().intraday_bars(symbols, start, end, prepost=prepost)


async def test_hanging_group_is_dropped_and_other_markets_still_alert(settings, calendar, monkeypatch):
    """us 组取数挂住：原来整轮检测等到 App.job_timeout（4 分钟）被放弃，排在后面的 cme 组（首尔、东京、沪深同理）一起没检测；
    现在 us 组到了自己的限时就放弃，cme 组照常推送；超时的组下一次排到最后，恢复后回到原来的位置。"""
    import tickersentinel.jobs.monitor as monitor_mod

    monkeypatch.setattr(monitor_mod, "GROUP_TIMEOUT", 0.2)
    monkeypatch.setattr(monitor_mod, "GROUP_PREPARE_TIMEOUT", 0.2)
    day = date(2026, 10, 9)
    segs = us_segments(calendar, day)
    mu, mu_d = make_bars(segs)
    soxx, soxx_d = make_bars(segs, price=250, seed=4)
    cme = CmeClock()
    target = cme.segment_for(day)
    csegs = [*cme.previous(target, 6), target]
    gold, _ = make_bars(csegs, price=4000, sigma=0.0001, seed=5)
    silver, _ = make_bars(csegs, price=50, sigma=0.0001, seed=6, shocks={(("cme", day), 900): 0.05})  # 美东 09:00 涨 5%
    prices = HangingPrices({"MU": mu, "SOXX": soxx, "GC=F": gold, "SI=F": silver}, {"MU": mu_d, "SOXX": soxx_d})
    settings.universe.watchlist += [Instrument(symbol="GC=F", name="黄金", asset_class="future"),
                                    Instrument(symbol="SI=F", name="白银", asset_class="future",
                                               alert=AlertRules(day_pct=[1.5, 2.5]))]
    mon, _, notifier = monitor_for(settings, calendar, prices, symbols=("MU", "GC=F", "SI=F"))
    assert [g.key for g in mon.groups] == ["us", "cme"]
    order: list[str] = []
    run_group = mon._run_group

    async def record(group, now, gen, out):
        order.append(group.key)
        return await run_group(group, now, gen, out)

    monkeypatch.setattr(mon, "_run_group", record)
    prices.hang = True
    with pytest.raises(TimeoutError, match="us 组检测超过"):  # 还是算这一次检测失败（App 记失败次数、连续失败时提醒）
        await mon.tick(now=et(day, 10, 0))
    assert order == ["us", "cme"] and mon._slow == {"us"}
    assert [m.title for _, m in notifier.sent] == ["🔺 SI=F【期货】 60分钟急涨 5.1 个点"]  # cme 组照常检测、推送
    order.clear()
    with pytest.raises(TimeoutError):
        await mon.tick(now=et(day, 10, 1))
    assert order == ["cme", "us"]  # 上一次超时的组排到最后
    order.clear()
    prices.hang = False
    await mon.tick(now=et(day, 10, 2))
    assert order == ["cme", "us"] and mon._slow == set() and "us" in mon.ctx
    order.clear()
    await mon.tick(now=et(day, 10, 3))
    assert order == ["us", "cme"]
    # 数据源自己抛的 TimeoutError 不是这一组的限时到了：按一般的失败，不排到最后
    order.clear()
    prices.boom = True
    with pytest.raises(TimeoutError, match="数据源自己的超时"):
        await mon.tick(now=et(day, 10, 4))
    assert mon._slow == set()


async def test_group_budget_is_wider_when_the_baseline_must_be_estimated(settings, calendar):
    import tickersentinel.jobs.monitor as monitor_mod

    day = date(2026, 10, 9)
    segs = us_segments(calendar, day)
    mu, mu_d = make_bars(segs)
    soxx, soxx_d = make_bars(segs, price=250, seed=4)
    mon, _, _ = monitor_for(settings, calendar, SegPrices({"MU": mu, "SOXX": soxx}, {"MU": mu_d, "SOXX": soxx_d}))
    us = mon.groups[0]
    assert mon._group_budget(us, et(day, 10, 0)) == monitor_mod.GROUP_PREPARE_TIMEOUT  # 还没有这一段的上下文：要估基线
    await mon.tick(now=et(day, 10, 0))
    assert mon._group_budget(us, et(day, 10, 1)) == monitor_mod.GROUP_TIMEOUT  # 段内：只检测
    assert mon._group_budget(us, et(day, 16, 5)) == monitor_mod.GROUP_PREPARE_TIMEOUT  # 换到盘后段：重新估
