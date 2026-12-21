"""数据源接口。新增数据源时实现对应抽象类，并在 tickersentinel/sources/__init__.py 的工厂函数里注册。

约定：
- 所有网络调用都在 sources/ 下完成，必须设置超时；失败时抛 SourceError，由调用方决定降级。
- K 线 DataFrame：index 为 UTC 时间戳（分钟 K 线为该分钟起点），列至少包含 open/high/low/close/volume。
- 分钟数据可能包含盘前盘后，由调用方按交易时段过滤。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import date, datetime

import pandas as pd

from tickersentinel.models import Event, NewsItem, Quote


class SourceError(RuntimeError):
    """数据源请求失败（网络、限流、鉴权、格式变化等）。status：HTTP 状态码（不是 HTTP 层面的失败则为 None）。"""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class SourceUnavailable(SourceError):
    """连不上数据源：网络层面的错误（DNS 解析、连接、超时……）或重试完仍是 429 / 5xx。同一个数据源接下来的请求多半也一样，
    调用方可以据此暂停一会儿再试（Hyperliquid 的熔断，sources/prices_overnight.py）。是 SourceError 的子类，原来的处理不受影响。"""


class NoDataError(SourceError):
    """请求本身没出错，但这段时间一根 K 线都没有（休市、周末）——也可能是 Yahoo 静默失败，分不出来。
    是 SourceError 的子类：原来按 SourceError 处理的地方不受影响；分钟线采集（jobs/collect.py）据此不算失败。"""


class PriceSource(ABC):
    name: str = "price"

    @abstractmethod
    async def intraday_bars(
        self, symbols: list[str], start: datetime, end: datetime | None = None, *, prepost: bool = False
    ) -> dict[str, pd.DataFrame]:
        """1 分钟 K 线。缺数据的代码不出现在结果里。prepost=True 时含美股盘前盘后（04:00–20:00 美东）。"""

    async def overnight_bars(self, symbols: list[str], start: datetime, end: datetime | None = None
                             ) -> dict[str, pd.DataFrame]:
        """美股夜盘（美东 20:00–04:00，周日晚到周五凌晨）的 1 分钟 K 线，只含夜盘时段。默认没有这项数据；
        见 sources/prices_overnight.py。"""
        return {}

    @abstractmethod
    async def daily_bars(self, symbols: list[str], lookback_days: int) -> dict[str, pd.DataFrame]:
        """日 K 线（未复权 close；如有 adj_close 列则为复权价）。index 为不带时区的交易日日期。"""

    async def latest_quotes(self, symbols: list[str]) -> dict[str, Quote]:
        """最新价（含盘前盘后）与昨收。默认用日 K 线近似，子类可覆盖。"""
        daily = await self.daily_bars(symbols, lookback_days=10)
        out: dict[str, Quote] = {}
        for sym, df in daily.items():
            closes = df["close"].dropna()
            if len(closes) >= 2:
                out[sym] = Quote(sym, float(closes.iloc[-1]), float(closes.iloc[-2]), session="closed",
                                 day=closes.index[-1].date())
        return out

    async def aclose(self) -> None:  # noqa: B027 - 可选覆盖
        pass


@dataclass(frozen=True)
class NewsQuery:
    start: datetime
    end: datetime
    symbols: tuple[str, ...]
    # symbol（或 SECTOR）→ 语言 → 检索词
    queries: dict[str, dict[str, list[str]]] = field(default_factory=dict)
    langs: tuple[str, ...] = ("en", "ko", "zh")


class NewsSource(ABC):
    """新闻与公告来源（公告以 NewsItem(kind="filing") 返回）。"""

    name: str = "news"

    @abstractmethod
    async def fetch(self, q: NewsQuery) -> list[NewsItem]:
        ...

    async def aclose(self) -> None:  # noqa: B027
        pass


class EventSource(ABC):
    """事件来源（财报日、内部人拟减持、电话会预告……），由 events.hub.EventHub 定时汇总入库。

    collect() 返回事件日期落在 [start, end]（含两端）之间、与 symbols 相关的事件；
    不支持的代码直接跳过（例如 SEC 只管美股代码）；整个来源不可用时抛 SourceError，单个代码失败只记日志。
    """

    name: str = "events"
    scope: set[str] | None = None  # 只看这些代码（None 表示全部），由 EventHub 过滤后传入
    # 用 Universe 的哪个属性当 scope（如 "filing_symbols"、"holding_listings"：内部人减持只看持仓）；None = 不限定。
    # 构造时（sources.build_event_sources）和监控范围变化时（EventHub.update_scope）由 rescope 设好
    scope_from: str | None = None
    # 每次成功都返回窗口内的完整清单（宏观官方日程、按规则推算）：本轮没报告的未来宏观事件由 EventHub 从库里删掉（对账）
    authoritative: bool = False
    # 日期要跟着财报算的来源（招股书里“财报后第 N 天”解禁）：EventHub 等其余来源入库之后再收集它，
    # 并把这些代码在库里的财报放进 earnings（代码 → 财报事件）
    after_earnings: bool = False
    sparse: bool = False  # 平时一条都没有才是常态（解禁、指数调整）：体检时 0 条不算警告
    earnings: dict[str, list[Event]] = {}

    def complete(self) -> bool:
        """上一次 collect 返回的是不是完整清单；部分失败（例如美联储 calendar.json 没取到）时为 False，这一轮不对账。"""
        return True

    def rescope(self, universe) -> None:
        if self.scope_from:
            self.scope = set(getattr(universe, self.scope_from))

    @abstractmethod
    async def collect(self, symbols: list[str], start: date, end: date) -> list[Event]:
        ...

    async def aclose(self) -> None:  # noqa: B027
        pass


class OptionsSource(ABC):
    """期权链快照（第 4 阶段实现）。

    计划：每 poll_seconds 拉一次各标的近月期权链，返回 DataFrame：
    contract, expiry, strike, right(C/P), bid, ask, last, volume, open_interest, iv, delta, ts。
    候选实现：券商 API（Tradier / Schwab / IBKR，开户即有实时数据）、yfinance（延迟，仅原型）、Massive（付费逐笔）。
    """

    name: str = "options"

    @abstractmethod
    async def chain_snapshot(self, symbol: str, max_days_to_expiry: int = 60) -> pd.DataFrame:
        ...
