"""总览页的宏观一条和“接下来一周”的日程。都只读，数据缺失时给出说明而不是报错。持仓列表和走势图在 overview_holdings.py。"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from tickersentinel.models import Event
from tickersentinel.web import i18n

log = logging.getLogger(__name__)


# ───────── 宏观一条 ─────────

MACRO_GROUP_ORDER = ["利率", "大宗商品", "股指", "其他"]
MACRO_EXTRA_SECONDS = 5.0  # 网页比推送多等几秒（推送是 macro.timeout_seconds）


def ordered_quotes(quotes: list) -> list:
    """按分组（利率、大宗商品、股指、其他，再按出现的先后）排成一串；组内保持配置里的顺序。"""
    groups = list(dict.fromkeys([*MACRO_GROUP_ORDER, *(q.group or "其他" for q in quotes)]))
    return sorted(quotes, key=lambda q: groups.index(q.group or "其他"))


async def macro_data(ctx) -> dict[str, Any]:
    """{state: disabled | error | ok, ...}。超时或出错也返回 200 的说明，不让 htmx 报错。
    只放基础宏观变量和议息预期；板块指标、收益率曲线、走势在宏观页。"""
    if ctx.macro is None:
        return {"state": "disabled"}
    timeout = float(ctx.settings.macro.timeout_seconds) + MACRO_EXTRA_SECONDS
    try:
        snap = await asyncio.wait_for(ctx.macro.snapshot(), timeout)
    except asyncio.TimeoutError:
        return {"state": "error", "reason": i18n.t("等了 {s} 秒还没取到", s=f"{timeout:g}")}
    except Exception as exc:  # noqa: BLE001
        return {"state": "error", "reason": _short(f"{type(exc).__name__}: {exc}")}
    quotes = [q for q in getattr(snap, "quotes", None) or [] if getattr(q, "theme", None) is None]
    return {
        "state": "ok", "quotes": ordered_quotes(quotes), "fed": fed_board(getattr(snap, "fed", None)),
        "off_hours": any(getattr(q, "off_hours", False) for q in quotes),
        "errors": list(getattr(snap, "errors", None) or {})[:6], "at": getattr(snap, "at", None),
    }


def fed_board(fed) -> dict[str, Any] | None:
    """议息预期的一行：下一次会议，期货概率最大的两档（第一档带较 24 小时的变化），Kalshi 最大的一档。"""
    if fed is None:
        return None
    from tickersentinel.fedwatch import pct
    from tickersentinel.web.i18n import kalshi_label, move_label

    o = fed.next
    day = o.meeting.day if o is not None else next(iter(sorted(fed.kalshi)), None)
    if day is None:
        return None
    items = [(move_label(bp), p) for bp, p in o.ranked_pct()[:2] if p >= 1] if o is not None else []
    change = o.change.get(o.ranked()[0][0]) if o is not None and o.moves else None
    k = fed.kalshi.get(day)
    kalshi = [(kalshi_label(bp), pct(p)) for bp, p in k.ranked()[:1]] if k is not None else []
    return {"day": day, "moves": items, "change": change, "kalshi": kalshi, "range": fed.range_label(),
            "inferred": fed.inferred is not None}


def _short(text: str, n: int = 120) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 1] + "…"


# ───────── 接下来一周的日程 ─────────

EVENT_DAYS = 7  # 从今天起几天
EVENT_ROWS = 6  # 最多几条
EVENT_PAST = timedelta(hours=1)  # 今天已经过去这么久的不再占位置（刚发生的还留着）


@dataclass
class EventRow:
    event: Event
    day: date  # 读者本地的日期
    day_text: str  # 今天 / 明天 / 周三 12-23
    time_text: str
    tz_text: str
    holding: bool
    sort_key: tuple = field(default=())


def day_text(day: date, today: date) -> str:
    if day == today:
        return i18n.t("今天")
    if day == today + timedelta(days=1):
        return i18n.t("明天")
    return f"{i18n.weekday(day.weekday())} {day:%m-%d}"


def event_rows(ctx) -> dict[str, Any]:
    """{rows: [EventRow], error}：从今天起 EVENT_DAYS 天（读者本地日期），按时间排，最多 EVENT_ROWS 条。"""
    from tickersentinel.events.digest import local_day
    from tickersentinel.events.hub import event_in_scope

    tz = ctx.settings.tz
    now = ctx.clock()
    today = now.astimezone(tz).date()
    end = today + timedelta(days=EVENT_DAYS)  # 不含
    try:  # 两头各多取一天：库里的日期是美东的，换成本地可能差一天
        if ctx.events is not None:
            events = ctx.events.upcoming(today - timedelta(days=1), end)
        else:
            events = [e for e in ctx.storage.events_between(today - timedelta(days=1), end)
                      if event_in_scope(ctx.settings, e)]
    except Exception as exc:  # noqa: BLE001
        log.warning("读取事件日历失败：%s", exc)
        return {"error": _short(str(exc)), "rows": []}
    holdings = set(ctx.settings.universe.symbols)
    rows: list[EventRow] = []
    for e in events:
        try:
            d = local_day(e, tz)
        except Exception:  # noqa: BLE001
            continue
        if not today <= d < end or (e.at is not None and e.at < now - EVENT_PAST):
            continue
        if e.at is not None:
            loc = e.at.astimezone(tz)
            text, tzt, key = loc.strftime("%H:%M"), loc.tzname() or "", (d, 1, loc.timestamp())
        else:
            text, tzt, key = i18n.t(e.time_hint or "全天"), "", (d, 0, 0.0)
        rows.append(EventRow(e, d, day_text(d, today), text, tzt, e.kind != "macro" and e.symbol in holdings,
                             (*key, e.title)))
    rows.sort(key=lambda r: r.sort_key)
    return {"error": None, "rows": rows[:EVENT_ROWS]}


def safe_url(url: str | None) -> str | None:
    return url if url and url.startswith(("http://", "https://")) else None
