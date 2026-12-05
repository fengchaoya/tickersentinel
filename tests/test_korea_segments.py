"""首尔的盘前盘后段（NXT，hours: extended）：切段、参照价、和下一个交易日共用 key（冷却、全天档位连续）、文案。全部离线。"""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from tickersentinel.config import AlertRules, Instrument
from tickersentinel.detect.clock import ExchangeClock, build_clock
from tickersentinel.jobs.monitor import build_groups
from tickersentinel.jobs.replay import run_replay
from tickersentinel.timeutil import UTC

from test_segments import SegPrices, make_bars, monitor_for

KST = ZoneInfo("Asia/Seoul")
FRI, MON = date(2026, 11, 6), date(2026, 11, 9)


def kst(d: date, hh: int, mm: int = 0) -> datetime:
    return datetime.combine(d, time(hh, mm), tzinfo=KST).astimezone(UTC)


def test_extended_segments_keys_and_refs():
    clock = ExchangeClock("XKRX", extended=True)
    pre, reg, post = clock.segments_on(FRI)
    assert (pre.kind, pre.open, pre.close) == ("pre", kst(FRI, 8), kst(FRI, 8, 50))
    assert (reg.kind, reg.open, reg.close) == ("exchange", kst(FRI, 9), kst(FRI, 15, 30))
    assert (post.kind, post.open, post.close) == ("post", kst(FRI, 15, 30), kst(FRI, 20))
    prev_close = kst(date(2026, 11, 5), 15, 30)
    assert pre.ref_at == reg.ref_at == prev_close  # 盘前、正规时段：前一交易日收盘
    assert post.ref_at == kst(FRI, 15, 30)  # 盘后：当天收盘
    assert pre.key == reg.key == "XKRX:2026-11-06"
    assert post.key == "XKRX:2026-11-09"  # 周五盘后 = 下周一的 key（同一个参照价）
    assert pre.label == "盘前" and post.label == "盘后"
    assert clock.segment_at(kst(FRI, 8, 10)) == pre
    assert clock.segment_at(kst(FRI, 8, 55)) is None  # 08:50–09:00 没有段
    assert clock.segment_at(kst(FRI, 19, 59)) == post
    assert clock.segment_at(kst(FRI, 20, 1)) is None
    assert clock.segment_at(kst(date(2026, 11, 7), 10)) is None  # 周六
    mon_reg = clock.segment_at(kst(MON, 10))
    assert [g.kind for g in clock.same_key_before(mon_reg)] == ["post", "pre"]
    assert [g.day for g in clock.same_key_before(mon_reg)] == [FRI, MON]
    assert [g.kind for g in clock.previous(post, 3)] == ["post"] * 3
    assert len(clock.previous(reg, 5)) == 5 and all(g.kind == "exchange" for g in clock.previous(reg, 5))
    done = clock.completed(kst(MON, 9, 30), 2)
    assert [(g.day, g.kind) for g in done] == [(date(2026, 11, 5), "pre"), (date(2026, 11, 5), "exchange"),
                                               (date(2026, 11, 5), "post"), (FRI, "pre"), (FRI, "exchange"),
                                               (FRI, "post"), (MON, "pre")][-len(done):]


def test_regular_clock_unchanged():
    plain = ExchangeClock("XKRX")
    assert [g.kind for g in plain.segments_on(FRI)] == ["exchange"]
    assert plain.segment_at(kst(FRI, 8, 10)) is None and plain.same_key_before(plain.segments_on(FRI)[0]) == []
    assert isinstance(build_clock("XKRX", None), ExchangeClock) and not build_clock("XKRX", None).extended
    assert not ExchangeClock("XTKS", extended=True).extended  # 东京没有盘前盘后的数据源，照常只切正规时段


def korea_holding(settings, hours="extended"):
    """测试里把 000660.KS 当作持仓（作者 2026-11-07 的配置），SKHY 只盯盘。"""
    u = settings.universe
    u.watchlist = [i for i in u.watchlist if i.symbol not in ("SKHY", "000660.KS")]
    u.watchlist.append(Instrument(symbol="000660.KS", name="SK海力士", asset_class="foreign_equity", themes=["memory"],
                                  alert=AlertRules(hours=hours), queries={"en": ["SK hynix"], "ko": ["SK하이닉스"]}))
    u.watchlist.append(Instrument(symbol="SKHY", name="SK海力士 ADR", holding=False, themes=["memory"],
                                  related_to=["000660.KS"], underlying="000660.KS", adr_ratio=10, fx_symbol="KRW=X"))
    return settings


def test_build_groups_extended_for_seoul(settings, calendar):
    korea_holding(settings)
    g = next(g for g in build_groups(settings, calendar) if g.key == "XKRX")
    assert g.prepost and g.hours["000660.KS"] == "extended" and g.clock.extended
    assert g.hours.get("005930.KS", "regular") == "regular"
    pre = g.clock.segment_at(kst(FRI, 8, 10))
    assert g.active(pre) == ["000660.KS"]  # 三星（夜间信号，regular）盘前盘后不检测
    # 不写 hours：和以前一样只有正规时段
    korea_holding(settings, hours=None)
    g = next(g for g in build_groups(settings, calendar) if g.key == "XKRX")
    assert not g.prepost and not g.clock.extended


