"""美股夜盘的正股成交，另存、不覆盖（决策 21「夜盘正股」，2026-12-23 作者定“另存不覆盖”）。

2026-12-06（周日 21:00）起纳斯达克等交易所 23 小时交易，Alpaca 免费账户的 SIP 历史（15 分钟以前）有了 21:00–04:00 的夜盘。
分钟线库里的夜盘一直是 Hyperliquid 上 trade.xyz 的股票合约（source = hyperliquid）：实时检测、网页走势图、tsen export 的回放都用它，
实盘推送也是按它算的。拿 SIP 覆盖它会让回放 / 导出和当时推送的对不上、LITE 这类碎股为主的标的会和 HL 一分钟一分钟交错，
所以正股成交单独存在 night_bars 表（barstore.py），只给研究导出（tsen export night），bars 表里的 hyperliquid 行一根都不动。

一晚（属于它后面那个交易日 D）= [D 前一天 20:00, D 04:00)（美东）：
- 20:00–21:00：交易所夜盘还没开，SIP 一根都没有，用 Blue Ocean ATS（Alpaca feed=boats，source = alpaca_boats）。
  BOATS 是 SIP 的子集（它的成交约 0.37 秒后出现在 SIP 的 FINRA 场外报告里），所以 21:00 以后只用 SIP，两者的量不能相加。
- 21:00–04:00：SIP 分钟线（source = alpaca_sip）。04:00 那根属于盘前（白天的修补 jobs/sip_repair.py 管）。
- 21:00–21:07（LIT_MINUTES）：FINRA 场外报告设施（交易所代码 D）在 21:00:00–21:00:40 把 20:00–21:00 这一小时所有场外成交一次补报出来，
  21:05 前后还有一小批，SIP 的分钟线把它们算在 21:00–21:06 里：最高最低是上一小时的整个区间、收盘能差 1–2%、量占全夜的 7–49%
  （2026-12-22 核查：76 根离群 K 线里 73 根在这里）。这几分钟用逐笔重建、去掉 D（source = alpaca_sip_lit：只有交易所的成交，
  量偏小）；规则和 Alpaca 自己的分钟线一样：碎股（条件 I）等不算开高低收、算量和笔数（2026-12-23 核实逐根一致）。
  代价：20:00–21:00 里不在 BOATS 的场外成交（别的 ATS）没有地方记了。

覆盖：MU / SNDK 每晚 99–100% 的分钟有 K 线；LITE 只有 11–27%（它夜里 96% 是碎股，碎股不进分钟线的开高低收）；ANT 85–99%。
夜盘量约是第二天 04:00–20:00 的 1–3%。

- 什么时候取：D 08:30（美东）以后（SETTLE_AFTER；迟报的成交 .W 可以报到第二个营业日 08:15），采集器每 REPAIR_EVERY 查一次最近
  bars.night_sip_days（默认 30）个交易日的夜里还没取过的（night_repairs 表；上线、新加代码时自动补齐）；`tsen bars --night` 手动补历史（最早 FIRST_DAY）。
- 哪些代码：和成交量修补一样（sip_repair.repairable）。一晚没有数据的记 0 行、不再重试（--force 重取）；取数出错的下次再取。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING, Iterable

import pandas as pd

from tickersentinel.jobs.sip_repair import BATCH, repairable
from tickersentinel.sources.base import SourceError
from tickersentinel.timeutil import ET, utcnow

if TYPE_CHECKING:
    from tickersentinel.barstore import BarStore
    from tickersentinel.config import Settings
    from tickersentinel.market_calendar import MarketCalendar

log = logging.getLogger(__name__)

SIP_SOURCE = "alpaca_sip"
LIT_SOURCE = "alpaca_sip_lit"
BOATS_SOURCE = "alpaca_boats"
NIGHT_START, EXCHANGE_OPEN, NIGHT_END = time(20, 0), time(21, 0), time(4, 0)  # 美东
LIT_MINUTES = 7  # 21:00 起这么多分钟用逐笔重建、去掉场外报告（补报批次在 21:00:00–21:00:40 和 21:05 前后）
SETTLE_AFTER = time(8, 30)  # D 这天美东 08:30 以后才取 D 的夜盘（迟报成交 .W 最晚 08:15）
FIRST_DAY = date(2026, 12, 7)  # 第一个有交易所夜盘的交易日（夜盘 12-06 周日 21:00 开始）；更早的 SIP 夜里是空的
REPAIR_EVERY = timedelta(minutes=30)
TRF_EXCHANGE = "D"  # FINRA ADF / TRF：场外成交的报告设施
# 不算开高低收的成交条件（CTA / UTP 的规则，Alpaca 的分钟线也这样算）：碎股、均价、迟报、场外延迟报告等。量和笔数照算
NO_PRICE_CONDITIONS = frozenset("IWZ479BCGHMNPQRUV")


def night_window(day: date) -> tuple[datetime, datetime]:
    """交易日 day 的夜盘：[前一天 20:00, day 04:00)（美东）。周一的是周日 20:00 起。"""
    return datetime.combine(day - timedelta(days=1), NIGHT_START, tzinfo=ET), datetime.combine(day, NIGHT_END, tzinfo=ET)


def exchange_open(day: date) -> datetime:
    return datetime.combine(day - timedelta(days=1), EXCHANGE_OPEN, tzinfo=ET)


def due_nights(calendar: "MarketCalendar", now: datetime, n: int) -> list[date]:
    """最近 n 个夜盘已经可以取的交易日（升序）：那天美东 SETTLE_AFTER 以后，且不早于 FIRST_DAY。"""
    today = now.astimezone(ET).date()
    sessions = calendar.sessions_before(today, n)
    if calendar.session(today) is not None:
        sessions.append(calendar.session(today))
    ok = [s.day for s in sessions if s.day >= FIRST_DAY and datetime.combine(s.day, SETTLE_AFTER, tzinfo=ET) <= now]
    return ok[-n:]


@dataclass
class NightSources:
    sip: object  # AlpacaPriceSource(feed="sip")：分钟线 + 逐笔
    boats: object  # AlpacaPriceSource(feed="boats")

    async def aclose(self) -> None:
        for s in (self.sip, self.boats):
            await s.aclose()


def night_sources(settings: "Settings") -> NightSources | None:
    """夜盘正股用的 Alpaca 源；没有 key 或关掉了（bars.night_sip: false）时为 None。"""
    if not settings.bars.night_sip:
        return None
    sec = settings.secrets
    if not (sec.alpaca_api_key_id and sec.alpaca_api_secret_key):
        return None
    from tickersentinel.sources.prices_alpaca import AlpacaPriceSource

    key, secret = sec.alpaca_api_key_id.get_secret_value(), sec.alpaca_api_secret_key.get_secret_value()
    return NightSources(AlpacaPriceSource(key, secret, feed="sip"), AlpacaPriceSource(key, secret, feed="boats"))


def lit_bars(trades: pd.DataFrame) -> pd.DataFrame:
    """逐笔 → 分钟线，去掉场外报告（D）。逐笔不按拆股换算（分钟线是 adjustment=split）：拆股以后才补的历史这几根会是旧价格，
    采集器查拆股时（BarStore.apply_split 覆盖 night_bars，来源分开判断）换算掉。开高低收只用 NO_PRICE_CONDITIONS 以外的成交，量和笔数用全部（D 以外的）成交。
    一分钟里没有能定价的成交就没有这根（和 Alpaca 的分钟线一样）。"""
    cols = ["open", "high", "low", "close", "volume", "trades"]
    if trades is None or trades.empty:
        return pd.DataFrame(columns=cols)
    t = trades[trades["exchange"] != TRF_EXCHANGE]
    if t.empty:
        return pd.DataFrame(columns=cols)
    minute = t.index.floor("1min")
    priced = ~t["conditions"].map(lambda cs: bool(NO_PRICE_CONDITIONS.intersection(cs or ())))
    g = t[priced.to_numpy()].groupby(minute[priced.to_numpy()])
    px = pd.DataFrame({"open": g["price"].first(), "high": g["price"].max(), "low": g["price"].min(), "close": g["price"].last()})
    allg = t.groupby(minute)
    out = px.join(pd.DataFrame({"volume": allg["size"].sum(), "trades": allg["size"].size()}), how="inner")
    out.index.name = None
    return out[cols]


@dataclass
class NightResult:
    nights: int = 0
    pairs: int = 0  # 取到数据的 (代码, 交易日)
    rows: int = 0
    missing: list[tuple[str, date]] = field(default_factory=list)  # 一晚都没有数据的
    errors: list[str] = field(default_factory=list)


def _clip(df: pd.DataFrame | None, start: datetime, end: datetime) -> pd.DataFrame | None:
    if df is None or df.empty:
        return None
    df = df[(df.index >= start) & (df.index < end)]
    return None if df.empty else df


async def collect_nights(store: "BarStore", src: NightSources, symbols: Iterable[str], days: Iterable[date], *,
                         force: bool = False, now: datetime | None = None) -> NightResult:
    """取这些交易日夜里、这些代码的正股成交，写进 night_bars（整晚替换）。已经取过的跳过（force=True 时重取）。
    某一批取数出错只记下来、下次再取（BOATS、SIP 分钟线、逐笔三路任一路出错，这一批这一晚都不写）。"""
    now = now or utcnow()
    syms = [s for s in dict.fromkeys(symbols) if repairable(s)]
    days = sorted(d for d in set(days) if d >= FIRST_DAY)
    res = NightResult()
    if not syms or not days:
        return res
    done = set() if force else store.nights_done(days[0])
    for day in days:
        todo = [s for s in syms if (s, day) not in done]
        if not todo:
            continue
        start, end = night_window(day)
        xopen = exchange_open(day)
        lit_end = xopen + timedelta(minutes=LIT_MINUTES)
        res.nights += 1
        for i in range(0, len(todo), BATCH):
            batch = todo[i:i + BATCH]
            try:
                boats = await src.boats.intraday_bars(batch, start, xopen)
                sip = await src.sip.intraday_bars(batch, xopen, end)
                trades = await src.sip.trades(batch, xopen, lit_end)
            except SourceError as exc:
                res.errors.append(f"{day} {'、'.join(batch[:3])}{'等' if len(batch) > 3 else ''}：{str(exc)[:150]}")
                continue
            for sym in batch:
                parts = []
                if (b := _clip(boats.get(sym), start, xopen)) is not None:
                    parts.append(b.assign(source=BOATS_SOURCE))
                lit = lit_bars(trades.get(sym))
                if (x := _clip(lit, xopen, lit_end)) is not None:
                    parts.append(x.assign(source=LIT_SOURCE))
                if (s := _clip(sip.get(sym), lit_end, end)) is not None:
                    parts.append(s.assign(source=SIP_SOURCE))
                df = pd.concat(parts).sort_index() if parts else pd.DataFrame()
                n = store.replace_night(sym, start, end, df)
                by = df["source"].value_counts() if n else {}
                vol = float(df["volume"].sum()) if n and "volume" in df else None
                store.mark_night(sym, day, n, int(by.get(SIP_SOURCE, 0) + by.get(LIT_SOURCE, 0)), int(by.get(BOATS_SOURCE, 0)),
                                 vol, now)
                if n:
                    res.pairs += 1
                    res.rows += n
                else:
                    res.missing.append((sym, day))
    if res.pairs:
        log.info("分钟线库：夜盘正股取了 %d 个（代码 × 夜），%d 行", res.pairs, res.rows)
    if res.errors:
        log.warning("分钟线库：夜盘正股有 %d 处取数失败（下次再取）：%s", len(res.errors), res.errors[0])
    return res
