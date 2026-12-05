"""行情源组合：主源 + Alpaca 兜底（实时 IEX / 历史 SIP）、日线官方收盘价、SIP 的 15 分钟限制、装配。全部离线。"""

from datetime import timedelta

import httpx
import pandas as pd
import pytest

from tickersentinel.config import Secrets
from tickersentinel.models import Quote
from tickersentinel.sources import build_price_source
from tickersentinel.sources.base import PriceSource, SourceError
from tickersentinel.sources.prices_alpaca import SIP_DELAY, AlpacaPriceSource, leaves
from tickersentinel.sources.prices_routing import FallbackPriceSource, OfficialCloseSource, apply_official_closes
from tickersentinel.sources.prices_yfinance import YFinancePriceSource
from tickersentinel.timeutil import utcnow

from conftest import utc


def bars(*closes, start="2026-10-22 13:30"):
    idx = pd.date_range(pd.Timestamp(start, tz="UTC"), periods=len(closes), freq="1min")
    return pd.DataFrame({"close": list(closes), "volume": [100.0] * len(closes)}, index=idx)


def daily(**closes):
    idx = pd.DatetimeIndex([pd.Timestamp(d) for d in closes["days"]])
    df = pd.DataFrame({"close": closes["close"]}, index=idx)
    if "adj" in closes:
        df["adj_close"] = closes["adj"]
    return df


class Fake(PriceSource):
    def __init__(self, name, intraday=None, daily_=None, error=None, quotes=None):
        self.name = name
        self.intraday = intraday or {}
        self.daily_ = daily_ or {}
        self.error = error
        self.quotes = quotes or {}
        self.calls = []
        self.closed = 0

    async def intraday_bars(self, symbols, start, end=None, *, prepost=False):
        self.calls.append(("intraday", tuple(symbols), end))
        if self.error:
            raise self.error
        return {s: self.intraday[s] for s in symbols if s in self.intraday}

    async def daily_bars(self, symbols, lookback_days):
        self.calls.append(("daily", tuple(symbols)))
        if self.error:
            raise self.error
        return {s: self.daily_[s] for s in symbols if s in self.daily_}

    async def latest_quotes(self, symbols):
        self.calls.append(("quotes", tuple(symbols)))
        if self.error:
            raise self.error
        return {s: self.quotes[s] for s in symbols if s in self.quotes}

    async def aclose(self):
        self.closed += 1


async def test_fallback_fills_missing_symbols_and_uses_sip_for_old_requests():
    yf = Fake("yfinance", intraday={"MU": bars(1, 2)})
    iex = Fake("alpaca-iex", intraday={"SKHY": bars(5)})
    sip = Fake("alpaca-sip", intraday={"SKHY": bars(6)})
    src = FallbackPriceSource(yf, iex, history=sip)
    now = utcnow()
    out = await src.intraday_bars(["MU", "SKHY"], start=now - timedelta(minutes=10))  # 最近 15 分钟：缺的 SKHY 由 IEX 补
    assert list(out["MU"]["close"]) == [1, 2] and list(out["SKHY"]["close"]) == [5]
    assert iex.calls == [("intraday", ("SKHY",), None)] and sip.calls == []
    old_end = now - SIP_DELAY - timedelta(minutes=1)  # 15 分钟以前的（基线、回放）：由 SIP 补
    out = await src.intraday_bars(["MU", "SKHY"], start=now - timedelta(days=5), end=old_end)
    assert list(out["SKHY"]["close"]) == [6] and sip.calls == [("intraday", ("SKHY",), old_end)]
    # 都有就不打扰兜底
    yf.intraday["SKHY"] = bars(9)
    n = len(iex.calls)
    await src.intraday_bars(["MU", "SKHY"], start=now - timedelta(hours=1))
    assert len(iex.calls) == n


async def test_fallback_when_primary_fails_and_error_when_both_fail():
    yf = Fake("yfinance", error=SourceError("Yahoo 429"))
    iex = Fake("alpaca-iex", intraday={"MU": bars(3)}, quotes={"MU": Quote("MU", 100.0, 98.0)})
    src = FallbackPriceSource(yf, iex)
    out = await src.intraday_bars(["MU"], start=utcnow() - timedelta(hours=1))
    assert list(out["MU"]["close"]) == [3]
    assert (await src.latest_quotes(["MU"]))["MU"].price == 100.0
    iex.error = SourceError("401")
    with pytest.raises(SourceError, match="主源与兜底都失败"):
        await src.intraday_bars(["MU"], start=utcnow() - timedelta(hours=1))
    # 主源正常、只是兜底也没有那个代码：照常返回主源有的
    yf.error, yf.intraday = None, {"MU": bars(1)}
    out = await src.intraday_bars(["MU", "XYZ"], start=utcnow() - timedelta(hours=1))
    assert list(out) == ["MU"]


