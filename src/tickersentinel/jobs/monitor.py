"""异动监控：每 interval_seconds 检测一次（全天候），只有出现异动才推送。

资产按“钟”分组（detect/clock.py）：美股（夜盘 / 盘前 / 盘中 / 盘后）、CME 期货、加密货币、各海外交易所。
美股夜盘（hours: 24x5）的分钟线来自 prices.overnight_bars（Hyperliquid 的股票合约，sources/prices_overnight.py），其余来自 intraday_bars。
每次检测（tick）对每一组：找出现在所在的段 → 段变了就重新估计基线（用前几个同类段，见 prepare_context）
→ 拉取这一段的分钟 K 线 → 对齐网格 → 规则检测（每个资产用自己的警报标准，config/assets.yaml）→ 冷却过滤
→ 逐条入库 → 各组都检测完后统一推送：同主题同方向的合成一条、merge_minutes 内跟着动的挂在第一条下面（jobs/merge.py），
附宏观快照 → 后台异步做归因（合成的一条归因一次），完成后以“回复”的形式追加推送。
不在交易时段的组直接跳过；一组出错不影响其他组（出错的组在本次检测结束后报错，供 App 计数告警）。

段尾补检（_tail_pass）：一段结束后的 TAIL_WINDOW 内，每次检测再取一次这一段的分钟线，有新 K 线就按收盘时刻、用这一段的 key
再检测一次（冷却照常去重），直到 K 线齐了（最后一根到收盘前一分钟）或连续 TAIL_IDLE 没有新 K 线。行情有延迟的市场
（Yahoo 的东京、期货、korea: yfinance 的首尔）每段最后一截原来永远检测不到，回放却照算；首尔收盘竞价那根（Naver 在 15:30
以后才给出）是它的特例。

推送失败（断网、飞书接口出错）时，异动照常入库、冷却照常生效（同一波异动不会被当成新的反复检测），
但 message_id 留空表示“还没送达”；之后每次检测开头都重发 RESEND_WINDOW 内没送达的（按时间，不按段 key：段尾、收盘检测
推送失败的，换段以后也补），送达就补上（标题注明“补发”），超过就放弃。
基线（β、σ、成交量画像）在每段开始时估计一次，段内不再变化（避免异动本身污染基线）。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any

import numpy as np
import pandas as pd

from tickersentinel.agents.attribution import Attributor
from tickersentinel.agents.render import render_alert, render_alert_group, sector_judgment
from tickersentinel.config import Settings, is_pseudo, is_us_symbol
from tickersentinel.detect.basket import add_baskets
from tickersentinel.detect.baseline import (
    SessionContext,
    build_session_context,
    carry_extremes,
    prev_close_from_daily,
    session_frame,
    split_ratio,
)
from tickersentinel.detect.clock import (
    EXTENDED_HOURS,
    POST_CLOSE,
    Clock,
    Segment,
    build_clock,
    clock_key,
    exchange_of,
)
from tickersentinel.detect.cooldown import AlertGate
from tickersentinel.detect.price import PriceAnomalyDetector
from tickersentinel.detect.splits import adjust_splits
from tickersentinel.market_calendar import EXPIRY_WARN_DAYS, CalendarExpired, MarketCalendar
from tickersentinel.jobs.merge import Batch, Merger
from tickersentinel.models import Alert, Message
from tickersentinel.notify.base import Notifier
from tickersentinel.sources.base import NoDataError, PriceSource, SourceError
from tickersentinel.sources.prices_naver_kr import auction_close, is_korean
from tickersentinel.storage import Storage
from tickersentinel.timeutil import ET, fmt_local, utcnow

if TYPE_CHECKING:
    from tickersentinel.sources.macro import MacroSnapshot, MacroSource

log = logging.getLogger(__name__)

RESEND_WINDOW = timedelta(minutes=30)  # 推送失败的异动，30 分钟内持续重发；再晚就没有时效了
NO_BARS_GRACE = timedelta(minutes=15)  # 段开始这么久以内一根 K 线都没有不算检测失败（首尔盘后 15:30 开始、NXT 15:40 才有成交）
# 行情本身有延迟的组，宽限再加上延迟（no_bars_grace）：Yahoo 的海外分钟线开盘后约 20 分钟才有第一根（东京原来每天开盘
# 推一条“连续失败 5 次”，2026-12 实盘核查），CME 期货延迟 10–15 分钟。美股、UTC（加密货币）、Naver 的首尔是实时的
FEED_DELAY = {"cme": timedelta(minutes=15), "exchange": timedelta(minutes=20)}
# 收盘价由收盘集合竞价决定、竞价结果在收盘时刻才出来的交易所（Naver 把它记在收盘前一分钟，sources/prices_naver_kr.splice）：
# 正规时段结束后等这根 K 线（K 线的时刻不变、只是价格换了，所以按“竞价那根出来没有”判断，不按有没有新 K 线），
# 出来后按收盘时刻对正规时段再检测一次（回放本来就会检测它）
CLOSING_AUCTION = {"XKRX"}
CLOSE_PASS_WINDOW = timedelta(minutes=10)  # 首尔竞价那根最多等这么久
TAIL_WINDOW = timedelta(minutes=30)  # 段结束后最多再看这么久（Yahoo 的海外分钟线延迟约 20 分钟、期货 10–15 分钟）
TAIL_IDLE = timedelta(minutes=5)  # 段结束后连续这么久没有新 K 线：这个来源就到这里了（Yahoo 首尔止于 14:59），不再看
POST_REF_WAIT = timedelta(minutes=30)  # 首尔盘后：等收盘竞价 K 线当参照价最多这么久；之后改用（那时已更新的）日线当天那一行
# 段开始那一次取数出了问题（日线 / 夜盘 / 某些代码取不到）估出来的上下文是降级的：过 DEGRADED_RETRY 重估一次，之后间隔翻倍
# （最长 DEGRADED_RETRY_MAX），前 DEGRADED_TRIES 次（5+10+20+40+60+60 分钟，约 3 个多小时）记警告；之后每 DEGRADED_RETRY_MAX
# 重估一次直到这一段结束（CME / UTC 一段 23 个小时，审查 detect-3），只记 debug；恢复了就换掉（审查 monitor-1）
DEGRADED_RETRY = timedelta(minutes=5)
DEGRADED_RETRY_MAX = timedelta(minutes=60)
DEGRADED_TRIES = 6
# 每一组（每个钟）一次检测最多用多久：一组的数据源挂住（2026-12-17 夜盘的 Hyperliquid 连不上）时只放弃这一组，
# 别的市场照常检测。段开始要估基线（日线 + 前几段分钟线）的给得宽一些；超时的组下一次排到最后（App.job_timeout 是整轮的兜底）
GROUP_TIMEOUT = 90.0
GROUP_PREPARE_TIMEOUT = 180.0


@dataclass
class MonitorGroup:
    """同一个钟的一组资产。基准 / 同业只用来做板块拆分和同业对比，不单独检测。

    每只股票用自己主题的基准（benchmarks，可能是同业篮子 basket:<主题>）和同业（peers）；
    benchmark 是全组共用的基准（benchmarks 里没有的股票用它，例如命令行临时指定的代码）。"""

    key: str
    clock: Clock
    symbols: list[str]
    benchmark: str | None = None
    others: list[str] = field(default_factory=list)
    prepost: bool = False  # 拉分钟线时要不要带盘前盘后（美股盘前 / 盘后段需要）
    hours: dict[str, str] = field(default_factory=dict)  # 美股、首尔：symbol → regular / extended / 24x5（首尔没有 24x5）
    night: bool = False  # 有没有要盯夜盘的（hours: 24x5）：拉分钟线时并上夜盘的
    benchmarks: dict[str, str | None] = field(default_factory=dict)  # 股票 → 自己主题的基准
    peers: dict[str, list[str]] = field(default_factory=dict)  # 股票 → 同期对比的代码（同一个钟的）
    baskets: dict[str, list[str]] = field(default_factory=dict)  # 篮子伪代码 → 成分
    basket_tz: Any = ET  # 篮子按哪个时区的日期划分交易日（海外交易所用当地时区）
    basket_roll: time | None = None  # 当地这个时刻以后的 K 线算下一个交易日（美股夜盘：20:00，detect/basket.trade_days）

    @property
    def fetch(self) -> list[str]:
        """要从数据源取的代码：篮子换成它的成分（篮子本身由成分算出来，见 detect/basket.py）。"""
        out: list[str] = []
        for s in [*self.symbols, self.benchmark, *self.benchmarks.values(), *self.others,
                  *(p for ps in self.peers.values() for p in ps)]:
            if not s:
                continue
            for x in self.baskets.get(s, [s]):
                if x not in out and x not in self.baskets:
                    out.append(x)
        for members in self.baskets.values():
            out += [m for m in members if m not in out]
        return out

    @property
    def derived(self) -> list[str]:
        """由成分算出来的篮子伪代码。"""
        return list(self.baskets)

    def active(self, seg: Segment) -> list[str]:
        """这一段要检测的资产：美股、首尔只设了 regular 的，盘前盘后不检测；夜盘只盯 24x5 的。"""
        if seg.kind == "night":
            return [s for s in self.symbols if self.hours.get(s) == "24x5"]
        if seg.kind in ("pre", "post"):
            return [s for s in self.symbols if self.hours.get(s) in ("extended", "24x5")]
        return list(self.symbols)


def build_groups(settings: Settings, calendar: MarketCalendar) -> list[MonitorGroup]:
    """按钟分组；每只股票的基准、同业来自它的主题（config/themes/）。"""
    u = settings.universe
    by_key: dict[str, list[str]] = {}
    for inst in u.monitored:
        by_key.setdefault(clock_key(inst.asset_class, inst.symbol), []).append(inst.symbol)
    groups = []
    for key, syms in by_key.items():
        if key == "us":
            hours = {s: settings.hours_for(s) for s in syms}
            extended = any(h in ("extended", "24x5") for h in hours.values())
            night = any(h == "24x5" for h in hours.values()) and settings.sources.night.provider != "none"
            if not night:  # 没有夜盘行情：24x5 当 extended 用
                hours = {s: ("extended" if h == "24x5" else h) for s, h in hours.items()}
            benchmarks = {s: u.benchmark_for(s) for s in syms}
            peers = {s: [p for p in u.peers_for(s) if is_us_symbol(p)] for s in syms}
            baskets = {b: u.basket_members(b) for b in benchmarks.values() if b and u.basket_members(b)}
            groups.append(MonitorGroup(key, build_clock(key, calendar, extended=extended, overnight=night), syms,
                                       prepost=extended, hours=hours, benchmarks=benchmarks, peers=peers,
                                       baskets=baskets, night=night, basket_roll=POST_CLOSE))
        else:
            # 海外交易所：同一交易所的同业一起拉，异动时看同期涨跌（例如首尔的 SK海力士 对比 三星电子）；
            # 夜间信号篮子（night:<主题>:<交易所>）由成分算出来，成分相对篮子算“单独大动”
            exch = key not in ("cme", "utc")
            # 首尔的盘前盘后（hours: extended，见 detect/clock.EXTENDED_HOURS）；24x5 对海外股票就是 extended
            hours = {s: ("extended" if settings.hours_for(s) == "24x5" else settings.hours_for(s)) for s in syms} \
                if exch and key in EXTENDED_HOURS else {}
            extended = any(h == "extended" for h in hours.values())
            clock = build_clock(key, calendar, extended=extended)
            peers = {s: ([p for p in u.peers_for(s) if exchange_of(p) == key] if exch else []) for s in syms}
            benchmarks = {s: (u.benchmark_for(s) if exch else None) for s in syms}
            codes = {*(b for b in benchmarks.values() if b), *(s for s in syms if is_pseudo(s))}
            baskets = {c: u.basket_members(c) for c in codes if u.basket_members(c)}
            tz = getattr(getattr(clock, "calendar", None), "tz", ET)
            groups.append(MonitorGroup(key, clock, syms, peers=peers, benchmarks=benchmarks, baskets=baskets,
                                       basket_tz=tz, prepost=extended, hours=hours))
    return groups


US_NIGHT_START, US_NIGHT_END = time(20, 0), time(4, 0)  # 美股夜盘（美东），和 detect/clock.py、market_calendar.night_window 一致


def drop_us_night(bars: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    """白天那一路（intraday_bars）里美股落在夜盘时段（美东 20:00–04:00）的 K 线去掉，原地改、返回同一个对象（保留 Bars.failed）。
    为什么（2026-12-23）：美股 23 小时交易以后 Alpaca SIP 夜里也有 K 线了，Yahoo 出错走 Alpaca 兜底时，白天这一路会带出夜盘的正股成交；
    merge_bars 同一分钟以白天的为准，估基线的前几晚就悄悄换成了正股、和 Hyperliquid 合约混在一起（量的单位差几十倍）。
    夜盘只认 overnight_bars（Hyperliquid）。Yahoo 夜里本来就没有 K 线，正常时这一步什么都不做。"""
    for sym, df in list(bars.items()):
        if df is None or df.empty or not is_us_symbol(sym):
            continue
        hours = df.index.tz_convert(ET).hour
        night = (hours >= US_NIGHT_START.hour) | (hours < US_NIGHT_END.hour)
        if night.any():
            bars[sym] = df[~night]
    return bars


def merge_bars(day: dict[str, pd.DataFrame], night: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    """白天和夜盘的分钟线并成一份（时段不重叠；session_frame 会按段切开）。"""
    out = dict(day)
    for sym, df in night.items():
        if df is None or df.empty:
            continue
        both = pd.concat([out[sym], df]) if sym in out and not out[sym].empty else df
        out[sym] = both[~both.index.duplicated(keep="first")].sort_index()
    return out


async def fetch_bars(prices: PriceSource, symbols: list[str], start: datetime, end: datetime | None, *,
                     prepost: bool, night: bool, problems: list[str] | None = None) -> dict[str, pd.DataFrame]:
    """一段时间里的分钟线：白天（含盘前盘后）走 intraday_bars；night=True 时并上夜盘的（overnight_bars）。
    夜盘的数据源出错只少了夜盘，不影响白天的（problems 给了时记一笔：估基线用的就是降级的数据）。"""
    bars = await prices.intraday_bars(symbols, start=start, end=end, prepost=prepost)
    if night:  # 只有并夜盘的美股组要去掉：别的组（CME 的 ZQ*.CBT 这类 is_us_symbol 也认的代码）夜里的 K 线是它自己的交易时段
        drop_us_night(bars)
    failed = dict(getattr(bars, "failed", None) or {})
    if night:
        try:
            nb = await prices.overnight_bars(symbols, start=start, end=end)
            if nf := getattr(nb, "failed", None):  # 个别合约没取到（审查 prices-6）：只少了它们的夜盘
                log.warning("取夜盘行情：%s 失败", "、".join(sorted(nf)))
                if problems is not None:
                    problems.append("夜盘行情取不到：" + "、".join(sorted(nf)))
            bars = merge_bars(bars, nb)
        except SourceError as exc:
            log.warning("取夜盘行情失败：%s", exc)
            if problems is not None:
                problems.append("夜盘行情取不到")
    if problems is not None and failed:
        problems.append("分钟线取数失败：" + "、".join(sorted(failed)))
    return bars


def close_before(df: pd.DataFrame | None, t: datetime) -> float | None:
    """t 之前（不含 t 那一分钟）最后一根 K 线的收盘：t 是收盘时刻时，就是收盘前最后一分钟的价（t 那一根已经是盘后）。"""
    if df is None or df.empty:
        return None
    c = df["close"].dropna()
    c = c[(c.index < pd.Timestamp(t)) & (c > 0)]
    return float(c.iloc[-1]) if len(c) else None


def skipped_baskets(baskets: dict[str, list[str]], bars: dict[str, pd.DataFrame], seg: Segment,
                    seen: set[str]) -> set[str]:
    """这一次缺了成分的篮子（审查 monitor-9）：行情源报了取数失败的（Bars.failed），或这一段里已经出现过、这一次又没有的
    成分（每次都从段开始取，出现过就不会消失：是这一次没取到，不是还没成交）。按剩下的成分算，篮子就成了“剩下几只的平均”，
    而参照价和基线是按全部成分估的——首尔两只的夜间篮子少了一只，就是另一只自己的涨跌，会推出数字错误的假异动。
    还没成交过的成分照旧不计入（盘前盘后稀疏的成分，见 detect/basket.py）。会更新 seen。"""
    failed = set(getattr(bars, "failed", None) or {})
    members = {m for ms in baskets.values() for m in ms}
    present = set()
    for m in members:
        df = bars.get(m)
        if df is not None and not df.empty and ((df.index >= seg.open) & (df.index < seg.close)).any():
            present.add(m)
    missing = (members & failed) | ((seen & members) - present)
    seen |= present
    return {code for code, ms in baskets.items() if missing & set(ms)}


def retry_delay(retries: int) -> timedelta:
    """降级的上下文第 retries+1 次重估要等多久（从上一次估计算起）。用完 DEGRADED_TRIES 次以后一直是 DEGRADED_RETRY_MAX
    （指数封顶：一段 20 多个小时、每小时重估一次，2 ** retries 不能大到 timedelta 溢出）。"""
    return min(DEGRADED_RETRY * (2 ** min(retries, DEGRADED_TRIES)), DEGRADED_RETRY_MAX)


def closing_auction(settings: Settings, group: "MonitorGroup") -> bool:
    """这一组的收盘价要等收盘竞价的 K 线（首尔 + Naver 行情：竞价 15:30 才出结果，Naver 把它记在 15:29）。"""
    return group.key in CLOSING_AUCTION and settings.sources.prices.korea == "naver"


def no_bars_grace(settings: Settings, group: "MonitorGroup") -> timedelta:
    """这一组段开始多久以内一根 K 线都没有不算检测失败：NO_BARS_GRACE 加上这一组行情的延迟（FEED_DELAY）。"""
    if group.key in ("us", "utc") or closing_auction(settings, group):  # closing_auction：首尔 + Naver（实时）
        return NO_BARS_GRACE
    return NO_BARS_GRACE + FEED_DELAY["cme" if group.key == "cme" else "exchange"]


def day_close(df: pd.DataFrame | None, day) -> float | None:
    """日线里 day 那一行的收盘价。"""
    if df is None or df.empty or "close" not in df:
        return None
    c = df["close"].dropna()
    c = c[c.index.date == day]
    return float(c.iloc[-1]) if len(c) else None


def basket_refs(baskets: dict[str, list[str]], refs: dict[str, float], daily: dict[str, pd.DataFrame],
                day) -> dict[str, float]:
    """篮子的参照价：成分参照价较昨收的平均 × 100（与篮子分钟线同一口径）。"""
    out = {}
    for code, members in baskets.items():
        rel = [refs[m] / pc for m in members if m in refs and (pc := prev_close_from_daily(daily.get(m), day))]
        if rel:
            out[code] = 100.0 * sum(rel) / len(rel)
    return out


def last_bar(frames: dict[str, pd.DataFrame]) -> datetime | None:
    """session_frame 对齐后的几张表里，最后一根真实 K 线的时刻（段尾补检判断“有没有新 K 线”）。"""
    out = None
    for f in frames.values():
        n = f.attrs.get("n_obs", 0)
        if n:
            t = f.index[n - 1].to_pydatetime()
            out = t if out is None or t > out else out
    return out


def asof_close(df: pd.DataFrame | None, t: datetime) -> float | None:
    """t 那一刻的价：t 之前最后一根 K 线的收盘（不含 t 那一根——K 线的 index 是那一分钟的起点，t 那一根已经属于下一段）。
    实盘取数本来就不含 t；回放、走势图传进来的是整段分钟线，原来 <= 会取到本段第一根的收盘，UTC 0 点那一分钟的跳空
    回放看不到（审查 monitor-8）。与 close_before 相同。"""
    return close_before(df, t)


def repair_daily(group: MonitorGroup, seg: Segment, intraday: dict[str, pd.DataFrame],
                 daily: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    """日线缺了 seg 的上一个交易日那一行时，用那天收盘前最后一根分钟价补上（返回新的字典，不改调用方的）。
    参照价按日线取“seg.day 之前的最后一个收盘”：缺了那一行就取到更早一天，全天累计会把两天的涨跌算成一天
    （2026-11-21 实测：Yahoo 把 SNDK 11-20 的收盘记成 NaN，那一行被丢掉，周一盘前的“昨收”会是 11-19 拆股前的 94.39，
    实际 79.3）。补在日线里（不只改参照价）：同业篮子的分钟线、篮子的参照价、β 也都用这份日线（审查 S-3）。
    官方日线（Alpaca）开着时缺的那一行多半已经补上（prices_routing.apply_official_closes；除权日当晚“今天”那一行不补，
    靠这里）。分钟线要先按拆股换算过（adjust_splits）。"""
    cal = getattr(group.clock, "calendar", None)
    if not isinstance(cal, MarketCalendar) or not daily:
        return daily
    try:
        prev = cal.previous_session(seg.day)
    except Exception:  # noqa: BLE001 - 日历判断不了就不动
        return daily
    out = dict(daily)
    for sym, df in daily.items():
        if df is None or df.empty or "close" not in df or is_pseudo(sym):
            continue
        c = df["close"].dropna()
        before = c[c.index < pd.Timestamp(seg.day)]
        if before.empty or before.index[-1].date() >= prev.day:
            continue
        bars = intraday.get(sym)
        if bars is None or bars.empty:
            continue
        bars = bars[(bars.index >= prev.open) & (bars.index < prev.close)]  # 收盘前最后一根（收盘那一刻起是盘后）
        v = asof_close(bars, prev.close)
        if not v:
            continue
        row = {col: np.nan for col in df.columns}
        row.update({"close": v, **({"adj_close": v} if "adj_close" in df.columns else {}),
                    **({"splits": float(dict(df.attrs.get("splits") or {}).get(prev.day, 0.0))} if "splits" in df.columns else {})})
        fixed = pd.concat([df, pd.DataFrame([row], index=[pd.Timestamp(prev.day)])]).sort_index()
        fixed.attrs = dict(df.attrs)
        out[sym] = fixed
        log.warning("%s：日线缺了 %s 的收盘（只到 %s），用那天收盘前最后一根分钟价 %.4g 补上",
                    sym, prev.day, before.index[-1].date(), v)
    return out


async def prepare_context(settings: Settings, group: MonitorGroup, seg: Segment, prices: PriceSource,
                          intraday: dict[str, pd.DataFrame] | None = None,
                          daily: dict[str, pd.DataFrame] | None = None, now: datetime | None = None) -> SessionContext:
    """估计一段的基线：前 sigma_lookback_sessions 个同类段的分钟数据算 σ 和成交量画像，日线算 β；再定参照价。
    intraday / daily 可以由调用方一次取好传进来（回放）；now：实盘这一次检测的时刻（记下这一段已经见过的篮子成分）。"""
    cfg = settings.monitor.price
    prior = group.clock.previous(seg, cfg.sigma_lookback_sessions)
    fetch = group.fetch
    earlier = group.clock.same_key_before(seg) if hasattr(group.clock, "same_key_before") else []
    fetched = intraday is None  # 调用方传进来的（回放）已经按拆股换算过
    problems: list[str] = []  # 降级的原因（ctx.degraded）：实盘过几分钟重估
    seen: set[str] = set()
    if intraday is None:
        start = min([g.open for g in [*prior, *earlier]], default=None)
        # 有篮子、段已经开始（重启、热更新、换段后第一次）：分钟线一直取到 now，这一段里已经有 K 线的成分记进 basket_seen，
        # 这一次检测取不到它就知道是缺了（审查 detect-1：原来 basket_seen 空着，第一次检测就缺成分会推出数字错误的篮子异动）；
        # 这一段的 K 线只用来记“见过”，随后切掉：估计照旧只用 seg.open 以前的（不前视）
        end = now if now is not None and group.baskets and start is not None and now > seg.open else seg.open
        intraday = (await fetch_bars(prices, fetch, start, end, prepost=group.prepost, night=group.night,
                                     problems=problems)
                    if start is not None else {})
        if start is not None and (lost := [s for s in fetch if intraday.get(s) is None
                                           or not (intraday[s].index < seg.open).any()]):
            problems.append("没有历史分钟线：" + "、".join(lost))  # 好几天的分钟线一根都没有：多半是这一次没取到
        if end > seg.open:
            members = {m for ms in group.baskets.values() for m in ms}
            seen = {m for m in members if (df := intraday.get(m)) is not None and not df.empty
                    and ((df.index >= seg.open) & (df.index < seg.close)).any()}
            intraday = {s: df[df.index < seg.open] for s, df in intraday.items()}
    stocks = [s for s in fetch if group.key not in ("cme", "utc")]
    if daily is None:
        daily = {}
        if stocks:
            try:
                daily = await prices.daily_bars(stocks, lookback_days=cfg.beta_lookback_days + 10)
            except Exception as exc:  # 没有日线：β 用默认值，参照价退回分钟线
                log.warning("取日线失败（%s 组）：%s", group.key, exc)
                problems.append("日线取不到")
            else:  # 组合行情源一路出错只返回另一路的（审查 round6 R1）：同样是降级，过几分钟重估
                if failed := getattr(daily, "failed", None):
                    problems.append("日线取数失败：" + "、".join(sorted(failed)))
    if fetched and daily:  # 前几段的分钟线是现取的历史（不按拆股换算）：除权日后几天里估 σ、算篮子、带高低点前先换成新价格
        intraday = adjust_splits(intraday, daily)
    if daily and seg.kind not in ("post", "cme", "utc"):  # 参照价按日线取的几段：日线缺了上一个交易日就用分钟价补上
        daily = repair_daily(group, seg, intraday, daily)
    if group.baskets:  # 同业 / 夜间篮子：由成分的分钟线 / 日线算出来，日线按这一段的交易日对齐到“昨收 = 100”
        intraday, daily = add_baskets(group.baskets, intraday=intraday, daily=daily, anchor=seg.day,
                                      tz=group.basket_tz, roll=group.basket_roll)
    targets = [*fetch, *group.derived]
    refs: dict[str, float] | None = None
    provisional: set[str] = set()
    if seg.kind == "post":
        # 盘后：参照当天收盘（日线有当天就用日线的官方收盘，否则用分钟线收盘那一刻）。
        # 首尔（Naver）例外：段开始时 Yahoo 日线当天那一行还是延迟 20 分钟的盘中价，官方收盘取 KRX 收盘竞价那根 K 线；
        # 还没出来的先用日线 / 分钟线顶着、记为临时（ctx.provisional），检测时再换（IntradayMonitor._settle_refs）
        auction = closing_auction(settings, group)
        refs = {}
        if auction and seg.ref_at is not None:
            refs.update({s: v for s in fetch if (v := auction_close(intraday.get(s), seg.ref_at)) is not None})
        for s in targets:
            if s not in refs and (v := day_close(daily.get(s), seg.day)):
                refs[s] = v
                if auction and is_korean(s):
                    provisional.add(s)
        missing = [s for s in fetch if s not in refs]
        if missing and seg.ref_at is not None:  # 日线还没有当天：用收盘前最后几分钟的分钟线
            end = seg.ref_at + timedelta(minutes=1) if auction else seg.ref_at  # 首尔：带上收盘那一分钟（竞价结果）
            try:
                last = await prices.intraday_bars(missing, start=seg.ref_at - timedelta(minutes=30), end=end)
            except Exception as exc:
                log.warning("取当天收盘价失败：%s", exc)
                last = {}
            for s in missing:
                if auction and (v := auction_close(last.get(s), seg.ref_at)) is not None:
                    refs[s] = v
                elif v := asof_close(last.get(s), seg.ref_at):
                    refs[s] = v
                    if auction and is_korean(s):
                        provisional.add(s)
            for code, v in basket_refs(group.baskets, refs, daily, seg.day).items():
                refs.setdefault(code, v)
        if auction:  # 篮子跟着成分走：成分换成了竞价收盘，篮子也要按成分重算
            for code, members in group.baskets.items():
                if (v := basket_refs({code: members}, refs, daily, seg.day).get(code)) is not None:
                    refs[code] = v
                if any(m in provisional for m in members):
                    provisional.add(code)
    elif seg.kind in ("cme", "utc") and seg.ref_at is not None:
        # 期货 / 加密货币：上一段结束那一刻的分钟价（日线在期货换月时是另一个合约，不能用）
        refs = {s: v for s in fetch if (v := asof_close(intraday.get(s), seg.ref_at))}
    elif seg.ref_at is not None:
        # 参照价按日线取“seg.day 之前的最后一个收盘”的几段（盘前 / 盘中 / 夜盘 / 海外交易所）：日线取不到的代码，
        # 退回 ref_at（上一个交易日收盘）之前最后一根分钟价。不能让 build_session_context 退回“前一个同类段的最后一根”：
        # 盘前那是昨天 09:29 的价、夜盘是前一晚 03:59 的价，中间隔着一整个交易日的涨跌（审查 monitor-1）
        wanted = list(dict.fromkeys([*targets, *([group.benchmark] if group.benchmark else [])]))
        lacking = [s for s in wanted if prev_close_from_daily(daily.get(s), seg.day) is None]
        if lacking:
            refs = {s: v for s in wanted if (v := prev_close_from_daily(daily.get(s), seg.day))}
            back = {s: v for s in lacking if not is_pseudo(s) and (v := close_before(intraday.get(s), seg.ref_at))}
            refs.update(back)
            if back:
                problems.append("参照价用的是收盘前最后一分钟的价（日线缺）：" + "、".join(back))
    watch = group.active(seg)
    ctx = build_session_context(
        session=seg, prior_sessions=prior, intraday=intraday, daily=daily, watchlist=watch,
        benchmark=group.benchmark, others=[s for s in targets if s not in group.symbols],
        cfg=cfg, prev_close=refs, benchmarks={s: group.benchmarks.get(s, group.benchmark) for s in watch},
        peers={s: group.peers[s] for s in watch if s in group.peers},
    )
    if group.baskets:  # 检测时把当段的分钟线算成篮子要用成分的日线（取每个交易日的昨收）
        ctx.basket_daily = {m: daily[m] for ms in group.baskets.values() for m in ms if m in daily}
    ctx.provisional = {s for s in provisional if s in ctx.prev_close}
    if earlier:  # 同一个参照价的更早几段（夜盘 ← 盘后；盘前 ← 盘后、夜盘；盘中 ← 再加盘前）的最高 / 最低点
        carried = targets
        if group.key != "us" and group.hours:  # 首尔：只盯正规时段的（如夜间信号三星）不带上盘前盘后的高低点，和接 Naver 以前一样
            carried = [s for s in targets if s not in group.symbols or group.hours.get(s, "regular") != "regular"]
        splits = {s: r for s in carried if (r := split_ratio(daily.get(s), seg.day))}
        ctx.carry = carry_extremes(intraday, carried, earlier, refs=ctx.prev_close, splits=splits)
    if noref := [s for s in watch if s not in ctx.prev_close]:
        problems.append("没有参照价（全天累计不检测）：" + "、".join(noref))
    ctx.degraded = list(dict.fromkeys(problems))
    ctx.basket_seen = seen
    return ctx


# 日历不收录节假日的钟（detect/clock.py 的 CME、UTC）：整段没有 K 线多半是休市，不算检测失败（审查 monitor-7）
UNLISTED_HOLIDAY_SEGMENTS = frozenset({"cme", "utc"})

class IntradayMonitor:
    def __init__(self, settings: Settings, calendar: MarketCalendar, prices: PriceSource, storage: Storage,
                 notifier: Notifier, attributor: Attributor, macro: "MacroSource | None" = None):
        self.settings = settings
        self.calendar = calendar
        self.prices = prices
        self.storage = storage
        self.notifier = notifier
        self.attributor = attributor
        self.macro = macro
        self.cfg = settings.monitor.price
        self.groups = build_groups(settings, calendar)
        rules = {i.symbol: settings.rules_for(i.symbol) for i in settings.universe.monitored}
        self.detector = PriceAnomalyDetector(self.cfg, rules)
        self.gate = AlertGate(self.cfg)
        self.merger = Merger(settings.monitor.merge_minutes)  # 同主题同方向一起异动时合并推送
        self.ctx: dict[str, SessionContext] = {}  # 组 → 当前段的上下文
        self._gen = 0  # 分组的代数：reload 一次加一，正在估计的旧上下文估完不写回
        self._restored: set[str] = set()  # 已从数据库恢复过冷却状态的段 key
        self._ending: dict[str, SessionContext] = {}  # 组 → 刚结束、还在做段尾补检的那一段（_tail_pass）
        self._tailed: dict[str, tuple] = {}  # 组 → 段尾补检已经做完的那一段（kind, open）
        self._tail_new: dict[str, tuple] = {}  # 组 → (段尾补检的那一段, 上一次看到新 K 线的时刻)
        self._no_bars: dict[str, tuple] = {}  # 组 → 已经记过“整段没有 K 线（休市？）”的那一段（kind, open）
        self._expired: dict[str, CalendarExpired] = {}
        self._slow: set[str] = set()  # 上一次检测超时的组：下一次排到最后，别的组先做
        self._now: datetime | None = None  # 这一次检测的时刻  # 组 → 交易日历已到期（升级 exchange_calendars 重启前不再检测）
        self._tasks: set[asyncio.Task] = set()
        self._partial_errors: list[SourceError] = []  # 这一次检测里要检测的持仓取数失败的组（tick 最后抛出）
        self._lock = asyncio.Lock()

    def reload(self) -> None:
        """监控范围变了（tsen scope / 飞书 /scope / 改了配置文件）：重建分组和检测参数，下一次检测重新估计基线。
        冷却状态保留（同一波异动不会因为重载再推一次）。"""
        self.groups = build_groups(self.settings, self.calendar)
        rules = {i.symbol: self.settings.rules_for(i.symbol) for i in self.settings.universe.monitored}
        self.detector = PriceAnomalyDetector(self.cfg, rules)
        # 刚结束、还在段尾补检的那一段留下来做完（审查 M-2：补检期间确认 /scope，那一段最后一截就永远检测不到了）
        now = utcnow()
        ended = {k: c for k, c in self._ending.items() if c.session.close <= now}
        ended.update({k: c for k, c in self.ctx.items() if c.session.close <= now})
        self.ctx = {}
        self._ending = ended
        self._gen += 1

    def describe(self) -> list[str]:
        """启动消息里的一行行说明：每组盯什么、什么时段。"""
        names = {"us": "美股", "cme": "期货（CME，美东 18:00–次日 17:00）", "utc": "加密货币（全天）",
                 "XKRX": "首尔交易所（美东约 20:00–02:30）", "XTKS": "东京交易所（美东约 20:00–02:30）",
                 "XHKG": "香港交易所", "XTAI": "台湾交易所", "XSHG": "上海 / 深圳交易所（美东约 21:30–03:00）"}
        out = []
        for g in self.groups:
            if g.key == "us":
                spans = {"24x5": "24 小时（美东周日 20:00 到周五 20:00，夜盘用 Hyperliquid 的合约价）",
                         "extended": "盘前 + 盘中 + 盘后（美东 04:00–20:00）", "regular": "常规时段"}
                for h in ("24x5", "extended", "regular"):
                    if syms := [s for s in g.symbols if g.hours.get(s, "regular") == h]:
                        out.append(f"{names['us']} {'、'.join(syms)}：{spans[h]}")
            elif ext := [s for s in g.symbols if g.hours.get(s) == "extended"]:
                rest = [s for s in g.symbols if s not in ext]
                note = ("" if self.settings.sources.prices.korea == "naver"
                        else "；行情源是 yfinance，没有盘前盘后的数据，要 sources.prices.korea: naver")
                out.append(f"{names.get(g.key, g.key)} {'、'.join(ext)}：盘前 + 正规时段 + 盘后（当地 08:00–20:00，"
                           f"美东约 18:00–06:00{note}）" + (f"；{'、'.join(rest)}：正规时段" if rest else ""))
            else:
                out.append(f"{names.get(g.key, g.key + ' 交易时段')} {'、'.join(g.symbols)}")
        return out

    async def prepare(self, group: MonitorGroup, seg: Segment, *, gen: int | None = None,
                      previous: SessionContext | None = None) -> SessionContext:
        """段开始时估计基线，并从数据库恢复这一段的冷却状态（重启不重复推送）。
        gen：调用方（tick）开始时的分组代数，估计期间（或这一轮更早的时候）热更新过就不写回；
        previous：同一段降级的上下文，这次是重估（_reestimate），带上它看到过的 K 线、重估了几次。"""
        gen = self._gen if gen is None else gen
        ctx = await prepare_context(self.settings, group, seg, self.prices, now=self._now or utcnow())
        ctx.estimated_at = self._now or utcnow()
        if previous is not None and previous.session == seg:
            ctx.retries = previous.retries + 1
            ctx.last_bar = previous.last_bar
            ctx.basket_seen |= previous.basket_seen
        if seg.key not in self._restored:
            self.gate.restore(self.storage.alerts_for_gate(seg.key), seg.key)
            self._restored.add(seg.key)
        if gen == self._gen:  # 估计期间监控范围热更新了（飞书 /scope 确认）：按旧分组估的不写回，下一次检测重估
            self.ctx[group.key] = ctx
        for b in ctx.baselines.values():
            log.info("基线（%s %s）%s", seg.key, seg.kind, b.describe())
        if ctx.degraded:
            more = (f"{retry_delay(ctx.retries).total_seconds() / 60:.0f} 分钟后重估" if ctx.retries < DEGRADED_TRIES
                    else f"已重估 {ctx.retries} 次，之后每 {DEGRADED_RETRY_MAX.total_seconds() / 60:.0f} 分钟重估一次，直到这一段结束")
            # 警告只记前 DEGRADED_TRIES 次和用完那一次；之后每小时一次的重估只记 debug（CME / UTC 一段 20 多个小时）
            level = logging.WARNING if ctx.retries <= DEGRADED_TRIES else logging.DEBUG
            log.log(level, "%s 组 %s 段的基线是降级估计的（%s），%s", group.key, seg.kind, "；".join(ctx.degraded), more)
        elif previous is not None:
            log.info("%s 组 %s 段的基线重估后恢复正常（第 %d 次重估）", group.key, seg.kind, ctx.retries)
        return ctx

    def _retry_due(self, ctx: SessionContext, now: datetime) -> bool:
        """降级的上下文到了该重估的时候：前 DEGRADED_TRIES 次间隔翻倍，之后每 DEGRADED_RETRY_MAX 一次，直到这一段结束（审查 detect-3）。"""
        if not ctx.degraded or ctx.estimated_at is None:
            return False
        return now >= ctx.estimated_at + retry_delay(ctx.retries)

    async def _reestimate(self, group: MonitorGroup, seg: Segment, ctx: SessionContext, now: datetime,
                          gen: int) -> SessionContext:
        """重估降级的上下文；重估本身出错就接着用原来的（算一次），不算这一组检测失败。"""
        try:
            return await self.prepare(group, seg, gen=gen, previous=ctx)
        except Exception as exc:
            ctx.retries += 1
            ctx.estimated_at = now
            level = logging.WARNING if ctx.retries <= DEGRADED_TRIES else logging.DEBUG  # 之后每小时一次：不再记警告
            log.log(level, "%s 组 %s 段重估基线失败（第 %d 次），接着用降级的：%s: %s",
                        group.key, seg.kind, ctx.retries, type(exc).__name__, exc)
            return ctx

    def degraded_status(self) -> dict[str, dict]:
        """当前段的上下文是降级估计的组（给心跳）：{组: {段, 原因, 已重估几次}}。"""
        return {k: {"segment": c.session.key, "kind": c.session.kind, "reasons": list(c.degraded), "retries": c.retries}
                for k, c in self.ctx.items() if c.degraded}

    async def tick(self, now: datetime | None = None) -> list[Alert]:
        now = now or utcnow()
        detected: list[Alert] = []
        errors: list[BaseException] = []
        async with self._lock:  # 上一次检测没跑完时不并发
            self._partial_errors = []  # 各组检测完、但有要检测的持仓取数失败的（_tick_group）
            self._now = now  # 入库时记下检出的时刻（补发窗口按它算）
            gen = self._gen
            await self._resend_undelivered(now)
            # 这是开始时的分组列表：中途热更新了，下面就停。上一次超时的组排到最后（稳定排序，其余照原来的顺序）
            for group in sorted(self.groups, key=lambda g: g.key in self._slow):
                if gen != self._gen:
                    # 监控范围在这一轮中间热更新了（飞书 /scope、网页 /tune 确认，App.apply_scope 不等这把锁）：
                    # 剩下的组按旧分组估出来的上下文不能写回（新加的标的整段不检测），下一轮按新分组做（审查 monitor-2）
                    log.info("检测中途监控范围更新了，剩下的组下一次检测按新范围做")
                    break
                if group.key in self._expired:
                    continue
                budget, timer = GROUP_TIMEOUT, None
                try:  # 切段、段尾补检、检测都算这一组自己的事：一组出错（含交易日历到期、超时）不影响其他组，也不耽误推送
                    budget = self._group_budget(group, now)
                    timer = asyncio.timeout(budget)
                    async with timer:
                        await self._run_group(group, now, gen, detected)
                    self._slow.discard(group.key)
                except CalendarExpired as exc:
                    self._expired[group.key] = exc
                    log.error("%s 组停止检测：%s", group.key, exc)
                    await self._notify_expired(group, exc)
                except TimeoutError as exc:
                    if timer is None or not timer.expired():  # 不是这一组的限时到了（数据源自己抛的超时）：按一般的失败
                        log.warning("%s 组检测失败：%s: %s", group.key, type(exc).__name__, exc)
                        errors.append(exc)
                        continue
                    self._slow.add(group.key)
                    msg = f"{group.key} 组检测超过 {budget:g} 秒没完成，放弃了这一组这一次（其余市场照常检测）"
                    log.warning("%s", msg)
                    errors.append(TimeoutError(msg))
                except Exception as exc:
                    log.warning("%s 组检测失败：%s: %s", group.key, type(exc).__name__, exc)
                    errors.append(exc)
            if detected:  # 各组都检测完再推：首尔篮子和铠侠同时动时也能合成一条
                await self._push(detected)
            for exc in self._partial_errors:
                log.warning("%s", exc)
            errors.extend(self._partial_errors)
        if errors:
            raise errors[0]
        return detected

    async def _run_group(self, group: MonitorGroup, now: datetime, gen: int, out: list[Alert]) -> None:
        """一组的一次检测：上一段的段尾补检，再检测当前段（不在交易时段就只做补检）。检出的随时加进 out：
        后面一步出错或超时，前面检出的照样在这一轮推送。"""
        out += await self._tail_pass(group, now)
        seg = group.clock.segment_at(now)
        if seg is None or not group.active(seg):
            return
        out += await self._tick_group(group, seg, now, gen=gen)

    def _group_budget(self, group: MonitorGroup, now: datetime) -> float:
        """这一组这一次检测的限时：要估基线（新的一段、降级后到了重估的时候）的给 GROUP_PREPARE_TIMEOUT，其余 GROUP_TIMEOUT。"""
        seg = group.clock.segment_at(now)
        ctx = self.ctx.get(group.key)
        if seg is not None and (ctx is None or ctx.session != seg or self._retry_due(ctx, now)):
            return GROUP_PREPARE_TIMEOUT
        return GROUP_TIMEOUT

    async def _notify_expired(self, group: MonitorGroup, exc: CalendarExpired) -> None:
        """交易日历到期：这一组停止检测，推一条提醒（只推一次；重启前不再重试，免得每分钟记一次失败、盖住别的错误）。"""
        names = "、".join(self.settings.universe.display(x) for x in group.symbols)
        body = (f"{exc.exchange} 的交易日历只收录到 {exc.last}，{names} 从现在起不再检测（其他市场照常）。\n"
                f"升级 exchange_calendars 后重启 tsen run：\n`uv pip install -U exchange-calendars`")
        try:
            await self.notifier.send(Message(title="⚠️ 交易日历到期", body=body, kind="error"))
        except Exception:
            log.exception("交易日历到期的提醒没发出去")

    def calendar_warnings(self, today: date) -> list[str]:
        """各组用到的交易日历离到期不到 EXPIRY_WARN_DAYS 天（或已经到期）时的提醒，给启动消息和 tsen check 用。
        能随时间往后延的日历（多数交易所）不提醒：MarketCalendar 越界时会自己重建。"""
        out: dict[str, str] = {}
        for group in self.groups:
            cal = getattr(group.clock, "calendar", None)
            if not isinstance(cal, MarketCalendar) or cal.exchange in out or cal.max_day() is None:
                continue
            left = (cal.last_day - today).days
            if left < EXPIRY_WARN_DAYS:
                names = "、".join(self.settings.universe.display(x) for x in group.symbols)
                when = f"{cal.last_day} 已经到期" if left < 0 else f"只收录到 {cal.last_day}（还剩 {left} 天）"
                out[cal.exchange] = (f"{cal.exchange} 交易日历{when}，之后 {names} 不再检测："
                                     f"exchange_calendars 出了收录更晚日期的版本后升级（uv pip install -U exchange-calendars）并重启")
        return list(out.values())

    async def _tick_group(self, group: MonitorGroup, seg: Segment, now: datetime, *, gen: int | None = None) -> list[Alert]:
        gen = self._gen if gen is None else gen
        ctx = self.ctx.get(group.key)
        if ctx is None or ctx.session != seg:
            if ctx is not None and ctx.session.close <= now:
                self._ending[group.key] = ctx  # 上一段刚结束：它最后一截的 K 线可能还没到（_tail_pass）
            ctx = await self.prepare(group, seg, gen=gen)
        elif self._retry_due(ctx, now):  # 段开始那一次取数出了问题：过几分钟重估（审查 monitor-1）
            ctx = await self._reestimate(group, seg, ctx, now, gen)
        if ctx.provisional:
            await self._settle_refs(group, seg, ctx, now)
        try:
            if seg.kind == "night":
                bars = await self.prices.overnight_bars(group.fetch, start=seg.open)
            else:
                bars = await self.prices.intraday_bars(group.fetch, start=seg.open, end=None, prepost=group.prepost)
        except NoDataError:
            if now - seg.open < no_bars_grace(self.settings, group):  # 段刚开始、还没有成交或延迟的行情还没到：不算失败
                log.debug("%s 组 %s 段还没有 K 线", group.key, seg.kind)
                return []
            if ctx.last_bar is None and seg.kind in UNLISTED_HOLIDAY_SEGMENTS:
                # 这一段至今一根 K 线都没有：CME / UTC 的钟不收录节假日（CME 圣诞 / 元旦当天），多半是休市。原来每分钟记一次
                # 检测失败，第 5 次推“连续失败”、之后这一整段别的组真坏了也不再提醒（审查 monitor-7）。每段只记一条警告；
                # 段里有过 K 线、之后又一根都取不到的不是休市，照旧算失败。交易所的段（美股、东京、沪深……）不算：exchange_calendars
                # 已经判断过开市，整段没有 K 线是行情源出了问题（只走 yfinance 的东京 / 沪深组没有兜底，静默就整段不盯，low 复查），要报出来
                ident = (seg.kind, seg.open)
                if self._no_bars.get(group.key) != ident:
                    self._no_bars[group.key] = ident
                    log.warning("%s 组 %s 段开始 %d 分钟了还没有一根 K 线（休市？）：不算检测失败，有 K 线以后照常检测",
                                group.key, seg.kind, (now - seg.open) // timedelta(minutes=1))
                return []
            raise
        alerts = self._evaluate(group, seg, ctx, bars, as_of=now)
        failed = getattr(bars, "failed", None) or {}
        listed = {i.symbol for i in self.settings.universe.watchlist}
        if lost := [s for s in group.active(seg) if s in failed and s in listed]:
            # 这一段要检测的、assets.yaml 里的资产这一次取数失败（组合行情源一路出错只返回另一路的，审查 round6 R1）：
            # 别的照常检测、推送，这一组仍记为检测失败（tick 最后抛出，心跳 / 连续失败提醒看得到），不让它一直悄悄不检测。
            # 主题自动加的夜间信号（篮子成分）不算：缺了只是这一次不算那个篮子（skipped_baskets）
            why = "；".join(f"{s}: {failed[s]}" for s in lost)
            self._partial_errors.append(SourceError(f"{group.key} 组 {'、'.join(lost)} 的分钟线取数失败（{why}）"))
        return alerts

    def _evaluate(self, group: MonitorGroup, seg: Segment, ctx: SessionContext, bars: dict[str, pd.DataFrame],
                  as_of: datetime, *, final: bool = False) -> list[Alert]:
        """final：这一段最后一次评估（段尾补检结束那一次、首尔收盘竞价那一次），之后不会再有“下一次检测”替第二遍补看：
        第一遍推了的标的第二遍照样看（冷却去重，同一次可能有两条）。"""
        if group.baskets:
            skip = skipped_baskets(group.baskets, bars, seg, ctx.basket_seen)
            if skip != ctx.basket_skipped:
                if skip - ctx.basket_skipped:
                    log.info("%s 组：%s 这一次缺了成分的分钟线，不算（以它为基准的板块拆分也不算）",
                             group.key, "、".join(sorted(skip - ctx.basket_skipped)))
                ctx.basket_skipped = skip
            # 缺了成分的篮子这一次不算：以它为基准的标的没有板块拆分、个股特异，夜间篮子本身不检测
            baskets = {c: ms for c, ms in group.baskets.items() if c not in skip}
            bars, _ = add_baskets(baskets, intraday=bars, daily=ctx.basket_daily, tz=group.basket_tz,
                                  roll=group.basket_roll)
        frames = {s: session_frame(df, seg) for s, df in bars.items()}
        if last := last_bar(frames):
            ctx.last_bar = max(last, ctx.last_bar) if ctx.last_bar else last
        # 最新一根 K 线可能还在形成（实时行情检测时那一分钟才走了几十秒；延迟的行情也一样，是延迟后的“这一分钟”），之后还会改；
        # 回放用的都是收完的 K 线。所以先只看它之前的（都已收完、和回放在那一分钟看到的一样），再带上它看一次（决策 2，2026-12-05 作者选 a）：
        # 收完的那根越线、下一分钟又回去的不会漏推；正在形成的那根先越线的照样早推（之后收完时同一根 K 线在冷却里，不重推）。
        # 同一次检测里一个标的最多一条：第一遍推了的，第二遍不再看它（它带上新 K 线的结果下一次检测按收完的再看）
        closed = self._admit(self.detector.evaluate(ctx, frames, as_of=last), seg.key) if last and last < as_of else []
        done = set() if final else {a.symbol for a in closed}
        candidates = [c for c in self.detector.evaluate(ctx, frames, as_of=as_of) if c.symbol not in done]
        return closed + self._admit(candidates, seg.key)

    async def _tail_pass(self, group: MonitorGroup, now: datetime) -> list[Alert]:
        """段尾补检：一段结束后，它最后一截的 K 线（行情有延迟时）要过一会儿才出来。TAIL_WINDOW 内每次检测取一次
        这一段的分钟线：第一次照检（最后一根 K 线收盘后可能还改过价）、之后有新 K 线才检，按收盘时刻、用这一段的 key
        （冷却照常去重，不会重推）；K 线齐了以后再等一次检测、按收完的值再检一次，或连续 TAIL_IDLE 没有新的、或 TAIL_WINDOW 到了
        （补检过的最后再检一次）就结束，结束那一次按 final 评估（_evaluate）。首尔 + Naver 的正规时段等收盘竞价那根
        （CLOSE_PASS_WINDOW 内，出来就按 final 检一次）。取数出错只记日志、下一次再试，不算检测失败。"""
        ctx = next((c for c in (self._ending.get(group.key), self.ctx.get(group.key))
                    if c is not None and c.session.close <= now), None)
        if ctx is None:
            return []
        s = ctx.session
        ident = (s.kind, s.open)
        auction = closing_auction(self.settings, group) and s.kind == "exchange"
        expired = now >= s.close + (CLOSE_PASS_WINDOW if auction else TAIL_WINDOW)
        started = self._tail_new.get(group.key, (None,))[0] == ident
        # 窗口到了：补检过、还没按收完的值收尾的（最后一次检查时最新那根可能还在形成），最后再取一次、检一次
        if self._tailed.get(group.key) == ident or (expired and (auction or not started)):
            self._finish_tail(group.key, ident)
            return []
        try:
            if s.kind == "night":
                bars = await self.prices.overnight_bars(group.fetch, start=s.open, end=s.close)
            else:
                end = s.close + timedelta(minutes=1) if auction else s.close  # 首尔：带上收盘那一分钟（竞价结果）
                bars = await self.prices.intraday_bars(group.fetch, start=s.open, end=end, prepost=group.prepost)
        except SourceError as exc:  # 含 NoDataError：下一次检测再试
            log.info("%s 组 %s 段的段尾补检取数失败，下一次再试：%s", group.key, s.kind, exc)
            if expired:
                self._finish_tail(group.key, ident)
            return []
        if auction:
            if not any(auction_close(bars.get(x), s.close) is not None for x in group.fetch if is_korean(x)):
                return []  # 竞价结果还没出来
            check, done = True, True
        else:
            last = last_bar({k: session_frame(df, s) for k, df in bars.items()})
            first = self._tail_new.get(group.key, (None,))[0] != ident
            new = last is not None and (ctx.last_bar is None or last > ctx.last_bar)
            if first or new:
                self._tail_new[group.key] = (ident, now)
            # 刚出来的最后一根可能还在形成（延迟的行情里“这一分钟”，_evaluate）：K 线齐了以后再等一次、按收完的值再检一次才结束；
            # 连续 TAIL_IDLE 没有新 K 线而结束时也最后再检一次（最后一根那时早已收完）
            complete = last is not None and last >= s.close - timedelta(minutes=1) and not (first or new)
            done = expired or complete or now - max(s.close, self._tail_new[group.key][1]) >= TAIL_IDLE
            check = first or new or done
        out: list[Alert] = []
        if check:
            try:
                out = self._evaluate(group, s, ctx, bars, as_of=s.close, final=done)
            except Exception as exc:  # pragma: no cover - 防御：补检出错不影响这一轮
                log.warning("%s 组 %s 段的段尾补检失败：%s: %s", group.key, s.kind, type(exc).__name__, exc)
        if done:
            self._finish_tail(group.key, ident)
        return out

    def _finish_tail(self, key: str, ident: tuple) -> None:
        self._tailed[key] = ident
        self._ending.pop(key, None)
        self._tail_new.pop(key, None)

    async def _settle_refs(self, group: MonitorGroup, seg: Segment, ctx: SessionContext, now: datetime) -> None:
        """首尔盘后的参照价还是临时的（prepare_context）：收盘竞价 K 线出来了就换成它；等了 POST_REF_WAIT 还没有，
        改用重取的日线当天那一行（那时 Yahoo 已经是官方收盘）。"""
        pending = sorted(s for s in ctx.provisional if is_korean(s))
        if seg.ref_at is None or not pending:
            ctx.provisional.clear()
            return
        new: dict[str, float] = {}
        try:
            if now >= seg.open + POST_REF_WAIT:
                daily = await self.prices.daily_bars(pending, lookback_days=10)
                new = {s: v for s in pending if (v := day_close(daily.get(s), seg.day))}
                ctx.provisional.clear()
            else:
                bars = await self.prices.intraday_bars(pending, start=seg.ref_at - timedelta(minutes=30),
                                                       end=seg.ref_at + timedelta(minutes=1), prepost=False)
                new = {s: v for s in pending if (v := auction_close(bars.get(s), seg.ref_at)) is not None}
        except SourceError as exc:
            log.info("%s 组盘后参照价还没换成官方收盘：%s", group.key, exc)
            if now >= seg.open + POST_REF_WAIT:
                ctx.provisional.clear()
            return
        if not new:
            return
        ctx.prev_close.update(new)
        ctx.provisional -= set(new)
        for code, members in group.baskets.items():
            if any(m in new for m in members):
                if (v := basket_refs({code: members}, ctx.prev_close, ctx.basket_daily, seg.day).get(code)) is not None:
                    ctx.prev_close[code] = v
                if not any(m in ctx.provisional for m in members):
                    ctx.provisional.discard(code)
        log.info("%s 组盘后参照价换成官方收盘：%s", group.key, "、".join(f"{s} {v:,.0f}" for s, v in new.items()))

    def _admit(self, candidates: list[Alert], day_key: str) -> list[Alert]:
        """过冷却、入库（每条异动都单独入库，合并只影响推送）。返回这次新出现的异动。"""
        out = []
        for cand in candidates:
            # 同一根 K 线先前按正在形成的样子推过：冷却记录换成现在的值（_evaluate），也记进库（重启后恢复成同样的值）
            if changed := self.gate.settle(cand, day_key):
                self.storage.settle_alert(day_key, cand.symbol, cand.ts, cand.price, changed)
            alert = self.gate.filter(cand, day_key)
            if alert is None:
                continue
            self.gate.commit(alert, day_key)
            self.storage.record_alert(alert, day_key, created_at=self._now)
            out.append(alert)
        return out

    async def _push(self, alerts: list[Alert]) -> None:
        """宏观快照只取一次；同主题同方向的合成一条或挂在前一条下面（jobs/merge.py）。"""
        macro = await self._macro_snapshot()
        for a in alerts:
            a.macro = macro
            if macro is not None and a.id is not None:
                self.storage.set_alert_macro(a.id, macro.to_json())
        for batch in self.merger.plan(alerts, self.settings):
            try:
                await self._deliver_batch(batch)
            except Exception:  # 排版等意外：别的批照样推，没送达的下次检测补发
                log.exception("推送异动失败（%s）", "、".join(a.symbol for a in batch.alerts))

    async def _deliver_batch(self, batch: Batch) -> None:
        if batch.thread is not None:
            await self._deliver_follow(batch)
        elif len(batch.alerts) == 1:
            self.merger.opened(batch, await self._deliver(batch.alerts[0]))
        else:
            await self._deliver_group(batch)

    async def _send(self, msg: Message, alerts: list[Alert]) -> str | None:
        """推一条消息，记下每条异动的 message_id（非空即“已送达”）。失败返回 None，等下一次检测逐条补发。"""
        msg.alert_ids = tuple(a.id for a in alerts if a.id is not None)
        try:
            mid = await self.notifier.send(msg)
        except Exception as exc:
            log.warning("推送异动失败（%s），下次检测时重发：%s", "、".join(a.symbol for a in alerts), exc)
            return None
        for a in alerts:
            if a.id is not None:
                self.storage.set_alert_message_id(a.id, mid or "")
        return mid or ""

    async def _deliver_group(self, batch: Batch) -> None:
        alerts = batch.alerts
        msg = render_alert_group(alerts, self.settings, theme=batch.theme or "", macro=alerts[0].macro,
                                 attribution_pending=self.settings.attribution.enabled)
        mid = await self._send(msg, alerts)
        if mid is None:
            return
        self.merger.opened(batch, mid)
        if self.settings.attribution.enabled:
            self._spawn(self._attribute_group(alerts, batch.theme or "", mid))

    async def _deliver_follow(self, batch: Batch) -> None:
        """挂在同一波的第一条下面：个股因素为主的照样单独归因，板块联动的不再重复归因。"""
        t = batch.thread
        own = [a for a in batch.alerts if sector_judgment(a) == "以个股因素为主"]
        msg = render_alert_group(batch.alerts, self.settings, theme=batch.theme or "", follow_of=t.started,
                                 attribution_pending=bool(own) and self.settings.attribution.enabled)
        msg.reply_to = t.message_id
        mid = await self._send(msg, batch.alerts)
        if mid is None:
            return
        self.merger.followed(batch)
        when = fmt_local(t.started, self.settings.tz, "%H:%M")
        if not self.settings.attribution.enabled:
            return
        lead = t.alert_ids[0] if t.alert_ids else None
        for a in batch.alerts:
            if a in own:
                self._spawn(self._attribute(a, mid))
            elif a.id is not None:
                note = f"同一波行情（{when} 那一条的跟帖），原因见那一条的归因"
                self.storage.save_attribution(a.id, note, {"summary": note, "same_wave_as": lead} if lead else None)

    async def _macro_snapshot(self) -> "MacroSnapshot | None":
        """异动推送附带的宏观快照。最多等 macro.timeout_seconds：取不到就不附，不能耽误异动推送。"""
        cfg = self.settings.macro
        if self.macro is None or not (cfg.enabled and cfg.attach_to_alerts):
            return None
        try:
            return await asyncio.wait_for(self.macro.snapshot(), cfg.timeout_seconds)
        except Exception as exc:  # 含超时
            log.warning("取宏观快照失败，本次异动不附宏观数据：%s: %s", type(exc).__name__, exc)
            return None

    async def _deliver(self, alert: Alert, *, resend: bool = False) -> str | None:
        """推送一条异动快讯；成功后启动归因，返回 message_id。失败返回 None，等下一次检测重发。"""
        msg = render_alert(alert, self.settings, attribution_pending=self.settings.attribution.enabled,
                           macro=alert.macro)
        if resend:
            msg.title += f"（补发：{fmt_local(alert.ts, self.settings.tz, '%H:%M')} 的异动）"
        mid = await self._send(msg, [alert])
        if mid is not None and self.settings.attribution.enabled:
            self._spawn(self._attribute(alert, mid))
        return mid

    async def _resend_undelivered(self, now: datetime) -> None:
        """RESEND_WINDOW 内推送失败、还没送达的异动（不分段 key：段尾、收盘检测推的，换段以后也补）。"""
        # 也按入库（检出）时刻算：段尾补检的异动 K 线时刻比检出早二十分钟，也要有完整的补发窗口（审查 M-1）
        for alert in self.storage.undelivered_alerts(None, since=now - RESEND_WINDOW, created_since=now - RESEND_WINDOW):
            if await self._deliver(alert, resend=True) is not None:
                log.info("已补发 %s 的异动（%s）", alert.symbol, fmt_local(alert.ts, self.settings.tz, "%H:%M"))
            else:
                break  # 还是发不出去：这一轮不再逐条尝试

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _attribute(self, alert: Alert, reply_to: str | None) -> None:
        try:
            res = await self.attributor.explain(alert, macro=alert.macro)
            if alert.id is not None:
                self.storage.save_attribution(alert.id, res.text, res.data)
                self._save_run([alert.id], res)
            title = (f"🧭 {self.settings.universe.display(alert.symbol)} 异动归因"
                     f"（{fmt_local(alert.ts, self.settings.tz, '%H:%M')} {alert.headline.short(alert.ref_label)}）")
            await self.notifier.send(Message(title=title, body=res.text, kind="attribution", reply_to=reply_to,
                                             alert_ids=(alert.id,) if alert.id is not None else ()))
        except Exception:
            log.exception("归因失败（alert id=%s）", alert.id)

    def _save_run(self, alert_ids: list[int], res) -> None:
        """归因的输入和原始输出另存（attribution_runs）：存不进去只记日志，不影响推送归因。"""
        if not alert_ids:
            return
        try:
            self.storage.save_attribution_run(alert_ids, res.run_record())
        except Exception:
            log.exception("保存归因的输入失败（alert id=%s）", alert_ids)

    async def _attribute_group(self, alerts: list[Alert], theme: str, reply_to: str | None) -> None:
        """合成一条的几只一起归因（同一个原因的可能性大）：以动得最多的那只为主，其他几只作为“同时异动”写进提示词。"""
        lead = max(alerts, key=lambda a: abs(a.headline.move_pct))
        others = [a for a in alerts if a is not lead]
        try:
            res = await self.attributor.explain(lead, macro=lead.macro, others=others)
            for a in alerts:
                if a.id is not None:
                    self.storage.save_attribution(a.id, res.text, res.data)
            self._save_run([a.id for a in [lead, *others] if a.id is not None], res)
            th = self.settings.universe.themes.get(theme)
            title = (f"🧭 {th.name if th else theme} {len(alerts)} 只一起{'涨' if lead.direction > 0 else '跌'}的归因"
                     f"（{fmt_local(lead.ts, self.settings.tz, '%H:%M')}）")
            await self.notifier.send(Message(title=title, body=res.text, kind="attribution", reply_to=reply_to,
                                             alert_ids=tuple(a.id for a in alerts if a.id is not None)))
        except Exception:
            log.exception("归因失败（alert id=%s）", [a.id for a in alerts])

    async def drain(self) -> None:
        """等待后台归因任务结束（命令行单次运行和测试用）。"""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)


__all__ = ["IntradayMonitor", "MonitorGroup", "build_groups", "prepare_context", "is_us_symbol"]
