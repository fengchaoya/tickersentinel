"""宏观页的数据层（web/macro_data.py）与接口（web/pages/macro.py）：窗口、期货替换、较起点的变化、z 值排行、
收益率曲线、小走势线、补抓。全部离线（合成的分钟线写进内存库）。"""

import math
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("fastapi")

from tickersentinel.barstore import BarStore  # noqa: E402
from tickersentinel.market_calendar import MarketCalendar  # noqa: E402
from tickersentinel.models import Alert, Trigger  # noqa: E402
from tickersentinel.storage import Storage  # noqa: E402
from tickersentinel.timeutil import UTC  # noqa: E402
from tickersentinel.web import i18n  # noqa: E402
from tickersentinel.web import macro_data as md  # noqa: E402
from tickersentinel.web.alerts_chart import shift  # noqa: E402

from web_support import client, make_ctx, write_headers  # noqa: E402

NOW = datetime(2026, 10, 28, 18, 0, tzinfo=UTC)  # 周三 14:00 美东（盘中）


def walk(start: datetime, end: datetime, base: float, sigma: float, seed: int, *, yield_: bool = False) -> pd.DataFrame:
    idx = pd.date_range(start, end, freq="1min", tz=UTC, inclusive="left")
    rng = np.random.default_rng(seed)
    steps = rng.normal(0, sigma, len(idx))
    close = base + np.cumsum(steps) if yield_ else base * np.exp(np.cumsum(steps))
    return pd.DataFrame({"open": close, "high": close, "low": close, "close": close, "volume": 1.0}, index=idx)


def seeded_store(*, shock_cl: float = 0.0) -> BarStore:
    """15 天的 ^TNX（收益率）、CL=F、GC=F 分钟线；最后 60 分钟 CL=F 可以注入一次冲击。"""
    st = BarStore(":memory:")
    start = NOW - timedelta(days=15)
    tnx = walk(start, NOW, 4.0, 0.0004, 1, yield_=True)
    cl = walk(start, NOW, 80.0, 0.0004, 2)
    gc = walk(start, NOW, 4000.0, 0.0003, 3)
    if shock_cl:
        last = cl.index >= pd.Timestamp(NOW - timedelta(minutes=60))
        cl.loc[last, "close"] *= np.exp(np.linspace(0, shock_cl, last.sum()))
    st.upsert("^TNX", tnx)
    st.upsert("CL=F", cl)
    st.upsert("GC=F", gc)
    return st


def test_resolve_window_presets_custom_and_alert(settings):
    tz = settings.tz
    a, b, name = md.resolve_window("24h", NOW, tz)
    assert (a, b, name) == (NOW - timedelta(hours=24), NOW, "24 小时")
    a, b, _ = md.resolve_window("today", NOW, tz)
    assert a.astimezone(tz).hour == 0 and a.astimezone(tz).date() == NOW.astimezone(tz).date()
    assert md.resolve_window("bogus", NOW, tz)[2] == "24 小时"
    t = NOW - timedelta(hours=1)
    a, b, name = md.resolve_window(None, NOW, tz, alert_ts=t)
    assert a == t - md.ALERT_BEFORE and b == NOW and name == "异动前后"  # 后 90 分钟截到现在
    a, b, _ = md.resolve_window(None, NOW, tz, start=NOW - timedelta(days=2), end=NOW - timedelta(days=1))
    assert b - a == timedelta(days=1)
    with pytest.raises(ValueError):
        md.resolve_window(None, NOW, tz, start=NOW, end=NOW - timedelta(hours=1))


def test_step_and_pick_symbol(settings):
    assert md.step_minutes(NOW - timedelta(hours=6), NOW) == 1
    assert md.step_minutes(NOW - timedelta(days=5), NOW) == 15
    assert md.step_minutes(NOW - timedelta(days=30), NOW) == 60
    cal = MarketCalendar("XNYS")
    spx = next(i for i in md.indicators(settings) if i.key == "spx")
    assert md.pick_symbol(spx, cal, NOW - timedelta(hours=2), NOW) == ("^GSPC", False)
    assert md.pick_symbol(spx, cal, NOW - timedelta(hours=24), NOW) == ("ES=F", True)
    tnx = next(i for i in md.indicators(settings) if i.key == "us10y")
    assert md.pick_symbol(tnx, cal, NOW - timedelta(hours=24), NOW) == ("^TNX", False)
    keys = [i.key for i in md.indicators(settings)]
    assert "memory.krw" in keys  # 生效主题的板块指标
    assert "ES=F" in md.all_symbols(settings) and "^GSPC" in md.all_symbols(settings)


def test_series_payload_changes_relative_to_window_start(settings):
    st = BarStore(":memory:")
    start = NOW - timedelta(hours=6)
    idx = pd.date_range(start - timedelta(hours=1), NOW, freq="1min", tz=UTC, inclusive="left")
    tnx = np.where(idx < pd.Timestamp(start), 4.00, 4.10)
    cl = np.where(idx < pd.Timestamp(start), 100.0, 102.0)
    st.upsert("^TNX", pd.DataFrame({"close": tnx}, index=idx))
    st.upsert("CL=F", pd.DataFrame({"close": cl}, index=idx))
    p = md.series_payload(st, settings, MarketCalendar("XNYS"), start, NOW)
    items = {it["key"]: it for g in p["groups"] for it in g["items"]}
    assert items["us10y"]["unit"] == "bp" and items["us10y"]["change"] == pytest.approx(10.0)
    assert items["wti"]["unit"] == "%" and items["wti"]["change"] == pytest.approx(2.0)
    assert items["gold"]["points"] == [] and items["gold"]["change"] is None  # 库里没有：照样列出来
    pts = items["wti"]["points"]
    assert pts[0][0] == shift(start, settings.tz) and pts[0][1] == pytest.approx(102.0)  # 小图画实际值
    assert items["wti"]["base"] == pytest.approx(100.0) and items["us10y"]["base"] == pytest.approx(4.0)
    assert p["step_minutes"] == 1 and p["data_until"].startswith("2026-10-28T17:59")
    assert [g["name"] for g in p["groups"]][:3] == ["持仓", "大宗商品", "利率"]


def test_downsample_keeps_last_in_bucket_and_skips_gaps():
    idx = pd.date_range(NOW, periods=30, freq="1min", tz=UTC)
    s = pd.Series(np.arange(30, dtype=float), index=idx)
    s = s.drop(s.index[10:20])
    d = md.downsample(s, 5)
    assert list(d.to_numpy()) == [4.0, 9.0, 24.0, 29.0]
    # webdata-2：点画在桶内最后一根自己的时间，不是桶的开头（否则涨跌画在真实时刻之前）
    assert list(d.index) == [idx[4], idx[9], idx[24], idx[29]]


