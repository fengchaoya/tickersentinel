"""现取的分钟线按拆股换算成新价格口径（2026-11-21 发现：SNDK 11-20 一拆八）。

Yahoo 的历史 1 分钟线不按拆股换算，Hyperliquid 的夜盘成交历史也不换算；日线（yfinance、Alpaca adjustment=split）和参照价却是
换算过的。拆股以后回放、灵敏度页、段开始时估计的基线、走势图里，拆股前的每一段都成了“较昨收 +690%”（10 天回放里 SNDK
多出约 150 条假异动），同业篮子里拆过股的成分还会把篮子拽歪。

判断哪些 K 线还是旧价格，和分钟线库的 BarStore.apply_split 用同一套（barstore._old_scale）：按时间切成几小时一段，每段的中位数
和前后最近的日收盘比，“原值”和“÷ 比例”哪个近就是哪种；段内换口径的那几根单独挑出来。不按时刻一刀切：除权日盘前已经是新价、
夜盘的合约在前一晚 20:00 左右就换了口径，Yahoo 记的拆股时刻却是 09:30。已经是新价格的（拆股以后才取的历史）不会再除，
所以重复调用也没关系。日线没有 splits 列（Alpaca 兜底、篮子）的不动。
"""

from __future__ import annotations

import logging
import math
from datetime import date, datetime, time, timedelta

import numpy as np
import pandas as pd

from tickersentinel.barstore import MIN_SPLIT_LOG, _old_scale
from tickersentinel.config import exchange_of, is_us_symbol
from tickersentinel.timeutil import ET, UTC

log = logging.getLogger(__name__)

PRICE_COLUMNS = ("open", "high", "low", "close", "vwap")


def split_events(daily: pd.DataFrame | None) -> list[tuple[date, float]]:
    """日线里的拆股 [(除权日, 比例)]（3.0 = 一拆三，合股小于 1），按时间升序；比例太接近 1 的不算（MIN_SPLIT_LOG）。
    来源：splits 列，加上 attrs["splits"]（yfinance 里收盘为空、被丢掉的那几行上的拆股，见 prices_yfinance.split_by_symbol）。"""
    if daily is None or daily.empty:
        return []
    found: dict[date, float] = {}
    if "splits" in daily.columns:
        for ts, r in daily["splits"].items():
            found[pd.Timestamp(ts).date()] = r
    for d, r in dict(daily.attrs.get("splits") or {}).items():
        found.setdefault(pd.Timestamp(d).date(), r)
    out = []
    for d, r in found.items():
        try:
            r = float(r)
        except (TypeError, ValueError):
            continue
        if math.isfinite(r) and r > 0 and abs(math.log(r)) >= MIN_SPLIT_LOG:
            out.append((d, r))
    return sorted(out)


def new_scale_from(symbol: str, day: date) -> int:
    """除权日 day 从哪一刻（UTC 秒）起一定是新价格：美股是除权日 04:00 盘前（实测 SOXX 11-05、SNDK 11-20 盘前起就是新价；
    之前的夜盘合约什么时候换口径不一定，交给 _old_scale 判断），海外是当地 0 点。之后的 K 线不判断：小比例（5:4）的拆股遇上
    除权日大涨，新价格会被当成旧价格再除一次（审查 S-2）。"""
    tz = UTC
    start = time(0, 0)
    if is_us_symbol(symbol) or not symbol:
        tz, start = ET, time(4, 0)
    elif (code := exchange_of(symbol)) is not None:
        try:
            from tickersentinel.market_calendar import exchange_calendar

            tz = exchange_calendar(code).tz
        except Exception:  # noqa: BLE001 - 不认识的交易所：按 UTC 0 点
            tz = UTC
    return int(datetime.combine(day, start, tzinfo=tz).timestamp())


def _seconds(idx: pd.DatetimeIndex) -> np.ndarray:
    return np.asarray((idx.tz_convert(UTC) - pd.Timestamp(0, tz=UTC)) // pd.Timedelta(seconds=1), dtype=np.int64)


def adjust_frame(df: pd.DataFrame, daily: pd.DataFrame | None, *, symbol: str = "") -> pd.DataFrame:
    """一只代码的分钟线：拆股前还按旧价格记的 K 线换成新价格（价 ÷ 比例，量 × 比例）。没有要换的原样返回。"""
    events = split_events(daily)
    if not events or df is None or df.empty or "close" not in df.columns or daily is None or "close" not in daily:
        return df
    first = df.index.min().tz_convert(UTC).date()
    events = [(d, r) for d, r in events if d >= first - timedelta(days=1)]  # 分钟线开始以前的拆股：都已经是新价格
    if not events:
        return df
    c = daily["close"].astype(float)
    refs = [(pd.Timestamp(t).date(), float(v)) for t, v in c.items() if math.isfinite(v) and v > 0]
    if not refs:
        return df
    out = df.copy()
    secs = _seconds(out.index)
    total = 0
    for day, ratio in reversed(events):  # 先换最近的一次：更早的 K 线两次拆股都要除，判断时参照价是全部换算过的
        cutoff = new_scale_from(symbol, day)
        close = out["close"].to_numpy(dtype=float)
        rows = [("m", int(t), float(v), "") for t, v in zip(secs, close) if t < cutoff and math.isfinite(v)]
        fix = {t for _, t in _old_scale(rows, refs, math.log(ratio))}
        if not fix:
            continue
        mask = np.isin(secs, np.fromiter(fix, dtype=np.int64))
        for col in PRICE_COLUMNS:
            if col in out.columns:
                out[col] = out[col].astype(float).where(~mask, out[col].astype(float) / ratio)
        if "volume" in out.columns:
            out["volume"] = out["volume"].astype(float).where(~mask, out["volume"].astype(float) * ratio)
        total += int(mask.sum())
    if total:
        log.info("%s：%d 根拆股前的分钟线按日线的拆股换算成了新价格", symbol or "分钟线", total)
    return out


def adjust_splits(intraday: dict[str, pd.DataFrame], daily: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    """一组分钟线都按各自日线的拆股换算（返回新的字典，不改调用方的）。要在算同业篮子之前做（篮子由成分算出来）。"""
    out = dict(intraday)
    for sym, df in intraday.items():
        d = daily.get(sym)
        if d is not None and split_events(d):
            out[sym] = adjust_frame(df, d, symbol=sym)
    return out
