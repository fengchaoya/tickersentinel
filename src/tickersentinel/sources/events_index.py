"""指数成分调整：持仓被纳入 / 移出指数的日子。全部是规则解析，不调用大模型。指数的定期调仓日在 events_macro.py。

跟踪指数的基金在生效日**前一个交易日的收盘**前后集中换仓，成交量放大、收盘价被推动都发生在那一刻，所以事件日期记的是
换仓那天（时段“收盘”），生效日放在 details["effective"]。

- SPDJIEvents（spdji）：标普道琼斯指数公司的新闻稿。列表页 press.spglobal.com 每条标题形如 “X Set to Join S&P 500”，正文里有一张
  Effective Date / Index Name / Action / Company Name / Ticker 的表（2026-12-19 核对最近 5 份），按代码匹配持仓，已确认。
  RSS 只有最近 5 条、没有正文，所以读列表页。
- IndexNewsEvents（index_news）：纳斯达克 100 和罗素 1000 的官网对脚本返回 403 或没有公开名单，改用 Google News 的标题：
  标题里要有这家公司的名字 + “joins / added to”之类 + 指数名，排除“可能、会不会”，且至少两家媒体报道；只在定期调仓日前后查，
  日期按调仓规则推算，标“预计”。平时的临时纳入（快速纳入）不在这里面。
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta

import httpx

from tickersentinel.config import is_us_symbol
from tickersentinel.market_calendar import MarketCalendar
from tickersentinel.models import Event
from tickersentinel.sources.base import EventSource, SourceError
from tickersentinel.sources.events_lockup import clean
from tickersentinel.sources.events_macro import MONTH3, _months, quarterly_rebalance, russell_rebalance
from tickersentinel.sources.http import get_bytes, make_client, request
from tickersentinel.sources.news_google_rss import URL as GOOGLE_NEWS_URL
from tickersentinel.sources.news_google_rss import parse_feed
from tickersentinel.textutil import short_name
from tickersentinel.timeutil import ET, utcnow

log = logging.getLogger(__name__)

SPDJI_LIST_URL = "https://press.spglobal.com/index.php?s=2429&l=100"
SPDJI_HOST = "https://press.spglobal.com/"
SPDJI_LOOKBACK_DAYS = 35  # 新闻稿一般提前 3–15 天发

INDEX_NAMES = {"S&P 500": "标普 500", "S&P MidCap 400": "标普中盘 400", "S&P SmallCap 600": "标普小盘 600", "S&P 100": "标普 100",
               "Dow Jones Industrial Average": "道琼斯工业平均"}


# ───────────────────────── 标普新闻稿 ─────────────────────────

@dataclass(frozen=True)
class IndexChange:
    ticker: str
    index: str  # 官方英文名
    added: bool
    effective: date


def parse_spdji_list(page: str) -> list[tuple[date, str, str]]:
    """列表页 → [(发布日, 标题, 链接)]，只留讲成分调整的，新的在前。"""
    out: dict[str, tuple[date, str, str]] = {}
    for url, inner in re.findall(r'(?is)<a\b[^>]*\bhref="(https://press\.spglobal\.com/20\d\d-\d\d-\d\d-[^"]+)"[^>]*>(.*?)</a>', page):
        title = clean(inner)
        m = re.match(r"https://press\.spglobal\.com/(20\d\d)-(\d\d)-(\d\d)-", url)
        if m and re.search(r"(?i)\b(?:join|added to|removed from|replace)\b", title) and re.search(r"S&P|Dow Jones", title):
            try:
                out.setdefault(url, (date(*(int(x) for x in m.groups())), title, url))
            except ValueError:
                continue
    return sorted(out.values(), key=lambda x: x[0], reverse=True)  # 同一天的保持页面上的先后（页面是新的在前）


def _short_date(text: str) -> date | None:
    m = re.search(r"([A-Z][a-z]{2})[a-z]*\.? (\d{1,2}), (20\d\d)", text)
    try:
        return date(int(m.group(3)), MONTH3[m.group(1).lower()], int(m.group(2))) if m else None
    except (KeyError, ValueError):
        return None


def parse_spdji_release(page: str) -> list[IndexChange]:
    """新闻稿正文里的调整明细表。日期、指数名合并单元格时沿用上一行的。"""
    out = []
    for table in re.findall(r"(?is)<table\b.*?</table>", page):
        rows = [[clean(td) for td in re.findall(r"(?is)<t[dh]\b.*?</t[dh]>", tr)] for tr in re.findall(r"(?is)<tr\b.*?</tr>", table)]
        head = next((i for i, r in enumerate(rows) if {"effective date", "ticker", "action"} <= {c.lower() for c in r}), None)
        if head is None:
            continue
        cols = [c.lower() for c in rows[head]]
        last = [""] * len(cols)
        for r in rows[head + 1:]:
            if not any(r) or len(r) > len(cols):
                continue
            r = [""] * (len(cols) - len(r)) + r  # 左边的单元格被上面几行合并掉了
            r = [c or (last[i] if cols[i] in ("effective date", "index name") else "") for i, c in enumerate(r)]
            last = r
            row = dict(zip(cols, r))
            eff, action = _short_date(row["effective date"]), row["action"].lower()
            if eff and row["ticker"] and action.startswith(("add", "del", "remov")):
                out.append(IndexChange(row["ticker"].upper(), row.get("index name", ""), action.startswith("add"), eff))
    return out


def index_cn(name: str) -> str:
    return INDEX_NAMES.get(name, name)


def change_title(name: str, added: list[str], removed: list[str]) -> str:
    """added / removed：指数的中文名。同一天从一个指数换到另一个的写成“从 A 调入 B”。"""
    if added and removed:
        return f"{name} 从{'、'.join(removed)} 调入{'、'.join(added)}"
    return f"{name} 纳入{'、'.join(added)}" if added else f"{name} 被移出{'、'.join(removed)}"


def _slug(index: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", index.lower())


class SPDJIEvents(EventSource):
    """标普 500 / 400 / 600 的成分调整（持仓的）。"""

    name = "spdji"
    scope_from = "filing_symbols"
    sparse = True

    def __init__(self, names: dict[str, str], timeout: float = 20.0, client: httpx.AsyncClient | None = None, *,
                 calendar: MarketCalendar | None = None, today: Callable[[], date] | None = None):
        self.names = names
        self._own_client = client is None
        self._client = client or make_client(timeout)
        self.calendar = calendar or MarketCalendar()
        self._today = today or (lambda: utcnow().astimezone(ET).date())
        self._parsed: dict[str, list[IndexChange]] = {}  # 链接 → 明细（新闻稿发出后不变，改日期会另发一篇）

    async def aclose(self) -> None:
        if self._own_client:
            await self._client.aclose()

    async def collect(self, symbols: list[str], start: date, end: date) -> list[Event]:
        wanted = {s.upper().replace("-", "."): s for s in symbols if is_us_symbol(s)}
        if not wanted:
            return []
        page = (await request(self._client, SPDJI_LIST_URL, source=self.name)).text
        listed = parse_spdji_list(page)
        if not listed:
            raise SourceError(f"[spdji] 新闻稿列表里一条成分调整都没有（页面改版？）：{SPDJI_LIST_URL}")
        cutoff = self._today() - timedelta(days=SPDJI_LOOKBACK_DAYS)
        out: dict[str, Event] = {}
        recent = [x for x in listed if x[0] >= cutoff]
        failed: list[SourceError] = []
        for day, _title, url in reversed(recent):  # 旧的在前：改生效日的那篇盖掉原来的
            if url not in self._parsed:
                try:
                    changes = parse_spdji_release((await request(self._client, url, source=self.name)).text)
                except SourceError as exc:
                    log.warning("spdji：读取新闻稿失败，跳过：%s", exc)
                    failed.append(exc)
                    continue
                if not changes:
                    log.warning("spdji：新闻稿里没有解析出调整明细（格式变了？），下次再读：%s", url)
                    continue
                self._parsed[url] = changes
            for e in self._events(self._parsed[url], wanted, day, url):
                out[e.key] = e
        if recent and len(failed) == len(recent):
            raise SourceError(f"[spdji] {len(failed)} 篇新闻稿全部读取失败：{failed[-1]}", status=failed[-1].status)
        return sorted((e for e in out.values() if start <= e.day <= end), key=lambda e: (e.day, e.key))

    def _events(self, changes: list[IndexChange], wanted: dict[str, str], announced: date, url: str) -> list[Event]:
        groups: dict[tuple[str, date], list[IndexChange]] = {}
        for c in changes:
            if c.ticker in wanted:
                groups.setdefault((c.ticker, c.effective), []).append(c)
        out = []
        for (ticker, effective), cs in groups.items():
            sym = wanted[ticker]
            added, removed = [c.index for c in cs if c.added], [c.index for c in cs if not c.added]
            main = (added or removed)[0]
            out.append(Event(
                kind="index_change", symbol=sym, day=self.calendar.previous_session(effective).day, time_hint="收盘", confirmed=True,
                title=change_title(self.names.get(sym) or sym, [index_cn(x) for x in added], [index_cn(x) for x in removed]),
                key=f"index_change:{sym}:{_slug(main)}:{'add' if added else 'del'}:{effective.year}", source=self.name, url=url,
                details={"effective": effective.isoformat(), "announced": announced.isoformat(), "added": bool(added)}))
        return out


# ───────────────────────── 新闻标题 ─────────────────────────

@dataclass(frozen=True)
class NewsIndex:
    """靠新闻标题认的指数：名单在调仓日前多少天内公布。"""

    key: str
    name: str
    query: str
    pattern: str
    lead_days: int
    rebalance: Callable[[MarketCalendar, int, int], date | None]


NEWS_INDEXES = [
    NewsIndex("nasdaq100", "纳斯达克 100", "Nasdaq-100", r"nasdaq[- ]?100", 10, quarterly_rebalance),
    NewsIndex("russell1000", "罗素 1000", "Russell 1000", r"russell[- ]?1000", 30, russell_rebalance),
]
MIN_OUTLETS = 2
_SPECULATIVE = re.compile(r"(?i)\?|\b(?:could|may|might|would|should|eligible|likely|odds|predict\w*|expect\w*|candidates?|if|hopes?|potential\w*"
                          r"|speculat\w*|not|won't|snub\w*|miss(?:es|ed)?|bets?|poised|contenders?|possible|why)\b")
_BREAK = re.compile(r"(?i)[;|]|\b(?:as|while|after|rival|replac\w+|vs|over|than|but|when|amid|before|ahead)\b")
_ADD = r"(?:joins?|to join|joining|added to|to be added|be added to|enters?|to enter|wins? (?:a )?(?:spot|place) in|included in|inclusion in|addition to)"
_REMOVE = r"(?:removed from|dropped from|drops? out of|exits?|leaves?|to leave|booted from|deleted from|kicked out of|cut from)"

_ACTION = re.compile(r"(?i)\b(?:add(?:s|ed)?|join(?:s|ed|ing)?|enter(?:s|ed)?|exit(?:s|ed)?|leav(?:es|ing)|remov\w+|drop\w*|delet\w+|kick\w*"
                     r"|cuts?|boot\w*|out)\b")  # 名字和动词之间又出现一个动作：说的多半是另一家
# 名字和动词之间出现这些：主语换成了别家（“Micron supplier X to join”“Micron falls, X joins”）
_OTHER = re.compile(r"(?i)\b(?:suppliers?|partners?|backers?|backed|peers?|customers?|proxy|earnings|results|fall(?:s|ing)?|slides?|slips?|sinks?|tumbles?"
                    r"|jumps?|rises?|soars?|surges?|rall(?:y|ies)|gains?|climbs?|up|down)\b")
# 动词和指数名之间只能是这些词；指数名后面跟着行情词的（“joins Nasdaq 100 rally”）说的是涨跌
_LINK = (r"(?:\s+(?:the|elite|prestigious|tech-heavy|benchmark|U\.?S\.?|large-cap|broad-market|all-cap|FTSE|S&P 500|Nasdaq[- ]?100"
         r"|Russell[- ]?[123]000|and|index(?:es)?|indices)[®™]?,?)*\s+")
_MARKET = (r"(?![®™]?\s*(?:index\s+)?(?:rall(?:y|ies)|sell-?off|slump|rout|gains?|loss(?:es)?|rebounds?|declines?|surges?|slides?|slips?|falls?"
           r"|drops?|tumbles?|rises?|climbs?|jumps?|advances?|hits|closes?|ends|opens|top|leaders?"
           r"|futures|short ?list|watch ?list|value|growth|stocks? (?:rally|sell))\b|'s\b)")


def headline_action(title: str, name: str, index_pattern: str) -> str | None:
    """标题说的是不是“这家公司被纳入 / 移出这个指数”：返回 add / remove / None。名字要在动词前面，中间不能换话题
    （“Micron falls as Foo joins Nasdaq-100”不算），猜测性的标题不算。"""
    if _SPECULATIVE.search(title):
        return None
    who = rf"(?<![\w-]){re.escape(name)}(?![\w-])"
    for verb, action in ((_REMOVE, "remove"), (_ADD, "add")):
        for m in re.finditer(rf"{who}(?P<a>.{{0,70}}?)\b(?i:{verb})(?i:{_LINK})(?i:{index_pattern})(?i:{_MARKET})", title):
            if not any(p.search(m.group("a")) for p in (_BREAK, _ACTION, _OTHER)):
                return action
    m = re.search(rf"(?i:{index_pattern})(?: index)? (?i:adds|to add|welcomes|to include)\b"
                  rf"(?!\s*(?:[\d$]|to\b|nearly|about|almost|over|more))(?P<a>.{{0,70}}?){who}(?! (?:shares?|stock)\b)", title)
    if m and not any(p.search(m.group("a")) for p in (_BREAK, _ACTION, _OTHER)):
        return "add"
    return None


def english_name(display: str) -> str | None:
    """“美光 Micron” → “Micron”；中文名里夹的字母（SK海力士）不算，没有英文名返回 None。"""
    words = re.findall(r"(?<!\w)[A-Za-z][A-Za-z0-9&.'-]*(?!\w)", display)
    # 从持仓页“直接添加”的名字带公司后缀（“Anthropic, PBC”），新闻标题里不会这么写
    name = short_name(" ".join(w for w in words if w.upper() not in ("ADR", "ADS")))
    return name if len(name) >= 3 else None


class IndexNewsEvents(EventSource):
    """纳斯达克 100、罗素 1000 的纳入 / 移出（从新闻标题认，标“预计”）。"""

    name = "index_news"
    scope_from = "filing_symbols"
    sparse = True

    def __init__(self, names: dict[str, str], full_names: dict[str, str], timeout: float = 12.0,
                 client: httpx.AsyncClient | None = None, *, calendar: MarketCalendar | None = None,
                 today: Callable[[], date] | None = None):
        self.names = names
        self.full_names = full_names  # 代码 → 配置里的全名（“美光 Micron”），取其中的英文名去查
        self._own_client = client is None
        self._client = client or make_client(timeout)
        self.calendar = calendar or MarketCalendar()
        self._today = today or (lambda: utcnow().astimezone(ET).date())

    def rescope(self, universe) -> None:
        super().rescope(universe)
        self.full_names = {i.symbol: i.name for i in universe.watchlist}

    async def aclose(self) -> None:
        if self._own_client:
            await self._client.aclose()

    def windows(self, today: date) -> list[tuple[NewsIndex, date]]:
        """现在该查哪些指数：名单公布之后、调仓日之后一周之内。"""
        out = []
        for ix in NEWS_INDEXES:
            for y, m in _months(today - timedelta(days=7), today + timedelta(days=ix.lead_days)):
                d = ix.rebalance(self.calendar, y, m)
                if d and d - timedelta(days=ix.lead_days) <= today <= d + timedelta(days=7):
                    out.append((ix, d))
        return out

    async def collect(self, symbols: list[str], start: date, end: date) -> list[Event]:
        today = self._today()
        jobs = [(sym, en, ix, d) for ix, d in self.windows(today) if start <= d <= end
                for sym in symbols if is_us_symbol(sym) and (en := english_name(self.full_names.get(sym, "")))]
        res = await asyncio.gather(*(self._one(*j, today) for j in jobs), return_exceptions=True)
        failed = [r for r in res if isinstance(r, BaseException)]
        for exc in failed:
            log.warning("index_news：检索失败：%s", exc)
        if jobs and len(failed) == len(jobs):
            raise SourceError(f"[index_news] 全部 {len(jobs)} 个检索都失败：{failed[-1]}")
        return [r for r in res if isinstance(r, Event)]

    async def _one(self, sym: str, en: str, ix: NewsIndex, day: date, today: date) -> Event | None:
        first = day - timedelta(days=ix.lead_days)
        params = {"q": f'"{en}" "{ix.query}" when:{(today - first).days + 1}d', "hl": "en-US", "gl": "US", "ceid": "US:en"}
        items = parse_feed(await get_bytes(self._client, GOOGLE_NEWS_URL, params=params, source=self.name), symbol=sym, lang="en")
        outlets: dict[str, dict[str, str]] = {"add": {}, "remove": {}}  # 动作 → {媒体: 链接}
        for it in sorted(items, key=lambda i: i.published_at):
            if not first <= it.published_at.astimezone(ET).date() <= day + timedelta(days=1):
                continue
            if action := headline_action(it.title, en, ix.pattern):
                outlets[action].setdefault(it.source or it.url, it.url)
        action = max(outlets, key=lambda a: len(outlets[a]))
        hits = outlets[action]
        if len(hits) < MIN_OUTLETS or len(outlets["add"]) == len(outlets["remove"]):
            return None
        name = self.names.get(sym) or sym
        title = change_title(name, [ix.name], []) if action == "add" else change_title(name, [], [ix.name])
        return Event(kind="index_change", symbol=sym, day=day, time_hint="收盘", confirmed=False, title=title,
                     key=f"index_change:{sym}:{ix.key}:{'add' if action == 'add' else 'del'}:{day.year}-{day.month:02d}",
                     source=self.name, url=next(iter(hits.values())),
                     details={"added": action == "add", "outlets": len(hits),
                              "note": f"{len(hits)} 家媒体的标题提到；日期按指数的定期调仓规则推算，以指数公司公告为准"})
