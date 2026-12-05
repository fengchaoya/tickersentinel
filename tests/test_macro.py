"""宏观快照：涨跌口径（较昨收 / 较美股收盘 / 24h / 近 1 小时）、财政部收益率曲线、附在异动推送里并入库、/macro 命令。全部离线。"""

import asyncio
import json
import sqlite3
from datetime import date, datetime

import httpx
import pandas as pd
import pytest

from tickersentinel.agents.attribution import Attributor
from tickersentinel.agents.chat import ChatAgent, IncomingMessage
from tickersentinel.agents.render import render_alert, render_macro
from tickersentinel.config import LLMTasks, MacroIndicator
from tickersentinel.jobs.monitor import IntradayMonitor
from tickersentinel.llm.client import LLMClient
from tickersentinel.news.hub import NewsHub
from tickersentinel.notify.console import ConsoleNotifier
from tickersentinel.sources.base import SourceError
from tickersentinel.sources.macro import MacroSource, build_quote, parse_treasury_csv
from tickersentinel.storage import Storage
from tickersentinel.timeutil import ET, UTC

from conftest import TARGET_DAY, FakePriceSource, at, build_market

TREASURY_CSV = ('Date,"1 Mo","2 Yr","5 Yr","10 Yr","20 Yr","30 Yr"\n'
                "10/20/2026,4.10,4.79,4.94,5.12,5.47,5.42\n10/19/2026,4.11,4.77,4.94,5.15,5.53,5.48\n")


def series(points: dict[str, float]) -> pd.Series:
    """{'2026-10-08 15:59': 100, ...}（美东时间）→ UTC 索引的分钟收盘价。"""
    idx = pd.DatetimeIndex([pd.Timestamp(k, tz=ET) for k in points]).tz_convert(UTC)
    return pd.Series(list(points.values()), index=idx)


def ind(**kw) -> MacroIndicator:
    base = dict(key="x", name="X", symbol="X", group="股指", kind="level", ref="close")
    return MacroIndicator(**{**base, **kw})


def test_close_reference_is_previous_trading_day_last_bar(calendar):
    # 10-09 周五盘中：较 10-08 最后一根（16:15 的 VIX 收盘也算在内，不截在 16:00）；近 1 小时
    close = series({"2026-10-08 15:59": 20.0, "2026-10-08 16:14": 21.0, "2026-10-09 09:00": 22.0, "2026-10-09 10:00": 23.1})
    q = build_quote(ind(), close, calendar, symbol="^VIX", off_hours=False)
    assert q.change_label == "较昨收" and q.change == pytest.approx(10.0)  # 23.1 / 21.0
    assert q.change_1h == pytest.approx(5.0)  # 23.1 / 22.0
    # 收益率：变化用 bp
    y = build_quote(ind(kind="yield"), series({"2026-10-08 15:00": 5.10, "2026-10-09 10:00": 5.135}), calendar,
                    symbol="^TNX", off_hours=False)
    assert y.change == pytest.approx(3.5) and y.fmt_change(y.change) == "+4bp" and y.fmt_value() == "5.13%"
    assert y.change_1h is None  # 一小时前没在交易：不给


def test_off_hours_futures_measure_since_us_close_and_24h_mode(calendar):
    # 周五 16:00 收盘后、周六：股指期货较“美股收盘那一刻”的期货价
    fut = series({"2026-10-09 15:59": 7000.0, "2026-10-09 16:59": 7070.0})
    q = build_quote(ind(off_hours_name="标普期货"), fut, calendar, symbol="ES=F", off_hours=True)
    assert q.name == "标普期货" and q.change_label == "较美股收盘" and q.change == pytest.approx(1.0) and q.off_hours
    # 24h：周一早上的“24 小时前”落在周日，往回找到周五最后一根
    oil = series({"2026-10-09 16:59": 100.0, "2026-10-12 08:00": 101.0, "2026-10-12 09:00": 98.98})
    o = build_quote(ind(kind="price", ref="24h"), oil, calendar, symbol="CL=F", off_hours=False)
    assert o.change_label == "24h" and o.change == pytest.approx(-1.02) and o.fmt_value() == "$98.98"
    assert o.change_1h == pytest.approx(-2.0)


