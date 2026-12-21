"""延迟探针（latency_probe.py）：解析、分段、K 线定稿跟踪、汇总、两路轮询（假数据源，离线）。"""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta

import httpx
import pandas as pd
import pytest

from tickersentinel import latency_probe as lp
from tickersentinel.market_calendar import MarketCalendar
from tickersentinel.sources.prices_naver_kr import NaverKrPriceSource

T0 = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)  # 周一 10:00 美东，盘中


class Clock:
    def __init__(self, t: datetime):
        self.t = t

    def __call__(self) -> datetime:
        return self.t


def test_parse_rfc3339_nanoseconds_and_z():
    ts = lp.parse_rfc3339("2026-12-07T15:00:01.123456789Z")
    assert ts == datetime(2026, 12, 7, 15, 0, 1, 123456, tzinfo=UTC)
    assert lp.parse_rfc3339("2026-12-07T15:00:01Z") == datetime(2026, 12, 7, 15, 0, 1, tzinfo=UTC)
    assert lp.parse_rfc3339("2026-12-07T15:00:01.5Z").microsecond == 500000


def test_epoch_to_utc_by_magnitude():
    s = T0.timestamp()
    assert lp.epoch_to_utc(int(s)) == T0
    assert lp.epoch_to_utc(str(int(s * 1000))) == T0  # Yahoo 推流：毫秒、字符串
    assert lp.epoch_to_utc(int(s * 1_000_000)) == T0
    assert lp.epoch_to_utc(None) is None and lp.epoch_to_utc("x") is None and lp.epoch_to_utc(0) is None


def test_epoch_to_utc_accepts_timestamp():
    ts = lp.epoch_to_utc(pd.Timestamp("2026-12-18 10:09:05", tz="America/New_York"))
    assert ts == datetime(2026, 12, 18, 15, 9, 5, tzinfo=UTC) and type(ts) is datetime
    assert lp.epoch_to_utc(T0) == T0
    assert lp.epoch_to_utc(pd.NaT) is None and lp.epoch_to_utc(float("nan")) is None


def test_yahoo_rest_leg_recorded_from_timestamp_metadata(tmp_path, monkeypatch):
    """yfinance 1.7 的 history_metadata["regularMarketTime"] 是 Timestamp：yahoo_rest 这一路要记得下来（2026-12-18 一条都没有）。"""
    class FakeTicker:
        def __init__(self, sym):
            self.history_metadata = {"regularMarketTime": pd.Timestamp("2026-12-07 09:59:58", tz="America/New_York"),
                                     "regularMarketPrice": 100.5}

        def history(self, **kw):
            return pd.DataFrame({"Close": [100.0]}, index=[pd.Timestamp("2026-12-07 09:59", tz="America/New_York")])

    monkeypatch.setattr("yfinance.Ticker", FakeTicker)
    probe = _probe(tmp_path, ["MU"], Clock(T0))
    probe._yahoo_rest_one("MU")
    probe._fh.close()
    assert [(s.leg, s.segment, s.lag, s.price) for s in probe.samples] == [
        ("yahoo_bar", "regular", 60.0, 100.0), ("yahoo_rest", "regular", 2.0, 100.5)]


def test_yahoo_ws_roundtrip_with_yfinance_decoder():
    """用 yfinance 自己的 protobuf 编一条推流，再按探针的路子解：代码、毫秒时间、价都对得上。"""
    pytest.importorskip("yfinance.live")
    from yfinance.live import BaseWebSocket
    from yfinance.pricing_pb2 import PricingData

    pd_msg = PricingData(id="MU", price=101.25, time=int(T0.timestamp() * 1000) + 250, market_hours=1)
    wire = json.dumps({"type": "pricing", "message": base64.b64encode(pd_msg.SerializeToString()).decode()})
    decoded = BaseWebSocket(verbose=False)._decode_message(json.loads(wire)["message"])
    sym, ts, price, mh = lp.parse_yahoo_ws(decoded)
    assert (sym, price, mh) == ("MU", 101.25, "1")
    assert ts == T0 + timedelta(milliseconds=250)
    assert lp.parse_yahoo_ws({"id": "MU"}) is None


