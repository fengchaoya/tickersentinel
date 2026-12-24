"""同业等权篮子：主题的 benchmark 写成 basket 时，用这个主题里美股同业的等权组合做板块基准。

为什么需要：现成的 ETF 不一定贴合。2026-10-23 实测 LITE 对 SOXX 的 R² 只有 0.40，对 5 只光模块同业的等权篮子 0.71；
SKHY 对 SOXX 0.60、对存储同业篮子 0.70。

口径（让分钟线和日线的“较昨收”一致，β 估计与全天累计规则可以直接复用 ETF 的那一套）：
- 分钟线：每根 K 线 = 100 × 成分“现价 / 该交易日的昨收”的平均（同一交易日内前向填充，某成分还没成交时不计入）。
  于是篮子在每个交易日的昨收都是 100，“篮子较昨收” = 成分较昨收的平均。
  K 线属于哪个交易日：交易所当地日期；美股夜盘 [D 日 20:00, D′ 04:00) 整段属于 D′（参照 D 日收盘，和钟的切法一致，
  roll = 20:00）——按美东自然日划分时，午夜前的 K 线除的是 D−1 的收盘，篮子在 00:00 凭空跳一下（2026-11-21 审查 rules-3）。
- 日线：成分日收益的等权平均连乘（每天再平衡），再缩放到“anchor 那天之前的最后一个收盘 = 100”，
  与分钟线的口径对齐；不给 anchor 时缩放到最后一行 = 100（只用来算涨跌和 β 时，缩放不影响结果）。
"""

from __future__ import annotations

from datetime import date, time

import numpy as np
import pandas as pd

from tickersentinel.timeutil import ET


def _daily_close(df: pd.DataFrame | None) -> pd.Series | None:
    if df is None or df.empty:
        return None
    col = "adj_close" if "adj_close" in df.columns else "close"
    c = df[col].dropna().astype(float)
    return c[c > 0] if not c.empty else None


def basket_daily(daily: dict[str, pd.DataFrame], members: list[str], *, anchor: date | None = None) -> pd.DataFrame | None:
    """成分日线 → 篮子日线（close 与 adj_close 相同）。"""
    closes = {m: c for m in members if (c := _daily_close(daily.get(m))) is not None}
    if not closes:
        return None
    frame = pd.DataFrame(closes).sort_index()
    rets = frame.pct_change(fill_method=None)
    mean = rets.mean(axis=1, skipna=True).fillna(0.0)
    level = (1.0 + mean).cumprod()
    if anchor is not None:
        before = level[level.index < pd.Timestamp(anchor)]
        base = float(before.iloc[-1]) if len(before) else float(level.iloc[0])
    else:
        base = float(level.iloc[-1])
    level = 100.0 * level / base
    return pd.DataFrame({"close": level, "adj_close": level})


def _prev_closes(daily_close: pd.Series, days: np.ndarray) -> np.ndarray:
    """每个交易日（美东日期）之前的最后一个日线收盘。"""
    idx = daily_close.index.values.astype("datetime64[ns]")
    pos = np.searchsorted(idx, days.astype("datetime64[ns]"), side="left") - 1
    vals = daily_close.to_numpy(dtype=float)
    out = np.full(len(days), np.nan)
    ok = pos >= 0
    out[ok] = vals[pos[ok]]
    return out


def trade_days(index: pd.DatetimeIndex, tz=ET, roll: time | None = None) -> np.ndarray:
    """每根 K 线属于哪个交易日（datetime64[D]）：tz 当地日期；roll 给了时，当地 roll 以后的算下一天
    （美股：20:00 以后是下一个交易日的夜盘，detect/clock.POST_CLOSE）。"""
    local = index.tz_convert(tz).tz_localize(None)  # 按当地钟面时间算（夏令时切换那天不差一小时）
    if roll is not None:
        local = local + (pd.Timedelta(days=1) - pd.Timedelta(hours=roll.hour, minutes=roll.minute))
    return np.array(local.date, dtype="datetime64[D]")


