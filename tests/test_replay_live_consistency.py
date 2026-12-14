"""回放与实盘的一致性（审查报告五-6）：同一份合成行情，实盘路径（IntradayMonitor.tick 逐分钟跑，假数据源只给 now 以前的 K 线，
可加延迟）和回放路径（jobs/replay.run_replay，tsen replay / 网页灵敏度页 / tsen scope tune 用的就是它）推送的异动必须一样：
代码、段、段 key、K 线时刻（同一分钟）、各条触发（规则、方向、窗口、档位、起点所在段）、是否“扩大”、拆分基准、价格与参照价。
这条测试守住“调阈值时回放看到的，就是实盘会推的”。

覆盖：美股盘前 / 盘中 / 盘后（盘前盘后成交稀疏、带单笔错价）；全天累计的一波与急涨急跌交替（吸收 / 冷却 / 扩大）；
美股夜盘（Hyperliquid 那样单独的夜盘 K 线）和参照价相同的几段共用 key；同业篮子基准（含留一法）+ 个股特异；首尔 hours: extended；
行情延迟 20 分钟 + 段尾补检；实盘中途重启（冷却从库恢复）；段的最后一分钟。另外检查实盘的检出不晚于行情延迟、
合并后的消息条数（回放报告的“实际推送 N 条”）和回放一致、实盘没有回放以外的异动、正常场景不走降级估计。全部离线。

稀疏时段（夜盘 / 盘前盘后 / 首尔 NXT）原来有一类不一致（文件末尾两条，2026-11-28 修好）：回放在没有成交的分钟里也会推——
回放用整段数据、视图末尾是前向填充的价，实盘的视图止于最后一根真实 K 线。现在 PriceAnomalyDetector.evaluate 先把视图切到
最后一根真实 K 线（detect/price.py 的 _to_last_real），两边一样。"""

from __future__ import annotations

import difflib
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from tickersentinel.agents.attribution import Attributor
from tickersentinel.config import AlertRules, LLMTasks
from tickersentinel.jobs.merge import count_messages
from tickersentinel.jobs.monitor import TAIL_WINDOW, IntradayMonitor
from tickersentinel.jobs.replay import run_replay
from tickersentinel.llm.client import LLMClient
from tickersentinel.market_calendar import night_windows
from tickersentinel.news.hub import NewsHub
from tickersentinel.notify.console import ConsoleNotifier
from tickersentinel.sources.base import PriceSource
from tickersentinel.storage import Storage

from conftest import FakeNewsSource, TARGET_DAY, build_market, isolate
from test_korea_segments import FRI as KR_FRI, korea_holding, kst, seoul_market
from test_overnight import MON, TUE, segments_24x5
from test_segments import et, make_bars, us_segments

DAY = date(2026, 10, 9)  # 周五


# ───────── 假行情源：实盘只给 now − delay 以前的 K 线；回放时 now = None，全给 ─────────


class ClockedPrices(PriceSource):
    """intraday_bars / overnight_bars 按 now − delay 截断（实盘逐分钟时的样子）。night=True 时夜盘时段
    （美东 20:00–04:00）的 K 线只从 overnight_bars 给（像 Hyperliquid），intraday_bars 不给（像 yfinance）。
    daily_bars 按 yfinance 的口径截：从 now − (1.6·lookback_days + 10) 天起、到 now 当地（交易所）日期为止；
    回放时 now 是 None，用 wall（回放的“现在”）——两边请求的回看长度不同，这样不会被掩盖。"""

    name = "clocked"

    def __init__(self, bars: dict[str, pd.DataFrame], daily: dict[str, pd.DataFrame], *,
                 delay: timedelta = timedelta(0), night: bool = False, forming: dict[datetime, float] | None = None):
        self.bars, self.daily, self.delay = bars, daily, delay
        # 实盘时最新那一分钟（now − delay 所在的那根）还在形成：forming[那一分钟] = 这时已走完那根 K 线涨跌的几成
        # （收盘价 = 起点 + 几成 ×（这一根收盘 − 起点）；> 1 是先冲过头再回来）。起点取前面最多 3 根的收盘中位数（相当于这一分钟的开盘：
        # 前一根是错价时不从错价起插——真实的形成中价是这一分钟里的成交，不会是上一分钟的错价）。没写的分钟 = 1（和收完时一样）
        self.forming = forming
        self.now: datetime | None = None
        self.wall: datetime | None = None
        self.windows = night_windows_cached() if night else []

    def _night(self, idx: pd.DatetimeIndex) -> np.ndarray:
        m = np.zeros(len(idx), dtype=bool)
        for a, b in self.windows:
            m |= (idx >= a) & (idx < b)
        return m

    def _cut(self, symbols, start, end) -> dict[str, pd.DataFrame]:
        out = {}
        for s in symbols:
            df = self.bars.get(s)
            if df is None:
                continue
            mask = df.index >= start
            if end is not None:
                mask &= df.index < end
            if self.now is not None:
                mask &= df.index < self.now - self.delay
            cut = df[mask]
            if self.forming and self.now is not None and len(cut):
                m = cut.index[-1]
                frac = self.forming.get(m.to_pydatetime())
                if frac is not None and m > (self.now - self.delay) - timedelta(minutes=1):  # 这一根还没收完
                    pos = df.index.get_loc(m)
                    if pos > 0:
                        prev = float(df["close"].iloc[max(0, pos - 3):pos].median())
                        final = float(df["close"].iloc[pos])
                        cut = cut.copy()
                        cut.iloc[-1, cut.columns.get_loc("close")] = prev + frac * (final - prev)
            out[s] = cut
        return out

    async def intraday_bars(self, symbols, start, end=None, *, prepost=False):
        out = self._cut(symbols, start, end)
        return {s: df[~self._night(df.index)] for s, df in out.items()} if self.windows else out

    async def overnight_bars(self, symbols, start, end=None):
        if not self.windows:
            return {}
        return {s: df[self._night(df.index)] for s, df in self._cut(symbols, start, end).items()}

    async def daily_bars(self, symbols, lookback_days):
        ref = self.now or self.wall
        out = {}
        for s in symbols:
            df = self.daily.get(s)
            if df is None:
                continue
            if ref is not None:
                tz = ZoneInfo("Asia/Seoul" if s.endswith((".KS", ".KQ")) else "America/New_York")
                first = pd.Timestamp((ref - timedelta(days=int(lookback_days * 1.6) + 10)).date())
                last = pd.Timestamp(ref.astimezone(tz).date())
                df = df[(df.index >= first) & (df.index <= last)]
            out[s] = df
        return out


