"""简报存档：列表 /briefs（按日分组、按种类 / 月份 / 日期 / 关键词筛选、分页）与详情 /briefs/{key}（全文、上一份 / 下一份、复制、问一下）。

- GET /briefs                 列表（筛选参数见 web/briefs_data.Filters：kind、month、from、to、q、page）
- GET /briefs/{key}           详情；key = b<简报 id> / m<推送记录 id>（合并了的 m<id> 跳到 b<id>）；带上列表的筛选时上一份 / 下一份按同样的筛选走
- GET /api/briefs/{key}       {key, title, kind, text}：总览页“问一下”的交接（/?ask_brief=<key> 打开对话时来取）
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse

from tickersentinel.web import briefs_data as bd
from tickersentinel.web.common import render
from tickersentinel.web.context import WebContext
from tickersentinel.web.i18n import t

router = APIRouter()


def _ctx(request: Request) -> WebContext:
    return request.app.state.ctx


@router.get("/briefs")
async def page(request: Request):
    ctx = _ctx(request)
    tz = ctx.settings.tz
    f = bd.Filters.parse(request.query_params)
    entries = bd.load_entries(ctx.storage)
    picked = bd.apply(entries, f, tz, ctx.storage)
    pg = bd.paginate(picked, f.page)
    return render(
        request, "briefs/index.html", nav="briefs",
        f=f, kinds=bd.KINDS, months=bd.months(entries, tz), counts=bd.counts_by_kind(picked),
        groups=bd.group_by_day(pg.items, tz), pg=pg, total_all=len(entries), keep=f.keep(),
        failed=sum(1 for e in picked if not e.ok),
    )


def _entry(request: Request, key: str) -> tuple[list[bd.BriefEntry], int]:
    entries = bd.load_entries(_ctx(request).storage)
    idx = bd.find(entries, key)
    if idx is None:
        raise HTTPException(404, t("这份简报不存在"))
    return entries, idx


@router.get("/briefs/{key}")
async def detail(request: Request, key: str):
    ctx = _ctx(request)
    entries, idx = _entry(request, key)
    e = entries[idx]
    f = bd.Filters.parse(request.query_params)
    if e.key != key:  # 纯数字、大写、合并进 briefs 那一条的推送记录：换成规范的地址
        return RedirectResponse(f"/briefs/{e.key}{f.keep()}", status_code=307)
    # 上一份 / 下一份：带着列表的筛选时在筛选结果里走（筛选结果里没有这一份时按全部）
    seq = bd.apply(entries, f, ctx.settings.tz, ctx.storage) if f.active else entries
    pos = next((i for i, x in enumerate(seq) if x.key == e.key), None)
    if pos is None:
        seq, pos, f = entries, idx, bd.Filters()
    newer = seq[pos - 1] if pos > 0 else None
    older = seq[pos + 1] if pos + 1 < len(seq) else None
    full = bd.with_body(ctx.storage, e)
    return render(
        request, "briefs/detail.html", nav="briefs",
        e=full, newer=newer, older=older, f=f, keep=f.keep(), position=pos + 1, count=len(seq),
        back=f"/briefs{f.keep()}",
    )


@router.get("/api/briefs/{key}")
async def api_brief(request: Request, key: str):
    entries, idx = _entry(request, key)
    e = bd.with_body(_ctx(request).storage, entries[idx])
    return {"key": e.key, "title": e.clean_title, "kind": e.kind, "kind_name": e.full_name,
            "at": e.at.isoformat() if e.at else None, "text": e.ask_text()}
