"""异动归因：收集异动前后的新闻/公告 → 交给模型判断最可能原因（可联网补充检索）→ 排版。

没有大模型 key 或调用失败时，降级为“列出离检测时刻和这波涨跌起点最近的相关新闻 + 板块拆分判断”。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from functools import lru_cache
from typing import TYPE_CHECKING

from tickersentinel.agents.render import (
    alert_benchmark,
    filing_label,
    fmt_price,
    item_time,
    macro_prompt_lines,
    move_origin,
    news_tag,
    pct,
    pick_near,
    alert_start,
    rel_to_alert,
    normalize_attribution,
    render_attribution,
    render_attribution_fallback,
    sector_judgment,
    split_line,
)
from tickersentinel import __version__
from tickersentinel.config import NIGHT_PREFIX, Settings, exchange_of
from tickersentinel.llm.base import LLMResult
from tickersentinel.llm.client import LLMClient, extract_json
from tickersentinel.llm.prompts import ATTRIBUTION_SCHEMA, attribution_system
from tickersentinel.market_calendar import MarketCalendar
from tickersentinel.models import Alert, Event, NewsItem
from tickersentinel.news.hub import NewsHub
from tickersentinel.textutil import truncate
from tickersentinel.timeutil import ET, UTC, fmt_local, tz_abbr, utcnow

if TYPE_CHECKING:
    from tickersentinel.events.hub import EventHub
    from tickersentinel.sources.macro import MacroSnapshot

log = logging.getLogger(__name__)


@dataclass
class AttributionResult:
    text: str
    data: dict | None
    candidates: list[NewsItem] = field(default_factory=list)
    searches: int = 0
    # 以下是这次归因的输入和原始输出（Storage.save_attribution_run 存进 attribution_runs，研究用：当时看到了哪些新闻、问了什么、模型原样答了什么）
    status: str = "ok"  # ok / not_json（模型没给出预期的 JSON）/ no_llm / llm_failed / prompt_error / render_error
    error: str = ""
    items: list[NewsItem] = field(default_factory=list)  # 取到的全部条目（候选是从这里挑的）
    news_errors: dict[str, str] = field(default_factory=dict)
    window: tuple[datetime, datetime] | None = None  # 取新闻的时间窗口
    started_at: datetime | None = None
    finished_at: datetime | None = None
    system: str | None = None
    prompt: str | None = None
    llm: LLMResult | None = None

    def run_record(self) -> dict:
        """attribution_runs 一行的内容（不含 id、alert_ids）。news_json 里每条的 n 是提示词里的候选编号（#n），没进候选的为 null。"""
        numbers = {id(it): i for i, it in enumerate(self.candidates, 1)}
        pool = list(self.items) + [c for c in self.candidates if all(c is not it for it in self.items)]
        news = [{
            "n": numbers.get(id(it)), "key": it.key, "title": it.title, "url": it.url, "published_utc": _iso(it.published_at),
            "time_precision": it.time_precision, "day_tz": it.day_tz or None, "source": it.source, "provider": it.provider,
            "kind": it.kind, "lang": it.lang, "symbols": list(it.symbols), "summary": it.summary or None,
        } for it in sorted(pool, key=lambda it: (numbers.get(id(it)) is None, numbers.get(id(it), 0), it.published_at))]
        llm = self.llm
        return {
            "created_at": _iso(self.started_at), "finished_at": _iso(self.finished_at), "status": self.status,
            "error": self.error or None, "app_version": __version__,
            "news_start": _iso(self.window[0]) if self.window else None, "news_end": _iso(self.window[1]) if self.window else None,
            "news_json": _dumps(news), "news_errors": _dumps(self.news_errors) if self.news_errors else None,
            "provider": llm.provider if llm else None, "model": llm.model if llm else None,
            "system_prompt": self.system, "prompt": self.prompt, "output": llm.text if llm else None,
            "citations_json": _dumps(llm.citations) if llm and llm.citations else None,
            "searches": llm.searches if llm else 0, "usage_json": _dumps(llm.usage) if llm and llm.usage else None,
            "stop_reason": llm.stop_reason if llm else None,
        }


