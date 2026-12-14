"""首尔收盘前后（审查修复 2026-11-07）：盘后段开头没有 K 线不算检测失败、盘后参照价用收盘竞价那根（Naver KRX）、
收盘竞价那根在实盘里也检测一次（和回放一致）。全部离线。"""

from datetime import timedelta

import pandas as pd
import pytest

from tickersentinel.sources.base import NoDataError

from test_korea_segments import FRI, korea_holding, kst, seoul_market
from test_segments import SegPrices, monitor_for

SYM = "000660.KS"


class SeoulPrices(SegPrices):
    """带 venue 列（正规时段 krx、其余 nxt），收盘竞价那根（15:29）可以先藏起来；盘后段开头可以一根都不给。"""

    def __init__(self, bars, daily, *, hide_auction_until=None, empty_post_until=None):
        super().__init__(bars, daily)
        self.hide = hide_auction_until  # 竞价那根在 now 到这个时刻之前不出现
        self.empty_post_until = empty_post_until
        self.now = None
        self.daily_calls = 0

    async def intraday_bars(self, symbols, start, end=None, *, prepost=False):
        out = await super().intraday_bars(symbols, start, end, prepost=prepost)
        if self.empty_post_until is not None and end is None and start == kst(FRI, 15, 30) \
                and self.now < self.empty_post_until:
            raise NoDataError("[naver] 盘后还没有成交")
        if self.hide is not None and self.now < self.hide:
            out = {s: df[df.index != kst(FRI, 15, 29)] for s, df in out.items()}
        return out

    async def daily_bars(self, symbols, lookback_days):
        self.daily_calls += 1
        return await super().daily_bars(symbols, lookback_days)


def market(shocks=None):
    clock, segs, bars, daily = seoul_market(shocks=shocks)
    reg = [g for g in segs if g.kind == "exchange"]
    bars["venue"] = "nxt"
    for g in reg:
        bars.loc[(bars.index >= g.open) & (bars.index < g.close), "venue"] = "krx"
    official = float(bars.loc[kst(FRI, 15, 29), "close"])
    return bars, daily, official


def setup(settings, calendar, prices, *, naver=True, hours="extended"):
    korea_holding(settings, hours=hours)
    mon, storage, notifier = monitor_for(settings, calendar, prices, symbols=(SYM,))
    korea_holding(settings, hours=hours)
    settings.sources.prices.korea = "naver" if naver else "yfinance"
    mon.reload()
    return mon, storage, notifier


async def tick(mon, prices, t):
    prices.now = t
    return await mon.tick(now=t)


@pytest.mark.parametrize("naver", [True, False])
async def test_empty_post_start_is_not_a_failure(settings, calendar, naver):
    """盘后 15:30 开始、NXT 15:40 才有成交：段开头 NO_BARS_GRACE 内没有 K 线不算失败；过了还没有照常报错。
    走 yfinance 时宽限另加 Yahoo 的行情延迟（jobs/monitor.no_bars_grace）。"""
    bars, daily, _ = market()
    prices = SeoulPrices({SYM: bars}, {SYM: daily}, empty_post_until=kst(FRI, 23))
    mon, _, _ = setup(settings, calendar, prices, naver=naver)
    assert await tick(mon, prices, kst(FRI, 15, 35)) == []
    assert mon.ctx["XKRX"].session.kind == "post"  # 基线照常估好了，不用再估
    if not naver:
        assert await tick(mon, prices, kst(FRI, 15, 50)) == []
    with pytest.raises(NoDataError):
        await tick(mon, prices, kst(FRI, 15, 50) if naver else kst(FRI, 16, 10))