_NIGHTS: list = []


def night_windows_cached():
    if not _NIGHTS:
        from tickersentinel.market_calendar import MarketCalendar

        _NIGHTS.extend(night_windows(MarketCalendar(), et(date(2026, 9, 1), 0), et(date(2026, 11, 30), 0)))
    return _NIGHTS


def sparsify(df: pd.DataFrame, segs, kinds=("pre", "post", "night"), keep=0.35, always=(), seed=11) -> pd.DataFrame:
    """盘前盘后（夜盘）只留一部分分钟有成交（真实的盘前盘后就是这样稀疏）；always 里的时刻（错价那根）一定留。"""
    rng = np.random.default_rng(seed)
    drop = np.zeros(len(df), dtype=bool)
    for g in segs:
        if g.kind in kinds:
            m = (df.index >= g.open) & (df.index < g.close)
            drop |= m & (rng.random(len(df)) > keep)
    drop &= ~df.index.isin(pd.DatetimeIndex(list(always)))
    return df[~drop]


def at_min(seg_list, kind, day, k):
    g = next(g for g in seg_list if g.kind == kind and g.day == day)
    return g.open + timedelta(minutes=k)


# ───────── 两条路径 ─────────


def quiet(settings):
    settings.attribution.enabled = False
    settings.macro.enabled = False
    settings.llm.tasks = LLMTasks(brief=[], attribution=[], events=[], chat=[])


Row = tuple


def _r(x):
    return None if x is None else round(x, 6)


def norm(a, key: str) -> Row:
    """比较用的一行：K 线时刻（分钟）、代码、段、段 key、各条触发（规则、方向、窗口、档位、起点所在段、幅度、z、起点时刻与幅度、
    持续分钟）、是否扩大、拆分基准、价格、参照价，以及标题窗口、幅度、板块涨跌、β、AR、量比、同业涨跌。"""
    trig = tuple((t.rule, t.direction, t.window_minutes, t.level_pct, t.anchor_kind, _r(t.move_pct), _r(t.z),
                  t.anchor_ts.strftime("%m-%d %H:%M") if t.anchor_ts else None, _r(t.anchor_pct), t.minutes)
                 for t in a.triggers)
    extra = (a.window_minutes, _r(a.move_pct), _r(a.benchmark_move_pct), _r(a.beta), _r(a.abnormal_move_pct),
             _r(a.volume_ratio), tuple(sorted((k, _r(v)) for k, v in a.peers_move_pct.items())))
    return (a.ts.strftime("%m-%d %H:%M"), a.symbol, a.segment, key, trig, a.is_escalation, a.benchmark,
            round(a.price, 4), round(a.prev_close, 4) if a.prev_close else None, extra)


async def replay_rows(settings, calendar, prices, *, now, days) -> tuple[list[Row], list, list]:
    prices.wall = now
    res = await run_replay(settings, calendar, prices, days=days, now=now)
    return [norm(a, seg.key) for seg, a in res.alerts], res.segments, res.alerts


@dataclass
class LiveRun:
    rows: list[Row]  # 回放覆盖的那几段里的异动
    outside: list  # 不在那几段里的（check 断言它们只属于没比的那几类段）
    sent: list = field(default_factory=list)  # 推出去的消息（所有重启前后的 notifier 合起来）
    degraded: list = field(default_factory=list)  # 每次检测后 degraded_status() 里出现过的


