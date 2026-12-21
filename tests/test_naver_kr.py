"""首尔股票的 Naver 行情源：解析（真实响应删减成的夹具，2026-11-06 的 000660）、KRX / NXT 拼接、报价、路由与兜底。全部离线。"""

import json
from datetime import datetime
from pathlib import Path

import httpx
import pandas as pd
import pytest

from tickersentinel.config import Secrets
from tickersentinel.models import Quote
from tickersentinel.sources import build_price_source, korea_source
from tickersentinel.sources.base import NoDataError, PriceSource, SourceError
from tickersentinel.sources.prices_naver_kr import (
    KST,
    KoreaPriceSource,
    NaverKrPriceSource,
    naver_code,
    parse_minutes,
    parse_quotes,
)
from tickersentinel.sources.prices_routing import SplitPriceSource
from tickersentinel.sources.prices_yfinance import Bars
from tickersentinel.timeutil import UTC

FIX = Path(__file__).parent / "fixtures" / "naver"


def load(name):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def kst(day: str, hm: str) -> datetime:
    return datetime.fromisoformat(f"{day}T{hm}").replace(tzinfo=KST).astimezone(UTC)


def handler_for(seen: list, *, fail: set[str] = frozenset(), empty: bool = False):
    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if "polling" in req.url.host:
            return httpx.Response(200, json=load("quote_000660_005930_20261107.json"))
        venue = req.url.params["exchangeType"]
        if venue in fail:
            return httpx.Response(500, text="boom")
        if empty:
            return httpx.Response(200, json={"isSuccess": True, "result": {"priceInfos": []}})
        name = "minute_krx_000660_20261106.json" if venue == "KRX" else "minute_nxt_000660_20261106.json"
        return httpx.Response(200, json=load(name))
    return handler


def source(seen, **kw) -> NaverKrPriceSource:
    return NaverKrPriceSource(client=httpx.AsyncClient(transport=httpx.MockTransport(handler_for(seen, **kw))))


def test_naver_code():
    assert naver_code("000660.KS") == "000660"
    assert naver_code("035720.kq") == "035720"
    assert naver_code("SKHY") is None
    assert naver_code("285A.T") is None


def test_parse_minutes_times_and_volume():
    df, meta = parse_minutes(load("minute_krx_000660_20261106.json"))
    assert meta["lastClosePrice"] == 1264000 and meta["stockExchangeType"] == "KRX"
    first = df.index[0]
    assert first == kst("2026-11-06", "09:02")  # 分钟起点，KST → UTC
    assert df.loc[first, "volume"] == 304861  # 含开盘竞价的那根
    # 09:03–09:33 停牌：没有 K 线（不是价格不变）
    assert kst("2026-11-06", "09:10") not in df.index
    assert df.loc[kst("2026-11-06", "15:30"), "close"] == 1132000  # 收盘集合竞价 = 官方收盘


def test_parse_minutes_errors():
    with pytest.raises(SourceError):
        parse_minutes({"isSuccess": False, "message": "bad"})
    with pytest.raises(SourceError):
        parse_minutes("<html>")
    df, _ = parse_minutes({"isSuccess": True, "result": {"priceInfos": []}})
    assert df.empty


async def test_intraday_splices_krx_regular_and_nxt_extended():
    seen = []
    src = source(seen)
    bars = await src.intraday_bars(["000660.KS"], start=kst("2026-11-06", "07:00"), end=kst("2026-11-06", "21:00"),
                                   prepost=True)
    df = bars["000660.KS"]
    local = df.index.tz_convert(KST)
    # 盘前只有 NXT，正规时段只有 KRX，盘后只有 NXT（KRX 15:40 以后的盘后不用）
    assert set(df.loc[local.strftime("%H:%M") < "09:00", "venue"]) == {"nxt"}
    reg = (local.strftime("%H:%M") >= "09:00") & (local.strftime("%H:%M") < "15:30")
    assert set(df.loc[reg, "venue"]) == {"krx"}
    assert set(df.loc[local.strftime("%H:%M") >= "15:30", "venue"]) == {"nxt"}
    # 收盘集合竞价那根记到 15:29（正规时段最后一分钟），15:30 那一刻没有 K 线
    assert df.loc[kst("2026-11-06", "15:29"), "close"] == 1132000
    assert df.loc[kst("2026-11-06", "15:29"), "venue"] == "krx"
    assert kst("2026-11-06", "15:30") not in df.index
    # NXT 09:00 那几根（主市场同时交易）不用
    assert df.loc[kst("2026-11-06", "09:02"), "volume"] == 304861
    assert {r.url.params["exchangeType"] for r in seen} == {"KRX", "NXT"}


