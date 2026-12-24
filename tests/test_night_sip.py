"""夜盘正股另存（jobs/night_sip.py）：night_bars 和 bars 里的 Hyperliquid 夜盘互不覆盖、21:00 补报批次用逐笔重建去掉场外报告、
20:00–21:00 用 BOATS、哪晚能取、取数失败下次再取、拆股换算、导出（离线）。"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta

import httpx
import pandas as pd
import pytest
from pydantic import SecretStr

from tickersentinel.barstore import BarStore
from tickersentinel.jobs import export as ex
from tickersentinel.jobs import night_sip as ns
from tickersentinel.jobs.collect import BarCollector
from tickersentinel.sources.base import SourceError
from tickersentinel.sources.prices_alpaca import AlpacaPriceSource
from tickersentinel.timeutil import ET

DAY = date(2026, 12, 15)  # 周二：夜盘 = 12-14 周一 20:00 → 12-15 04:00（美东）
START, XOPEN = datetime(2026, 12, 14, 20, 0, tzinfo=ET), datetime(2026, 12, 14, 21, 0, tzinfo=ET)
END = datetime(2026, 12, 15, 4, 0, tzinfo=ET)


def minutes(start: datetime, closes: list[float], volume: float = 100.0, **extra) -> pd.DataFrame:
    idx = pd.date_range(start, periods=len(closes), freq="1min").tz_convert(UTC)
    return pd.DataFrame({"open": closes, "high": closes, "low": closes, "close": closes, "volume": volume, **extra}, index=idx)


def trades(rows: list[tuple[datetime, float, float, str, tuple]]) -> pd.DataFrame:
    df = pd.DataFrame([{"price": p, "size": s, "exchange": x, "conditions": c} for _, p, s, x, c in rows])
    df.index = pd.DatetimeIndex([t for t, *_ in rows]).tz_convert(UTC)
    return df


class FakeAlpaca:
    """假的 Alpaca 源：bars / trades 按 [start, end) 切；fail=True 时抛 SourceError。"""

    def __init__(self, bars: dict[str, pd.DataFrame] | None = None, ticks: dict[str, pd.DataFrame] | None = None,
                 fail: bool = False):
        self.bars, self.ticks, self.fail, self.calls = bars or {}, ticks or {}, fail, []

    async def intraday_bars(self, symbols, start, end=None, *, prepost=False):
        self.calls.append(("bars", list(symbols), start, end))
        if self.fail:
            raise SourceError("[alpaca] 429")
        # 和真的一样：end 那一根也给（Alpaca 的 end 含端点），调用方自己切
        return {s: df[(df.index >= start) & (df.index <= end)] for s, df in self.bars.items() if s in symbols}

    async def trades(self, symbols, start, end):
        self.calls.append(("trades", list(symbols), start, end))
        if self.fail:
            raise SourceError("[alpaca] 429")
        return {s: df[(df.index >= start) & (df.index < end)] for s, df in self.ticks.items() if s in symbols}

    async def aclose(self):
        pass


def night_fixture(sym: str = "MU") -> ns.NightSources:
    boats = FakeAlpaca({sym: minutes(START, [100.0, 100.2, 100.1], 30.0, trades=3)})
    # SIP 的 21:00 那根被补报批次污染（最高最低是上一小时的整个区间、量很大），21:07 起正常；04:00 那根属于盘前
    sip_bars = pd.concat([minutes(XOPEN, [103.0], 9000.0, trades=900), minutes(XOPEN + timedelta(minutes=1), [101.0] * 6, 50.0),
                          minutes(XOPEN + timedelta(minutes=7), [100.5, 100.6], 40.0, trades=4), minutes(END, [99.0], 5000.0)])
    sip_bars.loc[sip_bars.index[0], ["high", "low"]] = [104.0, 98.0]
    ticks = trades([
        (XOPEN + timedelta(seconds=1), 98.0, 3000, "D", ("@", "T")),  # 补报批次（场外）：不要
        (XOPEN + timedelta(seconds=2), 104.0, 6000, "D", ("@", "T")),
        (XOPEN + timedelta(seconds=3), 100.3, 100, "Q", ("@", "T")),  # 交易所成交
        (XOPEN + timedelta(seconds=9), 100.4, 5, "Q", ("@", "T", "I")),  # 碎股：算量不算价
        (XOPEN + timedelta(minutes=5, seconds=30), 97.0, 200, "D", ("@", "T")),  # 21:05 那一小批补报
        (XOPEN + timedelta(minutes=5, seconds=40), 100.35, 200, "P", ("@", "T")),
        (XOPEN + timedelta(minutes=6), 100.5, 3, "Q", ("@", "T", "I")),  # 一分钟里只有碎股：没有这根
    ])
    return ns.NightSources(sip=FakeAlpaca({sym: sip_bars}, {sym: ticks}), boats=boats)


def test_night_window_and_due_nights(calendar):
    assert ns.night_window(DAY) == (START, END)
    assert ns.night_window(date(2026, 12, 21))[0] == datetime(2026, 12, 20, 20, 0, tzinfo=ET)  # 周一的夜盘从周日 20:00 起
    before = datetime(2026, 12, 15, 8, 20, tzinfo=ET)  # 迟报成交 .W 可以报到 08:15：08:30 以后才取当天的
    assert ns.due_nights(calendar, before, 2) == [date(2026, 12, 11), date(2026, 12, 14)]
    assert ns.due_nights(calendar, datetime(2026, 12, 15, 9, 0, tzinfo=ET), 2) == [date(2026, 12, 14), DAY]
    assert ns.due_nights(calendar, datetime(2026, 12, 9, 12, tzinfo=ET), 10) == [date(2026, 12, 7), date(2026, 12, 8),
                                                                                date(2026, 12, 9)]  # 12-07 以前没有交易所夜盘


def test_lit_bars_drop_trf_and_odd_lot_prices():
    sources = night_fixture()
    lit = ns.lit_bars(sources.sip.ticks["MU"])
    first = lit.loc[XOPEN.astimezone(UTC)]
    assert (first.open, first.high, first.low, first.close) == (100.3, 100.3, 100.3, 100.3)  # 补报的 98 / 104 不进来
    assert first.volume == 105 and first.trades == 2  # 碎股算量和笔数
    assert lit.loc[(XOPEN + timedelta(minutes=5)).astimezone(UTC)].close == 100.35
    assert (XOPEN + timedelta(minutes=6)).astimezone(UTC) not in lit.index  # 只有碎股的那一分钟没有 K 线
    assert ns.lit_bars(None).empty and ns.lit_bars(sources.sip.ticks["MU"].iloc[:2]).empty  # 全是场外报告


async def test_collect_nights_stores_separately_and_keeps_hyperliquid(tmp_path):
    store = BarStore(tmp_path / "b.sqlite3")
    hl = minutes(START, [100.0 + i * 0.01 for i in range(480)], 2.0)
    store.upsert("MU", hl, "hyperliquid")
    before = store.series(["MU"], START, END, with_source=True)["MU"]
    now = datetime(2026, 12, 15, 9, 0, tzinfo=ET)
    res = await ns.collect_nights(store, night_fixture(), ["MU", "ZQF27.CBT", "000660.KS"], [DAY, date(2026, 12, 1)], now=now)
    assert (res.nights, res.pairs) == (1, 1)  # 12-01 早于第一个有夜盘的交易日：不取；期货、首尔代码不碰
    pd.testing.assert_frame_equal(store.series(["MU"], START, END, with_source=True)["MU"], before)  # Hyperliquid 一根没动

    night = store.night_series(["MU"], START, END + timedelta(hours=1))["MU"]
    src = night["source"]
    assert (src[night.index < XOPEN] == ns.BOATS_SOURCE).all() and (src[night.index < XOPEN]).size == 3
    lit_end = XOPEN + timedelta(minutes=ns.LIT_MINUTES)
    assert set(src[(night.index >= XOPEN) & (night.index < lit_end)]) == {ns.LIT_SOURCE}
    assert set(src[night.index >= lit_end]) == {ns.SIP_SOURCE}
    assert night.index.max() < END  # 04:00 那根属于盘前，不进夜盘
    assert night["high"].max() < 104 and night["low"].min() > 98  # SIP 21:00 那根被补报污染的高低点没进来
    assert night.loc[(XOPEN + timedelta(minutes=7)).astimezone(UTC), "trades"] == 4
    log = store.night_log(["MU"])
    assert log.to_dict("records")[0] | {"fetched_at": None} == {
        "symbol": "MU", "day": "2026-12-15", "rows": len(night), "sip_rows": len(night) - 3, "boats_rows": 3,
        "volume": float(night["volume"].sum()), "fetched_at": None}

    again = night_fixture()
    assert (await ns.collect_nights(store, again, ["MU"], [DAY], now=now)).nights == 0 and not again.sip.calls  # 取过的跳过
    assert (await ns.collect_nights(store, again, ["MU"], [DAY], now=now, force=True)).pairs == 1
    assert len(store.night_series(["MU"], START, END)["MU"]) == len(night)  # 重取是整晚替换，不重复


async def test_collect_nights_failure_retried_and_empty_recorded(tmp_path):
    store = BarStore(tmp_path / "b.sqlite3")
    now = datetime(2026, 12, 15, 9, 0, tzinfo=ET)
    bad = ns.NightSources(sip=FakeAlpaca(fail=True), boats=FakeAlpaca())
    res = await ns.collect_nights(store, bad, ["MU"], [DAY], now=now)
    assert res.errors and not store.nights_done(DAY)  # 出错不记：下次再取
    empty = ns.NightSources(sip=FakeAlpaca(), boats=FakeAlpaca())
    res = await ns.collect_nights(store, empty, ["MU"], [DAY], now=now)
    assert res.missing == [("MU", DAY)] and store.nights_done(DAY) == {("MU", DAY)}  # 一晚没成交：记 0 行、不再取
    assert store.night_coverage() == {"MU": (1, 0)}


async def test_collector_collects_night(tmp_path, calendar, settings):
    store = BarStore(tmp_path / "b.sqlite3")
    sources = night_fixture()
    col = BarCollector(settings, calendar, store, night_sip=sources)
    res = await col.collect_night(datetime(2026, 12, 15, 9, 0, tzinfo=ET), symbols=["MU"])
    assert res.pairs == 1 and res.nights == 7  # 默认往回查 30 个交易日，但 12-07 以前没有夜盘：12-07～12-15 七晚
    assert await BarCollector(settings, calendar, store).collect_night() is None  # 没有源：不取
    await col.aclose()


def test_night_sources_need_keys(settings):
    assert ns.night_sources(settings) is None
    settings.secrets.alpaca_api_key_id = SecretStr("k")
    settings.secrets.alpaca_api_secret_key = SecretStr("s")
    src = ns.night_sources(settings)
    assert src is not None and (src.sip.feed, src.boats.feed) == ("sip", "boats")
    settings.bars.night_sip = False
    assert ns.night_sources(settings) is None


def test_split_rescales_night_bars_too():
    st = BarStore(":memory:")
    day = date(2026, 12, 16)
    old = minutes(datetime(2026, 12, 15, 21, 30, tzinfo=ET), [300.0] * 60, 10.0).assign(source=ns.SIP_SOURCE, trades=1)
    new = minutes(datetime(2026, 12, 16, 21, 30, tzinfo=ET), [101.0] * 60, 10.0).assign(source=ns.SIP_SOURCE, trades=1)
    st.replace_night("ABC", *ns.night_window(day), old)
    st.replace_night("ABC", *ns.night_window(date(2026, 12, 17)), new)
    closes = {date(2026, 12, 14): 99.0, date(2026, 12, 15): 100.0, date(2026, 12, 16): 100.5, date(2026, 12, 17): 101.0}
    assert st.apply_split("ABC", day, 3.0, closes) == 60
    got = st.night_series(["ABC"], datetime(2026, 12, 14, tzinfo=UTC))["ABC"]
    assert got["close"].max() == pytest.approx(101.0) and got["volume"].iloc[0] == pytest.approx(30.0)


async def test_export_night(tmp_path, settings):
    store = BarStore(tmp_path / "b.sqlite3")
    await ns.collect_nights(store, night_fixture(), ["MU"], [DAY], now=datetime(2026, 12, 15, 9, tzinfo=ET))
    df = ex.night_frame(store, ["MU", "SNDK"], datetime(2026, 12, 1, tzinfo=UTC))
    assert list(df.columns) == ex.NIGHT_COLUMNS and set(df["session_day"]) == {"2026-12-15"}  # 20:00 以后算第二天
    assert df["ts_utc"].iloc[0] == "2026-12-15T01:00:00+00:00" and df["source"].iloc[0] == ns.BOATS_SOURCE
    nights = ex.night_nights(store, ["MU"], None)
    path = ex.write_table(df, tmp_path / "out" / "night.csv.gz", "night", settings, {"symbols": ["MU"]}, {"nights": nights})
    manifest = json.loads((tmp_path / "out" / "night.manifest.json").read_text())
    assert manifest["kind"] == "night" and manifest["nights"][0]["boats_rows"] == 3
    back = pd.read_csv(path)
    assert len(back) == len(df) and back["trades"].notna().all()
    assert ex.night_frame(store, ["SNDK"], datetime(2026, 12, 1, tzinfo=UTC)).empty


async def test_alpaca_trades_parse_paginate_and_delay(monkeypatch):
    from tickersentinel.sources import prices_alpaca as pa

    calls = []

    def handler(request: httpx.Request):
        q = dict(request.url.params)
        calls.append(q)
        assert request.url.path.endswith("/v2/stocks/trades")
        if "page_token" not in q:
            return httpx.Response(200, json={"trades": {"MU": [
                {"t": "2026-12-15T02:00:00.123456789Z", "x": "D", "p": 98.0, "s": 3000, "c": ["@", "T"], "i": 1, "z": "C"}]},
                "next_page_token": "p2"})
        return httpx.Response(200, json={"trades": {"MU": [
            {"t": "2026-12-15T02:00:03Z", "x": "Q", "p": 100.3, "s": 100, "c": ["@", "T"]},
            {"t": "2026-12-15T02:00:09Z", "x": "Q", "p": 100.4, "s": 5, "c": None}]}, "next_page_token": None})

    monkeypatch.setattr(pa, "utcnow", lambda: datetime(2026, 12, 15, 2, 30, tzinfo=UTC))
    src = AlpacaPriceSource("id", "secret", feed="sip", client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    got = await src.trades(["MU"], datetime(2026, 12, 15, 2, 0, tzinfo=UTC), datetime(2026, 12, 15, 2, 7, tzinfo=UTC))
    t = got["MU"]
    assert list(t["exchange"]) == ["D", "Q", "Q"] and t["conditions"].iloc[2] == () and t["size"].sum() == 3105
    assert calls[0]["feed"] == "sip" and calls[1]["page_token"] == "p2"
    assert calls[0]["end"] == "2026-12-15T02:07:00Z"
    monkeypatch.setattr(pa, "utcnow", lambda: datetime(2026, 12, 15, 2, 10, tzinfo=UTC))  # 免费账户只给 16 分钟以前的
    assert await src.trades(["MU"], datetime(2026, 12, 15, 2, 0, tzinfo=UTC), datetime(2026, 12, 15, 2, 7, tzinfo=UTC)) == {}
    assert len(calls) == 2
    boats = AlpacaPriceSource("id", "secret", feed="boats", client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    assert await boats.intraday_bars(["MU"], datetime(2026, 12, 15, 2, 0, tzinfo=UTC)) == {}  # BOATS 也按延迟数据：太近的不请求


def test_old_database_without_night_tables(tmp_path):
    """新版本还没打开过的旧库：只读打开（tsen export）时夜盘表当空的；可写打开时自动建表。"""
    import sqlite3

    path = tmp_path / "old.sqlite3"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE bars (symbol TEXT, ts INTEGER, open REAL, high REAL, low REAL, close REAL, volume REAL, source TEXT, "
                 "PRIMARY KEY (symbol, ts))")
    conn.commit()
    conn.close()
    ro = BarStore(path, readonly=True)
    assert ro.night_symbols() == [] and ro.night_coverage() == {} and ro.night_log().empty
    assert ex.night_frame(ro, ["MU"], datetime(2026, 12, 1, tzinfo=UTC)).empty
    ro.close()
    rw = BarStore(path)
    assert {r[1] for r in rw.conn.execute("PRAGMA table_info(night_bars)")} >= {"symbol", "ts", "close", "trades", "source"}
    assert rw.nights_done(DAY) == set()