def test_series_points_sit_at_real_bar_times(settings):
    """webdata-2：多日窗口降采样后，每个点的时间就是那一根 K 线的时间：一根 10:50 的跳涨不会画到 10:00 那一格上。"""
    st = BarStore(":memory:")
    jump = NOW - timedelta(days=2, minutes=10)  # 落在某个 60 分钟桶的中间（xx:50）
    gc = walk(NOW - timedelta(days=15), NOW, 4000.0, 0.0003, 3)
    top = float(gc["close"].max())
    gc.loc[gc.index >= pd.Timestamp(jump), ["open", "high", "low", "close"]] *= 2
    st.upsert("GC=F", gc)
    p = md.series_payload(st, settings, MarketCalendar("XNYS"), NOW - timedelta(days=30), NOW)
    assert p["step_minutes"] == 60
    gold = next(i for g in p["groups"] for i in g["items"] if i["symbol"] == "GC=F")
    pts = gold["points"]
    assert pts and all(t % 3600 == 3540 for t, _ in pts)  # 连续的分钟线：每格最后一根是 xx:59
    at = shift(jump, settings.tz)
    assert all(v <= top for t, v in pts if t < at)  # 跳涨之前的时刻，读数都是跳涨之前的价
    assert any(v > top * 1.5 for t, v in pts if t >= at)


def session_walk(days: int, sigma: float, gap_sigma: float, seed: int) -> pd.DataFrame:
    """每天只在 14:30–21:00 UTC 有分钟线（像 VIX、首尔股票），收盘到第二天开盘跳一下（对数收益 ~ N(0, gap_sigma)）。"""
    rng = np.random.default_rng(seed)
    frames, level = [], 0.0
    first = (NOW - timedelta(days=days)).replace(hour=14, minute=30)
    for d in range(days + 1):
        a = first + timedelta(days=d)
        idx = pd.date_range(a, a + timedelta(hours=6, minutes=30), freq="1min", tz=UTC, inclusive="left")
        idx = idx[idx < pd.Timestamp(NOW)]
        if not len(idx):
            continue
        level += rng.normal(0, gap_sigma) if frames else 0.0
        lv = level + np.cumsum(rng.normal(0, sigma, len(idx)))
        level = float(lv[-1])
        close = 20.0 * np.exp(lv)
        frames.append(pd.DataFrame({"open": close, "high": close, "low": close, "close": close, "volume": 1.0}, index=idx))
    return pd.concat(frames)


def test_movers_z_counts_overnight_gap_variance(settings):
    """webdata-3：24 小时窗口跨过一次收盘到开盘的跳空，z 的分母要算上跳空的方差：只在交易时段有数据、跳空大的变量
    z 不再系统性偏大（这里跳空的方差是盘中一整天的 4 倍：不算它时 z 的标准差约 √5 ≈ 2.2）。"""
    sigma = 0.0005
    day_sigma = sigma * math.sqrt(390)
    st = BarStore(":memory:")
    st.upsert("^VIX", session_walk(80, sigma, 2 * day_sigma, 7))
    zs = []
    for k in range(1, 40):
        end = NOW - timedelta(days=k)
        res = md.movers(st, settings, MarketCalendar("XNYS"), end - timedelta(hours=24), end)
        vix = next((i for i in res["items"] if i["key"] == "vix"), None)
        if vix is not None and vix["z"] is not None:
            zs.append(vix["z"])
    assert len(zs) >= 30
    assert float(np.std(zs)) < 1.5


def test_gaps_between_counts_closes_crossed():
    """从参照点（起点之前最后一根）到终点跨过的空档数：同一段里 0 个，跨一次收盘 1 个。"""
    df = session_walk(3, 0.0005, 0.01, 1)
    close = df["close"]
    day = NOW.replace(hour=15, minute=0)
    assert md.gaps_between(close, day - timedelta(minutes=20), day) == 0
    assert md.gaps_between(close, day - timedelta(hours=24), day) == 1
    assert md.gaps_between(close, day - timedelta(hours=24, minutes=40), day) == 2  # 起点在前一天开盘前：参照点是再前一天的收盘，跨两次


def test_movers_ranks_shocked_variable_first(settings):
    st = seeded_store(shock_cl=0.03)  # 原油最后一小时涨 3%
    res = md.movers(st, settings, MarketCalendar("XNYS"), NOW - timedelta(minutes=60), NOW)
    items = res["items"]
    assert items[0]["key"] == "wti" and items[0]["z"] > 4 and items[0]["change"] == pytest.approx(3.0, abs=0.3)
    others = [i for i in items if i["key"] != "wti"]
    assert all(abs(i["z"]) < 4 for i in others)
    assert {i["unit"] for i in items} == {"bp", "%"}
    assert items[0]["minutes"] == 60


def test_movers_without_history_have_no_z_and_sort_last(settings):
    st = BarStore(":memory:")
    idx = pd.date_range(NOW - timedelta(minutes=30), NOW, freq="1min", tz=UTC)
    st.upsert("CL=F", pd.DataFrame({"close": np.linspace(80, 81, len(idx))}, index=idx))
    st.upsert("GC=F", pd.DataFrame({"close": np.linspace(4000, 3990, len(idx))}, index=idx))
    items = md.movers(st, settings, None, NOW - timedelta(minutes=20), NOW)["items"]
    assert all(i["z"] is None for i in items)
    assert [i["key"] for i in items] == ["wti", "gold"]  # 没有 z 时按变化的绝对值


def test_curve_payload():
    st = BarStore(":memory:")
    st.upsert_curve([(date(2026, 10, 27), {"2Y": 3.6, "10Y": 4.1}), (date(2026, 10, 28), {"2Y": 3.5, "10Y": 4.1})])
    c = md.curve_payload(st, date(2026, 10, 1))
    assert c["days"] == ["2026-10-27", "2026-10-28"]
    assert c["series"]["2s10s"] == [["2026-10-27", 50.0], ["2026-10-28", 60.0]]
    assert md.curve_payload(BarStore(":memory:"), date(2026, 1, 1)) == {"days": [], "series": {}}


def _alert(ts):
    trig = Trigger(rule="rapid", direction=-1, move_pct=-3.1, window_minutes=30, z=-5.0)
    return Alert(symbol="MU", ts=ts, price=100.0, prev_close=103.0, triggers=[trig], window_minutes=30, move_pct=-3.1,
                 benchmark_move_pct=-1.0, beta=1.2, abnormal_move_pct=-1.9, volume_ratio=2.0, peers_move_pct={},
                 is_escalation=False, segment="regular", benchmark="SOXX")


