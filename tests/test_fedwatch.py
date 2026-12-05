"""fedwatch.py：FedWatch 式议息概率的纯函数。用例里的数字都是手算的（或 2026-11-06 收盘的真实 ZQ 报价，原型脚本算过一遍）。"""

from __future__ import annotations

from datetime import date, datetime

import pytest

from tickersentinel import fedwatch as fw
from tickersentinel.timeutil import UTC

# 2026-11-06 收盘的 ZQ 报价（Yahoo 日线），换成隐含均值 = 100 − 价格
PRICES_1106 = {(2026, 11): 96.1225, (2026, 12): 95.985, (2027, 1): 95.925, (2027, 2): 95.88, (2027, 3): 95.835,
               (2027, 4): 95.78, (2027, 5): 95.745, (2027, 6): 95.70, (2027, 7): 95.68, (2027, 8): 95.67}
RATES_1106 = {ym: fw.implied_rate(p) for ym, p in PRICES_1106.items()}
MEETINGS = [fw.Meeting(date(2026, 9, 16)), fw.Meeting(date(2026, 10, 28)), fw.Meeting(date(2026, 12, 9)),
            fw.Meeting(date(2027, 1, 27)), fw.Meeting(date(2027, 3, 17)), fw.Meeting(date(2027, 4, 28)),
            fw.Meeting(date(2027, 6, 9)), fw.Meeting(date(2027, 7, 28))]
NOW = datetime(2026, 11, 7, 16, tzinfo=UTC)


def test_symbols():
    assert fw.zq_symbol(2026, 12) == "ZQZ26.CBT"
    assert fw.zq_symbol(2027, 1) == "ZQF27.CBT"
    assert fw.parse_zq_symbol("ZQZ26.CBT") == (2026, 12)
    assert fw.parse_zq_symbol("ZQ=F") is None and fw.parse_zq_symbol("ZQA26.CBT") is None
    with pytest.raises(ValueError):
        fw.zq_symbol(2026, 13)


def test_meeting_weight_and_month():
    m = fw.Meeting(date(2026, 12, 9))  # 12-10 生效：12 月里旧利率 9 天
    assert m.month == (2026, 12) and m.weight == pytest.approx(9 / 31)
    end = fw.Meeting(date(2027, 3, 31))  # 月末最后一天开会：4 月 1 日生效，3 月整月旧利率、4 月整月新利率
    assert end.month == (2027, 4) and end.weight == 0
    assert (2027, 4) not in fw.changed_months([end]) and (2027, 3) not in fw.changed_months([end])


def test_decided_at_two_pm_eastern():
    m = fw.Meeting(date(2026, 12, 9))
    assert not m.decided(datetime(2026, 12, 9, 18, 59, tzinfo=UTC))  # 13:59 ET
    assert m.decided(datetime(2026, 12, 9, 19, 0, tzinfo=UTC))
    assert fw.upcoming(MEETINGS, datetime(2026, 12, 9, 19, 30, tzinfo=UTC))[0].day == date(2027, 1, 27)
    assert fw.last_decided(MEETINGS, NOW).day == date(2026, 10, 28)


def test_contract_months():
    months = fw.contract_months(MEETINGS, NOW, 4)  # 12-09、01-27、03-17、04-28 → 本月到 5 月（4 月会议的锚）
    assert months == [(2026, 11), (2026, 12), (2027, 1), (2027, 2), (2027, 3), (2027, 4), (2027, 5)]
    assert fw.contracts_needed(MEETINGS, NOW, 1) == ["ZQX26.CBT", "ZQZ26.CBT", "ZQF27.CBT"]


def test_move_probs_both_directions():
    assert fw.move_probs(19.375) == pytest.approx({0: 0.225, 25: 0.775})
    assert fw.move_probs(-30) == pytest.approx({-25: 0.8, -50: 0.2})  # 降息方向：k = ⌊−1.2⌋ = −2
    assert fw.move_probs(25) == pytest.approx({25: 1.0})
    assert fw.move_probs(0) == {0: 1.0}
    assert fw.move_probs(-5) == pytest.approx({-25: 0.2, 0: 0.8})