def test_futures_lagging_right_after_us_close_is_not_whole_day_change(calendar):
    """16:05 刚收盘：期货在 Yahoo 上延迟 10–15 分钟，最后一根还在 15:55。原来参照按最后一根的时刻找“美股收盘”，
    找到的是前一天 16:00，“标普期货 较美股收盘 +1.5%”其实是今天一整天的涨幅（盘后财报异动最集中的时段）。
    参照按现在算：期货还没追上今天的收盘时不给变化；追上以后较今天 16:00。"""
    fut = series({"2026-10-08 16:00": 6000.0, "2026-10-09 15:55": 6090.0})
    spx = ind(off_hours_name="标普期货")
    now = pd.Timestamp("2026-10-09 16:05", tz=ET).to_pydatetime()
    q = build_quote(spx, fut, calendar, symbol="ES=F", off_hours=True, now=now)
    assert q.change is None and q.change_label == "较美股收盘"
    caught_up = series({"2026-10-08 16:00": 6000.0, "2026-10-09 15:59": 6090.0, "2026-10-09 16:10": 6096.09})
    later = pd.Timestamp("2026-10-09 16:22", tz=ET).to_pydatetime()
    q = build_quote(spx, caught_up, calendar, symbol="ES=F", off_hours=True, now=later)
    assert q.change == pytest.approx(0.1)  # 6096.09 / 6090（今天收盘那一刻）


async def test_snapshot_right_after_close_falls_back_to_spot_index(settings, calendar):
    """刚收盘、期货还没追上：快照改用现货指数的收盘（较昨收），不显示错位的“较美股收盘”。"""
    for th in settings.universe.themes.values():
        th.indicators = []
    settings.macro.indicators = [ind(key="spx", name="标普500", symbol="^GSPC", off_hours_symbol="ES=F",
                                     off_hours_name="标普期货")]
    yf = FakeYF({"^GSPC": frame({"2026-10-08 15:59": 100.0, "2026-10-09 15:59": 101.0}),
                 "ES=F": frame({"2026-10-08 16:00": 6000.0, "2026-10-09 15:55": 6090.0})})
    src = MacroSource(settings, calendar, yf=yf, http=treasury_http())
    now = pd.Timestamp("2026-10-09 16:05", tz=ET).to_pydatetime()
    q = (await src.snapshot(now)).get("spx")
    assert set(yf.asked[-1]) == {"^GSPC", "ES=F"}
    assert q.symbol == "^GSPC" and not q.off_hours and q.change_label == "较昨收" and q.change == pytest.approx(1.0)
    # 期货追上以后照常显示期货
    yf.bars["ES=F"] = frame({"2026-10-08 16:00": 6000.0, "2026-10-09 15:59": 6090.0, "2026-10-09 16:10": 6096.09})
    q = (await src.snapshot(pd.Timestamp("2026-10-09 16:22", tz=ET).to_pydatetime(), use_cache=False)).get("spx")
    assert q.symbol == "ES=F" and q.off_hours and q.change == pytest.approx(0.1)
    # 收盘很久以后（周六）只取期货
    await src.snapshot(datetime(2026, 10, 10, 14, 0, tzinfo=UTC), use_cache=False)
    assert yf.asked[-1] == ["ES=F"]


def kst_series(points: dict[str, float]) -> pd.Series:
    """{'2026-11-17 15:29': 2600, ...}（首尔时间）→ UTC 索引。"""
    idx = pd.DatetimeIndex([pd.Timestamp(k, tz="Asia/Seoul") for k in points]).tz_convert(UTC)
    return pd.Series(list(points.values()), index=idx)