def _iso(ts: datetime | None) -> str | None:
    return ts.astimezone(UTC).isoformat() if ts is not None else None


def _dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


# 只有日期的事件按时段（time_hint）最早可能发生的时刻（美东）：异动早于它时，当天的这个事件还没发生。
# 盘前从 04:00 算起（盘前时段的开始，detect/clock.py 的惯例边界）；没写时段或不认识的时段一律按已发生处理（保守：宁可多列）
HINT_EARLIEST_ET = {"盘前": time(4, 0), "开盘": time(9, 30), "盘中": time(9, 30), "收盘": time(16, 0), "盘后": time(16, 0)}


def _hint_reached(hint: str, local_et: datetime) -> bool:
    """美东时刻 local_et 是否已经到了当天这个时段（time_hint）最早可能发生的时刻。"""
    t = HINT_EARLIEST_ET.get((hint or "").strip())
    return t is None or local_et.time() >= t


@lru_cache(maxsize=None)
def _exchange_calendar(exchange: str) -> MarketCalendar:
    return MarketCalendar(exchange)


def _event_zone(e: Event):
    """只有日期的事件，day 和 time_hint 是哪个时区的口径：海外代码是上市地的当地日期和时段
    （铠侠的“盘后”是东京收盘之后 = 美东凌晨，2026-11-22 审查 agents-1），其余（美股、宏观日程）是美东。"""
    ex = exchange_of(e.symbol) if e.kind != "macro" else None
    if ex is None:
        return ET, None
    try:
        return _exchange_calendar(ex).tz, ex
    except Exception:  # 不认识的交易所：按美东
        return ET, None


def _foreign_hint_reached(hint: str, ts: datetime, day, exchange: str) -> bool:
    """海外代码当地 day 这天的这个时段，到 ts 时是否已经到了最早可能发生的时刻：开盘 / 盘中按开盘，收盘 / 盘后按收盘
    （exchange_calendars，含提前收盘）；盘前、没写时段、不认识的时段、休市日、查不到日历一律按已发生（宁可多列）。"""
    hint = (hint or "").strip()
    if hint not in ("开盘", "盘中", "收盘", "盘后"):
        return True
    try:
        sess = _exchange_calendar(exchange).session(day)
    except Exception:
        return True
    if sess is None:
        return True
    return ts >= (sess.open if hint in ("开盘", "盘中") else sess.close)


EVENTS_BEFORE = timedelta(hours=24)  # 归因时列出异动前 24 小时内的日程（数据发布、议息、同业财报……）
EVENTS_AHEAD = timedelta(hours=24)  # 以及接下来 24 小时的重大日程（事前布局 / 避险）
MAX_EVENTS = 12


