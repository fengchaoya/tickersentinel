"""设置模式（mode = "setup"，setup_server.py）的路由闸门：纯 ASGI 中间件（不缓冲响应）。

设置模式没有 App：只开放设置 / 持仓 / 向导三页和它们的接口，其余页面重定向到 /setup；配置读不通时（ctx.config_error）
除了配置修复页、静态文件和几个状态接口，一律重定向到 /setup/repair（接口返回 409 + {"repair": true}）。
每个请求先调 ctx.refresh_scope（SetupRuntime.reload：文件改过才重读），手改配置写坏 / 修好都能立刻反映。
别的模式（embedded / standalone / preview）原样放行。
"""

from __future__ import annotations

import json
import logging
from typing import Any, Awaitable, Callable

from tickersentinel.web.context import WebContext
from tickersentinel.web.i18n import t

log = logging.getLogger(__name__)

Scope = dict[str, Any]

# 任何时候都放行（配置读不通也要能用）
ALWAYS_EXACT = frozenset({"/api/ping", "/api/token", "/api/status", "/partials/status-dot", "/setup/repair", "/favicon.ico"})
ALWAYS_PREFIX = ("/static/", "/api/repair")
# 配置读得通时设置模式开放的页面和接口
SETUP_EXACT = frozenset({"/setup", "/settings", "/holdings"})
SETUP_PREFIX = ("/api/setup", "/api/settings", "/api/holdings", "/api/feishu/")


def allowed(path: str, *, config_ok: bool) -> bool:
    if path in ALWAYS_EXACT or path.startswith(ALWAYS_PREFIX):
        return True
    if not config_ok:
        return False
    return path in SETUP_EXACT or path.startswith(SETUP_PREFIX)


class SetupGateMiddleware:
    def __init__(self, app: Callable[[Scope, Callable, Callable], Awaitable[None]], ctx: WebContext):
        self.app = app
        self.ctx = ctx

    async def __call__(self, scope: Scope, receive: Callable, send: Callable) -> None:
        ctx = self.ctx
        if scope["type"] != "http" or ctx.mode != "setup":
            await self.app(scope, receive, send)
            return
        path = scope.get("path") or "/"
        if not path.startswith("/static/") and ctx.refresh_scope is not None:
            try:
                await ctx.refresh_scope()
            except Exception:  # 重读本身出错（不是配置写错）：照旧按内存里的
                log.exception("设置模式重读配置失败")
        config_ok = ctx.config_error is None and ctx.settings is not None
        if allowed(path, config_ok=config_ok):
            await self.app(scope, receive, send)
            return
        target = "/setup" if config_ok else "/setup/repair"
        if path.startswith("/api/") or path.startswith("/partials/"):
            body = {"detail": t("设置模式下没有这个接口") if config_ok else t("配置读不通：先在配置修复页改好"),
                    "repair": not config_ok, "redirect": target}
            await _send(send, 409, json.dumps(body, ensure_ascii=False).encode("utf-8"), b"application/json")
            return
        await _send(send, 307, b"", b"text/plain; charset=utf-8", [(b"location", target.encode())])


async def _send(send: Callable, status: int, body: bytes, ctype: bytes,
                extra: list[tuple[bytes, bytes]] | None = None) -> None:
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", ctype), (b"content-length", str(len(body)).encode()),
                            (b"cache-control", b"no-store"), *(extra or [])]})
    await send({"type": "http.response.body", "body": body})