async def test_api_series_movers_curve_and_alert_window(settings):
    storage = Storage(":memory:")
    aid = storage.record_alert(_alert(NOW - timedelta(minutes=30)), "2026-10-28")
    ctx = make_ctx(settings, storage=storage, now=NOW, bars=seeded_store(shock_cl=0.02))
    async with client(ctx) as c:
        r = await c.get("/api/macro/series?window=24h")
        assert r.status_code == 200
        js = r.json()
        assert js["name"] == "24 小时" and js["step_minutes"] == 5
        assert js["alerts"] and js["alerts"][0]["id"] == aid and js["alerts"][0]["name"]
        assert js["freshness"] == {"running": False, "collector": None, "can_refresh": False, "store": True}
        r = await c.get(f"/api/macro/series?alert={aid}")
        assert r.json()["name"] == "异动前后" and r.json()["alert_id"] == aid
        assert (await c.get("/api/macro/series?alert=999")).status_code == 404
        assert (await c.get("/api/macro/series?start=bogus")).status_code == 400
        r = await c.get("/api/macro/movers", params={"start": (NOW - timedelta(hours=1)).isoformat(), "end": NOW.isoformat()})
        assert r.json()["items"][0]["key"] == "wti"
        # 不带时区的时间按本地时区理解
        local = (NOW - timedelta(hours=1)).astimezone(settings.tz).replace(tzinfo=None).isoformat(timespec="minutes")
        r2 = await c.get("/api/macro/movers", params={"start": local})
        assert r2.json()["start"] == (NOW - timedelta(hours=1)).astimezone(settings.tz).isoformat()
        assert (await c.get("/api/macro/curve?days=30")).json() == {"days": [], "series": {}}


async def test_api_refresh_requires_token_and_collector(settings):
    class FakeCollector:
        calls = 0

        async def collect(self):
            FakeCollector.calls += 1
            return 42

        def status_json(self):
            return {"failures": 0, "backfilling": 0}

    ctx = make_ctx(settings, now=NOW, bars=BarStore(":memory:"))
    async with client(ctx) as c:
        assert (await c.post("/api/bars/refresh")).status_code == 403
        assert (await c.post("/api/bars/refresh", headers=write_headers(ctx))).status_code == 409
    ctx = make_ctx(settings, now=NOW, bars=BarStore(":memory:"), collector=FakeCollector())
    async with client(ctx) as c:
        r = await c.post("/api/bars/refresh", headers=write_headers(ctx))
        assert r.status_code == 200 and r.json()["rows"] == 42 and FakeCollector.calls == 1 and r.json()["error"] == ""
        # 这一轮有没取到的（collect 不抛、只记进状态）：带给页面（原来只说“补抓完成”，2026-12-17 夜盘连不上时看不出来）
        FakeCollector.status_json = lambda self: {"failures": 1, "backfilling": 0, "last_error": "夜盘取数失败（MU）：连不上"}
        r = await c.post("/api/bars/refresh", headers=write_headers(ctx))
        assert r.json()["error"] == "夜盘取数失败（MU）：连不上"
    ctx = make_ctx(settings, now=NOW, bars=BarStore(":memory:"), collector=FakeCollector(), mode="preview")
    async with client(ctx) as c:
        assert (await c.post("/api/bars/refresh", headers=write_headers(ctx))).status_code == 409


async def test_api_without_store_is_503(settings):
    async with client(make_ctx(settings, now=NOW)) as c:
        assert (await c.get("/api/macro/series")).status_code == 503


# ───────── 页面 ─────────


async def test_macro_page_renders_skeleton_and_nav(settings):
    storage = Storage(":memory:")
    aid = storage.record_alert(_alert(NOW - timedelta(minutes=30)), "2026-10-28")
    ctx = make_ctx(settings, storage=storage, now=NOW, bars=seeded_store())
    async with client(ctx) as c:
        r = await c.get("/macro")
        assert r.status_code == 200
        html = r.text
        assert "谁动了" in html and 'href="/macro"' in html and ">宏观<" in html
        assert 'data-query="window=24h"' in html and "/static/js/macro.js" in html
        assert "现在补抓" not in html  # 没有采集器
        r = await c.get("/macro?window=5d")
        assert r.status_code == 200 and 'data-query="window=5d"' in r.text
        # 带异动：显示“异动前后”并链接回异动详情
        r = await c.get(f"/macro?alert={aid}")
        assert r.status_code == 200
        assert f'data-query="alert={aid}"' in r.text and f'href="/alerts/{aid}"' in r.text and "异动前后" in r.text
        # 自定义起止（本地时间，不带时区）
        r = await c.get("/macro", params={"start": "2026-10-28T09:00", "end": "2026-10-28T12:00"})
        assert r.status_code == 200 and "start=2026-10-28T09%3A00" in r.text
        # “自定义”按钮高亮、弹出框默认收起（不盖住“谁动了”），点外面 / Esc 由 app.js 收起
        assert '<details class="mc-cus on" data-pop>' in r.text and 'data-no-drag' in r.text


async def test_macro_page_bad_params_do_not_500(settings):
    ctx = make_ctx(settings, now=NOW, bars=seeded_store())
    async with client(ctx) as c:
        for q in ("?alert=999", "?alert=abc", "?start=bogus", "?end=2026-10-28T09:00",
                  "?start=2026-10-28T12:00&end=2026-10-28T09:00"):
            r = await c.get("/macro" + q)
            assert r.status_code == 200, q
            assert 'data-query="window=24h"' in r.text, q
        r = await c.get("/macro?alert=999")
        assert "没有这条异动" in r.text


async def test_macro_page_preview_is_readonly_and_store_missing(settings):
    class FakeCollector:
        async def collect(self):
            return 0

        def status_json(self):
            return {"failures": 0, "backfilling": 0}

    ctx = make_ctx(settings, now=NOW, bars=seeded_store(), collector=FakeCollector())
    async with client(ctx) as c:
        assert "现在补抓" in (await c.get("/macro")).text
    ctx = make_ctx(settings, now=NOW, bars=seeded_store(), collector=FakeCollector(), mode="preview")
    async with client(ctx) as c:
        html = (await c.get("/macro")).text
        assert "只读" in html and "现在补抓" not in html
    async with client(make_ctx(settings, now=NOW)) as c:  # 分钟线库没打开：说明怎么补，不加载脚本
        r = await c.get("/macro")
        assert r.status_code == 200 and "tsen bars --backfill" in r.text and "/static/js/macro.js" not in r.text