def _monitor(settings, calendar, prices, storage, notifier) -> IntradayMonitor:
    return IntradayMonitor(settings, calendar, prices, storage, notifier,
                           Attributor(settings, NewsHub([FakeNewsSource([])], settings.universe), LLMClient(settings.llm)))


async def live_rows(settings, calendar, prices: ClockedPrices, start: datetime, end: datetime, segments,
                    restarts=()) -> LiveRun:
    """从 start 到 end 每分钟检测一次（分钟开始后 20 秒，和 test_tail_pass 一样）。restarts 里的时刻（分钟开头）用同一个库
    新建一个 IntradayMonitor（像 tsen run 重启：冷却从 alerts 表恢复）。每次检测出的异动，K 线时刻不能比 now − delay 更早
    超过一分钟（段尾补检推出来的除外），否则就是实盘比回放晚检出。"""
    storage = Storage(":memory:")
    notifier = ConsoleNotifier(echo=False)
    mon = _monitor(settings, calendar, prices, storage, notifier)
    keys: dict[int, str] = {}
    record = storage.record_alert

    def spy(alert, session_day, **kw):  # 记下每条入库时用的段 key
        i = record(alert, session_day, **kw)
        keys[id(alert)] = session_day
        return i

    storage.record_alert = spy
    tail_from = max(g.close for g in segments) - prices.delay - timedelta(minutes=1)
    fired, degraded = [], []
    # 有正在形成的 K 线时，收完那一根的结果下一次检测才定（K 线时刻比 now − delay 早一分钟）
    late = prices.delay + (timedelta(minutes=1) if prices.forming else timedelta(0))
    t = start
    while t <= end:
        if t in restarts:
            mon = _monitor(settings, calendar, prices, storage, notifier)
        prices.now = t + timedelta(seconds=20)
        got = await mon.tick(now=prices.now)
        for a in got:
            assert t - a.ts <= late or a.ts >= tail_from, f"实盘检出晚了：{a.symbol} K 线 {a.ts}，检出 {prices.now}"
        degraded += [v for v in mon.degraded_status().values() if v not in degraded]
        fired += got
        t += timedelta(minutes=1)
    covered = {(g.kind, g.open, g.close) for g in segments}

    def inside(a) -> bool:
        return any(k == a.segment and o <= a.ts < c for k, o, c in covered)

    rows = sorted((norm(a, keys[id(a)]) for a in fired if inside(a)), key=lambda r: r[:2])
    return LiveRun(rows, [a for a in fired if not inside(a)], [m for _, m in notifier.sent if m.kind == "alert"], degraded)


def fmt(r: Row) -> str:
    ts, sym, seg, key, trig, esc, bench, px, ref, extra = r
    tr = " + ".join(f"{rule}{'+' if d > 0 else '-'}{w or ''}{f'@{lv:g}' if lv else ''}{f'<{ak}' if ak else ''}"
                    f"[{mv}% z={z} 起点={ats} {apct}% {mins}分]"
                    for rule, d, w, lv, ak, mv, z, ats, apct, mins in trig)
    w, mv, bm, beta, ar, vr, peers = extra
    return (f"{ts} {sym:<10} {seg:<8} key={key:<16} {tr}{' 扩大' if esc else ''}  基准={bench}  价={px} 参照={ref}"
            f"  窗口={w} 幅度={mv} 板块={bm} β={beta} AR={ar} 量比={vr} 同业={dict(peers)}")


def assert_same(live: list[Row], replay: list[Row], *, min_alerts: int = 1) -> None:
    replay = sorted(replay, key=lambda r: r[:2])
    assert len(replay) >= min_alerts, "场景没推出足够的异动（测试本身失效）：\n" + "\n".join(map(fmt, replay))
    if live != replay:
        diff = difflib.unified_diff([fmt(r) for r in replay], [fmt(r) for r in live], "回放", "实盘", lineterm="")
        pytest.fail("实盘与回放推送的异动不一致：\n" + "\n".join(diff), pytrace=False)


