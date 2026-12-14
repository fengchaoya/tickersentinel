"""成交量修补（jobs/sip_repair.py）：用 SIP 整天替换美股分钟线、修过的行不被 Yahoo 覆盖、哪天能修、哪些代码能修（离线）。"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pandas as pd
import pytest

from tickersentinel.barstore import BarStore
from tickersentinel.jobs import sip_repair as sr
from tickersentinel.jobs.collect import BarCollector
from tickersentinel.sources.base import PriceSource, SourceError
from tickersentinel.timeutil import ET

DAY = date(2026, 12, 1)  # 周二
OPEN = datetime(2026, 12, 1, 9, 30, tzinfo=ET)


def minutes(start: datetime, closes: list[float], volume: float) -> pd.DataFrame:
    idx = pd.date_range(start, periods=len(closes), freq="1min").tz_convert(UTC)
    return pd.DataFrame({"open": closes, "high": closes, "low": closes, "close": closes, "volume": volume}, index=idx)


class FakeSip(PriceSource):
    name = "sip"

    def __init__(self, data: dict[str, pd.DataFrame], fail: bool = False):
        self.data, self.fail, self.calls = data, fail, []

    async def intraday_bars(self, symbols, start, end=None, *, prepost=False):
        self.calls.append((list(symbols), start, end))
        if self.fail:
            raise SourceError("[alpaca] 429")
        return {s: df[(df.index >= start) & (df.index < end)] for s, df in self.data.items() if s in symbols}

    async def daily_bars(self, symbols, lookback_days):
        return {}


def test_repairable_symbols():
    assert all(sr.repairable(s) for s in ("MU", "SNDK", "QQQ", "BRK.B", "SKHY"))
    assert not any(sr.repairable(s) for s in ("ZQF27.CBT", "CL=F", "^IXIC", "BTC-USD", "000660.KS", "KRW=X", "basket:memory",
                                               "night:optics:XSHG", "mu"))


def test_due_days_waits_until_after_hours_settle(calendar):
    before = datetime(2026, 12, 1, 20, 10, tzinfo=ET)  # 盘后刚结束 10 分钟：SIP 还没齐
    after = datetime(2026, 12, 1, 20, 25, tzinfo=ET)
    assert sr.due_days(calendar, before, 2) == [date(2026, 11, 27), date(2026, 11, 30)]  # 今天还没到时候
    assert sr.due_days(calendar, after, 2) == [date(2026, 11, 30), DAY]
    assert sr.due_days(calendar, datetime(2026, 12, 6, 12, tzinfo=ET), 3) == [date(2026, 12, 2), date(2026, 12, 3), date(2026, 12, 4)]


def test_upsert_does_not_overwrite_repaired_rows(tmp_path):
    store = BarStore(tmp_path / "b.sqlite3")
    store.upsert("MU", minutes(OPEN, [100.0, 101.0], 0.0), "yfinance")
    store.replace_window("MU", *sr.day_window(DAY), minutes(OPEN, [100.0, 101.0], 500.0), sr.SIP_SOURCE)
    store.upsert("MU", minutes(OPEN, [100.5, 101.5, 102.0], 0.0), "yfinance")  # 采集器往前 40 分钟重取
    df = store.series(["MU"], OPEN - timedelta(hours=1), with_source=True)["MU"]
    assert list(df["close"]) == [100.0, 101.0, 102.0] and list(df["volume"]) == [500.0, 500.0, 0.0]
    assert list(df["source"]) == ["alpaca_sip", "alpaca_sip", "yfinance"]
    store.upsert("MU", minutes(OPEN, [99.0], 700.0), sr.SIP_SOURCE)  # 同一来源可以覆盖
    assert store.series(["MU"], OPEN, OPEN)["MU"]["volume"].iloc[0] == 700.0
    store.close()


def test_replace_window_keeps_night_and_other_days(tmp_path):
    store = BarStore(tmp_path / "b.sqlite3")
    start, end = sr.day_window(DAY)
    store.upsert("MU", minutes(start - timedelta(hours=2), [90.0], 10.0), "hyperliquid")  # 夜盘（02:00）
    store.upsert("MU", minutes(start, [100.0] * 3, 0.0), "yfinance")
    store.upsert("MU", minutes(end - timedelta(minutes=1), [101.0], 0.0), "yfinance")  # 19:59
    store.upsert("MU", minutes(end, [102.0], 0.0), "hyperliquid")  # 20:00 起是夜盘
    store.upsert("MU", minutes(start + timedelta(days=1), [103.0], 0.0), "yfinance")  # 第二天
    sip = minutes(start + timedelta(minutes=1), [100.2, 100.3], 800.0)
    assert store.replace_window("MU", start, end, sip, sr.SIP_SOURCE) == 2
    df = store.series(["MU"], start - timedelta(days=1), with_source=True)["MU"]
    assert list(df["source"]) == ["hyperliquid", "alpaca_sip", "alpaca_sip", "hyperliquid", "yfinance"]
    assert store.replace_window("MU", start, end, sip.iloc[:0], sr.SIP_SOURCE) == 0  # 空的不动
    store.close()


async def test_repair_replaces_days_and_records(tmp_path):
    store = BarStore(tmp_path / "b.sqlite3")
    store.upsert("MU", minutes(OPEN, [100.0] * 5, 0.0), "yfinance")
    pre = datetime(2026, 12, 1, 4, 0, tzinfo=ET)
    sip = FakeSip({"MU": pd.concat([minutes(pre, [99.0] * 3, 300.0), minutes(OPEN, [100.0] * 5, 900.0)])})
    now = datetime(2026, 12, 2, 12, tzinfo=ET)
    res = await sr.repair(store, sip, ["MU", "SNDK", "ZQF27.CBT"], [DAY], now=now)
    assert (res.days, res.pairs, res.rows, res.missing) == (1, 1, 8, [("SNDK", DAY)])
    assert sip.calls[0][0] == ["MU", "SNDK"]  # 期货不去问 SIP
    df = store.series(["MU"], pre - timedelta(minutes=1), with_source=True)["MU"]
    assert len(df) == 8 and set(df["source"]) == {"alpaca_sip"} and df["volume"].sum() == 300 * 3 + 900 * 5
    assert store.repaired(DAY) == {("MU", DAY), ("SNDK", DAY)}
    # 修过的跳过；force 重修
    again = await sr.repair(store, sip, ["MU", "SNDK"], [DAY], now=now)
    assert again.pairs == 0 and len(sip.calls) == 1
    assert (await sr.repair(store, sip, ["MU"], [DAY], force=True, now=now)).pairs == 1
    store.close()


async def test_repair_failure_is_retried_later(tmp_path):
    store = BarStore(tmp_path / "b.sqlite3")
    res = await sr.repair(store, FakeSip({}, fail=True), ["MU"], [DAY])
    assert res.pairs == 0 and res.errors and store.repaired(DAY) == set()


async def test_collector_repairs_after_settle_and_extra_symbols(tmp_path, calendar, settings):
    settings.bars.extra_symbols = ["QQQ"]
    store = BarStore(tmp_path / "b.sqlite3")
    sip = FakeSip({"QQQ": minutes(OPEN, [500.0] * 3, 1000.0)})
    col = BarCollector(settings, calendar, store, sip=sip)
    assert "QQQ" in col.targets() and col.targets()["QQQ"].prepost
    res = await col.repair_volume(datetime(2026, 12, 2, 12, tzinfo=ET))
    assert res.days == settings.bars.sip_repair_days  # 最近 5 个收完的交易日都去问了
    assert ("QQQ", DAY) in store.repaired(DAY)
    assert await BarCollector(settings, calendar, store).repair_volume() is None  # 没有 SIP 源：不修
    store.close()


def test_sip_source_needs_keys(settings):
    assert sr.sip_source(settings) is None  # 测试配置没有 key
    from pydantic import SecretStr

    settings.secrets.alpaca_api_key_id = SecretStr("k")
    settings.secrets.alpaca_api_secret_key = SecretStr("s")
    assert sr.sip_source(settings) is not None
    settings.bars.sip_repair = False
    assert sr.sip_source(settings) is None


@pytest.mark.parametrize("bad", [0, 31])
def test_sip_repair_days_bounds(settings, bad):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        type(settings.bars).model_validate({"sip_repair_days": bad})
