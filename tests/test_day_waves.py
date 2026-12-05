"""全天累计按“一波”建模（2026-11-21 审查 rules-2 / rules-4）：
- 起点按价位认：两份数据给出的高点时刻不同、来回切换时，同一档不重推；
- ABSORB 看推送以后有没有收复：早上一次已经涨回去的急跌，不吞掉下午一路跌下去的全天档位；
- 重启等价：任意一分钟新建 AlertGate、从库里恢复，之后的推送和不重启时一样。"""

from datetime import timedelta

import numpy as np
import pandas as pd
import pytest

from tickersentinel.config import PriceRules
from tickersentinel.detect.baseline import Baseline, SessionContext, session_frame
from tickersentinel.detect.cooldown import AlertGate
from tickersentinel.detect.price import PriceAnomalyDetector
from tickersentinel.models import Alert, Trigger
from tickersentinel.storage import Storage

from conftest import TARGET_DAY, at, utc

KEY = TARGET_DAY.isoformat()


def shaped_day(session, knots: list[tuple[int, float]], *, sigma: float = 0.0002, seed: int = 11) -> pd.DataFrame:
    """按几个 (第几分钟, 较昨收 %) 拐点线性插值出一天的分钟线（昨收 = 100），加一点噪声。"""
    n = session.minutes
    xs, ys = zip(*knots)
    pct = np.interp(np.arange(n), xs, ys)
    rng = np.random.default_rng(seed)
    px = 100.0 * (1 + pct / 100) * np.exp(rng.normal(0, sigma, n))
    return pd.DataFrame({"close": px, "volume": 1000.0}, index=pd.date_range(session.open, periods=n, freq="1min"))


def replay(session, bars, *, restart_at: int | None = None, tmp_path=None):
    """逐分钟检测 + 冷却；restart_at：在这一分钟“重启”（新建 AlertGate，从库里恢复已推的）。返回推送列表。"""
    cfg = PriceRules()
    ctx = SessionContext(session=session, prev_close={"MU": 100.0},
                         baselines={"MU": Baseline("MU", 1.0, True, 0.0007, None, None, 300)})
    det, gate = PriceAnomalyDetector(cfg), AlertGate(cfg)
    storage = Storage(str(tmp_path / f"r{restart_at}.sqlite3")) if tmp_path is not None else None
    frames = {"MU": session_frame(bars, session)}
    fired: list[Alert] = []
    for k in range(1, session.minutes + 1):
        if restart_at is not None and k == restart_at:
            gate = AlertGate(cfg)
            gate.restore(storage.alerts_for_day(KEY), KEY)
        for cand in det.evaluate(ctx, frames, as_of=at(session, k)):
            if (a := gate.filter(cand, KEY)) is not None:
                gate.commit(a, KEY)
                if storage is not None:
                    storage.record_alert(a, KEY)
                fired.append(a)
    return fired


def signature(alerts):
    return [(a.ts, tuple((t.rule, t.direction, t.level_pct, t.window_minutes) for t in a.triggers)) for a in alerts]


# 09:38 高点 +0.5%，09:47 急跌到 -4.0%，10:37 涨回 +0.3%（没过早上的高点），之后一路慢跌到收盘 -7.3%
RECOVERED = [(0, 0.0), (8, 0.5), (17, -4.0), (67, 0.3), (389, -7.3)]
# 对照：急跌以后没有收复，在 -4% 附近磨了一天，最后到 -5%
STAYED = [(0, 0.0), (8, 0.5), (17, -4.0), (300, -4.2), (389, -5.0)]


def test_recovered_rapid_drop_does_not_absorb_the_afternoon_slide(calendar):
    s = calendar.session(TARGET_DAY)
    fired = replay(s, shaped_day(s, RECOVERED))
    rapid = [a for a in fired if a.headline.rule == "rapid" and a.direction < 0]
    assert rapid and rapid[0].ts < at(s, 30)  # 早上那次急跌照常推
    days = [t for a in fired if a.ts > at(s, 120) for t in a.triggers if t.rule == "day" and t.direction < 0]
    assert days and days[0].level_pct == 5.0  # 原来：被早上的 4.5 个点吞掉，下午一条都没有


def test_unrecovered_rapid_drop_still_absorbs(calendar):
    s = calendar.session(TARGET_DAY)
    fired = replay(s, shaped_day(s, STAYED))
    assert [a for a in fired if a.headline.rule == "rapid" and a.direction < 0]
    assert not [t for a in fired for t in a.triggers if t.rule == "day" and t.direction < 0 and t.level_pct == 5.0
                and a.ts > at(s, 30)]  # 读者已经知道跌到这附近了：5% 那一档不再单推


