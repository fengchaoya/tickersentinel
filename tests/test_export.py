"""数据导出（jobs/export.py、tsen export）：分钟线库当行情源、事件特征、分钟线 / 日收盘 / 主库导出、manifest（离线）。"""

from __future__ import annotations

import argparse
import json
from datetime import UTC, date, datetime, timedelta

import pandas as pd
import pytest

from tickersentinel import cli
from tickersentinel.barstore import BarStore
from tickersentinel.jobs import export as ex
from tickersentinel.jobs.replay import run_replay
from tickersentinel.storage import Storage

from conftest import TARGET_DAY, FakePriceSource, build_market

T0 = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)  # 周二 10:00 美东


def minutes(start: datetime, closes: list[float]) -> pd.DataFrame:
    idx = pd.date_range(start, periods=len(closes), freq="1min")
    return pd.DataFrame({"open": closes, "high": closes, "low": closes, "close": closes, "volume": 1000.0}, index=idx)


def test_barstore_series_filters_by_source(tmp_path):
    store = BarStore(tmp_path / "b.sqlite3")
    store.upsert("MU", minutes(T0, [100.0, 101.0]), "yfinance")
    store.upsert("MU", minutes(T0 + timedelta(hours=10), [99.0]), "hyperliquid")
    day = store.series(["MU"], T0 - timedelta(hours=1), None, exclude=["hyperliquid"])["MU"]
    night = store.series(["MU"], T0 - timedelta(hours=1), None, sources=["hyperliquid"])["MU"]
    both = store.series(["MU"], T0 - timedelta(hours=1))["MU"]
    assert list(day["close"]) == [100.0, 101.0] and list(night["close"]) == [99.0] and len(both) == 3
    assert store.series(["MU"], T0, None, sources=[]) == {}
    store.close()


async def test_stored_price_source_splits_day_and_night(tmp_path):
    store = BarStore(tmp_path / "b.sqlite3")
    store.upsert("MU", minutes(T0, [100.0]), "yfinance")
    store.upsert("MU", minutes(T0 + timedelta(hours=10), [99.0]), "hyperliquid")

    class Daily(FakePriceSource):
        def __init__(self):
            self.asked = None

        async def daily_bars(self, symbols, lookback_days):
            self.asked = list(symbols)
            return {}

    daily = Daily()
    src = ex.StoredPriceSource(store, daily)
    day = await src.intraday_bars(["MU", "basket:memory"], T0 - timedelta(hours=1))
    night = await src.overnight_bars(["MU"], T0 - timedelta(hours=1))
    await src.daily_bars(["MU", "basket:memory"], 10)
    assert list(day) == ["MU"] and list(day["MU"]["close"]) == [100.0]
    assert list(night["MU"]["close"]) == [99.0]
    assert daily.asked == ["MU"]  # 伪代码不去数据源取
    store.close()


def test_bars_frame_long_format_with_session(tmp_path):
    store = BarStore(tmp_path / "b.sqlite3")
    store.upsert("MU", minutes(T0, [100.0, 101.0]), "yfinance")
    store.upsert("MU", minutes(T0 + timedelta(hours=10), [99.0]), "hyperliquid")
    store.upsert("SNDK", minutes(T0, [50.0]), "yfinance")
    df = ex.bars_frame(store, ["MU", "SNDK", "basket:memory", "NOPE"], T0 - timedelta(hours=1))
    assert list(df.columns) == ["symbol", "ts_utc", "open", "high", "low", "close", "volume", "session", "source"]
    assert list(df["symbol"]) == ["MU", "MU", "MU", "SNDK"]
    assert list(df["session"]) == ["day", "day", "night", "day"]
    assert list(df["source"]) == ["yfinance", "yfinance", "hyperliquid", "yfinance"]
    assert df["ts_utc"].iloc[0] == "2026-12-01T15:00:00+00:00"
    assert ex.bars_frame(store, ["NOPE"], T0).empty
    store.close()


