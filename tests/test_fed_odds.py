"""sources/fed_odds.py：纽约联储 / Kalshi 的解析（截取的真实返回），议息概率快照（假的行情源、MockTransport），读库优先。全部离线。"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx
import pandas as pd
import pytest

from tickersentinel import fedwatch as fw
from tickersentinel.barstore import BarStore
from tickersentinel.sources import fed_odds as fo
from tickersentinel.sources.base import SourceError
from tickersentinel.sources.events_macro import macro_event
from tickersentinel.storage import Storage
from tickersentinel.timeutil import UTC

FIX = Path(__file__).parent / "fixtures" / "fed"
NOW = datetime(2026, 11, 6, 21, 30, tzinfo=UTC)  # 周五 16:30 美东，CME 还开着
PRICES = {(2026, 11): 96.1225, (2026, 12): 95.985, (2027, 1): 95.925, (2027, 2): 95.88, (2027, 3): 95.835,
          (2027, 4): 95.78, (2027, 5): 95.745, (2027, 6): 95.70, (2027, 7): 95.68}
OLD = {**PRICES, (2026, 12): 95.995}  # 一天前 12 月合约高 1bp：加息概率低约 5.7 个点


def load(name):
    return json.loads((FIX / name).read_text())


def fomc(day: date, n: int):
    return macro_event("FED", f"fomc:{day.year}-{n}", "美联储议息决议 + 记者会",
                       at=datetime(day.year, day.month, day.day, 19, tzinfo=UTC), source="fed")


PAGE = [fomc(date(2026, 9, 16), 6), fomc(date(2026, 10, 28), 7), fomc(date(2026, 12, 9), 8),
        fomc(date(2027, 1, 27), 1), fomc(date(2027, 3, 17), 2), fomc(date(2027, 4, 28), 3), fomc(date(2027, 6, 9), 4)]


class FakePage:
    def __init__(self, events=PAGE, error=None):
        self.list, self.error, self.calls = events, error, 0

    async def events(self):
        self.calls += 1
        if self.error:
            raise self.error
        return self.list


def zq_bars(prices=PRICES, old=OLD, now=NOW):
    out = {}
    for ym, p in prices.items():
        idx = pd.DatetimeIndex([now - timedelta(hours=30), now - timedelta(minutes=10)])
        out[fw.zq_symbol(*ym)] = pd.DataFrame({"open": [old[ym], p], "high": [old[ym], p], "low": [old[ym], p],
                                               "close": [old[ym], p], "volume": [10.0, 10.0]}, index=idx)
    return out


class FakeYF:
    def __init__(self, bars=None, error=None):
        self.bars, self.error, self.calls = bars if bars is not None else zq_bars(), error, []

    async def intraday_bars(self, symbols, start, end=None, *, prepost=False):
        self.calls.append(list(symbols))
        if self.error:
            raise self.error
        return {s: df for s, df in self.bars.items() if s in symbols}


def transport(kalshi=True, nyfed=True):
    def handler(req: httpx.Request):
        if req.url.host == "markets.newyorkfed.org":
            return httpx.Response(200, json=load("nyfed_effr.json")) if nyfed else httpx.Response(503)
        if req.url.host == "api.elections.kalshi.com":
            if not kalshi:
                return httpx.Response(500, text="down")
            if req.url.path.endswith("/candlesticks"):
                return httpx.Response(200, json=load("kalshi_candles.json"))
            assert req.url.params["series_ticker"] == "KXFEDDECISION"
            return httpx.Response(200, json=load("kalshi_events.json"))
        return httpx.Response(404)
    return httpx.MockTransport(handler)


def make(settings, *, storage=None, bars=None, yf=None, page=None, kalshi=True, nyfed=True, now=NOW):
    settings.macro.fed_odds.enabled = True
    st = storage or Storage(":memory:")
    for e in PAGE[2:4]:  # 事件表只收了未来 100 天：12 月、1 月两次
        st.upsert_event(e, now=now - timedelta(days=3))
    return fo.FedOddsSource(settings, storage=st, bars=bars, yf=yf or FakeYF(), fed_events=page or FakePage(),
                            http=httpx.AsyncClient(transport=transport(kalshi, nyfed)), clock=lambda: now)


# ───────── 解析 ─────────

def test_parse_effr():
    r = fo.parse_effr(load("nyfed_effr.json"))
    assert (r.day, r.effr, r.lower, r.upper) == (date(2026, 11, 5), 3.88, 3.75, 4.0)
    assert r.label == "3.75–4.00%"
    with pytest.raises(SourceError):
        fo.parse_effr({"refRates": []})


def test_kalshi_bucket_and_prob():
    assert [fo.kalshi_bucket(f"KXFEDDECISION-26DEC-{x}") for x in ("C26", "C25", "H0", "H25", "H26")] == [-50, -25, 0, 25, 50]
    assert fo.kalshi_bucket("KXFED-26DEC-T4.00") is None
    assert fo.kalshi_label(50) == "加息 >25bp" and fo.kalshi_label(-25) == "降息 25bp"
    assert fo.market_prob({"yes_bid_dollars": "0.7600", "yes_ask_dollars": "0.7700"}) == pytest.approx(0.765)
    assert fo.market_prob({"yes_bid": 76, "yes_ask": 77}) == pytest.approx(0.765)  # 旧格式：整数美分
    assert fo.market_prob({"yes_bid_dollars": "0", "yes_ask_dollars": "0", "last_price_dollars": "0.03"}) == pytest.approx(0.03)


def test_parse_kalshi_events():
    items = fo.parse_kalshi_events(load("kalshi_events.json"))
    assert [k.event for k in items] == ["KXFEDDECISION-26DEC", "KXFEDDECISION-27JAN", "KXFEDDECISION-27MAR",
                                        "KXFEDDECISION-27APR"]
    dec = items[0]
    assert dec.day == date(2026, 12, 9) and dec.month == (2026, 12)
    assert dec.probs == pytest.approx({-50: 0.005, -25: 0.01, 0: 0.245, 25: 0.765, 50: 0.015})
    assert dec.ranked()[0] == (25, pytest.approx(0.765))
    assert dec.markets[25] == "KXFEDDECISION-26DEC-H25" and dec.volume > 1e6
    mar = fo.match_kalshi(items, [fw.Meeting(date(2027, 3, 17))])  # 3 月的 strike_date 是 18:00Z（14:00 EDT）
    assert list(mar) == [date(2027, 3, 17)]
    moved = fo.match_kalshi(items, [fw.Meeting(date(2026, 12, 10))])  # 日期对不上时按年月对
    assert moved[date(2026, 12, 10)].event == "KXFEDDECISION-26DEC"


def test_parse_kalshi_candles():
    rows = fo.parse_kalshi_candles(load("kalshi_candles.json"))
    assert len(rows) == 6 and rows[-1][1] == pytest.approx(0.765)
    assert rows[0][0] < rows[-1][0] and rows[-1][0].tzinfo is not None


def test_cme_reference():
    sat = datetime(2026, 11, 7, 16, tzinfo=UTC)
    assert fo.cme_reference(sat) == datetime(2026, 11, 6, 22, tzinfo=UTC)  # 周五 17:00 美东（EST）
    wed_break = datetime(2026, 11, 4, 22, 30, tzinfo=UTC)  # 周三 17:30 美东：每天的停盘
    assert fo.cme_reference(wed_break) == datetime(2026, 11, 4, 22, tzinfo=UTC)
    assert fo.cme_reference(NOW) == NOW


# ───────── 快照 ─────────

async def test_snapshot_end_to_end(settings):
    page = FakePage()
    src = make(settings, page=page)
    snap = await src.snapshot()
    assert page.calls == 1  # 事件表只有两次会议，不够 4 次：补读日程页
    assert [o.meeting.day for o in snap.meetings] == [date(2026, 12, 9), date(2027, 1, 27), date(2027, 3, 17), date(2027, 4, 28)]
    dec = snap.next
    assert dec.moves == pytest.approx({0: 0.225, 25: 0.775})
    assert dec.change[25] == pytest.approx(5.7, abs=0.1)  # 较 24 小时前
    assert snap.lower == 3.75 and snap.rate.effr == 3.88 and snap.inferred is None
    assert snap.source == "yfinance" and snap.prices_at == NOW - timedelta(minutes=10)
    assert snap.kalshi[date(2026, 12, 9)].probs[25] == pytest.approx(0.765)
    assert set(snap.kalshi) <= {o.meeting.day for o in snap.meetings}
    line = snap.compact_line()
    assert line == "🏛 议息预期 12-09：加息 25bp 78%（24h +6） · 不变 22%（ZQ 期货）｜Kalshi 加息 25bp 77%"
    text = "\n".join(snap.lines(settings.tz))
    assert "目标区间 3.75–4.00%" in text and "2027-01-27 议息" in text and "Kalshi" in text
    js = snap.to_json()
    assert js["meetings"][0]["zq"] == {"0": 22.5, "25": 77.5} and js["meetings"][0]["kalshi"]["25"] == 76.5
    assert (await src.snapshot()) is snap  # 60 秒缓存
    await src.aclose()


async def test_kalshi_and_nyfed_down(settings):
    src = make(settings, kalshi=False, nyfed=False)
    snap = await src.snapshot()
    assert "kalshi" in snap.errors and "nyfed" in snap.errors
    assert snap.next.moves == pytest.approx({0: 0.225, 25: 0.775})  # 不知道当前区间：当次决议照样有（会议在下个月，用 11 月合约做锚）
    assert snap.next.levels is None and snap.lower is None
    assert "Kalshi" not in snap.compact_line()


async def test_everything_down_raises(settings):
    src = make(settings, kalshi=False, yf=FakeYF(error=SourceError("限流")), page=FakePage(error=SourceError("x")))
    src.storage = Storage(":memory:")
    with pytest.raises(SourceError):
        await src.snapshot()


async def test_prefers_fresh_barstore(settings, tmp_path):
    store = BarStore(tmp_path / "bars.sqlite3")
    for s, df in zq_bars().items():
        store.upsert(s, df, "yfinance")
    yf = FakeYF()
    snap = await make(settings, bars=store, yf=yf).snapshot()
    assert yf.calls == [] and snap.source == "barstore"
    assert snap.next.moves[25] == pytest.approx(0.775)
    # 库不新（采集没在跑）：现取
    later = NOW + timedelta(hours=2)
    yf2 = FakeYF(bars=zq_bars(now=later))
    snap2 = await make(settings, bars=store, yf=yf2, now=later).snapshot()
    assert yf2.calls and snap2.source == "yfinance"
    # 周末：库里最后一根在周五 17:00 收盘前不久，算新
    for s, df in zq_bars(now=datetime(2026, 11, 6, 22, 5, tzinfo=UTC)).items():
        store.upsert(s, df, "yfinance")
    sat = datetime(2026, 11, 7, 16, tzinfo=UTC)
    yf3 = FakeYF()
    snap3 = await make(settings, bars=store, yf=yf3, now=sat).snapshot()
    assert yf3.calls == [] and snap3.source == "barstore"
    store.close()


async def test_infers_range_right_after_decision(settings):
    """12-09 14:00 刚公布：纽约联储还是旧区间（12-08 的 EFFR），12 月合约已经按加息 25bp 定价 → 区间按期货推断为 4.00–4.25%。"""
    now = datetime(2026, 12, 9, 20, 30, tzinfo=UTC)
    dec = (9 * 3.88 + 22 * 4.13) / 31
    prices = {(2026, 12): 100 - dec, (2027, 1): 100 - 4.15, (2027, 2): 100 - 4.18, (2027, 3): 100 - 4.18,
              (2027, 4): 100 - 4.19, (2027, 5): 100 - 4.20, (2027, 6): 100 - 4.20, (2027, 7): 100 - 4.21}
    effr = {"refRates": [{"effectiveDate": "2026-12-08", "type": "EFFR", "percentRate": 3.88,
                          "targetRateFrom": 3.75, "targetRateTo": 4.0}]}

    def handler(req):
        if req.url.host == "markets.newyorkfed.org":
            return httpx.Response(200, json=effr)
        return httpx.Response(500)

    settings.macro.fed_odds.enabled = True
    settings.macro.fed_odds.kalshi = False
    st = Storage(":memory:")
    src = fo.FedOddsSource(settings, storage=st, yf=FakeYF(bars=zq_bars(prices, prices, now)), fed_events=FakePage(),
                           http=httpx.AsyncClient(transport=httpx.MockTransport(handler)), clock=lambda: now)
    snap = await src.snapshot()
    assert snap.inferred == 25 and snap.lower == pytest.approx(4.0)
    assert snap.next.meeting.day == date(2027, 1, 27)
    assert "按期货推断" in "\n".join(snap.lines(settings.tz))


async def test_history_from_store(settings, tmp_path):
    store = BarStore(tmp_path / "bars.sqlite3")
    for s, df in zq_bars().items():
        store.upsert(s, df, "yfinance")
    sat = datetime(2026, 11, 7, 12, tzinfo=UTC)  # Kalshi 的 K 线截取自周六上午
    src = make(settings, bars=store, now=sat)
    h = await src.history(sat - timedelta(days=2), sat)
    assert h["meeting"] == "2026-12-09"
    by = {x["bp"]: x for x in h["zq"]}
    assert set(by) == {0, 25}
    assert [p[1] for p in by[25]["points"]] == pytest.approx([71.8, 77.5], abs=0.1)
    assert h["kalshi"] and h["kalshi"][0]["points"][-1][1] == pytest.approx(76.5)
    store.close()


# ───────── 挂在宏观快照上：推送、/macro、对话 / 归因的提示词 ─────────

class FakeFed:
    def __init__(self, snap=None, error=None):
        self.snap, self.error, self.calls = snap, error, 0

    async def snapshot(self, now=None, *, use_cache=True):
        self.calls += 1
        if self.error:
            raise self.error
        return self.snap


async def test_macro_snapshot_carries_fed_odds(settings, calendar):
    from test_macro import FakeYF as MacroYF, frame, ind, treasury_http

    from tickersentinel.agents.render import macro_prompt_lines, render_macro, render_macro_compact
    from tickersentinel.sources.macro import MacroSource

    fsnap = await make(settings).snapshot()
    for th in settings.universe.themes.values():
        th.indicators = []
    settings.macro.indicators = [ind(key="us10y", name="美债10年", symbol="^TNX", kind="yield", group="利率")]
    yf = MacroYF({"^TNX": frame({"2026-11-05 15:00": 4.0, "2026-11-06 15:00": 4.02})})
    src = MacroSource(settings, calendar, yf=yf, http=treasury_http(), fed=FakeFed(fsnap))
    snap = await src.snapshot(NOW)
    assert snap.fed is fsnap
    compact = "\n".join(render_macro_compact(snap, settings))
    assert "🏛 议息预期 12-09：加息 25bp 78%" in compact
    assert "**议息预期**" in render_macro(snap, settings).body and "2027-03-17 议息" in render_macro(snap, settings).body
    prompt = "\n".join(macro_prompt_lines(snap, settings))
    assert "议息预期（30 天联邦基金期货" in prompt and "Kalshi" in prompt
    assert snap.to_json()["fed_odds"]["meetings"][0]["day"] == "2026-12-09"
    settings.macro.fed_odds.in_alert = False
    assert "议息" not in "\n".join(render_macro_compact(snap, settings))

    bad = await MacroSource(settings, calendar, yf=yf, http=treasury_http(), fed=FakeFed(error=SourceError("x"))).snapshot(NOW)
    assert bad.fed is None and "fed_odds" in bad.errors and bad.quotes
    settings.macro.fed_odds.enabled = False  # 关掉时不取
    off = FakeFed(fsnap)
    assert (await MacroSource(settings, calendar, yf=yf, http=treasury_http(), fed=off).snapshot(NOW)).fed is None
    assert off.calls == 0


# ───────── 慢 / 挂掉的数据源不拖住快照；库新不新；决议刚公布 ─────────

def counting_transport(counts, *, nyfed_delay=0.0, nyfed_ok=True, kalshi_delay=0.0):
    import asyncio

    async def handler(req: httpx.Request):
        host = req.url.host
        counts[host] = counts.get(host, 0) + 1
        if host == "markets.newyorkfed.org":
            await asyncio.sleep(nyfed_delay)
            return httpx.Response(200, json=load("nyfed_effr.json")) if nyfed_ok else httpx.Response(503)
        if host == "api.elections.kalshi.com":
            await asyncio.sleep(kalshi_delay)
            return httpx.Response(200, json=load("kalshi_events.json"))
        return httpx.Response(404)
    return httpx.MockTransport(handler)


async def test_failed_nyfed_is_not_retried_on_every_snapshot(settings):
    counts = {}
    src = make(settings)
    src._http = httpx.AsyncClient(transport=counting_transport(counts, nyfed_ok=False))
    snap = await src.snapshot()
    assert "nyfed" in snap.errors and counts["markets.newyorkfed.org"] == 1
    snap = await src.snapshot(use_cache=False)  # 10 分钟内：不再请求，直接报上次的错
    assert "不再重试" in snap.errors["nyfed"] and counts["markets.newyorkfed.org"] == 1
    src._rate.failed_at -= fo.NEG_TTL + 1  # 过了退避期：再试一次
    await src.snapshot(use_cache=False)
    assert counts["markets.newyorkfed.org"] == 2
    await src.aclose()


async def test_failed_meetings_page_is_not_reread_on_every_snapshot(settings):
    page = FakePage(error=SourceError("日程页挂了"))
    src = make(settings, page=page)  # 事件表只有两次会议：不够 4 次，要补读日程页
    snap = await src.snapshot()
    assert page.calls == 1 and [o.meeting.day for o in snap.meetings][:2] == [date(2026, 12, 9), date(2027, 1, 27)]
    await src.snapshot(use_cache=False)
    await src.snapshot(use_cache=False)
    assert page.calls == 1
    await src.aclose()


async def test_slow_sources_serve_the_last_value_and_refresh_in_background(settings, monkeypatch):
    """缓存过期、纽约联储和 Kalshi 都挂着不返回：快照最多等 STALE_WAIT 就用旧值，请求在后台接着跑、下一次用上。"""
    import asyncio
    import time as _time

    monkeypatch.setattr(fo, "STALE_WAIT", 0.05)
    counts = {}
    src = make(settings)
    first = await src.snapshot()
    assert first.rate is not None and date(2026, 12, 9) in first.kalshi
    src._http = httpx.AsyncClient(transport=counting_transport(counts, nyfed_delay=0.5, kalshi_delay=0.5))
    src._rate.at -= fo.RATE_TTL + 1
    src._kalshi.at -= settings.macro.fed_odds.kalshi_cache_seconds + 1
    t0 = _time.monotonic()
    snap = await src.snapshot(use_cache=False)
    assert _time.monotonic() - t0 < 0.4  # 没等那 0.5 秒
    assert snap.rate == first.rate and date(2026, 12, 9) in snap.kalshi and "nyfed" not in snap.errors
    await asyncio.gather(src._rate.task, src._kalshi.task)  # 后台请求做完：更新了缓存
    assert src._rate.fresh(fo.RATE_TTL) and counts == {"markets.newyorkfed.org": 1, "api.elections.kalshi.com": 1}
    await src.aclose()


async def test_live_collector_counts_as_fresh_store_and_fallback_download_is_cached(settings, tmp_path):
    import json as _json

    store = BarStore(tmp_path / "bars.sqlite3")
    for s, df in zq_bars().items():
        store.upsert(s, df, "yfinance")
    later = NOW + timedelta(hours=2)  # ZQ 两个小时没成交（夜里成交稀 / CME 节假日）
    st = Storage(":memory:")
    st.kv_set(fo.HEARTBEAT_KEY, _json.dumps({"bars": {"last_ok": (later - timedelta(minutes=2)).isoformat()}}))
    yf = FakeYF(bars=zq_bars(now=later))
    snap = await make(settings, storage=st, bars=store, yf=yf, now=later).snapshot()
    assert yf.calls == [] and snap.source == "barstore"  # 采集两分钟前刚成功过：库是新的，不现取
    # 没有心跳（采集没在跑）：现取，但 5 分钟内的下一次快照用缓存，不再下载
    yf2 = FakeYF(bars=zq_bars(now=later))
    src = make(settings, bars=store, yf=yf2, now=later)
    assert (await src.snapshot()).source == "yfinance" and len(yf2.calls) == 1
    assert (await src.snapshot(use_cache=False)).source == "yfinance" and len(yf2.calls) == 1
    store.close()


async def test_decided_meeting_drops_out_while_futures_lag(settings):
    """12-09 14:00 美东刚公布，Yahoo 的 ZQ 延迟 10 分钟、最后一根还在 13:55：下一次会议是 1 月（不是刚开完的 12 月），
    不按决议前的价格推断变动，并注明期货还停在决议之前。"""
    now = datetime(2026, 12, 9, 19, 5, tzinfo=UTC)
    effr = {"refRates": [{"effectiveDate": "2026-12-08", "type": "EFFR", "percentRate": 3.88,
                          "targetRateFrom": 3.75, "targetRateTo": 4.0}]}

    def handler(req):
        if req.url.host == "markets.newyorkfed.org":
            return httpx.Response(200, json=effr)
        return httpx.Response(500)

    settings.macro.fed_odds.enabled = True
    settings.macro.fed_odds.kalshi = False
    prices = {(2026, 12): 100 - (9 * 3.88 + 22 * 4.13) / 31, **{(2027, m): 100 - 4.15 for m in range(1, 8)}}
    src = fo.FedOddsSource(settings, storage=Storage(":memory:"), yf=FakeYF(bars=zq_bars(prices, prices, now)),
                           fed_events=FakePage(), http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
                           clock=lambda: now)
    snap = await src.snapshot()
    assert snap.prices_at == now - timedelta(minutes=10)
    assert snap.next.meeting.day == date(2027, 1, 27) and snap.lagging == date(2026, 12, 9)
    assert snap.inferred is None and snap.lower == 3.75
    assert "期货还停在 12-09 决议之前" in snap.compact_line()
    assert "期货还停在 12-09 决议之前" in "\n".join(snap.lines(settings.tz))
    assert snap.to_json()["lagging"] == "2026-12-09"
    await src.aclose()


def test_month_end_decision_not_amplified_into_a_move():
    """2026-04-29 决议不变，4 月会前 EFFR 月均比纽约联储最新一天高 0.5bp（月末、缴税日常见）：原来只用 4 月合约反推，
    放大 w/(1−w) = 29 倍成 +14.5bp、取整成“加息 25bp”，目标区间凭空多一档、约 43 小时。5 月合约干净，用它就是不变。"""
    meetings = [fw.Meeting(date(2026, 3, 18)), fw.Meeting(date(2026, 4, 29)), fw.Meeting(date(2026, 6, 17)),
                fw.Meeting(date(2026, 7, 29))]
    now = datetime(2026, 4, 29, 20, 30, tzinfo=UTC)  # 决议后半小时
    effr = 3.88
    w = meetings[1].weight
    prices = {(2026, 4): 100 - (w * (effr + 0.005) + (1 - w) * effr), (2026, 5): 100 - effr, (2026, 6): 100 - 3.95,
              (2026, 7): 100 - 4.0, (2026, 8): 100 - 4.05}
    closes = {s: df["close"] for s, df in zq_bars(prices, prices, now).items()}
    rate = fo.PolicyRate(day=date(2026, 4, 28), effr=effr, lower=3.75, upper=4.0)
    _, lower, inferred = fo.compute(closes, now, meetings, rate, 2)
    assert inferred == 0 and lower == pytest.approx(3.75)


async def test_kalshi_old_value_not_served_forever(settings):
    """Kalshi 一直取不到：失败 / 退避期里沿用旧值最多 KALSHI_MAX_STALE；更旧的当没有值、记进 errors，
    不然推送里和随 CPI 变了的 ZQ 并排的是几小时前的 Kalshi 报价（bars-6）。"""
    src = make(settings)
    first = await src.snapshot()
    assert date(2026, 12, 9) in first.kalshi
    src._http = httpx.AsyncClient(transport=transport(kalshi=False))
    src._kalshi.at -= settings.macro.fed_odds.kalshi_cache_seconds + 1  # 刚过期：失败时还用旧值
    snap = await src.snapshot(use_cache=False)
    assert date(2026, 12, 9) in snap.kalshi and "kalshi" not in snap.errors
    src._kalshi.at -= fo.KALSHI_MAX_STALE  # 旧值太旧：退避期里也不再拿出来
    snap = await src.snapshot(use_cache=False)
    assert not snap.kalshi and "kalshi" in snap.errors and "Kalshi" not in snap.compact_line()
    src._kalshi.failed_at -= fo.NEG_TTL + 1  # 退避期过了再试一次，仍失败：照样不用旧值
    snap = await src.snapshot(use_cache=False)
    assert not snap.kalshi and "kalshi" in snap.errors
    src._http = httpx.AsyncClient(transport=transport())
    src._kalshi.failed_at -= fo.NEG_TTL + 1  # 恢复：又有了
    snap = await src.snapshot(use_cache=False)
    assert date(2026, 12, 9) in snap.kalshi and "kalshi" not in snap.errors
    await src.aclose()
