"""总览页的持仓列表和 24 小时走势（web/overview_holdings.py）：窗口（各个钟、周末、节假日、提前收盘、夏令时、午休）、降采样、
参照价、报价、日线缓存、两个接口的数据。全部离线，直接调函数；页面 HTML 的测试在 tests/test_web_overview.py。"""

import asyncio
import json
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("fastapi")

from tickersentinel.agents.render import render_attribution_fallback  # noqa: E402
from tickersentinel.barstore import BarStore  # noqa: E402
from tickersentinel.config import AlertRules, Instrument  # noqa: E402
from tickersentinel.detect.clock import CmeClock, ExchangeClock, UsEquityClock, UtcClock  # noqa: E402
from tickersentinel.jobs.monitor import MonitorGroup  # noqa: E402
from tickersentinel.market_calendar import CalendarExpired  # noqa: E402
from tickersentinel.models import Alert, NewsItem, Trigger  # noqa: E402
from tickersentinel.sources.base import SourceError  # noqa: E402
from tickersentinel.sources.prices_yfinance import Bars  # noqa: E402
from tickersentinel.storage import Storage  # noqa: E402
from tickersentinel.web import i18n  # noqa: E402
from tickersentinel.web import overview_holdings as oh  # noqa: E402
from tickersentinel.web.alerts_data import parse_fallback  # noqa: E402

from conftest import isolate, utc  # noqa: E402
from web_support import client, make_ctx  # noqa: E402

CT = ZoneInfo("America/Chicago")
ET = ZoneInfo("America/New_York")
KST = ZoneInfo("Asia/Seoul")
JST = ZoneInfo("Asia/Tokyo")


def et(*args) -> datetime:
    return datetime(*args, tzinfo=ET).astimezone(ZoneInfo("UTC"))


def us_group(calendar, hours="24x5") -> MonitorGroup:
    clock = UsEquityClock(calendar, extended=hours != "regular", overnight=hours == "24x5")
    return MonitorGroup("us", clock, ["AAA"], hours={"AAA": hours})


def window(group, now, sym="AAA") -> oh.Window:
    w, _, _ = oh.window_for(group, sym, now)
    assert w is not None
    check(w)
    return w


def check(w: oh.Window) -> None:
    """任何窗口都要满足的：横坐标从 0 连到 total、时间往前走、断开标记和时间上的空隙一致。"""
    assert w.pieces[0].x0 == 0 and w.pieces[-1].x1 == w.total and not w.pieces[0].gap_before
    for a, b in zip(w.pieces, w.pieces[1:]):
        assert a.x1 == b.x0 and a.end <= b.start and b.gap_before == (a.end < b.start)
    for p in w.pieces:
        assert p.seg.open <= p.start < p.end <= p.seg.close


def kinds(w: oh.Window) -> list[str]:
    return [("|" if p.gap_before else "") + p.seg.kind for p in w.pieces]


# ───────── 窗口：美股 24x5 ─────────


@pytest.mark.parametrize("now, want", [
    (et(2026, 10, 14, 11, 0), ["regular", "post", "night", "pre", "regular"]),  # 周三盘中
    (et(2026, 10, 14, 7, 30), ["pre", "regular", "post", "night", "pre"]),  # 盘前
    (et(2026, 10, 14, 17, 15), ["post", "night", "pre", "regular", "post"]),  # 盘后
    (et(2026, 10, 13, 23, 0), ["night", "pre", "regular", "post", "night"]),  # 夜盘（属于下一个交易日）
    (et(2026, 10, 14, 2, 0), ["night", "pre", "regular", "post", "night"]),
])
def test_us_weekday_window_is_the_last_24_hours(calendar, now, want):
    w = window(us_group(calendar), now)
    assert kinds(w) == want and w.total == 1440 and w.live
    assert w.end == now + timedelta(minutes=1) and w.start == w.end - timedelta(hours=24)  # 工作日没有休市：就是墙上的 24 小时


def test_us_monday_morning_skips_the_weekend(calendar):
    now = et(2026, 10, 12, 10, 0)  # 周一 10:00（哥伦布日，股市照开）
    w = window(us_group(calendar), now)
    assert kinds(w) == ["regular", "post", "|night", "pre", "regular"] and w.total == 1440
    assert w.start == et(2026, 10, 9, 10, 1)  # 周五 10:01 起
    assert w.pieces[1].end == et(2026, 10, 9, 20, 0) and w.pieces[2].start == et(2026, 10, 11, 20, 0)
    assert w.x_of(et(2026, 10, 10, 12, 0)) is None  # 周末的时刻不在图上
    assert w.x_of(et(2026, 10, 9, 19, 59)) == w.pieces[2].x0 - 1  # 周五最后一分钟和周日晚第一分钟相邻
    assert w.x_of(et(2026, 10, 11, 20, 0)) == w.pieces[2].x0


def test_us_saturday_stops_at_friday_after_hours(calendar):
    for now in (et(2026, 10, 10, 12, 0), et(2026, 10, 11, 19, 59), et(2026, 10, 9, 20, 0)):
        w = window(us_group(calendar), now)
        assert kinds(w) == ["night", "pre", "regular", "post"] and w.total == 1440 and not w.live
        assert w.start == et(2026, 10, 8, 20, 0) and w.end == et(2026, 10, 9, 20, 0)
        assert [p.x1 for p in w.pieces] == [480, 810, 1200, 1440]
    w = window(us_group(calendar), et(2026, 10, 11, 20, 0))  # 周日 20:00 夜盘一开始就接上
    assert w.live and kinds(w)[-1] == "|night" and w.pieces[-1].x1 - w.pieces[-1].x0 == 1


def test_us_early_close_after_thanksgiving(calendar):
    g = us_group(calendar)
    w = window(g, et(2026, 11, 28, 12, 0))  # 感恩节次日 13:00 收盘，周六看
    assert kinds(w) == ["night", "pre", "regular", "post"] and w.total == 1440
    reg = w.pieces[2]
    assert reg.end == et(2026, 11, 27, 13, 0) and reg.x1 - reg.x0 == 210
    w = window(g, et(2026, 11, 27, 11, 0))  # 那天盘中：跨过整个感恩节
    assert kinds(w) == ["regular", "post", "|night", "pre", "regular"]
    assert w.start == et(2026, 11, 25, 11, 1) and w.pieces[2].start == et(2026, 11, 26, 20, 0)
    assert window(us_group(calendar, "extended"), et(2026, 11, 28, 12, 0)).total == 16 * 60  # 盘后从 13:00 起，总长不变
    assert window(us_group(calendar, "regular"), et(2026, 11, 28, 12, 0)).total == 210


def test_us_holiday_itself(calendar):
    w = window(us_group(calendar), et(2026, 11, 26, 12, 0))  # 感恩节当天
    assert not w.live and w.end == et(2026, 11, 25, 20, 0) and w.total == 1440
    w = window(us_group(calendar), et(2026, 9, 7, 12, 0))  # 劳动节（周一）：停在周五盘后结束
    assert not w.live and w.end == et(2026, 9, 4, 20, 0)


