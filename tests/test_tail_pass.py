"""段尾补检与按时间补发（2026-11-21 审查 monitor-6 / monitor-3）：
- 行情延迟 20 分钟、收盘前 12 分钟急跌：段结束后接着看，照样推出来（原来 0 条，回放却算 1 条）；K 线齐了就不再取；
- 推送失败的异动换了段以后照样补发（原来只查当前段的 key）。全部离线。"""

from datetime import date, timedelta

from tickersentinel.config import AlertRules

from test_segments import SegPrices, et, make_bars, monitor_for, us_segments

DAY = date(2026, 10, 9)


class DelayedPrices(SegPrices):
    """只给 now − delay 以前的 K 线（Yahoo 的海外 / 期货分钟线就是这样）。"""

    def __init__(self, bars, daily, delay: timedelta):
        super().__init__(bars, daily)
        self.delay, self.now = delay, None

    async def intraday_bars(self, symbols, start, end=None, *, prepost=False):
        out = await super().intraday_bars(symbols, start, end, prepost=prepost)
        return {s: df[df.index < self.now - self.delay] for s, df in out.items()}


def regular_only(settings):
    settings.universe.classes["us_equity"] = AlertRules(hours="regular")


async def run(settings, calendar, delay_min: int, start=(15, 20), end=(16, 45)):
    segs = us_segments(calendar, DAY)
    mu, mu_d = make_bars(segs, shocks={(("regular", DAY), 378): -0.06})  # 15:48 急跌 6%
    prices = DelayedPrices({"MU": mu}, {"MU": mu_d}, timedelta(minutes=delay_min))
    mon, storage, notifier = monitor_for(settings, calendar, prices)
    regular_only(settings)
    mon.reload()
    fired, t, stop = [], et(DAY, *start), et(DAY, *end)
    calls_at_close = None
    while t <= stop:
        prices.now = t + timedelta(seconds=20)
        fired += await mon.tick(now=prices.now)
        if t == et(DAY, 16, 40):
            calls_at_close = len(prices.calls)
        t += timedelta(minutes=1)
    return fired, prices, calls_at_close, storage


async def test_delayed_feed_tail_is_checked_after_the_close(settings, calendar):
    live, _, _, _ = await run(settings, calendar, 0)
    late, prices, calls, storage = await run(settings, calendar, 20)
    key = lambda a: (a.symbol, a.segment, a.headline.rule, a.direction)  # noqa: E731
    assert [key(a) for a in live] == [("MU", "regular", "rapid", -1)]
    assert [key(a) for a in late] == [key(a) for a in live]  # 原来：延迟 20 分钟时一条都没有
    assert late[0].ts < et(DAY, 16) and storage.alerts_for_day("2026-10-09")  # 记在盘中那一段的 key 下
    assert len(prices.calls) == calls  # K 线齐了（16:20 以后）就不再为这一段取数


async def test_tail_pass_stops_when_the_feed_never_completes(settings, calendar):
    """来源就到这里（Yahoo 首尔止于 14:59 这类）：连续 TAIL_IDLE 没有新 K 线就不再看。"""
    segs = us_segments(calendar, DAY)
    mu, mu_d = make_bars(segs)
    mu = mu[mu.index < et(DAY, 15, 30)]  # 15:30 以后一根都没有
    prices = DelayedPrices({"MU": mu}, {"MU": mu_d}, timedelta(0))
    mon, _, _ = monitor_for(settings, calendar, prices)
    regular_only(settings)
    mon.reload()
    t = et(DAY, 15, 50)
    counts = []
    while t <= et(DAY, 16, 20):
        prices.now = t + timedelta(seconds=20)
        await mon.tick(now=prices.now)
        counts.append(len(prices.calls))
        t += timedelta(minutes=1)
    after = counts[10:]  # 16:00 起
    assert after[-1] - after[0] <= 6  # 收盘后最多看 5、6 次
    assert after[-1] == after[-5]  # 之后不再取


async def test_undelivered_alert_is_resent_after_the_segment_changes(settings, calendar):
    """15:59 那次检测推送失败：16:00 以后已经换段（盘后，或这只股票只盯盘中、没有段），照样补发。"""
    segs = us_segments(calendar, DAY)
    mu, mu_d = make_bars(segs, shocks={(("regular", DAY), 386): -0.06})  # 15:56 急跌
    prices = DelayedPrices({"MU": mu}, {"MU": mu_d}, timedelta(0))
    mon, storage, notifier = monitor_for(settings, calendar, prices)
    regular_only(settings)
    mon.reload()
    real_send = notifier.send

    async def down(msg):
        raise ConnectionError("飞书接口超时")

    notifier.send = down
    fired = []
    for m in (57, 58, 59):
        prices.now = et(DAY, 15, m) + timedelta(seconds=20)
        fired += await mon.tick(now=prices.now)
    assert fired and storage.undelivered_alerts(None, since=et(DAY, 15))
    notifier.send = real_send
    prices.now = et(DAY, 16, 2) + timedelta(seconds=20)
    await mon.tick(now=prices.now)
    assert not storage.undelivered_alerts(None, since=et(DAY, 15))
    assert any("补发" in msg.title for _, msg in notifier.sent)


async def test_tail_alert_resent_although_its_bar_is_older_than_the_window(settings, calendar):
    """行情延迟 20 分钟：段尾补检 16:08 才检出 15:48 的急跌，推送失败、16:20 才恢复：照样补发（补发窗口按检出时刻算，审查 M-1）。"""
    segs = us_segments(calendar, DAY)
    mu, mu_d = make_bars(segs, shocks={(("regular", DAY), 378): -0.06})
    prices = DelayedPrices({"MU": mu}, {"MU": mu_d}, timedelta(minutes=20))
    mon, storage, notifier = monitor_for(settings, calendar, prices)
    regular_only(settings)
    mon.reload()
    real_send = notifier.send

    async def down(msg):
        raise ConnectionError("飞书接口超时")

    fired, t = [], et(DAY, 15, 40)
    while t <= et(DAY, 16, 25):
        notifier.send = down if t < et(DAY, 16, 20) else real_send
        prices.now = t + timedelta(seconds=20)
        fired += await mon.tick(now=prices.now)
        t += timedelta(minutes=1)
    assert fired and fired[0].ts < et(DAY, 15, 50)
    assert not storage.undelivered_alerts(None, since=et(DAY, 15))
    assert any("补发" in msg.title for _, msg in notifier.sent)


async def test_reload_during_the_tail_pass_keeps_the_ended_segment(settings, calendar):
    """段尾补检还没做完时监控范围热更新（飞书 /scope、灵敏度页确认）：那一段照样补检完（审查 M-2）。"""
    segs = us_segments(calendar, DAY)
    mu, mu_d = make_bars(segs, shocks={(("regular", DAY), 378): -0.06})
    prices = DelayedPrices({"MU": mu}, {"MU": mu_d}, timedelta(minutes=20))
    mon, _, _ = monitor_for(settings, calendar, prices)
    regular_only(settings)
    mon.reload()
    fired, t = [], et(DAY, 15, 40)
    while t <= et(DAY, 16, 45):
        prices.now = t + timedelta(seconds=20)
        if t == et(DAY, 16, 5):
            mon.reload()
        fired += await mon.tick(now=prices.now)
        t += timedelta(minutes=1)
    assert [(a.segment, a.headline.rule) for a in fired] == [("regular", "rapid")]