def test_parse_alpaca_latest_and_stream():
    latest = {"trades": {"MU": {"t": "2026-12-07T14:59:59.900000001Z", "p": 100.5, "s": 10},
                         "SPY": {"t": "2026-12-07T14:59:58Z", "p": 600}}}
    got = lp.parse_alpaca_latest(latest)
    assert got["MU"] == (datetime(2026, 12, 7, 14, 59, 59, 900000, tzinfo=UTC), 100.5)
    assert got["SPY"][1] == 600.0
    assert lp.parse_alpaca_latest({"trades": None}) == {}

    frame = [{"T": "success", "msg": "authenticated"},
             {"T": "t", "S": "MU", "p": 100.6, "t": "2026-12-07T15:00:00.000123456Z", "s": 5},
             {"T": "q", "S": "MU"},
             {"T": "error", "code": 406, "msg": "connection limit exceeded"}]
    trades, control = lp.parse_alpaca_stream(frame)
    assert trades == [("MU", datetime(2026, 12, 7, 15, 0, 0, 123, tzinfo=UTC), 100.6)]
    assert [m["T"] for m in control] == ["success", "error"]


def test_us_segment():
    cal = MarketCalendar("XNYS")
    et = lp.ET
    at = lambda d, h, m: datetime(2026, 12, d, h, m, tzinfo=et).astimezone(UTC)  # noqa: E731 - 测试里的简写
    assert lp.us_segment(at(7, 3, 59), cal) == "off"  # 周一 04:00 以前是夜盘
    assert lp.us_segment(at(7, 4, 0), cal) == "pre"
    assert lp.us_segment(at(7, 9, 30), cal) == "regular"
    assert lp.us_segment(at(7, 16, 0), cal) == "post"
    assert lp.us_segment(at(7, 20, 0), cal) == "off"
    assert lp.us_segment(at(6, 12, 0), cal) == "off"  # 周日
    # 提前收盘：感恩节次日 13:00 收盘，13:30 已经是盘后
    assert lp.us_segment(datetime(2026, 11, 27, 13, 30, tzinfo=et).astimezone(UTC), cal) == "post"


def test_bar_tracker_first_seen_and_finalization():
    tr = lp.BarTracker()
    m0, m1 = T0, T0 + timedelta(minutes=1)
    tr.update("000660.KS", [(m0, 100.0, 10.0)], m0 + timedelta(seconds=20))  # 正在形成就看到了
    tr.update("000660.KS", [(m0, 101.0, 15.0)], m0 + timedelta(seconds=50))
    tr.update("000660.KS", [(m0, 102.0, 18.0), (m1, 102.0, 1.0)], m1 + timedelta(seconds=5))  # 这一分钟结束后 5 秒还在改
    tr.update("000660.KS", [(m0, 102.0, 18.0), (m1, 103.0, 2.0)], m1 + timedelta(seconds=30))
    st = tr.stats()
    assert sorted(st["first_s"]) == [5.0, 20.0]
    assert st["final_s"] == [5.0]  # m0 定稿于结束后 5 秒；m1 最后一次看到时还在变，不算


def test_summarize_groups_by_leg_and_segment():
    s = [lp.Sample(T0 + timedelta(seconds=i), "alpaca_ws", "MU", T0 + timedelta(seconds=i) - timedelta(milliseconds=50 * (i + 1)),
                   100.0, "regular") for i in range(10)]
    s.append(lp.Sample(T0, "yahoo_rest", "MU", T0 - timedelta(seconds=2), 100.0, "regular"))
    s.append(lp.Sample(T0, "yahoo_bar", "MU", None, 100.0, "regular"))  # 没有时刻的不进汇总
    out = lp.summarize(s, {"alpaca_ws": ["RuntimeError: 406"]}, clock_note="本机时钟偏差：+3 ms")
    lines = out.splitlines()
    assert lines[0].startswith("本机时钟偏差")
    yahoo = next(line for line in lines if line.startswith("yahoo_rest"))
    alpaca = next(line for line in lines if line.startswith("alpaca_ws"))
    assert lines.index(yahoo) < lines.index(alpaca)  # 按 LEGS 的顺序
    assert "0.28" in alpaca  # 中位 (0.25 + 0.30) / 2
    assert "alpaca_ws 出错 1 次" in out
    assert "（没有样本）" in lp.summarize([])


def _probe(tmp_path, symbols, clock, **kw):
    return lp.LatencyProbe(symbols, every=10, out_dir=tmp_path, alpaca=("id", "secret"), now=clock, **kw)


async def test_poll_alpaca_records_lag_and_errors(tmp_path):
    clock = Clock(T0)
    probe = _probe(tmp_path, ["MU", "000660.KS"], clock)
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["symbols"] = req.url.params["symbols"]
        seen["auth"] = req.headers.get("APCA-API-KEY-ID")
        return httpx.Response(200, json={"trades": {"MU": {"t": "2026-12-07T14:59:59.5Z", "p": 100.0}}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await probe.poll_alpaca(client)
    assert seen == {"symbols": "MU", "auth": "id"}  # 首尔代码不发给 Alpaca
    (s,) = probe.samples
    assert (s.leg, s.symbol, s.segment, s.lag) == ("alpaca_rest", "MU", "regular", 0.5)

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(403, json={}))) as client:
        await probe.poll_alpaca(client)
    assert len(probe.errors["alpaca_rest"]) == 1 and len(probe.samples) == 1
    probe._fh.close()
    rows = (tmp_path / probe.csv_path.name).read_text(encoding="utf-8").splitlines()
    assert rows[0].split(",") == lp.CSV_HEADER and len(rows) == 2


