"""宏观页的“议息预期”卡片（macro.fed_odds，sources/fed_odds.py）：

- GET /partials/macro/fed          接下来几次会议的概率表（期货按 CME FedWatch 的方法算 + Kalshi），htmx 每 5 分钟刷新
- GET /api/macro/fed/history?（和 /api/macro/series 同样的窗口参数）
                                   下一次会议各档概率随时间的变化：期货按分钟线库现算，Kalshi 用它的历史 K 线（小时线）
没打开（macro.fed_odds.enabled: false）时片段说明一句、接口 404。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from tickersentinel import fedwatch as fw
from tickersentinel.sources.base import SourceError
from tickersentinel.web.common import render
from tickersentinel.web.i18n import kalshi_label, move_label, t
from tickersentinel.web.pages.macro import window_async

router = APIRouter()
log = logging.getLogger(__name__)

SNAP_TIMEOUT = 20.0
HISTORY_TIMEOUT = 30.0
# 各档的颜色（app.css 的分类色）：不变蓝、加 25 橙、加 ≥50 紫、降 25 绿、降 ≥50 黄。不用涨跌色：加息不等于“涨”
BUCKET_CLASS = {0: "b-hold", 25: "b-h1", 50: "b-h2", -25: "b-c1", -50: "b-c2"}


def bucket_class(bp: int) -> str:
    return BUCKET_CLASS.get(max(-50, min(50, bp)), "b-hold")


def _cells(moves: list[tuple[int, float]], label) -> list[dict[str, Any]]:
    return [{"bp": bp, "label": label(bp), "pct": p * 100, "cls": bucket_class(bp)} for bp, p in moves if p >= 0.005]


def fed_rows(snap) -> list[dict[str, Any]]:
    """表格的每一行：一次会议。"""
    by_day = {o.meeting.day: o for o in snap.meetings}
    rows = []
    for day in [o.meeting.day for o in snap.meetings] or sorted(snap.kalshi):
        o, k = by_day.get(day), snap.kalshi.get(day)
        top_level = None
        if o is not None and o.levels:
            lv, p = max(o.levels.items(), key=lambda kv: kv[1])
            top_level = {"label": fw.level_label(lv), "pct": fw.pct(p)}
        ranked = o.ranked_pct() if o is not None else []
        rows.append({
            "day": day,
            "zq": _cells(sorted(o.moves.items()), move_label) if o is not None else [],
            "zq_text": " · ".join(f"{move_label(bp)} {p}%" for bp, p in ranked if p >= 1),
            "change": o.change.get(ranked[0][0]) if o is not None and ranked else None,
            "change_label": move_label(ranked[0][0]) if ranked else "",
            "kalshi": _cells(sorted(k.probs.items()), kalshi_label) if k is not None else [],
            "kalshi_text": " · ".join(f"{kalshi_label(bp)} {fw.pct(p)}%" for bp, p in k.ranked() if p >= 0.015) if k else "",
            "level": top_level,
            "expected": o.expected_lower() if o is not None else None,
        })
    return rows


@router.get("/partials/macro/fed")
async def partial(request: Request):
    ctx = request.app.state.ctx
    if ctx.fed is None:
        return render(request, "macro/_fed.html", f={"state": "disabled"})
    try:
        snap = await asyncio.wait_for(ctx.fed.snapshot(), SNAP_TIMEOUT)
    except asyncio.TimeoutError:
        return render(request, "macro/_fed.html", f={"state": "error", "reason": t("等了 {s} 秒还没取到", s=f"{SNAP_TIMEOUT:g}")})
    except Exception as exc:  # noqa: BLE001 - 片段里说明原因，不让 htmx 报错
        return render(request, "macro/_fed.html", f={"state": "error", "reason": str(exc)[:160]})
    return render(request, "macro/_fed.html", f={"state": "ok", "snap": snap, "rows": fed_rows(snap),
                                                 "kalshi_on": ctx.settings.macro.fed_odds.kalshi})


@router.get("/api/macro/fed/history")
async def history(request: Request, window: str | None = None, start: str | None = None, end: str | None = None,
                  alert: str | None = None, live: bool = False):
    ctx = request.app.state.ctx
    if ctx.fed is None:
        raise HTTPException(404, t("议息概率没有打开（macro.fed_odds.enabled）"))
    w = await window_async(ctx, window, start, end, alert, live)
    try:
        data = await asyncio.wait_for(ctx.fed.history(w["start"], w["end"], now=ctx.clock()), HISTORY_TIMEOUT)
    except asyncio.TimeoutError as exc:
        raise HTTPException(504, t("议息概率的历史取数超时")) from exc
    except SourceError as exc:
        raise HTTPException(503, str(exc)[:200]) from exc
    for line in data.get("zq", []) + data.get("kalshi", []):
        line["cls"] = bucket_class(line["bp"])
    for line in data.get("zq", []):  # 标签随界面语言（数据源给的是中文）
        line["label"] = move_label(line["bp"])
    for line in data.get("kalshi", []):
        line["label"] = kalshi_label(line["bp"])
    data["store"] = ctx.bars is not None
    return data
