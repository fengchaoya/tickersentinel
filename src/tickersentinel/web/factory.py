"""create_app(ctx)：组装网页。各页面的路由在 pages/ 下，各自一个 APIRouter。"""

from __future__ import annotations

import os
import sys
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from tickersentinel.web.common import STATIC_DIR, build_templates, render, segments_now
from tickersentinel.web.context import MODE_NAMES, WebContext
from tickersentinel.web.i18n import LangMiddleware, t
from tickersentinel.web.security import LocalOnlyMiddleware

APP_ID = "tickersentinel"  # /api/ping 的标识：tsen web 据此判断端口上跑的是不是自己


def executable_id(path: str | None = None) -> str | None:
    """这个进程的 Python 可执行文件的身份 "st_dev:st_ino"（跟随符号链接）。进程启动时算一次：macOS app 的外壳拿它和 app 包里
    现在那个 python3 比，不一样就是 app 被换成了新版、后台服务还在跑旧的（docs/macos-app.md §4.1）。取不到时 None。"""
    try:
        st = os.stat(os.path.realpath(path or sys.executable))
    except (OSError, ValueError):
        return None
    return f"{st.st_dev}:{st.st_ino}"


EXECUTABLE_ID = executable_id()


def create_app(ctx: WebContext) -> FastAPI:
    app = FastAPI(title="tickersentinel", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.ctx = ctx
    app.state.templates = build_templates(ctx)
    from tickersentinel.web.setup_gate import SetupGateMiddleware

    app.add_middleware(SetupGateMiddleware, ctx=ctx)  # 设置模式的闸门（别的模式放行）；在本机检查之内
    app.add_middleware(LocalOnlyMiddleware, token=ctx.token)
    app.add_middleware(LangMiddleware)  # 后加的在外层：先定语言，本机检查拒绝时的说明也按这个语言
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/api/ping")
    async def ping() -> dict[str, Any]:
        return {"app": APP_ID, "mode": ctx.mode}

    @app.get("/api/token")
    async def token(request: Request):
        """现在的写请求 token：tsen run / tsen web 重启后，开着的旧页面拿它换掉 meta 里的旧值（app.js）。
        和页面 HTML 里的 meta 同样只有同源页面读得到；浏览器标了跨站（Sec-Fetch-Site）的直接拒绝。"""
        site = request.headers.get("sec-fetch-site")
        if site and site not in ("same-origin", "none"):
            return JSONResponse({"detail": t("只给本页面用")}, status_code=403)
        return JSONResponse({"token": ctx.token}, headers={"Cache-Control": "no-store"})

    @app.get("/api/status")
    async def status() -> dict[str, Any]:
        """pid、home、version、executable 给 macOS app 的外壳用：端口上回答的是不是这个数据文件夹、这个服务进程的网页，
        后台服务是不是还在跑更新之前的旧版本。"""
        from tickersentinel import __version__, paths

        if ctx.mode == "setup":
            # 设置模式（setup_server.py）：这个进程不盯盘；外壳据 mode 认出它。service_running = 同一个数据目录的 tsen run 在不在跑（run.lock）
            from tickersentinel.web.setup_data import setup_status

            return {"mode": "setup", "mode_name": t(MODE_NAMES["setup"]), "running": False, "age_seconds": None,
                    "heartbeat": None, "restart_required": [], "restart_required_labels": [],
                    "pid": os.getpid(), "home": str(ctx.data_home), "version": __version__, "executable": EXECUTABLE_ID,
                    "segments": [], **setup_status(ctx)}
        rt = ctx.runtime()
        # 要重启 tsen run 才生效的设置改动（settings.yaml 的点路径、env:<KEY>）：嵌入模式直接读本进程的 App.pending_restart，
        # 单独运行的网页读正在跑的那个服务的心跳；外壳、网页顶部的横幅据此提示“需要重启”（labels 是给人看的名字，按界面语言）
        from tickersentinel.web.settings_data import pending_restart, restart_labels

        restart_required = pending_restart(ctx)
        return {"mode": ctx.mode, "mode_name": t(MODE_NAMES.get(ctx.mode, ctx.mode)), "running": rt["running"],
                "age_seconds": rt["age_seconds"], "heartbeat": rt["heartbeat"], "restart_required": restart_required,
                "restart_required_labels": restart_labels(restart_required),
                "pid": os.getpid(), "home": str(paths.HOME), "version": __version__, "executable": EXECUTABLE_ID,
                "segments": [{**s, "until": s["until"].isoformat() if s["until"] else None} for s in segments_now(ctx)]}

    @app.get("/partials/status-dot")
    async def status_dot(request: Request):
        return render(request, "partials/status_dot.html", rt=ctx.runtime())

    from tickersentinel.web.pages import (
        alerts, briefs, calendar, chat, fed, feishu_bind, holdings, macro, overview, settings, setup, tune,
    )

    app.include_router(overview.router)
    app.include_router(alerts.router)
    app.include_router(briefs.router)
    app.include_router(calendar.router)
    app.include_router(macro.router)
    app.include_router(fed.router)
    app.include_router(chat.router)
    app.include_router(tune.router)
    app.include_router(holdings.router)
    app.include_router(settings.router)
    app.include_router(setup.router)
    app.include_router(feishu_bind.router)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        if request.url.path.startswith("/api/") or request.url.path.startswith("/static/"):
            return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
        return render(request, "error.html", status_code=exc.status_code, code=exc.status_code,
                      message=t("页面不存在") if exc.status_code == 404 else t(exc.detail))

    return app
