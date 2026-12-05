"""每段开始时估计的基线参数 —— 借用事件研究的思路：用“估计窗口”（此前若干个同类段 / 交易日）估参数，
在“事件窗口”（当前这一段）里判断收益是否异常。

- β：前 60 个交易日日收益对板块基准回归（每只股票用自己主题的基准：ETF，或同业等权篮子，见 detect/basket.py）；
- σ：前 5 个同类段（盘中就是前 5 个交易日的盘中）、会话内不重叠的 5 分钟对数收益，用 MAD 稳健估计后折算到每分钟
  （用 5 分钟而不是 1 分钟，是为了减弱买卖价跳动和稀疏成交带来的噪声；IEX 数据尤其需要）；
- 成交量画像：开盘后第 k 分钟的历史成交量中位数，用于“同时段相对成交量”。
"""

from __future__ import annotations

import logging
import math
import warnings
from dataclasses import dataclass, field
from datetime import date, datetime

import numpy as np
import pandas as pd

from tickersentinel.config import PriceRules
from tickersentinel.market_calendar import Session, session_grid

log = logging.getLogger(__name__)


@dataclass
class Baseline:
    symbol: str
    beta: float
    beta_fallback: bool  # True 表示数据不足，β 用了默认值 1.0
    sigma_1m: float | None  # 每分钟对数收益波动
    sigma_ar_1m: float | None  # 每分钟异常收益（r - β·r_m）波动
    volume_profile: np.ndarray | None
    n_obs: int  # 估计 σ 所用的 5 分钟收益样本数

    def describe(self) -> str:
        s = f"{self.sigma_1m * math.sqrt(15) * 100:.2f}%" if self.sigma_1m else "n/a"
        return f"{self.symbol}: β={self.beta:.2f}{'(默认)' if self.beta_fallback else ''}，15分钟σ≈{s}，样本 {self.n_obs}"


@dataclass
class SessionContext:
    session: Session
    baselines: dict[str, Baseline]  # 监控标的
    prev_close: dict[str, float]  # 所有相关代码（含基准、同业）的昨收
    benchmark: str | None = None  # 所有标的共用的基准（benchmarks 里没有的标的用它）
    benchmarks: dict[str, str | None] = field(default_factory=dict)  # 标的 → 自己主题的基准（可能是 basket:<主题>）
    peers: dict[str, list[str]] = field(default_factory=dict)  # 标的 → 同期对比的代码；没有的标的对比全部其他代码
    basket_daily: dict[str, pd.DataFrame] = field(default_factory=dict)  # 篮子成分的日线：检测时用来把分钟线算成篮子
    # 同一个 key（同一个参照价）里更早几段的最高 / 最低点：夜盘带上盘后的，盘前带上盘后和夜盘的，盘中再加上盘前的，
    # “全天累计”的起点才能跨段连起来（否则前一段推过的档位，下一段开头会再推一次）。代码 → Extremes
    carry: dict[str, "Extremes"] = field(default_factory=dict)
    # 参照价还是临时的代码（首尔盘后：收盘竞价的 K 线还没出来，先用 Yahoo 日线当天那一行），检测时再换成官方收盘
    provisional: set[str] = field(default_factory=set)
    # 实盘检测到目前为止看到的最后一根 K 线（jobs/monitor 的段尾补检据此判断有没有新的）
    last_bar: datetime | None = None
    # 估计时出了什么问题（日线 / 夜盘 / 某些代码的分钟线取不到、参照价退回分钟价……）：非空时 jobs/monitor 过几分钟重估
    # （限次数），并写进心跳。空表示正常
    degraded: list[str] = field(default_factory=list)
    estimated_at: datetime | None = None  # 这份上下文是什么时候估的（降级时按它算下一次重估）
    retries: int = 0  # 这一段已经重估了几次
    # 篮子成分在这一段里已经出现过的（之后某一次取数又没有它 = 这一次没取到，不是还没成交）、这一次缺成分没算的篮子
    basket_seen: set[str] = field(default_factory=set)
    basket_skipped: set[str] = field(default_factory=set)

    def benchmark_for(self, symbol: str) -> str | None:
        return self.benchmarks[symbol] if symbol in self.benchmarks else self.benchmark

    def peers_for(self, symbol: str) -> list[str] | None:
        return self.peers.get(symbol)


