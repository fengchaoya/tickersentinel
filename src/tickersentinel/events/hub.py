"""事件汇总：定时从各来源收集事件 → 归并到监控标的 → 同一事件多个来源时取最可靠的 → 入库并记录变化。

可靠程度：手工录入 > 公司 / 交易所公告（SEC 6-K、Form 144、JPX 官方日程、韩国 DART）> Finnhub > yfinance 估计。
已确认的事件不会被估计日期覆盖（见 Storage.upsert_event）。
海外主上市代码的事件并入对应的监控标的（000660.KS 的财报 = SKHY 的财报），避免同一件事出现两次。
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta

from tickersentinel.config import Settings
from tickersentinel.models import (
    EARNINGS_FOLD_DAYS, EARNINGS_MATCH_DAYS, EVENT_SOURCE_RANK, Event, earnings_alt_key, earnings_key,
)
from tickersentinel.sources.base import EventSource
from tickersentinel.storage import Storage
from tickersentinel.timeutil import utcnow

log = logging.getLogger(__name__)

LAST_REFRESH_KEY = "events:last_refresh"


@dataclass
class RefreshResult:
    events: list[Event]
    changes: list[tuple[Event, str]]
    per_source: dict[str, int] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)


def _rank(e: Event) -> tuple[int, int, int, int]:
    """手工录入永远优先（用来更正其他来源）；其次已确认 > 估计，有精确时间 > 只有日期，再按来源可靠程度。"""
    return (0 if e.source == "config" else 1, 0 if e.confirmed else 1, 0 if e.at else 1, EVENT_SOURCE_RANK.get(e.source, 9))


def _fold_clusters(clusters: list[list[Event]], today: date) -> list[list[Event]]:
    """相邻的两组再并成一次财报：两组的代表日期（_rank 最优的那条）都不早于 today、相距不超过 EARNINGS_FOLD_DAYS 天、
    没有同一家来源两组都报（同一家来源报了两个日期，就是两次财报）、至多一组里有已确认的。
    例：Finnhub 02-20、yfinance 01-04（相距 47 天）是同一次；已经发布的那次（过去的）和下一次的估计不并。"""
    out: list[list[Event]] = []
    for cluster in clusters:
        if out:
            prev = out[-1]
            a, b = min(prev, key=_rank), min(cluster, key=_rank)
            if (a.day >= today and b.day >= today and (b.day - a.day).days <= EARNINGS_FOLD_DAYS
                    and not {e.source for e in prev} & {e.source for e in cluster}
                    and not (any(e.confirmed for e in prev) and any(e.confirmed for e in cluster))):
                out[-1] = prev + cluster
                continue
        out.append(cluster)
    return out


def assign_earnings_keys(events: list[Event], known: list[tuple[str, str, date]],
                         today: date | None = None) -> list[Event]:
    """给财报事件分配入库用的 key（各来源按 earnings_key 生成的是“代码 + 日历季度”，同一季度里的两次财报会撞上）。

    known：库里已有的财报 (key, 代码, 日期)。同一代码的事件按日期聚成“一次财报”（与这一组最早的相距不超过
    EARNINGS_MATCH_DAYS 天），以最可靠的那条（_rank）的日期为准：
    - 库里有相距 EARNINGS_MATCH_DAYS 天以内的记录 → 沿用最近那条的 key（跨季度改期也不换 key）；
    - 否则用基础 key；它已被库里另一次财报或这一轮更早的一次占用 → earnings_alt_key。
    给了 today 时，未来的相邻两组按 _fold_clusters 的条件再并一次（两家来源对同一次财报差了 45 天以上）。
    各来源对同一次财报因此得到同一个 key，不同的两次得到不同的 key；旧库里已有的 key 都不变（不需要迁移）。"""
    by_symbol: dict[str, list[Event]] = defaultdict(list)
    for e in events:
        if e.kind == "earnings":
            by_symbol[e.symbol].append(e)
    known_by_symbol: dict[str, list[tuple[str, date]]] = defaultdict(list)
    for key, sym, day in known:
        known_by_symbol[sym].append((key, day))
    assigned: dict[int, str] = {}
    for sym, evs in by_symbol.items():
        clusters: list[list[Event]] = []
        for e in sorted(evs, key=lambda x: x.day):
            if clusters and (e.day - clusters[-1][0].day).days <= EARNINGS_MATCH_DAYS:
                clusters[-1].append(e)
            else:
                clusters.append([e])
        if today is not None:
            clusters = _fold_clusters(clusters, today)
        taken = {k for k, _ in known_by_symbol[sym]}
        used: set[str] = set()
        for cluster in clusters:
            rep = min(cluster, key=_rank)
            near = sorted((abs((d - rep.day).days), k) for k, d in known_by_symbol[sym]
                          if k not in used and abs((d - rep.day).days) <= EARNINGS_MATCH_DAYS)
            if near:
                key = near[0][1]
            else:
                key = earnings_key(sym, rep.day)
                if key in taken or key in used:
                    key = earnings_alt_key(sym, rep.day)
                    n = 2
                    while key in taken or key in used:  # 几乎不会：同一天又有一次
                        key, n = f"{earnings_alt_key(sym, rep.day)}-{n}", n + 1
            used.add(key)
            for e in cluster:
                assigned[id(e)] = key
    return [replace(e, key=assigned[id(e)]) if id(e) in assigned and assigned[id(e)] != e.key else e for e in events]


MOVE_MATCH_DAYS = 31  # 对账删掉的宏观事件和同一来源新增的“同一件事”相距不超过这么多天，才认作改期
_ISO_DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _move_identity(e: Event) -> tuple[str, str, str] | None:
    """宏观事件去掉 key 里的日期之后的“身份”（代码、key、标题）。key 里没有日期的（数据发布按所属期间、议息按第几次会议）
    改期不换 key，由 upsert_event 报改期，这里返回 None。"""
    if e.kind != "macro" or not _ISO_DAY_RE.search(e.key):
        return None
    return e.symbol, _ISO_DAY_RE.sub("*", e.key), e.title


def pair_moves(gone: list[Event], added: list[Event]) -> dict[str, Event]:
    """对账删掉的（gone）与同一来源这一轮新增的（added）里认出“改了日期的同一件事”：key 只差日期（主席讲话、褐皮书、
    国债拍卖的 key 带日期，改天就换 key）、代码和标题都相同、相距不超过 MOVE_MATCH_DAYS 天。同一身份删掉的和新增的
    都恰好一条才配对（一场取消、另一场新排的分不清时照旧报删除）。返回 {删掉的 key: 新增的事件}。"""
    def groups(evs: list[Event]) -> dict[tuple[str, str, str], list[Event]]:
        out: dict[tuple[str, str, str], list[Event]] = defaultdict(list)
        for e in evs:
            if (ident := _move_identity(e)) is not None:
                out[ident].append(e)
        return out

    olds, news = groups(gone), groups(added)
    pairs: dict[str, Event] = {}
    for ident, removed in olds.items():
        added_ = news.get(ident, [])
        if len(removed) == 1 and len(added_) == 1 and abs((added_[0].day - removed[0].day).days) <= MOVE_MATCH_DAYS:
            pairs[removed[0].key] = added_[0]
    return pairs


def merge(events: list[Event]) -> list[Event]:
    """同一 key 的多条记录只保留最可靠的一条。"""
    best: dict[str, Event] = {}
    for e in events:
        cur = best.get(e.key)
        if cur is None or _rank(e) < _rank(cur):
            best[e.key] = e
    return sorted(best.values(), key=lambda e: (e.day, e.at.timestamp() if e.at else 0.0, e.key))


def scope_symbols(settings: Settings) -> set[str]:
    """收集事件的公司：持仓、海外主上市代码、生效主题的同业和催化剂公司，再加 events.related。"""
    u = settings.universe
    return {*u.event_symbols, *settings.events.related, *u.underlying_map.values()}


def event_in_scope(settings: Settings, e: Event) -> bool:
    """事件是否在现在的监控范围里：宏观日程、手工录入的总在；公司事件要求这家公司还在收集范围
    （卖掉一个主题的最后一只持仓后，它的同业和相关公司的旧事件不再出现在汇总、简报、对话和飞书日历里；数据仍留在库里）。"""
    if e.kind == "macro" or e.source == "config":
        return True
    if e.source == "sec_424b":  # 只给持仓收集：不再持有、但还是主题同业的，日期不会再跟着财报更新
        u = settings.universe
        return e.symbol in {*u.filing_symbols, *(u.underlying_map.get(s, s) for s in u.filing_symbols)}
    return e.symbol in scope_symbols(settings)


class EventHub:
    def __init__(self, settings: Settings, sources: list[EventSource], storage: Storage):
        self.settings = settings
        self.sources = sources
        self.storage = storage

    @property
    def symbols(self) -> list[str]:
        """收集哪些公司的事件：持仓（股票）、海外主上市代码、生效主题的同业和催化剂公司，再加 events.related。
        期货、加密货币没有财报和公告。"""
        u, ev = self.settings.universe, self.settings.events
        return list(dict.fromkeys([*u.event_symbols, *ev.related]))

    def in_scope(self, e: Event) -> bool:
        """事件是否在现在的监控范围里（见 event_in_scope）。"""
        return event_in_scope(self.settings, e)

    def update_scope(self) -> None:
        """监控范围变了：各来源的公司名表（事件标题用）和只看持仓的来源的范围（Form 144、DART 内部人交易计划，
        见 EventSource.scope_from）跟着更新。"""
        u = self.settings.universe
        names = u.event_names(self.settings.events.related)
        for src in self.sources:
            if isinstance(getattr(src, "names", None), dict):
                src.names.update(names)
            if getattr(src, "scope_from", None) and callable(getattr(src, "rescope", None)):
                src.rescope(u)

    def canonical(self, e: Event) -> Event:
        target = self.settings.universe.underlying_map.get(e.symbol)
        if target is None:
            return e
        key = earnings_key(target, e.day) if e.kind == "earnings" else e.key.replace(e.symbol, target)
        return replace(e, symbol=target, key=key)

    def scoped(self, source: EventSource, symbols: list[str]) -> list[str]:
        """来源可以用 scope 限定只看哪些代码（例如 Form 144 只看持仓，不看相关公司）。"""
        scope = getattr(source, "scope", None)
        return [s for s in symbols if s in scope] if scope is not None else symbols

    def manual_events(self) -> list[Event]:
        out = []
        for m in self.settings.events.manual:
            if m.id:
                key = f"{m.kind}:{m.symbol}:{m.id}"
            elif m.kind == "earnings":
                key = earnings_key(m.symbol, m.day)
            else:
                key = f"{m.kind}:{m.symbol}:{m.day.isoformat()}"
            out.append(Event(kind=m.kind, symbol=m.symbol, day=m.day, title=m.title, key=key, time_hint=m.time_hint,
                             confirmed=True, source="config", url=m.url, details={"note": m.note} if m.note else {}))
        return out

    async def refresh(self, now: datetime | None = None) -> RefreshResult:
        now = now or utcnow()
        today = now.astimezone(self.settings.tz).date()
        start, end = today - timedelta(days=7), today + timedelta(days=self.settings.events.lookahead_days)
        syms = self.symbols
        per_source: dict[str, int] = {}
        errors: dict[str, str] = {}
        results: dict[int, object] = {}  # 来源在 self.sources 里的位置 → 返回的事件或异常

        async def gather(later: bool) -> list[Event]:
            picked = [(i, s) for i, s in enumerate(self.sources) if bool(getattr(s, "after_earnings", False)) == later]
            got = await asyncio.gather(*(s.collect(self.scoped(s, syms), start, end) for _, s in picked), return_exceptions=True)
            out: list[Event] = []
            for (i, src), res in zip(picked, got):
                results[i] = res
                if isinstance(res, BaseException):
                    errors[src.name] = f"{type(res).__name__}: {res}"
                    log.warning("事件来源 %s 失败：%s", src.name, res)
                    continue
                per_source[src.name] = len(res)
                out.extend(res)
            return out

        collected = await gather(later=False)
        canon = [self.canonical(e) for e in [*collected, *self.manual_events()]]
        known = self.storage.earnings_index({e.symbol for e in canon if e.kind == "earnings"})
        events = merge(assign_earnings_keys(canon, known, today))
        changes = [(e, c) for e in events if (c := self.storage.upsert_event(e, now))]
        # 手工条目按入库时的 key 保留（归并到持仓、财报 key 重新分配之后的；merge 里手工录入总是胜出）
        removed = self.storage.sync_manual_events({e.key for e in events if e.source == "config"})
        reported = {e.key for e in events}
        for e in events:
            if e.kind == "earnings" and e.confirmed:
                removed += self.storage.drop_superseded_estimates(e, keep_keys=reported, skip_sources=set(errors))
        if self._feed_earnings(syms):  # 日期跟着财报算的来源：财报入库之后再收集
            later = merge([self.canonical(e) for e in await gather(later=True)])
            changes += [(e, c) for e in later if (c := self.storage.upsert_event(e, now))]
            events = sorted([*events, *later], key=lambda e: e.day)
        # 只清理本次成功返回的来源；失败的来源保留上次的结果
        removed += self.storage.prune_stale_estimates(list(per_source), now, today)
        for i, src in enumerate(self.sources):
            res = results.get(i)
            gone = self._reconcile(src, res, events, now, today, end)
            moves = pair_moves(gone, [e for e, c in changes if c == "new" and e.source == src.name])
            for old in gone:
                new = moves.get(old.key)
                if new is not None and self.storage.record_move(old, new.key, now):
                    log.info("事件日历：%s 的 %s 从 %s 改到 %s", src.name, old.title, old.day, new.day)
                    changes = [(e, "rescheduled" if e.key == new.key else c) for e, c in changes]
                else:
                    changes.append((old, "removed"))
            removed += len(gone)
        if removed:
            log.info("事件日历：清掉 %d 条过时的记录", removed)
        self.storage.kv_set(LAST_REFRESH_KEY, now.isoformat())
        log.info("事件日历刷新：%d 条（%s），变化 %d 条", len(events),
                 "，".join(f"{k} {v}" for k, v in per_source.items()) or "无来源", len(changes))
        return RefreshResult(events, changes, per_source, errors)

    def _feed_earnings(self, syms: list[str]) -> bool:
        """把库里的财报交给日期要跟着财报算的来源（EventSource.after_earnings）；没有这样的来源返回 False。"""
        later = [s for s in self.sources if getattr(s, "after_earnings", False)]
        target = self.settings.universe.underlying_map
        for src in later:
            src.earnings = {s: self.storage.events_for([target.get(s, s)], kind="earnings") for s in self.scoped(src, syms)}
        return bool(later)

    def _reconcile(self, src: EventSource, res, events: list[Event], now: datetime, today: date, end: date) -> list[Event]:
        """权威来源（宏观官方日程、按规则推算：每次都返回窗口内的完整清单）的对账：这一轮完整成功时，删掉库里它名下
        未来、这一轮没有报告的宏观事件（讲话改天、BLS 跨月延期换了 key，或者干脆取消），返回删掉的（汇总里报一句）。
        失败、部分失败（complete() 为 False）、一条都没返回的来源不对账；已经过去的事件不动。"""
        if not getattr(src, "authoritative", False) or isinstance(res, BaseException) or not res or not src.complete():
            return []
        reported = {e.key for e in res}
        # 归并后入库的 key（宏观事件不归并，一般和来源给的一样）也算报告过
        reported |= {e.key for e in events if e.source == src.name}
        # 一下子少了一大半：多半是来源解析出了问题，不删（reconcile_events 只记警告）
        gone = self.storage.reconcile_events(src.name, reported, now, today, end, max_delete=max(3, len(res) // 2))
        for e in gone:
            log.info("事件日历：%s 的日程里已经没有 %s（%s），从库里删掉", src.name, e.title, e.day)
        return gone

    def last_refresh(self) -> datetime | None:
        raw = self.storage.kv_get(LAST_REFRESH_KEY)
        return datetime.fromisoformat(raw) if raw else None

    def upcoming(self, start, end) -> list[Event]:
        return [e for e in self.storage.events_between(start, end) if event_in_scope(self.settings, e)]

    def changed_since(self, ts: datetime) -> list[tuple[Event, str, object]]:
        """Storage.events_changed_since，去掉已经不在监控范围里的公司事件。"""
        return [(e, c, prev) for e, c, prev in self.storage.events_changed_since(ts) if self.in_scope(e)]

    async def aclose(self) -> None:
        """SEC 客户端与新闻共用，由 NewsHub 关闭；DART 客户端由 App 关闭；这两家的事件来源自己的 aclose 不会关它们。"""
        for s in self.sources:
            try:
                await s.aclose()
            except Exception:  # pragma: no cover
                log.debug("关闭事件来源出错", exc_info=True)
