"""市场隐含的议息概率（FedWatch 式）：用 30 天联邦基金期货（ZQ）各月合约按 CME FedWatch 的方法算。纯函数，不联网。

方法（CME 方法说明与 pyfedwatch 的描述；2026-11 用 Yahoo 的 ZQ 日线核对过，和 Kalshi / Polymarket 的报价差 ≤ 2–5 个点）：
1. ZQ 合约到期结算 = 100 − 当月每日 EFFR 的算术平均（周末、节假日沿用前一天），所以隐含的月均利率 r_M = 100 − P_M。
2. 会议在美东 d 日 14:00 公布，新利率次日生效。生效日 E = d + 1 所在的月份记为 M，旧利率在 M 月里占 w = (E 日 − 1) / N（N = 当月天数），
   r_M = w·start + (1 − w)·end（会议在月末最后一天时 E 是下个月 1 日，w = 0：M 月整月都是新利率）。
3. 找“没有利率变动的月份”做锚：上个月干净 → start = r_{M−1}；下个月干净 → end = r_{M+1}；两边都能用时选放大倍数小的
   （前者把 M 月的报价误差放大 1/(1−w) 倍，后者 1/w 倍：最小变动 0.5bp，会议在月末时用上个月的锚会把它放大十几倍）；
   都不能用：会议就在本月（上个月合约已经到期）时 start = 最新 EFFR，否则沿用上一次会议算出的 end（链式）。
4. 当次决议：Δ = end − start，按 25bp 拆到相邻两档（x = Δ/25bp，k = ⌊x⌋，动 k 档的概率 1 − (x − k)、动 k+1 档的概率 x − k）。
   这种二叉法表示不了“既可能加、也可能降”的分布（远期会议的降息尾部要看 Kalshi），CME FedWatch 本身也一样。
5. 会后目标区间：从当前区间出发，逐次会议按上一步的两档分开、同一区间合并。

EFFR 和目标区间的固定差（EFFR 通常在区间下限上方 13bp 左右）只影响水平，不影响 Δ，所以概率不受它影响。
"""

from __future__ import annotations

import calendar as _cal
import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
MONTH_CODES = "FGHJKMNQUVXZ"
STEP_BP = 25
EPS = 1e-9

YM = tuple[int, int]


def zq_symbol(year: int, month: int) -> str:
    """Yahoo 上的 30 天联邦基金期货代码：ZQ + 月份码 + 两位年份 + .CBT（例：2026 年 12 月 → ZQZ26.CBT）。"""
    if not 1 <= month <= 12:
        raise ValueError(f"月份应为 1–12：{month}")
    return f"ZQ{MONTH_CODES[month - 1]}{year % 100:02d}.CBT"


def parse_zq_symbol(symbol: str) -> YM | None:
    """zq_symbol 的反函数；不是 ZQ 月合约时 None。"""
    s = symbol.upper()
    if not (s.startswith("ZQ") and s.endswith(".CBT") and len(s) == 9):
        return None
    code, yy = s[2], s[3:5]
    if code not in MONTH_CODES or not yy.isdigit():
        return None
    return 2000 + int(yy), MONTH_CODES.index(code) + 1


def month_add(ym: YM, k: int) -> YM:
    n = ym[0] * 12 + (ym[1] - 1) + k
    return n // 12, n % 12 + 1


def et_month(now: datetime) -> YM:
    d = now.astimezone(ET).date()
    return d.year, d.month


@dataclass(frozen=True)
class Meeting:
    """一次议息会议。day = 决议公布日（美东）；at = 公布时刻（UTC），不知道时按美东 14:00。"""
    day: date
    at: datetime | None = None

    @property
    def decision_at(self) -> datetime:
        return self.at or datetime.combine(self.day, time(14, 0), tzinfo=ET)

    def decided(self, now: datetime) -> bool:
        return now >= self.decision_at

    @property
    def effective(self) -> date:
        """新利率生效日（决议次日）。"""
        return self.day + timedelta(days=1)

    @property
    def month(self) -> YM:
        """生效日所在的月份：这个月的合约里有一部分是新利率（会议在月末最后一天时是整月）。"""
        e = self.effective
        return e.year, e.month

    @property
    def weight(self) -> float:
        """旧利率在 month 那个月里占的比例 w。"""
        e = self.effective
        return (e.day - 1) / _cal.monthrange(e.year, e.month)[1]


def upcoming(meetings: list[Meeting], now: datetime, n: int | None = None) -> list[Meeting]:
    out = sorted((m for m in meetings if not m.decided(now)), key=lambda m: m.day)
    return out if n is None else out[:n]


def last_decided(meetings: list[Meeting], now: datetime) -> Meeting | None:
    done = [m for m in meetings if m.decided(now)]
    return max(done, key=lambda m: m.day) if done else None