@pytest.mark.parametrize("monday", [date(2026, 11, 2), date(2026, 3, 9)])  # 冬令时、夏令时切换后的周一
def test_us_dst_weeks(calendar, monday):
    now = datetime(monday.year, monday.month, monday.day, 10, 0, tzinfo=ET).astimezone(ZoneInfo("UTC"))
    w = window(us_group(calendar), now)
    assert w.total == 1440 and kinds(w) == ["regular", "post", "|night", "pre", "regular"]
    assert w.pieces[-1].start.astimezone(ET).strftime("%H:%M") == "09:30"
    labels = [t["label"] for t in oh.ticks_payload(w, CT)]
    assert len(labels) == 24 and labels[-1] == "09:00" and len(set(labels)) == 24  # 本地整点照样各一个


def test_us_hours_not_24x5(calendar):
    g = us_group(calendar, "extended")
    w = window(g, et(2026, 10, 14, 11, 0))
    assert kinds(w) == ["regular", "post", "|pre", "regular"] and w.total == 16 * 60 and w.live
    w = window(g, et(2026, 10, 14, 23, 0))  # 它不盯夜盘：停在盘后结束
    assert not w.live and w.end == et(2026, 10, 14, 20, 0) and kinds(w) == ["pre", "regular", "post"]
    g = us_group(calendar, "regular")
    w = window(g, et(2026, 10, 14, 11, 0))
    assert kinds(w) == ["regular", "|regular"] and w.total == 390
    # 同一组里别的股票盯夜盘时，按自己的 hours 算
    mixed = MonitorGroup("us", UsEquityClock(calendar, overnight=True), ["AAA", "BBB"], hours={"AAA": "24x5", "BBB": "extended"})
    assert window(mixed, et(2026, 10, 14, 23, 0)).live and not window(mixed, et(2026, 10, 14, 23, 0), "BBB").live


def test_window_at_segment_edges(calendar):
    g = us_group(calendar)
    w = window(g, et(2026, 10, 14, 9, 30))  # 开盘那一刻
    assert kinds(w)[-1] == "regular" and w.pieces[-1].x0 == 1439
    w = window(g, et(2026, 10, 14, 15, 59) + timedelta(seconds=40))
    assert w.end == et(2026, 10, 14, 16, 0)  # 正在形成的那一分钟算在里面，不越过段尾


# ───────── 窗口：其他的钟 ─────────


def test_seoul_extended_window():
    g = MonitorGroup("XKRX", ExchangeClock("XKRX", extended=True), ["AAA"], hours={"AAA": "extended"})
    now = datetime(2026, 10, 14, 11, 0, tzinfo=KST)
    w = window(g, now.astimezone(ZoneInfo("UTC")))
    assert w.total == 50 + 390 + 270 and kinds(w) == ["exchange", "post", "|pre", "|exchange"]  # 08:50–09:00 也断开
    w = window(g, datetime(2026, 10, 17, 11, 0, tzinfo=KST).astimezone(ZoneInfo("UTC")))  # 周六
    assert not w.live and kinds(w) == ["pre", "|exchange", "post"] and w.total == 710
    assert w.end == datetime(2026, 10, 16, 20, 0, tzinfo=KST)
    plain = MonitorGroup("XKRX", ExchangeClock("XKRX", extended=True), ["AAA"], hours={"AAA": "regular"})
    assert window(plain, now.astimezone(ZoneInfo("UTC"))).total == 390


def test_tokyo_lunch_break_is_cut_out():
    g = MonitorGroup("XTKS", ExchangeClock("XTKS"), ["AAA"])

    def at(h, m=0, d=14):
        return datetime(2026, 10, d, h, m, tzinfo=JST).astimezone(ZoneInfo("UTC"))

    w = window(g, at(20))  # 收盘后
    assert w.total == 330 and kinds(w) == ["exchange", "|exchange"]  # 09:00–11:30、12:30–15:30
    assert w.pieces[0].x1 == 150 and w.x_of(at(12)) is None and w.x_of(at(12, 30)) == 150
    segs = oh.segments_payload(w)
    assert [s["label"] for s in segs] == ["盘中", "盘中"] and all(s["regular"] for s in segs) and segs[1]["gap_before"]
    w = window(g, at(12))  # 午休中：停在上午收市，前面补上前一天的
    assert w.live and w.end == at(11, 30) and w.total == 330
    w = window(g, at(13))
    assert w.end == at(13, 1) and w.x_of(at(11, 29)) == w.x_of(at(12, 30)) - 1


def test_cme_daily_halt_and_weekend():
    g = MonitorGroup("cme", CmeClock(), ["GC=F"])
    w = window(g, et(2026, 10, 14, 11, 0), "GC=F")
    assert w.total == 23 * 60 and kinds(w) == ["cme", "|cme"]  # 每天 17:00–18:00 停一小时
    assert w.pieces[0].end == et(2026, 10, 13, 17, 0) and w.pieces[1].start == et(2026, 10, 13, 18, 0)
    w = window(g, et(2026, 10, 14, 17, 30), "GC=F")  # 停着的那一小时
    assert not w.live and w.end == et(2026, 10, 14, 17, 0) and len(w.pieces) == 1
    w = window(g, et(2026, 10, 12, 8, 0), "GC=F")  # 周一早上：接着周五的
    assert w.pieces[0].end == et(2026, 10, 9, 17, 0) and w.pieces[1].start == et(2026, 10, 11, 18, 0)


def test_crypto_is_24x7_and_segments_merge():
    g = MonitorGroup("utc", UtcClock(), ["BTC-USD"])
    now = utc(2026, 10, 10, 15, 0)  # 周六
    w = window(g, now, "BTC-USD")
    assert w.live and w.total == 1440 and w.start == now - timedelta(hours=24) + timedelta(minutes=1)
    assert len(w.pieces) == 2 and len(oh.segments_payload(w)) == 1  # 跨 UTC 0 点是两段，图上是一截


def test_x_of_snaps_right_after_a_segment_ends(calendar):
    w = window(us_group(calendar), et(2026, 10, 10, 12, 0))
    assert w.x_of(et(2026, 10, 9, 20, 0)) == 1440 and w.x_of(et(2026, 10, 9, 20, 10)) is None
    assert w.x_of(et(2026, 10, 8, 19, 59)) is None and w.x_of(et(2026, 10, 8, 20, 0)) == 0


def test_expired_calendar_gives_a_reason_not_an_exception(settings, calendar, monkeypatch):
    isolate(settings, ["MU"])

    def boom(*a, **k):
        raise CalendarExpired("XNYS", date(2030, 1, 1), date(2000, 1, 1), date(2029, 12, 31))

    monkeypatch.setattr(UsEquityClock, "segment_at", boom)
    p = oh.make_plans(settings, calendar, ["MU"], utc(2026, 10, 9, 15))[0]
    assert p.window is None and "交易日历" in p.reason


# ───────── 价格序列、降采样 ─────────


def bars(start: datetime, n: int, f=lambda i: 100.0, step=1) -> pd.DataFrame:
    idx = pd.date_range(start, periods=n, freq=f"{step}min", tz="UTC")
    return pd.DataFrame({"close": [float(f(i)) for i in range(n)]}, index=idx)