def test_foreign_index_close_reference_uses_its_own_trading_day(calendar):
    """KOSPI 这类海外指数：“昨收”是当地上一个交易日的收盘。原来按美股日历取美东 24:00，落在首尔盘中（11-17 +4% 显示成 +0.7%）。"""
    days = {"2026-11-13": 2450.0, "2026-11-16": 2500.0}  # 周五、周一（中间是周末）
    pts = {f"{d} {hm}": v * f for d, v in days.items() for hm, f in (("09:00", 0.99), ("13:59", 1.01), ("15:29", 1.0))}
    after_close = kst_series({**pts, "2026-11-17 09:00": 2550.0, "2026-11-17 13:59": 2650.0, "2026-11-17 15:29": 2600.0})
    kospi = ind(symbol="^KS11")
    assert kospi.exchange_code == "XKRX"
    q = build_quote(kospi, after_close, calendar, symbol="^KS11", off_hours=False)
    assert q.change_label == "较昨收" and q.change == pytest.approx(4.0)  # 2600 / 2500
    morning = kst_series({**pts, "2026-11-17 09:00": 2520.0, "2026-11-17 11:00": 2544.5})  # 首尔上午 = 美东前一天晚上
    assert build_quote(kospi, morning, calendar, symbol="^KS11", off_hours=False).change == pytest.approx(1.78)
    # 带后缀的（创业板指 399006.SZ）同样按当地交易日；写了 exchange 的以它为准；美股的指数不受影响
    assert ind(symbol="399006.SZ").exchange_code == "XSHG"
    assert ind(symbol="^FOO", exchange="XTKS").exchange_code == "XTKS"
    assert ind(symbol="^VIX").exchange_code is None and ind(symbol="ES=F").exchange_code is None


def test_parse_treasury_csv():
    c = parse_treasury_csv(TREASURY_CSV)
    assert c.day == date(2026, 10, 20) and c.yields == {"2Y": 4.79, "5Y": 4.94, "10Y": 5.12, "30Y": 5.42}
    assert c.spread_2s10s_bp == pytest.approx(33.0)
    assert parse_treasury_csv("") is None and parse_treasury_csv("Date\n") is None


class FakeYF:
    def __init__(self, bars=None, error=None):
        self.bars, self.error, self.asked = bars or {}, error, []

    async def intraday_bars(self, symbols, start, end=None, *, prepost=False):
        self.asked.append(list(symbols))
        if self.error:
            raise self.error
        return {s: self.bars[s] for s in symbols if s in self.bars}


def frame(points):
    return pd.DataFrame({"close": series(points)})


def treasury_http(text=TREASURY_CSV, status=200):
    return httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(status, text=text)))


async def test_macro_source_snapshot_switches_to_futures_off_hours(settings, calendar):
    for th in settings.universe.themes.values():  # 这里只测基础宏观变量；板块指标另有测试
        th.indicators = []
    settings.macro.indicators = [
        ind(key="spx", name="标普500", symbol="^GSPC", off_hours_symbol="ES=F", off_hours_name="标普期货"),
        ind(key="us10y", name="美债10年", symbol="^TNX", kind="yield", group="利率"),
    ]
    yf = FakeYF({"^GSPC": frame({"2026-10-08 15:59": 100.0, "2026-10-09 10:00": 101.0}),
                 "ES=F": frame({"2026-10-09 15:59": 101.0, "2026-10-10 09:00": 100.0}),
                 "^TNX": frame({"2026-10-08 15:00": 5.0, "2026-10-09 10:00": 5.02})})
    src = MacroSource(settings, calendar, yf=yf, http=treasury_http())
    s = calendar.session(TARGET_DAY)
    snap = await src.snapshot(at(s, 60))
    assert yf.asked[-1] == ["^GSPC", "^TNX"] and snap.get("spx").change == pytest.approx(1.0)
    assert snap.curve.yields["10Y"] == 5.12 and snap.errors == {}
    assert (await src.snapshot(at(s, 61))) is snap  # 60 秒缓存
    weekend = await src.snapshot(datetime(2026, 10, 10, 14, 0, tzinfo=UTC), use_cache=False)
    assert yf.asked[-1] == ["ES=F", "^TNX"] and weekend.get("spx").name == "标普期货"
    assert "较美股收盘" in render_macro(weekend, settings).body

    partial = await MacroSource(settings, calendar, yf=FakeYF(error=SourceError("限流")),
                                http=treasury_http()).snapshot(at(s, 60))
    assert partial.quotes == [] and partial.curve is not None and "yfinance" in partial.errors  # 只剩官方曲线也给
    with pytest.raises(SourceError, match="全部取不到"):
        await MacroSource(settings, calendar, yf=FakeYF(error=SourceError("限流")),
                          http=treasury_http(status=503)).snapshot(at(s, 60))


def _only_tnx(settings):
    for th in settings.universe.themes.values():
        th.indicators = []
    settings.macro.indicators = [ind(key="us10y", name="美债10年", symbol="^TNX", kind="yield", group="利率")]
    return FakeYF({"^TNX": frame({"2026-10-08 15:00": 5.0, "2026-10-09 10:00": 5.02})})