def contract_months(meetings: list[Meeting], now: datetime, n: int) -> list[YM]:
    """算接下来 n 次会议要用的合约月份：从本月（美东）到最后一次会议生效月的下一个月（锚）。
    本月之前的合约已经到期，不取；本月就有会议时上个月的锚换成 EFFR。"""
    cur = et_month(now)
    ups = upcoming(meetings, now, n)
    last = month_add(ups[-1].month, 1) if ups else cur
    out, ym = [], cur
    while ym <= last:
        out.append(ym)
        ym = month_add(ym, 1)
    return out


def contracts_needed(meetings: list[Meeting], now: datetime, n: int) -> list[str]:
    return [zq_symbol(*ym) for ym in contract_months(meetings, now, n)]


def rolling_contracts(now: datetime, meetings: int) -> list[str]:
    """不看会议日期、只按月份滚动的一组合约（分钟线采集用）：本月起 2 × 会议数 + 1 个月。
    美联储一年 8 次会议、相邻两次最多隔约 2 个月，4 次会议加上最后一次的锚，最长的情况（6 月中开完会）要 8 个月，9 个月够用。"""
    cur = et_month(now)
    return [zq_symbol(*month_add(cur, k)) for k in range(min(2 * meetings + 1, 14))]


def changed_months(meetings: list[Meeting]) -> set[YM]:
    """月中有利率变动（会议生效日不在 1 日）的月份：它们的月均利率不能当锚。"""
    return {m.month for m in meetings if m.weight > 0}


@dataclass(frozen=True)
class MeetingMove:
    meeting: Meeting
    start: float  # 会前利率（%，EFFR 口径）
    end: float  # 会后利率
    # prev（上个月合约）/ next（下个月合约）/ effr（最新 EFFR）/ chain（上一次会议的 end）/ month（会议在月末，生效月整月新利率）
    anchor: str

    @property
    def delta_bp(self) -> float:
        return (self.end - self.start) * 100


def implied_rate(price: float) -> float:
    return 100.0 - price


def meeting_moves(rates: dict[YM, float], meetings: list[Meeting], now: datetime, *, effr: float | None = None,
                  n: int | None = None) -> list[MeetingMove | None]:
    """接下来 n 次会议各自的 start / end（%）。rates[(年, 月)] = 那个月的隐含均值（100 − 价格）；meetings 含已经开过的
    （用来判断哪些月份不干净）。缺合约算不出的那次给 None。"""
    dirty = changed_months(meetings)
    cur = et_month(now)
    out: list[MeetingMove | None] = []
    prev_end: float | None = None
    for m in upcoming(meetings, now, n):
        mv = _one(m, rates, dirty, cur, effr, prev_end)
        out.append(mv)
        prev_end = mv.end if mv is not None else None
    return out


def _one(m: Meeting, rates: dict[YM, float], dirty: set[YM], cur: YM, effr: float | None,
         prev_end: float | None) -> MeetingMove | None:
    M, w = m.month, m.weight
    prev, nxt = month_add(M, -1), month_add(M, 1)
    r_m = rates.get(M)
    if r_m is None:
        return None
    prev_ok = prev in rates and prev not in dirty and prev >= cur
    if w <= EPS:  # 会议在月末最后一天：生效月整月都是新利率
        if prev_ok:
            return MeetingMove(m, rates[prev], r_m, "month")
        start = prev_end if prev_end is not None else effr
        return MeetingMove(m, start, r_m, "month") if start is not None else None
    cands: list[tuple[float, int, MeetingMove]] = []
    if prev_ok:
        s = rates[prev]
        cands.append((1 / (1 - w), 0, MeetingMove(m, s, (r_m - w * s) / (1 - w), "prev")))
    if nxt in rates and nxt not in dirty:
        e = rates[nxt]
        cands.append((1 / w, 1, MeetingMove(m, (r_m - (1 - w) * e) / w, e, "next")))
    if cands:
        return min(cands, key=lambda c: (c[0], c[1]))[2]
    if prev < cur and effr is not None:  # 会议就在本月：上个月合约已到期，用现在的 EFFR
        start, anchor = effr, "effr"
    elif prev_end is not None:
        start, anchor = prev_end, "chain"
    elif effr is not None:
        start, anchor = effr, "effr"
    else:
        return None
    return MeetingMove(m, start, (r_m - w * start) / (1 - w), anchor)


def move_probs(delta_bp: float, step: int = STEP_BP) -> dict[int, float]:
    """增量 Δ（bp）拆到相邻两档：{变动 bp: 概率}，去掉概率为 0 的那档。"""
    x = round(delta_bp / step, 9)
    k = math.floor(x)
    p = x - k
    out = {k * step: 1 - p, (k + 1) * step: p}
    return {bp: q for bp, q in out.items() if q > EPS}