def test_downsample_keeps_extremes_edges_and_alerts(calendar):
    w = window(us_group(calendar), et(2026, 10, 10, 12, 0))
    rng = np.random.default_rng(1)
    df = bars(w.start, 1440, lambda i: 100 + rng.normal())
    df.iloc[1001, 0], df.iloc[1003, 0] = 130.0, 70.0  # 都在盘中、不在桶尾
    closes = oh.window_closes(df, w)
    mark = df.index[905].to_pydatetime()
    pts = oh.downsample(w, closes, keep=[mark])
    assert 300 < len(pts) <= oh.MAX_POINTS
    xs = [p[0] for p in pts]
    assert xs == sorted(xs) and len(set(xs)) == len(xs)
    assert (1001.0, 130.0) in [p[:2] for p in pts] and (1003.0, 70.0) in [p[:2] for p in pts]
    assert 905.0 in xs and {0.0, 480.0, 810.0, 1200.0, 1439.0} <= set(xs)  # 每一截的第一根、最后一根
    assert {479.0, 809.0, 1199.0} <= set(xs)  # 桶不跨段：每一截的最后一根也在
    few = oh.downsample(w, oh.window_closes(df.iloc[::10], w))
    assert len(few) == 144  # 点不多时原样


def test_gaps_in_the_store_are_not_filled(calendar):
    w = window(us_group(calendar), et(2026, 10, 10, 12, 0))
    df = bars(w.start, 1440)
    df = df[(df.index < w.start + timedelta(hours=14)) | (df.index >= w.start + timedelta(hours=17))]
    xs = [p[0] for p in oh.downsample(w, oh.window_closes(df, w))]
    assert not [x for x in xs if 840 <= x < 1020]
    assert oh.downsample(w, oh.window_closes(None, w)) == [] and oh.spark(w, oh.window_closes(None, w), 100.0) is None


def test_thin_segments_are_despiked_but_regular_hours_are_not(calendar):
    w = window(us_group(calendar), et(2026, 10, 10, 12, 0))
    df = bars(w.start, 1440)
    for i in (100, 600, 1000, 1300):  # 夜盘、盘前、盘中、盘后各一笔错价
        df.iloc[i, 0] = 80.0
    df.iloc[1001, 0] = 0.0  # 坏价
    closes = oh.window_closes(df, w)
    assert [float(s.min()) for s in closes] == [100.0, 100.0, 80.0, 100.0]
    assert len(closes[2]) == 389


def test_spark_is_scaled_into_its_box(calendar):
    w = window(us_group(calendar), et(2026, 10, 10, 12, 0))
    sp = oh.spark(w, oh.window_closes(bars(w.start, 1440, lambda i: 100 - i / 100), w), 102.0)
    xy = [tuple(map(float, p.split(","))) for p in sp["points"].split()]
    assert sp["width"] == 56 and sp["height"] == 30 and len(xy) <= oh.SPARK_POINTS
    assert all(0 <= x <= 56 and 0 <= y <= 30 for x, y in xy)
    assert sp["base_y"] == 1.0 and xy[0][1] < xy[-1][1]  # 昨收在最上面，线往下走


# ───────── 接口数据：合成的一周 ─────────

FRI = date(2026, 10, 9)
SAT_NOW = et(2026, 10, 10, 12, 0)


def daily_frame(**closes: float) -> pd.DataFrame:
    """daily_frame(d8=100.0) → 10-08 收盘 100。"""
    idx = pd.DatetimeIndex([pd.Timestamp(2026, 10, int(k[1:])) for k in closes])
    return pd.DataFrame({"close": list(closes.values())}, index=idx)


class Prices:
    """只有日线的假行情源；记下被叫了几次。"""

    def __init__(self, daily=None, *, exc=None, delay=0.0, failed=None):
        self.daily, self.exc, self.delay, self.failed, self.calls = daily or {}, exc, delay, failed, 0

    async def daily_bars(self, symbols, lookback_days):
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.exc:
            raise self.exc
        return Bars({s: self.daily[s] for s in symbols if s in self.daily}, failed=self.failed)


def week_store(symbols=("MU",)) -> BarStore:
    """10-08 04:00 到 10-09 20:00（美东）每分钟一根：周四盘中 100 → 收盘 99.5（最后一根），盘后 101；周五夜盘 / 盘前 102、
    盘中从 102 一路跌到 95、盘后 96。"""
    st = BarStore(":memory:")
    t0 = et(2026, 10, 8, 4, 0)

    def price(t):
        if t < et(2026, 10, 8, 16, 0):
            return 99.5 if t >= et(2026, 10, 8, 15, 59) else 100.0
        if t < et(2026, 10, 8, 20, 0):
            return 101.0
        if t < et(2026, 10, 9, 9, 30):
            return 102.0
        if t < et(2026, 10, 9, 16, 0):
            return 102.0 - 7.0 * ((t - et(2026, 10, 9, 9, 30)) / timedelta(minutes=389))
        return 96.0

    df = bars(t0, 40 * 60, lambda i: price(t0 + timedelta(minutes=i)))
    for s in symbols:
        st.upsert(s, df, source="alpaca_sip")
    return st


@pytest.fixture
def us24(settings):
    """MU、SNDK 两只持仓，盯夜盘。"""
    isolate(settings, ["MU", "SNDK"])
    settings.universe.classes["us_equity"] = AlertRules(hours="24x5")
    return settings


def mk_alert(symbol, ts, move=-3.2, **kw) -> Alert:
    tr = Trigger(rule="rapid", direction=1 if move > 0 else -1, move_pct=move, window_minutes=30, z=-4.1,
                 anchor_ts=ts - timedelta(minutes=20), anchor_pct=1.0, minutes=20)
    kw = {"segment": "regular", "benchmark_move_pct": -1.0, "beta": 1.2, "abnormal_move_pct": -2.0, **kw}
    return Alert(symbol=symbol, ts=ts, price=97.0, prev_close=100.0, triggers=[tr], window_minutes=20, move_pct=move,
                 volume_ratio=2.0, peers_move_pct={}, benchmark="SOXX", **kw)


async def board(ctx, symbol=None, cache=None):
    return await oh.holdings_board(ctx, cache or oh.DailyCache(), symbol)


async def chart(ctx, symbol, cache=None):
    d = await oh.chart_payload(ctx, cache or oh.DailyCache(), symbol)
    json.dumps(d, allow_nan=False)  # 能直接当 JSON 发
    return d