async def test_slow_treasury_does_not_drop_whole_snapshot(settings, calendar):
    """财政部站点挂住（比 macro.timeout_seconds 还久）：原来 gather 等曲线等到整份快照被异动推送的 wait_for 取消，
    yfinance 已经拿到的变量也一起丢掉，下一条异动再等一遍。现在曲线最多等一半的时间，请求在后台接着跑、不重复发。"""
    settings.macro.timeout_seconds = 0.4
    yf = _only_tnx(settings)
    calls = []

    async def slow(req):
        calls.append(req.url)
        await asyncio.sleep(3)
        return httpx.Response(200, text=TREASURY_CSV)

    src = MacroSource(settings, calendar, yf=yf, http=httpx.AsyncClient(transport=httpx.MockTransport(slow)))
    now = at(calendar.session(TARGET_DAY), 60)
    snap = await asyncio.wait_for(src.snapshot(now), settings.macro.timeout_seconds)  # monitor._macro_snapshot 的等法
    assert snap.get("us10y") is not None and snap.curve is None and "treasury" in snap.errors
    again = await asyncio.wait_for(src.snapshot(now, use_cache=False), settings.macro.timeout_seconds)
    assert again.get("us10y") is not None and len(calls) == 1  # 上一次的请求还在后台跑：不再发一次
    src._treasury_cache.task.cancel()