async def test_default_client_generic_user_agent():
    src = NaverKrPriceSource()
    assert "tickersentinel" in src._client.headers["user-agent"] and src._client.timeout.read == 12.0
    await src.aclose()


async def test_regular_only_skips_nxt_and_requests_only_needed_venue():
    seen = []
    src = source(seen)
    bars = await src.intraday_bars(["000660.KS"], start=kst("2026-11-06", "09:00"), end=kst("2026-11-06", "15:31"))
    assert set(bars["000660.KS"]["venue"]) == {"krx"}
    assert {r.url.params["exchangeType"] for r in seen} == {"KRX"}
    # 盘前一段（08:00–08:50）只要 NXT
    seen.clear()
    await src.intraday_bars(["000660.KS"], start=kst("2026-11-06", "08:00"), end=kst("2026-11-06", "08:50"), prepost=True)
    assert {r.url.params["exchangeType"] for r in seen} == {"NXT"}
    # 周六：不开市，一个请求都不发
    seen.clear()
    with pytest.raises(NoDataError):
        await src.intraday_bars(["000660.KS"], start=kst("2026-11-07", "08:00"), end=kst("2026-11-07", "20:00"),
                                prepost=True)
    assert seen == []


async def test_intraday_failure_and_empty():
    with pytest.raises(SourceError) as e:
        await source([], fail={"KRX"}).intraday_bars(["000660.KS"], kst("2026-11-06", "09:00"), kst("2026-11-06", "15:00"))
    assert not isinstance(e.value, NoDataError)
    with pytest.raises(NoDataError):
        await source([], empty=True).intraday_bars(["000660.KS"], kst("2026-11-06", "09:00"), kst("2026-11-06", "15:00"))
    with pytest.raises(SourceError):
        await source([]).daily_bars(["000660.KS"], 10)


def test_parse_quotes_closed_after_market():
    q = parse_quotes(load("quote_000660_005930_20261107.json"), {"000660": "000660.KS", "005930": "005930.KS"}, regular=False)
    hy = q["000660.KS"]
    assert hy.session == "closed"  # 20:00 以后都收了
    assert hy.prev_close == 1264000  # 1,176,000 − (−88,000)
    assert hy.day.isoformat() == "2026-11-06"
    assert "005930.KS" in q


def test_parse_quotes_open_sessions():
    raw = load("quote_000660_005930_20261107.json")
    d = raw["datas"][0]
    d["marketStatus"] = "OPEN"
    q = parse_quotes(raw, {"000660": "000660.KS"}, regular=True)["000660.KS"]
    assert q.session == "regular" and q.price == 1176000
    d["marketStatus"] = "CLOSE"
    d["overMarketPriceInfo"]["overMarketStatus"] = "OPEN"
    d["overMarketPriceInfo"]["overPrice"] = "1,180,000"
    q = parse_quotes(raw, {"000660": "000660.KS"}, regular=False)["000660.KS"]
    assert q.session == "post" and q.price == 1180000
    d["overMarketPriceInfo"]["tradingSessionType"] = "PRE_MARKET"
    assert parse_quotes(raw, {"000660": "000660.KS"}, regular=False)["000660.KS"].session == "pre"
    with pytest.raises(SourceError):
        parse_quotes({"oops": 1}, {}, regular=True)


def after_hours_payload(over_status: str = "OPEN") -> dict:
    """2026-12-18 实测的盘后状态组合：marketStatus 一直是 OPEN（KRX 自己的盘后市场），KRX 和 NXT 的价不一样。"""
    raw = load("quote_000660_005930_20261107.json")
    for d in raw["datas"]:
        d["marketStatus"] = "OPEN"
        d["overMarketPriceInfo"].update({"overMarketStatus": over_status, "tradingSessionType": "AFTER_MARKET"})
    raw["datas"][0]["overMarketPriceInfo"].update({"overPrice": "1,180,000", "compareToPreviousClosePrice": "-84,000"})
    return raw