async def test_saturday_uses_official_closes(us24):
    prices = Prices({"MU": daily_frame(d7=98.0, d8=99.8, d9=95.2)})
    ctx = make_ctx(us24, now=SAT_NOW, bars=week_store(), prices=prices)
    d = await chart(ctx, "MU")
    assert d["available"] and d["total"] == 1440 and not d["live"] and not d["approx"] and d["window_label"] == "最近 24 小时"
    # 大字是最新成交价（周五盘后最后一笔），涨跌较周五收盘；周五收盘和那天的涨跌在小字
    assert d["price_text"] == "$96.00" and d["change_label"] == "盘后" and d["change_text"] == "+0.8%" and d["change_pct"] == 0.84
    assert d["ext"] == {"label": "周五收盘", "day": "周五", "price_text": "$95.20", "change_pct": round((95.2 / 99.8 - 1) * 100, 2),
                        "change_text": "-4.6%", "as_of": None}
    assert [(s["label"], s["x0"], s["x1"], s["regular"]) for s in d["segments"]] == [
        ("夜盘", 0, 480, False), ("盘前", 480, 810, False), ("盘中", 810, 1200, True), ("盘后", 1200, 1440, False)]
    assert d["refs"] == [{"x0": 0, "x1": 1200, "value": 99.8, "label": "昨收"},
                         {"x0": 1200, "x1": 1440, "value": 95.2, "label": "今收"}]
    assert d["points"][0] == [0.0, 102.0, "10-08 19:00"] and d["points"][-1] == [1439.0, 96.0, "10-09 18:59"]
    assert d["ticks"][0] == {"x": 0, "label": "19:00"} and len(d["ticks"]) == 24
    assert (d["prefix"], d["decimals"]) == ("$", 2) and d["alerts"] == []
    hb = await board(ctx)
    assert (hb["title"], hb["date_text"], hb["total_alerts"], hb["selected"]) == ("周五收盘", "10 月 9 日", 0, "MU")
    mu, sndk = hb["rows"]
    assert mu["price_text"] == "$96.00" and mu["change_text"] == "+0.8%" and (mu["tag"], mu["old"]) == ("盘后", False)
    assert mu["ext"]["label"] == "周五收盘" and mu["ext"]["change_text"] == "-4.6%" and not mu["stale"]
    assert mu["spark"]["base_y"] is not None  # 基准线是周五收盘（大字的涨跌也较它）
    assert sndk["price_text"] == "—" and sndk["change_pct"] is None and sndk["spark"] is None and sndk["stale"]  # 库里没有它


@pytest.mark.parametrize("prices", [None, Prices(exc=SourceError("限流")), Prices({})], ids=["没有行情源", "抛错", "没有数据"])
async def test_without_daily_bars_falls_back_to_minute_prices(us24, prices):
    d = await chart(make_ctx(us24, now=SAT_NOW, bars=week_store(), prices=prices), "MU")
    assert d["available"] and d["approx"]
    assert d["ext"]["price_text"] == "$95.00" and [r["value"] for r in d["refs"]] == [99.5, 95.0]  # 收盘前最后一根


async def test_daily_timeout_does_not_block_the_page(us24, monkeypatch):
    monkeypatch.setattr(oh, "DAILY_WAIT", 0.05)
    prices = Prices({"MU": daily_frame(d8=99.8, d9=95.2)}, delay=0.15)
    ctx, cache = make_ctx(us24, now=SAT_NOW, bars=week_store(), prices=prices), oh.DailyCache()
    d = await chart(ctx, "MU", cache)
    assert d["approx"] and d["ext"]["price_text"] == "$95.00"
    await asyncio.sleep(0.2)  # 取数在后台跑完，下一次刷新就用上
    d = await chart(ctx, "MU", cache)
    assert not d["approx"] and d["ext"]["price_text"] == "$95.20" and prices.calls == 1


async def test_intraday_premarket_and_overnight_quotes(us24):
    prices = Prices({"MU": daily_frame(d7=98.0, d8=99.8)})
    store = week_store()
    d = await chart(make_ctx(us24, now=et(2026, 10, 9, 11, 0), bars=store, prices=prices), "MU")  # 盘中
    assert d["live"] and d["change_label"] == "盘中" and d["ext"] is None and d["price_text"] == "$100.38"
    assert d["change_pct"] == round((100.3805 / 99.8 - 1) * 100, 2)
    assert [r["label"] for r in d["refs"]] == ["前收", "昨收"] and d["refs"][0]["value"] == 98.0
    assert d["points"][-1][0] == 1439.0  # 没有泄漏 11:00 以后的 K 线
    d = await chart(make_ctx(us24, now=et(2026, 10, 9, 8, 0), bars=store, prices=prices), "MU")  # 盘前
    assert d["change_label"] == "盘前" and d["change_text"] == "+2.2%" and d["price_text"] != "$99.80"
    assert d["ext"]["label"] == "周四收盘" and d["ext"]["price_text"] == "$99.80" and d["ext"]["change_text"] == "+1.8%"
    hb = await board(make_ctx(us24, now=et(2026, 10, 8, 22, 0), bars=store, prices=prices))  # 夜盘
    assert hb["title"] == "美股夜盘" and hb["date_text"] == "10 月 8 日" and hb["rows"][0]["tag"] == "夜盘"
    assert hb["rows"][0]["ext"]["label"] == "周四收盘"


async def test_just_opened_without_bars_shows_the_previous_close(us24):
    """开盘头几分钟行情还没到：主报价先用昨天的收盘，不写成“数据旧”；一直没有才算。"""
    st = BarStore(":memory:")
    df = week_store().series(["MU"], et(2026, 10, 8, 4, 0), et(2026, 10, 9, 9, 29))["MU"]
    st.upsert("MU", df, source="alpaca_sip")
    prices = Prices({"MU": daily_frame(d7=98.0, d8=99.8)})
    hb = await board(make_ctx(us24, now=et(2026, 10, 9, 9, 32), bars=st, prices=prices))
    r = hb["rows"][0]
    assert hb["title"] == "美股盘中" and r["tag"] == "盘前" and r["ext"]["price_text"] == "$99.80" and not r["stale"]
    r = (await board(make_ctx(us24, now=et(2026, 10, 9, 11, 0), bars=st, prices=prices)))["rows"][0]
    assert r["stale"]


async def test_daily_row_fetched_before_the_close_is_not_the_close(us24):
    """盘中取的日线里，今天那一行是盘中价：官方收盘定下来（收盘后 21 分钟）以前用分钟线收盘那一刻的价，之后重取；重取不到时照旧。"""
    prices = Prices({"MU": daily_frame(d8=99.8, d9=98.7)})
    store, cache = week_store(), oh.DailyCache()
    await chart(make_ctx(us24, now=et(2026, 10, 9, 15, 58), bars=store, prices=prices), "MU", cache)
    d = await chart(make_ctx(us24, now=et(2026, 10, 9, 16, 5), bars=store, prices=prices), "MU", cache)
    assert prices.calls == 1 and d["ext"]["price_text"] == "$95.00" and d["approx"]
    prices.exc = SourceError("限流")
    d = await chart(make_ctx(us24, now=et(2026, 10, 9, 16, 22), bars=store, prices=prices), "MU", cache)
    assert prices.calls == 2 and d["ext"]["price_text"] == "$95.00" and d["approx"]
    assert d["refs"][0]["value"] == 99.8  # 昨收仍用以前取到的
    prices.exc, prices.daily = None, {"MU": daily_frame(d8=99.8, d9=95.2)}
    cache._retry_at = 0.0
    d = await chart(make_ctx(us24, now=et(2026, 10, 9, 16, 25), bars=store, prices=prices), "MU", cache)
    assert d["ext"]["price_text"] == "$95.20" and not d["approx"]