def test_bars_frame_marks_weekend_contracts_and_replay_never_sees_them(tmp_path):
    from tickersentinel.barstore import PERP_COARSE_SOURCE, PERP_SOURCE

    store = BarStore(tmp_path / "b.sqlite3")
    store.upsert("xyz:SP500", minutes(T0, [7000.0, 7001.0]), PERP_SOURCE)
    store.upsert("xyz:SP500", minutes(T0 + timedelta(hours=1), [7002.0]), PERP_COARSE_SOURCE)
    store.upsert("MU", minutes(T0, [100.0]), PERP_SOURCE)  # 防御：就算有合约行混在正股代码下，回放也看不到
    df = ex.bars_frame(store, ["xyz:SP500"], T0 - timedelta(hours=1))
    assert list(df["session"]) == ["perp"] * 3 and set(df["source"]) == {PERP_SOURCE, PERP_COARSE_SOURCE}
    import asyncio

    got = asyncio.run(ex.StoredPriceSource(store, None).intraday_bars(["MU"], T0 - timedelta(hours=1), T0 + timedelta(hours=1)))
    assert got == {}
    store.close()


def test_hourly_frame(tmp_path):
    import pandas as pd

    store = BarStore(tmp_path / "b.sqlite3")
    idx = pd.date_range(T0, periods=3, freq="1h")
    store.upsert_hourly("xyz:SP500", pd.DataFrame({"open": 1.0, "high": 2.0, "low": 0.5, "close": [1.0, 1.5, 1.2], "volume": 3.0},
                                                  index=idx))
    df = ex.hourly_frame(store, ["xyz:SP500", "NOPE"], T0 + timedelta(hours=1))
    assert list(df.columns) == ex.HOURLY_COLUMNS and list(df["close"]) == [1.5, 1.2]
    assert df["ts_utc"].iloc[0] == "2026-12-01T16:00:00+00:00" and set(df["source"]) == {"hyperliquid"}
    assert ex.hourly_frame(store, ["NOPE"], T0).empty
    store.close()


async def test_daily_frame_has_exchange_close_times(calendar):
    class Daily(FakePriceSource):
        def __init__(self):
            pass

        async def daily_bars(self, symbols, lookback_days):
            idx = pd.DatetimeIndex(["2026-12-01", "2026-12-02"])
            kr = pd.DatetimeIndex(["2026-12-01"]).tz_localize("Asia/Seoul")
            return {"MU": pd.DataFrame({"close": [100.0, 101.0], "volume": [5e6, 6e6]}, index=idx),
                    "000660.KS": pd.DataFrame({"close": [1_000_000.0]}, index=kr),
                    "CL=F": pd.DataFrame({"close": [70.0]}, index=idx[:1])}

    df = await ex.daily_frame(Daily(), ["MU", "000660.KS", "CL=F", "basket:x"], 10)
    mu = df[df["symbol"] == "MU"]
    assert list(mu["day"]) == ["2026-12-01", "2026-12-02"]
    assert mu["close_utc"].iloc[0] == "2026-12-01T21:00:00+00:00"  # 16:00 美东
    assert list(mu["volume"]) == [5e6, 6e6]
    kr = df[df["symbol"] == "000660.KS"].iloc[0]
    assert (kr["day"], kr["exchange"], kr["close_utc"]) == ("2026-12-01", "XKRX", "2026-12-01T06:30:00+00:00")
    cl = df[df["symbol"] == "CL=F"].iloc[0]
    assert pd.isna(cl["exchange"]) and pd.isna(cl["close_utc"]) and pd.isna(cl["volume"])  # 期货没有交易日历；没有成交量列
    assert ex.exchange_for("SKHY") == "XNYS" and ex.exchange_for("KRW=X") is None and ex.exchange_for("night:a:XKRX") is None
    assert ex.session_close_utc("XNYS", date(2026, 12, 5)) is None  # 周六