async def check(settings, calendar, bars, daily, *, now, days, delay=0, night=False, min_alerts=1,
                kinds: tuple[str, ...] | None = None, restarts=(), degraded_ok=False,
                forming: dict[datetime, float] | None = None) -> list[Row]:
    """回放 days 天，再从回放的第一段开盘起实盘逐分钟跑到最后一段收盘后（有延迟时多跑 TAIL_WINDOW，等段尾补检），比两边的推送。
    kinds：只比这几类段（省时间：实盘从其中最早一段开盘才开始跑）；它们不能和别的段共用 key（冷却状态会不一样）。
    restarts：实盘在这些时刻重启。degraded_ok=False 时断言实盘从没走降级估计（否则比的只是降级路径）。"""
    rep, segs, rep_alerts = await replay_rows(settings, calendar, ClockedPrices(bars, daily, night=night), now=now, days=days)
    if kinds is not None:
        rest = [g for g in segs if g.kind not in kinds]
        segs = [g for g in segs if g.kind in kinds]
        assert not {g.key for g in segs} & {g.key for g in rest}, "只比一部分段时，它们不能和没比的段共用 key"
        rep = [r for r in rep if r[2] in kinds]
        rep_alerts = [(g, a) for g, a in rep_alerts if g.kind in kinds]
    start = min(g.open for g in segs)
    end = max(g.close for g in segs) + (TAIL_WINDOW if delay else timedelta(minutes=2))
    live = await live_rows(settings, calendar, ClockedPrices(bars, daily, delay=timedelta(minutes=delay), night=night,
                                                             forming=forming),
                           start, end, segs, restarts={r.replace(second=0, microsecond=0) for r in restarts})
    assert_same(live.rows, rep, min_alerts=min_alerts)
    # 实盘没有回放以外的异动：只比一部分段时，多出来的只能属于没比的那几类
    assert all(kinds is not None and a.segment not in kinds for a in live.outside), \
        [(a.symbol, a.segment, a.ts) for a in live.outside]
    if not degraded_ok:
        assert not live.degraded, f"实盘走了降级估计：{live.degraded}"
    if not restarts and not live.outside:  # Merger 的线程不入库，重启后合并会不同（不是回放 / 实盘的差异）
        replies = sum(1 for m in live.sent if m.reply_to)
        assert count_messages([a for _, a in rep_alerts], settings) == (len(live.sent), replies), "合并后的消息条数不一致"
    return rep


# ───────── 场景 ─────────


def sparse_post(calendar, *, spike=True):
    """美股 extended：盘后稀疏（约 35% 的分钟有成交）、16:30 一笔 -4% 的错价、17:00 真跌 6%。"""
    segs = us_segments(calendar, DAY)
    mu, mu_d = make_bars(segs, price=110.0, shocks={(("post", DAY), 60): -0.06},
                         spikes={(("post", DAY), 30): -0.04} if spike else None)
    soxx, soxx_d = make_bars(segs, price=250.0, seed=4)
    mu = sparsify(mu, segs, kinds=("post",), always=[at_min(segs, "post", DAY, 30)])
    return {"MU": mu, "SOXX": sparsify(soxx, segs, kinds=("post",), seed=12)}, {"MU": mu_d, "SOXX": soxx_d}


async def test_us_post_market_sparse_with_a_bad_print(settings, calendar):
    """盘后参照今天收盘、归下一个交易日的 key；一笔错价过不了中位数（两边都不推），真跌两边同一分钟推。
    （盘前、盘中和它不共用 key，只比盘后这一段：盘前的稀疏 + 错价见夜盘那条，盘中见下面几条。）"""
    isolate(settings, ("MU",))
    quiet(settings)
    bars, daily = sparse_post(calendar)
    rows = await check(settings, calendar, bars, daily, now=et(DAY, 20, 5), days=1, kinds=("post",))
    assert [(r[2], r[3]) for r in rows] == [("post", "2026-10-12")]
    assert not [r for r in rows if "10-09 20:30" <= r[0] <= "10-09 20:35"]  # 16:30 的错价没推


def wave_day(calendar):
    """只盯盘中的一天：急跌、慢跌越过全天 5%（被急跌吸收与否）、急涨反弹、再一路跌到新低越过 8%，中间夹着冷却内的扩大。"""
    segs = us_segments(calendar, DAY)
    shocks = {
        **{(("regular", DAY), 60 + i): -0.008 for i in range(5)},       # 10:30 急跌 ~4%
        **{(("regular", DAY), 70 + i): -0.006 for i in range(6)},       # 冷却内又跌 ~3.6%：扩大
        **{(("regular", DAY), 120 + i): -0.0002 for i in range(100)},  # 慢跌 2%
        **{(("regular", DAY), 250 + i): 0.01 for i in range(5)},        # 13:40 急涨 5%
        **{(("regular", DAY), 300 + i): -0.0012 for i in range(70)},   # 再一路跌 ~8.4%
        **{(("regular", DAY), 378 + i): 0.009 for i in range(5)},       # 15:48 急涨 ~4.5%（延迟时只有段尾补检看得到）
        (("regular", DAY), 389): 0.08,  # 收盘那一分钟 +8%（冷却内要扩大 2 倍才推，所以要这么大）：段的最后一分钟两边都要检到
    }
    mu, mu_d = make_bars(segs, price=110.0, shocks=shocks)
    soxx, soxx_d = make_bars(segs, price=250.0, seed=4)
    return {"MU": mu, "SOXX": soxx}, {"MU": mu_d, "SOXX": soxx_d}