async def test_missing_daily_row_falls_back_for_that_day_only(us24):
    """日线缺了昨天那一行（Yahoo 偶尔收盘为空）：不能拿前天的收盘当昨收。"""
    d = await chart(make_ctx(us24, now=SAT_NOW, bars=week_store(), prices=Prices({"MU": daily_frame(d7=80.0, d9=95.2)})), "MU")
    assert d["refs"][0]["value"] == 99.5 and d["approx"] and d["ext"]["price_text"] == "$95.20"


# ───────── 日线缓存 ─────────


async def test_concurrent_requests_fetch_daily_once(us24):
    prices = Prices({"MU": daily_frame(d8=99.8, d9=95.2)}, delay=0.02)
    ctx, cache = make_ctx(us24, now=SAT_NOW, bars=week_store(), prices=prices), oh.DailyCache()
    hb, a, b = await asyncio.gather(board(ctx, cache=cache), chart(ctx, "MU", cache), chart(ctx, "SNDK", cache))
    assert prices.calls == 1 and hb["rows"][0]["ext"]["price_text"] == a["ext"]["price_text"] == "$95.20" and not b["available"]
    await board(ctx, cache=cache)
    assert prices.calls == 1  # 10 分钟内不再取
    cache._expires = 0.0
    await board(ctx, cache=cache)
    assert prices.calls == 2


async def test_cancelled_request_does_not_cancel_the_shared_fetch():
    prices, cache = Prices({"MU": daily_frame(d9=95.2)}, delay=0.05), oh.DailyCache()
    first = asyncio.create_task(cache.get(prices, ["MU"], SAT_NOW))
    await asyncio.sleep(0.01)
    second = asyncio.create_task(cache.get(prices, ["MU"], SAT_NOW))
    await asyncio.sleep(0.01)
    first.cancel()
    assert "MU" in await second and prices.calls == 1


async def test_failures_are_not_retried_right_away_and_keep_old_data():
    cache = oh.DailyCache()
    bad = Prices(exc=SourceError("x"))
    assert await cache.get(bad, ["MU"], SAT_NOW) == {} and await cache.get(bad, ["MU"], SAT_NOW) == {}
    assert bad.calls == 1
    cache._retry_at = 0.0
    ok = Prices({"MU": daily_frame(d9=95.2)})
    assert "MU" in await cache.get(ok, ["MU"], SAT_NOW)
    cache._expires = 0.0
    assert "MU" in await cache.get(bad, ["MU"], SAT_NOW) and bad.calls == 2  # 再取失败：继续用以前的
    # 部分代码失败：手上有的照给，过一会儿再试
    part, cache = Prices({"MU": daily_frame(d9=95.2)}, failed={"SNDK": "限流"}), oh.DailyCache()
    assert set(await cache.get(part, ["MU", "SNDK"], SAT_NOW)) == {"MU"}
    await cache.get(part, ["MU", "SNDK"], SAT_NOW)
    assert part.calls == 1
    cache._retry_at = 0.0
    await cache.get(part, ["MU", "SNDK"], SAT_NOW)
    assert part.calls == 2
    assert await cache.get(None, ["MU"], SAT_NOW) == {}


# ───────── 异动、归因 ─────────


async def test_alerts_land_on_the_line_with_their_attribution(us24):
    st = Storage(":memory:")
    t1, t2 = et(2026, 10, 9, 10, 33), et(2026, 10, 9, 10, 40)
    a1 = st.record_alert(mk_alert("MU", t1), "2026-10-09")
    st.save_attribution(a1, "**结论**", {"summary": "财报指引低于预期", "driver": "个股", "watch": "看下周电话会",
                                        "causes": [{"cause": "指引保守", "confidence": "高"}, {"cause": ""}]})
    a2 = st.record_alert(mk_alert("MU", t2, move=-4.4), "2026-10-09")
    st.save_attribution(a2, "同一波", {"summary": "同一波行情，原因见那一条", "same_wave_as": a1})
    st.record_alert(mk_alert("MU", et(2026, 10, 8, 15, 0)), "2026-10-08")  # 窗口开始以前
    a3 = st.record_alert(mk_alert("MU", et(2026, 10, 9, 18, 0), move=1.5, segment="post"), "2026-10-12")  # 一直没有归因
    ctx = make_ctx(us24, storage=st, now=SAT_NOW, bars=week_store())
    d = await chart(ctx, "MU")
    one, two, three = d["alerts"]
    assert [a["id"] for a in d["alerts"]] == [a1, a2, a3]
    assert one["x"] == 810 + 63 and one["time"] == "09:33" and one["why"] == "20分钟急跌 3.2 个点"
    assert [one["x"], one["price"]] in [p[:2] for p in d["points"]]  # 圆点贴着线
    assert one["move_text"] == "-3.2 个点" and one["direction"] == -1 and one["url"] == f"/alerts/{a1}"
    assert one["summary"] == "财报指引低于预期" and one["driver"] == "个股" and one["watch"] == "看下周电话会"
    assert one["causes"] == [{"text": "指引保守", "confidence": "高"}] and one["sector_pct"] == -1.2 and one["idio_pct"] == -2.0
    assert not one["follow"] and one["lead_id"] is None and one["state"] == "done" and one["news"] == []
    assert two["follow"] and two["lead_id"] == a1 and two["summary"] == "财报指引低于预期" and two["causes"] == one["causes"]
    assert three["x"] == 1200 + 120 and three["summary"] is None and three["state"] == "missing"  # 太久没回来：不再写“正在找”


async def test_attribution_state_says_why_there_is_no_conclusion(us24):
    st = Storage(":memory:")
    st.record_alert(mk_alert("MU", et(2026, 10, 9, 10, 55)), "2026-10-09")
    ctx = make_ctx(us24, storage=st, now=et(2026, 10, 9, 11, 0), bars=week_store())
    assert (await chart(ctx, "MU"))["alerts"][0]["state"] == "pending"
    us24.attribution.enabled = False  # 关着：不写“正在找”，也不写“没有找到原因”
    assert (await chart(ctx, "MU"))["alerts"][0]["state"] == "off"


@pytest.mark.parametrize("with_news", [True, False])
async def test_fallback_attribution_is_not_a_conclusion(us24, with_news):
    """没用上大模型时存的是“（调用失败，以下为…相关新闻）”：说明不能当结论，拆出板块判断和新闻。"""
    st = Storage(":memory:")
    ts = et(2026, 10, 9, 10, 33)
    a = mk_alert("MU", ts)
    news = [NewsItem("Chipmakers fall [update] on guidance", "https://example.com/a?b=1", ts - timedelta(minutes=5), source="Reuters"),
            NewsItem("<b>韩国公告</b>", "https://example.com/d", ts, source="DART", time_precision="day")]
    aid = st.record_alert(a, "2026-10-09")
    st.save_attribution(aid, render_attribution_fallback(a, news if with_news else [], us24, "大模型调用失败：ReadTimeout"), None)
    one = (await chart(make_ctx(us24, storage=st, now=SAT_NOW, bars=week_store()), "MU"))["alerts"][0]
    assert one["state"] == "fallback" and one["summary"] is None and one["causes"] == []
    assert one["judgment"] and "基于板块拆分" not in one["judgment"]
    assert [n["url"] for n in one["news"]] == ([n.url for n in news] if with_news else [])
    if with_news:
        first, second = one["news"]
        assert first["at"] == "09:28" and "检测前5分钟" in first["when"] and first["title"].startswith("Chipmakers fall")
        assert first["source"] and "分钟" not in second["when"]


