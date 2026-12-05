"""session_frame 的“真实 K 线”标记（2026-11-21 审查 rules-1 / rules-5 / rules-6）：
despike 只在真实成交上取中位数、σ 的 5 分钟收益不算没有成交的格子、close ≤ 0 的 K 线当作没有。"""

from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from tickersentinel.config import PriceRules
from tickersentinel.detect.baseline import (
    Baseline,
    SessionContext,
    day_extremes,
    five_min_returns,
    robust_std,
    session_frame,
)
from tickersentinel.detect.clock import build_clock
from tickersentinel.detect.cooldown import AlertGate
from tickersentinel.detect.price import PriceAnomalyDetector
from tickersentinel.timeutil import ET

DAY = date(2026, 10, 9)


def post_segment(calendar):
    clock = build_clock("us", calendar, extended=True)
    return clock.segment_at(datetime(2026, 10, 9, 17, 0, tzinfo=ET))


def sparse_post(seg, *, spike_at: int, gap: int, sigma: float = 0.0006, seed: int = 3) -> pd.DataFrame:
    """盘后 913 附近的随机游走，第 spike_at 分钟一笔 896.07 的错价，错价后 gap 分钟没有成交。"""
    rng = np.random.default_rng(seed)
    px = 913.0 * np.exp(np.cumsum(rng.normal(0, sigma, seg.minutes)))
    idx = pd.date_range(seg.open, periods=seg.minutes, freq="1min")
    df = pd.DataFrame({"close": px, "volume": 0.0}, index=idx)
    df.iloc[spike_at, 0] = 896.07
    return df.drop(idx[spike_at + 1: spike_at + 1 + gap])


@pytest.mark.parametrize("gap", [0, 1, 2, 5])
def test_single_bad_print_never_alerts_even_after_a_gap(calendar, gap):
    seg = post_segment(calendar)
    bars = sparse_post(seg, spike_at=81, gap=gap)
    cfg = PriceRules()
    ctx = SessionContext(session=seg, prev_close={"MU": 913.0},
                         baselines={"MU": Baseline("MU", 1.0, True, 0.0006, None, None, 300)})
    det, gate = PriceAnomalyDetector(cfg), AlertGate(cfg)
    frames = {"MU": session_frame(bars, seg)}
    fired = []
    for k in range(1, 140):
        for cand in det.evaluate(ctx, frames, as_of=seg.open + timedelta(minutes=k)):
            if (a := gate.filter(cand, seg.key)) is not None:
                gate.commit(a, seg.key)
                fired.append(a)
    assert fired == []
    lo = day_extremes({"MU": bars}, ["MU"], seg)["MU"].lo  # 带到下一段的低点也不是错价
    assert lo > 900


def test_real_move_still_confirmed_on_second_trade(calendar):
    """真实的移动：第二笔成交就确认，不管中间隔了几分钟。"""
    seg = post_segment(calendar)
    idx = pd.date_range(seg.open, periods=20, freq="1min")
    px = [100.0] * 10 + [95.0] * 10
    bars = pd.DataFrame({"close": px, "volume": 0.0}, index=idx).drop(idx[[11, 12, 13]])  # 95 之后隔 3 分钟才有下一笔
    f = session_frame(bars, seg)
    assert f["real"].iloc[:20].tolist() == [True] * 11 + [False] * 3 + [True] * 6
    from tickersentinel.detect.baseline import despike

    v = despike(f.iloc[:14])
    assert v["close"].iloc[-1] == 100.0  # 只有一笔 95：还不信
    v = despike(f.iloc[:15])
    assert v["close"].iloc[-1] == 95.0  # 第二笔 95 出来就信


def test_sigma_ignores_minutes_without_trades(calendar):
    """稀疏时段：没有成交的 5 分钟格子不算 0 收益，σ 不因为成交稀疏而被压低。"""
    seg = build_clock("us", calendar, extended=True).segment_at(datetime(2026, 10, 9, 12, 0, tzinfo=ET))  # 390 分钟，样本够
    rng = np.random.default_rng(7)
    sigma = 0.001
    idx = pd.date_range(seg.open, periods=seg.minutes, freq="1min")
    full = pd.DataFrame({"close": 100 * np.exp(np.cumsum(rng.normal(0, sigma, seg.minutes))), "volume": 0.0}, index=idx)
    est_full = robust_std(five_min_returns(session_frame(full, seg)).to_numpy())
    # 一半的 5 分钟格子（第 5k+1 到 5k+5 分钟）里一笔成交都没有（成交稀疏的盘后）
    sparse = full[((np.arange(seg.minutes) - 1) // 5) % 2 == 0]
    r = five_min_returns(session_frame(sparse, seg))
    assert len(r) and (r != 0).all()  # 没有补出来的 0
    est_sparse = robust_std(r.to_numpy())
    assert est_full is not None and est_sparse is not None
    assert est_sparse > 0.8 * est_full  # 原来一半是 0：MAD = 0，退回标准差（只有真实值的七成）；三到五成时低估好几倍


def test_nonpositive_close_is_treated_as_missing(calendar):
    seg = post_segment(calendar)
    idx = pd.date_range(seg.open, periods=30, freq="1min")
    px = np.full(30, 100.0)
    px[10] = 0.0
    px[-1] = -1.0
    f = session_frame(pd.DataFrame({"close": px, "volume": 0.0}, index=idx), seg)
    assert f.attrs["n_obs"] == 29  # 最后一根（-1）不算
    assert not f["real"].iloc[10] and f["close"].iloc[10] == 100.0
    ctx = SessionContext(session=seg, prev_close={"MU": 100.0},
                         baselines={"MU": Baseline("MU", 1.0, True, 0.0006, None, None, 300)})
    assert PriceAnomalyDetector(PriceRules()).evaluate(ctx, {"MU": f}) == []  # 不抛 math domain error、不推 +100%
    assert day_extremes({"MU": pd.DataFrame({"close": px, "volume": 0.0}, index=idx)}, ["MU"], seg)["MU"].lo == 100.0


def test_bad_second_trade_of_a_thin_segment_is_held(calendar):
    """段开头只有一笔成交、第二笔就是错价：不能拿两笔的平均当现价（审查 D-1：原来推出 -2 / +2 一对假警报）。"""
    seg = post_segment(calendar)
    idx = pd.DatetimeIndex([seg.open, seg.open + timedelta(minutes=8),
                            *pd.date_range(seg.open + timedelta(minutes=9), periods=40, freq="1min")])
    bars = pd.DataFrame({"close": [100.0, 96.0, *([100.0] * 40)], "volume": 0.0}, index=idx)
    cfg = PriceRules()
    ctx = SessionContext(session=seg, prev_close={"MU": 100.0},
                         baselines={"MU": Baseline("MU", 1.0, True, 0.0008, None, None, 300)})
    det, gate, frames = PriceAnomalyDetector(cfg), AlertGate(cfg), {"MU": session_frame(bars, seg)}
    fired = []
    for k in range(1, 50):
        for cand in det.evaluate(ctx, frames, as_of=seg.open + timedelta(minutes=k)):
            if (a := gate.filter(cand, seg.key)) is not None:
                gate.commit(a, seg.key)
                fired.append(a)
    assert fired == []
    assert day_extremes({"MU": bars}, ["MU"], seg)["MU"].lo == 100.0