@pytest.mark.parametrize("delay", [0, 20], ids=["realtime", "delayed20"])
async def test_day_wave_rapid_cooldown_and_tail_pass(settings, calendar, delay):
    """delay=20：行情延迟 20 分钟（Yahoo 的海外 / 期货分钟线），收盘前最后 20 分钟靠段尾补检。"""
    isolate(settings, ("MU",))
    quiet(settings)
    settings.universe.classes["us_equity"] = AlertRules(hours="regular")
    bars, daily = wave_day(calendar)
    rows = await check(settings, calendar, bars, daily, now=et(DAY, 16, 40), days=1, delay=delay, min_alerts=4)
    rules = {t[0] for r in rows for t in r[4]}
    assert {"rapid", "day"} <= rules
    assert any(r[0] >= "10-09 19:40" for r in rows)  # 最后 20 分钟里也有（延迟时要靠段尾补检）
    assert any(r[0] == "10-09 19:59" for r in rows)  # 收盘那一分钟


@pytest.mark.parametrize("restart", [(10, 40), (13, 42)], ids=["in-cooldown", "mid-rally"])
async def test_restart_restores_cooldown_from_storage(settings, calendar, restart):
    """tsen run 中途重启（同一个库）：10:40 在急跌的冷却里，13:42 在急涨中。冷却从 alerts 表恢复后，推送和回放一样。"""
    isolate(settings, ("MU",))
    quiet(settings)
    settings.universe.classes["us_equity"] = AlertRules(hours="regular")
    bars, daily = wave_day(calendar)
    await check(settings, calendar, bars, daily, now=et(DAY, 16, 40), days=1, min_alerts=4, restarts={et(DAY, *restart)})


def night_pre_market(calendar, seed=11):
    """24x5：周一盘后冲高 3%（夜盘 / 盘前的全天累计从这个高点算）；周二夜盘急跌，盘前继续跌到新低；夜盘、盘前各一笔错价。
    MU 和板块基准 SOXX 的夜盘 / 盘前都稀疏（seed 是挑过的，见文件开头）。"""
    segs = segments_24x5(calendar, MON)
    segs = sorted({*segs, *[g for g in segments_24x5(calendar, TUE) if g.day == TUE]}, key=lambda g: g.open)
    shocks = {(("post", MON), 30): 0.03,
              **{(("night", TUE), 200 + i): -0.008 for i in range(5)},
              **{(("pre", TUE), 30 + i): -0.0015 for i in range(60)}}
    spikes = {(("night", TUE), 100): 0.05, (("pre", TUE), 20): -0.04}
    mu, mu_d = make_bars(segs, price=900.0, sigma=0.0002, shocks=shocks, spikes=spikes)
    mu = sparsify(mu, segs, kinds=("night", "pre"), keep=0.5,
                  always=[at_min(segs, "night", TUE, 100), at_min(segs, "pre", TUE, 20)], seed=seed)
    sx, sx_d = make_bars(segs, price=250.0, sigma=0.0002, seed=4)
    sx = sparsify(sx, segs, kinds=("night", "pre"), keep=0.6, seed=seed + 100)
    return segs, {"MU": mu, "SOXX": sx}, {"MU": mu_d, "SOXX": sx_d}


@pytest.mark.parametrize("restart", [False, True], ids=["", "restart-in-pre"])
async def test_us_night_and_premarket_share_a_key(settings, calendar, restart):
    """夜盘 K 线来自 overnight_bars；夜盘和盘前共用一个 key。restart：盘前第 45 分钟重启（冷却和同 key 更早几段从库恢复）。"""
    isolate(settings, ("MU",))
    quiet(settings)
    settings.universe.classes["us_equity"] = AlertRules(hours="24x5")
    segs, bars, daily = night_pre_market(calendar)
    rows = await check(settings, calendar, bars, daily, now=et(TUE, 9, 30), days=1, night=True, min_alerts=2,
                       restarts={at_min(segs, "pre", TUE, 45)} if restart else ())
    assert {r[2] for r in rows} == {"night", "pre"} and {r[3] for r in rows} == {"2026-10-27"}
    assert any(t[4] == "post" for r in rows for t in r[4] if t[0] == "day")  # 起点是周一盘后的高点
    assert {r[6] for r in rows} == {"SOXX"}  # 板块拆分是正常估计出来的（不是降级的 None）