@dataclass
class FomcOdds:
    meeting: Meeting
    start: float
    end: float
    anchor: str
    moves: dict[int, float]  # 当次决议：变动 bp → 概率
    levels: dict[float, float] | None = None  # 会后目标区间下限（%）→ 概率；前面有会议算不出时 None
    change: dict[int, float] = field(default_factory=dict)  # 当次决议各档较参照时刻（约 24 小时前）的变化（百分点）

    @property
    def delta_bp(self) -> float:
        return (self.end - self.start) * 100

    def top(self) -> tuple[int, float]:
        """概率最大的一档（并列时取变动小的）。"""
        return self.ranked()[0]

    def ranked(self) -> list[tuple[int, float]]:
        return sorted(self.moves.items(), key=lambda kv: (-kv[1], abs(kv[0])))

    def ranked_pct(self) -> list[tuple[int, int]]:
        """ranked() 的整数百分比版（加起来 100）。"""
        p = pcts(self.moves)
        return [(bp, p[bp]) for bp, _ in self.ranked()]

    def expected_lower(self) -> float | None:
        """会后目标区间下限的期望（%）。"""
        if not self.levels:
            return None
        return sum(lv * p for lv, p in self.levels.items())


def fedwatch(lower: float | None, moves: list[MeetingMove | None]) -> list[FomcOdds]:
    """按会议顺序：当次决议的分布 + 会后目标区间的分布（从当前区间下限 lower 出发；不知道当前区间时只给当次决议）。
    某次会议算不出（None）时跳过它；后面的会议照样给当次决议，但会后区间分布无从累计（levels = None）。"""
    dist: dict[float, float] | None = {round(lower, 4): 1.0} if lower is not None else None
    out: list[FomcOdds] = []
    for mv in moves:
        if mv is None:
            dist = None
            continue
        step = move_probs(mv.delta_bp)
        if dist is not None:
            new: dict[float, float] = defaultdict(float)
            for lv, q in dist.items():
                for bp, p in step.items():
                    new[round(lv + bp / 100, 4)] += q * p
            dist = dict(sorted(new.items()))
        out.append(FomcOdds(mv.meeting, mv.start, mv.end, mv.anchor, step, dict(dist) if dist is not None else None))
    return out


# 刚开完会、只能用生效月合约反推时，旧利率在生效月里的占比 w 最多这么大：反推把“会前月均和最新 EFFR 的差”放大 w/(1−w) 倍，
# 月末的会议（04-29：w = 0.97，放大 29 倍）0.5bp 的差就成了 +14.5bp、取整成加息 25bp。w ≤ 0.8 时 1bp 的差最多放大成 4bp。
MAX_INFER_WEIGHT = 0.8


def infer_decided_move(rates: dict[YM, float], m: Meeting, start: float,
                       meetings: list[Meeting] | None = None) -> int | None:
    """刚开过的会议（纽约联储的目标区间还没更新）实际动了多少，取整到 25bp；start = 纽约联储最新的 EFFR（会前利率）。
    和 _one 一样挑放大倍数小的锚：生效月的下一个月干净（meetings 里没有生效在那个月中间的会议）时，它的隐含均值就是会后利率
    （放大 1 倍）；会议在月末最后一天时生效月整月是新利率（也是 1 倍）；否则用生效月合约反推 end = (r_M − w·start)/(1 − w)，
    w 超过 MAX_INFER_WEIGHT 时误差放大太多，不推断（返回 None：快照沿用纽约联储的旧区间）。不给 meetings 时不知道下个月干不干净，不用它。"""
    w = m.weight
    nxt = month_add(m.month, 1)
    if w <= EPS:
        end = rates.get(m.month)
    elif meetings is not None and nxt in rates and nxt not in changed_months(meetings):
        end = rates[nxt]
    elif (r_m := rates.get(m.month)) is not None and w <= MAX_INFER_WEIGHT:
        end = (r_m - w * start) / (1 - w)
    else:
        end = None
    if end is None:
        return None
    return int(round((end - start) * 100 / STEP_BP)) * STEP_BP


def pct(p: float) -> int:
    """概率（0–1）→ 整数百分比，四舍五入（不用银行家舍入：77.5% 显示 78%，和网页上的图一致）。"""
    return int(math.floor(p * 100 + 0.5 + 1e-6))


def pcts(probs: dict[int, float]) -> dict[int, int]:
    """一组加起来是 1 的概率 → 整数百分比，加起来正好 100（最大余数法；余数相同先给概率大的）：
    77.5% / 22.5% 显示成 78% / 22%，不会出现 78% / 23% 这种加起来 101 的情况。"""
    raw = {bp: p * 100 for bp, p in probs.items()}
    out = {bp: int(math.floor(v + 1e-6)) for bp, v in raw.items()}
    left = 100 - sum(out.values())
    order = sorted(raw, key=lambda bp: (-(round(raw[bp] - out[bp], 6)), -raw[bp], abs(bp)))
    for bp in order[:max(0, left)]:
        out[bp] += 1
    return out


def move_label(bp: int) -> str:
    if bp == 0:
        return "不变"
    return f"{'加息' if bp > 0 else '降息'} {abs(bp)}bp"


def level_label(lower: float) -> str:
    return f"{lower:.2f}–{lower + STEP_BP / 100:.2f}%"