def seoul_market(n_prior=6, day=FRI, shocks=None, price=1_200_000.0):
    clock = ExchangeClock("XKRX", extended=True)
    days = [*clock.calendar.sessions_before(day, n_prior), clock.calendar.session(day),
            clock.calendar.next_session(day + timedelta(days=1))]
    segs = [g for s in days for g in clock.segments_on(s.day)]
    bars, _ = make_bars(segs, price=price, sigma=0.0005, shocks=shocks)
    closes = {pd.Timestamp(g.day): float(bars[bars.index < g.close]["close"].iloc[-1]) for g in segs if g.kind == "exchange"}
    daily = pd.DataFrame({"close": list(closes.values())}, index=pd.DatetimeIndex(list(closes)))
    return clock, segs, bars, daily


async def test_post_drop_against_today_close_then_no_repeat_next_premarket(settings, calendar):
    korea_holding(settings)
    clock, segs, bars, daily = seoul_market(shocks={(("post", FRI), 60): -0.07})
    # 周一盘前 / 正规时段的日线还没有：只留到周五
    daily = daily[daily.index <= pd.Timestamp(FRI)]
    mon, storage, notifier = monitor_for(settings, calendar, SegPrices({"000660.KS": bars}, {"000660.KS": daily}),
                                         symbols=("000660.KS", "SKHY"))
    korea_holding(settings)  # monitor_for 的 isolate 会清掉主题的同业：再写一次持仓
    mon.reload()
    alerts = await mon.tick(now=kst(FRI, 16, 40))
    assert [(a.symbol, a.segment) for a in alerts] == [("000660.KS", "post")]
    a = alerts[0]
    assert a.prev_close == pytest.approx(float(daily["close"].iloc[-1]))  # 参照 = 当天官方收盘
    assert a.ref_label == "较今日收盘"
    msg = notifier.sent[0][1]
    assert "【盘后】" in msg.title and "₩" in msg.body
    assert storage.alerts_for_day("XKRX:2026-11-09")  # 周五盘后记在下周一的 key
    # 周一盘前还在 -7% 附近：同一个参照价、同一个 key，推过的全天 5% 不再推
    assert not [t for a in await mon.tick(now=kst(MON, 8, 30)) for t in a.triggers if t.rule == "day"]


async def test_premarket_gap_alert_and_open_carry(settings, calendar):
    korea_holding(settings)
    clock, segs, bars, daily = seoul_market(day=FRI, shocks={(("pre", MON), 20): 0.065})
    mon, storage, notifier = monitor_for(settings, calendar, SegPrices({"000660.KS": bars}, {"000660.KS": daily}),
                                         symbols=("000660.KS",))
    korea_holding(settings)
    mon.reload()
    alerts = await mon.tick(now=kst(MON, 8, 30))
    assert alerts and alerts[0].segment == "pre"
    assert ("day", 5.0) in {(t.rule, t.level_pct) for t in alerts[0].triggers}
    assert "【盘前】" in notifier.sent[0][1].title and "较昨收" in notifier.sent[0][1].body
    assert not [t for a in await mon.tick(now=kst(MON, 9, 20)) for t in a.triggers if t.rule == "day"]


async def test_replay_includes_seoul_pre_post(settings, calendar):
    korea_holding(settings)
    clock, segs, bars, daily = seoul_market()
    kinds = {g.kind for g in clock.completed(kst(MON, 21), 2)}
    assert kinds == {"pre", "exchange", "post"}
    mon, _, _ = monitor_for(settings, calendar, SegPrices({"000660.KS": bars}, {"000660.KS": daily}),
                            symbols=("000660.KS",))
    korea_holding(settings)
    res = await run_replay(settings, calendar, mon.prices, days=2, symbols=["000660.KS"], now=kst(MON, 21))
    assert {g.kind for g in res.segments if g.key.startswith("XKRX")} == {"pre", "exchange", "post"}


async def test_regular_only_seoul_asset_does_not_carry_extended_extremes(settings, calendar):
    """三星（夜间信号，只盯正规时段）和盘前盘后都盯的持仓同组：盘前的冲高不算进三星的全天累计。"""
    korea_holding(settings)
    clock, segs, bars, daily = seoul_market(day=FRI, shocks={(("pre", MON), 20): 0.08, (("pre", MON), 40): -0.08})
    sam = bars.copy()
    mon, _, _ = monitor_for(settings, calendar, SegPrices({"000660.KS": bars, "005930.KS": sam},
                                                          {"000660.KS": daily, "005930.KS": daily}),
                            symbols=("000660.KS", "005930.KS"))
    korea_holding(settings)
    mon.reload()
    group = next(g for g in mon.groups if g.key == "XKRX")
    assert set(group.symbols) == {"000660.KS", "005930.KS"}
    alerts = await mon.tick(now=kst(MON, 9, 20))
    assert not [a for a in alerts if a.symbol == "005930.KS" and a.headline.anchor_kind == "pre"]
    ctx = mon.ctx["XKRX"]
    assert "005930.KS" not in ctx.carry and "000660.KS" in ctx.carry