async def test_theme_basket_benchmark_with_leave_one_out(settings, calendar):
    """板块基准是同业篮子：MU 用 basket:memory，SNDK 本身是同业、用不含它的 basket:memory:-SNDK；打开个股特异。"""
    isolate(settings, ("MU", "SNDK"))
    quiet(settings)
    th = settings.universe.themes["memory"]
    th.benchmark, th.peers = "basket", {"SNDK": "", "WDC": ""}
    settings.universe.classes["us_equity"] = AlertRules(hours="regular")
    settings.monitor.price.idiosyncratic.enabled = True
    shocks = {**{("SOXX", TARGET_DAY, 100 + i): -0.007 for i in range(5)},  # 板块一起跌（按 β 传到所有股票）
              **{("SNDK", TARGET_DAY, 200 + i): -0.007 for i in range(5)},  # SNDK 自己跌
              ("MU", TARGET_DAY, 300): 0.035}  # MU 自己跳涨
    m = build_market(calendar, symbols=("MU", "SNDK", "WDC"), shocks=shocks)
    rows = await check(settings, calendar, m.intraday, m.daily, now=m.target.close + timedelta(minutes=5), days=1,
                       min_alerts=3)
    assert {(r[1], r[6]) for r in rows} == {("MU", "basket:memory"), ("SNDK", "basket:memory:-SNDK")}


@pytest.mark.parametrize("delay", [0, 20], ids=["realtime", "delayed20"])
async def test_seoul_extended_pre_regular_post(settings, calendar, delay):
    """首尔持仓 hours: extended（作者 2026-11-07 的配置，行情源默认 yfinance，它的首尔分钟线延迟 20 分钟）：
    盘前跳涨、正规时段急跌、收盘前急涨（延迟时靠段尾补检）、盘后跌超 5%。"""
    korea_holding(settings)
    isolate(settings, ("000660.KS",))
    quiet(settings)
    shocks = {(("pre", KR_FRI), 20): 0.06, (("post", KR_FRI), 60): -0.07,
              **{(("exchange", KR_FRI), 120 + i): -0.008 for i in range(5)},
              (("exchange", KR_FRI), 385): 0.06}
    _, segs, bars, daily = seoul_market(day=KR_FRI, shocks=shocks)
    bars = sparsify(bars, segs, kinds=("pre", "post"), keep=0.5)
    rows = await check(settings, calendar, {"000660.KS": bars}, {"000660.KS": daily}, now=kst(KR_FRI, 20, 5), days=1,
                       min_alerts=3, delay=delay)
    assert {r[2] for r in rows} == {"pre", "exchange", "post"}


# ───────── 稀疏时段：没有新成交的分钟（2026-11-28 修好的不一致） ─────────
# 原来：回放照样逐分钟检测（session_frame 用整段数据，视图末尾是前向填充出来的价，时间往前走），实盘的视图只到最后一根真实 K 线。
# 只靠“时间过去”才满足的条件（急涨急跌攒够最短窗口 / 开头预热、冷却到期、窗口滑走旧起点后换了标题窗口）回放在没成交的那一分钟推，
# 实盘要等下一笔成交。修法：evaluate 先把视图切到最后一根真实 K 线（detect/price.py 的 _to_last_real）。


async def test_sparse_segment_start_alerts_at_the_same_minute(settings, calendar):
    """最小复现：盘后 16:00 一笔收盘价、16:01 / 16:02 两笔 -4%，之后到 16:45 才有下一笔。
    原来回放 16:05（没有成交的一分钟，攒够 5 分钟窗口）推 rapid-5；实盘 16:45 有新 K 线才推，而且是 rapid-60。现在两边都在 16:45。"""
    isolate(settings, ("MU",))
    quiet(settings)
    segs = us_segments(calendar, DAY)
    mu, mu_d = make_bars(segs, price=110.0)
    post = next(g for g in segs if g.kind == "post" and g.day == DAY)
    p = float(mu_d["close"].iloc[-1])
    pts = {0: p, 1: 0.96 * p, 2: 0.96 * p, 45: 0.96 * p, 46: 0.96 * p}
    thin = pd.DataFrame({"close": list(pts.values()), "volume": 0.0},
                        index=pd.DatetimeIndex([post.open + timedelta(minutes=k) for k in pts]))
    mu = pd.concat([mu[(mu.index < post.open) | (mu.index >= post.close)], thin]).sort_index()
    soxx, soxx_d = make_bars(segs, price=250.0, seed=4)
    await check(settings, calendar, {"MU": mu, "SOXX": soxx}, {"MU": mu_d, "SOXX": soxx_d}, now=et(DAY, 20, 5), days=1,
                kinds=("post",))


@pytest.mark.parametrize("seed", [20, 23, 26])
async def test_night_premarket_other_seed(settings, calendar, seed):
    """和上面那条夜盘 / 盘前同一份行情，只换 sparsify 的 seed（修之前 seed 20–29 里 20–24、26 都不一致：seed 26 回放 03:30 在没有成交的分钟推
    rapid-15 扩大、09:10 推 rapid-30 扩大，实盘 03:31、09:19 才推，之后 10:10 那条回放有、实盘被冷却挡掉）。"""
    isolate(settings, ("MU",))
    quiet(settings)
    settings.universe.classes["us_equity"] = AlertRules(hours="24x5")
    _, bars, daily = night_pre_market(calendar, seed=seed)
    await check(settings, calendar, bars, daily, now=et(TUE, 9, 30), days=1, night=True, min_alerts=2)


