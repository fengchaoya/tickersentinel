"""议息概率（FedWatch 式）的数据源：30 天联邦基金期货（Yahoo ZQ 各月合约）+ 纽约联储的 EFFR 与目标区间 + Kalshi（可选）。

- 期货：ZQ{月份码}{两位年}.CBT（fedwatch.zq_symbol），1 分钟线，Yahoo 标明延迟 10 分钟。分钟线库（barstore.py）里有、
  而且采集在跑（心跳里分钟线采集最近一次成功不到 10 分钟，或最新一根离“现在或最近一次 CME 收盘”不到 30 分钟）就读库；
  缺的代码、库不新时用 yfinance 现取最近 5 天（YFinancePriceSource.intraday_bars → _download：常驻运行的线程 / 缓存规矩都在那里），
  现取的结果缓存 5 分钟（ZQ 夜里成交稀、CME 节假日休市时库看起来“不新”，不能每次快照都下载一遍）。
- 网络数据（纽约联储、日程页、Kalshi、yfinance 现取）都走 _Refresh：过期后有旧值时最多等 1 秒，超时先用旧值、请求在后台接着跑；
  失败后 10 分钟内不再请求（有旧值用旧值，没有就直接报错）——异动推送附的宏观快照不能被这些慢请求拖住（决策 5：快讯求快）。
- 决议刚公布的那十来分钟，期货（延迟 10 分钟）还停在决议之前：哪些会议已经开过按现在判断，价格仍取期货最后一根，
  快照标注“期货还停在决议之前”（FedOddsSnapshot.lagging），这段时间不按期货推断刚开完会的变动。
- 当前目标区间与 EFFR：纽约联储 Markets API（markets.newyorkfed.org/api/rates/unsecured/effr/last/1.json，不要 key），
  每个工作日约美东 09:00 公布前一工作日的数，缓存 6 小时，取不到时沿用上次的。决议当天到次日上午它还是旧区间：
  这段时间按期货反推实际动了多少（fedwatch.infer_decided_move：下个月合约干净时直接用它，否则用生效月合约，月末的会议放大太多时不推断），
  标注“按期货推断”。
- 会议日期：事件表里 events_macro.py 收的 macro:fomc:* （有精确的公布时刻）；不够 n 次（事件表默认只收未来 100 天）
  或事件表没有时，再读美联储的议息日程页（FedEvents，缓存 6 小时）。不写死任何日期。
- Kalshi（macro.fed_odds.kalshi，默认开）：KXFEDDECISION 系列（每次会议“降 >25 / 降 25 / 不变 / 加 25 / 加 >25”五个互斥市场），
  公开行情接口不要账户，概率取买一卖一的中间价（盘口空时用最新成交价），不归一化（和 Kalshi 页面上显示的一致；
  五档相加通常在 1.00–1.05 之间，多出来的是尾部档位的价差）。缓存 kalshi_cache_seconds（默认 5 分钟）。
  默认开的理由：只读、免费、不要 key，每 5 分钟一次请求；它给的是完整的三向分布（远期会议的降息尾部期货的二叉法表示不了），
  周末和夜里也在交易（ZQ 周五 17:00 到周日 18:00 停）；取不到只少一列。

每个网络请求都有超时（默认 8 秒、不重试：宏观快照附在异动推送里，最多等 macro.timeout_seconds），失败抛 SourceError。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import httpx
import pandas as pd

from tickersentinel import fedwatch as fw
from tickersentinel.sources.base import SourceError
from tickersentinel.sources.http import get_json, make_client
from tickersentinel.timeutil import UTC, fmt_local, utcnow

if TYPE_CHECKING:
    from tickersentinel.barstore import BarStore
    from tickersentinel.config import Settings
    from tickersentinel.sources.prices_yfinance import YFinancePriceSource
    from tickersentinel.storage import Storage

log = logging.getLogger(__name__)

ET = ZoneInfo("America/New_York")
NYFED_EFFR_URL = "https://markets.newyorkfed.org/api/rates/unsecured/effr/last/1.json"
KALSHI_API = "https://api.elections.kalshi.com/trade-api/v2"
KALSHI_SERIES = "KXFEDDECISION"
KALSHI_PAGE = "https://kalshi.com/markets/kxfeddecision"
FOMC_KEY_PREFIX = "macro:fomc:"  # events_macro.fed_events 的例会；纪要是 macro:fomc_minutes:，不要混进来
HTTP_TIMEOUT = 8.0
RATE_TTL = 6 * 3600.0
MEETINGS_TTL = 6 * 3600.0
SNAP_TTL = 60.0
HISTORY = timedelta(days=5)  # 现取分钟线的长度：周一早上的“24 小时前”要能找到上周五
REF_LAG = timedelta(hours=24)  # 变化的参照：期货最后一根往前 24 小时
STORE_FRESH = timedelta(minutes=30)  # 库里最新一根离“现在 / 最近一次 CME 收盘”不超过这么久：采集在跑，读库
STALE_RANGE = timedelta(days=10)  # 决议后纽约联储这么多天还没更新区间：不再推断（多半是数据源出了问题）
KALSHI_WAIT = 5.0  # 还没有取到过 Kalshi 时，快照里最多等几秒
STALE_WAIT = 1.0  # 缓存过期、有旧值时最多等新请求几秒：超时先用旧值，请求在后台接着跑
NEG_TTL = 600.0  # 取数失败后这么久不再请求（有旧值用旧值）
KALSHI_MAX_STALE = 1800.0  # Kalshi 取不到时旧报价最多沿用多久（秒）：更旧的当没有，免得和 ZQ 并排的是几小时前的报价
YF_TTL = 300.0  # 库不新时 yfinance 现取的 ZQ 分钟线缓存多久
COLLECT_FRESH = timedelta(minutes=10)  # 心跳里分钟线采集最近一次成功不超过这么久：库在更新，读库
HEARTBEAT_KEY = "runtime:heartbeat"  # App.write_heartbeat 写的运行状态（含分钟线采集的 last_ok）
CHART_POINTS = 400


# ───────────────────────── 解析 ─────────────────────────


@dataclass(frozen=True)
class PolicyRate:
    day: date  # EFFR 所属日期（纽约联储次日上午公布）
    effr: float  # %
    lower: float  # 目标区间下限 %
    upper: float

    @property
    def label(self) -> str:
        return f"{self.lower:.2f}–{self.upper:.2f}%"


def parse_effr(data: Any) -> PolicyRate:
    """纽约联储 effr/last/N.json → 最新一天。字段：effectiveDate、percentRate、targetRateFrom、targetRateTo。"""
    rows = data.get("refRates") if isinstance(data, dict) else None
    best: PolicyRate | None = None
    for r in rows or []:
        if not isinstance(r, dict) or str(r.get("type", "EFFR")).upper() != "EFFR":
            continue
        try:
            pr = PolicyRate(date.fromisoformat(str(r["effectiveDate"])[:10]), float(r["percentRate"]),
                            float(r["targetRateFrom"]), float(r["targetRateTo"]))
        except (KeyError, TypeError, ValueError):
            continue
        if best is None or pr.day > best.day:
            best = pr
    if best is None:
        raise SourceError(f"[nyfed] 返回里没有 EFFR（格式变了？）：{str(data)[:200]}")
    return best


_KALSHI_RE = re.compile(r"-([CH])(\d+)$")
_KALSHI_EVENT_RE = re.compile(r"-(\d{2})([A-Z]{3})$")
_MONTHS = {m: i + 1 for i, m in enumerate("JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split())}


def kalshi_bucket(ticker: str) -> int | None:
    """市场代码的最后一段 → 变动 bp：H0 不变、H25 加 25、H26（>25）记 50、C25 降 25、C26 记 −50。"""
    m = _KALSHI_RE.search(ticker or "")
    if m is None:
        return None
    n = int(m.group(2))
    bp = n if n % fw.STEP_BP == 0 else (n // fw.STEP_BP + 1) * fw.STEP_BP
    return -bp if m.group(1) == "C" else bp


def kalshi_label(bp: int) -> str:
    """Kalshi 的“>25bp”两档：记成 ±50，显示成“>25bp”。"""
    if abs(bp) > fw.STEP_BP:
        return f"{'加息' if bp > 0 else '降息'} >25bp"
    return fw.move_label(bp)


def _dollars(m: dict, key: str) -> float | None:
    """价格字段：新格式 yes_bid_dollars（字符串，美元）；旧格式 yes_bid（整数，美分）。"""
    for k, scale in ((f"{key}_dollars", 1.0), (key, 0.01)):
        v = m.get(k)
        if v is None or v == "":
            continue
        try:
            return float(v) * scale
        except (TypeError, ValueError):
            continue
    return None


def _close(c: dict, key: str) -> float | None:
    sub = c.get(key)
    if not isinstance(sub, dict):
        return None
    return _dollars(sub, "close")


def market_prob(m: dict) -> float | None:
    """一个市场的概率：买一卖一中间价；盘口不全时用最新成交价。"""
    bid, ask = _dollars(m, "yes_bid"), _dollars(m, "yes_ask")
    if bid is not None and ask is not None and 0 < ask and bid <= ask:
        return (bid + ask) / 2
    return _dollars(m, "last_price")


@dataclass
class KalshiMeeting:
    day: date | None  # 会议日（strike_date 的美东日期）
    month: tuple[int, int] | None  # 事件代码里的年月（26DEC → (2026, 12)），对不上日期时按它对
    event: str
    probs: dict[int, float]  # 变动 bp → 概率（0–1）
    markets: dict[int, str] = field(default_factory=dict)  # 变动 bp → 市场代码（取历史 K 线用）
    volume: float | None = None

    def ranked(self) -> list[tuple[int, float]]:
        return sorted(self.probs.items(), key=lambda kv: (-kv[1], abs(kv[0])))


def parse_kalshi_events(data: Any) -> list[KalshiMeeting]:
    out: list[KalshiMeeting] = []
    for e in (data.get("events") if isinstance(data, dict) else None) or []:
        if not isinstance(e, dict):
            continue
        ticker = str(e.get("event_ticker") or "")
        day = None
        if e.get("strike_date"):
            try:
                day = datetime.fromisoformat(str(e["strike_date"]).replace("Z", "+00:00")).astimezone(ET).date()
            except ValueError:
                day = None
        month = None
        if (mm := _KALSHI_EVENT_RE.search(ticker)) and mm.group(2) in _MONTHS:
            month = (2000 + int(mm.group(1)), _MONTHS[mm.group(2)])
        probs: dict[int, float] = {}
        markets: dict[int, str] = {}
        volume = 0.0
        for m in e.get("markets") or []:
            if not isinstance(m, dict):
                continue
            bp = kalshi_bucket(str(m.get("ticker") or ""))
            p = market_prob(m)
            if bp is None or p is None:
                continue
            probs[bp] = p
            markets[bp] = str(m["ticker"])
            try:
                volume += float(m.get("volume_fp", m.get("volume")) or 0)
            except (TypeError, ValueError):
                pass
        if probs and (day or month):
            out.append(KalshiMeeting(day, month, ticker, dict(sorted(probs.items())), markets, volume or None))
    return out


def match_kalshi(items: list[KalshiMeeting], meetings: list[fw.Meeting]) -> dict[date, KalshiMeeting]:
    """Kalshi 的事件对到会议日：先按日期，对不上的按年月。"""
    days = {m.day for m in meetings}
    by_month = {(m.day.year, m.day.month): m.day for m in meetings}
    out: dict[date, KalshiMeeting] = {}
    for k in items:
        day = k.day if k.day in days else by_month.get(k.month) if k.month else None
        if day is None and k.day is not None and not meetings:
            day = k.day
        if day is not None:
            out.setdefault(day, k)
    return out


def parse_kalshi_candles(data: Any) -> list[tuple[datetime, float]]:
    """candlesticks → [(这根 K 线结束的时刻, 概率)]：收盘时的买一卖一中间价，没有就用收盘成交价。"""
    out: list[tuple[datetime, float]] = []
    for c in (data.get("candlesticks") if isinstance(data, dict) else None) or []:
        if not isinstance(c, dict) or c.get("end_period_ts") is None:
            continue
        bid, ask = _close(c, "yes_bid"), _close(c, "yes_ask")
        p = (bid + ask) / 2 if bid is not None and ask is not None and 0 < ask and bid <= ask else _close(c, "price")
        if p is None:
            continue
        out.append((datetime.fromtimestamp(int(c["end_period_ts"]), tz=UTC), p))
    out.sort()
    return out


# ───────────────────────── 计算 ─────────────────────────


def _asof(s: pd.Series, t: datetime) -> float | None:
    if s is None or s.empty:
        return None
    i = s.index.searchsorted(pd.Timestamp(t), side="right")
    return float(s.iloc[i - 1]) if i > 0 else None


def rates_at(closes: dict[str, pd.Series], t: datetime) -> dict[tuple[int, int], float]:
    out = {}
    for sym, s in closes.items():
        ym = fw.parse_zq_symbol(sym)
        v = _asof(s, t)
        if ym is not None and v is not None and v > 0:
            out[ym] = fw.implied_rate(v)
    return out


def compute(closes: dict[str, pd.Series], t: datetime, meetings: list[fw.Meeting], rate: PolicyRate | None,
            n: int | None, *, now: datetime | None = None) -> tuple[list[fw.FomcOdds], float | None, int | None]:
    """t 时刻（期货价格的时刻）的议息概率：(各次会议, 用来起算的区间下限, 刚开完的会议按期货推断的变动 bp 或 None)。
    now：判断哪些会议已经开过（默认 t）。期货延迟约 10 分钟：决议刚公布时 t 还在决议之前，按 t 判断的话刚开完的会议
    还会排在“下一次”、配上决议前的概率；按 now 判断就排掉了。期货还没反映这次决议（t 早于决议）时不推断它的变动。"""
    now = now or t
    rates = rates_at(closes, t)
    lower = rate.lower if rate else None
    effr = rate.effr if rate else None
    inferred = None
    last = fw.last_decided(meetings, now)
    if (rate is not None and last is not None and rate.day < last.effective and now - last.decision_at <= STALE_RANGE
            and t >= last.decision_at):
        mv = fw.infer_decided_move(rates, last, rate.effr, meetings)
        if mv is not None:
            inferred = mv
            lower = rate.lower + mv / 100
            effr = rate.effr + mv / 100
    return fw.fedwatch(lower, fw.meeting_moves(rates, meetings, now, effr=effr, n=n)), lower, inferred


def cme_reference(now: datetime) -> datetime:
    """CME 现在休市时返回最近一次收盘（周五 17:00 美东到周日 18:00 的周末、每天 17:00–18:00 的停盘），否则 now。"""
    et = now.astimezone(ET)
    wd, h = et.weekday(), et.hour
    close = et.replace(hour=17, minute=0, second=0, microsecond=0)
    if wd == 5 or (wd == 6 and h < 18):
        return (close - timedelta(days=wd - 4)).astimezone(UTC)
    if wd == 4 and h >= 17 or (wd < 4 and h == 17):
        return close.astimezone(UTC)
    return now


# ───────────────────────── 快照 ─────────────────────────


@dataclass
class FedOddsSnapshot:
    at: datetime
    rate: PolicyRate | None = None
    lower: float | None = None  # 起算的区间下限（刚开完会、纽约联储没更新时已按期货推断调整）
    inferred: int | None = None
    meetings: list[fw.FomcOdds] = field(default_factory=list)
    prices_at: datetime | None = None  # 期货最后一根的时刻
    ref_at: datetime | None = None  # “较 24h”的参照时刻
    kalshi: dict[date, KalshiMeeting] = field(default_factory=dict)
    source: str = ""  # barstore / yfinance / barstore+yfinance
    errors: dict[str, str] = field(default_factory=dict)
    lagging: date | None = None  # 刚开完的会议（决议日），期货最后一根还在它的决议之前（Yahoo 延迟约 10 分钟）

    def lag_note(self) -> str | None:
        return f"期货还停在 {self.lagging:%m-%d} 决议之前" if self.lagging is not None else None

    @property
    def next(self) -> fw.FomcOdds | None:
        return self.meetings[0] if self.meetings else None

    def range_label(self) -> str | None:
        if self.lower is None:
            return None
        return fw.level_label(self.lower)

    # ───── 文字 ─────

    @staticmethod
    def _items(moves: list[tuple[int, int]], change: dict[int, float] | None = None, *, k: int = 2,
               label=fw.move_label) -> str:
        """“加息 25bp 78%（24h +6） · 不变 22%”：前 k 档（整数百分比），变化（百分点）只写在第一档上。"""
        parts = []
        for bp, p in moves[:k]:
            if p < 1 and parts:
                continue
            ch = (change or {}).get(bp) if not parts else None
            extra = f"（24h {ch:+.0f}）" if ch is not None and abs(ch) >= 1 else ""
            parts.append(f"{label(bp)} {p}%{extra}")
        return " · ".join(parts)

    @staticmethod
    def _kalshi_pct(k: KalshiMeeting) -> list[tuple[int, int]]:
        return [(bp, fw.pct(p)) for bp, p in k.ranked()]

    def compact_line(self) -> str | None:
        """异动推送里的一行：下一次会议，概率最大的两档（期货），附 Kalshi 的。"""
        o = self.next
        if o is None:
            k = next(iter(sorted(self.kalshi.items())), None)
            if k is None:
                return None
            return f"🏛 议息预期 {k[0]:%m-%d}：{self._items(self._kalshi_pct(k[1]), label=kalshi_label)}（Kalshi）"
        lag = f"，{note}" if (note := self.lag_note()) else ""
        line = f"🏛 议息预期 {o.meeting.day:%m-%d}：{self._items(o.ranked_pct(), o.change)}（ZQ 期货{lag}）"
        if (k := self.kalshi.get(o.meeting.day)) is not None:
            line += f"｜Kalshi {self._items(self._kalshi_pct(k), k=1, label=kalshi_label)}"
        return line

    def lines(self, tz, *, k: int = 3) -> list[str]:
        """/macro、tsen macro、对话工具和归因提示词用：当前区间一行 + 每次会议一行。"""
        out = []
        head = []
        if self.lower is not None:
            head.append(f"目标区间 {fw.level_label(self.lower)}" + ("（刚开完会，按期货推断；纽约联储还没更新）" if self.inferred is not None else ""))
        if self.rate is not None:
            head.append(f"EFFR {self.rate.effr:.2f}%（{self.rate.day:%m-%d}）")
        if self.prices_at is not None:
            head.append(f"期货截至 {fmt_local(self.prices_at, tz, '%m-%d %H:%M')}")
        if (note := self.lag_note()) is not None:
            head.append(note + "（Yahoo 延迟约 10 分钟，概率是决议前的）")
        if head:
            out.append("- " + "，".join(head))
        days = [o.meeting.day for o in self.meetings] or sorted(self.kalshi)
        by_day = {o.meeting.day: o for o in self.meetings}
        for d in days:
            o, kx = by_day.get(d), self.kalshi.get(d)
            parts = []
            if o is not None:
                exp = o.expected_lower()
                mid = f"，会后区间中值的期望 {exp + fw.STEP_BP / 200:.2f}%" if exp is not None else ""
                parts.append(f"期货 {self._items(o.ranked_pct(), o.change, k=k)}{mid}")
            if kx is not None:
                parts.append(f"Kalshi {self._items(self._kalshi_pct(kx), k=k, label=kalshi_label)}")
            if parts:
                out.append(f"- {d:%Y-%m-%d} 议息：" + "；".join(parts))
        return out

    def to_json(self) -> dict[str, Any]:
        """入库用（alerts.macro_json 的 fed_odds）：每次会议各档概率（%），期货与 Kalshi 分开。"""
        return {
            "at": self.at.isoformat(), "prices_at": self.prices_at.isoformat() if self.prices_at else None,
            "lower": self.lower, "effr": self.rate.effr if self.rate else None, "inferred": self.inferred,
            "lagging": self.lagging.isoformat() if self.lagging else None,
            "meetings": [{"day": o.meeting.day.isoformat(), "zq": {str(bp): round(p * 100, 1) for bp, p in o.moves.items()},
                          "change_24h": {str(bp): round(c, 1) for bp, c in o.change.items()},
                          "kalshi": ({str(bp): round(p * 100, 1) for bp, p in self.kalshi[o.meeting.day].probs.items()}
                                     if o.meeting.day in self.kalshi else None)}
                         for o in self.meetings],
        }


class _Refresh:
    """一项网络数据的缓存：ttl 内直接用；过期后有旧值时最多等 stale_wait 秒（默认 STALE_WAIT；超时先用旧值，请求在后台接着跑，
    下一次就用上）；还没有值时等 cold_wait 秒（None = 等到请求自己超时）。失败后 NEG_TTL 内不再请求：
    有旧值用旧值，没有就直接报上次的错——不然数据源挂着的时候，每次快照都要再等一遍超时。
    max_stale（秒，None = 不限）：旧值比这更旧时当没有值（等 cold_wait、失败就报错），数据源一直挂着时不无限期沿用。"""

    def __init__(self, name: str):
        self.name = name
        self.value: Any = None
        self.at = 0.0  # 最近一次成功（monotonic）
        self.failed_at: float | None = None
        self.error = ""
        self.task: asyncio.Task | None = None

    def fresh(self, ttl: float) -> bool:
        return self.value is not None and time.monotonic() - self.at < ttl

    async def get(self, fetch, ttl: float, *, stale_wait: float | None = None, cold_wait: float | None = None,
                  max_stale: float | None = None):
        if self.fresh(ttl):
            return self.value
        stale = self.value if max_stale is None or self.fresh(max_stale) else None  # 还能拿来顶的旧值
        task = self.task
        running = task is not None and not task.done() and task.get_loop() is asyncio.get_running_loop()
        if not running:
            if self.failed_at is not None and time.monotonic() - self.failed_at < NEG_TTL:
                if stale is not None:
                    return stale
                raise SourceError(f"{self.error}（{NEG_TTL / 60:g} 分钟内不再重试）")
            task = self.task = asyncio.ensure_future(self._run(fetch))
            task.add_done_callback(lambda t: t.cancelled() or t.exception())  # 后台失败不报“exception was never retrieved”
        wait = (STALE_WAIT if stale_wait is None else stale_wait) if stale is not None else cold_wait
        try:
            if wait is None:
                return await asyncio.shield(task)
            return await asyncio.wait_for(asyncio.shield(task), wait)
        except asyncio.TimeoutError:
            if stale is not None:
                return stale
            raise SourceError(f"[{self.name}] {wait:g} 秒内没有返回") from None
        except Exception:
            if stale is not None:
                return stale
            raise

    async def _run(self, fetch):
        try:
            value = await fetch()
        except Exception as exc:
            self.failed_at, self.error = time.monotonic(), str(exc) or type(exc).__name__
            if self.value is not None:
                log.warning("%s 更新失败，沿用 %.0f 分钟前的（%g 分钟内不再请求）：%s", self.name,
                            (time.monotonic() - self.at) / 60, NEG_TTL / 60, exc)
            raise
        self.value, self.at, self.failed_at = value, time.monotonic(), None
        return value


class FedOddsSource:
    """议息概率。snapshot() 给快照（60 秒缓存），history() 给网页小图（下一次会议的概率随时间的变化，读分钟线库）。"""

    def __init__(self, settings: "Settings", *, storage: "Storage | None" = None, bars: "BarStore | None" = None,
                 yf: "YFinancePriceSource | None" = None, http: httpx.AsyncClient | None = None,
                 fed_events=None, clock=utcnow):
        self.settings = settings
        self.storage = storage
        self.bars = bars
        self._yf = yf
        self._own_http = http is None
        self._http = http
        self._fed_events = fed_events  # 测试里换成假的；None 时第一次用到才建（FedEvents，读美联储议息日程页）
        self.clock = clock
        self._rate = _Refresh("纽约联储 EFFR")
        self._page = _Refresh("美联储议息日程页")
        self._kalshi = _Refresh("Kalshi")
        self._zq: dict[tuple[str, ...], _Refresh] = {}  # 现取的 ZQ 分钟线（按要取的代码）
        self._meetings: tuple[float, list[fw.Meeting]] | None = None
        self._candles: dict[tuple, tuple[float, list]] = {}
        self._snap: tuple[float, FedOddsSnapshot] | None = None
        self._lock = asyncio.Lock()

    @property
    def cfg(self):
        return self.settings.macro.fed_odds

    @property
    def yf(self):
        if self._yf is None:
            from tickersentinel.sources.prices_yfinance import YFinancePriceSource

            self._yf = YFinancePriceSource()
        return self._yf

    @property
    def http(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = make_client(HTTP_TIMEOUT)
        return self._http

    async def aclose(self) -> None:
        for r in (self._rate, self._page, self._kalshi, *self._zq.values()):
            if r.task is not None and not r.task.done():
                r.task.cancel()
        if self._own_http and self._http is not None:
            await self._http.aclose()
        if self._fed_events is not None and hasattr(self._fed_events, "aclose"):
            await self._fed_events.aclose()

    # ───── 会议日期 ─────

    async def meetings(self, now: datetime | None = None) -> list[fw.Meeting]:
        now = now or self.clock()
        if self._meetings and time.monotonic() - self._meetings[0] < MEETINGS_TTL:
            got = self._meetings[1]
            if len(fw.upcoming(got, now)) >= self.cfg.meetings:
                return got
        got: dict[date, fw.Meeting] = {}
        if self.storage is not None:
            today = now.astimezone(ET).date()
            for e in self.storage.events_between(today - timedelta(days=120), today + timedelta(days=500)):
                if e.kind == "macro" and e.key.startswith(FOMC_KEY_PREFIX):
                    got[e.day] = fw.Meeting(e.day, e.at)
        if len(fw.upcoming(list(got.values()), now)) < self.cfg.meetings or fw.last_decided(list(got.values()), now) is None:
            try:
                for e in await self._page_events():
                    if e.key.startswith(FOMC_KEY_PREFIX):
                        got.setdefault(e.day, fw.Meeting(e.day, e.at))
            except SourceError as exc:
                if not got:
                    raise
                log.info("议息日程页读取失败，只用事件表里的 %d 次会议：%s", len(got), exc)
        meetings = sorted(got.values(), key=lambda m: m.day)
        if not meetings:
            raise SourceError("[fed_odds] 没有议息会议日期（事件表和美联储日程页都没有）")
        self._meetings = (time.monotonic(), meetings)
        return meetings

    async def _page_events(self):
        if self._fed_events is None:
            from tickersentinel.sources.events_macro import FedEvents

            self._fed_events = FedEvents(["fomc"], timeout=self.settings.sources.http_timeout_seconds)
        return await self._page.get(self._fed_events.events, MEETINGS_TTL)

    # ───── 纽约联储 ─────

    async def policy_rate(self) -> PolicyRate:
        async def fetch() -> PolicyRate:
            return parse_effr(await get_json(self.http, NYFED_EFFR_URL, retries=0, source="nyfed"))

        return await self._rate.get(fetch, RATE_TTL)

    # ───── Kalshi ─────

    async def _fetch_kalshi(self) -> list[KalshiMeeting]:
        data = await get_json(self.http, f"{KALSHI_API}/events", retries=0, source="kalshi",
                              params={"series_ticker": KALSHI_SERIES, "status": "open",
                                      "with_nested_markets": "true", "limit": 20})
        items = parse_kalshi_events(data)
        if not items:
            raise SourceError("[kalshi] 没有解析出议息市场（格式变了？）")
        return items

    async def kalshi_events(self) -> list[KalshiMeeting]:
        return await self._kalshi.get(self._fetch_kalshi, self.cfg.kalshi_cache_seconds, max_stale=self._kalshi_max_stale())

    def _kalshi_max_stale(self) -> float:
        return max(KALSHI_MAX_STALE, 3.0 * self.cfg.kalshi_cache_seconds)

    async def _kalshi_quick(self) -> list[KalshiMeeting]:
        """快照用：有旧值时最多等 STALE_WAIT 秒、还没取到过时最多等 KALSHI_WAIT 秒；超时的请求在后台接着跑（下一次快照用上）。"""
        return await self._kalshi.get(self._fetch_kalshi, self.cfg.kalshi_cache_seconds, cold_wait=KALSHI_WAIT,
                                      max_stale=self._kalshi_max_stale())

    async def kalshi_history(self, ticker: str, start: datetime, end: datetime) -> list[tuple[datetime, float]]:
        span = end - start
        period = 1 if span <= timedelta(hours=26) else 60 if span <= timedelta(days=40) else 1440
        key = (ticker, period, int(start.timestamp()) // 300, int(end.timestamp()) // 300)
        hit = self._candles.get(key)
        if hit and time.monotonic() - hit[0] < self.cfg.kalshi_cache_seconds:
            return hit[1]
        data = await get_json(self.http, f"{KALSHI_API}/series/{KALSHI_SERIES}/markets/{ticker}/candlesticks",
                              retries=0, source="kalshi",
                              params={"start_ts": int(start.timestamp()), "end_ts": int(end.timestamp()),
                                      "period_interval": period})
        rows = parse_kalshi_candles(data)
        if len(self._candles) > 64:
            self._candles.clear()
        self._candles[key] = (time.monotonic(), rows)
        return rows

    # ───── 期货 ─────

    async def contract_closes(self, symbols: list[str], now: datetime) -> tuple[dict[str, pd.Series], str, str | None]:
        """{代码: 收盘价序列}、来源、出错说明。库新就读库；缺的、库不新的现取 yfinance；现取失败时用库里旧的。"""
        start = now - HISTORY
        stored: dict[str, pd.Series] = {}
        if self.bars is not None:
            try:
                stored = {s: df["close"] for s, df in self.bars.series(symbols, start, now).items()}
            except Exception as exc:  # noqa: BLE001 - 库读不通就当没有
                log.info("议息概率：分钟线库读取失败：%s", exc)
        ref = cme_reference(now)
        latest = max((s.index[-1] for s in stored.values() if not s.empty), default=None)
        fresh = latest is not None and (latest.to_pydatetime() >= ref - STORE_FRESH or self._collector_ok(now))
        todo = [s for s in symbols if not (fresh and s in stored)]
        if not todo:
            return stored, "barstore", None
        key = tuple(todo)
        cache = self._zq.get(key)
        if cache is None:
            if len(self._zq) > 8:
                self._zq.clear()
            cache = self._zq[key] = _Refresh("ZQ 期货（yfinance 现取）")

        async def fetch():
            return await self.yf.intraday_bars(todo, start=start, end=now + timedelta(minutes=1), prepost=True)

        try:
            got = await cache.get(fetch, YF_TTL)
        except SourceError as exc:
            if stored:
                return stored, "barstore", f"yfinance：{exc}"
            raise
        out = dict(stored)
        for s, df in got.items():
            if df is not None and not df.empty:
                out[s] = df["close"].dropna()
        src = "yfinance" if not (set(out) - set(got)) else "barstore+yfinance"
        return out, src, None

    def _collector_ok(self, now: datetime) -> bool:
        """分钟线采集在跑、最近一次成功不久（tsen run 的心跳，单独运行的 tsen web 也读得到）：库是新的，只是 ZQ 最近没成交
        （夜里成交稀、CME 节假日休市）。没有心跳（预览、测试、只开了 tsen web）时 False，按最新一根的时间判断。"""
        if self.storage is None:
            return False
        try:
            hb = json.loads(self.storage.kv_get(HEARTBEAT_KEY) or "null") or {}
            last_ok = (hb.get("bars") or {}).get("last_ok")
            if not last_ok:
                return False
            at = datetime.fromisoformat(last_ok)
        except Exception:  # noqa: BLE001 - 心跳读不通就当不知道
            return False
        return at.tzinfo is not None and -timedelta(minutes=2) <= now - at <= COLLECT_FRESH

    # ───── 快照 ─────

    async def snapshot(self, now: datetime | None = None, *, use_cache: bool = True) -> FedOddsSnapshot:
        async with self._lock:
            if use_cache and self._snap and time.monotonic() - self._snap[0] < SNAP_TTL:
                return self._snap[1]
            snap = await self._build(now or self.clock())
            self._snap = (time.monotonic(), snap)
            return snap

    async def _build(self, now: datetime) -> FedOddsSnapshot:
        snap = FedOddsSnapshot(at=now)
        n = self.cfg.meetings
        try:
            meetings = await self.meetings(now)
        except SourceError as exc:
            snap.errors["meetings"] = str(exc)
            meetings = []
        symbols = fw.contracts_needed(meetings, now, n) if meetings else []
        jobs: dict[str, Any] = {"rate": self.policy_rate()}
        if symbols:
            jobs["zq"] = self.contract_closes(symbols, now)
        if self.cfg.kalshi:
            jobs["kalshi"] = self._kalshi_quick()
        results = dict(zip(jobs, await asyncio.gather(*jobs.values(), return_exceptions=True)))
        for v in results.values():
            if isinstance(v, BaseException) and not isinstance(v, Exception):
                raise v
        rate = results.get("rate")
        if isinstance(rate, Exception):
            snap.errors["nyfed"] = _err(rate)
            rate = None
        snap.rate = rate
        kx = results.get("kalshi")
        if isinstance(kx, Exception):
            snap.errors["kalshi"] = _err(kx)
        elif kx:
            snap.kalshi = {d: k for d, k in match_kalshi(kx, fw.upcoming(meetings, now, n)).items()
                           if d >= now.astimezone(ET).date()}
            if not meetings:
                snap.kalshi = dict(sorted(snap.kalshi.items())[:n])
        zq = results.get("zq")
        if isinstance(zq, Exception):
            snap.errors["zq"] = _err(zq)
        elif zq is not None:
            closes, snap.source, note = zq
            if note:
                snap.errors["zq"] = note
            closes = {s: c for s, c in closes.items() if not c.empty}
            if closes:
                snap.prices_at = max(c.index[-1] for c in closes.values()).to_pydatetime()
                t = min(now, snap.prices_at + timedelta(minutes=1))
                snap.meetings, snap.lower, snap.inferred = compute(closes, t, meetings, rate, n, now=now)
                last = fw.last_decided(meetings, now)
                if last is not None and t < last.decision_at and now - last.decision_at <= STALE_RANGE:
                    snap.lagging = last.day
                snap.ref_at = snap.prices_at - REF_LAG
                ref, _, _ = compute(closes, snap.ref_at, meetings, rate, n)
                before = {o.meeting.day: o for o in ref}
                for o in snap.meetings:
                    b = before.get(o.meeting.day)
                    if b is not None:
                        o.change = {bp: (p - b.moves.get(bp, 0.0)) * 100 for bp, p in o.moves.items()}
            missing = [s for s in symbols if s not in closes]
            if missing and snap.meetings:
                snap.errors.setdefault("zq", f"缺合约：{'、'.join(missing)}")
        if snap.lower is None and rate is not None:
            snap.lower = rate.lower
        if not snap.meetings and not snap.kalshi:
            raise SourceError("[fed_odds] 议息概率算不出来：" + "；".join(f"{k}: {v}" for k, v in snap.errors.items()))
        return snap

    # ───── 网页小图 ─────

    async def history(self, start: datetime, end: datetime, *, now: datetime | None = None, tz=None,
                      with_kalshi: bool = True) -> dict[str, Any]:
        """下一次会议各档概率随时间的变化（%）：期货按分钟线库现算，Kalshi 用它的历史 K 线。
        窗口起点不早于上一次会议的公布时刻（那之前“下一次会议”的起算点不同）。"""
        from tickersentinel.web.alerts_chart import drop_repeated_hour, shift

        now = now or self.clock()
        tz = tz or self.settings.tz
        meetings = await self.meetings(now)
        ups = fw.upcoming(meetings, now, 1)
        if not ups:
            return {"meeting": None, "zq": [], "kalshi": []}
        m = ups[0]
        last = fw.last_decided(meetings, now)
        if last is not None and last.decision_at > start:
            start = last.decision_at
        end = min(end, now)
        try:
            rate = await self.policy_rate()
        except SourceError:
            rate = None
        months = []
        ym = fw.et_month(start)
        while ym <= fw.month_add(m.month, 1):
            months.append(ym)
            ym = fw.month_add(ym, 1)
        symbols = [fw.zq_symbol(*x) for x in months]
        zq: list[dict[str, Any]] = []
        if self.bars is not None:
            series = await asyncio.to_thread(self.bars.series, symbols, start - HISTORY, end)
            closes = {s: df["close"].dropna() for s, df in series.items() if not df.empty}
            zq = _zq_history(closes, meetings, m, rate, start, end, tz, shift, drop_repeated_hour)
        kalshi: list[dict[str, Any]] = []
        if with_kalshi and self.cfg.kalshi:
            try:
                items = match_kalshi(await self.kalshi_events(), [m])
                k = items.get(m.day)
                if k is not None:
                    wanted = [bp for bp in {o["bp"] for o in zq} | {bp for bp, _ in k.ranked()[:2]} if bp in k.markets]
                    rows = await asyncio.gather(*(self.kalshi_history(k.markets[bp], start, end) for bp in wanted),
                                                return_exceptions=True)
                    for bp, r in zip(wanted, rows):
                        if isinstance(r, Exception):
                            continue
                        pts = drop_repeated_hour([[shift(t, tz), round(p * 100, 2)] for t, p in r if start <= t <= end + timedelta(hours=1)])
                        kalshi.append({"bp": bp, "label": kalshi_label(bp), "points": pts})
            except SourceError as exc:
                log.info("Kalshi 历史 K 线取不到：%s", exc)
        return {"meeting": m.day.isoformat(), "zq": zq, "kalshi": kalshi,
                "start": start.isoformat(), "end": end.isoformat()}


def _zq_history(closes, meetings, m, rate, start, end, tz, shift, drop_repeated_hour) -> list[dict[str, Any]]:
    stamps = sorted({t for s in closes.values() for t in s.index if start <= t.to_pydatetime() <= end})
    if not stamps:
        return []
    step = max(1, len(stamps) // CHART_POINTS)
    grid = stamps[::step]
    if grid[-1] != stamps[-1]:
        grid.append(stamps[-1])
    by_bp: dict[int, list] = {}
    for ts in grid:
        t = ts.to_pydatetime()
        odds, _, _ = compute(closes, t, meetings, rate, 1)
        if not odds or odds[0].meeting.day != m.day:
            continue
        for bp in odds[0].moves:
            by_bp.setdefault(bp, [])
        for bp, pts in by_bp.items():
            pts.append([shift(t, tz), round(odds[0].moves.get(bp, 0.0) * 100, 2)])
    out = []
    for bp in sorted(by_bp, key=lambda b: (abs(b), b)):
        pts = drop_repeated_hour(by_bp[bp])
        if any(p[1] >= 1 for p in pts):
            out.append({"bp": bp, "label": fw.move_label(bp), "points": pts})
    return out


def _err(exc: Exception) -> str:
    text = str(exc) or type(exc).__name__
    return text[:200]
