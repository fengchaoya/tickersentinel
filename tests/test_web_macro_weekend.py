"""宏观页的“周末”窗口（决策 27，web/macro_data.py、web/pages/macro.py）：周末合约按 log 比例接上（只补超过 20 小时的空档）、
窗口范围、休市中默认“周末”、没有周末来源的标出来、持仓也接、“谁动了”按日波动排、24 小时视图里的“周末合约 vs 实际跳空”。
全部离线（合成的 K 线写进内存库）。"""

from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("fastapi")

from tickersentinel.barstore import PERP_SOURCE, BarStore  # noqa: E402
from tickersentinel.market_calendar import MarketCalendar  # noqa: E402
from tickersentinel.timeutil import ET, UTC  # noqa: E402
from tickersentinel.web import macro_data as md  # noqa: E402
from tickersentinel.web.alerts_chart import shift  # noqa: E402
from tickersentinel.weekend import last_closure, weekend_moves, weekend_proxies  # noqa: E402

from web_support import client, make_ctx  # noqa: E402


def et(*a) -> datetime:
    return datetime(*a, tzinfo=ET)


FRI_CLOSE = et(2026, 12, 18, 16)  # 休市前最后一个交易日的收盘
REOPEN = et(2026, 12, 20, 20)  # 周日 20:00 美东：美股夜盘
SAT = et(2026, 12, 19, 12)  # 休市中
MON = et(2026, 12, 21, 10)  # 重开以后
WED = et(2026, 12, 23, 12)
HIST = et(2026, 11, 16, 0)  # 30 多天的历史：日波动要约 20 个交易日


def cme(t: pd.Timestamp) -> bool:
    """CME 期货：周日 18:00 开到周五 17:00，平日每天 17:00–18:00 停 1 小时。"""
    e = t.tz_convert(ET)
    wd, h = e.weekday(), e.hour
    if wd == 5:
        return False
    if wd == 6:
        return h >= 18
    if wd == 4:
        return h < 17
    return h != 17


def krx(t: pd.Timestamp) -> bool:
    """首尔正规时段：平日 00:00–06:30 UTC（平日夜里约 17.5 小时没数据）。"""
    return t.weekday() < 5 and (t.hour < 6 or (t.hour == 6 and t.minute < 30))


def us_ext(t: pd.Timestamp) -> bool:
    e = t.tz_convert(ET)
    return e.weekday() < 5 and 4 <= e.hour < 20


def vix_hours(t: pd.Timestamp) -> bool:
    e = t.tz_convert(ET)
    return e.weekday() < 5 and (9, 30) <= (e.hour, e.minute) < (16, 15)


def walk(start: datetime, end: datetime, base: float, sigma: float, seed: int, open_fn=None, freq: str = "5min") -> pd.DataFrame:
    idx = pd.date_range(start.astimezone(UTC), end.astimezone(UTC), freq=freq, inclusive="left")
    if open_fn is not None:
        idx = idx[np.array([open_fn(t) for t in idx], dtype=bool)]
    px = base * np.exp(np.cumsum(np.random.default_rng(seed).normal(0, sigma, len(idx))))
    return pd.DataFrame({"open": px, "high": px, "low": px, "close": px, "volume": 1.0}, index=idx)


def drift(start: datetime, end: datetime, base: float, total: float, freq: str = "5min") -> pd.DataFrame:
    """合约：从 base 线性（对数）走到 base·e^total，7×24 小时都有。"""
    idx = pd.date_range(start.astimezone(UTC), end.astimezone(UTC), freq=freq, inclusive="left")
    px = base * np.exp(np.linspace(0, total, len(idx)))
    return pd.DataFrame({"open": px, "high": px, "low": px, "close": px, "volume": 1.0}, index=idx)