# ───────── 正在形成的那一分钟（2026-12-05 一周实盘核查；作者选方案 a） ─────────
# 实盘检测时最新一根 K 线常常还没收完（实时行情那一分钟才走了几十秒；Naver 实测之后还会改 0.1–0.67%），回放用的都是收完的。
# 原来实盘只带着它评估：收完的那根越线、下一分钟又回去的会漏推（12-04 SKHY 15:15、LITE 14:42）。现在每次检测先评估它之前的
# （都已收完，和回放在那一分钟看到的一样），再带上它评估（jobs/monitor.IntradayMonitor._evaluate）。


def one_minute_spike(calendar, k=100, move=-0.04):
    """只盯盘中：第 k 分钟一根 -4%，下一分钟就回去。"""
    segs = us_segments(calendar, DAY)
    mu, mu_d = make_bars(segs, price=110.0, spikes={(("regular", DAY), k): move})
    soxx, soxx_d = make_bars(segs, price=250.0, seed=4)
    return segs, {"MU": mu, "SOXX": soxx}, {"MU": mu_d, "SOXX": soxx_d}


@pytest.mark.parametrize("delay", [0, 20], ids=["realtime", "delayed20"])
async def test_closed_bar_crossing_is_caught_after_it_closes(settings, calendar, delay):
    """第 100 分钟收完时 -4%，但检测那一刻它只走了两成（-0.8%）；下一次检测时第 101 分钟已经回去了九成。
    原来实盘两次都看不到越线（回放推了）；现在下一次检测先评估收完的第 100 分钟，和回放同一根 K 线、同样的价。"""
    isolate(settings, ("MU",))
    quiet(settings)
    settings.universe.classes["us_equity"] = AlertRules(hours="regular")
    segs, bars, daily = one_minute_spike(calendar)
    k = at_min(segs, "regular", DAY, 100)
    rows = await check(settings, calendar, bars, daily, now=et(DAY, 16, 40), days=1, delay=delay, kinds=("regular",),
                       forming={k: 0.2, k + timedelta(minutes=1): 0.9})
    assert any(r[0] == k.strftime("%m-%d %H:%M") and r[4][0][:2] == ("rapid", -1) for r in rows)


async def test_forming_bar_overshoot_still_pushes_early(settings, calendar):
    """反过来：检测那一刻正在形成的那根先冲过了线（-4%），收完时只有 -1%（不够推）。方案 a 保留“早推”：实盘照样推这一条
    （K 线时刻是那一分钟，价是当时的价），回放没有；收完以后同一根 K 线不再推，之后两边一样。"""
    isolate(settings, ("MU",))
    quiet(settings)
    settings.universe.classes["us_equity"] = AlertRules(hours="regular")
    segs, bars, daily = one_minute_spike(calendar, move=-0.01)
    k = at_min(segs, "regular", DAY, 100)
    rep, rsegs, _ = await replay_rows(settings, calendar, ClockedPrices(bars, daily), now=et(DAY, 16, 40), days=1)
    rsegs = [g for g in rsegs if g.kind == "regular"]
    rep = [r for r in rep if r[2] == "regular"]
    live = await live_rows(settings, calendar, ClockedPrices(bars, daily, forming={k: 4.0}),
                           min(g.open for g in rsegs), max(g.close for g in rsegs) + timedelta(minutes=2), rsegs)
    extra = [r for r in live.rows if r not in rep]
    assert [(r[0], r[4][0][:2]) for r in extra] == [(k.strftime("%m-%d %H:%M"), ("rapid", -1))]
    assert [r for r in live.rows if r not in extra] == sorted(rep, key=lambda r: r[:2])


def _parse(ts: str) -> datetime:
    return datetime.strptime(f"2026-{ts}", "%Y-%m-%d %H:%M")


def never_later(rep: list[Row], live: list[Row], cool: timedelta) -> list[str]:
    """回放推的每一条触发，实盘都要有同代码、同段 key、同规则同方向（全天档位不低于它）、K 线时刻不晚于它、早不超过 cool 的一条。
    返回找不到的（排好版）。"""
    out = []
    for r in rep:
        for tr in r[4]:
            if not any(lr[1] == r[1] and lr[3] == r[3] and timedelta(0) <= _parse(r[0]) - _parse(lr[0]) <= cool
                       and any(lt[:2] == tr[:2] and (tr[3] is None or (lt[3] or 0) >= tr[3]) for lt in lr[4])
                       for lr in live):
                out.append(fmt(r))
    return out