def test_real_quotes_hike_priced():
    """2026-11-06：市场押加息。12 月加 25bp 77.5%、1 月 20.7%、3 月 39.9%、4 月 15.0%（和原型、Kalshi 的 76.5% 对得上）。"""
    moves = fw.meeting_moves(RATES_1106, MEETINGS, NOW, effr=3.88, n=5)
    assert [m.anchor for m in moves] == ["prev", "next", "prev", "next", "prev"]
    dec, jan, mar, apr, jun = moves
    assert dec.start == pytest.approx(3.8775) and dec.end == pytest.approx(4.07125, abs=1e-6)
    assert jan.end == pytest.approx(4.12) and jan.start == pytest.approx(4.068333, abs=1e-6)
    odds = fw.fedwatch(3.75, moves)
    assert odds[0].moves == pytest.approx({0: 0.225, 25: 0.775}, abs=1e-4)
    assert odds[0].top()[0] == 25
    assert odds[1].moves[25] == pytest.approx(0.2067, abs=1e-4)
    assert odds[2].moves[25] == pytest.approx(0.3986, abs=1e-4)
    assert odds[3].moves[25] == pytest.approx(0.1500, abs=1e-4)
    assert odds[1].levels == pytest.approx({3.75: 0.1785, 4.0: 0.6613, 4.25: 0.1602}, abs=1e-4)
    assert sum(odds[4].levels.values()) == pytest.approx(1.0)
    assert odds[0].expected_lower() == pytest.approx(3.75 + 0.25 * 0.775, abs=1e-4)


def _rates_chain():
    """手算的路径：11 月 3.88；12-09 加 25（→ 4.13）；01-13 预期 +10bp（→ 4.23）；02-10 预期 −5bp（→ 4.18）；3 月 4.18。"""
    return {(2026, 11): 3.88,
            (2026, 12): (9 * 3.88 + 22 * 4.13) / 31,
            (2027, 1): (13 * 4.13 + 18 * 4.23) / 31,
            (2027, 2): (10 * 4.23 + 18 * 4.18) / 28,
            (2027, 3): 4.18}


def test_chain_when_neither_neighbour_is_clean():
    """1 月会议：上个月（12 月）、下个月（2 月）都有会议 → 沿用 12 月会议算出的 end；2 月会议用干净的 3 月做锚，降息方向。"""
    meetings = [fw.Meeting(date(2026, 12, 9)), fw.Meeting(date(2027, 1, 13)), fw.Meeting(date(2027, 2, 10))]
    now = datetime(2026, 11, 20, 15, tzinfo=UTC)
    moves = fw.meeting_moves(_rates_chain(), meetings, now, effr=3.88)
    assert [m.anchor for m in moves] == ["prev", "chain", "next"]
    assert [round(m.delta_bp, 6) for m in moves] == [25.0, 10.0, -5.0]
    odds = fw.fedwatch(3.75, moves)
    assert odds[0].moves == pytest.approx({25: 1.0})
    assert odds[1].moves == pytest.approx({0: 0.6, 25: 0.4})
    assert odds[2].moves == pytest.approx({-25: 0.2, 0: 0.8})
    assert odds[2].levels == pytest.approx({3.75: 0.12, 4.0: 0.56, 4.25: 0.32})


def test_meeting_this_month_uses_effr():
    """12 月里、会议之前：11 月合约已到期（不在 rates 里），1 月有会议 → start = 最新 EFFR。"""
    rates = {(2026, 12): (9 * 3.88 + 22 * 4.08) / 31, (2027, 1): 4.10, (2027, 2): 4.10}
    meetings = [fw.Meeting(date(2026, 12, 9)), fw.Meeting(date(2027, 1, 27))]
    moves = fw.meeting_moves(rates, meetings, datetime(2026, 12, 3, 15, tzinfo=UTC), effr=3.88)
    assert moves[0].anchor == "effr" and moves[0].delta_bp == pytest.approx(20.0)
    assert fw.fedwatch(3.75, moves)[0].moves == pytest.approx({0: 0.2, 25: 0.8})
    assert fw.meeting_moves(rates, meetings, datetime(2026, 12, 3, 15, tzinfo=UTC), effr=None)[0] is None


def test_month_end_meeting():
    """03-31 开会：4 月 1 日生效，4 月合约整月是新利率，3 月整月是旧利率（3 月仍可当锚）。"""
    rates = {(2027, 2): 4.00, (2027, 3): 4.00, (2027, 4): 4.20, (2027, 5): 4.20}
    m = fw.Meeting(date(2027, 3, 31))
    (mv,) = fw.meeting_moves(rates, [m], datetime(2027, 2, 10, tzinfo=UTC))
    assert mv.anchor == "month" and mv.start == 4.00 and mv.end == 4.20
    assert fw.move_probs(mv.delta_bp) == pytest.approx({0: 0.2, 25: 0.8})


