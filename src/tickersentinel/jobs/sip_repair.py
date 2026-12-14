"""美股分钟线的成交量修补（决策 21「成交量修补」）：每个美股交易日盘后结束后，用 Alpaca SIP 把那一天 04:00–20:00（美东）的
K 线整天替换掉（价格和成交量一起换，来源记 alpaca_sip）。

为什么：分钟线库白天用 Yahoo 采（jobs/collect.py），可它的盘前盘后分钟线没有成交量（全是 0），盘中也会有一些分钟成交量是 0、
事后没修正（2026-11-25 MU 盘中 390 分钟有 186 分钟是 0，全天少了一半）——研究异动的成交量、回放的成交量倍数都靠它。
SIP 是全市场合并的成交，Alpaca 免费账户能取 15 分钟以前的；2026-12-06 实测：盘前 330、盘中 390、盘后 240 根都有成交量，
和 Yahoo 有成交量的分钟逐分钟一致（比值中位 0.998），价格差中位 0、最大约 6 个基点；不含开盘集合竞价（Yahoo 记在 09:30 那根里，
MU 12-01 是 263 万股）。整天替换而不是只补成交量：同一天的 K 线不混用两个来源（决策 18）。

- 哪些代码：库里在采、像美股（含 ETF）的代码（repairable：1–5 个大写字母，可带 .A 这样的类别后缀）；期货、指数、汇率、
  海外股票、ZQ 合约都不碰。夜盘（hyperliquid）的行不动。
- 什么时候：tsen run 的采集器每 REPAIR_EVERY 查一次最近 bars.sip_repair_days 个美股交易日里还没修过的（库里 volume_repairs 表），
  那天 20:00 + SETTLE 以后才修（SIP 只给 15 分钟以前的）；`tsen bars --repair-volume` 手动补历史。
- SIP 这一天没有某个代码的数据（Alpaca 没有这只、或那天停牌）：记 0 行、不再重试，库里原来的不动。
- 修过的行 upsert 不会被 Yahoo 覆盖（barstore.PROTECTED_SOURCES）：采集器每轮会往前 40 分钟重取。
- 实盘检测（jobs/monitor.py）不读库，照旧用 Yahoo 现取：回放（tsen export、灵敏度页的回放）用的是修过的库，成交量倍数两边都是
  “和同一来源的历史同时段比”，口径各自一致。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING, Iterable

from tickersentinel.config import is_pseudo, is_us_symbol
from tickersentinel.sources.base import SourceError
from tickersentinel.timeutil import ET, utcnow

if TYPE_CHECKING:
    from tickersentinel.barstore import BarStore
    from tickersentinel.config import Settings
    from tickersentinel.market_calendar import MarketCalendar
    from tickersentinel.sources.base import PriceSource

log = logging.getLogger(__name__)

SIP_SOURCE = "alpaca_sip"
DAY_OPEN, DAY_CLOSE = time(4, 0), time(20, 0)  # 美股盘前开始、盘后结束（美东），和 detect/clock.py 一致
SETTLE = timedelta(minutes=20)  # SIP 只给 15 分钟以前的：盘后结束 20 分钟以后才修那一天
REPAIR_EVERY = timedelta(minutes=30)
BATCH = 20  # 一次请求几个代码（Alpaca 按代码分页，一天 20 个代码约 2 万根 K 线、两三页）
_US_TICKER = re.compile(r"^[A-Z]{1,5}(\.[A-Z])?$")


def repairable(symbol: str) -> bool:
    """像美股（含 ETF、ADR）的代码。期货（ZQF27.CBT、CL=F）、指数、汇率、加密货币、海外股票、伪代码都不算。"""
    return not is_pseudo(symbol) and is_us_symbol(symbol) and bool(_US_TICKER.match(symbol))


def day_window(day: date) -> tuple[datetime, datetime]:
    return datetime.combine(day, DAY_OPEN, tzinfo=ET), datetime.combine(day, DAY_CLOSE, tzinfo=ET)


def due_days(calendar: "MarketCalendar", now: datetime, n: int) -> list[date]:
    """最近 n 个已经可以修的美股交易日（盘后结束 SETTLE 以上；时间升序）。今天还没到时候就不算今天。"""
    today = now.astimezone(ET).date()
    sessions = calendar.sessions_before(today, n)
    if calendar.session(today) is not None:
        sessions.append(calendar.session(today))
    return [s.day for s in sessions if day_window(s.day)[1] + SETTLE <= now][-n:]


def sip_source(settings: "Settings") -> "PriceSource | None":
    """修补用的 Alpaca SIP 行情源；没有 key 或关掉了（bars.sip_repair: false）时为 None。"""
    if not settings.bars.sip_repair:
        return None
    sec = settings.secrets
    if not (sec.alpaca_api_key_id and sec.alpaca_api_secret_key):
        return None
    from tickersentinel.sources.prices_alpaca import AlpacaPriceSource

    return AlpacaPriceSource(sec.alpaca_api_key_id.get_secret_value(), sec.alpaca_api_secret_key.get_secret_value(), feed="sip")


@dataclass
class RepairResult:
    days: int = 0
    pairs: int = 0  # 修了多少个 (代码, 交易日)
    rows: int = 0
    missing: list[tuple[str, date]] = field(default_factory=list)  # SIP 没有数据的
    errors: list[str] = field(default_factory=list)


async def repair(store: "BarStore", sip: "PriceSource", symbols: Iterable[str], days: Iterable[date], *,
                 force: bool = False, now: datetime | None = None) -> RepairResult:
    """把这些交易日、这些代码的白天 K 线换成 SIP 的。已经修过的跳过（force=True 时重修）。某一天取数失败只记下来、下次再修。"""
    now = now or utcnow()
    syms = [s for s in dict.fromkeys(symbols) if repairable(s)]
    days = sorted(set(days))
    res = RepairResult()
    if not syms or not days:
        return res
    done = set() if force else store.repaired(days[0])
    for day in days:
        todo = [s for s in syms if (s, day) not in done]
        if not todo:
            continue
        start, end = day_window(day)
        res.days += 1
        for i in range(0, len(todo), BATCH):
            batch = todo[i:i + BATCH]
            try:
                bars = await sip.intraday_bars(batch, start, end)
            except SourceError as exc:
                res.errors.append(f"{day} {'、'.join(batch[:3])}{'等' if len(batch) > 3 else ''}：{str(exc)[:150]}")
                continue
            for sym in batch:
                df = bars.get(sym)
                if df is None or df.empty:
                    store.mark_repaired(sym, day, 0, None, now)
                    res.missing.append((sym, day))
                    continue
                df = df[(df.index >= start) & (df.index < end)]
                n = store.replace_window(sym, start, end, df, SIP_SOURCE)
                vol = float(df["volume"].sum()) if "volume" in df else None
                store.mark_repaired(sym, day, n, vol, now)
                res.pairs += 1
                res.rows += n
    if res.pairs:
        log.info("分钟线库：用 SIP 修了 %d 个（代码 × 交易日），%d 行", res.pairs, res.rows)
    if res.errors:
        log.warning("分钟线库：SIP 修补有 %d 处取数失败（下次再修）：%s", len(res.errors), res.errors[0])
    return res