@pytest.mark.parametrize("delay", [0, 20], ids=["realtime", "delayed20"])
@pytest.mark.parametrize("seed", range(1, 9))
async def test_live_with_forming_bars_never_later_than_replay(settings, calendar, seed, delay):
    """一整天每一分钟在检测时都只走了一到九成（随机）：实盘推的可以比回放早、多，但回放推的每一条实盘都有，K 线时刻
    和它相同或早一分钟（never_later）。原来（只带着正在形成的那根评估）会漏推或晚一分钟以上才推。另外两处配合：冷却记录换成收完的值
    （AlertGate.settle）、同一根 K 线上推过的急涨急跌不吸收全天档位；delayed20 还要段尾补检在最后一根收完后再检一次。
    形成中的那根先冲过头（> 1）、收完又不越线时，早推的那条改变了冷却状态，之后可能和回放分叉——方案 a 留下的代价，不在这里测。"""
    isolate(settings, ("MU",))
    quiet(settings)
    settings.universe.classes["us_equity"] = AlertRules(hours="regular")
    bars, daily = wave_day(calendar)
    reg = next(g for g in us_segments(calendar, DAY) if g.kind == "regular" and g.day == DAY)
    rng = np.random.default_rng(seed)
    forming = {reg.open + timedelta(minutes=i): float(rng.uniform(0.1, 0.9)) for i in range(reg.minutes)}
    rep, rsegs, _ = await replay_rows(settings, calendar, ClockedPrices(bars, daily), now=et(DAY, 16, 40), days=1)
    rsegs = [g for g in rsegs if g.kind == "regular"]
    rep = [r for r in rep if r[2] == "regular"]
    assert len(rep) >= 4
    live = await live_rows(settings, calendar, ClockedPrices(bars, daily, delay=timedelta(minutes=delay), forming=forming),
                           min(g.open for g in rsegs), max(g.close for g in rsegs) + TAIL_WINDOW, rsegs)
    missing = never_later(rep, live.rows, timedelta(minutes=1))
    assert not missing, "回放推了、实盘没有（或晚了）：\n" + "\n".join(missing)


@pytest.mark.parametrize("seed", range(1, 4))
async def test_sparse_night_with_forming_bars_never_later_than_replay(settings, calendar, seed):
    """夜盘、盘前（稀疏、带错价，去错价用最近 3 根真实 K 线的中位数）也一样。这一条守的是“形成中 + 稀疏 + 去错价”不出新的不一致；
    它在改动前的代码上也能过（审查 2026-12-05）：稀疏时段单独一根越线的会被去错价挡掉，“收完才越线、下一根又回去”在这里推不出来，
    没有新 K 线时最后那根本来就按收完的值再看，所以分不出改没改；区分改动的是正规时段那几条。"""
    isolate(settings, ("MU",))
    quiet(settings)
    settings.universe.classes["us_equity"] = AlertRules(hours="24x5")
    segs, bars, daily = night_pre_market(calendar)
    rng = np.random.default_rng(seed)
    forming = {t.to_pydatetime(): float(rng.uniform(0.1, 0.9)) for t in bars["MU"].index.union(bars["SOXX"].index)}
    rep, rsegs, _ = await replay_rows(settings, calendar, ClockedPrices(bars, daily, night=True), now=et(TUE, 9, 30), days=1)
    assert len(rep) >= 2
    live = await live_rows(settings, calendar, ClockedPrices(bars, daily, night=True, forming=forming),
                           min(g.open for g in rsegs), max(g.close for g in rsegs) + timedelta(minutes=2), rsegs)
    missing = never_later(rep, live.rows, timedelta(minutes=1))
    assert not missing, "回放推了、实盘没有（或晚了）：\n" + "\n".join(missing)


@pytest.mark.parametrize("seed", range(1, 5))
async def test_restart_with_forming_bars_changes_nothing(settings, calendar, seed):
    """有正在形成的 K 线时中途重启（同一个库）：冷却从 alerts 表恢复，按正在形成的那根推过、后来换成收完的值的（AlertGate.settle →
    Storage.settle_alert）恢复成换过的值。重启与否，实盘推的一样。"""
    isolate(settings, ("MU",))
    quiet(settings)
    settings.universe.classes["us_equity"] = AlertRules(hours="regular")
    bars, daily = wave_day(calendar)
    reg = next(g for g in us_segments(calendar, DAY) if g.kind == "regular" and g.day == DAY)
    rng = np.random.default_rng(seed)
    forming = {reg.open + timedelta(minutes=i): float(rng.uniform(0.1, 0.9)) for i in range(reg.minutes)}
    end = reg.close + timedelta(minutes=2)
    base = await live_rows(settings, calendar, ClockedPrices(bars, daily, forming=forming), reg.open, end, [reg])
    restarts = {reg.open + timedelta(minutes=k) for k in range(5, reg.minutes, 7)}  # 每 7 分钟重启一次
    again = await live_rows(settings, calendar, ClockedPrices(bars, daily, forming=forming), reg.open, end, [reg],
                            restarts=restarts)
    assert len(base.rows) >= 4
    assert again.rows == base.rows, "\n".join(difflib.unified_diff([fmt(r) for r in base.rows], [fmt(r) for r in again.rows],
                                                                     "不重启", "重启", lineterm=""))