def store(*, until: datetime = SAT, contracts: bool = True) -> BarStore:
    """标普期货（CME 时段）、KOSPI（首尔时段）、MU（美股盘前盘后）、VIX（只有盘中）、比特币（7×24），到 until；
    合约 xyz:SP500（+0.2%）、xyz:KR200（+4%）、xyz:MU（−1.5%）只在这段休市的采集时段（周五 00:00 到周日 22:00 美东）。"""
    st = BarStore(":memory:")
    st.upsert("ES=F", walk(HIST, until, 7000.0, 0.0005, 1, cme))
    st.upsert("^KS11", walk(HIST, until, 5000.0, 0.0005, 2, krx))
    st.upsert("MU", walk(HIST, until, 800.0, 0.001, 3, us_ext))
    st.upsert("^VIX", walk(HIST, until, 17.0, 0.002, 4, vix_hours))
    st.upsert("BTC-USD", walk(HIST, until, 90000.0, 0.001, 5))
    if contracts:
        lo, hi = et(2026, 12, 18, 0), min(until, et(2026, 12, 20, 22))
        st.upsert("xyz:SP500", drift(lo, hi, 7000.0, 0.002), source=PERP_SOURCE)
        st.upsert("xyz:KR200", drift(lo, hi, 700.0, 0.04), source=PERP_SOURCE)
        st.upsert("xyz:MU", drift(lo, hi, 800.0, -0.015), source=PERP_SOURCE)
    return st


def items_of(payload) -> dict:
    return {i["key"]: i for g in payload["groups"] for i in g["items"]}


# ───────── splice：log 模式、20 小时门槛 ─────────


