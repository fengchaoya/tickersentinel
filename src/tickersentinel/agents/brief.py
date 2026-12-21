"""定时简报：盘前 / 收盘 / 周报。

流程：行情快照 → 新闻与公告（去重，盘前/收盘只取没推送过的）→ 近期财报日程 → 盘中异动回顾
     → 大模型撰写（未配置 key 时降级为标题列表）→ 推送 → 标记新闻已读。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Literal

import pandas as pd

from tickersentinel.agents.render import (
    filing_label,
    fmt_price,
    item_time,
    link,
    link_refs,
    news_tag,
    pct,
    primary_symbol,
    short_source,
)
from tickersentinel.config import BASKET_PREFIX, EXCHANGE_NAMES, Settings, Theme, exchange_of, is_us_symbol
from tickersentinel.detect.baseline import estimate_beta
from tickersentinel.detect.basket import add_baskets
from tickersentinel.events.digest import event_line, events_prompt_lines, local_day
from tickersentinel.events.hub import EventHub
from tickersentinel.llm.client import LLMClient
from tickersentinel.llm.prompts import BRIEF_FOCUS, brief_system
from tickersentinel.market_calendar import MarketCalendar
from tickersentinel.models import SECTOR, Event, Message, NewsItem, Quote, is_sector, sector_theme
from tickersentinel.news.hub import NewsHub
from tickersentinel.sources.base import PriceSource
from tickersentinel.storage import Storage
from tickersentinel.textutil import truncate
from tickersentinel.timeutil import ET, fmt_local, tz_abbr, utcnow, weekday_cn

log = logging.getLogger(__name__)


def _stale(q: Quote | None, today: date) -> bool:
    """美股报价的最新一笔成交早于今天（美东日期）：今天还没有成交（盘前简报时冷门同业常这样），
    price 是上一交易日最后一笔（常是盘后），prev_close 是再前一天的收盘——不是“较昨收”（2026-11-22 审查 agents-2）。"""
    return (q is not None and q.ts is not None and q.session in SESSION_TAGS and is_us_symbol(q.symbol)
            and q.ts.astimezone(ET).date() < today)


def _last_close(q: Quote | None, today: date) -> float | None:
    """今天（交易所日期）之前最近一个交易日的收盘价。有分钟数据时是 prev_close；
    只有日线时（session="closed"，如取不到盘前成交）price 就是日线最后一行的收盘：
    那一行早于今天时它才是“昨收”，否则（盘中/收盘后手动运行）仍取 prev_close。
    今天还没有成交的美股报价（_stale）：最后一笔是上一交易日盘中的，它约等于昨收；是盘前 / 盘后的，昨收不知道（None）。"""
    if q is None:
        return None
    if q.session == "closed" and (q.day is None or q.day < today):
        return q.price
    if _stale(q, today):
        return q.price if q.session == "regular" else None
    return q.prev_close


# 报价的时段（Quote.session）→ 简报里的说法；没有分钟数据（只有日线）的是最近一个交易日的收盘
SESSION_TAGS = {"pre": "盘前（较昨收）", "regular": "盘中（较昨收）", "post": "盘后（较昨收）"}
CLOSE_TAG = "最近收盘"
# 今天还没有成交的美股报价（_stale）：上一交易日盘前 / 盘后的最后一笔较前一日收盘；最后一笔在盘中的就是最近收盘
STALE_NAMES = {"pre": "上一交易日盘前", "post": "上一交易日盘后"}
STALE_TAGS = {k: f"{v}（较前一日收盘）" for k, v in STALE_NAMES.items()}


def _session_tag(q: Quote, today: date) -> str:
    if _stale(q, today):
        return STALE_TAGS.get(q.session or "", CLOSE_TAG)
    return SESSION_TAGS.get(q.session or "", CLOSE_TAG)


def _stale_note(sym: str, q: Quote | None, today: date) -> str:
    """“，上一交易日盘后 $110.00（较前一日收盘 +10.0%）”：今天还没有成交、最后一笔在上一交易日盘前 / 盘后时；否则空。"""
    if not _stale(q, today) or q.session not in STALE_NAMES or q.price is None:
        return ""
    return f"，{STALE_NAMES[q.session]} {fmt_price(sym, q.price)}（较前一日收盘 {pct(q.change_pct)}）"


def _by_session(quotes: dict[str, Quote], u, today: date) -> dict[str, list[tuple[str, float]]]:
    """按报价时段分组：{"盘前（较昨收）": [(名称, 涨跌%)…], "最近收盘": […]}，盘前在前；没有涨跌的跳过。
    today（美东日期）：今天还没有成交的美股报价归到“上一交易日盘后（较前一日收盘）”或“最近收盘”。"""
    out: dict[str, list[tuple[str, float]]] = {}
    for tag in [*SESSION_TAGS.values(), *STALE_TAGS.values(), CLOSE_TAG]:
        xs = [(u.label(sym), x.change_pct) for sym, x in quotes.items()
              if x.change_pct is not None and _session_tag(x, today) == tag]
        if xs:
            out[tag] = xs
    return out


# 盘前 / 收盘简报回看“上一份简报之后”的新闻，最多回看这么久（三天长周末 + 余量）
MAX_GAP_HOURS = 96

BriefKind = Literal["premarket", "close", "weekly"]
TITLES = {"premarket": "☀️ 盘前简报", "close": "🌙 收盘简报", "weekly": "📅 周报"}


@dataclass
class BriefResult:
    message: Message
    items: list[NewsItem]
    used_llm: bool


class BriefBuilder:
    def __init__(self, settings: Settings, calendar: MarketCalendar, prices: PriceSource, news: NewsHub,
                 events: EventHub | None, storage: Storage, llm: LLMClient):
        self.settings = settings
        self.calendar = calendar
        self.prices = prices
        self.news = news
        self.events = events
        self.storage = storage
        self.llm = llm

    # ───────── 主流程 ─────────

    async def build(self, kind: BriefKind, now: datetime | None = None) -> BriefResult:
        now = now or utcnow()
        s = self.settings
        start = self.window_start(kind, now)

        snapshot = await self._snapshot(kind, now)
        try:
            items = await self.news.collect(s.universe.symbols, start, now)
            # 马上拷一份：NewsHub 是和归因、对话共用的，等大模型写简报期间别处的 collect 会把 last_errors 换掉
            news_errors = dict(self.news.last_errors)
        except Exception as exc:
            log.warning("简报获取新闻失败：%s", exc)
            items, news_errors = [], {"news": f"{type(exc).__name__}"}
        if kind != "weekly":
            items = self.storage.unseen(items)
        items = self._select(items)
        events = self._events(kind, now)
        recap = self._alerts_recap(kind, now)

        body, used_llm = None, False
        if self.llm.available("brief"):
            try:
                res = await self.llm.complete(
                    "brief",
                    system=brief_system(s),
                    prompt=self._prompt(kind, now, snapshot, items, events, recap),
                )
                body, used_llm = link_refs(res.text, items), True
            except Exception as exc:
                log.exception("简报调用大模型失败，改用降级排版")
                snapshot = [*snapshot, f"（大模型调用失败：{type(exc).__name__}）"]
        if body is None:
            body = self._fallback(snapshot, items, events, recap)
        if kind == "weekly" and s.briefs.weekly.linkage_check and self.prices is not None:
            from tickersentinel.scope.health import linkage_report

            health = await linkage_report(s, self.prices, brief=True)  # 只有发现问题才有内容；失败返回空，不影响周报
            if health:
                body += "\n\n" + health
        if news_errors:
            body += "\n\n⚠️ 部分数据源失败：" + "；".join(f"{k}" for k in news_errors)
        title = f"{TITLES[kind]} · {fmt_local(now, s.tz, '%m-%d')} {weekday_cn(now, s.tz)}"
        return BriefResult(Message(title=title, body=body, kind="brief"), items, used_llm)

    def window_start(self, kind: BriefKind, now: datetime) -> datetime:
        """新闻窗口的起点：至少回看 lookback_hours；盘前 / 收盘简报再往前延到上一份盘前或收盘简报（最多 MAX_GAP_HOURS），
        否则周六周报之后到周一盘前之间、节假日前后的新闻和公告哪份简报都不收。已读过的条目由 storage.unseen 过滤，重叠无妨。"""
        start = now - timedelta(hours=getattr(self.settings.briefs, kind).lookback_hours)
        if kind in ("premarket", "close"):
            last = self.storage.last_brief_at(("premarket", "close"))
            if last is not None and last < start:
                start = max(last, now - timedelta(hours=MAX_GAP_HOURS))
        return start

    def _select(self, items: list[NewsItem]) -> list[NewsItem]:
        """交给模型的条目，按时间倒序。公告单独算名额（最多 llm.brief_max_items 条，平时远远不到）；新闻每个标的（及行业）
        最多 max_news_per_symbol 条、合计不超过 llm.brief_max_items，按标的轮流取各自最新的一条（持仓先，其余按各自最新那条的时间）。
        原来先挑好再整体按时间截断：新闻多的几个小时占满名额，更早的新闻和公告全被截掉——2026-12 实盘核查里每份盘前简报
        只覆盖最近约 3 小时，首尔交易时段的新闻、交易所问询和公司答复一条都没进。"""
        s = self.settings
        cap, limit = s.briefs.max_news_per_symbol, s.llm.brief_max_items
        newest = sorted(items, key=lambda x: x.published_at, reverse=True)
        filings = [it for it in newest if it.kind == "filing"][:limit]
        queues: dict[str, list[NewsItem]] = {}
        for it in newest:
            if it.kind != "filing":
                q = queues.setdefault(primary_symbol(it) or SECTOR, [])
                if len(q) < cap:
                    q.append(it)
        held = set(s.universe.symbols)
        order = sorted(queues, key=lambda k: (k not in held, -queues[k][0].published_at.timestamp()))
        news: list[NewsItem] = []
        for rank in range(cap):
            for k in order:
                if len(news) >= limit:
                    break
                if rank < len(queues[k]):
                    news.append(queues[k][rank])
        return sorted([*filings, *news], key=lambda x: x.published_at, reverse=True)

    def _sector_name(self, tag: str) -> str:
        """SECTOR:memory → “行业·存储芯片”（只有一个主题时就写“行业”）。"""
        u = self.settings.universe
        th = u.themes.get(sector_theme(tag) or "")
        return f"行业·{th.name}" if th is not None and len(u.active_themes) > 1 else "行业"

    def _news_tag(self, it: NewsItem) -> str:
        sec = next((x for x in it.symbols if is_sector(x)), None)
        return news_tag(it, self._sector_name(sec) if sec else "行业")

    def _events(self, kind: BriefKind, now: datetime) -> list[Event]:
        """事件日历（由 EventHub 定时刷新入库）里今天起的事件；周报看得更远。"""
        if self.events is None:
            return []
        s = self.settings
        days = s.events.digest.days_ahead if kind == "weekly" else s.briefs.events_days_ahead
        today = now.astimezone(s.tz).date()
        try:
            evs = self.events.upcoming(today - timedelta(days=1), today + timedelta(days=days + 1))
        except Exception as exc:
            log.warning("读取事件日历失败：%s", exc)
            return []
        return [e for e in evs if today <= local_day(e, s.tz) <= today + timedelta(days=days)]

    def _alerts_recap(self, kind: BriefKind, now: datetime) -> list[str]:
        tz = self.settings.tz
        if kind == "premarket":
            return []
        start = now - timedelta(hours=14 if kind == "close" else 24 * 7)
        lines = []
        for a in self.storage.alerts_between(start, now):
            summary = self.storage.attribution_summary(a.id) if a.id else None
            when = fmt_local(a.ts, tz, "%H:%M" if kind == "close" else "%m-%d %H:%M")
            lines.append(f"- {when} {self.settings.universe.display(a.symbol)} {a.headline.short(a.ref_label)}" + (f" → {summary}" if summary else ""))
        return lines

    # ───────── 行情快照 ─────────

    async def _snapshot(self, kind: BriefKind, now: datetime) -> list[str]:
        try:
            if kind == "premarket":
                return await self._premarket_snapshot(now)
            if kind == "close":
                return await self._close_snapshot(now)
            return await self._weekly_snapshot()
        except Exception as exc:
            log.warning("行情快照失败：%s", exc)
            return [f"- 行情获取失败：{type(exc).__name__}: {truncate(str(exc), 120)}"]

    def _sector_rows(self) -> list[tuple[Theme, str | None, list[str]]]:
        """简报里每个生效主题一行：(主题, 基准, 同业)。只有一个主题时不写主题名，和原来一样。
        基准是主题自己的（basket → 整个主题的篮子），不取某只持仓的 benchmark_for：持仓本身也是同业时那是
        不含它的篮子（basket:<主题>:-<代码>，2026-11-22 审查 detect-2）。"""
        rows = []
        for th in self.settings.universe.active_themes:
            bench = (th.basket_code if th.basket else th.benchmark.strip()) or None
            rows.append((th, bench, list(th.peers)))
        return rows

    def _holding_baskets(self) -> list[str]:
        """各标的自己的篮子基准（含留一法篮子 basket:<主题>:-<代码>）：收盘简报拆分“板块 / 个股”要用。"""
        u = self.settings.universe
        return [b for s in u.symbols if (b := u.benchmark_for(s)) and b.startswith(BASKET_PREFIX)]

    def _sector_label(self, th: Theme, bench: str | None) -> str:
        u = self.settings.universe
        name = u.label(bench) if bench else "—"
        return name if len(u.active_themes) <= 1 else f"{th.name}（{name}）"

    def _fetch_list(self, extra: list[str]) -> list[str]:
        """取行情的代码：篮子换成成分。"""
        u = self.settings.universe
        out: list[str] = []
        for s in [*u.symbols, *(b for _, b, _ in self._sector_rows() if b), *extra]:
            for x in (u.basket_members(s) if s.startswith(BASKET_PREFIX) else [s]):
                if x not in out:
                    out.append(x)
        return out

    async def _premarket_snapshot(self, now: datetime) -> list[str]:
        u = self.settings.universe
        today = self.calendar.exchange_date(now)
        adrs = {i.symbol: a for i in u.holdings if (a := u.adr_of(i.symbol)) is not None}
        extra = [x for a in adrs.values() for x in (a.symbol, a.fx_symbol) if x]
        syms = self._fetch_list([*u.us_peers, *u.foreign_refs, *extra])
        q = await self.prices.latest_quotes(syms)
        lines = []
        for inst in u.holdings:
            sq = q.get(inst.symbol)
            if not is_us_symbol(inst.symbol):  # 海外持仓（首尔 000660.KS）：当地最近一个交易日的收盘，和它的美国 ADR
                lines.append(self._foreign_holding_line(inst, sq, q, adrs.get(inst.symbol)))
                continue
            last_close = _last_close(sq, today)
            line = f"- {inst.symbol}：昨收 {fmt_price(inst.symbol, last_close)}" + _stale_note(inst.symbol, sq, today)
            if sq and sq.session == "pre" and sq.price is not None and not _stale(sq, today):
                line += f"，盘前 {fmt_price(inst.symbol, sq.price)}（{pct(sq.change_pct)}）"
            if inst.underlying and (uq := q.get(inst.underlying)) and uq.price is not None:
                day = f" {uq.day:%m-%d}" if uq.day else ""
                line += f"；{u.label(inst.underlying)}{day} 收 {fmt_price(inst.underlying, uq.price)}（{pct(uq.change_pct)}）"
                fx = q.get(inst.fx_symbol) if inst.fx_symbol else None
                if fx and fx.price and inst.adr_ratio and last_close:
                    # ADR 相对首尔股价长期有溢价（上市以来均值约 +36%），所以展示溢价水平而不是“隐含价较昨收”
                    implied = uq.price / inst.adr_ratio / fx.price
                    line += f" → 折合 ${implied:,.2f}，ADR 溢价 {pct((last_close / implied - 1) * 100)}"
            lines.append(line)
        multi = len(u.active_themes) > 1
        for th, bench, peer_list in self._sector_rows():
            label = self._sector_label(th, bench)
            if bench and bench.startswith(BASKET_PREFIX):
                groups = _by_session({m: q[m] for m in u.basket_members(bench) if m in q}, u, today)
                if groups:  # 成分有的在盘前、有的只有最近收盘（海外）：分开平均，不把盘前涨跌说成上一交易日
                    one = len(groups) == 1
                    lines.append(f"- 板块 {label}：" + "｜".join(
                        f"成分{tag}平均 {pct(sum(v for _, v in xs) / len(xs))}" + ("" if one else f"（{len(xs)} 只）")
                        for tag, xs in groups.items()))
            elif bench and (bq := q.get(bench)) is not None:
                lines.append(f"- 板块 {label}：昨收 {fmt_price(bench, _last_close(bq, today))}" + _stale_note(bench, bq, today)
                             + (f"，盘前 {pct(bq.change_pct)}" if bq.session == "pre" and not _stale(bq, today) else ""))
            # 同业按各自报价的时段分组：美股同业有盘前成交时是盘前较昨收，海外同业是最近一个交易日的收盘
            for tag, xs in _by_session({p: q[p] for p in peer_list if p in q}, u, today).items():
                lines.append(f"- {th.name + ' ' if multi else ''}同业{tag}：" + "｜".join(f"{name} {pct(v)}" for name, v in xs))
        return lines

    def _foreign_holding_line(self, inst, sq: Quote | None, q: dict[str, Quote], adr) -> str:
        """“000660.KS：首尔 11-06 收 ₩1,132,000（-10.4%）；SKHY 昨收 $123.45 → 折合 $78.10，ADR 溢价 +58.1%”。
        Naver 报价在 NXT 盘前 / 盘后时写“盘后 ₩…”（较前一交易日收盘）。"""
        sym = inst.symbol
        where = EXCHANGE_NAMES.get(exchange_of(sym) or "", "")
        if sq is None or sq.price is None:
            return f"- {sym}：{where}行情取不到"
        if sq.session in ("pre", "post", "regular"):
            tag = {"pre": "盘前", "post": "盘后", "regular": "盘中"}[sq.session]
            line = f"- {sym}：{where}{tag} {fmt_price(sym, sq.price)}（较昨收 {pct(sq.change_pct)}）"
        else:
            day = f" {sq.day:%m-%d}" if sq.day else ""
            line = f"- {sym}：{where}{day} 收 {fmt_price(sym, sq.price)}（{pct(sq.change_pct)}）"
        aq = q.get(adr.symbol) if adr is not None else None
        if aq is not None:
            today = self.calendar.exchange_date(utcnow())
            adr_close = _last_close(aq, today)
            line += f"；{adr.symbol} 昨收 {fmt_price(adr.symbol, adr_close)}" + _stale_note(adr.symbol, aq, today)
            fx = q.get(adr.fx_symbol) if adr.fx_symbol else None
            if fx and fx.price and adr.adr_ratio and adr_close:
                implied = sq.price / adr.adr_ratio / fx.price  # ADR 相对首尔股价长期有溢价，展示溢价水平
                line += f" → 折合 ${implied:,.2f}，ADR 溢价 {pct((adr_close / implied - 1) * 100)}"
            if aq.session == "pre" and aq.price is not None and not _stale(aq, today):
                line += f"，盘前 {fmt_price(adr.symbol, aq.price)}（{pct(aq.change_pct)}）"
        return line

    async def _close_snapshot(self, now: datetime) -> list[str]:
        u = self.settings.universe
        holding_baskets = self._holding_baskets()
        syms = self._fetch_list([*u.us_peers, *holding_baskets])
        daily = await self.prices.daily_bars(syms, lookback_days=self.settings.monitor.price.beta_lookback_days + 5)
        today = self.calendar.exchange_date(now)
        baskets = {b: u.basket_members(b) for b in [*(b for _, b, _ in self._sector_rows() if b), *holding_baskets]
                   if b.startswith(BASKET_PREFIX)}
        if baskets:
            _, daily = add_baskets(baskets, daily=daily)

        def day_change(sym: str) -> tuple[float | None, float | None]:
            df = daily.get(sym)
            if df is None or len(df) < 2:
                return None, None
            c = df["close"].dropna()
            if c.index[-1].date() != today:
                return float(c.iloc[-1]), None  # 今天的数据还没出来
            return float(c.iloc[-1]), (float(c.iloc[-1]) / float(c.iloc[-2]) - 1) * 100

        lines = []
        for sym in u.symbols:
            close, chg = day_change(sym)
            line = f"- {sym}：收 {fmt_price(sym, close)}（{pct(chg)}）"
            bench = u.benchmark_for(sym)
            bchg = day_change(bench)[1] if bench else None
            if chg is not None and bchg is not None:
                beta, fb = estimate_beta(daily.get(sym), daily.get(bench), before=today,
                                         lookback=self.settings.monitor.price.beta_lookback_days)
                line += f"｜板块贡献 {pct(beta * bchg)}（β{beta:.2f}）｜个股特异 {pct(chg - beta * bchg)}"
            lines.append(line)
        multi = len(u.active_themes) > 1
        for th, bench, peer_list in self._sector_rows():
            if bench:
                lines.append(f"- 板块 {self._sector_label(th, bench)}：{pct(day_change(bench)[1])}")
            peers = [f"{u.label(p)} {pct(day_change(p)[1])}" for p in peer_list if is_us_symbol(p)]
            if peers:
                lines.append(f"- {th.name + ' ' if multi else ''}同业：" + "｜".join(peers))
        return lines

    async def _weekly_snapshot(self) -> list[str]:
        u = self.settings.universe
        daily = await self.prices.daily_bars(self._fetch_list(u.peers), lookback_days=15)
        baskets = {b: u.basket_members(b) for _, b, _ in self._sector_rows() if b and b.startswith(BASKET_PREFIX)}
        if baskets:
            _, daily = add_baskets(baskets, daily=daily)
        benches = [b for _, b, _ in self._sector_rows() if b]
        syms = list(dict.fromkeys([*u.symbols, *benches, *u.peers]))
        lines = []
        for sym in syms:
            df = daily.get(sym)
            if df is None or df.empty:
                continue
            c = df["close"].dropna()
            last_day = c.index[-1]
            base = c[c.index <= last_day - pd.Timedelta(days=7)]
            if base.empty:
                continue
            chg = (float(c.iloc[-1]) / float(base.iloc[-1]) - 1) * 100
            lines.append(f"- {u.label(sym)}：本周 {pct(chg)}，收 {fmt_price(sym, float(c.iloc[-1]))}")
        return lines

    # ───────── 文本 ─────────

    def _prompt(self, kind: BriefKind, now: datetime, snapshot: list[str], items: list[NewsItem],
                events: list[Event], recap: list[str]) -> str:
        tz = self.settings.tz
        parts = [
            BRIEF_FOCUS[kind],
            f"【时间】{fmt_local(now, tz, '%Y-%m-%d %H:%M')} {tz_abbr(now, tz)} {weekday_cn(now, tz)}",
            # 本地小模型常把日期对应的星期算错：直接给出未来一周的对照
            "【日期参照】" + "、".join(f"{fmt_local(d, tz, '%m-%d')} {weekday_cn(d, tz)}"
                                     for d in (now + timedelta(days=i) for i in range(8))),
            "【行情】", *(snapshot or ["（无）"]),
        ]
        if events:
            parts += ["【近期日程】（宏观：议息、经济数据、国债拍卖、休市等；公司：财报、内部人拟减持、解禁、指数纳入 / 移出等）",
                      *events_prompt_lines(events, tz)]
        if recap:
            parts += ["【盘中异动记录】", *recap]
        parts.append("【新闻与公告条目】（编号. [时间|来源|相关标的] 标题 — 摘要）")
        for i, it in enumerate(items, 1):
            tag = self._news_tag(it)
            src = filing_label(it) if it.kind == "filing" else (it.source or it.provider)
            summary = f" — {truncate(it.summary, 160)}" if it.summary else ""
            parts.append(f"{i}. [{item_time(it, tz)}|{src}|{tag}] {it.title}{summary}")
        if not items:
            parts.append("（本时段没有新的新闻条目）")
        return "\n".join(parts)

    def _fallback(self, snapshot: list[str], items: list[NewsItem], events: list[Event], recap: list[str]) -> str:
        u, tz = self.settings.universe, self.settings.tz
        parts = ["**行情**", *(snapshot or ["- （无）"])]
        if events:
            parts += ["", "**近期日程**", *[event_line(e, tz) for e in events]]
        if recap:
            parts += ["", "**盘中异动**", *recap]
        parts += ["", "**新闻**（未配置大模型，仅列标题）"]
        primary = {id(i): primary_symbol(i) for i in items}
        groups = [*u.symbols, *dict.fromkeys(p for p in primary.values() if p and is_sector(p))]
        for g in groups:
            sel = [i for i in items if primary[id(i)] == g][:5]
            if not sel:
                continue
            parts.append(f"{self._sector_name(g) if is_sector(g) else g}：")
            parts += [f"- {item_time(i, tz, '%H:%M')} {link(truncate(i.title, 70), i.url)} — {short_source(i)}" for i in sel]
        if not items:
            parts.append("- 本时段没有新的新闻")
        return "\n".join(parts)