def test_movers_put_big_drops_first_too(settings):
    """按 |z| 排：大跌的变量和大涨的一样排在前面（截取前几条时不会被截掉）。"""
    st = seeded_store(shock_cl=0.01)
    start = NOW - timedelta(days=15)
    gc = walk(start, NOW, 4000.0, 0.0003, 3)
    last = gc.index >= pd.Timestamp(NOW - timedelta(minutes=60))
    gc.loc[last, "close"] *= np.exp(np.linspace(0, -0.03, last.sum()))
    st.upsert("GC=F", gc)
    items = md.movers(st, settings, MarketCalendar("XNYS"), NOW - timedelta(minutes=60), NOW)["items"]
    assert items[0]["key"] == "gold" and items[0]["z"] < -4


async def test_huge_alert_id_is_not_500(settings):
    ctx = make_ctx(settings, now=NOW, bars=BarStore(":memory:"))
    async with client(ctx) as c:
        assert (await c.get("/api/macro/series?alert=99999999999999999999999")).status_code == 404
        r = await c.get("/macro?alert=99999999999999999999999")
        assert r.status_code == 200 and "没有这条异动" in r.text


# ───────── 休市截到最近收盘、收益率用期货折算、空档 ─────────

SAT = datetime(2026, 10, 31, 21, 30, tzinfo=UTC)  # 周六 16:30 CDT
FRI_CLOSE = datetime(2026, 10, 30, 21, 0, tzinfo=UTC)  # 周五 16:00 CDT：期货最后一根是 20:59


def weekend_store() -> BarStore:
    """期货（ES=F、CL=F）到周五 16:00 CDT，比特币到现在（周六）。"""
    st = BarStore(":memory:")
    st.upsert("ES=F", walk(FRI_CLOSE - timedelta(days=3), FRI_CLOSE, 7600.0, 0.0003, 11))
    st.upsert("CL=F", walk(FRI_CLOSE - timedelta(days=3), FRI_CLOSE, 100.0, 0.0004, 12))
    st.upsert("BTC-USD", walk(FRI_CLOSE - timedelta(days=3), SAT, 77000.0, 0.0004, 13))
    return st


def test_market_end_anchors_presets_on_weekend(settings):
    st = weekend_store()
    anchor = md.market_end(st, settings, SAT)
    assert anchor == FRI_CLOSE  # 最后一根 20:59 的结束时刻；比特币不算
    a, b, _ = md.resolve_window("24h", SAT, settings.tz, anchor=anchor)
    assert (a, b) == (FRI_CLOSE - timedelta(hours=24), FRI_CLOSE)
    a, _, _ = md.resolve_window("today", SAT, settings.tz, anchor=anchor)
    assert a.astimezone(settings.tz).date() == FRI_CLOSE.astimezone(settings.tz).date()  # “今天”= 周五
    # 正常交易时（最后一根不到 2 小时前）不截
    assert md.market_end(st, settings, FRI_CLOSE + timedelta(minutes=30)) is None
    assert md.market_end(BarStore(":memory:"), settings, SAT) is None


async def test_api_series_on_weekend_shows_friday_and_live_shows_now(settings):
    ctx = make_ctx(settings, now=SAT, bars=weekend_store())
    async with client(ctx) as c:
        d = (await c.get("/api/macro/series?window=24h")).json()
        live = (await c.get("/api/macro/series?window=24h&live=1")).json()
        page = (await c.get("/macro?window=24h")).text
        live_page = (await c.get("/macro?window=5d&live=1")).text
    items = {i["key"]: i for g in d["groups"] for i in g["items"]}
    assert d["anchored"] == FRI_CLOSE.isoformat() and d["end"] == FRI_CLOSE.isoformat()
    assert items["wti"]["points"] and items["btc"]["points"]  # 期货和比特币画同一段
    assert live["anchored"] is None
    items = {i["key"]: i for g in live["groups"] for i in g["items"]}
    assert not items["wti"]["points"] and items["btc"]["points"]
    assert "周末休市" in page and "live=1" in page and "截到现在" in page
    assert "回到最近收盘" in live_page and "window=1m&amp;live=1" in live_page  # 切窗口时保留“截到现在”


# 周日晚开盘以后：按交易时间往回数（2026-12-20 作者：周末那段不算，接上周五收盘前的）
FRI2 = datetime(2026, 10, 23, 21, 0, tzinfo=UTC)  # 周五 16:00 CDT：期货最后一根 20:59
SUN2 = datetime(2026, 10, 25, 22, 0, tzinfo=UTC)  # 周日 17:00 CDT：期货开盘
SUN2_NOW = datetime(2026, 10, 26, 0, 10, tzinfo=UTC)  # 周日 19:10 CDT


def reopened_store() -> BarStore:
    st = BarStore(":memory:")
    for i, (sym, base) in enumerate((("ES=F", 7600.0), ("CL=F", 100.0))):
        st.upsert(sym, walk(FRI2 - timedelta(days=8), FRI2, base, 0.0003, 30 + i))
        st.upsert(sym, walk(SUN2, SUN2_NOW, base, 0.0003, 40 + i))
    st.upsert("BTC-USD", walk(FRI2 - timedelta(days=8), SUN2_NOW, 77000.0, 0.0004, 50))
    return st


def test_count_back_skips_closures():
    h = timedelta(hours=1)
    closed = [(FRI2, SUN2)]
    assert md.count_back(SUN2_NOW, 24 * h, closed) == FRI2 - (24 * h - (SUN2_NOW - SUN2))  # 周日这 2 小时 10 分 + 周五往前
    assert md.count_back(SUN2_NOW, 24 * h, []) == SUN2_NOW - 24 * h
    assert md.count_back(SUN2_NOW, timedelta(minutes=30), closed) == SUN2_NOW - timedelta(minutes=30)  # 没跨到休市
    assert md.count_back(SUN2 + h, 24 * h, closed) == FRI2 - 23 * h
    assert md.count_back(SUN2 - h, 24 * h, closed) == FRI2 - 24 * h  # 终点落在休市里：从休市开始前数
    two = [(FRI2 - timedelta(days=7), SUN2 - timedelta(days=7)), (FRI2, SUN2)]
    assert md.count_back(SUN2_NOW, timedelta(days=6), two) == md.count_back(SUN2_NOW, timedelta(days=6), two[1:]) - (SUN2 - FRI2)
    assert md.count_back(SUN2_NOW, timedelta(days=5), two) == md.count_back(SUN2_NOW, timedelta(days=5), two[1:])  # 没数到上个周末


def test_closed_spans_ignore_bitcoin_and_the_edges(settings):
    st = reopened_store()
    spans = md.closed_spans(st, settings, FRI2 - timedelta(days=10), SUN2_NOW)
    assert spans == [(FRI2, SUN2)]  # 比特币周末照常交易，不算开盘；库里最早一根之前不算休市
    assert md.closed_spans(BarStore(":memory:"), settings, FRI2, SUN2_NOW) == []