def test_model_text_is_not_mistaken_for_a_fallback():
    for text in (None, "", "**财报指引低于预期**\n- 把握高：指引保守", "（存疑）新闻说需求转弱"):
        assert parse_fallback(text) is None


async def test_old_extended_quote_carries_its_time(us24):
    """盘后的行情停在 16:30、之后没有 K 线：次报价要写明是哪一刻的；成交稀（隔 20 分钟一笔）不算旧。"""
    prices = Prices({"MU": daily_frame(d7=98.0, d8=99.8, d9=95.2)})
    full = week_store().series(["MU"], et(2026, 10, 8, 4, 0), et(2026, 10, 9, 20, 0))["MU"]

    async def ext(df, now):  # (走势图旁的说明, 列表里涨跌前的时段 / 时刻)
        st = BarStore(":memory:")
        st.upsert("MU", df, source="alpaca_sip")
        ctx = make_ctx(us24, now=now, bars=st, prices=prices)
        d, row = await chart(ctx, "MU"), (await board(ctx))["rows"][0]
        assert d["ext"] == row["ext"] and d["ext"]["label"] == "周五收盘" and row["old"] == (row["tag"] != "盘后")
        return d["change_label"], row["tag"]

    cut = full[full.index < et(2026, 10, 9, 16, 30)]
    assert await ext(cut, et(2026, 10, 9, 17, 0)) == ("盘后", "盘后")  # 才半小时
    assert await ext(cut, et(2026, 10, 9, 18, 0)) == ("盘后（截至 15:29）", "15:29")  # 读者在芝加哥
    assert await ext(cut, SAT_NOW) == ("盘后（截至 10-09 15:29）", "10-09")
    post = full.index >= et(2026, 10, 9, 16, 0)
    sparse = full[~post | (full.index.minute % 20 == 0)]
    assert await ext(sparse, et(2026, 10, 9, 19, 59)) == ("盘后", "盘后")


async def test_grouping_failure_is_an_error_not_a_quiet_day(us24, monkeypatch):
    """分组整个算不出来（例如交易日历库抛错）：列表写读不到、走势写原因，不能显示成“没有在盯盘”“没有异动”。"""
    def boom(*a, **k):
        raise ValueError("Length of values (3) does not match length of index (2)")

    monkeypatch.setattr(oh, "build_groups", boom)
    ctx = make_ctx(us24, now=SAT_NOW, bars=week_store())
    assert "Length of values" in (await board(ctx))["error"]
    d = await chart(ctx, "MU")
    assert not d["available"] and "交易时段暂时算不出来" in d["reason"]


async def test_follow_loops_and_broken_rows_do_not_crash(us24):
    st = Storage(":memory:")
    t = et(2026, 10, 9, 10, 33)
    ids = [st.record_alert(mk_alert("MU", t + timedelta(minutes=i)), "2026-10-09") for i in range(4)]
    st.save_attribution(ids[0], "x", {"summary": "甲", "same_wave_as": ids[1]})
    st.save_attribution(ids[1], "x", {"summary": "乙", "same_wave_as": ids[0]})
    st.save_attribution(ids[2], "x", {"summary": "丙", "same_wave_as": 9999})
    st._exec("UPDATE alerts SET triggers_json = 'bad' WHERE id = ?", (ids[3],))
    ctx = make_ctx(us24, storage=st, now=SAT_NOW, bars=week_store())
    got = {a["id"]: a for a in (await chart(ctx, "MU"))["alerts"]}
    assert len(got) == 4 and got[ids[2]]["summary"] == "丙" and got[ids[3]]["move_text"] == "-3.2%"


async def test_board_counts_selection_and_others(us24):
    st = Storage(":memory:")
    for m in (0, 30):
        st.record_alert(mk_alert("SNDK", et(2026, 10, 9, 10, m)), "2026-10-09")
    st.record_alert(mk_alert("MU", et(2026, 10, 9, 12, 0)), "2026-10-09")
    st.record_alert(mk_alert("SNDK", et(2026, 10, 8, 12, 0)), "2026-10-08")  # 窗口以前
    st.record_alert(mk_alert("MU", et(2026, 10, 11, 12, 0)), "2026-10-12")  # 将来的
    for i, s in enumerate(["S1", "S2", "S3", "S4", "S5", "S6", "S6"]):
        last = st.record_alert(mk_alert(s, et(2026, 10, 9, 13, i), move=2.0), "2026-10-09")
    basket = st.record_alert(mk_alert("basket:memory", et(2026, 10, 8, 20, 30)), "2026-10-09")
    ctx = make_ctx(us24, storage=st, now=SAT_NOW, bars=week_store())
    hb = await board(ctx)
    assert {r["symbol"]: r["alerts"] for r in hb["rows"]} == {"MU": 1, "SNDK": 2}
    assert hb["selected"] == "SNDK" and (await board(ctx, "MU"))["selected"] == "MU"
    assert (await board(ctx, "NOPE"))["selected"] == "SNDK"
    assert hb["total_alerts"] == 3 + 7 + 1  # 没列出来的也算
    assert [o["symbol"] for o in hb["others"]] == ["S6", "S5", "S4", "S3", "S2"]
    top = hb["others"][0]
    assert top["count"] == 2 and top["last_id"] == last and top["last_at"] == et(2026, 10, 9, 13, 6)
    assert top["direction"] == 1 and "急涨" in top["why"]
    st._exec("DELETE FROM alerts WHERE symbol LIKE 'S_'")
    o = (await board(ctx))["others"][0]
    assert o["last_id"] == basket and o["symbol"] == "basket:memory" and o["name"] == "存储芯片篮子"


async def test_others_start_with_the_headline_market(settings):
    """“也动了”从标题那个市场（持仓最多的）的窗口算起：别的市场放长假、窗口停在几天以前时，不能把那几天的异动都算进来。"""
    isolate(settings, ["MU", "SNDK"])
    settings.universe.classes["us_equity"] = AlertRules(hours="24x5")
    settings.universe.watchlist.append(Instrument.model_validate({"symbol": "7203.T", "name": "T", "class": "foreign_equity"}))
    now = et(2026, 9, 23, 12, 0)  # 东京 9-21～23 连休（敬老日、国民休日、秋分）：它的窗口停在 9-18
    st = Storage(":memory:")
    st.record_alert(mk_alert("OLD", et(2026, 9, 21, 11, 0)), "2026-09-21")
    st.record_alert(mk_alert("NEW", et(2026, 9, 23, 11, 0)), "2026-09-23")
    st.record_alert(mk_alert("7203.T", datetime(2026, 9, 18, 10, 0, tzinfo=JST)), "2026-09-18")
    hb = await board(make_ctx(settings, storage=st, now=now))
    assert [o["symbol"] for o in hb["others"]] == ["NEW"]
    assert hb["rows"][-1]["alerts"] == 1  # 它自己那一行照旧数它自己窗口里的


# ───────── 缺这缺那 ─────────