@pytest.mark.parametrize(("hm", "over_status", "session", "price"), [
    ("09:00", "CLOSE", "regular", 1176000),
    ("15:29", "CLOSE", "regular", 1176000),
    ("15:35", "CLOSE", "regular", 1176000),  # 收盘竞价刚出结果、NXT 盘后还没开始
    ("15:40", "OPEN", "post", 1180000),
    ("16:01", "OPEN", "post", 1180000),  # 以前标成 regular、用 KRX 盘后市场的价
    ("19:59", "OPEN", "post", 1180000),
    ("20:00", "CLOSE", "closed", 1176000),  # NXT 先收、marketStatus 晚十几秒才变 CLOSE
])
async def test_latest_quotes_session_from_calendar_not_market_status(monkeypatch, hm, over_status, session, price):
    monkeypatch.setattr("tickersentinel.sources.prices_naver_kr.utcnow", lambda: kst("2026-12-18", hm))
    transport = httpx.MockTransport(lambda r: httpx.Response(200, json=after_hours_payload(over_status)))
    src = NaverKrPriceSource(client=httpx.AsyncClient(transport=transport))
    q = (await src.latest_quotes(["000660.KS"]))["000660.KS"]
    assert (q.session, q.price, q.prev_close) == (session, price, 1264000)


def test_parse_quotes_after_hours_without_nxt_is_closed():
    """不在 NXT 交易的股票：只有 KRX 盘后市场开着，按已收盘处理（KoreaPriceSource 换成官方收盘）。"""
    raw = after_hours_payload()
    raw["datas"][0]["overMarketPriceInfo"] = None
    assert parse_quotes(raw, {"000660": "000660.KS"}, regular=False)["000660.KS"].session == "closed"


def test_in_regular_follows_calendar():
    src = source([])
    assert not src.in_regular(kst("2026-12-18", "08:59")) and src.in_regular(kst("2026-12-18", "09:00"))
    assert src.in_regular(kst("2026-12-18", "15:39")) and not src.in_regular(kst("2026-12-18", "15:40"))
    assert not src.in_regular(kst("2026-12-19", "10:00"))  # 周六
    # 高考日 10:00–16:30（market_calendar.SPECIAL_HOURS）
    assert not src.in_regular(kst("2026-11-19", "09:30")) and src.in_regular(kst("2026-11-19", "16:00"))


def test_parse_quotes_pre_market_prev_close_from_nxt():
    """第二天 08:00–08:50 的 NXT 盘前：KRX 还没开，closePrice / compareToPreviousClosePrice 仍是昨天的（1,176,000、−88,000，
    减出来是前天的收盘 1,264,000）；参照价应该是昨天的官方收盘，用 NXT 自己的涨跌反推（审查 prices-8）。"""
    raw = load("quote_000660_005930_20261107.json")
    d = raw["datas"][0]
    over = d["overMarketPriceInfo"]
    over.update({"overMarketStatus": "OPEN", "tradingSessionType": "PRE_MARKET", "overPrice": "1,150,000",
                 "compareToPreviousClosePrice": "18,000", "localTradedAt": "2026-11-09T08:30:00.000000+09:00"})
    q = parse_quotes(raw, {"000660": "000660.KS"}, regular=False)["000660.KS"]
    assert q.session == "pre" and q.price == 1150000 and q.prev_close == 1132000
    del over["compareToPreviousClosePrice"]  # 缺了：退回原来的算法
    assert parse_quotes(raw, {"000660": "000660.KS"}, regular=False)["000660.KS"].prev_close == 1264000


async def test_latest_quotes_one_request():
    seen = []
    q = await source(seen).latest_quotes(["000660.KS", "005930.KS", "MU"])
    assert set(q) == {"000660.KS", "005930.KS"}
    assert len(seen) == 1 and seen[0].url.path.endswith("000660,005930")


# ───────── 路由与兜底 ─────────


def frame(day="2026-11-06", hm="10:00", n=3, close=100.0):
    idx = pd.date_range(kst(day, hm), periods=n, freq="1min")
    return pd.DataFrame({"close": [close] * n, "volume": [1.0] * n}, index=idx)