def session_frame(df: pd.DataFrame | None, session: Session) -> pd.DataFrame:
    """把分钟 K 线对齐到完整的交易时段网格：close 前向填充到最后一根真实 K 线为止，之后为 NaN；
    volume 缺失记 0；real 标出哪些分钟有真实 K 线（前向填充出来的是 False）。attrs["n_obs"] = 已有数据的分钟数。
    close ≤ 0 或不是有限数的 K 线当作没有（Yahoo 偶尔给 0 价：落在最新一根时 log 会抛异常，夹在中间会成为“日内低点”）。

    real 的用处（2026-11-21，审查 rules-1 / rules-6）：前向填充以后，“这一分钟有没有成交”的信息就没了——
    despike 的中位数会把错价和它补出来的副本算成两根，σ 的 5 分钟收益里混进大量补出来的 0。"""
    grid = session_grid(session)
    out = pd.DataFrame({"close": np.nan, "volume": np.nan, "real": False}, index=grid)
    out.attrs["n_obs"] = 0
    if df is None or df.empty:
        return out
    sub = df[(df.index >= session.open) & (df.index < session.close)]
    if not sub.empty:
        c = sub["close"].astype(float)
        sub = sub[np.isfinite(c) & (c > 0)]
    if sub.empty:
        return out
    idx = sub.index.floor("min")
    sub = sub.set_axis(idx)
    sub = sub[~sub.index.duplicated(keep="last")]
    n = int(grid.get_indexer([sub.index[-1]])[0]) + 1
    raw = sub["close"].astype(float).reindex(grid)
    real = raw.notna()
    close = raw.ffill()
    vol = sub["volume"].astype(float).reindex(grid).fillna(0.0) if "volume" in sub else pd.Series(0.0, index=grid)
    close.iloc[n:] = np.nan
    vol.iloc[n:] = np.nan
    out = pd.DataFrame({"close": close, "volume": vol, "real": real}, index=grid)
    out.attrs["n_obs"] = n
    if session.break_offsets is not None:
        out.attrs["break"] = session.break_offsets
    return out


def real_mask(v: pd.DataFrame) -> np.ndarray:
    """哪些行是真实 K 线（session_frame 的 real 列）；没有这一列时（调用方自己拼的表）把有价格的都当真实的。"""
    if "real" in v.columns:
        return v["real"].to_numpy(dtype=bool)
    return v["close"].notna().to_numpy()


THIN_SEGMENTS = ("pre", "post", "night")  # 成交稀疏、零星错价多的时段（夜盘是合约，偶尔有强平造成的插针）


def despike(v: pd.DataFrame, n: int = 3) -> pd.DataFrame:
    """盘前盘后用最近 n 根真实 K 线收盘价的中位数代替最新价：一笔错价（实测：收盘集合竞价的成交 17:21 才补报，
    分钟线上凭空出现 -2% 再弹回）过不了中位数，真实的移动只晚 1–2 笔成交。盘前盘后 yfinance 的成交量都是 0，
    没法按成交量过滤。
    只在真实 K 线上取中位数、再前向填充回网格：在补齐的网格上取的话，错价后面隔一分钟没成交，
    [错价, 错价（补的）, 正常] 的中位数就是错价（2026-11-21 审查 rules-1）。"""
    if v.empty:
        return v
    out = v.copy()
    real = v["close"][real_mask(v)]
    if real.empty:
        return out
    # 段开头真实成交还不到 n 笔时，用第一笔补足 n 个样本：只有两笔时中位数是两笔的平均，第 2 笔是错价就会漏过一半
    # （审查 D-1：盘后 16:00 一笔 100、16:08 一笔错价 96，原来推出 -2 / +2 一对假警报）。第一笔照旧直接信（和以前一样）
    pad = pd.concat([pd.Series(real.iloc[0], index=real.index[:1].repeat(n - 1)), real])
    med = pad.rolling(n, min_periods=1).median().iloc[n - 1:]
    med.index = real.index
    out["close"] = med.reindex(v.index).ffill()
    return out