def test_official_closes_replace_close_only_on_common_days():
    prim = {"MU": daily(days=["2026-10-21", "2026-10-22", "2026-10-23"], close=[913.6, 855.9, 877.4], adj=[913.6, 855.9, 877.4]),
            "WDC": daily(days=["2026-10-22"], close=[340.0])}
    off = {"MU": daily(days=["2026-10-21", "2026-10-22"], close=[913.67, 856.49]),
           "SKHY": daily(days=["2026-10-22"], close=[131.69])}
    out = apply_official_closes(prim, off)
    assert list(out["MU"]["close"]) == [913.67, 856.49, 877.4]  # 当天还没有官方收盘：保留主源
    assert list(out["MU"]["adj_close"]) == [913.6, 855.9, 877.4]  # 其他列不动
    assert list(out["WDC"]["close"]) == [340.0] and list(out["SKHY"]["close"]) == [131.69]
    assert list(prim["MU"]["close"]) == [913.6, 855.9, 877.4]  # 不改调用方的数据


async def test_official_close_source_degrades_to_primary():
    inner = Fake("yfinance", daily_={"MU": daily(days=["2026-10-22"], close=[855.9])}, intraday={"MU": bars(1)})
    sip = Fake("alpaca-sip", daily_={"MU": daily(days=["2026-10-22"], close=[856.49])})
    src = OfficialCloseSource(inner, sip)
    assert list((await src.daily_bars(["MU"], 10))["MU"]["close"]) == [856.49]
    sip.error = SourceError("down")
    assert list((await src.daily_bars(["MU"], 10))["MU"]["close"]) == [855.9]
    inner.error, sip.error = SourceError("yahoo down"), None
    assert list((await src.daily_bars(["MU"], 10))["MU"]["close"]) == [856.49]  # 主源坏了：官方日线顶上
    sip.error = SourceError("down")
    with pytest.raises(SourceError):
        await src.daily_bars(["MU"], 10)
    inner.error = None
    assert list((await src.intraday_bars(["MU"], utc(2026, 10, 22, 13)))["MU"]["close"]) == [1]  # 分钟线原样交给内层


