"""宏观页（决策 21）：宏观变量的趋势小图、“谁动了”排行、财政部收益率曲线，数据都来自本地分钟线库（barstore.py）。

- GET  /macro?window=today|24h|5d|1m|weekend&start=&end=&alert=<id>&live=1   页面
  休市（周末、节假日）时预设窗口截到最近收盘（macro_data.market_end），live=1 截到现在；
  weekend = 最近一段美股休市（决策 27，周末合约折算），不带 window 时休市中、又有周末合约数据就默认它，否则 24 小时
- GET  /api/macro/series?（同上）    趋势小图：每个变量“较窗口起点的变化”，附窗口里的异动（画竖线）
- GET  /api/macro/movers?（同上）    “谁动了”：变化 ÷ 平常的波动（z 值），从大到小；周末窗口里只排有周末数据的、按日波动算，
  在周末窗口的图上拖一段时页面带 start / end + wk=1，照周末的口径算那一段
- GET  /api/macro/pair?a=&b=&（同上） 双轴对比图：两个变量 5 分钟变化的同期相关、领先滞后
- GET  /api/macro/curve?days=180     财政部收益率曲线（日线）
- POST /api/bars/refresh             现在补抓一轮（写请求：要带 token；预览模式下 409）；这一轮有没取到的放在 error
start / end：ISO 时间；不带时区的按本地时区（settings.timezone）理解（页面上的日期时间输入框就是本地时间）。
数据整理在 web/macro_data.py。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any

from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request

from tickersentinel.storage import _from_iso
from tickersentinel.timeutil import fmt_local
from tickersentinel.web import macro_data as md
from tickersentinel.web.alerts_chart import shift
from tickersentinel.web.common import render
from tickersentinel.web.i18n import t, ui_display, ui_label
from tickersentinel.weekend import current_closure, last_closure

router = APIRouter()
log = logging.getLogger(__name__)

REFRESH_TIMEOUT = 90.0  # 秒
MAX_CUSTOM_SPAN = timedelta(days=120)


def parse_time(s: str | None, tz) -> datetime | None:
    if not s:
        return None
    try:
        when = datetime.fromisoformat(s.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise HTTPException(400, t("时间格式不对：{s}", s=repr(s))) from exc
    return when.replace(tzinfo=tz) if when.tzinfo is None else when


_UNSET: Any = object()


def window_of(ctx, window: str | None, start: str | None, end: str | None, alert: str | None,
              live: bool = False, *, anchor: Any = _UNSET, closed_in: list | None = None,
              closure: Any = _UNSET) -> dict[str, Any]:
    """解析时间窗口：{start, end, name, window, alert, anchored, skipped, closure, notes}。参数写错返回 400（不认识的预设窗口退回 24 小时）。
    预设窗口在休市时截到最近收盘（anchored = 截到的时刻），live 时截到现在；“24 小时 / 5 天”按交易时间往回数，
    skipped = 窗口里跳过的休市（live 时不跳：截到现在就是要看周末里比特币怎么动）。
    “周末”：closure = 最近一段美股休市（weekend.last_closure），不截、不跳；交易日历给不出时退回 24 小时。
    notes：“24 小时 / 5 天”：跨过已经重开的休市时给每个变量写“周末合约 vs 实际跳空”（series_payload 在线程里找那段休市）。
    anchor / closed_in / closure：调用方已在线程里算好的 preset_state（window_async）；不传时这里现算（要拿 BarStore 的线程锁，路由里别直接用）。"""
    tz = ctx.settings.tz
    now = ctx.clock()
    alert_row = None
    alert_ts = None
    if alert:
        try:
            alert_row = ctx.storage.alert_row(int(alert))
        except (ValueError, OverflowError):  # 超出 SQLite 整数范围的编号也当“没有这条”
            alert_row = None
        if alert_row is None:
            raise HTTPException(404, t("没有这条异动：{a}", a=alert))
        alert_ts = _from_iso(alert_row["ts"])
    s, e = parse_time(start, tz), parse_time(end, tz)
    if window == md.WEEKEND and alert_ts is None and s is None:
        if closure is _UNSET:
            closure = weekend_closure(ctx, now)
        if closure is not None:
            a, b, name = md.resolve_window(window, now, tz, closure=closure)
            return {"start": a, "end": b, "name": name, "window": md.WEEKEND, "alert": None, "anchored": None,
                    "skipped": [], "closure": closure, "notes": False}
        window = "24h"
    closed: list = []
    if alert_ts is not None or s is not None or live or ctx.bars is None:
        anchor = None
    elif anchor is _UNSET:
        anchor, closed = preset_state(ctx, window, now)
    elif closed_in is not None:
        closed = closed_in
    try:
        a, b, name = md.resolve_window(window, now, tz, start=s, end=e, alert_ts=alert_ts, anchor=anchor, closed=closed)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if b - a > MAX_CUSTOM_SPAN:
        a = b - MAX_CUSTOM_SPAN
    skipped = [(max(x, a), min(y, b)) for x, y in closed if x < b and y > a]
    preset = window if window in md.WINDOWS else None
    notes = alert_ts is None and s is None and (preset or "24h") in md.TRADING_WINDOWS
    return {"start": a, "end": b, "name": name, "window": preset,
            "alert": alert_row, "anchored": anchor, "skipped": skipped, "closure": None, "notes": notes}


def weekend_closure(ctx, now: datetime):
    """“周末”窗口的那段休市：now 所在的或最近一段已经开始的（weekend.last_closure）；交易日历给不出时 None。"""
    try:
        return last_closure(ctx.calendar, now)
    except Exception:  # 交易日历超出范围
        log.debug("算不出最近的休市", exc_info=True)
        return None


def default_window(ctx, now: datetime) -> str:
    """不带 window 时的预设窗口：美股休市中（weekend.current_closure）、库里又有这段休市的周末合约数据时是“周末”，否则 24 小时。
    要拿 BarStore 的线程锁：路由里放进线程。"""
    if ctx.bars is None:
        return "24h"
    try:
        c = current_closure(ctx.calendar, now)
    except Exception:  # 交易日历超出范围
        c = None
    if md.weekend_default(c, ctx.settings, now) and md.has_weekend_data(ctx.bars, ctx.settings, c):
        return md.WEEKEND
    return "24h"


def preset_state(ctx, window: str | None, now: datetime) -> tuple[datetime | None, list]:
    """预设窗口要的两样：截到哪（market_end）、往回数时跳过哪些休市（closed_spans，只有 TRADING_WINDOWS）。
    要拿 BarStore 的线程锁：路由里放进线程（window_async）。"""
    anchor = md.market_end(ctx.bars, ctx.settings, now)
    w = window if window in md.WINDOWS else "24h"
    if w == md.WEEKEND:  # 周末窗口不截、不跳（window_async 另算 closure）
        return None, []
    if w not in md.TRADING_WINDOWS:
        return anchor, []
    end = anchor if anchor is not None and anchor < now else now
    return anchor, md.closed_spans(ctx.bars, ctx.settings, end - md.WINDOW_SPANS[w] - md.CLOSED_LOOKBACK, end)


async def market_end_async(ctx) -> datetime | None:
    """md.market_end 放到线程里：它对每个代码调 BarStore.last_ts，要拿库的线程锁；别的请求线程或采集正持锁时，
    在事件循环里等锁会拖住内嵌在 tsen run 里的盯盘、SSE、飞书回调。"""
    if ctx.bars is None:
        return None
    return await asyncio.to_thread(md.market_end, ctx.bars, ctx.settings, ctx.clock())


async def window_async(ctx, window: str | None, start: str | None, end: str | None, alert: str | None,
                       live: bool = False) -> dict[str, Any]:
    """路由里用的 window_of：预设窗口的 market_end、休市在线程里算（见 market_end_async）。
    不带 window（也不是异动、自定义）时按 default_window 挑：休市中、有周末合约数据时是“周末”。"""
    now = ctx.clock()
    if window is None and not alert and not start and ctx.bars is not None:
        window = await asyncio.to_thread(default_window, ctx, now)
    closure = None
    if window == md.WEEKEND and not alert and not start:
        closure = await asyncio.to_thread(weekend_closure, ctx, now)
    if alert or start or live or ctx.bars is None:
        return window_of(ctx, window, start, end, alert, live, anchor=None, closure=closure)
    anchor, closed = await asyncio.to_thread(preset_state, ctx, window, now)
    return window_of(ctx, window, start, end, alert, live, anchor=anchor, closed_in=closed, closure=closure)


def anchored_info(ctx, anchor: datetime | None, live: bool) -> dict[str, Any] | None:
    """页面上的说明：休市时截到了哪（weekend：现在是 CME 的周末休市，美东周五 17:00 到周日 18:00；否则是节假日或
    数据没更新），或者正“截到现在”。"""
    if anchor is None:
        return None
    et = ctx.clock().astimezone(ZoneInfo("America/New_York"))
    wd = et.weekday()
    weekend = wd == 5 or (wd == 4 and et.hour >= 17) or (wd == 6 and et.hour < 18)
    return {"live": live, "at": anchor, "weekend": weekend}


def alert_marks(ctx, start: datetime, end: datetime) -> list[dict[str, Any]]:
    tz = ctx.settings.tz
    out = []
    for r in ctx.storage.alert_rows_between(start, end + timedelta(seconds=1)):
        ts = _from_iso(r["ts"])
        out.append({"id": r["id"], "t": shift(ts, tz), "ts": ts.isoformat(), "symbol": r["symbol"],
                    "name": ui_display(ctx.settings.universe, r["symbol"]), "direction": r["direction"],
                    "move_pct": r["move_pct"]})
    return out


def freshness(ctx) -> dict[str, Any]:
    """数据新不新：tsen run 在不在跑、采集器上一轮的情况。"""
    rt = ctx.runtime()
    hb = rt.get("heartbeat") or {}
    bars = hb.get("bars") if rt["running"] else None
    if ctx.collector is not None and ctx.mode == "embedded":
        bars = ctx.collector.status_json()
    return {"running": rt["running"], "collector": bars, "can_refresh": ctx.collector is not None and not ctx.readonly,
            "store": ctx.bars is not None}


def _store(ctx):
    if ctx.bars is None:
        raise HTTPException(503, t("分钟线库没有打开"))
    return ctx.bars


@router.get("/macro")
async def page(request: Request, window: str | None = None, start: str | None = None, end: str | None = None,
               alert: str | None = None, live: bool = False):
    """页面骨架：数据由 static/js/macro.js 从上面几个接口取。参数写错不报错：页面上说明，退回默认窗口。"""
    ctx = request.app.state.ctx
    tz = ctx.settings.tz
    warnings: list[str] = []
    if alert:
        try:
            w = await window_async(ctx, None, None, None, alert)
        except HTTPException:
            warnings.append(t("没有这条异动（#{a}），下面显示的是最近 24 小时。", a=alert))
            alert = None
    if not alert and (start or end):
        try:
            if not start:
                raise HTTPException(400, t("只给了结束时间，没给开始时间"))
            w = await window_async(ctx, None, start, end, None)
        except HTTPException as exc:
            warnings.append(t("自定义时间段不对（{d}），下面显示的是最近 24 小时。", d=exc.detail))
            start = end = None
    if not alert and not start:
        w = await window_async(ctx, window, None, None, None, live)
    # 接口参数：和页面一样的口径（异动 > 自定义 > 预设窗口）
    if alert:
        params = {"alert": str(w["alert"]["id"])}
    elif start:
        params = {"start": start, **({"end": end} if end else {})}
    else:
        params = {"window": w["window"] or "24h", **({"live": "1"} if live else {})}
    alert_info = None
    if w["alert"]:
        r = w["alert"]
        alert_info = {"id": r["id"], "symbol": r["symbol"], "name": ui_label(ctx.settings.universe, r["symbol"]),
                      "display": ui_display(ctx.settings.universe, r["symbol"]), "ts": _from_iso(r["ts"]),
                      "direction": r.get("direction"), "move_pct": r.get("move_pct")}
    fmt = "%Y-%m-%dT%H:%M"
    cand = w["anchored"]  # 截到现在时也要知道“最近收盘”在哪，页面上才能给“回到最近收盘”
    if live and ctx.bars is not None and not w["closure"]:
        cand = await market_end_async(ctx)
    weekend = None
    if w["closure"] is not None:  # 周末窗口：说明这段休市、合约折算的口径
        c = w["closure"]
        weekend = {"last_close": c.last_close, "reopen": c.reopen, "closed": ctx.clock() < c.reopen, "days": len(c.days)}
    return render(
        request, "macro/index.html", nav="macro",
        windows=md.WINDOWS, current=params.get("window"), live=bool(params.get("live")), custom="start" in params, alert_info=alert_info,
        win_name=w["name"], win_start=w["start"], win_end=w["end"], warnings=warnings, query=urlencode(params),
        start_input=fmt_local(w["start"], tz, fmt), end_input=fmt_local(w["end"], tz, fmt),
        tzname=str(tz), has_store=ctx.bars is not None, has_fed=getattr(ctx, "fed", None) is not None,
        anchored=anchored_info(ctx, cand, live) if not alert and not start and not weekend else None, skipped=w["skipped"],
        weekend=weekend,
        crypto=t("、").join(md.crypto_names(ctx.settings)),
        can_refresh=ctx.collector is not None and not ctx.readonly,
    )


@router.get("/api/macro/series")
async def api_series(request: Request, window: str | None = None, start: str | None = None, end: str | None = None,
                     alert: str | None = None, live: bool = False):
    ctx = request.app.state.ctx
    w = await window_async(ctx, window, start, end, alert, live)
    store = _store(ctx)
    payload = await asyncio.to_thread(md.series_payload, store, ctx.settings, ctx.calendar, w["start"], w["end"], w["skipped"],
                                      weekend=w["closure"], notes=w["notes"], now=ctx.clock())
    payload.update(name=w["name"], window=w["window"], alerts=alert_marks(ctx, w["start"], w["end"]),
                   anchored=w["anchored"].isoformat() if w["anchored"] else None,
                   alert_id=w["alert"]["id"] if w["alert"] else None, freshness=freshness(ctx))
    return payload


@router.get("/api/macro/movers")
async def api_movers(request: Request, window: str | None = None, start: str | None = None, end: str | None = None,
                     alert: str | None = None, live: bool = False, wk: bool = False):
    """wk=1（周末窗口的图上拖了一段，带 start / end）：这一段落在最近一段休市的周末窗口里时，照周末的口径排（合约折算、按日波动）。"""
    ctx = request.app.state.ctx
    w = await window_async(ctx, window, start, end, alert, live)
    store = _store(ctx)
    closure = w["closure"]
    if closure is None and wk and start and not alert:
        c = await asyncio.to_thread(weekend_closure, ctx, ctx.clock())
        if c is not None:
            ws, we = md.weekend_window(c, ctx.clock())
            closure = c if w["start"] < we and w["end"] > ws else None
    if closure is not None:
        payload = await asyncio.to_thread(md.movers_weekend, store, ctx.settings, ctx.calendar, closure, w["start"], w["end"],
                                          ctx.clock())
    else:
        payload = await asyncio.to_thread(md.movers, store, ctx.settings, ctx.calendar, w["start"], w["end"])
    payload["name"] = w["name"]
    return payload


@router.get("/api/macro/pair")
async def api_pair(request: Request, a: str, b: str, window: str | None = None, start: str | None = None,
                   end: str | None = None, alert: str | None = None, live: bool = False,
                   sa: str | None = None, sb: str | None = None):
    """双轴对比图的统计：两个变量 5 分钟变化的同期相关、领先滞后（时间参数同 /api/macro/series，拖选一段时传那一段）。
    sa / sb：图上那条线的代码（股指休市时是期货），只认这个变量自己的两个代码，别的忽略。"""
    ctx = request.app.state.ctx
    w = await window_async(ctx, window, start, end, alert, live)
    store = _store(ctx)
    try:
        return await asyncio.to_thread(md.pair_payload, store, ctx.settings, ctx.calendar, w["start"], w["end"], a, b,
                                       a_symbol=sa, b_symbol=sb)
    except KeyError as exc:
        raise HTTPException(404, t("没有这个变量：{k}", k=exc.args[0])) from exc


@router.get("/api/macro/curve")
async def api_curve(request: Request, days: int = 180):
    ctx = request.app.state.ctx
    days = max(7, min(days, 3650))
    since = (ctx.clock() - timedelta(days=days)).astimezone(ctx.settings.tz).date()
    return await asyncio.to_thread(md.curve_payload, _store(ctx), since)


@router.post("/api/bars/refresh")
async def api_refresh(request: Request):
    ctx = request.app.state.ctx
    if ctx.collector is None or ctx.readonly:
        raise HTTPException(409, t("预览模式（或分钟线库已关闭）不能补抓：数据只读"))
    try:
        rows = await asyncio.wait_for(ctx.collector.collect(), REFRESH_TIMEOUT)
    except asyncio.TimeoutError as exc:
        raise HTTPException(504, t("补抓超时：数据源响应太慢，稍后再试")) from exc
    st = ctx.collector.status_json()
    # 这一轮有的没取到（collect 不抛、只记进状态）：原样带给页面，别只说“补抓完成”（2026-12-17 夜盘连不上时看不出来）
    error = (st.get("last_error") or "") if st.get("failures") else ""
    return {"rows": rows, "status": st, "backfilling": st.get("backfilling", 0), "error": error}