@dataclass(frozen=True)
class Extremes:
    """一段（或几段）里的最高 / 最低价、第一次出现的时间、在哪一段（Segment.kind）。"""

    hi: float
    hi_ts: datetime
    lo: float
    lo_ts: datetime
    hi_kind: str = ""
    lo_kind: str = ""

    def then(self, later: "Extremes | None") -> "Extremes":
        """接上后面一段：更高（更低）才换，一样高时留更早的（起点不来回换）。"""
        if later is None:
            return self
        hi = (later.hi, later.hi_ts, later.hi_kind) if later.hi > self.hi else (self.hi, self.hi_ts, self.hi_kind)
        lo = (later.lo, later.lo_ts, later.lo_kind) if later.lo < self.lo else (self.lo, self.lo_ts, self.lo_kind)
        return Extremes(hi[0], hi[1], lo[0], lo[1], hi[2], lo[2])


MAX_CARRY_LOG = 0.5  # 带过来的高低点离参照价超过 e^0.5 ≈ 1.65 倍（涨 65% / 跌 39%）：当成拆股或坏数据，不带


def split_ratio(daily: pd.DataFrame | None, day: date) -> float | None:
    """day 是不是这只股票的除权日：yfinance 日线的 splits 列（actions=True）那一天的比例（3.0 = 一拆三）；不是或不知道：None。"""
    if daily is None or daily.empty:
        return None
    v = None
    if "splits" in daily.columns:
        try:
            v = daily["splits"].get(pd.Timestamp(day))
        except (KeyError, TypeError):
            v = None
    if not v or v == 1.0:  # 除权日那一行收盘为空、被丢掉了：拆股记在 attrs 里（prices_yfinance.split_by_symbol）
        v = dict(daily.attrs.get("splits") or {}).get(day, v)
    if v is None:
        return None
    if v is None or not np.isfinite(v) or v <= 0 or v == 1.0:
        return None
    return float(v)


def _fit_scale(e: Extremes, ref: float, ratio: float | None) -> Extremes | None:
    """一段的高低点和这一段的参照价对不上口径时：是拆股（ratio）就逐个换算（÷ ratio 以后更接近参照价的才换）；
    换算以后（或不知道拆股）还离参照价超过 MAX_CARRY_LOG：返回 None，不带这一段。"""
    def fit(v: float) -> float:
        if ratio and abs(math.log(v / ratio / ref)) < abs(math.log(v / ref)):
            return v / ratio
        return v

    hi, lo = fit(e.hi), fit(e.lo)
    if hi < lo:
        hi, lo = lo, hi
    if abs(math.log(hi / ref)) > MAX_CARRY_LOG or abs(math.log(lo / ref)) > MAX_CARRY_LOG:
        return None
    return Extremes(hi, e.hi_ts, lo, e.lo_ts, e.hi_kind, e.lo_kind)


def carry_extremes(intraday: dict[str, pd.DataFrame], symbols: list[str], segments: list[Session], *,
                   refs: dict[str, float] | None = None, splits: dict[str, float] | None = None) -> dict[str, Extremes]:
    """几段（时间升序）合起来的最高 / 最低点：夜盘、盘前、盘中要带上同一个参照价的更早几段。
    refs（这一段的参照价）给了时，每段先对一下口径（_fit_scale）：除权日（splits）前一晚的夜盘、前一天的盘后还是旧价格，
    参照价已经是换算过的新价格（Yahoo 日线、Alpaca adjustment=split），直接带过来会把一拆三算成“全天跌 67%”（2026-11-07 审查发现）。"""
    out: dict[str, Extremes] = {}
    for seg in segments:
        for sym, e in day_extremes(intraday, symbols, seg).items():
            ref = (refs or {}).get(sym)
            if ref and ref > 0 and e.hi > 0 and e.lo > 0:
                fitted = _fit_scale(e, ref, (splits or {}).get(sym))
                if fitted is None:
                    log.warning("%s：%s 段的高低点 %.4g / %.4g 和参照价 %.4g 差得太多（拆股或坏数据），不带进这一段",
                                sym, getattr(seg, "kind", ""), e.hi, e.lo, ref)
                    continue
                e = fitted
            out[sym] = out[sym].then(e) if sym in out else e
    return out


