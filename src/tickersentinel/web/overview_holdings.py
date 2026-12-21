"""总览页的持仓列表和 24 小时走势图（GET /partials/overview/holdings、GET /api/overview/chart）。只读：分钟线只查本地库，不现取。

- 窗口（build_window，纯函数）：从 end 往回数“一个完整交易日”的可交易时间，休市（周末、节假日、午休、CME 每天停的一小时）压掉，
  横坐标 = 压掉以后的分钟数（0 → total）。美股 24x5 = 1440 分钟：周一早上看到的是周五的后半段 + 周日晚夜盘 + 周一。
  end：现在处在这只资产盯的段里就是现在（含正在形成的那一分钟），否则是最近一个已结束段的收盘。
- 画线的价和检测同一口径：session_frame 去掉坏价、盘前 / 盘后 / 夜盘用 3 根真实 K 线的中位数（detect/baseline.despike）。
- 参照价 / 收盘价（Closes）：股票用日线（官方收盘）里那一天的行；日线取不到、缺那一行，或取数时那天的官方收盘还没定（settle_lag：
  刚收盘时 Yahoo 日线当天那一行还是延迟的盘中价）时，退回分钟线库里收盘那一刻的价并标 approx。首尔 + Naver 以收盘竞价那根 K 线为准。
  期货 / 加密货币按定义就是 ref_at 那一刻的分钟价。
- 报价（make_quote）：主报价只看正规时段（盘中 = 最新价，收盘后 = 收盘价和那天的涨跌），盘前 / 盘后 / 夜盘是次报价 ext；
  次报价的最后一根 K 线离现在太久时记下它的时刻（ext_at），页面写“截至 03:10”，不当成现在的价。
  页面上（headline）大字是最新成交价：收盘后有盘后 / 夜盘 / 盘前的成交时就是它，涨跌较最近一次收盘；那次收盘的价和当天涨跌放到小字
  （2026-12-20 作者要求：周日晚夜盘开了，大字还是周五收盘）。
- 期货在节假日没有 K 线（CmeClock 照样切段）：整段没有 K 线的休市日跳过（skip_holidays），窗口接着往前取。
- 日线（DailyCache）：进程内缓存 10 分钟（失败 90 秒内不重试）、并发请求合并成一次、最多等 8 秒。
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time as _time
from collections import Counter
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

import pandas as pd

from tickersentinel.agents.render import fmt_price
from tickersentinel.config import Settings, is_pseudo
from tickersentinel.detect.baseline import THIN_SEGMENTS, despike, session_frame
from tickersentinel.detect.clock import Segment
from tickersentinel.detect.splits import adjust_frame
from tickersentinel.jobs.monitor import FEED_DELAY, MonitorGroup, asof_close, build_groups, closing_auction, day_close
from tickersentinel.models import RULE_PRIORITY
from tickersentinel.sources.prices_routing import OFFICIAL_SETTLE
from tickersentinel.timeutil import UTC
from tickersentinel.web import alerts_data, i18n
from tickersentinel.web.common import GROUP_NAMES
from tickersentinel.web.i18n import ui_label

log = logging.getLogger(__name__)

MINUTE = timedelta(minutes=1)
DAY_MINUTES = 1440
HISTORY_DAYS = 4  # 往回看几个交易日的段：够凑满 24 小时，再多留几段给“这一天没有数据就看前一天”
REGULAR_KINDS = ("regular", "exchange", "cme", "utc")  # 主报价看的段；其余（THIN_SEGMENTS）是次报价
MINUTE_REF_KINDS = ("cme", "utc")  # 参照价按定义就是分钟价的钟
MAX_POINTS = 480  # 图上最多几个点
SNAP = timedelta(minutes=3)  # 段刚结束几分钟内的异动（收盘竞价、段尾补检）贴到那一段的末尾
STALE_MINUTES = 45  # 交易时间里这么多分钟没有新 K 线：数据可能停了（Yahoo 的期货、海外行情本来就晚 10–20 分钟；盘前盘后成交稀的
# 股票实测两笔之间最长 25 分钟）
FOREIGN_SETTLE = FEED_DELAY["exchange"] + timedelta(minutes=10)  # 海外：收盘这么久以后，日线当天那一行才是收盘价
ASOF_MAX_AGE = timedelta(hours=3)  # 股票用分钟价顶替收盘价时，最后一根不能早于收盘这么久（库里缺了半天时宁可不给）
BAR_LOOKBACK = timedelta(hours=3)
BAR_LOOKBACK_CME = timedelta(days=4)  # 期货的参照时刻落在节假日时，上一根 K 线可能在几天以前
PENDING_MAX = timedelta(minutes=30)  # 归因这么久还没回来就不再写“正在找原因”
MAX_OTHERS = 5
SPARK_W, SPARK_H, SPARK_POINTS = 56, 30, 60

DAILY_TTL = 600.0  # 秒
DAILY_RETRY = 90.0  # 失败（或部分代码失败）以后多久再试
DAILY_WAIT = 8.0  # 页面最多等多久
DAILY_LIMIT = 30.0  # 一次取数最多跑多久：页面等不及先用分钟价，它在后台跑完，下一次刷新就有
DAILY_LOOKBACK_DAYS = 15


# ───────── 24 小时窗口（纯函数） ─────────


@dataclass(frozen=True)
class Piece:
    """窗口里连续的一截：属于 seg，[start, end)，横坐标从 x0 起。gap_before：和前一截之间有休市（图上断开）。"""

    seg: Segment
    start: datetime
    end: datetime
    x0: int
    gap_before: bool = False

    @property
    def x1(self) -> int:
        return self.x0 + _minutes(self.end - self.start)


@dataclass(frozen=True)
class Window:
    pieces: tuple[Piece, ...]
    total: int  # 横轴长度（分钟）
    live: bool  # 现在正处在某一段里

    @property
    def start(self) -> datetime:
        return self.pieces[0].start

    @property
    def end(self) -> datetime:
        return self.pieces[-1].end

    def piece_at(self, ts: datetime) -> Piece | None:
        return next((p for p in self.pieces if p.start <= ts < p.end), None)

    def x_of(self, ts: datetime) -> float | None:
        """时刻 → 横坐标；不在窗口里（或落在休市里）为 None。段刚结束 SNAP 以内的贴到那一截末尾。"""
        if (p := self.piece_at(ts)) is not None:
            return round(p.x0 + (ts - p.start) / MINUTE, 2)
        p = next((p for p in self.pieces if p.end <= ts < p.end + SNAP), None)
        return float(p.x1) if p is not None else None


def _minutes(d: timedelta) -> int:
    return int(d.total_seconds() // 60)


def spans(seg: Segment) -> list[tuple[datetime, datetime]]:
    """一段里真正在交易的时间（有午休的交易所切成上午、下午两截）。"""
    if seg.break_start is not None and seg.break_end is not None:
        return [(seg.open, seg.break_start), (seg.break_end, seg.close)]
    return [(seg.open, seg.close)]


def traded_minutes(seg: Segment, start: datetime | None = None, end: datetime | None = None) -> int:
    """seg 在 [start, end) 里的可交易分钟数（不算午休）。"""
    out = 0
    for a, b in spans(seg):
        a, b = max(a, start or a), min(b, end or b)
        out += max(0, _minutes(b - a))
    return out


def history(group: MonitorGroup, symbol: str, now: datetime,
            days: int = HISTORY_DAYS) -> tuple[list[Segment], Segment | None]:
    """(最近几个交易日里这只资产盯的、已经开始的段（时间升序），现在所处的段)。交易日历过期时照样抛，由调用方说明。"""
    cur = group.clock.segment_at(now)
    if cur is not None and symbol not in group.active(cur):
        cur = None
    segs = [g for g in group.clock.completed(now, days) if symbol in group.active(g)]
    if cur is not None:
        segs.append(cur)
    return sorted(segs, key=lambda g: g.open), cur


def day_minutes(group: MonitorGroup, symbol: str, seg: Segment) -> int:
    """seg 所属交易日里这只资产盯的各段时长之和（还没开始的段也算），最多 24 小时。"""
    clock = group.clock
    if hasattr(clock, "segments_on"):
        segs = clock.segments_on(seg.day)
    elif hasattr(clock, "segment_for"):
        segs = [clock.segment_for(seg.day)]
    else:
        segs = [seg]
    n = sum(traded_minutes(g) for g in segs if g is not None and symbol in group.active(g))
    return min(DAY_MINUTES, n or traded_minutes(seg))


def build_window(segs: list[Segment], cur: Segment | None, total: int, now: datetime) -> Window | None:
    """从 end 往回数 total 分钟的可交易时间。segs 时间升序、互不重叠；没有段时为 None。"""
    if not segs or total <= 0:
        return None
    if cur is not None:  # 含正在形成的这一分钟
        end = min(now.replace(second=0, microsecond=0) + MINUTE, cur.close)
    else:
        end = segs[-1].close
    cuts: list[tuple[Segment, datetime, datetime]] = []
    need = total
    for seg in reversed(segs):
        for a, b in reversed(spans(seg)):
            b = min(b, end)
            if need <= 0 or b <= a:
                continue
            a = max(a, b - need * MINUTE)
            cuts.append((seg, a, b))
            need -= _minutes(b - a)
    if not cuts:
        return None
    pieces: list[Piece] = []
    x = 0
    for seg, a, b in reversed(cuts):
        pieces.append(Piece(seg, a, b, x, gap_before=bool(pieces) and a > pieces[-1].end))
        x = pieces[-1].x1
    return Window(tuple(pieces), x, cur is not None)


def window_for(group: MonitorGroup, symbol: str, now: datetime) -> tuple[Window | None, list[Segment], Segment | None]:
    segs, cur = history(group, symbol, now)
    if not segs:
        return None, segs, cur
    return build_window(segs, cur, day_minutes(group, symbol, segs[-1]), now), segs, cur


# ───────── 价格序列 ─────────


def segment_closes(df: pd.DataFrame | None, seg: Segment) -> pd.Series:
    """这一段里真实 K 线的收盘价，和检测时同一口径（坏价去掉；盘前 / 盘后 / 夜盘去错价）。"""
    frame = session_frame(df, seg)
    n = frame.attrs.get("n_obs", 0)
    v = frame.iloc[:n]
    if n and seg.kind in THIN_SEGMENTS:
        v = despike(v)
    return v["close"][v["real"]].astype(float)  # 没有 K 线时也带着时间索引，调用方照样能按时刻截


def window_closes(df: pd.DataFrame | None, window: Window) -> list[pd.Series]:
    """窗口每一截的收盘价（和 window.pieces 一一对应）。去错价在整段上做完再截，窗口从一段中间开始时头几根也对。"""
    cache: dict[datetime, pd.Series] = {}
    out = []
    for p in window.pieces:
        if p.seg.open not in cache:
            cache[p.seg.open] = segment_closes(df, p.seg)
        s = cache[p.seg.open]
        out.append(s[(s.index >= pd.Timestamp(p.start)) & (s.index < pd.Timestamp(p.end))])
    return out


def downsample(window: Window, closes: list[pd.Series], *, keep: Iterable[datetime] = (),
               limit: int = MAX_POINTS) -> list[tuple[float, float, pd.Timestamp]]:
    """[(x, 价, 时刻)]，不超过 limit 个：每一截各自按分钟分桶、取桶内最后一根（桶不跨段）；每一截的第一根、最高 / 最低价所在的点和
    keep（异动那一刻，圆点要贴着线）另外保留。空档不补点。"""
    rows = [(i, int((t - p.start) / MINUTE), float(v), t)
            for i, (p, s) in enumerate(zip(window.pieces, closes)) for t, v in s.items()]
    if not rows:
        return []

    def point(r: tuple[int, int, float, pd.Timestamp]) -> tuple[float, float, pd.Timestamp]:
        return float(window.pieces[r[0]].x0 + r[1]), r[2], r[3]

    if len(rows) <= limit:
        return [point(r) for r in rows]
    prices = [r[2] for r in rows]
    firsts = {k for k, r in enumerate(rows) if k == 0 or r[0] != rows[k - 1][0]}  # 每一截的第一根：线从断开处的边上起
    must = {prices.index(max(prices)), prices.index(min(prices)), *firsts}
    wanted = {pd.Timestamp(t) for t in keep}
    extra = [k for k, r in enumerate(rows) if r[3] in wanted][-(limit // 4):]  # 异动再多也不能挤掉线本身
    step = max(2, math.ceil(len(rows) / limit))
    while True:
        last: dict[tuple[int, int], int] = {}
        for k, r in enumerate(rows):
            last[(r[0], r[1] // step)] = k
        idx = sorted(must | set(extra) | set(last.values()))
        if len(idx) <= limit or step > window.total:
            return [point(rows[k]) for k in idx]
        step += 1


def spark(window: Window, closes: list[pd.Series], base: float | None, *, width: int = SPARK_W,
          height: int = SPARK_H) -> dict[str, Any] | None:
    """列表里的小走势：横轴和大图一样按可交易时间，base（昨收）画成一条横线（算进纵轴范围，一定看得见）。"""
    pts = downsample(window, closes, limit=SPARK_POINTS)
    if len(pts) < 2:
        return None
    vals = [p[1] for p in pts] + ([base] if base else [])
    lo, hi = min(vals), max(vals)
    rng = (hi - lo) or 1.0

    def y(v: float) -> float:
        return round(height - 1 - (v - lo) / rng * (height - 2), 1)

    text = " ".join(f"{x / window.total * (width - 2) + 1:.1f},{y(v):.1f}" for x, v, _ in pts)
    return {"points": text, "width": width, "height": height, "base_y": y(base) if base else None}


# ───────── 参照价、收盘价 ─────────


@dataclass
class Closes:
    """某个收盘时刻的价：at(t) → (价, 是不是用分钟价顶替的)。同一时刻只有一个价，图上的昨收线和报价用的是同一个。"""

    group: MonitorGroup
    df: pd.DataFrame | None  # 分钟线（带 source 列）
    daily: pd.DataFrame | None = None
    fetched_at: datetime | None = None  # 日线是什么时候取的：那时还没收盘的那一天，日线里是盘中价，不能当收盘
    auction: bool = False  # 首尔 + Naver：收盘价以收盘竞价那根为准（还没出来时按下面的分钟价，标近似）
    _memo: dict[datetime, tuple[float | None, bool]] = field(default_factory=dict)

    def at(self, t: datetime) -> tuple[float | None, bool]:
        if t not in self._memo:
            self._memo[t] = self._at(t)
        return self._memo[t]

    def _at(self, t: datetime) -> tuple[float | None, bool]:
        if self.group.key in MINUTE_REF_KINDS:
            return asof_close(self.df, t), False
        if self.auction and (v := stored_auction(self.df, t)) is not None:
            return v, False
        row = None
        if self.fetched_at is not None and self.fetched_at >= t:
            tz = getattr(getattr(self.group.clock, "calendar", None), "tz", UTC)
            v = day_close(self.daily, t.astimezone(tz).date())
            row = v if v is not None and math.isfinite(v) and v > 0 else None
            if row is not None and self.fetched_at >= t + settle_lag(self.group):
                return row, False
        df = self.df[self.df.index >= pd.Timestamp(t - ASOF_MAX_AGE)] if self.df is not None else None
        v = asof_close(df, t)
        return (v if v is not None else row), True


def settle_lag(group: MonitorGroup) -> timedelta:
    """收盘后多久，日线里当天那一行才算官方收盘：美股和 prices_routing 换官方价同一个时限，海外要等过行情的延迟。"""
    return OFFICIAL_SETTLE if group.key == "us" else FOREIGN_SETTLE


def stored_auction(df: pd.DataFrame | None, close: datetime) -> float | None:
    """库里首尔收盘竞价那根 K 线（Naver 记在收盘前一分钟，prices_naver_kr.auction_close；库里用 source 区分交易所）。"""
    if df is None or df.empty or "source" not in df.columns:
        return None
    row = df[df.index == pd.Timestamp(close - MINUTE)]
    if row.empty or row["source"].iloc[-1] != "naver_krx":
        return None
    v = float(row["close"].iloc[-1])
    return v if math.isfinite(v) and v > 0 else None


# ───────── 报价 ─────────


@dataclass
class HoldingQuote:
    price: float | None = None
    ref: float | None = None
    seg: Segment | None = None  # 主报价来自哪个正规时段
    live: bool = False  # 那个时段正在交易
    stale: bool = False
    approx: bool = False
    ext_price: float | None = None
    ext_seg: Segment | None = None
    ext_at: datetime | None = None  # 次报价已经旧了时，它是哪一刻的价；新的为 None

    @property
    def change(self) -> float | None:
        return _change(self.price, self.ref)

    @property
    def ext_change(self) -> float | None:
        return _change(self.ext_price, self.price)


def _change(price: float | None, ref: float | None) -> float | None:
    return (price / ref - 1) * 100 if price and ref else None


def make_quote(segs: list[Segment], cur: Segment | None, df: pd.DataFrame | None, closes: Closes,
               now: datetime, short_days: Collection[date] = ()) -> HoldingQuote:
    """主报价：最近一个有价的正规时段（正在交易 = 最新价，收盘了 = 收盘价），涨跌较它自己的参照价。
    刚开盘还没有 K 线时先看上一个正规时段。次报价：那之后最近一个有成交的盘前 / 盘后 / 夜盘。
    short_days：期货提前收盘的日子，那天后半段没有 K 线不算数据旧。"""
    q = HoldingQuote(stale=True)
    regs = [s for s in reversed(segs) if s.kind in REGULAR_KINDS]
    waiting = False  # 这一段开始不久、行情还没到：不算数据旧
    for i, seg in enumerate(regs):
        live = seg is cur
        bars = segment_closes(df, seg)
        last = float(bars.iloc[-1]) if len(bars) else None
        approx = False
        if live or seg.kind in MINUTE_REF_KINDS:
            price = last
        else:
            price, approx = closes.at(seg.close)
        if not price:
            waiting = waiting or (live and traded_minutes(seg, end=now) <= STALE_MINUTES)
            continue
        ref, ref_approx = closes.at(seg.ref_at) if seg.ref_at is not None else (None, False)
        q = HoldingQuote(price=price, ref=ref, seg=seg, live=live, approx=approx or (ref_approx and ref is not None),
                         stale=i > 0 and not waiting)
        if i == 0 and len(bars) and (live or approx or seg.kind in MINUTE_REF_KINDS) and seg.day not in short_days:
            q.stale = traded_minutes(seg, bars.index[-1].to_pydatetime(), min(now, seg.close)) > STALE_MINUTES
        break
    if q.seg is not None:
        for seg in reversed([s for s in segs if s.open >= q.seg.close and s.kind in THIN_SEGMENTS]):
            bars = segment_closes(df, seg)
            if len(bars):
                q.ext_price, q.ext_seg = float(bars.iloc[-1]), seg
                last_at = bars.index[-1].to_pydatetime()
                if sum(traded_minutes(s, last_at + MINUTE, now) for s in segs) > STALE_MINUTES:
                    q.ext_at = last_at
                break
    return q


# ───────── 日线缓存 ─────────


@dataclass(frozen=True)
class DailyEntry:
    df: pd.DataFrame
    fetched_at: datetime


class DailyCache:
    """几只股票的日线：成功缓存 DAILY_TTL 秒，失败 DAILY_RETRY 秒内不再取（继续用以前取到的）；同时来的请求合并成一次。
    get 最多等 DAILY_WAIT 秒：等不及就返回手上有的，取数在后台跑完（最多 DAILY_LIMIT 秒），下一次刷新用得上。"""

    def __init__(self) -> None:
        self._data: dict[str, DailyEntry] = {}
        self._covered: set[str] = set()  # 上一次成功取数时要过的代码（没有日线的新股也算，不反复取）
        self._at: datetime | None = None
        self._expires = 0.0
        self._retry_at = 0.0
        self._task: asyncio.Task | None = None
        self._task_symbols: set[str] = set()
        self._task_started = 0.0

    async def get(self, prices: Any, symbols: list[str], now: datetime,
                  closed_at: datetime | None = None) -> dict[str, DailyEntry]:
        """closed_at：这些股票最近一次官方收盘定下来的时刻（last_settled）——缓存是在那之前取的，就要重取（里面今天那一行还不是收盘价）。"""
        if prices is None or not symbols:
            return {}
        want = set(symbols)
        mono = _time.monotonic()
        running = self._task is not None and not self._task.done()
        if not (running and want <= self._task_symbols):
            fresh = (want <= self._covered and mono < self._expires
                     and (closed_at is None or (self._at is not None and self._at >= closed_at)))
            if fresh or (mono < self._retry_at and want <= self._task_symbols):
                return dict(self._data)
            self._task_symbols, self._task_started = want, mono
            self._task = asyncio.create_task(self._fetch(prices, list(dict.fromkeys(symbols)), now))
        task = self._task
        left = DAILY_WAIT - (mono - self._task_started)
        if left > 0 and task is not None:
            await asyncio.wait({task}, timeout=left)  # 不取消它：别的请求也在等，超时了也让它跑完
        return dict(self._data)

    async def _fetch(self, prices: Any, symbols: list[str], now: datetime) -> None:
        try:
            got = await asyncio.wait_for(prices.daily_bars(symbols, lookback_days=DAILY_LOOKBACK_DAYS), DAILY_LIMIT)
            for s, df in (got or {}).items():
                if df is not None and not df.empty:
                    self._data[s] = DailyEntry(df, now)
        except Exception as exc:  # noqa: BLE001 - 取不到：参照价退回分钟价
            log.info("总览：取日线失败：%s", exc or type(exc).__name__)
            self._retry_at = _time.monotonic() + DAILY_RETRY
            return
        if failed := getattr(got, "failed", None):  # 部分代码失败：早点再试
            log.info("总览：%s 的日线没取到", "、".join(sorted(failed)))
            self._retry_at = _time.monotonic() + DAILY_RETRY
            return
        self._covered, self._at = set(symbols), now
        self._expires, self._retry_at = _time.monotonic() + DAILY_TTL, 0.0


def daily_cache(state: Any) -> DailyCache:
    """挂在 app.state 上的那一份。"""
    cache = getattr(state, "overview_daily", None)
    if cache is None:
        cache = state.overview_daily = DailyCache()
    return cache


# ───────── 每只持仓的计算 ─────────


@dataclass
class Plan:
    """一只持仓画什么（还没读价格）。"""

    symbol: str
    group: MonitorGroup | None = None
    window: Window | None = None
    segs: list[Segment] = field(default_factory=list)
    cur: Segment | None = None
    reason: str = ""  # 算不出窗口的原因


@dataclass
class Track:
    """一只持仓算好的价格。"""

    plan: Plan
    closes: list[pd.Series] = field(default_factory=list)
    refs: Closes | None = None
    quote: HoldingQuote = field(default_factory=lambda: HoldingQuote(stale=True))
    reason: str = ""  # 画不了线的原因


def make_plans(settings: Settings, calendar: Any, symbols: list[str], now: datetime) -> list[Plan]:
    """每只持仓的分组、段、窗口。一只出错（例如它的交易日历过期）不影响别的；整个分组算不出来时抛出，由调用方说明
    （不能当成“没有在盯盘”“没有异动”）。"""
    groups = build_groups(settings, calendar) if calendar is not None else []
    out = []
    for sym in symbols:
        group = next((g for g in groups if sym in g.symbols), None)
        p = Plan(sym, group)
        if group is None:
            p.reason = i18n.t("这只资产没有在盯盘")
        else:
            try:
                p.window, p.segs, p.cur = window_for(group, sym, now)
            except Exception as exc:  # noqa: BLE001 - CalendarExpired 等
                log.warning("总览：%s 的交易时段算不出来：%s", sym, exc)
            if p.window is None:
                p.reason = i18n.t("交易日历算不出最近的交易时段")
        out.append(p)
    return out


def is_stock(plan: Plan) -> bool:
    return plan.group is not None and plan.group.key not in MINUTE_REF_KINDS


def last_settled(plans: list[Plan], now: datetime) -> datetime | None:
    """这些股票最近一次官方收盘定下来（收盘 + settle_lag）的时刻。"""
    done = [s.close + settle_lag(p.group) for p in plans if p.group is not None and is_stock(p)
            for s in p.segs if s.kind in REGULAR_KINDS]
    return max((t for t in done if t <= now), default=None)


def skip_holidays(plan: Plan, df: pd.DataFrame | None, calendar: Any, now: datetime) -> set[date]:
    """期货：CmeClock 不收录节假日，圣诞、元旦照样切出一段空的 23 小时，会占满整个窗口。美股休市、又没有一根 K 线的段从 plan 里去掉，
    窗口接着往前取；美股开市的日子没有 K 线是没采到，照样留着。返回美股休市 / 提前收盘的日子（那天期货也可能提前停）。"""
    if plan.group is None or plan.group.key != "cme" or calendar is None:
        return set()
    short: set[date] = set()
    off: set[date] = set()
    for seg in plan.segs:
        try:
            s = calendar.session(seg.day)
        except Exception as exc:  # noqa: BLE001 - 日历过期：当作平常的交易日
            log.info("总览：查不到 %s 是不是休市：%s", seg.day, exc)
            continue
        if s is None or s.early_close:
            short.add(seg.day)
        if s is None and not len(segment_closes(df, seg)) and traded_minutes(seg, end=now) > STALE_MINUTES:
            off.add(seg.day)
    segs = [s for s in plan.segs if s.day not in off]
    if off and segs:
        plan.segs = segs
        plan.cur = plan.cur if plan.cur in segs else None
        plan.window = build_window(segs, plan.cur, day_minutes(plan.group, plan.symbol, segs[-1]), now)
    return short


def read_bars(store: Any, plan: Plan, now: datetime) -> pd.DataFrame | None:
    """库里这只资产的分钟线：从窗口里第一段的参照时刻之前一点，到现在。"""
    assert plan.window is not None
    used = [s for s in plan.segs if s.close > plan.window.start]
    last_reg = next((s for s in reversed(plan.segs) if s.kind in REGULAR_KINDS), None)
    if last_reg is not None:
        used.append(last_reg)
    back = BAR_LOOKBACK_CME if plan.group is not None and plan.group.key == "cme" else BAR_LOOKBACK
    start = min(min(s.open, s.ref_at or s.open) for s in used) - back
    return store.series([plan.symbol], start, now, with_source=True).get(plan.symbol)


def make_track(settings: Settings, store: Any, plan: Plan, entry: DailyEntry | None, now: datetime,
               calendar: Any = None) -> Track:
    """读库、算线和报价（同步，放进线程里跑）。calendar：美股交易日历（期货跳过休市日用，会改 plan 的窗口）。"""
    t = Track(plan, reason=plan.reason)
    if plan.window is None or plan.group is None:
        return t
    df = None
    if store is None:
        t.reason = i18n.t("没有分钟线库，画不了走势（tsen run 会自动采集）")
    else:
        try:
            df = read_bars(store, plan, now)
        except Exception as exc:  # noqa: BLE001
            log.warning("总览：读 %s 的分钟线失败：%s", plan.symbol, exc)
            t.reason = i18n.t("分钟线库暂时读不到")
    daily = entry.df if entry is not None else None
    if df is not None and daily is not None:  # 除权日早上库里可能还没换算（每 6 小时查一次拆股）；换算过的不会再除
        try:
            df = adjust_frame(df, daily, symbol=plan.symbol)
        except Exception as exc:  # noqa: BLE001
            log.info("总览：%s 按拆股换算失败：%s", plan.symbol, exc)
    short_days = skip_holidays(plan, df, calendar, now) if df is not None else set()
    t.refs = Closes(plan.group, df, daily, entry.fetched_at if entry is not None else None,
                    auction=closing_auction(settings, plan.group))
    t.closes = window_closes(df, plan.window)
    t.quote = make_quote(plan.segs, plan.cur, df, t.refs, now, short_days)
    if not t.reason and not any(len(s) for s in t.closes):
        t.reason = i18n.t("分钟线库里还没有这段时间的数据")
    return t


async def load_tracks(ctx: Any, cache: DailyCache, plans: list[Plan], symbols: list[str] | None = None) -> list[Track]:
    """取日线（一次要齐全部持仓的，列表和图共用一次取数）、读库、计算。symbols：只算这几只。"""
    now = ctx.clock()
    daily = await cache.get(ctx.prices, [p.symbol for p in plans if is_stock(p)], now, last_settled(plans, now))
    todo = [p for p in plans if symbols is None or p.symbol in symbols]
    return await asyncio.to_thread(
        lambda: [make_track(ctx.settings, ctx.bars, p, daily.get(p.symbol), now, ctx.calendar) for p in todo])


# ───────── 显示 ─────────


def pct_text(x: float | None) -> str:
    if x is None:
        return "—"
    return f"{x:+.1f}%" if abs(x) >= 0.05 else "0.0%"


def price_format(symbol: str) -> tuple[str, int]:
    """(货币符号, 小数位数)，和 fmt_price 一致。"""
    m = re.fullmatch(r"(.*?)0(?:\.(0+))?", fmt_price(symbol, 0.0))
    return (m.group(1), len(m.group(2) or "")) if m else ("", 2)


def date_text(d: date) -> str:
    return i18n.pick(f"{d.month} 月 {d.day} 日", f"{d:%b} {d.day}")


def close_label(seg: Segment) -> str:
    return i18n.t("{d}收盘", d=i18n.weekday(seg.day.weekday()))


def kind_label(seg: Segment) -> str:
    if seg.kind == "exchange":
        return i18n.t("盘中")
    if seg.kind == "utc":
        return i18n.t("加密")
    return i18n.t(seg.label)


def change_label(q: HoldingQuote) -> str:
    """主报价旁边的说明：“盘中” / “周五收盘”；期货、加密货币交易时写清楚较哪里算。"""
    if q.seg is None:
        return ""
    if q.seg.kind == "utc":
        return i18n.t("较 UTC 0 点")
    if not q.live:
        return close_label(q.seg)
    return i18n.t("较上一交易时段") if q.seg.kind == "cme" else i18n.t("盘中")


def headline(symbol: str, q: HoldingQuote, now: datetime, tz: Any) -> dict[str, Any]:
    """页面上的报价：大字是最新成交价。收盘后有盘前 / 盘后 / 夜盘的成交时，大字换成它（涨跌较最近一次收盘，旁边写时段），
    正规时段的收盘价和那天的涨跌放进小字 ext；没有时照旧：大字是正规时段的价，小字为空。"""
    if q.ext_seg is not None and q.ext_price is not None and q.seg is not None:
        label = tag = kind_label(q.ext_seg)
        if q.ext_at is not None:  # 已经旧了：写清楚是哪一刻的价（列表里地方小，只写时刻）
            at = q.ext_at.astimezone(tz)
            tag = at.strftime("%H:%M" if at.date() == now.astimezone(tz).date() else "%m-%d")
            label = i18n.t("{s}（截至 {t}）", s=label,
                           t=at.strftime("%H:%M" if at.date() == now.astimezone(tz).date() else "%m-%d %H:%M"))
        return {"price_text": fmt_price(symbol, q.ext_price), "change_pct": _round(q.ext_change),
                "change_text": pct_text(q.ext_change), "change_label": label, "tag": tag, "old": q.ext_at is not None,
                "ext": {"label": change_label(q), "day": i18n.weekday(q.seg.day.weekday()),
                        "price_text": fmt_price(symbol, q.price) if q.price else "—",
                        "change_pct": _round(q.change), "change_text": pct_text(q.change), "as_of": None}}
    return {"price_text": fmt_price(symbol, q.price) if q.price else "—", "change_pct": _round(q.change),
            "change_text": pct_text(q.change), "change_label": change_label(q), "tag": None, "old": False, "ext": None}


def _round(x: float | None, n: int = 2) -> float | None:
    return round(x, n) if x is not None and math.isfinite(x) else None


def headline_plans(plans: list[Plan]) -> list[Plan]:
    """标题以哪个市场为准：持仓最多的那个（一样多时取排在前面的），返回它的几只；都算不出来时为空。"""
    known = [p for p in plans if p.group is not None and p.segs]
    if not known:
        return []
    key = Counter(p.group.key for p in known).most_common(1)[0][0]
    return [p for p in known if p.group.key == key]


def headline_title(plans: list[Plan], now: datetime, tz: Any) -> tuple[str, str]:
    """(标题, 日期)：“美股盘中 / 盘前…”，休市时是“周五收盘”和那个交易日。"""
    mine = headline_plans(plans)
    today = date_text(now.astimezone(tz).date())
    if not mine:
        return i18n.t("总览"), today
    key = mine[0].group.key
    cur = next((p.cur for p in mine if p.cur is not None), None)
    market = i18n.t(GROUP_NAMES.get(key, key))
    if cur is None:
        seg = next((s for s in reversed(mine[0].segs) if s.kind in REGULAR_KINDS), mine[0].segs[-1])
        return close_label(seg), date_text(seg.day)
    if key == "us":
        return i18n.t({"night": "美股夜盘", "pre": "美股盘前", "post": "美股盘后"}.get(cur.kind, "美股盘中")), today
    if cur.break_start is not None and cur.break_end is not None and cur.break_start <= now < cur.break_end:
        state = i18n.t("午休")
    else:
        state = i18n.t("交易中") if cur.kind in MINUTE_REF_KINDS else kind_label(cur)
    return i18n.pick(f"{market}{state}", f"{market} · {state}"), today


def headline_move(row: dict) -> tuple[float | None, str]:
    """标题触发（按规则优先级）的幅度；有起点时是“个点”。读不通时退回 move_pct 列。"""
    trs = alerts_data._loads(row.get("triggers_json"))
    try:
        trs = [t for t in trs or [] if isinstance(t, dict) and "move_pct" in t]
        if trs:
            t = sorted(trs, key=lambda t: RULE_PRIORITY.get(str(t.get("rule")), 9))[0]
            move = float(t["move_pct"])
            return move, i18n.t(" 个点") if t.get("rule") in ("rapid", "day") and t.get("anchor_pct") is not None else "%"
    except (TypeError, ValueError):
        pass
    try:
        return (float(row["move_pct"]), "%") if row.get("move_pct") is not None else (None, "%")
    except (TypeError, ValueError):
        return None, "%"


def in_window(rows: list[dict], symbol: str, window: Window | None) -> list[tuple[dict, datetime, float]]:
    """这只资产落在窗口里的异动：[(原始行, 时刻, x)]，时间升序。"""
    if window is None:
        return []
    out = []
    for r in rows:
        ts = alerts_data.parse_ts(r.get("ts"))
        if r.get("symbol") == symbol and ts is not None and (x := window.x_of(ts)) is not None:
            out.append((r, ts, x))
    return out


def alert_rows(storage: Any, start: datetime, now: datetime) -> list[dict]:
    """[start, 现在] 的异动原始行；读不通时为空（走势照常画）。"""
    try:
        return storage.alert_rows_between(start, now + MINUTE)
    except Exception as exc:  # noqa: BLE001
        log.warning("总览：读取异动失败：%s", exc)
        return []


# ───────── 持仓列表 ─────────


async def holdings_board(ctx: Any, cache: DailyCache, symbol: str | None = None) -> dict[str, Any]:
    """GET /partials/overview/holdings 的 hb。"""
    u = ctx.settings.universe
    tz = ctx.settings.tz
    now = ctx.clock()
    syms = list(u.symbols)
    base = {"error": None, "title": i18n.t("总览"), "date_text": date_text(now.astimezone(tz).date()),
            "total_alerts": 0, "selected": None, "rows": [], "others": []}
    if not syms:
        return base
    try:
        plans = await asyncio.to_thread(make_plans, ctx.settings, ctx.calendar, syms, now)
        tracks = await load_tracks(ctx, cache, plans)
    except Exception as exc:  # noqa: BLE001 - 列表算不出来也不能让 htmx 报错
        log.exception("总览：持仓列表算不出来")
        return {**base, "error": f"{type(exc).__name__}: {exc}"[:160]}
    base["title"], base["date_text"] = headline_title(plans, now, tz)
    starts = [p.window.start for p in plans if p.window is not None]
    # “也动了”从标题那个市场的窗口算起：首尔单独放长假时它的窗口停在几天以前，不能把那几天别的异动都算进来
    others_from = min((p.window.start for p in headline_plans(plans) if p.window is not None), default=None)
    alerts = alert_rows(ctx.storage, min(starts), now) if starts else []
    for t in tracks:
        sym, q = t.plan.symbol, t.quote
        h = headline(sym, q, now, tz)
        base["rows"].append({
            "symbol": sym, "name": alerts_data.symbol_name(ctx.settings, sym),
            "price_text": h["price_text"], "change_pct": h["change_pct"], "change_text": h["change_text"],
            "change_label": h["change_label"], "tag": h["tag"], "old": h["old"], "ext": h["ext"],
            "alerts": len(in_window(alerts, sym, t.plan.window)),
            # 基准线和大字的涨跌同一个参照：大字是盘外价时较最近一次收盘（q.price），否则较昨收（q.ref）
            "spark": spark(t.plan.window, t.closes, q.price if h["ext"] else q.ref) if t.plan.window is not None else None,
            "stale": q.stale,
        })
    by_symbol: dict[str, list[dict]] = {}
    for r in alerts:
        ts = alerts_data.parse_ts(r.get("ts"))
        if r.get("symbol") and r["symbol"] not in syms and ts is not None and (others_from is None or ts >= others_from):
            by_symbol.setdefault(r["symbol"], []).append(r)
    others = []
    for sym, rs in by_symbol.items():
        v = alerts_data.to_view(rs[-1], ctx.settings)  # alert_rows_between 按时间升序
        if v["ts"] is None:
            continue
        others.append({"symbol": sym,
                       "name": ui_label(u, sym) if is_pseudo(sym) else alerts_data.symbol_name(ctx.settings, sym),
                       "count": len(rs), "last_id": v["id"], "last_at": v["ts"],
                       "direction": v["direction"], "why": v["headline"]})
    others.sort(key=lambda o: (o["last_at"], o["last_id"]), reverse=True)
    base["total_alerts"] = sum(r["alerts"] for r in base["rows"]) + sum(o["count"] for o in others)
    base["others"] = others[:MAX_OTHERS]
    if symbol in syms:
        base["selected"] = symbol
    else:  # 异动最多的；都没有时第一只（max 在并列时取最前面的）
        base["selected"] = max(base["rows"], key=lambda r: r["alerts"])["symbol"]
    return base


# ───────── 24 小时图 ─────────


def segments_payload(window: Window) -> list[dict[str, Any]]:
    """图顶的时段：首尾相接的同一种段（加密货币跨 UTC 0 点）并成一截。"""
    out: list[dict[str, Any]] = []
    for p in window.pieces:
        if out and not p.gap_before and out[-1]["kind"] == p.seg.kind:
            out[-1]["x1"] = p.x1
            continue
        out.append({"kind": p.seg.kind, "label": kind_label(p.seg), "x0": p.x0, "x1": p.x1, "gap_before": p.gap_before,
                    "regular": p.seg.kind in REGULAR_KINDS})
    return out


def refs_payload(window: Window, closes: Closes) -> tuple[list[dict[str, Any]], bool]:
    """(昨收线 [{x0, x1, value, label}], 有没有用分钟价顶替的)：参照价相同的相邻几截合成一条。
    叫法以窗口最后一截为准：它是盘后时，它的参照价叫“今收”、前一个叫“昨收”；否则它的叫“昨收”，更早的叫“前收”。"""
    last = window.pieces[-1].seg
    runs: list[dict[str, Any]] = []
    approx = False
    for p in window.pieces:
        if p.seg.ref_at is None:
            continue
        if runs and runs[-1]["ref_at"] == p.seg.ref_at and runs[-1]["x1"] == p.x0:
            runs[-1]["x1"] = p.x1
            continue
        runs.append({"ref_at": p.seg.ref_at, "x0": p.x0, "x1": p.x1})
    order = sorted({r["ref_at"] for r in runs}, reverse=True)
    names = {"post": ["今收", "昨收"], "cme": ["上段收盘"], "utc": ["UTC 0 点"]}.get(last.kind, ["昨收"])
    out = []
    for r in runs:
        value, ap = closes.at(r["ref_at"])
        if value is None:
            continue
        approx = approx or ap
        k = order.index(r["ref_at"])
        name = names[k] if k < len(names) else "前收"
        out.append({"x0": r["x0"], "x1": r["x1"], "value": round(value, 4), "label": i18n.t(name)})
    return out, approx


def ticks_payload(window: Window, tz: Any) -> list[dict[str, Any]]:
    """每个本地整点一个刻度。按 UTC 一小时一小时往前走，夏令时切换那天也只标真实经过的整点。"""
    out = []
    for p in window.pieces:
        loc = p.start.astimezone(tz)
        t = p.start + timedelta(minutes=(60 - loc.minute) % 60)
        while t < p.end:
            out.append({"x": p.x0 + _minutes(t - p.start), "label": t.astimezone(tz).strftime("%H:%M")})
            t += timedelta(hours=1)
    return out


def attribution_of(ctx: Any, row: dict, now: datetime) -> dict[str, Any]:
    """这条异动的归因；跟帖换成它那一波第一条的（自己那份只有一句“见那一条”）。
    state：done 有结论 / fallback 没用上大模型，只有板块拆分的判断和相关新闻（judgment、news）/ pending 还在找 / off 归因关着 / missing 一直没有回来。"""
    src, attr, lead_id = alerts_data.attribution_source(ctx.storage, row)
    ts = alerts_data.parse_ts(src.get("ts"))
    fallback = None if attr["structured"] else alerts_data.parse_fallback(attr["text"])
    if fallback is not None:
        state = "fallback"
    elif attr["summary"] or attr["causes"] or (attr["text"] or "").strip():
        state = "done"
    elif not ctx.settings.attribution.enabled:
        state = "off"
    else:
        state = "pending" if ts is not None and now - ts < PENDING_MAX else "missing"
    judgment = fallback["judgment"] if fallback else None
    return {"follow": lead_id is not None, "lead_id": lead_id, "driver": i18n.t(attr["driver"]) if attr["driver"] else None,
            "state": state, "summary": attr["summary"] if fallback is None else None,
            "causes": [{"text": c.text, "confidence": i18n.t(c.confidence)} for c in attr["causes"] if c.text],
            "judgment": i18n.t(judgment) if judgment else None, "news": fallback["news"] if fallback else [],
            "watch": attr["watch"]}


def alerts_payload(ctx: Any, rows: list[tuple[dict, datetime, float]], points: list[tuple[float, float, Any]],
                   now: datetime) -> list[dict[str, Any]]:
    tz = ctx.settings.tz
    out = []
    for row, ts, x in rows:
        v = alerts_data.to_view(row, ctx.settings)
        move, unit = headline_move(row)
        price = min(points, key=lambda p: abs(p[0] - x))[1] if points else None
        out.append({"id": row["id"], "x": x, "price": round(price, 4) if price is not None else None,
                    "time": ts.astimezone(tz).strftime("%H:%M"), "direction": v["direction"], "why": v["headline"],
                    "move_text": f"{move:+.1f}{unit}" if move is not None else "", "move_pct": _round(move),
                    "sector_pct": _round(v.get("sector_pct")), "idio_pct": _round(v.get("idio_pct")),
                    "url": f"/alerts/{row['id']}", **attribution_of(ctx, row, now)})
    return out


async def chart_payload(ctx: Any, cache: DailyCache, symbol: str) -> dict[str, Any] | None:
    """GET /api/overview/chart 的 JSON；不是持仓时为 None（404）。"""
    syms = list(ctx.settings.universe.symbols)
    if symbol not in syms:
        return None
    now = ctx.clock()
    try:
        plans = await asyncio.to_thread(make_plans, ctx.settings, ctx.calendar, syms, now)
    except Exception:  # noqa: BLE001 - 走势画不了，页面照常显示原因
        log.exception("总览：分组算不出来")
        plans = [Plan(s, reason=i18n.t("交易时段暂时算不出来，稍后会再试")) for s in syms]
    track = (await load_tracks(ctx, cache, plans, [symbol]))[0]
    return await asyncio.to_thread(_chart, ctx, track, now)


def _chart(ctx: Any, t: Track, now: datetime) -> dict[str, Any]:
    sym, q, w = t.plan.symbol, t.quote, t.plan.window
    tz = ctx.settings.tz
    prefix, decimals = price_format(sym)
    out: dict[str, Any] = {
        "available": False, "reason": t.reason, "symbol": sym, "name": alerts_data.symbol_name(ctx.settings, sym),
        **{k: v for k, v in headline(sym, q, now, tz).items() if k not in ("old", "tag")},
        "approx": q.approx, "stale": q.stale, "total": w.total if w else 0, "live": bool(w and w.live),
        "window_label": i18n.t("最近 24 小时") if w and w.total >= 23 * 60 else i18n.t("最近一个交易日"),
        "decimals": decimals, "prefix": prefix, "segments": [], "refs": [], "points": [], "ticks": [], "alerts": [],
    }
    if w is None or t.refs is None:
        return out
    found = in_window(alert_rows(ctx.storage, w.start, now), sym, w)
    points = downsample(w, t.closes, keep=[ts.replace(second=0, microsecond=0) for _, ts, _ in found])
    refs, ref_approx = refs_payload(w, t.refs)
    out.update(segments=segments_payload(w), refs=refs, ticks=ticks_payload(w, tz), approx=q.approx or ref_approx,
               points=[[x, round(v, 4), ts.to_pydatetime().astimezone(tz).strftime("%m-%d %H:%M")] for x, v, ts in points],
               alerts=alerts_payload(ctx, found, points, now))
    out["available"] = len(points) >= 2
    if not out["available"] and not out["reason"]:
        out["reason"] = i18n.t("分钟线库里还没有这段时间的数据")
    return out