async def test_no_holdings(settings):
    isolate(settings, [])
    hb = await board(make_ctx(settings, now=SAT_NOW))
    assert hb["rows"] == [] and hb["selected"] is None and hb["error"] is None and hb["title"] == "总览"
    assert hb["date_text"] == "10 月 10 日"


async def test_without_a_bar_store_quotes_still_show(us24):
    st = Storage(":memory:")
    st.record_alert(mk_alert("MU", et(2026, 10, 9, 10, 33)), "2026-10-09")
    ctx = make_ctx(us24, storage=st, now=SAT_NOW, prices=Prices({"MU": daily_frame(d8=99.8, d9=95.2)}))
    d = await chart(ctx, "MU")
    assert not d["available"] and "分钟线库" in d["reason"] and d["points"] == []
    assert d["price_text"] == "$95.20" and d["change_text"] == "-4.6%" and d["ext"] is None
    assert d["alerts"][0]["price"] is None and d["alerts"][0]["x"] == 873
    row = (await board(ctx))["rows"][0]
    assert row["price_text"] == "$95.20" and row["spark"] is None and row["alerts"] == 1


async def test_empty_store_and_unreadable_store(us24, monkeypatch):
    d = await chart(make_ctx(us24, now=SAT_NOW, bars=BarStore(":memory:")), "MU")
    assert not d["available"] and "还没有这段时间的数据" in d["reason"] and d["price_text"] == "—"
    store = week_store()
    monkeypatch.setattr(store, "series", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("database is locked")))
    d = await chart(make_ctx(us24, now=SAT_NOW, bars=store), "MU")
    assert not d["available"] and "读不到" in d["reason"]


async def test_calendar_problem_on_one_holding_does_not_hide_the_others(settings, monkeypatch):
    isolate(settings, ["MU"])
    settings.universe.watchlist.append(Instrument.model_validate({"symbol": "000660.KS", "name": "Hynix", "class": "foreign_equity"}))

    def boom(*a, **k):
        raise CalendarExpired("XKRX", date(2030, 1, 1), date(2000, 1, 1), date(2029, 12, 31))

    monkeypatch.setattr(ExchangeClock, "completed", boom)
    ctx = make_ctx(settings, now=SAT_NOW, bars=week_store())
    hb = await board(ctx)
    assert [(r["ext"] or r)["price_text"] for r in hb["rows"]] == ["$95.00", "—"] and hb["title"] == "周五收盘"
    d = await chart(ctx, "000660.KS")
    assert not d["available"] and "交易日历" in d["reason"] and d["total"] == 0 and d["prefix"] == "₩" and d["decimals"] == 0


# ───────── 首尔、期货、加密货币 ─────────


def holding(settings, symbol, cls, **rules) -> None:
    isolate(settings, [])
    settings.universe.watchlist.append(Instrument.model_validate({"symbol": symbol, "name": symbol, "class": cls, "alert": rules or None}))


async def test_seoul_close_is_the_auction_bar(settings):
    """首尔 + Naver：收盘价以收盘竞价（库里 15:29、naver_krx）为准，即使日线（那时还是延迟的盘中价）不一样。"""
    holding(settings, "000660.KS", "foreign_equity", hours="extended")
    settings.sources.prices.korea = "naver"
    kst = lambda *a: datetime(2026, 10, *a, tzinfo=KST).astimezone(ZoneInfo("UTC"))  # noqa: E731
    st = BarStore(":memory:")
    for d in (15, 16):
        st.upsert("000660.KS", bars(kst(d, 8, 0), 50, lambda i: 200000.0), source="naver_nxt")
        st.upsert("000660.KS", bars(kst(d, 9, 0), 380, lambda i, d=d: 201000.0 + d), source="naver_krx")
        st.upsert("000660.KS", bars(kst(d, 15, 29), 1, lambda i, d=d: 205000.0 + d), source="naver_krx")
        st.upsert("000660.KS", bars(kst(d, 15, 40), 260, lambda i: 207000.0), source="naver_nxt")
    prices = Prices({"000660.KS": daily_frame(d14=199000.0, d15=204000.0, d16=203000.0)})
    d = await chart(make_ctx(settings, now=kst(16, 17, 0), bars=st, prices=prices), "000660.KS")
    assert d["price_text"] == "₩207,000" and not d["approx"] and d["ext"]["price_text"] == "₩205,016"
    assert d["refs"][-1] == {"x0": d["refs"][-1]["x0"], "x1": 710, "value": 205016.0, "label": "今收"}
    assert 205015.0 in [r["value"] for r in d["refs"]] and d["window_label"] == "最近一个交易日"
    settings.sources.prices.korea = "yfinance"  # 没开 Naver：照旧用日线
    d = await chart(make_ctx(settings, now=kst(16, 17, 0), bars=st, prices=prices), "000660.KS")
    assert d["ext"]["price_text"] == "₩203,000"


async def test_overseas_daily_row_waits_for_the_delayed_feed(settings):
    """东京收盘后几分钟，Yahoo 日线当天那一行还是 20 分钟前的盘中价：先用分钟价标近似，过了 30 分钟重取才算收盘价。"""
    holding(settings, "7203.T", "foreign_equity")
    jst = lambda *a: datetime(2026, 10, *a, tzinfo=JST).astimezone(ZoneInfo("UTC"))  # noqa: E731
    st, cache = BarStore(":memory:"), oh.DailyCache()
    st.upsert("7203.T", bars(jst(8, 9, 0), 150, lambda i: 3000.0), source="yfinance")
    st.upsert("7203.T", bars(jst(8, 12, 30), 180, lambda i: 3010.0), source="yfinance")
    prices = Prices({"7203.T": daily_frame(d7=2990.0, d8=3050.0)})
    d = await chart(make_ctx(settings, now=jst(8, 15, 35), bars=st, prices=prices), "7203.T", cache)
    assert d["price_text"] == "¥3,010" and d["approx"]
    prices.daily = {"7203.T": daily_frame(d7=2990.0, d8=3020.0)}
    d = await chart(make_ctx(settings, now=jst(8, 15, 45), bars=st, prices=prices), "7203.T", cache)
    assert prices.calls == 1 and d["approx"]
    d = await chart(make_ctx(settings, now=jst(8, 16, 1), bars=st, prices=prices), "7203.T", cache)
    assert prices.calls == 2 and d["price_text"] == "¥3,020" and not d["approx"]


async def test_seoul_without_the_auction_bar_is_approximate(settings):
    holding(settings, "000660.KS", "foreign_equity", hours="extended")
    settings.sources.prices.korea = "naver"
    st = BarStore(":memory:")
    st.upsert("000660.KS", bars(utc(2026, 10, 16, 0, 0), 380, lambda i: 201000.0), source="naver_krx")
    prices = Prices({"000660.KS": daily_frame(d15=204000.0, d16=203000.0)})
    d = await chart(make_ctx(settings, now=datetime(2026, 10, 16, 15, 33, tzinfo=KST), bars=st, prices=prices), "000660.KS")
    assert d["price_text"] == "₩201,000" and d["approx"]