def basket_intraday(intraday: dict[str, pd.DataFrame], daily: dict[str, pd.DataFrame], members: list[str], *,
                    tz=ET, roll: time | None = None) -> pd.DataFrame | None:
    """成分分钟线 + 日线（用来取每个交易日的昨收）→ 篮子分钟线（close，volume 记 0：篮子没有成交量画像）。
    tz：按哪个时区的日期划分交易日——美股用美东；海外篮子用交易所当地时区（首尔的交易时段跨过美东午夜，按美东日期会被劈成两天）。
    roll：当地这个时刻以后的 K 线算下一个交易日的（美股夜盘，见 trade_days）。
    给了 roll 时（美股），每个交易日开头（夜盘 20:00）还没成交的成分用它换日前最后一笔价格 ÷ 这一天的昨收补一个起点：夜里成分稀疏，
    不补的话篮子只平均已经成交的几只，冷门成分第一笔成交那一分钟篮子会跳一下（2026-12-23：Hyperliquid 的占位 K 线不再入库以后才露出来，
    以前占位行从 20:00 起就让每个成分都在）。只补紧挨着的上一个交易日的价，停牌好几天的不补。"""
    rel: dict[str, pd.Series] = {}
    raw: dict[str, tuple[pd.Series, pd.Series]] = {}
    for m in members:
        df, d = intraday.get(m), daily.get(m)
        if df is None or df.empty or d is None or d.empty or "close" not in d:
            continue
        c = df["close"].dropna().astype(float)
        c = c[np.isfinite(c) & (c > 0)]  # 0 价 / 负价的 K 线当作没有（审查 rules-5，和 session_frame 同一口径）：
        if c.empty:                       # 否则那一分钟这个成分的比值是 0，两只的篮子凭空跌 50%
            continue
        dc = d["close"].dropna().astype(float)
        pc = _prev_closes(dc[dc > 0], trade_days(c.index, tz, roll))
        rel[m] = pd.Series(c.to_numpy() / pc, index=c.index)
        raw[m] = (c, dc[dc > 0])
    if not rel:
        return None
    frame = pd.DataFrame(rel).sort_index()
    day_key = pd.Index(trade_days(frame.index, tz, roll))
    if roll is not None:
        _seed_day_starts(frame, day_key, raw, tz, roll)
    frame = frame.groupby(day_key).ffill()  # 只在同一交易日内前向填充：不能把昨天的比值带进今天的盘前
    level = 100.0 * frame.mean(axis=1, skipna=True)
    level = level.dropna()
    return pd.DataFrame({"close": level, "volume": 0.0}, index=level.index)


def _seed_day_starts(frame: pd.DataFrame, day_key: pd.Index, raw: dict[str, tuple[pd.Series, pd.Series]], tz, roll: time) -> None:
    """basket_intraday 的换日起点（原地改 frame）：每个交易日第一行里还没有值的成分，用上一个交易日它最后一笔价格 ÷ 这一天的昨收。"""
    starts = pd.Series(frame.index, index=day_key).groupby(level=0).first()  # 交易日 → 这一天篮子的第一行
    days = list(starts.index)
    for i, day in enumerate(days[1:], start=1):
        ts, prev_day = starts.iloc[i], days[i - 1]
        for m, (c, dc) in raw.items():
            if not np.isnan(frame.at[ts, m]):
                continue
            before = c[c.index < ts]
            if before.empty or trade_days(before.index[-1:], tz, roll)[0] != prev_day:
                continue
            pc = _prev_closes(dc, np.array([day], dtype="datetime64[D]"))[0]
            if np.isfinite(pc) and pc > 0:
                frame.at[ts, m] = float(before.iloc[-1]) / pc


def add_baskets(baskets: dict[str, list[str]], *, intraday: dict[str, pd.DataFrame] | None = None,
                daily: dict[str, pd.DataFrame] | None = None, anchor: date | None = None,
                tz=ET, roll: time | None = None) -> tuple[dict[str, pd.DataFrame], dict[str, pd.DataFrame]]:
    """把篮子（伪代码 basket:<主题>）加进分钟线 / 日线字典，返回新的字典（不改调用方的）。
    日线每次按 anchor 重算（回放里每一段的 anchor 不同）；分钟线要用成分的日线取昨收，已经有的不重算
    （口径与 anchor 无关，回放时整段分钟线只算一次）。"""
    intra = dict(intraday or {})
    day = dict(daily or {})
    for code, members in baskets.items():
        b = basket_daily(day, members, anchor=anchor)
        if b is not None:
            day[code] = b
        if intraday is not None and code not in intra:
            m = basket_intraday(intra, day, members, tz=tz, roll=roll)
            if m is not None:
                intra[code] = m
    return intra, day
