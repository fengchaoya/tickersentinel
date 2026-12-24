"""分钟线采集（决策 21）：tsen run 每隔 bars.collect_seconds（默认 2 分钟）把分钟线补进本地库（barstore.py）。

采哪些代码（targets）：
- 宏观变量：settings.yaml 的 macro.indicators 和生效主题的 indicators（symbol 与 off_hours_symbol 都采，盘前盘后都要）；
- 监控分组（jobs/monitor.build_groups）里每组要取的代码：持仓、基准、同业、夜间信号、篮子成分；hours: 24x5 的持仓另取夜盘；
- bars.extra_symbols：额外要存的代码（研究用的指数 ETF 之类；盘前盘后都要）；
- 议息概率（macro.fed_odds）要用的 30 天联邦基金期货：本月起 2 × 会议数 + 1 个月的 ZQ 合约（fedwatch.rolling_contracts），
  跨月时自动换一组（上个月的合约到期了，不再采；库里的留着）。网页的议息概率小图读这些分钟线现算。
监控范围热更新（App.apply_scope）时 reload()，新加的代码自动补历史。

怎么取：
- 白天（含盘前盘后）一律用 yfinance，不走行情路由的 Alpaca 兜底：同一个代码的分钟线不混用两个来源（决策 18：成交量口径不同）；
- 夜盘用行情源的 overnight_bars（Hyperliquid，只返回夜盘时段），来源记为 hyperliquid。
- 首尔股票（.KS / .KQ）在 sources.prices.korea: naver 时直接用 Naver（不走兜底：Naver 一时取不到就记失败、下一轮从断掉的地方再取，
  不让 yfinance 的延迟数据混进来），来源按市场记 naver_krx / naver_nxt。Naver 只保留约 6 个交易日，所以库里积累的才是完整数据；
  补历史时更早的部分（超出 NAVER_DAYS）用 yfinance，按首尔日期整天切开，来源记 yfinance。

增量：每个代码从“库里最后一根和上次查到的时刻里较晚的那个”往前 OVERLAP（40 分钟）取到现在——期货、利率在 Yahoo 上延迟 10–15 分钟，
首尔、东京延迟 20 分钟，最近几根还会被修正，同一分钟再写一次就覆盖。起点相近（RECENT 以内）的合成一次批量下载；停机后的空档单独一批补，
最多补 backfill_days。从没采过的代码在后台逐个补 backfill_days（默认 29 天：Yahoo 的 1 分钟线只保留约 30 天），不耽误这一轮的增量。

取数失败和休市要分清（2026-10-31）：yfinance 对每个代码分别记错误，“没数据”（休市、没成交）照常推进“查到哪一刻”；
限流、网络出错的代码不推进，下一轮从库里最后一根往前重取，恢复后自动补上断掉的那段（以前一律当休市，那段就永久缺了）。
夜盘（Hyperliquid）有自己的游标（_night_checked），只在夜盘取成功时推进；失败计入失败轮数，补历史时夜盘失败也进 _failed 重补。
游标只在内存里，刚启动时从库里最后一根 hyperliquid 来源的 K 线接上（最多往前 NIGHT_CATCHUP），Hyperliquid 断开期间重启也能补回那段夜盘。

顺带：财政部收益率曲线每 12 小时刷新一次（全年逐日，画日线）；设了 keep_minute_days 时，超过它的 1 分钟线每天压一次成 5 分钟线（默认不压）；
每 30 分钟查一次最近几个美股交易日有没有还没用 Alpaca SIP 修过成交量的（jobs/sip_repair.py，要 Alpaca key）；
同样每 30 分钟查一次夜盘的正股成交（jobs/night_sip.py，另存 night_bars，不碰库里的 Hyperliquid 夜盘）。

美股休市（周末、节假日）的合约（决策 27，weekend.py）：每一轮另起一个后台任务（collect_perps），宏观变量的周末替代合约和持仓的同名合约
（xyz:SP500、xyz:MU……，存在合约自己的代码下，来源 hyperliquid_perp）只取休市时段（休市前一天 00:00 到最后一天 22:00，美东）。
每个合约有自己的游标，只在取成功时推进；重启后从库里最后一根接上，最多往前 PERP_CATCHUP（16 天：Hyperliquid 的 5 分钟线保留约 17 天，
1 分钟线只有最近 5000 根 ≈ 3.5 天，更早的那截按 5 分钟精度摊开，记 hyperliquid_perp_5m）。所以周末 Mac 停机也不要紧：周一美东 11:00 以前
开过一次，整段（从周五 00:00 起）都是 1 分钟线；更晚才开的，周五那一截（休市前的锚点所在）只有 5 分钟精度，周末本身到周二早上之前都还是 1 分钟线。
追补（一次要补好几个小时）时每个合约之间停 PERP_PACE 秒：Hyperliquid 按 IP 限每分钟 1200 权重，一次几千根的 K 线请求约 100，
而且这个数据源和夜盘检测共用一个实例、一个熔断。顺带每天一次把这些合约的 1 小时线（全部时段，保留约 208 天）存进 bars_1h，只给研究导出。
合约取数失败只记日志和 weekend 状态，不计入采集的失败轮数（不推提醒）。
失败记日志和状态（App 写进心跳，网页导航栏里的小标悬停能看到）；连续失败 bars.alert_after_failures 轮推一条提醒（App.collect_bars），
每段连续失败只推一次。分钟线库只服务网页；盯盘自己取数，但数据源是共用的（夜盘的 Hyperliquid 是同一个实例，
熔断也共用），数据源本身连不上时两边都受影响，盘中检测另有自己的提醒。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pandas as pd

from tickersentinel.barstore import NIGHT_COARSE_SOURCE, NIGHT_SOURCE, PERP_COARSE_SOURCE, PERP_SOURCE
from tickersentinel.config import is_pseudo
from tickersentinel.sources.base import NoDataError, SourceError
from tickersentinel.timeutil import utcnow

if TYPE_CHECKING:
    from tickersentinel.barstore import BarStore
    from tickersentinel.config import Settings
    from tickersentinel.jobs.night_sip import NightSources
    from tickersentinel.market_calendar import MarketCalendar
    from tickersentinel.sources.base import PriceSource
    from tickersentinel.sources.macro import MacroSource
    from tickersentinel.sources.prices_overnight import HyperliquidPriceSource

log = logging.getLogger(__name__)

# 往前多取一段：期货、利率在 Yahoo 上延迟 10–15 分钟，首尔、东京标明延迟 20 分钟（exchangeDataDelayedBy），最近几根还会被修正。
# 起点 = 上一轮查到的时刻往前这么多，所以延迟必须小于它：20 分钟时首尔、东京正好卡在边上，晚到一两分钟的 K 线就漏了。
OVERLAP = timedelta(minutes=40)
RECENT = timedelta(hours=2)
RETRY_FAILED = timedelta(minutes=30)  # 补历史失败的代码，隔这么久再试
CURVE_EVERY = timedelta(hours=12)
COMPACT_EVERY = timedelta(hours=24)
SPLIT_EVERY = timedelta(hours=6)  # 多久查一次拆股（Yahoo 拆股当天就有记录；库里拆股前的旧价格要换算，见 barstore.apply_split）
RESCAN_DAYS = 40  # 这么多天以内的拆股每次查都重扫：补历史（29 天）时混进来的旧价格（夜盘成交历史不换算）也换掉
_NO_SPLITS = ("=", "^", "-USD", ":")  # 期货、汇率、指数、加密货币、伪代码：不会拆股，不去查
_FUTURES_SUFFIX = (".CBT", ".CME", ".NYM", ".CMX", ".NYB")
REPAIR_EVERY = timedelta(minutes=30)  # 多久查一次有没有该用 SIP 修的美股交易日（jobs/sip_repair.py）


def may_split(symbol: str) -> bool:
    """股票 / ETF 才可能拆股（查拆股时跳过期货、汇率、指数、加密货币、议息的 ZQ 合约）。"""
    return not any(x in symbol for x in _NO_SPLITS) and not symbol.upper().endswith(_FUTURES_SUFFIX)
# 重启后夜盘最多往前补这么久（从库里最后一根 hyperliquid K 线接上，_night_start）：Hyperliquid 的 1 分钟线只保留最近 5000 根
# （约 3.5 天），再早的只有摊开的 5 分钟线。最后一根很久以前（合约下架过、断开好几天）时也只重取这么多，更早的缺口不再补。
NIGHT_CATCHUP = timedelta(days=3)
# 周末合约（决策 27）：重启后最多往前补这么久（Hyperliquid 的 5 分钟线保留约 17 天）；追补时合约之间停多久（秒）；
# 一次要补超过 PERP_BIG 的算追补；1 小时线每天刷一次，第一次往前取 HOURLY_DAYS 天（接口只保留最近 5000 根 ≈ 208 天）
PERP_CATCHUP = timedelta(days=16)
PERP_OVERLAP = timedelta(minutes=10)  # Hyperliquid 是实时的，最近几根不会再改，往前重取一小段就够
PERP_PACE = 3.0
PERP_BIG = timedelta(hours=6)
HOURLY_EVERY = timedelta(hours=24)
HOURLY_DAYS = 210
HOURLY_PACE = 6.0  # 第一次取整段 1 小时线时合约之间停多久（秒）：一次约 5000 根、权重约 100，13 个合约要压在每分钟 1200 以下（和夜盘检测共用）
NAVER_DAYS = timedelta(days=5)  # 起点早于这么久以前才用 yfinance 补更早的部分（Naver 保留约 6 个交易日 ≈ 8 个自然日）


@dataclass(frozen=True)
class Want:
    prepost: bool = True
    night: bool = False


@dataclass
class PerpStatus:
    """周末合约这一路的状态（不计入采集的失败轮数）。"""

    last_run: datetime | None = None
    last_ok: datetime | None = None
    last_error: str | None = None
    rows: int = 0
    hourly_at: datetime | None = None

    def to_json(self, contracts: int) -> dict[str, Any]:
        def iso(t: datetime | None) -> str | None:
            return t.isoformat() if t else None

        return {"contracts": contracts, "last_run": iso(self.last_run), "last_ok": iso(self.last_ok),
                "last_error": self.last_error, "rows": self.rows, "hourly_at": iso(self.hourly_at)}


@dataclass
class CollectStatus:
    last_run: datetime | None = None
    last_ok: datetime | None = None
    last_error: str | None = None
    failures: int = 0  # 连续失败的轮数
    rows: int = 0  # 上一轮写入的行数
    backfilling: list[str] = field(default_factory=list)

    def to_json(self, symbols: int) -> dict[str, Any]:
        return {"last_run": self.last_run.isoformat() if self.last_run else None,
                "last_ok": self.last_ok.isoformat() if self.last_ok else None,
                "last_error": self.last_error, "failures": self.failures, "rows": self.rows,
                "symbols": symbols, "backfilling": len(self.backfilling)}


def collect_targets(settings: "Settings", calendar: "MarketCalendar", now: datetime | None = None) -> dict[str, Want]:
    """要存的代码 → 怎么取（盘前盘后、夜盘）。同一个代码出现在几处时取并集。now 决定议息概率用哪几个月的 ZQ 合约。"""
    from tickersentinel.jobs.monitor import build_groups

    out: dict[str, Want] = {}

    def add(sym: str | None, prepost: bool, night: bool) -> None:
        if not sym or is_pseudo(sym):
            return
        old = out.get(sym)
        out[sym] = Want(prepost or (old.prepost if old else False), night or (old.night if old else False))

    if settings.macro.enabled:
        inds = [*settings.macro.indicators, *(i for th in settings.universe.active_themes for i in th.indicators)]
        for ind in inds:
            add(ind.symbol, True, False)
            add(ind.off_hours_symbol, True, False)
            add(ind.proxy_symbol, True, False)  # 收益率夜里没数据：存对应的国债期货，网页用它折算
        if settings.macro.fed_odds.enabled:
            from tickersentinel.fedwatch import rolling_contracts

            for sym in rolling_contracts(now or utcnow(), settings.macro.fed_odds.meetings):
                add(sym, True, False)
    for sym in settings.bars.extra_symbols:
        add(sym, True, False)
    try:
        groups = build_groups(settings, calendar)
    except Exception as exc:  # 配置或交易日历出问题：至少把宏观变量存下来
        log.warning("分钟线采集：监控分组失败，只采宏观变量：%s", exc)
        groups = []
    for g in groups:
        for s in g.fetch:
            add(s, g.prepost, g.night and g.hours.get(s) == "24x5")
    return out


class BarCollector:
    def __init__(self, settings: "Settings", calendar: "MarketCalendar", store: "BarStore", *,
                 day: "PriceSource | None" = None, night: "PriceSource | None" = None,
                 macro: "MacroSource | None" = None, korea: "PriceSource | None" = None,
                 sip: "PriceSource | None" = None, night_sip: "NightSources | None" = None,
                 perp: "HyperliquidPriceSource | None" = None, clock=utcnow):
        from tickersentinel.sources.prices_yfinance import YFinancePriceSource

        self.settings = settings
        self.calendar = calendar
        self.store = store
        self.day = day or YFinancePriceSource()
        self.night = night
        self.korea = korea  # sources.prices.korea: naver 时的 Naver 源（sources.korea_source），首尔股票用它采
        self.sip = sip  # Alpaca SIP（jobs/sip_repair.sip_source）：收盘后修补美股分钟线的成交量；None = 不修
        self.night_sip = night_sip  # Alpaca SIP + BOATS（jobs/night_sip.night_sources）：夜盘正股另存；None = 不取
        # 周末合约（决策 27）：默认用夜盘行情源里的 Hyperliquid（同一个实例、同一个熔断）；没有夜盘行情源时不采
        self.perp = perp if perp is not None else _hyperliquid_of(night)
        self.macro = macro
        self.clock = clock
        self.status = CollectStatus()
        self.perp_status = PerpStatus()
        self._perp_checked: dict[str, datetime] = {}  # 每个合约查到哪一刻（只在取成功时推进）
        self._perp_task: asyncio.Task | None = None
        self._targets: dict[str, Want] | None = None
        self._targets_month: tuple[int, int] | None = None  # 按哪个月算的（议息概率的 ZQ 合约按月滚动）
        self._checked: dict[str, datetime] = {}  # 这个进程里最后一次成功查到哪一刻（休市的代码不必每轮从库里最后一根重查）
        self._failed: dict[str, datetime] = {}  # 补历史失败的时刻
        # 夜盘（Hyperliquid）自己的“查到哪一刻”：只在夜盘取数成功时推进。白天的 _checked 夜里照样推进（yfinance 夜里没数据 = 休市），
        # 夜盘跟着它走的话，Hyperliquid 断掉的那段恢复后就永远补不回来了
        self._night_checked: dict[str, datetime] = {}
        self._backfill_task: asyncio.Task | None = None
        self._curve_at: datetime | None = None
        self._curve_done: set[int] = set()  # 这个进程里已经在次年取过整年的往年（库里没到年末最后一个工作日也不再取）
        self._compact_at: datetime | None = None
        self._split_at: datetime | None = None
        self._repair_at: datetime | None = None
        self._night_at: datetime | None = None
        self._lock = asyncio.Lock()

    @property
    def cfg(self):
        return self.settings.bars

    def targets(self) -> dict[str, Want]:
        from tickersentinel.fedwatch import et_month

        now = self.clock()
        if self._targets is None or (self.settings.macro.fed_odds.enabled and et_month(now) != self._targets_month):
            self._targets = collect_targets(self.settings, self.calendar, now)
            self._targets_month = et_month(now)
        return self._targets

    def reload(self) -> None:
        """监控范围变了（App.apply_scope）：下一轮重新算要采的代码，新代码自动补历史。"""
        self._targets = None

    def status_json(self) -> dict[str, Any]:
        out = self.status.to_json(len(self._targets or {}))
        codes = self.perp_codes()
        if codes:
            out["weekend"] = self.perp_status.to_json(len(codes))
        return out

    def perp_codes(self) -> list[str]:
        """要采的周末合约（weekend.perp_codes；没有 Hyperliquid 源时为空）。"""
        from tickersentinel.weekend import perp_codes

        return perp_codes(self.settings) if self.perp is not None else []

    # ───────── 每一轮 ─────────

    async def collect(self, now: datetime | None = None) -> int:
        """增量补一轮，返回写入的行数。从没采过的代码交给后台补历史（不等它）。"""
        async with self._lock:
            now = now or self.clock()
            self.status.last_run = now
            targets = self.targets()
            new = [s for s in targets if s not in self._checked and self.store.last_ts(s) is None]
            starts = {s: self._start(s, now) for s in targets if s not in new}
            rows, errors = 0, []
            for (prepost, _tier), syms in self._batches(starts, targets, now).items():
                start = max(min(starts[s] for s in syms), now - timedelta(days=max(self.cfg.backfill_days, 1)))
                try:
                    n, failed = await self._fetch_day(syms, start, now, prepost=prepost)
                    rows += n
                    if failed:  # 一部分代码取数失败（限流、网络）：其他照样入库，这几个下一轮从断掉的地方再取
                        sample = "、".join(sorted(failed)[:5]) + ("等" if len(failed) > 5 else "")
                        errors.append(f"{len(failed)} 个代码取数失败（{sample}）：{next(iter(failed.values()))[:150]}")
                except SourceError as exc:
                    errors.append(str(exc))
            night = [s for s in starts if targets[s].night]
            if night and self.night is not None:
                nstarts = {s: self._night_start(s, starts[s], now) for s in night}
                start = max(min(nstarts.values()), now - timedelta(days=max(self.cfg.backfill_days, 1)))
                try:
                    n, nfailed = await self._fetch_night(night, start, now)
                    rows += n
                    for s in night:
                        if s in nfailed:  # 这个合约这一次没取到（其余照常）：不推进它的游标
                            self._night_checked.setdefault(s, nstarts[s] + OVERLAP)
                        else:
                            self._night_checked[s] = now
                    if nfailed:
                        errors.append(f"夜盘取数失败（{'、'.join(sorted(nfailed)[:5])}）：{next(iter(nfailed.values()))[:150]}")
                except SourceError as exc:  # 夜盘取不到只少了夜盘：不推进夜盘的游标，下一轮从断掉的地方再取；计入失败
                    for s in night:
                        self._night_checked.setdefault(s, nstarts[s] + OVERLAP)
                    errors.append(f"夜盘取数失败（{'、'.join(sorted(night)[:5])}）：{str(exc)[:150]}")
            self.status.rows = rows
            if errors:
                self.status.failures += 1
                self.status.last_error = "；".join(errors)[:300]
                log.warning("分钟线采集失败（连续第 %d 轮）：%s", self.status.failures, self.status.last_error)
            else:
                self.status.failures = 0
                self.status.last_ok = now
            # 补历史失败过的（包括只补到一部分、库里已经有数据的）：过了 RETRY_FAILED 整段再补一次，把中间的空档填上
            retry = [s for s in self._failed if s in targets and s not in new]
            if new or retry:
                self._spawn_backfill(new + retry)
        self._spawn_perps(now)
        await self._housekeeping(now)
        return rows

    def _start(self, sym: str, now: datetime) -> datetime:
        last = self.store.last_ts(sym)
        checked = self._checked.get(sym)
        ref = max([t for t in (last, checked) if t is not None], default=now)
        return ref - OVERLAP

    def _night_start(self, sym: str, day_start: datetime, now: datetime) -> datetime:
        """夜盘的起点：夜盘自己的游标往前 OVERLAP。这个进程还没取过夜盘时（刚启动）从库里最后一根 hyperliquid K 线往前 OVERLAP
        ——不能用库里任意来源的最后一根：Hyperliquid 断开期间 04:00 以后 yfinance 的盘前 K 线照常入库，这时重启的话
        断掉的那段夜盘就永远补不回来了。最多往前 NIGHT_CATCHUP；库里一根 hyperliquid 都没有时和白天一样。"""
        checked = self._night_checked.get(sym)
        if checked is None:
            checked = self.store.last_ts(sym, source=NIGHT_SOURCE)  # 摊开的 5 分钟线（hyperliquid_5m）不算
            if checked is None:
                return day_start
            checked = max(checked, now - NIGHT_CATCHUP)
        return checked - OVERLAP

    @staticmethod
    def _batches(starts: dict[str, datetime], targets: dict[str, Want], now: datetime) -> dict[tuple[bool, str], list[str]]:
        """起点相近的合成一次下载：按（盘前盘后、最近 / 空档）分批。"""
        out: dict[tuple[bool, str], list[str]] = {}
        for s, start in starts.items():
            tier = "recent" if start >= now - RECENT else "gap"
            out.setdefault((targets[s].prepost, tier), []).append(s)
        return out

    async def _fetch_day(self, syms: list[str], start: datetime, end: datetime, *,
                         prepost: bool) -> tuple[int, dict[str, str]]:
        """取一批代码写进库。返回（写入的行数，{取数失败的代码: 原因}）。
        失败的代码（限流、网络；数据源在结果的 failed 里列出）不推进“查到哪一刻”：下一轮还从库里最后一根往前取，
        恢复后把断掉的那段补上。休市没数据的照常推进（不然周末每一轮都从周五重取）。"""
        from tickersentinel.sources.prices_naver_kr import is_korean

        kr = [s for s in syms if self.korea is not None and is_korean(s)]
        rest = [s for s in syms if s not in kr]
        rows, failed = 0, {}
        if rest:
            try:
                bars = await self.day.intraday_bars(rest, start=start, end=end + timedelta(minutes=1), prepost=prepost)
                failed = {s: e for s, e in (getattr(bars, "failed", None) or {}).items() if s in rest}
            except NoDataError:  # 休市、周末：这段时间本来就没有 K 线
                bars = {}
            except SourceError as exc:  # 整批出错（限流、Yahoo 宕机）：这几个记为失败，同一批的首尔股票照样走 Naver
                bars, failed = {}, {s: str(exc) for s in rest}
            rows += sum(self.store.upsert(s, df, "yfinance") for s, df in bars.items())
        if kr:
            n, bad = await self._fetch_korea(kr, start, end, prepost=prepost)
            rows += n
            failed.update(bad)
        for s in syms:
            if s not in failed:
                self._checked[s] = end
        return rows, failed

    async def _fetch_korea(self, syms: list[str], start: datetime, end: datetime, *,
                           prepost: bool) -> tuple[int, dict[str, str]]:
        """首尔股票：Naver（按市场记来源）；起点早于 NAVER_DAYS 以前时，Naver 最早那天之前的整天用 yfinance 补
        （只补整个首尔日期：起点在某天中间时从第二天 00:00 补起，免得同一天里一半 Naver、一半 yfinance；
        Naver 一根都没给的代码，最近 NAVER_DAYS 那几天也不拿 yfinance 顶）。
        Naver 出错的代码记为失败（不推进“查到哪一刻”），不改用 yfinance；yfinance 补更早部分失败的（整次出错或
        结果的 failed 里有它）也记为失败、进 _failed（过 RETRY_FAILED 整段重补），Naver 取到的照样入库。"""
        from tickersentinel.sources.prices_naver_kr import KST, day_start, first_day

        assert self.korea is not None
        try:
            bars = await self.korea.intraday_bars(syms, start=start, end=end + timedelta(minutes=1), prepost=prepost)
            failed = {s: e for s, e in (getattr(bars, "failed", None) or {}).items() if s in syms}
        except NoDataError:
            bars, failed = {}, {}
        except SourceError as exc:
            return 0, {s: str(exc) for s in syms}
        rows = 0
        if start < end - NAVER_DAYS:  # 补历史：更早的部分 Naver 已经没有了
            d0 = start.astimezone(KST).date()
            first = start if start == day_start(d0) else day_start(d0 + timedelta(days=1))  # 整天切开
            keep = day_start((end - NAVER_DAYS).astimezone(KST).date())  # Naver 保留期内的日期不用 yfinance
            cuts = {s: (day_start(d) if (d := first_day(bars.get(s))) else keep) for s in syms if s not in failed}
            cuts = {s: c for s, c in cuts.items() if c > first}
            if cuts:
                bad: dict[str, str] = {}
                try:
                    old = await self.day.intraday_bars(list(cuts), start=first, end=max(cuts.values()), prepost=prepost)
                except NoDataError:
                    old = {}
                except SourceError as exc:
                    old, bad = {}, {s: str(exc) for s in cuts}
                bad.update({s: e for s, e in (getattr(old, "failed", None) or {}).items() if s in cuts})
                for s, df in old.items():
                    if s in cuts and df is not None and len(df := df[(df.index >= first) & (df.index < cuts[s])]):
                        rows += self.store.upsert(s, df, "yfinance")
                if bad:
                    log.warning("分钟线采集：用 yfinance 补首尔更早的分钟线失败（%s）：%s", "、".join(bad),
                                next(iter(bad.values()))[:200])
                    now = self.clock()
                    for s, e in bad.items():
                        failed[s] = f"yfinance 补更早的部分失败：{e}"
                        self._failed[s] = now
        for s, df in bars.items():
            if df is None or df.empty:
                continue
            if "venue" in df.columns:
                for venue, part in df.groupby("venue"):
                    rows += self.store.upsert(s, part, f"naver_{venue}")
            else:
                rows += self.store.upsert(s, df, "naver")
        return rows, failed

    async def _fetch_night(self, syms: list[str], start: datetime, end: datetime) -> tuple[int, dict[str, str]]:
        """返回（写入的行数, {代码: 取数失败的原因}）：个别合约出错时其余照常入库（审查 prices-6）。"""
        bars = await self.night.overnight_bars(syms, start=start, end=end)
        failed = dict(getattr(bars, "failed", None) or {})
        rows = sum(self._store_hl(s, df, NIGHT_SOURCE, NIGHT_COARSE_SOURCE) for s, df in bars.items())
        return rows, failed

    def _store_hl(self, sym: str, df: pd.DataFrame | None, fine: str, coarse_source: str) -> int:
        """Hyperliquid 的 K 线入库：真 1 分钟线记 fine，摊开的 5 分钟线记 coarse_source。"""
        if df is None or df.empty:
            return 0
        # 1 分钟线已经取不到的那一截是 5 分钟线摊开的（prices_overnight.to_frame 的 coarse 列）：单独记来源，
        # 也不覆盖库里已有的（当时采下来的真 1 分钟线，BarStore.upsert 对 COARSE_SOURCES 的规则）
        coarse = df["coarse"].fillna(False).astype(bool) if "coarse" in df.columns else pd.Series(False, index=df.index)
        rows = self.store.upsert(sym, df[~coarse.to_numpy()], fine)
        part = df[coarse.to_numpy()]
        if len(part):
            # 库里这个 5 分钟桶已经有 K 线（当时采的真 1 分钟线）的整桶不补：没成交的分钟没有 K 线（占位不入库），
            # 摊开的行会插进这些空位、和真 1 分钟线混在一个桶里
            filled = self.store.filled_buckets(sym, part.index[0].floor("5min"),  # 按整桶查：桶里后面的真 1 分钟线也要算上
                                               part.index[-1].floor("5min") + pd.Timedelta(minutes=5))
            secs = (part.index - pd.Timestamp(0, tz="UTC")) // pd.Timedelta(seconds=1)
            part = part[[int(x) // 300 * 300 not in filled for x in secs]]
            rows += self.store.upsert(sym, part, coarse_source)
        return rows

    # ───────── 周末合约（决策 27）─────────

    def _spawn_perps(self, now: datetime) -> None:
        if not self.perp_codes() or (self._perp_task is not None and not self._perp_task.done()):
            return
        self._perp_task = asyncio.create_task(self._perps_round(now))

    async def _perps_round(self, now: datetime) -> None:
        try:
            await self.collect_perps(now)
            if self.perp_status.hourly_at is None or now - self.perp_status.hourly_at >= HOURLY_EVERY:
                await self.collect_hourly(now)
        except Exception:  # pragma: no cover - 合约出错不影响采集
            log.exception("分钟线库：周末合约出错")

    def _perp_start(self, code: str, now: datetime, catchup: timedelta) -> datetime:
        """合约的起点：游标往前 PERP_OVERLAP；这个进程还没取过时从库里最后一根接上（最多往前 catchup）。"""
        checked = self._perp_checked.get(code)
        if checked is None:
            last = self.store.last_ts(code)
            checked = now - catchup if last is None else max(last, now - catchup)
        return checked - PERP_OVERLAP

    async def collect_perps(self, now: datetime | None = None, *, catchup: timedelta = PERP_CATCHUP,
                            pace: float | None = None) -> dict[str, int]:
        """把每个合约从它的游标补到现在，只取休市时段（weekend.closed_windows）。返回 {合约: 写入的行数}（失败的记 -1）。
        不在休市时段、游标也已追上时不发请求。没上架 / 已下架的合约没有数据（游标照常推进）。"""
        from tickersentinel.weekend import closed_windows

        codes = self.perp_codes()
        if not codes:
            return {}
        assert self.perp is not None
        now = now or self.clock()
        pace = PERP_PACE if pace is None else pace
        self.perp_status.last_run = now
        wins = closed_windows(self.calendar, now - catchup - PERP_OVERLAP, now)
        out: dict[str, int] = {}
        errors: dict[str, str] = {}
        for code in codes:
            start = self._perp_start(code, now, catchup)
            pieces = [(max(a, start), b) for a, b in wins if b > start]
            if not pieces:
                self._perp_checked[code] = now
                continue
            n, ok = 0, True
            for a, b in pieces:
                try:
                    bars = await self.perp.intraday_bars([code], start=a, end=b)
                except NoDataError:
                    bars = {}
                except SourceError as exc:
                    errors[code], ok = str(exc), False
                    break
                if code in (getattr(bars, "failed", None) or {}):
                    errors[code], ok = bars.failed[code], False
                    break
                n += self._store_hl(code, bars.get(code), PERP_SOURCE, PERP_COARSE_SOURCE)
            out[code] = n if ok else -1
            if ok:
                self._perp_checked[code] = now
            if pace and (n or not ok) and (len(pieces) > 1 or pieces[-1][1] - pieces[0][0] > PERP_BIG):
                await asyncio.sleep(pace)  # 追补：别撞 Hyperliquid 的限流（和夜盘检测共用）
        self.perp_status.rows = sum(v for v in out.values() if v > 0)
        if errors:
            self.perp_status.last_error = f"{len(errors)} 个合约取数失败（{'、'.join(sorted(errors)[:5])}）：{next(iter(errors.values()))[:150]}"
            log.warning("分钟线库：周末合约%s", self.perp_status.last_error)
        else:
            self.perp_status.last_ok, self.perp_status.last_error = now, None
        if self.perp_status.rows:
            log.debug("分钟线库：周末合约写入 %d 行", self.perp_status.rows)
        return out

    async def collect_hourly(self, now: datetime | None = None, *, days: int = HOURLY_DAYS,
                             pace: float | None = None) -> dict[str, int]:
        """合约的 1 小时线（全部时段）存进 bars_1h：从库里最后一根往前 2 小时补到现在，库里没有的往前 days 天。返回 {合约: 行数}（失败 -1）。"""
        from tickersentinel.sources.prices_overnight import to_frame

        codes = self.perp_codes()
        if not codes:
            return {}
        assert self.perp is not None
        now = now or self.clock()
        pace = HOURLY_PACE if pace is None else pace
        out: dict[str, int] = {}
        failed = 0
        for code in codes:
            last = self.store.last_hourly(code)
            start = now - timedelta(days=days) if last is None else max(last - timedelta(hours=2), now - timedelta(days=days))
            try:
                coin = await self.perp.coin(code)
                if coin is None:
                    continue
                raw = await self.perp.candles(coin, "1h", start, now)
            except SourceError as exc:
                out[code], failed = -1, failed + 1
                log.warning("分钟线库：%s 的 1 小时线取数失败：%s", code, exc)
                continue
            out[code] = self.store.upsert_hourly(code, to_frame(raw).drop(columns="coarse"), "hyperliquid")
            if pace and last is None:
                await asyncio.sleep(pace)
        if not failed:
            self.perp_status.hourly_at = now
        return out

    # ───────── 补历史 ─────────

    def _spawn_backfill(self, symbols: list[str]) -> None:
        now = self.clock()
        todo = [s for s in symbols if not (s in self._failed and now - self._failed[s] < RETRY_FAILED)]
        if not todo or (self._backfill_task is not None and not self._backfill_task.done()):
            return
        self._backfill_task = asyncio.create_task(self.backfill(todo))

    async def backfill(self, symbols: list[str] | None = None, *, days: int | None = None,
                       now: datetime | None = None) -> dict[str, int]:
        """逐个代码补最近 days 天（默认 bars.backfill_days）。返回每个代码写入的行数（失败的记 -1）。"""
        now = now or self.clock()
        days = self.cfg.backfill_days if days is None else days
        targets = self.targets()
        symbols = list(symbols if symbols is not None else targets)
        start = now - timedelta(days=days)
        out: dict[str, int] = {}
        self.status.backfilling = list(symbols)
        try:
            for sym in symbols:
                want = targets.get(sym, Want())
                try:
                    n, failed = await self._fetch_day([sym], start, now, prepost=want.prepost)
                    if failed:  # 有一段没取到：取到的照样留着，记为失败，过 RETRY_FAILED 整段再补一次
                        raise SourceError(failed[sym])
                    if want.night and self.night is not None:
                        try:
                            got, nfailed = await self._fetch_night([sym], start, now)
                            n += got
                            if nfailed:
                                raise SourceError(nfailed.get(sym) or next(iter(nfailed.values())))
                        except SourceError as exc:  # 夜盘失败也记为失败：过 RETRY_FAILED 整段再补（白天的重写一遍不要紧）
                            raise SourceError(f"夜盘：{exc}") from exc
                    out[sym] = n
                    self._failed.pop(sym, None)
                    log.info("分钟线库：%s 补了 %d 行（最近 %d 天）", sym, n, days)
                except SourceError as exc:
                    out[sym] = -1
                    self._failed[sym] = self.clock()
                    log.warning("补分钟线历史失败（%s）：%s", sym, exc)
                if sym in self.status.backfilling:
                    self.status.backfilling.remove(sym)
        finally:
            self.status.backfilling = []
        return out

    async def wait_backfill(self) -> None:
        for task in (self._backfill_task, self._perp_task):
            if task is not None:
                await asyncio.gather(task, return_exceptions=True)

    # ───────── 收益率曲线、压缩 ─────────

    async def _housekeeping(self, now: datetime) -> None:
        if self.macro is not None and (self._curve_at is None or now - self._curve_at >= CURVE_EVERY):
            try:
                await self.collect_curve(now)
                self._curve_at = now
            except SourceError as exc:
                log.warning("财政部收益率曲线入库失败：%s", exc)
                self._curve_at = now - CURVE_EVERY + timedelta(hours=1)  # 一小时后再试
        if self._split_at is None or now - self._split_at >= SPLIT_EVERY:
            self._split_at = now
            try:
                await self.check_splits(now)
            except SourceError as exc:
                log.warning("查拆股失败（一小时后再试）：%s", exc)
                self._split_at = now - SPLIT_EVERY + timedelta(hours=1)
            except Exception:  # pragma: no cover - 查拆股出错不影响采集
                log.exception("查拆股出错")
        if self.sip is not None and (self._repair_at is None or now - self._repair_at >= REPAIR_EVERY):
            self._repair_at = now
            try:
                await self.repair_volume(now)
            except Exception:  # pragma: no cover - 修补出错不影响采集
                log.exception("分钟线库：SIP 修补出错")
        if self.night_sip is not None and (self._night_at is None or now - self._night_at >= REPAIR_EVERY):
            self._night_at = now
            try:
                await self.collect_night(now)
            except Exception:  # pragma: no cover - 夜盘正股出错不影响采集
                log.exception("分钟线库：夜盘正股出错")
        if self.cfg.keep_minute_days is not None and (self._compact_at is None or now - self._compact_at >= COMPACT_EVERY):
            self._compact_at = now
            try:
                n = await asyncio.to_thread(self.store.compact, now - timedelta(days=self.cfg.keep_minute_days))
                if n:
                    log.info("分钟线库：%d 行超过 %d 天的 1 分钟线压成了 5 分钟线", n, self.cfg.keep_minute_days)
            except Exception:  # pragma: no cover - 压缩失败不影响采集
                log.exception("分钟线库压缩失败")

    async def repair_volume(self, now: datetime | None = None, *, days: list[date] | None = None,
                            symbols: list[str] | None = None, force: bool = False):
        """用 SIP 整天替换美股分钟线（jobs/sip_repair.py）。days 不给时修最近 bars.sip_repair_days 个已经结束的美股交易日；
        symbols 不给时修库里和采集清单里所有像美股的代码。没有 SIP 源时什么都不做（返回 None）。"""
        from tickersentinel.jobs.sip_repair import due_days, repair

        if self.sip is None:
            return None
        now = now or self.clock()
        days = days if days is not None else due_days(self.calendar, now, self.cfg.sip_repair_days)
        syms = symbols if symbols is not None else list(dict.fromkeys([*self.targets(), *self.store.symbols()]))
        return await repair(self.store, self.sip, syms, days, force=force, now=now)

    async def collect_night(self, now: datetime | None = None, *, days: list[date] | None = None,
                            symbols: list[str] | None = None, force: bool = False):
        """夜盘正股另存（jobs/night_sip.py）。days 不给时取最近 bars.night_sip_days 个交易日的夜里还没取过的；
        symbols 不给时和成交量修补同一批代码。没有源时什么都不做（返回 None）。"""
        from tickersentinel.jobs.night_sip import collect_nights, due_nights

        if self.night_sip is None:
            return None
        now = now or self.clock()
        days = days if days is not None else due_nights(self.calendar, now, self.cfg.night_sip_days)
        syms = symbols if symbols is not None else list(dict.fromkeys([*self.targets(), *self.store.symbols()]))
        return await collect_nights(self.store, self.night_sip, syms, days, force=force, now=now)

    async def check_splits(self, now: datetime | None = None) -> dict[str, int]:
        """库里股票 / ETF 的拆股：查 Yahoo，按它换算过拆股的日收盘把还是旧价格的 K 线换算成新价格（BarStore.apply_split）。
        RESCAN_DAYS 以内的拆股每次都重扫（已经是新价格的不会再除），更早的换算过一次就跳过。返回 {代码: 换算的行数}。
        数据源没有 splits（测试替身、别的源）时什么都不做。"""
        now = now or self.clock()
        lookup = getattr(self.day, "splits", None)
        if lookup is None:
            return {}
        first = await asyncio.to_thread(self.store.first_ts)
        syms = [s for s in await asyncio.to_thread(self.store.symbols) if may_split(s)]
        if first is None or not syms:
            return {}
        events = await lookup(syms, first - timedelta(days=1))
        done: dict[str, int] = {}
        for sym, (evs, closes) in events.items():
            for day, ratio in evs:
                recent = (now.date() - day).days <= RESCAN_DAYS
                if not recent and await asyncio.to_thread(self.store.split_applied, sym, day):
                    continue
                n = await asyncio.to_thread(self.store.apply_split, sym, day, ratio, closes, now=now)
                if n:
                    done[sym] = done.get(sym, 0) + n
        return done

    async def collect_curve(self, now: datetime | None = None) -> int:
        """今年的全年逐日曲线；更早的年份库里没有、或者没到该年最后一个工作日（年底停机、12-31 的曲线晚于最后一次刷新）
        才取（treasury_years 年）。往年在次年 1 月 2 日以后取过一次，这个进程里就不再取（那一年确实缺最后几天时不每 12 小时重取）。"""
        if self.macro is None:
            return 0
        now = now or self.clock()
        have = self.store.curve(date(now.year - self.cfg.treasury_years + 1, 1, 1))
        last: dict[int, date] = {}
        for d in ([] if have.empty else have.index):
            last[d.year] = max(last.get(d.year, d), d)
        rows = 0
        for year in range(now.year - self.cfg.treasury_years + 1, now.year + 1):
            if year != now.year and (year in self._curve_done or (year in last and last[year] >= _last_weekday(year))):
                continue
            curves = await self.macro.treasury_year(year)
            rows += self.store.upsert_curve((c.day, c.yields) for c in curves)
            if year != now.year and now.date() >= date(year + 1, 1, 2):
                self._curve_done.add(year)
        return rows

    async def aclose(self) -> None:
        for task in (self._backfill_task, self._perp_task):
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        if self.sip is not None:
            await self.sip.aclose()
        if self.night_sip is not None:
            await self.night_sip.aclose()


def _hyperliquid_of(night: "PriceSource | None") -> "HyperliquidPriceSource | None":
    """夜盘行情源里的 Hyperliquid（OvernightPriceSource.night，或者本身就是）；没有为 None。"""
    from tickersentinel.sources.prices_overnight import HyperliquidPriceSource

    for src in (night, getattr(night, "night", None)):
        if isinstance(src, HyperliquidPriceSource):
            return src
    return None


def _last_weekday(year: int) -> date:
    """该年最后一个工作日（只看周末；12-31 财政部照常公布曲线）。"""
    d = date(year, 12, 31)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d