async def test_sip_requests_never_ask_for_the_last_15_minutes():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.url.params))
        return httpx.Response(200, json={"bars": {}, "next_page_token": None})

    src = AlpacaPriceSource("id", "secret", feed="sip", client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    now = utcnow()
    await src.intraday_bars(["MU"], start=now - timedelta(days=1))
    end = pd.Timestamp(seen[0]["end"]).to_pydatetime()
    assert seen[0]["feed"] == "sip" and end <= now - SIP_DELAY + timedelta(seconds=1)
    assert await src.intraday_bars(["MU"], start=now - timedelta(minutes=5)) == {} and len(seen) == 1  # 全在 15 分钟内：不发请求
    await src.aclose()


async def test_build_price_source_wiring(settings):
    from tickersentinel.sources.prices_overnight import HyperliquidPriceSource, OvernightPriceSource

    settings.secrets = Secrets()
    wrapped = build_price_source(settings)  # 默认在外面包一层夜盘（Hyperliquid），白天的照旧
    assert isinstance(wrapped, OvernightPriceSource) and isinstance(wrapped.night, HyperliquidPriceSource)
    await wrapped.aclose()
    settings.sources.night.provider = "none"
    plain = build_price_source(settings)  # 没有 Alpaca key、不取夜盘：只有 yfinance
    assert isinstance(plain.us, YFinancePriceSource) and plain.us is plain.foreign
    settings.secrets = Secrets(alpaca_api_key_id="id", alpaca_api_secret_key="secret")
    src = build_price_source(settings)
    assert isinstance(src.us, OfficialCloseSource) and isinstance(src.us.inner, FallbackPriceSource)
    fb = src.us.inner
    assert isinstance(fb.primary, YFinancePriceSource) and fb.fallback.feed == "iex" and fb.history.feed == "sip"
    assert src.us.official is fb.history  # 官方收盘与历史兜底共用一个 SIP 客户端
    assert len(leaves(src)) == 3  # yfinance、IEX、SIP 各关一次
    await src.aclose()
    settings.sources.prices.fallback = "none"
    settings.sources.prices.official_closes = False
    assert isinstance(build_price_source(settings).us, YFinancePriceSource)


class RangeFake(Fake):
    """按请求的 [start, end] 截取分钟线（end 为空 = 到最后），像真实数据源那样。"""

    async def intraday_bars(self, symbols, start, end=None, *, prepost=False):
        self.calls.append(("intraday", tuple(symbols), start, end))
        if self.error:
            raise self.error
        out = {}
        for s in symbols:
            df = self.intraday.get(s)
            if df is None:
                continue
            df = df[df.index >= pd.Timestamp(start)]
            if end is not None:
                df = df[df.index <= pd.Timestamp(end)]
            if not df.empty:
                out[s] = df
        return out


def minute_bars(first, last, value):
    idx = pd.date_range(pd.Timestamp(first).ceil("min"), pd.Timestamp(last).floor("min"), freq="1min")
    return pd.DataFrame({"close": [float(value)] * len(idx), "volume": [1.0] * len(idx)}, index=idx)


async def test_segment_start_baseline_uses_sip_for_the_old_part_and_iex_only_for_the_tail():
    """段开始时估基线：请求 [前几段的开盘, seg.open≈现在)。主源失败时 15 分钟以前的用 SIP（04:00–20:00 完整），
    只有最近这一截用 IEX（审查 prices-2：原来只看 end，整段交给 IEX，盘前只剩 08:00 以后）。"""
    now = utcnow()
    start, end = now - timedelta(days=3), now - timedelta(seconds=30)
    yf = RangeFake("yfinance", error=SourceError("Yahoo 429"))
    sip = RangeFake("alpaca-sip", intraday={"MU": minute_bars(start, now - SIP_DELAY, 1)})
    iex = RangeFake("alpaca-iex", intraday={"MU": minute_bars(now - timedelta(hours=2), end, 2)})
    src = FallbackPriceSource(yf, iex, history=sip)
    mu = (await src.intraday_bars(["MU"], start=start, end=end))["MU"]
    assert len(sip.calls) == 1 and sip.calls[0][2] == start
    cut = sip.calls[0][3]
    assert now - SIP_DELAY - timedelta(seconds=5) <= cut <= now - SIP_DELAY + timedelta(seconds=5)
    assert len(iex.calls) == 1 and iex.calls[0][2] == cut and iex.calls[0][3] == end
    assert (mu.loc[mu.index <= pd.Timestamp(cut), "close"] == 1).all()  # 15 分钟以前：SIP
    assert (mu.loc[mu.index > pd.Timestamp(cut), "close"] == 2).all()  # 最近一截：IEX
    assert (mu["close"] == 2).sum() >= 14
    assert mu.index.is_monotonic_increasing and not mu.index.duplicated().any()
    assert mu.index[0] <= pd.Timestamp(start) + timedelta(minutes=1)  # 从头到尾都有


async def test_split_fallback_degrades_when_one_leg_fails():
    now = utcnow()
    start, end = now - timedelta(hours=3), now - timedelta(seconds=30)
    yf = RangeFake("yfinance", error=SourceError("Yahoo 429"))
    sip = RangeFake("alpaca-sip", intraday={"MU": minute_bars(start, now - SIP_DELAY, 1)})
    iex = RangeFake("alpaca-iex", intraday={"MU": minute_bars(now - timedelta(hours=2), end, 2)})
    src = FallbackPriceSource(yf, iex, history=sip)
    sip.error = SourceError("SIP 500")  # SIP 坏了：和原来一样整段用 IEX
    out = await src.intraday_bars(["MU"], start=start, end=end)
    assert (out["MU"]["close"] == 2).all() and iex.calls[-1][2] == start
    sip.error, iex.error = None, SourceError("IEX 500")  # IEX 坏了：只少最后一截
    out = await src.intraday_bars(["MU"], start=start, end=end)
    assert (out["MU"]["close"] == 1).all() and len(out["MU"]) > 100
    sip.error = SourceError("SIP 500")
    with pytest.raises(SourceError, match="主源与兜底都失败"):
        await src.intraday_bars(["MU"], start=start, end=end)
    # 全在 15 分钟内：只用 IEX，不打扰 SIP
    sip.error, iex.error = None, None
    n = len(sip.calls)
    await src.intraday_bars(["MU"], start=now - timedelta(minutes=10))
    assert len(sip.calls) == n


def _et(y, m, d, hh, mm=0):
    from datetime import datetime

    from tickersentinel.timeutil import ET

    return datetime(y, m, d, hh, mm, tzinfo=ET)


def test_official_close_of_today_waits_for_the_session_to_close():
    """官方日线带了当天那一行（可能是收盘前 15 分钟的在途日 K）：收盘 + SIP 延迟以前不替换、不补；之后才用（审查 prices-3）。
    早收盘的日子按交易日历（感恩节次日 13:00 收盘）。"""
    days = ["2026-11-24", "2026-11-25"]
    prim = {"MU": daily(days=days, close=[100.0, 101.0])}
    off = {"MU": daily(days=days, close=[100.02, 100.5]), "SNDK": daily(days=days, close=[80.0, 81.0])}
    out = apply_official_closes(prim, off, now=_et(2026, 11, 25, 16, 5))
    assert list(out["MU"]["close"]) == [100.02, 101.0]  # 当天：保留主源
    assert list(out["SNDK"].index) == [pd.Timestamp("2026-11-24")]  # 只有官方日线的代码：没收盘的那一行也不要
    out = apply_official_closes(prim, off, now=_et(2026, 11, 25, 16, 30))
    assert list(out["MU"]["close"]) == [100.02, 100.5] and len(out["SNDK"]) == 2
    early = ["2026-11-25", "2026-11-27"]
    prim = {"MU": daily(days=early, close=[100.0, 101.0])}
    off = {"MU": daily(days=early, close=[100.0, 101.2])}
    assert list(apply_official_closes(prim, off, now=_et(2026, 11, 27, 12, 50))["MU"]["close"]) == [100.0, 101.0]
    assert list(apply_official_closes(prim, off, now=_et(2026, 11, 27, 13, 30))["MU"]["close"]) == [100.0, 101.2]
    # 主源缺的那一天也一样：当天收盘以后才补
    prim = {"MU": daily(days=["2026-11-24"], close=[100.0])}
    off = {"MU": daily(days=days, close=[100.02, 100.5])}
    assert len(apply_official_closes(prim, off, now=_et(2026, 11, 25, 15, 0))["MU"]) == 1
    assert list(apply_official_closes(prim, off, now=_et(2026, 11, 25, 17, 0))["MU"]["close"]) == [100.02, 100.5]


def test_official_close_far_from_primary_is_not_used(caplog):
    """两边差 2% 以上又不是拆股能解释的（代码映射错、在途日 K……）：不替换，记警告。"""
    days = ["2026-11-17", "2026-11-18", "2026-11-19"]
    prim = {"MU": daily(days=days, close=[100.0, 101.0, 102.0])}
    off = {"MU": daily(days=days, close=[100.05, 95.0, 102.01])}
    with caplog.at_level("WARNING"):
        out = apply_official_closes(prim, off, now=_et(2026, 11, 21, 10))
    assert list(out["MU"]["close"]) == [100.05, 101.0, 102.01]
    assert any("MU" in r.getMessage() and "11-18" in r.getMessage() for r in caplog.records)


def test_official_close_and_split_scale():
    """拆股（一拆八，11-20 除权）前几天两边口径不同：
    - 官方日线是新价格、主源还是旧价格（Yahoo 换算滞后）：拆股解释得了，用官方收盘，这一行其他价格一起换成新口径；
    - 官方日线还是旧价格（Alpaca 换算滞后）、主源是新价格：不替换（否则昨收、β 全错）。"""
    days = ["2026-11-18", "2026-11-19", "2026-11-20"]
    prim = daily(days=days, close=[776.0, 755.0, 79.0])
    prim["open"] = [770.0, 760.0, 80.0]
    prim["splits"] = [0.0, 0.0, 8.0]
    off = daily(days=days, close=[97.03, 94.39, 79.3])
    out = apply_official_closes({"SNDK": prim}, {"SNDK": off}, now=_et(2026, 11, 21, 10))["SNDK"]
    assert list(out["close"]) == [97.03, 94.39, 79.3]
    assert list(out["open"]) == pytest.approx([770 / 8, 760 / 8, 80.0], rel=1e-9)
    assert list(out["splits"]) == [0.0, 0.0, 8.0]
    new = daily(days=days, close=[97.0, 94.4, 79.0])
    new["splits"] = [0.0, 0.0, 8.0]
    old = daily(days=days, close=[776.24, 755.12, 79.3])
    out = apply_official_closes({"SNDK": new}, {"SNDK": old}, now=_et(2026, 11, 21, 10))["SNDK"]
    assert list(out["close"]) == [97.0, 94.4, 79.3]


# ───────── 第四轮复查（2026-11-22）：detect-1 / prices-1 / prices-2 / prices-3 ─────────


class FailingBars(Fake):
    """分钟线返回 Bars：failed 里的代码报取数失败（不在结果里）。"""

    def __init__(self, name, intraday=None, failed=(), **kw):
        super().__init__(name, intraday=intraday, **kw)
        self.failed = set(failed)

    async def intraday_bars(self, symbols, start, end=None, *, prepost=False):
        from tickersentinel.sources.prices_yfinance import Bars

        got = await super().intraday_bars([s for s in symbols if s not in self.failed], start, end, prepost=prepost)
        return Bars(got, failed={s: "timeout" for s in symbols if s in self.failed})


async def test_composite_sources_keep_failed_symbols():
    """组合行情源都返回 Bars 并合并各路的 failed（审查 detect-1：原来 Routed / Fallback 把它丢了，篮子缺成分认不出来）。"""
    from tickersentinel.sources.prices_alpaca import RoutedPriceSource

    start = utcnow() - timedelta(minutes=10)
    # Fallback：主源报了失败、兜底补上的不算失败；两边都没有的算
    yf = FailingBars("yfinance", intraday={"MU": bars(1)}, failed={"SNDK", "WDC"})
    iex = Fake("alpaca-iex", intraday={"SNDK": bars(2)})
    fb = FallbackPriceSource(yf, iex)
    out = await fb.intraday_bars(["MU", "SNDK", "WDC"], start=start)
    assert set(out) == {"MU", "SNDK"} and set(out.failed) == {"WDC"}
    # 主源整体失败：兜底没补上的都算失败
    yf.error = SourceError("Yahoo 429")
    out = await fb.intraday_bars(["MU", "SNDK"], start=start)
    assert set(out) == {"SNDK"} and set(out.failed) == {"MU"}
    yf.error = None
    # 只是没有数据（休市、还没成交）：不算失败
    out = await fb.intraday_bars(["MU", "XYZ"], start=start)
    assert set(out) == {"MU"} and out.failed == {}
    # OfficialCloseSource 的分钟线原样交出内层的结果
    off = OfficialCloseSource(fb, Fake("alpaca-sip"))
    assert set((await off.intraday_bars(["WDC"], start=start)).failed) == {"WDC"}
    # Routed（美股 ≠ 海外）：两路的 failed 合在一起
    kr = FailingBars("naver", intraday={"000660.KS": bars(3)}, failed={"005930.KS"})
    routed = RoutedPriceSource(us=off, foreign=kr)
    out = await routed.intraday_bars(["MU", "WDC", "000660.KS", "005930.KS"], start=start)
    assert set(out) == {"MU", "000660.KS"} and set(out.failed) == {"WDC", "005930.KS"}


async def test_fallback_daily_uses_only_settled_rows(monkeypatch):
    """主源日线失败、兜底的 SIP 日线带了当天还没定的一行（16:00:30，在途日 K）：不能当盘后参照价（审查 prices-1）。"""
    import tickersentinel.sources.prices_routing as mod

    monkeypatch.setattr(mod, "utcnow", lambda: _et(2026, 11, 25, 16, 0) + timedelta(seconds=30))
    sip = Fake("alpaca-sip", daily_={"MU": daily(days=["2026-11-24", "2026-11-25"], close=[100.0, 99.0])})
    src = OfficialCloseSource(FallbackPriceSource(Fake("yfinance", error=SourceError("Yahoo 429")), Fake("alpaca-iex"),
                                                  history=sip), sip)
    out = await src.daily_bars(["MU"], 70)
    assert list(out["MU"].index) == [pd.Timestamp("2026-11-24")] and list(out["MU"]["close"]) == [100.0]
    monkeypatch.setattr(mod, "utcnow", lambda: _et(2026, 11, 25, 16, 30))  # 收盘 + 20 分钟以后：当天那一行定了
    assert list((await src.daily_bars(["MU"], 70))["MU"]["close"]) == [100.0, 99.0]


def test_unrecorded_split_uses_the_official_scale(caplog):
    """除权日（11-20，一拆八）04:00 盘前：Yahoo 日线还是旧价格、也没有拆股记录，Alpaca（adjustment=split）已经是新价格。
    每一天都差同一个倍数（阶梯）：认作主源没记下的拆股，整行换算，昨收是 94.39；原来保留主源的 755.1，盘前约 94 就是
    一条“较昨收跌 87.6%”的假警报（审查 prices-2）。拆股记进 attrs，现取的分钟线也会按它换算。"""
    from datetime import date

    from tickersentinel.detect.baseline import prev_close_from_daily
    from tickersentinel.detect.splits import split_events

    days = ["2026-11-16", "2026-11-17", "2026-11-18", "2026-11-19"]
    prim = daily(days=days, close=[780.0, 776.0, 776.2, 755.1])
    prim["open"] = [778.0, 770.0, 772.0, 760.0]
    prim["volume"] = pd.array([800, 1000, 1001, 1003], dtype="int64")
    prim["splits"] = [0.0, 0.0, 0.0, 0.0]
    off = daily(days=days[1:], close=[97.0, 97.03, 94.39])  # 官方日线少一天：最早那一行也按同一个倍数换算
    with caplog.at_level("WARNING"):
        out = apply_official_closes({"SNDK": prim}, {"SNDK": off}, now=_et(2026, 11, 20, 4, 0))["SNDK"]
    assert prev_close_from_daily(out, date(2026, 11, 20)) == pytest.approx(94.39)
    c = 94.39 / 755.1
    assert out["close"].iloc[0] == pytest.approx(780 * 97.03 / 776.2, rel=0.01)
    assert list(out["open"]) == pytest.approx([x * c for x in (778.0, 770.0, 772.0, 760.0)], rel=0.01)
    assert out["volume"].iloc[-1] == pytest.approx(1003 / c, rel=0.01)
    assert [(d, round(r, 2)) for d, r in split_events(out)] == [(date(2026, 11, 20), 8.0)]
    assert any("没有拆股记录" in r.getMessage() for r in caplog.records)
    # 除权日以后（Yahoo 还是没换算）：除权日那一行两边一致，之前的阶梯照样认；拆股写在除权日那一行
    days2 = [*days, "2026-11-20"]
    prim2 = daily(days=days2, close=[780.0, 776.0, 776.2, 755.1, 79.0])
    prim2["splits"] = [0.0] * 5
    off2 = daily(days=days2[1:], close=[97.0, 97.03, 94.39, 79.3])
    out = apply_official_closes({"SNDK": prim2}, {"SNDK": off2}, now=_et(2026, 11, 21, 10))["SNDK"]
    assert list(out["close"])[1:] == [97.0, 97.03, 94.39, 79.3]
    assert out.loc[pd.Timestamp("2026-11-20"), "splits"] == pytest.approx(8.0, rel=0.01)


def test_scattered_gaps_are_not_taken_for_a_split():
    """不成阶梯的超差（各行倍数不一样、或者阶梯后面又有超差的行、或者只有两行）：保留主源。"""
    days = ["2026-11-16", "2026-11-17", "2026-11-18", "2026-11-19"]
    prim = daily(days=days, close=[100.0, 100.0, 100.0, 100.0])
    for closes in ([50.0, 60.0, 70.0, 100.0],  # 倍数不一样（代码映射错）
                   [50.0, 50.0, 50.0, 130.0],  # 阶梯后面一行也超差
                   [50.0, 50.0, 100.0, 100.0]):  # 只有两行
        out = apply_official_closes({"X": prim}, {"X": daily(days=days, close=closes)}, now=_et(2026, 11, 21, 10))["X"]
        assert list(out["close"]) == [100.0 if abs(c / 100 - 1) > 0.02 else c for c in closes]
        assert "splits" not in out.attrs


def test_split_rescale_with_integer_volume_and_odd_ratio():
    """5:4 拆股、1:10 合股：成交量换算出非整数，int64 的 volume 列要先换成浮点数（审查 prices-3：pandas 3 抛 TypeError）。"""
    days = ["2026-11-03", "2026-11-04", "2026-11-05"]
    for ratio in (1.25, 0.1):
        prim = daily(days=days, close=[450.0, 452.0, 151.0])
        prim["open"] = [450.0, 451.0, 150.0]
        prim["volume"] = pd.array([1001, 1003, 5], dtype="int64")
        prim["splits"] = [0.0, 0.0, ratio]
        off = daily(days=days, close=[450.0 / ratio, 452.0 / ratio, 151.0])
        out = apply_official_closes({"X": prim}, {"X": off}, now=_et(2026, 11, 6, 10))["X"]
        assert list(out["close"]) == pytest.approx([450.0 / ratio, 452.0 / ratio, 151.0])
        assert list(out["volume"]) == pytest.approx([1001 * ratio, 1003 * ratio, 5.0])


# ---- 组合行情源部分失败的统一语义（审查 prices-1、prices-4；REVIEW 六-5 的 merge_legs） ----

def _nodata(msg="休市"):
    from tickersentinel.sources.base import NoDataError

    return NoDataError(msg)


async def test_fallback_keeps_no_data_when_backup_has_nothing_either():
    """主源说“没有数据”（盘前刚开始、休市）、兜底也没取到：仍是 NoDataError，监控的 NO_BARS_GRACE 才认得出（审查 prices-1：
    原来降成普通 SourceError，配了 Alpaca key 的美股组 04:00 头几分钟记成检测失败）。兜底真的报错时才是 SourceError。"""
    from tickersentinel.sources.base import NoDataError

    start = utcnow() - timedelta(minutes=2)
    yf = Fake("yfinance", error=_nodata())
    iex = Fake("alpaca-iex")
    fb = FallbackPriceSource(yf, iex)
    with pytest.raises(NoDataError):
        await fb.intraday_bars(["MU", "LITE"], start=start)
    assert iex.calls  # 兜底还是试过（Yahoo 的“没有数据”也可能是静默失败）
    iex.error = _nodata("IEX 也没有")
    with pytest.raises(NoDataError):
        await fb.intraday_bars(["MU"], start=start)
    iex.error = SourceError("IEX 500")
    with pytest.raises(SourceError) as info:
        await fb.intraday_bars(["MU"], start=start)
    assert not isinstance(info.value, NoDataError)
    # 主源没有数据、兜底补上了一部分：补上的照用，其余只是没有数据、不算取数失败
    iex.error, iex.intraday = None, {"MU": bars(1)}
    out = await fb.intraday_bars(["MU", "LITE"], start=start)
    assert set(out) == {"MU"} and out.failed == {}
    # 整条美股链路（Overnight → Routed → OfficialClose → Fallback）都保留 NoDataError
    from tickersentinel.sources.prices_alpaca import RoutedPriceSource
    from tickersentinel.sources.prices_overnight import OvernightPriceSource

    iex.intraday = {}
    chain = OvernightPriceSource(RoutedPriceSource(us=OfficialCloseSource(fb, Fake("alpaca-sip")),
                                                   foreign=Fake("yfinance-foreign")), Fake("hyperliquid"))
    with pytest.raises(NoDataError):
        await chain.intraday_bars(["MU", "LITE"], start=start)


def _composites():
    from tickersentinel.sources.prices_alpaca import RoutedPriceSource
    from tickersentinel.sources.prices_routing import SplitPriceSource

    def routed(a, b):  # a 管美股、b 管海外
        return RoutedPriceSource(us=a, foreign=b)

    def split(a, b):  # a 管首尔（match）、b 管其余（rest）
        return SplitPriceSource(lambda s: not s.endswith(".T"), a, b)

    return [pytest.param(routed, ["MU"], ["285A.T"], id="routed"),
            pytest.param(split, ["000660.KS"], ["285A.T"], id="split")]


_OK, _EMPTY, _NODATA, _ERROR = "ok", "empty", "nodata", "error"


def _leg(name, sym, how):
    q = {sym: Quote(sym, 100.0, 99.0)}
    d = {sym: daily(days=["2026-11-24", "2026-11-25"], close=[99.0, 100.0])}
    if how == _OK:
        return Fake(name, intraday={sym: bars(1)}, daily_=d, quotes=q)
    if how == _EMPTY:
        return Fake(name)
    return Fake(name, error=_nodata() if how == _NODATA else SourceError(f"{name} 429"))


@pytest.mark.parametrize("make,a_syms,b_syms", _composites())
@pytest.mark.parametrize("a_how,b_how,expect", [
    (_OK, _OK, {"got": "ab", "failed": ""}),
    (_OK, _ERROR, {"got": "a", "failed": "b"}),
    (_ERROR, _OK, {"got": "b", "failed": "a"}),
    (_OK, _NODATA, {"got": "a", "failed": ""}),
    (_NODATA, _OK, {"got": "b", "failed": ""}),
    (_OK, _EMPTY, {"got": "a", "failed": ""}),
    (_NODATA, _NODATA, {"raise": "nodata"}),
    (_ERROR, _ERROR, {"raise": "error"}),
    (_ERROR, _NODATA, {"raise": "error"}),
    (_NODATA, _ERROR, {"raise": "error"}),
])
@pytest.mark.parametrize("method", ["intraday_bars", "daily_bars", "latest_quotes"])
async def test_composite_partial_failure_contract(make, a_syms, b_syms, a_how, b_how, expect, method):
    """契约表：一路没有数据 = 那几个代码为空；一路取数失败 = 那几个代码记进 failed（分钟线），另一路照样返回；
    都失败才抛 SourceError，都只是没有数据抛 NoDataError（审查 prices-4：原来 Routed 一路抛错就丢掉另一路已经取到的，
    Split 只容忍 NoDataError）。"""
    from tickersentinel.sources.base import NoDataError

    a, b = _leg("leg-a", a_syms[0], a_how), _leg("leg-b", b_syms[0], b_how)
    src = make(a, b)
    syms = [*a_syms, *b_syms]
    args = {"intraday_bars": (syms,), "daily_bars": (syms, 70), "latest_quotes": (syms,)}[method]
    kw = {"start": utcnow() - timedelta(minutes=10)} if method == "intraday_bars" else {}
    call = getattr(src, method)
    if "raise" in expect:
        with pytest.raises(SourceError) as info:
            await call(*args, **kw)
        assert isinstance(info.value, NoDataError) == (expect["raise"] == "nodata")
        return
    out = await call(*args, **kw)
    want = [*(a_syms if "a" in expect["got"] else []), *(b_syms if "b" in expect["got"] else [])]
    assert sorted(out) == sorted(want)
    if method in ("intraday_bars", "daily_bars"):  # 日线也带 failed（缓存据此不记“没有”）
        bad = [*(a_syms if "a" in expect["failed"] else []), *(b_syms if "b" in expect["failed"] else [])]
        assert sorted(out.failed) == sorted(bad)


@pytest.mark.parametrize("make,a_syms,b_syms", _composites())
async def test_composite_single_leg_passes_the_error_through(make, a_syms, b_syms):
    """只有一路有代码时，那一路的异常原样传出（类型、消息不变）。"""
    from tickersentinel.sources.base import NoDataError

    src = make(Fake("leg-a", error=_nodata("首尔不开市")), Fake("leg-b", error=SourceError("Yahoo 429")))
    with pytest.raises(NoDataError, match="首尔不开市"):
        await src.intraday_bars(a_syms, start=utcnow() - timedelta(minutes=10))
    with pytest.raises(SourceError, match="Yahoo 429"):
        await src.daily_bars(b_syms, 70)


async def test_routed_keeps_failed_from_a_leg_that_returns_bars():
    """一路正常返回 Bars（带 failed）、另一路整体出错：两边的失败都在 failed 里，取到的照样返回。"""
    from tickersentinel.sources.prices_alpaca import RoutedPriceSource

    us = FailingBars("yfinance", intraday={"MU": bars(1)}, failed={"WDC"})
    routed = RoutedPriceSource(us=us, foreign=Fake("yfinance-foreign", error=SourceError("Yahoo 429")))
    out = await routed.intraday_bars(["MU", "WDC", "000660.KS", "KRW=X"], start=utcnow() - timedelta(minutes=10))
    assert set(out) == {"MU"} and set(out.failed) == {"WDC", "000660.KS", "KRW=X"}
    assert "429" in out.failed["000660.KS"]


async def test_tune_daily_cache_does_not_remember_failed_symbols():
    """灵敏度页的日线缓存：组合行情源一路出错、另一路照样返回时，出错那几只不记成“没有日线”半小时，下一次再取。"""
    pytest.importorskip("fastapi")
    from tickersentinel.sources.prices_alpaca import RoutedPriceSource
    from tickersentinel.web.pages.tune import DailyCache

    d = {"MU": daily(days=["2026-11-24", "2026-11-25"], close=[99.0, 100.0])}
    foreign = Fake("yfinance-foreign", error=SourceError("Yahoo 429"),
                   daily_={"000660.KS": daily(days=["2026-11-24", "2026-11-25"], close=[1.0, 2.0])})
    cache = DailyCache(RoutedPriceSource(us=Fake("yfinance", daily_=d), foreign=foreign))
    assert set(await cache.daily_bars(["MU", "000660.KS"], 70)) == {"MU"}
    foreign.error = None
    assert set(await cache.daily_bars(["MU", "000660.KS"], 70)) == {"MU", "000660.KS"}
    assert foreign.calls == [("daily", ("000660.KS",)), ("daily", ("000660.KS",))]


async def test_tune_daily_cache_does_not_return_stale_rows_for_failed_symbols():
    """审查 round6 R2：这一次取数失败的代码，缓存里过期 / lookback 不够的旧记录不再原样返回（调用方以为拿到了要求的长度）；
    还新鲜、够长的照常用缓存（不会去取，也就不会失败）。"""
    pytest.importorskip("fastapi")
    from tickersentinel.sources.prices_alpaca import RoutedPriceSource
    from tickersentinel.web.pages.tune import DailyCache

    d = {"MU": daily(days=["2026-11-24", "2026-11-25"], close=[99.0, 100.0])}
    foreign = Fake("yfinance-foreign", daily_={"000660.KS": daily(days=["2026-11-24", "2026-11-25"], close=[1.0, 2.0])})
    cache = DailyCache(RoutedPriceSource(us=Fake("yfinance", daily_=d), foreign=foreign))
    assert set(await cache.daily_bars(["MU", "000660.KS"], 30)) == {"MU", "000660.KS"}
    foreign.error = SourceError("Yahoo 429")
    assert set(await cache.daily_bars(["MU", "000660.KS"], 30)) == {"MU", "000660.KS"}  # 新鲜：不取
    assert set(await cache.daily_bars(["MU", "000660.KS"], 70)) == {"MU"}  # 要更长的：失败的不拿 30 天的顶替