async def test_post_reference_waits_for_closing_auction(settings, calendar):
    """首尔盘后的参照价：Yahoo 日线当天那一行（这时还是延迟的盘中价）先顶着，竞价那根出来就换成官方收盘。"""
    bars, daily, official = market()
    daily.loc[pd.Timestamp(FRI), "close"] = official * 1.01  # 15:30 时 Yahoo 那一行还不是收盘价
    prices = SeoulPrices({SYM: bars}, {SYM: daily}, hide_auction_until=kst(FRI, 15, 31))
    mon, _, _ = setup(settings, calendar, prices)
    await tick(mon, prices, kst(FRI, 15, 30) + timedelta(seconds=20))
    ctx = mon.ctx["XKRX"]
    assert ctx.prev_close[SYM] == pytest.approx(official * 1.01) and ctx.provisional == {SYM}
    await tick(mon, prices, kst(FRI, 15, 31) + timedelta(seconds=20))
    assert mon.ctx["XKRX"] is ctx and ctx.prev_close[SYM] == pytest.approx(official) and not ctx.provisional


async def test_post_reference_auction_already_there(settings, calendar):
    bars, daily, official = market()
    daily.loc[pd.Timestamp(FRI), "close"] = official * 1.01
    prices = SeoulPrices({SYM: bars}, {SYM: daily})
    mon, _, _ = setup(settings, calendar, prices)
    await tick(mon, prices, kst(FRI, 15, 31))
    ctx = mon.ctx["XKRX"]
    assert ctx.prev_close[SYM] == pytest.approx(official) and not ctx.provisional


async def test_post_reference_falls_back_to_refetched_daily(settings, calendar):
    """竞价那根一直没出来（Naver 坏了、退回 yfinance）：等 POST_REF_WAIT 后重取一次日线（那时已是官方收盘）。"""
    bars, daily, official = market()
    late = daily.copy()
    daily.loc[pd.Timestamp(FRI), "close"] = official * 1.01
    prices = SeoulPrices({SYM: bars}, {SYM: daily}, hide_auction_until=kst(FRI, 23))
    mon, _, _ = setup(settings, calendar, prices)
    await tick(mon, prices, kst(FRI, 15, 31))
    ctx = mon.ctx["XKRX"]
    assert ctx.provisional == {SYM}
    prices.daily = {SYM: late}  # Yahoo 补上了官方收盘
    await tick(mon, prices, kst(FRI, 16, 5))
    assert ctx.prev_close[SYM] == pytest.approx(official) and not ctx.provisional
    n = prices.daily_calls
    await tick(mon, prices, kst(FRI, 16, 6))
    assert prices.daily_calls == n  # 只重取一次


async def test_post_reference_unchanged_without_naver(settings, calendar):
    """行情源不是 Naver（korea: yfinance，旧配置）：和以前一样直接用日线当天那一行，不等、不重取。"""
    bars, daily, official = market()
    daily.loc[pd.Timestamp(FRI), "close"] = official * 1.01
    prices = SeoulPrices({SYM: bars}, {SYM: daily})
    mon, _, _ = setup(settings, calendar, prices, naver=False)
    await tick(mon, prices, kst(FRI, 15, 31))
    ctx = mon.ctx["XKRX"]
    assert ctx.prev_close[SYM] == pytest.approx(official * 1.01) and not ctx.provisional


@pytest.mark.parametrize("hours", ["extended", None])
async def test_closing_auction_bar_is_checked_live(settings, calendar, hours):
    """收盘竞价跌 6%：15:29 那次检测时竞价还没出结果；收盘后竞价那根出来了，按收盘时刻对正规时段再检测一次，
    冷却用正规时段的 key（盘后段另算），只做一次。只盯正规时段（hours 不写）时收盘后没有段，也照样补这一次。"""
    n = 390  # 09:00–15:29
    bars, daily, _ = market(shocks={(("exchange", FRI), n - 1): -0.06})
    prices = SeoulPrices({SYM: bars}, {SYM: daily}, hide_auction_until=kst(FRI, 15, 31))
    mon, storage, notifier = setup(settings, calendar, prices, hours=hours)
    assert await tick(mon, prices, kst(FRI, 15, 29) + timedelta(seconds=30)) == []
    first = await tick(mon, prices, kst(FRI, 15, 30) + timedelta(seconds=20))
    assert not [a for a in first if a.segment == "exchange"]  # 竞价结果还没出来
    alerts = await tick(mon, prices, kst(FRI, 15, 31) + timedelta(seconds=20))
    reg = [a for a in alerts if a.segment == "exchange"]
    assert len(reg) == 1 and reg[0].symbol == SYM and reg[0].direction < 0
    assert any(a.symbol == SYM and a.segment == "exchange" for a in storage.alerts_for_day("XKRX:2026-11-06"))
    again = await tick(mon, prices, kst(FRI, 15, 32) + timedelta(seconds=20))
    assert not [a for a in again if a.segment == "exchange"]