async def test_failed_treasury_is_not_retried_every_snapshot(settings, calendar):
    """财政部返回错误：10 分钟内不再请求（每条异动都重试一遍等于每次都多等一个 HTTP 往返）；之前取到过的曲线照样用。"""
    yf = _only_tnx(settings)
    calls = []
    status = {"code": 503}

    def handler(req):
        calls.append(req.url)
        return httpx.Response(status["code"], text=TREASURY_CSV)

    src = MacroSource(settings, calendar, yf=yf, http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    now = at(calendar.session(TARGET_DAY), 60)
    snap = await src.snapshot(now)
    assert snap.curve is None and "treasury" in snap.errors and snap.get("us10y") is not None
    n = len(calls)
    snap = await src.snapshot(now, use_cache=False)
    assert len(calls) == n and "treasury" in snap.errors  # 负缓存：不再请求
    # 有旧值时：过期后刷新失败，沿用旧曲线
    status["code"] = 200
    src._treasury_cache.failed_at = None
    assert (await src.snapshot(now, use_cache=False)).curve.yields["10Y"] == 5.12
    status["code"] = 503
    src._treasury_cache.at -= 4 * 3600  # 3 小时缓存过期
    stale = await src.snapshot(now, use_cache=False)
    assert stale.curve.yields["10Y"] == 5.12 and "treasury" not in stale.errors


class FakeMacro:
    def __init__(self, snap=None, delay=0.0):
        self.snap, self.delay, self.calls = snap, delay, 0

    async def snapshot(self, now=None, *, use_cache=True):
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        return self.snap


async def make_snap(settings, calendar, now):
    settings.macro.indicators = [ind(key="us10y", name="美债10年", symbol="^TNX", kind="yield", group="利率"),
                                 ind(key="gold", name="黄金", symbol="GC=F", kind="price", ref="24h", group="大宗商品",
                                     in_alert=False)]
    yf = FakeYF({"^TNX": frame({"2026-10-08 15:00": 5.0, "2026-10-09 10:00": 5.08}),
                 "GC=F": frame({"2026-10-08 10:00": 4000.0, "2026-10-09 10:00": 4040.0})})
    return await MacroSource(settings, calendar, yf=yf, http=treasury_http()).snapshot(now)


async def test_alert_carries_macro_snapshot_and_stores_it(settings, calendar):
    settings.monitor.price.day_pct = [8.0, 12.0]
    settings.llm.tasks = LLMTasks(brief=[], attribution=[], events=[], chat=[])
    m = build_market(calendar, shocks={("MU", TARGET_DAY, 120 + i): -0.006 for i in range(5)})
    now = at(m.target, 125)
    snap = await make_snap(settings, calendar, now)
    macro = FakeMacro(snap)
    storage, notifier = Storage(":memory:"), ConsoleNotifier(echo=False)
    mon = IntradayMonitor(settings, calendar, FakePriceSource(m), storage, notifier,
                          Attributor(settings, NewsHub([], settings.universe), LLMClient(settings.llm)), macro=macro)
    [alert] = await mon.tick(now=now)
    await mon.drain()
    body = notifier.sent[0][1].body
    assert "🌐 **宏观**" in body and "美债10年 5.08%（+8bp）" in body and "黄金" not in body  # in_alert=False 不附
    assert "财政部官方收盘（10-20）" in body and macro.calls == 1
    row = storage.conn.execute("SELECT macro_json FROM alerts WHERE id = ?", (alert.id,)).fetchone()
    stored = json.loads(row[0])
    assert stored["us10y"]["value"] == 5.08 and stored["us10y"]["change"] == pytest.approx(8.0)
    assert stored["treasury"]["2Y"] == 4.79
    prompt = mon.attributor.build_prompt(alert, [], snap)
    assert "【宏观背景】" in prompt and "美债10年 5.08%" in prompt


async def test_slow_macro_does_not_block_alert(settings, calendar):
    settings.monitor.price.day_pct = [8.0, 12.0]
    settings.attribution.enabled = False
    settings.macro.timeout_seconds = 0.01
    m = build_market(calendar, shocks={("MU", TARGET_DAY, 120 + i): -0.006 for i in range(5)})
    storage, notifier = Storage(":memory:"), ConsoleNotifier(echo=False)
    mon = IntradayMonitor(settings, calendar, FakePriceSource(m), storage, notifier,
                          Attributor(settings, NewsHub([], settings.universe), LLMClient(settings.llm)),
                          macro=FakeMacro(None, delay=1))
    [alert] = await mon.tick(now=at(m.target, 125))
    assert "宏观" not in notifier.sent[0][1].body and alert.macro is None  # 超时就不附，异动照发


async def test_macro_command_replies_without_llm(settings, calendar):
    now = at(calendar.session(TARGET_DAY), 60)
    snap = await make_snap(settings, calendar, now)
    settings.llm.tasks = LLMTasks(brief=[], attribution=[], events=[], chat=[])
    agent = ChatAgent(settings, LLMClient(settings.llm), Storage(":memory:"), macro=FakeMacro(snap))
    for cmd in ("/macro", "宏观", "/M"):
        reply = await agent.handle(IncomingMessage(text=cmd, chat_id="oc_x"))
        assert reply.startswith("**🌐 宏观快照") and "美债10年 5.08%｜较昨收 +8bp" in reply and "黄金 $4,040｜24h +1.0%" in reply
    off = ChatAgent(settings, LLMClient(settings.llm), Storage(":memory:"))
    assert "没有开启" in await off.handle(IncomingMessage(text="/macro", chat_id="oc_x"))


def test_render_alert_without_macro_unchanged(settings, calendar):
    from tickersentinel.models import Alert, Trigger

    a = Alert(symbol="MU", ts=datetime(2026, 10, 9, 15, 0, tzinfo=UTC), price=100.0, prev_close=103.0,
              triggers=[Trigger("level", -1, -2.9, level_pct=3)], window_minutes=None, move_pct=-2.9,
              benchmark_move_pct=None, beta=None, abnormal_move_pct=None, volume_ratio=None)
    assert "宏观" not in render_alert(a, settings).body


def test_old_database_gets_macro_column(tmp_path):
    path = tmp_path / "old.sqlite3"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE alerts (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, symbol TEXT NOT NULL,"
                 " ts TEXT NOT NULL, session_day TEXT NOT NULL, rule TEXT NOT NULL, direction INTEGER NOT NULL, price REAL,"
                 " prev_close REAL, window_minutes INTEGER, move_pct REAL, benchmark_move_pct REAL, beta REAL,"
                 " abnormal_move_pct REAL, volume_ratio REAL, peers_json TEXT, triggers_json TEXT NOT NULL,"
                 " is_escalation INTEGER NOT NULL DEFAULT 0, message_id TEXT, attribution_text TEXT, attribution_json TEXT,"
                 " label TEXT, notes TEXT)")
    conn.commit()
    conn.close()
    st = Storage(path)
    assert "macro_json" in {r[1] for r in st.conn.execute("PRAGMA table_info(alerts)")}
    st.close()
