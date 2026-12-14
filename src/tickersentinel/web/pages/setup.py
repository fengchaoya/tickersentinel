"""首次向导（/setup）和配置修复页（/setup/repair）：设置界面第 4 段（.work/settings-ui/stage4-spec.md §2、§3、§5）。

两页在所有模式下都能打开（向导在 embedded 的盯盘网页里也能重走一遍，不会因为已完成就拒绝）；设置模式（setup_server.py）里
配置读不通时其余页面都重定向到 /setup/repair（web/setup_gate.py）。页面内容由前端脚本从下面的接口渲染。

向导（进度在 HOME/data/setup.json，setup_state.py；每一步的情况从磁盘配置现推，web/setup_data.py）：
- GET  /api/setup                 状态 + 每一步的情况
- POST /api/setup/step {step}     记住走到哪一步
- POST /api/setup/complete        completed = true
- POST /api/setup/skip            同 complete（用现在的设置），另记 skipped = true

配置修复（web/repair_data.py；配置读不通也能用）：
- GET  /api/repair                诊断：一行说明 + 完整报错 + 哪个文件 + 两种撤销（settings_history / scope_history 的最近一次）
- GET  /api/repair/file?key=      settings / assets / theme:<名> 的原文和指纹
- POST /api/repair/validate {key, text}           整套加载验证（不写）
- POST /api/repair/save {key, text, expect}       验证通过才原子写（备份进 settings_history）；指纹不对 409
- POST /api/repair/undo {kind: settings|scope, expect_id}
写接口要 token；预览模式写接口 409。写完调 ctx.refresh_scope（设置模式：整套重读、清掉 config_error）。
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from tickersentinel import setup_state
from tickersentinel.web import repair_data as rp
from tickersentinel.web import setup_data
from tickersentinel.web.common import in_app, render
from tickersentinel.web.context import WebContext
from tickersentinel.web.i18n import t

router = APIRouter()
log = logging.getLogger(__name__)

READONLY = "预览模式（tsen web --preview）不写配置：要写入请用 tsen web 或 tsen run 打开的网页"


def _ctx(request: Request) -> WebContext:
    return request.app.state.ctx


async def _fresh(request: Request) -> WebContext:
    ctx = _ctx(request)
    if ctx.refresh_scope is not None and ctx.mode == "setup":  # 别的模式由各自的 refresh 处理（这里不需要监控范围）
        try:
            await ctx.refresh_scope()
        except Exception:
            log.exception("重读配置失败")
    return ctx


async def _json(request: Request) -> dict[str, Any]:
    try:
        data = await request.json()
    except ValueError as exc:
        raise HTTPException(400, t("请求体要是 JSON")) from exc
    if not isinstance(data, dict):
        raise HTTPException(400, t("请求体要是 JSON"))
    return data


def _readonly_guard(ctx: WebContext) -> None:
    if ctx.readonly:
        raise HTTPException(409, t(READONLY))


# ───────── 页面 ─────────


@router.get("/setup")
async def page_setup(request: Request):
    ctx = await _fresh(request)
    if ctx.settings is None or (ctx.config_error is not None and ctx.mode == "setup"):
        from fastapi.responses import RedirectResponse

        return RedirectResponse("/setup/repair", status_code=307)
    from tickersentinel.web import holdings_data as hd

    st = setup_state.state(ctx.data_home)
    # “我的股票”这一步嵌的是持仓页那一套（holdings.js）：它要的两个 data-* 和 /holdings 页一样给
    return render(request, "setup/index.html", nav="setup", setup=st, shell=in_app(request), replay_days=hd.REPLAY_DAYS,
                  can_lookup=ctx.prices is not None or ctx.replay_prices is not None)


@router.get("/setup/repair")
async def page_repair(request: Request):
    await _fresh(request)
    return render(request, "setup/repair.html", nav="repair", shell=in_app(request))


# ───────── 向导状态 ─────────


@router.get("/api/setup")
async def api_setup(request: Request):
    ctx = await _fresh(request)
    return JSONResponse(setup_data.build_payload(ctx, in_app=in_app(request)), headers={"Cache-Control": "no-store"})


@router.post("/api/setup/step")
async def api_step(request: Request):
    ctx = _ctx(request)
    _readonly_guard(ctx)
    data = await _json(request)
    step = data.get("step")
    if step not in setup_state.STEPS:
        return JSONResponse({"detail": t("不认识的步骤"), "key": "step"}, status_code=400)
    # confirmed：用户在这几步点了“保存，下一步”（没改也算确认过：例如时区本来就是示例的 America/New_York）
    confirmed = data.get("confirmed") or []
    if not isinstance(confirmed, list) or any(c not in setup_state.STEPS for c in confirmed):
        return JSONResponse({"detail": t("不认识的步骤"), "key": "confirmed"}, status_code=400)
    extra = {}
    if confirmed:
        extra["confirmed"] = sorted(set(setup_state.confirmed(ctx.data_home)) | set(confirmed))
    setup_state.write(ctx.data_home, step=step, **extra)
    return setup_state.state(ctx.data_home)


@router.post("/api/setup/complete")
async def api_complete(request: Request):
    ctx = _ctx(request)
    _readonly_guard(ctx)
    setup_state.write(ctx.data_home, completed=True, step="finish")
    return setup_state.state(ctx.data_home)


@router.post("/api/setup/skip")
async def api_skip(request: Request):
    ctx = _ctx(request)
    _readonly_guard(ctx)
    setup_state.write(ctx.data_home, completed=True, skipped=True)
    return setup_state.state(ctx.data_home)


# ───────── 配置修复 ─────────


def _repair_error(exc: rp.RepairError) -> JSONResponse:
    return JSONResponse({"detail": t(exc.detail), **exc.kw}, status_code=exc.status)


def _undo_info(info: dict[str, Any] | None, readonly: bool) -> dict[str, Any] | None:
    if info is None:
        return None
    blocked = info["blocked"] or (READONLY if readonly else None)
    return {**info, "blocked": t(blocked) if blocked else None, "can_undo": blocked is None}


def _next_step(ctx: WebContext) -> dict[str, Any]:
    """配置读通之后下一步去哪：向导没走完 → /setup；否则提示可以启动盯盘（设置模式）或已经好了。"""
    pending = setup_state.status(ctx.data_home) == "pending"
    if pending:
        return {"next": "/setup", "note": t("配置读得通了：继续走首次向导。")}
    if ctx.mode == "setup":
        return {"next": None, "note": t("配置读得通了：可以启动盯盘了。")}
    return {"next": None, "note": t("配置读得通了。")}


@router.get("/api/repair")
async def api_repair(request: Request):
    ctx = await _fresh(request)
    cs = rp.config_set(ctx)
    diag = rp.diagnose(cs)
    out = {**diag, "mode": ctx.mode, "readonly": ctx.readonly, "in_app": in_app(request),
           "settings_undo": _undo_info(rp.settings_last(cs), ctx.readonly),
           "scope_undo": _undo_info(rp.scope_last(cs), ctx.readonly)}
    if diag["ok"]:
        out.update(_next_step(ctx))
    else:
        out.update({"next": None, "note": None})
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


@router.get("/api/repair/file")
async def api_repair_file(request: Request, key: str = ""):
    ctx = await _fresh(request)
    try:
        return JSONResponse(rp.read_file(rp.config_set(ctx), key), headers={"Cache-Control": "no-store"})
    except rp.RepairError as exc:
        return _repair_error(exc)


@router.post("/api/repair/validate")
async def api_repair_validate(request: Request):
    ctx = _ctx(request)
    data = await _json(request)
    try:
        return rp.validate(rp.config_set(ctx), str(data.get("key") or ""), data.get("text"))
    except rp.RepairError as exc:
        return _repair_error(exc)


async def _after_repair(ctx: WebContext) -> None:
    if ctx.refresh_scope is not None:
        try:
            await ctx.refresh_scope()
        except Exception:
            log.exception("修复配置后重读失败")


@router.post("/api/repair/save")
async def api_repair_save(request: Request):
    ctx = _ctx(request)
    _readonly_guard(ctx)
    data = await _json(request)
    expect = data.get("expect")
    if expect is not None and not isinstance(expect, str):
        raise HTTPException(400, t("expect 应该是文字"))
    cs = rp.config_set(ctx)
    try:
        got = rp.save(cs, str(data.get("key") or ""), data.get("text"), expect)
    except rp.RepairError as exc:
        return _repair_error(exc)
    if not got["ok"]:
        return JSONResponse({**got, "detail_text": t("没有保存：这样改之后配置还是读不通")}, status_code=400)
    await _after_repair(ctx)
    diag = rp.diagnose(cs)
    return {**got, "config_ok": diag["ok"], **(_next_step(ctx) if diag["ok"] else {"next": None, "note": None})}


@router.post("/api/repair/undo")
async def api_repair_undo(request: Request):
    ctx = _ctx(request)
    _readonly_guard(ctx)
    data = await _json(request)
    kind, expect = data.get("kind"), data.get("expect_id")
    if kind not in ("settings", "scope") or not isinstance(expect, str) or not expect:
        raise HTTPException(400, t("要给出 kind（settings 或 scope）和 expect_id"))
    cs = rp.config_set(ctx)
    try:
        got = rp.undo_settings(cs, expect) if kind == "settings" else rp.undo_scope(cs, expect)
    except rp.RepairError as exc:
        return _repair_error(exc)
    await _after_repair(ctx)
    diag = rp.diagnose(cs)
    return {"ok": True, **got, "config_ok": diag["ok"], "error": diag["error"],
            **(_next_step(ctx) if diag["ok"] else {"next": None, "note": t("撤销了，但配置还是读不通：直接编辑出错的文件。")})}