def test_late_month_meeting_prefers_next_anchor():
    """01-29 开会（w = 29/31）：上个月锚会把 1 月报价的误差放大 15.5 倍，所以两边都干净时用下个月的锚。"""
    rates = {(2026, 12): 4.00, (2027, 1): (29 * 4.00 + 2 * 4.25) / 31, (2027, 2): 4.25}
    (mv,) = fw.meeting_moves(rates, [fw.Meeting(date(2027, 1, 29))], datetime(2026, 12, 1, 15, tzinfo=UTC))
    assert mv.anchor == "next" and mv.delta_bp == pytest.approx(25.0)


def test_missing_contract_breaks_tree():
    rates = dict(RATES_1106)
    del rates[(2027, 1)]
    moves = fw.meeting_moves(rates, MEETINGS, NOW, effr=3.88, n=3)
    assert moves[1] is None and moves[2] is not None  # 3 月会议用 2 月锚，照样算得出
    odds = fw.fedwatch(3.75, moves)
    assert [o.meeting.day for o in odds] == [date(2026, 12, 9), date(2027, 3, 17)]
    assert odds[0].levels is not None and odds[1].levels is None


def test_infer_decided_move():
    rates = _rates_chain()
    assert fw.infer_decided_move(rates, fw.Meeting(date(2026, 12, 9)), 3.88) == 25
    assert fw.infer_decided_move({(2026, 12): 3.88}, fw.Meeting(date(2026, 12, 9)), 3.88) == 0
    assert fw.infer_decided_move({}, fw.Meeting(date(2026, 12, 9)), 3.88) is None


def test_infer_decided_move_month_end_meeting_prefers_clean_next_month():
    """04-29 决议不变、4 月会前 EFFR 月均比最新一天高 0.5bp：只用 4 月合约反推会把 0.5bp 放大 w/(1−w) ≈ 29 倍、推成 +25bp。
    5 月合约干净（5 月没有会议）时直接用它当会后利率（放大 1 倍）；拿不到干净的下个月、生效月里旧利率占比又太大时宁可不推断。"""
    meetings = [fw.Meeting(date(2026, 3, 18)), fw.Meeting(date(2026, 4, 29)), fw.Meeting(date(2026, 6, 17)),
                fw.Meeting(date(2026, 7, 29))]
    apr = meetings[1]
    start = 3.63
    w = apr.weight
    rates = {(2026, 4): w * (start + 0.005) + (1 - w) * start, (2026, 5): start + 0.002, (2026, 6): start + 0.05}
    assert fw.infer_decided_move(rates, apr, start, meetings) == 0
    hiked = {**rates, (2026, 5): start + 0.248}
    assert fw.infer_decided_move(hiked, apr, start, meetings) == 25
    only_month = {(2026, 4): rates[(2026, 4)]}
    assert fw.infer_decided_move(only_month, apr, start, meetings) is None  # 放大 30 倍：不推断
    assert fw.infer_decided_move(rates, apr, start) is None  # 不知道哪些月份干净：不用下个月，生效月又放大太多
    # 6-17（w = 0.57）：7 月有会议（07-30 生效）不能当锚，退回生效月反推，放大 2.3 倍还可以接受
    jun = meetings[2]
    wj = jun.weight
    r_jun = wj * start + (1 - wj) * (start + 0.25)
    assert fw.infer_decided_move({(2026, 6): r_jun, (2026, 7): start + 0.3}, jun, start, meetings) == 25


def test_labels():
    assert fw.move_label(0) == "不变" and fw.move_label(25) == "加息 25bp" and fw.move_label(-50) == "降息 50bp"
    assert fw.level_label(3.75) == "3.75–4.00%"


def test_pct_rounds_half_up():
    assert fw.pct(0.775) == 78 and fw.pct(0.765) == 77 and fw.pct(0.7749999999) == 78 and fw.pct(0.0) == 0


def test_pcts_sum_to_100():
    assert fw.pcts({0: 0.225, 25: 0.775}) == {0: 22, 25: 78}
    assert fw.pcts({0: 0.5, 25: 0.5}) == {0: 50, 25: 50}
    assert sum(fw.pcts({-25: 0.333, 0: 0.333, 25: 0.334}).values()) == 100