def day_extremes(intraday: dict[str, pd.DataFrame], symbols: list[str], seg: Session) -> dict[str, Extremes]:
    """各代码在 seg 时段里的最高 / 最低价和第一次出现的时间。算法和检测时完全一样（session_frame 网格、
    稀疏时段取 3 根中位数、第一次出现的极值），这样下一段的起点和这一段推送时的起点是同一个，推过的档位不会重推。"""
    out = {}
    for sym in symbols:
        f = session_frame(intraday.get(sym), seg)
        n = f.attrs.get("n_obs", 0)
        if n == 0:
            continue
        v = f.iloc[:n]
        if getattr(seg, "kind", "") in THIN_SEGMENTS:
            v = despike(v)
        c = v["close"].to_numpy(dtype=float)
        if not np.isfinite(c).any():
            continue
        hi, lo = float(np.nanmax(c)), float(np.nanmin(c))
        j_hi, j_lo = int(np.flatnonzero(c == hi)[0]), int(np.flatnonzero(c == lo)[0])
        kind = getattr(seg, "kind", "")
        out[sym] = Extremes(hi, v.index[j_hi].to_pydatetime(), lo, v.index[j_lo].to_pydatetime(), kind, kind)
    return out


def robust_std(x: np.ndarray) -> float | None:
    x = np.asarray(x, dtype=float)
    x = x[np.isfinite(x)]
    if len(x) < 30:
        return None
    mad = float(np.median(np.abs(x - np.median(x))))
    s = 1.4826 * mad
    if s <= 0:
        s = float(np.std(x))
    return s if s > 0 else None


def five_min_returns(frame: pd.DataFrame) -> pd.Series:
    """会话内、不重叠的 5 分钟对数收益（不跨隔夜，也不跨午休：午休前后的价差不是 5 分钟的波动，
    午休里前向填充的 0 收益也会把 σ 压低）。
    这 5 分钟里一根真实 K 线都没有的不算：前向填充出来的 0 收益在稀疏时段（盘前盘后）能占三到五成，
    MAD 会因此低估好几倍、过半时又突然跳回标准差（2026-11-21 审查 rules-6）。"""
    n = frame.attrs.get("n_obs", 0)
    parts = [(0, n)]
    if "break" in frame.attrs:
        b0, b1 = frame.attrs["break"]
        parts = [(0, min(n, b0)), (b1, n)]
    real = real_mask(frame)
    close = frame["close"].to_numpy(dtype=float)
    out = []
    for lo, hi in parts:
        if hi - lo < 2:
            continue
        pos = np.arange(lo, hi, 5)
        if len(pos) < 2:
            continue
        a, b = close[pos[:-1]], close[pos[1:]]
        traded = np.array([real[i + 1:j + 1].any() for i, j in zip(pos[:-1], pos[1:])])
        ok = traded & np.isfinite(a) & np.isfinite(b) & (a > 0) & (b > 0)
        out.append(pd.Series(np.log(b[ok] / a[ok]), index=frame.index[pos[1:]][ok]))
    return pd.concat(out) if out else pd.Series(dtype=float)


def volume_profile(frames: list[pd.DataFrame]) -> np.ndarray | None:
    rows = []
    for f in frames:
        n = f.attrs.get("n_obs", 0)
        if n > 0:
            rows.append(f["volume"].to_numpy(dtype=float)[:n])
    if not rows:
        return None
    width = max(len(r) for r in rows)
    mat = np.full((len(rows), width), np.nan)
    for i, r in enumerate(rows):
        mat[i, : len(r)] = r
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)  # 某些分钟全为 NaN 时 nanmedian 会告警
        return np.nanmedian(mat, axis=0)


def estimate_beta(stock: pd.DataFrame | None, bench: pd.DataFrame | None, *, before: date, lookback: int) -> tuple[float, bool]:
    if stock is None or bench is None or stock.empty or bench.empty:
        return 1.0, True
    col = "adj_close" if "adj_close" in stock.columns and "adj_close" in bench.columns else "close"
    df = pd.concat({"s": stock[col], "b": bench[col]}, axis=1, join="inner").dropna()
    df = df[df.index < pd.Timestamp(before)]
    df = df[(df > 0).all(axis=1)]
    r = np.log(df).diff().dropna().tail(lookback)
    if len(r) < 20:
        return 1.0, True
    var = float(r["b"].var())
    if not np.isfinite(var) or var <= 0:
        return 1.0, True
    beta = float(r["s"].cov(r["b"]) / var)
    if not np.isfinite(beta):
        return 1.0, True
    return float(np.clip(beta, 0.0, 3.0)), False