async def test_sunday_evening_window_continues_friday(settings):
    ctx = make_ctx(settings, now=SUN2_NOW, bars=reopened_store())
    want = FRI2 - (timedelta(hours=24) - (SUN2_NOW - SUN2))
    async with client(ctx) as c:
        d = (await c.get("/api/macro/series?window=24h")).json()
        mv = (await c.get("/api/macro/movers?window=24h")).json()
        five = (await c.get("/api/macro/series?window=5d")).json()
        live = (await c.get("/api/macro/series?window=24h&live=1")).json()
        today = (await c.get("/api/macro/series?window=today")).json()
        page = (await c.get("/macro?window=24h")).text
        live_page = (await c.get("/macro?window=24h&live=1")).text
    assert (d["start"], d["end"], d["anchored"]) == (want.isoformat(), SUN2_NOW.isoformat(), None)
    assert mv["start"] == want.isoformat()
    assert d["step_minutes"] == md.step_minutes(SUN2_NOW - timedelta(hours=24), SUN2_NOW) == 5  # 点距和平日的 24 小时一样
    items = {i["key"]: i for g in d["groups"] for i in g["items"]}
    pts = items["wti"]["points"]
    assert pts and pts[0][0] < shift(FRI2, settings.tz) < shift(SUN2, settings.tz) <= pts[-1][0]  # 周五那截 + 周日这截
    assert five["start"] == (FRI2 - (timedelta(days=5) - (SUN2_NOW - SUN2))).isoformat()
    assert live["start"] == (SUN2_NOW - timedelta(hours=24)).isoformat()  # 截到现在：照钟表，看周末里比特币怎么动
    assert today["start"] > FRI2.isoformat()  # “今天”按日历
    assert "跳过了休市" in page and "10-23 16:00 – 10-25 17:00" in page and "不算除比特币外都没有行情" in page
    assert "跳过了休市" not in live_page


def test_holdings_carry_their_currency(settings):
    assert (md.currency("000660.KS"), md.currency("7203.T"), md.currency("MU")) == ("₩", "¥", "$")


def tsy_store(*, days: int = 4) -> tuple[BarStore, datetime]:
    """ZN=F 全天都有；^TNX 只有美东 08:20–15:00，按 −0.14 × Δln 期货价（%）走（≈ −14bp / 1%）。"""
    end = datetime(2026, 10, 30, 21, 0, tzinfo=UTC)
    zn = walk(end - timedelta(days=days), end, 112.0, 0.0002, 21)
    lp = np.log(zn["close"].to_numpy())
    rng = np.random.default_rng(22)
    y = 4.9 - 0.14 * (lp - lp[0]) * 100 + rng.normal(0, 0.0003, len(lp))
    tnx = pd.DataFrame({"close": y}, index=zn.index)
    et = tnx.index.tz_convert("America/New_York")
    mins = et.hour * 60 + et.minute
    tnx = tnx[(mins >= 8 * 60 + 20) & (mins < 15 * 60)]
    st = BarStore(":memory:")
    st.upsert("ZN=F", zn)
    st.upsert("^TNX", tnx)
    return st, end


def test_proxy_symbol_defaults_and_collect_target(settings):
    from tickersentinel.jobs.collect import collect_targets

    ind = {i.key: i for i in settings.macro.indicators}
    assert ind["us10y"].proxy_symbol == "ZN=F" and ind["us30y"].proxy_symbol == "ZB=F"
    assert ind["wti"].proxy_symbol is None
    assert ind["us10y"].model_copy(update={"night_proxy": None}).proxy_symbol is None
    targets = collect_targets(settings, MarketCalendar())
    assert "ZN=F" in targets and "ZB=F" in targets


