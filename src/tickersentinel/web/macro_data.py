"""宏观页的数据（决策 21）：从本地分钟线库（barstore.py）读宏观变量，换成“较窗口起点的变化”，给趋势小图和“谁动了”排行用。

口径：
- 单位和推送里的宏观快照一致（sources/macro.py）：收益率（kind = yield）用 bp，其他用 %；
- 股指（有 off_hours_symbol 的）：窗口整个落在美股盘中时用现货指数，否则用期货（期货 24 小时连续，现货夜里断开），图上注明；
- 起点：窗口开始那一刻之前最后一根（三天内），没有就用窗口里第一根；
- 休市（周末、节假日）或库里的数据没更新时，预设窗口的终点移到非 24 小时品种最后一根（market_end）：周六看“24 小时”
  看的是周五收盘前的 24 小时，比特币也画同一段，横向才能比；
- “24 小时”“5 天”按交易时间往回数（closed_spans / count_back）：除加密货币外所有变量都没有数据、超过 CLOSED_GAP 的一段（周末、
  节假日）不算，周日晚开盘后看“24 小时”看的是周五收盘前那一截 + 周日晚这一截（2026-12-20 作者要求）；小图各自按自己的点断轴，
  休市那段压成一条缝。比特币也画同一段，它的变化里含周末；
- 收益率没数据的时段（^TNX / ^TYX 在 Yahoo 上只有美东 08:20–15:00）用国债期货折算（splice）：Δ收益率 = β · Δln 期货价，
  β 用两边都有数据的 5 分钟变化回归（实测 10 年 ≈ −14bp / 1%，相关约 −0.95）；折算的点单独返回（fill），图上画虚线；
- 降采样：按窗口长短取 1 / 5 / 15 / 30 / 60 / 240 分钟一个点（每桶最后一根），每条线不超过 MAX_POINTS 个点，没成交的时段留空；
- 小图的纵轴是实际值（原油 104、VIX 19.4、收益率 4.93%），起点画一条虚线；变化（bp / %）在标题和十字线上显示，叠加视图才按变化画
  （2026-10-31 用户要求：熟悉的价位本身就有信息量，“跌 4%”反而丢了信息）；
- 持仓（assets.yaml 里 holding 的资产）也是一组（HOLDING_GROUP）：和宏观变量一起画、一起排“谁动了”（标 holding），
  “最近收盘”也算上它们（美股盘后到美东 20:00）；
- 对比图的“几倍日波动”：变化 ÷ sigma_day（平常的日波动 = 5 分钟变化的稳健标准差 × √(每天有数据的 5 分钟个数)，
  和 z 值同一思路），单位不同的利率、价格、持仓都能放在一根纵轴上比；
- 只在交易时段有数据的变量（VIX、KOSPI：近 CLASSIFY_DAYS 天工作日每天有数据的小时数中位数 < SESSION_HOURS）标 compress，
  小图把各段直接拼起来（前一段收盘接下一段开盘），不和其他图共用时间格；
- “谁动了”（movers）：一段时间内的变化 ÷ 这个变量平常的波动 = z 值。平常的波动用这段之前 SIGMA_DAYS 天里
  不重叠 5 分钟变化的 MAD（× 1.4826），按 √(这段里有成交的分钟数 / 5) 放大——和检测的 σ 同一思路（决策 3），
  利率、原油、VIX 的涨跌就能放在一起比。
- “周末”窗口（决策 27，weekend.py）：最近一段美股休市（weekend.last_closure），从休市前收盘前 2 小时到重开后 3 小时（截到现在），
  不跳过、不压缩；休市中、又有周末合约的数据时页面默认是它。三类变量：
  有周末合约的（weekend.weekend_proxies；持仓也算）：真实的点照常画到休市前最后一根，之后接“锚点值 × 合约从锚点起的涨跌”
  （splice 的 log 模式，只补超过 WEEKEND_GAP 的空档：CME 每天停 1 小时、KOSPI 平日的夜里都不补），单独返回（weekend，图上画点线、
  标“合约折算”），较起点的变化按休市前最后一根（锚点，和 weekend_moves 同一规则）算；
  没有周末来源的（VIX、美元指数、收益率、韩元……）标“周末无交易”、灰掉，不编线；24 小时交易的（比特币）照常。
  “谁动了”只排有周末数据的，按“周末涨跌 ÷ 平常一天的波动（近 20 个交易日日收益的标准差，只用真实数据）”排，标“合约折算、仅供参考”；
- “24 小时 / 5 天”里跨过一段已经重开的休市时，每个有周末合约的变量附一行“周末合约 +x% · 实际跳空 +y%”（weekend_note），
  这两个视图里不接合约的点。
返回的图表时间都加上了本地时区偏移（web/alerts_chart.shift），图表库按 UTC 显示时看到的就是本地墙上时间。
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

import numpy as np
import pandas as pd

from tickersentinel import weekend as wk
from tickersentinel.agents.render import fmt_price
from tickersentinel.barstore import PERP_SOURCES
from tickersentinel.config import _infer_class, is_pseudo
from tickersentinel.timeutil import UTC
from tickersentinel.web import i18n
from tickersentinel.web.alerts_chart import drop_repeated_hour, shift

if TYPE_CHECKING:
    from tickersentinel.barstore import BarStore
    from tickersentinel.config import MacroIndicator, Settings
    from tickersentinel.market_calendar import MarketCalendar
    from tickersentinel.weekend import Closure, WeekendMove

MAX_POINTS = 800
STEPS = (1, 5, 15, 30, 60, 240)  # 分钟
REF_LOOKBACK = timedelta(days=3)  # 起点往回找多久（周一早上的窗口找得到周五收盘）
SIGMA_DAYS = 14  # 估计“平常的波动”用多少个自然日（约 10 个交易日）
MAD_SCALE = 1.4826
WINDOWS = {"today": "今天", "24h": "24 小时", "5d": "5 天", "1m": "1 个月", "weekend": "周末"}
WEEKEND = "weekend"  # 周末窗口的 key（决策 27）
WEEKEND_BEFORE = timedelta(hours=2)  # 周末窗口从休市前收盘再往前多看这么久（看得到收盘前怎么走的）
WEEKEND_AFTER = timedelta(hours=3)  # 到重开（周日 20:00 美东）后这么久：期货、首尔、美股夜盘都已开出来
WEEKEND_GAP = timedelta(hours=20)  # 空档超过这么久才用周末合约补：CME 每天停 1 小时、KOSPI 平日夜里（约 17.5 小时）都不补
WINDOW_SPANS = {"24h": timedelta(hours=24), "5d": timedelta(days=5), "1m": timedelta(days=30)}
ALERT_BEFORE = timedelta(hours=3)
ALERT_AFTER = timedelta(minutes=90)
MARKET_GAP = timedelta(hours=2)  # 非 24 小时品种最后一根早于这么久：算休市（CME 每天只停 1 小时）
CLOSED_GAP = timedelta(hours=2)  # 除加密货币外都没有数据、超过这么久的一段算休市：“24 小时 / 5 天”往回数时跳过
CLOSED_LOOKBACK = timedelta(days=6)  # 往回数时最多跳过这么多休市（周末 + 圣诞、元旦这种连着的长假）
TRADING_WINDOWS = ("24h", "5d")  # 按交易时间往回数的预设窗口（“今天”按日历、“1 个月”本来就含周末）
PROXY_GAP = timedelta(minutes=10)  # 收益率相邻两根相隔超过这么久才用期货补
PROXY_ANCHOR = timedelta(minutes=30)  # 锚点时刻的期货价最多往前找多久
BETA_MIN_N = 60  # 估计 β 至少要这么多个 5 分钟变化
SESSION_HOURS = 18.0  # 工作日每天有数据的小时数（中位数）低于这个：只在交易时段有数据（期货 ≈ 23、VIX ≈ 13、KOSPI ≈ 6.5）
CLASSIFY_DAYS = 10  # 判断“只在交易时段有数据”看多少天
MIN_CLASSIFY_DAYS = 3  # 去掉头尾两天后至少要有这么多个工作日才判断
ET = "America/New_York"
HOLDING_GROUP = "持仓"
TOP_GROUPS = (HOLDING_GROUP, "大宗商品")  # 趋势小图和对比图选变量时排在最前的分组（2026-12-19 作者定），其余按配置里的顺序


@dataclass
class Indicator:
    key: str  # 板块指标为 <主题>.<key>
    name: str
    group: str
    kind: str
    symbol: str
    off_hours_symbol: str | None = None
    off_hours_name: str | None = None
    theme: str | None = None  # 板块指标所属主题的名称
    proxy: str | None = None  # 收益率没数据时用来折算的国债期货
    holding: bool = False  # 持仓（assets.yaml），不是宏观变量

    @property
    def unit(self) -> str:
        return "bp" if self.kind == "yield" else "%"


def indicators(settings: "Settings", *, holdings: bool = True) -> list[Indicator]:
    """基础宏观变量（settings.yaml 的 macro.indicators）+ 生效主题的板块指标（顺序同 /macro）+ 持仓（holdings=False 时不要）。
    持仓的 key 是 hold.<代码>；和宏观变量同一个代码的持仓不重复列。"""
    out = [_ind(i) for i in settings.macro.indicators]
    for th in settings.universe.active_themes:
        for i in th.indicators:
            ind = _ind(i)
            ind.key, ind.theme = f"{th.key}.{i.key}", i18n.t(th.name)
            ind.group = i18n.t("板块指标 · {n}", n=i18n.t(th.name))
            out.append(ind)
    if holdings:
        seen = {i.symbol for i in out}
        for inst in settings.universe.holdings:
            if inst.symbol in seen or is_pseudo(inst.symbol):
                continue
            seen.add(inst.symbol)
            out.append(Indicator(f"hold.{inst.symbol}", i18n.t(inst.name or inst.symbol), i18n.t(HOLDING_GROUP), "price", inst.symbol,
                                 holding=True))
    return out


def _ind(i: "MacroIndicator") -> Indicator:
    """名称、分组过界面词表（配置里写的中文名，英文界面认得的就换）。"""
    return Indicator(i.key, i18n.t(i.name), i18n.t(i.group), i.kind, i.symbol, i.off_hours_symbol,
                     i18n.t(i.off_hours_name) if i.off_hours_name else i.off_hours_name, proxy=i.proxy_symbol)


def all_symbols(settings: "Settings") -> list[str]:
    out: list[str] = []
    for ind in indicators(settings):
        for s in (ind.symbol, ind.off_hours_symbol, ind.proxy):
            if s and s not in out:
                out.append(s)
    return out


# ───────── 时间窗口 ─────────


def crypto_names(settings: "Settings") -> list[str]:
    """宏观页上 24 小时交易的加密货币变量的名称（“跳过了休市”的说明里写：只有它们在休市时还有数据）。"""
    return [ind.name for ind in indicators(settings) if _infer_class(ind.symbol) == "crypto"]


def market_symbols(settings: "Settings") -> list[str]:
    """看“开没开盘”用的代码：基础宏观变量（含盘外替代品）和持仓里非 24 小时的品种（期货、利率、外汇、股指、个股）。"""
    syms = [s for i in settings.macro.indicators for s in (i.symbol, i.off_hours_symbol) if s]
    syms += [i.symbol for i in settings.universe.holdings if not is_pseudo(i.symbol)]
    return [s for s in dict.fromkeys(syms) if _infer_class(s) != "crypto"]


def market_end(store: "BarStore", settings: "Settings", now: datetime) -> datetime | None:
    """休市（周末、节假日）或库里的数据没更新时，预设窗口该截到哪：market_symbols 最后一根的结束时刻——周五是美股盘后结束的
    美东 20:00（期货 17:00 就停了）；最后一根离现在不到 MARKET_GAP（正常交易）或库里没有数据时 None。"""
    last: datetime | None = None
    for s in market_symbols(settings):
        t = store.last_ts(s)
        if t is not None and (last is None or t > last):
            last = t
    if last is None or now - last <= MARKET_GAP:
        return None
    return last + timedelta(minutes=1)


def closed_spans(store: "BarStore", settings: "Settings", start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    """[start, end] 里的休市：market_symbols 都没有数据、超过 CLOSED_GAP 的一段（前一格结束 → 后一格开始），时间升序。
    只认两头都有数据的空档：库里最早一根之前（还没开始采）、最后一根之后（刚收盘，market_end 管）不算。"""
    slots = store.active_slots(market_symbols(settings), start, end)
    step = timedelta(minutes=5)
    return [(a + step, b) for a, b in zip(slots, slots[1:]) if b - (a + step) > CLOSED_GAP]


def count_back(end: datetime, span: timedelta, closed: list[tuple[datetime, datetime]]) -> datetime:
    """从 end 往回数 span 的交易时间（跳过 closed 里的休市），返回起点。"""
    t, left = end, span
    for a, b in sorted(closed, reverse=True):
        if a >= t:
            continue
        if b >= t:  # end 落在休市里：从这段休市开始前接着数
            t = a
            continue
        if t - b >= left:
            break
        left -= t - b
        t = a
    return t - left


def resolve_window(window: str | None, now: datetime, tz, *, start: datetime | None = None, end: datetime | None = None,
                   alert_ts: datetime | None = None, anchor: datetime | None = None,
                   closed: list[tuple[datetime, datetime]] | None = None,
                   closure: "Closure | None" = None) -> tuple[datetime, datetime, str]:
    """(start, end, 名称)。优先级：异动（前 3 小时、后 90 分钟）> 自定义起止 > 预设窗口（默认 24 小时）。
    anchor（market_end 的结果）：预设窗口截到这一刻，不截到现在（“今天”= anchor 那一天）。
    closed（closed_spans 的结果）：TRADING_WINDOWS 往回数时跳过这些休市。
    closure（weekend.last_closure 的结果）：“周末”窗口用；没有（交易日历出问题）时“周末”退回 24 小时。"""
    if alert_ts is not None:
        return alert_ts - ALERT_BEFORE, min(alert_ts + ALERT_AFTER, now), i18n.t("异动前后")
    if start is not None:
        e = min(end or now, now)
        if e <= start:
            raise ValueError(i18n.t("结束时间要晚于开始时间"))
        return start, e, i18n.t("自定义")
    w = window if window in WINDOWS else "24h"
    if w == WEEKEND:
        if closure is not None:
            a, b = weekend_window(closure, now)
            return a, b, i18n.t(WINDOWS[w])
        w = "24h"
    if anchor is not None and anchor < now:
        now = anchor
    if w == "today":
        local = now.astimezone(tz)
        midnight = datetime(local.year, local.month, local.day, tzinfo=tz)
        return midnight.astimezone(UTC), now, i18n.t(WINDOWS[w])
    if w in TRADING_WINDOWS and closed:
        return count_back(now, WINDOW_SPANS[w], closed), now, i18n.t(WINDOWS[w])
    return now - WINDOW_SPANS[w], now, i18n.t(WINDOWS[w])


def weekend_window(closure: "Closure", now: datetime) -> tuple[datetime, datetime]:
    """“周末”窗口：休市前收盘前 WEEKEND_BEFORE 到重开后 WEEKEND_AFTER（还没到就截到现在）。不跳过休市、不截到最近收盘。"""
    start = closure.last_close - WEEKEND_BEFORE
    end = min(now, closure.reopen + WEEKEND_AFTER)
    return start, max(end, start + timedelta(minutes=1))


def weekend_default(closure: "Closure | None", settings: "Settings", now: datetime) -> bool:
    """休市中这一刻该不该默认“周末”视图：休市至少 briefs.weekend.min_days 天（周末、长假；单独一天的节假日不算，和周末简报一致），
    而且已经过了休市第一天美东 00:00——周五收盘后到 20:00 美股盘后、CME 到 17:00 都还在交易，那几个小时照常看“24 小时”。"""
    if closure is None or len(closure.days) < settings.briefs.weekend.min_days:
        return False
    return now >= datetime.combine(closure.first, datetime.min.time(), tzinfo=wk.ET)


def has_weekend_data(store: "BarStore", settings: "Settings", closure: "Closure") -> bool:
    """这段休市里库里有没有任何一个周末合约的数据（页面在休市中默认“周末”的条件之一）：休市第一天美东 00:00 以后有成交才算。
    只看每个合约最后一根，不扫表。"""
    first00 = datetime.combine(closure.first, datetime.min.time(), tzinfo=wk.ET)
    for code in sorted(set(wk.weekend_proxies(settings).values())):
        t = store.last_ts(code)
        if t is not None and t >= first00:
            return True
    return False


def currency(symbol: str) -> str:
    """持仓价格前面的货币符号（和推送、总览同一套：首尔 ₩、东京 ¥，没有后缀的 $）。"""
    return fmt_price(symbol, 0.0).split("0", 1)[0]


def step_minutes(start: datetime, end: datetime, skipped: Iterable[tuple[datetime, datetime]] = ()) -> int:
    """每条线几分钟一个点：按窗口的交易时长（减去跳过的休市）挑，跨周末的“24 小时”和平日一样细。"""
    span = ((end - start) - sum((b - a for a, b in skipped), timedelta())).total_seconds() / 60
    return next((s for s in STEPS if span / s <= MAX_POINTS), STEPS[-1])


def sub_tag(symbol: str) -> str:
    """盘外替代品的标签：期货（ES=F）写“期货”，其他（SOXX 这类盘前盘后也交易的 ETF）写“ETF”。"""
    return i18n.t("期货") if _infer_class(symbol) == "future" else "ETF"


def pick_symbol(ind: Indicator, calendar: "MarketCalendar | None", start: datetime, end: datetime) -> tuple[str, bool]:
    """(代码, 是否换成了盘外替代品)。窗口整个落在同一个美股盘中时用现货指数，否则用 off_hours_symbol
    （期货，或盘前盘后也交易的 ETF）。"""
    if not ind.off_hours_symbol or calendar is None:
        return ind.symbol, False
    try:
        a, b = calendar.session_at(start), calendar.session_at(end)
    except Exception:  # 交易日历超出范围
        a = b = None
    if a is not None and b is not None and a.day == b.day:
        return ind.symbol, False
    return ind.off_hours_symbol, True


# ───────── 换算 ─────────


def change(kind: str, value: float, ref: float) -> float | None:
    if not (math.isfinite(value) and math.isfinite(ref)):
        return None
    if kind == "yield":
        return (value - ref) * 100
    return (value / ref - 1) * 100 if ref > 0 else None


def base_value(close: pd.Series, start: datetime) -> float | None:
    """窗口起点的参照值：start 之前（REF_LOOKBACK 内）最后一根，没有就用窗口里第一根。
    严格早于 start：从 start 开始的那根 K 线，收盘已经是一分钟之后的价格。"""
    ts = pd.Timestamp(start)
    before = close[(close.index < ts) & (close.index >= ts - pd.Timedelta(REF_LOOKBACK))]
    if len(before):
        return float(before.iloc[-1])
    after = close[close.index >= ts]
    return float(after.iloc[0]) if len(after) else None


def last_in_bucket(obj, step: int):
    """每 step 分钟一个点：桶内最后一根，时间就是那一根自己的时间（不记在桶的开头：那样涨跌画在真实时刻之前，
    十字线在桶开头读到的是桶末的价，审查 webdata-2）。没有成交的桶不出现。obj 是按时间升序、已去掉空值的 Series / DataFrame。"""
    if step <= 1 or obj.empty:
        return obj
    key = obj.index.floor(f"{step}min")
    return obj[~key.duplicated(keep="last")]


def downsample(close: pd.Series, step: int) -> pd.Series:
    """每 step 分钟一个点（桶内最后一根，时间是那一根自己的时间）；没有成交的桶不出现。"""
    return last_in_bucket(close.dropna(), step)


def proxy_beta(y: pd.Series, p: pd.Series) -> float | None:
    """收益率（%）对期货对数价格的回归系数 β：Δy = β · Δln p（数值上 = 期货涨 1% 时收益率变几个 bp）。
    用两边都有数据的相邻 5 分钟桶；样本太少、方向不对（应为负）或相关太弱（> −0.5）时 None，不折算。"""
    if y.empty or p.empty:
        return None
    a = y.resample("5min", label="left", closed="left").last()
    b = p[p > 0].resample("5min", label="left", closed="left").last()
    df = pd.concat({"y": a, "p": b}, axis=1).dropna()
    if len(df) <= BETA_MIN_N:
        return None
    consec = (df.index.to_series().diff() == pd.Timedelta(minutes=5)).to_numpy()
    dy = np.diff(df["y"].to_numpy(dtype=float))[consec[1:]]
    dp = np.diff(np.log(df["p"].to_numpy(dtype=float)))[consec[1:]]
    ok = np.isfinite(dy) & np.isfinite(dp)
    dy, dp = dy[ok], dp[ok]
    if len(dy) < BETA_MIN_N or float(np.var(dp)) <= 0 or float(np.var(dy)) <= 0:
        return None
    corr = float(np.corrcoef(dp, dy)[0, 1])
    beta = float(np.cov(dp, dy)[0, 1] / np.var(dp, ddof=1))
    if not (math.isfinite(beta) and math.isfinite(corr)) or beta >= 0 or corr > -0.5:
        return None
    return beta


def splice(y: pd.Series, p: pd.Series, beta: float = 1.0, *, mode: str = "diff", min_gap: timedelta = PROXY_GAP,
           until: datetime | None = None) -> tuple[pd.Series, pd.Series]:
    """y 的空档用替代品 p 折算补上，返回 (补好的序列, 是否折算的标记)。两种用法：
    - 收益率夜里用国债期货（mode = diff，默认）：y(t) = y(锚点) + β·(ln p(t) − ln p(锚点))；
    - 美股休市时用周末合约（mode = log，决策 27）：y(t) = y(锚点) · exp(β·(ln p(t) − ln p(锚点)))，β = 1 就是“锚点值 × 合约的涨跌”。
    空档：p 有数据、y 没有，而且前后两根真实数据相隔超过 min_gap（最后一根之后、第一根之前的也算，
    只要离那一根超过 min_gap——最新的几分钟收益率只是还没到）。until：已知 y 到这一刻之前都不会有数据（休市的重开时刻）：
    最后一根之后的空档按“到 until 为止”算长短——周六上午离周五收盘还不到 WEEKEND_GAP，但这段休市一定超过。
    锚点 = 空档前最后一根真实数据（第一根之前的空档用之后第一根），锚点时刻的 p 取它之前最近一根（PROXY_ANCHOR 内），
    取不到的那段不补。"""
    flag = pd.Series(False, index=y.index)
    p = p[p > 0]
    if y.empty or p.empty:
        return y, flag
    yt = y.index.as_unit("ns").asi8  # pandas 3 的索引可能是微秒：统一成纳秒再比较
    yv = y.to_numpy(dtype=float)
    pt = p.index.as_unit("ns").asi8
    lp = np.log(p.to_numpy(dtype=float))
    gap = pd.Timedelta(min_gap).value
    n = len(yt)
    pos = np.searchsorted(yt, pt, side="left")  # 第一根 >= t 的真实数据
    exact = (pos < n) & (yt[np.minimum(pos, n - 1)] == pt)
    has_prev, has_next = pos > 0, pos < n
    prev_t = np.where(has_prev, yt[np.maximum(pos - 1, 0)], 0)
    next_t = np.where(has_next, yt[np.minimum(pos, n - 1)], 0)
    tail_t = np.maximum(pt, pd.Timestamp(until).as_unit("ns").value) if until is not None else pt
    in_gap = ~exact & np.where(
        has_prev & has_next, (next_t - prev_t) > gap,
        np.where(has_prev, (tail_t - prev_t) > gap, (next_t - pt) > gap))
    if not in_gap.any():
        return y, flag
    anchor_i = np.where(has_prev, pos - 1, pos)[in_gap]
    anchor_t = yt[anchor_i]
    j = np.searchsorted(pt, anchor_t, side="right") - 1  # 锚点时刻（或之前最近）的期货价
    ok = (j >= 0) & (anchor_t - pt[np.maximum(j, 0)] <= pd.Timedelta(PROXY_ANCHOR).value)
    if not ok.any():
        return y, flag
    t_fill = pt[in_gap][ok]
    dlp = lp[in_gap][ok] - lp[j[ok]]
    v_fill = yv[anchor_i[ok]] * np.exp(beta * dlp) if mode == "log" else yv[anchor_i[ok]] + beta * dlp
    idx = pd.to_datetime(t_fill, unit="ns", utc=y.index.tz is not None)
    if y.index.tz is not None:
        idx = idx.tz_convert(y.index.tz)
    filled = pd.Series(v_fill, index=idx.as_unit(y.index.unit))
    out = pd.concat([y, filled]).sort_index()
    mark = pd.concat([flag, pd.Series(True, index=filled.index)]).sort_index()
    return out, mark


def _closes(ind: Indicator, sym: str, data: dict[str, pd.DataFrame], *,
            beta_from: datetime | None = None) -> tuple[pd.Series | None, pd.Series | None, float | None]:
    """(收盘价序列, 是否折算的标记, β)。收益率有期货可用时补上空档；β 用 beta_from 之后的数据估计（默认全部）。"""
    df = data.get(sym)
    close = df["close"].dropna() if df is not None and not df.empty else None
    pdf = data.get(ind.proxy) if ind.proxy and sym == ind.symbol else None
    if pdf is None or pdf.empty:
        return close, None, None
    pc = pdf["close"].dropna()
    if close is None or close.empty:  # 收益率库里一根都没有：没有锚点，没法折算
        return close, None, None
    lo = pd.Timestamp(beta_from) if beta_from is not None else None
    beta = proxy_beta(close if lo is None else close[close.index >= lo], pc if lo is None else pc[pc.index >= lo])
    if beta is None:
        return close, None, None
    spliced, mark = splice(close, pc, beta)
    return spliced, mark, beta


REAL, FILL, WEEKEND_FILL = 0, 1, 2  # 点的来源：真实成交 / 收益率夜里的期货折算（虚线）/ 周末合约折算（点线）


def _runs(pts: list[tuple[int, float, int]], kind: int) -> list[list[float]]:
    """降采样后的点（时间, 值, 来源）里来源为 kind 的几段。每一段带上前后相邻的别的点，和实线接得上。"""
    out: list[list[float]] = []
    for i, (t, v, k) in enumerate(pts):
        if k != kind:
            continue
        if i > 0 and pts[i - 1][2] != kind:
            out.append([pts[i - 1][0], pts[i - 1][1]])
        out.append([t, v])
        if i + 1 < len(pts) and pts[i + 1][2] != kind:
            out.append([pts[i + 1][0], pts[i + 1][1]])
    return out


def _fill_runs(pts: list[tuple[int, float, int]]) -> tuple[list[list[float]], list[list[float]], list[list[float]]]:
    """降采样后的点（时间, 值, 来源）→ (真实点, 期货折算的虚线点, 周末合约折算的点线点)。"""
    return [[t, v] for t, v, k in pts if k == REAL], _runs(pts, FILL), _runs(pts, WEEKEND_FILL)


def weekend_splice(close: pd.Series, perp: pd.Series, closure: "Closure") -> tuple[pd.Series, pd.Series]:
    """原序列 close 在这段休市里的空档用周末合约 perp 接上（splice 的 log 模式，β = 1：锚点值 × 合约从锚点起的涨跌）。
    只用这段休市采集时段里的合约（以前几个周末的不接），只补超过 WEEKEND_GAP 的空档，最后一根之后的空档按到重开为止算长短。
    锚点 = 空档前最后一根真实数据、合约取它之前 PROXY_ANCHOR 内最近一根：和 weekend.weekend_moves 同一规则（ANCHOR_TOLERANCE）。"""
    p = perp[(perp.index >= pd.Timestamp(closure.window[0])) & (perp.index <= pd.Timestamp(closure.window[1] + timedelta(days=1)))]
    return splice(close, p, 1.0, mode="log", min_gap=WEEKEND_GAP, until=closure.reopen)


@dataclass
class WeekendInfo:
    """“周末”窗口里一个变量的周末状态：contract = 有合约、接上了；missing = 有合约但这段休市没有可用的数据（没采到、锚点时刻没有成交）；
    none = 没有周末来源（VIX、收益率……）；crypto = 本来就 24 小时交易。"""

    status: str
    proxy: str | None = None  # 合约（库里的代码，xyz:SP500）
    move: "WeekendMove | None" = None


def weekend_status(ind: Indicator, sym: str, mapping: dict[str, str], moves: dict[str, "WeekendMove"]) -> WeekendInfo:
    if _infer_class(sym) == "crypto":
        return WeekendInfo("crypto")
    code = mapping.get(sym) or mapping.get(ind.symbol)
    if not code:
        return WeekendInfo("none")
    mv = moves.get(sym)
    return WeekendInfo("contract", code, mv) if mv is not None else WeekendInfo("missing", code)


def _weekend_context(store: "BarStore", settings: "Settings", closure: "Closure", end: datetime,
                     picks: dict[str, tuple[str, bool]], now: datetime | None = None
                     ) -> tuple[dict[str, str], dict[str, "WeekendMove"], dict[str, pd.Series]]:
    """(原代码 → 合约, weekend_moves 的结果, 合约的收盘序列)：只取这次图上画的代码。
    周末涨跌和实际跳空按现在（now）算，不按窗口终点：窗口止于重开后 3 小时（周日 23:00 美东），美股持仓的重开却是周一 04:00 的盘前。"""
    full = wk.weekend_proxies(settings)
    syms = {s for s, _ in picks.values()}
    mapping = {s: c for s, c in full.items() if s in syms}
    moves = wk.weekend_moves(store, closure, max(end, now or end), mapping) if mapping else {}
    perps: dict[str, pd.Series] = {}
    if moves:
        got = store.series(sorted({m.proxy for m in moves.values()}), closure.window[0] - timedelta(hours=1),
                           min(end, closure.window[1] + timedelta(days=1)), sources=PERP_SOURCES)
        perps = {k: df["close"].dropna() for k, df in got.items() if not df.empty}
    return mapping, moves, perps


def latest_reopened(calendar: "MarketCalendar | None", start: datetime, end: datetime, min_days: int = 1) -> "Closure | None":
    """[start, end] 里最近一段已经重开的休市（收盘在窗口里、重开也在窗口里、至少 min_days 天）：“24 小时 / 5 天”的“周末合约 vs 实际跳空”用。"""
    if calendar is None:
        return None
    try:
        cs = wk.closures(calendar, start, end)
    except Exception:  # 交易日历超出范围
        return None
    done = [c for c in cs if c.last_close >= start and c.reopen <= end and len(c.days) >= min_days]
    return done[-1] if done else None


def weekend_notes(store: "BarStore", settings: "Settings", closure: "Closure", end: datetime,
                  syms: Iterable[str]) -> dict[str, dict[str, Any]]:
    """代码 → {pct, reopen_pct, contract}：这段休市里合约折算的涨跌和重开时实际的跳空（都较休市前最后一根），只给已经重开的。"""
    full = wk.weekend_proxies(settings)
    mapping = {s: full[s] for s in set(syms) if s in full}
    out: dict[str, dict[str, Any]] = {}
    for sym, m in (wk.weekend_moves(store, closure, end, mapping) if mapping else {}).items():
        if m.reopen_pct is None or m.reopen_ts is None or m.reopen_ts > end:
            continue
        out[sym] = {"pct": round(m.pct, 4), "reopen_pct": round(m.reopen_pct, 4), "contract": m.proxy,
                    "anchor_ts": m.anchor_ts.isoformat(), "reopen_ts": m.reopen_ts.isoformat()}
    return out


def hours_per_day(close: pd.Series) -> float | None:
    """工作日（美东日期）每天有数据的小时数的中位数（按有数据的 5 分钟桶数算）。
    去掉头尾两天（取数的起止点切在一天中间，必然不完整）；剩下不到 MIN_CLASSIFY_DAYS 天（新加的代码、刚开始补历史）时 None——
    不判断，按 24 小时的画，免得半天的数据把期货、外汇误判成“只在交易时段有数据”。
    用中位数：提前收盘日不影响判断。首尔时段跨美东午夜，每个美东日期各算半段，照样远低于 SESSION_HOURS。"""
    if close.empty:
        return None
    b = pd.DatetimeIndex(close.index.floor("5min").unique()).tz_convert(ET)
    b = b[b.weekday < 5]
    if not len(b):
        return None
    per_day = (pd.Series(1, index=b).groupby(b.date).size() * 5 / 60).sort_index().iloc[1:-1]
    if len(per_day) < MIN_CLASSIFY_DAYS:
        return None
    return float(per_day.median())


def sigma_day(close: pd.Series, kind: str, hpd: float | None) -> float | None:
    """平常的日波动（bp 或 %）：5 分钟变化的稳健标准差 × √(每天有数据的 5 分钟个数)。对比图“几倍日波动”的分母。
    hpd（每天有数据的小时数）不知道时按这段数据自己的 5 分钟桶数估计；算不出来时 None（对比图里这条线不画）。"""
    s5 = sigma_5m(close, kind)
    if s5 is None:
        return None
    if hpd is None:
        b = close.index.floor("5min").unique()
        days = max(1, len(pd.DatetimeIndex(b).tz_convert(ET).normalize().unique()))
        hpd = len(b) * 5 / 60 / days
    return round(s5 * math.sqrt(max(hpd, 0.5) * 12), 4)


def gap_seconds(step: int) -> int:
    """相邻两点隔多久算“没有交易”：3 个步长，至少 20 分钟（和 macro.js 的 gapSeconds 一致）。"""
    return max(3 * step, 20) * 60


def has_gap(times: list[int], step: int) -> bool:
    g = gap_seconds(step)
    return any(b - a > g for a, b in zip(times, times[1:]))


def series_payload(store: "BarStore", settings: "Settings", calendar: "MarketCalendar | None",
                   start: datetime, end: datetime, skipped: Iterable[tuple[datetime, datetime]] = (), *,
                   weekend: "Closure | None" = None, notes: bool = False, now: datetime | None = None) -> dict[str, Any]:
    """趋势小图：每个变量的实际值（points / fill / weekend 是 [图表时间, 值]），附窗口起点的参照值 base 和较起点的变化 change（bp 或 %）。
    按分组排好（TOP_GROUPS 在前）；库里没有数据的变量也列出来（items 里 points 为空）。
    收益率有期货折算的部分放在 fill（画虚线），proxy 写明用的哪个期货、beta_bp = 期货涨 1% 时收益率变几个 bp。
    compress：只在交易时段有数据（hours_per_day < SESSION_HOURS），小图把各段拼起来。
    weekend（“周末”窗口的那段休市）：有周末合约的变量接上合约折算的点（weekend，画点线），base = 休市前最后一根（锚点），
    weekend_status 写明是哪一类（contract / missing / none / crypto，见 WeekendInfo）；其余变量的 base 也取休市前最后一根。
    notes（“24 小时 / 5 天”）：窗口里跨过一段已经重开的休市（latest_reopened）时，有周末合约的变量附 weekend_note
    （合约折算的涨跌、实际跳空），不接点。"""
    tz = settings.tz
    inds = indicators(settings)
    step = step_minutes(start, end, skipped)
    picks = {ind.key: pick_symbol(ind, calendar, start, end) for ind in inds}
    wanted = {s for s, _ in picks.values()} | {ind.proxy for ind in inds if ind.proxy}
    lookback = start - max(REF_LOOKBACK, timedelta(days=CLASSIFY_DAYS))
    data = store.series(wanted, lookback, end)
    mapping: dict[str, str] = {}
    moves: dict[str, WeekendMove] = {}
    perps: dict[str, pd.Series] = {}
    mid = None
    if weekend is not None:
        mapping, moves, perps = _weekend_context(store, settings, weekend, end, picks, now)
        mid = pd.Timestamp(wk.pivot(weekend))
    reopen = (latest_reopened(calendar, start, end, settings.briefs.weekend.min_days)
              if notes and weekend is None else None)
    note_of = weekend_notes(store, settings, reopen, end, {s for s, _ in picks.values()}) if reopen is not None else {}
    groups: dict[str, list[dict[str, Any]]] = {}
    last_ts: datetime | None = None
    for ind in inds:
        sym, fut = picks[ind.key]
        item: dict[str, Any] = {"key": ind.key, "name": (ind.off_hours_name or ind.name) if fut else ind.name,
                                "kind": ind.kind, "unit": ind.unit, "symbol": sym, "futures": fut,
                                "sub_tag": sub_tag(sym) if fut else None, "holding": ind.holding, "group": ind.group,
                                "prefix": currency(sym) if ind.holding else None, "sigma_day": None,
                                "points": [], "fill": [], "weekend": [], "proxy": None, "beta_bp": None,
                                "change": None, "value": None, "base": None, "value_implied": False,
                                "compress": False, "hours_per_day": None,
                                "weekend_status": None, "weekend_proxy": None, "weekend_pct": None, "reopen_pct": None,
                                "weekend_note": note_of.get(sym)}
        winfo = weekend_status(ind, sym, mapping, moves) if weekend is not None else None
        if winfo is not None:
            item["weekend_status"], item["weekend_proxy"] = winfo.status, winfo.proxy
            if winfo.move is not None:
                item["weekend_pct"] = round(winfo.move.pct, 4)
                item["reopen_pct"] = round(winfo.move.reopen_pct, 4) if winfo.move.reopen_pct is not None else None
        close, mark, beta = _closes(ind, sym, data)
        if close is not None and not close.empty:
            recent = close[close.index >= pd.Timestamp(end - timedelta(days=CLASSIFY_DAYS))]
            hpd = hours_per_day(recent)
            item["hours_per_day"] = round(hpd, 1) if hpd is not None else None
            real = data[sym]["close"].dropna()
            item["sigma_day"] = sigma_day(real[real.index >= pd.Timestamp(end - timedelta(days=CLASSIFY_DAYS))],
                                          ind.kind, hpd)
            session_only = hpd is not None and hpd < SESSION_HOURS
            kinds = mark.astype(int) if mark is not None else pd.Series(REAL, index=close.index)
            ref = base_value(close, start)
            if winfo is not None and weekend is not None:
                # 周末窗口：较起点 = 较休市前最后一根（有合约的就是锚点，和 weekend_moves 一致）；比特币较休市前的收盘
                if winfo.status == "contract" and winfo.move is not None:
                    perp = perps.get(winfo.move.proxy)
                    if perp is not None:
                        spliced, wmark = weekend_splice(close, perp, weekend)
                        if wmark.any():
                            kinds = kinds.reindex(spliced.index).fillna(WEEKEND_FILL).astype(int)
                            close = spliced
                    ref = winfo.move.anchor
                elif winfo.status == "crypto":
                    ref = base_value(close, weekend.last_close)
                else:
                    pre = real[(real.index < mid) & (real.index >= mid - pd.Timedelta(wk.STALE))]
                    ref = float(pre.iloc[-1]) if len(pre) else ref
                    if ((real.index >= mid) & (real.index <= pd.Timestamp(end))).any():
                        # 已经重开（外汇周日 17:00、CME 18:00……）：不再是“周末无交易，只显示休市前的值”
                        item["weekend_status"] = "reopened"
            inwin = (close.index >= pd.Timestamp(start)) & (close.index <= pd.Timestamp(end))
            win = close[inwin]
            if ref is not None and len(win):
                frame = pd.DataFrame({"v": win, "f": kinds[inwin]})
                if step > 1:  # 桶内最后一根、画在它自己的时间（macro.js 的 moversQuery 按这个约定换算拖选的起止）
                    frame = last_in_bucket(frame.dropna(subset=["v"]), step)
                pts = [(shift(t, tz), round(float(v), 6), int(f))
                       for t, v, f in zip(frame.index, frame["v"].to_numpy(dtype=float), frame["f"].to_numpy())
                       if math.isfinite(v)]
                pts = drop_repeated_hour(pts)  # 冬令时切换那天本地 01:00–02:00 出现两遍：时间不能往回跳
                item["points"], item["fill"], item["weekend"] = _fill_runs(pts)
                # 拼接只在窗口里真有空档时才做：窗口落在一个交易时段里（盘中的异动窗口、股指换成现货的窗口）照常和其他图对齐；
                # 接了周末合约的不拼（周末那段已经连上了）
                item["compress"] = session_only and not item["weekend"] and has_gap([p[0] for p in pts], step)
                if item["fill"]:
                    item["proxy"], item["beta_bp"] = ind.proxy, round(beta, 1) if beta is not None else None
                last_kind = int(kinds[inwin].iloc[-1])
                item["value"] = float(win.iloc[-1])
                item["value_implied"] = last_kind != REAL
                item["value_weekend"] = last_kind == WEEKEND_FILL
                item["base"] = ref
                item["change"] = change(ind.kind, float(win.iloc[-1]), ref)
                if not item["value_implied"]:
                    t = win.index[-1].to_pydatetime()
                    last_ts = t if last_ts is None or t > last_ts else last_ts
        groups.setdefault(ind.group, []).append(item)
    top = [g for name in TOP_GROUPS if (g := i18n.t(name)) in groups]
    groups = {g: groups[g] for g in dict.fromkeys([*top, *groups])}
    out = {"start": start.isoformat(), "end": end.isoformat(), "start_local": shift(start, tz), "end_local": shift(end, tz),
           "step_minutes": step, "data_until": last_ts.isoformat() if last_ts else None,
           "groups": [{"name": g, "items": items} for g, items in groups.items()], "weekend": None, "reopen": None}
    if weekend is not None:
        out["weekend"] = closure_info(weekend, end, tz)
    if reopen is not None and note_of:
        out["reopen"] = closure_info(reopen, end, tz)
    return out


def closure_info(c: "Closure", end: datetime, tz) -> dict[str, Any]:
    """页面上说明这段休市：休市前收盘、重开（美东周日 20:00 的美股夜盘）、是不是还在休市（窗口终点还没到重开）。"""
    return {"first": c.first.isoformat(), "last": c.last.isoformat(), "days": len(c.days),
            "last_close": c.last_close.isoformat(), "reopen": c.reopen.isoformat(),
            "last_close_local": shift(c.last_close, tz), "reopen_local": shift(c.reopen, tz), "closed": end < c.reopen}


# ───────── 谁动了 ─────────


def five_min_changes(close: pd.Series, kind: str) -> np.ndarray:
    """不重叠的 5 分钟变化（bp 或对数收益 %），只取相邻两个 5 分钟桶之间的（中间没成交的空档不算）。"""
    if close.empty:
        return np.array([])
    b = close.resample("5min", label="left", closed="left").last().dropna()
    if len(b) < 2:
        return np.array([])
    gaps = b.index.to_series().diff() == pd.Timedelta(minutes=5)
    v = b.to_numpy(dtype=float)
    if kind == "yield":
        d = np.diff(v) * 100
    else:
        with np.errstate(divide="ignore", invalid="ignore"):
            d = np.diff(np.log(v)) * 100
    d = d[gaps.to_numpy()[1:]]
    return d[np.isfinite(d)]


def sigma_5m(close: pd.Series, kind: str) -> float | None:
    d = five_min_changes(close, kind)
    if len(d) < 30:
        return None
    mad = float(np.median(np.abs(d - np.median(d)))) * MAD_SCALE
    return mad if mad > 0 else None


GAP_MIN_N = 5  # 估跳空的波动至少要这么多个空档（14 天里只在交易时段有数据的变量约 10 个）


def _gap_steps(close: pd.Series, kind: str) -> np.ndarray:
    """跨过空档（相邻两个有数据的 5 分钟桶隔了 gap_seconds(5) 以上：收盘到开盘、午休、周末）的变化，口径同 five_min_changes。"""
    if close.empty:
        return np.array([])
    b = close.resample("5min", label="left", closed="left").last().dropna()
    if len(b) < 2:
        return np.array([])
    jumps = (b.index.to_series().diff() > pd.Timedelta(seconds=gap_seconds(5))).to_numpy()[1:]
    v = b.to_numpy(dtype=float)
    if kind == "yield":
        d = np.diff(v) * 100
    else:
        with np.errstate(divide="ignore", invalid="ignore"):
            d = np.diff(np.log(v)) * 100
    d = d[jumps]
    return d[np.isfinite(d)]


def sigma_gap(close: pd.Series, kind: str) -> float | None:
    """每个空档的跳空有多大（MAD）：空档不到 GAP_MIN_N 个时 None（不加这一项，和以前一样）。"""
    d = _gap_steps(close, kind)
    if len(d) < GAP_MIN_N:
        return None
    return float(np.median(np.abs(d - np.median(d)))) * MAD_SCALE


def gaps_between(close: pd.Series, start: datetime, end: datetime) -> int:
    """从窗口的参照点（base_value 取的那一根）到 end，跨过了几个空档：z 的分母要加上这几次跳空的方差（审查 webdata-3）。"""
    ts0, ts1 = pd.Timestamp(start), pd.Timestamp(end)
    before = close[(close.index < ts0) & (close.index >= ts0 - pd.Timedelta(REF_LOOKBACK))]
    first = before.index[-1] if len(before) else ts0
    sub = close[(close.index >= first) & (close.index <= ts1)]
    if len(sub) < 2:
        return 0
    b = sub.index.floor("5min").unique()
    return int((pd.Series(b).diff() > pd.Timedelta(seconds=gap_seconds(5))).sum())


def traded_minutes(close: pd.Series, start: datetime, end: datetime) -> int:
    """[start, end] 里有成交的分钟数（按有数据的 5 分钟桶数 × 5 估计，1 分钟线和压缩后的 5 分钟线一样算）。"""
    win = close[(close.index > pd.Timestamp(start)) & (close.index <= pd.Timestamp(end))]
    if win.empty:
        return 0
    return 5 * int(win.index.floor("5min").nunique())


def asof_value(close: pd.Series, t: datetime, lookback: timedelta = REF_LOOKBACK) -> float | None:
    ts = pd.Timestamp(t)
    sub = close[(close.index <= ts) & (close.index >= ts - pd.Timedelta(lookback))]
    return float(sub.iloc[-1]) if len(sub) else None


def movers(store: "BarStore", settings: "Settings", calendar: "MarketCalendar | None",
           start: datetime, end: datetime) -> dict[str, Any]:
    """[start, end] 里每个变量的变化和 z 值，按 |z| 从大到小排（算不出 z 的排在最后，按变化的绝对值）。"""
    inds = indicators(settings)
    picks = {ind.key: pick_symbol(ind, calendar, start, end) for ind in inds}
    lookback = start - timedelta(days=SIGMA_DAYS)
    wanted = {s for s, _ in picks.values()} | {ind.proxy for ind in inds if ind.proxy}
    data = store.series(wanted, lookback, end)
    items: list[dict[str, Any]] = []
    for ind in inds:
        sym, fut = picks[ind.key]
        df = data.get(sym)
        if df is None or df.empty:
            continue
        real = df["close"].dropna()
        # 收益率的空档用期货折算：起点、终点落在夜里时也有值；平常的波动只用真实数据估计
        close, mark, _ = _closes(ind, sym, data)
        if close is None or close.empty:
            continue
        a = base_value(close, start)
        b = asof_value(close, end)
        if a is None or b is None:
            continue
        chg = change(ind.kind, b, a)
        if chg is None:
            continue
        sig5 = sigma_5m(real[real.index < pd.Timestamp(start)], ind.kind)
        minutes = traded_minutes(close, start, end)
        implied = False  # 起点、终点或中间用到了期货折算
        if mark is not None:
            ts0, ts1 = pd.Timestamp(start), pd.Timestamp(end)
            before = mark[mark.index < ts0]
            implied = bool(mark[(mark.index >= ts0) & (mark.index <= ts1)].any()) or bool(len(before) and before.iloc[-1])
        z = None
        if sig5 is not None and minutes > 0:
            # 分子含收盘到开盘的跳空，分母只按有成交的分钟放大 5 分钟 σ 会漏掉它：只在交易时段有数据的变量（VIX、首尔）
            # 跨收盘的窗口 z 系统性偏大。窗口里跨过几个空档，就加上几份跳空的方差（估不出来时不加）
            var = sig5 ** 2 * minutes / 5
            n_gaps = gaps_between(close, start, end)
            if n_gaps:
                # 跳空方差和数空档用同一条序列：收益率夜里用国债期货拼接，空档只剩 CME 每天约 1 小时停盘；在原始 ^TNX（只有白天）上估
                # 会把整夜跳空的方差算进每次停盘，z 被压低 7–18%（low 复查）。别的变量 close 就是 real，不受影响
                sg = sigma_gap(close[close.index < pd.Timestamp(start)], ind.kind)
                if sg is not None:
                    var += n_gaps * sg ** 2
            z = chg / math.sqrt(var)
        items.append({"key": ind.key, "name": (ind.off_hours_name or ind.name) if fut else ind.name, "group": ind.group,
                      "kind": ind.kind, "unit": ind.unit, "symbol": sym, "futures": fut,
                      "change": round(chg, 4), "z": round(z, 3) if z is not None else None,
                      "from": a, "to": b, "minutes": minutes, "proxy": ind.proxy if implied else None,
                      "holding": ind.holding, "sub_tag": sub_tag(sym) if fut else None,
                      "prefix": currency(sym) if ind.holding else None})
    # 按 |z| 排：涨得最明显和跌得最明显的都排在前面（方向看颜色）；截取前几条时不会把大跌的变量截掉
    items.sort(key=lambda x: (x["z"] is None, -abs(x["z"] if x["z"] is not None else x["change"])))
    return {"start": start.isoformat(), "end": end.isoformat(), "items": items}


daily_sigma = wk.daily_sigma  # “平常一天的波动”：和开盘前简报同一个函数（weekend.py，按交易所当地日期切、只用真实成交）


def movers_weekend(store: "BarStore", settings: "Settings", calendar: "MarketCalendar | None", closure: "Closure",
                   start: datetime, end: datetime, now: datetime | None = None) -> dict[str, Any]:
    """“周末”窗口的谁动了：只排有周末数据的变量（有周末合约、接上了的，和 24 小时交易的比特币）。
    变化：整个窗口时 = 较休市前最后一根（合约的就是 weekend_moves 的周末涨跌，已经重开的只算到重开前）；拖选一段时 = 这一段
    首尾（含合约折算的点）的变化。z = 变化 ÷ 平常一天的波动（weekend.sigmas：休市前 20 个日收益，按交易所当地日期切，只用真实成交），
    标 basis = daily；合约的标 implied。"""
    inds = indicators(settings)
    wstart = closure.last_close - WEEKEND_BEFORE
    whole = start <= wstart
    picks = {ind.key: pick_symbol(ind, calendar, wstart, max(end, wstart + timedelta(minutes=1))) for ind in inds}
    mapping, moves, perps = _weekend_context(store, settings, closure, end, picks, now)
    # 只要窗口和它前面一点（休市前的参照值）；平常一天的波动由 weekend.sigmas 自己读
    data = store.series({s for s, _ in picks.values()}, min(start, closure.last_close) - timedelta(days=1), end)
    sig = wk.sigmas(store, [s for s, _ in picks.values()], closure, {picks[i.key][0]: i.kind for i in inds})
    items: list[dict[str, Any]] = []
    for ind in inds:
        sym, fut = picks[ind.key]
        info = weekend_status(ind, sym, mapping, moves)
        df = data.get(sym)
        if info.status not in ("contract", "crypto") or df is None or df.empty:
            continue
        real = df["close"].dropna()
        if real.empty:
            continue
        close = real
        if info.status == "contract":
            perp = perps.get(info.proxy) if info.proxy else None
            if perp is None or info.move is None:
                continue
            close, _ = weekend_splice(real, perp, closure)
        if whole and info.move is not None:
            a, b = info.move.anchor, info.move.implied
            chg = info.move.pct if ind.kind != "yield" else change(ind.kind, b, a)
        else:
            a = base_value(close, closure.last_close if whole else start)
            b = asof_value(close, end)
            if a is None or b is None:
                continue
            chg = change(ind.kind, b, a)
        if chg is None:
            continue
        sd = sig.get(sym)
        z = chg / sd if sd else None
        m = info.move
        items.append({"key": ind.key, "name": (ind.off_hours_name or ind.name) if fut else ind.name, "group": ind.group,
                      "kind": ind.kind, "unit": ind.unit, "symbol": sym, "futures": fut,
                      "change": round(chg, 4), "z": round(z, 3) if z is not None else None, "basis": "daily",
                      "sigma_daily": round(sd, 4) if sd else None,
                      "from": a, "to": b, "minutes": None, "proxy": None,
                      "weekend": info.status, "contract": info.proxy, "implied": info.status == "contract",
                      "reopen_pct": round(m.reopen_pct, 4) if whole and m is not None and m.reopen_pct is not None else None,
                      "holding": ind.holding, "sub_tag": sub_tag(sym) if fut else None,
                      "prefix": currency(sym) if ind.holding else None})
    items.sort(key=lambda x: (x["z"] is None, -abs(x["z"] if x["z"] is not None else x["change"])))
    return {"start": start.isoformat(), "end": end.isoformat(), "items": items, "mode": WEEKEND}


# ───────── 对比图（双轴）：两个变量的相关与领先滞后 ─────────
# 用 5 分钟变化算，不用水平值：两条有趋势的水平线几乎总是“高度相关”（伪相关）。
# lag > 0 表示左边（a）领先：a 在 t 时刻的变化和 b 在 t + lag 的变化相关最强（a 先动、b 随后跟上）。

PAIR_STEP = 5  # 分钟
PAIR_MAX_LAG = 12  # 步：±60 分钟
PAIR_MIN_N = 30  # 两边同时有变化的 5 分钟至少这么多对才算
# 说“谁领先”要过的门槛：在 24 个非零滞后里挑最强的，是多重比较——只用 2/√n 时两条毫不相干的随机游走也有两三成会“领先”
# （审查时的蒙特卡洛）。按 Bonferroni（双侧 5% / 24 ≈ 0.0021）要求 |r| > 3.07/√n，再加上比同期大出 2/√n。
LEAD_Z = 3.07


def step_changes(close: pd.Series, kind: str, step: int = PAIR_STEP) -> pd.Series:
    """相邻两个 step 分钟桶之间的变化（收益率 bp，其余对数收益 %），索引是后一个桶的起点；隔了空档（没交易）的不算。"""
    empty = pd.Series(dtype=float, index=pd.DatetimeIndex([], tz="UTC"))  # 空的也要是时间索引：lagged_corr 要平移它
    if close.empty:
        return empty
    b = close.resample(f"{step}min", label="left", closed="left").last().dropna()
    if len(b) < 2:
        return empty
    v = b.to_numpy(dtype=float)
    with np.errstate(divide="ignore", invalid="ignore"):
        d = np.diff(v) * 100 if kind == "yield" else np.diff(np.log(v)) * 100
    keep = np.asarray((b.index[1:] - b.index[:-1]) == pd.Timedelta(minutes=step)) & np.isfinite(d)
    return pd.Series(d[keep], index=b.index[1:][keep])


def lagged_corr(a: pd.Series, b: pd.Series, lag: int, step: int = PAIR_STEP,
                min_n: int = PAIR_MIN_N) -> tuple[float | None, int]:
    """a_t 与 b_{t + lag·step} 的相关系数和配对数（lag > 0：a 领先 b）。配对太少或一边没波动：None。"""
    if a.empty or b.empty:
        return None, 0
    sa = a.copy()
    sa.index = sa.index + pd.Timedelta(minutes=lag * step)
    j = pd.concat([sa.rename("a"), b.rename("b")], axis=1, join="inner").dropna()
    n = len(j)
    if n < min_n:
        return None, n
    x, y = j["a"].to_numpy(dtype=float), j["b"].to_numpy(dtype=float)
    if np.std(x) == 0 or np.std(y) == 0:
        return None, n
    return float(np.corrcoef(x, y)[0, 1]), n


def fmt_r(r: float) -> str:
    """相关系数的文字：+0.62 / −0.51（减号用 U+2212，和网页上其他数字一致）。"""
    return f"{r:+.2f}".replace("-", "−")


def corr_strength(r: float) -> str:
    a = abs(r)
    return i18n.t("强" if a >= 0.5 else "中等" if a >= 0.3 else "弱" if a >= 0.1 else "几乎不相关")


def lead_lag(a: pd.Series, b: pd.Series, *, step: int = PAIR_STEP, max_lag: int = PAIR_MAX_LAG,
             min_n: int = PAIR_MIN_N) -> dict[str, Any]:
    """同期相关 r（lag 0）、每个滞后的相关、最强的那个滞后，以及“领先”是否站得住（lead_min：None = 看不出谁领先）。
    站得住 = 最强的滞后不是 0，扣掉多重比较后仍显著（|r| > LEAD_Z/√n），比同期大出两倍标准误（2/√n）以上，
    且至少是“弱相关”（|r| ≥ 0.1）。flat = 配对够多、但有一边这段时间没动（算不出相关，不是配对太少）。"""
    lags = []
    for k in range(-max_lag, max_lag + 1):
        r, n = lagged_corr(a, b, k, step, min_n)
        lags.append({"lag_min": k * step, "r": None if r is None else round(r, 4), "n": n})
    zero = lags[max_lag]
    valid = [x for x in lags if x["r"] is not None]
    # 一样强时取离 0 近的：同期优先
    best = max(valid, key=lambda x: (abs(x["r"]), -abs(x["lag_min"]))) if valid else None
    lead = None
    if best is not None and zero["r"] is not None and best["lag_min"] != 0:
        se = 1 / math.sqrt(best["n"])
        if abs(best["r"]) > max(LEAD_Z * se, 0.1) and abs(best["r"]) - abs(zero["r"]) > 2 * se:
            lead = best["lag_min"]
    return {"r": zero["r"], "n": zero["n"], "best": best, "lead_min": lead, "lags": lags,
            "significant": zero["r"] is not None and abs(zero["r"]) >= 2 / math.sqrt(zero["n"]),
            "flat": zero["r"] is None and zero["n"] >= min_n}


def pair_payload(store: "BarStore", settings: "Settings", calendar: "MarketCalendar | None",
                 start: datetime, end: datetime, a_key: str, b_key: str, *,
                 a_symbol: str | None = None, b_symbol: str | None = None) -> dict[str, Any]:
    """双轴对比图下面的统计：[start, end] 里 a、b 两个变量 5 分钟变化的同期相关、领先滞后（±60 分钟），附一句结论。
    代码和趋势图一致（休市时股指换期货）：网页把图上那条线的代码传过来（a_symbol / b_symbol，只认这个变量自己的
    symbol 或 off_hours_symbol）——拖选的一段落在一个美股盘中时，按这一段挑会换成现货，和图上画的期货对不上；
    没传时按 [start, end] 挑。只用真实数据，不用收益率夜里的期货折算（那是按期货算出来的，会虚增相关）。
    不认识的 key：KeyError。"""
    inds = {ind.key: ind for ind in indicators(settings)}
    for k in (a_key, b_key):
        if k not in inds:
            raise KeyError(k)
    sides = []
    for k, want in ((a_key, a_symbol), (b_key, b_symbol)):
        ind = inds[k]
        if want and want == ind.symbol:
            sym, fut = ind.symbol, False
        elif want and ind.off_hours_symbol and want == ind.off_hours_symbol:
            sym, fut = ind.off_hours_symbol, True
        else:
            sym, fut = pick_symbol(ind, calendar, start, end)
        sides.append((ind, sym, (ind.off_hours_name or ind.name) if fut else ind.name))
    data = store.series({s for _, s, _ in sides}, start - timedelta(minutes=PAIR_STEP), end)
    changes = []
    lo, hi = pd.Timestamp(start - timedelta(minutes=PAIR_STEP)), pd.Timestamp(end)
    for ind, sym, _ in sides:
        df = data.get(sym)
        close = df["close"].dropna() if df is not None and not df.empty else pd.Series(dtype=float)
        if not close.empty:
            close = close[(close.index >= lo) & (close.index <= hi)]
        changes.append(step_changes(close, ind.kind))
    st = lead_lag(changes[0], changes[1])
    na, nb = sides[0][2], sides[1][2]
    if st["flat"]:
        flat = [n for (ind, _, n), ch in zip(sides, changes) if len(ch) and float(np.std(ch.to_numpy())) == 0]
        who = i18n.t("、").join(flat) if flat else i18n.t("有一边")
        summary = [i18n.t("{w}这段时间没有变动（{n} 对 5 分钟里一直是同一个价），算不出相关", w=who, n=st["n"])]
    elif st["r"] is None:
        summary = [i18n.t("两边同时有成交的 5 分钟只有 {n} 对（至少要 {m} 对），算不出相关：交易时段不重叠，或窗口太短",
                          n=st["n"], m=PAIR_MIN_N)]
    else:
        r = st["r"]
        a = abs(r)
        if i18n.is_en():
            strength = "strong" if a >= 0.5 else "moderate" if a >= 0.3 else "weak" if a >= 0.1 else ""
            kind = (f"{strength} {'positive' if r > 0 else 'negative'}" if strength and r != 0 else "essentially none")
            line = f"Same-time correlation {fmt_r(r)} ({kind}, {st['n']} pairs of 5-min changes"
            line += ")" if st["significant"] else "; within the margin of error, may be chance)"
        else:
            sign = "正相关" if r > 0 else "负相关" if r < 0 else ""
            line = f"同期相关 {fmt_r(r)}（{corr_strength(r)}{'' if corr_strength(r) == '几乎不相关' else sign}，{st['n']} 对 5 分钟变化"
            line += "）" if st["significant"] else "；在误差范围内，可能只是巧合）"
        summary = [line]
        best = st["best"]
        if st["lead_min"] is not None:
            first, second = (na, nb) if st["lead_min"] > 0 else (nb, na)
            summary.append(i18n.t("{a} 领先 {b} 约 {n} 分钟（那时相关 {r}，强过同期）", a=first, b=second,
                                  n=abs(st["lead_min"]), r=fmt_r(best["r"])))
        elif best is not None and best["lag_min"] != 0:
            summary.append(i18n.t("看不出谁领先：错开 {n} 分钟时相关 {r}，和同期的差别在误差以内", n=abs(best["lag_min"]),
                                  r=fmt_r(best["r"])))
        else:
            summary.append(i18n.t("看不出谁领先：同期最强"))
    return {"a": {"key": a_key, "name": na, "symbol": sides[0][1]}, "b": {"key": b_key, "name": nb, "symbol": sides[1][1]},
            "step": PAIR_STEP, "max_lag_min": PAIR_MAX_LAG * PAIR_STEP, "min_n": PAIR_MIN_N,
            "r": st["r"], "n": st["n"], "significant": st["significant"],
            "strength": corr_strength(st["r"]) if st["r"] is not None else None,
            "best": st["best"], "lead_min": st["lead_min"], "lags": st["lags"], "summary": summary}


# ───────── 收益率曲线 ─────────


def curve_payload(store: "BarStore", since: date) -> dict[str, Any]:
    df = store.curve(since)
    if df.empty:
        return {"days": [], "series": {}}
    days = [d.isoformat() for d in df.index]
    series = {t: [[d, (None if pd.isna(v) else float(v))] for d, v in zip(days, df[t])] for t in df.columns}
    if "2Y" in df.columns and "10Y" in df.columns:
        spread = (df["10Y"] - df["2Y"]) * 100
        series["2s10s"] = [[d, (None if pd.isna(v) else round(float(v), 1))] for d, v in zip(days, spread)]
    return {"days": days, "series": series}