class Fake(PriceSource):
    def __init__(self, name, intraday=None, error=None, quotes=None, daily=None):
        self.name = name
        self.intraday = intraday or {}
        self.error = error
        self.quotes = quotes or {}
        self.daily = daily or {}
        self.calls = []

    async def intraday_bars(self, symbols, start, end=None, *, prepost=False):
        self.calls.append(("intraday", tuple(symbols), start, end))
        if self.error:
            raise self.error
        out = Bars()
        for s in symbols:
            if s in self.intraday:
                df = self.intraday[s]
                df = df[(df.index >= start) & ((df.index < end) if end else True)]
                if len(df):
                    out[s] = df
        if not out:
            raise NoDataError("none")
        return out

    async def daily_bars(self, symbols, lookback_days):
        self.calls.append(("daily", tuple(symbols)))
        return {s: self.daily[s] for s in symbols if s in self.daily}

    async def latest_quotes(self, symbols):
        self.calls.append(("quotes", tuple(symbols)))
        if self.error:
            raise self.error
        return {s: self.quotes[s] for s in symbols if s in self.quotes}


async def test_korea_falls_back_whole_request_on_failure(caplog):
    naver = Fake("naver", error=SourceError("down"))
    yf = Fake("yfinance", intraday={"000660.KS": frame()})
    src = KoreaPriceSource(naver, yf)
    out = await src.intraday_bars(["000660.KS"], kst("2026-11-06", "09:00"), kst("2026-11-06", "15:30"))
    assert list(out) == ["000660.KS"] and "venue" not in out["000660.KS"]  # 整段来自 yfinance
    await src.intraday_bars(["000660.KS"], kst("2026-11-06", "09:00"), kst("2026-11-06", "15:30"))
    assert sum("整段改用" in r.message for r in caplog.records) == 1  # 只在状态变化时警告


async def test_korea_fills_older_days_from_history_by_whole_day():
    nav = frame("2026-11-05", "09:00", 5, 200.0)
    nav["venue"] = "krx"
    old = pd.concat([frame("2026-11-04", "09:00", 5, 100.0), frame("2026-11-05", "09:00", 5, 999.0)])
    naver = Fake("naver", intraday={"000660.KS": nav})
    yf = Fake("yfinance", intraday={"000660.KS": old})
    out = await KoreaPriceSource(naver, yf).intraday_bars(["000660.KS"], kst("2026-11-04", "00:00"), kst("2026-11-06", "00:00"))
    df = out["000660.KS"]
    assert set(df.loc[df.index < kst("2026-11-05", "00:00"), "close"]) == {100.0}  # 11-04 整天来自 yfinance
    assert set(df.loc[df.index >= kst("2026-11-05", "00:00"), "close"]) == {200.0}  # 11-05 只用 Naver，不混
    # yfinance 只被要到 Naver 最早那天的 00:00
    assert yf.calls[0][3] == kst("2026-11-05", "00:00")


async def test_korea_live_request_does_not_touch_fallback():
    nav = frame("2026-11-06", "09:00", 5)
    naver = Fake("naver", intraday={"000660.KS": nav})
    yf = Fake("yfinance", intraday={"000660.KS": frame()})
    await KoreaPriceSource(naver, yf).intraday_bars(["000660.KS"], kst("2026-11-06", "09:00"))
    assert yf.calls == []


async def test_korea_quotes_closed_use_fallback_official_close():
    naver = Fake("naver", quotes={"000660.KS": Quote("000660.KS", 1176000, 1264000, session="closed"),
                                  "005930.KS": Quote("005930.KS", 100, 99, session="regular")})
    yf = Fake("yfinance", quotes={"000660.KS": Quote("000660.KS", 1132000, 1264000, session="closed")})
    q = await KoreaPriceSource(naver, yf).latest_quotes(["000660.KS", "005930.KS"])
    assert q["000660.KS"].price == 1132000 and q["005930.KS"].price == 100
    assert yf.calls == [("quotes", ("000660.KS",))]


async def test_korea_daily_always_fallback():
    naver = Fake("naver", error=SourceError("no daily"))
    yf = Fake("yfinance", daily={"000660.KS": pd.DataFrame({"close": [1.0]})})
    assert "000660.KS" in await KoreaPriceSource(naver, yf).daily_bars(["000660.KS"], 10)
    assert naver.calls == []