class FakeNaver(NaverKrPriceSource):
    def __init__(self, payload, bars):
        super().__init__(client=httpx.AsyncClient())
        self.payload, self.bars, self.calls = payload, bars, []

    async def _get(self, url, params=None):
        return self.payload

    async def minutes(self, code, venue, start, end):
        self.calls.append((code, venue))
        return self.bars, {}


async def test_poll_naver_status_venue_and_bars(tmp_path):
    clock = Clock(datetime(2026, 12, 7, 0, 30, 20, tzinfo=UTC))  # 09:30:20 KST
    probe = _probe(tmp_path, ["000660.KS"], clock)
    payload = {"datas": [{"itemCode": "000660", "closePriceRaw": "1000000", "compareToPreviousClosePriceRaw": "5000",
                          "marketStatus": "OPEN", "localTradedAt": "2026-12-07T09:30:18+09:00",
                          "overMarketPriceInfo": {"overMarketStatus": "CLOSE", "tradingSessionType": "PRE_MARKET"}}]}
    m = pd.Timestamp("2026-12-07 00:30", tz=UTC)
    bars = pd.DataFrame({"close": [999000.0, 1000000.0], "volume": [10.0, 3.0]}, index=[m - pd.Timedelta(minutes=1), m])
    naver = FakeNaver(payload, bars)
    await probe.poll_naver(naver)
    assert naver.calls == [("000660", "KRX")]  # 正规时段开着：取 KRX 的 K 线
    legs = {s.leg: s for s in probe.samples}
    assert legs["naver_quote"].lag == 2.0 and legs["naver_quote"].segment == "regular"
    assert legs["naver_bar"].event == m.to_pydatetime() and legs["naver_bar"].segment == "krx"
    assert dict(probe.statuses) == {"OPEN | CLOSE/PRE_MARKET": 1}
    assert len(probe.tracker.seen) == 2

    payload["datas"][0].update(marketStatus="CLOSE")  # 都收了：只记报价，不取 K 线
    await probe.poll_naver(naver)
    assert naver.calls == [("000660", "KRX")]

    # 盘后：marketStatus 仍是 OPEN（KRX 盘后市场），K 线要取 NXT 的（2026-12-18 取成了 KRX）
    clock.t = datetime(2026, 12, 7, 7, 30, tzinfo=UTC)  # 16:30 KST
    payload["datas"][0].update(marketStatus="OPEN", overMarketPriceInfo={
        "overMarketStatus": "OPEN", "tradingSessionType": "AFTER_MARKET", "overPrice": "1,001,000"})
    await probe.poll_naver(naver)
    assert naver.calls[1:] == [("000660", "NXT")]
    assert [s.segment for s in probe.samples[-2:]] == ["post", "nxt"]
    probe._fh.close()


def test_fmt_secs_and_connection_lines():
    assert [lp.fmt_secs(v) for v in (0.256, 599.0, 1800.0, 7 * 3600.0)] == ["0.26", "599.00", "30.0m", "7.0h"]
    out = lp.summarize([], connections={"alpaca_ws": ["connected", "authenticated", "已订阅 2 只的成交", "connected"]})
    assert "alpaca_ws 连接：connected × 2；authenticated × 1；已订阅 2 只的成交 × 1" in out


async def test_clock_offset_shifts_receive_time(tmp_path, monkeypatch):
    """sntp 说本机慢 0.2 秒：收到时刻加上它，延迟跟着变大。"""
    async def fake_offset():
        return 0.2, "本机时钟偏差：+200 ms"

    async def no_poll(deadline):
        probe.add(lp.Sample(probe.now(), "alpaca_rest", "MU", T0 - timedelta(seconds=1), 1.0, "regular"))

    monkeypatch.setattr(lp, "clock_offset", fake_offset)
    probe = _probe(tmp_path, ["MU"], Clock(T0), ws=False)
    monkeypatch.setattr(probe, "poll_loop", no_poll)
    report = await probe.run(1)
    assert probe.samples[0].lag == pytest.approx(1.2)
    assert report.startswith("本机时钟偏差：+200 ms")
    assert probe.csv_path.with_suffix(".txt").read_text(encoding="utf-8").strip() == report