def test_event_symbols_collects_members_and_benchmarks():
    ev = pd.DataFrame({"symbol_members": ["MU", "A.SZ;B.SZ", "MU"], "benchmark_members": ["SOXX", "", "WDC;STX"]})
    assert ex.event_symbols(ev) == ["MU", "A.SZ", "B.SZ", "SOXX", "WDC", "STX"]  # 先事件本身，再基准


def test_main_table_reads_readonly_and_filters(tmp_path):
    db = tmp_path / "main.sqlite3"
    st = Storage(db)
    st.conn.execute("INSERT INTO messages (sent_at, kind, title, body, channel, ok) VALUES (?, 'alert', 't1', 'b', 'console', 1)",
                    ("2026-11-01T00:00:00+00:00",))
    st.conn.execute("INSERT INTO messages (sent_at, kind, title, body, channel, ok) VALUES (?, 'brief', 't2', 'b', 'console', 1)",
                    ("2026-12-01T00:00:00+00:00",))
    st.conn.commit()
    st.close()
    before = db.stat().st_mtime_ns
    assert list(ex.main_table(db, "messages")["title"]) == ["t1", "t2"]
    assert list(ex.main_table(db, "messages", datetime(2026, 11, 15, tzinfo=UTC))["title"]) == ["t2"]
    assert ex.main_table(db, "alerts").empty and "label" in ex.main_table(db, "alerts").columns
    assert db.stat().st_mtime_ns == before
    assert ex.main_table(tmp_path / "missing.sqlite3", "alerts").empty
    with pytest.raises(ValueError):
        ex.main_table(db, "kv")


def test_write_table_manifest(tmp_path, settings):
    df = pd.DataFrame({"symbol": ["MU"], "x": [1]})
    path = ex.write_table(df, tmp_path / "out" / "events.csv", "events", settings, {"days": 3})
    m = json.loads((tmp_path / "out" / "events.manifest.json").read_text(encoding="utf-8"))
    assert (m["schema_version"], m["kind"], m["rows"], m["columns"], m["params"]) == (ex.SCHEMA_VERSION, "events", 1, ["symbol", "x"], {"days": 3})
    assert "MU" in m["rules"] and "day_pct" in json.dumps(m["rules"])
    assert pd.read_csv(path).equals(df)
    ex.write_table(df, tmp_path / "out" / "bars.csv.gz", "bars", settings, {})
    assert (tmp_path / "out" / "bars.manifest.json").exists() and pd.read_csv(tmp_path / "out" / "bars.csv.gz").equals(df)


async def test_replay_events_match_direct_replay(tmp_path, calendar, settings):
    """分钟线库当行情源重跑出来的异动和直接回放一模一样；特征来自当时的 Alert。"""
    crash = {("MU", TARGET_DAY, 120 + i): -0.006 for i in range(5)}
    m = build_market(calendar, n_prior=6, n_extra_days=2, shocks=crash, sigma_m=0.0002, sigma_e=0.0002)
    store = BarStore(tmp_path / "bars.sqlite3")
    for s, df in m.intraday.items():
        store.upsert(s, df, "yfinance")
    now = m.sessions[-1].close + timedelta(hours=1)
    days = len(m.sessions) - 6
    direct = await run_replay(settings, calendar, FakePriceSource(m), days=days, now=now)
    rep, ev, n = await ex.replay_events(settings, store, FakePriceSource(m), days=days, now=now)
    key = [(a.symbol, a.ts, a.headline.rule, a.direction) for _, a in direct.alerts]
    assert n == days and key and [(a.symbol, a.ts, a.headline.rule, a.direction) for _, a in rep.alerts] == key
    assert len(ev) == len(key)
    row = ev[(ev["symbol"] == "MU") & (ev["direction"] == -1)].iloc[0]
    a = next(a for _, a in rep.alerts if a.symbol == "MU" and a.direction == -1)
    assert row["ts_utc"] == a.ts.isoformat() and row["price"] == a.price and row["move_pts"] == a.headline.move_pct
    assert row["benchmark"] == a.benchmark and row["symbol_members"] == "MU"
    assert row["session_day"] == TARGET_DAY.isoformat()
    assert list(ev["nth_today"]) == list(ev.groupby(["symbol", "session_day"]).cumcount() + 1)
    assert ex.auto_days(store, calendar, now) == len(calendar.sessions_between(m.sessions[0].day, m.sessions[-1].day)) - ex.WARMUP_SESSIONS
    store.close()


