"""持仓页（/holdings）：网页上加持仓 / 删持仓 / 撤销（设置界面第 3 段，.work/settings-ui/stage3-spec.md）。

**API 优先**：页面上的一切都来自下面的 JSON 接口（首次向导“我的股票”那一步直接复用它们）；数据整理在 web/holdings_data.py。
监控范围的语义和 tsen scope add / remove / undo 完全一样（决策 19）：方案 = scope/discover.propose（找联动）或同样用 Proposal
表达的“直接添加”，写入只经 ScopeEditor.commit（预览模式拒绝、按磁盘重算、核对出方案时的文件指纹、加锁、备份、可撤销），
之后嵌入模式用 WebContext.apply_scope 热更新（和灵敏度页一样），单独运行只写文件、运行中的 tsen run 一分钟内读到。

- GET  /holdings                       页面骨架（内容全由 static/js/holdings.js 从接口渲染）
- GET  /api/holdings                   持仓、只盯盘的资产、主题、最近一次监控范围的改动
- GET  /api/holdings/lookup?symbol=    用 Yahoo 查代码：名字、交易所、类别、能不能加、为什么
- POST /api/holdings/plan              {symbol, mode: linked|simple, theme?} → {job}（后台任务，一次一个，另一个在跑时 409）
- GET  /api/holdings/jobs/{id}         {state: running|done|error, progress, result: PlanJSON|null, error}
- POST /api/holdings/jobs/{id}/cancel  取消还在算的方案（腾出位置，之后可以出别的方案）→ 同上的 JobJSON（cancelled: true）
- GET  /api/holdings/plan/{id}         再取一次方案（PlanJSON）
- POST /api/holdings/plan/{id}/toggle  {symbol, chosen} → 新的 PlanJSON（勾掉 / 加回候选）
- POST /api/holdings/apply             {id, expect} → 写入
- POST /api/holdings/remove/plan       {symbol} → 删除方案（改动、范围的变化、提示、expect）
- POST /api/holdings/remove            {symbol, expect} → 删除
- GET  /api/holdings/edit?symbol=      一只标的能改的全部信息（它自己的 + 主题共用的）+ expect（配置的版本号）
- POST /api/holdings/edit/plan         {symbol, asset, themes, expect} → 改前改后、影响谁、要改的文件（不写）
- POST /api/holdings/edit              {symbol, asset, themes, expect}（上一步返回的 payload）→ 写入
- GET  /api/holdings/undo              最近一次监控范围的改动（和灵敏度页的撤销卡同一条）
- POST /api/holdings/undo              {expect: 备份目录名} → 撤销
每个接口先 ctx.refresh_scope()（别处改过配置就先重读）；写接口要 token，预览模式 409。
错误：ScopeError → 400、ScopeConflict → 409、数据源出错 → 502（都是 {"detail"}）；方案不存在 404、过期 410。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from tickersentinel.scope import details
from tickersentinel.scope.details import DetailError
from tickersentinel.scope.discover import ScopeError
from tickersentinel.scope.edit import ScopeConflict, ScopeEditError, ScopeEditor
from tickersentinel.sources.base import SourceError
from tickersentinel.web import holding_edit_data as he
from tickersentinel.web import holdings_data as hd
from tickersentinel.web.common import in_app, render
from tickersentinel.web.context import WebContext
from tickersentinel.web.i18n import t
from tickersentinel.web.pages.tune import _after_write, _tail
from tickersentinel.web.pages.tune import last_change as tune_last_change

router = APIRouter()
log = logging.getLogger(__name__)


def _ctx(request: Request) -> WebContext:
    return request.app.state.ctx


async def _fresh_ctx(request: Request) -> WebContext:
    """先核对配置文件有没有被别处改过（同灵敏度页）：改过就重读再用。"""
    ctx = _ctx(request)
    if ctx.refresh_scope is not None:
        try:
            await ctx.refresh_scope()
        except Exception:  # 重读出错（文件写了一半……）：照旧按内存里的配置
            log.exception("持仓页重读配置失败")
    return ctx


def _jobs(request: Request) -> hd.HoldingJobs:
    st = request.app.state
    if getattr(st, "holding_jobs", None) is None:
        st.holding_jobs = hd.HoldingJobs()
    return st.holding_jobs


def _readonly_guard(ctx: WebContext) -> None:
    if ctx.readonly:
        raise HTTPException(409, t("预览模式（tsen web --preview）不写配置：要写入请用 tsen web 或 tsen run 打开的网页"))


async def _json(request: Request) -> dict[str, Any]:
    try:
        data = await request.json()
    except ValueError as exc:
        raise HTTPException(400, t("请求体要是 JSON")) from exc
    if not isinstance(data, dict):
        raise HTTPException(400, t("请求体要是 JSON"))
    return data


def _symbol(data: dict[str, Any]) -> str:
    sym = str(data.get("symbol") or "").strip().upper()
    if not sym:
        raise HTTPException(400, t("需要一个代码，例如 LITE"))
    return sym


def _scope_errors(exc: Exception) -> HTTPException:
    if isinstance(exc, (ScopeConflict, he.Stale)):
        return HTTPException(409, he.error_text(exc) if isinstance(exc, DetailError) else str(exc))
    return HTTPException(400, he.error_text(exc) if isinstance(exc, DetailError) else str(exc))


def last_change(ctx: WebContext) -> dict[str, Any] | None:
    """最近一次监控范围的改动（灵敏度页的撤销卡同一条，tune.last_change）+ 能不能在这里撤销、为什么。"""
    last = tune_last_change(ctx)
    if last is None:
        return None
    reason = last["blocked"] or (t("预览模式（tsen web --preview）不写配置：要写入请用 tsen web 或 tsen run 打开的网页")
                                 if ctx.readonly else None)
    return {**last, "label": t("最近一次监控范围的改动"), "can_undo": reason is None, "reason": reason}


def _plan_or_error(request: Request, plan_id: str) -> hd.HoldingPlan:
    state, plan = _jobs(request).plans.lookup(plan_id)
    if state == "expired":
        raise HTTPException(410, t("方案已过期（超过 30 分钟），重新出方案"))
    if plan is None:
        raise HTTPException(404, t("没有这个方案（网页服务重启过？或者已经写入了），重新出方案"))
    return plan


# ───────── 页面 / 列表 ─────────


@router.get("/holdings")
async def page(request: Request):
    ctx = _ctx(request)
    return render(request, "holdings/index.html", nav="holdings", replay_days=hd.REPLAY_DAYS,
                  can_lookup=ctx.prices is not None or ctx.replay_prices is not None, shell=in_app(request))


@router.get("/api/holdings")
async def api_list(request: Request):
    ctx = await _fresh_ctx(request)
    rt = ctx.runtime()
    data = hd.build_payload(ctx.settings, mode=ctx.mode, readonly=ctx.readonly, running=rt["running"],
                            last_change=last_change(ctx), after_write=_tail(ctx))
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


@router.get("/api/holdings/lookup")
async def api_lookup(request: Request, symbol: str = ""):
    ctx = await _fresh_ctx(request)
    try:
        return await hd.lookup(ctx.settings, symbol)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except SourceError as exc:
        raise HTTPException(502, t("Yahoo 暂时查不到（{e}），稍后再试", e=str(exc))) from exc


# ───────── 加持仓：出方案（后台任务）→ 调整 → 写入 ─────────


def _prices_factory(ctx: WebContext):
    """后台线程里用的行情源（新建一个：App 的绑在主事件循环上）。测试里换成 WebContext.replay_prices。"""
    if ctx.replay_prices is not None:
        return ctx.replay_prices
    if ctx.prices is None:
        return lambda: None
    from tickersentinel.sources import build_price_source

    settings = ctx.settings
    return lambda: build_price_source(settings)


@router.post("/api/holdings/plan")
async def api_plan(request: Request):
    ctx = await _fresh_ctx(request)
    data = await _json(request)
    sym = _symbol(data)
    mode = str(data.get("mode") or "linked")
    if mode not in hd.MODES:
        raise HTTPException(400, t("mode 只能是 linked（找联动）或 simple（直接添加）"))
    theme = data.get("theme") or None
    u = ctx.settings.universe
    if theme is not None and str(theme) not in u.themes:
        raise HTTPException(400, t("没有主题 {k}", k=str(theme)))
    if sym in u.symbols:
        raise HTTPException(400, t("{s} 已经是持仓", s=sym))
    if (why := hd.symbol_problem(sym)) is not None:  # 和查代码同一套（向导可能不先查代码就直接出方案）
        raise HTTPException(400, why)
    if mode == "linked" and ctx.prices is None and ctx.replay_prices is None:
        raise HTTPException(503, t("没有行情数据源，没法给联动打分：换“直接添加”，或检查行情设置"))
    before = ctx.settings.model_copy()  # 浅拷贝：算方案时热更新换掉 universe，也不影响这一次的“原来”
    try:
        job = _jobs(request).start(before, sym, mode, str(theme) if theme else None, _prices_factory(ctx))
    except hd.Busy as exc:
        return JSONResponse({"detail": str(exc), "job": hd.job_json(exc.job, _jobs(request).plans, readonly=ctx.readonly,
                                                                    settings=ctx.settings)}, status_code=409)
    return {"job": job.id}


@router.get("/api/holdings/jobs/{job_id}")
async def api_job(request: Request, job_id: int):
    ctx = _ctx(request)
    jobs = _jobs(request)
    job = jobs.get(job_id)
    if job is None:
        raise HTTPException(404, t("没有这个任务（网页服务重启过？），重新出方案"))
    return hd.job_json(job, jobs.plans, readonly=ctx.readonly, settings=ctx.settings)


@router.post("/api/holdings/jobs/{job_id}/cancel")
async def api_job_cancel(request: Request, job_id: int):
    """取消出方案（不写配置，预览模式也能用）：前端的 [取消] 调它，免得后台任务一直占着唯一的位置。"""
    ctx = _ctx(request)
    jobs = _jobs(request)
    job = jobs.cancel(job_id)
    if job is None:
        raise HTTPException(404, t("没有这个任务（网页服务重启过？），重新出方案"))
    return hd.job_json(job, jobs.plans, readonly=ctx.readonly, settings=ctx.settings)


@router.get("/api/holdings/plan/{plan_id}")
async def api_plan_get(request: Request, plan_id: str):
    ctx = await _fresh_ctx(request)
    return hd.plan_json(_plan_or_error(request, plan_id), ctx.settings, readonly=ctx.readonly)


@router.post("/api/holdings/plan/{plan_id}/toggle")
async def api_toggle(request: Request, plan_id: str):
    ctx = await _fresh_ctx(request)
    data = await _json(request)
    sym = _symbol(data)
    chosen = data.get("chosen")
    if not isinstance(chosen, bool):
        raise HTTPException(400, t("chosen 要是 true 或 false"))
    plan = _plan_or_error(request, plan_id)
    try:
        ok = hd.toggle(plan, ctx.settings, sym, chosen)
    except (ScopeError, ScopeEditError) as exc:
        raise _scope_errors(exc) from exc
    if not ok:
        raise HTTPException(400, t("方案里没有可以加上的 {s}", s=sym) if chosen else t("方案里没有可以去掉的 {s}", s=sym))
    return hd.plan_json(plan, ctx.settings, readonly=ctx.readonly)


@router.post("/api/holdings/apply")
async def api_apply(request: Request):
    ctx = await _fresh_ctx(request)
    _readonly_guard(ctx)
    data = await _json(request)
    plan = _plan_or_error(request, str(data.get("id") or ""))
    expect = data.get("expect")
    if expect is not None and str(expect) != plan.token:
        raise HTTPException(409, t("配置在别处被改过，重新出方案"))
    try:  # 统一的写入入口：按磁盘上现在的配置重算、核对出方案那一刻的文件指纹，再加锁写入
        done = await ScopeEditor(ctx.settings, readonly=ctx.readonly).commit(
            {"kind": "add", "proposal": plan.prop.to_dict()}, {"base": plan.base})
    except (ScopeError, ScopeEditError) as exc:
        if isinstance(exc, ScopeConflict):
            raise HTTPException(409, t("配置在别处被改过，重新出方案") + f"（{exc}）") from exc
        raise HTTPException(400, str(exc)) from exc
    _jobs(request).plans.pop(plan.id)
    effects = await _after_write(ctx, done.settings)
    return {"ok": True, "symbol": plan.prop.symbol, "message": t("已写入：{s}", s=done.summary), "changes": effects,
            "note": _tail(ctx), "last_change": last_change(ctx)}


# ───────── 删持仓 ─────────


@router.post("/api/holdings/remove/plan")
async def api_remove_plan(request: Request):
    ctx = await _fresh_ctx(request)
    data = await _json(request)
    try:
        _, payload = hd.remove_payload(ctx.settings, _symbol(data), readonly=ctx.readonly)
    except (ScopeError, ScopeEditError) as exc:
        raise _scope_errors(exc) from exc
    return payload


@router.post("/api/holdings/remove")
async def api_remove(request: Request):
    ctx = await _fresh_ctx(request)
    _readonly_guard(ctx)
    data = await _json(request)
    sym = _symbol(data)
    try:
        change, _ = hd.remove_payload(ctx.settings, sym, readonly=ctx.readonly)
    except (ScopeError, ScopeEditError) as exc:
        raise _scope_errors(exc) from exc
    expect = data.get("expect")
    if expect is not None and str(expect) != hd.plan_token(change.base):  # 确认框里看到的是旧版本的文件
        raise HTTPException(409, t("配置在别处被改过，请重新看一下删除方案再确认"))
    try:
        done = await ScopeEditor(ctx.settings, readonly=ctx.readonly).commit(
            {"kind": "remove", "symbol": change.symbol}, {"base": change.base})
    except (ScopeError, ScopeEditError) as exc:
        raise _scope_errors(exc) from exc
    effects = await _after_write(ctx, done.settings)
    return {"ok": True, "symbol": change.symbol, "message": t("已写入：{s}", s=done.summary), "changes": effects,
            "note": _tail(ctx), "last_change": last_change(ctx)}


# ───────── 编辑一只标的的详细信息（scope/details.py） ─────────


@router.get("/api/holdings/edit")
async def api_edit_form(request: Request, symbol: str = ""):
    ctx = await _fresh_ctx(request)
    try:
        cur, token = he.current(ctx.settings)
        return JSONResponse(he.form_json(cur, token, symbol, readonly=ctx.readonly), headers={"Cache-Control": "no-store"})
    except (ScopeError, ScopeEditError, ValueError, OSError) as exc:  # ValueError：配置文件这会儿读不通
        raise _scope_errors(exc) from exc


def _edit_error(exc: Exception) -> JSONResponse:
    """和别的接口一样的 {detail}，另带 at = [哪一块, 哪个字段]，编辑框滚过去标出来。"""
    err = _scope_errors(exc)
    return JSONResponse({"detail": err.detail, "at": list(at) if (at := getattr(exc, "at", None)) else None}, err.status_code)


@router.post("/api/holdings/edit/plan")
async def api_edit_plan(request: Request):
    ctx = await _fresh_ctx(request)
    data = await _json(request)
    try:
        return await he.make_preview(ctx.settings, data, readonly=ctx.readonly)
    except (ScopeError, ScopeEditError, ValueError, OSError) as exc:
        return _edit_error(exc)


@router.post("/api/holdings/edit")
async def api_edit(request: Request):
    ctx = await _fresh_ctx(request)
    _readonly_guard(ctx)
    data = await _json(request)
    sym = _symbol(data)
    try:
        base = details.config_files(ctx.settings)
        he.check_token(data, hd.plan_token(base))
        done = await ScopeEditor(ctx.settings, readonly=ctx.readonly).commit(
            {"kind": "edit", "symbol": sym, "asset": data.get("asset"), "themes": data.get("themes")}, {"base": base})
    except (ScopeError, ScopeEditError, ValueError, OSError) as exc:
        return _edit_error(exc)
    if done.change is None:
        return {"ok": False, "symbol": sym, "message": t("和现在的配置一样，没有改动。")}
    effects = await _after_write(ctx, done.settings)
    return {"ok": True, "symbol": sym, "message": t("已写入：{s}", s=done.summary), "changes": effects, "note": _tail(ctx),
            "last_change": last_change(ctx)}


# ───────── 撤销（和灵敏度页共用同一个 scope 历史） ─────────


@router.get("/api/holdings/undo")
async def api_undo_get(request: Request):
    ctx = await _fresh_ctx(request)
    return {"last_change": last_change(ctx), "readonly": ctx.readonly}


@router.post("/api/holdings/undo")
async def api_undo(request: Request):
    ctx = await _fresh_ctx(request)
    _readonly_guard(ctx)
    try:
        data = await request.json()
    except ValueError:
        data = None
    expect = data.get("expect") if isinstance(data, dict) else None
    editor = ScopeEditor(ctx.settings, readonly=ctx.readonly)
    hist = editor.history()
    last = hist[-1] if hist else None
    if last is None:
        raise HTTPException(409, t("现在没有可以撤销的改动"))
    if expect is not None and Path(last["dir"]).name != str(expect):
        now = t("现在最近一次是「{s}」", s=last.get("summary", ""))
        raise HTTPException(409, t("页面上显示的那次改动已经不是最近一次了（{n}），没有撤销：请看一下刷新后的卡片再决定", n=now))
    try:  # 同一个 commit 入口：核对要撤销的还是最近一次、之后文件没再被改过（网页上不提供 --force）
        done = await editor.commit({"kind": "undo", "force": False}, {"summary": last.get("summary"), "at": last.get("at")})
    except ScopeEditError as exc:
        raise HTTPException(409, str(exc)) from exc
    effects = await _after_write(ctx, done.settings)
    return {"ok": True, "message": done.summary, "changes": effects, "note": _tail(ctx), "last_change": last_change(ctx)}