def test_splice_fills_overnight_from_futures():
    st, end = tsy_store()
    data = st.series(["^TNX", "ZN=F"], end - timedelta(days=4), end)
    y, p = data["^TNX"]["close"], data["ZN=F"]["close"]
    beta = md.proxy_beta(y, p)
    assert beta is not None and -15.5 < beta < -12.5  # 期货涨 1% ≈ −14bp
    out, mark = md.splice(y, p, beta)
    assert mark.sum() > 0 and not mark[y.index].any()  # 真实数据原样保留
    # 期货有数据的分钟几乎都有值；只差最后一根真实数据之后、第一根之前各 PROXY_GAP（那几分钟可能只是收益率还没到）
    assert len(out) == len(p) - 2 * 10
    # 折算的值和“真实”关系一致：夜里某一刻的折算收益率 ≈ 按同一关系算出来的
    lp = np.log(p)
    t = out[mark].index[len(out[mark]) // 2]
    expect = 4.9 - 0.14 * (lp[t] - lp.iloc[0]) * 100
    assert abs(out[t] - expect) < 0.01
    # 盘中只缺一两分钟的不补
    holey = y.drop(y.index[100:102])
    _, m2 = md.splice(holey, p, beta)
    assert not m2[(m2.index >= y.index[99]) & (m2.index <= y.index[102])].any()
    # 期货和收益率没关系：不折算
    noise = pd.Series(100 * np.exp(np.random.default_rng(5).normal(0, 1e-3, len(p)).cumsum()), index=p.index)
    assert md.proxy_beta(y, noise) is None


def test_series_payload_fill_and_movers_with_proxy(settings):
    st, end = tsy_store()
    start = end - timedelta(hours=24)
    d = md.series_payload(st, settings, None, start, end)
    tnx = next(i for g in d["groups"] for i in g["items"] if i["key"] == "us10y")
    assert tnx["points"] and tnx["fill"] and tnx["proxy"] == "ZN=F" and tnx["beta_bp"] < 0
    real_t = {p[0] for p in tnx["points"]}
    fill_t = [p[0] for p in tnx["fill"]]
    assert set(fill_t) - real_t  # 有折算的点
    assert any(t in real_t for t in fill_t)  # 虚线带上相邻的真实点，和实线接得上
    assert tnx["value_implied"]  # 15:00 以后到 16:00 是折算的
    mv = {i["key"]: i for i in md.movers(st, settings, None, start, end)["items"]}
    assert mv["us10y"]["proxy"] == "ZN=F" and mv["us10y"]["z"] is not None


def test_session_only_series_are_marked_compress(settings):
    """VIX（美东 03:15–16:15）只在交易时段有数据 → compress；期货几乎 24 小时 → 不拼接；收益率有期货补夜间 → 不拼接。"""
    end = datetime(2026, 10, 30, 20, 0, tzinfo=UTC)
    start = end - timedelta(days=12)
    st, _ = tsy_store(days=12)
    st.upsert("CL=F", walk(start, end, 100.0, 0.0004, 31))
    vix = walk(start, end, 19.0, 0.0008, 32)
    et = vix.index.tz_convert("America/New_York")
    mins = et.hour * 60 + et.minute
    st.upsert("^VIX", vix[(et.weekday < 5) & (mins >= 3 * 60 + 15) & (mins < 16 * 60 + 15)])
    assert md.hours_per_day(st.series(["^VIX"], start, end)["^VIX"]["close"]) == pytest.approx(13.0)
    d = md.series_payload(st, settings, None, end - timedelta(days=5), end)
    items = {i["key"]: i for g in d["groups"] for i in g["items"]}
    assert items["vix"]["compress"] and items["vix"]["hours_per_day"] == pytest.approx(13.0)
    assert not items["wti"]["compress"] and items["wti"]["hours_per_day"] > 20
    assert not items["us10y"]["compress"]  # 夜里有 ZN=F 折算
    assert items["vix"]["points"][-1][1] == pytest.approx(items["vix"]["value"])  # 点是实际值
    assert md.hours_per_day(pd.Series(dtype=float)) is None
    # 窗口落在一个交易时段里（没有空档）：不拼接，照常和其他图对齐
    d = md.series_payload(st, settings, None, datetime(2026, 10, 29, 14, 0, tzinfo=UTC),
                          datetime(2026, 10, 29, 18, 0, tzinfo=UTC))
    vix = next(i for g in d["groups"] for i in g["items"] if i["key"] == "vix")
    assert vix["points"] and not vix["compress"]


def test_short_history_is_not_classified_session_only():
    """刚开始补历史、只有半天数据的期货：不判断（None），按 24 小时的画。"""
    idx = pd.date_range(datetime(2026, 10, 30, 4, 0, tzinfo=UTC), periods=180, freq="1min", tz=UTC)
    assert md.hours_per_day(pd.Series(100.0, index=idx)) is None
    idx = pd.date_range(datetime(2026, 10, 28, 4, 0, tzinfo=UTC), datetime(2026, 10, 30, 4, 0, tzinfo=UTC), freq="1min")
    assert md.hours_per_day(pd.Series(100.0, index=idx)) is None  # 头尾去掉后只剩 1 天


# ───────── 持仓组、对比图、盘外换 ETF ─────────


def test_holdings_group_in_series_and_movers(settings):
    st = seeded_store(shock_cl=0.0)
    st.upsert("MU", walk(NOW - timedelta(days=15), NOW, 100.0, 0.0006, 41))
    inds = md.indicators(settings)
    hold = [i for i in inds if i.holding]
    assert [i.symbol for i in hold] == [i.symbol for i in settings.universe.holdings]
    assert all(i.key == f"hold.{i.symbol}" and i.group == md.HOLDING_GROUP for i in hold)
    assert not any(i.holding for i in md.indicators(settings, holdings=False))
    d = md.series_payload(st, settings, None, NOW - timedelta(hours=24), NOW)
    items = {i["key"]: i for g in d["groups"] for i in g["items"]}
    mu = items["hold.MU"]
    assert mu["holding"] and mu["group"] == "持仓" and mu["points"] and mu["sigma_day"] and mu["sigma_day"] > 0
    assert items["hold.SNDK"]["points"] == []  # 库里没有：照样列出来
    assert items["wti"]["sigma_day"] > 0 and items["us10y"]["sigma_day"] > 0  # 对比图“几倍日波动”的分母
    names = [g["name"] for g in d["groups"]]
    assert names[:2] == ["持仓", "大宗商品"] and names[2:] == [g for g in dict.fromkeys(i.group for i in inds) if g not in names[:2]]
    tok = i18n.set_lang("en")  # 分组名翻译后照样认得
    try:
        en = md.series_payload(st, settings, None, NOW - timedelta(hours=24), NOW)
    finally:
        i18n.reset_lang(tok)
    assert [g["name"] for g in en["groups"]][:2] == ["Holding", "Commodities"]
    mv = {i["key"]: i for i in md.movers(st, settings, None, NOW - timedelta(hours=1), NOW)["items"]}
    assert mv["hold.MU"]["holding"] and not mv["wti"]["holding"]


def test_market_end_includes_holdings_after_hours(settings):
    """周五：期货美东 17:00 收，个股盘后到 20:00 → 截到 20:00。"""
    st = weekend_store()
    fri_8pm = datetime(2026, 10, 31, 0, 0, tzinfo=UTC)  # 周五 20:00 美东
    st.upsert("MU", walk(FRI_CLOSE - timedelta(days=1), fri_8pm, 100.0, 0.0005, 42))
    assert md.market_end(st, settings, SAT) == fri_8pm
    d = md.series_payload(st, settings, None, *md.resolve_window("24h", SAT, settings.tz, anchor=fri_8pm)[:2])
    items = {i["key"]: i for g in d["groups"] for i in g["items"]}
    assert items["hold.MU"]["points"] and items["wti"]["points"]


def test_off_hours_etf_gets_etf_tag(settings):
    from tickersentinel.config import MacroIndicator

    settings.macro.indicators.append(MacroIndicator(key="sox", name="费城半导体", symbol="^SOX", group="股指", kind="level",
                                                    off_hours_symbol="SOXX", off_hours_name="半导体ETF（SOXX）"))
    st = BarStore(":memory:")
    st.upsert("SOXX", walk(NOW - timedelta(days=3), NOW, 300.0, 0.0005, 43))
    d = md.series_payload(st, settings, MarketCalendar("XNYS"), NOW - timedelta(days=2), NOW)
    sox = next(i for g in d["groups"] for i in g["items"] if i["key"] == "sox")
    assert sox["futures"] and sox["sub_tag"] == "ETF" and sox["symbol"] == "SOXX" and sox["name"] == "半导体ETF（SOXX）"
    assert md.sub_tag("ES=F") == "期货"


async def test_macro_page_has_compare_controls(settings):
    ctx = make_ctx(settings, now=NOW, bars=seeded_store())
    async with client(ctx) as c:
        html = (await c.get("/macro")).text
    assert 'data-layout="compare"' in html and 'id="cmp-picks"' in html and 'data-norm="sigma"' in html
    assert "叠在一起" not in html
    # 两种对比方式：双轴（默认，带相关与领先滞后）和多变量；各自的控件和说明只在自己的方式下显示
    assert 'data-cmode="dual" class="on"' in html and 'data-cmode="multi"' in html
    assert 'id="cmp-swap"' in html and 'id="cmp-stats"' in html
    assert html.count('data-cmode-only="dual"') == 3 and html.count('data-cmode-only="multi"') == 2


def test_macro_charts_draw_no_alert_arrows():
    """宏观页的图（趋势小图、对比图）都不画异动箭头（2026-11-07 用户要求）；异动只列在右侧。"""
    from pathlib import Path

    import tickersentinel.web as web

    js = (Path(web.__file__).parent / "static" / "js" / "macro.js").read_text(encoding="utf-8")
    assert "createSeriesMarkers" not in js and "setMarkers" not in js


def test_macro_js_review_fixes_are_in_place():
    """宏观页前端（没有浏览器测试，只核对关键写法）：frontmacro-1～5、webdata-2 的拖选起止。"""
    import re
    from pathlib import Path

    import tickersentinel.web as web

    js = (Path(web.__file__).parent / "static" / "js" / "macro.js").read_text(encoding="utf-8")
    # 1：双轴清空过（""）也写进网址，刷新后仍是双轴
    assert 'if (dp !== null) params.set("dual", dp)' in js and 'if (dp) params.set("dual"' not in js
    # 2：双轴读数不用纵轴刻度的位数
    assert "function dualReading(it, v) {" in js and "fmtValue(v, it.kind, digits) + (ch" not in js
    assert not re.search(r"dualReading\([^)]*digits", js)
    # 3：收益率曲线（Lightweight Charts）用 remove() 释放
    body = js[js.index("function destroy(list)"):js.index("// ───── 趋势小图")]
    assert "o.chart.remove()" in body and 'typeof o.chart.dispose === "function"' in body
    # 4：跨天的窗口里小图十字线带日期
    hover = js[js.index("function showHover(o, t)"):js.index("function syncHover(")]
    assert "wall(at, withDate)" in hover and "wall(t, withDate)" in hover
    # 5：趋势取不到时不改视图、不写浏览器；过期响应丢掉
    load = js[js.index("function loadAll()"):js.index("function loadCurve()")]
    assert "setLayout(" not in load and "seq !== S.seriesSeq" in load and "seriesBox()" in load
    # webdata-2：点画在 K 线自己的时间，拖选起止不再按步长平移
    mq = js[js.index("function moversQuery()"):js.index("function loadMovers()")]
    assert "var from = S.sel.from + 60, to = S.sel.to;" in mq and "step" not in mq.split("var from")[1]


# ───────── 双轴对比图：相关与领先滞后 ─────────


def follower(lead: pd.DataFrame, lag_min: int, beta: float, noise: float, seed: int, base: float) -> pd.DataFrame:
    """跟着 lead 走、晚 lag_min 分钟的价格序列：r_b(t) = beta · r_a(t − lag) + 噪声。"""
    ra = np.diff(np.log(lead["close"].to_numpy()), prepend=np.log(lead["close"].iloc[0]))
    rng = np.random.default_rng(seed)
    rb = beta * np.roll(ra, lag_min) + rng.normal(0, noise, len(ra))
    rb[:lag_min] = 0
    close = base * np.exp(np.cumsum(rb))
    return pd.DataFrame({"open": close, "high": close, "low": close, "close": close, "volume": 1.0}, index=lead.index)


def test_step_changes_skip_gaps_and_use_bp_for_yields():
    idx = pd.DatetimeIndex([datetime(2026, 10, 28, 14, m, tzinfo=UTC) for m in (0, 5, 10, 30, 35)])
    s = pd.Series([4.00, 4.01, 4.03, 4.10, 4.11], index=idx)
    d = md.step_changes(s, "yield")
    assert list(d.index) == [idx[1], idx[2], idx[4]]  # 10 → 30 中间没成交，不算一次变化
    assert d.to_numpy() == pytest.approx([1.0, 2.0, 1.0])
    p = md.step_changes(pd.Series([100.0, 101.0], index=idx[:2]), "price")
    assert p.iloc[0] == pytest.approx(np.log(1.01) * 100)


@pytest.mark.parametrize("lag", [10, -15])
def test_lead_lag_finds_who_moves_first(lag):
    start = NOW - timedelta(days=2)
    a = walk(start, NOW, 80.0, 0.0006, 11)
    if lag > 0:  # a 先动，b 晚 lag 分钟跟上
        b = follower(a, lag, 0.9, 0.0002, 12, 4000.0)
    else:  # b 先动，a 晚 |lag| 分钟跟上
        b, a = a, follower(a, -lag, 0.9, 0.0002, 12, 4000.0)
    st = md.lead_lag(md.step_changes(a["close"], "price"), md.step_changes(b["close"], "price"))
    assert st["lead_min"] == lag
    assert st["best"]["lag_min"] == lag and st["best"]["r"] > 0.8
    assert abs(st["r"]) < 0.3  # 同期几乎不相关：真正的联系在错开的那几分钟


def test_lead_lag_independent_series_have_no_lead():
    start = NOW - timedelta(days=2)
    a, b = walk(start, NOW, 80.0, 0.0006, 21), walk(start, NOW, 4000.0, 0.0006, 22)
    st = md.lead_lag(md.step_changes(a["close"], "price"), md.step_changes(b["close"], "price"))
    assert st["lead_min"] is None and abs(st["r"]) < 0.1 and not st["significant"]
    assert len(st["lags"]) == 2 * md.PAIR_MAX_LAG + 1


def test_lead_lag_contemporaneous_link_is_not_called_a_lead():
    start = NOW - timedelta(days=2)
    a = walk(start, NOW, 80.0, 0.0006, 31)
    b = follower(a, 0, -0.8, 0.0003, 32, 20.0)  # 同时反向动（像 VIX 和标普）
    st = md.lead_lag(md.step_changes(a["close"], "price"), md.step_changes(b["close"], "level"))
    assert st["lead_min"] is None and st["best"]["lag_min"] == 0 and st["r"] < -0.8 and st["significant"]


def test_lead_lag_too_few_overlapping_pairs():
    a = walk(NOW - timedelta(hours=1), NOW, 80.0, 0.0006, 41)
    b = walk(NOW - timedelta(hours=1), NOW, 80.0, 0.0006, 42)
    st = md.lead_lag(md.step_changes(a["close"], "price"), md.step_changes(b["close"], "price"))
    assert st["r"] is None and st["n"] < md.PAIR_MIN_N and st["lead_min"] is None


def pair_store() -> BarStore:
    st = BarStore(":memory:")
    start = NOW - timedelta(days=3)
    cl = walk(start, NOW, 80.0, 0.0006, 51)
    st.upsert("CL=F", cl)
    st.upsert("GC=F", follower(cl, 10, 0.9, 0.0002, 52, 4000.0))
    return st


def test_pair_payload_summary_names_the_leader(settings):
    st = pair_store()
    d = md.pair_payload(st, settings, None, NOW - timedelta(hours=24), NOW, "wti", "gold")
    assert d["a"]["name"] == "WTI原油" and d["b"]["symbol"] == "GC=F"
    assert d["lead_min"] == 10 and d["n"] > 200
    assert d["summary"][1].startswith("WTI原油 领先 黄金 约 10 分钟")
    d2 = md.pair_payload(st, settings, None, NOW - timedelta(hours=24), NOW, "gold", "wti")
    assert d2["lead_min"] == -10 and d2["summary"][1].startswith("WTI原油 领先 黄金")
    with pytest.raises(KeyError):
        md.pair_payload(st, settings, None, NOW - timedelta(hours=24), NOW, "wti", "nope")
    # 一边没数据：说清楚算不出
    d3 = md.pair_payload(st, settings, None, NOW - timedelta(hours=24), NOW, "wti", "silver")
    assert d3["r"] is None and "算不出相关" in d3["summary"][0]


async def test_api_pair(settings):
    st = pair_store()
    ctx = make_ctx(settings, now=NOW, bars=st)
    async with client(ctx) as c:
        r = await c.get("/api/macro/pair?a=wti&b=gold&window=24h&live=1")
        assert r.status_code == 200 and r.json()["lead_min"] == 10
        # 拖选一段：和“谁动了”一样传本地时间的 start / end
        e = NOW.astimezone(settings.tz).replace(tzinfo=None)
        q = f"start={(e - timedelta(hours=6)).isoformat()}&end={e.isoformat()}"
        r = await c.get(f"/api/macro/pair?a=wti&b=gold&{q}")
        assert r.status_code == 200 and 50 < r.json()["n"] <= 72
        assert (await c.get("/api/macro/pair?a=wti&b=nope&window=24h")).status_code == 404
        assert (await c.get("/api/macro/pair?a=wti&window=24h")).status_code == 422


def test_lead_lag_rarely_claims_a_lead_for_unrelated_series():
    """24 个非零滞后里挑最强的是多重比较：毫不相干的两条随机游走，“谁领先”的误报要在 5% 上下（只用 2/√n 时有两三成）。"""
    start = NOW - timedelta(hours=24)
    false = 0
    for k in range(60):
        a, b = walk(start, NOW, 80.0, 0.001, 100 + 2 * k), walk(start, NOW, 80.0, 0.001, 101 + 2 * k)
        false += md.lead_lag(md.step_changes(a["close"], "price"), md.step_changes(b["close"], "price"))["lead_min"] is not None
    assert false <= 6


def test_pair_payload_empty_left_side_and_flat_side(settings):
    st = pair_store()
    # 左边没有数据（以前左边空的时候平移 RangeIndex 报 TypeError → 500）
    d = md.pair_payload(st, settings, None, NOW - timedelta(hours=24), NOW, "silver", "wti")
    assert d["r"] is None and "算不出相关" in d["summary"][0]
    # 一边一直不动：说它没动，不说“配对太少”
    idx = pd.date_range(NOW - timedelta(hours=24), NOW, freq="1min", tz=UTC, inclusive="left")
    st.upsert("SI=F", pd.DataFrame({"open": 30.0, "high": 30.0, "low": 30.0, "close": 30.0, "volume": 1.0}, index=idx))
    d = md.pair_payload(st, settings, None, NOW - timedelta(hours=24), NOW, "silver", "wti")
    assert d["r"] is None and d["summary"][0].startswith("白银这段时间没有变动") and "至少要" not in d["summary"][0]


def test_pair_payload_uses_the_plotted_symbol(settings):
    """拖选的一段落在一个美股盘中时，按这一段挑会换成现货；网页传来图上那条线的代码（期货），统计按它算、按它起名。"""
    st = pair_store()
    start = NOW - timedelta(days=3)
    es = walk(start, NOW, 6800.0, 0.0005, 61)
    st.upsert("ES=F", es)
    st.upsert("^GSPC", walk(start, NOW, 6800.0, 0.0005, 62))
    cal = MarketCalendar("XNYS")
    a, b = NOW - timedelta(hours=3), NOW  # 同一个盘中：pick_symbol 会挑现货
    assert md.pick_symbol(next(i for i in md.indicators(settings) if i.key == "spx"), cal, a, b) == ("^GSPC", False)
    d = md.pair_payload(st, settings, cal, a, b, "spx", "wti", a_symbol="ES=F")
    assert d["a"]["symbol"] == "ES=F" and d["a"]["name"] == "标普期货"
    d = md.pair_payload(st, settings, cal, a, b, "spx", "wti", a_symbol="NOT-A-SYMBOL")  # 不是这个变量的代码：忽略
    assert d["a"]["symbol"] == "^GSPC"


async def test_market_end_runs_off_the_event_loop(settings, monkeypatch):
    """webdata-1：market_end 要拿 BarStore 的线程锁，路由里不能在事件循环线程上算（别的线程持锁时整个循环卡住）。"""
    import threading

    on_loop: list[bool] = []
    real = md.market_end

    def spy(*a, **kw):
        on_loop.append(threading.current_thread() is threading.main_thread())
        return real(*a, **kw)

    monkeypatch.setattr(md, "market_end", spy)
    ctx = make_ctx(settings, now=SAT, bars=weekend_store())
    async with client(ctx) as c:
        d = (await c.get("/api/macro/series?window=24h")).json()
        assert (await c.get("/api/macro/movers?window=24h")).status_code == 200
        assert (await c.get("/macro?window=5d&live=1")).status_code == 200
    assert d["anchored"] == FRI_CLOSE.isoformat()  # 结果不变
    assert on_loop and not any(on_loop)


def test_barstore_series_releases_lock_while_building_frames(monkeypatch):
    """webdata-1：series 只在查询时持锁，建 DataFrame 时别的线程（采集、last_ts）拿得到锁。"""
    import tickersentinel.barstore as bs

    st = seeded_store()
    held: list[bool] = []
    real_df = pd.DataFrame

    class Spy:
        def __getattr__(self, name):
            return getattr(pd, name)

        @staticmethod
        def DataFrame(*a, **kw):  # noqa: N802
            got = st._lock.acquire(blocking=False)
            held.append(not got)
            if got:
                st._lock.release()
            return real_df(*a, **kw)

    monkeypatch.setattr(bs, "pd", Spy())
    out = st.series(["^TNX", "CL=F"], NOW - timedelta(days=1), NOW)
    assert set(out) == {"^TNX", "CL=F"} and len(out["CL=F"]) > 1000
    assert held and not any(held)
