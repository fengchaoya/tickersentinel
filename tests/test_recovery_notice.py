"""推过“出错”提醒的故障恢复后，跟一条“已恢复”挂在那条提醒下面（盘中检测、分钟线采集、配置读不通、飞书同步）。"""

from __future__ import annotations

from datetime import timedelta

from tickersentinel.sources.base import NoDataError


def _sent(app):
    return [m for _, m in app.notifier.sent]


async def test_monitor_recovery_follows_the_error_as_a_reply(settings):
    from tickersentinel.app import App

    app = App(settings, dry_run=True)
    try:
        mids = iter(["om_err", "om_ok"])
        inner = app.notifier.send

        async def send(msg):  # 像飞书那样返回消息 ID
            await inner(msg)
            return next(mids)

        app.notifier.send = send

        async def boom():
            raise NoDataError("首尔行情没有数据（000660.KS）")

        async def ok():
            return 0

        app.monitor.tick = boom
        for _ in range(app.TICK_FAILURE_ALERT + 1):
            await app.monitor_tick()
        app._tick_fail_since -= timedelta(minutes=6)  # 假装已经坏了 6 分钟
        app._incidents["monitor"].since = app._tick_fail_since
        app.monitor.tick = ok
        await app.monitor_tick()
        await app.monitor_tick()  # 再成功一次：不会再推第二条“已恢复”
        err, rec = _sent(app)
        assert err.kind == "error" and "连续失败 5 次" in err.body and "已恢复" in err.body
        assert rec.title == "✅ tickersentinel 已恢复" and rec.reply_to == "om_err"
        assert "盘中检测恢复正常" in rec.body and "中断约 6 分钟" in rec.body and "连续失败 6 次" in rec.body
        assert not app._incidents and app._tick_failures == 0 and app._tick_fail_since is None
    finally:
        await app.aclose()


async def test_short_failure_streak_without_an_error_sends_nothing(settings):
    from tickersentinel.app import App

    app = App(settings, dry_run=True)
    try:
        async def boom():
            raise NoDataError("没有数据")

        async def ok():
            return 0

        app.monitor.tick = boom
        for _ in range(app.TICK_FAILURE_ALERT - 1):  # 没到提醒的门槛
            await app.monitor_tick()
        app.monitor.tick = ok
        await app.monitor_tick()
        assert _sent(app) == [] and not app._incidents
    finally:
        await app.aclose()


async def test_collect_recovery_after_alert(settings):
    from tickersentinel.app import App
    from tickersentinel.sources.base import SourceError
    from tickersentinel.timeutil import utcnow

    settings.bars.alert_after_failures = 2
    app = App(settings, dry_run=True)
    try:
        if app.collector is None:  # 预览模式不采集：借一个假的采集器
            from types import SimpleNamespace

            from tickersentinel.jobs.collect import CollectStatus

            app.collector = SimpleNamespace(status=CollectStatus())

        async def boom():
            raise SourceError("[yfinance] DNSError")

        async def ok():
            app.collector.status.failures = 0
            app.collector.status.last_ok = utcnow()
            return 3

        app.collector.collect = boom
        for _ in range(3):
            await app.collect_bars()
        app.collector.collect = ok
        await app.collect_bars()
        err, rec = _sent(app)
        assert "分钟线采集已连续失败" in err.body
        assert rec.title == "✅ tickersentinel 已恢复" and "分钟线采集恢复正常" in rec.body and "自动补上" in rec.body
    finally:
        if not hasattr(app.collector, "aclose"):
            app.collector = None
        await app.aclose()