def prev_close_from_daily(df: pd.DataFrame | None, day: date) -> float | None:
    if df is None or df.empty or "close" not in df.columns:
        return None
    c = df["close"].dropna()
    c = c[c.index < pd.Timestamp(day)]
    return float(c.iloc[-1]) if len(c) else None


def build_session_context(
    *,
    session: Session,
    prior_sessions: list[Session],
    intraday: dict[str, pd.DataFrame],
    daily: dict[str, pd.DataFrame],
    watchlist: list[str],
    benchmark: str | None = None,
    others: list[str],
    cfg: PriceRules,
    prev_close: dict[str, float] | None = None,
    benchmarks: dict[str, str | None] | None = None,
    peers: dict[str, list[str]] | None = None,
) -> SessionContext:
    """prev_close：参照价（全天累计的“较昨收”）。不给时按日线取 session.day 之前的最后一个收盘；
    盘后段、期货段等参照价不是“昨收”的，由调用方算好传进来。
    benchmark：所有标的共用的基准；benchmarks：按标的的基准（主题不同的持仓用不同的基准），优先于 benchmark。
    基准可以为空（期货、海外股票不做板块拆分）。peers：按标的的同期对比代码。"""
    bmap = dict(benchmarks or {})
    used = [bmap.get(w, benchmark) for w in watchlist]
    symbols = list(dict.fromkeys(s for s in [*watchlist, benchmark, *used, *others] if s))
    given = prev_close or {}
    prior = {sym: [session_frame(intraday.get(sym), s) for s in prior_sessions] for sym in symbols}

    refs: dict[str, float] = {}
    for sym in symbols:
        if sym in given:
            refs[sym] = given[sym]
            continue
        if prev_close is not None:  # 调用方负责参照价：没给的就是没有（不能退回“日线昨收”，口径会错）
            continue
        pc = prev_close_from_daily(daily.get(sym), session.day)
        if pc is None and prior[sym]:
            last = prior[sym][-1]
            n = last.attrs.get("n_obs", 0)
            if n:
                pc = float(last["close"].iloc[n - 1])
        if pc:
            refs[sym] = pc

    baselines: dict[str, Baseline] = {}
    for sym in watchlist:
        bench = bmap.get(sym, benchmark)
        bench_frames = (prior.get(bench) if bench else None) or []
        if bench:
            beta, fallback = estimate_beta(daily.get(sym), daily.get(bench), before=session.day,
                                           lookback=cfg.beta_lookback_days)
        else:
            beta, fallback = 1.0, True
        rets, ars = [], []
        for i, f in enumerate(prior[sym]):
            rs = five_min_returns(f)
            rets.append(rs)
            if i < len(bench_frames):
                rb = five_min_returns(bench_frames[i])
                j = pd.concat({"s": rs, "b": rb}, axis=1, join="inner").dropna()
                ars.append(j["s"] - beta * j["b"])
        r = pd.concat(rets) if rets else pd.Series(dtype=float)
        ar = pd.concat(ars) if ars else pd.Series(dtype=float)
        s5 = robust_std(r.to_numpy()) if len(r) >= cfg.min_sigma_obs else None
        sa5 = robust_std(ar.to_numpy()) if len(ar) >= cfg.min_sigma_obs else None
        base = Baseline(
            symbol=sym,
            beta=beta,
            beta_fallback=fallback,
            sigma_1m=s5 / math.sqrt(5) if s5 else None,
            sigma_ar_1m=sa5 / math.sqrt(5) if sa5 else None,
            volume_profile=volume_profile(prior[sym]),
            n_obs=len(r),
        )
        if base.sigma_1m is None:
            log.warning("%s 波动率样本不足（%d < %d），急涨急跌规则只按百分比阈值判断", sym, len(r), cfg.min_sigma_obs)
        baselines[sym] = base
    return SessionContext(session=session, baselines=baselines, prev_close=refs, benchmark=benchmark,
                          benchmarks={w: bmap.get(w, benchmark) for w in watchlist}, peers=dict(peers or {}))