@pytest.mark.parametrize("shape", [RECOVERED, STAYED, [(0, 0.0), (30, -5.5), (90, 1.0), (200, 6.0), (389, -2.0)]])
@pytest.mark.parametrize("restart_at", [20, 60, 150, 300])
def test_restart_anywhere_gives_the_same_pushes(calendar, tmp_path, shape, restart_at):
    s = calendar.session(TARGET_DAY)
    bars = shaped_day(s, shape)
    base = replay(s, bars, tmp_path=tmp_path)
    again = replay(s, bars, restart_at=restart_at, tmp_path=tmp_path)
    assert signature(again) == signature(base)


def day_tr(lv, anchor_ts, anchor_pct, move):
    return Trigger("day", -1, move, level_pct=lv, anchor_ts=anchor_ts, anchor_pct=anchor_pct,
                   minutes=None if anchor_ts is None else 30)


def test_flipping_anchor_between_two_sources_fires_once():
    """主源（09:30 那根比昨收高 0.02%）和兜底源（没有这一分钟，起点是昨收）来回切换：同一档只推一次。"""
    gate = AlertGate(PriceRules())
    t0, h = utc(2026, 10, 9, 15, 0), utc(2026, 10, 9, 13, 30)
    seq = [(h, 0.02), (h, 0.02), (None, None), (None, None), (h, 0.02), (None, None), (h + timedelta(minutes=3), 0.1)]
    pushed = 0
    for i, (ts, pct) in enumerate(seq):
        a = Alert(symbol="MU", ts=t0 + timedelta(minutes=i), price=94.9, prev_close=100.0,
                  triggers=[day_tr(5.0, ts, pct, -5.1)], window_minutes=None, move_pct=-5.1,
                  benchmark_move_pct=None, beta=None, abnormal_move_pct=None, volume_ratio=None)
        if (out := gate.filter(a, KEY)) is not None:
            gate.commit(out, KEY)
            pushed += 1
    assert pushed == 1  # 原来：7 次切换推 5 条
    # 推送以后涨回去、只比原来的高点高 0.1 个点，再跌 5 个点：价格先离开再回来，是新的一波（MU 2026-11-10 的走势）
    a = Alert(symbol="MU", ts=t0 + timedelta(hours=2), price=95.0, prev_close=100.0,
              triggers=[day_tr(5.0, t0 + timedelta(hours=1), 0.12, -5.1)], window_minutes=None, move_pct=-5.1,
              benchmark_move_pct=None, beta=None, abnormal_move_pct=None, volume_ratio=None)
    assert gate.filter(a, KEY) is not None


def test_round_trip_then_second_drop_is_pushed_again(calendar):
    """+1.4% 慢跌到 -3.9%（推 5%）→ 涨回 +1.5%（只比原来的高点高 0.1 个点）→ 再慢跌到 -3.7%：第二次照样推
    （MU 2026-11-10 的走势；按价位容差认“同一个起点”时，第二次会被吞掉）。"""
    s = calendar.session(TARGET_DAY)
    fired = replay(s, shaped_day(s, [(0, 0.0), (10, 1.4), (200, -3.9), (250, 1.5), (389, -3.7)]))
    downs = [(a.ts, t) for a in fired for t in a.triggers if t.rule == "day" and t.direction < 0 and t.level_pct == 5.0]
    assert len(downs) == 2 and downs[0][0] < at(s, 210) < downs[1][0]


def test_rebound_compared_in_points_across_a_split():
    """同一个 key 的更早一段（除权日前一晚的盘后）推过急涨，价格还是拆股前的；这一段是新价格：按较参照价的点数比，
    没有收复就照样吞（审查 D-2：原来拿两种口径的价格直接相减，永远判成“已收复”）。"""
    gate = AlertGate(PriceRules())
    t0 = utc(2026, 10, 8, 21, 30)
    push = Alert(symbol="MU", ts=t0, price=714.0, prev_close=700.0,
                 triggers=[Trigger("rapid", 1, 4.5, window_minutes=60, z=6.0, anchor_ts=t0 - timedelta(minutes=20),
                                   anchor_pct=-2.5, minutes=20)],
                 window_minutes=20, move_pct=4.5, benchmark_move_pct=None, beta=None, abnormal_move_pct=None,
                 volume_ratio=None)
    gate.commit(push, KEY)
    t1 = utc(2026, 10, 9, 9, 0)  # 第二天盘前：新价格（一拆八），参照价 87.5
    path = pd.Series(87.5 * (1 + np.linspace(2.0, 2.6, 30) / 100), index=pd.date_range(t1, periods=30, freq="1min"))
    day = Alert(symbol="MU", ts=path.index[-1], price=float(path.iloc[-1]), prev_close=87.5,
                triggers=[Trigger("day", 1, 5.1, level_pct=5.0, anchor_ts=t0 - timedelta(minutes=20), anchor_pct=-2.5,
                                  minutes=None)],
                window_minutes=None, move_pct=5.1, benchmark_move_pct=None, beta=None, abnormal_move_pct=None,
                volume_ratio=None, path=path)
    assert gate.filter(day, KEY) is None  # 一直在 +2% 上方：读者已经知道，不再单推