def test_splice_log_mode_fills_only_weekend_gaps():
    """CME 每天停 1 小时、KOSPI 平日夜里（约 17.5 小时）都不补；周末（> 20 小时）补，值 = 锚点 × 合约的比例。"""
    lo, hi = et(2026, 12, 7), et(2026, 12, 18, 12)
    perp = drift(lo, hi, 100.0, 0.05)["close"]
    for open_fn, seed in ((cme, 1), (krx, 2)):
        y = walk(lo, hi, 50.0, 0.001, seed, open_fn)["close"]
        out, mark = md.splice(y, perp, 1.0, mode="log", min_gap=md.WEEKEND_GAP)
        filled = out[mark]
        assert len(filled) and not mark[y.index].any()  # 真实数据原样保留
        days = {t.tz_convert(ET).weekday() for t in filled.index}
        assert days <= {4, 5, 6, 0}  # 只在 12-11 周五收盘后到周一开盘前
        assert all(et(2026, 12, 11) <= t <= et(2026, 12, 14, 12) for t in filled.index)
        # log：锚点（空档前最后一根）× 合约从锚点起的比例
        t = filled.index[len(filled) // 2]
        a = y[y.index < t].index[-1]
        assert filled[t] == pytest.approx(y[a] * perp[t] / perp[perp.index <= a].iloc[-1])
    # 默认 diff 模式、默认门槛：照旧（平日夜里也补）
    y = walk(lo, hi, 50.0, 0.001, 2, krx)["close"]
    _, mark = md.splice(y, perp, 1.0)
    assert any(t.weekday() == 2 for t in mark[mark].index)


def test_splice_until_counts_an_open_ended_closure():
    """周六上午离周五收盘还不到 20 小时：按“到重开为止”算长短才补得上；不给 until 时不补。"""
    y = walk(et(2026, 12, 14), et(2026, 12, 18, 17), 7000.0, 0.0005, 1, cme)["close"]
    perp = drift(et(2026, 12, 18), et(2026, 12, 19, 10), 7000.0, 0.01)["close"]
    _, mark = md.splice(y, perp, 1.0, mode="log", min_gap=md.WEEKEND_GAP)
    assert not mark.any()
    out, mark = md.splice(y, perp, 1.0, mode="log", min_gap=md.WEEKEND_GAP, until=REOPEN)
    assert mark.any() and out[mark].index.min() > y.index[-1]


# ───────── 窗口 ─────────


def test_weekend_window_range(settings):
    cal = MarketCalendar()
    c = last_closure(cal, SAT)
    a, b, name = md.resolve_window("weekend", SAT, settings.tz, closure=c)
    assert (a, b, name) == (FRI_CLOSE - md.WEEKEND_BEFORE, SAT, "周末")
    c = last_closure(cal, WED)  # 重开以后：还是最近那段休市，截到重开后 3 小时
    assert md.resolve_window("weekend", WED, settings.tz, closure=c)[:2] == (FRI_CLOSE - timedelta(hours=2), REOPEN + timedelta(hours=3))
    assert md.resolve_window("weekend", WED, settings.tz)[2] == "24 小时"  # 算不出休市：退回 24 小时


async def test_page_defaults_to_weekend_while_closed_with_contract_data(settings):
    async with client(make_ctx(settings, now=SAT.astimezone(UTC), bars=store())) as c:
        html = (await c.get("/macro")).text
        assert 'data-query="window=weekend"' in html and 'data-weekend="1"' in html
        assert "周末合约折算" in html and "不是标的本身的成交" in html and ">周末<" in html
        d = (await c.get("/api/macro/series")).json()  # 接口不带 window 时同样默认
        assert d["window"] == "weekend" and d["weekend"]["closed"] is True
        assert d["start"] == (FRI_CLOSE - timedelta(hours=2)).astimezone(UTC).isoformat()
        # 读者切回 24 小时：照旧截到周五收盘
        html24 = (await c.get("/macro?window=24h")).text
        assert 'data-query="window=24h"' in html24 and "周末合约折算" not in html24
    async with client(make_ctx(settings, now=SAT.astimezone(UTC), bars=store(contracts=False))) as c:
        assert 'data-query="window=24h"' in (await c.get("/macro")).text  # 没有合约数据：不默认周末
    async with client(make_ctx(settings, now=WED.astimezone(UTC), bars=store(until=WED))) as c:
        assert 'data-query="window=24h"' in (await c.get("/macro")).text  # 平日：默认 24 小时
        d = (await c.get("/api/macro/series?window=weekend")).json()  # 重开以后还能看最近那段休市
        assert d["window"] == "weekend" and d["weekend"]["closed"] is False
        assert d["end"] == (REOPEN + timedelta(hours=3)).astimezone(UTC).isoformat()


# ───────── 三类变量 ─────────


def test_weekend_series_splices_contracts_and_flags_the_rest(settings):
    st, cal = store(), MarketCalendar()
    c = last_closure(cal, SAT)
    a, b, _ = md.resolve_window("weekend", SAT, settings.tz, closure=c)
    d = md.series_payload(st, settings, cal, a, b, weekend=c)
    it = items_of(d)
    moves = weekend_moves(st, c, b, weekend_proxies(settings))
    spx, kospi, mu = it["spx"], it["memory.kospi"], it["hold.MU"]
    assert spx["symbol"] == "ES=F" and spx["weekend_status"] == "contract" and spx["weekend_proxy"] == "xyz:SP500"
    for item, sym in ((spx, "ES=F"), (kospi, "^KS11"), (mu, "MU")):  # 持仓一样接
        m = moves[sym]
        assert item["weekend"] and item["value_weekend"] and item["value_implied"]
        assert item["base"] == pytest.approx(m.anchor)  # 较起点 = 较休市前最后一根（锚点）
        assert item["value"] == pytest.approx(m.implied)  # 和 weekend_moves 同一口径
        assert item["change"] == pytest.approx(m.pct) and item["weekend_pct"] == pytest.approx(m.pct, abs=1e-4)
        assert min(p[0] for p in item["weekend"]) >= shift(m.anchor_ts, settings.tz)  # 点线从锚点接起
        assert all(p[0] <= shift(m.anchor_ts, settings.tz) for p in item["points"])  # 真实的点止于休市前
    assert not kospi["points"]  # KOSPI 周五 01:30（美东）就收了，窗口里全是合约折算
    # 合约从周五 00:00 到现在（周六 12:00，36 小时）对数涨 4%：KOSPI 收盘（周五 01:25 那根）到 11:55 那根是 34.5 小时
    assert kospi["change"] == pytest.approx((np.exp(0.04 * 34.5 / (36 - 5 / 60)) - 1) * 100, abs=0.01)
    # 没有周末来源：标出来、不编线，只显示休市前的值
    vix = it["vix"]
    assert vix["weekend_status"] == "none" and vix["weekend"] == [] and vix["points"]
    assert vix["value"] == vix["base"] and vix["change"] == 0 and not vix["value_implied"]
    assert it["memory.krw"]["weekend_status"] == "none" and it["memory.krw"]["points"] == []
    # 24 小时交易的：照常，较休市前的收盘
    btc = it["btc"]
    assert btc["weekend_status"] == "crypto" and btc["weekend"] == [] and btc["points"][-1][0] > shift(FRI_CLOSE, settings.tz)
    # 有合约、但这段休市没有数据
    st2 = store(contracts=False)
    it2 = items_of(md.series_payload(st2, settings, cal, a, b, weekend=c))
    assert it2["spx"]["weekend_status"] == "missing" and it2["spx"]["weekend"] == []


def test_normal_views_never_splice_weekend_points(settings):
    st, cal = store(until=MON), MarketCalendar()
    d = md.series_payload(st, settings, cal, et(2026, 12, 18, 9), MON)
    for i in items_of(d).values():
        assert i["weekend"] == [] and i["weekend_status"] is None and i["weekend_note"] is None  # 没要 notes


# ───────── 谁动了 ─────────


async def test_weekend_movers_rank_by_daily_sigma_and_only_weekend_data(settings):
    async with client(make_ctx(settings, now=SAT.astimezone(UTC), bars=store())) as c:
        mv = (await c.get("/api/macro/movers?window=weekend")).json()
        a = (FRI_CLOSE - timedelta(hours=2)).astimezone(settings.tz).replace(tzinfo=None).isoformat(timespec="minutes")
        b = SAT.astimezone(settings.tz).replace(tzinfo=None).isoformat(timespec="minutes")
        sel = (await c.get("/api/macro/movers", params={"start": a, "end": b, "wk": "1"})).json()
        plain = (await c.get("/api/macro/movers", params={"start": a, "end": b})).json()
    assert mv["mode"] == "weekend"
    keys = [i["key"] for i in mv["items"]]
    assert set(keys) == {"spx", "memory.kospi", "hold.MU", "btc"}  # VIX、韩元这些周末没有数据的不排
    assert keys[0] == "memory.kospi"  # +3.9%，是平常一天波动的好几倍
    by = {i["key"]: i for i in mv["items"]}
    assert by["memory.kospi"]["z"] > 3 and abs(by["spx"]["z"]) < 1
    assert all(i["basis"] == "daily" for i in mv["items"])
    assert by["spx"]["implied"] and by["spx"]["contract"] == "xyz:SP500" and not by["btc"]["implied"]
    # 日波动只用真实数据：标普期货 5 分钟 σ 0.05%、每天约 23 小时 → 一天约 0.8%
    assert 0.5 < by["spx"]["sigma_daily"] < 1.2
    assert sel["mode"] == "weekend" and {i["key"] for i in sel["items"]} == set(keys)  # 拖选一段（wk=1）：周末口径
    assert "mode" not in plain  # 不带 wk：平常的口径


def test_daily_sigma_needs_enough_days():
    s = walk(et(2026, 12, 1), et(2026, 12, 5), 100.0, 0.001, 1)["close"]
    assert md.daily_sigma(s, "price") is None
    s = walk(HIST, et(2026, 12, 18), 100.0, 0.001, 1)["close"]
    sd = md.daily_sigma(s, "price")
    assert sd is not None and 1.2 < sd < 2.3  # 5 分钟 σ 0.1%、一天 288 根 → 约 0.1% × √288 ≈ 1.7%


# ───────── 24 小时视图里的“周末合约 vs 实际跳空” ─────────


async def test_reopen_note_in_24h_view(settings):
    async with client(make_ctx(settings, now=MON.astimezone(UTC), bars=store(until=MON))) as c:
        d = (await c.get("/api/macro/series?window=24h")).json()
        five = (await c.get("/api/macro/series?window=5d")).json()
        month = (await c.get("/api/macro/series?window=1m")).json()
    it = items_of(d)
    assert d["reopen"] and d["reopen"]["first"] == "2026-12-19"
    spx = it["spx"]["weekend_note"]
    # 合约 70 小时涨 0.2%：周五 16:55 那根（期货最后一根）到周日 18:00 重开前是 49 小时
    assert spx["contract"] == "xyz:SP500" and spx["pct"] == pytest.approx(0.2 * 49 / 70, abs=0.005)
    assert spx["reopen_pct"] is not None
    assert it["hold.MU"]["weekend_note"]["pct"] < 0  # 持仓也有
    assert it["vix"]["weekend_note"] is None and it["btc"]["weekend_note"] is None
    assert all(i["weekend"] == [] for i in it.values())  # 不接合约的点
    assert items_of(five)["spx"]["weekend_note"] is not None
    assert all(i["weekend_note"] is None for i in items_of(month).values())  # 只给 24 小时 / 5 天


# ───────── 审查修复（2026-12-24）─────────


async def test_weekend_view_after_reopen_shows_us_holding_gap_at_monday_premarket(settings):
    """窗口止于周日 23:00，美股持仓的重开却是周一 04:00 的盘前：周末涨跌和实际跳空按现在算，窗口之外的重开也给出来。"""
    async with client(make_ctx(settings, now=MON.astimezone(UTC), bars=store(until=MON))) as c:
        d = (await c.get("/api/macro/series?window=weekend")).json()
        mv = (await c.get("/api/macro/movers?window=weekend")).json()
    mu = items_of(d)["hold.MU"]
    assert mu["weekend_status"] == "contract" and mu["reopen_pct"] is not None
    assert next(i for i in mv["items"] if i["key"] == "hold.MU")["reopen_pct"] is not None


async def test_friday_evening_still_defaults_to_24h(settings):
    """周五收盘后到美股盘后结束、CME 17:00 前都还在交易：休市第一天 00:00 之前照常默认 24 小时。"""
    fri = et(2026, 12, 18, 18, 30)
    async with client(make_ctx(settings, now=fri.astimezone(UTC), bars=store(until=fri))) as c:
        assert 'data-query="window=24h"' in (await c.get("/macro")).text


def test_single_weekday_holiday_is_not_a_weekend(settings, calendar):
    """感恩节（单独一天）不默认“周末”，也不在 24 小时视图里写“周末合约”（和周末简报的 min_days 一致）。"""
    from tickersentinel.weekend import current_closure

    thu = et(2026, 11, 26, 12)
    c = current_closure(calendar, thu)
    assert c is not None and len(c.days) == 1
    assert md.weekend_default(c, settings, thu) is False
    assert md.latest_reopened(calendar, et(2026, 11, 25, 9), et(2026, 11, 27, 12), settings.briefs.weekend.min_days) is None
    sat = et(2026, 12, 19, 1)
    assert md.weekend_default(current_closure(calendar, sat), settings, sat) is True


def test_no_proxy_variable_that_already_reopened_is_not_greyed(settings):
    """没有周末来源的变量（VIX）：休市中“周末无交易”；窗口里已经有重开后的真实成交时改标 reopened。"""
    cal = MarketCalendar()
    c = last_closure(cal, MON)
    st = store(until=MON)
    st.upsert("^VIX", walk(et(2026, 12, 20, 18), et(2026, 12, 20, 23), 18.0, 0.002, 9))  # 假设它周日晚上开了
    d = md.series_payload(st, settings, cal, *md.weekend_window(c, MON), weekend=c, now=MON)
    assert items_of(d)["vix"]["weekend_status"] == "reopened"
    d = md.series_payload(store(), settings, cal, *md.weekend_window(c, SAT), weekend=c, now=SAT)
    assert items_of(d)["vix"]["weekend_status"] == "none"
