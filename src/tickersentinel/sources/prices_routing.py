"""行情源的组合：主源 + 兜底，日线收盘价取官方数据。

2026-10-23 用免费 Alpaca 账户实测（MU / SNDK / SKHY / SOXX，10-20～10-23）后的取舍：
- **实时分钟线以 yfinance 为主**：盘前盘后 04:00–20:00 完整；Alpaca 免费的 IEX 只有美东约 08:00–17:00，个股还缺 5–20% 的分钟。
- **兜底用 Alpaca**：主源报错或缺某个代码时补上。15 分钟以前的那部分用 SIP（全市场，04:00–20:00 完整），更近的只能用 IEX
  （免费账户的 SIP 不给最近 15 分钟）；一次请求跨过这条线时（段开始时估基线：[前几段的开盘, 现在)）拆成两截按代码拼起来。
- **分钟线不混用两个来源**：两边价格逐分钟一致，但成交量口径完全不同（yfinance 盘前成交量全为 0，盘中 MU 是 SIP 的 2.7 倍），
  基线的成交量画像和实时成交量必须来自同一处，否则“成交量为历史同时段的几倍”没有意义。所以只在主源整体失败或缺代码时才整段改用兜底。
- **日线收盘价优先用 SIP**：SIP 日线与官方收盘价一致（IEX 日线是 IEX 最后一笔成交，差 0.01–0.08%）。只替换主源日线里 SIP 也有的
  那几天的 close，其余列（如 yfinance 的复权价 adj_close）和当天还没收盘的那一行都保留主源的；SIP 失败就照用主源。
  “还没收盘”按交易日历（含提前收盘）+ SIP 的 15 分钟延迟判断，不靠 Alpaca 不返回在途日 K；两边差超过 2%（正常只差万分之几）的不替换、
  记警告，除非正好是“主源还没按之后的拆股换算”（那就用官方收盘，这一行的其他价格一起换算）；主源连拆股都没记下时，
  从最早一行起连续几行都差同一个倍数、之后的行一致（阶梯）也按拆股换算，并把推断出来的拆股记进 attrs["splits"]（审查 prices-2）。
- 兜底的日线也只用已经收盘的行（settled_daily，审查 prices-1）；组合起来的分钟线都返回 Bars、合并各路的 failed（审查 detect-1）。
- 主源只是没有数据（NoDataError）、兜底也没取到时原样抛 NoDataError，兜底真的报错才是 SourceError（审查 round6 prices-1）；
  按代码分路（SplitPriceSource、prices_alpaca.RoutedPriceSource）的部分失败统一在 prices_legs.merge_legs（审查 prices-4）。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, time, timedelta
from functools import lru_cache

import numpy as np
import pandas as pd

from tickersentinel.barstore import MIN_SPLIT_LOG
from tickersentinel.detect.splits import split_events
from tickersentinel.market_calendar import MarketCalendar
from tickersentinel.models import Quote
from tickersentinel.sources.base import NoDataError, PriceSource, SourceError
from tickersentinel.sources.prices_alpaca import SIP_DELAY, leaves
from tickersentinel.sources.prices_legs import merge_legs
from tickersentinel.timeutil import ET, utcnow

log = logging.getLogger(__name__)

# 收盘以后多久，官方日线当天那一行才算定了：SIP 只给 15 分钟以前的（SIP_DELAY），再留几分钟给收盘竞价的成交回报
OFFICIAL_SETTLE = SIP_DELAY + timedelta(minutes=5)
# 官方收盘与主源相差超过这个比例就不替换（实测正常只差 0.01–0.08%；差得多是口径错位：拆股换算滞后、在途日 K、代码映射错）
MAX_OFFICIAL_GAP = 0.02
# 主源没记下拆股时，至少这么多行“官方 / 主源”都差同一个倍数才认作拆股（审查 prices-2；零散的超差保留主源）
MIN_STEP_ROWS = 3


def _empty(df: pd.DataFrame | None) -> bool:
    return df is None or df.empty


class FallbackPriceSource(PriceSource):
    """主源失败或缺代码时，用兜底源补。history（可选）用于 15 分钟以前的分钟线请求。"""

    def __init__(self, primary: PriceSource, fallback: PriceSource, history: PriceSource | None = None):
        self.primary = primary
        self.fallback = fallback
        self.history = history
        self.name = f"{primary.name}（兜底 {fallback.name}）"
        self._degraded: set[str] = set()  # 正在用兜底的方法：只在状态变化时打警告，不每分钟刷屏

    def children(self) -> list[PriceSource]:
        return [x for x in (self.primary, self.fallback, self.history) if x is not None]

    def _note(self, method: str, missing: list[str], why: str, used: str) -> None:
        if method not in self._degraded:
            self._degraded.add(method)
            log.warning("行情主源 %s 的 %s %s，改用 %s：%s", self.primary.name, method, why, used, "、".join(missing))
        else:
            log.debug("继续用 %s 补 %s：%s", used, method, "、".join(missing))

    def _recovered(self, method: str) -> None:
        if method in self._degraded:
            self._degraded.discard(method)
            log.info("行情主源 %s 的 %s 已恢复", self.primary.name, method)

    async def _with_fallback(self, method: str, symbols: list[str], backup: PriceSource, *args,
                             settle=None, **kw) -> dict:
        """settle：兜底结果先过一遍（日线只留已收盘的行）。分钟线返回 Bars：主源报了取数失败（或整体失败）、兜底又没补上的代码
        记在 failed 里（审查 detect-1：原来 dict(...) 把 Bars.failed 丢了，篮子缺成分、降级判断都看不到）。"""
        symbols = list(symbols)
        error: Exception | None = None
        try:
            got_primary = await getattr(self.primary, method)(symbols, *args, **kw)
            out = dict(got_primary)
        except Exception as exc:
            error, got_primary, out = exc, None, {}
        # 主源只是“没有数据”（休市、段刚开始还没成交）：不算取数失败；兜底也没取到时原样抛出 NoDataError，
        # 监控的 NO_BARS_GRACE 才认得出（审查 prices-1：原来降成普通 SourceError，记成检测失败）
        nodata = isinstance(error, NoDataError)
        failed = ({} if nodata else {s: f"{type(error).__name__}: {error}" for s in symbols} if error is not None
                  else dict(getattr(got_primary, "failed", None) or {}))

        def result() -> dict:
            if method != "intraday_bars":
                return out
            from tickersentinel.sources.prices_yfinance import Bars

            return Bars(out, failed={s: why for s, why in failed.items() if s in symbols and _empty(out.get(s))})

        if method == "latest_quotes":
            missing = [s for s in symbols if s not in out]
        else:
            missing = [s for s in symbols if _empty(out.get(s))]
        if not missing:
            self._recovered(method)
            return result()
        why = ("没有数据" if nodata else f"失败（{type(error).__name__}: {error}）") if error else "没有返回"
        try:
            extra = await getattr(backup, method)(missing, *args, **kw)
        except Exception as exc:
            if nodata and isinstance(exc, NoDataError):
                raise error from None
            if nodata:  # 主源没有数据、兜底真的报错：算取数失败（分不清是休市还是 Yahoo 静默失败）
                raise SourceError(f"行情主源 {self.primary.name} 没有数据，兜底也失败：{backup.name} {exc}") from exc
            if error is not None:
                raise SourceError(f"行情主源与兜底都失败：{self.primary.name} {error}；{backup.name} {exc}") from exc
            log.info("兜底 %s 也没取到 %s：%s", backup.name, "、".join(missing), exc)
            return result()
        if settle is not None:
            extra = settle(extra)
        got = [s for s in missing if s in extra and (method == "latest_quotes" or not _empty(extra[s]))]
        if got:
            self._note(method, got, why, backup.name)
        out.update({s: extra[s] for s in got})
        if error is not None and not out:
            if nodata:  # 兜底也只是没有数据
                raise error
            raise SourceError(f"行情主源 {self.primary.name} 失败，兜底 {backup.name} 也没有数据：{error}")
        return result()

    async def intraday_bars(self, symbols, start, end=None, *, prepost: bool = False):
        backup: PriceSource = self.fallback
        if self.history is not None:
            cut = utcnow() - SIP_DELAY
            if end is not None and end <= cut:  # 全在 15 分钟以前（回放、段中途重启）：SIP
                backup = self.history
            elif start is not None and start < cut:  # 跨过 15 分钟那条线（段开始时估基线）：以前的 SIP、最近一截 IEX
                backup = _HistoryThenLive(self.history, self.fallback, cut)
        return await self._with_fallback("intraday_bars", symbols, backup, start, end, prepost=prepost)

    async def daily_bars(self, symbols, lookback_days):
        # 兜底的日线（SIP / IEX）只用已经收盘的行：主源日线失败或缺代码时，当天的在途日 K 不能当昨收 / 盘后参照价（审查 prices-1）
        return await self._with_fallback("daily_bars", symbols, self.history or self.fallback, lookback_days,
                                         settle=settled_daily)

    async def latest_quotes(self, symbols) -> dict[str, Quote]:
        return await self._with_fallback("latest_quotes", symbols, self.fallback)

    async def aclose(self) -> None:
        for leaf in leaves(self):
            await leaf.aclose()


class _HistoryThenLive(PriceSource):
    """兜底的分钟线按时间拆两截：cut（15 分钟前）以前用 history（SIP），之后用 live（IEX），按代码拼起来（审查 prices-2：
    段开始时估基线的请求止于 seg.open≈现在，原来整段交给 IEX，盘前只剩 08:00 以后、盘中缺分钟，这一整段的 σ 和 carry 都按残缺数据算）。
    成交量画像只用前几个同类段（都在 SIP 那一截）；IEX 那一截只是最近十几分钟，两边价格逐分钟一致。
    SIP 出错时整段交给 IEX（和原来一样）；IEX 出错时只少最后一截；两边都没有才抛。只用于分钟线。"""

    def __init__(self, history: PriceSource, live: PriceSource, cut: datetime):
        self.history = history
        self.live = live
        self.cut = cut
        self.name = f"{history.name}+{live.name}"

    async def intraday_bars(self, symbols, start, end=None, *, prepost: bool = False):
        symbols = list(symbols)
        old, new = await asyncio.gather(self.history.intraday_bars(symbols, start, self.cut, prepost=prepost),
                                        self.live.intraday_bars(symbols, self.cut, end, prepost=prepost),
                                        return_exceptions=True)
        for res in (old, new):
            if isinstance(res, BaseException) and not isinstance(res, Exception):
                raise res
        if isinstance(old, Exception):
            log.info("%s 取不到 15 分钟以前的分钟线，整段改用 %s：%s", self.history.name, self.live.name, old)
            return await self.live.intraday_bars(symbols, start, end, prepost=prepost)
        if isinstance(new, Exception):
            if not any(not _empty(v) for v in old.values()):
                raise new
            log.info("%s 取不到最近 15 分钟的分钟线，只用 %s 的：%s", self.live.name, self.history.name, new)
            new = {}
        out: dict[str, pd.DataFrame] = {}
        for sym in symbols:
            parts = [df for df in (old.get(sym), new.get(sym)) if not _empty(df)]
            if not parts:
                continue
            df = pd.concat(parts) if len(parts) > 1 else parts[0]
            out[sym] = df[~df.index.duplicated(keep="first")].sort_index()
        return out

    async def daily_bars(self, symbols, lookback_days):
        return await self.history.daily_bars(symbols, lookback_days)

    async def latest_quotes(self, symbols) -> dict[str, Quote]:
        return await self.live.latest_quotes(symbols)


@lru_cache(maxsize=1)
def _nyse() -> MarketCalendar:
    return MarketCalendar("XNYS")


def closed_rows(index: pd.Index, now: datetime) -> np.ndarray:
    """日线的哪几行（交易日）已经收盘、官方收盘定了：美东今天以前的；今天的要过了收盘（交易日历，含提前收盘）+ OFFICIAL_SETTLE。
    Alpaca 在盘中 / 收盘刚过时会不会返回当天的在途日 K 没有核实过，所以不靠它（审查 prices-3）。"""
    days = pd.DatetimeIndex(index)
    if days.tz is not None:
        days = days.tz_convert(ET).tz_localize(None)
    days = days.normalize()
    today = pd.Timestamp(now.astimezone(ET).date())
    mask = np.asarray(days < today)
    at_today = np.asarray(days == today)
    if at_today.any():
        try:
            s = _nyse().session(today.date())
        except Exception:  # noqa: BLE001 - 日历判断不了：当天的不算收盘
            s = None
        if s is not None and now >= s.close + OFFICIAL_SETTLE:
            mask = mask | at_today
    return mask


def settled_daily(frames: dict[str, pd.DataFrame], now: datetime | None = None) -> dict[str, pd.DataFrame]:
    """日线只留已经收盘的行（closed_rows）；一行都不剩的代码去掉。"""
    now = now or utcnow()
    out = {}
    for sym, df in frames.items():
        if not _empty(df):
            df = df[closed_rows(df.index, now)]
        if not _empty(df):
            out[sym] = df
    return out


def _unadjusted_factors(df: pd.DataFrame, day: date) -> list[float]:
    """day 那一行如果还没按之后的拆股换算，“官方（已换算）/ 主源”应该是多少：从最近一次拆股往前累乘 1 / 比例。"""
    out, f = [], 1.0
    for ex, ratio in reversed(split_events(df)):
        if ex <= day:
            break
        f /= ratio
        out.append(f)
    return out


def _rescale_row(a: pd.DataFrame, ts, f: float) -> None:
    """a 的 ts 那一行：价格 × f、成交量 ÷ f（就地改；close 由调用方定）。"""
    for col in ("open", "high", "low", "close", "adj_close", "vwap"):
        if col in a.columns:
            a.loc[ts, col] = float(a.loc[ts, col]) * f
    if "volume" in a.columns:
        a.loc[ts, "volume"] = float(a.loc[ts, "volume"]) / f


def _unrecorded_split(a: pd.DataFrame, common: pd.Index, q: np.ndarray, has_b: np.ndarray, ok: np.ndarray,
                      off: np.ndarray) -> tuple[int, float] | None:
    """主源既没换算、也没记下拆股（Yahoo 除权日早上可能这样，决策 21）时认出这次拆股（审查 prices-2）：
    官方有收盘的行里，从最早一行起连续 MIN_STEP_ROWS 行以上的“官方 / 主源”都接近同一个常数 c（|ln c| ≥ MIN_SPLIT_LOG），
    之后的行全都在容差内（或者没有了：除权日那一行还没出现）——拆股前的每一天都差同一个倍数，正是“主源还是旧价格”。
    主源记了这一段的拆股（交给 _unadjusted_factors）、或者超差零散不成阶梯（代码映射错、在途日 K……）都不算。
    返回（阶梯最后一行在 common 里的位置，c）。"""
    rows = np.flatnonzero(has_b)
    if not len(rows) or not off[rows[0]]:
        return None
    k = 0
    while k < len(rows) and off[rows[k]]:
        k += 1
    block, rest = rows[:k], rows[k:]
    if len(block) < MIN_STEP_ROWS or not ok[rest].all():
        return None
    c = float(np.median(q[block]))
    if not np.isfinite(c) or c <= 0 or abs(np.log(c)) < MIN_SPLIT_LOG or (np.abs(q[block] / c - 1) > MAX_OFFICIAL_GAP).any():
        return None
    first = pd.Timestamp(common[block[0]]).date()
    if any(ex > first for ex, _ in split_events(a)):  # 主源知道这一段有拆股：口径对不上是别的原因，不猜
        return None
    return int(block[-1]), c


def _ex_date_after(day: date) -> date:
    """day 之后的第一个交易日（推断出来的拆股的除权日）。"""
    try:
        return _nyse().next_session(day + timedelta(days=1)).day
    except Exception:  # noqa: BLE001 - 日历判断不了：按下一个工作日
        d = day + timedelta(days=1)
        while d.weekday() >= 5:
            d += timedelta(days=1)
        return d


def _replace_closes(sym: str, a: pd.DataFrame, b: pd.DataFrame, common: pd.Index) -> pd.DataFrame:
    """apply_official_closes 的替换：差距在容差内的换 close；主源还没按拆股换算的整行换算；其余保留主源、记警告。
    返回换算后的 a（可能是新的对象：成交量要换成浮点数才能写进非整数）。"""
    pa = a.loc[common, "close"].astype(float).to_numpy()
    pb = b.loc[common, "close"].astype(float).to_numpy()
    with np.errstate(divide="ignore", invalid="ignore"):
        q = pb / pa
    has_b = np.isfinite(pb) & (pb > 0)
    ok = has_b & (~np.isfinite(pa) | (pa <= 0) | (np.abs(q - 1) <= MAX_OFFICIAL_GAP))  # 主源这一天没有收盘：直接用官方的
    if ok.any():
        a.loc[common[ok], "close"] = pb[ok]
    off = has_b & ~ok
    if not off.any():
        return a
    if "volume" in a.columns:  # 换算成交量（÷ 1.25、÷ 0.1）得到非整数：pandas 3 不让写进 int64 列（审查 prices-3）
        a["volume"] = a["volume"].astype(float)
    rescaled, kept = [], []
    step = _unrecorded_split(a, common, q, has_b, ok, off)
    if step is not None:
        # 主源没记下的拆股：阶梯最后一行（除权日前一天）以前的每一行（包括官方日线没有的更早几行）一起按 c 换算，
        # 拆股记进 attrs["splits"]（有 splits 列就写在除权日那一行），现取的分钟线、carry 才知道要换算
        last, c = step
        cut = common[last]
        for ts in a.index[a.index <= cut]:
            _rescale_row(a, ts, c)
        a.loc[common[off], "close"] = pb[off]
        ex = _ex_date_after(pd.Timestamp(cut).date())
        ratio = 1 / c
        hit = [t for t in a.index if pd.Timestamp(t).date() == ex]
        if "splits" in a.columns and hit:  # splits 列里那一天的 0 会盖过 attrs（split_events 先读列）：写在列上
            a.loc[hit, "splits"] = ratio
        else:
            a.attrs["splits"] = {**dict(a.attrs.get("splits") or {}), ex: ratio}
        log.warning("%s：日线主源 %s 及以前还是拆股前的价格、也没有拆股记录，按官方日线认作 %s 除权的拆股（比例 %.4g）换算",
                    sym, f"{pd.Timestamp(cut):%m-%d}", f"{ex:%m-%d}", ratio)
        return a
    for i in np.flatnonzero(off):
        ts = common[i]
        f = next((f for f in _unadjusted_factors(a, pd.Timestamp(ts).date()) if abs(q[i] / f - 1) <= MAX_OFFICIAL_GAP), None)
        if f is None:
            kept.append(f"{pd.Timestamp(ts):%m-%d} {pb[i]:.4g} 对 {pa[i]:.4g}（{(q[i] - 1) * 100:+.1f}%）")
            continue
        _rescale_row(a, ts, f)
        a.loc[ts, "close"] = pb[i]
        rescaled.append(f"{pd.Timestamp(ts):%m-%d}")
    if rescaled:
        log.warning("%s：日线主源 %s 还是拆股前的价格，按官方日线换算", sym, "、".join(rescaled))
    if kept:
        log.warning("%s：官方收盘与日线主源相差超过 %.0f%%，保留主源：%s", sym, MAX_OFFICIAL_GAP * 100, "；".join(kept))
    return a


def apply_official_closes(primary: dict[str, pd.DataFrame], official: dict[str, pd.DataFrame], *,
                          now: datetime | None = None, today: date | None = None) -> dict[str, pd.DataFrame]:
    """用官方日线的 close 替换主源日线里同一天的 close；主源没有的代码直接用官方日线。官方日线只用已经收盘的交易日（closed_rows）。
    主源缺了某个已经收盘的交易日（在主源第一行之后）时用官方日线补上那一行：2026-11-21 实测 Yahoo 把 SNDK
    除权日（11-20）的收盘记成 NaN，那一行被丢掉以后，下一个交易日的“昨收”会退回前一天的收盘（拆股前的 94.39，实际 79.3），
    盘前就是一条“较昨收跌超 12%”的假警报。
    两边差超过 MAX_OFFICIAL_GAP 的不替换（记警告）；只有差距正好是“主源这一行还没按之后的拆股换算”时用官方收盘，
    并把这一行的开高低、adj_close、成交量一起换算（不然一行里两种口径）。
    now 默认是现在；只给 today 时按那天 0 点算（当天的都还没收盘）。"""
    if now is None:
        now = datetime.combine(today, time(0), tzinfo=ET) if today is not None else utcnow()
    out: dict[str, pd.DataFrame] = {}
    for sym in {*primary, *official}:
        a, b = primary.get(sym), official.get(sym)
        if not _empty(b):
            b = b[closed_rows(b.index, now)]
        if _empty(a):
            if not _empty(b):
                out[sym] = b
            continue
        if _empty(b) or "close" not in b:
            out[sym] = a
            continue
        attrs = dict(a.attrs)
        a = a.copy()
        a.attrs = attrs
        common = a.index.intersection(b.index)
        if len(common):
            a = _replace_closes(sym, a, b, common)
            attrs = dict(a.attrs)  # 推断出来的拆股记在 attrs 里
        gap = b.index[(~b.index.isin(a.index)) & (b.index > a.index[0])]
        if len(gap):
            add = b.loc[gap, [c for c in b.columns if c in a.columns]].copy()
            if "adj_close" in a.columns and "adj_close" not in add.columns:
                add["adj_close"] = add["close"]  # 缺的只是最近一两天，分红调整的差别可以忽略
            if "splits" in a.columns:
                add["splits"] = [float(attrs.get("splits", {}).get(pd.Timestamp(t).date(), 0.0)) for t in gap]
            log.warning("%s：日线主源缺了 %s，用官方日线补上", sym, "、".join(f"{t:%m-%d}" for t in gap))
            a = pd.concat([a, add]).sort_index()
        a.attrs = attrs
        out[sym] = a
    return out


class OfficialCloseSource(PriceSource):
    """日线的收盘价换成官方收盘（Alpaca SIP）；分钟线和报价原样交给内层。"""

    def __init__(self, inner: PriceSource, official: PriceSource):
        self.inner = inner
        self.official = official
        self.name = inner.name
        self._warned = False

    def children(self) -> list[PriceSource]:
        return [self.inner, self.official]

    async def intraday_bars(self, symbols, start, end=None, *, prepost: bool = False):
        return await self.inner.intraday_bars(symbols, start, end, prepost=prepost)

    async def latest_quotes(self, symbols) -> dict[str, Quote]:
        return await self.inner.latest_quotes(symbols)

    async def daily_bars(self, symbols, lookback_days):
        prim, off = await asyncio.gather(self.inner.daily_bars(symbols, lookback_days),
                                         self.official.daily_bars(symbols, lookback_days), return_exceptions=True)
        if isinstance(off, BaseException):
            if not self._warned:
                log.warning("官方日线（%s）取不到，收盘价沿用 %s：%s", self.official.name, self.inner.name, off)
                self._warned = True
            off = {}
        else:
            self._warned = False
        if isinstance(prim, BaseException):
            if not off:
                raise prim
            log.warning("日线主源失败，改用官方日线：%s", prim)
            prim = {}
        return apply_official_closes(prim, off)

    async def aclose(self) -> None:
        for leaf in leaves(self):
            await leaf.aclose()


class SplitPriceSource(PriceSource):
    """按代码分两路：pick(代码) 为真的走 match，其余走 rest（例如首尔股票走 Naver、其他海外代码走 yfinance）。
    分钟线结果里的 failed（取数失败的代码）两路合在一起。"""

    def __init__(self, pick, match: PriceSource, rest: PriceSource):
        self.pick = pick
        self.match = match
        self.rest = rest
        self.name = f"{rest.name}+{match.name}"

    def children(self) -> list[PriceSource]:
        return [self.match, self.rest]

    async def _route(self, method: str, symbols, *args, **kw) -> dict:
        symbols = list(symbols)
        a = [s for s in symbols if self.pick(s)]
        b = [s for s in symbols if not self.pick(s)]
        # 一路休市 / 出错只少那一路（分钟线把出错那一路的代码记进 failed），都没取到才抛（审查 prices-4）
        return await merge_legs([(self.match, a), (self.rest, b)], method, *args, **kw)

    async def intraday_bars(self, symbols, start, end=None, *, prepost: bool = False):
        return await self._route("intraday_bars", symbols, start, end, prepost=prepost)

    async def daily_bars(self, symbols, lookback_days):
        return await self._route("daily_bars", symbols, lookback_days)

    async def latest_quotes(self, symbols) -> dict[str, Quote]:
        return await self._route("latest_quotes", symbols)

    async def aclose(self) -> None:
        for leaf in leaves(self):
            await leaf.aclose()


__all__ = ["FallbackPriceSource", "OfficialCloseSource", "SplitPriceSource", "apply_official_closes"]
