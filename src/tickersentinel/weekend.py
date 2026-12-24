"""美股休市（周末、节假日）时的行情：Hyperliquid 上 trade.xyz 的永续合约（决策 27）。

周末没有正股、期货、指数的成交，但 trade.xyz 的股票、股指、大宗商品、外汇合约 7×24 小时交易，周末每个小时都有成交（2026-12 实测
SP500、XYZ100 一个周末各约 1 亿美元，MU、SNDK、SKHX 1500–1800 万美元）。2026-05 起约 27 个周末：周末合约的涨跌和标的重开时的
实际跳空相关 0.7（标普、纳指、黄金、白银）～0.9（原油）～0.96–0.99（MU、SNDK、LITE 对周一盘前开盘；SK 海力士对周一首尔开盘 0.97）。
所以这里只当“周末的风向”：合约是平台自己撮合定价的（标的休市时 oracle 跟着盘口走，标记价限在一个区间里、每次最多动 ±0.5%，
大行情会一格一格地滞后），不是标的本身的成交，页面和简报上都要这么写。

- 存法：合约存在**它自己的代码**下（xyz:SP500、xyz:MU；来源 hyperliquid_perp，1 分钟线取不到时摊开的 5 分钟线记 hyperliquid_perp_5m），
  原来的代码（^GSPC、MU）一根都不变：宏观页判断休市、σ、异动走势图、导出、采集游标都按原来的代码走，不会以为周末开着市。
  显示时按“原序列空档前最后一根真实值 × 合约从那以后的涨跌”接上（web/macro_data.py）。
- 采什么：宏观变量（含主题的）里 WEEKEND_PROXIES 认得的、持仓的同名合约（海外持仓用它只盯盘的 ADR：000660.KS → SKHY）。
  没有替代的（VIX、美元指数、美债收益率、韩元、人民币、创业板）不补：xyz:VIX、xyz:DXY、xyz:KRW 已下架，美债收益率合约（para:10Y）一个周末
  只有几万美元，Upbit 的 USDT/韩元实测和韩元重开跳空相关 −0.06（加密溢价噪声）。
- 什么时候采（closed_windows）：每段美股休市（连续几天不是 NYSE 交易日）从前一天 00:00 到最后一天 22:00（美东）。
  周末 = 周五 00:00 → 周日 22:00：前面留出周五白天，好对上每个标的自己的“最后一根真实值”（首尔周五 06:00 ET 收 NXT、标普 16:00、
  期货 17:00、美股盘后 20:00），后面盖住周日晚上各市场重开（外汇 17:00、CME 18:00、首尔周一 09:00 = 周日 19:00 / 20:00、美股夜盘 20:00）。
- 只用于网页的宏观页（“周末”视图）和周日傍晚的开盘前简报（agents/brief.py 的 weekend）；检测、推送、回放都不变（周末仍不盯盘，决策 16）。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING

from tickersentinel.barstore import PERP_COARSE_SOURCE, PERP_SOURCE, PERP_SOURCES
from tickersentinel.config import is_us_symbol
from tickersentinel.timeutil import ET, UTC

if TYPE_CHECKING:
    from tickersentinel.config import Settings
    from tickersentinel.market_calendar import MarketCalendar

# Yahoo 代码 → trade.xyz 的合约名（不带 dex；weekend_proxies 按 sources.night.dex 拼上）。
# 2026-12-23 核过都在交易；股指、大宗商品的合约跟的是期货 / 指数本身，汇率合约 JPY 是“美元兑日元”方向（161.7），和 JPY=X 一致
WEEKEND_PROXIES: dict[str, str] = {
    "^GSPC": "SP500", "ES=F": "SP500", "^SPX": "SP500",
    "^IXIC": "XYZ100", "^NDX": "XYZ100", "NQ=F": "XYZ100",  # XYZ100 跟纳斯达克 100（不是综指，周末只当方向看）
    "^SOX": "SMH", "SOXX": "SMH",  # 半导体 ETF 的合约，周末很薄
    "CL=F": "CL", "BZ=F": "BRENTOIL", "GC=F": "GOLD", "SI=F": "SILVER", "HG=F": "COPPER", "NG=F": "NATGAS",
    "JPY=X": "JPY", "EURUSD=X": "EUR",
    "^KS11": "KR200", "^KS200": "KR200",  # KOSPI 200 的合约（综指没有）
}
WINDOW_END = time(22, 0)  # 休市最后一天采到美东 22:00（周日晚上各市场都已重开）
MAX_RUN = 10  # 连续休市最多看这么多天（交易日历出问题时不至于死循环）

log = logging.getLogger(__name__)


def contract_code(name: str, dex: str) -> str | None:
    """合约名 → 库里的代码：已经带 dex（xyz:SP500）的原样，否则拼上 dex。带了别的 dex 的为 None（记一次日志）：
    行情源只认 sources.night.dex 上的合约，别的 dex 永远取不到数据，不如不列。"""
    if ":" not in name:
        return f"{dex}:{name}"
    if name.split(":", 1)[0].lower() != dex.lower():
        if name not in _OTHER_DEX_WARNED:
            _OTHER_DEX_WARNED.add(name)
            log.warning("周末合约 %s 不在 sources.night.dex（%s）上，取不到数据，不采", name, dex)
        return None
    return name


_OTHER_DEX_WARNED: set[str] = set()


def indicator_proxy(symbol: str | None, setting: str | None, dex: str) -> str | None:
    """一个宏观变量代码的周末合约（库里的代码）；没有为 None。setting 是 MacroIndicator.weekend_proxy。"""
    if not symbol or not setting:
        return None
    if setting == "auto":
        name = WEEKEND_PROXIES.get(symbol.upper())
        return contract_code(name, dex) if name else None
    return contract_code(setting, dex)


def holding_proxy(settings: "Settings", symbol: str) -> str | None:
    """持仓的周末合约：bars.weekend.aliases > sources.night.aliases > 美股用同名、海外用它只盯盘的 ADR 的合约（000660.KS → SKHY）。
    合约是不是真的上架了这里不查（采集时按合约列表过滤，没上架的没有数据）。"""
    dex = settings.sources.night.dex
    for aliases in (settings.bars.weekend.aliases, settings.sources.night.aliases):
        hit = next((v for k, v in aliases.items() if k.upper() == symbol.upper()), None)
        if hit:
            return contract_code(hit, dex)
    if is_us_symbol(symbol):
        return contract_code(symbol.upper(), dex)
    adr = settings.universe.adr_of(symbol)
    if adr is not None:
        return holding_proxy(settings, adr.symbol) if is_us_symbol(adr.symbol) else None
    return None


def weekend_proxies(settings: "Settings") -> dict[str, str]:
    """原代码 → 周末合约（库里的代码）：宏观变量（含生效主题的；symbol 和 off_hours_symbol 都映射）+ 持仓。
    同一个合约可以对应几个原代码（^GSPC、ES=F → xyz:SP500）。"""
    dex = settings.sources.night.dex
    out: dict[str, str] = {}
    if settings.macro.enabled:
        inds = [*settings.macro.indicators, *(i for th in settings.universe.active_themes for i in th.indicators)]
        for ind in inds:
            for sym in (ind.symbol, ind.off_hours_symbol):
                code = indicator_proxy(sym, ind.weekend_proxy, dex)
                if code and sym:
                    out.setdefault(sym, code)
    for inst in settings.universe.holdings:
        code = holding_proxy(settings, inst.symbol)
        if code:
            out.setdefault(inst.symbol, code)
    return out


def perp_codes(settings: "Settings") -> list[str]:
    """要采的合约代码（去重、排序）。bars.weekend.enabled 关着或没有夜盘行情源（Hyperliquid）时为空。"""
    if not settings.bars.weekend.enabled or settings.sources.night.provider != "hyperliquid":
        return []
    return sorted(set(weekend_proxies(settings).values()))


# ───────── 休市时段 ─────────


@dataclass(frozen=True)
class Closure:
    """一段美股休市（连续几个不是 NYSE 交易日的美东日期）。"""

    days: tuple[date, ...]
    last_close: datetime  # 休市前最后一个交易日的收盘（UTC；提前收盘日是 13:00）
    reopen: datetime  # 休市后第一个交易日的夜盘开始（前一天美东 20:00，UTC）：美股持仓的合约从这一刻起又有正股的外部价
    window: tuple[datetime, datetime]  # 采集合约的时段（UTC）：前一天 00:00 到最后一天 22:00（美东）

    @property
    def first(self) -> date:
        return self.days[0]

    @property
    def last(self) -> date:
        return self.days[-1]


def _et(day: date, t: time) -> datetime:
    return datetime.combine(day, t, tzinfo=ET).astimezone(UTC)


def _closure(calendar: "MarketCalendar", day: date) -> Closure | None:
    """day（不是交易日）所在的那一段连续休市。"""
    first = day
    while not calendar.is_session(first - timedelta(days=1)) and (day - first).days < MAX_RUN:
        first -= timedelta(days=1)
    days = [first]
    while not calendar.is_session(days[-1] + timedelta(days=1)):
        days.append(days[-1] + timedelta(days=1))
        if len(days) > MAX_RUN:
            return None
    before = calendar.previous_session(first)
    # reopen：休市后第一个交易日的夜盘从最后一个休市日的美东 20:00 起（和 market_calendar.night_window 同一口径）
    return Closure(tuple(days), before.close, _et(days[-1], time(20, 0)),
                   (_et(first - timedelta(days=1), time(0, 0)), _et(days[-1], WINDOW_END)))


def closures(calendar: "MarketCalendar", start: datetime, end: datetime) -> list[Closure]:
    """采集时段和 [start, end) 有重叠的休市（时间升序）。"""
    out: list[Closure] = []
    d = start.astimezone(ET).date() - timedelta(days=1)
    last = end.astimezone(ET).date() + timedelta(days=1)
    while d <= last:
        if calendar.is_session(d):
            d += timedelta(days=1)
            continue
        c = _closure(calendar, d)
        if c is None:  # 交易日历出问题（连着十几天都不是交易日）：跳过
            d += timedelta(days=1)
            continue
        if c.window[0] < end and c.window[1] > start:
            out.append(c)
        d = c.last + timedelta(days=1)
    return out


def closed_windows(calendar: "MarketCalendar", start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    """[start, end) 里要采合约的时段（UTC，已截到 [start, end)，时间升序）。"""
    return [(max(a, start), min(b, end)) for c in closures(calendar, start, end) for a, b in [c.window]]


def current_closure(calendar: "MarketCalendar", now: datetime) -> Closure | None:
    """now 所在的休市（上一个交易日收盘之后、休市后的夜盘开始之前）；不在休市里为 None。"""
    return next((c for c in closures(calendar, now - timedelta(days=2), now + timedelta(days=2))
                 if c.last_close <= now < c.reopen), None)


def last_closure(calendar: "MarketCalendar", now: datetime) -> Closure | None:
    """now 所在的或最近一段已经开始的休市（last_close <= now）。"""
    found = [c for c in closures(calendar, now - timedelta(days=MAX_RUN + 7), now + timedelta(days=2))
             if c.last_close <= now]
    return found[-1] if found else None


# ───────── 周末走了多少（网页宏观页、开盘前简报共用）─────────

ANCHOR_TOLERANCE = timedelta(minutes=30)  # 合约在锚点时刻往前这么久以内要有成交，才拿来做比例
STALE = timedelta(days=4)  # 原序列休市前最后一根比休市的“中点”早这么多以上：不算（那个代码早就没数据了）
MIN_GAP = timedelta(hours=2)  # 标的自己的空档短于这么久：这段休市里它其实一直在交易（感恩节的 CME、首尔……），不算周末涨跌


def pivot(closure: Closure) -> datetime:
    """这段休市里“所有市场都休市”的一刻：第一个周六（没有就周日）的美东 12:00；单独的平日休市取最后一天的 12:00。
    每个标的的锚点 = 自己在这一刻以前的最后一根、重开 = 这一刻以后的第一根——各按各的成交找“覆盖周末的那段空档”，不按美东 00:00 一刀切：
    美国休、首尔开的周五（耶稣受难日、六月节），首尔那天的盘是真实成交，锚点在首尔周五收盘。"""
    day = next((d for d in closure.days if d.weekday() == 5), None) or next((d for d in closure.days if d.weekday() == 6), None)
    return _et(day or closure.last, time(12, 0))


@dataclass(frozen=True)
class WeekendMove:
    """一个代码在一段休市里：原序列休市前最后一根真实值 × 合约从那一刻起的涨跌。"""

    symbol: str  # 原代码（^GSPC、ES=F、MU……）
    proxy: str  # 合约（xyz:SP500……）
    anchor_ts: datetime  # 原序列休市前最后一根 K 线（UTC）
    anchor: float  # 它的收盘
    perp_anchor: float  # 合约在 anchor_ts 往前 ANCHOR_TOLERANCE 以内最后一根的收盘
    perp_ts: datetime  # 合约“现在”的那一根：原序列已经重开时取重开前最后一根，否则取 now 以前最后一根
    perp_last: float
    reopen_ts: datetime | None = None  # 原序列休市后第一根真实 K 线（还没重开为 None）
    reopen: float | None = None  # 它的开盘价（没有开盘价用收盘）
    last_ts: datetime | None = None  # 重开以后原序列到 now 为止的最后一根（还没重开为 None）
    last: float | None = None  # 它的收盘

    @property
    def pct(self) -> float:
        """合约折算的周末涨跌（%）。"""
        return (self.perp_last / self.perp_anchor - 1) * 100

    @property
    def implied(self) -> float:
        """折算到原代码口径的价位。"""
        return self.anchor * self.perp_last / self.perp_anchor

    @property
    def reopen_pct(self) -> float | None:
        """原序列重开时实际跳了多少（%）；还没重开为 None。"""
        return None if self.reopen is None else (self.reopen / self.anchor - 1) * 100

    @property
    def last_pct(self) -> float | None:
        """重开以后到现在实际走了多少（较锚点，%）：长假的周一首尔已经交易了一整天时，开盘跳空不够看。"""
        return None if self.last is None else (self.last / self.anchor - 1) * 100


def _last_at(df, t: datetime, tolerance: timedelta | None = None):
    part = df[df.index <= t]
    if part.empty or (tolerance is not None and t - part.index[-1].to_pydatetime() > tolerance):
        return None
    return part.index[-1].to_pydatetime(), float(part["close"].iloc[-1])


def _skip_placeholders(df, prev: float, limit: int = 15):
    """去掉重开时开头那几根“占位”K 线：开高低收都等于休市前的价（Yahoo 的期货周日 18:09 那根就是周五收盘价、量 0）。"""
    n = 0
    while n < min(limit, len(df)):
        row = df.iloc[n]
        if not (row["high"] == row["low"] == row["close"] == prev):
            break
        n += 1
    return df.iloc[n:]


SAME_CONTRACT = 0.005  # 重叠时段两边收盘的中位比差在这以内，才当成同一个合约


def _extend_with_night(perp, night):
    """美股持仓周日 20:00 以后的夜盘（存在正股代码下的 hyperliquid）通常就是同一个合约：两边在重叠时段（周日 20:00–22:00）
    价位对得上时，把夜盘接在合约后面——“合约走了多少”就能算到周一 04:00 盘前正股开盘前一刻，和实际跳空同一时刻比。对不上（配置里
    周末和夜盘用了不同的合约）就不接。"""
    import pandas as pd

    if night is None or night.empty or perp.empty:
        return perp
    common = perp.index.intersection(night.index)
    if len(common) < 5:
        return perp
    ratio = (night.loc[common, "close"] / perp.loc[common, "close"]).median()
    if not abs(ratio - 1) <= SAME_CONTRACT:
        return perp
    tail = night[night.index > perp.index[-1]]
    return pd.concat([perp, tail]) if len(tail) else perp


def weekend_moves(store, closure: Closure, now: datetime, mapping: dict[str, str]) -> dict[str, WeekendMove]:
    """mapping（原代码 → 合约，weekend_proxies 的结果或其中一部分）里每个代码在这段休市里的周末涨跌。
    锚点 = 原序列在 pivot（休市里所有市场都休的一刻）以前的最后一根（标普 16:00、期货 17:00、美股盘后 20:00、KOSPI 首尔收盘……；
    美国休、首尔开的周五，KOSPI 的锚点是首尔周五收盘），合约在那一刻往前 30 分钟内要有成交；拿不到锚点或合约数据的、
    自己的空档短于 MIN_GAP 的（这段休市里其实一直在交易）不出现。原序列已经重开（pivot 以后有标的自己的 K 线；
    不算存在正股代码下的 Hyperliquid 夜盘）时，合约取重开前最后一根，并给出重开的实际跳空和到 now 为止的最后一价。"""
    from tickersentinel.barstore import NIGHT_SOURCES

    if not mapping:
        return {}
    mid = pivot(closure)
    lo = mid - STALE
    hi = min(now, closure.window[1] + timedelta(days=STALE.days))
    # 原序列只要标的自己的成交：存在正股代码下的夜盘（hyperliquid）就是同一个合约，拿它当“实际跳空”等于拿合约和自己比——
    # 美股持仓的重开因此是周一 04:00 的盘前正股（合约这边取到周日 22:00，采集窗口的末尾，再接上同一合约的夜盘）
    originals = store.series(list(mapping), lo, hi, exclude=(*NIGHT_SOURCES, *PERP_SOURCES))
    nights = store.series(list(mapping), lo, hi, sources=NIGHT_SOURCES)
    perps = store.series(sorted(set(mapping.values())), lo, hi, sources=PERP_SOURCES)
    out: dict[str, WeekendMove] = {}
    for sym, code in mapping.items():
        orig, perp = originals.get(sym), perps.get(code)
        if orig is None or perp is None:
            continue
        before = orig[orig.index < mid]
        if before.empty:
            continue
        a_ts, a_px = before.index[-1].to_pydatetime(), float(before["close"].iloc[-1])
        pa = _last_at(perp, a_ts, ANCHOR_TOLERANCE)
        if pa is None or pa[1] <= 0:
            continue
        after = _skip_placeholders(orig[(orig.index >= mid) & (orig.index <= now)], a_px)
        r_ts = after.index[0].to_pydatetime() if len(after) else None
        if r_ts is not None and r_ts - a_ts < MIN_GAP:
            continue
        r_px = l_ts = l_px = None
        if r_ts is not None:
            row = after.iloc[0]
            r_px = float(row["open"]) if "open" in after.columns and row["open"] == row["open"] and row["open"] else float(row["close"])
            l_ts, l_px = after.index[-1].to_pydatetime(), float(after["close"].iloc[-1])
        perp = _extend_with_night(perp, nights.get(sym))
        pl = _last_at(perp[perp.index < r_ts] if r_ts is not None else perp, now)
        if pl is None or pl[0] <= pa[0]:
            continue
        out[sym] = WeekendMove(sym, code, a_ts, a_px, pa[1], pl[0], pl[1], r_ts, r_px, l_ts, l_px)
    return out


# ───────── 平常一天的波动（网页宏观页的“谁动了”、开盘前简报的“几倍日常波动”共用）─────────

SIGMA_N = 20  # 用休市前最近这么多个日收益
SIGMA_MIN_N = 8  # 少于这么多个算不出（新加的代码）
SIGMA_LOOKBACK = timedelta(days=40)  # 往回读多久的分钟线（约 25 个交易日）


def local_tz(symbol: str):
    """按哪个时区的日期切“一天”：海外交易所的代码（.KS、^KS11……）用当地时区，其余（美股、期货、汇率、币）用美东。
    KOSPI 的交易时段（首尔 09:00–15:30）跨美东的午夜，按美东日期切会把一天切成两半。"""
    from tickersentinel.config import INDEX_EXCHANGES, exchange_of
    from tickersentinel.market_calendar import exchange_calendar

    code = exchange_of(symbol) or INDEX_EXCHANGES.get(symbol.upper())
    if not code or code == "XNYS":
        return ET
    try:
        return exchange_calendar(code).tz
    except Exception:  # 交易日历没有这个交易所：按美东
        return ET


def day_shift(symbol: str) -> timedelta:
    """切“一天”之前先把时间往后挪多少：期货（=F）、外汇（=X）的一个交易日是美东 17:00 / 18:00 到次日 17:00，
    挪 7 小时后周日晚上开出来的那一截归到周一，不会每周多出一个只有几小时的“周日”。"""
    return timedelta(hours=7) if symbol.upper().endswith(("=F", "=X")) else timedelta(0)


def daily_sigma(close, kind: str = "price", *, tz=ET, shift: timedelta = timedelta(0), n: int = SIGMA_N,
                min_n: int = SIGMA_MIN_N) -> float | None:
    """平常一天的波动（%；收益率是 bp）：按 tz 的日期（先挪 shift）取每天最后一根，相邻两天的对数收益（收益率用差）最近 n 个的标准差。
    只用真实数据（调用方传标的自己的成交，不含合约、不含存在正股代码下的夜盘合约）；头一天多半不完整，去掉；不到 min_n 个时 None。"""
    import numpy as np

    if close is None or close.empty:
        return None
    local = (close.index + shift).tz_convert(tz)
    daily = close.groupby(local.date).last().iloc[1:]
    v = daily.to_numpy(dtype=float)
    if len(v) < 2:
        return None
    with np.errstate(divide="ignore", invalid="ignore"):
        d = np.diff(v) * 100 if kind == "yield" else np.diff(np.log(v)) * 100
    d = d[np.isfinite(d)][-n:]
    if len(d) < min_n:
        return None
    sd = float(np.std(d, ddof=1))
    return sd if sd > 0 else None


def sigmas(store, symbols, closure: Closure, kinds: dict[str, str] | None = None) -> dict[str, float]:
    """每个代码休市前的 daily_sigma（读分钟线库，只用标的自己的成交）；算不出的不出现。"""
    from tickersentinel.barstore import NIGHT_SOURCES

    syms = list(dict.fromkeys(symbols))
    if not syms:
        return {}
    mid = pivot(closure)
    data = store.series(syms, mid - SIGMA_LOOKBACK, mid - timedelta(seconds=1), exclude=(*NIGHT_SOURCES, *PERP_SOURCES))
    out: dict[str, float] = {}
    for sym, df in data.items():
        sd = daily_sigma(df["close"].dropna(), (kinds or {}).get(sym, "price"), tz=local_tz(sym), shift=day_shift(sym))
        if sd:
            out[sym] = sd
    return out


__all__ = ["WEEKEND_PROXIES", "PERP_SOURCE", "PERP_COARSE_SOURCE", "PERP_SOURCES", "Closure", "contract_code",
           "indicator_proxy", "holding_proxy", "weekend_proxies", "perp_codes", "closures", "closed_windows",
           "current_closure", "last_closure", "pivot", "WeekendMove", "weekend_moves", "daily_sigma", "day_shift", "sigmas",
           "local_tz"]
