"""新闻聚合：并发抓取所有新闻/公告源 → 时间过滤 → 去重。单个源失败不影响其他源。"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import datetime

from tickersentinel.config import Universe
from tickersentinel.models import NewsItem
from tickersentinel.news.dedupe import dedupe
from tickersentinel.sources.base import NewsQuery, NewsSource

log = logging.getLogger(__name__)


# 关键词检索用的语言（还要 settings.yaml 的 google_news_rss.editions 里有同名的版本才真的发请求）
LANGS: tuple[str, ...] = ("en", "ko", "zh")


class NewsHub:
    def __init__(self, sources: list[NewsSource], universe: Universe):
        self.sources = sources
        self.universe = universe
        self.last_errors: dict[str, str] = {}

    def build_query(self, symbols: list[str], start: datetime, end: datetime, *, include_sector: bool = True,
                    langs: tuple[str, ...] = LANGS, sector_of: list[str] | None = None) -> NewsQuery:
        """symbols 的公司新闻 + 板块新闻（这些代码所属主题的检索词，键为 SECTOR:<主题>；sector_of 指定按哪些代码的主题，
        默认就是 symbols——光模块股的异动只检索光模块的板块新闻，不检索存储芯片的）。"""
        queries: dict[str, dict[str, list[str]]] = {}
        sector_of = sector_of or symbols
        symbols = self.with_aliases(symbols)
        for sym in symbols:
            if sym in queries:
                continue
            try:
                queries[sym] = self.universe.get(sym).queries
            except KeyError:
                queries[sym] = {"en": [sym]}
            if sym not in self.universe.symbols and self.universe.underlying_map.get(sym) in symbols:
                queries[sym] = {}  # 持仓的另一个上市代码（ADR）：只取它的公告和公司新闻，关键词检索已由持仓的检索词覆盖
        if include_sector:
            queries.update(self.universe.sector_news(sector_of))
        return NewsQuery(start=start, end=end, symbols=tuple(symbols), queries=queries, langs=langs)

    def with_aliases(self, symbols: list[str]) -> list[str]:
        """带上同一家公司的另一个上市代码（underlying_map 里指向持仓的）：持仓是首尔主上市时带上美国 ADR（SKHY：SEC 公告、
        Finnhub 公司新闻只认美股代码），持仓是 ADR 时带上首尔主上市（000660.KS：DART 公告只认首尔代码）。各来源自己跳过不认的代码；
        别名的关键词检索置空（build_query），不会重复检索。"""
        out = list(symbols)
        for sym in symbols:
            out += [a for a in self.universe.aliases_of(sym) if a not in out]
        return out

    def relabel(self, items: list[NewsItem], asked: list[str]) -> list[NewsItem]:
        """为持仓带上的别名条目归到持仓名下（SKHY 的 6-K 记为 000660.KS 的公告，000660.KS 的 DART 公告记为 SKHY 的）。"""
        alias = {a: h for h in asked for a in self.universe.aliases_of(h) if a not in asked}
        if not alias:
            return items
        out = []
        for it in items:
            syms = tuple(dict.fromkeys(alias.get(x, x) for x in it.symbols))
            out.append(it if syms == it.symbols else replace(it, symbols=syms))
        return out

    async def collect(self, symbols: list[str], start: datetime, end: datetime, *, include_sector: bool = True,
                      langs: tuple[str, ...] = LANGS, sector_of: list[str] | None = None,
                      errors: dict[str, str] | None = None) -> list[NewsItem]:
        """errors：给了就把这一次失败的来源写进去（last_errors 是共用的，归因、简报、对话同时取新闻时会互相覆盖）。"""
        q = self.build_query(symbols, start, end, include_sector=include_sector, langs=langs, sector_of=sector_of)
        results = await asyncio.gather(*(src.fetch(q) for src in self.sources), return_exceptions=True)
        items: list[NewsItem] = []
        self.last_errors = {}
        for src, res in zip(self.sources, results):
            if isinstance(res, BaseException):
                self.last_errors[src.name] = f"{type(res).__name__}: {res}"
                if errors is not None:
                    errors[src.name] = self.last_errors[src.name]
                log.warning("新闻源 %s 失败：%s", src.name, res)
                continue
            items.extend(i for i in res if start <= i.published_at <= end)
        return dedupe(self.relabel(items, list(symbols)))

    async def aclose(self) -> None:
        for src in self.sources:
            try:
                await src.aclose()
            except Exception:  # pragma: no cover
                pass