async def test_split_routes_and_merges_failed():
    kr = Fake("naver", intraday={"000660.KS": frame()})
    rest = Fake("yfinance", error=NoDataError("closed"))
    split = SplitPriceSource(lambda s: s.endswith(".KS"), kr, rest)
    out = await split.intraday_bars(["000660.KS", "285A.T"], kst("2026-11-06", "09:00"))
    assert list(out) == ["000660.KS"]
    assert kr.calls[0][1] == ("000660.KS",) and rest.calls[0][1] == ("285A.T",)
    with pytest.raises(NoDataError):
        await SplitPriceSource(lambda s: True, rest, rest).intraday_bars(["000660.KS"], kst("2026-11-06", "09:00"))


def test_build_price_source_korea_switch(settings):
    settings.secrets = Secrets()
    assert korea_source(build_price_source(settings)) is None  # 默认 yfinance：和以前一样
    settings.sources.prices.korea = "naver"
    src = build_price_source(settings)
    assert isinstance(korea_source(src), NaverKrPriceSource)


async def test_routed_through_build(settings, monkeypatch):
    """装配后的整条路由：.KS 走 Naver，.T 走 yfinance，美股不受影响。"""
    settings.secrets = Secrets()
    settings.sources.prices.korea = "naver"
    settings.sources.night.provider = "none"
    src = build_price_source(settings)
    calls = []

    async def fake_naver(self, symbols, start, end=None, *, prepost=False):
        calls.append(("naver", tuple(symbols)))
        return Bars({s: frame() for s in symbols})

    async def fake_yf(self, symbols, start, end=None, *, prepost=False):
        calls.append(("yf", tuple(symbols)))
        return Bars({s: frame() for s in symbols})

    monkeypatch.setattr(NaverKrPriceSource, "intraday_bars", fake_naver)
    from tickersentinel.sources.prices_yfinance import YFinancePriceSource
    monkeypatch.setattr(YFinancePriceSource, "intraday_bars", fake_yf)
    out = await src.intraday_bars(["MU", "000660.KS", "285A.T"], kst("2026-11-06", "09:00"))
    assert set(out) == {"MU", "000660.KS", "285A.T"}
    assert ("naver", ("000660.KS",)) in calls and ("yf", ("285A.T",)) in calls and ("yf", ("MU",)) in calls
    await src.aclose()



# ───────── 审查修复（2026-11-07）：盘后不要 KRX、收盘竞价那根、熔断 ─────────


async def test_post_segment_requests_only_nxt():
    """盘后段的检测（start = 收盘时刻）只要 NXT：KRX 只剩竞价那根，又被挪到收盘前、过滤掉。"""
    seen = []
    src = source(seen)
    s = src.sessions(kst("2026-11-06", "15:30"), kst("2026-11-06", "15:46"))
    assert NaverKrPriceSource.needs(s, kst("2026-11-06", "15:30"), kst("2026-11-06", "15:46"), True) == (False, True)
    assert NaverKrPriceSource.needs(s, kst("2026-11-06", "15:29"), kst("2026-11-06", "15:46"), True) == (True, True)
    await src.intraday_bars(["000660.KS"], kst("2026-11-06", "15:30"), kst("2026-11-06", "15:46"), prepost=True)
    assert [r.url.params["exchangeType"] for r in seen] == ["NXT"]


async def test_auction_close_is_the_relabelled_krx_bar():
    from tickersentinel.sources.prices_naver_kr import auction_close

    bars = await source([]).intraday_bars(["000660.KS"], kst("2026-11-06", "15:00"), kst("2026-11-06", "15:31"))
    df = bars["000660.KS"]
    close = kst("2026-11-06", "15:30")
    assert auction_close(df, close) == df.loc[close - pd.Timedelta(minutes=1), "close"]
    assert auction_close(df.drop(columns="venue"), close) is None  # yfinance 的分钟线：认不出竞价那根
    assert auction_close(df[df.index < close - pd.Timedelta(minutes=1)], close) is None  # 还没出结果
    assert auction_close(None, close) is None