async def test_tail_pass_without_naver(settings, calendar):
    """korea: yfinance：没有“等竞价那根”的特殊处理，走通用的段尾补检——收盘后最后一根 K 线出来了照样检测一次
    （和回放一致；原来收盘后就不再看），K 线齐了就不再取数。"""
    bars, daily, _ = market(shocks={(("exchange", FRI), 389): -0.06})
    prices = SeoulPrices({SYM: bars}, {SYM: daily}, hide_auction_until=kst(FRI, 15, 31))
    mon, storage, _ = setup(settings, calendar, prices, naver=False, hours=None)
    await tick(mon, prices, kst(FRI, 15, 29) + timedelta(seconds=30))
    alerts = await tick(mon, prices, kst(FRI, 15, 31) + timedelta(seconds=20))
    assert [(a.symbol, a.segment, a.direction) for a in alerts] == [(SYM, "exchange", -1)]
    assert storage.alerts_for_day("XKRX:2026-11-06")
    calls = len(prices.calls)
    # 齐了以后再取一次、按收完的值再检一次（最后一根刚出来时可能还在形成，2026-12-05）：冷却去重，不重推
    assert await tick(mon, prices, kst(FRI, 15, 32) + timedelta(seconds=20)) == []
    assert len(prices.calls) == calls + 1
    assert await tick(mon, prices, kst(FRI, 15, 33) + timedelta(seconds=20)) == []
    assert len(prices.calls) == calls + 1  # 之后不再取


@pytest.mark.parametrize("gap", [True, False], ids=["asleep-before-close", "awake"])
async def test_auction_bar_is_evaluated_even_if_the_first_pass_alerted(settings, calendar, gap):
    """收盘竞价那一次是这一段最后一次评估（_evaluate 的 final）：第一遍（竞价之前、已收完的 K 线）推了的标的，第二遍照样带上竞价那根看。
    原来（2026-12-05 审查）：15:14 急跌 -5.5%、竞价再跌 -4%（收盘 -10%），检测在 15:05 之后停了（合盖睡眠）、15:31 才恢复时，
    第一遍推了 15:28 的全天 5% 档，第二遍跳过它，全天 8% 档（收盘才越过）就再也没推。"""
    bars, daily, _ = market(shocks={(("exchange", FRI), 374): -0.055, (("exchange", FRI), 389): -0.04})
    prices = SeoulPrices({SYM: bars}, {SYM: daily}, hide_auction_until=kst(FRI, 15, 31))
    mon, storage, _ = setup(settings, calendar, prices, hours=None)
    await tick(mon, prices, kst(FRI, 15, 5) + timedelta(seconds=20))
    if not gap:
        t = kst(FRI, 15, 6)
        while t < kst(FRI, 15, 30):
            await tick(mon, prices, t + timedelta(seconds=20))
            t += timedelta(minutes=1)
    await tick(mon, prices, kst(FRI, 15, 31) + timedelta(seconds=20))
    await tick(mon, prices, kst(FRI, 15, 32) + timedelta(seconds=20))
    rows = storage.alerts_for_day("XKRX:2026-11-06")
    assert 8 in {t.level_pct for a in rows for t in a.triggers if t.rule == "day"}