class Attributor:
    def __init__(self, settings: Settings, news: NewsHub, llm: LLMClient, events: "EventHub | None" = None):
        self.settings = settings
        self.news = news
        self.llm = llm
        self.events = events

    def nearby_events(self, alert: Alert) -> tuple[list[Event], list[Event]]:
        """事件日历里异动前后的日程：(异动前 24 小时内已经发生的, 接下来 24 小时内的)。
        只有日期没有时间的（多数财报、期权到期）：日期在前一天到当天之间的算“已发生”（盘后财报常是隔夜跳空的原因）；
        当天的、写了时段的，异动时还没到那个时段的最早时刻（美东）就算“接下来”：盘中异动时当天盘后的财报、
        夜盘异动时当天盘前的财报都还没发布。海外代码的“前一天 / 当天”和时段按上市地当地的日期和开收盘判断（_event_zone）。"""
        if self.events is None:
            return [], []
        ts = alert.ts
        lo, hi = ts - EVENTS_BEFORE, ts + EVENTS_AHEAD
        try:
            evs = self.events.upcoming(lo.astimezone(ET).date() - timedelta(days=1), hi.astimezone(ET).date() + timedelta(days=1))
        except Exception as exc:
            log.info("归因时读取事件日历失败：%s", exc)
            return [], []
        before, ahead = [], []
        for e in evs:
            if e.at is not None:
                if lo <= e.at <= ts + timedelta(minutes=5):
                    before.append(e)
                elif ts < e.at <= hi:
                    ahead.append(e)
                continue
            zone, exchange = _event_zone(e)  # 海外代码：日期和时段都按上市地当地
            local = ts.astimezone(zone)
            today = local.date()
            reached = (_foreign_hint_reached(e.time_hint, ts, e.day, exchange) if exchange is not None
                       else _hint_reached(e.time_hint, local))
            if e.day == today and not reached:
                ahead.append(e)  # 当天盘后的财报、盘中异动：还没发布，只能算“接下来”的日程
            elif today - timedelta(days=1) <= e.day <= today:
                before.append(e)
            elif e.day == today + timedelta(days=1):
                ahead.append(e)
        return before[-MAX_EVENTS:], ahead[:MAX_EVENTS // 2]

    def window(self, alert: Alert, now: datetime | None = None) -> tuple[datetime, datetime]:
        cfg = self.settings.attribution
        if alert.window_minutes is None:  # 从昨收算的全天累计（含开盘跳空）：回看隔夜
            start = alert.ts - timedelta(hours=cfg.overnight_hours_for_gaps)
        else:
            start = alert.ts - timedelta(minutes=cfg.news_minutes_before + alert.window_minutes)
        end = min(alert.ts + timedelta(minutes=cfg.news_minutes_after), now or utcnow())
        return start, max(end, alert.ts + timedelta(minutes=1))

    def select_candidates(self, alert: Alert, items: list[NewsItem], others: list[Alert] | None = None) -> list[NewsItem]:
        """条目太多时，轮流保留离检测时刻和离这波涨跌起点最近的（合并推送的几只各自的检测时刻与起点都算），
        再按时间顺序编号。只按检测时刻截断时，开盘跳空 / 全天累计的催化剂（前一天收盘后的公告）最先被行情复述挤掉。"""
        refs: list[datetime] = []
        for a in [alert, *(others or [])]:
            refs.append(a.ts)
            if (origin := move_origin(a, self.settings)) is not None:
                refs.append(origin)
        return pick_near(items, refs, self.settings.attribution.max_candidates)

    def _news_symbols(self, alert: Alert) -> list[str]:
        """只盯盘的资产（夜间信号）按它对应的持仓检索新闻。"""
        inst = self.settings.universe.find(alert.symbol)
        return list(inst.related_to) if inst is not None and not inst.holding and inst.related_to else [alert.symbol]

    async def explain(self, alert: Alert, macro: "MacroSnapshot | None" = None,
                      others: list[Alert] | None = None) -> AttributionResult:
        """others：同一主题、同时同方向异动、合并在同一条推送里的其他几条（一起归因，见 jobs/merge.py）。"""
        started = utcnow()
        res = await self._explain(alert, macro, list(others or []), started)
        res.started_at, res.finished_at = started, utcnow()
        return res

    async def _explain(self, alert: Alert, macro: "MacroSnapshot | None", others: list[Alert],
                       started: datetime) -> AttributionResult:
        spans = [self.window(a, now=started) for a in [alert, *others]]  # 合成一条的几只：新闻窗口取并集（有的要回看隔夜）
        start, end = min(s for s, _ in spans), max(e for _, e in spans)
        news_errors: dict[str, str] = {}
        try:
            news_syms = list(dict.fromkeys(s for a in [alert, *others] for s in self._news_symbols(a)))
            # 板块新闻按这只股票所属的主题
            items = await self.news.collect(news_syms, start, end, include_sector=True, sector_of=[alert.symbol],
                                            errors=news_errors)
        except Exception as exc:  # 新闻源全部失败也要给出结果
            log.warning("归因时获取新闻失败：%s", exc)
            items = []
            news_errors.setdefault("*", f"{type(exc).__name__}: {exc}")
        candidates = self.select_candidates(alert, items, others)

        def result(text: str, data: dict | None, status: str, **kw) -> AttributionResult:
            return AttributionResult(text, data, candidates, status=status, items=items, news_errors=news_errors,
                                     window=(start, end), **kw)

        if not self.llm.available("attribution"):
            return result(render_attribution_fallback(alert, candidates, self.settings, "未配置大模型"), None, "no_llm")

        cfg = self.settings.attribution
        # 提示词单独构造：这里出错是程序的问题（不是大模型调用失败），按程序错误记日志、降级文案也照实写
        try:
            system = attribution_system(self.settings, alert.symbol)
            prompt = self.build_prompt(alert, candidates, macro, others=others)
        except Exception as exc:
            log.exception("构造归因提示词出错（程序错误，未调用大模型）")
            text = render_attribution_fallback(alert, candidates, self.settings, f"归因程序出错：{type(exc).__name__}")
            return result(text, None, "prompt_error", error=f"{type(exc).__name__}: {exc}")
        try:
            res = await self.llm.complete(
                "attribution",
                system=system,
                prompt=prompt,
                json_schema=ATTRIBUTION_SCHEMA,
                web_search=cfg.use_web_search,
                max_searches=cfg.max_web_searches,
            )
        except Exception as exc:
            log.exception("归因调用大模型失败")
            text = render_attribution_fallback(alert, candidates, self.settings, f"大模型调用失败：{type(exc).__name__}")
            return result(text, None, "llm_failed", error=f"{type(exc).__name__}: {exc}", system=system, prompt=prompt)

        io = {"system": system, "prompt": prompt, "llm": res, "searches": res.searches}
        data = extract_json(res.text, required_key="causes")
        if data is None:
            log.warning("归因结果不是预期的 JSON，直接转发原文")
            return result(res.text or "（模型未返回内容）", None, "not_json", **io)
        data = normalize_attribution(data)  # 字段类型不对（null、字符串 causes）时归一，排版和入库用同一份
        try:
            text = render_attribution(alert, data, candidates, res.citations, self.settings)
        except Exception as exc:  # 排版出错也要有回复，不能让快讯一直停在“正在检索”
            log.exception("归因结果排版出错")
            text = render_attribution_fallback(alert, candidates, self.settings, f"归因排版出错：{type(exc).__name__}")
            return result(text, data, "render_error", error=f"{type(exc).__name__}: {exc}", **io)
        return result(text, data, "ok", **io)

    def build_prompt(self, alert: Alert, candidates: list[NewsItem], macro: "MacroSnapshot | None" = None,
                     others: list[Alert] | None = None) -> str:
        s = self.settings
        u, tz = s.universe, s.tz
        inst = u.get(alert.symbol)
        lines = [
            f"【异动】{u.display(alert.symbol)}（{inst.name}） {fmt_local(alert.ts, tz, '%Y-%m-%d %H:%M')} {tz_abbr(alert.ts, tz)}"
            f"（{alert.ts:%H:%M} UTC）",
        ]
        ref = alert.ref_label
        theme = u.theme_of(alert.symbol)
        if theme.key != "default":
            lines.append(f"- 板块：{theme.name}" + (f"（{theme.focus}）" if theme.focus and theme.focus != theme.name else ""))
        if alert.segment_label:
            lines.append(f"- 时段：{alert.segment_label}")
        if not inst.holding and inst.related_to:
            who = "、".join(inst.related_to)
            lines.append(f"- 这是持仓 {who} 的关联标的（{u.label(alert.symbol)}，夜间信号），按 {who} 找原因")
        lines += [f"- 触发：{tr.describe(ref)}" for tr in alert.triggers]
        if (start := alert_start(alert)) is not None:
            # 取不到参照价时（段开始时日线取数失败）起点没有“较昨收 x%”，只写时刻
            anchor = alert.headline.anchor_pct
            where = f"日内{'低点' if alert.direction > 0 else '高点'}" + (f"，{ref} {anchor:+.1f}%" if anchor is not None else "")
            lines.append(f"- 这波涨跌的起点：{fmt_local(start, tz, '%H:%M')}（{where}）；检测到是 {fmt_local(alert.ts, tz, '%H:%M')}")
        if alert.symbol.startswith(NIGHT_PREFIX):
            members = "、".join(f"{u.label(m)}（{m}）" for m in u.basket_members(alert.symbol))
            lines.append(f"- 这是 {members} 的等权篮子，{ref} {pct(alert.day_change_pct)}；各成分的同期涨跌见下面的“同期”")
        else:
            lines.append(f"- 现价 {fmt_price(alert.symbol, alert.price)}，{ref} {pct(alert.day_change_pct)}")
        wlabel = f"{alert.window_minutes}分钟" if alert.window_minutes else ref
        bench = alert_benchmark(alert, s)
        if alert.benchmark_move_pct is not None and alert.beta is not None:
            lines.append(
                f"- 拆分（{wlabel}）：原始 {pct(alert.move_pct)}；板块 {u.label(bench or '')} {pct(alert.benchmark_move_pct)} × β{alert.beta:.2f}"
                f" = {pct(alert.beta * alert.benchmark_move_pct)}；个股特异 {pct(alert.abnormal_move_pct)}"
                + (f"（{sector_judgment(alert)}）" if sector_judgment(alert) else "")
            )
        if alert.peers_move_pct:
            lines.append(f"- 同期（{wlabel}）：" + "，".join(f"{u.label(k)} {pct(v)}" for k, v in alert.peers_move_pct.items()))
        if alert.volume_ratio is not None:
            lines.append(f"- 成交量为历史同时段的 {alert.volume_ratio:.1f} 倍")
        if others:
            lines += ["", "【同一主题同时异动】（和上面这条合在同一条推送里，多半是同一个原因：先看是不是板块共同的因素，"
                      "再看哪一只有自己的消息；结论里点明是几只一起动）"]
            for o in others:
                sl = split_line(o, s)
                lines.append(f"- {u.display(o.symbol)}：" + "；".join(tr.describe(o.ref_label) for tr in o.triggers)
                             + (f"；{sl}" if sl else ""))
        if macro is not None and macro.quotes:
            lines += ["", "【宏观背景】（异动时；括号内为较昨收或 24 小时、以及近 1 小时的变化；利率与期货约延迟 10–15 分钟）",
                      *macro_prompt_lines(macro, s, themes=u.theme_keys_of(alert.symbol))]
        before, ahead = self.nearby_events(alert)
        if before:
            lines += ["", f"【异动前 24 小时内的日程】（事件日历；时间为 {tz_abbr(alert.ts, tz)}）",
                      *[self._event_line(e, alert) for e in before]]
        if ahead:
            lines += ["", "【接下来 24 小时的日程】（可能引起事前布局或避险）", *[self._event_line(e, alert) for e in ahead]]

        lines += ["", f"【候选新闻/公告】（按发布时间排序；时间为 {tz_abbr(alert.ts, tz)}）"]
        for i, it in enumerate(candidates, 1):
            tag = news_tag(it)
            kind = filing_label(it) if it.kind == "filing" else (it.source or it.provider)
            summary = f" — {truncate(it.summary, 200)}" if it.summary else ""
            # 只知道日期的条目（DART 公告在 RSS 里找不到时刻）：只写日期，不写“异动前 N 分钟”（那个时刻是占位）
            when = (item_time(it, tz) if it.time_precision == "day"
                    else f"{fmt_local(it.published_at, tz, '%m-%d %H:%M')}，{rel_to_alert(alert, it.published_at)}")
            lines.append(f"#{i} [{when}] [{kind}] [{tag}] {it.title}{summary}")
        if not candidates:
            lines.append("（时间窗口内没有找到候选条目）")

        qinst = u.find(inst.related_to[0]) if not inst.holding and inst.related_to else inst
        sector_terms = [q for qs in u.sector_news([alert.symbol]).values() for q in qs.get("en", [])]
        terms = [t for t in (qinst or inst).queries.get("en", [])] + sector_terms
        lines += ["", "【可补充检索的方向】" + "；".join(terms[:6])]
        return "\n".join(lines)

    def _event_line(self, e: Event, alert: Alert) -> str:
        tz, u = self.settings.tz, self.settings.universe
        who = "" if e.kind == "macro" else f"[{e.symbol}{'，持仓' if e.symbol in u.symbols else ''}] "
        est = "" if e.confirmed else "（预计）"
        if e.at is not None:
            return f"- {fmt_local(e.at, tz, '%m-%d %H:%M')}（{rel_to_alert(alert, e.at)}）{who}{e.title}{est}"
        return f"- {e.day:%m-%d}{(' ' + e.time_hint) if e.time_hint else ''}（具体时间未知）{who}{e.title}{est}"