async def test_replay_events_empty_store(tmp_path, calendar, settings):
    store = BarStore(tmp_path / "bars.sqlite3")
    _, ev, days = await ex.replay_events(settings, store, FakePriceSource(build_market(calendar)), now=datetime(2026, 10, 20, tzinfo=UTC))
    assert days == 0 and ev.empty
    store.close()


def _args(**kw) -> argparse.Namespace:
    base = {"kind": "events", "out": None, "days": None, "since": None, "symbols": None, "no_prices": False}
    return argparse.Namespace(**{**base, **kw})


async def test_cmd_export_events_writes_events_bars_daily(tmp_path, calendar, settings, monkeypatch):
    crash = {("MU", TARGET_DAY, 120 + i): -0.006 for i in range(5)}
    m = build_market(calendar, n_prior=6, n_extra_days=2, shocks=crash, sigma_m=0.0002, sigma_e=0.0002)
    store = BarStore(settings.resolve_path(settings.storage.bars_path))
    for s, df in m.intraday.items():
        store.upsert(s, df, "yfinance")
    store.close()
    monkeypatch.setattr("tickersentinel.sources.build_price_source", lambda s: FakePriceSource(m))
    monkeypatch.setattr(ex, "utcnow", lambda: m.sessions[-1].close + timedelta(hours=1))
    monkeypatch.setattr("tickersentinel.jobs.export.utcnow", lambda: m.sessions[-1].close + timedelta(hours=1))
    out = tmp_path / "exp"
    await cli.cmd_export(settings, _args(out=str(out), days=len(m.sessions) - 6))
    ev = pd.read_csv(out / "events.csv")
    bars = pd.read_csv(out / "bars.csv.gz")
    daily = pd.read_csv(out / "daily.csv")
    assert len(ev) and "MU" in set(bars["symbol"]) and "MU" in set(daily["symbol"])
    assert set(ex.event_symbols(ev)) <= set(bars["symbol"])
    for k in ("events", "bars", "daily"):
        assert json.loads((out / f"{k}.manifest.json").read_text(encoding="utf-8"))["kind"] == k


async def test_cmd_export_argument_errors(tmp_path, settings):
    with pytest.raises(SystemExit, match="--symbols"):
        await cli.cmd_export(settings, _args(kind="bars", out=str(tmp_path)))
    with pytest.raises(SystemExit, match="YYYY-MM-DD"):
        await cli.cmd_export(settings, _args(kind="alerts", since="12/01", out=str(tmp_path)))
    await cli.cmd_export(settings, _args(kind="alerts", out=str(tmp_path)))  # 主库不存在：空表
    assert (tmp_path / "alerts.csv").exists()


def test_git_commit_outside_source_checkout(monkeypatch, tmp_path):
    """macOS app / uv tool install（不是源码检出）：tsen_commit 记空、不报错（版本看 tsen_version）；检出不是 git 仓库时也一样。"""
    from tickersentinel import paths

    monkeypatch.setattr(paths, "source_checkout", lambda *a, **k: None)
    assert ex._git_commit() is None
    monkeypatch.setattr(paths, "source_checkout", lambda *a, **k: tmp_path)  # 有 pyproject、没有 .git（例如解开的 sdist）
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    assert ex._git_commit() is None