async def test_futures_skip_a_holiday_without_bars(settings):
    """圣诞（周五）CME 停市：CmeClock 照样切出一段，窗口不能整段是空的；元旦前后同理。平安夜提前收盘不算数据旧。"""
    holding(settings, "GC=F", "future")
    st = BarStore(":memory:")
    st.upsert("GC=F", bars(et(2026, 12, 22, 18, 0), 23 * 60, lambda i: 4000.0), source="yfinance")
    st.upsert("GC=F", bars(et(2026, 12, 23, 18, 0), int(19.75 * 60), lambda i: 4040.0), source="yfinance")  # 到 24 日 13:45
    for now in (et(2026, 12, 25, 12, 0), et(2026, 12, 26, 12, 0)):
        d = await chart(make_ctx(settings, now=now, bars=st), "GC=F")
        assert d["available"] and d["price_text"] == "$4,040.00" and d["change_text"] == "+1.0%" and not d["stale"], now


async def test_futures_keep_a_trading_day_that_was_not_collected(settings):
    """美股开市的日子没有 K 线是没采到：照样留着那一段，并标数据旧，不能悄悄换成前一天。"""
    holding(settings, "GC=F", "future")
    st = BarStore(":memory:")
    st.upsert("GC=F", bars(et(2026, 10, 6, 18, 0), 23 * 60, lambda i: 4000.0), source="yfinance")
    d = await chart(make_ctx(settings, now=et(2026, 10, 8, 16, 0), bars=st), "GC=F")
    assert d["stale"] and d["live"] and d["segments"][-1]["x1"] == d["total"]


async def test_future_uses_the_last_settlement_minute(settings):
    holding(settings, "GC=F", "future")
    st = BarStore(":memory:")
    st.upsert("GC=F", bars(et(2026, 10, 8, 18, 0), 23 * 60, lambda i: 4000.0), source="yfinance")
    st.upsert("GC=F", bars(et(2026, 10, 11, 18, 0), 14 * 60, lambda i: 4040.0), source="yfinance")
    prices = Prices({"GC=F": daily_frame(d9=1.0)})
    ctx = make_ctx(settings, now=et(2026, 10, 12, 7, 59), bars=st, prices=prices)
    d = await chart(ctx, "GC=F")
    assert prices.calls == 0 and not d["approx"] and d["change_text"] == "+1.0%" and d["ext"] is None  # 期货不看日线
    assert d["change_label"] == "较上一交易时段" and d["refs"][-1]["label"] == "上段收盘" and d["refs"][-1]["value"] == 4000.0
    assert len(d["refs"]) == 1 and d["segments"][1]["gap_before"]  # 周五那一段的参照时刻库里没有：不画，不瞎编
    assert (await board(ctx))["title"] == "期货交易中"


async def test_crypto_quote(settings):
    holding(settings, "BTC-USD", "crypto")
    st = BarStore(":memory:")
    st.upsert("BTC-USD", bars(utc(2026, 10, 9, 0, 0), 2880, lambda i: 100000.0 if i < 1440 else 103000.0), source="yfinance")
    d = await chart(make_ctx(settings, now=utc(2026, 10, 10, 15, 0), bars=st), "BTC-USD")
    assert d["live"] and d["change_text"] == "+3.0%" and d["change_label"] == "较 UTC 0 点" and len(d["segments"]) == 1
    assert d["refs"][-1]["label"] == "UTC 0 点" and d["refs"][-1]["value"] == 100000.0


def test_split_not_yet_applied_in_the_store_is_converted(us24, calendar):
    """除权日早上库里夜盘以前的还是旧价格：按日线的拆股换算，图上不出现“跌 87%”。"""
    df = daily_frame(d7=98.0, d8=99.8, d9=95.2)
    df["splits"] = [0.0, 0.0, 8.0]
    st = BarStore(":memory:")
    w = week_store().series(["MU"], et(2026, 10, 8, 4, 0), et(2026, 10, 9, 20, 0))["MU"]
    w.loc[w.index < pd.Timestamp(et(2026, 10, 9, 4, 0)), "close"] *= 8
    st.upsert("MU", w[["close"]], source="alpaca_sip")
    plan = oh.make_plans(us24, calendar, ["MU"], SAT_NOW)[0]
    t = oh.make_track(us24, st, plan, oh.DailyEntry(df, SAT_NOW), SAT_NOW)
    assert max(float(s.max()) for s in t.closes) < 103


# ───────── 接口、英文 ─────────


async def test_chart_endpoint(us24):
    ctx = make_ctx(us24, now=SAT_NOW, bars=week_store(), prices=Prices({"MU": daily_frame(d8=99.8, d9=95.2)}))
    async with client(ctx) as c:
        r = await c.get("/api/overview/chart?symbol=MU")
        assert r.status_code == 200 and r.json()["ext"]["price_text"] == "$95.20"
        assert ctx.prices.calls == 1
        assert (await c.get("/api/overview/chart?symbol=SNDK")).json()["available"] is False and ctx.prices.calls == 1
        for q in ("?symbol=ZZZZ", "?symbol=", "", "?symbol=SOXX"):
            assert (await c.get("/api/overview/chart" + q)).status_code == 404, q


async def test_payloads_are_translated(us24):
    st = Storage(":memory:")
    a = st.record_alert(mk_alert("MU", et(2026, 10, 9, 10, 33)), "2026-10-09")
    st.save_attribution(a, "x", {"summary": "Guide", "driver": "个股", "causes": [{"cause": "Guide", "confidence": "高"}]})
    ctx = make_ctx(us24, storage=st, now=SAT_NOW, bars=week_store())
    tok = i18n.set_lang("en")
    try:
        hb, d, none = await board(ctx), await chart(ctx, "MU"), await chart(ctx, "SNDK")
        live = await board(make_ctx(us24, now=et(2026, 10, 9, 8, 0), bars=week_store()))
    finally:
        i18n.reset_lang(tok)
    assert hb["title"] == "Fri close" and hb["date_text"] == "Oct 9" and live["title"] == "US pre-market"
    assert d["alerts"][0]["driver"] == "Stock" and d["alerts"][0]["causes"][0]["confidence"] == "High"
    for x in (hb, d, none, live):
        x = json.dumps({k: v for k, v in x.items() if k != "name"}, ensure_ascii=False, default=str)
        x = x.replace("美光 Micron", "").replace("闪迪 Sandisk", "")  # 配置里的名字
        assert not [c for c in x if "一" <= c <= "鿿"], x


def test_headline_move_prefers_rule_priority():
    row = {"triggers_json": json.dumps([{"rule": "day", "direction": -1, "move_pct": -5.5, "anchor_pct": 1.0},
                                        {"rule": "rapid", "direction": -1, "move_pct": -3.0}]), "move_pct": -9}
    assert oh.headline_move(row) == (-3.0, "%")
    assert oh.headline_move({"triggers_json": None, "move_pct": "x"}) == (None, "%")


def test_price_format_matches_fmt_price():
    assert oh.price_format("MU") == ("$", 2) and oh.price_format("000660.KS") == ("₩", 0)
    assert oh.price_format("0700.HK") == ("HK$", 2) and oh.price_format("KRW=X") == ("", 2)
    assert oh.pct_text(-0.01) == "0.0%" and oh.pct_text(None) == "—" and oh.pct_text(1.25) == "+1.2%"