async def test_korea_circuit_breaker_skips_naver_after_failure(monkeypatch):
    import tickersentinel.sources.prices_naver_kr as mod

    clock = [1000.0]
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock[0])
    naver = Fake("naver", error=SourceError("down"))
    yf = Fake("yfinance", intraday={"000660.KS": frame()})
    src = KoreaPriceSource(naver, yf)
    args = (["000660.KS"], kst("2026-11-06", "09:00"), kst("2026-11-06", "15:30"))
    await src.intraday_bars(*args)
    assert len(naver.calls) == 1
    clock[0] += 60
    out = await src.intraday_bars(*args)  # 刚失败过：直接用兜底，不再等 Naver
    assert list(out) == ["000660.KS"] and len(naver.calls) == 1
    await src.latest_quotes(["000660.KS"])
    assert len(naver.calls) == 1 and yf.calls[-1][0] == "quotes"
    clock[0] += mod.SKIP_AFTER_FAILURE
    naver.error = None
    naver.intraday = {"000660.KS": frame()}
    await src.intraday_bars(*args)  # 冷却期过了：再试 Naver
    assert len(naver.calls) == 2


async def test_korea_hung_naver_times_out_to_fallback(monkeypatch):
    import asyncio

    import tickersentinel.sources.prices_naver_kr as mod

    class Hang(Fake):
        async def intraday_bars(self, symbols, start, end=None, *, prepost=False):
            self.calls.append(("intraday",))
            await asyncio.sleep(10)

    monkeypatch.setattr(mod, "NAVER_BUDGET", 0.05)
    naver = Hang("naver")
    yf = Fake("yfinance", intraday={"000660.KS": frame()})
    src = KoreaPriceSource(naver, yf)
    out = await src.intraday_bars(["000660.KS"], kst("2026-11-06", "09:00"), kst("2026-11-06", "15:30"))
    assert list(out) == ["000660.KS"] and src._skipping()


async def test_korea_no_data_does_not_trip_breaker():
    naver = Fake("naver")  # 一根都没有：NoDataError（休市 / 段刚开始），不是出错
    yf = Fake("yfinance", intraday={"000660.KS": frame()})
    src = KoreaPriceSource(naver, yf)
    await src.intraday_bars(["000660.KS"], kst("2026-11-06", "09:00"), kst("2026-11-06", "15:30"))
    assert not src._skipping()


async def test_korea_reports_symbols_neither_source_got_as_failed():
    """Naver 报了取数失败、yfinance 兜底又出错（或没有）的代码记进 failed（审查 detect-1：原来 extra = {} 把它丢了，
    首尔两只的篮子少了一只就是另一只自己的涨跌）。只是没有数据（休市、还没成交）的不算失败。"""

    class PartlyFailing(Fake):
        async def intraday_bars(self, symbols, start, end=None, *, prepost=False):
            got = await super().intraday_bars([s for s in symbols if s != "005930.KS"], start, end, prepost=prepost)
            return Bars(got, failed={"005930.KS": "HTTP 500"} if "005930.KS" in symbols else {})

    args = (["000660.KS", "005930.KS"], kst("2026-11-06", "09:00"), kst("2026-11-06", "15:30"))
    naver = PartlyFailing("naver", intraday={"000660.KS": frame()})
    out = await KoreaPriceSource(naver, Fake("yfinance", error=SourceError("Yahoo 429"))).intraday_bars(*args)
    assert list(out) == ["000660.KS"] and set(out.failed) == {"005930.KS"}
    out = await KoreaPriceSource(naver, Fake("yfinance")).intraday_bars(*args)  # 兜底也没有这只
    assert list(out) == ["000660.KS"] and set(out.failed) == {"005930.KS"}
    out = await KoreaPriceSource(naver, Fake("yfinance", intraday={"005930.KS": frame()})).intraday_bars(*args)
    assert set(out) == {"000660.KS", "005930.KS"} and out.failed == {}  # 兜底补上了：不算失败
    # Naver 整体出错、兜底只有一只：另一只算失败
    out = await KoreaPriceSource(Fake("naver", error=SourceError("down")),
                                 Fake("yfinance", intraday={"000660.KS": frame()})).intraday_bars(*args)
    assert list(out) == ["000660.KS"] and set(out.failed) == {"005930.KS"}
    # Naver 只是没有数据（NoDataError）：不算失败
    out = await KoreaPriceSource(Fake("naver"), Fake("yfinance", intraday={"000660.KS": frame()})).intraday_bars(*args)
    assert out.failed == {}
